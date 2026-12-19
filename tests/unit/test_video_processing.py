"""원본 영상 스트림 복사와 재인코딩 판정 정책 테스트."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from recordersync.media import VideoInfo
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoMode,
    copy_unavailable_message,
    decide_video_processing,
)

_ISO_BMFF_FORMAT = "mov,mp4,m4a,3gp,3g2,mj2"


def _video(**overrides: object) -> VideoInfo:
    video = VideoInfo(
        path=Path("clip.mov"),
        duration_seconds=10.0,
        width=3840,
        height=2160,
        has_audio=True,
        color_transfer="bt709",
        audio_channels=2,
        container_format=_ISO_BMFF_FORMAT,
        video_codec="hevc",
        video_codec_tag="hvc1",
        rotation_degrees=0,
        color_primaries="bt709",
        color_space="bt709",
    )
    return replace(video, **overrides)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("codec", "tag"),
    [("hevc", "hvc1"), ("h264", "avc1")],
)
def test_자동_판정은_변환이_필요_없는_HEVC와_H264를_복사한다(codec: str, tag: str) -> None:
    decision = decide_video_processing(_video(video_codec=codec, video_codec_tag=tag), VideoMode.AUTO)

    assert decision.requested_mode is VideoMode.AUTO
    assert decision.method is VideoMethod.COPY
    assert decision.reason is VideoDecisionReason.COMPATIBLE_STREAM


def test_자동_판정은_세로_픽셀_배열이어도_회전_정보가_없으면_복사한다() -> None:
    decision = decide_video_processing(_video(width=1728, height=3072), VideoMode.AUTO)

    assert decision.method is VideoMethod.COPY


@pytest.mark.parametrize("value", [None, "unknown"])
def test_자동_판정은_색_정보가_지정되지_않은_SDR을_복사한다(value: str | None) -> None:
    video = _video(color_transfer=value, color_primaries=value, color_space=value)

    decision = decide_video_processing(video, VideoMode.AUTO)

    assert decision.method is VideoMethod.COPY


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"container_format": "matroska,webm"}, VideoDecisionReason.UNSUPPORTED_CONTAINER),
        ({"container_format": "mpegts"}, VideoDecisionReason.UNSUPPORTED_CONTAINER),
        ({"container_format": None}, VideoDecisionReason.UNSUPPORTED_CONTAINER),
        ({"video_codec": "prores", "video_codec_tag": "apch"}, VideoDecisionReason.UNSUPPORTED_CODEC),
        ({"video_codec_tag": "hev1"}, VideoDecisionReason.UNSUPPORTED_CODEC),
        ({"video_codec": "h264", "video_codec_tag": "avc3"}, VideoDecisionReason.UNSUPPORTED_CODEC),
        ({"video_codec": None, "video_codec_tag": None}, VideoDecisionReason.UNSUPPORTED_CODEC),
        ({"rotation_degrees": 90}, VideoDecisionReason.ROTATION_REQUIRED),
        ({"rotation_degrees": 270}, VideoDecisionReason.ROTATION_REQUIRED),
        ({"color_transfer": "arib-std-b67"}, VideoDecisionReason.HDR_CONVERSION_REQUIRED),
        ({"color_transfer": "smpte2084"}, VideoDecisionReason.HDR_CONVERSION_REQUIRED),
        ({"color_primaries": "bt2020"}, VideoDecisionReason.UNSUPPORTED_COLOR),
        ({"color_space": "smpte170m"}, VideoDecisionReason.UNSUPPORTED_COLOR),
    ],
)
def test_자동_판정은_복사할_수_없는_입력을_사유와_함께_인코딩한다(
    overrides: dict[str, object],
    reason: VideoDecisionReason,
) -> None:
    decision = decide_video_processing(_video(**overrides), VideoMode.AUTO)

    assert decision.method is VideoMethod.ENCODE
    assert decision.reason is reason


def test_자동_판정은_여러_사유가_겹치면_컨테이너부터_결정적으로_보고한다() -> None:
    video = _video(container_format="matroska,webm", video_codec="vp9", rotation_degrees=90)

    assert decide_video_processing(video, VideoMode.AUTO).reason is VideoDecisionReason.UNSUPPORTED_CONTAINER


def test_인코딩_요청은_복사할_수_있는_입력도_인코딩한다() -> None:
    decision = decide_video_processing(_video(), VideoMode.ENCODE)

    assert decision.requested_mode is VideoMode.ENCODE
    assert decision.method is VideoMethod.ENCODE
    assert decision.reason is VideoDecisionReason.ENCODE_REQUESTED


def test_복사_요청은_호환되는_입력을_복사한다() -> None:
    decision = decide_video_processing(_video(), VideoMode.COPY)

    assert decision.method is VideoMethod.COPY
    assert decision.reason is VideoDecisionReason.COMPATIBLE_STREAM


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"rotation_degrees": 90}, VideoDecisionReason.ROTATION_REQUIRED),
        ({"color_transfer": "arib-std-b67"}, VideoDecisionReason.HDR_CONVERSION_REQUIRED),
        ({"video_codec": "prores", "video_codec_tag": "apch"}, VideoDecisionReason.UNSUPPORTED_CODEC),
    ],
)
def test_복사_요청은_복사할_수_없는_입력을_재인코딩하지_않는다(
    overrides: dict[str, object],
    reason: VideoDecisionReason,
) -> None:
    decision = decide_video_processing(_video(**overrides), VideoMode.COPY)

    assert decision.requested_mode is VideoMode.COPY
    assert decision.method is None
    assert decision.reason is reason


def test_복사_불가_메시지는_사유별로_고정된_영어_문장이다() -> None:
    messages = {
        copy_unavailable_message(reason)
        for reason in VideoDecisionReason
        if reason not in {VideoDecisionReason.COMPATIBLE_STREAM, VideoDecisionReason.ENCODE_REQUESTED}
    }

    assert len(messages) == 5
    assert all(message.startswith("Video stream copy is not possible: ") for message in messages)


@pytest.mark.parametrize(
    "reason",
    [VideoDecisionReason.COMPATIBLE_STREAM, VideoDecisionReason.ENCODE_REQUESTED],
)
def test_복사_불가_메시지는_실패_사유가_아니면_거부한다(reason: VideoDecisionReason) -> None:
    with pytest.raises(ValueError, match="copy failure"):
        copy_unavailable_message(reason)
