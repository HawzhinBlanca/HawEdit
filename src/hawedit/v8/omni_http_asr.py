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
import re
import struct
import subprocess
import tempfile
import urllib.error
import urllib.request
import wave
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

from hawedit.atomic_fs import write_text_atomic
from hawedit.captions import find_ffmpeg
from hawedit.http_transport import open_without_redirects
from hawedit.ingest import SpeechSegment, detect_speech, extract_audio
from hawedit.transcripts import Word

__all__ = [
    "DEFAULT_OMNI_ASR_ENDPOINTS",
    "DEFAULT_OMNI_ASR_MODEL",
    "OmniHttpAsrError",
    "group_vad_regions_for_asr",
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


def _default_transport(timeout_s: float = 120.0) -> MultipartTransport:
    def _send(url: str, body: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
        try:
            with open_without_redirects(req, timeout=timeout_s) as resp:
                return int(resp.status), resp.read(_MAX_RESPONSE_BYTES)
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
        gap = reg.start_ms - cur_e
        merged_span = reg.end_ms - cur_s
        if gap <= max_gap_merge_ms and merged_span <= max_segment_ms:
            cur_e = max(cur_e, reg.end_ms)
        else:
            _emit(cur_s, cur_e)
            cur_s, cur_e = reg.start_ms, reg.end_ms
    _emit(cur_s, cur_e)
    return tuple(windows)


def _encode_multipart(wav_bytes: bytes, filename: str, model: str) -> tuple[bytes, dict[str, str]]:
    boundary = "----HawEditOmniHttpAsrV21"
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode()
        + wav_bytes
        + (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="response_format"\r\n\r\nverbose_json\r\n'
            f"--{boundary}--\r\n"
        ).encode()
    )
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _parse_segment_words(
    payload: Mapping[str, Any], seg_start_ms: int, seg_end_ms: int
) -> list[Word]:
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
        for item in raw_words:
            if not isinstance(item, Mapping):
                continue
            tok = str(item.get("word", item.get("text", ""))).strip()
            if not tok:
                continue
            try:
                rel_s = float(item.get("start", 0.0))
                rel_e = float(item.get("end", rel_s + 0.08))
            except (TypeError, ValueError):
                continue
            raw_conf = item.get("confidence", item.get("probability", 0.90))
            try:
                conf = max(0.0, min(1.0, float(raw_conf)))
            except (TypeError, ValueError):
                conf = 0.90
            s_ms = max(seg_start_ms, seg_start_ms + int(round(rel_s * 1000.0)))
            e_ms = min(seg_end_ms, max(s_ms + 20, seg_start_ms + int(round(rel_e * 1000.0))))
            out.append(Word(w=tok, start_ms=s_ms, end_ms=e_ms, conf=conf))
        if out:
            return out

    text = str(payload.get("text", "")).strip()
    if not text:
        return []
    raise OmniHttpAsrError(
        "HTTP OmniASR returned non-empty text without word timestamps "
        "(zero uniform-timing fallback)"
    )


def _cut_wav_slice(
    ffmpeg: Path, audio_wav: Path, start_ms: int, end_ms: int, out_wav: Path
) -> bytes:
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
        check=False,
        timeout=60.0,
    )
    if proc.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size == 0:
        raise OmniHttpAsrError(f"Failed to slice WAV [{start_ms}, {end_ms}]: {proc.stderr[:240]}")
    return out_wav.read_bytes()


def transcribe_episode_via_omni_http(
    source_mp4: Path,
    work_dir: Path,
    *,
    endpoints: Sequence[str] = DEFAULT_OMNI_ASR_ENDPOINTS,
    model: str = DEFAULT_OMNI_ASR_MODEL,
    ffmpeg: Path | None = None,
    transport: MultipartTransport | None = None,
) -> tuple[tuple[Word, ...], Path, Path]:
    """Run Stage 0 Silero VAD + concurrent live HTTP Kurdish OmniASR 7B v12 transcription."""
    clean_endpoints = tuple(ep.strip().rstrip("/") for ep in endpoints if ep and ep.strip())
    if not clean_endpoints:
        raise OmniHttpAsrError("At least one HTTP OmniASR endpoint URL is required")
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
    results_by_idx: dict[int, list[Word]] = {}

    def _run_one(seg_idx: int, win: tuple[int, int], tmp_dir: Path) -> tuple[int, list[Word]]:
        s_ms, e_ms = win
        wav_bytes = _cut_wav_slice(
            ffmpeg_bin, audio_wav, s_ms, e_ms, tmp_dir / f"seg_{seg_idx:04d}.wav"
        )
        body, headers = _encode_multipart(wav_bytes, f"seg_{seg_idx:04d}.wav", model)
        primary_ep = clean_endpoints[seg_idx % len(clean_endpoints)]
        ordered_eps = (primary_ep, *(ep for ep in clean_endpoints if ep != primary_ep))
        last_err: str = ""
        for ep in ordered_eps:
            url = f"{ep}/v1/audio/transcriptions"
            try:
                status, raw = tx(url, body, headers)
            except OmniHttpAsrError as exc:
                last_err = str(exc)
                continue
            if status != 200:
                last_err = (
                    f"HTTP {status} from {url}: {raw.decode('utf-8', errors='replace')[:200]}"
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
            return seg_idx, _parse_segment_words(doc, s_ms, e_ms)
        raise OmniHttpAsrError(
            f"HTTP OmniASR failed for segment {seg_idx} [{s_ms}..{e_ms}ms]: {last_err}"
        )

    max_workers = min(len(clean_endpoints), len(windows), 4)
    with tempfile.TemporaryDirectory(prefix="hawedit-http-asr-") as tmp:
        tmp_dir = Path(tmp)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_run_one, idx, win, tmp_dir) for idx, win in enumerate(windows)]
            for fut in futs:
                seg_idx, seg_words = fut.result()
                results_by_idx[seg_idx] = seg_words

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

    safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "-", media_id).strip(".-") or "episode"
    tx_dir = work_dir / "transcripts"
    tx_dir.mkdir(parents=True, exist_ok=True)
    raw_path = tx_dir / f"{safe_id}.omni_http.transcript.json"
    payload_dict: dict[str, Any] = {
        "media_id": safe_id,
        "text_ckb": " ".join(w.w for w in merged),
        "words": [
            {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf} for w in merged
        ],
        "asr": {
            "model": model,
            "endpoints": list(clean_endpoints),
            "timing_source": "omni_http_verbose_json",
        },
    }
    write_text_atomic(raw_path, json.dumps(payload_dict, ensure_ascii=False, indent=2) + "\n")
    return tuple(merged), raw_path, audio_wav
