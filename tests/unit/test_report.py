"""분석·처리 결과 JSON 계약."""

from __future__ import annotations

import json
import os
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from recordersync.audio_levels import (
    AudioLevelMetrics,
    AudioLevelPolicy,
    AudioLevelReport,
    OutputChannelLayout,
    decide_static_gain,
)
from recordersync.decoding import STALLED_REASON
from recordersync.mix_analysis import MixRecommendation, MixSourceMetrics
from recordersync.models import (
    AudioChunk,
    AudioMatch,
    AudioMatchSegment,
    MatchStatus,
    RecordingSession,
)
from recordersync.render import MixPolicy
from recordersync.report import (
    MatchReport,
    ReportLanguage,
    format_audio_level_summary,
    format_mix_recommendation_summary,
    format_video_processing_summary,
    write_json_atomic,
)
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoMode,
    VideoProcessingDecision,
    copy_unavailable_message,
)


def test_처리_리포트는_하드_링크로_연결된_기존_파일의_내용을_바꾸지_않고_교체한다(tmp_path: Path) -> None:
    linked = tmp_path / "linked.bin"
    linked.write_bytes(b"linked data")
    report_path = tmp_path / "report.json"
    report_path.hardlink_to(linked)

    MatchReport(sessions=(), matches=()).write(report_path)

    assert linked.read_bytes() == b"linked data"
    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["total"] == 0
    assert sorted(path.name for path in tmp_path.iterdir()) == ["linked.bin", "report.json"]


def test_처리_리포트는_파일_이름_한도에_가까운_이름에도_쓴다(tmp_path: Path) -> None:
    report_path = tmp_path / f"{'r' * 245}.json"

    MatchReport(sessions=(), matches=()).write(report_path)

    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["total"] == 0
    assert [path.name for path in tmp_path.iterdir()] == [report_path.name]


def test_처리_리포트는_심볼릭_링크가_가리키는_파일을_바꾸지_않고_링크_자리를_교체한다(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text("previous", encoding="utf-8")
    report_path = tmp_path / "report.json"
    report_path.symlink_to(target)

    MatchReport(sessions=(), matches=()).write(report_path)

    assert target.read_text(encoding="utf-8") == "previous"
    assert not report_path.is_symlink()
    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["total"] == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 폴더 쓰기 권한 제한을 받지 않는다")
def test_처리_리포트는_쓸_수_없는_폴더의_기존_파일을_제자리에서_바꾸지_않는다(tmp_path: Path) -> None:
    folder = tmp_path / "locked"
    folder.mkdir()
    report_path = folder / "report.json"
    report_path.write_text("previous", encoding="utf-8")
    folder.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            MatchReport(sessions=(), matches=()).write(report_path)
    finally:
        folder.chmod(0o755)

    assert report_path.read_text(encoding="utf-8") == "previous"
    assert [path.name for path in folder.iterdir()] == ["report.json"]


def test_처리_리포트는_원자_교체할_수_없는_특수_파일에_직접_쓴다() -> None:
    MatchReport(sessions=(), matches=()).write(Path(os.devnull))

    assert stat.S_ISCHR(Path(os.devnull).stat().st_mode)


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 파일 쓰기 권한 제한을 받지 않는다")
def test_처리_리포트는_열_수_없는_FIFO를_일반_파일로_교체하지_않는다(tmp_path: Path) -> None:
    fifo = tmp_path / "report.fifo"
    os.mkfifo(fifo, 0o444)

    with pytest.raises(PermissionError):
        MatchReport(sessions=(), matches=()).write(fifo)

    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    assert [path.name for path in tmp_path.iterdir()] == ["report.fifo"]


def test_처리_리포트는_null_장치가_아닌_문자_장치에_쓰지_않는다() -> None:
    with pytest.raises(ValueError, match="writable FIFO, socket, terminal, or null device"):
        MatchReport(sessions=(), matches=()).write(Path("/dev/zero"))


def test_리포트_직접_쓰기는_직렬화에_실패하면_아무것도_쓰지_않는다() -> None:
    master, terminal = os.openpty()
    try:
        with pytest.raises(TypeError):
            write_json_atomic(Path(os.ttyname(terminal)), {"value": object()})
        os.set_blocking(master, False)
        with pytest.raises(BlockingIOError):
            os.read(master, 4096)
    finally:
        os.close(terminal)
        os.close(master)


def test_처리_리포트는_FIFO를_교체하지_않고_직접_쓴다(tmp_path: Path) -> None:
    fifo = tmp_path / "report.fifo"
    os.mkfifo(fifo)
    received: list[str] = []
    reader = threading.Thread(target=lambda: received.append(fifo.read_text(encoding="utf-8")), daemon=True)
    reader.start()

    MatchReport(sessions=(), matches=()).write(fifo)
    reader.join(timeout=5)

    assert json.loads(received[0])["summary"]["total"] == 0
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


def test_처리_리포트는_특수_파일_확인_뒤_일반_파일로_바뀐_경로를_제자리에서_쓰지_않는다(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 확인 시점에는 특수 파일이던 경로가 쓰기 직전에 원본의 링크로 바뀐 경쟁 상황을 재현한다.
    source = tmp_path / "source.wav"
    source.write_bytes(b"source audio")
    report_path = tmp_path / "report.json"
    report_path.hardlink_to(source)
    real_stat = Path.stat

    def stat_seen_before_swap(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        result = real_stat(path, follow_symlinks=follow_symlinks)
        if path == report_path:
            return os.stat_result((stat.S_IFCHR | 0o666, *tuple(result)[1:]))
        return result

    monkeypatch.setattr(Path, "stat", stat_seen_before_swap)

    MatchReport(sessions=(), matches=()).write(report_path)

    assert source.read_bytes() == b"source audio"
    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["total"] == 0


def test_리포트_쓰기는_직렬화에_실패해도_기존_리포트를_보존하고_임시_파일을_지운다(tmp_path: Path) -> None:
    report_path = tmp_path / "report.json"
    report_path.write_text("previous", encoding="utf-8")

    with pytest.raises(TypeError):
        write_json_atomic(report_path, {"value": object()})

    assert report_path.read_text(encoding="utf-8") == "previous"
    assert [path.name for path in tmp_path.iterdir()] == ["report.json"]


def test_매칭_리포트는_세션과_매칭과_요약을_직렬화한다() -> None:
    session = RecordingSession(
        "session-001",
        (AudioChunk(Path("a.wav"), 60, 48_000, 2, "pcm_f32le", None),),
    )
    matches = (
        AudioMatch(
            Path("a.mov"),
            10,
            MatchStatus.MATCHED,
            session_id="session-001",
            external_start_seconds=2.5,
            confidence=0.9,
            output_path=Path("replace/a.mp4"),
        ),
        AudioMatch(
            Path("b.mov"),
            8,
            MatchStatus.AMBIGUOUS,
            reason="Best match is not sufficiently distinct from the runner-up",
        ),
    )
    report = MatchReport(
        sessions=(session,),
        matches=matches,
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    payload = json.loads(report.to_json())

    assert payload["version"] == 5
    assert payload["language"] == "ko"
    assert payload["summary"] == {
        "total": 2,
        "matched": 1,
        "partial": 0,
        "unmatched": 0,
        "ambiguous": 1,
        "error": 0,
    }
    assert payload["audio_sessions"][0]["chunks"] == ["a.wav"]
    assert payload["matches"][0]["external_start_seconds"] == 2.5
    assert payload["matches"][0]["recommended_mode"] == "replace"
    assert payload["matches"][0]["recommendation_reason"] == "카메라 오디오 전체가 외부 녹음과 일치합니다."
    assert payload["matches"][0]["recommended_options"] == {}
    assert payload["matches"][1]["reason"] == "최상위 후보와 차순위 후보의 차이가 충분하지 않습니다."
    assert payload["matches"][1]["recommended_mode"] is None
    assert "audio_levels" not in payload["matches"][0]


def test_처리_리포트는_음량_측정_gain_결정과_최종_AAC_검증을_직렬화한다() -> None:
    match = AudioMatch(
        Path("clip.mov"),
        30,
        MatchStatus.MATCHED,
        session_id="session-001",
        external_start_seconds=2.5,
        output_path=Path("replace/clip.mp4"),
    )
    policy = AudioLevelPolicy(
        target_lufs=-16.0,
        maximum_true_peak_dbtp=-1.0,
        output_channel_layout=OutputChannelLayout.STEREO,
        loudness_tolerance_lu=0.5,
    )
    input_metrics = AudioLevelMetrics(2, 48_000, -20.0, 7.0, -8.1, -8.0, 30.0, "pcm_f32le")
    output_metrics = AudioLevelMetrics(2, 48_000, -16.2, 7.0, -1.2, -1.1, 30.0, "aac")
    audio_levels = AudioLevelReport(
        policy=policy,
        input_metrics=input_metrics,
        decision=decide_static_gain(input_metrics, policy),
        output_metrics=output_metrics,
    )
    report = MatchReport(
        sessions=(),
        matches=(match,),
        audio_levels=(audio_levels,),
        created_at=datetime(2026, 7, 27, tzinfo=UTC),
    )

    payload = report.to_dict()

    assert payload["matches"][0]["audio_levels"] == {
        "policy": {
            "target_lufs": -16.0,
            "maximum_true_peak_dbtp": -1.0,
            "output_channel_layout": "stereo",
            "loudness_tolerance_lu": 0.5,
            "dynamics": "none",
        },
        "input": {
            "channels": 2,
            "sample_rate": 48_000,
            "integrated_loudness_lufs": -20.0,
            "loudness_range_lu": 7.0,
            "sample_peak_dbfs": -8.1,
            "true_peak_dbtp": -8.0,
            "duration_seconds": 30.0,
            "codec": "pcm_f32le",
            "decoder_error": None,
        },
        "decision": {
            "requested_gain_db": 4.0,
            "maximum_safe_gain_db": 7.0,
            "applied_gain_db": 4.0,
            "expected_true_peak_dbtp": -4.0,
            "conflict_db": 0.0,
            "limiter_free_lufs": -13.0,
        },
        "output": {
            "channels": 2,
            "sample_rate": 48_000,
            "integrated_loudness_lufs": -16.2,
            "loudness_range_lu": 7.0,
            "sample_peak_dbfs": -1.2,
            "true_peak_dbtp": -1.1,
            "duration_seconds": 30.0,
            "codec": "aac",
            "decoder_error": None,
        },
        "validation": {"passed": True, "failures": []},
    }
    assert format_audio_level_summary(match, audio_levels) == (
        "clip.mov | 음량 검증: 통과 | 입력: -20.0 LUFS / -8.0 dBTP | gain: +4.0 dB | 출력: -16.2 LUFS / -1.1 dBTP"
    )


def test_처리_리포트는_자동_mix의_원본_측정값과_적용_정책을_직렬화한다() -> None:
    match = AudioMatch(
        Path("clip.mov"),
        30,
        MatchStatus.MATCHED,
        session_id="session-001",
        external_start_seconds=2.5,
        output_path=Path("replace/clip.mp4"),
    )
    level_policy = AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5)
    levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 30, "float_analysis")
    camera = MixSourceMetrics(levels, 0.2, 1_300, 0.8, -18)
    external = MixSourceMetrics(
        AudioLevelMetrics(1, 48_000, -20, 8, 7.6, 7.7, 30, "float_analysis"),
        0.35,
        1_000,
        None,
        None,
    )
    recommendation = MixRecommendation(
        camera=camera,
        external=external,
        policy=MixPolicy(1.0, 0.2, 100, level_policy),
        external_gain_db=-13.9794,
        reasons=("외부 true peak 여유를 우선했습니다.",),
        applied=True,
    )
    report = MatchReport(
        sessions=(),
        matches=(match,),
        mix_recommendations=(recommendation,),
        created_at=datetime(2026, 7, 28, tzinfo=UTC),
    )

    payload = report.to_dict()["matches"][0]["mix_recommendation"]

    assert payload == {
        "status": "applied",
        "camera": {
            "audio": {
                "channels": 2,
                "sample_rate": 48_000,
                "integrated_loudness_lufs": -12,
                "loudness_range_lu": 7,
                "sample_peak_dbfs": -1.1,
                "true_peak_dbtp": -1,
                "duration_seconds": 30,
                "codec": "float_analysis",
                "decoder_error": None,
            },
            "low_frequency_energy_ratio": 0.2,
            "spectral_centroid_hz": 1_300,
            "stereo_correlation": 0.8,
            "stereo_side_to_mid_db": -18,
        },
        "external": {
            "audio": {
                "channels": 1,
                "sample_rate": 48_000,
                "integrated_loudness_lufs": -20,
                "loudness_range_lu": 8,
                "sample_peak_dbfs": 7.6,
                "true_peak_dbtp": 7.7,
                "duration_seconds": 30,
                "codec": "float_analysis",
                "decoder_error": None,
            },
            "low_frequency_energy_ratio": 0.35,
            "spectral_centroid_hz": 1_000,
            "stereo_correlation": None,
            "stereo_side_to_mid_db": None,
        },
        "policy": {
            "camera_audio_volume": 1.0,
            "external_audio_volume": 0.2,
            "external_gain_db": -13.9794,
            "external_highpass_hz": 100,
            "audio_level_policy": {
                "target_lufs": -16,
                "maximum_true_peak_dbtp": -1,
                "output_channel_layout": "stereo",
                "loudness_tolerance_lu": 0.5,
                "dynamics": "none",
            },
        },
        "reasons": ["외부 true peak 여유를 우선했습니다."],
        "failures": [],
    }


def test_자동_mix_요약은_추천과_적용_실패를_구분한다() -> None:
    match = AudioMatch(Path("clip.mov"), 30, MatchStatus.MATCHED)
    level_policy = AudioLevelPolicy(-16, -1, OutputChannelLayout.STEREO, 0.5)
    levels = AudioLevelMetrics(2, 48_000, -12, 7, -1.1, -1, 30, "float_analysis")
    source = MixSourceMetrics(levels, 0.2, 1_300, 0.8, -18)
    recommendation = MixRecommendation(
        camera=source,
        external=source,
        policy=MixPolicy(1.0, 10 ** (-12 / 20), None, level_policy),
        external_gain_db=-12,
        reasons=("측정 기반 보수 감쇠",),
    )

    assert format_mix_recommendation_summary(match, recommendation) == (
        "clip.mov | 상태: 추천 | 외부 gain: -12.0 dB | 외부 HPF: 해제"
    )
    assert (
        format_mix_recommendation_summary(
            match,
            recommendation.with_application_failure("final AAC validation failed"),
        )
        == "clip.mov | 상태: 적용 실패 | final AAC validation failed"
    )
    assert (
        format_mix_recommendation_summary(
            match,
            MixRecommendation.failed("camera analysis error: invalid frame"),
        )
        == "clip.mov | 상태: 실패 | camera analysis error: invalid frame"
    )


def test_사람용_음량_요약은_peak_충돌의_필수_판정값을_표시한다() -> None:
    match = AudioMatch(Path("clip.mov"), 30, MatchStatus.ERROR)
    policy = AudioLevelPolicy(-7.3, -1.0, OutputChannelLayout.MONO, 0.5)
    input_metrics = AudioLevelMetrics(1, 48_000, -11.1, 10.6, 7.73, 7.7, 30.0, "aac")
    audio_levels = AudioLevelReport(
        policy=policy,
        input_metrics=input_metrics,
        decision=decide_static_gain(input_metrics, policy),
        validation_failures=("loudness target conflicts with true-peak ceiling",),
    )

    assert format_audio_level_summary(match, audio_levels) == (
        "clip.mov | 음량 검증: 실패 | 입력: -11.1 LUFS / 7.7 dBTP | "
        "목표 gain: +3.8 dB | 안전 gain: -8.7 dB | 초과: 12.5 dB | "
        "limiter 없이 가능한 음량: -19.8 LUFS | 출력: 없음"
    )


def test_사람용_음량_요약은_입력_분석_실패를_표시한다() -> None:
    match = AudioMatch(Path("clip.mov"), 30, MatchStatus.ERROR)
    policy = AudioLevelPolicy(-16.0, -1.0, OutputChannelLayout.MONO, 0.5)
    audio_levels = AudioLevelReport(
        policy=policy,
        validation_failures=("input analysis error: invalid frame",),
    )

    assert format_audio_level_summary(match, audio_levels) == (
        "clip.mov | 음량 검증: 실패 | 입력: 측정 실패 | 출력: 없음 | 실패: input analysis error: invalid frame"
    )


@pytest.mark.parametrize(
    ("reason", "translated"),
    [
        (
            "Loudness target conflicts with true-peak ceiling",
            "목표 음량과 true peak 제한이 충돌합니다.",
        ),
        ("Input audio analysis failed", "입력 오디오 음량 분석에 실패했습니다."),
        ("Final AAC validation failed", "최종 AAC 음량 검증에 실패했습니다."),
    ],
)
def test_음량_안전_오류_사유는_한국어로_직렬화한다(
    reason: str,
    translated: str,
) -> None:
    report = MatchReport(
        sessions=(),
        matches=(AudioMatch(Path("clip.mov"), 30, MatchStatus.ERROR, reason=reason),),
    )

    assert report.to_dict()["matches"][0]["reason"] == translated


def test_매칭_리포트는_부분_구간과_레코더_사용률을_표시한다() -> None:
    match = AudioMatch(
        Path("partial.mov"),
        10,
        MatchStatus.PARTIAL,
        confidence=0.85,
        peak_margin=0.1,
        reason="Only part of the camera audio matched the external recording",
        segments=(
            AudioMatchSegment("session-001", 1, 3, 3, confidence=0.9),
            AudioMatchSegment("session-002", 7, 4, 2, confidence=0.8),
        ),
    )
    report = MatchReport(
        sessions=(),
        matches=(match,),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    payload = report.to_dict()

    assert payload["summary"] == {
        "total": 1,
        "matched": 0,
        "partial": 1,
        "unmatched": 0,
        "ambiguous": 0,
        "error": 0,
    }
    assert payload["matches"][0]["coverage_ratio"] == 0.5
    assert payload["matches"][0]["recommended_mode"] == "fallback"
    assert payload["matches"][0]["recommended_options"] == {"min_partial_seconds": 2.5}
    assert payload["matches"][0]["segments"][1] == {
        "session_id": "session-002",
        "video_start_seconds": 7,
        "external_start_seconds": 4,
        "duration_seconds": 2,
        "tempo_ratio": 1.0,
        "correlation": 0.0,
        "peak_margin": 0.0,
        "confidence": 0.8,
    }
    assert report.to_text().splitlines() == [
        "분석 결과: 0/1개 전체 매칭, 1개 부분 매칭",
        (
            "- partial.mov | 매칭 여부: 부분 | 매칭률: 85.0% | 레코더 사용: 50.0% | "
            "구간: 2개 | 추천: fallback | 추천 사유: 충분히 길고 넓은 부분 매칭이 "
            "확인되었습니다."
        ),
    ]


def test_매칭_리포트는_영문_사유를_렌더링할_수_있다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(
            AudioMatch(
                Path("clip.mov"),
                8,
                MatchStatus.UNMATCHED,
                reason="Match confidence is below the configured threshold",
            ),
        ),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    payload = json.loads(report.to_json(language=ReportLanguage.EN))

    assert payload["language"] == "en"
    assert payload["matches"][0]["reason"] == "Match confidence is below the configured threshold"
    assert payload["matches"][0]["recommendation_reason"] == "No reliable matching segment is available."


def test_부분_매칭의_영문_목록은_한국어_단위를_포함하지_않는다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(
            AudioMatch(
                Path("partial.mov"),
                10,
                MatchStatus.PARTIAL,
                confidence=0.8,
                segments=(AudioMatchSegment("session-001", 2, 4, 5, confidence=0.8),),
            ),
        ),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    rendered = report.to_text(language=ReportLanguage.EN)

    assert "segments: 1" in rendered
    assert "recommendation: hold" in rendered
    assert "recommendation reason: The partial match is not sufficiently distinct" in rendered
    assert "개" not in rendered


def test_매칭_리포트는_알려진_접두사를_번역하고_알_수_없는_사유는_보존한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(
            AudioMatch(
                Path("existing.mov"),
                8,
                MatchStatus.ERROR,
                reason="Output already exists: result.mp4",
            ),
            AudioMatch(
                Path("unknown.mov"),
                8,
                MatchStatus.ERROR,
                reason="codec-specific diagnostic",
            ),
        ),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    payload = report.to_dict()

    assert payload["matches"][0]["reason"] == "출력 파일이 이미 존재합니다: result.mp4"
    assert payload["matches"][1]["reason"] == "codec-specific diagnostic"


def test_매칭_리포트는_렌더_계획_검증_사유를_번역한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(
            AudioMatch(
                Path("wrong-session.mov"),
                8,
                MatchStatus.ERROR,
                reason="Session mapping keys must match RecordingSession.id",
            ),
            AudioMatch(
                Path("wrong-video.mov"),
                8,
                MatchStatus.ERROR,
                reason="Match video path does not match supplied video",
            ),
        ),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    payload = report.to_dict()

    assert [match["reason"] for match in payload["matches"]] == [
        "세션 인덱스 키는 RecordingSession.id와 일치해야 합니다.",
        "매칭 영상 경로가 제공된 영상과 일치하지 않습니다.",
    ]


@pytest.mark.parametrize(
    ("reason", "translated"),
    [
        ("Output path is shared with another video in this batch", "같은 배치의 다른 영상과 출력 경로가 겹칩니다."),
        ("Output path is an existing directory", "출력 경로에 같은 이름의 폴더가 있습니다."),
        ("Output directory must be a folder", "출력 폴더 경로에 폴더가 아닌 파일이 있습니다."),
        (
            "Output path must not overwrite source recorder audio",
            "출력 경로는 원본 레코더 오디오를 덮어쓸 수 없습니다.",
        ),
        ("Failed to publish output: denied", "출력 파일을 공개하지 못했습니다: denied"),
    ],
)
def test_매칭_리포트는_출력_경로_거부_사유를_번역한다(reason: str, translated: str) -> None:
    report = MatchReport(
        sessions=(),
        matches=(AudioMatch(Path("clip.mov"), 8, MatchStatus.ERROR, reason=reason),),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    assert report.to_dict()["matches"][0]["reason"] == translated
    assert report.to_dict(language=ReportLanguage.EN)["matches"][0]["reason"] == reason


def test_매칭_리포트는_간결한_한국어_사람용_요약을_렌더링한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(
            AudioMatch(Path("matched.mov"), 8, MatchStatus.MATCHED, confidence=0.9),
            AudioMatch(
                Path("unmatched.mov"),
                8,
                MatchStatus.UNMATCHED,
                confidence=0.42,
                reason="Match confidence is below the configured threshold",
            ),
        ),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    rendered = report.to_text()

    assert rendered.splitlines() == [
        "분석 결과: 1/2개 매칭 (50.0%)",
        "- matched.mov | 매칭 여부: 성공 | 매칭률: 90.0% | 추천: replace",
        (
            "- unmatched.mov | 매칭 여부: 실패 | 매칭률: 42.0% | "
            "사유: 매칭 신뢰도가 설정된 기준보다 낮습니다. | 추천: 처리 보류"
        ),
    ]
    assert "session_id" not in rendered
    assert "correlation" not in rendered


def test_매칭_리포트는_나눗셈_오류_없이_빈_사람용_요약을_렌더링한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    assert report.to_text() == "분석 결과: 0/0개 매칭 (0.0%)"


def test_매칭_리포트는_실패한_사람용_매칭을_항상_설명한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(AudioMatch(Path("failed.mov"), 8, MatchStatus.ERROR),),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    assert "사유: 사유를 확인할 수 없습니다." in report.to_text()
    assert report.to_text().endswith("추천: 처리 보류")


def test_매칭_리포트는_영문_사람용_요약을_렌더링한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(
            AudioMatch(
                Path("clip.mov"),
                8,
                MatchStatus.UNMATCHED,
                confidence=0.3,
                reason="Match confidence is below the configured threshold",
            ),
        ),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
    )

    assert report.to_text(language=ReportLanguage.EN).splitlines() == [
        "Analysis result: 0/1 matched (0.0%)",
        (
            "- clip.mov | matched: no | match confidence: 30.0% | "
            "reason: Match confidence is below the configured threshold | recommendation: hold"
        ),
    ]


def test_매칭_리포트는_추천_명령을_JSON과_셸_형식으로_렌더링한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(AudioMatch(Path("clip.mov"), 8, MatchStatus.MATCHED),),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
        recommended_command=("recordersync", "process", "/video dir"),
        include_recommended_command=True,
    )

    assert report.to_dict()["recommended_command"] == [
        "recordersync",
        "process",
        "/video dir",
    ]
    assert report.to_text().endswith("추천 실행:\n  recordersync process '/video dir'")


def test_매칭_리포트는_추천할_명령이_없음을_표시한다() -> None:
    report = MatchReport(
        sessions=(),
        matches=(AudioMatch(Path("clip.mov"), 8, MatchStatus.UNMATCHED),),
        created_at=datetime(2026, 7, 17, tzinfo=UTC),
        include_recommended_command=True,
    )

    assert report.to_dict()["recommended_command"] is None
    assert report.to_text().endswith("추천 실행 명령 없음: 신뢰할 수 있는 매칭이 없습니다.")


def _video_processing_report() -> MatchReport:
    return MatchReport(
        sessions=(),
        matches=(
            AudioMatch(Path("copy.mov"), 8, MatchStatus.MATCHED, output_path=Path("replace/copy.mp4")),
            AudioMatch(Path("rotated.mov"), 8, MatchStatus.MATCHED, output_path=Path("replace/rotated.mp4")),
            AudioMatch(
                Path("hdr.mov"),
                8,
                MatchStatus.ERROR,
                reason=copy_unavailable_message(VideoDecisionReason.HDR_CONVERSION_REQUIRED),
            ),
            AudioMatch(Path("skipped.mov"), 8, MatchStatus.UNMATCHED),
        ),
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        video_processing=(
            VideoProcessingDecision(VideoMode.AUTO, VideoMethod.COPY, VideoDecisionReason.COMPATIBLE_STREAM),
            VideoProcessingDecision(VideoMode.AUTO, VideoMethod.ENCODE, VideoDecisionReason.ROTATION_REQUIRED),
            VideoProcessingDecision(VideoMode.COPY, None, VideoDecisionReason.HDR_CONVERSION_REQUIRED),
            None,
        ),
    )


def test_처리_리포트는_영상_처리_방식과_기계_판독용_사유를_직렬화한다() -> None:
    payload = _video_processing_report().to_dict()
    matches = cast(list[dict[str, object]], payload["matches"])

    assert matches[0]["video_processing"] == {
        "requested_mode": "auto",
        "method": "copy",
        "reason_code": "compatible_stream",
        "reason": "원본 영상 스트림을 재인코딩 없이 복사합니다.",
    }
    assert matches[1]["video_processing"] == {
        "requested_mode": "auto",
        "method": "encode",
        "reason_code": "rotation_required",
        "reason": "원본 영상에 화면 회전 또는 반전 적용이 필요합니다.",
    }
    assert matches[2]["video_processing"] == {
        "requested_mode": "copy",
        "method": None,
        "reason_code": "hdr_conversion_required",
        "reason": "원본 영상에 HDR에서 SDR로의 변환이 필요합니다.",
    }
    assert matches[2]["reason"] == (
        "원본 영상 스트림을 복사할 수 없습니다. 원본 영상에 HDR에서 SDR로의 변환이 필요합니다."
    )
    assert "video_processing" not in matches[3]


def test_처리_리포트는_영상_처리_사유를_영어로_직렬화한다() -> None:
    payload = _video_processing_report().to_dict(language=ReportLanguage.EN)
    matches = cast(list[dict[str, object]], payload["matches"])

    assert cast(dict[str, object], matches[0]["video_processing"])["reason"] == (
        "The source video stream is copied without re-encoding."
    )
    assert matches[2]["reason"] == copy_unavailable_message(VideoDecisionReason.HDR_CONVERSION_REQUIRED)


def test_모든_영상_처리_사유는_한국어와_영어_문장을_가진다() -> None:
    for reason in VideoDecisionReason:
        decision = VideoProcessingDecision(VideoMode.AUTO, VideoMethod.ENCODE, reason)
        report = MatchReport((), (AudioMatch(Path("a.mov"), 1, MatchStatus.MATCHED),), video_processing=(decision,))
        for language in ReportLanguage:
            matches = cast(list[dict[str, object]], report.to_dict(language=language)["matches"])
            text = cast(dict[str, str], matches[0]["video_processing"])["reason"]
            assert text and text != reason.value


@pytest.mark.parametrize(
    ("reason", "translated"),
    [
        ("FFmpeg video stream copy failed: bad", "원본 영상 스트림 복사에 실패했습니다: bad"),
        ("Recorder audio could not be read to the end: bad", "녹음을 끝까지 읽지 못했습니다: bad"),
        ("Source video could not be read to the end: bad", "원본 영상을 끝까지 읽지 못했습니다: bad"),
        (STALLED_REASON, "FFmpeg가 10분 동안 진행하지 않아 중단했습니다."),
        (f"{STALLED_REASON}: REC001.WAV", "FFmpeg가 10분 동안 진행하지 않아 중단했습니다: REC001.WAV"),
    ],
)
def test_렌더_실행_실패_사유는_한국어로_번역한다(reason: str, translated: str) -> None:
    report = MatchReport((), (AudioMatch(Path("a.mov"), 1, MatchStatus.ERROR, reason=reason),))

    matches = cast(list[dict[str, object]], report.to_dict()["matches"])

    assert matches[0]["reason"] == translated


def test_영상_처리_판정은_매칭_수와_맞아야_한다() -> None:
    with pytest.raises(ValueError, match="video_processing"):
        MatchReport((), (AudioMatch(Path("a.mov"), 1, MatchStatus.MATCHED),), video_processing=(None, None))


def test_사람용_영상_처리_요약은_방식과_사유를_표시한다() -> None:
    report = _video_processing_report()
    summaries = [
        format_video_processing_summary(match, decision)
        for match, decision in zip(report.matches, report.video_processing, strict=True)
        if decision is not None
    ]

    assert summaries == [
        "copy.mov | 방식: 원본 복사 | 사유: 원본 영상 스트림을 재인코딩 없이 복사합니다.",
        "rotated.mov | 방식: 재인코딩 | 사유: 원본 영상에 화면 회전 또는 반전 적용이 필요합니다.",
        "hdr.mov | 방식: 복사 불가 | 사유: 원본 영상에 HDR에서 SDR로의 변환이 필요합니다.",
    ]
