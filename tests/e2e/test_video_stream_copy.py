"""실제 FFmpeg로 영상 스트림 복사와 재인코딩 선택을 검증하는 합성 E2E."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from .conftest import (
    STREAM_COPY_FLASH_SECONDS,
    STREAM_COPY_VIDEO_DELAY_SECONDS,
    StreamCopySyntheticProject,
    probe_media,
    probe_video_timestamps,
    run_command,
)

pytestmark = pytest.mark.e2e

# 10-bit limited range의 Y는 64부터 940까지이므로 8-bit full range 값 v는 64 + v * 876 / 255가 된다.
_LIMITED_10_BIT_OFFSET = 64
_LIMITED_10_BIT_SPAN = 876
_FULL_8_BIT_MAX = 255
# 외부 오디오 시작점 추정 오차를 허용하되 B-frame 지연 한 프레임(약 42ms)이 어긋나면 실패하도록 반 프레임보다 작게 둔다.
_AV_SYNC_TOLERANCE_SECONDS = 0.02


@dataclass(frozen=True, slots=True)
class _ProcessRun:
    returncode: int
    report: dict[str, Any]
    stderr: str

    def match(self, source: Path) -> dict[str, Any]:
        matches = self.report["matches"]
        return next(match for match in matches if match["video"] == str(source))


@dataclass(frozen=True, slots=True)
class _Flash:
    seconds: float
    peak_luma: int


def _run_process(
    project: StreamCopySyntheticProject,
    output_dir: Path,
    video_mode: str,
) -> _ProcessRun:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "recordersync",
            "process",
            str(project.video_dir),
            "--audio-dir",
            str(project.audio_dir),
            "--output-dir",
            str(output_dir),
            "--video-mode",
            video_mode,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert result.stdout, result.stderr
    return _ProcessRun(result.returncode, json.loads(result.stdout), result.stderr)


@pytest.fixture(scope="module")
def auto_run(
    stream_copy_project: StreamCopySyntheticProject,
    tmp_path_factory: pytest.TempPathFactory,
) -> _ProcessRun:
    run = _run_process(stream_copy_project, tmp_path_factory.mktemp("auto-output"), "auto")
    assert run.returncode == 0, run.stderr
    return run


@pytest.fixture(scope="module")
def copy_run(
    stream_copy_project: StreamCopySyntheticProject,
    tmp_path_factory: pytest.TempPathFactory,
) -> _ProcessRun:
    return _run_process(stream_copy_project, tmp_path_factory.mktemp("copy-output"), "copy")


@pytest.fixture(scope="module")
def encode_run(
    stream_copy_project: StreamCopySyntheticProject,
    tmp_path_factory: pytest.TempPathFactory,
) -> _ProcessRun:
    run = _run_process(stream_copy_project, tmp_path_factory.mktemp("encode-output"), "encode")
    assert run.returncode == 0, run.stderr
    return run


def _streams(path: Path) -> list[dict[str, Any]]:
    streams = probe_media(path)["streams"]
    assert isinstance(streams, list)
    return streams


def _video_stream(path: Path) -> dict[str, Any]:
    return next(stream for stream in _streams(path) if stream["codec_type"] == "video")


def _stream_start_gap_seconds(path: Path) -> float:
    """첫 영상과 첫 오디오의 표시 시작 시각 차이를 구한다."""
    streams = _streams(path)
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    audio = next(stream for stream in streams if stream["codec_type"] == "audio")
    return float(video["start_time"]) - float(audio["start_time"])


def _has_display_matrix(video: dict[str, Any]) -> bool:
    side_data = video.get("side_data_list", [])
    return any(item.get("side_data_type") == "Display Matrix" for item in side_data)


def _video_packets(path: Path) -> list[tuple[str, str, str]]:
    payload = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_packets",
            "-show_data_hash",
            "MD5",
            "-show_entries",
            "packet=pts_time,dts_time,data_hash",
            "-of",
            "json",
            str(path),
        ]
    )
    packets = json.loads(payload)["packets"]
    return [(packet["pts_time"], packet["dts_time"], packet["data_hash"]) for packet in packets]


def _luma_frames(path: Path) -> np.ndarray:
    """색 변환 없이 첫 영상 스트림의 Y plane 원본 값을 프레임별로 읽는다."""
    video = _video_stream(path)
    width, height = int(video["width"]), int(video["height"])
    frame_count = len(probe_video_timestamps(path))
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-vf",
            "extractplanes=y",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    samples = frame_count * width * height
    if len(result.stdout) == samples:
        dtype: np.dtype[Any] = np.dtype(np.uint8)
    elif len(result.stdout) == samples * 2:
        dtype = np.dtype("<u2")
    else:
        pytest.fail(f"unexpected luma size {len(result.stdout)} for {frame_count} frames")
    return np.frombuffer(result.stdout, dtype=dtype).reshape(frame_count, height, width)


def _flash(path: Path) -> _Flash:
    frames = _luma_frames(path)
    index = int(np.argmax(frames.reshape(len(frames), -1).mean(axis=1)))
    return _Flash(probe_video_timestamps(path)[index], int(frames[index].max()))


def _audio_onset_seconds(path: Path) -> float:
    """첫 오디오 스트림에서 합성 클릭이 시작되는 컨테이너 시각을 찾는다."""
    audio = next(stream for stream in _streams(path) if stream["codec_type"] == "audio")
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-f",
            "f32le",
            "pipe:1",
        ],
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    samples = np.frombuffer(result.stdout, dtype="<f4")
    window = 96
    envelope = np.sqrt(np.convolve(np.square(samples), np.ones(window) / window, mode="same"))
    onset = int(np.argmax(envelope > envelope.max() / 2))
    return float(audio["start_time"]) + onset / 48000


def test_자동_모드는_호환_H264_원본의_패킷과_타임스탬프를_그대로_복사한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    source = stream_copy_project.compatible_h264
    match = auto_run.match(source)
    output = Path(match["output"])

    assert match["video_processing"] == {
        "requested_mode": "auto",
        "method": "copy",
        "reason_code": "compatible_stream",
        "reason": "원본 영상 스트림을 재인코딩 없이 복사합니다.",
    }
    assert "[영상 처리] copy.mp4 | 방식: 원본 복사" in auto_run.stderr
    assert _video_packets(output) == _video_packets(source)
    assert probe_video_timestamps(output) == probe_video_timestamps(source)
    assert _video_stream(output)["codec_tag_string"] == "avc1"


def test_자동_모드는_복사한_영상의_색_범위와_색_태그를_보존한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    source = stream_copy_project.compatible_h264
    output = Path(auto_run.match(source)["output"])
    source_video = _video_stream(source)
    output_video = _video_stream(output)

    assert source_video["color_range"] == "pc"
    for key in ("color_range", "color_primaries", "color_transfer", "color_space"):
        assert output_video[key] == source_video[key]
    assert _flash(output).peak_luma == _flash(source).peak_luma


def test_자동_모드는_첫_영상_스트림만_복사하고_커버_이미지를_제외한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    source = stream_copy_project.compatible_h264
    output = Path(auto_run.match(source)["output"])
    source_videos = [stream for stream in _streams(source) if stream["codec_type"] == "video"]
    # MP4 muxer는 영상 스트림의 timecode 메타데이터로 tmcd 트랙을 새로 만들 수 있다.
    # 재인코딩 경로와 같은 동작이므로 data 스트림 수는 비교하지 않는다.
    output_streams = [stream for stream in _streams(output) if stream["codec_type"] in {"video", "audio"}]

    assert any(stream["disposition"]["attached_pic"] == 1 for stream in source_videos)
    assert [stream["codec_type"] for stream in output_streams] == ["video", "audio"]
    assert output_streams[0]["codec_name"] == "h264"
    assert output_streams[0]["disposition"]["attached_pic"] == 0


def test_자동_모드는_B프레임과_편집_목록이_있는_원본을_복사해도_외부_오디오와_동기를_유지한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    source = stream_copy_project.compatible_h264
    output = Path(auto_run.match(source)["output"])
    first_packet_dts = float(_video_packets(source)[0][1])
    source_flash = _flash(source)
    output_flash = _flash(output)

    assert int(_video_stream(source)["has_b_frames"]) > 0
    assert first_packet_dts < 0
    assert source_flash.seconds == pytest.approx(STREAM_COPY_FLASH_SECONDS, abs=0.001)
    assert output_flash.seconds == pytest.approx(source_flash.seconds, abs=0.001)
    assert _stream_start_gap_seconds(output) == pytest.approx(_stream_start_gap_seconds(source), abs=0.001)
    assert _audio_onset_seconds(output) == pytest.approx(output_flash.seconds, abs=_AV_SYNC_TOLERANCE_SECONDS)


def test_자동_모드는_영상_시작_오프셋이_있는_편집_목록을_복사해도_시작_시각과_동기를_유지한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    source = stream_copy_project.delayed_video
    match = auto_run.match(source)
    output = Path(match["output"])
    output_flash = _flash(output)

    assert float(_video_stream(source)["start_time"]) == pytest.approx(STREAM_COPY_VIDEO_DELAY_SECONDS, abs=0.001)
    assert _flash(source).seconds == pytest.approx(STREAM_COPY_FLASH_SECONDS, abs=0.001)
    assert match["video_processing"]["method"] == "copy"
    assert _stream_start_gap_seconds(output) == pytest.approx(_stream_start_gap_seconds(source), abs=0.001)
    assert output_flash.seconds == pytest.approx(_flash(source).seconds, abs=0.001)
    assert _audio_onset_seconds(output) == pytest.approx(output_flash.seconds, abs=_AV_SYNC_TOLERANCE_SECONDS)


def test_자동_모드는_hvc1_HEVC를_같은_태그로_복사한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    source = stream_copy_project.compatible_hevc
    match = auto_run.match(source)
    output = Path(match["output"])

    assert match["video_processing"]["method"] == "copy"
    assert _video_stream(output)["codec_tag_string"] == "hvc1"
    assert _video_packets(output) == _video_packets(source)


@pytest.mark.parametrize(
    ("source_name", "expected_size"),
    [("rotated", (320, 180)), ("flipped", (180, 320))],
)
def test_자동_모드는_display_matrix가_있는_영상을_재인코딩해_화면_변환을_적용한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
    source_name: str,
    expected_size: tuple[int, int],
) -> None:
    source = getattr(stream_copy_project, source_name)
    match = auto_run.match(source)
    video = _video_stream(Path(match["output"]))

    assert _has_display_matrix(_video_stream(source))
    assert match["video_processing"]["method"] == "encode"
    assert match["video_processing"]["reason_code"] == "rotation_required"
    assert video["codec_name"] == "hevc"
    assert (video["width"], video["height"]) == expected_size
    assert not _has_display_matrix(video)


def test_자동_모드는_HLG_영상을_SDR로_재인코딩한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    match = auto_run.match(stream_copy_project.hlg)
    video = _video_stream(Path(match["output"]))

    assert match["video_processing"]["method"] == "encode"
    assert match["video_processing"]["reason_code"] == "hdr_conversion_required"
    assert video["codec_name"] == "hevc"
    assert video["color_transfer"] == "bt709"


def test_자동_모드는_BT709가_아닌_색_기준을_재인코딩한다(
    stream_copy_project: StreamCopySyntheticProject,
    auto_run: _ProcessRun,
) -> None:
    match = auto_run.match(stream_copy_project.bt601)

    assert match["video_processing"]["method"] == "encode"
    assert match["video_processing"]["reason_code"] == "unsupported_color"
    assert _video_stream(Path(match["output"]))["codec_name"] == "hevc"


def test_복사_강제_모드는_복사할_수_없는_영상을_오류로_남기고_출력하지_않는다(
    stream_copy_project: StreamCopySyntheticProject,
    copy_run: _ProcessRun,
) -> None:
    assert copy_run.returncode == 2
    assert copy_run.report["summary"]["error"] == 4
    for source, reason_code in (
        (stream_copy_project.rotated, "rotation_required"),
        (stream_copy_project.flipped, "rotation_required"),
        (stream_copy_project.hlg, "hdr_conversion_required"),
        (stream_copy_project.bt601, "unsupported_color"),
    ):
        match = copy_run.match(source)
        assert match["status"] == "error"
        assert match["output"] is None
        assert match["video_processing"]["method"] is None
        assert match["video_processing"]["reason_code"] == reason_code
        assert f"[영상 처리] {source.name} | 방식: 복사 불가" in copy_run.stderr
    output_dir = Path(copy_run.match(stream_copy_project.compatible_h264)["output"]).parent
    assert sorted(path.name for path in output_dir.glob("*.mp4")) == ["copy.mp4", "delayed.mp4", "hevc.mp4"]


def test_재인코딩_모드는_full_range_원본을_10비트_limited_range로_변환한다(
    stream_copy_project: StreamCopySyntheticProject,
    encode_run: _ProcessRun,
) -> None:
    source = stream_copy_project.compatible_h264
    match = encode_run.match(source)
    output = Path(match["output"])
    video = _video_stream(output)
    source_peak = _flash(source).peak_luma
    expected_peak = _LIMITED_10_BIT_OFFSET + source_peak * _LIMITED_10_BIT_SPAN / _FULL_8_BIT_MAX

    assert match["video_processing"]["method"] == "encode"
    assert match["video_processing"]["reason_code"] == "encode_requested"
    assert video["codec_name"] == "hevc"
    assert video["color_range"] == "tv"
    assert _flash(output).peak_luma == pytest.approx(expected_peak, abs=4)


def test_재인코딩_모드는_회전과_HLG_영상에_기존_변환을_적용한다(
    stream_copy_project: StreamCopySyntheticProject,
    encode_run: _ProcessRun,
) -> None:
    rotated = _video_stream(Path(encode_run.match(stream_copy_project.rotated)["output"]))
    hlg = _video_stream(Path(encode_run.match(stream_copy_project.hlg)["output"]))

    assert (rotated["width"], rotated["height"]) == (320, 180)
    assert not _has_display_matrix(rotated)
    assert hlg["color_transfer"] == "bt709"
    assert {
        encode_run.match(source)["video_processing"]["reason_code"]
        for source in (stream_copy_project.rotated, stream_copy_project.hlg)
    } == {"encode_requested"}
