"""향후 TubeArchive가 호출할 공개 Python API 계약."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import recordersync.matching as matching_module
from recordersync import api as public_api
from recordersync.api import build_render_plan, discover_sessions, match_videos
from recordersync.matching import FeatureTimeline, MatchOptions
from recordersync.media import FFmpegTools, MediaError, VideoInfo
from recordersync.models import (
    AudioChunk,
    AudioMatch,
    AudioMatchSegment,
    MatchStatus,
    RecordingSession,
)
from recordersync.render import RenderMode, RenderPlan, RenderSegment, resolve_output_path
from recordersync.video_processing import VideoMethod


def test_세션_탐색은_오디오_디렉터리를_분석하고_그룹화한다(tmp_path: Path) -> None:
    first = tmp_path / "REC_001.wav"
    second = tmp_path / "REC_002.wav"
    first.touch()
    second.touch()
    tools = MagicMock(spec=FFmpegTools)
    tools.probe_audio.side_effect = [
        AudioChunk(first, 60, 48_000, 2, "pcm_f32le", None),
        AudioChunk(second, 60, 48_000, 2, "pcm_f32le", None),
    ]

    sessions = discover_sessions(tmp_path, tools=tools)

    assert len(sessions) == 1
    assert sessions[0].chunks[1].path == second


def test_영상_매칭은_렌더링하지_않고_결과를_반환한다() -> None:
    rng = np.random.default_rng(23)
    video_features = rng.normal(size=(6, 80)).astype(np.float32)
    video_features = (video_features - video_features.mean(axis=1, keepdims=True)) / (
        video_features.std(axis=1, keepdims=True)
    )
    session_features = rng.normal(scale=0.02, size=(6, 400)).astype(np.float32)
    session_features[:, 150:230] += video_features
    session_features = (session_features - session_features.mean(axis=1, keepdims=True)) / (
        session_features.std(axis=1, keepdims=True)
    )
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    video = VideoInfo(Path("clip.mov"), 4, 3840, 2160, True, audio_channels=2)
    tools = MagicMock(spec=FFmpegTools)
    tools.build_session_timeline.return_value = FeatureTimeline(session.id, session_features, 0.05)
    tools.probe_video.return_value = video
    tools.extract_features.return_value = video_features

    matches = match_videos(
        [video.path],
        [session],
        tools=tools,
        options=MatchOptions(min_confidence=0.7),
    )

    assert matches[0].status is MatchStatus.MATCHED


def _session_passes(video_count: int) -> int:
    """영상 여러 개를 매칭하는 동안 세션 전체 길이의 신호를 FFT하거나 누적한 횟수."""
    rng = np.random.default_rng(83)
    session_features = rng.normal(size=(6, 2_000)).astype(np.float32)
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 100, 48_000, 2, "pcm_f32le", None),),
    )
    tools = MagicMock(spec=FFmpegTools)
    tools.build_session_timeline.return_value = FeatureTimeline(session.id, session_features, 0.05)
    tools.probe_video.return_value = VideoInfo(Path("clip.mov"), 5, 3840, 2160, True)
    tools.extract_features.side_effect = [
        session_features[:, start : start + 100] for start in range(200, 200 + 300 * video_count, 300)
    ]

    with (
        patch.object(matching_module, "correlate", wraps=matching_module.correlate) as correlate,
        patch.object(np, "cumsum", wraps=np.cumsum) as cumsum,
    ):
        matches = match_videos([Path(f"clip-{index}.mov") for index in range(video_count)], [session], tools=tools)

    assert [match.status for match in matches] == [MatchStatus.MATCHED] * video_count
    return sum(call.args[0].shape[-1] == 2_000 for call in (*correlate.call_args_list, *cumsum.call_args_list))


def test_여러_영상을_매칭해도_세션_전체_계산은_한_번만_한다() -> None:
    single = _session_passes(video_count=1)

    assert single > 0
    assert _session_passes(video_count=4) == single


def test_영상_매칭은_probe_실패를_격리하고_다음_영상을_계속한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    broken_path = Path("broken.mov")
    next_path = Path("next.mov")
    tools = MagicMock(spec=FFmpegTools)
    tools.build_session_timeline.return_value = FeatureTimeline(session.id, np.ones((6, 100), dtype=np.float32), 0.05)
    tools.probe_video.side_effect = [
        MediaError("Failed to probe broken.mov"),
        VideoInfo(next_path, 4, 1920, 1080, False),
    ]

    matches = match_videos([broken_path, next_path], [session], tools=tools)

    assert [match.status for match in matches] == [MatchStatus.ERROR, MatchStatus.ERROR]
    assert matches[0].duration_seconds == 0
    assert matches[0].reason == "Failed to probe broken.mov"
    assert matches[1].reason == "Camera audio is required for automatic matching"
    assert tools.probe_video.call_count == 2


def test_영상_매칭은_IO_실패를_격리하고_다음_영상을_계속한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    broken_path = Path("broken.mov")
    next_path = Path("next.mov")
    tools = MagicMock(spec=FFmpegTools)
    tools.build_session_timeline.return_value = FeatureTimeline(session.id, np.ones((6, 100), dtype=np.float32), 0.05)
    tools.probe_video.side_effect = [
        PermissionError("permission denied: broken.mov"),
        VideoInfo(next_path, 4, 1920, 1080, False),
    ]

    matches = match_videos([broken_path, next_path], [session], tools=tools)

    assert [match.status for match in matches] == [MatchStatus.ERROR, MatchStatus.ERROR]
    assert matches[0].reason == "permission denied: broken.mov"
    assert matches[1].reason == "Camera audio is required for automatic matching"
    assert tools.probe_video.call_count == 2


def test_영상_매칭은_특징_추출_실패를_격리하고_다음_영상을_계속한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    broken_path = Path("broken.mov")
    next_path = Path("next.mov")
    tools = MagicMock(spec=FFmpegTools)
    tools.build_session_timeline.return_value = FeatureTimeline(session.id, np.ones((6, 100), dtype=np.float32), 0.05)
    tools.probe_video.side_effect = [
        VideoInfo(broken_path, 4, 1920, 1080, True),
        VideoInfo(next_path, 4, 1920, 1080, False),
    ]
    tools.extract_features.side_effect = ValueError("decoded features are invalid")

    matches = match_videos([broken_path, next_path], [session], tools=tools)

    assert [match.status for match in matches] == [MatchStatus.ERROR, MatchStatus.ERROR]
    assert matches[0].duration_seconds == 4
    assert matches[0].reason == "decoded features are invalid"
    assert matches[1].reason == "Camera audio is required for automatic matching"
    assert tools.probe_video.call_count == 2


def test_렌더_계획_생성은_승인된_매칭을_연결한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    video = VideoInfo(Path("clip.mov"), 4, 3840, 2160, True, audio_channels=2)
    match = AudioMatch(
        video.path,
        4,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=2.5,
        tempo_ratio=1.0001,
    )

    plan = build_render_plan(
        match,
        video,
        session,
        Path("replace"),
        mode=RenderMode.MIX,
        camera_audio_volume=0.1,
        external_audio_volume=0.8,
        output_prefix="final_",
        output_suffix="_synced",
    )

    assert plan.external_start_seconds == 2.5
    assert plan.output_path == Path("replace/final_clip_synced.mp4")
    assert plan.mode is RenderMode.MIX
    assert plan.external_audio_volume == 0.8


def test_렌더_계획_생성은_미리_색인한_세션을_재사용한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    video = VideoInfo(Path("clip.mov"), 4, 3840, 2160, True)
    match = AudioMatch(
        video.path,
        4,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=2.5,
    )

    plan = build_render_plan(
        match,
        video,
        {session.id: session},
        Path("replace"),
    )

    assert plan.session is session


def test_렌더_계획_생성은_세션_인덱스와_세션_ID_불일치를_거부한다() -> None:
    indexed_session = RecordingSession(
        "different-session",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    video = VideoInfo(Path("clip.mov"), 4, 3840, 2160, True)
    match = AudioMatch(
        video.path,
        4,
        MatchStatus.MATCHED,
        session_id="session-001",
        external_start_seconds=2.5,
    )

    with pytest.raises(ValueError, match=r"Session mapping keys must match RecordingSession\.id"):
        build_render_plan(
            match,
            video,
            {"session-001": indexed_session},
            Path("replace"),
        )


def test_렌더_계획_생성은_부분_매칭의_여러_세션을_연결한다() -> None:
    sessions = (
        RecordingSession(
            "session-001",
            (AudioChunk(Path("first.wav"), 20, 48_000, 2, "pcm_f32le", None),),
        ),
        RecordingSession(
            "session-002",
            (AudioChunk(Path("second.wav"), 20, 48_000, 2, "pcm_f32le", None),),
        ),
    )
    video = VideoInfo(Path("clip.mov"), 10, 1920, 1080, True)
    match = AudioMatch(
        video.path,
        10,
        MatchStatus.PARTIAL,
        segments=(
            AudioMatchSegment("session-001", 1, 2, 3),
            AudioMatchSegment("session-002", 7, 4, 2),
        ),
    )

    plan = build_render_plan(
        match,
        video,
        sessions,
        Path("replace"),
        mode=RenderMode.FALLBACK,
        camera_audio_volume=1.0,
    )

    assert [segment.session.id for segment in plan.segments] == [
        "session-001",
        "session-002",
    ]


def test_렌더_계획_생성은_부분_구간의_세션_인덱스와_ID_불일치를_거부한다() -> None:
    indexed_session = RecordingSession(
        "different-session",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    video = VideoInfo(Path("clip.mov"), 10, 1920, 1080, True)
    match = AudioMatch(
        video.path,
        10,
        MatchStatus.PARTIAL,
        segments=(AudioMatchSegment("session-001", 1, 2, 3),),
    )

    with pytest.raises(ValueError, match=r"Session mapping keys must match RecordingSession\.id"):
        build_render_plan(
            match,
            video,
            {"session-001": indexed_session},
            Path("replace"),
            mode=RenderMode.FALLBACK,
        )


def test_렌더_계획_생성은_매칭과_다른_영상을_거부한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("REC.wav"), 20, 48_000, 2, "pcm_f32le", None),),
    )
    match = AudioMatch(
        Path("matched.mov"),
        4,
        MatchStatus.MATCHED,
        session_id=session.id,
        external_start_seconds=2.5,
    )
    other_video = VideoInfo(Path("other.mov"), 4, 3840, 2160, True)

    with pytest.raises(ValueError, match="Match video path does not match supplied video"):
        build_render_plan(match, other_video, session, Path("replace"))


def test_공개_API는_기존_렌더_타입과_함수_경로를_유지한다() -> None:
    assert public_api.RenderMode is RenderMode
    assert public_api.RenderPlan is RenderPlan
    assert public_api.RenderSegment is RenderSegment
    assert public_api.resolve_output_path is resolve_output_path


def test_공개_API는_CLI와_같은_auto_영상_처리_기본값과_선택지를_제공한다() -> None:
    video = VideoInfo(
        Path("clip.mov"),
        5,
        3840,
        2160,
        True,
        color_transfer="bt709",
        audio_channels=2,
        container_format="mov,mp4,m4a,3gp,3g2,mj2",
        video_codec="h264",
        video_codec_tag="avc1",
    )
    session = RecordingSession("session-001", (AudioChunk(Path("REC.wav"), 30, 48_000, 2, "pcm_s24le", None),))
    match = AudioMatch(video.path, 5, MatchStatus.MATCHED, session_id=session.id, external_start_seconds=1)

    default_plan = build_render_plan(match, video, session, Path("replace"))
    encode_plan = build_render_plan(match, video, session, Path("replace"), video_mode=public_api.VideoMode.ENCODE)

    assert "VideoMode" in public_api.__all__
    assert default_plan.video_processing.requested_mode is public_api.VideoMode.AUTO
    assert default_plan.video_processing.method is VideoMethod.COPY
    assert encode_plan.video_processing.method is VideoMethod.ENCODE
