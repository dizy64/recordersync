"""여러 파일을 동시에 디코딩하는 작업 풀과 도중에 멈출 수 있는 FFmpeg 실행."""

from __future__ import annotations

import os
import plistlib
import selectors
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import CancelledError, Executor, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from xml.parsers.expat import ExpatError

# 12코어에서 8개로 늘려도 더 빨라지지 않았다.
_MAX_DECODE_WORKERS = 6
_DISKUTIL_TIMEOUT_SECONDS = 5.0
_READ_BYTES = 65_536
_STOP_CHECK_SECONDS = 0.1


class _DecodeThread(threading.local):
    """작업 풀이 자기 스레드에 넣어 두는 중단 신호. 풀 밖에서 디코딩하면 켜지지 않는 기본값을 쓴다."""

    stop = threading.Event()


_decode_thread = _DecodeThread()


@contextmanager
def decode_executor(paths: Sequence[Path]) -> Iterator[Executor]:
    """paths를 디코딩할 작업 풀을 연다. 작업은 제출한 순서대로 시작한다.

    오류나 Ctrl-C로 블록을 벗어나면 대기 중인 작업을 취소하고 실행 중인 FFmpeg를 끝낸 뒤 돌아온다.
    """

    stop = threading.Event()

    def share_stop() -> None:
        _decode_thread.stop = stop

    with ThreadPoolExecutor(_decode_workers(paths), initializer=share_stop) as executor:
        try:
            yield executor
        except BaseException:
            stop.set()
            executor.shutdown(wait=False, cancel_futures=True)
            raise


def _decode_workers(paths: Sequence[Path]) -> int:
    """동시에 디코딩할 파일 수. 코어의 절반까지만 써서 매칭과 다른 앱이 쓸 코어를 남긴다.

    하드디스크는 여러 파일을 번갈아 읽으면 탐색이 늘어 하나씩 읽을 때보다 느려진다. 그래서 모든 파일이 SSD에
    있다고 확인될 때만 동시에 읽는다.
    """

    if len(paths) < 2:
        return 1
    devices = set()
    for path in paths:
        try:
            devices.add(path.stat().st_dev)
        except OSError:
            continue  # 읽을 수 없는 파일은 디코딩할 때 파일별 오류로 남는다.
    if not devices or not all(_is_solid_state(device) for device in devices):
        return 1
    return min(_MAX_DECODE_WORKERS, max(1, (os.cpu_count() or 1) // 2))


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


def run_streaming(
    command: list[str],
    on_output: Callable[[bytearray], None],
    *,
    block_bytes: int,
    timeout: float,
) -> tuple[int, str]:
    """명령을 실행하며 stdout을 block_bytes씩 넘기고, 종료 코드와 stderr를 반환한다.

    끝에 남은 짧은 출력은 명령이 성공했을 때만 넘긴다. 시간을 넘기면 `subprocess.TimeoutExpired`, 작업 풀이
    중단되면 `CancelledError`를 내며 어느 쪽이든 명령을 끝낸다.
    """

    deadline = time.monotonic() + timeout
    output, errors = bytearray(), bytearray()
    with (
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process,
        selectors.DefaultSelector() as selector,
    ):
        try:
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
                if _decode_thread.stop.is_set():
                    raise CancelledError
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
            process.wait(max(0.0, deadline - time.monotonic()))
        except BaseException:
            process.kill()
            raise
    if process.returncode == 0 and output:
        on_output(output)
    return process.returncode, errors.decode("utf-8", errors="replace")
