"""디코딩하는 도중 볼륨이 분리됐다 다시 연결되는 경우. 디스크 이미지를 쓰므로 macOS에서만 실행한다."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from recordersync.api import discover_sessions, match_videos
from recordersync.media import FFmpegTools, MediaError
from recordersync.models import MatchStatus

from .conftest import DiskImageVolume, run_command

pytestmark = pytest.mark.e2e


def _slow_tools(root: Path, volume: DiskImageVolume) -> FFmpegTools:
    """볼륨의 파일만 재생 속도로 천천히 읽는 FFmpeg. 읽기 시작하면 `started`를 남긴다."""

    script = root / "slow-ffmpeg"
    script.write_text(
        f"""#!/bin/sh
case "$*" in
*'{volume.path}'*) touch '{root / "started"}'; exec ffmpeg -re "$@" ;;
*) exec ffmpeg "$@" ;;
esac
"""
    )
    script.chmod(0o755)
    return FFmpegTools(ffmpeg_path=str(script))


def _reconnect_while_decoding(root: Path, volume: DiskImageVolume) -> None:
    deadline = time.monotonic() + 30
    while not (root / "started").exists():
        assert time.monotonic() < deadline, "볼륨의 파일을 디코딩하지 않음"
        time.sleep(0.05)
    time.sleep(1)
    volume.detach()
    volume.attach()


def _write_recording(path: Path) -> None:
    source = "anoisesrc=color=pink:seed=53:duration=30:sample_rate=48000"
    path.parent.mkdir(exist_ok=True)
    run_command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-c:a", "pcm_s16le", str(path)])


def _write_video(path: Path, recording: Path, start: int, duration: int) -> None:
    video = f"color=gray:size=64x64:rate=10:duration={duration}"
    inputs = ["-ss", str(start), "-t", str(duration), "-i", str(recording), "-f", "lavfi", "-i", video]
    codecs = ["-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-c:a", "pcm_s16le"]
    run_command(["ffmpeg", "-v", "error", *inputs, *codecs, str(path)])


def test_녹음을_읽는_도중_볼륨이_끊겼다_돌아오면_잘린_녹음으로_매칭하지_않는다(
    tmp_path: Path, volume: DiskImageVolume
) -> None:
    recording = volume.path / "audio" / "REC_001.wav"
    _write_recording(recording)
    video = tmp_path / "clip.mov"
    _write_video(video, recording, start=5, duration=10)
    sessions = discover_sessions(recording.parent)

    with ThreadPoolExecutor(1) as executor:
        matching = executor.submit(match_videos, [video], sessions, tools=_slow_tools(tmp_path, volume))
        _reconnect_while_decoding(tmp_path, volume)

        with pytest.raises(MediaError, match=r"REC_001\.wav: .*could not be read to the end"):
            matching.result()


def test_영상을_읽는_도중_볼륨이_끊겼다_돌아오면_그_영상만_오류로_남긴다(
    tmp_path: Path, volume: DiskImageVolume
) -> None:
    recording = tmp_path / "audio" / "REC_001.wav"
    _write_recording(recording)
    lost, kept = volume.path / "lost.mov", tmp_path / "kept.mov"
    _write_video(lost, recording, start=2, duration=20)
    _write_video(kept, recording, start=5, duration=10)
    sessions = discover_sessions(recording.parent)

    with ThreadPoolExecutor(1) as executor:
        matching = executor.submit(match_videos, [lost, kept], sessions, tools=_slow_tools(tmp_path, volume))
        _reconnect_while_decoding(tmp_path, volume)
        lost_match, kept_match = matching.result()

    assert lost_match.status is MatchStatus.ERROR
    assert "lost.mov" in str(lost_match.reason)
    assert "could not be read to the end" in str(lost_match.reason)
    assert kept_match.status is MatchStatus.MATCHED
