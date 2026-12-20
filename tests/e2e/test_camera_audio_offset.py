"""카메라 오디오가 입력 컨테이너 시작과 다른 시각에 시작하는 원본의 외부 녹음 배치 E2E."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from recordersync.api import discover_sessions, match_videos

from .conftest import probe_media, probe_video_timestamps, run_command

pytestmark = pytest.mark.e2e

# 매칭은 50ms 격자로 시작점을 찾으므로 합성 원본의 실제 오프셋을 격자 위에 둔다.
# AAC는 priming 샘플만큼 첫 샘플이 앞당겨져 격자를 벗어나므로 카메라 오디오는 PCM으로 담고, AAC 원본은
# priming만큼 늦춰 격자에 맞춘다.
_AUDIO_DELAY_SECONDS = 0.5
_RECORDER_CLICK_SECONDS = 5.0
_FLASH_SECONDS = 2.0
_PARTIAL_FLASH_SECONDS = 7.5
_LEAD_FLASH_SECONDS = 5.25
_AFTER_VIDEO_AUDIO_SECONDS = 8.0
# late.mov는 녹음 3.5초부터의 카메라 오디오가 컨테이너 0.5초부터 놓인 6초 원본이다. 렌더가 실제로 읽는 녹음 끝은
# 3.5+(6-0.5)=9초이고, 시작 차이를 반영하지 않은 검증은 3.5+6=9.5초까지 요구한다. 그 사이에서 끝나는 녹음이다.
_SHORT_RECORDING_SECONDS = 9.25
# FFmpeg AAC 인코더는 첫 디코딩 샘플을 priming 1024샘플만큼 앞당긴다. 그만큼 늦게 자르고 늦게 두어
# 첫 디코딩 샘플을 격자 위에 둔다.
_AAC_PRIMING_SECONDS = 1024 / 48000
# 한 프레임(24fps 약 42ms)이 어긋나면 실패하도록 반 프레임보다 작게 둔다.
_SYNC_TOLERANCE_SECONDS = 0.02
_NOISE = "anoisesrc=color=pink:seed={seed}:duration={duration}:sample_rate=48000:amplitude=0.5"
_RECORDER_NOISE = _NOISE.format(seed=40, duration=24)
_CAMERA_AUDIO = "[0:a][1:a]amix=inputs=2:normalize=0"
# Matroska demuxer의 기본 탐색 범위(analyzeduration 5초)를 넘도록 카메라 오디오를 6초 늦게 시작한다.
# MKV는 MOV처럼 PCM으로 담아 첫 샘플을 격자 위에 둔다. WebM Opus는 두 FFmpeg 버전 모두 pre-skip을 건너뛰어
# 첫 디코딩 샘플이 지연 위치에 놓인다. MKV AAC는 FFmpeg 8이 priming을 디코딩하고 9는 건너뛰어 첫 디코딩 샘플이
# 버전마다 priming만큼 달라 어느 한 버전에서는 격자를 벗어나므로, 격자와 무관한 mix의 카메라음 위치로만 확인한다.
_MATROSKA_AUDIO_DELAY_SECONDS = 6.0
# 카메라 오디오가 녹음 0.5초부터이므로 녹음 5초의 클릭은 컨테이너 10.5초다.
_MATROSKA_FLASH_SECONDS = 10.5
# 부분 일치 원본은 무관한 5초 뒤에 녹음 3초부터 이어지므로 녹음 5초의 클릭은 컨테이너 13초다.
_MATROSKA_PARTIAL_FLASH_SECONDS = 13.0
_H264 = ("-c:v", "libx264", "-preset", "ultrafast", "-bf", "2")
_VP9 = ("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8")


@dataclass(frozen=True, slots=True)
class _OffsetProject:
    audio_dir: Path
    # 대역 필터가 검출 시각을 늦추므로 녹음 원본의 알려진 클릭으로 잰 편향을 빼서 오차를 양쪽으로 같게 본다.
    click_bias_seconds: float
    full_dir: Path
    partial_dir: Path
    late: Path
    late_aac: Path
    early: Path
    lead: Path
    partial_late: Path
    after_dir: Path
    after_video: Path


@dataclass(frozen=True, slots=True)
class _MatroskaProject:
    full_dir: Path
    partial_dir: Path
    late_mkv: Path
    late_webm: Path
    late_mkv_aac: Path
    partial_mkv: Path
    partial_webm: Path


@dataclass(frozen=True, slots=True)
class _ShortRecordingProject:
    audio_dir: Path
    recording: Path
    video_dir: Path
    late: Path


@dataclass(frozen=True, slots=True)
class _ProcessRun:
    report: dict[str, Any]

    def match(self, source: Path) -> dict[str, Any]:
        return next(match for match in self.report["matches"] if match["video"] == str(source))


def _ffmpeg(*arguments: str) -> None:
    run_command(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *arguments])


def _tone(frequency: int, *seconds: float, duration: float) -> str:
    gates = "+".join(rf"between(t\,{at}\,{at + 0.02})" for at in seconds)
    return rf"aevalsrc=exprs=if({gates}\,0.2*sin(2*PI*{frequency}*t)\,0):s=48000:d={duration}"


def _flash_video(duration: float, drawn_at: float, *, start: float = 0.0) -> tuple[str, str]:
    source = f"testsrc2=size=180x320:rate=24:duration={duration}"
    delay = f",setpts=PTS+{start}/TB" if start else ""
    chain = (
        "format=yuv420p,drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:"
        f"enable='between(t,{drawn_at},{drawn_at + 0.04})'{delay}"
    )
    return source, chain


def _encode_camera(
    output: Path,
    audio_inputs: list[str],
    audio_graph: str,
    video: tuple[str, str],
    *,
    audio_codec: str = "pcm_s16le",
    video_codec: tuple[str, ...] = _H264,
) -> None:
    video_source, video_chain = video
    video_input = len(audio_inputs)
    _ffmpeg(
        *(argument for source in audio_inputs for argument in ("-f", "lavfi", "-i", source)),
        "-f",
        "lavfi",
        "-i",
        video_source,
        "-filter_complex",
        f"{audio_graph}[a];[{video_input}:v]{video_chain}[v]",
        "-map",
        "[v]",
        "-map",
        "[a]",
        *video_codec,
        # FFmpeg 6.1은 MOV에 기본 CFR을 적용해 늦게 시작한 영상의 앞을 복제 프레임으로 채운다.
        "-fps_mode:v",
        "passthrough",
        "-c:a",
        audio_codec,
        str(output),
    )


def _partial_camera_audio(delay_seconds: float) -> tuple[list[str], str]:
    """무관한 5초, 녹음 3초부터 6초, 무관한 5초, 녹음 15초부터 6초를 이은 카메라 오디오를 만든다.

    두 일치 구간의 오프셋이 달라 전체 일치가 아닌 부분 일치가 된다. 녹음 5초의 클릭은 오디오 7초에 놓인다.
    """
    inputs = [
        _NOISE.format(seed=101, duration=5),
        _tone(3000, 2.0, duration=5),
        _RECORDER_NOISE,
        _NOISE.format(seed=102, duration=5),
    ]
    graph = (
        f"{_CAMERA_AUDIO}[head];[2:a]asplit[recorder_first][recorder_second];"
        "[recorder_first]atrim=start=3:end=9,asetpts=PTS-STARTPTS[first];"
        "[recorder_second]atrim=start=15:end=21,asetpts=PTS-STARTPTS[second];"
        "[head][first][3:a][second]concat=n=4:v=0:a=1,"
        f"asetpts=PTS-STARTPTS+{delay_seconds}/TB"
    )
    return inputs, graph


def _start_time(path: Path, codec_type: str) -> float:
    streams = probe_media(path)["streams"]
    return float(next(stream for stream in streams if stream["codec_type"] == codec_type)["start_time"])


@pytest.fixture(scope="module")
def offset_project(tmp_path_factory: pytest.TempPathFactory) -> _OffsetProject:
    """녹음 시각 5초의 1kHz 클릭이 화면 2초의 흰 프레임과 같은 순간인 공개 합성 원본을 만든다.

    카메라 오디오는 녹음과 같은 seed의 잡음에 3kHz 표식만 더해 mix 출력에서 두 원본을 구분한다.
    """
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")

    root = tmp_path_factory.mktemp("recordersync-camera-audio-offset-e2e")
    audio_dir = root / "audio"
    full_dir = root / "full"
    partial_dir = root / "partial"
    after_dir = root / "after"
    for directory in (audio_dir, full_dir, partial_dir, after_dir):
        directory.mkdir()

    recorder_noise = _RECORDER_NOISE
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        recorder_noise,
        "-f",
        "lavfi",
        "-i",
        _tone(1000, _RECORDER_CLICK_SECONDS, duration=24),
        "-filter_complex",
        "[0:a][1:a]amix=inputs=2:normalize=0[a]",
        "-map",
        "[a]",
        "-c:a",
        "pcm_s16le",
        str(audio_dir / "REC.wav"),
    )
    camera_audio = _CAMERA_AUDIO
    camera_marker = _tone(3000, 5.0, duration=24)

    # 오디오 트랙만 늦게 시작한다. 녹음 3.5초부터의 카메라음이 컨테이너 0.5초에 놓인다.
    late = full_dir / "late.mov"
    _encode_camera(
        late,
        [recorder_noise, camera_marker],
        f"{camera_audio},atrim=start=3.5:end=9,asetpts=PTS-STARTPTS+{_AUDIO_DELAY_SECONDS}/TB",
        _flash_video(6.0, _FLASH_SECONDS),
    )
    # AAC 원본도 ffprobe 오디오 start_time이 첫 디코딩 샘플이어야 매칭 기준과 맞는다. FFmpeg가 만든 MOV는
    # priming을 건너뛰지 않으므로 그 샘플은 priming의 첫 샘플이다.
    late_aac = full_dir / "late-aac.mov"
    _encode_camera(
        late_aac,
        [recorder_noise, camera_marker],
        f"{camera_audio},atrim=start={3.5 + _AAC_PRIMING_SECONDS}:end=9,"
        f"asetpts=PTS-STARTPTS+{_AUDIO_DELAY_SECONDS + _AAC_PRIMING_SECONDS}/TB",
        _flash_video(6.0, _FLASH_SECONDS),
        audio_codec="aac",
    )
    # 영상 트랙만 늦게 시작한다. 이때 출력 0초는 카메라 오디오 첫 샘플이다.
    early = full_dir / "early.mov"
    _encode_camera(
        early,
        [recorder_noise, camera_marker],
        f"{camera_audio},atrim=start=3:end=8.5,asetpts=PTS-STARTPTS",
        _flash_video(5.5, _FLASH_SECONDS - _AUDIO_DELAY_SECONDS, start=_AUDIO_DELAY_SECONDS),
    )
    # 카메라 오디오 첫 샘플이 녹음 0.25초라 컨테이너 0초에 해당하는 녹음이 없다. 출력 앞 0.25초는 무음이어야
    # 녹음 5초의 클릭이 컨테이너 5.25초에 맞는다.
    lead = full_dir / "lead.mov"
    _encode_camera(
        lead,
        [recorder_noise, camera_marker],
        f"{camera_audio},atrim=start=0.25:end=5.75,asetpts=PTS-STARTPTS+{_AUDIO_DELAY_SECONDS}/TB",
        _flash_video(6.0, _LEAD_FLASH_SECONDS),
    )
    # 녹음 5초의 클릭은 컨테이너 7.5초다.
    partial_late = partial_dir / "partial-late.mov"
    _encode_camera(
        partial_late,
        *_partial_camera_audio(_AUDIO_DELAY_SECONDS),
        _flash_video(22.5, _PARTIAL_FLASH_SECONDS),
    )

    # 영상은 0초부터 6초까지이고 카메라 오디오는 8초부터 시작한다. 컨테이너 길이는 오디오 끝인 14초라
    # 컨테이너 길이와만 비교하면 걸러지지 않는다.
    after_video = after_dir / "after-video.mov"
    _encode_camera(
        after_video,
        [recorder_noise, camera_marker],
        f"{camera_audio},atrim=start=3.5:end=9.5,asetpts=PTS-STARTPTS+{_AFTER_VIDEO_AUDIO_SECONDS}/TB",
        _flash_video(6.0, _FLASH_SECONDS),
    )

    for delayed_audio in (late, late_aac, lead, partial_late):
        assert _start_time(delayed_audio, "audio") == pytest.approx(_AUDIO_DELAY_SECONDS, abs=0.001)
        assert _start_time(delayed_audio, "video") == pytest.approx(0.0, abs=0.001)
    assert _start_time(early, "video") == pytest.approx(_AUDIO_DELAY_SECONDS, abs=0.001)
    assert _start_time(early, "audio") == pytest.approx(0.0, abs=0.001)
    click_bias = _tone_onset_from_first_sample(audio_dir / "REC.wav", 1000) - _RECORDER_CLICK_SECONDS
    return _OffsetProject(
        audio_dir,
        click_bias,
        full_dir,
        partial_dir,
        late,
        late_aac,
        early,
        lead,
        partial_late,
        after_dir,
        after_video,
    )


@pytest.fixture(scope="module")
def matroska_project(
    offset_project: _OffsetProject,
    tmp_path_factory: pytest.TempPathFactory,
) -> _MatroskaProject:
    """카메라 오디오가 ffprobe 기본 탐색 범위 밖에서 시작하는 MKV(PCM·AAC)·WebM(Opus) 공개 합성 원본을 만든다.

    FFmpeg 확인과 녹음 파일은 offset_project를 따른다. 두 컨테이너의 출력 이름이 겹치지 않도록 stem을 다르게 둔다.
    """
    del offset_project
    root = tmp_path_factory.mktemp("recordersync-matroska-audio-start-e2e")
    full_dir = root / "full"
    partial_dir = root / "partial"
    for directory in (full_dir, partial_dir):
        directory.mkdir()

    # 이름: (확장자, 오디오 코덱, 영상 코덱)
    formats = {
        "mkv": ("mkv", "pcm_s16le", _H264),
        "webm": ("webm", "libopus", _VP9),
        "mkv-aac": ("mkv", "aac", _H264),
    }
    late: dict[str, Path] = {}
    partial: dict[str, Path] = {}
    for name, (extension, audio_codec, video_codec) in formats.items():
        late[name] = full_dir / f"late-{name}.{extension}"
        _encode_camera(
            late[name],
            [_RECORDER_NOISE, _tone(3000, 5.0, duration=24)],
            f"{_CAMERA_AUDIO},atrim=start=0.5:end=6.5,asetpts=PTS-STARTPTS+{_MATROSKA_AUDIO_DELAY_SECONDS}/TB",
            _flash_video(12.0, _MATROSKA_FLASH_SECONDS),
            audio_codec=audio_codec,
            video_codec=video_codec,
        )
        if name == "mkv-aac":
            continue
        partial[name] = partial_dir / f"partial-late-{name}.{extension}"
        _encode_camera(
            partial[name],
            *_partial_camera_audio(_MATROSKA_AUDIO_DELAY_SECONDS),
            _flash_video(28.5, _MATROSKA_PARTIAL_FLASH_SECONDS),
            audio_codec=audio_codec,
            video_codec=video_codec,
        )

    # 첫 오디오 패킷이 기본 탐색 범위 밖이라 ffprobe 기본 실행은 오디오 시작을 컨테이너 시작으로 채워 보고한다.
    # 이 전제가 깨지면 아래 테스트가 이슈 상황을 재현하지 못하므로 먼저 확인한다.
    for source in (*late.values(), *partial.values()):
        assert probe_media(source)["format"]["format_name"] == "matroska,webm"
        assert _start_time(source, "audio") == pytest.approx(0.0, abs=0.001)
        assert _start_time(source, "video") == pytest.approx(0.0, abs=0.001)
    return _MatroskaProject(
        full_dir,
        partial_dir,
        late["mkv"],
        late["webm"],
        late["mkv-aac"],
        partial["mkv"],
        partial["webm"],
    )


@pytest.fixture(scope="module")
def short_recording_project(
    offset_project: _OffsetProject,
    tmp_path_factory: pytest.TempPathFactory,
) -> _ShortRecordingProject:
    """late.mov와 영상 끝보다 시작 차이 안에서 먼저 끝나는 같은 녹음을 따로 둔다."""
    root = tmp_path_factory.mktemp("recordersync-short-recording-e2e")
    audio_dir = root / "audio"
    video_dir = root / "video"
    for directory in (audio_dir, video_dir):
        directory.mkdir()
    recording = audio_dir / "REC.wav"
    _ffmpeg(
        "-i",
        str(offset_project.audio_dir / "REC.wav"),
        "-t",
        str(_SHORT_RECORDING_SECONDS),
        "-c:a",
        "pcm_s16le",
        str(recording),
    )
    late = video_dir / "late.mov"
    shutil.copyfile(offset_project.late, late)
    return _ShortRecordingProject(audio_dir, recording, video_dir, late)


def _process(video_dir: Path, audio_dir: Path, output_dir: Path, mode: str, video_mode: str) -> _ProcessRun:
    # mix 기본 외부 볼륨은 클릭을 카메라 잡음보다 낮추므로 두 원본을 같은 볼륨으로 합산한다.
    volume = ["--external-audio-volume", "1"] if mode == "mix" else []
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "recordersync",
            "process",
            str(video_dir),
            "--audio-dir",
            str(audio_dir),
            "--output-dir",
            str(output_dir),
            "--mode",
            mode,
            "--video-mode",
            video_mode,
            *volume,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr
    return _ProcessRun(json.loads(result.stdout))


@pytest.fixture(scope="module")
def processed(
    offset_project: _OffsetProject,
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[[Path, str, str], _ProcessRun]:
    runs: dict[tuple[Path, str, str], _ProcessRun] = {}

    def run(video_dir: Path, mode: str, video_mode: str) -> _ProcessRun:
        key = (video_dir, mode, video_mode)
        if key not in runs:
            runs[key] = _process(
                video_dir,
                offset_project.audio_dir,
                tmp_path_factory.mktemp(f"{video_dir.name}-{mode}-{video_mode}"),
                mode,
                video_mode,
            )
        return runs[key]

    return run


def _flash_seconds(path: Path) -> float:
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
            "scale=16:16,format=gray",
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
    frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 256)
    return probe_video_timestamps(path)[int(np.argmax(frames.mean(axis=1)))]


def _tone_onset_from_first_sample(path: Path, frequency: int) -> float:
    """첫 오디오 스트림의 첫 샘플부터 해당 주파수 표식이 시작될 때까지의 시간을 구한다."""
    band = f"bandpass=f={frequency}:width_type=h:w=60"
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
            "-af",
            f"{band},{band}",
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
    return int(np.argmax(envelope > envelope.max() / 2)) / 48000


def _tone_onset_seconds(path: Path, frequency: int) -> float:
    """첫 오디오 스트림에서 해당 주파수 표식이 시작되는 컨테이너 시각을 찾는다."""
    return _start_time(path, "audio") + _tone_onset_from_first_sample(path, frequency)


def _external_click_seconds(project: _OffsetProject, path: Path) -> float:
    return _tone_onset_seconds(path, 1000) - project.click_bias_seconds


def _duration(path: Path, codec_type: str) -> float:
    streams = probe_media(path)["streams"]
    return float(next(stream for stream in streams if stream["codec_type"] == codec_type)["duration"])


def _audio_rms(path: Path, start: float, end: float) -> float:
    """첫 오디오 스트림의 [start, end) 구간 RMS를 구한다."""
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
            "-af",
            f"atrim=start={start}:end={end}",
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
    assert samples.size > 0
    return float(np.sqrt(np.mean(np.square(samples))))


_MODES = [
    pytest.param(mode, video_mode, id=f"{mode}-{video_mode}")
    for mode in ("replace", "mix", "fallback")
    for video_mode in ("auto", "encode")
]
_LATE_SOURCES = pytest.mark.parametrize("late_source", ["late", "late_aac"])


@_LATE_SOURCES
@pytest.mark.parametrize(("mode", "video_mode"), _MODES)
def test_오디오가_늦게_시작한_원본도_외부_녹음을_화면과_같은_시각에_둔다(
    offset_project: _OffsetProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    mode: str,
    video_mode: str,
    late_source: str,
) -> None:
    source = getattr(offset_project, late_source)
    match = processed(offset_project.full_dir, mode, video_mode).match(source)
    output = Path(match["output"])

    assert match["status"] == "matched"
    assert _flash_seconds(output) == pytest.approx(_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )


@pytest.mark.parametrize(("mode", "video_mode"), _MODES)
def test_녹음이_카메라_오디오보다_늦게_시작하면_앞을_무음으로_채워_화면과_같은_시각에_둔다(
    offset_project: _OffsetProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    mode: str,
    video_mode: str,
) -> None:
    match = processed(offset_project.full_dir, mode, video_mode).match(offset_project.lead)
    output = Path(match["output"])

    assert match["status"] == "matched"
    assert match["external_start_seconds"] < _AUDIO_DELAY_SECONDS
    assert _flash_seconds(output) == pytest.approx(_LEAD_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _LEAD_FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )
    # 앞 무음이 빠지면 외부 녹음이 앞당겨지는 만큼 출력 오디오도 짧아진다. 한 AAC 프레임 안의 차이만 허용한다.
    assert _duration(output, "audio") == pytest.approx(_duration(offset_project.lead, "video"), abs=0.025)


@pytest.mark.parametrize(("mode", "video_mode"), _MODES)
def test_영상이_늦게_시작한_원본의_외부_녹음_배치는_그대로_유지한다(
    offset_project: _OffsetProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    mode: str,
    video_mode: str,
) -> None:
    match = processed(offset_project.full_dir, mode, video_mode).match(offset_project.early)
    output = Path(match["output"])

    assert match["status"] == "matched"
    assert _flash_seconds(output) == pytest.approx(_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )


@_LATE_SOURCES
@pytest.mark.parametrize("video_mode", ["auto", "encode"])
def test_믹스는_늦게_시작한_카메라_오디오를_원래_시각에_합산한다(
    offset_project: _OffsetProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    video_mode: str,
    late_source: str,
) -> None:
    source = getattr(offset_project, late_source)
    output = Path(processed(offset_project.full_dir, "mix", video_mode).match(source)["output"])

    assert _tone_onset_seconds(output, 3000) == pytest.approx(
        _tone_onset_seconds(source, 3000),
        abs=_SYNC_TOLERANCE_SECONDS,
    )


@pytest.mark.parametrize("video_mode", ["auto", "encode"])
def test_폴백은_늦게_시작한_카메라_오디오의_부분_일치와_카메라음을_원래_시각에_둔다(
    offset_project: _OffsetProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    video_mode: str,
) -> None:
    source = offset_project.partial_late
    match = processed(offset_project.partial_dir, "fallback", video_mode).match(source)
    output = Path(match["output"])

    assert match["status"] == "partial"
    assert match["segments"][0]["video_start_seconds"] > 0
    assert _flash_seconds(output) == pytest.approx(_PARTIAL_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _PARTIAL_FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )
    assert _tone_onset_seconds(output, 3000) == pytest.approx(
        _tone_onset_seconds(source, 3000),
        abs=_SYNC_TOLERANCE_SECONDS,
    )


@pytest.mark.parametrize("mode", ["replace", "mix", "fallback"])
def test_녹음이_영상_끝보다_시작_차이_안에서_먼저_끝나도_렌더하고_화면과_같은_시각에_둔다(
    offset_project: _OffsetProject,
    short_recording_project: _ShortRecordingProject,
    tmp_path: Path,
    mode: str,
) -> None:
    project = short_recording_project
    match = _process(project.video_dir, project.audio_dir, tmp_path / "output", mode, "auto").match(project.late)

    # 시작 차이를 반영하지 않은 녹음 끝은 녹음보다 길고, 실제로 읽는 녹음 끝은 녹음 안에 있어야 이 경계를 검증한다.
    container = float(probe_media(project.late)["format"]["duration"])
    recording = float(probe_media(project.recording)["format"]["duration"])
    start = match["external_start_seconds"]
    tempo = match["tempo_ratio"]
    assert start + container * tempo > recording + 0.1
    assert start + (container - _AUDIO_DELAY_SECONDS) * tempo < recording - 0.1
    assert match["status"] == "matched"
    output = Path(match["output"])
    assert _flash_seconds(output) == pytest.approx(_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )
    # 녹음이 출력 끝까지 닿으면 마지막 구간도 무음으로 채우지 않고 녹음 잡음이 남는다. mix는 녹음이 끝나도
    # 같은 잡음의 카메라음이 남아 무음을 구별하지 못하므로 replace·fallback에서만 확인한다.
    if mode != "mix":
        end = _duration(output, "audio")
        assert _audio_rms(output, end - 0.3, end - 0.05) > 0.5 * _audio_rms(output, 3.0, 3.25)


def test_마지막_영상_프레임_뒤에_시작한_카메라_오디오는_렌더하지_않고_사유를_남긴다(
    offset_project: _OffsetProject,
    tmp_path: Path,
) -> None:
    source = offset_project.after_video
    audio_start = _start_time(source, "audio")
    assert audio_start == pytest.approx(_AFTER_VIDEO_AUDIO_SECONDS, abs=0.001)
    assert audio_start < float(probe_media(source)["format"]["duration"])
    assert audio_start > _duration(source, "video")
    output_dir = tmp_path / "output"

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "recordersync",
            "process",
            str(offset_project.after_dir),
            "--audio-dir",
            str(offset_project.audio_dir),
            "--output-dir",
            str(output_dir),
            "--mode",
            "replace",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    match = _ProcessRun(json.loads(result.stdout)).match(source)

    assert result.returncode == 2, result.stderr
    assert match["status"] == "error"
    assert match["reason"].startswith("카메라 오디오가 마지막 영상 프레임 뒤에서 시작합니다")
    assert match["output"] is None
    assert not list(output_dir.glob("*.mp4"))


_MATROSKA_SOURCES = pytest.mark.parametrize("container", ["mkv", "webm"])


@pytest.fixture
def two_track_mkv(tmp_path: Path, offset_project: _OffsetProject) -> Path:
    del offset_project  # FFmpeg 설치 여부를 확인한다.
    # 같은 녹음에서 첫 트랙은 8초부터 잘라 화면 6초에, 기본 트랙은 2초부터 잘라 화면 0초에 놓는다.
    # 두 트랙의 내용은 동기화돼도 기본 트랙으로 매칭한 뒤 첫 트랙의 지연을 적용하면 클릭이 6초 늦어진다.
    source = tmp_path / "two-tracks.mkv"
    video, flash = _flash_video(12, 3)
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        video,
        "-f",
        "lavfi",
        "-i",
        _RECORDER_NOISE,
        "-filter_complex",
        f"[0:v]{flash}[v];[1:a]asplit[first][second];"
        "[first]atrim=start=8:end=14,asetpts=PTS-STARTPTS+6/TB[a0];"
        "[second]atrim=start=2:end=14,asetpts=PTS-STARTPTS[a1]",
        "-map",
        "[v]",
        "-map",
        "[a0]",
        "-map",
        "[a1]",
        *_H264,
        "-c:a",
        "pcm_s16le",
        "-disposition:a:0",
        "0",
        "-disposition:a:1",
        "default",
        str(source),
    )
    return source


def test_매트로스카_기본_트랙이_달라도_매칭과_시작_보정은_첫_오디오를_쓴다(
    two_track_mkv: Path,
    offset_project: _OffsetProject,
    processed: Callable[[Path, str, str], _ProcessRun],
) -> None:
    match = processed(two_track_mkv.parent, "replace", "auto").match(two_track_mkv)
    assert match["status"] == "matched"
    output = Path(match["output"])
    assert _flash_seconds(output) == pytest.approx(3.0, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(3.0, abs=_SYNC_TOLERANCE_SECONDS)
    assert match["external_start_seconds"] == pytest.approx(8.0, abs=0.001)


def test_공개_API도_매트로스카_기본_트랙이_달라도_첫_오디오로_매칭한다(
    two_track_mkv: Path, offset_project: _OffsetProject
) -> None:
    sessions = discover_sessions(offset_project.audio_dir)
    (match,) = match_videos([two_track_mkv], sessions)
    assert match.external_start_seconds == pytest.approx(8.0, abs=0.001)


@pytest.mark.parametrize("mode", ["mix", "fallback"])
def test_매트로스카_두_번째_트랙이_기본이어도_첫_트랙의_카메라음이_남는다(
    tmp_path: Path,
    matroska_project: _MatroskaProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    mode: str,
) -> None:
    first = matroska_project.late_mkv if mode == "mix" else matroska_project.partial_mkv
    source = tmp_path / "silent-default.mkv"
    _ffmpeg(
        "-i",
        str(first),
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=mono:d=12",
        "-map",
        "0",
        "-map",
        "1:a",
        "-c",
        "copy",
        "-disposition:a:0",
        "0",
        "-disposition:a:1",
        "default",
        str(source),
    )
    match = processed(tmp_path, mode, "auto").match(source)
    assert match["status"] == ("matched" if mode == "mix" else "partial")
    assert _tone_onset_seconds(Path(match["output"]), 3000) == pytest.approx(
        _matroska_marker_seconds(first), abs=_SYNC_TOLERANCE_SECONDS
    )


def test_오퍼스가_앞의_네_패킷을_모두_건너뛰어도_첫_디코딩_프레임까지_읽는다(
    tmp_path: Path,
    offset_project: _OffsetProject,
    matroska_project: _MatroskaProject,
    processed: Callable[[Path, str, str], _ProcessRun],
) -> None:
    source = tmp_path / "long-preskip.webm"
    _ffmpeg(
        "-i",
        str(matroska_project.late_webm),
        "-c:v",
        "copy",
        "-c:a",
        "libopus",
        "-frame_duration",
        "2.5",
        str(source),
    )
    # FFmpeg가 직접 설정할 수 없는 10ms pre-skip을 이 테스트에서 합성한 WebM 헤더 두 곳에 같은 길이로 기록한다.
    data = bytearray(source.read_bytes())
    pre_skip = data.index(b"OpusHead") + 10
    codec_delay = data.index(bytes.fromhex("56aa83")) + 3
    assert int.from_bytes(data[pre_skip : pre_skip + 2], "little") == 120
    assert int.from_bytes(data[codec_delay : codec_delay + 3], "big") == 2_500_000
    data[pre_skip : pre_skip + 2] = (480).to_bytes(2, "little")
    data[codec_delay : codec_delay + 3] = (10_000_000).to_bytes(3, "big")
    source.write_bytes(data)

    assert _start_time(source, "audio") == pytest.approx(0.0, abs=0.001)
    match = processed(tmp_path, "replace", "auto").match(source)
    assert match["status"] == "matched"
    output = Path(match["output"])
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _flash_seconds(output), abs=_SYNC_TOLERANCE_SECONDS
    )


def _matroska_marker_seconds(pcm_source: Path) -> float:
    """원본 카메라음 표식의 컨테이너 시각.

    기본 ffprobe는 원본의 오디오 시작을 0으로 보고하므로, 코덱 지연 없이 첫 샘플이 지연 위치에 놓인 PCM 원본에서
    만든 지연과 표식까지의 시간으로 구한다. 같은 구성의 다른 코덱 원본도 표식은 같은 컨테이너 시각에 있다.
    """
    return _MATROSKA_AUDIO_DELAY_SECONDS + _tone_onset_from_first_sample(pcm_source, 3000)


@_MATROSKA_SOURCES
@pytest.mark.parametrize("mode", ["replace", "mix"])
def test_매트로스카_오디오가_기본_탐색_범위_밖에서_시작해도_외부_녹음을_화면과_같은_시각에_둔다(
    offset_project: _OffsetProject,
    matroska_project: _MatroskaProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    mode: str,
    container: str,
) -> None:
    source = getattr(matroska_project, f"late_{container}")
    match = processed(matroska_project.full_dir, mode, "auto").match(source)
    output = Path(match["output"])

    assert match["status"] == "matched"
    assert _flash_seconds(output) == pytest.approx(_MATROSKA_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _MATROSKA_FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )
    if mode == "mix":
        assert _tone_onset_seconds(output, 3000) == pytest.approx(
            _matroska_marker_seconds(matroska_project.late_mkv),
            abs=_SYNC_TOLERANCE_SECONDS,
        )


def test_매트로스카_AAC_믹스는_기본_탐색_범위_밖에서_시작한_카메라_오디오를_원래_시각에_합산한다(
    matroska_project: _MatroskaProject,
    processed: Callable[[Path, str, str], _ProcessRun],
) -> None:
    match = processed(matroska_project.full_dir, "mix", "auto").match(matroska_project.late_mkv_aac)
    output = Path(match["output"])

    assert match["status"] == "matched"
    assert _flash_seconds(output) == pytest.approx(_MATROSKA_FLASH_SECONDS, abs=0.001)
    # 카메라음 배치는 매칭 격자와 무관하게 읽은 오디오 시작 시각만 따른다. 첫 디코딩 샘플이 FFmpeg 버전마다
    # priming만큼 달라도 그 버전의 시작 시각과 디코딩이 같은 기준이면 표식은 원래 시각에 남는다.
    assert _tone_onset_seconds(output, 3000) == pytest.approx(
        _matroska_marker_seconds(matroska_project.late_mkv),
        abs=_SYNC_TOLERANCE_SECONDS,
    )


@_MATROSKA_SOURCES
def test_매트로스카_폴백은_기본_탐색_범위_밖에서_시작한_카메라_오디오의_부분_일치와_카메라음을_원래_시각에_둔다(
    offset_project: _OffsetProject,
    matroska_project: _MatroskaProject,
    processed: Callable[[Path, str, str], _ProcessRun],
    container: str,
) -> None:
    source = getattr(matroska_project, f"partial_{container}")
    match = processed(matroska_project.partial_dir, "fallback", "auto").match(source)
    output = Path(match["output"])

    assert match["status"] == "partial"
    assert match["segments"][0]["video_start_seconds"] > 0
    assert _flash_seconds(output) == pytest.approx(_MATROSKA_PARTIAL_FLASH_SECONDS, abs=0.001)
    assert _external_click_seconds(offset_project, output) == pytest.approx(
        _MATROSKA_PARTIAL_FLASH_SECONDS,
        abs=_SYNC_TOLERANCE_SECONDS,
    )
    assert _tone_onset_seconds(output, 3000) == pytest.approx(
        _matroska_marker_seconds(matroska_project.partial_mkv),
        abs=_SYNC_TOLERANCE_SECONDS,
    )
