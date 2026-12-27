"""여러 파일을 동시에 처리하는 작업 풀과 도중에 멈출 수 있는 FFmpeg 실행."""

from __future__ import annotations

import os
import plistlib
import selectors
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import CancelledError, Executor, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

from recordersync.process_activity import StallDetector, StallPolicy, read_activity

# 12코어에서 8개로 늘려도 더 빨라지지 않았다.
_MAX_WORKERS = 6
_DISKUTIL_TIMEOUT_SECONDS = 5.0
_READ_BYTES = 65_536
_STOP_CHECK_SECONDS = 0.1
STALL_LIMIT_MINUTES = 10
_STALL_POLICY = StallPolicy(limit_seconds=STALL_LIMIT_MINUTES * 60.0, min_cpu_seconds=1.0, check_seconds=1.0)
# 응답 없는 디스크를 기다리는 명령은 강제로 끝내도 디스크가 답할 때까지 사라지지 않는다.
_KILL_WAIT_SECONDS = 10.0
# FFmpeg는 터미널에서 실행되면 키 입력을 받으려고 터미널 설정을 바꾼다. 여러 개를 함께 실행하면 서로 바꾼 설정을
# 되돌려 배치가 끝난 뒤에도 입력한 글자가 보이지 않는 상태로 남는다.
_NO_INPUT = subprocess.DEVNULL
# FFmpeg는 읽는 도중 볼륨이 분리돼도 입력이 끝난 것으로 보고 종료 코드 0으로 끝나며 이 문구만 남긴다.
DEMUX_ERROR = "Error during demuxing"
STALLED_REASON = f"FFmpeg was stopped after making no progress for {STALL_LIMIT_MINUTES} minutes"


class InputLostError(Exception):
    """작업 풀에서 실행한 명령이 입력을 끝까지 읽지 못한 경우."""


class CommandStalledError(Exception):
    """오래 진행하지 않아 명령을 끝낸 경우."""

    def __init__(self) -> None:
        super().__init__(STALLED_REASON)


class _WorkerThread(threading.local):
    """작업 풀이 자기 스레드에 넣어 두는 상태. 풀 밖에서 실행하면 중단 신호가 켜지지 않는 기본값을 쓴다."""

    stop = threading.Event()
    in_pool = False


_worker_thread = _WorkerThread()


@contextmanager
def decode_executor(paths: Sequence[Path]) -> Iterator[Executor]:
    """paths를 디코딩할 작업 풀을 연다."""

    with interruptible_executor(concurrent_workers(paths)) as executor:
        yield executor


@contextmanager
def interruptible_executor(workers: int) -> Iterator[Executor]:
    """제출한 순서대로 시작하는 작업 풀을 연다.

    오류나 Ctrl-C로 블록을 벗어나면 대기 중인 작업을 취소하고 실행 중인 FFmpeg를 끝낸 뒤 돌아온다.
    """

    stop = threading.Event()

    def share_stop() -> None:
        _worker_thread.stop = stop
        _worker_thread.in_pool = True

    with ThreadPoolExecutor(workers, initializer=share_stop) as executor:
        try:
            yield executor
        except BaseException:
            stop.set()
            executor.shutdown(wait=False, cancel_futures=True)
            raise


def concurrent_workers(paths: Sequence[Path]) -> int:
    """paths를 읽고 쓰는 작업을 동시에 실행할 수. 코어의 절반까지만 써서 매칭과 다른 앱이 쓸 코어를 남긴다.

    하드디스크는 여러 파일을 번갈아 읽으면 탐색이 늘어 하나씩 읽을 때보다 느려진다. 그래서 모든 파일이 SSD에
    있다고 확인될 때만 동시에 실행한다.
    """

    if len(paths) < 2:
        return 1
    devices = set()
    for path in paths:
        try:
            devices.add(path.stat().st_dev)
        except OSError:
            continue  # 읽을 수 없는 파일은 처리할 때 파일별 오류로 남는다.
    if not devices or not all(_is_solid_state(device) for device in devices):
        return 1
    return min(_MAX_WORKERS, max(1, (os.cpu_count() or 1) // 2))


def _is_solid_state(device: int) -> bool:
    """macOS가 SSD로 확인한 장치인지 판단한다. 네트워크 볼륨이나 종류를 알리지 않는 장치는 False다."""

    try:
        node = next((node for node in Path("/dev").glob("disk*") if node.stat().st_rdev == device), None)
        if node is None:
            return False
        result = subprocess.run(
            ["diskutil", "info", "-plist", str(node)],
            capture_output=True,
            check=True,
            timeout=_DISKUTIL_TIMEOUT_SECONDS,
        )
        return plistlib.loads(result.stdout).get("SolidState") is True
    except OSError, subprocess.SubprocessError, ValueError, ExpatError:
        return False


def require_complete_input(stderr: str) -> None:
    """작업 풀에서 실행한 FFmpeg가 입력을 끝까지 읽지 못했으면 결과를 쓰지 않도록 `InputLostError`를 낸다."""

    if _worker_thread.in_pool and DEMUX_ERROR in stderr:
        raise InputLostError(stderr.strip())


@contextmanager
def _run_process(command: list[str], *, text: bool) -> Iterator[tuple[subprocess.Popen[Any], StallDetector]]:
    """명령을 실행하고, 블록을 예외로 벗어나면 끝낸다. 끝내도 사라지지 않는 명령은 잠시만 기다리고 남겨 둔다."""

    process = subprocess.Popen(command, stdin=_NO_INPUT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text)
    try:
        yield process, StallDetector(partial(read_activity, process.pid), _STALL_POLICY)
    except BaseException:
        process.kill()
        raise
    finally:
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        with suppress(subprocess.TimeoutExpired):
            process.wait(_KILL_WAIT_SECONDS)


def run_command(command: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """명령이 끝나기를 기다려 종료 코드와 출력을 반환한다.

    진행이 없으면 `CommandStalledError`, 시간을 넘기면 `subprocess.TimeoutExpired`, 작업 풀이 중단되면
    `CancelledError`를 내며 모두 명령을 끝낸다. 작업 풀에서는 입력이 끊긴 결과도 반환하지 않는다.
    """

    started_at = time.monotonic()
    with _run_process(command, text=True) as (process, stall):
        while not _worker_thread.stop.is_set():
            try:
                stdout, stderr = process.communicate(timeout=_STOP_CHECK_SECONDS)
            except subprocess.TimeoutExpired:
                if timeout is not None and time.monotonic() - started_at > timeout:
                    raise subprocess.TimeoutExpired(command, timeout) from None
                if stall.is_stalled():
                    raise CommandStalledError from None
                continue  # 읽은 출력은 process에 남아 있어 다시 기다려도 잃지 않는다.
            require_complete_input(stderr)
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        raise CancelledError


def run_streaming(
    command: list[str],
    on_output: Callable[[bytearray], None],
    *,
    block_bytes: int,
    timeout: float,
) -> tuple[int, str]:
    """명령을 실행하며 stdout을 block_bytes씩 넘기고, 종료 코드와 stderr를 반환한다.

    끝에 남은 짧은 출력은 명령이 성공했을 때만 넘긴다. 진행이 없으면 `CommandStalledError`, 시간을 넘기면
    `subprocess.TimeoutExpired`, 작업 풀이 중단되면 `CancelledError`를 내며 모두 명령을 끝낸다.
    """

    deadline = time.monotonic() + timeout
    output, errors = bytearray(), bytearray()
    with (
        _run_process(command, text=False) as (process, stall),
        selectors.DefaultSelector() as selector,
    ):
        for pipe, buffer in ((process.stdout, output), (process.stderr, errors)):
            if pipe is not None:
                selector.register(pipe, selectors.EVENT_READ, buffer)
        while selector.get_map():
            for key, _ in selector.select(_STOP_CHECK_SECONDS):
                data = os.read(key.fd, _READ_BYTES)
                if data:
                    key.data.extend(data)
                else:
                    selector.unregister(key.fileobj)
            if len(output) >= block_bytes:
                on_output(output[:block_bytes])
                del output[:block_bytes]
            if _worker_thread.stop.is_set():
                raise CancelledError
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(command, timeout)
            if stall.is_stalled():
                raise CommandStalledError
        process.wait(max(0.0, deadline - time.monotonic()))
    if process.returncode == 0 and output:
        on_output(output)
    return process.returncode, errors.decode("utf-8", errors="replace")
