"""오디오 특징 생성과 FFT 매칭 정책."""

from __future__ import annotations

import tracemalloc
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

import recordersync.matching as matching_module
from recordersync.matching import (
    FeatureTimeline,
    MatchOptions,
    MultibandFeatureBuilder,
    SessionMatcher,
    build_multiband_features,
    match_video_features,
    refine_feature_alignment,
)
from recordersync.models import AudioMatch, AudioMatchSegment, MatchStatus


def _standardize(features: np.ndarray) -> np.ndarray:
    mean = features.mean(axis=1, keepdims=True)
    std = features.std(axis=1, keepdims=True)
    return (features - mean) / std


def test_다중_대역_특징_생성은_유한한_정규화_대역을_반환한다() -> None:
    sample_rate = 8_000
    seconds = 3
    time = np.arange(sample_rate * seconds) / sample_rate
    samples = (np.sin(2 * np.pi * 220 * time) + 0.5 * np.sin(2 * np.pi * 1_200 * time)).astype(np.float32)

    features = build_multiband_features(samples, sample_rate=sample_rate)

    assert features.shape[0] == 6
    assert features.shape[1] > 10
    assert np.isfinite(features).all()
    assert features.mean(axis=1) == pytest.approx(np.zeros(6), abs=1e-5)


def test_영상_특징_매칭은_삽입된_구간을_찾는다() -> None:
    rng = np.random.default_rng(7)
    video = _standardize(rng.normal(size=(6, 120)).astype(np.float32))
    session = rng.normal(scale=0.05, size=(6, 1_000)).astype(np.float32)
    session[:, 420:540] += video

    result = match_video_features(
        Path("clip.mov"),
        duration_seconds=6.0,
        video_features=video,
        sessions=[FeatureTimeline("session-001", _standardize(session), 0.05)],
        options=MatchOptions(min_confidence=0.7, min_peak_margin=0.05),
    )

    assert result.status is MatchStatus.MATCHED
    assert result.session_id == "session-001"
    assert result.external_start_seconds == pytest.approx(21.0, abs=0.05)
    assert result.peak_margin >= 0.05


def test_영상_특징_매칭은_반복_패턴을_모호함으로_표시한다() -> None:
    rng = np.random.default_rng(9)
    video = _standardize(rng.normal(size=(6, 100)).astype(np.float32))
    session = rng.normal(scale=0.02, size=(6, 700)).astype(np.float32)
    session[:, 100:200] += video
    session[:, 450:550] += video

    result = match_video_features(
        Path("clip.mov"),
        duration_seconds=5.0,
        video_features=video,
        sessions=[FeatureTimeline("session-001", _standardize(session), 0.05)],
        options=MatchOptions(min_confidence=0.7, min_peak_margin=0.05),
    )

    assert result.status is MatchStatus.AMBIGUOUS
    assert result.peak_margin < 0.05


def test_영상_특징_매칭은_겹치는_반복_패턴을_모호함으로_감지한다() -> None:
    rng = np.random.default_rng(10)
    repeating_unit = rng.normal(size=(6, 20)).astype(np.float32)
    video = _standardize(np.tile(repeating_unit, (1, 5)))
    session = rng.normal(scale=0.01, size=(6, 500)).astype(np.float32)
    session[:, 100:260] += np.tile(repeating_unit, (1, 8))

    result = match_video_features(
        Path("clip.mov"),
        duration_seconds=5.0,
        video_features=video,
        sessions=[FeatureTimeline("session-001", _standardize(session), 0.05)],
        options=MatchOptions(min_confidence=0.7, min_peak_margin=0.05),
    )

    assert result.status is MatchStatus.AMBIGUOUS


def test_영상_특징_매칭은_무관한_오디오를_불일치로_표시한다() -> None:
    rng = np.random.default_rng(11)
    video = _standardize(rng.normal(size=(6, 100)).astype(np.float32))
    session = _standardize(rng.normal(size=(6, 700)).astype(np.float32))

    result = match_video_features(
        Path("clip.mov"),
        duration_seconds=5.0,
        video_features=video,
        sessions=[FeatureTimeline("session-001", session, 0.05)],
        options=MatchOptions(min_confidence=0.75, min_peak_margin=0.05),
    )

    assert result.status is MatchStatus.UNMATCHED
    assert result.session_id is None


def test_영상_특징_매칭은_짧은_세션을_거부한다() -> None:
    features = np.ones((6, 100), dtype=np.float32)

    result = match_video_features(
        Path("clip.mov"),
        duration_seconds=5.0,
        video_features=features,
        sessions=[FeatureTimeline("session-001", features[:, :50], 0.05)],
    )

    assert result.status is MatchStatus.UNMATCHED
    assert "shorter" in (result.reason or "")


def test_영상_특징_매칭은_여러_영상에_같은_구간을_허용한다() -> None:
    rng = np.random.default_rng(13)
    video = _standardize(rng.normal(size=(6, 80)).astype(np.float32))
    session = rng.normal(scale=0.02, size=(6, 500)).astype(np.float32)
    session[:, 200:280] += video
    timeline = FeatureTimeline("session-001", _standardize(session), 0.05)
    options = MatchOptions(min_confidence=0.7, min_peak_margin=0.05)

    first = match_video_features(Path("cam-a.mov"), 4.0, video, [timeline], options)
    second = match_video_features(Path("cam-b.mov"), 4.0, video, [timeline], options)

    assert first.status is MatchStatus.MATCHED
    assert second.status is MatchStatus.MATCHED
    assert first.external_start_seconds == second.external_start_seconds


def test_특징_정렬_보정은_클럭_드리프트를_추정한다() -> None:
    rng = np.random.default_rng(17)
    video = _standardize(rng.normal(size=(6, 2_000)).astype(np.float32))
    session = rng.normal(scale=0.01, size=(6, 3_000)).astype(np.float32)
    head_frames = 400
    session[:, 200 : 200 + head_frames] += video[:, :head_frames]
    tail_reference_start = video.shape[1] - head_frames
    tail_session_start = 200 + tail_reference_start + 4
    session[:, tail_session_start : tail_session_start + head_frames] += video[:, -head_frames:]
    midpoint_reference_start = tail_reference_start // 2
    midpoint_session_start = 200 + midpoint_reference_start + 2
    session[:, midpoint_session_start : midpoint_session_start + head_frames] += video[
        :, midpoint_reference_start : midpoint_reference_start + head_frames
    ]

    start_frame, tempo_ratio = refine_feature_alignment(
        _standardize(session),
        video,
        coarse_start_frame=200,
        hop_seconds=0.05,
        window_seconds=20.0,
        search_seconds=1.0,
    )

    assert start_frame == 200
    assert tempo_ratio == pytest.approx((1_600 + 4) / 1_600, rel=1e-4)


@pytest.mark.parametrize(
    ("tail_offset_frames", "expected_ratio"),
    [
        pytest.param(16, 1.01, id="상한"),
        pytest.param(17, 1.0, id="상한_초과"),
        pytest.param(-16, 0.99, id="하한"),
        pytest.param(-17, 1.0, id="하한_미만"),
    ],
)
def test_특징_정렬_보정은_안전한_클럭_드리프트만_적용한다(
    tail_offset_frames: int,
    expected_ratio: float,
) -> None:
    rng = np.random.default_rng(20260726)
    video = _standardize(rng.normal(size=(6, 2_000)).astype(np.float32))
    session = rng.normal(scale=0.01, size=(6, 3_000)).astype(np.float32)
    head_frames = 400
    session[:, 200 : 200 + head_frames] += video[:, :head_frames]
    tail_reference_start = video.shape[1] - head_frames
    tail_session_start = 200 + tail_reference_start + tail_offset_frames
    session[:, tail_session_start : tail_session_start + head_frames] += video[:, -head_frames:]
    midpoint_reference_start = tail_reference_start // 2
    midpoint_session_start = 200 + midpoint_reference_start + round(tail_offset_frames / 2)
    session[:, midpoint_session_start : midpoint_session_start + head_frames] += video[
        :, midpoint_reference_start : midpoint_reference_start + head_frames
    ]

    start_frame, tempo_ratio = refine_feature_alignment(
        _standardize(session),
        video,
        coarse_start_frame=200,
        hop_seconds=0.05,
        window_seconds=20.0,
        search_seconds=1.0,
    )

    assert start_frame == 200
    assert tempo_ratio == pytest.approx(expected_ratio, abs=1e-6)


def test_특징_정렬_보정은_중간_지점을_신뢰할_수_없으면_적용하지_않는다() -> None:
    rng = np.random.default_rng(20260726)
    video = _standardize(rng.normal(size=(6, 2_000)).astype(np.float32))
    session = rng.normal(scale=0.01, size=(6, 3_000)).astype(np.float32)
    window_frames = 400
    coarse_start = 200
    session[:, coarse_start : coarse_start + window_frames] += video[:, :window_frames]
    reference_span = video.shape[1] - window_frames
    tail_session_start = coarse_start + reference_span + 4
    session[:, tail_session_start : tail_session_start + window_frames] += video[:, -window_frames:]

    start_frame, tempo_ratio = refine_feature_alignment(
        _standardize(session),
        video,
        coarse_start_frame=coarse_start,
        hop_seconds=0.05,
        window_seconds=20.0,
        search_seconds=1.0,
    )

    assert start_frame == coarse_start
    assert tempo_ratio == 1.0


@pytest.mark.parametrize(
    "wrong_tail_shift",
    [
        pytest.param(8, id="안전범위_내_불일치"),
        pytest.param(81, id="실사례형_과도한_감속"),
    ],
)
def test_특징_정렬_보정은_반복_끝_구간의_잘못된_감속을_적용하지_않는다(
    wrong_tail_shift: int,
) -> None:
    rng = np.random.default_rng(20260726)
    duration_seconds = 58.645
    video_frames = round(duration_seconds / 0.05)
    window_frames = video_frames // 4
    coarse_start = 200
    video = rng.normal(size=(6, video_frames)).astype(np.float32)
    session = rng.normal(scale=0.02, size=(6, 2_000)).astype(np.float32)
    session[:, coarse_start : coarse_start + video_frames] = video
    reference_span = video_frames - window_frames
    wrong_tail_start = coarse_start + reference_span - wrong_tail_shift
    session[:, wrong_tail_start : wrong_tail_start + window_frames] = video[:, -window_frames:]

    result = match_video_features(
        Path("iphone.mov"),
        duration_seconds=duration_seconds,
        video_features=_standardize(video),
        sessions=[FeatureTimeline("session-001", _standardize(session), 0.05)],
        options=MatchOptions(min_confidence=0.75, min_peak_margin=0.05),
    )

    assert result.status is MatchStatus.MATCHED
    assert result.confidence > 0.9
    assert result.tempo_ratio == 1.0


def test_부분_매칭은_짧은_녹음과_일치하는_연속_영상_구간을_찾는다() -> None:
    rng = np.random.default_rng(29)
    video = _standardize(rng.normal(size=(6, 120)).astype(np.float32))
    session = _standardize(video[:, 20:100] + rng.normal(scale=0.01, size=(6, 80)))

    result = match_video_features(
        Path("clip.mov"),
        duration_seconds=6.0,
        video_features=video,
        sessions=[FeatureTimeline("session-001", session, 0.05)],
        options=MatchOptions(
            min_confidence=0.7,
            min_peak_margin=0.03,
            enable_partial=True,
            partial_window_seconds=1.0,
            min_partial_duration_seconds=1.0,
        ),
    )

    assert result.status is MatchStatus.PARTIAL
    assert len(result.segments) == 1
    assert result.segments[0].session_id == "session-001"
    assert result.segments[0].video_start_seconds == pytest.approx(1.0)
    assert result.segments[0].external_start_seconds == pytest.approx(0.0, abs=0.05)
    assert result.segments[0].duration_seconds == pytest.approx(4.0)
    assert result.coverage_ratio == pytest.approx(4 / 6)


def test_부분_매칭_옵션은_유한하지_않은_시간값을_거부한다() -> None:
    for field in (
        "partial_window_seconds",
        "min_partial_duration_seconds",
        "partial_alignment_tolerance_seconds",
    ):
        for value in (float("inf"), float("nan")):
            with pytest.raises(ValueError, match="finite"):
                MatchOptions(**{field: value})


def test_부분_매칭은_중간_불일치_양쪽을_서로_다른_세션으로_찾는다() -> None:
    rng = np.random.default_rng(31)
    video = _standardize(rng.normal(size=(6, 160)).astype(np.float32))
    first_session = rng.normal(scale=0.02, size=(6, 100)).astype(np.float32)
    second_session = rng.normal(scale=0.02, size=(6, 100)).astype(np.float32)
    first_session[:, 20:80] += video[:, :60]
    second_session[:, 20:80] += video[:, 100:160]

    with patch.object(
        matching_module,
        "_global_window_match",
        wraps=matching_module._global_window_match,
    ) as global_match:
        result = match_video_features(
            Path("clip.mov"),
            duration_seconds=8.0,
            video_features=video,
            sessions=[
                FeatureTimeline("session-001", _standardize(first_session), 0.05),
                FeatureTimeline("session-002", _standardize(second_session), 0.05),
            ],
            options=MatchOptions(
                min_confidence=0.7,
                min_peak_margin=0.03,
                enable_partial=True,
                partial_window_seconds=1.0,
                min_partial_duration_seconds=1.0,
            ),
        )

    assert result.status is MatchStatus.PARTIAL
    assert [
        (segment.session_id, segment.video_start_seconds, segment.duration_seconds) for segment in result.segments
    ] == [
        ("session-001", pytest.approx(0.0), pytest.approx(3.0)),
        ("session-002", pytest.approx(5.0), pytest.approx(3.0)),
    ]
    assert result.coverage_ratio == pytest.approx(0.75)
    assert global_match.call_count <= 4


def test_부분_구간이_전체를_덮어_전체_매칭으로_승격되면_부분_사유를_제거한다() -> None:
    rng = np.random.default_rng(37)
    video = _standardize(rng.normal(size=(6, 100)).astype(np.float32))
    segment = AudioMatchSegment("session-001", 0, 2, 5, confidence=0.9)

    with patch.object(matching_module, "_find_partial_segments", return_value=(segment,)):
        result = match_video_features(
            Path("clip.mov"),
            duration_seconds=5.0,
            video_features=video,
            sessions=[],
            options=MatchOptions(enable_partial=True),
        )

    assert result.status is MatchStatus.MATCHED
    assert result.reason is None


def test_전체_매칭이_성공하면_부분_구간을_추가로_탐색하지_않는다() -> None:
    rng = np.random.default_rng(41)
    video = _standardize(rng.normal(size=(6, 100)).astype(np.float32))
    session = rng.normal(scale=0.01, size=(6, 300)).astype(np.float32)
    session[:, 100:200] += video
    timeline = FeatureTimeline("session-001", _standardize(session), 0.05)

    with patch.object(matching_module, "_find_partial_segments") as find_partial:
        result = match_video_features(
            Path("clip.mov"),
            duration_seconds=5.0,
            video_features=video,
            sessions=[timeline],
            options=MatchOptions(
                min_confidence=0.7,
                min_peak_margin=0.03,
                enable_partial=True,
            ),
        )

    assert result.status is MatchStatus.MATCHED
    find_partial.assert_not_called()


def _match_with_full_fft(video: np.ndarray, sessions: list[FeatureTimeline], options: MatchOptions) -> AudioMatch:
    """검색할 때마다 세션 전체를 FFT한 결과. 저장한 값을 다시 쓰는 매칭의 기준이다."""

    def top_peaks(
        index: matching_module._SessionIndex, reference: np.ndarray, exclusion_frames: int
    ) -> list[tuple[int, float]]:
        curve = matching_module._correlation_curve(index.timeline.features, reference)
        return matching_module._top_peaks(curve, exclusion_frames)

    with patch.object(matching_module._SessionIndex, "top_peaks", top_peaks):
        return match_video_features(Path("clip.mov"), video.shape[1] * 0.05, video, sessions, options)


def _reuse_case(name: str) -> tuple[np.ndarray, list[np.ndarray]]:
    rng = np.random.default_rng(20261226)
    session = rng.normal(size=(6, 6_000))
    other = rng.normal(size=(6, 900))
    noise = rng.normal(size=(6, 300))
    match name:
        case "전체_일치":
            video = session[:, 1_000:1_600] + rng.normal(scale=0.3, size=(6, 600))
        case "두_세션에_걸친_부분_일치":
            video = np.concatenate((session[:, 1_000:1_300], noise, other[:, 200:500]), axis=1)
        case "무관한_영상":
            video = rng.normal(size=(6, 600))
        case "녹음의_긴_무음":
            session[:, 2_000:5_000] = -1.7
            video = session[:, 1_800:2_400] + rng.normal(scale=0.3, size=(6, 600))
        case "거의_무음인_녹음":
            video = session[:, 1_000:1_600] + rng.normal(scale=0.3, size=(6, 600))
            session = -1.7 + session * 1e-6
        case "값이_일정한_대역":
            session[2] = 0
            video = session[:, 1_000:1_600].copy()
            video[4] = 0.3 + rng.normal(scale=1e-7, size=600)
        case "무음_영상":
            video = np.full((6, 600), 0.3)
        case "완전히_같은_반복":
            session[:, 3_000:3_600] = session[:, 1_000:1_600]
            video = session[:, 1_000:1_600] + rng.normal(scale=0.3, size=(6, 600))
        case "끝자리만_다른_반복":
            session[:, 3_000:3_600] = session[:, 1_000:1_600]
            session[:, 3_300] *= 1 + 1e-6
            video = session[:, 1_000:1_600] + rng.normal(scale=0.3, size=(6, 600))
        case "저장한_블록의_4분의_1보다_긴_영상":
            video = session[:, 2_900:4_400] + rng.normal(scale=0.3, size=(6, 1_500))
        case "녹음과_거의_같은_길이":
            video = session[:, 1:-1] + rng.normal(scale=0.3, size=(6, 5_998))
        case "녹음보다_긴_영상":
            session = session[:, :900]
            video = np.concatenate((noise, session, noise), axis=1)
        case _:
            raise AssertionError(name)
    return video.astype(np.float32), [session.astype(np.float32), other.astype(np.float32)]


@pytest.mark.parametrize("enable_partial", [False, True], ids=["전체만", "부분_포함"])
@pytest.mark.parametrize(
    "case",
    [
        "전체_일치",
        "두_세션에_걸친_부분_일치",
        "무관한_영상",
        "녹음의_긴_무음",
        "거의_무음인_녹음",
        "값이_일정한_대역",
        "무음_영상",
        "완전히_같은_반복",
        "끝자리만_다른_반복",
        "저장한_블록의_4분의_1보다_긴_영상",
        "녹음과_거의_같은_길이",
        "녹음보다_긴_영상",
    ],
)
def test_세션_계산을_다시_써도_매칭_결과가_완전히_같다(case: str, enable_partial: bool) -> None:
    video, session_features = _reuse_case(case)
    sessions = [
        FeatureTimeline(f"session-{index:03d}", features, 0.05) for index, features in enumerate(session_features, 1)
    ]
    options = MatchOptions(enable_partial=enable_partial)
    matcher = SessionMatcher(sessions, options)
    matcher.match(Path("previous.mov"), 5.0, session_features[1][:, 300:400])

    result = matcher.match(Path("clip.mov"), video.shape[1] * 0.05, video)

    assert result == _match_with_full_fft(video, sessions, options)


def test_결과값과_같거나_바로_옆인_임계값에서도_판정이_같다() -> None:
    video, session_features = _reuse_case("전체_일치")
    sessions = [FeatureTimeline("session-001", session_features[0], 0.05)]
    exact = _match_with_full_fft(video, sessions, MatchOptions())
    thresholds = (np.nextafter(exact.peak_margin, 0), exact.peak_margin, np.nextafter(exact.peak_margin, 1))

    statuses = [
        match_video_features(
            Path("clip.mov"), 30.0, video, sessions, MatchOptions(min_peak_margin=float(threshold))
        ).status
        for threshold in thresholds
    ]

    assert statuses == [MatchStatus.MATCHED, MatchStatus.MATCHED, MatchStatus.AMBIGUOUS]


def test_반올림_오차로_peak가_달라질_수_있으면_세션_전체를_다시_FFT한다() -> None:
    video, session_features = _reuse_case("전체_일치")
    sessions = [FeatureTimeline("session-001", session_features[0], 0.05)]
    expected = _match_with_full_fft(video, sessions, MatchOptions())

    with (
        patch.object(matching_module, "_FFT_ERROR_FACTOR", 1e12),
        patch.object(matching_module, "_correlation_curve", wraps=matching_module._correlation_curve) as full_fft,
    ):
        result = match_video_features(Path("clip.mov"), 30.0, video, sessions, MatchOptions())

    assert result == expected
    assert full_fft.call_args_list[0].args[0].shape == session_features[0].shape


@pytest.mark.parametrize("case", ["전체_일치", "녹음의_긴_무음", "거의_무음인_녹음", "값이_일정한_대역"])
def test_저장한_값으로_구한_상관_범위는_세션_전체_FFT의_값을_포함한다(case: str) -> None:
    video, session_features = _reuse_case(case)
    index = matching_module._SessionIndex(FeatureTimeline("session-001", session_features[0], 0.05))

    lowest, highest = index._correlation_bounds(video)

    curve = matching_module._correlation_curve(session_features[0], video)
    assert np.all((lowest <= curve) & (curve <= highest))
    assert np.count_nonzero(curve) > 0


@pytest.mark.parametrize("frame_count", [1, 2, 4_096, 4_097, 8_193])
@pytest.mark.parametrize("piece_size", [40_000, 4_096 * 400, 4_096 * 400 + 400])
def test_PCM을_나눠_넣어도_특징이_끝자리까지_같다(frame_count: int, piece_size: int) -> None:
    # 특징은 4,096프레임 블록으로 계산한다. 블록이 딱 맞거나 마지막 블록이 한 프레임인 길이를 포함한다.
    sample_count = 400 * frame_count + 400
    samples = np.random.default_rng(37).normal(size=sample_count).astype(np.float32)
    builder = MultibandFeatureBuilder()

    for start in range(0, sample_count, piece_size):
        builder.add(samples[start : start + piece_size])

    assert builder.build().tobytes() == build_multiband_features(samples).tobytes()


@pytest.mark.parametrize("frame_count", [512, 513, 4_096 + 513])
def test_블록을_나눠_FFT해도_특징이_끝자리까지_같다(frame_count: int) -> None:
    samples = np.random.default_rng(43).normal(size=400 * frame_count + 400).astype(np.float32)

    with patch.object(matching_module, "_FFT_BATCH_FRAMES", 4_096):
        whole_block = build_multiband_features(samples)

    assert build_multiband_features(samples).tobytes() == whole_block.tobytes()


def test_PCM을_나눠_넣으면_녹음_길이와_관계없이_작업_메모리가_작다() -> None:
    # 여러 파일을 동시에 디코딩하므로 특징 계산 하나가 쓰는 메모리가 그 수만큼 늘어난다.
    builder = MultibandFeatureBuilder()
    piece = np.random.default_rng(41).normal(size=builder.block_samples).astype(np.float32)

    tracemalloc.start()
    try:
        for _ in range(20):
            builder.add(piece)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak_bytes < 40 * 2**20
