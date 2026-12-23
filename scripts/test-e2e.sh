#!/usr/bin/env bash

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
command -v ffmpeg >/dev/null || { echo "ffmpeg가 필요합니다." >&2; exit 1; }
command -v ffprobe >/dev/null || { echo "ffprobe가 필요합니다." >&2; exit 1; }
# worksteal은 이웃한 테스트를 같은 프로세스에 모아 모듈 단위로 만든 합성 원본을 다시 쓴다.
uv run pytest tests/e2e -v --tb=short -n auto --maxprocesses=8 --dist worksteal
