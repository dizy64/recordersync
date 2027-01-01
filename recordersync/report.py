"""사람용 분석 목록과 자동화 가능한 JSON 리포트."""

from __future__ import annotations

import json
import os
import shlex
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import cast

from recordersync.audio_levels import AudioLevelMetrics, AudioLevelPolicy, AudioLevelReport
from recordersync.decoding import STALL_LIMIT_MINUTES, STALLED_REASON
from recordersync.mix_analysis import MixRecommendation, MixSourceMetrics
from recordersync.models import AudioMatch, MatchStatus, RecordingSession
from recordersync.recommendation import (
    ModeRecommendation,
    RecommendationReason,
    recommend_mode,
)
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoProcessingDecision,
    copy_unavailable_message,
)

REPORT_VERSION = 5


class ReportLanguage(StrEnum):
    """사람이 읽는 리포트 사유의 지원 언어."""

    KO = "ko"
    EN = "en"


_KOREAN_STALLED_REASON = f"FFmpeg가 {STALL_LIMIT_MINUTES}분 동안 진행하지 않아 중단했습니다"

_KOREAN_REASONS = {
    "All recording sessions are shorter than the video feature": "모든 녹음 세션이 영상 오디오 특징보다 짧습니다.",
    "Match confidence is below the configured threshold": "매칭 신뢰도가 설정된 기준보다 낮습니다.",
    "Best match is not sufficiently distinct from the runner-up": (
        "최상위 후보와 차순위 후보의 차이가 충분하지 않습니다."
    ),
    "Camera audio is required for automatic matching": "자동 매칭에는 카메라 오디오가 필요합니다.",
    "Matched result is missing render metadata": "매칭 결과에 렌더 메타데이터가 없습니다.",
    "Match does not belong to the supplied recording session": "매칭이 제공된 녹음 세션에 속하지 않습니다.",
    "Match does not belong to the supplied recording sessions": "매칭이 제공된 녹음 세션들에 속하지 않습니다.",
    "Session mapping keys must match RecordingSession.id": ("세션 인덱스 키는 RecordingSession.id와 일치해야 합니다."),
    "Match video path does not match supplied video": "매칭 영상 경로가 제공된 영상과 일치하지 않습니다.",
    "Output path must not overwrite the source video": "출력 경로는 원본 영상을 덮어쓸 수 없습니다.",
    "Output path must not overwrite source recorder audio": "출력 경로는 원본 레코더 오디오를 덮어쓸 수 없습니다.",
    "Output path is shared with another video in this batch": "같은 배치의 다른 영상과 출력 경로가 겹칩니다.",
    "Output path is an existing directory": "출력 경로에 같은 이름의 폴더가 있습니다.",
    "Output directory must be a folder": "출력 폴더 경로에 폴더가 아닌 파일이 있습니다.",
    "FFmpeg reported success but produced no output file": (
        "FFmpeg가 성공을 보고했지만 출력 파일을 만들지 않았습니다."
    ),
    "mix mode requires camera audio": "mix 모드에는 카메라 오디오가 필요합니다.",
    "fallback mode requires camera audio": "fallback 모드에는 카메라 오디오가 필요합니다.",
    "Only part of the camera audio matched the external recording": "카메라 오디오의 일부만 외부 녹음과 일치합니다.",
    "Loudness target conflicts with true-peak ceiling": "목표 음량과 true peak 제한이 충돌합니다.",
    "Input audio analysis failed": "입력 오디오 음량 분석에 실패했습니다.",
    "Final AAC validation failed": "최종 AAC 음량 검증에 실패했습니다.",
    "Automatic mix analysis failed": "자동 mix 분석에 실패했습니다.",
    STALLED_REASON: f"{_KOREAN_STALLED_REASON}.",
}

_KOREAN_REASON_PREFIXES = {
    "Output already exists: ": "출력 파일이 이미 존재합니다: ",
    "No audio stream found: ": "오디오 스트림을 찾을 수 없습니다: ",
    "No video stream found: ": "비디오 스트림을 찾을 수 없습니다: ",
    "Camera audio starts after the last video frame: ": "카메라 오디오가 마지막 영상 프레임 뒤에서 시작합니다: ",
    "Timed out probing media: ": "미디어 정보를 읽는 중 시간 제한을 초과했습니다: ",
    "Failed to probe ": "미디어 정보를 읽지 못했습니다: ",
    "Invalid ffprobe JSON for ": "ffprobe JSON이 올바르지 않습니다: ",
    "Invalid ffprobe payload for ": "ffprobe 결과가 올바르지 않습니다: ",
    "Timed out extracting audio features: ": "오디오 특징을 추출하는 중 시간 제한을 초과했습니다: ",
    "Failed to decode audio from ": "오디오를 디코딩하지 못했습니다: ",
    "Decoded audio is empty: ": "디코딩한 오디오가 비어 있습니다: ",
    "FFmpeg render failed with VideoToolbox and libx265: ": (
        "VideoToolbox와 libx265 FFmpeg 렌더가 모두 실패했습니다: "
    ),
    "Invalid duration: ": "영상 길이가 올바르지 않습니다: ",
    "FFmpeg video stream copy failed: ": "원본 영상 스트림 복사에 실패했습니다: ",
    "Recorder audio could not be read to the end: ": "녹음을 끝까지 읽지 못했습니다: ",
    "Source video could not be read to the end: ": "원본 영상을 끝까지 읽지 못했습니다: ",
    "Failed to publish output: ": "출력 파일을 공개하지 못했습니다: ",
    f"{STALLED_REASON}: ": f"{_KOREAN_STALLED_REASON}: ",
}

_VIDEO_DECISION_REASONS = {
    ReportLanguage.KO: {
        VideoDecisionReason.COMPATIBLE_STREAM: "원본 영상 스트림을 재인코딩 없이 복사합니다.",
        VideoDecisionReason.ENCODE_REQUESTED: "영상 재인코딩을 요청했습니다.",
        VideoDecisionReason.UNSUPPORTED_CONTAINER: "원본 컨테이너가 MOV 또는 MP4로 확인되지 않습니다.",
        VideoDecisionReason.UNSUPPORTED_CODEC: "원본 영상이 HEVC(hvc1) 또는 H.264(avc1)로 확인되지 않습니다.",
        VideoDecisionReason.ROTATION_REQUIRED: "원본 영상에 화면 회전 또는 반전 적용이 필요합니다.",
        VideoDecisionReason.HDR_CONVERSION_REQUIRED: "원본 영상에 HDR에서 SDR로의 변환이 필요합니다.",
        VideoDecisionReason.UNSUPPORTED_COLOR: "원본 색 기준(primaries) 또는 matrix가 BT.709가 아닙니다.",
    },
    ReportLanguage.EN: {
        VideoDecisionReason.COMPATIBLE_STREAM: "The source video stream is copied without re-encoding.",
        VideoDecisionReason.ENCODE_REQUESTED: "Video re-encoding was requested.",
        VideoDecisionReason.UNSUPPORTED_CONTAINER: "The source container is not identified as MOV or MP4.",
        VideoDecisionReason.UNSUPPORTED_CODEC: "The source video is not identified as HEVC (hvc1) or H.264 (avc1).",
        VideoDecisionReason.ROTATION_REQUIRED: "The source video requires display rotation or flip.",
        VideoDecisionReason.HDR_CONVERSION_REQUIRED: "The source video requires HDR to SDR conversion.",
        VideoDecisionReason.UNSUPPORTED_COLOR: "The source color primaries or matrix are not BT.709.",
    },
}
_COPY_FAILURE_REASONS = (
    VideoDecisionReason.UNSUPPORTED_CONTAINER,
    VideoDecisionReason.UNSUPPORTED_CODEC,
    VideoDecisionReason.ROTATION_REQUIRED,
    VideoDecisionReason.HDR_CONVERSION_REQUIRED,
    VideoDecisionReason.UNSUPPORTED_COLOR,
)
_KOREAN_REASONS.update(
    {
        copy_unavailable_message(reason): (
            f"원본 영상 스트림을 복사할 수 없습니다. {_VIDEO_DECISION_REASONS[ReportLanguage.KO][reason]}"
        )
        for reason in _COPY_FAILURE_REASONS
    }
)

_RECOMMENDATION_REASONS = {
    ReportLanguage.KO: {
        RecommendationReason.FULL_MATCH: "카메라 오디오 전체가 외부 녹음과 일치합니다.",
        RecommendationReason.RELIABLE_PARTIAL: "충분히 길고 넓은 부분 매칭이 확인되었습니다.",
        RecommendationReason.LOW_CONFIDENCE: "부분 매칭 신뢰도가 안전 추천 기준보다 낮습니다.",
        RecommendationReason.LOW_PEAK_MARGIN: "부분 매칭 후보가 다른 후보와 충분히 구분되지 않습니다.",
        RecommendationReason.LOW_COVERAGE: "일치 구간이 영상의 10%보다 적어 오탐 가능성이 있습니다.",
        RecommendationReason.SHORT_SEGMENTS: "연속 일치 구간이 추천에 필요한 길이보다 짧습니다.",
        RecommendationReason.UNMATCHED: "신뢰할 수 있는 일치 구간이 없습니다.",
        RecommendationReason.AMBIGUOUS: "후보가 불분명해 자동 처리를 권장하지 않습니다.",
        RecommendationReason.ERROR: "분석 오류가 있어 처리를 권장하지 않습니다.",
    },
    ReportLanguage.EN: {
        RecommendationReason.FULL_MATCH: "The full camera audio matches the external recording.",
        RecommendationReason.RELIABLE_PARTIAL: "A sufficiently long and well-covered partial match is available.",
        RecommendationReason.LOW_CONFIDENCE: "Partial-match confidence is below the safe recommendation threshold.",
        RecommendationReason.LOW_PEAK_MARGIN: "The partial match is not sufficiently distinct from other candidates.",
        RecommendationReason.LOW_COVERAGE: (
            "Matched segments cover less than 10% of the video and may be false positives."
        ),
        RecommendationReason.SHORT_SEGMENTS: (
            "Contiguous matched segments are too short for an automatic recommendation."
        ),
        RecommendationReason.UNMATCHED: "No reliable matching segment is available.",
        RecommendationReason.AMBIGUOUS: "The candidates are ambiguous, so automatic processing is not recommended.",
        RecommendationReason.ERROR: "An analysis error prevents an automatic processing recommendation.",
    },
}


UNSUPPORTED_DIRECT_WRITE_REASON = "Report path must be a writable FIFO, socket, terminal, or null device"


def _is_direct_write_descriptor(descriptor: int) -> bool:
    """FIFO·소켓·터미널·null 장치만 직접 쓴다.

    process substitution이나 `/dev/fd/N`으로 넘긴 서술자는 실행 환경에 따라 파이프·소켓·터미널일 수 있다.
    stdout을 가리키는 경로도 허용한다. 리포트 뒤에 CLI 출력이 이어 붙으므로 운영 가이드는 이 사용을 권장하지
    않는다. `/dev/rdiskN`처럼 저장 장치에 직접 접근하는 문자 장치도 있으므로 문자 장치 전체를 허용하지 않는다.
    """

    status = os.fstat(descriptor)
    if stat.S_ISFIFO(status.st_mode) or stat.S_ISSOCK(status.st_mode):
        return True
    if not stat.S_ISCHR(status.st_mode):
        return False
    return os.isatty(descriptor) or status.st_rdev == Path(os.devnull).stat().st_rdev


def is_special_file(path: Path) -> bool:
    """path가 일반 파일·폴더가 아닌 기존 파일(장치·FIFO·소켓)인지 확인한다."""

    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return not stat.S_ISREG(mode) and not stat.S_ISDIR(mode)


def can_write_directly(path: Path) -> bool:
    """분석 전에 path가 직접 쓸 수 있는 FIFO·소켓·터미널·null 장치인지 확인한다."""

    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    if stat.S_ISFIFO(mode):
        # FIFO를 미리 열었다 닫으면 읽는 쪽이 EOF를 받으므로 권한만 확인한다.
        return os.access(path, os.W_OK)
    if not stat.S_ISCHR(mode) and not stat.S_ISSOCK(mode):
        return False
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return _is_direct_write_descriptor(descriptor)
    finally:
        os.close(descriptor)


def _open_direct_write_target(path: Path) -> int | None:
    """특수 파일이면 직접 쓸 서술자를 돌려주고, 일반 파일·폴더·없는 경로이면 None을 돌려준다.

    판정은 경로의 stat이 아니라 실제로 연 대상으로 한다. 확인 뒤 경로가 원본을 가리키도록 바뀌어도 일반
    파일을 제자리에서 쓰지 않기 위해서다. 생성·자르기 플래그 없이 열므로 일반 파일이면 내용이 바뀌지 않는다.
    열 수 없는 특수 파일은 일반 파일로 교체하지 않고 오류를 그대로 올린다.
    """

    if not is_special_file(path):
        return None
    descriptor = os.open(path, os.O_WRONLY | os.O_NOCTTY)
    if _is_direct_write_descriptor(descriptor):
        return descriptor
    opened_regular_file = stat.S_ISREG(os.fstat(descriptor).st_mode)
    os.close(descriptor)
    if opened_regular_file:
        return None
    raise ValueError(UNSUPPORTED_DIRECT_WRITE_REASON)


def write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    """JSON을 같은 폴더의 임시 파일에 쓴 뒤 원자 교체한다.

    대상 파일을 제자리에서 잘라 쓰지 않으므로 대상이 다른 파일의 하드 링크여도 그 파일의 내용은 바뀌지 않고,
    쓰기 도중 예외가 나도 기존 리포트가 반쯤 쓰인 채로 남지 않는다. FIFO·소켓·터미널·`/dev/null`만 교체할 수
    없고 미디어의 하드 링크일 수도 없으므로 직접 쓴다. 일반 파일은 폴더에 쓸 수 없어도 제자리에서 쓰지 않는다.
    macOS의 `/dev/fd/N`처럼 stat 식별자가 실제 파일과 달라 원본 확인을 통과하는 경로가 있기 때문이다.
    """

    # 직렬화가 실패하면 직접 쓰기 대상에도 JSON 일부를 남기지 않도록 먼저 전체를 만든다.
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    descriptor = _open_direct_write_target(path)
    if descriptor is not None:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        # 리포트 이름을 접두사에 넣으면 이름 길이 한도에 가까운 리포트에서 임시 이름이 한도를 넘는다.
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".recordersync-report.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(text)
        temporary_path.replace(path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _translate_reason(reason: str | None, language: ReportLanguage) -> str | None:
    if reason is None or language is ReportLanguage.EN:
        return reason
    translated = _KOREAN_REASONS.get(reason)
    if translated is not None:
        return translated
    for prefix, translated_prefix in _KOREAN_REASON_PREFIXES.items():
        if reason.startswith(prefix):
            return f"{translated_prefix}{reason.removeprefix(prefix)}"
    return reason


def _recommendation_reason(
    recommendation: ModeRecommendation,
    language: ReportLanguage,
) -> str:
    return _RECOMMENDATION_REASONS[language][recommendation.reason]


def _recommendation_options(recommendation: ModeRecommendation) -> dict[str, float]:
    if recommendation.minimum_contiguous_seconds is None:
        return {}
    return {"min_partial_seconds": recommendation.minimum_contiguous_seconds}


def _audio_metrics_payload(metrics: AudioLevelMetrics) -> dict[str, object]:
    return {
        "channels": metrics.channels,
        "sample_rate": metrics.sample_rate,
        "integrated_loudness_lufs": metrics.integrated_loudness_lufs,
        "loudness_range_lu": metrics.loudness_range_lu,
        "sample_peak_dbfs": metrics.sample_peak_dbfs,
        "true_peak_dbtp": metrics.true_peak_dbtp,
        "duration_seconds": metrics.duration_seconds,
        "codec": metrics.codec,
        "decoder_error": metrics.decoder_error,
    }


def _audio_level_policy_payload(policy: AudioLevelPolicy) -> dict[str, object]:
    return {
        "target_lufs": policy.target_lufs,
        "maximum_true_peak_dbtp": policy.maximum_true_peak_dbtp,
        "output_channel_layout": policy.output_channel_layout.value,
        "loudness_tolerance_lu": policy.loudness_tolerance_lu,
        "dynamics": "none",
    }


def _audio_level_payload(report: AudioLevelReport) -> dict[str, object]:
    decision = report.decision
    return {
        "policy": _audio_level_policy_payload(report.policy),
        "input": _audio_metrics_payload(report.input_metrics) if report.input_metrics is not None else None,
        "decision": (
            {
                "requested_gain_db": decision.requested_gain_db,
                "maximum_safe_gain_db": decision.maximum_safe_gain_db,
                "applied_gain_db": decision.applied_gain_db,
                "expected_true_peak_dbtp": decision.expected_true_peak_dbtp,
                "conflict_db": decision.conflict_db,
                "limiter_free_lufs": decision.limiter_free_lufs,
            }
            if decision is not None
            else None
        ),
        "output": _audio_metrics_payload(report.output_metrics) if report.output_metrics is not None else None,
        "validation": {
            "passed": report.passed,
            "failures": list(report.validation_failures),
        },
    }


def _mix_source_payload(source: MixSourceMetrics) -> dict[str, object]:
    return {
        "audio": _audio_metrics_payload(source.audio_levels),
        "low_frequency_energy_ratio": source.low_frequency_energy_ratio,
        "spectral_centroid_hz": source.spectral_centroid_hz,
        "stereo_correlation": source.stereo_correlation,
        "stereo_side_to_mid_db": source.stereo_side_to_mid_db,
    }


def _mix_recommendation_payload(recommendation: MixRecommendation) -> dict[str, object]:
    policy = recommendation.policy
    status = (
        "application_error"
        if policy is not None and recommendation.failures
        else ("error" if recommendation.failures else ("applied" if recommendation.applied else "recommended"))
    )
    return {
        "status": status,
        "camera": _mix_source_payload(recommendation.camera) if recommendation.camera is not None else None,
        "external": _mix_source_payload(recommendation.external) if recommendation.external is not None else None,
        "policy": (
            {
                "camera_audio_volume": policy.camera_audio_volume,
                "external_audio_volume": policy.external_audio_volume,
                "external_gain_db": recommendation.external_gain_db,
                "external_highpass_hz": policy.external_highpass_hz,
                "audio_level_policy": _audio_level_policy_payload(policy.audio_level_policy),
            }
            if policy is not None
            else None
        ),
        "reasons": list(recommendation.reasons),
        "failures": list(recommendation.failures),
    }


def _video_processing_payload(
    decision: VideoProcessingDecision,
    language: ReportLanguage,
) -> dict[str, object]:
    return {
        "requested_mode": decision.requested_mode.value,
        "method": decision.method.value if decision.method is not None else None,
        "reason_code": decision.reason.value,
        "reason": _VIDEO_DECISION_REASONS[language][decision.reason],
    }


def _match_payload(
    match: AudioMatch,
    language: ReportLanguage,
    audio_levels: AudioLevelReport | None = None,
    mix_recommendation: MixRecommendation | None = None,
    video_processing: VideoProcessingDecision | None = None,
) -> dict[str, object]:
    recommendation = recommend_mode(match)
    payload: dict[str, object] = {
        "video": str(match.video_path),
        "status": match.status.value,
        "session_id": match.session_id,
        "external_start_seconds": match.external_start_seconds,
        "duration_seconds": match.duration_seconds,
        "tempo_ratio": match.tempo_ratio,
        "correlation": match.correlation,
        "peak_margin": match.peak_margin,
        "confidence": match.confidence,
        "coverage_ratio": match.coverage_ratio,
        "segments": [
            {
                "session_id": segment.session_id,
                "video_start_seconds": segment.video_start_seconds,
                "external_start_seconds": segment.external_start_seconds,
                "duration_seconds": segment.duration_seconds,
                "tempo_ratio": segment.tempo_ratio,
                "correlation": segment.correlation,
                "peak_margin": segment.peak_margin,
                "confidence": segment.confidence,
            }
            for segment in match.segments
        ],
        "reason": _translate_reason(match.reason, language),
        "output": str(match.output_path) if match.output_path else None,
        "recommended_mode": recommendation.mode.value if recommendation.mode else None,
        "recommendation_reason": _recommendation_reason(recommendation, language),
        "recommended_options": _recommendation_options(recommendation),
    }
    if audio_levels is not None:
        payload["audio_levels"] = _audio_level_payload(audio_levels)
    if mix_recommendation is not None:
        payload["mix_recommendation"] = _mix_recommendation_payload(mix_recommendation)
    if video_processing is not None:
        payload["video_processing"] = _video_processing_payload(video_processing, language)
    return payload


def format_video_processing_summary(
    match: AudioMatch,
    decision: VideoProcessingDecision,
) -> str:
    """CLI stderr에 표시할 영상별 처리 방식 한 줄 요약."""

    method = {VideoMethod.COPY: "원본 복사", VideoMethod.ENCODE: "재인코딩", None: "복사 불가"}[decision.method]
    reason = _VIDEO_DECISION_REASONS[ReportLanguage.KO][decision.reason]
    return f"{match.video_path.name} | 방식: {method} | 사유: {reason}"


def format_audio_level_summary(
    match: AudioMatch,
    report: AudioLevelReport,
) -> str:
    """CLI stderr에 표시할 영상별 음량 검증 한 줄 요약."""

    input_metrics = report.input_metrics
    decision = report.decision
    output_metrics = report.output_metrics
    status = "통과" if report.passed else "실패"
    output = (
        f"{output_metrics.integrated_loudness_lufs:.1f} LUFS / {output_metrics.true_peak_dbtp:.1f} dBTP"
        if output_metrics is not None
        else "없음"
    )
    if input_metrics is None or decision is None:
        summary = f"{match.video_path.name} | 음량 검증: {status} | 입력: 측정 실패 | 출력: {output}"
        if report.validation_failures:
            summary += f" | 실패: {'; '.join(report.validation_failures)}"
        return summary
    prefix = (
        f"{match.video_path.name} | 음량 검증: {status} | "
        f"입력: {input_metrics.integrated_loudness_lufs:.1f} LUFS / "
        f"{input_metrics.true_peak_dbtp:.1f} dBTP"
    )
    applied_gain = decision.applied_gain_db
    if applied_gain is None:
        return (
            f"{prefix} | 목표 gain: {decision.requested_gain_db:+.1f} dB | "
            f"안전 gain: {decision.maximum_safe_gain_db:+.1f} dB | "
            f"초과: {decision.conflict_db:.1f} dB | "
            f"limiter 없이 가능한 음량: {decision.limiter_free_lufs:.1f} LUFS | "
            f"출력: {output}"
        )
    summary = f"{prefix} | gain: {applied_gain:+.1f} dB | 출력: {output}"
    if report.validation_failures:
        summary += f" | 실패: {'; '.join(report.validation_failures)}"
    return summary


def format_mix_recommendation_summary(
    match: AudioMatch,
    recommendation: MixRecommendation,
) -> str:
    """CLI stderr에 표시할 자동 mix 추천 한 줄 요약."""

    if recommendation.policy is not None and recommendation.failures:
        return f"{match.video_path.name} | 상태: 적용 실패 | {'; '.join(recommendation.failures)}"
    if not recommendation.passed or recommendation.policy is None:
        failures = "; ".join(recommendation.failures) or "unknown analysis failure"
        return f"{match.video_path.name} | 상태: 실패 | {failures}"
    status = "적용" if recommendation.applied else "추천"
    gain = cast(float, recommendation.external_gain_db)
    highpass = recommendation.policy.external_highpass_hz
    highpass_label = "해제" if highpass is None else f"{highpass:g} Hz"
    return f"{match.video_path.name} | 상태: {status} | 외부 gain: {gain:+.1f} dB | 외부 HPF: {highpass_label}"


@dataclass(frozen=True, slots=True)
class MatchReport:
    sessions: tuple[RecordingSession, ...]
    matches: tuple[AudioMatch, ...]
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    recommended_command: tuple[str, ...] | None = None
    include_recommended_command: bool = False
    audio_levels: tuple[AudioLevelReport | None, ...] = ()
    mix_recommendations: tuple[MixRecommendation | None, ...] = ()
    video_processing: tuple[VideoProcessingDecision | None, ...] = ()

    def __post_init__(self) -> None:
        if self.audio_levels and len(self.audio_levels) != len(self.matches):
            raise ValueError("audio_levels must be empty or align with matches")
        if self.mix_recommendations and len(self.mix_recommendations) != len(self.matches):
            raise ValueError("mix_recommendations must be empty or align with matches")
        if self.video_processing and len(self.video_processing) != len(self.matches):
            raise ValueError("video_processing must be empty or align with matches")

    def _summary(self) -> dict[str, int]:
        return {
            "total": len(self.matches),
            "matched": sum(match.status is MatchStatus.MATCHED for match in self.matches),
            "partial": sum(match.status is MatchStatus.PARTIAL for match in self.matches),
            "unmatched": sum(match.status is MatchStatus.UNMATCHED for match in self.matches),
            "ambiguous": sum(match.status is MatchStatus.AMBIGUOUS for match in self.matches),
            "error": sum(match.status is MatchStatus.ERROR for match in self.matches),
        }

    def to_dict(self, *, language: ReportLanguage = ReportLanguage.KO) -> dict[str, object]:
        audio_levels = self.audio_levels or (None,) * len(self.matches)
        mix_recommendations = self.mix_recommendations or (None,) * len(self.matches)
        video_processing = self.video_processing or (None,) * len(self.matches)
        payload: dict[str, object] = {
            "version": REPORT_VERSION,
            "language": language.value,
            "created_at": self.created_at.isoformat(),
            "summary": self._summary(),
            "audio_sessions": [
                {
                    "id": session.id,
                    "duration_seconds": session.duration_seconds,
                    "chunks": [str(chunk.path) for chunk in session.chunks],
                }
                for session in self.sessions
            ],
            "matches": [
                _match_payload(
                    match,
                    language,
                    match_audio_levels,
                    match_mix_recommendation,
                    match_video_processing,
                )
                for match, match_audio_levels, match_mix_recommendation, match_video_processing in zip(
                    self.matches,
                    audio_levels,
                    mix_recommendations,
                    video_processing,
                    strict=True,
                )
            ],
        }
        if self.include_recommended_command:
            payload["recommended_command"] = (
                list(self.recommended_command) if self.recommended_command is not None else None
            )
        return payload

    def to_json(self, *, language: ReportLanguage = ReportLanguage.KO) -> str:
        return json.dumps(self.to_dict(language=language), ensure_ascii=False, indent=2)

    def to_text(self, *, language: ReportLanguage = ReportLanguage.KO) -> str:
        """영상별 핵심 매칭 결과만 사람이 읽기 쉬운 목록으로 반환한다."""

        summary = self._summary()
        total = summary["total"]
        matched = summary["matched"]
        partial = summary["partial"]
        overall_rate = matched / total * 100 if total else 0.0

        if language is ReportLanguage.KO:
            summary_line = (
                f"분석 결과: {matched}/{total}개 전체 매칭, {partial}개 부분 매칭"
                if partial
                else f"분석 결과: {matched}/{total}개 매칭 ({overall_rate:.1f}%)"
            )
            matched_label, yes, partial_value, no = "매칭 여부", "성공", "부분", "실패"
            confidence_label, reason_label = "매칭률", "사유"
            coverage_label, segment_label = "레코더 사용", "구간"
            recommendation_label, hold = "추천", "처리 보류"
            recommendation_reason_label = "추천 사유"
            missing_reason = "사유를 확인할 수 없습니다."
        else:
            summary_line = (
                f"Analysis result: {matched}/{total} fully matched, {partial} partially matched"
                if partial
                else f"Analysis result: {matched}/{total} matched ({overall_rate:.1f}%)"
            )
            matched_label, yes, partial_value, no = "matched", "yes", "partial", "no"
            confidence_label, reason_label = "match confidence", "reason"
            coverage_label, segment_label = "recorder coverage", "segments"
            recommendation_label, hold = "recommendation", "hold"
            recommendation_reason_label = "recommendation reason"
            missing_reason = "reason unavailable"

        lines = [summary_line]
        for match in self.matches:
            recommendation = recommend_mode(match)
            is_matched = match.status is MatchStatus.MATCHED
            is_partial = match.status is MatchStatus.PARTIAL
            match_value = partial_value if is_partial else (yes if is_matched else no)
            line = (
                f"- {match.video_path.name} | {matched_label}: {match_value} | "
                f"{confidence_label}: {match.confidence * 100:.1f}%"
            )
            if is_partial:
                segment_count = (
                    f"{len(match.segments)}개" if language is ReportLanguage.KO else str(len(match.segments))
                )
                line = (
                    f"{line} | {coverage_label}: {match.coverage_ratio * 100:.1f}% | {segment_label}: {segment_count}"
                )
            elif not is_matched:
                reason = _translate_reason(match.reason, language) or missing_reason
                line = f"{line} | {reason_label}: {reason}"
            recommendation_value = recommendation.mode.value if recommendation.mode is not None else hold
            line = f"{line} | {recommendation_label}: {recommendation_value}"
            if is_partial:
                line = f"{line} | {recommendation_reason_label}: {_recommendation_reason(recommendation, language)}"
            lines.append(line)
        if self.include_recommended_command:
            lines.append("")
            if self.recommended_command is not None:
                command_label = "추천 실행" if language is ReportLanguage.KO else "Recommended command"
                lines.extend((f"{command_label}:", f"  {shlex.join(self.recommended_command)}"))
            elif language is ReportLanguage.KO:
                lines.append("추천 실행 명령 없음: 신뢰할 수 있는 매칭이 없습니다.")
            else:
                lines.append("No recommended command: no reliable match is available.")
        return "\n".join(lines)

    def write(self, path: Path, *, language: ReportLanguage = ReportLanguage.KO) -> None:
        write_json_atomic(path, self.to_dict(language=language))
