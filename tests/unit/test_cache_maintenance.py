"""CI 캐시의 유지·삭제 조건과 워크플로 설정을 검증한다."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock

import pytest

from scripts.cache_maintenance import Cache, main, main_caches_to_delete

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
MAIN = "refs/heads/main"
CURRENT = "setup-uv-2-current"


def _cache(cache_id: int, ref: str = MAIN, *, key: str = CURRENT, accessed: int = 3, created: int = 1) -> Cache:
    return Cache(
        id=cache_id,
        ref=ref,
        key=key,
        last_accessed_at=f"2026-01-0{accessed}T00:00:00Z",
        created_at=f"2026-01-0{created}T00:00:00Z",
        size_in_bytes=cache_id * 524288,
    )


def test_main은_복귀한_구버전과_그보다_늦게_생성된_캐시를_함께_보호한다() -> None:
    restored = _cache(1, key="setup-uv-2-restored", accessed=5)
    newer = _cache(2, created=2, accessed=4)
    assert main_caches_to_delete([newer, restored], restored["key"]) == []


def test_main의_다른_키는_보호_캐시와_동시에_생성되면_정리하고_이후에_생성되면_보존한다() -> None:
    restored = _cache(1, created=2)
    simultaneous = _cache(2, key="setup-uv-2-other")
    simultaneous["created_at"] = "2026-01-02T09:00:00+09:00"
    newer = _cache(3, key="setup-uv-2-new", accessed=4)
    newer["created_at"] = "2026-01-02T00:00:00.000001Z"
    assert main_caches_to_delete([newer, restored, simultaneous], CURRENT) == [simultaneous]


def test_main은_접근_시각이_같으면_생성_시각과_번호순으로_최신_하나만_보호한다() -> None:
    oldest, previous, latest = _cache(9), _cache(2, created=2), _cache(3, created=2)
    previous["last_accessed_at"] = "2026-01-03T09:00:00+09:00"
    assert main_caches_to_delete([latest, previous, oldest], CURRENT) == [previous, oldest]


def test_main의_비활성_키는_최근에_쓰였어도_정리한다() -> None:
    legacy = _cache(1, key="setup-uv-1-old", accessed=6)
    assert main_caches_to_delete([legacy, _cache(2)], CURRENT) == [legacy]


def test_복원한_키의_마지막_접근_항목과_그보다_늦게_생성된_같은_키도_보호한다() -> None:
    newer = _cache(1, created=2, accessed=3)
    restored = _cache(2, created=1, accessed=4)
    unrelated = _cache(3, key="setup-uv-2-new", accessed=5)
    assert main_caches_to_delete([newer, restored, unrelated], CURRENT) == [unrelated]


def test_main의_uv_외_캐시는_건드리지_않는다() -> None:
    assert main_caches_to_delete([_cache(1, key="build"), _cache(2)], CURRENT) == []


@pytest.fixture
def summary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    target = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/recordersync")
    monkeypatch.setenv("PROTECTED_CACHE_KEY", CURRENT)
    return target


def _response(payload: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(payload))


def _mock_gh(monkeypatch: pytest.MonkeyPatch, *responses: object) -> Mock:
    gh = Mock(side_effect=responses)
    monkeypatch.setattr(subprocess, "run", gh)
    return gh


def test_다른_브랜치와_태그_및_종료_PR의_merge_외_참조는_건드리지_않는다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    refs = ["refs/heads/release/next", "refs/tags/v1", "refs/pull/7/head", "refs/pull/7/merge/extra"]
    caches = [_cache(i, ref) for i, ref in enumerate(refs, 1)] + [_cache(5), _cache(6, "refs/pull/7/merge")]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": len(caches), "actions_caches": caches}]),
        _response([[]]),
        _response({"number": 7, "state": "closed"}),
        _response(None),
    )
    main([])
    assert [call.args[0][2] for call in gh.call_args_list if "DELETE" in call.args[0]] == [
        "repos/example/recordersync/actions/caches/6"
    ]


def test_모든_페이지를_확인하고_종료된_PR의_캐시만_번호로_삭제한다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    closed = "refs/pull/7/merge"
    pages = [
        {"total_count": 5, "actions_caches": [_cache(1, closed), _cache(2, "refs/pull/8/merge"), _cache(5)]},
        {"total_count": 5, "actions_caches": [_cache(3, closed, key="legacy"), _cache(4, "refs/pull/9/merge")]},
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
    main([])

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
    caches = [_cache(1, key="setup-uv-1-old"), _cache(2), _cache(3, "refs/heads/release/next")]
    _mock_gh(
        monkeypatch,
        _response([{"total_count": len(caches), "actions_caches": caches}]),
        _response([[]]),
        _response(None),
    )
    main([])
    result = summary.read_text(encoding="utf-8")
    assert "유지 2개 (2.50 MiB)" in result
    assert "삭제 1개 (0.50 MiB)" in result


def test_삭제_도중_실패하면_중단하고_성공한_건만_삭제로_기록한다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    caches = [_cache(i, key="setup-uv-1-old") for i in (1, 2, 3)] + [_cache(4)]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": len(caches), "actions_caches": caches}]),
        _response([[]]),
        _response(None),
        subprocess.CalledProcessError(1, ["gh"]),
    )
    with pytest.raises(subprocess.CalledProcessError):
        main([])
    assert gh.call_count == 4
    result = summary.read_text(encoding="utf-8")
    assert "삭제 1개 (0.50 MiB)" in result
    assert "삭제 미확인 2개" in result


def test_마지막_PR_조회가_실패하면_앞서_확인한_종료_PR과_main도_삭제하지_않는다(
    monkeypatch: pytest.MonkeyPatch, summary: Path
) -> None:
    caches = [
        _cache(1, key="setup-uv-1-old"),
        _cache(2, "refs/pull/7/merge"),
        _cache(3, "refs/pull/8/merge"),
        _cache(4),
    ]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": len(caches), "actions_caches": caches}]),
        _response([[]]),
        _response({"number": 7, "state": "closed"}),
        subprocess.CalledProcessError(1, ["gh"]),
    )
    with pytest.raises(subprocess.CalledProcessError):
        main([])
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)


@pytest.mark.parametrize("count", [1, 2])
def test_캐시_목록에_누락이나_중복이_있으면_삭제하지_않는다(
    monkeypatch: pytest.MonkeyPatch, summary: Path, count: int
) -> None:
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": 2, "actions_caches": [_cache(1)] * count}]),
        _response([[]]),
    )
    with pytest.raises(ValueError, match=r"일치하지 않습니다|중복되었습니다"):
        main([])
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)


@pytest.mark.parametrize("key", [None, "", "setup-uv-2-missing", "setup-uv-2-pr", "build"])
def test_main에_보호할_uv_키가_없으면_어떤_캐시도_삭제하지_않는다(
    monkeypatch: pytest.MonkeyPatch, summary: Path, key: str | None
) -> None:
    if key is None:
        monkeypatch.delenv("PROTECTED_CACHE_KEY")
    else:
        monkeypatch.setenv("PROTECTED_CACHE_KEY", key)
    caches = [_cache(1), _cache(2, "refs/pull/7/merge", key="setup-uv-2-pr"), _cache(3, key="build")]
    gh = _mock_gh(monkeypatch, _response([{"total_count": len(caches), "actions_caches": caches}]))
    with pytest.raises(ValueError, match="PROTECTED_CACHE_KEY"):
        main([])
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)
    assert all("actions/caches?" in call.args[0][2] for call in gh.call_args_list)


@pytest.mark.parametrize("field", ["last_accessed_at", "created_at"])
@pytest.mark.parametrize("value", [None, "invalid", "2026-01-03T00:00:00"])
def test_보존할_다른_브랜치에도_잘못된_시각이_있으면_삭제_전에_중단한다(
    monkeypatch: pytest.MonkeyPatch, summary: Path, field: str, value: str | None
) -> None:
    bad = dict(_cache(3, "refs/heads/release/next"))
    if value is None:
        del bad[field]
    else:
        bad[field] = value
    caches = [_cache(1), _cache(2, key="setup-uv-1-old"), bad]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": len(caches), "actions_caches": caches}]),
        _response([[]]),
        _response(None),
    )
    with pytest.raises(ValueError, match="시각"):
        main([])
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)


@pytest.mark.parametrize("key", [None, CURRENT])
def test_dry_run은_요약_파일_없이_종료_PR과_main의_삭제_대상만_출력한다(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], key: str | None
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/recordersync")
    if key is None:
        monkeypatch.delenv("PROTECTED_CACHE_KEY", raising=False)
    else:
        monkeypatch.setenv("PROTECTED_CACHE_KEY", key)
    caches = [_cache(1), _cache(2, key="setup-uv-1-old"), _cache(3, "refs/pull/7/merge")]
    gh = _mock_gh(
        monkeypatch,
        _response([{"total_count": len(caches), "actions_caches": caches}]),
        _response([[]]),
        _response({"number": 7, "state": "closed"}),
    )
    main(["--dry-run"])
    assert all("DELETE" not in call.args[0] for call in gh.call_args_list)
    assert f"삭제 예정 {1 if key is None else 2}개" in capsys.readouterr().out


# 이 저장소에서 쓰는 들여쓰기 블록만 읽는다. 워크플로 문법은 actionlint로 검증한다.
USES = re.compile(r"^ *(?:- +)?uses: *([^ #\n]+)", re.MULTILINE)


def _blocks(text: str) -> dict[str, str]:
    blocks = re.findall(r"^([\w-]+): *(?:\| *)?(?:#.*)?\n((?: .*\n|\n)+)", text, re.MULTILINE)
    return {key: dedent(body) for key, body in blocks}


def _settings(block: str) -> dict[str, str]:
    settings = {}
    for line in block.splitlines():
        if entry := line.partition("#")[0].strip():
            key, value = entry.split(":", 1)
            settings[key.strip()] = value.strip().strip("'\"")
    return settings


def _jobs(filename: str) -> dict[str, str]:
    workflow = (WORKFLOWS / filename).read_text(encoding="utf-8")
    return _blocks(_blocks(workflow)["jobs"])


def _steps(job: str) -> list[str]:
    steps = re.findall(r"^- (.*\n(?: .*\n|\n)*)", _blocks(job)["steps"], re.MULTILINE)
    return [dedent("  " + step) for step in steps]


def _action(job: str, name: str) -> tuple[str, dict[str, str]]:
    (match,) = [
        (action, _settings(_blocks(step)["with"]))
        for step in _steps(job)
        for action in USES.findall(step)
        if action.startswith(f"{name}@")
    ]
    return match


@pytest.mark.parametrize("filename", ["ci.yml", "cache-maintenance.yml"])
def test_모든_액션은_커밋_SHA로_고정한다(filename: str) -> None:
    actions = USES.findall((WORKFLOWS / filename).read_text(encoding="utf-8"))
    assert actions
    for action in actions:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action)


def test_복원은_읽기만_허용하고_정리는_복원에_의존하며_checkout만_사용한다() -> None:
    jobs = _jobs("cache-maintenance.yml")
    keep, purge = jobs["keep-alive"], jobs["purge"]
    assert _settings(_blocks(keep)["permissions"]) == {"contents": "read"}
    assert not re.search(r"^ *(?:- +)?continue-on-error: +true\b", keep, re.MULTILINE)
    assert re.search(r"^needs: +keep-alive *(?:#.*)?$", purge, re.MULTILINE)
    assert _settings(_blocks(purge)["permissions"]) == {"contents": "read", "actions": "write", "pull-requests": "read"}
    assert [action.split("@")[0] for action in USES.findall(purge)] == ["actions/checkout"]
    for job in (keep, purge):
        _, checkout = _action(job, "actions/checkout")
        assert checkout["persist-credentials"] == "false"


def test_유지_작업은_CI의_각_잡과_같은_setup_uv_설정으로_복원만_한다() -> None:
    action, inputs = _action(_jobs("cache-maintenance.yml")["keep-alive"], "astral-sh/setup-uv")
    assert inputs.pop("save-cache") == "false"
    assert inputs["enable-cache"] == "true"
    ci = _jobs("ci.yml")
    assert ci
    for name, job in ci.items():
        assert _action(job, "astral-sh/setup-uv") == (action, inputs), name


@pytest.mark.parametrize(("hit", "key"), [("true", CURRENT), ("false", CURRENT), ("", CURRENT), ("true", "")])
def test_워크플로에서_복원_적중만_성공하고_나머지는_CI_재실행을_안내한다(tmp_path: Path, hit: str, key: str) -> None:
    summary = tmp_path / "summary.md"
    keep = _jobs("cache-maintenance.yml")["keep-alive"]
    (check,) = [_blocks(step)["run"] for step in _steps(keep) if "CACHE_HIT" in step]
    result = subprocess.run(
        ["bash", "-e", "-c", check],
        env={"GITHUB_STEP_SUMMARY": str(summary), "CACHE_HIT": hit, "CACHE_KEY": key},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    report = summary.read_text(encoding="utf-8")
    assert (key or "확인 불가") in report
    if hit == "true" and key:
        assert result.returncode == 0
        assert "::error::" not in result.stdout
        assert "true" in report
    else:
        assert result.returncode == 1
        assert "::error::" in result.stdout
        for message in (result.stdout, report):
            assert "main" in message and "CI" in message and "다시 실행" in message
