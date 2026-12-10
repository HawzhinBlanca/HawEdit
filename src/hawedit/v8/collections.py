"""Thematic Series & Collection Builder for multi-clip HawEdit podcast episodes (D-417).

Clusters compiled Kurdish (Sorani/ckb) V8 reels across one or more episode directories by shared
topic stems into numbered multi-part series (``بەشی ١/٣``, ``بەشی ٢/٣``, ...), generates unified
series posting plans, and optionally stitches a seamless mid-form compilation MP4 via FFmpeg.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from hawedit.atomic_fs import replace_atomic, write_text_atomic
from hawedit.captions import find_ffmpeg

__all__ = [
    "CollectionClipRef",
    "CollectionError",
    "CollectionManifest",
    "ThematicCollection",
    "build_thematic_collections",
    "stitch_collection_compilation",
]

_EDGE_PUNCT: Final[str] = ".,،!؟?؛;:\"'«»()[]{}-—–…\u200c\u200d\u200e\u200f"
_KURDISH_NORM_TRANS: Final = str.maketrans(
    {"ي": "ی", "ى": "ی", "ك": "ک", "ھ": "ه", "ة": "ە", "ۀ": "ە"}
)
_SORANI_DIGIT_TRANS: Final = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
_CKB_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "لە",
        "بە",
        "بۆ",
        "کە",
        "و",
        "ئەم",
        "ئەو",
        "ئەمە",
        "ئەوە",
        "ئەوان",
        "من",
        "تۆ",
        "ئێمە",
        "ئێوە",
        "زۆر",
        "کەم",
        "هەموو",
        "هەر",
        "چونکە",
        "بەڵام",
        "ئەگەر",
        "یان",
        "یا",
        "یانی",
        "یەعنی",
        "باشە",
        "ئێستا",
        "بوو",
        "بووە",
        "دەبێت",
        "ئەبێت",
        "نییە",
        "هەیە",
        "دەکات",
        "ئەکات",
        "دەڵێت",
        "ئەڵێت",
        "لەسەر",
        "لەناو",
        "لەگەڵ",
        "بۆچی",
        "چۆن",
        "چییە",
        "کێ",
        "شت",
        "شتی",
        "شتێک",
        "شتێکی",
        "کار",
        "ئیش",
        "وەکو",
        "وەک",
    }
)
_CKB_SUFFIXES: Final[tuple[str, ...]] = (
    "ەکانیان",
    "ەکانمان",
    "ەکانی",
    "ەکان",
    "ەکەی",
    "ەکەم",
    "ەکە",
    "ێکی",
    "ێک",
    "یش",
    "دا",
    "ەوە",
    "ان",
    "ی",
)


class CollectionError(RuntimeError):
    """Raised when thematic collection building or stitching fails (strict fail-stop)."""


@dataclass(frozen=True, slots=True)
class CollectionClipRef:
    """One compiled V8 clip indexed for thematic series clustering."""

    clip_id: str
    clip_dir: Path
    mp4_path: Path
    hook_title_ckb: str
    duration_ms: int
    stems: frozenset[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "mp4_path": str(self.mp4_path),
            "hook_title_ckb": self.hook_title_ckb,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class ThematicCollection:
    """A cohesive multi-part series of related Kurdish reels."""

    collection_id: str
    title_ckb: str
    shared_terms: tuple[str, ...]
    clips: tuple[CollectionClipRef, ...]
    series_labels_ckb: tuple[str, ...]
    hashtags: tuple[str, ...]
    total_duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "collection_id": self.collection_id,
            "title_ckb": self.title_ckb,
            "shared_terms": list(self.shared_terms),
            "total_duration_ms": self.total_duration_ms,
            "hashtags": list(self.hashtags),
            "parts": [
                {
                    **clip.to_dict(),
                    "part_index": idx + 1,
                    "series_label_ckb": label,
                }
                for idx, (clip, label) in enumerate(
                    zip(self.clips, self.series_labels_ckb, strict=True)
                )
            ],
        }


@dataclass(frozen=True, slots=True)
class CollectionManifest:
    """All discovered thematic series plus unclustered standalone clips."""

    collections: tuple[ThematicCollection, ...]
    standalone_clip_ids: tuple[str, ...]
    total_clips: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "hawedit_collections_v1",
            "total_clips": self.total_clips,
            "collection_count": len(self.collections),
            "collections": [c.to_dict() for c in self.collections],
            "standalone_clip_ids": list(self.standalone_clip_ids),
        }


def _ckb_stem(raw_token: str) -> str:
    # Normalize Sorani heh+ZWNJ (ه\u200c) -> ە BEFORE stripping edge ZWNJ/punctuation.
    tok = (
        raw_token.strip()
        .replace("ه\u200c", "ە")
        .replace("ھ\u200c", "ە")
        .translate(_KURDISH_NORM_TRANS)
        .strip(_EDGE_PUNCT)
        .lower()
    )
    if len(tok) < 3 or tok in _CKB_STOPWORDS or tok.isdigit():
        return ""
    for suf in _CKB_SUFFIXES:
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            tok = tok[: -len(suf)]
            break
    if len(tok) < 3 or tok in _CKB_STOPWORDS:
        return ""
    return tok


def _discover_clip_refs(clip_dirs: Sequence[Path]) -> list[CollectionClipRef]:
    refs: list[CollectionClipRef] = []
    seen_paths: set[Path] = set()
    used_ids: set[str] = set()
    for root in clip_dirs:
        if not root.is_dir():
            raise CollectionError(f"Clip directory does not exist: {root}")
        for words_path in sorted(root.rglob("*.words.json")):
            rel_parts = words_path.relative_to(root).parts[:-1]
            if any(part == "quarantine" or part.startswith(".") for part in rel_parts):
                continue
            resolved_words = words_path.resolve()
            if resolved_words in seen_paths:
                continue
            raw_clip_id = words_path.name[: -len(".words.json")]
            if not raw_clip_id:
                continue
            mp4_path = words_path.parent / f"{raw_clip_id}.v8.mp4"
            if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
                continue
            try:
                wdoc = json.loads(words_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(wdoc, dict) or not isinstance(wdoc.get("words"), list):
                continue

            clip_id = raw_clip_id
            if clip_id in used_ids:
                candidate_id = f"{words_path.parent.name}/{raw_clip_id}"
                suffix_n = 2
                while candidate_id in used_ids:
                    candidate_id = f"{words_path.parent.name}/{raw_clip_id}#{suffix_n}"
                    suffix_n += 1
                clip_id = candidate_id

            hook_title = clip_id
            dir_path = words_path.parent / f"{raw_clip_id}.director.json"
            if dir_path.is_file():
                try:
                    ddoc = json.loads(dir_path.read_text(encoding="utf-8"))
                    if isinstance(ddoc, dict) and isinstance(ddoc.get("hook_title_ckb"), str):
                        stripped = ddoc["hook_title_ckb"].strip()
                        if stripped:
                            hook_title = stripped
                except (OSError, ValueError):
                    pass

            stems: set[str] = set()
            for tok in re.split(r"\s+", hook_title):
                st = _ckb_stem(tok)
                if st:
                    stems.add(st)
            for item in wdoc["words"]:
                if isinstance(item, dict) and isinstance(item.get("w"), str):
                    st = _ckb_stem(item["w"])
                    if st:
                        stems.add(st)

            raw_dur = wdoc.get("duration_ms", 0)
            dur_ms = (
                int(raw_dur) if isinstance(raw_dur, int) and not isinstance(raw_dur, bool) else 0
            )
            seen_paths.add(resolved_words)
            used_ids.add(clip_id)
            refs.append(
                CollectionClipRef(
                    clip_id=clip_id,
                    clip_dir=words_path.parent,
                    mp4_path=mp4_path,
                    hook_title_ckb=hook_title,
                    duration_ms=max(0, dur_ms),
                    stems=frozenset(stems),
                )
            )
    return refs


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _sorani_part_label(part_num: int, total_parts: int) -> str:
    p = str(part_num).translate(_SORANI_DIGIT_TRANS)
    t = str(total_parts).translate(_SORANI_DIGIT_TRANS)
    return f"بەشی {p}/{t}"


def build_thematic_collections(
    clip_dirs: Sequence[Path],
    *,
    out_path: Path | None = None,
    min_cluster_size: int = 2,
    similarity_threshold: float = 0.16,
) -> CollectionManifest:
    """Cluster rendered V8 reels across ``clip_dirs`` into cohesive Kurdish multi-part series."""
    if not clip_dirs:
        raise CollectionError("build_thematic_collections requires at least one clip directory")
    if isinstance(min_cluster_size, bool) or min_cluster_size < 2:
        raise CollectionError(f"min_cluster_size must be >= 2, got {min_cluster_size!r}")
    if (
        isinstance(similarity_threshold, bool)
        or not math.isfinite(similarity_threshold)
        or not 0.0 <= similarity_threshold <= 1.0
    ):
        raise CollectionError(
            f"similarity_threshold must be finite in [0.0, 1.0], got {similarity_threshold!r}"
        )

    refs = _discover_clip_refs(clip_dirs)
    clusters: list[list[CollectionClipRef]] = []
    for ref in refs:
        best_idx = -1
        best_sim = similarity_threshold
        for ci, members in enumerate(clusters):
            # Average linkage over cluster members prevents chain-drift across unrelated topics.
            sims = [_jaccard(ref.stems, m.stems) for m in members]
            avg_sim = sum(sims) / len(sims)
            if avg_sim >= best_sim:
                best_sim = avg_sim
                best_idx = ci
        if best_idx >= 0:
            clusters[best_idx].append(ref)
        else:
            clusters.append([ref])

    collections: list[ThematicCollection] = []
    standalone: list[str] = []
    for members in clusters:
        if len(members) < min_cluster_size:
            standalone.extend(m.clip_id for m in members)
            continue
        term_counts: Counter[str] = Counter()
        for m in members:
            for st in m.stems:
                term_counts[st] += 1
        shared = tuple(term for term, cnt in term_counts.most_common(6) if cnt >= 2) or tuple(
            term for term, _ in term_counts.most_common(3)
        )
        col_idx = len(collections) + 1
        title_topic = " · ".join(shared[:2]) if shared else members[0].hook_title_ckb
        labels = tuple(_sorani_part_label(i + 1, len(members)) for i in range(len(members)))
        hashtags = tuple(
            dict.fromkeys([*(f"#{t}" for t in shared[:4]), "#کوردی", "#پۆدکاست", "#ڕیلز"])
        )
        collections.append(
            ThematicCollection(
                collection_id=f"series-{col_idx:02d}",
                title_ckb=f"زنجیرە: {title_topic}",
                shared_terms=shared,
                clips=tuple(members),
                series_labels_ckb=labels,
                hashtags=hashtags,
                total_duration_ms=sum(m.duration_ms for m in members),
            )
        )

    manifest = CollectionManifest(
        collections=tuple(collections),
        standalone_clip_ids=tuple(standalone),
        total_clips=len(refs),
    )
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            out_path,
            json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n",
        )
    return manifest


def _probe_collection_fps(clips: Sequence[CollectionClipRef]) -> float:
    """Resolve native target FPS from clip metadata or video header (defaults to 25.0)."""
    for clip in clips:
        stem = clip.mp4_path.name.removesuffix(".v8.mp4")
        words_p = clip.clip_dir / f"{stem}.words.json"
        if words_p.is_file():
            try:
                wdoc = json.loads(words_p.read_text(encoding="utf-8"))
                raw_fps = wdoc.get("fps") if isinstance(wdoc, dict) else None
                if (
                    isinstance(raw_fps, int | float)
                    and not isinstance(raw_fps, bool)
                    and math.isfinite(float(raw_fps))
                    and 1.0 < float(raw_fps) <= 240.0
                ):
                    return float(raw_fps)
            except (OSError, ValueError):
                pass
        try:
            import cv2
        except ImportError:
            continue
        cap = cv2.VideoCapture(str(clip.mp4_path))
        try:
            if not cap.isOpened():
                continue
            probed = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        except (cv2.error, OSError, TypeError, ValueError):
            continue
        finally:
            cap.release()
        if math.isfinite(probed) and 1.0 < probed <= 240.0:
            return probed
    return 25.0


def stitch_collection_compilation(
    collection: ThematicCollection,
    out_mp4: Path,
    *,
    ffmpeg: Path | None = None,
) -> Path:
    """Stitch a multi-part :class:`ThematicCollection` into one seamless 1080x1920 compilation."""
    if len(collection.clips) < 2:
        raise CollectionError(f"Collection {collection.collection_id} needs >= 2 clips to stitch")
    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise CollectionError("No ffmpeg binary available for collection compilation stitch")
    for clip in collection.clips:
        if not clip.mp4_path.is_file() or clip.mp4_path.stat().st_size == 0:
            raise CollectionError(f"Missing clip MP4 for collection stitch: {clip.mp4_path}")

    target_fps = _probe_collection_fps(collection.clips)
    fps_expr = f"{target_fps:.6g}"
    cmd: list[str] = [str(binary), "-hide_banner", "-loglevel", "error", "-y"]
    filter_parts: list[str] = []
    concat_in: list[str] = []
    for idx, clip in enumerate(collection.clips):
        cmd.extend(["-i", str(clip.mp4_path)])
        filter_parts.append(
            f"[{idx}:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
            f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1,"
            f"fps={fps_expr},setpts=PTS-STARTPTS[v{idx}]"
        )
        filter_parts.append(
            f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a{idx}]"
        )
        concat_in.append(f"[v{idx}][a{idx}]")

    n = len(collection.clips)
    fc = ";".join(filter_parts) + f";{''.join(concat_in)}concat=n={n}:v=1:a=1[vout][aout]"
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out_mp4.parent, suffix=".mp4", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        cmd.extend(
            [
                "-filter_complex",
                fc,
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(staged),
            ]
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=max(120.0, n * 60.0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CollectionError(
                f"FFmpeg compilation stitch failed to invoke for {collection.collection_id}: {exc}"
            ) from exc
        if proc.returncode != 0 or not staged.is_file() or staged.stat().st_size == 0:
            raise CollectionError(
                f"FFmpeg compilation stitch failed for {collection.collection_id}: "
                f"{proc.stderr.strip()[:400]}"
            )
        replace_atomic(staged, out_mp4)
        return out_mp4
    finally:
        staged.unlink(missing_ok=True)
