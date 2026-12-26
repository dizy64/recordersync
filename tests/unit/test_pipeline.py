"""배치 분석·렌더 오케스트레이션 단위 테스트."""

from __future__ import annotations

import os
import unicodedata
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import numpy as np
import pytest

from recordersync.audio_levels import (
    AudioLevelMetrics,
    AudioLevelPolicy,
    AudioLevelReport,
    OutputChannelLayout,
    decide_static_gain,
)
from recordersync.matching import FeatureTimeline, MatchOptions
from recordersync.media import FFmpegTools, VideoInfo
from recordersync.mix_analysis import (
    FFmpegMixAnalyzer,
    MixProfile,
    MixRecommendation,
    MixSourceMetrics,
)
from recordersync.models import (
    AudioChunk,
    AudioMatch,
    AudioMatchSegment,
    MatchStatus,
    RecordingSession,
)
from recordersync.pipeline import (
    AnalysisBundle,
    RecorderSyncPipeline,
    is_renderable_match,
    plan_video_processing,
)
from recordersync.render import (
    DEFAULT_MIX_POLICY,
    AudioLevelRenderError,
    FFmpegRenderer,
    MixPolicy,
    RenderedOutput,
    RenderError,
    RenderMode,
)
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoMode,
    VideoProcessingDecision,
    copy_unavailable_message,
)


def _features() -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(21)
    video = rng.normal(size=(6, 100)).astype(np.float32)
    video = (video - video.mean(axis=1, keepdims=True)) / video.std(axis=1, keepdims=True)
    session = rng.normal(scale=0.02, size=(6, 700)).astype(np.float32)
    session[:, 250:350] += video
    session = (session - session.mean(axis=1, keepdims=True)) / session.std(axis=1, keepdims=True)
    return video, session


def test_렌더_대상_정책은_상태와_모드와_추천_기준을_함께_판단한다() -> None:
    matched = AudioMatch(Path("full.mov"), 100, MatchStatus.MATCHED)
    safe_partial = AudioMatch(
        Path("safe.mov"),
        100,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(AudioMatchSegment("session-001", 10, 20, 30, confidence=0.9),),
    )
    held_partial = AudioMatch(
        Path("held.mov"),
        100,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(AudioMatchSegment("session-001", 10, 20, 5, confidence=0.9),),
    )
    unmatched = AudioMatch(Path("none.mov"), 100, MatchStatus.UNMATCHED)
    ambiguous = AudioMatch(Path("ambiguous.mov"), 100, MatchStatus.AMBIGUOUS)
    error_match = AudioMatch(Path("error.mov"), 100, MatchStatus.ERROR, reason="Test error")

    cases = (
        ("전체 일치", matched, RenderMode.REPLACE, True, True),
        ("일반 폴백 부분 일치", safe_partial, RenderMode.FALLBACK, False, True),
        ("추천된 부분 일치", safe_partial, RenderMode.FALLBACK, True, True),
        ("보류된 부분 일치", held_partial, RenderMode.FALLBACK, True, False),
        ("폴백이 아닌 부분 일치", safe_partial, RenderMode.MIX, False, False),
        ("불일치", unmatched, RenderMode.FALLBACK, False, False),
        ("모호한 일치", ambiguous, RenderMode.FALLBACK, False, False),
        ("오류 상태", error_match, RenderMode.FALLBACK, False, False),
    )

    for label, match, mode, recommended_only, expected in cases:
        actual = is_renderable_match(match, mode, recommended_only=recommended_only)
        assert actual is expected, label


def test_파이프라인_분석은_세션을_찾고_영상과_매칭한다(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    video_dir = tmp_path / "video"
    audio_dir.mkdir()
    video_dir.mkdir()
    audio_path = audio_dir / "REC_001.wav"
    video_path = video_dir / "clip.mov"
    audio_path.touch()
    video_path.touch()
    video_features, session_features = _features()

    tools = MagicMock(spec=FFmpegTools)
    tools.probe_audio.return_value = AudioChunk(audio_path, 35, 48_000, 2, "pcm_f32le", None)
    tools.build_session_timeline.return_value = FeatureTimeline("session-001", session_features, 0.05)
    tools.probe_video.return_value = VideoInfo(video_path, 5, 3840, 2160, True, "bt709")
    tools.extract_features.return_value = video_features
    selection_callback = MagicMock()
    progress_callback = MagicMock()

    bundle = RecorderSyncPipeline(tools=tools).analyze(
        video_dir,
        audio_dir,
        match_options=MatchOptions(min_confidence=0.7),
        selection_callback=selection_callback,
        progress_callback=progress_callback,
    )

    assert len(bundle.sessions) == 1
    assert bundle.matches[0].status is MatchStatus.MATCHED
    assert bundle.matches[0].external_start_seconds == 12.5
    assert selection_callback.call_args_list == [
        call("audio", (audio_path,)),
        call("video", (video_path,)),
    ]
    assert progress_callback.call_args_list == [
        call("audio", 0, 1, ""),
        call("audio", 1, 1, "session-001"),
        call("match", 0, 1, ""),
        call("match", 1, 1, "clip.mov"),
    ]


def _session_accumulations(root: Path, video_count: int) -> int:
    """영상 여러 개를 분석하는 동안 세션 전체 길이의 누적합을 구한 횟수."""
    audio_dir = root / "audio"
    video_dir = root / "video"
    audio_dir.mkdir(parents=True)
    video_dir.mkdir()
    (audio_dir / "REC_001.wav").touch()
    for index in range(video_count):
        (video_dir / f"clip-{index}.mov").touch()
    video_features, session_features = _features()
    tools = MagicMock(spec=FFmpegTools)
    tools.probe_audio.return_value = AudioChunk(audio_dir / "REC_001.wav", 35, 48_000, 2, "pcm_f32le", None)
    tools.build_session_timeline.return_value = FeatureTimeline("session-001", session_features, 0.05)
    tools.probe_video.side_effect = lambda path: VideoInfo(path, 5, 3840, 2160, True, "bt709")
    tools.extract_features.return_value = video_features

    with patch.object(np, "cumsum", wraps=np.cumsum) as cumsum:
        bundle = RecorderSyncPipeline(tools=tools).analyze(
            video_dir, audio_dir, match_options=MatchOptions(min_confidence=0.7)
        )

    assert [match.status for match in bundle.matches] == [MatchStatus.MATCHED] * video_count
    return sum(args[0].shape[-1] == session_features.shape[1] for args, _ in cumsum.call_args_list)


def test_파이프라인_분석은_여러_영상에_세션_계산을_한_번만_한다(tmp_path: Path) -> None:
    single = _session_accumulations(tmp_path / "single", video_count=1)

    assert single > 0
    assert _session_accumulations(tmp_path / "multiple", video_count=3) == single


def test_오디오_폴더를_생략한_분석은_같은_폴더의_AppleDouble_파일을_probe하지_않는다(tmp_path: Path) -> None:
    # CLI는 --audio-dir을 생략하면 VIDEO_DIR를 오디오 폴더로도 넘긴다.
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    audio_path = media_dir / "REC_001.WAV"
    video_path = media_dir / "clip.mov"
    for path in (audio_path, video_path, media_dir / "._REC_001.WAV", media_dir / "._clip.mov"):
        path.touch()
    video_features, session_features = _features()
    tools = MagicMock(spec=FFmpegTools)
    tools.probe_audio.return_value = AudioChunk(audio_path, 35, 48_000, 2, "pcm_f32le", None)
    tools.build_session_timeline.return_value = FeatureTimeline("session-001", session_features, 0.05)
    tools.probe_video.return_value = VideoInfo(video_path, 5, 3840, 2160, True, "bt709")
    tools.extract_features.return_value = video_features
    selection_callback = MagicMock()

    bundle = RecorderSyncPipeline(tools=tools).analyze(
        media_dir,
        media_dir,
        match_options=MatchOptions(min_confidence=0.7),
        selection_callback=selection_callback,
    )

    assert selection_callback.call_args_list == [
        call("audio", (audio_path,)),
        call("video", (video_path,)),
    ]
    tools.probe_audio.assert_called_once_with(audio_path)
    tools.probe_video.assert_called_once_with(video_path)
    assert [(match.video_path, match.status) for match in bundle.matches] == [(video_path, MatchStatus.MATCHED)]


def test_파이프라인은_카메라_오디오가_없는_영상을_오류로_표시한다(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    video_dir = tmp_path / "video"
    audio_dir.mkdir()
    video_dir.mkdir()
    audio_path = audio_dir / "REC.wav"
    video_path = video_dir / "silent.mov"
    audio_path.touch()
    video_path.touch()
    tools = MagicMock(spec=FFmpegTools)
    tools.probe_audio.return_value = AudioChunk(audio_path, 30, 48_000, 2, "pcm_s24le", None)
    tools.build_session_timeline.return_value = FeatureTimeline(
        "session-001", np.ones((6, 200), dtype=np.float32), 0.05
    )
    tools.probe_video.return_value = VideoInfo(video_path, 5, 1920, 1080, False)

    bundle = RecorderSyncPipeline(tools=tools).analyze(video_dir, audio_dir)

    assert bundle.matches[0].status is MatchStatus.ERROR
    assert "Camera audio" in (bundle.matches[0].reason or "")
    tools.extract_features.assert_not_called()


def test_파이프라인_처리는_매칭된_영상만_렌더링한다(tmp_path: Path) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 2, "pcm_s24le", None),),
    )
    bundle = AnalysisBundle(
        sessions=(session,),
        videos=(video,),
        matches=(
            AudioMatch(
                video.path,
                5,
                MatchStatus.MATCHED,
                session_id=session.id,
                external_start_seconds=3,
            ),
            AudioMatch(Path("other.mov"), 5, MatchStatus.AMBIGUOUS),
        ),
    )
    renderer = MagicMock(spec=FFmpegRenderer)
    expected = tmp_path / "final_clip_synced.mp4"
    renderer.render_with_report.return_value = RenderedOutput(expected)
    progress_callback = MagicMock()

    report = RecorderSyncPipeline(renderer=renderer).process(
        bundle,
        tmp_path,
        mode=RenderMode.MIX,
        camera_audio_volume=0.08,
        external_audio_volume=0.7,
        external_highpass_hz=0,
        output_prefix="final_",
        output_suffix="_synced",
        progress_callback=progress_callback,
    )

    assert renderer.render_with_report.call_count == 1
    plan = renderer.render_with_report.call_args.args[0]
    assert plan.mode is RenderMode.MIX
    assert plan.camera_audio_volume == 0.08
    assert plan.external_audio_volume == 0.7
    assert plan.external_highpass_hz is None
    assert plan.audio_level_policy == AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5)
    assert plan.output_path == expected
    assert report.matches[0].output_path == expected
    assert report.matches[1].status is MatchStatus.AMBIGUOUS
    assert progress_callback.call_args_list == [
        call("render", 0, 1, ""),
        call("render", 1, 1, "clip.mov"),
    ]


def test_파이프라인_믹스는_카메라를_주음원으로_두는_보수적인_기본값을_사용한다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render_with_report.return_value = RenderedOutput(tmp_path / "clip.mp4")

    RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
    )

    plan = renderer.render_with_report.call_args.args[0]
    assert plan.camera_audio_volume == pytest.approx(1.0)
    assert plan.external_audio_volume == pytest.approx(10 ** (-12 / 20))
    assert plan.external_highpass_hz == pytest.approx(80)
    assert plan.audio_level_policy == AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5)


def test_파이프라인_믹스는_분석기가_제안한_정책을_같은_렌더_경로에_전달한다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render_with_report.return_value = RenderedOutput(tmp_path / "clip.mp4")
    suggested_policy = MixPolicy(
        camera_audio_volume=1.0,
        external_audio_volume=0.2,
        external_highpass_hz=100,
        audio_level_policy=AudioLevelPolicy(
            target_lufs=-18,
            maximum_true_peak_dbtp=-2,
            output_channel_layout=OutputChannelLayout.STEREO,
            loudness_tolerance_lu=0.5,
        ),
    )

    RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
        mix_policy=suggested_policy,
    )

    plan = renderer.render_with_report.call_args.args[0]
    assert plan.camera_audio_volume == pytest.approx(1.0)
    assert plan.external_audio_volume == pytest.approx(0.2)
    assert plan.external_highpass_hz == pytest.approx(100)
    assert plan.audio_level_policy == suggested_policy.audio_level_policy


def test_파이프라인_자동_mix는_영상별_추천_정책을_렌더하고_리포트에_연결한다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    source_levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 5, "float_analysis")
    source = MixSourceMetrics(source_levels, 0.2, 1_300, 0.8, -18)
    policy = MixPolicy(
        camera_audio_volume=1.0,
        external_audio_volume=0.2,
        external_highpass_hz=100,
        audio_level_policy=AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5),
    )
    recommendation = MixRecommendation(
        camera=source,
        external=source,
        policy=policy,
        external_gain_db=-13.9794,
        reasons=("측정 기반 보수 감쇠",),
    )
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    mix_analyzer.recommend.return_value = recommendation
    renderer = MagicMock(spec=FFmpegRenderer)
    output = tmp_path / "clip.mp4"
    renderer.render_with_report.return_value = RenderedOutput(output)

    report = RecorderSyncPipeline(renderer=renderer, mix_analyzer=mix_analyzer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
    )

    analysis_plan = mix_analyzer.recommend.call_args.args[0]
    assert analysis_plan.mode is RenderMode.MIX
    rendered_plan = renderer.render_with_report.call_args.args[0]
    assert rendered_plan.camera_audio_volume == pytest.approx(1.0)
    assert rendered_plan.external_audio_volume == pytest.approx(0.2)
    assert rendered_plan.external_highpass_hz == pytest.approx(100)
    assert report.matches[0].output_path == output
    assert report.mix_recommendations[0] is not None
    assert report.mix_recommendations[0].applied


def test_파이프라인_자동_mix_추천_전용은_분석만_하고_렌더하지_않는다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    source_levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 5, "float_analysis")
    source = MixSourceMetrics(source_levels, 0.2, 1_300, 0.8, -18)
    recommendation = MixRecommendation(
        camera=source,
        external=source,
        policy=MixPolicy(
            camera_audio_volume=1.0,
            external_audio_volume=10 ** (-12 / 20),
            external_highpass_hz=80,
            audio_level_policy=AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5),
        ),
        external_gain_db=-12,
        reasons=("측정 기반 보수 감쇠",),
    )
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    mix_analyzer.recommend.return_value = recommendation
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer, mix_analyzer=mix_analyzer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
        recommend_mix_only=True,
    )

    mix_analyzer.recommend.assert_called_once()
    renderer.render.assert_not_called()
    renderer.render_with_report.assert_not_called()
    assert report.matches[0].status is MatchStatus.MATCHED
    assert report.matches[0].output_path == tmp_path / "clip.mp4"
    assert report.mix_recommendations == (recommendation,)


def _late_camera_audio_bundle(recording_seconds: float) -> AnalysisBundle:
    # 카메라 오디오가 0.5초 늦게 시작하므로 녹음 3초부터 일치한 10초 영상은 녹음 2.5초부터 12.5초까지 읽는다.
    video = VideoInfo(Path("clip.mov"), 10, 3840, 2160, True, audio_channels=2, audio_start_seconds=0.5)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), recording_seconds, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        10,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
        confidence=0.9,
        segments=(AudioMatchSegment(session.id, 0, 3, 10, confidence=0.9),),
    )
    return AnalysisBundle((session,), (video,), (match,))


def _passing_mix_recommendation() -> MixRecommendation:
    source_levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 10, "float_analysis")
    source = MixSourceMetrics(source_levels, 0.2, 1_300, 0.8, -18)
    return MixRecommendation(
        camera=source,
        external=source,
        policy=DEFAULT_MIX_POLICY,
        external_gain_db=-12,
        reasons=("측정 기반 보수 감쇠",),
    )


def test_파이프라인_자동_mix_추천은_늦게_시작한_카메라_오디오에서_실제로_읽는_녹음_끝까지만_요구한다(
    tmp_path: Path,
) -> None:
    recommendation = _passing_mix_recommendation()
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    mix_analyzer.recommend.return_value = recommendation

    report = RecorderSyncPipeline(renderer=MagicMock(spec=FFmpegRenderer), mix_analyzer=mix_analyzer).process(
        _late_camera_audio_bundle(12.5),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
        recommend_mix_only=True,
    )

    analysis_plan = mix_analyzer.recommend.call_args.args[0]
    assert analysis_plan.external_placements[0].seek_seconds == pytest.approx(2.5)
    assert report.matches[0].status is MatchStatus.MATCHED
    assert report.mix_recommendations == (recommendation,)


def test_파이프라인_자동_mix_추천은_실제로_읽는_녹음_끝보다_짧은_녹음을_영상별_오류로_남긴다(
    tmp_path: Path,
) -> None:
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)

    report = RecorderSyncPipeline(renderer=MagicMock(spec=FFmpegRenderer), mix_analyzer=mix_analyzer).process(
        _late_camera_audio_bundle(12.49),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
        recommend_mix_only=True,
    )

    mix_analyzer.recommend.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.mix_recommendations == (
        MixRecommendation.failed("analysis setup error: render segment exceeds recording session duration"),
    )


def test_파이프라인_자동_mix_분석_실패는_영상별_오류로_격리한다(tmp_path: Path) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    failure = MixRecommendation.failed("external analysis error: invalid frame")
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    mix_analyzer.recommend.return_value = failure
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer, mix_analyzer=mix_analyzer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
    )

    renderer.render_with_report.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].reason == "Automatic mix analysis failed"
    assert report.mix_recommendations == (failure,)


@pytest.mark.parametrize(
    ("video_channels", "external_channels", "failure"),
    (
        (3, 1, "analysis setup error: mix mode supports mono or stereo camera audio"),
        (2, 3, "analysis setup error: mix mode supports mono or stereo recorder audio"),
    ),
)
def test_파이프라인_자동_mix는_다채널_입력을_영상별_실패로_격리한다(
    tmp_path: Path,
    video_channels: int,
    external_channels: int,
    failure: str,
) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=video_channels)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, external_channels, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer, mix_analyzer=mix_analyzer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
    )

    mix_analyzer.recommend.assert_not_called()
    renderer.render_with_report.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    recommendation = report.mix_recommendations[0]
    assert recommendation is not None
    assert recommendation.failures == (failure,)


def test_파이프라인_자동_mix_렌더_실패는_추천_상태와_구분한다(tmp_path: Path) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True, audio_channels=2)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    source_levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 5, "float_analysis")
    source = MixSourceMetrics(source_levels, 0.2, 1_300, 0.8, -18)
    recommendation = MixRecommendation(
        camera=source,
        external=source,
        policy=MixPolicy(
            camera_audio_volume=1.0,
            external_audio_volume=10 ** (-12 / 20),
            external_highpass_hz=80,
            audio_level_policy=AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5),
        ),
        external_gain_db=-12,
        reasons=("측정 기반 보수 감쇠",),
    )
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    mix_analyzer.recommend.return_value = recommendation
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render_with_report.side_effect = RuntimeError("final AAC validation failed")

    report = RecorderSyncPipeline(renderer=renderer, mix_analyzer=mix_analyzer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
    )

    assert report.matches[0].status is MatchStatus.ERROR
    failed_recommendation = report.mix_recommendations[0]
    assert failed_recommendation is not None
    assert failed_recommendation.failures == ("final AAC validation failed",)
    assert report.to_dict()["matches"][0]["mix_recommendation"]["status"] == "application_error"


@pytest.mark.parametrize(
    ("mode", "mix_profile", "recommend_mix_only", "mix_policy", "error"),
    (
        (
            RenderMode.REPLACE,
            MixProfile.AUTO,
            False,
            None,
            "automatic mix analysis requires mix mode",
        ),
        (
            RenderMode.MIX,
            MixProfile.AUTO,
            False,
            DEFAULT_MIX_POLICY,
            "automatic mix analysis cannot be combined with manual mix options",
        ),
        (
            RenderMode.MIX,
            MixProfile.CONSERVATIVE,
            True,
            None,
            "mix recommendation-only processing requires the auto profile",
        ),
    ),
)
def test_파이프라인은_직접_호출에서도_자동_mix_옵션_조합을_검증한다(
    tmp_path: Path,
    mode: RenderMode,
    mix_profile: MixProfile,
    recommend_mix_only: bool,
    mix_policy: MixPolicy | None,
    error: str,
) -> None:
    with pytest.raises(ValueError, match=error):
        RecorderSyncPipeline().process(
            AnalysisBundle((), (), ()),
            tmp_path,
            mode=mode,
            mix_profile=mix_profile,
            recommend_mix_only=recommend_mix_only,
            mix_policy=mix_policy,
        )


def test_파이프라인은_음량_안전_결과를_영상별_리포트에_연결한다(tmp_path: Path) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 2, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    policy = AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5)
    input_metrics = AudioLevelMetrics(2, 48_000, -20, 7, -8.1, -8, 5, "pcm_f32le")
    output_metrics = AudioLevelMetrics(2, 48_000, -16.1, 7, -1.2, -1.1, 5, "aac")
    audio_levels = AudioLevelReport(
        policy,
        input_metrics,
        decide_static_gain(input_metrics, policy),
        output_metrics,
    )
    renderer = MagicMock(spec=FFmpegRenderer)
    output = tmp_path / "clip.mp4"
    renderer.render_with_report.return_value = RenderedOutput(output, audio_levels)

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        audio_level_policy=policy,
    )

    renderer.render.assert_not_called()
    plan = renderer.render_with_report.call_args.args[0]
    assert plan.audio_level_policy is policy
    assert report.matches[0].output_path == output
    assert report.audio_levels == (audio_levels,)
    assert report.to_dict()["matches"][0]["audio_levels"]["validation"]["passed"]


def test_파이프라인은_음량_검증_실패를_오류로_기록하고_보고서를_남긴다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 1, "pcm_f32le", None),),
    )
    match = AudioMatch(
        video.path,
        5,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    policy = AudioLevelPolicy(-16, -1, OutputChannelLayout.MONO, 0.5)
    input_metrics = AudioLevelMetrics(1, 48_000, -20, 7, -0.1, 0, 5, "pcm_f32le")
    audio_levels = AudioLevelReport(
        policy,
        input_metrics,
        decide_static_gain(input_metrics, policy),
        validation_failures=("loudness target conflicts with true-peak ceiling",),
    )
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render_with_report.side_effect = AudioLevelRenderError(
        "Loudness target conflicts with true-peak ceiling",
        audio_levels,
    )

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        audio_level_policy=policy,
    )

    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].output_path is None
    assert report.audio_levels == (audio_levels,)


def test_파이프라인_폴백은_부분_매칭의_다중_구간을_렌더링한다(tmp_path: Path) -> None:
    video = VideoInfo(Path("clip.mov"), 10, 1920, 1080, True)
    first_session = RecordingSession(
        "session-001",
        (AudioChunk(Path("first.wav"), 20, 48_000, 2, "pcm_s24le", None),),
    )
    second_session = RecordingSession(
        "session-002",
        (AudioChunk(Path("second.wav"), 20, 48_000, 2, "pcm_s24le", None),),
    )
    match = AudioMatch(
        video.path,
        10,
        MatchStatus.PARTIAL,
        segments=(
            AudioMatchSegment(first_session.id, 1, 3, 3, confidence=0.9),
            AudioMatchSegment(second_session.id, 7, 4, 2, confidence=0.85),
        ),
    )
    bundle = AnalysisBundle((first_session, second_session), (video,), (match,))
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render.return_value = tmp_path / "clip.mp4"

    report = RecorderSyncPipeline(renderer=renderer).process(
        bundle,
        tmp_path,
        mode=RenderMode.FALLBACK,
        camera_audio_volume=None,
    )

    plan = renderer.render.call_args.args[0]
    assert plan.camera_audio_volume == pytest.approx(1.0)
    assert [segment.session.id for segment in plan.segments] == ["session-001", "session-002"]
    assert report.matches[0].status is MatchStatus.PARTIAL
    assert report.matches[0].output_path == tmp_path / "clip.mp4"


def test_파이프라인은_전체와_추천된_부분_매칭만_폴백으로_렌더링한다(
    tmp_path: Path,
) -> None:
    full_video = VideoInfo(Path("full.mov"), 100, 1920, 1080, True)
    safe_video = VideoInfo(Path("safe.mov"), 100, 1920, 1080, True)
    held_video = VideoInfo(Path("held.mov"), 1_000, 1920, 1080, True)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("recording.wav"), 1_200, 48_000, 2, "pcm_s24le", None),),
    )
    full_match = AudioMatch(
        full_video.path,
        full_video.duration_seconds,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=100,
    )
    safe_match = AudioMatch(
        safe_video.path,
        safe_video.duration_seconds,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(AudioMatchSegment(session.id, 10, 20, 30, confidence=0.9),),
    )
    held_match = AudioMatch(
        held_video.path,
        held_video.duration_seconds,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(AudioMatchSegment(session.id, 10, 20, 40, confidence=0.9),),
    )
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render.side_effect = (tmp_path / "full.mp4", tmp_path / "safe.mp4")

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle(
            (session,),
            (full_video, safe_video, held_video),
            (full_match, safe_match, held_match),
        ),
        tmp_path,
        mode=RenderMode.FALLBACK,
        recommended_only=True,
    )

    assert [call.args[0].video.path for call in renderer.render.call_args_list] == [
        full_video.path,
        safe_video.path,
    ]
    assert report.matches[0].output_path == tmp_path / "full.mp4"
    assert report.matches[1].output_path == tmp_path / "safe.mp4"
    assert report.matches[2].output_path is None


def test_파이프라인은_폴백_모드가_아니면_부분_매칭을_렌더링하지_않는다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 10, 1920, 1080, True)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("first.wav"), 20, 48_000, 2, "pcm_s24le", None),),
    )
    match = AudioMatch(
        video.path,
        10,
        MatchStatus.PARTIAL,
        segments=(AudioMatchSegment(session.id, 1, 3, 3, confidence=0.9),),
    )
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.REPLACE,
    )

    renderer.render.assert_not_called()
    assert report.matches[0].output_path is None


def test_파이프라인은_세션_범위를_넘는_부분_구간을_영상별_오류로_기록한다(
    tmp_path: Path,
) -> None:
    video = VideoInfo(Path("clip.mov"), 10, 1920, 1080, True)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("first.wav"), 20, 48_000, 2, "pcm_s24le", None),),
    )
    match = AudioMatch(
        video.path,
        10,
        MatchStatus.PARTIAL,
        segments=(AudioMatchSegment(session.id, 1, 18, 5, confidence=0.9),),
    )
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (video,), (match,)),
        tmp_path,
        mode=RenderMode.FALLBACK,
    )

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].reason == "render segment exceeds recording session duration"


def test_파이프라인은_없는_세션_오류들을_한국어_리포트로_제공한다(tmp_path: Path) -> None:
    matched_video = VideoInfo(Path("matched.mov"), 10, 1920, 1080, True)
    partial_video = VideoInfo(Path("partial.mov"), 10, 1920, 1080, True)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("first.wav"), 20, 48_000, 2, "pcm_s24le", None),),
    )
    matched = AudioMatch(
        matched_video.path,
        10,
        MatchStatus.MATCHED,
        session_id="missing-session",
        external_start_seconds=3,
    )
    partial = AudioMatch(
        partial_video.path,
        10,
        MatchStatus.PARTIAL,
        segments=(AudioMatchSegment("missing-session", 1, 3, 3, confidence=0.9),),
    )
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle(
            (session,),
            (matched_video, partial_video),
            (matched, partial),
        ),
        tmp_path,
        mode=RenderMode.FALLBACK,
    )

    renderer.render.assert_not_called()
    assert [match.status for match in report.matches] == [MatchStatus.ERROR, MatchStatus.ERROR]
    assert [match["reason"] for match in report.to_dict()["matches"]] == [
        "매칭이 제공된 녹음 세션에 속하지 않습니다.",
        "매칭이 제공된 녹음 세션들에 속하지 않습니다.",
    ]


def test_파이프라인은_영상_메타데이터_누락을_한국어_오류로_기록한다(tmp_path: Path) -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("first.wav"), 20, 48_000, 2, "pcm_s24le", None),),
    )
    match = AudioMatch(
        Path("missing-video.mov"),
        10,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=3,
    )
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(
        AnalysisBundle((session,), (), (match,)),
        tmp_path,
    )

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.to_dict()["matches"][0]["reason"] == "매칭 결과에 렌더 메타데이터가 없습니다."


def _copy_bundle(**video_overrides: object) -> tuple[AnalysisBundle, VideoInfo]:
    video = VideoInfo(
        Path("clip.mov"),
        5,
        3840,
        2160,
        True,
        color_transfer="bt709",
        audio_channels=2,
        container_format="mov,mp4,m4a,3gp,3g2,mj2",
        video_codec="hevc",
        video_codec_tag="hvc1",
        color_primaries="bt709",
        color_space="bt709",
    )
    video = replace(video, **video_overrides)  # type: ignore[arg-type]
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 30, 48_000, 2, "pcm_s24le", None),),
    )
    bundle = AnalysisBundle(
        sessions=(session,),
        videos=(video,),
        matches=(
            AudioMatch(video.path, 5, MatchStatus.MATCHED, session_id=session.id, external_start_seconds=3),
            AudioMatch(Path("other.mov"), 5, MatchStatus.UNMATCHED),
        ),
    )
    return bundle, video


def test_파이프라인_처리는_기본_자동_판정으로_원본_영상을_복사하고_리포트에_남긴다(tmp_path: Path) -> None:
    bundle, _ = _copy_bundle()
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render.return_value = tmp_path / "clip.mp4"

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path)

    plan = renderer.render.call_args.args[0]
    expected = VideoProcessingDecision(VideoMode.AUTO, VideoMethod.COPY, VideoDecisionReason.COMPATIBLE_STREAM)
    assert plan.video_processing == expected
    assert report.video_processing == (expected, None)


def test_파이프라인_처리는_인코딩_요청을_렌더_계획에_전달한다(tmp_path: Path) -> None:
    bundle, _ = _copy_bundle()
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render.return_value = tmp_path / "clip.mp4"

    RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path, video_mode=VideoMode.ENCODE)

    plan = renderer.render.call_args.args[0]
    assert plan.video_processing.method is VideoMethod.ENCODE
    assert plan.video_processing.reason is VideoDecisionReason.ENCODE_REQUESTED


def test_파이프라인_복사_요청은_복사할_수_없는_영상을_렌더하지_않고_영상별_오류로_남긴다(tmp_path: Path) -> None:
    bundle, _ = _copy_bundle(has_display_transform=True)
    renderer = MagicMock(spec=FFmpegRenderer)
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)

    report = RecorderSyncPipeline(renderer=renderer, mix_analyzer=mix_analyzer).process(
        bundle,
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
        video_mode=VideoMode.COPY,
    )

    renderer.render_with_report.assert_not_called()
    renderer.render.assert_not_called()
    mix_analyzer.recommend.assert_not_called()
    failed = report.matches[0]
    assert failed.status is MatchStatus.ERROR
    assert failed.output_path is None
    assert failed.reason == copy_unavailable_message(VideoDecisionReason.ROTATION_REQUIRED)
    assert report.video_processing[0] == VideoProcessingDecision(
        VideoMode.COPY,
        None,
        VideoDecisionReason.ROTATION_REQUIRED,
    )


def test_파이프라인_영상_복사_실행_실패는_판정과_함께_영상별_오류로_남긴다(tmp_path: Path) -> None:
    bundle, _ = _copy_bundle()
    renderer = MagicMock(spec=FFmpegRenderer)
    renderer.render.side_effect = RenderError("FFmpeg video stream copy failed: broken")

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path)

    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].reason == "FFmpeg video stream copy failed: broken"
    assert report.video_processing[0] is not None
    assert report.video_processing[0].method is VideoMethod.COPY


def test_영상_처리_계획은_dry_run과_실제_처리가_공유하는_판정을_반환한다() -> None:
    bundle, video = _copy_bundle(color_transfer="smpte2084")
    match = bundle.matches[0]

    auto_match, auto_decision = plan_video_processing(match, video, VideoMode.AUTO)
    copy_match, copy_decision = plan_video_processing(match, video, VideoMode.COPY)

    assert auto_match == match
    assert auto_decision.method is VideoMethod.ENCODE
    assert copy_decision.method is None
    assert copy_match.status is MatchStatus.ERROR
    assert copy_match.reason == copy_unavailable_message(VideoDecisionReason.HDR_CONVERSION_REQUIRED)


def test_파이프라인_처리는_배치의_다른_원본과_같은_파일이_되는_출력을_렌더하지_않는다(tmp_path: Path) -> None:
    # clip.mov의 출력 clip.mp4가 같은 폴더에 있는 다른 원본 clip.mp4를 가리키는 경우다.
    mov = tmp_path / "clip.mov"
    mp4 = tmp_path / "clip.mp4"
    mov.write_bytes(b"mov")
    mp4.write_bytes(b"mp4")
    template, _ = _copy_bundle()
    videos = (replace(template.videos[0], path=mov), replace(template.videos[0], path=mp4))
    bundle = AnalysisBundle(
        sessions=template.sessions,
        videos=videos,
        matches=tuple(
            AudioMatch(video.path, 5, MatchStatus.MATCHED, session_id="session-001", external_start_seconds=3)
            for video in videos
        ),
    )
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path, overwrite=True)

    renderer.render.assert_not_called()
    assert [match.status for match in report.matches] == [MatchStatus.ERROR, MatchStatus.ERROR]
    assert {match.reason for match in report.matches} == {"Output path must not overwrite the source video"}
    assert (mov.read_bytes(), mp4.read_bytes()) == (b"mov", b"mp4")


def _bundle_for(*video_paths: Path, extra_matches: tuple[AudioMatch, ...] = ()) -> AnalysisBundle:
    template, _ = _copy_bundle()
    videos = tuple(replace(template.videos[0], path=path) for path in video_paths)
    matched = tuple(
        AudioMatch(video.path, 5, MatchStatus.MATCHED, session_id="session-001", external_start_seconds=3)
        for video in videos
    )
    return AnalysisBundle(sessions=template.sessions, videos=videos, matches=(*matched, *extra_matches))


def test_파이프라인_처리는_분석_뒤_원본_폴더에_추가된_영상을_덮어쓰지_않는다(tmp_path: Path) -> None:
    # 분석 리포트를 재사용하는 동안 원본 폴더에 새 원본 clip.mp4가 들어온 경우다.
    mov = tmp_path / "clip.mov"
    mov.write_bytes(b"mov")
    bundle = _bundle_for(mov)
    added = tmp_path / "clip.mp4"
    added.write_bytes(b"added")
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path, overwrite=True)

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].reason == "Output path must not overwrite the source video"
    assert added.read_bytes() == b"added"


def test_파이프라인_처리는_다른_폴더에서_원본과_같은_파일인_출력을_렌더하지_않는다(tmp_path: Path) -> None:
    # 출력 폴더의 clip.mp4가 원본 폴더의 다른 원본 other.mp4와 같은 파일(하드 링크)인 경우다.
    video_dir = tmp_path / "video"
    output_dir = tmp_path / "output"
    video_dir.mkdir()
    output_dir.mkdir()
    mov = video_dir / "clip.mov"
    other = video_dir / "other.mp4"
    mov.write_bytes(b"mov")
    other.write_bytes(b"other")
    os.link(other, output_dir / "clip.mp4")
    bundle = _bundle_for(mov, extra_matches=(AudioMatch(other, 5, MatchStatus.UNMATCHED),))
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, output_dir, overwrite=True)

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert other.read_bytes() == b"other"


def test_파이프라인_처리는_probe에_실패한_원본도_보호_대상에_넣는다(tmp_path: Path) -> None:
    # 원본 폴더 규칙과 분리하려고 다른 폴더의 출력이 probe 실패 원본과 같은 파일(하드 링크)인 경우를 쓴다.
    video_dir = tmp_path / "video"
    output_dir = tmp_path / "output"
    video_dir.mkdir()
    output_dir.mkdir()
    mov = video_dir / "clip.mov"
    unprobed = video_dir / "broken.mp4"
    mov.write_bytes(b"mov")
    unprobed.write_bytes(b"unprobed")
    os.link(unprobed, output_dir / "clip.mp4")
    probe_failure = AudioMatch(unprobed, 0, MatchStatus.ERROR, reason="ffprobe failed")
    bundle = _bundle_for(mov, extra_matches=(probe_failure,))
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, output_dir, overwrite=True)

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert unprobed.read_bytes() == b"unprobed"


@pytest.mark.parametrize(
    ("first_stem", "second_stem"),
    [
        ("clip", "clip"),
        ("Clip", "clip"),
        (unicodedata.normalize("NFC", "café"), unicodedata.normalize("NFD", "café")),
        # 정규화와 대소문자 접기의 순서에 따라 달라지는 쌍이다. 기본 APFS에서는 같은 이름이다.
        ("\u0390", "\u03aa\u0301"),
    ],
)
def test_파이프라인_처리는_출력_이름이_겹치는_영상을_어느_것도_렌더하지_않는다(
    tmp_path: Path,
    first_stem: str,
    second_stem: str,
) -> None:
    # 확장자만 다른 원본이나 대소문자·유니코드 정규화만 다른 이름은 같은 출력 파일이 되어 먼저 렌더한 결과를 덮어쓴다.
    video_dir = tmp_path / "video"
    output_dir = tmp_path / "output"
    bundle = _bundle_for(
        video_dir / f"{first_stem}.mov",
        video_dir / f"{second_stem}.mts",
        video_dir / "other.mov",
    )
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, output_dir, overwrite=True)

    assert [match.status for match in report.matches] == [MatchStatus.ERROR, MatchStatus.ERROR, MatchStatus.MATCHED]
    assert {match.reason for match in report.matches[:2]} == {"Output path is shared with another video in this batch"}
    assert [match.output_path for match in report.matches[:2]] == [None, None]
    assert [decision.method for decision in report.video_processing if decision is not None] == [VideoMethod.COPY] * 3
    assert [item.args[0].output_path for item in renderer.render.call_args_list] == [output_dir / "other.mp4"]


def test_파이프라인_처리는_출력_경로의_폴더를_영상별_오류로_남기고_다음_영상을_처리한다(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    (output_dir / "clip.mp4").mkdir(parents=True)
    bundle = _bundle_for(tmp_path / "video" / "clip.mov", tmp_path / "video" / "other.mov")
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, output_dir, overwrite=True)

    assert [match.status for match in report.matches] == [MatchStatus.ERROR, MatchStatus.MATCHED]
    assert report.matches[0].reason == "Output path is an existing directory"
    assert [item.args[0].output_path for item in renderer.render.call_args_list] == [output_dir / "other.mp4"]
    assert (output_dir / "clip.mp4").is_dir()


def test_파이프라인_처리는_레코더_오디오와_같은_파일인_출력을_렌더하지_않는다(tmp_path: Path) -> None:
    # 오디오 폴더의 녹음 파일이 출력 폴더의 실제 파일을 가리키는 링크인 경우다.
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    recorded = output_dir / "clip.mp4"
    recorded.write_bytes(b"recorder audio")
    chunk = tmp_path / "audio" / "REC001.WAV"
    chunk.parent.mkdir()
    chunk.symlink_to(recorded)
    template = _bundle_for(tmp_path / "video" / "clip.mov")
    session = RecordingSession("session-001", (AudioChunk(chunk, 30, 48_000, 2, "pcm_s24le", None),))
    bundle = replace(template, sessions=(session,))
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, output_dir, overwrite=True)

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].reason == "Output path must not overwrite source recorder audio"
    assert chunk.read_bytes() == b"recorder audio"


def test_파이프라인_처리는_잘못된_출력_접두사를_영상별_오류로_남긴다(tmp_path: Path) -> None:
    bundle = _bundle_for(tmp_path / "clip.mov")
    renderer = MagicMock(spec=FFmpegRenderer)

    report = RecorderSyncPipeline(renderer=renderer).process(bundle, tmp_path / "output", output_prefix="a/b")

    renderer.render.assert_not_called()
    assert report.matches[0].status is MatchStatus.ERROR
    assert report.matches[0].output_path is None


def test_파이프라인_자동_mix_분석_계획은_사용자가_지정한_영상_처리_방식을_따른다(tmp_path: Path) -> None:
    # 복사할 수 있는 영상이어도 사용자가 encode를 지정하면 분석 계획도 렌더와 같은 판정을 가져야 한다.
    bundle, _ = _copy_bundle()
    source_levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 5, "float_analysis")
    source = MixSourceMetrics(source_levels, 0.2, 1_300, 0.8, -18)
    recommendation = MixRecommendation(
        camera=source,
        external=source,
        policy=MixPolicy(
            camera_audio_volume=1.0,
            external_audio_volume=10 ** (-12 / 20),
            external_highpass_hz=80,
            audio_level_policy=AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5),
        ),
        external_gain_db=-12,
        reasons=("측정 기반 보수 감쇠",),
    )
    mix_analyzer = MagicMock(spec=FFmpegMixAnalyzer)
    mix_analyzer.recommend.return_value = recommendation

    RecorderSyncPipeline(renderer=MagicMock(spec=FFmpegRenderer), mix_analyzer=mix_analyzer).process(
        bundle,
        tmp_path,
        mode=RenderMode.MIX,
        mix_profile=MixProfile.AUTO,
        recommend_mix_only=True,
        video_mode=VideoMode.ENCODE,
    )

    analysis_plan = mix_analyzer.recommend.call_args.args[0]
    assert analysis_plan.video_processing.requested_mode is VideoMode.ENCODE
    assert analysis_plan.video_processing.method is VideoMethod.ENCODE
