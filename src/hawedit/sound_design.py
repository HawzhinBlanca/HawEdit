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
import json
import math
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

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

    samples = array.array("h")
    samples.frombytes(raw)
    if n_ch == 1:
        mono = array.array("f", (s / 32768.0 for s in samples))
    else:
        mono = array.array(
            "f",
            (
                (samples[i] + samples[i + 1]) * (0.5 / 32768.0)
                for i in range(0, len(samples) - 1, 2)
            ),
        )
    if not mono:
        raise ValueError(f"Custom music stem WAV contains zero samples: {stem_path}")

    if src_rate != target_rate:
        out_len = max(1, round(len(mono) * target_rate / float(src_rate)))
        ratio = (len(mono) - 1) / float(max(1, out_len - 1))
        resampled = array.array("f", [0.0]) * out_len
        max_idx = len(mono) - 1
        for i in range(out_len):
            pos = i * ratio
            lo = int(pos)
            hi = min(max_idx, lo + 1)
            frac = pos - lo
            resampled[i] = mono[lo] * (1.0 - frac) + mono[hi] * frac
        mono = resampled

    sum_sq = math.fsum(s * s for s in mono)
    rms = math.sqrt(sum_sq / len(mono))
    peak = max(abs(s) for s in mono)
    if rms > 1e-6:
        gain = min(_STEM_TARGET_RMS / rms, _STEM_PEAK_CEILING / max(peak, 1e-6))
        for i in range(len(mono)):
            mono[i] *= gain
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

    total_samples = max(1, round(duration_ms * sample_rate / 1000.0))
    buf = array.array("f", [0.0]) * total_samples

    # 0a. Optional custom 16-bit PCM WAV music stem with equal-power crossfade loop &
    # phrase-cadence voice ducking (80 ms attack, 260 ms release, -10 dB under speech, D-401).
    if music_stem_path is not None:
        stem = _load_pcm_wav_mono_float(music_stem_path, sample_rate)
        stem_n = len(stem)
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
        n_blocks = len(smooth_duck)
        fade_in_n = min(total_samples, round(0.8 * sample_rate))
        fade_out_n = min(total_samples, round(1.2 * sample_rate))
        for i in range(total_samples):
            loop_idx = i // stride
            pos = i % stride
            sample = stem[pos]
            if xfade_n > 0 and loop_idx > 0 and pos < xfade_n:
                p = pos / float(xfade_n)
                tail_pos = stride + pos
                if tail_pos < stem_n:
                    sample = math.sin(0.5 * math.pi * p) * stem[pos] + (
                        math.cos(0.5 * math.pi * p) * stem[tail_pos]
                    )
            edge_gain = 1.0
            if i < fade_in_n:
                edge_gain *= i / max(1, fade_in_n)
            rem = total_samples - 1 - i
            if rem < fade_out_n:
                edge_gain *= rem / max(1, fade_out_n)
            duck = smooth_duck[min(n_blocks - 1, i // duck_step)]
            buf[i] += edge_gain * duck * sample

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

        fade_in_n = min(total_samples, round(0.8 * sample_rate))
        fade_out_n = min(total_samples, round(1.2 * sample_rate))
        pulse_hz = 2.0 if music_mood == "energetic" else 0.35
        phases = [0.0, 0.0, 0.0, 0.0]
        shimmer_phase = 0.0
        inv_sr = 1.0 / sample_rate
        # Gentle 2-pole ~900 Hz low-pass filter for warm documentary Rhodes texture.
        pad_alpha = min(0.95, (_TWO_PI * 900.0) / (_TWO_PI * 900.0 + sample_rate))
        pad_lp1 = 0.0
        pad_lp2 = 0.0
        for i in range(total_samples):
            chord = chords[(i // bar_n) % len(chords)]
            bar_pos = (i % bar_n) / float(bar_n)
            chord_env = math.sin(math.pi * bar_pos) ** 0.35
            sample = 0.0
            for k, freq in enumerate(chord):
                phases[k] += _TWO_PI * freq * inv_sr
                w = 0.40 if k == 0 else (0.24 if k == 1 else 0.16)
                # Fundamental + soft 2nd-harmonic Rhodes warmth.
                sample += w * (math.sin(phases[k]) + 0.16 * math.sin(2.0 * phases[k]))
            # Subtle detuned top shimmer (+0.6 Hz chorus warmth).
            shimmer_phase += _TWO_PI * (chord[-1] + 0.6) * inv_sr
            sample += 0.06 * math.sin(shimmer_phase)
            pad_lp1 += pad_alpha * (sample - pad_lp1)
            pad_lp2 += pad_alpha * (pad_lp1 - pad_lp2)
            t_s = i * inv_sr
            lfo = 0.86 + 0.14 * math.sin(_TWO_PI * pulse_hz * t_s)
            edge_gain = 1.0
            if i < fade_in_n:
                edge_gain *= i / max(1, fade_in_n)
            rem = total_samples - 1 - i
            if rem < fade_out_n:
                edge_gain *= rem / max(1, fade_out_n)
            duck = smooth_duck[min(n_blocks - 1, i // duck_step)]
            buf[i] += _AMBIENT_BASE_GAIN * edge_gain * chord_env * lfo * duck * pad_lp2

    # 1. Opening hook velvet sub-thump (0..300 ms): smooth 92 Hz -> 44 Hz pitch glide
    if include_hook_thump:
        thump_n = min(total_samples, round(0.300 * sample_rate))
        attack_n = max(1, round(0.010 * sample_rate))
        phase = 0.0
        for i in range(thump_n):
            p = i / max(1, thump_n - 1)
            freq = 44.0 + 48.0 * math.exp(-5.0 * p)
            phase += _TWO_PI * freq / sample_rate
            env = (i / attack_n) if i < attack_n else math.exp(-4.2 * (i - attack_n) / thump_n)
            buf[i] += _HOOK_THUMP_GAIN * env * math.sin(phase)

    # 2. Tasteful airy whooshes centered on spaced A/B jump-cuts (180 ms Hann low-pass breeze)
    chosen = select_sfx_transitions_ms(transition_ms, duration_ms)
    whoosh_n = round(0.180 * sample_rate)
    half_w = whoosh_n // 2
    state = 0x5EED_C1A5
    for cut_ms in chosen:
        center = round(cut_ms * sample_rate / 1000.0)
        start = center - half_w
        lp1 = 0.0
        lp2 = 0.0
        for j in range(whoosh_n):
            idx = start + j
            if idx < 0 or idx >= total_samples:
                continue
            # Deterministic LCG white noise -> 2-pole sweeping low-pass filter (180->720->220 Hz)
            state = (1664525 * state + 1013904223) & 0xFFFFFFFF
            noise = (state / 2147483648.0) - 1.0
            p = j / max(1, whoosh_n - 1)
            hann = math.sin(math.pi * p)
            env = hann * hann
            cutoff = 180.0 + 540.0 * env
            alpha = min(0.95, (_TWO_PI * cutoff) / (_TWO_PI * cutoff + sample_rate))
            lp1 += alpha * (noise - lp1)
            lp2 += alpha * (lp1 - lp2)
            buf[idx] += (_WHOOSH_GAIN * 2.2) * env * lp2

    # 2b. Subtle organic air-whoosh swells timed cleanly to visual B-roll reveals (D-425).
    if broll_events_ms:
        broll_chosen = select_sfx_transitions_ms(
            broll_events_ms, duration_ms, min_spacing_ms=3_500, max_count=6
        )
        br_n = round(0.220 * sample_rate)
        br_half = br_n // 2
        br_state = 0xB401_15E3
        for b_ms in broll_chosen:
            center = round(b_ms * sample_rate / 1000.0)
            start = center - br_half
            lp1 = 0.0
            lp2 = 0.0
            for j in range(br_n):
                idx = start + j
                if idx < 0 or idx >= total_samples:
                    continue
                br_state = (1664525 * br_state + 1013904223) & 0xFFFFFFFF
                noise = (br_state / 2147483648.0) - 1.0
                p = j / max(1, br_n - 1)
                hann = math.sin(math.pi * p)
                env = hann * hann
                cutoff = 140.0 + 500.0 * env
                alpha = min(0.95, (_TWO_PI * cutoff) / (_TWO_PI * cutoff + sample_rate))
                lp1 += alpha * (noise - lp1)
                lp2 += alpha * (lp1 - lp2)
                buf[idx] += (_WHOOSH_GAIN * 1.9) * env * lp2

    # 3. Crystalline broadcast chime-pop for Stat Cards & Insight Callouts (115 ms dual-layer)
    pop_n = round(0.115 * sample_rate)
    pop_att = max(1, round(0.004 * sample_rate))
    for pop_t_ms in select_sfx_transitions_ms(
        pop_ms, duration_ms, min_spacing_ms=2_500, max_count=8
    ):
        start = round(pop_t_ms * sample_rate / 1000.0)
        phase = 0.0
        bell1 = 0.0
        bell2 = 0.0
        for j in range(pop_n):
            idx = start + j
            if idx < 0 or idx >= total_samples:
                continue
            p = j / max(1, pop_n - 1)
            freq = 250.0 + 320.0 * math.exp(-8.0 * p)
            phase += _TWO_PI * freq / sample_rate
            bell1 += _TWO_PI * 1046.50 / sample_rate  # C6 glassy chime overtone
            bell2 += _TWO_PI * 1567.98 / sample_rate  # G6 harmonic air shimmer
            pop_env = (j / pop_att) if j < pop_att else math.exp(-9.0 * (j - pop_att) / pop_n)
            bell_env = (j / pop_att) if j < pop_att else math.exp(-5.2 * (j - pop_att) / pop_n)
            buf[idx] += 0.082 * pop_env * math.sin(phase) + 0.026 * bell_env * (
                math.sin(bell1) + 0.55 * math.sin(bell2)
            )

    # 4. Silky 360 ms upward filtered cold-open transition risers + tight 130 ms velvety sub-drop
    riser_n = round(0.360 * sample_rate)
    drop_n = round(0.130 * sample_rate)
    r_state = 0xC01D_09E4
    for r_t_ms in select_sfx_transitions_ms(
        riser_ms, duration_ms, min_spacing_ms=3_000, max_count=3
    ):
        end_idx = round(r_t_ms * sample_rate / 1000.0)
        start_idx = end_idx - riser_n
        r_lp1 = 0.0
        r_lp2 = 0.0
        r_phase = 0.0
        for j in range(riser_n):
            idx = start_idx + j
            if idx < 0 or idx >= total_samples:
                continue
            p = j / max(1, riser_n - 1)
            # Exponential upward swell peaking right before the cut, then crisp 15 ms taper.
            taper = 1.0 if p < 0.94 else max(0.0, (1.0 - p) / 0.06)
            env = (p * p) * taper
            r_state = (1664525 * r_state + 1013904223) & 0xFFFFFFFF
            noise = (r_state / 2147483648.0) - 1.0
            cutoff = 220.0 + 1980.0 * (p * p)
            alpha = min(0.95, (_TWO_PI * cutoff) / (_TWO_PI * cutoff + sample_rate))
            r_lp1 += alpha * (noise - r_lp1)
            r_lp2 += alpha * (r_lp1 - r_lp2)
            r_phase += _TWO_PI * (150.0 + 310.0 * p) / sample_rate
            buf[idx] += env * (0.125 * r_lp2 + 0.032 * math.sin(r_phase))
        d_phase = 0.0
        d_att = max(1, round(0.008 * sample_rate))
        for j in range(drop_n):
            idx = end_idx + j
            if idx < 0 or idx >= total_samples:
                continue
            p = j / max(1, drop_n - 1)
            d_freq = 38.0 + 32.0 * math.exp(-6.0 * p)
            d_phase += _TWO_PI * d_freq / sample_rate
            d_env = (j / d_att) if j < d_att else math.exp(-5.0 * (j - d_att) / drop_n)
            buf[idx] += 0.068 * d_env * math.sin(d_phase)

    pcm = array.array("h")
    for s in buf:
        clamped = -1.0 if s < -1.0 else (1.0 if s > 1.0 else s)
        pcm.append(int(round(clamped * 32767.0)))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return path
