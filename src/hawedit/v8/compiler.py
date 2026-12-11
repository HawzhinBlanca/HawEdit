"""HawEdit V8 lean clip compiler & Watch-Before-Ship orchestrator (D-382..D-386)."""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import math
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, Literal, Protocol, TypeVar

from hawedit import measure as _measure
from hawedit.assembly import AssemblySpan, plan_viral_story_cut
from hawedit.atomic_fs import cached_file_sha256, replace_atomic, write_text_atomic
from hawedit.audio_craft import CutPickerMode, SpeechRescueMode, SpeechRescueReport
from hawedit.audio_signals import (
    detect_laughter_and_reaction_spans,
    detect_voiced_hesitation_spans,
)
from hawedit.boundary import Boundary
from hawedit.brand import BrandKit, ProgressBarConfig
from hawedit.caption_polish import repair_kurdish_asr_orthography
from hawedit.captions import find_ffmpeg
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance, Qc
from hawedit.ingest import probe_duration_ms, probe_stream
from hawedit.normalize import normalize_sorani
from hawedit.placement_optimizer import PLATFORM_UI_EXCLUSIONS, PlatformProfile
from hawedit.render import (
    BRollItem,
    Encoder,
    LoudnessStats,
    Reframe,
    assert_asset_provenance,
    deliverable_video_args,
    frame_rate,
    render_clip,
    resolve_encoder,
    vertical_crop_size,
    vertical_framing,
)
from hawedit.sentences import Sentence, segment_sentences
from hawedit.silence import (
    KURDISH_FILLER_TOKENS,
    SilencePlan,
    plan_silence_tightening,
    remap_timestamp,
    tighten_ctc_word_onsets,
)
from hawedit.transcripts import AsrProvenance, Word, validate_media_id
from hawedit.v8.asd import (
    ActiveSpeakerError,
    ActiveSpeakerScore,
    FaceDetectionFrame,
    LockedShotCrop,
    compute_locked_shot_crops,
    cuda_onnx_available,
    detect_exact_assembled_cuts_ms,
    detect_exact_shot_cuts_ms,
    locked_crops_to_render_inputs,
    measure_crop_stability,
    preflight_asd_onnx,
    score_active_speakers,
    snap_locked_crops_to_cuts,
)
from hawedit.v8.broll import (
    DEFAULT_BROLL_CACHE_DIR,
    broll_asset_id,
    extract_english_stat_interrupts,
    extract_kurdish_insight_callouts,
    extract_kurdish_stat_interrupts,
    resolve_visual_cues_to_broll,
)
from hawedit.v8.color_harmony import VALID_LUT_INTERPS
from hawedit.v8.director import (
    DirectorUnavailable,
    LocalDirectorModality,
    OfflineRestrainedDirector,
    _compute_word_energy_zscores,
    _sanitize_local_cuts,
    _sanitize_local_word_repairs,
    create_director_brain,
    critique_rendered_clip,
)
from hawedit.v8.episode_proxy import EpisodeMediaProxy, EpisodeProxyError, slice_proxy_spans_fast
from hawedit.v8.face_occlusion import (
    SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX,
    audit_overlay_face_occlusion,
    classify_double_cut_causes,
    defer_split_windows_past_hook,
    synthesize_dual_pane_face_boxes,
)
from hawedit.v8.hyperframes_subs import render_hyperframes_overlay_video
from hawedit.v8.lang_profile import detect_transcript_language, get_language_profile
from hawedit.v8.schema import (
    CAMERA_MAX_SCALE,
    CAMERA_MIN_SCALE,
    CAPTION_MAX_SHORT_3_CHARS,
    CameraMove,
    CaptionBeat,
    CritiqueVerdict,
    DirectorScript,
    DirectorScriptError,
    VisualInterrupt,
    WordRepair,
    compile_restrained_camera_filter,
    extract_native_punch_ins,
    max_camera_moves_for_duration,
    snap_camera_moves_to_cuts,
    validate_director_script,
)
from hawedit.v8.story_editor import (
    VisualCue,
    _is_laughter_token,
    _source_quote_hook,
    snap_cut_to_rms_valley,
)
from hawedit.v8.styles import ClientStylePreset, get_client_style_preset
from hawedit.v8.tiktok_subs import (
    END_CARD_DURATION_MS,
    VISUAL_INTERRUPT_CHEST_Y_PX,
    VISUAL_INTERRUPT_MIN_START_MS,
    VISUAL_INTERRUPT_TOP_Y_PX,
    TikTokSubtitleError,
    ViralCaptionChunk,
    build_viral_tiktok_ass,
    dedup_proclitic_stutter_words_with_index_map,
    overlay_band_metadata_path,
    pace_viral_captions,
    read_overlay_band_metadata,
    render_tiktok_overlay_video,
    resolve_speaker_bio_window_ms,
)
from hawedit.v8.visual_aware import (
    ShotVisualProfile,
    VisualAwareError,
    VlmBackend,
    analyze_shot_visual_profiles,
    apply_visual_groundings_to_profiles,
    choreograph_cut_covers,
    detect_true_camera_angle_cuts_ms,
    format_visual_groundings_for_director,
    preflight_local_video_awareness,
    protect_visual_gestures_in_cuts,
    resolve_vlm_backend,
    run_local_video_awareness,
)

__all__ = [
    "MAX_CRITIQUE_REVISIONS",
    "PATCHABLE_DIRECTOR_FIELDS",
    "VMAF_MIN_SCORE",
    "CachedDirectorScriptBrain",
    "CameraPlannerMode",
    "CutPickerMode",
    "DefaultV8ActiveSpeakerTracker",
    "DefaultV8ClipRenderer",
    "DefaultV8SubtitleRenderer",
    "DirectorBackend",
    "ExportMasterResult",
    "LockedCropWindow",
    "PlatformProfile",
    "RemuxSubsResult",
    "RenderTier",
    "SubtitleArtifact",
    "SubtitleEngine",
    "V8ActiveSpeakerTrackerProtocol",
    "V8ClipRendererProtocol",
    "V8CompileConfig",
    "V8CompileError",
    "V8CompileResult",
    "V8DirectorProtocol",
    "V8SubtitleRendererProtocol",
    "VideoGrillReport",
    "apply_critique_patch",
    "apply_word_repairs",
    "apply_word_repairs_with_index_map",
    "compile_v8_clip",
    "composite_subtitle_overlay_onto_clean_base",
    "export_v8_clip_master",
    "export_v8_editorial_artifacts",
    "grill_rendered_v8_video",
    "load_transcript_words",
    "measure_audio_seam_clicks_db",
    "measure_clip_vmaf",
    "measure_subtitle_cps",
    "parse_sentence_indices",
    "parse_word_fix_specs",
    "rebase_words_to_clip",
    "remap_caption_beats_after_repairs",
    "remux_v8_clip_subtitles",
    "select_clip_span_from_sentences",
]

DirectorBackend = Literal["gemini", "local-omni", "offline"]
SubtitleEngine = Literal["skia", "libass", "hyperframes"]
CameraPlannerMode = Literal["locked", "semi-markov"]
RenderTier = Literal["draft", "master"]
_T = TypeVar("_T")

_DIRECTOR_BACKENDS: Final[frozenset[str]] = frozenset({"gemini", "local-omni", "offline"})
_SUBTITLE_ENGINES: Final[frozenset[str]] = frozenset({"skia", "libass", "hyperframes"})
_RENDER_TIERS: Final[frozenset[str]] = frozenset({"draft", "master"})
_LOCAL_MODALITIES: Final[frozenset[str]] = frozenset({"omni", "vision", "text"})
_CUT_PICKER_MODES: Final[frozenset[str]] = frozenset({"stock", "guarded", "unrestricted"})
_CAMERA_PLANNERS: Final[frozenset[str]] = frozenset({"locked", "semi-markov"})
_PLATFORM_PROFILES: Final[frozenset[str]] = frozenset({"reels", "tiktok", "shorts", "generic"})
MAX_CRITIQUE_REVISIONS: Final[int] = 1
VMAF_MIN_SCORE: Final[float] = 90.0
PATCHABLE_DIRECTOR_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "hook_title_ckb",
        "word_repairs",
        "cuts",
        "camera_moves",
        "caption_beats",
        "visual_interrupts",
        "cold_open_span_ms",
    }
)
_SENTENCE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[sS]?(\d+)(?:-(\d+))?$")
_SILENCE_START_RE: Final[re.Pattern[str]] = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE: Final[re.Pattern[str]] = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)")
_FLAT_FACTOR_RE: Final[re.Pattern[str]] = re.compile(
    r"Flat factor:\s*([0-9]+(?:\.[0-9]+)?|nan|inf)", re.IGNORECASE
)
_PEAK_LEVEL_DB_RE: Final[re.Pattern[str]] = re.compile(
    r"Peak level dB:\s*(-?[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE
)
_LOUDNORM_I_RE: Final[re.Pattern[str]] = re.compile(r'"input_i"\s*:\s*"?(-?[0-9]+(?:\.[0-9]+)?)"?')
_LOUDNORM_LRA_RE: Final[re.Pattern[str]] = re.compile(
    r'"input_lra"\s*:\s*"?(-?[0-9]+(?:\.[0-9]+)?)"?'
)
_SRT_TIMECODE_RE: Final[re.Pattern[str]] = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)
_SUB_MARKUP_RE: Final[re.Pattern[str]] = re.compile(
    r"\{[^}]*\}|<[^>]*>|[\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)
_SEAM_CLICK_MIN_DB: Final[float] = 18.0
_SEAM_CLICK_MIN_JUMP: Final[float] = 0.18 * 32767.0
_ARABIC_KURDISH_RE: Final[re.Pattern[str]] = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]"
)
_GRILL_CUT_MAD_THRESHOLD: Final[float] = 18.0
_GRILL_TRAILING_WINDOW_S: Final[float] = 0.80
_GRILL_SCAN_W: Final[int] = 135
_GRILL_SCAN_H: Final[int] = 240
_GRILL_MIN_SUBTITLE_CUE_MS: Final[int] = 160
_GRILL_MAX_SUBTITLE_CPS: Final[float] = 45.0
_DEFAULT_PROGRESS_BAR_COLOR: Final[str] = "#FFD700"
_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[3]
_DEFAULT_FONTS_DIR: Final[Path] = _REPO_ROOT / "assets" / "fonts"
_DEFAULT_YUNET_MODEL: Final[Path] = _REPO_ROOT / "models" / "face_detection_yunet.onnx"
_YUNET_CANDIDATES: Final[tuple[Path, ...]] = (
    _REPO_ROOT / "models" / "face_detection_yunet_2023mar.onnx",
    _DEFAULT_YUNET_MODEL,
    Path(r"D:\HawEdit-media\models\face_detection_yunet_2023mar.onnx"),
)
_ASD_ONNX_CANDIDATES: Final[tuple[Path, ...]] = (
    _REPO_ROOT / "models" / "lr_asd_talkset.onnx",
    _REPO_ROOT / "models" / "light_asd_talkset.onnx",
    Path(r"D:\HawEdit-media\models\lr_asd_talkset.onnx"),
)
_MAJOR_JUMP_CUT_MIN_REMOVED_MS: Final[int] = 600


def _resolve_default_yunet(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    env_p = os.environ.get("HAWEDIT_YUNET_ONNX", "").strip()
    if env_p:
        return Path(env_p)
    for cand in _YUNET_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def _resolve_default_asd_onnx(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    env_p = os.environ.get("HAWEDIT_ASD_ONNX", "").strip()
    if env_p:
        return Path(env_p)
    for cand in _ASD_ONNX_CANDIDATES:
        if cand.is_file():
            return cand
    return None


class V8CompileError(RuntimeError):
    """Raised on any strict fail-stop violation during V8 compilation."""


class ReelQualityError(V8CompileError):
    """A candidate failed an editorial or forensic reel quality check."""


@dataclass(frozen=True, slots=True)
class LockedCropWindow:
    """One rock-steady median crop window for a shot or active-speaker hold (D-385)."""

    start_ms: int
    end_ms: int
    focus_x_px: int
    face_center_y_px: int
    face_height_px: int
    active_track_id: int | None = None

    def __post_init__(self) -> None:
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise V8CompileError(f"LockedCropWindow invalid span [{self.start_ms}, {self.end_ms})")
        if self.focus_x_px < 0 or self.face_center_y_px < 0 or self.face_height_px < 0:
            raise V8CompileError("LockedCropWindow requires valid face geometry")
        if self.active_track_id is not None and self.face_height_px <= 0:
            raise V8CompileError(
                "LockedCropWindow requires face_height_px > 0 when active_track_id is set"
            )


@dataclass(frozen=True, slots=True)
class SubtitleArtifact:
    """Rendered viral subtitle payload produced by ``tiktok_subs.py`` (D-383)."""

    engine: SubtitleEngine
    ass_path: Path | None = None
    overlay_path: Path | None = None
    chunk_count: int = 0
    chunks: tuple[ViralCaptionChunk, ...] = ()
    caption_bboxes_ms: tuple[tuple[int, int, int, int], ...] = ()

    def __post_init__(self) -> None:
        if self.engine not in _SUBTITLE_ENGINES:
            raise V8CompileError(f"Unsupported subtitle engine: {self.engine!r}")
        if self.ass_path is None and self.overlay_path is None:
            raise V8CompileError("SubtitleArtifact needs at least one of ass_path or overlay_path")
        if self.chunk_count < 0:
            raise V8CompileError(f"chunk_count must be >= 0, got {self.chunk_count}")


@dataclass(frozen=True, slots=True)
class V8CompileConfig:
    """Explicit configuration for one V8 clip compilation (zero silent fallbacks)."""

    director_backend: DirectorBackend = "offline"
    sub_engine: SubtitleEngine = "skia"
    fps: float = 25.0
    width: int = 1080
    height: int = 1920
    anchor_y: float = 0.33
    cinema_grade: bool = True
    enable_critique: bool = True
    max_critique_revisions: int = MAX_CRITIQUE_REVISIONS
    enable_asd: bool = True
    encoder: str = "h264_nvenc"
    ffmpeg: Path | None = None
    condense: bool = False
    cold_open: bool = False
    silence_threshold_ms: int = 650
    silence_target_gap_ms: int = 190
    excise_fillers: bool = True
    progress_bar: bool = False
    show_hook_banner: bool = False
    show_cards: bool = False
    deliverable: bool = True
    asd_onnx_path: Path | None = None
    fonts_dir: Path | None = None
    director_model: str | None = None
    fast_model: str | None = None
    omni_url: str | None = None
    local_modality: LocalDirectorModality | None = None
    enable_grill: bool = True
    style_preset: str = "viral_gold"
    brand_accent_hex: str | None = None
    speaker_name_ckb: str | None = None
    speaker_role_ckb: str | None = None
    end_card_title_ckb: str | None = None
    end_card_subtitle_ckb: str | None = None
    end_card_handle: str | None = None
    keep_overlay: bool = False
    keep_clean_base: bool = False
    enable_audio_proofread: bool | None = None
    allow_web_stock: bool = False
    enable_broll: bool = False
    broll_dir: Path | None = None
    broll_cache_dir: Path | None = None
    enable_banter_split: bool = True
    music_mood: Literal["none", "curious", "cinematic", "energetic"] = "none"
    music_stem_path: Path | None = None
    music_stem_dir: Path | None = None
    seamless_audio_splice: bool = True
    enable_coherence_pass: bool = True
    render_tier: RenderTier = "master"
    max_broll_items: int = 4
    min_broll_vision_score: float = 0.80
    enable_local_vlm: bool = True
    vlm_backend: VlmBackend | None = None
    enable_mirage_qa: bool = False
    measure_vmaf: bool = False
    crf_override: int | None = None
    confidential: bool = False
    graphic_det_onnx: Path | None = None
    graphic_det_sha256: str | None = None
    pose_onnx: Path | None = None
    pose_onnx_sha256: str | None = None
    cut_picker_mode: CutPickerMode = "stock"
    camera_planner: CameraPlannerMode = "locked"
    export_otio: bool = False
    editorial_plan_out: Path | None = None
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
    episode_proxy: EpisodeMediaProxy | None = None
    local_broll_dir: Path | None = None
    exclude_broll_asset_ids: frozenset[str] = frozenset()
    gpu_index: int | None = None
    _stage_overlay_in_temp: bool | None = field(default=None, repr=False, compare=False)
    _render_semaphore: threading.Semaphore | None = field(default=None, repr=False, compare=False)
    _shared_used_broll_ids: set[str] | None = field(default=None, repr=False, compare=False)
    _shared_used_broll_lock: threading.Lock | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.gpu_index is not None and (type(self.gpu_index) is not int or self.gpu_index < 0):
            raise V8CompileError(f"gpu_index must be a non-negative int, got {self.gpu_index!r}")
        if self.language not in ("ckb", "en", "ar", "auto"):
            raise V8CompileError(f"Unsupported language: {self.language!r}")
        if self.speech_rescue not in ("off", "auto", "wpe", "gtcrn"):
            raise V8CompileError(f"Unsupported speech_rescue: {self.speech_rescue!r}")
        if self.speech_rescue == "gtcrn" and (
            self.gtcrn_onnx_path is None or not self.gtcrn_onnx_path.is_file()
        ):
            raise V8CompileError(
                f"speech_rescue='gtcrn' requires existing gtcrn_onnx_path, "
                f"got {self.gtcrn_onnx_path!r}"
            )
        if self.hwdecode not in ("auto", "cuda", "off"):
            raise V8CompileError(f"Unsupported hwdecode: {self.hwdecode!r}")
        if self.lut_path is not None and not self.lut_path.is_file():
            raise V8CompileError(f"Brand LUT file not found: {self.lut_path}")
        if self.lut_interp not in VALID_LUT_INTERPS:
            raise V8CompileError(f"Unsupported lut_interp: {self.lut_interp!r}")
        if self.local_broll_dir is not None and not self.local_broll_dir.is_dir():
            raise V8CompileError(f"Local B-roll directory not found: {self.local_broll_dir}")
        if self.director_backend not in _DIRECTOR_BACKENDS:
            raise V8CompileError(f"Unsupported director_backend: {self.director_backend!r}")
        if self.sub_engine not in _SUBTITLE_ENGINES:
            raise V8CompileError(f"Unsupported sub_engine: {self.sub_engine!r}")
        if self.local_modality is not None and self.local_modality not in _LOCAL_MODALITIES:
            raise V8CompileError(f"Unsupported local_modality: {self.local_modality!r}")
        if self.cut_picker_mode not in _CUT_PICKER_MODES:
            raise V8CompileError(f"Unsupported cut_picker_mode: {self.cut_picker_mode!r}")
        if self.camera_planner not in _CAMERA_PLANNERS:
            raise V8CompileError(f"Unsupported camera_planner: {self.camera_planner!r}")
        if type(self.export_otio) is not bool:
            raise V8CompileError(f"export_otio must be bool, got {self.export_otio!r}")
        if self.editorial_plan_out is not None and not isinstance(self.editorial_plan_out, Path):
            raise V8CompileError(
                f"editorial_plan_out must be a Path or None, got {self.editorial_plan_out!r}"
            )
        if self.vlm_backend is not None and self.vlm_backend not in (
            "auto",
            "cuda-4b",
            "cactus-mirage",
            "off",
        ):
            raise V8CompileError(f"Unsupported vlm_backend: {self.vlm_backend!r}")
        if self.platform_profile not in _PLATFORM_PROFILES:
            raise V8CompileError(f"Unsupported platform_profile: {self.platform_profile!r}")
        if self.render_tier not in _RENDER_TIERS:
            raise V8CompileError(f"Unsupported render_tier: {self.render_tier!r}")
        if self.render_tier == "draft":
            if self.width == 1080 and self.height == 1920:
                object.__setattr__(self, "width", 480)
                object.__setattr__(self, "height", 854)
            object.__setattr__(self, "enable_critique", False)
            object.__setattr__(self, "deliverable", False)
        if not math.isfinite(self.fps) or self.fps <= 0.0:
            raise V8CompileError(f"fps must be positive finite, got {self.fps!r}")
        if self.width < 2 or self.height < 2:
            raise V8CompileError(f"Invalid output dimensions: {self.width}x{self.height}")
        if not math.isfinite(self.anchor_y):
            raise V8CompileError(f"anchor_y must be finite, got {self.anchor_y!r}")
        if not (0 <= self.max_critique_revisions <= MAX_CRITIQUE_REVISIONS):
            raise V8CompileError(
                f"max_critique_revisions must be in [0, {MAX_CRITIQUE_REVISIONS}] (D-386)"
            )
        if not self.encoder.strip():
            raise V8CompileError("encoder must be a non-empty string")
        if self.fast_model is not None and (
            not isinstance(self.fast_model, str) or not self.fast_model.strip()
        ):
            raise V8CompileError("fast_model must be a non-empty string or None")
        if self.silence_threshold_ms < 0 or self.silence_target_gap_ms < 0:
            raise V8CompileError("silence thresholds must be non-negative")
        if self.music_stem_path is not None and not self.music_stem_path.is_file():
            raise V8CompileError(f"Custom music stem WAV not found: {self.music_stem_path}")
        if self.music_stem_dir is not None and not self.music_stem_dir.is_dir():
            raise V8CompileError(f"Custom music stem directory not found: {self.music_stem_dir}")
        if self.max_broll_items < 0:
            raise V8CompileError(f"max_broll_items must be >= 0, got {self.max_broll_items}")
        if not (0.0 <= self.min_broll_vision_score <= 1.0):
            raise V8CompileError(
                f"min_broll_vision_score must be in [0, 1], got {self.min_broll_vision_score}"
            )
        audio_capable = self.director_backend == "gemini" or (
            self.director_backend == "local-omni" and self.local_modality == "omni"
        )
        if self.enable_audio_proofread is None:
            object.__setattr__(self, "enable_audio_proofread", audio_capable)
        elif self.enable_audio_proofread and not audio_capable:
            raise V8CompileError(
                "--audio-proofread requires an audio-capable backend "
                "(--director gemini or --director local-omni --local-modality omni)"
            )
        if self.confidential:
            from hawedit.http_transport import validate_local_endpoint_url
            from hawedit.v8.director import DEFAULT_OMNI_URL, OMNI_URL_ENV

            if self.director_backend == "gemini":
                raise V8CompileError(
                    "V8 confidential mode refuses non-ZDR Gemini Developer API director; "
                    "use director_backend='offline' or loopback 'local-omni'"
                )
            if self.allow_web_stock:
                raise V8CompileError(
                    "V8 confidential mode refuses external web stock B-roll egress "
                    "(allow_web_stock=True)"
                )
            eff_omni = (
                self.omni_url.strip()
                if self.omni_url is not None and self.omni_url.strip()
                else (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
            )
            if self.director_backend == "local-omni" or (
                self.omni_url is not None and self.omni_url.strip()
            ):
                try:
                    validate_local_endpoint_url(
                        eff_omni, label="V8CompileConfig.omni_url", require_loopback=True
                    )
                except ValueError as exc:
                    raise V8CompileError(str(exc)) from exc
        if self.graphic_det_sha256 is not None and self.graphic_det_onnx is None:
            raise V8CompileError("graphic_det_sha256 requires graphic_det_onnx to be set")
        if self.pose_onnx_sha256 is not None and self.pose_onnx is None:
            raise V8CompileError("pose_onnx_sha256 requires pose_onnx to be set")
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
                raise V8CompileError(f"Visual saliency ONNX preflight failed: {exc}") from exc
        try:
            get_client_style_preset(self.style_preset, accent_hex_override=self.brand_accent_hex)
        except ValueError as exc:
            raise V8CompileError(f"Invalid V9 style/brand config: {exc}") from exc


@dataclass(frozen=True, slots=True)
class VideoGrillReport:
    """Forensic post-render video & audio grill report (D-387, D-399)."""

    mp4_path: Path
    duration_ms: int
    fps: float
    frame_count: int
    cut_times_s: tuple[float, ...]
    double_cuts: tuple[tuple[float, float], ...]
    trailing_cuts: tuple[float, ...]
    long_silences: tuple[tuple[float, float], ...]
    audio_flat_factor: float
    passed: bool
    defects: tuple[str, ...]
    max_seam_click_db: float | None = None
    seam_click_defects: tuple[str, ...] = ()
    lra_lu: float | None = None
    crop_jitter_px_rms: float | None = None
    eye_line_y_ratio: float | None = None
    subtitle_p95_cps: float | None = None
    subtitle_max_cps: float | None = None
    subtitle_min_cue_ms: int | None = None
    vmaf_score: float | None = None
    loudness_lufs: float | None = None
    audio_true_peak_dbtp: float | None = None
    micro_fragment_count: int = 0
    broll_count: int = 0
    visual_beat_count: int = 0
    active_camera_moves: int = 0
    moving_camera_pct: float = 0.0
    vlm_models_used: tuple[str, ...] = ()
    mirage_broll_rejections: int = 0
    multi_token_repairs_applied: int = 0
    overlay_face_overlap_defects: tuple[str, ...] = ()
    max_face_overlap_ratio: float = 0.0
    speech_rescue: str | None = None
    lut_applied: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mp4_path": str(self.mp4_path),
            "duration_ms": self.duration_ms,
            "fps": self.fps,
            "frame_count": self.frame_count,
            "cut_times_s": list(self.cut_times_s),
            "double_cuts": [list(pair) for pair in self.double_cuts],
            "trailing_cuts": list(self.trailing_cuts),
            "long_silences": [list(pair) for pair in self.long_silences],
            "audio_flat_factor": self.audio_flat_factor,
            "passed": self.passed,
            "defects": list(self.defects),
            "max_seam_click_db": self.max_seam_click_db,
            "seam_click_defects": list(self.seam_click_defects),
            "lra_lu": self.lra_lu,
            "crop_jitter_px_rms": self.crop_jitter_px_rms,
            "eye_line_y_ratio": self.eye_line_y_ratio,
            "subtitle_p95_cps": self.subtitle_p95_cps,
            "subtitle_max_cps": self.subtitle_max_cps,
            "subtitle_min_cue_ms": self.subtitle_min_cue_ms,
            "vmaf_score": self.vmaf_score,
            "loudness_lufs": self.loudness_lufs,
            "audio_true_peak_dbtp": self.audio_true_peak_dbtp,
            "micro_fragment_count": self.micro_fragment_count,
            "broll_count": self.broll_count,
            "visual_beat_count": self.visual_beat_count,
            "active_camera_moves": self.active_camera_moves,
            "moving_camera_pct": self.moving_camera_pct,
            "vlm_models_used": list(self.vlm_models_used),
            "mirage_broll_rejections": self.mirage_broll_rejections,
            "multi_token_repairs_applied": self.multi_token_repairs_applied,
            "overlay_face_overlap_defects": list(self.overlay_face_overlap_defects),
            "max_face_overlap_ratio": self.max_face_overlap_ratio,
            "speech_rescue": self.speech_rescue,
            "lut_applied": self.lut_applied,
        }


@dataclass(frozen=True, slots=True)
class V8CompileResult:
    """Immutable audit record of one completed V8 clip compilation."""

    clip_id: str
    output_mp4: Path
    script: DirectorScript
    script_path: Path
    repaired_words: tuple[Word, ...]
    camera_filter: str
    camera_jump_cuts_ms: tuple[int, ...]
    subtitles: SubtitleArtifact
    locked_crops: tuple[LockedCropWindow, ...]
    critique: CritiqueVerdict | None
    critique_revisions: int
    director_backend: DirectorBackend
    sub_engine: SubtitleEngine
    grill_report: VideoGrillReport | None = None
    retained_intervals_ms: tuple[tuple[int, int], ...] | None = None
    effective_fps: float = 25.0
    cold_open_end_ms: int | None = None
    editorial_plan_path: Path | None = None
    otio_path: Path | None = None
    camera_plan_path: Path | None = None
    speech_rescue: str | None = None
    lut_applied: str | None = None
    used_broll_asset_ids: tuple[str, ...] = ()


class V8DirectorProtocol(Protocol):
    def direct_clip(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        clip_id: str,
        words: Sequence[Word],
        shot_cuts_ms: Sequence[int] = (),
        jump_cuts_ms: Sequence[int] = (),
    ) -> DirectorScript: ...

    def critique_clip(
        self, *, rendered_mp4: Path, script: DirectorScript, words: Sequence[Word]
    ) -> CritiqueVerdict: ...


class V8SubtitleRendererProtocol(Protocol):
    def render_subtitles(
        self,
        *,
        words: Sequence[Word],
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: SubtitleEngine,
    ) -> SubtitleArtifact: ...


class V8ActiveSpeakerTrackerProtocol(Protocol):
    def plan_locked_crops(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        shot_cuts_ms: Sequence[int] = (),
    ) -> tuple[LockedCropWindow, ...]: ...


class V8ClipRendererProtocol(Protocol):
    def render_clip_media(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        script: DirectorScript,
        words: Sequence[Word],
        camera_filter: str,
        camera_jump_cuts_ms: tuple[int, ...],
        subtitles: SubtitleArtifact,
        locked_crops: tuple[LockedCropWindow, ...],
        output_mp4: Path,
        config: V8CompileConfig,
    ) -> Path: ...


def _resolve_ffmpeg(ffmpeg: Path | None) -> Path:
    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise V8CompileError("No ffmpeg binary available; run scripts/fetch-ffmpeg.sh")
    return binary


def _resolve_fonts_dir(fonts_dir: Path | None) -> Path:
    candidate = fonts_dir if fonts_dir is not None else _DEFAULT_FONTS_DIR
    if not candidate.is_dir():
        raise V8CompileError(f"Fonts directory not found: {candidate}")
    return candidate


def _extract_pcm16_wav(
    media_path: Path,
    dest_wav: Path,
    *,
    ffmpeg: Path,
    span_ms: tuple[int, int] | None = None,
) -> Path:
    cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "error"]
    timeout_s = 120.0
    if span_ms is not None:
        start_ms, end_ms = span_ms
        dur_s = (end_ms - start_ms) / 1000.0
        cmd.extend(["-ss", f"{start_ms / 1000.0:.3f}", "-t", f"{dur_s:.3f}"])
        timeout_s = max(60.0, dur_s * 3.0)
    cmd.extend(
        [
            "-i",
            str(media_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            "-y",
            str(dest_wav),
        ]
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout_s,
    )
    if proc.returncode != 0 or not dest_wav.is_file() or dest_wav.stat().st_size == 0:
        label = "clip WAV" if span_ms is not None else f"spliced WAV from {media_path.name}"
        raise V8CompileError(f"Failed to extract {label}: {proc.stderr.strip()[:400]}")
    return dest_wav


def _extract_clip_wav(
    source_mp4: Path, clip_in_ms: int, clip_out_ms: int, dest_wav: Path, *, ffmpeg: Path
) -> Path:
    return _extract_pcm16_wav(
        source_mp4, dest_wav, ffmpeg=ffmpeg, span_ms=(clip_in_ms, clip_out_ms)
    )


def _extract_wav_from_media(media_path: Path, dest_wav: Path, *, ffmpeg: Path) -> Path:
    """Extract a 16 kHz mono PCM WAV from an already-spliced proxy media file."""
    return _extract_pcm16_wav(media_path, dest_wav, ffmpeg=ffmpeg)


def _extract_clip_proxy(
    source_mp4: Path,
    clip_in_ms: int,
    clip_out_ms: int,
    dest_mp4: Path,
    *,
    ffmpeg: Path,
    width: int = 640,
    fps: float = 5.0,
) -> Path:
    dur_s = (clip_out_ms - clip_in_ms) / 1000.0
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{clip_in_ms / 1000.0:.3f}",
            "-t",
            f"{dur_s:.3f}",
            "-i",
            str(source_mp4),
            "-vf",
            f"fps={fps:g},scale={width}:-2",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(dest_mp4),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=max(60.0, dur_s * 4.0),
    )
    if proc.returncode != 0 or not dest_mp4.is_file() or dest_mp4.stat().st_size == 0:
        raise V8CompileError(f"Failed to extract clip tracking proxy: {proc.stderr.strip()[:400]}")
    return dest_mp4


def _probe_video_dims(source_mp4: Path, *, ffmpeg: Path) -> tuple[int, int]:
    try:
        raw = probe_stream(source_mp4, "stream=width,height", ffmpeg=ffmpeg, video_only=True)
        w_str, h_str = raw.strip().split("x", 1)
        w, h = int(w_str), int(h_str)
    except Exception as exc:
        raise V8CompileError(f"Failed to probe video dimensions of {source_mp4}: {exc}") from exc
    if w < 2 or h < 2:
        raise V8CompileError(f"Invalid video dimensions {w}x{h} for {source_mp4}")
    return w, h


def _remap_words_with_silence_plan(words: Sequence[Word], plan: SilencePlan) -> tuple[Word, ...]:
    remapped: list[Word] = []
    for word in words:
        mid = (word.start_ms + word.end_ms) // 2
        if any(rs <= mid < re_ for rs, re_ in plan.removed_intervals_ms):
            continue
        new_s = remap_timestamp(word.start_ms, plan)
        new_e = remap_timestamp(word.end_ms, plan)
        if new_e <= new_s:
            new_e = new_s + max(20, word.end_ms - word.start_ms)
        remapped.append(Word(w=word.w, start_ms=new_s, end_ms=new_e, conf=word.conf))
    return tuple(remapped)


def _project_crops_to_intervals(
    crops: Sequence[LockedCropWindow],
    intervals_rel: Sequence[tuple[int, int]],
) -> tuple[LockedCropWindow, ...]:
    if not crops or not intervals_rel:
        return ()
    remapped: list[LockedCropWindow] = []
    offset_ms = 0
    for rel_in, rel_out in intervals_rel:
        seg_dur = rel_out - rel_in
        if seg_dur <= 0:
            continue
        covered = [c for c in crops if c.end_ms > rel_in and c.start_ms < rel_out]
        if not covered:
            nearest = min(crops, key=lambda c: abs(((c.start_ms + c.end_ms) // 2) - rel_in))
            remapped.append(
                LockedCropWindow(
                    start_ms=offset_ms,
                    end_ms=offset_ms + seg_dur,
                    focus_x_px=nearest.focus_x_px,
                    face_center_y_px=nearest.face_center_y_px,
                    face_height_px=nearest.face_height_px,
                    active_track_id=nearest.active_track_id,
                )
            )
        else:
            for c in covered:
                seg_s = max(rel_in, c.start_ms)
                seg_e = min(rel_out, c.end_ms)
                if seg_e <= seg_s:
                    continue
                remapped.append(
                    LockedCropWindow(
                        start_ms=offset_ms + (seg_s - rel_in),
                        end_ms=offset_ms + (seg_e - rel_in),
                        focus_x_px=c.focus_x_px,
                        face_center_y_px=c.face_center_y_px,
                        face_height_px=c.face_height_px,
                        active_track_id=c.active_track_id,
                    )
                )
        offset_ms += seg_dur
    return tuple(remapped)


def _unproject_crops_from_intervals(
    post_crops: Sequence[LockedCropWindow],
    intervals_rel: Sequence[tuple[int, int]],
    *,
    total_pre_duration_ms: int,
) -> tuple[LockedCropWindow, ...]:
    """Map post-trim 0-based crops back onto pre-trim intervals (exact inverse of projection)."""
    if not post_crops or not intervals_rel or total_pre_duration_ms <= 0:
        return tuple(post_crops)

    mapped: list[LockedCropWindow] = []
    offset_ms = 0
    for rel_in, rel_out in intervals_rel:
        seg_dur = rel_out - rel_in
        if seg_dur <= 0:
            continue
        post_in = offset_ms
        post_out = offset_ms + seg_dur
        covered = [c for c in post_crops if c.end_ms > post_in and c.start_ms < post_out]
        if not covered:
            nearest = min(post_crops, key=lambda c: abs(((c.start_ms + c.end_ms) // 2) - post_in))
            mapped.append(
                LockedCropWindow(
                    start_ms=rel_in,
                    end_ms=rel_out,
                    focus_x_px=nearest.focus_x_px,
                    face_center_y_px=nearest.face_center_y_px,
                    face_height_px=nearest.face_height_px,
                    active_track_id=nearest.active_track_id,
                )
            )
        else:
            for c in covered:
                seg_s = max(post_in, c.start_ms)
                seg_e = min(post_out, c.end_ms)
                if seg_e <= seg_s:
                    continue
                mapped.append(
                    LockedCropWindow(
                        start_ms=rel_in + (seg_s - post_in),
                        end_ms=rel_in + (seg_e - post_in),
                        focus_x_px=c.focus_x_px,
                        face_center_y_px=c.face_center_y_px,
                        face_height_px=c.face_height_px,
                        active_track_id=c.active_track_id,
                    )
                )
        offset_ms = post_out

    if not mapped:
        return tuple(post_crops)

    # Bridge removed silence gaps cleanly with adjacent crop geometry so [0, total_pre_duration_ms)
    # is covered contiguously without jumps across excised dead air.
    bridged: list[LockedCropWindow] = []
    cursor = 0
    for item in sorted(mapped, key=lambda c: (c.start_ms, c.end_ms)):
        if item.start_ms > cursor:
            bridge_src = bridged[-1] if bridged else item
            bridged.append(
                LockedCropWindow(
                    start_ms=cursor,
                    end_ms=item.start_ms,
                    focus_x_px=bridge_src.focus_x_px,
                    face_center_y_px=bridge_src.face_center_y_px,
                    face_height_px=bridge_src.face_height_px,
                    active_track_id=bridge_src.active_track_id,
                )
            )
        bridged.append(item)
        cursor = max(cursor, item.end_ms)
    if cursor < total_pre_duration_ms:
        tail = bridged[-1]
        bridged.append(
            LockedCropWindow(
                start_ms=cursor,
                end_ms=total_pre_duration_ms,
                focus_x_px=tail.focus_x_px,
                face_center_y_px=tail.face_center_y_px,
                face_height_px=tail.face_height_px,
                active_track_id=tail.active_track_id,
            )
        )

    coalesced: list[LockedCropWindow] = []
    for item in bridged:
        if (
            coalesced
            and coalesced[-1].end_ms == item.start_ms
            and coalesced[-1].focus_x_px == item.focus_x_px
            and coalesced[-1].face_center_y_px == item.face_center_y_px
            and coalesced[-1].face_height_px == item.face_height_px
            and coalesced[-1].active_track_id == item.active_track_id
        ):
            prev = coalesced[-1]
            coalesced[-1] = LockedCropWindow(
                start_ms=prev.start_ms,
                end_ms=item.end_ms,
                focus_x_px=prev.focus_x_px,
                face_center_y_px=prev.face_center_y_px,
                face_height_px=prev.face_height_px,
                active_track_id=prev.active_track_id,
            )
        else:
            coalesced.append(item)
    return tuple(coalesced)


def _remap_crops_to_assembly_spans(
    crops: Sequence[LockedCropWindow],
    spans: Sequence[AssemblySpan],
    *,
    clip_in_ms: int,
    fps: float = 25.0,
) -> tuple[LockedCropWindow, ...]:
    """Project clip-relative crops onto assembled spans, preserving ``tpad`` head/tail holds."""
    if not crops or not spans:
        return ()
    frame_ms = max(1, int(round(1000.0 / max(1.0, float(fps)))))
    projected: list[LockedCropWindow] = []
    out_offset = 0
    for sp in spans:
        dur = sp.source_out_ms - sp.source_in_ms
        if dur <= 0:
            continue
        head_cut_ms = sp.video_head_freeze_ms + frame_ms if sp.video_head_freeze_ms > 0 else 0
        tail_cut_ms = sp.video_tail_freeze_ms + frame_ms if sp.video_tail_freeze_ms > 0 else 0
        min_live_ms = min(dur, 2 * frame_ms)
        avail_cut_ms = max(0, dur - min_live_ms)
        total_cut_ms = head_cut_ms + tail_cut_ms
        if total_cut_ms > avail_cut_ms and total_cut_ms > 0:
            ratio = avail_cut_ms / float(total_cut_ms)
            head_cut_ms = int(round(head_cut_ms * ratio))
            tail_cut_ms = int(round(tail_cut_ms * ratio))
        live_in = max(
            sp.source_in_ms, min(sp.source_out_ms - min_live_ms, sp.source_in_ms + head_cut_ms)
        )
        live_out = min(sp.source_out_ms, max(live_in + min_live_ms, sp.source_out_ms - tail_cut_ms))
        head_hold_ms = live_in - sp.source_in_ms
        rel_in = live_in - clip_in_ms
        rel_out = live_out - clip_in_ms
        live_offset = out_offset + head_hold_ms

        span_crops: list[LockedCropWindow] = []
        for c in crops:
            ov_s = max(c.start_ms, rel_in)
            ov_e = min(c.end_ms, rel_out)
            if ov_e <= ov_s:
                continue
            span_crops.append(
                LockedCropWindow(
                    start_ms=live_offset + (ov_s - rel_in),
                    end_ms=live_offset + (ov_e - rel_in),
                    focus_x_px=c.focus_x_px,
                    face_center_y_px=c.face_center_y_px,
                    face_height_px=c.face_height_px,
                    active_track_id=c.active_track_id,
                )
            )
        if not span_crops:
            raw_in = sp.source_in_ms - clip_in_ms
            raw_out = sp.source_out_ms - clip_in_ms
            for c in crops:
                ov_s = max(c.start_ms, raw_in)
                ov_e = min(c.end_ms, raw_out)
                if ov_e <= ov_s:
                    continue
                span_crops.append(
                    LockedCropWindow(
                        start_ms=out_offset + (ov_s - raw_in),
                        end_ms=out_offset + (ov_e - raw_in),
                        focus_x_px=c.focus_x_px,
                        face_center_y_px=c.face_center_y_px,
                        face_height_px=c.face_height_px,
                        active_track_id=c.active_track_id,
                    )
                )
        if span_crops:
            span_crops.sort(key=lambda c: (c.start_ms, c.end_ms))
            if head_hold_ms > 0 and span_crops[0].start_ms > out_offset:
                first_c = span_crops[0]
                span_crops[0] = LockedCropWindow(
                    start_ms=out_offset,
                    end_ms=first_c.end_ms,
                    focus_x_px=first_c.focus_x_px,
                    face_center_y_px=first_c.face_center_y_px,
                    face_height_px=first_c.face_height_px,
                    active_track_id=first_c.active_track_id,
                )
            span_end = out_offset + dur
            if sp.video_tail_freeze_ms > 0 and span_crops[-1].end_ms < span_end:
                last_c = span_crops[-1]
                span_crops[-1] = LockedCropWindow(
                    start_ms=last_c.start_ms,
                    end_ms=span_end,
                    focus_x_px=last_c.focus_x_px,
                    face_center_y_px=last_c.face_center_y_px,
                    face_height_px=last_c.face_height_px,
                    active_track_id=last_c.active_track_id,
                )
            projected.extend(span_crops)
        out_offset += dur

    coalesced: list[LockedCropWindow] = []
    for item in projected:
        if (
            coalesced
            and coalesced[-1].end_ms == item.start_ms
            and coalesced[-1].focus_x_px == item.focus_x_px
            and coalesced[-1].face_center_y_px == item.face_center_y_px
            and coalesced[-1].face_height_px == item.face_height_px
            and coalesced[-1].active_track_id == item.active_track_id
        ):
            prev = coalesced[-1]
            coalesced[-1] = LockedCropWindow(
                start_ms=prev.start_ms,
                end_ms=item.end_ms,
                focus_x_px=prev.focus_x_px,
                face_center_y_px=prev.face_center_y_px,
                face_height_px=prev.face_height_px,
                active_track_id=prev.active_track_id,
            )
        else:
            coalesced.append(item)
    return tuple(coalesced)


def _project_detections_and_scores_to_intervals(
    detections: Sequence[FaceDetectionFrame],
    scores: Sequence[ActiveSpeakerScore],
    intervals_rel: Sequence[tuple[int, int]],
) -> tuple[tuple[FaceDetectionFrame, ...], tuple[ActiveSpeakerScore, ...]]:
    """Project raw clip-relative detections & ASD scores onto a spliced/trimmed 0-based clock."""
    if not intervals_rel:
        return tuple(detections), tuple(scores)
    out_dets: list[FaceDetectionFrame] = []
    out_scores: list[ActiveSpeakerScore] = []
    offset_ms = 0
    for rel_in, rel_out in intervals_rel:
        seg_dur = rel_out - rel_in
        if seg_dur <= 0:
            continue
        for d in detections:
            if rel_in <= d.at_ms < rel_out:
                out_dets.append(replace(d, at_ms=offset_ms + (d.at_ms - rel_in)))
        for s in scores:
            if rel_in <= s.at_ms < rel_out:
                out_scores.append(replace(s, at_ms=offset_ms + (s.at_ms - rel_in)))
        offset_ms += seg_dur
    return tuple(out_dets), tuple(out_scores)


def _project_perceptual_anchors_to_intervals(
    anchors: Any,
    intervals_rel: Sequence[tuple[int, int]],
) -> Any:
    """Project raw unprojected blink/saccade anchor timestamps onto a spliced/trimmed clock."""
    if anchors is None or not intervals_rel:
        return anchors
    from hawedit.reframe import PerceptualAnchorMetrics

    def _map_ts(ts_ms: int) -> int | None:
        offset_ms = 0
        for rel_in, rel_out in intervals_rel:
            seg_dur = rel_out - rel_in
            if seg_dur <= 0:
                continue
            if rel_in <= ts_ms < rel_out:
                return offset_ms + (ts_ms - rel_in)
            offset_ms += seg_dur
        return None

    blink_windows: list[tuple[int, int]] = []
    offset_ms = 0
    for rel_in, rel_out in intervals_rel:
        seg_dur = rel_out - rel_in
        if seg_dur <= 0:
            continue
        for bs, be in anchors.blink_windows_ms:
            ov_s = max(rel_in, int(bs))
            ov_e = min(rel_out, int(be))
            if ov_e > ov_s:
                ps = offset_ms + (ov_s - rel_in)
                pe = offset_ms + (ov_e - rel_in)
                blink_windows.append((ps, pe))
        offset_ms += seg_dur

    saccades = sorted(
        {mapped for pk in anchors.saccade_peaks_ms if (mapped := _map_ts(int(pk))) is not None}
    )
    eye_series = tuple(
        (mapped, float(val))
        for ts, val in anchors.eye_contrast_series
        if (mapped := _map_ts(int(ts))) is not None
    )
    yaw_series = tuple(
        (mapped, float(val))
        for ts, val in anchors.yaw_velocity_series
        if (mapped := _map_ts(int(ts))) is not None
    )
    return PerceptualAnchorMetrics(
        blink_windows_ms=tuple(sorted(blink_windows)),
        saccade_peaks_ms=tuple(saccades),
        eye_contrast_series=eye_series,
        yaw_velocity_series=yaw_series,
        frames_analyzed=anchors.frames_analyzed,
    )


@dataclass(frozen=True, slots=True)
class _PreparedTimeline:
    source_width: int
    source_height: int
    source_fps: float
    effective_duration_ms: int
    effective_words: tuple[Word, ...]
    raw_shot_cuts_ms: tuple[int, ...]
    effective_shot_cuts_ms: tuple[int, ...]
    effective_jump_cuts_ms: tuple[int, ...]
    silence_plan: SilencePlan | None
    assembly_spans: tuple[AssemblySpan, ...] | None
    clip_wav_path: Path
    proxy_mp4_path: Path
    director_proxy_mp4: Path | None
    effective_reaction_spans: tuple[tuple[int, int, str], ...] = ()


def _remap_reaction_spans_to_assembly_spans(
    reactions: Sequence[tuple[int, int, str]],
    spans: Sequence[AssemblySpan],
    *,
    clip_in_ms: int,
) -> tuple[tuple[int, int, str], ...]:
    if not reactions or not spans:
        return ()
    out: list[tuple[int, int, str]] = []
    cursor_ms = 0
    for sp in spans:
        rel_in = sp.source_in_ms - clip_in_ms
        rel_out = sp.source_out_ms - clip_in_ms
        for rs, re_, kind in reactions:
            seg_s = max(rel_in, rs)
            seg_e = min(rel_out, re_)
            if seg_e > seg_s:
                out.append((cursor_ms + (seg_s - rel_in), cursor_ms + (seg_e - rel_in), kind))
        cursor_ms += sp.duration_ms
    return tuple(out)


class CachedDirectorScriptBrain:
    """Explicit replay director loading a previously saved ``DirectorScript`` JSON (D-387)."""

    def __init__(self, script_path: Path) -> None:
        if not script_path.is_file():
            raise V8CompileError(f"Cached DirectorScript not found: {script_path}")
        try:
            self._cached = DirectorScript.from_json(script_path.read_text(encoding="utf-8"))
        except (OSError, DirectorScriptError) as exc:
            raise V8CompileError(f"Invalid cached DirectorScript {script_path}: {exc}") from exc
        self._critic = OfflineRestrainedDirector()

    def direct_clip(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        clip_id: str,
        words: Sequence[Word],
        shot_cuts_ms: Sequence[int] = (),
        jump_cuts_ms: Sequence[int] = (),
    ) -> DirectorScript:
        _ = (source_mp4, shot_cuts_ms, jump_cuts_ms)
        duration_ms = clip_out_ms - clip_in_ms
        # Re-align cached word_repairs strictly on exact original-text match (within +-4 tokens
        # if tightened silence/filler excision shifted indices).
        repairs: list[WordRepair] = []
        used_idx: set[int] = set()
        for r in self._cached.word_repairs:
            matched: int | None = None
            if 0 <= r.word_index < len(words) and words[r.word_index].w == r.original:
                matched = r.word_index
            else:
                for delta in (1, -1, 2, -2, 3, -3, 4, -4):
                    cand = r.word_index + delta
                    if (
                        0 <= cand < len(words)
                        and cand not in used_idx
                        and words[cand].w == r.original
                    ):
                        matched = cand
                        break
            if matched is not None and matched not in used_idx:
                used_idx.add(matched)
                repairs.append(
                    WordRepair(
                        word_index=matched,
                        original=r.original,
                        repaired=r.repaired,
                        reason=r.reason,
                    )
                )

        # Re-align cached camera moves & visual interrupts to the current duration_ms cleanly.
        moves = tuple(
            CameraMove(
                start_ms=m.start_ms,
                end_ms=min(duration_ms, m.end_ms),
                kind=m.kind,
                scale_start=m.scale_start,
                scale_end=m.scale_end,
                reason=m.reason,
            )
            for m in self._cached.camera_moves
            if m.start_ms < duration_ms and min(duration_ms, m.end_ms) > m.start_ms
        )
        beats = tuple(
            CaptionBeat(
                word_indices=b.word_indices,
                power_word_index=b.power_word_index,
                accent_color=b.accent_color,
            )
            for b in self._cached.caption_beats
            if all(0 <= wi < len(words) for wi in b.word_indices)
            and (b.power_word_index is None or 0 <= b.power_word_index < len(words))
        )
        interrupts = tuple(
            VisualInterrupt(
                start_ms=vi.start_ms,
                end_ms=min(duration_ms, vi.end_ms),
                text_ckb=vi.text_ckb,
                position=vi.position,
            )
            for vi in self._cached.visual_interrupts
            if vi.start_ms < duration_ms and min(duration_ms, vi.end_ms) > vi.start_ms
        )
        return DirectorScript(
            clip_id=clip_id,
            hook_title_ckb=self._cached.hook_title_ckb,
            word_repairs=tuple(sorted(repairs, key=lambda r: r.word_index)),
            cuts=(),
            camera_moves=moves,
            caption_beats=beats,
            visual_interrupts=interrupts,
            cold_open_span_ms=None,
        )

    def critique_clip(
        self, *, rendered_mp4: Path, script: DirectorScript, words: Sequence[Word]
    ) -> CritiqueVerdict:
        return self._critic.critique_clip(rendered_mp4=rendered_mp4, script=script, words=words)


def _platform_safe_vertical_bounds_px(
    platform_profile: PlatformProfile, height: int
) -> tuple[int, int]:
    """Return ``(top_bar_end_px, bottom_bar_start_px)`` from ``PLATFORM_UI_EXCLUSIONS``."""
    exclusions = PLATFORM_UI_EXCLUSIONS.get(platform_profile)
    if exclusions is None:
        raise V8CompileError(f"Unsupported platform_profile: {platform_profile!r}")
    top_norm = max(
        (float(e.box[3]) for e in exclusions if float(e.box[1]) <= 0.01 and float(e.box[3]) < 0.5),
        default=0.06,
    )
    bot_norm = min(
        (float(e.box[1]) for e in exclusions if float(e.box[3]) >= 0.99 and float(e.box[1]) > 0.5),
        default=0.88,
    )
    top_px = max(0, min(height - 2, int(round(top_norm * float(height)))))
    bot_px = max(top_px + 1, min(height, int(round(bot_norm * float(height)))))
    return top_px, bot_px


def _platform_default_y_center_px(platform_profile: PlatformProfile, height: int) -> int:
    """Compute platform-safe caption Y center anchored at 1380 px on 1920p Reels."""
    top_px, bot_px = _platform_safe_vertical_bounds_px(platform_profile, height)
    clearance = int(round(0.08125 * float(height)))
    target = bot_px - clearance
    lo = min(height - 1, top_px + max(1, int(round(0.04 * float(height)))))
    hi = max(lo, bot_px - max(1, int(round(0.02 * float(height)))))
    return max(1, min(height - 1, max(lo, min(hi, target))))


def _platform_clamp_hook_y_top_px(
    hook_y_top_px: float,
    platform_profile: PlatformProfile,
    height: int,
) -> float:
    """Clamp hook banner Y top so it respects ``PLATFORM_UI_EXCLUSIONS`` top/bottom chrome."""
    top_px, bot_px = _platform_safe_vertical_bounds_px(platform_profile, height)
    pad = max(8.0, round(height * 0.006))
    if hook_y_top_px < float(height) * 0.45:
        return min(float(height - 1), max(float(hook_y_top_px), float(top_px) + pad))
    max_lower = max(float(top_px) + pad, float(bot_px) - max(120.0, float(height) * 0.10))
    return max(float(top_px) + pad, min(float(hook_y_top_px), max_lower))


def _estimate_hook_banner_height_px(hook_text: str, canvas_h: int) -> int:
    """Estimate Skia hook-banner height in canvas pixels matching ``_balance_hook_lines``.

    ``layout_hook_title`` wraps to at most 2 balanced lines (measured on Vazirmatn at 1080x1920:
    1-line ~106 px + border/shadow = 124 px; 2-line 181-186 px + border/shadow = 204 px).
    """
    tokens = hook_text.strip().split()
    if not tokens:
        return max(40, int(round(124.0 * (canvas_h / 1920.0))))
    joined = " ".join(tokens)
    max_single = 16 if len(tokens) >= 3 else 24
    is_single_line = len(tokens) <= 2 or len(joined) <= max_single
    base_h = 124.0 if is_single_line else 204.0
    return max(40, int(round(base_h * (canvas_h / 1920.0))))


def _resolve_safe_hook_y_top_px(
    raw_hook_y: float,
    *,
    hook_text: str,
    caption_y_center_px: int,
    face_boxes_ms: Sequence[tuple[int, int, int, int]],
    platform_profile: PlatformProfile,
    canvas_h: int,
) -> float:
    """Pick the non-caption-overlapping hook Y slot with minimum face overlap (IoA)."""
    scale_y = canvas_h / 1920.0
    base_y = _platform_clamp_hook_y_top_px(raw_hook_y, platform_profile, canvas_h)
    hook_h = _estimate_hook_banner_height_px(hook_text, canvas_h)
    cap_half = int(round(95.0 * scale_y))
    min_clear = max(18, int(round(36.0 * scale_y)))
    cap_top_y = caption_y_center_px - cap_half
    max_y_above_cap = float(cap_top_y - min_clear - hook_h)
    top_safe_y = round(SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX * scale_y, 1)

    opening_faces = [
        (int(fb[2]), int(fb[3]))
        for fb in face_boxes_ms
        if fb[1] > 0 and fb[0] < 2_400 and fb[3] > fb[2]
    ]
    chest_preferred = min(base_y, max_y_above_cap)
    chest_candidate = min(
        _platform_clamp_hook_y_top_px(1030.0 * scale_y, platform_profile, canvas_h),
        max_y_above_cap,
    )
    candidates: list[float] = []
    if chest_preferred >= top_safe_y:
        candidates.append(round(chest_preferred, 1))
    if chest_candidate >= top_safe_y and round(chest_candidate, 1) not in candidates:
        candidates.append(round(chest_candidate, 1))
    if opening_faces:
        chin_y = max(f1 for _, f1 in opening_faces)
        below_chin = round(float(chin_y) + 24.0 * scale_y, 1)
        if top_safe_y <= below_chin <= max_y_above_cap and below_chin not in candidates:
            candidates.append(below_chin)
    if top_safe_y not in candidates:
        candidates.append(top_safe_y)

    def _max_face_ioa(cand_y: float) -> float:
        if not opening_faces:
            return 0.0
        h0, h1 = cand_y, cand_y + float(hook_h)
        peak = 0.0
        for f0, f1 in opening_faces:
            ov = min(h1, float(f1)) - max(h0, float(f0))
            if ov > 0.0:
                ioa = ov / float(max(1, f1 - f0))
                if ioa > peak:
                    peak = ioa
        return peak

    target_pref = max(top_safe_y, chest_preferred)
    best_y = min(candidates, key=lambda cy: (_max_face_ioa(cy), abs(cy - target_pref)))
    return round(best_y, 1)


def _top_pip_broll_avoid_boxes(
    b_roll: Sequence[BRollItem],
    *,
    canvas_w: int,
    canvas_h: int,
) -> tuple[tuple[int, int, int, int], ...]:
    """Return vertical avoid bands ``(start_ms, end_ms, y0, y1)`` for active ``top_pip`` B-roll."""
    from hawedit.render import _top_pip_geometry

    pad_px = max(12, int(round(24.0 * (canvas_h / 1920.0))))
    out: list[tuple[int, int, int, int]] = []
    for bi in b_roll:
        if bi.position != "top_pip" or bi.duration_ms <= 0:
            continue
        _pw, pip_h, _pr, oy = _top_pip_geometry(bi, target_width=canvas_w, target_height=canvas_h)
        out.append(
            (
                int(bi.start_ms),
                int(bi.start_ms + bi.duration_ms),
                max(0, int(oy) - pad_px),
                min(canvas_h, int(oy + pip_h) + pad_px),
            )
        )
    return tuple(out)


def _guard_top_pip_broll_against_faces(
    b_roll: Sequence[BRollItem],
    *,
    face_boxes_ms: Sequence[tuple[int, int, int, int]],
    canvas_w: int = 1080,
    canvas_h: int = 1920,
) -> tuple[BRollItem, ...]:
    """Promote ``top_pip`` B-roll to ``fullscreen`` whenever its bottom edge would clip a face."""
    if not b_roll or not face_boxes_ms:
        return tuple(b_roll)
    from hawedit.render import _top_pip_geometry

    margin_px = max(12, int(round(16.0 * (canvas_h / 1920.0))))
    out: list[BRollItem] = []
    for bi in b_roll:
        if bi.position != "top_pip" or bi.duration_ms <= 0:
            out.append(bi)
            continue
        b_start = int(bi.start_ms)
        b_end = b_start + int(bi.duration_ms)
        overlapping_fy0 = [
            int(fb[2])
            for fb in face_boxes_ms
            if fb[1] > b_start and fb[0] < b_end and fb[3] > fb[2]
        ]
        if not overlapping_fy0:
            out.append(bi)
            continue
        _pw, pip_h, _pr, pip_y = _top_pip_geometry(
            bi, target_width=canvas_w, target_height=canvas_h
        )
        if int(pip_y + pip_h) > min(overlapping_fy0) - margin_px:
            out.append(replace(bi, position="fullscreen"))
        else:
            out.append(bi)
    return tuple(out)


def _sync_hook_title_for_repairs(hook_title: str, repairs: Sequence[WordRepair]) -> str:
    """Synchronize quoted hook banner text when a 1:1 ``remux-subs`` repair updates a word."""
    if not hook_title.strip() or not repairs:
        return hook_title
    punct = "،,؛;:؟?!.\"'«»…()[]{}"
    tokens = hook_title.split()
    changed = False
    for rep in repairs:
        orig_clean = rep.original.strip().strip(punct)
        rep_clean = rep.repaired.strip().strip(punct)
        if not orig_clean or not rep_clean or orig_clean == rep_clean:
            continue
        for idx, tok in enumerate(tokens):
            lead_n = len(tok) - len(tok.lstrip(punct))
            trail_n = len(tok) - len(tok.rstrip(punct))
            core = tok[lead_n : len(tok) - trail_n if trail_n else len(tok)]
            if core == orig_clean:
                lead = tok[:lead_n]
                trail = tok[len(tok) - trail_n :] if trail_n else ""
                tokens[idx] = f"{lead}{rep_clean}{trail}"
                changed = True
    return " ".join(tokens) if changed else hook_title


_EN_DANGLING_HEADLINE_ENDINGS: Final[frozenset[str]] = frozenset(
    {
        "the",
        "a",
        "an",
        "to",
        "of",
        "in",
        "on",
        "for",
        "with",
        "and",
        "or",
        "but",
        "as",
        "by",
        "at",
        "from",
        "into",
        "that",
        "which",
        "who",
    }
)


def _condense_long_hook_headline(
    text: str,
    *,
    dangling_conjunctions: frozenset[str] = frozenset(),
) -> str:
    """Condense a >9-word non-Kurdish paragraph hook into a punchy <=8-word headline."""
    raw = " ".join(str(text or "").split()).strip()
    if not raw:
        return ""
    first_clause = re.split(r"[,;:]", raw, maxsplit=1)[0].strip()
    clause_toks = first_clause.split()
    tokens = clause_toks if 3 <= len(clause_toks) <= 8 else raw.split()[:7]
    dangling = dangling_conjunctions | _EN_DANGLING_HEADLINE_ENDINGS
    while tokens:
        tokens[-1] = tokens[-1].rstrip(" -\u2013\u2014:;,")
        if not tokens[-1]:
            tokens.pop()
            continue
        if len(tokens) > 3 and tokens[-1].strip(".,;:!?\"'-\u2013\u2014").lower() in dangling:
            tokens.pop()
            continue
        break
    return " ".join(t for t in tokens if t).strip()


def _validate_grounded_cards(
    visual_interrupts: Sequence[VisualInterrupt],
    *,
    style: ClientStylePreset,
    source_words: Sequence[Word],
    rtl_script: bool = True,
) -> tuple[VisualInterrupt, ...]:
    """Enforce ``grounded_graphics`` WCAG contrast, RTL BiDi safety, and numeric grounding."""
    from hawedit.grounded_graphics import (
        WCAG_BODY_MIN_CONTRAST,
        WCAG_LARGE_HERO_MIN_CONTRAST,
        SourceToken,
        extract_source_numbers,
        validate_rtl_text_safety,
        verify_numeric_marks_match_source,
        wcag_contrast_ratio,
    )

    bg_r, bg_g, bg_b, _ = style.interrupt_fill_rgba
    card_bg_hex = f"#{bg_r:02X}{bg_g:02X}{bg_b:02X}"
    body_cr = wcag_contrast_ratio(style.inactive_text_hex, card_bg_hex)
    if body_cr < WCAG_BODY_MIN_CONTRAST:
        raise V8CompileError(
            f"Style preset {style.name!r} card body contrast {body_cr:.2f}:1 "
            f"({style.inactive_text_hex} on {card_bg_hex}) < WCAG {WCAG_BODY_MIN_CONTRAST:.1f}:1"
        )
    for border_label, border_hex in (
        ("interrupt_top_border_hex", style.interrupt_top_border_hex),
        ("interrupt_chest_border_hex", style.interrupt_chest_border_hex),
    ):
        accent_cr = wcag_contrast_ratio(border_hex, card_bg_hex)
        if accent_cr < WCAG_LARGE_HERO_MIN_CONTRAST:
            raise V8CompileError(
                f"Style preset {style.name!r} {border_label} contrast {accent_cr:.2f}:1 "
                f"({border_hex} on {card_bg_hex}) < WCAG {WCAG_LARGE_HERO_MIN_CONTRAST:.1f}:1"
            )

    source_tokens = tuple(
        SourceToken(
            token_id=f"w_{idx}",
            span_id="clip",
            text=w.w,
            start_ms=w.start_ms,
            end_ms=max(w.start_ms + 1, w.end_ms),
        )
        for idx, w in enumerate(source_words)
        if w.w.strip()
    )
    validated: list[VisualInterrupt] = []
    for vi in visual_interrupts:
        is_safe, _needs_iso, reason = validate_rtl_text_safety(
            (vi.text_ckb,), rtl_script=rtl_script
        )
        if not is_safe:
            raise V8CompileError(f"Unsafe RTL BiDi sequence in card {vi.text_ckb!r}: {reason}")
        card_nums = extract_source_numbers(
            (
                SourceToken(
                    token_id="card",
                    span_id="card",
                    text=vi.text_ckb,
                    start_ms=vi.start_ms,
                    end_ms=max(vi.start_ms + 1, vi.end_ms),
                ),
            )
        )
        if card_nums and source_tokens:
            check = verify_numeric_marks_match_source(card_nums, source_tokens)
            if not check.matched:
                continue
        validated.append(vi)
    return tuple(validated)


def _merge_split_hard_breaks(
    breaks_ms: Sequence[int],
    split_windows_ms: Sequence[tuple[int, int]],
    duration_ms: int,
    *,
    min_secondary_gap_ms: int = 350,
) -> tuple[int, ...]:
    """Merge interior split-screen boundaries into caption breaks, dropping <350 ms clusters."""
    base_breaks: list[int] = sorted({int(b) for b in breaks_ms if 0 < int(b) < duration_ms})
    split_cands = sorted(
        {
            int(t)
            for s_ms, e_ms in split_windows_ms
            for t in (s_ms, e_ms)
            if 0 < int(t) < duration_ms
        }
    )
    kept: list[int] = list(base_breaks)
    for cand in split_cands:
        if any(abs(cand - existing) < min_secondary_gap_ms for existing in kept):
            continue
        kept.append(cand)
    return tuple(sorted(kept))


def _filter_split_soft_breaks(
    hard_breaks_ms: Sequence[int],
    split_windows_ms: Sequence[tuple[int, int]],
    duration_ms: int,
    *,
    min_gap_ms: int = 350,
) -> tuple[int, ...]:
    """Return interior split boundaries not colliding within ``min_gap_ms`` of hard breaks."""
    anchors: list[int] = sorted({int(b) for b in hard_breaks_ms if 0 < int(b) < duration_ms})
    soft_out: list[int] = []
    for cand in sorted(
        {
            int(t)
            for s_ms, e_ms in split_windows_ms
            for t in (s_ms, e_ms)
            if 0 < int(t) < duration_ms
        }
    ):
        if any(abs(cand - existing) < min_gap_ms for existing in anchors) or any(
            abs(cand - prev_s) < min_gap_ms for prev_s in soft_out
        ):
            continue
        soft_out.append(cand)
    return tuple(soft_out)


class DefaultV8SubtitleRenderer:
    """Default V8 subtitle renderer wired to ``hawedit.v8.tiktok_subs`` (D-383)."""

    def __init__(
        self,
        *,
        fonts_dir: Path | None = None,
        fps: float = 25.0,
        width: int = 1080,
        height: int = 1920,
        y_center_px: int | None = None,
        ffmpeg: Path | None = None,
        style_preset: ClientStylePreset | str | None = None,
        speaker_bio: tuple[str, str | None] | None = None,
        end_card: tuple[str, str | None, str | None] | None = None,
        progress_bar: bool = False,
        show_hook_banner: bool = False,
        show_cards: bool = False,
        platform_profile: PlatformProfile = "reels",
        crop_to_active_band: bool = False,
        keep_overlay: bool = True,
    ) -> None:
        if platform_profile not in _PLATFORM_PROFILES:
            raise V8CompileError(f"Unsupported platform_profile: {platform_profile!r}")
        self._fonts_dir = fonts_dir
        self._fps = fps
        self._width = width
        self._height = height
        self._platform_profile: PlatformProfile = platform_profile
        self._explicit_y_center_px = y_center_px is not None
        self._y_center_px = (
            int(y_center_px)
            if y_center_px is not None
            else _platform_default_y_center_px(platform_profile, height)
        )
        self._hook_y_top_px = 135.0
        self._split_screen_windows_ms: tuple[tuple[int, int], ...] = ()
        self._solo_face_boxes_ms: tuple[tuple[int, int, int, int], ...] = ()
        self._face_boxes_ms: tuple[tuple[int, int, int, int], ...] = ()
        self._protected_boxes_ms: tuple[tuple[int, int, int, int], ...] = ()
        self._broll_avoid_boxes_ms: tuple[tuple[int, int, int, int], ...] = ()
        self._fullscreen_broll_windows_ms: tuple[tuple[int, int], ...] = ()
        self._hard_breaks_ms: tuple[int, ...] = ()
        self._soft_breaks_ms: tuple[int, ...] = ()
        self._cold_open_end_ms: int | None = None
        self._ffmpeg = ffmpeg
        self._style_preset = style_preset
        self._speaker_bio = speaker_bio
        self._end_card = end_card
        self._hyperframes_end_card = end_card
        self._progress_bar = progress_bar
        self._show_hook_banner = show_hook_banner
        self._show_cards = show_cards
        self._crop_to_active_band = bool(crop_to_active_band)
        self._keep_overlay = bool(keep_overlay)
        self._stage_stem: str | None = None

    def set_platform_profile(self, platform_profile: PlatformProfile) -> None:
        """Update target platform safe-zone profile and refresh default caption Y center."""
        if platform_profile not in _PLATFORM_PROFILES:
            raise V8CompileError(f"Unsupported platform_profile: {platform_profile!r}")
        self._platform_profile = platform_profile
        if not self._explicit_y_center_px:
            self._y_center_px = _platform_default_y_center_px(platform_profile, self._height)

    def protect_outro_faces(
        self,
        crops: Sequence[LockedCropWindow],
        source_width: int,
        source_height: int,
        duration_ms: int,
        split_windows: Sequence[tuple[int, int]],
    ) -> None:
        """Leave a crowded or untracked outro clear; delivery includes the CTA in post.txt."""
        if self._end_card is None and self._hyperframes_end_card is None:
            return
        start = max(0, duration_ms - END_CARD_DURATION_MS)
        covered = start
        cw, ch = vertical_crop_size(source_width, source_height, self._width, self._height)
        hf_header_clear = True
        for crop in crops:
            if crop.end_ms <= start or crop.start_ms >= duration_ms:
                continue
            if crop.start_ms > covered or crop.face_height_px <= 0:
                self._end_card = None
                self._hyperframes_end_card = None
                return
            _, height, top = vertical_framing(
                source_height, cw, ch, crop.face_center_y_px, crop.face_height_px
            )
            face_top = (crop.face_center_y_px - crop.face_height_px / 2 - top) / height
            face_bottom = (crop.face_center_y_px + crop.face_height_px / 2 - top) / height
            if face_top < 0.14:
                hf_header_clear = False
            if face_top < 0.72 and face_bottom > 0.13:
                self._end_card = None
            covered = max(covered, crop.end_ms)
        if covered < duration_ms or any(s < duration_ms and e > start for s, e in split_windows):
            self._end_card = None
            self._hyperframes_end_card = None
        elif not hf_header_clear:
            self._hyperframes_end_card = None

    def set_hook_y_top_px(self, hook_y_top_px: float) -> None:
        self._hook_y_top_px = hook_y_top_px

    def _refresh_face_boxes(self) -> None:
        if not self._split_screen_windows_ms:
            self._face_boxes_ms = self._solo_face_boxes_ms
            return
        # Trim split-screen intervals out of solo face boxes so dual-pane faces exclusively govern
        # split windows without stale solo face boxes lingering across the same timestamps.
        trimmed_solo: list[tuple[int, int, int, int]] = []
        for s_ms, e_ms, y0, y1 in self._solo_face_boxes_ms:
            rem: list[tuple[int, int]] = [(s_ms, e_ms)]
            for sw_s, sw_e in self._split_screen_windows_ms:
                next_rem: list[tuple[int, int]] = []
                for rs, re_ in rem:
                    if sw_e <= rs or sw_s >= re_:
                        next_rem.append((rs, re_))
                    else:
                        if rs < sw_s:
                            next_rem.append((rs, sw_s))
                        if sw_e < re_:
                            next_rem.append((sw_e, re_))
                rem = next_rem
            for rs, re_ in rem:
                if re_ > rs:
                    trimmed_solo.append((rs, re_, y0, y1))
        dual_boxes = synthesize_dual_pane_face_boxes(
            self._split_screen_windows_ms,
            canvas_w=self._width,
            canvas_h=self._height,
        )
        self._face_boxes_ms = (*trimmed_solo, *dual_boxes)

    def set_split_screen_windows(self, windows_ms: Sequence[tuple[int, int]]) -> None:
        self._split_screen_windows_ms = tuple((int(s), int(e)) for s, e in windows_ms if e > s)
        self._refresh_face_boxes()

    def set_face_boxes(
        self,
        crops: Sequence[LockedCropWindow],
        source_width: int,
        source_height: int,
        *,
        split_timings: Sequence[tuple[int, int]] = (),
    ) -> None:
        """Project locked crop face bounding boxes into 1080x1920 vertical canvas coordinates."""
        if split_timings:
            self._split_screen_windows_ms = tuple(
                (int(s), int(e)) for s, e in split_timings if e > s
            )
        if not crops or source_width <= 0 or source_height <= 0:
            self._solo_face_boxes_ms = ()
            self._refresh_face_boxes()
            return
        cw, ch = vertical_crop_size(source_width, source_height, self._width, self._height)
        boxes: list[tuple[int, int, int, int]] = []
        for crop in crops:
            if crop.end_ms <= crop.start_ms or crop.face_height_px <= 0:
                continue
            _, height, top = vertical_framing(
                source_height, cw, ch, crop.face_center_y_px, crop.face_height_px
            )
            if height <= 0:
                continue
            # Include forehead/hair headroom (~0.45*face_h) and chin margin (~0.15*face_h).
            f_top_norm = (crop.face_center_y_px - crop.face_height_px * 0.95 - top) / float(height)
            f_bot_norm = (crop.face_center_y_px + crop.face_height_px * 0.65 - top) / float(height)
            f_top_px = max(0, min(self._height, int(round(f_top_norm * self._height))))
            f_bot_px = max(f_top_px, min(self._height, int(round(f_bot_norm * self._height))))
            boxes.append((int(crop.start_ms), int(crop.end_ms), f_top_px, f_bot_px))
        self._solo_face_boxes_ms = tuple(boxes)
        self._refresh_face_boxes()

    def set_protected_boxes(
        self,
        boxes_ms: Sequence[tuple[int, int, int, int]],
    ) -> None:
        """Set non-face protected vertical boxes ``(start_ms, end_ms, top_px, bot_px)``."""
        self._protected_boxes_ms = tuple(
            (int(s), int(e), int(t), int(b)) for s, e, t, b in boxes_ms if e > s and b > t
        )

    def set_broll_boxes(self, b_roll: Sequence[BRollItem]) -> None:
        """Register active ``top_pip`` and ``fullscreen`` B-roll windows for safe overlays."""
        self._broll_avoid_boxes_ms = _top_pip_broll_avoid_boxes(
            b_roll, canvas_w=self._width, canvas_h=self._height
        )
        self._fullscreen_broll_windows_ms = tuple(
            (int(bi.start_ms), int(bi.start_ms + bi.duration_ms))
            for bi in b_roll
            if bi.position == "fullscreen" and bi.duration_ms > 0
        )

    def set_hard_breaks_ms(self, breaks_ms: Sequence[int]) -> None:
        self._hard_breaks_ms = tuple(int(b) for b in breaks_ms if b > 0)

    def set_soft_breaks_ms(self, breaks_ms: Sequence[int]) -> None:
        self._soft_breaks_ms = tuple(int(b) for b in breaks_ms if b > 0)

    def set_cold_open_end_ms(self, end_ms: int | None) -> None:
        self._cold_open_end_ms = int(end_ms) if end_ms and end_ms > 0 else None

    def render_subtitles(
        self,
        *,
        words: Sequence[Word],
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: SubtitleEngine,
    ) -> SubtitleArtifact:
        fonts_dir = _resolve_fonts_dir(self._fonts_dir)
        power_indices = frozenset(
            beat.power_word_index
            for beat in script.caption_beats
            if beat.power_word_index is not None
        )
        vis_interrupts = (
            tuple(
                (
                    max(VISUAL_INTERRUPT_MIN_START_MS, vi.start_ms),
                    vi.end_ms,
                    vi.text_ckb,
                    vi.position,
                )
                for vi in script.visual_interrupts
                if vi.end_ms > max(VISUAL_INTERRUPT_MIN_START_MS, vi.start_ms)
            )
            if self._show_cards
            else ()
        )
        eff_hook_title = (script.hook_title_ckb or None) if self._show_hook_banner else None
        rendered_caption_bboxes: list[tuple[int, int, int, int]] = []
        blocked_bio_windows = (
            *self._fullscreen_broll_windows_ms,
            *self._split_screen_windows_ms,
        )
        bio_end_card_start_ms = (
            max(0, clip_duration_ms - END_CARD_DURATION_MS) if self._end_card is not None else None
        )
        bio_win = (
            resolve_speaker_bio_window_ms(
                clip_duration_ms,
                blocked_windows_ms=blocked_bio_windows,
                end_card_start_ms=bio_end_card_start_ms,
            )
            if self._speaker_bio is not None
            else None
        )
        hf_bio_end_card_start_ms = (
            max(0, clip_duration_ms - END_CARD_DURATION_MS)
            if self._hyperframes_end_card is not None
            else None
        )
        hf_bio_win = (
            resolve_speaker_bio_window_ms(
                clip_duration_ms,
                blocked_windows_ms=blocked_bio_windows,
                end_card_start_ms=hf_bio_end_card_start_ms,
            )
            if self._speaker_bio is not None
            else None
        )
        try:
            chunks = pace_viral_captions(
                words,
                duration_ms=clip_duration_ms,
                power_word_indices=power_indices,
                hard_breaks_ms=self._hard_breaks_ms,
                soft_breaks_ms=self._soft_breaks_ms,
            )
            ass_text = build_viral_tiktok_ass(
                chunks,
                clip_in_ms=0,
                clip_duration_ms=clip_duration_ms,
                play_res_x=self._width,
                play_res_y=self._height,
                hook_title_ckb=eff_hook_title,
                hook_y_top_px=min(self._hook_y_top_px, self._height - 1),
                split_screen_windows_ms=self._split_screen_windows_ms,
                protected_boxes_ms=self._protected_boxes_ms,
                face_boxes_ms=self._face_boxes_ms,
                extra_avoid_boxes_ms=self._broll_avoid_boxes_ms,
                visual_interrupts=vis_interrupts,
                style_preset=self._style_preset,
                speaker_bio=self._speaker_bio,
                speaker_bio_window_ms=bio_win,
                end_card=self._end_card,
                platform_profile=self._platform_profile,
                resolved_caption_bboxes_out=rendered_caption_bboxes,
            )
        except (TikTokSubtitleError, ValueError) as exc:
            raise V8CompileError(f"Viral subtitle chunking/ASS build failed: {exc}") from exc

        ass_path = out_dir / (
            f"{self._stage_stem}.ass" if self._stage_stem else f"{script.clip_id}.v8.ass"
        )
        write_text_atomic(ass_path, ass_text)

        if engine == "libass":
            return SubtitleArtifact(
                engine="libass",
                ass_path=ass_path,
                overlay_path=None,
                chunk_count=len(chunks),
                chunks=chunks,
                caption_bboxes_ms=tuple(rendered_caption_bboxes),
            )

        font_path = fonts_dir / "Vazirmatn.ttf"
        if not font_path.is_file():
            raise V8CompileError(f"Missing required Sorani font for overlay: {font_path}")
        if self._stage_stem:
            overlay_path = out_dir / f"{self._stage_stem}.mov"
        elif not self._keep_overlay:
            # Stage temporary bulky alpha MOV on fast local SSD temp dir rather than HDD out_dir.
            safe_cid = _safe_clip_media_id(script.clip_id)
            overlay_path = (
                Path(tempfile.gettempdir())
                / f"hawedit-{safe_cid}-{uuid.uuid4().hex[:8]}.v8.overlay.mov"
            )
        else:
            overlay_path = out_dir / f"{script.clip_id}.v8.overlay.mov"
        if engine == "hyperframes":
            hf_protected_boxes = (
                (*self._protected_boxes_ms, *self._broll_avoid_boxes_ms)
                if self._broll_avoid_boxes_ms
                else self._protected_boxes_ms
            )
            try:
                render_hyperframes_overlay_video(
                    chunks,
                    duration_ms=clip_duration_ms,
                    output_mov_or_webm=overlay_path,
                    font_path=font_path,
                    hook_title_ckb=eff_hook_title,
                    fps=self._fps,
                    width=self._width,
                    height=self._height,
                    y_center_px=self._y_center_px,
                    hook_y_top_px=self._hook_y_top_px,
                    split_screen_windows_ms=self._split_screen_windows_ms,
                    face_boxes_ms=self._face_boxes_ms,
                    protected_boxes_ms=hf_protected_boxes,
                    visual_interrupts=vis_interrupts,
                    style_preset=self._style_preset,
                    speaker_bio=self._speaker_bio,
                    speaker_bio_window_ms=hf_bio_win,
                    end_card=self._hyperframes_end_card,
                    cold_open_end_ms=getattr(self, "_cold_open_end_ms", None),
                    progress_bar=self._progress_bar,
                    platform_profile=self._platform_profile,
                )
            except BaseException as exc:
                if not self._keep_overlay and not self._stage_stem:
                    overlay_path.unlink(missing_ok=True)
                    overlay_band_metadata_path(overlay_path).unlink(missing_ok=True)
                if isinstance(
                    exc, TikTokSubtitleError | RuntimeError | ValueError | FileNotFoundError
                ):
                    raise V8CompileError(
                        f"HyperFrames motion-graphics overlay failed: {exc}"
                    ) from exc
                raise
            return SubtitleArtifact(
                engine="hyperframes",
                ass_path=ass_path,
                overlay_path=overlay_path,
                chunk_count=len(chunks),
                chunks=chunks,
                caption_bboxes_ms=tuple(rendered_caption_bboxes),
            )
        try:
            render_tiktok_overlay_video(
                chunks,
                duration_ms=clip_duration_ms,
                output_mov_or_mkv=overlay_path,
                font_path=font_path,
                hook_title_ckb=eff_hook_title,
                fps=self._fps,
                width=self._width,
                height=self._height,
                y_center_px=self._y_center_px,
                hook_y_top_px=self._hook_y_top_px,
                split_screen_windows_ms=self._split_screen_windows_ms,
                protected_boxes_ms=self._protected_boxes_ms,
                face_boxes_ms=self._face_boxes_ms,
                extra_avoid_boxes_ms=self._broll_avoid_boxes_ms,
                visual_interrupts=vis_interrupts,
                ffmpeg=self._ffmpeg,
                style_preset=self._style_preset,
                speaker_bio=self._speaker_bio,
                speaker_bio_window_ms=bio_win,
                end_card=self._end_card,
                platform_profile=self._platform_profile,
                crop_to_active_band=self._crop_to_active_band,
                resolved_caption_bboxes_out=rendered_caption_bboxes,
            )
        except BaseException as exc:
            if not self._keep_overlay and not self._stage_stem:
                overlay_path.unlink(missing_ok=True)
                overlay_band_metadata_path(overlay_path).unlink(missing_ok=True)
            if isinstance(exc, TikTokSubtitleError | RuntimeError | ValueError | FileNotFoundError):
                raise V8CompileError(f"Skia TikTok subtitle overlay render failed: {exc}") from exc
            raise

        return SubtitleArtifact(
            engine="skia",
            ass_path=ass_path,
            overlay_path=overlay_path,
            chunk_count=len(chunks),
            chunks=chunks,
            caption_bboxes_ms=tuple(rendered_caption_bboxes),
        )


_ASD_CUDA_PROBE_LOCK: Final = threading.Lock()
_ASD_CUDA_PROBE_CACHE: dict[tuple[str, int], bool] = {}


def _probe_asd_cuda_device_ready(onnx_model_path: Path | None, gpu_device_id: int) -> bool:
    """Verify CUDA ONNX execution initializes on ``gpu_device_id`` (fail-stop on corrupt ONNX)."""
    if not cuda_onnx_available():
        return False
    if onnx_model_path is None or not onnx_model_path.is_file():
        return False
    key = (str(onnx_model_path.resolve()), int(gpu_device_id))
    with _ASD_CUDA_PROBE_LOCK:
        cached = _ASD_CUDA_PROBE_CACHE.get(key)
        if cached is not None:
            return cached
    from hawedit.v8.asd import ActiveSpeakerError, preflight_asd_onnx

    try:
        preflight_asd_onnx(onnx_model_path, gpu_device_id=gpu_device_id, use_gpu=True)
        ok = True
    except ActiveSpeakerError as exc:
        msg = str(exc).lower()
        cuda_only = any(
            tok in msg
            for tok in (
                "cudaexecutionprovider",
                "cuda",
                "cudnn",
                "cublas",
                "nvrtc",
                "nvcuda",
                "libcuda",
                "device_id",
            )
        ) and not any(
            tok in msg for tok in ("protobuf", "invalid_graph", "corrupt", "sha256", "checksum")
        )
        if not cuda_only:
            raise
        # Verify the ONNX file loads on CPU so corrupt models fail-stop rather than cache False.
        preflight_asd_onnx(onnx_model_path, gpu_device_id=None, use_gpu=False)
        ok = False
    with _ASD_CUDA_PROBE_LOCK:
        _ASD_CUDA_PROBE_CACHE[key] = ok
    return ok


class DefaultV8ActiveSpeakerTracker:
    """Default V8 active speaker tracker wired to YuNet + ``hawedit.v8.asd`` (D-385)."""

    def __init__(
        self,
        *,
        onnx_model_path: Path | None = None,
        yunet_model_path: Path | None = None,
        sample_fps: float = 5.0,
        ffmpeg: Path | None = None,
        precomputed_proxy: Path | None = None,
        precomputed_wav: Path | None = None,
        source_dims: tuple[int, int] | None = None,
        use_gpu: bool | None = None,
        gpu_device_id: int = 0,
    ) -> None:
        self._onnx_model_path = _resolve_default_asd_onnx(onnx_model_path)
        self._yunet_model_path = _resolve_default_yunet(yunet_model_path)
        self._sample_fps = (
            25.0 if (self._onnx_model_path is not None and sample_fps == 5.0) else sample_fps
        )
        self._ffmpeg = ffmpeg
        self._precomputed_proxy = precomputed_proxy
        self._precomputed_wav = precomputed_wav
        self._source_dims = source_dims
        self._gpu_device_id = int(gpu_device_id)
        self._use_gpu = (
            bool(use_gpu)
            if use_gpu is not None
            else _probe_asd_cuda_device_ready(self._onnx_model_path, self._gpu_device_id)
        )
        self.last_detections: tuple[FaceDetectionFrame, ...] = ()
        self.last_scores: tuple[ActiveSpeakerScore, ...] = ()
        self.last_proxy_dims: tuple[int, int] | None = None
        self.last_frames_gray: tuple[Any, ...] = ()
        self.last_proxy_fps: float = self._sample_fps
        self.last_frames_fps: float = self._sample_fps

    def plan_locked_crops(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        shot_cuts_ms: Sequence[int] = (),
    ) -> tuple[LockedCropWindow, ...]:
        import cv2
        import numpy as np

        binary = _resolve_ffmpeg(self._ffmpeg)
        src_w, src_h = (
            self._source_dims
            if self._source_dims is not None
            else _probe_video_dims(source_mp4, ffmpeg=binary)
        )
        duration_ms = clip_out_ms - clip_in_ms
        if self._yunet_model_path is not None and not self._yunet_model_path.is_file():
            raise V8CompileError(f"Missing YuNet face detector model: {self._yunet_model_path}")

        with tempfile.TemporaryDirectory(prefix="hawedit-v8-asd-") as tmp_dir:
            tmp = Path(tmp_dir)
            proxy_mp4 = (
                self._precomputed_proxy
                if self._precomputed_proxy is not None and self._precomputed_proxy.is_file()
                else _extract_clip_proxy(
                    source_mp4,
                    clip_in_ms,
                    clip_out_ms,
                    tmp / "asd_proxy.mp4",
                    ffmpeg=binary,
                    width=640,
                    fps=self._sample_fps,
                )
            )
            clip_wav = (
                self._precomputed_wav
                if self._precomputed_wav is not None and self._precomputed_wav.is_file()
                else _extract_clip_wav(
                    source_mp4, clip_in_ms, clip_out_ms, tmp / "asd_clip.wav", ffmpeg=binary
                )
            )

            cap = cv2.VideoCapture(str(proxy_mp4))
            if not cap.isOpened():
                raise V8CompileError(f"OpenCV failed to open ASD proxy: {proxy_mp4}")
            try:
                proxy_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                proxy_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                fps = float(cap.get(cv2.CAP_PROP_FPS)) or self._sample_fps
                det_scale = min(1.0, 640.0 / max(1, proxy_w), 360.0 / max(1, proxy_h))
                det_w = max(64, int(round(proxy_w * det_scale)))
                det_h = max(64, int(round(proxy_h * det_scale)))
                inv_det_sx = proxy_w / float(det_w)
                inv_det_sy = proxy_h / float(det_h)
                yunet_detector: Any = None
                if self._yunet_model_path is not None and hasattr(cv2, "FaceDetectorYN"):
                    yunet_detector = cv2.FaceDetectorYN.create(
                        str(self._yunet_model_path),
                        "",
                        (det_w, det_h),
                        score_threshold=0.55,
                        nms_threshold=0.3,
                        top_k=10,
                    )
                cv2_mod: Any = cv2
                cascades_root = Path(cv2_mod.data.haarcascades)
                frontal = cv2.CascadeClassifier(
                    str(cascades_root / "haarcascade_frontalface_default.xml")
                )
                profile = cv2.CascadeClassifier(str(cascades_root / "haarcascade_profileface.xml"))
                if frontal.empty() or profile.empty():
                    raise V8CompileError("OpenCV Haar face cascades failed to load")

                frames_gray: list[Any] = []
                frame_times_ms: list[int] = []
                frame_epochs: list[int] = []
                kf_records: list[tuple[int, int, int, list[FaceDetectionFrame]]] = []
                active_tracks: dict[int, tuple[float, float]] = {}
                next_track_id = 1
                sorted_cuts = sorted(c for c in shot_cuts_ms if 0 < c < duration_ms)
                det_stride = 5 if fps >= 15.0 else 1
                forced_frames: set[int] = set()
                for c_ms in sorted_cuts:
                    cf = int(round((c_ms / 1000.0) * fps))
                    for d_f in (-1, 0, 1):
                        if cf + d_f >= 0:
                            forced_frames.add(cf + d_f)
                cut_idx = 0
                shot_epoch = 0
                prev_thumb: Any = None
                force_next = False
                frame_idx = 0
                while True:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    cur_f = frame_idx
                    at_ms = int(round((cur_f / fps) * 1000.0))
                    frame_idx += 1
                    if at_ms >= duration_ms:
                        break
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    frames_gray.append(gray)
                    frame_times_ms.append(at_ms)

                    crossed_cut = False
                    while cut_idx < len(sorted_cuts) and at_ms >= sorted_cuts[cut_idx]:
                        active_tracks.clear()
                        cut_idx += 1
                        crossed_cut = True
                    cur_thumb = cv2.resize(gray, (64, 36), interpolation=cv2.INTER_AREA).astype(
                        np.float32
                    )
                    mad_jump = (
                        prev_thumb is not None
                        and float(np.mean(np.abs(cur_thumb - prev_thumb))) > 18.0
                    )
                    prev_thumb = cur_thumb
                    if crossed_cut or mad_jump:
                        shot_epoch += 1
                        active_tracks.clear()
                    frame_epochs.append(shot_epoch)

                    run_det = (
                        det_stride == 1
                        or cur_f == 0
                        or (cur_f % det_stride == 0)
                        or (cur_f in forced_frames)
                        or crossed_cut
                        or mad_jump
                        or force_next
                    )
                    force_next = bool(mad_jump or crossed_cut)
                    if not run_det:
                        continue

                    raw_boxes: list[
                        tuple[float, float, float, float, tuple[float, ...] | None]
                    ] = []
                    if yunet_detector is not None:
                        det_in = (
                            cv2.resize(frame, (det_w, det_h), interpolation=cv2.INTER_AREA)
                            if (det_w != proxy_w or det_h != proxy_h)
                            else frame
                        )
                        _, y_faces = yunet_detector.detect(det_in)
                        if y_faces is not None:
                            faces_rows: Any = y_faces
                            for row in faces_rows:
                                lm: tuple[float, ...] | None = None
                                if len(row) >= 14:
                                    cand_lm = tuple(
                                        float(row[i]) * (inv_det_sx if i % 2 == 0 else inv_det_sy)
                                        for i in range(4, 14)
                                    )
                                    if all(math.isfinite(v) for v in cand_lm):
                                        lm = cand_lm
                                raw_boxes.append(
                                    (
                                        float(row[0]) * inv_det_sx,
                                        float(row[1]) * inv_det_sy,
                                        float(row[2]) * inv_det_sx,
                                        float(row[3]) * inv_det_sy,
                                        lm,
                                    )
                                )
                    else:
                        min_side = max(24, int(round(proxy_w * 0.06)))
                        f_hits: Any = frontal.detectMultiScale(
                            gray, scaleFactor=1.1, minNeighbors=5, minSize=(min_side, min_side)
                        )
                        p_hits: Any = profile.detectMultiScale(
                            gray, scaleFactor=1.1, minNeighbors=5, minSize=(min_side, min_side)
                        )
                        pf_hits: Any = profile.detectMultiScale(
                            cv2.flip(gray, 1),
                            scaleFactor=1.1,
                            minNeighbors=5,
                            minSize=(min_side, min_side),
                        )
                        for bx, by, bw, bh in f_hits:
                            raw_boxes.append((float(bx), float(by), float(bw), float(bh), None))
                        for bx, by, bw, bh in p_hits:
                            raw_boxes.append((float(bx), float(by), float(bw), float(bh), None))
                        for bx, by, bw, bh in pf_hits:
                            raw_boxes.append(
                                (
                                    float(proxy_w - (int(bx) + int(bw))),
                                    float(by),
                                    float(bw),
                                    float(bh),
                                    None,
                                )
                            )

                    # Deduplicate overlapping frontal/profile boxes (NMS IoU > 0.40) and
                    # discard spurious top-edge artifacts.
                    raw_boxes.sort(key=lambda b: b[2] * b[3], reverse=True)
                    deduped: list[tuple[float, float, float, float, tuple[float, ...] | None]] = []
                    for bx, by, bw, bh, lm in raw_boxes:
                        if bw <= 16.0 or bh <= 16.0 or (by + bh * 0.5) < proxy_h * 0.06:
                            continue
                        overlap = False
                        for kx, ky, kw, kh, _ in deduped:
                            ix0, iy0 = max(bx, kx), max(by, ky)
                            ix1, iy1 = min(bx + bw, kx + kw), min(by + bh, ky + kh)
                            inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
                            union = bw * bh + kw * kh - inter
                            if union > 0.0 and inter / union > 0.40:
                                overlap = True
                                break
                        if not overlap:
                            deduped.append((bx, by, bw, bh, lm))

                    used_ids: set[int] = set()
                    cur_dets: list[FaceDetectionFrame] = []
                    for fx, fy, fw, fh, lm in deduped:
                        cx = max(0.0, min(float(proxy_w - 1), fx + fw * 0.5))
                        cy = max(0.0, min(float(proxy_h - 1), fy + fh * 0.5))
                        best_tid: int | None = None
                        best_dist = proxy_w * 0.14
                        for tid, (px, py) in active_tracks.items():
                            if tid in used_ids:
                                continue
                            dist = math.hypot(cx - px, cy - py)
                            if dist < best_dist:
                                best_dist = dist
                                best_tid = tid
                        if best_tid is None:
                            best_tid = next_track_id
                            next_track_id += 1
                        used_ids.add(best_tid)
                        active_tracks[best_tid] = (cx, cy)
                        cur_dets.append(
                            FaceDetectionFrame(
                                at_ms=at_ms,
                                track_id=best_tid,
                                cx=cx,
                                cy=cy,
                                w=fw,
                                h=fh,
                                landmarks=lm,
                            )
                        )
                    kf_records.append((cur_f, at_ms, shot_epoch, cur_dets))

                # Expand stride-5 keyframe detections onto every intermediate 25fps frame via
                # linear bbox + 5-pt landmark interpolation within each continuous shot epoch.
                detections: list[FaceDetectionFrame] = []
                n_total_f = len(frame_times_ms)
                for rec_i, (kf_f, _kf_ms, kf_ep, kf_dets) in enumerate(kf_records):
                    detections.extend(kf_dets)
                    if rec_i + 1 < len(kf_records):
                        nxt_f, _nxt_ms, nxt_ep, nxt_dets = kf_records[rec_i + 1]
                        if nxt_f <= kf_f + 1:
                            continue
                        if nxt_ep == kf_ep:
                            by_tid_a = {d.track_id: d for d in kf_dets}
                            by_tid_b = {d.track_id: d for d in nxt_dets}
                            span_f = float(nxt_f - kf_f)
                            for mid_f in range(kf_f + 1, nxt_f):
                                alpha = (mid_f - kf_f) / span_f
                                mid_ms = frame_times_ms[mid_f]
                                for tid, da in by_tid_a.items():
                                    db = by_tid_b.get(tid)
                                    if db is not None:
                                        lm_i: tuple[float, ...] | None = None
                                        if (
                                            da.landmarks is not None
                                            and db.landmarks is not None
                                            and len(da.landmarks) == len(db.landmarks)
                                        ):
                                            lm_i = tuple(
                                                va + (vb - va) * alpha
                                                for va, vb in zip(
                                                    da.landmarks, db.landmarks, strict=True
                                                )
                                            )
                                        detections.append(
                                            FaceDetectionFrame(
                                                at_ms=mid_ms,
                                                track_id=tid,
                                                cx=da.cx + (db.cx - da.cx) * alpha,
                                                cy=da.cy + (db.cy - da.cy) * alpha,
                                                w=da.w + (db.w - da.w) * alpha,
                                                h=da.h + (db.h - da.h) * alpha,
                                                landmarks=lm_i,
                                            )
                                        )
                                    else:
                                        detections.append(replace(da, at_ms=mid_ms))
                        else:
                            for mid_f in range(kf_f + 1, nxt_f):
                                if frame_epochs[mid_f] == kf_ep:
                                    mid_ms = frame_times_ms[mid_f]
                                    for da in kf_dets:
                                        detections.append(replace(da, at_ms=mid_ms))
                    elif kf_f + 1 < n_total_f:
                        for mid_f in range(kf_f + 1, n_total_f):
                            if frame_epochs[mid_f] == kf_ep:
                                mid_ms = frame_times_ms[mid_f]
                                for da in kf_dets:
                                    detections.append(replace(da, at_ms=mid_ms))
                detections.sort(key=lambda d: (d.at_ms, d.track_id))
            finally:
                cap.release()

            if not detections:
                raise ActiveSpeakerError(
                    f"Active speaker detection found zero faces in {source_mp4.name} "
                    f"[{clip_in_ms}, {clip_out_ms}] ms (strict fail-stop: pass --no-asd / "
                    "enable_asd=False for static-centre framing)"
                )

            try:
                scores = score_active_speakers(
                    proxy_mp4,
                    clip_wav,
                    detections,
                    onnx_model_path=self._onnx_model_path,
                    gpu_device_id=self._gpu_device_id,
                    use_gpu=self._use_gpu,
                    frames_gray=frames_gray,
                    frames_fps=fps,
                )
                proxy_crops = compute_locked_shot_crops(
                    detections,
                    scores,
                    source_width=proxy_w,
                    source_height=proxy_h,
                    shot_cuts_ms=shot_cuts_ms,
                    clip_duration_ms=duration_ms,
                )
            except (ActiveSpeakerError, FileNotFoundError, ValueError) as exc:
                raise V8CompileError(f"Active speaker detection failed: {exc}") from exc

            sx = src_w / float(proxy_w)
            sy = src_h / float(proxy_h)
            self.last_detections = tuple(detections)
            self.last_scores = tuple(scores)
            self.last_proxy_dims = (proxy_w, proxy_h)
            self.last_frames_gray = tuple(frames_gray)
            self.last_proxy_fps = fps
            self.last_frames_fps = fps
            return tuple(
                LockedCropWindow(
                    start_ms=c.start_ms,
                    end_ms=c.end_ms,
                    focus_x_px=max(0, min(src_w - 1, int(round(c.focus_x_px * sx)))),
                    face_center_y_px=max(0, min(src_h - 1, int(round(c.face_center_y_px * sy)))),
                    face_height_px=(
                        max(1, min(src_h, int(round(c.face_height_px * sy))))
                        if c.face_height_px > 0
                        else 0
                    ),
                    active_track_id=c.active_track_id,
                )
                for c in proxy_crops
            )


_WINDOWS_RESERVED_MEDIA_STEMS: Final[frozenset[str]] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10)}
)
_MAX_SOCIAL_POST_BYTES: Final[int] = 64 * 1024
_MAX_SOCIAL_VARIANT_TOTAL_BYTES: Final[int] = 512 * 1024 * 1024


def _safe_clip_media_id(stem: str, *, default: str = "clip") -> str:
    """Sanitize and UTF-8-byte-cap ``source_mp4.stem`` into a valid ``validate_media_id``."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"^[\s.]+|[\s.]+$", "", cleaned)
    if not cleaned:
        cleaned = (
            f"{default}-{hashlib.sha256(stem.encode('utf-8', errors='replace')).hexdigest()[:12]}"
            if stem
            else default
        )
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_MEDIA_STEMS:
        cleaned = f"{default}_{cleaned}"
    raw = cleaned.encode("utf-8")
    if len(raw) > 180:
        digest = hashlib.sha256(stem.encode("utf-8", errors="replace")).hexdigest()[:12]
        reserve = max(5, len(default) + 1)
        prefix = re.sub(
            r"[\s.]+$",
            "",
            raw[: 180 - 1 - len(digest) - reserve].decode("utf-8", errors="ignore"),
        )
        cleaned = f"{prefix}-{digest}" if prefix else f"{default}-{digest}"
        cleaned = re.sub(r"^[\s.]+", "", re.sub(r"\.{2,}", ".", cleaned))
        if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_MEDIA_STEMS:
            cleaned = f"{default}_{cleaned}"
    return validate_media_id(cleaned)


@functools.lru_cache(maxsize=64)
def _cached_source_sha256(resolved_path: str, mtime_ns: int, size: int) -> str:
    """Backward-compatible wrapper; production render uses ``cached_file_sha256`` directly."""
    _ = (mtime_ns, size)
    return cached_file_sha256(Path(resolved_path), force_full=True)


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(8):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 7:
                raise
            time.sleep(0.005 * (attempt + 1))


def _apply_speech_rescue_to_wav(
    wav_path: Path,
    *,
    mode: SpeechRescueMode,
    gtcrn_onnx_path: Path | None = None,
) -> SpeechRescueReport:
    """Run adaptive speech rescue on a 16-bit PCM WAV; rewrite atomically only if modified."""
    import numpy as np

    from hawedit.audio_craft import AudioCraftError, apply_adaptive_speech_rescue

    if not wav_path.is_file():
        raise V8CompileError(f"Speech rescue WAV not found: {wav_path}")
    try:
        with wave.open(str(wav_path), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nf = wf.getnframes()
            raw = wf.readframes(nf)
    except (OSError, wave.Error, EOFError) as exc:
        raise V8CompileError(f"Failed reading WAV for speech rescue {wav_path}: {exc}") from exc
    if sw != 2 or ch not in (1, 2) or sr <= 0 or nf <= 0:
        raise V8CompileError(
            f"Unsupported WAV format for speech rescue {wav_path}: ch={ch}, sw={sw}, sr={sr}"
        )
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    pcm = samples.reshape(nf, ch) if ch > 1 else samples
    try:
        rescued, report = apply_adaptive_speech_rescue(
            pcm, sr, mode=mode, gtcrn_onnx_path=gtcrn_onnx_path
        )
    except (AudioCraftError, ValueError, FileNotFoundError) as exc:
        raise V8CompileError(f"Adaptive speech rescue failed ({mode}): {exc}") from exc
    if report.action_taken in ("wpe", "gtcrn", "wpe+gtcrn"):
        clipped = np.clip(rescued, -1.0, 1.0)
        int16_data = np.rint(clipped * 32767.0).astype("<i2")
        staged = wav_path.with_name(f".{uuid.uuid4().hex[:8]}.rescue.wav")
        try:
            with wave.open(str(staged), "wb") as wf_out:
                wf_out.setnchannels(ch)
                wf_out.setsampwidth(2)
                wf_out.setframerate(sr)
                wf_out.writeframes(int16_data.tobytes())
            replace_atomic(staged, wav_path)
        finally:
            staged.unlink(missing_ok=True)
    return report


def _slice_16k_mono_wav_from_48k(
    source_wav_48k: Path,
    spans: Sequence[tuple[int, int]],
    wav_out: Path,
) -> Path:
    """Slice spans directly from 48 kHz stereo PCM WAV into a 16 kHz mono WAV (zero FFmpeg)."""
    import numpy as np

    if not source_wav_48k.is_file():
        raise V8CompileError(f"Episode 48 kHz WAV missing: {source_wav_48k}")
    try:
        with wave.open(str(source_wav_48k), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            total_frames = wf.getnframes()
            if sw != 2 or sr <= 0 or ch not in (1, 2) or total_frames <= 0:
                raise V8CompileError(
                    f"Invalid episode 48k WAV {source_wav_48k}: ch={ch}, sw={sw}, sr={sr}"
                )
            chunks: list[Any] = []
            for s_ms, e_ms in spans:
                start_f = max(0, min(total_frames, int(round(s_ms * sr / 1000.0))))
                end_f = max(start_f, min(total_frames, int(round(e_ms * sr / 1000.0))))
                want_f = max(1, end_f - start_f)
                wf.setpos(min(start_f, max(0, total_frames - 1)))
                raw = wf.readframes(want_f)
                arr = np.frombuffer(raw, dtype="<i2").astype(np.float32)
                if ch > 1:
                    n_full = (arr.size // ch) * ch
                    mono = arr[:n_full].reshape(-1, ch).mean(axis=1)
                else:
                    mono = arr
                if mono.size == 0:
                    continue
                if sr == 48_000:
                    n3 = (mono.size // 3) * 3
                    ds = (
                        mono[:n3].reshape(-1, 3).mean(axis=1)
                        if n3 >= 3
                        else np.array([float(mono.mean())], dtype=np.float32)
                    )
                elif sr == 16_000:
                    ds = mono
                else:
                    n_out = max(1, int(round(mono.size * 16_000 / sr)))
                    ds = np.interp(
                        np.linspace(0.0, 1.0, n_out, endpoint=False),
                        np.linspace(0.0, 1.0, mono.size, endpoint=False),
                        mono,
                    ).astype(np.float32)
                chunks.append(ds)
    except (OSError, wave.Error, EOFError) as exc:
        raise V8CompileError(f"Failed slicing 48k WAV {source_wav_48k}: {exc}") from exc
    if not chunks:
        raise V8CompileError(f"Empty audio slice from {source_wav_48k} for {len(spans)} span(s)")
    merged = np.clip(np.concatenate(chunks), -32768.0, 32767.0).astype("<i2")
    wav_out.parent.mkdir(parents=True, exist_ok=True)
    staged = wav_out.with_name(f".{uuid.uuid4().hex[:8]}.16k.wav")
    try:
        with wave.open(str(staged), "wb") as wf_out:
            wf_out.setnchannels(1)
            wf_out.setsampwidth(2)
            wf_out.setframerate(16_000)
            wf_out.writeframes(merged.tobytes())
        replace_atomic(staged, wav_out)
    finally:
        staged.unlink(missing_ok=True)
    return wav_out


class DefaultV8ClipRenderer:
    """Default V8 NVENC/x264 clip renderer wired to ``hawedit.render.render_clip``."""

    def __init__(
        self,
        *,
        source_width: int,
        source_height: int,
        silence_plan: SilencePlan | None = None,
        assembly_spans: Sequence[AssemblySpan] | None = None,
        work_dir: Path | None = None,
        gpu_index: int | None = None,
    ) -> None:
        if gpu_index is not None and (type(gpu_index) is not int or gpu_index < 0):
            raise V8CompileError(f"gpu_index must be a non-negative int, got {gpu_index!r}")
        self._source_width = source_width
        self._source_height = source_height
        self._silence_plan = silence_plan
        self._assembly_spans = tuple(assembly_spans) if assembly_spans else None
        self._work_dir = work_dir
        self._gpu_index = gpu_index
        self._b_roll: tuple[BRollItem, ...] = ()
        self._assembly_crossfade_ms: int = 0
        self._split_screen_windows: tuple[
            tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]], ...
        ] = ()
        self._native_punch_ins: tuple[tuple[int, float], ...] = ()
        self._cached_seamless_wav: Path | None = None
        self._cached_seamless_key: tuple[Any, ...] | None = None
        self._cached_loudness: LoudnessStats | None = None
        self._cached_loudness_key: tuple[Any, ...] | None = None
        self.last_speech_rescue_report: SpeechRescueReport | None = None
        self.last_lut_applied: str | None = None

    def set_visual_extras(
        self,
        *,
        b_roll: Sequence[BRollItem] = (),
        assembly_crossfade_ms: int = 0,
        split_screen_windows: Sequence[
            tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]]
        ] = (),
    ) -> None:
        self._b_roll = tuple(b_roll)
        self._assembly_crossfade_ms = max(0, int(assembly_crossfade_ms))
        self._split_screen_windows = tuple(split_screen_windows)

    def set_native_punch_ins(self, punch_ins: Sequence[tuple[int, float]]) -> None:
        """Supply native source-resolution cut-to-cut punch-ins (D-397, zero zoompan)."""
        self._native_punch_ins = tuple((int(at), float(sc)) for at, sc in punch_ins)

    def _prepare_render_context(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        script: DirectorScript,
        words: Sequence[Word],
        camera_jump_cuts_ms: tuple[int, ...],
        locked_crops: tuple[LockedCropWindow, ...],
        out_anchor_mp4: Path,
        config: V8CompileConfig,
        sub_engine: SubtitleEngine,
    ) -> tuple[
        Path,
        Path,
        Encoder,
        Clip,
        tuple[tuple[int, int], ...],
        tuple[tuple[int, int, int | None, int | None], ...],
        Reframe,
        BrandKit | None,
        tuple[int, ...],
        tuple[int, ...],
        tuple[int, ...],
        tuple[int, ...],
        tuple[tuple[int, int], ...],
        Path | None,
        Path | None,
    ]:
        binary = _resolve_ffmpeg(config.ffmpeg)
        fonts_dir = _resolve_fonts_dir(config.fonts_dir)
        encoder = resolve_encoder(config.encoder, binary)

        raw_text = " ".join(w.w for w in words)
        lang_code = (
            detect_transcript_language(words) if config.language == "auto" else config.language
        )
        lang_prof = get_language_profile(lang_code)
        media_sha256 = cached_file_sha256(source_mp4)
        clip_obj = Clip(
            clip_id=script.clip_id,
            media_id=_safe_clip_media_id(source_mp4.stem),
            media_sha256=media_sha256,
            in_ms=clip_in_ms,
            out_ms=clip_out_ms,
            discovery_path=DiscoveryPath.VERBAL,
            boundary=Boundary(
                anchor_in_ms=clip_in_ms,
                anchor_out_ms=clip_out_ms,
                final_in_ms=clip_in_ms,
                final_out_ms=clip_out_ms,
                in_extended_by=None,
                out_extended_by=None,
                sentence_complete=True,
                confidence=1.0,
            ),
            transcript=ClipTranscript(
                raw_ckb=raw_text,
                norm_ckb=(normalize_sorani(raw_text) if lang_prof.code == "ckb" else raw_text),
                en_aux=None,
                words=tuple(words),
                asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
            ),
            editorial=Editorial(
                hook_score=0.85,
                self_contained=True,
                meaning_fidelity=1.0,
                misleading_edit_risk=0.0,
                cultural_landing=0.85,
                narrative_role="v8_director",
                judge="gemini-4-carbon",
            ),
            output=Output(
                title_ckb=script.hook_title_ckb or script.clip_id,
                description_ckb=script.hook_title_ckb or script.clip_id,
                crop_target="active_speaker_locked",
                caption_style=f"tiktok_{sub_engine}",
                durations=(clip_out_ms - clip_in_ms,),
            ),
            qc=Qc(auto_pass=True),
            provenance=Provenance.current(),
        )
        # Build zero-skew hold-and-step focus points + per-shot face boxes from LockedCropWindow
        # via locked_crops_to_render_inputs (D-387: x, y, w, h all switch on the exact same frame).
        shot_crops = tuple(
            LockedShotCrop(
                start_ms=crop.start_ms,
                end_ms=crop.end_ms,
                focus_x_px=crop.focus_x_px,
                face_center_y_px=crop.face_center_y_px,
                face_height_px=crop.face_height_px,
                active_track_id=crop.active_track_id,
            )
            for crop in locked_crops
        )
        focus_points, per_shot_boxes = locked_crops_to_render_inputs(
            shot_crops, clip_in_ms=clip_in_ms
        )
        if config.enable_asd and (
            not focus_points or not any(crop.face_height_px > 0 for crop in locked_crops)
        ):
            raise V8CompileError(
                "Active speaker face tracking requested (enable_asd=True) but zero tracked "
                "face crops were supplied (strict fail-stop: refusing STATIC_CENTRE fallback)"
            )
        reframe_mode = Reframe.FACE_TRACKED if focus_points else Reframe.STATIC_CENTRE
        resolved_style = get_client_style_preset(
            config.style_preset, accent_hex_override=config.brand_accent_hex
        )
        brand_kit = (
            BrandKit(
                progress_bar=ProgressBarConfig(
                    enabled=True,
                    color=resolved_style.progress_bar_hex or _DEFAULT_PROGRESS_BAR_COLOR,
                    height_px=6,
                    position="top",
                )
            )
            if (config.progress_bar and sub_engine != "hyperframes")
            else None
        )
        # Keep raw multi-cut dialogue seams studio-clean (never fire whoosh noise over speech
        # splices); reserve subtle air-whooshes for camera jump-cuts and B-roll reveals (D-425).
        sfx_events_ms = tuple(sorted({int(t) for t in camera_jump_cuts_ms if t > 0}))
        broll_sfx_events_ms = tuple(
            sorted({int(bi.start_ms) for bi in self._b_roll if bi.start_ms > 0})
        )
        pop_events_ms = tuple(
            sorted(
                {
                    *(
                        (int(vi.start_ms) for vi in script.visual_interrupts if vi.start_ms > 0)
                        if config.show_cards
                        else ()
                    ),
                }
            )
        )
        riser_events_ms: tuple[int, ...] = ()
        if self._assembly_spans:
            co_acc = 0
            for sp in self._assembly_spans:
                if sp.role == "cold_open":
                    co_acc += sp.duration_ms
                else:
                    if co_acc > 0:
                        riser_events_ms = (co_acc,)
                    break
        speech_intervals = tuple((int(w.start_ms), int(w.end_ms)) for w in words)

        from hawedit.sound_design import resolve_mood_music_stem

        resolved_music_stem = config.music_stem_path or resolve_mood_music_stem(
            config.music_stem_dir, config.music_mood
        )
        seamless_wav_path: Path | None = None
        need_seamless_multi = (
            config.seamless_audio_splice
            and self._assembly_spans is not None
            and len(self._assembly_spans) > 1
        )
        need_forced_rescue_wav = config.speech_rescue in ("wpe", "gtcrn") and (
            self._assembly_spans is not None or clip_out_ms > clip_in_ms
        )
        if config.speech_rescue == "off" or not (need_seamless_multi or need_forced_rescue_wav):
            self.last_speech_rescue_report = None
        if need_seamless_multi or need_forced_rescue_wav:
            from hawedit.audio_craft import AudioCraftError, assemble_seamless_dialogue_wav

            def _span_from_interval(sp_idx: int, s_ms: int, e_ms: int) -> AssemblySpan:
                return AssemblySpan(
                    span_index=sp_idx,
                    source_in_ms=s_ms,
                    source_out_ms=e_ms,
                    duration_ms=e_ms - s_ms,
                    sentences=(
                        Sentence(
                            words=(Word(w="_", start_ms=s_ms, end_ms=e_ms, conf=1.0),),
                            complete=True,
                        ),
                    ),
                )

            if self._assembly_spans is not None:
                eff_spans_audio: Sequence[AssemblySpan] = self._assembly_spans
            elif self._silence_plan is not None and self._silence_plan.retained_intervals_ms:
                eff_spans_audio = tuple(
                    _span_from_interval(i, clip_in_ms + int(s), clip_in_ms + int(e))
                    for i, (s, e) in enumerate(self._silence_plan.retained_intervals_ms)
                    if int(e) > int(s)
                )
            else:
                eff_spans_audio = (_span_from_interval(0, clip_in_ms, clip_out_ms),)
            proxy_wav_48k = (
                config.episode_proxy.episode_wav_48k
                if (
                    config.episode_proxy is not None
                    and config.episode_proxy.episode_wav_48k.is_file()
                )
                else None
            )
            seamless_key: tuple[Any, ...] = (
                str(source_mp4),
                tuple((int(sp.source_in_ms), int(sp.source_out_ms)) for sp in eff_spans_audio),
                config.speech_rescue,
                str(config.gtcrn_onnx_path) if config.gtcrn_onnx_path is not None else None,
                str(proxy_wav_48k) if proxy_wav_48k is not None else None,
            )
            if (
                self._cached_seamless_wav is not None
                and self._cached_seamless_key == seamless_key
                and self._cached_seamless_wav.is_file()
            ):
                seamless_wav_path = self._cached_seamless_wav
            else:
                seamless_candidate = (
                    (self._work_dir / f".{script.clip_id}.seamless.wav")
                    if self._work_dir is not None
                    else out_anchor_mp4.with_name(f".{script.clip_id}.seamless.wav")
                )
                try:
                    seamless_wav_path = assemble_seamless_dialogue_wav(
                        source_mp4,
                        eff_spans_audio,
                        seamless_candidate,
                        ffmpeg=binary,
                        source_wav_48k=proxy_wav_48k,
                    )
                except AudioCraftError as exc:
                    raise V8CompileError(f"Seamless dialogue audio assembly failed: {exc}") from exc
                if config.speech_rescue != "off" and seamless_wav_path is not None:
                    self.last_speech_rescue_report = _apply_speech_rescue_to_wav(
                        seamless_wav_path,
                        mode=config.speech_rescue,
                        gtcrn_onnx_path=config.gtcrn_onnx_path,
                    )
                if self._work_dir is not None:
                    self._cached_seamless_wav = seamless_wav_path
                    self._cached_seamless_key = seamless_key
        return (
            binary,
            fonts_dir,
            encoder,
            clip_obj,
            tuple(focus_points),
            tuple(per_shot_boxes),
            reframe_mode,
            brand_kit,
            sfx_events_ms,
            broll_sfx_events_ms,
            pop_events_ms,
            riser_events_ms,
            speech_intervals,
            resolved_music_stem,
            seamless_wav_path,
        )

    def render_clip_media(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        script: DirectorScript,
        words: Sequence[Word],
        camera_filter: str,
        camera_jump_cuts_ms: tuple[int, ...],
        subtitles: SubtitleArtifact,
        locked_crops: tuple[LockedCropWindow, ...],
        output_mp4: Path,
        config: V8CompileConfig,
    ) -> Path:
        if subtitles.ass_path is None:
            raise V8CompileError("DefaultV8ClipRenderer requires subtitles.ass_path for §4.3 audit")
        (
            binary,
            fonts_dir,
            encoder,
            clip_obj,
            focus_points,
            per_shot_boxes,
            reframe_mode,
            brand_kit,
            sfx_events_ms,
            broll_sfx_events_ms,
            pop_events_ms,
            riser_events_ms,
            speech_intervals,
            resolved_music_stem,
            seamless_wav_path,
        ) = self._prepare_render_context(
            source_mp4=source_mp4,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            script=script,
            words=words,
            camera_jump_cuts_ms=camera_jump_cuts_ms,
            locked_crops=locked_crops,
            out_anchor_mp4=output_mp4,
            config=config,
            sub_engine=subtitles.engine,
        )
        resolved_style_for_lut = get_client_style_preset(
            config.style_preset, accent_hex_override=config.brand_accent_hex
        )
        eff_brand_lut = config.lut_path or resolved_style_for_lut.lut_path
        eff_lut_interp = (
            config.lut_interp
            if config.lut_path is not None
            else (
                resolved_style_for_lut.lut_interp
                if resolved_style_for_lut.lut_path is not None
                else config.lut_interp
            )
        )
        self.last_lut_applied = (
            eff_brand_lut.name
            if eff_brand_lut is not None
            else ("broll_reinhard" if any(bi.lut_path is not None for bi in self._b_roll) else None)
        )
        loudness_key: tuple[Any, ...] = (
            str(source_mp4),
            clip_in_ms,
            clip_out_ms,
            self._assembly_spans,
            self._silence_plan,
            str(seamless_wav_path) if seamless_wav_path is not None else None,
            config.deliverable,
        )
        cached_loudness = (
            self._cached_loudness if self._cached_loudness_key == loudness_key else None
        )
        render_gate = (
            config._render_semaphore if config._render_semaphore is not None else nullcontext()
        )
        eff_gpu_index = self._gpu_index if self._gpu_index is not None else config.gpu_index
        try:
            if (
                config.keep_clean_base
                and subtitles.engine != "libass"
                and subtitles.overlay_path is not None
                and config.crf_override is None
            ):
                clean_base_path = output_mp4.with_name(f"{script.clip_id}.v8.clean.mp4")
                if clean_base_path.is_file():
                    clean_base_path.unlink()
                clean_res = render_clip(
                    clip_obj,
                    source_mp4,
                    subtitles.ass_path,
                    fonts_dir,
                    clean_base_path,
                    self._source_width,
                    self._source_height,
                    encoder=encoder,
                    crf=14,
                    focus_points=focus_points,
                    ffmpeg=binary,
                    reframe=reframe_mode,
                    punch_ins=self._native_punch_ins,
                    fps=config.fps,
                    deliverable=config.deliverable,
                    speech_chain=True,
                    two_pass_loudness=config.deliverable,
                    silence_plan=self._silence_plan if self._assembly_spans is None else None,
                    for_review=True,
                    assembly_spans=self._assembly_spans,
                    assembly_crossfade_ms=self._assembly_crossfade_ms,
                    seamless_audio_wav=seamless_wav_path,
                    b_roll=self._b_roll,
                    split_screen_windows=self._split_screen_windows,
                    brand_kit=brand_kit,
                    per_shot_boxes=per_shot_boxes,
                    cinema_motion=camera_filter or None,
                    cinema_sfx_events_ms=sfx_events_ms,
                    cinema_broll_events_ms=broll_sfx_events_ms,
                    cinema_pop_events_ms=pop_events_ms,
                    cinema_riser_events_ms=riser_events_ms,
                    cinema_music_mood=config.music_mood,
                    cinema_music_stem_path=resolved_music_stem,
                    cinema_speech_intervals_ms=speech_intervals,
                    subtitle_overlay_path=None,
                    burn_subtitles=False,
                    target_width=config.width,
                    target_height=config.height,
                    hwdecode=config.hwdecode,
                    lut_path=eff_brand_lut,
                    lut_interp=eff_lut_interp,
                    cached_loudness=cached_loudness,
                    encode_semaphore=config._render_semaphore,
                    gpu_index=eff_gpu_index,
                )
                if clean_res.loudness_pass1 is not None:
                    self._cached_loudness = clean_res.loudness_pass1
                    self._cached_loudness_key = loudness_key
                with render_gate:
                    return composite_subtitle_overlay_onto_clean_base(
                        clean_base_path,
                        subtitles.overlay_path,
                        output_mp4,
                        encoder=config.encoder,
                        crf=20,
                        fps=config.fps,
                        deliverable=config.deliverable,
                        ffmpeg=binary,
                        gpu_index=eff_gpu_index,
                    )

            res = render_clip(
                clip_obj,
                source_mp4,
                subtitles.ass_path,
                fonts_dir,
                output_mp4,
                self._source_width,
                self._source_height,
                encoder=encoder,
                crf=config.crf_override if config.crf_override is not None else 20,
                focus_points=focus_points,
                ffmpeg=binary,
                reframe=reframe_mode,
                punch_ins=self._native_punch_ins,
                fps=config.fps,
                deliverable=config.deliverable,
                speech_chain=True,
                two_pass_loudness=config.deliverable,
                silence_plan=self._silence_plan if self._assembly_spans is None else None,
                for_review=True,
                assembly_spans=self._assembly_spans,
                assembly_crossfade_ms=self._assembly_crossfade_ms,
                seamless_audio_wav=seamless_wav_path,
                b_roll=self._b_roll,
                split_screen_windows=self._split_screen_windows,
                brand_kit=brand_kit,
                per_shot_boxes=per_shot_boxes,
                cinema_motion=camera_filter or None,
                cinema_sfx_events_ms=sfx_events_ms,
                cinema_broll_events_ms=broll_sfx_events_ms,
                cinema_pop_events_ms=pop_events_ms,
                cinema_riser_events_ms=riser_events_ms,
                cinema_music_mood=config.music_mood,
                cinema_music_stem_path=resolved_music_stem,
                cinema_speech_intervals_ms=speech_intervals,
                subtitle_overlay_path=(
                    subtitles.overlay_path if subtitles.engine != "libass" else None
                ),
                target_width=config.width,
                target_height=config.height,
                hwdecode=config.hwdecode,
                lut_path=eff_brand_lut,
                lut_interp=eff_lut_interp,
                cached_loudness=cached_loudness,
                encode_semaphore=config._render_semaphore,
                gpu_index=eff_gpu_index,
            )
            if res.loudness_pass1 is not None:
                self._cached_loudness = res.loudness_pass1
                self._cached_loudness_key = loudness_key
            return output_mp4
        finally:
            if seamless_wav_path is not None and seamless_wav_path != self._cached_seamless_wav:
                seamless_wav_path.unlink(missing_ok=True)

    def render_clean_base_media(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        script: DirectorScript,
        words: Sequence[Word],
        camera_filter: str,
        camera_jump_cuts_ms: tuple[int, ...],
        locked_crops: tuple[LockedCropWindow, ...],
        clean_base_mp4: Path,
        config: V8CompileConfig,
        sub_engine: SubtitleEngine = "skia",
    ) -> Path:
        """Render subtitle-free clean base MP4 so subtitle overlay rendering can overlap (D-425)."""
        (
            binary,
            fonts_dir,
            encoder,
            clip_obj,
            focus_points,
            per_shot_boxes,
            reframe_mode,
            brand_kit,
            sfx_events_ms,
            broll_sfx_events_ms,
            pop_events_ms,
            riser_events_ms,
            speech_intervals,
            resolved_music_stem,
            seamless_wav_path,
        ) = self._prepare_render_context(
            source_mp4=source_mp4,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            script=script,
            words=words,
            camera_jump_cuts_ms=camera_jump_cuts_ms,
            locked_crops=locked_crops,
            out_anchor_mp4=clean_base_mp4,
            config=config,
            sub_engine=sub_engine,
        )
        resolved_style_for_lut = get_client_style_preset(
            config.style_preset, accent_hex_override=config.brand_accent_hex
        )
        eff_brand_lut = config.lut_path or resolved_style_for_lut.lut_path
        eff_lut_interp = (
            config.lut_interp
            if config.lut_path is not None
            else (
                resolved_style_for_lut.lut_interp
                if resolved_style_for_lut.lut_path is not None
                else config.lut_interp
            )
        )
        self.last_lut_applied = (
            eff_brand_lut.name
            if eff_brand_lut is not None
            else ("broll_reinhard" if any(bi.lut_path is not None for bi in self._b_roll) else None)
        )
        loudness_key: tuple[Any, ...] = (
            str(source_mp4),
            clip_in_ms,
            clip_out_ms,
            self._assembly_spans,
            self._silence_plan,
            str(seamless_wav_path) if seamless_wav_path is not None else None,
            config.deliverable,
        )
        cached_loudness = (
            self._cached_loudness if self._cached_loudness_key == loudness_key else None
        )
        eff_gpu_index = self._gpu_index if self._gpu_index is not None else config.gpu_index
        dummy_ass = clean_base_mp4.with_name(f".{script.clip_id}.base.ass")
        if not dummy_ass.is_file():
            dummy_ass.write_text("[Script Info]\n", encoding="utf-8")
        try:
            if clean_base_mp4.is_file():
                clean_base_mp4.unlink()
            res = render_clip(
                clip_obj,
                source_mp4,
                dummy_ass,
                fonts_dir,
                clean_base_mp4,
                self._source_width,
                self._source_height,
                encoder=encoder,
                crf=14 if config.deliverable else 22,
                focus_points=focus_points,
                ffmpeg=binary,
                reframe=reframe_mode,
                punch_ins=self._native_punch_ins,
                fps=config.fps,
                deliverable=config.deliverable,
                speech_chain=True,
                two_pass_loudness=config.deliverable,
                silence_plan=self._silence_plan if self._assembly_spans is None else None,
                for_review=True,
                assembly_spans=self._assembly_spans,
                assembly_crossfade_ms=self._assembly_crossfade_ms,
                seamless_audio_wav=seamless_wav_path,
                b_roll=self._b_roll,
                split_screen_windows=self._split_screen_windows,
                brand_kit=brand_kit,
                per_shot_boxes=per_shot_boxes,
                cinema_motion=camera_filter or None,
                cinema_sfx_events_ms=sfx_events_ms,
                cinema_broll_events_ms=broll_sfx_events_ms,
                cinema_pop_events_ms=pop_events_ms,
                cinema_riser_events_ms=riser_events_ms,
                cinema_music_mood=config.music_mood,
                cinema_music_stem_path=resolved_music_stem,
                cinema_speech_intervals_ms=speech_intervals,
                subtitle_overlay_path=None,
                burn_subtitles=False,
                target_width=config.width,
                target_height=config.height,
                hwdecode=config.hwdecode,
                lut_path=eff_brand_lut,
                lut_interp=eff_lut_interp,
                cached_loudness=cached_loudness,
                encode_semaphore=config._render_semaphore,
                gpu_index=eff_gpu_index,
            )
            if res.loudness_pass1 is not None:
                self._cached_loudness = res.loudness_pass1
                self._cached_loudness_key = loudness_key
            return clean_base_mp4
        finally:
            dummy_ass.unlink(missing_ok=True)
            if seamless_wav_path is not None and seamless_wav_path != self._cached_seamless_wav:
                seamless_wav_path.unlink(missing_ok=True)


def _build_spliced_director_proxy(
    source_mp4: Path,
    *,
    clip_in_ms: int,
    clip_out_ms: int,
    silence_plan: SilencePlan | None,
    assembly_spans: Sequence[AssemblySpan] | None,
    out_mp4: Path,
    ffmpeg: Path,
    assembled_proxy_mp4: Path | None = None,
    assembled_wav: Path | None = None,
) -> Path:
    """Build a compact 360p @ 1 fps + 16 kHz AAC proxy matching the exact effective timeline."""
    from hawedit.assembly import (
        _needs_per_span_inputs,
        _per_span_input_args,
        assembled_splice_filter,
        assembly_seek_args,
    )
    from hawedit.silence import silence_trim_filter

    if assembled_proxy_mp4 is not None:
        if not assembled_proxy_mp4.is_file() or assembled_proxy_mp4.stat().st_size == 0:
            raise V8CompileError(f"Assembled proxy video missing or empty: {assembled_proxy_mp4}")
        proxy_dur_s = (
            sum(sp.duration_ms for sp in assembly_spans) / 1000.0
            if assembly_spans
            else max(1.0, (clip_out_ms - clip_in_ms) / 1000.0)
        )
        if assembled_wav is not None:
            if not assembled_wav.is_file() or assembled_wav.stat().st_size == 0:
                raise V8CompileError(f"Assembled proxy WAV missing or empty: {assembled_wav}")
            cmd = [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(assembled_proxy_mp4),
                "-i",
                str(assembled_wav),
                "-vf",
                "fps=1,scale=-2:360",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-y",
                str(out_mp4),
            ]
        else:
            cmd = [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(assembled_proxy_mp4),
                "-vf",
                "fps=1,scale=-2:360",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-y",
                str(out_mp4),
            ]
    elif assembly_spans:
        if _needs_per_span_inputs(assembly_spans):
            source_args, span_offsets = _per_span_input_args(assembly_spans, source_mp4)
            splice = assembled_splice_filter(assembly_spans, input_offsets_ms=span_offsets)
        else:
            seek_args, seek_offset = assembly_seek_args(assembly_spans)
            source_args = [*seek_args, "-i", str(source_mp4)]
            splice = assembled_splice_filter(assembly_spans, input_offset_ms=seek_offset)
        fc = f"{splice};[v_concat]fps=1,scale=-2:360[v_out];[a_concat]aresample=16000[a_out]"
        proxy_dur_s = sum(sp.duration_ms for sp in assembly_spans) / 1000.0
        cmd = [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            *source_args,
            "-filter_complex",
            fc,
            "-map",
            "[v_out]",
            "-map",
            "[a_out]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "28",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-ac",
            "1",
            "-y",
            str(out_mp4),
        ]
    elif silence_plan is not None and silence_plan.total_removed_ms > 0:
        clip_dur_ms = clip_out_ms - clip_in_ms
        stf = silence_trim_filter(
            silence_plan.retained_intervals_ms,
            video_in="[0:v]",
            clip_duration_ms=clip_dur_ms,
        )
        if not stf:
            raise V8CompileError(
                f"silence plan removed {silence_plan.total_removed_ms} ms "
                "but produced an empty trim filter"
            )
        dur_s = clip_dur_ms / 1000.0
        proxy_dur_s = dur_s
        fc = f"{stf};[v_tightened]fps=1,scale=-2:360[v_out];[a_tightened]aresample=16000[a_out]"
        cmd = [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{clip_in_ms / 1000.0:.3f}",
            "-t",
            f"{dur_s:.3f}",
            "-i",
            str(source_mp4),
            "-filter_complex",
            fc,
            "-map",
            "[v_out]",
            "-map",
            "[a_out]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "28",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-ac",
            "1",
            "-y",
            str(out_mp4),
        ]
    else:
        return source_mp4

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=max(180.0, proxy_dur_s * 3.0),
    )
    if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        raise V8CompileError(f"Failed to build spliced director proxy: {proc.stderr.strip()[:400]}")
    return out_mp4


def _tighten_internal_word_silences(
    words: Sequence[Word],
    audio_wav: Path,
    *,
    min_word_ms: int = 650,
    min_silence_ms: int = 400,
    floor_db: float = -35.0,
    frame_ms: int = 20,
    pad_after_speech_ms: int = 35,
    pad_before_next_ms: int = 25,
) -> tuple[Word, ...]:
    """Expose dead-air troughs trapped inside CTC-smeared single words (D-387)."""
    if not words or not audio_wav.is_file():
        return tuple(words)
    with wave.open(str(audio_wav), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            return tuple(words)
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if not raw or sr <= 0:
        return tuple(words)
    total_samples = len(raw) // 2
    samples = struct.unpack(f"<{total_samples}h", raw)
    step = max(1, (sr * frame_ms) // 1000)
    floor_rms = 32768.0 * (10.0 ** (floor_db / 20.0))

    def _frame_rms(ms: int) -> float:
        i0 = max(0, min(total_samples - 1, int(ms * sr / 1000)))
        i1 = min(total_samples, i0 + step)
        if i1 <= i0:
            return 0.0
        sq = sum(s * s for s in samples[i0:i1])
        return math.sqrt(sq / (i1 - i0))

    out = list(words)
    for idx in range(len(out)):
        w = out[idx]
        if w.end_ms - w.start_ms < min_word_ms:
            continue
        # Scan 20 ms frames across [w.start_ms, w.end_ms] for the longest dead-air trough.
        best_s = -1
        best_e = -1
        run_s = -1
        voiced_frames: list[int] = []
        t = w.start_ms
        while t < w.end_ms:
            if _frame_rms(t) < floor_rms:
                if run_s < 0:
                    run_s = t
            else:
                if run_s >= 0:
                    if t - run_s > best_e - best_s:
                        best_s, best_e = run_s, t
                    run_s = -1
                voiced_frames.append(t)
            t += frame_ms
        if run_s >= 0 and w.end_ms - run_s > best_e - best_s:
            best_s, best_e = run_s, w.end_ms
        if best_s < 0 or (best_e - best_s) < min_silence_ms:
            continue

        voiced_before_ms = sum(frame_ms for vt in voiced_frames if vt < best_s)
        voiced_after_ms = sum(frame_ms for vt in voiced_frames if vt >= best_e)

        # Case 1: Leading silence or <= 100 ms bleeding tail from the previous word before
        # a dead-air trough, with the actual spoken word sitting after the trough.
        if voiced_before_ms <= 100 and voiced_after_ms > voiced_before_ms:
            new_start = max(w.start_ms, best_e - pad_before_next_ms)
            if w.end_ms - new_start < 40:
                continue
            out[idx] = Word(w=w.w, start_ms=new_start, end_ms=w.end_ms, conf=w.conf)
            if voiced_before_ms > 0 and idx > 0:
                prev = out[idx - 1]
                if w.start_ms - prev.end_ms <= 60:
                    new_prev_e = min(new_start - 10, best_s + pad_after_speech_ms)
                    if new_prev_e > prev.end_ms:
                        out[idx - 1] = Word(
                            w=prev.w, start_ms=prev.start_ms, end_ms=new_prev_e, conf=prev.conf
                        )
            continue

        # Case 2: True speech sits before the trough; retract end_ms and snap the next word
        # back if CTC smeared its onset into this word's tail.
        if voiced_before_ms < 40:
            continue
        new_end = min(w.end_ms, best_s + pad_after_speech_ms)
        if new_end <= w.start_ms + 40:
            continue
        out[idx] = Word(w=w.w, start_ms=w.start_ms, end_ms=new_end, conf=w.conf)
        if idx + 1 < len(out) and voiced_after_ms >= 40:
            nxt = out[idx + 1]
            if nxt.start_ms - w.end_ms <= 120:
                new_nxt_s = max(new_end + 10, best_e - pad_before_next_ms)
                if new_nxt_s < nxt.start_ms and new_nxt_s < nxt.end_ms:
                    out[idx + 1] = Word(
                        w=nxt.w, start_ms=new_nxt_s, end_ms=nxt.end_ms, conf=nxt.conf
                    )
    return tuple(out)


def _extract_assembled_proxy_and_wav(
    source_mp4: Path,
    assembly_spans: Sequence[AssemblySpan],
    proxy_out_mp4: Path,
    wav_out: Path,
    *,
    ffmpeg: Path,
    width: int = 640,
    fps: float = 25.0,
    include_wav: bool = True,
    episode_proxy: EpisodeMediaProxy | None = None,
) -> tuple[Path, Path]:
    """Extract a spliced tracking proxy + optional 16 kHz WAV matching semantic assembly spans."""
    if (
        episode_proxy is not None
        and episode_proxy.proxy_video_640p.is_file()
        and (not include_wav or episode_proxy.episode_wav_48k.is_file())
    ):
        span_pairs = tuple((int(sp.source_in_ms), int(sp.source_out_ms)) for sp in assembly_spans)
        try:
            slice_proxy_spans_fast(episode_proxy, assembly_spans, proxy_out_mp4, ffmpeg=ffmpeg)
        except EpisodeProxyError as exc:
            raise V8CompileError(f"Episode proxy fast span slice failed: {exc}") from exc
        if include_wav:
            _slice_16k_mono_wav_from_48k(episode_proxy.episode_wav_48k, span_pairs, wav_out)
        return proxy_out_mp4, wav_out

    from hawedit.assembly import (
        _needs_per_span_inputs,
        _per_span_input_args,
        assembled_splice_filter,
        assembly_seek_args,
    )

    if _needs_per_span_inputs(assembly_spans):
        source_args, span_offsets = _per_span_input_args(assembly_spans, source_mp4)
        splice = assembled_splice_filter(
            assembly_spans, crossfade_ms=24, input_offsets_ms=span_offsets
        )
    else:
        seek_args, seek_offset = assembly_seek_args(assembly_spans)
        source_args = [*seek_args, "-i", str(source_mp4)]
        splice = assembled_splice_filter(
            assembly_spans, crossfade_ms=24, input_offset_ms=seek_offset
        )
    if include_wav:
        fc = (
            f"{splice};[v_concat]fps={fps:g},scale={width}:-2[v_out];"
            "[a_concat]aresample=16000[a_out]"
        )
    else:
        fc = f"{splice};[v_concat]fps={fps:g},scale={width}:-2[v_out];[a_concat]anullsink"
    dur_s = sum(sp.duration_ms for sp in assembly_spans) / 1000.0
    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        *source_args,
        "-filter_complex",
        fc,
        "-map",
        "[v_out]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "26",
        "-pix_fmt",
        "yuv420p",
        "-an",
        "-y",
        str(proxy_out_mp4),
    ]
    if include_wav:
        cmd.extend(
            [
                "-map",
                "[a_out]",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                "-vn",
                "-y",
                str(wav_out),
            ]
        )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=max(90.0, dur_s * 5.0),
    )
    if (
        proc.returncode != 0
        or not proxy_out_mp4.is_file()
        or proxy_out_mp4.stat().st_size == 0
        or (include_wav and (not wav_out.is_file() or wav_out.stat().st_size == 0))
    ):
        raise V8CompileError(
            f"Failed to extract assembled semantic proxy/WAV: {proc.stderr.strip()[:400]}"
        )
    return proxy_out_mp4, wav_out


def _snap_sub_intervals_with_cut_picker(
    sub_intervals: Sequence[tuple[int, int]],
    sp_words_rel: Sequence[Word],
    clip_wav: Path,
    *,
    sp_offset_ms: int,
    sp_duration_ms: int,
    cut_picker_mode: CutPickerMode,
) -> tuple[tuple[int, int], ...]:
    """Refine interior silence-trimmed span boundaries via guarded/unrestricted cut picking."""
    if cut_picker_mode == "stock" or len(sub_intervals) <= 1:
        return tuple(sub_intervals)
    if not clip_wav.is_file():
        raise V8CompileError(
            f"cut_picker_mode={cut_picker_mode!r} requires readable mono 16-bit WAV "
            f"(zero silent fallback); missing: {clip_wav}"
        )
    try:
        with wave.open(str(clip_wav), "rb") as wf:
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                raise V8CompileError(
                    f"cut_picker_mode={cut_picker_mode!r} requires mono 16-bit PCM WAV "
                    f"(got channels={wf.getnchannels()}, sampwidth={wf.getsampwidth()}): {clip_wav}"
                )
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
    except (OSError, wave.Error) as exc:
        raise V8CompileError(
            f"cut_picker_mode={cut_picker_mode!r} failed reading WAV {clip_wav}: {exc}"
        ) from exc
    if not raw or sr <= 0:
        raise V8CompileError(
            f"cut_picker_mode={cut_picker_mode!r} received empty or invalid WAV: {clip_wav}"
        )
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    total_wav_ms = int((len(samples) * 1000) // sr)
    snapped: list[tuple[int, int]] = []
    for idx, (sub_s, sub_e) in enumerate(sub_intervals):
        in_words = [w for w in sp_words_rel if sub_s <= (w.start_ms + w.end_ms) // 2 < sub_e]
        new_s = sub_s
        new_e = sub_e
        if idx > 0 and in_words:
            prev_orig_e = sub_intervals[idx - 1][1]
            removed_before = [
                w for w in sp_words_rel if prev_orig_e <= (w.start_ms + w.end_ms) // 2 < sub_s
            ]
            min_s = max(0, snapped[-1][1])
            if removed_before:
                min_s = max(min_s, max(w.end_ms for w in removed_before))
            max_s = min(in_words[0].start_ms, sub_e - 20)
            if min_s < max_s and sp_offset_ms + max_s <= total_wav_ms:
                new_s = (
                    snap_cut_to_rms_valley(
                        samples,
                        sr,
                        sp_offset_ms + sub_s,
                        min_ms=sp_offset_ms + min_s,
                        max_ms=sp_offset_ms + max_s,
                        cut_picker_mode=cut_picker_mode,
                    )
                    - sp_offset_ms
                )
        if idx + 1 < len(sub_intervals) and in_words:
            next_s = sub_intervals[idx + 1][0]
            removed_after = [
                w for w in sp_words_rel if sub_e <= (w.start_ms + w.end_ms) // 2 < next_s
            ]
            min_e = max(new_s + 20, in_words[-1].end_ms)
            max_e = min(sp_duration_ms, next_s)
            if removed_after:
                max_e = min(max_e, min(w.start_ms for w in removed_after))
            if min_e < max_e and sp_offset_ms + max_e <= total_wav_ms:
                new_e = (
                    snap_cut_to_rms_valley(
                        samples,
                        sr,
                        sp_offset_ms + sub_e,
                        min_ms=sp_offset_ms + min_e,
                        max_ms=sp_offset_ms + max_e,
                        cut_picker_mode=cut_picker_mode,
                    )
                    - sp_offset_ms
                )
        snapped.append((new_s, max(new_s, new_e)))
    return tuple(snapped)


def _snap_silence_plan_with_cut_picker(
    plan: SilencePlan,
    words: Sequence[Word],
    clip_wav: Path,
    *,
    cut_picker_mode: CutPickerMode,
) -> SilencePlan:
    """Apply opt-in guarded/unrestricted cut picking to a single-clip ``SilencePlan``."""
    if (
        cut_picker_mode == "stock"
        or plan.total_removed_ms <= 0
        or len(plan.retained_intervals_ms) <= 1
    ):
        return plan
    if not clip_wav.is_file():
        raise V8CompileError(
            f"cut_picker_mode={cut_picker_mode!r} requires readable WAV for silence-plan "
            f"cut snapping (zero silent fallback); missing: {clip_wav}"
        )

    total_dur = plan.clip_out_ms - plan.clip_in_ms
    snapped_raw = _snap_sub_intervals_with_cut_picker(
        plan.retained_intervals_ms,
        words,
        clip_wav,
        sp_offset_ms=0,
        sp_duration_ms=total_dur,
        cut_picker_mode=cut_picker_mode,
    )
    merged: list[tuple[int, int]] = []
    for s, e in snapped_raw:
        if e <= s:
            continue
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    if not merged:
        return plan

    removed: list[tuple[int, int]] = []
    cursor = 0
    for s, e in merged:
        if s > cursor:
            removed.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < total_dur:
        removed.append((cursor, total_dur))

    total_removed = sum(re_ - rs for rs, re_ in removed)
    return replace(
        plan,
        retained_intervals_ms=tuple(merged),
        removed_intervals_ms=tuple(removed),
        total_removed_ms=total_removed,
    )


def _scan_gray_mad_cuts_ms(
    cmd: Sequence[str],
    *,
    fps: float,
    timeout_s: float = 60.0,
) -> tuple[int, ...]:
    import numpy as np

    proc = subprocess.run(cmd, capture_output=True, check=False, timeout=timeout_s)
    if proc.returncode != 0 or not proc.stdout:
        return ()
    frame_bytes = _GRILL_SCAN_W * _GRILL_SCAN_H
    frame_count = len(proc.stdout) // frame_bytes
    if frame_count < 2:
        return ()
    frames = np.frombuffer(proc.stdout[: frame_count * frame_bytes], dtype=np.uint8).reshape(
        (frame_count, _GRILL_SCAN_H, _GRILL_SCAN_W)
    )
    diffs = np.abs(frames[1:].astype(np.int16) - frames[:-1].astype(np.int16))
    mads = np.mean(diffs, axis=(1, 2))
    cut_indices = np.where(mads > _GRILL_CUT_MAD_THRESHOLD)[0]
    return tuple(int(round(float(idx + 1) * 1000.0 / max(1.0, fps))) for idx in cut_indices)


def _detect_in_span_splice_flashes_ms(
    proxy_mp4: Path | None,
    spans: Sequence[AssemblySpan],
    *,
    fps: float = 25.0,
    source_mp4: Path | None = None,
    source_fps: float | None = None,
    ffmpeg: Path | None = None,
    flash_window_ms: int = 380,
    min_span_ms: int = 900,
    long_span_flash_window_ms: int | None = None,
    long_span_min_ms: int = 1_800,
) -> tuple[AssemblySpan, ...]:
    """Detect in-span studio camera flashes <= ``flash_window_ms`` (or ``long_span_flash_window_ms``
    = 650 ms on spans >= ``long_span_min_ms``) from an editorial splice — plus outer head cuts
    <= 500 ms on ``spans[0]`` and outer trailing cuts <= 860 ms on ``spans[-1]`` — and attach
    video-only ``tpad`` holds onto the affected ``AssemblySpan``s with zero audio or word drift
    (D-415 R6 / D-416).
    """
    if not spans:
        return ()
    has_proxy = proxy_mp4 is not None and proxy_mp4.is_file() and proxy_mp4.stat().st_size > 0
    has_real_src = (
        source_mp4 is not None and source_mp4.is_file() and source_mp4.stat().st_size > 16
    )
    if not has_proxy and not has_real_src:
        return tuple(spans)
    outer_head_win_ms = 500
    outer_tail_win_ms = 860
    outer_tail_min_span_ms = min(min_span_ms, 450)
    eff_long_win = (
        long_span_flash_window_ms
        if long_span_flash_window_ms is not None
        else (max(flash_window_ms, 650) if flash_window_ms >= 380 else flash_window_ms)
    )
    max_scan_win = (
        eff_long_win if any(sp.duration_ms >= long_span_min_ms for sp in spans) else flash_window_ms
    )
    binary = _resolve_ffmpeg(ffmpeg)
    fps_val = max(1.0, float(fps))
    src_fps_val = max(1.0, float(source_fps if source_fps is not None else fps_val))

    def _source_window_cuts(win_in_ms: int, win_out_ms: int) -> tuple[int, ...]:
        if not has_real_src or source_mp4 is None or win_out_ms <= win_in_ms:
            return ()
        seek_ms = win_in_ms - 1_000 if win_in_ms >= 2_000 else 0
        rel_in_s = (win_in_ms - seek_ms) / 1000.0
        rel_out_s = (win_out_ms - seek_ms) / 1000.0
        dur_s = ((win_out_ms + 500) - seek_ms) / 1000.0
        seek_args = ["-ss", f"{seek_ms / 1000.0:.3f}", "-t", f"{dur_s:.3f}"] if seek_ms > 0 else []
        return _scan_gray_mad_cuts_ms(
            [
                str(binary),
                "-hide_banner",
                "-loglevel",
                "error",
                *seek_args,
                "-i",
                str(source_mp4),
                "-vf",
                f"trim=start={rel_in_s:.3f}:end={rel_out_s:.3f},setpts=PTS-STARTPTS,"
                f"fps={src_fps_val:g},scale={_GRILL_SCAN_W}:{_GRILL_SCAN_H}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            fps=src_fps_val,
            timeout_s=20.0,
        )

    head_freeze: dict[int, int] = {}
    tail_freeze: dict[int, int] = {}

    def _scan_source_splice(k: int) -> None:
        left_sp = spans[k]
        right_sp = spans[k + 1]
        left_win = eff_long_win if left_sp.duration_ms >= long_span_min_ms else flash_window_ms
        right_win = eff_long_win if right_sp.duration_ms >= long_span_min_ms else flash_window_ms
        if left_sp.duration_ms >= min_span_ms:
            t_in = max(left_sp.source_in_ms, left_sp.source_out_ms - (left_win + 80))
            t_cuts = _source_window_cuts(t_in, left_sp.source_out_ms)
            t_dur = left_sp.source_out_ms - t_in
            valid_tails = [t_dur - rc for rc in t_cuts if 0 < (t_dur - rc) <= left_win]
            if valid_tails:
                tail_freeze[k] = max(tail_freeze.get(k, 0), max(valid_tails))
        if right_sp.duration_ms >= min_span_ms:
            h_out = min(right_sp.source_out_ms, right_sp.source_in_ms + (right_win + 80))
            h_cuts = _source_window_cuts(right_sp.source_in_ms, h_out)
            valid_heads = [rc for rc in h_cuts if 0 < rc <= right_win]
            if valid_heads:
                head_freeze[k + 1] = max(head_freeze.get(k + 1, 0), max(valid_heads))

    def _scan_outer_head() -> None:
        sp0 = spans[0]
        if sp0.duration_ms < min_span_ms:
            return
        h_out = min(sp0.source_out_ms, sp0.source_in_ms + outer_head_win_ms + 80)
        h_cuts = _source_window_cuts(sp0.source_in_ms, h_out)
        valid_h = [rc for rc in h_cuts if 0 < rc <= outer_head_win_ms]
        if valid_h:
            head_freeze[0] = max(head_freeze.get(0, 0), max(valid_h))

    def _scan_outer_tail() -> None:
        last_idx = len(spans) - 1
        sp_last = spans[last_idx]
        if sp_last.duration_ms < outer_tail_min_span_ms:
            return
        t_in = max(sp_last.source_in_ms, sp_last.source_out_ms - (outer_tail_win_ms + 80))
        t_cuts = _source_window_cuts(t_in, sp_last.source_out_ms)
        t_dur = sp_last.source_out_ms - t_in
        valid_t = [t_dur - rc for rc in t_cuts if 0 < (t_dur - rc) <= outer_tail_win_ms]
        if valid_t:
            tail_freeze[last_idx] = max(tail_freeze.get(last_idx, 0), max(valid_t))

    if not has_proxy or proxy_mp4 is None:
        for k in range(len(spans) - 1):
            _scan_source_splice(k)
        _scan_outer_head()
        _scan_outer_tail()
    else:
        total_s = sum(sp.duration_ms for sp in spans) / 1000.0
        total_cfr_ms = int(
            round(sum(round((sp.duration_ms / 1000.0) * fps_val) / fps_val for sp in spans) * 1000)
        )
        proxy_cuts_ms = _scan_gray_mad_cuts_ms(
            [
                str(binary),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(proxy_mp4),
                "-vf",
                f"fps={fps_val:g},scale={_GRILL_SCAN_W}:{_GRILL_SCAN_H}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            fps=fps_val,
            timeout_s=max(30.0, total_s * 2.0),
        )
        # Outer clip boundaries: freeze opening <= 500 ms studio cuts (cand-06) and trailing
        # <= 800 ms cuts (cand-01 empty curtain) without shifting audio or words.
        outer_head_hits = [t_p for t_p in proxy_cuts_ms if 0 < t_p <= outer_head_win_ms]
        if outer_head_hits and spans[0].duration_ms >= min_span_ms:
            if has_real_src:
                _scan_outer_head()
            else:
                head_freeze[0] = max(head_freeze.get(0, 0), max(outer_head_hits))
        outer_tail_hits = [
            total_cfr_ms - t_p
            for t_p in proxy_cuts_ms
            if 0 < (total_cfr_ms - t_p) <= outer_tail_win_ms
        ]
        if outer_tail_hits and spans[-1].duration_ms >= outer_tail_min_span_ms:
            if has_real_src:
                _scan_outer_tail()
            else:
                last_idx = len(spans) - 1
                tail_freeze[last_idx] = max(tail_freeze.get(last_idx, 0), max(outer_tail_hits))

        splice_est_ms: list[int] = []
        acc_cfr_s = 0.0
        for sp in spans[:-1]:
            acc_cfr_s += round((sp.duration_ms / 1000.0) * fps_val) / fps_val
            splice_est_ms.append(int(round(acc_cfr_s * 1000.0)))

        flash_pairs = [
            (t_a, t_b) for t_a, t_b in pairwise(proxy_cuts_ms) if 0 < (t_b - t_a) <= max_scan_win
        ]
        # D-418: Also detect studio cuts within <= max_scan_win of ANY known editorial splice,
        # even when the editorial jump-cut itself was below threshold on the uncropped 16:9 proxy
        # (9:16 vertical face crop magnifies jump-cut MAD > 18 and creates a double-cut flash).
        splice_near_proxy_cuts: list[tuple[int, int, int]] = []
        for k, est_ms in enumerate(splice_est_ms):
            for t_p in proxy_cuts_ms:
                delta = abs(est_ms - t_p)
                if 0 < delta <= max_scan_win:
                    splice_near_proxy_cuts.append((k, est_ms, t_p))
        if not flash_pairs and not splice_near_proxy_cuts and not head_freeze and not tail_freeze:
            return tuple(spans)

        checked_splices: set[int] = set()
        for t_a, t_b in flash_pairs:
            near_splices = [
                k
                for k, est_ms in enumerate(splice_est_ms)
                if min(abs(est_ms - t_a), abs(est_ms - t_b)) <= max(500, max_scan_win + 120)
            ]
            for k in near_splices:
                if has_real_src:
                    if k in checked_splices:
                        continue
                    checked_splices.add(k)
                    _scan_source_splice(k)
                else:
                    left_sp = spans[k]
                    right_sp = spans[k + 1]
                    left_win = (
                        eff_long_win if left_sp.duration_ms >= long_span_min_ms else flash_window_ms
                    )
                    right_win = (
                        eff_long_win
                        if right_sp.duration_ms >= long_span_min_ms
                        else flash_window_ms
                    )
                    est_ms = splice_est_ms[k]
                    delta = t_b - t_a
                    if (
                        abs(t_b - est_ms) <= abs(t_a - est_ms)
                        and left_sp.duration_ms >= min_span_ms
                        and delta <= left_win
                    ):
                        tail_freeze[k] = max(tail_freeze.get(k, 0), delta)
                    elif right_sp.duration_ms >= min_span_ms and delta <= right_win:
                        head_freeze[k + 1] = max(head_freeze.get(k + 1, 0), delta)

        for k, est_ms, t_p in splice_near_proxy_cuts:
            if has_real_src:
                if k in checked_splices:
                    continue
                checked_splices.add(k)
                _scan_source_splice(k)
            else:
                left_sp = spans[k]
                right_sp = spans[k + 1]
                left_win = (
                    eff_long_win if left_sp.duration_ms >= long_span_min_ms else flash_window_ms
                )
                right_win = (
                    eff_long_win if right_sp.duration_ms >= long_span_min_ms else flash_window_ms
                )
                delta = abs(est_ms - t_p)
                if t_p < est_ms and left_sp.duration_ms >= min_span_ms and delta <= left_win:
                    tail_freeze[k] = max(tail_freeze.get(k, 0), delta)
                elif t_p > est_ms and right_sp.duration_ms >= min_span_ms and delta <= right_win:
                    head_freeze[k + 1] = max(head_freeze.get(k + 1, 0), delta)

    if not head_freeze and not tail_freeze:
        return tuple(spans)

    updated: list[AssemblySpan] = []
    for idx, sp in enumerate(spans):
        hf = max(sp.video_head_freeze_ms, head_freeze.get(idx, 0))
        tf = max(sp.video_tail_freeze_ms, tail_freeze.get(idx, 0))
        if (
            (hf > 0 or tf > 0)
            and hf + tf < sp.duration_ms - 80
            and (hf != sp.video_head_freeze_ms or tf != sp.video_tail_freeze_ms)
        ):
            updated.append(replace(sp, video_head_freeze_ms=hf, video_tail_freeze_ms=tf))
        else:
            updated.append(sp)
    return tuple(updated)


def _prepare_real_timeline(
    *,
    source_mp4: Path,
    clip_in_ms: int,
    clip_out_ms: int,
    clip_words: tuple[Word, ...],
    work_dir: Path,
    config: V8CompileConfig,
    explicit_shot_cuts_ms: Sequence[int],
    explicit_jump_cuts_ms: Sequence[int],
    source_sentences: Sequence[Sentence] | None = None,
    semantic_assembly_spans: Sequence[AssemblySpan] | None = None,
    semantic_words: Sequence[Word] | None = None,
) -> _PreparedTimeline:
    binary = _resolve_ffmpeg(config.ffmpeg)
    src_w, src_h = _probe_video_dims(source_mp4, ffmpeg=binary)
    src_fps = frame_rate(source_mp4, binary)
    source_ms = probe_duration_ms(source_mp4, binary)
    if clip_out_ms > source_ms:
        raise V8CompileError(
            f"Clip span [{clip_in_ms}, {clip_out_ms}] exceeds {source_mp4.name} ({source_ms} ms)"
        )

    proxy_fps = 25.0 if _resolve_default_asd_onnx(config.asd_onnx_path) is not None else 5.0

    # V10.2 Semantic Multi-Cut fast path: pre-planned non-contiguous spans already have
    # prosody-snapped boundaries & meaning-verified word pruning.
    if semantic_assembly_spans:
        spans_tuple = tuple(semantic_assembly_spans)
        for sp in spans_tuple:
            if sp.source_out_ms > source_ms:
                raise V8CompileError(
                    f"Semantic span [{sp.source_in_ms}, {sp.source_out_ms}] exceeds {source_ms} ms"
                )
        eff_dur_ms = sum(sp.duration_ms for sp in spans_tuple)
        proxy_mp4, clip_wav = _extract_assembled_proxy_and_wav(
            source_mp4,
            spans_tuple,
            work_dir / "clip_track_proxy.mp4",
            work_dir / "clip_16k.wav",
            ffmpeg=binary,
            width=640,
            fps=25.0,
            episode_proxy=config.episode_proxy,
        )
        has_proxy = proxy_mp4.is_file() and proxy_mp4.stat().st_size > 0
        if has_proxy and len(spans_tuple) >= 1:
            flash_src_mp4 = (
                config.episode_proxy.proxy_video_640p
                if (
                    config.episode_proxy is not None
                    and config.episode_proxy.proxy_video_640p.is_file()
                )
                else source_mp4
            )
            flash_src_fps = (
                config.episode_proxy.fps
                if (
                    config.episode_proxy is not None
                    and config.episode_proxy.proxy_video_640p.is_file()
                )
                else src_fps
            )
            stabilized_spans = _detect_in_span_splice_flashes_ms(
                proxy_mp4,
                spans_tuple,
                fps=25.0,
                source_mp4=flash_src_mp4,
                source_fps=flash_src_fps,
                ffmpeg=binary,
            )
            if stabilized_spans != spans_tuple:
                spans_tuple = stabilized_spans
                re_proxy = work_dir / "clip_track_proxy_stabilized.mp4"
                re_wav = work_dir / "clip_16k_stabilized.wav"
                _extract_assembled_proxy_and_wav(
                    source_mp4,
                    spans_tuple,
                    re_proxy,
                    re_wav,
                    ffmpeg=binary,
                    width=640,
                    fps=25.0,
                    include_wav=False,
                    episode_proxy=config.episode_proxy,
                )
                if re_proxy.is_file() and re_proxy.stat().st_size > 0:
                    os.replace(re_proxy, proxy_mp4)
                re_wav.unlink(missing_ok=True)
        has_wav = clip_wav.is_file() and clip_wav.stat().st_size > 0
        sem_eff_words = tuple(semantic_words) if semantic_words else clip_words
        cfr_cuts = (
            tuple(explicit_shot_cuts_ms)
            if explicit_shot_cuts_ms
            else detect_exact_assembled_cuts_ms(
                source_mp4,
                spans_tuple,
                fps=src_fps,
                ffmpeg=binary,
                assembled_proxy_mp4=(
                    proxy_mp4 if has_proxy and abs(src_fps - 25.0) <= 0.1 else None
                ),
            )
        )
        sem_director_proxy: Path | None = None
        if config.director_backend != "offline":
            sem_director_proxy = _build_spliced_director_proxy(
                source_mp4,
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                silence_plan=None,
                assembly_spans=spans_tuple,
                out_mp4=work_dir / "director_spliced_proxy.mp4",
                ffmpeg=binary,
                assembled_proxy_mp4=proxy_mp4 if has_proxy else None,
                assembled_wav=clip_wav if has_wav else None,
            )
        sem_reactions = (
            tuple(
                (r.start_ms, r.end_ms, r.kind)
                for r in detect_laughter_and_reaction_spans(clip_wav, sem_eff_words)
            )
            if clip_wav.is_file() and sem_eff_words
            else ()
        )
        return _PreparedTimeline(
            source_width=src_w,
            source_height=src_h,
            source_fps=src_fps,
            effective_duration_ms=eff_dur_ms,
            effective_words=sem_eff_words,
            raw_shot_cuts_ms=cfr_cuts,
            effective_shot_cuts_ms=cfr_cuts,
            effective_jump_cuts_ms=tuple(
                sorted({j for j in explicit_jump_cuts_ms if 0 < j < eff_dur_ms})
            ),
            silence_plan=None,
            assembly_spans=spans_tuple,
            clip_wav_path=clip_wav,
            proxy_mp4_path=proxy_mp4,
            director_proxy_mp4=sem_director_proxy,
            effective_reaction_spans=sem_reactions,
        )

    raw_dur_ms = clip_out_ms - clip_in_ms
    if (
        config.episode_proxy is not None
        and config.episode_proxy.proxy_video_640p.is_file()
        and config.episode_proxy.episode_wav_48k.is_file()
    ):
        clip_wav = _slice_16k_mono_wav_from_48k(
            config.episode_proxy.episode_wav_48k,
            ((clip_in_ms, clip_out_ms),),
            work_dir / "clip_16k.wav",
        )
        try:
            proxy_mp4 = slice_proxy_spans_fast(
                config.episode_proxy,
                ((clip_in_ms, clip_out_ms),),
                work_dir / "clip_track_proxy.mp4",
                ffmpeg=binary,
            )
        except EpisodeProxyError as exc:
            raise V8CompileError(f"Episode proxy single-span slice failed: {exc}") from exc
    else:
        clip_wav = _extract_clip_wav(
            source_mp4, clip_in_ms, clip_out_ms, work_dir / "clip_16k.wav", ffmpeg=binary
        )
        proxy_mp4 = _extract_clip_proxy(
            source_mp4,
            clip_in_ms,
            clip_out_ms,
            work_dir / "clip_track_proxy.mp4",
            ffmpeg=binary,
            width=640,
            fps=proxy_fps,
        )
    raw_shots = (
        tuple(explicit_shot_cuts_ms)
        if explicit_shot_cuts_ms
        else detect_exact_shot_cuts_ms(
            source_mp4, clip_in_ms=clip_in_ms, clip_out_ms=clip_out_ms, ffmpeg=binary
        )
    )

    # D-377 + D-387 + D-401: VAD sub-word onset tightening + laughter/reaction pause protection.
    tightened_words = _tighten_internal_word_silences(
        tighten_ctc_word_onsets(clip_words, clip_wav), clip_wav
    )
    raw_reaction_spans = tuple(
        (sp.start_ms, sp.end_ms, sp.kind)
        for sp in detect_laughter_and_reaction_spans(clip_wav, tightened_words)
    )
    clip_reaction_spans = tuple((rs, re_) for rs, re_, _ in raw_reaction_spans)
    prep_lang_code = (
        detect_transcript_language(tightened_words)
        if config.language == "auto"
        else config.language
    )
    prep_lang_prof = get_language_profile(prep_lang_code)
    fillers = (
        (KURDISH_FILLER_TOKENS if prep_lang_prof.code == "ckb" else prep_lang_prof.filler_tokens)
        if config.excise_fillers
        else None
    )
    clip_hesitation_spans: tuple[tuple[int, int], ...] = (
        tuple(
            (h.start_ms, h.end_ms)
            for h in detect_voiced_hesitation_spans(
                clip_wav, tightened_words, protected_spans=clip_reaction_spans
            )
        )
        if config.excise_fillers and config.silence_threshold_ms > 0
        else ()
    )

    silence_plan: SilencePlan | None = None
    assembly_spans: tuple[AssemblySpan, ...] | None = None
    eff_words: tuple[Word, ...] = tightened_words
    eff_dur_ms = raw_dur_ms
    eff_shots = raw_shots
    eff_jumps = list(explicit_jump_cuts_ms)

    if config.condense or config.cold_open:
        raw_abs_words = tuple(
            Word(w=w.w, start_ms=clip_in_ms + w.start_ms, end_ms=clip_in_ms + w.end_ms, conf=w.conf)
            for w in clip_words
        )
        tight_abs_words = tuple(
            Word(w=w.w, start_ms=clip_in_ms + w.start_ms, end_ms=clip_in_ms + w.end_ms, conf=w.conf)
            for w in tightened_words
        )
        raw_sentences = (
            tuple(source_sentences)
            if source_sentences is not None
            and sum(len(s.words) for s in source_sentences) == len(tight_abs_words)
            else segment_sentences(raw_abs_words)
        )
        tight_sentences: list[Sentence] = []
        cursor = 0
        for sent in raw_sentences:
            n = len(sent.words)
            tight_sentences.append(
                Sentence(words=tight_abs_words[cursor : cursor + n], complete=sent.complete)
            )
            cursor += n
        story = plan_viral_story_cut(
            tight_sentences,
            clip_in_ms,
            clip_out_ms,
            enable_cold_open=config.cold_open,
            enable_condense=config.condense,
        )
        # Apply interior silence/filler cuts cleanly inside each body span (D-377 + D-378).
        expanded_spans: list[AssemblySpan] = []
        assembled_words: list[Word] = []
        out_cursor_ms = 0
        out_shots: list[int] = []
        for sp in story.spans:
            sp_words_rel = tuple(
                Word(
                    w=w.w,
                    start_ms=max(0, w.start_ms - sp.source_in_ms),
                    end_ms=min(sp.duration_ms, w.end_ms - sp.source_in_ms),
                    conf=w.conf,
                )
                for sent in sp.sentences
                for w in sent.words
                if w.end_ms > sp.source_in_ms and w.start_ms < sp.source_out_ms
            )
            sub_intervals: tuple[tuple[int, int], ...] = ((0, sp.duration_ms),)
            if sp.role != "cold_open" and config.silence_threshold_ms > 0 and sp_words_rel:
                sp_off = sp.source_in_ms - clip_in_ms
                sp_protected = tuple(
                    (max(0, rs - sp_off), min(sp.duration_ms, re_ - sp_off))
                    for rs, re_ in clip_reaction_spans
                    if re_ > sp_off and rs < sp_off + sp.duration_ms
                )
                sp_hesitations = tuple(
                    (max(0, hs - sp_off), min(sp.duration_ms, he - sp_off))
                    for hs, he in clip_hesitation_spans
                    if he > sp_off and hs < sp_off + sp.duration_ms
                )
                sp_plan = plan_silence_tightening(
                    sp_words_rel,
                    0,
                    sp.duration_ms,
                    threshold_ms=config.silence_threshold_ms,
                    target_gap_ms=config.silence_target_gap_ms,
                    filler_tokens=fillers,
                    protected_intervals=sp_protected,
                    extra_remove_intervals=sp_hesitations,
                )
                if sp_plan.total_removed_ms > 0 and sp_plan.retained_intervals_ms:
                    sub_intervals = _snap_sub_intervals_with_cut_picker(
                        sp_plan.retained_intervals_ms,
                        sp_words_rel,
                        clip_wav,
                        sp_offset_ms=sp_off,
                        sp_duration_ms=sp.duration_ms,
                        cut_picker_mode=config.cut_picker_mode,
                    )
            for sub_s, sub_e in sub_intervals:
                abs_s = sp.source_in_ms + sub_s
                abs_e = sp.source_in_ms + sub_e
                if abs_e <= abs_s:
                    continue
                if expanded_spans:
                    gap_src = abs_s - expanded_spans[-1].source_out_ms
                    if abs(gap_src) >= _MAJOR_JUMP_CUT_MIN_REMOVED_MS:
                        eff_jumps.append(out_cursor_ms)
                sub_dur = abs_e - abs_s
                expanded_spans.append(
                    AssemblySpan(
                        span_index=len(expanded_spans),
                        source_in_ms=abs_s,
                        source_out_ms=abs_e,
                        duration_ms=sub_dur,
                        sentences=sp.sentences,
                        role=sp.role,
                    )
                )
                for w in sp_words_rel:
                    mid = (w.start_ms + w.end_ms) // 2
                    if sub_s <= mid < sub_e:
                        ws = out_cursor_ms + max(0, w.start_ms - sub_s)
                        we = out_cursor_ms + min(sub_dur, w.end_ms - sub_s)
                        if we > ws:
                            assembled_words.append(Word(w=w.w, start_ms=ws, end_ms=we, conf=w.conf))
                for sc in raw_shots:
                    sc_abs = clip_in_ms + sc
                    if abs_s < sc_abs < abs_e:
                        out_shots.append(out_cursor_ms + (sc_abs - abs_s))
                out_cursor_ms += sub_dur
        if expanded_spans and assembled_words:
            assembly_spans = tuple(expanded_spans)
            eff_words = tuple(assembled_words)
            eff_dur_ms = out_cursor_ms
            eff_shots = tuple(sorted(set(out_shots)))
    elif config.silence_threshold_ms > 0:
        plan = plan_silence_tightening(
            tightened_words,
            0,
            raw_dur_ms,
            threshold_ms=config.silence_threshold_ms,
            target_gap_ms=config.silence_target_gap_ms,
            filler_tokens=fillers,
            protected_intervals=clip_reaction_spans,
            extra_remove_intervals=clip_hesitation_spans,
        )
        if plan.total_removed_ms > 0:
            plan = _snap_silence_plan_with_cut_picker(
                plan,
                tightened_words,
                clip_wav,
                cut_picker_mode=config.cut_picker_mode,
            )
        if plan.total_removed_ms > 0:
            silence_plan = plan
            eff_words = _remap_words_with_silence_plan(tightened_words, plan)
            eff_dur_ms = raw_dur_ms - plan.total_removed_ms
            eff_shots = tuple(
                sorted(
                    {
                        remap_timestamp(sc, plan)
                        for sc in raw_shots
                        if 0 < remap_timestamp(sc, plan) < eff_dur_ms
                    }
                )
            )
            for rs, re_ in plan.removed_intervals_ms:
                if re_ - rs >= _MAJOR_JUMP_CUT_MIN_REMOVED_MS:
                    eff_jumps.append(remap_timestamp(rs, plan))

    # Stabilize in-span splice flashes directly against the 640p episode proxy (or source_mp4)
    # BEFORE building the 1 fps director_proxy (a 1 fps proxy cannot resolve <= 650 ms flashes).
    if assembly_spans is not None and len(assembly_spans) > 1:
        flash_src_mp4_nonsem = (
            config.episode_proxy.proxy_video_640p
            if (
                config.episode_proxy is not None and config.episode_proxy.proxy_video_640p.is_file()
            )
            else source_mp4
        )
        flash_src_fps_nonsem = (
            config.episode_proxy.fps
            if (
                config.episode_proxy is not None and config.episode_proxy.proxy_video_640p.is_file()
            )
            else src_fps
        )
        assembly_spans = _detect_in_span_splice_flashes_ms(
            None,
            assembly_spans,
            fps=flash_src_fps_nonsem,
            source_mp4=flash_src_mp4_nonsem,
            source_fps=flash_src_fps_nonsem,
            ffmpeg=binary,
        )

    # Build a compact spliced proxy whenever the timeline was modified by assembly or silence
    # trimming so Director, VLM grounding, visual profiling, and energy scoring all sample the
    # exact post-cut timeline (even for offline director runs).
    director_proxy: Path | None = None
    if assembly_spans is not None or silence_plan is not None:
        director_proxy = _build_spliced_director_proxy(
            source_mp4,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            silence_plan=silence_plan,
            assembly_spans=assembly_spans,
            out_mp4=work_dir / "director_spliced_proxy.mp4",
            ffmpeg=binary,
        )

    eff_reactions: tuple[tuple[int, int, str], ...]
    if assembly_spans is not None:
        eff_reactions = _remap_reaction_spans_to_assembly_spans(
            raw_reaction_spans, assembly_spans, clip_in_ms=clip_in_ms
        )
    elif silence_plan is not None:
        eff_reactions = tuple(
            (ns, ne, kind)
            for rs, re_, kind in raw_reaction_spans
            if (ne := remap_timestamp(re_, silence_plan))
            > (ns := remap_timestamp(rs, silence_plan))
        )
    else:
        eff_reactions = raw_reaction_spans

    return _PreparedTimeline(
        source_width=src_w,
        source_height=src_h,
        source_fps=src_fps,
        effective_duration_ms=eff_dur_ms,
        effective_words=eff_words,
        raw_shot_cuts_ms=raw_shots,
        effective_shot_cuts_ms=eff_shots,
        effective_jump_cuts_ms=tuple(sorted({j for j in eff_jumps if 0 < j < eff_dur_ms})),
        silence_plan=silence_plan,
        assembly_spans=assembly_spans,
        clip_wav_path=clip_wav,
        proxy_mp4_path=proxy_mp4,
        director_proxy_mp4=director_proxy,
        effective_reaction_spans=eff_reactions,
    )


def _sanitize_kurdish_repaired_token(text: str) -> str:
    """Remove stray ASCII hyphens inside Kurdish/Arabic tokens while preserving Latin names."""
    if "-" not in text or _ARABIC_KURDISH_RE.search(text) is None:
        return text
    cleaned = " ".join(text.replace("-", " ").split())
    return cleaned if cleaned else text


def _sanitize_word_repair(repair: WordRepair) -> WordRepair:
    if repair.op == "delete":
        return repair
    cleaned = _sanitize_kurdish_repaired_token(repair.repaired)
    return replace(repair, repaired=cleaned) if cleaned != repair.repaired else repair


def _filter_hallucinated_fused_echo_repairs(
    words: Sequence[Word],
    repairs: Sequence[WordRepair],
) -> tuple[WordRepair, ...]:
    """Reject ``replace`` WordRepairs that fuse the preceding 2 tokens with <25% similarity."""
    if not repairs:
        return ()
    from hawedit.v8.editorial_polish import is_hallucinated_fused_echo_repair

    kept: list[WordRepair] = []
    repaired_by_idx: dict[int, str] = {}
    for r in sorted(repairs, key=lambda item: item.word_index):
        if r.op == "replace" and 2 <= r.word_index < len(words):
            raw_prev = (words[r.word_index - 2].w, words[r.word_index - 1].w)
            rep_prev = (
                repaired_by_idx.get(r.word_index - 2, words[r.word_index - 2].w),
                repaired_by_idx.get(r.word_index - 1, words[r.word_index - 1].w),
            )
            if is_hallucinated_fused_echo_repair(r.original, r.repaired, raw_prev) or (
                rep_prev != raw_prev
                and is_hallucinated_fused_echo_repair(r.original, r.repaired, rep_prev)
            ):
                continue
        kept.append(r)
        if r.op == "replace":
            repaired_by_idx[r.word_index] = r.repaired
    return tuple(kept)


_EN_LAUGHTER_BRACKETED: Final[frozenset[str]] = frozenset(
    {
        "[laughter]",
        "[laughs]",
        "[laughing]",
        "(laughter)",
        "(laughs)",
        "(laughing)",
        "*laughs*",
        "*laughter*",
    }
)
_EN_LAUGHTER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:ha){2,}h?|(?:he){2,}h?|(?:ho){2,}h?)$"
)
_LAUGHTER_EDGE_PUNCT: Final[str] = "،,؛;:؟?!.\"'«»…()[]{}-—–*"


def _is_pure_laughter_word(token: str, *, language: str = "ckb") -> bool:
    """Return True for pure spoken laughter tokens in Sorani (ckb) or English (en)."""
    raw = token.strip()
    if not raw:
        return False
    low_raw = raw.lower()
    if low_raw in _EN_LAUGHTER_BRACKETED:
        return True
    cleaned = raw.strip(_LAUGHTER_EDGE_PUNCT)
    if not cleaned:
        return False
    if language == "ckb" and _is_laughter_token(cleaned):
        return True
    low_clean = cleaned.lower()
    if _EN_LAUGHTER_RE.match(low_clean) is not None:
        return True
    # Also catch raw Kurdish laughter in auto/mixed transcripts regardless of language tag.
    return _is_laughter_token(cleaned)


def strip_laughter_tokens_with_index_map(
    words: Sequence[Word],
    *,
    language: str = "ckb",
) -> tuple[tuple[Word, ...], dict[int, tuple[int, ...]]]:
    """Strip pure laughter tokens while preserving exact ``src_idx -> dst_idx`` parity."""
    n_words = len(words)
    if n_words == 0:
        return (), {}
    kept: list[Word] = []
    idx_map: dict[int, tuple[int, ...]] = {}
    for idx, word in enumerate(words):
        if _is_pure_laughter_word(word.w, language=language):
            idx_map[idx] = ()
            continue
        new_idx = len(kept)
        kept.append(word)
        idx_map[idx] = (new_idx,)
    if not kept:
        return tuple(words), {i: (i,) for i in range(n_words)}
    return tuple(kept), idx_map


def apply_word_repairs_with_index_map(
    words: Sequence[Word], repairs: Sequence[WordRepair]
) -> tuple[tuple[Word, ...], dict[int, tuple[int, ...]]]:
    """Apply replace/merge/split/delete repairs preserving monotonic CTC timing (D-424).

    Returns ``(repaired_words, old_index_to_new_indices)`` so downstream ``CaptionBeat`` indices
    remap deterministically whenever tokens merge, split, or drop stutters.
    """
    n_words = len(words)
    by_start: dict[int, WordRepair] = {}
    covered: set[int] = set()
    for r in repairs:
        end_idx = r.span_end_index
        if r.word_index >= n_words or end_idx >= n_words:
            raise DirectorScriptError(
                f"WordRepair span ({r.word_index}..{end_idx}) out of bounds for {n_words} words"
            )
        for idx in range(r.word_index, end_idx + 1):
            if idx in covered:
                raise DirectorScriptError(f"Duplicate/overlapping WordRepair for word_index {idx}")
            covered.add(idx)
        expected_orig = " ".join(words[i].w for i in range(r.word_index, end_idx + 1))
        if expected_orig != r.original:
            raise DirectorScriptError(
                f"WordRepair[{r.word_index}].original ({r.original!r}) != "
                f"word(s) ({expected_orig!r})"
            )
        by_start[r.word_index] = r

    out: list[Word] = []
    index_map: dict[int, tuple[int, ...]] = {}
    i = 0
    while i < n_words:
        rep = by_start.get(i)
        if rep is None:
            new_i = len(out)
            out.append(words[i])
            index_map[i] = (new_i,)
            i += 1
            continue
        if rep.op == "delete":
            index_map[i] = ()
            i += 1
            continue
        if rep.op == "merge":
            end_i = rep.span_end_index
            span_ws = words[i : end_i + 1]
            new_i = len(out)
            out.append(
                Word(
                    w=_sanitize_kurdish_repaired_token(rep.repaired).strip(),
                    start_ms=span_ws[0].start_ms,
                    end_ms=max(span_ws[0].start_ms + 1, span_ws[-1].end_ms),
                    conf=min(w.conf for w in span_ws),
                )
            )
            for k in range(i, end_i + 1):
                index_map[k] = (new_i,)
            i = end_i + 1
            continue
        if rep.op == "split":
            orig = words[i]
            parts = [p for p in _sanitize_kurdish_repaired_token(rep.repaired).split() if p]
            orig_dur = orig.end_ms - orig.start_ms
            mapped: list[int] = []
            if orig_dur < len(parts):
                for p_idx, part in enumerate(parts):
                    p_start = orig.start_ms + min(p_idx, max(0, orig_dur - 1))
                    p_end = min(orig.end_ms, p_start + 1)
                    mapped.append(len(out))
                    out.append(Word(w=part, start_ms=p_start, end_ms=p_end, conf=orig.conf))
            else:
                weights = [max(1, len(p)) for p in parts]
                total_w = sum(weights)
                cursor = orig.start_ms
                for p_idx, (part, weight) in enumerate(zip(parts, weights, strict=True)):
                    if p_idx == len(parts) - 1:
                        seg_end = max(cursor + 1, orig.end_ms)
                    else:
                        rem = len(parts) - 1 - p_idx
                        share = max(1, int(round(orig_dur * (weight / float(total_w)))))
                        seg_end = min(orig.end_ms - rem, cursor + share)
                        seg_end = max(cursor + 1, seg_end)
                    mapped.append(len(out))
                    out.append(Word(w=part, start_ms=cursor, end_ms=seg_end, conf=orig.conf))
                    cursor = seg_end
            index_map[i] = tuple(mapped)
            i += 1
            continue
        # Standard 1:1 replace
        orig = words[i]
        new_i = len(out)
        out.append(
            Word(
                w=_sanitize_kurdish_repaired_token(rep.repaired),
                start_ms=orig.start_ms,
                end_ms=orig.end_ms,
                conf=orig.conf,
            )
        )
        index_map[i] = (new_i,)
        i += 1
    return tuple(out), index_map


def remap_caption_beats_after_repairs(
    beats: Sequence[CaptionBeat],
    index_map: Mapping[int, tuple[int, ...]],
    new_word_count: int,
    *,
    repaired_words: Sequence[Word] | None = None,
) -> tuple[CaptionBeat, ...]:
    """Remap ``CaptionBeat.word_indices`` and ``power_word_index`` after merge/split/delete."""
    if not beats or new_word_count <= 0:
        return ()
    remapped: list[CaptionBeat] = []
    used: set[int] = set()
    for beat in beats:
        mapped_ids: list[int] = []
        for old_i in beat.word_indices:
            for new_i in index_map.get(old_i, ()):
                if 0 <= new_i < new_word_count and new_i not in used and new_i not in mapped_ids:
                    mapped_ids.append(new_i)
        if not mapped_ids:
            continue
        mapped_ids.sort()
        pw_mapped: int | None = None
        if beat.power_word_index is not None:
            pw_cands = [ni for ni in index_map.get(beat.power_word_index, ()) if ni in mapped_ids]
            if pw_cands:
                pw_mapped = pw_cands[0]
        # Keep every chunk within CAPTION_MAX_WORDS (3) and D-383's <= 14-char 3-word limit.
        for start in range(0, len(mapped_ids), 3):
            chunk = tuple(mapped_ids[start : start + 3])
            if (
                repaired_words is not None
                and len(chunk) == 3
                and all(0 <= i < len(repaired_words) for i in chunk)
                and len(" ".join(repaired_words[i].w for i in chunk)) > CAPTION_MAX_SHORT_3_CHARS
            ):
                sub_chunks: tuple[tuple[int, ...], ...] = (chunk[:2], chunk[2:])
            else:
                sub_chunks = (chunk,)
            for sub_chunk in sub_chunks:
                used.update(sub_chunk)
                chunk_pw = pw_mapped if pw_mapped in sub_chunk else None
                remapped.append(
                    CaptionBeat(
                        word_indices=sub_chunk,
                        power_word_index=chunk_pw,
                        accent_color=beat.accent_color,
                    )
                )
    return tuple(remapped)


def _split_overlong_three_word_beats(
    beats: Sequence[CaptionBeat],
    words: Sequence[Word],
    word_repairs: Sequence[WordRepair] = (),
) -> tuple[CaptionBeat, ...]:
    """Split any 3-word beat exceeding D-383's <= 14-char limit into ([:2], [2:])."""
    if not beats or not words:
        return tuple(beats)
    preview_texts = [w.w for w in words]
    for r in word_repairs:
        end_i = r.span_end_index
        if 0 <= r.word_index <= end_i < len(preview_texts):
            if r.op == "delete":
                for idx in range(r.word_index, end_i + 1):
                    preview_texts[idx] = ""
            else:
                preview_texts[r.word_index] = r.repaired
                for idx in range(r.word_index + 1, end_i + 1):
                    preview_texts[idx] = ""
    split_beats: list[CaptionBeat] = []
    beats_split = False
    for b in beats:
        non_empty = [
            preview_texts[i]
            for i in b.word_indices
            if 0 <= i < len(preview_texts) and preview_texts[i]
        ]
        if len(non_empty) == 3 and len(" ".join(non_empty)) > CAPTION_MAX_SHORT_3_CHARS:
            beats_split = True
            for sub in (b.word_indices[:2], b.word_indices[2:]):
                if not sub:
                    continue
                sub_pw = (
                    b.power_word_index
                    if (b.power_word_index is not None and b.power_word_index in sub)
                    else None
                )
                split_beats.append(
                    CaptionBeat(
                        word_indices=sub,
                        power_word_index=sub_pw,
                        accent_color=b.accent_color,
                    )
                )
        else:
            split_beats.append(b)
    return tuple(split_beats) if beats_split else tuple(beats)


def _split_caption_beats_at_breaks(
    beats: Sequence[CaptionBeat],
    words: Sequence[Word],
    break_times_ms: Sequence[int],
) -> tuple[CaptionBeat, ...]:
    """Split any CaptionBeat straddling a cold-open or non-monotonic assembly seam break."""
    breaks = sorted({int(b) for b in break_times_ms if int(b) > 0})
    if not beats or not words or not breaks:
        return tuple(beats)

    def _segment_id(word_idx: int) -> int:
        if not (0 <= word_idx < len(words)):
            return -1
        w = words[word_idx]
        mid = (w.start_ms + w.end_ms) * 0.5
        seg = 0
        for brk in breaks:
            if mid < brk:
                break
            seg += 1
        return seg

    out: list[CaptionBeat] = []
    changed = False
    for b in beats:
        if len(b.word_indices) <= 1:
            out.append(b)
            continue
        runs: list[list[int]] = []
        cur_run: list[int] = [b.word_indices[0]]
        cur_seg = _segment_id(b.word_indices[0])
        for idx in b.word_indices[1:]:
            seg = _segment_id(idx)
            if seg != cur_seg:
                runs.append(cur_run)
                cur_run = [idx]
                cur_seg = seg
            else:
                cur_run.append(idx)
        runs.append(cur_run)
        if len(runs) == 1:
            out.append(b)
            continue
        changed = True
        for run in runs:
            sub = tuple(run)
            sub_pw = (
                b.power_word_index
                if (b.power_word_index is not None and b.power_word_index in sub)
                else None
            )
            out.append(
                CaptionBeat(
                    word_indices=sub,
                    power_word_index=sub_pw,
                    accent_color=b.accent_color,
                )
            )
    return tuple(out) if changed else tuple(beats)


def apply_word_repairs(words: Sequence[Word], repairs: Sequence[WordRepair]) -> tuple[Word, ...]:
    """Return a new word tuple with audio-grounded repairs applied (preserving CTC timing)."""
    repaired, _ = apply_word_repairs_with_index_map(words, repairs)
    return repaired


def measure_audio_seam_clicks_db(
    pcm_samples: Sequence[int | float] | Any,
    sample_rate: int,
    cut_times_ms: Sequence[int],
) -> tuple[float | None, tuple[str, ...]]:
    """Detect un-faded digital step clicks/pops within +-25 ms of edit seams (D-399)."""
    import numpy as np

    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")
    samples = np.asarray(pcm_samples, dtype=np.float64).ravel()
    n = int(samples.size)
    if n < 2 or not cut_times_ms:
        return None, ()

    seam_half = max(1, int(round(0.012 * sample_rate)))
    base_half = max(seam_half + 1, int(round(0.250 * sample_rate)))
    max_click_db: float | None = None
    defects: list[str] = []

    for cut_ms in cut_times_ms:
        cut_idx = int(round((float(cut_ms) / 1000.0) * sample_rate))
        if cut_idx <= 0 or cut_idx >= n:
            continue
        b_lo = max(0, cut_idx - base_half)
        b_hi = min(n, cut_idx + base_half + 1)
        if b_hi - b_lo < 2:
            continue
        local_diffs = np.abs(np.diff(samples[b_lo:b_hi]))
        s_lo = max(0, (cut_idx - seam_half) - b_lo)
        s_hi = min(int(local_diffs.size), (cut_idx + seam_half) - b_lo + 1)
        if s_hi <= s_lo:
            continue
        rel_peak = int(np.argmax(local_diffs[s_lo:s_hi]))
        peak_pos = s_lo + rel_peak
        seam_peak = float(local_diffs[peak_pos])

        # Dirac impulse isolation: true step clicks spike >=6x over +-3..16 immediate neighbors,
        # >=2.2x over neighbor p90, and >=2.0x over immediate peak+-1..2 samples (rejecting
        # broadband /s/ sibilants while catching every real AAC-encoded step click).
        nbr_parts = []
        if peak_pos - 3 > 0:
            nbr_parts.append(local_diffs[max(0, peak_pos - 16) : peak_pos - 2])
        if peak_pos + 3 < int(local_diffs.size):
            nbr_parts.append(local_diffs[peak_pos + 3 : min(int(local_diffs.size), peak_pos + 17)])
        nbr_diffs = np.concatenate(nbr_parts) if nbr_parts else local_diffs
        nbr_median = max(float(np.median(nbr_diffs)), 1.0)
        p90_nbr = max(float(np.percentile(nbr_diffs, 90)), 1.0)
        adj2_parts = []
        if peak_pos > 0:
            adj2_parts.append(local_diffs[max(0, peak_pos - 2) : peak_pos])
        if peak_pos + 1 < int(local_diffs.size):
            adj2_parts.append(local_diffs[peak_pos + 1 : min(int(local_diffs.size), peak_pos + 3)])
        adj2_vals = (
            sorted((float(v) for v in np.concatenate(adj2_parts)), reverse=True)
            if adj2_parts
            else []
        )
        adj2_second = adj2_vals[1] if len(adj2_vals) >= 2 else 0.0
        impulse_ratio = seam_peak / nbr_median
        is_isolated_impulse = (
            impulse_ratio >= 6.0
            and (seam_peak / p90_nbr) >= 2.2
            and (seam_peak / max(adj2_second, 1.0)) >= 2.0
        )

        outer_parts = []
        if s_lo > 0:
            outer_parts.append(local_diffs[:s_lo])
        if s_hi < int(local_diffs.size):
            outer_parts.append(local_diffs[s_hi:])
        base_diffs = np.concatenate(outer_parts) if outer_parts else local_diffs
        # 1 LSB floor prevents division by zero across silent/DC baselines.
        baseline = max(float(np.median(base_diffs)), 1.0)
        click_db = max(0.0, 20.0 * math.log10(seam_peak / baseline)) if seam_peak > 0.0 else 0.0
        # Report true isolated step-impulse click dB (Dirac isolation and jump above noise
        # floor); quiet 1-LSB digital-silence steps report 0.0 dB instead of inflating to 25 dB.
        true_impulse_db = (
            click_db if (is_isolated_impulse and seam_peak > _SEAM_CLICK_MIN_JUMP) else 0.0
        )
        if max_click_db is None or true_impulse_db > max_click_db:
            max_click_db = true_impulse_db
        if (
            click_db > _SEAM_CLICK_MIN_DB
            and seam_peak > _SEAM_CLICK_MIN_JUMP
            and is_isolated_impulse
        ):
            defects.append(
                f"seam_click: cut at {cut_ms / 1000.0:.3f}s spiked +{click_db:.1f} dB "
                f"(jump={int(round(seam_peak))}/32767, crest={impulse_ratio:.1f}x)"
            )

    return (round(max_click_db, 2) if max_click_db is not None else None), tuple(defects)


def _inspect_subtitle_pacing(
    *,
    subtitle_chunks: Sequence[Any] = (),
    srt_path: Path | None = None,
) -> tuple[float | None, float | None, int | None, tuple[tuple[int, int, str], ...]]:
    """Measure ``(p95_cps, max_cps, min_cue_ms, flash_cues)`` from SRT or rendered chunks."""
    cues: list[tuple[int, int, str]] = []
    if srt_path is not None and srt_path.is_file():
        raw_srt = srt_path.read_text(encoding="utf-8", errors="replace")
        for block in re.split(r"\r?\n\r?\n+", raw_srt.strip()):
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            tc_idx = next(
                (i for i, ln in enumerate(lines) if _SRT_TIMECODE_RE.search(ln) is not None),
                None,
            )
            if tc_idx is None:
                continue
            m = _SRT_TIMECODE_RE.search(lines[tc_idx])
            if m is None:
                continue
            h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in m.groups())
            start_ms = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
            end_ms = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
            clean = " ".join(_SUB_MARKUP_RE.sub("", " ".join(lines[tc_idx + 1 :])).split())
            if clean:
                cues.append((start_ms, end_ms - start_ms, clean))
    elif subtitle_chunks:
        for chunk in subtitle_chunks:
            start_ms = int(getattr(chunk, "start_ms", 0))
            end_ms = int(getattr(chunk, "end_ms", 0))
            raw_text = str(getattr(chunk, "text", ""))
            if not raw_text and hasattr(chunk, "words"):
                raw_text = " ".join(
                    str(getattr(w, "text", getattr(w, "w", ""))) for w in chunk.words
                )
            clean = " ".join(_SUB_MARKUP_RE.sub("", raw_text).split())
            if clean:
                cues.append((start_ms, end_ms - start_ms, clean))

    if not cues:
        return None, None, None, ()

    cps_values: list[float] = []
    min_cue_ms: int | None = None
    flash_cues: list[tuple[int, int, str]] = []
    for start_ms, dur_ms, clean in cues:
        if min_cue_ms is None or dur_ms < min_cue_ms:
            min_cue_ms = dur_ms
        if dur_ms < _GRILL_MIN_SUBTITLE_CUE_MS:
            flash_cues.append((start_ms, dur_ms, clean))
        if dur_ms > 0:
            cps_values.append(len(clean) / (dur_ms / 1000.0))

    if not cps_values:
        return None, None, min_cue_ms, tuple(flash_cues)
    vals = sorted(cps_values)
    pos = 0.95 * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(vals) - 1, lo + 1)
    p95 = vals[lo] + (pos - lo) * (vals[hi] - vals[lo])
    return round(p95, 2), round(vals[-1], 2), min_cue_ms, tuple(flash_cues)


def measure_subtitle_cps(
    *,
    subtitle_chunks: Sequence[Any] = (),
    srt_path: Path | None = None,
) -> tuple[float | None, float | None]:
    """Compute ``(p95_cps, max_cps)`` from subtitle chunks or an SRT file (D-399)."""
    p95, max_cps, _min_cue_ms, _flash = _inspect_subtitle_pacing(
        subtitle_chunks=subtitle_chunks, srt_path=srt_path
    )
    return p95, max_cps


def measure_clip_vmaf(
    rendered_mp4: Path,
    reference_mp4: Path,
    ffmpeg: Path | None = None,
) -> float | None:
    """Measure optional VMAF score via ``hawedit.measure.probe_vmaf`` (D-399)."""
    binary = _resolve_ffmpeg(ffmpeg)
    result = _measure.probe_vmaf(rendered_mp4, reference_mp4, binary)
    if result is None or not math.isfinite(result.vmaf_score):
        return None
    return round(float(result.vmaf_score), 2)


def grill_rendered_v8_video(
    mp4_path: Path,
    *,
    expected_duration_ms: int | None = None,
    max_silence_s: float = 0.48,
    double_cut_window_s: float = 0.35,
    ffmpeg: Path | None = None,
    cut_times_ms: Sequence[int] = (),
    shot_cuts_ms: Sequence[int] = (),
    locked_crops: Sequence[LockedCropWindow] = (),
    source_height: int = 1080,
    subtitle_srt_path: Path | None = None,
    subtitle_chunks: Sequence[Any] = (),
    reference_mp4: Path | None = None,
    canvas_w: int = 1080,
    canvas_h: int = 1920,
    hook_bbox_ms: tuple[int, int, int, int] | tuple[int, int, int, int, int, int] | None = None,
    caption_bboxes_ms: Sequence[
        tuple[int, int, int, int] | tuple[int, int, int, int, int, int]
    ] = (),
    card_bboxes_ms: Sequence[tuple[int, int, int, int] | tuple[int, int, int, int, int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int] | tuple[int, int, int, int, int, int]] = (),
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
) -> VideoGrillReport:
    """Forensically grill a rendered V8 MP4 for double-cuts, trailing cuts, silences & clipping.

    Checks (D-387, D-399):
    - (a) ``double_cuts``: consecutive visual cuts (``MAD > 18.0``) ``<= double_cut_window_s``
      apart — MUST be ``0``.
    - (b) ``trailing_cuts``: any visual cut in the final ``0.80 s`` — MUST be ``0``.
    - (c) ``long_silences``: audio silences ``>= max_silence_s`` at ``-35 dB`` — MUST be ``0``.
    - (d) ``audio_flat_factor``: ``astats`` ``Flat factor`` — MUST be ``0.0`` (zero clipping).
    - (e) ``expected_duration_ms`` sanity check when supplied.
    - (f) Signal forensics: ``lra_lu`` (from same-pass ``loudnorm``), edit-seam audio clicks,
      camera crop jitter & eye-line telemetry, subtitle P95/max CPS, and optional VMAF.
    """
    import numpy as np

    if not mp4_path.is_file():
        raise V8CompileError(f"Cannot grill missing MP4: {mp4_path}")
    if max_silence_s <= 0.0 or not math.isfinite(max_silence_s):
        raise V8CompileError(f"max_silence_s must be positive finite, got {max_silence_s!r}")
    if double_cut_window_s <= 0.0 or not math.isfinite(double_cut_window_s):
        raise V8CompileError(
            f"double_cut_window_s must be positive finite, got {double_cut_window_s!r}"
        )

    binary = _resolve_ffmpeg(ffmpeg)
    duration_ms = probe_duration_ms(mp4_path, binary)
    fps = frame_rate(mp4_path, binary)
    duration_s = duration_ms / 1000.0

    # 1 + 2. Visual MAD scan and Audio forensic scan run concurrently (D-425).
    v_cmd = [
        str(binary),
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(mp4_path),
        "-vf",
        f"scale={_GRILL_SCAN_W}:{_GRILL_SCAN_H}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-",
    ]
    a_cmd = [
        str(binary),
        "-hide_banner",
        "-i",
        str(mp4_path),
        "-vn",
        "-filter_complex",
        f"[0:a]asplit=2[a_pcm][a_stat];"
        f"[a_stat]silencedetect=noise=-35dB:d={max_silence_s:.3f},"
        "aformat=sample_fmts=s16,astats=reset=0,"
        "loudnorm=I=-14:TP=-1:LRA=11:print_format=json[a_null]",
        "-map",
        "[a_pcm]",
        "-ac",
        "1",
        "-ar",
        "48000",
        "-f",
        "s16le",
        "-",
        "-map",
        "[a_null]",
        "-f",
        "null",
        "-",
    ]
    v_timeout = max(60.0, duration_s * 3.0)
    a_timeout = max(60.0, duration_s * 2.0)
    with ThreadPoolExecutor(max_workers=2) as grill_pool:
        v_fut = grill_pool.submit(
            subprocess.run, v_cmd, capture_output=True, check=False, timeout=v_timeout
        )
        a_fut = grill_pool.submit(
            subprocess.run, a_cmd, capture_output=True, check=False, timeout=a_timeout
        )
        v_proc = v_fut.result()
        a_proc = a_fut.result()

    if v_proc.returncode != 0:
        err = v_proc.stderr.decode("utf-8", errors="replace").strip()[:400]
        raise V8CompileError(f"Video grill frame scan failed on {mp4_path}: {err}")

    frame_bytes = _GRILL_SCAN_W * _GRILL_SCAN_H
    frame_count = len(v_proc.stdout) // frame_bytes
    if frame_count < 2:
        raise V8CompileError(f"Video grill decoded < 2 frames from {mp4_path} ({frame_count})")
    frames = np.frombuffer(v_proc.stdout[: frame_count * frame_bytes], dtype=np.uint8).reshape(
        (frame_count, _GRILL_SCAN_H, _GRILL_SCAN_W)
    )
    diffs = np.abs(frames[1:].astype(np.int16) - frames[:-1].astype(np.int16))
    mads = np.mean(diffs, axis=(1, 2))
    cut_indices = np.where(mads > _GRILL_CUT_MAD_THRESHOLD)[0]
    cut_times_s = tuple(round(float(idx + 1) / fps, 3) for idx in cut_indices)

    double_cuts: list[tuple[float, float]] = []
    for prev_t, cur_t in pairwise(cut_times_s):
        if (cur_t - prev_t) <= double_cut_window_s + 1e-6:
            double_cuts.append((prev_t, cur_t))

    trailing_cuts = tuple(
        t for t in cut_times_s if (duration_s - t) <= _GRILL_TRAILING_WINDOW_S + 1e-6
    )

    a_stderr = (
        a_proc.stderr.decode("utf-8", errors="replace")
        if isinstance(a_proc.stderr, bytes | bytearray)
        else str(a_proc.stderr)
    )
    if a_proc.returncode != 0:
        raise V8CompileError(f"Audio grill scan failed on {mp4_path}: {a_stderr.strip()[:400]}")

    long_silences: list[tuple[float, float]] = []
    open_start: float | None = None
    flat_factors: list[float] = []
    peak_levels_db: list[float] = []
    lra_lu: float | None = None
    loudness_lufs: float | None = None
    for line in a_stderr.splitlines():
        if (m_start := _SILENCE_START_RE.search(line)) is not None:
            open_start = float(m_start.group(1))
        if (m_end := _SILENCE_END_RE.search(line)) is not None:
            end_s = float(m_end.group(1))
            start_s = open_start if open_start is not None else max(0.0, end_s - max_silence_s)
            if (end_s - start_s) >= max_silence_s - 1e-3:
                long_silences.append((round(start_s, 3), round(end_s, 3)))
            open_start = None
        if (m_flat := _FLAT_FACTOR_RE.search(line)) is not None:
            raw_ff = m_flat.group(1).lower()
            if raw_ff not in ("nan", "inf"):
                flat_factors.append(float(raw_ff))
        if (m_peak := _PEAK_LEVEL_DB_RE.search(line)) is not None:
            peak_levels_db.append(float(m_peak.group(1)))
    if (m_lufs := _LOUDNORM_I_RE.search(a_stderr)) is not None:
        val_lufs = float(m_lufs.group(1))
        if math.isfinite(val_lufs):
            loudness_lufs = round(val_lufs, 2)
    if (m_lra := _LOUDNORM_LRA_RE.search(a_stderr)) is not None:
        val_lra = float(m_lra.group(1))
        if math.isfinite(val_lra):
            lra_lu = round(val_lra, 2)
    if open_start is not None and (duration_s - open_start) >= max_silence_s - 1e-3:
        long_silences.append((round(open_start, 3), round(duration_s, 3)))

    audio_flat_factor = max(flat_factors) if flat_factors else 0.0
    max_peak_db = max(peak_levels_db) if peak_levels_db else None
    # Sub-full-scale quantization plateaus (e.g. -5.9 dBFS) are not digital clipping; only flag
    # Flat factor > 0 when Peak level dB is absent (synthetic stderr) or within 0.5 dB of 0 dBFS.
    has_true_clipping = audio_flat_factor > 0.0 and (max_peak_db is None or max_peak_db >= -0.5)

    # 3. Edit-seam audio click forensics & BS.1770-5 decoded true-peak measurement from pass #2.
    max_seam_click_db: float | None = None
    seam_click_defects: tuple[str, ...] = ()
    audio_true_peak_dbtp: float | None = None
    if isinstance(a_proc.stdout, bytes | bytearray):
        pcm_bytes = a_proc.stdout[: (len(a_proc.stdout) // 2) * 2]
        if pcm_bytes:
            pcm = np.frombuffer(pcm_bytes, dtype="<i2")
            if cut_times_ms:
                max_seam_click_db, seam_click_defects = measure_audio_seam_clicks_db(
                    pcm, 48_000, cut_times_ms
                )
            from hawedit.audio_craft import measure_true_peak_dbfs

            tp_val = measure_true_peak_dbfs(pcm.astype(np.float64) / 32768.0, 48_000)
            audio_true_peak_dbtp = round(tp_val, 2) if math.isfinite(tp_val) else -120.0

    # 4. Reframing stability, subtitle CPS, and optional VMAF telemetry.
    crop_jitter_px_rms: float | None = None
    eye_line_y_ratio: float | None = None
    if locked_crops:
        crop_cuts_ms = tuple(sorted({*cut_times_ms, *shot_cuts_ms}))
        crop_jitter_px_rms, eye_line_y_ratio = measure_crop_stability(
            locked_crops, source_height=source_height, shot_cuts_ms=crop_cuts_ms
        )

    eff_srt = subtitle_srt_path
    if eff_srt is None and not subtitle_chunks:
        sibling_srt = mp4_path.with_suffix(".srt")
        if sibling_srt.is_file():
            eff_srt = sibling_srt
    subtitle_p95_cps, subtitle_max_cps, subtitle_min_cue_ms, subtitle_flash_cues = (
        _inspect_subtitle_pacing(subtitle_chunks=subtitle_chunks, srt_path=eff_srt)
    )
    vmaf_score = (
        measure_clip_vmaf(mp4_path, reference_mp4, binary) if reference_mp4 is not None else None
    )

    defects: list[str] = []
    if double_cuts:
        pairs = ", ".join(f"{a:.2f}s->{b:.2f}s" for a, b in double_cuts)
        defects.append(
            f"double_cuts: {len(double_cuts)} flash(es) <= {double_cut_window_s:.2f}s apart "
            f"({pairs})"
        )
    if trailing_cuts:
        times = ", ".join(f"{t:.2f}s" for t in trailing_cuts)
        defects.append(
            f"trailing_cuts: {len(trailing_cuts)} cut(s) within final "
            f"{_GRILL_TRAILING_WINDOW_S:.2f}s ({times})"
        )
    if long_silences:
        spans = ", ".join(f"{s:.2f}s..{e:.2f}s" for s, e in long_silences)
        defects.append(
            f"long_silences: {len(long_silences)} silence(s) >= {max_silence_s:.2f}s at -35 dB "
            f"({spans})"
        )
    if has_true_clipping:
        defects.append(f"audio_clipping: Flat factor {audio_flat_factor:.6f} > 0.0")
    if seam_click_defects:
        defects.extend(seam_click_defects)
    if subtitle_flash_cues:
        flashes = ", ".join(
            f"{s / 1000.0:.2f}s ({d}ms '{txt[:16]}')" for s, d, txt in subtitle_flash_cues[:4]
        )
        defects.append(
            f"subtitle_flash_cue: {len(subtitle_flash_cues)} cue(s) < "
            f"{_GRILL_MIN_SUBTITLE_CUE_MS} ms ({flashes})"
        )
    if subtitle_max_cps is not None and subtitle_max_cps > _GRILL_MAX_SUBTITLE_CPS:
        defects.append(
            f"subtitle_extreme_cps: max_cps={subtitle_max_cps:.2f} > {_GRILL_MAX_SUBTITLE_CPS:.1f}"
        )
    if expected_duration_ms is not None:
        tol_ms = max(500, int(round(expected_duration_ms * 0.05)))
        if abs(duration_ms - expected_duration_ms) > tol_ms:
            defects.append(
                f"duration_mismatch: rendered {duration_ms} ms vs expected "
                f"{expected_duration_ms} ms (tol {tol_ms} ms)"
            )

    overlay_face_overlap_defects: tuple[str, ...] = ()
    max_face_overlap_ratio = 0.0
    if (hook_bbox_ms is not None or caption_bboxes_ms or card_bboxes_ms) and (
        face_boxes_ms or split_screen_windows_ms
    ):
        occlusion = audit_overlay_face_occlusion(
            duration_ms=max(1, duration_ms),
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            hook_bbox_ms=hook_bbox_ms,
            caption_bboxes_ms=caption_bboxes_ms,
            card_bboxes_ms=card_bboxes_ms,
            face_boxes_ms=face_boxes_ms,
            split_screen_windows_ms=split_screen_windows_ms,
        )
        overlay_face_overlap_defects = occlusion.defects
        max_face_overlap_ratio = occlusion.max_face_overlap_ratio
        if not occlusion.passed:
            defects.extend(occlusion.defects)

    return VideoGrillReport(
        mp4_path=mp4_path,
        duration_ms=duration_ms,
        fps=fps,
        frame_count=frame_count,
        cut_times_s=cut_times_s,
        double_cuts=tuple(double_cuts),
        trailing_cuts=trailing_cuts,
        long_silences=tuple(long_silences),
        audio_flat_factor=audio_flat_factor,
        passed=not defects,
        defects=tuple(defects),
        max_seam_click_db=max_seam_click_db,
        seam_click_defects=seam_click_defects,
        lra_lu=lra_lu,
        crop_jitter_px_rms=crop_jitter_px_rms,
        eye_line_y_ratio=eye_line_y_ratio,
        subtitle_p95_cps=subtitle_p95_cps,
        subtitle_max_cps=subtitle_max_cps,
        subtitle_min_cue_ms=subtitle_min_cue_ms,
        vmaf_score=vmaf_score,
        loudness_lufs=loudness_lufs,
        audio_true_peak_dbtp=audio_true_peak_dbtp,
        overlay_face_overlap_defects=overlay_face_overlap_defects,
        max_face_overlap_ratio=max_face_overlap_ratio,
    )


def apply_critique_patch(script: DirectorScript, patch: Mapping[str, Any]) -> DirectorScript:
    """Apply one surgical Watch-Before-Ship JSON patch to ``script`` (D-386)."""
    if not isinstance(patch, Mapping):
        raise DirectorScriptError(
            f"Critique patch must be a JSON object, got {type(patch).__name__}"
        )
    if not patch:
        raise DirectorScriptError("Critique patch must not be empty")
    if invalid := set(patch.keys()) - PATCHABLE_DIRECTOR_FIELDS:
        raise DirectorScriptError(f"Critique patch contains disallowed field(s): {sorted(invalid)}")
    merged = script.to_dict()
    merged.update(patch)
    return DirectorScript.from_dict(merged)


def _normalize_critique_word_repairs(
    script: DirectorScript,
    *,
    effective_words: Sequence[Word],
    prior_repaired_words: Sequence[Word],
    prior_repair_idx_map: Mapping[int, tuple[int, ...]] | None = None,
) -> DirectorScript:
    """Re-anchor critique WordRepair onto effective_words while preserving op and span."""
    if not script.word_repairs:
        return script
    inv_map: dict[int, list[int]] = {}
    if prior_repair_idx_map:
        for orig_i, new_idxs in prior_repair_idx_map.items():
            for ni in new_idxs:
                inv_map.setdefault(ni, []).append(orig_i)

    def _effective_span_matches(rep: WordRepair) -> bool:
        end_i = rep.span_end_index
        if not (0 <= rep.word_index <= end_i < len(effective_words)):
            return False
        expected = " ".join(effective_words[k].w for k in range(rep.word_index, end_i + 1))
        return expected == rep.original

    def _resolve_orig_span(prior_start: int, prior_end: int) -> tuple[int, int] | None:
        if inv_map:
            orig_ids: list[int] = []
            for ni in range(prior_start, prior_end + 1):
                orig_ids.extend(inv_map.get(ni, ()))
            if orig_ids:
                lo, hi = min(orig_ids), max(orig_ids)
                if 0 <= lo <= hi < len(effective_words):
                    return lo, hi
        if not (0 <= prior_start <= prior_end < len(prior_repaired_words)):
            return None
        t_start = prior_repaired_words[prior_start].start_ms
        t_end = prior_repaired_words[prior_end].end_ms
        overlapping = [
            idx
            for idx, w in enumerate(effective_words)
            if w.start_ms < t_end and w.end_ms > t_start
        ]
        if overlapping:
            return overlapping[0], overlapping[-1]
        return None

    normalized: list[WordRepair] = []
    changed = False
    for r in script.word_repairs:
        if _effective_span_matches(r):
            normalized.append(r)
            continue
        p_end = r.span_end_index
        if (
            0 <= r.word_index <= p_end < len(prior_repaired_words)
            and " ".join(prior_repaired_words[k].w for k in range(r.word_index, p_end + 1))
            == r.original
        ):
            orig_span = _resolve_orig_span(r.word_index, p_end)
            if orig_span is not None:
                orig_s, orig_e = orig_span
                orig_text = " ".join(effective_words[k].w for k in range(orig_s, orig_e + 1))
                if orig_e > orig_s:
                    if (
                        r.op in ("replace", "merge")
                        and orig_e - orig_s <= 2
                        and not any(ch.isspace() for ch in r.repaired.strip())
                    ):
                        normalized.append(
                            WordRepair(
                                word_index=orig_s,
                                end_word_index=orig_e,
                                original=orig_text,
                                repaired=r.repaired,
                                reason=r.reason,
                                op="merge",
                            )
                        )
                        changed = True
                        continue
                else:
                    sibling_new = (
                        prior_repair_idx_map.get(orig_s, ()) if prior_repair_idx_map else ()
                    )
                    if (
                        len(sibling_new) > 1
                        and r.word_index in sibling_new
                        and p_end in sibling_new
                    ):
                        rebuilt_parts: list[str] = []
                        inserted = False
                        for k in sibling_new:
                            if not (0 <= k < len(prior_repaired_words)):
                                continue
                            if r.word_index <= k <= p_end:
                                if not inserted:
                                    if r.op != "delete":
                                        rebuilt_parts.append(r.repaired)
                                    inserted = True
                                continue
                            rebuilt_parts.append(prior_repaired_words[k].w)
                        rebuilt_tokens = " ".join(rebuilt_parts).split()
                        if not rebuilt_tokens:
                            normalized.append(
                                WordRepair(
                                    word_index=orig_s,
                                    end_word_index=None,
                                    original=orig_text,
                                    repaired="",
                                    reason=r.reason,
                                    op="delete",
                                )
                            )
                            changed = True
                            continue
                        if len(rebuilt_tokens) == 1:
                            normalized.append(
                                WordRepair(
                                    word_index=orig_s,
                                    end_word_index=None,
                                    original=orig_text,
                                    repaired=rebuilt_tokens[0],
                                    reason=r.reason,
                                    op="replace",
                                )
                            )
                            changed = True
                            continue
                        if 2 <= len(rebuilt_tokens) <= 3:
                            normalized.append(
                                WordRepair(
                                    word_index=orig_s,
                                    end_word_index=None,
                                    original=orig_text,
                                    repaired=" ".join(rebuilt_tokens),
                                    reason=r.reason,
                                    op="split",
                                )
                            )
                            changed = True
                            continue
                    eff_op: Literal["replace", "merge", "split", "delete"] = (
                        "replace" if r.op == "merge" else r.op
                    )
                    normalized.append(
                        WordRepair(
                            word_index=orig_s,
                            end_word_index=None,
                            original=orig_text,
                            repaired=r.repaired,
                            reason=r.reason,
                            op=eff_op,
                        )
                    )
                    changed = True
                    continue
        normalized.append(r)
    return replace(script, word_repairs=tuple(normalized)) if changed else script


def rebase_words_to_clip(
    words: Sequence[Word], *, clip_in_ms: int, clip_out_ms: int
) -> tuple[Word, ...]:
    """Extract and rebase source-timeline words into clip-relative ``[0, duration_ms]``."""
    if clip_in_ms < 0 or clip_out_ms <= clip_in_ms:
        raise V8CompileError(f"Invalid clip span [{clip_in_ms}, {clip_out_ms})")
    dur = clip_out_ms - clip_in_ms
    rebased = [
        Word(w=w.w, start_ms=s, end_ms=e, conf=w.conf)
        for w in words
        if w.end_ms > clip_in_ms
        and w.start_ms < clip_out_ms
        and (e := min(dur, w.end_ms - clip_in_ms)) > (s := max(0, w.start_ms - clip_in_ms))
    ]
    if not rebased:
        raise V8CompileError(f"No transcript words fall within [{clip_in_ms}, {clip_out_ms})")
    return tuple(rebased)


def parse_sentence_indices(spec: str) -> tuple[int, ...]:
    """Parse ``--sentences`` spec (e.g. ``'86-87'``, ``'s86-87'``, ``'19,20,21'``, ``'7'``)."""
    text = spec.strip()
    if not text:
        raise V8CompileError("--sentences spec must not be empty")
    indices: list[int] = []
    for raw in text.split(","):
        token = raw.strip()
        m = _SENTENCE_TOKEN_RE.fullmatch(token)
        if m is None:
            raise V8CompileError(f"Invalid --sentences token {token!r}")
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) is not None else start
        if end < start:
            raise V8CompileError(f"Reversed --sentences range {token!r}")
        indices.extend(range(start, end + 1))
    return tuple(dict.fromkeys(indices))


def load_transcript_words(transcript_path: Path) -> tuple[Word, ...]:
    """Load aligned ``Word`` entries from a HawEdit transcript JSON file."""
    if not transcript_path.is_file():
        raise V8CompileError(f"Transcript file not found: {transcript_path}")
    try:
        payload = json.loads(transcript_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise V8CompileError(f"Failed to read transcript JSON {transcript_path}: {exc}") from exc

    raw_words: Any = (
        payload["words"]
        if isinstance(payload, dict) and isinstance(payload.get("words"), list)
        else payload
        if isinstance(payload, list)
        else None
    )
    if raw_words is None:
        raise V8CompileError(f"Transcript JSON {transcript_path} must contain a 'words' list")
    words: list[Word] = []
    for idx, item in enumerate(raw_words):
        if not isinstance(item, Mapping):
            raise V8CompileError(f"Transcript word[{idx}] must be a JSON object")
        try:
            words.append(Word(item["w"], item["start_ms"], item["end_ms"], item.get("conf", 1.0)))
        except (KeyError, TypeError, ValueError) as exc:
            raise V8CompileError(f"Invalid transcript word[{idx}]: {exc}") from exc
    if not words:
        raise V8CompileError(f"Transcript {transcript_path} contains zero words")
    return tuple(words)


def select_clip_span_from_sentences(
    words: Sequence[Word],
    sentence_indices: Sequence[int],
    *,
    pad_before_ms: int = 120,
    pad_after_ms: int = 150,
    max_duration_ms: int | None = None,
) -> tuple[int, int, tuple[Word, ...]]:
    """Resolve ``sentence_indices`` via ``segment_sentences`` into ``(in_ms, out_ms, words)``."""
    if not sentence_indices or pad_before_ms < 0 or pad_after_ms < 0:
        raise V8CompileError("sentence_indices must be non-empty and padding non-negative")
    if max_duration_ms is not None and max_duration_ms <= 0:
        raise V8CompileError(f"max_duration_ms must be positive, got {max_duration_ms}")
    sentences = segment_sentences(words)
    for idx in sentence_indices:
        if not (0 <= idx < len(sentences)):
            raise V8CompileError(f"Sentence index {idx} out of range ({len(sentences)} sentences)")
    ordered = sorted(sentence_indices)
    clip_in = max(0, sentences[ordered[0]].start_ms - pad_before_ms)
    clip_out = sentences[ordered[-1]].end_ms + pad_after_ms
    if max_duration_ms is not None:
        clip_out = min(max_duration_ms, clip_out)
        if clip_out <= clip_in:
            raise V8CompileError(
                f"Selected clip span [{clip_in}, {clip_out}] is empty after clamping to "
                f"max_duration_ms={max_duration_ms}"
            )
    return clip_in, clip_out, rebase_words_to_clip(words, clip_in_ms=clip_in, clip_out_ms=clip_out)


def _enforce_style_camera_restraint(
    moves: Sequence[CameraMove],
    style: ClientStylePreset,
) -> tuple[CameraMove, ...]:
    """Enforce preset camera policy (D-388): broadcast_news locks 1.00x; cap scale to preset."""
    if not moves or not style.allow_camera_moves:
        return ()
    max_s = min(CAMERA_MAX_SCALE, float(style.max_camera_scale))
    out: list[CameraMove] = []
    for move in moves:
        s0 = max(CAMERA_MIN_SCALE, min(max_s, float(move.scale_start)))
        s1 = max(CAMERA_MIN_SCALE, min(max_s, float(move.scale_end)))
        if s0 <= CAMERA_MIN_SCALE + 1e-4 and s1 <= CAMERA_MIN_SCALE + 1e-4:
            continue
        out.append(
            CameraMove(
                start_ms=move.start_ms,
                end_ms=move.end_ms,
                kind=move.kind,
                scale_start=round(s0, 4),
                scale_end=round(s1, 4),
                reason=move.reason,
            )
        )
    return tuple(out)


_SPLIT_SEAM_SNAP_MS: Final[int] = 400
_MIN_SPLIT_WINDOW_MS: Final[int] = 800
_MEDIUM_CLOSEUP_MAX_CAMERA_SCALE: Final[float] = 1.09


def _snap_split_windows_to_seams(
    split_windows: Sequence[tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]]],
    seam_cuts_ms: Sequence[int],
    duration_ms: int,
    *,
    snap_ms: int = _SPLIT_SEAM_SNAP_MS,
    min_window_ms: int = _MIN_SPLIT_WINDOW_MS,
) -> tuple[tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]], ...]:
    """Snap split-screen boundaries inward onto CFR-exact visual cuts within ``snap_ms`` (D-415).

    Only shrinks inward (``new_s >= old_s``, ``new_e <= old_e``) so split-screen never turns on
    early over a preceding solo closeup or lingers past a cut onto a following solo shot.
    """
    if not split_windows or duration_ms <= 0:
        return ()
    seams = sorted({int(t) for t in seam_cuts_ms if 0 < int(t) < duration_ms})
    out: list[tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]]] = []
    prev_end = 0
    for raw_s, raw_e, top_crop, bot_crop in split_windows:
        s = max(0, min(duration_ms, int(raw_s)))
        e = max(0, min(duration_ms, int(raw_e)))
        if e <= s:
            continue
        if seams:
            if 0 < s < duration_ms:
                near_s = next((c for c in seams if s <= c <= s + snap_ms), None)
                if near_s is not None:
                    s = near_s
            if 0 < e < duration_ms:
                near_e = next((c for c in reversed(seams) if e - snap_ms <= c <= e), None)
                if near_e is not None:
                    e = near_e
        s = max(prev_end, s)
        if e - s < min_window_ms:
            continue
        out.append((s, e, top_crop, bot_crop))
        prev_end = e
    return tuple(out)


def _align_broll_windows_to_cuts(
    broll_items: Sequence[BRollItem],
    visual_cuts_ms: Sequence[int],
    duration_ms: int,
    *,
    snap_ms: int = 550,
    trailing_guard_ms: int = 850,
    min_duration_ms: int = 1_000,
    same_angle_seams_ms: Sequence[int] = (),
) -> tuple[BRollItem, ...]:
    """Snap B-roll entry/exit onto nearby visual cuts with crisp hard-cut edges (D-418).

    Prevents a B-roll cross-fade from straddling a camera or split-screen cut within
    ``snap_ms`` (which creates ghosting frames and triggers ``double_cuts <= 350 ms``)
    and keeps B-roll exits clear of the ``0.80 s`` trailing-cut grill window.
    Preserves opaque fullscreen J-cut bridges whose edges already sit >= 400 ms clear on
    both sides of an interior same-angle seam.
    """
    if not broll_items or duration_ms <= min_duration_ms:
        return tuple(broll_items)
    cuts = sorted({int(c) for c in visual_cuts_ms if 0 < int(c) < duration_ms})
    same_seams = frozenset(int(c) for c in same_angle_seams_ms if 0 < int(c) < duration_ms)
    max_end = max(0, duration_ms - trailing_guard_ms)
    out: list[BRollItem] = []
    for item in broll_items:
        s = max(0, min(max_end, int(item.start_ms)))
        e = max(s, min(max_end, int(item.start_ms + item.duration_ms)))
        hard_in = bool(item.hard_cut_in)
        hard_out = bool(item.hard_cut_out)
        item_cuts = (
            [
                c
                for c in cuts
                if not (
                    item.position == "fullscreen" and c in same_seams and s + 400 <= c <= e - 400
                )
            ]
            if same_seams
            else cuts
        )
        if item_cuts:
            near_s = min(item_cuts, key=lambda c: abs(c - s))
            if abs(near_s - s) <= snap_ms:
                s = near_s
                hard_in = True
            near_e = min(item_cuts, key=lambda c: abs(c - e))
            if abs(near_e - e) <= snap_ms and near_e <= max_end:
                e = near_e
                hard_out = True
            # Ensure no second cut remains inside (s, s + 450 ms] or [e - 450 ms, e).
            inner_s = next((c for c in item_cuts if s < c <= s + 450), None)
            if inner_s is not None and (e - inner_s) >= min_duration_ms:
                s = inner_s
                hard_in = True
            inner_e = next((c for c in reversed(item_cuts) if e - 450 <= c < e), None)
            if inner_e is not None and (inner_e - s) >= min_duration_ms:
                e = inner_e
                hard_out = True
        if e - s < min_duration_ms:
            continue
        out.append(
            replace(
                item,
                start_ms=s,
                duration_ms=e - s,
                hard_cut_in=hard_in,
                hard_cut_out=hard_out,
            )
        )
    return tuple(out)


def _cfr_assembly_seam_cuts_ms(
    assembly_spans: Sequence[AssemblySpan] | None,
    fps: float,
    duration_ms: int,
    *,
    measured_cfr_cuts_ms: Sequence[int] = (),
) -> tuple[int, ...]:
    """Return CFR-quantized internal splice timestamps matching ``[v_concat]fps=fps``.

    When FFmpeg ``detect_exact_assembled_cuts_ms`` already measured a real ``[v_cfr]`` cut
    within ``<= 250 ms`` of a span sum (accounting for source VFR/keyframe PTS drift, D-415 R5),
    prefer the measured CFR timestamp so synthetic span sums never emit duplicate drifted cuts.
    """
    if not assembly_spans or len(assembly_spans) <= 1 or duration_ms <= 0:
        return ()
    fps_q = max(1.0, float(fps))
    measured = tuple(sorted({int(c) for c in measured_cfr_cuts_ms if 0 < int(c) < duration_ms}))
    acc_cfr_s = 0.0
    seams: list[int] = []
    for sp in assembly_spans[:-1]:
        acc_cfr_s += round((sp.duration_ms / 1000.0) * fps_q) / fps_q
        cfr_ms = int(round(acc_cfr_s * 1000.0))
        if measured:
            near_m = min(measured, key=lambda c: abs(c - cfr_ms))
            if abs(near_m - cfr_ms) <= 250:
                cfr_ms = near_m
        if 0 < cfr_ms < duration_ms:
            seams.append(cfr_ms)
    return tuple(sorted(set(seams)))


def _snap_virtual_camera_crops_to_perceptual_anchors(
    planned_crops: Sequence[LockedCropWindow],
    *,
    duration_ms: int,
    hard_visual_cuts_ms: Sequence[int],
    blink_windows_ms: Sequence[tuple[int, int]],
    saccade_peaks_ms: Sequence[int],
    guard_ms: int = 420,
) -> tuple[LockedCropWindow, ...]:
    """Snap ONLY virtual camera crop cuts onto blink/saccade anchors (never native cuts/seams)."""
    if len(planned_crops) <= 1 or (not blink_windows_ms and not saccade_peaks_ms):
        return tuple(planned_crops)
    from hawedit.editorial_camera import snap_cuts_to_perceptual_anchors

    hard_cuts = tuple(int(c) for c in hard_visual_cuts_ms if 0 < int(c) < duration_ms)
    interior_cuts = [
        c.start_ms
        for c in planned_crops[1:]
        if 0 < c.start_ms < duration_ms
        and not any(abs(c.start_ms - hc) <= guard_ms for hc in hard_cuts)
    ]
    if not interior_cuts:
        return tuple(planned_crops)
    snapped_pts = snap_cuts_to_perceptual_anchors(
        interior_cuts,
        blink_windows_ms=blink_windows_ms,
        saccade_peaks_ms=saccade_peaks_ms,
        duration_ms=duration_ms,
    )
    shift_map = {
        orig: snp
        for orig, snp in zip(interior_cuts, snapped_pts, strict=True)
        if orig != snp and not any(abs(snp - hc) <= guard_ms for hc in hard_cuts)
    }
    if not shift_map:
        return tuple(planned_crops)
    mut_crops = list(planned_crops)
    for ci in range(1, len(mut_crops)):
        new_t = shift_map.get(mut_crops[ci].start_ms)
        if new_t is not None and mut_crops[ci - 1].start_ms < new_t < mut_crops[ci].end_ms:
            mut_crops[ci - 1] = replace(mut_crops[ci - 1], end_ms=new_t)
            mut_crops[ci] = replace(mut_crops[ci], start_ms=new_t)
    return tuple(mut_crops)


def _align_virtual_cuts_off_double_cut_zone(
    planned_crops: Sequence[LockedCropWindow],
    *,
    duration_ms: int,
    hard_visual_cuts_ms: Sequence[int],
    min_gap_ms: int = 420,
    exact_tol_ms: int = 40,
) -> tuple[LockedCropWindow, ...]:
    """Snap any virtual crop cut inside Grill's <=min_gap_ms double-cut zone onto the hard cut."""
    if len(planned_crops) <= 1 or not hard_visual_cuts_ms:
        return tuple(planned_crops)
    hard_cuts = tuple(sorted({int(c) for c in hard_visual_cuts_ms if 0 < int(c) < duration_ms}))
    if not hard_cuts:
        return tuple(planned_crops)
    mut_crops = list(planned_crops)
    for ci in range(1, len(mut_crops)):
        t = mut_crops[ci].start_ms
        nearest_hc = min(hard_cuts, key=lambda hc: abs(t - hc))
        dist = abs(t - nearest_hc)
        if (
            exact_tol_ms < dist <= min_gap_ms
            and mut_crops[ci - 1].start_ms < nearest_hc < mut_crops[ci].end_ms
        ):
            mut_crops[ci - 1] = replace(mut_crops[ci - 1], end_ms=nearest_hc)
            mut_crops[ci] = replace(mut_crops[ci], start_ms=nearest_hc)
    return tuple(mut_crops)


def _select_same_angle_seams_ms(
    semantic_cut_times_ms: Sequence[tuple[int, int]],
    *,
    cfr_seam_cuts_ms: Sequence[int],
    true_angle_cuts_ms: Sequence[int],
    duration_ms: int,
    split_windows_ms: Sequence[tuple[int, int]] = (),
    min_spacing_ms: int = 3_000,
    max_seams: int = 6,
) -> tuple[int, ...]:
    """Pick CFR-exact same-angle jump cuts eligible for DP listener bridges or virtual B-cam."""
    if not semantic_cut_times_ms or duration_ms < 3_000:
        return ()
    candidates: list[tuple[int, int]] = []
    for raw_t, raw_rem in semantic_cut_times_ms:
        rem = abs(int(raw_rem))
        if rem < 250:
            continue
        t_ms = int(raw_t)
        if cfr_seam_cuts_ms:
            near_cfr = min(cfr_seam_cuts_ms, key=lambda c: abs(c - t_ms))
            if abs(near_cfr - t_ms) <= 200:
                t_ms = near_cfr
        if not (1_500 <= t_ms <= duration_ms - 1_500):
            continue
        if any(abs(t_ms - ac) <= 350 for ac in true_angle_cuts_ms):
            continue
        if any(
            sw_s - 1_500 <= t_ms <= sw_e + 1_500 for sw_s, sw_e in split_windows_ms if sw_e > sw_s
        ):
            continue
        candidates.append((t_ms, rem))

    picked: list[int] = []
    for t_ms, _rem in sorted(candidates, key=lambda pair: (-pair[1], pair[0])):
        if len(picked) >= max_seams:
            break
        if any(abs(t_ms - prev) < min_spacing_ms for prev in picked):
            continue
        picked.append(t_ms)
    return tuple(sorted(picked))


def _extract_camera_plan_scale_moves(
    camera_plan_res: Any,
    locked_crops: Sequence[LockedCropWindow],
    *,
    source_height: int,
    duration_ms: int,
    style: ClientStylePreset,
) -> tuple[CameraMove, ...]:
    """Convert virtual B-cam ``closeup`` scale shots into native cut-to-cut ``punch_cut`` moves.

    Strictly fires ONLY when ``shot.scale == "closeup"`` on a source shot whose measured face
    height is ``medium``/``wide`` (``0 < face_share < 0.22``), so real studio closeups stay 1.00x.
    """
    if (
        camera_plan_res is None
        or not style.allow_camera_moves
        or source_height <= 0
        or duration_ms <= 0
        or not locked_crops
    ):
        return ()
    target_scale = round(min(1.15, CAMERA_MAX_SCALE, float(style.max_camera_scale)), 4)
    if target_scale <= CAMERA_MIN_SCALE + 1e-4:
        return ()
    moves: list[CameraMove] = []
    for shot in getattr(camera_plan_res, "shots", ()):
        if getattr(shot, "scale", None) != "closeup":
            continue
        s_ms = int(getattr(shot, "start_ms", 0))
        e_ms = min(duration_ms, int(getattr(shot, "end_ms", 0)))
        if s_ms <= 0 or e_ms - s_ms < 1_000:
            continue
        mid = (s_ms + e_ms) // 2
        cov = next((c for c in locked_crops if c.start_ms <= mid < c.end_ms), None)
        if cov is None or cov.face_height_px <= 0:
            continue
        face_share = cov.face_height_px / float(source_height)
        if face_share >= 0.22:
            continue
        moves.append(
            CameraMove(
                start_ms=s_ms,
                end_ms=e_ms,
                kind="punch_cut",
                scale_start=target_scale,
                scale_end=target_scale,
                reason=f"virtual B-cam closeup ({getattr(shot, 'camera_id', 'vcam')})",
            )
        )
    return tuple(moves)


def _snap_camera_moves_for_cuts(
    moves: Sequence[CameraMove],
    shot_cuts_ms: Sequence[int],
    jump_cuts_ms: Sequence[int],
    duration_ms: int,
    *,
    forbidden_windows_ms: Sequence[tuple[int, int]] = (),
    require_cut_aligned_exit: bool = False,
) -> tuple[CameraMove, ...]:
    """Snap moves to cuts while preserving 6..12 s seam-aligned cut-to-end virtual B-cam holds."""
    snapped = list(
        snap_camera_moves_to_cuts(
            moves,
            shot_cuts_ms,
            jump_cuts_ms,
            duration_ms,
            forbidden_windows_ms=forbidden_windows_ms,
            require_cut_aligned_exit=require_cut_aligned_exit,
        )
    )
    if not require_cut_aligned_exit or not shot_cuts_ms:
        return tuple(snapped)
    ordered_cuts = sorted({int(c) for c in shot_cuts_ms if 0 < int(c) < duration_ms})
    if not ordered_cuts:
        return tuple(snapped)
    max_moves = max_camera_moves_for_duration(duration_ms)
    for move in moves:
        if len(snapped) >= max_moves or move.kind != "punch_cut":
            continue
        near_s = min(ordered_cuts, key=lambda c: abs(c - move.start_ms))
        if abs(near_s - move.start_ms) > 200:
            continue
        if any(ex.start_ms == near_s for ex in snapped):
            continue
        next_cut = next((c for c in ordered_cuts if c >= near_s + 1_200), duration_ms)
        if not (1_200 <= next_cut - near_s <= 12_000):
            continue
        if any(fs < next_cut and fe > near_s for fs, fe in forbidden_windows_ms if fe > fs):
            continue
        if any(not (next_cut <= ex.start_ms or near_s >= ex.end_ms) for ex in snapped):
            continue
        held_scale = float(move.scale_end)
        snapped.append(
            CameraMove(
                start_ms=near_s,
                end_ms=next_cut,
                kind="punch_cut",
                scale_start=held_scale,
                scale_end=held_scale,
                reason=move.reason,
            )
        )
    snapped.sort(key=lambda m: (m.start_ms, m.end_ms))
    return tuple(snapped)


def _merge_virtual_punch_moves(
    base_moves: Sequence[CameraMove],
    candidate_moves: Sequence[CameraMove],
    *,
    duration_ms: int,
    cfr_cuts_ms: Sequence[int],
    forbidden_windows_ms: Sequence[tuple[int, int]],
    medium_closeup_windows_ms: Sequence[tuple[int, int]],
    style: ClientStylePreset,
) -> tuple[CameraMove, ...]:
    """Merge non-overlapping virtual B-cam & cut-cover punch moves under all cinema guards."""
    if not candidate_moves or not style.allow_camera_moves or duration_ms <= 0:
        return tuple(base_moves)
    max_moves = max_camera_moves_for_duration(duration_ms)
    merged: list[CameraMove] = list(base_moves)
    for cand in candidate_moves:
        if len(merged) >= max_moves:
            break
        styled = _enforce_style_camera_restraint((cand,), style)
        if not styled:
            continue
        snapped = _snap_camera_moves_for_cuts(
            styled,
            cfr_cuts_ms,
            (),
            duration_ms,
            forbidden_windows_ms=forbidden_windows_ms,
            require_cut_aligned_exit=True,
        )
        if not snapped:
            continue
        clamped = _clamp_medium_closeup_camera_moves(snapped, medium_closeup_windows_ms)
        if not clamped:
            continue
        mv = clamped[0]
        # Avoid overlapping existing moves AND avoid gluing two punch_cuts back-to-back at the
        # same boundary (releasing 1.15x -> 1.00x at the next seam already masks that seam).
        if any(
            not (mv.end_ms <= ex.start_ms or mv.start_ms >= ex.end_ms)
            or (mv.kind == "punch_cut" and ex.kind == "punch_cut" and ex.end_ms == mv.start_ms)
            or (mv.kind == "punch_cut" and ex.kind == "punch_cut" and mv.end_ms == ex.start_ms)
            for ex in merged
        ):
            continue
        merged.append(mv)
    merged.sort(key=lambda m: (m.start_ms, m.end_ms))
    return tuple(merged)


def _clamp_medium_closeup_camera_moves(
    moves: Sequence[CameraMove],
    medium_closeup_windows_ms: Sequence[tuple[int, int]],
    *,
    max_scale: float = _MEDIUM_CLOSEUP_MAX_CAMERA_SCALE,
) -> tuple[CameraMove, ...]:
    """Clamp camera move scale <= ``max_scale`` on medium-closeups (0.22 <= face_share < 0.34)."""
    if not moves or not medium_closeup_windows_ms:
        return tuple(moves)
    out: list[CameraMove] = []
    for move in moves:
        overlaps_mc = any(
            ms_s < move.end_ms and ms_e > move.start_ms
            for ms_s, ms_e in medium_closeup_windows_ms
            if ms_e > ms_s
        )
        if not overlaps_mc:
            out.append(move)
            continue
        s0 = max(CAMERA_MIN_SCALE, min(max_scale, float(move.scale_start)))
        s1 = max(CAMERA_MIN_SCALE, min(max_scale, float(move.scale_end)))
        if s0 <= CAMERA_MIN_SCALE + 1e-4 and s1 <= CAMERA_MIN_SCALE + 1e-4:
            continue
        out.append(
            CameraMove(
                start_ms=move.start_ms,
                end_ms=move.end_ms,
                kind=move.kind,
                scale_start=round(s0, 4),
                scale_end=round(s1, 4),
                reason=move.reason,
            )
        )
    return tuple(out)


_CAPTION_BEAT_WEAK_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "و",
        "لە",
        "بە",
        "بۆ",
        "کە",
        "ئەو",
        "ئەم",
        "ئەوەی",
        "ئەمە",
        "ئەوەیە",
        "زۆر",
        "هەیە",
        "ئەبێ",
        "بووە",
        "دەبێ",
        "ئێستا",
        "چونکە",
        "بۆیە",
        "لەگەڵ",
        "لەسەر",
        "بەڵام",
        "نموونە",
        "ئەگەر",
        "وەکو",
        "دەتوانێ",
        "ئەتوانێ",
        "شناوە",
        "شناوەکەن",
        "توات",
    }
)


def _normalize_and_spread_caption_beats(
    beats: Sequence[CaptionBeat],
    words: Sequence[Word],
) -> tuple[CaptionBeat, ...]:
    """Filter, re-tint, space out, and ensure full-clip coverage for Electric Lime power words."""
    from hawedit.v8.ckb_lexicon import CKB_INSIGHT_ANCHORS

    n = len(words)
    if n == 0:
        return ()
    min_gap = max(8, n // 7)
    chosen: list[CaptionBeat] = []
    used_indices: list[int] = []
    for b in sorted(
        beats,
        key=lambda cb: cb.power_word_index if cb.power_word_index is not None else 999_999,
    ):
        pwi = b.power_word_index
        if pwi is None or not (0 <= pwi < n):
            continue
        tok = words[pwi].w.strip(".,،!؟? ")
        if len(tok) < 4 or tok in _CAPTION_BEAT_WEAK_TOKENS:
            continue
        if any(abs(pwi - prev) < min_gap for prev in used_indices):
            continue
        accent = "#B8FF2E" if b.accent_color.upper() == "#FFFFFF" else b.accent_color
        chosen.append(CaptionBeat(word_indices=(pwi,), power_word_index=pwi, accent_color=accent))
        used_indices.append(pwi)
        if len(chosen) >= 6:
            break

    # Supplement missing mid/late-clip emphasis beats so the back half of a 30-58s reel
    # never runs dead without Electric Lime highlights.
    target_count = min(5, max(2, n // 24))
    has_late_beat = any(idx >= int(n * 0.55) for idx in used_indices)
    if n >= 30 and (len(chosen) < target_count or not has_late_beat):
        scored: list[tuple[int, int]] = []
        for idx, w in enumerate(words):
            if idx < 2 or idx >= n - 1:
                continue
            tok = w.w.strip(".,،!؟? ")
            if len(tok) < 5 or tok in _CAPTION_BEAT_WEAK_TOKENS:
                continue
            score = (10 if tok in CKB_INSIGHT_ANCHORS else 0) + min(len(tok), 12)
            scored.append((score, idx))
        # Prioritize back half first if missing late emphasis, then overall highest salience.
        if not has_late_beat:
            late = [item for item in scored if item[1] >= int(n * 0.55)]
            late.sort(key=lambda it: (-it[0], it[1]))
            for _sc, idx in late:
                if any(abs(idx - prev) < min_gap for prev in used_indices):
                    continue
                chosen.append(
                    CaptionBeat(word_indices=(idx,), power_word_index=idx, accent_color="#B8FF2E")
                )
                used_indices.append(idx)
                break
        scored.sort(key=lambda it: (-it[0], it[1]))
        for _sc, idx in scored:
            if len(chosen) >= target_count:
                break
            if any(abs(idx - prev) < min_gap for prev in used_indices):
                continue
            chosen.append(
                CaptionBeat(word_indices=(idx,), power_word_index=idx, accent_color="#B8FF2E")
            )
            used_indices.append(idx)

    chosen.sort(key=lambda cb: cb.power_word_index if cb.power_word_index is not None else 0)
    return tuple(chosen)


def _median_float(values: Sequence[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


_SEMI_MARKOV_MIN_SLIVER_MS: Final[int] = 300
_SEMI_MARKOV_MIN_AVAILABILITY_MS: Final[int] = 1_000


def _absorb_crop_micro_slivers(
    windows: Sequence[LockedCropWindow],
    *,
    min_sliver_ms: int = _SEMI_MARKOV_MIN_SLIVER_MS,
    protected_boundaries_ms: AbstractSet[int] = frozenset(),
) -> list[LockedCropWindow]:
    """Absorb contiguous < min_sliver_ms micro-slivers into adjacent locked crop windows.

    Preserves >= min_sliver_ms shot boundaries (and any mandatory ``protected_boundaries_ms``)
    while preventing pre/post-splice camera slivers from emitting sub-floor shots.
    """
    items = list(windows)
    while len(items) > 1:
        sliver_idx = -1
        sliver_dur = min_sliver_ms
        for idx, win in enumerate(items):
            dur = win.end_ms - win.start_ms
            if dur >= sliver_dur:
                continue
            cand_left = (
                idx > 0
                and items[idx - 1].end_ms == win.start_ms
                and win.start_ms not in protected_boundaries_ms
            )
            cand_right = (
                idx + 1 < len(items)
                and win.end_ms == items[idx + 1].start_ms
                and win.end_ms not in protected_boundaries_ms
            )
            if not cand_left and not cand_right:
                continue
            sliver_dur = dur
            sliver_idx = idx
        if sliver_idx < 0:
            break
        sliver = items[sliver_idx]
        can_left = (
            sliver_idx > 0
            and items[sliver_idx - 1].end_ms == sliver.start_ms
            and sliver.start_ms not in protected_boundaries_ms
        )
        can_right = (
            sliver_idx + 1 < len(items)
            and sliver.end_ms == items[sliver_idx + 1].start_ms
            and sliver.end_ms not in protected_boundaries_ms
        )
        if can_left and can_right:
            left = items[sliver_idx - 1]
            right = items[sliver_idx + 1]
            left_same = left.active_track_id == sliver.active_track_id
            right_same = right.active_track_id == sliver.active_track_id
            if right_same and not left_same:
                absorb_left = False
            elif left_same and not right_same:
                absorb_left = True
            else:
                absorb_left = (left.end_ms - left.start_ms) >= (right.end_ms - right.start_ms)
        else:
            absorb_left = can_left

        if absorb_left:
            left = items[sliver_idx - 1]
            items[sliver_idx - 1] = LockedCropWindow(
                start_ms=left.start_ms,
                end_ms=sliver.end_ms,
                focus_x_px=left.focus_x_px,
                face_center_y_px=left.face_center_y_px,
                face_height_px=left.face_height_px,
                active_track_id=left.active_track_id,
            )
        else:
            right = items[sliver_idx + 1]
            items[sliver_idx + 1] = LockedCropWindow(
                start_ms=sliver.start_ms,
                end_ms=right.end_ms,
                focus_x_px=right.focus_x_px,
                face_center_y_px=right.face_center_y_px,
                face_height_px=right.face_height_px,
                active_track_id=right.active_track_id,
            )
        del items[sliver_idx]
    return items


def _merge_short_camera_shots(
    plan: Any,
    *,
    min_shot_ms: int = 1_000,
    protected_windows_ms: Sequence[tuple[int, int]] = (),
    source_shot_cuts_ms: Sequence[int] = (),
) -> Any:
    """Merge opening or interior ``< min_shot_ms`` flash shots into their adjacent neighbor.

    Never merges across a real in-source camera cut (``source_shot_cuts_ms``) so Camera B's crop
    is never pasted onto Camera A's pixels, and never merges mandatory ``protected_windows_ms``.
    """
    if plan.duration_ms < 2 * min_shot_ms or len(plan.shots) < 2:
        return plan
    protected = {(int(s), int(e)) for s, e in protected_windows_ms if int(e) > int(s)}
    src_cuts = tuple(int(c) for c in source_shot_cuts_ms if 0 < int(c) < plan.duration_ms)

    def _is_source_cut(t_ms: int) -> bool:
        return any(abs(t_ms - sc) <= 80 for sc in src_cuts)

    shots = list(plan.shots)
    logs = list(plan.decision_log)
    has_aligned_logs = len(logs) == len(shots)
    changed = False
    while len(shots) >= 2:
        short_idx = next(
            (
                i
                for i, sh in enumerate(shots)
                if sh.duration_ms < min_shot_ms
                and (int(sh.start_ms), int(sh.end_ms)) not in protected
                and not _is_source_cut(int(sh.end_ms) if i == 0 else int(sh.start_ms))
            ),
            None,
        )
        if short_idx is None:
            break
        changed = True
        if short_idx == 0:
            nxt = shots[1]
            merged_rationale = f"merged opening <{min_shot_ms}ms flash into {nxt.camera_id}"
            shots[1] = replace(
                nxt,
                start_ms=0,
                cut_type="initial",
                av_offset_ms=0,
                handle_ms=0,
                rationale=merged_rationale,
            )
            if has_aligned_logs:
                logs[1] = replace(
                    logs[1],
                    start_ms=0,
                    cut_type="initial",
                    av_offset_ms=0,
                    handle_ms=0,
                    rationale=merged_rationale,
                )
            shots.pop(0)
            if has_aligned_logs:
                logs.pop(0)
        else:
            prev = shots[short_idx - 1]
            cur = shots[short_idx]
            shots[short_idx - 1] = replace(
                prev,
                end_ms=cur.end_ms,
                reaction_captured=prev.reaction_captured or cur.reaction_captured,
            )
            if has_aligned_logs:
                logs[short_idx - 1] = replace(logs[short_idx - 1], end_ms=cur.end_ms)
            shots.pop(short_idx)
            if has_aligned_logs:
                logs.pop(short_idx)
    if not changed:
        return plan
    reindexed_shots = tuple(replace(sh, shot_index=idx) for idx, sh in enumerate(shots))
    reindexed_logs = (
        tuple(replace(lg, shot_index=idx) for idx, lg in enumerate(logs))
        if has_aligned_logs
        else plan.decision_log
    )
    return replace(
        plan,
        shots=reindexed_shots,
        decision_log=reindexed_logs,
        l_cut_count=sum(1 for sh in reindexed_shots if sh.cut_type == "l_cut"),
        j_cut_count=sum(1 for sh in reindexed_shots if sh.cut_type == "j_cut"),
    )


def _plan_semi_markov_camera_for_clip(
    *,
    duration_ms: int,
    locked_crops: Sequence[LockedCropWindow],
    detections: Sequence[FaceDetectionFrame] = (),
    scores: Sequence[ActiveSpeakerScore] = (),
    saliency_reactions: Sequence[Any] = (),
    explicit_reactions: Sequence[Any] = (),
    editorial_beats: Sequence[Any] = (),
    source_width: int = 1920,
    source_height: int = 1080,
    proxy_width: int | None = None,
    proxy_height: int | None = None,
    split_windows_ms: Sequence[tuple[int, int]] = (),
    same_angle_seams_ms: Sequence[int] = (),
    source_shot_cuts_ms: Sequence[int] = (),
) -> tuple[Any, tuple[LockedCropWindow, ...]]:
    """Run opt-in Semi-Markov DP virtual camera planning over measured V8 ASD/reaction evidence."""
    from hawedit.editorial_camera import (
        CameraScale,
        CameraSourceOption,
        ContemporaneousReaction,
        EditorialBeatMarker,
        EditorialCameraError,
        EyelineDir,
        SpeakerTurnSpan,
        plan_camera_semi_markov,
    )

    if duration_ms <= 0:
        raise V8CompileError(
            f"Semi-Markov camera planning requires duration_ms > 0, got {duration_ms}"
        )

    clamped: list[LockedCropWindow] = []
    for crop in sorted(locked_crops, key=lambda c: (c.start_ms, c.end_ms)):
        s = max(clamped[-1].end_ms if clamped else 0, max(0, crop.start_ms))
        e = min(duration_ms, crop.end_ms)
        if e > s:
            clamped.append(
                LockedCropWindow(
                    start_ms=s,
                    end_ms=e,
                    focus_x_px=crop.focus_x_px,
                    face_center_y_px=crop.face_center_y_px,
                    face_height_px=crop.face_height_px,
                    active_track_id=crop.active_track_id,
                )
            )

    split_bounds = frozenset(
        pt
        for s_ms, e_ms in split_windows_ms
        if int(e_ms) > int(s_ms)
        for pt in (int(s_ms), int(e_ms))
        if 0 < pt < duration_ms
    )
    eff_sliver_floor = (
        _SEMI_MARKOV_MIN_AVAILABILITY_MS if duration_ms >= 2_000 else _SEMI_MARKOV_MIN_SLIVER_MS
    )
    clamped = _absorb_crop_micro_slivers(
        clamped,
        min_sliver_ms=eff_sliver_floor,
        protected_boundaries_ms=split_bounds,
    )

    pw = float(proxy_width if proxy_width and proxy_width > 0 else source_width)
    ph = float(proxy_height if proxy_height and proxy_height > 0 else source_height)
    sx = float(source_width) / pw
    sy = float(source_height) / ph

    # Measure per-segment & fallback per-track framing geometry so a track that moves across a
    # shot cut (or multiple active_track_id=None crops) never overwrites earlier shot geometry.
    fallback_track_geom: dict[str, tuple[int, int, int, int | None]] = {}
    seg_track_geom: dict[tuple[int, int, str], tuple[int, int, int, int | None]] = {}
    dets_by_tid: dict[int, list[FaceDetectionFrame]] = {}
    for det in detections:
        dets_by_tid.setdefault(det.track_id, []).append(det)
    for tid, tdets in dets_by_tid.items():
        fx = max(0, min(source_width - 1, int(round(_median_float([d.cx for d in tdets]) * sx))))
        cy = max(0, min(source_height - 1, int(round(_median_float([d.cy for d in tdets]) * sy))))
        fh = max(1, min(source_height, int(round(_median_float([d.h for d in tdets]) * sy))))
        fallback_track_geom[f"track_{tid}"] = (fx, cy, fh, tid)
    for crop in clamped:
        tkey = (
            f"track_{crop.active_track_id}" if crop.active_track_id is not None else "track_center"
        )
        geom = (
            crop.focus_x_px,
            crop.face_center_y_px,
            crop.face_height_px,
            crop.active_track_id,
        )
        seg_track_geom[(crop.start_ms, crop.end_ms, tkey)] = geom
        fallback_track_geom.setdefault(tkey, geom)

    def _geom_scale_eyeline(fx: int, fh: int) -> tuple[CameraScale, EyelineDir]:
        share = fh / float(max(1, source_height))
        scale: CameraScale = "closeup" if share >= 0.22 else ("medium" if share >= 0.12 else "wide")
        cx_norm = fx / float(max(1, source_width))
        eyeline: EyelineDir = (
            "right" if cx_norm < 0.42 else ("left" if cx_norm > 0.58 else "center")
        )
        return scale, eyeline

    speaker_turns: list[SpeakerTurnSpan] = []
    for crop in clamped:
        tkey = (
            f"track_{crop.active_track_id}" if crop.active_track_id is not None else "track_center"
        )
        if (
            speaker_turns
            and speaker_turns[-1].speaker_track_id == tkey
            and speaker_turns[-1].end_ms == crop.start_ms
        ):
            prev_t = speaker_turns[-1]
            speaker_turns[-1] = SpeakerTurnSpan(
                start_ms=prev_t.start_ms,
                end_ms=crop.end_ms,
                speaker_track_id=tkey,
            )
        else:
            speaker_turns.append(
                SpeakerTurnSpan(start_ms=crop.start_ms, end_ms=crop.end_ms, speaker_track_id=tkey)
            )

    valid_seams = tuple(
        sorted(
            {
                int(s)
                for s in same_angle_seams_ms
                if 1_500 <= int(s) <= duration_ms - 1_500
                and not any(
                    sw_s - 1_500 <= int(s) <= sw_e + 1_500
                    for sw_s, sw_e in split_windows_ms
                    if sw_e > sw_s
                )
            }
        )
    )

    primary_tid = clamped[0].active_track_id if clamped else None
    reaction_track_keys = {
        *(rx.listener_track_id for rx in explicit_reactions),
        *(f"track_{rx.track_id}" for rx in saliency_reactions),
    }
    camera_options: list[CameraSourceOption] = []
    for crop in clamped:
        seg_s, seg_e = crop.start_ms, crop.end_ms
        seg_seams = tuple(s for s in valid_seams if seg_s + 1_200 <= s <= seg_e - 1_200)
        seg_has_seam = bool(seg_seams)
        seg_in_split = any(
            sw_s < seg_e and sw_e > seg_s for sw_s, sw_e in split_windows_ms if sw_e > sw_s
        )
        seg_tids: list[int | None] = [crop.active_track_id]
        seg_all_dets = [d for d in detections if seg_s <= d.at_ms < seg_e]
        seg_by_time: dict[int, set[int]] = {}
        for d in seg_all_dets:
            seg_by_time.setdefault(d.at_ms, set()).add(d.track_id)
            if d.track_id not in seg_tids:
                seg_tids.append(d.track_id)
        spk_fx, _spk_cy, spk_fh, _ = seg_track_geom[
            (
                seg_s,
                seg_e,
                f"track_{crop.active_track_id}"
                if crop.active_track_id is not None
                else "track_center",
            )
        ]
        _spk_scale, spk_eyeline = _geom_scale_eyeline(spk_fx, spk_fh)
        min_coexist = max(3, math.ceil(len(seg_by_time) * 0.60)) if seg_by_time else 3

        for seg_tid in seg_tids:
            tkey = f"track_{seg_tid}" if seg_tid is not None else "track_center"
            seg_key = (seg_s, seg_e, tkey)
            if seg_key not in seg_track_geom:
                seg_dets = [
                    d for d in seg_all_dets if seg_tid is not None and d.track_id == seg_tid
                ]
                if seg_dets:
                    fx = max(
                        0,
                        min(
                            source_width - 1,
                            int(round(_median_float([d.cx for d in seg_dets]) * sx)),
                        ),
                    )
                    cy = max(
                        0,
                        min(
                            source_height - 1,
                            int(round(_median_float([d.cy for d in seg_dets]) * sy)),
                        ),
                    )
                    fh = max(
                        1,
                        min(source_height, int(round(_median_float([d.h for d in seg_dets]) * sy))),
                    )
                    seg_track_geom[seg_key] = (fx, cy, fh, seg_tid)
                else:
                    seg_track_geom[seg_key] = fallback_track_geom.get(
                        tkey,
                        (crop.focus_x_px, crop.face_center_y_px, crop.face_height_px, seg_tid),
                    )
            fx, _cy, fh, _ = seg_track_geom[seg_key]
            scale, eyeline = _geom_scale_eyeline(fx, fh)
            # On seam-bridged segments, only verified co-seated podcast partners (coexisting >= 60%
            # of frames, >= 22% W apart, >= 55% speaker face height, >= 8% frame height) qualify as
            # cutaway cameras; unverified background/poster faces with no explicit reaction are
            # skipped so max_hold_ms never forces a cut onto them (otherwise demoted to "center").
            if (
                seg_has_seam
                and seg_tid is not None
                and crop.active_track_id is not None
                and seg_tid != crop.active_track_id
            ):
                coexist_cnt = sum(
                    1
                    for tids in seg_by_time.values()
                    if crop.active_track_id in tids and seg_tid in tids
                )
                is_verified_partner = (
                    coexist_cnt >= min_coexist
                    and abs(fx - spk_fx) >= int(round(source_width * 0.22))
                    and fh >= max(int(round(source_height * 0.08)), int(round(spk_fh * 0.55)))
                )
                if not is_verified_partner:
                    if tkey not in reaction_track_keys:
                        continue
                    eyeline = "center"
            seg_scores = [
                float(sc.score)
                for sc in scores
                if seg_tid is not None and sc.track_id == seg_tid and seg_s <= sc.at_ms < seg_e
            ]
            if seg_scores:
                vis_score = max(0.15, min(1.0, sum(seg_scores) / len(seg_scores)))
            else:
                vis_score = 0.90 if seg_tid == crop.active_track_id else 0.45
            det_count = sum(
                1 for d in seg_all_dets if seg_tid is not None and d.track_id == seg_tid
            )
            id_conf = 0.90 if det_count >= 2 else (0.78 if det_count == 1 else 0.85)
            # Key camera_id by framing signature so a genuine angle/scale change on the same
            # track_id transitions cleanly instead of creating an infeasible signature break.
            # Bind studio seat side ("seat_right"/"seat_left") as speaker_id so same-speaker
            # multi-cam scale cuts do not trigger false-positive 180-degree eyeline violations.
            seat_speaker_id = (
                f"seat_{eyeline}"
                if (seg_tid is not None and eyeline in ("left", "right"))
                else None
            )
            camera_options.append(
                CameraSourceOption(
                    camera_id=f"cam_{tkey}_{scale}_{eyeline}",
                    track_id=tkey,
                    scale=scale,
                    start_ms=seg_s,
                    end_ms=seg_e,
                    speaker_visible_score=round(vis_score, 4),
                    face_identity_confidence=id_conf,
                    eyeline_dir=eyeline,
                    is_reverse_angle=(seg_tid is not None and seg_tid != primary_tid),
                    has_simultaneous_pixels=True,
                    speaker_id=seat_speaker_id,
                )
            )
            # Synthesize a paired Virtual B-Cam closeup option on medium/wide speaker shots
            # crossing same-angle jump cuts so the DP toggles 1.00x <-> 1.15x natively (Tier 3).
            if (
                seg_has_seam
                and not seg_in_split
                and seg_tid == crop.active_track_id
                and fh > 0
                and scale in ("wide", "medium")
            ):
                # Never expose a virtual B-cam at t=0 (render.py & scale extractor require
                # at_ms > 0): opening segments start at native 1.00x and punch at first seam.
                vcam_start = seg_seams[0] if seg_s == 0 else seg_s
                camera_options.append(
                    CameraSourceOption(
                        camera_id=f"vcam_{tkey}_closeup_{eyeline}",
                        track_id=tkey,
                        scale="closeup",
                        start_ms=vcam_start,
                        end_ms=seg_e,
                        speaker_visible_score=max(0.15, round(vis_score * 0.94, 4)),
                        face_identity_confidence=id_conf,
                        eyeline_dir=eyeline,
                        is_reverse_angle=(seg_tid is not None and seg_tid != primary_tid),
                        has_simultaneous_pixels=True,
                        speaker_id=seat_speaker_id,
                    )
                )

    def _merged_track_coverage(listener_tid: str) -> list[tuple[int, int]]:
        raw_spans = sorted(
            (max(0, opt.start_ms), min(duration_ms, opt.end_ms))
            for opt in camera_options
            if opt.has_simultaneous_pixels and opt.shows_track(listener_tid)
        )
        merged_cov: list[tuple[int, int]] = []
        for s_cov, e_cov in raw_spans:
            if e_cov <= s_cov:
                continue
            if merged_cov and s_cov <= merged_cov[-1][1]:
                merged_cov[-1] = (merged_cov[-1][0], max(merged_cov[-1][1], e_cov))
            else:
                merged_cov.append((s_cov, e_cov))
        return merged_cov

    # Pass explicit_reactions unmodified so invalid/non-contemporaneous reactions always fail-stop.
    reactions: list[ContemporaneousReaction] = list(explicit_reactions)
    for sr in saliency_reactions:
        raw_s = int(sr.start_ms)
        raw_e = int(sr.end_ms)
        raw_src_s = int(getattr(sr, "source_start_ms", raw_s))
        raw_src_e = int(getattr(sr, "source_end_ms", raw_e))
        listener_tid = f"track_{sr.track_id}"
        energy = max(0.0, min(1.0, float(sr.peak_energy)))
        kind = str(sr.kind)
        if raw_src_s != raw_s or raw_src_e != raw_e:
            reactions.append(
                ContemporaneousReaction(
                    start_ms=raw_s,
                    end_ms=raw_e,
                    source_start_ms=raw_src_s,
                    source_end_ms=raw_src_e,
                    listener_track_id=listener_tid,
                    energy=energy,
                    kind=kind,
                )
            )
            continue
        # Clamp/intersect YuNet landmark reaction tails (peak_ms + 300 ms) to [0, duration_ms]
        # and verified simultaneous camera coverage without fabricating off-screen pixels.
        clamped_s = max(0, raw_s)
        clamped_e = min(duration_ms, raw_e)
        if clamped_e <= clamped_s:
            continue
        for cov_s, cov_e in _merged_track_coverage(listener_tid):
            inter_s = max(clamped_s, cov_s)
            inter_e = min(clamped_e, cov_e)
            if inter_e > inter_s:
                reactions.append(
                    ContemporaneousReaction(
                        start_ms=inter_s,
                        end_ms=inter_e,
                        source_start_ms=inter_s,
                        source_end_ms=inter_e,
                        listener_track_id=listener_tid,
                        energy=energy,
                        kind=kind,
                    )
                )

    # Keep global min_hold_ms anchored at 1500 ms (never collapse globally to a micro-sliver);
    # forced short availability windows >= 300 ms are handled directly by the DP itself.
    eff_min_hold = min(1_500, duration_ms)
    eff_max_hold = max(6_000, duration_ms)
    beat_markers: list[EditorialBeatMarker] = []
    for raw_beat in editorial_beats:
        if isinstance(raw_beat, EditorialBeatMarker):
            if 0 <= raw_beat.at_ms <= duration_ms:
                beat_markers.append(raw_beat)
        elif isinstance(raw_beat, tuple) and len(raw_beat) == 2:
            b_ms, b_role = raw_beat
            if isinstance(b_ms, int) and not isinstance(b_ms, bool) and 0 <= b_ms <= duration_ms:
                beat_markers.append(EditorialBeatMarker(at_ms=b_ms, role=str(b_role)))
    try:
        plan = plan_camera_semi_markov(
            duration_ms,
            camera_options,
            speaker_turns,
            reactions=reactions,
            beats=tuple(beat_markers),
            min_hold_ms=eff_min_hold,
            max_hold_ms=eff_max_hold,
            same_angle_seams_ms=valid_seams,
        )
    except EditorialCameraError as exc:
        raise V8CompileError(f"Semi-Markov camera planning failed: {exc}") from exc

    plan = _merge_short_camera_shots(
        plan,
        min_shot_ms=1_000,
        protected_windows_ms=split_windows_ms,
        source_shot_cuts_ms=source_shot_cuts_ms,
    )

    planned_crops: list[LockedCropWindow] = []
    for shot_idx, shot in enumerate(plan.shots):
        overlaps = [
            crop for crop in clamped if crop.end_ms > shot.start_ms and crop.start_ms < shot.end_ms
        ]
        shot_windows: list[LockedCropWindow] = []
        if not overlaps:
            fx, cy, fh, raw_tid = fallback_track_geom[shot.track_id]
            shot_windows.append(
                LockedCropWindow(
                    start_ms=shot.start_ms,
                    end_ms=shot.end_ms,
                    focus_x_px=fx,
                    face_center_y_px=cy,
                    face_height_px=fh,
                    active_track_id=raw_tid,
                )
            )
        else:
            for crop in overlaps:
                sub_s = max(shot.start_ms, crop.start_ms)
                sub_e = min(shot.end_ms, crop.end_ms)
                if sub_e <= sub_s:
                    continue
                fx, cy, fh, raw_tid = seg_track_geom.get(
                    (crop.start_ms, crop.end_ms, shot.track_id),
                    fallback_track_geom[shot.track_id],
                )
                shot_windows.append(
                    LockedCropWindow(
                        start_ms=sub_s,
                        end_ms=sub_e,
                        focus_x_px=fx,
                        face_center_y_px=cy,
                        face_height_px=fh,
                        active_track_id=raw_tid,
                    )
                )
        # Absorb intra-shot J/L-cut handle overhangs (up to handle_ms) into the shot's dominant
        # framing so back-projection never introduces a mid-shot crop jump at the speech boundary.
        lead_handle_ms = shot.handle_ms if shot.cut_type == "j_cut" else 0
        trail_handle_ms = (
            plan.shots[shot_idx + 1].handle_ms
            if shot_idx + 1 < len(plan.shots) and plan.shots[shot_idx + 1].cut_type == "l_cut"
            else 0
        )
        overhang_floor_ms = max(_SEMI_MARKOV_MIN_SLIVER_MS, lead_handle_ms + 1, trail_handle_ms + 1)
        for win in _absorb_crop_micro_slivers(shot_windows, min_sliver_ms=overhang_floor_ms):
            if (
                planned_crops
                and planned_crops[-1].end_ms == win.start_ms
                and planned_crops[-1].focus_x_px == win.focus_x_px
                and planned_crops[-1].face_center_y_px == win.face_center_y_px
                and planned_crops[-1].face_height_px == win.face_height_px
                and planned_crops[-1].active_track_id == win.active_track_id
            ):
                prev_crop = planned_crops[-1]
                planned_crops[-1] = LockedCropWindow(
                    start_ms=prev_crop.start_ms,
                    end_ms=win.end_ms,
                    focus_x_px=win.focus_x_px,
                    face_center_y_px=win.face_center_y_px,
                    face_height_px=win.face_height_px,
                    active_track_id=win.active_track_id,
                )
            else:
                planned_crops.append(win)
    return plan, tuple(planned_crops)


def compile_v8_clip(
    *,
    source_mp4: Path,
    clip_id: str,
    clip_in_ms: int,
    clip_out_ms: int,
    words: Sequence[Word],
    out_dir: Path,
    config: V8CompileConfig | None = None,
    director: V8DirectorProtocol | None = None,
    subtitle_renderer: V8SubtitleRendererProtocol | None = None,
    speaker_tracker: V8ActiveSpeakerTrackerProtocol | None = None,
    clip_renderer: V8ClipRendererProtocol | None = None,
    shot_cuts_ms: Sequence[int] = (),
    jump_cuts_ms: Sequence[int] = (),
    source_sentences: Sequence[Sentence] | None = None,
    video_griller: Callable[[Path], VideoGrillReport] | None = None,
    semantic_assembly_spans: Sequence[AssemblySpan] | None = None,
    semantic_words: Sequence[Word] | None = None,
    semantic_cut_times_ms: Sequence[tuple[int, int]] = (),
    semantic_visual_cues: Sequence[VisualCue] = (),
    semantic_word_idx_to_ms: Mapping[int, int] | None = None,
    semantic_hook_title_ckb: str | None = None,
) -> V8CompileResult:
    """Compile one V8/V10.2 clip: Perceive -> Direct -> Validate -> Compile -> Critique."""
    cfg = config if config is not None else V8CompileConfig()
    try:
        validate_media_id(clip_id)
    except ValueError as exc:
        raise V8CompileError(f"Invalid clip_id {clip_id!r}: {exc}") from exc
    if not source_mp4.is_file():
        raise V8CompileError(f"Missing source video: {source_mp4}")
    resolved_confidential_omni_url: str | None = cfg.omni_url
    if cfg.confidential:
        from hawedit.http_transport import validate_local_endpoint_url
        from hawedit.v8.director import (
            DEFAULT_OMNI_URL,
            OMNI_URL_ENV,
            GeminiVideoDirector,
            LocalOmniDirector,
        )

        if director is not None:
            if isinstance(director, GeminiVideoDirector):
                raise V8CompileError(
                    "V8 confidential mode refuses GeminiVideoDirector (non-ZDR Developer API)"
                )
            if isinstance(director, LocalOmniDirector):
                try:
                    validate_local_endpoint_url(
                        director.base_url, label="LocalOmniDirector", require_loopback=True
                    )
                except ValueError as exc:
                    raise V8CompileError(str(exc)) from exc
        if cfg.director_backend == "local-omni" or (
            cfg.omni_url is not None and cfg.omni_url.strip()
        ):
            eff_omni = (
                cfg.omni_url.strip()
                if cfg.omni_url is not None and cfg.omni_url.strip()
                else (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
            )
            try:
                resolved_confidential_omni_url = validate_local_endpoint_url(
                    eff_omni, label="V8CompileConfig.omni_url", require_loopback=True
                )
            except ValueError as exc:
                raise V8CompileError(str(exc)) from exc
    if clip_in_ms < 0 or clip_out_ms <= clip_in_ms:
        raise V8CompileError(f"Invalid clip span [{clip_in_ms}, {clip_out_ms})")
    raw_duration_ms = clip_out_ms - clip_in_ms
    clip_words = tuple(words)
    if not clip_words or (
        not semantic_assembly_spans and any(w.end_ms > raw_duration_ms for w in clip_words)
    ):
        raise V8CompileError(f"words must be non-empty and within [0, {raw_duration_ms}] ms")

    out_dir.mkdir(parents=True, exist_ok=True)
    resolved_out_dir = out_dir.resolve()
    output_mp4 = out_dir / f"{clip_id}.v8.mp4"
    script_path = out_dir / f"{clip_id}.director.json"
    if (
        output_mp4.resolve().parent != resolved_out_dir
        or script_path.resolve().parent != resolved_out_dir
    ):
        raise V8CompileError(f"clip_id {clip_id!r} escapes output directory")

    use_real_media = clip_renderer is None
    if use_real_media and cfg.lut_path is not None:
        assert_asset_provenance(cfg.lut_path)
    if use_real_media and cfg.music_stem_path is not None:
        assert_asset_provenance(cfg.music_stem_path)
    if use_real_media and cfg.music_stem_path is None and cfg.music_stem_dir is not None:
        from hawedit.sound_design import resolve_mood_music_stem

        resolve_mood_music_stem(cfg.music_stem_dir, cfg.music_mood)
    if use_real_media and speaker_tracker is None and cfg.enable_asd:
        resolved_onnx = _resolve_default_asd_onnx(cfg.asd_onnx_path)
        if resolved_onnx is not None:
            try:
                preflight_asd_onnx(resolved_onnx, use_gpu=False)
            except (ActiveSpeakerError, FileNotFoundError, ValueError) as exc:
                raise V8CompileError(f"Active speaker ONNX preflight failed: {exc}") from exc
    resolved_vlm: Literal["cuda-4b", "cactus-mirage", "off"] = "off"
    if use_real_media:
        eff_vlm_req: VlmBackend = (
            cfg.vlm_backend
            if cfg.vlm_backend is not None
            else ("cuda-4b" if cfg.enable_local_vlm else "off")
        )
        if eff_vlm_req == "cuda-4b":
            preflight_local_video_awareness(device="auto")
            resolved_vlm = "cuda-4b"
        elif eff_vlm_req != "off":
            try:
                resolved_vlm = resolve_vlm_backend(eff_vlm_req, device="auto", strict=False)
            except VisualAwareError as exc:
                raise V8CompileError(str(exc)) from exc
        if cfg.enable_mirage_qa:
            from hawedit.v8.cactus_mirage import CactusMirageError, preflight_cactus_mirage

            try:
                preflight_cactus_mirage()
            except CactusMirageError as exc:
                raise V8CompileError(f"Cactus Mirage QA preflight failed: {exc}") from exc
    with (
        tempfile.TemporaryDirectory(prefix=f"hawedit-v8-{clip_id[:16]}-") as work_str,
        ExitStack() as broll_cleanup,
    ):
        work_dir = Path(work_str)
        prepared: _PreparedTimeline | None = None
        if use_real_media:
            sem_jumps = tuple(
                sorted(
                    {
                        *jump_cuts_ms,
                        *(at_ms for at_ms, rem_ms in semantic_cut_times_ms if rem_ms >= 250),
                    }
                )
            )
            prepared = _prepare_real_timeline(
                source_mp4=source_mp4,
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                clip_words=clip_words,
                work_dir=work_dir,
                config=cfg,
                explicit_shot_cuts_ms=shot_cuts_ms,
                explicit_jump_cuts_ms=sem_jumps,
                source_sentences=source_sentences,
                semantic_assembly_spans=semantic_assembly_spans,
                semantic_words=semantic_words,
            )

        effective_duration_ms = (
            prepared.effective_duration_ms if prepared is not None else raw_duration_ms
        )
        effective_words = prepared.effective_words if prepared is not None else clip_words
        effective_shot_cuts = (
            prepared.effective_shot_cuts_ms if prepared is not None else tuple(shot_cuts_ms)
        )
        effective_jump_cuts = (
            prepared.effective_jump_cuts_ms if prepared is not None else tuple(jump_cuts_ms)
        )
        raw_shot_cuts = prepared.raw_shot_cuts_ms if prepared is not None else tuple(shot_cuts_ms)
        effective_fps = (
            prepared.source_fps
            if (prepared is not None and cfg.fps == 25.0 and abs(prepared.source_fps - 25.0) > 0.1)
            else cfg.fps
        )
        active_cfg = replace(cfg, fps=effective_fps) if effective_fps != cfg.fps else cfg
        if resolved_confidential_omni_url != active_cfg.omni_url:
            active_cfg = replace(active_cfg, omni_url=resolved_confidential_omni_url)
        resolved_style = get_client_style_preset(
            active_cfg.style_preset, accent_hex_override=active_cfg.brand_accent_hex
        )
        resolved_lang_code = (
            detect_transcript_language(effective_words)
            if active_cfg.language == "auto"
            else active_cfg.language
        )
        lang_profile = get_language_profile(resolved_lang_code)
        speaker_bio: tuple[str, str | None] | None = (
            (active_cfg.speaker_name_ckb, active_cfg.speaker_role_ckb)
            if active_cfg.speaker_name_ckb
            else None
        )
        end_card: tuple[str, str | None, str | None] | None = (
            (
                active_cfg.end_card_title_ckb,
                active_cfg.end_card_subtitle_ckb,
                active_cfg.end_card_handle,
            )
            if active_cfg.end_card_title_ckb
            else None
        )

        # Lazy effective-timeline WAV & proxy resolvers (C2): whenever non-semantic condense,
        # cold-open, or silence trimming modified the timeline, sample the spliced proxy/WAV
        # rather than the raw unspliced source audio/video.
        effective_wav_cache: Path | None = None

        def _get_effective_wav(*, wav_name: str = "effective_16k.wav") -> Path | None:
            nonlocal effective_wav_cache
            if prepared is None:
                return None
            if effective_wav_cache is not None:
                return effective_wav_cache
            if not semantic_assembly_spans and prepared.director_proxy_mp4 is not None:
                effective_wav_cache = _extract_wav_from_media(
                    prepared.director_proxy_mp4,
                    work_dir / wav_name,
                    ffmpeg=_resolve_ffmpeg(active_cfg.ffmpeg),
                )
            else:
                effective_wav_cache = prepared.clip_wav_path
            return effective_wav_cache

        effective_proxy_mp4: Path | None = (
            prepared.director_proxy_mp4
            if (
                prepared is not None
                and not semantic_assembly_spans
                and prepared.director_proxy_mp4 is not None
            )
            else (prepared.proxy_mp4_path if prepared is not None else None)
        )

        # Wire real default collaborators when caller didn't inject test doubles.
        if director is not None:
            active_dir: V8DirectorProtocol = director
        else:
            try:
                director_audio_wav = (
                    _get_effective_wav()
                    if (prepared is not None and active_cfg.director_backend == "offline")
                    else (prepared.clip_wav_path if prepared is not None else None)
                )
                active_dir = create_director_brain(
                    active_cfg.director_backend,
                    model_id=active_cfg.director_model,
                    base_url=active_cfg.omni_url,
                    modality=active_cfg.local_modality,
                    emit_cuts=not use_real_media,
                    audio_wav=director_audio_wav,
                    ffmpeg=active_cfg.ffmpeg,
                    fast_model=active_cfg.fast_model,
                )
            except (DirectorUnavailable, ValueError) as exc:
                raise V8CompileError(f"Failed to initialize V8 director: {exc}") from exc

        def _effective_local_modality() -> str | None:
            resolved = (
                getattr(active_dir, "last_modality_used", None)
                or getattr(active_dir, "modality", None)
                or active_cfg.local_modality
            )
            return str(resolved) if resolved is not None else None

        # Canonical 1080x1920 overlay coordinates for Skia/HyperFrames so draft 480x854 runs
        # compute identical safe-zone / card / hook placement as 1080p & 4K masters (D-425).
        # Keep subtitle typography & ASS PlayRes authored on the canonical 1080x1920 virtual canvas
        # so libass scales proportionally to 480p drafts and 4K masters without shrinking/clipping.
        sub_canvas_w = 1080
        sub_canvas_h = 1920
        stage_overlay_in_temp = (
            (not active_cfg.keep_overlay)
            if active_cfg._stage_overlay_in_temp is None
            else bool(active_cfg._stage_overlay_in_temp)
        )
        active_sub: V8SubtitleRendererProtocol = (
            subtitle_renderer
            if subtitle_renderer is not None
            else DefaultV8SubtitleRenderer(
                fonts_dir=active_cfg.fonts_dir,
                fps=active_cfg.fps,
                width=sub_canvas_w,
                height=sub_canvas_h,
                ffmpeg=active_cfg.ffmpeg,
                style_preset=resolved_style,
                speaker_bio=speaker_bio,
                end_card=end_card,
                progress_bar=active_cfg.progress_bar,
                show_hook_banner=active_cfg.show_hook_banner,
                show_cards=active_cfg.show_cards,
                platform_profile=active_cfg.platform_profile,
                crop_to_active_band=active_cfg.crop_skia_overlay_band,
                keep_overlay=not stage_overlay_in_temp,
            )
        )
        co_end_ms: int | None = None
        active_assembly_spans = semantic_assembly_spans or (
            prepared.assembly_spans if prepared is not None else None
        )
        if active_assembly_spans:
            co_end = sum(sp.duration_ms for sp in active_assembly_spans if sp.role == "cold_open")
            if co_end > 0:
                co_end_ms = co_end
                if isinstance(active_sub, DefaultV8SubtitleRenderer):
                    active_sub.set_hard_breaks_ms((co_end,))
                    active_sub.set_cold_open_end_ms(co_end)

        active_tracker: V8ActiveSpeakerTrackerProtocol | None = (
            speaker_tracker
            if speaker_tracker is not None
            else (
                DefaultV8ActiveSpeakerTracker(
                    onnx_model_path=active_cfg.asd_onnx_path,
                    ffmpeg=active_cfg.ffmpeg,
                    precomputed_proxy=prepared.proxy_mp4_path if prepared is not None else None,
                    precomputed_wav=prepared.clip_wav_path if prepared is not None else None,
                    source_dims=(
                        (prepared.source_width, prepared.source_height)
                        if prepared is not None
                        else None
                    ),
                    gpu_device_id=(active_cfg.gpu_index if active_cfg.gpu_index is not None else 0),
                )
                if active_cfg.enable_asd and use_real_media
                else None
            )
        )

        active_rnd: V8ClipRendererProtocol = (
            clip_renderer
            if clip_renderer is not None
            else DefaultV8ClipRenderer(
                source_width=prepared.source_width if prepared is not None else 1920,
                source_height=prepared.source_height if prepared is not None else 1080,
                silence_plan=prepared.silence_plan if prepared is not None else None,
                assembly_spans=prepared.assembly_spans if prepared is not None else None,
                work_dir=work_dir,
                gpu_index=active_cfg.gpu_index,
            )
        )

        track_in_ms = 0 if semantic_assembly_spans else clip_in_ms
        track_out_ms = effective_duration_ms if semantic_assembly_spans else clip_out_ms
        raw_crops: tuple[LockedCropWindow, ...] = (
            tuple(
                active_tracker.plan_locked_crops(
                    source_mp4=source_mp4,
                    clip_in_ms=track_in_ms,
                    clip_out_ms=track_out_ms,
                    shot_cuts_ms=raw_shot_cuts,
                )
            )
            if active_cfg.enable_asd and active_tracker is not None
            else ()
        )
        if prepared is not None and prepared.assembly_spans is not None:
            remapped_crops = (
                raw_crops
                if semantic_assembly_spans
                else _remap_crops_to_assembly_spans(
                    raw_crops,
                    prepared.assembly_spans,
                    clip_in_ms=clip_in_ms,
                    fps=effective_fps,
                )
            )
            if semantic_assembly_spans:
                cfr_cuts = prepared.effective_shot_cuts_ms
            else:
                cuts_proxy: Path | None = None
                if (
                    active_cfg.episode_proxy is not None
                    and active_cfg.episode_proxy.proxy_video_640p.is_file()
                    and abs(effective_fps - active_cfg.episode_proxy.fps) <= 0.1
                ):
                    cuts_proxy = work_dir / "clip_assembled_cuts_proxy.mp4"
                    slice_proxy_spans_fast(
                        active_cfg.episode_proxy,
                        prepared.assembly_spans,
                        cuts_proxy,
                        ffmpeg=active_cfg.ffmpeg or _resolve_ffmpeg(active_cfg.ffmpeg),
                    )
                cfr_cuts = detect_exact_assembled_cuts_ms(
                    source_mp4,
                    prepared.assembly_spans,
                    fps=effective_fps,
                    ffmpeg=active_cfg.ffmpeg,
                    assembled_proxy_mp4=cuts_proxy,
                )
            snapped_shot_crops = snap_locked_crops_to_cuts(
                tuple(
                    LockedShotCrop(
                        start_ms=c.start_ms,
                        end_ms=c.end_ms,
                        focus_x_px=c.focus_x_px,
                        face_center_y_px=c.face_center_y_px,
                        face_height_px=c.face_height_px,
                        active_track_id=c.active_track_id,
                    )
                    for c in remapped_crops
                ),
                cfr_cuts,
            )
            locked_crops = tuple(
                LockedCropWindow(
                    start_ms=c.start_ms,
                    end_ms=c.end_ms,
                    focus_x_px=c.focus_x_px,
                    face_center_y_px=c.face_center_y_px,
                    face_height_px=c.face_height_px,
                    active_track_id=c.active_track_id,
                )
                for c in snapped_shot_crops
            )
            effective_shot_cuts = tuple(sorted(set(effective_shot_cuts) | set(cfr_cuts)))
        else:
            locked_crops = raw_crops

        # Keep pre-trim locked_crops ONLY for render_clip when framed_before_silence=True;
        # project effective_locked_crops onto the post-trim 0..effective_duration_ms clock for
        # visual profiling, subtitle face avoidance, zoom guards, grill, and delivery packs.
        render_locked_crops = locked_crops
        if (
            prepared is not None
            and prepared.assembly_spans is None
            and prepared.silence_plan is not None
            and prepared.silence_plan.retained_intervals_ms
        ):
            effective_locked_crops = _project_crops_to_intervals(
                locked_crops, prepared.silence_plan.retained_intervals_ms
            )
        else:
            effective_locked_crops = locked_crops

        # Zero-jitter deadband hysteresis on locked crops (<= 4.0 px RMS intra-shot drift).
        if effective_locked_crops and prepared is not None:
            from hawedit.reframe import clamp_locked_crops_hysteresis

            effective_locked_crops = clamp_locked_crops_hysteresis(
                effective_locked_crops,
                frame_width=prepared.source_width,
                frame_height=prepared.source_height,
                shot_cuts_ms=effective_shot_cuts,
            )
            if (
                prepared.assembly_spans is None
                and prepared.silence_plan is not None
                and prepared.silence_plan.retained_intervals_ms
            ):
                render_locked_crops = _unproject_crops_from_intervals(
                    effective_locked_crops,
                    prepared.silence_plan.retained_intervals_ms,
                    total_pre_duration_ms=clip_out_ms - clip_in_ms,
                )
            else:
                render_locked_crops = effective_locked_crops

        # V10.2/V10.3/D-424 Visual-Aware Scene Profiling, §7 VideoChat3/TimeLens2 & Cactus Mirage.
        shot_profiles: tuple[ShotVisualProfile, ...] = ()
        eff_detections: tuple[FaceDetectionFrame, ...] = ()
        eff_scores: tuple[ActiveSpeakerScore, ...] = ()
        perceptual_anchors: Any = None
        ram_frames_gray: tuple[Any, ...] = ()
        ram_frames_fps: float = effective_fps
        if (
            prepared is not None
            and isinstance(active_tracker, DefaultV8ActiveSpeakerTracker)
            and effective_locked_crops
        ):
            p_w, p_h = active_tracker.last_proxy_dims or (
                prepared.source_width,
                prepared.source_height,
            )
            raw_detections = active_tracker.last_detections
            raw_scores = active_tracker.last_scores
            proj_intervals: list[tuple[int, int]] | None = None
            if not semantic_assembly_spans:
                if prepared.assembly_spans is not None:
                    proj_intervals = [
                        (sp.source_in_ms - clip_in_ms, sp.source_out_ms - clip_in_ms)
                        for sp in prepared.assembly_spans
                    ]
                elif (
                    prepared.silence_plan is not None
                    and prepared.silence_plan.retained_intervals_ms
                ):
                    proj_intervals = list(prepared.silence_plan.retained_intervals_ms)

            # Extract blink/saccade anchors on UNPROJECTED detections matching last_frames_gray
            # BEFORE projecting onto compacted intervals so timestamps align with frame indices.
            if active_tracker.last_frames_gray and raw_detections:
                from hawedit.reframe import extract_blink_and_saccade_anchors

                perceptual_anchors = extract_blink_and_saccade_anchors(
                    active_tracker.last_frames_gray,
                    raw_detections,
                    fps=active_tracker.last_frames_fps,
                )
            if proj_intervals:
                eff_detections, eff_scores = _project_detections_and_scores_to_intervals(
                    raw_detections, raw_scores, proj_intervals
                )
                perceptual_anchors = _project_perceptual_anchors_to_intervals(
                    perceptual_anchors, proj_intervals
                )
                # Frames in RAM belong to the unprojected timeline; release now so saliency uses
                # effective_proxy_mp4 on the compacted clock.
                active_tracker.last_frames_gray = ()
            else:
                eff_detections = raw_detections
                eff_scores = raw_scores
                ram_frames_gray = active_tracker.last_frames_gray
                ram_frames_fps = active_tracker.last_frames_fps

        # 1. Lightweight YuNet landmark reaction energy (zero video decode) feeds Semi-Markov DP
        # BEFORE cropped visual saliency so saliency obstacles project into the FINAL camera crops.
        pre_landmark_reactions: tuple[Any, ...] = ()
        if eff_detections:
            from hawedit.visual_saliency import compute_landmark_reaction_energy

            pre_landmark_reactions = compute_landmark_reaction_energy(eff_detections)

        cfr_seam_cuts_ms = _cfr_assembly_seam_cuts_ms(
            prepared.assembly_spans if prepared is not None else None,
            effective_fps,
            effective_duration_ms,
            measured_cfr_cuts_ms=effective_shot_cuts,
        )
        camera_plan_res: Any = None
        camera_plan_path: Path | None = None
        stale_camera_plan = out_dir / f"{clip_id}.camera_plan.json"
        if active_cfg.camera_planner == "semi-markov":
            from hawedit.editorial_camera import EditorialBeatMarker

            cam_beats: list[EditorialBeatMarker] = [EditorialBeatMarker(at_ms=0, role="hook")]
            if co_end_ms is not None and 0 < co_end_ms < effective_duration_ms:
                cam_beats.append(EditorialBeatMarker(at_ms=int(co_end_ms), role="turn_shift"))
            for cut_ms, _removed in semantic_cut_times_ms:
                if 0 < int(cut_ms) < effective_duration_ms:
                    cam_beats.append(EditorialBeatMarker(at_ms=int(cut_ms), role="turn_shift"))
            if prepared is not None:
                for rs, re_, r_kind in prepared.effective_reaction_spans:
                    r_mid = max(0, min(effective_duration_ms - 1, (int(rs) + int(re_)) // 2))
                    cam_beats.append(
                        EditorialBeatMarker(
                            at_ms=r_mid,
                            role="laugh" if "laugh" in str(r_kind).lower() else "reaction",
                        )
                    )
            for sr in pre_landmark_reactions:
                sr_mid = max(
                    0, min(effective_duration_ms - 1, (int(sr.start_ms) + int(sr.end_ms)) // 2)
                )
                cam_beats.append(EditorialBeatMarker(at_ms=sr_mid, role="reaction"))
            if effective_words and effective_duration_ms > 2_000:
                payoff_ms = max(0, min(effective_duration_ms - 1, effective_words[-1].start_ms))
                if payoff_ms > 1_000:
                    cam_beats.append(EditorialBeatMarker(at_ms=payoff_ms, role="payoff"))

            src_w_cam = prepared.source_width if prepared is not None else active_cfg.width
            src_h_cam = prepared.source_height if prepared is not None else active_cfg.height
            proxy_dims_cam = (
                active_tracker.last_proxy_dims
                if isinstance(active_tracker, DefaultV8ActiveSpeakerTracker)
                else None
            )
            pre_split_windows: tuple[tuple[int, int], ...] = ()
            is_portrait_src = (
                prepared is not None
                and prepared.source_height > prepared.source_width
                and (prepared.source_width / float(prepared.source_height)) <= 0.65
            )
            can_render_pre_split = not is_portrait_src and not (
                prepared is not None
                and prepared.silence_plan is not None
                and prepared.silence_plan.total_removed_ms > 0
                and prepared.assembly_spans is None
            )
            if (
                active_cfg.enable_banter_split
                and can_render_pre_split
                and eff_detections
                and eff_scores
                and effective_locked_crops
            ):
                pre_profiles = analyze_shot_visual_profiles(
                    eff_detections,
                    eff_scores,
                    effective_locked_crops,
                    source_width=src_w_cam,
                    source_height=src_h_cam,
                    proxy_width=proxy_dims_cam[0] if proxy_dims_cam is not None else None,
                    proxy_height=proxy_dims_cam[1] if proxy_dims_cam is not None else None,
                    frames_gray=ram_frames_gray or None,
                    frames_fps=ram_frames_fps if ram_frames_gray else None,
                )
                pre_split_windows = tuple(
                    (p.start_ms, p.end_ms)
                    for p in pre_profiles
                    if p.dual_active_banter and p.split_crops is not None
                )
            pre_true_angle_cuts = detect_true_camera_angle_cuts_ms(
                effective_locked_crops,
                source_width=src_w_cam,
                source_height=src_h_cam,
                fallback_shot_cuts_ms=effective_shot_cuts,
                semantic_cut_times_ms=semantic_cut_times_ms,
            )
            pre_same_angle_seams = _select_same_angle_seams_ms(
                semantic_cut_times_ms,
                cfr_seam_cuts_ms=cfr_seam_cuts_ms,
                true_angle_cuts_ms=pre_true_angle_cuts,
                duration_ms=effective_duration_ms,
                split_windows_ms=pre_split_windows,
            )
            sm_kwargs: dict[str, Any] = {
                "duration_ms": effective_duration_ms,
                "locked_crops": effective_locked_crops,
                "detections": eff_detections,
                "scores": eff_scores,
                "saliency_reactions": pre_landmark_reactions,
                "editorial_beats": cam_beats,
                "source_width": src_w_cam,
                "source_height": src_h_cam,
                "proxy_width": proxy_dims_cam[0] if proxy_dims_cam is not None else None,
                "proxy_height": proxy_dims_cam[1] if proxy_dims_cam is not None else None,
                "split_windows_ms": pre_split_windows,
            }
            if pre_same_angle_seams:
                sm_kwargs["same_angle_seams_ms"] = pre_same_angle_seams
            src_cuts_for_merge = tuple(sorted({*effective_shot_cuts, *pre_true_angle_cuts}))
            if src_cuts_for_merge:
                sm_kwargs["source_shot_cuts_ms"] = src_cuts_for_merge
            camera_plan_res, planned_crops = _plan_semi_markov_camera_for_clip(**sm_kwargs)
            # Micro-Edit Tier 4: snap ONLY virtual camera cuts (never native studio camera cuts or
            # span splices within +-420 ms) onto blink-end / saccade anchors, then align any
            # remaining virtual cut inside Grill's <=420 ms double-cut zone directly onto the cut.
            if len(planned_crops) > 1:
                hard_visual_cuts_snap = tuple(
                    sorted(
                        {
                            *(
                                int(c)
                                for c in effective_shot_cuts
                                if 0 < int(c) < effective_duration_ms
                            ),
                            *cfr_seam_cuts_ms,
                        }
                    )
                )
                if perceptual_anchors is not None and (
                    perceptual_anchors.blink_windows_ms or perceptual_anchors.saccade_peaks_ms
                ):
                    planned_crops = _snap_virtual_camera_crops_to_perceptual_anchors(
                        planned_crops,
                        duration_ms=effective_duration_ms,
                        hard_visual_cuts_ms=hard_visual_cuts_snap,
                        blink_windows_ms=perceptual_anchors.blink_windows_ms,
                        saccade_peaks_ms=perceptual_anchors.saccade_peaks_ms,
                    )
                if hard_visual_cuts_snap:
                    planned_crops = _align_virtual_cuts_off_double_cut_zone(
                        planned_crops,
                        duration_ms=effective_duration_ms,
                        hard_visual_cuts_ms=hard_visual_cuts_snap,
                    )
            if planned_crops and prepared is not None:
                from hawedit.reframe import clamp_locked_crops_hysteresis

                planned_crops = clamp_locked_crops_hysteresis(
                    planned_crops,
                    frame_width=prepared.source_width,
                    frame_height=prepared.source_height,
                    shot_cuts_ms=effective_shot_cuts,
                )
            write_text_atomic(
                stale_camera_plan,
                json.dumps(camera_plan_res.to_dict(), ensure_ascii=False, indent=2) + "\n",
            )
            camera_plan_path = stale_camera_plan
            if (
                prepared is not None
                and prepared.assembly_spans is None
                and prepared.silence_plan is not None
                and prepared.silence_plan.retained_intervals_ms
            ):
                render_locked_crops = _unproject_crops_from_intervals(
                    planned_crops,
                    prepared.silence_plan.retained_intervals_ms,
                    total_pre_duration_ms=clip_out_ms - clip_in_ms,
                )
            else:
                render_locked_crops = planned_crops
            effective_locked_crops = planned_crops
        else:
            stale_camera_plan.unlink(missing_ok=True)

        # D-410: Zero-VRAM visual saliency (YuNet 5-pt landmark reactions, temporal graphics/slides,
        # and optional CPU-ONNX PP-OCRv5 det + RTMPose/RTMW gesture regions) strictly cropped to
        # the FINAL tracked 9:16 vertical window so 16:9 side margins never leak onto overlays.
        from hawedit.v8.cactus_mirage import MirageClipFrameCache

        mirage_cache = MirageClipFrameCache()
        visual_groundings: Any = None
        saliency_timeline: Any = None
        if use_real_media and prepared is not None:
            sal_video = effective_proxy_mp4 if effective_proxy_mp4 is not None else source_mp4
            sal_in_ms = 0 if effective_proxy_mp4 is not None else clip_in_ms
            sal_out_ms = sal_in_ms + effective_duration_ms
            sal_crop_windows: list[tuple[int, int, int, int, int, int]] = []
            sal_face_boxes_norm: list[tuple[int, int, tuple[float, float, float, float]]] = []
            if sal_video.is_file() and sal_out_ms > sal_in_ms:
                from hawedit.v8.asd import locked_crops_to_focus_points
                from hawedit.visual_saliency import VisualSaliencyError, analyze_visual_saliency

                sal_focus = (
                    locked_crops_to_focus_points(effective_locked_crops, clip_in_ms=sal_in_ms)
                    if effective_locked_crops
                    else ()
                )
                if (
                    effective_locked_crops
                    and prepared.source_width > 0
                    and prepared.source_height > 0
                ):
                    cw_s, ch_s = vertical_crop_size(
                        prepared.source_width,
                        prepared.source_height,
                        sub_canvas_w,
                        sub_canvas_h,
                    )
                    for crop in effective_locked_crops:
                        if crop.end_ms <= crop.start_ms:
                            continue
                        if crop.face_height_px > 0:
                            cw_v, fh_v, top_v = vertical_framing(
                                prepared.source_height,
                                cw_s,
                                ch_s,
                                crop.face_center_y_px,
                                crop.face_height_px,
                            )
                        else:
                            cw_v, fh_v, top_v = cw_s, ch_s, 0
                        if cw_v > 0 and fh_v > 0:
                            x0_v = max(
                                0,
                                min(prepared.source_width - cw_v, crop.focus_x_px - cw_v // 2),
                            )
                            sal_crop_windows.append(
                                (
                                    int(crop.start_ms + sal_in_ms),
                                    int(crop.end_ms + sal_in_ms),
                                    int(x0_v),
                                    int(top_v),
                                    int(cw_v),
                                    int(fh_v),
                                )
                            )
                        if crop.face_height_px <= 0 or fh_v <= 0:
                            continue
                        fy0 = max(
                            0.0,
                            min(
                                1.0,
                                (crop.face_center_y_px - crop.face_height_px * 0.95 - top_v)
                                / float(fh_v),
                            ),
                        )
                        fy1 = max(
                            fy0,
                            min(
                                1.0,
                                (crop.face_center_y_px + crop.face_height_px * 0.65 - top_v)
                                / float(fh_v),
                            ),
                        )
                        if fy1 > fy0:
                            sal_face_boxes_norm.append(
                                (int(crop.start_ms), int(crop.end_ms), (0.20, fy0, 0.80, fy1))
                            )

                if active_cfg.vlm_backend == "auto":
                    # Re-check current VRAM headroom right before launching local VLM so "auto"
                    # does not rely on a stale pre-ASD snapshot.
                    resolved_vlm = resolve_vlm_backend("auto", device="auto", strict=False)
                if effective_proxy_mp4 is not None and resolved_vlm != "off":
                    vlm_kwargs: dict[str, Any] = {
                        "device": "auto",
                        "strict": True,
                        "backend": resolved_vlm,
                    }
                    if resolved_vlm == "cactus-mirage":
                        try:
                            vlm_sig = inspect.signature(run_local_video_awareness)
                            vlm_varkw = any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in vlm_sig.parameters.values()
                            )
                            if "mirage_cache" in vlm_sig.parameters or vlm_varkw:
                                vlm_kwargs["mirage_cache"] = mirage_cache
                            if "crop_windows" in vlm_sig.parameters or vlm_varkw:
                                vlm_kwargs["crop_windows"] = sal_crop_windows
                            if "crop_source_size" in vlm_sig.parameters or vlm_varkw:
                                vlm_kwargs["crop_source_size"] = (
                                    prepared.source_width,
                                    prepared.source_height,
                                )
                        except (TypeError, ValueError):
                            pass
                    visual_groundings = run_local_video_awareness(
                        effective_proxy_mp4,
                        effective_duration_ms,
                        **vlm_kwargs,
                    )

                mirage_extra_regions: tuple[Any, ...] = ()
                if active_cfg.enable_mirage_qa or resolved_vlm == "cactus-mirage":
                    from hawedit.v8.cactus_mirage import CactusMirageError

                    try:
                        m_scan = mirage_cache.get_or_analyze(
                            sal_video,
                            effective_duration_ms,
                            crop_windows=sal_crop_windows,
                            crop_source_size=(prepared.source_width, prepared.source_height),
                        )
                        mirage_extra_regions = m_scan.protected_regions
                    except CactusMirageError as exc:
                        raise V8CompileError(
                            f"Cactus Mirage keyframe obstacle scan failed: {exc}"
                        ) from exc
                try:
                    saliency_timeline = analyze_visual_saliency(
                        sal_video,
                        sal_in_ms,
                        sal_out_ms,
                        detections=eff_detections,
                        graphic_det_onnx=active_cfg.graphic_det_onnx,
                        expected_graphic_sha256=active_cfg.graphic_det_sha256,
                        pose_onnx=active_cfg.pose_onnx,
                        expected_pose_sha256=active_cfg.pose_onnx_sha256,
                        source_dimensions=(prepared.source_width, prepared.source_height),
                        focus_points=sal_focus,
                        face_boxes_norm=sal_face_boxes_norm,
                        crop_windows=sal_crop_windows,
                        extra_protected_regions=mirage_extra_regions,
                    )
                except (VisualSaliencyError, ValueError) as exc:
                    raise V8CompileError(
                        f"Zero-VRAM visual saliency analysis failed: {exc}"
                    ) from exc
                if saliency_timeline.reaction_spans:
                    from hawedit.v8.visual_aware import VisualGroundings

                    lm_reactions = tuple(
                        (sp.start_ms, sp.end_ms, f"landmark_{sp.kind}")
                        for sp in saliency_timeline.reaction_spans
                    )
                    if visual_groundings is None:
                        visual_groundings = VisualGroundings(
                            sv6d_lines=(),
                            gesture_intervals_ms=(),
                            models_used=("yunet_landmark_kinematics",),
                            reaction_intervals_ms=lm_reactions,
                        )
                    else:
                        merged_models = (
                            visual_groundings.models_used
                            if "yunet_landmark_kinematics" in visual_groundings.models_used
                            else (*visual_groundings.models_used, "yunet_landmark_kinematics")
                        )
                        visual_groundings = replace(
                            visual_groundings,
                            models_used=merged_models,
                            reaction_intervals_ms=(
                                *visual_groundings.reaction_intervals_ms,
                                *lm_reactions,
                            ),
                        )
                stale_saliency = out_dir / f"{clip_id}.saliency.json"
                if saliency_timeline.protected_regions or saliency_timeline.reaction_spans:
                    write_text_atomic(
                        stale_saliency,
                        json.dumps(saliency_timeline.to_dict(), ensure_ascii=False, indent=2)
                        + "\n",
                    )
                else:
                    stale_saliency.unlink(missing_ok=True)
            elif effective_proxy_mp4 is not None and resolved_vlm != "off":
                visual_groundings = run_local_video_awareness(
                    effective_proxy_mp4,
                    effective_duration_ms,
                    device="auto",
                    strict=True,
                    backend=resolved_vlm,
                )
        # Merge CPU acoustic laughter/reaction spans (already mapped to effective timeline) into
        # VisualGroundings so wide 2-shots during punchline laughs activate 50/50 split-screen
        # even without local VLM (D-401).
        if prepared is not None and prepared.effective_reaction_spans:
            acoustic_reactions = prepared.effective_reaction_spans
            from hawedit.v8.visual_aware import VisualGroundings

            if visual_groundings is None:
                visual_groundings = VisualGroundings(
                    sv6d_lines=(),
                    gesture_intervals_ms=(),
                    models_used=("acoustic_reaction",),
                    reaction_intervals_ms=acoustic_reactions,
                )
            else:
                visual_groundings = replace(
                    visual_groundings,
                    reaction_intervals_ms=(
                        *visual_groundings.reaction_intervals_ms,
                        *acoustic_reactions,
                    ),
                )
        if visual_groundings is not None and visual_groundings.models_used:
            write_text_atomic(
                out_dir / f"{clip_id}.visual.json",
                json.dumps(visual_groundings.to_dict(), ensure_ascii=False, indent=2) + "\n",
            )

        if (
            prepared is not None
            and isinstance(active_tracker, DefaultV8ActiveSpeakerTracker)
            and effective_locked_crops
        ):
            p_w, p_h = active_tracker.last_proxy_dims or (
                prepared.source_width,
                prepared.source_height,
            )
            shot_profiles = apply_visual_groundings_to_profiles(
                analyze_shot_visual_profiles(
                    eff_detections,
                    eff_scores,
                    effective_locked_crops,
                    source_width=prepared.source_width,
                    source_height=prepared.source_height,
                    proxy_width=p_w,
                    proxy_height=p_h,
                    proxy_mp4=effective_proxy_mp4,
                    frames_gray=ram_frames_gray or None,
                    frames_fps=ram_frames_fps if ram_frames_gray else None,
                ),
                visual_groundings,
            )
            # Release retained grayscale frames after hand-motion saliency finishes reading RAM.
            active_tracker.last_frames_gray = ()
            ram_frames_gray = ()

        # V15 Contextual LLM Sorani Editorial Polish + B-roll resolution (decoupled from
        # direct_clip; runs concurrently with Gemini direct_clip for ~2x speedup, D-425).
        mirage_broll_stats: dict[str, int] = {"approved": 0, "rejected": 0}
        proofread_wav_pre: Path | None = (
            _get_effective_wav(wav_name="proofread_effective_16k.wav")
            if (
                use_real_media
                and director is None
                and active_cfg.director_backend in {"local-omni", "gemini"}
                and effective_words
                and active_cfg.enable_audio_proofread
                and prepared is not None
            )
            else None
        )
        polish_visual_ctx_pre = format_visual_groundings_for_director(
            visual_groundings, shot_profiles
        )
        local_mod_pre = _effective_local_modality()

        true_angle_cuts_ms = detect_true_camera_angle_cuts_ms(
            effective_locked_crops,
            source_width=prepared.source_width if prepared is not None else active_cfg.width,
            source_height=prepared.source_height if prepared is not None else active_cfg.height,
            shot_profiles=shot_profiles,
            fallback_shot_cuts_ms=effective_shot_cuts,
            semantic_cut_times_ms=semantic_cut_times_ms,
        )
        same_angle_cfr_seams_ms = tuple(
            sorted(
                {
                    *(
                        c
                        for c in cfr_seam_cuts_ms
                        if not any(abs(c - ac) <= 350 for ac in true_angle_cuts_ms)
                    ),
                    *(
                        int(t)
                        for t, rem in semantic_cut_times_ms
                        if abs(rem) >= 250
                        and 0 < int(t) < effective_duration_ms
                        and not any(abs(int(t) - ac) <= 350 for ac in true_angle_cuts_ms)
                    ),
                }
            )
        )

        seam_cuts_set: set[int] = {int(t) for t, _ in semantic_cut_times_ms if t > 0}
        if prepared is not None and prepared.assembly_spans and len(prepared.assembly_spans) > 1:
            acc_ms = 0
            for sp in prepared.assembly_spans[:-1]:
                acc_ms += sp.duration_ms
                if acc_ms > 0:
                    seam_cuts_set.add(acc_ms)
        elif prepared is not None and prepared.silence_plan is not None:
            seam_cuts_set.update(t for t in prepared.silence_plan.cut_points_ms if t > 0)
        seam_cuts_ms = tuple(sorted(seam_cuts_set))
        # CFR-exact visual cuts on [v_concat]fps=effective_fps: ALWAYS include CFR-quantized
        # assembly seams alongside studio cuts so virtual B-cam & punch cuts snap/exit cleanly.
        cfr_visual_cuts_set: set[int] = {
            int(c) for c in effective_shot_cuts if 0 < int(c) < effective_duration_ms
        } | set(cfr_seam_cuts_ms)
        cfr_visual_cuts_ms = tuple(sorted(cfr_visual_cuts_set))

        # Compute split-screen windows BEFORE _run_polish_and_broll so split_timings can block
        # overlapping B-roll cues prior to expensive web-stock / Gemini AI image generation.
        is_portrait_src = (
            prepared is not None
            and prepared.source_height > prepared.source_width
            and (prepared.source_width / float(prepared.source_height)) <= 0.65
        )
        can_render_split = not is_portrait_src and not (
            prepared is not None
            and prepared.silence_plan is not None
            and prepared.silence_plan.total_removed_ms > 0
            and prepared.assembly_spans is None
        )
        raw_split_windows: tuple[
            tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]], ...
        ] = (
            tuple(
                (p.start_ms, p.end_ms, p.split_crops[0], p.split_crops[1])
                for p in shot_profiles
                if p.dual_active_banter and p.split_crops is not None
            )
            if active_cfg.enable_banter_split and shot_profiles and can_render_split
            else ()
        )
        split_windows = _snap_split_windows_to_seams(
            raw_split_windows, cfr_visual_cuts_ms, effective_duration_ms
        )
        if active_cfg.show_hook_banner and active_cfg.defer_split_during_hook and split_windows:
            split_windows = defer_split_windows_past_hook(
                split_windows, hook_end_ms=2_600, min_remainder_ms=1_500
            )
        split_timings_blocked: tuple[tuple[int, int], ...] = tuple(
            (int(s), int(e)) for s, e, _, _ in split_windows if int(e) > int(s)
        )

        claimed_broll_ids: set[str] = set()
        claimed_broll_lock = threading.Lock()
        compile_succeeded = False
        shared_broll_ids_outer = active_cfg._shared_used_broll_ids
        shared_broll_lock_outer = active_cfg._shared_used_broll_lock

        def _release_dropped_broll_claims(kept_items: Sequence[BRollItem]) -> None:
            if shared_broll_ids_outer is None or shared_broll_lock_outer is None:
                return
            with claimed_broll_lock:
                if not claimed_broll_ids:
                    return
                kept_ids = {broll_asset_id(bi.path) for bi in kept_items}
                dropped = claimed_broll_ids - kept_ids
                if dropped:
                    with shared_broll_lock_outer:
                        for aid in dropped:
                            shared_broll_ids_outer.discard(aid)
                    claimed_broll_ids.difference_update(dropped)

        def _rollback_unshipped_broll_claims() -> None:
            if (
                not compile_succeeded
                and shared_broll_ids_outer is not None
                and shared_broll_lock_outer is not None
            ):
                with claimed_broll_lock:
                    if not claimed_broll_ids:
                        return
                    with shared_broll_lock_outer:
                        for aid in claimed_broll_ids:
                            shared_broll_ids_outer.discard(aid)
                    claimed_broll_ids.clear()

        broll_cleanup.callback(_rollback_unshipped_broll_claims)

        def _run_editorial_polish_only() -> Any:
            if not (
                use_real_media
                and director is None
                and active_cfg.director_backend in {"local-omni", "gemini"}
                and effective_words
            ):
                return None
            from hawedit.v8.editorial_polish import (
                EditorialPolishError,
                polish_clip_editorial_ckb,
            )

            polish_backend: Literal["local-omni", "gemini"] = (
                "gemini" if active_cfg.director_backend == "gemini" else "local-omni"
            )
            try:
                polish_kwargs: dict[str, Any] = {
                    "duration_ms": effective_duration_ms,
                    "backend": polish_backend,
                    "cut_times_ms": tuple(int(t) for t, _ in semantic_cut_times_ms),
                    "current_hook_ckb": semantic_hook_title_ckb or "",
                    "model_id": (
                        active_cfg.fast_model
                        if polish_backend == "gemini"
                        else active_cfg.director_model
                    ),
                    "base_url": active_cfg.omni_url,
                    "include_cards": active_cfg.show_cards,
                    "include_visual_cues": active_cfg.enable_broll,
                    "audio_wav": proofread_wav_pre,
                    "local_modality": local_mod_pre,
                    "visual_context": polish_visual_ctx_pre,
                }
                try:
                    p_sig = inspect.signature(polish_clip_editorial_ckb)
                    if "language" in p_sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in p_sig.parameters.values()
                    ):
                        polish_kwargs["language"] = lang_profile.code
                except (TypeError, ValueError):
                    pass
                return polish_clip_editorial_ckb(effective_words, **polish_kwargs)
            except EditorialPolishError as exc:
                raise V8CompileError(f"V15 editorial polish failed: {exc}") from exc

        def _compute_cut_covers(
            cues_in: Sequence[VisualCue],
            word_idx_map: Mapping[int, int],
        ) -> tuple[tuple[Any, ...], tuple[CameraMove, ...]]:
            want_cues = bool(
                use_real_media and active_cfg.enable_broll and cues_in and word_idx_map
            )
            if not (use_real_media and (semantic_cut_times_ms or want_cues)):
                return (), ()
            cover_actions = protect_visual_gestures_in_cuts(
                choreograph_cut_covers(
                    semantic_cut_times_ms,
                    shot_profiles,
                    cues_in if want_cues else (),
                    word_idx_map if want_cues else {},
                    duration_ms=effective_duration_ms,
                    existing_shot_cuts_ms=true_angle_cuts_ms,
                    max_punch_cuts=max(3, min(6, effective_duration_ms // 12_000)),
                ),
                visual_groundings,
            )
            punches: list[CameraMove] = []
            for act in cover_actions:
                if act.kind != "punch_cut":
                    continue
                p_start = int(act.start_ms)
                if cfr_seam_cuts_ms:
                    near_cfr = min(cfr_seam_cuts_ms, key=lambda c: abs(c - p_start))
                    if abs(near_cfr - p_start) <= 200:
                        p_start = near_cfr
                p_end = min(effective_duration_ms, max(p_start + 1_200, int(act.end_ms)))
                if 0 < p_start < p_end <= effective_duration_ms:
                    punches.append(
                        CameraMove(
                            start_ms=p_start,
                            end_ms=p_end,
                            kind="punch_cut",
                            scale_start=1.14,
                            scale_end=1.14,
                            reason=act.reason,
                        )
                    )
            return cover_actions, tuple(punches)

        studio_mood_cache: list[str] = []

        def _get_studio_mood() -> str:
            if studio_mood_cache:
                return studio_mood_cache[0]
            from hawedit.v8.broll import extract_studio_visual_mood

            mood_source = (
                prepared.proxy_mp4_path
                if (prepared is not None and prepared.proxy_mp4_path.is_file())
                else source_mp4
            )
            val = extract_studio_visual_mood(mood_source) if mood_source.is_file() else ""
            studio_mood_cache.append(val)
            return val

        def _resolve_broll_cues_checked(
            cues_in: Sequence[VisualCue],
            word_idx_map: Mapping[int, int],
            *,
            cover_actions: Sequence[Any],
            max_items: int,
            extra_blocked_windows: Sequence[tuple[int, int]] = (),
            extra_exclude_ids: frozenset[str] = frozenset(),
        ) -> tuple[tuple[BRollItem, ...], tuple[VisualInterrupt, ...]]:
            if not (
                use_real_media
                and active_cfg.enable_broll
                and cues_in
                and word_idx_map
                and max_items > 0
            ):
                return (), ()
            aligned_map = dict(word_idx_map)
            protected_cues = list(cues_in)
            for act in cover_actions:
                if act.cue_index is not None and act.cue_index < len(protected_cues):
                    orig_cue = protected_cues[act.cue_index]
                    jcut_start = max(2_400, act.start_ms - 180)
                    aligned_map[orig_cue.anchor_word_idx] = jcut_start
                    if act.kind == "broll_pip" and orig_cue.layout == "broll_fullscreen":
                        protected_cues[act.cue_index] = replace(orig_cue, layout="broll_pip")
            studio_mood = _get_studio_mood()
            shared_broll_ids = active_cfg._shared_used_broll_ids
            shared_broll_lock = active_cfg._shared_used_broll_lock
            if shared_broll_ids is not None and shared_broll_lock is not None:
                with shared_broll_lock:
                    eff_broll_excludes = (
                        active_cfg.exclude_broll_asset_ids
                        | extra_exclude_ids
                        | frozenset(shared_broll_ids)
                    )
            else:
                eff_broll_excludes = active_cfg.exclude_broll_asset_ids | extra_exclude_ids
            blocked_wins = (
                (*split_timings_blocked, *extra_blocked_windows)
                if extra_blocked_windows
                else split_timings_blocked
            )
            local_broll, local_cue_stats = resolve_visual_cues_to_broll(
                protected_cues,
                aligned_map,
                duration_ms=effective_duration_ms,
                cache_dir=active_cfg.broll_cache_dir or DEFAULT_BROLL_CACHE_DIR,
                broll_dir=active_cfg.broll_dir,
                local_broll_dir=active_cfg.local_broll_dir or active_cfg.broll_dir,
                exclude_asset_ids=eff_broll_excludes,
                blocked_windows_ms=blocked_wins,
                enable_web_stock=active_cfg.allow_web_stock,
                enable_ai_images=(active_cfg.director_backend == "gemini"),
                skip_wikimedia_when_ai_enabled=True,
                verify_with_gemini=(active_cfg.director_backend == "gemini"),
                verify_with_local_vision=(
                    active_cfg.director_backend == "local-omni" and local_mod_pre != "text"
                ),
                verify_with_mirage=active_cfg.enable_mirage_qa,
                mirage_stats=mirage_broll_stats,
                local_vision_url=active_cfg.omni_url,
                local_vision_model=active_cfg.director_model,
                min_local_vision_score=active_cfg.min_broll_vision_score,
                max_broll_items=max_items,
                studio_mood=studio_mood,
                ffmpeg=active_cfg.ffmpeg,
            )
            if local_broll and shared_broll_ids is not None and shared_broll_lock is not None:
                with claimed_broll_lock, shared_broll_lock:
                    deduped_local: list[BRollItem] = []
                    for bi in local_broll:
                        aid = broll_asset_id(bi.path)
                        if aid in shared_broll_ids:
                            continue
                        shared_broll_ids.add(aid)
                        claimed_broll_ids.add(aid)
                        deduped_local.append(bi)
                    local_broll = tuple(deduped_local)
            return local_broll, local_cue_stats

        def _merge_polish_cues(
            base_cues: Sequence[VisualCue],
            base_map: Mapping[int, int] | None,
            polish_res: Any,
        ) -> tuple[list[VisualCue], dict[int, int], list[VisualCue], dict[int, int]]:
            eff_cues = list(base_cues)
            eff_map = dict(base_map) if base_map else {}
            extra_cues: list[VisualCue] = []
            extra_map: dict[int, int] = {}
            if polish_res is not None and polish_res.visual_cues:
                idx_offset = (max(eff_map) + 1) if eff_map else 0
                for vc in polish_res.visual_cues:
                    if 0 <= vc.anchor_word_idx < len(effective_words):
                        target_ms = effective_words[vc.anchor_word_idx].start_ms
                        if any(
                            abs(target_ms - eff_map.get(ex.anchor_word_idx, -99_999)) < 6_500
                            for ex in eff_cues
                        ):
                            continue
                        mapped_idx = idx_offset + vc.anchor_word_idx
                        remapped_vc = replace(vc, anchor_word_idx=mapped_idx)
                        eff_map[mapped_idx] = target_ms
                        eff_cues.append(remapped_vc)
                        extra_map[mapped_idx] = target_ms
                        extra_cues.append(remapped_vc)
            return eff_cues, eff_map, extra_cues, extra_map

        def _run_polish_and_broll() -> tuple[
            Any, tuple[BRollItem, ...], tuple[VisualInterrupt, ...], tuple[CameraMove, ...]
        ]:
            local_polish_res = _run_editorial_polish_only()
            eff_visual_cues, eff_word_idx_to_ms, _, _ = _merge_polish_cues(
                semantic_visual_cues, semantic_word_idx_to_ms, local_polish_res
            )
            cover_actions, local_cover_punches = _compute_cut_covers(
                eff_visual_cues, eff_word_idx_to_ms
            )
            local_broll, local_cue_stats = _resolve_broll_cues_checked(
                eff_visual_cues,
                eff_word_idx_to_ms,
                cover_actions=cover_actions,
                max_items=active_cfg.max_broll_items,
            )
            return local_polish_res, local_broll, local_cue_stats, local_cover_punches

        def _run_early_semantic_broll() -> tuple[
            tuple[BRollItem, ...], tuple[VisualInterrupt, ...], tuple[CameraMove, ...]
        ]:
            sem_cues = list(semantic_visual_cues)
            sem_map = dict(semantic_word_idx_to_ms) if semantic_word_idx_to_ms else {}
            cover_actions, sem_punches = _compute_cut_covers(sem_cues, sem_map)
            sem_broll, sem_stats = _resolve_broll_cues_checked(
                sem_cues,
                sem_map,
                cover_actions=cover_actions,
                max_items=active_cfg.max_broll_items,
            )
            return sem_broll, sem_stats, sem_punches

        parallel_gemini_branch = (
            use_real_media and director is None and active_cfg.director_backend == "gemini"
        )
        parallel_three_way = bool(
            parallel_gemini_branch
            and active_cfg.enable_broll
            and semantic_visual_cues
            and semantic_word_idx_to_ms
            and active_cfg.max_broll_items > 0
        )
        polish_branch_pool: ThreadPoolExecutor | None = None
        polish_branch_future: Any = None
        early_broll_future: Any = None
        editorial_polish_res: Any = None
        resolved_broll: tuple[BRollItem, ...] = ()
        cue_stat_interrupts: tuple[VisualInterrupt, ...] = ()
        cover_punch_moves: tuple[CameraMove, ...] = ()
        try:
            if parallel_three_way:
                polish_branch_pool = ThreadPoolExecutor(max_workers=2)
                polish_branch_future = polish_branch_pool.submit(_run_editorial_polish_only)
                early_broll_future = polish_branch_pool.submit(_run_early_semantic_broll)
            elif parallel_gemini_branch:
                polish_branch_pool = ThreadPoolExecutor(max_workers=1)
                polish_branch_future = polish_branch_pool.submit(_run_polish_and_broll)
            else:
                (
                    editorial_polish_res,
                    resolved_broll,
                    cue_stat_interrupts,
                    cover_punch_moves,
                ) = _run_polish_and_broll()
            if isinstance(active_sub, DefaultV8SubtitleRenderer) and prepared is not None:
                split_timings = [(s, e) for s, e, _, _ in split_windows]
                active_sub.protect_outro_faces(
                    effective_locked_crops,
                    prepared.source_width,
                    prepared.source_height,
                    effective_duration_ms,
                    split_timings,
                )
                active_sub.set_face_boxes(
                    effective_locked_crops,
                    prepared.source_width,
                    prepared.source_height,
                    split_timings=split_timings,
                )
                if saliency_timeline is not None and saliency_timeline.protected_regions:
                    from hawedit.visual_saliency import project_regions_to_vertical_boxes

                    active_sub.set_protected_boxes(
                        project_regions_to_vertical_boxes(
                            saliency_timeline.protected_regions,
                            canvas_height=sub_canvas_h,
                            default_duration_ms=effective_duration_ms,
                            exclude_passive_desk_props=True,
                        )
                    )
                active_sub.set_split_screen_windows(split_timings)
                if split_timings:
                    # Pass split-screen boundaries as soft_breaks_ms (dropping secondary clusters
                    # <350 ms from hard cuts) so normal chunks align to split transitions while
                    # <160 ms single-word flash cues rescue cleanly instead of failing Grill.
                    active_sub.set_soft_breaks_ms(
                        _filter_split_soft_breaks(
                            active_sub._hard_breaks_ms, split_timings, effective_duration_ms
                        )
                    )
                forced_split_at_hook = any(s < 2_400 and e > 0 for s, e, _, _ in split_windows)
                if forced_split_at_hook:
                    # Forced-split hook lands strictly in the top safe band (110 px at 1920p) above
                    # the top-pane speaker's forehead; never drop onto top/bottom-pane eyes.
                    raw_hook_y_initial = SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX
                    active_sub.set_hook_y_top_px(
                        round(SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX * (sub_canvas_h / 1920.0), 1)
                    )
                else:
                    if prepared.source_height > 0 and any(
                        c.start_ms < 2_400
                        and c.end_ms > 0
                        and c.face_height_px > 0
                        and (c.face_height_px / float(prepared.source_height)) >= 0.22
                        for c in effective_locked_crops
                    ):
                        raw_hook_y_initial = 1030.0
                    else:
                        raw_hook_y_initial = 140.0
                    active_sub.set_hook_y_top_px(
                        _resolve_safe_hook_y_top_px(
                            raw_hook_y_initial,
                            hook_text=semantic_hook_title_ckb or "",
                            caption_y_center_px=active_sub._y_center_px,
                            face_boxes_ms=active_sub._face_boxes_ms,
                            platform_profile=active_cfg.platform_profile,
                            canvas_h=sub_canvas_h,
                        )
                    )

            dir_source = (
                prepared.director_proxy_mp4
                if (prepared is not None and prepared.director_proxy_mp4 is not None)
                else source_mp4
            )
            dir_in_ms = (
                0
                if (
                    prepared is not None
                    and (
                        prepared.director_proxy_mp4 is not None
                        or prepared.assembly_spans is not None
                        or prepared.silence_plan is not None
                    )
                )
                else clip_in_ms
            )
            dir_out_ms = dir_in_ms + effective_duration_ms

            director_visual_context = format_visual_groundings_for_director(
                visual_groundings, shot_profiles
            )
            dir_kwargs: dict[str, Any] = {
                "source_mp4": dir_source,
                "clip_in_ms": dir_in_ms,
                "clip_out_ms": dir_out_ms,
                "clip_id": clip_id,
                "words": effective_words,
                "shot_cuts_ms": effective_shot_cuts,
                "jump_cuts_ms": effective_jump_cuts,
            }
            try:
                sig = inspect.signature(active_dir.direct_clip)
                has_varkw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                if (
                    prepared is not None
                    and prepared.director_proxy_mp4 is not None
                    and prepared.director_proxy_mp4.is_file()
                    and ("video_proxy" in sig.parameters or has_varkw)
                ):
                    dir_kwargs["video_proxy"] = prepared.director_proxy_mp4
                if director_visual_context and ("visual_context" in sig.parameters or has_varkw):
                    dir_kwargs["visual_context"] = director_visual_context
                if "show_cards" in sig.parameters or has_varkw:
                    dir_kwargs["show_cards"] = active_cfg.show_cards
                if "language" in sig.parameters or has_varkw:
                    dir_kwargs["language"] = lang_profile.code
            except (TypeError, ValueError):
                pass

            try:
                script = active_dir.direct_clip(**dir_kwargs)
            except DirectorUnavailable as exc:
                if polish_branch_future is not None:
                    polish_branch_future.cancel()
                if early_broll_future is not None:
                    early_broll_future.cancel()
                raise V8CompileError(
                    f"V8 director failed ({active_cfg.director_backend}): {exc}"
                ) from exc
            if parallel_three_way:
                editorial_polish_res = polish_branch_future.result()
                sem_broll, sem_cue_stats, cover_punch_moves = early_broll_future.result()
                eff_all_cues, eff_all_map, extra_polish_cues, extra_polish_map = _merge_polish_cues(
                    semantic_visual_cues, semantic_word_idx_to_ms, editorial_polish_res
                )
                remaining_quota = active_cfg.max_broll_items - len(sem_broll)
                if extra_polish_cues and remaining_quota > 0:
                    all_cover_actions, cover_punch_moves = _compute_cut_covers(
                        eff_all_cues, eff_all_map
                    )
                    extra_offset = len(semantic_visual_cues)
                    extra_cover_actions = tuple(
                        replace(act, cue_index=act.cue_index - extra_offset)
                        for act in all_cover_actions
                        if act.cue_index is not None and act.cue_index >= extra_offset
                    )
                    sem_broll_wins = tuple(
                        (max(0, bi.start_ms - 1_500), bi.start_ms + bi.duration_ms + 1_500)
                        for bi in sem_broll
                        if bi.duration_ms > 0
                    )
                    sem_broll_ids = frozenset(broll_asset_id(bi.path) for bi in sem_broll)
                    extra_broll, extra_cue_stats = _resolve_broll_cues_checked(
                        extra_polish_cues,
                        extra_polish_map,
                        cover_actions=extra_cover_actions,
                        max_items=remaining_quota,
                        extra_blocked_windows=sem_broll_wins,
                        extra_exclude_ids=sem_broll_ids,
                    )
                    resolved_broll = tuple(
                        sorted((*sem_broll, *extra_broll), key=lambda bi: bi.start_ms)
                    )
                    cue_stat_interrupts = tuple(
                        sorted((*sem_cue_stats, *extra_cue_stats), key=lambda vi: vi.start_ms)
                    )
                else:
                    resolved_broll = sem_broll
                    cue_stat_interrupts = sem_cue_stats
            elif polish_branch_future is not None:
                (
                    editorial_polish_res,
                    resolved_broll,
                    cue_stat_interrupts,
                    cover_punch_moves,
                ) = polish_branch_future.result()
        finally:
            if polish_branch_future is not None and not polish_branch_future.done():
                polish_branch_future.cancel()
            if early_broll_future is not None and not early_broll_future.done():
                early_broll_future.cancel()
            if polish_branch_pool is not None:
                polish_branch_pool.shutdown(wait=True)

        if resolved_broll and (shot_profiles or split_windows):
            banter_ranges = tuple((s, e) for s, e, _, _ in split_windows)
            adjusted_broll: list[BRollItem] = []
            for bi in resolved_broll:
                overlaps_banter = any(
                    bs < (bi.start_ms + bi.duration_ms) and be > bi.start_ms
                    for bs, be in banter_ranges
                )
                if bi.position == "top_pip":
                    if overlaps_banter:
                        continue
                    on_closeup = any(
                        p.shot_scale == "closeup"
                        and p.start_ms <= (bi.start_ms + bi.duration_ms // 2) < p.end_ms
                        for p in shot_profiles
                    )
                    if on_closeup:
                        adjusted_broll.append(replace(bi, position="fullscreen"))
                        continue
                adjusted_broll.append(bi)
            resolved_broll = tuple(adjusted_broll)
        if resolved_broll:
            broll_cut_boundaries = sorted(
                {
                    *cfr_visual_cuts_ms,
                    *(s for s, _, _, _ in split_windows if 0 < s < effective_duration_ms),
                    *(e for _, e, _, _ in split_windows if 0 < e < effective_duration_ms),
                    *(
                        lc.start_ms
                        for lc in effective_locked_crops
                        if 0 < lc.start_ms < effective_duration_ms
                    ),
                }
            )
            resolved_broll = _align_broll_windows_to_cuts(
                resolved_broll,
                broll_cut_boundaries,
                effective_duration_ms,
                same_angle_seams_ms=same_angle_cfr_seams_ms,
            )
        if (
            resolved_broll
            and active_cfg.auto_match_broll_lut
            and use_real_media
            and isinstance(active_rnd, DefaultV8ClipRenderer)
            and type(active_rnd).render_clip_media is DefaultV8ClipRenderer.render_clip_media
        ):
            from hawedit.v8.color_harmony import (
                ColorHarmonyError,
                generate_reinhard_match_cube_lut,
                sample_video_rgb_keyframes,
            )

            studio_src = (
                effective_proxy_mp4
                if (effective_proxy_mp4 is not None and effective_proxy_mp4.is_file())
                else source_mp4
            )
            try:
                studio_rgb = sample_video_rgb_keyframes(studio_src, count=3)
                matched_broll: list[BRollItem] = []
                for b_idx, bi in enumerate(resolved_broll):
                    if bi.lut_path is not None:
                        matched_broll.append(bi)
                        continue
                    b_rgb = sample_video_rgb_keyframes(bi.path, count=3)
                    cube_path = work_dir / f"broll_match_{b_idx}.cube"
                    generate_reinhard_match_cube_lut(b_rgb, studio_rgb, cube_path)
                    matched_broll.append(replace(bi, lut_path=cube_path))
                resolved_broll = tuple(matched_broll)
            except (ColorHarmonyError, OSError, ValueError) as exc:
                raise V8CompileError(f"B-roll Reinhard CIE-LAB LUT matching failed: {exc}") from exc

        if resolved_broll and isinstance(active_sub, DefaultV8SubtitleRenderer):
            resolved_broll = _guard_top_pip_broll_against_faces(
                resolved_broll,
                face_boxes_ms=active_sub._face_boxes_ms,
                canvas_w=sub_canvas_w,
                canvas_h=sub_canvas_h,
            )

        active_split_windows = list(split_windows)
        active_broll_items = list(resolved_broll)
        _release_dropped_broll_claims(active_broll_items)
        if isinstance(active_rnd, DefaultV8ClipRenderer):
            active_rnd.set_visual_extras(
                b_roll=tuple(active_broll_items),
                assembly_crossfade_ms=32 if semantic_assembly_spans else 0,
                split_screen_windows=tuple(active_split_windows),
            )

        # Prefer stronger hook between V15 LLM Editorial Polish and Story Architect.
        semantic_hook_candidate = (
            semantic_hook_title_ckb.strip() if isinstance(semantic_hook_title_ckb, str) else ""
        )
        polish_hook_candidate = (
            editorial_polish_res.hook_title_ckb.strip()
            if (
                editorial_polish_res is not None
                and isinstance(editorial_polish_res.hook_title_ckb, str)
                and editorial_polish_res.hook_title_ckb.strip()
            )
            else ""
        )
        if semantic_hook_candidate and polish_hook_candidate:
            from hawedit.v8.editorial_polish import should_keep_semantic_hook

            keep_sem_initial = should_keep_semantic_hook(
                semantic_hook_candidate,
                polish_hook_candidate,
                effective_words[:8],
                language=lang_profile.code,
            )
            chosen_hook_ckb = semantic_hook_candidate if keep_sem_initial else polish_hook_candidate
        else:
            keep_sem_initial = bool(semantic_hook_candidate and not polish_hook_candidate)
            chosen_hook_ckb = polish_hook_candidate or semantic_hook_candidate
        chosen_hook_str = chosen_hook_ckb.strip() if isinstance(chosen_hook_ckb, str) else ""
        hook_script_ok = bool(chosen_hook_str) and (
            _ARABIC_KURDISH_RE.search(chosen_hook_str) is not None
            if lang_profile.requires_arabic_script
            else True
        )
        hook_from_semantic = False
        if chosen_hook_str and hook_script_ok:
            hook_from_semantic = bool(
                semantic_hook_candidate
                and chosen_hook_str == semantic_hook_candidate
                and (
                    keep_sem_initial
                    or not (
                        editorial_polish_res is not None and editorial_polish_res.hook_synthesized
                    )
                )
            )
            script = DirectorScript(
                clip_id=script.clip_id,
                hook_title_ckb=chosen_hook_str,
                word_repairs=script.word_repairs,
                cuts=script.cuts,
                camera_moves=script.camera_moves,
                caption_beats=script.caption_beats,
                visual_interrupts=script.visual_interrupts,
                cold_open_span_ms=script.cold_open_span_ms,
            )

        def _card_excluded_windows_ms(hook_title_ckb: str) -> tuple[tuple[int, int], ...]:
            excl: list[tuple[int, int]] = [
                (int(s), int(e)) for s, e, _, _ in split_windows if int(e) > int(s)
            ]
            if active_cfg.show_hook_banner and hook_title_ckb.strip():
                co_h = (
                    active_sub._cold_open_end_ms
                    if isinstance(active_sub, DefaultV8SubtitleRenderer)
                    else co_end_ms
                )
                h_end = (
                    min(effective_duration_ms, max(2_800, int(co_h) + 1_100))
                    if co_h and 0 < int(co_h) < effective_duration_ms
                    else min(effective_duration_ms, 3_000)
                )
                if h_end > 0:
                    excl.append((0, h_end))
            return tuple(excl)

        polish_interrupts: tuple[VisualInterrupt, ...] = (
            tuple(editorial_polish_res.insight_interrupts)
            if (editorial_polish_res is not None and active_cfg.show_cards)
            else ()
        )
        auto_stat_interrupts: tuple[VisualInterrupt, ...] = polish_interrupts
        if (
            use_real_media
            and director is None
            and effective_words
            and active_cfg.show_cards
            and lang_profile.code == "ckb"
        ):
            # Extract stat/insight cards from orthography-repaired words so raw ASR typos
            # (e.g. 'شوێنێکای' -> 'شوێنێکدا') never leak into rendered motion cards.
            repaired_card_sents, _ = repair_kurdish_asr_orthography(
                [Sentence(words=tuple(effective_words), complete=True)]
            )
            card_words = (
                repaired_card_sents[0].words if repaired_card_sents else tuple(effective_words)
            )
            card_excluded_ms = _card_excluded_windows_ms(script.hook_title_ckb)
            raw_auto_stats = extract_kurdish_stat_interrupts(
                card_words,
                duration_ms=effective_duration_ms,
                existing_interrupts=(
                    *script.visual_interrupts,
                    *cue_stat_interrupts,
                    *polish_interrupts,
                ),
                occupied_broll_ms=tuple(
                    (bi.start_ms, bi.start_ms + bi.duration_ms) for bi in resolved_broll
                ),
                excluded_windows_ms=card_excluded_ms,
                max_cards=max(
                    0,
                    2
                    - len(script.visual_interrupts)
                    - len(cue_stat_interrupts)
                    - len(polish_interrupts),
                ),
                min_spacing_ms=5_000,
            )
            routed_stats: list[VisualInterrupt] = []
            for svi in raw_auto_stats:
                mid = (svi.start_ms + svi.end_ms) // 2
                prof = next((p for p in shot_profiles if p.start_ms <= mid < p.end_ms), None)
                if prof is not None and prof.shot_scale == "closeup":
                    if prof.safe_overlay_zone == "chest":
                        routed_stats.append(
                            VisualInterrupt(
                                start_ms=svi.start_ms,
                                end_ms=svi.end_ms,
                                text_ckb=svi.text_ckb,
                                position="chest",
                            )
                        )
                    elif prepared is not None:
                        routed_stats.append(svi)
                else:
                    routed_stats.append(svi)
            auto_stat_interrupts = (*polish_interrupts, *routed_stats)
            if (
                active_cfg.sub_engine in ("hyperframes", "skia")
                and active_cfg.director_backend != "gemini"
                and effective_duration_ms >= 22_000
                and len(script.visual_interrupts)
                + len(cue_stat_interrupts)
                + len(auto_stat_interrupts)
                < 2
            ):
                raw_insights = extract_kurdish_insight_callouts(
                    card_words,
                    duration_ms=effective_duration_ms,
                    existing_interrupts=(
                        *script.visual_interrupts,
                        *cue_stat_interrupts,
                        *auto_stat_interrupts,
                    ),
                    occupied_broll_ms=tuple(
                        (bi.start_ms, bi.start_ms + bi.duration_ms) for bi in resolved_broll
                    ),
                    excluded_windows_ms=card_excluded_ms,
                    max_cards=4,
                    min_spacing_ms=6_000,
                    context_text=script.hook_title_ckb,
                    forbid_generic_kicker=(active_cfg.director_backend != "offline"),
                )
                solo_insights = tuple(
                    vi
                    for vi in raw_insights
                    if not any(s < vi.end_ms and e > vi.start_ms for s, e, _, _ in split_windows)
                )[:1]
                if solo_insights:
                    auto_stat_interrupts = (*auto_stat_interrupts, *solo_insights)
        elif (
            use_real_media
            and director is None
            and effective_words
            and active_cfg.show_cards
            and lang_profile.code == "en"
            and not script.visual_interrupts
            and not cue_stat_interrupts
            and not polish_interrupts
        ):
            card_excluded_ms = _card_excluded_windows_ms(script.hook_title_ckb)
            raw_en_stats = extract_english_stat_interrupts(
                effective_words,
                duration_ms=effective_duration_ms,
                existing_interrupts=(),
                occupied_broll_ms=tuple(
                    (bi.start_ms, bi.start_ms + bi.duration_ms) for bi in resolved_broll
                ),
                excluded_windows_ms=card_excluded_ms,
                max_cards=2,
                min_spacing_ms=5_000,
            )
            routed_en_stats: list[VisualInterrupt] = []
            for svi in raw_en_stats:
                mid = (svi.start_ms + svi.end_ms) // 2
                prof = next((p for p in shot_profiles if p.start_ms <= mid < p.end_ms), None)
                if prof is not None and prof.shot_scale == "closeup":
                    if prof.safe_overlay_zone == "chest":
                        routed_en_stats.append(
                            VisualInterrupt(
                                start_ms=svi.start_ms,
                                end_ms=svi.end_ms,
                                text_ckb=svi.text_ckb,
                                position="chest",
                            )
                        )
                    elif prepared is not None:
                        routed_en_stats.append(svi)
                else:
                    routed_en_stats.append(svi)
            auto_stat_interrupts = tuple(routed_en_stats)

        all_extra_stats = (
            tuple(sorted((*cue_stat_interrupts, *auto_stat_interrupts), key=lambda v: v.start_ms))
            if active_cfg.show_cards
            else ()
        )
        if not active_cfg.show_cards and use_real_media and script.visual_interrupts:
            script = replace(script, visual_interrupts=())
        if all_extra_stats:
            max_vis_cards = max(3, min(6, effective_duration_ms // 35_000))
            merged_vis = sorted(script.visual_interrupts, key=lambda v: v.start_ms)
            for cvi in all_extra_stats:
                if len(merged_vis) >= max_vis_cards:
                    break
                # Rapidly paired contrasting stats (e.g. "15-20%" then "80%") may start slightly
                # before the first card's tail finishes; trim the prior card cleanly 180 ms early
                # instead of silently dropping the second stat card.
                if (
                    merged_vis
                    and cvi.start_ms - merged_vis[-1].start_ms >= 1_500
                    and merged_vis[-1].end_ms + 300 > cvi.start_ms
                ):
                    prev = merged_vis[-1]
                    merged_vis[-1] = VisualInterrupt(
                        start_ms=prev.start_ms,
                        end_ms=cvi.start_ms - 180,
                        text_ckb=prev.text_ckb,
                        position=prev.position,
                    )
                if all(
                    cvi.start_ms >= ex.end_ms + 150 or cvi.end_ms + 150 <= ex.start_ms
                    for ex in merged_vis
                ):
                    merged_vis.append(cvi)
            merged_vis.sort(key=lambda v: v.start_ms)
            if tuple(merged_vis) != script.visual_interrupts:
                script = DirectorScript(
                    clip_id=script.clip_id,
                    hook_title_ckb=script.hook_title_ckb,
                    word_repairs=script.word_repairs,
                    cuts=script.cuts,
                    camera_moves=script.camera_moves,
                    caption_beats=script.caption_beats,
                    visual_interrupts=tuple(merged_vis),
                    cold_open_span_ms=script.cold_open_span_ms,
                )

        # Text-only local LLMs cannot hear the audio; drop speculative Director word_repairs so
        # they never corrupt valid Kurdish grammar, then apply strictly validated V15 editorial
        # polish conservative 1:1 ASR orthography repairs.
        if (
            use_real_media
            and director is None
            and active_cfg.director_backend == "local-omni"
            and _effective_local_modality() == "text"
            and script.word_repairs
        ):
            script = replace(script, word_repairs=())

        if script.word_repairs and effective_words:
            filtered_dir_repairs = _filter_hallucinated_fused_echo_repairs(
                effective_words, script.word_repairs
            )
            if filtered_dir_repairs != script.word_repairs:
                script = replace(script, word_repairs=filtered_dir_repairs)

        if editorial_polish_res is not None and editorial_polish_res.word_repairs:
            # Audio-grounded multi-token repairs (merge/split/delete) preempt overlapping 1:1
            # Director guesses so split compounds like "باخ + لاوەیە -> پاقلاوەیە" never leave
            # orphan trailing tokens (D-424).
            filtered_polish_repairs = _filter_hallucinated_fused_echo_repairs(
                effective_words, editorial_polish_res.word_repairs
            )
            multi_polish = [r for r in filtered_polish_repairs if r.op != "replace"]
            multi_covered = {
                idx for r in multi_polish for idx in range(r.word_index, r.span_end_index + 1)
            }
            kept_director = [
                r
                for r in script.word_repairs
                if all(
                    idx not in multi_covered for idx in range(r.word_index, r.span_end_index + 1)
                )
            ]
            occupied_r = {
                idx
                for r in (*kept_director, *multi_polish)
                for idx in range(r.word_index, r.span_end_index + 1)
            }
            single_polish = [
                r
                for r in filtered_polish_repairs
                if r.op == "replace"
                and all(idx not in occupied_r for idx in range(r.word_index, r.span_end_index + 1))
            ]
            combined_repairs = tuple(
                sorted((*kept_director, *multi_polish, *single_polish), key=lambda r: r.word_index)
            )
            if combined_repairs != script.word_repairs:
                script = replace(script, word_repairs=combined_repairs)

        # Augment multimodal Director repairs with deterministic Sorani spoken-year/number/compound
        # merges ("2000 و 30" -> "2030", "2 سەو پەنجا" -> "250", "سەپتای تڵ" -> "سەبتایتڵ") and
        # orthography fixes on untouched word indices (Sorani/Arabic-script languages only).
        if use_real_media and director is None and effective_words and lang_profile.code == "ckb":
            from hawedit.v8.editorial_polish import (
                repair_kurdish_spoken_numbers_and_compounds,
                repair_kurdish_spoken_years,
            )

            year_repairs_all = repair_kurdish_spoken_years(effective_words)
            compound_repairs_all = repair_kurdish_spoken_numbers_and_compounds(effective_words)
            repaired_sents, _ = repair_kurdish_asr_orthography(
                [Sentence(words=effective_words, complete=True)]
            )
            repaired_ortho = repaired_sents[0].words
            existing_idxs = {
                idx
                for r in script.word_repairs
                for idx in range(r.word_index, r.span_end_index + 1)
            }
            year_repairs = [
                yr
                for yr in year_repairs_all
                if all(
                    idx not in existing_idxs for idx in range(yr.word_index, yr.span_end_index + 1)
                )
            ]
            for yr in year_repairs:
                existing_idxs.update(range(yr.word_index, yr.span_end_index + 1))
            compound_repairs = [
                cr
                for cr in compound_repairs_all
                if all(
                    idx not in existing_idxs for idx in range(cr.word_index, cr.span_end_index + 1)
                )
            ]
            for cr in compound_repairs:
                existing_idxs.update(range(cr.word_index, cr.span_end_index + 1))
            extra_repairs = [
                *year_repairs,
                *compound_repairs,
                *(
                    WordRepair(
                        word_index=idx,
                        original=orig.w,
                        repaired=rep.w,
                        reason="deterministic Sorani ASR orthography repair (D-381)",
                    )
                    for idx, (orig, rep) in enumerate(
                        zip(effective_words, repaired_ortho, strict=True)
                    )
                    if orig.w != rep.w and idx not in existing_idxs
                ),
            ]
            repaired_hook = script.hook_title_ckb
            if repaired_hook and repaired_hook.strip():
                hook_words = tuple(
                    Word(w=tok, start_ms=i * 100, end_ms=(i + 1) * 100, conf=1.0)
                    for i, tok in enumerate(repaired_hook.split())
                )
                hook_sents, _ = repair_kurdish_asr_orthography(
                    [Sentence(words=hook_words, complete=True)]
                )
                repaired_hook = " ".join(w.w for w in hook_sents[0].words)
            if extra_repairs or repaired_hook != script.hook_title_ckb:
                merged_repairs = tuple(
                    sorted((*script.word_repairs, *extra_repairs), key=lambda r: r.word_index)
                )
                script = DirectorScript(
                    clip_id=script.clip_id,
                    hook_title_ckb=repaired_hook,
                    word_repairs=merged_repairs,
                    cuts=script.cuts,
                    camera_moves=script.camera_moves,
                    caption_beats=script.caption_beats,
                    visual_interrupts=script.visual_interrupts,
                    cold_open_span_ms=script.cold_open_span_ms,
                )

        # Ensure every 3-word beat satisfies D-383's <= 14-char limit (whether from raw Director
        # beats, polish repairs, or deterministic repairs) before _run validation.
        if script.caption_beats and effective_words:
            split_initial_beats = _split_overlong_three_word_beats(
                script.caption_beats, effective_words, script.word_repairs
            )
            if split_initial_beats != script.caption_beats:
                script = replace(script, caption_beats=split_initial_beats)

        # Normalize, space out, and guarantee full-clip coverage for text-only LLM caption_beats
        # so Electric Lime power words never bunch in the first 5 s or wash out to '#FFFFFF'.
        if (
            use_real_media
            and director is None
            and active_cfg.director_backend == "local-omni"
            and _effective_local_modality() == "text"
            and effective_words
        ):
            normalized_beats = _normalize_and_spread_caption_beats(
                script.caption_beats, effective_words
            )
            if normalized_beats != script.caption_beats:
                script = replace(script, caption_beats=normalized_beats)

        # Never allow a CaptionBeat to straddle cold_open_end_ms or any non-monotonic AssemblySpan
        # seam (where the next span jumps earlier in source time, causing Editorial IR
        # unordered_token_coverage failures under --export-otio).
        nonmono_breaks_list: list[int] = []
        if co_end_ms is not None and co_end_ms > 0:
            nonmono_breaks_list.append(int(co_end_ms))
        active_spans_for_breaks = (
            prepared.assembly_spans
            if (prepared is not None and prepared.assembly_spans is not None)
            else semantic_assembly_spans
        )
        if active_spans_for_breaks and len(active_spans_for_breaks) >= 2:
            span_cursor_ms = 0
            for sp_idx in range(len(active_spans_for_breaks) - 1):
                sp_cur = active_spans_for_breaks[sp_idx]
                sp_nxt = active_spans_for_breaks[sp_idx + 1]
                span_cursor_ms += sp_cur.duration_ms
                if sp_nxt.source_in_ms < sp_cur.source_out_ms and span_cursor_ms > 0:
                    nonmono_breaks_list.append(span_cursor_ms)
        nonmono_breaks_ms = tuple(sorted(set(nonmono_breaks_list)))
        if nonmono_breaks_ms and script.caption_beats and effective_words:
            split_break_beats = _split_caption_beats_at_breaks(
                script.caption_beats, effective_words, nonmono_breaks_ms
            )
            if split_break_beats != script.caption_beats:
                script = replace(script, caption_beats=split_break_beats)

        # Build forbidden zoom windows (50/50 split-screen + B-roll cutaways +-500 ms +
        # extreme >= 0.34 closeups / no-face) and medium-closeup [0.22, 0.34) <= 1.09x clamp
        # windows so subtle pushes never chop faces or collide with B-roll cuts (D-424).
        forbidden_zoom_list: list[tuple[int, int]] = [
            *((s, e) for s, e, _, _ in split_windows),
            *(
                (
                    max(0, bi.start_ms - 500),
                    min(effective_duration_ms, bi.start_ms + bi.duration_ms + 500),
                )
                for bi in resolved_broll
            ),
        ]
        medium_closeup_zoom_list: list[tuple[int, int]] = []
        src_h_f = (
            float(prepared.source_height)
            if (prepared is not None and prepared.source_height > 0)
            else 0.0
        )
        for prof in shot_profiles:
            if prof.end_ms <= prof.start_ms:
                continue
            if prof.shot_scale == "no_face":
                forbidden_zoom_list.append((prof.start_ms, prof.end_ms))
            elif prof.shot_scale == "closeup":
                has_measured_lc = src_h_f > 0.0 and any(
                    lc.end_ms > prof.start_ms
                    and lc.start_ms < prof.end_ms
                    and lc.face_height_px > 0
                    for lc in effective_locked_crops
                )
                if not has_measured_lc:
                    forbidden_zoom_list.append((prof.start_ms, prof.end_ms))
        if src_h_f > 0.0:
            for lc in effective_locked_crops:
                if lc.end_ms <= lc.start_ms or lc.face_height_px <= 0:
                    continue
                face_share = lc.face_height_px / src_h_f
                if face_share >= 0.34:
                    forbidden_zoom_list.append((lc.start_ms, lc.end_ms))
                elif face_share >= 0.22:
                    medium_closeup_zoom_list.append((lc.start_ms, lc.end_ms))
        forbidden_zoom_windows = tuple(forbidden_zoom_list)
        medium_closeup_zoom_windows = tuple(medium_closeup_zoom_list)

        eff_anchor_y = active_cfg.anchor_y
        if prepared is not None and effective_locked_crops and prepared.source_height > 0:
            cw_a, ch_a = vertical_crop_size(
                prepared.source_width,
                prepared.source_height,
                sub_canvas_w,
                sub_canvas_h,
            )
            eye_ys: list[float] = []
            for lc in effective_locked_crops:
                if lc.face_height_px <= 0:
                    continue
                _, vh_a, top_a = vertical_framing(
                    prepared.source_height, cw_a, ch_a, lc.face_center_y_px, lc.face_height_px
                )
                if vh_a > 0:
                    # Eye line sits ~12% of face height above box center.
                    eye_norm = (lc.face_center_y_px - lc.face_height_px * 0.12 - top_a) / float(
                        vh_a
                    )
                    eye_ys.append(max(0.24, min(0.44, eye_norm)))
            if eye_ys:
                eye_ys.sort()
                eff_anchor_y = eye_ys[len(eye_ys) // 2]

        if use_real_media and director is None:
            pre_moves = (
                _enforce_style_camera_restraint(script.camera_moves, resolved_style)
                if script.camera_moves
                else ()
            )
            if pre_moves:
                pre_moves = snap_camera_moves_to_cuts(
                    pre_moves,
                    cfr_visual_cuts_ms,
                    (),
                    effective_duration_ms,
                    forbidden_windows_ms=forbidden_zoom_windows,
                    require_cut_aligned_exit=True,
                )
                pre_moves = _clamp_medium_closeup_camera_moves(
                    pre_moves, medium_closeup_zoom_windows
                )
            cam_plan_scale_moves = _extract_camera_plan_scale_moves(
                camera_plan_res,
                effective_locked_crops,
                source_height=prepared.source_height if prepared is not None else active_cfg.height,
                duration_ms=effective_duration_ms,
                style=resolved_style,
            )
            if cam_plan_scale_moves or cover_punch_moves:
                pre_moves = _merge_virtual_punch_moves(
                    pre_moves,
                    (*cam_plan_scale_moves, *cover_punch_moves),
                    duration_ms=effective_duration_ms,
                    cfr_cuts_ms=cfr_visual_cuts_ms,
                    forbidden_windows_ms=forbidden_zoom_windows,
                    medium_closeup_windows_ms=medium_closeup_zoom_windows,
                    style=resolved_style,
                )
            if pre_moves != script.camera_moves:
                script = replace(script, camera_moves=pre_moves)

        # When a director emits zero surviving camera moves on a motion-enabled style, add
        # restrained earned moves (>= 80% locked tripod, cut-aligned punch + ending-aligned push).
        if (
            use_real_media
            and director is None
            and resolved_style.allow_camera_moves
            and not script.camera_moves
            and effective_words
        ):
            energy_z = _compute_word_energy_zscores(
                effective_words,
                _get_effective_wav(),
            )
            earned_moves = _clamp_medium_closeup_camera_moves(
                OfflineRestrainedDirector._plan_restrained_camera_moves(
                    words=effective_words,
                    energy_scores=energy_z,
                    duration_ms=effective_duration_ms,
                    shot_cuts_ms=cfr_visual_cuts_ms,
                    jump_cuts_ms=(),
                    forbidden_windows_ms=forbidden_zoom_windows,
                    strict_cut_aligned=True,
                    caption_beats=script.caption_beats,
                ),
                medium_closeup_zoom_windows,
            )
            if earned_moves:
                script = replace(script, camera_moves=earned_moves)

        tracked_overlays: set[Path] = set()
        orig_beats_by_remapped: dict[tuple[CaptionBeat, ...], tuple[CaptionBeat, ...]] = {}
        remapped_beats_set: set[tuple[CaptionBeat, ...]] = set()
        coherence_cache_by_pass1: dict[tuple[WordRepair, ...], tuple[WordRepair, ...]] = {}
        last_coherence_repairs: list[tuple[WordRepair, ...]] = [()]
        last_repair_idx_map: list[dict[int, tuple[int, ...]]] = [{}]
        last_coh_idx_map: list[dict[int, tuple[int, ...]] | None] = [None]
        last_repaired_timings: list[tuple[tuple[int, int], ...]] = [()]

        def _run(
            cur: DirectorScript,
            *,
            reuse_subs: SubtitleArtifact | None = None,
            reuse_clean_base: Path | None = None,
            beats_in_repaired_coords: bool = False,
            prior_repair_idx_map: Mapping[int, tuple[int, ...]] | None = None,
        ) -> tuple[DirectorScript, tuple[Word, ...], str, tuple[int, ...], SubtitleArtifact, Path]:
            input_cur = cur
            # Restore pre-remap beats before validating against effective_words on critique/grill
            # retries; split repairs expand len(repaired) > len(effective_words).
            orig_beats = (
                None if beats_in_repaired_coords else orig_beats_by_remapped.get(cur.caption_beats)
            )
            if orig_beats is not None:
                cur = replace(cur, caption_beats=orig_beats)
            beats_pre_remapped = bool(
                cur.caption_beats
                and (beats_in_repaired_coords or cur.caption_beats in remapped_beats_set)
            )
            if beats_pre_remapped:
                validate_director_script(
                    replace(cur, caption_beats=()),
                    duration_ms=effective_duration_ms,
                    words=effective_words,
                )
            else:
                validate_director_script(
                    cur, duration_ms=effective_duration_ms, words=effective_words
                )
            if use_real_media:
                if cur.cuts:
                    raise V8CompileError(
                        f"DirectorScript.cuts ({len(cur.cuts)} region(s)) are not executed by "
                        "real-media video/audio assembly (strict fail-stop: use silence "
                        "tightening or semantic assembly spans instead)"
                    )
                if cur.cold_open_span_ms is not None:
                    raise V8CompileError(
                        f"DirectorScript.cold_open_span_ms {cur.cold_open_span_ms!r} is not "
                        "executed by real-media video/audio assembly (strict fail-stop: use "
                        "--cold-open or semantic assembly spans instead)"
                    )
            effective_script = cur
            auto_cinema_guards = use_real_media and director is None
            active_forbidden = forbidden_zoom_windows if auto_cinema_guards else ()
            cam_shot_cuts = cfr_visual_cuts_ms if use_real_media else effective_shot_cuts
            cam_jump_cuts = () if use_real_media else effective_jump_cuts
            styled_moves = _enforce_style_camera_restraint(cur.camera_moves, resolved_style)
            if styled_moves and (
                cam_shot_cuts or cam_jump_cuts or active_forbidden or auto_cinema_guards
            ):
                styled_moves = _snap_camera_moves_for_cuts(
                    styled_moves,
                    cam_shot_cuts,
                    cam_jump_cuts,
                    effective_duration_ms,
                    forbidden_windows_ms=active_forbidden,
                    require_cut_aligned_exit=auto_cinema_guards,
                )
            if styled_moves and auto_cinema_guards and medium_closeup_zoom_windows:
                styled_moves = _clamp_medium_closeup_camera_moves(
                    styled_moves, medium_closeup_zoom_windows
                )
            if styled_moves != cur.camera_moves:
                effective_script = DirectorScript(
                    clip_id=cur.clip_id,
                    hook_title_ckb=cur.hook_title_ckb,
                    word_repairs=cur.word_repairs,
                    cuts=cur.cuts,
                    camera_moves=styled_moves,
                    caption_beats=cur.caption_beats,
                    visual_interrupts=cur.visual_interrupts,
                    cold_open_span_ms=cur.cold_open_span_ms,
                )
            if prepared is not None and effective_script.visual_interrupts:
                from hawedit.visual_saliency import solve_overlay_card_placements

                co_end_for_hook = (
                    active_sub._cold_open_end_ms
                    if isinstance(active_sub, DefaultV8SubtitleRenderer)
                    else (
                        co_end_ms
                        if co_end_ms is not None
                        else (
                            effective_script.cold_open_span_ms[1]
                            if effective_script.cold_open_span_ms is not None
                            else None
                        )
                    )
                )
                hook_end_ms = (
                    min(effective_duration_ms, max(2_800, int(co_end_for_hook) + 1_100))
                    if co_end_for_hook and 0 < int(co_end_for_hook) < effective_duration_ms
                    else min(effective_duration_ms, 3_000)
                )
                hook_win = (
                    (0, hook_end_ms)
                    if (active_cfg.show_hook_banner and effective_script.hook_title_ckb)
                    else None
                )
                has_active_end_card = isinstance(active_sub, DefaultV8SubtitleRenderer) and (
                    active_sub._end_card is not None or active_sub._hyperframes_end_card is not None
                )
                end_card_start = (
                    max(0, effective_duration_ms - END_CARD_DURATION_MS)
                    if has_active_end_card
                    else None
                )
                cap_band_y_card = (
                    active_sub._y_center_px
                    if isinstance(active_sub, DefaultV8SubtitleRenderer)
                    else _platform_default_y_center_px(active_cfg.platform_profile, sub_canvas_h)
                )
                cap_band_half_card = max(32, int(round(115.0 * (sub_canvas_h / 1920.0))))
                card_caption_avoid_boxes: tuple[tuple[int, int, int, int], ...] = (
                    (
                        0,
                        effective_duration_ms,
                        max(0, cap_band_y_card - cap_band_half_card),
                        min(sub_canvas_h, cap_band_y_card + cap_band_half_card),
                    ),
                )
                all_broll_wins = tuple(
                    (bi.start_ms, bi.start_ms + bi.duration_ms)
                    for bi in active_broll_items
                    if bi.duration_ms > 0
                )
                placed_vis, _ = solve_overlay_card_placements(
                    effective_script.visual_interrupts,
                    saliency_timeline.protected_regions if saliency_timeline is not None else (),
                    shot_profiles=shot_profiles,
                    locked_crops=effective_locked_crops,
                    source_height=prepared.source_height,
                    source_width=prepared.source_width,
                    canvas_width=sub_canvas_w,
                    canvas_height=sub_canvas_h,
                    split_windows_ms=tuple((s, e) for s, e, _, _ in active_split_windows),
                    fullscreen_broll_windows_ms=tuple(
                        (bi.start_ms, bi.start_ms + bi.duration_ms)
                        for bi in active_broll_items
                        if bi.position == "fullscreen"
                    ),
                    top_pip_broll_windows_ms=tuple(
                        (bi.start_ms, bi.start_ms + bi.duration_ms)
                        for bi in active_broll_items
                        if bi.position == "top_pip"
                    ),
                    blocked_broll_windows_ms=all_broll_wins,
                    caption_avoid_boxes_ms=card_caption_avoid_boxes,
                    hook_window_ms=hook_win,
                    end_card_start_ms=end_card_start,
                    clip_duration_ms=effective_duration_ms,
                    platform_profile=active_cfg.platform_profile,
                )
                if placed_vis != effective_script.visual_interrupts:
                    effective_script = DirectorScript(
                        clip_id=effective_script.clip_id,
                        hook_title_ckb=effective_script.hook_title_ckb,
                        word_repairs=effective_script.word_repairs,
                        cuts=effective_script.cuts,
                        camera_moves=effective_script.camera_moves,
                        caption_beats=effective_script.caption_beats,
                        visual_interrupts=placed_vis,
                        cold_open_span_ms=effective_script.cold_open_span_ms,
                    )
            if effective_script.word_repairs:
                sanitized_repairs = _filter_hallucinated_fused_echo_repairs(
                    effective_words,
                    tuple(_sanitize_word_repair(r) for r in effective_script.word_repairs),
                )
                if sanitized_repairs != effective_script.word_repairs:
                    effective_script = replace(effective_script, word_repairs=sanitized_repairs)
            repaired, repair_idx_map = apply_word_repairs_with_index_map(
                effective_words, effective_script.word_repairs
            )
            # Route cut-to-cut punch_cut moves into native source-resolution crop_filter whenever
            # framing runs on the 0-based post-cut timeline (all semantic assembly & uncut clips),
            # keeping zoompan exclusively for rare supersampled slow_push moves (D-397).
            # Computing camera filters before coherence lets clean-base encoding overlap coherence!
            can_native_punch = (
                use_real_media
                and isinstance(active_rnd, DefaultV8ClipRenderer)
                and not (
                    prepared is not None
                    and prepared.silence_plan is not None
                    and prepared.assembly_spans is None
                )
            )
            if can_native_punch and isinstance(active_rnd, DefaultV8ClipRenderer):
                punch_moves = tuple(
                    m
                    for m in effective_script.camera_moves
                    if m.kind in ("punch_cut", "wide_release")
                )
                zoompan_moves = tuple(
                    m
                    for m in effective_script.camera_moves
                    if m.kind not in ("punch_cut", "wide_release")
                )
                raw_native_punches = extract_native_punch_ins(punch_moves, effective_duration_ms)
                if cfr_seam_cuts_ms and raw_native_punches:
                    seam_snap_set = frozenset(cfr_seam_cuts_ms)
                    native_punches = tuple(
                        (max(1, at_ms - 2) if (at_ms > 2 and at_ms in seam_snap_set) else at_ms, sc)
                        for at_ms, sc in raw_native_punches
                    )
                else:
                    native_punches = raw_native_punches
                active_rnd.set_native_punch_ins(native_punches)
                cam_flt, push_jumps = compile_restrained_camera_filter(
                    effective_duration_ms,
                    zoompan_moves,
                    fps=active_cfg.fps,
                    width=active_cfg.width,
                    height=active_cfg.height,
                    anchor_y=eff_anchor_y,
                    cinema_grade=active_cfg.cinema_grade,
                    shot_cuts_ms=cam_shot_cuts,
                    jump_cuts_ms=cam_jump_cuts,
                    forbidden_windows_ms=active_forbidden,
                    require_cut_aligned_exit=auto_cinema_guards,
                    supersample=True,
                    emit_release_jumps=not auto_cinema_guards,
                )
                cam_jumps = tuple(
                    sorted(
                        {
                            *(
                                m.start_ms
                                for m in punch_moves
                                if m.start_ms > 0 and m.scale_end > CAMERA_MIN_SCALE + 1e-4
                            ),
                            *push_jumps,
                        }
                    )
                )
            else:
                if isinstance(active_rnd, DefaultV8ClipRenderer):
                    active_rnd.set_native_punch_ins(())
                cam_flt, cam_jumps = compile_restrained_camera_filter(
                    effective_duration_ms,
                    effective_script.camera_moves,
                    fps=active_cfg.fps,
                    width=active_cfg.width,
                    height=active_cfg.height,
                    anchor_y=eff_anchor_y,
                    cinema_grade=active_cfg.cinema_grade,
                    shot_cuts_ms=cam_shot_cuts,
                    jump_cuts_ms=cam_jump_cuts,
                    forbidden_windows_ms=active_forbidden,
                    require_cut_aligned_exit=auto_cinema_guards,
                    supersample=use_real_media,
                    emit_release_jumps=not auto_cinema_guards,
                )

            coherence_applied = False
            pass1_key = effective_script.word_repairs
            need_coherence = (
                use_real_media
                and director is None
                and lang_profile.code == "ckb"
                and active_cfg.director_backend == "gemini"
                and not active_cfg.confidential
                and active_cfg.enable_coherence_pass
                and len(repaired) >= 8
                and pass1_key not in coherence_cache_by_pass1
            )
            overlap_coherence_with_base = (
                need_coherence
                and reuse_clean_base is None
                and reuse_subs is None
                and isinstance(active_rnd, DefaultV8ClipRenderer)
                and active_cfg.keep_clean_base
                and active_cfg.sub_engine != "libass"
                and active_cfg.crf_override is None
                and type(active_rnd).render_clip_media is DefaultV8ClipRenderer.render_clip_media
            )
            early_render_pool: ThreadPoolExecutor | None = None
            early_base_fut: Any = None
            early_clean_base_path: Path | None = None
            try:
                if overlap_coherence_with_base and isinstance(active_rnd, DefaultV8ClipRenderer):
                    from hawedit.v8.editorial_polish import (
                        EditorialPolishError,
                        audit_sorani_coherence_ckb,
                    )

                    # Finalize cards (for clean-base pop SFX) before starting clean-base encode.
                    if active_cfg.show_cards and effective_script.visual_interrupts:
                        pre_grounded_vis = _validate_grounded_cards(
                            effective_script.visual_interrupts,
                            style=resolved_style,
                            source_words=(*effective_words, *repaired),
                            rtl_script=lang_profile.is_rtl,
                        )
                        if pre_grounded_vis != effective_script.visual_interrupts:
                            effective_script = replace(
                                effective_script, visual_interrupts=pre_grounded_vis
                            )
                    if (
                        active_cfg.show_cards
                        and effective_script.visual_interrupts
                        and active_broll_items
                    ):
                        pre_top_pip_wins = tuple(
                            (bi.start_ms, bi.start_ms + bi.duration_ms)
                            for bi in active_broll_items
                            if bi.position == "top_pip"
                        )
                        if pre_top_pip_wins:
                            pre_no_pip = tuple(
                                vi
                                for vi in effective_script.visual_interrupts
                                if not (
                                    vi.position in ("top", "upper_left", "upper_right")
                                    and any(
                                        s < vi.end_ms and e > vi.start_ms
                                        for s, e in pre_top_pip_wins
                                    )
                                )
                            )
                            if pre_no_pip != effective_script.visual_interrupts:
                                effective_script = replace(
                                    effective_script, visual_interrupts=pre_no_pip
                                )
                    early_clean_base_path = output_mp4.with_name(
                        f"{effective_script.clip_id}.v8.clean.mp4"
                    )
                    early_render_pool = ThreadPoolExecutor(max_workers=2)
                    coh_fut = early_render_pool.submit(
                        audit_sorani_coherence_ckb,
                        repaired,
                        backend="gemini",
                        model_id=active_cfg.fast_model,
                    )
                    early_base_fut = early_render_pool.submit(
                        active_rnd.render_clean_base_media,
                        source_mp4=source_mp4,
                        clip_in_ms=clip_in_ms,
                        clip_out_ms=clip_out_ms,
                        script=effective_script,
                        words=repaired,
                        camera_filter=cam_flt,
                        camera_jump_cuts_ms=cam_jumps,
                        locked_crops=render_locked_crops,
                        clean_base_mp4=early_clean_base_path,
                        config=active_cfg,
                        sub_engine=active_cfg.sub_engine,
                    )
                    try:
                        coherence_repairs = coh_fut.result()
                    except EditorialPolishError as exc:
                        raise V8CompileError(
                            f"Sorani post-repair coherence audit failed: {exc}"
                        ) from exc
                    coherence_cache_by_pass1[pass1_key] = coherence_repairs
                elif need_coherence:
                    from hawedit.v8.editorial_polish import (
                        EditorialPolishError,
                        audit_sorani_coherence_ckb,
                    )

                    try:
                        coherence_repairs = audit_sorani_coherence_ckb(
                            repaired,
                            backend="gemini",
                            model_id=active_cfg.fast_model,
                        )
                    except EditorialPolishError as exc:
                        raise V8CompileError(
                            f"Sorani post-repair coherence audit failed: {exc}"
                        ) from exc
                    coherence_cache_by_pass1[pass1_key] = coherence_repairs
                cached_coh = coherence_cache_by_pass1.get(pass1_key, ())
                last_coherence_repairs[0] = ()
                coh_to_final_map: dict[int, tuple[int, ...]] | None = None
                if cached_coh:
                    valid_coh = _filter_hallucinated_fused_echo_repairs(
                        repaired,
                        tuple(
                            r
                            for r in cached_coh
                            if 0 <= r.word_index <= r.span_end_index < len(repaired)
                        ),
                    )
                    if valid_coh:
                        repaired, coh_idx_map = apply_word_repairs_with_index_map(
                            repaired, valid_coh
                        )
                        repair_idx_map = {
                            orig_i: tuple(
                                dict.fromkeys(
                                    dst for mid in mids for dst in coh_idx_map.get(mid, ())
                                )
                            )
                            for orig_i, mids in repair_idx_map.items()
                        }
                        coh_to_final_map = dict(coh_idx_map)
                        last_coherence_repairs[0] = valid_coh
                        coherence_applied = True
                stutter_deduped = False
                if lang_profile.code == "ckb" and len(repaired) >= 2:
                    dedup_hb: tuple[int, ...] = (
                        active_sub._hard_breaks_ms
                        if isinstance(active_sub, DefaultV8SubtitleRenderer)
                        else ((co_end_ms,) if co_end_ms is not None and co_end_ms > 0 else ())
                    )
                    deduped_words, dedup_idx_map = dedup_proclitic_stutter_words_with_index_map(
                        repaired, hard_breaks_ms=dedup_hb
                    )
                    if len(deduped_words) < len(repaired):
                        # Map pre-dedup indices to canonical post-dedup indices so caption_beats and
                        # .words.json stay in exact 1:1 token parity with .v8.srt (Bit 3).
                        repair_idx_map = {
                            orig_i: tuple(
                                dict.fromkeys(
                                    dst for mid in mids for dst in dedup_idx_map.get(mid, ())
                                )
                            )
                            for orig_i, mids in repair_idx_map.items()
                        }
                        if coh_to_final_map is not None:
                            coh_to_final_map = {
                                c_i: tuple(
                                    dict.fromkeys(
                                        dst for mid in mids for dst in dedup_idx_map.get(mid, ())
                                    )
                                )
                                for c_i, mids in coh_to_final_map.items()
                            }
                        repaired = deduped_words
                        stutter_deduped = True
                laughter_stripped = False
                if len(repaired) >= 2:
                    clean_laugh_words, laugh_idx_map = strip_laughter_tokens_with_index_map(
                        repaired, language=lang_profile.code
                    )
                    if len(clean_laugh_words) < len(repaired):
                        repair_idx_map = {
                            orig_i: tuple(
                                dict.fromkeys(
                                    dst for mid in mids for dst in laugh_idx_map.get(mid, ())
                                )
                            )
                            for orig_i, mids in repair_idx_map.items()
                        }
                        if coh_to_final_map is not None:
                            coh_to_final_map = {
                                c_i: tuple(
                                    dict.fromkeys(
                                        dst for mid in mids for dst in laugh_idx_map.get(mid, ())
                                    )
                                )
                                for c_i, mids in coh_to_final_map.items()
                            }
                        repaired = clean_laugh_words
                        laughter_stripped = True
                last_repair_idx_map[0] = repair_idx_map
                last_coh_idx_map[0] = coh_to_final_map
                if beats_pre_remapped:
                    if (
                        beats_in_repaired_coords
                        and prior_repair_idx_map is not None
                        and dict(prior_repair_idx_map) != repair_idx_map
                    ):
                        prior_to_orig: dict[int, list[int]] = {}
                        for o_idx, p_idxs in prior_repair_idx_map.items():
                            for p_i in p_idxs:
                                prior_to_orig.setdefault(p_i, []).append(o_idx)
                        prior_word_count = max(prior_to_orig, default=-1) + 1
                        all_prior_in_bounds = all(
                            0 <= idx < prior_word_count
                            for b in effective_script.caption_beats
                            for idx in b.word_indices
                        ) and all(
                            b.power_word_index is None or 0 <= b.power_word_index < prior_word_count
                            for b in effective_script.caption_beats
                        )
                        if all_prior_in_bounds:
                            prior_to_new: dict[int, tuple[int, ...]] = {
                                p_i: tuple(
                                    dict.fromkeys(
                                        n_i
                                        for o_i in sorted(o_list)
                                        for n_i in repair_idx_map.get(o_i, ())
                                    )
                                )
                                for p_i, o_list in prior_to_orig.items()
                            }
                            effective_script = replace(
                                effective_script,
                                caption_beats=remap_caption_beats_after_repairs(
                                    effective_script.caption_beats,
                                    prior_to_new,
                                    len(repaired),
                                    repaired_words=repaired,
                                ),
                            )
                    split_pre_beats = _split_overlong_three_word_beats(
                        effective_script.caption_beats, repaired
                    )
                    if nonmono_breaks_ms:
                        split_pre_beats = _split_caption_beats_at_breaks(
                            split_pre_beats, repaired, nonmono_breaks_ms
                        )
                    if split_pre_beats != effective_script.caption_beats:
                        effective_script = replace(effective_script, caption_beats=split_pre_beats)
                    validate_director_script(
                        DirectorScript(
                            clip_id=effective_script.clip_id,
                            hook_title_ckb=effective_script.hook_title_ckb,
                            caption_beats=effective_script.caption_beats,
                        ),
                        duration_ms=effective_duration_ms,
                        words=repaired,
                    )
                    remapped_beats_set.add(effective_script.caption_beats)
                elif (
                    bool(effective_script.word_repairs)
                    or coherence_applied
                    or stutter_deduped
                    or laughter_stripped
                ) and effective_script.caption_beats:
                    pre_remap_beats = effective_script.caption_beats
                    remapped_beats = remap_caption_beats_after_repairs(
                        pre_remap_beats,
                        repair_idx_map,
                        len(repaired),
                        repaired_words=repaired,
                    )
                    if nonmono_breaks_ms:
                        remapped_beats = _split_caption_beats_at_breaks(
                            remapped_beats, repaired, nonmono_breaks_ms
                        )
                    orig_beats_by_remapped[remapped_beats] = pre_remap_beats
                    effective_script = replace(effective_script, caption_beats=remapped_beats)
                elif nonmono_breaks_ms and effective_script.caption_beats and repaired:
                    split_run_beats = _split_caption_beats_at_breaks(
                        effective_script.caption_beats, repaired, nonmono_breaks_ms
                    )
                    if split_run_beats != effective_script.caption_beats:
                        effective_script = replace(effective_script, caption_beats=split_run_beats)
                if active_cfg.show_cards and effective_script.visual_interrupts:
                    grounded_vis = _validate_grounded_cards(
                        effective_script.visual_interrupts,
                        style=resolved_style,
                        source_words=(*effective_words, *repaired),
                        rtl_script=lang_profile.is_rtl,
                    )
                    if grounded_vis != effective_script.visual_interrupts:
                        effective_script = replace(effective_script, visual_interrupts=grounded_vis)
                if (
                    use_real_media
                    and director is None
                    and prepared is not None
                    and lang_profile.code == "ckb"
                    and active_cfg.director_backend != "gemini"
                    and active_cfg.show_cards
                    and not effective_script.visual_interrupts
                    and effective_duration_ms >= 22_000
                    and active_cfg.sub_engine in ("hyperframes", "skia")
                    and repaired
                ):
                    from hawedit.visual_saliency import solve_overlay_card_placements

                    fb_raw = extract_kurdish_insight_callouts(
                        repaired,
                        duration_ms=effective_duration_ms,
                        occupied_broll_ms=tuple(
                            (bi.start_ms, bi.start_ms + bi.duration_ms) for bi in active_broll_items
                        ),
                        excluded_windows_ms=_card_excluded_windows_ms(
                            effective_script.hook_title_ckb
                        ),
                        max_cards=4,
                        min_spacing_ms=5_000,
                        context_text=effective_script.hook_title_ckb,
                        forbid_generic_kicker=(active_cfg.director_backend != "offline"),
                    )
                    fb_solo = tuple(
                        vi
                        for vi in fb_raw
                        if not any(
                            s < vi.end_ms and e > vi.start_ms for s, e, _, _ in active_split_windows
                        )
                    )
                    if fb_solo:
                        co_fb = (
                            active_sub._cold_open_end_ms
                            if isinstance(active_sub, DefaultV8SubtitleRenderer)
                            else co_end_ms
                        )
                        hook_end_fb = (
                            min(effective_duration_ms, max(2_800, int(co_fb) + 1_100))
                            if co_fb and 0 < int(co_fb) < effective_duration_ms
                            else min(effective_duration_ms, 3_000)
                        )
                        hook_win_fb = (
                            (0, hook_end_fb)
                            if (active_cfg.show_hook_banner and effective_script.hook_title_ckb)
                            else None
                        )
                        has_ec_fb = isinstance(active_sub, DefaultV8SubtitleRenderer) and (
                            active_sub._end_card is not None
                            or active_sub._hyperframes_end_card is not None
                        )
                        ec_start_fb = (
                            max(0, effective_duration_ms - END_CARD_DURATION_MS)
                            if has_ec_fb
                            else None
                        )
                        fb_cap_y = (
                            active_sub._y_center_px
                            if isinstance(active_sub, DefaultV8SubtitleRenderer)
                            else _platform_default_y_center_px(
                                active_cfg.platform_profile, sub_canvas_h
                            )
                        )
                        fb_cap_half = max(32, int(round(115.0 * (sub_canvas_h / 1920.0))))
                        fb_placed, _ = solve_overlay_card_placements(
                            fb_solo,
                            saliency_timeline.protected_regions
                            if saliency_timeline is not None
                            else (),
                            shot_profiles=shot_profiles,
                            locked_crops=effective_locked_crops,
                            source_height=prepared.source_height,
                            source_width=prepared.source_width,
                            canvas_width=sub_canvas_w,
                            canvas_height=sub_canvas_h,
                            split_windows_ms=tuple((s, e) for s, e, _, _ in active_split_windows),
                            fullscreen_broll_windows_ms=tuple(
                                (bi.start_ms, bi.start_ms + bi.duration_ms)
                                for bi in active_broll_items
                                if bi.position == "fullscreen"
                            ),
                            top_pip_broll_windows_ms=tuple(
                                (bi.start_ms, bi.start_ms + bi.duration_ms)
                                for bi in active_broll_items
                                if bi.position == "top_pip"
                            ),
                            blocked_broll_windows_ms=tuple(
                                (bi.start_ms, bi.start_ms + bi.duration_ms)
                                for bi in active_broll_items
                                if bi.duration_ms > 0
                            ),
                            caption_avoid_boxes_ms=(
                                (
                                    0,
                                    effective_duration_ms,
                                    max(0, fb_cap_y - fb_cap_half),
                                    min(sub_canvas_h, fb_cap_y + fb_cap_half),
                                ),
                            ),
                            hook_window_ms=hook_win_fb,
                            end_card_start_ms=ec_start_fb,
                            clip_duration_ms=effective_duration_ms,
                            platform_profile=active_cfg.platform_profile,
                        )
                        fb_grounded = _validate_grounded_cards(
                            fb_placed[:1],
                            style=resolved_style,
                            source_words=(*effective_words, *repaired),
                            rtl_script=lang_profile.is_rtl,
                        )
                        if fb_grounded:
                            effective_script = replace(
                                effective_script, visual_interrupts=fb_grounded
                            )
                if (
                    active_cfg.show_cards
                    and effective_script.visual_interrupts
                    and active_broll_items
                ):
                    top_pip_wins = tuple(
                        (bi.start_ms, bi.start_ms + bi.duration_ms)
                        for bi in active_broll_items
                        if bi.position == "top_pip"
                    )
                    if top_pip_wins:
                        no_pip_clash = tuple(
                            vi
                            for vi in effective_script.visual_interrupts
                            if not (
                                vi.position in ("top", "upper_left", "upper_right")
                                and any(s < vi.end_ms and e > vi.start_ms for s, e in top_pip_wins)
                            )
                        )
                        if no_pip_clash != effective_script.visual_interrupts:
                            effective_script = replace(
                                effective_script, visual_interrupts=no_pip_clash
                            )
                polish_owns_hook = bool(
                    editorial_polish_res is not None
                    and editorial_polish_res.hook_synthesized
                    and effective_script.hook_title_ckb.strip()
                )
                if (
                    polish_owns_hook
                    and semantic_hook_candidate
                    and use_real_media
                    and director is None
                ):
                    from hawedit.v8.editorial_polish import should_keep_semantic_hook

                    if should_keep_semantic_hook(
                        semantic_hook_candidate,
                        effective_script.hook_title_ckb.strip(),
                        repaired[:8],
                        language=lang_profile.code,
                    ):
                        effective_script = replace(
                            effective_script, hook_title_ckb=semantic_hook_candidate
                        )
                        polish_owns_hook = False
                if use_real_media and director is None and not polish_owns_hook:
                    from hawedit.v8.editorial_polish import is_echo_or_weak_hook

                    cur_hook_text = effective_script.hook_title_ckb.strip()
                    cur_script_ok = bool(cur_hook_text) and (
                        _ARABIC_KURDISH_RE.search(cur_hook_text) is not None
                        if lang_profile.requires_arabic_script
                        else True
                    )
                    is_weak_echo, _weak_reason = (
                        is_echo_or_weak_hook(
                            cur_hook_text, repaired[:8], language=lang_profile.code
                        )
                        if cur_script_ok
                        else (True, "empty_or_invalid_script")
                    )
                    preserve_curiosity_hook = bool(
                        cur_script_ok
                        and not is_weak_echo
                        and len(cur_hook_text.split()) <= 9
                        and (
                            hook_from_semantic
                            or (
                                bool(semantic_hook_candidate)
                                and cur_hook_text == semantic_hook_candidate
                            )
                            or lang_profile.code != "ckb"
                        )
                    )
                    if not preserve_curiosity_hook:
                        # Prefer non-echo Story Architect hook before _source_quote_hook fallback.
                        sem_script_ok = bool(semantic_hook_candidate) and (
                            _ARABIC_KURDISH_RE.search(semantic_hook_candidate) is not None
                            if lang_profile.requires_arabic_script
                            else True
                        )
                        sem_weak_echo = (
                            is_echo_or_weak_hook(
                                semantic_hook_candidate, repaired[:8], language=lang_profile.code
                            )[0]
                            if sem_script_ok
                            else True
                        )
                        if (
                            sem_script_ok
                            and not sem_weak_echo
                            and len(semantic_hook_candidate.split()) <= 9
                        ):
                            effective_script = replace(
                                effective_script, hook_title_ckb=semantic_hook_candidate
                            )
                        elif lang_profile.code != "ckb":
                            if not cur_script_ok and active_cfg.show_hook_banner and repaired:
                                fallback_hook = " ".join(w.w for w in repaired[:6]).strip()
                                effective_script = replace(
                                    effective_script, hook_title_ckb=fallback_hook
                                )
                        else:
                            hook_words = tuple(
                                word
                                for word in repaired
                                if not any(
                                    cut.start_ms <= word.start_ms < cut.end_ms
                                    for cut in effective_script.cuts
                                )
                            )
                            grounded_hook = _source_quote_hook(
                                effective_script.hook_title_ckb,
                                clip_words,
                                retained_words=hook_words,
                            )
                            if not grounded_hook:
                                grounded_hook = _source_quote_hook(
                                    effective_script.hook_title_ckb, hook_words
                                )
                            if grounded_hook:
                                effective_script = replace(
                                    effective_script, hook_title_ckb=grounded_hook
                                )
                            elif active_cfg.show_hook_banner:
                                raise ReelQualityError(
                                    f"No complete grounded Sorani headline for {clip_id}"
                                )
                if lang_profile.code != "ckb" and len(effective_script.hook_title_ckb.split()) > 9:
                    from hawedit.v8.editorial_polish import is_echo_or_weak_hook

                    cur_long_hook = effective_script.hook_title_ckb.strip()
                    sem_short_ok = (
                        bool(semantic_hook_candidate)
                        and len(semantic_hook_candidate.split()) <= 9
                        and not is_echo_or_weak_hook(
                            semantic_hook_candidate, repaired[:8], language=lang_profile.code
                        )[0]
                    )
                    if sem_short_ok:
                        effective_script = replace(
                            effective_script, hook_title_ckb=semantic_hook_candidate
                        )
                    else:
                        condensed_hook = _condense_long_hook_headline(
                            cur_long_hook,
                            dangling_conjunctions=lang_profile.dangling_conjunctions,
                        )
                        if condensed_hook:
                            effective_script = replace(
                                effective_script, hook_title_ckb=condensed_hook
                            )
                if isinstance(active_sub, DefaultV8SubtitleRenderer):
                    active_sub.set_broll_boxes(active_broll_items)
                    if (
                        prepared is not None
                        and active_cfg.show_hook_banner
                        and effective_script.hook_title_ckb.strip()
                        and not any(s < 2_400 and e > 0 for s, e, _, _ in active_split_windows)
                    ):
                        raw_hy = (
                            1030.0
                            if (
                                prepared.source_height > 0
                                and any(
                                    c.start_ms < 2_400
                                    and c.end_ms > 0
                                    and c.face_height_px > 0
                                    and (c.face_height_px / float(prepared.source_height)) >= 0.22
                                    for c in effective_locked_crops
                                )
                            )
                            else 140.0
                        )
                        active_sub.set_hook_y_top_px(
                            _resolve_safe_hook_y_top_px(
                                raw_hy,
                                hook_text=effective_script.hook_title_ckb,
                                caption_y_center_px=active_sub._y_center_px,
                                face_boxes_ms=active_sub._face_boxes_ms,
                                platform_profile=active_cfg.platform_profile,
                                canvas_h=sub_canvas_h,
                            )
                        )
                if reuse_subs is not None and (
                    effective_script.visual_interrupts != input_cur.visual_interrupts
                    or effective_script.hook_title_ckb != input_cur.hook_title_ckb
                    or effective_script.word_repairs != input_cur.word_repairs
                    or effective_script.caption_beats != input_cur.caption_beats
                ):
                    reuse_subs = None
                cur_repaired_timings = tuple((w.start_ms, w.end_ms) for w in repaired)
                has_music_ducking = (
                    active_cfg.music_mood != "none"
                    or active_cfg.music_stem_path is not None
                    or active_cfg.music_stem_dir is not None
                )
                if reuse_clean_base is not None and (
                    effective_script.visual_interrupts != input_cur.visual_interrupts
                    or (
                        has_music_ducking
                        and last_repaired_timings[0]
                        and cur_repaired_timings != last_repaired_timings[0]
                    )
                ):
                    reuse_clean_base = None
                eff_composite_gpu = (
                    active_rnd._gpu_index
                    if (
                        isinstance(active_rnd, DefaultV8ClipRenderer)
                        and active_rnd._gpu_index is not None
                    )
                    else active_cfg.gpu_index
                )
                if early_render_pool is not None and early_base_fut is not None:
                    sub_fut = early_render_pool.submit(
                        active_sub.render_subtitles,
                        words=repaired,
                        script=effective_script,
                        clip_duration_ms=effective_duration_ms,
                        out_dir=out_dir,
                        engine=active_cfg.sub_engine,
                    )
                    sub_art = sub_fut.result()
                    if sub_art.overlay_path is not None:
                        tracked_overlays.add(sub_art.overlay_path)
                    base_mp4 = early_base_fut.result()
                    if sub_art.overlay_path is None:
                        raise V8CompileError(
                            f"Overlapped clean-base render requires subtitle overlay for "
                            f"{active_cfg.sub_engine!r}"
                        )
                    render_gate_early = (
                        active_cfg._render_semaphore
                        if active_cfg._render_semaphore is not None
                        else nullcontext()
                    )
                    with render_gate_early:
                        rendered = composite_subtitle_overlay_onto_clean_base(
                            base_mp4,
                            sub_art.overlay_path,
                            output_mp4,
                            encoder=active_cfg.encoder,
                            crf=20 if active_cfg.deliverable else 23,
                            fps=active_cfg.fps,
                            deliverable=active_cfg.deliverable,
                            ffmpeg=active_cfg.ffmpeg,
                            gpu_index=eff_composite_gpu,
                        )
                elif (
                    reuse_clean_base is not None
                    and reuse_clean_base.is_file()
                    and reuse_clean_base.stat().st_size > 0
                    and active_cfg.sub_engine != "libass"
                    and isinstance(active_rnd, DefaultV8ClipRenderer)
                    and type(active_rnd).render_clip_media
                    is DefaultV8ClipRenderer.render_clip_media
                ):
                    sub_art = (
                        reuse_subs
                        if reuse_subs is not None
                        else active_sub.render_subtitles(
                            words=repaired,
                            script=effective_script,
                            clip_duration_ms=effective_duration_ms,
                            out_dir=out_dir,
                            engine=active_cfg.sub_engine,
                        )
                    )
                    if use_real_media and sub_art.overlay_path is not None:
                        tracked_overlays.add(sub_art.overlay_path)
                    if sub_art.overlay_path is None:
                        raise V8CompileError(
                            f"Clean-base reuse requires subtitle overlay for "
                            f"{active_cfg.sub_engine!r}"
                        )
                    render_gate_reuse = (
                        active_cfg._render_semaphore
                        if active_cfg._render_semaphore is not None
                        else nullcontext()
                    )
                    with render_gate_reuse:
                        rendered = composite_subtitle_overlay_onto_clean_base(
                            reuse_clean_base,
                            sub_art.overlay_path,
                            output_mp4,
                            encoder=active_cfg.encoder,
                            crf=20 if active_cfg.deliverable else 23,
                            fps=active_cfg.fps,
                            deliverable=active_cfg.deliverable,
                            ffmpeg=active_cfg.ffmpeg,
                            gpu_index=eff_composite_gpu,
                        )
                else:
                    can_overlap_clean_base = (
                        use_real_media
                        and reuse_subs is None
                        and isinstance(active_rnd, DefaultV8ClipRenderer)
                        and active_cfg.keep_clean_base
                        and active_cfg.sub_engine != "libass"
                        and active_cfg.crf_override is None
                        and type(active_rnd).render_clip_media
                        is DefaultV8ClipRenderer.render_clip_media
                    )
                    if can_overlap_clean_base and isinstance(active_rnd, DefaultV8ClipRenderer):
                        clean_base_path = output_mp4.with_name(
                            f"{effective_script.clip_id}.v8.clean.mp4"
                        )
                        with ThreadPoolExecutor(max_workers=2) as render_pool:
                            sub_fut = render_pool.submit(
                                active_sub.render_subtitles,
                                words=repaired,
                                script=effective_script,
                                clip_duration_ms=effective_duration_ms,
                                out_dir=out_dir,
                                engine=active_cfg.sub_engine,
                            )
                            base_fut = render_pool.submit(
                                active_rnd.render_clean_base_media,
                                source_mp4=source_mp4,
                                clip_in_ms=clip_in_ms,
                                clip_out_ms=clip_out_ms,
                                script=effective_script,
                                words=repaired,
                                camera_filter=cam_flt,
                                camera_jump_cuts_ms=cam_jumps,
                                locked_crops=render_locked_crops,
                                clean_base_mp4=clean_base_path,
                                config=active_cfg,
                                sub_engine=active_cfg.sub_engine,
                            )
                            sub_art = sub_fut.result()
                            if sub_art.overlay_path is not None:
                                tracked_overlays.add(sub_art.overlay_path)
                            base_mp4 = base_fut.result()
                        if sub_art.overlay_path is None:
                            raise V8CompileError(
                                f"Overlapped clean-base render requires subtitle overlay for "
                                f"{active_cfg.sub_engine!r}"
                            )
                        render_gate_ov = (
                            active_cfg._render_semaphore
                            if active_cfg._render_semaphore is not None
                            else nullcontext()
                        )
                        with render_gate_ov:
                            rendered = composite_subtitle_overlay_onto_clean_base(
                                base_mp4,
                                sub_art.overlay_path,
                                output_mp4,
                                encoder=active_cfg.encoder,
                                crf=20 if active_cfg.deliverable else 23,
                                fps=active_cfg.fps,
                                deliverable=active_cfg.deliverable,
                                ffmpeg=active_cfg.ffmpeg,
                                gpu_index=eff_composite_gpu,
                            )
                    else:
                        sub_art = (
                            reuse_subs
                            if reuse_subs is not None
                            else active_sub.render_subtitles(
                                words=repaired,
                                script=effective_script,
                                clip_duration_ms=effective_duration_ms,
                                out_dir=out_dir,
                                engine=active_cfg.sub_engine,
                            )
                        )
                        if use_real_media and sub_art.overlay_path is not None:
                            tracked_overlays.add(sub_art.overlay_path)
                        rendered = active_rnd.render_clip_media(
                            source_mp4=source_mp4,
                            clip_in_ms=clip_in_ms,
                            clip_out_ms=clip_out_ms,
                            script=effective_script,
                            words=repaired,
                            camera_filter=cam_flt,
                            camera_jump_cuts_ms=cam_jumps,
                            subtitles=sub_art,
                            locked_crops=render_locked_crops,
                            output_mp4=output_mp4,
                            config=active_cfg,
                        )
            except BaseException:
                if early_render_pool is not None:
                    early_render_pool.shutdown(wait=True)
                    early_render_pool = None
                if early_clean_base_path is not None:
                    early_clean_base_path.unlink(missing_ok=True)
                raise
            finally:
                if early_render_pool is not None:
                    early_render_pool.shutdown(wait=True)
            last_repaired_timings[0] = cur_repaired_timings
            write_text_atomic(script_path, effective_script.to_json(indent=2) + "\n")
            return effective_script, repaired, cam_flt, cam_jumps, sub_art, rendered

        grill_path = out_dir / f"{clip_id}.grill.json"

        def _enrich_grill_telemetry(
            rep: VideoGrillReport,
            cur_script: DirectorScript | None,
        ) -> VideoGrillReport:
            micro_frags = (
                sum(1 for sp in prepared.assembly_spans if sp.duration_ms < 1_100)
                if (prepared is not None and prepared.assembly_spans)
                else 0
            )
            active_cam_moves = (
                sum(1 for m in cur_script.camera_moves if m.kind != "locked")
                if cur_script is not None
                else 0
            )
            moving_cam_ms = (
                sum(m.end_ms - m.start_ms for m in cur_script.camera_moves if m.is_moving)
                if cur_script is not None
                else 0
            )
            moving_cam_pct = round(100.0 * moving_cam_ms / max(1, effective_duration_ms), 2)
            vlm_used = visual_groundings.models_used if visual_groundings is not None else ()
            if active_cfg.enable_mirage_qa and "cactus/mirage" not in vlm_used:
                vlm_used = (*vlm_used, "cactus/mirage")
            multi_rep_count = (
                sum(1 for r in cur_script.word_repairs if r.op != "replace")
                if cur_script is not None
                else 0
            )
            sr_rep = (
                active_rnd.last_speech_rescue_report
                if isinstance(active_rnd, DefaultV8ClipRenderer)
                else None
            )
            sr_lbl = sr_rep.action_taken if sr_rep is not None else None
            eff_lut = active_cfg.lut_path or resolved_style.lut_path
            lut_lbl = (
                active_rnd.last_lut_applied
                if isinstance(active_rnd, DefaultV8ClipRenderer)
                else (eff_lut.name if eff_lut is not None else None)
            )
            return replace(
                rep,
                micro_fragment_count=micro_frags,
                broll_count=len(active_broll_items),
                visual_beat_count=len(active_broll_items)
                + (len(cur_script.visual_interrupts) if cur_script is not None else 0),
                active_camera_moves=active_cam_moves,
                moving_camera_pct=moving_cam_pct,
                vlm_models_used=vlm_used,
                mirage_broll_rejections=mirage_broll_stats.get("rejected", 0),
                multi_token_repairs_applied=multi_rep_count,
                speech_rescue=sr_lbl,
                lut_applied=lut_lbl,
            )

        def _grill(
            cur_mp4: Path,
            cur_words: Sequence[Word] = (),
            cur_script: DirectorScript | None = None,
            cur_subs: SubtitleArtifact | None = None,
        ) -> VideoGrillReport | None:
            if not active_cfg.enable_grill:
                return None
            if video_griller is not None:
                report = video_griller(cur_mp4)
            elif use_real_media:
                base_max_sil = 1.50 if semantic_assembly_spans else 0.48
                max_sil = (
                    max(base_max_sil, active_cfg.silence_threshold_ms / 1000.0)
                    if active_cfg.silence_threshold_ms > 0
                    else base_max_sil
                )
                sub_chunks: tuple[Any, ...] = ()
                if cur_subs is not None and cur_subs.chunks:
                    # Measure the exact chunks burned on screen (zero drift from Skia/SRT).
                    sub_chunks = cur_subs.chunks
                elif cur_words:
                    pwi = (
                        frozenset(
                            b.power_word_index
                            for b in cur_script.caption_beats
                            if b.power_word_index is not None
                        )
                        if cur_script is not None
                        else frozenset()
                    )
                    sub_hard_breaks: tuple[int, ...] = (
                        active_sub._hard_breaks_ms
                        if isinstance(active_sub, DefaultV8SubtitleRenderer)
                        else ((co_end_ms,) if co_end_ms is not None and co_end_ms > 0 else ())
                    )
                    sub_soft_breaks: tuple[int, ...] = (
                        active_sub._soft_breaks_ms
                        if isinstance(active_sub, DefaultV8SubtitleRenderer)
                        else _filter_split_soft_breaks(
                            sub_hard_breaks,
                            [(s, e) for s, e, _, _ in active_split_windows],
                            effective_duration_ms,
                        )
                    )
                    sub_chunks = pace_viral_captions(
                        cur_words,
                        duration_ms=effective_duration_ms,
                        power_word_indices=pwi,
                        hard_breaks_ms=sub_hard_breaks,
                        soft_breaks_ms=sub_soft_breaks,
                    )
                active_splits_ms = tuple((int(s), int(e)) for s, e, _, _ in active_split_windows)
                grill_face_boxes_y: tuple[tuple[int, int, int, int], ...] = (
                    active_sub._face_boxes_ms
                    if isinstance(active_sub, DefaultV8SubtitleRenderer)
                    else ()
                )
                # Build exact 2D solo face boxes (s, e, x0, y0, x1, y1) when crops are available
                # so corner cards (upper_left/upper_right) are audited against real 2D geometry.
                grill_face_boxes_2d: list[
                    tuple[int, int, int, int] | tuple[int, int, int, int, int, int]
                ] = []
                if prepared is not None and effective_locked_crops:
                    cw_g, ch_g = vertical_crop_size(
                        prepared.source_width, prepared.source_height, sub_canvas_w, sub_canvas_h
                    )
                    for crop in effective_locked_crops:
                        if crop.end_ms <= crop.start_ms or crop.face_height_px <= 0:
                            continue
                        fw_g, fh_g, top_g = vertical_framing(
                            prepared.source_height,
                            cw_g,
                            ch_g,
                            crop.face_center_y_px,
                            crop.face_height_px,
                        )
                        if fh_g <= 0 or fw_g <= 0:
                            continue
                        left_g = max(
                            0.0,
                            min(
                                float(crop.focus_x_px) - float(fw_g) * 0.5,
                                float(prepared.source_width) - float(fw_g),
                            ),
                        )
                        fcx_n = max(0.0, min(1.0, (float(crop.focus_x_px) - left_g) / float(fw_g)))
                        fw_n = min(
                            0.76, max(0.22, (0.72 * float(crop.face_height_px)) / float(fw_g))
                        )
                        fx0 = max(0, int(round((fcx_n - fw_n * 0.5) * sub_canvas_w)))
                        fx1 = min(sub_canvas_w, int(round((fcx_n + fw_n * 0.5) * sub_canvas_w)))
                        fy0 = max(
                            0,
                            int(
                                round(
                                    (
                                        (crop.face_center_y_px - crop.face_height_px * 0.85 - top_g)
                                        / float(fh_g)
                                    )
                                    * sub_canvas_h
                                )
                            ),
                        )
                        fy1 = min(
                            sub_canvas_h,
                            int(
                                round(
                                    (
                                        (crop.face_center_y_px + crop.face_height_px * 0.65 - top_g)
                                        / float(fh_g)
                                    )
                                    * sub_canvas_h
                                )
                            ),
                        )
                        if fx1 > fx0 and fy1 > fy0:
                            grill_face_boxes_2d.append(
                                (int(crop.start_ms), int(crop.end_ms), fx0, fy0, fx1, fy1)
                            )
                if not grill_face_boxes_2d:
                    grill_face_boxes_2d.extend(grill_face_boxes_y)
                grill_hook_bbox: tuple[int, int, int, int] | None = None
                if (
                    active_cfg.show_hook_banner
                    and cur_script is not None
                    and cur_script.hook_title_ckb.strip()
                ):
                    h_y0 = int(
                        round(
                            getattr(
                                active_sub,
                                "_hook_y_top_px",
                                SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX,
                            )
                        )
                    )
                    h_end = min(effective_duration_ms, 2_400)
                    h_band = _estimate_hook_banner_height_px(
                        cur_script.hook_title_ckb, sub_canvas_h
                    )
                    if h_end > 0:
                        grill_hook_bbox = (0, h_end, h_y0, min(sub_canvas_h, h_y0 + h_band))
                grill_card_bboxes: list[tuple[int, int, int, int, int, int]] = []
                grill_card_avoid_y: list[tuple[int, int, int, int]] = []
                if active_cfg.show_cards and cur_script is not None:
                    card_h_px = max(40, int(round(145.0 * (sub_canvas_h / 1920.0))))
                    top_plat_px, _ = _platform_safe_vertical_bounds_px(
                        active_cfg.platform_profile, sub_canvas_h
                    )
                    ul_y0 = (
                        top_plat_px + int(round(34.0 * (sub_canvas_h / 1920.0)))
                        if active_cfg.platform_profile != "generic"
                        else int(round(98.0 * (sub_canvas_h / 1920.0)))
                    )
                    for vi in cur_script.visual_interrupts:
                        if vi.end_ms <= vi.start_ms:
                            continue
                        if vi.position == "upper_left":
                            cx0 = int(round(0.045 * sub_canvas_w))
                            cx1 = int(round(0.415 * sub_canvas_w))
                            cy0 = ul_y0
                        elif vi.position == "upper_right":
                            cx0 = int(round(0.585 * sub_canvas_w))
                            cx1 = int(round(0.955 * sub_canvas_w))
                            cy0 = ul_y0
                        elif vi.position in ("lower_chest", "chest"):
                            cx0 = int(round(0.06 * sub_canvas_w))
                            cx1 = int(round(0.84 * sub_canvas_w))
                            cy0 = int(round(VISUAL_INTERRUPT_CHEST_Y_PX * (sub_canvas_h / 1920.0)))
                        else:
                            cx0 = int(round(0.08 * sub_canvas_w))
                            cx1 = int(round(0.92 * sub_canvas_w))
                            cy0 = max(
                                ul_y0,
                                int(round(VISUAL_INTERRUPT_TOP_Y_PX * (sub_canvas_h / 1920.0))),
                            )
                        cy1 = min(sub_canvas_h, cy0 + card_h_px)
                        grill_card_bboxes.append(
                            (int(vi.start_ms), int(vi.end_ms), cx0, max(0, cy0), cx1, cy1)
                        )
                        grill_card_avoid_y.append(
                            (
                                int(vi.start_ms),
                                int(vi.end_ms),
                                max(0, cy0 - 12),
                                min(sub_canvas_h, cy1 + 12),
                            )
                        )
                grill_broll_avoid_y = _top_pip_broll_avoid_boxes(
                    active_broll_items, canvas_w=sub_canvas_w, canvas_h=sub_canvas_h
                )
                grill_cap_bboxes: list[tuple[int, int, int, int]] = []
                if cur_subs is not None and cur_subs.caption_bboxes_ms:
                    # Audit the exact rendered overlay coordinates (0 px drift vs Skia/ASS).
                    grill_cap_bboxes = list(cur_subs.caption_bboxes_ms)
                elif sub_chunks:
                    from hawedit.visual_saliency import resolve_chunk_safe_y_centers

                    cap_base_y = (
                        active_sub._y_center_px
                        if isinstance(active_sub, DefaultV8SubtitleRenderer)
                        else _platform_default_y_center_px(
                            active_cfg.platform_profile, sub_canvas_h
                        )
                    )
                    cap_prot = (
                        active_sub._protected_boxes_ms
                        if isinstance(active_sub, DefaultV8SubtitleRenderer)
                        else ()
                    )
                    cap_avoid = (
                        *grill_face_boxes_y,
                        *grill_card_avoid_y,
                        *grill_broll_avoid_y,
                        *((grill_hook_bbox,) if grill_hook_bbox is not None else ()),
                    )
                    solved_cap_ys = resolve_chunk_safe_y_centers(
                        sub_chunks,
                        y_center_px=cap_base_y,
                        height=sub_canvas_h,
                        duration_ms=effective_duration_ms,
                        has_end_card=bool(
                            isinstance(active_sub, DefaultV8SubtitleRenderer)
                            and (
                                active_sub._end_card is not None
                                or active_sub._hyperframes_end_card is not None
                            )
                        ),
                        split_screen_windows_ms=active_splits_ms,
                        avoid_boxes_ms=cap_avoid,
                        protected_boxes_ms=cap_prot,
                        platform_profile=active_cfg.platform_profile,
                    )
                    cap_half = max(24, int(round(65.0 * (sub_canvas_h / 1920.0))))
                    for ch_obj, cy_px in zip(sub_chunks, solved_cap_ys, strict=True):
                        if ch_obj.end_ms > ch_obj.start_ms:
                            grill_cap_bboxes.append(
                                (
                                    int(ch_obj.start_ms),
                                    int(ch_obj.end_ms),
                                    max(0, int(cy_px) - cap_half),
                                    min(sub_canvas_h, int(cy_px) + cap_half),
                                )
                            )
                report = grill_rendered_v8_video(
                    cur_mp4,
                    expected_duration_ms=effective_duration_ms,
                    max_silence_s=max_sil,
                    ffmpeg=active_cfg.ffmpeg,
                    cut_times_ms=seam_cuts_ms,
                    shot_cuts_ms=cfr_visual_cuts_ms,
                    locked_crops=effective_locked_crops,
                    source_height=prepared.source_height if prepared is not None else 1080,
                    subtitle_chunks=sub_chunks,
                    canvas_w=sub_canvas_w,
                    canvas_h=sub_canvas_h,
                    hook_bbox_ms=grill_hook_bbox,
                    caption_bboxes_ms=tuple(grill_cap_bboxes),
                    card_bboxes_ms=tuple(grill_card_bboxes),
                    face_boxes_ms=tuple(grill_face_boxes_2d),
                    split_screen_windows_ms=active_splits_ms,
                )
            else:
                return None
            report = _enrich_grill_telemetry(report, cur_script)
            write_text_atomic(
                grill_path, json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
            )
            return report

        def _enforce_grill(
            cur_script: DirectorScript,
            cur_repaired: tuple[Word, ...],
            cur_cam_flt: str,
            cur_cam_jumps: tuple[int, ...],
            cur_subs: SubtitleArtifact,
            cur_mp4: Path,
        ) -> tuple[
            DirectorScript,
            tuple[Word, ...],
            str,
            tuple[int, ...],
            SubtitleArtifact,
            Path,
            VideoGrillReport | None,
        ]:
            report = _grill(cur_mp4, cur_repaired, cur_script, cur_subs)
            if report is not None and not report.passed:
                # Root-cause-aware retry router: classify double-cuts by offending visual layer
                # so source-splice flashes never waste GPU retries stripping camera_moves.
                if report.double_cuts or report.trailing_cuts:

                    def _classify_diag(
                        rep_obj: VideoGrillReport | None, sc_obj: DirectorScript
                    ) -> Any:
                        if rep_obj is None or not rep_obj.double_cuts:
                            return None
                        return classify_double_cut_causes(
                            rep_obj.double_cuts,
                            camera_move_ms=[
                                (m.start_ms, m.end_ms)
                                for m in sc_obj.camera_moves
                                if m.kind != "locked"
                            ],
                            broll_windows_ms=[
                                (bi.start_ms, bi.start_ms + bi.duration_ms)
                                for bi in active_broll_items
                            ],
                            split_windows_ms=active_split_windows,
                            span_splice_ms=cfr_seam_cuts_ms,
                        )

                    diag = _classify_diag(report, cur_script)
                    # 1. Drop offending split-screen windows when split boundaries caused flashes.
                    if (
                        diag is not None
                        and diag.has_split_cause
                        and diag.offending_split_indices
                        and active_split_windows
                    ):
                        bad_split_set = frozenset(diag.offending_split_indices)
                        active_split_windows[:] = [
                            w
                            for idx_w, w in enumerate(active_split_windows)
                            if idx_w not in bad_split_set
                        ]
                        if isinstance(active_rnd, DefaultV8ClipRenderer):
                            active_rnd.set_visual_extras(
                                b_roll=tuple(active_broll_items),
                                assembly_crossfade_ms=32 if semantic_assembly_spans else 0,
                                split_screen_windows=tuple(active_split_windows),
                            )
                        if isinstance(active_sub, DefaultV8SubtitleRenderer):
                            rem_splits = [(s, e) for s, e, _, _ in active_split_windows]
                            active_sub.set_split_screen_windows(rem_splits)
                            active_sub.set_soft_breaks_ms(
                                _filter_split_soft_breaks(
                                    active_sub._hard_breaks_ms, rem_splits, effective_duration_ms
                                )
                            )
                        if use_real_media and cur_mp4.is_file():
                            cur_mp4.unlink()
                        (
                            cur_script,
                            cur_repaired,
                            cur_cam_flt,
                            cur_cam_jumps,
                            cur_subs,
                            cur_mp4,
                        ) = _run(cur_script, reuse_subs=None)
                        report = _grill(cur_mp4, cur_repaired, cur_script, cur_subs)
                        if report is None or report.passed:
                            return (
                                cur_script,
                                cur_repaired,
                                cur_cam_flt,
                                cur_cam_jumps,
                                cur_subs,
                                cur_mp4,
                                report,
                            )
                        diag = _classify_diag(report, cur_script)
                    # 2. Drop offending B-roll items when B-roll boundaries caused flashes.
                    if (
                        diag is not None
                        and diag.has_broll_cause
                        and diag.offending_broll_indices
                        and active_broll_items
                    ):
                        bad_broll_set = frozenset(diag.offending_broll_indices)
                        dropped_top_pip = any(
                            bi.position == "top_pip"
                            for idx_b, bi in enumerate(active_broll_items)
                            if idx_b in bad_broll_set
                        )
                        active_broll_items[:] = [
                            bi
                            for idx_b, bi in enumerate(active_broll_items)
                            if idx_b not in bad_broll_set
                        ]
                        _release_dropped_broll_claims(active_broll_items)
                        if isinstance(active_rnd, DefaultV8ClipRenderer):
                            active_rnd.set_visual_extras(
                                b_roll=tuple(active_broll_items),
                                assembly_crossfade_ms=32 if semantic_assembly_spans else 0,
                                split_screen_windows=tuple(active_split_windows),
                            )
                        if use_real_media and cur_mp4.is_file():
                            cur_mp4.unlink()
                        (
                            cur_script,
                            cur_repaired,
                            cur_cam_flt,
                            cur_cam_jumps,
                            cur_subs,
                            cur_mp4,
                        ) = _run(cur_script, reuse_subs=None if dropped_top_pip else cur_subs)
                        report = _grill(cur_mp4, cur_repaired, cur_script, cur_subs)
                        if report is None or report.passed:
                            return (
                                cur_script,
                                cur_repaired,
                                cur_cam_flt,
                                cur_cam_jumps,
                                cur_subs,
                                cur_mp4,
                                report,
                            )
                        diag = _classify_diag(report, cur_script)
                    # 3. Strip camera_moves ONLY when camera_moves actually caused double/trailing
                    # cuts (skip hopeless cam_moves=[] retries for pure source-splice diffs).
                    trailing_cam_cause = bool(
                        report.trailing_cuts
                        and cur_script.camera_moves
                        and any(
                            m.start_ms - 1_000 <= int(round(tc * 1000.0)) <= m.end_ms + 1_000
                            for tc in report.trailing_cuts
                            for m in cur_script.camera_moves
                            if m.kind != "locked"
                        )
                    )
                    cam_caused = (diag is not None and diag.has_camera_cause) or trailing_cam_cause
                    if cur_script.camera_moves and cam_caused:
                        defect_times_ms = [
                            *(int(dc[0] * 1000.0) for dc in report.double_cuts),
                            *(int(tc * 1000.0) for tc in report.trailing_cuts),
                        ]
                        smooth_only = [
                            m.to_dict()
                            for m in cur_script.camera_moves
                            if m.kind == "slow_push"
                            and not any(
                                m.start_ms - 1_000 <= dt <= m.end_ms + 1_000
                                for dt in defect_times_ms
                            )
                        ]
                        candidates_moves = (
                            [smooth_only, []]
                            if smooth_only and len(smooth_only) < len(cur_script.camera_moves)
                            else [[]]
                        )
                        for next_moves in candidates_moves:
                            repaired_script = apply_critique_patch(
                                cur_script, {"camera_moves": next_moves}
                            )
                            if use_real_media and cur_mp4.is_file():
                                cur_mp4.unlink()
                            (
                                cur_script,
                                cur_repaired,
                                cur_cam_flt,
                                cur_cam_jumps,
                                cur_subs,
                                cur_mp4,
                            ) = _run(repaired_script, reuse_subs=cur_subs)
                            report = _grill(cur_mp4, cur_repaired, cur_script, cur_subs)
                            if report is None or report.passed:
                                break
                if report is not None and not report.passed:
                    cur_mp4.unlink(missing_ok=True)
                    defect_msg = "; ".join(report.defects) if report.defects else "unspecified"
                    raise ReelQualityError(
                        f"Forensic video grill failed for {clip_id}: {defect_msg}"
                    )
            return cur_script, cur_repaired, cur_cam_flt, cur_cam_jumps, cur_subs, cur_mp4, report

        subtitles: SubtitleArtifact | None = None
        try:
            script, repaired_words, camera_filter, camera_jumps, subtitles, rendered_mp4 = _run(
                script
            )
            (
                script,
                repaired_words,
                camera_filter,
                camera_jumps,
                subtitles,
                rendered_mp4,
                grill_report,
            ) = _enforce_grill(
                script, repaired_words, camera_filter, camera_jumps, subtitles, rendered_mp4
            )

            verdict: CritiqueVerdict | None = None
            revisions = 0
            if active_cfg.enable_critique:

                def _critique(
                    cur_mp4: Path, cur_script: DirectorScript, cur_words: Sequence[Word]
                ) -> CritiqueVerdict:
                    try:
                        if director is None and use_real_media:
                            return critique_rendered_clip(
                                active_dir,  # type: ignore[arg-type]
                                rendered_mp4=cur_mp4,
                                script=cur_script,
                                words=cur_words,
                                ffmpeg=active_cfg.ffmpeg,
                                language=lang_profile.code,
                            )
                        crit_kwargs: dict[str, Any] = {
                            "rendered_mp4": cur_mp4,
                            "script": cur_script,
                            "words": cur_words,
                        }
                        try:
                            c_sig = inspect.signature(active_dir.critique_clip)
                            if "language" in c_sig.parameters or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in c_sig.parameters.values()
                            ):
                                crit_kwargs["language"] = lang_profile.code
                        except (TypeError, ValueError):
                            pass
                        return active_dir.critique_clip(**crit_kwargs)
                    except DirectorUnavailable as exc:
                        raise V8CompileError(f"Watch-Before-Ship critique failed: {exc}") from exc

                verdict = _critique(rendered_mp4, script, repaired_words)
                if not verdict.approved:
                    if revisions < active_cfg.max_critique_revisions and verdict.patch is not None:
                        prev_script = script
                        prior_map = dict(last_repair_idx_map[0])
                        is_local_omni = active_cfg.director_backend == "local-omni"
                        patch_to_apply: dict[str, Any] = dict(verdict.patch)
                        if is_local_omni:
                            if use_real_media and "cuts" in patch_to_apply:
                                patch_to_apply.pop("cuts", None)
                            elif isinstance(patch_to_apply.get("cuts"), list):
                                patch_to_apply["cuts"] = _sanitize_local_cuts(
                                    patch_to_apply["cuts"],
                                    words=effective_words,
                                    duration_ms=effective_duration_ms,
                                )
                            if isinstance(patch_to_apply.get("word_repairs"), list):
                                had_raw_repairs = bool(patch_to_apply["word_repairs"])
                                valid_raw_repairs: list[dict[str, Any]] = []
                                for raw_rep in patch_to_apply["word_repairs"]:
                                    if not isinstance(raw_rep, Mapping):
                                        continue
                                    try:
                                        valid_raw_repairs.append(
                                            WordRepair.from_dict(raw_rep).to_dict()
                                        )
                                    except (ValueError, TypeError, DirectorScriptError):
                                        continue
                                if had_raw_repairs and not valid_raw_repairs:
                                    patch_to_apply.pop("word_repairs", None)
                                else:
                                    patch_to_apply["word_repairs"] = valid_raw_repairs
                        patched_beats = "caption_beats" in patch_to_apply
                        if is_local_omni and not patch_to_apply:
                            candidate_script = prev_script
                        else:
                            try:
                                candidate_script = _normalize_critique_word_repairs(
                                    apply_critique_patch(script, patch_to_apply),
                                    effective_words=effective_words,
                                    prior_repaired_words=repaired_words,
                                    prior_repair_idx_map=prior_map,
                                )
                                if is_local_omni and candidate_script.word_repairs:
                                    clean_repairs = _sanitize_local_word_repairs(
                                        [r.to_dict() for r in candidate_script.word_repairs],
                                        effective_words,
                                    )
                                    candidate_script = replace(
                                        candidate_script,
                                        word_repairs=(
                                            tuple(WordRepair.from_dict(d) for d in clean_repairs)
                                            if clean_repairs
                                            else prev_script.word_repairs
                                        ),
                                    )
                                val_script = candidate_script
                                orig_val_beats = (
                                    None
                                    if patched_beats
                                    else orig_beats_by_remapped.get(val_script.caption_beats)
                                )
                                if orig_val_beats is not None:
                                    val_script = replace(val_script, caption_beats=orig_val_beats)
                                val_pre_remapped = bool(
                                    val_script.caption_beats
                                    and (
                                        patched_beats
                                        or val_script.caption_beats in remapped_beats_set
                                    )
                                )
                                if (
                                    candidate_script.word_repairs != prev_script.word_repairs
                                    and val_script.caption_beats
                                    and effective_words
                                ):
                                    if not val_pre_remapped:
                                        split_val_beats = _split_overlong_three_word_beats(
                                            val_script.caption_beats,
                                            effective_words,
                                            val_script.word_repairs,
                                        )
                                        if split_val_beats != val_script.caption_beats:
                                            val_script = replace(
                                                val_script, caption_beats=split_val_beats
                                            )
                                            if orig_val_beats is None:
                                                candidate_script = replace(
                                                    candidate_script,
                                                    caption_beats=split_val_beats,
                                                )
                                            else:
                                                orig_beats_by_remapped[
                                                    candidate_script.caption_beats
                                                ] = split_val_beats
                                    else:
                                        cand_repaired_words = (
                                            apply_word_repairs_with_index_map(
                                                effective_words, candidate_script.word_repairs
                                            )[0]
                                            if candidate_script.word_repairs
                                            else effective_words
                                        )
                                        split_cand_beats = _split_overlong_three_word_beats(
                                            candidate_script.caption_beats, cand_repaired_words
                                        )
                                        if split_cand_beats != candidate_script.caption_beats:
                                            if candidate_script.caption_beats in remapped_beats_set:
                                                remapped_beats_set.add(split_cand_beats)
                                            candidate_script = replace(
                                                candidate_script, caption_beats=split_cand_beats
                                            )
                                            val_script = replace(
                                                val_script, caption_beats=split_cand_beats
                                            )
                                if (
                                    nonmono_breaks_ms
                                    and val_script.caption_beats
                                    and effective_words
                                ):
                                    if not val_pre_remapped:
                                        split_nm_val = _split_caption_beats_at_breaks(
                                            val_script.caption_beats,
                                            effective_words,
                                            nonmono_breaks_ms,
                                        )
                                        if split_nm_val != val_script.caption_beats:
                                            val_script = replace(
                                                val_script, caption_beats=split_nm_val
                                            )
                                            if orig_val_beats is None:
                                                candidate_script = replace(
                                                    candidate_script, caption_beats=split_nm_val
                                                )
                                            else:
                                                orig_beats_by_remapped[
                                                    candidate_script.caption_beats
                                                ] = split_nm_val
                                    else:
                                        nm_words = (
                                            apply_word_repairs_with_index_map(
                                                effective_words, candidate_script.word_repairs
                                            )[0]
                                            if candidate_script.word_repairs
                                            != prev_script.word_repairs
                                            else repaired_words
                                        )
                                        split_nm_cand = _split_caption_beats_at_breaks(
                                            candidate_script.caption_beats,
                                            nm_words,
                                            nonmono_breaks_ms,
                                        )
                                        if split_nm_cand != candidate_script.caption_beats:
                                            if candidate_script.caption_beats in remapped_beats_set:
                                                remapped_beats_set.add(split_nm_cand)
                                            candidate_script = replace(
                                                candidate_script, caption_beats=split_nm_cand
                                            )
                                            val_script = replace(
                                                val_script, caption_beats=split_nm_cand
                                            )
                                validate_director_script(
                                    replace(val_script, caption_beats=())
                                    if val_pre_remapped
                                    else val_script,
                                    duration_ms=effective_duration_ms,
                                    words=effective_words,
                                )
                            except DirectorScriptError as exc:
                                if is_local_omni:
                                    raise ReelQualityError(
                                        "Watch-Before-Ship local-omni critique patch invalid "
                                        f"for {clip_id}: {exc}"
                                    ) from exc
                                raise
                        if is_local_omni and candidate_script == prev_script:
                            # Local-LLM patch became a no-op after sanitization; keep rendered_mp4
                            # intact and skip redundant re-render before verdict check.
                            script = prev_script
                        else:
                            script = candidate_script
                            subs_unchanged = (
                                script.hook_title_ckb == prev_script.hook_title_ckb
                                and script.word_repairs == prev_script.word_repairs
                                and script.caption_beats == prev_script.caption_beats
                                and script.visual_interrupts == prev_script.visual_interrupts
                                and script.cuts == prev_script.cuts
                                and script.cold_open_span_ms == prev_script.cold_open_span_ms
                            )
                            prev_card_starts = (
                                tuple(vi.start_ms for vi in prev_script.visual_interrupts)
                                if active_cfg.show_cards
                                else ()
                            )
                            cur_card_starts = (
                                tuple(vi.start_ms for vi in script.visual_interrupts)
                                if active_cfg.show_cards
                                else ()
                            )
                            media_unchanged = (
                                script.camera_moves == prev_script.camera_moves
                                and script.cuts == prev_script.cuts
                                and script.cold_open_span_ms == prev_script.cold_open_span_ms
                                and cur_card_starts == prev_card_starts
                            )
                            existing_clean_base = out_dir / f"{script.clip_id}.v8.clean.mp4"
                            reuse_base_path: Path | None = (
                                existing_clean_base
                                if (
                                    media_unchanged
                                    and use_real_media
                                    and active_cfg.keep_clean_base
                                    and active_cfg.sub_engine != "libass"
                                    and active_cfg.crf_override is None
                                    and existing_clean_base.is_file()
                                    and existing_clean_base.stat().st_size > 0
                                )
                                else None
                            )
                            if use_real_media and rendered_mp4.is_file():
                                rendered_mp4.unlink()
                            try:
                                (
                                    script,
                                    repaired_words,
                                    camera_filter,
                                    camera_jumps,
                                    subtitles,
                                    rendered_mp4,
                                ) = _run(
                                    script,
                                    reuse_subs=subtitles if subs_unchanged else None,
                                    reuse_clean_base=reuse_base_path,
                                    beats_in_repaired_coords=patched_beats,
                                    prior_repair_idx_map=prior_map,
                                )
                            except DirectorScriptError as exc:
                                if is_local_omni:
                                    raise ReelQualityError(
                                        "Watch-Before-Ship local-omni critique revision invalid "
                                        f"for {clip_id}: {exc}"
                                    ) from exc
                                raise
                            (
                                script,
                                repaired_words,
                                camera_filter,
                                camera_jumps,
                                subtitles,
                                rendered_mp4,
                                grill_report,
                            ) = _enforce_grill(
                                script,
                                repaired_words,
                                camera_filter,
                                camera_jumps,
                                subtitles,
                                rendered_mp4,
                            )
                            revisions += 1
                            verdict = _critique(rendered_mp4, script, repaired_words)
                    if not verdict.approved:
                        issues = "; ".join(verdict.issues) if verdict.issues else "unspecified"
                        raise V8CompileError(
                            f"Watch-Before-Ship critique rejected {clip_id} after {revisions} "
                            f"revision(s) (score={verdict.score:.2f}): {issues}"
                        )

            if (
                active_cfg.measure_vmaf
                and rendered_mp4.is_file()
                and (grill_report is None or grill_report.passed)
            ):
                ref_cfg = replace(active_cfg, encoder="libx264", crf_override=4)
                with tempfile.TemporaryDirectory(prefix="hawedit_vmaf_ref_") as vmaf_tmp:
                    ref_mp4 = active_rnd.render_clip_media(
                        source_mp4=source_mp4,
                        clip_in_ms=clip_in_ms,
                        clip_out_ms=clip_out_ms,
                        script=script,
                        words=repaired_words,
                        camera_filter=camera_filter,
                        camera_jump_cuts_ms=camera_jumps,
                        subtitles=subtitles,
                        locked_crops=render_locked_crops,
                        output_mp4=Path(vmaf_tmp) / "ref.mp4",
                        config=ref_cfg,
                    )
                    measured_vmaf = measure_clip_vmaf(
                        rendered_mp4, ref_mp4, ffmpeg=active_cfg.ffmpeg
                    )
                if measured_vmaf is None:
                    raise ReelQualityError(
                        f"Per-clip VMAF probe failed for {clip_id} (strict fail-stop)"
                    )
                if grill_report is not None:
                    vmaf_defects = list(grill_report.defects)
                    if measured_vmaf < VMAF_MIN_SCORE:
                        vmaf_defects.append(
                            f"vmaf_below_floor: {measured_vmaf:.2f} < {VMAF_MIN_SCORE:.1f}"
                        )
                    grill_report = replace(
                        grill_report,
                        vmaf_score=measured_vmaf,
                        passed=not vmaf_defects,
                        defects=tuple(vmaf_defects),
                    )
                    write_text_atomic(
                        grill_path,
                        json.dumps(grill_report.to_dict(), ensure_ascii=False, indent=2) + "\n",
                    )
                if measured_vmaf < VMAF_MIN_SCORE:
                    raise ReelQualityError(
                        f"Per-clip VMAF failed for {clip_id}: "
                        f"{measured_vmaf:.2f} < {VMAF_MIN_SCORE:.1f}"
                    )

            speech_rescue_report = (
                active_rnd.last_speech_rescue_report
                if isinstance(active_rnd, DefaultV8ClipRenderer)
                else None
            )
            speech_rescue_label: str | None = (
                speech_rescue_report.action_taken if speech_rescue_report is not None else None
            )
            eff_brand_lut_meta = active_cfg.lut_path or resolved_style.lut_path
            lut_applied_label: str | None = (
                active_rnd.last_lut_applied
                if isinstance(active_rnd, DefaultV8ClipRenderer)
                else (eff_brand_lut_meta.name if eff_brand_lut_meta is not None else None)
            )
            if grill_report is not None:
                grill_report = _enrich_grill_telemetry(grill_report, script)
                write_text_atomic(
                    grill_path,
                    json.dumps(grill_report.to_dict(), ensure_ascii=False, indent=2) + "\n",
                )

            compile_succeeded = True
        finally:
            if not compile_succeeded:
                output_mp4.unlink(missing_ok=True)
                _rollback_unshipped_broll_claims()
            if use_real_media:
                default_overlay = out_dir / f"{clip_id}.v8.overlay.mov"
                if default_overlay.is_file():
                    tracked_overlays.add(default_overlay)
                keep_path = (
                    subtitles.overlay_path
                    if (compile_succeeded and active_cfg.keep_overlay and subtitles is not None)
                    else None
                )
                for ov_path in tracked_overlays:
                    if ov_path != keep_path:
                        ov_path.unlink(missing_ok=True)
                        overlay_band_metadata_path(ov_path).unlink(missing_ok=True)

        assert subtitles is not None

        if prepared is not None and prepared.assembly_spans is not None:
            retained_intervals_ms: tuple[tuple[int, int], ...] = tuple(
                (sp.source_in_ms, sp.source_out_ms) for sp in prepared.assembly_spans
            )
        elif (
            prepared is not None
            and prepared.silence_plan is not None
            and prepared.silence_plan.retained_intervals_ms
        ):
            retained_intervals_ms = tuple(
                (clip_in_ms + s, clip_in_ms + e)
                for s, e in prepared.silence_plan.retained_intervals_ms
            )
        else:
            retained_intervals_ms = ((clip_in_ms, clip_out_ms),)

        def _word_speaker_for(word_obj: Word) -> str | None:
            mid_ms = (word_obj.start_ms + word_obj.end_ms) // 2
            for crop in effective_locked_crops:
                if crop.start_ms <= mid_ms < crop.end_ms and crop.active_track_id is not None:
                    return f"track_{crop.active_track_id}"
            return None

        initial_revision_history: list[dict[str, Any]] = []
        applied_pass2 = last_coherence_repairs[0]
        if script.word_repairs or applied_pass2:
            final_idx_map = last_repair_idx_map[0]
            coh_idx_map_final = last_coh_idx_map[0]
            pass2_orig_by_ni: dict[int, str] = {}
            if applied_pass2 and coh_idx_map_final is not None:
                for cr in applied_pass2:
                    for ni in coh_idx_map_final.get(cr.word_index, ()):
                        if 0 <= ni < len(repaired_words) and ni not in pass2_orig_by_ni:
                            pass2_orig_by_ni[ni] = cr.original
            if script.word_repairs:
                post_repairs: list[dict[str, Any]] = []
                seen_post_idx: set[int] = set()
                for raw_r in script.word_repairs:
                    san_r = _sanitize_word_repair(raw_r)
                    mapped_idxs = final_idx_map.get(san_r.word_index, ())
                    for ni in mapped_idxs:
                        if ni in seen_post_idx or not (0 <= ni < len(repaired_words)):
                            continue
                        seen_post_idx.add(ni)
                        post_repairs.append(
                            {
                                "word_index": ni,
                                "original": san_r.original,
                                # Chain cleanly into Pass-2 original when both passes edit ni.
                                "repaired": pass2_orig_by_ni.get(ni, repaired_words[ni].w),
                                "reason": san_r.reason,
                            }
                        )
                if post_repairs:
                    initial_revision_history.append(
                        {
                            "author": "v8_director",
                            "reason": "; ".join(
                                f"tok_{item['word_index']}:{item['reason']}"
                                for item in post_repairs
                            ),
                            "repairs": post_repairs,
                        }
                    )
            if applied_pass2 and coh_idx_map_final is not None:
                coh_entries: list[dict[str, Any]] = []
                seen_coh_idx: set[int] = set()
                for cr in applied_pass2:
                    for ni in coh_idx_map_final.get(cr.word_index, ()):
                        if ni in seen_coh_idx or not (0 <= ni < len(repaired_words)):
                            continue
                        seen_coh_idx.add(ni)
                        coh_entries.append(
                            {
                                "word_index": ni,
                                "original": cr.original,
                                "repaired": repaired_words[ni].w,
                                "reason": cr.reason,
                            }
                        )
                if coh_entries:
                    initial_revision_history.append(
                        {
                            "author": "v8_coherence_audit",
                            "reason": "; ".join(
                                f"tok_{item['word_index']}:{item['reason']}" for item in coh_entries
                            ),
                            "repairs": coh_entries,
                        }
                    )

        nle_camera_punches_meta: list[dict[str, Any]] = [
            {
                "start_ms": int(m.start_ms),
                "end_ms": int(m.end_ms),
                "scale_start": round(float(m.scale_start), 4),
                "scale_end": round(float(m.scale_end), 4),
                "kind": m.kind,
            }
            for m in script.camera_moves
            if m.kind != "locked" and m.end_ms > m.start_ms
        ]
        nle_jl_offsets_meta: list[dict[str, int]] = []
        if camera_plan_res is not None and getattr(camera_plan_res, "shots", None):
            for sh in camera_plan_res.shots:
                c_type = getattr(sh, "cut_type", "straight")
                h_ms = int(getattr(sh, "handle_ms", 0) or 0)
                if h_ms > 0 and c_type == "j_cut":
                    nle_jl_offsets_meta.append({"cut_ms": int(sh.start_ms), "offset_ms": -h_ms})
                elif h_ms > 0 and c_type == "l_cut":
                    nle_jl_offsets_meta.append({"cut_ms": int(sh.start_ms), "offset_ms": h_ms})
        used_broll_ids = tuple(dict.fromkeys(broll_asset_id(bi.path) for bi in active_broll_items))
        split_windows = tuple(active_split_windows)
        resolved_broll = tuple(active_broll_items)

        clean_base_candidate = out_dir / f"{clip_id}.v8.clean.mp4"
        words_meta_payload: dict[str, Any] = {
            "schema_version": 1,
            "clip_id": clip_id,
            "source_name": source_mp4.name,
            "source_mp4": str(source_mp4),
            "language": lang_profile.code,
            "crop_skia_overlay_band": bool(active_cfg.crop_skia_overlay_band),
            "lut_path": str(eff_brand_lut_meta) if eff_brand_lut_meta is not None else None,
            "lut_applied": lut_applied_label,
            "speech_rescue": (
                speech_rescue_report.to_dict() if speech_rescue_report is not None else None
            ),
            "nle_camera_punches": nle_camera_punches_meta,
            "nle_jl_cut_offsets_ms": nle_jl_offsets_meta,
            "render_tier": active_cfg.render_tier,
            "confidential": bool(active_cfg.confidential),
            "clip_in_ms": int(clip_in_ms),
            "clip_out_ms": int(clip_out_ms),
            "retained_intervals_ms": [[int(s), int(e)] for s, e in retained_intervals_ms],
            "silence_plan_meta": (
                {
                    "threshold_ms": int(prepared.silence_plan.threshold_ms),
                    "target_gap_ms": int(prepared.silence_plan.target_gap_ms),
                    "retained_intervals_ms": [
                        [int(s), int(e)] for s, e in prepared.silence_plan.retained_intervals_ms
                    ],
                    "removed_intervals_ms": [
                        [int(s), int(e)] for s, e in prepared.silence_plan.removed_intervals_ms
                    ],
                    "total_removed_ms": int(prepared.silence_plan.total_removed_ms),
                }
                if (
                    prepared is not None
                    and prepared.silence_plan is not None
                    and prepared.silence_plan.total_removed_ms > 0
                    and prepared.assembly_spans is None
                )
                else None
            ),
            "seam_cuts_ms": list(seam_cuts_ms),
            "camera_filter": camera_filter,
            "camera_jump_cuts_ms": [int(t) for t in camera_jumps],
            "camera_anchor_y": round(float(eff_anchor_y), 4),
            "camera_shot_cuts_ms": [int(c) for c in cfr_visual_cuts_ms],
            "camera_forbidden_windows_ms": [[int(s), int(e)] for s, e in forbidden_zoom_windows],
            "cinema_grade": bool(active_cfg.cinema_grade),
            "split_screen_windows_full": [
                [int(s), int(e), [int(v) for v in lc], [int(v) for v in rc]]
                for s, e, lc, rc in split_windows
            ],
            "music_mood": active_cfg.music_mood,
            "music_stem_path": str(active_cfg.music_stem_path)
            if active_cfg.music_stem_path is not None
            else None,
            "music_stem_dir": str(active_cfg.music_stem_dir)
            if active_cfg.music_stem_dir is not None
            else None,
            "broll_dir": str(active_cfg.broll_dir) if active_cfg.broll_dir is not None else None,
            "broll_cache_dir": str(active_cfg.broll_cache_dir or DEFAULT_BROLL_CACHE_DIR),
            "disabled_card_indices": [],
            "assembly_spans": [
                {
                    "source_in_ms": int(sp.source_in_ms),
                    "source_out_ms": int(sp.source_out_ms),
                    "role": sp.role,
                    "video_head_freeze_ms": int(sp.video_head_freeze_ms),
                    "video_tail_freeze_ms": int(sp.video_tail_freeze_ms),
                }
                for sp in (
                    prepared.assembly_spans
                    if prepared is not None and prepared.assembly_spans
                    else ()
                )
            ],
            "b_roll": [
                {
                    "slot": b_idx,
                    "path": str(bi.path),
                    "filename": bi.path.name,
                    "start_ms": int(bi.start_ms),
                    "duration_ms": int(bi.duration_ms),
                    "position": bi.position,
                    "width": int(bi.width),
                    "ken_burns": bool(bi.ken_burns),
                    "ken_burns_style": bi.ken_burns_style,
                    "hard_cut_in": bool(bi.hard_cut_in),
                    "hard_cut_out": bool(bi.hard_cut_out),
                }
                for b_idx, bi in enumerate(resolved_broll)
            ],
            "max_silence_s": round(
                max(
                    1.50 if semantic_assembly_spans else 0.48,
                    active_cfg.silence_threshold_ms / 1000.0
                    if active_cfg.silence_threshold_ms > 0
                    else 0.0,
                ),
                3,
            ),
            "duration_ms": effective_duration_ms,
            "fps": active_cfg.fps,
            "width": active_cfg.width,
            "height": active_cfg.height,
            "sub_engine": active_cfg.sub_engine,
            "style_preset": active_cfg.style_preset,
            "platform_profile": active_cfg.platform_profile,
            "brand_accent_hex": active_cfg.brand_accent_hex,
            "show_hook_banner": active_cfg.show_hook_banner,
            "show_cards": active_cfg.show_cards,
            "progress_bar": active_cfg.progress_bar,
            "speaker_name_ckb": active_cfg.speaker_name_ckb,
            "speaker_role_ckb": active_cfg.speaker_role_ckb,
            "end_card_title_ckb": active_cfg.end_card_title_ckb,
            "end_card_subtitle_ckb": active_cfg.end_card_subtitle_ckb,
            "end_card_handle": active_cfg.end_card_handle,
            "clean_base_mp4": clean_base_candidate.name if clean_base_candidate.is_file() else None,
            "hook_title_ckb": script.hook_title_ckb,
            "source_width": prepared.source_width if prepared is not None else active_cfg.width,
            "source_height": prepared.source_height if prepared is not None else active_cfg.height,
            "hook_y_top_px": (
                float(getattr(active_sub, "_hook_y_top_px", 140.0))
                if isinstance(active_sub, DefaultV8SubtitleRenderer)
                else 140.0
            ),
            "cold_open_end_ms": (
                active_sub._cold_open_end_ms
                if isinstance(active_sub, DefaultV8SubtitleRenderer)
                else co_end_ms
            ),
            "hard_breaks_ms": (
                sorted({*active_sub._hard_breaks_ms, *active_sub._soft_breaks_ms})
                if isinstance(active_sub, DefaultV8SubtitleRenderer)
                else list(
                    _merge_split_hard_breaks(
                        (co_end_ms,) if co_end_ms is not None and co_end_ms > 0 else (),
                        [(s, e) for s, e, _, _ in split_windows],
                        effective_duration_ms,
                    )
                )
            ),
            "soft_breaks_ms": (
                list(active_sub._soft_breaks_ms)
                if isinstance(active_sub, DefaultV8SubtitleRenderer)
                else []
            ),
            "split_screen_windows_ms": [[int(s), int(e)] for s, e, _, _ in split_windows],
            "protected_boxes_ms": (
                [[int(s), int(e), int(t), int(b)] for s, e, t, b in active_sub._protected_boxes_ms]
                if isinstance(active_sub, DefaultV8SubtitleRenderer)
                else []
            ),
            "locked_crops": [
                {
                    "start_ms": c.start_ms,
                    "end_ms": c.end_ms,
                    "focus_x_px": c.focus_x_px,
                    "face_center_y_px": c.face_center_y_px,
                    "face_height_px": c.face_height_px,
                    "active_track_id": c.active_track_id,
                }
                for c in effective_locked_crops
            ],
            "revision_history": initial_revision_history,
            "words": [
                {
                    "idx": idx,
                    "w": w.w,
                    "start_ms": w.start_ms,
                    "end_ms": w.end_ms,
                    "conf": round(float(w.conf), 4),
                    **({"speaker": spk} if (spk := _word_speaker_for(w)) is not None else {}),
                }
                for idx, w in enumerate(repaired_words)
            ],
        }
        words_json_path = out_dir / f"{clip_id}.words.json"
        write_text_atomic(
            words_json_path,
            json.dumps(words_meta_payload, ensure_ascii=False, indent=2) + "\n",
        )

        editorial_plan_path: Path | None = None
        otio_path: Path | None = None
        if active_cfg.export_otio or active_cfg.editorial_plan_out is not None:
            plan_dest = (
                active_cfg.editorial_plan_out
                if active_cfg.editorial_plan_out is not None
                else (out_dir / f"{clip_id}.editorial_plan.json")
            )
            otio_dest = (out_dir / f"{clip_id}.v8.otio") if active_cfg.export_otio else None
            saliency_sidecar = out_dir / f"{clip_id}.saliency.json"
            export_v8_editorial_artifacts(
                director_json_path=script_path,
                words_json_path=words_json_path,
                source_mp4=source_mp4,
                out_plan_path=plan_dest,
                out_otio_path=otio_dest,
                saliency_json_path=saliency_sidecar if saliency_sidecar.is_file() else None,
                camera_plan_json_path=camera_plan_path,
                platform_profile=active_cfg.platform_profile,
                confidential=active_cfg.confidential,
            )
            editorial_plan_path = plan_dest
            otio_path = otio_dest

        return V8CompileResult(
            clip_id=clip_id,
            output_mp4=rendered_mp4,
            script=script,
            script_path=script_path,
            repaired_words=repaired_words,
            camera_filter=camera_filter,
            camera_jump_cuts_ms=camera_jumps,
            subtitles=subtitles,
            locked_crops=effective_locked_crops,
            critique=verdict,
            critique_revisions=revisions,
            director_backend=active_cfg.director_backend,
            sub_engine=active_cfg.sub_engine,
            grill_report=grill_report,
            retained_intervals_ms=retained_intervals_ms,
            effective_fps=effective_fps,
            cold_open_end_ms=co_end_ms,
            editorial_plan_path=editorial_plan_path,
            otio_path=otio_path,
            camera_plan_path=camera_plan_path,
            speech_rescue=speech_rescue_label,
            lut_applied=lut_applied_label,
            used_broll_asset_ids=used_broll_ids,
        )


def composite_subtitle_overlay_onto_clean_base(
    clean_base_mp4: Path,
    overlay_mov: Path,
    output_mp4: Path,
    *,
    encoder: str = "h264_nvenc",
    crf: int = 20,
    fps: float = 25.0,
    deliverable: bool = True,
    ffmpeg: Path | None = None,
    gpu_index: int | None = None,
) -> Path:
    """Fast-composite a ProRes 4444 subtitle overlay onto a clean base MP4 (``-c:a copy``)."""
    if not clean_base_mp4.is_file() or clean_base_mp4.stat().st_size == 0:
        raise V8CompileError(f"Clean base MP4 missing or empty: {clean_base_mp4}")
    if not overlay_mov.is_file() or overlay_mov.stat().st_size == 0:
        raise V8CompileError(f"Subtitle overlay MOV missing or empty: {overlay_mov}")

    binary = _resolve_ffmpeg(ffmpeg)
    enc = resolve_encoder(encoder, binary)
    v_args = deliverable_video_args(
        enc, crf=crf, fps=fps, deliverable=deliverable, gpu_index=gpu_index
    )
    ov_band = read_overlay_band_metadata(overlay_mov)
    if ov_band is not None and ov_band.cropped:
        base_w, base_h = _probe_video_dims(clean_base_mp4, ffmpeg=binary)
        if base_w != ov_band.canvas_width or base_h != ov_band.canvas_height:
            scaled_band_h = max(
                2,
                int(round(ov_band.band_height_px * base_h / ov_band.canvas_height)) // 2 * 2,
            )
            ov_y = int(round(ov_band.overlay_y_offset_px * base_h / ov_band.canvas_height))
            filter_complex = (
                f"[1:v]scale={base_w}:{scaled_band_h}:flags=lanczos,format=rgba[v_ov];"
                f"[0:v][v_ov]overlay=0:{ov_y}:eof_action=pass:shortest=0,format=yuv420p[v_out]"
            )
        else:
            filter_complex = (
                "[1:v]format=rgba[v_ov];"
                f"[0:v][v_ov]overlay=0:{ov_band.overlay_y_offset_px}"
                ":eof_action=pass:shortest=0,format=yuv420p[v_out]"
            )
    else:
        filter_complex = (
            "[1:v][0:v]scale2ref=flags=lanczos[v_ov_s][v_base];"
            "[v_ov_s]format=rgba[v_ov];"
            "[v_base][v_ov]overlay=0:0:eof_action=pass:shortest=0,format=yuv420p[v_out]"
        )
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    staged = output_mp4.with_name(f".{uuid.uuid4().hex[:8]}.tmp.mp4")
    staged.unlink(missing_ok=True)
    cmd = [
        str(binary),
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(clean_base_mp4),
        "-i",
        str(overlay_mov),
        "-filter_complex",
        filter_complex,
        "-map",
        "[v_out]",
        "-map",
        "0:a?",
        "-c:v",
        enc.value,
        *v_args,
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-color_range",
        "tv",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        "-y",
        str(staged),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=180.0,
        )
        if proc.returncode != 0 or not staged.is_file() or staged.stat().st_size == 0:
            err = (proc.stderr or proc.stdout).strip()[:400]
            raise V8CompileError(
                f"Subtitle overlay composite failed onto {clean_base_mp4.name}: {err}"
            )
        replace_atomic(staged, output_mp4)
    finally:
        staged.unlink(missing_ok=True)
    return output_mp4


# Re-exported post-compile / editorial-export subsystem (lives in hawedit.v8.post_compile).
from hawedit.v8.post_compile import (  # noqa: E402
    _SOCIAL_ZIP_CORE_ENTRIES as _SOCIAL_ZIP_CORE_ENTRIES,
)
from hawedit.v8.post_compile import (  # noqa: E402
    ExportMasterResult as ExportMasterResult,
)
from hawedit.v8.post_compile import (  # noqa: E402
    RemuxSubsResult as RemuxSubsResult,
)
from hawedit.v8.post_compile import (  # noqa: E402
    _parse_finite_float_meta as _parse_finite_float_meta,
)
from hawedit.v8.post_compile import (  # noqa: E402
    _parse_pos_int_meta as _parse_pos_int_meta,
)
from hawedit.v8.post_compile import (  # noqa: E402
    _resolve_remux_paths as _resolve_remux_paths,
)
from hawedit.v8.post_compile import (  # noqa: E402
    _resolve_verified_local_broll_asset as _resolve_verified_local_broll_asset,
)
from hawedit.v8.post_compile import (  # noqa: E402
    _safe_social_zip_member as _safe_social_zip_member,
)
from hawedit.v8.post_compile import (  # noqa: E402
    export_v8_clip_master as export_v8_clip_master,
)
from hawedit.v8.post_compile import (  # noqa: E402
    export_v8_editorial_artifacts as export_v8_editorial_artifacts,
)
from hawedit.v8.post_compile import (  # noqa: E402
    parse_word_fix_specs as parse_word_fix_specs,
)
from hawedit.v8.post_compile import (  # noqa: E402
    remux_v8_clip_subtitles as remux_v8_clip_subtitles,
)
