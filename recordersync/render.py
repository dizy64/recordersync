"""TubeArchive 호환 FFmpeg 렌더 계획과 실행기."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from recordersync.audio_levels import (
    AudioLevelMetrics,
    AudioLevelPolicy,
    AudioLevelReport,
    OutputChannelLayout,
    decide_static_gain,
    parse_ebur128_summary,
    validate_output_metrics,
)
from recordersync.decoding import CommandStalledError, run_command
from recordersync.media import (
    SUPPORTED_VIDEO_EXTENSIONS,
    VideoInfo,
    file_identity,
    is_still_readable,
    reads_to_end,
)
from recordersync.models import AudioMatch, MatchStatus, RecordingSession
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoMode,
    VideoProcessingDecision,
    copy_unavailable_message,
    decide_video_processing,
)


class RenderError(RuntimeError):
    """하드웨어와 소프트웨어 렌더가 모두 실패한 경우."""


class RenderStalledError(RenderError):
    """오래 진행하지 않은 FFmpeg를 끝낸 경우."""


class AudioLevelRenderError(RenderError):
    """음량 정책 충돌 또는 최종 AAC 검증 실패."""

    def __init__(self, message: str, report: AudioLevelReport) -> None:
        super().__init__(message)
        self.report = report


class RenderMode(StrEnum):
    REPLACE = "replace"
    MIX = "mix"
    FALLBACK = "fallback"


DEFAULT_MIX_AUDIO_LEVEL_POLICY = AudioLevelPolicy(
    target_lufs=-16.0,
    maximum_true_peak_dbtp=-1.0,
    output_channel_layout=OutputChannelLayout.STEREO,
    loudness_tolerance_lu=0.5,
)


@dataclass(frozen=True, slots=True)
class MixPolicy:
    """고정 preset과 향후 자동 분석이 공유하는 mix 렌더 계약."""

    camera_audio_volume: float
    external_audio_volume: float
    external_highpass_hz: float | None
    audio_level_policy: AudioLevelPolicy

    def __post_init__(self) -> None:
        if not 0 <= self.camera_audio_volume <= 1:
            raise ValueError("camera_audio_volume must be in [0, 1]")
        if not 0 <= self.external_audio_volume <= 1:
            raise ValueError("external_audio_volume must be in [0, 1]")
        if self.external_highpass_hz is not None and not 20 <= self.external_highpass_hz <= 20_000:
            raise ValueError("external_highpass_hz must be in [20, 20000]")
        if self.audio_level_policy.output_channel_layout is not OutputChannelLayout.STEREO:
            raise ValueError("mix loudness safety requires stereo output")


DEFAULT_MIX_POLICY = MixPolicy(
    camera_audio_volume=1.0,
    external_audio_volume=10 ** (-12.0 / 20.0),
    external_highpass_hz=80.0,
    audio_level_policy=DEFAULT_MIX_AUDIO_LEVEL_POLICY,
)

# RenderPlan을 직접 만드는 호출자는 기존처럼 영상을 인코딩한다. 자동 판정은 build_render_plan()이 수행한다.
ENCODE_VIDEO_PROCESSING = VideoProcessingDecision(
    VideoMode.ENCODE,
    VideoMethod.ENCODE,
    VideoDecisionReason.ENCODE_REQUESTED,
)

_MIX_AUDIO_FILTER = "[camera][external]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mixed]"

# 녹음은 필요한 위치보다 이만큼 이상 앞에서 탐색해 읽고 필터에서 버린다. MP3·AAC는 탐색 직후 첫 프레임에 앞
# 프레임의 정보가 없고, HE-AAC는 고역·stereo 정보가 다음 헤더부터 돌아온다. 합성 HE-AAC v2에서 2초가 필요했다.
_SEEK_PREROLL_SECONDS = 3.0


@dataclass(frozen=True, slots=True)
class RenderSegment:
    """영상의 한 구간에 배치할 외부 녹음 입력.

    읽는 녹음 범위는 카메라 오디오 시작 차이에 따라 달라지므로 녹음 길이 검증은 RenderPlan이 한다.
    """

    session: RecordingSession
    video_start_seconds: float
    external_start_seconds: float
    duration_seconds: float
    tempo_ratio: float = 1.0

    def __post_init__(self) -> None:
        if self.video_start_seconds < 0:
            raise ValueError("video_start_seconds must be >= 0")
        if self.external_start_seconds < 0:
            raise ValueError("external_start_seconds must be >= 0")
        if self.duration_seconds <= 0:
            raise ValueError("duration_seconds must be > 0")
        if not 0.5 <= self.tempo_ratio <= 2.0:
            raise ValueError("tempo_ratio must be in [0.5, 2.0]")

    @property
    def video_end_seconds(self) -> float:
        return self.video_start_seconds + self.duration_seconds


@dataclass(frozen=True, slots=True)
class _ExternalPlacement:
    """출력 타임라인에 놓을 외부 녹음 위치.

    구간 시각은 매칭 기준인 카메라 오디오 첫 샘플 기준이고, 출력 0초는 입력 컨테이너 시작이다.
    """

    segment: RenderSegment
    output_start_seconds: float
    seek_seconds: float
    lead_silence_seconds: float
    duration_seconds: float

    @property
    def output_end_seconds(self) -> float:
        return self.output_start_seconds + self.duration_seconds

    @property
    def _decode_start_seconds(self) -> int:
        # FFmpeg 9.0 이하의 concat demuxer는 샘플 시각과 마이크로초 사이의 반올림 오차가 생기는 위치로 탐색하지
        # 못하고 처음부터 디코딩한다. 정수 초는 첫 조각에서 오차가 없고, 뒤 조각은 앞 조각들의 길이에 따라 남는다.
        return max(0, math.floor(self.seek_seconds - _SEEK_PREROLL_SECONDS))

    def input_arguments(self, manifest_path: Path) -> list[str]:
        """예열 위치부터 녹음을 읽는 입력 인자. 읽은 입력에는 preroll_filter를 가장 먼저 적용한다."""

        start = self._decode_start_seconds
        # concat 입력의 `-ss 0`은 MP3 첫 프레임을 버리고 -xerror 분석을 실패시키므로 맨 앞은 탐색하지 않는다.
        seek = ["-ss", str(start)] if start > 0 else []
        return [*seek, "-f", "concat", "-safe", "0", "-i", str(manifest_path)]

    @property
    def preroll_filter(self) -> str:
        preroll_seconds = self.seek_seconds - self._decode_start_seconds
        if preroll_seconds <= 0:
            return ""
        return f"atrim=start={format_ffmpeg_number(preroll_seconds)},asetpts=PTS-STARTPTS,"


def _place_external(segment: RenderSegment, audio_start_seconds: float) -> _ExternalPlacement:
    if segment.video_start_seconds > 0 or audio_start_seconds == 0:
        return _ExternalPlacement(
            segment,
            segment.video_start_seconds + audio_start_seconds,
            segment.external_start_seconds,
            0.0,
            segment.duration_seconds,
        )
    # 카메라 오디오 첫 샘플부터 일치한 구간은 그보다 앞선 출력 구간도 외부 녹음으로 채운다.
    # 앞당길 녹음이 모자라면 그만큼 무음으로 시작한다.
    seek_seconds = segment.external_start_seconds - audio_start_seconds * segment.tempo_ratio
    return _ExternalPlacement(
        segment,
        0.0,
        max(0.0, seek_seconds),
        max(0.0, -seek_seconds / segment.tempo_ratio),
        segment.duration_seconds + audio_start_seconds,
    )


def delay_filter(seconds: float) -> str:
    # atempo 뒤에서는 adelay가 앞에 내보내는 무음 프레임에 시각이 없어 뒤의 apad·atrim이 이를 버린다.
    # 디코더 뒤에서는 무음이 출력 0초가 아니라 첫 입력 시각부터 놓여 절대 시각 자르기가 어긋난다.
    # 두 경우 모두 샘플 수로 시각을 다시 매겨 무음을 출력 0초부터 요청한 길이만큼 둔다.
    return f"adelay=delays={format_ffmpeg_number(seconds * 1000)}:all=1,asetpts=N/SR/TB"


@dataclass(frozen=True, slots=True)
class RenderPlan:
    """한 영상에 승인된 외부 오디오 구간을 적용하는 불변 계획."""

    video: VideoInfo
    session: RecordingSession
    output_path: Path
    external_start_seconds: float
    tempo_ratio: float
    mode: RenderMode = RenderMode.REPLACE
    camera_audio_volume: float = 1.0
    external_audio_volume: float = 1.0
    external_highpass_hz: float | None = None
    overwrite: bool = False
    segments: tuple[RenderSegment, ...] = ()
    crossfade_seconds: float = 0.05
    audio_level_policy: AudioLevelPolicy | None = None
    output_audio_gain_db: float | None = None
    video_processing: VideoProcessingDecision = ENCODE_VIDEO_PROCESSING

    def __post_init__(self) -> None:
        self._validate_video_processing()
        if self.external_start_seconds < 0:
            raise ValueError("external_start_seconds must be >= 0")
        if not 0.5 <= self.tempo_ratio <= 2.0:
            raise ValueError("tempo_ratio must be in [0.5, 2.0]")
        if not 0 <= self.camera_audio_volume <= 1:
            raise ValueError("camera_audio_volume must be in [0, 1]")
        if not 0 <= self.external_audio_volume <= 1:
            raise ValueError("external_audio_volume must be in [0, 1]")
        if self.external_highpass_hz is not None and not 20 <= self.external_highpass_hz <= 20_000:
            raise ValueError("external_highpass_hz must be in [20, 20000]")
        if self.external_highpass_hz is not None and self.mode is not RenderMode.MIX:
            raise ValueError("external_highpass_hz requires mix mode")
        if self.crossfade_seconds < 0:
            raise ValueError("crossfade_seconds must be >= 0")
        if self.mode in {RenderMode.MIX, RenderMode.FALLBACK} and not self.video.has_audio:
            raise ValueError(f"{self.mode.value} mode requires camera audio")
        if self.mode is RenderMode.MIX and self.video.audio_channels not in {1, 2}:
            raise ValueError("mix mode supports mono or stereo camera audio")
        if self.mode is RenderMode.MIX and self.session.chunks[0].channels not in {1, 2}:
            raise ValueError("mix mode supports mono or stereo recorder audio")
        if self.segments and self.mode is not RenderMode.FALLBACK:
            raise ValueError("explicit render segments require fallback mode")
        if self.audio_level_policy is not None and self.mode not in {RenderMode.REPLACE, RenderMode.MIX}:
            raise ValueError("loudness safety requires replace or mix mode")
        if (
            self.audio_level_policy is not None
            and self.mode is RenderMode.REPLACE
            and self.external_audio_volume != 1.0
        ):
            raise ValueError("loudness safety cannot be combined with external_audio_volume")
        if (
            self.audio_level_policy is not None
            and self.mode is RenderMode.MIX
            and self.audio_level_policy.output_channel_layout is not OutputChannelLayout.STEREO
        ):
            raise ValueError("mix loudness safety requires stereo output")
        if self.output_audio_gain_db is not None and self.audio_level_policy is None:
            raise ValueError("output_audio_gain_db requires audio_level_policy")

        previous_end = 0.0
        for index, segment in enumerate(self.segments):
            if index and segment.video_start_seconds < previous_end - 1e-6:
                raise ValueError("render segments must not overlap")
            if segment.video_end_seconds > self.video.duration_seconds + 1e-6:
                raise ValueError("render segment exceeds video duration")
            previous_end = segment.video_end_seconds
        self._validate_recording_ranges()

    def _validate_recording_ranges(self) -> None:
        for placement, read_seconds in self.recording_reads:
            if placement.seek_seconds + read_seconds > placement.segment.session.duration_seconds + 1e-6:
                raise ValueError("render segment exceeds recording session duration")

    @property
    def recording_reads(self) -> tuple[tuple[_ExternalPlacement, float], ...]:
        """배치마다 출력에 쓰는 녹음 길이. 녹음 시간축의 초 단위다."""

        # 전체 일치 구간 길이는 영상 컨테이너 길이다. 카메라 오디오가 늦게 시작하면 구간이 시작 차이만큼 늦게
        # 놓여 영상 끝 뒤로 밀린 부분(최대 시작 차이)은 출력에서 잘리므로 그 녹음은 요구하지 않는다. 앞당겨 읽는
        # 위치와 앞 무음은 배치에 이미 반영되어 있다. 시작 차이가 0이면 구간 그대로의 녹음 범위를 요구한다.
        # fallback은 파트를 시각이 아니라 길이로 이으므로 뒤에 배치가 이어지면 짧아진 앞 파트가 뒤 파트를 앞당긴다.
        # 그래서 밀린 부분을 요구하지 않는 것은 마지막 배치뿐이다.
        audio_start = self.video.audio_start_seconds
        placements = self.external_placements
        last_index = len(placements) - 1
        reads: list[tuple[_ExternalPlacement, float]] = []
        for index, placement in enumerate(placements):
            overflow_seconds = max(0.0, placement.output_end_seconds - self.video.duration_seconds)
            unread_seconds = min(audio_start, overflow_seconds) if index == last_index else 0.0
            read_seconds = placement.duration_seconds - placement.lead_silence_seconds - unread_seconds
            reads.append((placement, read_seconds * placement.segment.tempo_ratio))
        return tuple(reads)

    def _validate_video_processing(self) -> None:
        if self.video_processing.method is None:
            raise ValueError("render plan requires a video processing method")
        if (
            self.video_processing.method is VideoMethod.COPY
            and decide_video_processing(self.video, VideoMode.COPY).method is not VideoMethod.COPY
        ):
            raise ValueError("video stream cannot be copied without conversion")

    @property
    def resolved_segments(self) -> tuple[RenderSegment, ...]:
        if self.segments:
            return self.segments
        return (
            RenderSegment(
                self.session,
                0.0,
                self.external_start_seconds,
                self.video.duration_seconds,
                self.tempo_ratio,
            ),
        )

    @property
    def external_placements(self) -> tuple[_ExternalPlacement, ...]:
        return tuple(_place_external(segment, self.video.audio_start_seconds) for segment in self.resolved_segments)


def _escape_concat_path(path: Path) -> str:
    return str(path).replace("'", "'\\''")


def build_concat_manifest(session: RecordingSession) -> str:
    """FFmpeg concat demuxer용 안전한 파일 목록 문자열.

    조각 길이가 하나라도 없으면 concat demuxer가 탐색을 거부해 `-ss`가 녹음을 처음부터 디코딩한다. 특징 타임라인과
    같은 길이를 적어 매칭 위치와 읽는 위치도 일치시킨다.
    """

    return "".join(
        f"file '{_escape_concat_path(chunk.path.resolve())}'\nduration {chunk.duration_seconds:.6f}\n"
        for chunk in session.chunks
    )


def validate_output_affix(value: str) -> str:
    """파일명 접두사·접미사가 출력 디렉터리를 벗어나지 않도록 검증한다."""

    if "/" in value or "\\" in value or "\x00" in value:
        raise ValueError("output prefix/suffix must not contain a path separator")
    return value


SOURCE_OVERWRITE_REASON = "Output path must not overwrite the source video"
SOURCE_AUDIO_OVERWRITE_REASON = "Output path must not overwrite source recorder audio"
OUTPUT_DIRECTORY_REASON = "Output path is an existing directory"
OUTPUT_PARENT_REASON = "Output directory must be a folder"


@dataclass(frozen=True, slots=True)
class SourceMediaIndex:
    """출력이 원본 영상이나 레코더 오디오를 교체하는지 판정하는 원본 파일·폴더 식별자.

    영상 탐색은 원본 폴더 바로 아래만 보므로 그 폴더에 이미 있는 지원 영상은 모두 원본이다.
    그래서 같은 이름, 대소문자만 다른 이름(`CLIP.MP4`), 배치의 다른 원본, 분석 리포트를
    재사용하는 동안이나 렌더 중에 추가된 원본을 한 기준으로 막는다. 다른 폴더의 하드 링크는
    원자 교체가 원본 데이터를 바꾸지 않지만 같은 파일이므로 보수적으로 거부한다.
    레코더 오디오는 파일만 보호하고 폴더는 보호하지 않는다. 출력은 항상 `.mp4`라 오디오 탐색 대상이 아니기
    때문이다. 다만 녹음 조각이 출력 폴더의 실제 파일을 가리키는 링크이면 출력 교체로 녹음이 사라지므로
    식별자로 비교한다. 없는 녹음 파일은 교체로 잃을 데이터가 없으므로 경로를 따로 비교하지 않는다.
    파이프라인은 출력마다 모든 원본을 다시 조회하지 않도록 배치당 한 번 만들고, 렌더러는 렌더마다 그 영상과
    녹음 조각만으로 만든다.
    """

    video_paths: frozenset[Path]
    video_file_ids: frozenset[tuple[int, int]]
    video_directory_ids: frozenset[tuple[int, int]]
    audio_file_ids: frozenset[tuple[int, int]] = frozenset()

    @classmethod
    def from_paths(cls, video_paths: Iterable[Path], audio_paths: Iterable[Path] = ()) -> SourceMediaIndex:
        videos = tuple(video_paths)
        # 링크 대상이 아니라 영상이 발견된 폴더를 보호한다.
        directory_ids = (file_identity(directory) for directory in {path.parent for path in videos})
        return cls(
            frozenset(path.resolve() for path in videos),
            _existing_identities(videos),
            frozenset(directory_id for directory_id in directory_ids if directory_id is not None),
            _existing_identities(audio_paths),
        )

    def overwrite_reason(self, output_path: Path) -> str | None:
        """output_path가 원본을 교체하게 되면 그 사유를, 아니면 None을 돌려준다."""

        resolved = output_path.resolve()
        if resolved in self.video_paths:
            return SOURCE_OVERWRITE_REASON
        # 조회할 수 없는 출력은 교체할 기존 파일이 없거나, 상위 폴더에 접근할 수 없어 렌더도 그 위치에 쓰지 못한다.
        output_id = file_identity(output_path)
        if output_id is None:
            return None
        if output_id in self.video_file_ids:
            return SOURCE_OVERWRITE_REASON
        if output_id in self.audio_file_ids:
            return SOURCE_AUDIO_OVERWRITE_REASON
        if (
            output_path.suffix.casefold() in SUPPORTED_VIDEO_EXTENSIONS
            and file_identity(output_path.parent) in self.video_directory_ids
        ):
            return SOURCE_OVERWRITE_REASON
        return None


def _existing_identities(paths: Iterable[Path]) -> frozenset[tuple[int, int]]:
    identities = (file_identity(path) for path in paths)
    return frozenset(identity for identity in identities if identity is not None)


def output_location_reason(output_path: Path) -> str | None:
    """렌더 결과를 output_path로 옮길 수 없는 위치이면 사유를, 아니면 None을 돌려준다.

    출력 자리의 폴더는 렌더를 마친 뒤 원자 이동이 `IsADirectoryError`로, 파일인 상위 경로는 폴더 생성이
    `NotADirectoryError`로 실패해 배치 전체를 멈춘다. 출력 폴더 자체가 파일이면 원인을 알기 어려운
    `[Errno 17] File exists` 오류가 된다. 그래서 렌더 전에 사유가 분명한 영상별 오류로 바꾼다. 출력 자리의
    심볼릭 링크는 링크 자리만 교체되므로 허용한다. 권한 부족이나 링크 순환(`ELOOP`)은 여기서 판정하지 않으며,
    폴더 생성 단계에서 생기면 배치를 멈추는 오류가 된다.
    """

    try:
        return OUTPUT_DIRECTORY_REASON if stat.S_ISDIR(output_path.lstat().st_mode) else None
    except FileNotFoundError:
        pass
    except NotADirectoryError:
        # 출력 폴더나 그 상위 경로 중 하나가 파일이다.
        return OUTPUT_PARENT_REASON
    except OSError:
        return None
    # 없는 출력 폴더는 렌더 전에 만든다. 끊어진 심볼릭 링크는 없는 경로처럼 보이지만 그 아래에 폴더를 만들 수 없다.
    ancestor = output_path.parent
    while not ancestor.exists():
        if ancestor.is_symlink():
            return OUTPUT_PARENT_REASON
        if ancestor == ancestor.parent:
            return None
        ancestor = ancestor.parent
    return None


def output_target_reason(output_path: Path, sources: SourceMediaIndex) -> str | None:
    """원본 보호를 먼저 보고, 그다음 출력 위치를 본다."""

    return sources.overwrite_reason(output_path) or output_location_reason(output_path)


def resolve_output_path(
    video_path: Path,
    output_dir: Path,
    *,
    prefix: str = "",
    suffix: str = "",
) -> Path:
    safe_prefix = validate_output_affix(prefix)
    safe_suffix = validate_output_affix(suffix)
    return output_dir / f"{safe_prefix}{video_path.stem}{safe_suffix}.mp4"


def _resolve_render_segments(
    match: AudioMatch,
    session_by_id: Mapping[str, RecordingSession],
) -> tuple[RenderSegment, ...]:
    missing = {segment.session_id for segment in match.segments if segment.session_id not in session_by_id}
    if missing:
        raise ValueError("Match does not belong to the supplied recording sessions")
    return tuple(
        RenderSegment(
            session=_indexed_session(session_by_id, segment.session_id),
            video_start_seconds=segment.video_start_seconds,
            external_start_seconds=segment.external_start_seconds,
            duration_seconds=segment.duration_seconds,
            tempo_ratio=segment.tempo_ratio,
        )
        for segment in match.segments
    )


def _indexed_session(
    session_by_id: Mapping[str, RecordingSession],
    session_id: str,
) -> RecordingSession:
    session = session_by_id[session_id]
    if session.id != session_id:
        raise ValueError("Session mapping keys must match RecordingSession.id")
    return session


def build_render_plan(
    match: AudioMatch,
    video: VideoInfo,
    session: RecordingSession | Sequence[RecordingSession] | Mapping[str, RecordingSession],
    output_dir: Path,
    *,
    mode: RenderMode = RenderMode.REPLACE,
    mix_policy: MixPolicy | None = None,
    camera_audio_volume: float | None = None,
    external_audio_volume: float | None = None,
    external_highpass_hz: float | None = None,
    overwrite: bool = False,
    output_prefix: str = "",
    output_suffix: str = "",
    audio_level_policy: AudioLevelPolicy | None = None,
    video_mode: VideoMode = VideoMode.AUTO,
) -> RenderPlan:
    """승인된 매칭과 미디어 메타데이터를 검증하고 렌더 계획으로 변환한다."""

    if mix_policy is not None and mode is not RenderMode.MIX:
        raise ValueError("mix_policy requires mix mode")
    if mix_policy is not None and any(
        value is not None
        for value in (
            camera_audio_volume,
            external_audio_volume,
            external_highpass_hz,
            audio_level_policy,
        )
    ):
        raise ValueError("mix_policy cannot be combined with individual mix options")
    if match.status is MatchStatus.PARTIAL and mode is not RenderMode.FALLBACK:
        raise ValueError("Partial audio can only be rendered in fallback mode")
    if match.status not in {MatchStatus.MATCHED, MatchStatus.PARTIAL}:
        raise ValueError("Only matched or partial audio can be rendered")
    if match.video_path != video.path:
        raise ValueError("Match video path does not match supplied video")
    video_processing = decide_video_processing(video, video_mode)
    if video_processing.method is None:
        raise ValueError(copy_unavailable_message(video_processing.reason))

    if isinstance(session, RecordingSession):
        session_by_id: Mapping[str, RecordingSession] = {session.id: session}
    elif isinstance(session, Mapping):
        session_by_id = session
    else:
        session_by_id = {item.id: item for item in session}
    render_segments = _resolve_render_segments(match, session_by_id)
    if render_segments:
        primary_session = render_segments[0].session
        external_start = render_segments[0].external_start_seconds
        tempo_ratio = render_segments[0].tempo_ratio
    else:
        session_id = match.session_id
        match_external_start = match.external_start_seconds
        if session_id is None or match_external_start is None or session_id not in session_by_id:
            raise ValueError("Match does not belong to the supplied recording session")
        primary_session = _indexed_session(session_by_id, session_id)
        external_start = match_external_start
        tempo_ratio = match.tempo_ratio

    resolved_mix_policy = mix_policy or DEFAULT_MIX_POLICY
    resolved_camera_volume = camera_audio_volume if camera_audio_volume is not None else 1.0
    resolved_external_volume = external_audio_volume if external_audio_volume is not None else 1.0
    if mode is RenderMode.MIX:
        resolved_camera_volume = (
            camera_audio_volume if camera_audio_volume is not None else resolved_mix_policy.camera_audio_volume
        )
        resolved_external_volume = (
            external_audio_volume if external_audio_volume is not None else resolved_mix_policy.external_audio_volume
        )
    if external_highpass_hz is not None and mode is not RenderMode.MIX:
        raise ValueError("external_highpass_hz requires mix mode")
    resolved_highpass_hz = (
        resolved_mix_policy.external_highpass_hz
        if mode is RenderMode.MIX and external_highpass_hz is None
        else (None if external_highpass_hz == 0 else external_highpass_hz)
    )
    resolved_audio_level_policy = (
        resolved_mix_policy.audio_level_policy
        if mode is RenderMode.MIX and audio_level_policy is None
        else audio_level_policy
    )
    return RenderPlan(
        video=video,
        session=primary_session,
        output_path=resolve_output_path(
            video.path,
            output_dir,
            prefix=output_prefix,
            suffix=output_suffix,
        ),
        external_start_seconds=external_start,
        tempo_ratio=tempo_ratio,
        mode=mode,
        camera_audio_volume=resolved_camera_volume,
        external_audio_volume=resolved_external_volume,
        external_highpass_hz=resolved_highpass_hz,
        overwrite=overwrite,
        segments=render_segments if mode is RenderMode.FALLBACK else (),
        audio_level_policy=resolved_audio_level_policy,
        video_processing=video_processing,
    )


def format_ffmpeg_number(value: float) -> str:
    return f"{value:.9f}".rstrip("0").rstrip(".") or "0"


def _video_filter(video: VideoInfo) -> list[str]:
    if video.color_transfer in {"arib-std-b67", "smpte2084"}:
        return [
            ("[0:v:0]colorspace=all=bt709:iall=bt2020:dither=fsb,format=yuv420p10le,format=p010le[vout]"),
        ]
    return ["[0:v:0]format=p010le[vout]"]


# 한 입력의 영상을 복사하면서 소리를 필터에 넣으면 렌더가 멈출 수 있는 버전. 7.1.3, 8.0.4, 8.1에서 고쳐졌다.
_STALLING_FFMPEG_VERSION = re.compile(r"ffmpeg version n?(?:7\.1\.[12]|8\.0(?:\.[0-3])?)(?![.\d])")
_FFMPEG_VERSION_TIMEOUT_SECONDS = 10.0


@cache
def _ffmpeg_version(ffmpeg_path: str) -> str:
    """`ffmpeg -version`의 출력. 실행하지 못하면 비어 있고, 그 이유는 이어지는 렌더가 알린다."""

    try:
        return subprocess.run(
            [ffmpeg_path, "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=_FFMPEG_VERSION_TIMEOUT_SECONDS,
        ).stdout
    except OSError, subprocess.TimeoutExpired:
        return ""


class FFmpegCommandBuilder:
    """쉘을 사용하지 않는 FFmpeg 인자 목록 생성기."""

    def __init__(self, ffmpeg_path: str = "ffmpeg") -> None:
        self.ffmpeg_path = ffmpeg_path

    def camera_audio_input(self, plan: RenderPlan) -> int:
        """렌더 명령에서 카메라 소리를 읽는 입력의 번호. 영상은 항상 0번 입력에서 읽는다.

        일부 FFmpeg는 소리가 영상보다 앞서면 필터를 세워 두는데, 그동안 입력도 필터에 소리를 넣으려고 기다려 필터가
        기다리는 영상을 읽지 못한다. 그런 버전으로 복사할 때만 같은 파일을 녹음 뒤에 한 번 더 열어 소리를 따로 읽는다.
        큰 파일은 두 곳을 오가며 읽느라 느려지므로 다른 버전에서는 한 번만 연다.
        """

        shares_input = plan.mode is not RenderMode.REPLACE and plan.video_processing.method is VideoMethod.COPY
        if shares_input and _STALLING_FFMPEG_VERSION.match(_ffmpeg_version(self.ffmpeg_path)):
            return len(plan.external_placements) + 1
        return 0

    @staticmethod
    def expected_output_channels(plan: RenderPlan) -> int:
        if plan.mode is RenderMode.MIX:
            return 2
        policy = plan.audio_level_policy
        source_channels = plan.session.chunks[0].channels
        if policy is None or policy.output_channel_layout is OutputChannelLayout.PRESERVE:
            return source_channels
        if policy.output_channel_layout is OutputChannelLayout.MONO:
            return 1
        return 2

    @staticmethod
    def _approved_channel_filter(plan: RenderPlan) -> str | None:
        policy = plan.audio_level_policy
        if policy is None:
            return None
        source_channels = plan.session.chunks[0].channels
        if source_channels not in {1, 2}:
            raise ValueError("loudness safety supports mono or stereo recorder audio")
        layout = policy.output_channel_layout
        if layout is OutputChannelLayout.PRESERVE:
            return "aformat=channel_layouts=mono" if source_channels == 1 else "aformat=channel_layouts=stereo"
        if layout is OutputChannelLayout.MONO:
            return "aformat=channel_layouts=mono" if source_channels == 1 else "pan=mono|c0=0.5*c0+0.5*c1"
        return "pan=stereo|c0=c0|c1=c0" if source_channels == 1 else "aformat=channel_layouts=stereo"

    @classmethod
    def _external_audio_chain(
        cls,
        plan: RenderPlan,
        *,
        include_component_volume: bool,
        lead_silence_seconds: float,
    ) -> str:
        filters: list[str] = []
        if include_component_volume:
            filters.append(f"volume={format_ffmpeg_number(plan.external_audio_volume)}")
        filters.append(f"atempo={format_ffmpeg_number(plan.tempo_ratio)}")
        if plan.external_highpass_hz is not None:
            filters.append(f"highpass=f={format_ffmpeg_number(plan.external_highpass_hz)}")
        channel_filter: str | None
        if plan.mode is RenderMode.MIX:
            filters.append("aresample=48000")
        if lead_silence_seconds > 0:
            filters.append(delay_filter(lead_silence_seconds))
        filters.extend(
            (
                "apad",
                f"atrim=duration={format_ffmpeg_number(plan.video.duration_seconds)}",
                "asetpts=PTS-STARTPTS",
            )
        )
        if plan.mode is RenderMode.MIX:
            source_channels = plan.session.chunks[0].channels
            channel_filter = "pan=stereo|c0=c0|c1=c0" if source_channels == 1 else "aformat=channel_layouts=stereo"
        else:
            channel_filter = cls._approved_channel_filter(plan)
        if channel_filter is not None:
            filters.extend((channel_filter, "aformat=sample_fmts=fltp"))
        return ",".join(filters)

    @staticmethod
    def _camera_audio_chain(plan: RenderPlan) -> str:
        channel_filter = (
            "pan=stereo|c0=c0|c1=c0" if plan.video.audio_channels == 1 else "aformat=channel_layouts=stereo"
        )
        filters = [f"volume={format_ffmpeg_number(plan.camera_audio_volume)}", "aresample=48000"]
        if plan.video.audio_start_seconds > 0:
            filters.append(delay_filter(plan.video.audio_start_seconds))
        filters.extend(
            (
                "apad",
                f"atrim=duration={format_ffmpeg_number(plan.video.duration_seconds)}",
                "asetpts=PTS-STARTPTS",
                channel_filter,
                "aformat=sample_fmts=fltp",
            )
        )
        return ",".join(filters)

    def build(
        self,
        plan: RenderPlan,
        manifest_paths: Path | Mapping[str, Path],
        *,
        software_fallback: bool = False,
    ) -> list[str]:
        copy_video = plan.video_processing.method is VideoMethod.COPY
        if copy_video and software_fallback:
            raise ValueError("video stream copy has no software fallback")
        filters = [] if copy_video else _video_filter(plan.video)
        placements = plan.external_placements
        camera_audio_input = self.camera_audio_input(plan)
        if plan.mode is RenderMode.FALLBACK:
            fallback_filters, audio_label = self._fallback_audio_filters(plan, placements, camera_audio_input)
            filters.extend(fallback_filters)
        else:
            external_chain = self._external_audio_chain(
                plan,
                include_component_volume=True,
                lead_silence_seconds=placements[0].lead_silence_seconds,
            )
            filters.append(f"[1:a:0]{placements[0].preroll_filter}{external_chain}[external]")
            audio_label = "[external]"
            if plan.mode is RenderMode.MIX:
                filters.extend(
                    [
                        f"[{camera_audio_input}:a:0]{self._camera_audio_chain(plan)}[camera]",
                        _MIX_AUDIO_FILTER,
                    ]
                )
                audio_label = "[mixed]"
            if plan.audio_level_policy is not None:
                if plan.output_audio_gain_db is None:
                    raise ValueError("loudness-safe render requires measured static gain")
                filters.append(f"{audio_label}volume={format_ffmpeg_number(plan.output_audio_gain_db)}dB[aout]")
                audio_label = "[aout]"

        command = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostats",
            "-y" if plan.overwrite else "-n",
            *self._video_input_arguments(plan),
        ]
        input_placements = placements if plan.mode is RenderMode.FALLBACK else placements[:1]
        for placement in input_placements:
            command.extend(placement.input_arguments(self._manifest_path(manifest_paths, placement.segment.session.id)))
        if camera_audio_input > 0:
            command.extend(self._video_input_arguments(plan))
        command.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                "0:v:0" if copy_video else "[vout]",
                "-map",
                audio_label,
                *self._video_output_options(plan, software_fallback=software_fallback),
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-ar",
                "48000",
            ]
        )
        if software_fallback:
            command.extend(["-preset", "medium"])
        command.extend(["-movflags", "+faststart", str(plan.output_path)])
        return command

    @staticmethod
    def _video_input_arguments(plan: RenderPlan) -> list[str]:
        return ["-fflags", "+genpts", "-i", str(plan.video.path)]

    @staticmethod
    def _video_output_options(plan: RenderPlan, *, software_fallback: bool) -> list[str]:
        if plan.video_processing.method is VideoMethod.COPY:
            # 복사 판정이 hvc1/avc1 태그만 허용한다. FFmpeg는 스트림 복사에서 유효한 원본 태그를 보통 유지하지만,
            # 판정 근거와 같은 태그를 명시해 FFmpeg 버전별 muxer 기본값(HEVC는 hev1)에 의존하지 않는다.
            return ["-c:v", "copy", "-tag:v", str(plan.video.video_codec_tag)]
        return [
            "-c:v",
            "libx265" if software_fallback else "hevc_videotoolbox",
            "-b:v",
            "50M",
            "-pix_fmt",
            "yuv420p10le" if software_fallback else "p010le",
            "-fps_mode:v",
            "passthrough",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-color_range",
            "tv",
            "-tag:v",
            "hvc1",
        ]

    def build_audio_analysis(
        self,
        plan: RenderPlan,
        manifest_paths: Path | Mapping[str, Path],
    ) -> list[str]:
        """실제 replace 또는 mix 신호를 최종 gain 적용 전 float 상태로 측정한다."""

        if plan.audio_level_policy is None:
            raise ValueError("audio analysis requires audio_level_policy")
        if plan.mode not in {RenderMode.REPLACE, RenderMode.MIX}:
            raise ValueError("audio analysis requires replace or mix mode")
        placement = plan.external_placements[0]
        command = [
            self.ffmpeg_path,
            "-hide_banner",
            "-nostats",
            "-xerror",
            "-err_detect",
            "explode",
        ]
        if plan.mode is RenderMode.MIX:
            command.extend(("-i", str(plan.video.path)))
        command.extend(placement.input_arguments(self._manifest_path(manifest_paths, placement.segment.session.id)))
        external_input = 1 if plan.mode is RenderMode.MIX else 0
        external_chain = self._external_audio_chain(
            plan,
            include_component_volume=plan.mode is RenderMode.MIX,
            lead_silence_seconds=placement.lead_silence_seconds,
        )
        analysis_filters = [f"[{external_input}:a:0]{placement.preroll_filter}{external_chain}[external]"]
        measured_input = "[external]"
        if plan.mode is RenderMode.MIX:
            analysis_filters.extend(
                (
                    f"[0:a:0]{self._camera_audio_chain(plan)}[camera]",
                    _MIX_AUDIO_FILTER,
                )
            )
            measured_input = "[mixed]"
        analysis_filters.append(
            f"{measured_input}aformat=sample_fmts=fltp,ebur128=peak=sample+true:framelog=quiet[measured]"
        )
        command.extend(
            [
                "-filter_complex",
                ";".join(analysis_filters),
                "-map",
                "[measured]",
                "-f",
                "null",
                "-",
            ]
        )
        return command

    def build_output_audio_analysis(self, output_path: Path) -> list[str]:
        """최종 AAC를 오류 즉시 중단 모드로 재디코딩해 EBU R128 측정한다."""

        return [
            self.ffmpeg_path,
            "-hide_banner",
            "-nostats",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(output_path),
            "-map",
            "0:a:0",
            "-af",
            "aformat=sample_fmts=fltp,ebur128=peak=sample+true:framelog=quiet",
            "-f",
            "null",
            "-",
        ]

    def build_video_check(self, plan: RenderPlan) -> list[str]:
        """렌더가 읽은 카메라 스트림만 디코딩하지 않고 끝까지 다시 읽는다."""

        audio = [] if plan.mode is RenderMode.REPLACE else ["-map", "0:a:0"]
        return [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostats",
            *self._video_input_arguments(plan),
            "-map",
            "0:v:0",
            *audio,
            "-c",
            "copy",
            "-f",
            "null",
            "-",
        ]

    def build_recording_check(
        self,
        placement: _ExternalPlacement,
        read_seconds: float,
        manifest_paths: Path | Mapping[str, Path],
    ) -> list[str]:
        """렌더가 읽은 녹음 구간을 다시 디코딩하고 실제로 읽은 길이를 `-progress`로 출력한다.

        렌더와 같은 위치부터 읽는다. 탐색 위치가 다르면 렌더가 지나지 않은 조각의 손상까지 만날 수 있다.
        """

        preroll_filter = placement.preroll_filter.removesuffix(",")
        return [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostats",
            "-progress",
            "pipe:1",
            *placement.input_arguments(self._manifest_path(manifest_paths, placement.segment.session.id)),
            "-map",
            "0:a:0",
            *(["-af", preroll_filter] if preroll_filter else []),
            "-t",
            format_ffmpeg_number(read_seconds + _RECORDING_CHECK_LOOKAHEAD_SECONDS),
            "-f",
            "null",
            "-",
        ]

    @staticmethod
    def _manifest_path(manifest_paths: Path | Mapping[str, Path], session_id: str) -> Path:
        if isinstance(manifest_paths, Path):
            return manifest_paths
        try:
            return manifest_paths[session_id]
        except KeyError as exc:
            raise ValueError(f"Missing concat manifest for session: {session_id}") from exc

    @staticmethod
    def _fallback_audio_filters(
        plan: RenderPlan,
        placements: tuple[_ExternalPlacement, ...],
        camera_audio_input: int,
    ) -> tuple[list[str], str]:
        if not placements:
            raise ValueError("fallback mode requires at least one render segment")
        fade = min(
            plan.crossfade_seconds,
            min(placement.segment.duration_seconds / 2 for placement in placements),
        )
        filters: list[str] = []
        labels: list[str] = []
        cursor = 0.0
        part_index = 0
        audio_start = plan.video.audio_start_seconds
        # 카메라음 구간은 출력 시각으로 자르므로 첫 샘플을 출력 시작 시각으로 옮긴 뒤 자른다.
        camera_prefix = f"{delay_filter(audio_start)}," if audio_start > 0 else ""

        def add_camera(start: float, end: float) -> None:
            nonlocal part_index
            if end <= start:
                return
            label = f"part{part_index}"
            filters.append(
                f"[{camera_audio_input}:a:0]{camera_prefix}atrim=start={format_ffmpeg_number(start)}:end={format_ffmpeg_number(end)},"
                "asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,"
                f"volume={format_ffmpeg_number(plan.camera_audio_volume)}[{label}]"
            )
            labels.append(f"[{label}]")
            part_index += 1

        for segment_index, placement in enumerate(placements, start=1):
            if placement.output_start_seconds > cursor or segment_index > 1:
                camera_start = max(0.0, cursor - (fade if segment_index > 1 else 0.0))
                camera_end = min(
                    plan.video.duration_seconds,
                    placement.output_start_seconds + fade,
                )
                add_camera(camera_start, camera_end)

            label = f"part{part_index}"
            lead_filter = (
                f"{delay_filter(placement.lead_silence_seconds)}," if placement.lead_silence_seconds > 0 else ""
            )
            filters.append(
                f"[{segment_index}:a:0]{placement.preroll_filter}"
                f"volume={format_ffmpeg_number(plan.external_audio_volume)},"
                "aresample=48000,aformat=channel_layouts=stereo,"
                f"atempo={format_ffmpeg_number(placement.segment.tempo_ratio)},"
                f"{lead_filter}"
                f"atrim=duration={format_ffmpeg_number(placement.duration_seconds)},"
                f"asetpts=PTS-STARTPTS[{label}]"
            )
            labels.append(f"[{label}]")
            part_index += 1
            cursor = placement.output_end_seconds

        if cursor < plan.video.duration_seconds:
            add_camera(max(0.0, cursor - fade), plan.video.duration_seconds)

        current_label = labels[0]
        if len(labels) > 1 and fade > 0:
            for index, next_label in enumerate(labels[1:], start=1):
                output_label = f"fade{index}"
                filters.append(
                    f"{current_label}{next_label}acrossfade=d={format_ffmpeg_number(fade)}:c1=tri:c2=tri[{output_label}]"
                )
                current_label = f"[{output_label}]"
        elif len(labels) > 1:
            filters.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[concatenated]")
            current_label = "[concatenated]"

        filters.append(f"{current_label}apad,atrim=duration={format_ffmpeg_number(plan.video.duration_seconds)}[aout]")
        return filters, "[aout]"


@dataclass(frozen=True, slots=True)
class RenderedOutput:
    """최종 파일과 선택적으로 수행된 음량 검증 결과."""

    output_path: Path
    audio_levels: AudioLevelReport | None = None


def _run_ffmpeg(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return run_command(command, timeout=timeout)
    except CommandStalledError as exc:
        raise RenderStalledError(str(exc)) from exc


def _analysis_failure(summary: str, error: Exception) -> str:
    """음량 분석 실패의 사유. 멈춘 FFmpeg는 할 일이 다르므로 리포트의 `reason`에서 바로 구분되게 한다."""

    return str(error) if isinstance(error, RenderStalledError) else summary


class FFmpegAudioAnalyzer:
    """FFmpeg EBU R128과 ffprobe를 이용한 렌더 전후 오디오 측정기."""

    def __init__(
        self,
        command_builder: FFmpegCommandBuilder | None = None,
        *,
        ffprobe_path: str = "ffprobe",
    ) -> None:
        self.command_builder = command_builder or FFmpegCommandBuilder()
        self.ffprobe_path = ffprobe_path

    @staticmethod
    def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
        return _run_ffmpeg(command)

    @staticmethod
    def _decoder_error(result: subprocess.CompletedProcess[str]) -> str | None:
        if result.returncode == 0:
            return None
        lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
        for line in reversed(lines):
            lowered = line.casefold()
            if "error" in lowered or "invalid" in lowered:
                return line
        return " | ".join(lines[-3:]) if lines else f"FFmpeg exited with code {result.returncode}"

    @classmethod
    def _metrics(
        cls,
        result: subprocess.CompletedProcess[str],
        *,
        channels: int,
        sample_rate: int,
        duration_seconds: float,
        codec: str,
    ) -> AudioLevelMetrics:
        try:
            measured = parse_ebur128_summary(result.stderr)
        except ValueError as exc:
            diagnostic = cls._decoder_error(result) or str(exc)
            raise RenderError(f"Failed to measure audio levels: {diagnostic}") from exc
        return AudioLevelMetrics(
            channels=channels,
            sample_rate=sample_rate,
            integrated_loudness_lufs=measured.integrated_loudness_lufs,
            loudness_range_lu=measured.loudness_range_lu,
            sample_peak_dbfs=measured.sample_peak_dbfs,
            true_peak_dbtp=measured.true_peak_dbtp,
            duration_seconds=duration_seconds,
            codec=codec,
            decoder_error=cls._decoder_error(result),
        )

    def measure_render_input(
        self,
        plan: RenderPlan,
        manifest_paths: Path | Mapping[str, Path],
    ) -> AudioLevelMetrics:
        chunk = plan.session.chunks[0]
        result = self._run(self.command_builder.build_audio_analysis(plan, manifest_paths))
        return self._metrics(
            result,
            channels=self.command_builder.expected_output_channels(plan),
            sample_rate=48_000 if plan.mode is RenderMode.MIX else chunk.sample_rate,
            duration_seconds=plan.video.duration_seconds,
            codec="float_mix" if plan.mode is RenderMode.MIX else chunk.codec,
        )

    def measure_output(self, output_path: Path) -> AudioLevelMetrics:
        probe = self._run(
            [
                self.ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=channels,sample_rate,duration,codec_name:format=duration",
                "-of",
                "json",
                str(output_path),
            ]
        )
        if probe.returncode != 0:
            diagnostic = self._decoder_error(probe) or "ffprobe failed"
            raise RenderError(f"Failed to probe rendered audio: {diagnostic}")
        try:
            payload = json.loads(probe.stdout)
            streams = payload["streams"]
            stream = streams[0]
            raw_format = payload["format"]
            channels = int(stream["channels"])
            sample_rate = int(stream["sample_rate"])
            raw_duration = stream.get("duration") or raw_format.get("duration")
            if raw_duration is None:
                raise KeyError("duration")
            duration_seconds = float(raw_duration)
            codec = str(stream["codec_name"])
        except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RenderError("Invalid ffprobe payload for rendered audio") from exc
        result = self._run(self.command_builder.build_output_audio_analysis(output_path))
        return self._metrics(
            result,
            channels=channels,
            sample_rate=sample_rate,
            duration_seconds=duration_seconds,
            codec=codec,
        )


def _raise_for_output_target(output_path: Path, sources: SourceMediaIndex) -> None:
    reason = output_target_reason(output_path, sources)
    if reason is not None:
        raise ValueError(reason)


def _publish_new_output(temp_output: Path, output_path: Path) -> None:
    """`--overwrite`가 없으면 렌더 중 같은 이름으로 생긴 파일도 교체하지 않고 temp_output을 공개한다.

    표준 라이브러리에는 대상을 교체하지 않는 이름 변경이 없다. 그래서 `O_EXCL`로 출력 이름을 먼저 차지한 뒤
    그 빈 자리만 원자 교체한다. 하드 링크로 공개하는 방법은 exFAT처럼 링크를 지원하지 않는 외장 디스크에서
    실패한다. 차지한 뒤 교체 전까지 다른 프로세스가 그 자리를 교체하는 경쟁은 막지 못한다. 다만 공개에 실패하면
    차지한 자리와 같은 파일일 때만 되돌려 그 사이 다른 프로세스가 원자 교체로 둔 파일은 지우지 않는다. 같은 자리에
    직접 덮어쓴 내용은 성공한 공개와 마찬가지로 보호하지 못한다.
    """

    try:
        descriptor = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise FileExistsError(f"Output already exists: {output_path}") from exc
    try:
        placeholder = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    try:
        temp_output.replace(output_path)
    except OSError:
        if file_identity(output_path) == (placeholder.st_dev, placeholder.st_ino):
            output_path.unlink(missing_ok=True)
        raise


# 렌더에서 카메라가 아닌 입력만 concat demuxer로 읽으므로, 카메라 소리 입력을 뺀 이 문맥의 오류는 모두 녹음 읽기
# 오류다. 오류 문구는 원인과 FFmpeg 버전마다 달라 보지 않는다. 그룹은 입력의 번호이며, FFmpeg 8이 번호 없이 남기는 조각
# 열기 실패에서는 비어 있다.
_RECORDING_ERROR_LINE = re.compile(r"^\[(?:in#([1-9]\d*)|in#0/concat|concat)[/ ]", re.MULTILINE)
# 카메라 입력을 끝까지 읽지 못한 FFmpeg는 이 문맥의 오류를 남긴다. 원래 손상된 영상도 같은 오류를 남긴다.
_INPUT_ERROR_LINE = re.compile(r"^\[in#(\d+)[/ ]", re.MULTILINE)
# FFmpeg는 패킷을 미리 읽어 영상이 끝난 뒤의 녹음 오류도 만난다. 다시 읽을 때 이만큼 더 읽어 그런 오류인지 구분한다.
_RECORDING_CHECK_LOOKAHEAD_SECONDS = 10.0
# 녹음 시작 위치와 resampling의 반올림 오차. 어떤 형식의 한 프레임보다도 짧다.
_RECORDING_CHECK_TOLERANCE_SECONDS = 0.005
_RECORDING_CHECK_TIMEOUT_SECONDS = 600.0
_ADTS_HEADER_BYTES = 7


def _open_source(path: Path) -> BinaryIO | None:
    try:
        return path.open("rb", buffering=0)
    except OSError:
        return None  # 열 수 없는 이유는 FFmpeg가 오류로 남긴다.


def _is_readable(path: Path) -> bool:
    try:
        with path.open("rb") as file:
            file.read(1)
    except OSError:
        return False
    return True


def _has_video_error(stderr: str, *camera_inputs: int) -> bool:
    return any(int(number) in camera_inputs for number in _INPUT_ERROR_LINE.findall(stderr))


def _progress_seconds(progress: str) -> float:
    """`-progress` 출력의 마지막 재생 위치. 출력한 소리가 없으면 0이다."""

    positions: list[str] = re.findall(r"^out_time_us=(-?\d+)$", progress, re.MULTILINE)
    return int(positions[-1]) / 1_000_000 if positions else 0.0


class FFmpegRenderer:
    """임시 출력 후 원자적 교체와 libx265 폴백을 수행한다."""

    def __init__(
        self,
        command_builder: FFmpegCommandBuilder | None = None,
        audio_analyzer: FFmpegAudioAnalyzer | None = None,
    ) -> None:
        self.command_builder = command_builder or FFmpegCommandBuilder()
        self.audio_analyzer = audio_analyzer or FFmpegAudioAnalyzer(self.command_builder)

    @staticmethod
    def _run(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        return _run_ffmpeg(command, timeout)

    def render(self, plan: RenderPlan) -> Path:
        return self.render_with_report(plan).output_path

    def _raise_for_unread_video(
        self,
        plan: RenderPlan,
        source: BinaryIO | None,
        result: subprocess.CompletedProcess[str],
    ) -> None:
        """원본 영상을 읽다 실패해 중간에서 잘린 렌더를 실패로 처리한다.

        FFmpeg는 이때도 영상이 끝난 것으로 보고 종료 코드 0을 낸다. 끝이 잘린 파일처럼 원래 손상된 영상도 같은 오류를
        남기므로, 렌더 전에 열어 둔 source와 다시 읽은 결과로 구분해 손상된 영상은 읽은 만큼 렌더한다.
        """

        stderr = result.stderr.strip()
        if _has_video_error(stderr, 0, self.command_builder.camera_audio_input(plan)):
            # 볼륨이 분리되지 않은 채 잠깐 난 오류는 source로 알 수 없지만 다시 읽을 때는 나지 않는다.
            unread = not reads_to_end(source) or not self._video_error_repeats(plan)
        else:
            # 영상의 머리를 읽지 못한 FFmpeg는 이 문맥의 오류 없이 스트림을 찾지 못했다고만 남기고 끝나기도 한다.
            unread = bool(stderr) and source is not None and not is_still_readable(source)
        if unread:
            raise RenderError(f"Source video could not be read to the end: {stderr}")

    def _video_error_repeats(self, plan: RenderPlan) -> bool:
        # 렌더가 읽은 만큼 다시 읽으므로 큰 영상이 새로 실패하지 않도록 렌더처럼 전체 시간을 제한하지 않는다.
        check = self._run(self.command_builder.build_video_check(plan))
        return check.returncode != 0 or _has_video_error(check.stderr, 0)

    def _raise_for_unread_recording(
        self,
        plan: RenderPlan,
        manifest_paths: Mapping[str, Path],
        result: subprocess.CompletedProcess[str],
    ) -> None:
        """녹음을 읽다 실패해 소리가 빠진 렌더를 실패로 처리한다.

        FFmpeg는 입력을 읽다 실패해도 그 입력이 끝난 것으로 보고 종료 코드 0을 내며, 남은 구간은 `apad`가 무음으로
        채운다. `-xerror`는 소리를 잃지 않는 디코딩 오류와 카메라의 오류까지 실패로 만들어 렌더에 쓰지 않는다.
        """

        stderr = result.stderr.strip()
        camera_audio_input = str(self.command_builder.camera_audio_input(plan))
        failed_inputs = set(_RECORDING_ERROR_LINE.findall(stderr)) - {camera_audio_input}
        if failed_inputs:
            unread = self._recording_audio_is_missing(plan, manifest_paths, failed_inputs)
        else:
            # 오류 문맥의 이름이 바뀐 FFmpeg에서도 볼륨이 분리된 녹음을 성공으로 남기지 않는다.
            chunks = (chunk for segment in plan.resolved_segments for chunk in segment.session.chunks)
            unread = result.returncode == 0 and bool(stderr) and not all(_is_readable(chunk.path) for chunk in chunks)
        if unread:
            raise RenderError(f"Recorder audio could not be read to the end: {stderr}")

    def _recording_audio_is_missing(
        self,
        plan: RenderPlan,
        manifest_paths: Mapping[str, Path],
        failed_inputs: set[str],
    ) -> bool:
        """읽기 오류가 난 렌더의 녹음을 다시 읽어, 필요한 소리가 빠졌는지 확인한다.

        렌더의 N번 입력은 N번째 배치다. 번호가 없는 오류는 어느 배치의 것인지 알 수 없어 모든 배치를 확인한다.
        """

        error_repeated = False
        for number, (placement, read_seconds) in enumerate(plan.recording_reads, start=1):
            input_failed = str(number) in failed_inputs
            if not input_failed and "" not in failed_inputs:
                continue
            command = self.command_builder.build_recording_check(placement, read_seconds, manifest_paths)
            try:
                check = self._run(command, timeout=_RECORDING_CHECK_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                return True
            if check.returncode == 0 and _RECORDING_ERROR_LINE.search(check.stderr) is None:
                # 다시 읽을 때 나지 않는 오류는 볼륨이 잠시 끊겼다 돌아온 것이다. 렌더에서 어디까지 읽었는지 알 수 없다.
                if input_failed:
                    return True
                continue
            error_repeated = True
            missing_seconds = read_seconds - _progress_seconds(check.stdout)
            if missing_seconds > _RECORDING_CHECK_TOLERANCE_SECONDS and not self._ends_with_partial_adts_header(
                placement.segment.session, manifest_paths
            ):
                return True
        # 번호 없는 오류가 어느 배치에서도 다시 나지 않으면 마찬가지로 잠시 끊긴 것이다.
        return not error_repeated

    def _ends_with_partial_adts_header(self, session: RecordingSession, manifest_paths: Mapping[str, Path]) -> bool:
        """마지막 조각을 끝까지 읽은 뒤 ADTS 프레임 머리보다 짧은 조각만 남았는지 확인한다.

        FFmpeg는 이 조각을 파일 끝이 아니라 읽기 오류로 처리하지만 잃은 소리는 없다. ADTS 길이는 추정값이라 이때 읽은
        길이가 계획보다 짧을 수 있다.
        """

        last = session.chunks[-1]
        if last.codec != "aac":
            return False
        command = [
            self.audio_analyzer.ffprobe_path,
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-select_streams",
            "a:0",
            "-show_entries",
            "packet=size,pos",
            "-of",
            "csv=p=0",
            str(manifest_paths[session.id]),
        ]
        try:
            last_packet = self._run(command, timeout=_RECORDING_CHECK_TIMEOUT_SECONDS).stdout.split()[-1]
            read_bytes = sum(int(value) for value in last_packet.split(","))
            return 0 < last.path.stat().st_size - read_bytes < _ADTS_HEADER_BYTES
        except IndexError, ValueError, OSError, subprocess.TimeoutExpired:
            return False

    def _run_encoders(self, plan: RenderPlan, manifest_paths: Mapping[str, Path]) -> None:
        """임시 출력을 만들고, 실패하거나 입력을 끝까지 읽지 못했으면 RenderError를 낸다."""

        source = _open_source(plan.video.path)
        with source or nullcontext():
            primary = self._run(self.command_builder.build(plan, manifest_paths))
            # 입력을 읽지 못한 실패는 다시 인코딩해도 같으므로 libx265로 넘기지 않는다.
            self._raise_for_unread_recording(plan, manifest_paths, primary)
            self._raise_for_unread_video(plan, source, primary)
            if primary.returncode == 0:
                return
            plan.output_path.unlink(missing_ok=True)
            if plan.video_processing.method is VideoMethod.COPY:
                # 복사 판정은 렌더 전에 확정한다. 실행 실패를 재인코딩으로 숨기지 않는다.
                raise RenderError(f"FFmpeg video stream copy failed: {primary.stderr.strip()}")
            software = self._run(self.command_builder.build(plan, manifest_paths, software_fallback=True))
            self._raise_for_unread_recording(plan, manifest_paths, software)
            self._raise_for_unread_video(plan, source, software)
            if software.returncode != 0:
                raise RenderError(f"FFmpeg render failed with VideoToolbox and libx265: {software.stderr.strip()}")

    def render_with_report(self, plan: RenderPlan) -> RenderedOutput:
        sources = SourceMediaIndex.from_paths(
            (plan.video.path,),
            dict.fromkeys(chunk.path for segment in plan.resolved_segments for chunk in segment.session.chunks),
        )
        _raise_for_output_target(plan.output_path, sources)
        # 끊어진 링크도 공개 단계에서 기존 출력으로 거부되므로 렌더 전에 같은 기준으로 확인한다.
        if os.path.lexists(plan.output_path) and not plan.overwrite:
            raise FileExistsError(f"Output already exists: {plan.output_path}")
        plan.output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_output = plan.output_path.with_name(f".{plan.output_path.stem}.{uuid4().hex}.tmp{plan.output_path.suffix}")
        temp_plan = replace(plan, output_path=temp_output, overwrite=True)
        audio_levels: AudioLevelReport | None = None

        try:
            with tempfile.TemporaryDirectory(prefix="recordersync-") as temp_dir:
                session_by_id = {segment.session.id: segment.session for segment in plan.resolved_segments}
                manifest_paths: dict[str, Path] = {}
                for index, (session_id, session) in enumerate(session_by_id.items(), start=1):
                    manifest_path = Path(temp_dir) / f"audio-concat-{index}.txt"
                    manifest_path.write_text(build_concat_manifest(session), encoding="utf-8")
                    manifest_paths[session_id] = manifest_path

                effective_plan = temp_plan
                if plan.audio_level_policy is not None:
                    try:
                        input_metrics = self.audio_analyzer.measure_render_input(plan, manifest_paths)
                    except (RenderError, ValueError) as exc:
                        audio_levels = AudioLevelReport(
                            plan.audio_level_policy,
                            validation_failures=(f"input analysis error: {exc}",),
                        )
                        raise AudioLevelRenderError(
                            _analysis_failure("Input audio analysis failed", exc),
                            audio_levels,
                        ) from exc
                    decision = decide_static_gain(input_metrics, plan.audio_level_policy)
                    audio_levels = AudioLevelReport(plan.audio_level_policy, input_metrics, decision)
                    if input_metrics.decoder_error is not None:
                        audio_levels = replace(
                            audio_levels,
                            validation_failures=(f"decoder error: {input_metrics.decoder_error}",),
                        )
                        raise AudioLevelRenderError(
                            "Input audio analysis failed",
                            audio_levels,
                        )
                    if decision.applied_gain_db is None:
                        audio_levels = replace(
                            audio_levels,
                            validation_failures=("loudness target conflicts with true-peak ceiling",),
                        )
                        raise AudioLevelRenderError(
                            "Loudness target conflicts with true-peak ceiling",
                            audio_levels,
                        )
                    effective_plan = replace(temp_plan, output_audio_gain_db=decision.applied_gain_db)

                try:
                    self._run_encoders(effective_plan, manifest_paths)
                    if not temp_output.is_file():
                        raise RenderError("FFmpeg reported success but produced no output file")
                except RenderError as exc:
                    if audio_levels is None:
                        raise
                    audio_levels = replace(
                        audio_levels,
                        validation_failures=(f"render error: {exc}",),
                    )
                    raise AudioLevelRenderError(str(exc), audio_levels) from exc

                if audio_levels is not None:
                    try:
                        output_metrics = self.audio_analyzer.measure_output(temp_output)
                    except RenderError as exc:
                        failed_report = replace(
                            audio_levels,
                            validation_failures=(f"decoder error: {exc}",),
                        )
                        raise AudioLevelRenderError(
                            _analysis_failure("Final AAC validation failed", exc),
                            failed_report,
                        ) from exc
                    policy = audio_levels.policy
                    failures = validate_output_metrics(
                        output_metrics,
                        policy,
                        expected_channels=self.command_builder.expected_output_channels(plan),
                        expected_duration_seconds=plan.video.duration_seconds,
                    )
                    audio_levels = replace(
                        audio_levels,
                        output_metrics=output_metrics,
                        validation_failures=failures,
                    )
                    if failures:
                        raise AudioLevelRenderError(
                            "Final AAC validation failed",
                            audio_levels,
                        )
            # 렌더 중 원본 폴더에 같은 이름의 영상이나 출력 자리에 폴더가 생겼을 수 있으므로 공개 직전에 다시 확인한다.
            _raise_for_output_target(plan.output_path, sources)
            try:
                if plan.overwrite:
                    temp_output.replace(plan.output_path)
                else:
                    _publish_new_output(temp_output, plan.output_path)
            except FileExistsError:
                raise
            except OSError as exc:
                # 공간 부족이나 확인 뒤 생긴 폴더처럼 공개 단계의 실패가 배치를 멈추지 않도록 영상별 오류로 남긴다.
                raise RenderError(f"Failed to publish output: {exc}") from exc
            return RenderedOutput(plan.output_path, audio_levels)
        finally:
            temp_output.unlink(missing_ok=True)
