"""패키지 버전과 릴리스 태그 일치 계약."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_release_version import main, validate_release_version


def _write_versions(root: Path, *, project: str, package: str) -> None:
    (root / "recordersync").mkdir()
    (root / "uv.lock").write_text(
        f'[[package]]\nname = "other"\nversion = "{project}"\n'
        f'[[package]]\nname = "recordersync"\nversion = "{project}"\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "recordersync"\nversion = "{project}"\n',
        encoding="utf-8",
    )
    (root / "recordersync" / "__init__.py").write_text(
        f'__version__ = "{package}"\n',
        encoding="utf-8",
    )


def test_릴리스_태그는_프로젝트와_패키지_버전이_같으면_통과한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")

    version = validate_release_version(tmp_path, "v0.4.0")

    assert version == "0.4.0"


def test_일반_검사는_태그_없이_잠금_파일까지_검증한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")

    version = validate_release_version(tmp_path, None)

    assert version == "0.4.0"


def test_릴리스는_타입_표기된_패키지_버전도_검증한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    (tmp_path / "recordersync" / "__init__.py").write_text(
        '__version__: str = "0.4.0"\n',
        encoding="utf-8",
    )

    version = validate_release_version(tmp_path, "v0.4.0")

    assert version == "0.4.0"


def test_릴리스_태그는_프로젝트_버전과_다르면_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")

    with pytest.raises(ValueError, match=r"태그 v0\.4\.1.*예상 v0\.4\.0"):
        validate_release_version(tmp_path, "v0.4.1")


def test_릴리스는_프로젝트와_패키지_버전이_다르면_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.3.0")

    with pytest.raises(
        ValueError,
        match=r"pyproject\.toml 0\.4\.0.*recordersync 0\.3\.0",
    ):
        validate_release_version(tmp_path, "v0.4.0")


def test_릴리스는_패키지_버전_선언이_없으면_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    (tmp_path / "recordersync" / "__init__.py").write_text(
        '"""패키지."""\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="__version__ 선언을 찾을 수 없습니다"):
        validate_release_version(tmp_path, "v0.4.0")


def test_잠금_파일의_프로젝트_버전이_다르면_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "recordersync"\nversion = "0.3.0"\n')
    with pytest.raises(ValueError, match=r"uv\.lock"):
        validate_release_version(tmp_path)


@pytest.mark.parametrize(("part", "expected"), [("patch", "1.2.10"), ("minor", "1.3.0"), ("major", "2.0.0")])
def test_미리보기는_쓰기_없이_다음_버전을_계산한다(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], part: str, expected: str
) -> None:
    _write_versions(tmp_path, project="1.2.9", package="1.2.9")
    assert main(["--root", str(tmp_path), "v1.2.9", "--next", part]) == 0
    assert capsys.readouterr().out.strip() == expected
    assert validate_release_version(tmp_path) == "1.2.9"


def test_준비는_세_곳의_프로젝트_버전만_한번_올린다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    args = ["--root", str(tmp_path), "v0.4.0", "--next", "minor", "--prepare", "0.5.0"]
    assert main(args) == 0
    assert validate_release_version(tmp_path, "v0.5.0") == "0.5.0"
    assert 'name = "other"\nversion = "0.4.0"' in (tmp_path / "uv.lock").read_text()
    assert main(args) == 1
    assert validate_release_version(tmp_path) == "0.5.0"


@pytest.mark.parametrize("version", ["", "v0.4.1", "0.4.2", "0.5.0"])
def test_예정과_다른_버전으로_준비하면_변경하지_않는다(tmp_path: Path, version: str) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    assert main(["--root", str(tmp_path), "v0.4.0", "--next", "patch", "--prepare", version]) == 1
    assert validate_release_version(tmp_path) == "0.4.0"


def test_버전_파일이_링크이면_준비_전에_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    lock = tmp_path / "uv.lock"
    target = lock.rename(tmp_path / "external")
    lock.symlink_to(target)
    before = target.read_bytes()
    assert main(["--root", str(tmp_path), "v0.4.0", "--next", "patch", "--prepare", "0.4.1"]) == 1
    assert target.read_bytes() == before
    assert 'version = "0.4.0"' in (tmp_path / "pyproject.toml").read_text()


def test_준비는_타입_표기와_주석을_보존한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    init = tmp_path / "recordersync" / "__init__.py"
    init.write_text('__version__: str = "0.4.0"  # 제품 버전\n')
    assert main(["--root", str(tmp_path), "v0.4.0", "--next", "patch", "--prepare", "0.4.1"]) == 0
    assert init.read_text() == '__version__: str = "0.4.1"  # 제품 버전\n'


def test_패키지_버전을_중복_선언하면_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    (tmp_path / "recordersync" / "__init__.py").write_text('__version__ = "0.4.0"\n__version__ = "0.3.0"\n')
    with pytest.raises(ValueError, match="__version__"):
        validate_release_version(tmp_path, "v0.4.0")


def test_주석만_바뀌는_버전_치환은_쓰기_전에_거부한다(tmp_path: Path) -> None:
    _write_versions(tmp_path, project="0.4.0", package="0.4.0")
    project = tmp_path / "pyproject.toml"
    project.write_text("""[project]
name = "recordersync"
version = '0.4.0'  # version = "0.4.0"
""")
    files = [project, tmp_path / "uv.lock", tmp_path / "recordersync" / "__init__.py"]
    before = [path.read_bytes() for path in files]
    assert main(["--root", str(tmp_path), "v0.4.0", "--next", "patch", "--prepare", "0.4.1"]) == 1
    assert [path.read_bytes() for path in files] == before
