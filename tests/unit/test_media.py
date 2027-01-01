"""FFprobe/FFmpeg 경계와 미디어 탐색 단위 테스트."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import numpy as np
import pytest

from recordersync.decoding import STALLED_REASON, CommandStalledError
from recordersync.matching import build_multiband_features
from recordersync.media import (
    FFPROBE_TIMEOUT_SECONDS,
    FFmpegTools,
    MediaError,
    VideoInfo,
    discover_audio_files,
    discover_video_files,
    extract_camera_features,
    is_source_media_file,
    is_still_readable,
    opened_file_identity,
    reads_to_end,
)
from recordersync.models import AudioChunk, RecordingSession


class _FakeFFmpeg:
    """정해 둔 PCM과 종료 코드를 돌려주고 받은 인자를 남기는 실행 파일. FFmpeg는 실행하지 않는다."""

    def __init__(self, folder: Path, *, pcm: bytes, status: int = 0, stderr: str = "") -> None:
        self._arguments = folder / "arguments"
        (folder / "pcm").write_bytes(pcm)
        script = folder / "ffmpeg"
        script.write_text(
            f"""#!/bin/sh
printf '%s\\n' "$@" > '{self._arguments}'
cat '{folder / "pcm"}'
printf '%s' '{stderr}' >&2
exit {status}
"""
        )
        script.chmod(0o755)
        self.path = str(script)

    def command(self) -> list[str]:
        return self._arguments.read_text().splitlines()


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


def test_미디어_탐색은_AppleDouble_파일을_원본으로_고르지_않는다(tmp_path: Path) -> None:
    # macOS가 exFAT 같은 볼륨에 만드는 `._<원래 이름>` 메타데이터 파일은 원본과 확장자가 같다.
    audio_dir = tmp_path / "audio"
    video_dir = tmp_path / "video"
    audio_dir.mkdir()
    video_dir.mkdir()
    (audio_dir / "REC_001.WAV").touch()
    (audio_dir / "._REC_001.WAV").touch()
    (video_dir / "clip.mov").touch()
    (video_dir / "._clip.mov").touch()

    assert discover_audio_files(audio_dir) == [audio_dir / "REC_001.WAV"]
    assert discover_video_files(video_dir) == [video_dir / "clip.mov"]


def test_미디어_탐색은_AppleDouble이_아닌_숨김_파일은_원본으로_찾는다(tmp_path: Path) -> None:
    # 사용자가 일부러 숨긴 원본일 수 있으므로 `._` 접두사만 제외한다.
    (tmp_path / ".REC_001.WAV").touch()
    (tmp_path / ".clip.mov").touch()

    assert discover_audio_files(tmp_path) == [tmp_path / ".REC_001.WAV"]
    assert discover_video_files(tmp_path) == [tmp_path / ".clip.mov"]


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


@pytest.mark.parametrize(
    ("container_start", "video_start", "audio_start", "expected"),
    [
        # AAC priming만큼 앞선 첫 샘플도 매칭이 0초로 보는 위치이므로 그대로 쓴다.
        ("0.000000", "0.000000", "0.478667", 0.478667),
        ("0.000000", "0.000000", "0.000000", 0.0),
        # 오디오가 영상보다 먼저 시작하면 출력 0초에 놓이므로 보정할 차이가 없다.
        ("0.000000", "0.500000", "0.000000", 0.0),
        ("1.000000", "1.000000", "1.250000", 0.25),
        # 시작 시각을 밝히지 않는 원본은 오프셋이 없는 것으로 본다.
        (None, None, None, 0.0),
    ],
)
def test_영상_분석은_입력_시작_기준_카메라_오디오_시작_시각을_읽는다(
    tmp_path: Path,
    container_start: str | None,
    video_start: str | None,
    audio_start: str | None,
    expected: float,
) -> None:
    video = tmp_path / "clip.mov"
    video.touch()

    def started(fields: dict[str, object], start: str | None) -> dict[str, object]:
        return fields if start is None else {**fields, "start_time": start}

    payload = {
        "format": started({"duration": "10"}, container_start),
        "streams": [
            started({"codec_type": "video", "width": 1920, "height": 1080}, video_start),
            started({"codec_type": "audio", "channels": 2}, audio_start),
        ],
    }
    completed = CompletedProcess(["ffprobe"], 0, stdout=json.dumps(payload), stderr="")

    with patch("recordersync.media.subprocess.run", return_value=completed):
        info = FFmpegTools().probe_video(video)

    assert info.audio_start_seconds == pytest.approx(expected)


@pytest.mark.parametrize(
    ("container_start", "video_start", "audio_start", "accepted"),
    [
        # 컨테이너 길이는 오디오 끝까지 포함하므로 영상 스트림 끝(0+6초) 뒤에 시작한 오디오도 그 안에 있다.
        ("0.000000", "0.000000", "8.000000", False),
        ("0.000000", "0.000000", "6.000000", False),
        ("0.000000", "1.000000", "6.500000", True),
        # MPEG-TS처럼 컨테이너가 0이 아닌 시각에서 시작하면 영상 끝도 컨테이너 시작 기준으로 잰다.
        ("1.400000", "1.400000", "7.400000", False),
        ("1.400000", "1.400000", "7.390000", True),
    ],
)
def test_영상_분석은_마지막_영상_프레임_뒤에_시작하는_카메라_오디오를_거부한다(
    tmp_path: Path,
    container_start: str,
    video_start: str,
    audio_start: str,
    accepted: bool,
) -> None:
    video = tmp_path / "clip.mov"
    video.touch()
    payload = {
        "format": {"duration": "14", "start_time": container_start},
        "streams": [
            {"codec_type": "video", "width": 64, "height": 64, "start_time": video_start, "duration": "6.000000"},
            {"codec_type": "audio", "channels": 2, "start_time": audio_start},
        ],
    }
    completed = CompletedProcess(["ffprobe"], 0, stdout=json.dumps(payload), stderr="")

    with patch("recordersync.media.subprocess.run", return_value=completed):
        if accepted:
            info = FFmpegTools().probe_video(video)
            assert info.audio_start_seconds == pytest.approx(float(audio_start) - float(container_start))
        else:
            with pytest.raises(MediaError, match="Camera audio starts after the last video frame"):
                FFmpegTools().probe_video(video)


_MATROSKA = "matroska,webm"
_MOV = "mov,mp4,m4a,3gp,3g2,mj2"


def _started_probe(
    format_name: str,
    container_start: str | None,
    video_start: str | None,
    audio_start: str | None,
    *,
    has_audio: bool = True,
) -> CompletedProcess[str]:
    def started(fields: dict[str, object], start: str | None) -> dict[str, object]:
        return fields if start is None else {**fields, "start_time": start}

    streams = [started({"codec_type": "video", "width": 1920, "height": 1080}, video_start)]
    if has_audio:
        streams.append(started({"codec_type": "audio", "channels": 2}, audio_start))
    payload = {"format": started({"duration": "12", "format_name": format_name}, container_start), "streams": streams}
    return CompletedProcess(["ffprobe"], 0, stdout=json.dumps(payload), stderr="")


def _default_probe_command(video: Path) -> list[str]:
    return ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(video)]


def _first_audio_frames(*pts_us: str) -> CompletedProcess[str]:
    return CompletedProcess(["ffmpeg"], 0, stdout="\n".join(pts_us), stderr="")


@pytest.mark.parametrize(
    ("default_probe", "first_frame", "expected"),
    [
        # 첫 오디오 패킷이 기본 탐색 범위 밖이면 ffprobe가 오디오 시작을 컨테이너 시작으로 채운다.
        (("0.000000", "0.000000", "0.000000"), "6000000", 6.0),
        # 고비트레이트 원본은 기본 탐색 범위에서 시작 시각을 모두 비울 수 있고, 렌더 ffmpeg도 그때 아무것도 빼지 않는다.
        ((None, None, None), "1500000", 1.5),
        # 렌더 ffmpeg가 빼는 기본 탐색의 컨테이너 시작을 기준으로 해야 오디오와 함께 시작한 원본에 차이가 생기지 않는다.
        (("0.030000", None, "0.030000"), "30000", 0.0),
    ],
)
def test_매트로스카_영상은_시작_차이가_0이면_첫_디코딩_프레임으로_오디오_시작_시각을_다시_읽는다(
    tmp_path: Path,
    default_probe: tuple[str | None, str | None, str | None],
    first_frame: str,
    expected: float,
) -> None:
    video = tmp_path / "clip.mkv"
    video.touch()

    with patch(
        "recordersync.media.subprocess.run",
        side_effect=[_started_probe(_MATROSKA, *default_probe), _first_audio_frames(first_frame)],
    ) as run:
        info = FFmpegTools().probe_video(video)

    assert info.audio_start_seconds == pytest.approx(expected)
    assert info.container_format == _MATROSKA
    default, decode = run.call_args_list
    assert default.args[0] == _default_probe_command(video)
    command = decode.args[0]
    assert command[0] == "ffmpeg"
    assert "-copyts" in command
    assert command[command.index("-i") + 1] == str(video)
    assert command[command.index("-map") + 1] == "0:a:0"
    assert command[command.index("-frames:a") + 1] == "1"
    assert command[command.index("-enc_time_base:a") + 1] == "1:1000000"
    assert command[command.index("-stats_enc_pre_fmt") + 1] == "{pts}"
    assert all(call.kwargs["timeout"] == FFPROBE_TIMEOUT_SECONDS for call in run.call_args_list)


@pytest.mark.parametrize("pts_times", [(), ("N/A", "42000")])
def test_매트로스카_영상은_첫_디코딩_프레임의_시각이_없으면_시작_차이를_0으로_둔다(
    tmp_path: Path, pts_times: tuple[str, ...]
) -> None:
    video = tmp_path / "clip.webm"
    video.touch()

    with patch(
        "recordersync.media.subprocess.run",
        side_effect=[_started_probe(_MATROSKA, "0.000000", "0.000000", "0.000000"), _first_audio_frames(*pts_times)],
    ) as run:
        info = FFmpegTools().probe_video(video)

    assert info.audio_start_seconds == 0.0
    assert run.call_count == 2


def test_매트로스카_첫_오디오_프레임의_시각이_잘못되면_영상_오류로_남긴다(tmp_path: Path) -> None:
    with (
        patch(
            "recordersync.media.subprocess.run",
            side_effect=[_started_probe(_MATROSKA, "0", "0", "0"), _first_audio_frames("nan")],
        ),
        pytest.raises(MediaError, match="Invalid audio frame timestamp"),
    ):
        FFmpegTools().probe_video(tmp_path / "clip.webm")


def test_매트로스카_오디오_시작_재확인이_시간을_넘기면_영상_오류로_남긴다(tmp_path: Path) -> None:
    # 첫 프레임까지 읽는 양에 상한이 없으므로, 아주 늦거나 패킷이 없는 오디오는 시간 초과로 끝날 수 있다.
    video = tmp_path / "clip.mkv"
    video.touch()

    with (
        patch(
            "recordersync.media.subprocess.run",
            side_effect=[
                _started_probe(_MATROSKA, "0.000000", "0.000000", "0.000000"),
                TimeoutExpired(["ffmpeg"], FFPROBE_TIMEOUT_SECONDS),
            ],
        ),
        pytest.raises(MediaError, match="Timed out probing media"),
    ):
        FFmpegTools().probe_video(video)


@pytest.mark.parametrize(
    ("format_name", "starts", "has_audio", "expected"),
    [
        # MOV·MP4는 기본 탐색 범위에서도 오디오 시작을 바르게 읽으므로 같은 명령 한 번으로 끝낸다.
        (_MOV, ("0.000000", "0.000000", "0.000000"), True, 0.0),
        (_MOV, ("0.000000", "0.000000", "5.978667"), True, 5.978667),
        # 기본 범위 안에서 첫 오디오 패킷을 읽어 차이가 보고된 Matroska는 다시 읽지 않는다.
        (_MATROSKA, ("0.000000", "0.000000", "2.000000"), True, 2.0),
        (_MATROSKA, ("0.000000", "0.000000", None), False, 0.0),
    ],
)
def test_오디오_시작_재확인은_기본_범위로_판정할_수_없는_매트로스카에만_한다(
    tmp_path: Path,
    format_name: str,
    starts: tuple[str, str, str | None],
    has_audio: bool,
    expected: float,
) -> None:
    video = tmp_path / "clip.mov"
    video.touch()

    with patch(
        "recordersync.media.subprocess.run",
        return_value=_started_probe(format_name, *starts, has_audio=has_audio),
    ) as run:
        info = FFmpegTools().probe_video(video)

    assert info.audio_start_seconds == pytest.approx(expected)
    assert run.call_count == 1
    assert run.call_args.args[0] == _default_probe_command(video)


@pytest.mark.parametrize(
    ("has_audio", "audio_start_seconds", "message"),
    [
        (True, -0.1, "audio_start_seconds must be a finite number >= 0"),
        (True, float("nan"), "audio_start_seconds must be a finite number >= 0"),
        (True, float("inf"), "audio_start_seconds must be a finite number >= 0"),
        # 컨테이너 길이 안에서 시작하지 않는 카메라 오디오는 보정 대상이 아니라 잘못된 메타데이터다.
        (True, 10.0, "audio_start_seconds must be < duration_seconds"),
        (False, 0.5, "audio_start_seconds requires has_audio"),
    ],
)
def test_영상_정보는_잘못된_카메라_오디오_시작_시각을_거부한다(
    has_audio: bool,
    audio_start_seconds: float,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        VideoInfo(
            path=Path("clip.mov"),
            duration_seconds=10,
            width=1920,
            height=1080,
            has_audio=has_audio,
            audio_channels=2 if has_audio else None,
            audio_start_seconds=audio_start_seconds,
        )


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


@pytest.mark.parametrize(
    ("name", "container_format", "mapping"),
    [("clip.mov", _MATROSKA, ["0:a:0"]), ("clip.mkv", _MOV, [])],
)
def test_카메라_특징_추출은_실제_컨테이너가_매트로스카일_때만_첫_트랙을_지정한다(
    tmp_path: Path, name: str, container_format: str, mapping: list[str]
) -> None:
    video = VideoInfo(Path(name), 1, 1920, 1080, True, container_format=container_format)
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=np.linspace(-1, 1, 8_000, dtype="<f4").tobytes())

    extract_camera_features(FFmpegTools(ffmpeg_path=ffmpeg.path), video)

    command = ffmpeg.command()
    assert [command[i + 1] for i, arg in enumerate(command) if arg == "-map"] == mapping


def test_특징_추출은_부동소수점_PCM을_디코딩한다(tmp_path: Path) -> None:
    samples = np.random.default_rng(31).normal(size=8_000 * 300).astype(np.float32)
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=samples.tobytes())

    result = FFmpegTools(ffmpeg_path=ffmpeg.path).extract_features(Path("clip.mov"))

    # 나눠 읽어 만든 특징이 PCM 전체를 한 번에 바꾼 특징과 끝자리까지 같아야 한다.
    assert result.tobytes() == build_multiband_features(samples, sample_rate=8_000).tobytes()
    assert "f32le" in ffmpeg.command()


def test_특징_추출은_터미널_입력을_읽지_않는다(tmp_path: Path) -> None:
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=bytes(4 * 8_000))

    FFmpegTools(ffmpeg_path=ffmpeg.path).extract_features(Path("clip.mov"))

    assert "-nostdin" in ffmpeg.command()


@pytest.mark.parametrize(
    ("pcm", "status", "error", "message"),
    [
        # 실패한 디코딩은 이미 받은 PCM이 짧거나 샘플 중간에서 끊겼어도 FFmpeg 오류로 보고한다.
        (bytes(4 * 8_000), 1, MediaError, "Failed to decode audio from clip.mov: invalid data$"),
        (bytes(5), 1, MediaError, "Failed to decode audio from clip.mov: invalid data$"),
        (b"", 1, MediaError, "Failed to decode audio from clip.mov: invalid data$"),
        (b"", 0, MediaError, "Decoded audio is empty: clip.mov$"),
        (bytes(4 * 799), 0, ValueError, "audio is too short to extract features$"),
    ],
)
def test_특징_추출_실패는_원인을_구분한다(
    tmp_path: Path, pcm: bytes, status: int, error: type[Exception], message: str
) -> None:
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=pcm, status=status, stderr="invalid data\n")

    with pytest.raises(error, match=message):
        FFmpegTools(ffmpeg_path=ffmpeg.path).extract_features(Path("clip.mov"))


class _LostFile(io.RawIOBase):
    """강제로 분리된 볼륨에서 열어 둔 파일. 볼륨을 다시 연결해도 읽을 수 없다."""

    def read(self, size: int = -1) -> bytes:
        raise OSError(errno.EIO, os.strerror(errno.EIO))


_DEMUX_ERROR = "[in#0/wav @ 0x1] Error during demuxing: Input/output error\n"


def test_읽는_도중_입력을_잃으면_FFmpeg가_성공으로_끝나도_파일_오류로_남긴다(tmp_path: Path) -> None:
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=bytes(4 * 8_000), stderr=_DEMUX_ERROR)

    with (
        patch.object(Path, "open", return_value=_LostFile()),
        pytest.raises(MediaError, match=r"Failed to decode audio from REC001\.WAV: .*could not be read to the end"),
    ):
        FFmpegTools(ffmpeg_path=ffmpeg.path).extract_features(Path("REC001.WAV"))


def test_원래_손상된_파일은_읽기_오류가_남아도_읽은_만큼_특징을_추출한다(tmp_path: Path) -> None:
    recording = tmp_path / "REC001.AAC"
    recording.write_bytes(bytes(100))
    samples = np.random.default_rng(47).normal(size=8_000).astype("<f4")
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=samples.tobytes(), stderr=_DEMUX_ERROR)

    features = FFmpegTools(ffmpeg_path=ffmpeg.path).extract_features(recording)

    assert features.tobytes() == build_multiband_features(samples).tobytes()


def test_특징_추출은_FFmpeg가_멈추면_사유와_파일을_담은_미디어_오류를_발생시킨다() -> None:
    with (
        patch("recordersync.media.run_streaming", side_effect=CommandStalledError()),
        pytest.raises(MediaError, match=rf"^{re.escape(STALLED_REASON)}: clip\.mov$"),
    ):
        FFmpegTools().extract_features(Path("clip.mov"))


def test_특징_추출은_제한_시간을_넘기면_미디어_오류를_발생시킨다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("recordersync.media.FEATURE_EXTRACTION_TIMEOUT_SECONDS", 0.0)
    ffmpeg = _FakeFFmpeg(tmp_path, pcm=bytes(4 * 8_000))

    with pytest.raises(MediaError, match=r"Timed out extracting audio features: clip\.mov"):
        FFmpegTools(ffmpeg_path=ffmpeg.path).extract_features(Path("clip.mov"))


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


@pytest.mark.parametrize("feature_count", [0, 1, 3])
def test_세션_타임라인_생성은_조각_수와_다른_특징을_거부한다(feature_count: int) -> None:
    chunks = tuple(AudioChunk(Path(name), 0.5, 48_000, 2, "pcm_f32le", None) for name in ("a.wav", "b.wav"))
    chunk_features = [np.ones((6, 10), dtype=np.float32)] * feature_count

    with pytest.raises(ValueError, match="one feature array per session chunk"):
        FFmpegTools().build_session_timeline(RecordingSession("session-001", chunks), chunk_features)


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


def test_원본_판정은_탐색에서_빠지는_AppleDouble_파일도_원본_폴더의_미디어로_본다(tmp_path: Path) -> None:
    # 탐색은 `._` 파일을 고르지 않지만, 리포트 경로 판정은 그 파일을 가리키는 링크도 원본으로 거부한다.
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    appledouble = video_dir / "._clip.mov"
    appledouble.write_bytes(b"appledouble")
    report_path = tmp_path / "report.json"
    report_path.hardlink_to(appledouble)

    assert is_source_media_file(report_path, (video_dir,))


def test_열린_파일_식별자는_FIFO를_열지_않는다(tmp_path: Path) -> None:
    # 쓰는 쪽이 기다리는 FIFO를 검증에서 열었다 닫으면 실제 읽기 전에 데이터가 사라진다.
    fifo = tmp_path / "analysis.fifo"
    os.mkfifo(fifo)

    with patch("recordersync.media.os.open", side_effect=AssertionError("FIFO를 열었다")):
        identity = opened_file_identity(fifo)

    assert identity == (fifo.stat().st_dev, fifo.stat().st_ino)


def test_열어_둔_파일은_끝까지_읽혀야_온전하다고_본다(tmp_path: Path) -> None:
    video = tmp_path / "clip.mov"
    video.write_bytes(b"camera" * 1_000_000)

    with video.open("rb") as source:
        assert is_still_readable(source)
        assert reads_to_end(source)
    assert not reads_to_end(_LostFile())
    assert not reads_to_end(None)


def test_열어_둔_파일의_볼륨이_분리되면_더_읽을_수_없다고_본다() -> None:
    assert not is_still_readable(_LostFile())
