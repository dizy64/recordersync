"""세션 탐색, 매칭, 렌더를 연결하는 애플리케이션 서비스."""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from recordersync.audio_levels import AudioLevelPolicy, AudioLevelReport
from recordersync.decoding import decode_executor
from recordersync.matching import MatchOptions, SessionMatcher
from recordersync.media import (
    FFmpegTools,
    MediaError,
    VideoInfo,
    discover_audio_files,
    discover_video_files,
    submit_camera_audio,
)
from recordersync.mix_analysis import (
    FFmpegMixAnalyzer,
    MixProfile,
    MixRecommendation,
)
from recordersync.models import AudioMatch, MatchStatus, RecordingSession
from recordersync.recommendation import RecommendationMode, recommend_mode
from recordersync.render import (
    AudioLevelRenderError,
    FFmpegRenderer,
    MixPolicy,
    RenderedOutput,
    RenderMode,
    SourceMediaIndex,
    build_render_plan,
    output_target_reason,
    resolve_output_path,
)
from recordersync.render_batch import RenderTask, run_render_tasks, stream_copy_bytes
from recordersync.report import MatchReport
from recordersync.sessions import group_recording_sessions
from recordersync.video_processing import (
    VideoMethod,
    VideoMode,
    VideoProcessingDecision,
    copy_unavailable_message,
    decide_video_processing,
)

SelectionCallback = Callable[[str, tuple[Path, ...]], None]
ProgressCallback = Callable[[str, int, int, str], None]


@dataclass(frozen=True, slots=True)
class AnalysisBundle:
    sessions: tuple[RecordingSession, ...]
    videos: tuple[VideoInfo, ...]
    matches: tuple[AudioMatch, ...]

    def report(self) -> MatchReport:
        return MatchReport(sessions=self.sessions, matches=self.matches)

    def source_paths(self) -> tuple[Path, ...]:
        """이번 배치가 읽는 원본 영상과 레코더 오디오. probe에 실패한 영상도 포함한다."""
        return tuple(
            dict.fromkeys(
                (
                    *(match.video_path for match in self.matches),
                    *(video.path for video in self.videos),
                    *(chunk.path for session in self.sessions for chunk in session.chunks),
                )
            )
        )

    def source_index(self) -> SourceMediaIndex:
        """probe에 실패한 영상과 레코더 오디오까지 포함한 배치 원본의 보호 기준. 호출할 때의 파일 상태를 읽는다."""
        return SourceMediaIndex.from_paths(
            dict.fromkeys((*(match.video_path for match in self.matches), *(video.path for video in self.videos))),
            dict.fromkeys(chunk.path for session in self.sessions for chunk in session.chunks),
        )


@dataclass(frozen=True, slots=True)
class _ProcessOptions:
    mode: RenderMode
    mix_profile: MixProfile
    recommend_mix_only: bool
    mix_policy: MixPolicy | None
    camera_audio_volume: float | None
    external_audio_volume: float | None
    external_highpass_hz: float | None
    overwrite: bool
    output_prefix: str
    output_suffix: str
    audio_level_policy: AudioLevelPolicy | None
    video_mode: VideoMode


@dataclass(frozen=True, slots=True)
class _ProcessedMatch:
    match: AudioMatch
    audio_levels: AudioLevelReport | None = None
    mix_recommendation: MixRecommendation | None = None
    video_processing: VideoProcessingDecision | None = None


def _validate_process_options(options: _ProcessOptions) -> None:
    if options.mix_profile is MixProfile.AUTO:
        if options.mode is not RenderMode.MIX:
            raise ValueError("automatic mix analysis requires mix mode")
        if options.mix_policy is not None or any(
            value is not None
            for value in (
                options.camera_audio_volume,
                options.external_audio_volume,
                options.external_highpass_hz,
                options.audio_level_policy,
            )
        ):
            raise ValueError("automatic mix analysis cannot be combined with manual mix options")
    elif options.recommend_mix_only:
        raise ValueError("mix recommendation-only processing requires the auto profile")


def _failed_match(match: AudioMatch, reason: str) -> AudioMatch:
    return replace(
        match,
        status=MatchStatus.ERROR,
        reason=reason,
        output_path=None,
        segments=(),
    )


def is_renderable_match(
    match: AudioMatch,
    mode: RenderMode,
    *,
    recommended_only: bool = False,
) -> bool:
    """처리 모드와 추천 기준에 따라 매칭 결과의 렌더 허용 여부를 반환한다."""

    if match.status is MatchStatus.MATCHED:
        return True
    if match.status is not MatchStatus.PARTIAL or mode is not RenderMode.FALLBACK:
        return False
    return not recommended_only or recommend_mode(match).mode is RecommendationMode.FALLBACK


MISSING_RENDER_METADATA_REASON = "Matched result is missing render metadata"


def missing_render_metadata(match: AudioMatch) -> AudioMatch:
    """렌더 대상인데 영상 메타데이터가 없는 매칭을 dry-run과 process가 같은 오류로 남긴다.

    analyze와 분석 리포트 로더는 이런 매칭을 만들지 않지만, 공개 API로 직접 만든 번들에서도
    dry-run이 실제 process와 다른 렌더 대상을 보고하지 않도록 한다.
    """
    return _failed_match(match, MISSING_RENDER_METADATA_REASON)


def plan_output_path(
    match: AudioMatch,
    output_dir: Path,
    sources: SourceMediaIndex,
    *,
    output_prefix: str = "",
    output_suffix: str = "",
) -> AudioMatch:
    """dry-run과 process가 공유하는 출력 경로 판정.

    출력이 원본을 교체하게 되면(같은 폴더의 clip.mov 출력과 원본 clip.mp4, 대소문자를 구분하지 않는
    파일 시스템의 CLIP.MP4, 분석 뒤 원본 폴더에 추가된 영상, 출력 자리를 가리키는 녹음 조각 등) `--overwrite`여도
    렌더 전에 오류로 남긴다. 출력 자리의 폴더처럼 렌더 결과를 옮길 수 없는 위치도 영상별 오류로 남긴다.
    """
    output_path = resolve_output_path(match.video_path, output_dir, prefix=output_prefix, suffix=output_suffix)
    reason = output_target_reason(output_path, sources)
    if reason is not None:
        return _failed_match(match, reason)
    return replace(match, output_path=output_path)


OUTPUT_COLLISION_REASON = "Output path is shared with another video in this batch"


def _output_collision_key(path: Path) -> str:
    # 유니코드 표준의 정준 무대소문자 비교다. NFC 뒤 casefold만 하면 대소문자 접기가 만든 결합 문자 때문에
    # 기본 APFS에서 같은 이름인 `\u0390`과 `\u03aa\u0301`을 다른 이름으로 본다.
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", str(path)).casefold())


def find_output_collisions(matches: Sequence[AudioMatch]) -> frozenset[int]:
    """출력 경로가 다른 렌더 대상과 겹치는 매칭의 위치를 모두 돌려준다.

    겹친 출력은 나중에 렌더한 결과가 먼저 렌더한 결과를 덮어쓰거나 `--overwrite` 없이 실패한다. 어느 영상을
    남길지 자동으로 고르지 않도록 겹친 영상을 모두 오류로 남긴다. 기본 macOS 파일 시스템은 대소문자와 유니코드
    정규화(NFC/NFD)만 다른 이름을 같은 파일로 다루므로 함께 비교한다. 대소문자를 구분하는 볼륨이나 exFAT처럼
    대소문자 접기 규칙이 다른 볼륨에서는 실제로 다른 파일이 되는 이름도 겹침으로 보고한다. HFS+가 무시하는
    서식 문자(ZWJ 등)만 다른 이름은 비교하지 않는다.
    """

    keys = [
        _output_collision_key(match.output_path)
        if match.output_path is not None and match.status is not MatchStatus.ERROR
        else None
        for match in matches
    ]
    counts = Counter(key for key in keys if key is not None)
    return frozenset(index for index, key in enumerate(keys) if key is not None and counts[key] > 1)


def _plan_render_targets(
    bundle: AnalysisBundle,
    output_dir: Path,
    sources: SourceMediaIndex,
    *,
    mode: RenderMode,
    recommended_only: bool,
    output_prefix: str,
    output_suffix: str,
    video_mode: VideoMode,
) -> tuple[tuple[AudioMatch, ...], tuple[VideoProcessingDecision | None, ...]]:
    """렌더하지 않고 렌더 대상, 영상 처리 방식, 출력 경로를 판정한다. 출력 겹침은 판정하지 않는다."""

    videos = {video.path: video for video in bundle.videos}
    matches: list[AudioMatch] = []
    decisions: list[VideoProcessingDecision | None] = []
    for match in bundle.matches:
        if not is_renderable_match(match, mode, recommended_only=recommended_only):
            matches.append(replace(match, output_path=None))
            decisions.append(None)
            continue
        video = videos.get(match.video_path)
        if video is None:
            matches.append(missing_render_metadata(match))
            decisions.append(None)
            continue
        planned_match, decision = plan_video_processing(match, video, video_mode)
        if decision.method is not None:
            try:
                planned_match = plan_output_path(
                    planned_match,
                    output_dir,
                    sources,
                    output_prefix=output_prefix,
                    output_suffix=output_suffix,
                )
            except ValueError as exc:
                planned_match = _failed_match(planned_match, str(exc))
        matches.append(planned_match)
        decisions.append(decision)
    return tuple(matches), tuple(decisions)


def plan_process_report(
    bundle: AnalysisBundle,
    output_dir: Path,
    *,
    mode: RenderMode = RenderMode.REPLACE,
    recommended_only: bool = False,
    output_prefix: str = "",
    output_suffix: str = "",
    video_mode: VideoMode = VideoMode.AUTO,
) -> MatchReport:
    """dry-run 결과. 렌더하지 않고 process와 같은 기준으로 렌더 대상과 출력 경로, 영상 처리 방식을 판정한다."""

    matches, decisions = _plan_render_targets(
        bundle,
        output_dir,
        bundle.source_index(),
        mode=mode,
        recommended_only=recommended_only,
        output_prefix=output_prefix,
        output_suffix=output_suffix,
        video_mode=video_mode,
    )
    collisions = find_output_collisions(matches)
    return MatchReport(
        sessions=bundle.sessions,
        matches=tuple(
            _failed_match(match, OUTPUT_COLLISION_REASON) if index in collisions else match
            for index, match in enumerate(matches)
        ),
        video_processing=decisions,
    )


def plan_video_processing(
    match: AudioMatch,
    video: VideoInfo,
    video_mode: VideoMode,
) -> tuple[AudioMatch, VideoProcessingDecision]:
    """렌더 전에 영상 처리 방식을 확정하고, 복사할 수 없는 copy 요청은 영상별 오류로 바꾼다.

    dry-run과 실제 process가 같은 판정을 사용해 렌더 대상과 처리 방식이 달라지지 않도록 한다.
    """

    decision = decide_video_processing(video, video_mode)
    if decision.method is None:
        return _failed_match(match, copy_unavailable_message(decision.reason)), decision
    return match, decision


class RecorderSyncPipeline:
    """I/O 어댑터를 주입할 수 있는 배치 처리 오케스트레이터. SSD에서는 어댑터를 여러 스레드에서 함께 부른다."""

    def __init__(
        self,
        tools: FFmpegTools | None = None,
        renderer: FFmpegRenderer | None = None,
        mix_analyzer: FFmpegMixAnalyzer | None = None,
    ) -> None:
        self.tools = tools or FFmpegTools()
        self.renderer = renderer or FFmpegRenderer()
        self.mix_analyzer = mix_analyzer or FFmpegMixAnalyzer()

    def analyze(
        self,
        video_dir: Path,
        audio_dir: Path,
        *,
        output_dir: Path | None = None,
        match_options: MatchOptions | None = None,
        session_gap_seconds: float = 10.0,
        selection_callback: SelectionCallback | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> AnalysisBundle:
        audio_paths = discover_audio_files(audio_dir)
        if not audio_paths:
            raise ValueError(f"No supported audio files found in: {audio_dir}")
        if selection_callback is not None:
            selection_callback("audio", tuple(audio_paths))
        resolved_output = output_dir or video_dir / "replace"
        video_paths = discover_video_files(video_dir, excluded_dirs={resolved_output})
        if not video_paths:
            raise ValueError(f"No supported video files found in: {video_dir}")
        if selection_callback is not None:
            selection_callback("video", tuple(video_paths))

        timelines = []
        with decode_executor(audio_paths) as decoder:
            chunks = list(decoder.map(self.tools.probe_audio, audio_paths))
            sessions = tuple(group_recording_sessions(chunks, gap_seconds=session_gap_seconds))
            if progress_callback is not None:
                progress_callback("audio", 0, len(sessions), "")
            chunk_features = [decoder.map(self.tools.extract_chunk_features, session.chunks) for session in sessions]
            for index, (session, decoded_chunks) in enumerate(zip(sessions, chunk_features, strict=True), start=1):
                timelines.append(self.tools.build_session_timeline(session, list(decoded_chunks)))
                if progress_callback is not None:
                    progress_callback("audio", index, len(sessions), session.id)

        matcher = SessionMatcher(timelines, match_options)
        videos: list[VideoInfo] = []
        matches: list[AudioMatch] = []
        if progress_callback is not None:
            progress_callback("match", 0, len(video_paths), "")
        with decode_executor(video_paths) as decoder:
            camera_audio = [submit_camera_audio(self.tools, path, decoder) for path in video_paths]
            for index, (video_path, audio) in enumerate(zip(video_paths, camera_audio, strict=True), start=1):
                probe, decoded = audio
                try:
                    video = probe.result()
                    videos.append(video)
                    features = decoded.result()
                    if features is None:
                        matches.append(
                            AudioMatch(
                                video.path,
                                video.duration_seconds,
                                MatchStatus.ERROR,
                                reason="Camera audio is required for automatic matching",
                            )
                        )
                    else:
                        matches.append(matcher.match(video.path, video.duration_seconds, features))
                except (MediaError, ValueError) as exc:
                    matches.append(
                        AudioMatch(
                            video_path,
                            0.0,
                            MatchStatus.ERROR,
                            reason=str(exc),
                        )
                    )
                if progress_callback is not None:
                    progress_callback("match", index, len(video_paths), video_path.name)
        return AnalysisBundle(sessions, tuple(videos), tuple(matches))

    def _recommend_mix(
        self,
        match: AudioMatch,
        video: VideoInfo,
        sessions: dict[str, RecordingSession],
        output_dir: Path,
        options: _ProcessOptions,
    ) -> MixRecommendation | None:
        if options.mix_profile is not MixProfile.AUTO:
            return None
        try:
            analysis_plan = build_render_plan(
                match,
                video,
                sessions,
                output_dir,
                mode=RenderMode.MIX,
                overwrite=options.overwrite,
                output_prefix=options.output_prefix,
                output_suffix=options.output_suffix,
                video_mode=options.video_mode,
            )
            return self.mix_analyzer.recommend(analysis_plan)
        except (ValueError, RuntimeError) as exc:
            return MixRecommendation.failed(f"analysis setup error: {exc}")

    def _process_match(
        self,
        match: AudioMatch,
        video: VideoInfo,
        sessions: dict[str, RecordingSession],
        output_dir: Path,
        sources: SourceMediaIndex,
        options: _ProcessOptions,
    ) -> _ProcessedMatch:
        planned_match, video_processing = plan_video_processing(match, video, options.video_mode)
        if video_processing.method is None:
            return _ProcessedMatch(planned_match, video_processing=video_processing)
        recommendation: MixRecommendation | None = None
        try:
            planned_match = plan_output_path(
                match,
                output_dir,
                sources,
                output_prefix=options.output_prefix,
                output_suffix=options.output_suffix,
            )
            if planned_match.status is MatchStatus.ERROR:
                return _ProcessedMatch(planned_match, video_processing=video_processing)
            recommendation = self._recommend_mix(match, video, sessions, output_dir, options)
            if recommendation is not None and not recommendation.passed:
                return _ProcessedMatch(
                    _failed_match(match, "Automatic mix analysis failed"),
                    mix_recommendation=recommendation,
                    video_processing=video_processing,
                )
            resolved_mix_policy = recommendation.policy if recommendation is not None else options.mix_policy
            plan = build_render_plan(
                match,
                video,
                sessions,
                output_dir,
                mode=options.mode,
                mix_policy=resolved_mix_policy,
                camera_audio_volume=options.camera_audio_volume,
                external_audio_volume=options.external_audio_volume,
                external_highpass_hz=options.external_highpass_hz,
                overwrite=options.overwrite,
                output_prefix=options.output_prefix,
                output_suffix=options.output_suffix,
                audio_level_policy=options.audio_level_policy,
                video_mode=options.video_mode,
            )
            if options.recommend_mix_only:
                return _ProcessedMatch(
                    replace(match, output_path=plan.output_path),
                    mix_recommendation=recommendation,
                    video_processing=video_processing,
                )
            rendered_output = (
                self.renderer.render_with_report(plan)
                if plan.audio_level_policy is not None
                else RenderedOutput(self.renderer.render(plan))
            )
        except AudioLevelRenderError as exc:
            return _ProcessedMatch(
                _failed_match(match, str(exc)),
                audio_levels=exc.report,
                mix_recommendation=(
                    recommendation.with_application_failure(str(exc)) if recommendation is not None else None
                ),
                video_processing=video_processing,
            )
        except (FileExistsError, ValueError, RuntimeError) as exc:
            return _ProcessedMatch(
                _failed_match(match, str(exc)),
                mix_recommendation=(
                    recommendation.with_application_failure(str(exc)) if recommendation is not None else None
                ),
                video_processing=video_processing,
            )
        return _ProcessedMatch(
            replace(match, output_path=rendered_output.output_path),
            audio_levels=rendered_output.audio_levels,
            mix_recommendation=(replace(recommendation, applied=True) if recommendation is not None else None),
            video_processing=video_processing,
        )

    def process(
        self,
        bundle: AnalysisBundle,
        output_dir: Path,
        *,
        mode: RenderMode = RenderMode.REPLACE,
        recommended_only: bool = False,
        mix_profile: MixProfile = MixProfile.CONSERVATIVE,
        recommend_mix_only: bool = False,
        mix_policy: MixPolicy | None = None,
        camera_audio_volume: float | None = None,
        external_audio_volume: float | None = None,
        external_highpass_hz: float | None = None,
        overwrite: bool = False,
        output_prefix: str = "",
        output_suffix: str = "",
        audio_level_policy: AudioLevelPolicy | None = None,
        video_mode: VideoMode = VideoMode.AUTO,
        progress_callback: ProgressCallback | None = None,
    ) -> MatchReport:
        options = _ProcessOptions(
            mode=mode,
            mix_profile=mix_profile,
            recommend_mix_only=recommend_mix_only,
            mix_policy=mix_policy,
            camera_audio_volume=camera_audio_volume,
            external_audio_volume=external_audio_volume,
            external_highpass_hz=external_highpass_hz,
            overwrite=overwrite,
            output_prefix=output_prefix,
            output_suffix=output_suffix,
            audio_level_policy=audio_level_policy,
            video_mode=video_mode,
        )
        _validate_process_options(options)

        sessions = {session.id: session for session in bundle.sessions}
        videos = {video.path: video for video in bundle.videos}
        results = [_ProcessedMatch(match) for match in bundle.matches]
        targets = [
            index
            for index, match in enumerate(bundle.matches)
            if is_renderable_match(match, mode, recommended_only=recommended_only)
        ]
        progress_stage = "mix" if recommend_mix_only else "render"
        sources = bundle.source_index()
        # 렌더를 시작하기 전에 배치 전체의 출력 겹침을 찾아, 먼저 렌더한 결과를 나중 영상이 덮어쓰지 않게 한다.
        planned_matches, planned_decisions = _plan_render_targets(
            bundle,
            output_dir,
            sources,
            mode=mode,
            recommended_only=recommended_only,
            output_prefix=output_prefix,
            output_suffix=output_suffix,
            video_mode=video_mode,
        )
        collisions = find_output_collisions(planned_matches)
        if progress_callback is not None:
            progress_callback(progress_stage, 0, len(targets), "")

        def process_target(index: int) -> _ProcessedMatch:
            match = bundle.matches[index]
            video = videos.get(match.video_path)
            if video is None:
                return _ProcessedMatch(missing_render_metadata(match))
            if index in collisions:
                return _ProcessedMatch(
                    _failed_match(match, OUTPUT_COLLISION_REASON), video_processing=planned_decisions[index]
                )
            return self._process_match(match, video, sessions, output_dir, sources, options)

        def concurrent_bytes(index: int) -> int | None:
            decision = planned_decisions[index]
            if index in collisions or planned_matches[index].status is MatchStatus.ERROR:
                return 0  # 렌더하지 않고 오류로 남길 영상이다.
            if recommend_mix_only:
                return 0  # 원본 분석은 인코딩하지 않고 출력도 쓰지 않는다.
            if decision is None or decision.method is not VideoMethod.COPY:
                return None
            return stream_copy_bytes(videos[bundle.matches[index].video_path])

        def finish(position: int, result: _ProcessedMatch) -> None:
            index = targets[position]
            results[index] = result
            if progress_callback is not None:
                progress_callback(progress_stage, position + 1, len(targets), bundle.matches[index].video_path.name)

        run_render_tasks(
            [RenderTask(partial(process_target, index), concurrent_bytes(index)) for index in targets],
            source_paths=bundle.source_paths(),
            output_dir=output_dir,
            on_result=finish,
        )
        return MatchReport(
            sessions=bundle.sessions,
            matches=tuple(result.match for result in results),
            audio_levels=tuple(result.audio_levels for result in results),
            mix_recommendations=tuple(result.mix_recommendation for result in results),
            video_processing=tuple(result.video_processing for result in results),
        )
