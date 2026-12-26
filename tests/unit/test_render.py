"""TubeArchive 호환 렌더 계획과 FFmpeg 명령 테스트."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import MagicMock, patch

import pytest

from recordersync import render
from recordersync.audio_levels import (
    AudioLevelMetrics,
    AudioLevelPolicy,
    OutputChannelLayout,
)
from recordersync.decoding import STALLED_REASON, CommandStalledError
from recordersync.media import VideoInfo
from recordersync.mix_analysis import FFmpegMixAnalyzer, MixSource
from recordersync.models import AudioChunk, AudioMatch, AudioMatchSegment, MatchStatus, RecordingSession
from recordersync.render import (
    ENCODE_VIDEO_PROCESSING,
    AudioLevelRenderError,
    FFmpegAudioAnalyzer,
    FFmpegCommandBuilder,
    FFmpegRenderer,
    MixPolicy,
    RenderError,
    RenderMode,
    RenderPlan,
    RenderSegment,
    RenderStalledError,
    _ffmpeg_version,
    build_concat_manifest,
    build_render_plan,
    resolve_output_path,
)
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoMode,
    VideoProcessingDecision,
)


def _session() -> RecordingSession:
    return RecordingSession(
        id="session-001",
        chunks=(
            AudioChunk(Path("part 1.wav"), 60, 48_000, 2, "pcm_f32le", None),
            AudioChunk(Path("part'2.wav"), 60, 48_000, 2, "pcm_f32le", None),
        ),
    )


def _video(
    *,
    portrait: bool = False,
    hdr: bool = False,
    audio_channels: int = 2,
    audio_start_seconds: float = 0.0,
) -> VideoInfo:
    return VideoInfo(
        path=Path("clip.mov"),
        duration_seconds=30.0,
        width=1080 if portrait else 3840,
        height=1920 if portrait else 2160,
        has_audio=True,
        color_transfer="arib-std-b67" if hdr else "bt709",
        audio_channels=audio_channels,
        audio_start_seconds=audio_start_seconds,
    )


def _audio_level_policy(
    *,
    target_lufs: float = -16.0,
    maximum_true_peak_dbtp: float = -1.0,
) -> AudioLevelPolicy:
    return AudioLevelPolicy(
        target_lufs=target_lufs,
        maximum_true_peak_dbtp=maximum_true_peak_dbtp,
        output_channel_layout=OutputChannelLayout.STEREO,
        loudness_tolerance_lu=0.5,
    )


def _audio_metrics(
    *,
    integrated_loudness_lufs: float,
    true_peak_dbtp: float,
) -> AudioLevelMetrics:
    return AudioLevelMetrics(
        channels=2,
        sample_rate=48_000,
        integrated_loudness_lufs=integrated_loudness_lufs,
        loudness_range_lu=7.0,
        sample_peak_dbfs=true_peak_dbtp - 0.1,
        true_peak_dbtp=true_peak_dbtp,
        duration_seconds=30.0,
        codec="aac",
    )


def _ebur128_summary() -> str:
    return """
[Parsed_ebur128_0] Summary:

  Integrated loudness:
    I:         -16.1 LUFS

  Loudness range:
    LRA:         7.0 LU

  Sample peak:
    Peak:       -1.2 dBFS

  True peak:
    Peak:       -1.1 dBFS
"""


def test_이어붙이기_목록_생성은_경로를_이스케이프한다() -> None:
    manifest = build_concat_manifest(_session())
    first = str(Path("part 1.wav").resolve())
    second = str(Path("part'2.wav").resolve()).replace("'", "'\\''")

    assert f"file '{first}'" in manifest
    assert f"file '{second}'" in manifest


def test_이어붙이기_목록_생성은_조각마다_분석과_같은_길이를_적는다() -> None:
    session = RecordingSession(
        id="session-001",
        chunks=(
            AudioChunk(Path("/rec/1.mp3"), 7200.000021, 44_100, 2, "mp3", None),
            AudioChunk(Path("/rec/2.mp3"), 60, 44_100, 2, "mp3", None),
        ),
    )

    assert build_concat_manifest(session).splitlines() == [
        f"file '{Path('/rec/1.mp3').resolve()}'",
        "duration 7200.000021",
        f"file '{Path('/rec/2.mp3').resolve()}'",
        "duration 60.000000",
    ]


def _external_only_plan(mode: RenderMode, external_start: float, *, measured: bool = False) -> RenderPlan:
    return RenderPlan(
        video=_video(),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=external_start,
        tempo_ratio=1.0,
        mode=mode,
        audio_level_policy=_audio_level_policy() if measured else None,
    )


def _recorder_reads(external_start: float) -> dict[str, tuple[list[str], str]]:
    """녹음을 읽는 모든 명령과 그 명령의 녹음 필터 시작 label."""

    builder = FFmpegCommandBuilder()
    manifest = Path("concat.txt")
    commands = {
        mode.value: (builder.build(_external_only_plan(mode, external_start), manifest), "[1:a:0]")
        for mode in RenderMode
    }
    for mode, label in ((RenderMode.REPLACE, "[0:a:0]"), (RenderMode.MIX, "[1:a:0]")):
        plan = _external_only_plan(mode, external_start, measured=True)
        commands[f"{mode.value}-loudness"] = (builder.build_audio_analysis(plan, manifest), label)
    commands["auto-mix"] = (
        FFmpegMixAnalyzer().build_command(
            _external_only_plan(RenderMode.MIX, external_start), manifest, MixSource.EXTERNAL
        ),
        "[0:a:0]",
    )
    return commands


_RECORDER_READS = ["replace", "mix", "fallback", "replace-loudness", "mix-loudness", "auto-mix"]


@pytest.mark.parametrize("read", _RECORDER_READS)
@pytest.mark.parametrize(
    ("external_start", "input_arguments", "preroll"),
    [
        pytest.param(65.0, "-ss 62 -f concat", "atrim=start=3,asetpts=PTS-STARTPTS,", id="seek"),
        # FFmpeg 9.0 이하는 정수 초가 아닌 위치의 탐색을 거부할 수 있어 소수점 이하는 버리는 길이에 더한다.
        pytest.param(65.251234, "-ss 62 -f concat", "atrim=start=3.251234,asetpts=PTS-STARTPTS,", id="fraction"),
        # 녹음 맨 앞부터 읽을 때는 탐색하지 않는다. concat의 `-ss 0`은 MP3 첫 프레임을 버린다.
        pytest.param(2.5, "-f concat", "atrim=start=2.5,asetpts=PTS-STARTPTS,", id="near-start"),
        pytest.param(3.999, "-f concat", "atrim=start=3.999,asetpts=PTS-STARTPTS,", id="before-first-seek"),
        pytest.param(4.0, "-ss 1 -f concat", "atrim=start=3,asetpts=PTS-STARTPTS,", id="first-seek"),
        pytest.param(0.0, "-f concat", "", id="recording-start"),
    ],
)
def test_녹음을_읽는_모든_명령은_3초_넘게_앞에서_탐색해_읽고_그만큼_버린다(
    read: str,
    external_start: float,
    input_arguments: str,
    preroll: str,
) -> None:
    command, label = _recorder_reads(external_start)[read]
    joined = " ".join(command)

    assert f"{input_arguments} -safe 0 -i concat.txt" in joined
    assert command.count("-ss") == input_arguments.count("-ss")
    assert f"{label}{preroll}" in joined
    chain = command[command.index("-filter_complex") + 1].split(f"{label}{preroll}", 1)[1]
    assert chain.startswith(("volume=1,", "atempo=1,"))


def test_출력_경로_결정은_replace_디렉터리와_MP4를_사용한다() -> None:
    assert resolve_output_path(Path("/video/clip.mov"), Path("/video/replace")) == Path("/video/replace/clip.mp4")


def test_출력_경로_결정은_요청한_접두사와_접미사를_적용한다() -> None:
    assert resolve_output_path(
        Path("/video/clip.mov"),
        Path("/video/replace"),
        prefix="final_",
        suffix="_synced",
    ) == Path("/video/replace/final_clip_synced.mp4")


@pytest.mark.parametrize("affix", ["../escape", "nested/name", "nested\\name"])
def test_출력_경로_결정은_경로_구분자를_거부한다(affix: str) -> None:
    with pytest.raises(ValueError, match="path separator"):
        resolve_output_path(Path("clip.mov"), Path("replace"), suffix=affix)


def test_교체_명령_생성은_tubearchive_프로필을_사용한다() -> None:
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=Path("replace/clip.mp4"),
        external_start_seconds=65.25,
        tempo_ratio=1.0002,
        mode=RenderMode.REPLACE,
        camera_audio_volume=0.1,
        overwrite=False,
    )

    command = FFmpegCommandBuilder().build(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert "-n" in command[:8]
    assert "-ss 62 -f concat -safe 0 -i concat.txt" in joined
    assert "-c:v hevc_videotoolbox" in joined
    assert "-b:v 50M" in joined
    assert "-pix_fmt p010le" in joined
    assert "-r" not in command
    assert "-fps_mode:v passthrough" in joined
    assert "-c:a aac -b:a 256k -ar 48000" in joined
    assert "[external]" in joined
    assert "[1:a:0]atrim=start=3.25,asetpts=PTS-STARTPTS,volume=1,atempo=1.0002" in joined
    assert "aformat=channel_layouts=stereo" not in joined
    assert "amix" not in joined
    assert "scale=" not in joined
    assert "pad=" not in joined


def test_음량_안전_분석_명령은_실제_교체_구간과_float_채널_정책을_측정한다() -> None:
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=Path("replace/clip.mp4"),
        external_start_seconds=65.25,
        tempo_ratio=1.0002,
        audio_level_policy=_audio_level_policy(),
    )

    command = FFmpegCommandBuilder().build_audio_analysis(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert "-xerror -err_detect explode" in joined
    assert "-ss 62 -f concat -safe 0 -i concat.txt" in joined
    assert "[0:a:0]atrim=start=3.25,asetpts=PTS-STARTPTS,atempo=1.0002" in joined
    assert "apad,atrim=duration=30" in joined
    assert "aformat=channel_layouts=stereo" in joined
    assert "aformat=sample_fmts=fltp" in joined
    assert "ebur128=peak=sample+true:framelog=quiet" in joined
    assert "volume=" not in joined


def test_음량_안전_채널_정책은_mono를_gain_없이_dual_mono로_측정한다() -> None:
    mono_session = RecordingSession(
        id="session-mono",
        chunks=(AudioChunk(Path("mono.wav"), 60, 48_000, 1, "pcm_f32le", None),),
    )
    plan = RenderPlan(
        video=_video(),
        session=mono_session,
        output_path=Path("replace/clip.mp4"),
        external_start_seconds=0,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )

    command = FFmpegCommandBuilder().build_audio_analysis(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert "pan=stereo|c0=c0|c1=c0" in joined
    assert "volume=" not in joined


def test_음량_안전_채널_정책은_stereo_downmix를_명시적인_반반_합으로_수행한다() -> None:
    policy = AudioLevelPolicy(
        target_lufs=-16.0,
        maximum_true_peak_dbtp=-1.0,
        output_channel_layout=OutputChannelLayout.MONO,
        loudness_tolerance_lu=0.5,
    )
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=Path("replace/clip.mp4"),
        external_start_seconds=0,
        tempo_ratio=1,
        audio_level_policy=policy,
    )

    command = FFmpegCommandBuilder().build_audio_analysis(plan, Path("concat.txt"))

    assert "pan=mono|c0=0.5*c0+0.5*c1" in " ".join(command)
    assert FFmpegCommandBuilder.expected_output_channels(plan) == 1


def test_최종_오디오_분석기는_container가_아닌_오디오_stream_길이를_측정한다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "clip.mp4"
    probe_payload = {
        "streams": [
            {
                "channels": 2,
                "sample_rate": "48000",
                "duration": "29.8",
                "codec_name": "aac",
            },
        ],
        "format": {"duration": "30.0"},
    }
    analyzer = FFmpegAudioAnalyzer()
    probe = CompletedProcess(["ffprobe"], 0, json.dumps(probe_payload), "")
    measure = CompletedProcess(["ffmpeg"], 0, "", _ebur128_summary())

    with patch.object(analyzer, "_run", side_effect=(probe, measure)) as run:
        metrics = analyzer.measure_output(output)

    probe_command = run.call_args_list[0].args[0]
    assert "-select_streams" in probe_command
    assert "a:0" in probe_command
    assert "-show_entries" in probe_command
    assert "-show_streams" not in probe_command
    assert metrics.duration_seconds == pytest.approx(29.8)
    assert metrics.integrated_loudness_lufs == pytest.approx(-16.1)
    assert metrics.true_peak_dbtp == pytest.approx(-1.1)
    assert metrics.decoder_error is None


def test_오디오_분석기는_실패_stderr의_마지막_오류_줄을_진단으로_선택한다() -> None:
    result = CompletedProcess(
        ["ffmpeg"],
        1,
        "",
        (
            "Invalid stream specifier while probing input\n"
            "Error while decoding stream #0:0: corrupt input packet\n"
            "Summary:\nPeak: -1.0 dBFS\n"
        ),
    )

    assert FFmpegAudioAnalyzer._decoder_error(result) == "Error while decoding stream #0:0: corrupt input packet"


def test_음량_안전_정책은_폴백_모드에서_허용하지_않는다() -> None:
    with pytest.raises(ValueError, match="replace or mix mode"):
        RenderPlan(
            video=_video(),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            mode=RenderMode.FALLBACK,
            audio_level_policy=_audio_level_policy(),
        )


def test_렌더러는_안전한_static_gain을_적용하고_최종_AAC를_검증한_뒤_공개한다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(
        integrated_loudness_lufs=-20.0,
        true_peak_dbtp=-8.0,
    )
    analyzer.measure_output.return_value = _audio_metrics(
        integrated_loudness_lufs=-16.2,
        true_peak_dbtp=-1.1,
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    with patch.object(renderer, "_run", side_effect=run) as mocked_run:
        rendered = renderer.render_with_report(plan)

    assert rendered.output_path == output
    assert rendered.audio_levels is not None
    assert rendered.audio_levels.passed
    assert rendered.audio_levels.decision.applied_gain_db == pytest.approx(4.0)
    assert "volume=4dB" in " ".join(mocked_run.call_args.args[0])
    assert output.read_bytes() == b"rendered"
    analyzer.measure_output.assert_called_once()


def test_렌더러는_static_gain과_peak_제한이_충돌하면_렌더하지_않는다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(
            target_lufs=-7.3,
            maximum_true_peak_dbtp=-1.0,
        ),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(
        integrated_loudness_lufs=-11.1,
        true_peak_dbtp=7.7,
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(AudioLevelRenderError, match="conflicts") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.decision.conflict_db == pytest.approx(12.5)
    assert not output.exists()
    run.assert_not_called()
    analyzer.measure_output.assert_not_called()


def test_렌더러는_입력_디코더_오류가_있으면_렌더하지_않는다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = AudioLevelMetrics(
        channels=2,
        sample_rate=48_000,
        integrated_loudness_lufs=-20.0,
        loudness_range_lu=7.0,
        sample_peak_dbfs=-8.1,
        true_peak_dbtp=-8.0,
        duration_seconds=30.0,
        codec="pcm_f32le",
        decoder_error="Invalid data found when processing input",
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(AudioLevelRenderError, match="Input audio analysis failed") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.validation_failures == ("decoder error: Invalid data found when processing input",)
    assert not output.exists()
    run.assert_not_called()
    analyzer.measure_output.assert_not_called()


def test_렌더러는_입력_EBUR_요약_전_디코드_실패도_음량_보고서로_남긴다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.side_effect = RenderError(
        "Failed to measure audio levels: Invalid data found when processing input"
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(AudioLevelRenderError, match="Input audio analysis failed") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.input_metrics is None
    assert error.value.report.decision is None
    assert error.value.report.validation_failures == (
        "input analysis error: Failed to measure audio levels: Invalid data found when processing input",
    )
    assert not output.exists()
    run.assert_not_called()


def test_렌더러는_지원하지_않는_입력_채널도_음량_보고서로_남긴다(
    tmp_path: Path,
) -> None:
    multichannel_session = RecordingSession(
        id="session-multichannel",
        chunks=(AudioChunk(Path("surround.wav"), 60, 48_000, 3, "pcm_f32le", None),),
    )
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=multichannel_session,
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(AudioLevelRenderError, match="Input audio analysis failed") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.input_metrics is None
    assert error.value.report.decision is None
    assert error.value.report.validation_failures == (
        "input analysis error: loudness safety supports mono or stereo recorder audio",
    )
    assert not output.exists()
    run.assert_not_called()


def test_렌더러는_최종_AAC가_peak_검증에_실패하면_임시_출력을_게시하지_않는다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(
        integrated_loudness_lufs=-20.0,
        true_peak_dbtp=-8.0,
    )
    analyzer.measure_output.return_value = _audio_metrics(
        integrated_loudness_lufs=-16.1,
        true_peak_dbtp=-0.4,
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"unsafe")
        return CompletedProcess(command, 0, "", "")

    with (
        patch.object(renderer, "_run", side_effect=run),
        pytest.raises(AudioLevelRenderError, match="validation failed") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.validation_failures == ("true peak -0.4 dBTP exceeds -1.0 dBTP",)
    assert not output.exists()
    assert list(output.parent.iterdir()) == []


def test_렌더러는_음량_측정_후_인코더가_실패해도_부분_보고서를_남긴다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        audio_level_policy=_audio_level_policy(),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(
        integrated_loudness_lufs=-20.0,
        true_peak_dbtp=-8.0,
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)
    failed = CompletedProcess(["ffmpeg"], 1, "", "encoder failed")

    with (
        patch.object(renderer, "_run", return_value=failed) as run,
        pytest.raises(AudioLevelRenderError, match="VideoToolbox and libx265") as error,
    ):
        renderer.render_with_report(plan)

    assert run.call_count == 2
    assert error.value.report.input_metrics is not None
    assert error.value.report.decision is not None
    assert error.value.report.decision.applied_gain_db == pytest.approx(4.0)
    assert error.value.report.output_metrics is None
    assert error.value.report.validation_failures == (
        "render error: FFmpeg render failed with VideoToolbox and libx265: encoder failed",
    )
    assert not output.exists()
    analyzer.measure_output.assert_not_called()


def test_세로_영상_명령_생성은_원본_해상도를_보존한다() -> None:
    plan = RenderPlan(
        video=_video(portrait=True),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=0,
        tempo_ratio=1.0,
    )

    command = FFmpegCommandBuilder().build(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert "scale=" not in joined
    assert "pad=" not in joined
    assert "crop=" not in joined
    assert "overlay=" not in joined
    assert "split=2" not in joined
    assert "-noautorotate" not in command


def test_믹스_명령_생성은_카메라_오디오를_요청한_볼륨으로_유지한다() -> None:
    plan = RenderPlan(
        video=_video(portrait=True, hdr=True),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=0,
        tempo_ratio=1.0,
        mode=RenderMode.MIX,
        camera_audio_volume=0.08,
        external_audio_volume=0.65,
        external_highpass_hz=100,
        overwrite=True,
    )

    command = FFmpegCommandBuilder().build(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert "-y" in command[:8]
    assert "volume=0.08" in joined
    assert "volume=0.65,atempo=1" in joined
    assert "highpass=f=100" in joined
    assert "amix=inputs=2:duration=first:dropout_transition=0:normalize=0" in joined
    assert "scale=" not in joined
    assert "pad=" not in joined
    assert "colorspace=all=bt709:iall=bt2020:dither=fsb" in joined


def test_믹스_음량_분석은_보수적인_비율과_HP80을_합산한_float_신호를_측정한다() -> None:
    mono_session = RecordingSession(
        id="session-mono",
        chunks=(AudioChunk(Path("mono.wav"), 60, 48_000, 1, "pcm_f32le", None),),
    )
    plan = RenderPlan(
        video=_video(),
        session=mono_session,
        output_path=Path("out.mp4"),
        external_start_seconds=5,
        tempo_ratio=1.0001,
        mode=RenderMode.MIX,
        camera_audio_volume=1.0,
        external_audio_volume=10 ** (-12 / 20),
        external_highpass_hz=80,
        audio_level_policy=_audio_level_policy(),
    )

    command = FFmpegCommandBuilder().build_audio_analysis(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert "-i clip.mov" in joined
    assert "-ss 2 -f concat -safe 0 -i concat.txt" in joined
    assert "[1:a:0]atrim=start=3,asetpts=PTS-STARTPTS,volume=" in joined
    assert "volume=0.251188643" in joined
    assert "atempo=1.0001" in joined
    assert "highpass=f=80" in joined
    assert "pan=stereo|c0=c0|c1=c0" in joined
    assert "volume=1,aresample=48000" in joined
    assert "amix=inputs=2:duration=first:dropout_transition=0:normalize=0" in joined
    assert "aformat=sample_fmts=fltp" in joined
    assert "ebur128=peak=sample+true:framelog=quiet" in joined


def test_믹스_렌더는_측정한_static_gain을_합산_뒤에_적용한다(tmp_path: Path) -> None:
    output = tmp_path / "mix" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        mode=RenderMode.MIX,
        camera_audio_volume=1.0,
        external_audio_volume=10 ** (-12 / 20),
        external_highpass_hz=80,
        audio_level_policy=_audio_level_policy(),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(
        integrated_loudness_lufs=-14.9,
        true_peak_dbtp=-5.6,
    )
    analyzer.measure_output.return_value = _audio_metrics(
        integrated_loudness_lufs=-16.0,
        true_peak_dbtp=-6.7,
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    with patch.object(renderer, "_run", side_effect=run) as mocked_run:
        rendered = renderer.render_with_report(plan)

    joined = " ".join(mocked_run.call_args.args[0])
    assert rendered.audio_levels is not None
    assert rendered.audio_levels.passed
    assert rendered.audio_levels.decision.applied_gain_db == pytest.approx(-1.1)
    assert joined.index("amix=inputs=2") < joined.index("volume=-1.1dB")


def test_믹스_렌더는_static_gain과_peak_제한이_충돌하면_렌더하지_않는다(tmp_path: Path) -> None:
    output = tmp_path / "mix" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        mode=RenderMode.MIX,
        camera_audio_volume=1.0,
        external_audio_volume=10 ** (-12 / 20),
        external_highpass_hz=80,
        audio_level_policy=_audio_level_policy(target_lufs=-7.3, maximum_true_peak_dbtp=-1.0),
    )
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(
        integrated_loudness_lufs=-11.1,
        true_peak_dbtp=7.7,
    )
    renderer = FFmpegRenderer(audio_analyzer=analyzer)

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(AudioLevelRenderError, match="conflicts") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.decision.conflict_db == pytest.approx(12.5)
    assert not output.exists()
    run.assert_not_called()
    analyzer.measure_output.assert_not_called()


def test_믹스_명령은_mono_카메라를_추가_gain_없이_dual_mono로_만든다() -> None:
    plan = RenderPlan(
        video=_video(audio_channels=1),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=1,
        tempo_ratio=1,
        mode=RenderMode.MIX,
        audio_level_policy=_audio_level_policy(),
        output_audio_gain_db=-3,
    )

    joined = " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert "[0:a:0]volume=1,aresample=48000" in joined
    assert "pan=stereo|c0=c0|c1=c0" in joined


def test_믹스_렌더_계획은_다채널_카메라의_암묵적_downmix를_거부한다() -> None:
    with pytest.raises(ValueError, match="mix mode supports mono or stereo camera audio"):
        RenderPlan(
            video=_video(audio_channels=6),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=1,
            tempo_ratio=1,
            mode=RenderMode.MIX,
        )


def test_믹스_렌더_계획은_다채널_레코더의_암묵적_downmix를_거부한다() -> None:
    multichannel_session = RecordingSession(
        id="session-multichannel",
        chunks=(AudioChunk(Path("surround.wav"), 60, 48_000, 3, "pcm_f32le", None),),
    )

    with pytest.raises(ValueError, match="mix mode supports mono or stereo recorder audio"):
        RenderPlan(
            video=_video(),
            session=multichannel_session,
            output_path=Path("out.mp4"),
            external_start_seconds=1,
            tempo_ratio=1,
            mode=RenderMode.MIX,
        )


def test_렌더_계획은_잘못된_카메라_볼륨을_거부한다() -> None:
    with pytest.raises(ValueError, match="camera_audio_volume"):
        RenderPlan(
            video=_video(),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            mode=RenderMode.MIX,
            camera_audio_volume=1.1,
        )


def test_렌더_계획은_잘못된_외부_오디오_볼륨을_거부한다() -> None:
    with pytest.raises(ValueError, match="external_audio_volume"):
        RenderPlan(
            video=_video(),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            external_audio_volume=1.1,
        )


def test_렌더_계획은_지원_범위_밖의_highpass를_거부한다() -> None:
    with pytest.raises(ValueError, match="external_highpass_hz"):
        RenderPlan(
            video=_video(),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            mode=RenderMode.MIX,
            external_highpass_hz=10,
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("camera_audio_volume", 1.1, "camera_audio_volume"),
        ("external_audio_volume", -0.1, "external_audio_volume"),
        ("external_highpass_hz", 10, "external_highpass_hz"),
    ],
)
def test_믹스_정책은_지원_범위_밖의_값을_거부한다(
    field: str,
    value: float,
    message: str,
) -> None:
    values: dict[str, object] = {
        "camera_audio_volume": 1.0,
        "external_audio_volume": 0.25,
        "external_highpass_hz": 80,
        "audio_level_policy": _audio_level_policy(),
    }
    values[field] = value

    with pytest.raises(ValueError, match=message):
        MixPolicy(**values)  # type: ignore[arg-type]


def test_믹스_정책은_개별_옵션과_동시에_사용할_수_없다() -> None:
    match = AudioMatch(
        _video().path,
        _video().duration_seconds,
        MatchStatus.MATCHED,
        session_id=_session().id,
        external_start_seconds=1,
    )
    policy = MixPolicy(1.0, 0.25, 80, _audio_level_policy())

    with pytest.raises(ValueError, match="individual mix options"):
        build_render_plan(
            match,
            _video(),
            _session(),
            Path("replace"),
            mode=RenderMode.MIX,
            mix_policy=policy,
            external_audio_volume=0.5,
        )


def test_믹스_정책은_mix_모드에서만_사용할_수_있다() -> None:
    match = AudioMatch(
        _video().path,
        _video().duration_seconds,
        MatchStatus.MATCHED,
        session_id=_session().id,
        external_start_seconds=1,
    )
    policy = MixPolicy(1.0, 0.25, 80, _audio_level_policy())

    with pytest.raises(ValueError, match="mix_policy requires mix mode"):
        build_render_plan(
            match,
            _video(),
            _session(),
            Path("replace"),
            mode=RenderMode.REPLACE,
            mix_policy=policy,
        )


def test_믹스는_음량_정책만_덮어써도_기본_비율과_HP80을_유지한다() -> None:
    match = AudioMatch(
        _video().path,
        _video().duration_seconds,
        MatchStatus.MATCHED,
        session_id=_session().id,
        external_start_seconds=1,
    )
    audio_level_policy = _audio_level_policy(target_lufs=-18, maximum_true_peak_dbtp=-2)

    plan = build_render_plan(
        match,
        _video(),
        _session(),
        Path("replace"),
        mode=RenderMode.MIX,
        audio_level_policy=audio_level_policy,
    )

    assert plan.camera_audio_volume == pytest.approx(1.0)
    assert plan.external_audio_volume == pytest.approx(10 ** (-12 / 20))
    assert plan.external_highpass_hz == pytest.approx(80)
    assert plan.audio_level_policy == audio_level_policy


def test_렌더러는_libx265로_대체하고_원자적으로_결과를_공개한다(tmp_path: Path) -> None:
    output = tmp_path / "replace" / "clip.mp4"
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=output,
        external_start_seconds=1,
        tempo_ratio=1,
        overwrite=False,
    )
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        if "hevc_videotoolbox" in command:
            return CompletedProcess(command, 1, "", "hardware failed")
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    with patch.object(renderer, "_run", side_effect=run) as mocked_run:
        rendered = renderer.render(plan)

    assert rendered == output
    assert output.read_bytes() == b"rendered"
    assert mocked_run.call_count == 2
    assert "libx265" in mocked_run.call_args_list[1].args[0]


def test_렌더러는_덮어쓰지_않고_기존_출력을_보존한다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    output.write_bytes(b"original")
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=False)

    with pytest.raises(FileExistsError, match="already exists"):
        FFmpegRenderer().render(plan)

    assert output.read_bytes() == b"original"


def test_렌더러는_덮어쓰기_옵션으로_기존_출력을_원자적으로_교체한다(
    tmp_path: Path,
) -> None:
    output = tmp_path / "clip.mp4"
    output.write_bytes(b"original")
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"replacement")
        return CompletedProcess(command, 0, "", "")

    with patch.object(renderer, "_run", side_effect=run) as mocked_run:
        rendered = renderer.render(plan)

    assert rendered == output
    assert output.read_bytes() == b"replacement"
    assert "-y" in mocked_run.call_args.args[0]


def test_렌더러는_원본_영상을_절대_덮어쓰지_않는다() -> None:
    plan = RenderPlan(_video(), _session(), Path("clip.mov"), 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="source video"),
    ):
        renderer.render(plan)

    run.assert_not_called()


def test_렌더러는_다른_경로로_보이는_같은_원본_파일도_덮어쓰지_않는다(tmp_path: Path) -> None:
    # 대소문자를 구분하지 않는 파일 시스템의 CLIP.MP4와 CLIP.mp4처럼 경로 문자열은 달라도
    # 같은 파일인 경우를 하드 링크로 재현한다.
    source = tmp_path / "clip.mov"
    source.write_bytes(b"source")
    output = tmp_path / "replace" / "clip.mp4"
    output.parent.mkdir()
    os.link(source, output)
    plan = RenderPlan(replace(_video(), path=source), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="source video"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert source.read_bytes() == b"source"


def test_렌더러는_대소문자만_다른_원본_경로를_덮어쓰지_않는다(tmp_path: Path) -> None:
    source = tmp_path / "CLIP.MP4"
    source.write_bytes(b"source")
    output = tmp_path / "CLIP.mp4"
    if not output.exists():
        pytest.skip("대소문자를 구분하는 파일 시스템에서는 서로 다른 파일이다")
    plan = RenderPlan(replace(_video(), path=source), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="source video"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert source.read_bytes() == b"source"


# 탐색에서 빠지는 AppleDouble 파일(`._clip.mp4`)도 원본의 확장 속성을 담고 있어 교체하면 안 된다.
@pytest.mark.parametrize("other_name", ["clip.mp4", "._clip.mp4"])
def test_렌더러는_원본_폴더에_이미_있는_다른_영상을_덮어쓰지_않는다(tmp_path: Path, other_name: str) -> None:
    source = tmp_path / "clip.mov"
    other_source = tmp_path / other_name
    source.write_bytes(b"source")
    other_source.write_bytes(b"other source")
    plan = RenderPlan(replace(_video(), path=source), _session(), other_source, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="source video"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert other_source.read_bytes() == b"other source"


def test_렌더러는_렌더_중_원본_폴더에_추가된_영상을_교체하지_않는다(tmp_path: Path) -> None:
    source = tmp_path / "clip.mov"
    output = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    plan = RenderPlan(replace(_video(), path=source), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        output.write_bytes(b"added during render")
        return CompletedProcess(command, 0, "", "")

    with (
        patch.object(renderer, "_run", side_effect=run),
        pytest.raises(ValueError, match="source video"),
    ):
        renderer.render(plan)

    assert output.read_bytes() == b"added during render"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["clip.mov", "clip.mp4"]


@pytest.mark.parametrize("relative_output", ["clip.mp4", "nested/clip.mp4"])
def test_렌더러는_출력_폴더나_그_상위_경로가_파일이면_영상별_오류로_거부한다(
    tmp_path: Path,
    relative_output: str,
) -> None:
    # 출력 폴더 자체나 그 상위 경로가 파일이면 렌더 전에 영상별 오류로 거부한다.
    blocker = tmp_path / "not-a-directory"
    blocker.write_bytes(b"file")
    plan = RenderPlan(_video(), _session(), blocker / relative_output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="Output directory must be a folder"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert blocker.read_bytes() == b"file"


def test_렌더러는_출력_폴더가_끊어진_심볼릭_링크이면_영상별_오류로_거부한다(tmp_path: Path) -> None:
    # 끊어진 링크 아래에는 폴더를 만들 수 없으므로 렌더 전에 거부한다.
    link = tmp_path / "output"
    link.symlink_to(tmp_path / "missing")
    plan = RenderPlan(_video(), _session(), link / "nested" / "clip.mp4", 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="Output directory must be a folder"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert link.is_symlink()
    assert not (tmp_path / "missing").exists()


def test_렌더러는_출력_경로에_폴더가_있으면_덮어쓰기여도_영상별_오류로_거부한다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    output.mkdir()
    (output / "kept.txt").write_bytes(b"kept")
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="Output path is an existing directory"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert (output / "kept.txt").read_bytes() == b"kept"


def test_렌더러는_렌더_중_출력_경로에_생긴_폴더를_영상별_오류로_남긴다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        output.mkdir()
        return CompletedProcess(command, 0, "", "")

    with (
        patch.object(renderer, "_run", side_effect=run),
        pytest.raises(ValueError, match="Output path is an existing directory"),
    ):
        renderer.render(plan)

    assert output.is_dir()
    assert [path.name for path in tmp_path.iterdir()] == ["clip.mp4"]


def test_렌더러는_덮어쓰기_없이_렌더_중_생긴_같은_이름의_출력을_교체하지_않는다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=False)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        output.write_bytes(b"created during render")
        return CompletedProcess(command, 0, "", "")

    with (
        patch.object(renderer, "_run", side_effect=run),
        pytest.raises(FileExistsError, match="Output already exists"),
    ):
        renderer.render(plan)

    assert output.read_bytes() == b"created during render"
    assert [path.name for path in tmp_path.iterdir()] == ["clip.mp4"]


def test_렌더러는_덮어쓰기_없이_새_출력만_공개하고_임시_파일을_남기지_않는다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=False)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    with patch.object(renderer, "_run", side_effect=run):
        rendered = renderer.render(plan)

    assert rendered == output
    assert output.read_bytes() == b"rendered"
    assert [path.name for path in tmp_path.iterdir()] == ["clip.mp4"]


def test_렌더러는_덮어쓰기_없이_공개에_실패하면_차지한_출력_이름을_되돌린다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=False)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    with (
        patch.object(renderer, "_run", side_effect=run),
        patch.object(Path, "replace", side_effect=PermissionError("denied")),
        pytest.raises(RenderError, match="Failed to publish output: denied"),
    ):
        renderer.render(plan)

    assert list(tmp_path.iterdir()) == []


def test_렌더러는_공개에_실패해도_이름을_차지한_뒤_다른_프로세스가_둔_출력은_지우지_않는다(tmp_path: Path) -> None:
    output = tmp_path / "clip.mp4"
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=False)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    original_replace = Path.replace

    def replace_after_other_process(self: Path, target: Path) -> Path:
        # 출력 이름을 차지한 뒤 공개하기 전에 다른 프로세스가 그 자리를 자기 파일로 원자 교체했다.
        other = tmp_path / "other.mp4"
        other.write_bytes(b"other process")
        original_replace(other, output)
        raise PermissionError("denied")

    with (
        patch.object(renderer, "_run", side_effect=run),
        patch.object(Path, "replace", replace_after_other_process),
        pytest.raises(RenderError, match="Failed to publish output: denied"),
    ):
        renderer.render(plan)

    assert output.read_bytes() == b"other process"
    assert [path.name for path in tmp_path.iterdir()] == ["clip.mp4"]


def test_렌더러는_덮어쓰기_공개에_실패하면_영상별_렌더_오류로_남긴다(tmp_path: Path) -> None:
    # 공개 단계의 OSError가 그대로 올라가면 배치 전체가 멈추므로 다른 렌더 실패와 같은 영상별 오류로 바꾼다.
    output = tmp_path / "clip.mp4"
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"rendered")
        return CompletedProcess(command, 0, "", "")

    with (
        patch.object(renderer, "_run", side_effect=run),
        patch.object(Path, "replace", side_effect=PermissionError("denied")),
        pytest.raises(RenderError, match="Failed to publish output: denied"),
    ):
        renderer.render(plan)

    assert list(tmp_path.iterdir()) == []


def test_렌더러는_덮어쓰기_없이_출력_자리의_끊어진_링크를_렌더_전에_거부한다(tmp_path: Path) -> None:
    # 끊어진 링크는 exists()가 거짓이지만 공개 단계에서 기존 출력으로 거부되므로 렌더 시간을 쓰기 전에 막는다.
    output = tmp_path / "clip.mp4"
    output.symlink_to(tmp_path / "missing.mp4")
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=False)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(FileExistsError, match="Output already exists"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert output.is_symlink()


def test_렌더러는_레코더_오디오와_같은_파일인_출력을_교체하지_않는다(tmp_path: Path) -> None:
    # 오디오 폴더의 녹음 파일이 출력 폴더의 실제 파일을 가리키는 링크이면 출력 교체로 녹음이 사라진다.
    output = tmp_path / "out" / "clip.mp4"
    output.parent.mkdir()
    output.write_bytes(b"recorder audio")
    chunk = tmp_path / "audio" / "REC001.WAV"
    chunk.parent.mkdir()
    chunk.symlink_to(output)
    session = RecordingSession("session-001", (AudioChunk(chunk, 60, 48_000, 2, "pcm_s24le", None),))
    plan = RenderPlan(_video(), session, output, 0, 1, overwrite=True)
    renderer = FFmpegRenderer()

    with (
        patch.object(renderer, "_run") as run,
        pytest.raises(ValueError, match="Output path must not overwrite source recorder audio"),
    ):
        renderer.render(plan)

    run.assert_not_called()
    assert chunk.read_bytes() == b"recorder audio"


def test_폴백_명령은_다중_일치_구간_사이에_카메라음을_사용한다() -> None:
    second_session = RecordingSession(
        "session-002",
        (AudioChunk(Path("second.wav"), 60, 48_000, 2, "pcm_f32le", None),),
    )
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=10.0,
        tempo_ratio=1.0,
        mode=RenderMode.FALLBACK,
        camera_audio_volume=0.4,
        external_audio_volume=0.9,
        segments=(
            RenderSegment(_session(), 2.0, 10.0, 3.0, 1.0),
            RenderSegment(second_session, 8.0, 5.0, 2.0, 1.0),
        ),
        crossfade_seconds=0.05,
    )

    command = FFmpegCommandBuilder().build(
        plan,
        {
            "session-001": Path("first.txt"),
            "session-002": Path("second.txt"),
        },
    )
    joined = " ".join(command)

    assert "-ss 7 -f concat -safe 0 -i first.txt" in joined
    assert "[1:a:0]atrim=start=3,asetpts=PTS-STARTPTS,volume=" in joined
    assert "-ss 2 -f concat -safe 0 -i second.txt" in joined
    assert "[2:a:0]atrim=start=3,asetpts=PTS-STARTPTS,volume=" in joined
    assert "atrim=start=0:end=2.05" in joined
    assert "atrim=start=4.95:end=8.05" in joined
    assert "atrim=start=9.95:end=30" in joined
    assert "volume=0.4" in joined
    assert "aresample=48000,aformat=channel_layouts=stereo,volume=0.4" in joined
    assert ("volume=0.9,aresample=48000,aformat=channel_layouts=stereo,atempo=1,atrim=duration=3") in joined
    assert joined.count("aformat=channel_layouts=stereo") == 5
    assert joined.count("acrossfade=d=0.05") == 4
    assert "amix" not in joined
    assert "atrim=duration=30" in joined


@pytest.mark.parametrize(
    ("external_start", "tempo_ratio", "expected_cut", "expected_lead"),
    [
        # 매칭 0초는 카메라 오디오 첫 샘플이므로 출력 0초에는 그만큼 앞선 외부 녹음이 와야 한다.
        (3.5, 1.0, "atrim=start=3,asetpts=PTS-STARTPTS,", None),
        (3.5, 1.002, "atrim=start=2.999,asetpts=PTS-STARTPTS,", None),
        # 앞당길 녹음이 없으면 출력 타임라인에서 모자란 만큼 무음으로 채운다.
        (0.2, 1.0, "", "adelay=delays=300:all=1,asetpts=N/SR/TB,apad"),
        (0.2, 2.0, "", "adelay=delays=400:all=1,asetpts=N/SR/TB,apad"),
    ],
)
def test_교체_명령은_늦게_시작한_카메라_오디오에_맞춰_외부_녹음을_배치한다(
    external_start: float,
    tempo_ratio: float,
    expected_cut: str,
    expected_lead: str | None,
) -> None:
    plan = RenderPlan(
        video=_video(audio_start_seconds=0.5),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=external_start,
        tempo_ratio=tempo_ratio,
    )

    joined = " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert "-i clip.mov -f concat -safe 0 -i concat.txt" in joined
    assert f"[1:a:0]{expected_cut}volume=" in joined
    if expected_lead is None:
        assert "adelay" not in joined
    else:
        assert expected_lead in joined


def test_믹스_명령은_카메라_오디오를_원래_시작_시각에_두고_합산한다() -> None:
    plan = RenderPlan(
        video=_video(audio_start_seconds=0.5),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=3.5,
        tempo_ratio=1.0,
        mode=RenderMode.MIX,
    )

    joined = " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert "-i clip.mov -f concat -safe 0 -i concat.txt" in joined
    assert "[1:a:0]atrim=start=3,asetpts=PTS-STARTPTS,volume=" in joined
    assert "[0:a:0]volume=1,aresample=48000,adelay=delays=500:all=1,asetpts=N/SR/TB,apad,atrim=duration=30" in joined


def test_음량_분석_명령은_렌더와_같은_카메라_오디오_시작_보정을_측정한다() -> None:
    plan = RenderPlan(
        video=_video(audio_start_seconds=0.5),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=0.2,
        tempo_ratio=1.0,
        mode=RenderMode.MIX,
        audio_level_policy=_audio_level_policy(),
    )

    joined = " ".join(FFmpegCommandBuilder().build_audio_analysis(plan, Path("concat.txt")))

    assert "-i clip.mov -f concat -safe 0 -i concat.txt" in joined
    assert "[1:a:0]volume=" in joined
    assert "aresample=48000,adelay=delays=300:all=1,asetpts=N/SR/TB,apad" in joined
    assert "[0:a:0]volume=1,aresample=48000,adelay=delays=500:all=1,asetpts=N/SR/TB,apad" in joined


def test_폴백_명령은_카메라_오디오_시작_시각만큼_구간과_카메라음을_늦춘다() -> None:
    second_session = RecordingSession(
        "session-002",
        (AudioChunk(Path("second.wav"), 60, 48_000, 2, "pcm_f32le", None),),
    )
    plan = RenderPlan(
        video=_video(audio_start_seconds=0.5),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=10.0,
        tempo_ratio=1.0,
        mode=RenderMode.FALLBACK,
        segments=(
            RenderSegment(_session(), 2.0, 10.0, 3.0, 1.0),
            RenderSegment(second_session, 8.0, 5.0, 2.0, 1.0),
        ),
    )

    joined = " ".join(
        FFmpegCommandBuilder().build(
            plan,
            {"session-001": Path("first.txt"), "session-002": Path("second.txt")},
        )
    )

    assert "-ss 7 -f concat -safe 0 -i first.txt" in joined
    assert "[1:a:0]atrim=start=3,asetpts=PTS-STARTPTS,volume=" in joined
    assert "-ss 2 -f concat -safe 0 -i second.txt" in joined
    assert "[2:a:0]atrim=start=3,asetpts=PTS-STARTPTS,volume=" in joined
    camera = "[0:a:0]adelay=delays=500:all=1,asetpts=N/SR/TB,atrim=start="
    assert f"{camera}0:end=2.55," in joined
    assert f"{camera}5.45:end=8.55," in joined
    assert f"{camera}10.45:end=30," in joined
    assert joined.count("adelay") == 3


@pytest.mark.parametrize(
    ("external_start", "expected_cut", "expected_external"),
    [
        (3.5, "atrim=start=3,asetpts=PTS-STARTPTS,", "atempo=1,atrim=duration=3.5,"),
        (0.2, "", "atempo=1,adelay=delays=300:all=1,asetpts=N/SR/TB,atrim=duration=3.5,"),
    ],
)
def test_폴백_명령은_처음부터_일치한_구간을_카메라_오디오_이전까지_외부_녹음으로_채운다(
    external_start: float,
    expected_cut: str,
    expected_external: str,
) -> None:
    plan = RenderPlan(
        video=_video(audio_start_seconds=0.5),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=external_start,
        tempo_ratio=1.0,
        mode=RenderMode.FALLBACK,
        segments=(RenderSegment(_session(), 0.0, external_start, 3.0, 1.0),),
    )

    joined = " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert "-i clip.mov -f concat -safe 0 -i concat.txt" in joined
    assert f"[1:a:0]{expected_cut}volume=" in joined
    assert expected_external in joined
    assert "[0:a:0]adelay=delays=500:all=1,asetpts=N/SR/TB,atrim=start=3.45:end=30," in joined
    assert joined.count(":end=") == 1


@pytest.mark.parametrize("mode", [RenderMode.REPLACE, RenderMode.MIX, RenderMode.FALLBACK])
def test_카메라_오디오가_입력과_함께_시작하면_지연_필터를_넣지_않는다(mode: RenderMode) -> None:
    plan = RenderPlan(
        video=_video(),
        session=_session(),
        output_path=Path("out.mp4"),
        external_start_seconds=0.2,
        tempo_ratio=1.0,
        mode=mode,
        segments=(RenderSegment(_session(), 0.0, 0.2, 3.0, 1.0),) if mode is RenderMode.FALLBACK else (),
    )

    joined = " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert "-i clip.mov -f concat" in joined
    assert "[1:a:0]atrim=start=0.2,asetpts=PTS-STARTPTS," in joined
    assert "adelay" not in joined


def test_폴백_렌더_계획은_카메라_오디오와_겹치지_않는_구간을_요구한다() -> None:
    with pytest.raises(ValueError, match="camera audio"):
        RenderPlan(
            video=VideoInfo(Path("silent.mov"), 10, 1920, 1080, False),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            mode=RenderMode.FALLBACK,
        )

    with pytest.raises(ValueError, match="must not overlap"):
        RenderPlan(
            video=_video(),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            mode=RenderMode.FALLBACK,
            segments=(
                RenderSegment(_session(), 1.0, 1.0, 4.0, 1.0),
                RenderSegment(_session(), 4.0, 8.0, 2.0, 1.0),
            ),
        )


def _recording(duration_seconds: float) -> RecordingSession:
    return RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), duration_seconds, 48_000, 2, "pcm_f32le", None),),
    )


def _ten_second_video(audio_start_seconds: float) -> VideoInfo:
    return VideoInfo(
        Path("clip.mov"),
        10.0,
        1920,
        1080,
        True,
        audio_channels=2,
        audio_start_seconds=audio_start_seconds,
    )


def _match_with(video: VideoInfo, *segments: AudioMatchSegment) -> AudioMatch:
    first = segments[0]
    full = len(segments) == 1 and first.video_start_seconds == 0 and first.duration_seconds == video.duration_seconds
    return AudioMatch(
        video.path,
        video.duration_seconds,
        MatchStatus.MATCHED if full else MatchStatus.PARTIAL,
        session_id=first.session_id,
        external_start_seconds=first.external_start_seconds,
        tempo_ratio=first.tempo_ratio,
        confidence=0.9,
        segments=segments,
    )


def _full_match(video: VideoInfo, external_start: float, tempo_ratio: float) -> AudioMatch:
    # 매칭기는 전체 일치 구간 길이에 영상 컨테이너 길이를 넣는다.
    return _match_with(
        video,
        AudioMatchSegment("session-001", 0.0, external_start, video.duration_seconds, tempo_ratio, confidence=0.9),
    )


_LATE_AUDIO_RANGES = [
    # (외부 시작, tempo, 실제로 읽는 녹음 끝, 출력 0초의 외부 seek)
    # 카메라 오디오가 0.5초 늦으면 녹음을 0.5*tempo 앞에서 읽고, 영상 끝 뒤로 밀린 0.5초는 읽지 않는다.
    pytest.param(3.0, 1.0, 12.5, 2.5, id="seek"),
    pytest.param(3.0, 1.002, 3.0 + 9.5 * 1.002, 3.0 - 0.5 * 1.002, id="tempo"),
    # 앞당길 녹음이 모자라면 녹음 0초부터 읽고 앞을 무음으로 채운다.
    pytest.param(0.2, 1.0, 9.7, 0.0, id="lead-silence"),
]


@pytest.mark.parametrize("mode", [RenderMode.REPLACE, RenderMode.MIX, RenderMode.FALLBACK])
@pytest.mark.parametrize(("external_start", "tempo_ratio", "read_end", "expected_seek"), _LATE_AUDIO_RANGES)
def test_렌더_계획은_늦게_시작한_카메라_오디오에서_실제로_읽는_녹음_끝까지만_요구한다(
    mode: RenderMode,
    external_start: float,
    tempo_ratio: float,
    read_end: float,
    expected_seek: float,
) -> None:
    video = _ten_second_video(0.5)

    plan = build_render_plan(
        _full_match(video, external_start, tempo_ratio),
        video,
        _recording(read_end),
        Path("replace"),
        mode=mode,
    )

    assert plan.external_placements[0].seek_seconds == pytest.approx(expected_seek)


@pytest.mark.parametrize("mode", [RenderMode.REPLACE, RenderMode.MIX, RenderMode.FALLBACK])
@pytest.mark.parametrize(("external_start", "tempo_ratio", "read_end", "expected_seek"), _LATE_AUDIO_RANGES)
def test_렌더_계획은_실제로_읽는_녹음_끝보다_짧은_녹음을_거부한다(
    mode: RenderMode,
    external_start: float,
    tempo_ratio: float,
    read_end: float,
    expected_seek: float,
) -> None:
    video = _ten_second_video(0.5)

    with pytest.raises(ValueError, match="render segment exceeds recording session duration"):
        build_render_plan(
            _full_match(video, external_start, tempo_ratio),
            video,
            _recording(read_end - 0.01),
            Path("replace"),
            mode=mode,
        )


@pytest.mark.parametrize("mode", [RenderMode.REPLACE, RenderMode.MIX, RenderMode.FALLBACK])
def test_렌더_계획은_카메라_오디오가_함께_시작하면_영상_끝까지의_녹음을_요구한다(mode: RenderMode) -> None:
    video = _ten_second_video(0.0)
    match = _full_match(video, 3.0, 1.0)

    plan = build_render_plan(match, video, _recording(13.0), Path("replace"), mode=mode)

    assert plan.external_placements[0].seek_seconds == pytest.approx(3.0)
    with pytest.raises(ValueError, match="render segment exceeds recording session duration"):
        build_render_plan(match, video, _recording(12.99), Path("replace"), mode=mode)


@pytest.mark.parametrize(
    "segment",
    [
        # 0초에서 시작하지 않는 중간 구간은 시작 차이만큼 늦게 놓일 뿐 같은 녹음 범위를 읽는다.
        pytest.param(AudioMatchSegment("session-001", 2.0, 3.0, 3.0, confidence=0.9), id="middle"),
        # 0초에서 시작해도 영상 끝 전에 끝나는 구간은 앞당겨 읽은 만큼 더 길게 읽어 녹음 끝이 같다.
        pytest.param(AudioMatchSegment("session-001", 0.0, 3.0, 3.0, confidence=0.9), id="from-start"),
    ],
)
def test_폴백_렌더_계획은_영상_끝_전에_끝나는_구간의_녹음_범위를_그대로_요구한다(
    segment: AudioMatchSegment,
) -> None:
    video = _ten_second_video(0.5)
    match = _match_with(video, segment)

    build_render_plan(match, video, _recording(6.0), Path("replace"), mode=RenderMode.FALLBACK)
    with pytest.raises(ValueError, match="render segment exceeds recording session duration"):
        build_render_plan(match, video, _recording(5.99), Path("replace"), mode=RenderMode.FALLBACK)


def test_폴백_렌더_계획은_영상_끝_뒤로_밀린_마지막_구간의_녹음을_요구하지_않는다() -> None:
    # 카메라 오디오 5초부터 영상 끝까지 일치한 구간은 출력 5.5초부터 놓여 마지막 0.5초가 출력 밖으로 잘린다.
    video = _ten_second_video(0.5)
    match = _match_with(video, AudioMatchSegment("session-001", 5.0, 3.0, 5.0, confidence=0.9))

    plan = build_render_plan(match, video, _recording(7.5), Path("replace"), mode=RenderMode.FALLBACK)

    assert plan.external_placements[0].output_start_seconds == pytest.approx(5.5)
    with pytest.raises(ValueError, match="render segment exceeds recording session duration"):
        build_render_plan(match, video, _recording(7.49), Path("replace"), mode=RenderMode.FALLBACK)


def test_폴백_렌더_계획은_뒤에_구간이_이어지는_배치의_밀린_녹음까지_요구한다() -> None:
    # fallback은 파트를 시각이 아니라 길이로 이으므로 앞 파트가 녹음 끝에서 짧아지면 뒤 파트가 앞당겨진다.
    # 카메라 오디오 첫 샘플부터의 9.8초 구간은 출력 0초부터 10.3초까지 놓이며, 뒤 구간이 있으므로
    # 밀린 0.3초도 읽어야 한다.
    video = _ten_second_video(0.5)
    match = _match_with(
        video,
        AudioMatchSegment("session-001", 0.0, 3.5, 9.8, confidence=0.9),
        AudioMatchSegment("session-001", 9.85, 5.0, 0.15, confidence=0.9),
    )

    build_render_plan(match, video, _recording(13.3), Path("replace"), mode=RenderMode.FALLBACK)
    with pytest.raises(ValueError, match="render segment exceeds recording session duration"):
        build_render_plan(match, video, _recording(13.0), Path("replace"), mode=RenderMode.FALLBACK)


def _copyable_video(**overrides: object) -> VideoInfo:
    video = VideoInfo(
        path=Path("clip.mov"),
        duration_seconds=30.0,
        width=3840,
        height=2160,
        has_audio=True,
        color_transfer="bt709",
        audio_channels=2,
        container_format="mov,mp4,m4a,3gp,3g2,mj2",
        video_codec="hevc",
        video_codec_tag="hvc1",
        color_primaries="bt709",
        color_space="bt709",
    )
    return replace(video, **overrides)  # type: ignore[arg-type]


def _matched(video: VideoInfo) -> AudioMatch:
    return AudioMatch(
        video.path,
        video.duration_seconds,
        MatchStatus.MATCHED,
        session_id=_session().id,
        external_start_seconds=1,
    )


def _copy_plan(video: VideoInfo | None = None, *, mode: RenderMode = RenderMode.REPLACE) -> RenderPlan:
    source = video or _copyable_video()
    return build_render_plan(_matched(source), source, _session(), Path("replace"), mode=mode)


def test_렌더_계획은_기본_자동_판정으로_호환되는_원본_영상을_복사한다() -> None:
    plan = _copy_plan()

    assert plan.video_processing == VideoProcessingDecision(
        VideoMode.AUTO,
        VideoMethod.COPY,
        VideoDecisionReason.COMPATIBLE_STREAM,
    )


def test_렌더_계획은_자동_판정에서_회전이_필요한_영상을_인코딩한다() -> None:
    plan = _copy_plan(_copyable_video(has_display_transform=True))

    assert plan.video_processing.method is VideoMethod.ENCODE
    assert plan.video_processing.reason is VideoDecisionReason.ROTATION_REQUIRED


def test_렌더_계획은_인코딩_요청을_따른다() -> None:
    video = _copyable_video()

    plan = build_render_plan(_matched(video), video, _session(), Path("replace"), video_mode=VideoMode.ENCODE)

    assert plan.video_processing.method is VideoMethod.ENCODE
    assert plan.video_processing.reason is VideoDecisionReason.ENCODE_REQUESTED


def test_렌더_계획은_복사할_수_없는_영상의_복사_요청을_거부한다() -> None:
    video = _copyable_video(color_transfer="arib-std-b67")

    with pytest.raises(ValueError, match=r"Video stream copy is not possible: .*HDR"):
        build_render_plan(_matched(video), video, _session(), Path("replace"), video_mode=VideoMode.COPY)


def test_렌더_계획은_복사할_수_없는_영상에_복사_판정을_직접_넣으면_거부한다() -> None:
    with pytest.raises(ValueError, match="cannot be copied"):
        RenderPlan(
            video=_copyable_video(has_display_transform=True),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            video_processing=VideoProcessingDecision(
                VideoMode.COPY,
                VideoMethod.COPY,
                VideoDecisionReason.COMPATIBLE_STREAM,
            ),
        )


def test_렌더_계획은_처리_방식이_없는_판정을_거부한다() -> None:
    with pytest.raises(ValueError, match="video processing method"):
        RenderPlan(
            video=_copyable_video(),
            session=_session(),
            output_path=Path("out.mp4"),
            external_start_seconds=0,
            tempo_ratio=1,
            video_processing=VideoProcessingDecision(
                VideoMode.COPY,
                None,
                VideoDecisionReason.ROTATION_REQUIRED,
            ),
        )


def test_직접_만든_렌더_계획은_기존처럼_영상을_인코딩한다() -> None:
    plan = RenderPlan(_copyable_video(), _session(), Path("out.mp4"), 0, 1)

    assert plan.video_processing.method is VideoMethod.ENCODE
    assert "-c:v hevc_videotoolbox" in " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))


@pytest.mark.parametrize(("codec", "tag"), [("hevc", "hvc1"), ("h264", "avc1")])
def test_복사_명령은_첫_영상_스트림만_원본_태그로_복사하고_인코딩_옵션을_넣지_않는다(codec: str, tag: str) -> None:
    plan = _copy_plan(_copyable_video(video_codec=codec, video_codec_tag=tag))

    command = FFmpegCommandBuilder().build(plan, Path("concat.txt"))
    joined = " ".join(command)

    assert f"-map 0:v:0 -map [external] -c:v copy -tag:v {tag}" in joined
    assert "[vout]" not in joined
    assert "format=p010le" not in joined
    for encoding_option in ("-b:v", "-pix_fmt", "-fps_mode:v", "-color_primaries", "-color_trc", "-colorspace"):
        assert encoding_option not in command
    assert "-color_range" not in command
    assert "-c:a aac -b:a 256k -ar 48000" in joined
    assert "-movflags +faststart" in joined


def test_복사_명령은_mix에서도_카메라_오디오를_합산하고_영상만_복사한다() -> None:
    plan = replace(_copy_plan(mode=RenderMode.MIX), output_audio_gain_db=-1.5)

    joined = " ".join(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert "[0:a:0]volume=1,aresample=48000" in joined
    assert "[mixed]volume=-1.5dB[aout]" in joined
    assert "-map 0:v:0 -map [aout]" in joined
    assert "-c:v copy" in joined


def _inputs(command: list[str]) -> list[str]:
    return [command[index + 1] for index, argument in enumerate(command) if argument == "-i"]


@pytest.fixture
def stalling_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render, "_ffmpeg_version", lambda ffmpeg_path: "ffmpeg version 8.0.1-3ubuntu2 Copyright")


@pytest.mark.usefixtures("stalling_ffmpeg")
def test_복사_명령은_멈출_수_있는_FFmpeg에서_카메라_소리를_영상과_다른_입력에서_읽는다() -> None:
    # 녹음 입력의 번호가 바뀌지 않도록 마지막에 둔다.
    segments = (RenderSegment(_session(), 0, 10, 10, 1), RenderSegment(_session(), 15, 40, 10, 1))
    mix = replace(_copy_plan(mode=RenderMode.MIX), output_audio_gain_db=0.0)
    fallback = replace(_copy_plan(mode=RenderMode.FALLBACK), segments=segments)

    for plan, recordings in ((mix, 1), (fallback, 2)):
        command = FFmpegCommandBuilder().build(plan, Path("concat.txt"))
        filters = command[command.index("-filter_complex") + 1]

        assert _inputs(command) == ["clip.mov", *["concat.txt"] * recordings, "clip.mov"]
        assert command.count("+genpts") == 2, "두 입력의 시각 계산이 같아야 한다"
        assert f"[{recordings + 1}:a:0]" in filters
        assert "[0:" not in filters


@pytest.mark.parametrize(
    ("version", "stalls"),
    [
        ("7.1", False),
        ("7.1.1", True),
        ("n7.1.2-21-gabcdef", True),
        ("7.1.3", False),
        ("8.0", True),
        ("8.0-full_build-www.example.com", True),
        ("8.0.1-3ubuntu2", True),
        ("8.0.3", True),
        ("8.0.4", False),
        ("8.0.10", False),
        ("8.1", False),
        ("9.1", False),
        ("N-121000-gabcdef", False),
    ],
)
def test_카메라_입력은_멈추는_결함이_있는_FFmpeg에서만_한_번_더_연다(
    monkeypatch: pytest.MonkeyPatch, version: str, stalls: bool
) -> None:
    monkeypatch.setattr(render, "_ffmpeg_version", lambda ffmpeg_path: f"ffmpeg version {version} Copyright (c)")
    plan = replace(_copy_plan(mode=RenderMode.MIX), output_audio_gain_db=0.0)

    inputs = _inputs(FFmpegCommandBuilder().build(plan, Path("concat.txt")))

    assert inputs == ["clip.mov", "concat.txt", *(["clip.mov"] if stalls else [])]


def test_FFmpeg_버전은_실행_파일에_묻고_실행하지_못하면_비워_둔다(tmp_path: Path) -> None:
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text('#!/bin/sh\necho "ffmpeg version 8.0.1 $*"\n')
    ffmpeg.chmod(0o755)

    assert _ffmpeg_version(str(ffmpeg)) == "ffmpeg version 8.0.1 -version\n"
    assert _ffmpeg_version(str(tmp_path / "missing")) == ""


@pytest.mark.usefixtures("stalling_ffmpeg")
def test_카메라_소리를_쓰지_않거나_재인코딩하는_명령은_카메라_입력을_하나만_연다() -> None:
    encode = replace(_copy_plan(mode=RenderMode.FALLBACK), video_processing=ENCODE_VIDEO_PROCESSING)

    for plan in (_copy_plan(), encode):
        command = FFmpegCommandBuilder().build(plan, Path("concat.txt"))

        assert _inputs(command) == ["clip.mov", "concat.txt"]


def test_복사_명령은_소프트웨어_인코더_대체를_만들지_않는다() -> None:
    with pytest.raises(ValueError, match="software fallback"):
        FFmpegCommandBuilder().build(_copy_plan(), Path("concat.txt"), software_fallback=True)


def test_렌더러는_영상_복사가_실패하면_재인코딩하지_않고_임시_출력을_남기지_않는다(tmp_path: Path) -> None:
    video = _copyable_video()
    plan = build_render_plan(_matched(video), video, _session(), tmp_path / "replace")
    renderer = FFmpegRenderer()

    def run(command: list[str]) -> CompletedProcess[str]:
        Path(command[-1]).write_bytes(b"partial")
        return CompletedProcess(command, 1, "", "muxing failed")

    with (
        patch.object(renderer, "_run", side_effect=run) as mocked_run,
        pytest.raises(RenderError, match="FFmpeg video stream copy failed: muxing failed"),
    ):
        renderer.render(plan)

    assert mocked_run.call_count == 1
    assert not plan.output_path.exists()
    assert list((tmp_path / "replace").iterdir()) == []


_RECORDING_READ_ERRORS = [
    pytest.param("[in#1/concat @ 0x1] Error during demuxing: Input/output error", id="read"),
    pytest.param("[in#1/concat @ 0x1] Impossible to open 'part 2.wav'", id="open"),
    pytest.param("[concat @ 0x1] Impossible to open 'part 2.wav'", id="open-ffmpeg-8"),
    pytest.param("[in#1 @ 0x1] Impossible to open 'part 1.wav'", id="open-first"),
]


class _RecordingReads:
    """렌더 결과와, 읽기 오류를 확인하려고 녹음만 다시 읽은 결과를 차례로 돌려주는 FFmpeg 대역."""

    def __init__(
        self,
        *rereads: tuple[float | None, str],
        render_stderr: str = "[in#1/concat @ 0x1] Error during demuxing: Input/output error",
        render_returncode: int = 0,
        last_packet: str = "",
    ) -> None:
        self.rereads = list(rereads)
        self.render_stderr = render_stderr
        self.render_returncode = render_returncode
        self.last_packet = last_packet
        self.renders: list[list[str]] = []
        self.reread_commands: list[list[str]] = []

    def __call__(self, command: list[str], timeout: float | None = None) -> CompletedProcess[str]:
        if command[0] == "ffprobe":
            return CompletedProcess(command, 0, self.last_packet, "")
        if command[-1].endswith(".mp4"):
            self.renders.append(command)
            Path(command[-1]).write_bytes(b"rendered")
            return CompletedProcess(command, self.render_returncode, "", self.render_stderr)
        assert timeout is not None
        self.reread_commands.append(command)
        seconds, stderr = self.rereads.pop(0)
        progress = "N/A" if seconds is None else str(round(seconds * 1_000_000))
        return CompletedProcess(command, 0, f"out_time_us=0\nout_time_us={progress}\nprogress=end\n", stderr)


_REREAD_ERROR = "[in#0/concat @ 0x2] Error during demuxing: Input/output error"


def _render_with(reads: _RecordingReads, plan: RenderPlan) -> Path:
    renderer = FFmpegRenderer()
    with patch.object(renderer, "_run", side_effect=reads):
        return renderer.render(plan)


@pytest.mark.parametrize("stderr", _RECORDING_READ_ERRORS)
def test_렌더러는_녹음을_끝까지_읽지_못한_결과를_공개하지_않는다(tmp_path: Path, stderr: str) -> None:
    # FFmpeg는 녹음을 읽다 실패해도 입력이 끝난 것으로 보고 종료 코드 0을 내며, 남은 구간은 apad가 무음으로 채운다.
    output = tmp_path / "clip.mp4"
    output.write_bytes(b"original")
    plan = RenderPlan(_video(), _session(), output, 0, 1, overwrite=True)
    reads = _RecordingReads((12.0, _REREAD_ERROR), render_stderr=stderr)

    with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
        _render_with(reads, plan)

    assert output.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [output]


def test_렌더러는_다시_연결된_녹음이_정상으로_읽혀도_렌더_중의_읽기_실패를_오류로_남긴다(tmp_path: Path) -> None:
    plan = RenderPlan(_video(), _session(), tmp_path / "clip.mp4", 0, 1)

    with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
        _render_with(_RecordingReads((40.0, "")), plan)

    assert list(tmp_path.iterdir()) == []


def test_렌더러는_필요한_구간_뒤의_녹음_오류는_성공으로_처리한다(tmp_path: Path) -> None:
    # 렌더는 패킷을 미리 읽어 영상이 끝난 뒤의 불량 구간까지 만난다. 영상 30초에 필요한 녹음은 이미 다 읽었다.
    output = tmp_path / "clip.mp4"
    reads = _RecordingReads((30.0, _REREAD_ERROR))

    assert _render_with(reads, RenderPlan(_video(), _session(), output, 5, 1)) == output

    [command] = reads.reread_commands
    assert float(command[command.index("-t") + 1]) > 30


def _recording_inputs(command: list[str]) -> list[list[str]]:
    """녹음을 여는 입력마다, 탐색 위치부터 목록 파일까지의 인자."""

    starts = [index - 1 for index, argument in enumerate(command) if argument == "concat"]
    return [
        command[start - 2 if command[start - 2] == "-ss" else start : command.index("-i", start) + 2]
        for start in starts
    ]


@pytest.mark.parametrize("external_start", [0, 2.5, 7.35])
def test_렌더러는_렌더와_같은_위치부터_녹음을_다시_읽는다(tmp_path: Path, external_start: float) -> None:
    # 다른 위치에서 읽으면 렌더가 지나지 않은 녹음의 손상이나 탐색 거부 때문에 판정이 달라진다.
    reads = _RecordingReads((30.0, _REREAD_ERROR))

    _render_with(reads, RenderPlan(_video(), _session(), tmp_path / "clip.mp4", external_start, 1))

    [render], [reread] = reads.renders, reads.reread_commands
    assert _recording_inputs(reread) == _recording_inputs(render)


def test_렌더러는_속도_보정과_앞_무음을_반영한_길이만큼_녹음을_읽었는지_확인한다(tmp_path: Path) -> None:
    # 카메라 오디오가 2초 늦게 시작하고 녹음이 0초부터 일치하면 앞 2초는 무음이고 28초만 1.01배속으로 읽는다.
    plan = RenderPlan(_video(audio_start_seconds=2), _session(), tmp_path / "clip.mp4", 0, 1.01)

    _render_with(_RecordingReads((28.28, _REREAD_ERROR)), plan)
    with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
        _render_with(_RecordingReads((28.2, _REREAD_ERROR)), replace(plan, overwrite=True))


def _two_segment_fallback(output: Path) -> RenderPlan:
    session = _session()
    segments = (RenderSegment(session, 0, 10, 10, 1), RenderSegment(session, 15, 40, 10, 1))
    return RenderPlan(_video(), session, output, 0, 1, mode=RenderMode.FALLBACK, segments=segments)


@pytest.mark.parametrize(
    ("read_seconds", "succeeds"),
    [pytest.param(10.0, True, id="after-segment"), pytest.param(4.0, False, id="inside-segment")],
)
def test_fallback은_오류가_난_구간의_녹음만_다시_읽어_확인한다(
    tmp_path: Path,
    read_seconds: float,
    succeeds: bool,
) -> None:
    plan = _two_segment_fallback(tmp_path / "clip.mp4")
    stderr = "[in#2/concat @ 0x1] Error during demuxing: Input/output error"
    reads = _RecordingReads((read_seconds, _REREAD_ERROR), render_stderr=stderr)

    if succeeds:
        assert _render_with(reads, plan) == plan.output_path
    else:
        with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
            _render_with(reads, plan)

    _, second_input = _recording_inputs(reads.renders[0])
    assert [_recording_inputs(command) for command in reads.reread_commands] == [[second_input]]


@pytest.mark.parametrize("rereads", [((20.0, ""), (10.0, _REREAD_ERROR)), ((10.0, _REREAD_ERROR), (20.0, ""))])
def test_fallback은_다른_구간의_반복되는_오류가_있어도_잠시_끊긴_구간을_오류로_남긴다(
    tmp_path: Path,
    rereads: tuple[tuple[float, str], tuple[float, str]],
) -> None:
    stderr = "\n".join(f"[in#{number}/concat @ 0x1] Error during demuxing: Input/output error" for number in (1, 2))

    with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
        _render_with(
            _RecordingReads(*rereads, render_stderr=stderr),
            _two_segment_fallback(tmp_path / "clip.mp4"),
        )

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("second_read_seconds", "succeeds"),
    [pytest.param(10.0, True, id="after-segment"), pytest.param(4.0, False, id="inside-segment")],
)
def test_fallback은_어느_구간의_오류인지_모르면_모든_구간을_확인한다(
    tmp_path: Path,
    second_read_seconds: float,
    succeeds: bool,
) -> None:
    plan = _two_segment_fallback(tmp_path / "clip.mp4")
    stderr = "[concat @ 0x1] Impossible to open 'part 2.wav'"
    reads = _RecordingReads((20.0, ""), (second_read_seconds, _REREAD_ERROR), render_stderr=stderr)

    if succeeds:
        assert _render_with(reads, plan) == plan.output_path
    else:
        with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
            _render_with(reads, plan)

    first_input, second_input = _recording_inputs(reads.renders[0])
    assert [_recording_inputs(command) for command in reads.reread_commands] == [[first_input], [second_input]]


def test_렌더러는_녹음을_읽지_못한_하드웨어_렌더를_libx265로_다시_시도하지_않는다(tmp_path: Path) -> None:
    plan = RenderPlan(_video(), _session(), tmp_path / "clip.mp4", 0, 1)
    reads = _RecordingReads((None, _REREAD_ERROR), render_returncode=1)

    with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
        _render_with(reads, plan)

    assert len(reads.renders) == 1


def test_렌더러는_libx265_렌더에서도_녹음을_끝까지_읽었는지_확인한다(tmp_path: Path) -> None:
    plan = RenderPlan(_video(), _session(), tmp_path / "clip.mp4", 0, 1)
    reads = _RecordingReads((12.0, _REREAD_ERROR))
    renderer = FFmpegRenderer()

    def run(command: list[str], timeout: float | None = None) -> CompletedProcess[str]:
        if "hevc_videotoolbox" in command:
            return CompletedProcess(command, 1, "", "hardware failed")
        return reads(command, timeout)

    with (
        patch.object(renderer, "_run", side_effect=run),
        pytest.raises(RenderError, match="Recorder audio could not be read to the end"),
    ):
        renderer.render(plan)

    assert "libx265" in reads.renders[0]


def test_렌더러는_음량_안전_렌더에서_녹음을_읽지_못하면_음량_보고서와_함께_실패한다(tmp_path: Path) -> None:
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(integrated_loudness_lufs=-20.0, true_peak_dbtp=-6.0)
    renderer = FFmpegRenderer(audio_analyzer=analyzer)
    plan = replace(
        RenderPlan(_video(), _session(), tmp_path / "clip.mp4", 0, 1),
        audio_level_policy=_audio_level_policy(),
    )

    with (
        patch.object(renderer, "_run", side_effect=_RecordingReads((12.0, _REREAD_ERROR))),
        pytest.raises(AudioLevelRenderError, match="Recorder audio could not be read to the end") as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.validation_failures[0].startswith("render error: Recorder audio could not be read")
    analyzer.measure_output.assert_not_called()


@pytest.mark.parametrize(
    "stderr",
    [
        pytest.param("", id="clean"),
        pytest.param("[in#0/mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] Error during demuxing: Invalid data", id="camera-demux"),
        pytest.param("[aist#1:0/mp3 @ 0x1] [dec:mp3float @ 0x2] Error submitting packet to decoder", id="decoder"),
    ],
)
def test_렌더러는_녹음_읽기_오류가_없으면_녹음을_다시_읽지_않는다(tmp_path: Path, stderr: str) -> None:
    recording = tmp_path / "REC.wav"
    recording.write_bytes(b"audio")
    session = RecordingSession("session-001", (AudioChunk(recording, 60, 48_000, 2, "pcm_s16le", None),))
    video = tmp_path / "clip.mov"
    video.write_bytes(b"camera")
    plan = RenderPlan(replace(_video(), path=video), session, tmp_path / "clip.mp4", 0, 1)
    reads = _RecordingReads(render_stderr=stderr)

    def run(command: list[str], timeout: float | None = None) -> CompletedProcess[str]:
        if "concat" not in command:  # 카메라 입력만 다시 읽는 확인
            return CompletedProcess(command, 0, "", stderr)
        return reads(command, timeout)

    renderer = FFmpegRenderer()
    with patch.object(renderer, "_run", side_effect=run):
        assert renderer.render(plan).read_bytes() == b"rendered"

    assert reads.reread_commands == []


def test_렌더러는_FFmpeg_오류_형식을_몰라도_사라진_녹음은_읽기_실패로_본다(tmp_path: Path) -> None:
    session = RecordingSession("session-001", (AudioChunk(tmp_path / "gone.wav", 60, 48_000, 2, "pcm_s16le", None),))
    plan = RenderPlan(_video(), session, tmp_path / "clip.mp4", 0, 1)

    with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
        _render_with(_RecordingReads(render_stderr="[input 1] read failed"), plan)


def test_렌더러는_녹음을_다시_읽는_시간이_제한을_넘으면_읽기_실패로_본다(tmp_path: Path) -> None:
    plan = RenderPlan(_video(), _session(), tmp_path / "clip.mp4", 0, 1)
    reads = _RecordingReads()

    def run(command: list[str], timeout: float | None = None) -> CompletedProcess[str]:
        if timeout is not None:
            raise TimeoutExpired(command, timeout)
        return reads(command)

    renderer = FFmpegRenderer()
    with (
        patch.object(renderer, "_run", side_effect=run),
        pytest.raises(RenderError, match="Recorder audio could not be read to the end"),
    ):
        renderer.render(plan)


@pytest.mark.parametrize(
    ("trailing_bytes", "succeeds"),
    [
        pytest.param(6, True, id="partial-header"),
        pytest.param(0, False, id="clean-end"),
        pytest.param(7, False, id="unread-frame"),
    ],
)
def test_ADTS_녹음_끝에_프레임_머리_일부만_남은_오류는_성공으로_처리한다(
    tmp_path: Path,
    trailing_bytes: int,
    succeeds: bool,
) -> None:
    # ADTS는 길이가 추정값이라 실제 녹음이 먼저 끝나도 정상이다. 끝에 남은 7바이트 미만에는 소리가 없다.
    recording = tmp_path / "REC.aac"
    recording.write_bytes(bytes(1_000 + trailing_bytes))
    session = RecordingSession("session-001", (AudioChunk(recording, 60, 48_000, 2, "aac", None),))
    output = tmp_path / "clip.mp4"
    reads = _RecordingReads((28.0, _REREAD_ERROR), last_packet="0,300\n700,300\n")

    if succeeds:
        assert _render_with(reads, RenderPlan(_video(), session, output, 30, 1)) == output
    else:
        with pytest.raises(RenderError, match="Recorder audio could not be read to the end"):
            _render_with(reads, RenderPlan(_video(), session, output, 30, 1))


_CAMERA_READ_ERROR = "[in#0/mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] Error during demuxing: Input/output error"
_UNREAD_VIDEO = "Source video could not be read to the end"


class _CameraReads:
    """카메라 입력의 오류를 남긴 렌더와, 카메라 입력만 다시 읽은 결과를 돌려주는 FFmpeg 대역."""

    def __init__(
        self,
        *,
        render_stderr: str = _CAMERA_READ_ERROR,
        render_returncode: int = 0,
        reread_stderr: str = _CAMERA_READ_ERROR,
        reread_returncode: int = 0,
    ) -> None:
        self.render_result = (render_returncode, render_stderr)
        self.reread_result = (reread_returncode, reread_stderr)
        self.renders: list[list[str]] = []
        self.rereads: list[list[str]] = []

    def __call__(self, command: list[str], timeout: float | None = None) -> CompletedProcess[str]:
        is_render = command[-1].endswith(".mp4")
        if is_render:
            Path(command[-1]).write_bytes(b"rendered")
        (self.renders if is_render else self.rereads).append(command)
        returncode, stderr = self.render_result if is_render else self.reread_result
        return CompletedProcess(command, returncode, "", stderr)


def _source_plan(tmp_path: Path, *, copy: bool = True) -> RenderPlan:
    """실제로 열 수 있는 원본 영상과 녹음의 렌더 계획."""

    source = tmp_path / "source" / "clip.mov"
    source.parent.mkdir()
    source.write_bytes(b"camera")
    recording = source.with_name("REC.wav")
    recording.write_bytes(b"recording")
    video = _copyable_video(path=source)
    session = replace(_session(), chunks=(AudioChunk(recording, 60, 48_000, 2, "pcm_s16le", None),))
    mode = VideoMode.AUTO if copy else VideoMode.ENCODE
    return build_render_plan(_matched(video), video, session, tmp_path / "replace", overwrite=True, video_mode=mode)


@pytest.mark.parametrize("copy", [pytest.param(True, id="copy"), pytest.param(False, id="encode")])
def test_렌더러는_열어_둔_원본_영상을_끝까지_읽을_수_없으면_결과를_공개하지_않는다(tmp_path: Path, copy: bool) -> None:
    # 볼륨이 분리되면 다시 연결돼도 열어 둔 파일은 읽을 수 없다. FFmpeg는 거기서 영상이 끝난 것으로 보고 0으로 끝난다.
    plan = _source_plan(tmp_path, copy=copy)
    plan.output_path.parent.mkdir()
    plan.output_path.write_bytes(b"original")
    reads = _CameraReads()

    with (
        patch("recordersync.render.reads_to_end", return_value=False),
        pytest.raises(RenderError, match=_UNREAD_VIDEO),
    ):
        _render_with(reads, plan)

    assert len(reads.renders) == 1
    assert plan.output_path.read_bytes() == b"original"
    assert list(plan.output_path.parent.iterdir()) == [plan.output_path]


def test_렌더러는_다시_읽을_때_나지_않는_카메라_오류를_읽기_실패로_본다(tmp_path: Path) -> None:
    plan = _source_plan(tmp_path)

    with pytest.raises(RenderError, match=_UNREAD_VIDEO):
        _render_with(_CameraReads(reread_stderr=""), plan)

    assert list(plan.output_path.parent.iterdir()) == []


@pytest.mark.usefixtures("stalling_ffmpeg")
@pytest.mark.parametrize("mode", [RenderMode.MIX, RenderMode.FALLBACK])
@pytest.mark.parametrize("repeats", [True, False])
def test_렌더러는_카메라_소리만_읽는_입력의_오류도_녹음이_아니라_원본_영상의_오류로_본다(
    tmp_path: Path, mode: RenderMode, repeats: bool
) -> None:
    plan = replace(_source_plan(tmp_path), mode=mode)
    stderr = _CAMERA_READ_ERROR.replace("in#0", "in#2")
    reads = _CameraReads(render_stderr=stderr, reread_stderr=_CAMERA_READ_ERROR if repeats else "")

    if repeats:
        assert _render_with(reads, plan).read_bytes() == b"rendered"
    else:
        with pytest.raises(RenderError, match=_UNREAD_VIDEO):
            _render_with(reads, plan)

    assert len(reads.rereads) == 1


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        pytest.param(0, _CAMERA_READ_ERROR, id="same-error"),
        pytest.param(1, "[null @ 0x1] cannot reread", id="unknown-failure"),
    ],
)
def test_렌더러는_다시_읽어도_오류가_나는_손상된_영상을_지금처럼_렌더한다(
    tmp_path: Path, returncode: int, stderr: str
) -> None:
    plan = _source_plan(tmp_path)
    reads = _CameraReads(reread_returncode=returncode, reread_stderr=stderr)

    assert _render_with(reads, plan).read_bytes() == b"rendered"

    assert len(reads.rereads) == 1


@pytest.mark.parametrize("mode", RenderMode)
def test_렌더러는_카메라_오류를_확인할_때_렌더가_읽은_스트림만_같은_입력으로_다시_읽는다(
    tmp_path: Path, mode: RenderMode
) -> None:
    plan = replace(_source_plan(tmp_path), mode=mode)
    reads = _CameraReads()

    _render_with(reads, plan)

    [render], [reread] = reads.renders, reads.rereads
    camera_input = render[render.index("-fflags") : render.index("-i") + 2]
    mapped = [reread[index + 1] for index, argument in enumerate(reread) if argument == "-map"]
    assert reread[reread.index("-fflags") : reread.index("-i") + 2] == camera_input
    assert mapped == (["0:v:0"] if mode is RenderMode.REPLACE else ["0:v:0", "0:a:0"])


@pytest.mark.parametrize(
    "stderr",
    [
        pytest.param("", id="clean"),
        pytest.param("[vist#0:0/h264 @ 0x1] [dec:h264 @ 0x2] Error submitting packet to decoder", id="decoder"),
    ],
)
def test_렌더러는_카메라_입력_오류가_없으면_원본_영상을_다시_읽지_않는다(tmp_path: Path, stderr: str) -> None:
    plan = _source_plan(tmp_path)
    reads = _CameraReads(render_stderr=stderr)

    with patch("recordersync.render.reads_to_end") as reads_to_end:
        assert _render_with(reads, plan).read_bytes() == b"rendered"

    reads_to_end.assert_not_called()
    assert reads.rereads == []


def test_렌더러는_원본_영상을_읽지_못한_하드웨어_렌더를_libx265로_다시_시도하지_않는다(tmp_path: Path) -> None:
    # 영상의 머리를 읽지 못한 FFmpeg는 카메라 입력의 오류 없이 스트림이 없다는 문구만 남기고 실패한다.
    plan = _source_plan(tmp_path, copy=False)
    reads = _CameraReads(render_stderr="Stream map '' matches no streams.", render_returncode=1)

    with (
        patch("recordersync.render.is_still_readable", return_value=False),
        pytest.raises(RenderError, match=_UNREAD_VIDEO),
    ):
        _render_with(reads, plan)

    assert len(reads.renders) == 1


def test_렌더러는_렌더를_시작할_때_없는_원본_영상을_libx265로_다시_시도하지_않는다(tmp_path: Path) -> None:
    plan = _source_plan(tmp_path, copy=False)
    plan.video.path.unlink()
    reads = _CameraReads(
        render_stderr="[in#0 @ 0x1] Error opening input: No such file or directory", render_returncode=1
    )

    with pytest.raises(RenderError, match=_UNREAD_VIDEO):
        _render_with(reads, plan)

    assert len(reads.renders) == 1


def test_렌더러는_libx265_렌더에서도_원본_영상을_끝까지_읽었는지_확인한다(tmp_path: Path) -> None:
    plan = _source_plan(tmp_path, copy=False)
    reads = _CameraReads(reread_stderr="")
    renderer = FFmpegRenderer()

    def run(command: list[str], timeout: float | None = None) -> CompletedProcess[str]:
        if "hevc_videotoolbox" in command:
            return CompletedProcess(command, 1, "", "hardware failed")
        return reads(command, timeout)

    with patch.object(renderer, "_run", side_effect=run), pytest.raises(RenderError, match=_UNREAD_VIDEO):
        renderer.render(plan)

    assert "libx265" in reads.renders[0]


def test_렌더러는_음량_안전_렌더에서_원본_영상을_읽지_못하면_음량_보고서와_함께_실패한다(tmp_path: Path) -> None:
    analyzer = MagicMock(spec=FFmpegAudioAnalyzer)
    analyzer.measure_render_input.return_value = _audio_metrics(integrated_loudness_lufs=-20.0, true_peak_dbtp=-6.0)
    renderer = FFmpegRenderer(audio_analyzer=analyzer)
    plan = replace(_source_plan(tmp_path), audio_level_policy=_audio_level_policy())

    with (
        patch.object(renderer, "_run", side_effect=_CameraReads(reread_stderr="")),
        pytest.raises(AudioLevelRenderError, match=_UNREAD_VIDEO) as error,
    ):
        renderer.render_with_report(plan)

    assert error.value.report.validation_failures[0].startswith(f"render error: {_UNREAD_VIDEO}")
    analyzer.measure_output.assert_not_called()


def _stalled_when(stalled: Callable[[list[str]], bool]) -> Callable[..., CompletedProcess[str]]:
    """stalled에 맞는 명령은 쓰던 출력을 남긴 채 멈추고, 나머지는 카메라 읽기 오류를 남기며 끝나는 FFmpeg 대역."""

    def run(command: list[str], *, timeout: float | None = None) -> CompletedProcess[str]:
        if command[-1].endswith(".mp4") and "-movflags" in command:
            Path(command[-1]).write_bytes(b"partial")
        if stalled(command):
            raise CommandStalledError
        return CompletedProcess(command, 0, "", _CAMERA_READ_ERROR)

    return run


@pytest.mark.parametrize("copy", [pytest.param(True, id="copy"), pytest.param(False, id="encode")])
@pytest.mark.parametrize("stalled_output", ["mp4", "null"], ids=["render", "video-check"])
def test_렌더러는_멈춘_FFmpeg를_libx265로_다시_시도하지_않고_기존_결과를_보존한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy: bool, stalled_output: str
) -> None:
    plan = _source_plan(tmp_path, copy=copy)
    plan.output_path.parent.mkdir()
    plan.output_path.write_bytes(b"original")
    run = MagicMock(side_effect=_stalled_when(lambda command: ("null" in command) == (stalled_output == "null")))
    monkeypatch.setattr("recordersync.render.run_command", run)

    with pytest.raises(RenderStalledError, match=re.escape(STALLED_REASON)):
        FFmpegRenderer().render(plan)

    assert run.call_count == (1 if stalled_output == "mp4" else 2)
    assert plan.output_path.read_bytes() == b"original"
    assert list(plan.output_path.parent.iterdir()) == [plan.output_path]


@pytest.mark.parametrize("stalled_step", ["input-analysis", "render", "output-analysis"])
def test_음량_안전_렌더는_어느_단계에서_멈춰도_사유와_음량_보고서를_함께_남긴다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stalled_step: str
) -> None:
    plan = replace(_source_plan(tmp_path), audio_level_policy=_audio_level_policy())
    analyzer = FFmpegAudioAnalyzer()
    metrics = _audio_metrics(integrated_loudness_lufs=-20.0, true_peak_dbtp=-6.0)
    if stalled_step != "input-analysis":
        monkeypatch.setattr(analyzer, "measure_render_input", lambda *arguments: metrics)
    stalls = {
        "input-analysis": lambda command: "null" in command,
        "render": lambda command: "-movflags" in command,
        "output-analysis": lambda command: command[0] == "ffprobe",
    }
    monkeypatch.setattr("recordersync.render.run_command", _stalled_when(stalls[stalled_step]))
    monkeypatch.setattr("recordersync.render.reads_to_end", lambda source: True)

    with pytest.raises(AudioLevelRenderError) as error:
        FFmpegRenderer(audio_analyzer=analyzer).render_with_report(plan)

    assert str(error.value) == STALLED_REASON
    assert STALLED_REASON in error.value.report.validation_failures[0]
    assert list(plan.output_path.parent.iterdir()) == []
