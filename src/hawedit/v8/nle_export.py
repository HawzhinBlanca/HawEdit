"""Pure-Python native NLE project exporters for HawEdit V8/V9 clips (D-417).

Generates lossless, editable timelines for:
- **CapCut / Jianying Desktop** (``draft_content.json`` + ``draft_meta_info.json`` in
  ``<clip_id>.capcut.zip``, plus optional direct local Drafts folder install).
- **Adobe Premiere Pro / DaVinci Resolve** (FCP7 XML / XMEML v5 ``<clip_id>.premiere.xml``).
- **Final Cut Pro** (FCPXML 1.10 ``<clip_id>.fcpxml``).

Zero external dependencies (stdlib ``json``, ``xml.etree.ElementTree``, ``zipfile``).
Strict fail-stop on missing source media, malformed word manifests, or path-escape attempts.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import quote

from hawedit.atomic_fs import (
    is_reparse_point,
    is_windows_reserved_name,
    replace_atomic,
    write_text_atomic,
)

__all__ = [
    "NLECameraPunch",
    "NLEExportError",
    "NLEExportResult",
    "NLEFormat",
    "NLEJLCutOffset",
    "detect_local_capcut_drafts_root",
    "export_all_nle_projects",
    "export_nle_project",
]

NLEFormat = Literal["capcut", "premiere", "fcpxml"]
_VALID_NLE_FORMATS: Final[frozenset[str]] = frozenset({"capcut", "premiere", "fcpxml"})
_SRT_TC_RE: Final[re.Pattern[str]] = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)
_SAFE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")
_XML10_INVALID_RE: Final[re.Pattern[str]] = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"
)
_LONE_SURROGATE_RE: Final[re.Pattern[str]] = re.compile(r"[\ud800-\udfff]")


def _xml_safe(text: str) -> str:
    """Strip XML 1.0 forbidden control characters before ElementTree serialization."""
    return _XML10_INVALID_RE.sub("", text)


def _strip_surrogates(text: str) -> str:
    """Strip lone UTF-16 surrogates so JSON/CapCut UTF-8 encoding never raises."""
    return _LONE_SURROGATE_RE.sub("", text)


def _fcpxml_timebase(fps: float) -> tuple[int, int, float, str]:
    """Return exact FCPXML ``(frame_num, frame_den, exact_fps, format_rate_tag)``."""
    if abs(fps - 23.976) < 0.05:
        return (1001, 24_000, 24_000.0 / 1001.0, "2398")
    if abs(fps - 29.97) < 0.05:
        return (1001, 30_000, 30_000.0 / 1001.0, "2997")
    if abs(fps - 59.94) < 0.05:
        return (1001, 60_000, 60_000.0 / 1001.0, "5994")
    tb = max(1, round(fps))
    return (1, tb, float(tb), str(tb))


def _reject_symlink_or_reparse(path: Path, label: str) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise NLEExportError(f"Cannot inspect {label} {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or is_reparse_point(st):
        raise NLEExportError(f"Refusing symlink/reparse point for {label}: {path}")


class NLEExportError(RuntimeError):
    """Raised when an NLE project export cannot be built cleanly (strict fail-stop)."""


@dataclass(frozen=True, slots=True)
class NLECameraPunch:
    """Virtual B-Cam punch-in scale keyframe span exported into NLE timelines."""

    start_ms: int
    end_ms: int
    scale_start: float = 1.0
    scale_end: float = 1.12
    kind: str = "punch_in"


@dataclass(frozen=True, slots=True)
class NLEJLCutOffset:
    """Audio split-edit offset at a video cut boundary (negative = J-cut, positive = L-cut)."""

    cut_ms: int
    offset_ms: int


@dataclass(frozen=True, slots=True)
class _SubtitleCue:
    index: int
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class _ClipNLEModel:
    clip_id: str
    media_path: Path
    duration_ms: int
    fps: float
    width: int
    height: int
    hook_title_ckb: str
    segments_ms: tuple[tuple[int, int], ...]
    cues: tuple[_SubtitleCue, ...]
    camera_punches: tuple[NLECameraPunch, ...] = ()
    jl_cut_offsets_by_seg: tuple[tuple[int, int], ...] = ()
    lut_path: Path | None = None
    base_segments_ms: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class NLEExportResult:
    """Audit record for a written native NLE project artifact."""

    clip_id: str
    fmt: NLEFormat
    output_path: Path
    segment_count: int
    subtitle_cue_count: int
    capcut_draft_dir: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "format": self.fmt,
            "output_path": str(self.output_path),
            "segment_count": self.segment_count,
            "subtitle_cue_count": self.subtitle_cue_count,
            "capcut_draft_dir": (
                str(self.capcut_draft_dir) if self.capcut_draft_dir is not None else None
            ),
        }


def _resolve_clip_id_and_dir(clip_target: Path) -> tuple[str, Path]:
    name = clip_target.name
    clip_id = clip_target.stem
    for suffix in (
        ".v8.clean.mp4",
        ".v8.mp4",
        ".words.json",
        ".director.json",
        ".v8.srt",
        ".v8.otio",
        ".editorial_plan.json",
    ):
        if name.endswith(suffix):
            clip_id = name[: -len(suffix)]
            break
    if not clip_id or not clip_id.strip():
        raise NLEExportError(f"Empty clip_id derived from {clip_target}")
    if is_windows_reserved_name(clip_id):
        raise NLEExportError(f"Refusing Windows reserved clip_id: {clip_id!r}")
    return clip_id, clip_target.parent


def _tc_to_ms(h: str, m: str, s: str, ms: str) -> int:
    return ((int(h) * 3600) + (int(m) * 60) + int(s)) * 1000 + int(ms)


def _parse_srt_cues(srt_path: Path) -> tuple[_SubtitleCue, ...]:
    raw = srt_path.read_text(encoding="utf-8-sig")
    cues: list[_SubtitleCue] = []
    for block in re.split(r"\r?\n\r?\n+", raw.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        tc_idx = next((i for i, ln in enumerate(lines) if _SRT_TC_RE.match(ln) is not None), None)
        if tc_idx is None:
            continue
        m = _SRT_TC_RE.match(lines[tc_idx])
        if m is None:
            continue
        start_ms = _tc_to_ms(m.group(1), m.group(2), m.group(3), m.group(4))
        end_ms = _tc_to_ms(m.group(5), m.group(6), m.group(7), m.group(8))
        body = " ".join(lines[tc_idx + 1 :]).strip()
        if body and end_ms > start_ms:
            cues.append(
                _SubtitleCue(index=len(cues) + 1, start_ms=start_ms, end_ms=end_ms, text=body)
            )
    return tuple(cues)


def _cues_from_words_json(raw_words: Sequence[Mapping[str, Any]]) -> tuple[_SubtitleCue, ...]:
    cues: list[_SubtitleCue] = []
    buf_words: list[str] = []
    buf_start: int | None = None
    buf_end = 0
    for item in raw_words:
        tok = str(item.get("w", "")).strip()
        if not tok:
            continue
        ws = int(item["start_ms"])
        we = int(item["end_ms"])
        if buf_start is None:
            buf_start = ws
        buf_words.append(tok)
        buf_end = max(buf_end, we)
        if len(buf_words) >= 2:
            if buf_end > buf_start:
                cues.append(
                    _SubtitleCue(
                        index=len(cues) + 1,
                        start_ms=buf_start,
                        end_ms=buf_end,
                        text=" ".join(buf_words),
                    )
                )
            buf_words = []
            buf_start = None
            buf_end = 0
    if buf_words and buf_start is not None and buf_end > buf_start:
        cues.append(
            _SubtitleCue(
                index=len(cues) + 1,
                start_ms=buf_start,
                end_ms=buf_end,
                text=" ".join(buf_words),
            )
        )
    return tuple(cues)


def _load_clip_nle_model(clip_target: Path) -> _ClipNLEModel:
    clip_id, base_dir = _resolve_clip_id_and_dir(clip_target)
    words_path = base_dir / f"{clip_id}.words.json"
    clean_mp4 = base_dir / f"{clip_id}.v8.clean.mp4"
    burned_mp4 = base_dir / f"{clip_id}.v8.mp4"
    director_path = base_dir / f"{clip_id}.director.json"
    srt_path = base_dir / f"{clip_id}.v8.srt"

    # Prefer subtitle-free clean base so the NLE user gets editable Kurdish text layers on top.
    if clean_mp4.is_file() and clean_mp4.stat().st_size > 0:
        media_path = clean_mp4.resolve()
    elif burned_mp4.is_file() and burned_mp4.stat().st_size > 0:
        media_path = burned_mp4.resolve()
    else:
        raise NLEExportError(
            f"Missing rendered clip MP4 for {clip_id} (checked {clean_mp4} and {burned_mp4})"
        )

    if not words_path.is_file() or words_path.stat().st_size == 0:
        raise NLEExportError(f"Missing or empty word manifest for NLE export: {words_path}")
    try:
        meta = json.loads(words_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NLEExportError(f"Invalid word manifest {words_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise NLEExportError(f"Word manifest {words_path} must be a JSON object")

    raw_words = meta.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        raise NLEExportError(f"Word manifest {words_path} contains no words")

    try:
        max_word_end = 0
        has_word_mapping = False
        for w in raw_words:
            if not isinstance(w, Mapping):
                continue
            has_word_mapping = True
            ws_raw = w["start_ms"]
            we_raw = w["end_ms"]
            if isinstance(ws_raw, bool) or isinstance(we_raw, bool):
                raise TypeError("word timestamps must be integers, not bool")
            ws_i = int(ws_raw)
            we_i = int(we_raw)
            if ws_i < 0 or we_i < ws_i:
                raise ValueError(f"invalid word span [{ws_i}, {we_i}]")
            max_word_end = max(max_word_end, we_i)
        if not has_word_mapping:
            raise ValueError("words list contains no mapping entries")
    except (KeyError, TypeError, ValueError) as exc:
        raise NLEExportError(f"Malformed word timing in {words_path}: {exc}") from exc

    raw_dur = meta.get("duration_ms", max_word_end)
    if isinstance(raw_dur, bool) or not isinstance(raw_dur, int) or raw_dur <= 0:
        duration_ms = max(1, max_word_end)
    else:
        duration_ms = raw_dur

    raw_fps = meta.get("fps", 25.0)
    fps = (
        float(raw_fps)
        if not isinstance(raw_fps, bool)
        and isinstance(raw_fps, int | float)
        and math.isfinite(float(raw_fps))
        and float(raw_fps) > 0.0
        else 25.0
    )
    raw_w = meta.get("width", 1080)
    raw_h = meta.get("height", 1920)
    width = (
        int(raw_w) if not isinstance(raw_w, bool) and isinstance(raw_w, int) and raw_w > 0 else 1080
    )
    height = (
        int(raw_h) if not isinstance(raw_h, bool) and isinstance(raw_h, int) and raw_h > 0 else 1920
    )

    hook_title = clip_id
    if director_path.is_file():
        try:
            d_doc = json.loads(director_path.read_text(encoding="utf-8"))
            if isinstance(d_doc, dict) and isinstance(d_doc.get("hook_title_ckb"), str):
                stripped = d_doc["hook_title_ckb"].strip()
                if stripped:
                    hook_title = stripped
        except (OSError, ValueError):
            pass

    raw_cuts = meta.get("seam_cuts_ms")
    raw_meta_jl = meta.get("nle_jl_cut_offsets_ms")
    cut_pts = sorted(
        {
            int(c)
            for c in (raw_cuts if isinstance(raw_cuts, list) else ())
            if isinstance(c, int) and not isinstance(c, bool) and 0 < c < duration_ms
        }
    )
    bounds = [0, *cut_pts, duration_ms]
    base_segments = tuple((a, b) for a, b in pairwise(bounds) if b > a)
    meta_jl_items: tuple[Any, ...] = (
        tuple(raw_meta_jl) if isinstance(raw_meta_jl, list) and raw_meta_jl else ()
    )
    segments = (
        _split_segments_for_jl_offsets(base_segments, meta_jl_items, duration_ms)
        if meta_jl_items
        else base_segments
    )

    if srt_path.is_file() and srt_path.stat().st_size > 0:
        cues = _parse_srt_cues(srt_path)
    else:
        cues = _cues_from_words_json([w for w in raw_words if isinstance(w, Mapping)])

    raw_meta_punches = meta.get("nle_camera_punches")
    meta_punches = (
        _normalize_camera_punches(raw_meta_punches, duration_ms)
        if isinstance(raw_meta_punches, list) and raw_meta_punches
        else ()
    )
    meta_jl = _normalize_jl_cut_offsets(meta_jl_items, segments) if meta_jl_items else ()
    raw_meta_lut = meta.get("lut_path")
    meta_lut = (
        _normalize_lut_path(raw_meta_lut)
        if isinstance(raw_meta_lut, str) and raw_meta_lut.strip()
        else None
    )

    return _ClipNLEModel(
        clip_id=clip_id,
        media_path=media_path,
        duration_ms=duration_ms,
        fps=fps,
        width=width,
        height=height,
        hook_title_ckb=hook_title,
        segments_ms=segments,
        cues=cues,
        camera_punches=meta_punches,
        jl_cut_offsets_by_seg=meta_jl,
        lut_path=meta_lut,
        base_segments_ms=base_segments,
    )


def _file_uri(path: Path, *, fcp7_localhost: bool = False) -> str:
    posix = path.resolve().as_posix()
    encoded = quote(posix, safe="/:")
    if not encoded.startswith("/"):
        encoded = "/" + encoded
    return f"file://localhost{encoded}" if fcp7_localhost else f"file://{encoded}"


def _ms_to_frames(ms: int, fps: float) -> int:
    return max(0, round((ms / 1000.0) * fps))


def detect_local_capcut_drafts_root() -> Path | None:
    """Return the local CapCut Desktop drafts directory if it exists on this host."""
    candidates: list[Path] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(
                Path(local_app) / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft"
            )
            candidates.append(
                Path(local_app) / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft"
            )
    else:
        home = Path.home()
        candidates.append(
            home / "Movies" / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft"
        )
        candidates.append(
            home / "Movies" / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft"
        )
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def _normalize_camera_punches(
    raw_punches: Sequence[Any],
    duration_ms: int,
) -> tuple[NLECameraPunch, ...]:
    out: list[NLECameraPunch] = []
    for idx, item in enumerate(raw_punches):
        if isinstance(item, NLECameraPunch):
            s_ms, e_ms = item.start_ms, item.end_ms
            sc0, sc1, kind = item.scale_start, item.scale_end, item.kind
        elif isinstance(item, Mapping):
            try:
                s_ms = int(item["start_ms"])
                e_ms = int(item["end_ms"])
                sc0 = float(item.get("scale_start", 1.0))
                sc1 = float(item.get("scale_end", item.get("scale", 1.12)))
                kind = str(item.get("kind", "punch_in"))
            except (KeyError, TypeError, ValueError) as exc:
                raise NLEExportError(f"Invalid camera_punches[{idx}]: {exc}") from exc
        elif hasattr(item, "start_ms") and hasattr(item, "end_ms"):
            try:
                s_ms = int(item.start_ms)
                e_ms = int(item.end_ms)
                sc0 = float(getattr(item, "scale_start", 1.0))
                sc1 = float(getattr(item, "scale_end", getattr(item, "scale", 1.12)))
                kind = str(getattr(item, "kind", "punch_in"))
            except (TypeError, ValueError) as exc:
                raise NLEExportError(f"Invalid camera_punches[{idx}]: {exc}") from exc
        elif isinstance(item, tuple | list) and len(item) in (3, 4):
            try:
                s_ms = int(item[0])
                e_ms = int(item[1])
                if len(item) == 3:
                    sc0, sc1 = 1.0, float(item[2])
                else:
                    sc0, sc1 = float(item[2]), float(item[3])
                kind = "punch_in"
            except (TypeError, ValueError) as exc:
                raise NLEExportError(f"Invalid camera_punches[{idx}]: {exc}") from exc
        else:
            raise NLEExportError(f"Unsupported camera_punches[{idx}] entry: {item!r}")

        if not (math.isfinite(sc0) and math.isfinite(sc1) and sc0 > 0.0 and sc1 > 0.0):
            raise NLEExportError(
                f"camera_punches[{idx}] scales must be positive finite, got ({sc0}, {sc1})"
            )
        clamped_s = max(0, min(duration_ms, s_ms))
        clamped_e = max(0, min(duration_ms, e_ms))
        if clamped_e > clamped_s:
            out.append(
                NLECameraPunch(
                    start_ms=clamped_s,
                    end_ms=clamped_e,
                    scale_start=sc0,
                    scale_end=sc1,
                    kind=kind.strip() or "punch_in",
                )
            )
    out.sort(key=lambda p: (p.start_ms, p.end_ms))
    return tuple(out)


def _normalize_jl_cut_offsets(
    raw_offsets: Sequence[Any],
    segments_ms: Sequence[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    """Map J/L-cut offsets to interior segment indices ``1 .. len(segments_ms) - 1``."""
    if not raw_offsets or len(segments_ms) < 2:
        return ()

    cut_boundaries = [(seg_idx, segments_ms[seg_idx][0]) for seg_idx in range(1, len(segments_ms))]

    def _match_cut_ms(cut_ms: int) -> int | None:
        best_seg: int | None = None
        best_dist = 251
        for seg_idx, b_ms in cut_boundaries:
            dist = abs(b_ms - cut_ms)
            if dist < best_dist:
                best_dist = dist
                best_seg = seg_idx
        return best_seg

    by_seg: dict[int, int] = {}
    for idx, item in enumerate(raw_offsets):
        seg_idx: int | None = None
        off_ms: int
        if type(item) is int:
            seg_idx = idx + 1
            off_ms = item
        elif isinstance(item, NLEJLCutOffset):
            seg_idx = _match_cut_ms(item.cut_ms)
            off_ms = item.offset_ms
        elif isinstance(item, Mapping):
            raw_off = item.get("offset_ms", item.get("av_offset_ms"))
            if isinstance(raw_off, bool) or not isinstance(raw_off, int):
                raise NLEExportError(f"jl_cut_offsets_ms[{idx}] missing integer offset_ms")
            off_ms = raw_off
            if "segment_index" in item or "cut_index" in item:
                raw_si = item.get("segment_index", item.get("cut_index"))
                if isinstance(raw_si, bool) or not isinstance(raw_si, int):
                    raise NLEExportError(f"jl_cut_offsets_ms[{idx}] invalid segment_index")
                seg_idx = raw_si
            elif "cut_ms" in item or "start_ms" in item:
                raw_cm = item.get("cut_ms", item.get("start_ms"))
                if isinstance(raw_cm, bool) or not isinstance(raw_cm, int):
                    raise NLEExportError(f"jl_cut_offsets_ms[{idx}] invalid cut_ms")
                seg_idx = _match_cut_ms(raw_cm)
            else:
                raise NLEExportError(
                    f"jl_cut_offsets_ms[{idx}] mapping must include segment_index/cut_index "
                    "or cut_ms/start_ms"
                )
        elif hasattr(item, "av_offset_ms") and hasattr(item, "start_ms"):
            raw_off = item.av_offset_ms
            raw_cm = item.start_ms
            if isinstance(raw_off, bool) or not isinstance(raw_off, int):
                raise NLEExportError(f"jl_cut_offsets_ms[{idx}] invalid av_offset_ms")
            if isinstance(raw_cm, bool) or not isinstance(raw_cm, int):
                raise NLEExportError(f"jl_cut_offsets_ms[{idx}] invalid start_ms")
            off_ms = raw_off
            seg_idx = _match_cut_ms(raw_cm)
        elif isinstance(item, tuple | list) and len(item) == 2:
            a, b = item[0], item[1]
            if isinstance(a, bool) or not isinstance(a, int):
                raise NLEExportError(f"jl_cut_offsets_ms[{idx}] key must be int, got {a!r}")
            if isinstance(b, bool) or not isinstance(b, int):
                raise NLEExportError(f"jl_cut_offsets_ms[{idx}] offset must be int, got {b!r}")
            off_ms = b
            matched = _match_cut_ms(a)
            if matched is not None:
                seg_idx = matched
            elif 1 <= a < len(segments_ms):
                seg_idx = a
        else:
            raise NLEExportError(f"Unsupported jl_cut_offsets_ms[{idx}] entry: {item!r}")

        if seg_idx is not None and 1 <= seg_idx < len(segments_ms) and off_ms != 0:
            by_seg[seg_idx] = off_ms

    return tuple(sorted(by_seg.items()))


def _normalize_lut_path(lut_path: Path | str | None) -> Path | None:
    if lut_path is None:
        return None
    raw = str(lut_path).strip()
    if not raw:
        raise NLEExportError("lut_path must be a non-empty path or None")
    return Path(raw)


def _split_segments_for_jl_offsets(
    segments_ms: tuple[tuple[int, int], ...],
    raw_offsets: Sequence[Any],
    duration_ms: int,
) -> tuple[tuple[int, int], ...]:
    """Split ``segments_ms`` at caller-supplied J/L-cut timestamps lacking a nearby seam cut."""
    if not raw_offsets or duration_ms <= 1:
        return segments_ms
    existing_cuts = {seg[0] for seg in segments_ms[1:] if 0 < seg[0] < duration_ms}
    added_cuts: set[int] = set()
    for item in raw_offsets:
        cm: int | None = None
        off_ms: int | None = None
        if isinstance(item, NLEJLCutOffset):
            cm, off_ms = item.cut_ms, item.offset_ms
        elif isinstance(item, Mapping):
            if "segment_index" not in item and "cut_index" not in item:
                raw_cm = item.get("cut_ms", item.get("start_ms"))
                raw_off = item.get("offset_ms", item.get("av_offset_ms"))
                if (
                    isinstance(raw_cm, int)
                    and not isinstance(raw_cm, bool)
                    and isinstance(raw_off, int)
                    and not isinstance(raw_off, bool)
                ):
                    cm, off_ms = raw_cm, raw_off
        elif hasattr(item, "av_offset_ms") and hasattr(item, "start_ms"):
            raw_cm = item.start_ms
            raw_off = item.av_offset_ms
            if (
                isinstance(raw_cm, int)
                and not isinstance(raw_cm, bool)
                and isinstance(raw_off, int)
                and not isinstance(raw_off, bool)
            ):
                cm, off_ms = raw_cm, raw_off
        elif isinstance(item, tuple | list) and len(item) == 2:
            a, b = item[0], item[1]
            if (
                isinstance(a, int)
                and not isinstance(a, bool)
                and isinstance(b, int)
                and not isinstance(b, bool)
                and a >= 250
                and not (1 <= a < len(segments_ms))
            ):
                cm, off_ms = a, b
        if (
            cm is not None
            and off_ms is not None
            and off_ms != 0
            and 0 < cm < duration_ms
            and all(abs(existing - cm) > 250 for existing in existing_cuts)
        ):
            added_cuts.add(cm)
    if not added_cuts:
        return segments_ms
    all_cuts = sorted(existing_cuts | added_cuts)
    bounds = [0, *all_cuts, duration_ms]
    return tuple((a, b) for a, b in pairwise(bounds) if b > a)


def _compute_audio_ms_bounds(
    segments_ms: Sequence[tuple[int, int]],
    jl_by_seg: Mapping[int, int],
    duration_ms: int,
) -> list[tuple[int, int]]:
    """Compute contiguous millisecond audio segment bounds honoring J/L-cut offsets."""
    n_seg = len(segments_ms)
    if n_seg == 0:
        return []
    cuts = [segments_ms[0][0], *(segments_ms[i][0] for i in range(1, n_seg)), duration_ms]
    a_cuts = list(cuts)
    for seg_idx in range(1, n_seg):
        off = jl_by_seg.get(seg_idx, 0)
        if off != 0:
            lo = min(cuts[seg_idx], a_cuts[seg_idx - 1] + 40)
            hi = max(cuts[seg_idx], cuts[seg_idx + 1] - 40)
            if lo < hi:
                a_cuts[seg_idx] = max(lo, min(hi, cuts[seg_idx] + off))
    return [(a_cuts[i], a_cuts[i + 1]) for i in range(n_seg)]


def _clipped_punch_endpoints(
    punch: NLECameraPunch, seg_s: int, seg_e: int
) -> tuple[int, int, float, float]:
    """Clip a punch onto ``[seg_s, seg_e]`` with linear scale interpolation at cut edges."""
    clip_s = max(seg_s, punch.start_ms)
    clip_e = min(seg_e, punch.end_ms)
    span = punch.end_ms - punch.start_ms
    if span <= 0:
        return clip_s, clip_e, punch.scale_start, punch.scale_end
    t0 = (clip_s - punch.start_ms) / float(span)
    t1 = (clip_e - punch.start_ms) / float(span)
    sc0 = punch.scale_start + (punch.scale_end - punch.scale_start) * t0
    sc1 = punch.scale_start + (punch.scale_end - punch.scale_start) * t1
    return clip_s, clip_e, sc0, sc1


def _compute_audio_frame_bounds(
    q_segments: Sequence[tuple[int, int, int, int]],
    jl_by_seg: Mapping[int, int],
    fps: float,
    total_frames: int,
    *,
    orig_segments_ms: Sequence[tuple[int, int]] | None = None,
) -> list[tuple[int, int]]:
    """Compute contiguous frame-accurate audio bounds honoring J/L-cut offsets.

    Maps offsets by boundary timestamp when ``orig_segments_ms`` is supplied so sub-frame
    segment merges during quantization never shift an offset onto the wrong cut boundary.
    """
    n_seg = len(q_segments)
    if n_seg == 0:
        return []
    jl_by_boundary_ms: dict[int, int] | None = None
    if orig_segments_ms is not None:
        jl_by_boundary_ms = {
            orig_segments_ms[seg_i][0]: off
            for seg_i, off in jl_by_seg.items()
            if 1 <= seg_i < len(orig_segments_ms) and off != 0
        }
    v_cuts = [q_segments[0][2], *(q_segments[i][2] for i in range(1, n_seg)), total_frames]
    a_cuts = list(v_cuts)
    for seg_idx in range(1, n_seg):
        off_ms = (
            jl_by_boundary_ms.get(q_segments[seg_idx][0], 0)
            if jl_by_boundary_ms is not None
            else jl_by_seg.get(seg_idx, 0)
        )
        if off_ms != 0:
            off_f = round((off_ms / 1000.0) * fps)
            lo = a_cuts[seg_idx - 1] + 1
            hi = v_cuts[seg_idx + 1] - 1
            if lo < hi:
                a_cuts[seg_idx] = max(lo, min(hi, v_cuts[seg_idx] + off_f))
    return [(a_cuts[i], a_cuts[i + 1]) for i in range(n_seg)]


def _build_capcut_documents(model: _ClipNLEModel) -> tuple[dict[str, Any], dict[str, Any]]:
    draft_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:capcut:{model.clip_id}")).upper()
    vid_mat_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:vid:{model.clip_id}")).upper()
    total_us = model.duration_ms * 1_000
    jl_map = dict(model.jl_cut_offsets_by_seg)

    lut_eff_id: str | None = None
    effect_materials: list[dict[str, Any]] = []
    if model.lut_path is not None:
        lut_eff_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:lut:{model.clip_id}")).upper()
        effect_materials.append(
            {
                "id": lut_eff_id,
                "type": "lut",
                "name": model.lut_path.name,
                "path": str(model.lut_path),
                "value": 1.0,
            }
        )

    video_segments: list[dict[str, Any]] = []
    for idx, (seg_s, seg_e) in enumerate(model.segments_ms):
        s_us = seg_s * 1_000
        dur_us = (seg_e - seg_s) * 1_000
        seg_doc: dict[str, Any] = {
            "id": str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:vseg:{model.clip_id}:{idx}")
            ).upper(),
            "material_id": vid_mat_id,
            "source_timerange": {"start": s_us, "duration": dur_us},
            "target_timerange": {"start": s_us, "duration": dur_us},
            "speed": 1.0,
            "volume": 0.0 if jl_map else 1.0,
            "visible": True,
            "render_index": 0,
        }
        seg_punches = [p for p in model.camera_punches if p.start_ms < seg_e and p.end_ms > seg_s]
        if seg_punches:
            kf_by_time: dict[int, float] = {}
            for punch in seg_punches:
                clip_s, clip_e, sc0, sc1 = _clipped_punch_endpoints(punch, seg_s, seg_e)
                rel_s_us = max(0, clip_s - seg_s) * 1_000
                rel_e_us = min(seg_e - seg_s, clip_e - seg_s) * 1_000
                if rel_s_us == rel_e_us:
                    kf_by_time[rel_s_us] = sc1
                else:
                    kf_by_time[rel_s_us] = sc0
                    kf_by_time[rel_e_us] = sc1
            kf_x: list[dict[str, Any]] = []
            kf_y: list[dict[str, Any]] = []
            for kf_idx, (t_us, val) in enumerate(sorted(kf_by_time.items())):
                kf_x.append(
                    {
                        "id": str(
                            uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                f"hawedit:kfx:{model.clip_id}:{idx}:{kf_idx}:{t_us}",
                            )
                        ).upper(),
                        "time_offset": t_us,
                        "values": [round(val, 4)],
                    }
                )
                kf_y.append(
                    {
                        "id": str(
                            uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                f"hawedit:kfy:{model.clip_id}:{idx}:{kf_idx}:{t_us}",
                            )
                        ).upper(),
                        "time_offset": t_us,
                        "values": [round(val, 4)],
                    }
                )
            seg_doc["common_keyframes"] = [
                {"property_type": "KFTypeScaleX", "keyframe_list": kf_x},
                {"property_type": "KFTypeScaleY", "keyframe_list": kf_y},
            ]
        if lut_eff_id is not None:
            seg_doc["extra_material_refs"] = [lut_eff_id]
        video_segments.append(seg_doc)

    text_materials: list[dict[str, Any]] = []
    text_segments: list[dict[str, Any]] = []
    for cue in model.cues:
        t_mat_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:tmat:{model.clip_id}:{cue.index}")
        ).upper()
        t_seg_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:tseg:{model.clip_id}:{cue.index}")
        ).upper()
        cue_start_us = cue.start_ms * 1_000
        cue_dur_us = max(1_000, (cue.end_ms - cue.start_ms) * 1_000)
        cue_text = _strip_surrogates(cue.text)
        styled_content = json.dumps(
            {
                "text": cue_text,
                "styles": [
                    {
                        "fill": {"content": {"solid": {"color": [1.0, 1.0, 1.0]}}},
                        "font": {"id": "", "path": "Vazirmatn"},
                        "size": 9.0,
                        "range": [0, len(cue_text)],
                    }
                ],
            },
            ensure_ascii=False,
        )
        text_materials.append(
            {
                "id": t_mat_id,
                "type": "subtitle",
                "content": styled_content,
                "font_title": "Vazirmatn",
                "alignment": 1,
                "text_color": "#FFFFFF",
                "background_alpha": 0.75,
                "background_color": "#0B0B0F",
                "is_rtl": True,
            }
        )
        text_segments.append(
            {
                "id": t_seg_id,
                "material_id": t_mat_id,
                "target_timerange": {"start": cue_start_us, "duration": cue_dur_us},
                "clip": {"transform": {"x": 0.0, "y": -0.45}},
                "visible": True,
                "render_index": 14000,
            }
        )

    audio_materials: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = [
        {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:vtrk:{model.clip_id}")).upper(),
            "type": "video",
            "attribute": 0,
            "flag": 0,
            "segments": video_segments,
        },
        {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:ttrk:{model.clip_id}")).upper(),
            "type": "text",
            "attribute": 0,
            "flag": 0,
            "segments": text_segments,
        },
    ]
    if jl_map:
        aud_mat_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:aud:{model.clip_id}")).upper()
        audio_materials.append(
            {
                "id": aud_mat_id,
                "type": "extract_music",
                "name": model.media_path.name,
                "path": str(model.media_path),
                "duration": total_us,
            }
        )
        a_bounds = _compute_audio_ms_bounds(model.segments_ms, jl_map, model.duration_ms)
        audio_segments: list[dict[str, Any]] = []
        for idx, (a_s, a_e) in enumerate(a_bounds):
            a_s_us = a_s * 1_000
            a_dur_us = max(1_000, (a_e - a_s) * 1_000)
            audio_segments.append(
                {
                    "id": str(
                        uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:aseg:{model.clip_id}:{idx}")
                    ).upper(),
                    "material_id": aud_mat_id,
                    "source_timerange": {"start": a_s_us, "duration": a_dur_us},
                    "target_timerange": {"start": a_s_us, "duration": a_dur_us},
                    "speed": 1.0,
                    "volume": 1.0,
                    "jl_cut_offset_ms": jl_map.get(idx, 0),
                }
            )
        tracks.append(
            {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"hawedit:atrk:{model.clip_id}")).upper(),
                "type": "audio",
                "attribute": 0,
                "flag": 0,
                "segments": audio_segments,
            }
        )

    materials: dict[str, Any] = {
        "videos": [
            {
                "id": vid_mat_id,
                "type": "video",
                "material_name": model.media_path.name,
                "path": str(model.media_path),
                "width": model.width,
                "height": model.height,
                "duration": total_us,
            }
        ],
        "audios": audio_materials,
        "texts": text_materials,
    }
    if effect_materials:
        materials["effects"] = effect_materials

    extra_info: dict[str, Any] = {
        "generator": "HawEdit",
        "schema": "hawedit_capcut_v1",
        "clip_id": model.clip_id,
        "language": "ckb",
    }
    if model.camera_punches:
        extra_info["camera_punches"] = [
            {
                "start_ms": p.start_ms,
                "end_ms": p.end_ms,
                "scale_start": p.scale_start,
                "scale_end": p.scale_end,
                "kind": p.kind,
            }
            for p in model.camera_punches
        ]
    if jl_map:
        extra_info["jl_cut_offsets_ms"] = [
            {"segment_index": seg_i, "offset_ms": off} for seg_i, off in sorted(jl_map.items())
        ]
    if model.lut_path is not None:
        extra_info["lut_path"] = str(model.lut_path)

    draft_content: dict[str, Any] = {
        "id": draft_id,
        "version": 360000,
        "name": model.hook_title_ckb,
        "fps": round(model.fps, 3),
        "duration": total_us,
        "canvas_config": {
            "width": model.width,
            "height": model.height,
            "ratio": f"{model.width}:{model.height}",
        },
        "materials": materials,
        "tracks": tracks,
        "extra_info": extra_info,
    }
    draft_meta: dict[str, Any] = {
        "draft_id": draft_id,
        "draft_name": f"HawEdit - {model.hook_title_ckb}",
        "tm_duration": total_us,
        "draft_materials": [],
        "draft_removable_storage_device": "",
    }
    return draft_content, draft_meta


def _quantize_segments_to_frames(
    segments_ms: Sequence[tuple[int, int]],
    duration_ms: int,
    tb: int | float,
) -> tuple[int, tuple[tuple[int, int, int, int], ...]]:
    """Quantize millisecond segments onto contiguous integer frames with zero gaps or overlaps."""
    total_frames = max(1, _ms_to_frames(duration_ms, float(tb)))
    out: list[tuple[int, int, int, int]] = []
    prev_e_ms: int | None = None
    prev_f_out = 0
    for idx, (seg_s, seg_e) in enumerate(segments_ms):
        is_last = idx == len(segments_ms) - 1
        if prev_e_ms is not None and seg_s == prev_e_ms:
            f_in = prev_f_out
        else:
            f_in = max(prev_f_out, _ms_to_frames(seg_s, float(tb)))
        if is_last and seg_e >= duration_ms:
            f_out = max(f_in + 1, total_frames)
        else:
            f_out = _ms_to_frames(seg_e, float(tb))
        if f_out <= f_in:
            if out and prev_e_ms == seg_s:
                ps, _pe, pfi, pfo = out[-1]
                out[-1] = (ps, seg_e, pfi, pfo)
                prev_e_ms = seg_e
                continue
            f_out = f_in + 1
        out.append((seg_s, seg_e, f_in, f_out))
        prev_e_ms = seg_e
        prev_f_out = f_out
    if not out:
        out.append((0, max(1, duration_ms), 0, total_frames))
    final_total = max(total_frames, out[-1][3])
    return final_total, tuple(out)


def _build_fcp7_xml(model: _ClipNLEModel) -> str:
    tb = max(1, round(model.fps))
    is_ntsc = (
        abs(model.fps - 29.97) < 0.05
        or abs(model.fps - 23.976) < 0.05
        or abs(model.fps - 59.94) < 0.05
    )
    ntsc_str = "TRUE" if is_ntsc else "FALSE"
    total_frames, q_segments = _quantize_segments_to_frames(
        model.segments_ms, model.duration_ms, tb
    )
    safe_clip_id = _xml_safe(model.clip_id)
    file_id = f"file-{safe_clip_id}"
    media_url = _file_uri(model.media_path, fcp7_localhost=True)

    root = ET.Element("xmeml", {"version": "5"})
    safe_hook = _xml_safe(model.hook_title_ckb)
    safe_media_name = _xml_safe(model.media_path.name)
    seq = ET.SubElement(root, "sequence", {"id": f"seq-{safe_clip_id}"})
    ET.SubElement(seq, "name").text = safe_hook
    ET.SubElement(seq, "duration").text = str(total_frames)
    rate = ET.SubElement(seq, "rate")
    ET.SubElement(rate, "timebase").text = str(tb)
    ET.SubElement(rate, "ntsc").text = ntsc_str

    media = ET.SubElement(seq, "media")
    video = ET.SubElement(media, "video")
    vfmt = ET.SubElement(video, "format")
    vsc = ET.SubElement(vfmt, "samplecharacteristics")
    ET.SubElement(vsc, "width").text = str(model.width)
    ET.SubElement(vsc, "height").text = str(model.height)
    ET.SubElement(vsc, "pixelaspectratio").text = "square"
    v_track = ET.SubElement(video, "track")

    audio = ET.SubElement(media, "audio")
    a_track = ET.SubElement(audio, "track")
    jl_map = dict(model.jl_cut_offsets_by_seg)
    a_bounds = _compute_audio_frame_bounds(
        q_segments, jl_map, float(tb), total_frames, orig_segments_ms=model.segments_ms
    )

    for idx, (seg_s, seg_e, f_in, f_out) in enumerate(q_segments, start=1):
        v_item = ET.SubElement(v_track, "clipitem", {"id": f"vclip-{idx}"})
        ET.SubElement(v_item, "name").text = f"{safe_clip_id}_seg{idx}"
        ET.SubElement(v_item, "duration").text = str(total_frames)
        vr = ET.SubElement(v_item, "rate")
        ET.SubElement(vr, "timebase").text = str(tb)
        ET.SubElement(vr, "ntsc").text = ntsc_str
        ET.SubElement(v_item, "start").text = str(f_in)
        ET.SubElement(v_item, "end").text = str(f_out)
        ET.SubElement(v_item, "in").text = str(f_in)
        ET.SubElement(v_item, "out").text = str(f_out)
        if idx == 1:
            f_el = ET.SubElement(v_item, "file", {"id": file_id})
            ET.SubElement(f_el, "name").text = safe_media_name
            ET.SubElement(f_el, "pathurl").text = media_url
            ET.SubElement(f_el, "duration").text = str(total_frames)
            fr = ET.SubElement(f_el, "rate")
            ET.SubElement(fr, "timebase").text = str(tb)
            ET.SubElement(fr, "ntsc").text = ntsc_str
            f_media = ET.SubElement(f_el, "media")
            f_vid = ET.SubElement(f_media, "video")
            f_vsc = ET.SubElement(f_vid, "samplecharacteristics")
            ET.SubElement(f_vsc, "width").text = str(model.width)
            ET.SubElement(f_vsc, "height").text = str(model.height)
            ET.SubElement(f_vsc, "pixelaspectratio").text = "square"
            f_aud = ET.SubElement(f_media, "audio")
            f_asc = ET.SubElement(f_aud, "samplecharacteristics")
            ET.SubElement(f_asc, "depth").text = "16"
            ET.SubElement(f_asc, "samplerate").text = "48000"
            ET.SubElement(f_aud, "channelcount").text = "2"
        else:
            ET.SubElement(v_item, "file", {"id": file_id})

        seg_punches = [p for p in model.camera_punches if p.start_ms < seg_e and p.end_ms > seg_s]
        if seg_punches:
            flt = ET.SubElement(v_item, "filter")
            eff = ET.SubElement(flt, "effect")
            ET.SubElement(eff, "name").text = "Basic Motion"
            ET.SubElement(eff, "effectid").text = "basic"
            ET.SubElement(eff, "effectcategory").text = "motion"
            ET.SubElement(eff, "effecttype").text = "motion"
            ET.SubElement(eff, "mediatype").text = "video"
            param = ET.SubElement(eff, "parameter")
            ET.SubElement(param, "parameterid").text = "scale"
            ET.SubElement(param, "name").text = "Scale"
            ET.SubElement(param, "value").text = "100"
            kf_by_frame: dict[int, float] = {}
            for punch in seg_punches:
                clip_s, clip_e, sc0, sc1 = _clipped_punch_endpoints(punch, seg_s, seg_e)
                kf_s = max(f_in, min(f_out, _ms_to_frames(clip_s, float(tb))))
                kf_e = max(kf_s, min(f_out, _ms_to_frames(clip_e, float(tb))))
                if kf_s == kf_e:
                    kf_by_frame[kf_s] = sc1 * 100.0
                else:
                    kf_by_frame[kf_s] = sc0 * 100.0
                    kf_by_frame[kf_e] = sc1 * 100.0
            for when_f, sc_val in sorted(kf_by_frame.items()):
                kf_el = ET.SubElement(param, "keyframe")
                ET.SubElement(kf_el, "when").text = str(when_f)
                ET.SubElement(kf_el, "value").text = f"{sc_val:.2f}"

        if model.lut_path is not None:
            lut_flt = ET.SubElement(v_item, "filter")
            lut_eff = ET.SubElement(lut_flt, "effect")
            ET.SubElement(lut_eff, "name").text = "Lumetri Color"
            ET.SubElement(lut_eff, "effectid").text = "AE.ADBE Lumetri"
            ET.SubElement(lut_eff, "effectcategory").text = "Color Correction"
            ET.SubElement(lut_eff, "effecttype").text = "filter"
            ET.SubElement(lut_eff, "mediatype").text = "video"
            lut_param = ET.SubElement(lut_eff, "parameter")
            ET.SubElement(lut_param, "parameterid").text = "lut_file"
            ET.SubElement(lut_param, "name").text = "Input LUT"
            ET.SubElement(lut_param, "value").text = _xml_safe(str(model.lut_path))

        af_in, af_out = a_bounds[idx - 1]
        a_item = ET.SubElement(a_track, "clipitem", {"id": f"aclip-{idx}"})
        ET.SubElement(a_item, "name").text = f"{safe_clip_id}_audio{idx}"
        ET.SubElement(a_item, "duration").text = str(total_frames)
        ar = ET.SubElement(a_item, "rate")
        ET.SubElement(ar, "timebase").text = str(tb)
        ET.SubElement(ar, "ntsc").text = ntsc_str
        ET.SubElement(a_item, "start").text = str(af_in)
        ET.SubElement(a_item, "end").text = str(af_out)
        ET.SubElement(a_item, "in").text = str(af_in)
        ET.SubElement(a_item, "out").text = str(af_out)
        ET.SubElement(a_item, "file", {"id": file_id})

    for cue in model.cues:
        m_in = _ms_to_frames(cue.start_ms, float(tb))
        if m_in >= total_frames:
            continue
        m_out = min(total_frames, max(m_in + 1, _ms_to_frames(cue.end_ms, float(tb))))
        if m_out <= m_in:
            continue
        marker = ET.SubElement(seq, "marker")
        ET.SubElement(marker, "name").text = _xml_safe(cue.text)
        ET.SubElement(marker, "comment").text = "ckb_subtitle"
        ET.SubElement(marker, "in").text = str(m_in)
        ET.SubElement(marker, "out").text = str(m_out)

    if model.lut_path is not None:
        lut_marker = ET.SubElement(seq, "marker")
        ET.SubElement(lut_marker, "name").text = _xml_safe(f"LUT: {model.lut_path.name}")
        ET.SubElement(lut_marker, "comment").text = _xml_safe(f"hawedit_lut:{model.lut_path}")
        ET.SubElement(lut_marker, "in").text = "0"
        ET.SubElement(lut_marker, "out").text = str(total_frames)

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + body + "\n"


def _build_fcpxml(model: _ClipNLEModel) -> str:
    f_num, f_den, exact_fps, rate_tag = _fcpxml_timebase(model.fps)
    total_frames, q_segments = _quantize_segments_to_frames(
        model.segments_ms, model.duration_ms, exact_fps
    )

    def _rt(frames: int) -> str:
        return f"{frames * f_num}/{f_den}s"

    total_rt = _rt(total_frames)
    safe_clip_id = _xml_safe(model.clip_id)
    safe_hook = _xml_safe(model.hook_title_ckb)
    safe_media_name = _xml_safe(model.media_path.name)
    root = ET.Element("fcpxml", {"version": "1.10"})
    res = ET.SubElement(root, "resources")
    ET.SubElement(
        res,
        "format",
        {
            "id": "r1",
            "name": f"FFVideoFormat{model.width}x{model.height}p{rate_tag}",
            "frameDuration": f"{f_num}/{f_den}s",
            "width": str(model.width),
            "height": str(model.height),
        },
    )
    asset = ET.SubElement(
        res,
        "asset",
        {
            "id": "r2",
            "name": safe_media_name,
            "start": "0s",
            "duration": total_rt,
            "hasVideo": "1",
            "hasAudio": "1",
            "format": "r1",
        },
    )
    ET.SubElement(
        asset,
        "media-rep",
        {
            "kind": "original-media",
            "src": _file_uri(model.media_path, fcp7_localhost=False),
        },
    )
    if model.lut_path is not None:
        ET.SubElement(
            res,
            "effect",
            {
                "id": "r3",
                "name": "Custom LUT",
                "uid": ".../Effects.localized/Color.localized/Custom LUT.localized/Custom LUT.moef",
            },
        )

    lib = ET.SubElement(root, "library")
    ev = ET.SubElement(lib, "event", {"name": "HawEdit"})
    proj = ET.SubElement(ev, "project", {"name": safe_hook})
    seq = ET.SubElement(
        proj,
        "sequence",
        {"format": "r1", "duration": total_rt, "tcStart": "0s", "tcFormat": "NDF"},
    )
    spine = ET.SubElement(seq, "spine")
    jl_map = dict(model.jl_cut_offsets_by_seg)
    a_bounds = _compute_audio_frame_bounds(
        q_segments, jl_map, exact_fps, total_frames, orig_segments_ms=model.segments_ms
    )
    last_idx = len(q_segments)
    for idx, (seg_s, seg_e, f_in, f_out) in enumerate(q_segments, start=1):
        clip_attrs: dict[str, str] = {
            "ref": "r2",
            "name": f"{safe_clip_id}_seg{idx}",
            "offset": _rt(f_in),
            "start": _rt(f_in),
            "duration": _rt(f_out - f_in),
            "format": "r1",
        }
        af_in, af_out = a_bounds[idx - 1]
        if af_in != f_in or af_out != f_out:
            clip_attrs["audioStart"] = _rt(af_in)
            clip_attrs["audioDuration"] = _rt(max(1, af_out - af_in))
        clip_el = ET.SubElement(spine, "asset-clip", clip_attrs)

        seg_punches = [p for p in model.camera_punches if p.start_ms < seg_e and p.end_ms > seg_s]
        if seg_punches:
            adj = ET.SubElement(clip_el, "adjust-transform")
            scale_param = ET.SubElement(adj, "param", {"name": "scale", "value": "1 1"})
            kf_anim = ET.SubElement(scale_param, "keyframeAnimation")
            kf_by_frame: dict[int, float] = {}
            for punch in seg_punches:
                clip_s, clip_e, sc0, sc1 = _clipped_punch_endpoints(punch, seg_s, seg_e)
                kf_s = max(f_in, min(f_out, _ms_to_frames(clip_s, exact_fps)))
                kf_e = max(kf_s, min(f_out, _ms_to_frames(clip_e, exact_fps)))
                if kf_s == kf_e:
                    kf_by_frame[kf_s] = sc1
                else:
                    kf_by_frame[kf_s] = sc0
                    kf_by_frame[kf_e] = sc1
            for when_f, sc_val in sorted(kf_by_frame.items()):
                ET.SubElement(
                    kf_anim,
                    "keyframe",
                    {
                        "time": _rt(when_f),
                        "value": f"{sc_val:.4f} {sc_val:.4f}",
                    },
                )

        if model.lut_path is not None:
            fv = ET.SubElement(clip_el, "filter-video", {"ref": "r3", "name": "Custom LUT"})
            ET.SubElement(
                fv,
                "param",
                {"name": "LUTPath", "value": _xml_safe(str(model.lut_path))},
            )
            if idx == 1:
                ET.SubElement(
                    clip_el,
                    "marker",
                    {
                        "start": _rt(f_in),
                        "duration": _rt(max(1, f_out - f_in)),
                        "value": _xml_safe(f"LUT: {model.lut_path.name}"),
                    },
                )

        for cue in model.cues:
            in_seg = (
                seg_s <= cue.start_ms <= seg_e if idx == last_idx else seg_s <= cue.start_ms < seg_e
            )
            if in_seg:
                c_in = max(f_in, min(f_out - 1, _ms_to_frames(cue.start_ms, exact_fps)))
                c_end = max(c_in + 1, _ms_to_frames(cue.end_ms, exact_fps))
                c_dur = max(1, min(f_out - c_in, c_end - c_in))
                ET.SubElement(
                    clip_el,
                    "marker",
                    {
                        "start": _rt(c_in),
                        "duration": _rt(c_dur),
                        "value": _xml_safe(cue.text),
                    },
                )

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + body + "\n"


def export_nle_project(
    clip_target: Path,
    *,
    fmt: NLEFormat,
    out_dir: Path | None = None,
    write_capcut_draft: bool = False,
    capcut_drafts_root: Path | None = None,
    camera_punches: Sequence[Any] = (),
    jl_cut_offsets_ms: Sequence[Any] = (),
    lut_path: Path | str | None = None,
) -> NLEExportResult:
    """Export one finished V8 clip to a native CapCut, Premiere (FCP7 XML), or FCPXML project."""
    if fmt not in _VALID_NLE_FORMATS:
        raise NLEExportError(f"Unsupported NLE export format: {fmt!r}")

    base_model = _load_clip_nle_model(clip_target)
    norm_punches = (
        _normalize_camera_punches(camera_punches, base_model.duration_ms)
        if camera_punches
        else base_model.camera_punches
    )
    seam_base_segments = (
        base_model.base_segments_ms if base_model.base_segments_ms else base_model.segments_ms
    )
    effective_segments = (
        _split_segments_for_jl_offsets(
            seam_base_segments, jl_cut_offsets_ms, base_model.duration_ms
        )
        if jl_cut_offsets_ms
        else base_model.segments_ms
    )
    norm_jl = (
        _normalize_jl_cut_offsets(jl_cut_offsets_ms, effective_segments)
        if jl_cut_offsets_ms
        else base_model.jl_cut_offsets_by_seg
    )
    norm_lut = _normalize_lut_path(lut_path) if lut_path is not None else base_model.lut_path
    model = _ClipNLEModel(
        clip_id=base_model.clip_id,
        media_path=base_model.media_path,
        duration_ms=base_model.duration_ms,
        fps=base_model.fps,
        width=base_model.width,
        height=base_model.height,
        hook_title_ckb=base_model.hook_title_ckb,
        segments_ms=effective_segments,
        cues=base_model.cues,
        camera_punches=norm_punches,
        jl_cut_offsets_by_seg=norm_jl,
        lut_path=norm_lut,
    )
    dest_dir = out_dir if out_dir is not None else clip_target.parent
    dest_dir.mkdir(parents=True, exist_ok=True)

    if fmt == "capcut":
        draft_content, draft_meta = _build_capcut_documents(model)
        content_txt = (
            _strip_surrogates(json.dumps(draft_content, ensure_ascii=False, indent=2)) + "\n"
        )
        meta_txt = _strip_surrogates(json.dumps(draft_meta, ensure_ascii=False, indent=2)) + "\n"
        target_zip = dest_dir / f"{model.clip_id}.capcut.zip"
        with tempfile.NamedTemporaryFile(dir=dest_dir, suffix=".zip", delete=False) as tmp:
            staged = Path(tmp.name)
        try:
            with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("draft_content.json", content_txt.encode("utf-8"))
                zf.writestr("draft_meta_info.json", meta_txt.encode("utf-8"))
            replace_atomic(staged, target_zip)
        finally:
            staged.unlink(missing_ok=True)

        draft_dir: Path | None = None
        if write_capcut_draft:
            root = (
                capcut_drafts_root
                if capcut_drafts_root is not None
                else detect_local_capcut_drafts_root()
            )
            if root is None or not root.is_dir():
                raise NLEExportError(
                    "CapCut drafts directory not found; pass --capcut-drafts-root explicitly"
                )
            _reject_symlink_or_reparse(root, "CapCut drafts root")
            safe_id = _SAFE_NAME_RE.sub("_", model.clip_id).strip("_")[:48] or "clip"
            digest = hashlib.sha256(model.clip_id.encode("utf-8")).hexdigest()[:8]
            root_resolved = root.resolve()
            candidate_raw = root_resolved / f"HawEdit_{safe_id}_{digest}"
            _reject_symlink_or_reparse(candidate_raw, "CapCut draft directory")
            candidate_dir = candidate_raw.resolve()
            if not candidate_dir.is_relative_to(root_resolved):
                raise NLEExportError(f"Refusing CapCut draft path outside root: {candidate_dir}")
            candidate_dir.mkdir(parents=True, exist_ok=True)
            _reject_symlink_or_reparse(candidate_dir, "CapCut draft directory")
            _reject_symlink_or_reparse(
                candidate_dir / "draft_content.json", "CapCut draft_content.json"
            )
            _reject_symlink_or_reparse(
                candidate_dir / "draft_meta_info.json", "CapCut draft_meta_info.json"
            )
            draft_meta["draft_fold_path"] = str(candidate_dir)
            draft_meta["draft_root_path"] = str(root_resolved)
            write_text_atomic(candidate_dir / "draft_content.json", content_txt)
            write_text_atomic(
                candidate_dir / "draft_meta_info.json",
                _strip_surrogates(json.dumps(draft_meta, ensure_ascii=False, indent=2)) + "\n",
            )
            draft_dir = candidate_dir

        return NLEExportResult(
            clip_id=model.clip_id,
            fmt="capcut",
            output_path=target_zip,
            segment_count=len(model.segments_ms),
            subtitle_cue_count=len(model.cues),
            capcut_draft_dir=draft_dir,
        )

    if fmt == "premiere":
        xml_text = _build_fcp7_xml(model)
        out_path = dest_dir / f"{model.clip_id}.premiere.xml"
        write_text_atomic(out_path, xml_text)
        return NLEExportResult(
            clip_id=model.clip_id,
            fmt="premiere",
            output_path=out_path,
            segment_count=len(model.segments_ms),
            subtitle_cue_count=len(model.cues),
        )

    fcpxml_text = _build_fcpxml(model)
    out_path = dest_dir / f"{model.clip_id}.fcpxml"
    write_text_atomic(out_path, fcpxml_text)
    return NLEExportResult(
        clip_id=model.clip_id,
        fmt="fcpxml",
        output_path=out_path,
        segment_count=len(model.segments_ms),
        subtitle_cue_count=len(model.cues),
    )


def export_all_nle_projects(
    clip_target: Path,
    *,
    out_dir: Path | None = None,
    write_capcut_draft: bool = False,
    capcut_drafts_root: Path | None = None,
    camera_punches: Sequence[Any] = (),
    jl_cut_offsets_ms: Sequence[Any] = (),
    lut_path: Path | str | None = None,
) -> tuple[NLEExportResult, ...]:
    """Export CapCut, Premiere FCP7 XML, and Final Cut Pro FCPXML 1.10 in one call."""
    return (
        export_nle_project(
            clip_target,
            fmt="capcut",
            out_dir=out_dir,
            write_capcut_draft=write_capcut_draft,
            capcut_drafts_root=capcut_drafts_root,
            camera_punches=camera_punches,
            jl_cut_offsets_ms=jl_cut_offsets_ms,
            lut_path=lut_path,
        ),
        export_nle_project(
            clip_target,
            fmt="premiere",
            out_dir=out_dir,
            camera_punches=camera_punches,
            jl_cut_offsets_ms=jl_cut_offsets_ms,
            lut_path=lut_path,
        ),
        export_nle_project(
            clip_target,
            fmt="fcpxml",
            out_dir=out_dir,
            camera_punches=camera_punches,
            jl_cut_offsets_ms=jl_cut_offsets_ms,
            lut_path=lut_path,
        ),
    )
