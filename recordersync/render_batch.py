"""여러 영상의 렌더를 순서대로 시작하고, 원본 영상을 복사하는 렌더는 여러 개를 동시에 실행한다."""

from __future__ import annotations

import shutil
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass
from pathlib import Path

from recordersync.decoding import InputLostError, concurrent_workers, interruptible_executor
from recordersync.media import VideoInfo

# AAC 256kbps에 컨테이너 색인과 비트레이트 오차를 더한 값.
_AUDIO_BYTES_PER_SECOND = 40_000


@dataclass(frozen=True, slots=True)
class RenderTask[T]:
    """영상 하나의 처리.

    `concurrent_bytes`는 다른 영상과 동시에 처리할 수 있는 작업이 출력 폴더에 쓸 최대 크기(쓰지 않으면 0)이고,
    None이면 혼자 실행한다. 다시 인코딩하는 렌더는 하나만으로 VideoToolbox를 다 써서 함께 실행해도 빨라지지 않는다.
    """

    run: Callable[[], T]
    concurrent_bytes: int | None = None


def stream_copy_bytes(video: VideoInfo) -> int | None:
    """영상 스트림을 복사한 출력의 최대 크기. 원본 크기를 읽을 수 없으면 None이다."""

    try:
        source_bytes = video.path.stat().st_size
    except OSError:
        return None
    return source_bytes + int(video.duration_seconds * _AUDIO_BYTES_PER_SECOND)


def run_render_tasks[T](
    tasks: Sequence[RenderTask[T]],
    *,
    source_paths: Sequence[Path],
    output_dir: Path,
    on_result: Callable[[int, T], None],
) -> None:
    """작업을 순서대로 시작하고, 끝난 순서와 무관하게 원래 순서대로 `on_result`에 위치와 결과를 넘긴다.

    작업이 예외를 내면 그 앞의 결과까지만 넘기고 뒤의 작업을 멈춘 뒤 그 예외를 다시 낸다.
    """

    # 없는 출력 폴더는 렌더할 때 만든다. 그때까지는 만들어질 볼륨의 상위 폴더로 확인한다.
    output_volume = next((folder for folder in (output_dir, *output_dir.parents) if folder.exists()), output_dir)
    has_concurrent_tasks = sum(task.concurrent_bytes is not None for task in tasks) > 1
    workers = concurrent_workers((*source_paths, output_volume)) if has_concurrent_tasks else 1
    if workers < 2:
        for index, task in enumerate(tasks):
            on_result(index, task.run())
        return

    running: dict[Future[T], int] = {}
    unreported: deque[tuple[int, Future[T]]] = deque()
    input_lost = False

    def settle() -> None:
        nonlocal input_lost
        finished, _ = wait(running, return_when=FIRST_COMPLETED)
        for future in finished:
            del running[future]
        # 예외가 난 작업이 있으면 앞선 작업을 모두 기다려 알리고 그 자리에서 예외를 낸다. 뒤의 작업은 시작하지 않는다.
        failed = any(future.exception() is not None for future in finished)
        while unreported and (failed or unreported[0][1].done()):
            index, future = unreported.popleft()
            try:
                result = future.result()
            except InputLostError:
                # 볼륨이 분리되면 그때 실행하던 렌더가 모두 잘린다. 하나씩 렌더할 때보다 잘린 영상이 늘지 않도록 결과를
                # 버리고 혼자 처음부터 다시 한다. 원래 손상된 파일이면 하나씩 렌더할 때와 같은 결과가 된다. 그런 녹음을
                # 쓰는 영상마다 두 번 렌더하지 않도록 남은 영상은 하나씩 실행한다.
                input_lost = True
                wait(running)
                result = tasks[index].run()
            on_result(index, result)

    with interruptible_executor(workers) as executor:
        for index, task in enumerate(tasks):
            while running and (
                input_lost
                or len(running) >= workers
                or not _fits_beside(task.concurrent_bytes, running.values(), output_volume)
            ):
                settle()
            if input_lost or task.concurrent_bytes is None:
                on_result(index, task.run())
                continue
            future = executor.submit(task.run)
            running[future] = task.concurrent_bytes
            unreported.append((index, future))
        while running:
            settle()


def _fits_beside(concurrent_bytes: int | None, running_bytes: Iterable[int], output_volume: Path) -> bool:
    """실행 중인 렌더와 함께 시작해도 출력이 모두 디스크에 들어가는지 판단한다.

    공간이 모자란 디스크에서 하나씩 렌더하면 성공할 영상이 동시에 쓴 임시 출력 때문에 실패하지 않게 한다. 이미 쓴
    크기를 빼지 않으므로 실제로 필요한 공간보다 넉넉하게 잡는다.
    """

    if concurrent_bytes is None:
        return False
    try:
        return sum(running_bytes) + concurrent_bytes <= shutil.disk_usage(output_volume).free
    except OSError:
        return False
