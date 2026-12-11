"""HawEdit V8/V9 post-compile editorial export, fast subtitle remux, and zero-LLM master export.

Extracted cleanly from ``hawedit.v8.compiler`` (re-exported there for 100% backwards compatibility):
- ``export_v8_editorial_artifacts`` — signed EditorialPlan + verified OTIO 0.18.1 roundtrip export
- ``remux_v8_clip_subtitles`` — ~15 s subtitle-only re-composite over frozen ``.v8.clean.mp4``
- ``export_v8_clip_master`` — zero-LLM 1080p/4K master & B-roll swap export from frozen clip state
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Final, Literal

from hawedit.assembly import AssemblySpan
from hawedit.atomic_fs import (
    replace_atomic,
    validate_zip_member_name,
    write_text_atomic,
)
from hawedit.render import BRollItem, assert_asset_provenance
from hawedit.sentences import Sentence
from hawedit.silence import SilencePlan
from hawedit.transcripts import Word
from hawedit.v8.broll import DEFAULT_BROLL_CACHE_DIR
from hawedit.v8.lang_profile import SupportedLanguage, default_social_hashtags
from hawedit.v8.schema import CAMERA_MIN_SCALE, DirectorScript, DirectorScriptError, WordRepair
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import (
    chunks_to_srt_sentences,
    overlay_band_metadata_path,
    pace_viral_captions,
)

if TYPE_CHECKING:
    from hawedit.placement_optimizer import PlatformProfile
    from hawedit.v8.compiler import (
        LockedCropWindow,
        RenderTier,
        SubtitleEngine,
        V8ClipRendererProtocol,
        V8SubtitleRendererProtocol,
        VideoGrillReport,
    )

__all__ = [
    "ExportMasterResult",
    "RemuxSubsResult",
    "export_v8_clip_master",
    "export_v8_editorial_artifacts",
    "parse_word_fix_specs",
    "remux_v8_clip_subtitles",
]


def _c() -> Any:
    """Resolve live ``hawedit.v8.compiler`` module so test monkeypatches stay transparent."""
    mod = sys.modules.get("hawedit.v8.compiler")
    if mod is None:
        import hawedit.v8.compiler as mod
    return mod


def export_v8_editorial_artifacts(
    *,
    director_json_path: Path,
    words_json_path: Path,
    source_mp4: Path,
    out_plan_path: Path,
    out_otio_path: Path | None = None,
    saliency_json_path: Path | None = None,
    camera_plan_json_path: Path | None = None,
    context_dependencies_by_beat: Mapping[str, Sequence[str]] | None = None,
    placement_envelopes: Sequence[Any] | None = None,
    platform_profile: PlatformProfile | None = None,
    confidential: bool = False,
) -> dict[str, Any]:
    """Build, verify, sign, round-trip check, and atomically write EditorialPlan + OTIO 0.18.1."""
    from hawedit.editorial import (
        EditorialVerificationError,
        OtioAdapterError,
        PlacementEnvelope,
        export_plan_to_otio_json,
        plan_from_v8_artifacts,
        verify_editorial_plan,
        verify_otio_roundtrip,
    )
    from hawedit.visual_saliency import resolve_chunk_safe_y_centers

    if platform_profile is not None and platform_profile not in _c()._PLATFORM_PROFILES:
        raise _c().V8CompileError(f"Unsupported platform_profile: {platform_profile!r}")

    try:
        raw_words_doc: Mapping[str, Any] = {}
        if words_json_path.is_file():
            loaded_words = json.loads(words_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded_words, Mapping):
                raw_words_doc = loaded_words
        eff_confidential = bool(confidential or raw_words_doc.get("confidential", False))
        resolved_cam_plan = (
            camera_plan_json_path
            if (camera_plan_json_path is not None and camera_plan_json_path.is_file())
            else None
        )
        plan = plan_from_v8_artifacts(
            director_json_path,
            words_json_path,
            source_mp4,
            saliency_json_path=(
                saliency_json_path
                if (saliency_json_path is not None and saliency_json_path.is_file())
                else None
            ),
            camera_plan_json_path=resolved_cam_plan,
            context_dependencies_by_beat=context_dependencies_by_beat,
            confidential=eff_confidential,
        )
        resolved_platform: PlatformProfile | None = platform_profile
        if resolved_platform is None and "platform_profile" in raw_words_doc:
            cand_platform = raw_words_doc["platform_profile"]
            if cand_platform is not None:
                if (
                    not isinstance(cand_platform, str)
                    or cand_platform not in _c()._PLATFORM_PROFILES
                ):
                    raise _c().V8CompileError(
                        f"Unsupported platform_profile in {words_json_path}: {cand_platform!r}"
                    )
                resolved_platform = cand_platform  # type: ignore[assignment]
        if resolved_platform is not None and resolved_platform != plan.target_profile.get(
            "platform"
        ):
            updated_profile = dict(plan.target_profile)
            updated_profile["platform"] = resolved_platform
            plan = replace(plan, target_profile=updated_profile)

        eff_platform_str = str(plan.target_profile.get("platform", "reels"))
        if eff_platform_str not in _c()._PLATFORM_PROFILES:
            raise _c().V8CompileError(f"Unsupported platform_profile in plan: {eff_platform_str!r}")
        eff_platform: PlatformProfile = eff_platform_str  # type: ignore[assignment]

        eff_envelopes: tuple[PlacementEnvelope, ...]
        if placement_envelopes is not None:
            eff_envelopes = tuple(placement_envelopes)
        else:
            canvas_h = int(plan.target_profile.get("height", 1920) or 1920)
            top_px, bot_px = _c()._platform_safe_vertical_bounds_px(eff_platform, canvas_h)
            base_y = _c()._platform_default_y_center_px(eff_platform, canvas_h)
            prot_boxes: list[tuple[int, int, int, int]] = []
            raw_pboxes = raw_words_doc.get("protected_boxes_ms")
            if isinstance(raw_pboxes, list):
                for entry in raw_pboxes:
                    if isinstance(entry, list) and len(entry) == 4:
                        s_b, e_b, t_b, b_b = (
                            int(entry[0]),
                            int(entry[1]),
                            int(entry[2]),
                            int(entry[3]),
                        )
                        if e_b > s_b and b_b > t_b:
                            prot_boxes.append((s_b, e_b, t_b, b_b))
            for obs in plan.observations:
                if obs.polygon and obs.coordinate_space == "output_norm":
                    ys = [float(pt[1]) for pt in obs.polygon]
                    t_o = max(0, min(canvas_h - 1, int(round(min(ys) * canvas_h))))
                    b_o = max(t_o + 1, min(canvas_h, int(round(max(ys) * canvas_h))))
                    obs_s_ms = obs.interval.start.to_ms_rounded()
                    obs_e_ms = obs.interval.end.to_ms_rounded()
                    if obs_e_ms > obs_s_ms:
                        prot_boxes.append((obs_s_ms, obs_e_ms, t_o, b_o))

            @dataclass(frozen=True, slots=True)
            class _SubSpanLike:
                start_ms: int
                end_ms: int

            sub_spans = [su for su in plan.span_uses if su.track == "subtitle"]
            built_envs: list[PlacementEnvelope] = []
            if sub_spans:
                span_likes = tuple(
                    _SubSpanLike(
                        start_ms=max(0, su.dst_range.start.to_ms_rounded()),
                        end_ms=max(1, su.dst_range.end.to_ms_rounded()),
                    )
                    for su in sub_spans
                )
                raw_dur_ms = raw_words_doc.get("duration_ms")
                plan_dur_ms = (
                    int(raw_dur_ms)
                    if isinstance(raw_dur_ms, int | float)
                    and not isinstance(raw_dur_ms, bool)
                    and int(raw_dur_ms) > 0
                    else None
                )
                solved_ys = resolve_chunk_safe_y_centers(
                    span_likes,
                    y_center_px=base_y,
                    height=canvas_h,
                    duration_ms=plan_dur_ms,
                    has_end_card=bool(
                        raw_words_doc.get("end_card_title_ckb") or raw_words_doc.get("end_card")
                    ),
                    protected_boxes_ms=prot_boxes,
                    platform_profile=eff_platform,
                )
                half_h = min(0.03, max(0.012, 56.0 / float(max(1, canvas_h))))
                min_y_norm = top_px / float(max(1, canvas_h))
                max_y_norm = bot_px / float(max(1, canvas_h))
                for su, sy in zip(sub_spans, solved_ys, strict=True):
                    cy_norm = sy / float(max(1, canvas_h))
                    y0 = max(min_y_norm, min(max_y_norm - 2.0 * half_h, cy_norm - half_h))
                    y1 = min(max_y_norm, max(y0 + 0.005, y0 + 2.0 * half_h))
                    built_envs.append(
                        PlacementEnvelope(
                            envelope_id=f"env_{su.id}",
                            kind="subtitle",
                            dst_interval=su.dst_range,
                            box_norm=(0.08, round(y0, 4), 0.92, round(y1, 4)),
                            mandatory=True,
                        )
                    )
            eff_envelopes = tuple(built_envs)

        digest = plan.plan_digest()
        signed_plan = replace(plan, signature=f"sha256:{digest}")
        verification = verify_editorial_plan(signed_plan, placement_envelopes=eff_envelopes)
        verification.raise_if_failed()

        clip_id = str(signed_plan.target_profile.get("clip_id", director_json_path.stem))
        otio_doc: dict[str, Any] | None = None
        roundtrip: Any = None
        if out_otio_path is not None:
            otio_doc = export_plan_to_otio_json(signed_plan, timeline_name=f"HawEdit_{clip_id}")
            roundtrip = verify_otio_roundtrip(signed_plan, otio_doc, raise_on_failure=True)

        out_plan_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            out_plan_path,
            json.dumps(signed_plan.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        if out_otio_path is not None and otio_doc is not None:
            out_otio_path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(
                out_otio_path,
                json.dumps(otio_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
    except (
        EditorialVerificationError,
        OtioAdapterError,
        OSError,
        ValueError,
        TypeError,
    ) as exc:
        raise _c().V8CompileError(f"Editorial IR / OTIO export failed: {exc}") from exc

    summary: dict[str, Any] = {
        "clip_id": clip_id,
        "plan_digest": digest,
        "signature": signed_plan.signature,
        "platform_profile": str(signed_plan.target_profile.get("platform", "reels")),
        "editorial_plan_path": str(out_plan_path),
        "otio_path": str(out_otio_path) if out_otio_path is not None else None,
        "otio_schema": str(otio_doc.get("OTIO_SCHEMA", "Timeline.1"))
        if otio_doc is not None
        else None,
        "verification_passed": verification.passed,
        "placement_checked_count": len(verification.placement_results),
    }
    if roundtrip is not None:
        summary["roundtrip_passed"] = roundtrip.passed
        summary["max_video_dst_error_frames"] = roundtrip.max_video_dst_error_frames
        summary["max_video_src_error_frames"] = roundtrip.max_video_src_error_frames
        summary["max_audio_dst_error_samples"] = roundtrip.max_audio_dst_error_samples
        summary["max_audio_src_error_samples"] = roundtrip.max_audio_src_error_samples
        summary["source_hashes_preserved"] = roundtrip.source_hashes_preserved
        summary["loss_declaration_count"] = len(roundtrip.loss_declarations)
    return summary


@dataclass(frozen=True, slots=True)
class RemuxSubsResult:
    """Result of a 15-second subtitle-only fast re-mux over ``.v8.clean.mp4`` (D-401)."""

    clip_id: str
    mp4_path: Path
    clean_base_path: Path
    srt_path: Path
    cover_png_path: Path
    words_json_path: Path
    director_json_path: Path
    social_zip_path: Path | None
    repairs_applied: tuple[WordRepair, ...]
    wall_seconds: float
    grill_passed: bool | None = None
    vmaf_score: float | None = None
    editorial_plan_path: Path | None = None
    otio_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "mp4_path": str(self.mp4_path),
            "clean_base_path": str(self.clean_base_path),
            "srt_path": str(self.srt_path),
            "cover_png_path": str(self.cover_png_path),
            "words_json_path": str(self.words_json_path),
            "director_json_path": str(self.director_json_path),
            "social_zip_path": str(self.social_zip_path) if self.social_zip_path else None,
            "repairs_applied": [r.to_dict() for r in self.repairs_applied],
            "wall_seconds": round(self.wall_seconds, 3),
            "grill_passed": self.grill_passed,
            "vmaf_score": self.vmaf_score,
            "editorial_plan_path": str(self.editorial_plan_path)
            if self.editorial_plan_path
            else None,
            "otio_path": str(self.otio_path) if self.otio_path else None,
        }


def parse_word_fix_specs(
    fix_specs: Sequence[str] = (),
    *,
    corrections_json: Path | None = None,
) -> tuple[WordRepair, ...]:
    """Parse ``--fix idx=corrected`` strings and/or a fixes JSON file into ``WordRepair``s."""
    by_idx: dict[int, WordRepair] = {}
    if corrections_json is not None:
        if not corrections_json.is_file():
            raise _c().V8CompileError(f"Corrections JSON not found: {corrections_json}")
        try:
            raw = json.loads(corrections_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _c().V8CompileError(
                f"Malformed corrections JSON {corrections_json}: {exc}"
            ) from exc
        entries = raw.get("fixes") if isinstance(raw, Mapping) else raw
        if not isinstance(entries, list):
            raise _c().V8CompileError("Corrections JSON must be a list or object with 'fixes' list")
        for item in entries:
            if not isinstance(item, Mapping):
                raise _c().V8CompileError(f"Invalid fix entry in {corrections_json}: {item!r}")
            idx_val = item.get("word_index", item.get("idx"))
            if isinstance(idx_val, bool) or not isinstance(idx_val, int) or idx_val < 0:
                raise _c().V8CompileError(f"Invalid word_index in {corrections_json}: {idx_val!r}")
            raw_rep = item.get("repaired") if "repaired" in item else item.get("corrected")
            if not isinstance(raw_rep, str):
                raise _c().V8CompileError(
                    f"Invalid repaired token at index {idx_val} in {corrections_json}: "
                    f"expected string, got {raw_rep!r}"
                )
            repaired = raw_rep.strip()
            raw_orig = item.get("original")
            if raw_orig is None:
                original = ""
            elif isinstance(raw_orig, str):
                original = raw_orig.strip()
            else:
                raise _c().V8CompileError(
                    f"Invalid original token at index {idx_val} in {corrections_json}: "
                    f"expected string or null, got {raw_orig!r}"
                )
            raw_reason = item.get("reason")
            if raw_reason is None:
                reason = "human_fix"
            elif isinstance(raw_reason, str):
                reason = raw_reason.strip() or "human_fix"
            else:
                raise _c().V8CompileError(
                    f"Invalid reason at index {idx_val} in {corrections_json}: "
                    f"expected string or null, got {raw_reason!r}"
                )
            if not repaired or any(ch.isspace() for ch in repaired):
                raise _c().V8CompileError(
                    f"1:1 word repair at index {idx_val} must be a single non-empty token, "
                    f"got {repaired!r}"
                )
            by_idx[idx_val] = WordRepair(
                word_index=idx_val,
                original=original or repaired,
                repaired=repaired,
                reason=reason,
            )

    for spec in fix_specs:
        if "=" not in spec:
            raise _c().V8CompileError(f"Invalid --fix spec {spec!r}; expected 'IDX=CORRECTED_WORD'")
        left, right = spec.split("=", 1)
        try:
            idx = int(left.strip())
        except ValueError as exc:
            raise _c().V8CompileError(f"Invalid word index in --fix {spec!r}") from exc
        repaired = right.strip()
        if idx < 0 or not repaired or any(ch.isspace() for ch in repaired):
            raise _c().V8CompileError(
                f"1:1 --fix {spec!r} requires non-negative index and single non-empty token"
            )
        by_idx[idx] = WordRepair(
            word_index=idx, original=repaired, repaired=repaired, reason="human_fix"
        )

    if not by_idx:
        raise _c().V8CompileError(
            "No word fixes supplied (provide --fix IDX=WORD or --corrections JSON)"
        )
    return tuple(by_idx[k] for k in sorted(by_idx))


_SOCIAL_ZIP_CORE_ENTRIES: Final[frozenset[str]] = frozenset(
    {"reel.mp4", "captions.ckb.srt", "cover.png", "post.txt"}
)


def _safe_social_zip_member(name: str) -> PurePosixPath | None:
    """Validate an archive entry path against zip-slip and Windows device names."""
    return validate_zip_member_name(name, allow_dirs=False)


def _parse_pos_int_meta(
    meta: Mapping[str, Any], key: str, default: int, words_json_path: Path
) -> int:
    raw = meta.get(key)
    if raw is None:
        val = default
    elif isinstance(raw, bool) or not isinstance(raw, int):
        raise _c().V8CompileError(
            f"Invalid {key} in {words_json_path}: expected positive int, got {raw!r}"
        )
    else:
        val = raw
    if val <= 0:
        raise _c().V8CompileError(
            f"Invalid {key} in {words_json_path}: must be positive, got {val!r}"
        )
    return val


def _parse_finite_float_meta(
    meta: Mapping[str, Any],
    key: str,
    default: float,
    words_json_path: Path,
    *,
    strictly_positive: bool = False,
) -> float:
    raw = meta.get(key)
    if raw is None:
        val = default
    elif isinstance(raw, bool) or not isinstance(raw, int | float):
        raise _c().V8CompileError(
            f"Invalid {key} in {words_json_path}: expected finite number, got {raw!r}"
        )
    else:
        val = float(raw)
    if (
        not math.isfinite(val)
        or (strictly_positive and val <= 0.0)
        or (not strictly_positive and val < 0.0)
    ):
        raise _c().V8CompileError(f"Invalid {key} in {words_json_path}: {val!r}")
    return val


def _resolve_remux_paths(clip_target: Path) -> tuple[str, Path, Path, Path, Path, Path]:
    name = clip_target.name
    if name.endswith(".v8.mp4"):
        clip_id = name[: -len(".v8.mp4")]
    elif name.endswith(".words.json"):
        clip_id = name[: -len(".words.json")]
    elif name.endswith(".v8.clean.mp4"):
        clip_id = name[: -len(".v8.clean.mp4")]
    else:
        clip_id = clip_target.stem
    out_dir = clip_target.parent
    return (
        clip_id,
        out_dir,
        out_dir / f"{clip_id}.v8.mp4",
        out_dir / f"{clip_id}.v8.clean.mp4",
        out_dir / f"{clip_id}.words.json",
        out_dir / f"{clip_id}.director.json",
    )


def _preserve_social_zip_variants(
    social_zip: Path,
    *,
    default_post_text: str,
    variant_root: Path,
) -> tuple[str, list[tuple[Path, str]]]:
    """Extract bounded non-core variants + ``post.txt`` from an existing ``.v8.social.zip``."""
    post_text = default_post_text
    preserved_variants: list[tuple[Path, str]] = []
    if not social_zip.is_file():
        return post_text, preserved_variants
    resolved_root = variant_root.resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(social_zip, "r") as zf:
            if "post.txt" in zf.namelist():
                post_info = zf.getinfo("post.txt")
                if post_info.file_size > _c()._MAX_SOCIAL_POST_BYTES:
                    raise _c().V8CompileError(
                        f"post.txt in {social_zip.name} exceeds {_c()._MAX_SOCIAL_POST_BYTES} bytes"
                    )
                with zf.open(post_info, "r") as pf:
                    raw_post = pf.read(_c()._MAX_SOCIAL_POST_BYTES + 1)
                if len(raw_post) > _c()._MAX_SOCIAL_POST_BYTES:
                    raise _c().V8CompileError(
                        f"post.txt in {social_zip.name} exceeds {_c()._MAX_SOCIAL_POST_BYTES} bytes"
                    )
                post_text = raw_post.decode("utf-8", errors="replace").strip()
            seen_variants: set[str] = set()
            variant_bytes = 0
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    continue
                name = info.filename
                if name in _SOCIAL_ZIP_CORE_ENTRIES:
                    continue
                rel = _safe_social_zip_member(name)
                if rel is None:
                    continue
                arcname = rel.as_posix()
                if arcname in _SOCIAL_ZIP_CORE_ENTRIES or arcname in seen_variants:
                    continue
                if (
                    info.file_size > _c()._MAX_SOCIAL_VARIANT_TOTAL_BYTES
                    or variant_bytes + info.file_size > _c()._MAX_SOCIAL_VARIANT_TOTAL_BYTES
                ):
                    raise _c().V8CompileError(
                        f"Preserved social zip variants exceed "
                        f"{_c()._MAX_SOCIAL_VARIANT_TOTAL_BYTES} bytes"
                    )
                dest = (resolved_root / Path(*rel.parts)).resolve()
                if not dest.is_relative_to(resolved_root):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, dest.open("wb") as out:
                    while chunk := src.read(1024 * 1024):
                        variant_bytes += len(chunk)
                        if variant_bytes > _c()._MAX_SOCIAL_VARIANT_TOTAL_BYTES:
                            raise _c().V8CompileError(
                                f"Preserved social zip variants exceed "
                                f"{_c()._MAX_SOCIAL_VARIANT_TOTAL_BYTES} bytes"
                            )
                        out.write(chunk)
                seen_variants.add(arcname)
                preserved_variants.append((dest, arcname))
    except (OSError, zipfile.BadZipFile) as exc:
        raise _c().V8CompileError(
            f"Failed to read existing social handoff zip {social_zip}: {exc}"
        ) from exc
    return post_text, preserved_variants


def _refresh_editorial_sidecars(
    *,
    out_dir: Path,
    clip_id: str,
    mp4_path: Path,
    script_path: Path,
    words_json_path: Path,
    platform_profile: PlatformProfile,
    confidential: bool,
) -> tuple[Path | None, Path | None]:
    """Atomically refresh & re-sign ``.editorial_plan.json`` and ``.v8.otio`` when present."""
    plan_sidecar = out_dir / f"{clip_id}.editorial_plan.json"
    otio_sidecar = out_dir / f"{clip_id}.v8.otio"
    if not (plan_sidecar.is_file() or otio_sidecar.is_file()):
        return None, None
    resolved_ed_source = mp4_path
    if plan_sidecar.is_file():
        try:
            old_plan = json.loads(plan_sidecar.read_text(encoding="utf-8"))
            old_sources = old_plan.get("sources") if isinstance(old_plan, Mapping) else None
            if isinstance(old_sources, list) and old_sources:
                uri_val = old_sources[0].get("uri") if isinstance(old_sources[0], Mapping) else None
                if isinstance(uri_val, str) and uri_val.strip():
                    cand_src = Path(uri_val)
                    if cand_src.is_file():
                        resolved_ed_source = cand_src
        except (OSError, ValueError, TypeError):
            pass
    saliency_sidecar = out_dir / f"{clip_id}.saliency.json"
    camera_plan_sidecar = out_dir / f"{clip_id}.camera_plan.json"
    refresh_otio = otio_sidecar if otio_sidecar.is_file() else None
    export_v8_editorial_artifacts(
        director_json_path=script_path,
        words_json_path=words_json_path,
        source_mp4=resolved_ed_source,
        out_plan_path=plan_sidecar,
        out_otio_path=refresh_otio,
        saliency_json_path=saliency_sidecar if saliency_sidecar.is_file() else None,
        camera_plan_json_path=camera_plan_sidecar if camera_plan_sidecar.is_file() else None,
        platform_profile=platform_profile,
        confidential=confidential,
    )
    return plan_sidecar, refresh_otio


def remux_v8_clip_subtitles(
    clip_target: Path,
    repairs: Sequence[WordRepair],
    *,
    hook_title_ckb: str | None = None,
    cover_at_seconds: float | None = None,
    show_cards: bool | None = None,
    disabled_card_indices: Sequence[int] | None = None,
    measure_vmaf: bool = False,
    encoder: str = "h264_nvenc",
    keep_overlay: bool = False,
    enable_grill: bool = True,
    ffmpeg: Path | None = None,
    fonts_dir: Path | None = None,
    subtitle_renderer: V8SubtitleRendererProtocol | None = None,
) -> RemuxSubsResult:
    """Apply 1:1 Kurdish word fixes, hook title edits, and card toggles onto clean base MP4."""
    from hawedit.delivery import build_srt
    from hawedit.v8.delivery_pack import extract_v8_cover_png, write_social_handoff

    t0 = time.monotonic()
    clean_hook_override = hook_title_ckb.strip() if hook_title_ckb is not None else None
    if hook_title_ckb is not None and not clean_hook_override:
        raise _c().V8CompileError("hook_title_ckb override must not be empty")
    if (
        not repairs
        and clean_hook_override is None
        and cover_at_seconds is None
        and show_cards is None
        and disabled_card_indices is None
    ):
        raise _c().V8CompileError(
            "remux_v8_clip_subtitles requires at least one WordRepair, hook_title_ckb, "
            "cover_at_seconds, show_cards, or disabled_card_indices"
        )

    clip_id, out_dir, mp4_path, clean_base_path, words_json_path, script_path = (
        _resolve_remux_paths(clip_target)
    )
    if not clean_base_path.is_file() or clean_base_path.stat().st_size == 0:
        raise _c().V8CompileError(
            f"Clean subtitle-free base missing: {clean_base_path} "
            "(compile with --pro or --keep-clean-base to enable 15-second remux-subs)"
        )
    if not words_json_path.is_file():
        raise _c().V8CompileError(f"Word manifest missing: {words_json_path}")
    if not script_path.is_file():
        raise _c().V8CompileError(f"Director script missing: {script_path}")

    try:
        meta = json.loads(words_json_path.read_text(encoding="utf-8"))
        script = DirectorScript.from_json(script_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, DirectorScriptError) as exc:
        raise _c().V8CompileError(f"Failed loading clip metadata for remux-subs: {exc}") from exc

    if not isinstance(meta, dict):
        raise _c().V8CompileError(
            f"Word manifest {words_json_path} must be a JSON object, got {type(meta).__name__}"
        )

    raw_words = meta.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        raise _c().V8CompileError(f"Word manifest {words_json_path} contains no words")

    try:
        parsed_words: list[Word] = []
        for item in raw_words:
            if not isinstance(item, Mapping):
                raise TypeError(f"expected word object, got {type(item).__name__}")
            raw_w = item["w"]
            if not isinstance(raw_w, str):
                raise TypeError(f"word text 'w' must be a string, got {type(raw_w).__name__}")
            raw_start = item["start_ms"]
            raw_end = item["end_ms"]
            if isinstance(raw_start, bool) or isinstance(raw_end, bool):
                raise TypeError("word timestamps must be integers, not bool")
            raw_conf = item.get("conf", 1.0)
            if isinstance(raw_conf, bool):
                raise TypeError("word conf must be numeric, not bool")
            parsed_words.append(
                Word(
                    w=raw_w,
                    start_ms=int(raw_start),
                    end_ms=int(raw_end),
                    conf=float(raw_conf),
                )
            )
        words = tuple(parsed_words)
    except (KeyError, TypeError, ValueError) as exc:
        raise _c().V8CompileError(f"Malformed word record in {words_json_path}: {exc}") from exc

    validated_repairs: list[WordRepair] = []
    seen_indices: set[int] = set()
    for rep in repairs:
        idx = rep.word_index
        if idx in seen_indices:
            raise _c().V8CompileError(f"Duplicate word_index {idx} in remux-subs repairs")
        if not (0 <= idx < len(words)):
            raise _c().V8CompileError(
                f"word_index {idx} out of range (clip {clip_id} has {len(words)} words)"
            )
        repaired_tok = rep.repaired.strip()
        if not repaired_tok or any(ch.isspace() for ch in repaired_tok):
            raise _c().V8CompileError(
                f"Strict 1:1 token parity violated at index {idx}: {rep.repaired!r}"
            )
        cur_tok = words[idx].w
        if (
            rep.original
            and rep.original != repaired_tok
            and rep.original.strip() != cur_tok.strip()
        ):
            raise _c().V8CompileError(
                f"Original token mismatch at index {idx}: "
                f"expected {cur_tok!r}, got {rep.original!r}"
            )
        seen_indices.add(idx)
        validated_repairs.append(
            WordRepair(
                word_index=idx,
                original=cur_tok,
                repaired=_c()._sanitize_kurdish_repaired_token(repaired_tok),
                reason=rep.reason or "human_fix",
            )
        )

    new_words = _c().apply_word_repairs(words, validated_repairs) if validated_repairs else words
    prior_script_repairs = tuple(script.word_repairs)
    merged_repairs_map: dict[int, WordRepair] = {r.word_index: r for r in prior_script_repairs}
    for vr in validated_repairs:
        existing = merged_repairs_map.get(vr.word_index)
        merged_repairs_map[vr.word_index] = WordRepair(
            word_index=vr.word_index,
            original=existing.original if existing is not None else vr.original,
            repaired=vr.repaired,
            reason=vr.reason,
        )
    base_hook_title = (
        clean_hook_override if clean_hook_override is not None else script.hook_title_ckb
    )
    synced_hook_title = (
        _c()._sync_hook_title_for_repairs(base_hook_title, validated_repairs)
        if validated_repairs
        else base_hook_title
    )
    updated_beats = (
        _c().remap_caption_beats_after_repairs(
            script.caption_beats,
            {i: (i,) for i in range(len(new_words))},
            len(new_words),
            repaired_words=new_words,
        )
        if validated_repairs and any(len(b.word_indices) == 3 for b in script.caption_beats)
        else script.caption_beats
    )
    updated_script = replace(
        script,
        hook_title_ckb=synced_hook_title,
        caption_beats=updated_beats,
        word_repairs=tuple(merged_repairs_map[k] for k in sorted(merged_repairs_map)),
    )

    raw_platform = meta.get("platform_profile", "reels")
    if raw_platform is None:
        platform_profile: PlatformProfile = "reels"
    elif not isinstance(raw_platform, str) or raw_platform not in _c()._PLATFORM_PROFILES:
        raise _c().V8CompileError(
            f"Unsupported platform_profile in {words_json_path}: {raw_platform!r}"
        )
    else:
        platform_profile = raw_platform  # type: ignore[assignment]

    duration_ms = _parse_pos_int_meta(
        meta, "duration_ms", max(w.end_ms for w in new_words), words_json_path
    )
    fps = _parse_finite_float_meta(meta, "fps", 25.0, words_json_path, strictly_positive=True)
    width = _parse_pos_int_meta(meta, "width", 1080, words_json_path)
    height = _parse_pos_int_meta(meta, "height", 1920, words_json_path)
    source_width = _parse_pos_int_meta(meta, "source_width", width, words_json_path)
    source_height = _parse_pos_int_meta(meta, "source_height", height, words_json_path)
    default_hook_y = (
        140.0
        if platform_profile == "reels"
        else _c()._platform_clamp_hook_y_top_px(140.0, platform_profile, height)
    )
    hook_y_top_px = _parse_finite_float_meta(
        meta, "hook_y_top_px", default_hook_y, words_json_path, strictly_positive=False
    )

    raw_seam_cuts = meta.get("seam_cuts_ms")
    seam_cuts_ms: tuple[int, ...] = ()
    if isinstance(raw_seam_cuts, list):
        seam_cuts_ms = tuple(
            int(t)
            for t in raw_seam_cuts
            if isinstance(t, int) and not isinstance(t, bool) and t > 0
        )

    raw_shot_cuts = meta.get("camera_shot_cuts_ms")
    camera_shot_cuts_ms: tuple[int, ...] = ()
    if isinstance(raw_shot_cuts, list):
        camera_shot_cuts_ms = tuple(
            int(t)
            for t in raw_shot_cuts
            if isinstance(t, int) and not isinstance(t, bool) and t > 0
        )

    sub_engine_raw = meta.get("sub_engine")
    if sub_engine_raw is None:
        sub_engine: SubtitleEngine = "skia"
    elif not isinstance(sub_engine_raw, str) or sub_engine_raw not in _c()._SUBTITLE_ENGINES:
        raise _c().V8CompileError(f"Invalid sub_engine in {words_json_path}: {sub_engine_raw!r}")
    else:
        sub_engine = sub_engine_raw  # type: ignore[assignment]
    if sub_engine == "libass":
        raise _c().V8CompileError(
            f"remux-subs requires an overlay-capable subtitle engine, got {sub_engine!r}"
        )

    try:
        raw_style = meta.get("style_preset")
        if raw_style is not None and not isinstance(raw_style, str):
            raise TypeError(f"style_preset must be a string, got {type(raw_style).__name__}")
        raw_accent = meta.get("brand_accent_hex")
        if raw_accent is not None and not isinstance(raw_accent, str):
            raise TypeError(f"brand_accent_hex must be a string, got {type(raw_accent).__name__}")
        style_preset = get_client_style_preset(
            raw_style or "viral_gold",
            accent_hex_override=raw_accent,
        )

        raw_speaker_name = meta.get("speaker_name_ckb")
        raw_speaker_role = meta.get("speaker_role_ckb")
        if raw_speaker_name is not None and not isinstance(raw_speaker_name, str):
            raise TypeError("speaker_name_ckb must be a string or null")
        if raw_speaker_role is not None and not isinstance(raw_speaker_role, str):
            raise TypeError("speaker_role_ckb must be a string or null")
        speaker_bio = (raw_speaker_name, raw_speaker_role) if raw_speaker_name else None

        raw_ec_title = meta.get("end_card_title_ckb")
        raw_ec_sub = meta.get("end_card_subtitle_ckb")
        raw_ec_handle = meta.get("end_card_handle")
        if raw_ec_title is not None and not isinstance(raw_ec_title, str):
            raise TypeError("end_card_title_ckb must be a string or null")
        if raw_ec_sub is not None and not isinstance(raw_ec_sub, str):
            raise TypeError("end_card_subtitle_ckb must be a string or null")
        if raw_ec_handle is not None and not isinstance(raw_ec_handle, str):
            raise TypeError("end_card_handle must be a string or null")
        end_card = (raw_ec_title, raw_ec_sub, raw_ec_handle) if raw_ec_title else None

        raw_crops = meta.get("locked_crops")
        if raw_crops is None:
            locked_crops: tuple[LockedCropWindow, ...] = ()
        elif not isinstance(raw_crops, list):
            raise TypeError(f"locked_crops must be a list, got {type(raw_crops).__name__}")
        else:
            parsed_crops: list[LockedCropWindow] = []
            for c in raw_crops:
                if not isinstance(c, Mapping):
                    raise TypeError(f"locked_crops entry must be an object, got {type(c).__name__}")
                int_vals: dict[str, int] = {}
                for k in (
                    "start_ms",
                    "end_ms",
                    "focus_x_px",
                    "face_center_y_px",
                    "face_height_px",
                ):
                    v = c[k]
                    if isinstance(v, bool) or not isinstance(v, int):
                        raise TypeError(f"locked_crops.{k} must be int, got {v!r}")
                    int_vals[k] = v
                tid = c.get("active_track_id")
                if tid is not None and (isinstance(tid, bool) or not isinstance(tid, int)):
                    raise TypeError(
                        f"locked_crops.active_track_id must be int or null, got {tid!r}"
                    )
                parsed_crops.append(
                    _c().LockedCropWindow(
                        start_ms=int_vals["start_ms"],
                        end_ms=int_vals["end_ms"],
                        focus_x_px=int_vals["focus_x_px"],
                        face_center_y_px=int_vals["face_center_y_px"],
                        face_height_px=int_vals["face_height_px"],
                        active_track_id=tid,
                    )
                )
            locked_crops = tuple(parsed_crops)

        raw_splits = meta.get("split_screen_windows_ms")
        if raw_splits is None:
            split_timings: list[tuple[int, int]] = []
        elif not isinstance(raw_splits, list):
            raise TypeError(
                f"split_screen_windows_ms must be a list, got {type(raw_splits).__name__}"
            )
        else:
            split_timings = []
            for pair in raw_splits:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError(
                        f"split_screen_windows_ms entry must be [start, end], got {pair!r}"
                    )
                s_ms, e_ms = pair[0], pair[1]
                if (
                    isinstance(s_ms, bool)
                    or not isinstance(s_ms, int)
                    or isinstance(e_ms, bool)
                    or not isinstance(e_ms, int)
                ):
                    raise TypeError(f"split_screen_windows_ms bounds must be ints, got {pair!r}")
                split_timings.append((s_ms, e_ms))
    except (KeyError, TypeError, ValueError) as exc:
        raise _c().V8CompileError(f"Malformed metadata in {words_json_path}: {exc}") from exc

    raw_co_end = meta.get("cold_open_end_ms")
    cold_open_end_ms: int | None
    if raw_co_end is None:
        cold_open_end_ms = None
    elif isinstance(raw_co_end, bool) or not isinstance(raw_co_end, int) or raw_co_end < 0:
        raise _c().V8CompileError(f"Invalid cold_open_end_ms in {words_json_path}: {raw_co_end!r}")
    else:
        cold_open_end_ms = raw_co_end if raw_co_end > 0 else None

    raw_hard_breaks = meta.get("hard_breaks_ms")
    hard_breaks_ms: tuple[int, ...]
    if raw_hard_breaks is None:
        hard_breaks_ms = ()
    elif not isinstance(raw_hard_breaks, list):
        raise _c().V8CompileError(
            f"Invalid hard_breaks_ms in {words_json_path}: expected list of ints, "
            f"got {type(raw_hard_breaks).__name__}"
        )
    else:
        parsed_breaks: list[int] = []
        for br in raw_hard_breaks:
            if isinstance(br, bool) or not isinstance(br, int) or br < 0:
                raise _c().V8CompileError(
                    f"Invalid hard_breaks_ms entry in {words_json_path}: {br!r}"
                )
            if br > 0:
                parsed_breaks.append(br)
        hard_breaks_ms = tuple(parsed_breaks)

    if split_timings:
        hard_breaks_ms = _c()._merge_split_hard_breaks(hard_breaks_ms, split_timings, duration_ms)

    raw_soft_breaks = meta.get("soft_breaks_ms")
    soft_breaks_ms: tuple[int, ...] = (
        tuple(
            int(b)
            for b in raw_soft_breaks
            if isinstance(b, int) and not isinstance(b, bool) and b > 0
        )
        if isinstance(raw_soft_breaks, list)
        else ()
    )
    raw_lang = meta.get("language")
    clip_lang: SupportedLanguage = (
        raw_lang  # type: ignore[assignment]
        if isinstance(raw_lang, str) and raw_lang in ("ckb", "en", "ar", "auto")
        else "ckb"
    )

    raw_protected_boxes = meta.get("protected_boxes_ms")
    protected_boxes_ms: tuple[tuple[int, int, int, int], ...] = ()
    if raw_protected_boxes is not None:
        if not isinstance(raw_protected_boxes, list):
            raise _c().V8CompileError(f"Invalid protected_boxes_ms in {words_json_path}")
        parsed_pboxes: list[tuple[int, int, int, int]] = []
        for entry in raw_protected_boxes:
            if (
                not isinstance(entry, list)
                or len(entry) != 4
                or any(isinstance(v, bool) or not isinstance(v, int) for v in entry)
                or entry[0] < 0
                or entry[2] < 0
                or entry[1] <= entry[0]
                or entry[3] <= entry[2]
            ):
                raise _c().V8CompileError(
                    f"Invalid protected_boxes_ms entry in {words_json_path}: {entry!r}"
                )
            parsed_pboxes.append((int(entry[0]), int(entry[1]), int(entry[2]), int(entry[3])))
        protected_boxes_ms = tuple(parsed_pboxes)

    eff_show_cards = bool(meta.get("show_cards", False)) if show_cards is None else bool(show_cards)
    raw_prev_disabled = meta.get("disabled_card_indices")
    prev_disabled: list[int] = (
        [
            int(i)
            for i in raw_prev_disabled
            if isinstance(i, int) and not isinstance(i, bool) and i >= 0
        ]
        if isinstance(raw_prev_disabled, list)
        else []
    )
    eff_disabled_cards: tuple[int, ...] = (
        tuple(sorted({int(i) for i in disabled_card_indices if int(i) >= 0}))
        if disabled_card_indices is not None
        else tuple(sorted(set(prev_disabled)))
    )
    disabled_card_set = frozenset(eff_disabled_cards)
    render_script = (
        replace(
            updated_script,
            visual_interrupts=tuple(
                vi
                for i, vi in enumerate(updated_script.visual_interrupts)
                if i not in disabled_card_set
            ),
        )
        if disabled_card_set
        else updated_script
    )

    if subtitle_renderer is not None:
        active_sub: V8SubtitleRendererProtocol = subtitle_renderer
    else:
        default_sub = _c().DefaultV8SubtitleRenderer(
            fonts_dir=fonts_dir,
            fps=fps,
            width=1080,
            height=1920,
            ffmpeg=ffmpeg,
            style_preset=style_preset,
            speaker_bio=speaker_bio,
            end_card=end_card,
            progress_bar=bool(meta.get("progress_bar", False)),
            show_hook_banner=bool(meta.get("show_hook_banner", False)),
            show_cards=eff_show_cards,
            platform_profile=platform_profile,
            crop_to_active_band=bool(meta.get("crop_skia_overlay_band", True)),
        )
        default_sub.protect_outro_faces(
            locked_crops, source_width, source_height, duration_ms, split_timings
        )
        default_sub.set_face_boxes(locked_crops, source_width, source_height)
        default_sub.set_protected_boxes(protected_boxes_ms)
        default_sub.set_split_screen_windows(split_timings)
        default_sub.set_hook_y_top_px(hook_y_top_px)
        default_sub.set_hard_breaks_ms(hard_breaks_ms)
        if soft_breaks_ms:
            default_sub.set_soft_breaks_ms(soft_breaks_ms)
        default_sub.set_cold_open_end_ms(cold_open_end_ms)
        default_sub._stage_stem = "s"
        active_sub = default_sub

    staged_social_zip: Path | None = None
    srt_path = out_dir / f"{clip_id}.v8.srt"
    cover_path = out_dir / f"{clip_id}.v8.cover.png"
    social_zip = mp4_path.with_suffix(".social.zip")
    grill_passed: bool | None = None
    measured_vmaf: float | None = None
    grill_report: VideoGrillReport | None = None
    with tempfile.TemporaryDirectory(prefix=".rmx_", dir=out_dir) as sub_tmp:
        sub_stage_dir = Path(sub_tmp)
        staged_mp4 = sub_stage_dir / "s.mp4"
        sub_art = active_sub.render_subtitles(
            words=new_words,
            script=render_script,
            clip_duration_ms=duration_ms,
            out_dir=sub_stage_dir,
            engine=sub_engine,
        )
        if sub_art.overlay_path is None:
            raise _c().V8CompileError(
                f"remux-subs requires an overlay-capable subtitle engine, got {sub_engine!r}"
            )
        overlay_path = sub_art.overlay_path
        try:
            _c().composite_subtitle_overlay_onto_clean_base(
                clean_base_path,
                overlay_path,
                staged_mp4,
                encoder=encoder,
                crf=20,
                fps=fps,
                deliverable=True,
                ffmpeg=ffmpeg,
            )

            # Stage .v8.srt from the exact rendered subtitle chunks so forensic grill validates
            # the real SRT cues about to be promoted (zero blind spots vs burned-in pixels).
            power_idx = frozenset(
                b.power_word_index
                for b in updated_script.caption_beats
                if b.power_word_index is not None
            )
            srt_chunks = (
                sub_art.chunks
                if sub_art.chunks
                else pace_viral_captions(
                    new_words,
                    duration_ms=duration_ms,
                    power_word_indices=power_idx,
                    hard_breaks_ms=hard_breaks_ms,
                    soft_breaks_ms=soft_breaks_ms,
                )
            )
            srt_sentences = chunks_to_srt_sentences(srt_chunks, new_words)
            staged_srt = sub_stage_dir / "s.srt"
            write_text_atomic(
                staged_srt, build_srt(srt_sentences, clip_in_ms=0, clip_duration_ms=duration_ms)
            )

            if enable_grill:
                remux_max_sil = _parse_finite_float_meta(
                    meta, "max_silence_s", 0.48, words_json_path
                )
                report = _c().grill_rendered_v8_video(
                    staged_mp4,
                    expected_duration_ms=duration_ms,
                    max_silence_s=remux_max_sil,
                    ffmpeg=ffmpeg,
                    cut_times_ms=seam_cuts_ms,
                    shot_cuts_ms=camera_shot_cuts_ms,
                    locked_crops=locked_crops,
                    source_height=source_height,
                    subtitle_srt_path=staged_srt,
                    subtitle_chunks=srt_chunks,
                )
                grill_report = report
                grill_passed = bool(report.passed)

            if measure_vmaf:
                with tempfile.TemporaryDirectory(prefix="hawedit_remux_vmaf_") as vtmp:
                    ref_mp4 = _c().composite_subtitle_overlay_onto_clean_base(
                        clean_base_path,
                        overlay_path,
                        Path(vtmp) / "ref.mp4",
                        encoder="libx264",
                        crf=4,
                        fps=fps,
                        deliverable=True,
                        ffmpeg=ffmpeg,
                    )
                    measured_vmaf = _c().measure_clip_vmaf(staged_mp4, ref_mp4, ffmpeg=ffmpeg)
                if measured_vmaf is None:
                    raise _c().ReelQualityError(f"remux-subs VMAF probe failed for {clip_id}")
                if grill_report is not None:
                    v_defects = list(grill_report.defects)
                    if measured_vmaf < _c().VMAF_MIN_SCORE:
                        v_defects.append(
                            f"vmaf_below_floor: {measured_vmaf:.2f} < {_c().VMAF_MIN_SCORE:.1f}"
                        )
                    grill_report = replace(
                        grill_report,
                        vmaf_score=measured_vmaf,
                        passed=not v_defects,
                        defects=tuple(v_defects),
                    )
                    grill_passed = grill_report.passed
                if measured_vmaf < _c().VMAF_MIN_SCORE:
                    raise _c().ReelQualityError(
                        f"remux-subs VMAF failed for {clip_id}: "
                        f"{measured_vmaf:.2f} < {_c().VMAF_MIN_SCORE:.1f}"
                    )

            if grill_report is not None and not grill_report.passed:
                raise _c().ReelQualityError(
                    f"remux-subs forensic grill failed for {clip_id}: "
                    + "; ".join(grill_report.defects)
                )

            # Stage .v8.cover.png (from staged_mp4) and .v8.social.zip BEFORE promoting
            # live mp4_path so any FFmpeg/IO failure leaves live deliverables untouched.
            staged_cover = sub_stage_dir / "s.png"
            extract_v8_cover_png(
                staged_mp4,
                staged_cover,
                at_seconds=cover_at_seconds,
                ffmpeg=ffmpeg,
            )

            default_post = (
                f"{updated_script.hook_title_ckb or clip_id}\n\n"
                f"{default_social_hashtags(clip_lang)}"
            )
            post_text, preserved_variants = _preserve_social_zip_variants(
                social_zip,
                default_post_text=default_post,
                variant_root=sub_stage_dir / "v",
            )
            staged_social_zip = write_social_handoff(
                staged_mp4, staged_srt, staged_cover, post_text, variants=preserved_variants
            )

            _c()._replace_with_retry(staged_mp4, mp4_path)
            _c()._replace_with_retry(staged_srt, srt_path)
            _c()._replace_with_retry(staged_cover, cover_path)
            _c()._replace_with_retry(staged_social_zip, social_zip)
            final_ass = out_dir / f"{clip_id}.v8.ass"
            if (
                sub_art.ass_path is not None
                and sub_art.ass_path.is_file()
                and sub_art.ass_path.resolve() != final_ass.resolve()
            ):
                _c()._replace_with_retry(sub_art.ass_path, final_ass)
            if keep_overlay:
                final_overlay = out_dir / f"{clip_id}.v8.overlay.mov"
                if overlay_path.is_file() and overlay_path.resolve() != final_overlay.resolve():
                    _c()._replace_with_retry(overlay_path, final_overlay)
                    src_band = overlay_band_metadata_path(overlay_path)
                    dst_band = overlay_band_metadata_path(final_overlay)
                    if src_band.is_file():
                        _c()._replace_with_retry(src_band, dst_band)
                    else:
                        dst_band.unlink(missing_ok=True)
        finally:
            staged_mp4.unlink(missing_ok=True)
            if staged_social_zip is not None:
                staged_social_zip.unlink(missing_ok=True)
            if not keep_overlay:
                overlay_path.unlink(missing_ok=True)
                overlay_band_metadata_path(overlay_path).unlink(missing_ok=True)

    if grill_report is not None:
        grill_report = replace(grill_report, mp4_path=mp4_path)
        write_text_atomic(
            out_dir / f"{clip_id}.grill.json",
            json.dumps(grill_report.to_dict(), ensure_ascii=False, indent=2) + "\n",
        )

    # Chain TokenRevision history (preserving prior v8_director repairs separately from remux_subs).
    raw_rev_history = meta.get("revision_history")
    revision_history: list[dict[str, Any]] = (
        [dict(entry) for entry in raw_rev_history if isinstance(entry, Mapping)]
        if isinstance(raw_rev_history, list)
        else []
    )
    if not revision_history and prior_script_repairs:
        revision_history.append(
            {
                "author": "v8_director",
                "reason": "; ".join(f"tok_{r.word_index}:{r.reason}" for r in prior_script_repairs),
                "repairs": [_c()._sanitize_word_repair(r).to_dict() for r in prior_script_repairs],
            }
        )
    revision_history.append(
        {
            "author": "remux_subs",
            "reason": "; ".join(f"tok_{r.word_index}:{r.reason}" for r in validated_repairs),
            "repairs": [_c()._sanitize_word_repair(r).to_dict() for r in validated_repairs],
        }
    )

    prev_speakers: dict[int, str] = {}
    for idx_w, raw_item in enumerate(raw_words):
        if isinstance(raw_item, Mapping):
            spk_val = raw_item.get("speaker")
            if isinstance(spk_val, str) and spk_val.strip():
                prev_speakers[idx_w] = spk_val.strip()

    # Persist updated script & word manifest.
    write_text_atomic(script_path, updated_script.to_json(indent=2) + "\n")
    meta["hook_title_ckb"] = updated_script.hook_title_ckb
    meta["show_cards"] = eff_show_cards
    meta["disabled_card_indices"] = list(eff_disabled_cards)
    meta["platform_profile"] = platform_profile
    meta["cold_open_end_ms"] = cold_open_end_ms
    meta["hard_breaks_ms"] = list(hard_breaks_ms)
    meta["revision_history"] = revision_history
    meta["words"] = [
        {
            "idx": idx,
            "w": w.w,
            "start_ms": w.start_ms,
            "end_ms": w.end_ms,
            "conf": round(float(w.conf), 4),
            **({"speaker": prev_speakers[idx]} if idx in prev_speakers else {}),
        }
        for idx, w in enumerate(new_words)
    ]
    write_text_atomic(words_json_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    refreshed_plan_path, refreshed_otio_path = _refresh_editorial_sidecars(
        out_dir=out_dir,
        clip_id=clip_id,
        mp4_path=mp4_path,
        script_path=script_path,
        words_json_path=words_json_path,
        platform_profile=platform_profile,
        confidential=bool(meta.get("confidential", False)),
    )

    return RemuxSubsResult(
        clip_id=clip_id,
        mp4_path=mp4_path,
        clean_base_path=clean_base_path,
        srt_path=srt_path,
        cover_png_path=cover_path,
        words_json_path=words_json_path,
        director_json_path=script_path,
        social_zip_path=social_zip,
        repairs_applied=tuple(validated_repairs),
        wall_seconds=time.monotonic() - t0,
        grill_passed=grill_passed,
        vmaf_score=measured_vmaf,
        editorial_plan_path=refreshed_plan_path,
        otio_path=refreshed_otio_path,
    )


@dataclass(frozen=True, slots=True)
class ExportMasterResult:
    """Result of a zero-LLM master/B-roll re-render from frozen clip artifacts (D-425)."""

    clip_id: str
    mp4_path: Path
    clean_base_path: Path
    cover_png_path: Path
    words_json_path: Path
    width: int
    height: int
    render_tier: RenderTier
    wall_seconds: float
    grill_passed: bool | None = None
    broll_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "mp4_path": str(self.mp4_path),
            "clean_base_path": str(self.clean_base_path),
            "cover_png_path": str(self.cover_png_path),
            "words_json_path": str(self.words_json_path),
            "width": self.width,
            "height": self.height,
            "render_tier": self.render_tier,
            "wall_seconds": round(self.wall_seconds, 3),
            "grill_passed": self.grill_passed,
            "broll_count": self.broll_count,
        }


def _resolve_verified_local_broll_asset(
    filename: str,
    allowed_dirs: Sequence[Path],
) -> Path:
    """Resolve a user-selected B-roll asset strictly inside verified local/cached dirs (D-425)."""
    if any(ord(ch) < 32 for ch in filename):
        raise _c().V8CompileError(
            f"Invalid B-roll asset filename (control characters refused): {filename!r}"
        )
    clean_name = filename.strip()
    if (
        not clean_name
        or "/" in clean_name
        or "\\" in clean_name
        or ".." in clean_name
        or Path(clean_name).name != clean_name
    ):
        raise _c().V8CompileError(
            f"Invalid B-roll asset filename (path traversal refused): {filename!r}"
        )
    import stat as _stat

    from hawedit.atomic_fs import is_reparse_point

    for base_dir in allowed_dirs:
        try:
            bd_st = os.lstat(base_dir)
        except OSError:
            continue
        if (
            _stat.S_ISLNK(bd_st.st_mode)
            or is_reparse_point(bd_st)
            or not _stat.S_ISDIR(bd_st.st_mode)
        ):
            continue
        root_resolved = base_dir.resolve()
        cand_raw = root_resolved / clean_name
        if not os.path.lexists(cand_raw):
            continue
        c_st = os.lstat(cand_raw)
        if _stat.S_ISLNK(c_st.st_mode) or is_reparse_point(c_st) or not _stat.S_ISREG(c_st.st_mode):
            raise _c().V8CompileError(
                f"Invalid B-roll asset {clean_name!r} (symlink or non-regular file refused)"
            )
        cand = cand_raw.resolve()
        if cand.parent != root_resolved:
            continue
        assert_asset_provenance(cand)
        return cand
    raise _c().V8CompileError(
        f"Requested B-roll asset {clean_name!r} not found in verified local/cached directories"
    )


def export_v8_clip_master(
    clip_target: Path,
    *,
    width: int = 2160,
    height: int = 3840,
    broll_swaps: Mapping[int, str | None] | None = None,
    show_cards: bool | None = None,
    disabled_card_indices: Sequence[int] | None = None,
    hook_title_ckb: str | None = None,
    cover_at_seconds: float | None = None,
    repairs: Sequence[WordRepair] = (),
    source_mp4: Path | None = None,
    encoder: str = "h264_nvenc",
    enable_grill: bool = True,
    ffmpeg: Path | None = None,
    fonts_dir: Path | None = None,
    clip_renderer: V8ClipRendererProtocol | None = None,
    subtitle_renderer: V8SubtitleRendererProtocol | None = None,
) -> ExportMasterResult:
    """Re-render a 1080p/4K master or apply B-roll swaps from frozen clip state with ZERO LLM/ASD.

    Reads ``.words.json`` and ``.director.json``, applies any validated local/cached B-roll
    swaps, card toggles, or word repairs (zero web egress; strictly confidential-safe), recompiles
    camera motion at ``width x height``, re-renders clean base + subtitle overlay + deliverables,
    optionally grills, and atomically promotes all artifacts (D-425).
    """
    from hawedit.delivery import build_srt
    from hawedit.v8.delivery_pack import extract_v8_cover_png, write_social_handoff

    t0 = time.monotonic()
    if width < 2 or height < 2 or width % 2 != 0 or height % 2 != 0:
        raise _c().V8CompileError(
            f"Master export dimensions must be even integers >= 2, got {width}x{height}"
        )

    clip_id, out_dir, mp4_path, clean_base_path, words_json_path, script_path = (
        _resolve_remux_paths(clip_target)
    )
    if not words_json_path.is_file():
        raise _c().V8CompileError(f"Word manifest missing: {words_json_path}")
    if not script_path.is_file():
        raise _c().V8CompileError(f"Director script missing: {script_path}")

    try:
        meta = json.loads(words_json_path.read_text(encoding="utf-8"))
        script = DirectorScript.from_json(script_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, DirectorScriptError) as exc:
        raise _c().V8CompileError(f"Failed loading clip metadata for master export: {exc}") from exc
    if not isinstance(meta, dict):
        raise _c().V8CompileError(f"Word manifest {words_json_path} must be a JSON object")

    raw_src = str(source_mp4) if source_mp4 is not None else str(meta.get("source_mp4") or "")
    resolved_src = Path(raw_src) if raw_src.strip() else None
    if resolved_src is None or not resolved_src.is_file():
        raise _c().V8CompileError(
            f"Source video missing for master export ({resolved_src}); cannot re-render master"
        )

    raw_words = meta.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        raise _c().V8CompileError(f"Word manifest {words_json_path} contains no words")
    words = tuple(
        Word(
            w=str(item["w"]),
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            conf=float(item.get("conf", 1.0)),
        )
        for item in raw_words
        if isinstance(item, Mapping)
    )
    prev_speakers: dict[int, str] = {}
    for idx_w, raw_item in enumerate(raw_words):
        if isinstance(raw_item, Mapping):
            spk_val = raw_item.get("speaker")
            if isinstance(spk_val, str) and spk_val.strip():
                prev_speakers[idx_w] = spk_val.strip()

    revision_history_entries: list[dict[str, Any]] = (
        [dict(item) for item in meta["revision_history"] if isinstance(item, Mapping)]
        if isinstance(meta.get("revision_history"), list)
        else []
    )
    sanitized_master_repairs: list[WordRepair] = []
    if repairs:
        for r in repairs:
            sanitized_master_repairs.append(
                replace(
                    r,
                    repaired=(
                        _c()._sanitize_kurdish_repaired_token(r.repaired)
                        if r.repaired.strip()
                        else r.repaired
                    ),
                )
            )
        words, master_idx_map = _c().apply_word_repairs_with_index_map(
            words, sanitized_master_repairs
        )
        remapped_speakers: dict[int, str] = {}
        for old_i, spk in prev_speakers.items():
            for new_i in master_idx_map.get(old_i, ()):
                if 0 <= new_i < len(words):
                    remapped_speakers[new_i] = spk
        prev_speakers = remapped_speakers
        merged_master_repairs: dict[int, WordRepair] = {
            r.word_index: r for r in script.word_repairs
        }
        for sr in sanitized_master_repairs:
            existing_r = merged_master_repairs.get(sr.word_index)
            merged_master_repairs[sr.word_index] = WordRepair(
                word_index=sr.word_index,
                original=existing_r.original if existing_r is not None else sr.original,
                repaired=sr.repaired,
                reason=sr.reason,
                op=sr.op,
            )
        new_beats = (
            _c().remap_caption_beats_after_repairs(
                script.caption_beats, master_idx_map, len(words), repaired_words=words
            )
            if script.caption_beats
            and (
                any(r.op != "replace" for r in sanitized_master_repairs)
                or any(len(b.word_indices) == 3 for b in script.caption_beats)
            )
            else script.caption_beats
        )
        script = replace(
            script,
            caption_beats=new_beats,
            word_repairs=tuple(merged_master_repairs[k] for k in sorted(merged_master_repairs)),
        )
        revision_history_entries.append(
            {
                "author": "studio_master_export",
                "reason": "; ".join(
                    f"tok_{r.word_index}:{r.reason}" for r in sanitized_master_repairs
                ),
                "repairs": [
                    _c()._sanitize_word_repair(r).to_dict() for r in sanitized_master_repairs
                ],
            }
        )
    base_master_hook = (
        hook_title_ckb.strip()
        if (hook_title_ckb is not None and hook_title_ckb.strip())
        else script.hook_title_ckb
    )
    synced_master_hook = (
        _c()._sync_hook_title_for_repairs(base_master_hook, sanitized_master_repairs)
        if sanitized_master_repairs
        else base_master_hook
    )
    if synced_master_hook != script.hook_title_ckb:
        script = replace(script, hook_title_ckb=synced_master_hook)

    clip_in_ms = (
        _parse_pos_int_meta(meta, "clip_in_ms", 0, words_json_path) if meta.get("clip_in_ms") else 0
    )
    clip_out_ms = _parse_pos_int_meta(
        meta, "clip_out_ms", max(w.end_ms for w in words), words_json_path
    )
    duration_ms = _parse_pos_int_meta(
        meta, "duration_ms", max(1, clip_out_ms - clip_in_ms), words_json_path
    )
    fps = _parse_finite_float_meta(meta, "fps", 25.0, words_json_path, strictly_positive=True)
    source_width = _parse_pos_int_meta(meta, "source_width", 1920, words_json_path)
    source_height = _parse_pos_int_meta(meta, "source_height", 1080, words_json_path)
    sub_engine_raw = str(meta.get("sub_engine") or "skia")
    sub_engine: SubtitleEngine = (
        sub_engine_raw  # type: ignore[assignment]
        if sub_engine_raw in _c()._SUBTITLE_ENGINES
        else "skia"
    )
    platform_raw = str(meta.get("platform_profile") or "reels")
    platform_profile: PlatformProfile = (
        platform_raw  # type: ignore[assignment]
        if platform_raw in _c()._PLATFORM_PROFILES
        else "reels"
    )
    eff_show_cards = bool(meta.get("show_cards", False)) if show_cards is None else bool(show_cards)
    raw_prev_dis = meta.get("disabled_card_indices")
    prev_dis = (
        [int(i) for i in raw_prev_dis if isinstance(i, int) and not isinstance(i, bool) and i >= 0]
        if isinstance(raw_prev_dis, list)
        else []
    )
    eff_disabled_cards = (
        tuple(sorted({int(i) for i in disabled_card_indices if int(i) >= 0}))
        if disabled_card_indices is not None
        else tuple(sorted(set(prev_dis)))
    )
    render_script = (
        replace(
            script,
            visual_interrupts=tuple(
                vi
                for i, vi in enumerate(script.visual_interrupts)
                if i not in set(eff_disabled_cards)
            ),
        )
        if eff_disabled_cards
        else script
    )

    locked_crops = tuple(
        _c().LockedCropWindow(
            start_ms=int(c["start_ms"]),
            end_ms=int(c["end_ms"]),
            focus_x_px=int(c["focus_x_px"]),
            face_center_y_px=int(c["face_center_y_px"]),
            face_height_px=int(c["face_height_px"]),
            active_track_id=c.get("active_track_id"),
        )
        for c in (meta.get("locked_crops") or ())
        if isinstance(c, Mapping)
    )
    raw_spans = meta.get("assembly_spans") or ()
    assembly_spans_list: list[AssemblySpan] = []
    for sp_idx, sp in enumerate(raw_spans):
        if not isinstance(sp, Mapping):
            continue
        sp_in = int(sp["source_in_ms"])
        sp_out = int(sp["source_out_ms"])
        if sp_out <= sp_in:
            continue
        span_placeholder = Sentence(
            words=(Word(w=".", start_ms=sp_in, end_ms=sp_out, conf=1.0),),
            complete=True,
        )
        assembly_spans_list.append(
            AssemblySpan(
                span_index=sp_idx,
                source_in_ms=sp_in,
                source_out_ms=sp_out,
                duration_ms=sp_out - sp_in,
                sentences=(span_placeholder,),
                role=str(sp.get("role") or "body"),
                video_head_freeze_ms=int(sp.get("video_head_freeze_ms", 0)),
                video_tail_freeze_ms=int(sp.get("video_tail_freeze_ms", 0)),
            )
        )
    assembly_spans: tuple[AssemblySpan, ...] | None = (
        tuple(assembly_spans_list) if assembly_spans_list else None
    )

    allowed_broll_dirs: list[Path] = []
    for key_dir in ("broll_dir", "broll_cache_dir"):
        raw_d = meta.get(key_dir)
        if isinstance(raw_d, str) and raw_d.strip():
            allowed_broll_dirs.append(Path(raw_d))
    if not allowed_broll_dirs:
        allowed_broll_dirs.append(DEFAULT_BROLL_CACHE_DIR)

    raw_broll_list = meta.get("b_roll") or ()
    updated_broll_items: list[BRollItem] = []
    updated_broll_meta: list[dict[str, Any]] = []
    swaps = dict(broll_swaps) if broll_swaps is not None else {}
    for idx_b, entry in enumerate(raw_broll_list):
        if not isinstance(entry, Mapping):
            continue
        if idx_b in swaps:
            target_asset = swaps[idx_b]
            if target_asset is None or not str(target_asset).strip():
                continue
            resolved_b_path = _resolve_verified_local_broll_asset(
                str(target_asset), allowed_broll_dirs
            )
        else:
            resolved_b_path = Path(str(entry.get("path", "")))
            if not resolved_b_path.is_file():
                raise _c().V8CompileError(
                    f"Missing B-roll asset for master export slot {idx_b}: {resolved_b_path}"
                )
            assert_asset_provenance(resolved_b_path)
        item = BRollItem(
            path=resolved_b_path,
            start_ms=int(entry.get("start_ms", 0)),
            duration_ms=int(entry.get("duration_ms", 2500)),
            position=str(entry.get("position") or "top_pip"),
            width=int(entry.get("width", 860)),
            ken_burns=bool(entry.get("ken_burns", True)),
            hard_cut_in=bool(entry.get("hard_cut_in", False)),
            hard_cut_out=bool(entry.get("hard_cut_out", False)),
            ken_burns_style=str(entry.get("ken_burns_style") or "zoom_in"),
        )
        updated_broll_items.append(item)
        updated_broll_meta.append(
            {
                "slot": len(updated_broll_meta),
                "path": str(item.path),
                "filename": item.path.name,
                "start_ms": item.start_ms,
                "duration_ms": item.duration_ms,
                "position": item.position,
                "width": item.width,
                "ken_burns": item.ken_burns,
                "ken_burns_style": item.ken_burns_style,
                "hard_cut_in": item.hard_cut_in,
                "hard_cut_out": item.hard_cut_out,
            }
        )

    eff_tier: RenderTier = "draft" if (width <= 640 and height <= 1136) else "master"
    style_preset_name = str(meta.get("style_preset") or "viral_gold")
    accent_hex = meta.get("brand_accent_hex")
    resolved_style = get_client_style_preset(
        style_preset_name,
        accent_hex_override=str(accent_hex) if isinstance(accent_hex, str) else None,
    )
    music_mood_raw = str(meta.get("music_mood") or "none")
    music_mood: Literal["none", "curious", "cinematic", "energetic"] = (
        music_mood_raw  # type: ignore[assignment]
        if music_mood_raw in ("none", "curious", "cinematic", "energetic")
        else "none"
    )
    raw_stem = meta.get("music_stem_path")
    raw_stem_dir = meta.get("music_stem_dir")
    render_cfg = _c().V8CompileConfig(
        director_backend="offline",
        sub_engine=sub_engine,
        fps=fps,
        width=width,
        height=height,
        encoder=encoder,
        deliverable=(eff_tier == "master"),
        enable_critique=False,
        enable_asd=bool(locked_crops),
        enable_grill=enable_grill,
        keep_clean_base=True,
        progress_bar=bool(meta.get("progress_bar", False)),
        show_hook_banner=bool(meta.get("show_hook_banner", False)),
        show_cards=eff_show_cards,
        style_preset=style_preset_name,
        brand_accent_hex=str(accent_hex) if isinstance(accent_hex, str) else None,
        music_mood=music_mood,
        music_stem_path=(
            Path(raw_stem) if isinstance(raw_stem, str) and Path(raw_stem).is_file() else None
        ),
        music_stem_dir=(
            Path(raw_stem_dir)
            if isinstance(raw_stem_dir, str) and Path(raw_stem_dir).is_dir()
            else None
        ),
        platform_profile=platform_profile,
        confidential=bool(meta.get("confidential", False)),
        ffmpeg=ffmpeg,
        fonts_dir=fonts_dir,
        render_tier=eff_tier,
        language=(
            raw_m_lang
            if isinstance((raw_m_lang := meta.get("language")), str)
            and raw_m_lang in ("ckb", "en", "ar", "auto")
            else "ckb"
        ),
        lut_path=(
            Path(raw_m_lut)
            if isinstance((raw_m_lut := meta.get("lut_path")), str) and Path(raw_m_lut).is_file()
            else None
        ),
    )

    # Restore silence tightening plan (for non-assembly clips) and banter split-screen windows.
    restored_silence_plan: SilencePlan | None = None
    raw_sil_meta = meta.get("silence_plan_meta")
    if assembly_spans is None and isinstance(raw_sil_meta, Mapping):
        raw_ret = raw_sil_meta.get("retained_intervals_ms") or ()
        raw_rem = raw_sil_meta.get("removed_intervals_ms") or ()
        ret_iv = tuple(
            (int(p[0]), int(p[1])) for p in raw_ret if isinstance(p, list) and len(p) == 2
        )
        rem_iv = tuple(
            (int(p[0]), int(p[1])) for p in raw_rem if isinstance(p, list) and len(p) == 2
        )
        tot_rem = int(raw_sil_meta.get("total_removed_ms", 0))
        if ret_iv and tot_rem > 0:
            restored_silence_plan = SilencePlan(
                clip_in_ms=clip_in_ms,
                clip_out_ms=clip_out_ms,
                threshold_ms=int(raw_sil_meta.get("threshold_ms", 450)),
                target_gap_ms=int(raw_sil_meta.get("target_gap_ms", 140)),
                retained_intervals_ms=ret_iv,
                removed_intervals_ms=rem_iv,
                total_removed_ms=tot_rem,
            )

    restored_split_windows: list[
        tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]]
    ] = []
    for sw in meta.get("split_screen_windows_full") or ():
        if (
            isinstance(sw, list)
            and len(sw) == 4
            and isinstance(sw[2], list)
            and len(sw[2]) == 4
            and isinstance(sw[3], list)
            and len(sw[3]) == 4
        ):
            restored_split_windows.append(
                (
                    int(sw[0]),
                    int(sw[1]),
                    (int(sw[2][0]), int(sw[2][1]), int(sw[2][2]), int(sw[2][3])),
                    (int(sw[3][0]), int(sw[3][1]), int(sw[3][2]), int(sw[3][3])),
                )
            )
    split_timings_master: list[tuple[int, int]] = (
        [(s, e) for s, e, _, _ in restored_split_windows]
        if restored_split_windows
        else [
            (int(p[0]), int(p[1]))
            for p in (meta.get("split_screen_windows_ms") or ())
            if isinstance(p, list) and len(p) == 2
        ]
    )
    protected_boxes_master: list[tuple[int, int, int, int]] = [
        (int(p[0]), int(p[1]), int(p[2]), int(p[3]))
        for p in (meta.get("protected_boxes_ms") or ())
        if isinstance(p, list) and len(p) == 4
    ]

    if subtitle_renderer is not None:
        active_sub: V8SubtitleRendererProtocol = subtitle_renderer
    else:
        raw_sp_name = meta.get("speaker_name_ckb")
        raw_sp_role = meta.get("speaker_role_ckb")
        speaker_bio = (
            (str(raw_sp_name), str(raw_sp_role) if raw_sp_role else None)
            if isinstance(raw_sp_name, str) and raw_sp_name
            else None
        )
        raw_ec_t = meta.get("end_card_title_ckb")
        end_card = (
            (
                str(raw_ec_t),
                str(meta.get("end_card_subtitle_ckb"))
                if meta.get("end_card_subtitle_ckb")
                else None,
                str(meta.get("end_card_handle")) if meta.get("end_card_handle") else None,
            )
            if isinstance(raw_ec_t, str) and raw_ec_t
            else None
        )
        default_sub = _c().DefaultV8SubtitleRenderer(
            fonts_dir=fonts_dir,
            fps=fps,
            width=1080,
            height=1920,
            ffmpeg=ffmpeg,
            style_preset=resolved_style,
            speaker_bio=speaker_bio,
            end_card=end_card,
            progress_bar=bool(meta.get("progress_bar", False)),
            show_hook_banner=bool(meta.get("show_hook_banner", False)),
            show_cards=eff_show_cards,
            platform_profile=platform_profile,
            crop_to_active_band=bool(meta.get("crop_skia_overlay_band", True)),
        )
        default_sub.protect_outro_faces(
            locked_crops, source_width, source_height, duration_ms, split_timings_master
        )
        default_sub.set_face_boxes(locked_crops, source_width, source_height)
        if protected_boxes_master:
            default_sub.set_protected_boxes(protected_boxes_master)
        if split_timings_master:
            default_sub.set_split_screen_windows(split_timings_master)
        default_sub.set_hook_y_top_px(
            _parse_finite_float_meta(meta, "hook_y_top_px", 140.0, words_json_path)
        )
        raw_hb = meta.get("hard_breaks_ms")
        hard_breaks_master: tuple[int, ...] = (
            tuple(
                int(x) for x in raw_hb if isinstance(x, int) and not isinstance(x, bool) and x > 0
            )
            if isinstance(raw_hb, list)
            else ()
        )
        if split_timings_master:
            hard_breaks_master = _c()._merge_split_hard_breaks(
                hard_breaks_master, split_timings_master, duration_ms
            )
        if hard_breaks_master:
            default_sub.set_hard_breaks_ms(hard_breaks_master)
        raw_sb_master = meta.get("soft_breaks_ms")
        soft_breaks_master: tuple[int, ...] = (
            tuple(
                int(x)
                for x in raw_sb_master
                if isinstance(x, int) and not isinstance(x, bool) and x > 0
            )
            if isinstance(raw_sb_master, list)
            else ()
        )
        if soft_breaks_master:
            default_sub.set_soft_breaks_ms(soft_breaks_master)
        raw_co = meta.get("cold_open_end_ms")
        if isinstance(raw_co, int) and not isinstance(raw_co, bool) and raw_co > 0:
            default_sub.set_cold_open_end_ms(raw_co)
        active_sub = default_sub

    if clip_renderer is not None:
        active_rnd: V8ClipRendererProtocol = clip_renderer
    else:
        active_rnd = _c().DefaultV8ClipRenderer(
            source_width=source_width,
            source_height=source_height,
            silence_plan=restored_silence_plan,
            assembly_spans=assembly_spans,
        )
    if isinstance(active_rnd, _c().DefaultV8ClipRenderer):
        active_rnd.set_visual_extras(
            b_roll=tuple(updated_broll_items),
            assembly_crossfade_ms=32 if assembly_spans else 0,
            split_screen_windows=tuple(restored_split_windows),
        )

    # Always recompile camera_filter & native_punch_ins at the target (width, height, fps) so
    # exporting a 480x854 draft to 1080p/4K never replays stale draft zoompan dimensions (D-425).
    cam_anchor_y = _parse_finite_float_meta(meta, "camera_anchor_y", 0.33, words_json_path)
    cam_shot_cuts_m = tuple(
        int(c)
        for c in (meta.get("camera_shot_cuts_ms") or ())
        if isinstance(c, int) and not isinstance(c, bool)
    )
    cam_forb_m: list[tuple[int, int]] = [
        (int(p[0]), int(p[1]))
        for p in (meta.get("camera_forbidden_windows_ms") or ())
        if isinstance(p, list) and len(p) == 2
    ]
    for bi in updated_broll_items:
        cam_forb_m.append(
            (max(0, bi.start_ms - 500), min(duration_ms, bi.start_ms + bi.duration_ms + 500))
        )
    cinema_grade_m = bool(meta.get("cinema_grade", True))
    can_native_punch_m = (
        isinstance(active_rnd, _c().DefaultV8ClipRenderer) and restored_silence_plan is None
    )
    if can_native_punch_m and isinstance(active_rnd, _c().DefaultV8ClipRenderer):
        punch_m = tuple(
            m for m in render_script.camera_moves if m.kind in ("punch_cut", "wide_release")
        )
        zoompan_m = tuple(
            m for m in render_script.camera_moves if m.kind not in ("punch_cut", "wide_release")
        )
        active_rnd.set_native_punch_ins(_c().extract_native_punch_ins(punch_m, duration_ms))
        cam_flt, push_jumps_m = _c().compile_restrained_camera_filter(
            duration_ms,
            zoompan_m,
            fps=fps,
            width=width,
            height=height,
            anchor_y=cam_anchor_y,
            cinema_grade=cinema_grade_m,
            shot_cuts_ms=cam_shot_cuts_m,
            jump_cuts_ms=(),
            forbidden_windows_ms=tuple(cam_forb_m),
            require_cut_aligned_exit=True,
            supersample=True,
            emit_release_jumps=False,
        )
        cam_jumps = tuple(
            sorted(
                {
                    *(
                        m.start_ms
                        for m in punch_m
                        if m.start_ms > 0 and m.scale_end > CAMERA_MIN_SCALE + 1e-4
                    ),
                    *push_jumps_m,
                }
            )
        )
    else:
        if isinstance(active_rnd, _c().DefaultV8ClipRenderer):
            active_rnd.set_native_punch_ins(())
        cam_flt, cam_jumps = _c().compile_restrained_camera_filter(
            duration_ms,
            render_script.camera_moves,
            fps=fps,
            width=width,
            height=height,
            anchor_y=cam_anchor_y,
            cinema_grade=cinema_grade_m,
            shot_cuts_ms=cam_shot_cuts_m,
            jump_cuts_ms=(),
            forbidden_windows_ms=tuple(cam_forb_m),
            require_cut_aligned_exit=True,
            supersample=True,
            emit_release_jumps=False,
        )
    cover_path = out_dir / f"{clip_id}.v8.cover.png"
    srt_path = out_dir / f"{clip_id}.v8.srt"
    social_zip_path = out_dir / f"{clip_id}.v8.social.zip"
    grill_passed: bool | None = None

    with tempfile.TemporaryDirectory(prefix=".mst_", dir=out_dir) as stage_str:
        stage_dir = Path(stage_str)
        staged_mp4 = stage_dir / f"{clip_id}.v8.mp4"
        sub_art = active_sub.render_subtitles(
            words=words,
            script=render_script,
            clip_duration_ms=duration_ms,
            out_dir=stage_dir,
            engine=sub_engine,
        )
        rendered_stage = active_rnd.render_clip_media(
            source_mp4=resolved_src,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            script=render_script,
            words=words,
            camera_filter=cam_flt,
            camera_jump_cuts_ms=cam_jumps,
            subtitles=sub_art,
            locked_crops=locked_crops,
            output_mp4=staged_mp4,
            config=render_cfg,
        )
        if enable_grill and clip_renderer is None:
            raw_seams = meta.get("seam_cuts_ms") or ()
            seams = tuple(
                int(t) for t in raw_seams if isinstance(t, int) and not isinstance(t, bool)
            )
            grill_rep = _c().grill_rendered_v8_video(
                rendered_stage,
                expected_duration_ms=duration_ms,
                max_silence_s=_parse_finite_float_meta(meta, "max_silence_s", 1.5, words_json_path),
                ffmpeg=ffmpeg,
                cut_times_ms=seams,
                shot_cuts_ms=cam_shot_cuts_m,
                locked_crops=locked_crops,
                source_height=source_height,
                subtitle_chunks=sub_art.chunks,
            )
            grill_passed = grill_rep.passed
            if not grill_rep.passed:
                raise _c().ReelQualityError(
                    f"Master export forensic grill failed for {clip_id}: "
                    + "; ".join(grill_rep.defects)
                )
        # Stage cover PNG, SRT, and social handoff zip BEFORE promoting live MP4/clean base so
        # any cover/SRT/zip failure leaves existing published deliverables untouched.
        staged_cover: Path | None = None
        if clip_renderer is None:
            staged_cover = stage_dir / "cover.png"
            extract_v8_cover_png(
                rendered_stage, staged_cover, at_seconds=cover_at_seconds, ffmpeg=ffmpeg
            )
        staged_srt: Path | None = None
        if srt_path.is_file() or sub_art.chunks:
            srt_chunks = sub_art.chunks
            if srt_chunks:
                srt_sents = chunks_to_srt_sentences(srt_chunks, words)
            else:
                srt_sents = (Sentence(words=words, complete=True),)
            staged_srt = stage_dir / "master.srt"
            write_text_atomic(
                staged_srt, build_srt(srt_sents, clip_in_ms=0, clip_duration_ms=duration_ms)
            )
        staged_social_zip: Path | None = None
        effective_cover_for_zip = (
            staged_cover
            if staged_cover is not None
            else (cover_path if cover_path.is_file() else None)
        )
        effective_srt_for_zip = (
            staged_srt if staged_srt is not None else (srt_path if srt_path.is_file() else None)
        )
        if (
            social_zip_path.is_file()
            and effective_cover_for_zip is not None
            and effective_srt_for_zip is not None
        ):
            master_lang = str(meta.get("language") or "ckb")
            post_txt, preserved_variants = _preserve_social_zip_variants(
                social_zip_path,
                default_post_text=(
                    f"{script.hook_title_ckb or clip_id}\n\n{default_social_hashtags(master_lang)}"
                ),
                variant_root=stage_dir / "v",
            )
            staged_social_zip = write_social_handoff(
                rendered_stage,
                effective_srt_for_zip,
                effective_cover_for_zip,
                post_txt,
                variants=preserved_variants,
            )

        staged_clean = stage_dir / f"{clip_id}.v8.clean.mp4"
        if staged_clean.is_file():
            replace_atomic(staged_clean, clean_base_path)
        replace_atomic(rendered_stage, mp4_path)
        if staged_cover is not None:
            replace_atomic(staged_cover, cover_path)
        if staged_srt is not None:
            replace_atomic(staged_srt, srt_path)
        if staged_social_zip is not None:
            replace_atomic(staged_social_zip, social_zip_path)

    write_text_atomic(script_path, script.to_json(indent=2) + "\n")
    meta["width"] = width
    meta["height"] = height
    meta["render_tier"] = eff_tier
    meta["camera_filter"] = cam_flt
    meta["camera_jump_cuts_ms"] = [int(t) for t in cam_jumps]
    meta["show_cards"] = eff_show_cards
    meta["disabled_card_indices"] = list(eff_disabled_cards)
    meta["b_roll"] = updated_broll_meta
    meta["hook_title_ckb"] = script.hook_title_ckb
    meta["revision_history"] = revision_history_entries
    meta["words"] = [
        {
            "idx": idx,
            "w": w.w,
            "start_ms": w.start_ms,
            "end_ms": w.end_ms,
            "conf": round(float(w.conf), 4),
            **({"speaker": prev_speakers[idx]} if idx in prev_speakers else {}),
        }
        for idx, w in enumerate(words)
    ]
    write_text_atomic(words_json_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    _refresh_editorial_sidecars(
        out_dir=out_dir,
        clip_id=clip_id,
        mp4_path=mp4_path,
        script_path=script_path,
        words_json_path=words_json_path,
        platform_profile=platform_profile,
        confidential=bool(meta.get("confidential", False)),
    )
    return ExportMasterResult(
        clip_id=clip_id,
        mp4_path=mp4_path,
        clean_base_path=clean_base_path,
        cover_png_path=cover_path,
        words_json_path=words_json_path,
        width=width,
        height=height,
        render_tier=eff_tier,
        wall_seconds=time.monotonic() - t0,
        grill_passed=grill_passed,
        broll_count=len(updated_broll_items),
    )
