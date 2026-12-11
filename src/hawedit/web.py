"""Local stdlib studio API; protected execution and publication remain explicit prerequisites."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import http.server
import importlib
import inspect
import json
import math
import os
import re
import socket
import socketserver
import stat
import sys
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Final, Protocol, cast
from urllib.parse import parse_qs, quote, unquote, urlparse

from hawedit.atomic_fs import (
    is_reparse_point,
    is_windows_reserved_name,
    replace_atomic,
    sha256_file,
    validate_zip_member,
    write_text_atomic,
)
from hawedit.cli import use_utf8_streams
from hawedit.http_transport import validate_local_endpoint_url, validate_model_id
from hawedit.studio_artifacts import (
    ArtifactError,
    UnsatisfiableRange,
    byte_range,
    font_bytes,
    open_preview,
)
from hawedit.studio_history import HistoryError, read_historical_job, read_history
from hawedit.studio_private import PrivateDirectory, StudioStorageError
from hawedit.studio_ui import DASHBOARD_HTML as DASHBOARD_HTML
from hawedit.studio_uploads import DEFAULT_MAX_BYTES, UploadError, UploadStore
from hawedit.studio_youtube import YouTubeImports
from hawedit.transcripts import validate_media_id

ROOT = Path(__file__).resolve().parents[2]
PROTECTED_STUDIO_ENV: Final = "HAWEDIT_PROTECTED_STUDIO"

_V8_STYLE_PRESETS: Final[frozenset[str]] = frozenset(
    {"viral_gold", "crimson_punch", "executive_cyan", "luxury_minimal", "broadcast_news"}
)
_V8_DIRECTORS: Final[frozenset[str]] = frozenset({"gemini", "local-omni", "offline"})
_V8_SUB_ENGINES: Final[frozenset[str]] = frozenset({"skia", "libass", "hyperframes"})
_V8_MUSIC_MOODS: Final[frozenset[str]] = frozenset({"none", "curious", "cinematic", "energetic"})
_V8_LOCAL_MODALITIES: Final[frozenset[str]] = frozenset({"omni", "vision", "text"})
_V8_STORY_MODES: Final[frozenset[str]] = frozenset({"auto", "semantic-multicut", "legacy"})
_V8_CUT_PICKER_MODES: Final[frozenset[str]] = frozenset({"stock", "guarded", "unrestricted"})
_V8_CAMERA_PLANNERS: Final[frozenset[str]] = frozenset({"locked", "semi-markov"})
_V8_PLATFORM_PROFILES: Final[frozenset[str]] = frozenset({"reels", "tiktok", "shorts", "generic"})
_V8_VLM_BACKENDS: Final[frozenset[str]] = frozenset({"auto", "cuda-4b", "cactus-mirage", "off"})
_V8_RENDER_TIERS: Final[frozenset[str]] = frozenset({"draft", "master"})
_HEX_COLOR_RE: Final[re.Pattern[str]] = re.compile(r"^#[0-9A-Fa-f]{6}\Z")
_SOURCE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-f0-9]{32}\Z")
_CLIENT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}\Z")
_SAFE_FILENAME_PART_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
_V8_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "engine",
        "style_preset",
        "director",
        "director_model",
        "local_modality",
        "story_mode",
        "allow_web_stock",
        "sub_engine",
        "condense",
        "cold_open",
        "max_clips",
        "brand_accent_hex",
        "speaker_source_id",
        "correction_source_id",
        "transcript_corrections",
        "cloud_consent_token",
        "subtitle_languages",
        "dub_languages",
        "speaker_name_ckb",
        "speaker_role_ckb",
        "end_card_title_ckb",
        "end_card_handle",
        "use_omni_asr",
        "music_mood",
        "enable_local_vlm",
        "vlm_backend",
        "enable_mirage_qa",
        "enable_audio_proofread",
        "enable_broll",
        "max_broll_items",
        "show_cards",
        "show_hook_banner",
        "silence_threshold_ms",
        "cut_picker_mode",
        "camera_planner",
        "platform_profile",
        "export_otio",
        "confidential",
        "render_tier",
    }
)
_V8_ARTIFACT_KINDS: Final[dict[str, tuple[str, str]]] = {
    "mp4": ("mp4", "video/mp4"),
    "social_zip": ("social_zip", "application/zip"),
    "srt": ("srt", "application/x-subrip; charset=utf-8"),
    "edl": ("edl", "text/plain; charset=utf-8"),
    "otio": ("otio", "application/json; charset=utf-8"),
    "cover": ("cover", "image/png"),
    "cover.png": ("cover", "image/png"),
    "director": ("director_json", "application/json; charset=utf-8"),
    "director_json": ("director_json", "application/json; charset=utf-8"),
    "director.json": ("director_json", "application/json; charset=utf-8"),
    "grill": ("grill_json", "application/json; charset=utf-8"),
    "grill_json": ("grill_json", "application/json; charset=utf-8"),
    "grill.json": ("grill_json", "application/json; charset=utf-8"),
    "editorial_plan": ("editorial_plan", "application/json; charset=utf-8"),
    "editorial_plan_json": ("editorial_plan", "application/json; charset=utf-8"),
    "editorial_plan.json": ("editorial_plan", "application/json; charset=utf-8"),
    "camera_plan": ("camera_plan", "application/json; charset=utf-8"),
    "camera_plan_json": ("camera_plan", "application/json; charset=utf-8"),
    "camera_plan.json": ("camera_plan", "application/json; charset=utf-8"),
    "saliency": ("saliency", "application/json; charset=utf-8"),
    "saliency_json": ("saliency", "application/json; charset=utf-8"),
    "saliency.json": ("saliency", "application/json; charset=utf-8"),
    "capcut_zip": ("capcut_zip", "application/zip"),
    "capcut": ("capcut_zip", "application/zip"),
    "premiere_xml": ("premiere_xml", "application/xml; charset=utf-8"),
    "premiere": ("premiere_xml", "application/xml; charset=utf-8"),
    "fcpxml": ("fcpxml", "application/xml; charset=utf-8"),
}
_V8_ALLOWED_FILE_SUFFIXES: Final[tuple[tuple[str, str], ...]] = (
    (".v8.mp4", "video/mp4"),
    (".v8.srt", "application/x-subrip; charset=utf-8"),
    (".v8.edl", "text/plain; charset=utf-8"),
    (".v8.social.zip", "application/zip"),
    (".capcut.zip", "application/zip"),
    (".premiere.xml", "application/xml; charset=utf-8"),
    (".fcpxml", "application/xml; charset=utf-8"),
    (".v8.otio", "application/json; charset=utf-8"),
    (".v8.cover.png", "image/png"),
    (".grill.json", "application/json; charset=utf-8"),
    (".director.json", "application/json; charset=utf-8"),
    (".editorial_plan.json", "application/json; charset=utf-8"),
    (".camera_plan.json", "application/json; charset=utf-8"),
    (".saliency.json", "application/json; charset=utf-8"),
    ("blind-review.html", "text/html; charset=utf-8"),
    ("client-review.html", "text/html; charset=utf-8"),
)
_V8_SMALL_ARTIFACT_LIMIT: Final[int] = 32 * 1024 * 1024
_V8_ETAG_CACHE_MAX: Final[int] = 256
_V8_ETAG_LOCK = threading.Lock()
_V8_ETAG_CACHE: OrderedDict[tuple[int, int, int, int], str] = OrderedDict()
_V8_COVER_CANDS_LOCK = threading.Lock()
_V8_COVER_CANDS_CACHE: OrderedDict[tuple[int, int, int, int, int], list[dict[str, Any]]] = (
    OrderedDict()
)
_MAX_IN_MEMORY_COMPLETED_JOBS: Final[int] = 100
_MAX_ACTIVE_HTTP_JOBS: Final[int] = 2
_MAX_ASR_CACHE_ENTRIES: Final[int] = 128
_MAX_JOB_EVENTS: Final[int] = 256
_MAX_SSE_STREAMS: Final[int] = 16
_SSE_STREAM_SLOTS = threading.BoundedSemaphore(_MAX_SSE_STREAMS)
_SSE_KEEPALIVE_INTERVAL_S: Final[float] = 15.0
_STUDIO_HTML_CSP: Final[str] = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "media-src 'self' blob:; font-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
_ARTIFACT_HTML_CSP: Final[str] = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "media-src 'self' blob:; font-src 'self' data:; connect-src 'none'; "
    "frame-ancestors 'none'; form-action 'none'"
)


class _ParserErrorPolicy(Protocol):
    exit_on_error: bool


class JobQueueFullError(RuntimeError):
    """Raised atomically when submitting a job would exceed the active queue limit."""


class JobTokenConflictError(RuntimeError):
    """Raised when a client_token is reused with a different source or options."""


def _finite_number(value: object, *, default: float = 0.0, ndigits: int | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    num = float(value)
    if not math.isfinite(num):
        return default
    return round(num, ndigits) if ndigits is not None else num


def _options_fingerprint(options: Mapping[str, Any]) -> str:
    return json.dumps(options, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _validate_bounded_opt_text(value: object, name: str, *, max_len: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string or null")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > max_len or any(ord(ch) < 32 for ch in stripped):
        raise ValueError(f"{name} must be bounded text without control characters")
    return stripped


def _extract_repurpose_engine(payload: Mapping[str, Any]) -> str | None:
    top_engine = payload.get("engine")
    raw_opts = payload.get("options")
    opt_engine = raw_opts.get("engine") if isinstance(raw_opts, Mapping) else None
    if top_engine is not None and opt_engine is not None and top_engine != opt_engine:
        raise ValueError("Conflicting engine values between top-level payload and options")
    selected = top_engine if top_engine is not None else opt_engine
    if selected is None:
        return None
    if not isinstance(selected, str) or selected not in {"v8", "legacy"}:
        raise ValueError("Unsupported engine; use 'v8' or 'legacy'")
    return selected


def _parse_v8_repurpose_payload(payload: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Strictly validate a V8 /api/repurpose request payload (D-392)."""
    if "source" in payload:
        raise ValueError(
            "Use a finalized source_id, not a filename or server path; server paths are refused"
        )
    if "transcript_path" in payload or (
        isinstance(payload.get("options"), Mapping) and "transcript_path" in payload["options"]
    ):
        raise ValueError(
            "Server transcript_path is refused; upload media and run with use_omni_asr=true"
        )
    allowed_top = {"schema", "source_id", "client_token", "options"} | _V8_OPTION_KEYS
    unknown_top = set(payload) - allowed_top
    if unknown_top:
        raise ValueError(f"Unsupported V8 repurpose fields: {', '.join(sorted(unknown_top))}")
    if type(payload.get("schema")) is not int or payload.get("schema") != 1:
        raise ValueError("Unsupported generation schema; use schema 1")
    source_id = payload.get("source_id")
    if not isinstance(source_id, str) or not _SOURCE_ID_RE.fullmatch(source_id):
        raise ValueError(
            "Use a finalized source_id, not a filename or server path; server paths are refused"
        )
    client_token = payload.get("client_token")
    if not isinstance(client_token, str) or not _CLIENT_TOKEN_RE.fullmatch(client_token):
        raise ValueError("client_token must be 16-128 ASCII identifier characters")

    merged: dict[str, Any] = {}
    raw_options = payload.get("options")
    if raw_options is not None:
        if not isinstance(raw_options, dict) or any(not isinstance(k, str) for k in raw_options):
            raise ValueError("Studio options must be an object with string fields")
        unknown_opts = set(raw_options) - _V8_OPTION_KEYS
        if unknown_opts:
            raise ValueError(f"Unsupported V8 studio options: {', '.join(sorted(unknown_opts))}")
        merged.update(raw_options)

    for key in _V8_OPTION_KEYS:
        if key in payload:
            if key in merged and merged[key] != payload[key]:
                raise ValueError(f"Conflicting values for V8 option '{key}'")
            merged[key] = payload[key]

    style_preset = merged.get("style_preset", "viral_gold")
    if not isinstance(style_preset, str) or style_preset not in _V8_STYLE_PRESETS:
        raise ValueError(
            f"Unsupported style_preset {style_preset!r}; choose one of {sorted(_V8_STYLE_PRESETS)}"
        )
    director = merged.get("director", "offline")
    if not isinstance(director, str) or director not in _V8_DIRECTORS:
        raise ValueError(
            f"Unsupported director {director!r}; choose one of {sorted(_V8_DIRECTORS)}"
        )
    if director == "gemini" and merged.get("cloud_consent_token") != client_token:
        raise ValueError("Gemini requires cloud consent for this job")
    sub_engine = merged.get("sub_engine", "skia")
    if not isinstance(sub_engine, str) or sub_engine not in _V8_SUB_ENGINES:
        raise ValueError(
            f"Unsupported sub_engine {sub_engine!r}; choose one of {sorted(_V8_SUB_ENGINES)}"
        )

    condense = merged.get("condense", True)
    if type(condense) is not bool:
        raise ValueError("condense must be a boolean")
    cold_open = merged.get("cold_open", True)
    if type(cold_open) is not bool:
        raise ValueError("cold_open must be a boolean")

    max_clips = merged.get("max_clips", 3)
    if type(max_clips) is not int or not (1 <= max_clips <= 10):
        raise ValueError("max_clips must be an integer between 1 and 10")

    brand_accent_hex = _validate_bounded_opt_text(
        merged.get("brand_accent_hex"), "brand_accent_hex", max_len=16
    )
    if brand_accent_hex is not None and not _HEX_COLOR_RE.fullmatch(brand_accent_hex):
        raise ValueError("brand_accent_hex must be a #RRGGBB hex color")

    speaker_name_ckb = _validate_bounded_opt_text(
        merged.get("speaker_name_ckb"), "speaker_name_ckb", max_len=120
    )
    speaker_role_ckb = _validate_bounded_opt_text(
        merged.get("speaker_role_ckb"), "speaker_role_ckb", max_len=120
    )
    if speaker_role_ckb and not speaker_name_ckb:
        raise ValueError("A speaker credit role requires a speaker name")
    if speaker_name_ckb and merged.get("speaker_source_id") != source_id:
        raise ValueError("Confirm the speaker credit for this source")
    end_card_title_ckb = _validate_bounded_opt_text(
        merged.get("end_card_title_ckb"), "end_card_title_ckb", max_len=120
    )
    end_card_handle = _validate_bounded_opt_text(
        merged.get("end_card_handle"), "end_card_handle", max_len=80
    )

    if "use_omni_asr" in merged:
        use_omni_asr = merged["use_omni_asr"]
        if type(use_omni_asr) is not bool:
            raise ValueError("use_omni_asr must be a boolean")
    else:
        use_omni_asr = True
    music_mood = merged.get("music_mood", "none")
    if not isinstance(music_mood, str) or music_mood not in _V8_MUSIC_MOODS:
        raise ValueError(
            f"Unsupported music_mood {music_mood!r}; choose one of {sorted(_V8_MUSIC_MOODS)}"
        )

    director_model = _validate_bounded_opt_text(
        merged.get("director_model"), "director_model", max_len=160
    )
    if director_model is not None:
        if director == "gemini":
            director_model = validate_model_id(director_model, label="director_model")
        else:
            if (
                any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in director_model)
                or any(bad in director_model for bad in ("?", "#", "\\", ".."))
                or director_model.startswith("/")
                or director_model.endswith("/")
                or director_model.count("/") > 1
                or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._:-]*(?:/[A-Za-z0-9][A-Za-z0-9._:-]*)?",
                    director_model,
                )
            ):
                raise ValueError(f"director_model contains invalid characters: {director_model!r}")
    raw_local_modality = merged.get("local_modality")
    if raw_local_modality is None or raw_local_modality == "" or raw_local_modality == "auto":
        local_modality: str | None = None
    elif isinstance(raw_local_modality, str) and raw_local_modality in _V8_LOCAL_MODALITIES:
        local_modality = raw_local_modality
    else:
        raise ValueError(
            f"Unsupported local_modality {raw_local_modality!r}; "
            f"choose one of {sorted(_V8_LOCAL_MODALITIES)}"
        )

    raw_story_mode = merged.get("story_mode", "auto")
    if raw_story_mode is None or raw_story_mode == "":
        story_mode = "auto"
    elif isinstance(raw_story_mode, str) and raw_story_mode in _V8_STORY_MODES:
        story_mode = raw_story_mode
    else:
        raise ValueError(
            f"Unsupported story_mode {raw_story_mode!r}; choose one of {sorted(_V8_STORY_MODES)}"
        )
    if director == "offline" and story_mode == "semantic-multicut":
        raise ValueError(
            "story_mode='semantic-multicut' requires director='local-omni' or 'gemini' "
            "(cannot be combined with director='offline')"
        )

    allow_web_stock = merged.get("allow_web_stock", False)
    if type(allow_web_stock) is not bool:
        raise ValueError("allow_web_stock must be a boolean")

    enable_local_vlm_opt: bool | None = None
    if "enable_local_vlm" in merged:
        raw_vlm = merged["enable_local_vlm"]
        if type(raw_vlm) is not bool:
            raise ValueError("enable_local_vlm must be a boolean")
        enable_local_vlm_opt = raw_vlm

    vlm_backend_opt: str | None = None
    if "vlm_backend" in merged and merged["vlm_backend"] is not None:
        raw_vb = merged["vlm_backend"]
        if not isinstance(raw_vb, str) or raw_vb not in _V8_VLM_BACKENDS:
            raise ValueError(
                f"Unsupported vlm_backend {raw_vb!r}; choose one of {sorted(_V8_VLM_BACKENDS)}"
            )
        vlm_backend_opt = raw_vb

    enable_mirage_qa_opt: bool | None = None
    if "enable_mirage_qa" in merged:
        raw_mq = merged["enable_mirage_qa"]
        if type(raw_mq) is not bool:
            raise ValueError("enable_mirage_qa must be a boolean")
        enable_mirage_qa_opt = raw_mq

    enable_audio_proofread_opt: bool | None = None
    if "enable_audio_proofread" in merged and merged["enable_audio_proofread"] is not None:
        raw_ap = merged["enable_audio_proofread"]
        if type(raw_ap) is not bool:
            raise ValueError("enable_audio_proofread must be a boolean")
        enable_audio_proofread_opt = raw_ap

    enable_broll_opt: bool | None = None
    if "enable_broll" in merged:
        raw_eb = merged["enable_broll"]
        if type(raw_eb) is not bool:
            raise ValueError("enable_broll must be a boolean")
        enable_broll_opt = raw_eb

    max_broll_items_opt: int | None = None
    if "max_broll_items" in merged and merged["max_broll_items"] is not None:
        raw_mb = merged["max_broll_items"]
        if type(raw_mb) is not int or not (0 <= raw_mb <= 8):
            raise ValueError("max_broll_items must be an integer between 0 and 8")
        max_broll_items_opt = raw_mb

    show_cards_opt: bool | None = None
    if "show_cards" in merged:
        raw_sc = merged["show_cards"]
        if type(raw_sc) is not bool:
            raise ValueError("show_cards must be a boolean")
        show_cards_opt = raw_sc

    show_hook_banner_opt: bool | None = None
    if "show_hook_banner" in merged:
        raw_hb = merged["show_hook_banner"]
        if type(raw_hb) is not bool:
            raise ValueError("show_hook_banner must be a boolean")
        show_hook_banner_opt = raw_hb

    silence_threshold_opt: int | None = None
    if "silence_threshold_ms" in merged and merged["silence_threshold_ms"] is not None:
        raw_st = merged["silence_threshold_ms"]
        if type(raw_st) is not int or not (0 <= raw_st <= 3_000):
            raise ValueError("silence_threshold_ms must be an integer between 0 and 3000")
        silence_threshold_opt = raw_st

    cut_picker_mode = merged.get("cut_picker_mode", "stock")
    if not isinstance(cut_picker_mode, str) or cut_picker_mode not in _V8_CUT_PICKER_MODES:
        raise ValueError(
            f"Unsupported cut_picker_mode {cut_picker_mode!r}; "
            f"choose one of {sorted(_V8_CUT_PICKER_MODES)}"
        )
    camera_planner = merged.get("camera_planner", "locked")
    if not isinstance(camera_planner, str) or camera_planner not in _V8_CAMERA_PLANNERS:
        raise ValueError(
            f"Unsupported camera_planner {camera_planner!r}; "
            f"choose one of {sorted(_V8_CAMERA_PLANNERS)}"
        )
    platform_profile = merged.get("platform_profile", "reels")
    if not isinstance(platform_profile, str) or platform_profile not in _V8_PLATFORM_PROFILES:
        raise ValueError(
            f"Unsupported platform_profile {platform_profile!r}; "
            f"choose one of {sorted(_V8_PLATFORM_PROFILES)}"
        )
    export_otio = merged.get("export_otio", False)
    if type(export_otio) is not bool:
        raise ValueError("export_otio must be a boolean")
    render_tier = merged.get("render_tier", "master")
    if not isinstance(render_tier, str) or render_tier not in _V8_RENDER_TIERS:
        raise ValueError(
            f"Unsupported render_tier {render_tier!r}; choose one of {sorted(_V8_RENDER_TIERS)}"
        )
    confidential = merged.get("confidential", False)
    if type(confidential) is not bool:
        raise ValueError("confidential must be a boolean")
    if confidential:
        if director == "gemini":
            raise ValueError(
                "confidential mode refuses Gemini cloud director; use 'offline' or 'local-omni'"
            )
        if allow_web_stock:
            raise ValueError("confidential mode refuses allow_web_stock=True external egress")

    normalized: dict[str, Any] = {
        "engine": "v8",
        "style_preset": style_preset,
        "director": director,
        "sub_engine": sub_engine,
        "condense": condense,
        "cold_open": cold_open,
        "music_mood": music_mood,
        "max_clips": max_clips,
        "brand_accent_hex": brand_accent_hex,
        "speaker_name_ckb": speaker_name_ckb,
        "speaker_role_ckb": speaker_role_ckb,
        "end_card_title_ckb": end_card_title_ckb,
        "end_card_handle": end_card_handle,
        "use_omni_asr": use_omni_asr,
        "cut_picker_mode": cut_picker_mode,
        "camera_planner": camera_planner,
        "platform_profile": platform_profile,
        "export_otio": export_otio,
        "confidential": confidential,
    }
    if director_model is not None:
        normalized["director_model"] = director_model
    if local_modality is not None:
        normalized["local_modality"] = local_modality
    if story_mode != "auto":
        normalized["story_mode"] = story_mode
    if allow_web_stock:
        normalized["allow_web_stock"] = True
    if enable_local_vlm_opt is not None:
        normalized["enable_local_vlm"] = enable_local_vlm_opt
    if vlm_backend_opt is not None:
        normalized["vlm_backend"] = vlm_backend_opt
    if enable_mirage_qa_opt is not None:
        normalized["enable_mirage_qa"] = enable_mirage_qa_opt
    if enable_audio_proofread_opt is not None:
        normalized["enable_audio_proofread"] = enable_audio_proofread_opt
    if enable_broll_opt is not None:
        normalized["enable_broll"] = enable_broll_opt
    if max_broll_items_opt is not None:
        normalized["max_broll_items"] = max_broll_items_opt
    if show_cards_opt is not None:
        normalized["show_cards"] = show_cards_opt
    if show_hook_banner_opt is not None:
        normalized["show_hook_banner"] = show_hook_banner_opt
    if silence_threshold_opt is not None:
        normalized["silence_threshold_ms"] = silence_threshold_opt
    if render_tier != "master":
        normalized["render_tier"] = render_tier
    corrections = merged.get("transcript_corrections", [])
    if not isinstance(corrections, list) or len(corrections) > 32:
        raise ValueError("Expected at most 32 transcript corrections")
    if corrections:
        if merged.get("correction_source_id") != source_id:
            raise ValueError("Confirm transcript corrections for this source")
        from hawedit.v8.schema import WordRepair

        checked = []
        indices = set()
        for row in corrections:
            if not isinstance(row, dict):
                raise ValueError("Expected a transcript correction")
            repair = WordRepair.from_dict(row)
            if (
                max(len(repair.original), len(repair.repaired)) > 100
                or repair.reason != "native editor"
                or repair.word_index in indices
            ):
                raise ValueError("Invalid or duplicate transcript correction")
            indices.add(repair.word_index)
            checked.append(repair.to_dict())
        normalized["transcript_corrections"] = checked
        normalized["correction_source_id"] = source_id
    for option_name in ("subtitle_languages", "dub_languages"):
        tracks = merged.get(option_name, [])
        if (
            not isinstance(tracks, list)
            or len(tracks) > 2
            or any(v not in ("ar", "en") for v in tracks)
        ):
            raise ValueError(f"{option_name} must list Arabic or English language codes")
        if tracks:
            normalized[option_name] = list(dict.fromkeys(tracks))
    if director == "gemini":
        normalized["cloud_consent_token"] = client_token
    if speaker_name_ckb:
        normalized["speaker_source_id"] = source_id
    return source_id, client_token, normalized


def _plain_fs_entry(info: os.stat_result, *, directory: bool) -> None:
    reparse = sys.platform == "win32" and bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if reparse or not valid or (not directory and info.st_nlink != 1):
        raise ArtifactError("Linked or non-regular artifact path is refused", status=409)


def _validate_safe_rel_parts(parts: tuple[str, ...]) -> tuple[str, ...]:
    if not parts or len(parts) > 4:
        raise ArtifactError("Invalid artifact path scope", status=400)
    for part in parts:
        if (
            not part
            or part in {".", ".."}
            or ".." in part
            or part.endswith((".", " "))
            or not _SAFE_FILENAME_PART_RE.fullmatch(part)
            or is_windows_reserved_name(part)
        ):
            raise ArtifactError("Path traversal or unsafe artifact segment refused", status=400)
    return parts


def _resolve_safe_job_file(jobs_root: Path, job_id: str, rel_parts: tuple[str, ...]) -> Path:
    try:
        validate_media_id(job_id)
    except ValueError as exc:
        raise ArtifactError("Invalid studio job identifier", status=400) from exc
    clean_parts = _validate_safe_rel_parts(rel_parts)
    root = jobs_root.absolute()
    try:
        _plain_fs_entry(root.lstat(), directory=True)
        current = root / job_id
        _plain_fs_entry(current.lstat(), directory=True)
        for index, part in enumerate(clean_parts):
            current = current / part
            _plain_fs_entry(current.lstat(), directory=index < len(clean_parts) - 1)
    except FileNotFoundError as exc:
        raise ArtifactError("Requested studio artifact was not found", status=404) from exc
    except OSError as exc:
        raise ArtifactError("Studio artifact storage is unavailable", status=503) from exc
    return current


def _read_safe_job_file_bytes(
    jobs_root: Path, job_id: str, rel_parts: tuple[str, ...], *, max_bytes: int
) -> tuple[bytes, str]:
    target = _resolve_safe_job_file(jobs_root, job_id, rel_parts)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        before = target.lstat()
        with os.fdopen(os.open(target, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            _plain_fs_entry(opened, directory=False)
            if (before.st_dev, before.st_ino, before.st_size) != (
                opened.st_dev,
                opened.st_ino,
                opened.st_size,
            ):
                raise ArtifactError("Artifact changed while opening", status=409)
            if opened.st_size > max_bytes:
                raise ArtifactError("Artifact exceeds download limit", status=413)
            data = stream.read(max_bytes + 1)
            if len(data) != opened.st_size:
                raise ArtifactError("Artifact changed while reading", status=409)
    except ArtifactError:
        raise
    except FileNotFoundError as exc:
        raise ArtifactError("Requested studio artifact was not found", status=404) from exc
    except OSError as exc:
        raise ArtifactError("Studio artifact storage is unavailable", status=503) from exc
    return data, hashlib.sha256(data).hexdigest()


def _content_type_for_v8_filename(filename: str) -> str | None:
    lower = filename.lower()
    for suffix, ctype in _V8_ALLOWED_FILE_SUFFIXES:
        if lower == suffix or lower.endswith(suffix):
            return ctype
    return None


def _job_relative_parts(job_dir: Path, path_value: object) -> tuple[str, ...] | None:
    if path_value is None:
        return None
    raw = Path(str(path_value))
    if not raw.is_file():
        return None
    try:
        rel = raw.resolve().relative_to(job_dir.resolve())
    except ValueError:
        return None
    parts = tuple(rel.parts)
    try:
        return _validate_safe_rel_parts(parts)
    except ArtifactError:
        return None


def _build_v8_episode_config(config_cls: Any, opts: Mapping[str, Any]) -> Any:
    """Construct V8EpisodeConfig matching its declared fields without silent drops."""
    speaker_name = opts.get("speaker_name_ckb")
    speaker_role = opts.get("speaker_role_ckb")
    speaker_bio = (speaker_name, speaker_role) if speaker_name else None
    end_title = opts.get("end_card_title_ckb")
    end_handle = opts.get("end_card_handle")
    end_card = (end_title, None, end_handle) if end_title else None

    candidates: dict[str, Any] = {
        "style_preset": str(opts.get("style_preset", "viral_gold")),
        "director": str(opts.get("director", "offline")),
        "director_backend": str(opts.get("director", "offline")),
        "director_model": opts.get("director_model"),
        "local_modality": opts.get("local_modality"),
        "story_mode": str(opts.get("story_mode") or "auto"),
        "allow_web_stock": bool(opts.get("allow_web_stock", False)),
        "sub_engine": str(opts.get("sub_engine", "skia")),
        "condense": bool(opts.get("condense", True)),
        "cold_open": bool(opts.get("cold_open", True)),
        "max_clips": int(opts.get("max_clips", 3)),
        "brand_accent_hex": opts.get("brand_accent_hex"),
        "subtitle_languages": tuple(opts.get("subtitle_languages", ())),
        "dub_languages": tuple(opts.get("dub_languages", ())),
        "speaker_bio": speaker_bio,
        "speaker_name_ckb": speaker_name,
        "speaker_role_ckb": speaker_role,
        "end_card": end_card,
        "end_card_title_ckb": end_title,
        "end_card_handle": end_handle,
        "music_mood": str(opts.get("music_mood", "none")),
        "progress_bar": bool(opts.get("progress_bar", False)),
        "show_hook_banner": bool(opts.get("show_hook_banner", False)),
        "show_cards": bool(opts.get("show_cards", False)),
        # Studio keeps subtitle-free clean bases by default for instant editor remux (D-425).
        "keep_clean_base": bool(opts.get("keep_clean_base", True)),
        "render_tier": str(opts.get("render_tier", "master")),
        # Studio Web defaults local 4B CUDA VLMs off unless vlm_backend/enable_local_vlm opted in.
        "enable_local_vlm": bool(opts.get("enable_local_vlm", False)),
        "vlm_backend": opts.get("vlm_backend"),
        "enable_mirage_qa": bool(opts.get("enable_mirage_qa", False)),
        "enable_audio_proofread": opts.get("enable_audio_proofread"),
        "enable_broll": bool(opts.get("enable_broll", True)),
        "max_broll_items": int(opts.get("max_broll_items", 4)),
        "silence_threshold_ms": int(opts.get("silence_threshold_ms", 650)),
        "cut_picker_mode": str(opts.get("cut_picker_mode", "stock")),
        "camera_planner": str(opts.get("camera_planner", "locked")),
        "platform_profile": str(opts.get("platform_profile", "reels")),
        "export_otio": bool(opts.get("export_otio", False)),
        "confidential": bool(opts.get("confidential", False)),
    }
    if opts.get("director") == "local-omni":
        from hawedit.v8.director import DEFAULT_OMNI_URL, OMNI_URL_ENV

        url = os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL
        url = validate_local_endpoint_url(url, label="studio.omni_url", require_loopback=True)
        candidates["omni_url"] = url
    if opts.get("transcript_corrections"):
        from hawedit.v8.schema import WordRepair

        candidates["transcript_corrections"] = tuple(
            WordRepair.from_dict(r) for r in opts["transcript_corrections"]
        )
    if isinstance(config_cls, type) and dataclasses.is_dataclass(config_cls):
        field_names = {f.name for f in dataclasses.fields(config_cls)}
        kwargs = {k: v for k, v in candidates.items() if k in field_names}
        return config_cls(**kwargs)
    return config_cls(**candidates)


def protected_studio_enabled(
    env: Mapping[str, str] | None = None,
    *,
    protected: bool | None = None,
) -> bool:
    """Return True when protected host admission (503 stub) is requested (A3, D-337)."""
    if protected is not None:
        return bool(protected)
    environ = os.environ if env is None else env
    raw = environ.get(PROTECTED_STUDIO_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


@dataclass
class JobInfo:
    """Represents an active or completed repurposing job."""

    job_id: str
    source: str
    status: str
    stage: str
    stage_index: int
    progress_percent: int
    created_at: float
    updated_at: float
    headline: str
    clips: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    client_token: str | None = None
    options: dict[str, Any] = field(default_factory=dict)
    stages: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "source": self.source,
            "status": self.status,
            "stage": self.stage,
            "stage_index": self.stage_index,
            "progress_percent": self.progress_percent,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "headline": self.headline,
            "clips": self.clips,
            "error": self.error,
            "client_token": self.client_token,
            "options": self.options,
        }
        if self.stages:
            payload["stages"] = [dict(row) for row in self.stages]
        return payload


def _read_measured_summary(path: Path) -> tuple[float, str]:
    if not path.is_file():
        return 0.0, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0.0, ""
    if not isinstance(data, dict):
        return 0.0, ""
    file_info = data.get("file")
    video_info = data.get("video")
    duration_ms = (
        video_info.get("duration_ms", 0)
        if isinstance(video_info, dict)
        else data.get("duration_ms", 0)
    )
    sha256 = file_info.get("sha256", "") if isinstance(file_info, dict) else data.get("sha256", "")
    duration_s = (
        round(float(duration_ms) / 1000.0, 2)
        if not isinstance(duration_ms, bool)
        and isinstance(duration_ms, int | float)
        and math.isfinite(float(duration_ms))
        and float(duration_ms) > 0.0
        else 0.0
    )
    return duration_s, str(sha256) if isinstance(sha256, str) else ""


class JobManager:
    """Thread-safe persistent job manager coordinating background stage execution."""

    def __init__(self, jobs_dir: Path | None = None, *, create_dir: bool = True) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._exec_lock = threading.Lock()
        self._save_locks_guard = threading.Lock()
        self._save_locks: dict[str, threading.Lock] = {}
        self._save_lock_refs: dict[str, int] = {}
        self._clip_locks: dict[tuple[str, str], threading.Lock] = {}
        self._clip_lock_refs: dict[tuple[str, str], int] = {}
        self._persisting_counts: dict[str, int] = {}
        self._retired_save_jobs: set[str] = set()
        self._persist_seq: dict[str, int] = {}
        self._persisted_seq: dict[str, int] = {}
        self._jobs: dict[str, JobInfo] = {}
        self._live_jobs: dict[str, None] = {}
        self._desktop_jobs: set[str] = set()
        self._source_integrity: dict[str, tuple[str, bool]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._event_seq: dict[str, int] = {}
        self._stages: dict[str, list[dict[str, str]]] = {}
        self._jobs_dir = jobs_dir or (ROOT / "work" / "jobs")
        if create_dir:
            self._jobs_dir.mkdir(parents=True, exist_ok=True)
        if self._jobs_dir.is_dir():
            self._load_persisted_jobs()

    def _load_persisted_jobs(self) -> None:
        for job_file in self._jobs_dir.glob("*/job.json"):
            try:
                st = job_file.lstat()
                if (
                    stat.S_ISLNK(st.st_mode)
                    or is_reparse_point(st)
                    or not stat.S_ISREG(st.st_mode)
                    or st.st_size > 8 * 1024 * 1024
                ):
                    continue
                raw_text = ""
                for attempt in range(5):
                    try:
                        raw_text = job_file.read_text(encoding="utf-8")
                        break
                    except OSError as exc:
                        is_win_transient = isinstance(exc, PermissionError) or (
                            getattr(exc, "winerror", None) in (5, 32)
                        )
                        if attempt >= 4 or not is_win_transient:
                            raise
                        time.sleep(0.01 * (2**attempt))
                data = json.loads(raw_text)
                job = JobInfo(**data)
                if job.status in {"queued", "running"}:
                    job.status = "interrupted"
                    if not job.error:
                        job.error = "Interrupted by studio server restart"
                self._jobs[job.job_id] = job
                if job.stages:
                    self._stages[job.job_id] = [dict(row) for row in job.stages]
            except (OSError, ValueError, TypeError):
                continue
        with self._lock:
            self._prune_completed_locked()

    @contextmanager
    def _job_save_lock(self, job_id: str) -> Iterator[threading.Lock]:
        with self._save_locks_guard:
            lock = self._save_locks.get(job_id)
            if lock is None:
                lock = threading.Lock()
                self._save_locks[job_id] = lock
            self._save_lock_refs[job_id] = self._save_lock_refs.get(job_id, 0) + 1
        try:
            lock.acquire()
            try:
                yield lock
            finally:
                lock.release()
        finally:
            with self._save_locks_guard:
                remaining = self._save_lock_refs.get(job_id, 1) - 1
                if remaining <= 0:
                    self._save_lock_refs.pop(job_id, None)
                    if self._persisting_counts.get(job_id, 0) <= 0:
                        if job_id in self._retired_save_jobs:
                            self._save_locks.pop(job_id, None)
                            self._persisted_seq.pop(job_id, None)
                            self._retired_save_jobs.discard(job_id)
                        elif job_id not in self._persisted_seq:
                            self._save_locks.pop(job_id, None)
                else:
                    self._save_lock_refs[job_id] = remaining

    @contextmanager
    def _clip_mutation_lock(self, job_id: str, clip_id: str) -> Iterator[threading.Lock]:
        """Refcounted per-(job, clip) lock for Studio editor edits, independent of _exec_lock."""
        key = (job_id, clip_id)
        with self._save_locks_guard:
            lock = self._clip_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._clip_locks[key] = lock
            self._clip_lock_refs[key] = self._clip_lock_refs.get(key, 0) + 1
        try:
            lock.acquire()
            try:
                yield lock
            finally:
                lock.release()
        finally:
            with self._save_locks_guard:
                remaining = self._clip_lock_refs.get(key, 1) - 1
                if remaining <= 0:
                    self._clip_lock_refs.pop(key, None)
                    self._clip_locks.pop(key, None)
                else:
                    self._clip_lock_refs[key] = remaining

    def _snapshot_job_locked(self, job: JobInfo) -> tuple[str, str, int]:
        """Serialize ``job`` while ``self._lock`` is held so disk writes happen lock-free."""
        stages = self._stages.get(job.job_id)
        if stages:
            job.stages = [dict(row) for row in stages]
        seq = self._persist_seq.get(job.job_id, 0) + 1
        self._persist_seq[job.job_id] = seq
        return job.job_id, json.dumps(job.to_dict(), indent=2, allow_nan=False), seq

    def persisting_job_ids(self) -> set[str]:
        with self._save_locks_guard:
            return {jid for jid, count in self._persisting_counts.items() if count > 0}

    def _persist_job_snapshot(self, job_id: str, payload: str, seq: int | None = None) -> None:
        with self._save_locks_guard:
            self._persisting_counts[job_id] = self._persisting_counts.get(job_id, 0) + 1
        try:
            with self._job_save_lock(job_id):
                if seq is not None:
                    with self._save_locks_guard:
                        if seq <= self._persisted_seq.get(job_id, 0):
                            return
                job_folder = self._jobs_dir / job_id
                job_folder.mkdir(parents=True, exist_ok=True)
                target_file = job_folder / "job.json"
                write_text_atomic(target_file, payload)
                if seq is not None:
                    with self._save_locks_guard:
                        self._persisted_seq[job_id] = seq
        finally:
            with self._save_locks_guard:
                remaining = self._persisting_counts.get(job_id, 1) - 1
                if remaining <= 0:
                    self._persisting_counts.pop(job_id, None)
                    if (
                        job_id in self._retired_save_jobs
                        and self._save_lock_refs.get(job_id, 0) <= 0
                    ):
                        self._save_locks.pop(job_id, None)
                        self._persisted_seq.pop(job_id, None)
                        self._retired_save_jobs.discard(job_id)
                else:
                    self._persisting_counts[job_id] = remaining

    def _save_job(self, job: JobInfo) -> None:
        job_id, payload, seq = self._snapshot_job_locked(job)
        self._persist_job_snapshot(job_id, payload, seq)

    def _remove_job_locked(self, job_id: str) -> None:
        self._jobs.pop(job_id, None)
        self._live_jobs.pop(job_id, None)
        self._desktop_jobs.discard(job_id)
        self._source_integrity.pop(job_id, None)
        self._events.pop(job_id, None)
        self._event_seq.pop(job_id, None)
        self._stages.pop(job_id, None)
        self._persist_seq.pop(job_id, None)
        with self._save_locks_guard:
            if (
                self._persisting_counts.get(job_id, 0) > 0
                or self._save_lock_refs.get(job_id, 0) > 0
            ):
                self._retired_save_jobs.add(job_id)
            else:
                self._save_locks.pop(job_id, None)
                self._persisted_seq.pop(job_id, None)
                self._retired_save_jobs.discard(job_id)
            for clip_key in [k for k in self._clip_locks if k[0] == job_id]:
                if self._clip_lock_refs.get(clip_key, 0) <= 0:
                    self._clip_locks.pop(clip_key, None)
        self._cond.notify_all()

    def _fail_job_safely(self, job_id: str, error_msg: str) -> None:
        """Transition job + SSE to failed and persist best-effort without leaking active slots."""
        err_snap: tuple[str, str, int] | None = None
        with self._lock:
            if job_id in self._jobs:
                job = self._jobs[job_id]
                job.status = "failed"
                job.error = error_msg
                job.updated_at = time.time()
                self._append_event_locked(
                    job_id,
                    "failed",
                    {
                        "job_id": job_id,
                        "status": "failed",
                        "error": job.error,
                    },
                )
                try:
                    err_snap = self._snapshot_job_locked(job)
                except ValueError:
                    err_snap = None
                self._prune_completed_locked()
        if err_snap is not None:
            with suppress(OSError, StudioStorageError, ValueError):
                self._persist_job_snapshot(*err_snap)

    def _prune_completed_locked(self) -> None:
        completed_ids = [
            jid for jid, info in self._jobs.items() if info.status not in {"queued", "running"}
        ]
        if len(completed_ids) <= _MAX_IN_MEMORY_COMPLETED_JOBS:
            return
        completed_ids.sort(key=lambda jid: self._jobs[jid].updated_at)
        evict_count = len(completed_ids) - _MAX_IN_MEMORY_COMPLETED_JOBS
        for stale_id in completed_ids[:evict_count]:
            self._remove_job_locked(stale_id)

    def _append_event_locked(self, job_id: str, event_name: str, data: dict[str, Any]) -> None:
        bucket = self._events.setdefault(job_id, [])
        seq = self._event_seq.get(job_id, 0) + 1
        self._event_seq[job_id] = seq
        bucket.append({"seq": seq, "event": event_name, "data": data})
        if len(bucket) > _MAX_JOB_EVENTS:
            del bucket[: len(bucket) - _MAX_JOB_EVENTS]
        self._cond.notify_all()

    def is_live_job(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._live_jobs

    def _format_live_job_locked(self, job_id: str) -> dict[str, Any] | None:
        if job_id not in self._live_jobs or job_id not in self._jobs:
            return None
        job = self._jobs[job_id]
        data = job.to_dict()
        data["historical"] = False
        data["stages"] = list(self._stages.get(job_id, []))
        data["publication_verified"] = False
        is_v8_job = isinstance(job.options, Mapping) and job.options.get("engine") == "v8"
        data["v8_verified"] = bool(
            job.status == "completed"
            and is_v8_job
            and job.clips
            and all(
                isinstance(clip, Mapping) and clip.get("preview_verified") is True
                for clip in job.clips
            )
        )
        review_url = next(
            (
                clip.get("review_sheet_url")
                for clip in job.clips
                if isinstance(clip, dict) and clip.get("review_sheet_url")
            ),
            None,
        )
        if review_url is not None:
            data["review_sheet_url"] = review_url
        return data

    def get_live_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._format_live_job_locked(job_id)

    def get_live_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            result: list[dict[str, Any]] = []
            for jid in self._live_jobs:
                formatted = self._format_live_job_locked(jid)
                if formatted is not None:
                    result.append(formatted)
            return result

    def active_queue_depth(self, *, client_token: str | None = None) -> int:
        with self._lock:
            if client_token and any(j.client_token == client_token for j in self._jobs.values()):
                return 0
            return sum(1 for j in self._jobs.values() if j.status in {"queued", "running"})

    def active_job(self) -> dict[str, Any] | None:
        with self._lock:
            live = [
                self._jobs[jid]
                for jid in self._live_jobs
                if jid in self._jobs and self._jobs[jid].status in {"queued", "running"}
            ]
            if not live:
                return None
            newest = max(live, key=lambda j: (j.updated_at, j.created_at))
            return {
                "job_id": newest.job_id,
                "status": newest.status,
                "stage": newest.stage,
                "progress_percent": newest.progress_percent,
            }

    def latest_completed_reel(self) -> dict[str, Any] | None:
        with self._lock:
            completed = [
                self._jobs[jid]
                for jid in self._live_jobs
                if jid in self._jobs
                and self._jobs[jid].status == "completed"
                and self._jobs[jid].clips
            ]
            if not completed:
                return None
            newest = max(completed, key=lambda j: (j.updated_at, j.created_at))
            clip = newest.clips[0]
            return {
                "job_id": newest.job_id,
                "clip_id": clip.get("clip_id"),
                "preview_url": clip.get("preview_url"),
                "headline": clip.get("headline"),
            }

    def read_events_since(
        self, job_id: str, after_seq: int, *, timeout: float = 1.0
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return (new_events, is_terminal) waiting up to timeout while job is active."""
        with self._cond:
            bucket = self._events.get(job_id)
            cur_seq = max(self._event_seq.get(job_id, 0), int(bucket[-1]["seq"]) if bucket else 0)
            job = self._jobs.get(job_id)
            if cur_seq <= after_seq and (job is not None and job.status in {"queued", "running"}):
                self._cond.wait(timeout=timeout)
                job = self._jobs.get(job_id)
                bucket = self._events.get(job_id)
            events = (
                [dict(item) for item in bucket if int(item["seq"]) > after_seq] if bucket else []
            )
            terminal = job is None or job.status not in {"queued", "running"}
            return events, terminal

    def get_all_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(
                self._jobs.values(),
                key=lambda j: j.created_at,
                reverse=True,
            )
            return [j.to_dict() for j in ordered]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job is not None else None

    def update_job_caption(
        self, job_id: str, headline: str, summary: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            if job_id not in self._jobs:
                return None
            job = self._jobs[job_id]
            job.headline = headline
            job.updated_at = time.time()
            if job.clips:
                job.clips[0]["headline"] = headline
            snap = self._snapshot_job_locked(job)
            result = job.to_dict()
        self._persist_job_snapshot(*snap)
        return result

    def _start_worker(self, job_id: str) -> None:
        thread = threading.Thread(
            target=self._run_job_stages,
            args=(job_id,),
            daemon=True,
        )
        thread.start()

    def submit_job(
        self,
        source: str,
        client_token: str | None = None,
        options: dict[str, Any] | None = None,
        *,
        start_worker: bool = True,
        desktop_mode: bool = False,
        max_active: int | None = None,
        source_sha256: str | None = None,
        source_hash_verified: bool = False,
    ) -> dict[str, Any]:
        normalized_options = dict(options) if options is not None else {}
        options_fp = _options_fingerprint(normalized_options)
        with self._lock:
            if client_token:
                for existing in self._jobs.values():
                    if existing.client_token == client_token:
                        if (
                            existing.source != source
                            or _options_fingerprint(existing.options) != options_fp
                        ):
                            raise JobTokenConflictError(
                                "client_token is already bound to a different source or options"
                            )
                        return existing.to_dict()
            if max_active is not None:
                active = sum(1 for j in self._jobs.values() if j.status in {"queued", "running"})
                if active >= max_active:
                    raise JobQueueFullError(
                        "Studio already has active or queued renders; wait for "
                        "them to finish before starting another."
                    )
            job_id = f"job-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
            now = time.time()
            source_p = Path(source)
            clips: list[dict[str, Any]] = (
                []
                if desktop_mode
                else [
                    {
                        "clip_id": f"{source_p.stem}-clip-01",
                        "duration_s": 0.0,
                        "headline": f"«شۆرت لە {source_p.name}»",
                        "video_url": f"/media/{source_p.stem}-clip-01.mp4",
                        "poster_url": "",
                        "virality_score": None,
                        "label": "١. شۆرتی هەڵبژێردراو",
                    },
                    {
                        "clip_id": f"{source_p.stem}-clip-02",
                        "duration_s": 0.0,
                        "headline": f"«بڕگەی دووەم لە {source_p.name}»",
                        "video_url": f"/media/{source_p.stem}-clip-02.mp4",
                        "poster_url": "",
                        "virality_score": None,
                        "label": "٢. بڕگەی دووەم",
                    },
                ]
            )

            job = JobInfo(
                job_id=job_id,
                source=source,
                status="queued",
                stage="stage0_ingest",
                stage_index=0,
                progress_percent=0,
                created_at=now,
                updated_at=now,
                headline=f"«شۆرت لە {source_p.name}»",
                clips=clips,
                client_token=client_token,
                options=normalized_options,
            )
            self._jobs[job_id] = job
            self._live_jobs[job_id] = None
            if desktop_mode:
                self._desktop_jobs.add(job_id)
            if source_sha256:
                self._source_integrity[job_id] = (source_sha256, bool(source_hash_verified))
            self._stages[job_id] = []
            self._append_event_locked(
                job_id,
                "queued",
                {
                    "job_id": job_id,
                    "status": "queued",
                    "stage": "stage0_ingest",
                    "progress_percent": 0,
                },
            )
            snap = self._snapshot_job_locked(job)
            result = job.to_dict()
        try:
            self._persist_job_snapshot(*snap)
        except BaseException:
            # Clean up an empty job directory BEFORE leaving live_ids so concurrent GET /api/jobs
            # never observes a half-created empty directory (409).
            with suppress(OSError):
                (self._jobs_dir / job_id).rmdir()
            with self._lock:
                self._remove_job_locked(job_id)
            raise
        if start_worker:
            try:
                self._start_worker(job_id)
            except BaseException as exc:
                self._fail_job_safely(job_id, f"Failed to start worker thread: {exc}")
                raise
        return result

    def _run_job_stages(self, job_id: str) -> None:
        with self._exec_lock:
            self._run_job_stages_unlocked(job_id)

    def _run_job_stages_unlocked(self, job_id: str) -> None:
        try:
            with self._lock:
                if job_id not in self._jobs:
                    return
                source_file = Path(self._jobs[job_id].source)

            probe_error: str | None = None
            source_duration_s = 0.0
            try:
                if not source_file.is_file() or source_file.stat().st_size == 0:
                    probe_error = f"Source media file is missing or empty: {source_file}"
                else:
                    from hawedit.ingest import probe_duration_ms

                    probed_ms = probe_duration_ms(source_file)
                    if (
                        isinstance(probed_ms, bool)
                        or not isinstance(probed_ms, int | float)
                        or not math.isfinite(float(probed_ms))
                        or probed_ms <= 0
                    ):
                        probe_error = (
                            f"Video file has non-positive probed duration: {source_file.name}"
                        )
                    else:
                        source_duration_s = round(float(probed_ms) / 1000.0, 2)
            except Exception as exc:
                probe_error = f"Failed to probe video stream: {exc}"

            if probe_error is not None:
                self._fail_job_safely(job_id, probe_error)
                return

            running_snap: tuple[str, str, int] | None = None
            with self._lock:
                if job_id not in self._jobs:
                    return
                self._jobs[job_id].status = "running"
                self._jobs[job_id].updated_at = time.time()
                for clip in self._jobs[job_id].clips:
                    if clip["duration_s"] == 0.0 or clip["duration_s"] > source_duration_s:
                        clip["duration_s"] = source_duration_s
                self._append_event_locked(
                    job_id,
                    "stage",
                    {
                        "job_id": job_id,
                        "stage": "ingest",
                        "state": "started",
                        "progress_percent": 0,
                    },
                )
                running_snap = self._snapshot_job_locked(self._jobs[job_id])
            if running_snap is not None:
                self._persist_job_snapshot(*running_snap)

            job_work_dir = self._jobs_dir / job_id
            job_work_dir.mkdir(parents=True, exist_ok=True)

            stage_pct = {
                "ingest": 15,
                "stage0_ingest": 15,
                "transcript": 30,
                "stage1_transcript": 30,
                "sentences": 35,
                "index": 45,
                "stage2_index": 45,
                "discovery": 60,
                "stage3_discovery": 60,
                "editorial": 75,
                "stage4_editorial": 75,
                "boundary": 90,
                "stage5_boundary": 90,
                "render": 95,
                "stage6_render": 95,
                "delivery": 100,
            }

            stage_names = [
                "stage0_ingest",
                "stage1_transcript",
                "stage2_index",
                "stage3_discovery",
                "stage4_editorial",
                "stage5_boundary",
                "stage6_render",
            ]

            def on_event(event: Any) -> None:
                snap: tuple[str, str, int] | None = None
                with self._lock:
                    if job_id not in self._jobs:
                        return
                    stage = getattr(event, "stage", None)
                    state_raw = getattr(event, "state", None)
                    state_val = str(getattr(state_raw, "value", state_raw) or "")
                    if stage:
                        self._jobs[job_id].stage = stage
                        if stage in stage_pct:
                            self._jobs[job_id].progress_percent = stage_pct[stage]
                        for i, sname in enumerate(stage_names):
                            if stage in sname or sname in stage:
                                self._jobs[job_id].stage_index = i
                                break
                        rows = self._stages.setdefault(job_id, [])
                        updated_row = {"stage": stage, "state": state_val or "started"}
                        existing_idx = next(
                            (idx for idx, row in enumerate(rows) if row["stage"] == stage),
                            None,
                        )
                        if existing_idx is not None:
                            rows[existing_idx] = updated_row
                        else:
                            rows.append(updated_row)
                        self._jobs[job_id].updated_at = time.time()
                        self._append_event_locked(
                            job_id,
                            "stage",
                            {
                                "job_id": job_id,
                                "stage": stage,
                                "state": updated_row["state"],
                                "progress_percent": self._jobs[job_id].progress_percent,
                                "reason": getattr(event, "reason", None),
                            },
                        )
                        snap = self._snapshot_job_locked(self._jobs[job_id])
                if snap is not None:
                    self._persist_job_snapshot(*snap)

            from hawedit.captions import CaptionStyle
            from hawedit.pipeline import Delivery, _build_and_run, build_parser, run_pipeline
            from hawedit.render import RenderResult
            from hawedit.studio_generation import _option_argv

            with self._lock:
                job_info = self._jobs[job_id]
                opts = dict(getattr(job_info, "options", {}) or {})
                is_desktop = job_id in self._desktop_jobs

            if opts.get("engine") == "v8":
                self._run_v8_episode_job(job_id, source_file, job_work_dir, opts)
                return

            with self._lock:
                legacy_integrity = self._source_integrity.get(job_id)
            if legacy_integrity is not None:
                expected_sha256, already_verified = legacy_integrity
                if not already_verified:
                    actual_sha256 = sha256_file(source_file)
                    if actual_sha256 != expected_sha256:
                        self._fail_job_safely(
                            job_id,
                            "Source bytes changed after upload; refusing to run pipeline",
                        )
                        return

            if is_desktop:
                effective_opts: dict[str, Any] = {"max_clips": 5, **opts}
                argv = [
                    str(source_file),
                    f"--work-dir={job_work_dir}",
                    f"--media-id={job_id}",
                    "--reels",
                    *_option_argv(effective_opts),
                ]
                parser = build_parser()
                cast(_ParserErrorPolicy, parser).exit_on_error = False
                parsed_args = parser.parse_args(argv)
                if getattr(parsed_args, "validate_asr", None) is None:
                    parsed_args.validate_asr = False
                run = _build_and_run(parsed_args, on_event=on_event)
            else:
                pipeline_kwargs: dict[str, Any] = {
                    "source": source_file,
                    "work_dir": job_work_dir,
                    "on_event": on_event,
                    "auto_select": True,
                }
                if opts.get("preset"):
                    pipeline_kwargs["preset"] = str(opts["preset"])
                if opts.get("caption_style"):
                    pipeline_kwargs["caption_style"] = CaptionStyle(opts["caption_style"])
                if "hook_banner" in opts:
                    pipeline_kwargs["hook_banner"] = bool(opts["hook_banner"])
                if opts.get("hook_text"):
                    pipeline_kwargs["hook_text"] = str(opts["hook_text"])
                if "silence_tightening" in opts:
                    tighten = bool(opts["silence_tightening"])
                    pipeline_kwargs["silence_threshold_ms"] = 250 if tighten else 0
                    pipeline_kwargs["silence_target_gap_ms"] = 100
                    pipeline_kwargs["excise_fillers"] = tighten
                if opts.get("screener") and opts["screener"] != "none":
                    pipeline_kwargs["screener"] = str(opts["screener"])
                if opts.get("max_clips"):
                    pipeline_kwargs["max_clips"] = int(opts["max_clips"])
                if opts.get("b_roll"):
                    pipeline_kwargs["b_roll"] = opts["b_roll"]

                run = run_pipeline(**pipeline_kwargs)

            is_delivered = isinstance(run.delivery, Delivery)
            render_res = run.render if isinstance(run.render, RenderResult) else None
            is_rendered = render_res is not None and Path(render_res.path).is_file()
            has_ep_clips = bool(run.episode_manifest and run.episode_manifest.clips)

            write_text_atomic(
                job_work_dir / "report.json",
                json.dumps(run.to_dict(), ensure_ascii=False, indent=2, allow_nan=False),
            )

            clips_data: list[dict[str, Any]] = []
            if is_delivered or is_rendered or has_ep_clips:
                if has_ep_clips:
                    assert run.episode_manifest is not None
                    for idx, clip_sum in enumerate(run.episode_manifest.clips, 1):
                        cid = clip_sum.clip_id
                        meas_path = job_work_dir / clip_sum.delivery_dir / f"{cid}.measured.json"
                        meas_dur, sha256 = _read_measured_summary(meas_path)
                        fallback_dur = max(
                            0.0,
                            _finite_number(clip_sum.duration_ms / 1000.0, ndigits=2),
                        )
                        dur = meas_dur or fallback_dur
                        h = clip_sum.title_ckb or f"«شۆرتی ژمارە {idx}»"
                        hook_score = _finite_number(clip_sum.hook_score, default=0.0)
                        score = round(hook_score * 100.0, 1) if hook_score > 0 else None
                        clips_data.append(
                            {
                                "clip_id": cid,
                                "duration_s": dur,
                                "headline": h,
                                "video_url": f"/media/{cid}.mp4",
                                "preview_url": f"/api/jobs/{job_id}/clips/{cid}/preview",
                                "preview_verified": bool(sha256 and dur > 0),
                                "poster_url": "",
                                "virality_score": score,
                                "label": f"{idx}. {h[:24]}",
                                "sha256": sha256,
                            }
                        )
                if not clips_data:
                    measured_path = (
                        Path(run.delivery.measured_path)
                        if isinstance(run.delivery, Delivery)
                        else (
                            Path(render_res.path).with_suffix(".mp4.measured.json")
                            if render_res is not None
                            else Path("")
                        )
                    )
                    duration_s, sha256 = _read_measured_summary(measured_path)
                    if duration_s == 0.0 and render_res is not None:
                        from hawedit.ingest import probe_duration_ms

                        probed_ms = probe_duration_ms(Path(render_res.path))
                        if (
                            isinstance(probed_ms, bool)
                            or not isinstance(probed_ms, int | float)
                            or not math.isfinite(float(probed_ms))
                            or probed_ms <= 0
                        ):
                            raise RuntimeError(
                                f"Rendered clip has non-positive probed duration: {render_res.path}"
                            )
                        duration_s = round(float(probed_ms) / 1000.0, 2)
                    clip_id = run.clip.clip_id if run.clip else f"{source_file.stem}-clip-01"
                    headline = (
                        run.clip.output.title_ckb
                        if run.clip and run.clip.output and run.clip.output.title_ckb
                        else f"«شۆرت لە {source_file.name}»"
                    )
                    raw_hook = (
                        run.clip.editorial.hook_score if run.clip and run.clip.editorial else None
                    )
                    finite_hook = _finite_number(raw_hook, default=0.0)
                    virality_score = float(finite_hook * 100.0) if finite_hook > 0 else None
                    clips_data.append(
                        {
                            "clip_id": clip_id,
                            "duration_s": duration_s,
                            "headline": headline,
                            "video_url": f"/media/{clip_id}.mp4",
                            "preview_url": f"/api/jobs/{job_id}/clips/{clip_id}/preview",
                            "preview_verified": bool(sha256 and duration_s > 0),
                            "poster_url": "",
                            "virality_score": virality_score,
                            "label": "١. شۆرتی پەسەندکراو",
                            "sha256": sha256,
                        }
                    )

            done_snap: tuple[str, str, int] | None = None
            with self._lock:
                if job_id not in self._jobs:
                    return
                if is_delivered or is_rendered or has_ep_clips:
                    self._jobs[job_id].clips = clips_data
                    self._jobs[job_id].headline = clips_data[0]["headline"]
                    self._jobs[job_id].status = "completed"
                    self._jobs[job_id].progress_percent = 100
                elif run.skipped():
                    last_skipped = run.skipped()[-1]
                    self._jobs[job_id].status = "failed"
                    self._jobs[job_id].stage = last_skipped[0]
                    self._jobs[
                        job_id
                    ].error = f"Pipeline skipped at {last_skipped[0]}: {last_skipped[1].reason}"
                    self._jobs[job_id].progress_percent = stage_pct.get(last_skipped[0], 50)
                else:
                    self._jobs[job_id].status = "failed"
                    self._jobs[
                        job_id
                    ].error = "Pipeline completed without producing an authorized delivery bundle."
                    self._jobs[job_id].progress_percent = 95
                self._jobs[job_id].updated_at = time.time()
                self._append_event_locked(
                    job_id,
                    self._jobs[job_id].status,
                    {
                        "job_id": job_id,
                        "status": self._jobs[job_id].status,
                        "stage": self._jobs[job_id].stage,
                        "progress_percent": self._jobs[job_id].progress_percent,
                        "error": self._jobs[job_id].error,
                        "clips": self._jobs[job_id].clips,
                    },
                )
                done_snap = self._snapshot_job_locked(self._jobs[job_id])
                self._prune_completed_locked()
            if done_snap is not None:
                self._persist_job_snapshot(*done_snap)
        except (Exception, SystemExit) as exc:
            self._fail_job_safely(job_id, f"Pipeline execution error: {exc}")

    def _v8_asr_cache_dir(self) -> Path:
        return self._jobs_dir.parent / "v8-asr-cache"

    def _verified_job_file(self, candidate: Path, expected_sha256: str) -> Path | None:
        jobs_root = self._jobs_dir.resolve()
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return None
        if (
            candidate.is_symlink()
            or not resolved.is_relative_to(jobs_root)
            or not resolved.is_file()
        ):
            return None
        return resolved if sha256_file(resolved) == expected_sha256 else None

    @staticmethod
    def _v8_asr_cache_identity(ep_config: Any = None) -> dict[str, str]:
        """Resolve the active V8 ASR model/adapter/checkpoint/aligner identity for cache keying."""
        asr_urls = getattr(ep_config, "asr_urls", ()) if ep_config is not None else ()
        if asr_urls:
            align_urls = getattr(ep_config, "align_urls", ())
            return {
                "canonical_model": "omni_http:" + ",".join(str(u) for u in asr_urls),
                "adapter_or_checkpoint": (
                    os.environ.get("HAWEDIT_CHAMPION_CHECKPOINT", "").strip()
                    or os.environ.get("HAWEDIT_CHAMPION_ADAPTER", "").strip()
                    or "http_server"
                ),
                "aligner": (
                    "http_align:" + ",".join(str(u) for u in align_urls)
                    if align_urls
                    else "omni_http_default"
                ),
            }

        from hawedit.alignment import CTC_VITERBI
        from hawedit.asr import (
            CHAMPION_ADAPTER_ENV,
            CHAMPION_CHECKPOINT_ENV,
            ChampionUnavailable,
            OmniAsrAdapter,
            adapter_fingerprint,
            discover_default_champion_checkpoint,
            fused_checkpoint_asset,
            resolve_champion_adapter,
            resolve_champion_checkpoint,
        )

        canonical_model = OmniAsrAdapter.model_id
        env_adapter = os.environ.get(CHAMPION_ADAPTER_ENV, "").strip()
        adapter_or_checkpoint = ""
        try:
            checkpoint = resolve_champion_checkpoint() or discover_default_champion_checkpoint()
        except (ChampionUnavailable, OSError):
            checkpoint = None
            env_ckpt = os.environ.get(CHAMPION_CHECKPOINT_ENV, "").strip()
            if env_ckpt:
                adapter_or_checkpoint = f"checkpoint_env:{env_ckpt}"
        if checkpoint is not None:
            try:
                asset = fused_checkpoint_asset(checkpoint)
                adapter_or_checkpoint = f"checkpoint:{asset.filename}:{asset.sha256}"
            except (ChampionUnavailable, OSError):
                adapter_or_checkpoint = f"checkpoint_path:{checkpoint.resolve()}"
        elif not adapter_or_checkpoint:
            try:
                adapter = resolve_champion_adapter()
                try:
                    adapter_or_checkpoint = f"adapter:{adapter_fingerprint(adapter)}"
                except OSError:
                    adapter_or_checkpoint = f"adapter_path:{adapter.resolve()}"
            except (ChampionUnavailable, OSError):
                adapter_or_checkpoint = (
                    f"adapter_env:{env_adapter}" if env_adapter else "base_or_unset"
                )
        if env_adapter and not adapter_or_checkpoint.startswith("adapter_env:"):
            adapter_or_checkpoint = f"{adapter_or_checkpoint}|adapter_env:{env_adapter}"
        return {
            "canonical_model": canonical_model,
            "adapter_or_checkpoint": adapter_or_checkpoint,
            "aligner": CTC_VITERBI,
        }

    @classmethod
    def _v8_asr_cache_key(cls, source_sha256: str, identity: Mapping[str, str]) -> str:
        payload = "\0".join(
            (
                source_sha256,
                identity["canonical_model"],
                identity["adapter_or_checkpoint"],
                identity["aligner"],
            )
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _load_cached_v8_asr(
        self, source_sha256: str, *, ep_config: Any = None
    ) -> tuple[Path, Path | None] | None:
        if not re.fullmatch(r"[a-f0-9]{64}", source_sha256):
            return None
        identity = self._v8_asr_cache_identity(ep_config)
        cache_key = self._v8_asr_cache_key(source_sha256, identity)
        entry = self._v8_asr_cache_dir() / f"{cache_key}.json"
        if not entry.is_file() or entry.is_symlink():
            return None
        try:
            doc = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return None
        if (
            not isinstance(doc, dict)
            or doc.get("cache_key") != cache_key
            or doc.get("source_sha256") != source_sha256
            or doc.get("canonical_model") != identity["canonical_model"]
            or doc.get("adapter_or_checkpoint") != identity["adapter_or_checkpoint"]
            or doc.get("aligner") != identity["aligner"]
        ):
            return None
        t_rel = doc.get("transcript_rel")
        t_sha = doc.get("transcript_sha256")
        if not isinstance(t_rel, str) or not isinstance(t_sha, str):
            return None
        transcript = self._verified_job_file(self._jobs_dir / t_rel, t_sha)
        if transcript is None:
            return None
        audio: Path | None = None
        a_rel = doc.get("audio_rel")
        a_sha = doc.get("audio_sha256")
        if isinstance(a_rel, str) and isinstance(a_sha, str):
            audio = self._verified_job_file(self._jobs_dir / a_rel, a_sha)
        return transcript, audio

    def _store_cached_v8_asr(
        self,
        source_sha256: str,
        transcript_path: Path,
        audio_wav_path: Path | None,
        *,
        ep_config: Any = None,
    ) -> None:
        jobs_root = self._jobs_dir.resolve()
        try:
            t_res = transcript_path.resolve(strict=True)
        except OSError:
            return
        if (
            transcript_path.is_symlink()
            or not t_res.is_relative_to(jobs_root)
            or not t_res.is_file()
        ):
            return
        identity = self._v8_asr_cache_identity(ep_config)
        cache_key = self._v8_asr_cache_key(source_sha256, identity)
        payload: dict[str, str] = {
            "cache_key": cache_key,
            "source_sha256": source_sha256,
            "canonical_model": identity["canonical_model"],
            "adapter_or_checkpoint": identity["adapter_or_checkpoint"],
            "aligner": identity["aligner"],
            "transcript_rel": t_res.relative_to(jobs_root).as_posix(),
            "transcript_sha256": sha256_file(t_res),
        }
        if audio_wav_path is not None and not audio_wav_path.is_symlink():
            try:
                a_res = audio_wav_path.resolve(strict=True)
                if a_res.is_relative_to(jobs_root) and a_res.is_file():
                    payload["audio_rel"] = a_res.relative_to(jobs_root).as_posix()
                    payload["audio_sha256"] = sha256_file(a_res)
            except OSError:
                pass
        cache_dir = self._v8_asr_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            cache_dir / f"{cache_key}.json",
            json.dumps(payload, indent=2, allow_nan=False) + "\n",
        )
        self.prune_asr_cache()

    def prune_asr_cache(self, *, max_entries: int = _MAX_ASR_CACHE_ENTRIES) -> int:
        """Evict broken or oldest V8 ASR cache manifests beyond ``max_entries``."""
        cache_dir = self._v8_asr_cache_dir()
        if not cache_dir.is_dir():
            return 0
        removed = 0
        valid_entries: list[tuple[float, Path]] = []
        for entry in list(cache_dir.glob("*.json")):
            if entry.is_symlink():
                continue
            try:
                doc = json.loads(entry.read_text(encoding="utf-8"))
                t_rel = doc.get("transcript_rel") if isinstance(doc, dict) else None
                if not isinstance(t_rel, str) or not (self._jobs_dir / t_rel).is_file():
                    entry.unlink(missing_ok=True)
                    removed += 1
                    continue
                valid_entries.append((entry.stat().st_mtime, entry))
            except (OSError, ValueError, UnicodeError):
                entry.unlink(missing_ok=True)
                removed += 1
        if len(valid_entries) > max_entries:
            valid_entries.sort(key=lambda item: item[0])
            for _, stale in valid_entries[: len(valid_entries) - max_entries]:
                try:
                    stale.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        return removed

    def _run_v8_episode_job(
        self,
        job_id: str,
        source_file: Path,
        job_work_dir: Path,
        opts: Mapping[str, Any],
    ) -> None:
        """Execute a V8 Lean Director multi-reel episode compile job (D-392)."""

        def _record_stage(stage: str, state: str, progress: int, stage_index: int) -> None:
            snap: tuple[str, str, int] | None = None
            with self._lock:
                if job_id not in self._jobs:
                    return
                self._jobs[job_id].stage = stage
                self._jobs[job_id].stage_index = stage_index
                self._jobs[job_id].progress_percent = progress
                rows = self._stages.setdefault(job_id, [])
                updated_row = {"stage": stage, "state": state}
                existing_idx = next(
                    (idx for idx, row in enumerate(rows) if row["stage"] == stage),
                    None,
                )
                if existing_idx is not None:
                    rows[existing_idx] = updated_row
                else:
                    rows.append(updated_row)
                self._jobs[job_id].updated_at = time.time()
                self._append_event_locked(
                    job_id,
                    "stage",
                    {
                        "job_id": job_id,
                        "stage": stage,
                        "state": state,
                        "progress_percent": progress,
                    },
                )
                snap = self._snapshot_job_locked(self._jobs[job_id])
            if snap is not None:
                self._persist_job_snapshot(*snap)

        try:
            _record_stage("stage0_ingest", "completed", 15, 0)
            _record_stage("v8_episode_compile", "started", 35, 3)

            episode_mod = importlib.import_module("hawedit.v8.episode")
            v8_config_cls = episode_mod.V8EpisodeConfig
            compile_v8_episode = episode_mod.compile_v8_episode

            v8_out_dir = job_work_dir / "v8"
            v8_out_dir.mkdir(parents=True, exist_ok=True)
            ep_config = _build_v8_episode_config(v8_config_cls, opts)

            use_omni_asr = bool(opts.get("use_omni_asr", True))
            with self._lock:
                integrity = self._source_integrity.get(job_id)
            if integrity is not None:
                expected_sha256, already_verified = integrity
                if not already_verified:
                    actual_sha256 = sha256_file(source_file)
                    if actual_sha256 != expected_sha256:
                        raise RuntimeError(
                            "Source bytes changed after upload; refusing to run V8 compile"
                        )
                    source_sha256 = actual_sha256
                else:
                    source_sha256 = expected_sha256
            else:
                source_sha256 = sha256_file(source_file) if use_omni_asr else ""
            cached_asr = (
                self._load_cached_v8_asr(source_sha256, ep_config=ep_config)
                if (use_omni_asr and source_sha256)
                else None
            )
            compile_kwargs: dict[str, Any] = {
                "transcript_path": cached_asr[0] if cached_asr is not None else None,
                "use_omni_asr": False if cached_asr is not None else use_omni_asr,
                "config": ep_config,
            }
            if cached_asr is not None and cached_asr[1] is not None:
                compile_kwargs["audio_wav_path"] = cached_asr[1]
            try:
                sig = inspect.signature(compile_v8_episode)
                if "on_progress" in sig.parameters:
                    compile_kwargs["on_progress"] = lambda stage, state, pct: _record_stage(
                        stage, state, pct, 4
                    )
            except (TypeError, ValueError):
                pass

            ep_result = compile_v8_episode(source_file, v8_out_dir, **compile_kwargs)
            if source_sha256 and cached_asr is None:
                raw_transcript = getattr(ep_result, "transcript_path", None)
                stage0_audio = v8_out_dir / ".work" / "stage0" / "audio.wav"
                if isinstance(raw_transcript, Path):
                    self._store_cached_v8_asr(
                        source_sha256,
                        raw_transcript,
                        stage0_audio if stage0_audio.is_file() else None,
                        ep_config=ep_config,
                    )

            review_rel = _job_relative_parts(
                job_work_dir, getattr(ep_result, "review_html_path", None)
            )
            encoded_job_id = quote(job_id, safe="")
            review_sheet_url = (
                f"/api/jobs/{encoded_job_id}/artifacts/"
                f"{'/'.join(quote(part, safe='') for part in review_rel)}"
                if review_rel is not None
                else None
            )

            clips_data: list[dict[str, Any]] = []
            manifest_clips: list[dict[str, Any]] = []
            v8_clip_artifacts: dict[str, dict[str, str]] = {}
            v8_clip_meta: dict[str, dict[str, Any]] = {}

            for idx, item in enumerate(getattr(ep_result, "clips", ()), 1):
                pack = item.delivery_pack
                cid = str(item.clip_id)
                validate_media_id(cid)
                encoded_cid = quote(cid, safe="")

                mp4_parent = (
                    Path(str(pack.mp4_path)).parent if getattr(pack, "mp4_path", None) else None
                )
                editorial_plan_src = getattr(pack, "editorial_plan_path", None)
                if editorial_plan_src is None and mp4_parent is not None:
                    cand_ep = mp4_parent / f"{cid}.editorial_plan.json"
                    if cand_ep.is_file():
                        editorial_plan_src = cand_ep
                camera_plan_src = getattr(pack, "camera_plan_path", None)
                if camera_plan_src is None and mp4_parent is not None:
                    cand_cp = mp4_parent / f"{cid}.camera_plan.json"
                    if cand_cp.is_file():
                        camera_plan_src = cand_cp
                saliency_src: Path | None = None
                if mp4_parent is not None:
                    cand_sal = mp4_parent / f"{cid}.saliency.json"
                    if cand_sal.is_file():
                        saliency_src = cand_sal

                artifact_sources: dict[str, object] = {
                    "mp4": getattr(pack, "mp4_path", None),
                    "srt": getattr(pack, "srt_path", None),
                    "social_zip": getattr(pack, "social_zip_path", None),
                    "edl": getattr(pack, "edl_path", None),
                    "otio": getattr(pack, "otio_path", None),
                    "cover": getattr(pack, "cover_png_path", None),
                    "director_json": getattr(pack, "director_json_path", None),
                    "grill_json": getattr(pack, "grill_json_path", None),
                    "editorial_plan": editorial_plan_src,
                    "camera_plan": camera_plan_src,
                    "saliency": saliency_src,
                }
                rel_map: dict[str, str] = {}
                for kind, raw_path in artifact_sources.items():
                    rel_parts = _job_relative_parts(job_work_dir, raw_path)
                    if rel_parts is not None:
                        rel_map[kind] = "/".join(rel_parts)

                mp4_path_obj = Path(str(pack.mp4_path)) if getattr(pack, "mp4_path", None) else None
                mp4_sha256 = (
                    sha256_file(mp4_path_obj)
                    if mp4_path_obj is not None and mp4_path_obj.is_file()
                    else ""
                )
                hook_title = str(
                    getattr(item, "hook_title_ckb", "")
                    or getattr(pack, "hook_title_ckb", "")
                    or f"«شۆرتی ژمارە {idx}»"
                )
                raw_duration_s: object
                if hasattr(item, "duration_s"):
                    raw_duration_s = item.duration_s
                else:
                    raw_pack_ms = getattr(pack, "duration_ms", 0)
                    raw_duration_s = (
                        float(raw_pack_ms) / 1000.0
                        if not isinstance(raw_pack_ms, bool)
                        and isinstance(raw_pack_ms, int | float)
                        and math.isfinite(float(raw_pack_ms))
                        else 0.0
                    )
                duration_s = max(0.0, _finite_number(raw_duration_s, default=0.0, ndigits=2))
                raw_face_share = getattr(item, "face_share", getattr(pack, "face_share", 0.0))
                face_share = _finite_number(raw_face_share, default=0.0, ndigits=4)
                grill_passed_raw = getattr(
                    item, "grill_passed", getattr(pack, "grill_passed", None)
                )
                grill_passed = bool(grill_passed_raw) if grill_passed_raw is not None else False
                grill_summary = str(
                    getattr(item, "grill_summary", "") or getattr(pack, "grill_summary", "")
                )
                raw_lufs = getattr(pack, "loudness_lufs", None)
                loudness_lufs = (
                    round(float(raw_lufs), 2)
                    if isinstance(raw_lufs, int | float)
                    and not isinstance(raw_lufs, bool)
                    and math.isfinite(float(raw_lufs))
                    else None
                )
                raw_tp = getattr(pack, "true_peak_dbtp", None)
                true_peak_dbtp = (
                    round(float(raw_tp), 2)
                    if isinstance(raw_tp, int | float)
                    and not isinstance(raw_tp, bool)
                    and math.isfinite(float(raw_tp))
                    else None
                )

                download_urls: dict[str, str] = {}
                for dl_kind in (
                    "mp4",
                    "social_zip",
                    "srt",
                    "edl",
                    "otio",
                    "director_json",
                    "grill_json",
                    "editorial_plan",
                    "camera_plan",
                    "saliency",
                ):
                    if dl_kind in rel_map:
                        download_urls[dl_kind] = (
                            f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/artifacts/{dl_kind}"
                        )

                preview_url = f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/preview"
                cover_url = (
                    f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/cover.png"
                    if "cover" in rel_map
                    else ""
                )

                clips_data.append(
                    {
                        "clip_id": cid,
                        "headline": hook_title,
                        "hook_title_ckb": hook_title,
                        "duration_s": duration_s,
                        "face_share": face_share,
                        "grill_passed": grill_passed,
                        "grill_summary": grill_summary,
                        "loudness_lufs": loudness_lufs,
                        "true_peak_dbtp": true_peak_dbtp,
                        "editorial_reason": getattr(item, "editorial_reason", ""),
                        "source_quotes": list(getattr(item, "source_quotes", ())),
                        "preview_url": preview_url,
                        "preview_verified": bool(mp4_sha256 and duration_s > 0),
                        "cover_url": cover_url,
                        "download_urls": download_urls,
                        "review_sheet_url": review_sheet_url,
                        "sha256": mp4_sha256,
                        "video_url": preview_url,
                        "label": f"{idx}. {hook_title[:28]}",
                    }
                )
                v8_clip_artifacts[cid] = rel_map
                v8_clip_meta[cid] = {
                    "editorial_reason": clips_data[-1]["editorial_reason"],
                    "source_quotes": clips_data[-1]["source_quotes"],
                    "hook_title_ckb": hook_title,
                    "duration_s": duration_s,
                    "face_share": face_share,
                    "grill_passed": grill_passed,
                    "grill_summary": grill_summary,
                    "loudness_lufs": loudness_lufs,
                    "true_peak_dbtp": true_peak_dbtp,
                    "sha256": mp4_sha256,
                }
                mp4_rel_str = rel_map.get("mp4", "v8")
                mp4_dir = "/".join(mp4_rel_str.split("/")[:-1]) if "/" in mp4_rel_str else "v8"
                manifest_clips.append(
                    {
                        "clip_id": cid,
                        "delivery_dir": mp4_dir or "v8",
                        "title_ckb": hook_title,
                    }
                )

            report_doc: dict[str, Any] = {
                "engine": "v8",
                "episode_manifest": {"clips": manifest_clips},
                "v8_episode": {
                    "clips": v8_clip_artifacts,
                    "clip_meta": v8_clip_meta,
                    "review_sheet": "/".join(review_rel) if review_rel is not None else None,
                    "all_grills_passed": bool(getattr(ep_result, "all_grills_passed", False)),
                    "total_wall_s": max(
                        0.0,
                        _finite_number(getattr(ep_result, "total_wall_s", 0.0), default=0.0),
                    ),
                },
            }
            write_text_atomic(
                job_work_dir / "report.json",
                json.dumps(report_doc, ensure_ascii=False, indent=2, allow_nan=False),
            )

            _record_stage("v8_episode_compile", "completed", 95, 6)

            v8_done_snap: tuple[str, str, int] | None = None
            with self._lock:
                if job_id not in self._jobs:
                    return
                if clips_data:
                    self._jobs[job_id].clips = clips_data
                    self._jobs[job_id].headline = clips_data[0]["headline"]
                    self._jobs[job_id].status = "completed"
                    self._jobs[job_id].stage = "delivery"
                    self._jobs[job_id].stage_index = 6
                    self._jobs[job_id].progress_percent = 100
                else:
                    self._jobs[job_id].status = "failed"
                    self._jobs[job_id].error = "V8 episode compiler produced no clips."
                    self._jobs[job_id].progress_percent = 95
                self._jobs[job_id].updated_at = time.time()
                self._append_event_locked(
                    job_id,
                    self._jobs[job_id].status,
                    {
                        "job_id": job_id,
                        "status": self._jobs[job_id].status,
                        "stage": self._jobs[job_id].stage,
                        "progress_percent": self._jobs[job_id].progress_percent,
                        "error": self._jobs[job_id].error,
                        "clips": self._jobs[job_id].clips,
                    },
                )
                v8_done_snap = self._snapshot_job_locked(self._jobs[job_id])
                self._prune_completed_locked()
            if v8_done_snap is not None:
                self._persist_job_snapshot(*v8_done_snap)
        except (Exception, SystemExit) as exc:
            self._fail_job_safely(job_id, f"V8 episode execution error: {exc}")

    def run_job_sync(self, job_id: str) -> None:
        """Run job stages synchronously for testing or direct CLI invocation."""
        self._run_job_stages(job_id)


JOB_MANAGER = JobManager(create_dir=False)
UPLOAD_STORE: UploadStore | None = None
YOUTUBE_IMPORTS = YouTubeImports()

_V8_DOCTOR_CACHE_TTL_S: Final[float] = 30.0
_V8_DOCTOR_CACHE_LOCK = threading.Lock()
_V8_DOCTOR_FLIGHT_LOCK = threading.Lock()
_V8_DOCTOR_CACHE: tuple[object, float, dict[str, Any]] | None = None


def clear_v8_doctor_cache() -> None:
    """Clear the cached `/api/v8/doctor` response."""
    global _V8_DOCTOR_CACHE
    with _V8_DOCTOR_CACHE_LOCK:
        _V8_DOCTOR_CACHE = None


def _upload_store() -> UploadStore:
    if UPLOAD_STORE is None:
        raise StudioStorageError(
            "Private upload storage is not initialized; start the local studio server."
        )
    return UPLOAD_STORE


class HawEditWebHandler(http.server.BaseHTTPRequestHandler):
    """Custom HTTP handler serving the dashboard and pipeline media."""

    _headers_sent: bool = False

    def setup(self) -> None:
        super().setup()
        self._headers_sent = False
        if isinstance(self.connection, socket.socket):
            self.connection.settimeout(60)

    def _json_reply(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _local_write(self) -> bool:
        host = self.headers.get("Host", "")
        try:
            authority = urlparse(f"http://{host}")
            local = (
                len(self.headers.get_all("Host", [])) == 1
                and authority.hostname in {"localhost", "127.0.0.1", "::1"}
                and authority.username is None
                and authority.password is None
                and not authority.path
                and not authority.query
                and not authority.fragment
                and (authority.port is None or 0 < authority.port < 65536)
            )
        except ValueError:
            local = False
        if not local:
            self._json_reply(403, {"error": "Local studio requests require a loopback host"})
            return False
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0] != f"http://{host}"):
            self._json_reply(403, {"error": "Cross-origin studio writes are refused"})
            return False
        if self.headers.get("Sec-Fetch-Site") not in {None, "none", "same-origin"}:
            self._json_reply(403, {"error": "Cross-site studio writes are refused"})
            return False
        return True

    def _request_length(self) -> int:
        if self.headers.get("Transfer-Encoding"):
            raise UploadError("Use a fixed Content-Length, not transfer encoding")
        if len(self.headers.get_all("Content-Length", [])) != 1:
            raise UploadError("Exactly one Content-Length is required")
        value = self.headers.get("Content-Length", "")
        if not value.isascii() or not value.isdecimal():
            raise UploadError("A valid Content-Length is required")
        value = value.lstrip("0") or "0"
        if len(value) > 20:
            raise UploadError("Content-Length exceeds the supported length limit")
        return int(value)

    def _read_json(self) -> dict[str, Any]:
        length = self._request_length()
        if not 0 < length <= 65536:
            raise UploadError("JSON body must be between 1 and 65536 bytes")
        if self.headers.get_content_type() != "application/json":
            raise UploadError("Use application/json for this request")
        if isinstance(self.connection, socket.socket):
            self.connection.settimeout(60)
        try:
            raw = self.rfile.read(length)
        except OSError as exc:
            raise UploadError("JSON request transport is unavailable or timed out") from exc
        if len(raw) != length:
            raise UploadError("Request body is truncated")
        try:
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=self._unique_json_fields)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise UploadError("Invalid JSON request") from exc
        if not isinstance(payload, dict):
            raise UploadError("JSON request must be an object")
        return payload

    @staticmethod
    def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise UploadError(f"Duplicate JSON field: {key}")
            result[key] = value
        return result

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        if not path.startswith("/api/uploads/"):
            self._json_reply(404, {"error": "Unknown upload endpoint"})
            return
        if not self._local_write():
            return
        try:
            if isinstance(self.connection, socket.socket):
                self.connection.settimeout(60)
            source = _upload_store().receive(
                path.removeprefix("/api/uploads/"),
                self.rfile,
                self._request_length(),
            )
            self._json_reply(201, source)
        except UploadError as exc:
            self._json_reply(400, {"error": str(exc)})
        except (OSError, TimeoutError, StudioStorageError) as exc:
            self._json_reply(503, {"error": f"Upload storage or transfer failed: {exc}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in {"/api/youtube/import", "/api/youtube/status"}:
            if not self._local_write():
                return
            if path.endswith("/import") and protected_studio_enabled():
                self._json_reply(
                    503,
                    {
                        "error": (
                            "Protected studio mode disables external YouTube downloads "
                            "and local runner execution."
                        ),
                        "code": "studio_runner_unavailable",
                    },
                )
                return
            try:
                data = self._read_json()
                if set(data) != {"url"} or not isinstance(data["url"], str):
                    raise ValueError("Supply one YouTube video URL")
                status = YOUTUBE_IMPORTS.request(
                    _upload_store(), data["url"], start=path.endswith("/import")
                )
                self._json_reply(202 if status["state"] == "importing" else 200, status)
            except (ValueError, UploadError) as exc:
                self._json_reply(400, {"error": str(exc)})
            except (OSError, StudioStorageError) as exc:
                self._json_reply(503, {"error": str(exc)})
            return

        if path == "/api/uploads":
            if not self._local_write():
                return
            try:
                payload = self._read_json()
                if set(payload) != {"filename", "size"}:
                    raise UploadError("Upload request requires only filename and declared size")
                self._json_reply(201, _upload_store().begin(payload["filename"], payload["size"]))
            except UploadError as exc:
                self._json_reply(400, {"error": str(exc)})
            except (OSError, StudioStorageError) as exc:
                self._json_reply(503, {"error": f"Upload storage failed: {exc}"})
            return

        if path == "/api/repurpose":
            from hawedit.studio_generation import GenerationError, GenerationRequest

            if not self._local_write():
                return
            try:
                payload = self._read_json()
                engine = _extract_repurpose_engine(payload)
                if engine == "v8":
                    source_id, client_token, v8_opts = _parse_v8_repurpose_payload(payload)
                    store = _upload_store()
                    if "source" in getattr(store, "__dict__", {}):
                        source_path = store.source(source_id)
                        source_sha256: str | None = None
                        hash_verified = False
                    else:
                        source_path, source_sha256, hash_verified = store.source_for_job(source_id)
                    if protected_studio_enabled():
                        self._json_reply(
                            503,
                            {
                                "code": "studio_runner_unavailable",
                                "error": (
                                    "Source validated. The durable studio runner and "
                                    "owner-authorized producer configuration are not "
                                    "connected yet; no job was queued."
                                ),
                            },
                        )
                        return
                    try:
                        job = JOB_MANAGER.submit_job(
                            str(source_path),
                            client_token=client_token,
                            options={**v8_opts, "episode_source_id": source_id},
                            desktop_mode=True,
                            max_active=_MAX_ACTIVE_HTTP_JOBS,
                            source_sha256=source_sha256,
                            source_hash_verified=hash_verified,
                        )
                    except JobQueueFullError as exc:
                        self._json_reply(409, {"code": "studio_busy", "error": str(exc)})
                        return
                    except JobTokenConflictError as exc:
                        self._json_reply(409, {"code": "client_token_conflict", "error": str(exc)})
                        return
                    self._json_reply(
                        202,
                        {
                            "job_id": job["job_id"],
                            "status": job["status"],
                            "engine": "v8",
                            "events_url": f"/api/jobs/{job['job_id']}/events",
                        },
                    )
                    return

                legacy_payload = payload
                if engine == "legacy":
                    legacy_payload = {k: v for k, v in payload.items() if k != "engine"}
                    if isinstance(legacy_payload.get("options"), dict):
                        legacy_payload["options"] = {
                            k: v for k, v in legacy_payload["options"].items() if k != "engine"
                        }
                request = GenerationRequest.from_payload(legacy_payload)
                store = _upload_store()
                if "source" in getattr(store, "__dict__", {}):
                    source_path = store.source(request.source_id)
                    source_sha256 = None
                    hash_verified = False
                else:
                    source_path, source_sha256, hash_verified = store.source_for_job(
                        request.source_id
                    )
                if protected_studio_enabled():
                    self._json_reply(
                        503,
                        {
                            "code": "studio_runner_unavailable",
                            "error": (
                                "Source validated. The durable studio runner and owner-authorized "
                                "producer configuration are not connected yet; no job was queued."
                            ),
                        },
                    )
                    return
                try:
                    job = JOB_MANAGER.submit_job(
                        str(source_path),
                        client_token=request.client_token,
                        options=dict(request.options),
                        desktop_mode=True,
                        max_active=_MAX_ACTIVE_HTTP_JOBS,
                        source_sha256=source_sha256,
                        source_hash_verified=hash_verified,
                    )
                except JobQueueFullError as exc:
                    self._json_reply(409, {"code": "studio_busy", "error": str(exc)})
                    return
                except JobTokenConflictError as exc:
                    self._json_reply(409, {"code": "client_token_conflict", "error": str(exc)})
                    return
                self._json_reply(
                    202,
                    {
                        "job_id": job["job_id"],
                        "status": job["status"],
                        "events_url": f"/api/jobs/{job['job_id']}/events",
                    },
                )
            except (GenerationError, UploadError, ValueError) as exc:
                self._json_reply(400, {"error": str(exc)})
            except (OSError, StudioStorageError) as exc:
                self._json_reply(503, {"error": f"Generation source storage failed: {exc}"})
            return

        if path == "/api/edit_caption":
            if not self._local_write():
                return
            try:
                payload = self._read_json()
                if (
                    not payload.keys() >= {"job_id", "headline"}
                    or payload.keys() - {"job_id", "headline", "summary"}
                    or not isinstance(payload["job_id"], str)
                    or not isinstance(payload["headline"], str)
                    or not payload["headline"].strip()
                    or len(payload["headline"]) > 240
                    or ("summary" in payload and not isinstance(payload["summary"], str))
                ):
                    raise UploadError(
                        "Caption revision requires job_id and a bounded text headline"
                    )
                read_historical_job(
                    JOB_MANAGER._jobs_dir, payload["job_id"], include_candidates=False
                )
                self._json_reply(
                    409,
                    {
                        "code": "revision_required",
                        "error": (
                            "Burned-in content requires a new immutable measured render revision; "
                            "metadata-only edits are refused. "
                            "No artifact or transcript was changed."
                        ),
                    },
                )
            except UploadError as exc:
                self._json_reply(400, {"error": str(exc)})
            except HistoryError as exc:
                self._json_reply(exc.status, {"error": str(exc), "code": exc.code})
            return

        post_parts = path.split("/")
        if (
            len(post_parts) == 7
            and post_parts[1:3] == ["api", "jobs"]
            and post_parts[4] == "clips"
            and post_parts[6] in {"revise", "cover", "export-nle", "export-master"}
        ):
            if not self._local_write():
                return
            if protected_studio_enabled():
                self._json_reply(
                    503,
                    {
                        "error": (
                            "Protected studio mode disables local clip re-rendering "
                            "and artifact mutation."
                        ),
                        "code": "studio_runner_unavailable",
                    },
                )
                return
            action = post_parts[6]
            if action == "revise":
                self._handle_v8_clip_revise(post_parts[3], post_parts[5])
            elif action == "cover":
                self._handle_v8_clip_cover(post_parts[3], post_parts[5])
            elif action == "export-master":
                self._handle_v8_clip_export_master(post_parts[3], post_parts[5])
            else:
                self._handle_v8_clip_export_nle(post_parts[3], post_parts[5])
            return

        self.send_response(404)
        self.end_headers()
        self.wfile.write(b"Not Found")

    def do_HEAD(self) -> None:
        self.do_GET()

    def _resolve_v8_clip_target(
        self, raw_job_id: str, raw_clip_id: str
    ) -> tuple[str, str, Path, Path, dict[str, Any]] | None:
        try:
            job_id = unquote(raw_job_id, errors="strict")
            clip_id = unquote(raw_clip_id, errors="strict")
            validate_media_id(job_id)
            validate_media_id(clip_id)
        except (UnicodeError, ValueError):
            self._json_reply(400, {"error": "Malformed studio identifier encoding"})
            return None
        try:
            with JOB_MANAGER._job_save_lock(job_id):
                report_bytes, _ = _read_safe_job_file_bytes(
                    JOB_MANAGER._jobs_dir,
                    job_id,
                    ("report.json",),
                    max_bytes=_V8_SMALL_ARTIFACT_LIMIT,
                )
            report_doc = json.loads(report_bytes.decode("utf-8"))
        except (ArtifactError, ValueError):
            self._json_reply(404, {"error": "V8 episode report not found for job"})
            return None
        v8_meta = report_doc.get("v8_episode") if isinstance(report_doc, dict) else None
        clips_map = v8_meta.get("clips") if isinstance(v8_meta, dict) else None
        clip_artifacts = clips_map.get(clip_id) if isinstance(clips_map, dict) else None
        rel_mp4 = clip_artifacts.get("mp4") if isinstance(clip_artifacts, dict) else None
        if not isinstance(rel_mp4, str) or not rel_mp4:
            self._json_reply(404, {"error": "V8 clip artifact not found in job report"})
            return None
        try:
            mp4_path = _resolve_safe_job_file(
                JOB_MANAGER._jobs_dir, job_id, tuple(rel_mp4.split("/"))
            )
            job_dir = (JOB_MANAGER._jobs_dir / job_id).resolve()
        except ArtifactError as exc:
            self._json_reply(exc.status, {"error": str(exc)})
            return None
        return job_id, clip_id, job_dir, mp4_path, report_doc

    def _update_v8_report_doc(
        self,
        job_dir: Path,
        job_id: str,
        report_doc: dict[str, Any],
        *,
        mutate: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        with JOB_MANAGER._job_save_lock(job_id):
            latest_doc = report_doc
            if mutate is not None:
                try:
                    raw_latest, _ = _read_safe_job_file_bytes(
                        JOB_MANAGER._jobs_dir,
                        job_id,
                        ("report.json",),
                        max_bytes=_V8_SMALL_ARTIFACT_LIMIT,
                    )
                    parsed_latest = json.loads(raw_latest.decode("utf-8"))
                    if isinstance(parsed_latest, dict):
                        latest_doc = parsed_latest
                except (ArtifactError, ValueError):
                    latest_doc = report_doc
                mutate(latest_doc)
            write_text_atomic(
                job_dir / "report.json",
                json.dumps(latest_doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            )
            # Sync updated clip metadata into any in-memory live JobInfo and persisted job.json.
            v8_meta = latest_doc.get("v8_episode")
            clip_meta_map = v8_meta.get("clip_meta") if isinstance(v8_meta, dict) else None
            clips_art_map = v8_meta.get("clips") if isinstance(v8_meta, dict) else None
            if not isinstance(clip_meta_map, dict) and not isinstance(clips_art_map, dict):
                return latest_doc
            encoded_job_id = quote(job_id, safe="")

            def _sync_clips(entries: list[dict[str, Any]]) -> bool:
                changed = False
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    cid = str(entry.get("clip_id", ""))
                    cm = clip_meta_map.get(cid) if isinstance(clip_meta_map, dict) else None
                    if isinstance(cm, dict):
                        for field in (
                            "hook_title_ckb",
                            "grill_passed",
                            "grill_summary",
                            "sha256",
                            "revision",
                            "cover_url",
                        ):
                            if field in cm and entry.get(field) != cm[field]:
                                entry[field] = cm[field]
                                changed = True
                        if "hook_title_ckb" in cm and entry.get("headline") != cm["hook_title_ckb"]:
                            entry["headline"] = cm["hook_title_ckb"]
                            changed = True
                    art = clips_art_map.get(cid) if isinstance(clips_art_map, dict) else None
                    if isinstance(art, dict):
                        encoded_cid = quote(cid, safe="")
                        dl = entry.setdefault("download_urls", {})
                        if isinstance(dl, dict):
                            for kind in ("capcut_zip", "premiere_xml", "fcpxml"):
                                if kind in art:
                                    url = (
                                        f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}"
                                        f"/artifacts/{kind}"
                                    )
                                    if dl.get(kind) != url:
                                        dl[kind] = url
                                        changed = True
                return changed

            snap: tuple[str, str, int] | None = None
            live_handled = False
            with JOB_MANAGER._lock:
                live = JOB_MANAGER._jobs.get(job_id)
                if isinstance(live, JobInfo) and isinstance(live.clips, list):
                    live_handled = True
                    if _sync_clips(live.clips):
                        live.updated_at = time.time()
                        with suppress(ValueError):
                            snap = JOB_MANAGER._snapshot_job_locked(live)
                elif isinstance(live, dict) and isinstance(live.get("clips"), list):
                    live_handled = True
                    _sync_clips(live["clips"])
            if not live_handled:
                job_json = job_dir / "job.json"
                with suppress(OSError, ValueError):
                    jst = job_json.lstat()
                    if (
                        not stat.S_ISLNK(jst.st_mode)
                        and not is_reparse_point(jst)
                        and stat.S_ISREG(jst.st_mode)
                    ):
                        disk_doc = json.loads(job_json.read_text(encoding="utf-8"))
                        if (
                            isinstance(disk_doc, dict)
                            and isinstance(disk_doc.get("clips"), list)
                            and _sync_clips(disk_doc["clips"])
                        ):
                            disk_doc["updated_at"] = time.time()
                            write_text_atomic(
                                job_json,
                                json.dumps(disk_doc, ensure_ascii=False, indent=2, allow_nan=False)
                                + "\n",
                            )
        if snap is not None:
            with suppress(OSError, StudioStorageError, ValueError):
                JOB_MANAGER._persist_job_snapshot(*snap)
        return latest_doc

    def _serve_v8_clip_editor_state(self, raw_job_id: str, raw_clip_id: str) -> None:
        resolved = self._resolve_v8_clip_target(raw_job_id, raw_clip_id)
        if resolved is None:
            return
        job_id, clip_id, _job_dir, mp4_path, report_doc = resolved
        clip_dir = mp4_path.parent
        words_path = clip_dir / f"{clip_id}.words.json"
        director_path = clip_dir / f"{clip_id}.director.json"
        clean_path = clip_dir / f"{clip_id}.v8.clean.mp4"
        cam_path = clip_dir / f"{clip_id}.camera_plan.json"

        words_list: list[dict[str, Any]] = []
        duration_ms = 0
        clip_width = 1080
        clip_height = 1920
        render_tier = "master"
        show_cards_flag = False
        disabled_card_indices: list[int] = []
        b_roll_list: list[dict[str, Any]] = []
        available_broll_assets: list[str] = []
        locked_crops: list[dict[str, Any]] = []
        split_windows: list[list[int]] = []

        def _coerce_ms_int(val: object, default: int = 0) -> int:
            if (
                not isinstance(val, bool)
                and isinstance(val, int | float)
                and math.isfinite(float(val))
            ):
                return int(val)
            return default

        if words_path.is_file():
            try:
                wdoc = json.loads(words_path.read_text(encoding="utf-8"))
                if isinstance(wdoc, dict):
                    raw_w = wdoc.get("words")
                    if isinstance(raw_w, list):
                        for idx, item in enumerate(raw_w):
                            if isinstance(item, Mapping):
                                words_list.append(
                                    {
                                        "index": idx,
                                        "w": str(item.get("w", "")),
                                        "start_ms": _coerce_ms_int(item.get("start_ms"), 0),
                                        "end_ms": _coerce_ms_int(item.get("end_ms"), 0),
                                    }
                                )
                    raw_d = wdoc.get("duration_ms")
                    if isinstance(raw_d, int) and not isinstance(raw_d, bool) and raw_d > 0:
                        duration_ms = raw_d
                    raw_w = wdoc.get("width")
                    if isinstance(raw_w, int) and not isinstance(raw_w, bool):
                        clip_width = int(raw_w)
                    raw_h = wdoc.get("height")
                    if isinstance(raw_h, int) and not isinstance(raw_h, bool):
                        clip_height = int(raw_h)
                    if wdoc.get("render_tier") in _V8_RENDER_TIERS:
                        render_tier = str(wdoc["render_tier"])
                    show_cards_flag = bool(wdoc.get("show_cards", False))
                    if isinstance(wdoc.get("disabled_card_indices"), list):
                        disabled_card_indices = [
                            int(i)
                            for i in wdoc["disabled_card_indices"]
                            if isinstance(i, int) and not isinstance(i, bool) and i >= 0
                        ]
                    if isinstance(wdoc.get("b_roll"), list):
                        b_roll_list = [b for b in wdoc["b_roll"] if isinstance(b, dict)]
                    scan_dirs: list[Path] = []
                    for d_key in ("broll_dir", "broll_cache_dir"):
                        raw_dir = wdoc.get(d_key)
                        if isinstance(raw_dir, str) and raw_dir.strip():
                            p_dir = Path(raw_dir)
                            if p_dir.is_dir():
                                scan_dirs.append(p_dir)
                    seen_names: set[str] = set()
                    media_exts = {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm"}
                    for sdir in scan_dirs:
                        try:
                            sd_st = os.lstat(sdir)
                            if (
                                stat.S_ISLNK(sd_st.st_mode)
                                or is_reparse_point(sd_st)
                                or not stat.S_ISDIR(sd_st.st_mode)
                            ):
                                continue
                            for entry in sorted(sdir.iterdir(), key=lambda p: p.name):
                                e_st = os.lstat(entry)
                                if (
                                    stat.S_ISLNK(e_st.st_mode)
                                    or is_reparse_point(e_st)
                                    or not stat.S_ISREG(e_st.st_mode)
                                ):
                                    continue
                                prov_p = entry.with_name(f"{entry.name}.provenance.json")
                                if not os.path.lexists(prov_p):
                                    continue
                                p_st = os.lstat(prov_p)
                                if (
                                    stat.S_ISLNK(p_st.st_mode)
                                    or is_reparse_point(p_st)
                                    or not stat.S_ISREG(p_st.st_mode)
                                ):
                                    continue
                                if (
                                    entry.suffix.lower() in media_exts
                                    and entry.name not in seen_names
                                ):
                                    seen_names.add(entry.name)
                                    available_broll_assets.append(entry.name)
                                    if len(available_broll_assets) >= 40:
                                        break
                        except OSError:
                            continue
                    if isinstance(wdoc.get("locked_crops"), list):
                        locked_crops = [c for c in wdoc["locked_crops"] if isinstance(c, dict)]
                    if isinstance(wdoc.get("split_screen_windows_ms"), list):
                        split_windows = [
                            [_coerce_ms_int(p[0], 0), _coerce_ms_int(p[1], 0)]
                            for p in wdoc["split_screen_windows_ms"]
                            if isinstance(p, list) and len(p) == 2
                        ]
            except (OSError, ValueError, TypeError):
                pass

        hook_title_ckb = clip_id
        visual_interrupts_list: list[dict[str, Any]] = []
        if director_path.is_file():
            try:
                ddoc = json.loads(director_path.read_text(encoding="utf-8"))
                if isinstance(ddoc, dict):
                    if isinstance(ddoc.get("hook_title_ckb"), str):
                        hook_title_ckb = ddoc["hook_title_ckb"]
                    if isinstance(ddoc.get("visual_interrupts"), list):
                        for v_idx, vi in enumerate(ddoc["visual_interrupts"]):
                            if isinstance(vi, Mapping):
                                visual_interrupts_list.append(
                                    {
                                        "index": v_idx,
                                        "start_ms": _coerce_ms_int(vi.get("start_ms"), 0),
                                        "end_ms": _coerce_ms_int(vi.get("end_ms"), 0),
                                        "text_ckb": str(vi.get("text_ckb", "")),
                                        "position": str(vi.get("position", "top")),
                                        "enabled": v_idx not in disabled_card_indices,
                                    }
                                )
            except (OSError, ValueError, TypeError):
                pass

        camera_shots: list[dict[str, Any]] = []
        if cam_path.is_file():
            try:
                cdoc = json.loads(cam_path.read_text(encoding="utf-8"))
                if isinstance(cdoc, dict) and isinstance(cdoc.get("shots"), list):
                    camera_shots = [s for s in cdoc["shots"] if isinstance(s, dict)]
            except (OSError, ValueError, TypeError):
                pass

        cover_candidates: list[dict[str, Any]] = []
        if mp4_path.is_file():
            try:
                mp4_st = mp4_path.stat()
                if mp4_st.st_size > 1024:
                    win_end = min(duration_ms, 5_000) if duration_ms > 400 else 5_000
                    cov_key = (
                        mp4_st.st_dev,
                        mp4_st.st_ino,
                        mp4_st.st_size,
                        mp4_st.st_mtime_ns,
                        win_end,
                    )
                    with _V8_COVER_CANDS_LOCK:
                        cached_cands = _V8_COVER_CANDS_CACHE.get(cov_key)
                        if cached_cands is not None:
                            _V8_COVER_CANDS_CACHE.move_to_end(cov_key)
                            cover_candidates = [dict(row) for row in cached_cands]
                    if cached_cands is None:
                        from hawedit.cover import CoverSelectionError, sample_cover_candidates

                        cands = sample_cover_candidates(
                            mp4_path,
                            in_ms=200,
                            out_ms=win_end,
                            max_candidates=5,
                            sample_interval_ms=350,
                        )
                        cover_candidates = [
                            {
                                "time_ms": c.time_ms,
                                "time_s": round(c.time_ms / 1000.0, 2),
                                "score": c.score,
                                "face_share": c.face_share,
                                "eyes_count": c.eyes_count,
                            }
                            for c in cands
                        ]
                        with _V8_COVER_CANDS_LOCK:
                            _V8_COVER_CANDS_CACHE[cov_key] = [dict(r) for r in cover_candidates]
                            _V8_COVER_CANDS_CACHE.move_to_end(cov_key)
                            while len(_V8_COVER_CANDS_CACHE) > _V8_ETAG_CACHE_MAX:
                                _V8_COVER_CANDS_CACHE.popitem(last=False)
            except (CoverSelectionError, OSError, ValueError):
                cover_candidates = []

        v8_meta = report_doc.get("v8_episode", {})
        c_meta = v8_meta.get("clip_meta", {}).get(clip_id, {}) if isinstance(v8_meta, dict) else {}
        c_arts = v8_meta.get("clips", {}).get(clip_id, {}) if isinstance(v8_meta, dict) else {}
        encoded_job_id = quote(job_id, safe="")
        encoded_cid = quote(clip_id, safe="")
        dl_urls = {
            k: f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/artifacts/{k}"
            for k in (
                "mp4",
                "social_zip",
                "srt",
                "edl",
                "otio",
                "capcut_zip",
                "premiere_xml",
                "fcpxml",
            )
            if isinstance(c_arts, dict) and k in c_arts
        }
        self._json_reply(
            200,
            {
                "job_id": job_id,
                "clip_id": clip_id,
                "revision": int(c_meta.get("revision", 1)) if isinstance(c_meta, dict) else 1,
                "hook_title_ckb": hook_title_ckb,
                "can_remux_subs": clean_path.is_file() and clean_path.stat().st_size > 0,
                "duration_ms": duration_ms,
                "width": clip_width,
                "height": clip_height,
                "render_tier": render_tier,
                "show_cards": show_cards_flag,
                "disabled_card_indices": disabled_card_indices,
                "visual_interrupts": visual_interrupts_list,
                "b_roll": b_roll_list,
                "available_broll_assets": available_broll_assets,
                "words": words_list,
                "locked_crops": locked_crops,
                "split_screen_windows_ms": split_windows,
                "camera_shots": camera_shots,
                "cover_candidates": cover_candidates,
                "download_urls": dl_urls,
            },
        )

    def _parse_v8_clip_edit_payload(
        self,
        payload: Mapping[str, Any],
        *,
        max_repairs: int = 128,
        require_original: bool = False,
        default_reason: str = "studio_editor",
    ) -> (
        tuple[
            list[Any],
            str | None,
            bool,
            bool | None,
            list[int] | None,
            dict[int, str | None] | None,
        ]
        | None
    ):
        from hawedit.v8.schema import WordRepair

        repairs: list[WordRepair] = []
        raw_repairs = payload.get("repairs")
        if raw_repairs is not None:
            if not isinstance(raw_repairs, list) or len(raw_repairs) > max_repairs:
                self._json_reply(400, {"error": "repairs must be a bounded list of word repairs"})
                return None
            for item in raw_repairs:
                if not isinstance(item, Mapping):
                    self._json_reply(400, {"error": "Each repair must be an object"})
                    return None
                idx = item.get("word_index")
                rep = item.get("repaired")
                orig = item.get("original", "")
                if (
                    isinstance(idx, bool)
                    or not isinstance(idx, int)
                    or idx < 0
                    or not isinstance(rep, str)
                    or not rep.strip()
                    or len(rep.strip()) > 80
                    or not isinstance(orig, str)
                    or (require_original and not orig.strip())
                ):
                    self._json_reply(400, {"error": "Malformed WordRepair payload"})
                    return None
                repairs.append(
                    WordRepair(
                        word_index=idx,
                        original=orig.strip(),
                        repaired=rep.strip(),
                        reason=str(item.get("reason") or default_reason)[:80],
                    )
                )

        try:
            hook_override = _validate_bounded_opt_text(
                payload.get("hook_title_ckb"), "hook_title_ckb", max_len=160
            )
        except ValueError as exc:
            self._json_reply(400, {"error": str(exc)})
            return None

        enable_grill = payload.get("enable_grill", True)
        if type(enable_grill) is not bool:
            self._json_reply(400, {"error": "enable_grill must be a boolean"})
            return None

        show_cards_opt: bool | None = None
        if "show_cards" in payload and payload["show_cards"] is not None:
            if type(payload["show_cards"]) is not bool:
                self._json_reply(400, {"error": "show_cards must be a boolean"})
                return None
            show_cards_opt = payload["show_cards"]

        disabled_cards_opt: list[int] | None = None
        if "disabled_card_indices" in payload and payload["disabled_card_indices"] is not None:
            raw_dis = payload["disabled_card_indices"]
            if (
                not isinstance(raw_dis, list)
                or len(raw_dis) > 32
                or any(type(v) is not int or v < 0 or v >= 32 for v in raw_dis)
            ):
                self._json_reply(
                    400, {"error": "disabled_card_indices must be a list of non-negative ints"}
                )
                return None
            disabled_cards_opt = list(raw_dis)

        broll_swaps_opt: dict[int, str | None] | None = None
        if "broll_swaps" in payload and payload["broll_swaps"] is not None:
            raw_sw = payload["broll_swaps"]
            if not isinstance(raw_sw, Mapping) or len(raw_sw) > 16:
                self._json_reply(400, {"error": "broll_swaps must be a bounded object"})
                return None
            parsed_swaps: dict[int, str | None] = {}
            for k_raw, v_raw in raw_sw.items():
                if not isinstance(k_raw, str) or not k_raw.isdecimal():
                    self._json_reply(400, {"error": "broll_swaps keys must be slot index strings"})
                    return None
                slot_i = int(k_raw)
                if slot_i < 0 or slot_i >= 16:
                    self._json_reply(400, {"error": "broll_swaps slot index out of range"})
                    return None
                if v_raw is None:
                    parsed_swaps[slot_i] = None
                elif isinstance(v_raw, str) and len(v_raw.strip()) <= 160:
                    clean_v = v_raw.strip()
                    if any(ord(c) < 32 for c in v_raw) or (
                        clean_v and ("/" in clean_v or "\\" in clean_v or ".." in clean_v)
                    ):
                        self._json_reply(400, {"error": "Invalid B-roll asset filename"})
                        return None
                    parsed_swaps[slot_i] = clean_v or None
                else:
                    self._json_reply(400, {"error": "broll_swaps values must be filename or null"})
                    return None
            broll_swaps_opt = parsed_swaps

        return (
            repairs,
            hook_override,
            enable_grill,
            show_cards_opt,
            disabled_cards_opt,
            broll_swaps_opt,
        )

    def _handle_v8_clip_revise(self, raw_job_id: str, raw_clip_id: str) -> None:
        resolved = self._resolve_v8_clip_target(raw_job_id, raw_clip_id)
        if resolved is None:
            return
        job_id, clip_id, job_dir, mp4_path, report_doc = resolved
        try:
            payload = self._read_json()
        except UploadError as exc:
            self._json_reply(400, {"error": str(exc)})
            return

        allowed = {
            "repairs",
            "hook_title_ckb",
            "cover_at_seconds",
            "enable_grill",
            "show_cards",
            "disabled_card_indices",
            "broll_swaps",
        }
        unknown = set(payload) - allowed
        if unknown:
            self._json_reply(
                400, {"error": f"Unsupported revise fields: {', '.join(sorted(unknown))}"}
            )
            return

        parsed_edit = self._parse_v8_clip_edit_payload(
            payload, max_repairs=128, require_original=False, default_reason="studio_editor"
        )
        if parsed_edit is None:
            return
        (
            repairs,
            hook_override,
            enable_grill,
            show_cards_opt,
            disabled_cards_opt,
            broll_swaps_opt,
        ) = parsed_edit

        raw_cover_at = payload.get("cover_at_seconds")
        cover_at: float | None = None
        if raw_cover_at is not None:
            if (
                isinstance(raw_cover_at, bool)
                or not isinstance(raw_cover_at, int | float)
                or not math.isfinite(float(raw_cover_at))
                or float(raw_cover_at) < 0.0
            ):
                self._json_reply(400, {"error": "cover_at_seconds must be a non-negative number"})
                return
            cover_at = float(raw_cover_at)

        if (
            not repairs
            and hook_override is None
            and cover_at is None
            and show_cards_opt is None
            and disabled_cards_opt is None
            and broll_swaps_opt is None
        ):
            self._json_reply(
                400,
                {
                    "error": (
                        "Provide at least one word repair, hook_title_ckb, cover_at_seconds, "
                        "card toggle, or broll_swaps"
                    )
                },
            )
            return

        from hawedit.render import RenderError
        from hawedit.v8.compiler import (
            ReelQualityError,
            V8CompileError,
            export_v8_clip_master,
            remux_v8_clip_subtitles,
        )

        rev_state: dict[str, Any] = {"revision": 2, "hook_title_ckb": clip_id}
        with JOB_MANAGER._clip_mutation_lock(job_id, clip_id):
            try:
                if broll_swaps_opt is not None:
                    cur_w, cur_h = 1080, 1920
                    w_p = mp4_path.parent / f"{clip_id}.words.json"
                    if w_p.is_file():
                        try:
                            w_doc = json.loads(w_p.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            w_doc = None
                        if isinstance(w_doc, Mapping):
                            if (
                                isinstance(w_doc.get("width"), int)
                                and not isinstance(w_doc.get("width"), bool)
                                and w_doc["width"] >= 2
                            ):
                                cur_w = int(w_doc["width"])
                            if (
                                isinstance(w_doc.get("height"), int)
                                and not isinstance(w_doc.get("height"), bool)
                                and w_doc["height"] >= 2
                            ):
                                cur_h = int(w_doc["height"])
                    m_res = export_v8_clip_master(
                        mp4_path,
                        width=cur_w,
                        height=cur_h,
                        broll_swaps=broll_swaps_opt,
                        show_cards=show_cards_opt,
                        disabled_card_indices=disabled_cards_opt,
                        hook_title_ckb=hook_override,
                        cover_at_seconds=cover_at,
                        repairs=repairs,
                        enable_grill=enable_grill,
                    )
                    mp4_out_path = m_res.mp4_path
                    grill_ok = bool(m_res.grill_passed) if m_res.grill_passed is not None else True
                    repairs_count = len(repairs)
                    elapsed_val = round(m_res.wall_seconds, 2)
                else:
                    res = remux_v8_clip_subtitles(
                        mp4_path,
                        repairs,
                        hook_title_ckb=hook_override,
                        cover_at_seconds=cover_at,
                        show_cards=show_cards_opt,
                        disabled_card_indices=disabled_cards_opt,
                        enable_grill=enable_grill,
                    )
                    mp4_out_path = res.mp4_path
                    grill_ok = bool(res.grill_passed)
                    repairs_count = len(res.repairs_applied)
                    elapsed_val = round(res.wall_seconds, 2)
            except (V8CompileError, ReelQualityError, RenderError) as exc:
                self._json_reply(422, {"error": str(exc), "code": "remux_failed"})
                return

            mp4_sha = sha256_file(mp4_out_path)

            def _apply_revise_meta(doc: dict[str, Any]) -> None:
                v8_meta = doc.setdefault("v8_episode", {})
                c_meta = v8_meta.setdefault("clip_meta", {}).setdefault(clip_id, {})
                prev_rev = (
                    int(c_meta.get("revision", 1)) if isinstance(c_meta.get("revision"), int) else 1
                )
                new_rev = prev_rev + 1
                c_meta["revision"] = new_rev
                c_meta["sha256"] = mp4_sha
                c_meta["grill_passed"] = grill_ok
                if hook_override is not None:
                    c_meta["hook_title_ckb"] = hook_override
                rev_state["revision"] = new_rev
                rev_state["hook_title_ckb"] = c_meta.get("hook_title_ckb", clip_id)

            self._update_v8_report_doc(job_dir, job_id, report_doc, mutate=_apply_revise_meta)
        new_rev = int(rev_state["revision"])

        encoded_job_id = quote(job_id, safe="")
        encoded_cid = quote(clip_id, safe="")
        self._json_reply(
            200,
            {
                "job_id": job_id,
                "clip_id": clip_id,
                "revision": new_rev,
                "sha256": mp4_sha,
                "grill_passed": grill_ok,
                "repairs_applied": repairs_count,
                "hook_title_ckb": rev_state["hook_title_ckb"],
                "preview_url": (
                    f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/preview?rev={new_rev}"
                ),
                "cover_url": (
                    f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/cover.png?rev={new_rev}"
                ),
                "elapsed_s": elapsed_val,
            },
        )

    def _handle_v8_clip_export_master(self, raw_job_id: str, raw_clip_id: str) -> None:
        resolved = self._resolve_v8_clip_target(raw_job_id, raw_clip_id)
        if resolved is None:
            return
        job_id, clip_id, job_dir, mp4_path, report_doc = resolved
        try:
            payload = self._read_json()
        except UploadError as exc:
            self._json_reply(400, {"error": str(exc)})
            return

        allowed = {
            "resolution",
            "show_cards",
            "disabled_card_indices",
            "broll_swaps",
            "hook_title_ckb",
            "repairs",
            "enable_grill",
        }
        unknown = set(payload) - allowed
        if unknown:
            self._json_reply(
                400, {"error": f"Unsupported export-master fields: {', '.join(sorted(unknown))}"}
            )
            return

        resolution = str(payload.get("resolution") or "1080p").strip().lower()
        if resolution == "4k":
            width, height = 2160, 3840
        elif resolution == "1080p":
            width, height = 1080, 1920
        else:
            self._json_reply(400, {"error": "resolution must be '1080p' or '4k'"})
            return

        parsed_edit = self._parse_v8_clip_edit_payload(
            payload, max_repairs=64, require_original=True, default_reason="studio_edit"
        )
        if parsed_edit is None:
            return
        (
            repairs_m,
            hook_override_m,
            enable_grill,
            show_cards_opt,
            disabled_cards_opt,
            broll_swaps_opt,
        ) = parsed_edit

        from hawedit.render import RenderError
        from hawedit.v8.compiler import ReelQualityError, V8CompileError, export_v8_clip_master

        rev_box: dict[str, int] = {"revision": 2}
        with JOB_MANAGER._clip_mutation_lock(job_id, clip_id):
            try:
                res = export_v8_clip_master(
                    mp4_path,
                    width=width,
                    height=height,
                    broll_swaps=broll_swaps_opt,
                    show_cards=show_cards_opt,
                    disabled_card_indices=disabled_cards_opt,
                    hook_title_ckb=hook_override_m,
                    repairs=repairs_m,
                    enable_grill=enable_grill,
                )
            except (V8CompileError, ReelQualityError, RenderError) as exc:
                self._json_reply(422, {"error": str(exc), "code": "export_master_failed"})
                return

            mp4_sha = sha256_file(res.mp4_path)
            grill_ok_m = bool(res.grill_passed) if res.grill_passed is not None else True

            def _apply_master_meta(doc: dict[str, Any]) -> None:
                v8_meta = doc.setdefault("v8_episode", {})
                c_meta = v8_meta.setdefault("clip_meta", {}).setdefault(clip_id, {})
                prev_rev = (
                    int(c_meta.get("revision", 1)) if isinstance(c_meta.get("revision"), int) else 1
                )
                new_rev = prev_rev + 1
                c_meta["revision"] = new_rev
                c_meta["sha256"] = mp4_sha
                c_meta["grill_passed"] = grill_ok_m
                c_meta["render_tier"] = res.render_tier
                c_meta["width"] = res.width
                c_meta["height"] = res.height
                if hook_override_m is not None:
                    c_meta["hook_title_ckb"] = hook_override_m
                rev_box["revision"] = new_rev

            self._update_v8_report_doc(job_dir, job_id, report_doc, mutate=_apply_master_meta)
        new_rev = rev_box["revision"]

        encoded_job_id = quote(job_id, safe="")
        encoded_cid = quote(clip_id, safe="")
        self._json_reply(
            200,
            {
                "job_id": job_id,
                "clip_id": clip_id,
                "revision": new_rev,
                "width": res.width,
                "height": res.height,
                "render_tier": res.render_tier,
                "sha256": mp4_sha,
                "grill_passed": grill_ok_m,
                "broll_count": res.broll_count,
                "preview_url": (
                    f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/preview?rev={new_rev}"
                ),
                "cover_url": (
                    f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/cover.png?rev={new_rev}"
                ),
                "elapsed_s": round(res.wall_seconds, 2),
            },
        )

    def _handle_v8_clip_cover(self, raw_job_id: str, raw_clip_id: str) -> None:
        resolved = self._resolve_v8_clip_target(raw_job_id, raw_clip_id)
        if resolved is None:
            return
        job_id, clip_id, job_dir, mp4_path, report_doc = resolved
        try:
            payload = self._read_json()
        except UploadError as exc:
            self._json_reply(400, {"error": str(exc)})
            return
        unknown = set(payload) - {"at_seconds"}
        if unknown:
            self._json_reply(
                400, {"error": f"Unsupported cover fields: {', '.join(sorted(unknown))}"}
            )
            return
        raw_at = payload.get("at_seconds")
        at_seconds: float | None = None
        if raw_at is not None:
            if (
                isinstance(raw_at, bool)
                or not isinstance(raw_at, int | float)
                or not math.isfinite(float(raw_at))
                or float(raw_at) < 0.0
            ):
                self._json_reply(400, {"error": "at_seconds must be a non-negative number or null"})
                return
            at_seconds = float(raw_at)

        from hawedit.v8.delivery_pack import DeliveryPackError, extract_v8_cover_png

        cover_path = mp4_path.parent / f"{clip_id}.v8.cover.png"
        social_zip = mp4_path.parent / f"{clip_id}.v8.social.zip"
        for target_p in (cover_path, social_zip):
            try:
                tst = target_p.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(tst.st_mode) or is_reparse_point(tst):
                self._json_reply(400, {"error": f"Refusing symlink artifact: {target_p.name}"})
                return

        staged_cover = mp4_path.parent / f".cov_{uuid.uuid4().hex[:8]}.png"
        staged_zip = mp4_path.parent / f".soc_{uuid.uuid4().hex[:8]}.zip"
        max_social_zip_bytes = 512 * 1024 * 1024
        encoded_job_id = quote(job_id, safe="")
        encoded_cid = quote(clip_id, safe="")
        with JOB_MANAGER._clip_mutation_lock(job_id, clip_id):
            try:
                extract_v8_cover_png(mp4_path, staged_cover, at_seconds=at_seconds)
                cover_bytes = staged_cover.read_bytes()
                cover_sha = hashlib.sha256(cover_bytes).hexdigest()
                # Stage .v8.social.zip via bounded 1 MiB streaming BEFORE replacing live cover.png.
                zip_ready = False
                if social_zip.is_file():
                    total_zip_bytes = len(cover_bytes)
                    with (
                        zipfile.ZipFile(social_zip, "r") as zin,
                        zipfile.ZipFile(staged_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout,
                    ):
                        for info in zin.infolist():
                            if info.filename == "cover.png":
                                continue
                            if validate_zip_member(info, allow_dirs=True) is None:
                                raise DeliveryPackError(
                                    f"Refusing unsafe member path in social zip: {info.filename}"
                                )
                            dst_info = zipfile.ZipInfo(
                                filename=info.filename, date_time=info.date_time
                            )
                            dst_info.compress_type = info.compress_type
                            dst_info.external_attr = info.external_attr
                            dst_info.flag_bits = info.flag_bits & ~0x8
                            with (
                                zin.open(info, "r") as src_stream,
                                zout.open(dst_info, "w") as dst_stream,
                            ):
                                while chunk := src_stream.read(1024 * 1024):
                                    total_zip_bytes += len(chunk)
                                    if total_zip_bytes > max_social_zip_bytes:
                                        raise DeliveryPackError(
                                            f"Social zip exceeds {max_social_zip_bytes} byte cap"
                                        )
                                    dst_stream.write(chunk)
                        zout.writestr("cover.png", cover_bytes)
                    zip_ready = True
                if zip_ready:
                    replace_atomic(staged_zip, social_zip)
                replace_atomic(staged_cover, cover_path)
            except (DeliveryPackError, zipfile.BadZipFile, OSError) as exc:
                self._json_reply(422, {"error": f"Cover extraction failed: {exc}"})
                return
            finally:
                staged_zip.unlink(missing_ok=True)
                staged_cover.unlink(missing_ok=True)

            cover_url = (
                f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/cover.png?v={cover_sha[:12]}"
            )
            rel_cov = _job_relative_parts(job_dir, cover_path)
            if rel_cov is not None:

                def _apply_cover_meta(doc: dict[str, Any]) -> None:
                    v8_ep = doc.setdefault("v8_episode", {})
                    v8_ep.setdefault("clips", {}).setdefault(clip_id, {})["cover"] = "/".join(
                        rel_cov
                    )
                    v8_ep.setdefault("clip_meta", {}).setdefault(clip_id, {})["cover_url"] = (
                        cover_url
                    )

                self._update_v8_report_doc(job_dir, job_id, report_doc, mutate=_apply_cover_meta)

        self._json_reply(
            200,
            {
                "job_id": job_id,
                "clip_id": clip_id,
                "at_seconds": at_seconds,
                "cover_sha256": cover_sha,
                "cover_url": cover_url,
            },
        )

    def _handle_v8_clip_export_nle(self, raw_job_id: str, raw_clip_id: str) -> None:
        resolved = self._resolve_v8_clip_target(raw_job_id, raw_clip_id)
        if resolved is None:
            return
        job_id, clip_id, job_dir, mp4_path, report_doc = resolved
        try:
            payload = self._read_json()
        except UploadError as exc:
            self._json_reply(400, {"error": str(exc)})
            return
        unknown = set(payload) - {"format", "write_capcut_draft"}
        if unknown:
            self._json_reply(
                400, {"error": f"Unsupported export-nle fields: {', '.join(sorted(unknown))}"}
            )
            return
        raw_fmt = payload.get("format")
        if raw_fmt not in ("capcut", "premiere", "fcpxml"):
            self._json_reply(400, {"error": "format must be 'capcut', 'premiere', or 'fcpxml'"})
            return
        write_draft = payload.get("write_capcut_draft", False)
        if not isinstance(write_draft, bool):
            self._json_reply(400, {"error": "write_capcut_draft must be a boolean"})
            return

        from hawedit.v8.nle_export import NLEExportError, export_nle_project

        kind_map = {"capcut": "capcut_zip", "premiere": "premiere_xml", "fcpxml": "fcpxml"}
        art_kind = kind_map[raw_fmt]
        with JOB_MANAGER._clip_mutation_lock(job_id, clip_id):
            try:
                nle_res = export_nle_project(
                    mp4_path,
                    fmt=raw_fmt,
                    out_dir=mp4_path.parent,
                    write_capcut_draft=write_draft,
                )
            except (NLEExportError, OSError, ValueError) as exc:
                self._json_reply(422, {"error": str(exc)})
                return

            rel_out = _job_relative_parts(job_dir, nle_res.output_path)
            if rel_out is not None:

                def _apply_nle_meta(doc: dict[str, Any]) -> None:
                    doc.setdefault("v8_episode", {}).setdefault("clips", {}).setdefault(
                        clip_id, {}
                    )[art_kind] = "/".join(rel_out)

                self._update_v8_report_doc(job_dir, job_id, report_doc, mutate=_apply_nle_meta)

        encoded_job_id = quote(job_id, safe="")
        encoded_cid = quote(clip_id, safe="")
        self._json_reply(
            200,
            {
                **nle_res.to_dict(),
                "artifact_kind": art_kind,
                "download_url": (
                    f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/artifacts/{art_kind}"
                ),
            },
        )

    def _serve_v8_doctor(self, *, refresh: bool = False) -> None:
        global _V8_DOCTOR_CACHE
        try:
            doctor_mod = importlib.import_module("hawedit.v8.doctor")
            run_fn = doctor_mod.run_v8_doctor
            with _V8_DOCTOR_FLIGHT_LOCK:
                now = time.monotonic()
                if not refresh:
                    with _V8_DOCTOR_CACHE_LOCK:
                        if (
                            _V8_DOCTOR_CACHE is not None
                            and _V8_DOCTOR_CACHE[0] is run_fn
                            and now - _V8_DOCTOR_CACHE[1] < _V8_DOCTOR_CACHE_TTL_S
                        ):
                            self._json_reply(200, _V8_DOCTOR_CACHE[2])
                            return
                report = run_fn()
                payload = report.to_dict() if hasattr(report, "to_dict") else dict(report)
                with _V8_DOCTOR_CACHE_LOCK:
                    _V8_DOCTOR_CACHE = (run_fn, time.monotonic(), payload)
            self._json_reply(200, payload)
        except Exception as exc:
            self._json_reply(503, {"error": f"V8 preflight doctor unavailable: {exc}"})

    def _serve_v8_presets(self) -> None:
        try:
            styles_mod = importlib.import_module("hawedit.v8.styles")
            presets = list(styles_mod.list_client_style_presets())
            self._json_reply(200, {"presets": presets})
        except Exception as exc:
            self._json_reply(503, {"error": f"V8 client style presets unavailable: {exc}"})

    def _serve_v8_vnext_capabilities(self) -> None:
        try:
            gpu_mod = importlib.import_module("hawedit.gpu_scheduler")
            otio_mod = importlib.import_module("hawedit.editorial.otio_adapter")
            placement_mod = importlib.import_module("hawedit.placement_optimizer")
            self._json_reply(
                200,
                {
                    "cut_picker_modes": ["stock", "guarded", "unrestricted"],
                    "camera_planners": ["locked", "semi-markov"],
                    "platform_profiles": list(placement_mod.PLATFORM_UI_EXCLUSIONS.keys()),
                    "otio_schema": "Timeline.1",
                    "otio_target_version": str(otio_mod.OTIO_TARGET_VERSION),
                    "gpu_reserve_mib": int(gpu_mod.DEFAULT_GPU_RESERVE_MIB),
                },
            )
        except Exception as exc:
            self._json_reply(503, {"error": f"V8 vNext capabilities unavailable: {exc}"})

    def _v8_report_data(self, job_id: str) -> dict[str, Any] | None:
        try:
            validate_media_id(job_id)
            with JOB_MANAGER._job_save_lock(job_id):
                raw, _ = _read_safe_job_file_bytes(
                    JOB_MANAGER._jobs_dir, job_id, ("report.json",), max_bytes=4 * 1024 * 1024
                )
            doc = json.loads(raw.decode("utf-8"))
        except Exception:
            return None
        if not isinstance(doc, dict):
            return None
        v8_ep = doc.get("v8_episode")
        return dict(v8_ep) if isinstance(v8_ep, dict) else None

    def _send_security_headers(self, *, csp: str | None = None) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if csp:
            self.send_header("Content-Security-Policy", csp)

    def _stream_opened_range(
        self,
        stream: IO[bytes],
        size: int,
        *,
        etag: str,
        content_type: str,
        as_preview: bool = False,
        download_name: str | None = None,
    ) -> None:
        range_header = self.headers.get("Range")
        if self.command == "HEAD" or len(self.headers.get_all("Range", [])) != 1:
            range_header = None
        validators = self.headers.get_all("If-Range", [])
        if validators and (len(validators) != 1 or validators[0] != etag):
            range_header = None
        try:
            selected = byte_range(range_header, size)
        except UnsatisfiableRange:
            self._headers_sent = True
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            if as_preview:
                self.send_header("X-HawEdit-Artifact-State", "private-preview")
            self.end_headers()
            return
        start, end = selected if selected is not None else (0, size - 1)
        self._headers_sent = True
        self.send_response(206 if selected is not None else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if as_preview:
            self.send_header("X-HawEdit-Artifact-State", "private-preview")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        if selected is not None:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command != "HEAD":
            if isinstance(self.connection, socket.socket):
                self.connection.settimeout(60)
            stream.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _stream_safe_v8_artifact(
        self,
        job_id: str,
        rel_parts: tuple[str, ...],
        *,
        content_type: str = "video/mp4",
        as_preview: bool = False,
        download_name: str | None = None,
    ) -> None:
        self._headers_sent = False
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            target = _resolve_safe_job_file(JOB_MANAGER._jobs_dir, job_id, rel_parts)
            before = target.lstat()
            with os.fdopen(os.open(target, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                _plain_fs_entry(opened, directory=False)
                if (before.st_dev, before.st_ino, before.st_size) != (
                    opened.st_dev,
                    opened.st_ino,
                    opened.st_size,
                ):
                    raise ArtifactError("Video artifact changed while opening", status=409)
                size = opened.st_size
                if size <= 0:
                    raise ArtifactError("Video artifact is empty", status=409)
                cache_key = (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
                with _V8_ETAG_LOCK:
                    cached_etag = _V8_ETAG_CACHE.get(cache_key)
                    if cached_etag is not None:
                        _V8_ETAG_CACHE.move_to_end(cache_key)
                if cached_etag is None:
                    hasher = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        hasher.update(chunk)
                    cached_etag = f'"{hasher.hexdigest()}"'
                    with _V8_ETAG_LOCK:
                        _V8_ETAG_CACHE[cache_key] = cached_etag
                        _V8_ETAG_CACHE.move_to_end(cache_key)
                        while len(_V8_ETAG_CACHE) > _V8_ETAG_CACHE_MAX:
                            _V8_ETAG_CACHE.popitem(last=False)
                self._stream_opened_range(
                    stream,
                    size,
                    etag=cached_etag,
                    content_type=content_type,
                    as_preview=as_preview,
                    download_name=download_name,
                )
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            return
        except ArtifactError as exc:
            if not self._headers_sent:
                self._json_reply(
                    exc.status, {"error": str(exc), "code": "preview_evidence_refused"}
                )
            else:
                self.close_connection = True
        except FileNotFoundError:
            if not self._headers_sent:
                self._json_reply(404, {"error": "Requested video artifact was not found"})
            else:
                self.close_connection = True
        except OSError:
            if not self._headers_sent:
                self._json_reply(503, {"error": "Video artifact storage is unavailable"})
            else:
                self.close_connection = True

    def _serve_v8_bytes(
        self,
        data: bytes,
        etag_hex: str,
        content_type: str,
        *,
        download_name: str | None = None,
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", f'"{etag_hex}"')
        self.send_header("Cache-Control", "no-store")
        csp = _ARTIFACT_HTML_CSP if content_type.startswith("text/html") else None
        self._send_security_headers(csp=csp)
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (ConnectionError, TimeoutError):
                self.close_connection = True

    def _serve_v8_review_sheet(self, raw_job_id: str) -> None:
        try:
            job_id = unquote(raw_job_id, errors="strict")
            validate_media_id(job_id)
        except (UnicodeError, ValueError):
            self._json_reply(400, {"error": "Malformed studio job identifier"})
            return
        v8_meta = self._v8_report_data(job_id)
        candidates: list[tuple[str, ...]] = []
        if v8_meta and isinstance(v8_meta.get("review_sheet"), str):
            candidates.append(tuple(v8_meta["review_sheet"].split("/")))
        candidates.extend([("v8", "client-review.html"), ("client-review.html",)])
        last_exc: ArtifactError | None = None
        for rel_parts in candidates:
            if not rel_parts or rel_parts[-1] != "client-review.html":
                continue
            try:
                data, digest = _read_safe_job_file_bytes(
                    JOB_MANAGER._jobs_dir, job_id, rel_parts, max_bytes=_V8_SMALL_ARTIFACT_LIMIT
                )
                parent_parts = rel_parts[:-1]
                base_suffix = (
                    "/".join(quote(part, safe="") for part in parent_parts) + "/"
                    if parent_parts
                    else ""
                )
                base_href = f"/api/jobs/{quote(job_id, safe='')}/artifacts/{base_suffix}"
                html_text = data.decode("utf-8", errors="replace")
                base_tag = f'<base href="{base_href}">'
                if "<head>" in html_text and "<base " not in html_text:
                    html_text = html_text.replace("<head>", f"<head>\n  {base_tag}", 1)
                    data = html_text.encode("utf-8")
                    digest = hashlib.sha256(data).hexdigest()
                self._serve_v8_bytes(data, digest, "text/html; charset=utf-8")
                return
            except ArtifactError as exc:
                last_exc = exc
                if exc.status != 404:
                    break
        status = last_exc.status if last_exc is not None else 404
        msg = str(last_exc) if last_exc is not None else "Client review sheet not found"
        self._json_reply(status, {"error": msg})

    def _serve_v8_clip_artifact(
        self, raw_job_id: str, raw_clip_id: str, raw_kind: str, *, as_preview: bool = False
    ) -> None:
        try:
            job_id = unquote(raw_job_id, errors="strict")
            clip_id = unquote(raw_clip_id, errors="strict")
            kind_key = unquote(raw_kind, errors="strict").strip().lower()
            validate_media_id(job_id)
            validate_media_id(clip_id)
        except (UnicodeError, ValueError):
            self._json_reply(400, {"error": "Malformed studio identifier encoding"})
            return
        spec = _V8_ARTIFACT_KINDS.get(kind_key)
        if spec is None:
            self._json_reply(400, {"error": f"Unsupported V8 artifact kind: {kind_key!r}"})
            return
        canonical_kind, content_type = spec
        v8_meta = self._v8_report_data(job_id)
        clips_map = v8_meta.get("clips") if isinstance(v8_meta, dict) else None
        clip_artifacts = clips_map.get(clip_id) if isinstance(clips_map, dict) else None
        rel_str = clip_artifacts.get(canonical_kind) if isinstance(clip_artifacts, dict) else None
        if not isinstance(rel_str, str) or not rel_str:
            self._json_reply(404, {"error": "Requested V8 clip artifact was not found"})
            return
        rel_parts = tuple(rel_str.split("/"))
        if canonical_kind in {"mp4", "social_zip", "capcut_zip"}:
            self._stream_safe_v8_artifact(
                job_id,
                rel_parts,
                content_type=content_type,
                as_preview=as_preview,
                download_name=None if as_preview else rel_parts[-1],
            )
            return
        try:
            data, digest = _read_safe_job_file_bytes(
                JOB_MANAGER._jobs_dir, job_id, rel_parts, max_bytes=_V8_SMALL_ARTIFACT_LIMIT
            )
            dl_name = None if canonical_kind == "cover" else rel_parts[-1]
            self._serve_v8_bytes(data, digest, content_type, download_name=dl_name)
        except ArtifactError as exc:
            self._json_reply(exc.status, {"error": str(exc)})

    def _serve_v8_job_artifact(self, raw_job_id: str, raw_segments: list[str]) -> None:
        try:
            job_id = unquote(raw_job_id, errors="strict")
            validate_media_id(job_id)
            rel_parts = tuple(unquote(seg, errors="strict") for seg in raw_segments)
            _validate_safe_rel_parts(rel_parts)
        except (UnicodeError, ValueError, ArtifactError) as exc:
            self._json_reply(400, {"error": f"Refused unsafe artifact path: {exc}"})
            return
        content_type = _content_type_for_v8_filename(rel_parts[-1])
        if content_type is None:
            self._json_reply(400, {"error": "Artifact extension is not allowed"})
            return
        if content_type in {"video/mp4", "application/zip"}:
            self._stream_safe_v8_artifact(
                job_id, rel_parts, content_type=content_type, download_name=rel_parts[-1]
            )
            return
        try:
            data, digest = _read_safe_job_file_bytes(
                JOB_MANAGER._jobs_dir, job_id, rel_parts, max_bytes=_V8_SMALL_ARTIFACT_LIMIT
            )
            dl_name = (
                None if content_type in {"image/png", "text/html; charset=utf-8"} else rel_parts[-1]
            )
            self._serve_v8_bytes(data, digest, content_type, download_name=dl_name)
        except ArtifactError as exc:
            self._json_reply(exc.status, {"error": str(exc)})

    def _serve_preview(self, job_id: str, clip_id: str) -> None:
        job_doc = JOB_MANAGER.get_job(job_id)
        opts = job_doc.get("options") if isinstance(job_doc, dict) else None
        is_v8_job = isinstance(opts, dict) and opts.get("engine") == "v8"
        if is_v8_job:
            self._serve_v8_clip_artifact(job_id, clip_id, "mp4", as_preview=True)
            return
        if job_doc is None:
            try:
                validate_media_id(job_id)
            except ValueError:
                self._json_reply(400, {"error": "Malformed studio identifier encoding"})
                return
        if self._v8_report_data(job_id) is not None:
            self._serve_v8_clip_artifact(job_id, clip_id, "mp4", as_preview=True)
            return
        self._headers_sent = False
        try:
            with open_preview(
                JOB_MANAGER._jobs_dir, job_id, clip_id, spool=(self.command != "HEAD")
            ) as preview:
                self._stream_opened_range(
                    preview.stream,
                    preview.size,
                    etag=f'"{preview.sha256}"',
                    content_type="video/mp4",
                    as_preview=True,
                )
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            return
        except ArtifactError as exc:
            if not self._headers_sent:
                self._json_reply(
                    exc.status, {"error": str(exc), "code": "preview_evidence_refused"}
                )
            else:
                self.close_connection = True
        except OSError:
            if not self._headers_sent:
                self._json_reply(503, {"error": "Preview storage is unavailable"})
            else:
                self.close_connection = True

    def do_GET(self) -> None:
        if not self._local_write():
            return
        parsed = urlparse(self.path)
        if parsed.scheme or parsed.netloc:
            self._json_reply(400, {"error": "Use a relative local studio request target"})
            return
        path = parsed.path

        if path == "/assets/fonts/Vazirmatn.ttf":
            try:
                data = font_bytes(ROOT)
            except ArtifactError as exc:
                self._json_reply(exc.status, {"error": str(exc)})
                return
            self.send_response(200)
            self.send_header("Content-Type", "font/ttf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return

        if path == "/api/v8/doctor":
            query = parse_qs(parsed.query, keep_blank_values=False)
            refresh = query.get("refresh", [""])[-1].strip().lower() in {"1", "true", "yes"}
            self._serve_v8_doctor(refresh=refresh)
            return

        if path == "/api/v8/presets":
            self._serve_v8_presets()
            return

        if path == "/api/v8/vnext/capabilities":
            self._serve_v8_vnext_capabilities()
            return

        components = path.split("/")
        if (
            len(components) == 5
            and components[1:3] == ["api", "jobs"]
            and components[4] == "events"
        ):
            self._serve_job_events(components[3])
            return

        if (
            len(components) == 5
            and components[1:3] == ["api", "jobs"]
            and components[4] == "review.html"
        ):
            self._serve_v8_review_sheet(components[3])
            return

        if (
            len(components) >= 6
            and components[1:3] == ["api", "jobs"]
            and components[4] == "artifacts"
        ):
            self._serve_v8_job_artifact(components[3], components[5:])
            return

        if (
            len(components) == 7
            and components[1:3] == ["api", "jobs"]
            and components[4] == "clips"
            and components[6] == "preview"
        ):
            try:
                self._serve_preview(
                    unquote(components[3], errors="strict"), unquote(components[5], errors="strict")
                )
            except UnicodeError:
                self._json_reply(400, {"error": "Malformed studio identifier encoding"})
            return

        if (
            len(components) == 7
            and components[1:3] == ["api", "jobs"]
            and components[4] == "clips"
            and components[6] == "cover.png"
        ):
            self._serve_v8_clip_artifact(components[3], components[5], "cover")
            return

        if (
            len(components) == 7
            and components[1:3] == ["api", "jobs"]
            and components[4] == "clips"
            and components[6] == "editor-state"
        ):
            self._serve_v8_clip_editor_state(components[3], components[5])
            return

        if (
            len(components) == 8
            and components[1:3] == ["api", "jobs"]
            and components[4] == "clips"
            and components[6] == "artifacts"
        ):
            self._serve_v8_clip_artifact(components[3], components[5], components[7])
            return

        if path.startswith("/api/uploads/"):
            try:
                self._json_reply(200, _upload_store().status(path.removeprefix("/api/uploads/")))
            except UploadError as exc:
                self._json_reply(400, {"error": str(exc)})
            except (OSError, StudioStorageError) as exc:
                self._json_reply(503, {"error": f"Upload recovery storage failed: {exc}"})
            return

        if path in ("/", "/index.html"):
            data = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers(csp=_STUDIO_HTML_CSP)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return

        if path in {"/api/jobs", "/api/history"}:
            live_rows = JOB_MANAGER.get_live_jobs()
            skip_ids = {str(row["job_id"]) for row in live_rows} | JOB_MANAGER.persisting_job_ids()
            history = read_history(JOB_MANAGER._jobs_dir, skip_job_ids=skip_ids)
            # Re-check live/persisting IDs after scanning disk to drop TOCTOU 409 diagnostics
            # for jobs whose folders were created concurrently while read_history ran.
            post_live_rows = JOB_MANAGER.get_live_jobs()
            post_skip_ids = (
                skip_ids
                | {str(row["job_id"]) for row in post_live_rows}
                | JOB_MANAGER.persisting_job_ids()
            )
            if isinstance(history.get("diagnostics"), list):
                history["diagnostics"] = [
                    d
                    for d in history["diagnostics"]
                    if not (isinstance(d, dict) and d.get("job_id") in post_skip_ids)
                ]
            if history["available"] and isinstance(history.get("jobs"), list):
                live_by_id: dict[str, dict[str, Any]] = {}
                for live_row in (*live_rows, *post_live_rows):
                    live_by_id[str(live_row["job_id"])] = live_row
                merged: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                for row in history["jobs"]:
                    jid = str(row["job_id"])
                    merged.append(live_by_id.get(jid) or row)
                    seen_ids.add(jid)
                for jid, live_row in live_by_id.items():
                    if jid not in seen_ids:
                        merged.append(live_row)
                        seen_ids.add(jid)
                merged.sort(
                    key=lambda item: (item.get("created_at") or 0, str(item.get("job_id") or "")),
                    reverse=True,
                )
                history["jobs"] = merged
            if path == "/api/jobs":
                if not history["available"]:
                    self._json_reply(
                        503,
                        {
                            "error": "Historical storage is unavailable",
                            "diagnostics": history["diagnostics"],
                        },
                    )
                elif history["truncated"] or history["diagnostics"]:
                    self._json_reply(
                        409,
                        {
                            "code": "history_incomplete",
                            "error": (
                                "Historical entries were refused or the scan is partial; "
                                "inspect /api/history diagnostics"
                            ),
                            "jobs": history["jobs"],
                            "diagnostics": history["diagnostics"],
                            "truncated": history["truncated"],
                        },
                    )
                else:
                    self._json_reply(200, history["jobs"])
            else:
                self._json_reply(200 if history["available"] else 503, history)
            return

        if len(components) == 4 and components[1:3] == ["api", "jobs"]:
            try:
                job_id = unquote(components[3], errors="strict")
                validate_media_id(job_id)
                live = JOB_MANAGER.get_live_job(job_id)
                if live is not None:
                    self._json_reply(200, live)
                    return
                self._json_reply(200, read_historical_job(JOB_MANAGER._jobs_dir, job_id))
            except HistoryError as exc:
                self._json_reply(exc.status, {"error": str(exc), "code": exc.code})
            except (UnicodeError, ValueError):
                self._json_reply(400, {"error": "Malformed studio identifier encoding"})
            return

        if path == "/api/status":
            in_flight_ids = {
                str(row["job_id"])
                for row in JOB_MANAGER.get_live_jobs()
                if row.get("status") in {"queued", "running"}
            } | JOB_MANAGER.persisting_job_ids()
            history = read_history(JOB_MANAGER._jobs_dir, skip_job_ids=in_flight_ids)
            post_in_flight = (
                in_flight_ids
                | {str(row["job_id"]) for row in JOB_MANAGER.get_live_jobs()}
                | JOB_MANAGER.persisting_job_ids()
            )
            if isinstance(history.get("diagnostics"), list):
                history["diagnostics"] = [
                    d
                    for d in history["diagnostics"]
                    if not (isinstance(d, dict) and d.get("job_id") in post_in_flight)
                ]
            if protected_studio_enabled():
                payload: dict[str, Any] = {
                    "status": "unavailable",
                    "runner_ready": False,
                    "code": "studio_runner_unavailable",
                    "error": (
                        "The protected studio producer worker is not connected; no new job can run."
                    ),
                    "active_job": None,
                    "latest_reel": None,
                }
            else:
                active = JOB_MANAGER.active_job()
                payload = {
                    "status": "running" if active is not None else "ready",
                    "runner_ready": True,
                    "active_job": active,
                    "latest_reel": JOB_MANAGER.latest_completed_reel(),
                }
            payload.update(
                {
                    "historical_job_count": len(history["jobs"])
                    if history["available"] and not history["truncated"]
                    else None,
                    "history_available": history["available"],
                    "history_truncated": history["truncated"],
                    "history_diagnostics": history["diagnostics"],
                    "history_verified": False,
                }
            )
            self._json_reply(200 if history["available"] else 503, payload)
            return

        self._json_reply(404, {"error": "Unknown studio route; filesystem access is refused"})

    def _serve_job_events(self, raw_job_id: str) -> None:
        try:
            job_id = unquote(raw_job_id, errors="strict")
            validate_media_id(job_id)
        except (UnicodeError, ValueError):
            self._json_reply(400, {"error": "Malformed studio identifier encoding"})
            return
        is_live = JOB_MANAGER.is_live_job(job_id)
        hist: dict[str, Any] | None = None
        if not is_live:
            try:
                hist = read_historical_job(JOB_MANAGER._jobs_dir, job_id, include_candidates=False)
            except HistoryError as exc:
                self._json_reply(exc.status, {"error": str(exc), "code": exc.code})
                return

        if not _SSE_STREAM_SLOTS.acquire(blocking=False):
            self._json_reply(429, {"error": "Too many active event streams; close idle tabs"})
            return
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command == "HEAD":
                return

            try:
                if not is_live and hist is not None:
                    frame = (
                        f"id: 1\nevent: {hist['status']}\n"
                        f"data: {json.dumps(hist, ensure_ascii=False, allow_nan=False)}\n\n"
                    ).encode()
                    self.wfile.write(frame)
                    self.wfile.flush()
                    return

                raw_last_id = (self.headers.get("Last-Event-ID") or "").strip()
                cursor = (
                    int(raw_last_id)
                    if raw_last_id.isascii() and raw_last_id.isdecimal() and len(raw_last_id) <= 18
                    else 0
                )
                last_write = time.monotonic()
                while True:
                    events, terminal = JOB_MANAGER.read_events_since(job_id, cursor, timeout=1.0)
                    for item in events:
                        event_json = json.dumps(item["data"], ensure_ascii=False, allow_nan=False)
                        frame = (
                            f"id: {item['seq']}\nevent: {item['event']}\ndata: {event_json}\n\n"
                        ).encode()
                        self.wfile.write(frame)
                        self.wfile.flush()
                        cursor = int(item["seq"])
                        last_write = time.monotonic()
                    if terminal:
                        break
                    if not events and (time.monotonic() - last_write) >= _SSE_KEEPALIVE_INTERVAL_S:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_write = time.monotonic()
            except (ConnectionError, TimeoutError, OSError):
                return
        finally:
            _SSE_STREAM_SLOTS.release()


class ThreadingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, int(exclusive), 1)
        super().server_bind()


def run_web_server(
    port: int = 8080,
    host: str = "127.0.0.1",
    *,
    protected_studio: bool | None = None,
) -> None:
    """Run the HawEdit local web dashboard server."""
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("The local studio requires a supported loopback bind host")
    if protected_studio is not None:
        os.environ[PROTECTED_STUDIO_ENV] = "1" if protected_studio else "0"
    global JOB_MANAGER, UPLOAD_STORE
    if UPLOAD_STORE is None:
        configured = os.environ.get("HAWEDIT_STUDIO_STORAGE_ROOT")
        if configured:
            root = Path(configured)
        elif os.name == "nt":
            local = os.environ.get("LOCALAPPDATA")
            if not local:
                raise StudioStorageError("A real local application-data directory is required")
            root = Path(local) / "HawEditStudio"
        else:
            root = Path.home() / ".hawedit-studio"
        private_root = PrivateDirectory(root)
        uploads = private_root.child("uploads", create=True)
        UPLOAD_STORE = UploadStore(
            uploads.path,
            max_bytes=int(os.environ.get("HAWEDIT_UPLOAD_MAX_BYTES", str(DEFAULT_MAX_BYTES))),
        )
        UPLOAD_STORE.prune_expired_tickets()
        if JOB_MANAGER._jobs_dir == ROOT / "work" / "jobs":
            JOB_MANAGER = JobManager(private_root.child("jobs", create=True).path)
            JOB_MANAGER.prune_asr_cache()
    use_utf8_streams()
    server_address = (host, port)
    with ThreadingTCPServer(server_address, HawEditWebHandler) as httpd:
        print(f"HawEdit Web Dashboard running at http://{host}:{port}/")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server...")


def _parse_web_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the HawEdit local web dashboard server.")
    parser.add_argument("positional_port", nargs="?", type=int)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--protected-studio", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    parsed = _parse_web_args()
    selected_port = parsed.port if parsed.port is not None else (parsed.positional_port or 8080)
    run_web_server(
        selected_port,
        host=parsed.host,
        protected_studio=True if parsed.protected_studio else None,
    )
