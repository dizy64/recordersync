"""녹음의 필요한 구간만 탐색해 읽어도 처음부터 디코딩한 소리와 같은지 실제 FFmpeg로 검증한다."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from recordersync.audio_levels import AudioLevelPolicy, OutputChannelLayout
from recordersync.media import FFmpegTools, FloatArray, VideoInfo
from recordersync.models import RecordingSession
from recordersync.render import FFmpegCommandBuilder, RenderPlan, build_concat_manifest
from tests.e2e.conftest import FFMPEG_TIMEOUT_SECONDS, run_command

_CLIP_SECONDS = 4.0
# 조각 길이가 코덱 프레임 길이의 배수가 아니어야 조각 끝의 padding과 다음 조각 시작을 함께 확인한다.
_CHUNK_SECONDS = (13.123, 11.777, 12.341)
_FIRST_BOUNDARY = _CHUNK_SECONDS[0]
_SECOND_BOUNDARY = _CHUNK_SECONDS[0] + _CHUNK_SECONDS[1]
_LAST_START = sum(_CHUNK_SECONDS) - _CLIP_SECONDS - 0.001
_ENCODINGS = {
    "wav": ("wav", ("-c:a", "pcm_s24le")),
    "aiff": ("aiff", ("-c:a", "pcm_s16be")),
    "flac": ("flac", ("-c:a", "flac")),
    # PNS가 켜진 AAC는 디코더가 앞에서 읽은 프레임 수에 따라 다른 난수 잡음을 채워 같은 위치도 샘플 값이 달라진다.
    "m4a": ("m4a", ("-c:a", "aac", "-aac_pns", "0", "-b:a", "128k")),
    "mp3": ("mp3", ("-c:a", "libmp3lame", "-b:a", "128k")),
}


@dataclass(frozen=True, slots=True)
class _Heard:
    samples: FloatArray
    recorder_packets: int


def _noise(path: Path, *, seed: int, duration: float, encoding: tuple[str, ...], volume: str = "1") -> Path:
    source = f"anoisesrc=color=pink:seed={seed}:duration={duration}:sample_rate=48000:amplitude=0.5"
    audio_filter = f"volume='{volume}':eval=frame,aformat=channel_layouts=stereo"
    run_command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-af", audio_filter, *encoding, str(path)])
    return path


def _session(*paths: Path) -> RecordingSession:
    tools = FFmpegTools()
    return RecordingSession("session-001", tuple(tools.probe_audio(path) for path in paths))


def _run(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, capture_output=True, check=False, timeout=FFMPEG_TIMEOUT_SECONDS)


def _measure_command(session: RecordingSession, external_start: float, work_dir: Path) -> list[str]:
    """replace가 영상에 넣을 녹음 신호를 재는 제품 명령. 디코딩 오류에서 멈춘다."""

    video = VideoInfo(Path("clip.mov"), _CLIP_SECONDS, 1920, 1080, True, "bt709")
    policy = AudioLevelPolicy(-16.0, -1.0, OutputChannelLayout.STEREO, 0.5)
    plan = RenderPlan(video, session, Path("out.mp4"), external_start, 1.0, audio_level_policy=policy)
    manifest = work_dir / "concat.txt"
    manifest.write_text(build_concat_manifest(session), encoding="utf-8")
    return FFmpegCommandBuilder().build_audio_analysis(plan, manifest)


def _hear(command: list[str]) -> _Heard:
    """측정 명령이 재는 신호를 버리지 않고 PCM으로 받는다."""

    assert command[-3:] == ["-f", "null", "-"]
    result = _run([command[0], "-v", "verbose", *command[1:-3], "-f", "f32le", "-"])
    diagnostics = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == 0, diagnostics
    packets = re.search(r"Input stream #0:0 \(audio\): (\d+) packets read", diagnostics)
    assert packets is not None, diagnostics
    return _Heard(np.frombuffer(result.stdout, dtype="<f4"), int(packets.group(1)))


def _hear_without_seek(session: RecordingSession, external_start: float, work_dir: Path) -> _Heard:
    """탐색하지 않고 녹음 전체를 디코딩한 뒤 같은 필터를 external_start부터 적용한 정답."""

    command = _measure_command(session, 0.0, work_dir)
    input_index = command.index("-f")
    filter_index = command.index("-filter_complex") + 1
    cut = f"[0:a:0]atrim=start={external_start:.6f},asetpts=PTS-STARTPTS,"
    command[filter_index] = command[filter_index].replace("[0:a:0]", cut, 1)
    return _hear(
        [argument for argument in command[:input_index] if argument not in {"-ss", "0"}] + command[input_index:]
    )


def _assert_same_sound(actual: _Heard, expected: _Heard) -> None:
    assert float(np.sqrt(np.mean(np.square(expected.samples)))) > 0.01
    assert np.array_equal(actual.samples, expected.samples)


def _skip_unless_ffmpeg_seeks(session: RecordingSession, seconds: int, work_dir: Path) -> None:
    """FFmpeg 9.0 이하의 concat demuxer가 거부하는 탐색이면 건너뛴다. 이때 제품은 처음부터 읽어 같은 소리를 낸다.

    AAC·MP3는 인코더 지연 때문에 정수 초도 반올림 오차가 생긴다. 제품의 목록을 쓰면 목록이 잘못돼도 건너뛰게 되므로
    직접 만든 목록으로 확인한다.
    """

    manifest = work_dir / "seekable.txt"
    entries = (f"file '{chunk.path}'\nduration {chunk.duration_seconds:.6f}\n" for chunk in session.chunks)
    manifest.write_text("".join(entries), encoding="utf-8")
    concat = ["-f", "concat", "-safe", "0", "-i", str(manifest)]
    result = _run(["ffmpeg", "-v", "warning", "-ss", str(seconds), *concat, "-t", "0.1", "-f", "null", "-"])
    if b"could not seek" in result.stderr:
        pytest.skip("installed FFmpeg refuses this concat seek")


@pytest.fixture(scope="module", params=list(_ENCODINGS))
def recording(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> RecordingSession:
    extension, encoding = _ENCODINGS[request.param]
    root = tmp_path_factory.mktemp(f"recording-{request.param}")
    return _session(
        *(
            _noise(root / f"REC_{index}.{extension}", seed=index, duration=duration, encoding=encoding)
            for index, duration in enumerate(_CHUNK_SECONDS, start=1)
        )
    )


@pytest.mark.parametrize(
    "external_start",
    [
        pytest.param(0.0, id="recording-start"),
        pytest.param(0.01, id="first-packet"),
        pytest.param(0.9, id="first-second"),
        pytest.param(4.02, id="first-seek"),
        pytest.param(7.123456, id="fraction"),
        pytest.param(_FIRST_BOUNDARY - 2, id="across-boundary"),
        pytest.param(_FIRST_BOUNDARY - 0.01, id="before-boundary"),
        pytest.param(_FIRST_BOUNDARY, id="at-boundary"),
        pytest.param(_FIRST_BOUNDARY + 0.01, id="after-boundary"),
        pytest.param(_FIRST_BOUNDARY + 4, id="preroll-after-boundary"),
        pytest.param(_SECOND_BOUNDARY - 2, id="across-second-boundary"),
        pytest.param(_LAST_START, id="recording-end"),
    ],
)
def test_탐색해_읽은_녹음은_처음부터_디코딩한_소리와_같다(
    recording: RecordingSession,
    external_start: float,
    tmp_path: Path,
) -> None:
    actual = _hear(_measure_command(recording, external_start, tmp_path))

    _assert_same_sound(actual, _hear_without_seek(recording, external_start, tmp_path))


def test_조각이_하나뿐인_녹음도_탐색해_읽은_소리가_같다(recording: RecordingSession, tmp_path: Path) -> None:
    single = RecordingSession("session-001", recording.chunks[:1])

    actual = _hear(_measure_command(single, 7.35, tmp_path))

    _assert_same_sound(actual, _hear_without_seek(single, 7.35, tmp_path))


def test_녹음_뒤쪽_구간은_앞_조각을_디코딩하지_않는다(recording: RecordingSession, tmp_path: Path) -> None:
    if recording.chunks[0].codec in {"aac", "mp3"}:
        _skip_unless_ffmpeg_seeks(recording, int(_LAST_START) - 3, tmp_path)

    early = _hear(_measure_command(recording, 3.0, tmp_path))
    late = _hear(_measure_command(recording, _LAST_START, tmp_path))

    # 두 구간 모두 예열 4초 이하와 영상 4초만 읽는다. 처음부터 디코딩하면 뒤쪽 구간이 녹음 37초를 모두 읽는다.
    assert late.recorder_packets < early.recorder_packets * 2


@pytest.mark.parametrize(
    ("volume", "estimated_shorter"),
    [
        pytest.param("if(lt(t,3),1,0.0001)", True, id="estimated-shorter"),
        pytest.param("if(lt(t,3),0.0001,1)", False, id="estimated-longer"),
    ],
)
def test_앞_조각의_길이가_추정값이어도_다음_조각에서_매칭한_소리를_읽는다(
    volume: str,
    estimated_shorter: bool,
    tmp_path: Path,
) -> None:
    # 길이 정보(Xing)가 없는 VBR MP3는 ffprobe가 앞부분 bitrate로 길이를 추정한다.
    encoding = ("-c:a", "libmp3lame", "-q:a", "3", "-write_xing", "0")
    first = _noise(tmp_path / "1.mp3", seed=1, duration=30, encoding=encoding, volume=volume)
    second = _noise(tmp_path / "2.mp3", seed=2, duration=20, encoding=encoding)
    session = _session(first, second)
    estimated = session.chunks[0].duration_seconds
    assert (estimated < 20) if estimated_shorter else (estimated > 40)
    _skip_unless_ffmpeg_seeks(session, int(estimated + 8.5) - 3, tmp_path)

    # 분석은 조각을 추정 길이로 이어 매칭하므로 추정 길이에서 8.5초 뒤는 두 번째 조각의 8.5초다.
    actual = _hear(_measure_command(session, estimated + 8.5, tmp_path))

    _assert_same_sound(actual, _hear_without_seek(_session(second), 8.5, tmp_path))
