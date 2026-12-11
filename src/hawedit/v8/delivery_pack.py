"""HawEdit V9 complete client delivery pack & HTML review gallery (D-389, D-390).

Produces the full agency/client deliverable bundle for every compiled V8 reel:
- ``<clip_id>.v8.srt`` — post-repair, post-trim Kurdish SRT (via ``hawedit.delivery.build_srt``)
- ``<clip_id>.v8.edl``      — CMX 3600 conform EDL (via ``hawedit.delivery.build_edl``)
- ``<clip_id>.v8.otio``     — OpenTimelineIO JSON for Premiere Pro / DaVinci Resolve
- ``<clip_id>.v8.cover.png`` — crisp 1080×1920 cover thumbnail at ``t = 0.6 s``
- ``<clip_id>.director.json`` & ``<clip_id>.grill.json`` (verified present & non-empty)
- Cleans up bulky temporary ``<clip_id>.v8.overlay.mov`` after verifying ``.v8.mp4`` passed grill
- ``client-review.html``    — self-contained, zero-CDN, RTL Kurdish dark-studio review gallery
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from hawedit.atomic_fs import replace_atomic, write_text_atomic
from hawedit.captions import find_ffmpeg
from hawedit.delivery import DeliveryError, build_edl, build_srt, parse_srt_times
from hawedit.ingest import probe_duration_ms
from hawedit.sentences import Sentence, UndeliverableOrder
from hawedit.timeline import _marker, _rational_time, _time_range, serialize_otio
from hawedit.v8.blind_review import write_blind_review
from hawedit.v8.compiler import LockedCropWindow, V8CompileResult, VideoGrillReport
from hawedit.v8.dubbing import dub_reel
from hawedit.v8.localization import translate_sidecar
from hawedit.v8.media_settings import media_setting
from hawedit.v8.tiktok_subs import (
    chunks_to_srt_sentences,
    overlay_band_metadata_path,
    pace_viral_captions,
)

__all__ = [
    "ClientDeliveryPack",
    "DeliveryPackError",
    "build_v8_otio_timeline",
    "extract_v8_cover_png",
    "verify_client_pack_complete",
    "write_client_delivery_pack",
    "write_client_review_html",
]


class DeliveryPackError(RuntimeError):
    """Raised on any strict fail-stop violation while building or verifying a client pack."""


@dataclass(frozen=True, slots=True)
class ClientDeliveryPack:
    """Immutable manifest of all client-ready deliverables for one compiled V8 reel."""

    clip_id: str
    mp4_path: Path
    srt_path: Path
    edl_path: Path
    otio_path: Path
    cover_png_path: Path
    director_json_path: Path
    grill_json_path: Path | None
    ass_path: Path | None = None
    overlay_cleaned: bool = False
    overlay_bytes_reclaimed: int = 0
    duration_ms: int = 0
    face_share: float = 0.0
    hook_title_ckb: str = ""
    grill_passed: bool | None = None
    grill_summary: str = ""
    double_cuts_count: int = 0
    trailing_cuts_count: int = 0
    long_silences_count: int = 0
    audio_flat_factor: float = 0.0
    loudness_lufs: float | None = None
    true_peak_dbtp: float | None = None
    social_zip_path: Path | None = None
    vmaf_score: float | None = None
    lra_lu: float | None = None
    max_seam_click_db: float | None = None
    crop_jitter_px_rms: float | None = None
    subtitle_p95_cps: float | None = None
    editorial_plan_path: Path | None = None
    camera_plan_path: Path | None = None
    platform_profile: str | None = None
    overlay_face_overlap_defects: tuple[str, ...] = ()
    speech_rescue: str | None = None
    lut_applied: str | None = None
    language: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "mp4_path": str(self.mp4_path),
            "srt_path": str(self.srt_path),
            "social_zip_path": str(self.social_zip_path) if self.social_zip_path else None,
            "edl_path": str(self.edl_path),
            "otio_path": str(self.otio_path),
            "cover_png_path": str(self.cover_png_path),
            "director_json_path": str(self.director_json_path),
            "grill_json_path": str(self.grill_json_path) if self.grill_json_path else None,
            "ass_path": str(self.ass_path) if self.ass_path else None,
            "editorial_plan_path": (
                str(self.editorial_plan_path) if self.editorial_plan_path else None
            ),
            "camera_plan_path": str(self.camera_plan_path) if self.camera_plan_path else None,
            "platform_profile": self.platform_profile,
            "overlay_cleaned": self.overlay_cleaned,
            "overlay_bytes_reclaimed": self.overlay_bytes_reclaimed,
            "duration_ms": self.duration_ms,
            "duration_s": round(self.duration_ms / 1000.0, 3),
            "face_share": round(self.face_share, 4),
            "hook_title_ckb": self.hook_title_ckb,
            "grill_passed": self.grill_passed,
            "grill_summary": self.grill_summary,
            "double_cuts_count": self.double_cuts_count,
            "trailing_cuts_count": self.trailing_cuts_count,
            "long_silences_count": self.long_silences_count,
            "audio_flat_factor": self.audio_flat_factor,
            "loudness_lufs": self.loudness_lufs,
            "true_peak_dbtp": self.true_peak_dbtp,
            "vmaf_score": self.vmaf_score,
            "lra_lu": self.lra_lu,
            "max_seam_click_db": self.max_seam_click_db,
            "crop_jitter_px_rms": self.crop_jitter_px_rms,
            "subtitle_p95_cps": self.subtitle_p95_cps,
            "overlay_face_overlap_defects": list(self.overlay_face_overlap_defects),
            "speech_rescue": self.speech_rescue,
            "lut_applied": self.lut_applied,
            "language": self.language,
        }


def _ms_to_frames(ms: int, fps: float) -> int:
    return round(ms * fps / 1000.0)


def _compute_face_share(crops: Sequence[LockedCropWindow], duration_ms: int) -> float:
    if not crops or duration_ms <= 0:
        return 0.0
    covered = sum(max(0, c.end_ms - c.start_ms) for c in crops if c.face_height_px > 0)
    return round(min(1.0, covered / float(duration_ms)), 4)


def _extract_overlay_overlap_defects(obj: Any) -> tuple[str, ...]:
    raw = getattr(obj, "overlay_face_overlap_defects", None)
    if not raw or isinstance(raw, str | bytes):
        return ()
    return tuple(str(item) for item in raw if str(item).strip())


def _extract_speech_rescue_label(obj: Any) -> str | None:
    raw = getattr(obj, "speech_rescue", None)
    if raw is None or raw is False:
        return None
    if isinstance(raw, str):
        val = raw.strip()
        return val or None
    if isinstance(raw, dict):
        act = raw.get("action_taken") or raw.get("mode_requested") or raw.get("mode")
        return str(act).strip() if act else None
    action_attr = getattr(raw, "action_taken", None)
    if action_attr is not None:
        return str(action_attr).strip() or None
    return str(raw).strip() or None


def _extract_lut_applied_label(obj: Any) -> str | None:
    raw = getattr(obj, "lut_applied", None)
    if raw is None or raw is False:
        return None
    if raw is True:
        return "applied"
    if isinstance(raw, Path):
        return raw.name or str(raw)
    val = str(raw).strip()
    return val or None


def _format_grill_summary(report: VideoGrillReport | None) -> str:
    if report is None:
        return "GRILL NOT RUN"
    overlap_defects = _extract_overlay_overlap_defects(report)
    rescue_label = _extract_speech_rescue_label(report)
    lut_label = _extract_lut_applied_label(report)
    extra_parts: list[str] = []
    if overlap_defects:
        extra_parts.append(f"overlay_face_overlaps={len(overlap_defects)}")
    if rescue_label:
        extra_parts.append(f"speech_rescue={rescue_label}")
    if lut_label:
        extra_parts.append(f"lut={lut_label}")
    extra_suffix = (", " + ", ".join(extra_parts)) if extra_parts else ""

    if report.passed:
        return (
            f"PASSED (0 double-cuts, 0 trailing, 0 silences, "
            f"flat={report.audio_flat_factor:.3f}, {report.duration_ms / 1000.0:.2f}s"
            f"{extra_suffix})"
        )
    all_defects = list(report.defects)
    for ov in overlap_defects:
        if ov not in all_defects:
            all_defects.append(ov)
    detail = "; ".join(all_defects) if all_defects else "unspecified defects"
    meta_parts = [
        p
        for p in (
            f"speech_rescue={rescue_label}" if rescue_label else "",
            f"lut={lut_label}" if lut_label else "",
        )
        if p
    ]
    meta_suffix = f" [{', '.join(meta_parts)}]" if meta_parts else ""
    return f"FAILED: {detail}{meta_suffix}"


def _build_speaker_spans(crops: Sequence[LockedCropWindow]) -> tuple[tuple[int, int, str], ...]:
    spans: list[tuple[int, int, str]] = []
    for c in crops:
        if c.active_track_id is None:
            continue
        label = f"speaker_{c.active_track_id}"
        if spans and spans[-1][2] == label and abs(c.start_ms - spans[-1][1]) <= 120:
            prev_s, _prev_e, _ = spans[-1]
            spans[-1] = (prev_s, max(spans[-1][1], c.end_ms), label)
        else:
            spans.append((c.start_ms, c.end_ms, label))
    return tuple(spans)


def build_v8_otio_timeline(
    result: V8CompileResult,
    *,
    source_mp4: Path,
    clip_in_ms: int,
    clip_out_ms: int,
    fps: float,
    media_id: str,
    hook_title_ckb: str,
    duration_ms: int,
    retained_intervals_ms: Sequence[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Build a schema-valid OpenTimelineIO ``Timeline.1`` dict for Premiere / Resolve."""
    if clip_in_ms < 0 or clip_out_ms <= clip_in_ms:
        raise DeliveryPackError(f"Invalid source span [{clip_in_ms}, {clip_out_ms}) for OTIO")
    if not math.isfinite(fps) or fps <= 0.0:
        raise DeliveryPackError(f"fps must be positive finite for OTIO, got {fps!r}")

    intervals: tuple[tuple[int, int], ...]
    if retained_intervals_ms is not None:
        if not retained_intervals_ms:
            raise DeliveryPackError("retained_intervals_ms cannot be empty")
        intervals = tuple(retained_intervals_ms)
    else:
        intervals = ((clip_in_ms, clip_out_ms),)

    media_ref = {
        "OTIO_SCHEMA": "ExternalReference.1",
        "name": source_mp4.name,
        "target_url": str(source_mp4),
    }

    raw_markers: list[tuple[int, int, str, str, dict[str, Any]]] = []
    hook_ms = min(3_000, max(1, duration_ms))
    raw_markers.append(
        (
            0,
            hook_ms,
            "Hook (0-3s)",
            "RED",
            {"type": "hook", "hook_title_ckb": hook_title_ckb, "duration_ms": hook_ms},
        )
    )
    for move in result.script.camera_moves:
        raw_markers.append(
            (
                move.start_ms,
                move.end_ms,
                f"Camera: {move.kind} ({move.scale_start:.2f}x->{move.scale_end:.2f}x)",
                "YELLOW",
                {
                    "type": "camera_move",
                    "kind": move.kind,
                    "scale_start": move.scale_start,
                    "scale_end": move.scale_end,
                    "reason": move.reason,
                },
            )
        )
    from hawedit.v8._card_wire import format_card_for_post

    for vi in result.script.visual_interrupts:
        raw_markers.append(
            (
                vi.start_ms,
                vi.end_ms,
                f"Callout ({vi.position}): {format_card_for_post(vi.text_ckb)}",
                "BLUE",
                {"type": "visual_interrupt", "position": vi.position, "text": vi.text_ckb},
            )
        )
    for sp_start, sp_end, sp_label in _build_speaker_spans(result.locked_crops):
        raw_markers.append(
            (
                sp_start,
                sp_end,
                f"Speaker: {sp_label}",
                "CYAN",
                {"type": "speaker_turn", "speaker": sp_label},
            )
        )

    span_windows: list[tuple[int, int, int]] = []
    out_cursor_ms = 0
    for seg_in, seg_out in intervals:
        if seg_in < 0 or seg_out <= seg_in:
            raise DeliveryPackError(f"Invalid OTIO segment [{seg_in}, {seg_out})")
        seg_dur = seg_out - seg_in
        span_windows.append((out_cursor_ms, out_cursor_ms + seg_dur, seg_dur))
        out_cursor_ms += seg_dur

    per_item_markers: list[list[dict[str, Any]]] = [[] for _ in intervals]
    for m_start_ms, m_end_ms, name, color, meta in raw_markers:
        clamped_end = max(m_start_ms + 1, m_end_ms)
        target_idx = len(span_windows) - 1
        for span_idx, (_out_s, out_e, _seg_dur) in enumerate(span_windows):
            if m_start_ms < out_e:
                target_idx = span_idx
                break
        out_s, _out_e, seg_dur = span_windows[target_idx]
        rel_start_ms = max(0, min(seg_dur - 1, m_start_ms - out_s))
        rel_dur_ms = max(1, min(seg_dur - rel_start_ms, clamped_end - max(out_s, m_start_ms)))
        span_in_frame = _ms_to_frames(intervals[target_idx][0], fps)
        per_item_markers[target_idx].append(
            _marker(
                name=name,
                color=color,
                start_frame=span_in_frame + _ms_to_frames(rel_start_ms, fps),
                duration_frames=max(1, _ms_to_frames(rel_dur_ms, fps)),
                rate=fps,
                metadata=meta,
            )
        )

    video_items: list[dict[str, Any]] = []
    audio_items: list[dict[str, Any]] = []
    for idx, (seg_in, seg_out) in enumerate(intervals, start=1):
        in_frame = _ms_to_frames(seg_in, fps)
        dur_frames = max(1, _ms_to_frames(seg_out - seg_in, fps))
        video_items.append(
            {
                "OTIO_SCHEMA": "Clip.1",
                "name": f"{result.clip_id}_v{idx}",
                "source_range": _time_range(in_frame, dur_frames, fps),
                "media_reference": media_ref,
                "markers": per_item_markers[idx - 1],
            }
        )
        audio_items.append(
            {
                "OTIO_SCHEMA": "Clip.1",
                "name": f"{result.clip_id}_a{idx}",
                "source_range": _time_range(in_frame, dur_frames, fps),
                "media_reference": media_ref,
                "markers": [],
            }
        )

    return {
        "OTIO_SCHEMA": "Timeline.1",
        "name": f"HawEdit_V8_{result.clip_id}",
        "global_start_time": _rational_time(0, fps),
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "children": [
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": "V1 - Source Video",
                    "kind": "Video",
                    "children": video_items,
                },
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": "A1 - Kurdish Dialogue",
                    "kind": "Audio",
                    "children": audio_items,
                },
            ],
        },
        "metadata": {
            "hawedit": {
                "generator": "hawedit.v8.delivery_pack",
                "version": "9.0",
                "clip_id": result.clip_id,
                "media_id": media_id,
                "in_ms": clip_in_ms,
                "out_ms": clip_out_ms,
                "duration_ms": duration_ms,
                "fps": fps,
                "hook_title_ckb": hook_title_ckb,
                "director_backend": result.director_backend,
                "sub_engine": result.sub_engine,
                "grill_passed": result.grill_report.passed if result.grill_report else None,
            }
        },
    }


def extract_v8_cover_png(
    mp4_path: Path,
    output_png_path: Path,
    *,
    at_seconds: float | None = None,
    ffmpeg: Path | None = None,
) -> Path:
    """Extract a crisp 1080×1920 PNG cover thumbnail from a rendered V8 MP4.

    When ``at_seconds`` is ``None`` (D-417), selects the highest-scoring face/open-eye/sharpness
    frame in the opening hook window ``[200 ms, min(duration_ms, 3500 ms)]`` via ``cover.py``
    instead of grabbing a blind fixed timestamp. Pass an explicit ``at_seconds`` for manual picks.
    """
    if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
        raise DeliveryPackError(f"Cannot extract cover from missing or empty MP4: {mp4_path}")
    if at_seconds is not None and (not math.isfinite(at_seconds) or at_seconds < 0.0):
        raise DeliveryPackError(f"at_seconds must be non-negative finite, got {at_seconds!r}")

    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise DeliveryPackError("No ffmpeg binary available for cover PNG extraction")

    try:
        duration_ms = probe_duration_ms(mp4_path, binary)
    except Exception as exc:
        raise DeliveryPackError(f"Failed to probe MP4 duration for cover: {exc}") from exc

    if at_seconds is None:
        from hawedit.cover import CoverSelectionError, sample_cover_candidates

        # D-418: Prefer the peak solid-opacity hook banner window [350 ms, 1850 ms] first so the
        # auto thumbnail never captures a fading-out hook card; widen to [200 ms, 3500 ms] if no
        # open-eye face is present inside the peak window.
        peak_in = min(350, max(0, duration_ms // 10))
        peak_out = min(duration_ms, 1_850) if duration_ms > peak_in else duration_ms
        wide_in = min(200, max(0, duration_ms // 10))
        wide_out = min(duration_ms, 3_500) if duration_ms > wide_in else duration_ms
        try:
            candidates = sample_cover_candidates(
                mp4_path,
                in_ms=peak_in,
                out_ms=max(peak_in + 100, peak_out),
                max_candidates=1,
                sample_interval_ms=250,
            )
            if (not candidates or candidates[0].eyes_count < 1) and wide_out > peak_out:
                wide_cands = sample_cover_candidates(
                    mp4_path,
                    in_ms=wide_in,
                    out_ms=max(wide_in + 100, wide_out),
                    max_candidates=1,
                    sample_interval_ms=300,
                )
                if wide_cands and (not candidates or wide_cands[0].score > candidates[0].score):
                    candidates = wide_cands
        except (CoverSelectionError, OSError) as exc:
            raise DeliveryPackError(f"Smart cover selection failed for {mp4_path}: {exc}") from exc
        if not candidates:
            raise DeliveryPackError(f"Smart cover selection found zero readable frames: {mp4_path}")
        seek_s = candidates[0].time_ms / 1000.0
    else:
        seek_s = at_seconds
        if duration_ms <= int(round((at_seconds + 0.05) * 1000.0)):
            seek_s = max(0.0, (duration_ms / 1000.0) * 0.25)

    output_png_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=output_png_path.parent, prefix=".cov_", suffix=".png", delete=False
    ) as tmp_fh:
        staged_png = Path(tmp_fh.name)
    try:
        proc = subprocess.run(
            [
                str(binary),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{seek_s:.3f}",
                "-i",
                str(mp4_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=1080:1920:force_original_aspect_ratio=decrease,"
                "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black",
                "-c:v",
                "png",
                "-y",
                str(staged_png),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30.0,
        )
        if proc.returncode != 0 or not staged_png.is_file() or staged_png.stat().st_size == 0:
            err = proc.stderr.strip()[:400]
            raise DeliveryPackError(f"FFmpeg cover PNG extraction failed for {mp4_path}: {err}")
        replace_atomic(staged_png, output_png_path)
    finally:
        staged_png.unlink(missing_ok=True)
    return output_png_path


def _sentences_for_v8_srt(
    result: V8CompileResult,
    explicit_sentences: Sequence[Sentence] | None,
    duration_ms: int,
    *,
    cold_open_end_ms: int | None = None,
) -> tuple[Sentence, ...]:
    if explicit_sentences is not None:
        return tuple(explicit_sentences)
    if not result.repaired_words:
        raise DeliveryPackError(f"Clip {result.clip_id} has zero repaired words for SRT")
    past_end_word = next((w for w in result.repaired_words if w.start_ms >= duration_ms), None)
    if past_end_word is not None:
        raise DeliveryPackError(
            f"Failed to build SRT for {result.clip_id}: word starting at "
            f"{past_end_word.start_ms} ms runs past the end of the clip ({duration_ms} ms)."
        )
    if result.subtitles.chunks:
        return chunks_to_srt_sentences(result.subtitles.chunks, result.repaired_words)
    power_indices = frozenset(
        beat.power_word_index
        for beat in result.script.caption_beats
        if beat.power_word_index is not None
    )
    hard_breaks = (
        (cold_open_end_ms,) if (cold_open_end_ms is not None and cold_open_end_ms > 0) else ()
    )
    chunks = pace_viral_captions(
        result.repaired_words,
        duration_ms=duration_ms,
        power_word_indices=power_indices,
        hard_breaks_ms=hard_breaks,
    )
    return chunks_to_srt_sentences(chunks, result.repaired_words)


def write_social_handoff(
    mp4: Path,
    srt: Path,
    cover: Path,
    post_text: str,
    *,
    variants: Sequence[tuple[Path, str]] = (),
) -> Path:
    """Bundle the finished reel and posting assets using portable names."""
    target = mp4.with_suffix(".social.zip")
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".zip", delete=False) as temp:
        staged = Path(temp.name)
    try:
        with zipfile.ZipFile(staged, "w") as archive:
            archive.write(mp4, "reel.mp4")
            archive.write(srt, "captions.ckb.srt")
            archive.write(cover, "cover.png")
            for path, name in variants:
                archive.write(path, name)
            archive.writestr("post.txt", post_text.strip() + "\n")
        replace_atomic(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    return target


def write_client_delivery_pack(
    result: V8CompileResult,
    *,
    source_mp4: Path,
    clip_in_ms: int,
    clip_out_ms: int,
    fps: float | None = None,
    media_id: str | None = None,
    hook_title_ckb: str | None = None,
    cold_open_end_ms: int | None = None,
    post_cta: Sequence[str | None] = (),
    subtitle_languages: Sequence[str] = (),
    dub_languages: Sequence[str] = (),
    translation_model: str | None = None,
    translation_backend: Literal["local-omni", "gemini"] = "local-omni",
    sentences: Sequence[Sentence] | None = None,
    retained_intervals_ms: Sequence[tuple[int, int]] | None = None,
    cover_at_seconds: float | None = None,
    keep_overlay: bool = False,
    ffmpeg: Path | None = None,
    cover_extractor: Callable[[Path, Path, float], Path] | None = None,
    face_share: float | None = None,
    loudness_lufs: float | None = None,
    true_peak_dbtp: float | None = None,
    platform_profile: str | None = None,
) -> ClientDeliveryPack:
    """Emit the complete client delivery bundle for one compiled V8 reel (D-389).

    Writes ``.v8.srt``, ``.v8.edl``, ``.v8.otio``, and ``.v8.cover.png``, cleans up bulky
    temporary ``.v8.overlay.mov`` after verifying ``.v8.mp4`` exists and passed grill
    (unless ``keep_overlay=True``), and returns a ``ClientDeliveryPack``.
    """
    resolved_fps = result.effective_fps if fps is None else fps
    if not result.output_mp4.is_file() or result.output_mp4.stat().st_size == 0:
        raise DeliveryPackError(f"Rendered MP4 missing or empty: {result.output_mp4}")
    if not result.script_path.is_file() or result.script_path.stat().st_size == 0:
        raise DeliveryPackError(f"Director JSON missing or empty: {result.script_path}")
    if clip_in_ms < 0 or clip_out_ms <= clip_in_ms:
        raise DeliveryPackError(f"Invalid clip span [{clip_in_ms}, {clip_out_ms})")
    if not math.isfinite(resolved_fps) or resolved_fps <= 0.0:
        raise DeliveryPackError(f"fps must be positive finite, got {resolved_fps!r}")

    out_dir = result.output_mp4.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    resolved_media_id = media_id or source_mp4.stem
    resolved_hook = (
        hook_title_ckb if hook_title_ckb is not None else result.script.hook_title_ckb
    ).strip()

    words_end_ms = max((w.end_ms for w in result.repaired_words), default=0)
    if result.grill_report is not None and result.grill_report.duration_ms > 0:
        duration_ms = result.grill_report.duration_ms
    elif words_end_ms > 0:
        duration_ms = words_end_ms
    else:
        duration_ms = clip_out_ms - clip_in_ms

    # a) .v8.srt — post-repair, post-trim Kurdish SRT via hawedit.delivery.build_srt
    resolved_cold_open_end_ms = (
        cold_open_end_ms if cold_open_end_ms is not None else result.cold_open_end_ms
    )
    srt_sentences = _sentences_for_v8_srt(
        result,
        sentences,
        duration_ms,
        cold_open_end_ms=resolved_cold_open_end_ms,
    )
    try:
        srt_text = build_srt(srt_sentences, clip_in_ms=0, clip_duration_ms=duration_ms)
    except (DeliveryError, UndeliverableOrder) as exc:
        raise DeliveryPackError(f"Failed to build SRT for {result.clip_id}: {exc}") from exc
    srt_path = out_dir / f"{result.clip_id}.v8.srt"
    write_text_atomic(srt_path, srt_text)

    # b) .v8.edl (CMX 3600) AND .v8.otio (OpenTimelineIO JSON)
    effective_intervals = (
        retained_intervals_ms if retained_intervals_ms is not None else result.retained_intervals_ms
    )
    try:
        edl_text = build_edl(
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            fps=resolved_fps,
            title=f"HawEdit {result.clip_id}",
            retained_intervals=effective_intervals,
        )
    except DeliveryError as exc:
        raise DeliveryPackError(f"Failed to build EDL for {result.clip_id}: {exc}") from exc
    edl_path = out_dir / f"{result.clip_id}.v8.edl"
    write_text_atomic(edl_path, edl_text)

    otio_path = out_dir / f"{result.clip_id}.v8.otio"
    existing_vnext_otio = getattr(result, "otio_path", None)
    if (
        isinstance(existing_vnext_otio, Path)
        and existing_vnext_otio.is_file()
        and existing_vnext_otio.stat().st_size > 0
    ):
        if existing_vnext_otio.resolve() != otio_path.resolve():
            write_text_atomic(otio_path, existing_vnext_otio.read_text(encoding="utf-8"))
    else:
        otio_doc = build_v8_otio_timeline(
            result,
            source_mp4=source_mp4,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            fps=resolved_fps,
            media_id=resolved_media_id,
            hook_title_ckb=resolved_hook,
            duration_ms=duration_ms,
            retained_intervals_ms=effective_intervals,
        )
        write_text_atomic(otio_path, serialize_otio(otio_doc))

    # c) .v8.cover.png (D-417: smart hook-window face/sharpness picker when cover_at_seconds=None)
    cover_png_path = out_dir / f"{result.clip_id}.v8.cover.png"
    if cover_extractor is not None:
        extracted = cover_extractor(
            result.output_mp4,
            cover_png_path,
            0.6 if cover_at_seconds is None else cover_at_seconds,
        )
        if not extracted.is_file() or extracted.stat().st_size == 0:
            raise DeliveryPackError(f"Cover extractor produced missing/empty file: {extracted}")
        cover_png_path = extracted
    else:
        extract_v8_cover_png(
            result.output_mp4,
            cover_png_path,
            at_seconds=cover_at_seconds,
            ffmpeg=ffmpeg,
        )

    # Resolve grill JSON path (written by compile_v8_clip alongside output_mp4 when grill ran)
    candidate_grill = out_dir / f"{result.clip_id}.grill.json"
    grill_json_path: Path | None = None
    if result.grill_report is not None:
        if not candidate_grill.is_file() or candidate_grill.stat().st_size == 0:
            write_text_atomic(
                candidate_grill,
                json.dumps(result.grill_report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            )
        grill_json_path = candidate_grill
    elif candidate_grill.is_file() and candidate_grill.stat().st_size > 0:
        grill_json_path = candidate_grill

    # d) Clean up bulky temporary .v8.overlay.mov ONLY after verifying .v8.mp4 exists & passed grill
    overlay_cleaned = False
    overlay_bytes_reclaimed = 0
    overlay_path = result.subtitles.overlay_path
    grill_passed = result.grill_report.passed if result.grill_report is not None else None
    if (
        not keep_overlay
        and overlay_path is not None
        and overlay_path.is_file()
        and result.output_mp4.is_file()
        and result.output_mp4.stat().st_size > 0
        and grill_passed is True
    ):
        overlay_bytes_reclaimed = overlay_path.stat().st_size
        overlay_path.unlink()
        overlay_band_metadata_path(overlay_path).unlink(missing_ok=True)
        overlay_cleaned = True

    resolved_face_share = (
        round(max(0.0, min(1.0, float(face_share))), 4)
        if face_share is not None
        else _compute_face_share(result.locked_crops, duration_ms)
    )
    ass_path = (
        result.subtitles.ass_path
        if result.subtitles.ass_path is not None and result.subtitles.ass_path.is_file()
        else None
    )
    grill = result.grill_report
    measured_lufs = (
        loudness_lufs
        if loudness_lufs is not None
        else (getattr(grill, "loudness_lufs", None) if grill is not None else None)
    )
    measured_tp = (
        true_peak_dbtp
        if true_peak_dbtp is not None
        else (getattr(grill, "audio_true_peak_dbtp", None) if grill is not None else None)
    )
    measured_lra = getattr(grill, "lra_lu", None) if grill is not None else None
    if measured_lufs is None and cover_extractor is None and duration_ms > 0:
        from hawedit.render import RenderError, measure_audio_loudness

        try:
            stats = measure_audio_loudness(
                result.output_mp4,
                0,
                duration_ms,
                binary=ffmpeg,
                speech_chain=False,
            )
            if math.isfinite(stats.input_i):
                measured_lufs = round(stats.input_i, 2)
            if math.isfinite(stats.input_tp):
                measured_tp = round(stats.input_tp, 2)
            if measured_lra is None and math.isfinite(stats.input_lra):
                measured_lra = round(stats.input_lra, 2)
        except (RenderError, OSError) as exc:
            raise DeliveryPackError(
                f"Loudness/true-peak verification failed for {result.clip_id}: {exc}"
            ) from exc

    cand_ed_plan = getattr(result, "editorial_plan_path", None)
    if not (isinstance(cand_ed_plan, Path) and cand_ed_plan.is_file()):
        fallback_ed_plan = out_dir / f"{result.clip_id}.editorial_plan.json"
        cand_ed_plan = fallback_ed_plan if fallback_ed_plan.is_file() else None
    editorial_plan_path: Path | None = (
        cand_ed_plan if isinstance(cand_ed_plan, Path) and cand_ed_plan.is_file() else None
    )

    cand_cam_plan = getattr(result, "camera_plan_path", None)
    if not (isinstance(cand_cam_plan, Path) and cand_cam_plan.is_file()):
        fallback_cam_plan = out_dir / f"{result.clip_id}.camera_plan.json"
        cand_cam_plan = fallback_cam_plan if fallback_cam_plan.is_file() else None
    camera_plan_path: Path | None = (
        cand_cam_plan if isinstance(cand_cam_plan, Path) and cand_cam_plan.is_file() else None
    )

    resolved_platform_profile: str | None = platform_profile
    resolved_language: str | None = None
    words_sidecar = out_dir / f"{result.clip_id}.words.json"
    if words_sidecar.is_file():
        try:
            w_meta = json.loads(words_sidecar.read_text(encoding="utf-8"))
            if isinstance(w_meta, dict):
                if resolved_platform_profile is None and isinstance(
                    w_meta.get("platform_profile"), str
                ):
                    resolved_platform_profile = str(w_meta["platform_profile"])
                raw_lang = w_meta.get("language")
                if isinstance(raw_lang, str) and raw_lang.strip():
                    resolved_language = raw_lang.strip().lower()
        except (OSError, ValueError):
            pass

    overlap_defects = _extract_overlay_overlap_defects(grill) if grill is not None else ()
    speech_rescue_label = (
        _extract_speech_rescue_label(grill) if grill is not None else None
    ) or _extract_speech_rescue_label(result)
    lut_applied_label = (
        _extract_lut_applied_label(grill) if grill is not None else None
    ) or _extract_lut_applied_label(result)

    pack = ClientDeliveryPack(
        clip_id=result.clip_id,
        mp4_path=result.output_mp4,
        srt_path=srt_path,
        edl_path=edl_path,
        otio_path=otio_path,
        cover_png_path=cover_png_path,
        director_json_path=result.script_path,
        grill_json_path=grill_json_path,
        ass_path=ass_path,
        overlay_cleaned=overlay_cleaned,
        overlay_bytes_reclaimed=overlay_bytes_reclaimed,
        duration_ms=duration_ms,
        face_share=resolved_face_share,
        hook_title_ckb=resolved_hook,
        grill_passed=grill_passed,
        grill_summary=_format_grill_summary(grill),
        double_cuts_count=len(grill.double_cuts) if grill is not None else 0,
        trailing_cuts_count=len(grill.trailing_cuts) if grill is not None else 0,
        long_silences_count=len(grill.long_silences) if grill is not None else 0,
        audio_flat_factor=grill.audio_flat_factor if grill is not None else 0.0,
        loudness_lufs=measured_lufs,
        true_peak_dbtp=measured_tp,
        vmaf_score=grill.vmaf_score if grill is not None else None,
        lra_lu=measured_lra,
        max_seam_click_db=grill.max_seam_click_db if grill is not None else None,
        crop_jitter_px_rms=grill.crop_jitter_px_rms if grill is not None else None,
        subtitle_p95_cps=grill.subtitle_p95_cps if grill is not None else None,
        editorial_plan_path=editorial_plan_path,
        camera_plan_path=camera_plan_path,
        platform_profile=resolved_platform_profile,
        overlay_face_overlap_defects=overlap_defects,
        speech_rescue=speech_rescue_label,
        lut_applied=lut_applied_label,
        language=resolved_language,
    )
    verify_client_pack_complete(pack)
    post_parts: list[str] = []
    if resolved_hook.strip():
        post_parts.append(resolved_hook.strip())
    from hawedit.v8._card_wire import format_card_for_post

    highlights: list[str] = []
    for vi in result.script.visual_interrupts:
        raw_t = format_card_for_post(vi.text_ckb)
        if raw_t and raw_t != resolved_hook.strip() and raw_t not in highlights:
            highlights.append(raw_t)
            if len(highlights) >= 2:
                break
    if highlights:
        post_parts.append("\n".join(f"• {h}" for h in highlights))
    for part in post_cta:
        if part and part.strip():
            post_parts.append(part.strip())
    post_parts.append("#کوردی #پۆدکاست #ڕیلز")
    copy = "\n\n".join(post_parts)
    variants = []
    for lang in dict.fromkeys((*subtitle_languages, *dub_languages)):
        try:
            subtitle = (
                translate_sidecar(
                    srt_path,
                    lang,
                    translation_model or media_setting("translation_model"),
                    backend=translation_backend,
                )
                if translation_backend != "local-omni"
                else translate_sidecar(
                    srt_path, lang, translation_model or media_setting("translation_model")
                )
            )
            variants.append((subtitle, f"captions.{lang}.draft.srt"))
            if lang in dub_languages:
                voice_python = media_setting("voice_python")
                weights = media_setting("voice_weights")
                if not voice_python or not weights:
                    raise DeliveryPackError(
                        "Set HAWEDIT_VOICE_PYTHON and HAWEDIT_VOICE_WEIGHTS for dubbing"
                    )
                dubbed = dub_reel(
                    pack.mp4_path, subtitle, lang, worker=Path(voice_python), weights=Path(weights)
                )
                variants.append((dubbed, f"reel.{lang}.dub.mp4"))
        except DeliveryPackError:
            raise
        except Exception as exc:
            raise DeliveryPackError(
                f"Failed to build {lang} localized variant for {result.clip_id}: {exc}"
            ) from exc
    social = write_social_handoff(
        pack.mp4_path, pack.srt_path, pack.cover_png_path, copy, variants=variants
    )
    return replace(pack, social_zip_path=social)


def verify_client_pack_complete(pack: ClientDeliveryPack) -> None:
    """Assert every deliverable file in ``pack`` exists, is non-empty, and parses cleanly."""
    required: list[tuple[str, Path]] = [
        ("mp4_path", pack.mp4_path),
        ("srt_path", pack.srt_path),
        ("edl_path", pack.edl_path),
        ("otio_path", pack.otio_path),
        ("cover_png_path", pack.cover_png_path),
        ("director_json_path", pack.director_json_path),
    ]
    if pack.grill_json_path is not None:
        required.append(("grill_json_path", pack.grill_json_path))
    if pack.editorial_plan_path is not None:
        required.append(("editorial_plan_path", pack.editorial_plan_path))
    if pack.camera_plan_path is not None:
        required.append(("camera_plan_path", pack.camera_plan_path))
    if pack.social_zip_path is not None:
        required.append(("social_zip_path", pack.social_zip_path))

    defects: list[str] = []
    for label, path in required:
        if not path.is_file():
            defects.append(f"{label} missing: {path}")
        elif path.stat().st_size == 0:
            defects.append(f"{label} is empty (0 bytes): {path}")

    if not defects:
        try:
            cues = parse_srt_times(pack.srt_path.read_text(encoding="utf-8"))
            if not cues:
                defects.append(f"srt_path contains zero cues: {pack.srt_path}")
        except (OSError, DeliveryError) as exc:
            defects.append(f"srt_path invalid: {exc}")

        try:
            otio = json.loads(pack.otio_path.read_text(encoding="utf-8"))
            if not isinstance(otio, dict) or otio.get("OTIO_SCHEMA") != "Timeline.1":
                defects.append(f"otio_path is not a valid Timeline.1 JSON: {pack.otio_path}")
        except (OSError, json.JSONDecodeError) as exc:
            defects.append(f"otio_path invalid JSON: {exc}")

        try:
            director_doc = json.loads(pack.director_json_path.read_text(encoding="utf-8"))
            if not isinstance(director_doc, dict) or "clip_id" not in director_doc:
                defects.append(f"director_json_path invalid object: {pack.director_json_path}")
        except (OSError, json.JSONDecodeError) as exc:
            defects.append(f"director_json_path invalid JSON: {exc}")

        if pack.grill_json_path is not None:
            try:
                grill_doc = json.loads(pack.grill_json_path.read_text(encoding="utf-8"))
                if not isinstance(grill_doc, dict) or "passed" not in grill_doc:
                    defects.append(f"grill_json_path invalid object: {pack.grill_json_path}")
            except (OSError, json.JSONDecodeError) as exc:
                defects.append(f"grill_json_path invalid JSON: {exc}")

        if pack.editorial_plan_path is not None:
            try:
                ed_doc = json.loads(pack.editorial_plan_path.read_text(encoding="utf-8"))
                if not isinstance(ed_doc, dict) or "plan_version" not in ed_doc:
                    defects.append(
                        f"editorial_plan_path invalid object: {pack.editorial_plan_path}"
                    )
            except (OSError, json.JSONDecodeError) as exc:
                defects.append(f"editorial_plan_path invalid JSON: {exc}")

        if pack.camera_plan_path is not None:
            try:
                cam_doc = json.loads(pack.camera_plan_path.read_text(encoding="utf-8"))
                if not isinstance(cam_doc, dict) or "shots" not in cam_doc:
                    defects.append(f"camera_plan_path invalid object: {pack.camera_plan_path}")
            except (OSError, json.JSONDecodeError) as exc:
                defects.append(f"camera_plan_path invalid JSON: {exc}")

        if pack.social_zip_path is not None:
            try:
                with zipfile.ZipFile(pack.social_zip_path) as archive:
                    names = set(archive.namelist())
                    missing_members = {
                        "reel.mp4",
                        "captions.ckb.srt",
                        "cover.png",
                        "post.txt",
                    } - names
                    if missing_members:
                        defects.append(
                            f"social_zip_path missing members {sorted(missing_members)}: "
                            f"{pack.social_zip_path}"
                        )
            except (OSError, zipfile.BadZipFile) as exc:
                defects.append(f"social_zip_path invalid ZIP: {exc}")

    if defects:
        raise DeliveryPackError(
            f"Client delivery pack incomplete for {pack.clip_id}: " + "; ".join(defects)
        )


def _rel_href(base_dir: Path, target: Path) -> str:
    try:
        rel = os.path.relpath(str(target), str(base_dir)).replace("\\", "/")
    except ValueError:
        return html.escape(target.resolve().as_uri(), quote=True)
    # Exclude ':' from safe so relative names like 'javascript:...' cannot act as URL schemes.
    encoded = quote(rel, safe="/@-._~")
    if encoded.startswith("//"):
        encoded = "./" + encoded.lstrip("/")
    return encoded


_RTL_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LATIN_SCRIPT_RE = re.compile(r"[A-Za-z]")
_RTL_LANG_CODES = frozenset({"ckb", "ku", "ar", "fa", "he", "ur"})


def _resolve_clip_lang_and_dir(
    pack: ClientDeliveryPack,
    *,
    episode_language: str | None = None,
    words_doc: dict[str, Any] | None = None,
    director_doc: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve ``(html_lang, html_dir)`` for a clip card in ``client-review.html``."""
    for raw_cand in (
        pack.language,
        words_doc.get("language") if isinstance(words_doc, dict) else None,
        director_doc.get("language") if isinstance(director_doc, dict) else None,
        episode_language,
    ):
        if isinstance(raw_cand, str) and raw_cand.strip():
            code = raw_cand.strip().lower()
            if code != "auto":
                primary = code.split("-")[0]
                return code, ("rtl" if primary in _RTL_LANG_CODES else "ltr")

    samples: list[str] = []
    if pack.hook_title_ckb.strip():
        samples.append(pack.hook_title_ckb)
    if isinstance(words_doc, dict) and isinstance(words_doc.get("words"), list):
        for entry in words_doc["words"][:32]:
            if isinstance(entry, dict) and isinstance(entry.get("w"), str):
                samples.append(entry["w"])
    if isinstance(director_doc, dict):
        hook_val = director_doc.get("hook_title_ckb")
        if isinstance(hook_val, str) and hook_val.strip():
            samples.append(hook_val)
    if any(_RTL_SCRIPT_RE.search(s) is not None for s in samples):
        return "ckb", "rtl"
    if any(_LATIN_SCRIPT_RE.search(s) is not None for s in samples):
        return "en", "ltr"
    return "ckb", "rtl"


def write_client_review_html(
    packs: Sequence[ClientDeliveryPack],
    output_html_path: Path,
    *,
    episode_title: str = "HawEdit V9 Client Review",
    source_name: str = "",
    director_backend: str = "",
    total_wall_s: float | None = None,
    style_preset: str = "viral_gold",
    language: str | None = None,
) -> Path:
    """Write a self-contained, zero-CDN, RTL Kurdish dark-studio HTML review gallery (D-390)."""
    if not packs:
        raise DeliveryPackError("Cannot write client-review.html with zero delivery packs")

    output_html_path.parent.mkdir(parents=True, exist_ok=True)
    base_dir = output_html_path.parent

    passed_count = sum(1 for p in packs if p.grill_passed is True)
    failed_count = sum(1 for p in packs if p.grill_passed is False)
    total_count = len(packs)
    reclaimed_mb = sum(p.overlay_bytes_reclaimed for p in packs) / (1024.0 * 1024.0)

    cards_html: list[str] = []
    for idx, pack in enumerate(packs, start=1):
        mp4_href = _rel_href(base_dir, pack.mp4_path)
        cover_href = _rel_href(base_dir, pack.cover_png_path)
        srt_href = _rel_href(base_dir, pack.srt_path)
        edl_href = _rel_href(base_dir, pack.edl_path)
        otio_href = _rel_href(base_dir, pack.otio_path)
        dir_href = _rel_href(base_dir, pack.director_json_path)

        if pack.grill_passed is True:
            badge_cls = "badge-pass"
            badge_txt = "GRILL PASSED ✓"
        elif pack.grill_passed is False:
            badge_cls = "badge-fail"
            badge_txt = "GRILL FAILED"
        else:
            badge_cls = "badge-warn"
            badge_txt = "GRILL NOT RUN"

        if pack.loudness_lufs is not None:
            loud_str = (
                f"{pack.loudness_lufs:.1f} LUFS · {pack.true_peak_dbtp:.1f} dBTP"
                if pack.true_peak_dbtp is not None
                else f"{pack.loudness_lufs:.1f} LUFS"
            )
        else:
            loud_str = f"Flat {pack.audio_flat_factor:.3f}"
        hook_display = html.escape(pack.hook_title_ckb or pack.clip_id, quote=True)
        clip_id_esc = html.escape(pack.clip_id, quote=True)
        summary_esc = html.escape(pack.grill_summary, quote=True)

        links: list[str] = [
            f'<a class="dl-btn dl-primary" href="{mp4_href}" download>MP4</a>',
            f'<a class="dl-btn" href="{srt_href}" download>SRT</a>',
            f'<a class="dl-btn" href="{edl_href}" download>EDL</a>',
            f'<a class="dl-btn" href="{otio_href}" download>OTIO</a>',
            f'<a class="dl-btn" href="{cover_href}" download>Cover PNG</a>',
            f'<a class="dl-btn" href="{dir_href}" download>Director JSON</a>',
        ]
        if pack.social_zip_path is not None:
            social_href = _rel_href(base_dir, pack.social_zip_path)
            links.insert(
                0, f'<a class="dl-btn dl-primary" href="{social_href}" download>Social ZIP</a>'
            )
        if pack.grill_json_path is not None:
            grill_href = _rel_href(base_dir, pack.grill_json_path)
            links.append(f'<a class="dl-btn" href="{grill_href}" download>Grill JSON</a>')
        if pack.editorial_plan_path is not None:
            ed_href = _rel_href(base_dir, pack.editorial_plan_path)
            links.append(f'<a class="dl-btn" href="{ed_href}" download>Editorial Plan</a>')
        if pack.camera_plan_path is not None:
            cam_href = _rel_href(base_dir, pack.camera_plan_path)
            links.append(f'<a class="dl-btn" href="{cam_href}" download>Camera Plan</a>')

        cue_buttons: list[str] = []
        d_raw: dict[str, Any] | None = None
        try:
            loaded_d = json.loads(pack.director_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded_d, dict):
                d_raw = loaded_d
                for vi in d_raw.get("visual_interrupts") or []:
                    if isinstance(vi, dict) and isinstance(vi.get("start_ms"), int | float):
                        from hawedit.v8._card_wire import format_card_cue_label

                        t_s = max(0.0, float(vi["start_ms"]) / 1000.0)
                        raw_txt = format_card_cue_label(str(vi.get("text_ckb") or "Card"))
                        lbl = html.escape(raw_txt[:36], quote=True)
                        cue_dir = "rtl" if _RTL_SCRIPT_RE.search(raw_txt) is not None else "ltr"
                        cue_buttons.append(
                            f'<button type="button" class="cue-btn" data-seek="{t_s:.2f}">'
                            f'<span dir="ltr">{t_s:.1f}s</span> · '
                            f'<span dir="{cue_dir}">{lbl}</span>'
                            "</button>"
                        )
                for cm in d_raw.get("camera_moves") or []:
                    if isinstance(cm, dict) and isinstance(cm.get("start_ms"), int | float):
                        t_s = max(0.0, float(cm["start_ms"]) / 1000.0)
                        kind = html.escape(str(cm.get("kind") or "cam"), quote=True)
                        cue_buttons.append(
                            f'<button type="button" class="cue-btn cue-cam" data-seek="{t_s:.2f}">'
                            f'<span dir="ltr">{t_s:.1f}s · {kind}</span></button>'
                        )
        except (OSError, ValueError, TypeError):
            cue_buttons = []
        cue_strip_html = (
            f'<div class="cue-strip" aria-label="Motion Graphics Cues">{"".join(cue_buttons)}</div>'
            if cue_buttons
            else ""
        )

        research_pills: list[str] = []
        if pack.platform_profile:
            plat_esc = html.escape(pack.platform_profile, quote=True)
            research_pills.append(
                f'<span class="metric-pill">Profile <strong>{plat_esc}</strong></span>'
            )
        if pack.vmaf_score is not None:
            research_pills.append(
                f'<span class="metric-pill">VMAF <strong>{pack.vmaf_score:.1f}</strong></span>'
            )
        if pack.lra_lu is not None:
            research_pills.append(
                f'<span class="metric-pill">LRA <strong>{pack.lra_lu:.1f} LU</strong></span>'
            )
        if pack.max_seam_click_db is not None:
            research_pills.append(
                f'<span class="metric-pill">Seam Click '
                f"<strong>{pack.max_seam_click_db:.1f} dB</strong></span>"
            )
        if pack.crop_jitter_px_rms is not None:
            research_pills.append(
                f'<span class="metric-pill">Jitter '
                f"<strong>{pack.crop_jitter_px_rms:.2f} px</strong></span>"
            )
        if pack.subtitle_p95_cps is not None:
            research_pills.append(
                f'<span class="metric-pill">Sub P95 '
                f"<strong>{pack.subtitle_p95_cps:.1f} CPS</strong></span>"
            )
        if pack.overlay_face_overlap_defects:
            research_pills.append(
                f'<span class="metric-pill">Overlay-Face Overlaps '
                f"<strong>{len(pack.overlay_face_overlap_defects)}</strong></span>"
            )
        if pack.speech_rescue:
            rescue_esc = html.escape(pack.speech_rescue, quote=True)
            research_pills.append(
                f'<span class="metric-pill">Speech Rescue <strong>{rescue_esc}</strong></span>'
            )
        if pack.lut_applied:
            lut_esc = html.escape(pack.lut_applied, quote=True)
            research_pills.append(
                f'<span class="metric-pill">LUT <strong>{lut_esc}</strong></span>'
            )
        research_pills_html = (
            f'<div class="research-pills" aria-label="Signal Forensics">'
            f"{''.join(research_pills)}</div>"
            if research_pills
            else ""
        )

        copy_post_txt = html.escape(
            f"{pack.hook_title_ckb or pack.clip_id}\n\n#Kurdish #Kurdistan #پۆدکاست #کوردی",
            quote=True,
        )
        links.append(
            f'<button type="button" class="dl-btn copy-post-btn" data-copy="{copy_post_txt}">'
            "Copy Post</button>"
        )

        word_chips: list[str] = []
        w_doc: dict[str, Any] | None = None
        words_json_candidate: Path | None = None
        if (
            pack.clip_id
            and "/" not in pack.clip_id
            and "\\" not in pack.clip_id
            and "\x00" not in pack.clip_id
            and pack.clip_id not in (".", "..")
        ):
            try:
                words_json_candidate = pack.mp4_path.with_name(f"{pack.clip_id}.words.json")
            except ValueError:
                words_json_candidate = None
        if words_json_candidate is not None and words_json_candidate.is_file():
            try:
                loaded_w = json.loads(words_json_candidate.read_text(encoding="utf-8"))
                raw_entries = loaded_w.get("words") if isinstance(loaded_w, dict) else None
                if isinstance(loaded_w, dict):
                    w_doc = loaded_w
                if isinstance(raw_entries, list):
                    for entry in raw_entries:
                        if not isinstance(entry, dict):
                            continue
                        raw_idx = entry.get("idx")
                        if type(raw_idx) is not int or raw_idx < 0:
                            continue
                        raw_w = entry.get("w")
                        w_txt = html.escape(raw_w if isinstance(raw_w, str) else "", quote=True)
                        raw_start = entry.get("start_ms", 0)
                        if isinstance(raw_start, bool) or not isinstance(raw_start, int | float):
                            w_s = 0.0
                        else:
                            w_val = float(raw_start) / 1000.0
                            w_s = max(0.0, w_val) if math.isfinite(w_val) else 0.0
                        word_chips.append(
                            f'<button type="button" class="word-chip" '
                            f'data-idx="{raw_idx}" data-orig="{w_txt}" '
                            f'data-seek="{w_s:.2f}">{w_txt}</button>'
                        )
            except (OSError, ValueError, TypeError):
                word_chips = []
        clip_lang, clip_dir = _resolve_clip_lang_and_dir(
            pack,
            episode_language=language,
            words_doc=w_doc,
            director_doc=d_raw,
        )
        clip_lang_esc = html.escape(clip_lang, quote=True)
        clip_is_rtl = clip_dir == "rtl"
        word_drawer_html = ""
        if word_chips:
            mp4_cmd_name = html.escape(pack.mp4_path.name, quote=True)
            words_summary_lbl = (
                "Inspect / Fix Kurdish Words"
                if clip_lang == "ckb"
                else "Inspect / Fix Transcript Words"
            )
            word_placeholder = "وشەی دروست..." if clip_is_rtl else "Correct word..."
            word_drawer_html = f"""
        <details class="word-editor" data-clip-id="{clip_id_esc}" data-mp4="{mp4_cmd_name}">
          <summary>{words_summary_lbl} ({len(word_chips)} words · 15s remux-subs)</summary>
          <div class="word-chips" dir="{clip_dir}" lang="{clip_lang_esc}">
            {"".join(word_chips)}
          </div>
          <div class="word-edit-bar" hidden>
            <span class="word-edit-label"></span>
            <input type="text" class="word-edit-input" dir="{clip_dir}" lang="{clip_lang_esc}"
              placeholder="{word_placeholder}">
            <button type="button" class="dl-btn dl-primary word-save-btn">Save Fix</button>
            <button type="button" class="dl-btn word-reset-btn">Reset</button>
          </div>
          <div class="word-actions">
            <span class="word-fix-count">0 fixes queued</span>
            <button type="button" class="dl-btn word-dl-json" disabled>Download Fixes JSON</button>
            <button type="button" class="dl-btn dl-primary word-copy-cmd"
              disabled>Copy remux-subs Command</button>
          </div>
        </details>"""

        cards_html.append(
            f"""
      <article class="reel-card">
        <div class="reel-head">
          <span class="reel-rank">#{idx:02d}</span>
          <span class="badge {badge_cls}" title="{summary_esc}">{badge_txt}</span>
        </div>
        <h2 class="hook-title" dir="{clip_dir}" lang="{clip_lang_esc}">{hook_display}</h2>
        <div class="clip-id">{clip_id_esc}</div>
        <div class="media-grid">
          <div class="player-wrap">
            <video controls preload="metadata" poster="{cover_href}" playsinline>
              <source src="{mp4_href}" type="video/mp4">
            </video>
          </div>
          <div class="cover-wrap">
            <img src="{cover_href}" alt="Cover thumbnail for {clip_id_esc}" loading="lazy">
            <span class="cover-label">Smart Cover</span>
          </div>
        </div>
        <div class="stats-grid">
          <div class="stat">
            <span class="k">Duration</span>
            <span class="v">{pack.duration_ms / 1000.0:.2f}s</span>
          </div>
          <div class="stat">
            <span class="k">Double Cuts</span>
            <span class="v">{pack.double_cuts_count}</span>
          </div>
          <div class="stat">
            <span class="k">Silences</span>
            <span class="v">{pack.long_silences_count}</span>
          </div>
          <div class="stat">
            <span class="k">Loudness</span>
            <span class="v">{html.escape(loud_str)}</span>
          </div>
          <div class="stat">
            <span class="k">Face Share</span>
            <span class="v">{pack.face_share * 100.0:.0f}%</span>
          </div>
        </div>
        {research_pills_html}
        <div class="grill-note">{summary_esc}</div>
        {cue_strip_html}
        {word_drawer_html}
        <div class="dl-row">{"".join(links)}</div>
      </article>"""
        )

    title_esc = html.escape(episode_title, quote=True)
    source_esc = html.escape(source_name or "Episode", quote=True)
    dir_esc = html.escape(director_backend or "v8", quote=True)
    preset_esc = html.escape(style_preset, quote=True)
    wall_chip = f"<span>Wall: <strong>{total_wall_s:.1f}s</strong></span>" if total_wall_s else ""
    reclaim_chip = (
        f"<span>Overlay Cleaned: <strong>{reclaimed_mb:.1f} MB</strong></span>"
        if reclaimed_mb > 0.0
        else ""
    )

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title_esc}</title>
  <style>
    :root {{
      --bg: #0b0e14;
      --surface: #141923;
      --surface-2: #1b2230;
      --border: #273145;
      --text: #f3f5f9;
      --muted: #9aa7bd;
      --accent: #ffd700;
      --pass-bg: rgba(34, 197, 94, 0.16);
      --pass-fg: #4ade80;
      --fail-bg: rgba(239, 68, 68, 0.18);
      --fail-fg: #f87171;
      --warn-bg: rgba(245, 158, 11, 0.18);
      --warn-fg: #fbbf24;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: radial-gradient(circle at top, #151c2c 0%, var(--bg) 55%);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Tahoma, sans-serif;
      line-height: 1.5;
      min-height: 100vh;
    }}
    .wrap {{ max-width: 1380px; margin: 0 auto; padding: 28px 20px 64px; }}
    header {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 22px 26px;
      margin-bottom: 24px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
    }}
    h1 {{ margin: 0 0 4px; font-size: 1.5rem; letter-spacing: -0.01em; }}
    .sub {{ color: var(--muted); font-size: 0.92rem; }}
    .meta-pills {{ display: flex; flex-wrap: wrap; gap: 10px; font-size: 0.85rem; }}
    .meta-pills span {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      padding: 6px 12px;
      border-radius: 999px;
      color: var(--muted);
    }}
    .meta-pills strong {{ color: var(--text); }}
    .gallery {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(100%, 380px), 1fr));
      gap: 22px;
    }}
    .reel-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      min-width: 0;
    }}
    .reel-head {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    .reel-rank {{
      font-weight: 700;
      color: var(--accent);
      font-size: 0.95rem;
      letter-spacing: 0.04em;
    }}
    .badge {{
      padding: 4px 11px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 700;
      letter-spacing: 0.03em;
    }}
    .badge-pass {{
      background: var(--pass-bg); color: var(--pass-fg); border: 1px solid #22c55e55;
    }}
    .badge-fail {{
      background: var(--fail-bg); color: var(--fail-fg); border: 1px solid #ef444455;
    }}
    .badge-warn {{
      background: var(--warn-bg); color: var(--warn-fg); border: 1px solid #f59e0b55;
    }}
    .hook-title {{
      margin: 0;
      font-size: 1.25rem;
      font-weight: 700;
      font-family: "Vazirmatn", "Noto Naskh Arabic", "Segoe UI", Tahoma, sans-serif;
      color: #fff;
      text-align: start;
    }}
    .clip-id {{
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.78rem;
      color: var(--muted);
    }}
    .media-grid {{
      display: grid;
      grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr);
      gap: 12px;
      align-items: start;
      min-width: 0;
    }}
    .player-wrap, .cover-wrap {{
      background: #07090d;
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
      position: relative;
      width: 100%;
      aspect-ratio: 9 / 16;
      min-width: 0;
    }}
    video, .cover-wrap img {{
      width: 100%;
      max-width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }}
    .cover-label {{
      position: absolute;
      bottom: 8px;
      left: 8px;
      background: rgba(11, 14, 20, 0.82);
      color: var(--accent);
      font-size: 0.72rem;
      font-weight: 600;
      padding: 3px 8px;
      border-radius: 6px;
    }}
    .stats-grid {{
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 8px;
    }}
    .stat {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 8px 6px;
      text-align: center;
    }}
    .stat .k {{
      display: block; font-size: 0.68rem; color: var(--muted); text-transform: uppercase;
    }}
    .stat .v {{
      display: block; font-size: 0.9rem; font-weight: 700; color: var(--text); margin-top: 2px;
    }}
    .grill-note {{ font-size: 0.78rem; color: var(--muted); }}
    .research-pills {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .metric-pill {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 0.74rem;
      color: var(--muted);
    }}
    .metric-pill strong {{ color: var(--text); }}
    .cue-strip {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .cue-btn {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 0.75rem;
      font-weight: 600;
      cursor: pointer;
    }}
    .cue-btn:hover, .cue-btn.is-active {{ border-color: var(--accent); color: var(--accent); }}
    .cue-btn.is-active {{
      background: rgba(255, 215, 0, 0.14);
      box-shadow: 0 0 0 1px rgba(255, 215, 0, 0.35);
    }}
    .cue-cam {{ color: var(--muted); }}
    .dl-row {{ display: flex; flex-wrap: wrap; gap: 7px; padding-top: 4px; }}
    .dl-btn {{
      display: inline-block;
      text-decoration: none;
      color: var(--text);
      background: var(--surface-2);
      border: 1px solid var(--border);
      padding: 6px 11px;
      border-radius: 8px;
      font-size: 0.78rem;
      font-weight: 600;
    }}
    header .dl-btn {{ margin: 4px 0 6px; }}
    .dl-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
    .dl-primary {{ background: var(--accent); color: #0b0e14; border-color: var(--accent); }}
    .dl-primary:hover {{ color: #0b0e14; filter: brightness(1.06); }}
    .word-editor {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 8px 10px;
      font-size: 0.8rem;
    }}
    .word-editor summary {{
      cursor: pointer;
      color: var(--accent);
      font-weight: 600;
      user-select: none;
    }}
    .word-chips {{
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      margin-top: 10px;
      max-height: 180px;
      overflow-y: auto;
      padding: 4px 2px;
      font-family: "Vazirmatn", "Noto Naskh Arabic", "Segoe UI", Tahoma, sans-serif;
    }}
    .word-chip {{
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 3px 8px;
      border-radius: 6px;
      font-size: 0.86rem;
      cursor: pointer;
    }}
    .word-chip:hover {{ border-color: var(--accent); }}
    .word-chip.is-editing {{ border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }}
    .word-chip.is-edited {{
      background: rgba(255, 215, 0, 0.18);
      border-color: var(--accent);
      color: var(--accent);
      font-weight: 700;
    }}
    .word-edit-bar, .word-actions {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      margin-top: 8px;
    }}
    .word-edit-input {{
      background: var(--bg);
      border: 1px solid var(--accent);
      color: var(--text);
      border-radius: 6px;
      padding: 5px 8px;
      font-size: 0.92rem;
      min-width: 140px;
      font-family: "Vazirmatn", "Noto Naskh Arabic", "Segoe UI", Tahoma, sans-serif;
    }}
    .word-fix-count {{ color: var(--muted); font-size: 0.76rem; margin-right: auto; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>{title_esc}</h1>
        <a class="dl-btn" href="blind-review.html">هەڵسەنگاندنی کلیپەکان</a>
        <div class="sub">Source: {source_esc}</div>
      </div>
      <div class="meta-pills">
        <span>Reels: <strong>{total_count}</strong></span>
        <span>Grill Passed: <strong>{passed_count}/{total_count}</strong></span>
        <span>Grill Failed: <strong>{failed_count}</strong></span>
        <span>Director: <strong>{dir_esc}</strong></span>
        <span>Preset: <strong>{preset_esc}</strong></span>
        {wall_chip}
        {reclaim_chip}
      </div>
    </header>
    <main class="gallery">{"".join(cards_html)}
    </main>
  </div>
  <script>
    let activeVideo = document.querySelector(".reel-card video");
    document.addEventListener("click", (ev) => {{
      const copyBtn = ev.target.closest(".copy-post-btn");
      if (copyBtn) {{
        const txt = copyBtn.getAttribute("data-copy") || "";
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(txt).then(() => {{
            const prev = copyBtn.textContent;
            copyBtn.textContent = "کۆپی کرا ✓";
            setTimeout(() => {{ copyBtn.textContent = prev; }}, 1400);
          }}).catch(() => {{}});
        }}
        return;
      }}
      const btn = ev.target.closest(".cue-btn");
      if (btn) {{
        const card = btn.closest(".reel-card");
        const vid = card && card.querySelector("video");
        const t = parseFloat(btn.getAttribute("data-seek") || "0");
        if (vid && Number.isFinite(t)) {{
          activeVideo = vid;
          vid.currentTime = t;
          vid.play().catch(() => {{}});
        }}
        return;
      }}
      const chip = ev.target.closest(".word-chip");
      if (chip) {{
        const drawer = chip.closest(".word-editor");
        const card = chip.closest(".reel-card");
        const vid = card && card.querySelector("video");
        const t = parseFloat(chip.getAttribute("data-seek") || "0");
        if (vid && Number.isFinite(t)) {{
          activeVideo = vid;
          vid.currentTime = t;
        }}
        for (const c of drawer.querySelectorAll(".word-chip.is-editing")) {{
          c.classList.remove("is-editing");
        }}
        chip.classList.add("is-editing");
        const bar = drawer.querySelector(".word-edit-bar");
        const lbl = drawer.querySelector(".word-edit-label");
        const inp = drawer.querySelector(".word-edit-input");
        const idx = chip.getAttribute("data-idx");
        const orig = chip.getAttribute("data-orig") || "";
        bar.hidden = false;
        bar.setAttribute("data-active-idx", idx);
        lbl.textContent = "#" + idx + " (" + orig + "):";
        inp.value = chip.getAttribute("data-fixed") || orig;
        inp.focus();
        inp.select();
        return;
      }}
      const saveBtn = ev.target.closest(".word-save-btn");
      if (saveBtn) {{
        const drawer = saveBtn.closest(".word-editor");
        const bar = drawer.querySelector(".word-edit-bar");
        const idx = bar.getAttribute("data-active-idx");
        const inp = drawer.querySelector(".word-edit-input");
        const val =
          (inp.value || "")
            .replace(/[\\x00-\\x1f\\x7f\\u0085\\u2028\\u2029]/g, "")
            .trim()
            .split(/\\s+/)[0] || "";
        const targetChip = drawer.querySelector('.word-chip[data-idx="' + idx + '"]');
        if (targetChip && val) {{
          const orig = targetChip.getAttribute("data-orig") || "";
          if (val === orig) {{
            targetChip.removeAttribute("data-fixed");
            targetChip.classList.remove("is-edited");
            targetChip.textContent = orig;
          }} else {{
            targetChip.setAttribute("data-fixed", val);
            targetChip.classList.add("is-edited");
            targetChip.textContent = val;
          }}
          updateWordEditorStatus(drawer);
        }}
        bar.hidden = true;
        return;
      }}
      const resetBtn = ev.target.closest(".word-reset-btn");
      if (resetBtn) {{
        const drawer = resetBtn.closest(".word-editor");
        const bar = drawer.querySelector(".word-edit-bar");
        const idx = bar.getAttribute("data-active-idx");
        const targetChip = drawer.querySelector('.word-chip[data-idx="' + idx + '"]');
        if (targetChip) {{
          targetChip.removeAttribute("data-fixed");
          targetChip.classList.remove("is-edited");
          targetChip.textContent = targetChip.getAttribute("data-orig") || "";
          updateWordEditorStatus(drawer);
        }}
        bar.hidden = true;
        return;
      }}
      const dlJsonBtn = ev.target.closest(".word-dl-json");
      if (dlJsonBtn) {{
        const drawer = dlJsonBtn.closest(".word-editor");
        const fixes = collectWordFixes(drawer);
        const clipId = drawer.getAttribute("data-clip-id") || "clip";
        const payload = JSON.stringify({{clip_id: clipId, fixes}}, null, 2) + "\\n";
        const blob = new Blob([payload], {{type: "application/json"}});
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = clipId + ".fixes.json";
        a.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        return;
      }}
      const copyCmdBtn = ev.target.closest(".word-copy-cmd");
      if (copyCmdBtn) {{
        const drawer = copyCmdBtn.closest(".word-editor");
        const fixes = collectWordFixes(drawer);
        let mp4 = (drawer.getAttribute("data-mp4") || "clip.v8.mp4").replace(
          /[\\x00-\\x1f\\x7f\\u0085\\u2028\\u2029]/g,
          ""
        );
        if (!mp4) mp4 = "clip.v8.mp4";
        if (mp4.startsWith("-")) mp4 = "./" + mp4;
        const flags = fixes
          .map((f) => "--fix " + shellQuote(f.word_index + "=" + f.repaired))
          .join(" ");
        const cmd = "python -m hawedit.v8 remux-subs " + shellQuote(mp4) + " " + flags;
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(cmd).then(() => {{
            const prev = copyCmdBtn.textContent;
            copyCmdBtn.textContent = "Command Copied ✓";
            setTimeout(() => {{ copyCmdBtn.textContent = prev; }}, 1600);
          }}).catch(() => {{}});
        }}
        return;
      }}
    }});
    function shellQuote(s) {{
      const clean = String(s == null ? "" : s).replace(
        /[\\x00-\\x1f\\x7f\\u0085\\u2028\\u2029]/g,
        ""
      );
      const isWin =
        typeof navigator !== "undefined" &&
        /Win/i.test(navigator.platform || navigator.userAgent || "");
      return isWin
        ? "'" + clean.replace(/'/g, "''") + "'"
        : "'" + clean.replace(/'/g, "'\\\\''") + "'";
    }}
    function collectWordFixes(drawer) {{
      const out = [];
      for (const c of drawer.querySelectorAll(".word-chip.is-edited")) {{
        out.push({{
          word_index: parseInt(c.getAttribute("data-idx") || "0", 10),
          original: c.getAttribute("data-orig") || "",
          repaired: c.getAttribute("data-fixed") || "",
          reason: "human_fix"
        }});
      }}
      return out;
    }}
    function updateWordEditorStatus(drawer) {{
      const fixes = collectWordFixes(drawer);
      const cnt = drawer.querySelector(".word-fix-count");
      const dl = drawer.querySelector(".word-dl-json");
      const cp = drawer.querySelector(".word-copy-cmd");
      cnt.textContent = fixes.length + (fixes.length === 1 ? " fix queued" : " fixes queued");
      dl.disabled = fixes.length === 0;
      cp.disabled = fixes.length === 0;
    }}
    document.addEventListener("play", (ev) => {{
      if (ev.target && ev.target.tagName === "VIDEO") activeVideo = ev.target;
    }}, true);
    document.addEventListener("timeupdate", (ev) => {{
      const vid = ev.target;
      if (!vid || vid.tagName !== "VIDEO") return;
      const card = vid.closest(".reel-card");
      if (!card) return;
      const t = vid.currentTime || 0;
      for (const btn of card.querySelectorAll(".cue-btn")) {{
        const s = parseFloat(btn.getAttribute("data-seek") || "-1");
        btn.classList.toggle("is-active", Number.isFinite(s) && t >= s && t <= s + 3.0);
      }}
    }}, true);
    document.addEventListener("keydown", (ev) => {{
      const tag = (ev.target || {{}}).tagName;
      if (!activeVideo || ["INPUT", "TEXTAREA", "BUTTON"].includes(tag)) return;
      if (ev.code === "Space") {{
        ev.preventDefault();
        if (activeVideo.paused) activeVideo.play().catch(() => {{}}); else activeVideo.pause();
      }} else if (ev.key === "j" || ev.key === "J") {{
        activeVideo.currentTime = Math.max(0, activeVideo.currentTime - 5);
      }} else if (ev.key === "l" || ev.key === "L") {{
        activeVideo.currentTime = Math.min(activeVideo.duration || 0, activeVideo.currentTime + 5);
      }}
    }});
  </script>
</body>
</html>
"""
    write_blind_review([p.mp4_path for p in packs], base_dir / "blind-review.html")
    write_text_atomic(output_html_path, doc)
    return output_html_path
