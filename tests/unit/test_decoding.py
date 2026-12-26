"""여러 파일의 동시 디코딩: 저장 장치별 동시 수, 결과 순서, 실패 격리와 중단."""

from __future__ import annotations

import os
import plistlib
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from recordersync import decoding
from recordersync.api import match_videos
from recordersync.decoding import _is_solid_state, decode_executor, run_streaming
from recordersync.matching import FloatArray, MatchOptions, SessionMatcher
from recordersync.media import FFmpegTools, MediaError, VideoInfo
from recordersync.models import AudioChunk, AudioMatch, MatchStatus
from recordersync.pipeline import AnalysisBundle, RecorderSyncPipeline
from recordersync.process_activity import StallPolicy
from recordersync.sessions import group_recording_sessions

CHUNK_FRAMES = 400
CLIP_FRAMES = 100
OPTIONS = MatchOptions(min_confidence=0.7)


def _chunk_features(name: str) -> FloatArray:
    return np.random.default_rng([ord(letter) for letter in name]).normal(size=(6, CHUNK_FRAMES)).astype(np.float32)


class _FakeTools(FFmpegTools):
    """파일 이름으로 정해진 정보와 특징을 돌려주고, 호출 순서와 동시에 실행된 디코딩 수를 기록한다.

    영상 `clip-N.mov`의 카메라 오디오는 녹음 `REC_N.wav`의 100프레임째부터와 같다.
    """

    def __init__(self, *, one_session: bool = True) -> None:
        super().__init__()
        self.one_session = one_session
        self.calls: list[tuple[str, str]] = []
        self.before_decode: Callable[[str], None] = lambda name: None
        self.most_active = 0
        self._active = 0
        self._lock = threading.Lock()

    def probe_audio(self, path: Path) -> AudioChunk:
        self.calls.append(("probe", path.name))
        # 스트림 형식이 다르면 세션이 나뉜다.
        channels = 2 if self.one_session else int(path.stem.rsplit("_", 1)[1])
        return AudioChunk(path, CHUNK_FRAMES * 0.05, 48_000, channels, "pcm_f32le", None)

    def probe_video(self, path: Path) -> VideoInfo:
        self.calls.append(("probe", path.name))
        if path.stem.startswith("unreadable"):
            raise MediaError(f"Failed to probe {path.name}")
        return VideoInfo(path, CLIP_FRAMES * 0.05, 1920, 1080, has_audio=not path.stem.startswith("silent"))

    def extract_features(self, path: Path, *, first_audio: bool = False) -> FloatArray:
        with self._lock:
            self.calls.append(("decode", path.name))
            self._active += 1
            self.most_active = max(self.most_active, self._active)
        try:
            self.before_decode(path.name)
            if path.stem.startswith("broken"):
                raise MediaError(f"Failed to decode {path.name}")
            if path.suffix == ".wav":
                return _chunk_features(path.stem)
            return _chunk_features(f"REC_{path.stem.rsplit('-', 1)[1]}")[:, 100 : 100 + CLIP_FRAMES]
        finally:
            with self._lock:
                self._active -= 1


def _decode_together(prefix: str, count: int) -> Callable[[str], None]:
    """이름이 prefix로 시작하는 디코딩 count개가 동시에 실행되기를 기다린다. 차례로 실행하면 실패한다."""
    barrier = threading.Barrier(count)

    def wait(name: str) -> None:
        if name.startswith(prefix):
            barrier.wait(timeout=5)

    return wait


@pytest.fixture
def media(tmp_path: Path) -> Callable[..., tuple[Path, Path]]:
    def create(*names: str) -> tuple[Path, Path]:
        audio_dir, video_dir = tmp_path / "audio", tmp_path / "video"
        audio_dir.mkdir()
        video_dir.mkdir()
        for name in names:
            ((audio_dir if name.endswith(".wav") else video_dir) / name).write_bytes(b"media")
        return video_dir, audio_dir

    return create


@pytest.fixture
def solid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decoding, "_is_solid_state", lambda device: True)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)


def _analyze(tools: FFmpegTools, folders: tuple[Path, Path]) -> tuple[AnalysisBundle, list[tuple[object, ...]]]:
    progress: list[tuple[object, ...]] = []
    bundle = RecorderSyncPipeline(tools=tools).analyze(
        *folders, match_options=OPTIONS, progress_callback=lambda *event: progress.append(event)
    )
    return bundle, progress


def _match_videos(tools: FFmpegTools, folders: tuple[Path, Path]) -> list[AudioMatch]:
    video_dir, audio_dir = folders
    chunks = [tools.probe_audio(path) for path in sorted(audio_dir.iterdir())]
    return match_videos(sorted(video_dir.iterdir()), group_recording_sessions(chunks), tools=tools, options=OPTIONS)


@pytest.mark.usefixtures("solid_state")
@pytest.mark.parametrize("analyze", [_analyze, _match_videos])
@pytest.mark.parametrize("one_session", [True, False])
def test_SSD에서는_녹음_조각을_세션과_무관하게_동시에_디코딩한다(
    media: Callable[..., tuple[Path, Path]], analyze: Callable[..., object], one_session: bool
) -> None:
    folders = media("REC_1.wav", "REC_2.wav", "REC_3.wav", "clip-1.mov")
    tools = _FakeTools(one_session=one_session)
    tools.before_decode = _decode_together("REC", 3)

    analyze(tools, folders)

    assert tools.most_active == 3


@pytest.mark.usefixtures("solid_state")
@pytest.mark.parametrize("analyze", [_analyze, _match_videos])
def test_SSD에서는_영상을_동시에_디코딩한다(
    media: Callable[..., tuple[Path, Path]], analyze: Callable[..., object]
) -> None:
    folders = media("REC_1.wav", "REC_2.wav", "clip-1.mov", "clip-2.mov")
    tools = _FakeTools()
    tools.before_decode = _decode_together("clip", 2)

    analyze(tools, folders)

    assert tools.most_active == 2


@pytest.mark.parametrize("analyze", [_analyze, _match_videos])
def test_탐색이_느린_장치에서도_매칭하는_동안_다음_영상을_디코딩한다(
    media: Callable[..., tuple[Path, Path]], analyze: Callable[..., object], monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = media("REC_1.wav", "clip-1.mov", "last-1.mov")
    tools = _FakeTools()
    last_decode = threading.Event()
    tools.before_decode = lambda name: last_decode.set() if name == "last-1.mov" else None
    match = SessionMatcher.match

    def match_after_next_decode(*args: object) -> AudioMatch:
        assert last_decode.wait(timeout=5), "매칭이 끝날 때까지 다음 영상을 디코딩하지 않았다"
        return match(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(SessionMatcher, "match", match_after_next_decode)

    analyze(tools, folders)


def test_탐색이_느린_장치에서는_파일을_하나씩_원래_순서로_읽는다(media: Callable[..., tuple[Path, Path]]) -> None:
    folders = media("REC_1.wav", "REC_2.wav", "REC_3.wav", "clip-1.mov", "clip-2.mov", "clip-3.mov")
    tools = _FakeTools(one_session=False)
    # 앞선 파일이 끝나기 전에 다음 파일을 시작하면 순서나 동시 수에 드러나도록 잠시 머문다.
    tools.before_decode = lambda name: time.sleep(0.01)

    _analyze(tools, folders)

    recordings = [f"REC_{index}.wav" for index in (1, 2, 3)]
    clips = [f"clip-{index}.mov" for index in (1, 2, 3)]
    assert tools.most_active == 1
    assert tools.calls == [
        *(("probe", name) for name in recordings),
        *(("decode", name) for name in recordings),
        *((step, name) for name in clips for step in ("probe", "decode")),
    ]


def _finish_in_reverse(*groups: list[str]) -> Callable[[str], None]:
    """각 묶음의 디코딩을 동시에 실행하고 이름의 역순으로 끝나게 한다."""
    finished = {name: threading.Event() for names in groups for name in names}
    later = {name: following for names in groups for name, following in pairwise(names)}

    def wait(name: str) -> None:
        if name in later:
            assert finished[later[name]].wait(timeout=5)
        finished[name].set()

    return wait


def test_디코딩이_끝나는_순서와_무관하게_결과와_진행_표시가_같다(
    media: Callable[..., tuple[Path, Path]], monkeypatch: pytest.MonkeyPatch
) -> None:
    recordings = ["REC_1.wav", "REC_2.wav", "REC_3.wav"]
    clips = ["broken-1.mov", "clip-1.mov", "clip-3.mov", "silent-1.mov", "unreadable-1.mov"]
    folders = media(*recordings, *clips)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)

    def run(*, solid_state: bool) -> tuple[object, ...]:
        monkeypatch.setattr(decoding, "_is_solid_state", lambda device: solid_state)
        results: list[object] = []
        for analyze in (_analyze, _match_videos):
            tools = _FakeTools(one_session=False)
            if solid_state:
                tools.before_decode = _finish_in_reverse(recordings, clips[:3])
            results.append(analyze(tools, folders))
        return tuple(results)

    one_by_one = run(solid_state=False)
    (bundle, progress), matches = together = run(solid_state=True)

    assert together == one_by_one
    assert [session.chunks[0].path.name for session in bundle.sessions] == recordings
    assert [(match.video_path.name, match.status, match.reason) for match in bundle.matches] == [
        ("broken-1.mov", MatchStatus.ERROR, "Failed to decode broken-1.mov"),
        ("clip-1.mov", MatchStatus.MATCHED, None),
        ("clip-3.mov", MatchStatus.MATCHED, None),
        ("silent-1.mov", MatchStatus.ERROR, "Camera audio is required for automatic matching"),
        ("unreadable-1.mov", MatchStatus.ERROR, "Failed to probe unreadable-1.mov"),
    ]
    assert [match.session_id for match in bundle.matches[1:3]] == ["session-001", "session-003"]
    # 디코딩에 실패한 영상의 정보는 남기고 길이는 0으로 보고한다. 공개 API는 확인한 길이를 함께 남긴다.
    assert [video.path.name for video in bundle.videos] == clips[:4]
    assert bundle.matches[0].duration_seconds == 0
    assert matches[0].duration_seconds == CLIP_FRAMES * 0.05
    assert progress == [
        ("audio", 0, 3, ""),
        *(("audio", index, 3, f"session-00{index}") for index in (1, 2, 3)),
        ("match", 0, 5, ""),
        *(("match", index, 5, name) for index, name in enumerate(clips, start=1)),
    ]


@pytest.mark.usefixtures("solid_state")
def test_녹음_조각을_디코딩하지_못하면_먼저_실패한_조각이_아니라_앞선_조각의_오류로_끝난다(
    media: Callable[..., tuple[Path, Path]],
) -> None:
    folders = media("REC_1.wav", "broken_2.wav", "broken_3.wav", "clip-1.mov")
    # 폴더 순서는 broken_2, broken_3, REC_1이다.
    tools = _FakeTools()
    tools.before_decode = _finish_in_reverse(["broken_2.wav", "broken_3.wav"])

    with pytest.raises(MediaError, match=r"Failed to decode broken_2\.wav"):
        _analyze(tools, folders)

    assert ("probe", "clip-1.mov") not in tools.calls


@pytest.fixture
def fake_ffmpeg(tmp_path: Path) -> Callable[[str], str]:
    """본문이 Python 코드인 실행 파일을 만들어 FFmpeg 대신 쓴다. 인자는 `sys.argv`로 받는다."""

    def create(body: str) -> str:
        script = tmp_path / "ffmpeg"
        script.write_text(f"#!{sys.executable}\nimport os, sys, time\n{body}\n")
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
@pytest.mark.parametrize("error", [KeyboardInterrupt, MediaError])
def test_중단하면_실행_중인_FFmpeg를_끝내고_대기_중인_파일은_시작하지_않는다(
    media: Callable[..., tuple[Path, Path]],
    fake_ffmpeg: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    error: type[BaseException],
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    _, audio_dir = media(*(f"REC_{index}.wav" for index in range(5)))
    paths = sorted(audio_dir.iterdir())
    started = audio_dir / "started"
    ffmpeg = fake_ffmpeg(f"print(os.getpid(), file=open({str(started)!r}, 'a'))\ntime.sleep(60)")
    tools = FFmpegTools(ffmpeg_path=ffmpeg)
    futures = []

    with pytest.raises(error), decode_executor(paths) as decoder:
        futures = [decoder.submit(tools.extract_features, path) for path in paths]
        while not started.exists() or len(started.read_text().split()) < 2:
            time.sleep(0.01)
        raise error

    # 블록을 벗어난 시점에 이미 끝나 있어야 한다. 60초를 기다렸다면 테스트 시간으로도 드러난다.
    process_ids = [int(line) for line in started.read_text().split()]
    assert len(process_ids) == 2
    assert not any(_is_running(process_id) for process_id in process_ids)
    assert all(future.done() for future in futures)
    assert [future.cancelled() for future in futures] == [False, False, True, True, True]


def test_중단한_뒤에도_같은_도구로_다시_디코딩할_수_있다(
    media: Callable[..., tuple[Path, Path]], fake_ffmpeg: Callable[[str], str]
) -> None:
    _, audio_dir = media("REC_1.wav")
    tools = FFmpegTools(ffmpeg_path=fake_ffmpeg("os.write(1, bytes(4 * 8_000))"))
    with pytest.raises(KeyboardInterrupt), decode_executor([audio_dir / "REC_1.wav"]):
        raise KeyboardInterrupt

    with decode_executor([audio_dir / "REC_1.wav"]) as decoder:
        features = decoder.submit(tools.extract_features, audio_dir / "REC_1.wav").result()

    assert features.shape == (6, 19)


def test_명령_실행은_출력을_정한_크기로_나눠_넘기고_오류_출력이_많아도_멈추지_않는다() -> None:
    body = "import os; os.write(2, b'e' * 300_000); [os.write(1, b'o' * 70_000) for _ in range(3)]; os.write(2, b'end')"
    blocks: list[bytes] = []

    returncode, errors = run_streaming(
        [sys.executable, "-c", body], lambda block: blocks.append(bytes(block)), block_bytes=100_000, timeout=30
    )

    assert returncode == 0
    assert [len(block) for block in blocks] == [100_000, 100_000, 10_000]
    assert errors == "e" * 300_000 + "end"


@pytest.mark.parametrize(
    "run",
    [
        "run_command(command).stdout",
        "(output := bytearray(), run_streaming(command, output.extend, block_bytes=99, timeout=30))[0].decode()",
    ],
)
def test_명령_실행은_FFmpeg가_터미널_입력을_읽거나_설정을_바꾸지_않게_한다(run: str) -> None:
    script = (
        "import sys; from recordersync.decoding import run_command, run_streaming; "
        "command = [sys.executable, '-c', 'import sys; print(repr(sys.stdin.read()))']; "
        f"print({run}, end='')"
    )

    result = subprocess.run([sys.executable, "-c", script], input="q", capture_output=True, text=True, check=True)

    assert result.stdout == "''\n"


def test_명령_실행은_중단을_확인하며_기다려도_출력을_잃지_않는다() -> None:
    body = (
        "import sys, time\n"
        "for index in range(3):\n"
        "    print('o' * 100_000, flush=True); print('e' * 100_000, file=sys.stderr, flush=True); time.sleep(0.15)\n"
        "sys.exit(3)"
    )

    result = decoding.run_command([sys.executable, "-c", body])

    assert result.returncode == 3
    assert result.stdout == ("o" * 100_000 + "\n") * 3
    assert result.stderr == ("e" * 100_000 + "\n") * 3


@pytest.mark.parametrize(
    "run",
    [
        partial(decoding.run_command, timeout=0.2),
        partial(run_streaming, on_output=bytes, block_bytes=1, timeout=0.2),
    ],
)
def test_명령_실행은_제한_시간을_넘기면_명령을_끝낸다(run: Callable[[list[str]], object]) -> None:
    started_at = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        run([sys.executable, "-c", "import time; time.sleep(60)"])

    assert time.monotonic() - started_at < 30


_run_streaming = partial(run_streaming, on_output=bytes, block_bytes=1, timeout=60)


@pytest.fixture
def short_stall_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        decoding, "_STALL_POLICY", StallPolicy(limit_seconds=1.0, min_cpu_seconds=0.05, check_seconds=0.05)
    )


@pytest.fixture
def python_command(tmp_path: Path) -> Callable[[str], list[str]]:
    """본문을 실행하는 명령. 실행한 프로세스 번호는 `pid` 파일에, 본문이 쓰는 `file`은 `data` 파일에 남는다."""

    def create(body: str) -> list[str]:
        setup = (
            "import os, signal, sys, time\n"
            f"print(os.getpid(), file=open({str(tmp_path / 'pid')!r}, 'w'), flush=True)\n"
            f"file = open({str(tmp_path / 'data')!r}, 'w+b', buffering=0)\n"
        )
        return [sys.executable, "-c", setup + body]

    return create


@pytest.mark.usefixtures("short_stall_limit")
@pytest.mark.parametrize(
    ("run", "body"),
    [
        pytest.param(decoding.run_command, "time.sleep(60)", id="처음부터"),
        pytest.param(_run_streaming, "time.sleep(60)", id="출력을_나눠_읽는_명령"),
        pytest.param(
            decoding.run_command,
            "file.write(bytes(100_000)); print('warning', file=sys.stderr); time.sleep(60)",
            id="쓰던_도중",
        ),
        pytest.param(
            decoding.run_command,
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
            id="종료_신호를_무시",
        ),
        # 멈춘 FFmpeg도 주기적으로 깨어나 진행 상황을 확인한다.
        pytest.param(decoding.run_command, "for _ in range(6000): time.sleep(0.01)", id="깨어나기만_반복"),
    ],
)
def test_명령_실행은_진행이_없는_명령을_끝낸다(
    tmp_path: Path, run: Callable[[list[str]], object], python_command: Callable[[str], list[str]], body: str
) -> None:
    started_at = time.monotonic()

    with pytest.raises(decoding.CommandStalledError):
        run(python_command(body))

    assert time.monotonic() - started_at < 30
    assert not _is_running(int((tmp_path / "pid").read_text()))


@pytest.mark.usefixtures("short_stall_limit")
@pytest.mark.parametrize(
    ("run", "step"),
    [
        pytest.param(decoding.run_command, "file.read(1); time.sleep(0.2)", id="느리게_읽음"),
        pytest.param(_run_streaming, "file.read(1); time.sleep(0.2)", id="출력을_나눠_읽는_명령"),
        pytest.param(decoding.run_command, "file.write(b'x'); time.sleep(0.2)", id="느리게_씀"),
        # 색인을 앞으로 옮길 때처럼 출력 파일의 크기는 그대로다.
        pytest.param(
            decoding.run_command,
            "file.seek(step); file.write(b'x'); time.sleep(0.2)",
            id="크기가_그대로인_파일을_고쳐_씀",
        ),
        pytest.param(
            decoding.run_command,
            "end = time.monotonic() + 0.2\n    while time.monotonic() < end: pass",
            id="계산만_함",
        ),
    ],
)
def test_명령_실행은_느려도_진행하는_명령을_끝까지_기다린다(
    run: Callable[[list[str]], object], python_command: Callable[[str], list[str]], step: str
) -> None:
    started_at = time.monotonic()

    run(python_command(f"file.write(bytes(100)); file.seek(0)\nfor step in range(8):\n    {step}"))

    assert time.monotonic() - started_at > 1.5, "기준 시간보다 오래 걸리는 명령이어야 한다"


@pytest.mark.usefixtures("short_stall_limit")
def test_명령_실행은_사용자가_멈춰_둔_명령을_끝내지_않는다(
    tmp_path: Path, python_command: Callable[[str], list[str]]
) -> None:
    pid_file = tmp_path / "pid"

    def resume() -> None:
        while not pid_file.exists() or not pid_file.read_text().strip():
            time.sleep(0.01)
        time.sleep(2)
        os.kill(int(pid_file.read_text()), signal.SIGCONT)

    resuming = threading.Thread(target=resume)
    resuming.start()

    decoding.run_command(python_command("os.kill(os.getpid(), signal.SIGSTOP)"))

    resuming.join()


@pytest.mark.usefixtures("short_stall_limit")
def test_명령_실행은_끝내도_사라지지_않는_명령을_계속_기다리지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python_command: Callable[[str], list[str]]
) -> None:
    # 응답 없는 디스크를 기다리는 프로세스는 SIGKILL을 받아도 디스크가 답할 때까지 남는다.
    monkeypatch.setattr(decoding, "_KILL_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(subprocess.Popen, "kill", lambda process: None)
    started_at = time.monotonic()

    try:
        with pytest.raises(decoding.CommandStalledError):
            decoding.run_command(python_command("time.sleep(30)"))
        assert time.monotonic() - started_at < 15
    finally:
        os.kill(int((tmp_path / "pid").read_text()), signal.SIGKILL)


def _paths_on(devices: list[int | None]) -> list[Path]:
    """st_dev가 devices와 같은 파일 경로의 대역. None은 읽을 수 없는 파일이다."""

    def stat(device: int | None) -> SimpleNamespace:
        if device is None:
            raise FileNotFoundError
        return SimpleNamespace(st_dev=device)

    return [cast(Path, SimpleNamespace(stat=partial(stat, device))) for device in devices]


@pytest.mark.parametrize(
    ("devices", "cores", "expected"),
    [
        ([1, 1], 12, 6),
        ([1, 2], 12, 6),
        ([1, None], 12, 6),
        ([1, 1], 64, 6),
        ([1, 1], 1, 1),
        ([1, 1], None, 1),
        ([1, 3], 12, 1),
        ([3, 3], 12, 1),
        ([None, None], 12, 1),
        ([1], 12, 1),
        ([], 12, 1),
    ],
)
def test_동시_디코딩은_모든_파일이_SSD에_있을_때만_코어의_절반까지_쓴다(
    monkeypatch: pytest.MonkeyPatch, devices: list[int | None], cores: int | None, expected: int
) -> None:
    monkeypatch.setattr(decoding, "_is_solid_state", lambda device: device in {1, 2})
    monkeypatch.setattr(os, "cpu_count", lambda: cores)

    assert decoding.concurrent_workers(_paths_on(devices)) == expected


@pytest.mark.parametrize(
    ("diskutil", "expected"),
    [
        ({"return_value": plistlib.dumps({"SolidState": True})}, True),
        ({"return_value": plistlib.dumps({"SolidState": False})}, False),
        # USB 하드디스크는 종류를 알리지 않아 항목이 없다.
        ({"return_value": plistlib.dumps({"BusProtocol": "USB"})}, False),
        ({"return_value": b"not a plist"}, False),
        ({"side_effect": FileNotFoundError("diskutil")}, False),
        ({"side_effect": subprocess.CalledProcessError(1, "diskutil")}, False),
        ({"side_effect": subprocess.TimeoutExpired("diskutil", 5)}, False),
    ],
)
def test_SSD_판정은_macOS가_확인한_장치만_인정한다(diskutil: dict[str, object], expected: bool) -> None:
    nodes = [_device_node("/dev/disk3", 7), _device_node("/dev/disk3s5", 8)]
    if "return_value" in diskutil:
        diskutil = {"return_value": subprocess.CompletedProcess(["diskutil"], 0, stdout=diskutil["return_value"])}

    with (
        patch.object(Path, "glob", return_value=iter(nodes)),
        patch("recordersync.decoding.subprocess.run", **diskutil) as run,
    ):
        assert _is_solid_state(8) is expected

    assert run.call_args.args[0] == ["diskutil", "info", "-plist", "/dev/disk3s5"]


def _device_node(path: str, device: int) -> MagicMock:
    node = MagicMock()
    node.stat.return_value = SimpleNamespace(st_rdev=device)
    node.__str__.return_value = path  # type: ignore[attr-defined]
    return node


def test_네트워크_볼륨처럼_장치_노드가_없으면_SSD로_보지_않는다() -> None:
    with (
        patch.object(Path, "glob", return_value=iter([_device_node("/dev/disk3s5", 8)])),
        patch("recordersync.decoding.subprocess.run") as run,
    ):
        assert _is_solid_state(99) is False

    run.assert_not_called()
