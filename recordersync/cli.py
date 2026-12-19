"""RecorderSync CLI 진입점."""

from __future__ import annotations

import argparse
import os
import sys
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from recordersync import __version__
from recordersync.analysis_plan import load_analysis_report, write_analysis_report
from recordersync.audio_levels import AudioLevelPolicy, OutputChannelLayout
from recordersync.matching import MatchOptions
from recordersync.media import SUPPORTED_MEDIA_EXTENSIONS, is_source_media_file, opened_file_identity
from recordersync.mix_analysis import MixProfile
from recordersync.models import AudioMatch, MatchStatus
from recordersync.pipeline import (
    AnalysisBundle,
    RecorderSyncPipeline,
    is_renderable_match,
    missing_render_metadata,
    plan_output_path,
    plan_video_processing,
)
from recordersync.recommendation import (
    RecommendationMode,
    recommend_batch_mode,
)
from recordersync.render import RenderMode, validate_output_affix
from recordersync.report import (
    MatchReport,
    ReportLanguage,
    can_write_directly,
    format_audio_level_summary,
    format_mix_recommendation_summary,
    format_video_processing_summary,
    is_special_file,
)
from recordersync.video_processing import VideoMode, VideoProcessingDecision

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


_DEFAULT_MATCH_OPTIONS = MatchOptions()
_DEFAULT_SESSION_GAP_SECONDS = 10.0
_TOP_LEVEL_HELP = """권장 작업 흐름:
  1. recordersync analyze VIDEO_DIR --report ANALYSIS.json
  2. 분석 결과 마지막에 출력된 권장 명령을 검토한 뒤 실행
  3. VIDEO_DIR/replace의 결과 영상과 JSON 리포트 확인

주요 처리 방식:
  전체 교체:       recordersync process VIDEO_DIR
  보수적인 혼합:   recordersync process VIDEO_DIR --mode mix
  자동 혼합 확인:  recordersync process VIDEO_DIR --mode mix --mix-profile auto --dry-run
  부분 구간 교체:  recordersync process VIDEO_DIR --mode fallback
  영상 표준화:     recordersync process VIDEO_DIR --video-mode encode

세부 옵션은 recordersync analyze --help 또는 recordersync process --help로 확인합니다."""
_ANALYZE_HELP = """사용 예시:
  기본 분석:             recordersync analyze VIDEO_DIR
  별도 외부 오디오:      recordersync analyze VIDEO_DIR --audio-dir AUDIO_DIR
  분석 리포트 저장:      recordersync analyze VIDEO_DIR --report ANALYSIS.json
  전체 일치만 빠른 분석: recordersync analyze VIDEO_DIR --full-only
  자동화용 JSON 출력:    recordersync analyze VIDEO_DIR --json

입력 안내:
  영상과 외부 오디오가 같은 디렉터리에 있으면 --audio-dir를 생략합니다.
  analyze는 미디어를 만들거나 원본을 수정하지 않습니다.
  사람용 결과 마지막에 안전하게 처리할 수 있는 권장 process 명령을 표시합니다."""
_PROCESS_HELP = """사용 예시:
  전체 일치 교체:       recordersync process VIDEO_DIR
  분석 리포트 재사용:  recordersync process VIDEO_DIR --analysis-report ANALYSIS.json
  보수적인 혼합:       recordersync process VIDEO_DIR --mode mix
  자동 혼합 사전 확인: recordersync process VIDEO_DIR --mode mix --mix-profile auto --dry-run
  권장 부분 구간 교체: recordersync process VIDEO_DIR --mode fallback --recommended-only
  영상 재인코딩 고정:  recordersync process VIDEO_DIR --video-mode encode

영상 처리:
  기본 auto는 MP4에 그대로 담을 수 있는 HEVC(hvc1)·H.264(avc1) 영상을 재인코딩 없이 복사합니다.
  회전·반전, HDR 변환, BT.709가 아닌 색 기준이 있거나 MOV·MP4가 아닌 영상은
  HEVC 10비트 50Mbps로 인코딩하고 사유를 표시합니다.
  --video-mode copy는 복사할 수 없는 영상을 렌더하지 않고 오류로 보고합니다.

안전 규칙:
  원본 영상은 수정하지 않습니다.
  결과는 기본적으로 VIDEO_DIR/replace에 만들며 기존 파일은 --overwrite 없이 덮어쓰지 않습니다.
  --dry-run은 렌더하지 않고 예상 처리 결과와 출력 경로만 JSON으로 출력합니다."""


def _unit_interval(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number in [0.0, 1.0]") from exc
    if not 0.0 <= parsed <= 1.0:
        raise argparse.ArgumentTypeError("must be in [0.0, 1.0]")
    return parsed


def _highpass_frequency(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be 0 or a number in [20, 20000]") from exc
    if parsed != 0 and not 20 <= parsed <= 20_000:
        raise argparse.ArgumentTypeError("must be 0 or in [20, 20000]")
    return parsed


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("video_dir", type=Path, help="카메라 영상 파일 디렉터리")
    input_output = parser.add_argument_group("입력·출력")
    input_output.add_argument(
        "--audio-dir",
        type=Path,
        default=None,
        help="분할된 보이스레코더 오디오 디렉터리(기본: VIDEO_DIR)",
    )
    input_output.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="출력 디렉터리(기본: VIDEO_DIR/replace)",
    )
    input_output.add_argument(
        "--report",
        type=Path,
        default=None,
        help="JSON 리포트 저장 경로(영상·오디오 확장자와 원본 미디어를 가리키는 경로는 거부)",
    )
    input_output.add_argument(
        "--report-language",
        choices=[language.value for language in ReportLanguage],
        default=ReportLanguage.KO.value,
        help="리포트 사유 언어(기본: ko)",
    )
    matching = parser.add_argument_group("매칭 기준")
    matching.add_argument(
        "--min-confidence",
        type=float,
        default=_DEFAULT_MATCH_OPTIONS.min_confidence,
        help=f"매칭으로 승인할 최소 종합 신뢰도(0 초과~1.0, 기본: {_DEFAULT_MATCH_OPTIONS.min_confidence:g})",
    )
    matching.add_argument(
        "--min-peak-margin",
        type=float,
        default=_DEFAULT_MATCH_OPTIONS.min_peak_margin,
        help=f"최고·차순위 후보의 최소 상관 peak 차이(0.0~2.0, 기본: {_DEFAULT_MATCH_OPTIONS.min_peak_margin:g})",
    )
    matching.add_argument(
        "--min-partial-seconds",
        type=float,
        default=_DEFAULT_MATCH_OPTIONS.min_partial_duration_seconds,
        help="부분 매칭으로 승인할 최소 연속 구간 길이(기본: 5.0)",
    )
    matching.add_argument(
        "--session-gap-seconds",
        type=float,
        default=_DEFAULT_SESSION_GAP_SECONDS,
        help=f"새 녹음 세션으로 분리할 시간 공백(0 이상, 기본: {_DEFAULT_SESSION_GAP_SECONDS:g}초)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recordersync",
        description="보이스레코더 녹음과 영상 오디오를 비교해 영상별 음원을 교체합니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_TOP_LEVEL_HELP,
    )
    parser.set_defaults(json=False)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze = subparsers.add_parser(
        "analyze",
        help="매칭과 권장 처리 모드를 분석해 사람이 읽는 결과를 출력",
        description="영상과 외부 오디오의 일치 구간을 분석하고 파일별 상태와 권장 처리 모드를 출력합니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_ANALYZE_HELP,
    )
    _add_common_options(analyze)
    analysis_output = analyze.add_argument_group("분석 출력")
    analysis_output.add_argument(
        "--json",
        action="store_true",
        help="기계 처리를 위한 전체 JSON을 표준 출력으로 내보냅니다.",
    )
    analysis_scope = analyze.add_argument_group("분석 범위")
    partial_group = analysis_scope.add_mutually_exclusive_group()
    partial_group.add_argument(
        "--partial",
        dest="partial",
        action="store_true",
        help="부분·다중 구간과 fallback 추천을 분석합니다(기본 동작).",
    )
    partial_group.add_argument(
        "--full-only",
        dest="partial",
        action="store_false",
        help="부분 탐색을 생략하고 전체 일치만 빠르게 분석합니다.",
    )
    analyze.set_defaults(partial=True)

    process = subparsers.add_parser(
        "process",
        help="매칭 후 오디오를 교체한 개별 영상을 생성",
        description="분석 결과에 따라 영상별 오디오를 교체하거나 혼합하고 검증된 MP4를 생성합니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_PROCESS_HELP,
    )
    _add_common_options(process)
    processing = process.add_argument_group("처리 방식")
    processing.add_argument(
        "--mode",
        choices=[mode.value for mode in RenderMode],
        default="replace",
        help="오디오 처리 방식: replace=전체 교체, mix=혼합, fallback=일치 구간만 교체(기본: replace)",
    )
    processing.add_argument(
        "--video-mode",
        choices=[mode.value for mode in VideoMode],
        default=VideoMode.AUTO.value,
        help=(
            "영상 처리 방식: auto=호환되면 원본 복사·아니면 인코딩, copy=원본 복사만 허용, "
            "encode=HEVC 10비트 50Mbps 재인코딩(기본: auto)"
        ),
    )
    processing.add_argument(
        "--mix-profile",
        choices=[profile.value for profile in MixProfile],
        default=MixProfile.CONSERVATIVE.value,
        help="mix 정책: conservative=검증된 고정값, auto=원본 측정 기반 추천·적용(기본: conservative)",
    )
    processing.add_argument(
        "--camera-audio-volume",
        type=_unit_interval,
        default=None,
        help="원본 영상 오디오 볼륨(기본: mix/fallback 1.0)",
    )
    processing.add_argument(
        "--external-audio-volume",
        type=_unit_interval,
        default=None,
        help="외부 보이스레코더 오디오 볼륨(기본: mix -12dB 상당, replace/fallback 1.0)",
    )
    processing.add_argument(
        "--external-highpass-hz",
        type=_highpass_frequency,
        default=None,
        help="mix 외부 오디오 high-pass 주파수(기본: 80Hz, 0은 해제)",
    )
    loudness_safety = process.add_argument_group("음량 안전")
    loudness_safety.add_argument(
        "--target-lufs",
        type=float,
        default=None,
        help="static gain 음량 안전 모드의 목표 integrated loudness([-70, -5] LUFS)",
    )
    loudness_safety.add_argument(
        "--max-true-peak-dbtp",
        type=float,
        default=None,
        help="static gain 음량 안전 모드의 최종 최대 true peak([-99, 0] dBTP)",
    )
    loudness_safety.add_argument(
        "--output-channel-layout",
        choices=[layout.value for layout in OutputChannelLayout],
        default=None,
        help="음량 안전 모드의 출력 채널 정책: preserve, mono, stereo",
    )
    loudness_safety.add_argument(
        "--loudness-tolerance-lu",
        type=float,
        default=None,
        help="최종 AAC integrated loudness의 허용 오차((0, 10] LU)",
    )
    output_control = process.add_argument_group("출력 제어")
    output_control.add_argument(
        "--output-prefix",
        type=validate_output_affix,
        default="",
        help="출력 파일명 앞에 붙일 문자열",
    )
    output_control.add_argument(
        "--output-suffix",
        type=validate_output_affix,
        default="",
        help="출력 파일명 뒤에 붙일 문자열",
    )
    output_control.add_argument(
        "--recommended-only",
        action="store_true",
        help="fallback에서 analyze가 추천한 안전한 부분 매칭만 렌더링",
    )
    output_control.add_argument(
        "--analysis-report",
        type=Path,
        default=None,
        help="analyze --report 결과를 검증해 재분석 없이 처리",
    )
    output_control.add_argument(
        "--overwrite",
        action="store_true",
        help="기존 출력 파일 덮어쓰기",
    )
    output_control.add_argument(
        "--dry-run",
        action="store_true",
        help="렌더하지 않고 예상 처리 결과와 출력 경로만 JSON으로 출력",
    )
    return parser


def _match_options(args: argparse.Namespace) -> MatchOptions:
    return MatchOptions(
        min_confidence=args.min_confidence,
        min_peak_margin=args.min_peak_margin,
        enable_partial=(
            bool(getattr(args, "partial", False)) or getattr(args, "mode", None) == RenderMode.FALLBACK.value
        ),
        min_partial_duration_seconds=args.min_partial_seconds,
    )


def _exit_code(report: MatchReport, *, accept_partial: bool = False) -> int:
    def is_successful(match: AudioMatch) -> bool:
        if match.status is MatchStatus.MATCHED:
            return True
        return accept_partial and match.status is MatchStatus.PARTIAL and match.output_path is not None

    return 0 if all(is_successful(match) for match in report.matches) else 2


def _format_cli_number(value: float) -> str:
    return format(value, ".15g")


def _recommended_process_command(
    args: argparse.Namespace,
    report: MatchReport,
) -> tuple[str, ...] | None:
    recommendation = recommend_batch_mode(report.matches)
    if recommendation.mode is None:
        return None

    command = ["recordersync", "process", str(args.video_dir)]
    # `/dev/null`·FIFO·터미널에 쓴 분석 리포트는 다시 읽을 수 없으므로 재분석 명령을 추천한다.
    reusable_report: Path | None = args.report
    if reusable_report is not None and is_special_file(reusable_report):
        reusable_report = None
    if reusable_report is not None:
        # 리포트는 링크 대상이 아니라 링크 자리에 쓰이므로 마지막 이름은 따라가지 않는다.
        command.extend(("--analysis-report", str(reusable_report.parent.resolve() / reusable_report.name)))
    elif args.audio_dir is not None:
        command.extend(("--audio-dir", str(args.audio_dir)))
    if args.output_dir is not None:
        command.extend(("--output-dir", str(args.output_dir)))
    if reusable_report is None and args.min_confidence != _DEFAULT_MATCH_OPTIONS.min_confidence:
        command.extend(("--min-confidence", _format_cli_number(args.min_confidence)))
    if reusable_report is None and args.min_peak_margin != _DEFAULT_MATCH_OPTIONS.min_peak_margin:
        command.extend(("--min-peak-margin", _format_cli_number(args.min_peak_margin)))
    if reusable_report is None and args.session_gap_seconds != _DEFAULT_SESSION_GAP_SECONDS:
        command.extend(("--session-gap-seconds", _format_cli_number(args.session_gap_seconds)))
    if recommendation.mode is RecommendationMode.FALLBACK:
        if recommendation.minimum_contiguous_seconds is None:
            raise ValueError("fallback recommendation requires a contiguous duration")
        minimum_partial_seconds = max(
            args.min_partial_seconds,
            recommendation.minimum_contiguous_seconds,
        )
        command.extend(
            (
                "--mode",
                "fallback",
                "--recommended-only",
                "--min-partial-seconds",
                _format_cli_number(minimum_partial_seconds),
            )
        )
    return tuple(command)


def _print_selection(kind: str, paths: tuple[Path, ...]) -> None:
    labels = {"audio": "오디오", "video": "영상"}
    label = labels.get(kind, kind)
    print(f"선택된 {label} 파일 ({len(paths)}개)", file=sys.stderr)
    for path in paths:
        print(f"  - {path}", file=sys.stderr)


def _print_progress(stage: str, current: int, total: int, item: str) -> None:
    labels = {"audio": "오디오 분석", "match": "영상 매칭", "mix": "믹스 분석", "render": "영상 렌더"}
    label = labels.get(stage, stage)
    percent = 100 if total == 0 else round(current / total * 100)
    detail = f" {item}" if item else ""
    print(f"[{label}] {current}/{total} ({percent}%){detail}", file=sys.stderr)


def _dry_run_report(
    bundle: object,
    output_dir: Path,
    *,
    mode: RenderMode,
    recommended_only: bool,
    output_prefix: str,
    output_suffix: str,
    video_mode: VideoMode,
) -> MatchReport:
    from recordersync.pipeline import AnalysisBundle

    if not isinstance(bundle, AnalysisBundle):
        raise TypeError("bundle must be AnalysisBundle")
    videos = {video.path: video for video in bundle.videos}
    sources = bundle.source_index()
    matches: list[AudioMatch] = []
    video_processing: list[VideoProcessingDecision | None] = []
    for match in bundle.matches:
        if not is_renderable_match(match, mode, recommended_only=recommended_only):
            matches.append(replace(match, output_path=None))
            video_processing.append(None)
            continue
        video = videos.get(match.video_path)
        if video is None:
            matches.append(missing_render_metadata(match))
            video_processing.append(None)
            continue
        planned_match, decision = plan_video_processing(match, video, video_mode)
        if decision.method is None:
            matches.append(planned_match)
        else:
            matches.append(
                plan_output_path(
                    planned_match,
                    output_dir,
                    sources,
                    output_prefix=output_prefix,
                    output_suffix=output_suffix,
                )
            )
        video_processing.append(decision)
    return MatchReport(
        sessions=bundle.sessions,
        matches=tuple(matches),
        video_processing=tuple(video_processing),
    )


def _validate_process_options(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    render_mode: RenderMode,
) -> None:
    if args.command != "process":
        return
    if args.recommended_only and render_mode is not RenderMode.FALLBACK:
        parser.error("--recommended-only requires --mode fallback")
    _validate_auto_mix_options(parser, args, render_mode)
    if args.external_highpass_hz is not None and render_mode is not RenderMode.MIX:
        parser.error("--external-highpass-hz requires --mode mix")
    loudness_values = (
        args.target_lufs,
        args.max_true_peak_dbtp,
        args.output_channel_layout,
        args.loudness_tolerance_lu,
    )
    if any(value is not None for value in loudness_values):
        if not all(value is not None for value in loudness_values):
            parser.error("loudness safety options must be provided together")
        if render_mode not in {RenderMode.REPLACE, RenderMode.MIX}:
            parser.error("loudness safety requires --mode replace or mix")
        if (
            render_mode is RenderMode.REPLACE
            and args.external_audio_volume is not None
            and args.external_audio_volume != 1.0
        ):
            parser.error("--external-audio-volume cannot be combined with loudness safety")
        if render_mode is RenderMode.MIX and args.output_channel_layout != OutputChannelLayout.STEREO.value:
            parser.error("mix loudness safety requires --output-channel-layout stereo")
        if args.dry_run:
            parser.error("loudness safety cannot be combined with --dry-run")
    if args.analysis_report is None:
        return
    if (
        args.audio_dir is not None
        or args.min_confidence != _DEFAULT_MATCH_OPTIONS.min_confidence
        or args.min_peak_margin != _DEFAULT_MATCH_OPTIONS.min_peak_margin
        or args.min_partial_seconds != _DEFAULT_MATCH_OPTIONS.min_partial_duration_seconds
        or args.session_gap_seconds != _DEFAULT_SESSION_GAP_SECONDS
    ):
        parser.error("--analysis-report cannot be combined with analysis options")


REPORT_SOURCE_OVERWRITE_REASON = "Report path must not replace source media"


def _same_file(first: Path, second: Path) -> bool:
    """경로 문자열이 달라도 대소문자 무시 파일 시스템, 하드 링크, 심볼릭 링크로 같은 파일이면 참이다."""

    if first.resolve() == second.resolve():
        return True
    first_id = opened_file_identity(first)
    return first_id is not None and first_id == opened_file_identity(second)


PROCESS_REPORT_NAME = "recordersync-report.json"


def _report_path(args: argparse.Namespace, output_dir: Path) -> Path | None:
    report: Path | None = args.report
    if report is None and args.command == "process" and not args.dry_run:
        report = output_dir / PROCESS_REPORT_NAME
    return report


def _report_folder(path: Path) -> Path | None:
    """리포트를 만들 가장 가까운 기존 상위 폴더를 찾는다. 파일을 만들 수 없는 위치이면 None이다."""

    if path.is_dir():
        return None
    ancestor = path.parent
    # 끊어진 심볼릭 링크는 없는 경로처럼 보이지만 그 아래에 폴더를 만들 수 없다.
    while not ancestor.exists() and not ancestor.is_symlink() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    return ancestor if ancestor.is_dir() else None


def _path_key(path: Path) -> str:
    return unicodedata.normalize("NFC", str(path.resolve())).casefold()


def _may_be_same_path(first: Path, second: Path) -> bool:
    """아직 없는 경로도 대소문자·유니코드 정규화를 무시하는 파일 시스템에서 같은 위치가 될 수 있으면 참이다."""

    return _same_file(first, second) or _path_key(first) == _path_key(second)


def _validate_report_option(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """리포트는 JSON이므로 영상·오디오 확장자를 쓸 이유가 없다.

    확장자로 거부하면 원본 폴더의 미디어, 대소문자만 다른 경로, 이번 실행에서 매칭하지 않은 미디어를
    파일 시스템과 무관하게 함께 막는다. 인자만으로 판정하므로 인자 오류로 끝낸다.
    """

    if args.report is not None and args.report.suffix.casefold() in SUPPORTED_MEDIA_EXTENSIONS:
        parser.error("--report must not use a video or audio file extension")


def _ensure_report_location(args: argparse.Namespace, report_path: Path | None, output_dir: Path) -> None:
    """리포트를 쓸 수 없거나 입력 분석 리포트를 교체할 경로를 분석 전에 거부한다.

    파일 시스템 상태에 따라 달라지는 검사이므로 인자 오류(2)가 아니라 실행 오류(1)로 끝낸다. 종료 코드 2는
    부분 결과로 안내되므로, 자동화가 그 경로에 남아 있는 이전 리포트를 이번 결과로 읽을 수 있기 때문이다.
    """

    if report_path is None:
        return
    default_path = args.report is None
    if is_special_file(report_path):
        if not can_write_directly(report_path):
            raise ValueError("--report must be a writable FIFO, socket, terminal, or null device")
    else:
        folder = _report_folder(report_path)
        if folder is None:
            if default_path:
                raise ValueError("default process report path must be a file path; pass a different --report")
            raise ValueError("--report must be a file path")
        # 일반 파일은 원자 교체하므로 폴더 쓰기 권한이 필요하다. 제자리 쓰기로 대신하지 않는 이유는
        # macOS의 /dev/fd/N처럼 stat 식별자가 실제 파일과 달라 원본 확인을 통과하는 경로가 있기 때문이다.
        if not os.access(folder, os.W_OK):
            if default_path:
                raise ValueError("default process report path must be in a writable folder; pass a different --report")
            raise ValueError("--report must be in a writable folder")
    # 분석 리포트를 이 위치에 두면 추천 process 명령의 기본 리포트가 그 입력을 덮어쓰게 되어 실행이 거부된다.
    if args.command == "analyze" and _may_be_same_path(report_path, output_dir / PROCESS_REPORT_NAME):
        raise ValueError("analyze --report must not be the default process report path")
    analysis_report = getattr(args, "analysis_report", None)
    if analysis_report is None or not _same_file(analysis_report, report_path):
        return
    if default_path:
        raise ValueError("--analysis-report must not be the default process report path; pass a different --report")
    raise ValueError("--analysis-report and --report must use different paths")


def _ensure_report_keeps_sources(
    report_path: Path | None,
    source_dirs: Iterable[Path],
    source_files: Iterable[Path] = (),
) -> None:
    """미디어 확장자가 아닌 링크로 원본 미디어를 가리키는 리포트 경로를 분석·렌더 전에 거부한다."""

    if report_path is not None and is_source_media_file(report_path, source_dirs, source_files):
        raise ValueError(REPORT_SOURCE_OVERWRITE_REASON)


def _validate_auto_mix_options(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    render_mode: RenderMode,
) -> None:
    if args.mix_profile != MixProfile.AUTO.value:
        return
    if render_mode is not RenderMode.MIX:
        parser.error("--mix-profile auto requires --mode mix")
    if any(
        value is not None
        for value in (
            args.camera_audio_volume,
            args.external_audio_volume,
            args.external_highpass_hz,
            args.target_lufs,
            args.max_true_peak_dbtp,
            args.output_channel_layout,
            args.loudness_tolerance_lu,
        )
    ):
        parser.error("--mix-profile auto cannot be combined with manual mix options")


def _audio_level_policy(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> AudioLevelPolicy | None:
    if args.command != "process":
        return None
    if args.target_lufs is None:
        return None
    try:
        return AudioLevelPolicy(
            target_lufs=args.target_lufs,
            maximum_true_peak_dbtp=args.max_true_peak_dbtp,
            output_channel_layout=OutputChannelLayout(args.output_channel_layout),
            loudness_tolerance_lu=args.loudness_tolerance_lu,
        )
    except ValueError as exc:
        parser.error(str(exc))


def _analysis_bundle(
    args: argparse.Namespace,
    pipeline: RecorderSyncPipeline,
    *,
    audio_dir: Path,
    output_dir: Path,
) -> AnalysisBundle:
    analysis_report = getattr(args, "analysis_report", None)
    if analysis_report is not None:
        bundle = load_analysis_report(
            analysis_report,
            expected_video_dir=args.video_dir,
        )
        print(f"분석 리포트 재사용: {analysis_report}", file=sys.stderr)
        return bundle
    return pipeline.analyze(
        args.video_dir,
        audio_dir,
        output_dir=output_dir,
        match_options=_match_options(args),
        session_gap_seconds=args.session_gap_seconds,
        selection_callback=_print_selection,
        progress_callback=_print_progress,
    )


def _print_process_summaries(report: MatchReport) -> None:
    """영상별 처리 방식, 믹스 추천, 음량 검증 결과를 stderr에 한 줄씩 요약한다."""

    for match, decision in zip(report.matches, report.video_processing, strict=False):
        if decision is not None:
            print(f"[영상 처리] {format_video_processing_summary(match, decision)}", file=sys.stderr)
    for match, recommendation in zip(report.matches, report.mix_recommendations, strict=False):
        if recommendation is not None:
            print(f"[믹스 추천] {format_mix_recommendation_summary(match, recommendation)}", file=sys.stderr)
    for match, audio_levels in zip(report.matches, report.audio_levels, strict=False):
        if audio_levels is not None:
            print(f"[음량 검증] {format_audio_level_summary(match, audio_levels)}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = list(argv) if argv is not None else sys.argv[1:]
    if not arguments:
        parser.print_help()
        return 0
    args = parser.parse_args(arguments)
    pipeline = RecorderSyncPipeline()
    audio_dir = args.audio_dir or args.video_dir
    output_dir = args.output_dir or args.video_dir / "replace"
    report_language = ReportLanguage(args.report_language)
    render_mode = RenderMode(args.mode) if args.command == "process" else RenderMode.REPLACE
    mix_profile = MixProfile(args.mix_profile) if args.command == "process" else MixProfile.CONSERVATIVE
    _validate_process_options(parser, args, render_mode)
    _validate_report_option(parser, args)
    audio_level_policy = _audio_level_policy(parser, args)
    report_path = _report_path(args, output_dir)

    try:
        _ensure_report_location(args, report_path, output_dir)
        _ensure_report_keeps_sources(report_path, (args.video_dir, audio_dir))
        bundle = _analysis_bundle(
            args,
            pipeline,
            audio_dir=audio_dir,
            output_dir=output_dir,
        )
        # 재사용 분석 리포트의 오디오는 VIDEO_DIR 밖에 있고 미디어 확장자가 없는 실제 경로일 수 있으므로
        # 기록된 원본 파일 자체와 그 폴더로 다시 확인한다.
        source_paths = bundle.source_paths()
        _ensure_report_keeps_sources(report_path, (path.parent for path in source_paths), source_paths)
        if args.command == "analyze":
            report = bundle.report()
            report = replace(
                report,
                recommended_command=_recommended_process_command(args, report),
                include_recommended_command=True,
            )
        elif args.dry_run and mix_profile is not MixProfile.AUTO:
            report = _dry_run_report(
                bundle,
                output_dir,
                mode=render_mode,
                recommended_only=args.recommended_only,
                output_prefix=args.output_prefix,
                output_suffix=args.output_suffix,
                video_mode=VideoMode(args.video_mode),
            )
        else:
            report = pipeline.process(
                bundle,
                output_dir,
                mode=render_mode,
                recommended_only=args.recommended_only,
                mix_profile=mix_profile,
                recommend_mix_only=args.dry_run and mix_profile is MixProfile.AUTO,
                camera_audio_volume=args.camera_audio_volume,
                external_audio_volume=args.external_audio_volume,
                external_highpass_hz=args.external_highpass_hz,
                overwrite=args.overwrite,
                output_prefix=args.output_prefix,
                output_suffix=args.output_suffix,
                audio_level_policy=audio_level_policy,
                video_mode=VideoMode(args.video_mode),
                progress_callback=_print_progress,
            )

        if args.command == "process":
            _print_process_summaries(report)

        if report_path is not None:
            if args.command == "analyze":
                write_analysis_report(
                    report,
                    bundle,
                    report_path,
                    language=report_language,
                )
            else:
                report.write(report_path, language=report_language)
        if args.command == "analyze" and not args.json:
            print(report.to_text(language=report_language))
        else:
            print(report.to_json(language=report_language))
        return _exit_code(
            report,
            accept_partial=args.command == "process" and render_mode is RenderMode.FALLBACK,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"recordersync: {exc}", file=sys.stderr)
        return 1
