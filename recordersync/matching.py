"""다중 대역 특징 생성과 FFT 기반 오디오 구간 매칭."""

from __future__ import annotations

import math
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cached_property
from itertools import pairwise
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from scipy import fft
from scipy.signal import correlate

from recordersync.models import AudioMatch, AudioMatchSegment, MatchStatus

FloatArray = NDArray[np.float32]

_BAND_EDGES_HZ = (80.0, 200.0, 400.0, 800.0, 1_600.0, 3_200.0, 4_000.0)
_MAX_CLOCK_DRIFT_RATIO_DELTA = 0.01
_MIN_REFINEMENT_CORRELATION = 0.5
_MIN_REFINEMENT_PEAK_MARGIN = 0.02
_MIDPOINT_ALIGNMENT_TOLERANCE_SECONDS = 0.15
_MIN_REFERENCE_ENERGY = 1e-8
# 특징 블록 안에서 한 번에 FFT하는 프레임 수. 결과는 그대로이고 디코딩 하나가 쓰는 메모리만 줄인다.
_FFT_BATCH_FRAMES = 512
_MIN_CORRELATION_DENOMINATOR = 1e-8
# 저장해 둔 spectrum의 블록 길이 상한. 블록의 1/4(50ms 간격에서 약 6분 50초)보다 긴 영상은 저장한 값을 쓰지 않는다.
_MAX_BLOCK_FRAMES = 32_768
# FFT 길이가 다른 두 상관의 반올림 차이는 이 계수 * eps * 두 신호의 L2 norm보다 작다. 실측 최댓값은 4 미만이다.
_FFT_ERROR_FACTOR = 16
# 블록 검색의 스레드 수. 더 늘리면 시간은 조금만 줄고 CPU 시간이 늘어난다.
_SEARCH_WORKERS = 4


@dataclass(frozen=True, slots=True)
class FeatureTimeline:
    """한 녹음 세션의 시간축 오디오 특징."""

    session_id: str
    features: FloatArray
    hop_seconds: float

    def __post_init__(self) -> None:
        if self.features.ndim != 2:
            raise ValueError("features must be a 2-D band x frame array")
        if self.hop_seconds <= 0:
            raise ValueError("hop_seconds must be > 0")


@dataclass(frozen=True, slots=True)
class MatchOptions:
    """자동 매칭의 보수적 승인 기준."""

    min_confidence: float = 0.75
    min_peak_margin: float = 0.05
    peak_margin_full_scale: float = 0.15
    exclusion_seconds: float = 1.0
    enable_partial: bool = False
    partial_window_seconds: float = 5.0
    min_partial_duration_seconds: float = 5.0
    partial_alignment_tolerance_seconds: float = 1.0

    def __post_init__(self) -> None:
        if not 0 < self.min_confidence <= 1:
            raise ValueError("min_confidence must be in (0, 1]")
        if not 0 <= self.min_peak_margin <= 2:
            raise ValueError("min_peak_margin must be in [0, 2]")
        if self.peak_margin_full_scale <= 0:
            raise ValueError("peak_margin_full_scale must be > 0")
        if self.exclusion_seconds < 0:
            raise ValueError("exclusion_seconds must be >= 0")
        if not math.isfinite(self.partial_window_seconds):
            raise ValueError("partial_window_seconds must be finite")
        if self.partial_window_seconds <= 0:
            raise ValueError("partial_window_seconds must be > 0")
        if not math.isfinite(self.min_partial_duration_seconds):
            raise ValueError("min_partial_duration_seconds must be finite")
        if self.min_partial_duration_seconds <= 0:
            raise ValueError("min_partial_duration_seconds must be > 0")
        if not math.isfinite(self.partial_alignment_tolerance_seconds):
            raise ValueError("partial_alignment_tolerance_seconds must be finite")
        if self.partial_alignment_tolerance_seconds < 0:
            raise ValueError("partial_alignment_tolerance_seconds must be >= 0")


@dataclass(frozen=True, slots=True)
class _Candidate:
    session_id: str
    frame_index: int
    correlation: float
    hop_seconds: float


@dataclass(frozen=True, slots=True)
class _ReferenceScore:
    status: MatchStatus
    best: _Candidate | None
    correlation: float
    peak_margin: float
    confidence: float
    reason: str | None


@dataclass(frozen=True, slots=True)
class _WindowMatch:
    video_start_frame: int
    video_end_frame: int
    candidate: _Candidate
    correlation: float
    peak_margin: float
    confidence: float


@dataclass(frozen=True, slots=True)
class _LocalAlignment:
    frame_index: int
    correlation: float
    peak_margin: float


def _normalize_bands(features: NDArray[np.floating]) -> FloatArray:
    stable_features = features.astype(np.float64)
    means = stable_features.mean(axis=1, keepdims=True)
    stddevs = stable_features.std(axis=1, keepdims=True)
    normalized = np.zeros_like(stable_features)
    np.divide(stable_features - means, stddevs, out=normalized, where=stddevs > 1e-5)
    return normalized.astype(np.float32)


class MultibandFeatureBuilder:
    """PCM을 나눠 받아 서로 다른 마이크에도 비교 가능한 6대역 log-energy 특징을 만든다.

    특징으로 바꾼 PCM은 버리므로 긴 녹음도 한 블록만큼의 메모리로 처리한다. PCM을 어떻게 나눠 넣어도 FFT에 넣는
    블록이 같아 결과가 끝자리까지 같다.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 8_000,
        frame_seconds: float = 0.1,
        hop_seconds: float = 0.05,
        block_frames: int = 4_096,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be > 0")
        if frame_seconds <= 0 or hop_seconds <= 0:
            raise ValueError("frame_seconds and hop_seconds must be > 0")
        self._frame_size = max(2, round(sample_rate * frame_seconds))
        self._hop_size = max(1, round(sample_rate * hop_seconds))
        self._block_frames = block_frames
        self.block_samples = block_frames * self._hop_size + max(0, self._frame_size - self._hop_size)
        frequencies = np.fft.rfftfreq(self._frame_size, d=1.0 / sample_rate)
        self._band_masks = [(frequencies >= low) & (frequencies < high) for low, high in pairwise(_BAND_EDGES_HZ)]
        if any(not mask.any() for mask in self._band_masks):
            raise ValueError("sample_rate is too low for configured frequency bands")
        self._window = np.hanning(self._frame_size).astype(np.float32)
        self.sample_count = 0
        self._pending: FloatArray = np.empty(0, dtype=np.float32)
        self._energies: list[FloatArray] = []

    def add(self, samples: FloatArray) -> None:
        """이어지는 PCM을 넣는다. 한 번에 `block_samples`씩 넣으면 복사가 가장 적다."""

        if samples.ndim != 1:
            raise ValueError("samples must be mono")
        self.sample_count += samples.size
        self._pending = np.concatenate((self._pending, samples)) if self._pending.size else samples
        while self._pending.size >= self.block_samples:
            self._append_energies(self._block_frames)

    def build(self) -> FloatArray:
        """남은 PCM까지 특징으로 바꾸고 대역마다 평균 0, 표준편차 1로 정규화한다."""

        if self._pending.size >= self._frame_size:
            self._append_energies(1 + (self._pending.size - self._frame_size) // self._hop_size)
        if not self._energies:
            raise ValueError("audio is too short to extract features")
        return _normalize_bands(np.concatenate(self._energies, axis=1))

    def _append_energies(self, frame_count: int) -> None:
        windows = np.lib.stride_tricks.sliding_window_view(self._pending, self._frame_size)
        starts = np.arange(frame_count) * self._hop_size
        powers = []
        for first in range(0, frame_count, _FFT_BATCH_FRAMES):
            frames = windows[starts[first : first + _FFT_BATCH_FRAMES]] * self._window
            powers.append(np.square(np.abs(np.fft.rfft(frames, axis=1))))
        power = np.concatenate(powers)
        energies = np.empty((len(self._band_masks), frame_count), dtype=np.float32)
        for band_index, mask in enumerate(self._band_masks):
            energies[band_index] = np.log1p(power[:, mask].mean(axis=1))
        self._energies.append(energies)
        self._pending = self._pending[frame_count * self._hop_size :]


def build_multiband_features(
    samples: FloatArray,
    *,
    sample_rate: int = 8_000,
    frame_seconds: float = 0.1,
    hop_seconds: float = 0.05,
    block_frames: int = 4_096,
) -> FloatArray:
    """PCM 전체를 한 번에 특징으로 바꾼다. 나눠 읽을 때는 `MultibandFeatureBuilder`를 쓴다."""

    builder = MultibandFeatureBuilder(
        sample_rate=sample_rate,
        frame_seconds=frame_seconds,
        hop_seconds=hop_seconds,
        block_frames=block_frames,
    )
    builder.add(samples)
    return builder.build()


def _centered_reference(reference: FloatArray) -> tuple[NDArray[np.float64], float]:
    centered = reference.astype(np.float64)
    centered -= centered.mean()
    return centered, float(np.dot(centered, centered))


def _local_energy(
    prefix_sum: NDArray[np.float64],
    prefix_square: NDArray[np.float64],
    window_frames: int,
) -> NDArray[np.float64]:
    """누적합의 마지막 축에서 모든 창의 분산 합을 구한다."""

    local_sum = prefix_sum[..., window_frames:] - prefix_sum[..., :-window_frames]
    local_square = prefix_square[..., window_frames:] - prefix_square[..., :-window_frames]
    return np.maximum(0.0, local_square - np.square(local_sum) / window_frames)


def _correlation_curve(session: FloatArray, video: FloatArray) -> FloatArray:
    _, video_frames = video.shape
    combined = np.zeros(session.shape[1] - video_frames + 1, dtype=np.float64)
    active_bands = 0
    for band_index in range(video.shape[0]):
        reference, reference_energy = _centered_reference(video[band_index])
        if reference_energy <= _MIN_REFERENCE_ENERGY:
            continue

        signal = session[band_index].astype(np.float64)
        numerator = correlate(
            signal,
            reference,
            mode="valid",
            method="fft",
        )
        prefix_sum = np.concatenate(([0.0], np.cumsum(signal)))
        prefix_square = np.concatenate(([0.0], np.cumsum(np.square(signal))))
        denominator = np.sqrt(reference_energy * _local_energy(prefix_sum, prefix_square, video_frames))
        band_curve = np.zeros_like(numerator)
        np.divide(numerator, denominator, out=band_curve, where=denominator > _MIN_CORRELATION_DENOMINATOR)
        combined += np.clip(band_curve, -1.0, 1.0)
        active_bands += 1
    if active_bands == 0:
        return np.zeros_like(combined, dtype=np.float32)
    combined /= active_bands
    return combined.astype(np.float32)


def _top_peaks(curve: FloatArray, exclusion_frames: int) -> list[tuple[int, float]]:
    """최고 peak와, 그 주변을 제외한 차순위 peak의 위치와 값."""

    best_index = int(np.argmax(curve))
    peaks = [(best_index, float(curve[best_index]))]

    masked = curve.copy()
    left = max(0, best_index - exclusion_frames)
    right = min(masked.size, best_index + exclusion_frames + 1)
    masked[left:right] = -np.inf
    if np.isfinite(masked).any():
        second_index = int(np.argmax(masked))
        peaks.append((second_index, float(masked[second_index])))
    return peaks


class _SessionIndex:
    """한 세션을 여러 기준 특징으로 검색한다. 세션의 블록 spectrum과 누적합은 처음 한 번만 계산해 다시 쓴다.

    저장하는 값은 6대역에서 세션 프레임마다 약 160바이트다(24시간에 약 276MB).
    """

    def __init__(self, timeline: FeatureTimeline) -> None:
        self.timeline = timeline
        # 세션보다 긴 블록은 검색이 한 번뿐일 때 세션 전체를 FFT하는 것보다 느리다.
        frames = max(1, timeline.features.shape[1])
        self._block_frames = min(_MAX_BLOCK_FRAMES, 1 << (frames.bit_length() - 1))
        self._step_frames = self._block_frames - self._block_frames // 4

    @cached_property
    def _prefix_sums(self) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
        bands, frames = self.timeline.features.shape
        prefix_sum = np.zeros((bands, frames + 1))
        prefix_square = np.zeros((bands, frames + 1))
        for band_index in range(bands):
            signal = self.timeline.features[band_index].astype(np.float64)
            np.cumsum(signal, out=prefix_sum[band_index, 1:])
            np.cumsum(np.square(signal), out=prefix_square[band_index, 1:])
        return prefix_sum, prefix_square

    @cached_property
    def _block_spectra(self) -> NDArray[np.complex128]:
        bands, frames = self.timeline.features.shape
        block_starts = range(0, frames, self._step_frames)
        spectra = np.empty((len(block_starts), bands, self._block_frames // 2 + 1), dtype=np.complex128)
        for block_index, start in enumerate(block_starts):
            block = self.timeline.features[:, start : start + self._block_frames].astype(np.float64)
            spectra[block_index] = fft.rfft(block, self._block_frames, axis=1)
        return spectra

    def top_peaks(self, reference: FloatArray, exclusion_frames: int) -> list[tuple[int, float]]:
        """`_correlation_curve()`로 세션 전체를 검색했을 때와 같은 peak를 반환한다."""

        if reference.shape[1] <= self._block_frames // 4:
            lowest, highest = self._correlation_bounds(reference)
            peaks = _top_peaks(lowest, exclusion_frames)
            # 하한과 상한의 peak가 같으면 그 사이에 있는 `_correlation_curve()`의 peak도 같다.
            if peaks == _top_peaks(highest, exclusion_frames):
                return peaks
        return _top_peaks(_correlation_curve(self.timeline.features, reference), exclusion_frames)

    def _correlation_bounds(self, reference: FloatArray) -> tuple[FloatArray, FloatArray]:
        """저장한 spectrum으로 NCC를 구해, `_correlation_curve()`의 값이 들어가는 하한과 상한을 반환한다.

        FFT 길이가 달라 분자의 끝자리 반올림이 다르고, 거의 무음인 구간에서는 작은 분모가 그 차이를 키운다.
        """

        reference_frames = reference.shape[1]
        curve_frames = self.timeline.features.shape[1] - reference_frames + 1
        bands = [_centered_reference(band) for band in reference]
        reference_energy = np.array([[0.0 if energy <= _MIN_REFERENCE_ENERGY else energy] for _, energy in bands])
        active_bands = max(1, np.count_nonzero(reference_energy))
        reference_spectra = np.conj(fft.rfft([centered for centered, _ in bands], self._block_frames, axis=1))
        block_spectra = self._block_spectra
        prefix_sum, prefix_square = self._prefix_sums
        numerator_error = (
            _FFT_ERROR_FACTOR * np.finfo(np.float64).eps * np.sqrt(reference_energy * prefix_square[:, -1:])
        )
        lowest = np.empty(curve_frames, dtype=np.float32)
        highest = np.empty(curve_frames, dtype=np.float32)

        def search_block(start: int) -> None:
            stop = min(curve_frames, start + self._step_frames)
            product = block_spectra[start // self._step_frames] * reference_spectra
            numerator = fft.irfft(product, self._block_frames, axis=1)[:, : stop - start]
            covered = slice(start, stop + reference_frames)
            local_energy = _local_energy(prefix_sum[:, covered], prefix_square[:, covered], reference_frames)
            denominator = np.sqrt(reference_energy * local_energy)
            is_valid = denominator > _MIN_CORRELATION_DENOMINATOR
            curve = np.divide(numerator, denominator, out=np.zeros_like(denominator), where=is_valid)
            error = np.divide(numerator_error, denominator, out=np.zeros_like(denominator), where=is_valid)
            combined = np.clip(curve, -1.0, 1.0).sum(axis=0) / active_bands
            combined_error = error.sum(axis=0) / active_bands
            lowest[start:stop] = combined - combined_error
            highest[start:stop] = combined + combined_error

        with ThreadPoolExecutor(_SEARCH_WORKERS) as executor:
            list(executor.map(search_block, range(0, curve_frames, self._step_frames)))
        return lowest, highest


def _top_candidates(
    session: _SessionIndex,
    video_features: FloatArray,
    exclusion_seconds: float,
) -> list[_Candidate]:
    timeline = session.timeline
    if timeline.features.shape[0] != video_features.shape[0]:
        raise ValueError("session and video feature band counts differ")
    if timeline.features.shape[1] < video_features.shape[1]:
        return []

    exclusion_frames = max(1, round(exclusion_seconds / timeline.hop_seconds))
    return [
        _Candidate(timeline.session_id, frame_index, correlation, timeline.hop_seconds)
        for frame_index, correlation in session.top_peaks(video_features, exclusion_frames)
    ]


def _find_local_alignment(
    session_features: FloatArray,
    reference_features: FloatArray,
    *,
    expected_start: int,
    search_frames: int,
    exclusion_frames: int,
) -> _LocalAlignment:
    region_start = max(0, expected_start - search_frames)
    region_end = min(
        session_features.shape[1],
        expected_start + search_frames + reference_features.shape[1],
    )
    region = session_features[:, region_start:region_end]
    if region.shape[1] < reference_features.shape[1]:
        return _LocalAlignment(expected_start, -1.0, 0.0)
    curve = _correlation_curve(region, reference_features)
    best_index = int(np.argmax(curve))
    best_correlation = float(curve[best_index])
    masked = curve.copy()
    left = max(0, best_index - exclusion_frames)
    right = min(masked.size, best_index + exclusion_frames + 1)
    masked[left:right] = -np.inf
    second_correlation = float(np.max(masked)) if np.isfinite(masked).any() else -1.0
    return _LocalAlignment(
        region_start + best_index,
        best_correlation,
        max(0.0, best_correlation - second_correlation),
    )


def _find_local_start(
    session_features: FloatArray,
    reference_features: FloatArray,
    *,
    expected_start: int,
    search_frames: int,
) -> int:
    return _find_local_alignment(
        session_features,
        reference_features,
        expected_start=expected_start,
        search_frames=search_frames,
        exclusion_frames=1,
    ).frame_index


def _is_reliable_alignment(alignment: _LocalAlignment) -> bool:
    return alignment.correlation >= _MIN_REFINEMENT_CORRELATION and alignment.peak_margin >= _MIN_REFINEMENT_PEAK_MARGIN


def refine_feature_alignment(
    session_features: FloatArray,
    video_features: FloatArray,
    *,
    coarse_start_frame: int,
    hop_seconds: float,
    window_seconds: float = 60.0,
    search_seconds: float = 5.0,
) -> tuple[int, float]:
    """클립 시작·끝 특징을 다시 찾아 정밀 시작점과 recorder clock 비율을 구한다."""

    if hop_seconds <= 0:
        raise ValueError("hop_seconds must be > 0")
    video_frames = video_features.shape[1]
    if video_frames * hop_seconds < 30.0:
        return coarse_start_frame, 1.0

    requested_window = max(2, round(window_seconds / hop_seconds))
    window_frames = min(requested_window, max(2, video_frames // 4))
    reference_span = video_frames - window_frames
    if reference_span <= 0:
        return coarse_start_frame, 1.0

    search_frames = max(1, round(search_seconds / hop_seconds))
    exclusion_frames = max(1, round(1.0 / hop_seconds))
    head = _find_local_alignment(
        session_features,
        video_features[:, :window_frames],
        expected_start=coarse_start_frame,
        search_frames=search_frames,
        exclusion_frames=exclusion_frames,
    )
    expected_tail = coarse_start_frame + reference_span
    tail = _find_local_alignment(
        session_features,
        video_features[:, -window_frames:],
        expected_start=expected_tail,
        search_frames=search_frames,
        exclusion_frames=exclusion_frames,
    )
    if not _is_reliable_alignment(head) or not _is_reliable_alignment(tail):
        return coarse_start_frame, 1.0

    observed_span = tail.frame_index - head.frame_index
    if observed_span <= 0:
        return coarse_start_frame, 1.0
    tempo_ratio = observed_span / reference_span
    if not 1.0 - _MAX_CLOCK_DRIFT_RATIO_DELTA <= tempo_ratio <= 1.0 + _MAX_CLOCK_DRIFT_RATIO_DELTA:
        return coarse_start_frame, 1.0

    midpoint_video_start = reference_span // 2
    midpoint = _find_local_alignment(
        session_features,
        video_features[:, midpoint_video_start : midpoint_video_start + window_frames],
        expected_start=coarse_start_frame + midpoint_video_start,
        search_frames=search_frames,
        exclusion_frames=exclusion_frames,
    )
    if not _is_reliable_alignment(midpoint):
        return coarse_start_frame, 1.0
    expected_midpoint = head.frame_index + midpoint_video_start * tempo_ratio
    tolerance_frames = max(1, round(_MIDPOINT_ALIGNMENT_TOLERANCE_SECONDS / hop_seconds))
    if abs(midpoint.frame_index - expected_midpoint) > tolerance_frames:
        return coarse_start_frame, 1.0
    return head.frame_index, tempo_ratio


def _score_reference(
    reference_features: FloatArray,
    sessions: list[_SessionIndex],
    options: MatchOptions,
) -> _ReferenceScore:
    candidates: list[_Candidate] = []
    for session in sessions:
        candidates.extend(
            _top_candidates(
                session,
                reference_features,
                options.exclusion_seconds,
            )
        )
    if not candidates:
        return _ReferenceScore(
            MatchStatus.UNMATCHED,
            None,
            0.0,
            0.0,
            0.0,
            "All recording sessions are shorter than the video feature",
        )

    ordered = sorted(candidates, key=lambda item: item.correlation, reverse=True)
    best = ordered[0]
    second_correlation = ordered[1].correlation if len(ordered) > 1 else -1.0
    peak_margin = max(0.0, best.correlation - second_correlation)
    correlation_score = max(0.0, min(1.0, (best.correlation + 1.0) / 2.0))
    margin_score = max(
        0.0,
        min(1.0, peak_margin / options.peak_margin_full_scale),
    )
    confidence = 0.7 * correlation_score + 0.3 * margin_score

    if confidence < options.min_confidence and correlation_score < options.min_confidence:
        return _ReferenceScore(
            MatchStatus.UNMATCHED,
            best,
            best.correlation,
            peak_margin,
            confidence,
            "Match confidence is below the configured threshold",
        )
    if peak_margin < options.min_peak_margin:
        return _ReferenceScore(
            MatchStatus.AMBIGUOUS,
            best,
            best.correlation,
            peak_margin,
            confidence,
            "Best match is not sufficiently distinct from the runner-up",
        )
    if confidence < options.min_confidence:
        return _ReferenceScore(
            MatchStatus.UNMATCHED,
            best,
            best.correlation,
            peak_margin,
            confidence,
            "Match confidence is below the configured threshold",
        )
    return _ReferenceScore(
        MatchStatus.MATCHED,
        best,
        best.correlation,
        peak_margin,
        confidence,
        None,
    )


def _window_ranges(
    total_frames: int,
    hop_seconds: float,
    options: MatchOptions,
) -> list[tuple[int, int]]:
    minimum_frames = max(2, round(options.min_partial_duration_seconds / hop_seconds))
    if total_frames < minimum_frames:
        return []
    window_frames = max(
        minimum_frames,
        round(options.partial_window_seconds / hop_seconds),
    )
    ranges = [(start, min(total_frames, start + window_frames)) for start in range(0, total_frames, window_frames)]
    if ranges[-1][1] - ranges[-1][0] < minimum_frames:
        final_range = (total_frames - minimum_frames, total_frames)
        ranges[-1] = final_range
    return list(dict.fromkeys(ranges))


def _local_window_match(
    reference_features: FloatArray,
    *,
    video_start_frame: int,
    video_end_frame: int,
    timeline: FeatureTimeline,
    expected_start_frame: int,
    fallback_score: _ReferenceScore,
    options: MatchOptions,
) -> _WindowMatch | None:
    search_frames = max(
        1,
        round(options.partial_alignment_tolerance_seconds / timeline.hop_seconds),
    )
    found_start = _find_local_start(
        timeline.features,
        reference_features,
        expected_start=expected_start_frame,
        search_frames=search_frames,
    )
    found_end = found_start + reference_features.shape[1]
    if found_start < 0 or found_end > timeline.features.shape[1]:
        return None
    correlation = float(_correlation_curve(timeline.features[:, found_start:found_end], reference_features)[0])
    correlation_score = max(0.0, min(1.0, (correlation + 1.0) / 2.0))
    if correlation_score < options.min_confidence:
        return None
    return _WindowMatch(
        video_start_frame,
        video_end_frame,
        _Candidate(timeline.session_id, found_start, correlation, timeline.hop_seconds),
        correlation,
        fallback_score.peak_margin,
        correlation_score,
    )


def _global_window_match(
    reference_features: FloatArray,
    *,
    video_start_frame: int,
    video_end_frame: int,
    sessions: list[_SessionIndex],
    options: MatchOptions,
) -> _WindowMatch | None:
    score = _score_reference(reference_features, sessions, options)
    if score.status is not MatchStatus.MATCHED or score.best is None:
        return None
    return _WindowMatch(
        video_start_frame,
        video_end_frame,
        score.best,
        score.correlation,
        score.peak_margin,
        score.confidence,
    )


def _group_window_matches(
    windows: list[_WindowMatch],
    *,
    tolerance_seconds: float,
) -> list[list[_WindowMatch]]:
    groups: list[list[_WindowMatch]] = []
    for window in windows:
        if not groups:
            groups.append([window])
            continue
        previous = groups[-1][-1]
        frame_tolerance = round(tolerance_seconds / window.candidate.hop_seconds)
        expected_external_start = previous.candidate.frame_index + (
            window.video_start_frame - previous.video_start_frame
        )
        is_contiguous = window.video_start_frame <= previous.video_end_frame
        is_aligned = (
            window.candidate.session_id == previous.candidate.session_id
            and abs(window.candidate.frame_index - expected_external_start) <= frame_tolerance
        )
        if is_contiguous and is_aligned:
            groups[-1].append(window)
        else:
            groups.append([window])
    return groups


def _segment_from_group(
    group: list[_WindowMatch],
    *,
    video_features: FloatArray,
    duration_seconds: float,
    timelines: dict[str, FeatureTimeline],
    options: MatchOptions,
) -> AudioMatchSegment | None:
    first = group[0]
    last = group[-1]
    timeline = timelines[first.candidate.session_id]
    video_start = first.video_start_frame * timeline.hop_seconds
    video_end = (
        duration_seconds
        if last.video_end_frame >= video_features.shape[1]
        else last.video_end_frame * timeline.hop_seconds
    )
    segment_features = video_features[:, first.video_start_frame : last.video_end_frame]
    refined_start, tempo_ratio = refine_feature_alignment(
        timeline.features,
        segment_features,
        coarse_start_frame=first.candidate.frame_index,
        hop_seconds=timeline.hop_seconds,
    )
    available_seconds = (timeline.features.shape[1] - refined_start) * timeline.hop_seconds / tempo_ratio
    segment_duration = min(video_end - video_start, available_seconds)
    if segment_duration + 1e-6 < options.min_partial_duration_seconds:
        return None
    return AudioMatchSegment(
        session_id=first.candidate.session_id,
        video_start_seconds=video_start,
        external_start_seconds=refined_start * timeline.hop_seconds,
        duration_seconds=segment_duration,
        tempo_ratio=tempo_ratio,
        correlation=sum(window.correlation for window in group) / len(group),
        peak_margin=min(window.peak_margin for window in group),
        confidence=sum(window.confidence for window in group) / len(group),
    )


def _find_partial_segments(
    video_features: FloatArray,
    duration_seconds: float,
    sessions: list[_SessionIndex],
    options: MatchOptions,
    *,
    full_score: _ReferenceScore,
    full_start_frame: int | None,
    full_tempo_ratio: float,
) -> tuple[AudioMatchSegment, ...]:
    if not sessions:
        return ()
    hop_seconds = sessions[0].timeline.hop_seconds
    if any(abs(session.timeline.hop_seconds - hop_seconds) > 1e-9 for session in sessions):
        raise ValueError("all session feature timelines must use the same hop_seconds")
    timelines = {session.timeline.session_id: session.timeline for session in sessions}
    anchor_timeline = (
        timelines.get(full_score.best.session_id)
        if full_score.best is not None and full_start_frame is not None
        else None
    )
    anchor_start_frame = full_start_frame
    anchor_video_start_frame = 0
    anchor_tempo_ratio = full_tempo_ratio
    anchor_score = full_score

    windows: list[_WindowMatch] = []
    for video_start, video_end in _window_ranges(video_features.shape[1], hop_seconds, options):
        reference = video_features[:, video_start:video_end]
        matched: _WindowMatch | None = None
        if anchor_timeline is not None and anchor_start_frame is not None:
            expected_start = anchor_start_frame + round((video_start - anchor_video_start_frame) * anchor_tempo_ratio)
            matched = _local_window_match(
                reference,
                video_start_frame=video_start,
                video_end_frame=video_end,
                timeline=anchor_timeline,
                expected_start_frame=expected_start,
                fallback_score=anchor_score,
                options=options,
            )
        if matched is None:
            matched = _global_window_match(
                reference,
                video_start_frame=video_start,
                video_end_frame=video_end,
                sessions=sessions,
                options=options,
            )
        if matched is not None:
            windows.append(matched)
            anchor_timeline = timelines[matched.candidate.session_id]
            anchor_start_frame = matched.candidate.frame_index
            anchor_video_start_frame = video_start
            anchor_tempo_ratio = 1.0
            anchor_score = _ReferenceScore(
                MatchStatus.MATCHED,
                matched.candidate,
                matched.correlation,
                matched.peak_margin,
                matched.confidence,
                None,
            )

    groups = _group_window_matches(
        windows,
        tolerance_seconds=options.partial_alignment_tolerance_seconds,
    )
    segments = [
        _segment_from_group(
            group,
            video_features=video_features,
            duration_seconds=duration_seconds,
            timelines=timelines,
            options=options,
        )
        for group in groups
    ]
    return tuple(segment for segment in segments if segment is not None)


def _failed_match(video_path: Path, duration_seconds: float, score: _ReferenceScore) -> AudioMatch:
    return AudioMatch(
        video_path=video_path,
        duration_seconds=duration_seconds,
        status=score.status,
        correlation=score.correlation,
        peak_margin=score.peak_margin,
        confidence=score.confidence,
        reason=score.reason,
    )


def _match_video(
    video_path: Path,
    duration_seconds: float,
    video_features: FloatArray,
    sessions: list[_SessionIndex],
    options: MatchOptions,
) -> AudioMatch:
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be > 0")
    if video_features.ndim != 2:
        raise ValueError("video_features must be a 2-D band x frame array")

    full_score = _score_reference(video_features, sessions, options)
    full_start: int | None = None
    full_tempo_ratio = 1.0
    full_match: AudioMatch | None = None
    if full_score.status is MatchStatus.MATCHED and full_score.best is not None:
        best_timeline = next(
            session.timeline for session in sessions if session.timeline.session_id == full_score.best.session_id
        )
        full_start, full_tempo_ratio = refine_feature_alignment(
            best_timeline.features,
            video_features,
            coarse_start_frame=full_score.best.frame_index,
            hop_seconds=full_score.best.hop_seconds,
        )
        full_segment = AudioMatchSegment(
            session_id=full_score.best.session_id,
            video_start_seconds=0.0,
            external_start_seconds=full_start * full_score.best.hop_seconds,
            duration_seconds=duration_seconds,
            tempo_ratio=full_tempo_ratio,
            correlation=full_score.correlation,
            peak_margin=full_score.peak_margin,
            confidence=full_score.confidence,
        )
        full_match = AudioMatch(
            video_path=video_path,
            duration_seconds=duration_seconds,
            status=MatchStatus.MATCHED,
            session_id=full_score.best.session_id,
            external_start_seconds=full_segment.external_start_seconds,
            tempo_ratio=full_tempo_ratio,
            correlation=full_score.correlation,
            peak_margin=full_score.peak_margin,
            confidence=full_score.confidence,
            segments=(full_segment,),
        )

    if full_match is not None:
        return full_match
    if not options.enable_partial:
        return _failed_match(video_path, duration_seconds, full_score)

    segments = _find_partial_segments(
        video_features,
        duration_seconds,
        sessions,
        options,
        full_score=full_score,
        full_start_frame=full_start,
        full_tempo_ratio=full_tempo_ratio,
    )
    if not segments:
        return _failed_match(video_path, duration_seconds, full_score)

    matched_duration = sum(segment.duration_seconds for segment in segments)
    status = (
        MatchStatus.MATCHED
        if len(segments) == 1
        and segments[0].video_start_seconds <= 1e-6
        and matched_duration >= duration_seconds - 1e-6
        else MatchStatus.PARTIAL
    )
    session_ids = {segment.session_id for segment in segments}
    return AudioMatch(
        video_path=video_path,
        duration_seconds=duration_seconds,
        status=status,
        session_id=segments[0].session_id if len(session_ids) == 1 else None,
        external_start_seconds=segments[0].external_start_seconds,
        tempo_ratio=segments[0].tempo_ratio,
        correlation=sum(segment.correlation * segment.duration_seconds for segment in segments) / matched_duration,
        peak_margin=min(segment.peak_margin for segment in segments),
        confidence=sum(segment.confidence * segment.duration_seconds for segment in segments) / matched_duration,
        reason=(
            "Only part of the camera audio matched the external recording" if status is MatchStatus.PARTIAL else None
        ),
        segments=segments,
    )


class SessionMatcher:
    """같은 녹음 세션에 여러 영상을 매칭한다. 세션 쪽 계산을 저장해 다시 쓰므로 그동안 세션 특징을 바꾸면 안 된다."""

    def __init__(self, sessions: Sequence[FeatureTimeline], options: MatchOptions | None = None) -> None:
        self._sessions = [_SessionIndex(timeline) for timeline in sessions]
        self._options = options or MatchOptions()

    def match(self, video_path: Path, duration_seconds: float, video_features: FloatArray) -> AudioMatch:
        """전체 또는 승인된 부분 구간을 세션에서 찾아 보수적으로 반환한다."""

        return _match_video(video_path, duration_seconds, video_features, self._sessions, self._options)


def match_video_features(
    video_path: Path,
    duration_seconds: float,
    video_features: FloatArray,
    sessions: list[FeatureTimeline],
    options: MatchOptions | None = None,
) -> AudioMatch:
    """영상 하나를 매칭한다. 같은 세션에 여러 영상을 매칭할 때는 `SessionMatcher`가 빠르다."""

    return SessionMatcher(sessions, options).match(video_path, duration_seconds, video_features)
