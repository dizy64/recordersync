"""저장 장치를 조회하지 않고 CLI를 실행하는 E2E 진입점. 첫 인자가 `ssd`이면 여러 영상을 동시에 렌더한다."""

from __future__ import annotations

import os
import sys

from recordersync import decoding
from recordersync.cli import main

if __name__ == "__main__":
    storage = sys.argv.pop(1)
    decoding._is_solid_state = lambda device: storage == "ssd"
    os.cpu_count = lambda: 8
    raise SystemExit(main())
