"""단위 테스트 공통 설정."""

from __future__ import annotations

import pytest

from recordersync import decoding, render


@pytest.fixture(autouse=True)
def _no_solid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """실행하는 컴퓨터의 저장 장치를 조회하지 않고, 따로 정하지 않은 테스트는 파일을 하나씩 순서대로 읽게 한다."""
    monkeypatch.setattr(decoding, "_is_solid_state", lambda device: False)


@pytest.fixture(autouse=True)
def _recent_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """실행하는 컴퓨터의 FFmpeg를 조회하지 않고, 따로 정하지 않은 테스트는 멈추는 결함이 고쳐진 버전으로 본다."""
    monkeypatch.setattr(render, "_ffmpeg_version", lambda ffmpeg_path: "ffmpeg version 9.1 Copyright")
