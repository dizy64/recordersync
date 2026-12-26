"""도중에 멈춘 FFmpeg를 끝없이 기다리지 않고, FFmpeg 8.0.1을 멈추게 하는 원본도 끝까지 렌더하는지 확인한다."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from recordersync import decoding, render
from recordersync.media import FFmpegTools
from recordersync.models import RecordingSession
from recordersync.render import FFmpegCommandBuilder, FFmpegRenderer, RenderMode, RenderPlan, RenderSegment
from recordersync.video_processing import VideoMode, decide_video_processing

from .conftest import StreamCopySyntheticProject, probe_media, run_command

pytestmark = pytest.mark.e2e

CLI = (sys.executable, str(Path(__file__).with_name("short_stall_cli.py")))
STALLED_REASON = "FFmpeg가 10분 동안 진행하지 않아 중단했습니다."
# 합성 신호의 peak가 높아 기본 목표 음량으로는 렌더하지 않는다.
QUIET_LEVELS = (
    *("--target-lufs", "-30", "--max-true-peak-dbtp", "-1"),
    *("--output-channel-layout", "stereo", "--loudness-tolerance-lu", "0.5"),
)


def _ffmpeg_stalling_on(directory: Path, stalled_command: str) -> None:
    """`clip-1`의 렌더나 음량 분석만 도중에 멈추고 나머지는 실제 FFmpeg로 실행하는 명령."""

    ffmpeg = directory / "ffmpeg"
    ffmpeg.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "arguments = sys.argv[1:]\n"
        "rendering = arguments[-1].endswith('.tmp.mp4')\n"
        f"stalled = rendering == {stalled_command == 'render'} and 'clip-1' in ' '.join(arguments)\n"
        "if not stalled:\n"
        f"    os.execv({shutil.which('ffmpeg')!r}, ['ffmpeg', *arguments])\n"
        "if rendering:\n"
        "    open(arguments[-1], 'wb').write(bytes(100_000))\n"
        "time.sleep(600)\n"
    )
    ffmpeg.chmod(0o755)


@pytest.mark.parametrize("storage", ["ssd", "disk"])
@pytest.mark.parametrize("stalled_command", ["render", "loudness"])
def test_process는_멈춘_영상만_오류로_남기고_기존_결과와_다른_영상을_그대로_처리한다(
    stream_copy_project: StreamCopySyntheticProject, tmp_path: Path, storage: str, stalled_command: str
) -> None:
    video_dir, output_dir, temp_dir, bin_dir = (tmp_path / name for name in ("video", "output", "temp", "bin"))
    for directory in (video_dir, output_dir, temp_dir, bin_dir):
        directory.mkdir()
    for index in range(4):
        shutil.copy(stream_copy_project.compatible_h264, video_dir / f"clip-{index}.mov")
        (output_dir / f"clip-{index}.mp4").write_bytes(b"previous result")
    _ffmpeg_stalling_on(bin_dir, stalled_command)
    plan = tmp_path / "plan.json"

    def run(path: str, *arguments: object) -> subprocess.CompletedProcess[str]:
        environment = {**os.environ, "PATH": path, "TMPDIR": str(temp_dir)}
        command = [*CLI, storage, *map(str, arguments)]
        return subprocess.run(command, env=environment, capture_output=True, text=True, check=False, timeout=60)

    path = os.environ["PATH"]
    run(path, "analyze", video_dir, "--audio-dir", stream_copy_project.audio_dir, "--report", plan)
    result = run(
        f"{bin_dir}{os.pathsep}{path}",
        *("process", video_dir, "--analysis-report", plan, "--output-dir", output_dir, "--overwrite"),
        *("--report", tmp_path / "report.json", "--mode", "mix", *QUIET_LEVELS),
    )

    assert result.returncode == 2, result.stderr
    matches = json.loads(result.stdout)["matches"]
    assert json.loads((tmp_path / "report.json").read_text())["matches"] == matches
    assert {Path(match["video"]).stem: (match["status"], match["reason"]) for match in matches} == {
        "clip-0": ("matched", None),
        "clip-1": ("error", STALLED_REASON),
        "clip-2": ("matched", None),
        "clip-3": ("matched", None),
    }
    assert sorted(path.name for path in output_dir.iterdir()) == [f"clip-{index}.mp4" for index in range(4)]
    assert (output_dir / "clip-1.mp4").read_bytes() == b"previous result"
    seconds = float(probe_media(stream_copy_project.compatible_h264)["format"]["duration"])
    for index in (0, 2, 3):
        rendered = probe_media(output_dir / f"clip-{index}.mp4")
        assert float(rendered["format"]["duration"]) == pytest.approx(seconds, abs=0.1)
    assert list(temp_dir.iterdir()) == []


@pytest.fixture(scope="module")
def interleaved_media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """소리 1초와 영상 1초가 번갈아 저장된 영상과 녹음.

    FFmpeg 8.0.1은 한 번 연 원본에서 영상을 복사하며 소리를 필터에 넣으면 이 파일에서 거의 항상 멈춘다.
    """

    root = tmp_path_factory.mktemp("interleaved")
    noise = "anoisesrc=color=pink:seed=9:duration={}:sample_rate=48000:amplitude=0.1"
    picture = "testsrc2=size=180x320:rate=24:duration=12"
    codecs = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "24", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2"]
    inputs = ["-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", noise.format(12)]
    run_command(["ffmpeg", "-v", "error", *inputs, *codecs, str(root / "camera.mp4")])
    fragments = ["-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000"]
    streams = ["-map", "0:a", "-map", "0:v", "-c", "copy"]
    run_command(["ffmpeg", "-v", "error", "-i", str(root / "camera.mp4"), *streams, *fragments, str(root / "clip.mp4")])
    for name in ("REC.wav", "REC.mp3"):
        run_command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", noise.format(16), "-ac", "2", str(root / name)])
    return root


def _interleaved_plan(media: Path, output: Path, mode: RenderMode, recording: str) -> RenderPlan:
    tools = FFmpegTools()
    video = tools.probe_video(media / "clip.mp4")
    session = RecordingSession("session-001", (tools.probe_audio(media / recording),))
    processing = decide_video_processing(video, VideoMode.COPY)
    plan = RenderPlan(video, session, output, 1.0, 1.0, mode=mode, video_processing=processing)
    if mode is RenderMode.FALLBACK:
        segments = (RenderSegment(session, 2.0, 3.0, 3.0, 1.0), RenderSegment(session, 7.0, 8.0, 3.0, 1.0))
        return replace(plan, segments=segments)
    return plan


@pytest.mark.parametrize(("mode", "recording"), [(RenderMode.MIX, "REC.wav"), (RenderMode.FALLBACK, "REC.mp3")])
def test_소리와_영상이_덩어리로_번갈아_저장된_원본도_멈추지_않고_끝까지_렌더한다(
    interleaved_media: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RenderMode, recording: str
) -> None:
    monkeypatch.setattr(decoding, "_STALL_POLICY", replace(decoding._STALL_POLICY, limit_seconds=5.0))
    plan = _interleaved_plan(interleaved_media, tmp_path / "clip.mp4", mode, recording)

    # 멈추면 RenderStalledError로 실패한다.
    streams = probe_media(FFmpegRenderer().render(plan))["streams"]

    assert [float(stream["duration"]) for stream in streams] == pytest.approx([12.0, 12.0], abs=0.1)


def _packets(path: Path) -> str:
    """영상과 소리 패킷의 시각, 길이, 내용."""

    return run_command(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0", "-c", "copy", "-f", "framemd5", "-"])


@pytest.mark.parametrize(("mode", "recording"), [(RenderMode.MIX, "REC.wav"), (RenderMode.FALLBACK, "REC.mp3")])
def test_원본을_두_번_열어도_한_번_연_렌더와_영상과_소리가_같다(
    interleaved_media: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RenderMode, recording: str
) -> None:
    """결함이 고쳐진 FFmpeg에서도 두 번 여는 명령을 확인한다. 결함이 있으면 다른 mix와 fallback E2E가 이 명령을 쓴다."""

    if render._STALLING_FFMPEG_VERSION.match(render._ffmpeg_version("ffmpeg")):
        pytest.skip("원본을 한 번 여는 렌더가 멈추는 FFmpeg라 비교할 결과가 없습니다")
    opened_once = _interleaved_plan(interleaved_media, tmp_path / "once.mp4", mode, recording)
    opened_twice = replace(opened_once, output_path=tmp_path / "twice.mp4")
    expected = _packets(FFmpegRenderer().render(opened_once))
    monkeypatch.setattr(render, "_ffmpeg_version", lambda ffmpeg_path: "ffmpeg version 8.0.1")
    assert FFmpegCommandBuilder().camera_audio_input(opened_twice) > 0

    assert _packets(FFmpegRenderer().render(opened_twice)) == expected
