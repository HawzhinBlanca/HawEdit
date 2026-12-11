"""HawEdit V10.2 Component 3: Content-Aware B-Roll Retrieval, Semantic Verification & Generation.

Provides commercial-safe, provenance-signed B-roll resolution with strict relevance gating:
1. Local content-addressable cache (``broll_cache/``) writing valid ``.provenance.json`` sidecars
   for ``hawedit.render.assert_asset_provenance``.
2. Provider 1: Local commercial studio B-roll folder (``--broll-dir``).
3. Provider 2: Free commercial stock APIs (Pexels, Pixabay, Wikimedia Commons CC0/PD/CC-BY only;
   NonCommercial licences are strictly rejected per DECISIONS.md).
4. Semantic Verification Gate (``verify_broll_relevance``): computes cosine similarity between
   candidate image/middle-frame and ``query_en`` via ``gemini-embedding-2`` (multimodal text+image
   vector space) and hard-rejects candidates below ``0.26``.
5. Provider 3: Bespoke editorial still fallback via ``gemini-nano-banana-2.1`` (<= 2 per reel,
   animated via subtle Ken Burns zoom in FFmpeg).
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from hawedit.atomic_fs import (
    exclusive_file_lock,
    replace_atomic,
    sha256_file,
    write_bytes_atomic,
    write_text_atomic,
)
from hawedit.captions import find_ffmpeg
from hawedit.credentials import GEMINI_API_KEY, PEXELS_API_KEY, PIXABAY_API_KEY, read_credential
from hawedit.gemini import API_ROOT
from hawedit.http_transport import (
    open_without_redirects,
    validate_local_endpoint_url,
    validate_model_id,
)
from hawedit.ingest import IngestError, probe_duration_ms
from hawedit.render import BRollItem
from hawedit.transcripts import Word
from hawedit.v8.ckb_lexicon import CKB_INSIGHT_ANCHORS, CKB_WEAK_EDGE_WORDS
from hawedit.v8.director import (
    DEFAULT_OMNI_URL,
    OMNI_MODEL_ENV,
    OMNI_URL_ENV,
    _openai_strict_schema,
    _strip_json_wrappers,
)
from hawedit.v8.editorial_polish import has_unclosed_sorani_ezafe
from hawedit.v8.schema import VisualInterrupt
from hawedit.v8.story_editor import VisualCue

__all__ = [
    "DEFAULT_BROLL_CACHE_DIR",
    "DEFAULT_BROLL_MIN_SIMILARITY",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_IMAGE_GEN_MODEL",
    "DEFAULT_LOCAL_VISION_MIN_SCORE",
    "BRollAsset",
    "BRollError",
    "broll_asset_id",
    "cosine_similarity",
    "extract_english_stat_interrupts",
    "extract_kurdish_insight_callouts",
    "extract_kurdish_stat_interrupts",
    "extract_studio_visual_mood",
    "generate_bespoke_broll_image",
    "resolve_visual_cues_to_broll",
    "scan_local_broll_vault",
    "search_local_broll",
    "search_pexels_broll",
    "search_pixabay_broll",
    "search_wikimedia_broll",
    "verify_broll_relevance",
    "verify_broll_relevance_local",
    "write_asset_provenance",
]

DEFAULT_EMBEDDING_MODEL: Final[str] = "gemini-embedding-2"
DEFAULT_IMAGE_GEN_MODEL: Final[str] = "gemini-nano-banana-2.1"
DEFAULT_BROLL_MIN_SIMILARITY: Final[float] = 0.26
DEFAULT_LOCAL_VISION_MIN_SCORE: Final[float] = 0.70
DEFAULT_BROLL_CACHE_DIR: Final[Path] = Path(
    (os.environ.get("HAWEDIT_BROLL_CACHE_DIR") or "").strip()
    or (Path.home() / ".cache" / "hawedit" / "broll_cache")
)
MAX_BROLL_DOWNLOAD_BYTES: Final[int] = 25 * 1024 * 1024
MAX_API_RESPONSE_BYTES: Final[int] = 8 * 1024 * 1024

_IMAGE_EXTS: Final[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_VIDEO_EXTS: Final[frozenset[str]] = frozenset({".mp4", ".mov", ".mkv", ".webm"})
_DISALLOWED_LICENSE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:non[\s-]*commercial|\bnc\b|all\s+rights\s+reserved|copyrighted|fair\s+use)",
    re.IGNORECASE,
)
_COMMERCIAL_SAFE_LICENSE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:cc0|public\s+domain|\bpd\b|cc[\s-]*by(?:\s*-sa)?(?:\s*[0-9.]+)?|pexels|pixabay|local)",
    re.IGNORECASE,
)
_WIKIMEDIA_CLUTTER_TITLE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:book|cover|poster|flyer|brochure|logo|icon|diagram|chart|graph|slide|pdf|scan|"
    r"page|text|campaign|title|ebay|pda|screenshot|webpage|browser|newspaper|magazine|"
    r"advertisement|advert|screen|interface|desktop|software|windows|linux|map|flag|"
    r"coat_of_arms|signature|stamp|tablet|mockup|menu|receipt|invoice|label|barcode)",
    re.IGNORECASE,
)
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+")
_LOCAL_BROLL_VERIFY_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "score": {"type": "number"},
        "has_text_clutter": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["relevant", "score", "has_text_clutter", "reason"],
}

Transport = Callable[[str, bytes | None, Mapping[str, str]], tuple[int, bytes]]


class BRollError(RuntimeError):
    """Raised when B-roll retrieval, provenance writing, or semantic verification fails."""


class _BRollSizeLimitError(BRollError):
    """Raised when a single stock candidate download exceeds MAX_BROLL_DOWNLOAD_BYTES."""


@dataclass(frozen=True, slots=True)
class BRollAsset:
    """A locally cached, provenance-verified B-roll image or video asset."""

    path: Path
    provider: str
    license_name: str
    query_en: str
    similarity: float
    is_video: bool


def _default_binary_transport(timeout_s: float = 30.0) -> Transport:
    def _send(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        req_headers = {"User-Agent": "HawEdit/10.2 (https://github.com/hawedit)"}
        req_headers.update(headers)
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            url,
            data=body,
            headers=req_headers,
            method="POST" if body is not None else "GET",
        )
        max_bytes = MAX_BROLL_DOWNLOAD_BYTES if body is None else MAX_API_RESPONSE_BYTES
        try:
            with open_without_redirects(req, timeout=timeout_s) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise _BRollSizeLimitError(f"Response from {url} exceeded {max_bytes} bytes")
                return int(resp.status), raw
        except urllib.error.HTTPError as exc:
            try:
                err_raw = exc.read(65_536)
            except OSError:
                err_raw = b""
            return int(exc.code), err_raw
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, str(exc).encode("utf-8", errors="replace")

    return _send


def write_asset_provenance(
    asset_path: Path,
    *,
    provider: str,
    license_name: str,
    query_en: str,
    source_url: str = "",
    similarity: float = 1.0,
    verified_broll: bool = False,
    mirage_tags: Sequence[str] = (),
    asset_id: str = "",
) -> Path:
    """Write a cryptographic ``.provenance.json`` sidecar for ``assert_asset_provenance``."""
    if not asset_path.is_file():
        raise FileNotFoundError(f"Cannot write provenance for missing asset: {asset_path}")
    if _DISALLOWED_LICENSE_RE.search(license_name):
        raise BRollError(f"Refusing NonCommercial or restricted license: {license_name!r}")
    sha256 = hashlib.sha256(asset_path.read_bytes()).hexdigest()
    sidecar = asset_path.with_name(f"{asset_path.name}.provenance.json")
    payload: dict[str, Any] = {
        "sha256": sha256,
        "provider": provider,
        "license": license_name,
        "query_en": query_en,
        "source_url": source_url,
        "similarity": round(float(similarity), 4),
    }
    if asset_id.strip():
        payload["asset_id"] = asset_id.strip()
    if verified_broll:
        payload["verified_broll"] = True
    clean_tags = [str(t) for t in mirage_tags if isinstance(t, str) and t.strip()]
    if clean_tags:
        payload["mirage_tags"] = clean_tags
    write_text_atomic(sidecar, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return sidecar


def _asset_id_aliases(
    asset_path: Path,
    *,
    provider: str = "",
    external_id: str = "",
    source_url: str = "",
) -> set[str]:
    """Return canonical + alias IDs for episode-level B-roll deduplication."""
    aliases: set[str] = {asset_path.name, asset_path.stem, str(asset_path)}
    if provider and external_id:
        aliases.add(f"{provider}:{external_id}")
    if source_url:
        aliases.add(source_url)
    prov = asset_path.with_name(f"{asset_path.name}.provenance.json")
    if prov.is_file():
        try:
            doc = json.loads(prov.read_text(encoding="utf-8"))
            if isinstance(doc, Mapping):
                for key in ("asset_id", "source_url", "sha256"):
                    val = str(doc.get(key) or "").strip()
                    if val:
                        aliases.add(val)
        except (OSError, ValueError):
            pass
    return {a for a in aliases if a}


def _is_asset_excluded(
    asset_path: Path | None,
    exclude_asset_ids: set[str] | frozenset[str],
    *,
    provider: str = "",
    external_id: str = "",
    source_url: str = "",
) -> bool:
    if not exclude_asset_ids:
        return False
    checks: set[str] = set()
    if asset_path is not None:
        checks.update(
            _asset_id_aliases(
                asset_path,
                provider=provider,
                external_id=external_id,
                source_url=source_url,
            )
        )
    else:
        if provider and external_id:
            checks.add(f"{provider}:{external_id}")
        if source_url:
            checks.add(source_url)
    return bool(checks & exclude_asset_ids)


def broll_asset_id(asset: BRollAsset | Path) -> str:
    """Return the canonical episode-dedup asset identifier for a resolved B-roll asset."""
    path = asset.path if isinstance(asset, BRollAsset) else Path(asset)
    prov = path.with_name(f"{path.name}.provenance.json")
    if prov.is_file():
        try:
            doc = json.loads(prov.read_text(encoding="utf-8"))
            if isinstance(doc, Mapping):
                for key in ("asset_id", "source_url", "sha256"):
                    val = str(doc.get(key) or "").strip()
                    if val:
                        return val
        except (OSError, ValueError):
            pass
    return path.stem


def _provenance_lock_path(asset_path: Path) -> Path:
    """Unified lockfile path for atomic asset promotion and provenance metadata updates."""
    prov = asset_path.with_name(f"{asset_path.name}.provenance.json")
    return prov.with_name(f".{prov.name}.lock")


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute exact cosine similarity in ``[-1.0, 1.0]`` between two equal-length embeddings."""
    if not vec_a or len(vec_a) != len(vec_b):
        raise ValueError("Embedding vectors must be non-empty and of equal length")
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


_write_bytes_atomic = write_bytes_atomic


def _sniff_image_ext(data: bytes, fallback_mime: str = "image/jpeg") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if fallback_mime == "image/png":
        return ".png"
    if fallback_mime == "image/webp":
        return ".webp"
    return ".jpg"


def _sniff_image_mime(data: bytes, asset_path: Path) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    suffix = asset_path.suffix.lower()
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    return "image/jpeg"


def _stage_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with src.open("rb") as rfh, tmp.open("wb") as wfh:
            shutil.copyfileobj(rfh, wfh, length=1024 * 1024)
            wfh.flush()
            os.fsync(wfh.fileno())
        replace_atomic(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _extract_middle_frame_jpeg(asset_path: Path, *, ffmpeg: Path | None = None) -> bytes:
    suffix = asset_path.suffix.lower()
    if suffix in (".jpg", ".jpeg", ".png", ".webp"):
        return asset_path.read_bytes()
    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise BRollError("No ffmpeg binary available to extract B-roll verification frame")
    try:
        dur_ms = probe_duration_ms(asset_path, ffmpeg=binary)
    except (IngestError, OSError) as exc:
        raise BRollError(
            f"Failed to probe duration for B-roll verification frame from {asset_path.name}: {exc}"
        ) from exc
    seek_s = min(1.0, max(0.0, (dur_ms / 1000.0) / 2.0))
    with tempfile.TemporaryDirectory(prefix="hawedit-broll-frame-") as tmp_dir:
        out_jpg = Path(tmp_dir) / "mid.jpg"
        proc = subprocess.run(
            [
                str(binary),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{seek_s:.3f}",
                "-i",
                str(asset_path),
                "-vframes",
                "1",
                "-vf",
                "scale=512:-2",
                "-y",
                str(out_jpg),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30.0,
        )
        if proc.returncode != 0 or not out_jpg.is_file() or out_jpg.stat().st_size == 0:
            raise BRollError(f"Failed to extract verification frame from {asset_path.name}")
        return out_jpg.read_bytes()


def _embed_gemini_parts(
    parts: list[dict[str, Any]],
    *,
    api_key: str,
    model_id: str = DEFAULT_EMBEDDING_MODEL,
    transport: Transport,
) -> list[float]:
    try:
        safe_model = validate_model_id(model_id, label="broll.embedding_model_id")
    except ValueError as exc:
        raise BRollError(str(exc)) from exc
    url = f"{API_ROOT}/models/{safe_model}:embedContent"
    payload = json.dumps(
        {
            "content": {"parts": parts},
            "outputDimensionality": 768,
        }
    ).encode("utf-8")
    status, raw = transport(url, payload, {"x-goog-api-key": api_key})
    if status != 200:
        detail = raw.decode("utf-8", errors="replace")[:300]
        raise BRollError(f"{safe_model} embedContent failed (HTTP {status}): {detail}")
    try:
        data = json.loads(raw.decode("utf-8"))
        values = data["embedding"]["values"]
        if not isinstance(values, list) or not values:
            raise ValueError("empty embedding values")
        return [float(v) for v in values]
    except (ValueError, KeyError, TypeError) as exc:
        raise BRollError(f"Malformed {safe_model} response: {exc}") from exc


def verify_broll_relevance(
    asset_path: Path,
    query_en: str,
    *,
    api_key: str | None = None,
    min_similarity: float = DEFAULT_BROLL_MIN_SIMILARITY,
    model_id: str = DEFAULT_EMBEDDING_MODEL,
    ffmpeg: Path | None = None,
    transport: Transport | None = None,
) -> tuple[bool, float]:
    """Verify B-roll visual relevance against ``query_en`` using ``gemini-embedding-2``."""
    key = api_key.strip() if api_key and api_key.strip() else read_credential(GEMINI_API_KEY)
    if not key:
        raise BRollError(f"Missing {GEMINI_API_KEY} for {model_id} B-roll semantic verification")
    tx = transport or _default_binary_transport(25.0)
    img_bytes = _extract_middle_frame_jpeg(asset_path, ffmpeg=ffmpeg)
    mime = _sniff_image_mime(img_bytes, asset_path)
    text_vec = _embed_gemini_parts(
        [{"text": query_en}], api_key=key, model_id=model_id, transport=tx
    )
    img_vec = _embed_gemini_parts(
        [{"inlineData": {"mimeType": mime, "data": base64.b64encode(img_bytes).decode("ascii")}}],
        api_key=key,
        model_id=model_id,
        transport=tx,
    )
    sim = cosine_similarity(text_vec, img_vec)
    return sim >= min_similarity, round(sim, 4)


def _resolve_local_vision_model(
    base_url: str,
    explicit_model: str | None,
    transport: Transport,
) -> str:
    if explicit_model and explicit_model.strip():
        return explicit_model.strip()
    env_m = os.environ.get(OMNI_MODEL_ENV, "").strip()
    if env_m:
        return env_m
    status, raw = transport(f"{base_url.rstrip('/')}/models", None, {})
    if status != 200:
        raise BRollError(f"Local vision server at {base_url} unavailable (HTTP {status})")
    try:
        models = json.loads(raw.decode("utf-8", errors="replace")).get("data", [])
        for entry in models:
            if isinstance(entry, Mapping):
                mid = str(entry.get("id", "")).strip()
                if mid and "embed" not in mid.lower():
                    return mid
    except (ValueError, AttributeError) as exc:
        raise BRollError(f"Malformed /models payload from {base_url}: {exc}") from exc
    raise BRollError(f"No vision-capable model loaded at {base_url}")


def verify_broll_relevance_local(
    asset_path: Path,
    query_en: str,
    *,
    base_url: str | None = None,
    model_id: str | None = None,
    min_score: float = DEFAULT_LOCAL_VISION_MIN_SCORE,
    ffmpeg: Path | None = None,
    transport: Transport | None = None,
) -> tuple[bool, float]:
    """Verify B-roll visual relevance & zero text clutter using local VLM vision (D-398)."""
    raw_url = (
        base_url.strip()
        if base_url and base_url.strip()
        else os.environ.get(OMNI_URL_ENV, DEFAULT_OMNI_URL).strip() or DEFAULT_OMNI_URL
    )
    try:
        resolved_url = validate_local_endpoint_url(
            raw_url, label="verify_broll_relevance_local", require_loopback=True
        )
    except ValueError as exc:
        raise BRollError(str(exc)) from exc
    tx = transport or _default_binary_transport(45.0)
    resolved_model = _resolve_local_vision_model(resolved_url, model_id, tx)
    img_bytes = _extract_middle_frame_jpeg(asset_path, ffmpeg=ffmpeg)
    mime = _sniff_image_mime(img_bytes, asset_path)
    b64 = base64.b64encode(img_bytes).decode("ascii")
    prompt = (
        f'Evaluate this candidate B-roll image for the editorial visual query: "{query_en}".\n'
        "Return JSON with:\n"
        "- `relevant`: true ONLY if the image clearly and cinematically illustrates the query.\n"
        "- `score`: float in [0.0, 1.0] measuring visual match quality.\n"
        "- `has_text_clutter`: true if the image is a book cover, poster, slide, screenshot, "
        "document scan, meme, or contains prominent English text/watermarks.\n"
        "- `reason`: concise 5-12 word explanation."
    )
    payload = json.dumps(
        {
            "model": resolved_model,
            "temperature": 0.0,
            "max_tokens": 160,
            "reasoning_effort": "none",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    ],
                }
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "hawedit_local_broll_verify",
                    "strict": True,
                    "schema": _openai_strict_schema(_LOCAL_BROLL_VERIFY_SCHEMA),
                },
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    status, raw = tx(f"{resolved_url}/chat/completions", payload, {})
    if status != 200:
        detail = raw.decode("utf-8", errors="replace")[:260]
        raise BRollError(f"Local vision B-roll check failed (HTTP {status}): {detail}")
    try:
        outer = json.loads(raw.decode("utf-8", errors="replace"))
        content = _strip_json_wrappers(str(outer["choices"][0]["message"]["content"]))
        verdict = json.loads(content)
        relevant = bool(verdict.get("relevant", False))
        score = float(verdict.get("score", 0.0))
        clutter = bool(verdict.get("has_text_clutter", True))
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise BRollError(f"Malformed local vision B-roll verdict: {exc}") from exc
    passed = relevant and (not clutter) and score >= min_score
    return passed, round(max(0.0, min(1.0, score)), 4)


_ARABIC_TO_ASCII_DIGITS: Final[dict[int, int]] = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"
)
_SORANI_NUMBER_WORDS: Final[dict[str, str]] = {
    "یەک": "1",
    "دوو": "2",
    "سێ": "3",
    "چوار": "4",
    "پێنج": "5",
    "شەش": "6",
    "حەوت": "7",
    "هەشت": "8",
    "نۆ": "9",
    "دە": "10",
    "پازدە": "15",
    "بیست": "20",
    "سی": "30",
    "چل": "40",
    "پەنجا": "50",
    "شەست": "60",
    "حەفتا": "70",
    "هەشتا": "80",
    "هەشتای": "80",
    "نەوەد": "90",
    "سەد": "100",
}
_PCT_PREFIX_CKB: Final[frozenset[str]] = frozenset({"سەتا", "سەدا", "لەسەدا", "لەسەتا"})
_UNIT_WORDS_CKB: Final[dict[str, str]] = {
    "ساڵ": "ساڵ",
    "ساڵە": "ساڵ",
    "ساڵەی": "ساڵ",
    "ساڵی": "ساڵ",
    "ملیۆن": "ملیۆن",
    "ملیار": "ملیار",
    "هەزار": "هەزار",
    "ئاست": "ئاست",
    "گرام": "گرام",
    "گرامی": "گرام",
    "گرامە": "گرام",
    "چرکە": "چرکە",
    "چرکەی": "چرکە",
    "دۆلار": "دۆلار",
    "دۆلاری": "دۆلار",
    "دۆلارە": "دۆلار",
    "خولەک": "خولەک",
    "کاتژمێر": "کاتژمێر",
    "کیلۆ": "کیلۆ",
    "لیتر": "لیتر",
    "مەتر": "مەتر",
}
_SALIENT_ONE_UNITS_CKB: Final[frozenset[str]] = frozenset(
    {
        "گرام",
        "چرکە",
        "دۆلار",
        "خولەک",
        "کاتژمێر",
        "ساڵ",
        "کیلۆ",
        "لیتر",
        "مەتر",
        "ملیۆن",
        "ملیار",
        "هەزار",
    }
)
_STAT_STOP_CKB: Final[frozenset[str]] = frozenset(
    {
        "و",
        "کە",
        "لە",
        "بە",
        "بۆ",
        "ئەو",
        "ئەم",
        "ئەوەی",
        "ی",
        "ئەگەر",
        "ڕەنگە",
        "بەڵێ",
        "کەمە",
        "زۆر",
        "دەمێنێتەوە",
        "پێچەوانەوە",
        "یانی",
        "یەعنی",
        "ئێ",
        "ئا",
        "وەڵا",
    }
)
_STAT_STRIP: Final[str] = ".,،!؟?؛;:\"'«»()[]"


def _parse_stat_num(raw: str) -> str | None:
    cleaned = raw.strip().strip(_STAT_STRIP).translate(_ARABIC_TO_ASCII_DIGITS)
    if not cleaned:
        return None
    if cleaned.isdecimal():
        return cleaned
    return _SORANI_NUMBER_WORDS.get(cleaned)


def _stat_context_label(words: Sequence[Word], start_idx: int, end_idx: int) -> str:
    """Pick 2-4 crisp surrounding Sorani context words for a numeric Stat Card label."""
    after = [
        words[k].w.strip().strip(_STAT_STRIP)
        for k in range(end_idx + 1, min(len(words), end_idx + 6))
    ]
    meaningful = [t for t in after if t and t not in _STAT_STOP_CKB][:3]
    if len(meaningful) >= 2:
        return " ".join(meaningful)
    before = [
        words[k].w.strip().strip(_STAT_STRIP) for k in range(max(0, start_idx - 4), start_idx)
    ]
    meaningful_before = [t for t in before if t and t not in _STAT_STOP_CKB][-3:]
    chosen = meaningful_before or meaningful
    return " ".join(chosen)


def extract_kurdish_stat_interrupts(
    words: Sequence[Word],
    *,
    duration_ms: int,
    existing_interrupts: Sequence[VisualInterrupt] = (),
    occupied_broll_ms: Sequence[tuple[int, int]] = (),
    excluded_windows_ms: Sequence[tuple[int, int]] = (),
    max_cards: int = 2,
    min_spacing_ms: int = 8_000,
) -> tuple[VisualInterrupt, ...]:
    """Extract crisp Skia Stat Cards from spoken Sorani percentages, years, and numeric units."""
    if not words or duration_ms < 8_000 or max_cards <= 0:
        return ()

    excluded = tuple((int(s), int(e)) for s, e in excluded_windows_ms if int(e) > int(s))
    candidates: list[tuple[int, int, str]] = []  # (priority, anchor_ms, "HERO | LABEL")
    n = len(words)
    i = 0
    while i < n:
        tok = words[i].w.strip().strip(_STAT_STRIP)
        norm = tok.translate(_ARABIC_TO_ASCII_DIGITS)

        # 1. Explicit percentage token (e.g. '80%')
        if norm.endswith("%") and norm[:-1].isdecimal():
            label = _stat_context_label(words, i, i)
            if label:
                candidates.append((3, words[i].start_ms, f"{norm} | {label}"))
            i += 1
            continue

        # 2. Spoken Sorani percentage: 'سەتا 15 بۆ 20' or 'سەتا هەشتای'
        if tok in _PCT_PREFIX_CKB and i + 1 < n:
            n1 = _parse_stat_num(words[i + 1].w)
            if n1 is not None:
                if (
                    i + 3 < n
                    and words[i + 2].w.strip().strip(_STAT_STRIP) in ("بۆ", "تا")
                    and (n2 := _parse_stat_num(words[i + 3].w)) is not None
                ):
                    label = _stat_context_label(words, i, i + 3)
                    if label:
                        candidates.append((3, words[i].start_ms, f"{n1}–{n2}% | {label}"))
                    i += 4
                    continue
                label = _stat_context_label(words, i, i + 1)
                if label:
                    candidates.append((3, words[i].start_ms, f"{n1}% | {label}"))
                i += 2
                continue

        # 2b. Spoken Sorani rank '#1': 'بە پلەی یەک' / 'بە پلەی 1' / 'بە پلەی یەکەم'
        if (
            tok == "پلەی"
            and i + 1 < n
            and words[i + 1].w.strip().strip(_STAT_STRIP).translate(_ARABIC_TO_ASCII_DIGITS)
            in ("1", "یەک", "یەکەم")
        ):
            label = _stat_context_label(words, i, i + 1)
            if label:
                candidates.append((3, words[i].start_ms, f"#1 | {label}"))
            i += 2
            continue

        # 3. 4-digit historical/future year (1900..2150) or meaningful unit ('50 ساڵ', '12 ساڵەی')
        num_val = _parse_stat_num(tok)
        if num_val is not None:
            int_v = int(num_val)
            if 1900 <= int_v <= 2150 and norm.isdecimal():
                label = _stat_context_label(words, i, i)
                if label:
                    candidates.append((2, words[i].start_ms, f"{num_val} | {label}"))
                i += 1
                continue
            if i + 1 < n:
                nxt_tok = words[i + 1].w.strip().strip(_STAT_STRIP)
                unit = _UNIT_WORDS_CKB.get(nxt_tok)
                if unit is not None and (
                    int_v >= 2 or (int_v == 1 and unit in _SALIENT_ONE_UNITS_CKB)
                ):
                    label = _stat_context_label(words, i, i + 1)
                    if label:
                        candidates.append((2, words[i].start_ms, f"{num_val} {unit} | {label}"))
                    i += 2
                    continue
        i += 1

    # Prioritize percentages > years/units, enforce safe margins (clear of hook & end card).
    candidates.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[VisualInterrupt] = []
    occupied = [
        *((vi.start_ms, vi.end_ms) for vi in existing_interrupts),
        *occupied_broll_ms,
    ]
    for _prio, anchor_ms, text_ckb in candidates:
        if len(chosen) >= max_cards:
            break
        s_ms = max(3_200, anchor_ms)
        e_ms = min(duration_ms - 2_600, s_ms + 2_800)
        if excluded:
            if any(ex_s <= s_ms < ex_e for ex_s, ex_e in excluded):
                continue
            for ex_s, _ex_e in excluded:
                if s_ms < ex_s < e_ms:
                    e_ms = min(e_ms, ex_s)
            if any(ex_s < e_ms and ex_e > s_ms for ex_s, ex_e in excluded):
                continue
        if e_ms - s_ms < 1_800:
            continue
        if any(abs(s_ms - os_) < min_spacing_ms for os_, _ in occupied):
            continue
        if any(abs(s_ms - c.start_ms) < min_spacing_ms for c in chosen):
            continue
        chosen.append(
            VisualInterrupt(
                start_ms=s_ms,
                end_ms=e_ms,
                text_ckb=text_ckb,
                position="top",
            )
        )
    chosen.sort(key=lambda vi: vi.start_ms)
    return tuple(chosen)


_EN_ONES_WORDS: Final[dict[str, int]] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
}
_EN_TEENS_WORDS: Final[dict[str, int]] = {
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_EN_TENS_WORDS: Final[dict[str, int]] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_EN_STAT_NUMBER_WORDS: Final[dict[str, str]] = {
    **{k: str(v) for k, v in _EN_ONES_WORDS.items()},
    **{k: str(v) for k, v in _EN_TEENS_WORDS.items()},
    **{k: str(v) for k, v in _EN_TENS_WORDS.items()},
    "hundred": "100",
}
_EN_SCALE_UNITS: Final[dict[str, tuple[str, str]]] = {
    "thousand": ("thousand", "K"),
    "thousands": ("thousand", "K"),
    "million": ("million", "M"),
    "millions": ("million", "M"),
    "billion": ("billion", "B"),
    "billions": ("billion", "B"),
    "trillion": ("trillion", "T"),
    "trillions": ("trillion", "T"),
}
_EN_TIME_UNITS: Final[dict[str, str]] = {
    "year": "year",
    "years": "years",
    "month": "month",
    "months": "months",
    "week": "week",
    "weeks": "weeks",
    "day": "day",
    "days": "days",
    "hour": "hour",
    "hours": "hours",
    "minute": "minute",
    "minutes": "minutes",
    "second": "second",
    "seconds": "seconds",
}
_EN_STAT_STOP_WORDS: Final[frozenset[str]] = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "in",
        "on",
        "to",
        "for",
        "with",
        "from",
        "by",
        "at",
        "and",
        "or",
        "but",
        "so",
        "if",
        "that",
        "this",
        "these",
        "those",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "it",
        "its",
        "we",
        "you",
        "they",
        "he",
        "she",
        "um",
        "uh",
        "like",
        "just",
        "very",
        "really",
        "actually",
        "basically",
    }
)
_EN_PCT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^\d+(?:,\d{3})*(?:\.\d+)?%$")
_EN_CURRENCY_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^\$\d+(?:,\d{3})*(?:\.\d+)?(?:[KMBTkmbt])?$"
)
_EN_MULT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^\d+(?:\.\d+)?[xX]$")
_EN_COMPACT_SCALE_RE: Final[re.Pattern[str]] = re.compile(r"^\d+(?:\.\d+)?[KMBT]$")
_EN_PLAIN_NUM_RE: Final[re.Pattern[str]] = re.compile(r"^\d+(?:,\d{3})*(?:\.\d+)?$")


def _parse_en_sub100_words(words: Sequence[Word], start_idx: int) -> tuple[int, int] | None:
    """Parse an English spoken number in 1..99 starting at start_idx -> (value, end_idx)."""
    n = len(words)
    if start_idx >= n:
        return None
    tok = words[start_idx].w.strip().strip(_STAT_STRIP).lower()
    if not tok:
        return None
    if "-" in tok:
        parts = tok.split("-", 1)
        if parts[0] in _EN_TENS_WORDS and parts[1] in _EN_ONES_WORDS:
            return _EN_TENS_WORDS[parts[0]] + _EN_ONES_WORDS[parts[1]], start_idx
    if tok in _EN_TENS_WORDS:
        if start_idx + 1 < n:
            nxt = words[start_idx + 1].w.strip().strip(_STAT_STRIP).lower()
            if nxt in _EN_ONES_WORDS:
                return _EN_TENS_WORDS[tok] + _EN_ONES_WORDS[nxt], start_idx + 1
        return _EN_TENS_WORDS[tok], start_idx
    if tok in _EN_TEENS_WORDS:
        return _EN_TEENS_WORDS[tok], start_idx
    if tok in _EN_ONES_WORDS:
        return _EN_ONES_WORDS[tok], start_idx
    return None


def _parse_en_compound_number(
    words: Sequence[Word], start_idx: int
) -> tuple[str, float, bool, int] | None:
    """Parse compound spoken English numbers (<1..99> hundred [and] [<1..99>], <20..90> <1..9>)."""
    n = len(words)
    if start_idx >= n:
        return None
    tok = words[start_idx].w.strip().strip(_STAT_STRIP)
    if not tok:
        return None

    # Pattern A: <1..99 | digits> + "hundred" [+ "and"] [+ <1..99>]
    head_val: int | None = None
    head_end = start_idx
    sub_head = _parse_en_sub100_words(words, start_idx)
    if sub_head is not None:
        head_val, head_end = sub_head
    elif tok.isdigit():
        d_val = int(tok)
        if 1 <= d_val <= 99:
            head_val = d_val
            head_end = start_idx

    if head_val is not None and head_end + 1 < n:
        after_head = words[head_end + 1].w.strip().strip(_STAT_STRIP).lower()
        if after_head == "hundred":
            total = head_val * 100
            cur_end = head_end + 1
            rem_idx = cur_end + 1
            if rem_idx < n:
                rem_tok = words[rem_idx].w.strip().strip(_STAT_STRIP).lower()
                if rem_tok == "and":
                    rem_sub = _parse_en_sub100_words(words, rem_idx + 1)
                    if rem_sub is not None:
                        total += rem_sub[0]
                        cur_end = rem_sub[1]
                else:
                    rem_sub = _parse_en_sub100_words(words, rem_idx)
                    if rem_sub is not None:
                        total += rem_sub[0]
                        cur_end = rem_sub[1]
            return str(total), float(total), False, cur_end

    # Pattern B: <20..90> + <1..9> (or hyphenated "twenty-five")
    if sub_head is not None and (sub_head[1] > start_idx or "-" in tok):
        return str(sub_head[0]), float(sub_head[0]), False, sub_head[1]

    single = _parse_en_stat_num(tok)
    if single is not None:
        return single[0], single[1], single[2], start_idx
    return None


def _parse_en_stat_num(raw: str) -> tuple[str, float, bool] | None:
    cleaned = raw.strip().strip(_STAT_STRIP)
    if not cleaned:
        return None
    if _EN_PLAIN_NUM_RE.match(cleaned):
        return cleaned, float(cleaned.replace(",", "")), True
    mapped = _EN_STAT_NUMBER_WORDS.get(cleaned.lower())
    if mapped is not None:
        return mapped, float(mapped), False
    return None


def _en_stat_context_label(words: Sequence[Word], start_idx: int, end_idx: int) -> str:
    """Pick 2-4 crisp surrounding English context words for a numeric Stat Card label."""
    after = [
        words[k].w.strip().strip(_STAT_STRIP)
        for k in range(end_idx + 1, min(len(words), end_idx + 7))
    ]
    meaningful = [t for t in after if len(t) >= 2 and t.lower() not in _EN_STAT_STOP_WORDS][:3]
    if len(meaningful) >= 2:
        chosen = meaningful
    else:
        before = [
            words[k].w.strip().strip(_STAT_STRIP) for k in range(max(0, start_idx - 5), start_idx)
        ]
        meaningful_before = [
            t for t in before if len(t) >= 2 and t.lower() not in _EN_STAT_STOP_WORDS
        ][-3:]
        chosen = meaningful_before or meaningful
    out: list[str] = []
    for tok in chosen:
        candidate = " ".join((*out, tok))
        if len(candidate) > 36 and out:
            break
        out.append(tok)
    return " ".join(out)[:36].strip()


def extract_english_stat_interrupts(
    words: Sequence[Word],
    *,
    max_cards: int = 2,
    clip_duration_ms: int | None = None,
    duration_ms: int | None = None,
    existing_interrupts: Sequence[VisualInterrupt] = (),
    occupied_broll_ms: Sequence[tuple[int, int]] = (),
    excluded_windows_ms: Sequence[tuple[int, int]] = (),
    min_spacing_ms: int = 8_000,
) -> tuple[VisualInterrupt, ...]:
    """Extract crisp Stat Cards from English percentages, currency, multipliers, scales & years."""
    eff_dur = (
        clip_duration_ms
        if clip_duration_ms is not None
        else (duration_ms if duration_ms is not None else (words[-1].end_ms if words else 0))
    )
    if not words or eff_dur < 8_000 or max_cards <= 0:
        return ()

    excluded = tuple((int(s), int(e)) for s, e in excluded_windows_ms if int(e) > int(s))
    candidates: list[tuple[int, int, str]] = []  # (priority, anchor_ms, "HERO | LABEL")
    n = len(words)
    i = 0
    last_consumed_end_idx = -1
    while i < n:
        tok = words[i].w.strip().strip(_STAT_STRIP)
        if not tok:
            i += 1
            continue

        # 1. Explicit percentage token (e.g. '85%', '12.5%')
        if _EN_PCT_TOKEN_RE.match(tok):
            label = _en_stat_context_label(words, i, i)
            if label:
                candidates.append((3, words[i].start_ms, f"{tok} | {label}"))
            last_consumed_end_idx = i
            i += 1
            continue

        # 2. Explicit currency token (e.g. '$50', '$1.5M', '$10 million')
        if _EN_CURRENCY_TOKEN_RE.match(tok):
            nxt_tok = words[i + 1].w.strip().strip(_STAT_STRIP).lower() if i + 1 < n else ""
            scale = _EN_SCALE_UNITS.get(nxt_tok)
            if scale is not None and not tok[-1].isalpha():
                label = _en_stat_context_label(words, i, i + 1)
                if label:
                    candidates.append((3, words[i].start_ms, f"{tok}{scale[1]} | {label}"))
                last_consumed_end_idx = i + 1
                i += 2
                continue
            hero = f"{tok[:-1]}{tok[-1].upper()}" if tok[-1].isalpha() else tok
            label = _en_stat_context_label(words, i, i)
            if label:
                candidates.append((3, words[i].start_ms, f"{hero} | {label}"))
            last_consumed_end_idx = i
            i += 1
            continue

        # 3. Multiplier token (e.g. '10x', '3.5x') or compact scale ('10M', '5B', '500K')
        if _EN_MULT_TOKEN_RE.match(tok):
            label = _en_stat_context_label(words, i, i)
            if label:
                candidates.append((3, words[i].start_ms, f"{tok[:-1]}x | {label}"))
            last_consumed_end_idx = i
            i += 1
            continue
        if _EN_COMPACT_SCALE_RE.match(tok):
            label = _en_stat_context_label(words, i, i)
            if label:
                candidates.append((3, words[i].start_ms, f"{tok} | {label}"))
            last_consumed_end_idx = i
            i += 1
            continue

        # 4. Compound/spoken English number or numeral followed by %, scale, $, x, or time unit.
        parsed_compound = _parse_en_compound_number(words, i)
        if parsed_compound is not None:
            if i > 0 and (i - 1) > last_consumed_end_idx:
                prev_raw = words[i - 1].w.strip()
                prev_clean = prev_raw.strip(_STAT_STRIP).lower()
                if not prev_raw.endswith((".", "!", "?", "؟", ";", ":")) and (
                    prev_clean in _EN_STAT_NUMBER_WORDS
                ):
                    i += 1
                    continue
            num_str, num_val, is_digits, num_end = parsed_compound
            nxt_raw = words[num_end + 1].w.strip().strip(_STAT_STRIP) if num_end + 1 < n else ""
            nxt_low = nxt_raw.lower()
            if nxt_low in ("percent", "%"):
                label = _en_stat_context_label(words, i, num_end + 1)
                if label:
                    candidates.append((3, words[i].start_ms, f"{num_str}% | {label}"))
                last_consumed_end_idx = num_end + 1
                i = num_end + 2
                continue
            scale = _EN_SCALE_UNITS.get(nxt_low)
            if scale is not None:
                nxt2_low = (
                    words[num_end + 2].w.strip().strip(_STAT_STRIP).lower()
                    if num_end + 2 < n
                    else ""
                )
                if nxt2_low in ("dollars", "dollar", "usd"):
                    label = _en_stat_context_label(words, i, num_end + 2)
                    if label:
                        candidates.append((3, words[i].start_ms, f"${num_str}{scale[1]} | {label}"))
                    last_consumed_end_idx = num_end + 2
                    i = num_end + 3
                    continue
                label = _en_stat_context_label(words, i, num_end + 1)
                if label:
                    candidates.append((3, words[i].start_ms, f"{num_str} {scale[0]} | {label}"))
                last_consumed_end_idx = num_end + 1
                i = num_end + 2
                continue
            if nxt_low in ("dollars", "dollar", "bucks", "usd"):
                label = _en_stat_context_label(words, i, num_end + 1)
                if label:
                    candidates.append((3, words[i].start_ms, f"${num_str} | {label}"))
                last_consumed_end_idx = num_end + 1
                i = num_end + 2
                continue
            if nxt_low in ("x", "times") and num_val >= 2:
                label = _en_stat_context_label(words, i, num_end + 1)
                if label:
                    candidates.append((3, words[i].start_ms, f"{num_str}x | {label}"))
                last_consumed_end_idx = num_end + 1
                i = num_end + 2
                continue
            unit = _EN_TIME_UNITS.get(nxt_low)
            if unit is not None and num_val >= 2:
                label = _en_stat_context_label(words, i, num_end + 1)
                if label:
                    candidates.append((2, words[i].start_ms, f"{num_str} {unit} | {label}"))
                last_consumed_end_idx = num_end + 1
                i = num_end + 2
                continue
            if (
                is_digits
                and num_end == i
                and "." not in num_str
                and "," not in num_str
                and 1900 <= num_val <= 2150
            ):
                label = _en_stat_context_label(words, i, i)
                if label:
                    candidates.append((2, words[i].start_ms, f"{num_str} | {label}"))
                last_consumed_end_idx = i
                i += 1
                continue
        i += 1

    candidates.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[VisualInterrupt] = []
    occupied = [
        *((vi.start_ms, vi.end_ms) for vi in existing_interrupts),
        *occupied_broll_ms,
    ]
    for _prio, anchor_ms, text_en in candidates:
        if len(chosen) >= max_cards:
            break
        s_ms = max(3_200, anchor_ms)
        e_ms = min(eff_dur - 2_600, s_ms + 2_800)
        if excluded:
            if any(ex_s <= s_ms < ex_e for ex_s, ex_e in excluded):
                continue
            for ex_s, _ex_e in excluded:
                if s_ms < ex_s < e_ms:
                    e_ms = min(e_ms, ex_s)
            if any(ex_s < e_ms and ex_e > s_ms for ex_s, ex_e in excluded):
                continue
        if e_ms - s_ms < 1_800:
            continue
        if any(abs(s_ms - os_) < min_spacing_ms for os_, _ in occupied):
            continue
        if any(abs(s_ms - c.start_ms) < min_spacing_ms for c in chosen):
            continue
        chosen.append(
            VisualInterrupt(
                start_ms=s_ms,
                end_ms=e_ms,
                text_ckb=text_en,
                position="top",
            )
        )
    chosen.sort(key=lambda vi: vi.start_ms)
    return tuple(chosen)


_INSIGHT_ANCHOR_CKB: Final[frozenset[str]] = CKB_INSIGHT_ANCHORS
_INSIGHT_WEAK_EDGE_CKB: Final[frozenset[str]] = CKB_WEAK_EDGE_WORDS | frozenset(
    {
        "بابەتی",
        "بەشی",
        "جۆری",
        "شێوەی",
        "ئاستی",
        "کاتی",
        "ناوی",
        "خەڵکی",
        "لایەنی",
        "خۆمان",
        "خۆم",
        "خۆی",
        "خۆت",
        "ئەوەی",
        "ئەمەی",
        "نموونە",
        "وا",
        "لێ",
        "پێ",
        "تێ",
        "دەر",
        "هەڵ",
        "ئاوا",
        "کاکە",
        "برا",
        "جا",
        "ئەڵێ",
        "دەڵێ",
        "وتی",
        "وتم",
        "بکات",
        "بکا",
        "بکەم",
        "بکە",
        "کا",
        "بیکات",
        "بیکا",
        "جیاتی",
        "ئا",
        "چونکە",
    }
)
_INSIGHT_BANNED_FILLERS_CKB: Final[frozenset[str]] = frozenset(
    {
        "با",
        "بڵێین",
        "بڵێم",
        "یانی",
        "یەعنی",
        "وەڵا",
        "وەڵڵا",
        "ئینجا",
        "ئاخر",
        "ئێستا",
        "ئەیاتە",
        "ئەیات",
        "دەداتە",
        "ئەبێ",
        "ئەکات",
        "ئەبمە",
        "بچێتە",
        "بکاتە",
        "شناوە",
        "شناوەکەن",
        "دەکەن",
        "ئەکەن",
        "بات",
        "باتەوە",
        "ئەگەرێکی",
        "ئەگەرێکە",
        "وایە",
        "باشە",
        "شتێکە",
        "شتێکی",
        "شتەکانە",
        "ئەسڵەن",
        "بەهەرحاڵ",
        "وابزانم",
        "مەسەلەن",
        "بێگومان",
    }
)


_INSIGHT_BAD_START_VERBS_CKB: Final[frozenset[str]] = frozenset(
    {
        "دەتەوێ",
        "ئەتەوێ",
        "دەتەوێت",
        "ئەتەوێت",
        "نەمەزانی",
        "نەمدەزانی",
        "ئەمەزانی",
        "دەمزانی",
        "نازانم",
        "ئەزانم",
        "دەزانم",
        "ئەمەوێ",
        "دەمەوێ",
        "بیکات",
        "بیکا",
        "جیاتی",
        "ئا",
        "چونکە",
        "نەکراون",
    }
)
_INSIGHT_INCOMPLETE_TAIL_OBJECTS_CKB: Final[frozenset[str]] = frozenset(
    {
        "پرنت",
        "کلیک",
        "کۆپی",
        "سەردان",
        "پەیوەندی",
        "ئیشی",
        "کاری",
        "حسابی",
        "نەکراون",
        "نەکراوە",
    }
)


def _extract_clean_ckb_phrase(words: Sequence[Word], idx: int) -> list[str]:
    """Return a clean verbatim 2..4 word Sorani phrase around ``idx`` not crossing >450ms pauses."""
    n = len(words)
    lo = max(0, idx - 2)
    hi = min(n - 1, idx + 2)
    for k in range(idx, lo, -1):
        if words[k].start_ms - words[k - 1].end_ms > 450:
            lo = k
            break
    for k in range(idx, hi):
        if words[k + 1].start_ms - words[k].end_ms > 450:
            hi = k
            break
    for s_k, e_k in (
        (max(lo, idx - 1), min(hi, idx + 2)),
        (max(lo, idx - 2), min(hi, idx + 1)),
        (max(lo, idx - 1), min(hi, idx + 1)),
        (lo, hi),
    ):
        raw_toks = [words[k].w.strip().strip(_STAT_STRIP) for k in range(s_k, e_k + 1)]
        # Never slice into the middle of a preceding Sorani ezafe pair (e.g. 'خەڵکی | خۆمان').
        if (
            s_k > 0
            and (words[s_k].start_ms - words[s_k - 1].end_ms) <= 280
            and words[s_k - 1].w.strip().strip(_STAT_STRIP).endswith("ی")
            and words[s_k - 1].w.strip().strip(_STAT_STRIP) not in _INSIGHT_WEAK_EDGE_CKB
        ):
            continue
        while raw_toks and raw_toks[0] in _INSIGHT_WEAK_EDGE_CKB:
            raw_toks.pop(0)
        while raw_toks and raw_toks[-1] in _INSIGHT_WEAK_EDGE_CKB:
            raw_toks.pop()
        has_stutter_repeat = any(
            len(raw_toks[i]) >= 4
            and len(raw_toks[i + 1]) >= 4
            and (
                raw_toks[i] == raw_toks[i + 1]
                or raw_toks[i][:4] == raw_toks[i + 1][:4]
                or raw_toks[i][-4:] == raw_toks[i + 1][-4:]
            )
            for i in range(len(raw_toks) - 1)
        )
        has_mid_clause_junk = (
            bool(set(raw_toks) & {"چونکە", "جیاتی", "ئا"})
            or (len(raw_toks) == 3 and raw_toks[1] == "و" and raw_toks[-1].endswith("انە"))
            or (
                len(raw_toks) >= 2
                and raw_toks[0] in {"ئەگەر", "ئەگەری", "ڕەنگە", "لەوانەیە", "شتێک"}
                and raw_toks[-1] == "هەیە"
            )
        )
        if (
            2 <= len(raw_toks) <= 4
            and raw_toks[0] != "پێویستە"
            and raw_toks[0] not in _INSIGHT_BAD_START_VERBS_CKB
            and raw_toks[-1] not in _INSIGHT_INCOMPLETE_TAIL_OBJECTS_CKB
            and not has_stutter_repeat
            and not has_mid_clause_junk
            and not ({"کە", "پێویستە"} <= set(raw_toks))
            and not any(t.isdecimal() for t in raw_toks)
            and not any("هاها" in t or "هەهە" in t or "هههه" in t for t in raw_toks)
            and not (set(raw_toks) & _INSIGHT_BANNED_FILLERS_CKB)
        ):
            joined = " ".join(raw_toks)
            if 10 <= len(joined) <= 32 and not has_unclosed_sorani_ezafe(joined):
                # Also refuse truncating a Sorani ezafe chain when a modifier follows immediately.
                last_tok = raw_toks[-1]
                if not (
                    last_tok.endswith("ی")
                    and e_k + 1 < n
                    and (words[e_k + 1].start_ms - words[e_k].end_ms) <= 320
                    and words[e_k + 1].w.strip().strip(_STAT_STRIP) not in _INSIGHT_WEAK_EDGE_CKB
                ):
                    return raw_toks
    return []


_INSIGHT_STAT_CUES_CKB: Final[frozenset[str]] = frozenset(
    {
        "ئامار",
        "ئاماری",
        "ڕێژە",
        "ڕێژەی",
        "ژمارە",
        "ژمارەی",
        "ملیۆن",
        "ملیار",
        "هەزار",
        "سەدا",
        "سەتا",
        "دۆلار",
        "یۆرۆ",
    }
)
_INSIGHT_FACT_CUES_CKB: Final[frozenset[str]] = frozenset(
    {
        "ڕاستی",
        "ڕاستییە",
        "ڕاستەقینە",
        "ڕاستییەکە",
        "بەڕاستی",
        "واقیع",
        "سەلمێنراوە",
        "نهێنی",
        "نهێنییە",
        "جیاوازی",
        "جیاوازییە",
        "ئەزموون",
    }
)
_INSIGHT_RISK_CUES_CKB: Final[frozenset[str]] = frozenset(
    {
        "مەترسی",
        "مەترسیدایە",
        "مەترسیدار",
        "هەڵە",
        "هەڵەیە",
        "زیان",
        "زیانی",
        "ئاگادار",
        "ئاگاداری",
        "کێشە",
        "کێشەکە",
        "تێکەڵە",
    }
)
_INSIGHT_CAUSE_CUES_CKB: Final[frozenset[str]] = frozenset(
    {"هۆکار", "هۆکاری", "هۆکارەکە", "بۆچی", "بەهۆی"}
)
_INSIGHT_SOLUTION_CUES_CKB: Final[frozenset[str]] = frozenset(
    {"چارەسەر", "چارەسەری", "ڕێگەچارە", "ستراتیژی"}
)
_INSIGHT_RESULT_CUES_CKB: Final[frozenset[str]] = frozenset({"کاریگەری", "ئەنجام", "دەرەنجام"})
_INSIGHT_COMPARE_CUES_CKB: Final[frozenset[str]] = frozenset({"بەراورد"})


_INSIGHT_HISTORY_CUES_CKB: Final[frozenset[str]] = frozenset(
    {
        "جاران",
        "شریت",
        "شریتەکە",
        "شریتەکەیان",
        "فیلم",
        "فیلمەکە",
        "فیلمە",
        "کۆن",
        "کۆنەکانا",
        "سەردەم",
        "سەردەمی",
        "مێژوو",
        "پێشتر",
    }
)
_INSIGHT_SHIFT_CUES_CKB: Final[frozenset[str]] = frozenset(
    {
        "شۆڕش",
        "شۆڕشی",
        "ئایفۆن",
        "ژیری",
        "دەستکرد",
        "کوردی",
        "زمانی",
        "دیجیتاڵ",
        "ئینتەرنێت",
        "تەکنەلۆجیا",
        "وەرگێڕان",
        "پیشە",
        "گۆڕانکاری",
        "وردەوردە",
        "تەنک",
        "وێبسایت",
        "وێبسایتێکە",
        "فیلتەر",
        "فیلتەریان",
        "مۆبایل",
        "مۆبایلەکە",
        "کۆمپیوتەر",
        "سیستەم",
    }
)
_INSIGHT_CRAFT_CUES_CKB: Final[frozenset[str]] = frozenset(
    {
        "دروستکەی",
        "کەت",
        "کەتەکەش",
        "مۆنتاژ",
        "مەقەس",
        "مەقەست",
        "مەقاست",
        "داهێنان",
    }
)


def _derive_kurdish_insight_kicker(phrase_tokens: Sequence[str]) -> str:
    """Derive a topic-appropriate Sorani kicker instead of repeating 'خاڵی سەرەکی'."""
    tok_set = set(phrase_tokens)
    if (tok_set & _INSIGHT_STAT_CUES_CKB) or any(
        any(ch.isdecimal() or ch in ("%", "٪") for ch in tok) for tok in phrase_tokens
    ):
        return "ئاماری گرنگ"
    if tok_set & _INSIGHT_RISK_CUES_CKB:
        return "ئاگاداری گرنگ"
    if tok_set & _INSIGHT_FACT_CUES_CKB:
        return "ڕاستی گرنگ"
    if tok_set & _INSIGHT_CAUSE_CUES_CKB:
        return "هۆکاری سەرەکی"
    if tok_set & _INSIGHT_SOLUTION_CUES_CKB:
        return "چارەسەر"
    if tok_set & _INSIGHT_HISTORY_CUES_CKB:
        return "مێژوو"
    if tok_set & _INSIGHT_SHIFT_CUES_CKB:
        return "گۆڕانکاری"
    if tok_set & _INSIGHT_CRAFT_CUES_CKB:
        return "داهێنان"
    if tok_set & _INSIGHT_RESULT_CUES_CKB:
        return "دەرەنجام"
    if tok_set & _INSIGHT_COMPARE_CUES_CKB:
        return "بەراورد"
    return "خاڵی سەرەکی"


def extract_kurdish_insight_callouts(
    words: Sequence[Word],
    *,
    duration_ms: int,
    existing_interrupts: Sequence[VisualInterrupt] = (),
    occupied_broll_ms: Sequence[tuple[int, int]] = (),
    excluded_windows_ms: Sequence[tuple[int, int]] = (),
    max_cards: int = 1,
    min_spacing_ms: int = 9_500,
    context_text: str = "",
    forbid_generic_kicker: bool = False,
) -> tuple[VisualInterrupt, ...]:
    """Extract 1–2 verbatim Kurdish Editorial Insight callouts during long visual droughts.

    Uses two-tier topic-agnostic extraction:
    1. General Sorani emphasis/thesis/conclusion markers (`CKB_INSIGHT_ANCHORS`).
    2. Domain-agnostic substantive-phrase salience fallback (high-density multi-word Sorani
       content phrases) so unseen topics (sports, medicine, history, politics) still receive
       clean verbatim callouts.
    """
    if not words or duration_ms < 22_000 or max_cards <= 0:
        return ()

    excluded = tuple((int(s), int(e)) for s, e in excluded_windows_ms if int(e) > int(s))
    occupied = [
        *((vi.start_ms, vi.end_ms) for vi in existing_interrupts),
        *occupied_broll_ms,
    ]
    candidates: list[tuple[int, int, str]] = []  # (score, start_ms, "KICKER | PHRASE")
    fallback_candidates: list[tuple[int, int, str]] = []
    for idx, w in enumerate(words):
        t_ms = w.start_ms
        if t_ms < 11_000 or t_ms > duration_ms - 4_600:
            continue
        if excluded and any(ex_s <= t_ms < ex_e for ex_s, ex_e in excluded):
            continue
        tok = w.w.strip().strip(_STAT_STRIP)
        if not tok:
            continue
        is_anchor = tok in _INSIGHT_ANCHOR_CKB
        if not is_anchor and (tok in _INSIGHT_WEAK_EDGE_CKB or len(tok) < 5 or tok.isdecimal()):
            continue
        best_slice = _extract_clean_ckb_phrase(words, idx)
        if not best_slice:
            continue
        phrase = " ".join(best_slice)
        kicker = _derive_kurdish_insight_kicker(best_slice)
        if kicker == "خاڵی سەرەکی" and context_text.strip():
            ctx_toks = [t.strip().strip(_STAT_STRIP) for t in context_text.split() if t.strip()]
            ctx_kicker = _derive_kurdish_insight_kicker(ctx_toks)
            if ctx_kicker != "خاڵی سەرەکی" and not any(
                m in ctx_kicker for m in ("ئامار", "ژمارە", "ڕێژە")
            ):
                kicker = ctx_kicker
        if kicker == "خاڵی سەرەکی" and forbid_generic_kicker:
            continue
        if is_anchor:
            score = sum(3 if t in _INSIGHT_ANCHOR_CKB else 1 for t in best_slice)
            candidates.append((score, t_ms, f"{kicker} | {phrase}"))
        else:
            substantive = sum(
                1 for t in best_slice if t not in _INSIGHT_WEAK_EDGE_CKB and len(t) >= 4
            )
            if substantive >= 2:
                # Score by substantive word count + total lexical weight (topic-agnostic).
                fb_score = substantive * 10 + min(24, len(phrase))
                fallback_candidates.append((fb_score, t_ms, f"{kicker} | {phrase}"))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    fallback_candidates.sort(key=lambda item: (-item[0], item[1]))
    ranked = [*candidates, *fallback_candidates]
    chosen: list[VisualInterrupt] = []
    for _score, anchor_ms, text_ckb in ranked:
        if len(chosen) >= max_cards:
            break
        s_ms = max(11_000, anchor_ms)
        e_ms = min(duration_ms - 3_200, s_ms + 2_600)
        if excluded:
            if any(ex_s <= s_ms < ex_e for ex_s, ex_e in excluded):
                continue
            for ex_s, _ex_e in excluded:
                if s_ms < ex_s < e_ms:
                    e_ms = min(e_ms, ex_s)
            if any(ex_s < e_ms and ex_e > s_ms for ex_s, ex_e in excluded):
                continue
        if e_ms - s_ms < 1_800:
            continue
        if any(abs(s_ms - os_) < min_spacing_ms for os_, _ in occupied):
            continue
        if any(abs(s_ms - c.start_ms) < min_spacing_ms for c in chosen):
            continue
        chosen.append(
            VisualInterrupt(
                start_ms=s_ms,
                end_ms=e_ms,
                text_ckb=text_ckb,
                position="chest",
            )
        )
    chosen.sort(key=lambda vi: vi.start_ms)
    return tuple(chosen)


def _stage_local_broll_asset(
    best_path: Path,
    *,
    query_en: str,
    score: float,
    cache_dir: Path | None,
    provider: str = "local_broll_dir",
) -> BRollAsset:
    prov = best_path.with_name(f"{best_path.name}.provenance.json")
    asset_path = best_path
    if not prov.is_file():
        target_cache = (cache_dir if cache_dir is not None else DEFAULT_BROLL_CACHE_DIR) / "local"
        target_cache.mkdir(parents=True, exist_ok=True)
        digest = sha256_file(best_path)[:16]
        staged = target_cache / f"{best_path.stem}_{digest}{best_path.suffix.lower()}"
        staged_prov = staged.with_name(f"{staged.name}.provenance.json")
        if not staged.is_file() or not staged_prov.is_file():
            with exclusive_file_lock(
                _provenance_lock_path(staged),
                label="local broll cache lock",
                create_parent=True,
                timeout_s=30.0,
            ):
                if not staged.is_file() or not staged_prov.is_file():
                    _stage_file_atomic(best_path, staged)
                    write_asset_provenance(
                        staged,
                        provider=provider,
                        license_name="local_studio_commercial",
                        query_en=query_en,
                        similarity=score,
                        asset_id=f"local:{best_path.stem}",
                    )
        asset_path = staged
    return BRollAsset(
        path=asset_path,
        provider=provider,
        license_name="local_studio_commercial",
        query_en=query_en,
        similarity=round(score, 4),
        is_video=asset_path.suffix.lower() in _VIDEO_EXTS,
    )


def _sanitize_external_id_token(raw_id: str) -> str:
    """Return a path-safe external ID token (``^[A-Za-z0-9_-]{1,64}$`` or SHA-256 prefix)."""
    if not raw_id:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_id):
        return raw_id
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


def scan_local_broll_vault(
    local_broll_dir: Path,
    query_en: str = "",
    *,
    cache_dir: Path | None = None,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
    tag_with_mirage: bool = False,
    mirage_runner: Any = None,
    limit: int = 8,
) -> tuple[BRollAsset, ...]:
    """Scan a local studio B-roll vault, ranking local MP4/video clips ahead of stills & stock."""
    if not local_broll_dir.is_dir():
        return ()
    q_tokens = set(_TOKEN_RE.findall(query_en.lower())) if query_en.strip() else set()

    scored: list[tuple[float, bool, float, Path]] = []
    for candidate in sorted(local_broll_dir.rglob("*")):
        if not candidate.is_file():
            continue
        ext = candidate.suffix.lower()
        if ext not in _IMAGE_EXTS and ext not in _VIDEO_EXTS:
            continue
        is_vid = ext in _VIDEO_EXTS
        if _is_asset_excluded(
            candidate,
            exclude_asset_ids,
            provider="local",
            external_id=candidate.stem,
        ):
            continue

        if not q_tokens:
            overlap = 1.0
        else:
            c_tokens = set(_TOKEN_RE.findall(candidate.stem.lower().replace("_", " ")))
            if candidate.parent != local_broll_dir:
                c_tokens.update(_TOKEN_RE.findall(candidate.parent.name.lower().replace("_", " ")))
            prov_sidecar = candidate.with_name(f"{candidate.name}.provenance.json")
            mirage_tags: list[str] = []
            if prov_sidecar.is_file():
                try:
                    pdoc = json.loads(prov_sidecar.read_text(encoding="utf-8"))
                    if isinstance(pdoc, Mapping):
                        if isinstance(pdoc.get("mirage_tags"), list):
                            mirage_tags = [str(t) for t in pdoc["mirage_tags"] if str(t).strip()]
                        pq = str(pdoc.get("query_en") or "").strip()
                        if pq:
                            c_tokens.update(_TOKEN_RE.findall(pq.lower()))
                except (OSError, ValueError):
                    mirage_tags = []
            if not mirage_tags and tag_with_mirage:
                from hawedit.v8.cactus_mirage import tag_local_broll_asset_with_mirage

                mirage_tags = list(
                    tag_local_broll_asset_with_mirage(
                        candidate, persist_provenance=prov_sidecar.is_file(), runner=mirage_runner
                    )
                )
            if mirage_tags:
                c_tokens.update(_TOKEN_RE.findall(" ".join(mirage_tags).lower()))
            if not c_tokens:
                continue
            overlap = len(q_tokens & c_tokens) / float(len(q_tokens))
            if overlap < 0.25:
                continue

        # Local studio MP4s/videos receive a priority boost over static stills.
        rank_score = overlap + (0.20 if is_vid else 0.0)
        scored.append((rank_score, is_vid, overlap, candidate))

    scored.sort(key=lambda item: (-item[0], -int(item[1]), -item[2], item[3].name))
    assets: list[BRollAsset] = []
    for _rank, _is_vid, overlap, cand in scored:
        if limit > 0 and len(assets) >= limit:
            break
        staged = _stage_local_broll_asset(
            cand,
            query_en=query_en or cand.stem.replace("_", " "),
            score=overlap,
            cache_dir=cache_dir,
            provider="local_studio_vault",
        )
        if _is_asset_excluded(
            staged.path,
            exclude_asset_ids,
            provider="local",
            external_id=cand.stem,
        ):
            continue
        assets.append(staged)
    return tuple(assets)


def search_local_broll(
    broll_dir: Path,
    query_en: str,
    *,
    cache_dir: Path | None = None,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
    tag_with_mirage: bool = False,
    mirage_runner: Any = None,
) -> BRollAsset | None:
    """Match a local commercial B-roll clip/image by filename tokens + Mirage visual tags."""
    if not broll_dir.is_dir():
        return None
    q_tokens = set(_TOKEN_RE.findall(query_en.lower()))
    if not q_tokens:
        return None

    best_path: Path | None = None
    best_score = 0.0
    for candidate in sorted(broll_dir.rglob("*")):
        if not candidate.is_file():
            continue
        ext = candidate.suffix.lower()
        if ext not in _IMAGE_EXTS and ext not in _VIDEO_EXTS:
            continue
        if _is_asset_excluded(
            candidate,
            exclude_asset_ids,
            provider="local",
            external_id=candidate.stem,
        ):
            continue
        c_tokens = set(_TOKEN_RE.findall(candidate.stem.lower().replace("_", " ")))
        prov_sidecar = candidate.with_name(f"{candidate.name}.provenance.json")
        mirage_tags: list[str] = []
        if prov_sidecar.is_file():
            try:
                pdoc = json.loads(prov_sidecar.read_text(encoding="utf-8"))
                if isinstance(pdoc, Mapping) and isinstance(pdoc.get("mirage_tags"), list):
                    mirage_tags = [str(t) for t in pdoc["mirage_tags"] if str(t).strip()]
            except (OSError, ValueError):
                mirage_tags = []
        if not mirage_tags and tag_with_mirage:
            from hawedit.v8.cactus_mirage import tag_local_broll_asset_with_mirage

            mirage_tags = list(
                tag_local_broll_asset_with_mirage(
                    candidate, persist_provenance=prov_sidecar.is_file(), runner=mirage_runner
                )
            )
        if mirage_tags:
            c_tokens.update(_TOKEN_RE.findall(" ".join(mirage_tags).lower()))
        if not c_tokens:
            continue
        overlap = len(q_tokens & c_tokens) / float(len(q_tokens))
        if overlap > best_score:
            best_score = overlap
            best_path = candidate

    if best_path is None or best_score < 0.25:
        return None
    return _stage_local_broll_asset(
        best_path,
        query_en=query_en,
        score=best_score,
        cache_dir=cache_dir,
        provider="local_broll_dir",
    )


_WIKIMEDIA_ALLOWED_HOSTS: Final[tuple[str, ...]] = ("upload.wikimedia.org", "commons.wikimedia.org")
_PEXELS_ALLOWED_HOST_SUFFIXES: Final[tuple[str, ...]] = (".pexels.com", "pexels.com")
_PIXABAY_ALLOWED_HOST_SUFFIXES: Final[tuple[str, ...]] = (".pixabay.com", "pixabay.com")


def _is_allowed_https_url(
    url: str, *, exact: tuple[str, ...] = (), suffixes: tuple[str, ...] = ()
) -> bool:
    """Refuse non-HTTPS, credentials, control chars, non-443 ports, or unexpected hosts."""
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not parsed.netloc or not host:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and port != 443:
        return False
    if host in exact:
        return True
    return any(host == s.lstrip(".") or (s.startswith(".") and host.endswith(s)) for s in suffixes)


def _cache_key(provider: str, query_en: str, layout: str, mood: str = "") -> str:
    norm = " ".join(_TOKEN_RE.findall(query_en.lower()))
    mood_norm = " ".join(_TOKEN_RE.findall(mood.lower()))
    raw = f"{provider}|{layout}|{norm}|{mood_norm}" if mood_norm else f"{provider}|{layout}|{norm}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _describe_hex_hue_family(hex_color: str) -> str:
    hx = hex_color.lstrip("#")
    if len(hx) != 6:
        return "warm amber"
    try:
        r = int(hx[0:2], 16) / 255.0
        g = int(hx[2:4], 16) / 255.0
        b = int(hx[4:6], 16) / 255.0
    except ValueError:
        return "warm amber"
    cmax = max(r, g, b)
    cmin = min(r, g, b)
    delta = cmax - cmin
    if delta < 0.10:
        return "neutral silver"
    if cmax == r:
        hue = (60.0 * (((g - b) / delta) % 6.0)) % 360.0
    elif cmax == g:
        hue = (60.0 * (((b - r) / delta) + 2.0)) % 360.0
    else:
        hue = (60.0 * (((r - g) / delta) + 4.0)) % 360.0
    if hue < 22.0 or hue >= 335.0:
        return "deep crimson-warm"
    if hue < 65.0:
        return "warm tungsten amber-gold"
    if hue < 155.0:
        return "emerald-teal"
    if hue < 235.0:
        return "cool cyan-cobalt"
    return "deep violet-indigo"


def extract_studio_visual_mood(video_mp4: Path, *, sample_count: int = 4) -> str:
    """Derive a concise palette & lighting directive from podcast keyframes (D-425).

    Reuses ``style_cloner._extract_palette_offline_cv`` HSV buckets so generated B-roll stills
    visually match the host studio's lighting temperature and accent color palette.
    """
    if not video_mp4.is_file() or sample_count <= 0:
        return ""
    import cv2
    import numpy as np

    from hawedit.v8.style_cloner import _extract_palette_offline_cv

    cap = cv2.VideoCapture(str(video_mp4))
    frames: list[Any] = []
    lumas: list[float] = []
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames <= 0:
            return ""
        n_samples = min(sample_count, total_frames)
        step = max(1, total_frames // (n_samples + 1))
        for idx in range(1, n_samples + 1):
            cap.set(cv2.CAP_PROP_POS_FRAMES, float(min(total_frames - 1, idx * step)))
            ok, bgr = cap.read()
            if not ok or bgr is None or bgr.size == 0:
                continue
            frames.append(bgr)
            small = cv2.resize(bgr, (64, 64), interpolation=cv2.INTER_AREA)
            gray = small if small.ndim == 2 else cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            lumas.append(float(np.asarray(gray, dtype=np.float64).mean()))
    finally:
        cap.release()
    if not frames:
        return ""
    active_hex, _secondary_hex, _allow_moves, _max_scale = _extract_palette_offline_cv(frames)
    mean_luma = sum(lumas) / len(lumas)
    if mean_luma < 85.0:
        backdrop = "moody dark studio backdrop"
    elif mean_luma < 145.0:
        backdrop = "balanced cinematic studio backdrop"
    else:
        backdrop = "clean bright editorial studio backdrop"
    accent_desc = _describe_hex_hue_family(active_hex)
    return f"{backdrop} with {accent_desc} key lighting accents ({active_hex})"


def _find_cached_wikimedia(cache_dir: Path, key: str) -> Path | None:
    for ext in (".jpg", ".png", ".webp"):
        cand = cache_dir / f"wm_{key}{ext}"
        if cand.is_file() and cand.with_name(f"{cand.name}.provenance.json").is_file():
            return cand
    return None


def _promote_verified_wikimedia_candidate(
    asset: BRollAsset,
    *,
    cache_dir: Path,
    key: str,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
) -> BRollAsset:
    if asset.path.stem == f"wm_{key}" and not _is_asset_excluded(asset.path, exclude_asset_ids):
        return asset
    source_url = ""
    cand_prov = asset.path.with_name(f"{asset.path.name}.provenance.json")
    if cand_prov.is_file():
        try:
            raw_prov = json.loads(cand_prov.read_text(encoding="utf-8"))
            if isinstance(raw_prov, Mapping):
                source_url = str(raw_prov.get("source_url", ""))
        except (OSError, ValueError):
            source_url = ""
    ext = asset.path.suffix.lower() if asset.path.suffix.lower() in _IMAGE_EXTS else ".jpg"
    base_key = _sanitize_external_id_token(key)
    eff_key = base_key
    existing_primary = _find_cached_wikimedia(cache_dir, eff_key)
    if existing_primary is not None and _is_asset_excluded(existing_primary, exclude_asset_ids):
        eff_key = f"{base_key}_{sha256_file(asset.path)[:12]}"
    promoted = cache_dir / f"wm_{eff_key}{ext}"
    for attempt_idx in range(2):
        with exclusive_file_lock(
            _provenance_lock_path(promoted),
            label="wikimedia broll cache lock",
            create_parent=True,
            timeout_s=30.0,
        ):
            existing = _find_cached_wikimedia(cache_dir, eff_key)
            if existing is not None:
                if not _is_asset_excluded(existing, exclude_asset_ids):
                    return BRollAsset(
                        path=existing,
                        provider=asset.provider,
                        license_name=asset.license_name,
                        query_en=asset.query_en,
                        similarity=asset.similarity,
                        is_video=asset.is_video,
                    )
                if attempt_idx == 0 and eff_key == base_key:
                    # Primary slot became excluded concurrently; re-lock on suffixed key instead.
                    eff_key = f"{base_key}_{sha256_file(asset.path)[:12]}"
                    promoted = cache_dir / f"wm_{eff_key}{ext}"
                    continue
            _stage_file_atomic(asset.path, promoted)
            write_asset_provenance(
                promoted,
                provider=asset.provider,
                license_name=asset.license_name,
                query_en=asset.query_en,
                source_url=source_url,
                similarity=asset.similarity,
            )
            break
    return BRollAsset(
        path=promoted,
        provider=asset.provider,
        license_name=asset.license_name,
        query_en=asset.query_en,
        similarity=asset.similarity,
        is_video=asset.is_video,
    )


def _search_wikimedia_candidates(
    query_en: str,
    cache_dir: Path,
    *,
    layout: str = "broll_pip",
    max_candidates: int = 3,
    promote_first: bool = False,
    staging_dir: Path | None = None,
    transport: Transport | None = None,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
) -> list[BRollAsset]:
    """Fetch up to ``max_candidates`` commercial-safe, clutter-filtered Wikimedia Commons photos."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _cache_key("wikimedia", query_en, layout)
    cached_asset = _find_cached_wikimedia(cache_dir, key)
    cache_excluded = False
    if cached_asset is not None:
        if not _is_asset_excluded(cached_asset, exclude_asset_ids):
            return [
                BRollAsset(
                    path=cached_asset,
                    provider="wikimedia_commons",
                    license_name="CC0/CC-BY",
                    query_en=query_en,
                    similarity=0.5,
                    is_video=False,
                )
            ]
        cache_excluded = True

    tx = transport or _default_binary_transport(20.0)
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{query_en} filetype:bitmap",
            "gsrnamespace": "6",
            "gsrlimit": "10",
            "prop": "imageinfo",
            "iiprop": "url|size|extmetadata|mime",
            "iiurlwidth": "1280",
            "format": "json",
        }
    )
    url = f"https://commons.wikimedia.org/w/api.php?{params}"
    status, raw = tx(url, None, {})
    if status != 200:
        return []
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
        pages = data.get("query", {}).get("pages", {})
    except (ValueError, AttributeError):
        return []
    if not isinstance(pages, Mapping):
        return []

    found: list[BRollAsset] = []
    for page in pages.values():
        if len(found) >= max_candidates:
            break
        if not isinstance(page, Mapping):
            continue
        title = str(page.get("title", ""))
        if _WIKIMEDIA_CLUTTER_TITLE_RE.search(title):
            continue
        infos = page.get("imageinfo")
        if not isinstance(infos, list) or not infos:
            continue
        info = infos[0]
        if not isinstance(info, Mapping):
            continue
        mime = str(info.get("mime", "")).lower()
        if mime not in ("image/jpeg", "image/png"):
            continue
        width = _safe_nonneg_int(info.get("width"))
        height = _safe_nonneg_int(info.get("height"))
        if width < 800 or height < 540:
            continue
        aspect = width / float(height)
        if aspect < 0.5 or aspect > 2.4:
            continue
        meta = info.get("extmetadata", {})
        lic_short = (
            str(meta.get("LicenseShortName", {}).get("value", ""))
            if isinstance(meta, Mapping)
            else ""
        )
        if _DISALLOWED_LICENSE_RE.search(lic_short) or not _COMMERCIAL_SAFE_LICENSE_RE.search(
            lic_short
        ):
            continue
        img_url = str(info.get("thumburl") or info.get("url") or "").strip()
        if not _is_allowed_https_url(img_url, exact=_WIKIMEDIA_ALLOWED_HOSTS):
            continue
        if _is_asset_excluded(
            None,
            exclude_asset_ids,
            provider="wikimedia_commons",
            external_id=title,
            source_url=img_url,
        ):
            continue
        try:
            img_status, img_bytes = tx(img_url, None, {})
        except _BRollSizeLimitError:
            continue
        if img_status != 200 or len(img_bytes) < 4096:
            continue
        ext = _sniff_image_ext(img_bytes, mime)
        cand_root = staging_dir if staging_dir is not None else cache_dir
        is_direct_promote = promote_first and not found
        if is_direct_promote:
            cand_suffix = hashlib.sha256(f"{title}\0{img_url}".encode()).hexdigest()[:12]
            eff_wm_key = f"{key}_{cand_suffix}" if cache_excluded else key
            slot_target = cache_dir / f"wm_{eff_wm_key}{ext}"
            slot_path = slot_target
            for attempt_idx in range(2):
                with exclusive_file_lock(
                    _provenance_lock_path(slot_target),
                    label="wikimedia broll cache lock",
                    create_parent=True,
                    timeout_s=30.0,
                ):
                    existing_wm = _find_cached_wikimedia(cache_dir, eff_wm_key)
                    if existing_wm is not None:
                        if not _is_asset_excluded(existing_wm, exclude_asset_ids):
                            slot_path = existing_wm
                            break
                        if attempt_idx == 0 and eff_wm_key == key:
                            eff_wm_key = f"{key}_{cand_suffix}"
                            slot_target = cache_dir / f"wm_{eff_wm_key}{ext}"
                            continue
                    slot_path = slot_target
                    _write_bytes_atomic(slot_path, img_bytes)
                    write_asset_provenance(
                        slot_path,
                        provider="wikimedia_commons",
                        license_name=lic_short or "CC-BY",
                        query_en=query_en,
                        source_url=img_url,
                        similarity=0.5,
                    )
                    break
        else:
            slot_path = cand_root / f"wm_{key}_cand_{len(found)}{ext}"
            _write_bytes_atomic(slot_path, img_bytes)
            write_asset_provenance(
                slot_path,
                provider="wikimedia_commons",
                license_name=lic_short or "CC-BY",
                query_en=query_en,
                source_url=img_url,
                similarity=0.5,
            )
        found.append(
            BRollAsset(
                path=slot_path,
                provider="wikimedia_commons",
                license_name=lic_short or "CC-BY",
                query_en=query_en,
                similarity=0.5,
                is_video=False,
            )
        )
    return found


def search_wikimedia_broll(
    query_en: str,
    cache_dir: Path,
    *,
    layout: str = "broll_pip",
    transport: Transport | None = None,
) -> BRollAsset | None:
    """Fetch a commercial-safe (CC0 / Public Domain / CC-BY) photo from Wikimedia Commons."""
    cands = _search_wikimedia_candidates(
        query_en,
        cache_dir,
        layout=layout,
        max_candidates=1,
        promote_first=True,
        transport=transport,
    )
    return cands[0] if cands else None


def _safe_nonneg_int(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        return max(0, int(value))
    if isinstance(value, str):
        try:
            parsed = int(value)
        except ValueError:
            return 0
        return max(0, parsed)
    return 0


def _promote_verified_stock_video_candidate(
    asset: BRollAsset,
    *,
    cache_dir: Path,
    key: str,
    prefix: str,
    lock_label: str,
) -> BRollAsset:
    """Atomically promote a verified stock MP4 into permanent ``cache_dir`` under a lock."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    source_url = ""
    asset_id = ""
    mirage_tags: list[str] = []
    cand_prov = asset.path.with_name(f"{asset.path.name}.provenance.json")
    if cand_prov.is_file():
        try:
            doc = json.loads(cand_prov.read_text(encoding="utf-8"))
            if isinstance(doc, Mapping):
                source_url = str(doc.get("source_url") or "")
                asset_id = str(doc.get("asset_id") or "")
                raw_tags = doc.get("mirage_tags")
                if isinstance(raw_tags, list):
                    mirage_tags = [str(t) for t in raw_tags if isinstance(t, str)]
        except (OSError, ValueError):
            pass
    safe_key = _sanitize_external_id_token(key)
    promoted = cache_dir / f"{prefix}_{safe_key}.mp4"
    promoted_prov = promoted.with_name(f"{promoted.name}.provenance.json")
    with exclusive_file_lock(
        _provenance_lock_path(promoted),
        label=lock_label,
        create_parent=True,
        timeout_s=30.0,
    ):
        if not (promoted.is_file() and promoted_prov.is_file()):
            if asset.path != promoted:
                _stage_file_atomic(asset.path, promoted)
            write_asset_provenance(
                promoted,
                provider=asset.provider,
                license_name=asset.license_name,
                query_en=asset.query_en,
                source_url=source_url,
                similarity=asset.similarity,
                verified_broll=True,
                mirage_tags=mirage_tags,
                asset_id=asset_id,
            )
        else:
            try:
                pdoc = json.loads(promoted_prov.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pdoc = None
            if isinstance(pdoc, dict):
                dirty = False
                if not pdoc.get("verified_broll"):
                    pdoc["verified_broll"] = True
                    dirty = True
                if mirage_tags and not pdoc.get("mirage_tags"):
                    pdoc["mirage_tags"] = mirage_tags
                    dirty = True
                if dirty:
                    write_text_atomic(
                        promoted_prov, json.dumps(pdoc, ensure_ascii=False, indent=2) + "\n"
                    )
    return BRollAsset(
        path=promoted,
        provider=asset.provider,
        license_name=asset.license_name,
        query_en=asset.query_en,
        similarity=asset.similarity,
        is_video=True,
    )


def _promote_verified_pexels_candidate(
    asset: BRollAsset,
    *,
    cache_dir: Path,
    key: str,
) -> BRollAsset:
    return _promote_verified_stock_video_candidate(
        asset, cache_dir=cache_dir, key=key, prefix="px", lock_label="pexels broll cache lock"
    )


def search_pexels_broll(
    query_en: str,
    cache_dir: Path,
    *,
    layout: str = "broll_fullscreen",
    api_key: str | None = None,
    staging_dir: Path | None = None,
    transport: Transport | None = None,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
) -> BRollAsset | None:
    """Fetch a commercial-safe HD vertical MP4 clip from Pexels when ``PEXELS_API_KEY`` is set."""
    resolved = api_key if api_key is not None else read_credential(PEXELS_API_KEY)
    key = (resolved or "").strip()
    if not key:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    ck = _cache_key("pexels", query_en, layout)
    cached_mp4 = cache_dir / f"px_{ck}.mp4"
    cache_excluded = False
    if (
        cached_mp4.is_file()
        and cached_mp4.with_name(f"{cached_mp4.name}.provenance.json").is_file()
    ):
        if not _is_asset_excluded(cached_mp4, exclude_asset_ids):
            return BRollAsset(
                path=cached_mp4,
                provider="pexels",
                license_name="Pexels Commercial License",
                query_en=query_en,
                similarity=0.6,
                is_video=True,
            )
        cache_excluded = True

    tx = transport or _default_binary_transport(25.0)
    orientation = "portrait" if layout == "broll_fullscreen" else "landscape"
    params = urllib.parse.urlencode(
        {"query": query_en, "per_page": "6", "orientation": orientation}
    )
    status, raw = tx(f"https://api.pexels.com/videos/search?{params}", None, {"Authorization": key})
    if status != 200:
        return None
    try:
        videos = json.loads(raw.decode("utf-8")).get("videos", [])
    except (ValueError, AttributeError):
        return None
    for vid in videos:
        vid_id = str(vid.get("id", "")).strip() if isinstance(vid, Mapping) else ""
        if vid_id and _is_asset_excluded(
            None, exclude_asset_ids, provider="pexels", external_id=vid_id
        ):
            continue
        files = vid.get("video_files", []) if isinstance(vid, Mapping) else []
        hd = sorted(
            (
                f
                for f in files
                if isinstance(f, Mapping)
                and str(f.get("file_type", "")).lower() == "video/mp4"
                and 720 <= _safe_nonneg_int(f.get("width")) <= 1920
            ),
            key=lambda f: (_safe_nonneg_int(f.get("width")), _safe_nonneg_int(f.get("size"))),
        )
        if not hd:
            continue
        for candidate_file in hd:
            link = str(candidate_file.get("link", "")).strip()
            if not _is_allowed_https_url(link, suffixes=_PEXELS_ALLOWED_HOST_SUFFIXES):
                continue
            if _is_asset_excluded(
                None,
                exclude_asset_ids,
                provider="pexels",
                external_id=vid_id,
                source_url=link,
            ):
                continue
            try:
                v_status, v_bytes = tx(link, None, {})
            except _BRollSizeLimitError:
                continue
            if v_status != 200 or len(v_bytes) < 16_384:
                continue
            safe_vid_id = _sanitize_external_id_token(vid_id)
            slot_key = f"{ck}_{safe_vid_id}" if (cache_excluded and safe_vid_id) else ck
            ext_asset_id = f"pexels:{vid_id}" if vid_id else ""
            if staging_dir is not None:
                staging_dir.mkdir(parents=True, exist_ok=True)
                target_mp4 = staging_dir / f"px_{slot_key}.mp4"
                _write_bytes_atomic(target_mp4, v_bytes)
                write_asset_provenance(
                    target_mp4,
                    provider="pexels",
                    license_name="Pexels Commercial License",
                    query_en=query_en,
                    source_url=link,
                    similarity=0.6,
                    asset_id=ext_asset_id,
                )
            else:
                target_mp4 = cache_dir / f"px_{slot_key}.mp4"
                with exclusive_file_lock(
                    _provenance_lock_path(target_mp4),
                    label="pexels broll cache lock",
                    create_parent=True,
                    timeout_s=30.0,
                ):
                    if not (
                        target_mp4.is_file()
                        and target_mp4.with_name(f"{target_mp4.name}.provenance.json").is_file()
                    ):
                        _write_bytes_atomic(target_mp4, v_bytes)
                        write_asset_provenance(
                            target_mp4,
                            provider="pexels",
                            license_name="Pexels Commercial License",
                            query_en=query_en,
                            source_url=link,
                            similarity=0.6,
                            asset_id=ext_asset_id,
                        )
            return BRollAsset(
                path=target_mp4,
                provider="pexels",
                license_name="Pexels Commercial License",
                query_en=query_en,
                similarity=0.6,
                is_video=True,
            )
    return None


def _promote_verified_pixabay_candidate(
    asset: BRollAsset,
    *,
    cache_dir: Path,
    key: str,
) -> BRollAsset:
    return _promote_verified_stock_video_candidate(
        asset, cache_dir=cache_dir, key=key, prefix="pb", lock_label="pixabay broll cache lock"
    )


def search_pixabay_broll(
    query_en: str,
    cache_dir: Path,
    *,
    layout: str = "broll_fullscreen",
    api_key: str | None = None,
    staging_dir: Path | None = None,
    transport: Transport | None = None,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
) -> BRollAsset | None:
    """Fetch a commercial-safe HD MP4 clip from Pixabay when ``PIXABAY_API_KEY`` is set."""
    resolved = api_key if api_key is not None else read_credential(PIXABAY_API_KEY)
    key = (resolved or "").strip()
    if not key:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    ck = _cache_key("pixabay", query_en, layout)
    cached_mp4 = cache_dir / f"pb_{ck}.mp4"
    cache_excluded = False
    if (
        cached_mp4.is_file()
        and cached_mp4.with_name(f"{cached_mp4.name}.provenance.json").is_file()
    ):
        if not _is_asset_excluded(cached_mp4, exclude_asset_ids):
            return BRollAsset(
                path=cached_mp4,
                provider="pixabay",
                license_name="Pixabay Commercial License",
                query_en=query_en,
                similarity=0.6,
                is_video=True,
            )
        cache_excluded = True

    tx = transport or _default_binary_transport(25.0)
    params = urllib.parse.urlencode(
        {"key": key, "q": query_en, "video_type": "film", "per_page": "6", "safesearch": "true"}
    )
    status, raw = tx(f"https://pixabay.com/api/videos/?{params}", None, {})
    if status != 200:
        return None
    try:
        hits = json.loads(raw.decode("utf-8")).get("hits", [])
    except (ValueError, AttributeError):
        return None
    for hit in hits:
        hit_id = str(hit.get("id", "")).strip() if isinstance(hit, Mapping) else ""
        if hit_id and _is_asset_excluded(
            None, exclude_asset_ids, provider="pixabay", external_id=hit_id
        ):
            continue
        vids = hit.get("videos", {}) if isinstance(hit, Mapping) else {}
        if not isinstance(vids, Mapping):
            continue
        for tier in ("medium", "large", "small"):
            entry = vids.get(tier)
            if not isinstance(entry, Mapping):
                continue
            link = str(entry.get("url", "")).strip()
            width = _safe_nonneg_int(entry.get("width"))
            if width < 640 or not _is_allowed_https_url(
                link, suffixes=_PIXABAY_ALLOWED_HOST_SUFFIXES
            ):
                continue
            if _is_asset_excluded(
                None,
                exclude_asset_ids,
                provider="pixabay",
                external_id=hit_id,
                source_url=link,
            ):
                continue
            try:
                v_status, v_bytes = tx(link, None, {})
            except _BRollSizeLimitError:
                continue
            if v_status != 200 or len(v_bytes) < 16_384:
                continue
            safe_hit_id = _sanitize_external_id_token(hit_id)
            slot_key = f"{ck}_{safe_hit_id}" if (cache_excluded and safe_hit_id) else ck
            ext_asset_id = f"pixabay:{hit_id}" if hit_id else ""
            if staging_dir is not None:
                staging_dir.mkdir(parents=True, exist_ok=True)
                target_mp4 = staging_dir / f"pb_{slot_key}.mp4"
                _write_bytes_atomic(target_mp4, v_bytes)
                write_asset_provenance(
                    target_mp4,
                    provider="pixabay",
                    license_name="Pixabay Commercial License",
                    query_en=query_en,
                    source_url=link,
                    similarity=0.6,
                    asset_id=ext_asset_id,
                )
            else:
                target_mp4 = cache_dir / f"pb_{slot_key}.mp4"
                with exclusive_file_lock(
                    _provenance_lock_path(target_mp4),
                    label="pixabay broll cache lock",
                    create_parent=True,
                    timeout_s=30.0,
                ):
                    if not (
                        target_mp4.is_file()
                        and target_mp4.with_name(f"{target_mp4.name}.provenance.json").is_file()
                    ):
                        _write_bytes_atomic(target_mp4, v_bytes)
                        write_asset_provenance(
                            target_mp4,
                            provider="pixabay",
                            license_name="Pixabay Commercial License",
                            query_en=query_en,
                            source_url=link,
                            similarity=0.6,
                            asset_id=ext_asset_id,
                        )
            return BRollAsset(
                path=target_mp4,
                provider="pixabay",
                license_name="Pixabay Commercial License",
                query_en=query_en,
                similarity=0.6,
                is_video=True,
            )
    return None


def _promote_verified_ai_candidate(
    asset: BRollAsset,
    *,
    cache_dir: Path,
    key: str,
) -> BRollAsset:
    """Atomically promote a Mirage-verified generated PNG into permanent ``cache_dir``."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    promoted = cache_dir / f"nb_{key}.png"
    promoted_prov = promoted.with_name(f"{promoted.name}.provenance.json")
    mirage_tags: list[str] = []
    cand_prov = asset.path.with_name(f"{asset.path.name}.provenance.json")
    if cand_prov.is_file():
        try:
            doc = json.loads(cand_prov.read_text(encoding="utf-8"))
            if isinstance(doc, Mapping) and isinstance(doc.get("mirage_tags"), list):
                mirage_tags = [str(t) for t in doc["mirage_tags"] if isinstance(t, str)]
        except (OSError, ValueError):
            pass
    with exclusive_file_lock(
        _provenance_lock_path(promoted),
        label="gemini broll cache lock",
        create_parent=True,
        timeout_s=60.0,
    ):
        if not (promoted.is_file() and promoted_prov.is_file()):
            if asset.path != promoted:
                _stage_file_atomic(asset.path, promoted)
            write_asset_provenance(
                promoted,
                provider=asset.provider,
                license_name=asset.license_name,
                query_en=asset.query_en,
                similarity=asset.similarity,
                verified_broll=True,
                mirage_tags=mirage_tags,
            )
        else:
            try:
                pdoc = json.loads(promoted_prov.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pdoc = None
            if isinstance(pdoc, dict):
                dirty = False
                if not pdoc.get("verified_broll"):
                    pdoc["verified_broll"] = True
                    dirty = True
                if mirage_tags and not pdoc.get("mirage_tags"):
                    pdoc["mirage_tags"] = mirage_tags
                    dirty = True
                if dirty:
                    write_text_atomic(
                        promoted_prov, json.dumps(pdoc, ensure_ascii=False, indent=2) + "\n"
                    )
    return BRollAsset(
        path=promoted,
        provider=asset.provider,
        license_name=asset.license_name,
        query_en=asset.query_en,
        similarity=asset.similarity,
        is_video=False,
    )


def generate_bespoke_broll_image(
    query_en: str,
    cache_dir: Path,
    *,
    layout: str = "broll_fullscreen",
    studio_mood: str = "",
    api_key: str | None = None,
    model_id: str = DEFAULT_IMAGE_GEN_MODEL,
    staging_dir: Path | None = None,
    transport: Transport | None = None,
) -> BRollAsset | None:
    """Generate a studio-palette-matched editorial still via ``gemini-nano-banana-2.1``."""
    try:
        safe_model = validate_model_id(model_id, label="broll.image_gen_model_id")
    except ValueError as exc:
        raise BRollError(str(exc)) from exc
    key = api_key.strip() if api_key and api_key.strip() else read_credential(GEMINI_API_KEY)
    if not key:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    clean_mood = " ".join(studio_mood.split()).strip()
    ck = _cache_key(safe_model, query_en, layout, mood=clean_mood)
    cached_png = cache_dir / f"nb_{ck}.png"
    if (
        cached_png.is_file()
        and cached_png.with_name(f"{cached_png.name}.provenance.json").is_file()
    ):
        return BRollAsset(
            path=cached_png,
            provider=safe_model,
            license_name="Google Gemini Generated Commercial",
            query_en=query_en,
            similarity=0.95,
            is_video=False,
        )

    tx = transport or _default_binary_transport(45.0)
    aspect = "vertical 9:16" if layout == "broll_fullscreen" else "clean 16:9 card"
    mood_clause = f" Color & lighting harmony: {clean_mood}." if clean_mood else ""
    prompt = (
        f"Ultra-crisp cinematic dark-studio editorial photography/illustration ({aspect}): "
        f"{query_en}.{mood_clause} Dramatic lighting, high contrast, rich depth of field, "
        "documentary broadcast quality, ZERO text, ZERO watermarks, ZERO logos."
    )
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
    ).encode("utf-8")
    url = f"{API_ROOT}/models/{safe_model}:generateContent"
    status, raw = tx(url, payload, {"x-goog-api-key": key})
    if status != 200:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        parts = data["candidates"][0]["content"]["parts"]
        for part in parts:
            inline = part.get("inlineData") if isinstance(part, Mapping) else None
            if isinstance(inline, Mapping) and inline.get("data"):
                img_bytes = base64.b64decode(str(inline["data"]))
                if staging_dir is not None:
                    staging_dir.mkdir(parents=True, exist_ok=True)
                    target_png = staging_dir / f"nb_{ck}.png"
                    _write_bytes_atomic(target_png, img_bytes)
                    write_asset_provenance(
                        target_png,
                        provider=safe_model,
                        license_name="Google Gemini Generated Commercial",
                        query_en=query_en,
                        similarity=0.95,
                    )
                else:
                    target_png = cached_png
                    with exclusive_file_lock(
                        _provenance_lock_path(target_png),
                        label="gemini broll cache lock",
                        create_parent=True,
                        timeout_s=60.0,
                    ):
                        if not (
                            target_png.is_file()
                            and target_png.with_name(f"{target_png.name}.provenance.json").is_file()
                        ):
                            _write_bytes_atomic(target_png, img_bytes)
                            write_asset_provenance(
                                target_png,
                                provider=safe_model,
                                license_name="Google Gemini Generated Commercial",
                                query_en=query_en,
                                similarity=0.95,
                            )
                return BRollAsset(
                    path=target_png,
                    provider=safe_model,
                    license_name="Google Gemini Generated Commercial",
                    query_en=query_en,
                    similarity=0.95,
                    is_video=False,
                )
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return None


def resolve_visual_cues_to_broll(
    cues: Sequence[VisualCue],
    word_idx_to_output_ms: Mapping[int, int],
    *,
    duration_ms: int,
    cache_dir: Path = DEFAULT_BROLL_CACHE_DIR,
    broll_dir: Path | None = None,
    local_broll_dir: Path | None = None,
    exclude_asset_ids: set[str] | frozenset[str] = frozenset(),
    enable_web_stock: bool = True,
    enable_ai_images: bool = True,
    skip_wikimedia_when_ai_enabled: bool = False,
    max_ai_images: int = 2,
    blocked_windows_ms: Sequence[tuple[int, int]] = (),
    verify_with_gemini: bool = True,
    verify_with_local_vision: bool = False,
    verify_with_mirage: bool = False,
    mirage_runner: Any = None,
    mirage_stats: dict[str, int] | None = None,
    local_vision_url: str | None = None,
    local_vision_model: str | None = None,
    min_local_vision_score: float = DEFAULT_LOCAL_VISION_MIN_SCORE,
    max_broll_items: int | None = None,
    min_similarity: float = DEFAULT_BROLL_MIN_SIMILARITY,
    studio_mood: str = "",
    max_workers: int = 3,
    api_key: str | None = None,
    pixabay_api_key: str | None = None,
    ffmpeg: Path | None = None,
    transport: Transport | None = None,
) -> tuple[tuple[BRollItem, ...], tuple[VisualInterrupt, ...]]:
    """Resolve ``VisualCue`` entries into verified ``BRollItem``s and fallback Stat Cards."""
    broll_items: list[BRollItem] = []
    stat_interrupts: list[VisualInterrupt] = []
    ai_generated = 0
    state_lock = threading.Lock()
    base_excludes: frozenset[str] = frozenset(exclude_asset_ids)
    claimed_asset_ids: set[str] = set(base_excludes)
    has_stock_api_keys = bool(
        read_credential(PEXELS_API_KEY)
        or (pixabay_api_key and pixabay_api_key.strip())
        or read_credential(PIXABAY_API_KEY)
    )
    allow_wikimedia = not (
        skip_wikimedia_when_ai_enabled and enable_ai_images and not has_stock_api_keys
    )
    kb_styles: tuple[str, ...] = ("zoom_in", "pan_lr", "zoom_out", "pan_rl")

    def _mirage_check(cand: BRollAsset, query_en: str) -> bool:
        if not verify_with_mirage:
            return True
        from hawedit.v8.cactus_mirage import audit_broll_frame_with_mirage

        verdict = audit_broll_frame_with_mirage(cand.path, query_en, runner=mirage_runner)
        with state_lock:
            if not verdict.passed:
                if mirage_stats is not None:
                    mirage_stats["rejected"] = mirage_stats.get("rejected", 0) + 1
                return False
            if mirage_stats is not None:
                mirage_stats["approved"] = mirage_stats.get("approved", 0) + 1
            prov_p = cand.path.with_name(f"{cand.path.name}.provenance.json")
            if prov_p.is_file() and verdict.detected_tags:
                with exclusive_file_lock(
                    _provenance_lock_path(cand.path),
                    label="broll provenance lock",
                    create_parent=True,
                    timeout_s=30.0,
                ):
                    pdoc = json.loads(prov_p.read_text(encoding="utf-8"))
                    if isinstance(pdoc, dict) and not pdoc.get("mirage_tags"):
                        pdoc["mirage_tags"] = list(verdict.detected_tags)
                        write_text_atomic(
                            prov_p, json.dumps(pdoc, ensure_ascii=False, indent=2) + "\n"
                        )
        return True

    def _is_already_verified_cache_hit(cand: BRollAsset) -> bool:
        try:
            if cand.path.parent.resolve() != cache_dir.resolve():
                return False
        except OSError:
            return False
        prov_p = cand.path.with_name(f"{cand.path.name}.provenance.json")
        if not prov_p.is_file():
            return False
        try:
            pdoc = json.loads(prov_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(pdoc, Mapping) or not pdoc.get("verified_broll"):
            return False
        return not (verify_with_mirage and not pdoc.get("mirage_tags"))

    def _verify_candidate(cand: BRollAsset, query_en: str) -> BRollAsset | None:
        if _is_already_verified_cache_hit(cand):
            return cand
        if not _mirage_check(cand, query_en):
            return None
        if verify_with_gemini:
            passed, sim = verify_broll_relevance(
                cand.path,
                query_en,
                api_key=api_key,
                min_similarity=min_similarity,
                ffmpeg=ffmpeg,
                transport=transport,
            )
            return (
                BRollAsset(
                    path=cand.path,
                    provider=cand.provider,
                    license_name=cand.license_name,
                    query_en=cand.query_en,
                    similarity=sim,
                    is_video=cand.is_video,
                )
                if passed
                else None
            )
        if verify_with_local_vision:
            passed, score = verify_broll_relevance_local(
                cand.path,
                query_en,
                base_url=local_vision_url,
                model_id=local_vision_model,
                min_score=min_local_vision_score,
                ffmpeg=ffmpeg,
                transport=transport,
            )
            return (
                BRollAsset(
                    path=cand.path,
                    provider=cand.provider,
                    license_name=cand.license_name,
                    query_en=cand.query_en,
                    similarity=score,
                    is_video=cand.is_video,
                )
                if passed
                else None
            )
        return cand

    # 1. Pre-filter stat cards vs candidate B-roll cues sequentially (never pre-burn
    #    max_broll_items, stock fetches, or AI image calls on blocked/split-screen windows).
    blocked_wins = tuple((int(s), int(e)) for s, e in blocked_windows_ms if int(e) > int(s))
    broll_jobs: list[tuple[int, VisualCue, int, int]] = []
    for cue_idx, cue in enumerate(cues):
        anchor_ms = word_idx_to_output_ms.get(cue.anchor_word_idx)
        if anchor_ms is None:
            continue
        min_start = 2_800 if cue.layout in ("stat_card", "quote_card") else 4_000
        start_ms = max(min_start, min(duration_ms - 2_400, anchor_ms))
        end_ms = min(duration_ms - 1_200, start_ms + cue.duration_ms)
        if end_ms - start_ms < 1_200:
            continue

        if cue.layout in ("stat_card", "quote_card"):
            text_ckb = (
                f"{cue.stat_hero} | {cue.label_ckb}"
                if cue.stat_hero and cue.label_ckb
                else (cue.label_ckb or cue.stat_hero)
            )
            if text_ckb.strip():
                stat_interrupts.append(
                    VisualInterrupt(
                        start_ms=start_ms,
                        end_ms=end_ms,
                        text_ckb=text_ckb.strip(),
                        position="top",
                    )
                )
            continue

        if blocked_wins and any(bs < end_ms and be > start_ms for bs, be in blocked_wins):
            continue
        if max_broll_items is not None and max_broll_items <= 0:
            continue
        broll_jobs.append((cue_idx, cue, start_ms, end_ms))

    def _resolve_stock_or_local(
        job: tuple[int, VisualCue, int, int],
        *,
        excludes: frozenset[str] | None = None,
    ) -> tuple[int, VisualCue, int, int, BRollAsset | None]:
        cue_idx, cue, start_ms, end_ms = job
        asset: BRollAsset | None = None
        # Worker threads stay strictly read-only against excludes; intra-clip dedup runs
        # deterministically in cue_idx order after ThreadPoolExecutor completes.
        current_excludes = base_excludes if excludes is None else excludes

        # 1. Local studio B-roll vault (local_broll_dir ranked ahead of Pexels/Pixabay, MP4s first).
        local_dirs: list[Path] = []
        if local_broll_dir is not None:
            local_dirs.append(local_broll_dir)
        if broll_dir is not None and broll_dir not in local_dirs:
            local_dirs.append(broll_dir)
        for ldir in local_dirs:
            if asset is not None:
                break
            vault_cands = scan_local_broll_vault(
                ldir,
                cue.query_en,
                cache_dir=cache_dir,
                exclude_asset_ids=current_excludes,
                tag_with_mirage=verify_with_mirage,
                mirage_runner=mirage_runner,
            )
            for local_cand in vault_cands:
                verified_local = _verify_candidate(local_cand, cue.query_en)
                if verified_local is not None:
                    asset = verified_local
                    break

        if asset is None and enable_web_stock:
            cache_dir.mkdir(parents=True, exist_ok=True)
            px_key = _cache_key("pexels", cue.query_en, cue.layout)
            with tempfile.TemporaryDirectory(dir=cache_dir, prefix=f".px-{px_key}-") as px_tmp_str:
                px = search_pexels_broll(
                    cue.query_en,
                    cache_dir,
                    layout=cue.layout,
                    staging_dir=Path(px_tmp_str),
                    transport=transport,
                    exclude_asset_ids=current_excludes,
                )
                if px is not None:
                    verified_px = _verify_candidate(px, cue.query_en)
                    if verified_px is not None:
                        eff_px_key = (
                            verified_px.path.stem[3:]
                            if verified_px.path.stem.startswith("px_")
                            else px_key
                        )
                        asset = _promote_verified_pexels_candidate(
                            verified_px, cache_dir=cache_dir, key=eff_px_key
                        )
            if asset is None:
                pb_key = _cache_key("pixabay", cue.query_en, cue.layout)
                with tempfile.TemporaryDirectory(
                    dir=cache_dir, prefix=f".pb-{pb_key}-"
                ) as pb_tmp_str:
                    pb = search_pixabay_broll(
                        cue.query_en,
                        cache_dir,
                        layout=cue.layout,
                        api_key=pixabay_api_key,
                        staging_dir=Path(pb_tmp_str),
                        transport=transport,
                        exclude_asset_ids=current_excludes,
                    )
                    if pb is not None:
                        verified_pb = _verify_candidate(pb, cue.query_en)
                        if verified_pb is not None:
                            eff_pb_key = (
                                verified_pb.path.stem[3:]
                                if verified_pb.path.stem.startswith("pb_")
                                else pb_key
                            )
                            asset = _promote_verified_pixabay_candidate(
                                verified_pb, cache_dir=cache_dir, key=eff_pb_key
                            )
            if (
                asset is None
                and allow_wikimedia
                and (verify_with_gemini or verify_with_local_vision or verify_with_mirage)
            ):
                cache_dir.mkdir(parents=True, exist_ok=True)
                wm_key = _cache_key("wikimedia", cue.query_en, cue.layout)
                with tempfile.TemporaryDirectory(
                    dir=cache_dir, prefix=f".wm-{wm_key}-"
                ) as wm_tmp_str:
                    wm_cands = _search_wikimedia_candidates(
                        cue.query_en,
                        cache_dir,
                        layout=cue.layout,
                        max_candidates=3,
                        promote_first=False,
                        staging_dir=Path(wm_tmp_str),
                        transport=transport,
                        exclude_asset_ids=current_excludes,
                    )
                    for wm in wm_cands:
                        verified = _verify_candidate(wm, cue.query_en)
                        if verified is not None:
                            asset = _promote_verified_wikimedia_candidate(
                                verified,
                                cache_dir=cache_dir,
                                key=wm_key,
                                exclude_asset_ids=current_excludes,
                            )
                            break
        return cue_idx, cue, start_ms, end_ms, asset

    def _resolve_ai_only(
        job: tuple[int, VisualCue, int, int, BRollAsset | None],
    ) -> tuple[int, VisualCue, int, int, BRollAsset | None]:
        cue_idx, cue, start_ms, end_ms, _ = job
        asset: BRollAsset | None = None
        cache_dir.mkdir(parents=True, exist_ok=True)
        clean_mood = " ".join(studio_mood.split()).strip()
        nb_key = _cache_key(DEFAULT_IMAGE_GEN_MODEL, cue.query_en, cue.layout, mood=clean_mood)
        with tempfile.TemporaryDirectory(dir=cache_dir, prefix=f".nb-{nb_key}-") as nb_tmp_str:
            nb_stage = Path(nb_tmp_str)
            ai_cand = generate_bespoke_broll_image(
                cue.query_en,
                cache_dir,
                layout=cue.layout,
                studio_mood=studio_mood,
                api_key=api_key,
                staging_dir=nb_stage,
                transport=transport,
            )
            if ai_cand is not None:
                if _is_already_verified_cache_hit(ai_cand) or _mirage_check(ai_cand, cue.query_en):
                    asset = _promote_verified_ai_candidate(ai_cand, cache_dir=cache_dir, key=nb_key)
                else:
                    retry_q = f"{cue.query_en}, pure cinematic photograph without text or letters"
                    retry_key = _cache_key(
                        DEFAULT_IMAGE_GEN_MODEL, retry_q, cue.layout, mood=clean_mood
                    )
                    ai_retry = generate_bespoke_broll_image(
                        retry_q,
                        cache_dir,
                        layout=cue.layout,
                        studio_mood=studio_mood,
                        api_key=api_key,
                        staging_dir=nb_stage,
                        transport=transport,
                    )
                    if ai_retry is not None and (
                        _is_already_verified_cache_hit(ai_retry)
                        or _mirage_check(ai_retry, cue.query_en)
                    ):
                        asset = _promote_verified_ai_candidate(
                            ai_retry, cache_dir=cache_dir, key=retry_key
                        )
        return cue_idx, cue, start_ms, end_ms, asset

    # 2a. Phase 1: resolve local/stock cues concurrently in bounded worker pool.
    eff_workers = max(1, min(int(max_workers), len(broll_jobs)))
    if eff_workers > 1 and len(broll_jobs) > 1:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            resolved_jobs = list(pool.map(_resolve_stock_or_local, broll_jobs))
    else:
        resolved_jobs = [_resolve_stock_or_local(job) for job in broll_jobs]
    resolved_jobs.sort(key=lambda row: row[0])

    # Reserve non-overlapping Phase 1 winners and deduplicate assets deterministically in
    # cue_idx order (never racing inside ThreadPoolExecutor workers) so earlier cues always
    # win ownership and Phase 2 never spends AI tokens on already-filled slots.
    occupied_windows: list[tuple[int, int]] = []
    phase1_kept: set[int] = set()
    for pos_i, (ci, cue, s_ms, e_ms, asset) in enumerate(resolved_jobs):
        if asset is None:
            continue
        if max_broll_items is not None and len(phase1_kept) >= max_broll_items:
            break
        if any(
            not (e_ms + 1_500 <= os_ms or s_ms >= oe_ms + 1_500)
            for os_ms, oe_ms in occupied_windows
        ):
            continue
        aliases = _asset_id_aliases(asset.path)
        if aliases & claimed_asset_ids:
            # Earlier cue won this asset; deterministically try an alternate unclaimed candidate.
            _, _, _, _, alt_asset = _resolve_stock_or_local(
                (ci, cue, s_ms, e_ms),
                excludes=frozenset(claimed_asset_ids),
            )
            if alt_asset is not None and not (
                _asset_id_aliases(alt_asset.path) & claimed_asset_ids
            ):
                asset = alt_asset
                aliases = _asset_id_aliases(asset.path)
            else:
                asset = None
            resolved_jobs[pos_i] = (ci, cue, s_ms, e_ms, asset)
            if asset is None:
                continue
        claimed_asset_ids.update(aliases)
        occupied_windows.append((s_ms, e_ms))
        phase1_kept.add(pos_i)

    # 2b. Phase 2: deterministic AI fallback up to remaining quota in cue order (no quota races).
    remaining_broll = (
        max(0, max_broll_items - len(phase1_kept)) if max_broll_items is not None else None
    )
    ai_cap = min(max_ai_images, remaining_broll) if remaining_broll is not None else max_ai_images
    if enable_ai_images and ai_cap > 0:
        clean_mood = " ".join(studio_mood.split()).strip()
        cand_ai_pos: list[int] = []
        provisional_win = list(occupied_windows)
        seen_ai_keys: set[str] = set()
        for pos_i, (_ci, cue_i, s_ms, e_ms, asset) in enumerate(resolved_jobs):
            if asset is not None:
                continue
            if any(
                not (e_ms + 1_500 <= os_ms or s_ms >= oe_ms + 1_500)
                for os_ms, oe_ms in provisional_win
            ):
                continue
            nb_key = _cache_key(
                DEFAULT_IMAGE_GEN_MODEL, cue_i.query_en, cue_i.layout, mood=clean_mood
            )
            cached_nb = cache_dir / f"nb_{nb_key}.png"
            if (
                nb_key in seen_ai_keys
                or f"nb_{nb_key}" in claimed_asset_ids
                or (cached_nb.is_file() and (_asset_id_aliases(cached_nb) & claimed_asset_ids))
            ):
                continue
            seen_ai_keys.add(nb_key)
            provisional_win.append((s_ms, e_ms))
            cand_ai_pos.append(pos_i)
        first_batch_pos = cand_ai_pos[:ai_cap]
        overflow_pos = cand_ai_pos[ai_cap:]

        def _ai_claim_ids(asset_path: Path) -> set[str]:
            return {asset_path.name, asset_path.stem, str(asset_path)}

        if first_batch_pos:
            ai_workers = max(1, min(int(max_workers), len(first_batch_pos)))
            batch_inputs = [resolved_jobs[pos] for pos in first_batch_pos]
            if ai_workers > 1 and len(batch_inputs) > 1:
                with ThreadPoolExecutor(max_workers=ai_workers) as ai_pool:
                    batch_out = list(ai_pool.map(_resolve_ai_only, batch_inputs))
            else:
                batch_out = [_resolve_ai_only(row) for row in batch_inputs]
            for slot_pos, row_out in zip(first_batch_pos, batch_out, strict=True):
                out_asset = row_out[4]
                if out_asset is not None:
                    ai_ids = _ai_claim_ids(out_asset.path)
                    if (ai_ids & claimed_asset_ids) or (
                        _asset_id_aliases(out_asset.path) & base_excludes
                    ):
                        row_out = (row_out[0], row_out[1], row_out[2], row_out[3], None)
                    else:
                        claimed_asset_ids.update(ai_ids)
                        ai_generated += 1
                resolved_jobs[slot_pos] = row_out
        for slot_pos in overflow_pos:
            if ai_generated >= ai_cap:
                break
            row_out = _resolve_ai_only(resolved_jobs[slot_pos])
            out_asset = row_out[4]
            if out_asset is not None:
                ai_ids = _ai_claim_ids(out_asset.path)
                if (ai_ids & claimed_asset_ids) or (
                    _asset_id_aliases(out_asset.path) & base_excludes
                ):
                    row_out = (row_out[0], row_out[1], row_out[2], row_out[3], None)
                else:
                    claimed_asset_ids.update(ai_ids)
                    ai_generated += 1
            resolved_jobs[slot_pos] = row_out

    final_windows: list[tuple[int, int]] = []
    emitted_asset_ids: set[str] = set(base_excludes)
    for _cue_idx, cue, start_ms, end_ms, asset in resolved_jobs:
        if asset is not None:
            is_ai_asset = asset.path.name.startswith("nb_")
            check_ids = (
                {asset.path.name, asset.path.stem, str(asset.path)}
                if is_ai_asset
                else _asset_id_aliases(asset.path)
            )
            if (check_ids & emitted_asset_ids) or (
                is_ai_asset and (_asset_id_aliases(asset.path) & base_excludes)
            ):
                asset = None
        if asset is not None:
            if max_broll_items is not None and len(broll_items) >= max_broll_items:
                continue
            if any(not (end_ms + 1_500 <= s or start_ms >= e + 1_500) for s, e in final_windows):
                continue
            emitted_asset_ids.update(
                {asset.path.name, asset.path.stem, str(asset.path)}
                if asset.path.name.startswith("nb_")
                else _asset_id_aliases(asset.path)
            )
            final_windows.append((start_ms, end_ms))
            pos = "fullscreen" if cue.layout == "broll_fullscreen" else "top_pip"
            width = 1080 if pos == "fullscreen" else 860
            kb_style = kb_styles[len(broll_items) % len(kb_styles)]
            broll_items.append(
                BRollItem(
                    path=asset.path,
                    start_ms=start_ms,
                    duration_ms=end_ms - start_ms,
                    position=pos,
                    width=width,
                    ken_burns=not asset.is_video,
                    ken_burns_style=kb_style,
                )
            )
        elif cue.stat_hero or cue.label_ckb:
            text_ckb = (
                f"{cue.stat_hero} | {cue.label_ckb}"
                if cue.stat_hero and cue.label_ckb
                else (cue.label_ckb or cue.stat_hero)
            )
            stat_interrupts.append(
                VisualInterrupt(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text_ckb=text_ckb.strip(),
                    position="top",
                )
            )

    return tuple(broll_items), tuple(stat_interrupts)
