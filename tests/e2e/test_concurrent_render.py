"""여러 영상의 동시 렌더를 실제 FFmpeg로 확인한다."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from .conftest import StreamCopySyntheticProject

pytestmark = pytest.mark.e2e

CLIPS = 6
# 합성 신호의 peak가 높아 기본 목표 음량으로는 렌더하지 않는다.
QUIET_LEVELS = (
    *("--target-lufs", "-30", "--max-true-peak-dbtp", "-1"),
    *("--output-channel-layout", "stereo", "--loudness-tolerance-lu", "0.5"),
)
CLI = (sys.executable, str(Path(__file__).with_name("concurrent_cli.py")))


@pytest.fixture
def clips(stream_copy_project: StreamCopySyntheticProject, tmp_path: Path) -> tuple[Path, Path]:
    """복사할 수 있는 영상 여섯 개와, 그 영상의 분석 리포트."""
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    for index in range(CLIPS):
        source = stream_copy_project.compatible_hevc if index % 2 else stream_copy_project.compatible_h264
        shutil.copy(source, video_dir / f"clip-{index}{source.suffix}")
    plan = tmp_path / "plan.json"
    _run("ssd", "analyze", video_dir, "--audio-dir", stream_copy_project.audio_dir, "--report", plan)
    return video_dir, plan


def _run(storage: str, *arguments: object) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [*CLI, storage, *map(str, arguments)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return result


def _comparable(stdout: str) -> dict[str, Any]:
    report = json.loads(stdout)
    report.pop("created_at")
    return report  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    "options",
    [(), ("--mode", "mix", *QUIET_LEVELS), ("--mode", "mix", "--mix-profile", "auto", "--dry-run")],
    ids=["replace", "mix", "auto-mix-dry-run"],
)
def test_동시에_렌더한_결과와_출력은_하나씩_렌더할_때와_같다(
    clips: tuple[Path, Path], tmp_path: Path, options: tuple[str, ...]
) -> None:
    video_dir, plan = clips
    output_dir, kept = tmp_path / "output", tmp_path / "one-by-one"
    command = ("process", video_dir, "--analysis-report", plan, "--output-dir", output_dir, *options)

    one_by_one = _run("disk", *command)
    if output_dir.exists():
        output_dir.rename(kept)
    together = _run("ssd", *command)

    assert _comparable(together.stdout) == _comparable(one_by_one.stdout)
    assert together.stderr == one_by_one.stderr
    outputs = {path.name: path.read_bytes() for path in output_dir.glob("*.mp4")}
    assert outputs == {path.name: path.read_bytes() for path in kept.glob("*.mp4")}
    assert len(outputs) == (0 if "--dry-run" in options else CLIPS)


@pytest.mark.parametrize("storage", ["ssd", "disk"])
@pytest.mark.parametrize("target", ["process-group", "python"])
def test_중단하면_렌더_중이던_FFmpeg와_임시_파일을_남기지_않고_끝난_출력은_남긴다(
    clips: tuple[Path, Path], tmp_path: Path, storage: str, target: str
) -> None:
    video_dir, plan = clips
    output_dir, temp_dir, bin_dir = tmp_path / "output", tmp_path / "temp", tmp_path / "bin"
    temp_dir.mkdir()
    bin_dir.mkdir()
    # 첫 영상 말고는 재생 속도로 읽게 해 신호를 받을 때 실제 FFmpeg가 출력을 쓰고 있게 한다.
    ffmpeg = bin_dir / "ffmpeg"
    ffmpeg.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "arguments = sys.argv[1:]\n"
        "if arguments[-1].endswith('.tmp.mp4') and 'clip-0' not in arguments[-1]:\n"
        "    arguments.insert(arguments.index('-i'), '-re')\n"
        f"os.execv({shutil.which('ffmpeg')!r}, ['ffmpeg', *arguments])\n"
    )
    ffmpeg.chmod(0o755)
    command = [
        *CLI,
        storage,
        "process",
        str(video_dir),
        "--analysis-report",
        str(plan),
        "--output-dir",
        str(output_dir),
    ]
    process = subprocess.Popen(
        command,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(temp_dir)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        expected_writing = 4 if storage == "ssd" else 1
        deadline = time.monotonic() + 30
        while not (output_dir / "clip-0.mp4").exists() or len(list(output_dir.glob(".*.tmp.mp4"))) < expected_writing:
            assert process.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.02)
        interrupted_at = time.monotonic()
        if target == "python":
            process.send_signal(signal.SIGINT)
        else:
            os.killpg(process.pid, signal.SIGINT)
        stdout, stderr = process.communicate(timeout=30)
        elapsed = time.monotonic() - interrupted_at
        group = subprocess.run(["ps", "-A", "-o", "pgid=,command="], capture_output=True, text=True, check=True).stdout
    finally:
        process.kill()

    assert process.returncode == -signal.SIGINT
    assert stdout == ""
    assert stderr.rstrip().endswith("KeyboardInterrupt")
    assert "[영상 렌더] 1/6" in stderr
    assert "[영상 렌더] 2/6" not in stderr
    assert elapsed < 3
    assert [line for line in group.splitlines() if line.split()[0] == str(process.pid)] == []
    assert [path.name for path in output_dir.iterdir()] == ["clip-0.mp4"]
    assert list(temp_dir.iterdir()) == []
