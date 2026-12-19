"""미디어 파일 탐색과 FFmpeg/ffprobe 어댑터."""

from __future__ import annotations

import json
import math
import subprocess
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

FFPROBE_TIMEOUT_SECONDS = 30.0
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


class FFmpegTools:
    """외부 프로세스를 한 경계에 모은 FFmpeg/ffprobe 서비스."""

    def __init__(self, ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe") -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path

    def _probe(self, path: Path) -> dict[str, Any]:
        command = [
            self.ffprobe_path,
            "-v",
            "error",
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
            audio_start_seconds=_audio_start_seconds(path, file_format, video_stream, audio_stream),
        )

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
