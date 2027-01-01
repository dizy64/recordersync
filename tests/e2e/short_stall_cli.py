"""멈춘 FFmpeg를 끝내는 기준 시간을 10분에서 5초로 줄여 CLI를 실행하는 E2E 진입점. 인자는 concurrent_cli.py와 같다."""

from __future__ import annotations

import runpy
from dataclasses import replace
from pathlib import Path

from recordersync import decoding

if __name__ == "__main__":
    decoding._STALL_POLICY = replace(decoding._STALL_POLICY, limit_seconds=5.0)
    runpy.run_path(str(Path(__file__).with_name("concurrent_cli.py")), run_name="__main__")
