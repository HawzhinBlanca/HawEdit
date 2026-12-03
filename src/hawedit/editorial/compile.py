"""Deterministic EditorialPlan compiler (overlays, DSP, QC) and Core/V8 read-only adapters."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

from hawedit.assembly import AssemblySpan
from hawedit.atomic_fs import reject_duplicate_json_keys, sha256_file
from hawedit.editorial.plan import (
    Beat,
    CacheArtifactKind,
    Decision,
    EditorialPlan,
    SpanUse,
    TrackKind,
)
from hawedit.editorial.source import (
    DisplayNormalizationView,
    Observation,
    Source,
    Token,
    TokenRevision,
)
from hawedit.editorial.time import (
    RationalInterval,
    RationalSeconds,
    StreamTimebase,
    map_intervals_to_frames,
    map_intervals_to_samples,
    map_rational_endpoints_to_frames,
    map_rational_endpoints_to_samples,
)
from hawedit.editorial.verify import (
    EditorialVerificationError,
    PlacementEnvelope,
    VerificationReport,
    verify_editorial_plan,
)
from hawedit.transcripts import Word
from hawedit.v8.schema import DirectorScript

__all__ = [
    "CompiledEditorialBundle",
    "DspGainBreakpoint",
    "DspSpliceSegment",
    "OverlayBackend",
    "OverlayScheduleItem",
    "QcExpectation",
    "SpanRecord",
    "compile_editorial_plan",
    "plan_from_span_records",
    "plan_from_v8_artifacts",
]

OverlayBackend = Literal["skia", "ass", "html"]
_ALL_CACHE_KINDS: Final[tuple[CacheArtifactKind, ...]] = (
    "transcript",
    "editorial_timing",
    "audio_splice",
    "clean_base_video",
    "subtitle_overlay",
    "graphic_overlay",
    "otio_export",
    "final_delivery",
    "qc_report",
)
_KNOWN_BROADCAST_FPS: Final[tuple[tuple[float, RationalSeconds], ...]] = (
    (24000.0 / 1001.0, RationalSeconds(24_000, 1_001)),
    (30000.0 / 1001.0, RationalSeconds(30_000, 1_001)),
    (60000.0 / 1001.0, RationalSeconds(60_000, 1_001)),
    (24.0, RationalSeconds(24, 1)),
    (25.0, RationalSeconds(25, 1)),
    (30.0, RationalSeconds(30, 1)),
    (50.0, RationalSeconds(50, 1)),
    (60.0, RationalSeconds(60, 1)),
)
_EMPTY_MAP: Final[Mapping[str, Any]] = MappingProxyType({})
_DEFAULT_FPS: Final[RationalSeconds] = RationalSeconds(25, 1)
_DEFAULT_PTS_TIMEBASE: Final[RationalSeconds] = RationalSeconds(1, 90_000)
_DEFAULT_SUBTITLE_BOX: Final[tuple[float, float, float, float]] = (0.06, 0.72, 0.94, 0.90)
_DEFAULT_TOP_CARD_BOX: Final[tuple[float, float, float, float]] = (0.08, 0.08, 0.92, 0.24)
_DEFAULT_CHEST_CARD_BOX: Final[tuple[float, float, float, float]] = (0.08, 0.48, 0.92, 0.64)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-standard JSON numeric constant {value!r} is forbidden")


def _load_strict_json_object(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
        decoded: object = json.loads(
            raw,
            object_pairs_hook=lambda pairs: reject_duplicate_json_keys(
                pairs, error_cls=ValueError, label=f"duplicate JSON key in {label}"
            ),
            parse_constant=_reject_json_constant,
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read {label} JSON {path}: {exc}") from exc
    if not isinstance(decoded, dict):
        raise ValueError(f"{label} JSON {path} must be an object")
    return decoded


def _fps_float_to_rational(fps: float | int) -> RationalSeconds:
    if isinstance(fps, bool) or not isinstance(fps, int | float):
        raise ValueError(f"fps must be numeric, got {fps!r}")
    val = float(fps)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"fps must be positive finite, got {fps!r}")
    for target, rat in _KNOWN_BROADCAST_FPS:
        if abs(val - target) <= 1e-3:
            return rat
    return RationalSeconds.from_fraction(Fraction(val).limit_denominator(10_000))


def _resolve_plan_fps(plan: EditorialPlan) -> RationalSeconds:
    raw_fps = plan.target_profile.get("fps")
    if isinstance(raw_fps, Mapping) and set(raw_fps.keys()) == {"num", "den"}:
        fps = RationalSeconds.from_dict(raw_fps)
        if not fps.is_positive:
            raise ValueError(f"target_profile.fps must be positive, got {fps}")
        return fps
    if isinstance(raw_fps, int | float) and not isinstance(raw_fps, bool):
        return _fps_float_to_rational(raw_fps)
    for src in plan.sources:
        if src.timebase is not None and src.timebase.cfr_fps is not None:
            return src.timebase.cfr_fps
    return RationalSeconds(25, 1)


def _resolve_plan_sample_rate(plan: EditorialPlan) -> int:
    raw_sr = plan.target_profile.get("sample_rate")
    if raw_sr is not None:
        if isinstance(raw_sr, bool) or not isinstance(raw_sr, int) or raw_sr <= 0:
            raise ValueError(f"target_profile.sample_rate must be a positive int, got {raw_sr!r}")
        return int(raw_sr)
    for src in plan.sources:
        if src.timebase is not None and src.timebase.sample_rate is not None:
            return src.timebase.sample_rate
    return 48_000


def _resolve_style_digest(plan: EditorialPlan, style_digest: str | None) -> str:
    if style_digest is not None:
        if not isinstance(style_digest, str) or not style_digest.strip():
            raise ValueError("style_digest must be a non-empty string or None")
        return style_digest
    style_fields = {
        k: v
        for k, v in sorted(plan.target_profile.items())
        if k in {"style_preset", "accent_color", "brand_accent_hex", "sub_engine", "theme"}
    }
    raw = json.dumps(style_fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OverlayScheduleItem:
    """One deterministic overlay cue compiled for Skia, ASS, or HTML rendering."""

    item_id: str
    backend: OverlayBackend
    kind: Literal["subtitle", "graphic", "hook_banner", "callout"]
    dst_interval: RationalInterval
    start_frame: int
    end_frame: int
    text: str
    token_ids: tuple[str, ...]
    box_norm: tuple[float, float, float, float] | None
    style_digest: str
    is_repeat: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "backend": self.backend,
            "kind": self.kind,
            "dst_interval": self.dst_interval.to_dict(),
            "start_frame": self.start_frame,
            "end_frame": self.end_frame,
            "text": self.text,
            "token_ids": list(self.token_ids),
            "box_norm": list(self.box_norm) if self.box_norm is not None else None,
            "style_digest": self.style_digest,
            "is_repeat": self.is_repeat,
        }


@dataclass(frozen=True, slots=True)
class DspSpliceSegment:
    """One sample-accurate audio splice segment compiled from an audio ``SpanUse``."""

    span_use_id: str
    source_id: str
    role: str
    src_interval: RationalInterval
    dst_interval: RationalInterval
    src_start_sample: int
    src_end_sample: int
    dst_start_sample: int
    dst_end_sample: int
    gain_db: float = 0.0
    fade_in_samples: int = 0
    fade_out_samples: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "span_use_id": self.span_use_id,
            "source_id": self.source_id,
            "role": self.role,
            "src_interval": self.src_interval.to_dict(),
            "dst_interval": self.dst_interval.to_dict(),
            "src_start_sample": self.src_start_sample,
            "src_end_sample": self.src_end_sample,
            "dst_start_sample": self.dst_start_sample,
            "dst_end_sample": self.dst_end_sample,
            "gain_db": self.gain_db,
            "fade_in_samples": self.fade_in_samples,
            "fade_out_samples": self.fade_out_samples,
        }


@dataclass(frozen=True, slots=True)
class DspGainBreakpoint:
    """One deterministic DSP gain automation breakpoint on the destination sample clock."""

    at_dst: RationalSeconds
    at_sample: int
    gain_db: float
    bus: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "at_dst": self.at_dst.to_dict(),
            "at_sample": self.at_sample,
            "gain_db": self.gain_db,
            "bus": self.bus,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class QcExpectation:
    """Deterministic post-render QC expectations derived directly from a verified plan."""

    expected_duration: RationalSeconds
    expected_video_frames: int
    expected_audio_samples: int
    sample_rate: int
    fps: RationalSeconds
    expected_cut_times_dst: tuple[RationalSeconds, ...]
    expected_token_count: int
    canonical_transcript_sha256: str
    required_source_hashes: tuple[str, ...]
    max_av_drift_samples: int = 1
    max_frame_drift: int = 1
    max_true_peak_dbtp: float = -1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "expected_duration": self.expected_duration.to_dict(),
            "expected_video_frames": self.expected_video_frames,
            "expected_audio_samples": self.expected_audio_samples,
            "sample_rate": self.sample_rate,
            "fps": self.fps.to_dict(),
            "expected_cut_times_dst": [t.to_dict() for t in self.expected_cut_times_dst],
            "expected_token_count": self.expected_token_count,
            "canonical_transcript_sha256": self.canonical_transcript_sha256,
            "required_source_hashes": list(self.required_source_hashes),
            "max_av_drift_samples": self.max_av_drift_samples,
            "max_frame_drift": self.max_frame_drift,
            "max_true_peak_dbtp": self.max_true_peak_dbtp,
        }


@dataclass(frozen=True, slots=True)
class CompiledEditorialBundle:
    """Deterministic compiled schedules emitted strictly from a verified ``EditorialPlan``."""

    plan_digest: str
    verification: VerificationReport
    cache_keys: Mapping[str, str]
    skia_overlays: tuple[OverlayScheduleItem, ...]
    ass_overlays: tuple[OverlayScheduleItem, ...]
    html_overlays: tuple[OverlayScheduleItem, ...]
    dsp_splices: tuple[DspSpliceSegment, ...]
    dsp_gain_schedule: tuple[DspGainBreakpoint, ...]
    qc_expectations: QcExpectation

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_digest": self.plan_digest,
            "verification": self.verification.to_dict(),
            "cache_keys": dict(self.cache_keys),
            "skia_overlays": [x.to_dict() for x in self.skia_overlays],
            "ass_overlays": [x.to_dict() for x in self.ass_overlays],
            "html_overlays": [x.to_dict() for x in self.html_overlays],
            "dsp_splices": [x.to_dict() for x in self.dsp_splices],
            "dsp_gain_schedule": [x.to_dict() for x in self.dsp_gain_schedule],
            "qc_expectations": self.qc_expectations.to_dict(),
        }

    def to_canonical_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class SpanRecord:
    """Lightweight span record input for ``plan_from_span_records``."""

    source_in_ms: int
    source_out_ms: int
    role: str = "body"
    track: TrackKind | Literal["av"] = "av"
    dst_in_ms: int | None = None
    dst_out_ms: int | None = None
    source_id: str | None = None
    is_repeat: bool = False
    span_id: str | None = None
    metadata: Mapping[str, Any] = _EMPTY_MAP


def _extract_box_norm(
    metadata: Mapping[str, Any],
    default: tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float] | None:
    raw = metadata.get("box_norm")
    if isinstance(raw, tuple | list) and len(raw) == 4:
        return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
    pos = metadata.get("position")
    if pos == "top":
        return _DEFAULT_TOP_CARD_BOX
    if pos == "chest":
        return _DEFAULT_CHEST_CARD_BOX
    return default


def compile_editorial_plan(
    plan: EditorialPlan,
    *,
    style_digest: str | None = None,
    require_contemporaneous_video: bool = True,
    check_context_closure: bool = True,
    placement_envelopes: Sequence[PlacementEnvelope] = (),
) -> CompiledEditorialBundle:
    """Verify and compile an ``EditorialPlan`` into deterministic overlay, DSP, and QC schedules.

    Strictly fail-stop: refuses any plan that fails ``verify_editorial_plan``.
    """
    report = verify_editorial_plan(
        plan,
        require_contemporaneous_video=require_contemporaneous_video,
        check_context_closure=check_context_closure,
        placement_envelopes=placement_envelopes,
    )
    if not report.passed:
        raise EditorialVerificationError(report)

    fps = _resolve_plan_fps(plan)
    sample_rate = _resolve_plan_sample_rate(plan)
    eff_style_digest = _resolve_style_digest(plan, style_digest)
    eff_tokens = plan.effective_tokens()
    eff_token_by_id = {t.id: t for t in eff_tokens}

    # --- DSP splice & gain schedules (exact absolute endpoint mapping -> zero cumulative drift) ---
    audio_spans = sorted(
        (su for su in plan.span_uses if su.track == "audio"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    dst_audio_mapped = (
        map_intervals_to_samples([su.dst_range for su in audio_spans], sample_rate=sample_rate)
        if audio_spans
        else ()
    )

    dsp_splices: list[DspSpliceSegment] = []
    gain_breakpoints: list[DspGainBreakpoint] = []
    for su, (dst_s_smp, dst_e_smp) in zip(audio_spans, dst_audio_mapped, strict=True):
        src_obj = plan.source_by_id(su.source_id)
        src_tb = (
            src_obj.timebase
            if src_obj.timebase is not None and src_obj.timebase.sample_rate is not None
            else None
        )
        src_pair = map_intervals_to_samples(
            [su.src_range],
            sample_rate=None if src_tb is not None else sample_rate,
            timebase=src_tb,
        )[0]
        raw_gain = su.metadata.get("gain_db", 0.0)
        if isinstance(raw_gain, bool) or not isinstance(raw_gain, int | float):
            raise ValueError(
                f"Audio SpanUse {su.id!r} metadata.gain_db must be a finite number, "
                f"got {raw_gain!r}"
            )
        gain_db = float(raw_gain)
        if not math.isfinite(gain_db):
            raise ValueError(
                f"Audio SpanUse {su.id!r} metadata.gain_db must be finite, got {raw_gain!r}"
            )
        raw_fi = su.metadata.get("fade_in_ms", 0)
        if isinstance(raw_fi, bool) or not isinstance(raw_fi, int) or raw_fi < 0:
            raise ValueError(
                f"Audio SpanUse {su.id!r} metadata.fade_in_ms must be a non-negative int, "
                f"got {raw_fi!r}"
            )
        raw_fo = su.metadata.get("fade_out_ms", 0)
        if isinstance(raw_fo, bool) or not isinstance(raw_fo, int) or raw_fo < 0:
            raise ValueError(
                f"Audio SpanUse {su.id!r} metadata.fade_out_ms must be a non-negative int, "
                f"got {raw_fo!r}"
            )
        fade_in_smp = (
            RationalSeconds.from_ms(raw_fi).to_ticks_rounded(sample_rate) if raw_fi > 0 else 0
        )
        fade_out_smp = (
            RationalSeconds.from_ms(raw_fo).to_ticks_rounded(sample_rate) if raw_fo > 0 else 0
        )
        dsp_splices.append(
            DspSpliceSegment(
                span_use_id=su.id,
                source_id=su.source_id,
                role=su.role,
                src_interval=su.src_range,
                dst_interval=su.dst_range,
                src_start_sample=src_pair[0],
                src_end_sample=src_pair[1],
                dst_start_sample=dst_s_smp,
                dst_end_sample=dst_e_smp,
                gain_db=gain_db,
                fade_in_samples=fade_in_smp,
                fade_out_samples=fade_out_smp,
            )
        )
        bus = str(su.metadata.get("audio_bus", "music" if su.role == "music_bed" else "dialogue"))
        gain_breakpoints.append(
            DspGainBreakpoint(
                at_dst=su.dst_range.start,
                at_sample=dst_s_smp,
                gain_db=gain_db,
                bus=bus,
                reason=f"segment_start:{su.id}:{su.role}",
            )
        )
        gain_breakpoints.append(
            DspGainBreakpoint(
                at_dst=su.dst_range.end,
                at_sample=dst_e_smp,
                gain_db=gain_db,
                bus=bus,
                reason=f"segment_end:{su.id}:{su.role}",
            )
        )

    gain_breakpoints.sort(key=lambda bp: (bp.at_sample, bp.bus, bp.reason))

    # --- Deterministic Skia / ASS / HTML overlay schedules ---
    raw_overlay_specs: list[
        tuple[
            str,
            Literal["subtitle", "graphic", "hook_banner", "callout"],
            RationalInterval,
            str,
            tuple[str, ...],
            tuple[float, float, float, float] | None,
            bool,
        ]
    ] = []

    subtitle_spans = sorted(
        (su for su in plan.span_uses if su.track == "subtitle"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    if subtitle_spans:
        for su in subtitle_spans:
            tok_ids_meta = su.metadata.get("token_ids")
            if isinstance(tok_ids_meta, tuple | list) and tok_ids_meta:
                tids = tuple(str(x) for x in tok_ids_meta if str(x) in eff_token_by_id)
            else:
                tids = tuple(
                    t.id
                    for t in eff_tokens
                    if (t.source_id is None or t.source_id == su.source_id)
                    and su.src_range.contains_interval(t.source_interval)
                )
            text = str(
                su.metadata.get(
                    "text",
                    " ".join(eff_token_by_id[tid].text for tid in tids),
                )
            )
            raw_overlay_specs.append(
                (
                    su.id,
                    "subtitle",
                    su.dst_range,
                    text,
                    tids,
                    _extract_box_norm(su.metadata, _DEFAULT_SUBTITLE_BOX),
                    su.is_repeat,
                )
            )
    else:
        # Derive deterministic subtitle cues directly from delivered speech occurrences + tokens.
        for su in audio_spans:
            if su.role in {"music_bed", "room_tone", "sfx", "ambience"}:
                continue
            covered = [
                t
                for t in eff_tokens
                if (t.source_id is None or t.source_id == su.source_id)
                and su.src_range.contains_interval(t.source_interval)
            ]
            covered.sort(key=lambda t: (t.source_interval.start, t.id))
            for tok in covered:
                dst_iv = su.map_source_interval(tok.source_interval)
                if dst_iv is None or dst_iv.is_empty:
                    continue
                raw_overlay_specs.append(
                    (
                        f"sub:{su.id}:{tok.id}",
                        "subtitle",
                        dst_iv,
                        tok.text,
                        (tok.id,),
                        _DEFAULT_SUBTITLE_BOX,
                        su.is_repeat,
                    )
                )

    graphic_spans = sorted(
        (su for su in plan.span_uses if su.track == "graphic"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    for su in graphic_spans:
        kind: Literal["subtitle", "graphic", "hook_banner", "callout"] = (
            "hook_banner"
            if su.role == "hook_banner"
            else "callout"
            if su.role in {"callout", "callout_card", "visual_interrupt"}
            else "graphic"
        )
        text = str(su.metadata.get("text_ckb", su.metadata.get("text", su.role)))
        raw_overlay_specs.append(
            (
                su.id,
                kind,
                su.dst_range,
                text,
                (),
                _extract_box_norm(su.metadata, _DEFAULT_TOP_CARD_BOX),
                su.is_repeat,
            )
        )

    raw_overlay_specs.sort(key=lambda x: (x[2].start, x[2].end, x[0]))
    overlay_frame_pairs = (
        map_intervals_to_frames([spec[2] for spec in raw_overlay_specs], fps=fps)
        if raw_overlay_specs
        else ()
    )

    def _build_backend_overlays(backend: OverlayBackend) -> tuple[OverlayScheduleItem, ...]:
        items: list[OverlayScheduleItem] = []
        for (item_id, kind, dst_iv, text, tids, box_norm, is_rep), (f0, f1) in zip(
            raw_overlay_specs, overlay_frame_pairs, strict=True
        ):
            items.append(
                OverlayScheduleItem(
                    item_id=f"{backend}:{item_id}",
                    backend=backend,
                    kind=kind,
                    dst_interval=dst_iv,
                    start_frame=f0,
                    end_frame=f1,
                    text=text,
                    token_ids=tids,
                    box_norm=box_norm,
                    style_digest=eff_style_digest,
                    is_repeat=is_rep,
                )
            )
        return tuple(items)

    skia_overlays = _build_backend_overlays("skia")
    ass_overlays = _build_backend_overlays("ass")
    html_overlays = _build_backend_overlays("html")

    # --- QC expectations ---
    av_spans = [su for su in plan.span_uses if su.track in ("video", "audio")]
    expected_duration = (
        max((su.dst_range.end for su in av_spans), default=RationalSeconds.zero())
        if av_spans
        else RationalSeconds.zero()
    )
    if expected_duration.is_positive:
        frame_bounds = map_rational_endpoints_to_frames(
            [RationalSeconds.zero(), expected_duration], fps=fps
        )
        sample_bounds = map_rational_endpoints_to_samples(
            [RationalSeconds.zero(), expected_duration], sample_rate=sample_rate
        )
        expected_video_frames = frame_bounds.total_ticks
        expected_audio_samples = sample_bounds.total_ticks
    else:
        expected_video_frames = 0
        expected_audio_samples = 0

    video_spans = sorted(
        (su for su in plan.span_uses if su.track == "video"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    cut_points = sorted(
        {
            pt
            for su in video_spans
            for pt in (su.dst_range.start, su.dst_range.end)
            if RationalSeconds.zero() < pt < expected_duration
        }
    )
    canonical_transcript_bytes = json.dumps(
        [{"id": t.id, "text": t.text} for t in plan.tokens],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    canonical_transcript_sha256 = hashlib.sha256(canonical_transcript_bytes).hexdigest()

    qc_expectations = QcExpectation(
        expected_duration=expected_duration,
        expected_video_frames=expected_video_frames,
        expected_audio_samples=expected_audio_samples,
        sample_rate=sample_rate,
        fps=fps,
        expected_cut_times_dst=tuple(cut_points),
        expected_token_count=len(report.covered_token_ids),
        canonical_transcript_sha256=canonical_transcript_sha256,
        required_source_hashes=tuple(sorted({s.asset_hash for s in plan.sources})),
    )

    raw_cache_keys: dict[str, str] = {
        str(kind): plan.content_addressed_cache_key(kind, style_digest=eff_style_digest)
        for kind in _ALL_CACHE_KINDS
    }
    cache_keys = MappingProxyType(raw_cache_keys)

    return CompiledEditorialBundle(
        plan_digest=plan.plan_digest(),
        verification=report,
        cache_keys=cache_keys,
        skia_overlays=skia_overlays,
        ass_overlays=ass_overlays,
        html_overlays=html_overlays,
        dsp_splices=tuple(dsp_splices),
        dsp_gain_schedule=tuple(gain_breakpoints),
        qc_expectations=qc_expectations,
    )


def _subtract_removal_cuts(
    duration_ms: int,
    removal_cuts: Sequence[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    cursor = 0
    kept: list[tuple[int, int]] = []
    for cut_s, cut_e in sorted(removal_cuts):
        if cut_s < cursor or cut_e > duration_ms or cut_e <= cut_s:
            raise ValueError(
                f"Invalid/overlapping cut [{cut_s}, {cut_e}] within [0, {duration_ms}]"
            )
        if cut_s > cursor:
            kept.append((cursor, cut_s))
        cursor = cut_e
    if cursor < duration_ms:
        kept.append((cursor, duration_ms))
    if not kept:
        raise ValueError(f"Cuts remove entire clip duration ({duration_ms} ms)")
    return tuple(kept)


def plan_from_v8_artifacts(
    director_json_path: Path,
    words_json_path: Path,
    source_mp4: Path,
    *,
    saliency_json_path: Path | None = None,
    rights_id: str = "studio:internal",
    sample_rate: int = 48_000,
    constraints_version: str = "v8.1",
) -> EditorialPlan:
    """Read-only adapter loading real HawEdit V8 sidecars into a canonical ``EditorialPlan``."""
    if not isinstance(director_json_path, Path):
        director_json_path = Path(director_json_path)
    if not isinstance(words_json_path, Path):
        words_json_path = Path(words_json_path)
    if not isinstance(source_mp4, Path):
        source_mp4 = Path(source_mp4)
    if saliency_json_path is not None and not isinstance(saliency_json_path, Path):
        saliency_json_path = Path(saliency_json_path)

    if not director_json_path.is_file():
        raise FileNotFoundError(f"Director JSON not found: {director_json_path}")
    if not source_mp4.is_file():
        raise FileNotFoundError(f"Source MP4 not found: {source_mp4}")

    director_payload = _load_strict_json_object(director_json_path, "V8 director sidecar")
    script = DirectorScript.from_dict(director_payload)
    words_payload = _load_strict_json_object(words_json_path, "V8 words sidecar")

    raw_words = words_payload.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        raise ValueError(
            f"V8 words sidecar {words_json_path} must contain a non-empty 'words' list"
        )

    parsed_words: list[tuple[Word, str | None]] = []
    for idx, item in enumerate(raw_words):
        if not isinstance(item, Mapping):
            raise ValueError(f"words[{idx}] must be an object")
        w = Word(
            w=item["w"],
            start_ms=item["start_ms"],
            end_ms=item["end_ms"],
            conf=item.get("conf", 1.0),
        )
        speaker_raw = item.get("speaker")
        speaker = str(speaker_raw) if isinstance(speaker_raw, str) and speaker_raw.strip() else None
        parsed_words.append((w, speaker))

    duration_raw = words_payload.get("duration_ms")
    if duration_raw is None:
        duration_ms = max(w.end_ms for w, _ in parsed_words)
    elif isinstance(duration_raw, bool) or not isinstance(duration_raw, int) or duration_raw <= 0:
        raise ValueError(f"Invalid duration_ms in {words_json_path}: {duration_raw!r}")
    else:
        duration_ms = duration_raw

    fps_raw = words_payload.get("fps", 25.0)
    fps = _fps_float_to_rational(fps_raw)
    width = int(words_payload.get("width", 1080))
    height = int(words_payload.get("height", 1920))

    asset_hash = sha256_file(source_mp4)
    video_stream_id = f"{script.clip_id}:v0"
    audio_stream_id = f"{script.clip_id}:a0"

    video_tb = StreamTimebase(
        stream_id=video_stream_id,
        pts_timebase=RationalSeconds(1, 90_000),
        start_pts=RationalSeconds.zero(),
        cfr_fps=fps,
    )
    audio_tb = StreamTimebase(
        stream_id=audio_stream_id,
        pts_timebase=RationalSeconds(1, sample_rate),
        start_pts=RationalSeconds.zero(),
        sample_rate=sample_rate,
    )

    sources = (
        Source(
            asset_hash=asset_hash,
            stream_id=video_stream_id,
            pts_map_hash=video_tb.pts_map_hash(),
            rights_id=rights_id,
            uri=str(source_mp4),
            timebase=video_tb,
        ),
        Source(
            asset_hash=asset_hash,
            stream_id=audio_stream_id,
            pts_map_hash=audio_tb.pts_map_hash(),
            rights_id=rights_id,
            uri=str(source_mp4),
            timebase=audio_tb,
        ),
    )

    # Preserve canonical base text (Invariant #1); emit WordRepairs as an explicit TokenRevision.
    repairs_by_idx = {r.word_index: r for r in script.word_repairs}
    tokens: list[Token] = []
    repair_map: dict[str, str] = {}
    repair_reasons: list[str] = []
    for idx, (word, speaker) in enumerate(parsed_words):
        tok_id = f"tok_{idx}"
        canonical_text = word.w
        if idx in repairs_by_idx:
            rep = repairs_by_idx[idx]
            if word.w not in (rep.original, rep.repaired):
                raise ValueError(
                    f"WordRepair[{idx}] original={rep.original!r}/repaired={rep.repaired!r} "
                    f"does not match words.json entry {word.w!r}"
                )
            canonical_text = rep.original
            repair_map[tok_id] = rep.repaired
            repair_reasons.append(f"{tok_id}:{rep.reason}")
        tokens.append(
            Token(
                id=tok_id,
                transcript_version="v8_raw",
                text=canonical_text,
                speaker=speaker,
                source_interval=RationalInterval.from_ms(word.start_ms, word.end_ms),
                confidence=word.conf,
                source_id=audio_stream_id,
            )
        )

    revisions: tuple[TokenRevision, ...] = ()
    if repair_map:
        revisions = (
            TokenRevision(
                base_version="v8_raw",
                new_version="v8_repaired",
                token_map=repair_map,
                author="v8_director",
                reason="; ".join(repair_reasons),
            ),
        )

    canonical_joined = " ".join(t.text for t in tokens)
    display_views = (DisplayNormalizationView.from_sorani_canonical(canonical_joined),)

    # --- Observations from optional saliency sidecar ---
    observations: list[Observation] = []
    if saliency_json_path is not None:
        sal_payload = _load_strict_json_object(saliency_json_path, "V8 saliency sidecar")
        raw_backends = sal_payload.get("backends_used", [])
        backend_str = (
            ",".join(str(b) for b in raw_backends)
            if isinstance(raw_backends, list) and raw_backends
            else "tier0"
        )
        model_digest = f"visual_saliency:{backend_str}"

        for idx, reg in enumerate(sal_payload.get("protected_regions", [])):
            if not isinstance(reg, Mapping):
                raise ValueError(f"saliency.protected_regions[{idx}] must be an object")
            reg_id = str(reg["region_id"])
            reg_kind = str(reg["kind"])
            raw_box = reg["box"]
            if not isinstance(raw_box, list) or len(raw_box) != 4:
                raise ValueError(f"saliency.protected_regions[{idx}].box must have 4 floats")
            s_ms = int(reg["start_ms"]) if reg.get("start_ms") is not None else 0
            e_ms = int(reg["end_ms"]) if reg.get("end_ms") is not None else duration_ms
            observations.append(
                Observation.from_box(
                    id=reg_id,
                    kind=reg_kind,
                    interval=RationalInterval.from_ms(s_ms, e_ms),
                    box=(
                        float(raw_box[0]),
                        float(raw_box[1]),
                        float(raw_box[2]),
                        float(raw_box[3]),
                    ),
                    coordinate_space="output_norm",
                    confidence=float(reg.get("importance", 1.0)),
                    model_digest=model_digest,
                    source_id=video_stream_id,
                )
            )

        for idx, react in enumerate(sal_payload.get("reaction_spans", [])):
            if not isinstance(react, Mapping):
                raise ValueError(f"saliency.reaction_spans[{idx}] must be an object")
            observations.append(
                Observation(
                    id=f"reaction_{idx}",
                    kind=str(react["kind"]),
                    interval=RationalInterval.from_ms(int(react["start_ms"]), int(react["end_ms"])),
                    polygon=(),
                    coordinate_space="none",
                    confidence=float(react["peak_energy"]),
                    model_digest=model_digest,
                    source_id=video_stream_id,
                    track_id=str(react["track_id"]),
                )
            )

    # --- SpanUses from cuts + optional cold open + visual interrupts + caption beats ---
    removal_cuts = [(c.start_ms, c.end_ms) for c in script.cuts if c.kind != "cold_open"]
    kept_intervals = _subtract_removal_cuts(duration_ms, removal_cuts)

    span_uses: list[SpanUse] = []
    dst_cursor_ms = 0
    baked_co_end_ms = words_payload.get("cold_open_end_ms")

    if script.cold_open_span_ms is not None:
        co_s, co_e = script.cold_open_span_ms
        co_dur = co_e - co_s
        if baked_co_end_ms is None:
            src_iv = RationalInterval.from_ms(co_s, co_e)
            dst_iv = RationalInterval.from_ms(0, co_dur)
            span_uses.append(
                SpanUse(
                    id="v_cold_open",
                    source_id=video_stream_id,
                    src_range=src_iv,
                    dst_range=dst_iv,
                    track="video",
                    role="cold_open",
                    is_repeat=True,
                )
            )
            span_uses.append(
                SpanUse(
                    id="a_cold_open",
                    source_id=audio_stream_id,
                    src_range=src_iv,
                    dst_range=dst_iv,
                    track="audio",
                    role="cold_open",
                    is_repeat=True,
                )
            )
            dst_cursor_ms = co_dur

    for seg_idx, (seg_s, seg_e) in enumerate(kept_intervals):
        seg_dur = seg_e - seg_s
        src_iv = RationalInterval.from_ms(seg_s, seg_e)
        dst_iv = RationalInterval.from_ms(dst_cursor_ms, dst_cursor_ms + seg_dur)
        span_uses.append(
            SpanUse(
                id=f"v_body_{seg_idx}",
                source_id=video_stream_id,
                src_range=src_iv,
                dst_range=dst_iv,
                track="video",
                role="body",
                is_repeat=False,
            )
        )
        span_uses.append(
            SpanUse(
                id=f"a_body_{seg_idx}",
                source_id=audio_stream_id,
                src_range=src_iv,
                dst_range=dst_iv,
                track="audio",
                role="dialogue",
                is_repeat=False,
            )
        )
        dst_cursor_ms += seg_dur

    # Graphic callouts from visual_interrupts (dst timeline aligned).
    for vi_idx, vi in enumerate(script.visual_interrupts):
        iv = RationalInterval.from_ms(vi.start_ms, vi.end_ms)
        span_uses.append(
            SpanUse(
                id=f"gfx_vi_{vi_idx}",
                source_id=video_stream_id,
                src_range=iv,
                dst_range=iv,
                track="graphic",
                role="visual_interrupt",
                is_repeat=False,
                metadata={"text_ckb": vi.text_ckb, "position": vi.position},
            )
        )

    # Subtitle spans and beats from caption_beats.
    beats: list[Beat] = []
    audio_body_spans = [su for su in span_uses if su.track == "audio" and not su.is_repeat]
    for b_idx, cb in enumerate(script.caption_beats):
        for wi in cb.word_indices:
            if wi < 0 or wi >= len(tokens):
                raise ValueError(
                    f"CaptionBeat[{b_idx}] word_index {wi} out of bounds for {len(tokens)} tokens"
                )
        tok_ids = tuple(f"tok_{wi}" for wi in cb.word_indices)
        beats.append(
            Beat(
                id=f"beat_{b_idx}",
                purpose="caption_beat",
                token_ids=tok_ids,
                context_dependencies=(),
            )
        )
        first_tok = tokens[cb.word_indices[0]]
        last_tok = tokens[cb.word_indices[-1]]
        beat_src = RationalInterval(first_tok.source_interval.start, last_tok.source_interval.end)
        for a_su in audio_body_spans:
            if a_su.src_range.contains_interval(beat_src):
                beat_dst = a_su.map_source_interval(beat_src)
                assert beat_dst is not None
                span_uses.append(
                    SpanUse(
                        id=f"sub_beat_{b_idx}",
                        source_id=audio_stream_id,
                        src_range=beat_src,
                        dst_range=beat_dst,
                        track="subtitle",
                        role="karaoke_caption",
                        is_repeat=False,
                        metadata={
                            "token_ids": list(tok_ids),
                            "accent_color": cb.accent_color,
                            "power_word_index": cb.power_word_index,
                        },
                    )
                )
                break

    decisions = tuple(
        Decision(
            id=f"camera_move_{idx}",
            actual_choice=move.kind,
            permitted_alternatives=("locked", "punch_cut", "slow_push", "wide_release"),
            evidence_ids=(),
            constraints_version=constraints_version,
        )
        for idx, move in enumerate(script.camera_moves)
    )

    target_profile: dict[str, Any] = {
        "clip_id": script.clip_id,
        "platform": "reels",
        "width": width,
        "height": height,
        "fps": fps.to_dict(),
        "sample_rate": sample_rate,
        "sub_engine": words_payload.get("sub_engine", "skia"),
        "style_preset": words_payload.get("style_preset", "viral_gold"),
        "brand_accent_hex": words_payload.get("brand_accent_hex"),
        "hook_title_ckb": script.hook_title_ckb,
    }

    return EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tuple(tokens),
        revisions=revisions,
        observations=tuple(observations),
        span_uses=tuple(span_uses),
        beats=tuple(beats),
        decisions=decisions,
        target_profile=target_profile,
        constraints_version=constraints_version,
        display_views=display_views,
    )


def _normalize_span_record(item: AssemblySpan | SpanRecord | Mapping[str, Any]) -> SpanRecord:
    if isinstance(item, SpanRecord):
        return item
    if isinstance(item, AssemblySpan):
        return SpanRecord(
            source_in_ms=item.source_in_ms,
            source_out_ms=item.source_out_ms,
            role=item.role,
            track="av",
            is_repeat=False,
            span_id=f"asm_{item.span_index}",
        )
    if isinstance(item, Mapping):
        if "source_in_ms" not in item or "source_out_ms" not in item:
            raise ValueError("Span record dict requires 'source_in_ms' and 'source_out_ms'")
        return SpanRecord(
            source_in_ms=int(item["source_in_ms"]),
            source_out_ms=int(item["source_out_ms"]),
            role=str(item.get("role", "body")),
            track=item.get("track", "av"),
            dst_in_ms=int(item["dst_in_ms"]) if item.get("dst_in_ms") is not None else None,
            dst_out_ms=int(item["dst_out_ms"]) if item.get("dst_out_ms") is not None else None,
            source_id=str(item["source_id"]) if item.get("source_id") is not None else None,
            is_repeat=bool(item.get("is_repeat", False)),
            span_id=str(item["span_id"]) if item.get("span_id") is not None else None,
            metadata=item.get("metadata", _EMPTY_MAP),
        )
    raise TypeError(f"Unsupported span record type: {type(item).__name__}")


def plan_from_span_records(
    span_records: Sequence[AssemblySpan | SpanRecord | Mapping[str, Any]],
    *,
    asset_hash: str,
    source_id: str = "source:v0",
    audio_source_id: str | None = None,
    rights_id: str = "studio:internal",
    words: Sequence[Word] = (),
    fps: RationalSeconds = _DEFAULT_FPS,
    sample_rate: int = 48_000,
    pts_timebase: RationalSeconds = _DEFAULT_PTS_TIMEBASE,
    target_profile: Mapping[str, Any] | None = None,
    constraints_version: str = "core.1",
    beats: Sequence[Beat] = (),
    decisions: Sequence[Decision] = (),
    observations: Sequence[Observation] = (),
    source_uri: str | None = None,
) -> EditorialPlan:
    """Read-only adapter building an ``EditorialPlan`` from ``AssemblySpan`` or ``SpanRecord``s."""
    if not span_records:
        raise ValueError("span_records must be non-empty")

    eff_audio_src_id = audio_source_id if audio_source_id is not None else source_id

    # Build source registry covering video/audio streams + any per-record source_ids.
    norm_records = [_normalize_span_record(r) for r in span_records]

    # Collect unique source words from AssemblySpans when caller didn't pass explicit words.
    collected_words: list[Word] = list(words)
    if not collected_words:
        seen_w: set[tuple[int, int, str]] = set()
        for raw_rec in span_records:
            if isinstance(raw_rec, AssemblySpan):
                for sent in raw_rec.sentences:
                    for w in sent.words:
                        key = (w.start_ms, w.end_ms, w.w)
                        if key not in seen_w:
                            seen_w.add(key)
                            collected_words.append(w)
        collected_words.sort(key=lambda w: (w.start_ms, w.end_ms, w.w))

    # Auto-mark cold_open AssemblySpans that overlap a later body span as explicit repeats.
    body_ranges = [(r.source_in_ms, r.source_out_ms) for r in norm_records if r.role != "cold_open"]

    sources_list: list[Source] = []
    registered_ids: set[str] = set()
    if eff_audio_src_id == source_id:
        combined_tb = StreamTimebase(
            stream_id=source_id,
            pts_timebase=pts_timebase,
            start_pts=RationalSeconds.zero(),
            cfr_fps=fps,
            sample_rate=sample_rate,
        )
        sources_list.append(
            Source(
                asset_hash=asset_hash,
                stream_id=source_id,
                pts_map_hash=combined_tb.pts_map_hash(),
                rights_id=rights_id,
                uri=source_uri,
                timebase=combined_tb,
            )
        )
        registered_ids.add(source_id)
    else:
        v_tb = StreamTimebase(
            stream_id=source_id,
            pts_timebase=pts_timebase,
            start_pts=RationalSeconds.zero(),
            cfr_fps=fps,
        )
        a_tb = StreamTimebase(
            stream_id=eff_audio_src_id,
            pts_timebase=RationalSeconds(1, sample_rate),
            start_pts=RationalSeconds.zero(),
            sample_rate=sample_rate,
        )
        sources_list.append(
            Source(
                asset_hash=asset_hash,
                stream_id=source_id,
                pts_map_hash=v_tb.pts_map_hash(),
                rights_id=rights_id,
                uri=source_uri,
                timebase=v_tb,
            )
        )
        sources_list.append(
            Source(
                asset_hash=asset_hash,
                stream_id=eff_audio_src_id,
                pts_map_hash=a_tb.pts_map_hash(),
                rights_id=rights_id,
                uri=source_uri,
                timebase=a_tb,
            )
        )
        registered_ids.update({source_id, eff_audio_src_id})

    for rec in norm_records:
        if rec.source_id is not None and rec.source_id not in registered_ids:
            extra_tb = StreamTimebase(
                stream_id=rec.source_id,
                pts_timebase=pts_timebase,
                start_pts=RationalSeconds.zero(),
                cfr_fps=fps,
                sample_rate=sample_rate,
            )
            sources_list.append(
                Source(
                    asset_hash=asset_hash,
                    stream_id=rec.source_id,
                    pts_map_hash=extra_tb.pts_map_hash(),
                    rights_id=rights_id,
                    uri=source_uri,
                    timebase=extra_tb,
                )
            )
            registered_ids.add(rec.source_id)

    tokens = tuple(
        Token(
            id=f"tok_{idx}",
            transcript_version="core_raw",
            text=w.w,
            speaker=None,
            source_interval=RationalInterval.from_ms(w.start_ms, w.end_ms),
            confidence=w.conf,
            source_id=eff_audio_src_id,
        )
        for idx, w in enumerate(collected_words)
    )

    span_uses: list[SpanUse] = []
    cursors: dict[str, int] = {"video": 0, "audio": 0, "graphic": 0, "subtitle": 0}
    for idx, rec in enumerate(norm_records):
        src_iv = RationalInterval.from_ms(rec.source_in_ms, rec.source_out_ms)
        dur_ms = rec.source_out_ms - rec.source_in_ms
        is_rep = rec.is_repeat or (
            rec.role == "cold_open"
            and any(
                rec.source_in_ms < b_out and b_in < rec.source_out_ms for b_in, b_out in body_ranges
            )
        )
        base_id = rec.span_id or f"span_{idx}"
        if rec.track == "av":
            dst_s = (
                rec.dst_in_ms
                if rec.dst_in_ms is not None
                else max(cursors["video"], cursors["audio"])
            )
            dst_e = rec.dst_out_ms if rec.dst_out_ms is not None else dst_s + dur_ms
            dst_iv = RationalInterval.from_ms(dst_s, dst_e)
            span_uses.append(
                SpanUse(
                    id=f"{base_id}_v",
                    source_id=rec.source_id or source_id,
                    src_range=src_iv,
                    dst_range=dst_iv,
                    track="video",
                    role=rec.role,
                    is_repeat=is_rep,
                    metadata=rec.metadata,
                )
            )
            span_uses.append(
                SpanUse(
                    id=f"{base_id}_a",
                    source_id=rec.source_id or eff_audio_src_id,
                    src_range=src_iv,
                    dst_range=dst_iv,
                    track="audio",
                    role="dialogue" if rec.role == "body" else rec.role,
                    is_repeat=is_rep,
                    metadata=rec.metadata,
                )
            )
            cursors["video"] = max(cursors["video"], dst_e)
            cursors["audio"] = max(cursors["audio"], dst_e)
        else:
            trk = rec.track
            dst_s = rec.dst_in_ms if rec.dst_in_ms is not None else cursors[trk]
            dst_e = rec.dst_out_ms if rec.dst_out_ms is not None else dst_s + dur_ms
            dst_iv = RationalInterval.from_ms(dst_s, dst_e)
            default_src = eff_audio_src_id if trk in ("audio", "subtitle") else source_id
            span_uses.append(
                SpanUse(
                    id=base_id,
                    source_id=rec.source_id or default_src,
                    src_range=src_iv,
                    dst_range=dst_iv,
                    track=trk,
                    role=rec.role,
                    is_repeat=is_rep,
                    metadata=rec.metadata,
                )
            )
            cursors[trk] = max(cursors[trk], dst_e)

    merged_profile: dict[str, Any] = {
        "fps": fps.to_dict(),
        "sample_rate": sample_rate,
        "width": 1080,
        "height": 1920,
        "platform": "reels",
    }
    if target_profile is not None:
        merged_profile.update(dict(target_profile))

    return EditorialPlan(
        plan_version="1.0",
        sources=tuple(sources_list),
        tokens=tokens,
        revisions=(),
        observations=tuple(observations),
        span_uses=tuple(span_uses),
        beats=tuple(beats),
        decisions=tuple(decisions),
        target_profile=merged_profile,
        constraints_version=constraints_version,
    )
