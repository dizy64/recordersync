"""실행 중인 외부 명령이 진행하고 있는지 판단한다.

걸린 시간으로는 멈춘 명령과 느린 명령을 구분할 수 없다. 출력 크기나 FFmpeg의 `-progress`는 다 쓴 MP4의 색인을 앞으로
옮기는 동안 바뀌지 않고, 분석 명령에는 출력 파일도 없다. 그래서 운영체제가 알려 주는 프로세스 상태를 본다.

- 열어 둔 파일의 읽고 쓰는 위치: 느린 디스크를 읽을 때도, 색인을 옮길 때도 바뀐다.
- CPU 시간: 파일을 읽거나 쓰지 않고 계산만 하는 동안에도 늘어난다.
- 디스크의 응답을 기다리는 스레드: 느린 네트워크 디스크에 남은 데이터를 보내는 몇 분 동안은 위의 두 값이 그대로다.
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

# 한 번에 이보다 오래 걸린 확인은 잠자기나 Ctrl-Z로 recordersync도 멈춰 있던 시간이라 진행이 없던 시간에 넣지 않는다.
_MAX_COUNTED_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class StallPolicy:
    """진행이 없다고 판단하는 기준."""

    limit_seconds: float
    # 멈춘 FFmpeg도 0.5초마다 깨어나 CPU를 조금 쓴다. 이보다 적게 늘어난 CPU 시간은 진행으로 보지 않는다.
    min_cpu_seconds: float
    check_seconds: float


@dataclass(frozen=True, slots=True)
class ProcessActivity:
    """한 시점의 프로세스 상태."""

    cpu_seconds: float
    file_offsets: frozenset[tuple[int, int]]
    # 디스크의 응답을 기다리거나 Ctrl-Z, 디버거로 멈춰 있다. 명령이 스스로 멈춘 것이 아니라 풀리면 이어서 진행한다.
    is_held: bool = False


class StallDetector:
    """명령이 기준 시간 동안 진행하지 않았는지 판단한다."""

    def __init__(
        self,
        read: Callable[[], ProcessActivity | None],
        policy: StallPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._policy = policy
        self._clock = clock
        self._checked_at = clock()
        self._idle_seconds = 0.0
        self._last_progress: ProcessActivity | None = None

    def is_stalled(self) -> bool:
        """진행이 없던 시간이 기준을 넘었는지 답한다. 자주 불러도 확인 간격마다 한 번만 상태를 읽는다."""

        now = self._clock()
        elapsed = now - self._checked_at
        if elapsed < self._policy.check_seconds:
            return False
        self._checked_at = now
        activity = self._read()
        # 상태를 읽지 못하면 멈췄다고 단정할 수 없으므로 진행 중인 명령을 끝내지 않는다.
        if activity is None or activity.is_held or self._has_progressed(activity):
            self._last_progress = activity
            self._idle_seconds = 0.0
            return False
        self._idle_seconds += min(elapsed, _MAX_COUNTED_SECONDS)
        return self._idle_seconds >= self._policy.limit_seconds

    def _has_progressed(self, activity: ProcessActivity) -> bool:
        last = self._last_progress
        return (
            last is None
            or activity.file_offsets != last.file_offsets
            or activity.cpu_seconds - last.cpu_seconds >= self._policy.min_cpu_seconds
        )


def read_activity(pid: int) -> ProcessActivity | None:
    """pid의 상태를 읽는다. 이미 끝났거나 이 운영체제에서 알 수 없으면 None이다."""

    try:
        return _read_macos(pid) if sys.platform == "darwin" else _read_linux(Path("/proc", str(pid)))
    except OSError, ValueError, IndexError:
        return None


def _read_linux(process: Path) -> ProcessActivity:
    fields = _linux_stat(process)
    ticks = int(fields[11]) + int(fields[12])
    offsets = set()
    for entry in (process / "fdinfo").iterdir():
        try:
            position = entry.read_text().split(maxsplit=2)[1]
        except FileNotFoundError:
            continue  # 목록을 읽은 뒤 닫힌 파일이다.
        offsets.add((int(entry.name), int(position)))
    states = {fields[0]}
    for thread in (process / "task").iterdir():
        try:
            states.add(_linux_stat(thread)[0])
        except FileNotFoundError:
            continue
    # D는 디스크 응답 대기, T는 Ctrl-Z, t는 디버거다.
    return ProcessActivity(ticks / os.sysconf("SC_CLK_TCK"), frozenset(offsets), not states.isdisjoint("DTt"))


def _linux_stat(directory: Path) -> list[str]:
    """상태부터 시작하는 stat 값. 앞에 있는 실행 파일 이름에는 공백과 괄호가 들어갈 수 있다."""

    return (directory / "stat").read_text().rpartition(")")[2].split()


# macOS <sys/proc_info.h>, <sys/proc.h>, <mach/thread_info.h>
_PROC_PIDLISTFDS = 1
_PROC_PIDTASKALLINFO = 2
_PROC_PIDTHREADINFO = 5
_PROC_PIDLISTTHREADS = 6
_PROC_PIDFDVNODEINFO = 1
_PROX_FDTYPE_VNODE = 1
_SSTOP = 4
_PROC_FLAG_TRACED = 2
_TH_STATE_UNINTERRUPTIBLE = 4
_FD_INFO = struct.Struct("=iI")  # proc_fd, proc_fdtype
_BSD_INFO = struct.Struct("=II128x")  # pbi_flags, pbi_status
_TASK_INFO = struct.Struct("=16xQQ64x")  # pti_total_user, pti_total_system
_VNODE_FD_INFO = struct.Struct("=8xq160x")  # fi_offset
_THREAD_INFO = struct.Struct("=24xi84x")  # pth_run_state
_THREAD_ID = struct.Struct("=Q")
# 상태를 읽는 사이 늘어나도 잘리지 않을 만큼 넉넉한 파일과 스레드 수.
_MAX_LISTED = 1024


@cache
def _libproc() -> ctypes.CDLL:
    return ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)


@cache
def _cpu_tick_seconds() -> float:
    timebase = (ctypes.c_uint32 * 2)()
    ctypes.CDLL(None).mach_timebase_info(timebase)
    return timebase[0] / timebase[1] / 1_000_000_000


def _proc_pidinfo(pid: int, flavor: int, size: int, argument: int = 0) -> bytes:
    buffer = ctypes.create_string_buffer(size)
    written = _libproc().proc_pidinfo(pid, flavor, ctypes.c_uint64(argument), buffer, size)
    if written <= 0:
        raise OSError(ctypes.get_errno(), "proc_pidinfo")
    return buffer.raw[:written]


def _read_macos(pid: int) -> ProcessActivity:
    task = _proc_pidinfo(pid, _PROC_PIDTASKALLINFO, _BSD_INFO.size + _TASK_INFO.size)
    flags, status = _BSD_INFO.unpack_from(task)
    user, system = _TASK_INFO.unpack_from(task, _BSD_INFO.size)
    is_held = status == _SSTOP or bool(flags & _PROC_FLAG_TRACED) or _macos_waits_for_disk(pid)
    # 파일 위치를 묻는 호출은 그 파일의 디스크가 답할 때까지 돌아오지 않으므로, 디스크를 기다리는 동안에는 묻지 않는다.
    offsets = frozenset[tuple[int, int]]() if is_held else frozenset(_macos_file_offsets(pid))
    return ProcessActivity((user + system) * _cpu_tick_seconds(), offsets, is_held)


def _macos_file_offsets(pid: int) -> set[tuple[int, int]]:
    offsets = set()
    for descriptor, kind in _FD_INFO.iter_unpack(_proc_pidinfo(pid, _PROC_PIDLISTFDS, _MAX_LISTED * _FD_INFO.size)):
        if kind != _PROX_FDTYPE_VNODE:
            continue
        info = ctypes.create_string_buffer(_VNODE_FD_INFO.size)
        size = _libproc().proc_pidfdinfo(pid, descriptor, _PROC_PIDFDVNODEINFO, info, _VNODE_FD_INFO.size)
        if size == _VNODE_FD_INFO.size:  # 목록을 읽은 뒤 닫힌 파일이면 읽지 못한다.
            offsets.add((descriptor, _VNODE_FD_INFO.unpack(info.raw[:size])[0]))
    return offsets


def _macos_waits_for_disk(pid: int) -> bool:
    listed = _proc_pidinfo(pid, _PROC_PIDLISTTHREADS, _MAX_LISTED * _THREAD_ID.size)
    for (thread,) in _THREAD_ID.iter_unpack(listed):
        try:
            info = _proc_pidinfo(pid, _PROC_PIDTHREADINFO, _THREAD_INFO.size, thread)
        except OSError:
            continue  # 목록을 읽은 뒤 끝난 스레드다.
        if len(info) == _THREAD_INFO.size and _THREAD_INFO.unpack(info)[0] == _TH_STATE_UNINTERRUPTIBLE:
            return True
    return False
