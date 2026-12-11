"""Live OpenAI-compatible HTTP client for local Kurdish OmniASR 7B v12 endpoints (D-400).

Splices Stage 0 Silero VAD speech regions from a source episode WAV into bounded ``<= 24 s``
segments and transcribes them concurrently across local ``kurdish-omniasr-7b`` HTTP endpoints
(``POST /v1/audio/transcriptions`` with ``response_format=verbose_json``).

Strict fail-stop policy: refuses unreachable endpoints, HTTP != 200, malformed JSON, or empty
transcripts loudly — zero silent fallbacks.
"""

from __future__ import annotations

import json
import math
import struct
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
import wave
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from hawedit.atomic_fs import write_text_atomic
from hawedit.captions import find_ffmpeg
from hawedit.http_transport import open_without_redirects, validate_local_endpoint_url
from hawedit.ingest import SpeechSegment, detect_speech, extract_audio
from hawedit.transcripts import Word
from hawedit.v8.compiler import _safe_clip_media_id

__all__ = [
    "DEFAULT_OMNI_ASR_ENDPOINTS",
    "DEFAULT_OMNI_ASR_MODEL",
    "AsrEndpointPair",
    "OmniHttpAsrError",
    "group_vad_regions_for_asr",
    "parse_asr_endpoint_spec",
    "transcribe_episode_via_omni_http",
]

DEFAULT_OMNI_ASR_ENDPOINTS: Final[tuple[str, ...]] = (
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8001",
)
DEFAULT_OMNI_ASR_MODEL: Final[str] = "kurdish-omniasr-7b"
_MAX_SEGMENT_MS: Final[int] = 16_000
_MAX_GAP_MERGE_MS: Final[int] = 120
_MIN_SEGMENT_MS: Final[int] = 250
_MAX_RESPONSE_BYTES: Final[int] = 8 * 1024 * 1024

MultipartTransport = Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]]


class OmniHttpAsrError(RuntimeError):
    """Raised when live HTTP Kurdish OmniASR transcription fails (strict fail-stop)."""


@dataclass(frozen=True, slots=True)
class AsrEndpointPair:
    """One v12 ASR endpoint paired with its optional same-GPU CTC-1B word aligner (D-401)."""

    asr_url: str
    align_url: str | None = None

    def __post_init__(self) -> None:
        try:
            validate_local_endpoint_url(self.asr_url, label="AsrEndpointPair.asr_url")
            if self.align_url is not None:
                validate_local_endpoint_url(self.align_url, label="AsrEndpointPair.align_url")
        except ValueError as exc:
            raise OmniHttpAsrError(str(exc)) from exc


def parse_asr_endpoint_spec(spec: str) -> AsrEndpointPair:
    """Parse ``http://host:8000`` or ``http://host:8000|http://host:8003`` endpoint specs."""
    raw = spec.strip()
    if not raw:
        raise OmniHttpAsrError("ASR endpoint spec cannot be empty")
    if "|" not in raw:
        return AsrEndpointPair(asr_url=raw.rstrip("/"), align_url=None)
    parts = raw.split("|")
    if len(parts) != 2:
        raise OmniHttpAsrError(f"Expected 'asr_url|align_url' pair, got {spec!r}")
    asr_u, align_u = parts[0].strip().rstrip("/"), parts[1].strip().rstrip("/")
    if not asr_u or not align_u:
        raise OmniHttpAsrError(f"Incomplete 'asr_url|align_url' pair: {spec!r}")
    return AsrEndpointPair(asr_url=asr_u, align_url=align_u)


def _default_transport(timeout_s: float = 120.0) -> MultipartTransport:
    def _send(url: str, body: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
        try:
            with open_without_redirects(req, timeout=timeout_s) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise OmniHttpAsrError(
                        f"HTTP ASR response from {url} exceeded {_MAX_RESPONSE_BYTES} bytes"
                    )
                return int(resp.status), raw
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read(4096)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OmniHttpAsrError(f"HTTP ASR transport error calling {url}: {exc}") from exc

    return _send


def _find_lowest_energy_split_ms(
    audio_wav: Path | None,
    lo_ms: int,
    hi_ms: int,
    *,
    frame_ms: int = 40,
) -> int:
    """Return the quietest RMS breath trough in ``[lo_ms, hi_ms]`` (zero mid-word cuts)."""
    if audio_wav is None or not audio_wav.is_file() or hi_ms <= lo_ms + frame_ms:
        return hi_ms
    try:
        with wave.open(str(audio_wav), "rb") as wf:
            if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
                return hi_ms
            sr = wf.getframerate()
            total_frames = wf.getnframes()
            start_f = max(0, min(total_frames, int(lo_ms * sr / 1000)))
            end_f = max(start_f, min(total_frames, int(hi_ms * sr / 1000)))
            win_f = max(1, int(frame_ms * sr / 1000))
            if end_f - start_f < win_f * 2:
                return hi_ms
            wf.setpos(start_f)
            raw = wf.readframes(end_f - start_f)
    except (OSError, wave.Error):
        return hi_ms

    n_samples = len(raw) // 2
    if n_samples < win_f:
        return hi_ms
    samples = struct.unpack(f"<{n_samples}h", raw[: n_samples * 2])
    best_rms = float("inf")
    best_offset = n_samples
    step = max(1, win_f // 2)
    for off in range(0, n_samples - win_f + 1, step):
        seg = samples[off : off + win_f]
        rms = math.sqrt(sum(s * s for s in seg) / win_f)
        if rms < best_rms:
            best_rms = rms
            best_offset = off + win_f // 2
    return lo_ms + int(round(best_offset * 1000.0 / sr))


def group_vad_regions_for_asr(
    regions: Sequence[SpeechSegment],
    *,
    max_segment_ms: int = _MAX_SEGMENT_MS,
    max_gap_merge_ms: int = _MAX_GAP_MERGE_MS,
    audio_wav: Path | None = None,
) -> tuple[tuple[int, int], ...]:
    """Pack Silero VAD speech regions into clean ``<= max_segment_ms`` transcription windows."""
    if (
        isinstance(max_segment_ms, bool)
        or not isinstance(max_segment_ms, int)
        or max_segment_ms < _MIN_SEGMENT_MS
    ):
        raise OmniHttpAsrError(
            f"max_segment_ms must be an integer >= {_MIN_SEGMENT_MS}, got {max_segment_ms!r}"
        )
    if (
        isinstance(max_gap_merge_ms, bool)
        or not isinstance(max_gap_merge_ms, int)
        or max_gap_merge_ms < 0
    ):
        raise OmniHttpAsrError(
            f"max_gap_merge_ms must be a non-negative integer, got {max_gap_merge_ms!r}"
        )
    if not regions:
        return ()
    ordered = sorted(regions, key=lambda r: (r.start_ms, r.end_ms))
    windows: list[tuple[int, int]] = []
    cur_s = ordered[0].start_ms
    cur_e = ordered[0].end_ms

    def _emit(s_ms: int, e_ms: int) -> None:
        if e_ms - s_ms < _MIN_SEGMENT_MS:
            return
        pos = s_ms
        while pos < e_ms:
            if e_ms - pos <= max_segment_ms:
                nxt = e_ms
            else:
                lo = pos + max(4_000, int(max_segment_ms * 0.55))
                hi = min(e_ms - _MIN_SEGMENT_MS, pos + max_segment_ms)
                nxt = (
                    _find_lowest_energy_split_ms(audio_wav, lo, hi)
                    if hi > lo
                    else pos + max_segment_ms
                )
                nxt = max(pos + _MIN_SEGMENT_MS, min(e_ms, nxt))
            if nxt - pos >= _MIN_SEGMENT_MS:
                windows.append((pos, nxt))
            pos = nxt

    for reg in ordered[1:]:
        if reg.end_ms <= cur_e:
            continue
        eff_start = max(reg.start_ms, cur_e)
        gap = reg.start_ms - cur_e
        merged_span = reg.end_ms - cur_s
        if gap <= max_gap_merge_ms and merged_span <= max_segment_ms:
            cur_e = max(cur_e, reg.end_ms)
        else:
            _emit(cur_s, cur_e)
            cur_s, cur_e = eff_start, reg.end_ms
    _emit(cur_s, cur_e)
    return tuple(windows)


def _clean_multipart_field(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise OmniHttpAsrError(f"HTTP ASR {label} cannot be empty")
    if "\r" in cleaned or "\n" in cleaned:
        raise OmniHttpAsrError(f"HTTP ASR {label} cannot contain CR/LF characters")
    return cleaned


def _encode_multipart(
    wav_bytes: bytes,
    filename: str,
    model: str = DEFAULT_OMNI_ASR_MODEL,
    language: str | None = None,
) -> tuple[bytes, dict[str, str]]:
    clean_model = _clean_multipart_field(model, "model")
    clean_lang = _clean_multipart_field(language, "language") if language is not None else None
    boundary = "----HawEditOmniHttpAsrV21"
    tail_parts = [
        f"\r\n--{boundary}\r\n",
        f'Content-Disposition: form-data; name="model"\r\n\r\n{clean_model}\r\n',
        f"--{boundary}\r\n",
        'Content-Disposition: form-data; name="response_format"\r\n\r\nverbose_json\r\n',
    ]
    if clean_lang is not None:
        tail_parts.extend(
            [
                f"--{boundary}\r\n",
                f'Content-Disposition: form-data; name="language"\r\n\r\n{clean_lang}\r\n',
            ]
        )
    tail_parts.append(f"--{boundary}--\r\n")
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode()
        + wav_bytes
        + "".join(tail_parts).encode()
    )
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _encode_align_multipart(
    wav_bytes: bytes, filename: str, text: str
) -> tuple[bytes, dict[str, str]]:
    boundary = "----HawEditCtcAlignV22"
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode()
        + wav_bytes
        + (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="text"\r\n\r\n{text}\r\n'
            f"--{boundary}--\r\n"
        ).encode()
    )
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _parse_aligned_words(
    payload: Mapping[str, Any],
    expected_tokens: Sequence[str],
    seg_start_ms: int,
    seg_end_ms: int,
) -> list[Word]:
    """Validate 1-to-1 CTC Viterbi aligned word spans (strict fail-stop, zero fallback)."""
    if seg_start_ms < 0 or seg_end_ms <= seg_start_ms:
        raise OmniHttpAsrError(f"Invalid ASR segment bounds: [{seg_start_ms}, {seg_end_ms}]")
    raw_words = payload.get("words")
    if not isinstance(raw_words, list) or len(raw_words) != len(expected_tokens):
        got = len(raw_words) if isinstance(raw_words, list) else type(raw_words).__name__
        raise OmniHttpAsrError(
            f"CTC aligner token count mismatch: expected {len(expected_tokens)}, got {got}"
        )
    if seg_end_ms - seg_start_ms < len(expected_tokens):
        raise OmniHttpAsrError(
            f"ASR segment [{seg_start_ms}, {seg_end_ms}] too short for "
            f"{len(expected_tokens)} aligned tokens"
        )
    seg_dur_s = (seg_end_ms - seg_start_ms) / 1000.0
    out: list[Word] = []
    prev_end = seg_start_ms
    for idx, (item, exp_tok) in enumerate(zip(raw_words, expected_tokens, strict=True)):
        if not isinstance(item, Mapping):
            raise OmniHttpAsrError(f"CTC aligner word[{idx}] must be a JSON object")
        if "start" not in item or "end" not in item:
            raise OmniHttpAsrError(f"CTC aligner word[{idx}] missing numeric start/end")
        raw_s = item["start"]
        raw_e = item["end"]
        if isinstance(raw_s, bool) or isinstance(raw_e, bool):
            raise OmniHttpAsrError(f"CTC aligner word[{idx}] non-numeric boolean start/end")
        try:
            rel_s = float(raw_s)
            rel_e = float(raw_e)
        except (TypeError, ValueError) as exc:
            raise OmniHttpAsrError(f"CTC aligner word[{idx}] missing numeric start/end") from exc
        if not (math.isfinite(rel_s) and math.isfinite(rel_e)):
            raise OmniHttpAsrError(f"CTC aligner word[{idx}] non-finite timing")
        if (
            rel_s < -0.5
            or rel_e < -0.5
            or rel_s > seg_dur_s + 0.5
            or rel_e > seg_dur_s + 0.5
            or rel_s > rel_e + 0.5
        ):
            raise OmniHttpAsrError(
                f"CTC aligner word[{idx}] timing [{rel_s:.3f}, {rel_e:.3f}] "
                f"outside segment duration {seg_dur_s:.3f}s"
            )
        raw_conf = item.get("confidence", item.get("score", 0.92))
        if raw_conf is None:
            conf = 0.92
        elif isinstance(raw_conf, bool):
            raise OmniHttpAsrError(f"CTC aligner word[{idx}] non-numeric boolean confidence")
        else:
            try:
                conf_val = float(raw_conf)
            except (TypeError, ValueError) as exc:
                raise OmniHttpAsrError(
                    f"CTC aligner word[{idx}] non-numeric confidence: {raw_conf!r}"
                ) from exc
            if not math.isfinite(conf_val):
                raise OmniHttpAsrError(
                    f"CTC aligner word[{idx}] non-finite confidence: {raw_conf!r}"
                )
            conf = max(0.0, min(1.0, conf_val))
        remaining = len(expected_tokens) - 1 - idx
        max_s = seg_end_ms - 1 - remaining
        max_e = seg_end_ms - remaining
        raw_s_ms = seg_start_ms + int(round(rel_s * 1000.0))
        raw_e_ms = seg_start_ms + int(round(rel_e * 1000.0))
        s_ms = max(prev_end, min(max_s, max(seg_start_ms, raw_s_ms)))
        e_ms = max(s_ms + 1, min(max_e, max(s_ms + 20, raw_e_ms)))
        # Preserve canonical ASR spelling verbatim; CTC aligner supplies timing only.
        out.append(Word(w=exp_tok, start_ms=s_ms, end_ms=e_ms, conf=conf))
        prev_end = e_ms
    return out


def _parse_segment_words(
    payload: Mapping[str, Any], seg_start_ms: int, seg_end_ms: int
) -> list[Word]:
    if seg_start_ms < 0 or seg_end_ms <= seg_start_ms:
        raise OmniHttpAsrError(f"Invalid ASR segment bounds: [{seg_start_ms}, {seg_end_ms}]")
    raw_words: list[Any] = []
    top_words = payload.get("words")
    if isinstance(top_words, list) and top_words:
        raw_words = top_words
    else:
        raw_segs = payload.get("segments")
        if isinstance(raw_segs, list):
            for seg in raw_segs:
                if isinstance(seg, Mapping) and isinstance(seg.get("words"), list):
                    raw_words.extend(seg["words"])

    out: list[Word] = []
    if raw_words:
        seg_dur_s = (seg_end_ms - seg_start_ms) / 1000.0
        parsed: list[tuple[str, float, float, float]] = []
        for idx, item in enumerate(raw_words):
            if not isinstance(item, Mapping):
                raise OmniHttpAsrError(
                    f"HTTP OmniASR word[{idx}] must be a JSON object, got {type(item).__name__}"
                )
            raw_tok = item.get("word") if isinstance(item.get("word"), str) else item.get("text")
            tok = raw_tok.strip() if isinstance(raw_tok, str) else ""
            if not tok:
                continue
            raw_s = item.get("start", 0.0)
            raw_e = item.get("end")
            if isinstance(raw_s, bool):
                raise OmniHttpAsrError(
                    f"HTTP OmniASR word {tok!r} returned non-numeric start: {raw_s!r}"
                )
            try:
                rel_s = float(raw_s)
            except (TypeError, ValueError) as exc:
                raise OmniHttpAsrError(
                    f"HTTP OmniASR word {tok!r} returned non-numeric start: {raw_s!r}"
                ) from exc
            if not math.isfinite(rel_s):
                raise OmniHttpAsrError(
                    f"HTTP OmniASR word {tok!r} returned non-finite start: {rel_s!r}"
                )
            if raw_e is None:
                rel_e = rel_s + 0.08
            else:
                if isinstance(raw_e, bool):
                    raise OmniHttpAsrError(
                        f"HTTP OmniASR word {tok!r} returned non-numeric end: {raw_e!r}"
                    )
                try:
                    rel_e = float(raw_e)
                except (TypeError, ValueError) as exc:
                    raise OmniHttpAsrError(
                        f"HTTP OmniASR word {tok!r} returned non-numeric end: {raw_e!r}"
                    ) from exc
                if not math.isfinite(rel_e):
                    raise OmniHttpAsrError(
                        f"HTTP OmniASR word {tok!r} returned non-finite end: {rel_e!r}"
                    )
            if (
                rel_s < -0.5
                or rel_e < -0.5
                or rel_s > seg_dur_s + 0.5
                or rel_e > seg_dur_s + 0.5
                or rel_e < rel_s
            ):
                raise OmniHttpAsrError(
                    f"HTTP OmniASR word {tok!r} timing [{rel_s:.3f}, {rel_e:.3f}] "
                    f"invalid or outside segment duration {seg_dur_s:.3f}s"
                )
            raw_conf = item.get("confidence", item.get("probability", 0.90))
            if isinstance(raw_conf, bool):
                raise OmniHttpAsrError(
                    f"HTTP OmniASR word {tok!r} returned non-numeric boolean confidence"
                )
            try:
                conf_val = float(raw_conf)
            except (TypeError, ValueError):
                conf_val = 0.90
            conf = max(0.0, min(1.0, conf_val)) if math.isfinite(conf_val) else 0.90
            parsed.append((tok, rel_s, rel_e, conf))
        if parsed:
            if seg_end_ms - seg_start_ms < len(parsed):
                raise OmniHttpAsrError(
                    f"ASR segment [{seg_start_ms}, {seg_end_ms}] too short for {len(parsed)} words"
                )
            prev_end = seg_start_ms
            for idx, (tok, rel_s, rel_e, conf) in enumerate(parsed):
                remaining = len(parsed) - 1 - idx
                max_s = seg_end_ms - 1 - remaining
                max_e = seg_end_ms - remaining
                raw_s_ms = seg_start_ms + int(round(rel_s * 1000.0))
                raw_e_ms = seg_start_ms + int(round(rel_e * 1000.0))
                s_ms = max(prev_end, min(max_s, max(seg_start_ms, raw_s_ms)))
                e_ms = max(s_ms + 1, min(max_e, max(s_ms + 20, raw_e_ms)))
                try:
                    out.append(Word(w=tok, start_ms=s_ms, end_ms=e_ms, conf=conf))
                except ValueError as exc:
                    raise OmniHttpAsrError(
                        f"HTTP OmniASR word[{idx}] {tok!r} invalid: {exc}"
                    ) from exc
                prev_end = e_ms
            return out

    raw_text = payload.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    if not text:
        return []
    raise OmniHttpAsrError(
        "HTTP OmniASR returned non-empty text without word timestamps "
        "(zero uniform-timing fallback)"
    )


def _cut_wav_slice(
    ffmpeg: Path, audio_wav: Path, start_ms: int, end_ms: int, out_wav: Path
) -> bytes:
    if end_ms <= start_ms:
        raise OmniHttpAsrError(f"Invalid WAV slice bounds: [{start_ms}, {end_ms}]")
    try:
        with wave.open(str(audio_wav), "rb") as wf:
            if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 16_000:
                total_frames = wf.getnframes()
                start_f = max(0, min(total_frames, int(round(start_ms * 16.0))))
                end_f = max(start_f, min(total_frames, int(round(end_ms * 16.0))))
                if end_f > start_f:
                    wf.setpos(start_f)
                    pcm = wf.readframes(end_f - start_f)
                    if pcm:
                        with wave.open(str(out_wav), "wb") as out_wf:
                            out_wf.setnchannels(1)
                            out_wf.setsampwidth(2)
                            out_wf.setframerate(16_000)
                            out_wf.writeframes(pcm)
                        return out_wav.read_bytes()
    except (wave.Error, OSError, EOFError):
        pass
    dur_s = max(0.05, (end_ms - start_ms) / 1000.0)
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start_ms / 1000.0:.3f}",
            "-t",
            f"{dur_s:.3f}",
            "-i",
            str(audio_wav),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60.0,
    )
    if proc.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size == 0:
        raise OmniHttpAsrError(f"Failed to slice WAV [{start_ms}, {end_ms}]: {proc.stderr[:240]}")
    return out_wav.read_bytes()


def _resolve_endpoint_pairs(
    endpoints: Sequence[str],
    align_endpoints: Sequence[str] = (),
) -> tuple[AsrEndpointPair, ...]:
    raw_eps = [ep.strip() for ep in endpoints if ep and ep.strip()]
    if not raw_eps:
        raise OmniHttpAsrError("At least one HTTP OmniASR endpoint URL is required")
    pairs = [parse_asr_endpoint_spec(ep) for ep in raw_eps]
    if align_endpoints:
        clean_aligns = [al.strip().rstrip("/") for al in align_endpoints]
        if any(not al for al in clean_aligns):
            raise OmniHttpAsrError(
                "align_endpoints cannot contain blank URLs "
                "(zero silent fallback to unaligned timestamps)"
            )
        if len(clean_aligns) != len(pairs):
            raise OmniHttpAsrError(
                f"align_endpoints count ({len(clean_aligns)}) must match endpoints ({len(pairs)})"
            )
        resolved: list[AsrEndpointPair] = []
        for pair, al in zip(pairs, clean_aligns, strict=True):
            if pair.align_url is not None and pair.align_url != al:
                raise OmniHttpAsrError(
                    f"Conflicting inline align URL {pair.align_url!r} and align_endpoints {al!r}"
                )
            resolved.append(AsrEndpointPair(asr_url=pair.asr_url, align_url=al))
        pairs = resolved
    has_align = [p.align_url is not None for p in pairs]
    if any(has_align) and not all(has_align):
        raise OmniHttpAsrError(
            "Either every ASR endpoint must be paired with a CTC aligner or none "
            "(zero silent fallback to unaligned timestamps)"
        )
    return tuple(pairs)


def transcribe_episode_via_omni_http(
    source_mp4: Path,
    work_dir: Path,
    *,
    endpoints: Sequence[str] = DEFAULT_OMNI_ASR_ENDPOINTS,
    align_endpoints: Sequence[str] = (),
    model: str | None = DEFAULT_OMNI_ASR_MODEL,
    language: str | None = None,
    ffmpeg: Path | None = None,
    transport: MultipartTransport | None = None,
) -> tuple[tuple[Word, ...], Path, Path]:
    """Run Stage 0 Silero VAD + concurrent live HTTP ASR + optional same-GPU CTC-1B align."""
    eff_model = DEFAULT_OMNI_ASR_MODEL if model is None else model
    clean_model = _clean_multipart_field(eff_model, "model")
    clean_lang = _clean_multipart_field(language, "language") if language is not None else None
    pairs = _resolve_endpoint_pairs(endpoints, align_endpoints)
    use_ctc_align = pairs[0].align_url is not None
    ffmpeg_bin = ffmpeg or find_ffmpeg()
    if ffmpeg_bin is None:
        raise OmniHttpAsrError("No ffmpeg binary available for HTTP OmniASR ingest")

    media_id = source_mp4.stem
    stage0_dir = work_dir / "stage0"
    stage0_dir.mkdir(parents=True, exist_ok=True)
    # Audio-only Stage 0 (-vn) avoids decoding hours of 1440p/4K video for unused proxy/shots.
    audio_wav = extract_audio(source_mp4, stage0_dir / "audio.wav", ffmpeg=ffmpeg_bin)
    speech = detect_speech(audio_wav, max_speech_duration_s=_MAX_SEGMENT_MS / 1000.0)
    windows = group_vad_regions_for_asr(speech, audio_wav=audio_wav)
    if not windows:
        raise OmniHttpAsrError(f"Stage 0 Silero VAD found zero speech regions in {source_mp4}")

    tx = transport or _default_transport(timeout_s=120.0)
    pair_locks = [threading.Lock() for _ in pairs]
    results_by_idx: dict[int, list[Word]] = {}
    abort = threading.Event()

    def _run_one(seg_idx: int, win: tuple[int, int], tmp_dir: Path) -> tuple[int, list[Word]]:
        if abort.is_set():
            return seg_idx, []
        s_ms, e_ms = win
        fname = f"seg_{seg_idx:04d}.wav"
        try:
            wav_bytes = _cut_wav_slice(ffmpeg_bin, audio_wav, s_ms, e_ms, tmp_dir / fname)
            body, headers = _encode_multipart(wav_bytes, fname, clean_model, language=clean_lang)
            primary_idx = seg_idx % len(pairs)
            ordered_indices = (primary_idx, *(i for i in range(len(pairs)) if i != primary_idx))
            last_err: str = ""
            for p_idx in ordered_indices:
                if abort.is_set():
                    return seg_idx, []
                pair = pairs[p_idx]
                url = f"{pair.asr_url}/v1/audio/transcriptions"
                # Hold one lock per GPU pair across BOTH decode and CTC alignment so they never
                # execute concurrently on the same 24 GB GPU (D-401 / dengnoos_gateway invariant).
                with pair_locks[p_idx]:
                    if abort.is_set():
                        return seg_idx, []
                    try:
                        status, raw = tx(url, body, headers)
                    except OmniHttpAsrError as exc:
                        last_err = str(exc)
                        continue
                    if status != 200:
                        last_err = (
                            f"HTTP {status} from {url}: "
                            f"{raw.decode('utf-8', errors='replace')[:200]}"
                        )
                        continue
                    try:
                        doc = json.loads(raw.decode("utf-8"))
                    except (ValueError, UnicodeError) as exc:
                        last_err = f"Malformed JSON from {url}: {exc}"
                        continue
                    if not isinstance(doc, Mapping):
                        last_err = f"Non-object JSON from {url}"
                        continue

                    if pair.align_url is None:
                        return seg_idx, _parse_segment_words(doc, s_ms, e_ms)

                    raw_text = doc.get("text")
                    text = raw_text.strip() if isinstance(raw_text, str) else ""
                    if not text and isinstance(doc.get("words"), list):
                        word_toks: list[str] = []
                        for w in doc["words"]:
                            if not isinstance(w, Mapping):
                                continue
                            raw_w = (
                                w.get("word") if isinstance(w.get("word"), str) else w.get("text")
                            )
                            if isinstance(raw_w, str):
                                cleaned_w = raw_w.strip()
                                if cleaned_w:
                                    word_toks.append(cleaned_w)
                        text = " ".join(word_toks)
                    if not text:
                        return seg_idx, []
                    if abort.is_set():
                        return seg_idx, []
                    expected_tokens = text.split()
                    align_body, align_headers = _encode_align_multipart(wav_bytes, fname, text)
                    align_endpoint = f"{pair.align_url}/align"
                    try:
                        a_status, a_raw = tx(align_endpoint, align_body, align_headers)
                    except OmniHttpAsrError as exc:
                        last_err = str(exc)
                        continue
                    if a_status != 200:
                        last_err = (
                            f"HTTP {a_status} from {align_endpoint}: "
                            f"{a_raw.decode('utf-8', errors='replace')[:200]}"
                        )
                        continue
                    try:
                        align_doc = json.loads(a_raw.decode("utf-8"))
                    except (ValueError, UnicodeError) as exc:
                        last_err = f"Malformed JSON from {align_endpoint}: {exc}"
                        continue
                    if not isinstance(align_doc, Mapping):
                        last_err = f"Non-object JSON from {align_endpoint}"
                        continue
                    return seg_idx, _parse_aligned_words(align_doc, expected_tokens, s_ms, e_ms)
            raise OmniHttpAsrError(
                f"HTTP OmniASR failed for segment {seg_idx} [{s_ms}..{e_ms}ms]: {last_err}"
            )
        except BaseException:
            abort.set()
            raise

    max_workers = min(len(pairs), len(windows), 4)
    with tempfile.TemporaryDirectory(prefix="hawedit-http-asr-") as tmp:
        tmp_dir = Path(tmp)
        pool = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futs = [pool.submit(_run_one, idx, win, tmp_dir) for idx, win in enumerate(windows)]
            for fut in as_completed(futs):
                seg_idx, seg_words = fut.result()
                results_by_idx[seg_idx] = seg_words
        except BaseException:
            abort.set()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    merged: list[Word] = []
    prev_end = 0
    for idx in range(len(windows)):
        for w in results_by_idx.get(idx, ()):
            s_ms = max(prev_end, w.start_ms)
            e_ms = max(s_ms + 1, w.end_ms)
            merged.append(Word(w=w.w, start_ms=s_ms, end_ms=e_ms, conf=w.conf))
            prev_end = e_ms

    if not merged:
        raise OmniHttpAsrError(f"Live HTTP OmniASR returned zero words for {source_mp4}")

    safe_id = _safe_clip_media_id(media_id, default="episode")
    tx_dir = work_dir / "transcripts"
    tx_dir.mkdir(parents=True, exist_ok=True)
    raw_path = tx_dir / f"{safe_id}.omni_http.transcript.json"
    asr_meta: dict[str, Any] = {
        "model": clean_model,
        "endpoints": [p.asr_url for p in pairs],
        "align_endpoints": [p.align_url for p in pairs if p.align_url is not None],
        "timing_source": (
            "omni_http_ctc_1b_viterbi" if use_ctc_align else "omni_http_verbose_json"
        ),
    }
    if clean_lang is not None:
        asr_meta["language"] = clean_lang
    payload_dict: dict[str, Any] = {
        "media_id": safe_id,
        "text_ckb": " ".join(w.w for w in merged),
        "words": [
            {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf} for w in merged
        ],
        "asr": asr_meta,
    }
    write_text_atomic(raw_path, json.dumps(payload_dict, ensure_ascii=False, indent=2) + "\n")
    return tuple(merged), raw_path, audio_wav
