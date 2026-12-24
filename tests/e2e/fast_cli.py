"""libx265의 압축 효율 탐색만 줄여 CLI를 실행하는 E2E 진입점.

``python -m recordersync``와 같은 ``main()``을 부르고 코덱·비트레이트·픽셀 포맷·색 태그는 배포 명령을 그대로 쓴다.
"""

from __future__ import annotations

from typing import Any

from recordersync.cli import main
from recordersync.render import FFmpegCommandBuilder

_build = FFmpegCommandBuilder.build


def _build_ultrafast(self: FFmpegCommandBuilder, *args: Any, **kwargs: Any) -> list[str]:
    command = _build(self, *args, **kwargs)
    if "-preset" in command:
        command[command.index("-preset") + 1] = "ultrafast"
    return command


if __name__ == "__main__":
    FFmpegCommandBuilder.build = _build_ultrafast
    raise SystemExit(main())
