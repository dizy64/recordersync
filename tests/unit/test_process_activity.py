"""외부 명령이 진행하는지 판단하는 기준과 운영체제가 알려 주는 프로세스 상태."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path

import pytest

from recordersync import process_activity
from recordersync.process_activity import ProcessActivity, StallDetector, StallPolicy, _read_linux, read_activity

_POLICY = StallPolicy(limit_seconds=600, min_cpu_seconds=1.0, check_seconds=1.0)
_START = ProcessActivity(cpu_seconds=5.0, file_offsets=frozenset({(3, 1_000), (4, 2_000)}))


def _stalled_after(activities: Iterable[ProcessActivity | None], *, step_seconds: float = 1.0) -> float | None:
    """상태를 step_seconds마다 하나씩 읽을 때 멈췄다고 판단한 시각. 끝까지 판단하지 않으면 None이다."""

    now = 0.0
    readings = iter(activities)
    detector = StallDetector(lambda: next(readings), _POLICY, clock=lambda: now)
    while True:
        now += step_seconds
        try:
            if detector.is_stalled():
                return now
        except StopIteration:
            return None


def test_아무_변화가_없으면_기준_시간이_지난_뒤에_멈췄다고_판단한다() -> None:
    # 첫 확인에서 읽은 상태를 기준으로 삼으므로 그때부터 센다.
    assert _stalled_after([_START] * 700) == 601


@pytest.mark.parametrize(
    "progress",
    [
        pytest.param(replace(_START, file_offsets=frozenset({(3, 1_001), (4, 2_000)})), id="읽은_위치"),
        pytest.param(replace(_START, file_offsets=frozenset({(3, 1_000)})), id="닫은_파일"),
        pytest.param(replace(_START, cpu_seconds=6.0), id="CPU_시간"),
        pytest.param(replace(_START, is_held=True), id="디스크_응답이나_사용자가_멈춘_상태"),
        pytest.param(None, id="읽지_못한_상태"),
    ],
)
def test_진행하거나_멈췄다고_단정할_수_없으면_처음부터_다시_센다(progress: ProcessActivity | None) -> None:
    after = progress or _START

    assert _stalled_after([*[_START] * 600, progress, *[after] * 599]) is None


def test_깨어날_때마다_조금씩_쓴_CPU는_진행으로_보지_않는다() -> None:
    # 멈춘 FFmpeg는 60초에 약 2ms를 쓴다. 기준은 그보다 30배 많아도 멈춤으로 본다.
    readings = [replace(_START, cpu_seconds=5.0 + second * 0.001) for second in range(700)]

    assert _stalled_after(readings) == 601


def test_느린_계산은_한_번에_늘어난_CPU가_적어도_모아서_진행으로_본다() -> None:
    readings = [replace(_START, cpu_seconds=5.0 + second * 0.01) for second in range(3_000)]

    assert _stalled_after(readings) is None


def test_확인하지_못한_시간은_진행이_없던_시간에_넣지_않는다() -> None:
    # 잠자기나 Ctrl-Z로 recordersync도 한 시간씩 멈춰 있었다. 깨어나자마자 끝내지 않고, 여러 번 반복해도 5초씩만 센다.
    assert _stalled_after([_START] * 100, step_seconds=3_600) is None


def test_자주_물어도_확인_간격마다_한_번만_상태를_읽는다() -> None:
    now = 0.0
    readings: list[float] = []

    def read() -> ProcessActivity:
        readings.append(now)
        return _START

    detector = StallDetector(read, _POLICY, clock=lambda: now)
    for tick in range(1, 31):
        now = tick / 10
        detector.is_stalled()

    assert readings == [1.0, 2.0, 3.0]


@pytest.fixture
def run_python(tmp_path: Path) -> Iterable[Callable[[str], subprocess.Popen[bytes]]]:
    """본문을 별도 Python으로 실행한다. 본문이 `ready()`를 부를 때까지 기다린다."""

    processes = []

    def start(body: str) -> subprocess.Popen[bytes]:
        ready = tmp_path / "ready"
        script = (
            "import os, pathlib, signal, sys, time\n"
            f"ready = pathlib.Path({str(ready)!r}).touch\n"
            f"file = open({str(tmp_path / 'data')!r}, 'w+b', buffering=0)\n{body}"
        )
        process = subprocess.Popen([sys.executable, "-c", script])
        processes.append(process)
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return process

    yield start
    for process in processes:
        process.kill()
        process.wait()


def _read_until(pid: int, condition: Callable[[ProcessActivity], bool]) -> ProcessActivity:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        activity = read_activity(pid)
        assert activity is not None
        if condition(activity):
            return activity
        time.sleep(0.01)
    pytest.fail("기다린 상태가 되지 않음")


def _offsets(activity: ProcessActivity) -> set[int]:
    return {position for _, position in activity.file_offsets}


def test_파일을_읽고_쓴_위치를_읽는다(run_python: Callable[[str], subprocess.Popen[bytes]]) -> None:
    process = run_python("file.write(bytes(12_345)); ready(); time.sleep(0.3); file.seek(77); time.sleep(60)")

    _read_until(process.pid, lambda activity: 12_345 in _offsets(activity))
    _read_until(process.pid, lambda activity: 77 in _offsets(activity))


def test_쓴_CPU_시간을_초로_읽는다(run_python: Callable[[str], subprocess.Popen[bytes]]) -> None:
    process = run_python("while time.process_time() < 0.5: pass\nready(); time.sleep(60)")

    activity = read_activity(process.pid)

    assert activity is not None
    assert 0.4 < activity.cpu_seconds < 5
    assert not activity.is_held


def test_사용자가_멈춰_둔_프로세스를_구분한다(run_python: Callable[[str], subprocess.Popen[bytes]]) -> None:
    process = run_python("ready(); time.sleep(60)")
    _read_until(process.pid, lambda activity: not activity.is_held)

    process.send_signal(signal.SIGSTOP)
    _read_until(process.pid, lambda activity: activity.is_held)
    process.send_signal(signal.SIGCONT)
    _read_until(process.pid, lambda activity: not activity.is_held)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS에서만 파일 위치를 묻는 호출이 디스크를 기다린다")
def test_디스크를_기다리는_프로세스에는_파일_위치를_묻지_않는다(
    monkeypatch: pytest.MonkeyPatch, run_python: Callable[[str], subprocess.Popen[bytes]]
) -> None:
    process = run_python("file.write(bytes(12_345)); ready(); time.sleep(60)")
    monkeypatch.setattr(process_activity, "_macos_waits_for_disk", lambda pid: True)

    activity = read_activity(process.pid)

    assert activity is not None
    assert activity.is_held
    assert activity.file_offsets == frozenset()


def test_이미_끝난_프로세스의_상태는_없다() -> None:
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()

    assert read_activity(process.pid) is None


def _linux_process(root: Path, *, thread_states: str, user_ticks: int = 0, system_ticks: int = 0) -> Path:
    """`/proc/<pid>`와 같은 모양의 폴더. 스레드 이름에는 괄호와 공백을 넣는다."""

    def stat(state: str) -> str:
        return f"42 (dmx0:mov (x) y) {state} 1 1 1 0 -1 4194304 1 0 0 0 {user_ticks} {system_ticks} 0 0 20 0\n"

    (root / "fdinfo").mkdir(parents=True)
    (root / "stat").write_text(stat(thread_states[0]))
    for descriptor, position in ((0, 0), (3, 4_096)):
        (root / "fdinfo" / str(descriptor)).write_text(f"pos:\t{position}\nflags:\t0100000\nmnt_id:\t30\n")
    for index, state in enumerate(thread_states):
        thread = root / "task" / str(42 + index)
        thread.mkdir(parents=True)
        (thread / "stat").write_text(stat(state))
    return root


@pytest.mark.parametrize(
    ("thread_states", "is_held"),
    [
        pytest.param("SSS", False, id="서로_기다리는_스레드"),
        pytest.param("SRS", False, id="실행_중"),
        pytest.param("SSD", True, id="디스크_응답을_기다리는_스레드"),
        pytest.param("TTT", True, id="Ctrl-Z"),
        pytest.param("ttt", True, id="디버거"),
    ],
)
def test_Linux에서는_스레드가_하나라도_디스크_응답을_기다리는지_본다(
    tmp_path: Path, thread_states: str, is_held: bool
) -> None:
    ticks = os.sysconf("SC_CLK_TCK")
    process = _linux_process(tmp_path / "42", thread_states=thread_states, user_ticks=ticks * 3, system_ticks=ticks)

    assert _read_linux(process) == ProcessActivity(4.0, frozenset({(0, 0), (3, 4_096)}), is_held)
