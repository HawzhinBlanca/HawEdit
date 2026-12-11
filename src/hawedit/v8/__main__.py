"""CLI entry point for HawEdit V8/V9 Lean Multimodal Director (``python -m hawedit.v8``)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hawedit.atomic_fs import write_text_atomic
from hawedit.audio_craft import AudioCraftError
from hawedit.blind_eval_protocol import BlindEvalError
from hawedit.captions import find_ffmpeg
from hawedit.causal_taste import CausalTasteError
from hawedit.cli import machine_readable_stdout, use_utf8_streams
from hawedit.delivery import DeliveryError
from hawedit.editorial import EditorialVerificationError, OtioAdapterError
from hawedit.gpu_scheduler import GpuScheduleError, ReleaseBomError
from hawedit.ingest import IngestError, probe_duration_ms
from hawedit.render import RenderError
from hawedit.sentences import Sentence, segment_sentences
from hawedit.transcripts import Word
from hawedit.v8.asd import ActiveSpeakerError
from hawedit.v8.broll import BRollError
from hawedit.v8.cactus_mirage import CactusMirageError
from hawedit.v8.color_harmony import ColorHarmonyError
from hawedit.v8.compiler import (
    CachedDirectorScriptBrain,
    DirectorBackend,
    ReelQualityError,
    SubtitleEngine,
    V8ActiveSpeakerTrackerProtocol,
    V8ClipRendererProtocol,
    V8CompileConfig,
    V8CompileError,
    V8DirectorProtocol,
    V8SubtitleRendererProtocol,
    compile_v8_clip,
    export_v8_editorial_artifacts,
    load_transcript_words,
    parse_sentence_indices,
    parse_word_fix_specs,
    remux_v8_clip_subtitles,
    select_clip_span_from_sentences,
)
from hawedit.v8.delivery_pack import (
    DeliveryPackError,
    write_client_delivery_pack,
    write_client_review_html,
)
from hawedit.v8.director import DirectorUnavailable, LocalDirectorModality
from hawedit.v8.doctor import format_doctor_report, run_v8_doctor
from hawedit.v8.editorial_polish import EditorialPolishError
from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, compile_v8_episode
from hawedit.v8.episode_proxy import EpisodeProxyError
from hawedit.v8.localization import translate_sidecar
from hawedit.v8.omni_http_asr import OmniHttpAsrError
from hawedit.v8.retention_loop import RetentionLoopError
from hawedit.v8.schema import DirectorScriptError, resolve_platform_duration_budget
from hawedit.v8.story_editor import StoryEditorError
from hawedit.v8.style_cloner import StyleClonerError
from hawedit.v8.styles import CLIENT_STYLE_PRESETS
from hawedit.v8.tiktok_subs import TikTokSubtitleError
from hawedit.v8.visual_aware import VisualAwareError
from hawedit.v8.youtube import resolve_youtube_source
from hawedit.visual_saliency import VisualSaliencyError

__all__ = [
    "build_bom_audit_parser",
    "build_calibrate_parser",
    "build_compile_parser",
    "build_doctor_parser",
    "build_episode_parser",
    "build_otio_export_parser",
    "build_parser",
    "build_remux_subs_parser",
    "main",
]

_STYLE_CHOICES = tuple(CLIENT_STYLE_PRESETS.keys())

_REAL_COMPILE_V8_CLIP = compile_v8_clip

_V8_CLI_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    ActiveSpeakerError,
    AudioCraftError,
    BRollError,
    BlindEvalError,
    CactusMirageError,
    CausalTasteError,
    ColorHarmonyError,
    DeliveryError,
    DeliveryPackError,
    DirectorScriptError,
    DirectorUnavailable,
    EditorialPolishError,
    EditorialVerificationError,
    EpisodeProxyError,
    GpuScheduleError,
    IngestError,
    OmniHttpAsrError,
    OtioAdapterError,
    ReelQualityError,
    ReleaseBomError,
    RenderError,
    RetentionLoopError,
    StoryEditorError,
    StyleClonerError,
    TikTokSubtitleError,
    V8CompileError,
    V8EpisodeError,
    VisualAwareError,
    VisualSaliencyError,
)


def _has_explicit_flag(argv: Sequence[str], flag: str) -> bool:
    prefix = f"{flag}="
    for tok in argv:
        if tok == "--":
            break
        if tok == flag or tok.startswith(prefix):
            return True
    return False


def _validate_contradictory_flags(args: argparse.Namespace) -> None:
    """Fail-stop when mutually exclusive CLI flags are combined."""
    contradictions: tuple[tuple[bool, str, str], ...] = (
        (
            bool(getattr(args, "no_local_vlm", False))
            and getattr(args, "vlm_backend", None) not in (None, "off"),
            "--no-local-vlm",
            f"--vlm-backend {getattr(args, 'vlm_backend', None)}",
        ),
        (
            bool(getattr(args, "show_cards", False)) and bool(getattr(args, "no_cards", False)),
            "--show-cards",
            "--no-cards",
        ),
        (
            bool(getattr(args, "show_hook_banner", False))
            and bool(getattr(args, "no_hook_banner", False)),
            "--show-hook-banner",
            "--no-hook-banner",
        ),
        (
            bool(getattr(args, "mirage_qa", False)) and bool(getattr(args, "no_mirage_qa", False)),
            "--mirage-qa",
            "--no-mirage-qa",
        ),
        (
            bool(getattr(args, "audio_proofread", False))
            and bool(getattr(args, "no_audio_proofread", False)),
            "--audio-proofread",
            "--no-audio-proofread",
        ),
        (
            bool(getattr(args, "allow_web_stock", False))
            and bool(getattr(args, "no_web_stock", False)),
            "--allow-web-stock",
            "--no-web-stock",
        ),
        (
            bool(getattr(args, "progress_bar", False))
            and bool(getattr(args, "no_progress_bar", False)),
            "--progress-bar",
            "--no-progress-bar",
        ),
    )
    for conflict, a_flag, b_flag in contradictions:
        if conflict:
            raise ValueError(f"Contradictory CLI flags cannot be combined: {a_flag} and {b_flag}")


def _resolve_cli_style_preset(args: argparse.Namespace) -> str:
    pack_path = getattr(args, "style_pack", None)
    if pack_path is not None:
        from hawedit.v8.style_cloner import load_style_pack_zip
        from hawedit.v8.styles import register_custom_style_preset

        loaded = load_style_pack_zip(Path(pack_path))
        register_custom_style_preset(loaded)
        return loaded.name
    return str(args.style_preset)


def _add_shared_v9_style_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--style-preset",
        choices=_STYLE_CHOICES,
        default="viral_gold",
        help="Client subtitle/brand preset (D-388).",
    )
    p.add_argument(
        "--style-pack",
        type=Path,
        default=None,
        help="Optional portable cloned .stylepack.zip overriding --style-preset (D-417).",
    )
    p.add_argument(
        "--brand-accent-hex",
        type=str,
        default=None,
        help="Optional #RRGGBB brand accent override.",
    )
    p.add_argument(
        "--speaker-name",
        type=str,
        default=None,
        help="Optional Kurdish speaker lower-third name (e.g. 'هاوژین').",
    )
    p.add_argument(
        "--speaker-role",
        type=str,
        default=None,
        help="Optional Kurdish speaker lower-third role (e.g. 'پێشکەشکار').",
    )
    p.add_argument(
        "--end-card-title",
        type=str,
        default=None,
        help="Optional Kurdish outro CTA end-card title (final 2.0 s).",
    )
    p.add_argument(
        "--end-card-subtitle",
        type=str,
        default=None,
        help="Optional Kurdish outro CTA end-card subtitle.",
    )
    p.add_argument(
        "--end-card-handle",
        type=str,
        default=None,
        help="Optional social handle pill on the outro end card (e.g. '@hawedit').",
    )
    p.add_argument(
        "--local-modality",
        choices=("omni", "vision", "text"),
        default=None,
        help="Explicit modality for --director local-omni (D-391).",
    )
    p.add_argument(
        "--progress-bar",
        action="store_true",
        help="Opt-in top progress bar overlay (off by default in V18 clean mode).",
    )
    p.add_argument(
        "--show-hook-banner",
        action="store_true",
        help="Opt-in 0-3 s top Kurdish hook banner overlay (enabled by default in --pro).",
    )
    p.add_argument(
        "--no-hook-banner",
        action="store_true",
        help="Explicitly disable 0-3 s top Kurdish hook banner overlay (even in --pro).",
    )
    p.add_argument(
        "--show-cards",
        action="store_true",
        help="Opt-in mid-clip stat/insight/VS cards overlay (enabled by default in --pro).",
    )
    p.add_argument(
        "--no-cards",
        action="store_true",
        help="Explicitly disable mid-clip stat/insight/VS cards overlay (even in --pro).",
    )
    p.add_argument(
        "--keep-overlay",
        action="store_true",
        help="Keep bulky intermediate .v8.overlay.mov after successful encode & grill.",
    )
    p.add_argument(
        "--measure-vmaf",
        action="store_true",
        help="Measure true per-clip libvmaf against a temporary CRF-4 reference (D-400).",
    )
    p.add_argument(
        "--music-stem",
        type=Path,
        default=None,
        help="Optional 16-bit PCM WAV music bed looped & phrase-ducked under speech (D-401).",
    )
    p.add_argument(
        "--music-stem-dir",
        type=Path,
        default=None,
        help="Optional directory of provenance-verified CC0 <mood>.wav music stems (D-425).",
    )
    p.add_argument(
        "--render-tier",
        choices=("draft", "master"),
        default="master",
        help="Render tier: 'draft' (fast 480x854 preview) or 'master' (1080p deliverable, D-425).",
    )
    p.add_argument(
        "--keep-clean-base",
        action="store_true",
        default=None,
        help="Keep .v8.clean.mp4 for 15-second remux-subs typo fixes (default on in --pro).",
    )
    p.add_argument(
        "--no-keep-clean-base",
        action="store_false",
        dest="keep_clean_base",
        help="Disable subtitle-free .v8.clean.mp4 retention.",
    )
    p.add_argument(
        "--audio-proofread",
        action="store_true",
        help="Force clip WAV audio proofreading on an audio-capable backend (strict fail-stop).",
    )
    p.add_argument(
        "--no-audio-proofread",
        action="store_true",
        help="Explicitly disable automatic audio proofreading on Gemini/omni directors.",
    )
    p.add_argument(
        "--vlm-backend",
        choices=("auto", "cuda-4b", "cactus-mirage", "off"),
        default=None,
        help="Explicit local visual awareness backend (auto, cuda-4b, cactus-mirage, or off).",
    )
    p.add_argument(
        "--mirage-qa",
        action="store_true",
        help="Enable strict Cactus Mirage zero-VRAM CPU B-roll QA & object safe zones (D-424).",
    )
    p.add_argument(
        "--no-mirage-qa",
        action="store_true",
        help="Disable Cactus Mirage CPU B-roll QA & object safe zones.",
    )
    p.add_argument(
        "--max-broll-items",
        type=int,
        default=4,
        help="Maximum verified B-roll cutaways per reel (default 4, D-424).",
    )
    p.add_argument(
        "--confidential",
        action="store_true",
        help=(
            "Strict zero-egress mode: refuses non-ZDR Gemini API, external web stock, "
            "YouTube downloads, and non-loopback local-omni/ASR URLs (D-409)."
        ),
    )
    p.add_argument(
        "--graphic-det-onnx",
        type=Path,
        default=None,
        help="Optional CPU-ONNX DBNet text/graphic box detector (e.g. PP-OCRv5_mobile_det.onnx).",
    )
    p.add_argument(
        "--graphic-det-sha256",
        type=str,
        default=None,
        help="Optional 64-char SHA-256 hex pin for --graphic-det-onnx (strict fail-stop).",
    )
    p.add_argument(
        "--pose-onnx",
        type=Path,
        default=None,
        help="Optional CPU-ONNX RTMPose/RTMW hand & gesture detector (0 MiB GPU VRAM).",
    )
    p.add_argument(
        "--pose-onnx-sha256",
        type=str,
        default=None,
        help="Optional 64-char SHA-256 hex pin for --pose-onnx (strict fail-stop).",
    )
    p.add_argument(
        "--cut-picker-mode",
        choices=("stock", "guarded", "unrestricted"),
        default="stock",
        help="Audio cut-boundary RMS valley picker mode (default: stock).",
    )
    p.add_argument(
        "--camera-planner",
        choices=("locked", "semi-markov"),
        default="locked",
        help="Virtual camera planner mode (default: locked).",
    )
    p.add_argument(
        "--export-otio",
        action="store_true",
        help="Verify and atomically write signed .editorial_plan.json + OTIO 0.18.1 .v8.otio.",
    )
    p.add_argument(
        "--platform-profile",
        choices=("reels", "tiktok", "shorts", "generic"),
        default="reels",
        help="Target short-form platform UI safe-zone profile (default: reels).",
    )
    p.add_argument(
        "--lang",
        choices=("ckb", "en", "ar", "auto"),
        default="ckb",
        help="Editorial language profile: ckb (Sorani Kurdish), en, ar, or auto (default: ckb).",
    )
    p.add_argument(
        "--speech-rescue",
        choices=("off", "auto", "wpe", "gtcrn"),
        default="auto",
        help="Adaptive speech rescue mode: off, auto (clean passthrough), wpe, or gtcrn.",
    )
    p.add_argument(
        "--gtcrn-onnx",
        type=Path,
        default=None,
        help="Optional Apache-2.0 GTCRN ONNX denoiser path for --speech-rescue gtcrn/auto.",
    )
    p.add_argument(
        "--hwdecode",
        choices=("auto", "cuda", "off"),
        default="auto",
        help="Input video hardware decode mode (auto, cuda fail-stop, or off).",
    )
    p.add_argument(
        "--lut-path",
        type=Path,
        default=None,
        help="Optional provenance-verified Adobe .cube brand look LUT applied pre-subtitles.",
    )
    p.add_argument(
        "--no-defer-split-hook",
        action="store_true",
        help="Allow 50/50 split-screen during 0..2.6s hook banner (uses safe top-band 110px).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the single-clip ``python -m hawedit.v8`` argument parser."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8",
        description="HawEdit V8/V9 Lean Multimodal Director clip compiler.",
    )
    p.add_argument("source", type=Path, help="Source video path.")
    p.add_argument("--transcript", type=Path, required=True, help="Aligned transcript JSON.")
    p.add_argument("--sentences", type=str, required=True, help="Sentence range, e.g. '86-87'.")
    p.add_argument("--out-dir", type=Path, required=True, help="Output directory.")
    p.add_argument("--director", choices=("gemini", "local-omni", "offline"), default="offline")
    p.add_argument(
        "--director-script",
        type=Path,
        default=None,
        help="Replay a saved DirectorScript JSON deterministically (zero LLM call).",
    )
    p.add_argument("--sub-engine", choices=("skia", "libass", "hyperframes"), default="skia")
    p.add_argument("--clip-id", type=str, default=None)
    p.add_argument("--fps", type=float, default=25.0)
    p.add_argument("--encoder", type=str, default="h264_nvenc")
    p.add_argument("--condense", action="store_true", help="Condense long stories to 30-48s.")
    p.add_argument("--cold-open", action="store_true", help="Prepend a 1.8-3.4s payoff hook.")
    p.add_argument("--silence-threshold-ms", type=int, default=650)
    p.add_argument("--silence-target-gap-ms", type=int, default=190)
    p.add_argument("--no-excise-fillers", action="store_true")
    p.add_argument("--no-progress-bar", action="store_true")
    p.add_argument("--asd-onnx", type=Path, default=None, help="Optional Light-ASD ONNX model.")
    p.add_argument("--director-model", type=str, default=None)
    p.add_argument(
        "--fast-model",
        type=str,
        default=None,
        help="Optional fast secondary model override for verify/polish/critique (D-415).",
    )
    p.add_argument("--omni-url", type=str, default=None)
    p.add_argument("--no-critique", action="store_true")
    p.add_argument("--no-asd", action="store_true")
    p.add_argument(
        "--no-local-vlm",
        action="store_true",
        help="Disable local §7 VideoChat3-4B / TimeLens2-4B visual grounding.",
    )
    p.add_argument("--no-cinema-grade", action="store_true")
    p.add_argument(
        "--music-mood",
        choices=("none", "curious", "cinematic", "energetic"),
        default="none",
        help="Optional subtle CC0 procedural voice-ducked ambient music bed (D-395).",
    )
    p.add_argument(
        "--client-pack",
        action="store_true",
        help="Emit full ClientDeliveryPack (.srt, .edl, .otio, .cover.png, client-review.html).",
    )
    p.add_argument(
        "--broll-dir",
        type=Path,
        default=None,
        help="Optional local commercial B-roll folder for content-aware visual cutaways.",
    )
    p.add_argument(
        "--pro",
        action="store_true",
        help=(
            "One-command #1 Pro Kurdish Reel preset: enables HyperFrames motion graphics, "
            "curious Rhodes voice-ducked music bed, cold-open hook, semantic multi-cut story "
            "editing, cinema grade, active-speaker tracking, and critique."
        ),
    )
    _add_shared_v9_style_flags(p)
    return p


build_compile_parser = build_parser


def build_episode_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 episode`` full-episode batch parser (D-389)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 episode",
        description="HawEdit V9 full-episode multi-reel compiler & client delivery pack.",
    )
    p.add_argument("source", help="Full source episode file or YouTube video URL.")
    p.add_argument(
        "--source-library", type=Path, help="Directory for cached YouTube source videos."
    )
    p.add_argument("--out-dir", type=Path, required=True, help="Output directory.")
    p.add_argument("--transcript", type=Path, default=None, help="Aligned transcript JSON.")
    p.add_argument(
        "--use-omni-asr",
        action="store_true",
        help="Run Stage 0/1 WSL OmniASR automatically when --transcript is omitted.",
    )
    p.add_argument(
        "--asr-backend",
        choices=("auto", "omni-wsl", "omni-http", "faster-whisper"),
        default="auto",
        help=(
            "Stage-1 ASR backend when --transcript is omitted: auto (uses faster-whisper "
            "for --lang en when installed), omni-wsl, omni-http, or faster-whisper."
        ),
    )
    p.add_argument(
        "--asr-model",
        type=str,
        default=None,
        help=(
            "Optional ASR model override for --asr-backend omni-http "
            "(default: kurdish-omniasr-7b) or faster-whisper (default: large-v3-turbo)."
        ),
    )
    p.add_argument(
        "--asr-url",
        type=str,
        action="append",
        default=[],
        help=(
            "Live Kurdish OmniASR 7B HTTP endpoint URL (repeatable; supports "
            "'asr_url|align_url' same-GPU pairing, D-400/D-401)."
        ),
    )
    p.add_argument(
        "--align-url",
        type=str,
        action="append",
        default=[],
        help="Optional live CTC-1B aligner URL paired 1:1 with --asr-url (D-401).",
    )
    p.add_argument("--subtitles", choices=("ar", "en"), action="append", default=[])
    p.add_argument("--dub", choices=("ar", "en"), action="append", default=[])
    p.add_argument("--translation-model", help="Model ID on the local subtitle server")
    p.add_argument("--max-clips", type=int, default=3)
    p.add_argument("--min-duration-ms", type=int, default=28_000)
    p.add_argument("--max-duration-ms", type=int, default=68_000)
    p.add_argument("--min-separation-ms", type=int, default=30_000)
    p.add_argument(
        "--sentences",
        type=str,
        action="append",
        default=None,
        help="Optional explicit sentence range override (repeatable, e.g. --sentences 86-87).",
    )
    p.add_argument(
        "--audio-wav", type=Path, default=None, help="Optional pre-extracted 16 kHz WAV."
    )
    p.add_argument("--director", choices=("gemini", "local-omni", "offline"), default="offline")
    p.add_argument("--sub-engine", choices=("skia", "libass", "hyperframes"), default="skia")
    p.add_argument("--fps", type=float, default=25.0)
    p.add_argument("--encoder", type=str, default="h264_nvenc")
    p.add_argument("--condense", action="store_true", help="Condense long stories to 30-48s.")
    p.add_argument("--cold-open", action="store_true", help="Prepend a 1.8-3.4s payoff hook.")
    p.add_argument("--silence-threshold-ms", type=int, default=650)
    p.add_argument("--silence-target-gap-ms", type=int, default=190)
    p.add_argument("--no-excise-fillers", action="store_true")
    p.add_argument("--no-progress-bar", action="store_true")
    p.add_argument("--asd-onnx", type=Path, default=None)
    p.add_argument("--director-model", type=str, default=None)
    p.add_argument(
        "--fast-model",
        type=str,
        default=None,
        help="Optional fast secondary model override for verify/polish/critique (D-415).",
    )
    p.add_argument("--omni-url", type=str, default=None)
    p.add_argument("--no-critique", action="store_true")
    p.add_argument("--no-asd", action="store_true")
    p.add_argument("--no-cinema-grade", action="store_true")
    p.add_argument(
        "--story-mode",
        choices=("auto", "semantic-multicut", "legacy"),
        default="auto",
        help="V10.2 story selection mode (semantic-multicut default for gemini/local-omni).",
    )
    p.add_argument(
        "--broll-dir",
        type=Path,
        default=None,
        help="Optional local commercial B-roll folder for content-aware visual cutaways.",
    )
    p.add_argument(
        "--allow-web-stock",
        action="store_true",
        help=(
            "Allow commercial-safe stock-media searches "
            "(enabled by default in --pro unless confidential)."
        ),
    )
    p.add_argument(
        "--no-web-stock",
        action="store_true",
        help="Explicitly disable external web stock B-roll searches (even in --pro).",
    )
    p.add_argument(
        "--no-broll",
        action="store_true",
        help="Disable content-aware B-roll cutaways & Top-PiP overlays.",
    )
    p.add_argument(
        "--no-banter-split",
        action="store_true",
        help="Disable automatic 50/50 split-screen on dual-speaker banter wide shots.",
    )
    p.add_argument(
        "--music-mood",
        choices=("none", "curious", "cinematic", "energetic"),
        default="curious",
        help="Optional subtle CC0 procedural voice-ducked ambient music bed (D-395).",
    )
    p.add_argument(
        "--no-overgenerate",
        action="store_true",
        help="Disable candidate over-generation and quarantine promotion.",
    )
    p.add_argument(
        "--no-local-vlm",
        action="store_true",
        help="Disable local §7 VideoChat3-4B / TimeLens2-4B visual grounding.",
    )
    p.add_argument(
        "--calibration-profile",
        type=Path,
        default=None,
        help="Optional bounded ±15%% retention calibration profile JSON (D-401).",
    )
    p.add_argument(
        "--pipeline-workers",
        type=int,
        default=3,
        help=(
            "Bounded concurrent clip pipeline workers with NVENC semaphore gate "
            "(default: 3; auto-scales to 4 on >=2 GPUs when not explicitly set)."
        ),
    )
    p.add_argument(
        "--pro",
        action="store_true",
        help=(
            "One-command #1 Pro Kurdish Reel preset: enables HyperFrames motion graphics, "
            "curious Rhodes voice-ducked music bed, cold-open hook, semantic multi-cut story "
            "editing, cinema grade, active-speaker tracking, and critique."
        ),
    )
    _add_shared_v9_style_flags(p)
    return p


def build_doctor_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 doctor`` preflight diagnostic parser (D-391)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 doctor",
        description="HawEdit V8/V9 team preflight diagnostic doctor.",
    )
    p.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    p.add_argument("--work-dir", type=Path, default=None, help="Drive/path for disk space check.")
    p.add_argument("--omni-url", type=str, default=None, help="Local OpenAI-compatible server URL.")
    p.add_argument(
        "--live-check",
        action="store_true",
        help="Perform live zero-token cloud API auth/quota metadata probe (D-417).",
    )
    return p


def build_remux_subs_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 remux-subs`` fast subtitle fix parser (D-401)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 remux-subs",
        description="Apply 1:1 Kurdish word fixes and re-composite subtitles in ~15 seconds.",
    )
    p.add_argument("target", type=Path, help="Compiled .v8.mp4 or .words.json path.")
    p.add_argument(
        "--fix",
        type=str,
        action="append",
        default=[],
        help="1:1 word repair in 'IDX=CORRECTED_WORD' form (repeatable).",
    )
    p.add_argument(
        "--corrections",
        type=Path,
        default=None,
        help="Optional fixes JSON exported from client-review.html.",
    )
    p.add_argument(
        "--hook-title",
        type=str,
        default=None,
        help="Optional Sorani Kurdish hook banner title override (D-417).",
    )
    p.add_argument(
        "--cover-at",
        type=float,
        default=None,
        help="Optional cover frame timestamp in seconds (default: smart hook cover picker).",
    )
    p.add_argument("--encoder", type=str, default="h264_nvenc")
    p.add_argument("--measure-vmaf", action="store_true")
    p.add_argument("--keep-overlay", action="store_true")
    p.add_argument("--no-grill", action="store_true")
    return p


def _run_remux_subs_cli(argv: Sequence[str]) -> int:
    args = build_remux_subs_parser().parse_args(list(argv))
    with machine_readable_stdout() as report_stream:
        try:
            repairs = (
                parse_word_fix_specs(args.fix, corrections_json=args.corrections)
                if (args.fix or args.corrections is not None)
                else ()
            )
            res = remux_v8_clip_subtitles(
                args.target,
                repairs,
                hook_title_ckb=args.hook_title,
                cover_at_seconds=args.cover_at,
                measure_vmaf=bool(args.measure_vmaf),
                encoder=args.encoder,
                keep_overlay=bool(args.keep_overlay),
                enable_grill=not args.no_grill,
            )
        except _V8_CLI_ERRORS as exc:
            print(f"hawedit.v8 remux-subs error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res.to_dict(), ensure_ascii=False), file=report_stream)
    return 0


def build_clone_style_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 clone-style`` AI Style Cloner parser (D-417)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 clone-style",
        description="Clone a reference Short/Reel palette & motion style into a .zip style pack.",
    )
    p.add_argument("reference", type=Path, help="Reference Short/Reel MP4 video.")
    p.add_argument("--name", type=str, required=True, help="Slug name for the cloned style preset.")
    p.add_argument("--out", type=Path, required=True, help="Output .stylepack.zip path.")
    p.add_argument(
        "--backend",
        choices=("offline-cv", "gemini", "local-omni"),
        default="offline-cv",
        help="Style extraction backend (default: offline-cv).",
    )
    p.add_argument("--display-name", type=str, default=None)
    return p


def _run_clone_style_cli(argv: Sequence[str]) -> int:
    from hawedit.v8.style_cloner import StyleClonerError, clone_style_from_video

    args = build_clone_style_parser().parse_args(list(argv))
    with machine_readable_stdout() as report_stream:
        try:
            res = clone_style_from_video(
                args.reference,
                name=args.name,
                out_zip=args.out,
                backend=args.backend,
                display_name=args.display_name,
            )
        except (StyleClonerError, OSError, ValueError) as exc:
            print(f"hawedit.v8 clone-style error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2), file=report_stream)
    return 0


def build_collections_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 collections`` thematic series parser (D-417)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 collections",
        description="Cluster rendered Kurdish reels into numbered multi-part thematic series.",
    )
    p.add_argument("dirs", type=Path, nargs="+", help="One or more episode output directories.")
    p.add_argument("--out", type=Path, required=True, help="Output collections.json path.")
    p.add_argument("--min-cluster-size", type=int, default=2)
    p.add_argument("--similarity-threshold", type=float, default=0.16)
    p.add_argument(
        "--stitch-dir",
        type=Path,
        default=None,
        help="Optional directory to render stitched compilation MP4s for each discovered series.",
    )
    return p


def _run_collections_cli(argv: Sequence[str]) -> int:
    from hawedit.v8.collections import (
        CollectionError,
        build_thematic_collections,
        stitch_collection_compilation,
    )

    args = build_collections_parser().parse_args(list(argv))
    with machine_readable_stdout() as report_stream:
        try:
            manifest = build_thematic_collections(
                args.dirs,
                out_path=args.out,
                min_cluster_size=args.min_cluster_size,
                similarity_threshold=args.similarity_threshold,
            )
            stitched: dict[str, str] = {}
            if args.stitch_dir is not None:
                args.stitch_dir.mkdir(parents=True, exist_ok=True)
                for col in manifest.collections:
                    mp4_out = stitch_collection_compilation(
                        col, args.stitch_dir / f"{col.collection_id}.compilation.mp4"
                    )
                    stitched[col.collection_id] = str(mp4_out)
            doc = manifest.to_dict()
            if stitched:
                doc["stitched_compilations"] = stitched
        except (CollectionError, OSError, ValueError) as exc:
            print(f"hawedit.v8 collections error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(doc, ensure_ascii=False, indent=2), file=report_stream)
    return 0


def build_nle_export_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 nle-export`` native NLE project parser (D-417)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 nle-export",
        description="Export finished V8 clip to CapCut, Premiere FCP7 XML, or Final Cut FCPXML.",
    )
    p.add_argument(
        "target", type=Path, help="Finished .v8.mp4, .v8.clean.mp4, or .words.json path."
    )
    p.add_argument(
        "--format",
        choices=("capcut", "premiere", "fcpxml", "all"),
        default="all",
        help="Target NLE format (default: all).",
    )
    p.add_argument("--out-dir", type=Path, default=None, help="Optional output directory.")
    p.add_argument(
        "--write-capcut-draft",
        action="store_true",
        help="Also install the CapCut draft directly into the local CapCut drafts folder.",
    )
    p.add_argument(
        "--capcut-drafts-root",
        type=Path,
        default=None,
        help="Optional explicit CapCut drafts folder root.",
    )
    return p


def _load_nle_metadata_from_words_json(
    clip_target: Path,
) -> tuple[tuple[Any, ...], tuple[Any, ...], Path | None]:
    """Load persisted NLE camera punches, J/L-cut offsets, and LUT path from ``.words.json``."""
    from hawedit.v8.nle_export import NLECameraPunch, NLEJLCutOffset

    name = clip_target.name
    clip_id = clip_target.stem
    for suffix in (".v8.clean.mp4", ".v8.mp4", ".words.json", ".director.json", ".v8.srt"):
        if name.endswith(suffix):
            clip_id = name[: -len(suffix)]
            break
    words_path = clip_target.parent / f"{clip_id}.words.json"
    if not words_path.is_file():
        return (), (), None
    try:
        meta = json.loads(words_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (), (), None
    if not isinstance(meta, dict):
        return (), (), None

    punches: list[NLECameraPunch] = []
    raw_punches = meta.get("nle_camera_punches")
    if isinstance(raw_punches, list):
        for item in raw_punches:
            if not isinstance(item, dict):
                continue
            try:
                s_ms = int(item["start_ms"])
                e_ms = int(item["end_ms"])
                if e_ms > s_ms >= 0:
                    punches.append(
                        NLECameraPunch(
                            start_ms=s_ms,
                            end_ms=e_ms,
                            scale_start=float(item.get("scale_start", 1.0)),
                            scale_end=float(item.get("scale_end", 1.12)),
                            kind=str(item.get("kind", "punch_in")),
                        )
                    )
            except (KeyError, TypeError, ValueError):
                continue

    jl_offsets: list[NLEJLCutOffset] = []
    raw_jl = meta.get("nle_jl_cut_offsets_ms")
    if isinstance(raw_jl, list):
        for item in raw_jl:
            if not isinstance(item, dict):
                continue
            try:
                jl_offsets.append(
                    NLEJLCutOffset(
                        cut_ms=int(item["cut_ms"]),
                        offset_ms=int(item["offset_ms"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue

    raw_lut = meta.get("lut_path")
    lut_p = Path(raw_lut) if isinstance(raw_lut, str) and raw_lut.strip() else None
    return tuple(punches), tuple(jl_offsets), lut_p


def _run_nle_export_cli(argv: Sequence[str]) -> int:
    from hawedit.v8.nle_export import (
        NLEExportError,
        export_all_nle_projects,
        export_nle_project,
    )

    args = build_nle_export_parser().parse_args(list(argv))
    with machine_readable_stdout() as report_stream:
        try:
            punches, jl_offsets, lut_p = _load_nle_metadata_from_words_json(args.target)
            if args.format == "all":
                results = export_all_nle_projects(
                    args.target,
                    out_dir=args.out_dir,
                    write_capcut_draft=bool(args.write_capcut_draft),
                    capcut_drafts_root=args.capcut_drafts_root,
                    camera_punches=punches,
                    jl_cut_offsets_ms=jl_offsets,
                    lut_path=lut_p,
                )
                payload: dict[str, Any] = {"exports": [r.to_dict() for r in results]}
            else:
                res = export_nle_project(
                    args.target,
                    fmt=args.format,
                    out_dir=args.out_dir,
                    write_capcut_draft=bool(args.write_capcut_draft),
                    capcut_drafts_root=args.capcut_drafts_root,
                    camera_punches=punches,
                    jl_cut_offsets_ms=jl_offsets,
                    lut_path=lut_p,
                )
                payload = res.to_dict()
        except (NLEExportError, OSError, ValueError) as exc:
            print(f"hawedit.v8 nle-export error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=report_stream)
    return 0


def build_otio_export_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 otio-export`` Editorial IR / OTIO 0.18.1 parser."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 otio-export",
        description=(
            "Build, verify, round-trip check, and atomically write signed EditorialPlan JSON "
            "and OpenTimelineIO 0.18.1 .otio from finished V8 clip sidecars."
        ),
    )
    p.add_argument(
        "target",
        type=Path,
        help="Finished V8 clip target (.v8.mp4, .director.json, .words.json, or .v8.clean.mp4).",
    )
    p.add_argument(
        "--source-mp4",
        type=Path,
        default=None,
        help="Optional source MP4 path (defaults to target MP4 or sibling <clip_id>.v8.mp4).",
    )
    p.add_argument(
        "--out-otio",
        type=Path,
        default=None,
        help="Optional output OTIO 0.18.1 path (defaults to <dir>/<clip_id>.v8.otio).",
    )
    p.add_argument(
        "--out-plan",
        type=Path,
        default=None,
        help=(
            "Optional output signed EditorialPlan JSON path "
            "(defaults to <dir>/<clip_id>.editorial_plan.json)."
        ),
    )
    return p


def _resolve_otio_export_paths(
    target: Path,
    *,
    source_mp4: Path | None,
    out_otio: Path | None,
    out_plan: Path | None,
) -> tuple[str, Path, Path, Path, Path, Path, Path]:
    name = target.name
    for suffix in (
        ".editorial_plan.json",
        ".camera_plan.json",
        ".director.json",
        ".words.json",
        ".saliency.json",
        ".v8.otio",
        ".v8.clean.mp4",
        ".v8.mp4",
    ):
        if name.endswith(suffix):
            clip_id = name[: -len(suffix)]
            break
    else:
        clip_id = target.stem
    out_dir = target.parent
    director_json = out_dir / f"{clip_id}.director.json"
    words_json = out_dir / f"{clip_id}.words.json"
    saliency_json = out_dir / f"{clip_id}.saliency.json"
    resolved_source = (
        source_mp4
        if source_mp4 is not None
        else (
            target
            if (target.suffix.lower() == ".mp4" and target.is_file())
            else (out_dir / f"{clip_id}.v8.mp4")
        )
    )
    resolved_plan = (
        out_plan if out_plan is not None else (out_dir / f"{clip_id}.editorial_plan.json")
    )
    resolved_otio = out_otio if out_otio is not None else (out_dir / f"{clip_id}.v8.otio")
    return (
        clip_id,
        director_json,
        words_json,
        saliency_json,
        resolved_source,
        resolved_plan,
        resolved_otio,
    )


def _run_otio_export_cli(argv: Sequence[str]) -> int:
    args = build_otio_export_parser().parse_args(list(argv))
    with machine_readable_stdout() as report_stream:
        try:
            (
                clip_id,
                director_json,
                words_json,
                saliency_json,
                source_mp4,
                out_plan,
                out_otio,
            ) = _resolve_otio_export_paths(
                args.target,
                source_mp4=args.source_mp4,
                out_otio=args.out_otio,
                out_plan=args.out_plan,
            )
            camera_plan_json = director_json.parent / f"{clip_id}.camera_plan.json"
            summary = export_v8_editorial_artifacts(
                director_json_path=director_json,
                words_json_path=words_json,
                source_mp4=source_mp4,
                out_plan_path=out_plan,
                out_otio_path=out_otio,
                saliency_json_path=saliency_json if saliency_json.is_file() else None,
                camera_plan_json_path=(camera_plan_json if camera_plan_json.is_file() else None),
            )
        except _V8_CLI_ERRORS as exc:
            print(f"hawedit.v8 otio-export error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(summary, ensure_ascii=False), file=report_stream)
    return 0


def build_bom_audit_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 bom-audit`` release licence BOM auditor parser."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 bom-audit",
        description="Audit HawEdit release asset/licence BOM under a redistribution profile.",
    )
    p.add_argument(
        "--profile",
        choices=("studio-installation", "redistributed", "redistributed-software"),
        default="studio-installation",
        help="Target redistribution profile (default: studio-installation).",
    )
    p.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional JSON ReleaseBomManifest path (defaults to HawEdit built-in stack BOM).",
    )
    return p


def _default_hawedit_bom_manifest(
    profile: Any,
) -> Any:
    import hashlib
    import importlib.metadata

    from hawedit.captions import _default_fonts_dir, find_ffmpeg
    from hawedit.gpu_scheduler import BomAsset, ReleaseBomManifest
    from hawedit.wsl_setup import package_digest

    def _dist_info(pkg: str, fallback_ver: str) -> tuple[str, str]:
        try:
            dist = importlib.metadata.distribution(pkg)
            ver = dist.version
            meta_bytes = (dist.read_text("RECORD") or dist.read_text("METADATA") or ver).encode(
                "utf-8"
            )
            return ver, hashlib.sha256(meta_bytes).hexdigest()
        except importlib.metadata.PackageNotFoundError:
            return fallback_ver, hashlib.sha256(f"{pkg}:{fallback_ver}".encode()).hexdigest()

    def _file_or_label_sha(path: Path | None, label: str) -> str:
        if path is not None and path.is_file():
            with path.open("rb") as fh:
                return hashlib.file_digest(fh, "sha256").hexdigest()
        return hashlib.sha256(label.encode("utf-8")).hexdigest()

    hawedit_ver, _ = _dist_info("hawedit", "0.1.0")
    hawedit_sha = package_digest(Path(__file__).resolve().parents[1])
    hb_ver, hb_sha = _dist_info("uharfbuzz", "pinned")
    skia_ver, skia_sha = _dist_info("skia-python", "pinned")
    klpt_ver, klpt_sha = _dist_info("klpt", "0.1.7")
    ft_ver, ft_sha = _dist_info("fonttools", "pinned")

    font_path: Path | None = None
    try:
        font_dir = _default_fonts_dir()
        for cand in sorted(font_dir.glob("Vazirmatn*.ttf")):
            font_path = cand
            break
    except Exception:
        font_path = None
    ffmpeg_bin = find_ffmpeg()

    return ReleaseBomManifest(
        release_id=f"hawedit-{hawedit_ver}",
        profile=profile,
        assets=(
            BomAsset(
                name="hawedit",
                version=hawedit_ver,
                category="code",
                license_spdx="Apache-2.0",
                sha256=hawedit_sha,
                source_commit=f"hawedit-{hawedit_ver}",
                training_data_cleared=True,
                redistribution_profile="redistributed-software",
            ),
            BomAsset(
                name="uharfbuzz",
                version=hb_ver,
                category="code",
                license_spdx="Apache-2.0",
                sha256=hb_sha,
                source_commit=f"uharfbuzz-{hb_ver}",
                training_data_cleared=True,
                redistribution_profile="redistributed-software",
            ),
            BomAsset(
                name="skia-python",
                version=skia_ver,
                category="code",
                license_spdx="BSD-3-Clause",
                sha256=skia_sha,
                source_commit=f"skia-python-{skia_ver}",
                training_data_cleared=True,
                redistribution_profile="redistributed-software",
            ),
            BomAsset(
                name="fonttools",
                version=ft_ver,
                category="code",
                license_spdx="MIT",
                sha256=ft_sha,
                source_commit=f"fonttools-{ft_ver}",
                training_data_cleared=True,
                redistribution_profile="redistributed-software",
            ),
            BomAsset(
                name="klpt",
                version=klpt_ver,
                category="code",
                license_spdx="CC-BY-SA-4.0",
                sha256=klpt_sha,
                source_commit=f"klpt-{klpt_ver}",
                training_data_cleared=True,
                redistribution_profile="studio-installation",
            ),
            BomAsset(
                name="vazirmatn-font",
                version="33.003",
                category="fonts",
                license_spdx="OFL-1.1",
                sha256=_file_or_label_sha(font_path, "fonts:vazirmatn:33.003"),
                source_commit="v33.003",
                training_data_cleared=True,
                redistribution_profile="studio-installation",
            ),
            BomAsset(
                name="ffmpeg-libass",
                version="7.1",
                category="codecs",
                license_spdx="LGPL-2.1-or-later",
                sha256=_file_or_label_sha(ffmpeg_bin, "codecs:ffmpeg:7.1"),
                source_commit="ffmpeg-7.1",
                training_data_cleared=True,
                redistribution_profile="studio-installation",
            ),
        ),
    )


def _run_bom_audit_cli(argv: Sequence[str]) -> int:
    from hawedit.gpu_scheduler import (
        BomAsset,
        RedistributionProfile,
        ReleaseBomManifest,
        audit_release_bom,
    )

    args = build_bom_audit_parser().parse_args(list(argv))
    resolved_profile: RedistributionProfile = (
        "redistributed-software"
        if args.profile in ("redistributed", "redistributed-software")
        else "studio-installation"
    )
    with machine_readable_stdout() as report_stream:
        try:
            if args.manifest is not None:
                raw = json.loads(args.manifest.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ReleaseBomError(f"BOM manifest must be a JSON object: {args.manifest}")
                raw_assets = raw.get("assets")
                if not isinstance(raw_assets, list):
                    raise ReleaseBomError(f"BOM manifest missing 'assets' list: {args.manifest}")
                parsed_assets: list[BomAsset] = []
                for idx_a, item in enumerate(raw_assets):
                    if not isinstance(item, dict):
                        raise ReleaseBomError(
                            f"BOM manifest asset[{idx_a}] must be a JSON object: {args.manifest}"
                        )
                    try:
                        parsed_assets.append(
                            BomAsset(
                                name=item["name"],
                                version=item["version"],
                                category=item["category"],
                                license_spdx=item["license_spdx"],
                                sha256=item["sha256"],
                                source_commit=item.get("source_commit", "manifest"),
                                training_data_cleared=item.get("training_data_cleared", True),
                                redistribution_profile=item.get(
                                    "redistribution_profile", resolved_profile
                                ),
                            )
                        )
                    except (KeyError, TypeError, ValueError, ReleaseBomError) as exc:
                        raise ReleaseBomError(
                            f"Invalid BOM manifest asset[{idx_a}] in {args.manifest}: {exc}"
                        ) from exc
                assets = tuple(parsed_assets)
                manifest = ReleaseBomManifest(
                    release_id=str(raw.get("release_id") or args.manifest.stem),
                    profile=resolved_profile,
                    assets=assets,
                )
            else:
                manifest = _default_hawedit_bom_manifest(resolved_profile)

            report = audit_release_bom(manifest, raise_on_blocking=False)
            payload: dict[str, Any] = {
                "release_id": report.release_id,
                "profile": report.profile,
                "manifest_sha256": report.manifest_sha256,
                "total_assets": report.total_assets,
                "categories_present": sorted(report.categories_present),
                "strict_allowlist_compliant": report.strict_allowlist_compliant,
                "release_allowed": report.release_allowed,
                "blocking_conflicts": [
                    {
                        "asset_name": c.asset_name,
                        "asset_version": c.asset_version,
                        "category": c.category,
                        "license_spdx": c.license_spdx,
                        "code": c.code,
                        "severity": c.severity,
                        "message": c.message,
                    }
                    for c in report.blocking_conflicts
                ],
                "documented_obligations": [
                    {
                        "asset_name": c.asset_name,
                        "asset_version": c.asset_version,
                        "category": c.category,
                        "license_spdx": c.license_spdx,
                        "code": c.code,
                        "severity": c.severity,
                        "message": c.message,
                    }
                    for c in report.documented_obligations
                ],
            }
        except _V8_CLI_ERRORS as exc:
            print(f"hawedit.v8 bom-audit error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payload, ensure_ascii=False), file=report_stream)
    return 0 if report.release_allowed else 2


def build_calibrate_parser() -> argparse.ArgumentParser:
    """Construct the ``python -m hawedit.v8 calibrate`` retention loop parser (D-401)."""
    p = argparse.ArgumentParser(
        prog="python -m hawedit.v8 calibrate",
        description="Ingest SHA-bound blind ballots/platform metrics and fit ±15% weights.",
    )
    p.add_argument(
        "--ledger",
        type=Path,
        required=True,
        help="Append-only JSONL outcome ledger path.",
    )
    p.add_argument(
        "--ballot",
        type=Path,
        action="append",
        default=[],
        help="Schema-v2 hawedit-review.json blind ballot file (repeatable).",
    )
    p.add_argument(
        "--metrics",
        type=Path,
        action="append",
        default=[],
        help="Platform retention CSV/JSON export keyed by clip_sha256 (repeatable).",
    )
    p.add_argument(
        "--manifest",
        type=Path,
        action="append",
        default=[],
        help="Optional episode/clip manifest JSON to extract feature vectors (repeatable).",
    )
    p.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output path for fitted RetentionCalibrationProfile JSON.",
    )
    p.add_argument("--min-samples", type=int, default=10)
    return p


def _run_calibrate_cli(argv: Sequence[str]) -> int:
    from hawedit.v8.retention_loop import (
        extract_manifest_features,
        fit_bounded_calibration_profile,
        ingest_blind_ballots,
        ingest_platform_metrics,
    )

    args = build_calibrate_parser().parse_args(list(argv))
    with machine_readable_stdout() as report_stream:
        try:
            feats = extract_manifest_features(args.manifest) if args.manifest else {}
            ballot_recs = (
                ingest_blind_ballots(args.ballot, ledger_path=args.ledger, feature_map=feats)
                if args.ballot
                else ()
            )
            metric_recs = (
                ingest_platform_metrics(args.metrics, ledger_path=args.ledger, feature_map=feats)
                if args.metrics
                else ()
            )
            out_payload: dict[str, Any] = {
                "ledger": str(args.ledger),
                "ballots_ingested": len(ballot_recs),
                "metrics_ingested": len(metric_recs),
            }
            if args.out is not None:
                profile = fit_bounded_calibration_profile(args.ledger, min_samples=args.min_samples)
                profile.save(args.out)
                out_payload["calibration_profile"] = profile.to_dict()
                out_payload["output_path"] = str(args.out)
        except _V8_CLI_ERRORS as exc:
            print(f"hawedit.v8 calibrate error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(out_payload, ensure_ascii=False), file=report_stream)
    return 0


def _run_doctor_cli(argv: Sequence[str]) -> int:
    args = build_doctor_parser().parse_args(list(argv))
    if args.json:
        with machine_readable_stdout() as report_stream:
            try:
                report = run_v8_doctor(
                    work_dir=args.work_dir,
                    omni_url=args.omni_url,
                    live_check=bool(args.live_check),
                )
            except (OSError, ValueError) as exc:
                print(f"hawedit.v8 doctor error: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), file=report_stream)
    else:
        try:
            report = run_v8_doctor(
                work_dir=args.work_dir,
                omni_url=args.omni_url,
                live_check=bool(args.live_check),
            )
        except (OSError, ValueError) as exc:
            print(f"hawedit.v8 doctor error: {exc}", file=sys.stderr)
            return 2
        print(format_doctor_report(report))
    return 0 if report.ready_for_production else 2


def _run_episode_cli(argv: Sequence[str]) -> int:
    args = build_episode_parser().parse_args(list(argv))
    director_backend: DirectorBackend = args.director
    explicit_sub_engine = _has_explicit_flag(argv, "--sub-engine")
    sub_engine: SubtitleEngine = (
        "hyperframes" if (args.pro and not explicit_sub_engine) else args.sub_engine
    )
    local_modality: LocalDirectorModality | None = args.local_modality
    cold_open = True if args.pro else args.cold_open
    condense = True if args.pro else args.condense
    explicit_music_mood = _has_explicit_flag(argv, "--music-mood")
    music_mood: Any = (
        "curious"
        if (args.pro and not explicit_music_mood and args.music_mood == "none")
        else args.music_mood
    )
    story_mode: Any = (
        "semantic-multicut" if (args.pro and args.story_mode == "auto") else args.story_mode
    )
    # Bind duration defaults from the platform retention budget unless explicitly overridden.
    min_duration_explicit = _has_explicit_flag(argv, "--min-duration-ms")
    max_duration_explicit = _has_explicit_flag(argv, "--max-duration-ms")
    from hawedit.v8.cactus_mirage import resolve_mirage_paths

    mirage_staged = resolve_mirage_paths()[0] is not None
    enable_mirage_qa = (
        False
        if args.no_mirage_qa
        else (True if args.mirage_qa else (bool(args.pro and mirage_staged)))
    )
    vlm_backend: Any = (
        "off"
        if args.no_local_vlm
        else (args.vlm_backend if args.vlm_backend is not None else ("auto" if args.pro else None))
    )
    audio_proofread: bool | None = (
        False if args.no_audio_proofread else (True if args.audio_proofread else None)
    )
    camera_planner: Any = (
        "semi-markov"
        if (args.pro and not _has_explicit_flag(argv, "--camera-planner"))
        else args.camera_planner
    )
    cut_picker_mode: Any = (
        "guarded"
        if (args.pro and not _has_explicit_flag(argv, "--cut-picker-mode"))
        else args.cut_picker_mode
    )
    allow_web_stock = (
        False
        if (args.no_web_stock or args.confidential)
        else (True if args.pro else bool(args.allow_web_stock))
    )
    show_hook_banner = (
        False if args.no_hook_banner else (True if args.pro else bool(args.show_hook_banner))
    )
    show_cards = False if args.no_cards else (True if args.pro else bool(args.show_cards))

    with machine_readable_stdout() as report_stream:
        try:
            _validate_contradictory_flags(args)
            min_duration_ms, _target_duration_ms, max_duration_ms = (
                resolve_platform_duration_budget(
                    args.platform_profile,
                    min_duration_ms=args.min_duration_ms if min_duration_explicit else None,
                    max_duration_ms=args.max_duration_ms if max_duration_explicit else None,
                )
            )
            if args.confidential and "://" in args.source:
                raise V8EpisodeError(
                    "V8 confidential mode refuses external YouTube/URL source download"
                )
            source = (
                resolve_youtube_source(
                    args.source, args.source_library or args.out_dir / ".sources"
                )
                if "://" in args.source
                else Path(args.source)
            )
            sentence_ranges: tuple[tuple[int, ...], ...] | None = None
            if args.sentences:
                sentence_ranges = tuple(parse_sentence_indices(spec) for spec in args.sentences)
            cfg = V8EpisodeConfig(
                director=director_backend,
                sub_engine=sub_engine,
                max_clips=args.max_clips,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                min_separation_ms=args.min_separation_ms,
                condense=condense,
                cold_open=cold_open,
                fps=args.fps,
                encoder=args.encoder,
                cinema_grade=not args.no_cinema_grade,
                enable_critique=not args.no_critique,
                enable_asd=not args.no_asd,
                silence_threshold_ms=args.silence_threshold_ms,
                silence_target_gap_ms=args.silence_target_gap_ms,
                excise_fillers=not args.no_excise_fillers,
                progress_bar=bool(args.progress_bar and not args.no_progress_bar),
                show_hook_banner=show_hook_banner,
                show_cards=show_cards,
                keep_overlay=args.keep_overlay,
                keep_clean_base=(
                    args.keep_clean_base if args.keep_clean_base is not None else bool(args.pro)
                ),
                enable_audio_proofread=audio_proofread,
                style_preset=_resolve_cli_style_preset(args),
                brand_accent_hex=args.brand_accent_hex,
                speaker_name_ckb=args.speaker_name,
                speaker_role_ckb=args.speaker_role,
                end_card_title_ckb=args.end_card_title,
                end_card_subtitle_ckb=args.end_card_subtitle,
                end_card_handle=args.end_card_handle,
                director_model=args.director_model,
                fast_model=args.fast_model,
                omni_url=args.omni_url,
                local_modality=local_modality,
                asd_onnx_path=args.asd_onnx,
                story_mode=story_mode,
                subtitle_languages=tuple(args.subtitles),
                dub_languages=tuple(args.dub),
                translation_model=args.translation_model,
                allow_web_stock=allow_web_stock,
                enable_broll=not args.no_broll,
                broll_dir=args.broll_dir,
                enable_banter_split=not args.no_banter_split,
                music_mood=music_mood,
                music_stem_path=args.music_stem,
                music_stem_dir=args.music_stem_dir,
                render_tier=args.render_tier,
                overgenerate_candidates=not args.no_overgenerate,
                enable_local_vlm=not args.no_local_vlm,
                vlm_backend=vlm_backend,
                enable_mirage_qa=enable_mirage_qa,
                max_broll_items=args.max_broll_items,
                measure_vmaf=bool(args.measure_vmaf),
                asr_urls=tuple(args.asr_url),
                align_urls=tuple(args.align_url),
                asr_backend=args.asr_backend,
                asr_model=args.asr_model,
                calibration_profile=args.calibration_profile,
                confidential=bool(args.confidential),
                graphic_det_onnx=args.graphic_det_onnx,
                graphic_det_sha256=args.graphic_det_sha256,
                pose_onnx=args.pose_onnx,
                pose_onnx_sha256=args.pose_onnx_sha256,
                cut_picker_mode=cut_picker_mode,
                camera_planner=camera_planner,
                export_otio=bool(args.export_otio),
                platform_profile=args.platform_profile,
                language=args.lang,
                defer_split_during_hook=not args.no_defer_split_hook,
                speech_rescue=args.speech_rescue,
                gtcrn_onnx_path=args.gtcrn_onnx,
                hwdecode=args.hwdecode,
                lut_path=args.lut_path,
                local_broll_dir=args.broll_dir,
                pipeline_workers=args.pipeline_workers,
                _pipeline_workers_explicit=_has_explicit_flag(argv, "--pipeline-workers"),
            )
            result = compile_v8_episode(
                source=source,
                out_dir=args.out_dir,
                transcript_path=args.transcript,
                use_omni_asr=args.use_omni_asr,
                config=cfg,
                sentence_ranges=sentence_ranges,
                audio_wav_path=args.audio_wav,
            )
        except _V8_CLI_ERRORS as exc:
            print(f"hawedit.v8 episode error: {exc}", file=sys.stderr)
            return 2

        print(json.dumps(result.to_dict(), ensure_ascii=False), file=report_stream)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    director: V8DirectorProtocol | None = None,
    subtitle_renderer: V8SubtitleRendererProtocol | None = None,
    speaker_tracker: V8ActiveSpeakerTrackerProtocol | None = None,
    clip_renderer: V8ClipRendererProtocol | None = None,
) -> int:
    """Run the V8/V9 CLI and return a POSIX exit status (0 = ok, 2 = strict fail-stop)."""
    use_utf8_streams()
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    if argv_list and argv_list[0] == "publish-instagram":
        from hawedit.v8.instagram import instagram_cli

        return instagram_cli(argv_list[1:])
    if argv_list and argv_list[0] == "dub":
        from hawedit.v8.dubbing import dub_cli

        return dub_cli(argv_list[1:])
    if argv_list and argv_list[0] == "team":
        from hawedit.v8.team_review import team_cli

        return team_cli(argv_list[1:])
    if argv_list and argv_list[0] == "localize":
        parser = argparse.ArgumentParser(prog="hawedit.v8 localize")
        parser.add_argument("srt", type=Path, help="Finished Sorani reel SRT")
        parser.add_argument("--language", choices=("ar", "en"), action="append", required=True)
        parser.add_argument("--model", help="Model served by the director/localization backend")
        parser.add_argument(
            "--backend",
            choices=("local-omni", "gemini"),
            default="local-omni",
            help="Localization backend (default: local-omni)",
        )
        options = parser.parse_args(argv_list[1:])
        try:
            for language in dict.fromkeys(options.language):
                out_srt = (
                    translate_sidecar(options.srt, language, options.model, backend=options.backend)
                    if options.backend != "local-omni"
                    else translate_sidecar(options.srt, language, options.model)
                )
                print(out_srt)
        except (OSError, ValueError, StoryEditorError, DeliveryError) as exc:
            print(f"Subtitle translation failed: {exc}", file=sys.stderr)
            return 2
        return 0
    if argv_list and argv_list[0] == "doctor":
        return _run_doctor_cli(argv_list[1:])
    if argv_list and argv_list[0] == "remux-subs":
        return _run_remux_subs_cli(argv_list[1:])
    if argv_list and argv_list[0] == "otio-export":
        return _run_otio_export_cli(argv_list[1:])
    if argv_list and argv_list[0] == "nle-export":
        return _run_nle_export_cli(argv_list[1:])
    if argv_list and argv_list[0] == "clone-style":
        return _run_clone_style_cli(argv_list[1:])
    if argv_list and argv_list[0] == "collections":
        return _run_collections_cli(argv_list[1:])
    if argv_list and argv_list[0] == "mcp":
        from hawedit.mcp_server import main as mcp_main

        return mcp_main(argv_list[1:])
    if argv_list and argv_list[0] == "bom-audit":
        return _run_bom_audit_cli(argv_list[1:])
    if argv_list and argv_list[0] == "calibrate":
        return _run_calibrate_cli(argv_list[1:])
    if argv_list and argv_list[0] == "episode":
        return _run_episode_cli(argv_list[1:])

    args = build_parser().parse_args(argv_list)
    director_backend: DirectorBackend = args.director
    explicit_sub_engine = _has_explicit_flag(argv_list, "--sub-engine")
    sub_engine: SubtitleEngine = (
        "hyperframes" if (args.pro and not explicit_sub_engine) else args.sub_engine
    )
    local_modality: LocalDirectorModality | None = args.local_modality
    cold_open = True if args.pro else args.cold_open
    condense = True if args.pro else args.condense
    explicit_music_mood = _has_explicit_flag(argv_list, "--music-mood")
    music_mood: Any = (
        "curious"
        if (args.pro and not explicit_music_mood and args.music_mood == "none")
        else args.music_mood
    )

    with machine_readable_stdout() as report_stream:
        try:
            _validate_contradictory_flags(args)
            resolved_style_preset = _resolve_cli_style_preset(args)
            words = load_transcript_words(args.transcript)
            sentence_indices = parse_sentence_indices(args.sentences)
            source_ms: int | None = None
            if clip_renderer is None and compile_v8_clip is _REAL_COMPILE_V8_CLIP:
                ffmpeg_bin = find_ffmpeg()
                if ffmpeg_bin is not None:
                    source_ms = probe_duration_ms(args.source, ffmpeg_bin)
            if source_ms is not None:
                clip_in_ms, clip_out_ms, clip_words = select_clip_span_from_sentences(
                    words, sentence_indices, max_duration_ms=source_ms
                )
            else:
                clip_in_ms, clip_out_ms, clip_words = select_clip_span_from_sentences(
                    words, sentence_indices
                )
            all_sentences = segment_sentences(words)
            raw_selected = tuple(all_sentences[idx] for idx in sorted(sentence_indices))
            if source_ms is not None and any(
                w.start_ms < clip_in_ms or w.end_ms > clip_out_ms
                for sent in raw_selected
                for w in sent.words
            ):
                clamped_sents: list[Sentence] = []
                for sent in raw_selected:
                    clamped_words = tuple(
                        Word(w=w.w, start_ms=ws, end_ms=we, conf=w.conf)
                        for w in sent.words
                        if w.end_ms > clip_in_ms
                        and w.start_ms < clip_out_ms
                        and (we := min(clip_out_ms, w.end_ms)) > (ws := max(clip_in_ms, w.start_ms))
                    )
                    if clamped_words:
                        clamped_sents.append(
                            Sentence(words=clamped_words, complete=getattr(sent, "complete", True))
                        )
                selected_sentences: tuple[Sentence, ...] = tuple(clamped_sents)
            else:
                selected_sentences = raw_selected
            clip_id = (
                args.clip_id or f"{args.source.stem}-s{sentence_indices[0]}-{sentence_indices[-1]}"
            )
            effective_director = (
                director
                if director is not None
                else (
                    CachedDirectorScriptBrain(args.director_script)
                    if args.director_script is not None
                    else None
                )
            )
            result = compile_v8_clip(
                source_mp4=args.source,
                clip_id=clip_id,
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                words=clip_words,
                out_dir=args.out_dir,
                config=V8CompileConfig(
                    director_backend=director_backend,
                    sub_engine=sub_engine,
                    fps=args.fps,
                    cinema_grade=not args.no_cinema_grade,
                    enable_critique=not args.no_critique,
                    enable_asd=not args.no_asd,
                    enable_local_vlm=not args.no_local_vlm,
                    vlm_backend=(
                        "off"
                        if args.no_local_vlm
                        else (
                            args.vlm_backend
                            if args.vlm_backend is not None
                            else ("auto" if args.pro else None)
                        )
                    ),
                    enable_mirage_qa=(False if args.no_mirage_qa else bool(args.mirage_qa)),
                    max_broll_items=args.max_broll_items,
                    encoder=args.encoder,
                    condense=condense,
                    cold_open=cold_open,
                    silence_threshold_ms=args.silence_threshold_ms,
                    silence_target_gap_ms=args.silence_target_gap_ms,
                    excise_fillers=not args.no_excise_fillers,
                    progress_bar=bool(args.progress_bar and not args.no_progress_bar),
                    show_hook_banner=(
                        False
                        if args.no_hook_banner
                        else (True if args.pro else bool(args.show_hook_banner))
                    ),
                    show_cards=(
                        False if args.no_cards else (True if args.pro else bool(args.show_cards))
                    ),
                    asd_onnx_path=args.asd_onnx,
                    director_model=args.director_model,
                    fast_model=args.fast_model,
                    omni_url=args.omni_url,
                    local_modality=local_modality,
                    style_preset=resolved_style_preset,
                    brand_accent_hex=args.brand_accent_hex,
                    speaker_name_ckb=args.speaker_name,
                    speaker_role_ckb=args.speaker_role,
                    end_card_title_ckb=args.end_card_title,
                    end_card_subtitle_ckb=args.end_card_subtitle,
                    end_card_handle=args.end_card_handle,
                    music_mood=music_mood,
                    music_stem_path=args.music_stem,
                    music_stem_dir=args.music_stem_dir,
                    render_tier=args.render_tier,
                    measure_vmaf=bool(args.measure_vmaf),
                    keep_clean_base=(
                        args.keep_clean_base if args.keep_clean_base is not None else bool(args.pro)
                    ),
                    enable_audio_proofread=(
                        False
                        if args.no_audio_proofread
                        else (True if args.audio_proofread else None)
                    ),
                    confidential=bool(args.confidential),
                    graphic_det_onnx=args.graphic_det_onnx,
                    graphic_det_sha256=args.graphic_det_sha256,
                    pose_onnx=args.pose_onnx,
                    pose_onnx_sha256=args.pose_onnx_sha256,
                    cut_picker_mode=(
                        "guarded"
                        if (args.pro and not _has_explicit_flag(argv_list, "--cut-picker-mode"))
                        else args.cut_picker_mode
                    ),
                    camera_planner=(
                        "semi-markov"
                        if (args.pro and not _has_explicit_flag(argv_list, "--camera-planner"))
                        else args.camera_planner
                    ),
                    export_otio=bool(args.export_otio),
                    platform_profile=args.platform_profile,
                    language=args.lang,
                    defer_split_during_hook=not args.no_defer_split_hook,
                    speech_rescue=args.speech_rescue,
                    gtcrn_onnx_path=args.gtcrn_onnx,
                    hwdecode=args.hwdecode,
                    lut_path=args.lut_path,
                    broll_dir=args.broll_dir,
                    local_broll_dir=args.broll_dir,
                    # If --client-pack will build the pack, let it reclaim & log overlay bytes.
                    keep_overlay=True if args.client_pack else args.keep_overlay,
                    _stage_overlay_in_temp=((not args.keep_overlay) if args.client_pack else None),
                ),
                director=effective_director,
                subtitle_renderer=subtitle_renderer,
                speaker_tracker=speaker_tracker,
                clip_renderer=clip_renderer,
                source_sentences=selected_sentences,
            )
            pack_dict: dict[str, Any] | None = None
            review_html: Path | None = None
            if args.client_pack:
                try:
                    vnext_otio_text = (
                        result.otio_path.read_text(encoding="utf-8")
                        if result.otio_path is not None and result.otio_path.is_file()
                        else None
                    )
                    pack = write_client_delivery_pack(
                        result,
                        source_mp4=args.source,
                        clip_in_ms=clip_in_ms,
                        clip_out_ms=clip_out_ms,
                        fps=result.effective_fps,
                        media_id=args.source.stem,
                        hook_title_ckb=result.script.hook_title_ckb,
                        cold_open_end_ms=result.cold_open_end_ms,
                        post_cta=(
                            args.end_card_title,
                            args.end_card_subtitle,
                            args.end_card_handle,
                        ),
                        retained_intervals_ms=result.retained_intervals_ms,
                        keep_overlay=args.keep_overlay,
                        platform_profile=args.platform_profile,
                    )
                    if vnext_otio_text is not None:
                        written_otio = (
                            pack.otio_path.read_text(encoding="utf-8")
                            if pack.otio_path.is_file()
                            else ""
                        )
                        if '"otio_target_version"' not in written_otio:
                            write_text_atomic(pack.otio_path, vnext_otio_text)
                    review_html = write_client_review_html(
                        [pack],
                        args.out_dir / "client-review.html",
                        episode_title=f"HawEdit V9 — {clip_id}",
                        source_name=args.source.name,
                        director_backend=result.director_backend,
                        style_preset=resolved_style_preset,
                    )
                    pack_dict = pack.to_dict()
                finally:
                    if not args.keep_overlay and result.subtitles.overlay_path is not None:
                        from hawedit.v8.tiktok_subs import overlay_band_metadata_path

                        ov_p = result.subtitles.overlay_path
                        if ov_p.exists():
                            ov_p.unlink(missing_ok=True)
                        overlay_band_metadata_path(ov_p).unlink(missing_ok=True)
        except _V8_CLI_ERRORS as exc:
            print(f"hawedit.v8 error: {exc}", file=sys.stderr)
            return 2

        payload: dict[str, Any] = {
            "clip_id": result.clip_id,
            "output_mp4": str(result.output_mp4),
            "script_path": str(result.script_path),
            "director_backend": result.director_backend,
            "sub_engine": result.sub_engine,
            "style_preset": resolved_style_preset,
            "platform_profile": args.platform_profile,
            "camera_moves": len(result.script.camera_moves),
            "word_repairs": len(result.script.word_repairs),
            "subtitle_chunks": result.subtitles.chunk_count,
            "locked_crops": len(result.locked_crops),
            "critique_revisions": result.critique_revisions,
            "critique_approved": result.critique.approved if result.critique else None,
            "grill_passed": result.grill_report.passed if result.grill_report else None,
        }
        editorial_plan_path = getattr(result, "editorial_plan_path", None)
        otio_path = getattr(result, "otio_path", None)
        camera_plan_path = getattr(result, "camera_plan_path", None)
        if editorial_plan_path is not None:
            payload["editorial_plan_path"] = str(editorial_plan_path)
        if otio_path is not None:
            payload["otio_path"] = str(otio_path)
        if camera_plan_path is not None:
            payload["camera_plan_path"] = str(camera_plan_path)
        if pack_dict is not None:
            payload["delivery_pack"] = pack_dict
            payload["review_html"] = str(review_html)
        print(json.dumps(payload, ensure_ascii=False), file=report_stream)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
