"""여러 영상의 동시 렌더: 저장 장치와 처리 방식별 동시 수, 결과 순서, 실패 격리, 공간 부족과 중단."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from recordersync import decoding
from recordersync.media import VideoInfo
from recordersync.mix_analysis import FFmpegMixAnalyzer, MixProfile, MixRecommendation
from recordersync.models import AudioChunk, AudioMatch, MatchStatus, RecordingSession
from recordersync.pipeline import AnalysisBundle, RecorderSyncPipeline
from recordersync.process_activity import StallPolicy
from recordersync.render import (
    FFmpegCommandBuilder,
    FFmpegRenderer,
    RenderedOutput,
    RenderError,
    RenderMode,
    RenderPlan,
)

MEGABYTE = 1_000_000


class _FakeRenderer(FFmpegRenderer):
    """FFmpeg 대신 출력 파일을 만들고, 시작한 순서와 함께 실행된 영상을 기록한다."""

    def __init__(self) -> None:
        super().__init__()
        self.started: list[str] = []
        self.during: Callable[[str], None] = lambda name: None
        self.together: dict[str, set[str]] = {}
        self.most_active = 0
        self.threads: set[int] = set()
        self._active: set[str] = set()
        self._lock = threading.Lock()

    def render_with_report(self, plan: RenderPlan) -> RenderedOutput:
        name = plan.video.path.stem
        with self._lock:
            self.started.append(name)
            self.threads.add(threading.get_ident())
            self._active.add(name)
            self.most_active = max(self.most_active, len(self._active))
            self.together[name] = set()
            for active in self._active:
                self.together[active] |= self._active
        try:
            self.during(name)
            if name.startswith("broken"):
                raise RenderError(f"FFmpeg video stream copy failed: {name}")
            if name.startswith("denied"):
                raise PermissionError(f"denied: {name}")
            plan.output_path.parent.mkdir(parents=True, exist_ok=True)
            plan.output_path.write_text(name)
            return RenderedOutput(plan.output_path)
        finally:
            with self._lock:
                self._active.remove(name)


def _bundle(folder: Path, *names: str, sizes: tuple[int, ...] = ()) -> AnalysisBundle:
    """이름이 `encode`로 시작하면 복사할 수 없는 영상, `unmatched`로 시작하면 렌더하지 않는 영상이다."""
    folder.mkdir(exist_ok=True)
    recording = folder / "REC.wav"
    recording.write_bytes(b"recording")
    session = RecordingSession("session-001", (AudioChunk(recording, 30, 48_000, 2, "pcm_s24le", None),))
    videos = []
    for index, name in enumerate(names):
        path = folder / f"{name}.mov"
        with path.open("wb") as file:
            file.truncate(sizes[index] if sizes else 1)
        copyable = not name.startswith("encode")
        videos.append(
            VideoInfo(
                path,
                5,
                3840,
                2160,
                True,
                audio_channels=2,
                container_format="mov,mp4,m4a,3gp,3g2,mj2",
                video_codec="hevc" if copyable else "prores",
                video_codec_tag="hvc1" if copyable else "apch",
            )
        )
    matches = tuple(
        AudioMatch(video.path, 5, MatchStatus.UNMATCHED)
        if video.path.stem.startswith("unmatched")
        else AudioMatch(video.path, 5, MatchStatus.MATCHED, session_id=session.id, external_start_seconds=3)
        for video in videos
    )
    return AnalysisBundle(sessions=(session,), videos=tuple(videos), matches=matches)


@pytest.fixture
def solid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decoding, "_is_solid_state", lambda device: True)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)


def _together(*names: str) -> Callable[[str], None]:
    """names의 렌더가 모두 동시에 실행되기를 기다린다. 차례로 실행하면 실패한다."""
    barrier = threading.Barrier(len(names))

    def wait(name: str) -> None:
        if name in names:
            barrier.wait(timeout=5)

    return wait


def _finish_in_reverse(*names: str) -> Callable[[str], None]:
    """names의 렌더를 동시에 실행하고 이름의 역순으로 끝나게 한다."""
    finished = {name: threading.Event() for name in names}
    later = dict(pairwise(names))

    def wait(name: str) -> None:
        if name in later:
            assert finished[later[name]].wait(timeout=5)
        if name in finished:
            finished[name].set()

    return wait


@pytest.mark.usefixtures("solid_state")
def test_SSD에서는_영상을_복사하는_렌더를_동시에_실행한다(tmp_path: Path) -> None:
    renderer = _FakeRenderer()
    renderer.during = _together("clip-1", "clip-2", "clip-3")

    RecorderSyncPipeline(renderer=renderer).process(
        _bundle(tmp_path / "video", "clip-1", "clip-2", "clip-3"), tmp_path / "output"
    )

    assert renderer.most_active == 3


@pytest.mark.usefixtures("solid_state")
def test_SSD에서는_자동_mix의_원본_분석도_영상끼리_동시에_실행한다(tmp_path: Path) -> None:
    analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    wait = _together("clip-1", "clip-2")
    analyzed_together: list[str] = []

    def recommend(plan: RenderPlan) -> MixRecommendation:
        wait(plan.video.path.stem)
        analyzed_together.append(plan.video.path.stem)
        return MixRecommendation.failed("analysis setup error")

    analyzer.recommend.side_effect = recommend

    RecorderSyncPipeline(renderer=_FakeRenderer(), mix_analyzer=analyzer).process(
        _bundle(tmp_path / "video", "clip-1", "clip-2"),
        tmp_path / "output",
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
    )

    assert sorted(analyzed_together) == ["clip-1", "clip-2"]


@pytest.mark.usefixtures("solid_state")
def test_출력을_쓰지_않는_자동_mix_분석은_다시_인코딩할_영상과_남은_공간을_가리지_않고_동시에_실행한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    wait = _together("clip-1", "encode-1", "clip-2")
    analyzed_together: list[str] = []

    def recommend(plan: RenderPlan) -> MixRecommendation:
        wait(plan.video.path.stem)
        analyzed_together.append(plan.video.path.stem)
        return MixRecommendation.failed("analysis setup error")

    analyzer.recommend.side_effect = recommend

    RecorderSyncPipeline(renderer=_FakeRenderer(), mix_analyzer=analyzer).process(
        _bundle(tmp_path / "video", "clip-1", "encode-1", "clip-2"),
        tmp_path / "output",
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
        recommend_mix_only=True,
    )

    assert sorted(analyzed_together) == ["clip-1", "clip-2", "encode-1"]


@pytest.mark.usefixtures("solid_state")
def test_렌더가_끝나는_순서와_무관하게_리포트와_진행_표시가_하나씩_렌더할_때와_같다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("clip-1", "broken-1", "unmatched-1", "clip-2", "Clip-2", "existing-1", "clip-3")
    video_dir, output_dir = tmp_path / "video", tmp_path / "output"
    bundle = _bundle(video_dir, "clip-1", "broken-1", "unmatched-1", "clip-2", "existing-1", "clip-3")
    # 출력 이름이 clip-2와 겹치는 영상. 대소문자를 구분하지 않는 디스크에서도 만들 수 있게 다른 폴더에 둔다.
    other = replace(bundle.videos[3], path=tmp_path / "Clip-2.mov")
    other.path.write_bytes(b"other")
    bundle = replace(
        bundle,
        videos=(*bundle.videos, other),
        matches=(
            *bundle.matches[:4],
            AudioMatch(other.path, 5, MatchStatus.MATCHED, session_id="session-001", external_start_seconds=3),
            *bundle.matches[4:],
        ),
    )

    def run(*, solid_state: bool) -> tuple[object, ...]:
        monkeypatch.setattr(decoding, "_is_solid_state", lambda device: solid_state)
        shutil.rmtree(output_dir, ignore_errors=True)
        output_dir.mkdir()
        (output_dir / "existing-1.mp4").mkdir()
        renderer = _FakeRenderer()
        if solid_state:
            renderer.during = _finish_in_reverse("clip-1", "broken-1", "clip-3")
        progress: list[tuple[object, ...]] = []
        report = RecorderSyncPipeline(renderer=renderer).process(
            bundle, output_dir, progress_callback=lambda *event: progress.append(event)
        )
        return report.matches, report.video_processing, progress, sorted(path.name for path in output_dir.iterdir())

    one_by_one = run(solid_state=False)
    matches, _, progress, outputs = together = run(solid_state=True)

    assert together == one_by_one
    assert [(match.video_path.stem, match.status, match.reason) for match in matches] == [  # type: ignore[attr-defined]
        ("clip-1", MatchStatus.MATCHED, None),
        ("broken-1", MatchStatus.ERROR, "FFmpeg video stream copy failed: broken-1"),
        ("unmatched-1", MatchStatus.UNMATCHED, None),
        ("clip-2", MatchStatus.ERROR, "Output path is shared with another video in this batch"),
        ("Clip-2", MatchStatus.ERROR, "Output path is shared with another video in this batch"),
        ("existing-1", MatchStatus.ERROR, "Output path is an existing directory"),
        ("clip-3", MatchStatus.MATCHED, None),
    ]
    rendered = [name for name in names if name != "unmatched-1"]
    assert progress == [
        ("render", 0, 6, ""),
        *(("render", index, 6, f"{name}.mov") for index, name in enumerate(rendered, start=1)),
    ]
    assert outputs == ["clip-1.mp4", "clip-3.mp4", "existing-1.mp4"]


@pytest.mark.usefixtures("solid_state")
def test_다시_인코딩하는_영상은_혼자_원래_순서에_렌더한다(tmp_path: Path) -> None:
    names = ("clip-1", "clip-2", "encode-1", "encode-2", "clip-3", "clip-4")
    renderer = _FakeRenderer()
    # 다른 영상과 겹쳐 시작하면 드러나도록 잠시 머문다.
    renderer.during = lambda name: time.sleep(0.02)

    RecorderSyncPipeline(renderer=renderer).process(_bundle(tmp_path / "video", *names), tmp_path / "output")

    assert renderer.together["encode-1"] == {"encode-1"}
    assert renderer.together["encode-2"] == {"encode-2"}
    assert renderer.started.index("encode-1") == 2
    assert renderer.started.index("encode-2") == 3


@pytest.mark.parametrize("slow", ["video", "output", "recording"])
def test_입력이나_출력이_SSD가_아니면_원래_순서대로_하나씩_렌더한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    names = ("clip-1", "clip-2", "clip-3")
    bundle = _bundle(tmp_path / "video", *names)
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    slow_path = {
        "video": bundle.videos[1].path,
        "output": output_dir,
        "recording": bundle.sessions[0].chunks[0].path,
    }[slow]
    real_stat = Path.stat

    def stat(path: Path, **options: bool) -> object:
        result = real_stat(path, **options)  # type: ignore[arg-type]
        if path != slow_path:
            return result
        return SimpleNamespace(st_dev=-1, st_ino=result.st_ino, st_size=result.st_size, st_mode=result.st_mode)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(decoding, "_is_solid_state", lambda device: device != -1)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    renderer = _FakeRenderer()
    renderer.during = lambda name: time.sleep(0.01)

    RecorderSyncPipeline(renderer=renderer).process(bundle, output_dir)

    assert renderer.most_active == 1
    assert renderer.started == list(names)
    assert renderer.threads == {threading.get_ident()}


@pytest.mark.usefixtures("solid_state")
def test_앞선_영상에서_배치를_멈추는_오류가_나면_그_앞까지만_알리고_뒤의_영상을_시작하지_않는다(
    tmp_path: Path,
) -> None:
    names = ("clip-1", "denied-1", "denied-2", *(f"clip-{index}" for index in range(2, 9)))
    renderer = _FakeRenderer()
    renderer.during = lambda name: time.sleep(0.05 if name == "clip-1" else 0.01)
    progress: list[str] = []

    with pytest.raises(PermissionError, match="denied-1"):
        RecorderSyncPipeline(renderer=renderer).process(
            _bundle(tmp_path / "video", *names),
            tmp_path / "output",
            progress_callback=lambda stage, current, total, name: progress.append(name),
        )

    assert progress == ["", "clip-1.mov"]
    assert "clip-8" not in renderer.started
    assert (tmp_path / "output/clip-1.mp4").read_text() == "clip-1"


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("free_megabytes", [5, 45, 60, 75, 100, 130, 1000])
def test_디스크_공간이_모자라도_하나씩_렌더할_때와_같은_영상이_성공한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_megabytes: int, overwrite: bool
) -> None:
    sizes = tuple(size * MEGABYTE for size in (40, 30, 50, 10, 20, 40))
    names = tuple(f"clip-{index}" for index in range(len(sizes)))
    bundle = _bundle(tmp_path / "video", *names, sizes=sizes)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    disk = {"free": 0}
    lock = threading.Lock()
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=disk["free"]))

    def write(name: str) -> None:
        """임시 출력을 절반씩 나눠 쓴다. 기존 출력을 교체하면 끝난 뒤 그 크기만큼 돌려받는다."""
        size = sizes[names.index(name)]
        written = 0
        for _ in range(2):
            with lock:
                fits = disk["free"] >= size // 2
                if fits:
                    disk["free"] -= size // 2
                    written += size // 2
                else:
                    disk["free"] += written
            if not fits:
                raise RenderError("No space left on device")
            time.sleep(0.005)
        if overwrite:
            with lock:
                disk["free"] += size

    def run(*, solid_state: bool) -> list[MatchStatus]:
        monkeypatch.setattr(decoding, "_is_solid_state", lambda device: solid_state)
        disk["free"] = free_megabytes * MEGABYTE
        renderer = _FakeRenderer()
        renderer.during = write
        report = RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path / "output", overwrite=overwrite)
        return [match.status for match in report.matches]

    assert run(solid_state=True) == run(solid_state=False)


@pytest.fixture
def fake_ffmpeg(tmp_path: Path) -> Callable[[str], str]:
    """본문이 Python 코드인 실행 파일을 만들어 FFmpeg 대신 쓴다. 마지막 인자가 출력 경로다."""

    def create(body: str) -> str:
        script = tmp_path / "ffmpeg"
        script.write_text(f"#!{sys.executable}\nimport os, sys, time\noutput = sys.argv[-1]\n{body}\n")
        script.chmod(0o755)
        return str(script)

    return create


def _is_running(process_id: int) -> bool:
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.usefixtures("solid_state")
def test_중단하면_실행_중인_FFmpeg와_임시_출력을_정리하고_끝난_결과만_남긴다(
    tmp_path: Path, fake_ffmpeg: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp_dir))
    started = tmp_path / "started"
    ffmpeg = fake_ffmpeg(
        "open(output, 'w').write('partial')\n"
        "if 'clip-0' not in output:\n"
        f"    print(os.getpid(), file=open({str(started)!r}, 'a'))\n"
        "    time.sleep(60)"
    )
    output_dir = tmp_path / "output"

    def interrupt(stage: str, current: int, total: int, name: str) -> None:
        if not name:
            return
        deadline = time.monotonic() + 5
        while not started.exists() or len(started.read_text().split()) < 1:
            assert time.monotonic() < deadline, "앞선 렌더의 결과를 알릴 때까지 다음 영상을 시작하지 않았다"
            time.sleep(0.01)
        raise KeyboardInterrupt

    started_at = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        RecorderSyncPipeline(renderer=FFmpegRenderer(FFmpegCommandBuilder(ffmpeg))).process(
            _bundle(tmp_path / "video", *(f"clip-{index}" for index in range(6))),
            output_dir,
            progress_callback=interrupt,
        )

    assert time.monotonic() - started_at < 30
    process_ids = [int(line) for line in started.read_text().split()]
    assert len(process_ids) <= 2
    assert not any(_is_running(process_id) for process_id in process_ids)
    assert [path.name for path in output_dir.iterdir()] == ["clip-0.mp4"]
    assert list(temp_dir.iterdir()) == []


@pytest.mark.usefixtures("solid_state")
@pytest.mark.parametrize("recovers", [True, False], ids=["볼륨이_다시_연결됨", "원래_손상된_파일"])
def test_동시에_렌더하다_입력을_끝까지_읽지_못한_영상은_다른_렌더가_끝난_뒤_혼자_다시_렌더한다(
    tmp_path: Path, fake_ffmpeg: Callable[[str], str], recovers: bool
) -> None:
    log = tmp_path / "log"
    ffmpeg = fake_ffmpeg(
        "name = os.path.basename(output).split('.')[1]\n"
        "def record(event):\n"
        f"    with open({str(log)!r}, 'a') as file: file.write(f'{{event}} {{name}}\\n')\n"
        f"again = os.path.exists({str(log)!r}) and f'start {{name}}\\n' in open({str(log)!r}).read()\n"
        "record('start')\n"
        "time.sleep(0.05)\n"
        f"lost = name in ('clip-1', 'clip-2') and not (again and {recovers})\n"
        "open(output, 'w').write('cut' if lost else 'full')\n"
        "if lost: print('[in#0/mov @ 0x1] Error during demuxing: Input/output error', file=sys.stderr)\n"
        "record('end')"
    )
    names = [f"clip-{index}" for index in range(5)]
    progress: list[str] = []

    report = RecorderSyncPipeline(renderer=FFmpegRenderer(FFmpegCommandBuilder(ffmpeg))).process(
        _bundle(tmp_path / "video", *names),
        tmp_path / "output",
        progress_callback=lambda stage, current, total, name: progress.append(name),
    )

    # FFmpeg는 입력이 끊겨도 종료 코드 0으로 끝난다. 하나씩 렌더하면 볼륨이 분리될 때 잘리는 영상은 하나뿐이다.
    contents = {name: (tmp_path / f"output/{name}.mp4").read_text() for name in names}
    assert contents == {name: "full" if recovers or name not in {"clip-1", "clip-2"} else "cut" for name in names}
    assert [match.status for match in report.matches] == [MatchStatus.MATCHED] * 5
    assert progress == ["", *(f"{name}.mov" for name in names)]
    events = log.read_text().splitlines()
    for name in names:
        starts = [index for index, event in enumerate(events) if event == f"start {name}"]
        assert len(starts) == (2 if name in {"clip-1", "clip-2"} else 1)
        assert all(events[index + 1] == f"end {name}" for index in starts[1:])
    assert list((tmp_path / "output").glob(".*")) == []


@pytest.fixture
def short_stall_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        decoding, "_STALL_POLICY", StallPolicy(limit_seconds=1.0, min_cpu_seconds=0.05, check_seconds=0.05)
    )


@pytest.mark.usefixtures("short_stall_limit")
@pytest.mark.parametrize(("storage", "stalled"), [("ssd", "clip-1"), ("hdd", "clip-1"), ("hdd", "encode-1")])
def test_멈춘_렌더만_오류로_남기고_나머지_영상은_계속_렌더한다(
    tmp_path: Path, fake_ffmpeg: Callable[[str], str], monkeypatch: pytest.MonkeyPatch, storage: str, stalled: str
) -> None:
    monkeypatch.setattr(decoding, "_is_solid_state", lambda device: storage == "ssd")
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    log = tmp_path / "log"
    ffmpeg = fake_ffmpeg(
        "name = os.path.basename(output).split('.')[1]\n"
        f"open({str(log)!r}, 'a').write(name + '\\n')\n"
        "open(output, 'w').write('new')\n"
        f"if name == {stalled!r}: time.sleep(60)"
    )
    names = ["clip-0", stalled, "clip-2", "encode-3", "clip-4"]
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    for name in names:
        (output_dir / f"{name}.mp4").write_text("old")

    report = RecorderSyncPipeline(renderer=FFmpegRenderer(FFmpegCommandBuilder(ffmpeg))).process(
        _bundle(tmp_path / "video", *names), output_dir, overwrite=True
    )

    assert [(match.status, match.reason) for match in report.matches] == [
        (MatchStatus.ERROR, decoding.STALLED_REASON) if name == stalled else (MatchStatus.MATCHED, None)
        for name in names
    ]
    assert {path.name: path.read_text() for path in output_dir.iterdir()} == {
        f"{name}.mp4": "old" if name == stalled else "new" for name in names
    }
    # 다시 시도하거나 libx265로 바꿔 실행하지 않는다.
    assert sorted(log.read_text().split()) == sorted(names)


@pytest.mark.usefixtures("solid_state", "short_stall_limit")
def test_입력이_끊긴_영상을_다시_렌더하는_흐름에서도_멈춘_렌더만_오류로_남긴다(
    tmp_path: Path, fake_ffmpeg: Callable[[str], str]
) -> None:
    # clip-0의 입력이 끊기면 실행 중인 렌더를 모두 기다린 뒤 혼자 다시 만든다.
    # 함께 실행한 clip-1과 그 뒤에 실행한 clip-5가 멈춘다.
    log = tmp_path / "log"
    ffmpeg = fake_ffmpeg(
        "name = os.path.basename(output).split('.')[1]\n"
        f"with open({str(log)!r}, 'a') as file: file.write(name + '\\n')\n"
        f"again = open({str(log)!r}).read().split().count(name) > 1\n"
        "open(output, 'w').write('full')\n"
        "if name in ('clip-1', 'clip-5'): time.sleep(60)\n"
        "if name == 'clip-0' and not again: print('[in#0/mov @ 0x1] Error during demuxing: gone', file=sys.stderr)"
    )
    names = [f"clip-{index}" for index in range(7)]

    report = RecorderSyncPipeline(renderer=FFmpegRenderer(FFmpegCommandBuilder(ffmpeg))).process(
        _bundle(tmp_path / "video", *names), tmp_path / "output"
    )

    finished = [name for name in names if name not in {"clip-1", "clip-5"}]
    assert [match.video_path.stem for match in report.matches if match.status is MatchStatus.MATCHED] == finished
    assert [match.reason for match in report.matches if match.status is MatchStatus.ERROR] == [
        decoding.STALLED_REASON
    ] * 2
    assert sorted(path.name for path in (tmp_path / "output").iterdir()) == [f"{name}.mp4" for name in finished]
    assert log.read_text().split().count("clip-0") == 2


@pytest.mark.usefixtures("solid_state")
def test_모든_영상이_손상돼_있어도_두_번_렌더하는_영상은_처음_함께_실행한_영상뿐이다(
    tmp_path: Path, fake_ffmpeg: Callable[[str], str]
) -> None:
    log = tmp_path / "log"
    ffmpeg = fake_ffmpeg(
        f"open({str(log)!r}, 'a').write(os.path.basename(output).split('.')[1] + '\\n')\n"
        "open(output, 'w').write('damaged')\n"
        "print('[in#0/mov @ 0x1] Error during demuxing: Invalid data found', file=sys.stderr)"
    )
    names = [f"clip-{index}" for index in range(12)]

    report = RecorderSyncPipeline(renderer=FFmpegRenderer(FFmpegCommandBuilder(ffmpeg))).process(
        _bundle(tmp_path / "video", *names), tmp_path / "output"
    )

    assert [match.status for match in report.matches] == [MatchStatus.MATCHED] * 12
    rendered = log.read_text().split()
    assert set(rendered) == set(names)
    assert len(rendered) <= 12 + 4


@pytest.mark.usefixtures("solid_state")
@pytest.mark.parametrize(("cores", "expected"), [(1, 1), (4, 2), (64, 6), (None, 1)])
def test_동시_렌더는_코어의_절반까지만_쓰고_여섯_개를_넘지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cores: int | None, expected: int
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: cores)
    names = tuple(f"clip-{index}" for index in range(8))
    renderer = _FakeRenderer()
    wait = _together(*names[:expected])

    def during(name: str) -> None:
        wait(name)
        time.sleep(0.02)

    renderer.during = during

    RecorderSyncPipeline(renderer=renderer).process(_bundle(tmp_path / "video", *names), tmp_path / "output")

    assert renderer.most_active == expected
