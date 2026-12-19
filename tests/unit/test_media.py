"""FFprobe/FFmpeg 경계와 미디어 탐색 단위 테스트."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import numpy as np
import pytest

from recordersync.media import (
    FFmpegTools,
    MediaError,
    discover_audio_files,
    discover_video_files,
    is_source_media_file,
    opened_file_identity,
)
from recordersync.models import AudioChunk, RecordingSession


def test_미디어_파일_탐색은_확장자와_출력_파일을_필터링한다(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    video_dir = tmp_path / "video"
    output_dir = video_dir / "replace"
    audio_dir.mkdir()
    video_dir.mkdir()
    output_dir.mkdir()
    (audio_dir / "REC_10.WAV").touch()
    (audio_dir / "REC_2.wav").touch()
    (audio_dir / "notes.txt").touch()
    (video_dir / "clip.mov").touch()
    (output_dir / "old.mp4").touch()

    assert [path.name for path in discover_audio_files(audio_dir)] == ["REC_2.wav", "REC_10.WAV"]
    assert discover_video_files(video_dir, excluded_dirs={output_dir}) == [video_dir / "clip.mov"]


def test_오디오_분석은_내장된_생성_시각을_우선한다(tmp_path: Path) -> None:
    audio = tmp_path / "REC_001.WAV"
    audio.touch()
    payload = {
        "format": {
            "duration": "120.5",
            "tags": {"creation_time": "2026-07-17T01:02:03Z"},
        },
        "streams": [
            {
                "codec_type": "audio",
                "codec_name": "pcm_f32le",
                "sample_rate": "48000",
                "channels": 2,
            }
        ],
    }
    completed = CompletedProcess(["ffprobe"], 0, stdout=json.dumps(payload), stderr="")

    with patch("recordersync.media.subprocess.run", return_value=completed):
        chunk = FFmpegTools().probe_audio(audio)

    assert chunk.duration_seconds == pytest.approx(120.5)
    assert chunk.started_at == datetime(2026, 7, 17, 1, 2, 3, tzinfo=UTC)
    assert chunk.stream_signature == (48_000, 2, "pcm_f32le")


def test_영상_분석은_해상도와_오디오와_색상_정보를_읽는다(tmp_path: Path) -> None:
    video = tmp_path / "clip.mov"
    video.touch()
    payload = {
        "format": {"duration": "10"},
        "streams": [
            {
                "codec_type": "video",
                "width": 1080,
                "height": 1920,
                "color_transfer": "arib-std-b67",
            },
            {"codec_type": "audio", "channels": 1},
        ],
    }
    completed = CompletedProcess(["ffprobe"], 0, stdout=json.dumps(payload), stderr="")

    with patch("recordersync.media.subprocess.run", return_value=completed):
        info = FFmpegTools().probe_video(video)

    assert info.is_portrait
    assert info.has_audio
    assert info.audio_channels == 1
    assert info.color_transfer == "arib-std-b67"


def _probe_video_payload(video_stream: dict[str, object], *, format_name: str = "mov,mp4,m4a,3gp,3g2,mj2") -> str:
    payload = {
        "format": {"duration": "10", "format_name": format_name},
        "streams": [
            {"codec_type": "video", "width": 1728, "height": 3072, **video_stream},
            {"codec_type": "audio", "channels": 2},
            {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
        ],
    }
    return json.dumps(payload)


def test_영상_분석은_스트림_복사_판정에_필요한_코덱과_색_정보를_읽는다(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.touch()
    stdout = _probe_video_payload(
        {
            "codec_name": "hevc",
            "codec_tag_string": "hvc1",
            "color_transfer": "bt709",
            "color_primaries": "bt709",
            "color_space": "bt709",
            "color_range": "pc",
        }
    )
    completed = CompletedProcess(["ffprobe"], 0, stdout=stdout, stderr="")

    with patch("recordersync.media.subprocess.run", return_value=completed):
        info = FFmpegTools().probe_video(video)

    assert info.container_format == "mov,mp4,m4a,3gp,3g2,mj2"
    assert info.video_codec == "hevc"
    assert info.video_codec_tag == "hvc1"
    assert info.has_display_transform is False
    assert info.color_primaries == "bt709"
    assert info.color_space == "bt709"


# FFmpeg MOV/MP4 demuxer는 단위 행렬이 아닌 display matrix만 side data로 노출한다.
_VFLIP_MATRIX = "\n00000000:        65536           0           0\n00000001:            0      -65536           0\n"
_VFLIP_SIDE_DATA = {"side_data_type": "Display Matrix", "rotation": 0, "displaymatrix": _VFLIP_MATRIX}


@pytest.mark.parametrize(
    ("video_stream", "expected"),
    [
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]}, True),
        ({"side_data_list": [_VFLIP_SIDE_DATA]}, True),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": "sideways"}]}, True),
        ({"tags": {"rotate": "90"}}, True),
        ({"tags": {"rotate": "sideways"}}, True),
        ({"tags": {"rotate": "0"}}, False),
        ({"side_data_list": [{"side_data_type": "Content light level metadata"}]}, False),
        ({}, False),
    ],
)
def test_영상_분석은_display_matrix_유무로_화면_변환_필요_여부를_판단한다(
    tmp_path: Path,
    video_stream: dict[str, object],
    expected: bool,
) -> None:
    video = tmp_path / "clip.mov"
    video.touch()
    completed = CompletedProcess(["ffprobe"], 0, stdout=_probe_video_payload(video_stream), stderr="")

    with patch("recordersync.media.subprocess.run", return_value=completed):
        info = FFmpegTools().probe_video(video)

    assert info.has_display_transform is expected


def test_영상_분석은_오디오_채널_수가_없으면_거부한다(tmp_path: Path) -> None:
    video = tmp_path / "clip.mov"
    video.touch()
    payload = {
        "format": {"duration": "10"},
        "streams": [
            {"codec_type": "video", "width": 1920, "height": 1080},
            {"codec_type": "audio"},
        ],
    }
    completed = CompletedProcess(["ffprobe"], 0, stdout=json.dumps(payload), stderr="")

    with (
        patch("recordersync.media.subprocess.run", return_value=completed),
        pytest.raises(MediaError, match="Invalid audio channels"),
    ):
        FFmpegTools().probe_video(video)


def test_특징_추출은_부동소수점_PCM을_디코딩한다() -> None:
    samples = np.linspace(-1, 1, 8_000, dtype=np.float32)
    completed = CompletedProcess(["ffmpeg"], 0, stdout=samples.tobytes(), stderr=b"")

    with (
        patch("recordersync.media.subprocess.run", return_value=completed) as run,
        patch("recordersync.media.build_multiband_features", return_value=np.ones((6, 10))) as build,
    ):
        result = FFmpegTools().extract_features(Path("clip.mov"))

    assert result.shape == (6, 10)
    assert "f32le" in run.call_args.args[0]
    assert build.call_args.kwargs["sample_rate"] == 8_000


def test_미디어_분석_실패는_명령을_가리고_미디어_오류를_발생시킨다() -> None:
    completed = CompletedProcess(["ffprobe"], 1, stdout="", stderr="invalid data")

    with (
        patch("recordersync.media.subprocess.run", return_value=completed),
        pytest.raises(MediaError, match="invalid data"),
    ):
        FFmpegTools().probe_audio(Path("broken.wav"))


def test_세션_타임라인_생성은_청크_특징을_이어붙인다() -> None:
    tools = FFmpegTools()
    session = RecordingSession(
        "session-001",
        (
            AudioChunk(Path("a.wav"), 0.5, 48_000, 2, "pcm_f32le", None),
            AudioChunk(Path("b.wav"), 0.25, 48_000, 2, "pcm_f32le", None),
        ),
    )
    first = np.ones((6, 10), dtype=np.float32)
    second = np.full((6, 5), 2, dtype=np.float32)

    with patch.object(tools, "extract_features", side_effect=[first, second]):
        timeline = tools.build_session_timeline(session)

    assert timeline.features.shape == (6, 15)
    assert timeline.hop_seconds == pytest.approx(0.05)


def test_세션_타임라인_생성은_논리_오프셋_보존을_위해_각_청크를_채운다() -> None:
    tools = FFmpegTools()
    session = RecordingSession(
        "session-001",
        (
            AudioChunk(Path("a.wav"), 0.5, 48_000, 2, "pcm_f32le", None),
            AudioChunk(Path("b.wav"), 0.5, 48_000, 2, "pcm_f32le", None),
        ),
    )
    short = np.ones((6, 9), dtype=np.float32)

    with patch.object(tools, "extract_features", side_effect=[short, short]):
        timeline = tools.build_session_timeline(session)

    assert timeline.features.shape == (6, 20)


def test_원본_판정은_원본을_연_파일_서술자_경로도_같은_파일로_본다(tmp_path: Path) -> None:
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    video = video_dir / "clip.mov"
    video.write_bytes(b"source video")
    descriptor = os.open(video, os.O_RDONLY)
    try:
        assert is_source_media_file(Path(f"/dev/fd/{descriptor}"), (video_dir,))
    finally:
        os.close(descriptor)


def test_원본_판정은_경로_stat의_장치_번호가_달라도_연_파일로_같은_파일을_찾는다(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # macOS의 `/dev/fd/N`처럼 경로 stat이 실제 파일과 다른 장치 번호를 돌려주는 경우를 재현한다.
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    video = video_dir / "clip.mov"
    video.write_bytes(b"source video")
    report_path = tmp_path / "report.json"
    report_path.hardlink_to(video)
    real_stat = Path.stat

    def stat_with_other_device(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        result = real_stat(path, follow_symlinks=follow_symlinks)
        if path == report_path:
            fields = list(result)
            fields[stat.ST_DEV] += 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", stat_with_other_device)

    assert is_source_media_file(report_path, (video_dir,))


def test_열린_파일_식별자는_FIFO를_열지_않는다(tmp_path: Path) -> None:
    # 쓰는 쪽이 기다리는 FIFO를 검증에서 열었다 닫으면 실제 읽기 전에 데이터가 사라진다.
    fifo = tmp_path / "analysis.fifo"
    os.mkfifo(fifo)

    with patch("recordersync.media.os.open", side_effect=AssertionError("FIFO를 열었다")):
        identity = opened_file_identity(fifo)

    assert identity == (fifo.stat().st_dev, fifo.stat().st_ino)
