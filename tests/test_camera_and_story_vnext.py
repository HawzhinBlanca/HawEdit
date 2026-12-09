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

    def test_episode_initial_detected_leading_referent_fails_closure_without_manual_field(
        self,
    ) -> None:
        # Regression test for #271 #18: episode-initial node with detected leading_referent
        # ("بۆیە ئەوە ڕاست نییە.") must fail verify_context_closure even when unresolved_referents
        # is not manually populated.
        n0 = _node("n0", "بۆیە ئەوە ڕاست نییە.", 0, 5_000)
        n1 = _node("n1", "داهاتووی پڕۆژەکە ڕوونە.", 5_100, 10_000)
        graph = StoryContextGraph((n0, n1), dialect="ckb")
        assert graph.cue_analysis("n0").leading_referent == "بۆیە"

        rep_fail = verify_context_closure(("n0",), graph)
        assert not rep_fail.is_closed
        assert any(v.kind == "unresolved_referent" for v in rep_fail.violations)
        assert "n0:بۆیە" in rep_fail.unresolved_referents

        # Satisfying the detected referent via on-screen context closes cleanly.
        rep_ok = verify_context_closure(("n0",), graph, on_screen_context_ids=("بۆیە",))
        assert rep_ok.is_closed
        assert "referent:بۆیە" in rep_ok.satisfied_by_on_screen_context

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

    def test_no_eyeline_bridge_flash_hack_even_with_tiny_min_hold(self) -> None:
        # Regression test for #251/#252: two same-eyeline ("right") shots transitioning at 5000ms
        # alongside an opposing-eyeline ("left") wide shot must NEVER insert a brief bridge flash
        # shot to replace one eyeline violation with two coherent cuts (triangle inequality!).
        cam_a = CameraSourceOption(
            camera_id="cam_track_1_medium_right",
            track_id="speaker_1",
            scale="medium",
            start_ms=0,
            end_ms=5_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_b = CameraSourceOption(
            camera_id="cam_track_3_closeup_right",
            track_id="speaker_2",
            scale="closeup",
            start_ms=5_000,
            end_ms=10_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_bridge = CameraSourceOption(
            camera_id="cam_wide_left",
            track_id="wide_bridge",
            scale="wide",
            start_ms=0,
            end_ms=10_000,
            speaker_visible_score=0.50,
            face_identity_confidence=0.90,
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        turns = (
            SpeakerTurnSpan(0, 5_000, "speaker_1"),
            SpeakerTurnSpan(5_000, 10_000, "speaker_2"),
        )

        # Even with an adversarial 50ms min_hold_ms, triangle inequality forbids a bridge flash!
        for hold in (50, 1_500):
            plan = plan_camera_semi_markov(
                10_000,
                (cam_a, cam_b, cam_bridge),
                turns,
                min_hold_ms=hold,
                max_hold_ms=6_000,
                allow_anticipatory_cuts=True,
                step_ms=50 if hold == 50 else 250,
            )
            assert all(s.duration_ms > 500 for s in plan.shots)
            assert [s.camera_id for s in plan.shots] == [
                "cam_track_1_medium_right",
                "cam_track_3_closeup_right",
            ]
            for rec in plan.decision_log[1:]:
                assert rec.transition_score < 0.0

    def test_no_self_j_cut_ping_pong_flash_hack_even_with_tiny_min_hold(self) -> None:
        # Regression test for #251/#252: cutting away briefly to another camera and cutting right
        # back to harvest a J-cut transition bonus on the same speaker must NEVER beat holding
        # the speaker camera — even when min_hold_ms is adversarially tiny (40ms).
        cam_spk = CameraSourceOption(
            camera_id="cam_track_7_medium_right",
            track_id="speaker_7",
            scale="medium",
            start_ms=0,
            end_ms=5_500,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_other = CameraSourceOption(
            camera_id="cam_track_8_wide_left",
            track_id="speaker_8",
            scale="wide",
            start_ms=0,
            end_ms=5_500,
            speaker_visible_score=0.70,
            face_identity_confidence=0.90,
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        # Two consecutive turns by speaker_7 (with an escalation beat at 3000ms) that previously
        # baited a 40-150ms flash away to cam_track_8_wide_left and J-cut return to speaker_7!
        turns = (
            SpeakerTurnSpan(0, 2_800, "speaker_7"),
            SpeakerTurnSpan(3_000, 5_500, "speaker_7"),
        )
        beats = (EditorialBeatMarker(at_ms=3_000, role="escalation"),)

        for hold in (40, 1_500):
            plan = plan_camera_semi_markov(
                5_500,
                (cam_spk, cam_other),
                turns,
                beats=beats,
                min_hold_ms=hold,
                max_hold_ms=6_000,
                allow_anticipatory_cuts=True,
                step_ms=50 if hold == 40 else 250,
            )
            assert all(s.duration_ms > 500 for s in plan.shots)
            assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan.shots] == [
                ("cam_track_7_medium_right", 0, 5_500)
            ]
            assert plan.j_cut_count == 0
            assert plan.l_cut_count == 0

        # Also prove no bridge-J-cut hack when forced across two same-track closeup cameras
        # at a non-speaker-change turn boundary (must take direct cut, zero bridge flash!).
        cam_cu_1 = CameraSourceOption(
            camera_id="cam_cu_1",
            track_id="speaker_7",
            scale="closeup",
            start_ms=0,
            end_ms=3_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_cu_2 = CameraSourceOption(
            camera_id="cam_cu_2",
            track_id="speaker_7",
            scale="closeup",
            start_ms=3_000,
            end_ms=5_500,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        plan_jump = plan_camera_semi_markov(
            5_500,
            (cam_cu_1, cam_cu_2, cam_other),
            turns,
            beats=beats,
            min_hold_ms=40,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            step_ms=50,
        )
        assert all(s.duration_ms > 500 for s in plan_jump.shots)
        assert [s.camera_id for s in plan_jump.shots] == ["cam_cu_1", "cam_cu_2"]

    def test_forced_short_availability_window_keeps_global_min_hold_1500ms(self) -> None:
        # Regression test for #252: a genuinely forced 600ms camera window [4000, 4600] succeeds
        # WITHOUT shrinking global min_hold_ms below 1500ms, while discretionary cuts inside long
        # availability windows still strictly obey >= 1500ms and unforced short blips are ignored.
        cam_a_part1 = CameraSourceOption(
            camera_id="cam_a",
            track_id="host",
            scale="closeup",
            start_ms=0,
            end_ms=4_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        cam_forced_short = CameraSourceOption(
            camera_id="cam_bridge_forced",
            track_id="guest",
            scale="medium",
            start_ms=4_000,
            end_ms=4_600,  # Forced 600ms window (< min_hold_ms=1500)
            speaker_visible_score=0.90,
            face_identity_confidence=0.92,
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        cam_a_part2 = CameraSourceOption(
            camera_id="cam_a",
            track_id="host",
            scale="closeup",
            start_ms=4_600,
            end_ms=9_000,
            speaker_visible_score=0.95,
            face_identity_confidence=0.95,
            eyeline_dir="right",
            is_reverse_angle=False,
        )
        # Unforced 200ms blip overlapping cam_a_part2 must NOT be flashed to!
        cam_unforced_blip = CameraSourceOption(
            camera_id="cam_blip",
            track_id="guest",
            scale="closeup",
            start_ms=6_500,
            end_ms=6_700,
            speaker_visible_score=0.99,
            face_identity_confidence=0.99,
            eyeline_dir="left",
            is_reverse_angle=True,
        )
        turns = (
            SpeakerTurnSpan(0, 4_000, "host"),
            SpeakerTurnSpan(4_000, 4_600, "guest"),
            SpeakerTurnSpan(4_600, 6_500, "host"),
            SpeakerTurnSpan(6_500, 6_700, "guest"),
            SpeakerTurnSpan(6_700, 9_000, "host"),
        )

        plan = plan_camera_semi_markov(
            9_000,
            (cam_a_part1, cam_forced_short, cam_a_part2, cam_unforced_blip),
            turns,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan.shots] == [
            ("cam_a", 0, 4_000),
            ("cam_bridge_forced", 4_000, 4_600),
            ("cam_a", 4_600, 9_000),
        ]
        # Unforced 200ms blip was never selected.
        assert all(s.camera_id != "cam_blip" for s in plan.shots)

        # Same-camera forced short framing signature segment also succeeds at min_hold_ms=1500.
        sig_cams = (
            CameraSourceOption(
                camera_id="cam_sig",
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
                camera_id="cam_sig",
                track_id="host",
                scale="closeup",
                start_ms=4_000,
                end_ms=4_600,
                speaker_visible_score=0.95,
                face_identity_confidence=0.95,
                eyeline_dir="right",
                is_reverse_angle=False,
            ),
            CameraSourceOption(
                camera_id="cam_sig",
                track_id="host",
                scale="medium",
                start_ms=4_600,
                end_ms=8_600,
                speaker_visible_score=0.95,
                face_identity_confidence=0.95,
                eyeline_dir="right",
                is_reverse_angle=False,
            ),
        )
        sig_plan = plan_camera_semi_markov(
            8_600,
            sig_cams,
            (SpeakerTurnSpan(0, 8_600, "host"),),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert [(s.scale, s.start_ms, s.end_ms) for s in sig_plan.shots] == [
            ("medium", 0, 4_000),
            ("closeup", 4_000, 4_600),
            ("medium", 4_600, 8_600),
        ]

    def test_overlapping_min_hold_runs_spanning_under_2x_min_hold_succeed(self) -> None:
        # Regression test for #258 Defect 1: overlapping >= min_hold_ms camera runs whose
        # combined span is < 2 * min_hold_ms must succeed via forced tail segment rather than
        # crashing EditorialCameraError("infeasible").
        plan_2cam = plan_camera_semi_markov(
            2_600,
            (
                CameraSourceOption(
                    "cam_a", "spk1", "closeup", 0, 1_600, 0.95, 0.95, "right", False
                ),
                CameraSourceOption(
                    "cam_b", "spk2", "closeup", 1_000, 2_600, 0.95, 0.95, "left", True
                ),
            ),
            (SpeakerTurnSpan(0, 1_600, "spk1"), SpeakerTurnSpan(1_600, 2_600, "spk2")),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan_2cam.shots] == [
            ("cam_a", 0, 1_600),
            ("cam_b", 1_600, 2_600),
        ]

        # 4-camera overlapping chain mirroring V8 compiler locked crops + face detection overlap.
        plan_4cam = plan_camera_semi_markov(
            10_000,
            (
                CameraSourceOption("cam_0", "t0", "medium", 0, 3_000, 0.9, 0.9, "right", False),
                CameraSourceOption("cam_1", "t1", "medium", 3_000, 4_800, 0.9, 0.9, "right", False),
                CameraSourceOption("cam_2", "t2", "closeup", 3_800, 5_600, 0.9, 0.9, "left", True),
                CameraSourceOption(
                    "cam_3", "t3", "medium", 5_600, 10_000, 0.9, 0.9, "right", False
                ),
            ),
            (
                SpeakerTurnSpan(0, 3_000, "t0"),
                SpeakerTurnSpan(3_000, 4_800, "t1"),
                SpeakerTurnSpan(4_800, 5_600, "t2"),
                SpeakerTurnSpan(5_600, 10_000, "t3"),
            ),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert plan_4cam.shots[0].start_ms == 0 and plan_4cam.shots[-1].end_ms == 10_000
        assert all(s.duration_ms >= 800 for s in plan_4cam.shots)

    def test_forced_short_segment_blocks_sub_run_50ms_flash_splits_and_blips(self) -> None:
        # Regression test for #258 Defect 2 (Repro A): short run [0, 1000] must NOT be split into
        # a 50ms flash [0, 50] merely because cam_2 appears at 50ms.
        plan_a = plan_camera_semi_markov(
            4_000,
            (
                CameraSourceOption(
                    "cam_1",
                    "spk1",
                    "wide",
                    0,
                    1_000,
                    0.9,
                    0.95,
                    "right",
                    False,
                    visible_track_ids=("spk1", "spk2"),
                ),
                CameraSourceOption("cam_2", "spk2", "closeup", 50, 1_000, 0.95, 0.95, "left", True),
                CameraSourceOption(
                    "cam_3", "spk3", "closeup", 1_000, 4_000, 0.95, 0.95, "right", False
                ),
            ),
            (SpeakerTurnSpan(0, 1_000, "spk1"), SpeakerTurnSpan(1_000, 4_000, "spk3")),
            reactions=(ContemporaneousReaction(50, 950, 50, 950, "spk2", 0.95, "laugh"),),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan_a.shots] == [
            ("cam_1", 0, 1_000),
            ("cam_3", 1_000, 4_000),
        ]

        # Regression test for #258 Defect 2 (Repro B): unforced 50ms blip inside a 1000ms short
        # run must NOT cause a 50ms flash bridge before cam_2.
        plan_b = plan_camera_semi_markov(
            8_000,
            (
                CameraSourceOption(
                    "cam_0", "spk0", "closeup", 0, 3_000, 0.95, 0.95, "right", False
                ),
                CameraSourceOption(
                    "cam_1",
                    "spk1",
                    "wide",
                    3_000,
                    4_000,
                    0.90,
                    0.95,
                    "right",
                    False,
                    visible_track_ids=("spk1", "spk2"),
                ),
                CameraSourceOption(
                    "cam_blip", "spk_b", "wide", 3_950, 4_000, 0.95, 0.95, "left", True
                ),
                CameraSourceOption(
                    "cam_2", "spk2", "closeup", 4_000, 8_000, 0.95, 0.95, "right", False
                ),
            ),
            (
                SpeakerTurnSpan(0, 3_000, "spk0"),
                SpeakerTurnSpan(3_000, 4_000, "spk1"),
                SpeakerTurnSpan(4_000, 8_000, "spk2"),
            ),
            reactions=(ContemporaneousReaction(4_400, 6_000, 4_400, 6_000, "spk2", 0.95, "laugh"),),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
        )
        assert all(s.camera_id != "cam_blip" for s in plan_b.shots)
        assert all(s.duration_ms >= 1_000 for s in plan_b.shots)

    def test_no_lj_cut_bridge_flash_exploits_even_at_adversarial_min_hold(self) -> None:
        # Regression tests for #258 Defect 3 (Repros 3D, 3A, 3B): brief/flash shots (< 1.0s)
        # cannot earn L-cut or J-cut bonuses, preventing 2-cut flash bridges on reaction J-cuts
        # or 2-leg L+J bridges even when min_hold_ms is adversarially tiny (40-200ms).

        # Repro 3D: same-track closeup jump + reaction J-cut at min_hold_ms=40 and 200.
        for hold in (40, 200):
            plan_3d = plan_camera_semi_markov(
                10_000,
                (
                    CameraSourceOption(
                        "cam_cu_1", "spk1", "closeup", 0, 5_000, 0.95, 0.95, "right", False
                    ),
                    CameraSourceOption(
                        "cam_cu_2", "spk1", "closeup", 5_000, 10_000, 0.95, 0.95, "right", False
                    ),
                    CameraSourceOption(
                        "cam_w", "spk2", "wide", 0, 10_000, 0.70, 0.90, "left", True
                    ),
                ),
                (SpeakerTurnSpan(0, 10_000, "spk1"),),
                reactions=(
                    ContemporaneousReaction(5_450, 7_000, 5_450, 7_000, "spk1", 0.95, "laugh"),
                ),
                min_hold_ms=hold,
                max_hold_ms=6_000,
                allow_anticipatory_cuts=True,
                step_ms=50,
            )
            assert all(s.duration_ms > 500 for s in plan_3d.shots)
            assert [s.camera_id for s in plan_3d.shots] == ["cam_cu_1", "cam_cu_2"]

        # Repro 3A: wide-to-closeup eyeline + reaction J-cut at min_hold_ms=50.
        plan_3a = plan_camera_semi_markov(
            10_000,
            (
                CameraSourceOption(
                    "cam_a",
                    "spk1",
                    "wide",
                    0,
                    5_000,
                    0.90,
                    0.95,
                    "right",
                    False,
                    visible_track_ids=("spk1", "spk2"),
                ),
                CameraSourceOption("cam_w", "spk_w", "wide", 0, 10_000, 0.70, 0.90, "left", True),
                CameraSourceOption(
                    "cam_b", "spk2", "closeup", 4_950, 10_000, 0.95, 0.95, "right", False
                ),
            ),
            (SpeakerTurnSpan(0, 5_000, "spk1"), SpeakerTurnSpan(5_000, 10_000, "spk2")),
            reactions=(ContemporaneousReaction(5_400, 7_000, 5_400, 7_000, "spk2", 0.95, "laugh"),),
            min_hold_ms=50,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            step_ms=50,
        )
        assert all(s.duration_ms > 500 for s in plan_3a.shots)
        assert all(s.camera_id != "cam_w" for s in plan_3a.shots)

        # Repro 3B: L-cut + J-cut 2-leg bridge flash at min_hold_ms=50.
        plan_3b = plan_camera_semi_markov(
            10_000,
            (
                CameraSourceOption(
                    "cam_a", "spk1", "closeup", 0, 5_000, 0.95, 0.95, "right", False
                ),
                CameraSourceOption(
                    "cam_w",
                    "spk_w",
                    "wide",
                    0,
                    10_000,
                    0.85,
                    0.90,
                    "left",
                    True,
                    visible_track_ids=("spk_w", "spk2"),
                ),
                CameraSourceOption(
                    "cam_b", "spk3", "closeup", 4_950, 10_000, 0.95, 0.95, "right", False
                ),
            ),
            (
                SpeakerTurnSpan(0, 4_400, "spk1"),
                SpeakerTurnSpan(4_400, 5_400, "spk2"),
                SpeakerTurnSpan(5_400, 10_000, "spk3"),
            ),
            beats=(
                EditorialBeatMarker(at_ms=4_300, role="punchline"),
                EditorialBeatMarker(at_ms=5_400, role="escalation"),
            ),
            min_hold_ms=50,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            step_ms=50,
        )
        assert all(s.duration_ms > 500 for s in plan_3b.shots)

    def test_lexicographic_dp_resolves_multi_cam_forced_tail_and_prevents_unforced_tail_flashes(
        self,
    ) -> None:
        # Regression test for #261 Defect 1 (Repro X2): 2+ cameras covering a forced overlapping
        # tail [1600, 2600] must compete on total_score rather than mutually annihilating!
        plan_x2 = plan_camera_semi_markov(
            2_600,
            (
                CameraSourceOption(
                    "cam_a", "spk1", "closeup", 0, 1_600, 0.95, 0.95, "right", False
                ),
                CameraSourceOption(
                    "cam_b", "spk2", "closeup", 1_000, 2_600, 0.95, 0.95, "left", True
                ),
                CameraSourceOption(
                    "cam_c", "spk3", "wide", 1_000, 2_600, 0.85, 0.90, "center", True
                ),
            ),
            (SpeakerTurnSpan(0, 1_600, "spk1"), SpeakerTurnSpan(1_600, 2_600, "spk2")),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan_x2.shots] == [
            ("cam_a", 0, 1_600),
            ("cam_b", 1_600, 2_600),
        ]

        # Regression test for #261 Defect 1 (Repro X3 shape): 3-person podcast where BOTH t2
        # and t3 overlap [3800, 5600] while t1 runs [3000, 4800].
        plan_x3 = plan_camera_semi_markov(
            10_000,
            (
                CameraSourceOption("cam_0", "t0", "medium", 0, 3_000, 0.9, 0.9, "right", False),
                CameraSourceOption("cam_1", "t1", "medium", 3_000, 4_800, 0.9, 0.9, "right", False),
                CameraSourceOption("cam_2", "t2", "closeup", 3_800, 5_600, 0.9, 0.9, "left", True),
                CameraSourceOption(
                    "cam_3", "t3", "medium", 3_800, 5_600, 0.85, 0.9, "center", True
                ),
                CameraSourceOption(
                    "cam_4", "t4", "medium", 5_600, 10_000, 0.9, 0.9, "right", False
                ),
            ),
            (
                SpeakerTurnSpan(0, 3_000, "t0"),
                SpeakerTurnSpan(3_000, 4_800, "t1"),
                SpeakerTurnSpan(4_800, 5_600, "t2"),
                SpeakerTurnSpan(5_600, 10_000, "t4"),
            ),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan_x3.shots] == [
            ("cam_0", 0, 3_000),
            ("cam_1", 3_000, 4_800),
            ("cam_2", 4_800, 5_600),
            ("cam_4", 5_600, 10_000),
        ]

        # Regression test for #261 Defect 2 (Repro X4): two cameras ending 50ms apart MUST
        # use a >= 1500ms tiling (short_count=0) instead of a 50ms tail flash!
        plan_x4 = plan_camera_semi_markov(
            8_000,
            (
                CameraSourceOption(
                    "cam_1", "spk1", "closeup", 0, 3_000, 0.95, 0.95, "right", False
                ),
                CameraSourceOption("cam_2", "spk2", "closeup", 0, 3_050, 0.95, 0.95, "left", True),
                CameraSourceOption(
                    "cam_3", "spk3", "closeup", 3_050, 8_000, 0.95, 0.95, "right", False
                ),
            ),
            (
                SpeakerTurnSpan(0, 3_000, "spk1"),
                SpeakerTurnSpan(3_000, 3_050, "spk2"),
                SpeakerTurnSpan(3_050, 8_000, "spk3"),
            ),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert all(s.duration_ms >= 1_500 for s in plan_x4.shots)

        # Regression test for #261 Defect 2 (Repro X5): cam_1=[0,3000], cam_2=[1500,3050] on
        # 3050ms clip MUST split cleanly at >= 1500ms (zero 50ms flash)!
        plan_x5 = plan_camera_semi_markov(
            3_050,
            (
                CameraSourceOption(
                    "cam_1", "spk1", "closeup", 0, 3_000, 0.95, 0.95, "right", False
                ),
                CameraSourceOption(
                    "cam_2", "spk2", "closeup", 1_500, 3_050, 0.95, 0.95, "left", True
                ),
            ),
            (SpeakerTurnSpan(0, 3_000, "spk1"), SpeakerTurnSpan(3_000, 3_050, "spk2")),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert all(s.duration_ms >= 1_500 for s in plan_x5.shots)
        assert plan_x5.shots[0].start_ms == 0 and plan_x5.shots[-1].end_ms == 3_050

        # Minimizing sum(deficit^2) prefers a balanced 600ms forced hold over a 100ms sliver.
        plan_balanced = plan_camera_semi_markov(
            8_000,
            (
                CameraSourceOption(
                    "cam_1", "spk1", "closeup", 0, 3_000, 0.95, 0.95, "right", False
                ),
                CameraSourceOption(
                    "cam_2", "spk2", "closeup", 2_500, 3_100, 0.95, 0.95, "left", True
                ),
                CameraSourceOption(
                    "cam_3", "spk3", "closeup", 3_100, 8_000, 0.95, 0.95, "right", False
                ),
            ),
            (
                SpeakerTurnSpan(0, 3_000, "spk1"),
                SpeakerTurnSpan(3_000, 3_100, "spk2"),
                SpeakerTurnSpan(3_100, 8_000, "spk3"),
            ),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan_balanced.shots] == [
            ("cam_1", 0, 2_500),
            ("cam_2", 2_500, 3_100),
            ("cam_3", 3_100, 8_000),
        ]

    def test_solo_camera_stretch_over_max_hold_succeeds_while_multi_cam_infeasible_still_fails(
        self,
    ) -> None:
        # Regression test for #271 #6a: cam1 is the sole valid camera across [2000, 8500]
        # (6500ms > max_hold_ms=6000). Holding cam1 across the solo gap must succeed instead of
        # crashing EditorialCameraError("infeasible").
        cam1 = CameraSourceOption("cam1", "host", "closeup", 0, 12_000, 0.95, 0.95, "right", False)
        cam2_a = CameraSourceOption("cam2", "guest", "closeup", 0, 2_000, 0.95, 0.95, "left", True)
        cam2_b = CameraSourceOption(
            "cam2", "guest", "closeup", 8_500, 12_000, 0.95, 0.95, "left", True
        )
        turns = (
            SpeakerTurnSpan(0, 2_000, "guest"),
            SpeakerTurnSpan(2_000, 8_500, "host"),
            SpeakerTurnSpan(8_500, 12_000, "guest"),
        )
        plan = plan_camera_semi_markov(
            12_000,
            (cam1, cam2_a, cam2_b),
            turns,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan.shots] == [
            ("cam2", 0, 2_000),
            ("cam1", 2_000, 8_500),
            ("cam2", 8_500, 12_000),
        ]

        # Even when host speaks the entire 12s, non-solo regions still honor [min_hold, max_hold]
        # while holding cam1 across the solo gap [2000, 8500].
        plan_host_all = plan_camera_semi_markov(
            12_000,
            (cam1, cam2_a, cam2_b),
            (SpeakerTurnSpan(0, 12_000, "host"),),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
        )
        assert plan_host_all.shots[0].start_ms == 0 and plan_host_all.shots[-1].end_ms == 12_000
        assert any(
            s.camera_id == "cam1" and s.start_ms == 2_000 and s.end_ms == 8_500
            for s in plan_host_all.shots
        )
        for shot in plan_host_all.shots:
            if not (shot.camera_id == "cam1" and shot.start_ms == 2_000 and shot.end_ms == 8_500):
                assert 1_500 <= shot.duration_ms <= 6_000

        # Infeasible full-span multi-cam hold bounds (6000ms under [4000, 5000]) MUST still fail!
        with pytest.raises(EditorialCameraError, match="infeasible"):
            plan_camera_semi_markov(
                6_000,
                _two_cam_setup(6_000),
                (SpeakerTurnSpan(0, 6_000, "host"),),
                min_hold_ms=4_000,
                max_hold_ms=5_000,
            )

    def test_same_speaker_multi_cam_scale_cut_preserves_eyeline_and_flags_reversal(self) -> None:
        # Regression test for #280 item 1: across source multi-cam cuts of the SAME speaker
        # (different track_id, equal non-empty speaker_id), preserving eyeline_dir="right" is
        # NOT a 180-degree violation, whereas reversing left <-> right IS a violation.
        cam_s1 = CameraSourceOption(
            "cam_track_1_med",
            "track_1",
            "medium",
            0,
            4_000,
            0.95,
            0.95,
            "right",
            False,
            speaker_id="host_zar",
        )
        cam_s2_same_dir = CameraSourceOption(
            "cam_track_3_cu_right",
            "track_3",
            "closeup",
            4_000,
            8_000,
            0.95,
            0.95,
            "right",
            True,
            speaker_id="host_zar",
        )
        cam_s2_flipped = CameraSourceOption(
            "cam_track_4_cu_left",
            "track_4",
            "closeup",
            4_000,
            8_000,
            0.95,
            0.95,
            "left",
            True,
            speaker_id="host_zar",
        )
        turns = (SpeakerTurnSpan(0, 4_000, "track_1"), SpeakerTurnSpan(4_000, 8_000, "track_3"))

        # Preserving eyeline_dir="right" on same speaker_id reports 0 eyeline violations.
        plan_same = plan_camera_semi_markov(
            8_000,
            (cam_s1, cam_s2_same_dir),
            turns,
            allow_anticipatory_cuts=False,
        )
        assert plan_same.eyeline_violation_count == 0
        assert [s.camera_id for s in plan_same.shots] == [
            "cam_track_1_med",
            "cam_track_3_cu_right",
        ]

        # Reversing eyeline_dir (right -> left) on the SAME speaker_id IS flagged as a violation.
        plan_flip = plan_camera_semi_markov(
            8_000,
            (cam_s1, cam_s2_flipped),
            (SpeakerTurnSpan(0, 4_000, "track_1"), SpeakerTurnSpan(4_000, 8_000, "track_4")),
            allow_anticipatory_cuts=False,
        )
        assert plan_flip.eyeline_violation_count == 1

        # When both options compete on equal speaker visibility, planner prefers preserved eyeline.
        plan_choose = plan_camera_semi_markov(
            8_000,
            (cam_s1, cam_s2_same_dir, cam_s2_flipped),
            (SpeakerTurnSpan(0, 8_000, "track_1"),),
            allow_anticipatory_cuts=False,
        )
        assert plan_choose.eyeline_violation_count == 0
        assert [s.camera_id for s in plan_choose.shots] == [
            "cam_track_1_med",
            "cam_track_3_cu_right",
        ]

        # Opposite speakers (distinct speaker_id) still enforce opposite reverse-angle eyeline!
        cam_other_same_dir = CameraSourceOption(
            "cam_guest_right",
            "track_9",
            "closeup",
            4_000,
            8_000,
            0.95,
            0.95,
            "right",
            True,
            speaker_id="guest_b",
        )
        plan_diff_spk = plan_camera_semi_markov(
            8_000,
            (cam_s1, cam_other_same_dir),
            (SpeakerTurnSpan(0, 4_000, "track_1"), SpeakerTurnSpan(4_000, 8_000, "track_9")),
            allow_anticipatory_cuts=False,
        )
        assert plan_diff_spk.eyeline_violation_count == 1

    def test_forced_boundary_short_edge_ending_at_other_camera_run_start(self) -> None:
        # Regression test for #271 #6b: camB=[0,7000], camA=[500,1000], camC=[6500,8000] requires
        # opening forced short shot [0, 500] on camB ending at camA's run start (j == other_r0).
        cam_b = CameraSourceOption("camB", "host", "closeup", 0, 7_000, 0.95, 0.95, "right", False)
        cam_a = CameraSourceOption("camA", "guest", "closeup", 500, 1_000, 0.95, 0.95, "left", True)
        cam_c = CameraSourceOption(
            "camC", "guest2", "medium", 6_500, 8_000, 0.95, 0.95, "left", True
        )
        turns = (
            SpeakerTurnSpan(0, 500, "host"),
            SpeakerTurnSpan(500, 1_000, "guest"),
            SpeakerTurnSpan(1_000, 6_500, "host"),
            SpeakerTurnSpan(6_500, 8_000, "guest2"),
        )
        plan = plan_camera_semi_markov(
            8_000,
            (cam_b, cam_a, cam_c),
            turns,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
        )
        assert [(s.camera_id, s.start_ms, s.end_ms) for s in plan.shots] == [
            ("camB", 0, 500),
            ("camA", 500, 1_000),
            ("camB", 1_000, 6_500),
            ("camC", 6_500, 8_000),
        ]

        # When a short_count=0 tiling exists, boundary short edges ending at other_r0 must still
        # be strictly dominated (zero unforced flashes!).
        cam_b_long = CameraSourceOption(
            "camB", "host", "closeup", 0, 7_000, 0.95, 0.95, "right", False
        )
        cam_c_early = CameraSourceOption(
            "camC", "guest2", "medium", 4_000, 8_000, 0.95, 0.95, "left", True
        )
        plan_no_short = plan_camera_semi_markov(
            8_000,
            (cam_b_long, cam_a, cam_c_early),
            turns,
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
        )
        assert all(s.duration_ms >= 1_500 for s in plan_no_short.shots)
        assert all(s.camera_id != "camA" for s in plan_no_short.shots)

    def test_reaction_tail_l_cut_and_no_preroll_speaker_turn_l_cut(self) -> None:
        # 1. Reaction-tail L-cut: single speaker turn with a contemporaneous listener laugh
        #    [3000, 5000] holds the reverse-angle reaction past 5000ms (L-cut back to speaker),
        #    while allow_anticipatory_cuts=False cleanly ablates it back to 0 L-cuts.
        cams = _two_cam_setup(10_000)
        rx = ContemporaneousReaction(
            start_ms=3_000,
            end_ms=5_000,
            source_start_ms=3_000,
            source_end_ms=5_000,
            listener_track_id="guest",
            energy=0.95,
            kind="laugh",
        )
        plan_l = plan_camera_semi_markov(
            10_000,
            cams,
            (SpeakerTurnSpan(0, 10_000, "host"),),
            reactions=(rx,),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            use_reaction_evidence=True,
            l_cut_lead_ms=600,
            j_cut_lead_ms=500,
            step_ms=250,
        )
        assert plan_l.l_cut_count >= 1
        assert plan_l.reaction_coverage_ms >= 2_000
        l_shots = [s for s in plan_l.shots if s.cut_type == "l_cut"]
        assert l_shots
        assert 5_000 < l_shots[0].start_ms <= 5_600
        assert 0 < l_shots[0].av_offset_ms <= 600
        assert l_shots[0].handle_ms == l_shots[0].av_offset_ms
        for rec in plan_l.decision_log[1:]:
            assert rec.transition_score < 0.0

        plan_straight = plan_camera_semi_markov(
            10_000,
            cams,
            (SpeakerTurnSpan(0, 10_000, "host"),),
            reactions=(rx,),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=False,
            use_reaction_evidence=True,
            l_cut_lead_ms=600,
            j_cut_lead_ms=500,
            step_ms=250,
        )
        assert plan_straight.l_cut_count == 0

        # 2. Speaker-turn L-cut when incoming camera lacks pre-roll handle (even without beats).
        cam_host = CameraSourceOption(
            "cam_a", "host", "closeup", 0, 10_000, 0.95, 0.95, "right", False
        )
        cam_guest_no_pre = CameraSourceOption(
            "cam_b", "guest", "closeup", 5_000, 10_000, 0.95, 0.95, "left", True
        )
        plan_nopre = plan_camera_semi_markov(
            10_000,
            (cam_host, cam_guest_no_pre),
            (SpeakerTurnSpan(0, 5_000, "host"), SpeakerTurnSpan(5_000, 10_000, "guest")),
            min_hold_ms=1_500,
            max_hold_ms=6_000,
            allow_anticipatory_cuts=True,
            l_cut_lead_ms=600,
            j_cut_lead_ms=500,
            step_ms=250,
        )
        assert plan_nopre.l_cut_count == 1
        assert plan_nopre.j_cut_count == 0
        guest_shots = [s for s in plan_nopre.shots if s.camera_id == "cam_b"]
        assert guest_shots and 5_000 < guest_shots[0].start_ms <= 5_600

    def test_same_angle_seams_reverse_angle_bridge_and_virtual_bcam_toggle(self) -> None:
        # 1. Two-speaker closeup with a same-angle jump-cut seam at 4500ms cuts cleanly AT 4500ms
        #    to the opposing-eyeline listener (no unmasked crossing, no <=450ms double-cut flash).
        cams_2 = _two_cam_setup(9_000)
        plan_bridge = plan_camera_semi_markov(
            9_000,
            cams_2,
            (SpeakerTurnSpan(0, 9_000, "host"),),
            same_angle_seams_ms=(4_500,),
            min_hold_ms=1_500,
            max_hold_ms=10_000,
            allow_anticipatory_cuts=True,
            step_ms=250,
        )
        cut_times = [s.start_ms for s in plan_bridge.shots[1:]]
        assert 4_500 in cut_times
        assert all(not (0 < abs(ct - 4_500) <= 450) for ct in cut_times)
        assert any(s.start_ms == 4_500 and s.camera_id == "cam_b" for s in plan_bridge.shots)
        assert plan_bridge.eyeline_violation_count == 0
        for rec in plan_bridge.decision_log[1:]:
            assert rec.transition_score < 0.0

        # 2. Solo medium + paired virtual B-cam closeup:
        #    - stays 100% medium when same_angle_seams_ms=() (zero unmotivated zoom)
        #    - toggles medium -> closeup -> medium across seams (4000, 8000).
        cam_med = CameraSourceOption(
            "cam_host_med", "host", "medium", 0, 12_000, 0.95, 0.95, "right", False
        )
        vcam_cu = CameraSourceOption(
            "vcam_host_closeup_right",
            "host",
            "closeup",
            0,
            12_000,
            round(0.95 * 0.94, 4),
            0.95,
            "right",
            False,
        )
        turns_solo = (SpeakerTurnSpan(0, 12_000, "host"),)

        plan_clean = plan_camera_semi_markov(
            12_000,
            (cam_med, vcam_cu),
            turns_solo,
            same_angle_seams_ms=(),
            min_hold_ms=1_500,
            max_hold_ms=12_000,
            allow_anticipatory_cuts=False,
        )
        assert [(s.camera_id, s.scale) for s in plan_clean.shots] == [("cam_host_med", "medium")]

        plan_toggle = plan_camera_semi_markov(
            12_000,
            (cam_med, vcam_cu),
            turns_solo,
            same_angle_seams_ms=(4_000, 8_000),
            min_hold_ms=1_500,
            max_hold_ms=12_000,
            allow_anticipatory_cuts=False,
        )
        assert [(s.scale, s.start_ms, s.end_ms) for s in plan_toggle.shots] == [
            ("medium", 0, 4_000),
            ("closeup", 4_000, 8_000),
            ("medium", 8_000, 12_000),
        ]


def test_d416_mid_sentence_referent_phrase_does_not_flag_leading_referent() -> None:
    """D-416 (R7-3): Mid-sentence referent phrase ('بۆ ئەوە' at token #12) refers to an
    in-sentence antecedent and must NOT set leading_referent, whereas an opening referent
    phrase within the first 5 tokens still flags leading_referent."""
    mid_sent = (
        "دەفتەرێکی و کتێبێکی کۆنی هەڵگرتووە لە ژوورەکەیدا "
        "و کابرا ئەڵێ کاکە گیان ناگەڕێمەوە بۆ ئەوە."
    )
    cue_mid = detect_discourse_cues(mid_sent, dialect="ckb")
    assert cue_mid.leading_referent is None

    n0 = _node("sent_0", mid_sent, 0, 12_000)
    n1 = _node("sent_1", "داهاتووی کۆمپیوتەرەکان بە تەواوی دەگۆڕێت.", 12_200, 18_000)
    graph = StoryContextGraph((n0, n1), dialect="ckb")
    closure = verify_context_closure(("sent_0", "sent_1"), graph)
    assert closure.is_closed
    assert closure.unresolved_referents == ()

    # Opening referent phrase within leading 5-token window still fails closure on sent_0.
    opening_ref = "بەڵام لەبەر ئەوە پڕۆژەکە ڕاوەستا."
    cue_open = detect_discourse_cues(opening_ref, dialect="ckb")
    assert cue_open.leading_referent == "لەبەر ئەوە"
    graph_open = StoryContextGraph((_node("sent_0", opening_ref, 0, 5_000), n1), dialect="ckb")
    assert not verify_context_closure(("sent_0",), graph_open).is_closed


def test_d417_sorani_cataphoric_relative_head_is_not_dangling_referent() -> None:
    """Sorani cataphoric 'ئەو کەسەی کە ...' introduces its own subject; bare 'ئەو ...' fails."""
    cataphoric = "ئەو کەسەی کە وا هەستەکا لە ئیشەکەی لا ئەبرێ بەهۆی ئەی ئایەوە لانابرێ."
    cue_cat = detect_discourse_cues(cataphoric, dialect="ckb")
    assert cue_cat.leading_referent is None
    g_cat = StoryContextGraph((_node("sent_0", cataphoric, 0, 6_000),), dialect="ckb")
    assert verify_context_closure(("sent_0",), g_cat).is_closed

    bare_anaphor = "ئەو بەدڵی نەبوو بۆیە پڕۆژەکەی جێهێشت."
    cue_bare = detect_discourse_cues(bare_anaphor, dialect="ckb")
    assert cue_bare.leading_referent == "ئەو"
    g_bare = StoryContextGraph((_node("sent_0", bare_anaphor, 0, 5_000),), dialect="ckb")
    assert not verify_context_closure(("sent_0",), g_bare).is_closed
