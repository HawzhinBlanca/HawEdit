"""§3 Stage 3 multimodal acoustic profiling and teaser-overlap benchmark (D-356).

Lightweight, deterministic, CPU-only acoustic cue extraction over Stage 0's PCM WAV and Stage 2's
aligned sentences using only stdlib ``wave`` and ``numpy`` (no external model weights). Feeds
compact vocal-delivery tags (``high-energy``, ``burst``, ``fast``) into Path A and blends acoustic
excitement into C4 topic-segmentation candidates.

Also provides ``evaluate_teaser_overlap`` for deterministic precision/recall/F1 evaluation of
discovered or delivered clip spans against verified human-picked teaser gold source regions.
"""

from __future__ import annotations

import bisect
import math
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.sentences import Sentence
from hawedit.transcripts import Word

__all__ = [
    "BURST_COUNT_THRESHOLD",
    "BURST_FRAME_MS",
    "BURST_STD_FACTOR",
    "FAST_SPEECH_WPS_THRESHOLD",
    "HIGH_ENERGY_Z_THRESHOLD",
    "ProsodyHighlightPeak",
    "ReactionAudioSpan",
    "SentenceAudioMetrics",
    "TeaserGoldSpan",
    "TeaserOverlapReport",
    "VoicedHesitationSpan",
    "analyze_sentence_audio",
    "analyze_word_energy_peaks",
    "detect_laughter_and_reaction_spans",
    "detect_voiced_hesitation_spans",
    "evaluate_teaser_overlap",
    "extract_prosody_highlight_peaks",
]

BURST_FRAME_MS: Final[int] = 100
BURST_STD_FACTOR: Final[float] = 1.5
HIGH_ENERGY_Z_THRESHOLD: Final[float] = 1.0
BURST_COUNT_THRESHOLD: Final[int] = 2
FAST_SPEECH_WPS_THRESHOLD: Final[float] = 3.2
_RMS_DB_FLOOR: Final[float] = -120.0
_EPS: Final[float] = 1e-6


@dataclass(frozen=True, slots=True)
class SentenceAudioMetrics:
    """Acoustic energy, burst, and delivery-rate profile for one aligned sentence."""

    sentence_index: int
    rms_db: float
    rms_z: float
    peak_burst_count: int
    speech_rate_wps: float
    pause_before_ms: int
    excitement_score: float
    tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TeaserGoldSpan:
    """One verified human-picked opening teaser source span in milliseconds."""

    label: str
    start_ms: int
    end_ms: int

    def __post_init__(self) -> None:
        if not self.label.strip():
            raise ValueError("TeaserGoldSpan.label must be non-empty")
        if self.start_ms < 0:
            raise ValueError(f"TeaserGoldSpan.start_ms must be >= 0, got {self.start_ms}")
        if self.end_ms <= self.start_ms:
            raise ValueError(
                f"TeaserGoldSpan.end_ms ({self.end_ms}) must exceed start_ms ({self.start_ms})"
            )


@dataclass(frozen=True, slots=True)
class TeaserOverlapReport:
    """Deterministic overlap benchmark of predicted clip spans against gold teaser spans."""

    predicted_count: int
    gold_count: int
    hits: int
    precision: float
    recall: float
    f1: float
    per_gold_overlap_ms: tuple[tuple[str, int], ...]


def _decode_pcm_mono_float32(
    raw_bytes: bytes,
    *,
    n_channels: int,
    sampwidth: int,
) -> Any:
    """Decode interleaved PCM bytes into a normalized 1-D mono float32 numpy array."""
    import numpy as np

    if sampwidth not in (1, 2, 3, 4):
        raise ValueError(f"Unsupported PCM WAV sample width: {sampwidth} bytes")
    frame_bytes = sampwidth * n_channels
    usable_len = (len(raw_bytes) // frame_bytes) * frame_bytes
    if usable_len == 0:
        return np.empty(0, dtype=np.float32)
    buf = memoryview(raw_bytes)[:usable_len]

    if sampwidth == 2:
        samples = np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 1:
        samples = (np.frombuffer(buf, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 3:
        raw_u8 = np.frombuffer(buf, dtype=np.uint8).reshape(-1, 3)
        packed = (
            raw_u8[:, 0].astype(np.int32)
            | (raw_u8[:, 1].astype(np.int32) << 8)
            | (raw_u8[:, 2].astype(np.int32) << 16)
        )
        # Sign-extend 24-bit signed PCM into 32-bit signed integers.
        signed = (packed << 8) >> 8
        samples = signed.astype(np.float32) / 8388608.0
    else:
        samples = np.frombuffer(buf, dtype="<i4").astype(np.float32) / 2147483648.0

    if n_channels > 1:
        samples = samples.reshape(-1, n_channels).mean(axis=1, dtype=np.float32)
    return samples


def _count_local_peaks_above(values: Sequence[float], threshold: float) -> int:
    """Count distinct local maxima (including flat peak plateaus) strictly above ``threshold``."""
    n = len(values)
    if n == 0:
        return 0

    peaks = 0
    idx = 0
    while idx < n:
        val = values[idx]
        end = idx
        while end + 1 < n and values[end + 1] == val:
            end += 1

        if val > threshold:
            higher_than_left = idx == 0 or val > values[idx - 1]
            higher_than_right = end == n - 1 or val > values[end + 1]
            # Avoid counting an entirely flat segment (no local rise or fall at either edge)
            # unless it is a single-frame spike strictly exceeding the episode threshold.
            if (higher_than_left and higher_than_right) and not (
                idx == 0 and end == n - 1 and n > 1
            ):
                peaks += 1
        idx = end + 1
    return peaks


def analyze_sentence_audio(
    audio_path: Path,
    sentences: Sequence[Sentence],
) -> tuple[SentenceAudioMetrics, ...]:
    """Compute deterministic acoustic excitement and delivery metrics per aligned sentence.

    Args:
        audio_path: Path to a PCM WAV file (typically Stage 0's 16 kHz mono ``audio.wav``).
        sentences: Time-ordered aligned ``Sentence`` instances from Stage 2.

    Returns:
        Tuple of ``SentenceAudioMetrics`` aligned 1-to-1 with ``sentences`` by index.

    Raises:
        FileNotFoundError: ``audio_path`` does not exist.
        ValueError: WAV is malformed, unsupported sample width, or empty for non-empty sentences.
    """
    import numpy as np

    try:
        with wave.open(str(audio_path), "rb") as wf:
            sample_rate = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            if sample_rate <= 0:
                raise ValueError(f"Invalid WAV sample rate: {sample_rate}")
            if n_channels < 1:
                raise ValueError(f"Invalid WAV channel count: {n_channels}")
            if sampwidth not in (1, 2, 3, 4):
                raise ValueError(f"Unsupported PCM WAV sample width: {sampwidth} bytes")
            if not sentences:
                return ()

            win_samples = max(1, int(round(sample_rate * (BURST_FRAME_MS / 1000.0))))
            raw_bounds: list[tuple[int, int]] = []
            for sent in sentences:
                raw_s = max(0, int(round(sent.start_ms * sample_rate / 1000.0)))
                raw_e = max(raw_s, int(round(sent.end_ms * sample_rate / 1000.0)))
                raw_bounds.append((raw_s, raw_e))

            order = sorted(range(len(sentences)), key=lambda i: raw_bounds[i][0])
            next_pos = 0
            active: list[int] = []
            sent_sq_sum = [0.0] * len(sentences)
            sent_count = [0] * len(sentences)
            frame_rms_list: list[float] = []
            total_samples = 0
            total_sq_sum = 0.0

            # Stream 100 ms chunks so 2h+ podcast WAVs stay bounded in RAM.
            while True:
                raw_bytes = wf.readframes(win_samples)
                if not raw_bytes:
                    break
                chunk = _decode_pcm_mono_float32(
                    raw_bytes, n_channels=n_channels, sampwidth=sampwidth
                )
                n = int(chunk.size)
                if n == 0:
                    break
                chunk_start = total_samples
                chunk_end = total_samples + n
                sq = chunk * chunk
                chunk_sq_sum = float(np.sum(sq, dtype=np.float64))
                total_sq_sum += chunk_sq_sum
                if n == win_samples:
                    frame_rms_list.append(math.sqrt(chunk_sq_sum / n))

                while next_pos < len(order) and raw_bounds[order[next_pos]][0] < chunk_end:
                    s_i = order[next_pos]
                    next_pos += 1
                    rs, re_ = raw_bounds[s_i]
                    if re_ > rs and re_ > chunk_start:
                        active.append(s_i)
                if active:
                    still_active: list[int] = []
                    for s_i in active:
                        rs, re_ = raw_bounds[s_i]
                        lo = max(chunk_start, rs) - chunk_start
                        hi = min(chunk_end, re_) - chunk_start
                        if hi > lo:
                            sent_sq_sum[s_i] += float(np.sum(sq[lo:hi], dtype=np.float64))
                            sent_count[s_i] += hi - lo
                        if re_ > chunk_end:
                            still_active.append(s_i)
                    active = still_active
                total_samples = chunk_end
    except wave.Error as exc:
        raise ValueError(f"Malformed WAV {audio_path}: {exc}") from exc

    if total_samples == 0:
        raise ValueError(f"Audio WAV contains zero frames: {audio_path}")

    if frame_rms_list:
        frame_rms_arr = np.asarray(frame_rms_list, dtype=np.float64)
        ep_frame_mean = float(np.mean(frame_rms_arr))
        ep_frame_std = float(np.std(frame_rms_arr))
        burst_threshold = ep_frame_mean + BURST_STD_FACTOR * ep_frame_std
    else:
        single_rms = math.sqrt(total_sq_sum / total_samples)
        frame_rms_list = [single_rms]
        burst_threshold = single_rms

    sent_rms: list[float] = []
    sent_rms_db: list[float] = []
    sent_sample_bounds: list[tuple[int, int]] = []
    for idx, (raw_s, raw_e) in enumerate(raw_bounds):
        s_idx = min(total_samples, raw_s)
        e_idx = min(total_samples, raw_e)
        sent_sample_bounds.append((s_idx, e_idx))
        if sent_count[idx] <= 0:
            rms = 0.0
            rms_db = _RMS_DB_FLOOR
        else:
            rms = math.sqrt(sent_sq_sum[idx] / sent_count[idx])
            rms_db = 20.0 * math.log10(max(rms, _EPS))
        sent_rms.append(rms)
        sent_rms_db.append(rms_db)

    rms_arr = np.asarray(sent_rms, dtype=np.float64)
    mean_rms = float(np.mean(rms_arr))
    std_rms = float(np.std(rms_arr))

    results: list[SentenceAudioMetrics] = []
    n_frames_env = len(frame_rms_list)
    for idx, sent in enumerate(sentences):
        rms_z = (sent_rms[idx] - mean_rms) / std_rms if std_rms > 1e-9 else 0.0

        s_idx, e_idx = sent_sample_bounds[idx]
        if n_frames_env > 0 and e_idx > s_idx:
            f_start = min(n_frames_env - 1, s_idx // win_samples)
            f_end = min(n_frames_env, max(f_start + 1, (e_idx + win_samples - 1) // win_samples))
            peak_burst_count = _count_local_peaks_above(
                frame_rms_list[f_start:f_end],
                burst_threshold,
            )
        else:
            peak_burst_count = 0

        dur_s = max(1e-3, (sent.end_ms - sent.start_ms) / 1000.0)
        speech_rate_wps = len(sent.words) / dur_s
        pause_before_ms = 0 if idx == 0 else max(0, sent.start_ms - sentences[idx - 1].end_ms)

        energy_norm = 1.0 / (1.0 + math.exp(-max(-10.0, min(10.0, rms_z))))
        burst_norm = min(1.0, peak_burst_count / 3.0)
        rate_norm = max(0.0, min(1.0, (speech_rate_wps - 1.0) / 3.0))
        excitement = round(
            max(0.0, min(1.0, 0.50 * energy_norm + 0.30 * burst_norm + 0.20 * rate_norm)),
            4,
        )

        tags_list: list[str] = []
        if rms_z >= HIGH_ENERGY_Z_THRESHOLD:
            tags_list.append("high-energy")
        if peak_burst_count >= BURST_COUNT_THRESHOLD:
            tags_list.append("burst")
        if speech_rate_wps >= FAST_SPEECH_WPS_THRESHOLD:
            tags_list.append("fast")

        results.append(
            SentenceAudioMetrics(
                sentence_index=idx,
                rms_db=round(sent_rms_db[idx], 2),
                rms_z=round(rms_z, 4),
                peak_burst_count=peak_burst_count,
                speech_rate_wps=round(speech_rate_wps, 4),
                pause_before_ms=pause_before_ms,
                excitement_score=excitement,
                tags=tuple(tags_list),
            )
        )

    return tuple(results)


def _read_pcm_mono_slice_float32(
    audio_path: Path, start_ms: int, end_ms: int
) -> tuple[Any, int, int]:
    """Read only ``[start_ms, end_ms]`` of a PCM WAV into a normalized mono float32 array."""
    import numpy as np

    try:
        with wave.open(str(audio_path), "rb") as wf:
            sample_rate = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            total_frames = wf.getnframes()
            if sample_rate <= 0:
                raise ValueError(f"Invalid WAV sample rate: {sample_rate}")
            if n_channels < 1:
                raise ValueError(f"Invalid WAV channel count: {n_channels}")
            if sampwidth not in (1, 2, 3, 4):
                raise ValueError(f"Unsupported PCM WAV sample width: {sampwidth} bytes")
            start_frame = max(0, min(total_frames, int(round(start_ms * sample_rate / 1000.0))))
            end_frame = max(
                start_frame, min(total_frames, int(round(end_ms * sample_rate / 1000.0)))
            )
            if end_frame <= start_frame:
                return np.empty(0, dtype=np.float32), sample_rate, start_frame
            wf.setpos(start_frame)
            raw_bytes = wf.readframes(end_frame - start_frame)
    except wave.Error as exc:
        raise ValueError(f"Malformed WAV {audio_path}: {exc}") from exc

    samples = _decode_pcm_mono_float32(raw_bytes, n_channels=n_channels, sampwidth=sampwidth)
    return samples, sample_rate, start_frame


def analyze_word_energy_peaks(
    audio_path: Path,
    words: Sequence[Word],
    *,
    payoff_at_ms: int | None = None,
    top_fraction: float = 0.25,
    min_z: float = 0.55,
    merge_gap_ms: int = 450,
    payoff_window_ms: int = 1_200,
) -> tuple[tuple[int, int], ...]:
    """Identify sub-phrase vocal-emphasis and payoff intervals at word granularity (D-365).

    Prevents long continuous Sorani utterances from saturating 100% of karaoke words in the
    excited accent colour by selecting only genuine vocal-energy peaks (strictly capped at
    ``top_fraction`` of spoken words) plus an optional spotlight around ``payoff_at_ms``.
    Returns merged source-timeline ``(start_ms, end_ms)`` intervals.
    """
    import numpy as np

    if not words:
        return ()
    if not (0.0 < top_fraction <= 1.0):
        raise ValueError(f"top_fraction must be in (0, 1], got {top_fraction!r}")
    if merge_gap_ms < 0:
        raise ValueError(f"merge_gap_ms must be non-negative, got {merge_gap_ms!r}")

    span_start_ms = min(w.start_ms for w in words)
    span_end_ms = max(w.end_ms for w in words)
    samples, sample_rate, start_frame = _read_pcm_mono_slice_float32(
        audio_path, span_start_ms, span_end_ms
    )
    total_slice = int(samples.size)
    if total_slice == 0:
        return ()

    word_rms: list[float] = []
    for word in words:
        s_idx = max(
            0, min(total_slice, int(round(word.start_ms * sample_rate / 1000.0)) - start_frame)
        )
        e_idx = max(
            s_idx, min(total_slice, int(round(word.end_ms * sample_rate / 1000.0)) - start_frame)
        )
        if e_idx <= s_idx:
            word_rms.append(0.0)
        else:
            seg = samples[s_idx:e_idx]
            word_rms.append(float(np.sqrt(np.mean(seg * seg, dtype=np.float64))))

    rms_arr = np.asarray(word_rms, dtype=np.float64)
    mean_rms = float(np.mean(rms_arr))
    std_rms = float(np.std(rms_arr))
    z_scores = (
        [(r - mean_rms) / std_rms for r in word_rms] if std_rms > 1e-9 else [0.0] * len(words)
    )

    # 3-word local neighbourhood weighting favours genuine multi-word vocal punches over mic pops.
    n = len(words)
    local_scores: list[float] = []
    for idx in range(n):
        neighbor_peak = z_scores[idx]
        if idx > 0:
            neighbor_peak = max(neighbor_peak, z_scores[idx - 1])
        if idx + 1 < n:
            neighbor_peak = max(neighbor_peak, z_scores[idx + 1])
        local_scores.append(0.65 * z_scores[idx] + 0.35 * neighbor_peak)

    max_peaks = max(2, int(round(n * top_fraction)))
    candidates = [idx for idx, score in enumerate(local_scores) if score >= min_z]
    candidates.sort(key=lambda idx: local_scores[idx], reverse=True)
    selected_indices: set[int] = set(candidates[:max_peaks])

    if payoff_at_ms is not None and span_start_ms <= payoff_at_ms <= span_end_ms:
        p_lo = payoff_at_ms - payoff_window_ms
        p_hi = payoff_at_ms + payoff_window_ms
        for idx, word in enumerate(words):
            if word.end_ms >= p_lo and word.start_ms <= p_hi:
                selected_indices.add(idx)

    if not selected_indices:
        return ()

    raw_spans = sorted(
        (words[idx].start_ms, words[idx].end_ms)
        for idx in selected_indices
        if words[idx].end_ms > words[idx].start_ms
    )
    if not raw_spans:
        return ()

    merged: list[tuple[int, int]] = [raw_spans[0]]
    for s_ms, e_ms in raw_spans[1:]:
        prev_s, prev_e = merged[-1]
        if s_ms - prev_e <= merge_gap_ms:
            merged[-1] = (prev_s, max(prev_e, e_ms))
        else:
            merged.append((s_ms, e_ms))
    return tuple(merged)


def _span_overlap_ms(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    return max(0, min(a_end, b_end) - max(a_start, b_start))


def _merged_intersection_ms(
    spans: Sequence[tuple[int, int]],
    target_start: int,
    target_end: int,
) -> int:
    """Total milliseconds of ``[target_start, target_end]`` covered by the union of ``spans``."""
    intervals: list[tuple[int, int]] = []
    for s, e in spans:
        lo = max(s, target_start)
        hi = min(e, target_end)
        if hi > lo:
            intervals.append((lo, hi))
    if not intervals:
        return 0
    intervals.sort()
    total = 0
    cur_lo, cur_hi = intervals[0]
    for lo, hi in intervals[1:]:
        if lo <= cur_hi:
            cur_hi = max(cur_hi, hi)
        else:
            total += cur_hi - cur_lo
            cur_lo, cur_hi = lo, hi
    total += cur_hi - cur_lo
    return total


def evaluate_teaser_overlap(
    predicted_spans_ms: Sequence[tuple[int, int]],
    gold_spans: Sequence[TeaserGoldSpan],
    *,
    min_overlap_ms: int = 1_500,
) -> TeaserOverlapReport:
    """Measure precision, recall, F1, and per-gold overlap against verified teaser source spans.

    A gold span is counted as a hit when at least one predicted span overlaps it by at least
    ``min_overlap_ms`` milliseconds. Precision counts the fraction of predicted spans that overlap
    at least one gold span by ``>= min_overlap_ms``, keeping both precision and recall bounded in
    ``[0.0, 1.0]`` even when a single long clip covers multiple nearby teaser fragments.
    """
    if isinstance(min_overlap_ms, bool) or min_overlap_ms <= 0:
        raise ValueError(f"min_overlap_ms must be a positive integer, got {min_overlap_ms!r}")

    validated_preds: list[tuple[int, int]] = []
    for p_start, p_end in predicted_spans_ms:
        if p_start < 0 or p_end <= p_start:
            raise ValueError(
                f"Invalid predicted span ({p_start}, {p_end}): expected 0 <= start < end"
            )
        validated_preds.append((p_start, p_end))

    per_gold_overlap: list[tuple[str, int]] = []
    gold_hits = 0
    for gold in gold_spans:
        covered_ms = _merged_intersection_ms(validated_preds, gold.start_ms, gold.end_ms)
        per_gold_overlap.append((gold.label, covered_ms))
        if any(
            _span_overlap_ms(p_start, p_end, gold.start_ms, gold.end_ms) >= min_overlap_ms
            for p_start, p_end in validated_preds
        ):
            gold_hits += 1

    pred_hits = 0
    for p_start, p_end in validated_preds:
        if any(
            _span_overlap_ms(p_start, p_end, gold.start_ms, gold.end_ms) >= min_overlap_ms
            for gold in gold_spans
        ):
            pred_hits += 1

    predicted_count = len(validated_preds)
    gold_count = len(gold_spans)
    precision = pred_hits / predicted_count if predicted_count > 0 else 0.0
    recall = gold_hits / gold_count if gold_count > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0

    return TeaserOverlapReport(
        predicted_count=predicted_count,
        gold_count=gold_count,
        hits=gold_hits,
        precision=round(precision, 4),
        recall=round(recall, 4),
        f1=round(f1, 4),
        per_gold_overlap_ms=tuple(per_gold_overlap),
    )


_HESITATION_CONTEXT_TOKENS: Final[frozenset[str]] = frozenset(
    {"ئێ", "ئا", "یانی", "یەعنی", "وەڵا", "وەڵڵا", "لە", "کە", "بە", "بۆ", "و"}
)
_HESITATION_STRIP_CHARS: Final[str] = " \t\n\r.,!?:؛،؟«»\"'()[]…-–—"


@dataclass(frozen=True, slots=True)
class ReactionAudioSpan:
    """CPU-detected laughter or vocal reaction span inside an inter-word pause (D-401)."""

    start_ms: int
    end_ms: int
    kind: Literal["laughter", "reaction_burst"]
    score: float

    def __post_init__(self) -> None:
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"Invalid ReactionAudioSpan [{self.start_ms}, {self.end_ms})")


@dataclass(frozen=True, slots=True)
class VoicedHesitationSpan:
    """CPU-detected untranscribed voiced hesitation drone inside an inter-word gap."""

    start_ms: int
    end_ms: int
    score: float

    def __post_init__(self) -> None:
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"Invalid VoicedHesitationSpan [{self.start_ms}, {self.end_ms})")


def _read_wave_frames_bounded(
    wf: wave.Wave_read,
    start_frame: int,
    n_frames: int,
    *,
    n_channels: int,
    sampwidth: int,
    chunk_frames: int,
) -> Any:
    """Read ``n_frames`` from ``start_frame`` in bounded chunks into mono float32 samples."""
    import numpy as np

    if n_frames <= 0:
        return np.empty(0, dtype=np.float32)
    wf.setpos(start_frame)
    chunks: list[Any] = []
    remaining = n_frames
    step = max(1, chunk_frames)
    while remaining > 0:
        to_read = min(remaining, step)
        raw_bytes = wf.readframes(to_read)
        if not raw_bytes:
            break
        dec = _decode_pcm_mono_float32(raw_bytes, n_channels=n_channels, sampwidth=sampwidth)
        n_read = int(dec.shape[0])
        if n_read == 0:
            break
        chunks.append(dec)
        remaining -= n_read
        if n_read < to_read:
            break
    if not chunks:
        return np.empty(0, dtype=np.float32)
    return chunks[0] if len(chunks) == 1 else np.concatenate(chunks)


def _spectral_voice_metrics(seg: Any, sr: int) -> tuple[float, float]:
    """Return ``(low_hi_db, spectral_flatness)`` for 80..1200 Hz vs 2000..7500 Hz."""
    import numpy as np

    n = int(seg.size)
    if n < 64:
        return _RMS_DB_FLOOR, 1.0
    win = np.hanning(n).astype(np.float32)
    spec = np.abs(np.fft.rfft(seg * win)) + 1e-12
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    psd = spec * spec
    low_e = float(np.sum(psd[(freqs >= 80.0) & (freqs <= 1200.0)]))
    high_e = float(np.sum(psd[(freqs >= 2000.0) & (freqs <= 7500.0)]))
    low_hi_db = 10.0 * math.log10(max(low_e, 1e-12) / max(high_e, 1e-12))
    band = psd[(freqs >= 80.0) & (freqs <= 6000.0)]
    if band.size == 0:
        return low_hi_db, 1.0
    flatness = float(np.exp(np.mean(np.log(band))) / max(float(np.mean(band)), 1e-12))
    return low_hi_db, flatness


def _f0_autocorr_peak(seg: Any, sr: int) -> float:
    """Normalized autocorrelation peak in human F0 range (75..320 Hz)."""
    import numpy as np

    n = int(seg.size)
    max_len = min(n, max(512, int(round(sr * 0.2))))
    if max_len < 64:
        return 0.0
    sl = (seg[:max_len] - float(np.mean(seg[:max_len]))).astype(np.float64)
    d2 = float(np.dot(sl, sl))
    if d2 <= 1e-8:
        return 0.0
    lag_lo = max(1, sr // 320)
    lag_hi = min(int(sl.size) // 2, int(math.ceil(sr / 75.0)) + 1)
    if lag_hi <= lag_lo:
        return 0.0
    n_fft = 1 << (2 * int(sl.size) - 1).bit_length()
    spec = np.fft.rfft(sl, n=n_fft)
    ac = np.fft.irfft(spec * np.conj(spec), n=n_fft)
    return float(np.max(ac[lag_lo:lag_hi]) / d2)


def detect_laughter_and_reaction_spans(
    audio_path: Path,
    words: Sequence[Word],
    *,
    min_gap_ms: int = 320,
    max_protected_ms: int = 1_100,
) -> tuple[ReactionAudioSpan, ...]:
    """Detect rhythmic laughter pulses and vocal reaction bursts in inter-word gaps (D-401).

    Pure CPU ``wave`` + ``numpy`` analysis (zero external weights): insets inter-word pauses by
    60 ms on both sides (and 60 ms at the start of the trailing post-word beat) to eliminate
    word-edge speech bleed, splits active vocal clusters so dead-silence holes are never bridged,
    and checks rhythmic modulation (laughter) or voiced spectral ratio (reaction bursts).
    """
    if not words:
        return ()

    frame_ms = 25
    inset_ms = 60
    act_thresh = 10.0 ** (-34.0 / 20.0)
    cluster_rms_floor = 10.0 ** (-32.0 / 20.0)
    deep_valley_floor = 10.0 ** (-42.0 / 20.0)
    detected: list[ReactionAudioSpan] = []

    try:
        with wave.open(str(audio_path), "rb") as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            total_frames = wf.getnframes()
            if sr <= 0:
                raise ValueError(f"Invalid WAV sample rate: {sr}")
            if n_channels < 1:
                raise ValueError(f"Invalid WAV channel count: {n_channels}")
            if sampwidth not in (1, 2, 3, 4):
                raise ValueError(f"Unsupported PCM WAV sample width: {sampwidth} bytes")
            if total_frames <= 0:
                return ()

            audio_dur_ms = int(round(total_frames * 1000.0 / sr))

            # Inset inter-word gaps on both sides and trailing beat start to prevent speech bleed.
            candidates: list[tuple[int, int]] = []
            for i in range(len(words) - 1):
                gs, ge = words[i].end_ms, words[i + 1].start_ms
                if ge - gs >= min_gap_ms:
                    ins_s = max(0, gs + inset_ms)
                    ins_e = min(audio_dur_ms, ge - inset_ms)
                    if ins_e > ins_s:
                        candidates.append((ins_s, ins_e))
            tail_s = words[-1].end_ms
            tail_e = min(audio_dur_ms, tail_s + max_protected_ms)
            if tail_e - tail_s >= min_gap_ms:
                ins_s = max(0, tail_s + inset_ms)
                if tail_e > ins_s:
                    candidates.append((ins_s, tail_e))

            frame_n = max(1, int(round(sr * frame_ms / 1000.0)))
            chunk_frames = frame_n * 40  # ~1 s bounded chunks for O(1) audio RAM on 2h+ WAVs.

            for ins_s, ins_e in candidates:
                s0 = max(0, min(total_frames, int(round(ins_s * sr / 1000.0))))
                s1 = max(s0, min(total_frames, int(round(ins_e * sr / 1000.0))))
                expected_blocks = (s1 - s0) // frame_n
                if expected_blocks < 8:
                    continue

                wf.setpos(s0)
                remaining = expected_blocks * frame_n
                rms_vals: list[float] = []
                while remaining > 0:
                    to_read = min(remaining, chunk_frames)
                    raw_bytes = wf.readframes(to_read)
                    if not raw_bytes:
                        break
                    chunk = _decode_pcm_mono_float32(
                        raw_bytes, n_channels=n_channels, sampwidth=sampwidth
                    )
                    n_read = int(chunk.shape[0])
                    c_frames = n_read // frame_n
                    if c_frames > 0:
                        blocks = chunk[: c_frames * frame_n].reshape(c_frames, frame_n)
                        rms = (blocks * blocks).mean(axis=1) ** 0.5
                        rms_vals.extend(float(v) for v in rms)
                    remaining -= to_read
                    if n_read < to_read:
                        break

                if len(rms_vals) < 8:
                    continue
                active_indices = [i for i, v in enumerate(rms_vals) if v >= act_thresh]
                if len(active_indices) < 6:
                    continue

                # Partition active frames so dead-silence gaps (>200 ms) never fuse into one span.
                clusters: list[list[int]] = []
                cur_cluster: list[int] = [active_indices[0]]
                for idx in active_indices[1:]:
                    if idx - cur_cluster[-1] - 1 <= 8:
                        cur_cluster.append(idx)
                    else:
                        clusters.append(cur_cluster)
                        cur_cluster = [idx]
                clusters.append(cur_cluster)

                for cl in clusters:
                    if len(cl) < 6:
                        continue
                    c_lo, c_hi = cl[0], cl[-1]
                    sub_rms = rms_vals[c_lo : c_hi + 1]
                    n_sub = len(sub_rms)
                    active_share = len(cl) / n_sub
                    cluster_rms = math.sqrt(sum(v * v for v in sub_rms) / n_sub)
                    if cluster_rms < cluster_rms_floor:
                        continue

                    peak_rms = max(sub_rms)
                    if peak_rms <= _EPS:
                        continue
                    peak_db = 20.0 * math.log10(peak_rms)
                    if peak_db < -34.0:
                        continue

                    ordered_rms = sorted(sub_rms)
                    med_rms = max(_EPS, ordered_rms[n_sub // 2])
                    p25_rms = max(_EPS, ordered_rms[n_sub // 4])
                    # Deep silent inter-burst valleys (< -42 dB) expose high-duty rhythmic bursts.
                    baseline_rms = p25_rms if p25_rms < deep_valley_floor else med_rms
                    mod_ratio = peak_rms / baseline_rms
                    if mod_ratio < 1.55:
                        continue

                    # Rhythmic burst peaks >= 75 ms apart with genuine inter-peak envelope dip.
                    thresh = max(act_thresh, baseline_rms * 1.45)
                    peak_indices: list[int] = []
                    for idx in range(1, n_sub - 1):
                        v = sub_rms[idx]
                        if v >= thresh and v >= sub_rms[idx - 1] and v >= sub_rms[idx + 1]:
                            if not peak_indices:
                                peak_indices.append(idx)
                            elif (idx - peak_indices[-1]) >= 3:
                                prev_p = peak_indices[-1]
                                valley = min(sub_rms[prev_p : idx + 1])
                                if min(sub_rms[prev_p], v) / max(_EPS, valley) >= 1.45:
                                    peak_indices.append(idx)

                    act_s = ins_s + c_lo * frame_ms
                    act_e = min(ins_e, ins_s + (c_hi + 1) * frame_ms, act_s + max_protected_ms)
                    if act_e - act_s < 160:
                        continue

                    if (
                        len(peak_indices) >= 2
                        and peak_db >= -30.0
                        and (act_e - act_s) >= 240
                        and active_share >= 0.30
                    ):
                        score = round(
                            min(1.0, 0.45 + 0.12 * len(peak_indices) + 0.05 * mod_ratio), 3
                        )
                        detected.append(ReactionAudioSpan(act_s, act_e, "laughter", score))
                    elif peak_db >= -20.0 and mod_ratio >= 2.2 and active_share >= 0.25:
                        as0 = max(0, min(total_frames, int(round(act_s * sr / 1000.0))))
                        as1 = max(as0, min(total_frames, int(round(act_e * sr / 1000.0))))
                        act_seg = _read_wave_frames_bounded(
                            wf,
                            as0,
                            min(as1 - as0, chunk_frames),
                            n_channels=n_channels,
                            sampwidth=sampwidth,
                            chunk_frames=chunk_frames,
                        )
                        low_hi_db, _ = _spectral_voice_metrics(act_seg, sr)
                        if low_hi_db >= 2.0:
                            score = round(min(1.0, 0.40 + 0.08 * mod_ratio), 3)
                            detected.append(
                                ReactionAudioSpan(act_s, act_e, "reaction_burst", score)
                            )
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"Malformed WAV {audio_path}: {exc}") from exc

    return tuple(detected)


def detect_voiced_hesitation_spans(
    audio_path: Path,
    words: Sequence[Word],
    *,
    protected_spans: Sequence[tuple[int, int]] = (),
    min_gap_ms: int = 240,
    max_gap_ms: int = 1_400,
) -> tuple[VoicedHesitationSpan, ...]:
    """Detect untranscribed voiced hesitation drones (e.g. 'ئێێێ'/'aaa') in inter-word gaps.

    Pure CPU ``wave`` + ``numpy`` analysis calibrated on real Kurdish podcast pauses: insets
    gaps in ``[min_gap_ms, max_gap_ms]`` by 45 ms on both sides, skips ``protected_spans``,
    and requires audible steady periodic vowel energy plus duration/filler-context guard.
    """
    import numpy as np

    if min_gap_ms <= 0:
        raise ValueError(f"min_gap_ms must be positive, got {min_gap_ms}")
    if max_gap_ms < min_gap_ms:
        raise ValueError(f"max_gap_ms ({max_gap_ms}) must be >= min_gap_ms ({min_gap_ms})")
    if len(words) < 2:
        return ()

    inset_ms = 45
    detected: list[VoicedHesitationSpan] = []

    try:
        with wave.open(str(audio_path), "rb") as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            total_frames = wf.getnframes()
            if sr <= 0:
                raise ValueError(f"Invalid WAV sample rate: {sr}")
            if n_channels < 1:
                raise ValueError(f"Invalid WAV channel count: {n_channels}")
            if sampwidth not in (1, 2, 3, 4):
                raise ValueError(f"Unsupported PCM WAV sample width: {sampwidth} bytes")
            if total_frames <= 0:
                return ()

            audio_dur_ms = int(round(total_frames * 1000.0 / sr))
            min_samples = max(64, int(round(sr * 0.032)))
            subframe_n = max(1, sr // 50)

            for i in range(len(words) - 1):
                gs, ge = words[i].end_ms, words[i + 1].start_ms
                gap_ms = ge - gs
                if gap_ms < min_gap_ms or gap_ms > max_gap_ms:
                    continue
                if any(ps < ge and pe > gs for ps, pe in protected_spans):
                    continue

                ins_s = max(0, gs + inset_ms)
                ins_e = min(audio_dur_ms, ge - inset_ms)
                interior_dur_ms = ins_e - ins_s
                if interior_dur_ms < 140:
                    continue

                w_prev = words[i].w.strip(_HESITATION_STRIP_CHARS)
                w_next = words[i + 1].w.strip(_HESITATION_STRIP_CHARS)
                if (
                    interior_dur_ms < 320
                    and w_prev not in _HESITATION_CONTEXT_TOKENS
                    and w_next not in _HESITATION_CONTEXT_TOKENS
                ):
                    continue

                s0 = max(0, min(total_frames, int(round(ins_s * sr / 1000.0))))
                s1 = max(s0, min(total_frames, int(round(ins_e * sr / 1000.0))))
                if s1 - s0 < min_samples:
                    continue

                seg = _read_wave_frames_bounded(
                    wf,
                    s0,
                    s1 - s0,
                    n_channels=n_channels,
                    sampwidth=sampwidth,
                    chunk_frames=sr,
                )
                n = int(seg.size)
                if n < min_samples:
                    continue

                rms = float(np.sqrt(np.mean(seg * seg, dtype=np.float64)))
                rms_db = 20.0 * math.log10(max(rms, _EPS))
                if not (-30.0 <= rms_db <= -10.0):
                    continue

                nf = n // subframe_n
                if nf < 3:
                    continue
                blocks = seg[: nf * subframe_n].reshape(nf, subframe_n)
                f_rms = np.sqrt(np.mean(blocks * blocks, axis=1, dtype=np.float64))
                cv = float(np.std(f_rms) / max(float(np.mean(f_rms)), _EPS))
                if cv > 0.42:
                    continue

                zcr = float(np.mean(np.abs(np.diff(np.signbit(seg).astype(np.int8)))))
                if zcr > 0.085:
                    continue

                low_hi_db, flatness = _spectral_voice_metrics(seg, sr)
                if low_hi_db < 16.0 or flatness > 0.015:
                    continue

                f0_ac = _f0_autocorr_peak(seg, sr)
                if f0_ac < 0.65:
                    continue

                score = round(
                    min(
                        1.0,
                        max(
                            0.0,
                            0.50 * f0_ac
                            + 0.30 * (1.0 - min(1.0, cv))
                            + 0.20 * min(1.0, low_hi_db / 30.0),
                        ),
                    ),
                    3,
                )
                detected.append(VoicedHesitationSpan(ins_s, ins_e, score))
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"Malformed WAV {audio_path}: {exc}") from exc

    return tuple(detected)


_PROSODY_LAUGHTER_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "هاها",
        "هاهاها",
        "هاهاهاها",
        "هەهە",
        "هەهەهە",
        "هههه",
        "ههههه",
        "haha",
        "hahaha",
        "hehe",
        "hehehe",
        "lol",
    }
)


@dataclass(frozen=True, slots=True)
class ProsodyHighlightPeak:
    """Rhapsody (arXiv:2505.19429) multimodal prosody highlight window in source ms."""

    start_ms: int
    end_ms: int
    energy_z: float
    pitch_var_z: float
    speech_rate_z: float
    laughter_score: float
    composite_score: float
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"Invalid ProsodyHighlightPeak [{self.start_ms}, {self.end_ms})")


def _sigmoid_clamped(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-10.0, min(10.0, z))))


def _batch_f0_autocorr_hz(blocks: Any, sr: float) -> Any:
    """Estimate fundamental frequency (75..350 Hz) per row via batched FFT autocorrelation."""
    import numpy as np

    n_rows, length = int(blocks.shape[0]), int(blocks.shape[1])
    out = np.zeros(n_rows, dtype=np.float64)
    if n_rows == 0 or length < 64 or sr <= 0.0:
        return out

    lag_lo = max(1, int(sr // 350.0))
    lag_hi = min(length // 2, int(math.ceil(sr / 75.0)) + 1)
    if lag_hi <= lag_lo:
        return out

    centered = blocks.astype(np.float64) - np.mean(blocks, axis=1, keepdims=True, dtype=np.float64)
    energies = np.asarray(np.sum(centered * centered, axis=1, dtype=np.float64), dtype=np.float64)
    valid_e = energies > 1e-8
    if not bool(np.any(valid_e)):
        return out

    sub = centered[valid_e]
    sub_e = energies[valid_e]
    n_fft = 1 << (2 * length - 1).bit_length()
    spec = np.fft.rfft(sub, n=n_fft, axis=1)
    ac = np.fft.irfft(spec * np.conj(spec), n=n_fft, axis=1)
    band = ac[:, lag_lo:lag_hi]
    best_rel = np.argmax(band, axis=1)
    peak_ac = band[np.arange(sub.shape[0]), best_rel]
    norm_peak = peak_ac / np.maximum(sub_e, 1e-12)
    voiced_mask = norm_peak >= 0.40
    f0_vals = np.zeros(sub.shape[0], dtype=np.float64)
    if bool(np.any(voiced_mask)):
        best_lags = (lag_lo + best_rel[voiced_mask]).astype(np.float64)
        f0_vals[voiced_mask] = sr / best_lags
    out[valid_e] = f0_vals
    return out


def _window_laughter_modulation_score(env_rms: Any) -> float:
    """Estimate rhythmic laughter / vocal-burst modulation in [0.0, 1.0] from 50 ms RMS frames."""
    n = int(env_rms.size)
    if n < 5:
        return 0.0
    act_thresh = 10.0 ** (-32.0 / 20.0)
    peak_rms = float(env_rms.max())
    if peak_rms < act_thresh:
        return 0.0

    ordered = sorted(float(v) for v in env_rms)
    med_rms = max(_EPS, ordered[n // 2])
    p25_rms = max(_EPS, ordered[n // 4])
    deep_valley = 10.0 ** (-40.0 / 20.0)
    baseline = p25_rms if p25_rms < deep_valley else med_rms
    mod_ratio = peak_rms / baseline
    if mod_ratio < 1.55:
        return 0.0

    vals = [float(v) for v in env_rms]
    thresh = max(act_thresh, baseline * 1.45)
    peaks: list[int] = []
    for idx in range(1, n - 1):
        v = vals[idx]
        if v >= thresh and v >= vals[idx - 1] and v >= vals[idx + 1]:
            if not peaks:
                peaks.append(idx)
            elif idx - peaks[-1] >= 2:
                valley = min(vals[peaks[-1] : idx + 1])
                if min(vals[peaks[-1]], v) / max(_EPS, valley) >= 1.45:
                    peaks.append(idx)
    if len(peaks) < 2:
        return 0.0
    return round(min(1.0, 0.30 + 0.14 * len(peaks) + 0.06 * min(5.0, mod_ratio - 1.0)), 4)


def extract_prosody_highlight_peaks(
    wav_path: Path,
    words: Sequence[Word] = (),
    *,
    window_ms: int = 5000,
    step_ms: int = 2500,
    top_k: int = 24,
) -> tuple[ProsodyHighlightPeak, ...]:
    """Extract Rhapsody-style multimodal prosody highlight peaks using pure NumPy + ``wave``.

    Combines episode-normalized RMS energy, voiced autocorrelation F0 semitone variance,
    word-rate acceleration (when ``words`` is provided), and rhythmic laughter/burst modulation.
    Streams the PCM WAV in bounded chunks so multi-hour podcasts stay O(1) in audio RAM.
    Returned sorted by ``composite_score`` descending (tie-broken by ``start_ms`` ascending).
    """
    import numpy as np

    if isinstance(window_ms, bool) or window_ms <= 0:
        raise ValueError(f"window_ms must be a positive integer, got {window_ms!r}")
    if isinstance(step_ms, bool) or step_ms <= 0:
        raise ValueError(f"step_ms must be a positive integer, got {step_ms!r}")
    if isinstance(top_k, bool) or top_k < 0:
        raise ValueError(f"top_k must be a non-negative integer, got {top_k!r}")

    sub_ms = 50
    voiced_rms_floor = 10.0 ** (-38.0 / 20.0)
    sub_rms_chunks: list[Any] = []
    sub_f0_chunks: list[Any] = []

    try:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            total_frames = wf.getnframes()
            if sr <= 0:
                raise ValueError(f"Invalid WAV sample rate: {sr}")
            if n_channels < 1:
                raise ValueError(f"Invalid WAV channel count: {n_channels}")
            if sampwidth not in (1, 2, 3, 4):
                raise ValueError(f"Unsupported PCM WAV sample width: {sampwidth} bytes")
            if total_frames <= 0 or top_k == 0:
                return ()

            total_dur_ms = max(1, int(round(total_frames * 1000.0 / sr)))
            sub_n = max(1, int(round(sr * sub_ms / 1000.0)))
            decim = max(1, sr // 16_000)
            eff_sr = float(sr) / float(decim)
            chunk_subs = 200  # 10 s bounded streaming chunk
            chunk_frames = sub_n * chunk_subs

            while True:
                raw_bytes = wf.readframes(chunk_frames)
                if not raw_bytes:
                    break
                dec = _decode_pcm_mono_float32(
                    raw_bytes, n_channels=n_channels, sampwidth=sampwidth
                )
                n_read = int(dec.size)
                if n_read == 0:
                    break
                n_full = n_read // sub_n
                if n_full > 0:
                    blocks = dec[: n_full * sub_n].reshape(n_full, sub_n)
                    rms_arr = np.sqrt(np.mean(blocks * blocks, axis=1, dtype=np.float64))
                    f0_arr = np.zeros(n_full, dtype=np.float64)
                    active_mask = rms_arr >= voiced_rms_floor
                    if bool(np.any(active_mask)):
                        active_blocks = blocks[active_mask, ::decim]
                        f0_arr[active_mask] = _batch_f0_autocorr_hz(active_blocks, eff_sr)
                    sub_rms_chunks.append(rms_arr)
                    sub_f0_chunks.append(f0_arr)
                elif not sub_rms_chunks:
                    # Preserve ultra-short (< 50 ms) clips as a single subframe.
                    rms_val = float(np.sqrt(np.mean(dec * dec, dtype=np.float64)))
                    sub_rms_chunks.append(np.asarray([rms_val], dtype=np.float64))
                    sub_f0_chunks.append(np.asarray([0.0], dtype=np.float64))
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"Malformed WAV {wav_path}: {exc}") from exc

    if not sub_rms_chunks:
        return ()

    sub_rms = np.concatenate(sub_rms_chunks)
    sub_f0 = np.concatenate(sub_f0_chunks)
    n_subs = int(sub_rms.size)

    win_subs = max(1, int(round(window_ms / sub_ms)))
    step_subs = max(1, int(round(step_ms / sub_ms)))
    min_tail_subs = max(1, win_subs // 4)

    word_mids: list[int] = []
    laugh_word_mids: list[int] = []
    if words:
        for w in words:
            mid = (w.start_ms + w.end_ms) // 2
            word_mids.append(mid)
            clean_tok = w.w.strip(_HESITATION_STRIP_CHARS).lower()
            if clean_tok in _PROSODY_LAUGHTER_TOKENS:
                laugh_word_mids.append(mid)
        word_mids.sort()
        laugh_word_mids.sort()

    raw_windows: list[tuple[int, int, float, float, float, float]] = []
    pos = 0
    while pos < n_subs:
        end_sub = min(n_subs, pos + win_subs)
        if raw_windows and (end_sub - pos) < min_tail_subs:
            break
        s_ms = int(round(pos * sub_n * 1000.0 / sr))
        e_ms = min(total_dur_ms, int(round(end_sub * sub_n * 1000.0 / sr)))
        if e_ms <= s_ms:
            if end_sub >= n_subs:
                break
            pos += step_subs
            continue
        rms_slice = sub_rms[pos:end_sub]
        f0_slice = sub_f0[pos:end_sub]
        win_rms = float(np.sqrt(np.mean(rms_slice * rms_slice, dtype=np.float64)))

        voiced_f0 = f0_slice[f0_slice > 0.0]
        if int(voiced_f0.size) >= 3:
            semitones = 12.0 * np.log2(voiced_f0 / 100.0)
            pitch_var = float(np.std(semitones, dtype=np.float64))
        else:
            pitch_var = 0.0

        dur_s = max(0.1, (e_ms - s_ms) / 1000.0)
        if word_mids:
            lo_w = bisect.bisect_left(word_mids, s_ms)
            hi_w = bisect.bisect_right(word_mids, e_ms)
            wps = (hi_w - lo_w) / dur_s
        else:
            wps = 0.0

        laugh_score = _window_laughter_modulation_score(rms_slice)
        if laugh_word_mids:
            lo_l = bisect.bisect_left(laugh_word_mids, s_ms)
            hi_l = bisect.bisect_right(laugh_word_mids, e_ms)
            if hi_l > lo_l:
                laugh_score = max(laugh_score, 0.75)

        raw_windows.append((s_ms, e_ms, win_rms, pitch_var, wps, laugh_score))
        if end_sub >= n_subs:
            break
        pos += step_subs

    if not raw_windows:
        return ()

    rms_vec = np.asarray([row[2] for row in raw_windows], dtype=np.float64)
    pvar_vec = np.asarray([row[3] for row in raw_windows], dtype=np.float64)
    wps_vec = np.asarray([row[4] for row in raw_windows], dtype=np.float64)

    mean_rms, std_rms = float(np.mean(rms_vec)), float(np.std(rms_vec))
    mean_pvar, std_pvar = float(np.mean(pvar_vec)), float(np.std(pvar_vec))
    mean_wps, std_wps = float(np.mean(wps_vec)), float(np.std(wps_vec))
    has_words = bool(word_mids)

    candidates: list[ProsodyHighlightPeak] = []
    for s_ms, e_ms, w_rms, w_pvar, w_wps, w_laugh in raw_windows:
        if w_rms < 1e-4 and w_wps <= 0.0 and w_laugh <= 0.0:
            continue
        ez = (w_rms - mean_rms) / std_rms if std_rms > 1e-9 else 0.0
        pz = (w_pvar - mean_pvar) / std_pvar if std_pvar > 1e-9 else 0.0
        rz = (w_wps - mean_wps) / std_wps if (has_words and std_wps > 1e-9) else 0.0

        e_sig = _sigmoid_clamped(ez)
        p_sig = _sigmoid_clamped(pz)
        r_sig = _sigmoid_clamped(rz)
        if has_words:
            comp = 0.35 * e_sig + 0.30 * p_sig + 0.20 * r_sig + 0.15 * w_laugh
        else:
            comp = 0.45 * e_sig + 0.35 * p_sig + 0.20 * w_laugh
        comp = round(max(0.0, min(1.0, comp)), 4)

        tags_list: list[str] = []
        if ez >= HIGH_ENERGY_Z_THRESHOLD:
            tags_list.append("high-energy")
        if pz >= 1.0:
            tags_list.append("pitch-surge")
        if rz >= 1.0:
            tags_list.append("fast-delivery")
        if w_laugh >= 0.45:
            tags_list.append("laughter-burst")
        if not tags_list and comp >= 0.55:
            tags_list.append("prosody-peak")

        candidates.append(
            ProsodyHighlightPeak(
                start_ms=s_ms,
                end_ms=e_ms,
                energy_z=round(ez, 4),
                pitch_var_z=round(pz, 4),
                speech_rate_z=round(rz, 4),
                laughter_score=round(w_laugh, 4),
                composite_score=comp,
                tags=tuple(tags_list),
            )
        )

    candidates.sort(key=lambda p: (-p.composite_score, p.start_ms))
    selected: list[ProsodyHighlightPeak] = []
    for peak in candidates:
        if len(selected) >= top_k:
            break
        peak_dur = peak.end_ms - peak.start_ms
        if any(
            _span_overlap_ms(peak.start_ms, peak.end_ms, kept.start_ms, kept.end_ms)
            > 0.50 * min(peak_dur, kept.end_ms - kept.start_ms)
            for kept in selected
        ):
            continue
        selected.append(peak)
    return tuple(selected)
