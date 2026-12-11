"""HawEdit V11 Apache-2.0 HyperFrames HTML/CSS/JS Kurdish Motion-Graphics Overlay Renderer (D-396).

Renders a deterministic transparent ProRes 4444 (`.mov`) or VP9 alpha (`.webm`) overlay via the
pinned local `heygen-com/hyperframes` CLI (`tools/hyperframes/`, Apache 2.0) and headless Chrome:
- Native Chromium Blink + HarfBuzz RTL shaping for Central Kurdish (Sorani, Arabic script).
- Offline local `@font-face` (`Vazirmatn.ttf`) and vendored `gsap.min.js` (zero CDN/network calls).
- Spring-physics kinetic karaoke captions, animated frosted-glass visual Stat Cards with numeric
  counters & proportional bars, non-colliding HookTitle banner, SpeakerBio, and End Card.

Strict fail-stop policy (GEMINI.md / D-396): if Node/HyperFrames/Chrome is missing or rendering
exits non-zero, raises ``TikTokSubtitleError`` immediately (zero silent fallback to libass/skia).
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from hawedit.atomic_fs import exclusive_file_lock
from hawedit.captions import assert_font_covers_kurdish
from hawedit.placement_optimizer import PLATFORM_UI_EXCLUSIONS, PlatformProfile
from hawedit.v8.face_occlusion import SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX
from hawedit.v8.styles import (
    ClientStylePreset,
    pick_contrasting_ink,
    resolve_client_style_preset,
    wcag_contrast_ratio,
)
from hawedit.v8.tiktok_subs import (
    _UNSET,
    DEFAULT_Y_CENTER_PX,
    END_CARD_DURATION_MS,
    TikTokSubtitleError,
    ViralCaptionChunk,
    _resolve_bio_window_arg,
    _UnsetType,
)

__all__ = [
    "DEFAULT_HYPERFRAMES_TIMEOUT_S",
    "HYPERFRAMES_BIN_ENV",
    "build_hyperframes_overlay_html",
    "find_hyperframes_chrome",
    "find_hyperframes_cli",
    "find_vendored_gsap",
    "render_hyperframes_overlay_video",
]

HYPERFRAMES_BIN_ENV: Final[str] = "HAWEDIT_HYPERFRAMES_BIN"
HYPERFRAMES_WORKERS_ENV: Final[str] = "HAWEDIT_HYPERFRAMES_WORKERS"
DEFAULT_HYPERFRAMES_TIMEOUT_S: Final[float] = 240.0


def _optimal_hyperframes_workers() -> int:
    """Choose parallel Chromium render workers (overrideable via HAWEDIT_HYPERFRAMES_WORKERS)."""
    raw = os.environ.get(HYPERFRAMES_WORKERS_ENV, "").strip()
    if raw:
        try:
            return max(1, min(16, int(raw)))
        except ValueError:
            pass
    cpus = os.cpu_count() or 4
    return min(12, max(4, cpus // 4))


_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[3]
_DEFAULT_HYPERFRAMES_DIR: Final[Path] = _REPO_ROOT / "tools" / "hyperframes"
_NUM_EXTRACT_RE: Final[re.Pattern[str]] = re.compile(
    r"([0-9\u0660-\u0669\u06F0-\u06F9]+(?:\.[0-9\u0660-\u0669\u06F0-\u06F9]+)?)"
)
_DIGIT_TO_ASCII: Final[dict[int, int]] = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"
)
_UNSAFE_ASSET_FILENAME_RE: Final[re.Pattern[str]] = re.compile(
    r'[\x00-\x1f\x7f\\/"\'();{}\u2028\u2029]'
)
_RTL_SCRIPT_RE: Final[re.Pattern[str]] = re.compile(r"[\u0600-\u06FF\u0750-\u077F]")
# Transient Windows headless Chromium native-crash codes (0xC0000409 / 0xC0000005).
_TRANSIENT_CRASH_CODES: Final[frozenset[int]] = frozenset(
    {3221226505, -1073740791, 3221225477, -1073741819}
)


def _hyperframes_lock_path() -> Path:
    """Return a user-private runtime lockfile path (never a predictable shared /tmp path)."""
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app) / "hawedit" / "locks"
            if local_app
            else Path.home() / ".cache" / "hawedit" / "locks"
        )
        base.mkdir(parents=True, exist_ok=True)
        return base / "hawedit-hyperframes.lock"
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    getuid_fn = getattr(os, "getuid", None)
    if xdg and callable(getuid_fn):
        xdg_p = Path(xdg)
        try:
            st = xdg_p.lstat()
            if xdg_p.is_dir() and not xdg_p.is_symlink() and st.st_uid == int(getuid_fn()):
                base = xdg_p / "hawedit"
                base.mkdir(mode=0o700, parents=True, exist_ok=True)
                return base / "hawedit-hyperframes.lock"
        except OSError:
            pass
    base = Path.home() / ".cache" / "hawedit" / "locks"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    return base / "hawedit-hyperframes.lock"


def find_hyperframes_cli() -> Path | None:
    """Locate the pinned HyperFrames CLI entry point (`hyperframes.mjs` or `.cmd`/binary)."""
    env_override = os.environ.get(HYPERFRAMES_BIN_ENV, "").strip()
    if env_override:
        cand = Path(env_override)
        return cand if cand.is_file() else None

    mjs = _DEFAULT_HYPERFRAMES_DIR / "node_modules" / "hyperframes" / "bin" / "hyperframes.mjs"
    if mjs.is_file():
        return mjs

    bin_name = "hyperframes.cmd" if os.name == "nt" else "hyperframes"
    local_bin = _DEFAULT_HYPERFRAMES_DIR / "node_modules" / ".bin" / bin_name
    if local_bin.is_file():
        return local_bin

    found = shutil.which("hyperframes")
    return Path(found) if found else None


def find_vendored_gsap(cli_path: Path | None = None) -> Path | None:
    """Locate the vendored offline ``gsap.min.js`` shipped with HyperFrames."""
    roots: list[Path] = []
    if cli_path is not None:
        # .../node_modules/hyperframes/bin/hyperframes.mjs -> .../node_modules/hyperframes
        roots.append(cli_path.resolve().parent.parent)
    roots.append(_DEFAULT_HYPERFRAMES_DIR / "node_modules" / "hyperframes")
    for pkg_root in roots:
        vendor_npm = pkg_root / "dist" / "vendor" / "npm"
        if vendor_npm.is_dir():
            for cand in sorted(vendor_npm.glob("gsap@*/dist/gsap.min.js"), reverse=True):
                if cand.is_file():
                    return cand
    return None


_find_vendored_gsap = find_vendored_gsap


def find_hyperframes_chrome() -> Path | None:
    """Locate a usable Chrome/Chromium binary for HyperFrames headless rendering."""
    for env_key in ("CHROME_PATH", "PUPPETEER_EXECUTABLE_PATH", "HYPERFRAMES_CHROME_PATH"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw)
            return cand if cand.is_file() else None

    for name in ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return Path(found)

    candidates: list[Path] = []
    home = Path.home()
    if os.name == "nt":
        for root_env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(root_env, "").strip()
            if base:
                base_p = Path(base)
                candidates.extend(
                    (
                        base_p / "Google" / "Chrome" / "Application" / "chrome.exe",
                        base_p / "Chromium" / "Application" / "chrome.exe",
                        base_p / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    )
                )
        for cache_root in (
            home / ".hyperframes" / "browsers",
            home / ".cache" / "puppeteer",
            Path(os.environ.get("LOCALAPPDATA", str(home))) / "ms-playwright",
        ):
            if cache_root.is_dir():
                for exe in sorted(cache_root.rglob("chrome.exe"), reverse=True):
                    if exe.is_file():
                        return exe
    else:
        candidates.extend(
            (
                Path("/usr/bin/google-chrome"),
                Path("/usr/bin/google-chrome-stable"),
                Path("/usr/bin/chromium"),
                Path("/usr/bin/chromium-browser"),
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            )
        )
        for cache_root in (home / ".hyperframes" / "browsers", home / ".cache" / "puppeteer"):
            if cache_root.is_dir():
                for exe in sorted(cache_root.rglob("chrome"), reverse=True):
                    if exe.is_file() and os.access(exe, os.X_OK):
                        return exe

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _detect_content_icon(text: str) -> str:
    """Pick a semantic vector icon kind from Sorani/English topic cues."""
    low = text.lower()
    tokens = set(re.findall(r"[\u0600-\u06FF\u0750-\u077Fa-z0-9]+", low))
    if "؟" in low or "?" in low or bool(tokens & {"چییە", "بۆچی", "چۆن", "کێ", "کام", "کێیە"}):
        return "question"
    if any(k in low for k in ("کێشە", "خراپ", "مەترسی", "هەڵە", "ناتەوان", "ناکرێ", "زیان")):
        return "alert"
    if (
        any(
            k in low
            for k in ("ژیری", "دەستکرد", "گووگەڵ", "مێشک", "درایڤ", "تەکنەلۆژیا", "کۆمپیوتەر")
        )
        or "ai" in tokens
    ):
        return "brain"
    if any(k in low for k in ("%", "٪", "ڕێژە", "ئامار", "ژمارە", "بەراورد")):
        return "chart"
    if any(k in low for k in ("نهێنی", "گرنگ", "باشترین", "سەرنج", "یەکەم", "خێرا", "نوخبە")):
        return "flame"
    return "sparkle"


def _parse_stat_card(text_ckb: str) -> dict[str, Any]:
    """Parse ``'HERO | LABEL'``, ``'LIST:TITLE | a ;; b'``, or ``'VS:TITLE | a ;; b'``."""
    from hawedit.v8._card_wire import parse_card_wire

    card = parse_card_wire(text_ckb)
    if card.kind in ("checklist", "vs", "timeline"):
        return {
            "hero": card.title,
            "label": "",
            "is_stat": False,
            "is_pct": False,
            "nums": [],
            "bar_pct": None,
            "card_kind": card.kind,
            "items": list(card.items),
            "icon_kind": "check" if card.kind == "checklist" else "chart",
        }
    hero = card.title or (" · ".join(card.items) if card.items else "")
    label = " · ".join(card.items) if (card.title and card.items) else ""
    nums = [float(m.group(1).translate(_DIGIT_TO_ASCII)) for m in _NUM_EXTRACT_RE.finditer(hero)]
    is_pct = "%" in hero or "٪" in hero
    target_val = nums[-1] if nums else None
    # Only genuine percentages render a proportional progress gauge; ranks (#1) and ratios (24/7)
    # render a centered glowing accent divider so #1 never displays a misleading 8% sliver bar.
    bar_pct: float | None = (
        max(6.0, min(100.0, target_val)) if (is_pct and target_val is not None) else None
    )
    if bar_pct is not None:
        card_kind = "pct"
    elif nums:
        card_kind = "rank"
    else:
        card_kind = "insight"
    return {
        "hero": hero,
        "hero_is_rtl": _RTL_SCRIPT_RE.search(hero) is not None,
        "label": label,
        "is_stat": bool(label),
        "is_pct": is_pct,
        "nums": nums,
        "bar_pct": bar_pct,
        "card_kind": card_kind,
        "items": [],
        "icon_kind": _detect_content_icon(f"{hero} {label}".strip() or text_ckb.strip()),
    }


def _face_envelope_in_window(
    face_boxes_ms: Sequence[tuple[int, int, int, int]],
    start_ms: int,
    end_ms: int,
) -> tuple[int, int] | None:
    """Return ``(min_face_top_px, max_face_bottom_px)`` overlapping ``[start_ms, end_ms]``."""
    tops: list[int] = []
    bottoms: list[int] = []
    for fs, fe, ftop, fbot in face_boxes_ms:
        if fe > start_ms and fs < end_ms and fbot > ftop:
            tops.append(int(ftop))
            bottoms.append(int(fbot))
    if not tops:
        return None
    return min(tops), max(bottoms)


def _compute_face_safe_card_y(
    *,
    face_envelope: tuple[int, int] | None,
    card_height_px: int,
    y_center_px: int,
    canvas_height: int,
    preferred_zone: str,
    default_y: int,
    platform_y_shift_px: int = 0,
) -> int:
    """Choose a Y top coordinate strictly outside the speaker's face box and caption band."""
    if face_envelope is None:
        return max(0, min(max(0, canvas_height - card_height_px), default_y))
    face_top, face_bottom = face_envelope
    scale_y = canvas_height / 1920.0
    # Match resolveCaptionY() lower bound so cards never collide with shifted platform captions.
    min_cap_y = int(round(1290 * scale_y)) + platform_y_shift_px
    cap_y = min(max(y_center_px, min_cap_y), int(round(1420 * scale_y)) + platform_y_shift_px)
    cap_top = cap_y - int(round(150 * scale_y))
    cap_bottom = cap_y + int(round(135 * scale_y))
    top_safe_y = face_top - card_height_px - int(round(28 * scale_y))
    chest_safe_y = face_bottom + int(round(42 * scale_y))
    lower_safe_y = max(
        0,
        min(
            canvas_height - card_height_px - int(round(64 * scale_y)),
            cap_bottom + int(round(24 * scale_y)),
        ),
    )

    top_min = int(round(44 * scale_y))
    top_fits = top_safe_y >= top_min
    chest_fits = chest_safe_y + card_height_px <= cap_top - int(round(20 * scale_y))

    if preferred_zone == "top":
        if top_fits:
            return max(top_min, min(int(round(148 * scale_y)), top_safe_y))
        if chest_fits:
            return chest_safe_y
        return lower_safe_y

    # Preferred chest/mid zone: below chin first, then top headroom, then lower safe band.
    if chest_fits:
        return chest_safe_y
    if top_fits:
        return max(int(round(48 * scale_y)), min(int(round(210 * scale_y)), top_safe_y))
    return lower_safe_y


def _build_overlay_payload(
    chunks: Sequence[ViralCaptionChunk],
    *,
    duration_ms: int,
    hook_title_ckb: str | None,
    visual_interrupts: Sequence[tuple[int, int, str, str]],
    style: ClientStylePreset,
    speaker_bio: tuple[str, str | None] | None,
    end_card: tuple[str, str | None, str | None] | None,
    fps: float,
    width: int,
    height: int,
    y_center_px: int,
    hook_y_top_px: float,
    split_screen_windows_ms: Sequence[tuple[int, int]],
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    cold_open_end_ms: int | None,
    progress_bar: bool = True,
    platform_profile: PlatformProfile = "reels",
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> dict[str, Any]:
    if isinstance(fps, bool) or not math.isfinite(fps) or fps <= 0.0:
        raise TikTokSubtitleError(f"fps must be a finite positive number, got {fps!r}")
    if isinstance(hook_y_top_px, bool) or not math.isfinite(hook_y_top_px):
        raise TikTokSubtitleError(f"hook_y_top_px must be finite, got {hook_y_top_px!r}")
    exclusions = PLATFORM_UI_EXCLUSIONS.get(platform_profile)
    if exclusions is None:
        raise TikTokSubtitleError(f"Unsupported platform_profile: {platform_profile!r}")
    bot_norm = min(
        (float(e.box[1]) for e in exclusions if float(e.box[3]) >= 0.99 and float(e.box[1]) > 0.5),
        default=0.80,
    )
    top_norm = max(
        (float(e.box[3]) for e in exclusions if float(e.box[1]) <= 0.05 and float(e.box[3]) < 0.5),
        default=0.06,
    )
    right_norm = min(
        (float(e.box[0]) for e in exclusions if float(e.box[0]) >= 0.5 and float(e.box[2]) >= 0.95),
        default=1.0,
    )
    scale_w = min(1.0, float(width) / 1080.0)
    left_safe = 64.0 * scale_w
    right_safe = min(float(width) - 64.0 * scale_w, right_norm * float(width) - 24.0 * scale_w)
    if right_safe <= left_safe + 48.0:
        left_safe = 24.0 * scale_w
        right_safe = max(left_safe + 48.0, float(width) - 24.0 * scale_w)
    caption_left_px = int(round(left_safe))
    caption_right_px = max(caption_left_px, int(round(float(width) - right_safe)))
    caption_max_w_px = max(48, int(round((right_safe - left_safe) / 1.07)))
    platform_shift_norm = bot_norm - 0.80
    platform_y_shift_px = int(round(platform_shift_norm * height))
    scale_y = height / 1920.0

    caption_rtl_samples: list[str] = [w.text for ch in chunks for w in ch.words if w.text.strip()]
    if caption_rtl_samples:
        rtl_samples = caption_rtl_samples
    else:
        rtl_samples = []
        if hook_title_ckb and hook_title_ckb.strip():
            rtl_samples.append(hook_title_ckb)
        for _s_ms, _e_ms, iv_txt, _pos in visual_interrupts:
            if iv_txt and iv_txt.strip():
                rtl_samples.append(iv_txt)
        if speaker_bio:
            if speaker_bio[0] and speaker_bio[0].strip():
                rtl_samples.append(speaker_bio[0])
            if speaker_bio[1] and speaker_bio[1].strip():
                rtl_samples.append(speaker_bio[1])
        if end_card:
            if end_card[0] and end_card[0].strip():
                rtl_samples.append(end_card[0])
            if end_card[1] and end_card[1].strip():
                rtl_samples.append(end_card[1])
    doc_rtl = (
        any(_RTL_SCRIPT_RE.search(s) is not None for s in rtl_samples) if rtl_samples else True
    )

    # Resolve HookTitle Y first so caption saliency avoidance uses the real banner box.
    # On split-screen frames JS already moves the banner to y=68, so DATA.hook.y_top_px
    # only governs non-split frames and must stay strictly clear of the caption band.
    co_end = int(cold_open_end_ms) if cold_open_end_ms and cold_open_end_ms > 0 else 0
    hook_end_ms = 0
    hook_data: dict[str, Any] | None = None
    if hook_title_ckb and hook_title_ckb.strip():
        hook_text = hook_title_ckb.strip()
        hook_end_ms = (
            min(duration_ms, max(2_800, co_end + 1_100)) if co_end else min(duration_ms, 3_000)
        )
        hook_card_h = int(round((188 if len(hook_text) > 24 else 136) * scale_y))
        cap_top_est = min(
            max(y_center_px, int(round(1290 * scale_y)) + platform_y_shift_px),
            int(round(1420 * scale_y)) + platform_y_shift_px,
        ) - int(round(150 * scale_y))
        min_hook_y = int(round(76 * scale_y))
        max_non_overlap_y = max(min_hook_y, cap_top_est - hook_card_h - int(round(24 * scale_y)))
        non_split_end = min(
            (s for s, e in split_screen_windows_ms if 0 <= s < hook_end_ms and e > s),
            default=hook_end_ms,
        )
        hook_env = (
            _face_envelope_in_window(face_boxes_ms, 0, non_split_end) if non_split_end > 0 else None
        )
        if hook_env is not None:
            resolved_hook_y = _compute_face_safe_card_y(
                face_envelope=hook_env,
                card_height_px=hook_card_h,
                y_center_px=y_center_px,
                canvas_height=height,
                preferred_zone="top",
                default_y=int(min(max(float(min_hook_y), hook_y_top_px), float(max_non_overlap_y))),
                platform_y_shift_px=platform_y_shift_px,
            )
        else:
            resolved_hook_y = (
                int(round(148 * scale_y))
                if co_end > 0
                else int(min(max(float(min_hook_y), hook_y_top_px), float(max_non_overlap_y)))
            )
        # Keep split-screen hooks in the top safe band (110..240 px at 1920p) above the
        # top-pane forehead, never snapping low onto bottom-pane eyes (~1325 px).
        safe_top_floor = int(round(SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX * scale_y))
        top_band_ceil = int(round(240.0 * scale_y))
        platform_top_y = int(round((top_norm * float(height)) + 8.0 * scale_y))
        min_split_top = max(safe_top_floor, platform_top_y)
        if hook_y_top_px < float(height) * 0.45:
            split_hook_y = max(min_split_top, min(int(round(hook_y_top_px)), top_band_ceil))
        else:
            split_hook_y = min(top_band_ceil, min_split_top)
        hook_data = {
            "text": hook_text,
            "start_ms": 0,
            "end_ms": hook_end_ms,
            "y_top_px": resolved_hook_y,
            "split_y_top_px": split_hook_y,
            "icon_kind": _detect_content_icon(hook_text),
        }

    hf_hook_box = (
        (
            0,
            hook_end_ms,
            max(0, int(hook_data["y_top_px"])),
            min(height, int(hook_data["y_top_px"]) + int(round(200 * scale_y))),
        )
        if hook_data is not None and hook_end_ms > 0
        else None
    )
    hf_cap_half = int(round(115 * scale_y))
    hf_hook_collides = (
        hf_hook_box is not None
        and min(y_center_px + hf_cap_half, hf_hook_box[3])
        - max(y_center_px - hf_cap_half, hf_hook_box[2])
        > 0
    )
    chunk_safe_ys: tuple[int, ...] = ()
    if (protected_boxes_ms or hf_hook_collides) and chunks:
        from hawedit.visual_saliency import resolve_chunk_safe_y_centers

        eff_hf_protected = (
            (*protected_boxes_ms, hf_hook_box)
            if (hf_hook_collides and hf_hook_box is not None)
            else protected_boxes_ms
        )
        hf_avoid: list[tuple[int, int, int, int]] = list(face_boxes_ms)
        if hf_hook_box is not None and not hf_hook_collides:
            hf_avoid.append(hf_hook_box)
        # Pass split_screen_windows_ms=() here because HyperFrames JS handles split-screen
        # frame-accurately via resolveCaptionY(tMs, isSplit); passing split windows would leak
        # safe_y_px=height//2 onto non-split frames of partially overlapping chunks.
        chunk_safe_ys = resolve_chunk_safe_y_centers(
            chunks,
            y_center_px=y_center_px,
            height=height,
            duration_ms=duration_ms,
            has_end_card=end_card is not None,
            split_screen_windows_ms=(),
            protected_boxes_ms=eff_hf_protected,
            avoid_boxes_ms=hf_avoid,
            platform_profile=platform_profile,
        )
    chunk_items: list[dict[str, Any]] = []
    for idx, ch in enumerate(chunks):
        item: dict[str, Any] = {
            "start_ms": int(ch.start_ms),
            "end_ms": int(ch.end_ms),
            "is_rtl": any(_RTL_SCRIPT_RE.search(w.text) is not None for w in ch.words),
            "words": [
                {
                    "text": w.text,
                    "start_ms": int(w.start_ms),
                    "end_ms": int(w.end_ms),
                    "is_power": bool(w.is_power_word),
                }
                for w in ch.words
            ],
        }
        if idx < len(chunk_safe_ys) and chunk_safe_ys[idx] != y_center_px:
            item["safe_y_px"] = int(chunk_safe_ys[idx])
        chunk_items.append(item)

    interrupt_items: list[dict[str, Any]] = []
    for s_ms, e_ms, text_ckb, pos in visual_interrupts:
        if e_ms <= s_ms or not text_ckb.strip():
            continue
        parsed = _parse_stat_card(text_ckb)
        if not parsed["hero"] and not parsed["label"] and not parsed["items"]:
            continue
        kind = str(parsed["card_kind"])
        is_chest_card = kind in ("insight", "checklist", "vs")
        card_h_1920 = (
            248
            if kind == "checklist"
            else (214 if kind == "vs" else (152 if kind == "insight" else 258))
        )
        card_h = max(1, int(round(card_h_1920 * scale_y)))
        pos_clean = str(pos).strip().lower()
        pos_norm = (
            pos_clean
            if pos_clean in ("top", "chest", "lower_chest", "upper_left", "upper_right")
            else "top"
        )
        if pos_norm in ("upper_left", "upper_right"):
            ul_top = (
                int(round(top_norm * float(height) + 34.0 * scale_y))
                if platform_profile != "generic"
                else int(round(98.0 * scale_y))
            )
            iv_y = max(8, min(max(8, height - card_h - 16), ul_top))
        elif pos_norm == "lower_chest":
            default_y = int(round(1040 * scale_y))
            iv_y = _compute_face_safe_card_y(
                face_envelope=_face_envelope_in_window(face_boxes_ms, int(s_ms), int(e_ms)),
                card_height_px=card_h,
                y_center_px=y_center_px,
                canvas_height=height,
                preferred_zone="chest",
                default_y=default_y,
                platform_y_shift_px=platform_y_shift_px,
            )
        else:
            default_y_1920 = (950 if is_chest_card else 920) if pos_norm == "chest" else 190
            default_y = int(round(default_y_1920 * scale_y))
            iv_y = _compute_face_safe_card_y(
                face_envelope=_face_envelope_in_window(face_boxes_ms, int(s_ms), int(e_ms)),
                card_height_px=card_h,
                y_center_px=y_center_px,
                canvas_height=height,
                preferred_zone=pos_norm,
                default_y=default_y,
                platform_y_shift_px=platform_y_shift_px,
            )
        interrupt_items.append(
            {
                "start_ms": int(s_ms),
                "end_ms": int(e_ms),
                "text": text_ckb.strip(),
                "position": pos_norm,
                "y_top_px": int(iv_y),
                **parsed,
            }
        )

    bio_data: dict[str, Any] | None = None
    if speaker_bio and speaker_bio[0] and speaker_bio[0].strip():
        if speaker_bio_window_ms is None:
            bio_data = None
        elif isinstance(speaker_bio_window_ms, _UnsetType):
            # Never overlap HookTitle in the upper band: enter 350 ms after HookTitle exits.
            bio_start = max(hook_end_ms + 350, 2_800) if hook_end_ms > 0 else 2_800
            bio_end = min(duration_ms - 1_500, bio_start + 3_800)
            if bio_end > bio_start + 800:
                bio_data = {
                    "name": speaker_bio[0].strip(),
                    "role": (speaker_bio[1] or "").strip(),
                    "start_ms": bio_start,
                    "end_ms": bio_end,
                }
        else:
            resolved_bio_win = _resolve_bio_window_arg(
                speaker_bio_window_ms, duration_ms=duration_ms
            )
            if resolved_bio_win is not None:
                bio_s = (
                    max(resolved_bio_win[0], hook_end_ms + 350)
                    if hook_end_ms > 0
                    else resolved_bio_win[0]
                )
                bio_e = resolved_bio_win[1]
                if bio_e > bio_s + 800:
                    bio_data = {
                        "name": speaker_bio[0].strip(),
                        "role": (speaker_bio[1] or "").strip(),
                        "start_ms": bio_s,
                        "end_ms": bio_e,
                    }

    end_card_data: dict[str, Any] | None = None
    if end_card and end_card[0] and end_card[0].strip() and duration_ms >= END_CARD_DURATION_MS:
        end_dur = min(duration_ms, max(END_CARD_DURATION_MS, 2_400))
        end_start = max(0, duration_ms - end_dur)
        end_y = _compute_face_safe_card_y(
            face_envelope=_face_envelope_in_window(face_boxes_ms, end_start, duration_ms),
            card_height_px=max(1, int(round(116 * scale_y))),
            y_center_px=y_center_px,
            canvas_height=height,
            preferred_zone="top",
            default_y=int(round(120 * scale_y)),
            platform_y_shift_px=platform_y_shift_px,
        )
        end_card_data = {
            "title": end_card[0].strip(),
            "subtitle": (end_card[1] or "").strip(),
            "handle": (end_card[2] or "").strip(),
            "start_ms": end_start,
            "end_ms": duration_ms,
            "y_top_px": int(end_y),
        }

    pill_bg_hex = style.active_pill_hex or "#FFE500"
    # Keep dark-glass pills (luxury_minimal #161820, broadcast_news #102446) on active words,
    # while guaranteeing a WCAG-AA (>= 4.5:1) luminous --accent on dark glass UI chrome.
    accent_hex = next(
        (
            cand
            for cand in (pill_bg_hex, style.progress_bar_hex, style.hook_border_hex, "#FFD700")
            if cand and wcag_contrast_ratio(cand, "#0E121B") >= 4.5
        ),
        "#FFD700",
    )
    accent_ink_hex = pick_contrasting_ink(accent_hex, dark_hex="#090B10", light_hex="#FFFFFF")
    active_ink_hex = style.active_text_hex or "#090B10"
    power_hex = style.power_pill_hex or "#B8FF2E"
    power_ink_hex = style.power_text_hex or "#070B0A"
    inactive_ink_hex = style.inactive_text_hex or "#FFFFFF"
    inactive_outline_hex = style.inactive_outline_hex or "#07090F"
    progress_hex = style.progress_bar_hex or accent_hex
    pill_border_hex = style.active_pill_border_hex or accent_hex
    beat_markers_pct = [
        round(max(2.0, min(98.0, (iv["start_ms"] / float(max(1, duration_ms))) * 100.0)), 2)
        for iv in interrupt_items
    ]
    return {
        "duration_ms": int(duration_ms),
        "fps": float(fps),
        "width": int(width),
        "height": int(height),
        "y_center_px": int(y_center_px),
        "platform_profile": platform_profile,
        "platform_y_shift_px": int(round(platform_shift_norm * float(height))),
        "platform_top_px": int(round(top_norm * float(height))),
        "platform_bot_px": int(round(bot_norm * float(height))),
        "doc_rtl": doc_rtl,
        "caption_left_px": caption_left_px,
        "caption_right_px": caption_right_px,
        "caption_max_w_px": caption_max_w_px,
        "pill_bg_hex": pill_bg_hex,
        "accent_hex": accent_hex,
        "accent_ink_hex": accent_ink_hex,
        "active_ink_hex": active_ink_hex,
        "power_hex": power_hex,
        "power_ink_hex": power_ink_hex,
        "inactive_ink_hex": inactive_ink_hex,
        "inactive_outline_hex": inactive_outline_hex,
        "progress_hex": progress_hex,
        "pill_border_hex": pill_border_hex,
        "beat_markers_pct": beat_markers_pct,
        "chunks": chunk_items,
        "interrupts": interrupt_items,
        "hook": hook_data,
        "speaker_bio": bio_data,
        "end_card": end_card_data,
        "split_windows": [[int(s), int(e)] for s, e in split_screen_windows_ms if e > s],
        "face_boxes": [
            [int(s), int(e), int(ft), int(fb)]
            for s, e, ft, fb in face_boxes_ms
            if e > s and fb > ft
        ],
        "protected_boxes": [
            [int(s), int(e), int(pt), int(pb)]
            for s, e, pt, pb in protected_boxes_ms
            if e > s and pb > pt
        ],
        "cold_open_end_ms": co_end,
        "progress_bar": bool(progress_bar),
    }


def _hex_to_rgb_triplet(hex_color: str, *, fallback: str = "255, 229, 0") -> str:
    """Convert '#RRGGBB' into CSS 'R, G, B' triplet for preset-coherent rgba() glows."""
    s = hex_color.strip().lstrip("#")
    if len(s) == 6:
        try:
            return f"{int(s[0:2], 16)}, {int(s[2:4], 16)}, {int(s[4:6], 16)}"
        except ValueError:
            pass
    return fallback


def build_hyperframes_overlay_html(
    chunks: Sequence[ViralCaptionChunk],
    *,
    duration_ms: int,
    font_filename: str = "Vazirmatn.ttf",
    gsap_filename: str = "gsap.min.js",
    hook_title_ckb: str | None = None,
    visual_interrupts: Sequence[tuple[int, int, str, str]] = (),
    style_preset: ClientStylePreset | str | None = None,
    speaker_bio: tuple[str, str | None] | None = None,
    end_card: tuple[str, str | None, str | None] | None = None,
    fps: float = 25.0,
    width: int = 1080,
    height: int = 1920,
    y_center_px: int = DEFAULT_Y_CENTER_PX,
    hook_y_top_px: float = 160.0,
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    cold_open_end_ms: int | None = None,
    progress_bar: bool = True,
    platform_profile: PlatformProfile = "reels",
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> str:
    """Build a self-contained deterministic HyperFrames HTML/CSS/JS Kurdish overlay document."""
    if duration_ms <= 0:
        raise TikTokSubtitleError(f"duration_ms must be positive, got {duration_ms}")
    if width <= 0 or height <= 0:
        raise TikTokSubtitleError(f"Invalid canvas dimensions {width}x{height}")
    if isinstance(fps, bool) or not math.isfinite(fps) or fps <= 0.0:
        raise TikTokSubtitleError(f"fps must be a finite positive number, got {fps!r}")
    for asset_label, asset_name in (
        ("font_filename", font_filename),
        ("gsap_filename", gsap_filename),
    ):
        if (
            not isinstance(asset_name, str)
            or not asset_name.strip()
            or ".." in asset_name
            or _UNSAFE_ASSET_FILENAME_RE.search(asset_name) is not None
        ):
            raise TikTokSubtitleError(f"Invalid {asset_label}: {asset_name!r}")

    style = resolve_client_style_preset(style_preset)
    payload = _build_overlay_payload(
        chunks,
        duration_ms=duration_ms,
        hook_title_ckb=hook_title_ckb,
        visual_interrupts=visual_interrupts,
        style=style,
        speaker_bio=speaker_bio,
        end_card=end_card,
        fps=fps,
        width=width,
        height=height,
        y_center_px=y_center_px,
        hook_y_top_px=hook_y_top_px,
        split_screen_windows_ms=split_screen_windows_ms,
        face_boxes_ms=face_boxes_ms,
        protected_boxes_ms=protected_boxes_ms,
        cold_open_end_ms=cold_open_end_ms,
        progress_bar=progress_bar,
        platform_profile=platform_profile,
        speaker_bio_window_ms=speaker_bio_window_ms,
    )
    duration_s = f"{duration_ms / 1000.0:.3f}"
    # Escape HTML-significant & JS line-terminator sequences inside embedded <script> JSON.
    data_json = (
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    safe_font = html.escape(font_filename, quote=True)
    safe_gsap = html.escape(gsap_filename, quote=True)
    pill_bg = html.escape(payload["pill_bg_hex"], quote=True)
    accent = html.escape(payload["accent_hex"], quote=True)
    accent_rgb = _hex_to_rgb_triplet(payload["accent_hex"], fallback="255, 229, 0")
    accent_ink = html.escape(payload["accent_ink_hex"], quote=True)
    active_ink = html.escape(payload["active_ink_hex"], quote=True)
    power = html.escape(payload["power_hex"], quote=True)
    power_rgb = _hex_to_rgb_triplet(payload["power_hex"], fallback="184, 255, 46")
    power_ink = html.escape(payload["power_ink_hex"], quote=True)
    inactive_ink = html.escape(payload["inactive_ink_hex"], quote=True)
    inactive_outline = html.escape(payload["inactive_outline_hex"], quote=True)
    progress_hex = html.escape(payload["progress_hex"], quote=True)
    pill_border = html.escape(payload["pill_border_hex"], quote=True)

    doc_rtl = bool(payload["doc_rtl"])
    doc_lang = "ckb" if doc_rtl else "en"
    doc_dir = "rtl" if doc_rtl else "ltr"

    return _HYPERFRAMES_OVERLAY_TEMPLATE.format(
        doc_lang=doc_lang,
        doc_dir=doc_dir,
        width=width,
        height=height,
        caption_left_px=payload["caption_left_px"],
        caption_right_px=payload["caption_right_px"],
        caption_max_w_px=payload["caption_max_w_px"],
        safe_gsap=safe_gsap,
        safe_font=safe_font,
        pill_bg=pill_bg,
        accent=accent,
        accent_rgb=accent_rgb,
        accent_ink=accent_ink,
        active_ink=active_ink,
        power=power,
        power_rgb=power_rgb,
        power_ink=power_ink,
        inactive_ink=inactive_ink,
        inactive_outline=inactive_outline,
        progress_hex=progress_hex,
        pill_border=pill_border,
        hook_layout=html.escape(style.hook_layout, quote=True),
        y_center_px=y_center_px,
        duration_s=duration_s,
        fps=fps,
        data_json=data_json,
    )


_HYPERFRAMES_OVERLAY_TEMPLATE: Final[str] = """<!doctype html>
<html lang="{doc_lang}" dir="{doc_dir}">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width={width}, height={height}" />
    <script src="./{safe_gsap}"></script>
    <style>
      @font-face {{
        font-family: "HawEditKurdish";
        src: url("./{safe_font}") format("truetype");
        font-weight: 100 900;
        font-style: normal;
        font-display: block;
      }}
      :root {{
        --pill-bg: {pill_bg};
        --accent: {accent};
        --accent-rgb: {accent_rgb};
        --accent-ink: {accent_ink};
        --active-ink: {active_ink};
        --power: {power};
        --power-rgb: {power_rgb};
        --power-ink: {power_ink};
        --ink: {inactive_ink};
        --ink-outline: {inactive_outline};
        --progress: {progress_hex};
        --pill-border: {pill_border};
        --glass: rgba(10, 14, 22, 0.88);
        --glass-border: rgba(var(--accent-rgb), 0.58);
      }}
      * {{
        margin: 0;
        padding: 0;
        box-sizing: border-box;
      }}
      html,
      body {{
        width: {width}px;
        height: {height}px;
        overflow: hidden;
        background: transparent !important;
        font-family: "HawEditKurdish";
        -webkit-font-smoothing: antialiased;
        text-rendering: geometricPrecision;
      }}
      #root {{
        position: relative;
        width: {width}px;
        height: {height}px;
        background: transparent !important;
        direction: {doc_dir};
      }}
      /* 0. Luminous Top Progress Bar, Caption Scrim & Cold-Open Editorial Flash */
      #progress-track {{
        position: absolute;
        top: 0;
        left: 0;
        width: 100%;
        height: 8px;
        background: rgba(8, 12, 20, 0.36);
        direction: ltr;
        pointer-events: none;
        z-index: 40;
      }}
      #progress-fill {{
        height: 100%;
        width: 0%;
        border-radius: 0 999px 999px 0;
        background: linear-gradient(90deg, var(--progress), var(--accent));
        box-shadow: 0 0 18px rgba(var(--accent-rgb), 0.85), 0 2px 8px rgba(0, 0, 0, 0.55);
      }}
      .beat-marker {{
        position: absolute;
        top: 50%;
        width: 8px;
        height: 8px;
        border-radius: 999px;
        transform: translate(-50%, -50%);
        background: rgba(255, 255, 255, 0.72);
        box-shadow: 0 0 8px rgba(0, 0, 0, 0.65);
        pointer-events: none;
      }}
      #split-scrim {{
        position: absolute;
        left: 0;
        right: 0;
        top: 50%;
        height: 320px;
        transform: translateY(-50%);
        background: linear-gradient(
          to bottom,
          rgba(6, 10, 18, 0) 0%,
          rgba(6, 10, 18, 0.56) 36%,
          rgba(6, 10, 18, 0.60) 50%,
          rgba(6, 10, 18, 0.56) 64%,
          rgba(6, 10, 18, 0) 100%
        );
        pointer-events: none;
        opacity: 0;
        z-index: 6;
      }}
      #caption-scrim {{
        position: absolute;
        left: 0;
        right: 0;
        bottom: 0;
        height: 620px;
        background: linear-gradient(
          to top,
          rgba(6, 10, 18, 0.56) 0%,
          rgba(6, 10, 18, 0.22) 42%,
          rgba(6, 10, 18, 0) 100%
        );
        pointer-events: none;
        opacity: 0;
        z-index: 5;
      }}
      #cut-flash {{
        position: absolute;
        left: 0;
        right: 0;
        top: 0;
        height: 10px;
        background: linear-gradient(
          90deg,
          transparent 0%,
          rgba(var(--accent-rgb), 0.95) 25%,
          rgba(255, 250, 220, 1.0) 50%,
          rgba(var(--accent-rgb), 0.95) 75%,
          transparent 100%
        );
        box-shadow: 0 0 28px rgba(var(--accent-rgb), 0.85), 0 4px 20px rgba(255, 248, 200, 0.45);
        pointer-events: none;
        opacity: 0;
        transform: scaleX(0.2);
        z-index: 50;
      }}
      /* 1. Kinetic Hook Banner (upper safe band, frosted dark glass + gold edge + sheen) */
      #hook-wrap {{
        position: absolute;
        left: 64px;
        right: 64px;
        top: 148px;
        display: flex;
        justify-content: center;
        pointer-events: none;
        opacity: 0;
        will-change: transform, opacity;
        z-index: 25;
      }}
      #hook-card {{
        position: relative;
        overflow: hidden;
        display: inline-flex;
        align-items: center;
        gap: 18px;
        max-width: 940px;
        padding: 20px 36px 24px;
        border-radius: 24px;
        background: linear-gradient(135deg, rgba(10, 13, 22, 0.94), rgba(22, 27, 42, 0.88));
        border: 2px solid var(--pill-border);
        box-shadow: 0 20px 54px rgba(0, 0, 0, 0.62), inset 0 1px 0 rgba(255, 255, 255, 0.18);
      }}
      #hook-underline {{
        position: absolute;
        bottom: 0;
        right: 0;
        height: 5px;
        width: 0%;
        background: linear-gradient(270deg, var(--progress), var(--accent));
        box-shadow: 0 0 16px rgba(var(--accent-rgb), 0.72);
        pointer-events: none;
      }}
      [dir="ltr"] #hook-underline {{
        right: auto;
        left: 0;
        background: linear-gradient(90deg, var(--progress), var(--accent));
      }}
      .card-sheen {{
        position: absolute;
        top: -20%;
        bottom: -20%;
        width: 44%;
        left: -60%;
        background: linear-gradient(
          110deg,
          transparent 20%,
          rgba(255, 255, 255, 0.22) 50%,
          transparent 80%
        );
        pointer-events: none;
      }}
      #hook-rail {{
        width: 8px;
        align-self: stretch;
        border-radius: 6px;
        background: linear-gradient(180deg, var(--accent), var(--progress));
        box-shadow: 0 0 18px rgba(var(--accent-rgb), 0.55);
        flex-shrink: 0;
      }}
      #hook-icon {{
        width: 48px;
        height: 48px;
        border-radius: 14px;
        background: rgba(var(--accent-rgb), 0.16);
        border: 1.5px solid rgba(var(--accent-rgb), 0.58);
        display: inline-flex;
        align-items: center;
        justify-content: center;
        flex-shrink: 0;
        box-shadow: 0 0 18px rgba(var(--accent-rgb), 0.34);
      }}
      #hook-card.hook-layout-editorial_ribbon {{
        border-radius: 14px;
        padding: 18px 28px 20px 32px;
        border: 1.5px solid rgba(var(--accent-rgb), 0.45);
        background: linear-gradient(135deg, rgba(11, 15, 24, 0.94), rgba(20, 26, 40, 0.90));
      }}
      #hook-card.hook-layout-editorial_ribbon #hook-rail {{
        width: 9px;
        border-radius: 5px;
      }}
      #hook-card.hook-layout-editorial_ribbon #hook-icon {{
        display: none;
      }}
      #hook-card.hook-layout-kinetic_headline {{
        background: transparent;
        border: none;
        box-shadow: none;
        padding: 10px 24px 22px;
        border-radius: 0;
        overflow: visible;
      }}
      #hook-card.hook-layout-kinetic_headline #hook-rail,
      #hook-card.hook-layout-kinetic_headline #hook-icon,
      #hook-card.hook-layout-kinetic_headline #hook-sheen {{
        display: none;
      }}
      #hook-card.hook-layout-kinetic_headline #hook-text {{
        font-size: 62px;
        -webkit-text-stroke: 2.5px rgba(8, 8, 12, 0.92);
        paint-order: stroke fill;
        text-shadow: 0 6px 24px rgba(0, 0, 0, 0.92), 0 2px 6px rgba(0, 0, 0, 0.95);
      }}
      #hook-card.hook-layout-kinetic_headline #hook-underline {{
        height: 9px;
        border-radius: 5px;
        bottom: 4px;
      }}
      #hook-text {{
        color: #ffffff;
        font-size: 56px;
        font-weight: 800;
        line-height: 1.32;
        text-align: center;
        text-shadow: 0 3px 12px rgba(0, 0, 0, 0.65);
      }}
      /* 2. Animated Broadcast Stat Card (Hero counter + progress bar + Sorani label) */
      #stat-wrap {{
        position: absolute;
        left: 64px;
        right: 64px;
        top: 1020px;
        display: flex;
        justify-content: center;
        pointer-events: none;
        opacity: 0;
        will-change: transform, opacity;
      }}
      #stat-wrap.pos-upper_left {{
        left: 4.5%;
        right: auto;
        width: 37%;
        justify-content: left;
      }}
      #stat-wrap.pos-upper_right {{
        left: auto;
        right: 4.5%;
        width: 37%;
        justify-content: right;
      }}
      #stat-wrap.pos-upper_left #stat-card,
      #stat-wrap.pos-upper_right #stat-card {{
        min-width: 240px;
        max-width: 100%;
        padding: 14px 20px 16px;
        border-radius: 18px;
      }}
      #stat-wrap.pos-upper_left #stat-hero,
      #stat-wrap.pos-upper_right #stat-hero {{
        font-size: 52px;
      }}
      #stat-wrap.pos-upper_left #stat-label,
      #stat-wrap.pos-upper_right #stat-label,
      #stat-wrap.pos-upper_left #stat-insight-text,
      #stat-wrap.pos-upper_right #stat-insight-text {{
        font-size: 32px;
      }}
      #stat-wrap.pos-lower_chest #stat-card {{
        max-width: 780px;
      }}
      #stat-card {{
        min-width: 560px;
        max-width: 900px;
        padding: 26px 40px 28px;
        border-radius: 28px;
        background: linear-gradient(145deg, rgba(10, 14, 22, 0.92), rgba(22, 27, 42, 0.86));
        border: 2px solid var(--glass-border);
        box-shadow: 0 24px 60px rgba(0, 0, 0, 0.58), inset 0 1px 0 rgba(255, 255, 255, 0.16);
        text-align: center;
        position: relative;
        overflow: hidden;
      }}
      #stat-top-glow {{
        position: absolute;
        top: 0;
        left: 16%;
        right: 16%;
        height: 4px;
        border-radius: 4px;
        background: linear-gradient(90deg, transparent, var(--accent), transparent);
      }}
      #stat-hero-row {{
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 24px;
        direction: ltr;
      }}
      #stat-ring-svg {{
        width: 112px;
        height: 112px;
        flex-shrink: 0;
        display: none;
        filter: drop-shadow(0 0 14px rgba(var(--accent-rgb), 0.45));
      }}
      #stat-ring-bg {{
        fill: none;
        stroke: rgba(255, 255, 255, 0.14);
        stroke-width: 10;
      }}
      #stat-ring-fg {{
        fill: none;
        stroke: var(--accent);
        stroke-width: 10;
        stroke-linecap: round;
        stroke-dasharray: 289.03;
        stroke-dashoffset: 289.03;
        transform: rotate(-90deg);
        transform-origin: 60px 60px;
      }}
      #stat-spark-svg {{
        width: 58px;
        height: 58px;
        flex-shrink: 0;
        display: none;
        filter: drop-shadow(0 0 14px rgba(var(--accent-rgb), 0.65));
      }}
      #stat-hero {{
        direction: rtl;
        unicode-bidi: isolate;
        font-size: 92px;
        font-weight: 900;
        line-height: 1.05;
        letter-spacing: 0;
        color: var(--accent);
        text-shadow: 0 4px 24px rgba(var(--accent-rgb), 0.38), 0 4px 10px rgba(0, 0, 0, 0.7);
      }}
      #stat-hero.hero-ltr {{
        direction: ltr;
        letter-spacing: -0.02em;
      }}
      #stat-hero.hero-rtl {{
        direction: rtl;
        letter-spacing: 0;
      }}
      #stat-card.mode-insight {{
        min-width: 0;
        width: fit-content;
        max-width: 920px;
        padding: 20px 32px 22px 38px;
        border-radius: 24px;
        text-align: start;
        display: inline-flex;
        align-items: center;
        gap: 20px;
      }}
      #stat-card.mode-insight #stat-hero-row {{
        display: none;
      }}
      #stat-insight-icon {{
        width: 52px;
        height: 52px;
        border-radius: 14px;
        background: rgba(var(--accent-rgb), 0.14);
        border: 1.5px solid rgba(var(--accent-rgb), 0.52);
        display: none;
        align-items: center;
        justify-content: center;
        flex-shrink: 0;
        box-shadow: 0 0 20px rgba(var(--accent-rgb), 0.28);
      }}
      #stat-card.mode-insight #stat-insight-icon {{
        display: flex;
      }}
      #stat-insight-body {{
        display: none;
        flex-direction: column;
        gap: 4px;
      }}
      #stat-card.mode-insight #stat-insight-body {{
        display: flex;
      }}
      #stat-insight-kicker {{
        font-size: 28px;
        font-weight: 800;
        color: var(--accent);
        letter-spacing: 0;
      }}
      #stat-insight-text {{
        font-size: 46px;
        font-weight: 800;
        line-height: 1.28;
        color: #ffffff;
        text-shadow: 0 3px 12px rgba(0, 0, 0, 0.7);
      }}
      /* 2b. Animated Kinetic Checklist, VS Comparison & Timeline Cards */
      #stat-card.mode-checklist,
      #stat-card.mode-vs,
      #stat-card.mode-timeline {{
        min-width: 680px;
        max-width: 920px;
        padding: 22px 34px 26px;
        border-radius: 26px;
        text-align: start;
      }}
      #stat-card.mode-checklist #stat-hero-row,
      #stat-card.mode-vs #stat-hero-row,
      #stat-card.mode-timeline #stat-hero-row {{
        display: none;
      }}
      #stat-checklist {{
        display: none;
        flex-direction: column;
        gap: 14px;
      }}
      #stat-card.mode-checklist #stat-checklist {{
        display: flex;
      }}
      #stat-list-kicker,
      #stat-vs-kicker,
      #stat-tl-kicker {{
        font-size: 28px;
        font-weight: 800;
        color: var(--accent);
        letter-spacing: 0;
        margin-bottom: 2px;
      }}
      .chk-row {{
        display: flex;
        align-items: center;
        gap: 16px;
        padding: 10px 18px;
        border-radius: 16px;
        background: rgba(255, 255, 255, 0.06);
        border: 1px solid rgba(255, 255, 255, 0.12);
        will-change: transform, opacity;
      }}
      .chk-badge {{
        width: 38px;
        height: 38px;
        border-radius: 999px;
        background: linear-gradient(135deg, var(--power), #4ade80);
        color: #090b10;
        font-size: 24px;
        font-weight: 900;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        flex-shrink: 0;
        box-shadow: 0 0 16px rgba(var(--power-rgb), 0.5);
      }}
      .chk-text {{
        font-size: 38px;
        font-weight: 800;
        color: #ffffff;
        line-height: 1.25;
      }}
      #stat-vs {{
        display: none;
        flex-direction: column;
        gap: 14px;
      }}
      #stat-card.mode-vs #stat-vs {{
        display: flex;
      }}
      #stat-vs-grid {{
        display: grid;
        grid-template-columns: 1fr auto 1fr;
        align-items: center;
        gap: 16px;
      }}
      .vs-side {{
        padding: 16px 20px;
        border-radius: 18px;
        background: rgba(255, 255, 255, 0.07);
        border: 1.5px solid rgba(var(--accent-rgb), 0.45);
        text-align: center;
        font-size: 36px;
        font-weight: 800;
        color: #ffffff;
        line-height: 1.28;
      }}
      .vs-side.vs-right {{
        border-color: rgba(var(--power-rgb), 0.5);
      }}
      .vs-pill {{
        width: 64px;
        height: 64px;
        border-radius: 999px;
        background: linear-gradient(135deg, var(--accent), var(--progress));
        color: var(--accent-ink);
        font-size: 26px;
        font-weight: 900;
        display: flex;
        align-items: center;
        justify-content: center;
        box-shadow: 0 0 22px rgba(var(--accent-rgb), 0.55);
        direction: ltr;
      }}
      #stat-wrap.pos-upper_left #stat-vs-grid,
      #stat-wrap.pos-upper_right #stat-vs-grid {{
        grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
        gap: 8px;
      }}
      #stat-wrap.pos-upper_left .vs-pill,
      #stat-wrap.pos-upper_right .vs-pill {{
        width: 40px;
        height: 40px;
        font-size: 18px;
      }}
      #stat-wrap.pos-upper_left .vs-side,
      #stat-wrap.pos-upper_right .vs-side {{
        padding: 8px 10px;
        font-size: 22px;
        overflow-wrap: anywhere;
      }}
      #stat-wrap.pos-upper_left .chk-row,
      #stat-wrap.pos-upper_right .chk-row {{
        padding: 8px 10px;
        gap: 10px;
      }}
      #stat-wrap.pos-upper_left .chk-badge,
      #stat-wrap.pos-upper_right .chk-badge {{
        width: 26px;
        height: 26px;
        font-size: 16px;
      }}
      #stat-wrap.pos-upper_left .chk-text,
      #stat-wrap.pos-upper_right .chk-text {{
        font-size: 24px;
      }}
      #stat-timeline {{
        display: none;
        flex-direction: column;
        gap: 16px;
      }}
      #stat-card.mode-timeline #stat-timeline {{
        display: flex;
      }}
      #stat-tl-rail-wrap {{
        position: relative;
        width: 100%;
        padding: 12px 14px 4px;
        direction: ltr;
      }}
      #stat-tl-track {{
        position: relative;
        width: 100%;
        height: 8px;
        border-radius: 999px;
        background: rgba(255, 255, 255, 0.16);
        overflow: hidden;
      }}
      #stat-tl-fill {{
        height: 100%;
        width: 0%;
        border-radius: 999px;
        background: linear-gradient(90deg, var(--accent), var(--progress));
        box-shadow: 0 0 18px rgba(var(--accent-rgb), 0.65);
      }}
      #stat-tl-nodes {{
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 12px;
        margin-top: -15px;
      }}
      .tl-node {{
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 10px;
        flex: 1;
        text-align: center;
      }}
      .tl-dot {{
        width: 22px;
        height: 22px;
        border-radius: 999px;
        background: var(--accent);
        border: 3px solid #0b0e16;
        box-shadow: 0 0 16px rgba(var(--accent-rgb), 0.75);
      }}
      .tl-lbl {{
        font-size: 30px;
        font-weight: 800;
        color: #ffffff;
        line-height: 1.2;
      }}
      #stat-bar-track {{
        width: 100%;
        height: 12px;
        margin: 16px auto 16px;
        border-radius: 999px;
        background: rgba(255, 255, 255, 0.14);
        overflow: hidden;
        direction: ltr;
      }}
      #stat-bar-fill {{
        height: 100%;
        width: 0%;
        border-radius: 999px;
        background: linear-gradient(90deg, var(--accent), var(--progress));
        box-shadow: 0 0 18px rgba(var(--accent-rgb), 0.65);
      }}
      #stat-divider {{
        width: 0px;
        height: 5px;
        margin: 14px auto 14px;
        border-radius: 999px;
        background: linear-gradient(90deg, transparent, var(--accent), transparent);
        box-shadow: 0 0 14px rgba(var(--accent-rgb), 0.65);
        display: none;
      }}
      #stat-label {{
        font-size: 46px;
        font-weight: 700;
        line-height: 1.3;
        color: #f4f7ff;
        text-shadow: 0 2px 10px rgba(0, 0, 0, 0.65);
      }}
      /* 3. Frosted-Glass SpeakerBio Badge (upper-right safe band, enters after HookTitle exits) */
      #bio-wrap {{
        position: absolute;
        right: 56px;
        top: 176px;
        display: flex;
        align-items: center;
        gap: 16px;
        padding: 16px 28px 16px 34px;
        border-radius: 20px;
        background: linear-gradient(135deg, rgba(12, 15, 24, 0.88), rgba(24, 29, 44, 0.82));
        border: 1.5px solid rgba(255, 255, 255, 0.18);
        box-shadow: 0 16px 40px rgba(0, 0, 0, 0.48);
        opacity: 0;
        will-change: transform, opacity;
      }}
      [dir="ltr"] #bio-wrap {{
        right: auto;
        left: 56px;
      }}
      #bio-bar {{
        width: 7px;
        height: 76px;
        border-radius: 6px;
        background: linear-gradient(180deg, var(--accent), var(--progress));
        box-shadow: 0 0 14px rgba(var(--accent-rgb), 0.5);
      }}
      #bio-name {{
        color: #ffffff;
        font-size: 50px;
        font-weight: 800;
        line-height: 1.15;
      }}
      #bio-role {{
        color: rgba(var(--accent-rgb), 0.92);
        font-size: 32px;
        font-weight: 600;
        line-height: 1.25;
        margin-top: 2px;
      }}
      #bio-eq {{
        display: inline-flex;
        align-items: flex-end;
        gap: 4px;
        height: 36px;
        margin-right: 6px;
      }}
      .eq-bar {{
        width: 5px;
        height: 8px;
        border-radius: 4px;
        background: linear-gradient(180deg, var(--accent), var(--progress));
        box-shadow: 0 0 8px rgba(var(--accent-rgb), 0.45);
      }}
      /* 4. Gliding-Pill Kinetic Kurdish Karaoke Captions (V18 D-397) */
      #caption-wrap {{
        position: absolute;
        left: {caption_left_px}px;
        right: {caption_right_px}px;
        top: {y_center_px}px;
        transform: translateY(-50%);
        display: flex;
        justify-content: center;
        align-items: center;
        pointer-events: none;
        opacity: 0;
        will-change: transform, opacity;
        z-index: 20;
      }}
      #caption-stage {{
        position: relative;
        display: inline-flex;
        justify-content: center;
        align-items: center;
        max-width: {caption_max_w_px}px;
      }}
      #active-pill {{
        position: absolute;
        left: 0;
        top: 0;
        width: 0;
        height: 0;
        border-radius: 22px;
        background: var(--pill-bg);
        border: 2px solid var(--pill-border);
        box-shadow:
          0 12px 32px rgba(0, 0, 0, 0.44),
          0 4px 14px rgba(0, 0, 0, 0.54),
          inset 0 1px 0 rgba(255, 255, 255, 0.34);
        pointer-events: none;
        opacity: 0;
        z-index: 1;
        transform-origin: center 70%;
        will-change: left, top, width, height, transform, opacity;
      }}
      #active-pill.is-power {{
        background: linear-gradient(135deg, var(--power), var(--power));
        border-color: rgba(255, 255, 255, 0.36);
        box-shadow:
          0 12px 36px rgba(var(--power-rgb), 0.46),
          0 4px 16px rgba(0, 0, 0, 0.58),
          inset 0 1px 0 rgba(255, 255, 255, 0.42);
      }}
      #caption-line {{
        position: relative;
        z-index: 2;
        display: inline-flex;
        flex-wrap: wrap;
        justify-content: center;
        align-items: baseline;
        gap: 6px 18px;
        max-width: {caption_max_w_px}px;
        text-align: center;
        line-height: 1.24;
      }}
      .cap-word {{
        display: inline-block;
        font-size: 94px;
        font-weight: 900;
        color: var(--ink);
        padding: 6px 20px;
        border-radius: 22px;
        border: 2px solid transparent;
        -webkit-text-stroke: 9px var(--ink-outline);
        paint-order: stroke fill;
        text-shadow:
          0 4px 0 var(--ink-outline),
          0 10px 24px rgba(0, 0, 0, 0.84);
        transform-origin: center 70%;
        will-change: transform, opacity;
      }}
      #caption-line.solo-power .cap-word {{
        font-size: 104px;
      }}
      .cap-word.active {{
        color: var(--active-ink);
        -webkit-text-stroke: 0;
        text-shadow: none;
      }}
      .cap-word.power-active {{
        color: var(--power-ink);
        -webkit-text-stroke: 0;
        text-shadow: none;
      }}
      .cap-word.power {{
        color: var(--power);
        text-shadow:
          0 4px 0 #090b10,
          0 0 22px rgba(var(--power-rgb), 0.50),
          0 10px 24px rgba(0, 0, 0, 0.82);
      }}
      /* 5. Compact Top-Safe Branded End Card Follow Pill (clear of faces & captions) */
      #endcard-wrap {{
        position: absolute;
        left: 64px;
        right: 64px;
        top: 148px;
        display: flex;
        justify-content: center;
        pointer-events: none;
        opacity: 0;
        will-change: transform, opacity;
        z-index: 30;
      }}
      #endcard-pill {{
        position: relative;
        overflow: hidden;
        display: inline-flex;
        align-items: center;
        gap: 20px;
        padding: 18px 34px;
        border-radius: 999px;
        background: linear-gradient(135deg, rgba(10, 14, 24, 0.92), rgba(24, 30, 48, 0.88));
        border: 2px solid var(--glass-border);
        box-shadow: 0 20px 52px rgba(0, 0, 0, 0.62), inset 0 1px 0 rgba(255, 255, 255, 0.18);
      }}
      #endcard-dot {{
        width: 18px;
        height: 18px;
        border-radius: 999px;
        background: var(--accent);
        box-shadow: 0 0 18px rgba(var(--accent-rgb), 0.9);
        flex-shrink: 0;
      }}
      #endcard-title {{
        color: #ffffff;
        font-size: 40px;
        font-weight: 800;
        line-height: 1.2;
      }}
      #endcard-handle {{
        direction: ltr;
        unicode-bidi: isolate;
        color: var(--accent-ink);
        background: linear-gradient(135deg, var(--accent), var(--progress));
        font-size: 30px;
        font-weight: 800;
        padding: 6px 20px;
        border-radius: 999px;
        box-shadow: 0 4px 16px rgba(var(--accent-rgb), 0.35);
      }}
    </style>
  </head>
  <body>
    <div
      id="root"
      data-composition-id="main"
      data-start="0"
      data-duration="{duration_s}"
      data-fps="{fps:g}"
      data-width="{width}"
      data-height="{height}"
    >
      <div id="progress-track" class="clip" data-start="0" data-duration="{duration_s}">
        <div id="progress-fill"></div>
      </div>
      <div id="caption-scrim" class="clip" data-start="0" data-duration="{duration_s}"></div>
      <div id="split-scrim" class="clip" data-start="0" data-duration="{duration_s}"></div>
      <div id="cut-flash" class="clip" data-start="0" data-duration="{duration_s}"></div>

      <div id="hook-wrap" class="clip" data-start="0" data-duration="{duration_s}">
        <div id="hook-card" class="hook-layout-{hook_layout}">
          <div id="hook-sheen" class="card-sheen"></div>
          <div id="hook-rail"></div>
          <div id="hook-icon" aria-hidden="true"></div>
          <div id="hook-text"></div>
          <div id="hook-underline"></div>
        </div>
      </div>

      <div id="stat-wrap" class="clip" data-start="0" data-duration="{duration_s}">
        <div id="stat-card">
          <div id="stat-sheen" class="card-sheen"></div>
          <div id="stat-top-glow"></div>
          <div id="stat-hero-row">
            <svg id="stat-ring-svg" viewBox="0 0 120 120" aria-hidden="true">
              <circle id="stat-ring-bg" cx="60" cy="60" r="46"></circle>
              <circle id="stat-ring-fg" cx="60" cy="60" r="46"></circle>
            </svg>
            <svg id="stat-spark-svg" viewBox="0 0 48 48" aria-hidden="true">
              <path
                fill="{accent}"
                d="M24 3l4.8 14.2L43 22l-14.2 4.8L24 41l-4.8-14.2L5 22l14.2-4.8z"
              ></path>
            </svg>
            <div id="stat-hero"></div>
          </div>
          <div id="stat-bar-track"><div id="stat-bar-fill"></div></div>
          <div id="stat-divider"></div>
          <div id="stat-label"></div>
          <div id="stat-insight-icon" aria-hidden="true">
            <svg width="28" height="28" viewBox="0 0 24 24" fill="none">
              <path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z" fill="{accent}"></path>
            </svg>
          </div>
          <div id="stat-insight-body">
            <div id="stat-insight-kicker"></div>
            <div id="stat-insight-text"></div>
          </div>
          <div id="stat-checklist">
            <div id="stat-list-kicker"></div>
            <div id="stat-list-rows"></div>
          </div>
          <div id="stat-vs">
            <div id="stat-vs-kicker"></div>
            <div id="stat-vs-grid">
              <div id="stat-vs-a" class="vs-side"></div>
              <div id="stat-vs-pill" class="vs-pill">VS</div>
              <div id="stat-vs-b" class="vs-side vs-right"></div>
            </div>
          </div>
          <div id="stat-timeline">
            <div id="stat-tl-kicker"></div>
            <div id="stat-tl-rail-wrap">
              <div id="stat-tl-track"><div id="stat-tl-fill"></div></div>
              <div id="stat-tl-nodes"></div>
            </div>
          </div>
        </div>
      </div>

      <div id="bio-wrap" class="clip" data-start="0" data-duration="{duration_s}">
        <div id="bio-bar"></div>
        <div>
          <div id="bio-name"></div>
          <div id="bio-role"></div>
        </div>
        <div id="bio-eq">
          <div class="eq-bar"></div>
          <div class="eq-bar"></div>
          <div class="eq-bar"></div>
          <div class="eq-bar"></div>
          <div class="eq-bar"></div>
        </div>
      </div>

      <div id="caption-wrap" class="clip" data-start="0" data-duration="{duration_s}">
        <div id="caption-stage">
          <div id="active-pill"></div>
          <div id="caption-line"></div>
        </div>
      </div>

      <div id="endcard-wrap" class="clip" data-start="0" data-duration="{duration_s}">
        <div id="endcard-pill">
          <div id="endcard-sheen" class="card-sheen"></div>
          <div id="endcard-dot"></div>
          <div id="endcard-title"></div>
          <div id="endcard-handle"></div>
        </div>
      </div>
    </div>

    <script>
      const DATA = {data_json};
      const progressTrack = document.getElementById("progress-track");
      const progressFill = document.getElementById("progress-fill");
      const captionScrim = document.getElementById("caption-scrim");
      const splitScrim = document.getElementById("split-scrim");
      const cutFlash = document.getElementById("cut-flash");
      const hookWrap = document.getElementById("hook-wrap");
      const hookSheen = document.getElementById("hook-sheen");
      const hookIcon = document.getElementById("hook-icon");
      const hookText = document.getElementById("hook-text");
      const hookUnderline = document.getElementById("hook-underline");
      const statWrap = document.getElementById("stat-wrap");
      const statCard = document.getElementById("stat-card");
      const statSheen = document.getElementById("stat-sheen");
      const statRingSvg = document.getElementById("stat-ring-svg");
      const statRingFg = document.getElementById("stat-ring-fg");
      const statSparkSvg = document.getElementById("stat-spark-svg");
      const statHero = document.getElementById("stat-hero");
      const statBarTrack = document.getElementById("stat-bar-track");
      const statBarFill = document.getElementById("stat-bar-fill");
      const statDivider = document.getElementById("stat-divider");
      const statLabel = document.getElementById("stat-label");
      const statInsightIcon = document.getElementById("stat-insight-icon");
      const statInsightKicker = document.getElementById("stat-insight-kicker");
      const statInsightText = document.getElementById("stat-insight-text");
      const statListKicker = document.getElementById("stat-list-kicker");
      const statListRows = document.getElementById("stat-list-rows");
      const statVsKicker = document.getElementById("stat-vs-kicker");
      const statVsA = document.getElementById("stat-vs-a");
      const statVsPill = document.getElementById("stat-vs-pill");
      const statVsB = document.getElementById("stat-vs-b");
      const statTlKicker = document.getElementById("stat-tl-kicker");
      const statTlFill = document.getElementById("stat-tl-fill");
      const statTlNodes = document.getElementById("stat-tl-nodes");
      let lastTimelineKey = "";
      let timelineNodeEls = [];

      const ICON_SVGS = {{
        question:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<path d="M9.5 9a2.8 2.8 0 0 1 5.3 1c0 1.8-2.3 2.3-2.3 4m0 3.5h.01" ' +
          'stroke="{accent}" stroke-width="2.6" stroke-linecap="round" ' +
          'stroke-linejoin="round"/></svg>',
        alert:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<path d="M12 3L2.5 19.5h19L12 3z" stroke="{accent}" stroke-width="2.2" ' +
          'stroke-linejoin="round"/><path d="M12 9.5v4.2m0 2.8h.01" stroke="{accent}" ' +
          'stroke-width="2.4" stroke-linecap="round"/></svg>',
        brain:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<circle cx="12" cy="12" r="3.5" fill="{accent}"/>' +
          '<path d="M12 3v3m0 12v3M3 12h3m12 0h3M5.6 5.6l2.2 2.2m8.4 8.4l2.2 2.2' +
          'm0-12.8l-2.2 2.2M7.8 16.2l-2.2 2.2" stroke="{accent}" stroke-width="2.2" ' +
          'stroke-linecap="round"/></svg>',
        chart:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<path d="M5 19V11m7 8V5m7 14v-6" stroke="{accent}" stroke-width="2.8" ' +
          'stroke-linecap="round"/></svg>',
        flame:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<path d="M12.5 2.5C15 6 18 8.2 18 13a6 6 0 1 1-12 0c0-2.7 1.6-5.2 3.3-6.7' +
          '.2 1.8 1.2 2.9 2.2 3.2-.6-2.2.1-4.9 1-7z" fill="{accent}"/></svg>',
        check:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<path d="M5 13l4.2 4.2L19 7.5" stroke="{accent}" stroke-width="2.8" ' +
          'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        sparkle:
          '<svg width="26" height="26" viewBox="0 0 24 24" fill="none">' +
          '<path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z" fill="{accent}"/></svg>',
      }};
      function iconHtml(kind) {{
        return ICON_SVGS[kind] || ICON_SVGS.sparkle;
      }}
      const bioWrap = document.getElementById("bio-wrap");
      const bioName = document.getElementById("bio-name");
      const bioRole = document.getElementById("bio-role");
      const eqBars = Array.from(document.querySelectorAll(".eq-bar"));
      const capWrap = document.getElementById("caption-wrap");
      const capLine = document.getElementById("caption-line");
      const activePill = document.getElementById("active-pill");
      const endWrap = document.getElementById("endcard-wrap");
      const endSheen = document.getElementById("endcard-sheen");
      const endTitle = document.getElementById("endcard-title");
      const endHandle = document.getElementById("endcard-handle");

      progressTrack.style.display = DATA.progress_bar ? "block" : "none";
      if (DATA.progress_bar && Array.isArray(DATA.beat_markers_pct)) {{
        for (let m = 0; m < DATA.beat_markers_pct.length; m++) {{
          const dot = document.createElement("div");
          dot.className = "beat-marker";
          dot.style.left = DATA.beat_markers_pct[m] + "%";
          progressTrack.appendChild(dot);
        }}
      }}

      if (DATA.hook) {{
        hookText.textContent = DATA.hook.text;
        hookIcon.innerHTML = iconHtml(DATA.hook.icon_kind || "sparkle");
        hookWrap.style.top = DATA.hook.y_top_px + "px";
      }}
      if (DATA.speaker_bio) {{
        bioName.textContent = DATA.speaker_bio.name;
        bioRole.textContent = DATA.speaker_bio.role || "";
        bioRole.style.display = DATA.speaker_bio.role ? "block" : "none";
      }}
      if (DATA.end_card) {{
        endTitle.textContent = DATA.end_card.title;
        const sub = [DATA.end_card.subtitle, DATA.end_card.handle].filter(Boolean).join("  ·  ");
        endHandle.textContent = sub;
        endHandle.style.display = sub ? "block" : "none";
      }}

      function clamp01(v) {{
        return v < 0 ? 0 : v > 1 ? 1 : v;
      }}
      function easeOutBack(x) {{
        const c1 = 1.65;
        const c3 = c1 + 1;
        return 1 + c3 * Math.pow(x - 1, 3) + c1 * Math.pow(x - 1, 2);
      }}
      function easeOutCubic(x) {{
        return 1 - Math.pow(1 - x, 3);
      }}
      function inSplitScreen(tMs) {{
        for (let i = 0; i < DATA.split_windows.length; i++) {{
          const w = DATA.split_windows[i];
          if (tMs >= w[0] && tMs <= w[1]) return true;
        }}
        return false;
      }}
      function splitScrimAlpha(tMs) {{
        for (let i = 0; i < DATA.split_windows.length; i++) {{
          const w = DATA.split_windows[i];
          if (tMs >= w[0] && tMs <= w[1]) {{
            const fadeIn = clamp01((tMs - w[0]) / 140);
            const fadeOut = clamp01((w[1] - tMs) / 140);
            return Math.min(easeOutCubic(fadeIn), easeOutCubic(fadeOut));
          }}
        }}
        return 0;
      }}
      function formatAnimatedHero(iv, prog) {{
        if (!iv.nums || iv.nums.length === 0 || prog >= 0.999) return iv.hero;
        let idx = 0;
        return iv.hero.replace(
          /[0-9\\u0660-\\u0669\\u06F0-\\u06F9]+(?:\\.[0-9\\u0660-\\u0669\\u06F0-\\u06F9]+)?/g,
          (match) => {{
            const target = iv.nums[idx++];
            if (typeof target !== "number" || !Number.isFinite(target) || Math.abs(target) < 3) {{
              return match;
            }}
            const valStr = String(Math.round(target * prog));
            const c0 = match.charCodeAt(0);
            if (c0 >= 0x0660 && c0 <= 0x0669) {{
              return valStr.replace(/[0-9]/g, (d) => String.fromCharCode(0x0660 + Number(d)));
            }}
            if (c0 >= 0x06F0 && c0 <= 0x06F9) {{
              return valStr.replace(/[0-9]/g, (d) => String.fromCharCode(0x06F0 + Number(d)));
            }}
            return valStr;
          }}
        );
      }}

      let lastChunkIdx = -1;
      let lastRenderedMs = 0;
      let wordEls = [];
      let wordRects = [];
      let lastChecklistKey = "";
      let checklistRowEls = [];

      function resolveCaptionY(tMs, isSplit) {{
        const yScale = DATA.height / 1920.0;
        if (isSplit) {{
          const halfBand = Math.max(1, Math.round(90 * yScale));
          const baseLower = Math.round(DATA.height * 0.828);
          const safeTop =
            typeof DATA.platform_top_px === "number" && DATA.platform_top_px > 0
              ? Math.max(1, DATA.platform_top_px + halfBand)
              : 1;
          const cands = [Math.floor(DATA.height / 2)];
          const hasPlatBot =
            typeof DATA.platform_bot_px === "number" && DATA.platform_bot_px < DATA.height;
          if (hasPlatBot) {{
            const safeLower = Math.min(baseLower, DATA.platform_bot_px - halfBand);
            if (safeLower >= safeTop && !cands.includes(safeLower)) cands.push(safeLower);
            if (baseLower + halfBand <= DATA.platform_bot_px && !cands.includes(baseLower)) {{
              cands.push(baseLower);
            }}
          }} else if (!cands.includes(baseLower)) {{
            cands.push(baseLower);
          }}
          const upperCand = Math.round(DATA.height * 0.427);
          if (!cands.includes(upperCand)) cands.push(upperCand);
          const obs = [];
          const fboxes = DATA.face_boxes || [];
          for (let i = 0; i < fboxes.length; i++) {{
            const fb = fboxes[i];
            if (tMs >= fb[0] && tMs <= fb[1] && fb[3] > fb[2]) obs.push([fb[2], fb[3]]);
          }}
          const pboxes = DATA.protected_boxes || [];
          for (let i = 0; i < pboxes.length; i++) {{
            const pb = pboxes[i];
            if (tMs >= pb[0] && tMs <= pb[1] && pb[3] > pb[2]) obs.push([pb[2], pb[3]]);
          }}
          if (obs.length === 0) return cands[0];
          const bandOv = (cy, boxes) => {{
            let tot = 0;
            const c0 = cy - halfBand;
            const c1 = cy + halfBand;
            for (let k = 0; k < boxes.length; k++) {{
              const ov = Math.min(c1, boxes[k][1]) - Math.max(c0, boxes[k][0]);
              if (ov > 0) tot += ov;
            }}
            return tot;
          }};
          if (bandOv(cands[0], obs) === 0) return cands[0];
          const plat = [];
          if (typeof DATA.platform_top_px === "number" && DATA.platform_top_px > 0) {{
            plat.push([0, DATA.platform_top_px]);
          }}
          if (typeof DATA.platform_bot_px === "number" && DATA.platform_bot_px < DATA.height) {{
            plat.push([DATA.platform_bot_px, DATA.height]);
          }}
          let bestY = cands[0];
          let bestObs = Infinity;
          let bestPlat = Infinity;
          for (let i = 0; i < cands.length; i++) {{
            const cy = Math.max(1, Math.min(DATA.height - 1, cands[i]));
            const o = bandOv(cy, obs);
            const p = bandOv(cy, plat);
            if (o < bestObs || (o === bestObs && p < bestPlat)) {{
              bestObs = o;
              bestPlat = p;
              bestY = cy;
            }}
          }}
          return bestY;
        }}
        // Platform-UI-safe sweet spot (~1340 px on 1920h Reels, shifted per platform chrome)
        // while dynamically respecting the speaker's chin envelope when faces sit low.
        const pShift = typeof DATA.platform_y_shift_px === "number" ? DATA.platform_y_shift_px : 0;
        const minY = Math.round(1290 * yScale) + pShift;
        const maxY = Math.round(1360 * yScale) + pShift;
        const chinPad = Math.round(90 * yScale);
        const chinCap = Math.round(1410 * yScale) + pShift;
        let baseY = Math.min(maxY, Math.max(minY, DATA.y_center_px - Math.round(40 * yScale)));
        const fboxes = DATA.face_boxes || [];
        let maxChin = 0;
        for (let i = 0; i < fboxes.length; i++) {{
          const fb = fboxes[i];
          if (tMs >= fb[0] && tMs <= fb[1] && fb[3] > maxChin) {{
            maxChin = fb[3];
          }}
        }}
        if (maxChin > 0 && maxChin + chinPad > baseY) {{
          baseY = Math.min(chinCap, maxChin + chinPad);
        }}
        return Math.round(baseY);
      }}

      function resolveActiveWordIndex(words, tMs, chunkEndMs) {{
        for (let j = 0; j < words.length; j++) {{
          if (tMs >= words[j].start_ms && tMs < words[j].end_ms) return j;
        }}
        // Bridge brief intra-chunk pauses (<= 140 ms) so the pill glides smoothly without blinking.
        for (let j = 0; j < words.length - 1; j++) {{
          if (
            tMs >= words[j].end_ms &&
            tMs < words[j + 1].start_ms &&
            words[j + 1].start_ms - words[j].end_ms <= 140
          ) {{
            return j;
          }}
        }}
        if (words.length > 0 && tMs >= words[words.length - 1].end_ms) {{
          const holdEnd =
            typeof chunkEndMs === "number" ? chunkEndMs : words[words.length - 1].end_ms + 140;
          if (tMs < holdEnd) return words.length - 1;
        }}
        return -1;
      }}

      function renderAtMs(tMs) {{
        lastRenderedMs = tMs;
        const isSplit = inSplitScreen(tMs);
        splitScrim.style.opacity = splitScrimAlpha(tMs).toFixed(4);

        // 0a. Luminous top progress bar
        if (DATA.progress_bar) {{
          const pct = clamp01(tMs / Math.max(1, DATA.duration_ms)) * 100.0;
          progressFill.style.width = pct.toFixed(2) + "%";
        }}

        // 0b. Cold-open editorial gold accent pulse (subtle top beam; never trips double-cut grill)
        if (DATA.cold_open_end_ms > 0) {{
          const dt = Math.abs(tMs - DATA.cold_open_end_ms);
          if (dt <= 140) {{
            const p = 1.0 - dt / 140.0;
            cutFlash.style.opacity = (p * 0.92).toFixed(4);
            cutFlash.style.transform = "scaleX(" + (0.25 + 0.75 * p).toFixed(4) + ")";
          }} else {{
            cutFlash.style.opacity = "0";
          }}
        }}

        // 1. HookTitle banner
        if (DATA.hook && tMs >= DATA.hook.start_ms && tMs <= DATA.hook.end_ms) {{
          const inP = clamp01((tMs - DATA.hook.start_ms) / 260);
          const outP = clamp01((DATA.hook.end_ms - tMs) / 260);
          const alpha = Math.min(easeOutCubic(inP), easeOutCubic(outP));
          const dy = (1 - easeOutBack(inP)) * -28;
          const splitHookTop =
            typeof DATA.hook.split_y_top_px === "number"
              ? DATA.hook.split_y_top_px
              : Math.round(110 * (DATA.height / 1920.0));
          hookWrap.style.top = (isSplit ? splitHookTop : DATA.hook.y_top_px) + "px";
          hookWrap.style.opacity = alpha.toFixed(4);
          hookWrap.style.transform = "translateY(" + dy.toFixed(1) + "px)";
          const sheenP = clamp01((tMs - DATA.hook.start_ms - 80) / 620);
          hookSheen.style.left = (-60 + sheenP * 220).toFixed(1) + "%";
          const lineP = easeOutCubic(clamp01((tMs - DATA.hook.start_ms - 60) / 460));
          hookUnderline.style.width = (lineP * 100.0).toFixed(1) + "%";
        }} else {{
          hookWrap.style.opacity = "0";
        }}

        // 2. Animated Stat Cards / Visual Interrupts (split-screen-aware: lower-third avoids heads)
        let activeIv = null;
        for (let i = 0; i < DATA.interrupts.length; i++) {{
          const iv = DATA.interrupts[i];
          if (tMs >= iv.start_ms && tMs <= iv.end_ms) {{
            activeIv = iv;
            break;
          }}
        }}
        if (activeIv) {{
          const inP = clamp01((tMs - activeIv.start_ms) / 280);
          const outP = clamp01((activeIv.end_ms - tMs) / 220);
          const countP = easeOutCubic(clamp01((tMs - activeIv.start_ms) / 560));
          const alpha = Math.min(easeOutCubic(inP), easeOutCubic(outP));
          const scale = 0.88 + 0.12 * easeOutBack(inP);
          const dy = (1 - easeOutCubic(inP)) * 28;
          const isInsight = activeIv.card_kind === "insight";
          const isChecklist = activeIv.card_kind === "checklist";
          const isVs = activeIv.card_kind === "vs";
          const isTimeline = activeIv.card_kind === "timeline";
          const yScaleIv = DATA.height / 1920.0;
          const fallbackTop = Math.round(
            (activeIv.position === "top"
              ? 190
              : isInsight || isChecklist || isVs || isTimeline
                ? 950
                : 920) * yScaleIv
          );
          const singleTop =
            typeof activeIv.y_top_px === "number" ? activeIv.y_top_px : fallbackTop;
          const topPx = Math.round(isSplit ? 1520 * yScaleIv : singleTop);
          statWrap.className = "clip pos-" + (activeIv.position || "top");
          statWrap.style.top = topPx + "px";
          statWrap.style.opacity = alpha.toFixed(4);
          statWrap.style.transform =
            "translateY(" + dy.toFixed(1) + "px) scale(" + scale.toFixed(4) + ")";
          const sSheenP = clamp01((tMs - activeIv.start_ms - 100) / 620);
          statSheen.style.left = (-60 + sSheenP * 220).toFixed(1) + "%";
          if (isChecklist) {{
            statCard.className = "mode-checklist";
            statBarTrack.style.display = "none";
            statDivider.style.display = "none";
            statLabel.style.display = "none";
            statListKicker.textContent =
              activeIv.hero || (DATA.doc_rtl ? "خاڵە گرنگەکان" : "KEY POINTS");
            const items = activeIv.items || [];
            const key = activeIv.start_ms + ":" + items.join("|");
            if (key !== lastChecklistKey) {{
              lastChecklistKey = key;
              statListRows.innerHTML = "";
              checklistRowEls = [];
              for (let r = 0; r < items.length; r++) {{
                const row = document.createElement("div");
                row.className = "chk-row";
                const badge = document.createElement("span");
                badge.className = "chk-badge";
                badge.textContent = "✓";
                const txt = document.createElement("span");
                txt.className = "chk-text";
                txt.textContent = items[r];
                row.appendChild(badge);
                row.appendChild(txt);
                statListRows.appendChild(row);
                checklistRowEls.push(row);
              }}
            }}
            for (let r = 0; r < checklistRowEls.length; r++) {{
              const rP = clamp01((tMs - activeIv.start_ms - r * 360) / 240);
              const rScale = 0.88 + 0.12 * easeOutBack(rP);
              const rX = (1 - easeOutCubic(rP)) * 28;
              checklistRowEls[r].style.opacity = easeOutCubic(rP).toFixed(4);
              checklistRowEls[r].style.transform =
                "translateX(" + rX.toFixed(1) + "px) scale(" + rScale.toFixed(4) + ")";
            }}
          }} else if (isVs) {{
            statCard.className = "mode-vs";
            statBarTrack.style.display = "none";
            statDivider.style.display = "none";
            statLabel.style.display = "none";
            statVsKicker.textContent = activeIv.hero || (DATA.doc_rtl ? "بەراورد" : "COMPARE");
            const vsItems = activeIv.items || [];
            statVsA.textContent = vsItems[0] || "";
            statVsB.textContent = vsItems[1] || "";
            const pA = clamp01((tMs - activeIv.start_ms) / 260);
            const pB = clamp01((tMs - activeIv.start_ms - 220) / 260);
            const dxA = ((1 - easeOutCubic(pA)) * 26).toFixed(1);
            const dxB = ((1 - easeOutCubic(pB)) * -26).toFixed(1);
            statVsA.style.opacity = easeOutCubic(pA).toFixed(4);
            statVsA.style.transform = "translateX(" + dxA + "px)";
            statVsB.style.opacity = easeOutCubic(pB).toFixed(4);
            statVsB.style.transform = "translateX(" + dxB + "px)";
            statVsPill.style.transform = "scale(" + (0.7 + 0.3 * easeOutBack(pA)).toFixed(4) + ")";
          }} else if (isTimeline) {{
            statCard.className = "mode-timeline";
            statBarTrack.style.display = "none";
            statDivider.style.display = "none";
            statLabel.style.display = "none";
            statTlKicker.textContent = activeIv.hero || (DATA.doc_rtl ? "ڕێڕەوی کات" : "TIMELINE");
            const tlItems = activeIv.items || [];
            const tlKey = activeIv.start_ms + ":" + tlItems.join("|");
            if (tlKey !== lastTimelineKey) {{
              lastTimelineKey = tlKey;
              statTlNodes.innerHTML = "";
              timelineNodeEls = [];
              for (let m = 0; m < tlItems.length; m++) {{
                const node = document.createElement("div");
                node.className = "tl-node";
                const dot = document.createElement("div");
                dot.className = "tl-dot";
                const lbl = document.createElement("div");
                lbl.className = "tl-lbl";
                lbl.textContent = tlItems[m];
                node.appendChild(dot);
                node.appendChild(lbl);
                statTlNodes.appendChild(node);
                timelineNodeEls.push(node);
              }}
            }}
            statTlFill.style.width = (countP * 100.0).toFixed(2) + "%";
            for (let m = 0; m < timelineNodeEls.length; m++) {{
              const nP = clamp01((tMs - activeIv.start_ms - m * 140) / 220);
              const nScale = 0.78 + 0.22 * easeOutBack(nP);
              timelineNodeEls[m].style.opacity = easeOutCubic(nP).toFixed(4);
              timelineNodeEls[m].style.transform = "scale(" + nScale.toFixed(4) + ")";
            }}
          }} else if (isInsight) {{
            statCard.className = "mode-insight";
            statBarTrack.style.display = "none";
            statDivider.style.display = "none";
            statLabel.style.display = "none";
            statInsightIcon.innerHTML = iconHtml(activeIv.icon_kind || "sparkle");
            statInsightKicker.textContent = activeIv.label
              ? activeIv.hero
              : (DATA.doc_rtl ? "خاڵی سەرەکی" : "KEY POINT");
            statInsightText.textContent = activeIv.label || activeIv.hero;
          }} else {{
            statCard.className = "";
            statHero.className = activeIv.hero_is_rtl ? "hero-rtl" : "hero-ltr";
            statHero.textContent = formatAnimatedHero(activeIv, countP);
            statLabel.textContent = activeIv.label || "";
            statLabel.style.display = activeIv.label ? "block" : "none";
            if (activeIv.bar_pct !== null && activeIv.bar_pct !== undefined) {{
              statRingSvg.style.display = "block";
              statSparkSvg.style.display = "none";
              const ringCirc = 289.03;
              const fillFrac = clamp01((activeIv.bar_pct / 100.0) * countP);
              statRingFg.style.strokeDashoffset = (ringCirc * (1.0 - fillFrac)).toFixed(2);
              statBarTrack.style.display = "block";
              statBarFill.style.width = (activeIv.bar_pct * countP).toFixed(2) + "%";
              statDivider.style.display = "none";
            }} else {{
              statRingSvg.style.display = "none";
              statSparkSvg.style.display = "block";
              statBarTrack.style.display = "none";
              statDivider.style.display = activeIv.label ? "block" : "none";
              statDivider.style.width = Math.round(180 * countP) + "px";
            }}
          }}
        }} else {{
          statWrap.style.opacity = "0";
        }}

        // 3. SpeakerBio Lower-Third
        if (
          DATA.speaker_bio &&
          tMs >= DATA.speaker_bio.start_ms &&
          tMs <= DATA.speaker_bio.end_ms
        ) {{
          const inP = clamp01((tMs - DATA.speaker_bio.start_ms) / 300);
          const outP = clamp01((DATA.speaker_bio.end_ms - tMs) / 260);
          const alpha = Math.min(easeOutCubic(inP), easeOutCubic(outP));
          const dx = (1 - easeOutCubic(inP)) * 42;
          bioWrap.style.opacity = alpha.toFixed(4);
          bioWrap.style.transform = "translateX(" + dx.toFixed(1) + "px)";
          let speaking = false;
          for (let i = 0; i < DATA.chunks.length; i++) {{
            const ch = DATA.chunks[i];
            if (tMs >= ch.start_ms && tMs < ch.end_ms) {{
              speaking = true;
              break;
            }}
          }}
          for (let b = 0; b < eqBars.length; b++) {{
            const h = speaking
              ? 10 + Math.round((0.5 + 0.5 * Math.sin(tMs * 0.017 + b * 1.35)) * 24)
              : 6;
            eqBars[b].style.height = h + "px";
          }}
        }} else {{
          bioWrap.style.opacity = "0";
        }}

        // 4. Gliding-Pill Kinetic Kurdish Karaoke Captions (V18 D-397)
        let cIdx = -1;
        for (let i = 0; i < DATA.chunks.length; i++) {{
          const ch = DATA.chunks[i];
          if (tMs >= ch.start_ms && tMs < ch.end_ms) {{
            cIdx = i;
            break;
          }}
        }}
        if (cIdx >= 0) {{
          const ch = DATA.chunks[cIdx];
          if (cIdx !== lastChunkIdx) {{
            lastChunkIdx = cIdx;
            capLine.innerHTML = "";
            capLine.dir = ch.is_rtl ? "rtl" : "ltr";
            capLine.className =
              ch.words.length === 1 && ch.words[0].is_power ? "solo-power" : "";
            wordEls = [];
            for (let j = 0; j < ch.words.length; j++) {{
              const sp = document.createElement("span");
              sp.className = "cap-word";
              sp.textContent = ch.words[j].text;
              capLine.appendChild(sp);
              wordEls.push(sp);
            }}
            wordRects = wordEls.map((sp) => ({{
              left: sp.offsetLeft,
              top: sp.offsetTop,
              width: sp.offsetWidth,
              height: sp.offsetHeight,
            }}));
          }}
          const enterP = clamp01((tMs - ch.start_ms) / 125);
          const scale = 0.92 + 0.08 * easeOutBack(enterP);
          const dy = (1 - easeOutCubic(enterP)) * 14;
          const capY =
            !isSplit && typeof ch.safe_y_px === "number"
              ? ch.safe_y_px
              : resolveCaptionY(tMs, isSplit);
          capWrap.style.top = capY + "px";
          capWrap.style.opacity = easeOutCubic(enterP).toFixed(4);
          capWrap.style.transform =
            "translateY(calc(-50% + " + dy.toFixed(1) + "px)) scale(" + scale.toFixed(4) + ")";
          captionScrim.style.opacity =
            isSplit || capY < DATA.height * 0.55
              ? "0"
              : (easeOutCubic(enterP) * 0.85).toFixed(4);

          const actIdx = resolveActiveWordIndex(ch.words, tMs, ch.end_ms);
          if (actIdx >= 0 && wordRects[actIdx]) {{
            const aw = ch.words[actIdx];
            const curR = wordRects[actIdx];
            const glideP =
              actIdx > 0 ? easeOutCubic(clamp01((tMs - aw.start_ms) / 75)) : 1.0;
            const prevR = actIdx > 0 && wordRects[actIdx - 1] ? wordRects[actIdx - 1] : curR;
            const pLeft = prevR.left + (curR.left - prevR.left) * glideP;
            const pTop = prevR.top + (curR.top - prevR.top) * glideP;
            const pW = prevR.width + (curR.width - prevR.width) * glideP;
            const pH = prevR.height + (curR.height - prevR.height) * glideP;
            const wP = clamp01((tMs - aw.start_ms) / 85);
            const boost = aw.is_power ? 0.10 : 0.065;
            const pScale = 1.0 + boost * easeOutBack(wP);
            const pLift = (-2.5 * easeOutCubic(wP)).toFixed(1);
            const pTilt = aw.is_power ? " rotate(-1.0deg)" : "";
            activePill.className = aw.is_power ? "is-power" : "";
            activePill.style.left = pLeft.toFixed(1) + "px";
            activePill.style.top = pTop.toFixed(1) + "px";
            activePill.style.width = pW.toFixed(1) + "px";
            activePill.style.height = pH.toFixed(1) + "px";
            activePill.style.opacity = "1";
            activePill.style.transform =
              "translateY(" + pLift + "px) scale(" + pScale.toFixed(4) + ")" + pTilt;
          }} else {{
            activePill.style.opacity = "0";
          }}

          for (let j = 0; j < ch.words.length; j++) {{
            const w = ch.words[j];
            const el = wordEls[j];
            const boost = w.is_power ? 0.10 : 0.065;
            if (j === actIdx) {{
              const wP = clamp01((tMs - w.start_ms) / 85);
              const wScale = 1.0 + boost * easeOutBack(wP);
              const liftPx = (-2.5 * easeOutCubic(wP)).toFixed(1);
              const tilt = w.is_power ? " rotate(-1.0deg)" : "";
              el.className = w.is_power ? "cap-word power-active" : "cap-word active";
              el.style.transform =
                "translateY(" + liftPx + "px) scale(" + wScale.toFixed(4) + ")" + tilt;
              el.style.opacity = "1";
            }} else if (tMs >= w.end_ms) {{
              const settleP = easeOutCubic(clamp01((tMs - w.end_ms) / 110));
              const rem = 1.0 - settleP;
              const sScale = 1.0 + boost * rem;
              const sLift = (-2.5 * rem).toFixed(1);
              el.className = w.is_power ? "cap-word power" : "cap-word";
              el.style.transform =
                rem > 0.005
                  ? "translateY(" + sLift + "px) scale(" + sScale.toFixed(4) + ")"
                  : "scale(1)";
              el.style.opacity = "1";
            }} else {{
              el.className = "cap-word";
              el.style.transform = "scale(1)";
              el.style.opacity = "0.80";
            }}
          }}
        }} else {{
          capWrap.style.opacity = "0";
          activePill.style.opacity = "0";
          captionScrim.style.opacity = "0";
        }}

        // 5. Face-Safe Branded End Card Follow Pill
        if (DATA.end_card && tMs >= DATA.end_card.start_ms && tMs <= DATA.end_card.end_ms) {{
          const inP = clamp01((tMs - DATA.end_card.start_ms) / 300);
          const dy = (1 - easeOutBack(inP)) * -26;
          if (typeof DATA.end_card.y_top_px === "number") {{
            endWrap.style.top = DATA.end_card.y_top_px + "px";
          }}
          endWrap.style.opacity = easeOutCubic(inP).toFixed(4);
          endWrap.style.transform = "translateY(" + dy.toFixed(1) + "px)";
          const eSheenP = clamp01((tMs - DATA.end_card.start_ms - 120) / 680);
          endSheen.style.left = (-60 + eSheenP * 220).toFixed(1) + "%";
        }} else {{
          endWrap.style.opacity = "0";
        }}
      }}

      const totalSec = Math.max(0.1, DATA.duration_ms / 1000.0);
      const clock = {{ t: 0 }};
      const tl = gsap.timeline({{ paused: true }});
      tl.to(
        clock,
        {{
          t: totalSec,
          duration: totalSec,
          ease: "none",
          onUpdate: () => renderAtMs(clock.t * 1000.0),
        }},
        0
      );
      window.__timelines = window.__timelines || {{}};
      window.__timelines["main"] = tl;
      renderAtMs(0);
      tl.seek(0);
      if (document.fonts && document.fonts.ready) {{
        document.fonts.ready.then(() => {{
          lastChunkIdx = -1;
          renderAtMs(lastRenderedMs);
        }});
      }}
    </script>
  </body>
</html>
"""


def render_hyperframes_overlay_video(
    chunks: Sequence[ViralCaptionChunk],
    *,
    duration_ms: int,
    output_mov_or_webm: Path,
    font_path: Path,
    hook_title_ckb: str | None = None,
    visual_interrupts: Sequence[tuple[int, int, str, str]] = (),
    style_preset: ClientStylePreset | str | None = None,
    speaker_bio: tuple[str, str | None] | None = None,
    end_card: tuple[str, str | None, str | None] | None = None,
    fps: float = 25.0,
    width: int = 1080,
    height: int = 1920,
    y_center_px: int = DEFAULT_Y_CENTER_PX,
    hook_y_top_px: float = 160.0,
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    cold_open_end_ms: int | None = None,
    progress_bar: bool = True,
    cli_path: Path | None = None,
    timeout_s: float = DEFAULT_HYPERFRAMES_TIMEOUT_S,
    platform_profile: PlatformProfile = "reels",
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> Path:
    """Render transparent alpha motion-graphics overlay via pinned Apache-2.0 HyperFrames CLI."""
    if not font_path.is_file():
        raise TikTokSubtitleError(f"Missing Sorani font for HyperFrames overlay: {font_path}")
    assert_font_covers_kurdish(font_path)
    resolved_cli = cli_path if cli_path is not None else find_hyperframes_cli()
    if resolved_cli is None or not resolved_cli.is_file():
        raise TikTokSubtitleError(
            "HyperFrames CLI not found. Install pinned Apache-2.0 runtime under "
            "tools/hyperframes (`npm ci`) or set HAWEDIT_HYPERFRAMES_BIN."
        )
    gsap_src = _find_vendored_gsap(resolved_cli)
    if gsap_src is None:
        raise TikTokSubtitleError(
            f"Vendored gsap.min.js not found alongside HyperFrames CLI: {resolved_cli}"
        )

    suffix = output_mov_or_webm.suffix.lower()
    if suffix == ".webm":
        fmt = "webm"
    elif suffix == ".mov":
        fmt = "mov"
    else:
        raise TikTokSubtitleError(
            f"HyperFrames overlay output must end in .mov or .webm, got {output_mov_or_webm.name!r}"
        )

    output_mov_or_webm.parent.mkdir(parents=True, exist_ok=True)
    html_text = build_hyperframes_overlay_html(
        chunks,
        duration_ms=duration_ms,
        font_filename=font_path.name,
        gsap_filename=gsap_src.name,
        hook_title_ckb=hook_title_ckb,
        visual_interrupts=visual_interrupts,
        style_preset=style_preset,
        speaker_bio=speaker_bio,
        end_card=end_card,
        fps=fps,
        width=width,
        height=height,
        y_center_px=y_center_px,
        hook_y_top_px=hook_y_top_px,
        split_screen_windows_ms=split_screen_windows_ms,
        face_boxes_ms=face_boxes_ms,
        protected_boxes_ms=protected_boxes_ms,
        cold_open_end_ms=cold_open_end_ms,
        progress_bar=progress_bar,
        platform_profile=platform_profile,
        speaker_bio_window_ms=speaker_bio_window_ms,
    )

    tmp_output = output_mov_or_webm.with_name(
        f"{output_mov_or_webm.stem}.{uuid.uuid4().hex[:8]}.tmp{output_mov_or_webm.suffix}"
    )
    tmp_output.unlink(missing_ok=True)
    committed = False
    try:
        with tempfile.TemporaryDirectory(prefix="hawedit-hf-overlay-") as tmp_dir:
            proj_dir = Path(tmp_dir)
            shutil.copy2(font_path, proj_dir / font_path.name)
            shutil.copy2(gsap_src, proj_dir / gsap_src.name)
            (proj_dir / "index.html").write_text(html_text, encoding="utf-8")

            fps_str = str(int(fps)) if float(fps).is_integer() else f"{fps:g}"
            if resolved_cli.suffix.lower() in (".mjs", ".js"):
                node_bin = shutil.which("node")
                if not node_bin:
                    raise TikTokSubtitleError(
                        "Node.js binary not found on PATH for HyperFrames render"
                    )
                cmd = [node_bin, str(resolved_cli)]
            else:
                cmd = [str(resolved_cli)]

            cmd.extend(
                [
                    "render",
                    str(proj_dir),
                    "--format",
                    fmt,
                    "--fps",
                    fps_str,
                    "--workers",
                    str(_optimal_hyperframes_workers()),
                    "--quiet",
                    "--no-best-effort",
                    "-o",
                    str(tmp_output),
                ]
            )
            if fmt == "mov":
                cmd.extend(["--prores-profile", "4444"])

            env = os.environ.copy()
            env.setdefault("HYPERFRAMES_TELEMETRY", "0")
            env.setdefault("DO_NOT_TRACK", "1")
            hf_lock = _hyperframes_lock_path()
            with exclusive_file_lock(
                hf_lock,
                label="HyperFrames Chromium render lock",
                error_cls=TikTokSubtitleError,
                timeout_s=max(timeout_s, 300.0),
                create_parent=True,
            ):
                for attempt in range(2):
                    try:
                        proc = subprocess.run(
                            cmd,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=timeout_s,
                            env=env,
                            check=False,
                        )
                    except subprocess.TimeoutExpired as exc:
                        raise TikTokSubtitleError(
                            f"HyperFrames overlay render timed out after {timeout_s:.0f}s"
                        ) from exc
                    except OSError as exc:
                        raise TikTokSubtitleError(
                            f"Failed to launch HyperFrames CLI: {exc}"
                        ) from exc

                    if proc.returncode == 0:
                        break
                    if attempt == 0 and proc.returncode in _TRANSIENT_CRASH_CODES:
                        tmp_output.unlink(missing_ok=True)
                        continue
                    detail = (proc.stderr or proc.stdout or "").strip()[-600:]
                    raise TikTokSubtitleError(
                        f"HyperFrames overlay render failed (exit {proc.returncode}): {detail}"
                    )

        if not tmp_output.is_file() or tmp_output.stat().st_size == 0:
            raise TikTokSubtitleError(
                f"HyperFrames render exited 0 but produced no output file: {output_mov_or_webm}"
            )
        tmp_output.replace(output_mov_or_webm)
        committed = True
    finally:
        if not committed:
            tmp_output.unlink(missing_ok=True)
    return output_mov_or_webm
