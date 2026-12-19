"""원본 영상 스트림 복사와 재인코딩 중 처리 방식을 고르는 순수 정책."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from recordersync.media import VideoInfo


class VideoMode(StrEnum):
    """사용자가 요청한 영상 처리 방식."""

    AUTO = "auto"
    COPY = "copy"
    ENCODE = "encode"


class VideoMethod(StrEnum):
    """렌더가 실제로 사용하는 영상 처리 방식."""

    COPY = "copy"
    ENCODE = "encode"


class VideoDecisionReason(StrEnum):
    """처리 방식 판정의 기계 판독용 사유."""

    COMPATIBLE_STREAM = "compatible_stream"
    ENCODE_REQUESTED = "encode_requested"
    UNSUPPORTED_CONTAINER = "unsupported_container"
    UNSUPPORTED_CODEC = "unsupported_codec"
    ROTATION_REQUIRED = "rotation_required"
    HDR_CONVERSION_REQUIRED = "hdr_conversion_required"
    UNSUPPORTED_COLOR = "unsupported_color"


@dataclass(frozen=True, slots=True)
class VideoProcessingDecision:
    """요청한 방식, 실제 방식과 사유. 복사를 요청했지만 불가능하면 method는 None이다."""

    requested_mode: VideoMode
    method: VideoMethod | None
    reason: VideoDecisionReason


# ffprobe는 MOV, MP4, M4V를 같은 ISO BMFF demuxer 이름으로 보고한다. MPEG-TS의 시작 시각·불연속,
# Matroska 계열 코덱의 MP4 호환성은 검증하지 않았으므로 복사 대상에서 제외한다.
_ISO_BMFF_DEMUXERS = frozenset({"mov", "mp4"})
# MP4 출력에 그대로 담을 수 있는 코덱과 sample entry 조합. hev1은 parameter set이 비트스트림 안에
# 있을 수 있어 Apple 재생기가 요구하는 hvc1로 태그만 바꾸면 규격을 벗어날 수 있다.
_COPYABLE_CODEC_TAGS = frozenset({("hevc", "hvc1"), ("h264", "avc1")})
_HDR_TRANSFERS = frozenset({"arib-std-b67", "smpte2084"})
# 지정되지 않은 색 정보는 기존 인코딩 경로도 BT.709로 간주한다. 색 범위(pc/tv)는 화소값 변환
# 없이 원본 그대로 보존하는 대상이므로 판정에 사용하지 않는다.
_BT709_OR_UNSPECIFIED = frozenset({None, "bt709", "unknown"})

_COPY_UNAVAILABLE_PREFIX = "Video stream copy is not possible: "
_COPY_FAILURE_DESCRIPTIONS = {
    VideoDecisionReason.UNSUPPORTED_CONTAINER: "the source container is not identified as MOV or MP4",
    VideoDecisionReason.UNSUPPORTED_CODEC: "the source video is not identified as HEVC (hvc1) or H.264 (avc1)",
    VideoDecisionReason.ROTATION_REQUIRED: "the source video requires display rotation or flip",
    VideoDecisionReason.HDR_CONVERSION_REQUIRED: "the source video requires HDR to SDR conversion",
    VideoDecisionReason.UNSUPPORTED_COLOR: "the source color primaries or matrix are not BT.709",
}


def _copy_blocker(video: VideoInfo) -> VideoDecisionReason | None:
    demuxers = set((video.container_format or "").split(","))
    if not demuxers >= _ISO_BMFF_DEMUXERS:
        return VideoDecisionReason.UNSUPPORTED_CONTAINER
    if (video.video_codec, video.video_codec_tag) not in _COPYABLE_CODEC_TAGS:
        return VideoDecisionReason.UNSUPPORTED_CODEC
    if video.has_display_transform:
        return VideoDecisionReason.ROTATION_REQUIRED
    if video.color_transfer in _HDR_TRANSFERS:
        return VideoDecisionReason.HDR_CONVERSION_REQUIRED
    if video.color_primaries not in _BT709_OR_UNSPECIFIED or video.color_space not in _BT709_OR_UNSPECIFIED:
        return VideoDecisionReason.UNSUPPORTED_COLOR
    return None


def decide_video_processing(video: VideoInfo, mode: VideoMode) -> VideoProcessingDecision:
    """probe 메타데이터만으로 렌더 전에 영상 처리 방식을 확정한다."""

    if mode is VideoMode.ENCODE:
        return VideoProcessingDecision(mode, VideoMethod.ENCODE, VideoDecisionReason.ENCODE_REQUESTED)
    blocker = _copy_blocker(video)
    if blocker is None:
        return VideoProcessingDecision(mode, VideoMethod.COPY, VideoDecisionReason.COMPATIBLE_STREAM)
    if mode is VideoMode.COPY:
        return VideoProcessingDecision(mode, None, blocker)
    return VideoProcessingDecision(mode, VideoMethod.ENCODE, blocker)


def copy_unavailable_message(reason: VideoDecisionReason) -> str:
    """복사를 명시했지만 불가능한 영상의 리포트 사유."""

    description = _COPY_FAILURE_DESCRIPTIONS.get(reason)
    if description is None:
        raise ValueError(f"{reason.value} is not a copy failure reason")
    return f"{_COPY_UNAVAILABLE_PREFIX}{description}"
