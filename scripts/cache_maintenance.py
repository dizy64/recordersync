"""GitHub Actions에서 종료된 PR과 main의 이전 캐시를 정리한다."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import TypedDict

MAIN = "refs/heads/main"
UV_PREFIX = "setup-uv-"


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
        # 보호할 키와 무관한 항목도 삭제를 시작하기 전에 모두 검증한다.
        _recency(cache)
    return caches


def _closed_pr_caches(caches: list[Cache]) -> list[Cache]:
    pages = json.loads(_gh("pulls?state=open&per_page=100", "--paginate", "--slurp"))
    if not pages:
        raise ValueError("열린 PR 목록을 확인할 수 없습니다")
    open_prs = {pr["number"] for page in pages for pr in page}
    cached_prs = {
        int(match[1]) for cache in caches if (match := re.fullmatch(r"refs/pull/([0-9]+)/merge", cache["ref"]))
    }
    closed_refs: set[str] = set()
    for number in sorted(cached_prs - open_prs):
        pr = json.loads(_gh(f"pulls/{number}"))
        if pr["number"] != number or pr["state"] not in {"open", "closed"}:
            raise ValueError(f"PR #{number}의 상태를 확인할 수 없습니다")
        if pr["state"] == "closed":
            closed_refs.add(f"refs/pull/{number}/merge")
    return [cache for cache in caches if cache["ref"] in closed_refs]


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("캐시 시각이 누락되었거나 문자열이 아닙니다")
    # macOS 기본 Python 3.9에서도 GitHub의 UTC 표기를 읽을 수 있게 한다.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("캐시 시각을 해석할 수 없습니다") from error
    if parsed.tzinfo is None:
        raise ValueError("캐시 시각에 시간대가 없습니다")
    return parsed


def _recency(cache: Cache) -> tuple[datetime, datetime, int]:
    return _timestamp(cache.get("last_accessed_at")), _timestamp(cache.get("created_at")), cache["id"]


def main_caches_to_delete(caches: list[Cache], protected_cache_key: str) -> list[Cache]:
    uv_caches = [cache for cache in caches if cache["ref"] == MAIN and cache["key"].startswith(UV_PREFIX)]
    matches = (cache for cache in uv_caches if cache["key"] == protected_cache_key)
    protected = max(matches, key=_recency, default=None)
    if protected is None:
        raise ValueError("main의 uv 캐시에서 PROTECTED_CACHE_KEY와 일치하는 키를 찾을 수 없습니다")
    # 복원과 목록 조회 사이에 main CI가 다른 키로 새 캐시를 저장할 수 있다.
    protected_created_at = _timestamp(protected["created_at"])
    return [
        cache
        for cache in uv_caches
        if cache["id"] != protected["id"] and _timestamp(cache["created_at"]) <= protected_created_at
    ]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="삭제 없이 정리할 캐시 수와 용량만 출력합니다")
    args = parser.parse_args(argv)
    key = os.environ.get("PROTECTED_CACHE_KEY")
    if key == "" or (key is None and not args.dry_run):
        raise ValueError("삭제하려면 복원한 uv 캐시 키를 PROTECTED_CACHE_KEY로 지정해야 합니다")
    caches = _list_caches()
    # 모든 조회가 성공한 뒤에만 ID 단위로 삭제한다. 같은 키를 여러 브랜치가 사용할 수 있다.
    targets = main_caches_to_delete(caches, key) if key is not None else []
    targets.extend(_closed_pr_caches(caches))
    target_bytes = sum(cache["size_in_bytes"] for cache in targets)
    kept_bytes = sum(cache["size_in_bytes"] for cache in caches) - target_bytes
    if args.dry_run:
        if key is None:
            print("PROTECTED_CACHE_KEY가 없어 main 캐시는 모두 유지합니다.")
        print(f"유지 {len(caches) - len(targets)}개 ({kept_bytes / 2**20:.2f} MiB)")
        print(f"삭제 예정 {len(targets)}개 ({target_bytes / 2**20:.2f} MiB)")
        return
    summary = Path(os.environ["GITHUB_STEP_SUMMARY"])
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
