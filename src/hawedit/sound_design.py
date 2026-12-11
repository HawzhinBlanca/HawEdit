"""Procedural cinema micro-SFX synthesis for short-form editorial polish (D-376).

Synthesizes ultra-subtle, copyright-free broadcast audio textures using only the Python
standard library (`array`, `math`, `wave`):

1. Opening hook velvet sub-thump (0 ms, 300 ms): warm 92 Hz -> 44 Hz pitch drop at -23 dBFS
   giving the frame-0 hook card tactile broadcast presence without muddying voice.
2. Jump-cut airy whooshes (max 6 per reel, >= 5.0 s spacing): soft 180 ms Hann-windowed
   low-pass noise breeze sweeping 180 -> 720 -> 220 Hz at -26 dBFS centered on A/B cuts.

Mixed softly under dialogue via `amix=normalize=0` prior to two-pass linear `-14.0 LUFS`
loudnorm so speech loudness and true-peak ceilings remain strictly within broadcast spec.
"""

from __future__ import annotations

import array
import cmath
import json
import math
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

__all__ = [
    "DEFAULT_SFX_SAMPLE_RATE",
    "MusicMood",
    "resolve_mood_music_stem",
    "select_sfx_transitions_ms",
    "write_cinema_sfx_wav",
]

MusicMood = Literal["none", "curious", "cinematic", "energetic"]
DEFAULT_SFX_SAMPLE_RATE: Final[int] = 48_000
_HOOK_THUMP_GAIN: Final[float] = 0.070  # ~ -23 dBFS
_WHOOSH_GAIN: Final[float] = 0.050  # ~ -26 dBFS
_AMBIENT_BASE_GAIN: Final[float] = 0.036  # ~ -29 dBFS unducked (subtle dark-studio bed)
_AMBIENT_DUCK_FACTOR: Final[float] = 0.42  # ~ -7.5 dB extra ducking under active speech
_STEM_TARGET_RMS: Final[float] = 0.050  # ~ -26 dBFS unducked music stem ceiling
_STEM_PEAK_CEILING: Final[float] = 0.35  # ~ -9.1 dBFS peak headroom so sparse impulses never clip
_STEM_DUCK_FACTOR: Final[float] = 0.316  # -10 dB smooth ducking under active speech
_TWO_PI: Final[float] = 2.0 * math.pi

# Warm studio harmonic chord tables (Hz) for 100% copyright-free procedural CC0 ambient beds.
_MOOD_CHORDS_HZ: Final[dict[str, tuple[tuple[float, ...], ...]]] = {
    "curious": (
        (110.0, 164.81, 220.0, 261.63),  # A minor 7 warm pad
        (87.31, 130.81, 174.61, 220.0),  # F major 7
        (98.00, 146.83, 196.0, 246.94),  # G6
        (110.0, 164.81, 220.0, 293.66),  # A sus4
    ),
    "cinematic": (
        (73.42, 110.0, 146.83, 174.61),  # D minor deep studio pad
        (87.31, 130.81, 174.61, 220.0),  # F major
        (65.41, 98.00, 130.81, 196.0),  # C5 open
        (82.41, 123.47, 164.81, 196.0),  # E minor
    ),
    "energetic": (
        (130.81, 196.0, 261.63, 329.63),  # C major bright pulse
        (146.83, 220.0, 293.66, 349.23),  # D minor 7
        (110.0, 164.81, 220.0, 261.63),  # A minor
        (98.00, 146.83, 196.0, 246.94),  # G major
    ),
}


def select_sfx_transitions_ms(
    jump_cuts_ms: Sequence[int],
    duration_ms: int,
    *,
    min_spacing_ms: int = 5_000,
    max_count: int = 6,
) -> tuple[int, ...]:
    """Select well-spaced jump-cut timestamps for tasteful airy transition whooshes."""
    if duration_ms < 4_000 or max_count <= 0:
        return ()
    selected: list[int] = []
    min_t = 2_000
    max_t = duration_ms - 1_500
    for t in sorted(int(x) for x in jump_cuts_ms):
        if t < min_t or t > max_t:
            continue
        if selected and (t - selected[-1]) < min_spacing_ms:
            continue
        selected.append(t)
        if len(selected) >= max_count:
            break
    return tuple(selected)


def _load_pcm_wav_mono_float(stem_path: Path, target_rate: int) -> array.array[float]:
    """Load a 16-bit PCM WAV music stem as normalized mono float samples at ``target_rate``."""
    if not stem_path.is_file():
        raise FileNotFoundError(f"Custom music stem WAV not found: {stem_path}")
    try:
        with wave.open(str(stem_path), "rb") as wf:
            n_ch = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            src_rate = wf.getframerate()
            n_frames = wf.getnframes()
            raw = wf.readframes(n_frames)
    except (wave.Error, OSError) as exc:
        raise ValueError(f"Unreadable custom music stem WAV {stem_path}: {exc}") from exc

    if sampwidth != 2 or n_ch not in (1, 2) or src_rate <= 0 or n_frames <= 0:
        raise ValueError(
            f"Unsupported music stem WAV format in {stem_path}: "
            f"channels={n_ch}, sampwidth={sampwidth}, rate={src_rate}, frames={n_frames} "
            "(expected non-empty 16-bit mono/stereo PCM WAV)"
        )

    import numpy as np

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float64)
    if n_ch == 1:
        mono_arr = samples * (1.0 / 32768.0)
    else:
        pairs = (samples.size // 2) * 2
        mono_arr = (samples[:pairs:2] + samples[1:pairs:2]) * (0.5 / 32768.0)
    if mono_arr.size == 0:
        raise ValueError(f"Custom music stem WAV contains zero samples: {stem_path}")

    if src_rate != target_rate:
        out_len = max(1, round(mono_arr.size * target_rate / float(src_rate)))
        if out_len == 1 or mono_arr.size == 1:
            mono_arr = np.full(out_len, float(mono_arr[0]), dtype=np.float64)
        else:
            src_x = np.arange(mono_arr.size, dtype=np.float64)
            dst_x = np.linspace(0.0, float(mono_arr.size - 1), num=out_len, dtype=np.float64)
            mono_arr = np.interp(dst_x, src_x, mono_arr)

    rms = float(np.sqrt(np.mean(mono_arr * mono_arr)))
    peak = float(np.max(np.abs(mono_arr)))
    if rms > 1e-6:
        gain = min(_STEM_TARGET_RMS / rms, _STEM_PEAK_CEILING / max(peak, 1e-6))
        mono_arr = mono_arr * gain
    mono = array.array("f")
    mono.frombytes(mono_arr.astype(np.float32).tobytes())
    return mono


def _build_duck_envelope(
    total_samples: int,
    sample_rate: int,
    speech_intervals_ms: Sequence[tuple[int, int]],
    *,
    duck_factor: float,
    attack_ms: float,
    release_ms: float,
) -> tuple[list[float], int]:
    """Compute a smooth 20 ms speech-ducking envelope with independent attack/release."""
    duck_step = max(1, sample_rate // 50)
    n_blocks = max(1, (total_samples + duck_step - 1) // duck_step)
    target = [1.0] * n_blocks
    for sp_s, sp_e in speech_intervals_ms:
        b0 = max(0, int(sp_s * 50 // 1000))
        b1 = min(n_blocks, int(sp_e * 50 // 1000) + 1)
        for b in range(b0, b1):
            target[b] = duck_factor

    block_ms = 20.0
    att_a = 1.0 - math.exp(-block_ms / max(1.0, attack_ms))
    rel_a = 1.0 - math.exp(-block_ms / max(1.0, release_ms))
    env = list(target)
    for b in range(1, n_blocks):
        alpha = att_a if target[b] < env[b - 1] else rel_a
        env[b] = env[b - 1] + alpha * (target[b] - env[b - 1])
    # One gentle lookahead pass so ducking begins slightly ahead of phrase onset.
    for b in range(n_blocks - 2, -1, -1):
        if env[b + 1] < env[b]:
            env[b] = env[b] + att_a * (env[b + 1] - env[b])
    return env, duck_step


_DISALLOWED_STEM_LICENSE_MARKERS: Final[tuple[str, ...]] = (
    "noncommercial",
    "non-commercial",
    "non commercial",
    "cc-by-nc",
    "by-nc",
    "by-nd",
    "by-sa",
    "agpl",
    "gpl",
    "lgpl",
    "proprietary",
    "all rights reserved",
)
_ALLOWED_STEM_LICENSE_MARKERS: Final[tuple[str, ...]] = (
    "cc0",
    "public domain",
    "mit",
    "apache",
    "bsd",
    "cc-by",
    "cc by",
    "royalty-free",
    "royalty free",
    "pixabay",
    "pexels",
)


def resolve_mood_music_stem(
    music_stem_dir: Path | None,
    mood: MusicMood,
) -> Path | None:
    """Resolve ``<music_stem_dir>/<mood>.wav`` with strict provenance & commercial-licence checks.

    Returns ``None`` when ``music_stem_dir`` is unset, ``mood == "none"``, or no stem exists for
    ``mood``. Raises ``ProvenanceViolation``/``ValueError`` fail-stop if a stem file exists without
    valid SHA-256 provenance or carries a missing, unknown, NonCommercial, or copyleft licence
    (D-002, D-425).
    """
    if music_stem_dir is None or mood == "none":
        return None
    if mood not in ("curious", "cinematic", "energetic"):
        raise ValueError(f"Unsupported music_mood: {mood!r}")
    import os
    import stat

    from hawedit.atomic_fs import is_reparse_point, read_bound_file
    from hawedit.render import ProvenanceViolation, assert_asset_provenance

    try:
        dir_st = os.lstat(music_stem_dir)
    except OSError as exc:
        raise ValueError(f"music_stem_dir does not exist: {music_stem_dir}") from exc
    if stat.S_ISLNK(dir_st.st_mode) or is_reparse_point(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
        raise ValueError(f"music_stem_dir must be a real non-symlink directory: {music_stem_dir}")
    candidate = music_stem_dir / f"{mood}.wav"
    if not os.path.lexists(candidate):
        return None

    assert_asset_provenance(candidate)
    prov_path = candidate.with_name(f"{candidate.name}.provenance.json")
    raw_sidecar = read_bound_file(
        prov_path,
        f"music stem provenance sidecar for {candidate.name}",
        max_bytes=65_536,
        error_cls=ProvenanceViolation,
    )
    meta = json.loads(raw_sidecar.decode("utf-8"))
    lic = " ".join(str(meta.get("license") or meta.get("licence") or "").strip().lower().split())
    if not lic:
        raise ValueError(
            f"Refusing music stem with missing/empty licence in provenance sidecar: {candidate}"
        )
    if any(bad in lic for bad in _DISALLOWED_STEM_LICENSE_MARKERS):
        raise ValueError(
            f"Refusing non-commercial or restricted music stem licence {lic!r} for {candidate}"
        )
    if not any(ok in lic for ok in _ALLOWED_STEM_LICENSE_MARKERS):
        raise ValueError(
            f"Refusing unrecognized music stem licence {lic!r} for {candidate} "
            "(must be CC0 / Public Domain / MIT / Apache / BSD / CC-BY / royalty-free commercial)"
        )
    return candidate


def write_cinema_sfx_wav(
    path: Path,
    duration_ms: int,
    *,
    transition_ms: Sequence[int] = (),
    broll_events_ms: Sequence[int] = (),
    pop_ms: Sequence[int] = (),
    riser_ms: Sequence[int] = (),
    sample_rate: int = DEFAULT_SFX_SAMPLE_RATE,
    include_hook_thump: bool = True,
    music_mood: MusicMood = "none",
    speech_intervals_ms: Sequence[tuple[int, int]] = (),
    music_stem_path: Path | None = None,
) -> Path:
    """Write a deterministic 16-bit mono PCM WAV bed of subtle cinema micro-SFX & music bed."""
    if duration_ms <= 0:
        raise ValueError(f"duration_ms must be positive, got {duration_ms}")
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")
    if music_mood not in ("none", "curious", "cinematic", "energetic"):
        raise ValueError(f"Unsupported music_mood: {music_mood!r}")

    import numpy as np

    total_samples = max(1, round(duration_ms * sample_rate / 1000.0))
    buf = np.zeros(total_samples, dtype=np.float32)

    def _apply_edge_fades(arr: NDArray[np.float32]) -> None:
        n_arr = int(arr.size)
        fade_in_n = min(n_arr, round(0.8 * sample_rate))
        fade_out_n = min(n_arr, round(1.2 * sample_rate))
        if fade_in_n > 0:
            arr[:fade_in_n] *= np.arange(fade_in_n, dtype=np.float32) * np.float32(
                1.0 / max(1, fade_in_n)
            )
        if fade_out_n > 0:
            arr[n_arr - fade_out_n :] *= np.arange(
                fade_out_n - 1, -1, -1, dtype=np.float32
            ) * np.float32(1.0 / max(1, fade_out_n))

    def _swept_two_pole_noise(
        count: int,
        n_sig: int,
        seed: int,
        f_lo: float,
        f_hi: float,
        blend: NDArray[np.float32],
    ) -> NDArray[np.float32]:
        rng = np.random.default_rng(seed)
        noises = rng.uniform(-1.0, 1.0, size=(count, n_sig)).astype(np.float32)
        # 512-sample impulse tail suffices for >=140 Hz 2-pole LPF (< -60 dB wraparound).
        nfft = 1 << (n_sig + 512 - 1).bit_length()
        freqs = np.fft.rfftfreq(nfft, d=1.0 / sample_rate)
        w = _TWO_PI * freqs / float(sample_rate)
        exp_jw = np.exp(-1j * w)

        def _h2(cutoff_hz: float) -> NDArray[np.complex64]:
            alpha = min(0.95, (_TWO_PI * cutoff_hz) / (_TWO_PI * cutoff_hz + sample_rate))
            h1 = alpha / (1.0 - (1.0 - alpha) * exp_jw)
            return np.asarray(h1 * h1, dtype=np.complex64)

        spec = np.fft.rfft(noises, n=nfft, axis=1)
        lp_lo = np.fft.irfft(spec * _h2(f_lo)[np.newaxis, :], n=nfft, axis=1)[:, :n_sig]
        lp_hi = np.fft.irfft(spec * _h2(f_hi)[np.newaxis, :], n=nfft, axis=1)[:, :n_sig]
        one_minus = (np.float32(1.0) - blend)[np.newaxis, :]
        return np.asarray(one_minus * lp_lo + blend[np.newaxis, :] * lp_hi, dtype=np.float32)

    # 0a. Optional custom 16-bit PCM WAV music stem with equal-power crossfade loop &
    # phrase-cadence voice ducking (80 ms attack, 260 ms release, -10 dB under speech, D-401).
    if music_stem_path is not None:
        stem_np = np.asarray(
            _load_pcm_wav_mono_float(music_stem_path, sample_rate), dtype=np.float32
        )
        stem_n = int(stem_np.size)
        xfade_n = min(round(0.400 * sample_rate), stem_n // 4) if stem_n >= 8 else 0
        stride = max(1, stem_n - xfade_n)
        smooth_duck, duck_step = _build_duck_envelope(
            total_samples,
            sample_rate,
            speech_intervals_ms,
            duck_factor=_STEM_DUCK_FACTOR,
            attack_ms=80.0,
            release_ms=260.0,
        )
        idx = np.arange(total_samples, dtype=np.int64)
        loop_idx = idx // stride
        pos = idx % stride
        stem_out = stem_np[pos].copy()
        if xfade_n > 0:
            xf_mask = (loop_idx > 0) & (pos < xfade_n) & ((stride + pos) < stem_n)
            if bool(np.any(xf_mask)):
                xf_pos = pos[xf_mask]
                p_xf = xf_pos.astype(np.float32) * np.float32(0.5 * math.pi / float(xfade_n))
                stem_out[xf_mask] = (
                    np.sin(p_xf) * stem_np[xf_pos] + np.cos(p_xf) * stem_np[stride + xf_pos]
                )
        _apply_edge_fades(stem_out)
        duck_full = np.repeat(np.asarray(smooth_duck, dtype=np.float32), duck_step)[:total_samples]
        buf += stem_out * duck_full

    # 0b. Optional subtle CC0 warm Rhodes-like ambient music pad, auto-ducked under speech.
    elif music_mood != "none":
        chords = _MOOD_CHORDS_HZ[music_mood]
        bar_s = 4.0 if music_mood != "energetic" else 2.5
        bar_n = max(1, round(bar_s * sample_rate))
        # Build 20 ms speech-ducking envelope for silky automatic voice ducking.
        duck_step = max(1, sample_rate // 50)
        n_blocks = (total_samples + duck_step - 1) // duck_step
        duck_env = [1.0] * n_blocks
        for sp_s, sp_e in speech_intervals_ms:
            b0 = max(0, int(sp_s * 50 // 1000))
            b1 = min(n_blocks, int(sp_e * 50 // 1000) + 1)
            for b in range(b0, b1):
                duck_env[b] = _AMBIENT_DUCK_FACTOR
        # Smooth duck envelope (100 ms attack/release).
        smooth_duck = list(duck_env)
        for b in range(1, n_blocks):
            smooth_duck[b] = 0.72 * smooth_duck[b - 1] + 0.28 * duck_env[b]
        for b in range(n_blocks - 2, -1, -1):
            smooth_duck[b] = 0.72 * smooth_duck[b + 1] + 0.28 * smooth_duck[b]

        pulse_hz = 2.0 if music_mood == "energetic" else 0.35
        inv_sr = 1.0 / float(sample_rate)
        # Exact steady-state transfer function of the 2-pole ~900 Hz documentary Rhodes LPF.
        pad_alpha = min(0.95, (_TWO_PI * 900.0) / (_TWO_PI * 900.0 + sample_rate))
        pole_r = 1.0 - pad_alpha

        def _h2_response(freq_hz: float) -> tuple[float, float]:
            w_rad = _TWO_PI * freq_hz * inv_sr
            h1 = pad_alpha / (1.0 - pole_r * cmath.exp(-1j * w_rad))
            h2 = h1 * h1
            return abs(h2), cmath.phase(h2)

        # Max harmonic is <= 700 Hz (Nyquist at sr/4 >= 8 kHz), so 4x coarse synthesis + linear
        # upsampling matches full-rate output within ~1e-4 while cutting trig work 4x.
        ds = 4 if (sample_rate >= 32_000 and bar_n % 4 == 0 and total_samples >= 16) else 1
        bar_n_c = bar_n // ds
        n_c = (total_samples - 1) // ds + 2 if ds > 1 else total_samples
        one_bar_env = np.power(
            np.sin(np.float32(math.pi / bar_n_c) * np.arange(bar_n_c, dtype=np.float32)),
            np.float32(0.35),
        )
        steps_c = np.arange(bar_n_c, dtype=np.float32) * np.float32(ds) + np.float32(1.0)
        pad_c = np.empty(n_c, dtype=np.float32)
        phases = [0.0, 0.0, 0.0, 0.0]
        shimmer_phase = 0.0
        for start_c in range(0, n_c, bar_n_c):
            end_c = min(n_c, start_c + bar_n_c)
            m_c = end_c - start_c
            st = steps_c[:m_c]
            chord = chords[(start_c // bar_n_c) % len(chords)]
            acc = np.zeros(m_c, dtype=np.float32)
            for k, freq in enumerate(chord):
                df = _TWO_PI * freq * inv_sr
                w_k = 0.40 if k == 0 else (0.24 if k == 1 else 0.16)
                g1, p1 = _h2_response(freq)
                g2, p2 = _h2_response(2.0 * freq)
                ph = np.float32(phases[k]) + np.float32(df) * st
                acc += np.float32(w_k * g1) * np.sin(ph + np.float32(p1))
                acc += np.float32(w_k * 0.16 * g2) * np.sin(np.float32(2.0) * ph + np.float32(p2))
                phases[k] = (phases[k] + df * (m_c * ds)) % _TWO_PI
            shimmer_f = chord[-1] + 0.6
            df_s = _TWO_PI * shimmer_f * inv_sr
            gs, ps = _h2_response(shimmer_f)
            acc += np.float32(0.06 * gs) * np.sin(
                np.float32(shimmer_phase + ps) + np.float32(df_s) * st
            )
            shimmer_phase = (shimmer_phase + df_s * (m_c * ds)) % _TWO_PI
            acc *= one_bar_env[:m_c]
            pad_c[start_c:end_c] = acc

        t_lfo = np.arange(n_c, dtype=np.float32) * np.float32(_TWO_PI * pulse_hz * ds * inv_sr)
        pad_c *= np.float32(_AMBIENT_BASE_GAIN) * (
            np.float32(0.86) + np.float32(0.14) * np.sin(t_lfo)
        )
        # Apply smooth ducking and edge fades at coarse rate before 4x upsample (4x less RAM bw).
        duck_arr = np.asarray(smooth_duck, dtype=np.float32)
        if ds == 4:
            c_idx = np.arange(n_c, dtype=np.int64) * 4
            pad_c *= duck_arr[np.minimum(n_blocks - 1, c_idx // duck_step)]
            fade_in_n = min(total_samples, round(0.8 * sample_rate))
            fade_out_n = min(total_samples, round(1.2 * sample_rate))
            if fade_in_n > 0:
                fi_c = min(n_c, (fade_in_n + 3) // 4)
                pad_c[:fi_c] *= np.minimum(
                    np.float32(1.0),
                    (c_idx[:fi_c].astype(np.float32) * np.float32(1.0 / max(1, fade_in_n))),
                )
            if fade_out_n > 0:
                fo_start = max(0, (total_samples - fade_out_n) // 4)
                rem_c = np.maximum(0, total_samples - 1 - c_idx[fo_start:])
                pad_c[fo_start:] *= np.minimum(
                    np.float32(1.0),
                    rem_c.astype(np.float32) * np.float32(1.0 / max(1, fade_out_n)),
                )
            base = pad_c[:-1]
            diff = pad_c[1:] - base
            up = np.empty((base.size, 4), dtype=np.float32)
            up[:, 0] = base
            up[:, 1] = base + np.float32(0.25) * diff
            up[:, 2] = base + np.float32(0.50) * diff
            up[:, 3] = base + np.float32(0.75) * diff
            buf += up.ravel()[:total_samples]
        else:
            _apply_edge_fades(pad_c)
            duck_full = np.repeat(duck_arr, duck_step)[:total_samples]
            buf += pad_c * duck_full

    # 1. Opening hook velvet sub-thump (0..300 ms): smooth 92 Hz -> 44 Hz pitch glide
    if include_hook_thump:
        thump_n = min(total_samples, round(0.300 * sample_rate))
        if thump_n > 0:
            attack_n = max(1, round(0.010 * sample_rate))
            j_th = np.arange(thump_n, dtype=np.float64)
            p_th = j_th / float(max(1, thump_n - 1))
            freq_th = 44.0 + 48.0 * np.exp(-5.0 * p_th)
            phase_th = np.cumsum((_TWO_PI / float(sample_rate)) * freq_th)
            env_th = np.where(
                j_th < attack_n,
                j_th / float(attack_n),
                np.exp(-4.2 * (j_th - attack_n) / float(thump_n)),
            )
            buf[:thump_n] += (_HOOK_THUMP_GAIN * env_th * np.sin(phase_th)).astype(np.float32)

    def _add_slice(start_idx: int, wave_arr: NDArray[np.float32]) -> None:
        w_len = int(wave_arr.size)
        if w_len == 0:
            return
        src_s = max(0, -start_idx)
        dst_s = max(0, start_idx)
        dst_e = min(total_samples, start_idx + w_len)
        if dst_e > dst_s:
            buf[dst_s:dst_e] += wave_arr[src_s : src_s + (dst_e - dst_s)]

    # 2. Tasteful airy whooshes centered on spaced A/B jump-cuts (180 ms Hann low-pass breeze)
    chosen = select_sfx_transitions_ms(transition_ms, duration_ms)
    whoosh_n = round(0.180 * sample_rate)
    if chosen and whoosh_n > 0:
        half_w = whoosh_n // 2
        j_w = np.arange(whoosh_n, dtype=np.float32)
        hann_w = np.sin(np.float32(math.pi / max(1, whoosh_n - 1)) * j_w)
        env_w = hann_w * hann_w
        swept_all = _swept_two_pole_noise(len(chosen), whoosh_n, 0x5EED_C1A5, 180.0, 720.0, env_w)
        gain_env_w = np.float32(_WHOOSH_GAIN * 2.2) * env_w
        for idx_c, cut_ms in enumerate(chosen):
            center = round(cut_ms * sample_rate / 1000.0)
            _add_slice(center - half_w, gain_env_w * swept_all[idx_c])

    # 2b. Subtle organic air-whoosh swells timed cleanly to visual B-roll reveals (D-425).
    if broll_events_ms:
        broll_chosen = select_sfx_transitions_ms(
            broll_events_ms, duration_ms, min_spacing_ms=3_500, max_count=6
        )
        br_n = round(0.220 * sample_rate)
        if broll_chosen and br_n > 0:
            br_half = br_n // 2
            j_br = np.arange(br_n, dtype=np.float32)
            hann_br = np.sin(np.float32(math.pi / max(1, br_n - 1)) * j_br)
            env_br = hann_br * hann_br
            swept_br = _swept_two_pole_noise(
                len(broll_chosen), br_n, 0xB401_15E3, 140.0, 640.0, env_br
            )
            gain_env_br = np.float32(_WHOOSH_GAIN * 1.9) * env_br
            for idx_b, b_ms in enumerate(broll_chosen):
                center = round(b_ms * sample_rate / 1000.0)
                _add_slice(center - br_half, gain_env_br * swept_br[idx_b])

    # 3. Crystalline broadcast chime-pop for Stat Cards & Insight Callouts (115 ms dual-layer)
    pop_chosen = select_sfx_transitions_ms(pop_ms, duration_ms, min_spacing_ms=2_500, max_count=8)
    pop_n = round(0.115 * sample_rate)
    if pop_chosen and pop_n > 0:
        pop_att = max(1, round(0.004 * sample_rate))
        j_p = np.arange(pop_n, dtype=np.float64)
        p_p = j_p / float(max(1, pop_n - 1))
        freq_p = 250.0 + 320.0 * np.exp(-8.0 * p_p)
        phase_p = np.cumsum((_TWO_PI / float(sample_rate)) * freq_p)
        bell1 = (_TWO_PI * 1046.50 / float(sample_rate)) * (j_p + 1.0)
        bell2 = (_TWO_PI * 1567.98 / float(sample_rate)) * (j_p + 1.0)
        pop_env = np.where(
            j_p < pop_att,
            j_p / float(pop_att),
            np.exp(-9.0 * (j_p - pop_att) / float(pop_n)),
        )
        bell_env = np.where(
            j_p < pop_att,
            j_p / float(pop_att),
            np.exp(-5.2 * (j_p - pop_att) / float(pop_n)),
        )
        pop_wave = (
            0.082 * pop_env * np.sin(phase_p)
            + 0.026 * bell_env * (np.sin(bell1) + 0.55 * np.sin(bell2))
        ).astype(np.float32)
        for pop_t_ms in pop_chosen:
            _add_slice(round(pop_t_ms * sample_rate / 1000.0), pop_wave)

    # 4. Silky 360 ms upward filtered cold-open transition risers + tight 130 ms velvety sub-drop
    riser_chosen = select_sfx_transitions_ms(
        riser_ms, duration_ms, min_spacing_ms=3_000, max_count=3
    )
    riser_n = round(0.360 * sample_rate)
    drop_n = round(0.130 * sample_rate)
    if riser_chosen:
        j_r = np.arange(riser_n, dtype=np.float64)
        p_r = j_r / float(max(1, riser_n - 1))
        taper = np.where(p_r < 0.94, 1.0, np.maximum(0.0, (1.0 - p_r) / 0.06))
        p_sq = (p_r * p_r).astype(np.float32)
        env_r = ((p_r * p_r) * taper).astype(np.float32)
        r_phase = np.cumsum((_TWO_PI / float(sample_rate)) * (150.0 + 310.0 * p_r))
        r_tone = (0.032 * np.sin(r_phase)).astype(np.float32)

        drop_wave: NDArray[np.float32] | None = None
        if drop_n > 0:
            d_att = max(1, round(0.008 * sample_rate))
            j_d = np.arange(drop_n, dtype=np.float64)
            p_d = j_d / float(max(1, drop_n - 1))
            d_freq = 38.0 + 32.0 * np.exp(-6.0 * p_d)
            d_phase = np.cumsum((_TWO_PI / float(sample_rate)) * d_freq)
            d_env = np.where(
                j_d < d_att,
                j_d / float(d_att),
                np.exp(-5.0 * (j_d - d_att) / float(drop_n)),
            )
            drop_wave = (0.068 * d_env * np.sin(d_phase)).astype(np.float32)

        swept_risers = (
            _swept_two_pole_noise(len(riser_chosen), riser_n, 0xC01D_09E4, 220.0, 2200.0, p_sq)
            if riser_n > 0
            else None
        )
        for idx_r, r_t_ms in enumerate(riser_chosen):
            end_idx = round(r_t_ms * sample_rate / 1000.0)
            if swept_risers is not None:
                _add_slice(
                    end_idx - riser_n,
                    env_r * (np.float32(0.125) * swept_risers[idx_r] + r_tone),
                )
            if drop_wave is not None:
                _add_slice(end_idx, drop_wave)

    pcm_bytes = np.rint(np.clip(buf, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return path
