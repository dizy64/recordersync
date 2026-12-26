"""렌더 중 원본 영상을 끝까지 읽지 못한 결과가 성공으로 남지 않는지 실제 FFmpeg로 검증한다.

FFmpeg는 영상을 읽다 실패해도 거기서 영상이 끝난 것으로 보고 종료 코드 0을 낸다. 원래 손상된 영상도 같은 문구를 남길 수
있지만 지금처럼 읽은 만큼 렌더해야 한다. 디스크 이미지를 만들 수 없는 CI에서도 확인하도록, 렌더 중에만 난 읽기 실패는
렌더하는 동안만 원본을 손상시켜 흉내 낸다.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from recordersync.audio_levels import AudioLevelPolicy, OutputChannelLayout
from recordersync.media import FFmpegTools
from recordersync.models import RecordingSession
from recordersync.render import (
    FFmpegCommandBuilder,
    FFmpegRenderer,
    RenderError,
    RenderMode,
    RenderPlan,
    RenderSegment,
)
from recordersync.video_processing import VideoMode, decide_video_processing
from tests.e2e.conftest import DiskImageVolume, probe_media, run_command

pytestmark = pytest.mark.e2e

_CLIP_SECONDS = 12.0
_UNREADABLE = "Source video could not be read to the end"
_LOUDNESS_POLICY = AudioLevelPolicy(-24.0, -1.0, OutputChannelLayout.STEREO, 10.0)
_SCENARIOS = ["replace", "mix", "loudness", "fallback", "encode"]


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """1초마다 색인이 있는 MP4, 색인이 앞에 있는 MP4, MKV와 영상보다 긴 녹음."""

    root = tmp_path_factory.mktemp("unreadable-video")
    noise = "anoisesrc=color=pink:seed=9:duration={}:sample_rate=48000:amplitude=0.5"
    picture = f"testsrc2=size=180x320:rate=24:duration={_CLIP_SECONDS}"
    codecs = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "24", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2"]
    inputs = ["-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", noise.format(_CLIP_SECONDS)]
    run_command(["ffmpeg", "-v", "error", *inputs, *codecs, "-movflags", "+faststart", str(root / "clip.mp4")])
    fragments = ["-movflags", "+frag_keyframe+empty_moov+default_base_moof"]
    for name, options in (("clip.mkv", []), ("fragmented.mp4", fragments)):
        run_command(["ffmpeg", "-v", "error", "-i", str(root / "clip.mp4"), "-c", "copy", *options, str(root / name)])
    recording = ["-f", "lavfi", "-i", noise.format(_CLIP_SECONDS + 4), "-ac", "2"]
    run_command(["ffmpeg", "-v", "error", *recording, str(root / "REC.wav")])
    return root


def _plan(video_path: Path, recording: Path, output: Path, scenario: str = "replace") -> RenderPlan:
    tools = FFmpegTools()
    video = tools.probe_video(video_path)
    session = RecordingSession("session-001", (tools.probe_audio(recording),))
    processing = decide_video_processing(video, VideoMode.ENCODE if scenario == "encode" else VideoMode.AUTO)
    plan = RenderPlan(video, session, output, 1.0, 1.0, overwrite=True, video_processing=processing)
    if scenario == "mix":
        return replace(plan, mode=RenderMode.MIX)
    if scenario == "loudness":
        return replace(plan, mode=RenderMode.MIX, audio_level_policy=_LOUDNESS_POLICY)
    if scenario == "fallback":
        return replace(plan, mode=RenderMode.FALLBACK, segments=(RenderSegment(session, 2.0, 3.0, 4.0, 1.0),))
    return plan


def _video_seconds(path: Path) -> float:
    return next(float(stream["duration"]) for stream in probe_media(path)["streams"] if stream["codec_type"] == "video")


def _break_fragment(content: bytes) -> bytes:
    """가운데 조각의 첫 화면 크기를 터무니없는 값으로 바꾼다. FFmpeg는 읽기 오류로 보고 거기서 입력을 끝낸다."""

    video_runs = [match.start() for match in re.finditer(b"trun", content)][::2]
    run = video_runs[len(video_runs) // 2]
    flags = int.from_bytes(content[run + 5 : run + 8])
    assert flags & 0x200, "화면마다 크기가 적혀 있지 않음"
    # 이름, 버전과 flags, 화면 수 뒤에 있는 선택 항목(데이터 위치, 첫 화면 flags, 첫 화면 길이)을 건너뛴다.
    size_at = run + 12 + 4 * sum(bool(flags & option) for option in (0x1, 0x4, 0x100))
    return content[:size_at] + b"\xff" * 4 + content[size_at + 4 :]


def _break_while_rendering(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    """결과 영상을 만드는 명령이 실행되는 동안만 원본 영상의 가운데를 읽을 수 없게 한다."""

    content = video.read_bytes()
    run = FFmpegRenderer._run

    def run_while_broken(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        if not command[-1].endswith(".mp4"):
            return run(command, timeout)
        video.write_bytes(_break_fragment(content))
        try:
            return run(command, timeout)
        finally:
            video.write_bytes(content)

    monkeypatch.setattr(FFmpegRenderer, "_run", staticmethod(run_while_broken))


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_모든_렌더_방식이_렌더_중에만_읽지_못한_영상을_오류로_남기고_기존_결과를_보존한다(
    media: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    video = Path(shutil.copy(media / "fragmented.mp4", tmp_path))
    output = tmp_path / "out" / "clip.mp4"
    output.parent.mkdir()
    output.write_bytes(b"previous result")
    plan = _plan(video, media / "REC.wav", output, scenario)
    _break_while_rendering(monkeypatch, video)

    with pytest.raises(RenderError, match=_UNREADABLE):
        FFmpegRenderer().render(plan)

    assert output.read_bytes() == b"previous result"
    assert list(output.parent.iterdir()) == [output]


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_정상_영상은_모든_렌더_방식에서_끝까지_렌더한다(media: Path, tmp_path: Path, scenario: str) -> None:
    plan = _plan(media / "clip.mp4", media / "REC.wav", tmp_path / "out" / "clip.mp4", scenario)

    assert _video_seconds(FFmpegRenderer().render(plan)) == pytest.approx(_CLIP_SECONDS, abs=0.1)


def _cut(content: bytes) -> bytes:
    return content[: len(content) * 2 // 3]


def _break_middle(content: bytes) -> bytes:
    middle = len(content) // 2
    return content[:middle] + bytes(4_096) + content[middle + 4_096 :]


@pytest.mark.parametrize("scenario", ["replace", "mix", "fallback", "encode"])
@pytest.mark.parametrize(
    ("name", "damage", "seconds"),
    [
        pytest.param("fragmented.mp4", _break_fragment, _CLIP_SECONDS / 2, id="broken-fragment"),
        pytest.param("clip.mp4", _cut, _CLIP_SECONDS * 2 / 3, id="cut-mp4"),
        pytest.param("clip.mkv", _cut, _CLIP_SECONDS * 2 / 3, id="cut-mkv"),
        pytest.param("clip.mp4", _break_middle, _CLIP_SECONDS, id="broken-middle"),
        pytest.param("clip.mp4", lambda content: content + b"\xa5" * 4_096, _CLIP_SECONDS, id="trailing-junk"),
    ],
)
def test_원래_손상된_영상은_지금처럼_읽은_만큼_렌더한다(
    media: Path,
    tmp_path: Path,
    scenario: str,
    name: str,
    damage: Callable[[bytes], bytes],
    seconds: float,
) -> None:
    video = tmp_path / name
    video.write_bytes(damage((media / name).read_bytes()))

    rendered = FFmpegRenderer().render(_plan(video, media / "REC.wav", tmp_path / "out" / "clip.mp4", scenario))

    assert _video_seconds(rendered) == pytest.approx(seconds, abs=1.5)


@pytest.mark.parametrize("scenario", ["replace", "mix", "encode"])
@pytest.mark.parametrize("reattach", [pytest.param(False, id="gone"), pytest.param(True, id="reattached")])
def test_렌더_도중_분리된_볼륨의_영상은_바로_다시_연결돼도_오류로_남긴다(
    media: Path,
    tmp_path: Path,
    volume: DiskImageVolume,
    scenario: str,
    reattach: bool,
) -> None:
    video = Path(shutil.copy(media / "clip.mp4", volume.path))
    # 첫 입력인 원본 영상만 재생 속도로 천천히 읽어, 렌더가 끝나기 전에 볼륨을 분리할 시간을 만든다.
    slow_ffmpeg = tmp_path / "slow-ffmpeg"
    slow_ffmpeg.write_text('#!/bin/sh\nexec ffmpeg -re "$@"\n')
    slow_ffmpeg.chmod(0o755)
    plan = _plan(video, media / "REC.wav", tmp_path / "out" / "clip.mp4", scenario)

    with ThreadPoolExecutor(1) as executor:
        rendering = executor.submit(FFmpegRenderer(FFmpegCommandBuilder(str(slow_ffmpeg))).render, plan)
        deadline = time.monotonic() + 30
        while not list(tmp_path.glob("out/.clip.*")):
            assert time.monotonic() < deadline, "렌더를 시작하지 않음"
            time.sleep(0.05)
        time.sleep(1)
        volume.detach()
        if reattach:
            volume.attach()

        with pytest.raises(RenderError, match=_UNREADABLE):
            rendering.result()

    assert list(plan.output_path.parent.iterdir()) == []
