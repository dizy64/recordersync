"""실제 FFmpeg를 사용하는 공개 합성 E2E fixture."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

FFMPEG_TIMEOUT_SECONDS = 60
# 재생 시각처럼 압축 품질과 무관한 검증에만 쓴다. 화소값을 재는 검증은 배포 preset으로 실행한다.
FAST_CLI = (sys.executable, str(Path(__file__).with_name("fast_cli.py")))


@dataclass(frozen=True, slots=True)
class SyntheticProject:
    video_dir: Path
    audio_dir: Path
    output_dir: Path
    video_path: Path


@dataclass(frozen=True, slots=True)
class VfrSyntheticProject:
    video_dir: Path
    audio_dir: Path
    output_dir: Path
    video_path: Path


@dataclass(frozen=True, slots=True)
class PartialSyntheticProject:
    video_dir: Path
    audio_dir: Path
    output_dir: Path
    video_path: Path


@dataclass(frozen=True, slots=True)
class DriftSyntheticProject:
    video_dir: Path
    audio_dir: Path


@dataclass(frozen=True, slots=True)
class StreamCopySyntheticProject:
    video_dir: Path
    audio_dir: Path
    compatible_h264: Path
    compatible_hevc: Path
    delayed_video: Path
    rotated: Path
    flipped: Path
    hlg: Path
    bt601: Path


# 카메라 영상은 레코더 3초 지점부터 잘라 만들므로 레코더 5초의 클릭은 영상 2초의 흰 프레임과 같은 순간이다.
STREAM_COPY_FLASH_SECONDS = 2.0
# 영상 트랙만 늦게 시작해 MP4 편집 목록에 빈 구간이 생기는 원본의 시작 오프셋.
STREAM_COPY_VIDEO_DELAY_SECONDS = 0.5


def run_command(command: list[str], *, timeout: int = FFMPEG_TIMEOUT_SECONDS) -> str:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode != 0:
        pytest.fail(f"command failed ({result.returncode}): {' '.join(command)}\n{result.stderr}")
    return result.stdout


def probe_media(path: Path) -> dict[str, Any]:
    payload = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ]
    )
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise TypeError("ffprobe payload must be an object")
    return parsed


def probe_video_timestamps(path: Path) -> tuple[float, ...]:
    payload = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_frames",
            "-show_entries",
            "frame=best_effort_timestamp_time",
            "-of",
            "json",
            str(path),
        ]
    )
    parsed = json.loads(payload)
    frames = parsed.get("frames")
    if not isinstance(frames, list):
        raise TypeError("ffprobe frames must be a list")
    timestamps: list[float] = []
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise TypeError(f"ffprobe frame {index} must be an object")
        timestamp = frame.get("best_effort_timestamp_time")
        if not isinstance(timestamp, str):
            raise TypeError(f"ffprobe frame {index} timestamp must be a string")
        timestamps.append(float(timestamp))
    return tuple(timestamps)


class DiskImageVolume:
    """테스트가 직접 만들고 지우는 디스크 이미지."""

    def __init__(self, root: Path) -> None:
        self.path = root / "volume"
        self._image = root / "volume.dmg"
        run_command(["hdiutil", "create", "-size", "40m", "-fs", "APFS", "-volname", "RSE2E", str(self._image)])
        self.attach()

    def attach(self) -> None:
        run_command(["hdiutil", "attach", str(self._image), "-nobrowse", "-mountpoint", str(self.path)])

    def detach(self) -> None:
        run_command(["hdiutil", "detach", "-force", str(self.path)])


@pytest.fixture
def volume(tmp_path: Path) -> Iterator[DiskImageVolume]:
    """렌더나 디코딩 도중 분리할 수 있는 볼륨. macOS에서만 만들 수 있다."""

    if shutil.which("hdiutil") is None:
        pytest.skip("디스크 이미지를 만드는 hdiutil이 필요합니다")
    volume = DiskImageVolume(tmp_path)
    try:
        yield volume
    finally:
        if volume.path.is_mount():
            volume.detach()


@pytest.fixture(scope="module")
def synthetic_project(tmp_path_factory: pytest.TempPathFactory) -> SyntheticProject:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")

    root = tmp_path_factory.mktemp("recordersync-e2e")
    video_dir = root / "video"
    audio_dir = root / "audio"
    output_dir = root / "output"
    video_dir.mkdir()
    audio_dir.mkdir()
    master_audio = root / "master.wav"

    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=color=pink:seed=42:duration=12:sample_rate=48000",
            "-c:a",
            "pcm_s16le",
            str(master_audio),
        ]
    )
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(master_audio),
            "-f",
            "segment",
            "-segment_time",
            "6",
            "-reset_timestamps",
            "1",
            "-c:a",
            "pcm_s16le",
            str(audio_dir / "REC_%03d.wav"),
        ]
    )

    video_path = video_dir / "clip.mov"
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            "3",
            "-t",
            "4",
            "-i",
            str(master_audio),
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=180x320:rate=24:duration=4",
            "-map",
            "1:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(video_path),
        ]
    )
    return SyntheticProject(video_dir, audio_dir, output_dir, video_path)


@pytest.fixture(scope="module")
def vfr_synthetic_project(tmp_path_factory: pytest.TempPathFactory) -> VfrSyntheticProject:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")

    root = tmp_path_factory.mktemp("recordersync-vfr-e2e")
    video_dir = root / "video"
    audio_dir = root / "audio"
    output_dir = root / "output"
    video_dir.mkdir()
    audio_dir.mkdir()
    recorder = audio_dir / "REC.wav"

    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=color=pink:seed=20260728:duration=12:sample_rate=48000",
            "-c:a",
            "pcm_s16le",
            str(recorder),
        ]
    )

    video_path = video_dir / "vfr.mov"
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            "3",
            "-t",
            "6",
            "-i",
            str(recorder),
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=30:duration=4",
            "-filter_complex",
            r"[1:v]setpts=if(lt(N\,60)\,N/(30*TB)\,2/TB+(N-60)/(15*TB))[v]",
            "-map",
            "[v]",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode:v",
            "vfr",
            "-c:a",
            "aac",
            "-shortest",
            str(video_path),
        ]
    )
    return VfrSyntheticProject(video_dir, audio_dir, output_dir, video_path)


@pytest.fixture(scope="module")
def partial_synthetic_project(
    tmp_path_factory: pytest.TempPathFactory,
) -> PartialSyntheticProject:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")

    root = tmp_path_factory.mktemp("recordersync-partial-e2e")
    video_dir = root / "video"
    audio_dir = root / "audio"
    output_dir = root / "output"
    parts_dir = root / "camera-parts"
    video_dir.mkdir()
    audio_dir.mkdir()
    parts_dir.mkdir()
    recorder = root / "recorder.wav"

    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=color=pink:seed=52:duration=24:sample_rate=48000",
            "-c:a",
            "pcm_s16le",
            str(recorder),
        ]
    )
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(recorder),
            "-f",
            "segment",
            "-segment_time",
            "12",
            "-reset_timestamps",
            "1",
            "-c:a",
            "pcm_s16le",
            str(audio_dir / "REC_%03d.wav"),
        ]
    )

    camera_parts = [
        ("fallback-head.wav", "anoisesrc=color=pink:seed=101:duration=5:sample_rate=48000"),
        ("fallback-middle.wav", "anoisesrc=color=pink:seed=102:duration=5:sample_rate=48000"),
    ]
    for filename, source in camera_parts:
        run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                source,
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(parts_dir / filename),
            ]
        )
    for filename, start in (("matched-first.wav", "3"), ("matched-second.wav", "15")):
        run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                start,
                "-t",
                "6",
                "-i",
                str(recorder),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(parts_dir / filename),
            ]
        )

    manifest = root / "camera-concat.txt"
    ordered_parts = [
        parts_dir / "fallback-head.wav",
        parts_dir / "matched-first.wav",
        parts_dir / "fallback-middle.wav",
        parts_dir / "matched-second.wav",
    ]
    manifest.write_text(
        "".join(f"file '{path.resolve()}'\n" for path in ordered_parts),
        encoding="utf-8",
    )
    camera_audio = root / "camera.wav"
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(manifest),
            "-c:a",
            "pcm_s16le",
            str(camera_audio),
        ]
    )

    video_path = video_dir / "partial.mov"
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(camera_audio),
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=180x320:rate=24:duration=22",
            "-map",
            "1:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(video_path),
        ]
    )
    return PartialSyntheticProject(video_dir, audio_dir, output_dir, video_path)


@pytest.fixture(scope="module")
def drift_synthetic_project(tmp_path_factory: pytest.TempPathFactory) -> DriftSyntheticProject:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")

    root = tmp_path_factory.mktemp("recordersync-drift-e2e")
    video_dir = root / "video"
    audio_dir = root / "audio"
    video_dir.mkdir()
    audio_dir.mkdir()
    camera_audio = root / "camera.wav"

    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=color=pink:seed=20260726:duration=31:sample_rate=48000",
            "-c:a",
            "pcm_s16le",
            str(camera_audio),
        ]
    )
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(camera_audio),
            "-filter_complex",
            (
                "[0:a]atrim=start=0:end=19.25,asetpts=PTS-STARTPTS[a0];"
                "[0:a]atrim=start=23.25:end=31,asetpts=PTS-STARTPTS[a1];"
                "[0:a]atrim=start=27:end=31,asetpts=PTS-STARTPTS[a2];"
                "[a0][a1][a2]concat=n=3:v=0:a=1[out]"
            ),
            "-map",
            "[out]",
            "-c:a",
            "pcm_s16le",
            str(audio_dir / "REC.wav"),
        ]
    )
    run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(camera_audio),
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:r=24:d=31",
            "-map",
            "1:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(video_dir / "iphone.mov"),
        ]
    )
    return DriftSyntheticProject(video_dir, audio_dir)


def _ffmpeg(*arguments: str) -> None:
    run_command(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *arguments])


def _camera_clip_inputs(recorder: Path) -> tuple[str, ...]:
    return (
        "-ss",
        "3",
        "-t",
        "6",
        "-i",
        str(recorder),
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=180x320:rate=24:duration=6",
    )


def _flash_filter(color_parameters: str, *, video_delay_seconds: float = 0.0) -> str:
    """흰 프레임을 그린 뒤 영상 시각만 밀어 컨테이너 시각 STREAM_COPY_FLASH_SECONDS에 오게 한다."""
    drawn_at = STREAM_COPY_FLASH_SECONDS - video_delay_seconds
    delay = f"setpts=PTS+{video_delay_seconds}/TB," if video_delay_seconds else ""
    return (
        "[1:v]format=yuv420p,"
        "drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:"
        f"enable='between(t,{drawn_at},{drawn_at + 0.04})',"
        f"{delay}setparams={color_parameters}[v]"
    )


@pytest.fixture(scope="module")
def stream_copy_project(tmp_path_factory: pytest.TempPathFactory) -> StreamCopySyntheticProject:
    """영상 스트림 복사 판정과 복사 결과를 검증할 공개 합성 원본을 만든다."""
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")

    root = tmp_path_factory.mktemp("recordersync-stream-copy-e2e")
    video_dir = root / "video"
    audio_dir = root / "audio"
    video_dir.mkdir()
    audio_dir.mkdir()
    recorder = audio_dir / "REC.wav"
    cover = root / "cover.png"
    rotation_base = root / "rotation-base.mp4"

    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=color=pink:seed=20261219:duration=12:sample_rate=48000:amplitude=0.1",
        "-f",
        "lavfi",
        "-i",
        r"aevalsrc=exprs=if(between(t\,5\,5.02)\,0.8*sin(2*PI*1000*t)\,0):s=48000:d=12",
        "-filter_complex",
        "[0:a][1:a]amix=inputs=2:normalize=0[a]",
        "-map",
        "[a]",
        "-c:a",
        "pcm_s16le",
        str(recorder),
    )
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x64:d=0.04", "-frames:v", "1", str(cover))

    compatible_h264 = video_dir / "copy.mp4"
    _ffmpeg(
        *_camera_clip_inputs(recorder),
        "-i",
        str(cover),
        "-filter_complex",
        _flash_filter("range=pc:color_primaries=bt709:color_trc=bt709:colorspace=bt709"),
        "-map",
        "[v]",
        "-map",
        "0:a:0",
        "-map",
        "2:v:0",
        "-c:v:0",
        "libx264",
        "-preset",
        "ultrafast",
        "-bf",
        "2",
        "-c:v:1",
        "png",
        "-disposition:v:1",
        "attached_pic",
        "-c:a",
        "aac",
        "-timecode",
        "01:00:00:00",
        "-write_tmcd",
        "on",
        str(compatible_h264),
    )

    compatible_hevc = video_dir / "hevc.mov"
    _ffmpeg(
        *_camera_clip_inputs(recorder),
        "-filter_complex",
        "[1:v]format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709[v]",
        "-map",
        "[v]",
        "-map",
        "0:a:0",
        "-c:v",
        "libx265",
        "-preset",
        "ultrafast",
        "-x265-params",
        "log-level=error",
        "-tag:v",
        "hvc1",
        "-c:a",
        "aac",
        str(compatible_hevc),
    )

    delayed_video = video_dir / "delayed.mp4"
    _ffmpeg(
        *_camera_clip_inputs(recorder),
        "-filter_complex",
        _flash_filter(
            "range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            video_delay_seconds=STREAM_COPY_VIDEO_DELAY_SECONDS,
        ),
        "-map",
        "[v]",
        "-map",
        "0:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-bf",
        "2",
        "-c:a",
        "aac",
        str(delayed_video),
    )

    _ffmpeg(
        *_camera_clip_inputs(recorder),
        "-map",
        "1:v:0",
        "-map",
        "0:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(rotation_base),
    )
    rotated = video_dir / "rotated.mp4"
    _ffmpeg("-display_rotation", "90", "-i", str(rotation_base), "-map", "0", "-c", "copy", str(rotated))
    flipped = video_dir / "flipped.mp4"
    _ffmpeg("-display_vflip", "-i", str(rotation_base), "-map", "0", "-c", "copy", str(flipped))

    hlg = video_dir / "hlg.mov"
    _ffmpeg(
        *_camera_clip_inputs(recorder),
        "-filter_complex",
        "[1:v]format=yuv420p,setparams=range=tv:color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc[v]",
        "-map",
        "[v]",
        "-map",
        "0:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        str(hlg),
    )

    bt601 = video_dir / "bt601.mov"
    _ffmpeg(
        *_camera_clip_inputs(recorder),
        "-filter_complex",
        "[1:v]format=yuv420p,setparams=range=tv:color_primaries=smpte170m:color_trc=smpte170m:colorspace=smpte170m[v]",
        "-map",
        "[v]",
        "-map",
        "0:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        str(bt601),
    )
    return StreamCopySyntheticProject(
        video_dir,
        audio_dir,
        compatible_h264,
        compatible_hevc,
        delayed_video,
        rotated,
        flipped,
        hlg,
        bt601,
    )
