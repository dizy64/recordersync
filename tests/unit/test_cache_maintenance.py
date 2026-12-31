"""CI 캐시의 유지·삭제 조건과 워크플로 설정을 검증한다."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.cache_maintenance import Cache, caches_to_delete, main

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
MAIN = "refs/heads/main"


def _cache(
    cache_id: int, ref: str = MAIN, *, key: str = "setup-uv-2-current", accessed: int = 3, created: int = 1
) -> Cache:
    return Cache(
        id=cache_id,
        ref=ref,
        key=key,
        last_accessed_at=f"2026-01-0{accessed}T00:00:00Z",
        created_at=f"2026-01-0{created}T00:00:00Z",
        size_in_bytes=cache_id * 524288,
    )


def test_main은_복귀한_구버전이_더_최근에_쓰였으면_보호한다() -> None:
    restored = _cache(1, key="setup-uv-2-restored", accessed=5)
    newer = _cache(2, created=2, accessed=4)
    assert caches_to_delete([newer, restored], set()) == [newer]


def test_main은_접근_시각이_같으면_생성_시각과_번호순으로_최신_하나만_보호한다() -> None:
    oldest, previous, latest = _cache(9), _cache(2, created=2), _cache(3, created=2)
    assert caches_to_delete([latest, previous, oldest], set()) == [previous, oldest]


def test_main의_비활성_키는_최근에_쓰였어도_정리한다() -> None:
    legacy = _cache(1, key="setup-uv-1-old", accessed=6)
    assert caches_to_delete([legacy, _cache(2)], set()) == [legacy]
    assert caches_to_delete([legacy], set()) == [legacy]


def test_다른_브랜치와_태그_및_PR의_merge_외_참조는_건드리지_않는다() -> None:
    refs = ["refs/heads/release/next", "refs/tags/v1", "refs/pull/7/head", "refs/pull/7/merge/extra"]
    assert caches_to_delete([_cache(i, ref, key="legacy") for i, ref in enumerate(refs, 1)], {7}) == []


@pytest.fixture
def summary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    target = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/recordersync")
    return target


def _response(payload: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(payload))


def _mock_gh(monkeypatch: pytest.MonkeyPatch, *responses: object) -> Mock:
    gh = Mock(side_effect=responses)
    monkeypatch.setattr(subprocess, "run", gh)
    return gh


def test_모든_페이지를_확인하고_종료된_PR의_캐시만_번호로_삭제한다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    closed = "refs/pull/7/merge"
    pages = [
        {"total_count": 4, "actions_caches": [_cache(1, closed), _cache(2, "refs/pull/8/merge")]},
        {"total_count": 4, "actions_caches": [_cache(3, closed, key="legacy"), _cache(4, "refs/pull/9/merge")]},
    ]
    gh = _mock_gh(
        monkeypatch,
        _response(pages),
        _response([[{"number": 6}], [{"number": 8}]]),
        _response({"number": 7, "state": "closed"}),
        _response({"number": 9, "state": "open"}),
        _response(None),
        _response(None),
    )
    main()

    commands = [call.args[0] for call in gh.call_args_list]
    for command in commands[:2]:
        assert "--paginate" in command and "--slurp" in command
    assert "actions/caches?" in " ".join(commands[0])
    assert "pulls?state=open" in " ".join(commands[1])
    assert [cmd[2] for cmd in commands[2:4]] == [
        "repos/example/recordersync/pulls/7",
        "repos/example/recordersync/pulls/9",
    ]
    assert [cmd[2] for cmd in commands if "DELETE" in cmd] == [
        "repos/example/recordersync/actions/caches/1",
        "repos/example/recordersync/actions/caches/3",
    ]
    assert all(call.kwargs["check"] for call in gh.call_args_list)


def test_정리_요약은_각각_유지하고_삭제한_개수와_용량을_기록한다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    caches = [_cache(1, key="legacy"), _cache(2), _cache(3, "refs/heads/release/next")]
    _mock_gh(monkeypatch, _response([{"total_count": 3, "actions_caches": caches}]), _response([[]]), _response(None))
    main()
    result = summary.read_text(encoding="utf-8")
    assert "유지 2개 (2.50 MiB)" in result
    assert "삭제 1개 (0.50 MiB)" in result


def test_삭제_도중_실패하면_중단하고_성공한_건만_삭제로_기록한다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    caches = [_cache(i, key="legacy") for i in (1, 2, 3)]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": 3, "actions_caches": caches}]),
        _response([[]]),
        _response(None),
        subprocess.CalledProcessError(1, ["gh"]),
    )
    with pytest.raises(subprocess.CalledProcessError):
        main()
    assert gh.call_count == 4
    result = summary.read_text(encoding="utf-8")
    assert "삭제 1개 (0.50 MiB)" in result
    assert "삭제 미확인 2개" in result


def test_마지막_PR_조회가_실패하면_앞서_확인한_종료_PR과_main도_삭제하지_않는다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    caches = [_cache(1, key="old"), _cache(2, "refs/pull/7/merge"), _cache(3, "refs/pull/8/merge")]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": 3, "actions_caches": caches}]),
        _response([[]]),
        _response({"number": 7, "state": "closed"}),
        subprocess.CalledProcessError(1, ["gh"]),
    )
    with pytest.raises(subprocess.CalledProcessError):
        main()
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)


@pytest.mark.parametrize("count", [1, 2])
def test_캐시_목록에_누락이나_중복이_있으면_삭제하지_않는다(
    monkeypatch: pytest.MonkeyPatch, summary: Path, count: int
) -> None:
    gh = _mock_gh(monkeypatch, _response([{"total_count": 2, "actions_caches": [_cache(1, key="old")] * count}]))
    with pytest.raises(ValueError, match="캐시"):
        main()
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)


def test_유지_작업은_CI와_같은_액션과_설정으로_복원만_한다() -> None:
    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    maintenance = (WORKFLOWS / "cache-maintenance.yml").read_text(encoding="utf-8")
    uses = r"(?m)^ +(?:- )?uses: (\S+)"
    actions = set(re.findall(uses, maintenance))
    assert all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", action) for action in actions)
    for name in ("actions/checkout", "astral-sh/setup-uv"):
        expected = {action for action in re.findall(uses, ci) if action.startswith(f"{name}@")}
        assert len(expected) == 1
        assert {action for action in actions if action.startswith(f"{name}@")} == expected

    setup = r"uses: astral-sh/setup-uv@\S+.*\n        with:\n((?:          .+\n)+)"
    inputs = '          enable-cache: true\n          python-version: "3.14"\n'
    assert re.findall(setup, ci) == [inputs] * ci.count("uses: astral-sh/setup-uv@")
    assert re.findall(setup, maintenance) == [inputs + "          save-cache: false\n"]
    assert set(re.findall(r"runs-on: (\S+)", ci + maintenance)) == {"ubuntu-latest"}
