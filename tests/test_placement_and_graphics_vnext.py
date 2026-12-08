"""Exhaustive unit and ablation tests for HawEdit vNext §3C & §3D.

Covers:
- ``hawedit.placement_optimizer`` (Section 3C): polygon projection & uncertainty dilation
  ablation, temporal coupling DP smoothness ablation, platform UI exclusion profiles
  (Reels/TikTok/Shorts/generic), mandatory-subtitle alternate-crop recovery & ``needs_review``
  colliding-ID reporting, optional-card suppression reasons, minimum reading size, and Kurdish
  Invariant #1 immutability.
- ``hawedit.grounded_graphics`` (Section 3D): WCAG 2.1 contrast enforcement, numeric chart
  contract suppression, comparison card comparability/unit checks, pointer callout
  contemporaneous track checks, quote highlight Invariant #1 strict immutability, RTL layout
  safety, source-number verification across Sorani/Arabic/Western digits, and paired
  ``clean_arm`` / ``annotated_arm`` / ``placebo_arm`` generation.
"""

from __future__ import annotations

import json
import math

import pytest

from hawedit.grounded_graphics import (
    WCAG_BODY_MIN_CONTRAST,
    WCAG_LARGE_HERO_MIN_CONTRAST,
    BrandContrastError,
    BrandPalette,
    ComparisonCardSpec,
    GraphicProposal,
    GroundedGraphicsError,
    NumericChartSpec,
    PointerCalloutSpec,
    QuoteHighlightSpec,
    QuoteImmutabilityError,
    SourceToken,
    TrackedObjectObservation,
    _select_placebo_interval,
    compile_grounded_graphics,
    extract_source_numbers,
    validate_rtl_text_safety,
    verify_numeric_marks_match_source,
    wcag_contrast_ratio,
)
from hawedit.placement_optimizer import (
    PLATFORM_UI_EXCLUSIONS,
    CandidateCrop,
    OverlayRequest,
    PlacementOptimizerError,
    PlatformProfile,
    TrackedPolygonObstacle,
    obstacles_from_protected_regions,
    optimize_spatial_temporal_placement,
    project_polygon_to_crop,
)
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind


def _box_intersects(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    eps: float = 1e-6,
) -> bool:
    return not (
        a[2] <= b[0] + eps or b[2] <= a[0] + eps or a[3] <= b[1] + eps or b[3] <= a[1] + eps
    )


def _poly_area(poly: tuple[tuple[float, float], ...]) -> float:
    if len(poly) < 3:
        return 0.0
    total = 0.0
    for idx, (x0, y0) in enumerate(poly):
        x1, y1 = poly[(idx + 1) % len(poly)]
        total += x0 * y1 - x1 * y0
    return abs(total) * 0.5


def _valid_palette() -> BrandPalette:
    return BrandPalette(
        version="hawedit-vnext-1",
        bg_hex="#0B0F1A",
        fg_hex="#F8FAFC",
        accent_hex="#F59E0B",
    )


# =============================================================================
# Section 3C — Placement & Framing Optimizer Tests
# =============================================================================


class TestPolygonProjectionAndDilation:
    def test_project_polygon_exact_mapping_and_method_parity(self) -> None:
        crop = CandidateCrop("center", 0.25, 0.0, 0.75, 1.0, crop_cost=0.0)
        src_poly = ((0.35, 0.20), (0.65, 0.20), (0.65, 0.40), (0.35, 0.40))

        projected = project_polygon_to_crop(
            src_poly, crop, tracking_error_norm=0.0, dilate_uncertainty=True
        )
        via_method = crop.project_polygon_to_crop(
            src_poly, tracking_error_norm=0.0, dilate_uncertainty=True
        )
        assert projected == via_method
        xs = [p[0] for p in projected]
        ys = [p[1] for p in projected]
        assert math.isclose(min(xs), 0.20, abs_tol=1e-6)
        assert math.isclose(max(xs), 0.80, abs_tol=1e-6)
        assert math.isclose(min(ys), 0.20, abs_tol=1e-6)
        assert math.isclose(max(ys), 0.40, abs_tol=1e-6)

    def test_uncertainty_dilation_ablation_expands_polygon_and_catches_border_bleed(self) -> None:
        crop = CandidateCrop("center", 0.25, 0.0, 0.75, 1.0, crop_cost=0.0)
        # Triangle inside crop.
        tri = ((0.40, 0.30), (0.60, 0.30), (0.50, 0.50))
        no_dil = project_polygon_to_crop(
            tri, crop, tracking_error_norm=0.02, dilate_uncertainty=False
        )
        with_dil = project_polygon_to_crop(
            tri, crop, tracking_error_norm=0.02, dilate_uncertainty=True
        )
        assert _poly_area(with_dil) > _poly_area(no_dil) * 1.4

        # Obstacle sits just outside the crop's right border (x in [0.76, 0.85]).
        border_obs = ((0.76, 0.40), (0.85, 0.40), (0.85, 0.60), (0.76, 0.60))
        clipped_no_dil = project_polygon_to_crop(
            border_obs, crop, tracking_error_norm=0.02, dilate_uncertainty=False
        )
        clipped_with_dil = project_polygon_to_crop(
            border_obs, crop, tracking_error_norm=0.02, dilate_uncertainty=True
        )
        assert clipped_no_dil == ()
        assert len(clipped_with_dil) >= 3
        assert min(p[0] for p in clipped_with_dil) < 1.0

    def test_uncertainty_dilation_ablation_changes_optimizer_placement(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        # Undilated obstacle ends at y=0.63 -> gap [0.63, 0.80] has height 0.17, giving a
        # 0.10-tall subtitle comfortable >=0.035 clearance in its preferred lower band.
        # Once dilated by tracking_error_norm=0.07, obstacle reaches y=0.70 -> lower gap
        # collapses to [0.70, 0.80] (zero safety margin), forcing relocation above y=0.48!
        obs = TrackedPolygonObstacle.from_box(
            "demo_hand",
            "demonstration",
            0,
            4000,
            (0.05, 0.55, 0.95, 0.63),
            tracking_error_norm=0.07,
        )
        sub = OverlayRequest(
            overlay_id="sub_1",
            kind="subtitle",
            start_ms=0,
            end_ms=4000,
            width_norm=0.70,
            height_norm=0.10,
            mandatory=True,
            canonical_text="ئەمە تاقیکردنەوەیە",
        )

        res_undilated = optimize_spatial_temporal_placement(
            [sub], [obs], [crop], platform="reels", dilate_uncertainty=False
        )
        res_dilated = optimize_spatial_temporal_placement(
            [sub], [obs], [crop], platform="reels", dilate_uncertainty=True
        )
        d_undil = res_undilated.decision_for("sub_1")
        d_dil = res_dilated.decision_for("sub_1")
        assert d_undil.status == "placed"
        assert d_dil.status == "placed"
        assert d_undil.box_norm is not None and d_dil.box_norm is not None
        # Undilated stays in bottom safe band (~0.665), while dilated moves above the obstacle!
        assert d_undil.box_norm[1] >= 0.65
        assert d_dil.box_norm[3] <= 0.48 + 1e-6

    def test_protected_content_region_adapter_compatibility(self) -> None:
        region = ProtectedContentRegion(
            region_id="face_01",
            kind=ProtectedRegionKind.SPEAKER_FACE,
            box=(0.25, 0.15, 0.75, 0.45),
            start_ms=None,
            end_ms=None,
        )
        converted = obstacles_from_protected_regions(
            [region], default_duration_ms=5000, tracking_error_norm=0.02
        )
        assert len(converted) == 1
        assert converted[0].obstacle_id == "face_01"
        assert converted[0].kind == "speaker_face"
        assert converted[0].start_ms == 0
        assert converted[0].end_ms == 5000
        assert converted[0].tracking_error_norm == 0.02


class TestPlatformUiExclusions:
    @pytest.mark.parametrize("platform", ["reels", "tiktok", "shorts", "generic"])
    def test_all_platform_profiles_avoid_ui_chrome(self, platform: PlatformProfile) -> None:
        assert len(PLATFORM_UI_EXCLUSIONS[platform]) == 3
        crop = CandidateCrop("primary", 0.0, 0.0, 1.0, 1.0)
        overlays = [
            OverlayRequest(
                overlay_id="sub_bottom",
                kind="subtitle",
                start_ms=0,
                end_ms=3000,
                width_norm=0.72,
                height_norm=0.10,
                mandatory=True,
                canonical_text="سڵاو لە هەمووان",
            ),
            OverlayRequest(
                overlay_id="hook_top",
                kind="hook_banner",
                start_ms=0,
                end_ms=2000,
                width_norm=0.70,
                height_norm=0.08,
                mandatory=False,
            ),
        ]
        res = optimize_spatial_temporal_placement(overlays, [], [crop], platform=platform)
        assert res.placed_count == 2
        assert res.review_count == 0
        for dec in res.decisions:
            assert dec.box_norm is not None
            for ui in PLATFORM_UI_EXCLUSIONS[platform]:
                assert not _box_intersects(dec.box_norm, ui.box), (
                    f"{dec.overlay_id} box {dec.box_norm} collided with {ui.zone_id} {ui.box}"
                )

    def test_wide_subtitle_escapes_right_engagement_rail(self) -> None:
        crop = CandidateCrop("primary", 0.0, 0.0, 1.0, 1.0)
        # Width 0.88 cannot fit beside Reels right rail (x0=0.84, y in [0.45, 0.85]).
        wide_sub = OverlayRequest(
            overlay_id="wide_sub",
            kind="subtitle",
            start_ms=0,
            end_ms=2500,
            width_norm=0.88,
            height_norm=0.10,
            mandatory=True,
            canonical_text="ڕستەیەکی درێژی کوردی سۆرانی",
        )
        res = optimize_spatial_temporal_placement([wide_sub], [], [crop], platform="reels")
        dec = res.decision_for("wide_sub")
        assert dec.status == "placed"
        assert dec.box_norm is not None
        assert dec.box_norm[3] <= 0.45 + 1e-6
        for ui in PLATFORM_UI_EXCLUSIONS["reels"]:
            assert not _box_intersects(dec.box_norm, ui.box)

    def test_tiktok_bottom_chrome_stricter_than_generic(self) -> None:
        crop = CandidateCrop("primary", 0.0, 0.0, 1.0, 1.0)
        sub = OverlayRequest(
            overlay_id="sub_1",
            kind="subtitle",
            start_ms=0,
            end_ms=2000,
            width_norm=0.68,
            height_norm=0.10,
            mandatory=True,
            canonical_text="تاقی",
        )
        res_tiktok = optimize_spatial_temporal_placement([sub], [], [crop], platform="tiktok")
        res_generic = optimize_spatial_temporal_placement([sub], [], [crop], platform="generic")
        tiktok_box = res_tiktok.decision_for("sub_1").box_norm
        generic_box = res_generic.decision_for("sub_1").box_norm
        assert tiktok_box is not None and generic_box is not None
        assert tiktok_box[3] <= 0.78 + 1e-6
        assert generic_box[3] <= 0.88 + 1e-6


class TestTemporalCouplingAndCropRecovery:
    def test_temporal_coupling_ablation_eliminates_ping_pong_jumping(self) -> None:
        crop = CandidateCrop("primary", 0.0, 0.0, 1.0, 1.0)
        overlays = [
            OverlayRequest(
                overlay_id=f"sub_{i}",
                kind="subtitle",
                start_ms=i * 2000,
                end_ms=(i + 1) * 2000,
                width_norm=0.70,
                height_norm=0.09,
                mandatory=True,
                canonical_text=f"بەشی {i}",
            )
            for i in range(4)
        ]
        # Event 0 & 2 & 3 have clear bottom & upper bands; Event 1 blocks the lower half,
        # forcing Event 1 upward, while a small upper-edge obstacle keeps upper clearance
        # safely above cap (>= 0.035) yet slightly below bottom clearance so uncoupled mode
        # ping-pongs back and forth whereas Viterbi DP stays smoothly in one band.
        obstacles = [
            TrackedPolygonObstacle.from_box(
                "lower_chart", "graphic_or_chart", 2000, 4000, (0.02, 0.45, 0.98, 0.80)
            ),
            TrackedPolygonObstacle.from_box(
                "small_badge", "source_on_screen_text", 0, 8000, (0.02, 0.11, 0.98, 0.16)
            ),
        ]

        uncoupled = optimize_spatial_temporal_placement(
            overlays, obstacles, [crop], platform="reels", temporal_coupling=False
        )
        coupled = optimize_spatial_temporal_placement(
            overlays, obstacles, [crop], platform="reels", temporal_coupling=True
        )
        assert uncoupled.placed_count == 4
        assert coupled.placed_count == 4
        assert coupled.total_movement_cost < uncoupled.total_movement_cost
        assert coupled.total_movement_cost == pytest.approx(0.0, abs=1e-6)
        # All coupled subtitles remain on one smooth constant Y-band across all 4 events.
        y_vals = [d.box_norm[1] for d in coupled.decisions if d.box_norm is not None]
        assert max(y_vals) - min(y_vals) < 1e-4

    def test_mandatory_subtitle_recovers_via_verified_alternate_crop(self) -> None:
        # Primary crop [0.0, 0.5] is completely covered by a full-height slide obstacle;
        # verified alternate crop [0.5, 1.0] shifts to the speaker with clear subtitle space.
        primary = CandidateCrop("crop_primary", 0.0, 0.0, 0.5, 1.0, crop_cost=0.0)
        alt = CandidateCrop("crop_alt_speaker", 0.5, 0.0, 1.0, 1.0, crop_cost=0.4)
        slide_left = TrackedPolygonObstacle.from_box(
            "left_slide", "graphic_or_chart", 0, 3000, (0.01, 0.10, 0.49, 0.82)
        )
        sub = OverlayRequest(
            overlay_id="sub_mandatory",
            kind="subtitle",
            start_ms=0,
            end_ms=3000,
            width_norm=0.72,
            height_norm=0.10,
            mandatory=True,
            canonical_text="دەقی ڕەسەن ناگۆڕدرێت",
        )

        # Confirm primary alone fails to needs_review.
        res_primary_only = optimize_spatial_temporal_placement(
            [sub], [slide_left], [primary], platform="reels"
        )
        assert res_primary_only.review_count == 1
        assert res_primary_only.decision_for("sub_mandatory").status == "needs_review"

        # With alternate crop available, optimizer recovers cleanly!
        res_with_alt = optimize_spatial_temporal_placement(
            [sub], [slide_left], [primary, alt], platform="reels"
        )
        dec = res_with_alt.decision_for("sub_mandatory")
        assert dec.status == "placed"
        assert dec.crop_id == "crop_alt_speaker"
        assert dec.used_alternate_crop is True
        assert res_with_alt.review_count == 0
        assert res_with_alt.worst_uninterrupted_overlap_ms == 0
        assert dec.canonical_text == "دەقی ڕەسەن ناگۆڕدرێت"
        assert dec.font_px == 36

    def test_primary_crop_preferred_when_already_clear(self) -> None:
        primary = CandidateCrop("crop_primary", 0.0, 0.0, 0.5, 1.0, crop_cost=0.0)
        alt = CandidateCrop("crop_alt", 0.5, 0.0, 1.0, 1.0, crop_cost=0.5)
        sub = OverlayRequest(
            overlay_id="sub_1",
            kind="subtitle",
            start_ms=0,
            end_ms=2000,
            width_norm=0.70,
            height_norm=0.10,
            mandatory=True,
            canonical_text="سڵاو",
        )
        res = optimize_spatial_temporal_placement([sub], [], [primary, alt], platform="reels")
        dec = res.decision_for("sub_1")
        assert dec.status == "placed"
        assert dec.crop_id == "crop_primary"
        assert dec.used_alternate_crop is False
        assert res.total_crop_cost == 0.0

    def test_unresolvable_mandatory_subtitle_marks_needs_review_and_preserves_invariants(
        self,
    ) -> None:
        crops = [
            CandidateCrop("crop_a", 0.0, 0.0, 0.5, 1.0, crop_cost=0.0),
            CandidateCrop("crop_b", 0.5, 0.0, 1.0, 1.0, crop_cost=0.3),
        ]
        # Two separate obstacles covering top-mid and mid-bottom across the full source width.
        obs_top = TrackedPolygonObstacle.from_box(
            "speaker_face_top", "speaker_face", 0, 5000, (0.0, 0.10, 1.0, 0.50)
        )
        obs_bot = TrackedPolygonObstacle.from_box(
            "burned_chart_bot", "graphic_or_chart", 0, 5000, (0.0, 0.48, 1.0, 0.85)
        )
        sub1 = OverlayRequest(
            overlay_id="sub_1",
            kind="subtitle",
            start_ms=0,
            end_ms=2000,
            width_norm=0.74,
            height_norm=0.10,
            mandatory=True,
            min_font_px=42,
            canonical_text="ئەم قسەیە نابێت بشێوێنرێت",
        )
        sub2 = OverlayRequest(
            overlay_id="sub_2",
            kind="subtitle",
            start_ms=2000,
            end_ms=4500,
            width_norm=0.74,
            height_norm=0.10,
            mandatory=True,
            min_font_px=42,
            canonical_text="بەردەوامی ڕستەکە",
        )

        res = optimize_spatial_temporal_placement(
            [sub1, sub2], [obs_top, obs_bot], crops, platform="reels"
        )
        assert res.review_count == 2
        assert res.placed_count == 0
        # Contiguous [0, 2000] + [2000, 4500] merge to 4500 ms uninterrupted overlap.
        assert res.worst_uninterrupted_overlap_ms == 4500

        for sub in (sub1, sub2):
            dec = res.decision_for(sub.overlay_id)
            assert dec.status == "needs_review"
            assert "speaker_face_top" in dec.colliding_obstacle_ids
            assert "burned_chart_bot" in dec.colliding_obstacle_ids
            assert dec.font_px == 42
            assert dec.canonical_text == sub.canonical_text

    def test_optional_card_suppressed_with_reason_and_colliding_ids(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        obs = TrackedPolygonObstacle.from_box(
            "fullscreen_demo", "demonstration", 0, 4000, (0.0, 0.10, 1.0, 0.82)
        )
        card = OverlayRequest(
            overlay_id="card_1",
            kind="card",
            start_ms=500,
            end_ms=3000,
            width_norm=0.70,
            height_norm=0.14,
            mandatory=False,
        )
        res = optimize_spatial_temporal_placement([card], [obs], [crop], platform="reels")
        dec = res.decision_for("card_1")
        assert dec.status == "suppressed"
        assert dec.box_norm is None
        assert dec.crop_id is None
        assert dec.suppression_reason == "all_placements_occluded"
        assert "fullscreen_demo" in dec.colliding_obstacle_ids
        assert res.suppressed_count == 1
        assert res.review_count == 0
        assert res.worst_uninterrupted_overlap_ms == 0

    def test_optional_card_avoids_placed_mandatory_subtitle(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        sub = OverlayRequest(
            overlay_id="sub_1",
            kind="subtitle",
            start_ms=0,
            end_ms=4000,
            width_norm=0.72,
            height_norm=0.10,
            mandatory=True,
            canonical_text="کوردی سۆرانی",
        )
        card = OverlayRequest(
            overlay_id="card_1",
            kind="card",
            start_ms=500,
            end_ms=3500,
            width_norm=0.68,
            height_norm=0.14,
            mandatory=False,
        )
        res = optimize_spatial_temporal_placement([sub, card], [], [crop], platform="reels")
        d_sub = res.decision_for("sub_1")
        d_card = res.decision_for("card_1")
        assert d_sub.status == "placed" and d_card.status == "placed"
        assert d_sub.box_norm is not None and d_card.box_norm is not None
        assert not _box_intersects(d_sub.box_norm, d_card.box_norm)

    def test_minimum_reading_size_enforced_without_shrinking(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        # 0.01 * 1920 = 19.2 px < min_font_px=36 -> impossible without shrinking font.
        too_small_mand = OverlayRequest(
            overlay_id="tiny_mand",
            kind="subtitle",
            start_ms=0,
            end_ms=2000,
            width_norm=0.70,
            height_norm=0.01,
            mandatory=True,
            min_font_px=36,
            canonical_text="نابێت بچووک بکرێتەوە",
        )
        too_small_opt = OverlayRequest(
            overlay_id="tiny_opt",
            kind="card",
            start_ms=2000,
            end_ms=4000,
            width_norm=0.50,
            height_norm=0.01,
            mandatory=False,
            min_font_px=36,
        )
        res = optimize_spatial_temporal_placement(
            [too_small_mand, too_small_opt], [], [crop], platform="reels"
        )
        dm = res.decision_for("tiny_mand")
        do = res.decision_for("tiny_opt")
        assert dm.status == "needs_review"
        assert dm.font_px == 36
        assert dm.suppression_reason == "below_min_reading_size"
        assert do.status == "suppressed"
        assert do.suppression_reason == "below_min_reading_size"

    def test_soft_obstacle_avoided_when_possible_never_forces_suppression(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        soft_all = TrackedPolygonObstacle.from_box(
            "soft_bg", "background_texture", 0, 3000, (0.0, 0.10, 1.0, 0.82), mandatory_avoid=False
        )
        card = OverlayRequest(
            overlay_id="card_soft",
            kind="card",
            start_ms=0,
            end_ms=3000,
            width_norm=0.60,
            height_norm=0.12,
            mandatory=False,
        )
        res = optimize_spatial_temporal_placement([card], [soft_all], [crop], platform="reels")
        assert res.decision_for("card_soft").status == "placed"
        assert res.review_count == 0
        assert res.suppressed_count == 0

    def test_fail_stop_inputs_and_empty_overlays_and_json_dict(self) -> None:
        crop = CandidateCrop("c1", 0.0, 0.0, 1.0, 1.0)
        empty = optimize_spatial_temporal_placement([], [], [crop], platform="reels")
        assert empty.decisions == ()
        assert empty.worst_uninterrupted_overlap_ms == 0
        assert json.loads(json.dumps(empty.to_dict()))["platform"] == "reels"

        with pytest.raises(PlacementOptimizerError, match="non-empty"):
            optimize_spatial_temporal_placement([], [], [])

        with pytest.raises(PlacementOptimizerError, match="duplicate crop_id"):
            optimize_spatial_temporal_placement([], [], [crop, crop])

        with pytest.raises(PlacementOptimizerError, match="unsupported platform"):
            optimize_spatial_temporal_placement(
                [],
                [],
                [crop],
                platform="invalid",  # type: ignore[arg-type]
            )

        with pytest.raises(ValueError, match="zero area"):
            TrackedPolygonObstacle(
                "deg", "face", 0, 1000, ((0.1, 0.1), (0.5, 0.5), (0.9, 0.9)), 0.01
            )

    def test_mixed_feasible_and_needs_review_sequence_and_crop_lock_consistency(self) -> None:
        primary = CandidateCrop("crop_primary", 0.0, 0.0, 0.5, 1.0, crop_cost=0.0)
        alt = CandidateCrop("crop_alt", 0.5, 0.0, 1.0, 1.0, crop_cost=0.3)
        # Event 0: left half blocked -> subtitle recovers on crop_alt; simultaneous card must
        # respect crop_alt too.
        # Event 1: full frame blocked across BOTH crops -> needs_review.
        # Event 2: clear everywhere -> placed on primary crop.
        obstacles = [
            TrackedPolygonObstacle.from_box(
                "left_only", "graphic_or_chart", 0, 2000, (0.01, 0.10, 0.49, 0.82)
            ),
            TrackedPolygonObstacle.from_box(
                "all_blocked", "demonstration", 2000, 4000, (0.0, 0.10, 1.0, 0.82)
            ),
        ]
        overlays = [
            OverlayRequest("sub_0", "subtitle", 0, 2000, 0.70, 0.10, True, canonical_text="یەک"),
            OverlayRequest("sub_1", "subtitle", 2000, 4000, 0.70, 0.10, True, canonical_text="دوو"),
            OverlayRequest("sub_2", "subtitle", 4000, 6000, 0.70, 0.10, True, canonical_text="سێ"),
            OverlayRequest("card_0", "card", 200, 1800, 0.60, 0.12, False),
        ]
        res = optimize_spatial_temporal_placement(
            overlays, obstacles, [primary, alt], platform="reels"
        )
        assert res.placed_count == 3
        assert res.review_count == 1
        assert res.worst_uninterrupted_overlap_ms == 2000
        assert res.decision_for("sub_0").crop_id == "crop_alt"
        assert res.decision_for("card_0").crop_id == "crop_alt"
        assert res.decision_for("sub_1").status == "needs_review"
        assert "all_blocked" in res.decision_for("sub_1").colliding_obstacle_ids
        assert res.decision_for("sub_2").status == "placed"

    def test_diagonal_polygon_obstacle_allows_clear_corner_placement(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        # Diagonal right triangle occupying only the bottom-left corner of [0.0, 0.40, 0.40, 0.80].
        diag = TrackedPolygonObstacle(
            "diag_tri",
            "table_object",
            0,
            3000,
            ((0.0, 0.40), (0.40, 0.80), (0.0, 0.80)),
            tracking_error_norm=0.0,
        )
        card = OverlayRequest("card_diag", "card", 0, 3000, 0.35, 0.14, mandatory=False)
        res = optimize_spatial_temporal_placement(
            [card], [diag], [crop], platform="reels", dilate_uncertainty=False
        )
        dec = res.decision_for("card_diag")
        assert dec.status == "placed"
        assert dec.clearance_margin >= 0.0

    def test_concave_l_shape_and_u_pocket_polygons_discover_interior_clear_notches(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        # L-shape leaving clear notch at x in [0.30, 0.84], y in [0.11, 0.70]
        l_shape = TrackedPolygonObstacle(
            "l_obs",
            "graphic_or_chart",
            0,
            3000,
            ((0.0, 0.11), (0.30, 0.11), (0.30, 0.70), (1.0, 0.70), (1.0, 0.80), (0.0, 0.80)),
            tracking_error_norm=0.0,
        )
        card_l = OverlayRequest("card_l", "card", 0, 3000, 0.50, 0.20, mandatory=False)
        res_l = optimize_spatial_temporal_placement(
            [card_l], [l_shape], [crop], platform="reels", dilate_uncertainty=False
        )
        dec_l = res_l.decision_for("card_l")
        assert dec_l.status == "placed"
        assert dec_l.clearance_margin >= 0.02 - 1e-6

        # U-pocket leaving clear central pocket x in [0.35, 0.85], y in [0.25, 0.80]
        u_pocket = TrackedPolygonObstacle(
            "u_obs",
            "graphic_or_chart",
            0,
            3000,
            (
                (0.0, 0.11),
                (1.0, 0.11),
                (1.0, 0.80),
                (0.85, 0.80),
                (0.85, 0.25),
                (0.35, 0.25),
                (0.35, 0.80),
                (0.0, 0.80),
            ),
            tracking_error_norm=0.0,
        )
        card_u = OverlayRequest("card_u", "card", 0, 3000, 0.40, 0.20, mandatory=False)
        res_u = optimize_spatial_temporal_placement(
            [card_u], [u_pocket], [crop], platform="reels", dilate_uncertainty=False
        )
        dec_u = res_u.decision_for("card_u")
        assert dec_u.status == "placed"
        assert dec_u.clearance_margin >= 0.04 - 1e-6

    def test_overlay_spanning_conflicting_committed_crops_fails_closed(self) -> None:
        crop_a = CandidateCrop("crop_a", 0.0, 0.0, 0.34, 1.0, crop_cost=0.0)
        crop_b = CandidateCrop("crop_b", 0.34, 0.0, 0.68, 1.0, crop_cost=0.2)
        crop_c = CandidateCrop("crop_c", 0.68, 0.0, 1.0, 1.0, crop_cost=0.4)
        # sub_1 [0, 2000] clears on crop_a; sub_2 [2000, 4000] blocked on crop_a -> commits crop_b.
        obs_block_a = TrackedPolygonObstacle.from_box(
            "block_a_late", "graphic_or_chart", 2000, 4000, (0.01, 0.10, 0.33, 0.82)
        )
        sub_1 = OverlayRequest("sub_1", "subtitle", 0, 2000, 0.70, 0.10, True, canonical_text="یەک")
        sub_2 = OverlayRequest(
            "sub_2", "subtitle", 2000, 4000, 0.70, 0.10, True, canonical_text="دوو"
        )
        card_span = OverlayRequest("card_span", "card", 1000, 3000, 0.50, 0.12, mandatory=False)
        hook_span = OverlayRequest(
            "hook_span", "hook_banner", 1000, 3000, 0.50, 0.10, mandatory=True
        )

        res = optimize_spatial_temporal_placement(
            [sub_1, sub_2, card_span, hook_span],
            [obs_block_a],
            [crop_a, crop_b, crop_c],
            platform="reels",
            temporal_coupling=False,
        )
        assert res.decision_for("sub_1").crop_id == "crop_a"
        assert res.decision_for("sub_2").crop_id == "crop_b"

        d_card = res.decision_for("card_span")
        assert d_card.status == "suppressed"
        assert d_card.crop_id is None
        assert d_card.suppression_reason == "conflicting_committed_crops"
        assert d_card.colliding_obstacle_ids == ("crop_conflict:crop_a", "crop_conflict:crop_b")

        d_hook = res.decision_for("hook_span")
        assert d_hook.status == "needs_review"
        assert d_hook.crop_id is None
        assert d_hook.suppression_reason == "conflicting_committed_crops"
        assert d_hook.colliding_obstacle_ids == ("crop_conflict:crop_a", "crop_conflict:crop_b")

    def test_project_polygon_to_crop_rejects_nan_inf_out_of_bounds_and_zero_area(self) -> None:
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        with pytest.raises(ValueError, match="finite"):
            project_polygon_to_crop(((float("nan"), 0.5), (0.5, 0.5), (0.5, 0.8)), crop)
        with pytest.raises(ValueError, match="finite"):
            project_polygon_to_crop(((float("inf"), 0.5), (0.5, 0.5), (0.5, 0.8)), crop)
        with pytest.raises(ValueError, match="bounds"):
            project_polygon_to_crop(((-0.1, 0.5), (0.5, 0.5), (0.5, 0.8)), crop)
        with pytest.raises(ValueError, match="positive area"):
            project_polygon_to_crop(((0.1, 0.1), (0.5, 0.5), (0.9, 0.9)), crop)

    def test_self_intersecting_figure8_and_bowtie_polygons_never_return_positive_clearance(
        self,
    ) -> None:
        # Regression test for #271 #5: asymmetric figure-8 and symmetric bowtie polygons whose
        # signed Shoelace area cancels to zero must still report negative clearance and prevent
        # overlays from being placed over them.
        from hawedit.placement_optimizer import _rect_polygon_signed_clearance

        figure8 = (
            (0.2, 0.3),
            (0.8, 0.7),
            (0.8, 0.3),
            (0.2, 0.7),
            (0.1, 0.7),
            (0.1, 0.75),
            (0.2, 0.75),
        )
        bowtie = ((0.2, 0.2), (0.8, 0.8), (0.8, 0.2), (0.2, 0.8))
        pinched = ((0.2, 0.2), (0.5, 0.5), (0.8, 0.2), (0.8, 0.8), (0.5, 0.5), (0.2, 0.8))

        assert _rect_polygon_signed_clearance((0.3, 0.3, 0.7, 0.7), figure8) < 0.0
        assert _rect_polygon_signed_clearance((0.1, 0.1, 0.9, 0.9), bowtie) < 0.0
        assert _rect_polygon_signed_clearance((0.3, 0.3, 0.7, 0.7), pinched) < 0.0
        # Clearly disjoint box still returns positive clearance.
        assert _rect_polygon_signed_clearance((0.0, 0.0, 0.1, 0.1), bowtie) > 0.0

        # End-to-end optimizer: mandatory overlay spanning the entire clear band blocked by a
        # figure-8 obstacle covering y in [0.11, 0.80] MUST NOT be placed over the obstacle!
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        blocking_fig8 = TrackedPolygonObstacle(
            "fig8_block",
            "graphic_or_chart",
            0,
            4000,
            (
                (0.05, 0.11),
                (0.95, 0.80),
                (0.95, 0.11),
                (0.05, 0.80),
                (0.01, 0.80),
                (0.01, 0.82),
                (0.05, 0.82),
            ),
            tracking_error_norm=0.0,
        )
        big_sub = OverlayRequest(
            overlay_id="sub_fig8",
            kind="subtitle",
            start_ms=0,
            end_ms=4000,
            width_norm=0.60,
            height_norm=0.50,
            mandatory=True,
            canonical_text="تاقیکردنەوە",
        )
        res = optimize_spatial_temporal_placement(
            [big_sub],
            [blocking_fig8],
            [crop],
            platform="reels",
            dilate_uncertainty=False,
        )
        dec = res.decision_for("sub_fig8")
        assert dec.status == "needs_review"
        assert "fig8_block" in dec.colliding_obstacle_ids
        assert dec.clearance_margin < 0.0

    def test_pentagram_and_double_wound_square_match_editorial_verify_nonzero_winding(self) -> None:
        # Regression test for #294: nonzero-winding parity between placement_optimizer and
        # editorial.verify on winding=2 cores (pentagram and double-wound square).
        from hawedit.editorial import (
            EditorialPlan,
            Observation,
            PlacementEnvelope,
            RationalInterval,
            RationalSeconds,
            Source,
            SpanUse,
            StreamTimebase,
            verify_editorial_plan,
        )
        from hawedit.placement_optimizer import _rect_polygon_signed_clearance

        star = tuple(
            (
                0.5 + 0.42 * math.cos(math.radians(90 + 144 * k)),
                0.5 + 0.42 * math.sin(math.radians(90 + 144 * k)),
            )
            for k in range(5)
        )
        double_sq = (
            (0.2, 0.2),
            (0.8, 0.2),
            (0.8, 0.8),
            (0.2, 0.8),
            (0.2, 0.2),
            (0.8, 0.2),
            (0.8, 0.8),
            (0.2, 0.8),
        )
        core_box = (0.47, 0.47, 0.53, 0.53)
        assert _rect_polygon_signed_clearance(core_box, star) < 0.0
        assert _rect_polygon_signed_clearance(core_box, double_sq) < 0.0
        assert _rect_polygon_signed_clearance((0.0, 0.0, 0.05, 0.05), star) > 0.0
        assert _rect_polygon_signed_clearance((0.0, 0.0, 0.1, 0.1), double_sq) > 0.0

        # Optimizer must NOT place a small overlay inside the pentagram's winding=2 core
        # when 4 outer walls leave only [0.38, 0.62]^2 unblocked by the walls.
        crop = CandidateCrop("full", 0.0, 0.0, 1.0, 1.0)
        obstacles = [
            TrackedPolygonObstacle("star_core", "graphic_or_chart", 0, 4000, star, 0.0),
            TrackedPolygonObstacle.from_box(
                "wall_top", "graphic_or_chart", 0, 4000, (0.0, 0.0, 1.0, 0.38)
            ),
            TrackedPolygonObstacle.from_box(
                "wall_bot", "graphic_or_chart", 0, 4000, (0.0, 0.62, 1.0, 1.0)
            ),
            TrackedPolygonObstacle.from_box(
                "wall_left", "graphic_or_chart", 0, 4000, (0.0, 0.38, 0.38, 0.62)
            ),
            TrackedPolygonObstacle.from_box(
                "wall_right", "graphic_or_chart", 0, 4000, (0.62, 0.38, 1.0, 0.62)
            ),
        ]
        tiny_sub = OverlayRequest(
            overlay_id="sub_core",
            kind="subtitle",
            start_ms=0,
            end_ms=4000,
            width_norm=0.06,
            height_norm=0.06,
            mandatory=True,
            canonical_text="تاقی",
        )
        res = optimize_spatial_temporal_placement(
            [tiny_sub],
            obstacles,
            [crop],
            platform="generic",
            dilate_uncertainty=False,
        )
        dec = res.decision_for("sub_core")
        assert dec.status == "needs_review"
        assert "star_core" in dec.colliding_obstacle_ids
        assert dec.clearance_margin < 0.0

        # Double-wound square with outer walls leaving only its center open also refuses placement.
        res_dsq = optimize_spatial_temporal_placement(
            [tiny_sub],
            [
                TrackedPolygonObstacle("double_sq", "graphic_or_chart", 0, 4000, double_sq, 0.0),
                *obstacles[1:],
            ],
            [crop],
            platform="generic",
            dilate_uncertainty=False,
        )
        dec_dsq = res_dsq.decision_for("sub_core")
        assert dec_dsq.status == "needs_review"
        assert "double_sq" in dec_dsq.colliding_obstacle_ids
        assert dec_dsq.clearance_margin < 0.0

        # Cross-module agreement: verify_editorial_plan agrees both core placements collide,
        # while a genuinely placed box outside the star passes verify_editorial_plan!
        tb_v = StreamTimebase(
            stream_id="cam:v0",
            pts_timebase=RationalSeconds(1, 1000),
            start_pts=RationalSeconds.zero(),
            cfr_fps=RationalSeconds(25, 1),
        )
        tb_a = StreamTimebase(
            stream_id="cam:a0",
            pts_timebase=RationalSeconds(1, 48000),
            start_pts=RationalSeconds.zero(),
            sample_rate=48000,
        )
        src_v = Source(
            asset_hash="sha256:" + "a" * 64,
            stream_id="cam:v0",
            pts_map_hash=tb_v.pts_map_hash(),
            rights_id="rights:studio",
            uri="file://cam.mp4",
            timebase=tb_v,
        )
        src_a = Source(
            asset_hash="sha256:" + "a" * 64,
            stream_id="cam:a0",
            pts_map_hash=tb_a.pts_map_hash(),
            rights_id="rights:studio",
            uri="file://cam.mp4",
            timebase=tb_a,
        )
        spans = (
            SpanUse(
                "v0",
                "cam:v0",
                RationalInterval.from_ms(0, 4000),
                RationalInterval.from_ms(0, 4000),
                "video",
                "body",
            ),
            SpanUse(
                "a0",
                "cam:a0",
                RationalInterval.from_ms(0, 4000),
                RationalInterval.from_ms(0, 4000),
                "audio",
                "body",
            ),
        )
        for obs_id, poly in (("star_core", star), ("double_sq", double_sq)):
            plan = EditorialPlan(
                plan_version="1.0",
                sources=(src_v, src_a),
                tokens=(),
                revisions=(),
                observations=(
                    Observation(
                        id=obs_id,
                        kind="graphic_or_chart",
                        interval=RationalInterval.from_ms(0, 4000),
                        polygon=poly,
                        coordinate_space="output_norm",
                        confidence=0.95,
                        model_digest="det:v1",
                        source_id="cam:v0",
                    ),
                ),
                span_uses=spans,
                beats=(),
                decisions=(),
                target_profile={"platform": "generic"},
                constraints_version="vnext.1",
            )
            rep_core = verify_editorial_plan(
                plan,
                placement_envelopes=(
                    PlacementEnvelope(
                        envelope_id="env_core",
                        kind="subtitle",
                        dst_interval=RationalInterval.from_ms(0, 4000),
                        box_norm=core_box,
                        mandatory=True,
                    ),
                ),
            )
            assert not rep_core.passed
            assert obs_id in rep_core.placement_results[0].colliding_region_ids

            # Without walls, optimizer places tiny_sub clear of polygon and verify passes.
            res_free = optimize_spatial_temporal_placement(
                [tiny_sub],
                [TrackedPolygonObstacle(obs_id, "graphic_or_chart", 0, 4000, poly, 0.0)],
                [crop],
                platform="generic",
                dilate_uncertainty=False,
            )
            dec_free = res_free.decision_for("sub_core")
            assert dec_free.status == "placed" and dec_free.box_norm is not None
            rep_free = verify_editorial_plan(
                plan,
                placement_envelopes=(
                    PlacementEnvelope(
                        envelope_id="env_free",
                        kind="subtitle",
                        dst_interval=RationalInterval.from_ms(0, 4000),
                        box_norm=dec_free.box_norm,
                        mandatory=True,
                    ),
                ),
            )
            assert rep_free.passed


# =============================================================================
# Section 3D — Typed Source-Grounded Motion-Graphic Grammar Tests
# =============================================================================


class TestBrandPaletteWcagContrast:
    def test_wcag_reference_ratios_and_symmetry(self) -> None:
        assert wcag_contrast_ratio("#FFFFFF", "#000000") == pytest.approx(21.0, abs=1e-6)
        assert wcag_contrast_ratio("#000000", "#FFFFFF") == pytest.approx(21.0, abs=1e-6)
        assert wcag_contrast_ratio("#336699", "#336699") == pytest.approx(1.0, abs=1e-6)
        assert wcag_contrast_ratio("#F8FAFC", "#0B0F1A") == pytest.approx(
            wcag_contrast_ratio("#0B0F1A", "#F8FAFC"), abs=1e-9
        )

    def test_palette_enforces_body_4_5_and_hero_3_0_thresholds(self) -> None:
        good = _valid_palette()
        assert good.body_contrast_ratio >= WCAG_BODY_MIN_CONTRAST
        assert good.accent_contrast_ratio >= WCAG_LARGE_HERO_MIN_CONTRAST

        # Accent between 3.0 and 4.5 passes (large hero threshold is >= 3.0:1).
        hero_borderline = BrandPalette(
            version="hero-3x",
            bg_hex="#0F172A",
            fg_hex="#FFFFFF",
            accent_hex="#5A7AA6",
        )
        assert WCAG_LARGE_HERO_MIN_CONTRAST <= hero_borderline.accent_contrast_ratio < 4.5

        # Body text < 4.5:1 strictly rejected.
        with pytest.raises(BrandContrastError, match="body text contrast"):
            BrandPalette(
                version="bad-body",
                bg_hex="#1E293B",
                fg_hex="#64748B",
                accent_hex="#FACC15",
            )

        # Accent < 3.0:1 strictly rejected.
        with pytest.raises(BrandContrastError, match="hero accent contrast"):
            BrandPalette(
                version="bad-accent",
                bg_hex="#0F172A",
                fg_hex="#FFFFFF",
                accent_hex="#334155",
            )

        with pytest.raises(GroundedGraphicsError, match="hex color"):
            wcag_contrast_ratio("not-a-color", "#000000")


class TestNumericChartAndComparisonContracts:
    def _sample_tokens(self) -> tuple[SourceToken, ...]:
        return (
            SourceToken("t1", "گەشەی", 1000, 1400, span_id="span_growth"),
            SourceToken("t2", "٤٢٫٥٪", 1400, 1900, span_id="span_growth"),
            SourceToken("t3", "تۆمارکرا", 1900, 2400, span_id="span_growth"),
            SourceToken("t4", "٢.٥", 5000, 5400, span_id="span_budget"),
            SourceToken("t5", "ملیۆن", 5400, 5900, span_id="span_budget"),
            SourceToken("t6", "بەرامبەر", 6000, 6500, span_id="span_compare"),
            SourceToken("t7", "120", 6500, 6900, span_id="span_compare"),
            SourceToken("t8", "و", 6900, 7100, span_id="span_compare"),
            SourceToken("t9", "185", 7100, 7600, span_id="span_compare"),
            SourceToken("t10", "کۆتایی", 18000, 22000, span_id="span_outro"),
        )

    def test_extract_and_verify_numbers_across_kurdish_arabic_western_and_scales(self) -> None:
        toks = self._sample_tokens()
        nums = extract_source_numbers(toks)
        assert 42.5 in nums
        assert 2.5 in nums
        assert 2_500_000.0 in nums
        assert 120.0 in nums and 185.0 in nums

        ok = verify_numeric_marks_match_source((42.5, 2_500_000.0), toks)
        assert ok.matched is True
        assert ok.unmatched_values == ()

        bad = verify_numeric_marks_match_source((42.5, 99.9), toks)
        assert bad.matched is False
        assert bad.unmatched_values == (99.9,)

    @pytest.mark.parametrize(
        ("overrides", "expected_reason"),
        [
            ({"unit": ""}, "missing_unit"),
            ({"denominator": "   "}, "missing_denominator"),
            ({"comparison_period": ""}, "missing_comparison_period"),
            ({"source_span_ids": ()}, "missing_source_span_ids"),
            ({"source_citation": ""}, "missing_source_citation"),
            ({"rights_cleared": False}, "rights_not_cleared"),
            ({"source_span_ids": ("nonexistent_span",)}, "unresolved_source_span_ids"),
            ({"value": 77.0}, "source_number_mismatch"),
        ],
    )
    def test_numeric_chart_suppresses_every_missing_or_ungrounded_field(
        self,
        overrides: dict[str, object],
        expected_reason: str,
    ) -> None:
        base: dict[str, object] = {
            "graphic_id": "chart_test",
            "title_ckb": "گەشەی هەناردەی ناوخۆ",
            "value": 42.5,
            "unit": "%",
            "denominator": "کۆی هەناردە",
            "comparison_period": "2024 vs 2023",
            "source_span_ids": ("span_growth",),
            "source_citation": "دەستەی ئامار",
            "rights_cleared": True,
        }
        base.update(overrides)
        spec = NumericChartSpec(**base)  # type: ignore[arg-type]

        plan = compile_grounded_graphics(
            [spec],
            source_tokens=self._sample_tokens(),
            tracked_objects=(),
            palette=_valid_palette(),
            rtl_script=True,
        )
        assert plan.verified_count == 0
        assert plan.suppressed_count == 1
        rec = plan.suppression_for("chart_test")
        assert rec.reason == expected_reason

    def test_numeric_chart_strict_reject_raises_when_not_optional(self) -> None:
        spec = NumericChartSpec(
            graphic_id="chart_req",
            title_ckb="بودجە",
            value=2.5,
            unit="",
            denominator="ساڵانە",
            comparison_period="2025",
            source_span_ids=("span_budget",),
            source_citation="دارایی",
            rights_cleared=True,
            optional=False,
        )
        with pytest.raises(GroundedGraphicsError, match="missing_unit"):
            compile_grounded_graphics(
                [spec],
                source_tokens=self._sample_tokens(),
                tracked_objects=(),
                palette=_valid_palette(),
            )

    def test_comparison_card_enforces_comparable_units_quantities_and_source_numbers(self) -> None:
        valid = ComparisonCardSpec(
            graphic_id="cmp_ok",
            left_label="ساڵی ٢٠٢٣",
            left_value=120.0,
            right_label="ساڵی ٢٠٢٤",
            right_value=185.0,
            unit="ملیۆن دۆلار",
            source_span_ids=("span_compare",),
            rights_cleared=True,
        )
        bad_unit_missing = ComparisonCardSpec(
            graphic_id="cmp_no_unit",
            left_label="پێشوو",
            left_value=120.0,
            right_label="ئێستا",
            right_value=185.0,
            unit="",
            source_span_ids=("span_compare",),
            rights_cleared=True,
        )
        bad_unit_mismatch = ComparisonCardSpec(
            graphic_id="cmp_mismatch_unit",
            left_label="پێشوو",
            left_value=120.0,
            right_label="ئێستا",
            right_value=185.0,
            unit="USD",
            right_unit="IQD",
            source_span_ids=("span_compare",),
            rights_cleared=True,
        )
        bad_quantity = ComparisonCardSpec(
            graphic_id="cmp_mismatch_qty",
            left_label="داهات",
            left_value=120.0,
            right_label="کارمەند",
            right_value=185.0,
            unit="unit",
            left_quantity_kind="currency",
            right_quantity_kind="headcount",
            source_span_ids=("span_compare",),
            rights_cleared=True,
        )
        bad_number = ComparisonCardSpec(
            graphic_id="cmp_fake_num",
            left_label="پێشوو",
            left_value=120.0,
            right_label="ئێستا",
            right_value=999.0,
            unit="USD",
            source_span_ids=("span_compare",),
            rights_cleared=True,
        )

        plan = compile_grounded_graphics(
            [valid, bad_unit_missing, bad_unit_mismatch, bad_quantity, bad_number],
            source_tokens=self._sample_tokens(),
            tracked_objects=(),
            palette=_valid_palette(),
            rtl_script=True,
        )
        assert plan.verified_count == 1
        assert plan.annotated_arm.graphics[0].graphic_id == "cmp_ok"
        assert plan.suppression_for("cmp_no_unit").reason == "missing_unit"
        assert plan.suppression_for("cmp_mismatch_unit").reason == "incomparable_units"
        assert plan.suppression_for("cmp_mismatch_qty").reason == "incomparable_quantities"
        assert plan.suppression_for("cmp_fake_num").reason == "source_number_mismatch"


class TestPointerQuoteRtlAndPairedArms:
    def _tokens(self) -> tuple[SourceToken, ...]:
        return (
            SourceToken("tok_1", "ئێمە", 1000, 1400, span_id="s1"),
            SourceToken("tok_2", "ڕێژەی", 1400, 1800, span_id="s1"),
            SourceToken("tok_3", "42%", 1800, 2300, span_id="s1"),
            SourceToken("tok_4", "بەدەستمان", 2300, 2800, span_id="s1"),
            SourceToken("tok_5", "هێنا", 2800, 3300, span_id="s1"),
            SourceToken("tok_6", "کۆتایی", 20000, 24000, span_id="s2"),
        )

    def _tracks(self) -> tuple[TrackedObjectObservation, ...]:
        return (
            TrackedObjectObservation(
                object_track_id="obj_chart_1",
                start_ms=4000,
                end_ms=7500,
                anchor_norm=(0.62, 0.34),
                confidence=0.91,
            ),
            TrackedObjectObservation(
                object_track_id="obj_low_conf",
                start_ms=4000,
                end_ms=7500,
                anchor_norm=(0.30, 0.40),
                confidence=0.20,
            ),
        )

    def test_pointer_callout_contemporaneous_and_absent_suppression(self) -> None:
        valid_ptr = PointerCalloutSpec(
            graphic_id="ptr_ok",
            label_ckb="نەخشەی سەرەکی",
            object_track_id="obj_chart_1",
            anchor_time_ms=5000,
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        absent_ptr = PointerCalloutSpec(
            graphic_id="ptr_absent",
            label_ckb="شتێکی نەبوو",
            object_track_id="obj_missing",
            anchor_time_ms=5000,
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        non_contemp_ptr = PointerCalloutSpec(
            graphic_id="ptr_late",
            label_ckb="دواتر",
            object_track_id="obj_chart_1",
            anchor_time_ms=9000,
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        low_conf_ptr = PointerCalloutSpec(
            graphic_id="ptr_low_conf",
            label_ckb="نادڵنیا",
            object_track_id="obj_low_conf",
            anchor_time_ms=5000,
            source_span_ids=("s1",),
            rights_cleared=True,
        )

        plan = compile_grounded_graphics(
            [valid_ptr, absent_ptr, non_contemp_ptr, low_conf_ptr],
            source_tokens=self._tokens(),
            tracked_objects=self._tracks(),
            palette=_valid_palette(),
            rtl_script=True,
        )
        assert plan.verified_count == 1
        compiled_ptr = plan.annotated_arm.graphics[0]
        assert compiled_ptr.graphic_id == "ptr_ok"
        assert compiled_ptr.anchor_norm == (0.62, 0.34)
        assert compiled_ptr.start_ms == 5000
        assert compiled_ptr.end_ms == 7000
        assert plan.suppression_for("ptr_absent").reason == "absent_object_track"
        assert plan.suppression_for("ptr_late").reason == "non_contemporaneous_object_track"
        assert plan.suppression_for("ptr_low_conf").reason == "low_track_confidence"

    def test_quote_highlight_enforces_invariant_1_exact_canonical_match(self) -> None:
        exact_quote = QuoteHighlightSpec(
            graphic_id="q_ok",
            token_ids=("tok_1", "tok_2", "tok_3", "tok_4", "tok_5"),
            canonical_quote="ئێمە ڕێژەی 42% بەدەستمان هێنا",
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        plan = compile_grounded_graphics(
            [exact_quote],
            source_tokens=self._tokens(),
            tracked_objects=(),
            palette=_valid_palette(),
            rtl_script=True,
        )
        assert plan.verified_count == 1
        q_compiled = plan.annotated_arm.graphics[0]
        assert q_compiled.payload["canonical_quote"] == "ئێمە ڕێژەی 42% بەدەستمان هێنا"
        assert q_compiled.start_ms == 1000
        assert q_compiled.end_ms == 3300
        assert q_compiled.bidi_isolated_display is True
        assert q_compiled.text_direction == "rtl"
        assert q_compiled.shaping_mode == "complex"

        # Tampering with even one character violates Kurdish Invariant #1 -> strict fail-stop!
        tampered = QuoteHighlightSpec(
            graphic_id="q_tampered",
            token_ids=("tok_1", "tok_2", "tok_3", "tok_4", "tok_5"),
            canonical_quote="ئێمە ڕێژەی 45% بەدەستمان هێنا",
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        with pytest.raises(QuoteImmutabilityError, match="Invariant #1"):
            compile_grounded_graphics(
                [tampered],
                source_tokens=self._tokens(),
                tracked_objects=(),
                palette=_valid_palette(),
            )

        # Unresolved token IDs suppress cleanly on optional quote.
        unresolved = QuoteHighlightSpec(
            graphic_id="q_missing_tok",
            token_ids=("tok_1", "tok_unknown"),
            canonical_quote="ئێمە",
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        plan_unres = compile_grounded_graphics(
            [unresolved],
            source_tokens=self._tokens(),
            tracked_objects=(),
            palette=_valid_palette(),
        )
        assert plan_unres.suppression_for("q_missing_tok").reason == "unresolved_token_ids"

    def test_rtl_safety_rejects_forbidden_bidi_overrides(self) -> None:
        safe, needs_iso, reason = validate_rtl_text_safety(("ڕێژەی 42% لە 2024",), rtl_script=True)
        assert safe is True and needs_iso is True and reason == ""

        unsafe_ptr = PointerCalloutSpec(
            graphic_id="ptr_rlo",
            label_ckb="تێکست\u202eخراپ",
            object_track_id="obj_chart_1",
            anchor_time_ms=5000,
            source_span_ids=("s1",),
            rights_cleared=True,
        )
        plan = compile_grounded_graphics(
            [unsafe_ptr],
            source_tokens=self._tokens(),
            tracked_objects=self._tracks(),
            palette=_valid_palette(),
            rtl_script=True,
        )
        assert plan.verified_count == 0
        assert plan.suppression_for("ptr_rlo").reason == "unsafe_rtl_bidi_override"

    def test_paired_clean_annotated_and_placebo_arms_generation(self) -> None:
        proposals: list[GraphicProposal] = [
            NumericChartSpec(
                graphic_id="chart_42",
                title_ckb="ڕێژەی سەرکەوتن 42%",
                value=42.0,
                unit="%",
                denominator="کۆی بەشداربووان",
                comparison_period="ساڵی ٢٠٢٤",
                source_span_ids=("s1",),
                source_citation="ڕاپۆرتی فەرمی",
                rights_cleared=True,
            ),
            PointerCalloutSpec(
                graphic_id="ptr_1",
                label_ckb="خشتەی سەرەکی",
                object_track_id="obj_chart_1",
                anchor_time_ms=5000,
                source_span_ids=("s1",),
                rights_cleared=True,
            ),
            QuoteHighlightSpec(
                graphic_id="quote_1",
                token_ids=("tok_1", "tok_2", "tok_3"),
                canonical_quote="ئێمە ڕێژەی 42%",
                source_span_ids=("s1",),
                rights_cleared=True,
            ),
        ]
        plan = compile_grounded_graphics(
            proposals,
            source_tokens=self._tokens(),
            tracked_objects=self._tracks(),
            palette=_valid_palette(),
            rtl_script=True,
        )
        assert plan.verified_count == 3
        assert plan.suppressed_count == 0

        # 1. Clean arm has zero graphics.
        assert plan.clean_arm.arm_kind == "clean"
        assert plan.clean_arm.graphics == ()

        # 2. Annotated arm has all 3 grounded graphics.
        assert plan.annotated_arm.arm_kind == "annotated"
        assert len(plan.annotated_arm.graphics) == 3

        # 3. Placebo arm mirrors exact template, duration, and palette at disjoint unrelated beats.
        assert plan.placebo_arm.arm_kind == "placebo"
        assert len(plan.placebo_arm.graphics) == 3
        for ann, plc in zip(plan.annotated_arm.graphics, plan.placebo_arm.graphics, strict=True):
            assert plc.is_placebo is True
            assert plc.template_kind == ann.template_kind
            assert plc.duration_ms == ann.duration_ms
            assert plc.palette_version == ann.palette_version
            assert plc.original_start_ms == ann.start_ms
            assert plc.original_end_ms == ann.end_ms
            assert plc.placebo_offset_ms != 0
            # Strictly disjoint from the authentic source-grounded beat!
            assert plc.end_ms <= ann.start_ms or plc.start_ms >= ann.end_ms

        # Serializable JSON payload check.
        encoded = json.loads(json.dumps(plan.to_dict()))
        assert encoded["clean_arm"]["graphic_count"] == 0
        assert encoded["annotated_arm"]["graphic_count"] == 3
        assert encoded["placebo_arm"]["graphic_count"] == 3

    def test_placebo_arm_short_timeline_still_disjoint(self) -> None:
        short_tokens = (SourceToken("t1", "50%", 0, 2000, span_id="s1"),)
        chart = NumericChartSpec(
            graphic_id="chart_short",
            title_ckb="ئەنجام",
            value=50.0,
            unit="%",
            denominator="کۆی گشتی",
            comparison_period="ئەمڕۆ",
            source_span_ids=("s1",),
            source_citation="سەرچاوە",
            rights_cleared=True,
        )
        plan = compile_grounded_graphics(
            [chart],
            source_tokens=short_tokens,
            tracked_objects=(),
            palette=_valid_palette(),
        )
        ann = plan.annotated_arm.graphics[0]
        plc = plan.placebo_arm.graphics[0]
        assert plc.duration_ms == ann.duration_ms == 2000
        assert plc.start_ms >= ann.end_ms
        assert plc.is_placebo is True

    def test_ltr_mode_duplicate_id_and_rights_suppressions_across_all_specs(self) -> None:
        tokens = (
            SourceToken("t1", "Revenue", 0, 1000, span_id="s1"),
            SourceToken("t2", "10", 1000, 1500, span_id="s1"),
            SourceToken("t3", "20", 1500, 2000, span_id="s1"),
        )
        tracks = (TrackedObjectObservation("obj_1", 0, 3000, (0.5, 0.5), 0.95),)
        proposals: list[GraphicProposal] = [
            ComparisonCardSpec("c_norights", "A", 10.0, "B", 20.0, "USD", ("s1",), False),
            ComparisonCardSpec("c_samelabel", "A", 10.0, "A", 20.0, "USD", ("s1",), True),
            PointerCalloutSpec("p_norights", "Item", "obj_1", 500, ("s1",), False),
            QuoteHighlightSpec("q_norights", ("t1",), "Revenue", ("s1",), False),
            QuoteHighlightSpec("q_ltr_ok", ("t1", "t2"), "Revenue 10", ("s1",), True),
        ]
        plan = compile_grounded_graphics(
            proposals,
            source_tokens=tokens,
            tracked_objects=tracks,
            palette=_valid_palette(),
            rtl_script=False,
        )
        assert plan.verified_count == 1
        assert plan.suppressed_count == 4
        assert plan.suppression_for("c_norights").reason == "rights_not_cleared"
        assert plan.suppression_for("c_samelabel").reason == "incomparable_labels"
        assert plan.suppression_for("p_norights").reason == "rights_not_cleared"
        assert plan.suppression_for("q_norights").reason == "rights_not_cleared"
        g = plan.annotated_arm.graphics[0]
        assert g.text_direction == "ltr"
        assert g.text_align == "left"
        assert g.shaping_mode == "simple"

        dup = QuoteHighlightSpec("dup_id", ("t1",), "Revenue", ("s1",), True)
        with pytest.raises(GroundedGraphicsError, match="duplicate graphic_id"):
            compile_grounded_graphics(
                [dup, dup],
                source_tokens=tokens,
                tracked_objects=(),
                palette=_valid_palette(),
                rtl_script=False,
            )

    def test_pointer_and_quote_require_resolved_source_spans_and_reject_duplicate_tokens(
        self,
    ) -> None:
        tracks = (TrackedObjectObservation("obj1", 4000, 7000, (0.5, 0.5), 0.95),)
        ptr_fake = PointerCalloutSpec(
            "ptr_fake", "نەخشە", "obj1", 5000, ("NONEXISTENT_SPAN",), True
        )
        plan_empty = compile_grounded_graphics(
            [ptr_fake],
            source_tokens=(),
            tracked_objects=tracks,
            palette=_valid_palette(),
        )
        assert plan_empty.verified_count == 0
        assert plan_empty.suppression_for("ptr_fake").reason == "unresolved_source_span_ids"

        toks = (SourceToken("t1", "کوردی", 0, 1000, span_id="real_span"),)
        quote_bad_span = QuoteHighlightSpec(
            "q_bad_span", ("t1",), "کوردی", ("NONEXISTENT_SPAN",), True
        )
        plan_q = compile_grounded_graphics(
            [quote_bad_span],
            source_tokens=toks,
            tracked_objects=(),
            palette=_valid_palette(),
        )
        assert plan_q.verified_count == 0
        assert plan_q.suppression_for("q_bad_span").reason == "unresolved_source_span_ids"

        # Duplicate SourceToken.token_id must fail-stop instead of silently overwriting.
        dup_tokens = (
            SourceToken("t1", "یەک", 0, 500, span_id="s1"),
            SourceToken("t1", "دوو", 500, 1000, span_id="s1"),
        )
        with pytest.raises(GroundedGraphicsError, match="duplicate SourceToken.token_id"):
            compile_grounded_graphics(
                [],
                source_tokens=dup_tokens,
                tracked_objects=(),
                palette=_valid_palette(),
            )

    def test_placebo_avoids_all_annotated_beats_and_uses_exact_in_clip_gaps(self) -> None:
        # Direct exact-gap regression: [6600, 10000] has 3400ms free inside [0, 10000].
        p_start, p_end = _select_placebo_interval(
            0,
            3000,
            timeline_start_ms=0,
            timeline_end_ms=10000,
            occupied_placebo_intervals=[(3600, 6600)],
        )
        assert p_start >= 6600 and p_end <= 10000
        assert p_end - p_start == 3000

        # Multi-graphic timeline: placebos must never overlap ANY annotated graphic beat.
        tokens = (
            SourceToken("t1", "10", 0, 3000, span_id="s1"),
            SourceToken("t2", "middle", 3000, 7000, span_id="s_mid"),
            SourceToken("t3", "20", 7000, 10000, span_id="s2"),
            SourceToken("t4", "outro", 10000, 15000, span_id="s_end"),
        )
        proposals: list[GraphicProposal] = [
            NumericChartSpec("g1", "یەک", 10.0, "%", "کۆ", "2024", ("s1",), "سەرچاوە", True),
            NumericChartSpec("g2", "دوو", 20.0, "%", "کۆ", "2024", ("s2",), "سەرچاوە", True),
        ]
        plan = compile_grounded_graphics(
            proposals, source_tokens=tokens, tracked_objects=(), palette=_valid_palette()
        )
        ann_intervals = [(g.start_ms, g.end_ms) for g in plan.annotated_arm.graphics]
        plc_intervals = [(g.start_ms, g.end_ms) for g in plan.placebo_arm.graphics]
        for ps, pe in plc_intervals:
            assert ps >= 0 and pe <= 15000
            for a_s, a_e in ann_intervals:
                assert pe <= a_s or ps >= a_e
        assert (
            plc_intervals[0][1] <= plc_intervals[1][0] or plc_intervals[1][1] <= plc_intervals[0][0]
        )

    def test_extract_source_numbers_attached_suffixes_single_token_and_persian_scales(self) -> None:
        toks_attached = (
            SourceToken("a1", "2.5M", 0, 500, "s1"),
            SourceToken("a2", "500K", 500, 1000, "s1"),
            SourceToken("a3", "1.2B", 1000, 1500, "s1"),
            SourceToken("a4", "3.5 million", 1500, 2000, "s1"),
            SourceToken("a5", "500ms", 2000, 2500, "s1"),
        )
        vals = extract_source_numbers(toks_attached)
        assert 2_500_000.0 in vals
        assert 500_000.0 in vals
        assert 1_200_000_000.0 in vals
        assert 3_500_000.0 in vals
        assert 500.0 in vals
        assert 500_000_000.0 not in vals

        toks_persian = (
            SourceToken("p1", "۵", 0, 200, "p"),
            SourceToken("p2", "هزار", 200, 400, "p"),
            SourceToken("p3", "۳", 400, 600, "p"),
            SourceToken("p4", "میلیون", 600, 800, "p"),
            SourceToken("p5", "۲", 800, 1000, "p"),
            SourceToken("p6", "میلیارد", 1000, 1200, "p"),
        )
        p_vals = extract_source_numbers(toks_persian)
        assert 5_000.0 in p_vals
        assert 3_000_000.0 in p_vals
        assert 2_000_000_000.0 in p_vals

    def test_extract_source_numbers_scientific_leading_dot_unicode_minus_zwnj_and_overflow(
        self,
    ) -> None:
        # Regression test for #271 #10.
        toks_sci = (
            SourceToken("s1", "1e-3", 0, 500, "sp"),
            SourceToken("s2", "1.5e6", 500, 1000, "sp"),
            SourceToken("s3", ".5%", 1000, 1500, "sp"),
            SourceToken("s4", "\u221242", 1500, 2000, "sp"),
            SourceToken("s5", "٥ ه\u200cزار", 2000, 2500, "sp"),
            SourceToken("s6", "7", 2500, 2700, "sp"),
            SourceToken("s7", "هه\u200cزار", 2700, 3000, "sp"),
            SourceToken("s8", "1" + "0" * 305 + " million", 3000, 3500, "sp"),
        )
        vals = extract_source_numbers(toks_sci)
        assert math.isclose(vals[0], 0.001, rel_tol=1e-12)
        assert -3.0 not in vals
        assert 1_500_000.0 in vals
        assert 6.0 not in vals
        assert 0.5 in vals
        assert -42.0 in vals
        assert 42.0 not in vals
        assert 5_000.0 in vals
        assert 7_000.0 in vals
        assert all(math.isfinite(v) for v in vals)

    def test_bare_str_span_ids_rejected_and_quote_immutability_checked_before_rights(
        self,
    ) -> None:
        # Regression test for #271 #19.
        from hawedit.grounded_graphics import _validate_span_ids

        with pytest.raises(GroundedGraphicsError, match="not bare str"):
            _validate_span_ids("s")

        toks = (
            SourceToken("t1", "سڵاو", 0, 500, span_id="s"),
            SourceToken("t2", "42", 500, 1000, span_id="s"),
        )
        bad_span_chart = NumericChartSpec(
            graphic_id="chart_bare_str",
            title_ckb="ڕێژە",
            value=42.0,
            unit="%",
            denominator="کۆ",
            comparison_period="2024",
            source_span_ids="s",  # type: ignore[arg-type]
            source_citation="سەرچاوە",
            rights_cleared=True,
        )
        with pytest.raises(GroundedGraphicsError, match="not bare str"):
            compile_grounded_graphics(
                [bad_span_chart],
                source_tokens=toks,
                tracked_objects=(),
                palette=_valid_palette(),
            )

        # QuoteHighlightSpec with tampered canonical_quote AND rights_cleared=False MUST still
        # raise QuoteImmutabilityError (Invariant #1) instead of silently suppressing!
        tampered_no_rights = QuoteHighlightSpec(
            graphic_id="q_tamper_norights",
            token_ids=("t1", "t2"),
            canonical_quote="سڵاو 99",
            source_span_ids=("s",),
            rights_cleared=False,
        )
        with pytest.raises(QuoteImmutabilityError, match="Invariant #1"):
            compile_grounded_graphics(
                [tampered_no_rights],
                source_tokens=toks,
                tracked_objects=(),
                palette=_valid_palette(),
            )
