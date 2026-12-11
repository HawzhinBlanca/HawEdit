"""Deterministic 14-bit fail-stop monitor for HawEdit real-media ZARPODCAST stress tests.

Checks every stage of a compiled HawEdit V8/V9 vertical reel against strict quality,
Kurdish Sorani Invariant #1, story context closure, audio craft, semi-Markov camera
planning, active-speaker framing stability, visual saliency/platform safe zones, RTL
subtitle pacing, forensic video grill, signed EditorialPlan IR, OpenTimelineIO 0.18.1
roundtrip, clean-base/delivery pack completeness, and visual contact-sheet generation.

Exit codes:
    0 — All 14 bits passed (agent must still visually inspect Bit 14 images via read_file).
    2 — One or more bits failed (strict fail-stop: fix root cause and re-run from scratch).
"""

from __future__ import annotations

import argparse
import difflib
import hmac
import json
import math
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import cv2
import numpy as np

from hawedit.audio_craft import measure_true_peak_dbfs
from hawedit.captions import ffprobe_for, find_ffmpeg
from hawedit.editorial import (
    DisplayNormalizationView,
    EditorialPlan,
    import_otio_json,
    verify_editorial_plan,
    verify_otio_roundtrip,
)
from hawedit.sentences import DEFAULT_PAUSE_MS, segment_sentences
from hawedit.story_context_graph import (
    StoryContextGraph,
    StorySentenceNode,
    detect_discourse_cues,
    verify_context_closure,
)
from hawedit.transcripts import Word
from hawedit.v8.face_occlusion import (
    DEFAULT_HOOK_DEFER_END_MS,
    DUAL_PANE_BOTTOM_FACE_Y_FRAC,
)
from hawedit.v8.lang_profile import detect_transcript_language, get_language_profile
from hawedit.v8.schema import DirectorScript
from hawedit.v8.story_editor import _ends_on_unclosed_conditional
from hawedit.v8.tiktok_subs import (
    _CONTEXT_DISPLAY_SPLIT_WORD_FUSIONS,
    _DISPLAY_SPLIT_WORD_FUSIONS,
    _SUFFIX_DEDUP_STOPWORDS,
    _norm_phonological_dedup,
)

_ARABIC_ONLY_REGRESSIONS: Final[tuple[str, str]] = ("\u064a", "\u0643")  # Arabic ي, ك
_KURDISH_SCRIPT_RE: Final[re.Pattern[str]] = re.compile(r"[\u0600-\u06FF]")
_LATIN_SCRIPT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z]")
_EN_DANGLING_TAIL_WORDS: Final[frozenset[str]] = frozenset(
    {"the", "a", "an", "my", "your", "his", "her", "its", "our", "their"}
)
_ASS_TAG_RE: Final[re.Pattern[str]] = re.compile(r"\{[^}]*\}")
_SRT_TIMECODE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3}"
)
_SRT_TIMECODE_CAPTURE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})"
)
_SRT_MIN_CUE_MS: Final[int] = 140
_SRT_MAX_CPS: Final[float] = 45.0
_PUNCT_STRIP: Final[str] = ".,،!؟?؛;:\"'«»()[]{}-—–…\u200f\u200e\u201c\u201d\u2018\u2019"
_NON_CKB_DANGLING_OPENERS: Final[dict[str, frozenset[str]]] = {
    "en": frozenset(
        {
            "and",
            "but",
            "so",
            "or",
            "because",
            "then",
            "also",
            "um",
            "uh",
            "erm",
            "well",
            "like",
            "basically",
            "actually",
            "yeah",
        }
    ),
    "ar": frozenset({"و", "لكن", "بس", "لأن", "أو", "ثم", "يعني", "ام", "آه"}),
}
_DANGLING_TRAILING_PREPOSITIONS_CKB: Final[frozenset[str]] = frozenset(
    {
        "لە",
        "بە",
        "بۆ",
        "لەسەر",
        "بەسەر",
        "لەناو",
        "لەگەڵ",
        "بێ",
        "کە",
        "چونکە",
        "بەڵام",
        "ئەگەر",
    }
)
_VALID_PLATFORMS: Final[frozenset[str]] = frozenset({"reels", "tiktok", "shorts", "generic"})
_VALID_SUB_ENGINES: Final[frozenset[str]] = frozenset({"skia", "hyperframes", "libass"})
_CONTACT_FRACTIONS: Final[tuple[float, ...]] = (0.10, 0.25, 0.45, 0.65, 0.80, 0.92)
_TILE_W: Final[int] = 360
_TILE_H: Final[int] = 640
_BANNER_H: Final[int] = 36


@dataclass(frozen=True, slots=True)
class BitResult:
    """Deterministic pass/fail record for one of the 14 monitored stress-test bits."""

    bit: int
    name: str
    passed: bool
    summary: str
    details: dict[str, Any]
    root_cause_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "bit": self.bit,
            "name": self.name,
            "passed": self.passed,
            "summary": self.summary,
            "details": self.details,
        }
        if self.root_cause_hint is not None:
            payload["root_cause_hint"] = self.root_cause_hint
        return payload


def _resolve_ffmpeg_tools() -> tuple[Path, Path]:
    ffmpeg = find_ffmpeg()
    if ffmpeg is None or not ffmpeg.is_file():
        which_ff = shutil.which("ffmpeg")
        if which_ff is None:
            raise FileNotFoundError(
                "ffmpeg not found via hawedit.captions.find_ffmpeg() or PATH; "
                "run scripts/fetch-ffmpeg.sh"
            )
        ffmpeg = Path(which_ff)
    ffprobe = ffprobe_for(ffmpeg)
    if not ffprobe.is_file():
        which_fp = shutil.which("ffprobe")
        if which_fp is None:
            raise FileNotFoundError(f"ffprobe not found next to {ffmpeg} or on PATH")
        ffprobe = Path(which_fp)
    return ffmpeg, ffprobe


def _ffprobe_json(ffprobe: Path, media_path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed ({proc.returncode}) on {media_path}: {proc.stderr}")
    parsed = json.loads(proc.stdout)
    if not isinstance(parsed, dict):
        raise ValueError(f"ffprobe returned non-object JSON for {media_path}")
    return parsed


def _parse_finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _load_json_dict(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} did not decode to a JSON object")
    return raw


def _probe_duration_s(probe: Mapping[str, Any]) -> float | None:
    fmt = probe.get("format")
    if isinstance(fmt, Mapping):
        dur = _parse_finite_float(fmt.get("duration"))
        if dur is not None and dur > 0.0:
            return dur
    streams = probe.get("streams")
    if isinstance(streams, list):
        for stream in streams:
            if isinstance(stream, Mapping):
                dur = _parse_finite_float(stream.get("duration"))
                if dur is not None and dur > 0.0:
                    return dur
    return None


def _first_stream(probe: Mapping[str, Any], codec_type: str) -> Mapping[str, Any] | None:
    streams = probe.get("streams")
    if not isinstance(streams, list):
        return None
    for stream in streams:
        if isinstance(stream, Mapping) and stream.get("codec_type") == codec_type:
            return stream
    return None


def _clean_token(tok: str) -> str:
    return tok.strip(_PUNCT_STRIP)


def _has_arabic_regression(text: str) -> bool:
    return any(ch in text for ch in _ARABIC_ONLY_REGRESSIONS)


def _measure_srt_cue_pacing(
    srt_path: Path,
) -> tuple[int, int | None, float | None, float | None]:
    """Parse SRT cues directly to compute ``(cue_count, min_cue_ms, p95_cps, max_cps)``."""
    raw = srt_path.read_text(encoding="utf-8-sig")
    durations_ms: list[int] = []
    cps_values: list[float] = []
    for block in re.split(r"\r?\n\r?\n+", raw.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        tc_idx = next(
            (i for i, ln in enumerate(lines) if _SRT_TIMECODE_CAPTURE_RE.match(ln) is not None),
            None,
        )
        if tc_idx is None:
            continue
        match = _SRT_TIMECODE_CAPTURE_RE.match(lines[tc_idx])
        if match is None:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in match.groups())
        start_ms = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
        end_ms = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        body = " ".join(lines[tc_idx + 1 :])
        clean = " ".join(
            _ASS_TAG_RE.sub("", body).replace("\u200f", "").replace("\u200e", "").split()
        )
        if not clean:
            continue
        dur_ms = end_ms - start_ms
        durations_ms.append(dur_ms)
        if dur_ms > 0:
            cps_values.append(len(clean) / (dur_ms / 1000.0))
        else:
            cps_values.append(float("inf"))
    if not durations_ms:
        return 0, None, None, None
    vals = sorted(cps_values)
    pos = 0.95 * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(vals) - 1, lo + 1)
    p95 = vals[lo] + (pos - lo) * (vals[hi] - vals[lo])
    max_val = vals[-1]
    return (
        len(durations_ms),
        min(durations_ms),
        round(p95, 2) if math.isfinite(p95) else p95,
        round(max_val, 2) if math.isfinite(max_val) else max_val,
    )


def _extract_srt_tokens(srt_path: Path) -> tuple[int, list[str], list[str]]:
    text = srt_path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    cue_count = 0
    tokens: list[str] = []
    bad_arabic: list[str] = []
    in_cue_body = False
    n_lines = len(lines)
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            in_cue_body = False
            continue
        if _SRT_TIMECODE_RE.match(line):
            cue_count += 1
            in_cue_body = True
            continue
        if (
            line.isascii()
            and line.isdecimal()
            and idx + 1 < n_lines
            and _SRT_TIMECODE_RE.match(lines[idx + 1].strip())
        ):
            in_cue_body = False
            continue
        if not in_cue_body:
            continue
        cleaned_line = _ASS_TAG_RE.sub("", line).replace("\u200f", "").replace("\u200e", "")
        for tok in cleaned_line.split():
            norm = _clean_token(tok)
            if not norm:
                continue
            tokens.append(norm)
            if _has_arabic_regression(norm):
                bad_arabic.append(norm)
    return cue_count, tokens, bad_arabic


def _find_srt_dangling_clauses(srt_path: Path, *, language: str = "ckb") -> list[str]:
    """Detect severed dangling cues, weak starts, or unclosed conditionals at SRT edges."""
    raw = srt_path.read_text(encoding="utf-8-sig")
    cue_tokens_list: list[tuple[int, list[str], list[str]]] = []
    cue_num = 0
    for block in re.split(r"\r?\n\r?\n+", raw.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        tc_idx = next(
            (i for i, ln in enumerate(lines) if _SRT_TIMECODE_CAPTURE_RE.match(ln) is not None),
            None,
        )
        if tc_idx is None:
            continue
        cue_num += 1
        body = " ".join(lines[tc_idx + 1 :])
        cleaned = _ASS_TAG_RE.sub("", body).replace("\u200f", "").replace("\u200e", "")
        raw_toks: list[str] = []
        toks: list[str] = []
        for raw_tok in cleaned.split():
            cleaned_tok = _clean_token(raw_tok)
            if cleaned_tok:
                raw_toks.append(raw_tok)
                toks.append(cleaned_tok)
        if toks:
            cue_tokens_list.append((cue_num, toks, raw_toks))

    dangling: list[str] = []
    lang_code = language.strip().lower() if language else "ckb"
    if lang_code != "ckb":
        if cue_tokens_list:
            profile = get_language_profile(lang_code)
            bad_openers = _NON_CKB_DANGLING_OPENERS.get(profile.code, frozenset())
            first_idx, first_toks, _ = cue_tokens_list[0]
            first_key = first_toks[0].lower() if not profile.is_rtl else first_toks[0]
            if first_key in bad_openers:
                dangling.append(
                    f"first cue[{first_idx}] opens on weak start token "
                    f"{first_toks[0]!r} ('{' '.join(first_toks)}')"
                )
            last_idx, last_toks, _ = cue_tokens_list[-1]
            last_key = last_toks[-1].lower() if not profile.is_rtl else last_toks[-1]
            if last_key in profile.dangling_conjunctions or (
                not profile.is_rtl and last_key in _EN_DANGLING_TAIL_WORDS
            ):
                dangling.append(
                    f"final cue[{last_idx}] ends on dangling trailing token "
                    f"{last_toks[-1]!r} ('{' '.join(last_toks)}')"
                )
        return dangling

    for idx, toks, _ in cue_tokens_list:
        if len(toks) >= 2 and toks[-2:] == ["کە", "لە"]:
            dangling.append(f"cue[{idx}] ends on dangling 'کە لە' ('{' '.join(toks)}')")
    if cue_tokens_list:
        last_idx, last_toks, _ = cue_tokens_list[-1]
        # In Sorani Kurdish, clause-final 'بێ' after an interrogative/predicate (e.g. 'چی بێ',
        # 'باش بێ', 'ساڵ بێ') is the colloquial subjunctive verb 'بێت' ("would be"), not the
        # preposition 'بێ' ("without").
        sorani_bi_verb_precedents = {
            "چی",
            "چۆن",
            "کێ",
            "کەی",
            "کوێ",
            "وا",
            "تیا",
            "باش",
            "خۆش",
            "ڕاست",
            "ساڵ",
            "ڕۆژ",
            "کات",
            "مەشغوڵ",
        }
        is_sorani_bi_verb = (
            last_toks[-1] == "بێ"
            and len(last_toks) >= 2
            and last_toks[-2] in sorani_bi_verb_precedents
        )
        sorani_quotative_verbs = {
            "ئەڵێ",
            "دەڵێ",
            "ئەڵێت",
            "دەڵێت",
            "ئەڵێم",
            "دەڵێم",
            "ئەڵێن",
            "دەڵێن",
            "ئەڵێین",
            "دەڵێین",
            "وتم",
            "وتی",
            "وتیان",
            "گوتی",
            "گوتم",
            "ئەیوت",
            "دەیوت",
            "بڵێ",
            "بڵێم",
            "بڵێت",
        }
        sorani_incomplete_tail_heads = {
            "بەشی",
            "جۆری",
            "شێوەی",
            "ئاستی",
            "هەموو",
            "زۆر",
            "کەمێک",
            "تەنانەت",
            "خۆم",
            "جاری",
            "هەندێ",
            "هەندێک",
        }
        sorani_incomplete_tail_bigrams = {
            ("جاری", "وایە"),
            ("بۆ", "نموونە"),
            ("هەندێ", "جار"),
            ("هەندێک", "جار"),
            ("تۆ", "سەیرکە"),
            ("من", "شەخسەن"),
            ("ماوەیەک", "زۆرە"),
            ("ماوەیەکی", "زۆرە"),
            ("زۆر", "دەمێکە"),
            ("پێش", "ئەوەی"),
            ("کە", "شتێکە"),
            ("کە", "شتێکی"),
        }
        first_idx, first_toks, _ = cue_tokens_list[0]
        if first_toks and first_toks[0] == "ئای":
            dangling.append(
                f"first cue[{first_idx}] opens on severed loanword 'ئای' ('{' '.join(first_toks)}')"
            )
        all_tail_toks = [tok for _, toks, _ in cue_tokens_list[-3:] for tok in toks]
        tail_slice_raw = [rtok for _, _, rtoks in cue_tokens_list for rtok in rtoks][-24:]
        syn_tail_words = [
            Word(tok, i * 300, i * 300 + 250, 1.0) for i, tok in enumerate(tail_slice_raw)
        ]
        unclosed_cond_idx = (
            _ends_on_unclosed_conditional(syn_tail_words, 0, len(syn_tail_words) - 1)
            if syn_tail_words
            else None
        )
        if (
            last_toks[-1] in _DANGLING_TRAILING_PREPOSITIONS_CKB
            and not is_sorani_bi_verb
            and not (len(last_toks) >= 2 and last_toks[-2:] == ["کە", "لە"])
        ):
            dangling.append(
                f"final cue[{last_idx}] ends on dangling trailing preposition "
                f"{last_toks[-1]!r} ('{' '.join(last_toks)}')"
            )
        elif last_toks[-1] in sorani_quotative_verbs:
            dangling.append(
                f"final cue[{last_idx}] cuts off on speech-introducing quotative verb "
                f"{last_toks[-1]!r} ('{' '.join(last_toks)}')"
            )
        elif len(all_tail_toks) >= 2 and all_tail_toks[-2] in sorani_quotative_verbs:
            dangling.append(
                f"final cue[{last_idx}] cuts off mid-quote right after quotative "
                f"{all_tail_toks[-2]!r} ('{' '.join(all_tail_toks[-2:])}')"
            )
        elif (
            len(all_tail_toks) >= 2
            and (all_tail_toks[-2], all_tail_toks[-1]) in sorani_incomplete_tail_bigrams
        ):
            dangling.append(
                f"final cue[{last_idx}] ends on unfinished new-sentence opener "
                f"'{' '.join(all_tail_toks[-2:])}'"
            )
        elif last_toks[-1] in sorani_incomplete_tail_heads:
            dangling.append(
                f"final cue[{last_idx}] ends on dangling construct/izafe head "
                f"{last_toks[-1]!r} ('{' '.join(last_toks)}')"
            )
        elif unclosed_cond_idx is not None:
            dangling.append(
                f"final cue[{last_idx}] ends on unclosed conditional clause "
                f"'{' '.join(tail_slice_raw[unclosed_cond_idx:])}'"
            )
    return dangling


def _compute_cuts_per_min(
    words_data: Mapping[str, Any] | None,
    grill_data: Mapping[str, Any] | None = None,
    out_dur_s: float | None = None,
) -> float | None:
    """Compute splice/edit cuts per minute from .words.json seam_cuts_ms (or .grill.json)."""
    raw_seams = words_data.get("seam_cuts_ms") if words_data is not None else None
    cut_count: int | None = len(raw_seams) if isinstance(raw_seams, list) else None
    if (
        cut_count is None
        and grill_data is not None
        and isinstance(grill_data.get("cut_times_s"), list)
    ):
        cut_count = len(grill_data["cut_times_s"])
    dur_s: float | None = None
    if words_data is not None:
        w_dur_ms = _parse_int(words_data.get("duration_ms"))
        if w_dur_ms is not None and w_dur_ms > 0:
            dur_s = w_dur_ms / 1000.0
    if dur_s is None and grill_data is not None:
        g_dur_ms = _parse_int(grill_data.get("duration_ms"))
        if g_dur_ms is not None and g_dur_ms > 0:
            dur_s = g_dur_ms / 1000.0
    if dur_s is None and out_dur_s is not None and out_dur_s > 0.0:
        dur_s = out_dur_s
    if cut_count is None or dur_s is None or dur_s <= 0.0:
        return None
    return round(cut_count / (dur_s / 60.0), 2)


def _extract_ass_default_tokens(ass_path: Path) -> tuple[int, list[str], list[str]]:
    text = ass_path.read_text(encoding="utf-8")
    cue_count = 0
    tokens: list[str] = []
    bad_arabic: list[str] = []
    for raw_line in text.splitlines():
        if not raw_line.startswith("Dialogue:"):
            continue
        cue_count += 1
        parts = raw_line.split(",", 9)
        if len(parts) < 10:
            continue
        style = parts[3].strip()
        if style != "Default":
            continue
        payload = _ASS_TAG_RE.sub("", parts[9]).replace("\\N", " ").replace("\u200f", "")
        for tok in payload.split():
            norm = _clean_token(tok)
            if not norm:
                continue
            tokens.append(norm)
            if _has_arabic_regression(norm):
                bad_arabic.append(norm)
    return cue_count, tokens, bad_arabic


def _is_display_fusion(prev_tok: str, cur_tok: str, fused_tok: str) -> bool:
    if cur_tok == "ی" and fused_tok == f"{prev_tok}ی":
        return True
    if _DISPLAY_SPLIT_WORD_FUSIONS.get((prev_tok, cur_tok)) == fused_tok:
        return True
    ctx_entry = _CONTEXT_DISPLAY_SPLIT_WORD_FUSIONS.get((prev_tok, cur_tok))
    return ctx_entry is not None and ctx_entry[1] == fused_tok


def _is_phonological_suffix_absorption(prev_tok: str, cur_tok: str) -> bool:
    if _DISPLAY_SPLIT_WORD_FUSIONS.get((prev_tok, cur_tok)) == prev_tok:
        return True
    norm_prev = _norm_phonological_dedup(prev_tok)
    norm_next = _norm_phonological_dedup(cur_tok)
    return (
        len(norm_next) >= 3
        and len(norm_prev) >= len(norm_next) + 3
        and norm_prev.endswith(norm_next)
        and norm_next not in _SUFFIX_DEDUP_STOPWORDS
    )


def _tokens_ordered_subsequence(canonical: Sequence[str], subtitle_tokens: Sequence[str]) -> int:
    """Count how many canonical tokens fail to appear in order inside subtitle_tokens."""
    if not canonical:
        return 0
    if not subtitle_tokens:
        return len(canonical)
    matcher = difflib.SequenceMatcher(a=canonical, b=subtitle_tokens, autojunk=False)
    missing = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("equal", "insert"):
            continue
        ci = i1
        sj = j1
        while ci < i2:
            if sj < j2 and canonical[ci] == subtitle_tokens[sj]:
                ci += 1
                sj += 1
            elif (
                ci + 1 < i2
                and sj < j2
                and _is_display_fusion(canonical[ci], canonical[ci + 1], subtitle_tokens[sj])
            ):
                ci += 2
                sj += 1
            elif ci > 0 and _is_phonological_suffix_absorption(canonical[ci - 1], canonical[ci]):
                ci += 1
            else:
                missing += 1
                ci += 1
    return missing


def _frame_std(image: Any) -> float:
    return float(np.std(np.asarray(image, dtype=np.float32)))


def _write_jpeg_atomic(image: np.ndarray[Any, Any], out_path: Path, quality: int = 92) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError(f"cv2.imencode failed for {out_path}")
    tmp_path = out_path.with_suffix(f".tmp.{os.getpid()}.jpg")
    try:
        tmp_path.write_bytes(encoded.tobytes())
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _grab_frame_bgr(ffmpeg: Path, mp4_path: Path, timestamp_s: float) -> np.ndarray[Any, Any]:
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-ss",
            f"{max(0.0, timestamp_s):.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        stderr = proc.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(
            f"ffmpeg frame grab failed at {timestamp_s:.3f}s on {mp4_path}: {stderr}"
        )
    buf = np.frombuffer(proc.stdout, dtype=np.uint8)
    frame = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if frame is None or frame.size == 0:
        raise RuntimeError(f"cv2.imdecode failed for frame at {timestamp_s:.3f}s")
    return frame


def _format_mmss(seconds: float) -> str:
    mins = int(seconds // 60.0)
    rem = seconds - mins * 60.0
    return f"{mins:02d}:{rem:05.2f}"


def _check_bit_1_source_landscape(
    ffprobe: Path, source_mp4: Path
) -> tuple[BitResult, float | None]:
    if not source_mp4.is_file() or source_mp4.stat().st_size <= 0:
        return (
            BitResult(
                bit=1,
                name="source_landscape",
                passed=False,
                summary=f"Source video missing or empty: {source_mp4}",
                details={"source_mp4": str(source_mp4)},
                root_cause_hint=(
                    "Pass a valid downloaded ZARPODCAST MP4 from D:\\HawEdit-media\\sources\\"
                ),
            ),
            None,
        )
    try:
        probe = _ffprobe_json(ffprobe, source_mp4)
    except Exception as exc:
        return (
            BitResult(
                bit=1,
                name="source_landscape",
                passed=False,
                summary=f"ffprobe failed on source: {exc}",
                details={"source_mp4": str(source_mp4)},
                root_cause_hint=(
                    "Verify source MP4 container integrity and ffmpeg/ffprobe installation"
                ),
            ),
            None,
        )

    vstream = _first_stream(probe, "video")
    astream = _first_stream(probe, "audio")
    width = _parse_int(vstream.get("width")) if vstream else None
    height = _parse_int(vstream.get("height")) if vstream else None
    duration_s = _probe_duration_s(probe)

    issues: list[str] = []
    if vstream is None or width is None or height is None:
        issues.append("missing video stream dimensions")
    else:
        if width <= height:
            issues.append(f"source is not landscape ({width}x{height})")
        if width < 1280 or height < 720:
            issues.append(f"source below 1280x720 HD floor ({width}x{height})")
    if astream is None:
        issues.append("missing audio stream")
    if duration_s is None or duration_s < 180.0:
        issues.append(f"source duration {duration_s}s < 180s long-form floor")

    passed = not issues
    return (
        BitResult(
            bit=1,
            name="source_landscape",
            passed=passed,
            summary=(
                f"{width}x{height}, {duration_s:.1f}s landscape long-form OK"
                if passed and duration_s is not None
                else "; ".join(issues)
            ),
            details={
                "source_mp4": str(source_mp4),
                "width": width,
                "height": height,
                "duration_s": round(duration_s, 3) if duration_s is not None else None,
                "video_codec": vstream.get("codec_name") if vstream else None,
                "audio_codec": astream.get("codec_name") if astream else None,
            },
            root_cause_hint=(
                None
                if passed
                else "Use a real long-form landscape (>=1280x720, >=180s) ZARPODCAST episode"
            ),
        ),
        duration_s,
    )


def _check_bit_2_output_vertical(
    ffprobe: Path,
    mp4_path: Path,
    *,
    min_dur_s: float,
    max_dur_s: float,
) -> tuple[BitResult, float | None]:
    if not mp4_path.is_file() or mp4_path.stat().st_size <= 0:
        return (
            BitResult(
                bit=2,
                name="output_vertical_9_16",
                passed=False,
                summary=f"Compiled output missing or empty: {mp4_path}",
                details={"mp4_path": str(mp4_path)},
                root_cause_hint=(
                    "Check compile_v8_clip / episode logs for render or encoder failure"
                ),
            ),
            None,
        )
    try:
        probe = _ffprobe_json(ffprobe, mp4_path)
    except Exception as exc:
        return (
            BitResult(
                bit=2,
                name="output_vertical_9_16",
                passed=False,
                summary=f"ffprobe failed on output MP4: {exc}",
                details={"mp4_path": str(mp4_path)},
                root_cause_hint="Inspect FFmpeg muxer / NVENC encode step in hawedit.v8.compiler",
            ),
            None,
        )

    vstream = _first_stream(probe, "video")
    astream = _first_stream(probe, "audio")
    width = _parse_int(vstream.get("width")) if vstream else None
    height = _parse_int(vstream.get("height")) if vstream else None
    vcodec = str(vstream.get("codec_name")) if vstream and vstream.get("codec_name") else None
    acodec = str(astream.get("codec_name")) if astream and astream.get("codec_name") else None
    duration_s = _probe_duration_s(probe)
    file_bytes = mp4_path.stat().st_size

    issues: list[str] = []
    if vstream is None:
        issues.append("missing video stream")
    else:
        if (width, height) not in {(1080, 1920), (2160, 3840)}:
            issues.append(f"expected 1080x1920 or 2160x3840, got {width}x{height}")
        if vcodec != "h264":
            issues.append(f"expected h264 video codec, got {vcodec!r}")
    if astream is None:
        issues.append("missing audio stream")
    elif acodec != "aac":
        issues.append(f"expected aac audio codec, got {acodec!r}")
    if duration_s is None:
        issues.append("missing/zero duration")
    elif not (min_dur_s <= duration_s <= max_dur_s):
        issues.append(
            f"duration {duration_s:.2f}s outside adaptive bounds "
            f"[{min_dur_s:.1f}s, {max_dur_s:.1f}s]"
        )

    passed = not issues
    return (
        BitResult(
            bit=2,
            name="output_vertical_9_16",
            passed=passed,
            summary=(
                (
                    f"{width}x{height} {vcodec}/{acodec}, "
                    f"{duration_s:.2f}s ({file_bytes / 1_048_576:.1f} MiB)"
                )
                if passed and duration_s is not None
                else "; ".join(issues)
            ),
            details={
                "mp4_path": str(mp4_path),
                "width": width,
                "height": height,
                "video_codec": vcodec,
                "audio_codec": acodec,
                "duration_s": round(duration_s, 3) if duration_s is not None else None,
                "file_size_bytes": file_bytes,
                "min_dur_s": min_dur_s,
                "max_dur_s": max_dur_s,
            },
            root_cause_hint=(
                None
                if passed
                else (
                    "Verify --min-duration-ms/--max-duration-ms, encoder, and 9:16 crop filtergraph"
                )
            ),
        ),
        duration_s,
    )


def _check_bit_3_kurdish_sorani(
    words_data: Mapping[str, Any] | None,
    *,
    srt_path: Path,
    ass_path: Path,
    require_client_pack: bool,
    language: str = "ckb",
) -> tuple[BitResult, list[Word]]:
    lang_code = language.strip().lower() if language else "ckb"
    if words_data is None:
        return (
            BitResult(
                bit=3,
                name="kurdish_sorani_invariant1",
                passed=False,
                summary="Missing or unreadable .words.json manifest",
                details={"language": lang_code},
                root_cause_hint="Ensure V8 compilation emitted <clip_id>.words.json",
            ),
            [],
        )

    raw_words = words_data.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        return (
            BitResult(
                bit=3,
                name="kurdish_sorani_invariant1",
                passed=False,
                summary=".words.json has empty or invalid words array",
                details={"word_count": 0, "language": lang_code},
                root_cause_hint="Check Stage 0/1 ASR & forced alignment output",
            ),
            [],
        )

    issues: list[str] = []
    word_objs: list[Word] = []
    arabic_regressions: list[str] = []
    non_monotonic_indices: list[int] = []
    kurdish_word_count = 0
    latin_word_count = 0
    prev_start = -1
    prev_end = -1

    for idx, entry in enumerate(raw_words):
        if not isinstance(entry, Mapping):
            issues.append(f"words[{idx}] is not an object")
            continue
        token = entry.get("w")
        start_ms = _parse_int(entry.get("start_ms"))
        end_ms = _parse_int(entry.get("end_ms"))
        conf = _parse_finite_float(entry.get("conf", 1.0))
        if not isinstance(token, str) or not token.strip():
            issues.append(f"words[{idx}] has empty text")
            continue
        if start_ms is None or end_ms is None or start_ms < 0 or end_ms <= start_ms:
            issues.append(f"words[{idx}] invalid timestamps ({start_ms}, {end_ms})")
            continue
        if start_ms < prev_start or start_ms < prev_end - 5:
            non_monotonic_indices.append(idx)
        prev_start = start_ms
        prev_end = end_ms
        if _KURDISH_SCRIPT_RE.search(token):
            kurdish_word_count += 1
        if _LATIN_SCRIPT_RE.search(token):
            latin_word_count += 1
        if lang_code == "ckb" and _has_arabic_regression(token):
            arabic_regressions.append(token)
        word_objs.append(
            Word(
                w=token,
                start_ms=start_ms,
                end_ms=end_ms,
                conf=conf if conf is not None else 1.0,
            )
        )

    hook_title = words_data.get("hook_title_ckb")
    if lang_code == "ckb" and isinstance(hook_title, str) and _has_arabic_regression(hook_title):
        arabic_regressions.append(f"hook:{hook_title}")

    declared_lang = words_data.get("language")
    if isinstance(declared_lang, str) and declared_lang.strip():
        declared_norm = declared_lang.strip().lower()
        if declared_norm != lang_code:
            issues.append(
                f".words.json language metadata {declared_norm!r} disagrees with "
                f"expected language {lang_code!r}"
            )
    if lang_code == "en":
        if latin_word_count == 0:
            issues.append("no English/Latin tokens found in .words.json")
    else:
        if kurdish_word_count == 0:
            issues.append("no Sorani Kurdish/Arabic-script tokens found in .words.json")
    if word_objs:
        detected_lang = detect_transcript_language(word_objs)
        if detected_lang != lang_code:
            issues.append(
                f"detected transcript language {detected_lang!r} disagrees with "
                f"expected language {lang_code!r}"
            )
    if lang_code == "ckb" and arabic_regressions:
        issues.append(f"Arabic-only ي/ك regressions found: {arabic_regressions[:5]}")
    if non_monotonic_indices:
        issues.append(f"non-monotonic word timestamps at indices {non_monotonic_indices[:5]}")

    canonical_tokens = [
        tok for w in word_objs for part in w.w.split() if (tok := _clean_token(part))
    ]
    subtitle_source = "none"
    subtitle_missing_count: int | None = None
    subtitle_arabic_bad: list[str] = []

    if srt_path.is_file() and srt_path.stat().st_size > 0:
        subtitle_source = "srt"
        _cues, srt_tokens, subtitle_arabic_bad = _extract_srt_tokens(srt_path)
        subtitle_missing_count = _tokens_ordered_subsequence(canonical_tokens, srt_tokens)
        if lang_code == "ckb" and subtitle_arabic_bad:
            issues.append(f"Arabic-only ي/ك in .v8.srt: {subtitle_arabic_bad[:5]}")
        if subtitle_missing_count > 0:
            issues.append(
                f"{subtitle_missing_count}/{len(canonical_tokens)} canonical words missing "
                "or out-of-order in .v8.srt"
            )
    elif require_client_pack:
        issues.append(f"missing .v8.srt required by --require-client-pack ({srt_path})")
    elif ass_path.is_file() and ass_path.stat().st_size > 0:
        subtitle_source = "ass"
        _cues, ass_tokens, subtitle_arabic_bad = _extract_ass_default_tokens(ass_path)
        ass_set = set(ass_tokens)
        missing_in_ass = [t for t in canonical_tokens if t not in ass_set]
        subtitle_missing_count = len(missing_in_ass)
        if lang_code == "ckb" and subtitle_arabic_bad:
            issues.append(f"Arabic-only ي/ك in .v8.ass: {subtitle_arabic_bad[:5]}")
        if subtitle_missing_count > 0:
            issues.append(
                f"{subtitle_missing_count}/{len(canonical_tokens)} canonical words missing "
                "in .v8.ass"
            )
    else:
        issues.append("neither .v8.srt nor .v8.ass found to verify canonical word fidelity")

    passed = not issues
    if lang_code == "en":
        pass_summary = f"{len(word_objs)} English tokens, monotonic, {subtitle_source} matched"
    elif lang_code == "ar":
        pass_summary = f"{len(word_objs)} Arabic tokens, monotonic, {subtitle_source} matched"
    else:
        pass_summary = (
            f"{len(word_objs)} Sorani tokens, 0 ي/ك regressions, monotonic, "
            f"{subtitle_source} matched"
        )
    return (
        BitResult(
            bit=3,
            name="kurdish_sorani_invariant1",
            passed=passed,
            summary=pass_summary if passed else "; ".join(issues),
            details={
                "language": lang_code,
                "word_count": len(word_objs),
                "kurdish_word_count": kurdish_word_count,
                "latin_word_count": latin_word_count,
                "arabic_regression_count": len(arabic_regressions) if lang_code == "ckb" else 0,
                "non_monotonic_count": len(non_monotonic_indices),
                "subtitle_source": subtitle_source,
                "subtitle_missing_canonical_count": subtitle_missing_count,
                "srt_present": srt_path.is_file(),
            },
            root_cause_hint=(
                None
                if passed
                else "Check transcript normalization, forced alignment timestamps, and "
                "subtitle export / --client-pack"
            ),
        ),
        word_objs,
    )


def _check_bit_4_story_context_closure(
    clip_id: str,
    words: Sequence[Word],
    *,
    words_data: Mapping[str, Any] | None = None,
    grill_data: Mapping[str, Any] | None = None,
    srt_path: Path | None = None,
    out_dur_s: float | None = None,
    language: str = "ckb",
) -> BitResult:
    lang_code = language.strip().lower() if language else "ckb"
    if not words:
        return BitResult(
            bit=4,
            name="story_context_closure",
            passed=False,
            summary="No compiled words available for story context closure check",
            details={"language": lang_code},
            root_cause_hint="Fix Bit 3 (.words.json) first",
        )

    pause_ms_used = DEFAULT_PAUSE_MS
    sentences = segment_sentences(words, pause_ms=pause_ms_used)
    # Silence tightening compresses pauses down to ~140-390 ms; re-segment at 300 ms when
    # a long compiled clip collapses into a single unpunctuated run so discourse edges run.
    if len(sentences) <= 1 and len(words) >= 25:
        pause_ms_used = 300
        sentences = segment_sentences(words, pause_ms=pause_ms_used)

    nodes: list[StorySentenceNode] = []
    for idx, sent in enumerate(sentences):
        cues = detect_discourse_cues(sent.text, dialect=lang_code)
        unresolved = (cues.leading_referent,) if (idx == 0 and cues.leading_referent) else ()
        nodes.append(
            StorySentenceNode(
                node_id=f"sent_{idx}",
                episode_id=clip_id,
                token_ids=tuple(f"s{idx}_t{j}" for j in range(len(sent.words))),
                start_ms=sent.start_ms,
                end_ms=max(sent.end_ms, sent.start_ms + 1),
                speaker_id="spk_0",
                text=sent.text,
                unresolved_referents=unresolved,
            )
        )

    graph = StoryContextGraph(nodes, dialect=lang_code)
    report = verify_context_closure([n.node_id for n in nodes], graph)
    dangling_clauses = (
        _find_srt_dangling_clauses(srt_path, language=lang_code)
        if (srt_path is not None and srt_path.is_file() and srt_path.stat().st_size > 0)
        else []
    )
    bad_hook_starts = {
        "بکە",
        "بکەن",
        "بکا",
        "بکات",
        "ئەکا",
        "دەکا",
        "ئەڵێ",
        "دەڵێ",
        "کە",
        "و",
        "وە",
        "بەڵام",
        "لە",
        "بۆ",
        "بە",
        "خۆ",
        "چونکە",
    }
    raw_hook = str(words_data.get("hook_title_ckb") or "").strip() if words_data else ""
    if raw_hook:
        hook_toks = [_clean_token(t) for t in raw_hook.split() if _clean_token(t)]
        if lang_code == "ckb":
            # Complete Sorani 'لە <X> بۆ <Y>' ("From X to Y") arcs are grammatical titles,
            # unlike truncated preposition fragments ('لە سەر...').
            is_from_to_arc = (
                len(hook_toks) >= 4
                and hook_toks[0] == "لە"
                and bool(set(hook_toks[2:-1]) & {"بۆ", "تا"})
            )
            if hook_toks and hook_toks[0] in bad_hook_starts and not is_from_to_arc:
                dangling_clauses.append(
                    f"hook_title_ckb starts on bare verb/fragment {hook_toks[0]!r} ({raw_hook!r})"
                )
        elif hook_toks:
            profile = get_language_profile(lang_code)
            bad_openers = _NON_CKB_DANGLING_OPENERS.get(profile.code, frozenset())
            first_key = hook_toks[0].lower() if not profile.is_rtl else hook_toks[0]
            last_key = hook_toks[-1].lower() if not profile.is_rtl else hook_toks[-1]
            if first_key in bad_openers:
                dangling_clauses.append(
                    f"hook_title_ckb starts on weak start token {hook_toks[0]!r} ({raw_hook!r})"
                )
            elif last_key in profile.dangling_conjunctions or (
                not profile.is_rtl and last_key in _EN_DANGLING_TAIL_WORDS
            ):
                dangling_clauses.append(
                    f"hook_title_ckb ends on dangling token {hook_toks[-1]!r} ({raw_hook!r})"
                )
    eff_dur_s = out_dur_s if out_dur_s is not None else (words[-1].end_ms / 1000.0)
    cuts_per_min = _compute_cuts_per_min(words_data, grill_data, eff_dur_s)

    closure_ok = (
        report.is_closed and not report.has_meaning_reversal and len(report.violations) == 0
    )
    passed = closure_ok and not dangling_clauses
    cpm_tag = f", cuts/min={cuts_per_min:.2f}" if cuts_per_min is not None else ""
    fail_parts: list[str] = []
    if not closure_ok:
        fail_parts.append(
            f"context closure failed: reversal={report.has_meaning_reversal}, "
            f"{len(report.violations)} violation(s)"
        )
    if dangling_clauses:
        fail_parts.append(f"dangling SRT clause(s): {dangling_clauses[:2]}")

    return BitResult(
        bit=4,
        name="story_context_closure",
        passed=passed,
        summary=(
            f"{len(nodes)} sentences, {len(graph.edges)} discourse edges, "
            f"0 closure/dangling violations{cpm_tag}"
            if passed
            else "; ".join(fail_parts)
        ),
        details={
            "language": lang_code,
            "sentence_count": len(nodes),
            "pause_ms_used": pause_ms_used,
            "edge_count": len(graph.edges),
            "is_closed": report.is_closed,
            "has_meaning_reversal": report.has_meaning_reversal,
            "unresolved_referents": list(report.unresolved_referents),
            "violations": [v.to_dict() for v in report.violations],
            "cuts_per_min": cuts_per_min,
            "srt_dangling_clauses": dangling_clauses,
        },
        root_cause_hint=(
            None
            if passed
            else "Inspect story_context_graph closure / story_editor pruning — clip starts on "
            "unresolved referent, drops a required negation/qualifier, or leaves dangling 'کە لە'"
        ),
    )


def _check_bit_5_audio_craft(
    ffmpeg: Path,
    mp4_path: Path,
    grill_data: Mapping[str, Any] | None,
    words_data: Mapping[str, Any] | None = None,
) -> BitResult:
    if grill_data is None:
        return BitResult(
            bit=5,
            name="guarded_cut_picker_audio",
            passed=False,
            summary="Missing .grill.json report",
            details={},
            root_cause_hint=(
                "Run V8 compilation with forensic grill enabled (never pass --no-grill)"
            ),
        )

    issues: list[str] = []
    seam_defects = grill_data.get("seam_click_defects")
    if not isinstance(seam_defects, list):
        issues.append("missing seam_click_defects in .grill.json")
        seam_count = -1
    else:
        seam_count = len(seam_defects)
        if seam_count != 0:
            issues.append(f"seam_click_defects={seam_count} (expected 0)")

    max_seam_click_db = _parse_finite_float(grill_data.get("max_seam_click_db"))
    raw_seam_cuts = words_data.get("seam_cuts_ms") if words_data is not None else None
    seam_cuts_count = len(raw_seam_cuts) if isinstance(raw_seam_cuts, list) else 0
    if seam_cuts_count > 0 and max_seam_click_db is None:
        issues.append(
            f"seam_cuts_ms has {seam_cuts_count} seam(s) but grill max_seam_click_db is null "
            "(seam click check was dropped)"
        )

    lra_lu = _parse_finite_float(grill_data.get("lra_lu"))
    if lra_lu is None:
        issues.append("missing/non-finite lra_lu in .grill.json")
    elif lra_lu > 8.0:
        issues.append(f"lra_lu={lra_lu:.2f} LU exceeds 8.0 LU ceiling")

    long_silences = grill_data.get("long_silences")
    if not isinstance(long_silences, list):
        issues.append("missing long_silences in .grill.json")
        silence_count = -1
    else:
        silence_count = len(long_silences)
        if silence_count != 0:
            issues.append(f"long_silences={silence_count} (expected 0)")

    true_peak_dbfs: float | None = None
    if mp4_path.is_file():
        proc = subprocess.run(
            [
                str(ffmpeg),
                "-v",
                "error",
                "-i",
                str(mp4_path),
                "-vn",
                "-ac",
                "2",
                "-ar",
                "48000",
                "-f",
                "f32le",
                "-",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or len(proc.stdout) < 16:
            issues.append("failed to decode output PCM audio for true-peak measurement")
        else:
            pcm = np.frombuffer(proc.stdout, dtype=np.float32).reshape(-1, 2)
            measured_tp = float(measure_true_peak_dbfs(pcm, 48_000))
            true_peak_dbfs = measured_tp
            if not math.isfinite(measured_tp):
                issues.append(f"non-finite true peak ({measured_tp})")
            elif measured_tp <= -60.0:
                issues.append(f"audio effectively silent ({measured_tp:.2f} dBTP)")
            elif measured_tp < -3.5:
                issues.append(
                    f"true_peak={measured_tp:.2f} dBTP < -3.5 dBTP broadcast headroom floor "
                    "(over-limited dynamics)"
                )
            elif measured_tp > -0.5:
                issues.append(f"true_peak={measured_tp:.2f} dBTP > -0.5 dBTP ceiling")
    else:
        issues.append("missing output MP4 for true-peak measurement")

    cuts_per_min = _compute_cuts_per_min(words_data, grill_data)
    tp_rounded = (
        round(true_peak_dbfs, 3)
        if true_peak_dbfs is not None and math.isfinite(true_peak_dbfs)
        else None
    )
    tp_headroom_db = round(-tp_rounded, 3) if tp_rounded is not None else None
    passed = not issues
    cpm_suffix = f", cuts/min={cuts_per_min:.2f}" if cuts_per_min is not None else ""
    return BitResult(
        bit=5,
        name="guarded_cut_picker_audio",
        passed=passed,
        summary=(
            f"seam_clicks=0, LRA={lra_lu:.2f} LU, silences=0, "
            f"true_peak={true_peak_dbfs:.2f} dBTP{cpm_suffix}"
            if passed and lra_lu is not None and true_peak_dbfs is not None
            else "; ".join(issues)
        ),
        details={
            "seam_click_defects_count": seam_count,
            "seam_cuts_count": seam_cuts_count,
            "cuts_per_min": cuts_per_min,
            "max_seam_click_db": max_seam_click_db,
            "lra_lu": lra_lu,
            "long_silences_count": silence_count,
            "true_peak_dbtp": tp_rounded,
            "true_peak_dbfs": tp_rounded,
            "true_peak_headroom_db": tp_headroom_db,
        },
        root_cause_hint=(
            None
            if passed
            else "Inspect --cut-picker-mode guarded, micro-fade splice seams, and loudnorm limiter "
            "in hawedit.audio_craft / hawedit.v8.compiler"
        ),
    )


def _check_bit_6_semi_markov_camera(
    camera_plan_path: Path,
    grill_data: Mapping[str, Any] | None,
) -> BitResult:
    if not camera_plan_path.is_file():
        return BitResult(
            bit=6,
            name="semi_markov_camera_craft",
            passed=False,
            summary=f"Missing .camera_plan.json: {camera_plan_path}",
            details={"camera_plan_path": str(camera_plan_path)},
            root_cause_hint="Pass --camera-planner semi-markov to emit .camera_plan.json",
        )

    try:
        plan = _load_json_dict(camera_plan_path)
    except Exception as exc:
        return BitResult(
            bit=6,
            name="semi_markov_camera_craft",
            passed=False,
            summary=f"Unreadable .camera_plan.json: {exc}",
            details={"camera_plan_path": str(camera_plan_path)},
            root_cause_hint="Check editorial_camera serialization in hawedit.v8.compiler",
        )

    issues: list[str] = []
    shots = plan.get("shots")
    min_shot_ms: int | None = None
    flash_shot_count = 0
    shot_count = 0

    if not isinstance(shots, list) or not shots:
        issues.append("shots list missing or empty")
    else:
        shot_count = len(shots)
        durations: list[int] = []
        for idx, shot in enumerate(shots):
            if not isinstance(shot, Mapping):
                issues.append(f"shots[{idx}] is not an object")
                continue
            s_ms = _parse_int(shot.get("start_ms"))
            e_ms = _parse_int(shot.get("end_ms"))
            d_ms = _parse_int(shot.get("duration_ms"))
            if s_ms is None or e_ms is None or e_ms <= s_ms:
                issues.append(f"shots[{idx}] invalid start/end ({s_ms}, {e_ms})")
                continue
            actual_d = e_ms - s_ms
            if d_ms is not None and d_ms != actual_d:
                issues.append(f"shots[{idx}] duration_ms={d_ms} != end-start ({actual_d})")
            durations.append(actual_d)
            if actual_d <= 250:
                flash_shot_count += 1
        if durations:
            min_shot_ms = min(durations)
            if min_shot_ms < 1000:
                issues.append(f"min_shot_ms={min_shot_ms} < 1000 ms floor")
        if flash_shot_count > 0:
            issues.append(f"{flash_shot_count} flash shot(s) <= 250 ms")

    decision_log = plan.get("decision_log")
    decision_log_count = 0
    if not isinstance(decision_log, list) or not decision_log:
        issues.append("decision_log missing or empty")
    else:
        decision_log_count = len(decision_log)
        if shot_count and decision_log_count != shot_count:
            issues.append(f"decision_log length ({decision_log_count}) != shots ({shot_count})")
        for idx, entry in enumerate(decision_log):
            if (
                not isinstance(entry, Mapping)
                or not isinstance(entry.get("chosen_camera_id"), str)
                or not str(entry.get("chosen_camera_id")).strip()
                or not isinstance(entry.get("rationale"), str)
                or not str(entry.get("rationale")).strip()
            ):
                issues.append(f"decision_log[{idx}] missing chosen_camera_id or rationale")
                break

    eyeline_violations = _parse_int(plan.get("eyeline_violation_count"))
    if eyeline_violations is None or eyeline_violations < 0:
        issues.append(
            f"missing or invalid eyeline_violation_count in .camera_plan.json: "
            f"{plan.get('eyeline_violation_count')!r}"
        )
    elif eyeline_violations > 0:
        issues.append(f"eyeline_violation_count={eyeline_violations} (expected 0)")

    double_cuts_count = -1
    if grill_data is None or not isinstance(grill_data.get("double_cuts"), list):
        issues.append("missing double_cuts in .grill.json")
    else:
        double_cuts_count = len(grill_data["double_cuts"])
        if double_cuts_count != 0:
            issues.append(f"double_cuts={double_cuts_count} in .grill.json (expected 0)")

    passed = not issues
    return BitResult(
        bit=6,
        name="semi_markov_camera_craft",
        passed=passed,
        summary=(
            f"{shot_count} shots, min={min_shot_ms}ms, flash=0, "
            f"J={plan.get('j_cut_count', 0)}/L={plan.get('l_cut_count', 0)}, "
            f"eyeline_violations={eyeline_violations}, double_cuts=0"
            if passed
            else "; ".join(issues)
        ),
        details={
            "shot_count": shot_count,
            "min_shot_ms": min_shot_ms,
            "flash_shot_count": flash_shot_count,
            "decision_log_count": decision_log_count,
            "j_cut_count": _parse_int(plan.get("j_cut_count")),
            "l_cut_count": _parse_int(plan.get("l_cut_count")),
            "eyeline_violation_count": eyeline_violations,
            "double_cuts_count": double_cuts_count,
        },
        root_cause_hint=(
            None
            if passed
            else "Inspect hawedit.editorial_camera semi-Markov DP min-dwell / eyeline / "
            "flash-cut guards"
        ),
    )


def _check_bit_7_asd_framing(
    grill_data: Mapping[str, Any] | None,
    words_data: Mapping[str, Any] | None,
) -> BitResult:
    if grill_data is None:
        return BitResult(
            bit=7,
            name="asd_framing_stability",
            passed=False,
            summary="Missing .grill.json for ASD framing metrics",
            details={},
            root_cause_hint="Ensure forensic grill ran after compilation",
        )

    issues: list[str] = []
    jitter = _parse_finite_float(grill_data.get("crop_jitter_px_rms"))
    eye_ratio = _parse_finite_float(grill_data.get("eye_line_y_ratio"))

    if jitter is None:
        issues.append("missing crop_jitter_px_rms in .grill.json")
    elif jitter > 1.0:
        issues.append(f"crop_jitter_px_rms={jitter:.3f} > 1.0 px ceiling")

    if eye_ratio is None:
        issues.append("missing eye_line_y_ratio in .grill.json")
    elif not (0.20 <= eye_ratio <= 0.45):
        issues.append(f"eye_line_y_ratio={eye_ratio:.4f} outside [0.20, 0.45]")

    locked_crops = words_data.get("locked_crops") if words_data else None
    locked_crop_count = len(locked_crops) if isinstance(locked_crops, list) else 0
    if locked_crop_count == 0:
        issues.append("locked_crops missing/empty in .words.json (possible static center fallback)")

    passed = not issues
    return BitResult(
        bit=7,
        name="asd_framing_stability",
        passed=passed,
        summary=(
            f"jitter={jitter:.3f}px RMS, eye_line={eye_ratio:.4f}, {locked_crop_count} locked crops"
            if passed and jitter is not None and eye_ratio is not None
            else "; ".join(issues)
        ),
        details={
            "crop_jitter_px_rms": jitter,
            "eye_line_y_ratio": eye_ratio,
            "locked_crop_count": locked_crop_count,
        },
        root_cause_hint=(
            None
            if passed
            else "Inspect YuNet/Light-ASD tracking and locked-crop clamping in hawedit.v8.asd"
        ),
    )


def _check_bit_8_saliency_and_platform(
    saliency_path: Path,
    words_data: Mapping[str, Any] | None,
) -> BitResult:
    issues: list[str] = []
    platform_profile: str | None = None
    protected_boxes_count = 0
    split_hook_face_overlap = False
    hook_y_top_px: float | None = None
    split_hook_overlap_px = 0.0

    if words_data is None:
        issues.append("missing .words.json")
    else:
        raw_plat = words_data.get("platform_profile")
        if not isinstance(raw_plat, str) or raw_plat not in _VALID_PLATFORMS:
            issues.append(f"invalid or missing platform_profile in .words.json: {raw_plat!r}")
        else:
            platform_profile = raw_plat

        raw_pboxes = words_data.get("protected_boxes_ms")
        if not isinstance(raw_pboxes, list):
            issues.append("missing protected_boxes_ms list in .words.json")
        else:
            protected_boxes_count = len(raw_pboxes)
            for idx, entry in enumerate(raw_pboxes):
                if (
                    not isinstance(entry, list)
                    or len(entry) != 4
                    or any(_parse_int(v) is None for v in entry)
                ):
                    issues.append(f"protected_boxes_ms[{idx}] malformed: {entry!r}")
                    break

        raw_height = _parse_int(words_data.get("height"))
        canvas_h = raw_height if (raw_height is not None and raw_height > 0) else 1920
        show_hook = words_data.get("show_hook_banner") is not False
        raw_hook_title = words_data.get("hook_title_ckb")
        has_hook_text = "hook_title_ckb" not in words_data or (
            isinstance(raw_hook_title, str) and bool(raw_hook_title.strip())
        )
        hook_y_top_px = _parse_finite_float(words_data.get("hook_y_top_px"))
        raw_splits = words_data.get("split_screen_windows_ms")
        split_overlaps_hook = False
        if isinstance(raw_splits, list):
            for entry in raw_splits:
                if isinstance(entry, list | tuple) and len(entry) >= 2:
                    s_ms = _parse_int(entry[0])
                    e_ms = _parse_int(entry[1])
                    if (
                        s_ms is not None
                        and e_ms is not None
                        and e_ms > s_ms
                        and s_ms < DEFAULT_HOOK_DEFER_END_MS
                        and e_ms > 0
                    ):
                        split_overlaps_hook = True
                        break
        if show_hook and has_hook_text and split_overlaps_hook and hook_y_top_px is not None:
            scale_y = float(canvas_h) / 1920.0
            bot_face_y0 = int(round(DUAL_PANE_BOTTOM_FACE_Y_FRAC[0] * canvas_h))
            bot_face_y1 = int(round(DUAL_PANE_BOTTOM_FACE_Y_FRAC[1] * canvas_h))
            hook_bot = hook_y_top_px + (180.0 * scale_y)
            ov_px = min(hook_bot, float(bot_face_y1)) - max(hook_y_top_px, float(bot_face_y0))
            if ov_px > 0.0:
                split_hook_face_overlap = True
                split_hook_overlap_px = round(ov_px, 1)
                issues.append(
                    f"split-screen hook_y_top_px={hook_y_top_px:.1f} overlaps bottom-pane face "
                    f"core ({bot_face_y0}..{bot_face_y1}px at {canvas_h}p, overlap={ov_px:.1f}px)"
                )

    saliency_present = saliency_path.is_file()
    backends_used: list[str] = []
    reaction_count = 0
    protected_region_count = 0

    if saliency_present:
        try:
            sal = _load_json_dict(saliency_path)
            raw_backends = sal.get("backends_used")
            if (
                not isinstance(raw_backends, list)
                or not raw_backends
                or not all(isinstance(b, str) and b.strip() for b in raw_backends)
            ):
                issues.append(".saliency.json backends_used missing or empty")
            else:
                backends_used = list(raw_backends)
            for key in ("protected_regions", "reaction_spans", "emphasis_peaks_ms"):
                if not isinstance(sal.get(key), list):
                    issues.append(f".saliency.json missing list field {key!r}")
            if isinstance(sal.get("reaction_spans"), list):
                reaction_count = len(sal["reaction_spans"])
            if isinstance(sal.get("protected_regions"), list):
                protected_region_count = len(sal["protected_regions"])
        except Exception as exc:
            issues.append(f"unreadable .saliency.json: {exc}")

    passed = not issues
    return BitResult(
        bit=8,
        name="visual_saliency_and_platform",
        passed=passed,
        summary=(
            f"platform={platform_profile}, protected_boxes={protected_boxes_count}, "
            f"saliency={'ok' if saliency_present else 'absent'} "
            f"({len(backends_used)} backends, {reaction_count} reactions)"
            if passed
            else "; ".join(issues)
        ),
        details={
            "platform_profile": platform_profile,
            "protected_boxes_count": protected_boxes_count,
            "saliency_present": saliency_present,
            "backends_used": backends_used,
            "reaction_span_count": reaction_count,
            "protected_region_count": protected_region_count,
            "hook_y_top_px": hook_y_top_px,
            "split_hook_face_overlap": split_hook_face_overlap,
            "split_hook_overlap_px": split_hook_overlap_px,
        },
        root_cause_hint=(
            None
            if passed
            else (
                "Keep split-screen hook_y_top_px in the top safe band "
                "(SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX) or defer split windows past hook via "
                "hawedit.v8.face_occlusion.defer_split_windows_past_hook"
                if split_hook_face_overlap
                else (
                    "Inspect visual_saliency wiring and --platform-profile propagation into "
                    ".words.json"
                )
            )
        ),
    )


def _check_bit_9_subtitles_rtl_pacing(
    grill_data: Mapping[str, Any] | None,
    words_data: Mapping[str, Any] | None,
    *,
    srt_path: Path,
    ass_path: Path,
    require_client_pack: bool,
    language: str = "ckb",
) -> BitResult:
    if grill_data is None:
        return BitResult(
            bit=9,
            name="subtitles_and_rtl_pacing",
            passed=False,
            summary="Missing .grill.json for subtitle pacing check",
            details={},
            root_cause_hint="Ensure forensic grill ran on output clip",
        )

    issues: list[str] = []
    p95_cps = _parse_finite_float(grill_data.get("subtitle_p95_cps"))
    max_cps = _parse_finite_float(grill_data.get("subtitle_max_cps"))
    if p95_cps is None:
        issues.append("missing subtitle_p95_cps in .grill.json")
    elif p95_cps <= 0.0:
        issues.append(f"subtitle_p95_cps={p95_cps} <= 0 (subtitles missing or unmeasured)")
    elif p95_cps > 28.0:
        issues.append(f"subtitle_p95_cps={p95_cps:.2f} exceeds 28.0 CPS ceiling")
    if max_cps is not None and max_cps > _SRT_MAX_CPS:
        issues.append(f"subtitle_max_cps={max_cps:.2f} exceeds {_SRT_MAX_CPS:.1f} CPS ceiling")

    trailing_cuts = grill_data.get("trailing_cuts")
    trailing_count = -1
    if not isinstance(trailing_cuts, list):
        issues.append("missing trailing_cuts in .grill.json")
    else:
        trailing_count = len(trailing_cuts)
        if trailing_count != 0:
            issues.append(f"trailing_cuts={trailing_count} (expected 0)")

    sub_engine = words_data.get("sub_engine") if words_data else None
    if not isinstance(sub_engine, str) or sub_engine not in _VALID_SUB_ENGINES:
        issues.append(f"invalid sub_engine in .words.json: {sub_engine!r}")

    subtitle_file: str | None = None
    cue_count = 0
    srt_min_cue_ms: int | None = None
    srt_p95_cps: float | None = None
    srt_max_cps: float | None = None
    srt_dangling_clauses: list[str] = []
    if srt_path.is_file() and srt_path.stat().st_size > 0:
        subtitle_file = srt_path.name
        cue_count, _toks, _bad = _extract_srt_tokens(srt_path)
        srt_dangling_clauses = _find_srt_dangling_clauses(srt_path, language=language)
        if srt_dangling_clauses:
            issues.append(
                f"{srt_path.name} contains dangling clause(s): {srt_dangling_clauses[:2]}"
            )
        if cue_count == 0:
            issues.append(f"{srt_path.name} has 0 valid SRT cue blocks")
        else:
            _timed_cues, srt_min_cue_ms, srt_p95_cps, srt_max_cps = _measure_srt_cue_pacing(
                srt_path
            )
            if srt_min_cue_ms is None:
                issues.append(f"{srt_path.name} has 0 timed non-empty SRT cues")
            elif srt_min_cue_ms < _SRT_MIN_CUE_MS:
                issues.append(
                    f"{srt_path.name} min_cue_ms={srt_min_cue_ms} ms < "
                    f"{_SRT_MIN_CUE_MS} ms flash-cue floor"
                )
            if srt_max_cps is None:
                issues.append(f"{srt_path.name} max_cps unmeasured")
            elif not math.isfinite(srt_max_cps) or srt_max_cps > _SRT_MAX_CPS:
                issues.append(
                    f"{srt_path.name} max_cps={srt_max_cps:.2f} exceeds "
                    f"{_SRT_MAX_CPS:.1f} CPS ceiling"
                )
            if srt_p95_cps is not None and (not math.isfinite(srt_p95_cps) or srt_p95_cps > 28.0):
                issues.append(f"{srt_path.name} p95_cps={srt_p95_cps:.2f} exceeds 28.0 CPS ceiling")
    elif require_client_pack:
        issues.append(f"missing .v8.srt required by --require-client-pack ({srt_path})")
    elif ass_path.is_file() and ass_path.stat().st_size > 0:
        subtitle_file = ass_path.name
        cue_count, _toks, _bad = _extract_ass_default_tokens(ass_path)
        if cue_count == 0:
            issues.append(f"{ass_path.name} has 0 Dialogue events")
    else:
        issues.append("no non-empty .v8.srt or .v8.ass subtitle artifact found")

    passed = not issues
    srt_suffix = (
        f", min_cue={srt_min_cue_ms}ms, srt_max_cps={srt_max_cps:.2f}"
        if srt_min_cue_ms is not None and srt_max_cps is not None and math.isfinite(srt_max_cps)
        else ""
    )
    return BitResult(
        bit=9,
        name="subtitles_and_rtl_pacing",
        passed=passed,
        summary=(
            f"p95_cps={p95_cps:.2f} (<=28), trailing_cuts=0, engine={sub_engine}, "
            f"{subtitle_file} ({cue_count} cues{srt_suffix})"
            if passed and p95_cps is not None
            else "; ".join(issues)
        ),
        details={
            "subtitle_p95_cps": p95_cps,
            "subtitle_max_cps": max_cps,
            "srt_min_cue_ms": srt_min_cue_ms,
            "srt_p95_cps": srt_p95_cps,
            "srt_max_cps": srt_max_cps,
            "srt_dangling_clauses": srt_dangling_clauses,
            "trailing_cuts_count": trailing_count,
            "sub_engine": sub_engine,
            "subtitle_file": subtitle_file,
            "subtitle_cue_count": cue_count,
        },
        root_cause_hint=(
            None
            if passed
            else "Inspect caption pacing in hawedit.v8.tiktok_subs / hyperframes_subs and "
            "trailing cut alignment"
        ),
    )


def _check_bit_10_watch_and_grill(
    grill_data: Mapping[str, Any] | None,
    director_path: Path,
    *,
    mp4_path: Path,
    words_data: Mapping[str, Any] | None = None,
    require_cards: bool = False,
) -> BitResult:
    issues: list[str] = []
    grill_passed = False
    defect_count = -1
    raw_grill_mp4: str | None = None
    grill_mp4_matches_output = False

    if grill_data is None:
        issues.append("missing .grill.json")
    else:
        grill_passed = grill_data.get("passed") is True
        defects = grill_data.get("defects")
        defect_count = len(defects) if isinstance(defects, list) else -1
        if not grill_passed:
            issues.append(f"grill passed={grill_data.get('passed')!r}, defects={defects!r}")
        elif defect_count != 0:
            issues.append(f"grill reported {defect_count} defect(s): {defects!r}")

        mp4_field = grill_data.get("mp4_path")
        if not isinstance(mp4_field, str) or not mp4_field.strip():
            issues.append("missing mp4_path in .grill.json")
        else:
            raw_grill_mp4 = mp4_field
            if ".remux_stage." in raw_grill_mp4:
                issues.append(f".grill.json mp4_path points to stale staging file: {raw_grill_mp4}")
            else:
                grill_mp4_path = Path(raw_grill_mp4)
                if not grill_mp4_path.is_file():
                    issues.append(f".grill.json mp4_path does not exist on disk: {raw_grill_mp4}")
                else:
                    try:
                        grill_mp4_matches_output = grill_mp4_path.resolve() == mp4_path.resolve()
                    except OSError:
                        grill_mp4_matches_output = False
                    if not grill_mp4_matches_output:
                        issues.append(
                            f".grill.json mp4_path ({raw_grill_mp4}) does not resolve to "
                            f"final output ({mp4_path})"
                        )

        raw_seam_cuts = words_data.get("seam_cuts_ms") if words_data is not None else None
        if (
            isinstance(raw_seam_cuts, list)
            and len(raw_seam_cuts) > 0
            and _parse_finite_float(grill_data.get("max_seam_click_db")) is None
        ):
            issues.append(
                f".grill.json dropped seam click check (max_seam_click_db is null despite "
                f"{len(raw_seam_cuts)} seam_cuts_ms entries)"
            )

    director_valid = False
    beat_count = 0
    repair_count = 0
    visual_interrupt_count = 0
    if not director_path.is_file():
        issues.append(f"missing .director.json: {director_path}")
    else:
        try:
            script = DirectorScript.from_json(director_path.read_text(encoding="utf-8"))
            director_valid = True
            beat_count = len(script.caption_beats)
            repair_count = len(script.word_repairs)
            visual_interrupt_count = len(script.visual_interrupts)
            if beat_count == 0:
                issues.append(".director.json contains 0 caption_beats")
            if require_cards and visual_interrupt_count < 1:
                issues.append(".director.json contains 0 visual_interrupts despite --require-cards")
        except Exception as exc:
            issues.append(f".director.json validation failed: {exc}")

    passed = not issues
    return BitResult(
        bit=10,
        name="watch_before_ship_and_grill",
        passed=passed,
        summary=(
            f"grill_passed=True (0 defects, mp4 verified), DirectorScript valid "
            f"({beat_count} beats, {repair_count} word repairs, {visual_interrupt_count} card(s))"
            if passed
            else "; ".join(issues)
        ),
        details={
            "grill_passed": grill_passed,
            "grill_defect_count": defect_count,
            "grill_mp4_path": raw_grill_mp4,
            "grill_mp4_matches_output": grill_mp4_matches_output,
            "director_valid": director_valid,
            "caption_beat_count": beat_count,
            "word_repair_count": repair_count,
            "visual_interrupt_count": visual_interrupt_count,
            "require_cards": require_cards,
        },
        root_cause_hint=(
            None
            if passed
            else (
                "Inspect .grill.json defects/mp4_path/seam_cuts_ms and DirectorScript schema "
                "or remux_v8_clip_subtitles grill persistence"
            )
        ),
    )


def _is_safe_confidential_uri(uri: str | None) -> bool:
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return False
    rest = uri[len("file://") :]
    if not rest or rest in (".", ".."):
        return False
    return "/" not in rest and "\\" not in rest and ":" not in rest


def _check_bit_11_editorial_ir(
    plan_path: Path,
    source_mp4: Path,
    source_duration_s: float | None,
    *,
    words_data: Mapping[str, Any] | None = None,
    camera_plan_path: Path | None = None,
    confidential: bool = False,
) -> tuple[BitResult, EditorialPlan | None]:
    if not plan_path.is_file() or plan_path.stat().st_size <= 0:
        return (
            BitResult(
                bit=11,
                name="editorial_ir_signed",
                passed=False,
                summary=f"Missing .editorial_plan.json: {plan_path}",
                details={"plan_path": str(plan_path)},
                root_cause_hint=(
                    "Compile with --export-otio or run `python -m hawedit.v8 otio-export`"
                ),
            ),
            None,
        )

    try:
        plan = EditorialPlan.from_json(plan_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return (
            BitResult(
                bit=11,
                name="editorial_ir_signed",
                passed=False,
                summary=f"Failed to parse EditorialPlan: {exc}",
                details={"plan_path": str(plan_path)},
                root_cause_hint="Check hawedit.editorial.plan serialization",
            ),
            None,
        )

    issues: list[str] = []
    expected_sig = f"sha256:{plan.plan_digest()}"
    sig_valid = (
        isinstance(plan.signature, str)
        and plan.signature.startswith("sha256:")
        and hmac.compare_digest(plan.signature, expected_sig)
    )
    if not sig_valid:
        issues.append(f"signature mismatch: got {plan.signature!r}, expected {expected_sig!r}")

    vrep = verify_editorial_plan(plan)
    if not vrep.passed:
        err_msgs = [f"{i.code}: {i.message}" for i in vrep.issues if i.severity == "error"]
        issues.append(f"verify_editorial_plan failed: {err_msgs[:3]}")

    # 1. Confidential source URI redaction check.
    eff_confidential = confidential or (
        words_data is not None and words_data.get("confidential") is True
    )
    confidential_uri_safe = True
    if eff_confidential:
        leaked_uris = [src.uri for src in plan.sources if not _is_safe_confidential_uri(src.uri)]
        if leaked_uris:
            confidential_uri_safe = False
            issues.append(
                f"confidential mode leaked host path URI(s): {leaked_uris[:3]} "
                "(expected file://<basename>)"
            )

    # 2. Source provenance URI match against --source-mp4.
    src_resolved = source_mp4.resolve()
    source_uri_matched = False
    for src in plan.sources:
        if not src.uri:
            continue
        if src.uri.startswith("file://"):
            rest = src.uri[len("file://") :]
            if rest == src_resolved.name or Path(rest).name == src_resolved.name:
                source_uri_matched = True
                break
        try:
            uri_path = Path(src.uri)
            if uri_path.resolve() == src_resolved or uri_path.name == src_resolved.name:
                source_uri_matched = True
                break
        except OSError:
            if Path(src.uri).name == src_resolved.name:
                source_uri_matched = True
                break
    if not source_uri_matched:
        issues.append(
            f"no SourceRef URI in EditorialPlan matches {source_mp4.name} "
            f"(found {[s.uri for s in plan.sources]})"
        )

    # 3. Semi-Markov camera_shot_* decision provenance check.
    expected_cam_decisions = 0
    cam_decisions = [d for d in plan.decisions if d.id.startswith("camera_shot_")]
    if camera_plan_path is not None and camera_plan_path.is_file():
        try:
            cam_payload = _load_json_dict(camera_plan_path)
            raw_dlog = cam_payload.get("decision_log")
            if isinstance(raw_dlog, list) and raw_dlog:
                expected_cam_decisions = len(raw_dlog)
                if len(cam_decisions) < expected_cam_decisions:
                    issues.append(
                        f"EditorialPlan has {len(cam_decisions)} camera_shot_* decision(s), "
                        f"expected >= {expected_cam_decisions} from .camera_plan.json"
                    )
        except Exception as exc:
            issues.append(f"failed reading .camera_plan.json for IR check: {exc}")

    # 4. DisplayNormalizationView revision sync + Invariant #1 raw canonical immutability.
    display_view_revisions_synced = True
    if plan.revisions:
        canonical_joined = " ".join(t.text for t in plan.tokens)
        effective_tokens = plan.tokens
        try:
            for rev in plan.revisions:
                effective_tokens = rev.apply(effective_tokens)
            expected_display = " ".join(
                DisplayNormalizationView.from_sorani_canonical(t.text).display_text
                for t in effective_tokens
            )
            if not plan.display_views:
                display_view_revisions_synced = False
                issues.append("plan.revisions non-empty but display_views is empty")
            else:
                dv = plan.display_views[0]
                if dv.canonical_text != canonical_joined:
                    display_view_revisions_synced = False
                    issues.append(
                        "display_views[0].canonical_text diverges from immutable raw ASR tokens"
                    )
                if dv.display_text != expected_display:
                    display_view_revisions_synced = False
                    issues.append(
                        "display_views[0].display_text does not reflect applied plan.revisions"
                    )
        except Exception as exc:
            display_view_revisions_synced = False
            issues.append(f"failed applying plan.revisions to check display_views: {exc}")

    # 5. Platform profile consistency against .words.json.
    words_platform = words_data.get("platform_profile") if words_data is not None else None
    plan_platform = plan.target_profile.get("platform")
    if isinstance(words_platform, str) and plan_platform != words_platform:
        issues.append(
            f"EditorialPlan target_profile.platform={plan_platform!r} != "
            f".words.json platform_profile={words_platform!r}"
        )

    # 6. Source timecode bounds + conformed source-interval alignment.
    max_src_end_s = 0.0
    av_spans = [su for su in plan.span_uses if su.track in ("video", "audio")]
    for su in plan.span_uses:
        src_start = su.src_range.start.to_float()
        src_end = su.src_range.end.to_float()
        if src_start < 0.0 or src_end <= src_start:
            issues.append(f"SpanUse {su.id!r} invalid src_range [{src_start}, {src_end})")
            break
        if src_end > max_src_end_s:
            max_src_end_s = src_end
    if source_duration_s is not None and max_src_end_s > source_duration_s + 0.15:
        issues.append(
            f"EditorialPlan max src_range end ({max_src_end_s:.3f}s) exceeds source duration "
            f"({source_duration_s:.3f}s)"
        )

    raw_retained = words_data.get("retained_intervals_ms") if words_data is not None else None
    clip_in_ms = _parse_int(words_data.get("clip_in_ms")) if words_data is not None else None
    if isinstance(raw_retained, list) and raw_retained and av_spans:
        valid_pairs: list[tuple[int, int]] = []
        for pair in raw_retained:
            if isinstance(pair, list) and len(pair) == 2:
                s_i = _parse_int(pair[0])
                e_i = _parse_int(pair[1])
                if s_i is not None and e_i is not None and e_i > s_i:
                    valid_pairs.append((s_i, e_i))
        if valid_pairs:
            exp_min_s = min(s for s, _ in valid_pairs) / 1000.0
            exp_max_s = max(e for _, e in valid_pairs) / 1000.0
            act_min_s = min(su.src_range.start.to_float() for su in av_spans)
            act_max_s = max(su.src_range.end.to_float() for su in av_spans)
            if abs(act_min_s - exp_min_s) > 0.25:
                issues.append(
                    f"EditorialPlan min src_range.start ({act_min_s:.3f}s) unconformed vs "
                    f"retained_intervals_ms start ({exp_min_s:.3f}s)"
                )
            if abs(act_max_s - exp_max_s) > 0.25:
                issues.append(
                    f"EditorialPlan max src_range.end ({act_max_s:.3f}s) unconformed vs "
                    f"retained_intervals_ms end ({exp_max_s:.3f}s)"
                )
            audio_spans = [su for su in av_spans if su.track == "audio"]
            if len(valid_pairs) > 1 and len(audio_spans) < 2:
                issues.append(
                    f"EditorialPlan collapsed {len(valid_pairs)} retained_intervals_ms into "
                    f"{len(audio_spans)} audio span(s)"
                )
    elif clip_in_ms is not None and clip_in_ms > 500 and av_spans:
        exp_start_s = clip_in_ms / 1000.0
        act_min_s = min(su.src_range.start.to_float() for su in av_spans)
        if abs(act_min_s - exp_start_s) > 0.25:
            issues.append(
                f"EditorialPlan min src_range.start ({act_min_s:.3f}s) unconformed vs "
                f"clip_in_ms ({exp_start_s:.3f}s)"
            )

    passed = not issues
    return (
        BitResult(
            bit=11,
            name="editorial_ir_signed",
            passed=passed,
            summary=(
                f"verify_editorial_plan=True, signature valid, {len(plan.span_uses)} spans, "
                f"{len(cam_decisions)} cam decisions, {len(plan.revisions)} revision(s)"
                if passed
                else "; ".join(issues)
            ),
            details={
                "plan_path": str(plan_path),
                "signature_valid": sig_valid,
                "verify_passed": vrep.passed,
                "verify_issue_count": len(vrep.issues),
                "source_uri_matched": source_uri_matched,
                "confidential": eff_confidential,
                "confidential_uri_safe": confidential_uri_safe,
                "camera_decision_count": len(cam_decisions),
                "expected_camera_decision_count": expected_cam_decisions,
                "display_view_revisions_synced": display_view_revisions_synced,
                "plan_platform": plan_platform,
                "max_src_end_s": round(max_src_end_s, 3),
                "span_use_count": len(plan.span_uses),
                "revision_count": len(plan.revisions),
            },
            root_cause_hint=(
                None
                if passed
                else "Inspect hawedit.editorial.compile / verify / export_v8_editorial_artifacts; "
                "re-export after remux-subs and verify camera_plan/confidential/conformed spans"
            ),
        ),
        plan,
    )


def _check_bit_12_otio_roundtrip(
    plan: EditorialPlan | None,
    otio_path: Path,
) -> BitResult:
    if plan is None:
        return BitResult(
            bit=12,
            name="otio_roundtrip_verified",
            passed=False,
            summary="Cannot verify OTIO roundtrip without valid EditorialPlan (Bit 11)",
            details={"otio_path": str(otio_path)},
            root_cause_hint="Fix Bit 11 (.editorial_plan.json) first",
        )
    if not otio_path.is_file() or otio_path.stat().st_size <= 0:
        return BitResult(
            bit=12,
            name="otio_roundtrip_verified",
            passed=False,
            summary=f"Missing .v8.otio: {otio_path}",
            details={"otio_path": str(otio_path)},
            root_cause_hint=(
                "Compile with --export-otio or run `python -m hawedit.v8 otio-export`"
            ),
        )

    try:
        imported = import_otio_json(otio_path)
        rt = verify_otio_roundtrip(plan, otio_path)
    except Exception as exc:
        return BitResult(
            bit=12,
            name="otio_roundtrip_verified",
            passed=False,
            summary=f"OTIO 0.18.1 import/roundtrip raised error: {exc}",
            details={"otio_path": str(otio_path)},
            root_cause_hint="Inspect hawedit.editorial.otio_adapter export/import fidelity",
        )

    issues: list[str] = list(rt.issues)
    if not rt.passed:
        issues.append("verify_otio_roundtrip returned passed=False")
    if rt.max_audio_dst_error_samples > 1.0:
        issues.append(
            f"max_audio_dst_error_samples={rt.max_audio_dst_error_samples:.4f} > 1.0 sample"
        )
    if not rt.source_hashes_preserved:
        issues.append("source_hashes_preserved is False")
    if not rt.span_count_matched:
        issues.append("span_count_matched is False")

    passed = not issues
    return BitResult(
        bit=12,
        name="otio_roundtrip_verified",
        passed=passed,
        summary=(
            f"OTIO 0.18.1 roundtrip OK (audio_err={rt.max_audio_dst_error_samples:.3f} smp, "
            f"video_err={rt.max_video_dst_error_frames:.3f} f, hashes=True)"
            if passed
            else "; ".join(issues[:3])
        ),
        details={
            "otio_path": str(otio_path),
            "timeline_name": imported.timeline_name,
            "passed": rt.passed,
            "max_audio_dst_error_samples": rt.max_audio_dst_error_samples,
            "max_audio_src_error_samples": rt.max_audio_src_error_samples,
            "max_video_dst_error_frames": rt.max_video_dst_error_frames,
            "max_video_src_error_frames": rt.max_video_src_error_frames,
            "source_hashes_preserved": rt.source_hashes_preserved,
            "span_count_matched": rt.span_count_matched,
            "issues": list(rt.issues),
        },
        root_cause_hint=(
            None
            if passed
            else (
                "Inspect hawedit.editorial.otio_adapter rational timebase rounding "
                "and hash metadata"
            )
        ),
    )


def _check_bit_13_clean_base_and_pack(
    ffprobe: Path,
    clip_dir: Path,
    clip_id: str,
    *,
    require_client_pack: bool,
) -> BitResult:
    clean_base = clip_dir / f"{clip_id}.v8.clean.mp4"
    cover_png = clip_dir / f"{clip_id}.v8.cover.png"
    srt_path = clip_dir / f"{clip_id}.v8.srt"
    edl_path = clip_dir / f"{clip_id}.v8.edl"
    social_zip = clip_dir / f"{clip_id}.v8.social.zip"
    review_html_local = clip_dir / "client-review.html"
    review_html_parent = clip_dir.parent / "client-review.html"
    review_html = (
        review_html_local
        if review_html_local.is_file()
        else (review_html_parent if review_html_parent.is_file() else None)
    )

    issues: list[str] = []
    clean_bytes = 0
    if not clean_base.is_file() or clean_base.stat().st_size <= 0:
        issues.append(f"missing subtitle-free clean base: {clean_base}")
    else:
        clean_bytes = clean_base.stat().st_size
        try:
            probe = _ffprobe_json(ffprobe, clean_base)
            vstream = _first_stream(probe, "video")
            astream = _first_stream(probe, "audio")
            if vstream is None or astream is None:
                issues.append(".v8.clean.mp4 missing video or audio stream")
            elif (
                _parse_int(vstream.get("width")),
                _parse_int(vstream.get("height")),
            ) not in {(1080, 1920), (2160, 3840)}:
                issues.append(
                    f".v8.clean.mp4 wrong geometry: {vstream.get('width')}x{vstream.get('height')}"
                )
        except Exception as exc:
            issues.append(f"ffprobe failed on .v8.clean.mp4: {exc}")

    client_pack_detected = any(
        p.is_file() for p in (cover_png, srt_path, edl_path, social_zip)
    ) or (review_html is not None)

    cover_ok = False
    if cover_png.is_file() and cover_png.stat().st_size > 0:
        img = cv2.imread(str(cover_png), cv2.IMREAD_COLOR)
        cover_ok = img is not None and img.size > 0 and _frame_std(img) > 2.0

    social_zip_ok = False
    if social_zip.is_file() and social_zip.stat().st_size > 0 and zipfile.is_zipfile(social_zip):
        with zipfile.ZipFile(social_zip, "r") as zf:
            social_zip_ok = len(zf.namelist()) > 0

    if client_pack_detected or require_client_pack:
        if not cover_ok:
            issues.append(f"missing or corrupt .v8.cover.png: {cover_png}")
        if not srt_path.is_file() or srt_path.stat().st_size <= 0:
            issues.append(f"missing or empty .v8.srt: {srt_path}")
    if require_client_pack:
        if not social_zip_ok:
            issues.append(f"missing or empty .v8.social.zip: {social_zip}")
        if review_html is None or review_html.stat().st_size <= 0:
            issues.append(f"missing client-review.html in {clip_dir} or {clip_dir.parent}")

    passed = not issues
    return BitResult(
        bit=13,
        name="clean_base_and_delivery_pack",
        passed=passed,
        summary=(
            f"clean_base={clean_bytes / 1_048_576:.1f} MiB, "
            f"client_pack={'verified' if (client_pack_detected or require_client_pack) else 'none'}"
            if passed
            else "; ".join(issues)
        ),
        details={
            "clean_base_exists": clean_base.is_file(),
            "clean_base_bytes": clean_bytes,
            "client_pack_detected": client_pack_detected,
            "require_client_pack": require_client_pack,
            "cover_png_ok": cover_ok,
            "srt_exists": srt_path.is_file(),
            "edl_exists": edl_path.is_file(),
            "social_zip_ok": social_zip_ok,
            "client_review_html_path": str(review_html) if review_html else None,
        },
        root_cause_hint=(
            None
            if passed
            else "Pass --keep-clean-base and --client-pack (or `python -m hawedit.v8 episode`)"
        ),
    )


def _check_bit_14_visual_contact_sheet(
    ffmpeg: Path,
    mp4_path: Path,
    duration_s: float | None,
    contact_sheet_out: Path,
) -> BitResult:
    if not mp4_path.is_file() or duration_s is None or duration_s <= 0.0:
        return BitResult(
            bit=14,
            name="visual_contact_sheet",
            passed=False,
            summary="Cannot render contact sheet without valid output MP4 (Bit 2)",
            details={"contact_sheet_path": str(contact_sheet_out)},
            root_cause_hint="Fix Bit 2 (.v8.mp4) first",
        )

    sheet_out = contact_sheet_out.resolve()
    hook_out = sheet_out.with_name(f"{sheet_out.stem}_hook_1p2s.jpg")
    mid_out = sheet_out.with_name(f"{sheet_out.stem}_mid_50pct.jpg")

    sample_times = [
        round(min(duration_s - 0.15, max(0.05, duration_s * f)), 3) for f in _CONTACT_FRACTIONS
    ]
    tiles: list[np.ndarray[Any, Any]] = []
    blank_frames: list[str] = []

    try:
        for frac, ts in zip(_CONTACT_FRACTIONS, sample_times, strict=True):
            frame = _grab_frame_bgr(ffmpeg, mp4_path, ts)
            if _frame_std(frame) <= 2.0:
                blank_frames.append(f"{int(frac * 100)}%@{ts:.2f}s")
            resized = cv2.resize(frame, (_TILE_W, _TILE_H), interpolation=cv2.INTER_AREA)
            banner = np.full((_BANNER_H, _TILE_W, 3), (27, 22, 20), dtype=np.uint8)
            label = f"{int(frac * 100):02d}% | {_format_mmss(ts)}"
            cv2.putText(
                banner,
                label,
                (12, 25),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.68,
                (235, 240, 248),
                2,
                cv2.LINE_AA,
            )
            tiles.append(np.vstack([banner, resized]))

        row0 = np.hstack(tiles[0:3])
        row1 = np.hstack(tiles[3:6])
        grid = np.vstack([row0, row1])
        _write_jpeg_atomic(grid, sheet_out, quality=92)

        hook_ts = round(min(1.2, duration_s * 0.25), 3)
        mid_ts = round(duration_s * 0.50, 3)
        hook_frame = _grab_frame_bgr(ffmpeg, mp4_path, hook_ts)
        mid_frame = _grab_frame_bgr(ffmpeg, mp4_path, mid_ts)
        if _frame_std(hook_frame) <= 2.0:
            blank_frames.append(f"hook@{hook_ts:.2f}s")
        if _frame_std(mid_frame) <= 2.0:
            blank_frames.append(f"mid@{mid_ts:.2f}s")
        _write_jpeg_atomic(hook_frame, hook_out, quality=92)
        _write_jpeg_atomic(mid_frame, mid_out, quality=92)
    except Exception as exc:
        return BitResult(
            bit=14,
            name="visual_contact_sheet",
            passed=False,
            summary=f"Contact sheet / frame grab failed: {exc}",
            details={"contact_sheet_path": str(sheet_out)},
            root_cause_hint="Check ffmpeg frame extraction and output directory write permissions",
        )

    issues: list[str] = []
    if blank_frames:
        issues.append(f"blank/solid frames detected at {blank_frames}")
    for path_check in (sheet_out, hook_out, mid_out):
        decoded = cv2.imread(str(path_check), cv2.IMREAD_COLOR)
        if decoded is None or decoded.size == 0:
            issues.append(f"written image failed decode verification: {path_check}")

    passed = not issues
    return BitResult(
        bit=14,
        name="visual_contact_sheet",
        passed=passed,
        summary=(
            f"3x2 sheet ({grid.shape[1]}x{grid.shape[0]}) + hook/mid full-res grabs ready "
            "— MUST visually inspect via read_file"
            if passed
            else "; ".join(issues)
        ),
        details={
            "contact_sheet_path": str(sheet_out),
            "contact_sheet_dimensions": [int(grid.shape[1]), int(grid.shape[0])],
            "hook_frame_path": str(hook_out),
            "hook_timestamp_s": hook_ts,
            "mid_frame_path": str(mid_out),
            "mid_timestamp_s": mid_ts,
            "sample_timestamps_s": sample_times,
            "visual_inspection_required": True,
        },
        root_cause_hint=(
            None
            if passed
            else "Inspect blank/black frame corruption in video encode or overlay composite"
        ),
    )


def run_monitor(
    *,
    clip_dir: Path,
    clip_id: str,
    source_mp4: Path,
    contact_sheet_out: Path | None,
    min_dur_s: float,
    max_dur_s: float,
    require_client_pack: bool,
    confidential: bool = False,
    require_cards: bool = False,
    language: str | None = None,
) -> dict[str, Any]:
    """Execute all 14 deterministic bit checks and return the structured scorecard."""
    ffmpeg, ffprobe = _resolve_ffmpeg_tools()

    mp4_path = clip_dir / f"{clip_id}.v8.mp4"
    words_path = clip_dir / f"{clip_id}.words.json"
    grill_path = clip_dir / f"{clip_id}.grill.json"
    camera_plan_path = clip_dir / f"{clip_id}.camera_plan.json"
    saliency_path = clip_dir / f"{clip_id}.saliency.json"
    director_path = clip_dir / f"{clip_id}.director.json"
    plan_path = clip_dir / f"{clip_id}.editorial_plan.json"
    otio_path = clip_dir / f"{clip_id}.v8.otio"
    srt_path = clip_dir / f"{clip_id}.v8.srt"
    ass_path = clip_dir / f"{clip_id}.v8.ass"
    sheet_path = (
        contact_sheet_out
        if contact_sheet_out is not None
        else clip_dir / f"{clip_id}.stress_contact_sheet.jpg"
    )

    words_data: dict[str, Any] | None = None
    if words_path.is_file():
        try:
            words_data = _load_json_dict(words_path)
        except Exception:
            words_data = None

    grill_data: dict[str, Any] | None = None
    if grill_path.is_file():
        try:
            grill_data = _load_json_dict(grill_path)
        except Exception:
            grill_data = None

    raw_lang = (
        language
        if (language is not None and language.strip().lower() != "auto")
        else (words_data.get("language") if isinstance(words_data, Mapping) else None)
    )
    resolved_lang = (
        raw_lang.strip().lower() if isinstance(raw_lang, str) and raw_lang.strip() else "ckb"
    )
    if resolved_lang not in ("ckb", "en", "ar"):
        resolved_lang = "ckb"

    bit1, source_dur_s = _check_bit_1_source_landscape(ffprobe, source_mp4)
    bit2, out_dur_s = _check_bit_2_output_vertical(
        ffprobe, mp4_path, min_dur_s=min_dur_s, max_dur_s=max_dur_s
    )
    bit3, word_objs = _check_bit_3_kurdish_sorani(
        words_data,
        srt_path=srt_path,
        ass_path=ass_path,
        require_client_pack=require_client_pack,
        language=resolved_lang,
    )
    bit4 = _check_bit_4_story_context_closure(
        clip_id,
        word_objs,
        words_data=words_data,
        grill_data=grill_data,
        srt_path=srt_path,
        out_dur_s=out_dur_s,
        language=resolved_lang,
    )
    bit5 = _check_bit_5_audio_craft(ffmpeg, mp4_path, grill_data, words_data)
    bit6 = _check_bit_6_semi_markov_camera(camera_plan_path, grill_data)
    bit7 = _check_bit_7_asd_framing(grill_data, words_data)
    bit8 = _check_bit_8_saliency_and_platform(saliency_path, words_data)
    bit9 = _check_bit_9_subtitles_rtl_pacing(
        grill_data,
        words_data,
        srt_path=srt_path,
        ass_path=ass_path,
        require_client_pack=require_client_pack,
        language=resolved_lang,
    )
    bit10 = _check_bit_10_watch_and_grill(
        grill_data,
        director_path,
        mp4_path=mp4_path,
        words_data=words_data,
        require_cards=require_cards,
    )
    bit11, plan = _check_bit_11_editorial_ir(
        plan_path,
        source_mp4,
        source_dur_s,
        words_data=words_data,
        camera_plan_path=camera_plan_path,
        confidential=confidential,
    )
    bit12 = _check_bit_12_otio_roundtrip(plan, otio_path)
    bit13 = _check_bit_13_clean_base_and_pack(
        ffprobe, clip_dir, clip_id, require_client_pack=require_client_pack
    )
    bit14 = _check_bit_14_visual_contact_sheet(ffmpeg, mp4_path, out_dur_s, sheet_path)

    results = [
        bit1,
        bit2,
        bit3,
        bit4,
        bit5,
        bit6,
        bit7,
        bit8,
        bit9,
        bit10,
        bit11,
        bit12,
        bit13,
        bit14,
    ]
    failed = [r for r in results if not r.passed]
    return {
        "clip_id": clip_id,
        "clip_dir": str(clip_dir),
        "source_mp4": str(source_mp4),
        "language": resolved_lang,
        "all_passed": len(failed) == 0,
        "passed_count": len(results) - len(failed),
        "total_bits": len(results),
        "failed_bits": [f"Bit {r.bit} ({r.name})" for r in failed],
        "bits": [r.to_dict() for r in results],
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hawedit_stress_monitor.py",
        description="Deterministic 14-bit fail-stop monitor for HawEdit ZARPODCAST stress tests.",
    )
    p.add_argument("--clip-dir", type=Path, required=True, help="Directory holding compiled clip.")
    p.add_argument("--clip-id", type=str, required=True, help="Clip ID prefix (e.g. zar_ai_vnext).")
    p.add_argument("--source-mp4", type=Path, required=True, help="Original landscape source MP4.")
    p.add_argument(
        "--contact-sheet-out",
        type=Path,
        default=None,
        help="Optional path for the 3x2 labeled contact sheet JPG.",
    )
    p.add_argument(
        "--min-dur-s",
        type=float,
        default=30.0,
        help="Minimum allowed adaptive output duration in seconds (default: 30).",
    )
    p.add_argument(
        "--max-dur-s",
        type=float,
        default=180.0,
        help="Maximum allowed adaptive output duration in seconds (default: 180).",
    )
    p.add_argument(
        "--require-client-pack",
        action="store_true",
        help="Strictly require full client delivery pack (.v8.srt, .v8.cover.png, .v8.social.zip, "
        "client-review.html).",
    )
    p.add_argument(
        "--require-cards",
        action="store_true",
        help="Strictly require >= 1 grounded VisualInterrupt card in .director.json.",
    )
    p.add_argument(
        "--confidential",
        action="store_true",
        help="Enforce confidential source URI redaction (file://<basename>, no host paths).",
    )
    p.add_argument(
        "--lang",
        type=str,
        choices=("ckb", "en", "ar"),
        default=None,
        help="Target clip language (defaults to .words.json 'language' field or 'ckb').",
    )
    p.add_argument("--json", action="store_true", help="Emit full JSON scorecard to stdout.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    if args.min_dur_s <= 0.0 or args.max_dur_s < args.min_dur_s:
        print(
            f"Invalid duration bounds [{args.min_dur_s}, {args.max_dur_s}]",
            file=sys.stderr,
        )
        return 2

    try:
        report = run_monitor(
            clip_dir=args.clip_dir,
            clip_id=args.clip_id,
            source_mp4=args.source_mp4,
            contact_sheet_out=args.contact_sheet_out,
            min_dur_s=args.min_dur_s,
            max_dur_s=args.max_dur_s,
            require_client_pack=bool(args.require_client_pack),
            confidential=bool(args.confidential),
            require_cards=bool(args.require_cards),
            language=args.lang,
        )
    except Exception as exc:
        print(f"hawedit_stress_monitor fatal error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status_banner = "PASS (14/14)" if report["all_passed"] else "FAIL-STOP"
        print(
            f"HawEdit 14-Bit Stress Monitor [{status_banner}] — "
            f"{report['clip_id']} ({report['passed_count']}/{report['total_bits']})"
        )
        for bit in report["bits"]:
            mark = "PASS" if bit["passed"] else "FAIL"
            print(f"  [{mark}] Bit {bit['bit']:02d} {bit['name']}: {bit['summary']}")
            if not bit["passed"] and bit.get("root_cause_hint"):
                print(f"         -> Hint: {bit['root_cause_hint']}")

    return 0 if report["all_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
