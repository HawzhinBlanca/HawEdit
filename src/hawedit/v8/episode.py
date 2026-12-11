"""HawEdit V9 one-command full-episode arc discovery & multi-reel compiler (D-389, D-390).

Combines Stage 0/1 transcript acquisition (explicit ``--transcript`` JSON or WSL OmniASR),
deterministic local acoustic+Kurdish arc discovery (or Gemini Path A discovery), per-reel
``compile_v8_clip(...)`` compilation, complete ``ClientDeliveryPack`` publication, and
episode-level ``episode.v8.json`` + ``client-review.html`` generation with strict fail-stop.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import inspect
import json
import math
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.atomic_fs import write_text_atomic
from hawedit.audio_craft import AudioCraftError, SpeechRescueMode
from hawedit.audio_signals import (
    ProsodyHighlightPeak,
    SentenceAudioMetrics,
    analyze_sentence_audio,
    detect_laughter_and_reaction_spans,
    extract_prosody_highlight_peaks,
)
from hawedit.captions import find_ffmpeg
from hawedit.editorial import EditorialVerificationError, OtioAdapterError
from hawedit.ingest import extract_audio, ingest, probe_duration_ms
from hawedit.normalize import normalize_sorani
from hawedit.render import assert_asset_provenance
from hawedit.sentences import DANGLING_CONJUNCTIONS_CKB, Sentence, segment_sentences
from hawedit.transcripts import NormalizedTranscript, TranscriptStore, Word
from hawedit.v8.asd import ActiveSpeakerError, preflight_asd_onnx
from hawedit.v8.broll import broll_asset_id
from hawedit.v8.color_harmony import VALID_LUT_INTERPS
from hawedit.v8.compiler import (
    CameraPlannerMode,
    CutPickerMode,
    DirectorBackend,
    PlatformProfile,
    ReelQualityError,
    RenderTier,
    SubtitleEngine,
    V8CompileConfig,
    V8CompileError,
    V8CompileResult,
    _resolve_default_asd_onnx,
    _safe_clip_media_id,
    compile_v8_clip,
    load_transcript_words,
    rebase_words_to_clip,
)
from hawedit.v8.delivery_pack import (
    ClientDeliveryPack,
    DeliveryPackError,
    verify_client_pack_complete,
    write_client_delivery_pack,
    write_client_review_html,
)
from hawedit.v8.episode_proxy import (
    EpisodeMediaProxy,
    EpisodeProxyError,
    build_or_load_episode_proxy,
    detect_cuda_gpu_indices,
)
from hawedit.v8.lang_profile import detect_transcript_language, get_language_profile
from hawedit.v8.omni_http_asr import (
    DEFAULT_OMNI_ASR_ENDPOINTS,
    OmniHttpAsrError,
    transcribe_episode_via_omni_http,
)
from hawedit.v8.schema import WordRepair
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    StoryEditorError,
    compile_story_to_assembly_spans,
    compute_block_visual_motion,
    plan_episode_multicut_stories,
    plan_local_block_multicut_stories,
    rank_local_source_spans,
    refine_story_pruning,
    snap_story_bookends_with_llm,
    synthesize_cold_open_span,
    trim_recipe_to_max_duration,
    verify_story_meaning_preservation,
)
from hawedit.v8.tiktok_subs import overlay_band_metadata_path
from hawedit.v8.visual_aware import (
    VisualAwareError,
    VlmBackend,
    preflight_local_video_awareness,
    resolve_vlm_backend,
)

__all__ = [
    "V8EpisodeClipItem",
    "V8EpisodeConfig",
    "V8EpisodeError",
    "V8EpisodeResult",
    "compile_v8_episode",
    "discover_viral_arcs_offline",
]

_DIRECTOR_BACKENDS: Final[frozenset[str]] = frozenset({"gemini", "local-omni", "offline"})
_SUBTITLE_ENGINES: Final[frozenset[str]] = frozenset({"skia", "libass", "hyperframes"})
_CUT_PICKER_MODES: Final[frozenset[str]] = frozenset({"stock", "guarded", "unrestricted"})
_CAMERA_PLANNERS: Final[frozenset[str]] = frozenset({"locked", "semi-markov"})
_PLATFORM_PROFILES: Final[frozenset[str]] = frozenset({"reels", "tiktok", "shorts", "generic"})
_ASR_BACKENDS: Final[frozenset[str]] = frozenset(
    {"auto", "omni-wsl", "omni-http", "faster-whisper"}
)
AsrBackendChoice = Literal["auto", "omni-wsl", "omni-http", "faster-whisper"]
_HEX_COLOR_RE: Final[re.Pattern[str]] = re.compile(r"^#[0-9A-Fa-f]{6}$")
_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9\u0660-\u0669\u06F0-\u06F9]+")
_PUNCT_STRIP: Final[str] = ".,،!؟?؛;:\"'«»()[]{}-—–…"

# Kurdish Sorani hook-opening & narrative heuristics for deterministic offline discovery.
_QUESTION_WORDS_CKB: Final[frozenset[str]] = frozenset(
    {"ئایا", "بۆچی", "چۆن", "کێ", "چی", "کەی", "لەکوێ", "چەند", "کام", "کێشە", "چییە"}
)
_CONTRAST_HOOK_MARKERS_CKB: Final[tuple[str, ...]] = (
    "لە ڕاستیدا",
    "ڕاستییەکەی",
    "بە پێچەوانەوە",
    "بەڵام لە ڕاستیدا",
    "خەڵک وا دەزانێت",
    "هەڵەیە",
    "نەخێر",
    "سەیرە",
    "نهێنی",
    "گرنگترین",
    "سەرسوڕهێنەر",
    "مەترسی",
    "دەرکەوت",
    "بەڕاستی",
    "یەکەم جار",
    "هەرگیز",
)
_NUMBER_WORDS_CKB: Final[frozenset[str]] = frozenset(
    {
        "سەد",
        "هەزار",
        "ملیۆن",
        "ملیار",
        "پەنجا",
        "بیست",
        "سی",
        "چل",
        "دە",
        "سێ",
        "پێنج",
        "حەوت",
        "نەوەد",
        "لەسەدا",
        "دۆلار",
        "ساڵ",
    }
)
_PAYOFF_MARKERS_CKB: Final[tuple[str, ...]] = (
    "کەواتە",
    "بۆیە",
    "لە ئەنجامدا",
    "ئەنجامەکەی",
    "ئەنجام",
    "دەرکەوت",
    "ڕاستییەکەی",
    "واتە",
    "گرنگە",
    "تەواو",
    "دەبێت",
)
# Dependent pronouns & continuation words that make weak cold starts without prior context.
_UNRESOLVED_OPENERS_CKB: Final[frozenset[str]] = frozenset(
    {
        "ئەوە",
        "ئەمە",
        "ئەوانە",
        "ئەویش",
        "ئەمانە",
        "لەبەرئەوە",
        "لەبەرئەوەی",
        "بۆیە",
        "کەواتە",
        "چونکە",
        "چونكە",
        "وە",
        "یان",
        "کە",
        "كە",
        "هەروەها",
        "ئینجا",
        "دواتر",
        "پاشان",
        "بەڵێ",
        "ئا",
        "ئێ",
        "هم",
        "جا",
    }
)


HAWEDIT_ENGINE_VERSION: Final[str] = "V13"
_REAL_COMPILE_V8_CLIP = compile_v8_clip


class V8EpisodeError(V8CompileError):
    """Raised on any strict fail-stop violation during V8/V9 episode discovery or batch compile."""


@dataclass(frozen=True, slots=True)
class V8EpisodeConfig:
    """Explicit configuration for full-episode V8/V9 multi-reel production."""

    director: DirectorBackend = "offline"
    sub_engine: SubtitleEngine = "skia"
    max_clips: int = 3
    min_duration_ms: int = 38_000
    max_duration_ms: int = 65_000
    min_separation_ms: int = 30_000
    condense: bool = False
    cold_open: bool = False
    fps: float = 25.0
    encoder: str = "h264_nvenc"
    cinema_grade: bool = True
    enable_critique: bool = True
    enable_asd: bool = True
    enable_grill: bool = True
    silence_threshold_ms: int = 650
    silence_target_gap_ms: int = 190
    excise_fillers: bool = True
    progress_bar: bool = False
    show_hook_banner: bool = False
    show_cards: bool = False
    keep_overlay: bool = False
    keep_clean_base: bool = False
    enable_audio_proofread: bool | None = None
    style_preset: str = "viral_gold"
    brand_accent_hex: str | None = None
    speaker_name_ckb: str | None = None
    speaker_role_ckb: str | None = None
    end_card_title_ckb: str | None = None
    end_card_subtitle_ckb: str | None = None
    end_card_handle: str | None = None
    director_model: str | None = None
    fast_model: str | None = None
    omni_url: str | None = None
    local_modality: str | None = None
    asd_onnx_path: Path | None = None
    fonts_dir: Path | None = None
    ffmpeg: Path | None = None
    omni_asr_runtime: str = "auto"
    wsl_distro: str | None = None
    story_mode: Literal["auto", "semantic-multicut", "legacy"] = "auto"
    subtitle_languages: tuple[str, ...] = ()
    dub_languages: tuple[str, ...] = ()
    translation_model: str | None = None
    transcript_corrections: tuple[WordRepair, ...] = ()
    allow_web_stock: bool = False
    enable_broll: bool = True
    broll_dir: Path | None = None
    enable_banter_split: bool = True
    music_mood: Literal["none", "curious", "cinematic", "energetic"] = "none"
    music_stem_path: Path | None = None
    music_stem_dir: Path | None = None
    seamless_audio_splice: bool = True
    render_tier: RenderTier = "master"
    overgenerate_candidates: bool = True
    enable_local_vlm: bool = True
    vlm_backend: VlmBackend | None = None
    enable_mirage_qa: bool = False
    max_broll_items: int = 4
    measure_vmaf: bool = False
    asr_urls: tuple[str, ...] = ()
    align_urls: tuple[str, ...] = ()
    asr_backend: AsrBackendChoice = "auto"
    asr_model: str | None = None
    calibration_profile: Path | None = None
    confidential: bool = False
    graphic_det_onnx: Path | None = None
    graphic_det_sha256: str | None = None
    pose_onnx: Path | None = None
    pose_onnx_sha256: str | None = None
    cut_picker_mode: CutPickerMode = "stock"
    camera_planner: CameraPlannerMode = "locked"
    export_otio: bool = False
    platform_profile: PlatformProfile = "reels"
    language: str = "ckb"
    defer_split_during_hook: bool = True
    speech_rescue: SpeechRescueMode = "auto"
    gtcrn_onnx_path: Path | None = None
    hwdecode: Literal["auto", "cuda", "off"] = "auto"
    lut_path: Path | None = None
    lut_interp: str = "tetrahedral"
    auto_match_broll_lut: bool = True
    crop_skia_overlay_band: bool = True
    local_broll_dir: Path | None = None
    pipeline_workers: int = 3
    _pipeline_workers_explicit: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.language not in ("ckb", "en", "ar", "auto"):
            raise V8EpisodeError(f"Unsupported language: {self.language!r}")
        if self.asr_backend not in _ASR_BACKENDS:
            raise V8EpisodeError(f"Unsupported asr_backend: {self.asr_backend!r}")
        if self.asr_model is not None and (
            not isinstance(self.asr_model, str) or not self.asr_model.strip()
        ):
            raise V8EpisodeError(f"asr_model must be a non-empty string, got {self.asr_model!r}")
        if self.asr_backend == "faster-whisper" and self.language == "ckb":
            raise V8EpisodeError(
                "asr_backend='faster-whisper' is only supported for non-Kurdish languages "
                "(BLUEPRINT §7 excludes Whisper for ckb)"
            )
        if self.speech_rescue not in ("off", "auto", "wpe", "gtcrn"):
            raise V8EpisodeError(f"Unsupported speech_rescue: {self.speech_rescue!r}")
        if self.speech_rescue == "gtcrn" and (
            self.gtcrn_onnx_path is None or not self.gtcrn_onnx_path.is_file()
        ):
            raise V8EpisodeError(
                f"speech_rescue='gtcrn' requires existing gtcrn_onnx_path, "
                f"got {self.gtcrn_onnx_path!r}"
            )
        if self.hwdecode not in ("auto", "cuda", "off"):
            raise V8EpisodeError(f"Unsupported hwdecode: {self.hwdecode!r}")
        if self.lut_path is not None and not self.lut_path.is_file():
            raise V8EpisodeError(f"Brand LUT file not found: {self.lut_path}")
        if self.lut_interp not in VALID_LUT_INTERPS:
            raise V8EpisodeError(f"Unsupported lut_interp: {self.lut_interp!r}")
        if self.broll_dir is not None and not self.broll_dir.is_dir():
            raise V8EpisodeError(f"B-roll directory not found: {self.broll_dir}")
        if self.local_broll_dir is not None and not self.local_broll_dir.is_dir():
            raise V8EpisodeError(f"Local B-roll directory not found: {self.local_broll_dir}")
        if type(self.pipeline_workers) is not int or self.pipeline_workers < 1:
            raise V8EpisodeError(
                f"pipeline_workers must be an int >= 1, got {self.pipeline_workers!r}"
            )
        if self.director not in _DIRECTOR_BACKENDS:
            raise V8EpisodeError(f"Unsupported director backend: {self.director!r}")
        if self.sub_engine not in _SUBTITLE_ENGINES:
            raise V8EpisodeError(f"Unsupported sub_engine: {self.sub_engine!r}")
        if self.cut_picker_mode not in _CUT_PICKER_MODES:
            raise V8EpisodeError(f"Unsupported cut_picker_mode: {self.cut_picker_mode!r}")
        if self.camera_planner not in _CAMERA_PLANNERS:
            raise V8EpisodeError(f"Unsupported camera_planner: {self.camera_planner!r}")
        if type(self.export_otio) is not bool:
            raise V8EpisodeError(f"export_otio must be bool, got {self.export_otio!r}")
        if self.vlm_backend is not None and self.vlm_backend not in (
            "auto",
            "cuda-4b",
            "cactus-mirage",
            "off",
        ):
            raise V8EpisodeError(f"Unsupported vlm_backend: {self.vlm_backend!r}")
        if self.max_broll_items < 0:
            raise V8EpisodeError(f"max_broll_items must be >= 0, got {self.max_broll_items!r}")
        if self.platform_profile not in _PLATFORM_PROFILES:
            raise V8EpisodeError(f"Unsupported platform_profile: {self.platform_profile!r}")
        if self.render_tier not in ("draft", "master"):
            raise V8EpisodeError(f"Unsupported render_tier: {self.render_tier!r}")
        if isinstance(self.max_clips, bool) or self.max_clips < 1:
            raise V8EpisodeError(f"max_clips must be >= 1, got {self.max_clips!r}")
        if self.min_duration_ms <= 0 or self.max_duration_ms < self.min_duration_ms:
            raise V8EpisodeError(
                f"Invalid duration bounds [{self.min_duration_ms}, {self.max_duration_ms}] ms"
            )
        if self.min_separation_ms < 0:
            raise V8EpisodeError(f"min_separation_ms must be >= 0, got {self.min_separation_ms!r}")
        if not math.isfinite(self.fps) or self.fps <= 0.0:
            raise V8EpisodeError(f"fps must be positive finite, got {self.fps!r}")
        if not self.encoder.strip():
            raise V8EpisodeError("encoder must be non-empty")
        if self.silence_threshold_ms < 0 or self.silence_target_gap_ms < 0:
            raise V8EpisodeError("silence thresholds must be non-negative")
        if not self.style_preset.strip():
            raise V8EpisodeError("style_preset must be non-empty")
        if self.fast_model is not None and (
            not isinstance(self.fast_model, str) or not self.fast_model.strip()
        ):
            raise V8EpisodeError("fast_model must be a non-empty string or None")
        if (
            self.brand_accent_hex is not None
            and _HEX_COLOR_RE.fullmatch(self.brand_accent_hex) is None
        ):
            raise V8EpisodeError(
                f"brand_accent_hex must be #RRGGBB hex, got {self.brand_accent_hex!r}"
            )
        if self.align_urls and len(self.align_urls) != len(self.asr_urls):
            raise V8EpisodeError(
                f"align_urls count ({len(self.align_urls)}) must match asr_urls "
                f"({len(self.asr_urls)})"
            )
        if self.music_stem_path is not None and not self.music_stem_path.is_file():
            raise V8EpisodeError(f"Custom music stem WAV not found: {self.music_stem_path}")
        if self.music_stem_dir is not None and not self.music_stem_dir.is_dir():
            raise V8EpisodeError(f"Custom music stem directory not found: {self.music_stem_dir}")
        audio_capable = self.director == "gemini" or (
            self.director == "local-omni" and self.local_modality == "omni"
        )
        if self.enable_audio_proofread is None:
            object.__setattr__(self, "enable_audio_proofread", audio_capable)
        elif self.enable_audio_proofread and not audio_capable:
            raise V8EpisodeError(
                "--audio-proofread requires an audio-capable backend "
                "(--director gemini or --director local-omni --local-modality omni)"
            )
        if self.calibration_profile is not None:
            if self.story_mode != "semantic-multicut" or self.director != "local-omni":
                raise V8EpisodeError(
                    "calibration_profile is only supported with "
                    "story_mode='semantic-multicut' and director='local-omni' "
                    f"(got story_mode={self.story_mode!r}, director={self.director!r})"
                )
            from hawedit.v8.retention_loop import RetentionCalibrationProfile, RetentionLoopError

            try:
                RetentionCalibrationProfile.load(self.calibration_profile)
            except RetentionLoopError as exc:
                raise V8EpisodeError(f"Invalid retention calibration profile: {exc}") from exc
        if self.graphic_det_sha256 is not None and self.graphic_det_onnx is None:
            raise V8EpisodeError("graphic_det_sha256 requires graphic_det_onnx to be set")
        if self.pose_onnx_sha256 is not None and self.pose_onnx is None:
            raise V8EpisodeError("pose_onnx_sha256 requires pose_onnx to be set")
        if self.graphic_det_onnx is not None or self.pose_onnx is not None:
            from hawedit.visual_saliency import VisualSaliencyError, verify_onnx_model_file

            try:
                if self.graphic_det_onnx is not None:
                    verify_onnx_model_file(
                        self.graphic_det_onnx, expected_sha256=self.graphic_det_sha256
                    )
                if self.pose_onnx is not None:
                    verify_onnx_model_file(self.pose_onnx, expected_sha256=self.pose_onnx_sha256)
            except (VisualSaliencyError, ValueError, TypeError) as exc:
                raise V8EpisodeError(f"Visual saliency ONNX preflight failed: {exc}") from exc
        if self.confidential:
            from hawedit.http_transport import validate_local_endpoint_url
            from hawedit.v8.director import DEFAULT_OMNI_URL, OMNI_URL_ENV

            if self.director == "gemini":
                raise V8EpisodeError(
                    "V8 confidential mode refuses non-ZDR Gemini Developer API director; "
                    "use director='offline' or loopback 'local-omni'"
                )
            if self.allow_web_stock:
                raise V8EpisodeError(
                    "V8 confidential mode refuses external web stock B-roll egress "
                    "(allow_web_stock=True)"
                )
            eff_omni = (
                self.omni_url.strip()
                if self.omni_url is not None and self.omni_url.strip()
                else (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
            )
            if (
                self.director == "local-omni"
                or bool(self.subtitle_languages)
                or bool(self.dub_languages)
                or (self.omni_url is not None and self.omni_url.strip())
            ):
                try:
                    validated_omni = validate_local_endpoint_url(
                        eff_omni, label="V8EpisodeConfig.omni_url", require_loopback=True
                    )
                except ValueError as exc:
                    raise V8EpisodeError(str(exc)) from exc
                object.__setattr__(self, "omni_url", validated_omni)
            for raw_url in (*self.asr_urls, *self.align_urls):
                for part in raw_url.split("|"):
                    tok = part.strip()
                    if tok:
                        try:
                            validate_local_endpoint_url(
                                tok, label="V8EpisodeConfig.asr_url", require_loopback=True
                            )
                        except ValueError as exc:
                            raise V8EpisodeError(str(exc)) from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "director": self.director,
            "sub_engine": self.sub_engine,
            "max_clips": self.max_clips,
            "min_duration_ms": self.min_duration_ms,
            "max_duration_ms": self.max_duration_ms,
            "min_separation_ms": self.min_separation_ms,
            "condense": self.condense,
            "cold_open": self.cold_open,
            "fps": self.fps,
            "encoder": self.encoder,
            "cinema_grade": self.cinema_grade,
            "enable_critique": self.enable_critique,
            "enable_asd": self.enable_asd,
            "enable_grill": self.enable_grill,
            "silence_threshold_ms": self.silence_threshold_ms,
            "silence_target_gap_ms": self.silence_target_gap_ms,
            "excise_fillers": self.excise_fillers,
            "progress_bar": self.progress_bar,
            "show_hook_banner": self.show_hook_banner,
            "show_cards": self.show_cards,
            "keep_overlay": self.keep_overlay,
            "keep_clean_base": self.keep_clean_base,
            "enable_audio_proofread": self.enable_audio_proofread,
            "style_preset": self.style_preset,
            "brand_accent_hex": self.brand_accent_hex,
            "speaker_name_ckb": self.speaker_name_ckb,
            "speaker_role_ckb": self.speaker_role_ckb,
            "subtitle_languages": self.subtitle_languages,
            "dub_languages": self.dub_languages,
            "allow_web_stock": self.allow_web_stock,
            "transcript_corrections": [r.to_dict() for r in self.transcript_corrections],
            "end_card_title_ckb": self.end_card_title_ckb,
            "end_card_handle": self.end_card_handle,
            "director_model": self.director_model,
            "fast_model": self.fast_model,
            "omni_url": self.omni_url,
            "music_mood": self.music_mood,
            "music_stem_path": str(self.music_stem_path) if self.music_stem_path else None,
            "enable_local_vlm": self.enable_local_vlm,
            "vlm_backend": self.vlm_backend,
            "enable_mirage_qa": self.enable_mirage_qa,
            "max_broll_items": self.max_broll_items,
            "measure_vmaf": self.measure_vmaf,
            "asr_urls": list(self.asr_urls),
            "align_urls": list(self.align_urls),
            "asr_backend": self.asr_backend,
            "asr_model": self.asr_model,
            "calibration_profile": (
                str(self.calibration_profile) if self.calibration_profile else None
            ),
            "confidential": self.confidential,
            "graphic_det_onnx": str(self.graphic_det_onnx) if self.graphic_det_onnx else None,
            "pose_onnx": str(self.pose_onnx) if self.pose_onnx else None,
            "cut_picker_mode": self.cut_picker_mode,
            "camera_planner": self.camera_planner,
            "export_otio": self.export_otio,
            "platform_profile": self.platform_profile,
            "language": self.language,
            "defer_split_during_hook": self.defer_split_during_hook,
            "speech_rescue": self.speech_rescue,
            "hwdecode": self.hwdecode,
            "lut_path": str(self.lut_path) if self.lut_path else None,
            "lut_interp": self.lut_interp,
            "auto_match_broll_lut": self.auto_match_broll_lut,
            "crop_skia_overlay_band": self.crop_skia_overlay_band,
            "local_broll_dir": str(self.local_broll_dir) if self.local_broll_dir else None,
            "pipeline_workers": self.pipeline_workers,
        }


def _correct_source_words(words: Sequence[Word], repairs: Sequence[WordRepair]) -> tuple[Word, ...]:
    corrected = list(words)
    seen: set[int] = set()
    for repair in repairs:
        idx = repair.word_index
        if idx in seen or idx >= len(words) or words[idx].w != repair.original:
            raise V8EpisodeError(
                f"Source word {idx} has changed or appears twice. Review the transcript again."
            )
        seen.add(idx)
        corrected[idx] = dataclasses.replace(words[idx], w=repair.repaired)
    return tuple(corrected)


def _quote_source_spans(
    words: Sequence[Word],
    spans: Sequence[tuple[int, int]],
    originals: Sequence[Word],
) -> tuple[dict[str, Any], ...]:
    excerpts = []
    for start, end in spans:
        indexed = [
            (i, w) for i, w in enumerate(words) if start <= (w.start_ms + w.end_ms) // 2 < end
        ]
        if indexed:
            excerpts.append(
                {
                    "in_ms": start,
                    "out_ms": end,
                    "first_word": indexed[0][0],
                    "last_word": indexed[-1][0],
                    "quote": " ".join(w.w for _, w in indexed),
                    "words": [{"index": i, "original": originals[i].w} for i, _ in indexed],
                }
            )
    return tuple(excerpts)


_GRILL_RESEARCH_FIELDS: Final[tuple[str, ...]] = (
    "lra_lu",
    "max_seam_click_db",
    "crop_jitter_px_rms",
    "eye_line_y_ratio",
    "subtitle_p95_cps",
    "subtitle_max_cps",
    "vmaf_score",
)


def _json_safe_metric(raw: Any) -> Any:
    if hasattr(raw, "to_dict") and callable(raw.to_dict):
        return raw.to_dict()
    if dataclasses.is_dataclass(raw) and not isinstance(raw, type):
        return dataclasses.asdict(raw)
    if isinstance(raw, Mapping):
        return {str(k): _json_safe_metric(v) for k, v in raw.items()}
    if isinstance(raw, tuple | list):
        return [_json_safe_metric(item) for item in raw]
    return raw


def _extract_research_metrics(
    compile_res: V8CompileResult,
    *,
    verified_recipe: Any = None,
) -> dict[str, Any]:
    """Extract post-render grill, repair, and rubric telemetry safely across schema versions."""
    metrics: dict[str, Any] = {}
    grill = compile_res.grill_report
    if grill is not None:
        for field_name in _GRILL_RESEARCH_FIELDS:
            val = getattr(grill, field_name, None)
            if val is not None:
                metrics[field_name] = val
    word_repairs = getattr(compile_res.script, "word_repairs", ())
    metrics["word_repairs_count"] = len(word_repairs)
    rubric = getattr(verified_recipe, "retention_rubric", ()) if verified_recipe is not None else ()
    if rubric:
        metrics["retention_rubric"] = _json_safe_metric(rubric)
    cal_feats = (
        getattr(verified_recipe, "calibration_features", ()) if verified_recipe is not None else ()
    )
    if cal_feats:
        metrics["calibration_features"] = _json_safe_metric(cal_feats)
    return metrics


@dataclass(frozen=True, slots=True)
class V8EpisodeClipItem:
    """One compiled reel & verified client delivery pack within an episode batch."""

    rank: int
    clip_id: str
    sentence_indices: tuple[int, ...]
    clip_in_ms: int
    clip_out_ms: int
    discovery_score: float
    discovery_reason: str
    compile_result: V8CompileResult
    delivery_pack: ClientDeliveryPack
    wall_time_s: float
    source_quotes: tuple[dict[str, Any], ...] = ()
    editorial_reason: str = ""
    research_metrics: dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def grill_passed(self) -> bool | None:
        return self.delivery_pack.grill_passed

    @property
    def grill_summary(self) -> str:
        return self.delivery_pack.grill_summary

    @property
    def hook_title_ckb(self) -> str:
        return self.delivery_pack.hook_title_ckb

    @property
    def duration_s(self) -> float:
        return round(self.delivery_pack.duration_ms / 1000.0, 3)

    @property
    def face_share(self) -> float:
        return self.delivery_pack.face_share

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rank": self.rank,
            "clip_id": self.clip_id,
            "sentence_indices": list(self.sentence_indices),
            "clip_in_ms": self.clip_in_ms,
            "clip_out_ms": self.clip_out_ms,
            "discovery_score": self.discovery_score,
            "discovery_reason": self.discovery_reason,
            "source_quotes": list(self.source_quotes),
            "editorial_reason": self.editorial_reason,
            "grill_passed": self.grill_passed,
            "grill_summary": self.grill_summary,
            "hook_title_ckb": self.hook_title_ckb,
            "duration_s": self.duration_s,
            "face_share": self.face_share,
            "wall_time_s": round(self.wall_time_s, 3),
            "editorial_plan_path": (
                str(self.delivery_pack.editorial_plan_path)
                if self.delivery_pack.editorial_plan_path
                else (
                    str(self.compile_result.editorial_plan_path)
                    if getattr(self.compile_result, "editorial_plan_path", None)
                    else None
                )
            ),
            "camera_plan_path": (
                str(self.delivery_pack.camera_plan_path)
                if self.delivery_pack.camera_plan_path
                else (
                    str(self.compile_result.camera_plan_path)
                    if getattr(self.compile_result, "camera_plan_path", None)
                    else None
                )
            ),
            "platform_profile": self.delivery_pack.platform_profile,
            "delivery_pack": self.delivery_pack.to_dict(),
        }
        if self.research_metrics:
            out["research_metrics"] = dict(self.research_metrics)
        return out


@dataclass(frozen=True, slots=True)
class V8EpisodeResult:
    """Immutable audit manifest of a full-episode multi-reel production run."""

    media_id: str
    source_mp4: Path
    out_dir: Path
    transcript_path: Path | None
    director: DirectorBackend
    clips: tuple[V8EpisodeClipItem, ...]
    episode_json_path: Path
    review_html_path: Path
    total_wall_s: float
    all_grills_passed: bool
    quarantined: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "media_id": self.media_id,
            "source_mp4": str(self.source_mp4),
            "out_dir": str(self.out_dir),
            "transcript_path": str(self.transcript_path) if self.transcript_path else None,
            "director": self.director,
            "clip_count": len(self.clips),
            "quarantined_count": len(self.quarantined),
            "all_grills_passed": self.all_grills_passed,
            "total_wall_s": round(self.total_wall_s, 3),
            "episode_json_path": str(self.episode_json_path),
            "review_html_path": str(self.review_html_path),
            "clips": [c.to_dict() for c in self.clips],
            "quarantined": list(self.quarantined),
        }


def _clean_token(token: str) -> str:
    return token.strip().strip(_PUNCT_STRIP)


_OFFLINE_DANGLING_TAILS_CKB: Final[frozenset[str]] = DANGLING_CONJUNCTIONS_CKB | frozenset(
    {
        "ئەڵێ",
        "دەڵێ",
        "ئەڵێت",
        "دەڵێت",
        "ئەڵێم",
        "دەڵێم",
        "ئەڵێن",
        "دەڵێن",
        "وتم",
        "وتی",
        "وتیان",
        "گوتی",
        "ئەیوت",
        "بڵێ",
        "بەشی",
        "جۆری",
        "شێوەی",
        "بابەتی",
        "ئاستی",
        "هەموو",
        "زۆر",
        "کەمێک",
        "تەنانەت",
        "خۆم",
        "جاری",
        "هەندێ",
        "هەندێک",
        "بەو",
        "لەو",
        "بەم",
        "لەم",
    }
)
_OFFLINE_DANGLING_PAIRS_CKB: Final[frozenset[str]] = frozenset(
    {
        "لەبەر ئەوەی",
        "لەبەر ئەوە",
        "هەر بۆیە",
        "جاری وایە",
        "بۆ نموونە",
        "هەندێ جار",
        "هەندێک جار",
        "تۆ سەیرکە",
        "من شەخسەن",
    }
)


_BE_COMPLETE_PREVS_CKB: Final[frozenset[str]] = frozenset(
    {"چی", "چۆن", "باش", "خۆش", "ساڵ", "کێ", "کوێ", "چەند", "بۆچی", "تەواو", "ڕاست"}
)


def _ends_with_dangling(sentence: Sentence) -> bool:
    if not sentence.words:
        return True
    last = _clean_token(sentence.words[-1].w)
    if last in _OFFLINE_DANGLING_TAILS_CKB:
        return True
    if last == "بێ":
        prev_be = _clean_token(sentence.words[-2].w) if len(sentence.words) >= 2 else ""
        if prev_be not in _BE_COMPLETE_PREVS_CKB:
            return True
    if len(sentence.words) >= 2:
        prev = _clean_token(sentence.words[-2].w)
        if prev in {"ئەڵێ", "دەڵێ", "ئەڵێت", "دەڵێت", "وتی", "وتم", "گوتی"}:
            return True
        pair = f"{prev} {last}"
        if pair in _OFFLINE_DANGLING_PAIRS_CKB:
            return True
    return False


def _subsegment_long_utterances(
    sentences: Sequence[Sentence],
    *,
    max_clause_ms: int = 28_000,
    min_clause_ms: int = 6_000,
    min_pause_ms: int = 220,
) -> tuple[Sentence, ...]:
    """Recursively split giant unpunctuated run-on ASR utterances at breath pauses.

    Fast-speaking unpunctuated Kurdish podcasts often run 75-250 s without a >= 600 ms
    pause; splitting only utterances > ``max_clause_ms`` at their longest non-dangling
    interior pause >= ``min_pause_ms`` unlocks full-episode viral arc discovery and
    meaningful ``--condense`` story cuts without touching normal-length sentences.
    """
    out: list[Sentence] = []

    def _split_one(sent: Sentence) -> None:
        words = sent.words
        dur_ms = sent.end_ms - sent.start_ms
        if len(words) < 8 or dur_ms <= max_clause_ms:
            out.append(sent)
            return

        best_idx = -1
        best_gap = -1
        for i in range(len(words) - 1):
            gap = words[i + 1].start_ms - words[i].end_ms
            if gap < min_pause_ms:
                continue
            left_dur = words[i].end_ms - words[0].start_ms
            right_dur = words[-1].end_ms - words[i + 1].start_ms
            if left_dur < min_clause_ms or right_dur < min_clause_ms:
                continue
            if _clean_token(words[i].w) in DANGLING_CONJUNCTIONS_CKB:
                continue
            if gap > best_gap:
                best_gap = gap
                best_idx = i

        if best_idx < 0:
            out.append(sent)
            return

        _split_one(Sentence(words=words[: best_idx + 1], complete=True))
        _split_one(Sentence(words=words[best_idx + 1 :], complete=sent.complete))

    for sentence in sentences:
        _split_one(sentence)
    return tuple(out)


def _score_span_heuristics(
    sentences: Sequence[Sentence],
    metrics: Sequence[SentenceAudioMetrics],
    start_idx: int,
    end_idx: int,
    *,
    min_duration_ms: int,
    max_duration_ms: int,
) -> tuple[float, str]:
    span_sents = sentences[start_idx : end_idx + 1]
    span_metrics = metrics[start_idx : end_idx + 1]
    span_ms = span_sents[-1].end_ms - span_sents[0].start_ms
    span_s = max(1.0, span_ms / 1000.0)

    # 1. Real Stage 0 WAV acoustic energy, variance, and vocal bursts.
    n = len(span_metrics)
    mean_excite = sum(m.excitement_score for m in span_metrics) / n
    peak_excite = max(m.excitement_score for m in span_metrics)
    total_bursts = sum(m.peak_burst_count for m in span_metrics)
    burst_density = min(1.0, total_bursts / max(2.5, span_s / 8.0))
    if n >= 2:
        mean_z = sum(m.rms_z for m in span_metrics) / n
        var_z = sum((m.rms_z - mean_z) ** 2 for m in span_metrics) / n
        energy_variance = min(1.0, math.sqrt(var_z) / 1.4)
    else:
        energy_variance = min(0.55, 0.55 * burst_density)

    acoustic_score = (
        0.30 * mean_excite + 0.16 * energy_variance + 0.14 * burst_density + 0.10 * peak_excite
    )

    # 2. Kurdish hook-opening & narrative completeness heuristics.
    opening = span_sents[0]
    opening_text = opening.text.strip()
    opening_tokens = [_clean_token(w.w) for w in opening.words[:8] if _clean_token(w.w)]
    first_tok = opening_tokens[0] if opening_tokens else ""
    first_two = " ".join(opening_tokens[:2])

    tags: list[str] = []
    hook_bonus = 0.0

    is_question = (
        "؟" in opening_text
        or "?" in opening_text
        or any(tok in _QUESTION_WORDS_CKB for tok in opening_tokens[:6])
    )
    if is_question:
        hook_bonus += 0.18
        tags.append("question-hook")

    opening_window = " ".join(opening_tokens)
    has_contrast = any(m in opening_window for m in _CONTRAST_HOOK_MARKERS_CKB)
    if has_contrast:
        hook_bonus += 0.14
        tags.append("contrast-hook")

    span_text = " ".join(s.text for s in span_sents)
    has_numbers = bool(_DIGIT_RE.search(span_text)) or any(
        _clean_token(w.w) in _NUMBER_WORDS_CKB for s in span_sents for w in s.words
    )
    if has_numbers:
        hook_bonus += 0.10
        tags.append("concrete-numbers")

    if span_metrics[0].pause_before_ms >= 600:
        hook_bonus += 0.06
        tags.append("topic-reset")

    second_half_start = max(0, n // 2)
    second_half_text = " ".join(s.text for s in span_sents[second_half_start:])
    if any(p in second_half_text for p in _PAYOFF_MARKERS_CKB):
        hook_bonus += 0.07
        tags.append("payoff-arc")

    # Penalize podcast-meta small-talk openers (e.g. 'پێش پۆدکاستەکەش پرسیارم لێکردی').
    if any(
        meta in opening_window
        for meta in ("پێش پۆدکاست", "ئەڵقەکانی پێشوو", "بۆ من ئەم پۆدکاست", "بۆ من ئەم پۆست")
    ):
        hook_bonus -= 0.28
        tags.append("meta-intro-opener")

    # Extra bonus for spoken percentages ('سەتا 15', 'سەتا هەشتای', '80%') inside the story body.
    body_tokens = [_clean_token(w.w) for s in span_sents for w in s.words]
    if any(t in ("سەتا", "سەدا", "لەسەدا", "لەسەتا") or t.endswith("%") for t in body_tokens[:-2]):
        hook_bonus += 0.14
        tags.append("stat-rich")

    # Penalize unresolved pronouns or continuation conjunctions at clip start.
    if (
        first_tok in _UNRESOLVED_OPENERS_CKB
        or first_tok in {"هەرچیەک", "هەرچییەک", "بکە", "خۆ"}
        or first_two in ("لەبەر ئەوە", "لەبەر ئەوەی")
    ):
        hook_bonus -= 0.24
        tags.append("unresolved-opener")
    elif first_tok == "بەڵام" and not has_contrast:
        hook_bonus -= 0.08
        tags.append("mid-argument-opener")

    # 3. Duration sweet-spot shaping (~45 s viral target) & healthy speech density.
    target_ms = min(max_duration_ms, max(min_duration_ms, 45_000))
    half_win = max(15_000.0, (max_duration_ms - min_duration_ms) / 2.0)
    dur_bonus = 0.08 * max(0.0, 1.0 - abs(span_ms - target_ms) / half_win)

    total_words = sum(len(s.words) for s in span_sents)
    wps = total_words / span_s
    if 1.8 <= wps <= 4.5:
        pace_bonus = 0.05
    elif wps < 1.0:
        pace_bonus = -0.15
    else:
        pace_bonus = 0.0

    total = round(max(0.0, acoustic_score + hook_bonus + dur_bonus + pace_bonus), 4)
    tag_str = "+".join(tags) if tags else "clean-opener"
    reason = (
        f"acoustic={acoustic_score:.2f} (excite={mean_excite:.2f}, var={energy_variance:.2f}, "
        f"bursts={total_bursts}), hook={tag_str}, {span_s:.1f}s, s{start_idx}..s{end_idx}"
    )
    return total, reason


def discover_viral_arcs_offline(
    sentences: Sequence[Sentence],
    audio_wav_path: Path,
    *,
    max_clips: int = 3,
    min_duration_ms: int = 28_000,
    max_duration_ms: int = 68_000,
    min_separation_ms: int = 30_000,
    language: str = "ckb",
    condense_target_max_ms: int | None = None,
) -> tuple[tuple[tuple[int, ...], float, str], ...]:
    """Deterministically discover top non-overlapping complete-sentence viral arcs locally.

    Scores contiguous complete-sentence spans ``[i..j]`` inside
    ``[min_duration_ms, max_duration_ms]`` using real Stage 0 WAV acoustic energy variance &
    bursts (``hawedit.audio_signals.analyze_sentence_audio``) plus Kurdish hook-opening
    heuristics, then applies greedy non-maximum suppression with ``>= min_separation_ms``
    separation between selected clips.
    """
    if not sentences:
        raise V8EpisodeError("Cannot discover viral arcs from empty sentences sequence")
    if not audio_wav_path.is_file() or audio_wav_path.stat().st_size == 0:
        raise V8EpisodeError(f"Stage 0 audio WAV missing or empty: {audio_wav_path}")
    if isinstance(max_clips, bool) or max_clips < 1:
        raise V8EpisodeError(f"max_clips must be >= 1, got {max_clips!r}")
    if min_duration_ms <= 0 or max_duration_ms < min_duration_ms:
        raise V8EpisodeError(f"Invalid duration range [{min_duration_ms}, {max_duration_ms}] ms")
    if min_separation_ms < 0:
        raise V8EpisodeError(f"min_separation_ms must be >= 0, got {min_separation_ms!r}")

    try:
        metrics = analyze_sentence_audio(audio_wav_path, sentences)
    except (OSError, ValueError) as exc:
        raise V8EpisodeError(f"Stage 0 WAV acoustic analysis failed: {exc}") from exc

    from hawedit.story_context_graph import (
        StoryContextGraph,
        StoryContextGraphError,
        StorySentenceNode,
        verify_context_closure,
    )

    n = len(sentences)
    ctx_nodes: list[StorySentenceNode] = []
    valid_ctx_ids: set[str] = set()
    for idx_s, sent in enumerate(sentences):
        sent_txt = " ".join(w.w for w in sent.words).strip()
        if not sent_txt or not sent.words:
            continue
        s_ms = max(0, int(sent.start_ms))
        e_ms = max(s_ms + 1, int(sent.end_ms))
        nid = f"s_{idx_s}"
        ctx_nodes.append(
            StorySentenceNode(
                node_id=nid,
                episode_id="ep0",
                token_ids=tuple(f"{nid}_w_{wi}" for wi in range(len(sent.words))),
                start_ms=s_ms,
                end_ms=e_ms,
                speaker_id="spk_0",
                text=sent_txt,
            )
        )
        valid_ctx_ids.add(nid)
    resolved_dialect = get_language_profile(language).code if language != "auto" else "ckb"
    ctx_graph: StoryContextGraph | None = None
    if ctx_nodes:
        try:
            ctx_graph = StoryContextGraph(
                ctx_nodes,
                dialect=resolved_dialect,
                infer_discourse_edges=True,
                max_adjacent_gap_ms=4_000,
            )
        except StoryContextGraphError as exc:
            raise V8EpisodeError(
                f"StoryContextGraph construction failed (strict fail-stop): {exc}"
            ) from exc

    # Precompute O(n) sentence prefix tables so scoring all (i, j) spans runs in O(1) per span.
    excite_pref = [0.0] * (n + 1)
    burst_pref = [0] * (n + 1)
    z_pref = [0.0] * (n + 1)
    z2_pref = [0.0] * (n + 1)
    word_count_pref = [0] * (n + 1)
    num_pref = [0] * (n + 1)
    payoff_pref = [0] * (n + 1)
    stat_pref = [0] * (n + 1)
    sent_clean_tokens: list[tuple[str, ...]] = []
    sent_opening_meta: list[tuple[float, tuple[str, ...]]] = []

    for idx_s, sent in enumerate(sentences):
        m = metrics[idx_s]
        excite_pref[idx_s + 1] = excite_pref[idx_s] + m.excitement_score
        burst_pref[idx_s + 1] = burst_pref[idx_s] + m.peak_burst_count
        z_pref[idx_s + 1] = z_pref[idx_s] + m.rms_z
        z2_pref[idx_s + 1] = z2_pref[idx_s] + (m.rms_z * m.rms_z)
        word_count_pref[idx_s + 1] = word_count_pref[idx_s] + len(sent.words)

        cleaned = tuple(_clean_token(w.w) for w in sent.words)
        sent_clean_tokens.append(cleaned)
        s_txt = sent.text
        has_num_s = bool(_DIGIT_RE.search(s_txt)) or any(t in _NUMBER_WORDS_CKB for t in cleaned)
        num_pref[idx_s + 1] = num_pref[idx_s] + (1 if has_num_s else 0)
        has_payoff_s = any(p in s_txt for p in _PAYOFF_MARKERS_CKB)
        payoff_pref[idx_s + 1] = payoff_pref[idx_s] + (1 if has_payoff_s else 0)
        has_stat_s = any(
            t in ("سەتا", "سەدا", "لەسەدا", "لەسەتا") or t.endswith("%") for t in cleaned
        )
        stat_pref[idx_s + 1] = stat_pref[idx_s] + (1 if has_stat_s else 0)

        opening_text = s_txt.strip()
        opening_tokens = [t for t in cleaned[:8] if t]
        first_tok = opening_tokens[0] if opening_tokens else ""
        first_two = " ".join(opening_tokens[:2])
        o_tags: list[str] = []
        o_bonus = 0.0
        if (
            "؟" in opening_text
            or "?" in opening_text
            or any(tok in _QUESTION_WORDS_CKB for tok in opening_tokens[:6])
        ):
            o_bonus += 0.18
            o_tags.append("question-hook")
        opening_window = " ".join(opening_tokens)
        has_contrast = any(mk in opening_window for mk in _CONTRAST_HOOK_MARKERS_CKB)
        if has_contrast:
            o_bonus += 0.14
            o_tags.append("contrast-hook")
        if m.pause_before_ms >= 600:
            o_bonus += 0.06
            o_tags.append("topic-reset")
        if any(
            meta in opening_window
            for meta in ("پێش پۆدکاست", "ئەڵقەکانی پێشوو", "بۆ من ئەم پۆدکاست", "بۆ من ئەم پۆست")
        ):
            o_bonus -= 0.28
            o_tags.append("meta-intro-opener")
        if (
            first_tok in _UNRESOLVED_OPENERS_CKB
            or first_tok in {"هەرچیەک", "هەرچییەک", "بکە", "خۆ"}
            or first_two in ("لەبەر ئەوە", "لەبەر ئەوەی")
        ):
            o_bonus -= 0.24
            o_tags.append("unresolved-opener")
        elif first_tok == "بەڵام" and not has_contrast:
            o_bonus -= 0.08
            o_tags.append("mid-argument-opener")
        sent_opening_meta.append((o_bonus, tuple(o_tags)))

    target_ms = min(max_duration_ms, max(min_duration_ms, 45_000))
    half_win = max(15_000.0, (max_duration_ms - min_duration_ms) / 2.0)

    candidates: list[tuple[float, int, int, tuple[int, ...], str]] = []
    for i in range(n):
        s_start = sentences[i]
        if not s_start.complete:
            continue
        start_ms = s_start.start_ms
        base_bonus, base_tags = sent_opening_meta[i]
        peak_excite = metrics[i].excitement_score
        for j in range(i, n):
            s_end = sentences[j]
            if not s_end.complete:
                break
            if j > i and metrics[j].excitement_score > peak_excite:
                peak_excite = metrics[j].excitement_score
            span_ms = s_end.end_ms - start_ms
            if span_ms > max_duration_ms:
                break
            if (
                condense_target_max_ms is not None
                and (j - i + 1) < 3
                and span_ms > condense_target_max_ms
            ):
                break
            if span_ms < min_duration_ms:
                continue
            if _ends_with_dangling(s_end):
                continue

            span_n = j - i + 1
            span_s = max(1.0, span_ms / 1000.0)
            mean_excite = (excite_pref[j + 1] - excite_pref[i]) / span_n
            total_bursts = burst_pref[j + 1] - burst_pref[i]
            burst_density = min(1.0, total_bursts / max(2.5, span_s / 8.0))
            if span_n >= 2:
                mean_z = (z_pref[j + 1] - z_pref[i]) / span_n
                var_z = max(0.0, (z2_pref[j + 1] - z2_pref[i]) / span_n - (mean_z * mean_z))
                energy_variance = min(1.0, math.sqrt(var_z) / 1.4)
            else:
                energy_variance = min(0.55, 0.55 * burst_density)
            acoustic_score = (
                0.30 * mean_excite
                + 0.16 * energy_variance
                + 0.14 * burst_density
                + 0.10 * peak_excite
            )

            hook_bonus = base_bonus
            tags = list(base_tags)
            if (num_pref[j + 1] - num_pref[i]) > 0:
                hook_bonus += 0.10
                tags.append("concrete-numbers")
            second_half_start = i + max(0, span_n // 2)
            if (payoff_pref[j + 1] - payoff_pref[second_half_start]) > 0:
                hook_bonus += 0.07
                tags.append("payoff-arc")
            # Match body_tokens[:-2] stat-rich bonus exactly in O(1).
            has_stat_body = False
            if (stat_pref[j + 1] - stat_pref[i]) > 0:
                end_toks = sent_clean_tokens[j]
                if len(end_toks) >= 2:
                    has_stat_body = (stat_pref[j] - stat_pref[i]) > 0 or any(
                        t in ("سەتا", "سەدا", "لەسەدا", "لەسەتا") or t.endswith("%")
                        for t in end_toks[:-2]
                    )
                else:
                    body_toks = [t for k in range(i, j + 1) for t in sent_clean_tokens[k]]
                    has_stat_body = any(
                        t in ("سەتا", "سەدا", "لەسەدا", "لەسەتا") or t.endswith("%")
                        for t in body_toks[:-2]
                    )
            if has_stat_body:
                hook_bonus += 0.14
                tags.append("stat-rich")

            dur_bonus = 0.08 * max(0.0, 1.0 - abs(span_ms - target_ms) / half_win)
            total_words = word_count_pref[j + 1] - word_count_pref[i]
            wps = total_words / span_s
            pace_bonus = 0.05 if 1.8 <= wps <= 4.5 else (-0.15 if wps < 1.0 else 0.0)
            score = round(max(0.0, acoustic_score + hook_bonus + dur_bonus + pace_bonus), 4)
            tag_str = "+".join(tags) if tags else "clean-opener"
            reason = (
                f"acoustic={acoustic_score:.2f} (excite={mean_excite:.2f}, "
                f"var={energy_variance:.2f}, bursts={total_bursts}), "
                f"hook={tag_str}, {span_s:.1f}s, s{i}..s{j}"
            )
            if ctx_graph is not None:
                sel_nids = [f"s_{k}" for k in range(i, j + 1) if f"s_{k}" in valid_ctx_ids]
                if sel_nids:
                    closure = verify_context_closure(sel_nids, ctx_graph)
                    if closure.has_meaning_reversal:
                        score = round(max(0.0, score - 0.35), 4)
                        reason = f"{reason}, context_reversal_penalty"
                    elif not closure.is_closed:
                        score = round(max(0.0, score - 0.12), 4)
                        reason = f"{reason}, context_open_penalty"
            candidates.append((score, start_ms, s_end.end_ms, tuple(range(i, j + 1)), reason))

    if not candidates:
        raise V8EpisodeError(
            f"No complete-sentence viral arcs found within "
            f"[{min_duration_ms / 1000.0:.1f}s, {max_duration_ms / 1000.0:.1f}s] "
            f"across {n} sentences"
        )

    # Deterministic descending score; break ties by earliest start_ms, then shortest end_ms.
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))

    selected: list[tuple[tuple[int, ...], float, str]] = []
    picked_spans: list[tuple[int, int]] = []
    for score, start_ms, end_ms, indices, reason in candidates:
        if any(
            not (end_ms + min_separation_ms <= p_start or start_ms >= p_end + min_separation_ms)
            for p_start, p_end in picked_spans
        ):
            continue
        selected.append((indices, score, reason))
        picked_spans.append((start_ms, end_ms))
        if len(selected) >= max_clips:
            break

    return tuple(selected)


def _safe_media_id(stem: str) -> str:
    return _safe_clip_media_id(stem, default="episode")


_OPENING_FILLER_CKB: Final[frozenset[str]] = frozenset(
    {
        "ئەوەیە",
        "ئاوایە",
        "دیارە",
        "عەفو",
        "بە",
        "هەر",
        "حاڵ",
        "ئەوە",
        "ئا",
        "ئێ",
        "ئەی",
        "ها",
        "ئەها",
        "وەڵا",
        "یانی",
        "یەعنی",
        "ئام",
        "ئێم",
        "و",
    }
)


_TRAILING_CLIFFHANGER_CKB: Final[frozenset[str]] = frozenset(
    {
        "ئێستا",
        "ئەوەیە",
        "ئەوە",
        "بەڵام",
        "بەس",
        "چونکە",
        "کە",
        "و",
        "یا",
        "یان",
        "لە",
        "بۆ",
        "بە",
        "ئەو",
        "ئەم",
        "یانی",
        "یەعنی",
        "تۆ",
        "من",
    }
)
_CLAUSE_STARTERS_CKB: Final[frozenset[str]] = frozenset({"بەڵام", "بەس", "چونکە"})
_NEEDS_PRIOR_SUBJECT_CKB: Final[frozenset[str]] = frozenset({"ئەم", "ئەو", "ئەمە", "ئەوە"})
_QUOTE_INTRODUCERS_CKB: Final[frozenset[str]] = frozenset(
    {"ئەڵێی", "دەڵێی", "ئەڵێ", "دەڵێ", "وتی", "گوتی"}
)
_SUBJECT_BOUNDARY_STOPS_CKB: Final[frozenset[str]] = frozenset(
    {"ئێ", "ئا", "ئەها", "وەڵا", "وەڵڵا", "بۆنمە", "ڕاستی", "بەڕاستی"}
)


def _trim_opening_filler(
    words: Sequence[Word],
    start: int,
    end: int,
    *,
    min_duration_ms: int,
    max_duration_ms: int | None = None,
) -> tuple[int, int]:
    """Trim opening filler, recover cut-off subjects, and trim trailing cliffhangers."""
    punct = "،,؛;:؟?!.\"'«»…"
    cur = start
    limit = min(end - 14, start + 15)
    while cur < limit and words[cur].w.strip(punct) in _OPENING_FILLER_CKB:
        nxt = cur + 1
        if words[end].end_ms - words[nxt].start_ms < min_duration_ms:
            break
        cur = nxt

    # If the clip opens on an unresolved demonstrative ('ئەم ئەنجامە'), an indefinite predicate
    # noun ('بینەرێکە'), or right after a speech introducer ('پێی ئەڵێی'), step back to include
    # the subject clause so viewers know who/what the speaker is talking about.
    first_tok = words[cur].w.strip(punct)
    prev_tok = words[cur - 1].w.strip(punct) if cur > 0 else ""
    if cur > 0 and (
        first_tok in _NEEDS_PRIOR_SUBJECT_CKB
        or first_tok.endswith("ێکە")
        or prev_tok in _QUOTE_INTRODUCERS_CKB
    ):
        back_limit = max(0, cur - 12)
        recovered = cur
        probe = cur - 1
        while probe >= back_limit:
            gap_ms = words[probe + 1].start_ms - words[probe].end_ms
            tok = words[probe].w.strip(punct)
            if (
                max_duration_ms is not None
                and words[end].end_ms - words[probe].start_ms > max_duration_ms
            ):
                break
            if probe < cur - 1 and gap_ms >= 900:
                break
            if words[probe].w.rstrip("\"'»").endswith((".", "!", "?", "؟", "۔")):
                break
            if tok in _SUBJECT_BOUNDARY_STOPS_CKB:
                break
            recovered = probe
            probe -= 1
        while recovered < cur and words[recovered].w.strip(punct) in _OPENING_FILLER_CKB:
            recovered += 1
        cur = recovered

    tail = end
    # If the clip ends on an unclosed conditional ('ئەگەر هاوڕێیەکت هەبێتن'), back up before it.
    tail_floor_ms = min(min_duration_ms, max(18_000, min_duration_ms - 5_000))
    tail_tok = words[tail].w.strip("،,؛;:؟?!.\"'«»…")
    if tail_tok in {"بێ", "بێت", "بێتن", "هەبێ", "هەبێت", "هەبێتن"}:
        for probe in range(tail - 1, max(cur + 13, tail - 7), -1):
            if words[probe].w.strip("،,؛;:؟?!.\"'«»…") == "ئەگەر":
                cand = probe - 1
                while cand > cur + 14 and words[cand].w.strip("،,؛;:؟?!.\"'«»…") in {
                    "تۆ",
                    "چۆن",
                    "مەسەلەن",
                    "چی",
                    "چییە",
                    "ئێ",
                    "یانی",
                }:
                    cand -= 1
                if cand >= cur + 14 and words[cand].end_ms - words[cur].start_ms >= tail_floor_ms:
                    tail = cand
                    tail_tok = words[tail].w.strip("،,؛;:؟?!.\"'«»…")
                break
    # If the clip ends on an unclosed trailing token, back up past a dangling conjunction
    # (e.g. "... دروست کرووە بەڵام لەوە موهیمترە ئەوەیە ئێستا" -> "... دروست کرووە").
    # Allow up to 5 s below nominal min_duration_ms (never below 18 s) to avoid mid-clause tails.
    if tail_tok in _TRAILING_CLIFFHANGER_CKB:
        floor_idx = max(cur + 14, tail - 8)
        conj_cut: int | None = None
        for idx in range(tail, floor_idx - 1, -1):
            if words[idx].w.strip("،,؛;:؟?!.\"'«»…") in _CLAUSE_STARTERS_CKB:
                cand = idx - 1
                if cand >= cur + 14 and words[cand].end_ms - words[cur].start_ms >= tail_floor_ms:
                    conj_cut = cand
                    break
        if conj_cut is not None:
            tail = conj_cut
        strip_floor = max(cur + 14, tail - 8)
        while (
            tail > strip_floor
            and words[tail].w.strip("،,؛;:؟?!.\"'«»…") in _TRAILING_CLIFFHANGER_CKB
        ):
            cand = tail - 1
            if words[cand].end_ms - words[cur].start_ms < tail_floor_ms:
                break
            tail = cand
    return cur, tail


_REAL_STORY_EDITOR_FNS: Final[dict[str, Callable[..., Any]]] = {
    "rank_local_source_spans": rank_local_source_spans,
    "verify_story_meaning_preservation": verify_story_meaning_preservation,
    "snap_story_bookends_with_llm": snap_story_bookends_with_llm,
    "compile_story_to_assembly_spans": compile_story_to_assembly_spans,
    "trim_recipe_to_max_duration": trim_recipe_to_max_duration,
    "synthesize_cold_open_span": synthesize_cold_open_span,
}


def _call_with_optional_language(
    fn: Callable[..., Any],
    *args: Any,
    language: str,
    real_fn: Callable[..., Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Pass ``language=...`` when ``fn`` (or its wrapped real target) accepts it."""
    try:
        sig = inspect.signature(fn)
        accepts_lang = "language" in sig.parameters
        if not accepts_lang and any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            target = real_fn if real_fn is not None else fn
            accepts_lang = "language" in inspect.signature(target).parameters
        if accepts_lang:
            kwargs["language"] = language
    except (TypeError, ValueError):
        pass
    return fn(*args, **kwargs)


def _rank_local_episode(
    words: Sequence[Word],
    discovery_sentences: Sequence[Sentence],
    audio_wav: Path,
    plan_count: int,
    cfg: V8EpisodeConfig,
    *,
    language: str | None = None,
) -> tuple[MultiCutStoryRecipe, ...]:
    """Scan complete sentences, then have the local editor compare exact, measured excerpts."""
    eff_lang = (
        language
        if language is not None
        else (
            detect_transcript_language(words)
            if cfg.language == "auto"
            else get_language_profile(cfg.language).code
        )
    )
    arcs = discover_viral_arcs_offline(
        discovery_sentences,
        audio_wav,
        max_clips=plan_count * 2,
        min_duration_ms=cfg.min_duration_ms,
        max_duration_ms=cfg.max_duration_ms,
        min_separation_ms=cfg.min_separation_ms,
        language=eff_lang,
    )
    positions = {id(word): i for i, word in enumerate(words)}
    proposals = [
        _trim_opening_filler(
            words,
            positions[id(discovery_sentences[indices[0]].words[0])],
            positions[id(discovery_sentences[indices[-1]].words[-1])],
            min_duration_ms=cfg.min_duration_ms,
            max_duration_ms=cfg.max_duration_ms,
        )
        for indices, _, _ in arcs
    ]
    ranked: tuple[MultiCutStoryRecipe, ...] = _call_with_optional_language(
        rank_local_source_spans,
        words,
        proposals,
        language=eff_lang,
        real_fn=_REAL_STORY_EDITOR_FNS["rank_local_source_spans"],
        max_stories=plan_count,
        model_id=cfg.director_model,
        base_url=cfg.omni_url,
    )
    return ranked


def _build_compile_config(
    cfg: V8EpisodeConfig,
    *,
    resolved_language: str | None = None,
    episode_proxy: EpisodeMediaProxy | None = None,
    exclude_broll_asset_ids: frozenset[str] = frozenset(),
    render_semaphore: threading.Semaphore | None = None,
    shared_used_broll_ids: set[str] | None = None,
    shared_used_broll_lock: threading.Lock | None = None,
    gpu_index: int | None = None,
) -> V8CompileConfig:
    kwargs: dict[str, Any] = {
        "director_backend": cfg.director,
        "sub_engine": cfg.sub_engine,
        "fps": cfg.fps,
        "cinema_grade": cfg.cinema_grade,
        "enable_critique": cfg.enable_critique,
        "enable_asd": cfg.enable_asd,
        "encoder": cfg.encoder,
        "ffmpeg": cfg.ffmpeg,
        "condense": cfg.condense,
        "cold_open": cfg.cold_open,
        "silence_threshold_ms": cfg.silence_threshold_ms,
        "silence_target_gap_ms": cfg.silence_target_gap_ms,
        "excise_fillers": cfg.excise_fillers,
        "progress_bar": cfg.progress_bar,
        "show_hook_banner": cfg.show_hook_banner,
        "show_cards": cfg.show_cards,
        "asd_onnx_path": cfg.asd_onnx_path,
        "fonts_dir": cfg.fonts_dir,
        "director_model": cfg.director_model,
        "omni_url": cfg.omni_url,
        "enable_grill": cfg.enable_grill,
    }
    supported = {f.name for f in dataclasses.fields(V8CompileConfig)}
    optional_v9: dict[str, Any] = {
        "fast_model": cfg.fast_model,
        "style_preset": cfg.style_preset,
        "brand_accent_hex": cfg.brand_accent_hex,
        "speaker_name_ckb": cfg.speaker_name_ckb,
        "speaker_role_ckb": cfg.speaker_role_ckb,
        "end_card_title_ckb": cfg.end_card_title_ckb,
        "end_card_subtitle_ckb": cfg.end_card_subtitle_ckb,
        "end_card_handle": cfg.end_card_handle,
        "local_modality": cfg.local_modality,
        "allow_web_stock": cfg.allow_web_stock,
        "enable_broll": cfg.enable_broll,
        "broll_dir": cfg.broll_dir,
        "local_broll_dir": cfg.local_broll_dir or cfg.broll_dir,
        "exclude_broll_asset_ids": exclude_broll_asset_ids,
        "enable_banter_split": cfg.enable_banter_split,
        "music_mood": cfg.music_mood,
        "music_stem_path": cfg.music_stem_path,
        "music_stem_dir": cfg.music_stem_dir,
        "seamless_audio_splice": cfg.seamless_audio_splice,
        "render_tier": cfg.render_tier,
        "enable_local_vlm": cfg.enable_local_vlm,
        "vlm_backend": cfg.vlm_backend,
        "enable_mirage_qa": cfg.enable_mirage_qa,
        "max_broll_items": cfg.max_broll_items,
        "measure_vmaf": cfg.measure_vmaf,
        "keep_clean_base": cfg.keep_clean_base,
        "enable_audio_proofread": cfg.enable_audio_proofread,
        "confidential": cfg.confidential,
        "graphic_det_onnx": cfg.graphic_det_onnx,
        "graphic_det_sha256": cfg.graphic_det_sha256,
        "pose_onnx": cfg.pose_onnx,
        "pose_onnx_sha256": cfg.pose_onnx_sha256,
        "cut_picker_mode": cfg.cut_picker_mode,
        "camera_planner": cfg.camera_planner,
        "export_otio": cfg.export_otio,
        "platform_profile": cfg.platform_profile,
        "language": resolved_language if resolved_language is not None else cfg.language,
        "defer_split_during_hook": cfg.defer_split_during_hook,
        "speech_rescue": cfg.speech_rescue,
        "gtcrn_onnx_path": cfg.gtcrn_onnx_path,
        "hwdecode": cfg.hwdecode,
        "lut_path": cfg.lut_path,
        "lut_interp": cfg.lut_interp,
        "auto_match_broll_lut": cfg.auto_match_broll_lut,
        "crop_skia_overlay_band": cfg.crop_skia_overlay_band,
        "episode_proxy": episode_proxy,
        "gpu_index": gpu_index,
        "_stage_overlay_in_temp": not cfg.keep_overlay,
        "_render_semaphore": render_semaphore,
        "_shared_used_broll_ids": shared_used_broll_ids,
        "_shared_used_broll_lock": shared_used_broll_lock,
        # Keep .v8.overlay.mov until write_client_delivery_pack verifies & reclaims it (D-390).
        "keep_overlay": True,
    }
    for key, val in optional_v9.items():
        if key in supported:
            kwargs[key] = val
    return V8CompileConfig(**kwargs)


def _collect_clip_broll_ids(compile_res: V8CompileResult, out_dir: Path) -> set[str]:
    ids: set[str] = {
        str(bid)
        for bid in getattr(compile_res, "used_broll_asset_ids", ())
        if isinstance(bid, str) and bid.strip()
    }
    words_meta = out_dir / f"{compile_res.clip_id}.words.json"
    if words_meta.is_file():
        try:
            doc = json.loads(words_meta.read_text(encoding="utf-8"))
            raw_br = doc.get("b_roll") if isinstance(doc, dict) else None
            if isinstance(raw_br, list):
                for entry in raw_br:
                    if isinstance(entry, Mapping) and isinstance(entry.get("path"), str):
                        p = Path(entry["path"])
                        ids.add(broll_asset_id(p))
        except (OSError, ValueError):
            pass
    return ids


_OMNI_ASR_LANG_TAGS: Final[dict[str, str]] = {
    "ckb": "ckb_Arab",
    "en": "eng_Latn",
    "ar": "arb_Arab",
}


def _run_stage1_omni_asr(
    source: Path,
    work_dir: Path,
    cfg: V8EpisodeConfig,
) -> tuple[tuple[Word, ...], Path, Path]:
    """Run Stage 0 ingest + Stage 1 WSL OmniASR via ``hawedit.ingest`` and ``hawedit.asr``."""
    from hawedit.asr import (
        create_omni_asr_producer,
        discover_default_champion_checkpoint,
        resolve_champion_adapter,
        resolve_champion_checkpoint,
    )

    ffmpeg_bin = cfg.ffmpeg or find_ffmpeg()
    if ffmpeg_bin is None:
        raise V8EpisodeError("No ffmpeg binary available for Stage 0/1 OmniASR ingest")

    media_id = _safe_media_id(source.stem)
    is_kurdish = cfg.language in ("ckb", "auto")
    asr_language = _OMNI_ASR_LANG_TAGS.get(cfg.language, "ckb_Arab")
    try:
        ingested = ingest(source, work_dir / "stage0", ffmpeg=ffmpeg_bin)
        checkpoint = (
            (resolve_champion_checkpoint() or discover_default_champion_checkpoint())
            if is_kurdish
            else None
        )
        adapter = resolve_champion_adapter() if (is_kurdish and checkpoint is None) else None
        producer = create_omni_asr_producer(
            cfg.omni_asr_runtime,
            distro=cfg.wsl_distro,
            lora_adapter=adapter,
            fused_checkpoint=checkpoint,
            language=asr_language,
        )
        raw = producer.transcribe(
            media_id,
            Path(ingested.audio_path),
            ingested.speech,
            work_dir / "stage1",
            ffmpeg_bin,
        )
    except Exception as exc:
        raise V8EpisodeError(f"Stage 1 OmniASR transcription failed for {source}: {exc}") from exc

    if not raw.words:
        raise V8EpisodeError(f"Stage 1 OmniASR returned zero words for {source}")

    store = TranscriptStore(work_dir / "transcripts")
    raw_path = work_dir / "transcripts" / f"{media_id}.transcript.raw.json"
    if not raw_path.is_file():
        store.write_raw(raw)
    return tuple(raw.words), raw_path, Path(ingested.audio_path)


def _is_faster_whisper_installed() -> bool:
    """Return True iff optional ``faster_whisper`` package is importable."""
    return importlib.util.find_spec("faster_whisper") is not None


def _run_stage1_faster_whisper_asr(
    source: Path,
    work_dir: Path,
    cfg: V8EpisodeConfig,
) -> tuple[tuple[Word, ...], Path, Path]:
    """Run Stage 0 audio extraction + Stage 1 FastWhisperEnglishAsrBackend (strict fail-stop)."""
    from hawedit.asr import FastWhisperEnglishAsrBackend

    ffmpeg_bin = cfg.ffmpeg or find_ffmpeg()
    if ffmpeg_bin is None:
        raise V8EpisodeError("No ffmpeg binary available for Stage 0/1 Faster-Whisper ingest")

    fw_lang = "en" if cfg.language == "auto" else cfg.language
    model_size = cfg.asr_model.strip() if cfg.asr_model is not None else "large-v3-turbo"
    has_gpu = bool(detect_cuda_gpu_indices())
    fw_device = "cuda" if has_gpu else "cpu"
    fw_compute = "float16" if has_gpu else "int8"

    stage0_dir = work_dir / "stage0"
    stage0_dir.mkdir(parents=True, exist_ok=True)
    try:
        audio_wav = extract_audio(source, stage0_dir / "audio.wav", ffmpeg=ffmpeg_bin)
        backend = FastWhisperEnglishAsrBackend(
            model_size=model_size,
            device=fw_device,
            compute_type=fw_compute,
            language=fw_lang,
        )
        words = backend.transcribe_file(audio_wav, language=fw_lang)
    except Exception as exc:
        raise V8EpisodeError(f"Stage 1 Faster-Whisper ASR failed for {source}: {exc}") from exc

    if not words:
        raise V8EpisodeError(f"Stage 1 Faster-Whisper returned zero words for {source}")

    safe_id = _safe_clip_media_id(_safe_media_id(source.stem), default="episode")
    tx_dir = work_dir / "transcripts"
    tx_dir.mkdir(parents=True, exist_ok=True)
    raw_path = tx_dir / f"{safe_id}.faster_whisper.transcript.json"
    payload_dict: dict[str, Any] = {
        "media_id": safe_id,
        "text_ckb": " ".join(w.w for w in words),
        "words": [
            {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf} for w in words
        ],
        "asr": {
            "backend": "faster-whisper",
            "model": model_size,
            "language": fw_lang,
            "device": fw_device,
            "timing_source": "faster_whisper_word_timestamps",
        },
    }
    write_text_atomic(raw_path, json.dumps(payload_dict, ensure_ascii=False, indent=2) + "\n")
    return tuple(words), raw_path, audio_wav


def _discover_arcs_gemini_path_a(
    *,
    media_id: str,
    words: Sequence[Word],
    sentences: Sequence[Sentence],
    audio_wav_path: Path | None,
    cfg: V8EpisodeConfig,
    gemini_discoverer: Callable[..., Sequence[Any]] | None = None,
    language: str | None = None,
) -> tuple[tuple[tuple[int, ...], float, str], ...]:
    """Discover viral arcs via Gemini Path A (strict fail-stop; never falls back to offline)."""
    from hawedit.path_a import PathADiscovery

    eff_lang = (
        language
        if language is not None
        else (
            detect_transcript_language(words)
            if cfg.language == "auto"
            else get_language_profile(cfg.language).code
        )
    )
    raw_text = " ".join(w.w for w in words)
    norm_text = normalize_sorani(raw_text) if eff_lang == "ckb" else raw_text
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    norm_transcript = NormalizedTranscript(
        media_id=_safe_media_id(media_id),
        text_ckb=norm_text,
        source_sha256=digest,
        words=tuple(words),
    )
    audio_metrics = (
        analyze_sentence_audio(audio_wav_path, sentences)
        if audio_wav_path is not None and audio_wav_path.is_file()
        else None
    )

    try:
        if gemini_discoverer is not None:
            candidates = gemini_discoverer(
                norm_transcript, sentences=sentences, audio_metrics=audio_metrics
            )
        else:
            candidates = PathADiscovery().discover(
                norm_transcript, sentences=sentences, audio_metrics=audio_metrics
            )
    except Exception as exc:
        raise V8EpisodeError(f"Gemini Path A arc discovery failed: {exc}") from exc

    if not candidates:
        raise V8EpisodeError("Gemini Path A arc discovery returned zero candidates")

    selected: list[tuple[tuple[int, ...], float, str]] = []
    picked_spans: list[tuple[int, int]] = []
    ordered = sorted(
        candidates,
        key=lambda c: (-(float(c.score) if c.score is not None else 0.0), int(c.in_ms)),
    )
    for cand in ordered:
        c_in = int(cand.in_ms)
        c_out = int(cand.out_ms)
        indices = tuple(
            idx
            for idx, sent in enumerate(sentences)
            if sent.start_ms >= c_in and sent.end_ms <= c_out
        )
        if not indices:
            continue
        if any(not sentences[idx].complete for idx in indices):
            continue
        span_start = sentences[indices[0]].start_ms
        span_end = sentences[indices[-1]].end_ms
        if any(
            not (
                span_end + cfg.min_separation_ms <= p_s or span_start >= p_e + cfg.min_separation_ms
            )
            for p_s, p_e in picked_spans
        ):
            continue
        score = round(float(cand.score) if cand.score is not None else 1.0, 4)
        reason = (
            f"gemini-path-a rank={getattr(cand, 'rank', len(selected) + 1)} "
            f"score={score:.2f} s{indices[0]}..s{indices[-1]}"
        )
        selected.append((indices, score, reason))
        picked_spans.append((span_start, span_end))
        if len(selected) >= cfg.max_clips:
            break

    if not selected:
        raise V8EpisodeError(
            "Gemini Path A candidates did not align to any complete non-overlapping sentences"
        )
    return tuple(selected)


def _build_episode_pulse_annotations(
    *,
    source: Path,
    words: Sequence[Word],
    sentences: Sequence[Sentence],
    audio_wav: Path | None,
    src_dur_ms: int | None,
    work_dir: Path,
    enable_mirage_strip: bool,
    proxy_video: Path | None = None,
) -> tuple[tuple[int, int, str], ...]:
    """Fuse CPU acoustic peaks/laughter + optional cached Mirage 480p strip (D-425)."""
    events: list[tuple[int, int, str]] = []
    if audio_wav is not None and audio_wav.is_file():
        if sentences:
            sent_metrics = analyze_sentence_audio(audio_wav, sentences)
            for sent, metric in zip(sentences, sent_metrics, strict=True):
                if metric.excitement_score >= 0.65 or metric.peak_burst_count >= 2:
                    events.append((int(sent.start_ms), int(sent.end_ms), "PEAK"))
        if words:
            laugh_spans = detect_laughter_and_reaction_spans(audio_wav, words)
            for rspan in laugh_spans:
                if rspan.end_ms > rspan.start_ms:
                    events.append((int(rspan.start_ms), int(rspan.end_ms), "LAUGH"))
    if enable_mirage_strip and src_dur_ms is not None and src_dur_ms > 0 and source.is_file():
        from hawedit.v8.cactus_mirage import CactusMirageError, scan_episode_strip_with_mirage

        try:
            strip = scan_episode_strip_with_mirage(
                source,
                src_dur_ms,
                step_ms=15_000,
                max_width=480,
                cache_dir=work_dir / "mirage-strip",
                proxy_video=proxy_video,
            )
        except CactusMirageError as exc:
            raise V8EpisodeError(f"Mirage episode pulse strip failed: {exc}") from exc
        for entry in strip:
            desc = entry.summary or ", ".join(entry.objects[:3])
            if desc:
                events.append(
                    (max(0, entry.t_ms - 7_500), entry.t_ms + 7_500, f"SCENE: {desc[:60]}")
                )
    events.sort(key=lambda row: (row[0], row[1], row[2]))
    return tuple(events)


def compile_v8_episode(
    source: Path,
    out_dir: Path,
    *,
    transcript_path: Path | None = None,
    use_omni_asr: bool = False,
    config: V8EpisodeConfig | None = None,
    sentence_ranges: Sequence[Sequence[int]] | None = None,
    story_recipes: Sequence[MultiCutStoryRecipe] | None = None,
    audio_wav_path: Path | None = None,
    clip_compiler: Callable[..., V8CompileResult] | None = None,
    cover_extractor: Callable[[Path, Path, float], Path] | None = None,
    asr_runner: Callable[[Path, Path], tuple[Sequence[Word], Path]] | None = None,
    gemini_discoverer: Callable[..., Sequence[Any]] | None = None,
    on_progress: Callable[[str, str, int], None] | None = None,
) -> V8EpisodeResult:
    """One-command full-episode arc discovery, multi-reel V8 compile & client delivery pack.

    Strict fail-stop:
    - Requires EITHER ``transcript_path`` OR ``use_omni_asr=True`` (never guesses or skips).
    - Never silently falls back from Gemini Path A to offline discovery.
    - Verifies every deliverable file in every clip's ``ClientDeliveryPack`` before returning.
    """
    t0 = time.monotonic()
    cfg = config if config is not None else V8EpisodeConfig()

    if cfg.calibration_profile is not None and sentence_ranges is not None:
        raise V8EpisodeError(
            "calibration_profile cannot be used with explicit sentence_ranges "
            "(story discovery is bypassed)"
        )
    if cfg.calibration_profile is not None and story_recipes is not None:
        raise V8EpisodeError(
            "calibration_profile cannot be used with explicit story_recipes "
            "(story discovery is bypassed)"
        )

    if not source.is_file():
        raise V8EpisodeError(f"Source video not found: {source}")
    stage1_asr_mode: Literal["none", "runner", "faster-whisper", "omni-http", "omni-wsl"]
    if transcript_path is not None:
        stage1_asr_mode = "none"
    elif asr_runner is not None:
        stage1_asr_mode = "runner"
    elif cfg.asr_backend == "faster-whisper":
        stage1_asr_mode = "faster-whisper"
    elif cfg.asr_backend == "omni-http":
        stage1_asr_mode = "omni-http"
    elif cfg.asr_backend == "omni-wsl":
        stage1_asr_mode = "omni-wsl"
    elif cfg.asr_urls:
        stage1_asr_mode = "omni-http"
    elif use_omni_asr:
        stage1_asr_mode = "omni-wsl"
    elif cfg.language == "en" and _is_faster_whisper_installed():
        stage1_asr_mode = "faster-whisper"
    else:
        raise V8EpisodeError(
            "Must specify either transcript_path or use_omni_asr=True "
            "(or asr_urls / asr_backend; zero silent fallbacks)"
        )
    if transcript_path is not None and not transcript_path.is_file():
        raise V8EpisodeError(f"Transcript file not found: {transcript_path}")

    if cfg.lut_path is not None:
        assert_asset_provenance(cfg.lut_path)
    if cfg.music_stem_path is not None:
        assert_asset_provenance(cfg.music_stem_path)
    if cfg.music_stem_path is None and cfg.music_stem_dir is not None:
        from hawedit.sound_design import resolve_mood_music_stem

        resolve_mood_music_stem(cfg.music_stem_dir, cfg.music_mood)
    if clip_compiler is None and cfg.enable_asd:
        resolved_onnx = _resolve_default_asd_onnx(cfg.asd_onnx_path)
        if resolved_onnx is not None:
            try:
                preflight_asd_onnx(resolved_onnx, use_gpu=False)
            except (ActiveSpeakerError, FileNotFoundError, ValueError) as exc:
                raise V8EpisodeError(f"Active speaker ONNX preflight failed: {exc}") from exc
    if clip_compiler is None:
        eff_vlm_req: VlmBackend = (
            cfg.vlm_backend
            if cfg.vlm_backend is not None
            else ("cuda-4b" if cfg.enable_local_vlm else "off")
        )
        if eff_vlm_req == "cuda-4b":
            preflight_local_video_awareness(device="auto")
        elif eff_vlm_req != "off":
            try:
                resolve_vlm_backend(eff_vlm_req, device="auto", strict=False)
            except VisualAwareError as exc:
                raise V8EpisodeError(str(exc)) from exc
        if cfg.enable_mirage_qa:
            from hawedit.v8.cactus_mirage import CactusMirageError, preflight_cactus_mirage

            try:
                preflight_cactus_mirage()
            except CactusMirageError as exc:
                raise V8EpisodeError(f"Cactus Mirage QA preflight failed: {exc}") from exc

    use_semantic_multicut = story_recipes is not None or (
        sentence_ranges is None
        and (
            cfg.story_mode == "semantic-multicut"
            or (
                cfg.story_mode == "auto"
                and cfg.director in ("gemini", "local-omni")
                and gemini_discoverer is None
            )
        )
    )
    if cfg.confidential and (
        use_semantic_multicut
        or cfg.director == "local-omni"
        or (cfg.omni_url is not None and cfg.omni_url.strip())
    ):
        from hawedit.http_transport import validate_local_endpoint_url
        from hawedit.v8.director import DEFAULT_OMNI_URL, OMNI_URL_ENV

        eff_omni = (
            cfg.omni_url.strip()
            if cfg.omni_url is not None and cfg.omni_url.strip()
            else (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
        )
        try:
            pinned_omni = validate_local_endpoint_url(
                eff_omni, label="V8EpisodeConfig.omni_url", require_loopback=True
            )
        except ValueError as exc:
            raise V8EpisodeError(str(exc)) from exc
        cfg = dataclasses.replace(cfg, omni_url=pinned_omni)

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = out_dir / ".work"
    media_id = _safe_media_id(source.stem)

    # 1. Acquire episode words + Stage 0 WAV, overlapping proxy build during Stage-1 ASR.
    resolved_transcript_path: Path | None = transcript_path
    resolved_wav_path: Path | None = audio_wav_path
    episode_proxy: EpisodeMediaProxy | None = None
    ffmpeg_bin_top = cfg.ffmpeg or find_ffmpeg()
    want_episode_proxy = (
        clip_compiler is None
        and compile_v8_clip is _REAL_COMPILE_V8_CLIP
        and ffmpeg_bin_top is not None
        and source.is_file()
        and source.stat().st_size > 0
    )

    def _build_episode_proxy_checked() -> EpisodeMediaProxy | None:
        assert ffmpeg_bin_top is not None
        try:
            return build_or_load_episode_proxy(
                source,
                work_dir / "episode-proxy",
                ffmpeg=ffmpeg_bin_top,
                target_height=640,
                fps=25.0,
                hwdecode=cfg.hwdecode,
            )
        except EpisodeProxyError as exc:
            err_l = str(exc).lower()
            is_missing_stub_ffprobe = (
                not ffmpeg_bin_top.is_file() and "ffprobe not found beside ffmpeg" in err_l
            )
            if (
                cfg.hwdecode == "cuda"
                or "symlink" in err_l
                or "reparse" in err_l
                or not is_missing_stub_ffprobe
            ):
                raise V8EpisodeError(
                    f"Episode media proxy failed for {source.name}: {exc}"
                ) from exc
            return None

    proxy_overlap_pool: ThreadPoolExecutor | None = None
    proxy_overlap_fut: Future[EpisodeMediaProxy | None] | None = None
    stage1_aborted = False
    try:
        if stage1_asr_mode != "none" and want_episode_proxy:
            proxy_overlap_pool = ThreadPoolExecutor(max_workers=1)
            proxy_overlap_fut = proxy_overlap_pool.submit(_build_episode_proxy_checked)

        if stage1_asr_mode == "none":
            assert transcript_path is not None
            words = load_transcript_words(transcript_path)
        elif stage1_asr_mode == "runner":
            assert asr_runner is not None
            raw_words, resolved_transcript_path = asr_runner(source, work_dir)
            words = tuple(raw_words)
            if not words:
                raise V8EpisodeError("ASR runner returned zero words")
        elif stage1_asr_mode == "faster-whisper":
            words, resolved_transcript_path, stage0_wav = _run_stage1_faster_whisper_asr(
                source, work_dir, cfg
            )
            if resolved_wav_path is None:
                resolved_wav_path = stage0_wav
        elif stage1_asr_mode == "omni-http":
            try:
                asr_lang = None if cfg.language in ("ckb", "auto") else cfg.language
                http_asr_kwargs: dict[str, Any] = {
                    "endpoints": cfg.asr_urls or DEFAULT_OMNI_ASR_ENDPOINTS,
                    "align_endpoints": cfg.align_urls,
                    "ffmpeg": cfg.ffmpeg,
                    "language": asr_lang,
                }
                if cfg.asr_model is not None:
                    http_asr_kwargs["model"] = cfg.asr_model
                words, resolved_transcript_path, stage0_wav = transcribe_episode_via_omni_http(
                    source,
                    work_dir,
                    **http_asr_kwargs,
                )
            except OmniHttpAsrError as exc:
                raise V8EpisodeError(f"Live HTTP OmniASR failed for {source}: {exc}") from exc
            if resolved_wav_path is None:
                resolved_wav_path = stage0_wav
        else:
            words, resolved_transcript_path, stage0_wav = _run_stage1_omni_asr(
                source, work_dir, cfg
            )
            if resolved_wav_path is None:
                resolved_wav_path = stage0_wav

        resolved_lang = (
            detect_transcript_language(words)
            if cfg.language == "auto"
            else get_language_profile(cfg.language).code
        )
        original_words = words
        if cfg.transcript_corrections:
            words = _correct_source_words(words, cfg.transcript_corrections)
        all_sentences = segment_sentences(words)
        if not all_sentences:
            raise V8EpisodeError("Transcript segmented into zero sentences")
        discovery_sentences = (
            all_sentences
            if sentence_ranges is not None
            else _subsegment_long_utterances(all_sentences)
        )

        # Join overlapped episode proxy (or build synchronously when --transcript was supplied).
        if proxy_overlap_fut is not None:
            episode_proxy = proxy_overlap_fut.result()
        elif want_episode_proxy:
            episode_proxy = _build_episode_proxy_checked()
    except BaseException:
        stage1_aborted = True
        raise
    finally:
        if proxy_overlap_pool is not None:
            proxy_overlap_pool.shutdown(wait=not stage1_aborted, cancel_futures=True)
            proxy_overlap_pool = None

    # 2. Select top viral arcs (override | V10.2 semantic-multicut | legacy Path A / offline).
    if use_semantic_multicut:
        if cfg.director == "gemini":
            story_backend: Literal["gemini", "local-omni"] = "gemini"
        elif cfg.director == "local-omni" or story_recipes is not None:
            story_backend = "local-omni"
        else:
            raise V8EpisodeError(
                "story_mode='semantic-multicut' requires --director gemini or --director local-omni"
            )
        if resolved_wav_path is None:
            ffmpeg_bin = ffmpeg_bin_top
            if ffmpeg_bin is not None:
                work_dir.mkdir(parents=True, exist_ok=True)
                audio_extract_src = (
                    episode_proxy.episode_wav_48k
                    if (episode_proxy is not None and episode_proxy.episode_wav_48k.is_file())
                    else source
                )
                resolved_wav_path = extract_audio(
                    audio_extract_src,
                    work_dir / "audio.wav",
                    ffmpeg=ffmpeg_bin,
                    normalize=transcript_path is None,
                )
        ffmpeg_bin = ffmpeg_bin_top
        src_dur_ms = (
            episode_proxy.duration_ms
            if episode_proxy is not None
            else (probe_duration_ms(source, ffmpeg_bin) if ffmpeg_bin is not None else None)
        )
        prosody_peaks: tuple[ProsodyHighlightPeak, ...] = ()
        if (
            story_recipes is None
            and resolved_wav_path is not None
            and resolved_wav_path.is_file()
            and words
        ):
            prosody_peaks = extract_prosody_highlight_peaks(resolved_wav_path, words)
        if cfg.overgenerate_candidates:
            plan_count = (
                min(16, max(cfg.max_clips + 4, int(round(cfg.max_clips * 1.5))))
                if cfg.max_clips >= 4
                else cfg.max_clips + 2
            )
        else:
            plan_count = cfg.max_clips
        try:
            if story_recipes is not None:
                recipes = tuple(story_recipes)
            elif cfg.story_mode == "auto" and story_backend == "local-omni":
                if resolved_wav_path is None:
                    raise V8EpisodeError(
                        "Full-episode local ranking requires measured source audio"
                    )
                recipes = _rank_local_episode(
                    words,
                    discovery_sentences,
                    resolved_wav_path,
                    plan_count,
                    cfg,
                    language=resolved_lang,
                )
            elif cfg.story_mode == "semantic-multicut" and story_backend == "local-omni":
                cal_mults: dict[str, float] | None = None
                if cfg.calibration_profile is not None:
                    from hawedit.v8.retention_loop import (
                        RetentionCalibrationProfile,
                        RetentionLoopError,
                    )

                    try:
                        cal_mults = RetentionCalibrationProfile.load(
                            cfg.calibration_profile
                        ).multipliers
                    except RetentionLoopError as exc:
                        raise V8EpisodeError(
                            f"Invalid retention calibration profile: {exc}"
                        ) from exc
                block_motion: tuple[float, ...] | None = None
                if src_dur_ms is not None and src_dur_ms > 0:
                    motion_src = (
                        episode_proxy.proxy_video_640p if episode_proxy is not None else source
                    )
                    block_motion = compute_block_visual_motion(motion_src, words)
                recipes = plan_local_block_multicut_stories(
                    words,
                    max_stories=plan_count,
                    min_duration_ms=cfg.min_duration_ms,
                    max_duration_ms=cfg.max_duration_ms,
                    audio_wav=resolved_wav_path,
                    visual_motion_by_block=block_motion,
                    model_id=cfg.director_model,
                    base_url=cfg.omni_url,
                    calibration_multipliers=cal_mults,
                    prosody_peaks=prosody_peaks,
                    language=resolved_lang,
                )
            else:
                pulse_annotations = _build_episode_pulse_annotations(
                    source=source,
                    words=words,
                    sentences=discovery_sentences,
                    audio_wav=resolved_wav_path,
                    src_dur_ms=src_dur_ms,
                    work_dir=work_dir,
                    enable_mirage_strip=(clip_compiler is None and cfg.enable_mirage_qa),
                    proxy_video=(
                        episode_proxy.proxy_video_640p if episode_proxy is not None else None
                    ),
                )
                plan_kwargs: dict[str, Any] = {
                    "backend": story_backend,
                    "max_stories": plan_count,
                    "min_duration_ms": cfg.min_duration_ms,
                    "max_duration_ms": cfg.max_duration_ms,
                    "audio_wav": resolved_wav_path,
                    "checkpoint_dir": work_dir / "story-nominations",
                    "model_id": cfg.director_model,
                    "base_url": cfg.omni_url,
                    "prosody_peaks": prosody_peaks,
                    "language": resolved_lang,
                }
                if pulse_annotations:
                    plan_kwargs["pulse_annotations"] = pulse_annotations
                recipes = plan_episode_multicut_stories(words, **plan_kwargs)
        except StoryEditorError as exc:
            raise V8EpisodeError(f"V11 semantic multi-cut planning failed: {exc}") from exc

        if not recipes:
            raise V8EpisodeError("Zero story recipes supplied or discovered for V8 episode compile")

        from hawedit.visual_saliency import VisualSaliencyError

        compiler_fn = clip_compiler if clip_compiler is not None else compile_v8_clip
        sem_items: list[V8EpisodeClipItem] = []
        quarantined_items: list[dict[str, Any]] = []
        used_broll_asset_ids: set[str] = set()
        used_broll_lock = threading.Lock()
        progress_lock = threading.Lock()
        cuda_gpus = detect_cuda_gpu_indices()
        nvenc_semaphore = threading.Semaphore(max(3, len(cuda_gpus) * 3))
        effective_pipeline_workers = (
            4
            if (
                len(cuda_gpus) >= 2
                and cfg.pipeline_workers == 3
                and not cfg._pipeline_workers_explicit
            )
            else cfg.pipeline_workers
        )
        total_arcs = len(recipes)

        abort_event = threading.Event()
        prep_stop_event = threading.Event()

        # For Gemini backend with multiple candidate recipes, run per-recipe pruning,
        # meaning verification, duration trimming, and LLM bookend snapping asynchronously in a
        # 12-worker pool so clip workers start immediately as each recipe resolves (no barrier).
        prep_pool: ThreadPoolExecutor | None = None
        pre_futures: dict[
            int, Future[tuple[int, MultiCutStoryRecipe | None, Any, Exception | None]]
        ] = {}
        if story_backend == "gemini" and len(recipes) > 1 and clip_compiler is None:

            def _prune_and_verify_one(
                cand_pair: tuple[int, MultiCutStoryRecipe],
            ) -> tuple[int, MultiCutStoryRecipe | None, Any, Exception | None]:
                idx_c, rec_c = cand_pair
                if abort_event.is_set() or prep_stop_event.is_set():
                    return idx_c, None, None, None
                try:
                    ref_c = refine_story_pruning(
                        words,
                        rec_c,
                        backend=story_backend,
                        model_id=cfg.director_model,
                        base_url=cfg.omni_url,
                        min_kept_ms=(
                            min(cfg.max_duration_ms, cfg.min_duration_ms + 1_500)
                            if cfg.min_duration_ms >= 24_000
                            else int(cfg.min_duration_ms * 0.84)
                        ),
                        language=resolved_lang,
                    )
                    if abort_event.is_set() or prep_stop_event.is_set():
                        return idx_c, None, None, None
                    ver_c, vres_c = _call_with_optional_language(
                        verify_story_meaning_preservation,
                        words,
                        ref_c,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["verify_story_meaning_preservation"],
                        backend=story_backend,
                        model_id=cfg.fast_model,
                        base_url=cfg.omni_url,
                    )
                    pre_co_res = (
                        max(
                            0,
                            words[ver_c.cold_open_span.end_word_idx].end_ms
                            - words[ver_c.cold_open_span.start_word_idx].start_ms,
                        )
                        if ver_c.cold_open_span is not None
                        else (3_500 if cfg.cold_open else 0)
                    )
                    ver_c = _call_with_optional_language(
                        trim_recipe_to_max_duration,
                        words,
                        ver_c,
                        cfg.max_duration_ms,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["trim_recipe_to_max_duration"],
                        min_duration_ms=cfg.min_duration_ms,
                        reserve_ms=pre_co_res,
                    )
                    if (
                        not cfg.confidential
                        and not abort_event.is_set()
                        and not prep_stop_event.is_set()
                    ):
                        ver_c = _call_with_optional_language(
                            snap_story_bookends_with_llm,
                            words,
                            ver_c,
                            language=resolved_lang,
                            real_fn=_REAL_STORY_EDITOR_FNS["snap_story_bookends_with_llm"],
                            backend=story_backend,
                            max_duration_ms=cfg.max_duration_ms,
                            min_duration_ms=cfg.min_duration_ms,
                            model_id=cfg.fast_model,
                            base_url=cfg.omni_url,
                        )
                    return idx_c, ver_c, vres_c, None
                except StoryEditorError as exc:
                    return idx_c, None, None, exc

            n_pre = len(recipes)
            prep_pool = ThreadPoolExecutor(max_workers=min(12, n_pre))
            for idx_c, rec_c in enumerate(recipes, start=1):
                pre_futures[idx_c] = prep_pool.submit(_prune_and_verify_one, (idx_c, rec_c))

        def _iter_clip_sidecars(directory: Path, cid: str) -> list[Path]:
            if not directory.is_dir():
                return []
            prefix = f"{cid}."
            return sorted(
                p for p in directory.iterdir() if p.is_file() and p.name.startswith(prefix)
            )

        def _cleanup_clip_sidecars(target_dir: Path, cid: str) -> None:
            for partial in _iter_clip_sidecars(target_dir, cid):
                partial.unlink(missing_ok=True)

        def _cleanup_temp_overlay(compile_res_obj: V8CompileResult | None) -> None:
            if compile_res_obj is None:
                return
            ov_p = compile_res_obj.subtitles.overlay_path
            if ov_p is not None and ov_p.is_file():
                ov_p.unlink(missing_ok=True)
                overlay_band_metadata_path(ov_p).unlink(missing_ok=True)

        def _compile_one_semantic_candidate(
            cand_idx: int,
            raw_recipe: MultiCutStoryRecipe,
            slot_rank: int,
            cancel_event: threading.Event | None = None,
        ) -> tuple[V8EpisodeClipItem | None, dict[str, Any] | None, set[str]]:
            def _is_cancelled() -> bool:
                return abort_event.is_set() or (cancel_event is not None and cancel_event.is_set())

            if _is_cancelled():
                return None, None, set()
            clip_t0 = time.monotonic()
            if on_progress is not None:
                start_pct = 35 + int(((cand_idx - 1) / max(1, total_arcs)) * 55)
                with progress_lock:
                    on_progress(f"v8_clip_{slot_rank}_of_{cfg.max_clips}", "started", start_pct)
            clip_id = f"{media_id}-r{slot_rank:02d}-mc"
            compile_res_opt: V8CompileResult | None = None
            new_broll_ids: set[str] = set()
            try:
                pre_prepared = False
                if cand_idx in pre_futures:
                    _, pre_ver, pre_vres, pre_err = pre_futures[cand_idx].result()
                    if _is_cancelled():
                        return None, None, set()
                    if pre_err is not None:
                        raise pre_err
                    if pre_ver is None:
                        return None, None, set()
                    verified_recipe, verify_res = pre_ver, pre_vres
                    pre_prepared = True
                else:
                    refined_recipe = refine_story_pruning(
                        words,
                        raw_recipe,
                        backend=story_backend,
                        model_id=cfg.director_model,
                        base_url=cfg.omni_url,
                        min_kept_ms=(
                            min(cfg.max_duration_ms, cfg.min_duration_ms + 1_500)
                            if cfg.min_duration_ms >= 24_000
                            else int(cfg.min_duration_ms * 0.84)
                        ),
                        language=resolved_lang,
                    )
                    verified_recipe, verify_res = _call_with_optional_language(
                        verify_story_meaning_preservation,
                        words,
                        refined_recipe,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["verify_story_meaning_preservation"],
                        backend=story_backend,
                        model_id=(
                            cfg.fast_model if story_backend == "gemini" else cfg.director_model
                        ),
                        base_url=cfg.omni_url,
                    )
                if not pre_prepared:
                    # Trim oversized stories BEFORE synthesizing cold-open so the teaser never
                    # points at cut-off tail words; if a cold-open was cleared, re-pick below.
                    pre_co_reserve_ms = (
                        max(
                            0,
                            words[verified_recipe.cold_open_span.end_word_idx].end_ms
                            - words[verified_recipe.cold_open_span.start_word_idx].start_ms,
                        )
                        if verified_recipe.cold_open_span is not None
                        else (3_500 if cfg.cold_open else 0)
                    )
                    verified_recipe = _call_with_optional_language(
                        trim_recipe_to_max_duration,
                        words,
                        verified_recipe,
                        cfg.max_duration_ms,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["trim_recipe_to_max_duration"],
                        min_duration_ms=cfg.min_duration_ms,
                        reserve_ms=pre_co_reserve_ms,
                    )
                    if story_backend == "gemini" and not cfg.confidential and clip_compiler is None:
                        verified_recipe = _call_with_optional_language(
                            snap_story_bookends_with_llm,
                            words,
                            verified_recipe,
                            language=resolved_lang,
                            real_fn=_REAL_STORY_EDITOR_FNS["snap_story_bookends_with_llm"],
                            backend=story_backend,
                            max_duration_ms=cfg.max_duration_ms,
                            min_duration_ms=cfg.min_duration_ms,
                            model_id=cfg.fast_model,
                            base_url=cfg.omni_url,
                        )
                if cfg.cold_open and verified_recipe.cold_open_span is None:
                    synth_co = _call_with_optional_language(
                        synthesize_cold_open_span,
                        words,
                        verified_recipe,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["synthesize_cold_open_span"],
                    )
                    if synth_co is not None:
                        verified_recipe = dataclasses.replace(
                            verified_recipe, cold_open_span=synth_co
                        )
                co_reserve_ms = (
                    max(
                        0,
                        words[verified_recipe.cold_open_span.end_word_idx].end_ms
                        - words[verified_recipe.cold_open_span.start_word_idx].start_ms,
                    )
                    if verified_recipe.cold_open_span is not None
                    else 0
                )
                compiled = _call_with_optional_language(
                    compile_story_to_assembly_spans,
                    words,
                    verified_recipe,
                    language=resolved_lang,
                    real_fn=_REAL_STORY_EDITOR_FNS["compile_story_to_assembly_spans"],
                    audio_wav=resolved_wav_path,
                    source_duration_ms=src_dur_ms,
                    max_internal_pause_ms=(
                        max(cfg.silence_threshold_ms, 650) if cfg.silence_threshold_ms > 0 else 0
                    ),
                    target_pause_ms=max(cfg.silence_target_gap_ms, 140),
                    cut_picker_mode=cfg.cut_picker_mode,
                )
                if compiled.total_duration_ms > cfg.max_duration_ms + 2_500:
                    overshoot_ms = compiled.total_duration_ms - cfg.max_duration_ms
                    tighter_recipe = _call_with_optional_language(
                        trim_recipe_to_max_duration,
                        words,
                        verified_recipe,
                        cfg.max_duration_ms,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["trim_recipe_to_max_duration"],
                        min_duration_ms=cfg.min_duration_ms,
                        reserve_ms=co_reserve_ms + overshoot_ms,
                    )
                    if tighter_recipe != verified_recipe:
                        verified_recipe = tighter_recipe
                        compiled = _call_with_optional_language(
                            compile_story_to_assembly_spans,
                            words,
                            verified_recipe,
                            language=resolved_lang,
                            real_fn=_REAL_STORY_EDITOR_FNS["compile_story_to_assembly_spans"],
                            audio_wav=resolved_wav_path,
                            source_duration_ms=src_dur_ms,
                            max_internal_pause_ms=(
                                max(cfg.silence_threshold_ms, 650)
                                if cfg.silence_threshold_ms > 0
                                else 0
                            ),
                            target_pause_ms=max(cfg.silence_target_gap_ms, 140),
                            cut_picker_mode=cfg.cut_picker_mode,
                        )
                if (
                    cfg.min_duration_ms >= 24_000
                    and compiled.total_duration_ms < cfg.min_duration_ms
                    and verified_recipe.drop_ranges
                ):
                    restored_recipe = dataclasses.replace(verified_recipe, drop_ranges=())
                    restored_compiled = _call_with_optional_language(
                        compile_story_to_assembly_spans,
                        words,
                        restored_recipe,
                        language=resolved_lang,
                        real_fn=_REAL_STORY_EDITOR_FNS["compile_story_to_assembly_spans"],
                        audio_wav=resolved_wav_path,
                        source_duration_ms=src_dur_ms,
                        max_internal_pause_ms=(
                            max(cfg.silence_threshold_ms, 650)
                            if cfg.silence_threshold_ms > 0
                            else 0
                        ),
                        target_pause_ms=max(cfg.silence_target_gap_ms, 140),
                        cut_picker_mode=cfg.cut_picker_mode,
                    )
                    if (
                        restored_compiled.total_duration_ms >= compiled.total_duration_ms
                        and restored_compiled.total_duration_ms <= cfg.max_duration_ms + 2_500
                    ):
                        verified_recipe = restored_recipe
                        compiled = restored_compiled
                if _is_cancelled():
                    return None, None, set()
                min_compacted_ms = (
                    cfg.min_duration_ms
                    if cfg.min_duration_ms >= 24_000
                    else int(cfg.min_duration_ms * 0.78)
                )
                has_fuller_reserve = any(
                    sum(
                        words[sp.end_word_idx].end_ms - words[sp.start_word_idx].start_ms
                        for sp in rem.keep_spans
                    )
                    >= min_compacted_ms
                    for rem in recipes[cand_idx:]
                )
                if (
                    clip_compiler is None
                    and cfg.min_duration_ms >= 24_000
                    and compiled.total_duration_ms < min_compacted_ms
                    and has_fuller_reserve
                ):
                    raise V8CompileError(
                        f"Compiled story compacted to {compiled.total_duration_ms / 1000.0:.1f}s "
                        f"(< {min_compacted_ms / 1000.0:.1f}s floor); promoting fuller reserve"
                    )
                clip_in_ms = min(sp.source_in_ms for sp in compiled.assembly_spans)
                clip_out_ms = max(sp.source_out_ms for sp in compiled.assembly_spans)
                co_tag = (
                    f" cold_open={compiled.cold_open_end_ms}ms"
                    if compiled.cold_open_end_ms is not None
                    else ""
                )
                method = (
                    "local-shortlist"
                    if raw_recipe.story_id.startswith("shortlist-")
                    else "v11-semantic-multicut"
                )
                reason = (
                    f"{method} "
                    f"beats={len(verified_recipe.keep_spans)} "
                    f"spans={len(compiled.assembly_spans)} drops={compiled.dropped_word_count} "
                    f"restored={len(verify_res.restored_drop_indices)} "
                    f"cues={len(verified_recipe.visual_cues)}{co_tag}"
                )
                with used_broll_lock:
                    excluded_snapshot = frozenset(used_broll_asset_ids)
                cand_gpu_idx = cuda_gpus[cand_idx % len(cuda_gpus)] if len(cuda_gpus) >= 2 else None
                clip_compile_cfg = _build_compile_config(
                    cfg,
                    resolved_language=resolved_lang,
                    episode_proxy=episode_proxy,
                    exclude_broll_asset_ids=excluded_snapshot,
                    render_semaphore=(nvenc_semaphore if effective_pipeline_workers > 1 else None),
                    shared_used_broll_ids=used_broll_asset_ids,
                    shared_used_broll_lock=used_broll_lock,
                    gpu_index=cand_gpu_idx,
                )
                compile_res = compiler_fn(
                    source_mp4=source,
                    clip_id=clip_id,
                    clip_in_ms=clip_in_ms,
                    clip_out_ms=clip_out_ms,
                    words=compiled.remapped_words,
                    out_dir=out_dir,
                    config=clip_compile_cfg,
                    semantic_assembly_spans=compiled.assembly_spans,
                    semantic_words=compiled.remapped_words,
                    semantic_cut_times_ms=compiled.semantic_cut_times_ms,
                    semantic_visual_cues=verified_recipe.visual_cues,
                    semantic_word_idx_to_ms=compiled.word_idx_to_output_ms,
                    semantic_hook_title_ckb=verified_recipe.hook_title_ckb,
                )
                compile_res_opt = compile_res
                new_broll_ids = _collect_clip_broll_ids(compile_res, out_dir)
                if _is_cancelled():
                    _cleanup_clip_sidecars(out_dir, clip_id)
                    _cleanup_temp_overlay(compile_res)
                    if new_broll_ids:
                        with used_broll_lock:
                            for aid in new_broll_ids:
                                used_broll_asset_ids.discard(aid)
                    return None, None, set()
                pack = write_client_delivery_pack(
                    compile_res,
                    source_mp4=source,
                    clip_in_ms=clip_in_ms,
                    clip_out_ms=clip_out_ms,
                    fps=compile_res.effective_fps,
                    media_id=media_id,
                    hook_title_ckb=compile_res.script.hook_title_ckb,
                    cold_open_end_ms=(
                        compile_res.cold_open_end_ms
                        if compile_res.cold_open_end_ms is not None
                        else compiled.cold_open_end_ms
                    ),
                    subtitle_languages=cfg.subtitle_languages,
                    dub_languages=cfg.dub_languages,
                    translation_model=cfg.translation_model,
                    translation_backend=(
                        "gemini"
                        if (cfg.director == "gemini" and not cfg.confidential)
                        else "local-omni"
                    ),
                    post_cta=(
                        cfg.end_card_title_ckb,
                        cfg.end_card_subtitle_ckb,
                        cfg.end_card_handle,
                    ),
                    retained_intervals_ms=compile_res.retained_intervals_ms,
                    keep_overlay=cfg.keep_overlay,
                    ffmpeg=cfg.ffmpeg,
                    cover_extractor=cover_extractor,
                    platform_profile=cfg.platform_profile,
                )
                verify_client_pack_complete(pack)
            except (
                StoryEditorError,
                V8CompileError,
                ActiveSpeakerError,
                DeliveryPackError,
                AudioCraftError,
                VisualSaliencyError,
                EditorialVerificationError,
                OtioAdapterError,
            ) as exc:
                _cleanup_temp_overlay(compile_res_opt)
                if new_broll_ids:
                    with used_broll_lock:
                        for aid in new_broll_ids:
                            used_broll_asset_ids.discard(aid)
                if cancel_event is not None and cancel_event.is_set():
                    _cleanup_clip_sidecars(out_dir, clip_id)
                    return None, None, set()
                if not cfg.overgenerate_candidates:
                    _cleanup_clip_sidecars(out_dir, clip_id)
                    raise V8EpisodeError(
                        f"V10.2 semantic compile failed for {raw_recipe.story_id}: {exc}"
                    ) from exc
                q_dir = out_dir / "quarantine"
                q_dir.mkdir(parents=True, exist_ok=True)
                candidate_key = f"cand-{cand_idx:02d}-{_safe_media_id(raw_recipe.story_id[:64])}"
                evidence = []
                moved_paths: set[Path] = set()
                for suffix in (
                    ".v8.mp4",
                    ".v8.clean.mp4",
                    ".v8.overlay.mov",
                    ".v8.ass",
                    ".v8.srt",
                    ".v8.edl",
                    ".v8.otio",
                    ".v8.cover.png",
                    ".v8.social.zip",
                    ".words.json",
                    ".director.json",
                    ".grill.json",
                    ".saliency.json",
                    ".visual.json",
                    ".editorial_plan.json",
                    ".camera_plan.json",
                ):
                    partial = out_dir / f"{clip_id}{suffix}"
                    if partial.is_file():
                        target = q_dir / f"{candidate_key}{suffix}"
                        partial.replace(target)
                        moved_paths.add(partial)
                        evidence.append(target.name)
                # Also quarantine localized sidecars (e.g. {clip_id}.ar.srt, {clip_id}.en.mp4).
                for extra_partial in _iter_clip_sidecars(out_dir, clip_id):
                    if extra_partial in moved_paths:
                        continue
                    rel_suffix = extra_partial.name[len(clip_id) :]
                    target = q_dir / f"{candidate_key}{rel_suffix}"
                    extra_partial.replace(target)
                    evidence.append(target.name)
                q_record = {
                    "candidate_index": cand_idx,
                    "evidence_files": evidence,
                    "story_id": raw_recipe.story_id,
                    "clip_id": clip_id,
                    "hook_title_ckb": raw_recipe.hook_title_ckb,
                    "error": str(exc),
                }
                write_text_atomic(
                    q_dir / f"{candidate_key}.quarantine.json",
                    json.dumps(q_record, ensure_ascii=False, indent=2) + "\n",
                )
                return None, q_record, set()

            item = V8EpisodeClipItem(
                rank=slot_rank,
                clip_id=clip_id,
                sentence_indices=tuple(range(len(compiled.assembly_spans))),
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                discovery_score=round(float(verified_recipe.viral_score), 4),
                discovery_reason=reason,
                editorial_reason=verified_recipe.rationale_ckb,
                source_quotes=_quote_source_spans(
                    words,
                    [(sp.source_in_ms, sp.source_out_ms) for sp in compiled.assembly_spans],
                    original_words,
                ),
                compile_result=compile_res,
                delivery_pack=pack,
                wall_time_s=round(time.monotonic() - clip_t0, 3),
                research_metrics=_extract_research_metrics(
                    compile_res, verified_recipe=verified_recipe
                ),
            )
            return item, None, new_broll_ids

        # Bounded sliding-window producer/consumer pool (no lockstep batch barrier) with
        # deterministic candidate-rank output ordering; sequential fallback for workers=1/tests.
        use_parallel_pipeline = (
            effective_pipeline_workers > 1
            and clip_compiler is None
            and compile_v8_clip is _REAL_COMPILE_V8_CLIP
            and cfg.max_clips > 1
        )
        aborted = False
        try:
            if use_parallel_pipeline:
                accepted_by_cand: dict[int, V8EpisodeClipItem] = {}
                accepted_broll_by_cand: dict[int, set[str]] = {}
                quarantined_by_cand: dict[int, dict[str, Any]] = {}
                cand_cancel_events: dict[int, threading.Event] = {}
                in_flight: dict[
                    Future[tuple[V8EpisodeClipItem | None, dict[str, Any] | None, set[str]]],
                    int,
                ] = {}
                next_cand_idx = 0
                next_slot_id = 1
                max_workers = min(effective_pipeline_workers, len(recipes))
                reserve_headroom = min(max_workers - 1, 2) if cfg.overgenerate_candidates else 0
                pipe_pool = ThreadPoolExecutor(max_workers=max_workers)
                try:

                    def _cancel_surplus_in_flight() -> None:
                        if len(accepted_by_cand) < cfg.max_clips:
                            return
                        cutoff_cand = sorted(accepted_by_cand)[cfg.max_clips - 1]
                        for infl_fut, infl_c in list(in_flight.items()):
                            if infl_c > cutoff_cand:
                                ev = cand_cancel_events.get(infl_c)
                                if ev is not None:
                                    ev.set()
                                if infl_fut.cancel():
                                    in_flight.pop(infl_fut, None)

                    def _refill_window() -> None:
                        nonlocal next_cand_idx, next_slot_id
                        if len(accepted_by_cand) >= cfg.max_clips:
                            return
                        target_in_play = cfg.max_clips + reserve_headroom
                        while (
                            not abort_event.is_set()
                            and len(in_flight) < max_workers
                            and (len(accepted_by_cand) + len(in_flight)) < target_in_play
                            and next_cand_idx < len(recipes)
                        ):
                            c_i = next_cand_idx + 1
                            rec_i = recipes[next_cand_idx]
                            s_rank = next_slot_id
                            next_cand_idx += 1
                            next_slot_id += 1
                            c_ev = threading.Event()
                            cand_cancel_events[c_i] = c_ev
                            fut = pipe_pool.submit(
                                _compile_one_semantic_candidate, c_i, rec_i, s_rank, c_ev
                            )
                            in_flight[fut] = c_i

                    _refill_window()
                    while in_flight:
                        done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                        for fut in done_futs:
                            c_i = in_flight.pop(fut)
                            item_res, q_rec, new_ids = fut.result()
                            if q_rec is not None:
                                quarantined_by_cand[c_i] = q_rec
                            elif item_res is not None:
                                with used_broll_lock:
                                    used_broll_asset_ids.update(new_ids)
                                accepted_by_cand[c_i] = item_res
                                accepted_broll_by_cand[c_i] = set(new_ids)
                                if on_progress is not None:
                                    done_n = min(len(accepted_by_cand), cfg.max_clips)
                                    done_pct = 35 + int(done_n / max(1, cfg.max_clips) * 55)
                                    with progress_lock:
                                        on_progress(
                                            f"v8_clip_{done_n}_of_{cfg.max_clips}",
                                            "completed",
                                            done_pct,
                                        )
                        _cancel_surplus_in_flight()
                        _refill_window()
                except BaseException:
                    aborted = True
                    abort_event.set()
                    prep_stop_event.set()
                    for ev in cand_cancel_events.values():
                        ev.set()
                    for pending_fut in list(in_flight):
                        pending_fut.cancel()
                    raise
                finally:
                    pipe_pool.shutdown(wait=not aborted, cancel_futures=True)

                sorted_accepted = sorted(accepted_by_cand)
                kept_cands = sorted_accepted[: cfg.max_clips]
                surplus_cands = sorted_accepted[cfg.max_clips :]
                if surplus_cands:
                    kept_broll_ids: set[str] = set()
                    for kc in kept_cands:
                        kept_broll_ids.update(accepted_broll_by_cand.get(kc, ()))
                    for sc in surplus_cands:
                        surplus_item = accepted_by_cand[sc]
                        _cleanup_clip_sidecars(out_dir, surplus_item.clip_id)
                        _cleanup_temp_overlay(surplus_item.compile_result)
                        surplus_ids = accepted_broll_by_cand.get(sc, set()) - kept_broll_ids
                        if surplus_ids:
                            with used_broll_lock:
                                for aid in surplus_ids:
                                    used_broll_asset_ids.discard(aid)

                for c_i in sorted(quarantined_by_cand):
                    quarantined_items.append(quarantined_by_cand[c_i])
                for final_rank, c_i in enumerate(kept_cands, start=1):
                    item_res = accepted_by_cand[c_i]
                    if item_res.rank != final_rank:
                        item_res = dataclasses.replace(item_res, rank=final_rank)
                    sem_items.append(item_res)
            else:
                cand_cursor = 0
                while len(sem_items) < cfg.max_clips and cand_cursor < len(recipes):
                    c_i = cand_cursor + 1
                    rec_i = recipes[cand_cursor]
                    s_rank = len(sem_items) + 1
                    item_res, q_rec, new_ids = _compile_one_semantic_candidate(c_i, rec_i, s_rank)
                    cand_cursor += 1
                    if q_rec is not None:
                        quarantined_items.append(q_rec)
                        continue
                    if item_res is not None:
                        with used_broll_lock:
                            used_broll_asset_ids.update(new_ids)
                        final_rank = len(sem_items) + 1
                        if item_res.rank != final_rank:
                            item_res = dataclasses.replace(item_res, rank=final_rank)
                        sem_items.append(item_res)
                        if on_progress is not None:
                            done_pct = 35 + int(len(sem_items) / max(1, cfg.max_clips) * 55)
                            with progress_lock:
                                on_progress(
                                    f"v8_clip_{final_rank}_of_{cfg.max_clips}",
                                    "completed",
                                    done_pct,
                                )
        except BaseException:
            aborted = True
            prep_stop_event.set()
            raise
        finally:
            prep_stop_event.set()
            if prep_pool is not None:
                prep_pool.shutdown(wait=not aborted, cancel_futures=True)

        if not sem_items:
            summary = "; ".join(f"{q['story_id']}: {q['error']}" for q in quarantined_items)
            raise V8EpisodeError(
                f"All {len(recipes)} semantic multi-cut candidates were quarantined: {summary}"
            )

        total_wall_s = round(time.monotonic() - t0, 3)
        all_grills_passed = bool(sem_items) and all(item.grill_passed is True for item in sem_items)
        review_html_path = write_client_review_html(
            [item.delivery_pack for item in sem_items],
            out_dir / "client-review.html",
            episode_title=f"HawEdit {HAWEDIT_ENGINE_VERSION} — {source.stem}",
            source_name=source.name,
            director_backend=cfg.director,
            total_wall_s=total_wall_s,
            style_preset=cfg.style_preset,
        )
        episode_json_path = out_dir / "episode.v8.json"
        result = V8EpisodeResult(
            media_id=media_id,
            source_mp4=source,
            out_dir=out_dir,
            transcript_path=resolved_transcript_path,
            director=cfg.director,
            clips=tuple(sem_items),
            episode_json_path=episode_json_path,
            review_html_path=review_html_path,
            total_wall_s=total_wall_s,
            all_grills_passed=all_grills_passed,
            quarantined=tuple(quarantined_items),
        )
        payload = result.to_dict()
        payload["config"] = cfg.to_dict()
        write_text_atomic(
            episode_json_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
        return result

    use_reserves = (
        sentence_ranges is None and cfg.director == "offline" and cfg.overgenerate_candidates
    )
    selected_arcs: tuple[tuple[tuple[int, ...], float, str], ...]
    if sentence_ranges is not None:
        if not sentence_ranges:
            raise V8EpisodeError("sentence_ranges override cannot be empty")
        validated_arcs: list[tuple[tuple[int, ...], float, str]] = []
        for idx_group in sentence_ranges:
            ordered = tuple(sorted(dict.fromkeys(int(i) for i in idx_group)))
            if not ordered:
                raise V8EpisodeError("Empty range inside sentence_ranges")
            for idx in ordered:
                if not (0 <= idx < len(all_sentences)):
                    raise V8EpisodeError(
                        f"Sentence index {idx} out of range (0..{len(all_sentences) - 1})"
                    )
            validated_arcs.append(
                (ordered, 1.0, f"explicit sentence range s{ordered[0]}..s{ordered[-1]}")
            )
        selected_arcs = tuple(validated_arcs)
    elif cfg.director == "gemini":
        selected_arcs = _discover_arcs_gemini_path_a(
            media_id=media_id,
            words=words,
            sentences=discovery_sentences,
            audio_wav_path=resolved_wav_path,
            cfg=cfg,
            gemini_discoverer=gemini_discoverer,
            language=resolved_lang,
        )
    else:
        if resolved_wav_path is None:
            ffmpeg_bin = cfg.ffmpeg or find_ffmpeg()
            if ffmpeg_bin is None:
                raise V8EpisodeError(
                    "No ffmpeg binary available to extract Stage 0 WAV for offline arc discovery"
                )
            work_dir.mkdir(parents=True, exist_ok=True)
            audio_extract_src = (
                episode_proxy.episode_wav_48k
                if (episode_proxy is not None and episode_proxy.episode_wav_48k.is_file())
                else source
            )
            resolved_wav_path = extract_audio(
                audio_extract_src,
                work_dir / "audio.wav",
                ffmpeg=ffmpeg_bin,
                normalize=transcript_path is None,
            )
        effective_max_dur_ms = (
            max(cfg.max_duration_ms, 95_000) if cfg.condense else cfg.max_duration_ms
        )
        selected_arcs = discover_viral_arcs_offline(
            discovery_sentences,
            resolved_wav_path,
            max_clips=cfg.max_clips * 2 if use_reserves else cfg.max_clips,
            min_duration_ms=cfg.min_duration_ms,
            max_duration_ms=effective_max_dur_ms,
            min_separation_ms=cfg.min_separation_ms,
            language=resolved_lang,
            condense_target_max_ms=cfg.max_duration_ms if cfg.condense else None,
        )

    # 3. Compile every selected arc & publish its verified ClientDeliveryPack.
    compiler_fn = clip_compiler if clip_compiler is not None else compile_v8_clip
    legacy_source_ms: int | None = None
    if episode_proxy is not None:
        legacy_source_ms = episode_proxy.duration_ms
    elif clip_compiler is None:
        ffmpeg_bin = ffmpeg_bin_top
        if ffmpeg_bin is not None:
            legacy_source_ms = probe_duration_ms(source, ffmpeg_bin)
    items: list[V8EpisodeClipItem] = []
    used_broll_legacy: set[str] = set()
    used_broll_legacy_lock = threading.Lock()
    progress_lock_legacy = threading.Lock()
    cuda_gpus_legacy = detect_cuda_gpu_indices()
    legacy_nvenc_sem = threading.Semaphore(max(3, len(cuda_gpus_legacy) * 3))
    eff_legacy_workers = (
        4
        if (
            len(cuda_gpus_legacy) >= 2
            and cfg.pipeline_workers == 3
            and not cfg._pipeline_workers_explicit
        )
        else cfg.pipeline_workers
    )
    abort_legacy_event = threading.Event()

    rejected: list[dict[str, Any]] = []
    total_arcs = min(cfg.max_clips, len(selected_arcs)) if use_reserves else len(selected_arcs)

    def _cleanup_legacy_sidecars(cid: str) -> None:
        if not out_dir.is_dir():
            return
        prefix = f"{cid}."
        for partial in sorted(
            p for p in out_dir.iterdir() if p.is_file() and p.name.startswith(prefix)
        ):
            partial.unlink(missing_ok=True)

    def _cleanup_legacy_overlay(compile_res_obj: V8CompileResult | None) -> None:
        if compile_res_obj is None:
            return
        ov_p = compile_res_obj.subtitles.overlay_path
        if ov_p is not None and ov_p.is_file():
            ov_p.unlink(missing_ok=True)
            overlay_band_metadata_path(ov_p).unlink(missing_ok=True)

    def _compile_one_legacy_candidate(
        candidate_index: int,
        arc: tuple[tuple[int, ...], float, str],
        slot_rank: int,
        cancel_event: threading.Event | None = None,
    ) -> tuple[V8EpisodeClipItem | None, dict[str, Any] | None, set[str]]:
        def _is_cancelled() -> bool:
            return abort_legacy_event.is_set() or (
                cancel_event is not None and cancel_event.is_set()
            )

        if _is_cancelled():
            return None, None, set()
        sent_indices, score, reason = arc
        clip_t0 = time.monotonic()
        if on_progress is not None:
            start_pct = min(90, 35 + int(((candidate_index - 1) / max(1, len(selected_arcs))) * 55))
            with progress_lock_legacy:
                on_progress(f"v8_clip_{slot_rank}_of_{total_arcs}", "started", start_pct)
        selected_sentences = tuple(discovery_sentences[idx] for idx in sent_indices)
        span_words = tuple(w for s in selected_sentences for w in s.words)
        clip_in_ms = max(0, span_words[0].start_ms - 120)
        raw_clip_out_ms = span_words[-1].end_ms + 180
        clip_id = f"{media_id}-r{slot_rank:02d}-s{sent_indices[0]}-{sent_indices[-1]}"
        legacy_gpu_idx = (
            cuda_gpus_legacy[candidate_index % len(cuda_gpus_legacy)]
            if len(cuda_gpus_legacy) >= 2
            else None
        )
        compile_res_opt: V8CompileResult | None = None
        new_broll_ids: set[str] = set()
        is_speculative_reserve = bool(use_reserves and candidate_index > cfg.max_clips)

        def _rollback_legacy_broll() -> None:
            if new_broll_ids:
                with used_broll_legacy_lock:
                    for aid in new_broll_ids:
                        used_broll_legacy.discard(aid)

        def _legacy_rej_record(err_msg: str, out_ms_val: int) -> dict[str, Any]:
            return {
                "candidate_index": candidate_index,
                "clip_id": clip_id,
                "clip_in_ms": clip_in_ms,
                "clip_out_ms": out_ms_val,
                "error": err_msg,
            }

        clip_out_ms = raw_clip_out_ms
        try:
            if legacy_source_ms is not None:
                clip_out_ms = min(legacy_source_ms, raw_clip_out_ms)
                if clip_out_ms <= clip_in_ms:
                    raise V8EpisodeError(
                        f"Selected span [{clip_in_ms}, {raw_clip_out_ms}] exceeds source duration "
                        f"{legacy_source_ms} ms"
                    )
            try:
                clip_words = rebase_words_to_clip(
                    span_words, clip_in_ms=clip_in_ms, clip_out_ms=clip_out_ms
                )
            except V8CompileError as exc:
                raise V8EpisodeError(
                    f"Selected span [{clip_in_ms}, {clip_out_ms}] has no usable words: {exc}"
                ) from exc
            clamped_selected_sentences = tuple(
                Sentence(words=cw, complete=sent.complete)
                for sent in selected_sentences
                if (
                    cw := tuple(
                        Word(w=w.w, start_ms=ws, end_ms=we, conf=w.conf)
                        for w in sent.words
                        if w.end_ms > clip_in_ms
                        and w.start_ms < clip_out_ms
                        and (we := min(clip_out_ms, w.end_ms)) > (ws := max(clip_in_ms, w.start_ms))
                    )
                )
            )
            with used_broll_legacy_lock:
                excluded_snapshot = frozenset(used_broll_legacy)
            compile_cfg_legacy = _build_compile_config(
                cfg,
                resolved_language=resolved_lang,
                episode_proxy=episode_proxy,
                exclude_broll_asset_ids=excluded_snapshot,
                render_semaphore=(legacy_nvenc_sem if eff_legacy_workers > 1 else None),
                shared_used_broll_ids=used_broll_legacy,
                shared_used_broll_lock=used_broll_legacy_lock,
                gpu_index=legacy_gpu_idx,
            )
            compile_res = compiler_fn(
                source_mp4=source,
                clip_id=clip_id,
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                words=clip_words,
                out_dir=out_dir,
                config=compile_cfg_legacy,
                source_sentences=clamped_selected_sentences,
            )
            compile_res_opt = compile_res
            new_broll_ids = _collect_clip_broll_ids(compile_res, out_dir)
            if _is_cancelled():
                _cleanup_legacy_sidecars(clip_id)
                _cleanup_legacy_overlay(compile_res)
                _rollback_legacy_broll()
                return None, None, set()
            pack = write_client_delivery_pack(
                compile_res,
                source_mp4=source,
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                fps=compile_res.effective_fps,
                media_id=media_id,
                hook_title_ckb=compile_res.script.hook_title_ckb,
                cold_open_end_ms=compile_res.cold_open_end_ms,
                post_cta=(cfg.end_card_title_ckb, cfg.end_card_subtitle_ckb, cfg.end_card_handle),
                subtitle_languages=cfg.subtitle_languages,
                dub_languages=cfg.dub_languages,
                translation_model=cfg.translation_model,
                translation_backend=(
                    "gemini"
                    if (cfg.director == "gemini" and not cfg.confidential)
                    else "local-omni"
                ),
                retained_intervals_ms=compile_res.retained_intervals_ms,
                keep_overlay=cfg.keep_overlay,
                ffmpeg=cfg.ffmpeg,
                cover_extractor=cover_extractor,
                platform_profile=cfg.platform_profile,
            )
            verify_client_pack_complete(pack)
        except ReelQualityError as exc:
            _cleanup_legacy_sidecars(clip_id)
            _cleanup_legacy_overlay(compile_res_opt)
            _rollback_legacy_broll()
            if cancel_event is not None and cancel_event.is_set():
                return None, None, set()
            if not use_reserves:
                raise
            return None, _legacy_rej_record(str(exc), clip_out_ms), set()
        except (DeliveryPackError, V8CompileError) as exc:
            _cleanup_legacy_sidecars(clip_id)
            _cleanup_legacy_overlay(compile_res_opt)
            _rollback_legacy_broll()
            if cancel_event is not None and cancel_event.is_set():
                return None, None, set()
            if is_speculative_reserve:
                return None, _legacy_rej_record(str(exc), clip_out_ms), set()
            if isinstance(exc, DeliveryPackError):
                raise V8EpisodeError(f"Delivery pack failed for {clip_id}: {exc}") from exc
            raise

        item = V8EpisodeClipItem(
            rank=slot_rank,
            clip_id=clip_id,
            sentence_indices=sent_indices,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            discovery_score=score,
            discovery_reason=reason,
            editorial_reason=reason,
            source_quotes=_quote_source_spans(
                words,
                compile_res.retained_intervals_ms or ((clip_in_ms, clip_out_ms),),
                original_words,
            ),
            compile_result=compile_res,
            delivery_pack=pack,
            wall_time_s=round(time.monotonic() - clip_t0, 3),
            research_metrics=_extract_research_metrics(compile_res),
        )
        return item, None, new_broll_ids

    use_parallel_legacy = (
        eff_legacy_workers > 1
        and clip_compiler is None
        and compile_v8_clip is _REAL_COMPILE_V8_CLIP
        and len(selected_arcs) > 1
        and cfg.max_clips > 1
    )
    if use_parallel_legacy:
        accepted_legacy_by_cand: dict[int, V8EpisodeClipItem] = {}
        accepted_legacy_broll: dict[int, set[str]] = {}
        rejected_legacy_by_cand: dict[int, dict[str, Any]] = {}
        legacy_cancel_events: dict[int, threading.Event] = {}
        legacy_in_flight: dict[
            Future[tuple[V8EpisodeClipItem | None, dict[str, Any] | None, set[str]]],
            int,
        ] = {}
        next_arc_idx = 0
        next_legacy_slot = 1
        max_legacy_workers = min(eff_legacy_workers, len(selected_arcs))
        legacy_reserve_headroom = min(max_legacy_workers - 1, 2) if use_reserves else 0
        legacy_aborted = False
        legacy_pool = ThreadPoolExecutor(max_workers=max_legacy_workers)
        try:

            def _cancel_surplus_legacy() -> None:
                if len(accepted_legacy_by_cand) < cfg.max_clips:
                    return
                cutoff_c = sorted(accepted_legacy_by_cand)[cfg.max_clips - 1]
                for infl_fut, infl_c in list(legacy_in_flight.items()):
                    if infl_c > cutoff_c:
                        ev = legacy_cancel_events.get(infl_c)
                        if ev is not None:
                            ev.set()
                        if infl_fut.cancel():
                            legacy_in_flight.pop(infl_fut, None)

            def _refill_legacy_window() -> None:
                nonlocal next_arc_idx, next_legacy_slot
                if use_reserves and len(accepted_legacy_by_cand) >= cfg.max_clips:
                    return
                target_in_play = (
                    cfg.max_clips + legacy_reserve_headroom if use_reserves else len(selected_arcs)
                )
                while (
                    not abort_legacy_event.is_set()
                    and len(legacy_in_flight) < max_legacy_workers
                    and (len(accepted_legacy_by_cand) + len(legacy_in_flight)) < target_in_play
                    and next_arc_idx < len(selected_arcs)
                ):
                    c_i = next_arc_idx + 1
                    arc_i = selected_arcs[next_arc_idx]
                    s_rank = next_legacy_slot
                    next_arc_idx += 1
                    next_legacy_slot += 1
                    c_ev = threading.Event()
                    legacy_cancel_events[c_i] = c_ev
                    fut = legacy_pool.submit(
                        _compile_one_legacy_candidate, c_i, arc_i, s_rank, c_ev
                    )
                    legacy_in_flight[fut] = c_i

            _refill_legacy_window()
            while legacy_in_flight:
                done_futs, _ = wait(legacy_in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    c_i = legacy_in_flight.pop(fut)
                    item_res, rej_rec, new_ids = fut.result()
                    if rej_rec is not None:
                        rejected_legacy_by_cand[c_i] = rej_rec
                    elif item_res is not None:
                        with used_broll_legacy_lock:
                            used_broll_legacy.update(new_ids)
                        accepted_legacy_by_cand[c_i] = item_res
                        accepted_legacy_broll[c_i] = set(new_ids)
                        if on_progress is not None:
                            done_n = min(len(accepted_legacy_by_cand), total_arcs)
                            done_pct = 35 + int((done_n / max(1, total_arcs)) * 55)
                            with progress_lock_legacy:
                                on_progress(
                                    f"v8_clip_{done_n}_of_{total_arcs}", "completed", done_pct
                                )
                if use_reserves:
                    _cancel_surplus_legacy()
                _refill_legacy_window()
        except BaseException:
            legacy_aborted = True
            abort_legacy_event.set()
            for ev in legacy_cancel_events.values():
                ev.set()
            for pending_fut in list(legacy_in_flight):
                pending_fut.cancel()
            raise
        finally:
            legacy_pool.shutdown(wait=not legacy_aborted, cancel_futures=True)

        sorted_acc = sorted(accepted_legacy_by_cand)
        kept_legacy = sorted_acc[: cfg.max_clips] if use_reserves else sorted_acc
        surplus_legacy = sorted_acc[cfg.max_clips :] if use_reserves else []
        if surplus_legacy:
            kept_broll: set[str] = set()
            for kc in kept_legacy:
                kept_broll.update(accepted_legacy_broll.get(kc, ()))
            for sc in surplus_legacy:
                surplus_item = accepted_legacy_by_cand[sc]
                _cleanup_legacy_sidecars(surplus_item.clip_id)
                _cleanup_legacy_overlay(surplus_item.compile_result)
                surplus_ids = accepted_legacy_broll.get(sc, set()) - kept_broll
                if surplus_ids:
                    with used_broll_legacy_lock:
                        for aid in surplus_ids:
                            used_broll_legacy.discard(aid)

        for c_i in sorted(rejected_legacy_by_cand):
            rejected.append(rejected_legacy_by_cand[c_i])
        for final_rank, c_i in enumerate(kept_legacy, start=1):
            item_res = accepted_legacy_by_cand[c_i]
            if item_res.rank != final_rank:
                item_res = dataclasses.replace(item_res, rank=final_rank)
            items.append(item_res)
    else:
        for candidate_index, arc in enumerate(selected_arcs, start=1):
            if use_reserves and len(items) >= cfg.max_clips:
                break
            rank = len(items) + 1
            item_res, rej_rec, new_ids = _compile_one_legacy_candidate(candidate_index, arc, rank)
            if rej_rec is not None:
                rejected.append(rej_rec)
                continue
            if item_res is not None:
                with used_broll_legacy_lock:
                    used_broll_legacy.update(new_ids)
                if on_progress is not None:
                    done_pct = 35 + int((rank / max(1, total_arcs)) * 55)
                    on_progress(f"v8_clip_{rank}_of_{total_arcs}", "completed", done_pct)
                items.append(item_res)

    if not items:
        raise V8EpisodeError(f"No accepted clips. Quality results: {rejected!r}")
    total_wall_s = round(time.monotonic() - t0, 3)
    all_grills_passed = bool(items) and all(item.grill_passed is True for item in items)

    # 4. Generate client-review.html & episode.v8.json atomically.
    review_html_path = write_client_review_html(
        [item.delivery_pack for item in items],
        out_dir / "client-review.html",
        episode_title=f"HawEdit {HAWEDIT_ENGINE_VERSION} — {source.stem}",
        source_name=source.name,
        director_backend=cfg.director,
        total_wall_s=total_wall_s,
        style_preset=cfg.style_preset,
    )

    episode_json_path = out_dir / "episode.v8.json"
    result = V8EpisodeResult(
        media_id=media_id,
        source_mp4=source,
        out_dir=out_dir,
        transcript_path=resolved_transcript_path,
        director=cfg.director,
        clips=tuple(items),
        episode_json_path=episode_json_path,
        review_html_path=review_html_path,
        total_wall_s=total_wall_s,
        all_grills_passed=all_grills_passed,
        quarantined=tuple(rejected),
    )
    payload = result.to_dict()
    payload["config"] = cfg.to_dict()
    write_text_atomic(
        episode_json_path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )
    return result
