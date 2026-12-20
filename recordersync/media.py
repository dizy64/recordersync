"""미디어 파일 탐색과 FFmpeg/ffprobe 어댑터."""

from __future__ import annotations

import json
import math
import os
import stat
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from recordersync.matching import FeatureTimeline, FloatArray, build_multiband_features
from recordersync.models import AudioChunk, RecordingSession
from recordersync.sessions import natural_sort_key

SUPPORTED_AUDIO_EXTENSIONS = frozenset({".aac", ".aif", ".aiff", ".flac", ".m4a", ".mp3", ".wav", ".wave"})
SUPPORTED_VIDEO_EXTENSIONS = frozenset({".avi", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mts", ".webm"})
SUPPORTED_MEDIA_EXTENSIONS = SUPPORTED_AUDIO_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS

FFPROBE_TIMEOUT_SECONDS = 30.0
# Matroska 오디오 시작 시각을 다시 읽을 때의 탐색 상한이다. ffprobe는 이 범위에서 읽은 패킷을 메모리에 보관하므로
# 바이트 상한이 그 프로세스의 최대 메모리이기도 하다. 9MB/s보다 느린 저장소에서는 상한까지 읽기 전에
# FFPROBE_TIMEOUT_SECONDS에 닿을 수 있다. 실제 원본에서 이보다 늦게 시작하는 오디오가 확인되면 다시 정한다.
MATROSKA_AUDIO_START_ANALYZE_SECONDS = 60
MATROSKA_AUDIO_START_PROBE_BYTES = 256 * 1024 * 1024
FEATURE_EXTRACTION_TIMEOUT_SECONDS = 3_600.0
FEATURE_SAMPLE_RATE = 8_000
FEATURE_HOP_SECONDS = 0.05


class MediaError(RuntimeError):
    """미디어 탐색·디코딩·메타데이터 조회 실패."""


@dataclass(frozen=True, slots=True)
class VideoInfo:
    """렌더와 매칭에 필요한 영상 메타데이터."""

    path: Path
    duration_seconds: float
    width: int
    height: int
    has_audio: bool
    color_transfer: str | None = None
    audio_channels: int | None = None
    container_format: str | None = None
    video_codec: str | None = None
    video_codec_tag: str | None = None
    has_display_transform: bool = False
    color_primaries: str | None = None
    color_space: str | None = None
    # 카메라 오디오 첫 샘플의 출력 시각이다. 매칭은 이 샘플을 0초로 보므로 렌더가 이만큼 외부 녹음을 늦춘다.
    audio_start_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.duration_seconds <= 0:
            raise ValueError("duration_seconds must be > 0")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("video dimensions must be > 0")
        if self.audio_channels is not None and self.audio_channels <= 0:
            raise ValueError("audio_channels must be > 0")
        if not self.has_audio and self.audio_channels is not None:
            raise ValueError("audio_channels requires has_audio")
        if not math.isfinite(self.audio_start_seconds) or self.audio_start_seconds < 0:
            raise ValueError("audio_start_seconds must be a finite number >= 0")
        if self.audio_start_seconds >= self.duration_seconds:
            raise ValueError("audio_start_seconds must be < duration_seconds")
        if not self.has_audio and self.audio_start_seconds != 0:
            raise ValueError("audio_start_seconds requires has_audio")

    @property
    def is_portrait(self) -> bool:
        return self.height > self.width


def _discover_files(directory: Path, extensions: frozenset[str]) -> list[Path]:
    if not directory.is_dir():
        raise FileNotFoundError(f"Directory not found: {directory}")
    return sorted(
        (path for path in directory.iterdir() if path.is_file() and path.suffix.casefold() in extensions),
        key=lambda path: natural_sort_key(path.name),
    )


def file_identity(path: Path) -> tuple[int, int] | None:
    """심볼릭 링크를 따라간 파일 식별자. 조회할 수 없는 경로는 None이다."""
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_dev, status.st_ino


def opened_file_identity(path: Path) -> tuple[int, int] | None:
    """일반 파일이면 열어 얻은 서술자의 파일 식별자를, 그 밖에는 경로 stat 식별자를 쓴다.

    macOS의 `/dev/fd/N`은 경로 stat이 실제 파일과 다른 장치 번호를 돌려주지만 연 서술자는 실제 파일을
    가리킨다. FIFO·장치는 열었다 닫으면 기다리던 쓰는 쪽이 파이프 오류로 끝나거나 장치 상태가 바뀔 수
    있으므로 열지 않는다.
    사용자가 지정해 서술자 경로일 수 있는 리포트 경로에만 쓰고, 폴더 스캔에는 쓰지 않는다.
    """

    try:
        status = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(status.st_mode):
        return status.st_dev, status.st_ino
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        return status.st_dev, status.st_ino
    try:
        opened = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    return opened.st_dev, opened.st_ino


def is_source_media_file(
    path: Path,
    source_dirs: Iterable[Path],
    source_files: Iterable[Path] = (),
) -> bool:
    """path가 원본 파일이나 원본 폴더에 있는 지원 미디어와 같은 파일인지 판정한다.

    경로 문자열이 아니라 파일 식별자로 비교해 하드 링크와 심볼릭 링크를 함께 막는다. 이번 실행에서
    매칭하지 않은 미디어도 원본 폴더에 있으면 보호한다. 분석 리포트는 원본을 링크가 가리키는 실제
    경로로 기록하므로 그 이름에 미디어 확장자가 없을 수 있다. 그래서 source_files는 확장자와 무관하게
    비교한다. 아직 없는 경로는 교체할 원본이 없으므로 통과한다.
    """

    target = opened_file_identity(path)
    if target is None:
        return False
    if any(file_identity(source) == target for source in source_files):
        return True
    for directory in dict.fromkeys(source_dirs):
        try:
            entries = tuple(directory.iterdir())
        except OSError:
            continue
        if any(
            entry.suffix.casefold() in SUPPORTED_MEDIA_EXTENSIONS and file_identity(entry) == target
            for entry in entries
        ):
            return True
    return False


def discover_audio_files(directory: Path) -> list[Path]:
    """입력 폴더 바로 아래에서 지원 오디오를 자연 파일명 순으로 찾는다."""

    return _discover_files(directory, SUPPORTED_AUDIO_EXTENSIONS)


def discover_video_files(
    directory: Path,
    *,
    excluded_dirs: set[Path] | None = None,
) -> list[Path]:
    """입력 폴더 바로 아래에서 지원 영상을 찾는다."""

    del excluded_dirs  # 비재귀 스캔이므로 하위 출력 디렉터리는 자연스럽게 제외된다.
    return _discover_files(directory, SUPPORTED_VIDEO_EXTENSIONS)


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _first_stream(payload: dict[str, Any], stream_type: str) -> dict[str, Any] | None:
    streams = payload.get("streams", [])
    if not isinstance(streams, list):
        return None
    return next(
        (stream for stream in streams if isinstance(stream, dict) and stream.get("codec_type") == stream_type),
        None,
    )


def _optional_text(value: object) -> str | None:
    return str(value) if value not in (None, "") else None


def _has_display_transform(video_stream: dict[str, Any]) -> bool:
    """회전·반전처럼 화면에 표시할 때 적용할 변환이 있는지 판단한다.

    FFmpeg MOV/MP4 demuxer는 단위 행렬이 아닌 display matrix만 side data로 노출하므로
    각도가 0인 상하 반전도 존재 여부로 잡는다. 구형 ffprobe의 rotate 태그도 함께 본다.
    해석할 수 없는 rotate 값은 변환이 없다고 단정할 수 없으므로 변환이 있는 것으로 본다.
    """
    side_data = video_stream.get("side_data_list")
    if isinstance(side_data, list) and any(
        isinstance(item, dict) and item.get("side_data_type") == "Display Matrix" for item in side_data
    ):
        return True
    tags = video_stream.get("tags")
    raw_rotation = tags.get("rotate") if isinstance(tags, dict) else None
    if raw_rotation is None:
        return False
    try:
        return round(float(str(raw_rotation))) % 360 != 0
    except OverflowError, ValueError:
        return True


def _positive_float(value: object, field: str) -> float:
    try:
        parsed = float(str(value))
    except (TypeError, ValueError) as exc:
        raise MediaError(f"Invalid {field}: {value!r}") from exc
    if parsed <= 0:
        raise MediaError(f"Invalid {field}: {parsed}")
    return parsed


def _optional_seconds(value: object, field: str) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(str(value))
    except ValueError as exc:
        raise MediaError(f"Invalid {field}: {value!r}") from exc
    if not math.isfinite(parsed):
        raise MediaError(f"Invalid {field}: {parsed}")
    return parsed


def _audio_start_seconds(
    path: Path,
    file_format: dict[str, Any],
    video_stream: dict[str, Any],
    audio_stream: dict[str, Any] | None,
) -> float:
    """카메라 오디오 첫 샘플이 입력 컨테이너 시작에서 떨어진 시간.

    FFmpeg는 입력 시각에서 컨테이너 시작(``format.start_time``)을 빼므로 그 지점이 출력 0초다.
    시작 시각을 밝히지 않는 원본은 기존처럼 0초로 본다.
    """

    if audio_stream is None:
        return 0.0
    audio_start = _optional_seconds(audio_stream.get("start_time"), "audio start_time")
    container_start = _optional_seconds(file_format.get("start_time"), "start_time")
    if audio_start is None or container_start is None:
        return 0.0
    offset = max(0.0, audio_start - container_start)
    if offset > 0:
        # 컨테이너 길이는 오디오 끝까지 포함하므로 영상 스트림 끝과 비교한다. 마지막 프레임 뒤에 시작한 오디오는
        # 화면에 맞출 녹음이 없으니 보정하지 않고 사유를 남긴다. 영상 길이를 밝히지 않으면 컨테이너 길이 검증만 남는다.
        video_start = _optional_seconds(video_stream.get("start_time"), "video start_time")
        video_duration = _optional_seconds(video_stream.get("duration"), "video duration")
        if (
            video_start is not None
            and video_duration is not None
            and offset >= video_start - container_start + video_duration
        ):
            raise MediaError(f"Camera audio starts after the last video frame: {path}")
    return offset


def _is_matroska(file_format: dict[str, Any]) -> bool:
    # ffprobe는 MKV와 WebM을 같은 demuxer 이름 "matroska,webm"으로 보고한다.
    return "matroska" in str(file_format.get("format_name", "")).split(",")


class FFmpegTools:
    """외부 프로세스를 한 경계에 모은 FFmpeg/ffprobe 서비스."""

    def __init__(self, ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe") -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path

    def _probe(self, path: Path, *, search_window: tuple[str, ...] = ()) -> dict[str, Any]:
        command = [
            self.ffprobe_path,
            "-v",
            "error",
            *search_window,
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=FFPROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise MediaError(f"Timed out probing media: {path}") from exc
        if result.returncode != 0:
            raise MediaError(f"Failed to probe {path}: {result.stderr.strip()}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise MediaError(f"Invalid ffprobe JSON for {path}") from exc
        if not isinstance(payload, dict):
            raise MediaError(f"Invalid ffprobe payload for {path}")
        return payload

    def probe_audio(self, path: Path) -> AudioChunk:
        payload = self._probe(path)
        stream = _first_stream(payload, "audio")
        if stream is None:
            raise MediaError(f"No audio stream found: {path}")
        raw_format = payload.get("format", {})
        file_format = raw_format if isinstance(raw_format, dict) else {}
        duration = _positive_float(file_format.get("duration", stream.get("duration")), "duration")

        raw_tags = file_format.get("tags", {})
        format_tags = raw_tags if isinstance(raw_tags, dict) else {}
        raw_stream_tags = stream.get("tags", {})
        stream_tags = raw_stream_tags if isinstance(raw_stream_tags, dict) else {}
        started_at = _parse_datetime(format_tags.get("creation_time") or stream_tags.get("creation_time"))
        if started_at is None:
            stat = path.stat()
            started_at = datetime.fromtimestamp(
                float(getattr(stat, "st_birthtime", stat.st_mtime)),
                tz=UTC,
            )

        return AudioChunk(
            path=path,
            duration_seconds=duration,
            sample_rate=int(stream.get("sample_rate", 0)),
            channels=int(stream.get("channels", 0)),
            codec=str(stream.get("codec_name", "unknown")),
            started_at=started_at,
        )

    def probe_video(self, path: Path) -> VideoInfo:
        payload = self._probe(path)
        video_stream = _first_stream(payload, "video")
        if video_stream is None:
            raise MediaError(f"No video stream found: {path}")
        audio_stream = _first_stream(payload, "audio")
        audio_channels = int(audio_stream.get("channels", 0)) if audio_stream is not None else None
        if audio_channels is not None and audio_channels <= 0:
            raise MediaError(f"Invalid audio channels: {audio_channels}")
        raw_format = payload.get("format", {})
        file_format = raw_format if isinstance(raw_format, dict) else {}
        duration = _positive_float(
            file_format.get("duration", video_stream.get("duration")),
            "duration",
        )
        audio_start_seconds = _audio_start_seconds(path, file_format, video_stream, audio_stream)
        if audio_start_seconds == 0 and audio_stream is not None and _is_matroska(file_format):
            audio_start_seconds = self._matroska_audio_start_seconds(path)
        return VideoInfo(
            path=path,
            duration_seconds=duration,
            width=int(video_stream.get("width", 0)),
            height=int(video_stream.get("height", 0)),
            has_audio=audio_stream is not None,
            color_transfer=(str(video_stream["color_transfer"]) if video_stream.get("color_transfer") else None),
            audio_channels=audio_channels,
            container_format=_optional_text(file_format.get("format_name")),
            video_codec=_optional_text(video_stream.get("codec_name")),
            video_codec_tag=_optional_text(video_stream.get("codec_tag_string")),
            has_display_transform=_has_display_transform(video_stream),
            color_primaries=_optional_text(video_stream.get("color_primaries")),
            color_space=_optional_text(video_stream.get("color_space")),
            audio_start_seconds=audio_start_seconds,
        )

    def _matroska_audio_start_seconds(self, path: Path) -> float:
        """탐색 범위를 넓혀 Matroska 카메라 오디오의 시작 차이를 다시 읽는다.

        Matroska demuxer는 기본 탐색 범위(analyzeduration 5초, probesize 5MB) 안에서 첫 패킷을 읽지 못한
        스트림의 start_time을 컨테이너 시작으로 채우거나, 고비트레이트 원본에서는 모든 시작 시각을 비운다.
        넓힌 범위의 start_time은 FFmpeg 9.1에서 코덱 지연을 건너뛴 첫 디코딩 샘플 시각이고, 8.0.1에서는 첫 패킷
        시각이지만 8.0.1은 AAC priming을 디코딩하므로 AAC는 두 버전 모두 매칭 기준과 같다. 8.0.1의 Opus만 pre-skip
        (약 6.5ms)만큼 이르다. 첫 패킷을 -read_intervals로 읽는 방법은 읽기 바이트 상한을 둘 수 없어 쓰지 않는다.
        상한 안에서도 찾지 못하면 기존처럼 0이다.
        """

        payload = self._probe(
            path,
            search_window=(
                "-analyzeduration",
                str(MATROSKA_AUDIO_START_ANALYZE_SECONDS * 1_000_000),
                "-probesize",
                str(MATROSKA_AUDIO_START_PROBE_BYTES),
            ),
        )
        raw_format = payload.get("format", {})
        file_format = raw_format if isinstance(raw_format, dict) else {}
        # 같은 파일의 같은 스트림이므로 영상은 첫 probe에서 확인했다. 영상 길이는 Matroska가 보고하지 않는다.
        video_stream = _first_stream(payload, "video") or {}
        return _audio_start_seconds(path, file_format, video_stream, _first_stream(payload, "audio"))

    def extract_features(self, path: Path) -> FloatArray:
        command = [
            self.ffmpeg_path,
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(FEATURE_SAMPLE_RATE),
            "-f",
            "f32le",
            "pipe:1",
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                check=False,
                timeout=FEATURE_EXTRACTION_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise MediaError(f"Timed out extracting audio features: {path}") from exc
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            raise MediaError(f"Failed to decode audio from {path}: {stderr}")
        samples = np.frombuffer(result.stdout, dtype="<f4")
        if samples.size == 0:
            raise MediaError(f"Decoded audio is empty: {path}")
        return build_multiband_features(samples, sample_rate=FEATURE_SAMPLE_RATE)

    def build_session_timeline(self, session: RecordingSession) -> FeatureTimeline:
        features: list[FloatArray] = []
        for chunk in session.chunks:
            extracted = self.extract_features(chunk.path)
            expected_frames = max(1, round(chunk.duration_seconds / FEATURE_HOP_SECONDS))
            if extracted.shape[1] < expected_frames:
                padding = np.repeat(
                    extracted[:, -1:],
                    expected_frames - extracted.shape[1],
                    axis=1,
                )
                extracted = np.concatenate((extracted, padding), axis=1)
            elif extracted.shape[1] > expected_frames:
                extracted = extracted[:, :expected_frames]
            features.append(extracted)
        return FeatureTimeline(
            session_id=session.id,
            features=np.concatenate(features, axis=1).astype(np.float32, copy=False),
            hop_seconds=FEATURE_HOP_SECONDS,
        )
