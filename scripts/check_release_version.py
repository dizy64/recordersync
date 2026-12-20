#!/usr/bin/env python3
"""릴리스 버전 일치를 검사하고 다음 릴리스의 버전을 준비한다."""

from __future__ import annotations

import argparse
import ast
import re
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path


def _project_version(data: bytes) -> str:
    document = tomllib.loads(data.decode("utf-8"))
    version = document.get("project", {}).get("version")
    if not isinstance(version, str) or not version:
        raise ValueError("pyproject.toml의 project.version을 찾을 수 없습니다")
    return version


def _validate_lock(data: bytes, project_version: str) -> None:
    packages = tomllib.loads(data.decode("utf-8")).get("package", [])
    versions = [package.get("version") for package in packages if package.get("name") == "recordersync"]
    if versions != [project_version]:
        raise ValueError("uv.lock에 일치하는 recordersync 버전이 하나만 있어야 합니다")


def _package_version(root: Path) -> ast.Constant:
    source = (root / "recordersync" / "__init__.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    assignments = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.Name) and node.id == "__version__" and isinstance(node.ctx, ast.Store)
    ]
    if len(assignments) > 1:
        raise ValueError("recordersync/__init__.py에 __version__ 선언이 여러 개 있습니다")
    for statement in module.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            value = statement.value
        elif isinstance(statement, ast.AnnAssign):
            target = statement.target
            value = statement.value
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and target.id == "__version__"
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            return value
    raise ValueError("recordersync/__init__.py에서 __version__ 선언을 찾을 수 없습니다")


def validate_release_version(root: Path, tag: str | None = None) -> str:
    """프로젝트·패키지와 선택적으로 태그 버전이 같으면 버전을 반환한다."""

    for name in ("pyproject.toml", "recordersync", "recordersync/__init__.py", "uv.lock"):
        if (root / name).is_symlink():
            raise ValueError(f"버전 파일 경로에 심볼릭 링크를 사용할 수 없습니다: {name}")

    project_version = _project_version((root / "pyproject.toml").read_bytes())
    package_version = _package_version(root).value
    if project_version != package_version:
        raise ValueError(f"버전 불일치: pyproject.toml {project_version}, recordersync {package_version}")

    _validate_lock((root / "uv.lock").read_bytes(), project_version)
    if tag is not None:
        expected_tag = f"v{project_version}"
        if tag != expected_tag:
            raise ValueError(f"릴리스 태그 {tag}가 예상 {expected_tag}와 다릅니다")
    return project_version


def _next_version(current: str, part: str) -> str:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", current):
        raise ValueError("릴리스 버전은 X.Y.Z 형식이어야 합니다")
    major, minor, patch = map(int, current.split("."))
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _prepare(root: Path, current: str, version: str) -> None:
    # 세 파일의 기존 선언을 모두 확인한 뒤 프로젝트 버전만 교체한다.
    init = root / "recordersync/__init__.py"
    literal = _package_version(root)
    lines = init.read_bytes().splitlines(keepends=True)
    if literal.lineno != literal.end_lineno or literal.end_col_offset is None:
        raise ValueError("__version__ 값은 한 줄에 선언해야 합니다")
    line = lines[literal.lineno - 1]
    lines[literal.lineno - 1] = line[: literal.col_offset] + f'"{version}"'.encode() + line[literal.end_col_offset :]
    updates = {init: b"".join(lines)}
    for name, field in (
        ("pyproject.toml", "version"),
        ("uv.lock", 'name = "recordersync"\nversion'),
    ):
        path = root / name
        data = path.read_bytes()
        old = f'{field} = "{current}"'.encode()
        if data.count(old) != 1:
            raise ValueError(f"기존 버전 선언을 특정할 수 없습니다: {name}")
        updates[path] = data.replace(old, f'{field} = "{version}"'.encode())
    # 주석이나 다른 설정의 문자열만 바뀐 경우 원본 세 파일을 그대로 둔다.
    if _project_version(updates[root / "pyproject.toml"]) != version:
        raise ValueError("pyproject.toml의 project.version이 변경되지 않았습니다")
    _validate_lock(updates[root / "uv.lock"], version)
    for path, content in updates.items():
        path.write_bytes(content)
    validate_release_version(root, f"v{version}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="릴리스 태그와 패키지 버전의 일치 여부를 검사합니다.")
    parser.add_argument("tag", nargs="?", help="검사할 Git 태그(예: v0.4.0)")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="저장소 루트(기본: 이 스크립트의 저장소)",
    )
    parser.add_argument("--next", choices=("major", "minor", "patch"), help="다음 버전만 출력")
    parser.add_argument("--prepare", metavar="X.Y.Z", help="예상 버전과 일치하면 세 파일에 반영")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = args.root.resolve()
        version = validate_release_version(root, args.tag)
        if args.prepare is not None and not (args.tag and args.next):
            raise ValueError("--prepare에는 현재 태그와 --next가 필요합니다")
        if args.next:
            candidate = _next_version(version, args.next)
            if args.prepare is not None:
                if candidate != args.prepare:
                    raise ValueError(f"preview에서 확인한 버전 {candidate}을 입력하세요")
                _prepare(root, version, candidate)
            print(candidate)
            return 0
    except (OSError, SyntaxError, tomllib.TOMLDecodeError, ValueError) as error:
        print(f"릴리스 버전 검사 실패: {error}", file=sys.stderr)
        return 1
    tag_summary = f"태그 {args.tag}, " if args.tag is not None else ""
    print(f"릴리스 버전 검사 통과: {tag_summary}패키지 {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
