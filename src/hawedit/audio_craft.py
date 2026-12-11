"""HawEdit vNext Section 3E Audio Craft & Ballium Guarded Cut Picker.

Pure Python + NumPy broadcast audio finishing primitives (zero new pip dependencies,
zero model weights, strict fail-stop):

1. Ballium's frozen Guarded Cut Picker (``snap_cut_guarded``): restricts feasible
   cut timestamps to endpoints within ``rms_cap_ratio`` (default ``1.10x``) of the
   quietest local RMS on HawEdit's grid, then minimizes ``local_rms + abs(pre_cut_sample)``.
2. Multichannel / stereo same-room splice solver (``solve_audio_splice``): evaluates
   10-80 ms edit handles with a single common sample delay across all channels (zero
   stereo phase skew), minimizing weighted boundary jump energy, FFT log-magnitude
   spectral-envelope distance, and noise-floor discontinuity subject to protected spans.
3. Local room-tone extractor, equal-power crossfade blender, and ITU-R BS.1770-5 4x
   polyphase windowed-sinc decoded true-peak guard (``extract_local_room_tone``,
   ``blend_audio_splice``, ``measure_true_peak_dbfs``).
4. Opt-in weight-free multichannel NARA-WPE dereverberation (``wpe_dereverb_numpy``).
5. Deterministic beat-aligned music-stem automation planner with strict
   speech-intelligibility floor (``plan_stem_beat_breakpoints``).
"""

from __future__ import annotations

import math
import subprocess
import tempfile
import time
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import ArrayLike, NDArray

__all__ = [
    "DEFAULT_GUARDED_RMS_CAP_RATIO",
    "DEFAULT_MAX_HANDLE_MS",
    "DEFAULT_MIN_HANDLE_MS",
    "DEFAULT_SPEECH_INTELLIGIBILITY_MARGIN_DB",
    "DEFAULT_TRUE_PEAK_CEILING_DBFS",
    "AudioCraftError",
    "CutPickerMode",
    "CutSnapResult",
    "GainGuardScope",
    "NarrativeBeat",
    "NarrativeBeatKind",
    "RoomToneSample",
    "SpeechRescueMode",
    "SpeechRescueReport",
    "SpliceBlendResult",
    "SpliceSolution",
    "StemAutomationPlan",
    "StemGainBreakpoint",
    "TruePeakPolicy",
    "WpeDereverbResult",
    "apply_adaptive_speech_rescue",
    "assemble_seamless_dialogue_wav",
    "blend_audio_splice",
    "extract_local_room_tone",
    "measure_true_peak_dbfs",
    "plan_stem_beat_breakpoints",
    "snap_cut_guarded",
    "solve_audio_splice",
    "wpe_dereverb_numpy",
]

CutPickerMode = Literal["stock", "guarded", "unrestricted"]
GainGuardScope = Literal["none", "local", "uniform"]
NarrativeBeatKind = Literal["hook", "setup", "escalation", "payoff", "laugh"]
TruePeakPolicy = Literal["gain_guard", "refuse"]
SpeechRescueMode = Literal["off", "auto", "wpe", "gtcrn"]
SpeechRescueAction = Literal[
    "bypass_off", "bypass_clean", "bypass_no_gtcrn", "wpe", "gtcrn", "wpe+gtcrn"
]

DEFAULT_GUARDED_RMS_CAP_RATIO: Final[float] = 1.10
DEFAULT_MIN_HANDLE_MS: Final[float] = 10.0
DEFAULT_MAX_HANDLE_MS: Final[float] = 80.0
DEFAULT_TRUE_PEAK_CEILING_DBFS: Final[float] = -1.0
DEFAULT_SPEECH_INTELLIGIBILITY_MARGIN_DB: Final[float] = 18.0
DEFAULT_SNR_BYPASS_DB: Final[float] = 22.0
DEFAULT_REVERB_TAIL_THRESHOLD: Final[float] = 0.06

_VALID_CUT_MODES: Final[frozenset[str]] = frozenset({"stock", "guarded", "unrestricted"})
_VALID_BEAT_KINDS: Final[frozenset[str]] = frozenset(
    {"hook", "setup", "escalation", "payoff", "laugh"}
)
_VALID_TRUE_PEAK_POLICIES: Final[frozenset[str]] = frozenset({"gain_guard", "refuse"})
_VALID_SPEECH_RESCUE_MODES: Final[frozenset[str]] = frozenset({"off", "auto", "wpe", "gtcrn"})

# Beat-aligned music-stem target gain curves (dB relative to dialogue reference)
# for active-speech beats vs non-speech / breathing moments.
_BEAT_SPEECH_GAIN_DB: Final[dict[NarrativeBeatKind, float]] = {
    "hook": -19.5,
    "setup": -24.0,
    "escalation": -21.0,
    "payoff": -18.5,
    "laugh": -19.0,
}
_BEAT_OPEN_GAIN_DB: Final[dict[NarrativeBeatKind, float]] = {
    "hook": -14.0,
    "setup": -19.0,
    "escalation": -15.5,
    "payoff": -13.0,
    "laugh": -15.0,
}


class AudioCraftError(RuntimeError):
    """Strict fail-stop error raised when an audio craft operation cannot be satisfied safely."""


@dataclass(frozen=True, slots=True)
class CutSnapResult:
    """Measured cut-snapping outcome from ``snap_cut_guarded``."""

    snapped_ms: int
    local_rms: float
    min_local_rms: float
    pre_cut_abs: float
    rms_ratio: float
    mode: CutPickerMode
    candidate_count: int
    feasible_count: int


@dataclass(frozen=True, slots=True)
class SpliceSolution:
    """Solved multichannel splice parameters or explicit refusal with wider-handle advice."""

    refused: bool
    left_cut_ms: float
    right_cut_ms: float
    handle_ms: float
    common_delay_samples: int
    per_channel_delays: tuple[int, ...]
    channels: int
    total_cost: float
    boundary_jump_energy: float
    spectral_envelope_distance: float
    noise_floor_discontinuity_db: float
    candidates_evaluated: int
    candidates_rejected_protected: int
    refusal_reason: str | None = None
    recommended_handle_ms: float | None = None


@dataclass(frozen=True, slots=True)
class RoomToneSample:
    """Verified room-tone PCM extracted from a quiet local interval (never fabricated)."""

    pcm: NDArray[np.float64]
    sample_rate: int
    source_interval_ms: tuple[float, float]
    rms_dbfs: float
    channels: int
    was_tiled: bool


@dataclass(frozen=True, slots=True)
class SpliceBlendResult:
    """Equal-power blended splice output with ITU-R BS.1770-5 decoded true-peak telemetry."""

    pcm: NDArray[np.float64]
    sample_rate: int
    channels: int
    handle_ms: float
    bridge_gap_ms: float
    room_tone_used: bool
    raw_true_peak_dbfs: float
    final_true_peak_dbfs: float
    true_peak_ceiling_dbfs: float
    gain_guard_applied: bool
    applied_gain_db: float
    gain_guard_scope: GainGuardScope = "none"


@dataclass(frozen=True, slots=True)
class WpeDereverbResult:
    """Output of pure-NumPy multichannel NARA-WPE dereverberation with measured CPU RTF."""

    pcm: NDArray[np.float64]
    sample_rate: int
    channels: int
    taps: int
    delay: int
    iterations: int
    wall_s: float
    audio_s: float
    rtf: float


@dataclass(frozen=True, slots=True)
class SpeechRescueReport:
    """Telemetry record from ``apply_adaptive_speech_rescue``."""

    mode_requested: SpeechRescueMode
    action_taken: SpeechRescueAction
    estimated_snr_db: float
    reverb_tail_ratio: float
    bypassed: bool
    wpe_applied: bool
    gtcrn_applied: bool
    wall_s: float
    sample_rate: int
    channels: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode_requested": self.mode_requested,
            "action_taken": self.action_taken,
            "estimated_snr_db": round(self.estimated_snr_db, 2),
            "reverb_tail_ratio": round(self.reverb_tail_ratio, 4),
            "bypassed": self.bypassed,
            "wpe_applied": self.wpe_applied,
            "gtcrn_applied": self.gtcrn_applied,
            "wall_s": round(self.wall_s, 4),
            "sample_rate": self.sample_rate,
            "channels": self.channels,
        }


@dataclass(frozen=True, slots=True)
class NarrativeBeat:
    """Verified narrative beat driving music-stem gain automation."""

    kind: NarrativeBeatKind
    start_ms: int
    end_ms: int
    intensity: float = 1.0
    speech_active: bool = True

    def __post_init__(self) -> None:
        if self.kind not in _VALID_BEAT_KINDS:
            raise AudioCraftError(f"Unsupported narrative beat kind: {self.kind!r}")
        if isinstance(self.start_ms, bool) or not isinstance(self.start_ms, int):
            raise AudioCraftError(
                f"NarrativeBeat.start_ms must be an int (not bool), got {self.start_ms!r}"
            )
        if isinstance(self.end_ms, bool) or not isinstance(self.end_ms, int):
            raise AudioCraftError(
                f"NarrativeBeat.end_ms must be an int (not bool), got {self.end_ms!r}"
            )
        if isinstance(self.intensity, bool) or not isinstance(self.intensity, int | float):
            raise AudioCraftError(
                f"NarrativeBeat.intensity must be numeric (not bool), got {self.intensity!r}"
            )
        if type(self.speech_active) is not bool:
            raise AudioCraftError(
                f"NarrativeBeat.speech_active must be bool, got {type(self.speech_active).__name__}"
            )
        if self.start_ms < 0:
            raise AudioCraftError(f"NarrativeBeat.start_ms must be >= 0, got {self.start_ms}")
        if self.end_ms <= self.start_ms:
            raise AudioCraftError(
                f"NarrativeBeat.end_ms ({self.end_ms}) must exceed start_ms ({self.start_ms})"
            )
        if not math.isfinite(self.intensity) or not (0.0 <= self.intensity <= 1.0):
            raise AudioCraftError(
                f"NarrativeBeat.intensity must be finite in [0.0, 1.0], got {self.intensity!r}"
            )


@dataclass(frozen=True, slots=True)
class StemGainBreakpoint:
    """One deterministic ``(at_ms, gain_db)`` music-stem automation point."""

    at_ms: int
    gain_db: float
    beat_kind: NarrativeBeatKind | Literal["floor", "transition"]
    reason: str

    def as_tuple(self) -> tuple[int, float]:
        """Return the ``(at_ms, gain_db)`` pair."""
        return (self.at_ms, self.gain_db)


@dataclass(frozen=True, slots=True)
class StemAutomationPlan:
    """Deterministic beat-aligned stem automation curve respecting speech intelligibility."""

    duration_ms: int
    breakpoints: tuple[StemGainBreakpoint, ...]
    speech_bed_ceiling_db: float
    min_gain_db: float
    max_gain_db: float
    speech_intelligibility_margin_db: float

    @property
    def pairs(self) -> tuple[tuple[int, float], ...]:
        """Return all automation breakpoints as ``((at_ms, gain_db), ...)``."""
        return tuple((bp.at_ms, bp.gain_db) for bp in self.breakpoints)


@dataclass(frozen=True, slots=True)
class _CutCandidate:
    t_ms: int
    rms: float
    pre_cut_abs: float


def snap_cut_guarded(
    samples: Sequence[int | float] | NDArray[Any],
    sample_rate: int,
    target_ms: int,
    *,
    min_ms: int | None = None,
    max_ms: int | None = None,
    search_radius_ms: int | None = None,
    window_ms: int = 40,
    rms_window_ms: int = 10,
    step_ms: int = 5,
    mode: CutPickerMode = "guarded",
    rms_cap_ratio: float = DEFAULT_GUARDED_RMS_CAP_RATIO,
) -> CutSnapResult:
    """Snap a cut timestamp using Ballium's frozen Guarded Cut Picker or ablations.

    Evaluates every candidate offset on HawEdit's exact RMS-valley grid
    (``lo = max(min_ms, target_ms - radius)`` to ``hi = min(max_ms, target_ms + radius)``
    with step ``step_ms`` and local RMS window ``rms_window_ms``):

    - ``mode="stock"``: reproduces ``story_editor.snap_cut_to_rms_valley`` bit-for-bit.
    - ``mode="guarded"``: restricts feasible candidates to endpoints with
      ``local_rms <= rms_cap_ratio * min_local_rms`` (default ``1.10``), then minimizes
      ``local_rms + abs(pre_cut_sample)``.
    - ``mode="unrestricted"``: minimizes ``local_rms + abs(pre_cut_sample)`` without the
      ``rms_cap_ratio`` envelope (for ablation experiments).

    Note on radius arguments: callers may pass ``search_radius_ms`` (matching
    ``snap_cut_to_rms_valley``) or ``window_ms`` (default ``40`` ms) when ``search_radius_ms``
    is omitted; ``rms_window_ms`` controls the local RMS integration window (default ``10`` ms).
    """
    if mode not in _VALID_CUT_MODES:
        raise AudioCraftError(f"Unsupported cut picker mode: {mode!r}")
    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if rms_window_ms <= 0:
        raise AudioCraftError(f"rms_window_ms must be positive, got {rms_window_ms}")
    if step_ms <= 0:
        raise AudioCraftError(f"step_ms must be positive, got {step_ms}")
    if not math.isfinite(rms_cap_ratio) or rms_cap_ratio < 1.0:
        raise AudioCraftError(f"rms_cap_ratio must be finite and >= 1.0, got {rms_cap_ratio!r}")

    effective_radius = window_ms if search_radius_ms is None else search_radius_ms
    if effective_radius < 0:
        raise AudioCraftError(f"search_radius_ms must be >= 0, got {effective_radius}")

    ndim = getattr(samples, "ndim", 1)
    if ndim != 1:
        raise AudioCraftError(f"snap_cut_guarded expects 1-D mono PCM samples, got ndim={ndim}")

    total_n = len(samples)
    if total_n == 0:
        raise AudioCraftError("snap_cut_guarded requires non-empty PCM samples")

    duration_ms = (total_n * 1000) // sample_rate
    if min_ms is not None and (
        isinstance(min_ms, bool) or not isinstance(min_ms, int) or min_ms < 0
    ):
        raise AudioCraftError(f"min_ms must be an int >= 0, got {min_ms!r}")
    if max_ms is not None and (
        isinstance(max_ms, bool) or not isinstance(max_ms, int) or max_ms < 0
    ):
        raise AudioCraftError(f"max_ms must be an int >= 0, got {max_ms!r}")
    eff_min = 0 if min_ms is None else min_ms
    eff_max = duration_ms if max_ms is None else max_ms
    if eff_min > eff_max:
        raise AudioCraftError(f"min_ms ({eff_min}) must not exceed max_ms ({eff_max})")

    lo = max(eff_min, target_ms - effective_radius)
    hi = min(eff_max, target_ms + effective_radius)
    win_n = max(1, (sample_rate * rms_window_ms) // 1000)

    grid_times: list[int] = []
    if hi < lo:
        grid_times.append(max(eff_min, min(eff_max, target_ms)))
    else:
        t = lo
        while t <= hi:
            grid_times.append(t)
            t += step_ms

    candidates: list[_CutCandidate] = []
    for t in grid_times:
        center = (t * sample_rate) // 1000
        i0 = max(0, center - win_n // 2)
        i1 = min(total_n, i0 + win_n)
        if i1 <= i0:
            continue
        sq = 0.0
        for raw_val in samples[i0:i1]:
            fv = float(raw_val)
            if not math.isfinite(fv):
                raise AudioCraftError(f"Non-finite sample encountered near {t} ms")
            sq += fv * fv
            if not math.isfinite(sq):
                raise AudioCraftError(f"Local RMS squared sum overflowed near {t} ms")
        rms = math.sqrt(sq / (i1 - i0))
        if not math.isfinite(rms):
            raise AudioCraftError(f"Local RMS overflowed near {t} ms")
        pre_idx = 0 if center <= 0 else min(center - 1, total_n - 1)
        pre_val = float(samples[pre_idx])
        if not math.isfinite(pre_val):
            raise AudioCraftError(f"Non-finite pre-cut sample encountered at index {pre_idx}")
        candidates.append(_CutCandidate(t_ms=t, rms=rms, pre_cut_abs=abs(pre_val)))

    if not candidates:
        raise AudioCraftError(
            f"No valid audio samples overlapped search grid [{lo}, {hi}] ms "
            f"(buffer length {total_n} samples at {sample_rate} Hz)"
        )

    min_local_rms = min(c.rms for c in candidates)

    if mode == "stock":
        best = candidates[0]
        for cand in candidates[1:]:
            if cand.rms < best.rms - 1e-6 or (
                abs(cand.rms - best.rms) <= 1e-6
                and abs(cand.t_ms - target_ms) < abs(best.t_ms - target_ms)
            ):
                best = cand
        feasible_count = len(candidates)
    else:
        if mode == "guarded":
            cap = rms_cap_ratio * min_local_rms
            feasible = [c for c in candidates if c.rms <= cap]
        else:
            feasible = candidates
        feasible_count = len(feasible)
        best = feasible[0]
        best_score = best.rms + best.pre_cut_abs
        for cand in feasible[1:]:
            score = cand.rms + cand.pre_cut_abs
            if score < best_score - 1e-9:
                best = cand
                best_score = score
            elif abs(score - best_score) <= 1e-9:
                cand_dist = abs(cand.t_ms - target_ms)
                best_dist = abs(best.t_ms - target_ms)
                if (cand_dist, cand.rms, cand.t_ms) < (best_dist, best.rms, best.t_ms):
                    best = cand
                    best_score = score

    if min_local_rms <= 1e-12:
        rms_ratio = 1.0 if best.rms <= 1e-12 else (best.rms / 1e-12)
    else:
        rms_ratio = best.rms / min_local_rms
    if not math.isfinite(rms_ratio):
        raise AudioCraftError(f"Non-finite rms_ratio computed ({rms_ratio!r})")

    return CutSnapResult(
        snapped_ms=best.t_ms,
        local_rms=best.rms,
        min_local_rms=min_local_rms,
        pre_cut_abs=best.pre_cut_abs,
        rms_ratio=rms_ratio,
        mode=mode,
        candidate_count=len(candidates),
        feasible_count=feasible_count,
    )


def _handle_samples(handle_ms: float, sample_rate: int) -> int:
    """Shared handle sample floor between ``solve_audio_splice`` and ``blend_audio_splice``."""
    return max(4, int(round(handle_ms * sample_rate / 1000.0)))


def _round_gain_clamped(gain_db: float, *, low: float, high: float) -> float:
    """Round gain to 3 decimals without ever exceeding ``high`` or dropping below ``low``."""
    clamped = max(low, min(high, gain_db))
    rounded = round(clamped, 3)
    if rounded > high:
        rounded = math.floor(high * 1_000.0) / 1_000.0
        if rounded > high:
            rounded = math.nextafter(high, -math.inf)
    if rounded < low:
        rounded = math.ceil(low * 1_000.0) / 1_000.0
        if rounded < low or rounded > high:
            rounded = clamped
    return rounded


def _as_pcm_2d(pcm: ArrayLike, *, name: str) -> tuple[NDArray[np.float64], bool]:
    """Validate and normalize mono ``(N,)`` or multichannel ``(N, C)`` PCM to float64."""
    import numpy as np

    arr = np.asarray(pcm)
    if arr.ndim not in (1, 2):
        raise AudioCraftError(f"{name} must be 1-D (N,) or 2-D (N, C), got shape {arr.shape}")
    if arr.size == 0 or arr.shape[0] == 0:
        raise AudioCraftError(f"{name} must be non-empty")
    if arr.ndim == 2 and arr.shape[1] < 1:
        raise AudioCraftError(f"{name} must have at least 1 channel, got shape {arr.shape}")

    if np.issubdtype(arr.dtype, np.integer):
        info = np.iinfo(arr.dtype)
        scale = float(max(abs(info.min), abs(info.max)))
        if info.min < 0 and abs(info.min) > info.max:
            scale = float(abs(info.min))
        out: NDArray[np.float64] = (arr.astype(np.float64) / scale).astype(np.float64, copy=False)
    elif np.issubdtype(arr.dtype, np.floating):
        out = arr.astype(np.float64, copy=False)
    else:
        raise AudioCraftError(f"{name} must have numeric integer or float dtype, got {arr.dtype}")

    if not bool(np.all(np.isfinite(out))):
        raise AudioCraftError(f"{name} contains non-finite (NaN/Inf) samples")

    was_1d = out.ndim == 1
    if was_1d:
        out = out[:, np.newaxis]
    return out, was_1d


def _validate_spans(
    spans: Sequence[tuple[float, float]], *, name: str
) -> tuple[tuple[float, float], ...]:
    out: list[tuple[float, float]] = []
    for idx, span in enumerate(spans):
        if len(span) != 2:
            raise AudioCraftError(f"{name}[{idx}] must be a (start_ms, end_ms) pair")
        s, e = float(span[0]), float(span[1])
        if not (math.isfinite(s) and math.isfinite(e)) or s < 0.0 or e <= s:
            raise AudioCraftError(f"{name}[{idx}] has invalid bounds ({s}, {e})")
        out.append((s, e))
    return tuple(out)


def _overlaps_any(start_ms: float, end_ms: float, spans: Sequence[tuple[float, float]]) -> bool:
    return any(start_ms < sp_e and end_ms > sp_s for sp_s, sp_e in spans)


def _local_noise_floor_dbfs(window: NDArray[np.float64], sample_rate: int) -> float:
    """Estimate the local noise floor (dBFS) across short subframes of a handle window."""
    import numpy as np

    n = window.shape[0]
    sub_n = max(1, min(n, int(round(sample_rate * 0.005))))
    n_sub = max(1, n // sub_n)
    trimmed = window[: n_sub * sub_n].reshape(n_sub, sub_n, window.shape[1])
    sub_rms = np.sqrt(np.mean(trimmed * trimmed, axis=(1, 2)))
    floor_rms = float(np.percentile(sub_rms, 25.0))
    return 20.0 * math.log10(max(floor_rms, 1e-6))


def _splice_window_costs(
    seg_l: NDArray[np.float64],
    seg_r: NDArray[np.float64],
    sample_rate: int,
    hann: NDArray[np.float64],
) -> tuple[float, float, float]:
    """Compute (boundary_jump_energy, spectral_envelope_distance, noise_floor_discontinuity_db)."""
    import numpy as np

    n = seg_l.shape[0]
    mid = n // 2
    prev_idx = max(0, mid - 1)
    diff_edge = seg_r[mid] - seg_l[prev_idx]
    direct_jump = float(np.mean(diff_edge * diff_edge))
    overlap_diff = seg_r - seg_l
    overlap_energy = float(np.mean(overlap_diff * overlap_diff))
    boundary_jump_energy = 0.5 * direct_jump + 0.5 * overlap_energy

    spec_l = np.fft.rfft(seg_l * hann[:, np.newaxis], axis=0)
    spec_r = np.fft.rfft(seg_r * hann[:, np.newaxis], axis=0)
    log_l = np.log10(np.abs(spec_l) + 1e-7)
    log_r = np.log10(np.abs(spec_r) + 1e-7)
    spectral_dist = float(np.sqrt(np.mean((log_l - log_r) ** 2)))

    nf_l = _local_noise_floor_dbfs(seg_l, sample_rate)
    nf_r = _local_noise_floor_dbfs(seg_r, sample_rate)
    nf_diff_db = abs(nf_l - nf_r)
    return boundary_jump_energy, spectral_dist, nf_diff_db


def _clearance_recommendation_ms(
    nominal_ms: float,
    spans: Sequence[tuple[float, float]],
    min_handle_ms: float,
    max_handle_ms: float,
) -> float:
    best_clear = max_handle_ms * 2.0
    blocking = [
        sp
        for sp in spans
        if sp[0] <= nominal_ms + max_handle_ms and sp[1] >= nominal_ms - max_handle_ms
    ]
    if not blocking:
        return best_clear
    # Compute minimum shift past the outer edges of the merged blocking interval around nominal_ms.
    merged_s = min(sp[0] for sp in blocking)
    merged_e = max(sp[1] for sp in blocking)
    clear_left = max(0.0, nominal_ms - merged_s) + 0.5 * min_handle_ms
    clear_right = max(0.0, merged_e - nominal_ms) + 0.5 * min_handle_ms
    needed = min(clear_left, clear_right)
    return max(best_clear, math.ceil(needed + min_handle_ms))


def solve_audio_splice(
    left_pcm: ArrayLike,
    right_pcm: ArrayLike,
    sample_rate: int,
    left_cut_ms: float,
    right_cut_ms: float,
    *,
    min_handle_ms: float = DEFAULT_MIN_HANDLE_MS,
    max_handle_ms: float = DEFAULT_MAX_HANDLE_MS,
    search_step_ms: float = 5.0,
    protected_spans_ms: Sequence[tuple[float, float]] = (),
    protected_left_ms: Sequence[tuple[float, float]] = (),
    protected_right_ms: Sequence[tuple[float, float]] = (),
    jump_weight: float = 1.0,
    spectral_weight: float = 0.5,
    noise_floor_weight: float = 0.5,
    fine_phase_search_ms: float = 2.0,
    raise_on_refusal: bool = False,
) -> SpliceSolution:
    """Solve for a phase-coherent multichannel splice handle without clipping protected spans.

    Enforces a single ``common_delay_samples`` shift across all channels (zero stereo phase
    skew), evaluates handles across ``[min_handle_ms, max_handle_ms]``, and strictly refuses
    (returning ``refused=True`` with ``recommended_handle_ms``, or raising ``AudioCraftError``
    when ``raise_on_refusal=True``) if every feasible candidate clips a protected span.
    """
    import numpy as np

    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if not (math.isfinite(min_handle_ms) and math.isfinite(max_handle_ms)):
        raise AudioCraftError("Handle durations must be finite")
    if min_handle_ms < 1.0 or max_handle_ms < min_handle_ms:
        raise AudioCraftError(
            f"Invalid handle range [{min_handle_ms}, {max_handle_ms}] ms "
            "(require 1.0 <= min_handle_ms <= max_handle_ms)"
        )
    if not math.isfinite(search_step_ms) or search_step_ms <= 0.0:
        raise AudioCraftError(f"search_step_ms must be finite and > 0, got {search_step_ms!r}")
    if not math.isfinite(fine_phase_search_ms) or fine_phase_search_ms < 0.0:
        raise AudioCraftError(
            f"fine_phase_search_ms must be finite and >= 0, got {fine_phase_search_ms!r}"
        )
    for w_name, w_val in (
        ("jump_weight", jump_weight),
        ("spectral_weight", spectral_weight),
        ("noise_floor_weight", noise_floor_weight),
    ):
        if not math.isfinite(w_val) or w_val < 0.0:
            raise AudioCraftError(f"{w_name} must be finite and >= 0, got {w_val!r}")

    left, _ = _as_pcm_2d(left_pcm, name="left_pcm")
    right, _ = _as_pcm_2d(right_pcm, name="right_pcm")
    if left.shape[1] != right.shape[1]:
        raise AudioCraftError(
            f"Channel mismatch between left_pcm ({left.shape[1]}) and right_pcm ({right.shape[1]})"
        )
    channels = left.shape[1]

    left_dur_ms = (left.shape[0] * 1000.0) / sample_rate
    right_dur_ms = (right.shape[0] * 1000.0) / sample_rate
    min_h_samples = _handle_samples(min_handle_ms, sample_rate)
    if left.shape[0] < min_h_samples or right.shape[0] < min_h_samples:
        raise AudioCraftError(
            f"Audio buffer too short for min_handle_ms={min_handle_ms:.1f} ms "
            f"(left={left_dur_ms:.2f} ms, right={right_dur_ms:.2f} ms)"
        )
    if not (math.isfinite(left_cut_ms) and 0.0 <= left_cut_ms <= left_dur_ms):
        raise AudioCraftError(
            f"left_cut_ms ({left_cut_ms}) outside left_pcm duration [0, {left_dur_ms:.2f}] ms"
        )
    if not (math.isfinite(right_cut_ms) and 0.0 <= right_cut_ms <= right_dur_ms):
        raise AudioCraftError(
            f"right_cut_ms ({right_cut_ms}) outside right_pcm duration [0, {right_dur_ms:.2f}] ms"
        )

    shared_prot = _validate_spans(protected_spans_ms, name="protected_spans_ms")
    prot_left = shared_prot + _validate_spans(protected_left_ms, name="protected_left_ms")
    prot_right = shared_prot + _validate_spans(protected_right_ms, name="protected_right_ms")

    # Build handle duration grid spanning [min_handle_ms, max_handle_ms].
    handle_grid: list[float] = []
    h_cur = min_handle_ms
    while h_cur < max_handle_ms - 1e-6:
        handle_grid.append(h_cur)
        h_cur += 10.0
    handle_grid.append(max_handle_ms)

    search_radius_ms = max_handle_ms
    n_steps = max(1, int(math.floor(search_radius_ms / search_step_ms)))
    shifts_ms = [float(k) * search_step_ms for k in range(-n_steps, n_steps + 1)]

    left_idx0 = int(round(left_cut_ms * sample_rate / 1000.0))
    right_idx0 = int(round(right_cut_ms * sample_rate / 1000.0))

    candidates_evaluated = 0
    candidates_rejected_protected = 0

    best_tuple: tuple[float, float, int, int, int, float, float, float, float] | None = None
    # (total_cost, nominal_dist, l_idx, r_idx, h_samples, h_ms, jump_e, spec_d, nf_db)

    for h_ms in handle_grid:
        h_samples = _handle_samples(h_ms, sample_rate)
        half_h = h_samples // 2
        if h_samples > left.shape[0] or h_samples > right.shape[0]:
            continue
        hann = 0.5 - 0.5 * np.cos(
            2.0 * math.pi * np.arange(h_samples, dtype=np.float64) / h_samples
        )

        valid_left: list[tuple[int, float]] = []
        valid_right: list[tuple[int, float]] = []

        for s_ms in shifts_ms:
            l_ms = left_cut_ms + s_ms
            l_idx = int(round(l_ms * sample_rate / 1000.0))
            l0 = l_idx - half_h
            l1 = l0 + h_samples
            if l0 >= 0 and l1 <= left.shape[0]:
                win_l_s = (l0 * 1000.0) / sample_rate
                win_l_e = (l1 * 1000.0) / sample_rate
                if _overlaps_any(win_l_s, win_l_e, prot_left):
                    candidates_rejected_protected += 1
                else:
                    valid_left.append((l_idx, l_ms))

            r_ms = right_cut_ms + s_ms
            r_idx = int(round(r_ms * sample_rate / 1000.0))
            r0 = r_idx - half_h
            r1 = r0 + h_samples
            if r0 >= 0 and r1 <= right.shape[0]:
                win_r_s = (r0 * 1000.0) / sample_rate
                win_r_e = (r1 * 1000.0) / sample_rate
                if _overlaps_any(win_r_s, win_r_e, prot_right):
                    candidates_rejected_protected += 1
                else:
                    valid_right.append((r_idx, r_ms))

        if not valid_left or not valid_right:
            continue

        # Precompute per-side FFT log-mag and noise floors to keep 2-D pairing fast.
        left_cache: list[tuple[int, float, NDArray[np.float64], NDArray[np.float64], float]] = []
        for l_idx, l_ms in valid_left:
            l0 = l_idx - half_h
            seg = left[l0 : l0 + h_samples]
            log_mag = np.log10(np.abs(np.fft.rfft(seg * hann[:, np.newaxis], axis=0)) + 1e-7)
            nf = _local_noise_floor_dbfs(seg, sample_rate)
            left_cache.append((l_idx, l_ms, seg, log_mag, nf))

        right_cache: list[tuple[int, float, NDArray[np.float64], NDArray[np.float64], float]] = []
        for r_idx, r_ms in valid_right:
            r0 = r_idx - half_h
            seg = right[r0 : r0 + h_samples]
            log_mag = np.log10(np.abs(np.fft.rfft(seg * hann[:, np.newaxis], axis=0)) + 1e-7)
            nf = _local_noise_floor_dbfs(seg, sample_rate)
            right_cache.append((r_idx, r_ms, seg, log_mag, nf))

        mid = h_samples // 2
        prev_idx = max(0, mid - 1)
        for l_idx, l_ms, seg_l, log_l, nf_l in left_cache:
            for r_idx, r_ms, seg_r, log_r, nf_r in right_cache:
                candidates_evaluated += 1
                diff_edge = seg_r[mid] - seg_l[prev_idx]
                direct_jump = float(np.mean(diff_edge * diff_edge))
                overlap_diff = seg_r - seg_l
                overlap_energy = float(np.mean(overlap_diff * overlap_diff))
                jump_e = 0.5 * direct_jump + 0.5 * overlap_energy
                spec_d = float(np.sqrt(np.mean((log_l - log_r) ** 2)))
                nf_db = abs(nf_l - nf_r)
                total_cost = (
                    jump_weight * jump_e
                    + spectral_weight * spec_d
                    + noise_floor_weight * (nf_db / 20.0)
                )
                nom_dist = abs(l_ms - left_cut_ms) + abs(r_ms - right_cut_ms)
                if best_tuple is None or (total_cost, nom_dist) < (best_tuple[0], best_tuple[1]):
                    best_tuple = (
                        total_cost,
                        nom_dist,
                        l_idx,
                        r_idx,
                        h_samples,
                        h_ms,
                        jump_e,
                        spec_d,
                        nf_db,
                    )

    if best_tuple is None:
        if candidates_rejected_protected == 0:
            reason = (
                f"No in-bounds splice handle within [{min_handle_ms:.1f}, {max_handle_ms:.1f}] ms "
                f"fit inside buffer boundaries (left_dur={left_dur_ms:.2f} ms, "
                f"right_dur={right_dur_ms:.2f} ms); no protected spans were clipped"
            )
            if raise_on_refusal:
                raise AudioCraftError(reason)
            return SpliceSolution(
                refused=True,
                left_cut_ms=left_cut_ms,
                right_cut_ms=right_cut_ms,
                handle_ms=0.0,
                common_delay_samples=0,
                per_channel_delays=(0,) * channels,
                channels=channels,
                total_cost=math.inf,
                boundary_jump_energy=math.inf,
                spectral_envelope_distance=math.inf,
                noise_floor_discontinuity_db=math.inf,
                candidates_evaluated=candidates_evaluated,
                candidates_rejected_protected=0,
                refusal_reason=reason,
                recommended_handle_ms=None,
            )
        rec_l = _clearance_recommendation_ms(left_cut_ms, prot_left, min_handle_ms, max_handle_ms)
        rec_r = _clearance_recommendation_ms(right_cut_ms, prot_right, min_handle_ms, max_handle_ms)
        recommended_ms = max(rec_l, rec_r)
        reason = (
            f"All splice candidates within [{min_handle_ms:.1f}, {max_handle_ms:.1f}] ms "
            f"handle search clipped protected spans (rejected={candidates_rejected_protected}); "
            f"retry with wider handle >= {recommended_ms:.1f} ms"
        )
        if raise_on_refusal:
            raise AudioCraftError(reason)
        return SpliceSolution(
            refused=True,
            left_cut_ms=left_cut_ms,
            right_cut_ms=right_cut_ms,
            handle_ms=0.0,
            common_delay_samples=0,
            per_channel_delays=(0,) * channels,
            channels=channels,
            total_cost=math.inf,
            boundary_jump_energy=math.inf,
            spectral_envelope_distance=math.inf,
            noise_floor_discontinuity_db=math.inf,
            candidates_evaluated=candidates_evaluated,
            candidates_rejected_protected=candidates_rejected_protected,
            refusal_reason=reason,
            recommended_handle_ms=recommended_ms,
        )

    # Fine 1-sample common-delay phase refinement across all channels simultaneously.
    _, _, best_l_idx, best_r_idx, best_h_samples, best_h_ms, _, _, _ = best_tuple
    fine_radius = int(round(fine_phase_search_ms * sample_rate / 1000.0))
    if fine_radius > 0:
        half_h = best_h_samples // 2
        hann = 0.5 - 0.5 * np.cos(
            2.0 * math.pi * np.arange(best_h_samples, dtype=np.float64) / best_h_samples
        )
        l0 = best_l_idx - half_h
        seg_l = left[l0 : l0 + best_h_samples]
        best_l_ms = (best_l_idx * 1000.0) / sample_rate
        for delta in range(-fine_radius, fine_radius + 1):
            cand_r_idx = best_r_idx + delta
            r0 = cand_r_idx - half_h
            r1 = r0 + best_h_samples
            if r0 < 0 or r1 > right.shape[0]:
                continue
            win_r_s = (r0 * 1000.0) / sample_rate
            win_r_e = (r1 * 1000.0) / sample_rate
            if _overlaps_any(win_r_s, win_r_e, prot_right):
                candidates_rejected_protected += 1
                continue
            seg_r = right[r0:r1]
            jump_e, spec_d, nf_db = _splice_window_costs(seg_l, seg_r, sample_rate, hann)
            candidates_evaluated += 1
            total_cost = (
                jump_weight * jump_e
                + spectral_weight * spec_d
                + noise_floor_weight * (nf_db / 20.0)
            )
            cand_r_ms = (cand_r_idx * 1000.0) / sample_rate
            nom_dist = abs(best_l_ms - left_cut_ms) + abs(cand_r_ms - right_cut_ms)
            if (total_cost, nom_dist) < (best_tuple[0], best_tuple[1]):
                best_tuple = (
                    total_cost,
                    nom_dist,
                    best_l_idx,
                    cand_r_idx,
                    best_h_samples,
                    best_h_ms,
                    jump_e,
                    spec_d,
                    nf_db,
                )

    final_cost, _, final_l_idx, final_r_idx, _, final_h_ms, final_jump, final_spec, final_nf = (
        best_tuple
    )
    # Single common delay applied identically across every channel (zero inter-channel phase skew).
    common_delay = (final_r_idx - right_idx0) - (final_l_idx - left_idx0)
    return SpliceSolution(
        refused=False,
        left_cut_ms=(final_l_idx * 1000.0) / sample_rate,
        right_cut_ms=(final_r_idx * 1000.0) / sample_rate,
        handle_ms=final_h_ms,
        common_delay_samples=common_delay,
        per_channel_delays=(common_delay,) * channels,
        channels=channels,
        total_cost=final_cost,
        boundary_jump_energy=final_jump,
        spectral_envelope_distance=final_spec,
        noise_floor_discontinuity_db=final_nf,
        candidates_evaluated=candidates_evaluated,
        candidates_rejected_protected=candidates_rejected_protected,
    )


def measure_true_peak_dbfs(
    pcm: ArrayLike,
    sample_rate: int,
    *,
    oversample_factor: int = 4,
    taps_per_phase: int = 12,
) -> float:
    """Measure ITU-R BS.1770-5 decoded true peak (dBTP) via pure-NumPy polyphase sinc."""
    import numpy as np

    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if oversample_factor < 4:
        raise AudioCraftError(
            f"ITU-R BS.1770-5 requires oversample_factor >= 4, got {oversample_factor}"
        )
    if taps_per_phase < 4 or taps_per_phase % 2 != 0:
        raise AudioCraftError(f"taps_per_phase must be an even integer >= 4, got {taps_per_phase}")

    data, _ = _as_pcm_2d(pcm, name="pcm")
    peak = float(np.max(np.abs(data)))

    # Build polyphase Kaiser-windowed sinc fractional-delay filters (phases 1..M-1;
    # phase 0 equals the original sample grid already captured in `peak`).
    half_taps = taps_per_phase // 2
    k = np.arange(-half_taps + 1, half_taps + 1, dtype=np.float64)
    beta = 6.5
    half_width = float(taps_per_phase) / 2.0
    i0_beta = float(np.i0(beta))

    # Align padding so mode="valid" evaluates exact fractional sample positions n + p/M.
    padded = np.pad(data, ((half_taps - 1, half_taps), (0, 0)), mode="constant")
    for phase in range(1, oversample_factor):
        frac = float(phase) / float(oversample_factor)
        delta = k - frac
        win_arg = np.clip(1.0 - (delta / half_width) ** 2, 0.0, 1.0)
        window = np.i0(beta * np.sqrt(win_arg)) / i0_beta
        filt = np.sinc(delta) * window
        filt_sum = float(np.sum(filt))
        if abs(filt_sum) > 1e-12:
            filt /= filt_sum
        for ch in range(data.shape[1]):
            interp = np.correlate(padded[:, ch], filt, mode="valid")
            ch_peak = float(np.max(np.abs(interp)))
            if ch_peak > peak:
                peak = ch_peak

    if peak <= 0.0:
        return -math.inf
    return 20.0 * math.log10(peak)


def extract_local_room_tone(
    pcm: ArrayLike,
    sample_rate: int,
    quiet_intervals_ms: Sequence[tuple[float, float]],
    *,
    duration_ms: float,
    max_rms_dbfs: float = -24.0,
    min_interval_ms: float = 10.0,
    require_nonzero_floor: bool = True,
) -> RoomToneSample:
    """Extract room tone strictly from verified quiet local intervals (never fabricates silence)."""
    import numpy as np

    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if not math.isfinite(duration_ms) or duration_ms <= 0.0:
        raise AudioCraftError(f"duration_ms must be finite and > 0, got {duration_ms!r}")
    if not math.isfinite(max_rms_dbfs) or max_rms_dbfs > 0.0:
        raise AudioCraftError(f"max_rms_dbfs must be finite and <= 0.0, got {max_rms_dbfs!r}")
    if not math.isfinite(min_interval_ms) or min_interval_ms <= 0.0:
        raise AudioCraftError(f"min_interval_ms must be finite and > 0, got {min_interval_ms!r}")
    if not quiet_intervals_ms:
        raise AudioCraftError(
            "No quiet_intervals_ms supplied; refusing to fabricate synthetic room tone"
        )

    data, was_1d = _as_pcm_2d(pcm, name="pcm")
    spans = _validate_spans(quiet_intervals_ms, name="quiet_intervals_ms")
    target_samples = max(1, int(round(duration_ms * sample_rate / 1000.0)))
    min_slice_samples = max(1, int(round(min(min_interval_ms, duration_ms) * sample_rate / 1000.0)))

    best_slice: NDArray[np.float64] | None = None
    best_span: tuple[float, float] = (0.0, 0.0)
    best_rms_dbfs = math.inf

    for s_ms, e_ms in spans:
        i0 = int(round(s_ms * sample_rate / 1000.0))
        i1 = int(round(e_ms * sample_rate / 1000.0))
        if i0 < 0 or i1 > data.shape[0] or (i1 - i0) < min_slice_samples:
            continue
        seg = data[i0:i1]
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms == 0.0:
            if require_nonzero_floor:
                continue
            rms_db = -math.inf
        else:
            rms_db = 20.0 * math.log10(rms)
        if rms_db > max_rms_dbfs:
            continue
        if best_slice is None or rms_db < best_rms_dbfs:
            best_slice = seg
            best_span = (s_ms, e_ms)
            best_rms_dbfs = rms_db

    if best_slice is None:
        raise AudioCraftError(
            "No verified quiet local interval satisfied room-tone criteria "
            f"(max_rms_dbfs={max_rms_dbfs:.1f}); refusing to fabricate silence"
        )

    was_tiled = False
    if best_slice.shape[0] >= target_samples:
        out_2d = best_slice[:target_samples].copy()
    else:
        was_tiled = True
        # Tile with short equal-power crossfade seams so looped room tone stays click-free.
        src = best_slice
        fade_n = min(src.shape[0] // 4, max(1, int(round(0.005 * sample_rate))))
        step = max(1, src.shape[0] - fade_n)
        out_2d = np.zeros((target_samples, src.shape[1]), dtype=np.float64)
        theta = (np.arange(fade_n, dtype=np.float64) + 0.5) / float(fade_n) * (0.5 * math.pi)
        fade_out = np.cos(theta)[:, np.newaxis]
        fade_in = np.sin(theta)[:, np.newaxis]
        pos = 0
        first = True
        while pos < target_samples:
            rem = target_samples - pos
            chunk = src[: min(src.shape[0], rem)]
            if first or fade_n == 0 or pos < fade_n:
                out_2d[pos : pos + chunk.shape[0]] = chunk
                first = False
            else:
                ov = min(fade_n, chunk.shape[0])
                out_2d[pos : pos + ov] = (
                    out_2d[pos : pos + ov] * fade_out[:ov] + chunk[:ov] * fade_in[:ov]
                )
                if chunk.shape[0] > ov:
                    out_2d[pos + ov : pos + chunk.shape[0]] = chunk[ov:]
            pos += step

    final_rms = float(np.sqrt(np.mean(out_2d * out_2d)))
    final_rms_dbfs = -math.inf if final_rms == 0.0 else 20.0 * math.log10(final_rms)
    out_pcm = out_2d[:, 0] if was_1d else out_2d
    return RoomToneSample(
        pcm=out_pcm,
        sample_rate=sample_rate,
        source_interval_ms=best_span,
        rms_dbfs=final_rms_dbfs,
        channels=data.shape[1],
        was_tiled=was_tiled,
    )


def _equal_power_blend_segments(
    out_seg: NDArray[np.float64], in_seg: NDArray[np.float64]
) -> NDArray[np.float64]:
    import numpy as np

    n = out_seg.shape[0]
    theta = (np.arange(n, dtype=np.float64) + 0.5) / float(n) * (0.5 * math.pi)
    blended = out_seg * np.cos(theta)[:, np.newaxis] + in_seg * np.sin(theta)[:, np.newaxis]
    return np.asarray(blended, dtype=np.float64)


def _fit_room_tone_length(rt_2d: NDArray[np.float64], target_len: int) -> NDArray[np.float64]:
    import numpy as np

    if rt_2d.shape[0] >= target_len:
        return rt_2d[:target_len]
    reps = (target_len + rt_2d.shape[0] - 1) // rt_2d.shape[0]
    return np.tile(rt_2d, (reps, 1))[:target_len]


def _smooth_high_flux_splice_transients(
    blended_2d: NDArray[np.float64],
    overlap_start: int,
    overlap_end: int,
    sample_rate: int,
) -> NDArray[np.float64]:
    """Apply zero-phase mild HF transient smoothing only on high-flux consonant splice spikes."""
    import numpy as np

    n_total = int(blended_2d.shape[0])
    if n_total < 8 or overlap_end <= overlap_start:
        return blended_2d

    collar = max(4, int(round(0.004 * sample_rate)))
    z_lo = max(1, overlap_start - collar)
    z_hi = min(n_total - 1, overlap_end + collar)
    if z_hi - z_lo < 3:
        return blended_2d

    ctx = max(collar * 4, int(round(0.05 * sample_rate)))
    b_lo = max(0, overlap_start - ctx)
    b_hi = min(n_total, overlap_end + ctx)
    base_diffs = np.abs(np.diff(blended_2d[b_lo:b_hi], axis=0))
    if base_diffs.size == 0:
        return blended_2d
    med_diff = max(float(np.median(base_diffs)), 1e-5)

    out = blended_2d
    # Smooth up to 3 gentle zero-phase 3-tap [0.25, 0.50, 0.25] passes only if the splice
    # zone still shows a high-flux impulse (> 3.0x local median diff, ~9.5 dB).
    z_len = z_hi - z_lo
    ramp = min(collar, z_len // 2)
    mask = np.ones((z_len, 1), dtype=np.float64)
    if ramp > 0:
        u = (np.arange(ramp, dtype=np.float64) + 0.5) / float(ramp)
        w = 0.5 * (1.0 - np.cos(math.pi * u))[:, np.newaxis]
        mask[:ramp] = w
        mask[-ramp:] = w[::-1]

    for _ in range(3):
        zone_diffs = np.abs(np.diff(out[z_lo - 1 : z_hi + 1], axis=0))
        peak_diff = float(np.max(zone_diffs))
        if peak_diff <= 3.0 * med_diff or peak_diff <= 1e-4:
            break
        if out is blended_2d:
            out = blended_2d.copy()
        smoothed = (
            0.25 * out[z_lo - 1 : z_hi - 1]
            + 0.50 * out[z_lo:z_hi]
            + 0.25 * out[z_lo + 1 : z_hi + 1]
        )
        out[z_lo:z_hi] = out[z_lo:z_hi] * (1.0 - mask) + smoothed * mask
    return out


def blend_audio_splice(
    left_pcm: ArrayLike,
    right_pcm: ArrayLike,
    sample_rate: int,
    *,
    handle_ms: float | None = None,
    left_cut_ms: float | None = None,
    right_cut_ms: float | None = None,
    solution: SpliceSolution | None = None,
    room_tone: RoomToneSample | ArrayLike | None = None,
    bridge_gap_ms: float = 0.0,
    room_tone_mix: float = 0.5,
    true_peak_ceiling_dbfs: float = DEFAULT_TRUE_PEAK_CEILING_DBFS,
    on_true_peak_exceed: TruePeakPolicy = "gain_guard",
    zero_cross_snap_ms: float = 3.0,
) -> SpliceBlendResult:
    """Blend two buffers with equal-power ``cos``/``sin`` crossfade and BS.1770-5 peak guard."""
    import numpy as np

    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if on_true_peak_exceed not in _VALID_TRUE_PEAK_POLICIES:
        raise AudioCraftError(f"Unsupported on_true_peak_exceed policy: {on_true_peak_exceed!r}")
    if not math.isfinite(true_peak_ceiling_dbfs) or true_peak_ceiling_dbfs > 0.0:
        raise AudioCraftError(
            f"true_peak_ceiling_dbfs must be finite and <= 0.0, got {true_peak_ceiling_dbfs!r}"
        )
    if not math.isfinite(bridge_gap_ms) or bridge_gap_ms < 0.0:
        raise AudioCraftError(f"bridge_gap_ms must be finite and >= 0, got {bridge_gap_ms!r}")
    if not math.isfinite(room_tone_mix) or not (0.0 <= room_tone_mix <= 1.0):
        raise AudioCraftError(f"room_tone_mix must be finite in [0.0, 1.0], got {room_tone_mix!r}")
    if (
        isinstance(zero_cross_snap_ms, bool)
        or not math.isfinite(zero_cross_snap_ms)
        or zero_cross_snap_ms < 0.0
    ):
        raise AudioCraftError(
            f"zero_cross_snap_ms must be finite and >= 0, got {zero_cross_snap_ms!r}"
        )

    eff_left_cut_ms: float | None
    eff_right_cut_ms: float | None
    if solution is not None:
        if solution.refused:
            raise AudioCraftError(
                f"Cannot blend refused splice solution: {solution.refusal_reason or 'refused'}"
            )
        eff_handle_ms = solution.handle_ms if handle_ms is None else handle_ms
        eff_left_cut_ms = solution.left_cut_ms if left_cut_ms is None else left_cut_ms
        eff_right_cut_ms = solution.right_cut_ms if right_cut_ms is None else right_cut_ms
    else:
        eff_handle_ms = 20.0 if handle_ms is None else handle_ms
        eff_left_cut_ms = left_cut_ms
        eff_right_cut_ms = right_cut_ms

    if not math.isfinite(eff_handle_ms) or eff_handle_ms <= 0.0:
        raise AudioCraftError(f"handle_ms must be finite and > 0, got {eff_handle_ms!r}")
    if eff_left_cut_ms is not None and (
        not math.isfinite(eff_left_cut_ms) or eff_left_cut_ms < 0.0
    ):
        raise AudioCraftError(f"left_cut_ms must be finite and >= 0, got {eff_left_cut_ms!r}")
    if eff_right_cut_ms is not None and (
        not math.isfinite(eff_right_cut_ms) or eff_right_cut_ms < 0.0
    ):
        raise AudioCraftError(f"right_cut_ms must be finite and >= 0, got {eff_right_cut_ms!r}")

    left, left_was_1d = _as_pcm_2d(left_pcm, name="left_pcm")
    right, right_was_1d = _as_pcm_2d(right_pcm, name="right_pcm")
    if left.shape[1] != right.shape[1]:
        raise AudioCraftError(
            f"Channel mismatch between left_pcm ({left.shape[1]}) and right_pcm ({right.shape[1]})"
        )
    channels = left.shape[1]
    if solution is not None and solution.channels != channels:
        raise AudioCraftError(
            f"SpliceSolution channel count ({solution.channels}) does not match "
            f"audio channels ({channels})"
        )
    was_1d = left_was_1d and right_was_1d

    h_samples = _handle_samples(eff_handle_ms, sample_rate)
    half_h = h_samples // 2

    if eff_left_cut_ms is None:
        if left.shape[0] < h_samples:
            raise AudioCraftError(
                f"left_pcm ({left.shape[0]} samples) shorter than handle ({h_samples} samples)"
            )
        l0 = left.shape[0] - h_samples
        l1 = left.shape[0]
    else:
        l_idx = int(round(eff_left_cut_ms * sample_rate / 1000.0))
        l0 = l_idx - half_h
        l1 = l0 + h_samples
        if l0 < 0 or l1 > left.shape[0]:
            raise AudioCraftError(
                f"left handle [{l0}, {l1}] out of left_pcm bounds [0, {left.shape[0]}]"
            )

    if eff_right_cut_ms is None:
        if right.shape[0] < h_samples:
            raise AudioCraftError(
                f"right_pcm ({right.shape[0]} samples) shorter than handle ({h_samples} samples)"
            )
        r0 = 0
        r1 = h_samples
    else:
        r_idx = int(round(eff_right_cut_ms * sample_rate / 1000.0))
        r0 = r_idx - half_h
        r1 = r0 + h_samples
        if r0 < 0 or r1 > right.shape[0]:
            raise AudioCraftError(
                f"right handle [{r0}, {r1}] out of right_pcm bounds [0, {right.shape[0]}]"
            )

    # Common-offset zero-crossing / minimum-energy snap within +-zero_cross_snap_ms.
    # Shifting BOTH handles by identical delta preserves exact output sample count (0.000 ms drift)
    # and relative stereo/inter-buffer phase.
    if zero_cross_snap_ms > 0.0 and bridge_gap_ms == 0.0:
        max_snap = int(round(zero_cross_snap_ms * sample_rate / 1000.0))
        d_lo = max(-max_snap, -l0, -r0)
        d_hi = min(max_snap, left.shape[0] - l1, right.shape[0] - r1)
        if d_lo < d_hi:
            ds = np.arange(d_lo, d_hi + 1, dtype=np.intp)
            l_mid = left[l0 + half_h + ds]
            r_mid = right[r0 + half_h + ds]
            l_edge = left[l0 + ds]
            r_edge = right[r1 - 1 + ds]
            snap_cost = (
                np.mean(np.abs(l_mid - r_mid), axis=1)
                + 0.35 * np.mean(np.abs(l_mid) + np.abs(r_mid), axis=1)
                + 0.25 * np.mean(np.abs(l_edge) + np.abs(r_edge), axis=1)
                + 1e-9 * np.abs(ds)
            )
            best_d = int(ds[int(np.argmin(snap_cost))])
            l0 += best_d
            l1 += best_d
            r0 += best_d
            r1 += best_d

    left_pre = left[:l0]
    left_handle = left[l0:l1]
    right_handle = right[r0:r1]
    right_post = right[r1:]

    rt_2d: NDArray[np.float64] | None = None
    if room_tone is not None:
        if isinstance(room_tone, RoomToneSample):
            if room_tone.sample_rate != sample_rate:
                raise AudioCraftError(
                    f"room_tone sample_rate ({room_tone.sample_rate}) != {sample_rate}"
                )
            rt_2d, _ = _as_pcm_2d(room_tone.pcm, name="room_tone")
        else:
            rt_2d, _ = _as_pcm_2d(room_tone, name="room_tone")
        if rt_2d.shape[1] != channels:
            raise AudioCraftError(
                f"room_tone channel count ({rt_2d.shape[1]}) != audio channels ({channels})"
            )

    if bridge_gap_ms > 0.0:
        if rt_2d is None:
            raise AudioCraftError(
                "bridge_gap_ms > 0 requires measured local room_tone; refusing to fabricate silence"
            )
        gap_samples = max(1, int(round(bridge_gap_ms * sample_rate / 1000.0)))
        bridge_total = 2 * h_samples + gap_samples
        rt_full = _fit_room_tone_length(rt_2d, bridge_total)
        xfade_in_rt = _equal_power_blend_segments(left_handle, rt_full[:h_samples])
        mid_rt = rt_full[h_samples : h_samples + gap_samples]
        xfade_out_rt = _equal_power_blend_segments(rt_full[h_samples + gap_samples :], right_handle)
        overlap_start = left_pre.shape[0]
        blended_2d = np.concatenate(
            (left_pre, xfade_in_rt, mid_rt, xfade_out_rt, right_post), axis=0
        )
        overlap_end = overlap_start + bridge_total
    else:
        xfade = _equal_power_blend_segments(left_handle, right_handle)
        if rt_2d is not None and room_tone_mix > 0.0:
            rt_seg = _fit_room_tone_length(rt_2d, h_samples)
            arch = np.sin(
                (np.arange(h_samples, dtype=np.float64) + 0.5) / float(h_samples) * math.pi
            )[:, np.newaxis]
            xfade = xfade + (room_tone_mix * arch * rt_seg)
        overlap_start = left_pre.shape[0]
        blended_2d = np.concatenate((left_pre, xfade, right_post), axis=0)
        overlap_end = overlap_start + h_samples
        blended_2d = _smooth_high_flux_splice_transients(
            blended_2d, overlap_start, overlap_end, sample_rate
        )

    raw_tp = measure_true_peak_dbfs(blended_2d, sample_rate)
    gain_guard_applied = False
    gain_guard_scope: GainGuardScope = "none"
    applied_gain_db = 0.0
    final_tp = raw_tp

    if raw_tp > true_peak_ceiling_dbfs:
        if on_true_peak_exceed == "refuse":
            raise AudioCraftError(
                f"Splice decoded true peak {raw_tp:.2f} dBTP exceeds ceiling "
                f"{true_peak_ceiling_dbfs:.2f} dBTP"
            )
        gain_guard_applied = True
        headroom_margin_db = 0.05
        # Try smooth local gain dip across the splice window first so non-splice audio stays intact.
        needed_db = true_peak_ceiling_dbfs - raw_tp - headroom_margin_db
        gain_lin = 10.0 ** (needed_db / 20.0)
        ramp_n = min(max(1, int(round(0.005 * sample_rate))), h_samples)
        env = np.ones((blended_2d.shape[0], 1), dtype=np.float64)
        env[overlap_start:overlap_end] = gain_lin
        if overlap_start > 0:
            r_len = min(ramp_n, overlap_start)
            u = (np.arange(r_len, dtype=np.float64) + 0.5) / float(r_len)
            w = 0.5 * (1.0 + np.cos(math.pi * u))[:, np.newaxis]
            env[overlap_start - r_len : overlap_start] = gain_lin + (1.0 - gain_lin) * w
        if overlap_end < blended_2d.shape[0]:
            r_len = min(ramp_n, blended_2d.shape[0] - overlap_end)
            u = (np.arange(r_len, dtype=np.float64) + 0.5) / float(r_len)
            w = 0.5 * (1.0 - np.cos(math.pi * u))[:, np.newaxis]
            env[overlap_end : overlap_end + r_len] = gain_lin + (1.0 - gain_lin) * w

        candidate_2d = blended_2d * env
        cand_tp = measure_true_peak_dbfs(candidate_2d, sample_rate)
        if cand_tp <= true_peak_ceiling_dbfs:
            blended_2d = candidate_2d
            final_tp = cand_tp
            applied_gain_db = needed_db
            gain_guard_scope = "local"
        else:
            # Peak outside splice window also exceeds ceiling -> apply exact uniform linear guard.
            uniform_db = true_peak_ceiling_dbfs - raw_tp - headroom_margin_db
            blended_2d = blended_2d * (10.0 ** (uniform_db / 20.0))
            final_tp = measure_true_peak_dbfs(blended_2d, sample_rate)
            applied_gain_db = uniform_db
            gain_guard_scope = "uniform"

        if final_tp > true_peak_ceiling_dbfs:
            raise AudioCraftError(
                f"True-peak guard failed to constrain output ({final_tp:.2f} dBTP > "
                f"{true_peak_ceiling_dbfs:.2f} dBTP)"
            )

    out_pcm = blended_2d[:, 0] if was_1d else blended_2d
    return SpliceBlendResult(
        pcm=out_pcm,
        sample_rate=sample_rate,
        channels=channels,
        handle_ms=eff_handle_ms,
        bridge_gap_ms=bridge_gap_ms,
        room_tone_used=rt_2d is not None,
        raw_true_peak_dbfs=raw_tp,
        final_true_peak_dbfs=final_tp,
        true_peak_ceiling_dbfs=true_peak_ceiling_dbfs,
        gain_guard_applied=gain_guard_applied,
        applied_gain_db=applied_gain_db,
        gain_guard_scope=gain_guard_scope,
    )


def wpe_dereverb_numpy(
    pcm: ArrayLike,
    sample_rate: int,
    *,
    taps: int = 10,
    delay: int = 3,
    iterations: int = 3,
    fft_size: int = 512,
    hop_size: int = 128,
    psd_context: int = 0,
    reg_eps: float = 1e-4,
    psd_floor_ratio: float = 1e-2,
) -> WpeDereverbResult:
    """Pure-NumPy multichannel Nakatani / NARA-WPE dereverberation (strictly opt-in, weight-free).

    Applies STFT -> iterative Weighted Prediction Error linear prediction with delay ``D``
    (preserving direct speech and early reflections) and ``K`` prediction taps -> COLA ISTFT.
    Returns dereverberated PCM matching input shape alongside measured CPU RTF.
    """
    import numpy as np

    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if taps < 1:
        raise AudioCraftError(f"taps must be >= 1, got {taps}")
    if delay < 1:
        raise AudioCraftError(f"delay must be >= 1, got {delay}")
    if iterations < 1:
        raise AudioCraftError(f"iterations must be >= 1, got {iterations}")
    if fft_size < 32 or fft_size % 2 != 0:
        raise AudioCraftError(f"fft_size must be an even integer >= 32, got {fft_size}")
    if hop_size < 1 or hop_size > fft_size // 2:
        raise AudioCraftError(
            f"hop_size ({hop_size}) must satisfy 1 <= hop_size <= fft_size // 2 ({fft_size // 2})"
        )
    if psd_context < 0:
        raise AudioCraftError(f"psd_context must be >= 0, got {psd_context}")
    if not math.isfinite(reg_eps) or reg_eps <= 0.0:
        raise AudioCraftError(f"reg_eps must be finite and > 0, got {reg_eps!r}")
    if not math.isfinite(psd_floor_ratio) or not (0.0 < psd_floor_ratio <= 1.0):
        raise AudioCraftError(
            f"psd_floor_ratio must be finite in (0.0, 1.0], got {psd_floor_ratio!r}"
        )

    data, was_1d = _as_pcm_2d(pcm, name="pcm")
    n_samples, channels = data.shape

    t0 = time.perf_counter()

    # Periodic Hann window satisfies exact COLA overlap-add when hop_size <= fft_size // 2.
    win64 = 0.5 - 0.5 * np.cos(2.0 * math.pi * np.arange(fft_size, dtype=np.float64) / fft_size)
    win = win64.astype(np.float32)
    win_sq = (win64 * win64).astype(np.float32)

    pad_left = fft_size
    rem = n_samples % hop_size
    pad_right = fft_size + ((hop_size - rem) % hop_size)
    with np.errstate(over="ignore", invalid="ignore"):
        padded = np.pad(data.astype(np.float32), ((pad_left, pad_right), (0, 0)), mode="constant")
    if not bool(np.all(np.isfinite(padded))):
        raise AudioCraftError("WPE STFT overflowed to non-finite values")
    padded_len = padded.shape[0]
    n_frames = (padded_len - fft_size) // hop_size + 1

    # Require enough actual signal frames beyond the prediction delay to fit WPE reliably.
    active_frames = max(1, (n_samples + hop_size - 1) // hop_size)
    if active_frames <= delay:
        raise AudioCraftError(
            f"Audio too short for WPE dereverberation: {active_frames} frames <= delay ({delay})"
        )

    starts = np.arange(n_frames, dtype=np.intp) * hop_size
    # Zero-copy strided window view: (T, C, fft_size) -> complex64 STFT (F, C, T).
    win_frames = np.lib.stride_tricks.sliding_window_view(padded, fft_size, axis=0)[::hop_size]
    with np.errstate(over="ignore", invalid="ignore"):
        spec = np.fft.rfft(win_frames * win[np.newaxis, np.newaxis, :], axis=-1).astype(
            np.complex64, copy=False
        )
    y_stft = np.transpose(spec, (2, 1, 0)).copy()  # (F, C, T) contiguous complex64
    if not bool(np.all(np.isfinite(y_stft))):
        raise AudioCraftError("WPE STFT overflowed to non-finite values")

    n_freq = y_stft.shape[0]
    # Solve WPE across active speech frequencies (<= 8 kHz); pass higher bins through cleanly.
    solve_bins = min(n_freq, max(1, int(math.floor(8_000.0 * fft_size / float(sample_rate))) + 1))
    y_sub = y_stft[:solve_bins]  # (Fs, C, T)
    kc = taps * channels
    y_tilde = np.zeros((solve_bins, kc, n_frames), dtype=np.complex64)
    for k in range(taps):
        lag = delay + k
        if lag < n_frames:
            y_tilde[:, k * channels : (k + 1) * channels, lag:] = y_sub[:, :, : n_frames - lag]

    eye_kc = np.eye(kc, dtype=np.complex128)[np.newaxis, :, :]
    # Exclude unpopulated lag onset frames so step-edge leakage cannot collapse corr_r.
    frame_centers = starts + (fft_size // 2)
    active_mask = (frame_centers >= pad_left + delay * hop_size) & (
        frame_centers < pad_left + n_samples
    )
    if not bool(np.any(active_mask)):
        active_mask = (frame_centers >= pad_left) & (frame_centers < pad_left + n_samples)
    y_act = y_sub[:, :, active_mask]
    y_tilde_act = y_tilde[:, :, active_mask]
    y_tilde_act_h = np.swapaxes(y_tilde_act.conj(), -1, -2)  # (Fs, Ta, KC)
    y_act_h = np.swapaxes(y_act.conj(), -1, -2)  # (Fs, Ta, C)

    with np.errstate(over="ignore", invalid="ignore"):
        obs_power = np.mean(y_act.real * y_act.real + y_act.imag * y_act.imag, axis=1)  # (Fs, Ta)
        obs_mean = np.mean(obs_power, axis=1, keepdims=True)
    if not bool(np.all(np.isfinite(obs_power))) or not bool(np.all(np.isfinite(obs_mean))):
        raise AudioCraftError("WPE observation power overflowed to non-finite values")
    obs_active = (obs_power > np.maximum(np.float32(1e-12), np.float32(1e-6) * obs_mean)).astype(
        np.float32
    )

    x_sub = y_sub.copy()

    for _ in range(iterations):
        x_act = x_sub[:, :, active_mask]
        with np.errstate(over="ignore", invalid="ignore"):
            power = np.mean(x_act.real * x_act.real + x_act.imag * x_act.imag, axis=1)  # (Fs, Ta)
        if not bool(np.all(np.isfinite(power))):
            raise AudioCraftError("WPE iteration power overflowed to non-finite values")
        if psd_context > 0:
            kernel_len = 2 * psd_context + 1
            pad_p = np.pad(
                power.astype(np.float64), ((0, 0), (psd_context, psd_context)), mode="edge"
            )
            csum = np.cumsum(
                np.pad(pad_p, ((0, 0), (1, 0)), mode="constant"),
                axis=1,
            )
            power = ((csum[:, kernel_len:] - csum[:, :-kernel_len]) / float(kernel_len)).astype(
                np.float32
            )

        mean_pow = np.mean(power, axis=1, keepdims=True)
        floor = np.maximum(np.float32(1e-10), np.float32(psd_floor_ratio) * mean_pow)
        inv_power = obs_active / np.maximum(power, floor)  # (Fs, Ta)

        with np.errstate(over="ignore", invalid="ignore"):
            y_tilde_w = y_tilde_act * inv_power[:, np.newaxis, :]  # (Fs, KC, Ta)
            corr_r = (y_tilde_w @ y_tilde_act_h).astype(np.complex128)  # (Fs, KC, KC)
            corr_p = (y_tilde_w @ y_act_h).astype(np.complex128)  # (Fs, KC, C)
        if not bool(np.all(np.isfinite(corr_r))) or not bool(np.all(np.isfinite(corr_p))):
            raise AudioCraftError("WPE correlation matrices overflowed to non-finite values")

        target_scale = np.sum(obs_power * inv_power, axis=1, dtype=np.float64) / float(kc)
        trace_scale = np.maximum(
            np.maximum(
                np.real(np.trace(corr_r, axis1=-2, axis2=-1)) / float(kc),
                target_scale,
            ),
            1e-12,
        )
        reg = (reg_eps * trace_scale)[:, np.newaxis, np.newaxis] * eye_kc
        try:
            weights_g64 = np.linalg.solve(corr_r + reg, corr_p)  # (Fs, KC, C)
        except np.linalg.LinAlgError as exc:
            raise AudioCraftError(
                f"WPE correlation matrix is singular (reg_eps={reg_eps!r}); "
                "increase reg_eps or check for linearly dependent channels"
            ) from exc
        if not bool(np.all(np.isfinite(weights_g64))):
            raise AudioCraftError(f"WPE solver produced non-finite weights (reg_eps={reg_eps!r})")
        weights_g = weights_g64.astype(np.complex64, copy=False)
        x_sub = y_sub - (np.swapaxes(weights_g.conj(), -1, -2) @ y_tilde)  # (Fs, C, T)

    # Write dereverberated <= 8 kHz bins back in place; higher bins pass through unchanged.
    y_stft[:solve_bins] = x_sub

    # Vectorized overlap-add COLA ISTFT back to exact original length.
    out_spec = np.transpose(y_stft, (2, 1, 0))  # (T, C, F)
    time_frames = np.fft.irfft(out_spec, n=fft_size, axis=-1).astype(np.float32, copy=False)
    time_frames *= win[np.newaxis, np.newaxis, :]
    time_frames_tfc = np.transpose(time_frames, (0, 2, 1))  # (T, fft_size, C)

    out_padded = np.zeros((padded_len, channels), dtype=np.float32)
    norm = np.zeros(padded_len, dtype=np.float32)
    if fft_size % hop_size == 0:
        overlap = fft_size // hop_size
        blocks = time_frames_tfc.reshape(n_frames, overlap, hop_size, channels)
        win_blocks = win_sq.reshape(overlap, hop_size)
        span = n_frames * hop_size
        for k in range(overlap):
            s = k * hop_size
            out_padded[s : s + span] += blocks[:, k].reshape(span, channels)
            norm[s : s + span] += np.tile(win_blocks[k], n_frames)
    else:
        frame_idx = starts[:, np.newaxis] + np.arange(fft_size, dtype=np.intp)[np.newaxis, :]
        np.add.at(out_padded, frame_idx, time_frames_tfc)
        np.add.at(norm, frame_idx, np.broadcast_to(win_sq[np.newaxis, :], frame_idx.shape))

    valid_norm = norm[pad_left : pad_left + n_samples]
    if bool(np.any(valid_norm <= 1e-12)):
        raise AudioCraftError("ISTFT COLA normalization floor collapsed to zero")
    out_2d = (
        out_padded[pad_left : pad_left + n_samples].astype(np.float64)
        / valid_norm.astype(np.float64)[:, np.newaxis]
    )
    if not bool(np.all(np.isfinite(out_2d))):
        raise AudioCraftError("WPE dereverberation produced non-finite samples")

    wall_s = time.perf_counter() - t0
    audio_s = n_samples / float(sample_rate)
    rtf = wall_s / audio_s

    out_pcm = out_2d[:, 0] if was_1d else out_2d
    return WpeDereverbResult(
        pcm=out_pcm,
        sample_rate=sample_rate,
        channels=channels,
        taps=taps,
        delay=delay,
        iterations=iterations,
        wall_s=wall_s,
        audio_s=audio_s,
        rtf=rtf,
    )


def plan_stem_beat_breakpoints(
    beats: Sequence[NarrativeBeat],
    duration_ms: int,
    *,
    base_gain_db: float = -26.0,
    speech_bed_ceiling_db: float = -18.0,
    max_gain_db: float = -12.0,
    min_gain_db: float = -36.0,
    speech_intelligibility_margin_db: float = DEFAULT_SPEECH_INTELLIGIBILITY_MARGIN_DB,
    ramp_ms: int = 150,
    speech_intervals_ms: Sequence[tuple[int, int]] = (),
) -> StemAutomationPlan:
    """Emit deterministic, strictly monotonic ``(at_ms, gain_db)`` stem breakpoints for beats.

    Enforces a strict speech-intelligibility floor: during active speech (either beat-level
    ``speech_active=True`` or any supplied ``speech_intervals_ms``), stem gain is hard-clamped
    at or below ``min(speech_bed_ceiling_db, -speech_intelligibility_margin_db)``.
    """
    if duration_ms <= 0:
        raise AudioCraftError(f"duration_ms must be positive, got {duration_ms}")
    if ramp_ms < 1:
        raise AudioCraftError(f"ramp_ms must be >= 1, got {ramp_ms}")
    for name, val in (
        ("base_gain_db", base_gain_db),
        ("speech_bed_ceiling_db", speech_bed_ceiling_db),
        ("max_gain_db", max_gain_db),
        ("min_gain_db", min_gain_db),
        ("speech_intelligibility_margin_db", speech_intelligibility_margin_db),
    ):
        if not math.isfinite(val):
            raise AudioCraftError(f"{name} must be finite, got {val!r}")
    if speech_intelligibility_margin_db < 12.0:
        raise AudioCraftError(
            "speech_intelligibility_margin_db must be >= 12.0 dB to protect dialogue clarity, "
            f"got {speech_intelligibility_margin_db:.2f}"
        )
    if max_gain_db > 0.0:
        raise AudioCraftError(f"max_gain_db must be <= 0.0 dB, got {max_gain_db:.2f}")

    effective_speech_ceiling = min(speech_bed_ceiling_db, -speech_intelligibility_margin_db)
    if not (min_gain_db < effective_speech_ceiling <= max_gain_db):
        raise AudioCraftError(
            f"Invalid gain bounds: min_gain_db={min_gain_db}, "
            f"effective_speech_ceiling={effective_speech_ceiling}, max_gain_db={max_gain_db}"
        )
    if not (min_gain_db <= base_gain_db <= effective_speech_ceiling):
        raise AudioCraftError(
            f"base_gain_db ({base_gain_db}) must lie within "
            f"[{min_gain_db}, {effective_speech_ceiling}]"
        )

    validated_speech: list[tuple[int, int]] = []
    for idx, (sp_s, sp_e) in enumerate(speech_intervals_ms):
        if sp_s < 0 or sp_e <= sp_s:
            raise AudioCraftError(f"speech_intervals_ms[{idx}] invalid: ({sp_s}, {sp_e})")
        validated_speech.append((sp_s, sp_e))

    ordered_beats = sorted(beats, key=lambda b: (b.start_ms, b.end_ms))
    for idx, beat in enumerate(ordered_beats):
        if beat.end_ms > duration_ms:
            raise AudioCraftError(
                f"Beat {beat.kind!r} ends at {beat.end_ms} ms > duration_ms ({duration_ms})"
            )
        if idx > 0 and beat.start_ms < ordered_beats[idx - 1].end_ms:
            prev = ordered_beats[idx - 1]
            raise AudioCraftError(
                f"Overlapping narrative beats: {prev.kind!r} [{prev.start_ms}, {prev.end_ms}] "
                f"and {beat.kind!r} [{beat.start_ms}, {beat.end_ms}]"
            )

    def _in_speech(t_ms: int) -> bool:
        return any(sp_s <= t_ms <= sp_e for sp_s, sp_e in validated_speech)

    def _beat_target_db(beat: NarrativeBeat) -> float:
        has_speech = beat.speech_active or any(
            beat.start_ms < sp_e and beat.end_ms > sp_s for sp_s, sp_e in validated_speech
        )
        raw_target = (
            _BEAT_SPEECH_GAIN_DB[beat.kind] if has_speech else _BEAT_OPEN_GAIN_DB[beat.kind]
        )
        blended = base_gain_db + beat.intensity * (raw_target - base_gain_db)
        cap = effective_speech_ceiling if has_speech else max_gain_db
        return _round_gain_clamped(blended, low=min_gain_db, high=cap)

    points: dict[int, StemGainBreakpoint] = {}

    def _set_point(
        at_ms: int,
        gain_db: float,
        beat_kind: NarrativeBeatKind | Literal["floor", "transition"],
        reason: str,
    ) -> None:
        clamped_t = max(0, min(duration_ms, at_ms))
        cap = effective_speech_ceiling if _in_speech(clamped_t) else max_gain_db
        clamped_g = _round_gain_clamped(gain_db, low=min_gain_db, high=cap)
        existing = points.get(clamped_t)
        if existing is None:
            points[clamped_t] = StemGainBreakpoint(
                at_ms=clamped_t, gain_db=clamped_g, beat_kind=beat_kind, reason=reason
            )
        else:
            # On timestamp collision, never allow a louder value to override a stricter speech cap.
            if clamped_g <= existing.gain_db or existing.beat_kind == "floor":
                chosen_g = min(existing.gain_db, clamped_g) if _in_speech(clamped_t) else clamped_g
                points[clamped_t] = StemGainBreakpoint(
                    at_ms=clamped_t,
                    gain_db=_round_gain_clamped(chosen_g, low=min_gain_db, high=cap),
                    beat_kind=beat_kind,
                    reason=reason,
                )

    _set_point(0, base_gain_db, "floor", "initial_floor")

    for idx, beat in enumerate(ordered_beats):
        target_db = _beat_target_db(beat)
        prev_end = ordered_beats[idx - 1].end_ms if idx > 0 else 0
        if beat.start_ms > prev_end:
            pre_ramp_t = max(prev_end, beat.start_ms - ramp_ms)
            if pre_ramp_t > prev_end:
                _set_point(pre_ramp_t, base_gain_db, "transition", f"pre_{beat.kind}_ramp")
        _set_point(beat.start_ms, target_db, beat.kind, f"{beat.kind}_start")

        next_start = (
            ordered_beats[idx + 1].start_ms if idx + 1 < len(ordered_beats) else duration_ms
        )
        if beat.end_ms > beat.start_ms:
            _set_point(beat.end_ms, target_db, beat.kind, f"{beat.kind}_hold")
        if next_start > beat.end_ms:
            post_ramp_t = min(next_start, beat.end_ms + ramp_ms)
            if post_ramp_t > beat.end_ms and post_ramp_t < next_start:
                _set_point(post_ramp_t, base_gain_db, "transition", f"post_{beat.kind}_release")

    if duration_ms not in points:
        _set_point(duration_ms, base_gain_db, "floor", "terminal_floor")

    # Guarantee piecewise-linear interpolation NEVER exceeds effective_speech_ceiling
    # anywhere inside any speech interval (including release/attack ramps and tight gaps):
    # ensure both clipped boundary timestamps exist in `points` at <= effective_speech_ceiling.
    clipped_speech: list[tuple[int, int]] = []
    for sp_s, sp_e in validated_speech:
        cs = max(0, min(duration_ms, sp_s))
        ce = max(0, min(duration_ms, sp_e))
        if ce > cs:
            clipped_speech.append((cs, ce))

    if clipped_speech:
        base_times = sorted(points)

        def _interp_curve(t_ms: int) -> float:
            if t_ms in points:
                return points[t_ms].gain_db
            lo_t = base_times[0]
            hi_t = base_times[-1]
            for bt in base_times:
                if bt < t_ms:
                    lo_t = bt
                else:
                    hi_t = bt
                    break
            if hi_t <= lo_t:
                return points[lo_t].gain_db
            frac = (t_ms - lo_t) / float(hi_t - lo_t)
            return points[lo_t].gain_db + frac * (points[hi_t].gain_db - points[lo_t].gain_db)

        boundary_targets: list[tuple[int, float, str]] = []
        for cs, ce in clipped_speech:
            g_s = _round_gain_clamped(
                _interp_curve(cs), low=min_gain_db, high=effective_speech_ceiling
            )
            g_e = _round_gain_clamped(
                _interp_curve(ce), low=min_gain_db, high=effective_speech_ceiling
            )
            boundary_targets.append((cs, g_s, "speech_onset_duck"))
            boundary_targets.append((ce, g_e, "speech_offset_hold"))
        for b_t, b_g, b_reason in boundary_targets:
            existing = points.get(b_t)
            if existing is None:
                points[b_t] = StemGainBreakpoint(
                    at_ms=b_t, gain_db=b_g, beat_kind="transition", reason=b_reason
                )
            elif existing.gain_db > effective_speech_ceiling:
                points[b_t] = StemGainBreakpoint(
                    at_ms=b_t,
                    gain_db=_round_gain_clamped(
                        effective_speech_ceiling, low=min_gain_db, high=effective_speech_ceiling
                    ),
                    beat_kind=existing.beat_kind,
                    reason=f"{existing.reason}:speech_floor_clamped",
                )

    # Enforce strict speech-intelligibility floor on every emitted breakpoint.
    ordered_points: list[StemGainBreakpoint] = []
    for t_ms in sorted(points):
        bp = points[t_ms]
        beat_covering_speech = any(
            b.speech_active and b.start_ms <= t_ms <= b.end_ms for b in ordered_beats
        )
        if (beat_covering_speech or _in_speech(t_ms)) and bp.gain_db > effective_speech_ceiling:
            bp = StemGainBreakpoint(
                at_ms=bp.at_ms,
                gain_db=_round_gain_clamped(
                    effective_speech_ceiling, low=min_gain_db, high=effective_speech_ceiling
                ),
                beat_kind=bp.beat_kind,
                reason=f"{bp.reason}:speech_floor_clamped",
            )
        ordered_points.append(bp)

    return StemAutomationPlan(
        duration_ms=duration_ms,
        breakpoints=tuple(ordered_points),
        speech_bed_ceiling_db=effective_speech_ceiling,
        min_gain_db=min_gain_db,
        max_gain_db=max_gain_db,
        speech_intelligibility_margin_db=speech_intelligibility_margin_db,
    )


def _decode_media_audio_slice(
    source_media: Path,
    start_ms: float,
    duration_ms: float,
    *,
    sample_rate: int,
    channels: int,
    ffmpeg_bin: Path,
) -> NDArray[np.float64]:
    """Decode one exact PCM slice from ``source_media`` as float64 in ``[-1.0, 1.0]``."""
    import numpy as np

    target_samples = max(1, int(round(duration_ms * sample_rate / 1000.0)))
    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, start_ms) / 1000.0:.6f}",
        "-i",
        str(source_media),
        "-t",
        f"{max(0.001, duration_ms / 1000.0):.6f}",
        "-vn",
        "-ac",
        str(channels),
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            timeout=max(30.0, (duration_ms / 1000.0) * 4.0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioCraftError(
            f"FFmpeg audio slice decode failed for {source_media}: {exc}"
        ) from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")[-400:]
        raise AudioCraftError(f"FFmpeg audio slice decode failed ({proc.returncode}): {err}")

    frame_bytes = 2 * channels
    n_bytes = (len(proc.stdout) // frame_bytes) * frame_bytes
    if n_bytes == 0:
        raise AudioCraftError(
            f"FFmpeg decoded 0 audio samples for {source_media} at {start_ms:.1f} ms"
        )
    pcm_i16 = np.frombuffer(proc.stdout[:n_bytes], dtype="<i2").reshape(-1, channels)
    pcm: NDArray[np.float64] = np.asarray(pcm_i16, dtype=np.float64) / np.float64(32768.0)
    if pcm.shape[0] > target_samples:
        return np.array(pcm[:target_samples], dtype=np.float64, copy=True)
    if pcm.shape[0] < target_samples:
        pad_n = target_samples - pcm.shape[0]
        # Pad tiny EOF tail shortfalls by mirroring the final edge sample (zero hard step).
        tail_val = pcm[-1:, :]
        taper = np.linspace(1.0, 0.0, pad_n, dtype=np.float64)[:, np.newaxis]
        pad = np.repeat(tail_val, pad_n, axis=0) * taper
        return np.concatenate((pcm, pad), axis=0).astype(np.float64, copy=False)
    return np.array(pcm, dtype=np.float64, copy=True)


def _detect_quiet_room_tone_intervals(
    pcm: NDArray[np.float64],
    sample_rate: int,
    *,
    block_ms: float = 100.0,
    max_rms_dbfs: float = -28.0,
) -> list[tuple[float, float]]:
    """Find contiguous non-zero quiet windows in ``pcm`` suitable for room-tone extraction."""
    import numpy as np

    block_n = max(1, int(round(block_ms * sample_rate / 1000.0)))
    total_n = int(pcm.shape[0])
    if total_n < block_n:
        return []
    quiet: list[tuple[float, float]] = []
    pos = 0
    while pos + block_n <= total_n:
        seg = pcm[pos : pos + block_n]
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms > 1e-6:
            rms_db = 20.0 * math.log10(rms)
            if rms_db <= max_rms_dbfs:
                s_ms = pos * 1000.0 / sample_rate
                e_ms = (pos + block_n) * 1000.0 / sample_rate
                if quiet and abs(quiet[-1][1] - s_ms) <= 1.0:
                    quiet[-1] = (quiet[-1][0], e_ms)
                else:
                    quiet.append((s_ms, e_ms))
        pos += block_n
    return quiet


def _slice_wav_48k_pcm(
    wf: wave.Wave_read,
    start_ms: float,
    target_samples: int,
    *,
    sample_rate: int,
    channels: int,
    total_frames: int,
    source_wav: Path,
) -> NDArray[np.float64]:
    """Slice exact 16-bit PCM frames directly from an open WAV handle (zero FFmpeg)."""
    import numpy as np

    start_frame = max(0, int(round(start_ms * sample_rate / 1000.0)))
    if start_frame >= total_frames:
        raise AudioCraftError(
            f"Slice start {start_ms:.1f} ms (frame {start_frame}) exceeds WAV length "
            f"({total_frames} frames) in {source_wav}"
        )
    avail = min(target_samples, total_frames - start_frame)
    try:
        wf.setpos(start_frame)
        raw = wf.readframes(avail)
    except (wave.Error, EOFError, OSError) as exc:
        raise AudioCraftError(f"Failed to read WAV slice from {source_wav}: {exc}") from exc

    expected_bytes = avail * channels * 2
    if len(raw) != expected_bytes:
        raise AudioCraftError(
            f"Corrupt or truncated WAV data in {source_wav}: expected {expected_bytes} bytes, "
            f"got {len(raw)}"
        )
    pcm_i16 = np.frombuffer(raw, dtype="<i2").reshape(-1, channels)
    pcm: NDArray[np.float64] = np.asarray(pcm_i16, dtype=np.float64) / np.float64(32768.0)
    if pcm.shape[0] < target_samples:
        pad_n = target_samples - pcm.shape[0]
        tail_val = pcm[-1:, :]
        taper = np.linspace(1.0, 0.0, pad_n, dtype=np.float64)[:, np.newaxis]
        pad = np.repeat(tail_val, pad_n, axis=0) * taper
        return np.concatenate((pcm, pad), axis=0).astype(np.float64, copy=False)
    return np.array(pcm, dtype=np.float64, copy=True)


def assemble_seamless_dialogue_wav(
    source_media: Path,
    spans: Sequence[Any],
    dest_wav: Path,
    *,
    sample_rate: int = 48_000,
    channels: int = 2,
    handle_ms: float = 24.0,
    room_tone_mix: float = 0.35,
    ffmpeg: Path | None = None,
    source_wav_48k: Path | None = None,
) -> Path:
    """Assemble multi-span dialogue via equal-power room-tone crossfades with 0.000 ms drift.

    Uses symmetric ``±(handle_ms / 2)`` audio handles around each interior edit boundary and
    delegates seam blending to :func:`extract_local_room_tone` + :func:`blend_audio_splice`,
    guaranteeing exact sample-accurate duration ``sum(span_samples)`` with zero fade-to-zero
    silence suck-out and BS.1770-5 ``-1.0 dBTP`` true-peak safety (D-425).

    When ``source_wav_48k`` is provided, slices 16-bit PCM directly via stdlib ``wave`` + NumPy
    with zero FFmpeg subprocesses and strict fail-stop on corrupt/missing/mismatched WAVs.
    """
    import numpy as np

    from hawedit.atomic_fs import replace_atomic
    from hawedit.captions import find_ffmpeg

    if not spans:
        raise AudioCraftError("assemble_seamless_dialogue_wav requires at least one span")
    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if channels not in (1, 2):
        raise AudioCraftError(f"channels must be 1 or 2, got {channels}")
    if not math.isfinite(handle_ms) or handle_ms < 4.0:
        raise AudioCraftError(f"handle_ms must be finite and >= 4.0, got {handle_ms!r}")
    if not math.isfinite(room_tone_mix) or not (0.0 <= room_tone_mix <= 1.0):
        raise AudioCraftError(f"room_tone_mix must be finite in [0.0, 1.0], got {room_tone_mix!r}")

    ffmpeg_bin: Path | None = None
    if source_wav_48k is not None:
        if not source_wav_48k.is_file() or source_wav_48k.stat().st_size == 0:
            raise AudioCraftError(f"Source 48k WAV file not found or empty: {source_wav_48k}")
    else:
        if not source_media.is_file():
            raise AudioCraftError(f"Source media file not found: {source_media}")
        ffmpeg_bin = ffmpeg if ffmpeg is not None else find_ffmpeg()
        if ffmpeg_bin is None:
            raise AudioCraftError("FFmpeg binary is required for assemble_seamless_dialogue_wav")

    half_h_samples = max(2, int(round((handle_ms / 2.0) * sample_rate / 1000.0)))
    half_h_ms = half_h_samples * 1000.0 / sample_rate
    n_spans = len(spans)

    span_specs: list[tuple[float, int, int, int, int]] = []
    total_expected_samples = 0
    for idx, span in enumerate(spans):
        in_ms = int(span.source_in_ms)
        out_ms = int(span.source_out_ms)
        if in_ms < 0:
            raise AudioCraftError(f"Span[{idx}] has negative source_in_ms: {in_ms}")
        if out_ms <= in_ms:
            raise AudioCraftError(f"Span[{idx}] has non-positive duration: [{in_ms}, {out_ms}] ms")
        span_n = max(1, int(round((out_ms - in_ms) * sample_rate / 1000.0)))
        total_expected_samples += span_n

        req_pre_ms = min(half_h_ms, float(in_ms)) if idx > 0 else 0.0
        pre_n = int(round(req_pre_ms * sample_rate / 1000.0))
        req_pre_ms = pre_n * 1000.0 / sample_rate
        post_n = half_h_samples if idx < n_spans - 1 else 0
        slice_start_ms = max(0.0, float(in_ms) - req_pre_ms)
        want_n = pre_n + span_n + post_n
        span_specs.append((slice_start_ms, want_n, pre_n, span_n, post_n))

    decoded_slices: list[tuple[NDArray[np.float64], int, int, int]] = []
    if source_wav_48k is not None:
        try:
            with wave.open(str(source_wav_48k), "rb") as wf_in:
                wav_sr = wf_in.getframerate()
                wav_ch = wf_in.getnchannels()
                wav_sw = wf_in.getsampwidth()
                wav_frames = wf_in.getnframes()
                if wav_sr != sample_rate:
                    raise AudioCraftError(
                        f"source_wav_48k sample_rate mismatch: "
                        f"expected {sample_rate} Hz, got {wav_sr} Hz"
                    )
                if wav_ch != channels:
                    raise AudioCraftError(
                        f"source_wav_48k channel mismatch: expected {channels}, got {wav_ch}"
                    )
                if wav_sw != 2:
                    raise AudioCraftError(
                        f"source_wav_48k must be 16-bit PCM (sampwidth=2), got sampwidth={wav_sw}"
                    )
                if wav_frames <= 0:
                    raise AudioCraftError(
                        f"source_wav_48k contains 0 audio frames: {source_wav_48k}"
                    )
                for slice_start_ms, want_n, pre_n, span_n, post_n in span_specs:
                    pcm = _slice_wav_48k_pcm(
                        wf_in,
                        slice_start_ms,
                        want_n,
                        sample_rate=sample_rate,
                        channels=channels,
                        total_frames=wav_frames,
                        source_wav=source_wav_48k,
                    )
                    decoded_slices.append((pcm, pre_n, span_n, post_n))
        except AudioCraftError:
            raise
        except (wave.Error, EOFError, OSError) as exc:
            raise AudioCraftError(f"Corrupt or unreadable WAV {source_wav_48k}: {exc}") from exc
    else:
        assert ffmpeg_bin is not None
        for slice_start_ms, want_n, pre_n, span_n, post_n in span_specs:
            slice_dur_ms = want_n * 1000.0 / sample_rate
            pcm = _decode_media_audio_slice(
                source_media,
                slice_start_ms,
                slice_dur_ms,
                sample_rate=sample_rate,
                channels=channels,
                ffmpeg_bin=ffmpeg_bin,
            )
            if pcm.shape[0] > want_n:
                pcm = pcm[:want_n]
            elif pcm.shape[0] < want_n:
                pad = np.zeros((want_n - pcm.shape[0], channels), dtype=np.float64)
                pcm = np.concatenate((pcm, pad), axis=0)
            decoded_slices.append((pcm, pre_n, span_n, post_n))

    # Extract genuine local room tone from quiet valleys across the decoded spans.
    room_tone: RoomToneSample | None = None
    if room_tone_mix > 0.0 and n_spans > 1:
        pool_pcm = np.concatenate(
            [buf[pre_n : pre_n + span_n] for buf, pre_n, span_n, _ in decoded_slices], axis=0
        )
        quiet_spans = _detect_quiet_room_tone_intervals(pool_pcm, sample_rate)
        if quiet_spans:
            try:
                room_tone = extract_local_room_tone(
                    pool_pcm,
                    sample_rate,
                    quiet_spans,
                    duration_ms=max(200.0, handle_ms * 2.0),
                    max_rms_dbfs=-24.0,
                    min_interval_ms=20.0,
                    require_nonzero_floor=True,
                )
            except AudioCraftError:
                room_tone = None

    first_buf, first_pre, first_span_n, _ = decoded_slices[0]
    pieces: list[NDArray[np.float64]] = []
    tail_buf: NDArray[np.float64] = first_buf[first_pre:].copy()
    tail_cut_idx = first_span_n
    local_ctx = max(half_h_samples * 4, int(round(0.05 * sample_rate)))

    for idx in range(1, n_spans):
        right_buf, right_pre, right_span_n, _ = decoded_slices[idx]
        # Flush the already-finished prefix so each seam splice operates in O(1) memory/time.
        keep_start = max(0, tail_cut_idx - local_ctx)
        if keep_start > 0:
            pieces.append(tail_buf[:keep_start])
            tail_buf = tail_buf[keep_start:].copy()
            tail_cut_idx -= keep_start

        avail_left_post = max(0, int(tail_buf.shape[0]) - tail_cut_idx)
        avail_left_pre = tail_cut_idx
        avail_right_pre = right_pre
        avail_right_post = right_span_n
        local_half = min(
            half_h_samples,
            avail_left_post,
            avail_left_pre,
            avail_right_pre,
            avail_right_post,
        )
        if local_half >= 2:
            local_handle_ms = (2 * local_half) * 1000.0 / sample_rate
            left_cut_ms = tail_cut_idx * 1000.0 / sample_rate
            right_cut_ms = right_pre * 1000.0 / sample_rate
            blended = blend_audio_splice(
                tail_buf,
                right_buf,
                sample_rate,
                handle_ms=local_handle_ms,
                left_cut_ms=left_cut_ms,
                right_cut_ms=right_cut_ms,
                room_tone=room_tone,
                room_tone_mix=room_tone_mix if room_tone is not None else 0.0,
                true_peak_ceiling_dbfs=DEFAULT_TRUE_PEAK_CEILING_DBFS,
                on_true_peak_exceed="gain_guard",
            )
            tail_buf = np.asarray(blended.pcm, dtype=np.float64)
            if tail_buf.ndim == 1:
                tail_buf = tail_buf[:, np.newaxis]
            # Only propagate gain to already-flushed pieces when blend_audio_splice applied
            # uniform scaling across tail_buf; local seam dips leave non-seam audio at 1.0x.
            if (
                pieces
                and blended.gain_guard_applied
                and blended.gain_guard_scope == "uniform"
                and blended.applied_gain_db < 0.0
            ):
                scale_lin = 10.0 ** (blended.applied_gain_db / 20.0)
                pieces = [p * scale_lin for p in pieces]
            tail_cut_idx += right_span_n
        else:
            # Rare edge case (e.g. span starts at 0 ms with zero pre-handle): keep exact length
            # with a tiny 4 ms cosine ramp so there is no step discontinuity or drift.
            ramp_n = min(max(2, int(round(0.004 * sample_rate))), tail_cut_idx, right_span_n)
            left_part = tail_buf[:tail_cut_idx].copy()
            right_part = right_buf[right_pre:].copy()
            theta = (np.arange(ramp_n, dtype=np.float64) + 0.5) / float(ramp_n) * (0.5 * math.pi)
            left_part[-ramp_n:] *= np.cos(theta)[:, np.newaxis]
            right_part[:ramp_n] *= np.sin(theta)[:, np.newaxis]
            tail_buf = np.concatenate((left_part, right_part), axis=0)
            tail_cut_idx += right_span_n

    pieces.append(tail_buf)
    assembled = np.concatenate(pieces, axis=0) if len(pieces) > 1 else pieces[0]
    final_pcm = assembled[:total_expected_samples]
    if final_pcm.shape[0] < total_expected_samples:
        pad = np.zeros((total_expected_samples - final_pcm.shape[0], channels), dtype=np.float64)
        final_pcm = np.concatenate((final_pcm, pad), axis=0)

    # Single final BS.1770-5 true-peak guard pass (O(N), uniform gain across entire clip).
    peak_dbfs = measure_true_peak_dbfs(final_pcm, sample_rate)
    if math.isfinite(peak_dbfs) and peak_dbfs > DEFAULT_TRUE_PEAK_CEILING_DBFS:
        atten = 10.0 ** ((DEFAULT_TRUE_PEAK_CEILING_DBFS - peak_dbfs) / 20.0)
        final_pcm = final_pcm * atten

    pcm_i16 = np.clip(np.rint(final_pcm * 32767.0), -32768.0, 32767.0).astype("<i2")
    dest_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=dest_wav.parent, prefix=f".{dest_wav.stem}.", suffix=".wav", delete=False
    ) as tmp_f:
        tmp_path = Path(tmp_f.name)
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_i16.tobytes())
        replace_atomic(tmp_path, dest_wav)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest_wav


def _estimate_room_snr_and_reverb(
    pcm_2d: NDArray[np.float64], sample_rate: int
) -> tuple[float, float]:
    """Estimate speech SNR (dB) and forward-smearing reverberation tail ratio in pure NumPy."""
    import numpy as np

    mono = np.mean(pcm_2d, axis=1)
    frame_n = max(16, int(round(0.020 * sample_rate)))
    hop_n = max(8, frame_n // 2)
    n_samples = int(mono.shape[0])
    if n_samples < frame_n:
        rms = float(np.sqrt(np.mean(mono * mono)))
        return (60.0 if rms <= 1e-6 else 30.0), 0.0

    n_frames = 1 + (n_samples - frame_n) // hop_n
    starts = np.arange(n_frames, dtype=np.intp) * hop_n
    idx = starts[:, np.newaxis] + np.arange(frame_n, dtype=np.intp)[np.newaxis, :]
    frames = mono[idx]
    powers = np.mean(frames * frames, axis=1)
    max_pow = float(np.max(powers))
    if max_pow <= 1e-12:
        return 60.0, 0.0

    p_speech = float(np.percentile(powers, 90))
    p_noise = float(np.percentile(powers, 15))
    if p_noise <= 1e-12:
        snr_db = 60.0
    else:
        snr_db = max(-20.0, min(60.0, 10.0 * math.log10(max(p_speech, 1e-12) / p_noise)))

    # Causal forward-smearing reverberation estimator:
    # Compare post-peak tail energy (+20..+140 ms past the burst's >=55% core) against
    # symmetric pre-onset energy (-140..-20 ms before the core). Stationary noise and symmetric
    # dry speech cancel out (post ~= pre), while causal RIR smears energy forward (post >> pre).
    env = np.sqrt(np.maximum(powers, 0.0))
    speech_rms = math.sqrt(max(p_speech, 1e-12))
    noise_rms = math.sqrt(max(p_noise, 0.0))
    core_thresh = max(0.55 * speech_rms, noise_rms * 2.5 + 1e-5)
    active = env >= core_thresh

    excess_ratios: list[float] = []
    k = 0
    while k < n_frames:
        if not active[k]:
            k += 1
            continue
        run_s = k
        while k < n_frames and active[k]:
            k += 1
        run_e = k
        burst_peak = float(np.max(env[run_s:run_e]))
        if burst_peak <= 1e-6:
            continue
        post_lo = run_e + 2
        post_hi = min(n_frames, run_e + 14)
        if post_lo < post_hi:
            for p_i in range(post_lo, post_hi):
                if active[p_i]:
                    post_hi = p_i
                    break
        if post_hi - post_lo < 3:
            continue
        post_rms = float(np.mean(env[post_lo:post_hi]))
        pre_hi = max(0, run_s - 2)
        pre_lo = max(0, run_s - 14)
        if pre_lo < pre_hi:
            for p_i in range(pre_hi - 1, pre_lo - 1, -1):
                if active[p_i]:
                    pre_lo = p_i + 1
                    break
        pre_rms = float(np.mean(env[pre_lo:pre_hi])) if pre_hi - pre_lo >= 3 else noise_rms
        excess = max(0.0, post_rms - pre_rms) / burst_peak
        excess_ratios.append(excess)

    reverb_ratio = float(np.median(excess_ratios)) if excess_ratios else 0.0
    return snr_db, reverb_ratio


def _resample_1d_bandlimited(sig: NDArray[np.float64], target_len: int) -> NDArray[np.float64]:
    """Bandlimited real-FFT resampling (eliminates 8-24 kHz aliasing around 16 kHz GTCRN)."""
    import numpy as np

    n = int(sig.shape[0])
    if n == target_len:
        return sig.copy()
    if target_len <= 1 or n <= 1:
        return np.zeros(target_len, dtype=np.float64)
    spec = np.fft.rfft(sig)
    out_bins = target_len // 2 + 1
    out_spec = np.zeros(out_bins, dtype=np.complex128)
    n_copy = min(spec.shape[0], out_bins)
    out_spec[:n_copy] = spec[:n_copy]
    # Split/double the Nyquist bin symmetrically when transitioning across even lengths.
    if n < target_len and n % 2 == 0 and n_copy > 1:
        out_spec[n_copy - 1] *= 0.5
    elif n > target_len and target_len % 2 == 0 and n_copy > 1:
        out_spec[n_copy - 1] = 2.0 * out_spec[n_copy - 1].real + 0.0j
    resampled = np.fft.irfft(out_spec, n=target_len) * (float(target_len) / float(n))
    return np.asarray(resampled, dtype=np.float64)


def _run_gtcrn_onnx(
    pcm_2d: NDArray[np.float64],
    sample_rate: int,
    model_path: Path,
) -> NDArray[np.float64]:
    """Run an Apache-2.0 GTCRN ONNX speech-enhancement checkpoint via ``onnxruntime``."""
    import numpy as np

    if not model_path.is_file() or model_path.stat().st_size == 0:
        raise AudioCraftError(f"GTCRN ONNX model not found or empty: {model_path}")
    try:
        import onnxruntime as ort  # type: ignore[import-untyped]
    except ImportError as exc:
        raise AudioCraftError(f"onnxruntime is required for GTCRN speech rescue: {exc}") from exc

    try:
        session = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
    except Exception as exc:
        raise AudioCraftError(f"Failed to load GTCRN ONNX model {model_path}: {exc}") from exc

    inputs = session.get_inputs()
    if not inputs:
        raise AudioCraftError(f"GTCRN ONNX model {model_path} declares zero inputs")
    primary = inputs[0]
    p_shape = list(primary.shape)
    n_samples, channels = pcm_2d.shape
    out_2d = np.empty_like(pcm_2d)

    # Support both STFT 4D GTCRN checkpoints (1, 257, T_or_1, 2) + optional caches
    # and direct 2D/3D waveform ONNX denoisers.
    if len(p_shape) == 4:
        gtcrn_sr = 16_000
        n_fft = 512
        hop = 256
        win = np.sqrt(
            0.5 - 0.5 * np.cos(2.0 * math.pi * np.arange(n_fft, dtype=np.float64) / n_fft)
        )
        time_dim = p_shape[2]
        streaming = isinstance(time_dim, int) and time_dim == 1

        for ch in range(channels):
            sig_16k_len = max(n_fft, int(round(n_samples * gtcrn_sr / float(sample_rate))))
            sig_16k = (
                _resample_1d_bandlimited(pcm_2d[:, ch], sig_16k_len)
                if sample_rate != gtcrn_sr
                else pcm_2d[:, ch].copy()
            )
            pad_r = (hop - (sig_16k.shape[0] % hop)) % hop
            padded = np.pad(sig_16k, (n_fft, n_fft + pad_r), mode="constant")
            n_frames = (padded.shape[0] - n_fft) // hop + 1
            starts = np.arange(n_frames, dtype=np.intp) * hop
            frames = padded[starts[:, np.newaxis] + np.arange(n_fft, dtype=np.intp)[np.newaxis, :]]
            spec = np.fft.rfft(frames * win[np.newaxis, :], axis=1)  # (T, F)
            ri = np.stack((spec.real, spec.imag), axis=-1).transpose(1, 0, 2).astype(np.float32)

            caches: dict[str, NDArray[np.float32]] = {}
            for inp in inputs[1:]:
                c_shape = [int(d) if isinstance(d, int) and d > 0 else 1 for d in inp.shape]
                caches[inp.name] = np.zeros(c_shape, dtype=np.float32)

            try:
                if streaming:
                    enh_frames = np.empty_like(ri)
                    for t_i in range(n_frames):
                        feed: dict[str, Any] = {primary.name: ri[:, t_i : t_i + 1, :][np.newaxis]}
                        feed.update(caches)
                        outs = session.run(None, feed)
                        enh_frames[:, t_i : t_i + 1, :] = np.asarray(outs[0], dtype=np.float32)[0]
                        for c_idx, inp in enumerate(inputs[1:], start=1):
                            if c_idx < len(outs):
                                caches[inp.name] = np.asarray(outs[c_idx], dtype=np.float32)
                else:
                    feed = {primary.name: ri[np.newaxis]}
                    feed.update(caches)
                    outs = session.run(None, feed)
                    enh_frames = np.asarray(outs[0], dtype=np.float32)[0]
            except Exception as exc:
                raise AudioCraftError(f"GTCRN ONNX inference failed: {exc}") from exc

            enh_spec = (enh_frames[:, :, 0] + 1j * enh_frames[:, :, 1]).T  # (T, F)
            time_frames = np.fft.irfft(enh_spec, n=n_fft, axis=1) * win[np.newaxis, :]
            recon = np.zeros(padded.shape[0], dtype=np.float64)
            norm = np.zeros(padded.shape[0], dtype=np.float64)
            win_sq = win * win
            for t_i in range(n_frames):
                s = int(starts[t_i])
                recon[s : s + n_fft] += time_frames[t_i]
                norm[s : s + n_fft] += win_sq
            valid = recon[n_fft : n_fft + sig_16k.shape[0]] / np.maximum(
                norm[n_fft : n_fft + sig_16k.shape[0]], 1e-12
            )
            out_2d[:, ch] = (
                _resample_1d_bandlimited(valid, n_samples) if sample_rate != gtcrn_sr else valid
            )
    else:
        for ch in range(channels):
            sig = pcm_2d[:, ch].astype(np.float32)
            tensor = sig[np.newaxis, np.newaxis, :] if len(p_shape) == 3 else sig[np.newaxis, :]
            try:
                outs = session.run(None, {primary.name: tensor})
            except Exception as exc:
                raise AudioCraftError(f"GTCRN ONNX inference failed: {exc}") from exc
            enh: NDArray[np.float64] = np.asarray(outs[0], dtype=np.float64).ravel()
            if enh.shape[0] != n_samples:
                enh = _resample_1d_bandlimited(enh, n_samples)
            out_2d[:, ch] = enh

    if not bool(np.all(np.isfinite(out_2d))):
        raise AudioCraftError("GTCRN ONNX produced non-finite audio samples")
    return out_2d


def apply_adaptive_speech_rescue(
    pcm: ArrayLike,
    sample_rate: int,
    *,
    mode: SpeechRescueMode = "auto",
    gtcrn_onnx_path: Path | None = None,
    snr_bypass_db: float = DEFAULT_SNR_BYPASS_DB,
    reverb_tail_threshold: float = DEFAULT_REVERB_TAIL_THRESHOLD,
) -> tuple[NDArray[np.float64], SpeechRescueReport]:
    """Adaptively bypass clean studio mics or engage WPE dereverb / optional GTCRN ONNX.

    - ``mode="off"``: transparent passthrough (zero modification).
    - ``mode="auto"``: measures room SNR & causal reverberation tail; cleanly bypasses clean
      studio mics (``snr >= snr_bypass_db`` and non-reverberant), engages ``wpe_dereverb_numpy``
      when reverberant, and runs optional Apache-2.0 GTCRN ONNX when ``gtcrn_onnx_path`` is
      provided & noisy.
    - ``mode="wpe"``: forces ``wpe_dereverb_numpy`` dereverberation.
    - ``mode="gtcrn"``: strict fail-stop requiring an existing ``gtcrn_onnx_path``.
    """
    import numpy as np

    if sample_rate <= 0:
        raise AudioCraftError(f"sample_rate must be positive, got {sample_rate}")
    if mode not in _VALID_SPEECH_RESCUE_MODES:
        raise AudioCraftError(
            f"Unsupported speech rescue mode {mode!r}; expected one of "
            f"{sorted(_VALID_SPEECH_RESCUE_MODES)}"
        )
    if not math.isfinite(snr_bypass_db):
        raise AudioCraftError(f"snr_bypass_db must be finite, got {snr_bypass_db!r}")
    if not math.isfinite(reverb_tail_threshold) or reverb_tail_threshold < 0.0:
        raise AudioCraftError(
            f"reverb_tail_threshold must be finite and >= 0, got {reverb_tail_threshold!r}"
        )

    gtcrn_path = Path(gtcrn_onnx_path) if gtcrn_onnx_path is not None else None
    if mode == "gtcrn":
        if gtcrn_path is None or not gtcrn_path.is_file():
            raise AudioCraftError(
                f"Speech rescue mode='gtcrn' requires an existing gtcrn_onnx_path, got {gtcrn_path}"
            )
    elif gtcrn_path is not None and not gtcrn_path.is_file():
        raise AudioCraftError(f"Configured gtcrn_onnx_path does not exist: {gtcrn_path}")

    t0 = time.perf_counter()
    data_2d, was_1d = _as_pcm_2d(pcm, name="pcm")
    channels = data_2d.shape[1]
    snr_db, reverb_ratio = _estimate_room_snr_and_reverb(data_2d, sample_rate)

    if mode == "off":
        out = data_2d[:, 0].copy() if was_1d else data_2d.copy()
        return out, SpeechRescueReport(
            mode_requested="off",
            action_taken="bypass_off",
            estimated_snr_db=snr_db,
            reverb_tail_ratio=reverb_ratio,
            bypassed=True,
            wpe_applied=False,
            gtcrn_applied=False,
            wall_s=time.perf_counter() - t0,
            sample_rate=sample_rate,
            channels=channels,
        )

    # Clean studio mics (SNR >= 25 dB) require a stricter reverb tail threshold so natural room
    # breath isn't over-processed by WPE, while genuinely reverberant rooms still engage cleanly.
    effective_reverb_threshold = (
        max(reverb_tail_threshold, 0.085) if snr_db >= 25.0 else reverb_tail_threshold
    )
    run_wpe = mode == "wpe" or (mode == "auto" and reverb_ratio >= effective_reverb_threshold)
    run_gtcrn = mode == "gtcrn" or (
        mode == "auto" and snr_db < snr_bypass_db and gtcrn_path is not None
    )

    if not run_wpe and not run_gtcrn:
        action: SpeechRescueAction = (
            "bypass_clean" if snr_db >= snr_bypass_db else "bypass_no_gtcrn"
        )
        out = data_2d[:, 0].copy() if was_1d else data_2d.copy()
        return out, SpeechRescueReport(
            mode_requested=mode,
            action_taken=action,
            estimated_snr_db=snr_db,
            reverb_tail_ratio=reverb_ratio,
            bypassed=True,
            wpe_applied=False,
            gtcrn_applied=False,
            wall_s=time.perf_counter() - t0,
            sample_rate=sample_rate,
            channels=channels,
        )

    work = data_2d
    if run_wpe:
        wpe_res = wpe_dereverb_numpy(work, sample_rate)
        work = np.asarray(wpe_res.pcm, dtype=np.float64)
        if work.ndim == 1:
            work = work[:, np.newaxis]
    if run_gtcrn:
        assert gtcrn_path is not None
        work = _run_gtcrn_onnx(work, sample_rate, gtcrn_path)

    if run_wpe and run_gtcrn:
        taken: SpeechRescueAction = "wpe+gtcrn"
    elif run_wpe:
        taken = "wpe"
    else:
        taken = "gtcrn"

    out = work[:, 0] if was_1d else work
    return out, SpeechRescueReport(
        mode_requested=mode,
        action_taken=taken,
        estimated_snr_db=snr_db,
        reverb_tail_ratio=reverb_ratio,
        bypassed=False,
        wpe_applied=run_wpe,
        gtcrn_applied=run_gtcrn,
        wall_s=time.perf_counter() - t0,
        sample_rate=sample_rate,
        channels=channels,
    )
