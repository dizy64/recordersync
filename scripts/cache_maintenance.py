"""GitHub Actions에서 종료된 PR과 main의 이전 캐시를 정리한다."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import TypedDict

MAIN = "refs/heads/main"
# setup-uv를 갱신할 때 cache/restore-cache.ts의 CACHE_VERSION과 대조한다.
ACTIVE_PREFIX = "setup-uv-2-"


class Cache(TypedDict):
    id: int
    ref: str
    key: str
    last_accessed_at: str
    created_at: str
    size_in_bytes: int


def _gh(endpoint: str, *args: str) -> str:
    return subprocess.run(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}", *args],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=60,
    ).stdout


def _list_caches() -> list[Cache]:
    pages = json.loads(_gh("actions/caches?per_page=100&sort=created_at&direction=asc", "--paginate", "--slurp"))
    caches: list[Cache] = [cache for page in pages for cache in page["actions_caches"]]
    # 페이지를 넘기는 동안 목록이 달라지면 보호할 최신 항목을 잘못 고를 수 있다.
    if not pages or any(page["total_count"] != len(caches) for page in pages):
        raise ValueError("캐시 목록과 전체 개수가 일치하지 않습니다")
    seen: set[int] = set()
    for cache in caches:
        cache_id = cache["id"]
        if type(cache_id) is not int or cache_id < 1 or cache_id in seen:
            raise ValueError("캐시 ID가 올바르지 않거나 중복되었습니다")
        seen.add(cache_id)
    return caches


def _closed_prs(caches: list[Cache]) -> set[int]:
    pages = json.loads(_gh("pulls?state=open&per_page=100", "--paginate", "--slurp"))
    if not pages:
        raise ValueError("열린 PR 목록을 확인할 수 없습니다")
    open_prs = {pr["number"] for page in pages for pr in page}
    cached_prs = {
        int(match[1]) for cache in caches if (match := re.fullmatch(r"refs/pull/([0-9]+)/merge", cache["ref"]))
    }
    closed: set[int] = set()
    for number in sorted(cached_prs - open_prs):
        pr = json.loads(_gh(f"pulls/{number}"))
        if pr["number"] != number or pr["state"] not in {"open", "closed"}:
            raise ValueError(f"PR #{number}의 상태를 확인할 수 없습니다")
        if pr["state"] == "closed":
            closed.add(number)
    return closed


def _recency(cache: Cache) -> tuple[datetime, datetime, int]:
    return datetime.fromisoformat(cache["last_accessed_at"]), datetime.fromisoformat(cache["created_at"]), cache["id"]


def caches_to_delete(caches: list[Cache], closed_prs: set[int]) -> list[Cache]:
    # 의존성 변경을 되돌리면 먼저 생성한 캐시가 현재 CI에서 다시 쓰일 수 있다.
    active = (cache for cache in caches if cache["ref"] == MAIN and cache["key"].startswith(ACTIVE_PREFIX))
    latest = max(active, key=_recency, default=None)
    closed_refs = {f"refs/pull/{number}/merge" for number in closed_prs}
    return [cache for cache in caches if cache["ref"] in closed_refs or (cache["ref"] == MAIN and cache != latest)]


def main() -> None:
    summary = Path(os.environ["GITHUB_STEP_SUMMARY"])
    caches = _list_caches()
    # 모든 조회가 성공한 뒤에만 ID 단위로 삭제한다. 같은 키를 여러 브랜치가 사용할 수 있다.
    targets = caches_to_delete(caches, _closed_prs(caches))
    kept_bytes = sum(cache["size_in_bytes"] for cache in caches) - sum(cache["size_in_bytes"] for cache in targets)
    with summary.open("a", encoding="utf-8") as output:
        print("### GitHub Actions 캐시 정리\n", file=output)
        print(f"- 유지 {len(caches) - len(targets)}개 ({kept_bytes / 2**20:.2f} MiB)", file=output)
        deleted = 0
        try:
            for cache in targets:
                _gh(f"actions/caches/{cache['id']}", "--method", "DELETE", "--silent")
                deleted += 1
        finally:
            removed = sum(cache["size_in_bytes"] for cache in targets[:deleted])
            print(f"- 삭제 {deleted}개 ({removed / 2**20:.2f} MiB)", file=output)
            if deleted < len(targets):
                print(f"- 삭제 미확인 {len(targets) - deleted}개", file=output)


if __name__ == "__main__":
    main()
