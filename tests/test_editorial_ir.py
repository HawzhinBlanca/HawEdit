"""Comprehensive tests for HawEdit vNext Core Editorial IR & OTIO 0.18.1 adapter."""

from __future__ import annotations

import copy
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from hawedit.assembly import AssemblySpan
from hawedit.atomic_fs import sha256_file
from hawedit.editorial import (
    OTIO_TARGET_VERSION,
    Beat,
    Decision,
    DisplayNormalizationView,
    EditorialPlan,
    EditorialVerificationError,
    Observation,
    OtioAdapterError,
    PlacementEnvelope,
    RationalInterval,
    RationalSeconds,
    Source,
    SpanRecord,
    SpanUse,
    StreamTimebase,
    Token,
    TokenRevision,
    compile_editorial_plan,
    export_plan_to_otio_json,
    import_otio_json,
    map_intervals_to_frames,
    map_intervals_to_samples,
    map_rational_endpoints_to_frames,
    map_rational_endpoints_to_samples,
    plan_from_span_records,
    plan_from_v8_artifacts,
    verify_editorial_plan,
    verify_otio_roundtrip,
)
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8.schema import (
    CameraMove,
    CaptionBeat,
    CutRegion,
    DirectorScript,
    VisualInterrupt,
    WordRepair,
)

_NTSC_FPS = RationalSeconds(30_000, 1_001)
_ASSET_A = "a" * 64
_ASSET_B = "b" * 64


def _make_base_sources(
    *,
    fps: RationalSeconds = _NTSC_FPS,
    sample_rate: int = 48_000,
    include_cam_b: bool = False,
) -> tuple[Source, ...]:
    v_tb = StreamTimebase(
        stream_id="cam_a:v0",
        pts_timebase=RationalSeconds(1, 90_000),
        start_pts=RationalSeconds.zero(),
        cfr_fps=fps,
    )
    a_tb = StreamTimebase(
        stream_id="cam_a:a0",
        pts_timebase=RationalSeconds(1, sample_rate),
        start_pts=RationalSeconds.zero(),
        sample_rate=sample_rate,
    )
    sources = [
        Source(
            asset_hash=_ASSET_A,
            stream_id="cam_a:v0",
            pts_map_hash=v_tb.pts_map_hash(),
            rights_id="studio:ep01",
            uri="file:///media/ep01_cam_a.mp4",
            timebase=v_tb,
        ),
        Source(
            asset_hash=_ASSET_A,
            stream_id="cam_a:a0",
            pts_map_hash=a_tb.pts_map_hash(),
            rights_id="studio:ep01",
            uri="file:///media/ep01_cam_a.mp4",
            timebase=a_tb,
        ),
    ]
    if include_cam_b:
        vb_tb = StreamTimebase(
            stream_id="cam_b:v0",
            pts_timebase=RationalSeconds(1, 90_000),
            start_pts=RationalSeconds.zero(),
            cfr_fps=fps,
        )
        sources.append(
            Source(
                asset_hash=_ASSET_B,
                stream_id="cam_b:v0",
                pts_map_hash=vb_tb.pts_map_hash(),
                rights_id="studio:ep01",
                uri="file:///media/ep01_cam_b.mp4",
                timebase=vb_tb,
            )
        )
    return tuple(sources)


def _make_sample_tokens() -> tuple[Token, ...]:
    return (
        Token(
            id="t0",
            transcript_version="raw_v1",
            text="ئەگەر",
            speaker="HOST",
            source_interval=RationalInterval.from_ms(10_000, 10_500),
            source_id="cam_a:a0",
        ),
        Token(
            id="t1",
            transcript_version="raw_v1",
            text="بەڵام",
            speaker="HOST",
            source_interval=RationalInterval.from_ms(10_600, 11_200),
            source_id="cam_a:a0",
        ),
        Token(
            id="t2",
            transcript_version="raw_v1",
            text="کوردستان",
            speaker="HOST",
            source_interval=RationalInterval.from_ms(11_300, 12_000),
            source_id="cam_a:a0",
        ),
        Token(
            id="t3",
            transcript_version="raw_v1",
            text="گەورەترین",
            speaker="GUEST",
            source_interval=RationalInterval.from_ms(20_000, 21_000),
            source_id="cam_a:a0",
        ),
        Token(
            id="t4",
            transcript_version="raw_v1",
            text="گۆڕانکارییە",
            speaker="GUEST",
            source_interval=RationalInterval.from_ms(21_100, 22_000),
            source_id="cam_a:a0",
        ),
    )


# ---------------------------------------------------------------------------
# 1. Exact RationalSeconds, RationalInterval, NTSC zero drift, and VFR tables
# ---------------------------------------------------------------------------


def test_rational_seconds_exact_arithmetic_and_no_implicit_float() -> None:
    a = RationalSeconds(6, -8)
    assert a == RationalSeconds(-3, 4)
    assert a.num == -3 and a.den == 4
    assert RationalSeconds(0, 999) == RationalSeconds.zero()
    assert RationalSeconds(1, 3) + RationalSeconds(1, 6) == RationalSeconds(1, 2)
    assert RationalSeconds(3, 5) * 5 == RationalSeconds(3, 1)
    assert RationalSeconds(3, 5) / RationalSeconds(9, 10) == RationalSeconds(2, 3)
    assert RationalSeconds.from_dict(a.to_dict()) == a
    assert RationalSeconds.from_string("-3/4") == a
    assert a.format_display(decimals=3) == "-0.750s"

    # Implicit float conversion & mixed float arithmetic are strictly forbidden.
    with pytest.raises(TypeError):
        float(a)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _ = a + 0.5  # type: ignore[operator]
    with pytest.raises(TypeError):
        _ = a * 1.5  # type: ignore[operator]
    with pytest.raises(ValueError, match="non-zero"):
        RationalSeconds(1, 0)
    with pytest.raises(TypeError):
        RationalSeconds(True, 1)


def test_ntsc_30000_1001_at_48khz_zero_cumulative_drift() -> None:
    """1,000 consecutive NTSC 30000/1001 frames at 48 kHz = 1601.6 samples/frame -> 0 drift."""
    n_frames = 1_000
    endpoints = [RationalSeconds.from_frames(k, _NTSC_FPS) for k in range(n_frames + 1)]
    audio_tb = StreamTimebase(
        stream_id="ntsc_a0",
        pts_timebase=RationalSeconds(1, 48_000),
        start_pts=RationalSeconds.zero(),
        sample_rate=48_000,
        encoder_delay_samples=1_024,
    )

    sample_map = map_rational_endpoints_to_samples(endpoints, timebase=audio_tb)
    # Classic 5-frame NTSC audio cadence: 1602, 1601, 1602, 1601, 1602 == 8008 samples exactly.
    assert sample_map.durations[:5] == (1602, 1601, 1602, 1601, 1602)
    assert sum(sample_map.durations[:5]) == 8_008
    # Exact total across 1,000 frames: 1000 * 1601.6 = 1,601,600 (naive rounding would drift +400!).
    assert sample_map.endpoints[0] == 1_024
    assert sample_map.endpoints[-1] == 1_024 + 1_601_600
    assert sum(sample_map.durations) == 1_601_600
    assert sample_map.total_ticks == 1_601_600

    # Every single mapped endpoint stays within <= 0.5 sample of exact rational time.
    for idx, (pt, smp) in enumerate(zip(endpoints, sample_map.endpoints, strict=True)):
        exact_smp = pt * 48_000
        err = abs(RationalSeconds(smp - 1_024, 1) - exact_smp)
        assert err <= RationalSeconds(1, 2), f"frame {idx} sample error {err}"

    # Frame mapping back onto exact 30000/1001 CFR timebase is bit-exact 0..1000.
    video_tb = StreamTimebase(
        stream_id="ntsc_v0",
        pts_timebase=RationalSeconds(1, 90_000),
        start_pts=RationalSeconds.zero(),
        cfr_fps=_NTSC_FPS,
    )
    frame_map = map_rational_endpoints_to_frames(endpoints, timebase=video_tb)
    assert frame_map.endpoints == tuple(range(n_frames + 1))
    assert frame_map.durations == (1,) * n_frames


def test_vfr_pts_table_mapping_and_fail_stop() -> None:
    """Explicit VFR PTS tables map irregular frame timings with zero silent CFR fallback."""
    vfr_tb = StreamTimebase(
        stream_id="phone_vfr:v0",
        pts_timebase=RationalSeconds(1, 1_000),
        start_pts=RationalSeconds.zero(),
        cfr_fps=None,
        vfr_pts_ms=(0, 33, 67, 130, 163, 250),
        sample_rate=None,
    )
    assert vfr_tb.is_vfr

    pts = [
        RationalSeconds.from_ms(0),
        RationalSeconds.from_ms(67),
        RationalSeconds.from_ms(163),
        RationalSeconds.from_ms(250),
        RationalSeconds.from_ms(337),  # exact nominal end of last frame (250 + 87)
    ]
    fmap = map_rational_endpoints_to_frames(pts, timebase=vfr_tb)
    assert fmap.endpoints == (0, 2, 4, 5, 6)
    assert fmap.durations == (2, 2, 1, 1)
    assert fmap.total_ticks == 6

    # Mid-interval rounding modes behave deterministically on exact rational distances.
    mid = [RationalSeconds.from_ms(100)]  # between 67 (idx 2, dist 33) and 130 (idx 3, dist 30)
    assert map_rational_endpoints_to_frames(
        mid, timebase=vfr_tb, rounding="nearest_even"
    ).endpoints == (3,)
    assert map_rational_endpoints_to_frames(mid, timebase=vfr_tb, rounding="floor").endpoints == (
        2,
    )
    assert map_rational_endpoints_to_frames(mid, timebase=vfr_tb, rounding="ceil").endpoints == (3,)

    # Strict fail-stop checks: out-of-bounds VFR, conflicting CFR+VFR, non-monotonic VFR.
    with pytest.raises(ValueError, match="exceeds VFR PTS table"):
        map_rational_endpoints_to_frames([RationalSeconds.from_ms(400)], timebase=vfr_tb)
    with pytest.raises(ValueError, match="Cannot pass explicit CFR fps"):
        map_rational_endpoints_to_frames(
            [RationalSeconds.from_ms(0)], fps=_NTSC_FPS, timebase=vfr_tb
        )
    with pytest.raises(ValueError, match="cannot set both cfr_fps and vfr_pts_ms"):
        StreamTimebase(
            stream_id="bad",
            pts_timebase=RationalSeconds(1, 1_000),
            start_pts=RationalSeconds.zero(),
            cfr_fps=_NTSC_FPS,
            vfr_pts_ms=(0, 33, 67),
        )
    with pytest.raises(ValueError, match="strictly increasing"):
        StreamTimebase(
            stream_id="bad_vfr",
            pts_timebase=RationalSeconds(1, 1_000),
            start_pts=RationalSeconds.zero(),
            vfr_pts_ms=(0, 33, 33, 67),
        )

    # PTS map hash reacts immediately to any single-frame VFR change.
    vfr_tb_shifted = StreamTimebase(
        stream_id="phone_vfr:v0",
        pts_timebase=RationalSeconds(1, 1_000),
        start_pts=RationalSeconds.zero(),
        vfr_pts_ms=(0, 33, 68, 130, 163, 250),
    )
    assert vfr_tb.pts_map_hash() != vfr_tb_shifted.pts_map_hash()


# ---------------------------------------------------------------------------
# 2. Source, immutable canonical Tokens, TokenRevision, DisplayNormalizationView
# ---------------------------------------------------------------------------


def test_canonical_token_immutability_revision_and_sorani_display_view() -> None:
    tokens = _make_sample_tokens()
    with pytest.raises(FrozenInstanceError):
        tokens[0].text = "mutated"  # type: ignore[misc]

    # TokenRevision produces a new version while base tokens remain completely untouched.
    raw_map = {"t2": "کوردستانی"}
    rev = TokenRevision(
        base_version="raw_v1",
        new_version="edit_v2",
        token_map=raw_map,
        author="linguist_1",
        reason="inflection spelling repair",
    )
    raw_map["t2"] = "TAMPERED"
    assert rev.token_map["t2"] == "کوردستانی"

    revised = rev.apply(tokens)
    assert tokens[2].text == "کوردستان"
    assert tokens[2].transcript_version == "raw_v1"
    assert revised[2].text == "کوردستانی"
    assert revised[2].transcript_version == "edit_v2"

    with pytest.raises(ValueError, match="must differ from base_version"):
        TokenRevision("raw_v1", "raw_v1", {"t0": "x"}, "a", "r")

    # Reversible Sorani normalization view (Arabic ي->ی, ك->ک, ه+\u200c->ە).
    canonical = "كوردستان ه\u200cميشه\u200c ي\u200cك"
    view = DisplayNormalizationView.from_sorani_canonical(canonical)
    assert view.canonical_text == canonical
    assert "ە" in view.display_text
    assert "ک" in view.display_text
    assert "ی" in view.display_text
    assert len(view.char_map) == len(view.display_text)

    # Round-trip any display slice back to the exact canonical substring.
    ae_idx = view.display_text.index("ە")
    assert view.canonical_substring_for_display_span(ae_idx, ae_idx + 1) == "ه\u200c"
    c0, c1 = view.map_display_span_to_canonical(0, len(view.display_text))
    assert view.canonical_text[c0:c1] == canonical
    d0, d1 = view.map_canonical_span_to_display(0, 8)
    assert view.display_text[d0:d1] == "کوردستان"


# ---------------------------------------------------------------------------
# 3. Repeated cold opens & per-occurrence mapping
# ---------------------------------------------------------------------------


def test_repeated_cold_open_occurrence_mapping_and_repeat_flag_enforcement() -> None:
    sources = _make_base_sources()
    tokens = _make_sample_tokens()

    # Cold open repeats source [20s, 22s) at dst [0s, 2s),
    # followed by body [10s, 12.5s) -> [2s, 4.5s) and body [20s, 22s) -> [4.5s, 6.5s).
    valid_spans = (
        SpanUse(
            id="v_cold",
            source_id="cam_a:v0",
            src_range=RationalInterval.from_ms(20_000, 22_000),
            dst_range=RationalInterval.from_ms(0, 2_000),
            track="video",
            role="cold_open",
            is_repeat=True,
        ),
        SpanUse(
            id="a_cold",
            source_id="cam_a:a0",
            src_range=RationalInterval.from_ms(20_000, 22_000),
            dst_range=RationalInterval.from_ms(0, 2_000),
            track="audio",
            role="cold_open",
            is_repeat=True,
        ),
        SpanUse(
            id="v_body_1",
            source_id="cam_a:v0",
            src_range=RationalInterval.from_ms(10_000, 12_500),
            dst_range=RationalInterval.from_ms(2_000, 4_500),
            track="video",
            role="body",
            is_repeat=False,
        ),
        SpanUse(
            id="a_body_1",
            source_id="cam_a:a0",
            src_range=RationalInterval.from_ms(10_000, 12_500),
            dst_range=RationalInterval.from_ms(2_000, 4_500),
            track="audio",
            role="dialogue",
            is_repeat=False,
        ),
        SpanUse(
            id="v_body_2",
            source_id="cam_a:v0",
            src_range=RationalInterval.from_ms(20_000, 22_000),
            dst_range=RationalInterval.from_ms(4_500, 6_500),
            track="video",
            role="body",
            is_repeat=False,
        ),
        SpanUse(
            id="a_body_2",
            source_id="cam_a:a0",
            src_range=RationalInterval.from_ms(20_000, 22_000),
            dst_range=RationalInterval.from_ms(4_500, 6_500),
            track="audio",
            role="dialogue",
            is_repeat=False,
        ),
    )

    plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=valid_spans,
        beats=(
            Beat(
                id="b_setup", purpose="setup", token_ids=("t0", "t1", "t2"), context_dependencies=()
            ),
            Beat(
                id="b_payoff",
                purpose="payoff",
                token_ids=("t3", "t4"),
                context_dependencies=("t0",),
            ),
        ),
        decisions=(),
        target_profile={"fps": _NTSC_FPS.to_dict(), "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    # Per-occurrence mapping finds BOTH destinations for token t3 [20s, 21s).
    occs = plan.map_token_to_dest_occurrences("t3", track="audio")
    assert len(occs) == 2
    assert occs[0].span_use_id == "a_cold"
    assert occs[0].is_repeat is True
    assert occs[0].dst_range == RationalInterval.from_ms(0, 1_000)
    assert occs[1].span_use_id == "a_body_2"
    assert occs[1].is_repeat is False
    assert occs[1].dst_range == RationalInterval.from_ms(4_500, 5_500)

    report = verify_editorial_plan(plan)
    assert report.passed, report.issues
    assert set(report.repeated_token_ids) == {"t3", "t4"}

    # Removing is_repeat=True from the cold open triggers strict fail-stop errors.
    unflagged_spans = tuple(
        SpanUse(
            id=su.id,
            source_id=su.source_id,
            src_range=su.src_range,
            dst_range=su.dst_range,
            track=su.track,
            role=su.role,
            is_repeat=False,
        )
        for su in valid_spans
    )
    bad_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=unflagged_spans,
        beats=plan.beats,
        decisions=(),
        target_profile=plan.target_profile,
        constraints_version="vnext.1",
    )
    bad_report = verify_editorial_plan(bad_plan)
    assert not bad_report.passed
    codes = {i.code for i in bad_report.errors}
    assert "undeclared_token_repeat" in codes
    assert "undeclared_video_repeat" in codes
    with pytest.raises(EditorialVerificationError):
        compile_editorial_plan(bad_plan)


# ---------------------------------------------------------------------------
# 4. J-cut at picture zero & audio mid-frame boundary edits + OTIO roundtrip
# ---------------------------------------------------------------------------


def test_j_cut_at_picture_zero_and_otio_gap_roundtrip() -> None:
    """Audio pre-laps at dst=0 while picture starts at dst=0.5s via OTIO Gap.1."""
    sources = _make_base_sources(fps=RationalSeconds(25, 1), sample_rate=48_000)
    tokens = (
        Token(
            id="t_j0",
            transcript_version="raw_v1",
            text="سڵاو",
            speaker="HOST",
            source_interval=RationalInterval.from_ms(9_600, 9_950),
            source_id="cam_a:a0",
        ),
        Token(
            id="t_j1",
            transcript_version="raw_v1",
            text="بەخێربێن",
            speaker="HOST",
            source_interval=RationalInterval.from_ms(10_200, 11_000),
            source_id="cam_a:a0",
        ),
    )
    plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            # Audio leads from src 9.5s -> dst 0.0s (5.5s long)
            SpanUse(
                id="a_jcut_zero",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(9_500, 15_000),
                dst_range=RationalInterval.from_ms(0, 5_500),
                track="audio",
                role="j_cut_lead",
            ),
            # Video starts at dst 0.5s (src 10.0s -> 15.0s), perfectly in sync on [0.5s, 5.5s)!
            SpanUse(
                id="v_body",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 15_000),
                dst_range=RationalInterval.from_ms(500, 5_500),
                track="video",
                role="body",
            ),
        ),
        beats=(Beat(id="b0", purpose="hook", token_ids=("t_j0", "t_j1"), context_dependencies=()),),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    rep = verify_editorial_plan(plan)
    assert rep.passed, rep.issues

    otio = export_plan_to_otio_json(plan)
    assert otio["OTIO_SCHEMA"] == "Timeline.1"
    assert otio["tracks"]["OTIO_SCHEMA"] == "Stack.1"
    v_track = next(t for t in otio["tracks"]["children"] if t["kind"] == "Video")
    a_track = next(t for t in otio["tracks"]["children"] if t["kind"] == "Audio")
    assert v_track["children"][0]["OTIO_SCHEMA"] == "Gap.1"
    assert v_track["children"][1]["OTIO_SCHEMA"] == "Clip.2"
    assert a_track["children"][0]["OTIO_SCHEMA"] == "Clip.2"

    rt = verify_otio_roundtrip(plan, otio)
    assert rt.passed, rt.issues
    # 0.5s at 25 fps is 12.5 frames (sub-frame J-cut), so video rounds within 0.5 frame <= 1 frame
    # while audio stays exact at 0.0 sample error on 48 kHz!
    assert rt.max_video_dst_error_frames == 0.5
    assert rt.max_video_src_error_frames <= 1.0
    assert rt.max_audio_dst_error_samples == 0.0
    assert rt.source_hashes_preserved is True


def test_audio_mid_frame_boundary_edits_preserved_to_exact_sample() -> None:
    """Mid-frame 48 kHz audio cuts roundtrip through compiler & OTIO with 0-sample error."""
    sources = _make_base_sources(fps=_NTSC_FPS, sample_rate=48_000)
    # 12345 / 48000 s = 0.2571875 s (7.7079 frames at 30000/1001 fps -> strictly mid-frame!)
    cut_a = RationalSeconds.from_samples(12_345, 48_000)
    cut_b = RationalSeconds.from_samples(108_345, 48_000)  # +2.0s exact
    cut_c_src = RationalSeconds.from_samples(250_777, 48_000)
    cut_d_src = RationalSeconds.from_samples(346_777, 48_000)
    dst_mid = cut_b - cut_a
    dst_end = dst_mid + (cut_d_src - cut_c_src)

    plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v_1",
                source_id="cam_a:v0",
                src_range=RationalInterval(cut_a, cut_b),
                dst_range=RationalInterval(RationalSeconds.zero(), dst_mid),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a_1",
                source_id="cam_a:a0",
                src_range=RationalInterval(cut_a, cut_b),
                dst_range=RationalInterval(RationalSeconds.zero(), dst_mid),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="v_2",
                source_id="cam_a:v0",
                src_range=RationalInterval(cut_c_src, cut_d_src),
                dst_range=RationalInterval(dst_mid, dst_end),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a_2",
                source_id="cam_a:a0",
                src_range=RationalInterval(cut_c_src, cut_d_src),
                dst_range=RationalInterval(dst_mid, dst_end),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": _NTSC_FPS.to_dict(), "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    bundle = compile_editorial_plan(plan)
    assert bundle.dsp_splices[0].src_start_sample == 12_345
    assert bundle.dsp_splices[0].src_end_sample == 108_345
    assert bundle.dsp_splices[1].src_start_sample == 250_777
    assert bundle.dsp_splices[1].src_end_sample == 346_777
    assert bundle.dsp_splices[0].dst_end_sample == bundle.dsp_splices[1].dst_start_sample

    otio = export_plan_to_otio_json(plan)
    rt = verify_otio_roundtrip(plan, otio)
    assert rt.passed, rt.issues
    assert rt.max_audio_dst_error_samples == 0.0
    assert rt.max_audio_src_error_samples == 0.0
    assert rt.max_video_dst_error_frames <= 1.0
    assert rt.max_video_src_error_frames <= 1.0


# ---------------------------------------------------------------------------
# 5. OTIO 0.18.1 schema compliance, multi-segment NTSC roundtrip, loss tracking
# ---------------------------------------------------------------------------


def test_otio_0_18_1_schema_ntsc_100_clips_loss_declarations_and_tamper_detection(
    tmp_path: Path,
) -> None:
    sources = _make_base_sources(fps=_NTSC_FPS, sample_rate=48_000)
    spans: list[SpanUse] = []
    # 100 consecutive 1-frame NTSC clips (1601.6 samples each -> total 160,160 samples exact).
    for i in range(100):
        src_s = RationalSeconds.from_frames(1_000 + i, _NTSC_FPS)
        src_e = RationalSeconds.from_frames(1_000 + i + 1, _NTSC_FPS)
        dst_s = RationalSeconds.from_frames(i, _NTSC_FPS)
        dst_e = RationalSeconds.from_frames(i + 1, _NTSC_FPS)
        spans.append(
            SpanUse(
                id=f"v_{i:03d}",
                source_id="cam_a:v0",
                src_range=RationalInterval(src_s, src_e),
                dst_range=RationalInterval(dst_s, dst_e),
                track="video",
                role="body",
            )
        )
        spans.append(
            SpanUse(
                id=f"a_{i:03d}",
                source_id="cam_a:a0",
                src_range=RationalInterval(src_s, src_e),
                dst_range=RationalInterval(dst_s, dst_e),
                track="audio",
                role="dialogue",
            )
        )
    # Add a graphic overlay and non-locked camera decision to verify OtioLossDeclaration emission.
    spans.append(
        SpanUse(
            id="gfx_callout",
            source_id="cam_a:v0",
            src_range=RationalInterval.from_ms(0, 1_000),
            dst_range=RationalInterval.from_ms(0, 1_000),
            track="graphic",
            role="callout_card",
            metadata={"text_ckb": "ئاماری گرنگ"},
        )
    )

    plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=tuple(spans),
        beats=(),
        decisions=(
            Decision(
                id="dec_cam_1",
                actual_choice="punch_cut",
                permitted_alternatives=("locked", "punch_cut"),
                evidence_ids=(),
                constraints_version="vnext.1",
                assignment_probabilities={"locked": 0.4, "punch_cut": 0.6},
            ),
        ),
        target_profile={"clip_id": "ntsc100", "fps": _NTSC_FPS.to_dict(), "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    otio_path = tmp_path / "ntsc100.otio"
    exported = export_plan_to_otio_json(plan, out_path=otio_path)
    assert otio_path.is_file()
    assert exported["OTIO_SCHEMA"] == "Timeline.1"
    assert exported["metadata"]["hawedit"]["otio_target_version"] == OTIO_TARGET_VERSION
    assert exported["tracks"]["markers"][0]["OTIO_SCHEMA"] == "Marker.2"
    first_clip = exported["tracks"]["children"][0]["children"][0]
    assert first_clip["OTIO_SCHEMA"] == "Clip.2"
    assert first_clip["source_range"]["OTIO_SCHEMA"] == "TimeRange.1"
    assert first_clip["source_range"]["start_time"]["OTIO_SCHEMA"] == "RationalTime.1"
    assert first_clip["media_references"]["DEFAULT_MEDIA"]["OTIO_SCHEMA"] == "ExternalReference.1"

    rt = verify_otio_roundtrip(plan, otio_path)
    assert rt.passed, rt.issues
    assert rt.max_video_dst_error_frames <= 1.0
    assert rt.max_audio_dst_error_samples <= 1.0
    assert rt.source_hashes_preserved is True
    assert rt.span_count_matched is True
    loss_kinds = {loss.effect_kind for loss in rt.loss_declarations}
    assert "graphic_overlay" in loss_kinds
    assert "editorial_decision_effect" in loss_kinds

    # Unknown external NLE effect & transition on import produce explicit OtioLossDeclarations.
    with_ext_effect = copy.deepcopy(exported)
    with_ext_effect["tracks"]["children"][0]["children"][0]["effects"].append(
        {"OTIO_SCHEMA": "Effect.1", "name": "DaVinciBlur", "effect_name": "GaussianBlur"}
    )
    with_ext_effect["tracks"]["children"][0]["children"].insert(
        1, {"OTIO_SCHEMA": "Transition.1", "name": "CrossDissolve"}
    )
    imported_ext = import_otio_json(with_ext_effect)
    ext_kinds = {loss.effect_kind for loss in imported_ext.loss_declarations}
    assert "Effect.1" in ext_kinds
    assert "Transition.1" in ext_kinds

    # Tampering with ExternalReference asset_hash fails roundtrip verification strictly.
    tampered = copy.deepcopy(exported)
    for trk in tampered["tracks"]["children"]:
        for ch in trk["children"]:
            if ch["OTIO_SCHEMA"] == "Clip.2":
                ch["media_references"]["DEFAULT_MEDIA"]["metadata"]["hawedit"]["asset_hash"] = (
                    "f" * 64
                )
    tampered_rt = verify_otio_roundtrip(plan, tampered)
    assert not tampered_rt.passed
    assert tampered_rt.source_hashes_preserved is False
    with pytest.raises(OtioAdapterError):
        tampered_rt.raise_if_failed()

    # Shifting clip duration by 5 frames (> 1 frame) fails roundtrip verification.
    drifted = copy.deepcopy(exported)
    drifted["tracks"]["children"][0]["children"][0]["source_range"]["duration"]["value"] += 5.0
    drifted_rt = verify_otio_roundtrip(plan, drifted)
    assert not drifted_rt.passed


# ---------------------------------------------------------------------------
# 6. Fine-grained content-addressed cache invalidation & canonical JSON digest
# ---------------------------------------------------------------------------


def test_fine_grained_dependency_cache_invalidation_and_canonical_json() -> None:
    sources = _make_base_sources(fps=RationalSeconds(25, 1), sample_rate=48_000)
    tokens = _make_sample_tokens()[:3]
    base_spans = (
        SpanUse(
            id="v0",
            source_id="cam_a:v0",
            src_range=RationalInterval.from_ms(10_000, 12_500),
            dst_range=RationalInterval.from_ms(0, 2_500),
            track="video",
            role="body",
        ),
        SpanUse(
            id="a0",
            source_id="cam_a:a0",
            src_range=RationalInterval.from_ms(10_000, 12_500),
            dst_range=RationalInterval.from_ms(0, 2_500),
            track="audio",
            role="dialogue",
        ),
    )
    base_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=base_spans,
        beats=(
            Beat(id="b0", purpose="hook", token_ids=("t0", "t1", "t2"), context_dependencies=()),
        ),
        decisions=(),
        target_profile={
            "fps": {"num": 25, "den": 1},
            "sample_rate": 48_000,
            "width": 1080,
            "height": 1920,
            "style_preset": "viral_gold",
            "accent_color": "#FFE500",
        },
        constraints_version="vnext.1",
    )

    # Canonical JSON roundtrip preserves exact plan and SHA-256 digest.
    raw_json = base_plan.to_canonical_json()
    reloaded = EditorialPlan.from_json(raw_json)
    assert reloaded == base_plan
    assert reloaded.plan_digest() == base_plan.plan_digest()

    # 1) Visual style-only change invalidates overlays & final delivery ONLY (not timing/audio).
    style_changed_plan = EditorialPlan(
        plan_version=base_plan.plan_version,
        sources=base_plan.sources,
        tokens=base_plan.tokens,
        revisions=base_plan.revisions,
        observations=base_plan.observations,
        span_uses=base_plan.span_uses,
        beats=base_plan.beats,
        decisions=base_plan.decisions,
        target_profile={
            "fps": {"num": 25, "den": 1},
            "sample_rate": 48_000,
            "width": 1080,
            "height": 1920,
            "style_preset": "minimal_white",
            "accent_color": "#00FFAA",
        },
        constraints_version=base_plan.constraints_version,
    )
    assert base_plan.content_addressed_cache_key("transcript", "s1") == (
        style_changed_plan.content_addressed_cache_key("transcript", "s2")
    )
    assert base_plan.content_addressed_cache_key("editorial_timing", "s1") == (
        style_changed_plan.content_addressed_cache_key("editorial_timing", "s2")
    )
    assert base_plan.content_addressed_cache_key("audio_splice", "s1") == (
        style_changed_plan.content_addressed_cache_key("audio_splice", "s2")
    )
    assert base_plan.content_addressed_cache_key("clean_base_video", "s1") == (
        style_changed_plan.content_addressed_cache_key("clean_base_video", "s2")
    )
    assert base_plan.content_addressed_cache_key("otio_export", "s1") == (
        style_changed_plan.content_addressed_cache_key("otio_export", "s2")
    )
    assert base_plan.content_addressed_cache_key("subtitle_overlay", "s1") != (
        style_changed_plan.content_addressed_cache_key("subtitle_overlay", "s2")
    )
    assert base_plan.content_addressed_cache_key("graphic_overlay", "s1") != (
        style_changed_plan.content_addressed_cache_key("graphic_overlay", "s2")
    )
    assert base_plan.content_addressed_cache_key("final_delivery", "s1") != (
        style_changed_plan.content_addressed_cache_key("final_delivery", "s2")
    )

    # 2) Subtitle-only TokenRevision keeps transcript, audio_splice, and clean_base_video intact.
    revised_plan = EditorialPlan(
        plan_version=base_plan.plan_version,
        sources=base_plan.sources,
        tokens=base_plan.tokens,
        revisions=(
            TokenRevision(
                base_version="raw_v1",
                new_version="v2",
                token_map={"t2": "کوردستانی"},
                author="editor",
                reason="orthography fix",
            ),
        ),
        observations=base_plan.observations,
        span_uses=base_plan.span_uses,
        beats=base_plan.beats,
        decisions=base_plan.decisions,
        target_profile=base_plan.target_profile,
        constraints_version=base_plan.constraints_version,
    )
    assert base_plan.content_addressed_cache_key("transcript") == (
        revised_plan.content_addressed_cache_key("transcript")
    )
    assert base_plan.content_addressed_cache_key("audio_splice") == (
        revised_plan.content_addressed_cache_key("audio_splice")
    )
    assert base_plan.content_addressed_cache_key("clean_base_video") == (
        revised_plan.content_addressed_cache_key("clean_base_video")
    )
    assert base_plan.content_addressed_cache_key("subtitle_overlay") != (
        revised_plan.content_addressed_cache_key("subtitle_overlay")
    )

    # 3) Timing change invalidates timing/audio/video/overlays/otio, NOT canonical transcript.
    timing_changed_plan = EditorialPlan(
        plan_version=base_plan.plan_version,
        sources=base_plan.sources,
        tokens=base_plan.tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_200),
                dst_range=RationalInterval.from_ms(0, 2_200),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_200),
                dst_range=RationalInterval.from_ms(0, 2_200),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=base_plan.beats,
        decisions=(),
        target_profile=base_plan.target_profile,
        constraints_version=base_plan.constraints_version,
    )
    assert base_plan.content_addressed_cache_key("transcript") == (
        timing_changed_plan.content_addressed_cache_key("transcript")
    )
    for kind in (
        "editorial_timing",
        "audio_splice",
        "clean_base_video",
        "subtitle_overlay",
        "otio_export",
    ):
        assert base_plan.content_addressed_cache_key(kind) != (
            timing_changed_plan.content_addressed_cache_key(kind)
        )


# ---------------------------------------------------------------------------
# 7. Strict fail-stop verification failures
# ---------------------------------------------------------------------------


def test_verify_refuses_mid_token_cut_and_missing_context_dependency() -> None:
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    tokens = _make_sample_tokens()

    # Mid-token cut slicing token t0 [10000, 10500) at 10250 ms.
    mid_cut_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_250, 12_000),
                dst_range=RationalInterval.from_ms(0, 1_750),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_250, 12_000),
                dst_range=RationalInterval.from_ms(0, 1_750),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(
            # Beat depends on qualifier token t0 (excised!) -> missing_context_dependency.
            Beat(id="b1", purpose="claim", token_ids=("t1", "t2"), context_dependencies=("t0",)),
        ),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    rep = verify_editorial_plan(mid_cut_plan)
    assert not rep.passed
    codes = {i.code for i in rep.errors}
    assert "mid_token_cut" in codes
    assert "missing_context_dependency" in codes

    # Providing explicit reviewed on-screen context satisfies context closure cleanly.
    repaired_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_550, 12_000),
                dst_range=RationalInterval.from_ms(0, 1_450),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_550, 12_000),
                dst_range=RationalInterval.from_ms(0, 1_450),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="gfx_ctx",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_550, 12_000),
                dst_range=RationalInterval.from_ms(0, 1_450),
                track="graphic",
                role="callout_card",
                metadata={
                    "reviewed": True,
                    "satisfies_context_ids": ["t0"],
                    "text_ckb": "مەرجی پێشوو",
                },
            ),
        ),
        beats=(
            Beat(id="b1", purpose="claim", token_ids=("t1", "t2"), context_dependencies=("t0",)),
        ),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    assert verify_editorial_plan(repaired_plan).passed


def test_verify_refuses_fabricated_reaction_and_accepts_contemporaneous_multicam() -> None:
    sources = _make_base_sources(fps=RationalSeconds(25, 1), include_cam_b=True)
    tokens = _make_sample_tokens()[:3]

    # Fabricated reaction: cam_b footage from minute 40 (2400s) spliced over minute 0 (10s) speech!
    fabricated = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="v_fake_react",
                source_id="cam_b:v0",
                src_range=RationalInterval.from_ms(2_400_000, 2_402_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="video",
                role="reaction_cutaway",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    fab_rep = verify_editorial_plan(fabricated)
    assert not fab_rep.passed
    assert any(i.code == "non_contemporaneous_reaction" for i in fab_rep.errors)

    # Genuine contemporaneous multi-cam reaction at exact same source interval [10s, 12.5s)!
    contemp = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(
            Observation.from_box(
                id="obs_listener_cam_b",
                kind="listener_face",
                interval=RationalInterval.from_ms(10_000, 12_500),
                box=(0.30, 0.15, 0.70, 0.55),
                coordinate_space="source_norm",
                confidence=0.95,
                model_digest="yunet:sha256:abc",
                source_id="cam_b:v0",
                track_id="listener_1",
            ),
        ),
        span_uses=(
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="v_real_react",
                source_id="cam_b:v0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="video",
                role="reaction_cutaway",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    assert verify_editorial_plan(contemp).passed


def test_verify_audio_overlaps_handles_and_placement_envelopes() -> None:
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    obs_face = Observation.from_box(
        id="obs_face_speaker",
        kind="speaker_face",
        interval=RationalInterval.from_ms(0, 2_500),
        box=(0.25, 0.10, 0.75, 0.45),
        coordinate_space="output_norm",
        confidence=0.98,
        model_digest="yunet:v1",
        source_id="cam_a:v0",
    )
    obs_chart = Observation.from_box(
        id="obs_chart_slide",
        kind="graphic_or_chart",
        interval=RationalInterval.from_ms(0, 2_500),
        box=(0.10, 0.70, 0.90, 0.92),
        coordinate_space="output_norm",
        confidence=0.92,
        model_digest="ppocr_det:v1",
        source_id="cam_a:v0",
    )

    # Illegal dialogue overlap (> 250 ms) and invalid handle_in preceding media start.
    bad_audio_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(obs_face, obs_chart),
        span_uses=(
            SpanUse(
                id="a1",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(50, 2_050),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
                metadata={"handle_in_ms": 100},  # 50 - 100 < 0 -> invalid handle!
            ),
            SpanUse(
                id="a2",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(5_000, 7_000),
                dst_range=RationalInterval.from_ms(1_000, 3_000),  # 1000ms overlap > 250ms!
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    rep_audio = verify_editorial_plan(bad_audio_plan)
    assert not rep_audio.passed
    codes = {i.code for i in rep_audio.errors}
    assert "invalid_audio_handle" in codes
    assert "illegal_audio_overlap" in codes

    # Placement envelopes return exact colliding region IDs + explicit suppression/review decisions.
    clean_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(obs_face, obs_chart),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="dialogue",
                metadata={"handle_in_ms": 50},
            ),
            # Legal background music bed overlapping dialogue bus.
            SpanUse(
                id="a_music",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="music_bed",
                metadata={"gain_db": -22.0},
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    envelopes = (
        # Mandatory subtitle colliding with lower chart -> needs_review
        PlacementEnvelope(
            envelope_id="env_sub",
            kind="subtitle",
            dst_interval=RationalInterval.from_ms(0, 2_000),
            box_norm=(0.08, 0.72, 0.92, 0.88),
            mandatory=True,
        ),
        # Optional callout colliding with speaker face, not yet suppressed -> suppress
        PlacementEnvelope(
            envelope_id="env_card_unsuppressed",
            kind="callout",
            dst_interval=RationalInterval.from_ms(0, 2_000),
            box_norm=(0.20, 0.12, 0.80, 0.28),
            mandatory=False,
        ),
        # Optional callout colliding with speaker face, explicitly suppressed -> passes cleanly
        PlacementEnvelope(
            envelope_id="env_card_suppressed",
            kind="callout",
            dst_interval=RationalInterval.from_ms(0, 2_000),
            box_norm=(0.20, 0.12, 0.80, 0.28),
            mandatory=False,
            suppressed=True,
            suppression_reason="Collides with speaker face; suppressed per Section 3C",
        ),
        # Clear middle band -> approved
        PlacementEnvelope(
            envelope_id="env_clear",
            kind="callout",
            dst_interval=RationalInterval.from_ms(0, 2_000),
            box_norm=(0.10, 0.50, 0.90, 0.65),
            mandatory=False,
        ),
    )

    rep_place = verify_editorial_plan(clean_plan, placement_envelopes=envelopes)
    assert not rep_place.passed
    by_env = {r.envelope_id: r for r in rep_place.placement_results}
    assert by_env["env_sub"].colliding_region_ids == ("obs_chart_slide",)
    assert by_env["env_sub"].decision == "needs_review"
    assert by_env["env_card_unsuppressed"].colliding_region_ids == ("obs_face_speaker",)
    assert by_env["env_card_unsuppressed"].decision == "suppress"
    assert by_env["env_card_suppressed"].status == "suppressed"
    assert by_env["env_card_suppressed"].colliding_region_ids == ("obs_face_speaker",)
    assert by_env["env_clear"].status == "clear"
    assert by_env["env_clear"].colliding_region_ids == ()

    # When only suppressed + clear envelopes remain, verification passes and compiles cleanly.
    ok_bundle = compile_editorial_plan(
        clean_plan,
        placement_envelopes=(envelopes[2], envelopes[3]),
    )
    assert ok_bundle.verification.passed
    assert ok_bundle.qc_expectations.expected_audio_samples == 120_000
    assert ok_bundle.qc_expectations.expected_video_frames == 62 or (
        abs(ok_bundle.qc_expectations.expected_video_frames - 62.5) <= 1
    )


# ---------------------------------------------------------------------------
# 8. Read-only Core & V8 sidecar adapters (zero sidecar mutation)
# ---------------------------------------------------------------------------


def test_plan_from_v8_artifacts_readonly_and_compile_and_otio(tmp_path: Path) -> None:
    source_mp4 = tmp_path / "episode_01.mp4"
    source_mp4.write_bytes(b"HAWEDIT-MOCK-MP4-BYTES-0001")
    expected_sha = sha256_file(source_mp4)

    script = DirectorScript(
        clip_id="clip_01",
        hook_title_ckb="چیرۆکی سەرکەوتن",
        word_repairs=(
            WordRepair(
                word_index=1,
                original="تكنلۆجیا",
                repaired="تەکنەلۆژیا",
                reason="Sorani loanword orthography",
            ),
        ),
        cuts=(CutRegion(start_ms=1_500, end_ms=2_000, kind="silence", reason="dead air"),),
        camera_moves=(
            CameraMove(
                start_ms=0,
                end_ms=1_500,
                kind="punch_cut",
                scale_start=1.10,
                scale_end=1.10,
                reason="hook punch",
            ),
        ),
        caption_beats=(
            CaptionBeat(word_indices=(0, 1), power_word_index=1, accent_color="#FFE500"),
            CaptionBeat(word_indices=(2,), power_word_index=2, accent_color="#00E5FF"),
        ),
        visual_interrupts=(
            VisualInterrupt(start_ms=200, end_ms=1_200, text_ckb="خاڵی گرنگ", position="top"),
        ),
        cold_open_span_ms=(2_000, 3_000),
    )
    director_path = tmp_path / "clip_01.director.json"
    director_text = script.to_json(indent=2)
    director_path.write_text(director_text, encoding="utf-8")

    words_payload: dict[str, Any] = {
        "schema_version": 1,
        "clip_id": "clip_01",
        "duration_ms": 3_000,
        "fps": 29.97,
        "width": 1080,
        "height": 1920,
        "sub_engine": "skia",
        "style_preset": "viral_gold",
        "brand_accent_hex": "#FFE500",
        "cold_open_end_ms": None,
        "words": [
            {"idx": 0, "w": "ئەمڕۆ", "start_ms": 100, "end_ms": 600, "conf": 0.96},
            {"idx": 1, "w": "تەکنەلۆژیا", "start_ms": 700, "end_ms": 1_400, "conf": 0.94},
            {"idx": 2, "w": "دەگۆڕێت", "start_ms": 2_100, "end_ms": 2_900, "conf": 0.98},
        ],
    }
    words_path = tmp_path / "clip_01.words.json"
    words_text = json.dumps(words_payload, ensure_ascii=False, indent=2)
    words_path.write_text(words_text, encoding="utf-8")

    saliency_payload: dict[str, Any] = {
        "backends_used": ["tier0_yunet", "temporal_graphics"],
        "protected_regions": [
            {
                "region_id": "face_0",
                "kind": "speaker_face",
                "box": [0.30, 0.15, 0.70, 0.50],
                "importance": 0.95,
                "description": "speaker face",
                "start_ms": 0,
                "end_ms": 3_000,
            }
        ],
        "reaction_spans": [
            {
                "start_ms": 2_100,
                "end_ms": 2_800,
                "track_id": 1,
                "peak_energy": 0.82,
                "kind": "smile_reaction",
            }
        ],
        "emphasis_peaks_ms": [900],
        "pose_frame_count": 0,
    }
    saliency_path = tmp_path / "clip_01.saliency.json"
    saliency_path.write_text(json.dumps(saliency_payload, indent=2), encoding="utf-8")

    plan = plan_from_v8_artifacts(
        director_path,
        words_path,
        source_mp4,
        saliency_json_path=saliency_path,
    )

    # Read-only guarantee: original sidecars untouched byte-for-byte.
    assert director_path.read_text(encoding="utf-8") == director_text
    assert words_path.read_text(encoding="utf-8") == words_text
    assert all(s.asset_hash == expected_sha for s in plan.sources)

    # Invariant #1: base tokens preserve original canonical text; revision yields repaired text!
    assert plan.tokens[1].text == "تكنلۆجیا"
    assert plan.tokens[1].transcript_version == "v8_raw"
    effective = plan.effective_tokens()
    assert effective[1].text == "تەکنەلۆژیا"
    assert effective[1].transcript_version == "v8_repaired"

    # Observations loaded from saliency sidecar.
    assert {o.id for o in plan.observations} == {"face_0", "reaction_0"}

    # Plan verifies, compiles across Skia/ASS/HTML + DSP + QC, and roundtrips OTIO cleanly.
    bundle = compile_editorial_plan(plan)
    assert bundle.verification.passed
    assert len(bundle.skia_overlays) == len(bundle.ass_overlays) == len(bundle.html_overlays) >= 3
    assert any(item.text == "خاڵی گرنگ" for item in bundle.skia_overlays)
    assert bundle.qc_expectations.fps == _NTSC_FPS
    assert bundle.qc_expectations.required_source_hashes == (expected_sha,)

    otio = export_plan_to_otio_json(plan)
    rt = verify_otio_roundtrip(plan, otio)
    assert rt.passed, rt.issues


def test_plan_from_span_records_supports_assembly_spans_and_span_records() -> None:
    s1 = Sentence(
        words=(
            Word("یەکەم", 10_000, 10_500, 0.95),
            Word("ڕستە.", 10_600, 11_200, 0.95),
        ),
        complete=True,
    )
    s2 = Sentence(
        words=(
            Word("کۆتایی", 25_000, 25_600, 0.97),
            Word("گرنگە.", 25_700, 26_400, 0.97),
        ),
        complete=True,
    )
    asm_spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=25_000,
            source_out_ms=26_400,
            duration_ms=1_400,
            sentences=(s2,),
            role="cold_open",
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=10_000,
            source_out_ms=11_200,
            duration_ms=1_200,
            sentences=(s1,),
            role="body",
        ),
        AssemblySpan(
            span_index=2,
            source_in_ms=25_000,
            source_out_ms=26_400,
            duration_ms=1_400,
            sentences=(s2,),
            role="body",
        ),
    )

    plan = plan_from_span_records(
        asm_spans,
        asset_hash=_ASSET_A,
        source_id="ep01:v0",
        audio_source_id="ep01:a0",
        fps=_NTSC_FPS,
    )
    # Cold open overlapping body is automatically marked is_repeat=True and passes verification!
    assert any(su.role == "cold_open" and su.is_repeat for su in plan.span_uses)
    bundle = compile_editorial_plan(plan)
    assert bundle.verification.passed
    assert bundle.qc_expectations.expected_duration == RationalSeconds.from_ms(4_000)

    # Also test custom SpanRecord sequence with interval helpers.
    rec_plan = plan_from_span_records(
        (
            SpanRecord(source_in_ms=1_000, source_out_ms=3_000, role="body"),
            SpanRecord(source_in_ms=5_000, source_out_ms=7_500, role="body"),
        ),
        asset_hash=_ASSET_A,
        fps=RationalSeconds(25, 1),
    )
    assert verify_editorial_plan(rec_plan).passed
    sample_pairs = map_intervals_to_samples(
        [su.dst_range for su in rec_plan.span_uses if su.track == "audio"],
        sample_rate=48_000,
    )
    frame_pairs = map_intervals_to_frames(
        [su.dst_range for su in rec_plan.span_uses if su.track == "video"],
        fps=RationalSeconds(25, 1),
    )
    assert sample_pairs == ((0, 96_000), (96_000, 216_000))
    assert frame_pairs == ((0, 50), (50, 112))


def test_cross_cut_lj_cut_allowed_while_unanchored_video_and_bad_order_refused() -> None:
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    tokens = _make_sample_tokens()

    # Legal J-cut across edit point: seg2 audio enters 0.5s before seg2 video cuts in.
    lj_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v1",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a1",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="v2",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(20_000, 22_000),
                dst_range=RationalInterval.from_ms(2_500, 4_500),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a2",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(19_500, 22_000),
                dst_range=RationalInterval.from_ms(2_000, 4_500),
                track="audio",
                role="j_cut_lead",
            ),
        ),
        beats=(
            Beat(id="b1", purpose="setup", token_ids=("t0", "t1", "t2"), context_dependencies=()),
            Beat(id="b2", purpose="payoff", token_ids=("t3", "t4"), context_dependencies=("b1",)),
        ),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    assert verify_editorial_plan(lj_plan).passed

    # Compile determinism: identical plan produces byte-identical canonical bundle JSON.
    b1 = compile_editorial_plan(lj_plan)
    b2 = compile_editorial_plan(lj_plan)
    assert b1.to_canonical_json() == b2.to_canonical_json()

    # Reversed beat token order + uncovered token + video track overlap + unanchored video fail!
    broken_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v_overlap_1",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(60_000, 62_000),  # unanchored non-contemp
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="v_overlap_2",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(70_000, 72_000),
                dst_range=RationalInterval.from_ms(1_000, 3_000),  # primary video overlap!
                track="video",
                role="body",
            ),
            SpanUse(
                id="a_only_first",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(
            Beat(
                id="b_bad_order",
                purpose="setup",
                token_ids=("t2", "t0"),  # reversed relative to source/dst delivery!
                context_dependencies=(),
            ),
            Beat(
                id="b_missing",
                purpose="payoff",
                token_ids=("t3",),  # not covered by any audio SpanUse!
                context_dependencies=(),
            ),
        ),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    rep = verify_editorial_plan(broken_plan)
    assert not rep.passed
    codes = {i.code for i in rep.errors}
    assert "non_contemporaneous_video" in codes
    assert "video_track_overlap" in codes
    assert "unordered_token_coverage" in codes
    assert "uncovered_beat_token" in codes


def test_source_norm_observation_projection_and_multitrack_audio_otio_and_speed_ramp() -> None:
    sources = _make_base_sources(fps=RationalSeconds(25, 1), sample_rate=48_000)
    # Observation in source_norm at src [10s, 12s) projects to dst [0s, 2s) through v0!
    obs_src = Observation.from_box(
        id="src_face_0",
        kind="speaker_face",
        interval=RationalInterval.from_ms(10_000, 12_000),
        box=(0.20, 0.20, 0.80, 0.50),
        coordinate_space="source_norm",
        confidence=0.95,
        model_digest="yunet:v1",
        source_id="cam_a:v0",
    )
    # Short 50ms crossfade overlap on audio (legal <= 250ms) packs cleanly into A1 + A2 in OTIO,
    # and speed-ramped B-roll emits LinearTimeWarp.1 + OtioLossDeclaration.
    plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(obs_src,),
        span_uses=(
            SpanUse(
                id="v_main",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="v_broll_fast",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(30_000, 34_000),  # 4s src in 2s dst (2x speed)
                dst_range=RationalInterval.from_ms(2_000, 4_000),
                track="video",
                role="broll",
            ),
            SpanUse(
                id="a_seg1",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_050),
                dst_range=RationalInterval.from_ms(0, 2_050),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="a_seg2",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(20_000, 22_000),
                dst_range=RationalInterval.from_ms(2_000, 4_000),  # 50ms crossfade handle!
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    # Projected source_norm observation triggers placement collision at dst [0s, 2s).
    env = PlacementEnvelope(
        envelope_id="env_src_proj",
        kind="subtitle",
        dst_interval=RationalInterval.from_ms(500, 1_500),
        box_norm=(0.30, 0.30, 0.70, 0.45),
        mandatory=True,
    )
    rep = verify_editorial_plan(plan, placement_envelopes=(env,))
    assert not rep.passed
    assert rep.placement_results[0].colliding_region_ids == ("src_face_0",)
    assert rep.placement_results[0].decision == "needs_review"

    # Without colliding envelope, plan verifies and roundtrips OTIO with A1+A2 + LinearTimeWarp.1!
    assert verify_editorial_plan(plan).passed
    otio = export_plan_to_otio_json(plan)
    audio_tracks = [t for t in otio["tracks"]["children"] if t["kind"] == "Audio"]
    assert len(audio_tracks) == 2
    rt = verify_otio_roundtrip(plan, otio)
    assert rt.passed, rt.issues
    assert any(loss.effect_kind == "speed_ramp" for loss in rt.loss_declarations)


def test_strict_decision_propensities_and_json_security_rejections() -> None:
    with pytest.raises(ValueError, match="permitted_alternatives"):
        Decision(
            id="d_bad_choice",
            actual_choice="zoom_3x",
            permitted_alternatives=("locked", "punch_cut"),
            evidence_ids=(),
            constraints_version="v1",
        )
    with pytest.raises(ValueError, match="sum to 1.0"):
        Decision(
            id="d_bad_sum",
            actual_choice="locked",
            permitted_alternatives=("locked", "punch_cut"),
            evidence_ids=(),
            constraints_version="v1",
            assignment_probabilities={"locked": 0.4, "punch_cut": 0.4},
        )
    with pytest.raises(ValueError, match="positive assignment probability"):
        Decision(
            id="d_zero_chosen",
            actual_choice="locked",
            permitted_alternatives=("locked", "punch_cut"),
            evidence_ids=(),
            constraints_version="v1",
            assignment_probabilities={"locked": 0.0, "punch_cut": 1.0},
        )
    with pytest.raises(ValueError, match="duplicate JSON key"):
        EditorialPlan.from_json('{"plan_version": "1.0", "plan_version": "2.0"}')
    with pytest.raises(ValueError, match="Non-standard JSON numeric constant"):
        EditorialPlan.from_json('{"plan_version": "1.0", "x": NaN}')
    with pytest.raises(OtioAdapterError, match="Timeline.1"):
        import_otio_json({"OTIO_SCHEMA": "NotATimeline.1"})


# ---------------------------------------------------------------------------
# 9. Adversarial audit regression suite (roundtrip, security, invariants)
# ---------------------------------------------------------------------------


def test_audit_nonzero_start_pts_otio_roundtrip_and_negative_span_refusal() -> None:
    """Findings #1 & #2: non-zero start_pts roundtrips at 0 error; negative starts rejected."""
    start_pts = RationalSeconds(10, 1)
    v_tb = StreamTimebase(
        stream_id="ts:v0",
        pts_timebase=RationalSeconds(1, 90_000),
        start_pts=start_pts,
        cfr_fps=RationalSeconds(25, 1),
    )
    a_tb = StreamTimebase(
        stream_id="ts:a0",
        pts_timebase=RationalSeconds(1, 48_000),
        start_pts=start_pts,
        sample_rate=48_000,
    )
    sources = (
        Source(_ASSET_A, "ts:v0", v_tb.pts_map_hash(), "studio:ts", timebase=v_tb),
        Source(_ASSET_A, "ts:a0", a_tb.pts_map_hash(), "studio:ts", timebase=a_tb),
    )
    plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v_ts",
                source_id="ts:v0",
                src_range=RationalInterval.from_ms(12_000, 15_000),
                dst_range=RationalInterval.from_ms(0, 3_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a_ts",
                source_id="ts:a0",
                src_range=RationalInterval.from_ms(12_000, 15_000),
                dst_range=RationalInterval.from_ms(0, 3_000),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    otio = export_plan_to_otio_json(plan)
    rt = verify_otio_roundtrip(plan, otio)
    assert rt.passed, rt.issues
    assert rt.max_video_dst_error_frames == 0.0
    assert rt.max_video_src_error_frames == 0.0
    assert rt.max_audio_dst_error_samples == 0.0
    assert rt.max_audio_src_error_samples == 0.0

    # Negative dst_range.start, src_range.start, and Token.source_interval.start are refused.
    with pytest.raises(ValueError, match="dst_range.start"):
        SpanUse(
            id="neg_dst",
            source_id="ts:v0",
            src_range=RationalInterval.from_ms(10_000, 12_000),
            dst_range=RationalInterval(RationalSeconds(-1, 1), RationalSeconds(1, 1)),
            track="video",
            role="body",
        )
    with pytest.raises(ValueError, match="src_range.start"):
        SpanUse(
            id="neg_src",
            source_id="ts:v0",
            src_range=RationalInterval(RationalSeconds(-1, 1), RationalSeconds(1, 1)),
            dst_range=RationalInterval.from_ms(0, 2_000),
            track="video",
            role="body",
        )
    with pytest.raises(ValueError, match="source_interval.start"):
        Token(
            id="neg_tok",
            transcript_version="raw_v1",
            text="سڵاو",
            speaker="HOST",
            source_interval=RationalInterval(RationalSeconds(-1, 2), RationalSeconds(1, 2)),
        )


def test_audit_lj_cut_bypass_reaction_obs_kinds_and_context_closure_hardening() -> None:
    """Findings #3-#5: unanchored l_cut_hold, reaction obs kinds/empty, self-dep & phantom."""
    sources = _make_base_sources(fps=RationalSeconds(25, 1), include_cam_b=True)
    tokens = _make_sample_tokens()[:3]

    # Finding #3: standalone fabricated l_cut_hold at src=[500s, 502s) over [10s, 12s) refused!
    fake_lcut = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="v_fake_lcut",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(500_000, 502_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="l_cut_hold",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    assert any(
        i.code == "non_contemporaneous_video" for i in verify_editorial_plan(fake_lcut).errors
    )

    # Genuine split L-cut tail continuously attached to a contemporaneous body PASSES.
    real_split_lcut = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v_body",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="v_lcut_tail",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(12_000, 12_500),
                dst_range=RationalInterval.from_ms(2_000, 2_500),
                track="video",
                role="l_cut_hold",
            ),
            SpanUse(
                id="a_1",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
            ),
            SpanUse(
                id="a_2",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(20_000, 22_000),
                dst_range=RationalInterval.from_ms(2_000, 4_000),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    assert verify_editorial_plan(real_split_lcut).passed

    # Finding #4: reaction with empty obs or non-overlapping V8 head_nod fails; overlapping passes.
    def _reaction_plan(obs: tuple[Observation, ...]) -> EditorialPlan:
        return EditorialPlan(
            plan_version="1.0",
            sources=sources,
            tokens=tokens,
            revisions=(),
            observations=obs,
            span_uses=(
                SpanUse(
                    id="a0",
                    source_id="cam_a:a0",
                    src_range=RationalInterval.from_ms(10_000, 12_500),
                    dst_range=RationalInterval.from_ms(0, 2_500),
                    track="audio",
                    role="dialogue",
                ),
                SpanUse(
                    id="v_react",
                    source_id="cam_b:v0",
                    src_range=RationalInterval.from_ms(10_000, 12_500),
                    dst_range=RationalInterval.from_ms(0, 2_500),
                    track="video",
                    role="reaction_cutaway",
                ),
            ),
            beats=(),
            decisions=(),
            target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
            constraints_version="vnext.1",
        )

    assert any(
        i.code == "missing_reaction_camera_evidence"
        for i in verify_editorial_plan(_reaction_plan(())).errors
    )
    non_ov_head_nod = Observation(
        id="nod_late",
        kind="head_nod",
        interval=RationalInterval.from_ms(90_000, 95_000),
        polygon=(),
        coordinate_space="none",
        confidence=0.9,
        model_digest="saliency:tier0",
        source_id="cam_b:v0",
    )
    assert any(
        i.code == "missing_reaction_camera_evidence"
        for i in verify_editorial_plan(_reaction_plan((non_ov_head_nod,))).errors
    )
    ov_head_nod = Observation(
        id="nod_sync",
        kind="head_nod",
        interval=RationalInterval.from_ms(10_500, 12_000),
        polygon=(),
        coordinate_space="none",
        confidence=0.9,
        model_digest="saliency:tier0",
        source_id="cam_b:v0",
    )
    assert verify_editorial_plan(_reaction_plan((ov_head_nod,))).passed

    # Finding #5: self-dependency and empty tokenless phantom beat refused in context closure.
    phantom_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(
            Beat(id="phantom", purpose="setup", token_ids=(), context_dependencies=()),
            Beat(
                id="b1",
                purpose="claim",
                token_ids=("t0", "t1"),
                context_dependencies=("b1", "phantom"),
            ),
        ),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    phantom_rep = verify_editorial_plan(phantom_plan)
    assert not phantom_rep.passed
    dep_errs = [i for i in phantom_rep.errors if i.code == "missing_context_dependency"]
    assert len(dep_errs) == 2


def test_audit_polygon_boundary_touch_3way_video_overlap_and_signature_verify() -> None:
    """Findings #6, #7, #8: 0-area triangle touch clear, 3-way lane overlap, forged signature."""
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    tri_obs = Observation(
        id="tri_0",
        kind="graphic_or_chart",
        interval=RationalInterval.from_ms(0, 2_000),
        polygon=((0.0, 0.0), (1.0, 0.0), (0.0, 1.0)),
        coordinate_space="output_norm",
        confidence=0.95,
        model_digest="det:v1",
        source_id="cam_a:v0",
    )
    base_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(tri_obs,),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )

    # Finding #6: single-point touch at (0.5, 0.5) has 0 overlap area -> clear!
    touch_env = PlacementEnvelope(
        envelope_id="env_touch",
        kind="subtitle",
        dst_interval=RationalInterval.from_ms(0, 2_000),
        box_norm=(0.5, 0.5, 1.0, 1.0),
        mandatory=True,
    )
    assert verify_editorial_plan(base_plan, placement_envelopes=(touch_env,)).passed

    # Positive overlap area (0.4, 0.4, 1.0, 1.0) -> collides with tri_0!
    overlap_env = PlacementEnvelope(
        envelope_id="env_overlap",
        kind="subtitle",
        dst_interval=RationalInterval.from_ms(0, 2_000),
        box_norm=(0.4, 0.4, 1.0, 1.0),
        mandatory=True,
    )
    ov_rep = verify_editorial_plan(base_plan, placement_envelopes=(overlap_env,))
    assert not ov_rep.passed
    assert ov_rep.placement_results[0].colliding_region_ids == ("tri_0",)

    # Finding #7: 3-way video lane overlap flags BOTH v2 and v3 against v1!
    three_way = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v1",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(0, 10_000),
                dst_range=RationalInterval.from_ms(0, 10_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="v2",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(20_000, 21_000),
                dst_range=RationalInterval.from_ms(1_000, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="v3",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(30_000, 32_000),
                dst_range=RationalInterval.from_ms(3_000, 5_000),
                track="video",
                role="body",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    three_rep = verify_editorial_plan(three_way, require_contemporaneous_video=False)
    overlap_entities = {i.entity_id for i in three_rep.errors if i.code == "video_track_overlap"}
    assert overlap_entities == {"v2", "v3"}

    # Finding #8: forged sha256: signature refused; authentic signature passes!
    forged_plan = EditorialPlan(
        plan_version=base_plan.plan_version,
        sources=base_plan.sources,
        tokens=base_plan.tokens,
        revisions=base_plan.revisions,
        observations=base_plan.observations,
        span_uses=base_plan.span_uses,
        beats=base_plan.beats,
        decisions=base_plan.decisions,
        target_profile=base_plan.target_profile,
        constraints_version=base_plan.constraints_version,
        signature="sha256:" + "0" * 64,
    )
    assert any(
        i.code == "invalid_plan_signature" for i in verify_editorial_plan(forged_plan).errors
    )

    valid_signed = EditorialPlan(
        plan_version=base_plan.plan_version,
        sources=base_plan.sources,
        tokens=base_plan.tokens,
        revisions=base_plan.revisions,
        observations=base_plan.observations,
        span_uses=base_plan.span_uses,
        beats=base_plan.beats,
        decisions=base_plan.decisions,
        target_profile=base_plan.target_profile,
        constraints_version=base_plan.constraints_version,
        signature=f"sha256:{base_plan.plan_digest()}",
    )
    assert verify_editorial_plan(valid_signed).passed


def test_audit_compile_strictness_otio_error_wrapping_and_otio_cache_key(tmp_path: Path) -> None:
    """Findings #9-#11: dup keys, OOB beat idx, bool DSP meta, OtioAdapterError, cache key."""
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    tokens = _make_sample_tokens()[:3]

    # Finding #9c: bool gain_db / fade_in_ms refused fail-stop in compile_editorial_plan.
    for bad_meta in ({"gain_db": True}, {"fade_in_ms": True}, {"fade_out_ms": False}):
        bad_dsp = EditorialPlan(
            plan_version="1.0",
            sources=sources,
            tokens=(),
            revisions=(),
            observations=(),
            span_uses=(
                SpanUse(
                    id="a0",
                    source_id="cam_a:a0",
                    src_range=RationalInterval.from_ms(10_000, 12_000),
                    dst_range=RationalInterval.from_ms(0, 2_000),
                    track="audio",
                    role="dialogue",
                    metadata=bad_meta,
                ),
            ),
            beats=(),
            decisions=(),
            target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
            constraints_version="vnext.1",
        )
        with pytest.raises(ValueError):
            compile_editorial_plan(bad_dsp)

    # Finding #9a & #9b: duplicate keys in .director.json & OOB CaptionBeat word_indices refused.
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"MOCK-BYTES")
    words_p = tmp_path / "clip.words.json"
    words_p.write_text(
        json.dumps(
            {
                "clip_id": "c1",
                "duration_ms": 2_000,
                "fps": 25.0,
                "words": [{"idx": 0, "w": "سڵاو", "start_ms": 100, "end_ms": 500, "conf": 0.9}],
            }
        ),
        encoding="utf-8",
    )
    dup_dir = tmp_path / "dup.director.json"
    dup_dir.write_text(
        '{"clip_id":"a","clip_id":"evil","hook_title_ckb":"x"}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate JSON key"):
        plan_from_v8_artifacts(dup_dir, words_p, src_mp4)

    oob_dir = tmp_path / "oob.director.json"
    oob_dir.write_text(
        DirectorScript(
            clip_id="c1",
            hook_title_ckb="x",
            caption_beats=(CaptionBeat(word_indices=(0, 99)),),
        ).to_json(),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="out of bounds"):
        plan_from_v8_artifacts(oob_dir, words_p, src_mp4)

    # Finding #10: malformed OTIO time_scalar <= 0 and non-list tokens raise OtioAdapterError.
    good_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=tokens,
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(10_000, 12_500),
                dst_range=RationalInterval.from_ms(0, 2_500),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    otio_base = export_plan_to_otio_json(good_plan)

    bad_warp = copy.deepcopy(otio_base)
    bad_warp["tracks"]["children"][0]["children"][0]["effects"].append(
        {"OTIO_SCHEMA": "LinearTimeWarp.1", "time_scalar": -1.5}
    )
    with pytest.raises(OtioAdapterError, match="time_scalar"):
        import_otio_json(bad_warp)

    bad_tokens = copy.deepcopy(otio_base)
    bad_tokens["metadata"]["hawedit"]["tokens"] = "not-a-list"
    with pytest.raises(OtioAdapterError, match="tokens"):
        import_otio_json(bad_tokens)

    # Finding #11: TokenRevision invalidates otio_export cache key while style-only does NOT!
    revised_plan = EditorialPlan(
        plan_version=good_plan.plan_version,
        sources=good_plan.sources,
        tokens=good_plan.tokens,
        revisions=(
            TokenRevision(
                base_version="raw_v1",
                new_version="v2",
                token_map={"t2": "کوردستانی"},
                author="editor",
                reason="spelling",
            ),
        ),
        observations=good_plan.observations,
        span_uses=good_plan.span_uses,
        beats=good_plan.beats,
        decisions=good_plan.decisions,
        target_profile=good_plan.target_profile,
        constraints_version=good_plan.constraints_version,
    )
    assert good_plan.content_addressed_cache_key("otio_export") != (
        revised_plan.content_addressed_cache_key("otio_export")
    )
    assert good_plan.content_addressed_cache_key("otio_export", "style_a") == (
        good_plan.content_addressed_cache_key("otio_export", "style_b")
    )


# ---------------------------------------------------------------------------
# 10. Deep Audit #270/#271/#280 Regression Suite
# ---------------------------------------------------------------------------


def test_audit271_signature_malformed_and_uppercase_schemes_rejected() -> None:
    """#271 #1 (CRITICAL): Any non-sha256: / malformed / uppercase SHA256: signature must fail."""
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    base = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(0, 2_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(0, 2_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    digest = base.plan_digest()

    def _with_sig(sig: str) -> EditorialPlan:
        return EditorialPlan(
            plan_version=base.plan_version,
            sources=base.sources,
            tokens=base.tokens,
            revisions=base.revisions,
            observations=base.observations,
            span_uses=base.span_uses,
            beats=base.beats,
            decisions=base.decisions,
            target_profile=base.target_profile,
            constraints_version=base.constraints_version,
            signature=sig,
        )

    for bad_sig in (
        "forged",
        "SHA256:" + "0" * 64,
        "SHA256:" + digest,
        "sha256:" + "0" * 64,
        "sha256:short",
        "md5:" + "a" * 32,
        "0" * 64,
    ):
        rep = verify_editorial_plan(_with_sig(bad_sig))
        assert not rep.passed, f"Signature {bad_sig!r} must be rejected"
        assert any(i.code == "invalid_plan_signature" for i in rep.errors), bad_sig

    assert verify_editorial_plan(_with_sig(f"sha256:{digest}")).passed
    assert verify_editorial_plan(_with_sig(digest)).passed


def test_audit271_otio_roundtrip_unaligned_1x_warps_and_50_random_multitrack_fuzz() -> None:
    """#271 #3 (HIGH): Unaligned 1x/warped clips and 50/50 randomized plans stay <= 1 tick."""
    import random

    # Exact minimal repro #1: video 25fps src=[21ms,103ms), dst=[19ms,101ms) (previously 1.425f).
    src_25 = _make_base_sources(fps=RationalSeconds(25, 1), sample_rate=48_000)
    plan_v = EditorialPlan(
        plan_version="1.0",
        sources=src_25,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v_unaligned",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(21, 103),
                dst_range=RationalInterval.from_ms(19, 101),
                track="video",
                role="body",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    rt_v = verify_otio_roundtrip(plan_v, export_plan_to_otio_json(plan_v))
    assert rt_v.passed, rt_v.issues
    assert rt_v.max_video_dst_error_frames <= 1.0
    assert rt_v.max_video_src_error_frames <= 1.0

    # Exact minimal repro #2: audio 44.1kHz src=[6ms,18ms), dst=[4ms,16ms) (previously 1.200 smp).
    src_441 = _make_base_sources(fps=RationalSeconds(25, 1), sample_rate=44_100)
    plan_a = EditorialPlan(
        plan_version="1.0",
        sources=src_441,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="a_unaligned",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(6, 18),
                dst_range=RationalInterval.from_ms(4, 16),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 44_100},
        constraints_version="vnext.1",
    )
    rt_a = verify_otio_roundtrip(plan_a, export_plan_to_otio_json(plan_a))
    assert rt_a.passed, rt_a.issues
    assert rt_a.max_audio_dst_error_samples <= 1.0
    assert rt_a.max_audio_src_error_samples <= 1.0

    # 50/50 randomized multi-track plans (mixed fps, sample rates, gaps, warps, unaligned ms).
    rng = random.Random(20260271)
    fps_choices = (
        RationalSeconds(24, 1),
        RationalSeconds(25, 1),
        RationalSeconds(30_000, 1_001),
        RationalSeconds(30, 1),
        RationalSeconds(60, 1),
    )
    sr_choices = (44_100, 48_000)

    for trial in range(50):
        fps = fps_choices[trial % len(fps_choices)]
        sr = sr_choices[trial % len(sr_choices)]
        start_pts_ms = rng.choice((0, 0, 1_500, 10_000))
        v_tb = StreamTimebase(
            stream_id="cam_a:v0",
            pts_timebase=RationalSeconds(1, 90_000),
            start_pts=RationalSeconds.from_ms(start_pts_ms),
            cfr_fps=fps,
        )
        a_tb = StreamTimebase(
            stream_id="cam_a:a0",
            pts_timebase=RationalSeconds(1, sr),
            start_pts=RationalSeconds.from_ms(start_pts_ms),
            sample_rate=sr,
        )
        sources = (
            Source(_ASSET_A, "cam_a:v0", v_tb.pts_map_hash(), "studio:fuzz", timebase=v_tb),
            Source(_ASSET_A, "cam_a:a0", a_tb.pts_map_hash(), "studio:fuzz", timebase=a_tb),
        )
        spans: list[SpanUse] = []
        v_cursor = rng.randint(0, 150)
        a_cursor = rng.randint(0, 150)
        for k in range(rng.randint(2, 5)):
            dur_ms = rng.randint(85, 1_500)
            src_s = start_pts_ms + rng.randint(0, 10_000)
            warp_mult = rng.choice((1, 1, 1, 2)) if k % 2 == 1 else 1
            spans.append(
                SpanUse(
                    id=f"v_{trial}_{k}",
                    source_id="cam_a:v0",
                    src_range=RationalInterval.from_ms(src_s, src_s + dur_ms * warp_mult),
                    dst_range=RationalInterval.from_ms(v_cursor, v_cursor + dur_ms),
                    track="video",
                    role="broll" if warp_mult != 1 else "body",
                )
            )
            v_cursor += dur_ms + rng.randint(0, 120)

            a_dur_ms = rng.randint(15, 1_500)
            a_src_s = start_pts_ms + rng.randint(0, 10_000)
            spans.append(
                SpanUse(
                    id=f"a_{trial}_{k}",
                    source_id="cam_a:a0",
                    src_range=RationalInterval.from_ms(a_src_s, a_src_s + a_dur_ms),
                    dst_range=RationalInterval.from_ms(a_cursor, a_cursor + a_dur_ms),
                    track="audio",
                    role="dialogue",
                )
            )
            a_cursor += a_dur_ms + rng.randint(0, 80)

        fuzz_plan = EditorialPlan(
            plan_version="1.0",
            sources=sources,
            tokens=(),
            revisions=(),
            observations=(),
            span_uses=tuple(spans),
            beats=(),
            decisions=(),
            target_profile={"fps": fps.to_dict(), "sample_rate": sr},
            constraints_version="vnext.1",
        )
        rt = verify_otio_roundtrip(fuzz_plan, export_plan_to_otio_json(fuzz_plan))
        assert rt.passed, f"Fuzz trial {trial} failed: {rt.issues}"
        assert rt.max_video_dst_error_frames <= 1.0
        assert rt.max_video_src_error_frames <= 1.0
        assert rt.max_audio_dst_error_samples <= 1.0
        assert rt.max_audio_src_error_samples <= 1.0


def test_audit271_otio_unclipped_sources_stacked_warps_and_nonbool_is_repeat() -> None:
    """#271 #4 (HIGH) & #14 (MEDIUM): unclipped sources, stacked warps, strict bool is_repeat."""
    sources = _make_base_sources(fps=RationalSeconds(25, 1), sample_rate=48_000)
    # Token references cam_a:a0, while only cam_a:v0 has a Clip.2 SpanUse.
    unclipped_plan = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(
            Token(
                id="t0",
                transcript_version="raw_v1",
                text="سڵاو",
                speaker="HOST",
                source_interval=RationalInterval.from_ms(0, 500),
                source_id="cam_a:a0",
            ),
        ),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="v_only",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(0, 2_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    otio = export_plan_to_otio_json(unclipped_plan)
    imported = import_otio_json(otio)
    assert {s.stream_id for s in imported.plan.sources} == {"cam_a:v0", "cam_a:a0"}
    assert imported.plan.tokens[0].source_id == "cam_a:a0"

    # #271 #14a: Stacked LinearTimeWarp.1 effects multiply (2x * 2x = 4x) instead of overwriting.
    stacked = copy.deepcopy(otio)
    stacked["tracks"]["children"][0]["children"][0]["effects"] = [
        {"OTIO_SCHEMA": "LinearTimeWarp.1", "name": "w1", "time_scalar": 2.0},
        {"OTIO_SCHEMA": "LinearTimeWarp.1", "name": "w2", "time_scalar": 2.0},
    ]
    imp_stacked = import_otio_json(stacked)
    assert imp_stacked.plan.span_uses[0].speed_ratio == RationalSeconds(4, 1)

    # #271 #14b: String "false" in is_repeat fails loudly with OtioAdapterError (never -> True).
    bad_rep = copy.deepcopy(otio)
    bad_rep["tracks"]["children"][0]["children"][0]["metadata"]["hawedit"]["is_repeat"] = "false"
    with pytest.raises(OtioAdapterError, match="is_repeat"):
        import_otio_json(bad_rep)


def test_audit271_bowtie_polygon_collision_and_surrogates_and_timebase_validation() -> None:
    """#271 #5, #12, #13, #23, #24 regressions across verify, compile, source, plan, time."""
    from hawedit.editorial.time import DiscreteBoundaryMap

    # #271 #5 (HIGH): Self-intersecting bowtie & figure-8 polygons inside box MUST collide!
    sources = _make_base_sources(fps=RationalSeconds(25, 1))
    bowtie = Observation(
        id="obs_bowtie",
        kind="graphic_or_chart",
        interval=RationalInterval.from_ms(0, 2_000),
        polygon=((0.2, 0.2), (0.8, 0.8), (0.8, 0.2), (0.2, 0.8)),
        coordinate_space="output_norm",
        confidence=0.9,
        model_digest="det:v1",
        source_id="cam_a:v0",
    )
    fig8 = Observation(
        id="obs_fig8",
        kind="graphic_or_chart",
        interval=RationalInterval.from_ms(0, 2_000),
        polygon=(
            (0.2, 0.3),
            (0.8, 0.7),
            (0.8, 0.3),
            (0.2, 0.7),
            (0.1, 0.7),
            (0.1, 0.75),
            (0.2, 0.75),
        ),
        coordinate_space="output_norm",
        confidence=0.9,
        model_digest="det:v1",
        source_id="cam_a:v0",
    )
    plan_poly = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(bowtie, fig8),
        span_uses=(
            SpanUse(
                id="v0",
                source_id="cam_a:v0",
                src_range=RationalInterval.from_ms(0, 2_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="video",
                role="body",
            ),
            SpanUse(
                id="a0",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(0, 2_000),
                dst_range=RationalInterval.from_ms(0, 2_000),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    rep_bowtie = verify_editorial_plan(
        plan_poly,
        placement_envelopes=(
            PlacementEnvelope(
                envelope_id="env_full",
                kind="subtitle",
                dst_interval=RationalInterval.from_ms(0, 2_000),
                box_norm=(0.1, 0.1, 0.9, 0.9),
                mandatory=True,
            ),
        ),
    )
    assert not rep_bowtie.passed
    assert set(rep_bowtie.placement_results[0].colliding_region_ids) == {"obs_bowtie", "obs_fig8"}

    # Box strictly in the hollow top gap of the bowtie must stay clear!
    plan_bowtie_only = EditorialPlan(
        plan_version="1.0",
        sources=sources,
        tokens=(),
        revisions=(),
        observations=(bowtie,),
        span_uses=plan_poly.span_uses,
        beats=(),
        decisions=(),
        target_profile=plan_poly.target_profile,
        constraints_version="vnext.1",
    )
    rep_hollow = verify_editorial_plan(
        plan_bowtie_only,
        placement_envelopes=(
            PlacementEnvelope(
                envelope_id="env_hollow",
                kind="subtitle",
                dst_interval=RationalInterval.from_ms(0, 2_000),
                box_norm=(0.42, 0.21, 0.58, 0.28),
                mandatory=True,
            ),
        ),
    )
    assert rep_hollow.passed

    # #271 #12 (MEDIUM): compile_editorial_plan preserves start_pts & encoder_delay_samples
    # even when Source.timebase.sample_rate is None.
    no_sr_tb = StreamTimebase(
        stream_id="cam_a:a0",
        pts_timebase=RationalSeconds(1, 90_000),
        start_pts=RationalSeconds(1, 1),
        sample_rate=None,
        encoder_delay_samples=1_024,
    )
    src_no_sr = (
        sources[0],
        Source(_ASSET_A, "cam_a:a0", no_sr_tb.pts_map_hash(), "studio:ep01", timebase=no_sr_tb),
    )
    plan_delay = EditorialPlan(
        plan_version="1.0",
        sources=src_no_sr,
        tokens=(),
        revisions=(),
        observations=(),
        span_uses=(
            SpanUse(
                id="a_delay",
                source_id="cam_a:a0",
                src_range=RationalInterval.from_ms(1_000, 2_000),
                dst_range=RationalInterval.from_ms(0, 1_000),
                track="audio",
                role="dialogue",
            ),
        ),
        beats=(),
        decisions=(),
        target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
        constraints_version="vnext.1",
    )
    bundle_delay = compile_editorial_plan(plan_delay, require_contemporaneous_video=False)
    assert bundle_delay.dsp_splices[0].src_start_sample == 1_024
    assert bundle_delay.dsp_splices[0].src_end_sample == 49_024

    # #271 #13 (MEDIUM): Lone UTF-16 surrogates rejected across Token, DisplayNormalizationView,
    # SpanUse.metadata, and EditorialPlan.target_profile.
    with pytest.raises(ValueError, match="surrogate"):
        Token(
            id="t_bad",
            transcript_version="raw",
            text="\ud800",
            speaker=None,
            source_interval=RationalInterval.from_ms(0, 500),
        )
    with pytest.raises(ValueError, match="surrogate"):
        DisplayNormalizationView("\ud800", "\ud800", ((0, 1),))
    with pytest.raises(ValueError, match="surrogate"):
        DisplayNormalizationView.from_sorani_canonical("سڵاو\udfff")
    with pytest.raises(ValueError, match="surrogate"):
        SpanUse(
            id="v_sur",
            source_id="cam_a:v0",
            src_range=RationalInterval.from_ms(0, 1_000),
            dst_range=RationalInterval.from_ms(0, 1_000),
            track="video",
            role="body",
            metadata={"note": "\ud800"},
        )

    # #271 #23 (LOW): time.py rejects rate <= 0, NUL in stream_id, honors start_pts in VFR,
    # validates DiscreteBoundaryMap monotonicity/consistency.
    with pytest.raises(ValueError, match="positive"):
        RationalSeconds(1, 1).to_ticks_exact(0)
    with pytest.raises(ValueError, match="positive"):
        RationalSeconds(1, 1).to_ticks_rounded(-25)
    with pytest.raises(ValueError, match="positive"):
        RationalSeconds(1, 1).to_ticks_rounded(RationalSeconds(-1, 1))
    with pytest.raises(TypeError, match="rate"):
        RationalSeconds(1, 1).to_ticks_exact(True)
    with pytest.raises(ValueError, match="NUL"):
        StreamTimebase(
            stream_id="cam\x00a",
            pts_timebase=RationalSeconds(1, 1_000),
            start_pts=RationalSeconds.zero(),
        )
    vfr_offset_tb = StreamTimebase(
        stream_id="vfr_off",
        pts_timebase=RationalSeconds(1, 1_000),
        start_pts=RationalSeconds(10, 1),
        vfr_pts_ms=(0, 33, 67, 130),
    )
    vfr_res = map_rational_endpoints_to_frames(
        [RationalSeconds.from_ms(10_000), RationalSeconds.from_ms(10_067)],
        timebase=vfr_offset_tb,
    )
    assert vfr_res.endpoints == (0, 2)
    with pytest.raises(ValueError, match="precedes VFR PTS table"):
        map_rational_endpoints_to_frames([RationalSeconds.from_ms(9_999)], timebase=vfr_offset_tb)
    with pytest.raises(ValueError, match="monotonically non-decreasing"):
        DiscreteBoundaryMap(endpoints=(10, 5), durations=(-5,), unit="frames")
    with pytest.raises(ValueError, match="does not match"):
        DiscreteBoundaryMap(endpoints=(0, 10), durations=(9,), unit="frames")

    # #271 #24 (LOW): _extract_box_norm rejects inverted / OOB / bool box_norm.
    for bad_box in ([0.9, 0.9, 0.1, 0.1], [0.0, 0.0, 1.5, 0.5], [False, 0.1, 0.5, 0.5]):
        bad_box_plan = EditorialPlan(
            plan_version="1.0",
            sources=sources,
            tokens=(),
            revisions=(),
            observations=(),
            span_uses=(
                SpanUse(
                    id="gfx_bad",
                    source_id="cam_a:v0",
                    src_range=RationalInterval.from_ms(0, 1_000),
                    dst_range=RationalInterval.from_ms(0, 1_000),
                    track="graphic",
                    role="callout",
                    metadata={"text_ckb": "خاڵ", "box_norm": bad_box},
                ),
            ),
            beats=(),
            decisions=(),
            target_profile={"fps": {"num": 25, "den": 1}, "sample_rate": 48_000},
            constraints_version="vnext.1",
        )
        with pytest.raises(ValueError, match="box_norm"):
            compile_editorial_plan(bad_box_plan, require_contemporaneous_video=False)


def test_audit270_and_280_v8_artifacts_platform_revisions_conform_camera_context_confidential(
    tmp_path: Path,
) -> None:
    """#270 #1/#2/#3/#9 & #280 #2: platform, chained revisions, conform, camera_plan, deps, conf."""
    source_mp4 = tmp_path / "secret_episode_09.mp4"
    source_mp4.write_bytes(b"RAW-EPISODE-MP4-BYTES")

    script = DirectorScript(
        clip_id="clip_vnext",
        hook_title_ckb="گرنگترین خاڵ",
        caption_beats=(
            CaptionBeat(word_indices=(0, 1), power_word_index=1, accent_color="#FFE500"),
            CaptionBeat(word_indices=(2,), power_word_index=2, accent_color="#00E5FF"),
        ),
    )
    director_path = tmp_path / "clip_vnext.director.json"
    director_path.write_text(script.to_json(indent=2), encoding="utf-8")

    # Conformed multi-span clip from raw episode [60s..65s] + [70s..76s] (11s total), with
    # platform_profile="tiktok", chained revision_history (v8_director -> remux_subs), and speakers.
    words_payload: dict[str, Any] = {
        "schema_version": 1,
        "clip_id": "clip_vnext",
        "duration_ms": 11_000,
        "clip_in_ms": 60_000,
        "clip_out_ms": 76_000,
        "source_duration_ms": 120_000,
        "retained_intervals_ms": [[60_000, 65_000], [70_000, 76_000]],
        "source_name": "secret_episode_09.mp4",
        "platform_profile": "tiktok",
        "fps": 25.0,
        "width": 1080,
        "height": 1920,
        "revision_history": [
            {
                "author": "v8_director",
                "reason": "orthography pass",
                "repairs": [
                    {
                        "word_index": 1,
                        "original": "تكنلۆجیا",
                        "repaired": "تەکنەلۆژیا",
                        "reason": "loanword",
                    }
                ],
            },
            {
                "author": "remux_subs",
                "reason": "human editor correction",
                "repairs": [
                    {
                        "word_index": 1,
                        "original": "تەکنەلۆژیا",
                        "repaired": "تەکنۆلۆژیا",
                        "reason": "human_fix",
                    },
                    {
                        "word_index": 2,
                        "original": "گەورە",
                        "repaired": "مەزن",
                        "reason": "human_fix",
                    },
                ],
            },
        ],
        "words": [
            {
                "idx": 0,
                "w": "ئەمڕۆ",
                "start_ms": 500,
                "end_ms": 1_200,
                "conf": 0.98,
                "speaker": "HOST",
            },
            {
                "idx": 1,
                "w": "تەکنۆلۆژیا",
                "start_ms": 1_400,
                "end_ms": 2_200,
                "conf": 0.96,
                "speaker": "HOST",
            },
            {
                "idx": 2,
                "w": "مەزن",
                "start_ms": 6_000,
                "end_ms": 7_000,
                "conf": 0.99,
                "speaker": "GUEST",
            },
        ],
    }
    words_path = tmp_path / "clip_vnext.words.json"
    words_path.write_text(json.dumps(words_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    saliency_path = tmp_path / "clip_vnext.saliency.json"
    saliency_path.write_text(
        json.dumps(
            {
                "backends_used": ["tier0"],
                "protected_regions": [],
                "reaction_spans": [
                    {
                        "start_ms": 5_200,
                        "end_ms": 6_800,
                        "track_id": 2,
                        "peak_energy": 0.88,
                        "kind": "smile_reaction",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    camera_plan_path = tmp_path / "clip_vnext.camera_plan.json"
    camera_plan_path.write_text(
        json.dumps(
            {
                "duration_ms": 11_000,
                "decision_log": [
                    {
                        "shot_index": 0,
                        "start_ms": 0,
                        "end_ms": 5_000,
                        "chosen_camera_id": "cam_host_cu",
                        "chosen_track_id": "1",
                        "chosen_scale": "closeup",
                        "cut_type": "straight",
                        "feasible_alternatives": [
                            {"camera_id": "cam_host_cu", "track_id": "1", "scale": "closeup"},
                            {"camera_id": "cam_wide", "track_id": "wide", "scale": "wide"},
                        ],
                    },
                    {
                        "shot_index": 1,
                        "start_ms": 5_000,
                        "end_ms": 11_000,
                        "chosen_camera_id": "cam_guest_rx",
                        "chosen_track_id": "2",
                        "chosen_scale": "medium",
                        "cut_type": "j_cut",
                        "feasible_alternatives": [
                            {"camera_id": "cam_guest_rx", "track_id": "2", "scale": "medium"},
                            {"camera_id": "cam_host_cu", "track_id": "1", "scale": "closeup"},
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    plan = plan_from_v8_artifacts(
        director_path,
        words_path,
        source_mp4,
        saliency_json_path=saliency_path,
        camera_plan_json_path=camera_plan_path,
        context_dependencies_by_beat={"beat_1": ("beat_0",)},
        confidential=True,
    )

    # 1. Platform profile honored directly.
    assert plan.target_profile["platform"] == "tiktok"

    # 2. Confidential mode strips host directory paths from all source URIs (and OTIO!).
    for src in plan.sources:
        assert src.uri == "file://secret_episode_09.mp4"
        assert str(tmp_path) not in (src.uri or "")

    # 3. Chained TokenRevision keeps canonical tokens immutable, authors distinct, & display view.
    assert len(plan.revisions) == 2
    assert plan.revisions[0].author == "v8_director"
    assert plan.revisions[0].base_version == "v8_raw"
    assert plan.revisions[1].author == "remux_subs"
    assert plan.revisions[1].base_version == plan.revisions[0].new_version
    assert [t.text for t in plan.tokens] == ["ئەمڕۆ", "تكنلۆجیا", "گەورە"]
    assert [t.speaker for t in plan.tokens] == ["HOST", "HOST", "GUEST"]
    assert [t.text for t in plan.effective_tokens()] == ["ئەمڕۆ", "تەکنۆلۆژیا", "مەزن"]
    assert plan.display_views[0].canonical_text == "ئەمڕۆ تكنلۆجیا گەورە"
    assert plan.display_views[0].display_text == "ئەمڕۆ تەکنۆلۆژیا مەزن"

    # 4. Conformed multi-span source timecodes map to real raw episode clock [60..65s], [70..76s]!
    v_spans = [su for su in plan.span_uses if su.track == "video"]
    assert len(v_spans) == 2
    assert v_spans[0].src_range == RationalInterval.from_ms(60_000, 65_000)
    assert v_spans[0].dst_range == RationalInterval.from_ms(0, 5_000)
    assert v_spans[1].src_range == RationalInterval.from_ms(70_000, 76_000)
    assert v_spans[1].dst_range == RationalInterval.from_ms(5_000, 11_000)
    # Token 2 (clip dst 6000..7000) conforms to raw episode 71000..72000!
    assert plan.tokens[2].source_interval == RationalInterval.from_ms(71_000, 72_000)

    # 5. Camera plan decisions & context dependencies populated and verified!
    dec_by_id = {d.id: d for d in plan.decisions}
    assert "camera_shot_0" in dec_by_id and "camera_shot_1" in dec_by_id
    assert dec_by_id["camera_shot_1"].actual_choice == "cam_guest_rx"
    assert set(dec_by_id["camera_shot_1"].permitted_alternatives) == {"cam_guest_rx", "cam_host_cu"}
    assert "reaction_0" in dec_by_id["camera_shot_1"].evidence_ids
    assert plan.beats[1].context_dependencies == ("beat_0",)

    rep = verify_editorial_plan(plan)
    assert rep.passed, rep.issues
    otio = export_plan_to_otio_json(plan)
    assert str(tmp_path) not in json.dumps(otio, ensure_ascii=False)
    rt = verify_otio_roundtrip(plan, otio)
    assert rt.passed, rt.issues

    # Unsatisfied context dependency triggers missing_context_dependency in verify_editorial_plan!
    plan_missing_dep = plan_from_v8_artifacts(
        director_path,
        words_path,
        source_mp4,
        context_dependencies_by_beat={"beat_1": ("unspoken_premise_id",)},
    )
    rep_missing = verify_editorial_plan(plan_missing_dep)
    assert not rep_missing.passed
    assert any(i.code == "missing_context_dependency" for i in rep_missing.errors)

    # Invalid platform_profile in words.json fails fast!
    bad_plat_path = tmp_path / "bad_plat.words.json"
    bad_plat_payload = dict(words_payload, platform_profile="snapchat_invalid")
    bad_plat_path.write_text(json.dumps(bad_plat_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="platform_profile"):
        plan_from_v8_artifacts(director_path, bad_plat_path, source_mp4)
