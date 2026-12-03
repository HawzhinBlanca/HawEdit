"""Comprehensive unit tests for vNext §3A (story_context_graph) and §3B (editorial_camera)."""

from __future__ import annotations

import pytest

from hawedit.editorial_camera import (
    CameraSourceOption,
    ContemporaneousReaction,
    EditorialBeatMarker,
    EditorialCameraError,
    SpeakerTurnSpan,
    plan_camera_semi_markov,
    verify_contemporaneous_reactions,
)
from hawedit.story_context_graph import (
    ContextDependencyEdge,
    StoryContextGraph,
    StoryContextGraphError,
    StorySentenceNode,
    assemble_story_beam,
    detect_discourse_cues,
    temporal_context_id,
    verify_context_closure,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _node(
    node_id: str,
    text: str,
    start_ms: int,
    end_ms: int,
    *,
    episode_id: str = "ep_001",
    speaker_id: str = "host",
    claim_kind: str = "statement",
    salience: float = 0.6,
    has_negation: bool = False,
    has_conditional: bool = False,
    has_attribution: bool = False,
    unresolved_referents: tuple[str, ...] = (),
) -> StorySentenceNode:
    return StorySentenceNode(
        node_id=node_id,
        episode_id=episode_id,
        token_ids=(f"{node_id}_t0", f"{node_id}_t1"),
        start_ms=start_ms,
        end_ms=end_ms,
        speaker_id=speaker_id,
        text=text,
        claim_kind=claim_kind,
        salience_score=salience,
        has_negation=has_negation,
        has_conditional=has_conditional,
        has_attribution=has_attribution,
        unresolved_referents=unresolved_referents,
    )


# ---------------------------------------------------------------------------
# Section 3A: Story Context-Dependency Graph & Bounded Beam Assembler
# ---------------------------------------------------------------------------


class TestStoryContextClosure:
    def test_sorani_negation_qualifier_reversal_of_meaning_caught(self) -> None:
        # Arabic-script variants (ي / ك / ه+ZWNJ) must still match Sorani cues without
        # mutating the canonical speech text (Invariant #1).
        raw_claim = "خەڵک پێیان وايە تەکنەلۆژيا هەموو کارەکان لەناو دەبات."
        raw_qualifier = "بەڵام نەک بەو شێوەیە، بەڵکو کاری نوێش دروست دەکات."
        n1 = _node("n1", raw_claim, 0, 5_000, claim_kind="claim", salience=0.92)
        n2 = _node("n2", raw_qualifier, 5_100, 10_000, claim_kind="qualification", salience=0.45)

        graph = StoryContextGraph((n1, n2), dialect="ckb")

        # Invariant #1: canonical speech text untouched.
        assert graph.get_node("n1").text == raw_claim
        assert graph.get_node("n2").text == raw_qualifier

        # Selecting n1 alone drops its Sorani negation qualifier (بەڵام / نەک) -> reversal trap!
        rep_only_claim = verify_context_closure(("n1",), graph)
        assert not rep_only_claim.is_closed
        assert rep_only_claim.has_meaning_reversal
        assert "n2" in rep_only_claim.missing_node_ids
        assert any(v.kind == "missing_negation_qualifier" for v in rep_only_claim.violations)

        # Selecting n2 alone drops the qualified claim.
        rep_only_qual = verify_context_closure(("n2",), graph)
        assert not rep_only_qual.is_closed
        assert "n1" in rep_only_qual.missing_node_ids

        # Selecting both closes the pair cleanly.
        rep_closed = verify_context_closure(("n1", "n2"), graph)
        assert rep_closed.is_closed
        assert not rep_closed.has_meaning_reversal
        assert rep_closed.violations == ()

    def test_sorani_conditional_and_referent_closure(self) -> None:
        n1 = _node(
            "n1",
            "ئەگەر سیستەمی پەروەردە چاک نەکرێت،",
            0,
            6_000,
            claim_kind="premise",
            salience=0.40,
        )
        n2 = _node(
            "n2",
            "داهاتووی گەنجان دەکەوێتە مەترسییەوە.",
            6_100,
            12_000,
            claim_kind="claim",
            salience=0.90,
        )
        n3 = _node(
            "n3",
            "ئەو کێشەیە پێویستی بە بڕیاری خێرا هەیە.",
            12_100,
            18_000,
            claim_kind="payoff",
            salience=0.88,
        )
        graph = StoryContextGraph((n1, n2, n3), dialect="ckb")

        # Picking n2 without conditional premise n1 (ئەگەر) flags missing_conditional_premise.
        rep_n2 = verify_context_closure(("n2",), graph)
        assert not rep_n2.is_closed
        assert rep_n2.has_meaning_reversal
        assert "n1" in rep_n2.missing_node_ids
        assert any(v.kind == "missing_conditional_premise" for v in rep_n2.violations)

        # Picking n3 without antecedent n2 (ئەو) flags unresolved_referent.
        rep_n3 = verify_context_closure(("n3",), graph)
        assert not rep_n3.is_closed
        assert "n2" in rep_n3.missing_node_ids
        assert any(v.kind == "unresolved_referent" for v in rep_n3.violations)
        assert rep_n3.unresolved_referents

        # Selecting (n1, n2, n3) is completely closed.
        rep_all = verify_context_closure(("n1", "n2", "n3"), graph)
        assert rep_all.is_closed

    def test_sorani_postposed_conditional_and_attribution_caught(self) -> None:
        a1 = _node("a1", "دکتۆر کاروان لە چاوپێکەوتنەکەدا وتی:", 0, 4_000, claim_kind="attribution")
        a2 = _node("a2", "بەرهەمهێنان دوو هێندە دەبێت.", 4_100, 9_000, claim_kind="claim")
        a3 = _node(
            "a3",
            "تەنها ئەگەر گەندەڵی کارگێڕی نەهێڵدرێت.",
            9_100,
            14_000,
            claim_kind="premise",
        )
        graph = StoryContextGraph((a1, a2, a3), dialect="ckb")

        # Selecting a2 alone drops BOTH Sorani attribution (وتی) and postposed condition!
        rep = verify_context_closure(("a2",), graph)
        assert not rep.is_closed
        assert rep.has_meaning_reversal
        assert set(rep.missing_node_ids) == {"a1", "a3"}
        kinds = {v.kind for v in rep.violations}
        assert {"missing_attribution", "missing_conditional_premise"}.issubset(kinds)

        assert verify_context_closure(("a1", "a2", "a3"), graph).is_closed

    def test_english_arabic_persian_negation_conditional_attribution_cues(self) -> None:
        en_nodes = (
            _node("e0", "Dr. Alan claimed in his paper:", 0, 3_000, claim_kind="attribution"),
            _node("e1", "We should abolish homework completely.", 3_100, 6_500, claim_kind="claim"),
            _node(
                "e2",
                "But that is not what I actually endorse.",
                6_600,
                10_000,
                claim_kind="qualification",
            ),
            _node(
                "e3", "If teachers receive proper training,", 10_500, 14_000, claim_kind="premise"
            ),
            _node("e4", "student scores double within a year.", 14_100, 18_000, claim_kind="claim"),
        )
        en_graph = StoryContextGraph(en_nodes, dialect="en")

        # e1 alone drops BOTH attribution e0 AND negation qualifier e2!
        rep_e1 = verify_context_closure(("e1",), en_graph)
        assert not rep_e1.is_closed
        assert rep_e1.has_meaning_reversal
        assert set(rep_e1.missing_node_ids) == {"e0", "e2"}
        kinds = {v.kind for v in rep_e1.violations}
        assert "missing_attribution" in kinds
        assert "missing_negation_qualifier" in kinds

        # e4 alone drops English conditional premise e3 ("If ...").
        rep_e4 = verify_context_closure(("e4",), en_graph)
        assert not rep_e4.is_closed
        assert any(v.kind == "missing_conditional_premise" for v in rep_e4.violations)

        # Verify Arabic and Persian lexical cue detection directly.
        ar_cue = detect_discourse_cues("ولكن هذا ليس صحيحا أبدا", dialect="ar")
        assert ar_cue.starts_with_contrastive
        assert ar_cue.has_negation_cue
        assert ar_cue.leading_referent is not None

        fa_cue = detect_discourse_cues("اگر برنامه نداشته باشیم نتیجه نمیگیریم", dialect="fa")
        assert fa_cue.has_conditional_cue
        assert fa_cue.has_negation_cue

        fa_attr_zwnj = detect_discourse_cues("دکتر علی می‌گوید این اشتباه است", dialect="fa")
        assert fa_attr_zwnj.has_attribution_cue
        fa_attr_spaced = detect_discourse_cues("کارشناسان می گویند این روش کافی نیست", dialect="fa")
        assert fa_attr_spaced.has_attribution_cue
        assert fa_attr_spaced.has_negation_cue

        ar_cond = detect_discourse_cues("إذا تغير القانون سيتحسن الاقتصاد", dialect="ar")
        assert ar_cond.has_conditional_cue

    def test_filler_before_forward_conditional_does_not_emit_false_negation_qualifier(
        self,
    ) -> None:
        # Regression test: leading conjunction/filler ("و") before a forward conditional
        # ("ئەگەر ... چاک نەکرێت") must not attach a false negation_qualifier onto n1.
        n1 = _node("n1", "ئەمڕۆ کارەکانمان باش بوون.", 0, 4_000, claim_kind="statement")
        n2 = _node("n2", "و ئەگەر سیستەمەکە چاک نەکرێت،", 4_100, 8_000, claim_kind="premise")
        n3 = _node("n3", "داهاتوو تێک دەچێت.", 8_100, 12_000, claim_kind="claim")
        graph = StoryContextGraph((n1, n2, n3), dialect="ckb")

        assert not any(
            e.dependent_node_id == "n1"
            and e.required_node_id == "n2"
            and e.edge_kind == "negation_qualifier"
            for e in graph.edges
        )
        rep_n1 = verify_context_closure(("n1",), graph)
        assert rep_n1.is_closed
        assert not rep_n1.has_meaning_reversal

        # Consequent n3 still depends on conditional premise n2.
        rep_n3 = verify_context_closure(("n3",), graph)
        assert not rep_n3.is_closed
        assert any(v.kind == "missing_conditional_premise" for v in rep_n3.violations)

    def test_on_screen_context_and_dangling_unresolved_referent(self) -> None:
        n1 = _node(
            "n1",
            "ئەو بڕیارە کاریگەری گەورەی هەیە.",
            0,
            5_000,
            unresolved_referents=("ئەو بڕیارە",),
        )
        n2 = _node("n2", "ئەنجامەکەی لە بازاڕدا دیارە.", 5_100, 10_000)
        graph = StoryContextGraph(
            (n1, n2),
            explicit_edges=(
                ContextDependencyEdge(
                    dependent_node_id="n2",
                    required_node_id="n1",
                    edge_kind="setup_premise",
                    rationale="n2 states outcome of n1",
                ),
            ),
        )

        # Dangling referent on episode-initial n1 flagged unless satisfied on-screen.
        rep_dangling = verify_context_closure(("n1",), graph)
        assert not rep_dangling.is_closed
        assert any(v.kind == "unresolved_referent" for v in rep_dangling.violations)

        rep_with_card = verify_context_closure(
            ("n1",), graph, on_screen_context_ids=("ئەو بڕیارە",)
        )
        assert rep_with_card.is_closed
        assert "referent:ئەو بڕیارە" in rep_with_card.satisfied_by_on_screen_context

        # Missing setup_premise satisfied via on_screen_context_ids=("n1",).
        rep_n2_card = verify_context_closure(("n2",), graph, on_screen_context_ids=("n1",))
        assert rep_n2_card.is_closed
        assert "n1" in rep_n2_card.satisfied_by_on_screen_context

    def test_explicit_edges_and_fail_stop_validation(self) -> None:
        n1 = _node("n1", "سەرەتای چیرۆکەکە لێرەوە دەست پێ دەکات.", 0, 5_000, claim_kind="setup")
        n2 = _node(
            "n2", "دواتر ئەنجامە سەرسوڕهێنەرەکە دەرکەوت.", 20_000, 26_000, claim_kind="payoff"
        )

        edge = ContextDependencyEdge(
            dependent_node_id="n2",
            required_node_id="n1",
            edge_kind="callback_payoff",
            rationale="payoff calls back to opening story setup",
        )
        graph = StoryContextGraph((n1, n2), explicit_edges=(edge,))
        rep = verify_context_closure(("n2",), graph)
        assert not rep.is_closed
        assert any(v.kind == "missing_callback_payoff" for v in rep.violations)

        with pytest.raises(StoryContextGraphError):
            ContextDependencyEdge("n1", "n1", "setup_premise", "self-loop")
        with pytest.raises(StoryContextGraphError):
            StoryContextGraph((n1,), explicit_edges=(edge,))
        with pytest.raises(StoryContextGraphError):
            verify_context_closure(("unknown_id",), graph)

    def test_cross_episode_splicing_refused_unless_authorized_with_temporal_distinction(
        self,
    ) -> None:
        ep1_a = _node("a1", "یەکەم بڕیار لە ساڵی ٢٠٢٤ دەرچوو.", 0, 15_000, episode_id="ep_2024")
        ep2_a = _node("b1", "دووەم بڕیار لە ساڵی ٢٠٢٦ دەرچوو.", 0, 15_000, episode_id="ep_2026")
        graph = StoryContextGraph((ep1_a, ep2_a))

        # 1. Neither rights nor temporal distinction -> refused (both violations present).
        rep_none = verify_context_closure(("a1", "b1"), graph)
        assert not rep_none.is_closed
        assert rep_none.cross_episode_splice
        assert not rep_none.cross_episode_authorized
        assert not rep_none.has_temporal_distinction
        v_kinds = {v.kind for v in rep_none.violations}
        assert "missing_cross_episode_rights" in v_kinds
        assert "missing_temporal_distinction" in v_kinds

        # 2. Rights granted WITHOUT visible temporal distinction -> still refused!
        rep_rights_only = verify_context_closure(
            ("a1", "b1"), graph, allowed_episode_ids=("ep_2024", "ep_2026")
        )
        assert not rep_rights_only.is_closed
        assert rep_rights_only.cross_episode_authorized
        assert not rep_rights_only.has_temporal_distinction
        assert all(v.kind == "missing_temporal_distinction" for v in rep_rights_only.violations)

        # 3. Both explicit rights AND visible temporal distinction -> passes!
        rep_ok = verify_context_closure(
            ("a1", "b1"),
            graph,
            allowed_episode_ids=("ep_2024", "ep_2026"),
            on_screen_context_ids=(
                temporal_context_id("ep_2024"),
                temporal_context_id("ep_2026"),
            ),
        )
        assert rep_ok.is_closed
        assert rep_ok.cross_episode_authorized
        assert rep_ok.has_temporal_distinction

        # 4. Beam search with allow_cross_episode=False refuses cross-episode splicing even
        # though each episode alone is 15s (< 25s min_duration_ms).
        no_splice = assemble_story_beam(
            graph,
            min_duration_ms=25_000,
            max_duration_ms=45_000,
            allow_cross_episode=False,
        )
        assert no_splice == ()

        # 5. allow_cross_episode=True without rights or temporal distinction raises fail-stop!
        with pytest.raises(StoryContextGraphError):
            assemble_story_beam(
                graph,
                min_duration_ms=25_000,
                max_duration_ms=45_000,
                allow_cross_episode=True,
            )
        with pytest.raises(StoryContextGraphError):
            assemble_story_beam(
                graph,
                min_duration_ms=25_000,
                max_duration_ms=45_000,
                allow_cross_episode=True,
                allowed_episode_ids=("ep_2024", "ep_2026"),
            )

        # 6. allow_cross_episode=True with BOTH rights and temporal distinction succeeds cleanly.
        authorized = assemble_story_beam(
            graph,
            min_duration_ms=25_000,
            max_duration_ms=45_000,
            allow_cross_episode=True,
            allowed_episode_ids=("ep_2024", "ep_2026"),
            on_screen_context_ids=(
                temporal_context_id("ep_2024"),
                temporal_context_id("ep_2026"),
            ),
        )
        assert len(authorized) == 1
        assert authorized[0].episode_ids == ("ep_2024", "ep_2026")
        assert authorized[0].closure_report.is_closed
        assert authorized[0].closure_report.has_temporal_distinction


class TestBoundedStoryBeamAssembler:
    def test_beam_search_repairs_premises_and_ablation_exposes_closure_gap(self) -> None:
        # High-salience claims depend on lower-salience conditional/negation/antecedent nodes.
        # In ablated mode (include_context_edges=False), greedy salience packing skips the
        # low-salience context nodes and produces an unclosed/meaning-reversed edit!
        # In context-closed mode (include_context_edges=True), beam search repairs every
        # missing dependency while strictly honoring [min_duration_ms, max_duration_ms].
        nodes = (
            _node(
                "s1",
                "ئەگەر بازاڕی ناوخۆ پشتگیری نەکرێت،",
                0,
                6_000,
                claim_kind="premise",
                salience=0.20,
            ),
            _node(
                "s2",
                "بەرهەمهێنانی خۆماڵی بە تەواوی دەوەستێت.",
                6_100,
                14_100,
                claim_kind="claim",
                salience=0.95,
            ),
            _node(
                "s3",
                "بەڵام نەک لە هەموو کەرتەکاندا، تەنها کشتوکاڵ مەترسی هەیە.",
                14_200,
                20_200,
                claim_kind="qualification",
                salience=0.22,
            ),
            _node(
                "s4",
                "بۆیە چارەسەری سەرەکی دابینکردنی قەرزی بێ سوودە.",
                20_300,
                28_300,
                claim_kind="payoff",
                salience=0.93,
            ),
            _node(
                "s5",
                "تەکنەلۆژیای نوێ دەرفەتی کار بۆ گەنجان زیاد دەکات.",
                28_400,
                38_400,
                claim_kind="claim",
                salience=0.80,
            ),
            _node(
                "s6",
                "هەروەها پەروەردەی دیجیتاڵی ڕۆڵێکی گەورەی هەیە.",
                38_500,
                48_500,
                claim_kind="statement",
                salience=0.68,
            ),
            _node(
                "s7",
                "پشتگیریکردنی گەنجان باشترین وەبەرهێنانە بۆ داهاتوو.",
                48_600,
                58_600,
                claim_kind="payoff",
                salience=0.72,
            ),
        )
        graph = StoryContextGraph(nodes, dialect="ckb")

        closed_cands = assemble_story_beam(
            graph,
            min_duration_ms=25_000,
            max_duration_ms=36_000,
            beam_width=8,
            max_candidates=4,
            include_context_edges=True,
            dialect="ckb",
        )
        ablated_cands = assemble_story_beam(
            graph,
            min_duration_ms=25_000,
            max_duration_ms=36_000,
            beam_width=8,
            max_candidates=4,
            include_context_edges=False,
            dialect="ckb",
        )

        assert closed_cands
        assert ablated_cands
        assert len(closed_cands) <= 4
        assert len(ablated_cands) <= 4

        # Every candidate in both modes honors duration bounds and canonical immutable text.
        for cand in (*closed_cands, *ablated_cands):
            assert 25_000 <= cand.duration_ms <= 36_000
            assert sum(ti.duration_ms for ti in cand.token_intervals) == cand.duration_ms
            for ti in cand.token_intervals:
                assert ti.text == graph.get_node(ti.node_id).text
                assert ti.token_ids == graph.get_node(ti.node_id).token_ids

        # Context-closed mode guarantees 100% closure (0 violations, 0 meaning reversals).
        for cand in closed_cands:
            assert cand.include_context_edges is True
            assert cand.closure_report.is_closed
            assert not cand.closure_report.has_meaning_reversal
            assert cand.closure_report.violations == ()

        # At least one context-closed candidate pulled in repaired premises/qualifiers when
        # selecting the high-salience dependent arc (s1..s4 = 28s!).
        repaired_arc = [c for c in closed_cands if "s2" in c.node_ids]
        assert repaired_arc
        assert {"s1", "s2", "s3"}.issubset(set(repaired_arc[0].node_ids))
        assert repaired_arc[0].repaired_node_ids

        # Ablated mode greedily packs high-salience nodes (s2, s4, s5, s6, s7) and drops low-
        # salience premise/qualifier (s1, s3), creating a measurable closure defect!
        top_ablated = ablated_cands[0]
        assert top_ablated.include_context_edges is False
        assert not top_ablated.closure_report.is_closed
        assert top_ablated.closure_report.has_meaning_reversal
        assert len(top_ablated.closure_report.violations) > 0

        # Measurable aggregate closure difference across returned beam candidates.
        closed_violation_total = sum(len(c.closure_report.violations) for c in closed_cands)
        ablated_violation_total = sum(len(c.closure_report.violations) for c in ablated_cands)
        assert closed_violation_total == 0
        assert ablated_violation_total > closed_violation_total

        # Permitted alternatives & rationale populated and JSON-serializable.
        assert closed_cands[0].rationale
        assert isinstance(closed_cands[0].to_dict(), dict)
        if len(closed_cands) > 1:
            assert closed_cands[0].permitted_alternatives


# ---------------------------------------------------------------------------
# Section 3B: Semi-Markov DP Virtual Camera & L/J-Cut Reaction Planner
# ---------------------------------------------------------------------------


def _two_cam_setup(duration_ms: int = 12_000) -> tuple[CameraSourceOption, CameraSourceOption]:
    cam_a = CameraSourceOption(
        camera_id="cam_a",
        track_id="host",
        scale="closeup",
        start_ms=0,
        end_ms=duration_ms,
        speaker_visible_score=0.95,
        face_identity_confidence=0.95,
        eyeline_dir="right",
        is_reverse_angle=False,
    )
    cam_b = CameraSourceOption(
        camera_id="cam_b",
        track_id="guest",
        scale="closeup",
        start_ms=0,
        end_ms=duration_ms,
        speaker_visible_score=0.95,
        face_identity_confidence=0.95,
        eyeline_dir="left",
        is_reverse_angle=True,
    )
    return (cam_a, cam_b)


class TestEditorialCameraSafety:
    def test_refuses_non_contemporaneous_fabricated_reaction(self) -> None:
        cams = _two_cam_setup(10_000)
        turns = (SpeakerTurnSpan(0, 10_000, "host"),)
        fabricated = ContemporaneousReaction(
            start_ms=4_000,
            end_ms=6_000,
            source_start_ms=42_000,  # Fabricated from elsewhere in the podcast!
            source_end_ms=44_000,
            listener_track_id="guest",
            energy=0.95,
            kind="laugh",
        )
        # Strictly refused even when use_reaction_evidence=False!
        for use_rx in (True, False):
            with pytest.raises(EditorialCameraError, match="non-contemporaneous"):
                plan_camera_semi_markov(
                    10_000,
                    cams,
                    turns,
                    reactions=(fabricated,),
                    use_reaction_evidence=use_rx,
                )

    def test_refuses_reaction_lacking_simultaneous_pixels_in_single_camera_mode(self) -> None:
        single_cam = (
            CameraSourceOption(
                camera_id="cam_only_host",
                track_id="host",
                scale="medium",
                start_ms=0,
                end_ms=10_000,
                speaker_visible_score=0.95,
                face_identity_confidence=0.95,
                eyeline_dir="center",
                is_reverse_angle=False,
            ),
        )
        turns = (SpeakerTurnSpan(0, 10_000, "host"),)
        rx = ContemporaneousReaction(
            start_ms=4_000,
            end_ms=6_000,
            source_start_ms=4_000,
            source_end_ms=6_000,
            listener_track_id="guest",
            energy=0.9,
            kind="laugh",
        )
        with pytest.raises(EditorialCameraError, match="simultaneous source pixels"):
            plan_camera_semi_markov(10_000, single_cam, turns, reactions=(rx,))

        # Conversely, a genuine simultaneous wide two-shot showing both tracks passes verification.
        wide_both = (
            CameraSourceOption(
                camera_id="cam_wide",
                track_id="host",
                scale="wide",
                start_ms=0,
                end_ms=10_000,
                speaker_visible_score=0.85,
                face_identity_confidence=0.90,
                eyeline_dir="center",
                is_reverse_angle=False,
                visible_track_ids=("host", "guest"),
            ),
        )
        verify_contemporaneous_reactions((rx,), wide_both, duration_ms=10_000)

    def test_split_50_50_requires_explicit_listener_track_coverage(self) -> None:
        # Regression test: split_50_50 without visible_track_ids must never silently accept
        # an unverified/ghost listener_track_id in multi-camera mode.
        cams = (
            CameraSourceOption(
                camera_id="cam_host",
                track_id="host",
                scale="closeup",
                start_ms=0,
                end_ms=8_000,
                speaker_visible_score=0.95,
                face_identity_confidence=0.95,
                eyeline_dir="right",
                is_reverse_angle=False,
            ),
            CameraSourceOption(
                camera_id="cam_split",
                track_id="host",
                scale="split_50_50",
                start_ms=0,
                end_ms=8_000,
                speaker_visible_score=0.85,
                face_identity_confidence=0.90,
                eyeline_dir="center",
                is_reverse_angle=False,
            ),
        )
        ghost_rx = ContemporaneousReaction(
            start_ms=2_000,
            end_ms=4_000,
            source_start_ms=2_000,
            source_end_ms=4_000,
            listener_track_id="GHOST_SPEAKER",
            energy=0.9,
            kind="laugh",
        )
        with pytest.raises(EditorialCameraError, match="simultaneous source pixels"):
            plan_camera_semi_markov(8_000, cams, (SpeakerTurnSpan(0, 8_000, "host"),), (ghost_rx,))

        # Explicit visible_track_ids=("host", "guest") cleanly authorizes real guest reaction.
        cams_verified = (
            cams[0],
            CameraSourceOption(
                camera_id="cam_split",
                track_id="host",
                scale="split_50_50",
                start_ms=0,
                end_ms=8_000,
                speaker_visible_score=0.85,
                face_identity_confidence=0.90,
                eyeline_dir="center",
                is_reverse_angle=False,
                visible_track_ids=("host", "guest"),
            ),
        )
        real_rx = ContemporaneousReaction(
            start_ms=2_000,
            end_ms=4_000,
            source_start_ms=2_000,
            source_end_ms=4_000,
            listener_track_id="guest",
            energy=0.9,
            kind="laugh",
        )
        verify_contemporaneous_reactions((real_rx,), cams_verified, duration_ms=8_000)

    def test_prunes_weak_identity_and_missing_reverse_angle_options(self) -> None:
        cam_host = CameraSourceOption(
            camera_id="cam_host",
            track_id="host",
            scale="closeup",
            start_ms=0,
            end_ms=8_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.94,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_weak_id = CameraSourceOption(
            camera_id="cam_guest_weak",
            track_id="guest",
            scale="closeup",
            start_ms=0,
            end_ms=8_000,
            speaker_visible_score=0.98,
            face_identity_confidence=0.32,  # Below min_face_identity=0.55
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        cam_missing_rev = CameraSourceOption(
            camera_id="cam_guest_missing",
            track_id="guest",
            scale="closeup",
            start_ms=0,
            end_ms=8_000,
            speaker_visible_score=0.98,
            face_identity_confidence=0.96,
            eyeline_dir="left",
            is_reverse_angle=True,
            has_simultaneous_pixels=False,
        )
        turns = (SpeakerTurnSpan(0, 4_000, "host"), SpeakerTurnSpan(4_000, 8_000, "guest"))

        plan = plan_camera_semi_markov(
            8_000,
            (cam_host, cam_weak_id, cam_missing_rev),
            turns,
            min_face_identity=0.55,
        )
        reasons = {p.camera_id: p.reason for p in plan.pruned_options}
        assert reasons == {
            "cam_guest_weak": "weak_face_identity",
            "cam_guest_missing": "missing_reverse_angle",
        }
        # Never selects pruned cameras; holds lone valid camera cleanly across 8s (> 6s max_hold).
        assert all(s.camera_id == "cam_host" for s in plan.shots)
        assert plan.shots[0].start_ms == 0 and plan.shots[-1].end_ms == 8_000

        # Pruning ALL options raises strict fail-stop error (zero silent fallback).
        with pytest.raises(EditorialCameraError):
            plan_camera_semi_markov(
                8_000,
                (cam_weak_id, cam_missing_rev),
                turns,
                min_face_identity=0.55,
            )


class TestSemiMarkovCameraPlanner:
    def test_generates_genuine_l_cut_and_j_cut_with_verified_handles_and_clean_ablation(
        self,
    ) -> None:
        # Three speaker turns across 15s:
        # - Turn 1 (0..5000, host) ends with a punchline beat at 4700ms -> motivates an L-cut
        #   holding cam_a +600ms across guest's speech start (cut at 5600ms)!
        # - Turn 2 (5000..10000, guest) transitions cleanly into Turn 3 (10000..15000, host)
        #   with an escalation beat at 10000ms -> motivates a J-cut pre-cutting cam_a -500ms
        #   before host starts speaking (cut at 9500ms)!
        cams = _two_cam_setup(15_000)
        turns = (
            SpeakerTurnSpan(0, 5_000, "host"),
            SpeakerTurnSpan(5_000, 10_000, "guest"),
            SpeakerTurnSpan(10_000, 15_000, "host"),
        )
        beats = (
            EditorialBeatMarker(at_ms=4_700, role="punchline"),
            EditorialBeatMarker(at_ms=10_000, role="escalation"),
        )

        plan_lj = plan_camera_semi_markov(
            15_000,
            cams,
            turns,
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            l_cut_lead_ms=600,
            j_cut_lead_ms=500,
            step_ms=250,
        )

        # Timeline partition & hold-duration invariants.
        assert plan_lj.shots[0].start_ms == 0
        assert plan_lj.shots[-1].end_ms == 15_000
        for prev, curr in zip(plan_lj.shots, plan_lj.shots[1:], strict=False):
            assert prev.end_ms == curr.start_ms
        for shot in plan_lj.shots:
            assert 1_500 <= shot.duration_ms <= 6_000

        assert plan_lj.l_cut_count >= 1
        assert plan_lj.j_cut_count >= 1
        assert plan_lj.eyeline_violation_count == 0

        l_cuts = [s for s in plan_lj.shots if s.cut_type == "l_cut"]
        j_cuts = [s for s in plan_lj.shots if s.cut_type == "j_cut"]
        assert 0 < l_cuts[0].av_offset_ms <= 600
        assert l_cuts[0].handle_ms == l_cuts[0].av_offset_ms
        assert l_cuts[0].start_ms == 5_000 + l_cuts[0].handle_ms
        assert -500 <= j_cuts[0].av_offset_ms < 0
        assert j_cuts[0].handle_ms == -j_cuts[0].av_offset_ms
        assert j_cuts[0].start_ms == 10_000 - j_cuts[0].handle_ms

        # Beats baseline speaker-locked straight cuts on total score!
        assert plan_lj.total_score > plan_lj.baseline_score
        assert all(
            s.cut_type in {"initial", "straight"} for s in plan_lj.baseline_speaker_locked_shots
        )

        # Ablation: allow_anticipatory_cuts=False removes all L-cuts and J-cuts cleanly!
        plan_straight = plan_camera_semi_markov(
            15_000,
            cams,
            turns,
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
            l_cut_lead_ms=600,
            j_cut_lead_ms=500,
            step_ms=250,
        )
        assert plan_straight.l_cut_count == 0
        assert plan_straight.j_cut_count == 0
        assert [s.start_ms for s in plan_straight.shots] == [0, 5_000, 10_000]

    def test_reaction_evidence_cutaway_and_ablation(self) -> None:
        cams = _two_cam_setup(10_000)
        turns = (SpeakerTurnSpan(0, 10_000, "host"),)
        rx = ContemporaneousReaction(
            start_ms=4_500,
            end_ms=6_500,
            source_start_ms=4_500,
            source_end_ms=6_500,
            listener_track_id="guest",
            energy=0.95,
            kind="laugh",
        )
        beats = (EditorialBeatMarker(at_ms=4_200, role="punchline"),)

        plan_with_rx = plan_camera_semi_markov(
            10_000,
            cams,
            turns,
            reactions=(rx,),
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            use_reaction_evidence=True,
        )
        plan_no_rx = plan_camera_semi_markov(
            10_000,
            cams,
            turns,
            reactions=(rx,),
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            use_reaction_evidence=False,
        )

        # With reaction evidence: captures full listener laugh on reverse-angle guest camera.
        assert any(s.camera_id == "cam_b" and s.reaction_captured for s in plan_with_rx.shots)
        assert plan_with_rx.reaction_coverage_ms >= 2_000
        assert plan_with_rx.baseline_reaction_coverage_ms == 0
        assert plan_with_rx.total_score > plan_with_rx.baseline_score

        # Without reaction evidence: reported reaction_coverage_ms stays honest (equals exact
        # physical overlap of emitted guest shots with rx) and is strictly lower than with_rx!
        actual_no_rx_overlap = sum(
            max(0, min(s.end_ms, rx.end_ms) - max(s.start_ms, rx.start_ms))
            for s in plan_no_rx.shots
            if s.camera_id == "cam_b"
        )
        assert plan_no_rx.reaction_coverage_ms == actual_no_rx_overlap
        for shot in plan_no_rx.shots:
            shot_ov = (
                max(0, min(shot.end_ms, rx.end_ms) - max(shot.start_ms, rx.start_ms))
                if shot.camera_id == "cam_b"
                else 0
            )
            assert shot.reaction_captured == (shot_ov > 0)
        assert plan_with_rx.reaction_coverage_ms > plan_no_rx.reaction_coverage_ms

        # When a second speaker camera (medium) avoids forced listener cutaways, ablated
        # mode achieves 0ms reaction coverage while reaction-aware mode still cuts to cam_b!
        cam_host_med = CameraSourceOption(
            camera_id="cam_a_med",
            track_id="host",
            scale="medium",
            start_ms=0,
            end_ms=10_000,
            speaker_visible_score=0.90,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        plan_3cam_with_rx = plan_camera_semi_markov(
            10_000,
            (*cams, cam_host_med),
            turns,
            reactions=(rx,),
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            use_reaction_evidence=True,
        )
        plan_3cam_no_rx = plan_camera_semi_markov(
            10_000,
            (*cams, cam_host_med),
            turns,
            reactions=(rx,),
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            use_reaction_evidence=False,
        )
        assert plan_3cam_with_rx.reaction_coverage_ms >= 2_000
        assert plan_3cam_no_rx.reaction_coverage_ms == 0

        # Decision log records genuinely feasible counterfactual alternatives.
        assert len(plan_3cam_with_rx.decision_log) == len(plan_3cam_with_rx.shots)
        for rec in plan_3cam_with_rx.decision_log:
            assert rec.feasible_alternatives
        assert isinstance(plan_3cam_with_rx.to_dict(), dict)

    def test_eyeline_continuity_prefers_opposing_reverse_angle_over_same_side_jump(self) -> None:
        cam_host = CameraSourceOption(
            camera_id="cam_host",
            track_id="host",
            scale="closeup",
            start_ms=0,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        # Two identical-quality guest cameras differing ONLY in eyeline continuity!
        cam_guest_coherent = CameraSourceOption(
            camera_id="cam_guest_left",
            track_id="guest",
            scale="closeup",
            start_ms=0,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="left",  # Opposing right <-> left: 180-degree coherent!
            is_reverse_angle=True,
        )
        cam_guest_violation = CameraSourceOption(
            camera_id="cam_guest_right_bad",
            track_id="guest",
            scale="closeup",
            start_ms=0,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",  # Same-side right -> right: 180-degree violation!
            is_reverse_angle=True,
        )
        turns = (SpeakerTurnSpan(0, 5_000, "host"), SpeakerTurnSpan(5_000, 10_000, "guest"))

        plan = plan_camera_semi_markov(
            10_000,
            (cam_host, cam_guest_coherent, cam_guest_violation),
            turns,
            allow_anticipatory_cuts=False,
        )
        assert plan.eyeline_violation_count == 0
        assert [s.camera_id for s in plan.shots] == ["cam_host", "cam_guest_left"]

    def test_handle_verification_blocks_j_cut_without_preroll_coverage(self) -> None:
        # cam_b only starts at 5000ms (zero pre-roll before turn start!) -> J-cut at 4500ms
        # must NOT be hallucinated!
        cam_a = CameraSourceOption(
            camera_id="cam_a",
            track_id="host",
            scale="closeup",
            start_ms=0,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_b_no_preroll = CameraSourceOption(
            camera_id="cam_b",
            track_id="guest",
            scale="closeup",
            start_ms=5_000,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        turns = (SpeakerTurnSpan(0, 5_000, "host"), SpeakerTurnSpan(5_000, 10_000, "guest"))

        plan = plan_camera_semi_markov(
            10_000,
            (cam_a, cam_b_no_preroll),
            turns,
            allow_anticipatory_cuts=True,
            j_cut_lead_ms=500,
            l_cut_lead_ms=600,
        )
        assert plan.j_cut_count == 0
        guest_shots = [s for s in plan.shots if s.camera_id == "cam_b"]
        assert guest_shots
        assert guest_shots[0].start_ms >= 5_000

    def test_infeasible_hold_bounds_and_coverage_gap_fail_stop(self) -> None:
        cams = _two_cam_setup(6_000)
        turns = (SpeakerTurnSpan(0, 6_000, "host"),)

        # 6000ms cannot be partitioned into shots of length [4000, 5000].
        with pytest.raises(EditorialCameraError, match="infeasible"):
            plan_camera_semi_markov(6_000, cams, turns, min_hold_ms=4_000, max_hold_ms=5_000)

        # Timeline gap in camera coverage raises EditorialCameraError.
        gapped = (
            CameraSourceOption(
                camera_id="cam_a",
                track_id="host",
                scale="closeup",
                start_ms=0,
                end_ms=3_000,
                speaker_visible_score=0.9,
                face_identity_confidence=0.9,
                eyeline_dir="right",
                is_reverse_angle=False,
            ),
            CameraSourceOption(
                camera_id="cam_b",
                track_id="guest",
                scale="closeup",
                start_ms=4_000,
                end_ms=8_000,
                speaker_visible_score=0.9,
                face_identity_confidence=0.9,
                eyeline_dir="left",
                is_reverse_angle=True,
            ),
        )
        with pytest.raises(EditorialCameraError, match="no valid non-pruned camera covers"):
            plan_camera_semi_markov(8_000, gapped, (SpeakerTurnSpan(0, 8_000, "host"),))

    def test_reaction_j_cut_and_l_cut_reaction_tail_on_60s_timeline(self) -> None:
        # Verify J-cut anticipation directly into a listener reaction AND L-cut holding a
        # listener reaction across incoming speech start, plus performance on a full 60s clip.
        duration_ms = 60_000
        cam_host = CameraSourceOption(
            camera_id="cam_host",
            track_id="host",
            scale="closeup",
            start_ms=0,
            end_ms=duration_ms,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_guest = CameraSourceOption(
            camera_id="cam_guest",
            track_id="guest",
            scale="closeup",
            start_ms=0,
            end_ms=duration_ms,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        cam_wide = CameraSourceOption(
            camera_id="cam_wide",
            track_id="host",
            scale="wide",
            start_ms=0,
            end_ms=duration_ms,
            speaker_visible_score=0.80,
            face_identity_confidence=0.90,
            eyeline_dir="center",
            is_reverse_angle=False,
            visible_track_ids=("host", "guest"),
        )
        turns = tuple(
            SpeakerTurnSpan(i * 5_000, (i + 1) * 5_000, "host" if i % 2 == 0 else "guest")
            for i in range(12)
        )
        # Guest laughs inside host's turn [10_000..15_000], host reacts inside guest's turn
        # [35_000..40_000].
        reactions = (
            ContemporaneousReaction(
                start_ms=11_500,
                end_ms=13_500,
                source_start_ms=11_500,
                source_end_ms=13_500,
                listener_track_id="guest",
                energy=0.95,
                kind="laugh",
            ),
            ContemporaneousReaction(
                start_ms=36_500,
                end_ms=38_500,
                source_start_ms=36_500,
                source_end_ms=38_500,
                listener_track_id="host",
                energy=0.92,
                kind="nod_surprise",
            ),
        )
        beats = (
            EditorialBeatMarker(at_ms=4_700, role="punchline"),
            EditorialBeatMarker(at_ms=24_800, role="payoff"),
            EditorialBeatMarker(at_ms=30_000, role="escalation"),
        )

        plan = plan_camera_semi_markov(
            duration_ms,
            (cam_host, cam_guest, cam_wide),
            turns,
            reactions=reactions,
            beats=beats,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            use_reaction_evidence=True,
        )

        assert plan.shots[0].start_ms == 0
        assert plan.shots[-1].end_ms == duration_ms
        for prev, curr in zip(plan.shots, plan.shots[1:], strict=False):
            assert prev.end_ms == curr.start_ms
        for shot in plan.shots:
            assert 1_500 <= shot.duration_ms <= 6_000

        assert plan.l_cut_count >= 1
        assert plan.j_cut_count >= 1
        assert plan.reaction_coverage_ms >= 3_000
        assert plan.eyeline_violation_count == 0
        assert plan.total_score > plan.baseline_score

    def test_same_track_same_scale_jump_cut_penalized(self) -> None:
        # Two same-track closeup cameras (jump cut!) vs a medium-to-closeup scale step.
        cam_host_a = CameraSourceOption(
            camera_id="cam_host_cu_1",
            track_id="host",
            scale="closeup",
            start_ms=0,
            end_ms=5_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_host_b_jump = CameraSourceOption(
            camera_id="cam_host_cu_2",
            track_id="host",
            scale="closeup",
            start_ms=5_000,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_host_med = CameraSourceOption(
            camera_id="cam_host_med",
            track_id="host",
            scale="medium",
            start_ms=5_000,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        turns = (SpeakerTurnSpan(0, 10_000, "host"),)

        plan = plan_camera_semi_markov(
            10_000,
            (cam_host_a, cam_host_b_jump, cam_host_med),
            turns,
            allow_anticipatory_cuts=False,
        )
        # Chooses meaningful scale step (closeup -> medium) over same-scale jump cut!
        assert [s.camera_id for s in plan.shots] == ["cam_host_cu_1", "cam_host_med"]

    def test_same_camera_id_signature_change_works_in_dp_and_splits_baseline(self) -> None:
        # Regression test: same camera_id switching scale (medium -> closeup) at 4000ms must
        # succeed cleanly in DP (cutting across the signature break) and split baseline runs
        # rather than coalescing medium + closeup into one wrong-scale shot.
        cams = (
            CameraSourceOption(
                camera_id="cam_a",
                track_id="host",
                scale="medium",
                start_ms=0,
                end_ms=4_000,
                speaker_visible_score=0.95,
                face_identity_confidence=0.95,
                eyeline_dir="right",
                is_reverse_angle=False,
            ),
            CameraSourceOption(
                camera_id="cam_a",
                track_id="host",
                scale="closeup",
                start_ms=4_000,
                end_ms=8_000,
                speaker_visible_score=0.95,
                face_identity_confidence=0.95,
                eyeline_dir="right",
                is_reverse_angle=False,
            ),
        )
        turns = (SpeakerTurnSpan(0, 8_000, "host"),)

        plan = plan_camera_semi_markov(8_000, cams, turns, min_hold_ms=1_500, max_hold_ms=6_000)
        assert [(s.camera_id, s.scale, s.start_ms, s.end_ms) for s in plan.shots] == [
            ("cam_a", "medium", 0, 4_000),
            ("cam_a", "closeup", 4_000, 8_000),
        ]
        assert [
            (s.camera_id, s.scale, s.start_ms, s.end_ms) for s in plan.baseline_speaker_locked_shots
        ] == [
            ("cam_a", "medium", 0, 4_000),
            ("cam_a", "closeup", 4_000, 8_000),
        ]

    def test_decision_log_excludes_infeasible_max_hold_continuations(self) -> None:
        # Regression test: when continuing prev_c across the current shot would exceed
        # max_hold_ms, decision_log.feasible_alternatives must NOT emit prev_c as feasible!
        cams = _two_cam_setup(8_000)
        turns = (SpeakerTurnSpan(0, 8_000, "host"),)
        plan = plan_camera_semi_markov(
            8_000,
            cams,
            turns,
            min_hold_ms=1_500,
            max_hold_ms=4_000,
            use_reaction_evidence=False,
            allow_anticipatory_cuts=False,
        )
        for idx, rec in enumerate(plan.decision_log):
            if idx == 0:
                continue
            prev_shot = plan.shots[idx - 1]
            combined_dur = rec.end_ms - prev_shot.start_ms
            if combined_dur > 4_000:
                assert all(
                    alt.camera_id != prev_shot.camera_id for alt in rec.feasible_alternatives
                )
