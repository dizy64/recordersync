"""렌더 중 녹음을 읽지 못하게 된 영상이 성공으로 남지 않는지 실제 FFmpeg로 검증한다.

볼륨 분리는 다음 녹음 조각이 사라지는 것으로 흉내 낸다. FFmpeg는 이때도 종료 코드 0을 내고 남은 구간을 무음으로 채운다.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

import numpy as np
import pytest

from recordersync.audio_levels import AudioLevelMetrics, AudioLevelPolicy, OutputChannelLayout
from recordersync.media import FFmpegTools
from recordersync.mix_analysis import FFmpegMixAnalyzer
from recordersync.models import RecordingSession
from recordersync.render import (
    AudioLevelRenderError,
    FFmpegAudioAnalyzer,
    FFmpegRenderer,
    RenderError,
    RenderMode,
    RenderPlan,
    RenderSegment,
)
from recordersync.render_batch import RenderTask, run_render_tasks
from recordersync.video_processing import VideoMode, decide_video_processing
from tests.e2e.conftest import FFMPEG_TIMEOUT_SECONDS, run_command

pytestmark = pytest.mark.e2e

_CLIP_SECONDS = 4.0
_CHUNK_SECONDS = 6.0
_ACROSS_BOUNDARY = _CHUNK_SECONDS - _CLIP_SECONDS / 2
_UNREADABLE = "Recorder audio could not be read to the end"
_ENCODINGS = {
    "wav": ("wav", ("-c:a", "pcm_s24le")),
    "aiff": ("aiff", ("-c:a", "pcm_s16be")),
    "flac": ("flac", ("-c:a", "flac")),
    "m4a": ("m4a", ("-c:a", "aac", "-b:a", "128k")),
    "mp3": ("mp3", ("-c:a", "libmp3lame", "-b:a", "128k")),
    "aac": ("aac", ("-c:a", "aac", "-b:a", "128k")),
}
_LOUDNESS_POLICY = AudioLevelPolicy(-24.0, -1.0, OutputChannelLayout.STEREO, 10.0)


@dataclass(frozen=True, slots=True)
class _Project:
    video: Path
    chunks: tuple[Path, Path]


def _record(path: Path, encoding: tuple[str, ...], *, seed: int, duration: float = _CHUNK_SECONDS) -> Path:
    source = f"anoisesrc=color=pink:seed={seed}:duration={duration}:sample_rate=48000:amplitude=0.5"
    run_command(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-ac", "2", *encoding, str(path)])
    return path


@pytest.fixture(scope="module")
def clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("unreadable-clip") / "clip.mov"
    noise = f"anoisesrc=color=pink:seed=9:duration={_CLIP_SECONDS}:sample_rate=48000:amplitude=0.5"
    picture = f"testsrc2=size=180x320:rate=24:duration={_CLIP_SECONDS}"
    codecs = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2"]
    run_command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", noise, *codecs, str(path)])
    return path


@pytest.fixture(scope="module", params=list(_ENCODINGS))
def recording(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return _record_chunks(tmp_path_factory.mktemp(f"unreadable-{request.param}"), request.param)


@pytest.fixture(scope="module")
def wav_recording(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return _record_chunks(tmp_path_factory.mktemp("unreadable-wav-only"), "wav")


def _record_chunks(root: Path, name: str) -> tuple[Path, Path]:
    extension, encoding = _ENCODINGS[name]
    return (
        _record(root / f"REC_1.{extension}", encoding, seed=1),
        _record(root / f"REC_2.{extension}", encoding, seed=2),
    )


def _project(clip: Path, recording: tuple[Path, Path], root: Path) -> _Project:
    """지워도 되는 녹음 복사본을 만든다."""

    first, second = (Path(shutil.copy(chunk, root / chunk.name)) for chunk in recording)
    return _Project(clip, (first, second))


def _plan(project: _Project, output: Path, external_start: float, video_mode: VideoMode = VideoMode.AUTO) -> RenderPlan:
    tools = FFmpegTools()
    video = tools.probe_video(project.video)
    session = RecordingSession("session-001", tuple(tools.probe_audio(chunk) for chunk in project.chunks))
    processing = decide_video_processing(video, video_mode)
    return RenderPlan(video, session, output, external_start, 1.0, video_processing=processing)


def _heard_seconds(path: Path) -> float:
    command = ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"]
    decoded = subprocess.run(command, capture_output=True, check=True, timeout=FFMPEG_TIMEOUT_SECONDS).stdout
    samples = np.frombuffer(decoded, dtype="<f4")
    windows = samples[: len(samples) // 800 * 800].reshape(-1, 800)
    return float(np.count_nonzero(np.sqrt(np.mean(np.square(windows), axis=1)) > 1e-4)) / 10


def _reattach_after_first_command(monkeypatch: pytest.MonkeyPatch, chunk: Path) -> None:
    """조각을 떼어 두었다가 렌더 명령이 끝난 직후 제자리에 돌려놓는다."""

    detached = chunk.rename(chunk.with_name("detached"))
    run = FFmpegRenderer._run

    def run_then_reattach(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return run(command, timeout)
        finally:
            with suppress(FileNotFoundError):
                detached.rename(chunk)

    monkeypatch.setattr(FFmpegRenderer, "_run", staticmethod(run_then_reattach))


class _DetachAfterAnalysis(FFmpegAudioAnalyzer):
    """음량 분석을 마친 뒤 렌더를 시작하기 전에 녹음이 사라지는 상황."""

    def __init__(self, detach: Callable[[], object]) -> None:
        super().__init__()
        self._detach = detach

    def measure_render_input(self, plan: RenderPlan, manifest_paths: object) -> AudioLevelMetrics:
        metrics = super().measure_render_input(plan, manifest_paths)  # type: ignore[arg-type]
        self._detach()
        return metrics


def test_다음_조각을_읽지_못한_영상은_오류로_남기고_기존_결과를_보존한다(
    clip: Path,
    recording: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    project = _project(clip, recording, tmp_path)
    output = tmp_path / "out" / "clip.mp4"
    output.parent.mkdir()
    output.write_bytes(b"previous result")
    plan = replace(_plan(project, output, _ACROSS_BOUNDARY), overwrite=True)
    project.chunks[1].unlink()

    with pytest.raises(RenderError, match=_UNREADABLE):
        FFmpegRenderer().render(plan)

    assert output.read_bytes() == b"previous result"
    assert list(output.parent.iterdir()) == [output]


@pytest.mark.parametrize("scenario", ["mix", "loudness", "fallback", "encode"])
def test_모든_렌더_방식이_읽지_못한_녹음을_오류로_남긴다(
    clip: Path,
    wav_recording: tuple[Path, Path],
    tmp_path: Path,
    scenario: str,
) -> None:
    project = _project(clip, wav_recording, tmp_path)
    output = tmp_path / "out" / "clip.mp4"
    mode = VideoMode.ENCODE if scenario == "encode" else VideoMode.AUTO
    plan = _plan(project, output, _ACROSS_BOUNDARY, mode)
    if scenario == "mix":
        plan = replace(plan, mode=RenderMode.MIX)
    elif scenario == "loudness":
        plan = replace(plan, audio_level_policy=_LOUDNESS_POLICY)
    elif scenario == "fallback":
        segments = (
            RenderSegment(plan.session, 0.0, 1.0, 1.0, 1.0),
            RenderSegment(plan.session, 1.5, _CHUNK_SECONDS - 1.0, 2.0, 1.0),
        )
        plan = replace(plan, mode=RenderMode.FALLBACK, segments=segments)

    if scenario == "loudness":
        renderer = FFmpegRenderer(audio_analyzer=_DetachAfterAnalysis(project.chunks[1].unlink))
    else:
        renderer = FFmpegRenderer()
        project.chunks[1].unlink()

    with pytest.raises(RenderError, match=_UNREADABLE):
        renderer.render(plan)

    assert list(output.parent.iterdir()) == []


def test_음량_분석과_자동_믹스_분석에서_읽지_못한_녹음도_렌더하지_않는다(
    clip: Path,
    recording: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    project = _project(clip, recording, tmp_path)
    output = tmp_path / "out" / "clip.mp4"
    plan = _plan(project, output, _ACROSS_BOUNDARY)
    project.chunks[1].unlink()

    with pytest.raises(AudioLevelRenderError, match="Input audio analysis failed"):
        FFmpegRenderer().render(replace(plan, audio_level_policy=_LOUDNESS_POLICY))
    recommendation = FFmpegMixAnalyzer().recommend(replace(plan, mode=RenderMode.MIX))

    assert not recommendation.passed
    assert list(output.parent.iterdir()) == []


def test_렌더가_끝나기_전에_다시_연결된_녹음도_오류로_남긴다(
    clip: Path,
    wav_recording: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(clip, wav_recording, tmp_path)
    plan = _plan(project, tmp_path / "out" / "clip.mp4", _ACROSS_BOUNDARY)
    _reattach_after_first_command(monkeypatch, project.chunks[1])

    with pytest.raises(RenderError, match=_UNREADABLE):
        FFmpegRenderer().render(plan)


def test_fallback에서_다른_녹음의_구간_뒤_오류가_있어도_다시_연결된_녹음을_오류로_남긴다(
    clip: Path,
    wav_recording: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(clip, wav_recording, tmp_path)
    plan = _plan(project, tmp_path / "out" / "clip.mp4", 0.0)
    # 두 번째 녹음은 필요한 구간 0.1초 뒤에서 항상 읽기에 실패한다. 이 오류만으로는 소리를 잃지 않는다.
    (tmp_path / "other").mkdir()
    other = [
        _record(tmp_path / "other" / f"{part}.wav", _ENCODINGS["wav"][1], seed=part, duration=8.0) for part in (3, 4)
    ]
    other_session = RecordingSession("session-002", tuple(FFmpegTools().probe_audio(chunk) for chunk in other))
    other[1].unlink()
    segments = (
        RenderSegment(plan.session, 0.0, _CHUNK_SECONDS - 1.0, 2.0, 1.0),
        RenderSegment(other_session, 2.5, 8.0 - 1.1, 1.0, 1.0),
    )
    _reattach_after_first_command(monkeypatch, project.chunks[1])

    with pytest.raises(RenderError, match=_UNREADABLE):
        FFmpegRenderer().render(replace(plan, mode=RenderMode.FALLBACK, segments=segments))


def _render_together(monkeypatch: pytest.MonkeyPatch, plans: list[RenderPlan]) -> dict[Path, str | None]:
    """plans를 동시에 렌더하고 출력 경로별 오류를 반환한다. 성공이면 None이다."""

    monkeypatch.setattr("recordersync.render_batch.concurrent_workers", lambda paths: len(plans))
    errors: dict[Path, str | None] = {}

    def render(plan: RenderPlan) -> str | None:
        try:
            FFmpegRenderer().render(plan)
        except RenderError as exc:
            return str(exc)
        return None

    run_render_tasks(
        [RenderTask(partial(render, plan), concurrent_bytes=0) for plan in plans],
        source_paths=[],
        output_dir=plans[0].output_path.parent,
        on_result=lambda index, error: errors.update({plans[index].output_path: error}),
    )
    return errors


@pytest.mark.parametrize("reattached", [False, True])
def test_동시에_렌더하다_녹음이_사라지면_소리가_빠진_영상만_오류로_남긴다(
    clip: Path,
    wav_recording: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reattached: bool,
) -> None:
    project = _project(clip, wav_recording, tmp_path)
    _record(project.chunks[0], _ENCODINGS["wav"][1], seed=1, duration=8.0)
    # 첫 영상은 첫 조각 끝 0.1초 전에 끝나고, 나머지는 사라지는 둘째 조각까지 쓴다.
    starts = (8.0 - _CLIP_SECONDS - 0.1, 8.0 - 2.0, 8.0 - 1.0)
    plans = [_plan(project, tmp_path / "out" / f"{index}.mp4", start) for index, start in enumerate(starts)]
    if reattached:
        _reattach_after_first_command(monkeypatch, project.chunks[1])
    else:
        project.chunks[1].unlink()

    errors = _render_together(monkeypatch, plans)

    assert errors[plans[0].output_path] is None
    for plan in plans[1:]:
        error = errors[plan.output_path]
        assert error is None if reattached else error is not None and _UNREADABLE in error
    rendered = sorted((tmp_path / "out").iterdir())
    assert rendered == [plan.output_path for plan in plans if errors[plan.output_path] is None]
    assert [_heard_seconds(path) for path in rendered] == pytest.approx([_CLIP_SECONDS] * len(rendered), abs=0.1)


def test_영상이_끝난_뒤의_녹음을_읽지_못해도_성공한다(
    clip: Path,
    recording: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    project = _project(clip, recording, tmp_path)
    # FFmpeg는 입력을 열 때 5초까지 미리 확인하므로 첫 조각을 그보다 길게 만든다. 영상은 조각 끝 0.1초 전에 끝난다.
    _record(project.chunks[0], _ENCODINGS[project.chunks[0].suffix.removeprefix(".")][1], seed=1, duration=8.0)
    plan = _plan(project, tmp_path / "out" / "clip.mp4", 8.0 - _CLIP_SECONDS - 0.1)
    project.chunks[1].unlink()

    rendered = FFmpegRenderer().render(plan)

    assert _heard_seconds(rendered) == pytest.approx(_CLIP_SECONDS, abs=0.1)


def test_필요한_구간의_앞과_뒤_조각을_읽지_못해도_성공한다(clip: Path, tmp_path: Path) -> None:
    chunks = [
        _record(tmp_path / f"REC_{part}.wav", _ENCODINGS["wav"][1], seed=part, duration=duration)
        for part, duration in enumerate((6.0, 6.0, 12.0, 6.0), start=1)
    ]
    tools = FFmpegTools()
    video = tools.probe_video(clip)
    session = RecordingSession("session-001", tuple(tools.probe_audio(chunk) for chunk in chunks))
    # 셋째 조각 끝 약 0.1초 전에 끝난다. FFmpeg 9.0 이하는 샘플과 맞지 않는 소수 위치로 탐색하지 못하고 처음부터 읽는다.
    external_start = 24.0 - _CLIP_SECONDS - 0.087655
    plan = RenderPlan(video, session, tmp_path / "out" / "clip.mp4", external_start, 1.0)
    plan = replace(plan, video_processing=decide_video_processing(video, VideoMode.AUTO))
    chunks[1].unlink()
    chunks[3].unlink()

    rendered = FFmpegRenderer().render(plan)

    assert _heard_seconds(rendered) == pytest.approx(_CLIP_SECONDS, abs=0.1)


@pytest.mark.parametrize("damage", ["unfinished-wav", "cut-wav", "partial-adts-header", "broken-camera", "quiet"])
def test_정상으로_읽은_녹음은_손상과_무음이_있어도_성공한다(clip: Path, tmp_path: Path, damage: str) -> None:
    suffix = "aac" if damage == "partial-adts-header" else "wav"
    recording = _record(tmp_path / f"REC_1.{suffix}", _ENCODINGS[suffix][1], seed=1)
    content = recording.read_bytes()
    video = clip
    if damage == "unfinished-wav":
        # 녹음기가 헤더를 마무리하지 못하면 크기 자리에 0xFFFFFFFF가 남는다.
        size_at = content.index(b"data") + 4
        recording.write_bytes(content[:4] + b"\xff" * 4 + content[8:size_at] + b"\xff" * 4 + content[size_at + 4 :])
    elif damage == "cut-wav":
        recording.write_bytes(content[:-1])
    elif damage == "partial-adts-header":
        recording.write_bytes(content + b"\xff\xf1\x4c")
    elif damage == "broken-camera":
        # 카메라 소리와 화면 데이터 일부가 깨져도 렌더한다.
        video = tmp_path / "broken.mov"
        broken = bytearray(clip.read_bytes())
        middle = len(broken) // 2
        broken[middle : middle + 2_000] = bytes(2_000)
        video.write_bytes(broken)
    else:
        silence = ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={_CHUNK_SECONDS}"]
        run_command(["ffmpeg", "-v", "error", "-y", *silence, "-c:a", "pcm_s24le", str(recording)])
    tools = FFmpegTools()
    chunk = tools.probe_audio(recording)
    info = tools.probe_video(video)
    processing = decide_video_processing(info, VideoMode.ENCODE if damage == "broken-camera" else VideoMode.AUTO)
    plan = RenderPlan(
        info,
        RecordingSession("session-001", (chunk,)),
        tmp_path / "out" / "clip.mp4",
        chunk.duration_seconds - info.duration_seconds,
        1.0,
        video_processing=processing,
    )

    assert FFmpegRenderer().render(plan) == plan.output_path
