"""TubeArchive 등 다른 애플리케이션에서 재사용할 공개 Python API."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from recordersync.decoding import decode_executor
from recordersync.matching import MatchOptions, SessionMatcher
from recordersync.media import FFmpegTools, MediaError, discover_audio_files, submit_camera_audio
from recordersync.models import AudioMatch, MatchStatus, RecordingSession
from recordersync.render import (
    MixPolicy,
    RenderMode,
    RenderPlan,
    RenderSegment,
    build_render_plan,
    resolve_output_path,
)
from recordersync.sessions import group_recording_sessions
from recordersync.video_processing import VideoMode

__all__ = (
    "MixPolicy",
    "RenderMode",
    "RenderPlan",
    "RenderSegment",
    "VideoMode",
    "build_render_plan",
    "discover_sessions",
    "match_videos",
    "resolve_output_path",
)


def discover_sessions(
    audio_dir: Path,
    *,
    tools: FFmpegTools | None = None,
    gap_seconds: float = 10.0,
) -> list[RecordingSession]:
    """오디오 폴더를 probe하고 연속 녹음 세션 목록을 반환한다."""

    resolved_tools = tools or FFmpegTools()
    paths = discover_audio_files(audio_dir)
    if not paths:
        raise ValueError(f"No supported audio files found in: {audio_dir}")
    chunks = [resolved_tools.probe_audio(path) for path in paths]
    return group_recording_sessions(chunks, gap_seconds=gap_seconds)


def match_videos(
    video_paths: Sequence[Path],
    sessions: Sequence[RecordingSession],
    *,
    tools: FFmpegTools | None = None,
    options: MatchOptions | None = None,
) -> list[AudioMatch]:
    """렌더 부작용 없이 여러 영상을 외부 녹음 세션에 독립 매칭한다."""

    resolved_tools = tools or FFmpegTools()
    with decode_executor([chunk.path for session in sessions for chunk in session.chunks]) as decoder:
        chunk_features = [decoder.map(resolved_tools.extract_chunk_features, session.chunks) for session in sessions]
        timelines = [
            resolved_tools.build_session_timeline(session, list(decoded_chunks))
            for session, decoded_chunks in zip(sessions, chunk_features, strict=True)
        ]
    matcher = SessionMatcher(timelines, options)
    matches: list[AudioMatch] = []
    with decode_executor(video_paths) as decoder:
        camera_audio = [submit_camera_audio(resolved_tools, path, decoder) for path in video_paths]
        for path, (probe, decoded) in zip(video_paths, camera_audio, strict=True):
            duration_seconds = 0.0
            try:
                duration_seconds = probe.result().duration_seconds
                features = decoded.result()
                if features is None:
                    matches.append(
                        AudioMatch(
                            path,
                            duration_seconds,
                            MatchStatus.ERROR,
                            reason="Camera audio is required for automatic matching",
                        )
                    )
                else:
                    matches.append(matcher.match(path, duration_seconds, features))
            except (MediaError, OSError, ValueError) as exc:
                matches.append(
                    AudioMatch(
                        path,
                        duration_seconds,
                        MatchStatus.ERROR,
                        reason=str(exc),
                    )
                )
    return matches
