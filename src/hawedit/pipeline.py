"""One command that runs §3, and reports every stage it could not run.

Until this existed, every stage worked and nothing joined them, so "does this system work" was
a question you answered by reading a test suite. This is the thing you point at a video.

Every model stage is now wired, but none is silently enabled: OmniASR needs its optional
runtime and checkpoints, local vision needs the GPU checkpoints, and Gemini/Vertex needs an
authorized cloud route. A runner that quietly skipped an unconfigured stage would produce a
clip and a green log, and you would have to already know that no model discovered it to
understand the artifact.

So every stage yields either a result or a `StageSkipped` that names its blocker,
`PipelineRun.complete` is false whenever anything was skipped, and the CLI exits non-zero on
an incomplete run. §1: fail visible, not silent. A run that rendered a clip and called itself
complete would be the most expensive kind of wrong, because nothing about the artifact reveals
that no judge scored it.

**The path that does run, end to end.** Two stages are stood in for rather than skipped —
a transcript for Stage 1 and a verdict for Stage 4, from a human today and from the models
when they arrive. The Stage 4 stand-in is not a convenience: `Clip.assert_renderable` refuses
a clip with no editorial block, because an unjudged clip has no meaning fidelity and no
misleading-edit risk, and §8.2 calls the second of those the metric that matters for a media
organisation. Without a verdict this builds a clip and stops. Given both, it runs six stages
of the blueprint against real media:

    Stage 0  ingest      audio, proxy, cuts, VAD, optional diarization      ingest.py
    §4.1     normalize   five collisions, raw written once and never again  transcripts.py
    Stage 2  index       BM25 + character 3-grams over the *normalized*     index.py
    Stage 2  windows     scenes segmented to ~1 fps × 64 frames             visual_index.py
    §4.2     segment     sentences from punctuation and Stage 0's VAD       sentences.py
    Stage 5  fuse        §5 anchors + this run's real shot cuts             boundary.py
    Stage 6  render      9:16 crop, shaping=complex burn-in, encode         render.py

The joins are the point. Stage 5 fuses against the shot cuts Stage 0 found *on this video*,
and §4.2 segments against the VAD pauses from the same run — not against fixtures. Every
Kurdish invariant that governs those stages is enforced by the modules themselves; the runner
adds none of its own and weakens none.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import wave
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, fields, replace
from inspect import Parameter, signature
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, TextIO, TypeVar, cast, overload

from hawedit.artifact_bundle import ArtifactBundle, BundleError
from hawedit.asr import (
    CLIP_ASR_DEFAULT_PAD_MS,
    CLIP_ASR_MAX_PAD_MS,
    CLIP_ASR_MIN_PAD_MS,
    CanonicalTranscriptProducer,
    select_contextual_regions_for_spans,
)
from hawedit.assembly import AssemblySpan, assemble_spans, plan_viral_story_cut
from hawedit.atomic_fs import write_text_atomic
from hawedit.audio_signals import (
    SentenceAudioMetrics,
    analyze_sentence_audio,
    analyze_word_energy_peaks,
)
from hawedit.boundary import (
    SHOT_CUT_WINDOW_MS,
    Boundary,
    BoundaryInputs,
    FirstFrameLacksSubject,
    IncompleteSentence,
    assert_boundary_invariant,
    fuse_boundary,
)
from hawedit.brand import (
    BrandKit,
    BrandKitError,
    SpeakerBio,
)
from hawedit.caption_layout import (
    caption_layout_to_avoidance_intervals,
    detect_protected_visual_regions,
    plan_caption_layout,
)
from hawedit.caption_polish import LocalLlmJsonClient, polish_clip_sentences
from hawedit.captions import (
    BROADCAST_THEME,
    POPUP_MAX_CHARS,
    POPUP_MAX_WIDTH_PX,
    POPUP_MAX_WORDS,
    VIRAL_FONT_SIZE,
    VIRAL_THEME,
    CaptionStyle,
    CaptionVerificationError,
    HookBannerConfig,
    build_ass,
    extract_kurdish_callout_cards,
    find_ffmpeg,
    verify_caption_integrity,
)
from hawedit.checkpoint import (
    save_stage_checkpoint,
)
from hawedit.cli import machine_readable_stdout, program_name, use_utf8_streams
from hawedit.clip import (
    MAX_CANDIDATE_SPAN_MS,
    MAX_MISLEADING_EDIT_RISK,
    MIN_CANDIDATE_SPAN_MS,
    MIN_CULTURAL_LANDING,
    MIN_HOOK_SCORE,
    MIN_MEANING_FIDELITY,
    Clip,
    ClipTranscript,
    DiscoveryPath,
    Provenance,
    Qc,
    QcRecord,
    RejectedCandidate,
)
from hawedit.content_type import (
    ContentType,
    EffectiveConfiguration,
    resolve_effective_configuration,
    resolve_effective_configuration_from_args,
)
from hawedit.credentials import CredentialError
from hawedit.delivery import (
    DeliveryError,
    DeliveryRefused,
    build_edl,
    build_effective_source_cuts,
    build_srt,
    reconcile_delivery,
)
from hawedit.diarization import Segment, turn_bounds_for_anchors
from hawedit.discovery import (
    Candidate,
    MergedCandidate,
    combine_verbal_candidates,
    merge_candidates,
)
from hawedit.edit_plan import (
    CURRENT_PLAN_VERSION,
    EditorialBrief,
    SourceTimeMapping,
    VisualEditPlan,
    pipeline_edl_duration_bounds,
    pipeline_edl_padding_bounds,
    validate_edl,
)
from hawedit.edit_plan import (
    EffectiveConfiguration as VisualEffectiveConfiguration,
)
from hawedit.episode import (
    DEFAULT_MAX_TEXT_SIMILARITY,
    DEFAULT_MIN_SEPARATION_MS,
    EpisodeClipSummary,
    EpisodeItemRecord,
    EpisodeItemStatus,
    EpisodeManifest,
    EpisodePlanConfig,
    plan_episode,
    reconcile_episode_manifest,
)
from hawedit.escalation import (
    DEFAULT_DISAGREEMENT_CER,
    EscalationDecision,
    scores_from_transcript,
    select_for_validation,
)
from hawedit.events import EventSink, RunEvent, RunEventLog, RunState, discard
from hawedit.gemini import GeminiUnavailable, JudgeUnusable
from hawedit.index import Bm25Index
from hawedit.ingest import (
    DiarizationUnavailable,
    Diarizer,
    IngestError,
    IngestResult,
    attach_diarization,
    ingest,
    probe_stream,
)
from hawedit.ingest_cache import IngestCache
from hawedit.judge import (
    KURDISH_EDITORIAL_JUDGE,
    MAX_PERSISTED_VERDICT_BYTES,
    BilledCall,
    EditorialJudge,
    GeminiPairwiseJudge,
    JudgeRequest,
    JudgeVerdict,
    NotRoutable,
    PairwiseComparator,
    PairwiseMatch,
    RequestTooLarge,
    StructuredJsonClient,
    _pairwise_standings,
    _unweighted_tiebreak,
    estimate_cost_usd,
    pairwise_rank_verdicts,
)
from hawedit.keyframes import KeyframeError, extract_judge_frames
from hawedit.measure import measure_clip
from hawedit.normalize import normalize_sorani
from hawedit.path_b import VideoUnderstanding
from hawedit.qwen_visual import EmbedderUnavailable
from hawedit.reframe import (
    DEFAULT_MIN_CONFIDENCE,
    FocusPoint,
    SpeakerFocusPoint,
    SpeakerSubjectTracker,
    SubjectTracker,
    compute_two_person_split_crops,
    detect_rapid_speaker_exchange,
    layout_policy,
    median_face_box,
    per_shot_face_boxes,
    probe_first_frame_face,
    stabilize,
    validate_speaker_focus_points,
)
from hawedit.render import (
    VERTICAL_HEIGHT,
    BRollItem,
    CinemaMotionPlan,
    Encoder,
    Reframe,
    RenderError,
    RenderResult,
    build_cinema_motion_filter,
    content_aware_push_schedule,
    cut_points_ms,
    eased_push_schedule,
    frame_rate,
    punch_in_schedule,
    render_clip,
    resolve_encoder,
    shot_spans,
    vertical_crop_size,
    vertical_framing,
)
from hawedit.render_identity import render_input_digest
from hawedit.review_candidate_cache import CandidateCacheError, inspect_existing_review_candidate
from hawedit.screener import CandidateScreener, ScreenerTransport, get_screener
from hawedit.sentences import (
    Sentence,
    UndeliverableOrder,
    anchors_for,
    segment_sentences,
)
from hawedit.silence import (
    DEFAULT_SILENCE_THRESHOLD_MS,
    KURDISH_FILLER_TOKENS,
    SilencePlan,
    plan_silence_tightening,
    remap_timestamp,
    tighten_clip,
    tighten_ctc_word_onsets,
    tighten_sentences,
)
from hawedit.story import (
    order_moments_by_story_map,
    produce_story_relations,
)
from hawedit.timelens import VisualEvidenceInterval, interval_for_fusion
from hawedit.topic_segmenter import discover_topics
from hawedit.transcripts import (
    NormalizedTranscript,
    NotKurdish,
    RawTranscript,
    RawTranscriptImmutable,
    RejectedValidatorCorrection,
    TranscriptStore,
    UnalignedSpeech,
    Word,
    assert_kurdish_transcript,
    normalize_transcript,
    validate_media_id,
)
from hawedit.video_grounding import GroundingError
from hawedit.video_input import VideoInputError
from hawedit.visual_index import (
    DECLARED_SAMPLING_FPS,
    MAX_FRAMES_PER_WINDOW,
    REFERENCE_FPS,
    SceneWindow,
    plan_scene_windows,
)
from hawedit.visual_pipeline import VisualComposer, VisualDiscoveryResult, VisualPipelineError

if TYPE_CHECKING:
    from hawedit.gemini import Transport
    from hawedit.models import ModelStore

__all__ = [
    "DEFAULT_NONVERBAL_VISUAL_QUERY",
    "BilledCall",
    "Delivery",
    "PipelineRun",
    "StageSkipped",
    "assert_contiguous",
    "assert_time_contiguous",
    "main",
    "run_pipeline",
]


def _runtime_fonts_dir() -> Path:
    checkout = Path(__file__).resolve().parents[2] / "assets" / "fonts"
    installed = Path(sys.prefix) / "share" / "hawedit" / "assets" / "fonts"
    return checkout if checkout.is_dir() else installed


FONTS_DIR = _runtime_fonts_dir()


class TemporalGrounder(Protocol):
    """Stage 5 adapter; concrete implementations ground queries in exact scene windows."""

    def ground_all(
        self, windows: Sequence[SceneWindow], query: str
    ) -> tuple[VisualEvidenceInterval, ...]: ...


@dataclass(frozen=True, slots=True)
class StageSkipped:
    """A stage that did not run, and what stopped it.

    Never an empty result. "Did not run" and "ran and found nothing" are different facts about
    the world and must not serialize to the same JSON — the same rule that keeps
    `IngestResult.diarization` at `None` rather than `[]`.
    """

    stage: str
    reason: str
    blocked_by: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "skipped": True,
            "stage": self.stage,
            "reason": self.reason,
            "blocked_by": list(self.blocked_by),
        }


@dataclass(frozen=True, slots=True)
class Delivery:
    """§2's two sidecars, once they are on disk.

    Separate from `RenderResult` because they are separate deliverables: a run can produce a
    correct MP4 and still be unable to write an honest EDL when its rate has no supported CMX
    representation. That gap is a named `StageSkipped`, not a missing file nobody mentions.
    """

    srt_path: str
    edl_path: str
    editing_json_path: str
    measured_path: str = ""
    edit_plan_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        result = {
            "srt_path": self.srt_path,
            "edl_path": self.edl_path,
            "editing_json_path": self.editing_json_path,
        }
        if self.measured_path:
            result["measured_path"] = self.measured_path
        if self.edit_plan_path:
            result["edit_plan_path"] = self.edit_plan_path
        return result


@dataclass(frozen=True, slots=True)
class PipelineRun:
    """What one pass over one media file produced, and what it could not."""

    media_id: str
    source: str
    work_dir: str
    ingest: IngestResult | StageSkipped | None = None
    # ``None`` is success only when ``ingest.diarization`` contains the measured result.
    # A ``StageSkipped`` names either an unconfigured producer or an operational refusal.
    diarization: StageSkipped | None = None
    transcript: NormalizedTranscript | StageSkipped | None = None
    # Speech the canonical transcript does not contain, carried up from the raw artifact.
    #
    # D-103 put this in `transcript.raw.json`, and the report a human reads is the normalized
    # transcript, which by design has no such field — so a run that dropped speech said nothing
    # about it here. Measured on the real 38-minute run: 2 of 547 regions, 664 ms of Kurdish, and
    # the emitted report mentioned neither. §1 of this module: fail visible, not silent. D-145.
    transcript_gaps: tuple[UnalignedSpeech, ...] = ()
    # Validator corrections that were rejected while the canonical timed segment was retained.
    # They are not speech gaps, but they are still material Stage 1 fallback evidence.
    rejected_validator_corrections: tuple[RejectedValidatorCorrection, ...] = ()
    # §3 Stage 1's validator-routing decision per segment. Empty alone proves no measurement.
    escalation: tuple[EscalationDecision, ...] = ()
    index: Bm25Index | StageSkipped | None = None
    sentences: tuple[Sentence, ...] = ()
    # §3 Stage 2's visual half splits into a part that needs weights and a part that does not.
    # The window plan is arithmetic over Stage 0's shot cuts, so it runs here on real media
    # even though the embedder cannot; `visual_index` stays skipped for the embedding itself.
    visual_windows: tuple[SceneWindow, ...] = ()
    visual_index: VisualDiscoveryResult | StageSkipped | None = None
    # Where the Path B retrieval query came from. The query itself is recorded by
    # `VisualDiscoveryResult`; this says who authorized its scope. `None` means Path B did not
    # run, never "the whole transcript was used implicitly". D-154.
    visual_query_source: str | None = None
    discovery: StageSkipped | None = None
    editorial: StageSkipped | None = None
    candidates: tuple[MergedCandidate, ...] = ()
    # Every candidate a decision ruled out, with the reason it was ruled out and the path that
    # found it. §5: "Rejection is a first-class outcome … that set is your only measure of
    # recall", and §8.2 measures Recall@20 *per discovery path*. `RejectedCandidate` was built,
    # validated and unit-tested with no producer anywhere in `src/`, so the measure had no data
    # at all. D-153.
    rejected: tuple[RejectedCandidate, ...] = ()
    boundary: object | None = None
    clip: Clip | None = None
    # The exact `Sentence` objects `clip` was built from — not the episode's full segmentation
    # (`sentences` above), the subset `select_sentences` chose. Captions and the SRT sidecar are
    # timed from these, and nothing else on this record carries word-level timing: `clip.
    # transcript` is raw/normalized *text*. Persisted so a boundary revision (`proposals.py`,
    # Phase 3, D-A7) can rebuild captions for a shifted span without re-running §4.2 segmentation
    # against VAD pauses this record does not carry either. Empty when no clip was built.
    selected_sentences: tuple[Sentence, ...] = ()
    billed_calls: tuple[BilledCall, ...] = ()
    render: RenderResult | StageSkipped | None = None
    delivery: Delivery | StageSkipped | None = None
    config: EffectiveConfiguration | None = None
    episode_manifest: EpisodeManifest | None = None
    # Retained after raw integrity verification, including refused raw transcripts. D-282.
    raw_diagnostics: RawTranscript | None = None
    stage_timings_s: tuple[tuple[str, float], ...] = ()
    # B2 (`D-340`): clip-scoped final ASR telemetry when two-pass refinement ran.
    clip_scoped_asr_wall_s: float | None = None
    clip_scoped_asr_regions: int | None = None
    clip_scoped_asr_audio_ms: int | None = None

    def _rejected_by_path(self) -> dict[str, int]:
        """How many candidates each discovery path lost, which is what §8.2 partitions on.

        Every path that found a candidate appears, at zero if it lost none — a path missing
        from the split is indistinguishable from a path that was never run, and "if Path B
        never surfaces a winner Path A missed, collapse it" is a decision made on this table.
        """
        by_path = {candidate.discovery_path.value: 0 for candidate in self.candidates}
        for rejection in self.rejected:
            key = rejection.discovery_path.value
            by_path[key] = by_path.get(key, 0) + 1
        return by_path

    def _discovery_ran(self) -> dict[str, Any] | None:
        """What Stage 3 did, when it did something. `None` only where nothing is known.

        Success is evidenced by the candidates themselves, so the count and the per-path
        breakdown come from them rather than from a second record that could disagree — §8.2
        partitions on `discovery_path`, and a reader deciding whether the dual-path cost was
        justified needs that split, not a bare "ran".
        """
        if self.discovery is not None or not self.candidates:
            return None
        by_path: dict[str, int] = {}
        for candidate in self.candidates:
            key = candidate.discovery_path.value
            by_path[key] = by_path.get(key, 0) + 1
        return {
            "skipped": False,
            "stage": "discovery",
            "candidates": len(self.candidates),
            "by_path": dict(sorted(by_path.items())),
            "in_target_span": self._span_compliance(),
        }

    def _span_compliance(self) -> dict[str, int]:
        """How many of Path A's spans landed inside D-254's target range.

        A prompt is a request, not a guarantee. `encoder_available` exists because a build
        listing an encoder is not one that can use it, and D-249 measured `-crf` being silently
        ignored by NVENC; a model told a duration is the same case, so the instruction goes in
        the prompt and the answer is counted here.

        Derived from the spans themselves rather than recorded beside them, for the reason
        `by_path` is: a second record can disagree with the candidates it describes. Counted
        over Path A's answers only — crediting Path B for Path A's compliance would report a
        figure for a prompt nobody sent.
        """
        spans = [
            candidate.out_ms - candidate.in_ms
            for candidate in self.candidates
            if candidate.verbal_rank is not None
        ]
        return {
            "asked": len(spans),
            "in_range": sum(
                1 for span in spans if MIN_CANDIDATE_SPAN_MS <= span <= MAX_CANDIDATE_SPAN_MS
            ),
        }

    def _editorial_ran(self) -> dict[str, Any] | None:
        """Stage 4's verdict, when one was reached. `None` where nothing is known."""
        if self.editorial is not None or self.clip is None or self.clip.editorial is None:
            return None
        return {"skipped": False, "stage": "editorial", "judge": self.clip.editorial.judge}

    def _diarization_ran(self) -> dict[str, Any] | None:
        """Stage 0 diarization success, derived from its measured turn artifact."""
        if self.diarization is not None or not isinstance(self.ingest, IngestResult):
            return None
        turns = self.ingest.diarization
        if turns is None:
            return None
        return {
            "skipped": False,
            "stage": "diarization",
            "turns": len(turns),
            "speakers": len({turn.speaker for turn in turns}),
        }

    def skipped(self) -> tuple[tuple[str, StageSkipped], ...]:
        """Every stage that did not run, in pipeline order.

        Derived from the dataclass, not listed here. It was a hand-written tuple of nine
        stages, and `delivery` could be deleted from it with the whole suite green (D-171).
        The exit code survived that — `complete` separately requires
        `isinstance(self.delivery, Delivery)` — but the report did not: measured, a run with
        the delivery stage skipped printed *"INCOMPLETE — 1 stage(s) did not run"* instead of
        two, never named the delivery set, and dropped its `blocked_by=('§2 delivery set',)`
        on the floor. §1 of this module is *fail visible, not silent*, and an unnamed failure
        is the silent case.

        Field declaration order **is** pipeline order, so the derived sequence is the one the
        list spelled out, and a stage added to the dataclass later cannot be forgotten here.
        """
        return tuple(
            (field.name, value)
            for field in fields(self)
            if isinstance(value := getattr(self, field.name), StageSkipped)
        )

    @property
    def complete(self) -> bool:
        """True only when every §3 stage ran.

        Producing a clip is not the same as being the system §3 describes, and a runner that
        conflated them would report success for a pipeline missing its discovery and its judge.
        """
        # `None` means "this stage succeeded and has no separate result object" for the visual
        # index, discovery and editorial seams. It is also every dataclass field's construction
        # default, so "there are no StageSkipped values" alone lets an empty PipelineRun claim
        # success. Require the material evidence that a finished run necessarily leaves behind.
        if self.episode_manifest is not None:
            return (
                self.episode_manifest.reconciled
                and not self.episode_manifest.has_partial_failure
                and not self.skipped()
                and self.episode_manifest.clips_count > 0
            )
        return (
            not self.skipped()
            and isinstance(self.ingest, IngestResult)
            and self.ingest.diarization is not None
            and isinstance(self.transcript, NormalizedTranscript)
            and isinstance(self.index, Bm25Index)
            and bool(self.visual_windows)
            and bool(self.candidates)
            and isinstance(self.boundary, Boundary)
            and isinstance(self.clip, Clip)
            and self.clip.editorial is not None
            and isinstance(self.render, RenderResult)
            and isinstance(self.delivery, Delivery)
        )

    def to_dict(self) -> dict[str, Any]:
        def encode(value: object) -> Any:
            if value is None:
                return None
            if isinstance(value, StageSkipped):
                return value.to_dict()
            to_dict = getattr(value, "to_dict", None)
            return to_dict() if callable(to_dict) else str(value)

        raw = self.raw_diagnostics
        gaps = raw.unaligned if raw is not None else self.transcript_gaps
        corrections = (
            raw.rejected_validator_corrections
            if raw is not None
            else self.rejected_validator_corrections
        )
        scores = scores_from_transcript(raw) if raw is not None else ()
        replay_available = bool(scores)
        decisions = select_for_validation(scores) if replay_available else self.escalation
        diagnostics_status = (
            "recorded"
            if raw is not None
            else ("partial" if gaps or corrections or decisions else "unavailable")
        )
        original_routing = raw is not None and raw.segment_origins is not None
        validator_disabled = (
            raw is not None
            and raw.segment_origins is not None
            and all(origin.outcome == "validator-disabled" for origin in raw.segment_origins)
        )
        routing_status = (
            "validator-disabled"
            if validator_disabled
            else (
                "recorded-original"
                if original_routing
                else (
                    "legacy-selected-replay"
                    if replay_available
                    else ("partial-unbound" if decisions else "unavailable")
                )
            )
        )
        routing_summary: dict[str, Any] | None
        if replay_available or decisions:
            routing_summary = {
                "scored_segments": len(decisions),
                "escalated": (
                    0
                    if validator_disabled
                    else sum(1 for decision in decisions if decision.escalate)
                ),
                "disagreement_threshold_cer": DEFAULT_DISAGREEMENT_CER
                if replay_available
                else None,
                "by_trigger": {
                    "quartile_only": sum(
                        1
                        for decision in decisions
                        if decision.escalate and "disagree" not in decision.reason
                    ),
                    "disagreement_only": sum(
                        1
                        for decision in decisions
                        if decision.escalate
                        and "disagree" in decision.reason
                        and "quartile" not in decision.reason
                    ),
                    "both": sum(
                        1
                        for decision in decisions
                        if decision.escalate
                        and "disagree" in decision.reason
                        and "quartile" in decision.reason
                    ),
                }
                if replay_available
                else None,
                "segments": (
                    []
                    if validator_disabled
                    else [
                        {
                            "segment_id": decision.segment_id,
                            "escalate": decision.escalate,
                            "reason": decision.reason,
                        }
                        for decision in decisions
                        if decision.escalate
                    ]
                ),
            }
            if validator_disabled:
                routing_summary["validator_enabled"] = False
                routing_summary["would_escalate"] = sum(
                    1 for decision in decisions if decision.escalate
                )
        else:
            routing_summary = None

        return {
            "media_id": self.media_id,
            "source": self.source,
            "work_dir": self.work_dir,
            "complete": self.complete,
            "skipped": [name for name, _ in self.skipped()],
            "ingest": encode(self.ingest),
            "diarization": encode(self.diarization) or self._diarization_ran(),
            "asr_diagnostics_status": diagnostics_status,
            "asr_routing_status": routing_status,
            "transcript_gaps": [
                {
                    "start_ms": gap.start_ms,
                    "end_ms": gap.end_ms,
                    "duration_ms": gap.end_ms - gap.start_ms,
                    "reason": gap.reason,
                }
                for gap in gaps
            ]
            if raw is not None or gaps
            else None,
            "speech_without_transcription_ms": (
                sum(gap.end_ms - gap.start_ms for gap in gaps) if raw is not None else None
            ),
            # D-332: greedy segments that looped and were re-decoded once with beam 5.
            "beam5_retries": (
                sum(1 for item in raw.segment_confidence if item.decode_mode == "beam5_retry")
                if raw is not None
                else None
            ),
            "clip_scoped_asr_wall_s": self.clip_scoped_asr_wall_s,
            "clip_scoped_asr_regions": self.clip_scoped_asr_regions,
            "clip_scoped_asr_audio_ms": self.clip_scoped_asr_audio_ms,
            "rejected_validator_corrections": [
                {
                    "start_ms": item.start_ms,
                    "end_ms": item.end_ms,
                    "duration_ms": item.end_ms - item.start_ms,
                    "validator": item.validator,
                    "reason": item.reason,
                }
                for item in corrections
            ]
            if raw is not None or corrections
            else None,
            "escalation": routing_summary if original_routing else None,
            "escalation_diagnostics": {
                "input_evidence": (
                    "selected-output-replay" if replay_available else "unbound-reported"
                ),
                "summary": routing_summary,
            }
            if not original_routing and routing_summary is not None
            else None,
            "transcript": (
                self.transcript.to_dict()
                if isinstance(self.transcript, StageSkipped)
                else (
                    json.loads(self.transcript.to_json()) if self.transcript is not None else None
                )
            ),
            "index": (
                self.index.to_dict()
                if isinstance(self.index, StageSkipped)
                else (
                    {
                        "document_count": len(self.index.documents),
                        "ngram_size": self.index.ngram_size,
                        "ngram_weight": self.index.ngram_weight,
                    }
                    if self.index is not None
                    else None
                )
            ),
            "sentence_count": len(self.sentences),
            "visual_windows": [w.to_dict() for w in self.visual_windows],
            "visual_query_source": self.visual_query_source,
            "delivery": encode(self.delivery),
            "candidates": [c.to_dict() for c in self.candidates],
            "billed_calls": [call.to_dict() for call in self.billed_calls],
            "total_cost_usd_estimate": round(
                sum(call.cost_usd_estimate for call in self.billed_calls), 6
            ),
            "total_tokens_billed": sum(call.tokens for call in self.billed_calls),
            # §5 makes rejection first-class and calls the rejection set "your only measure
            # of recall"; §8.2 measures Recall@20 *per discovery path*, so the split is here
            # rather than left for a reader to compute. Reported even when empty — an
            # absent key cannot be told apart from a build that does not record rejections,
            # which is the same reason D-145 reports zero gaps explicitly.
            "rejected": [r.to_dict() for r in self.rejected],
            "rejected_by_path": self._rejected_by_path(),
            "visual_index": encode(self.visual_index),
            # A stage that ran says so. `discovery` and `editorial` hold *only* a `StageSkipped`
            # or `None`, and `None` is how success was represented — so a reader checking
            # `report["discovery"]` got `null` whether Stage 3 produced candidates or was never
            # attempted, and had to cross-reference `candidates` to tell which. Measured on the
            # real 38-minute run: `discovery: null` alongside **7** merged candidates, with
            # "discovery" absent from `skipped` too. This module's §1 is fail visible, not
            # silent; a stage reporting nothing about itself is the silent case. D-146.
            "discovery": encode(self.discovery) or self._discovery_ran(),
            "editorial": encode(self.editorial) or self._editorial_ran(),
            "boundary": encode(self.boundary),
            "clip": self.clip.to_dict() if self.clip is not None else None,
            # `asdict`, matching how `RawTranscript.to_json`/`NormalizedTranscript.to_json`
            # already serialize their own `words: tuple[Word, ...]` — `Sentence` needs no
            # separate `to_dict` when the stdlib one already does this correctly for a plain
            # nested dataclass.
            "selected_sentences": [asdict(sentence) for sentence in self.selected_sentences],
            "render": (
                encode(self.render)
                if isinstance(self.render, StageSkipped)
                else (
                    {
                        "path": self.render.path,
                        "width": self.render.width,
                        "height": self.render.height,
                        # Both, because they are two facts and their agreement is the check.
                        "duration_ms": self.render.measured_duration_ms,
                        "requested_duration_ms": self.render.requested_duration_ms,
                        "reframe": self.render.reframe.value,
                        "encoder": self.render.encoder.value,
                        "ffmpeg_version": self.render.ffmpeg_version,
                        "brand_kit": (
                            self.render.brand_kit.to_dict()
                            if self.render.brand_kit is not None
                            else None
                        ),
                    }
                    if self.render is not None
                    else None
                )
            ),
            "episode_manifest": (
                self.episode_manifest.to_dict() if self.episode_manifest is not None else None
            ),
        }


# The stages that need something this machine does not have. Written once, here, so the run
# report and the README cannot drift apart about what is missing.
_STAGE_0_DIARIZATION = StageSkipped(
    stage="diarization",
    reason=(
        "no Stage 0 diarization producer was enabled. Community-1 remains gated; enable only "
        "an authenticated, integrity-verified producer rather than treating no result as zero "
        "speakers."
    ),
    blocked_by=("Stage 0 diarization producer not enabled",),
)
_STAGE_1_ASR = StageSkipped(
    stage="transcript",
    reason=(
        "no Stage 1 producer was enabled. Supply --transcript or run the canonical "
        "omniASR_LLM_7B_v2 + omniASR_CTC_3B_v2 path with --omni-asr."
    ),
    blocked_by=("Stage 1 producer not enabled",),
)
_STAGE_2_VISUAL = StageSkipped(
    stage="visual_index",
    reason=(
        "local visual retrieval was not enabled. Use --visual to compose frame extraction, "
        "Qwen indexing, top-50 retrieval, reranking, a 5–10 survivor set and VideoChat3."
    ),
    blocked_by=("visual discovery not enabled",),
)
_STAGE_3_DISCOVERY = StageSkipped(
    stage="discovery",
    reason=(
        "no Stage 3 producer was enabled. Select --gemini or --vertex-project for Path A, "
        "--visual with --visual-query for composed Path B — Stage 2 must retrieve against a "
        "query, and the whole transcript is the corpus rather than a fallback query — or both "
        "for the two-sided union."
    ),
    blocked_by=("discovery producer not enabled",),
)
_STAGE_3_NOTHING_FOUND = StageSkipped(
    stage="discovery",
    reason=(
        "Every enabled discovery path ran and returned no candidates. That is a real answer "
        "about this media, not a model failure — but no clip can be cut from it."
    ),
    blocked_by=("no candidates",),
)
_STAGE_4_JUDGE = StageSkipped(
    stage="editorial",
    reason=(
        "no Stage 4 judge or persisted verdict was supplied. Use --gemini for non-confidential "
        "work, --vertex-project with governance confirmation for confidential work, or "
        f"--verdict for an already-reviewed exact span. Note that §4/D-339 pins "
        f"{KURDISH_EDITORIAL_JUDGE} "
        "on the paid tier, so --gemini needs billing on the key's project — BLOCKED.md #3."
    ),
    blocked_by=("Stage 4 judgment not enabled",),
)


def _skip_reason(outcome: object) -> str | None:
    """The reason a stage recorded for not running, or `None` when it ran.

    The bridge between `PipelineRun`'s stage records and `events.py`'s stage events, so the two
    cannot disagree: an event that says "skipped" reads its reason from the very object the
    report will carry, rather than from a second string written beside it. `events.py` takes
    the reason rather than the record precisely so it needs no import from this module.
    """
    return outcome.reason if isinstance(outcome, StageSkipped) else None


def _not_reached(stage: str, dependency: str) -> StageSkipped:
    return StageSkipped(
        stage=stage,
        reason=f"{stage} did not run because {dependency} was not available.",
        blocked_by=(dependency,),
    )


def _nothing_fits_a_candidate(
    candidates: Sequence[MergedCandidate],
    sentences: Sequence[Sentence],
    minimum: int,
    *,
    allow_padding: bool = True,
) -> StageSkipped:
    """Why `--auto-select` chose nothing, in the numbers the run already has.

    Without this the operator reads `_not_reached`'s "complete selected sentences was not
    available" — the symptom — and goes looking for a broken selector. The cause is arithmetic
    between two measurements this run holds, and neither is a defect: §5 selects complete
    sentences *wholly inside* a candidate, so a retrieval unit shorter than a sentence can
    contain none however good the retrieval was.

    Measured on the real 38-minute file with the champion transcript: 7 candidates spanning
    3.48–3.96 s against 184 complete sentences of 0.41–102.52 s, median 6.72 s — **0** fit. A
    window holds `max_frames / fps` seconds, so this machine's 8-frame ceiling (`BLOCKED.md`
    #17, D-108) at the declared 2.0 fps gives a 4 s unit where §3 describes 32 s. The ceiling
    shortens the *window*, not the run, and that is what makes it reach Stage 5 with nothing.
    D-185.
    """
    spans = sorted(candidate.out_ms - candidate.in_ms for candidate in candidates)
    lengths = sorted(s.end_ms - s.start_ms for s in sentences if s.complete)
    median = lengths[len(lengths) // 2] if lengths else 0
    # T3 gave every candidate a second chance, so "nothing fits" now has two causes and they
    # want different answers from the operator. A candidate that grew but stayed short says the
    # episode ran out of complete sentences around it; one that could not seed at all says the
    # window landed where no complete sentence is. Reporting the first as the second sends
    # someone to widen a retrieval window that was never the problem.
    grown = sorted(
        _run_span_ms(
            _grown_sentence_run(candidate, sentences, minimum, allow_padding=allow_padding),
            sentences,
        )
        for candidate in candidates
    )
    if grown and grown[-1] > 0:
        return StageSkipped(
            stage="boundary",
            reason=(
                f"--auto-select examined {len(candidates)} candidate(s) spanning "
                f"{spans[0] / 1000:.2f}–{spans[-1] / 1000:.2f}s and grew each one outward on "
                f"complete sentence boundaries, but the longest reached only "
                f"{grown[-1] / 1000:.2f}s against the {minimum / 1000:.2f}s minimum (D-254). "
                f"The transcript has {len(lengths)} complete sentence(s) of "
                f"{(lengths[0] / 1000) if lengths else 0:.2f}–"
                f"{(lengths[-1] / 1000) if lengths else 0:.2f}s, median {median / 1000:.2f}s — "
                f"so this is the episode running out of complete sentences, not a window too "
                f"narrow to hold one."
            ),
            blocked_by=("a candidate that grows to the target minimum",),
        )
    return StageSkipped(
        stage="boundary",
        reason=(
            f"--auto-select examined {len(candidates)} candidate(s) spanning "
            f"{spans[0] / 1000:.2f}–{spans[-1] / 1000:.2f}s and found no complete sentence "
            f"wholly inside any of them. The transcript has {len(lengths)} complete "
            f"sentence(s) of {(lengths[0] / 1000) if lengths else 0:.2f}–"
            f"{(lengths[-1] / 1000) if lengths else 0:.2f}s, median {median / 1000:.2f}s. A "
            f"candidate window holds max_frames/fps seconds, so a lowered frame ceiling "
            f"shortens the retrieval unit — see BLOCKED.md #17."
        ),
        blocked_by=("no complete sentence fits a candidate window",),
    )


def _file_digest(path: Path) -> str:
    """SHA-256 of a file, streamed. Measured in D-132: 0.1 s for the real 82 MB source.

    Restored across the readiness merge: it was deleted there with the flat delivery
    writer, but Stage 1's reuse key is a second, unrelated caller and it survived.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assert_source_unchanged(source: Path, expected_sha256: str, boundary: str) -> None:
    """Refuse when a later pixel consumer would reopen different source bytes."""
    try:
        actual = _file_digest(source)
    except OSError as exc:
        raise ValueError(f"cannot verify source media before {boundary}: {exc}") from exc
    if actual != expected_sha256:
        raise ValueError(
            f"source media changed before {boundary}: Stage 0 measured {expected_sha256}, "
            f"but the current bytes hash to {actual}"
        )


def _operational_failure(stage: str, component: str, exc: Exception) -> StageSkipped:
    """A known runtime/domain refusal, retaining its concrete cause in the run report."""
    detail = _safe_exception_text(str(exc), budget=1_024)
    reason = f"{component} failed with {type(exc).__name__}: {detail}"
    notes = _safe_exception_notes(exc)
    if notes:
        reason = f"{reason}; exception notes: {notes}"
    return StageSkipped(
        stage=stage,
        reason=reason,
        blocked_by=(component,),
    )


def _ingest_failure_run(
    identifier: str, source: Path, work_dir: Path, exc: IngestError | OSError
) -> PipelineRun:
    """Report an operational Stage 0 refusal without pretending later stages ran.

    Ingest is the root of the media clock, audio, VAD and shot-window graph. There is no
    meaningful partial object to synthesize when it fails, but there is a meaningful run
    report: Stage 0's concrete refusal followed by every dependent stage naming that root
    blocker. Returning it keeps ``--json`` machine-readable for the same operational failures
    that model stages already normalize, while source/argument/schema errors remain exceptions.
    """
    dependency = "Stage 0 ingest"
    return PipelineRun(
        media_id=identifier,
        source=str(source),
        work_dir=str(work_dir),
        ingest=_operational_failure("ingest", dependency, exc),
        diarization=_not_reached("diarization", dependency),
        transcript=_not_reached("transcript", dependency),
        index=_not_reached("index", dependency),
        visual_index=_not_reached("visual_index", dependency),
        discovery=_not_reached("discovery", dependency),
        editorial=_not_reached("editorial", dependency),
        boundary=_not_reached("boundary", dependency),
        render=_not_reached("render", dependency),
        delivery=_not_reached("delivery", dependency),
    )


def _safe_exception_text(value: str, budget: int) -> str:
    """A printable, single-line exception detail within a deterministic hard limit."""
    if budget <= 0:
        return ""
    kept: list[str] = []
    pending_space = False
    for character in value:
        if not character.isprintable() or character.isspace():
            pending_space = bool(kept)
            continue
        if pending_space:
            if len(kept) >= budget:
                kept[-1] = "…"
                return "".join(kept)
            kept.append(" ")
            pending_space = False
        if len(kept) >= budget:
            kept[-1] = "…"
            return "".join(kept)
        kept.append(character)
    return "".join(kept)


def _safe_exception_notes(exc: Exception, budget: int = 512, maximum: int = 4) -> str:
    """Printable, single-line exception notes within one deterministic total budget."""
    raw_notes = getattr(exc, "__notes__", ())
    if not isinstance(raw_notes, list | tuple) or budget <= 0 or maximum <= 0:
        return ""
    kept: list[str] = []
    remaining = budget
    for raw_note in raw_notes[:maximum]:
        if not isinstance(raw_note, str):
            continue
        separator = 3 if kept else 0
        available = remaining - separator
        if available <= 0:
            break
        normalized = _safe_exception_text(raw_note, available)
        if not normalized:
            continue
        kept.append(normalized)
        remaining -= separator + len(normalized)
        if remaining <= 0:
            break
    return " | ".join(kept)


@contextmanager
def _release_grounder_after_use(component: object) -> Iterator[None]:
    """Unload TimeLens without masking the inference failure that triggered cleanup."""
    closer = getattr(component, "close", None)
    try:
        yield
    except BaseException as primary:
        if callable(closer):
            try:
                closer()
            except BaseException as cleanup:
                primary.add_note(
                    "TimeLens cleanup failed: "
                    f"{type(cleanup).__name__}: {_safe_exception_text(str(cleanup), 384)}"
                )
        raise
    else:
        if callable(closer):
            try:
                closer()
            except (OSError, RuntimeError) as exc:
                raise GroundingError(
                    "TimeLens cleanup failed after inference: "
                    f"{type(exc).__name__}: {_safe_exception_text(str(exc), 384)}"
                ) from exc


# Above this, a hole between two selected sentences stops reading as a beat and starts
# reading as a fault in the file. §4.2 already knows where the speaker stopped, from the same
# VAD this run measured; nothing was looking at how long they stopped for.
MAX_INTERNAL_SILENCE_MS: Final = 1_500


def dead_air_flags(
    selected: Sequence[Sentence], limit_ms: int = MAX_INTERNAL_SILENCE_MS
) -> tuple[str, ...]:
    """Name every silent hole inside the cut, as §5 `qc.flags` entries.

    Not a refusal. A two-second pause before a punchline is editing; a six-second one is a
    clip nobody watched before shipping, and the difference is a judgement a person makes.
    What was wrong was that nothing measured it at all — `qc.flags` was constructed empty on
    every run, so §2's gate had no automated finding to put in front of the human it gates on.

    Measured on the real 38-minute source: a contiguous six-sentence selection carried a
    5,990 ms hole, and the rendered clip sat silent for six of its fifty-six seconds with
    every check in this pipeline green.

    Raises:
        ValueError: `limit_ms` is negative.
    """
    if limit_ms < 0:
        raise ValueError("dead-air limit must be non-negative")
    return tuple(
        f"dead_air:{earlier.end_ms}-{later.start_ms}ms"
        for earlier, later in pairwise(selected)
        if later.start_ms - earlier.end_ms > limit_ms
    )


def _qc_with_measured_flags(qc: Qc | None, selected: Sequence[Sentence]) -> Qc | None:
    """Fold this run's automated findings into the QC record the clip will carry."""
    if qc is None:
        return None
    flags = dead_air_flags(selected)
    if not flags:
        return qc
    # `auto_pass` cannot stay true beside a finding: it is the field that says automation had
    # no objection. `human_reviewed` is untouched — only a person may set that.
    return replace(qc, auto_pass=False, flags=tuple(dict.fromkeys((*qc.flags, *flags))))


def assert_time_contiguous(sentences: Sequence[Sentence], selection: tuple[int, ...]) -> None:
    """Refuse a selection whose span covers a sentence it does not include.

    `assert_contiguous` checks that the *indices* form a run. That is not the property that
    matters: the clip is cut in time, so what must hold is that no unselected sentence falls
    inside the selected span. Those coincide only when the sentence list is already in
    chronological order, and nothing guaranteed that — a caller-supplied transcript with words
    out of time order produces an index-contiguous selection whose window contains real,
    un-captioned Kurdish speech.

    That is precisely the defect `assert_contiguous` was added to prevent, reachable through a
    dimension the fix never checked. Found by the second independent review.
    """
    if not selection:
        return
    chosen = {sentences[i] for i in selection}
    start = min(s.start_ms for s in chosen)
    end = max(s.end_ms for s in chosen)
    swallowed = [
        (i, s)
        for i, s in enumerate(sentences)
        if i not in selection and s.start_ms < end and s.end_ms > start
    ]
    if swallowed:
        names = ", ".join(f"#{i} ({s.start_ms}-{s.end_ms} ms)" for i, s in swallowed)
        raise ValueError(
            f"the selected sentences span {start}-{end} ms, which overlaps sentence(s) not "
            f"selected: {names}. The clip would run across speech that has no caption and is "
            f"missing from the transcript that ships to the client (§4.1)."
        )


def assert_contiguous(selection: tuple[int, ...], total: int) -> None:
    """Refuse a selection that skips a sentence it spans.

    §5's anchors come from the first and last *selected* complete sentence, and the invariant
    check only compares numbers — so selecting sentences 0 and 2 produces a boundary spanning
    sentence 1, and the clip renders with real Kurdish speech in the middle that has no caption
    and is absent from the `raw_ckb` §4.1 says ships to the client. The numbers all agree; the
    artifact lies. Found by the independent review of 2026-08-07.

    Out-of-order indices are fine — sorted, they are still a run.

    Raises:
        ValueError: the selection has duplicates, or skips a sentence between its ends.
    """
    if len(set(selection)) != len(selection):
        raise ValueError(f"sentence selection {selection} contains a duplicate index")
    ordered = sorted(selection)
    if ordered and ordered != list(range(ordered[0], ordered[-1] + 1)):
        missing = sorted(set(range(ordered[0], ordered[-1] + 1)) - set(ordered))
        raise ValueError(
            f"sentence selection {selection} is not contiguous — it spans sentence(s) "
            f"{missing} without including them. The clip would run across speech that has no "
            f"caption and is missing from the transcript that ships to the client."
        )


def _candidate_priority(candidate: MergedCandidate) -> tuple[int, int, int, str]:
    """Order survivors without comparing unlike verbal and visual scores."""
    ranks = tuple(
        rank for rank in (candidate.verbal_rank, candidate.visual_rank) if rank is not None
    )
    best_rank = min(ranks) if ranks else sys.maxsize
    agreement = 0 if candidate.discovery_path is DiscoveryPath.BOTH else 1
    return best_rank, agreement, candidate.in_ms, candidate.candidate_id


def _candidate_for_judging(
    candidates: Sequence[MergedCandidate],
    selected_span: tuple[int, int] | None,
) -> MergedCandidate:
    """Choose the survivor being cut, or the best per-path-ranked survivor."""
    if not candidates:
        raise ValueError("cannot choose a candidate from an empty survivor list")
    if selected_span is None:
        return min(candidates, key=_candidate_priority)

    selected_in, selected_out = selected_span
    containing: list[MergedCandidate] = []
    for candidate in candidates:
        if candidate.in_ms <= selected_in and candidate.out_ms >= selected_out:
            containing.append(candidate)
    if not containing:
        raise ValueError(
            f"the selected sentence span {selected_in}..{selected_out} ms is not contained by "
            f"any of Stage 3's {len(candidates)} candidate(s). A partial overlap cannot carry "
            f"that candidate's score, path or visual evidence onto different footage."
        )
    return min(
        containing,
        key=lambda candidate: (
            candidate.out_ms - candidate.in_ms,
            *_candidate_priority(candidate),
        ),
    )


def _complete_sentences_within(
    candidate: MergedCandidate, sentences: Sequence[Sentence]
) -> list[int]:
    """Indices of the complete sentences lying wholly inside `candidate`.

    Shared by the selector and by the rejection record deliberately: the reason written into
    the artifact has to be the reason the code acted on, and two copies of this predicate could
    drift into a rejection that says "no complete sentence lies inside it" about a candidate the
    selector would have accepted.
    """
    return [
        index
        for index, sentence in enumerate(sentences)
        if sentence.complete
        and sentence.start_ms >= candidate.in_ms
        and sentence.end_ms <= candidate.out_ms
    ]


def _rejected_candidates(
    candidates: Sequence[MergedCandidate],
    chosen: MergedCandidate,
    sentences: Sequence[Sentence],
    selected_span: tuple[int, int] | None,
    minimum: int,
    *,
    allow_padding: bool = True,
) -> tuple[RejectedCandidate, ...]:
    """§5: "Every rejected candidate keeps a `reject_reason` and its `discovery_path`."

    One producer, taken after the selection settles, so a candidate cannot be recorded twice
    under two decisions and counted twice in the recall it is the only measure of. The reasons
    are read off computations the runner already performed — the containment test
    `_candidate_for_judging` runs, and the eligibility `_automatic_sentence_selection` runs —
    never invented for the record.

    Nothing is recorded when nothing was chosen: a run that never reached a selection did not
    reject anything, and saying it did would put candidates in §8.2's rejection column that no
    decision ever ruled out.
    """
    rejected: list[RejectedCandidate] = []
    effective_min = minimum if allow_padding else 0
    for candidate in candidates:
        if candidate.candidate_id == chosen.candidate_id:
            continue
        grown = (
            _grown_sentence_run(candidate, sentences, minimum, allow_padding=allow_padding)
            if sentences
            else ()
        )
        if sentences and not grown:
            reason = (
                "no complete sentence overlaps this candidate, so there is nothing to grow a "
                "clip around (Kurdish invariant #2)"
            )
        elif sentences and _run_span_ms(grown, sentences) < effective_min:
            reason = (
                f"grew to {_run_span_ms(grown, sentences) / 1000:.2f}s on complete sentence "
                f"boundaries, short of the {effective_min / 1000:.2f}s minimum (D-254)"
            )
        elif selected_span is not None and not (
            candidate.in_ms <= selected_span[0] and candidate.out_ms >= selected_span[1]
        ):
            reason = (
                f"does not contain the selected span {selected_span[0]}..{selected_span[1]} ms; "
                f"a partial overlap cannot carry this candidate's score or path onto different "
                f"footage"
            )
        else:
            reason = f"out-ranked by survivor {chosen.candidate_id}"
        rejected.append(
            RejectedCandidate(
                media_id=candidate.media_id,
                in_ms=candidate.in_ms,
                out_ms=candidate.out_ms,
                discovery_path=candidate.discovery_path,
                reject_reason=reason,
            )
        )
    return tuple(rejected)


def _sentence_run_for_candidate(
    candidate: MergedCandidate, sentences: Sequence[Sentence]
) -> tuple[int, ...]:
    """The longest complete contiguous sentence run wholly inside one candidate, or `()`.

    Extracted from `_automatic_sentence_selection` so the question can be asked of *every*
    candidate rather than answered once for the whole set. Stage 4 judged only the best-ranked
    survivor, and the run lived or died on that single sample: measured twice, 26 candidates and
    18 candidates, one judged each time, hook 0.20 both times. Asking more than one starts here.

    Empty is a real answer and a common one. D-185 measured 7 candidates spanning 3.48-3.96 s
    against sentences with a 6.72 s median and **zero** wholly inside any candidate — so a caller
    can learn a candidate is uncuttable without spending a billed Stage 4 call to find out.
    """
    return _longest_run(_complete_sentences_within(candidate, sentences), sentences)


def _longest_run(indices: Sequence[int], sentences: Sequence[Sentence]) -> tuple[int, ...]:
    """The longest contiguous stretch of `indices`, measured in time rather than in count.

    Ties break on the earlier start, so a re-run never reshuffles a selection someone is
    reviewing — the same reason Path A's ranking breaks ties on start time.
    """
    if not indices:
        return ()
    runs: list[list[int]] = [[indices[0]]]
    for index in indices[1:]:
        if index == runs[-1][-1] + 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    best = max(
        runs,
        key=lambda run: (
            sentences[run[-1]].end_ms - sentences[run[0]].start_ms,
            -run[0],
        ),
    )
    return tuple(best)


def _complete_sentences_overlapping(
    candidate: MergedCandidate, sentences: Sequence[Sentence]
) -> list[int]:
    """Indices of the complete sentences a candidate touches at all.

    The inverse of `_complete_sentences_within`, and a separate function rather than a loosened
    one: `_complete_sentences_within` is shared with `_rejected_candidates` so the reason in the
    artifact is the reason the code acted on, and widening it in place would silently rewrite
    every rejection record's meaning.

    This exists because containment fails in both directions. Measured on the real 20-minute
    episode: sentences at a 10.2 s median against candidates of about 5 s, so 14 of 15
    candidates had no complete sentence *inside* them while sitting comfortably inside one.
    """
    return [
        index
        for index, sentence in enumerate(sentences)
        if sentence.complete
        and sentence.start_ms < candidate.out_ms
        and sentence.end_ms > candidate.in_ms
    ]


def _run_span_ms(run: Sequence[int], sentences: Sequence[Sentence]) -> int:
    """How long a sentence run runs, or 0 for an empty one."""
    return sentences[run[-1]].end_ms - sentences[run[0]].start_ms if run else 0


def _grown_sentence_run(
    candidate: MergedCandidate,
    sentences: Sequence[Sentence],
    minimum: int,
    *,
    allow_padding: bool = True,
) -> tuple[int, ...]:
    """The sentence run to judge: the seed inside or around `candidate`, grown to D-254's range.

    When `allow_padding` is False (the default in production profile and assembly mode per B3),
    no outward padding sentences are added. A moment is as long as its setup and payoff.
    Length targets are met by assembling discrete moments via `assemble_spans`, never padding.

    Stage 3 candidates are seeds rather than final spans. Path A was asked for "a short social
    clip" and told nothing about how long a clip is, so it answered with 1.1-second spans and
    §2's gate refused them as fragments — the system refusing what it asked for. T2 put the
    range in the prompt; this is the half that does not depend on a model honouring it.

    Three rules, in order:

    * **At or above the minimum, nothing moves.** A candidate the model got right is not
      something to improve, and an over-long one is a real clip: trimming it to hit a number
      would invent an edit nobody asked for (owner decision, 2026-08-27, D-254).
    * **Below it, grow outward alternately**, starting behind the seed. Alternating keeps the
      moment the judge liked away from both edges — a hook buried at the end is as useless as
      one with no setup in front of it.
    * **Complete sentences only, and Kurdish invariant #2 outranks the target.** Growth stops at
      a sentence §4.2 could not confirm finished and returns a span short of the minimum. That
      is a real answer about the footage, and T4 is what refuses to judge it.

    Growth can overshoot the maximum by at most the one sentence that crossed the minimum. That
    is accepted rather than cut: ep01 contains a single 105 s sentence, and half of it is not a
    sentence.
    """
    seed = _sentence_run_for_candidate(candidate, sentences) or _longest_run(
        _complete_sentences_overlapping(candidate, sentences), sentences
    )
    if not seed or not allow_padding or candidate.out_ms - candidate.in_ms >= minimum:
        return seed
    first, last = seed[0], seed[-1]
    behind = True
    while sentences[last].end_ms - sentences[first].start_ms < minimum:
        can_prepend = first > 0 and sentences[first - 1].complete
        can_append = last + 1 < len(sentences) and sentences[last + 1].complete
        if not can_prepend and not can_append:
            break
        # Behind when it is that side's turn, and whenever the other side is fenced off.
        if can_prepend and (behind or not can_append):
            first -= 1
        else:
            last += 1
        behind = not behind
    return tuple(range(first, last + 1))


# Set by Hawa on 2026-08-26. Each judged candidate is one billed Stage 4 request — §3's table
# puts that at roughly $0.36-0.72 with video — so five is about $2-3.50 a run, and a run that
# finds nothing shippable still pays for all of them. One is the escape hatch back to the
# original cost, and reproduces the original behaviour exactly.
DEFAULT_JUDGE_TOP_N: Final = 5


def _verdict_is_shippable(verdict: JudgeVerdict) -> bool:
    """Whether §2's editorial thresholds would let this verdict become a clip.

    The same three conditions `Clip.assert_renderable` enforces (D-253), consulted earlier so
    selection can prefer a verdict that will survive the gate rather than discovering at the
    artifact boundary that it will not. **The gate remains the authority** — this predicate
    choosing a clip does not exempt it from being checked again before the encoder starts.
    """
    return (
        verdict.hook_score >= MIN_HOOK_SCORE
        and verdict.misleading_edit_risk <= MAX_MISLEADING_EDIT_RISK
        and verdict.self_contained
        and verdict.meaning_fidelity >= MIN_MEANING_FIDELITY
        and verdict.cultural_landing >= MIN_CULTURAL_LANDING
    )


def _no_shippable_verdict_reason(
    judged: Sequence[tuple[MergedCandidate, tuple[int, ...], JudgeVerdict]],
) -> str:
    """Name every candidate and every score, because the run that produced them was billed.

    "No candidate passed" without the numbers costs the operator another paid run to learn what
    was close. Measured on two real episodes, every judged candidate scored hook 0.20 — which is
    a very different message from one that scored 0.74.
    """
    scored = "; ".join(
        f"{candidate.candidate_id} hook {verdict.hook_score:.2f}, misleading-edit "
        f"{verdict.misleading_edit_risk:.2f}"
        + ("" if verdict.self_contained else ", not self-contained")
        for candidate, _, verdict in judged
    )
    return (
        f"{len(judged)} candidate(s) were judged and none cleared §2's editorial thresholds "
        f"(hook >= {MIN_HOOK_SCORE:.2f}, misleading-edit <= {MAX_MISLEADING_EDIT_RISK:.2f}, "
        f"self-contained): {scored}. Every verdict is kept under stage4/ — this episode has no "
        f"clip worth shipping, which is an answer about the footage rather than a failure."
    )


def _judgeable_plans(
    candidates: Sequence[MergedCandidate],
    sentences: Sequence[Sentence],
    limit: int,
    minimum: int,
    *,
    allow_padding: bool = True,
) -> tuple[tuple[MergedCandidate, tuple[int, ...]], ...]:
    """The first `limit` candidates that could actually become a clip, in priority order.

    A candidate containing no complete contiguous sentence run cannot be cut, and finding that
    out must not cost a Stage 4 request. D-185 measured it as the common case rather than the
    rare one — 7 candidates spanning 3.48-3.96 s against sentences with a 6.72 s median, and
    zero wholly inside any candidate — so at N=5 a naive loop would spend five billed calls to
    learn nothing. Eligibility is decided here, from data this run already has.

    A run that growth could not bring to `minimum` is refused here too, for the same reason
    and at the same cost: §2's editorial gate would score it as a fragment — measured, hook 0.90
    against misleading-edit 0.85 on 5.3 s — and that verdict is billed before it is read.

    Raises:
        ValueError: `limit` is not positive.
    """
    if limit < 1:
        raise ValueError(f"judge_top_n must be at least 1, got {limit}")
    plans: list[tuple[MergedCandidate, tuple[int, ...]]] = []
    effective_min = minimum if allow_padding else 0
    for candidate in sorted(candidates, key=_candidate_priority):
        run = _grown_sentence_run(candidate, sentences, minimum, allow_padding=allow_padding)
        if run and _run_span_ms(run, sentences) >= effective_min:
            # The candidate carries the span it grew into, not the seed it came from. A grown
            # span is deliberately larger than its seed, so every containment check downstream
            # — `_candidate_for_judging`, `_rejected_candidates` — would otherwise refuse the
            # thing this stage just chose. §5 wants one span per candidate; this makes the
            # grown one that span, and the verdict is then recorded against the footage that
            # was actually judged rather than against the seed.
            grown = anchors_for(tuple(sentences[index] for index in run))
            assert grown is not None, "every index in a grown run is a complete sentence"
            plans.append((replace(candidate, in_ms=grown[0], out_ms=grown[1]), run))
        if len(plans) == limit:
            break
    return tuple(plans)


def _persist_verdict(work_dir: Path, candidate_id: str, verdict: JudgeVerdict) -> None:
    """Write one billed verdict beside its keyframes, before anything decides to discard it.

    Measured on the real 75-minute run: the render was refused by §2's editorial gate and
    `work/ep10/stage4/` was left holding an empty keyframe directory and nothing else. An
    18-candidate episode kept no record of what the judge actually said, and a re-run would have
    paid for the same answer again. A verdict is evidence about the footage whether or not it
    was good enough to ship.
    """
    destination = work_dir / "stage4" / _candidate_work_component(candidate_id)
    destination.mkdir(parents=True, exist_ok=True)
    write_text_atomic(
        destination / "verdict.json",
        json.dumps(verdict.to_dict(), ensure_ascii=False, indent=2),
    )


def _automatic_sentence_selection(
    candidates: Sequence[MergedCandidate], sentences: Sequence[Sentence]
) -> tuple[int, ...]:
    """Choose complete contiguous sentence anchors wholly contained by the best survivor."""
    for candidate in sorted(candidates, key=_candidate_priority):
        run = _sentence_run_for_candidate(candidate, sentences)
        if run:
            return run
    return ()


def _partition_into_contiguous_spans(
    selection: Sequence[int],
) -> tuple[tuple[int, ...], ...]:
    """Group an ordered sequence of sentence indices into contiguous index runs."""
    if not selection:
        return ()
    sorted_sel = sorted(selection)
    spans: list[list[int]] = [[sorted_sel[0]]]
    for idx in sorted_sel[1:]:
        if idx == spans[-1][-1] + 1:
            spans[-1].append(idx)
        else:
            spans.append([idx])
    return tuple(tuple(s) for s in spans)


def _prepare_selection(
    transcript: RawTranscript,
    sentences: Sequence[Sentence],
    selection: tuple[int, ...],
    allow_assembly: bool = False,
) -> tuple[
    tuple[int, ...],
    tuple[Sentence, ...],
    tuple[int, int] | None,
    tuple[AssemblySpan, ...] | None,
]:
    if not selection:
        return (), (), None, None
    _assert_render_alignment_complete(transcript)
    out_of_range = [i for i in selection if not 0 <= i < len(sentences)]
    if out_of_range:
        raise IndexError(
            f"sentence index {out_of_range} is outside 0..{len(sentences) - 1}. The "
            f"transcript segmented into {len(sentences)} sentence(s)."
        )
    runs = _partition_into_contiguous_spans(selection)
    if not allow_assembly or len(runs) <= 1:
        assert_contiguous(selection, total=len(sentences))
        assert_time_contiguous(sentences, selection)
        ordered = tuple(sorted(selection))
        selected = tuple(sentences[i] for i in ordered)
        anchors = anchors_for(selected) if all(sentence.complete for sentence in selected) else None
        return ordered, selected, anchors, None

    for run in runs:
        assert_time_contiguous(sentences, run)
    ordered = tuple(sorted(selection))
    span_groups = [[sentences[i] for i in run] for run in runs]
    story_rels = produce_story_relations(transcript, sentences)
    ordered_span_groups, _ = order_moments_by_story_map(
        span_groups, story_rels, all_sentences=sentences
    )
    assembled = assemble_spans(ordered_span_groups)
    anchors = (0, assembled.total_duration_ms)
    return ordered, assembled.assembled_sentences, anchors, assembled.spans


def _assert_render_alignment_complete(transcript: RawTranscript) -> None:
    """Rendering requires every raw token to have the exact aligned surface it captions."""
    raw_tokens = tuple(transcript.text_ckb.split())
    aligned_tokens = tuple(word.w for word in transcript.words)
    if raw_tokens != aligned_tokens:
        raise ValueError(
            "the supplied transcript is only partially or approximately aligned: rendering "
            "would rebuild raw_ckb and captions from Word.w and omit or alter ASR text. A "
            "renderable transcript requires exact token-for-token aligned surfaces."
        )


def _raw_text_for_words(transcript: RawTranscript, words: Sequence[Word]) -> str:
    """The exact canonical substring covered by `words`, including original whitespace."""
    if not words:
        raise ValueError("cannot extract raw text for an empty word selection")
    offsets: list[tuple[int, int]] = []
    cursor = 0
    for word in transcript.words:
        start = transcript.text_ckb.find(word.w, cursor)
        if start < 0:  # guarded by _assert_render_alignment_complete; defence in depth
            raise ValueError(f"aligned surface {word.w!r} is absent from canonical raw text")
        end = start + len(word.w)
        offsets.append((start, end))
        cursor = end

    matched_indices: list[int] = []
    trans_words = transcript.words
    search_idx = 0
    for w in words:
        found_idx = None
        for i in range(search_idx, len(trans_words)):
            tw = trans_words[i]
            if tw is w or (tw.w == w.w and tw.start_ms == w.start_ms and tw.end_ms == w.end_ms):
                found_idx = i
                break
        if found_idx is None:
            for i in range(search_idx, len(trans_words)):
                if trans_words[i].w == w.w:
                    found_idx = i
                    break
        if found_idx is None:
            for i in range(len(trans_words)):
                if trans_words[i].w == w.w:
                    found_idx = i
                    break
        if found_idx is None:
            raise ValueError(f"word {w.w!r} cannot be matched to canonical transcript")
        matched_indices.append(found_idx)
        search_idx = found_idx + 1

    runs: list[list[int]] = [[matched_indices[0]]]
    for idx in matched_indices[1:]:
        if idx == runs[-1][-1] + 1:
            runs[-1].append(idx)
        else:
            runs.append([idx])

    run_texts = [transcript.text_ckb[offsets[run[0]][0] : offsets[run[-1]][1]] for run in runs]
    return " ".join(run_texts)


def _candidate_slice_text(transcript: NormalizedTranscript, in_ms: int, out_ms: int) -> str:
    """Normalized aligned words inside a candidate, never the whole episode."""
    words = [w.w for w in transcript.words if w.start_ms < out_ms and w.end_ms > in_ms]
    return normalize_sorani(" ".join(words))


DEFAULT_NONVERBAL_VISUAL_QUERY: Final[str] = "پێکەنین، کاردانەوە، سەرسوڕمان، جووڵە"


def _visual_retrieval_query(
    transcript: NormalizedTranscript,
    verbal: Sequence[Candidate],
    explicit: str | None,
    *,
    nonverbal: bool = False,
) -> tuple[str, str] | None:
    """Return one bounded, provenance-bearing Path B query or refuse to invent one.

    An explicit operator query is authority to use exactly that normalized text. When
    `nonverbal` is requested, Path B runs as independent visual discovery against
    `DEFAULT_NONVERBAL_VISUAL_QUERY` to retrieve non-verbal beats without coupling to Path A
    (T4.2, D-271). Otherwise the top Path A survivor scopes retrieval to the words aligned inside
    its own time span. The whole transcript is intentionally not a fallback: on the measured
    38-minute episode its 35,185 characters made the reranker request 40.89 GiB on a 23.99 GiB
    GPU before Stage 3 could run (D-154).
    """
    if explicit is not None:
        query = normalize_sorani(explicit)
        if not query.strip():
            raise ValueError("visual query must contain non-whitespace Sorani retrieval text")
        if query == "nonverbal" or query == normalize_sorani("nonverbal"):
            return DEFAULT_NONVERBAL_VISUAL_QUERY, "default:nonverbal"
        return query, "explicit"

    if nonverbal:
        return DEFAULT_NONVERBAL_VISUAL_QUERY, "default:nonverbal"

    best = min(verbal, key=lambda item: (item.rank, item.candidate_id), default=None)
    if best is None:
        return None
    query = _candidate_slice_text(transcript, best.in_ms, best.out_ms)
    if not query.strip():
        return None
    return query, f"path_a:{best.candidate_id}"


def _candidate_work_component(candidate_id: str) -> str:
    """Stage 4 directory name derived from one safe candidate-id component.

    Scene-window IDs use colons as logical separators. They are valid candidate IDs but not
    portable filename characters, so only those separators are translated; every path-forming
    character and parent reference remains visible to the shared strict validator and is
    refused before keyframe extraction can touch the filesystem.
    """
    if not isinstance(candidate_id, str):
        raise ValueError(f"candidate_id must be a string, got {type(candidate_id).__name__}")
    component = candidate_id.replace(":", "_")
    try:
        return validate_media_id(component)
    except ValueError as exc:
        raise ValueError(
            f"candidate_id {candidate_id!r} is not a safe Stage 4 work component: {exc}"
        ) from exc


def _assert_verdict_matches_request(verdict: JudgeVerdict, request: JudgeRequest) -> None:
    """Refuse a judge adapter that returns a verdict for different footage."""
    if verdict.candidate_id != request.candidate_id:
        raise ValueError(
            f"judge returned candidate {verdict.candidate_id!r} for request "
            f"{request.candidate_id!r}; the verdict belongs to different footage"
        )
    if (verdict.clip_in_ms, verdict.clip_out_ms) != (
        request.clip_in_ms,
        request.clip_out_ms,
    ):
        raise ValueError(
            f"judge returned span {verdict.clip_in_ms}..{verdict.clip_out_ms} ms for request "
            f"{request.clip_in_ms}..{request.clip_out_ms} ms"
        )


def _vad_onset_for_anchor(
    ingested: IngestResult, anchor_in_ms: int, anchor_out_ms: int
) -> int | None:
    """The onset of speech containing the first anchor, never the episode's first speech."""
    containing = [
        segment for segment in ingested.speech if segment.start_ms <= anchor_in_ms < segment.end_ms
    ]
    if containing:
        return max(containing, key=lambda segment: segment.start_ms).start_ms
    overlapping = [
        segment
        for segment in ingested.speech
        if segment.start_ms < anchor_out_ms and segment.end_ms > anchor_in_ms
    ]
    return min(overlapping, key=lambda segment: segment.start_ms).start_ms if overlapping else None


def _steady_camera(
    points: tuple[FocusPoint, ...],
    source: Path,
    ffmpeg: Path | None,
    source_dimensions: tuple[int, int] | None = None,
    shot_cuts_ms: Sequence[int] = (),
) -> tuple[FocusPoint, ...]:
    """Hold the camera still between real moves, at a dead zone sized to the visible crop.

    A tracker's own output is a per-sample position, and feeding it straight to the crop moved
    the frame every half second for the whole clip. The dead zone is a tenth of the crop width
    — wide enough that a speaker shifting in their chair does not move the camera, narrow
    enough that standing up does.
    """
    width, height = (
        source_dimensions if source_dimensions is not None else proxy_dimensions(source, ffmpeg)
    )
    crop_w, _ = vertical_crop_size(width, height)
    return stabilize(
        points,
        dead_zone_px=max(1, crop_w // 10),
        shot_cuts_ms=shot_cuts_ms,
        max_pan_px=max(1, int(crop_w * 0.6)),
        cut_on_max_pan=True,
        edge_guard_px=max(1, int(round(crop_w * 0.14))),
    )


@dataclass(frozen=True)
class _CameraResolution:
    mode: Reframe = Reframe.STATIC_CENTRE
    focus_points: tuple[FocusPoint, ...] = ()
    split_crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None = None
    source_dimensions: tuple[int, int] | None = None
    face_center_y: int | None = None
    face_height: int | None = None
    speaker_turns: tuple[Segment, ...] = ()
    per_shot_boxes: tuple[tuple[int, int, int | None, int | None], ...] = ()
    intra_shot_switches_ms: tuple[int, ...] = ()


def _accepts_shot_cuts(method: Callable[..., object]) -> bool:
    parameters = signature(method).parameters
    parameter = parameters.get("shot_cuts_ms")
    return (parameter is not None and parameter.kind is not Parameter.POSITIONAL_ONLY) or any(
        p.kind is Parameter.VAR_KEYWORD for p in parameters.values()
    )


def _resolve_camera(
    source: Path,
    ingested: IngestResult,
    boundary: Boundary,
    *,
    speaker_tracker: SpeakerSubjectTracker | None,
    subject_tracker: SubjectTracker | None,
    two_person_split: str,
    profile: str,
    ffmpeg: Path | None,
    non_face_layout: str = "fail",
) -> _CameraResolution | StageSkipped:
    if non_face_layout not in ("fail", "blurred_fill"):
        raise ValueError(
            f"invalid non_face_layout {non_face_layout!r}; expected 'fail' or 'blurred_fill'"
        )
    turns = tuple(
        turn
        for turn in ingested.diarization or ()
        if turn.start_ms < boundary.final_out_ms and turn.end_ms > boundary.final_in_ms
    )
    if two_person_split == "always" and speaker_tracker is None:
        return StageSkipped(
            stage="render",
            reason="requested two-person split needs measured speaker/face association",
            blocked_by=("measured speaker/face association",),
        )
    if speaker_tracker is not None:
        if ingested.diarization is None:
            return StageSkipped(
                stage="render",
                reason=(
                    "requested speaker/face association needs measured diarization for "
                    "the final clip; no validated Stage 0 turns are available"
                ),
                blocked_by=("Stage 0 measured diarization",),
            )
        if not turns:
            return StageSkipped(
                stage="render",
                reason=(
                    "requested speaker/face association has no measured diarization turn "
                    f"overlapping the final clip {boundary.final_in_ms}.."
                    f"{boundary.final_out_ms} ms"
                ),
                blocked_by=("overlapping measured diarization",),
            )
        _assert_source_unchanged(source, ingested.source_sha256, "speaker/face association")
        try:
            # Select the compatible signature before invoking: an internal TypeError is a
            # failed association, not permission to run the provider a second time.
            points: tuple[SpeakerFocusPoint, ...]
            if _accepts_shot_cuts(speaker_tracker.track_speakers):
                points = cast(Any, speaker_tracker).track_speakers(
                    source,
                    boundary.final_in_ms,
                    boundary.final_out_ms,
                    turns,
                    shot_cuts_ms=ingested.shot_cuts_ms,
                )
            else:
                points = speaker_tracker.track_speakers(
                    source, boundary.final_in_ms, boundary.final_out_ms, turns
                )
            validate_speaker_focus_points(
                points, turns, boundary.final_in_ms, boundary.final_out_ms
            )
            usable_points = tuple(
                point
                for point in points
                if point.state == "speaker"
                and point.is_speaking
                and point.confidence >= DEFAULT_MIN_CONFIDENCE
            )
            dimensions: tuple[int, int] | None = None
            focus: tuple[FocusPoint, ...] = ()
            if usable_points:
                dimensions = proxy_dimensions(source, ffmpeg)
                crop_w, _ = vertical_crop_size(*dimensions)
                focus = layout_policy(
                    points,
                    turns,
                    boundary.final_in_ms,
                    boundary.final_out_ms,
                    dead_zone_px=max(1, crop_w // 10),
                    shot_cuts_ms=ingested.shot_cuts_ms,
                    max_pan_px=max(1, int(crop_w * 0.6)),
                    cut_on_max_pan=True,
                    edge_guard_px=max(1, int(round(crop_w * 0.14))),
                )
        except Exception as exc:
            return _operational_failure("render", "speaker/face association", exc)
        finally:
            _assert_source_unchanged(
                source, ingested.source_sha256, "speaker/face association completion"
            )
        if not focus and (profile in ("production", "deliverable") or two_person_split == "always"):
            return _operational_failure(
                "render",
                "speaker/face association",
                RuntimeError("requested association returned no usable speaker evidence"),
            )
        if focus:
            assert dimensions is not None
            centers: dict[str, list[int]] = {}
            for point in usable_points:
                centers.setdefault(point.speaker, []).append(point.center_x)
            if two_person_split == "always" and len(centers) < 2:
                raise ValueError(
                    "two-person split screen was requested with --two-person-split=always, "
                    f"but only {len(centers)} distinct speaker(s) were tracked"
                )
            if two_person_split == "always" and len(centers) > 2:
                return _operational_failure(
                    "render",
                    "speaker/face association",
                    RuntimeError(
                        "two-person split requires exactly two tracked speakers; "
                        f"found {len(centers)}"
                    ),
                )
            rapid = len(centers) >= 2 and detect_rapid_speaker_exchange(
                turns, boundary.final_in_ms, boundary.final_out_ms
            )
            split = len(centers) == 2 and (
                two_person_split == "always" or (two_person_split == "auto" and rapid)
            )
            if split:
                keys = sorted(centers)
                c1 = sorted(centers[keys[0]])[len(centers[keys[0]]) // 2]
                c2 = sorted(centers[keys[1]])[len(centers[keys[1]]) // 2]
                return _CameraResolution(
                    mode=Reframe.TWO_PERSON_SPLIT,
                    split_crops=compute_two_person_split_crops(
                        *dimensions, min(c1, c2), max(c1, c2)
                    ),
                    source_dimensions=dimensions,
                    speaker_turns=turns,
                )
            return _CameraResolution(
                mode=Reframe.SPEAKER_TRACKED,
                focus_points=focus,
                source_dimensions=dimensions,
                speaker_turns=turns,
            )
    if subject_tracker is not None:
        _assert_source_unchanged(source, ingested.source_sha256, "subject tracking")
        try:
            if _accepts_shot_cuts(subject_tracker.track):
                raw_focus = subject_tracker.track(
                    source,
                    boundary.final_in_ms,
                    boundary.final_out_ms,
                    shot_cuts_ms=ingested.shot_cuts_ms,
                )
            else:
                raw_focus = subject_tracker.track(
                    source, boundary.final_in_ms, boundary.final_out_ms
                )
            if raw_focus:
                intra_switches = tuple(
                    getattr(subject_tracker, "last_intra_shot_switches_ms", ()) or ()
                )
                merged_shot_cuts = (
                    tuple(sorted({*ingested.shot_cuts_ms, *intra_switches}))
                    if intra_switches
                    else ingested.shot_cuts_ms
                )
                face_center_y, face_height = median_face_box(raw_focus)
                per_shot = per_shot_face_boxes(
                    raw_focus,
                    shot_cuts_ms=merged_shot_cuts,
                    clip_in_ms=boundary.final_in_ms,
                    clip_out_ms=boundary.final_out_ms,
                )
                dimensions = proxy_dimensions(source, ffmpeg)
                return _CameraResolution(
                    mode=Reframe.FACE_TRACKED,
                    focus_points=_steady_camera(
                        raw_focus,
                        source,
                        ffmpeg,
                        dimensions,
                        shot_cuts_ms=merged_shot_cuts,
                    ),
                    source_dimensions=dimensions,
                    face_center_y=face_center_y,
                    face_height=face_height,
                    per_shot_boxes=per_shot,
                    speaker_turns=turns,
                    intra_shot_switches_ms=intra_switches,
                )
            if non_face_layout == "blurred_fill":
                dimensions = proxy_dimensions(source, ffmpeg)
                return _CameraResolution(
                    mode=Reframe.BLURRED_FILL,
                    focus_points=(),
                    source_dimensions=dimensions,
                    speaker_turns=turns,
                )
            if profile in ("production", "deliverable"):
                raise RuntimeError(
                    f"zero faces detected in {ingested.source} for production profile"
                )
        except Exception as exc:
            return _operational_failure("render", "requested subject tracking", exc)
        finally:
            _assert_source_unchanged(source, ingested.source_sha256, "subject tracking completion")
    return _CameraResolution(speaker_turns=turns)


def _resolve_caption_avoidance_intervals(
    source: Path,
    clip: Clip,
    render_selected: Sequence[Sentence],
    *,
    silence_plan: SilencePlan | None,
    source_dimensions: tuple[int, int],
    focus_points: Sequence[FocusPoint],
    per_shot_boxes: Sequence[tuple[int, int, int | None, int | None]],
    face_center_y: int | None,
    face_height: int | None,
    max_words_per_event: int | None,
    ffmpeg: Path | None,
) -> tuple[tuple[int, int, int, int], ...]:
    """Detect protected visual zones and plan non-bottom caption avoidance intervals."""
    protected = detect_protected_visual_regions(
        source,
        clip.in_ms,
        clip.out_ms,
        source_dimensions=source_dimensions,
        focus_points=focus_points,
        per_shot_boxes=per_shot_boxes,
        face_center_y=face_center_y,
        face_height=face_height,
    )
    if silence_plan is not None and silence_plan.total_removed_ms > 0:
        remapped = []
        for reg in protected:
            s_ms = (
                remap_timestamp(reg.start_ms - clip.in_ms, silence_plan) + clip.in_ms
                if reg.start_ms is not None
                else None
            )
            e_ms = (
                remap_timestamp(reg.end_ms - clip.in_ms, silence_plan) + clip.in_ms
                if reg.end_ms is not None
                else None
            )
            if s_ms is not None and e_ms is not None and e_ms <= s_ms:
                e_ms = s_ms + 100
            remapped.append(replace(reg, start_ms=s_ms, end_ms=e_ms))
        protected = tuple(remapped)

    words_all = tuple(w for s in render_selected for w in s.words)
    if not words_all:
        return ()
    layout_plan = plan_caption_layout(
        words_all,
        protected,
        clip_in_ms=clip.in_ms,
        clip_out_ms=clip.out_ms,
        max_chars_per_line=POPUP_MAX_CHARS,
        max_line_width_px=POPUP_MAX_WIDTH_PX,
        max_words_per_event=max_words_per_event,
    )
    layout_avoidance = caption_layout_to_avoidance_intervals(layout_plan)
    src_w, src_h = source_dimensions
    face_box_intervals: list[tuple[int, int, int, int]] = []
    if src_w > 0 and src_h > 0:
        base_crop_w, base_crop_h = vertical_crop_size(src_w, src_h)
        raw_face_boxes: list[tuple[int, int, int, int]] = []
        if per_shot_boxes:
            for s_ms, e_ms, fcy, fh in per_shot_boxes:
                if fcy is not None and fh is not None and fh > 0 and e_ms > s_ms:
                    raw_face_boxes.append((int(s_ms), int(e_ms), int(fcy), int(fh)))
        elif face_center_y is not None and face_height is not None and face_height > 0:
            raw_face_boxes.append((clip.in_ms, clip.out_ms, int(face_center_y), int(face_height)))

        has_trim = silence_plan is not None and silence_plan.total_removed_ms > 0
        for s_ms, e_ms, fcy, fh in raw_face_boxes:
            _, framed_h, crop_y = vertical_framing(src_h, base_crop_w, base_crop_h, fcy, fh)
            if framed_h <= 0:
                continue
            face_top_src = fcy - fh / 2.0
            face_bot_src = fcy + fh / 2.0
            f_top_px = max(
                0,
                min(VERTICAL_HEIGHT, round(((face_top_src - crop_y) / framed_h) * VERTICAL_HEIGHT)),
            )
            f_bot_px = max(
                f_top_px + 1,
                min(VERTICAL_HEIGHT, round(((face_bot_src - crop_y) / framed_h) * VERTICAL_HEIGHT)),
            )
            if has_trim and silence_plan is not None:
                rem_s = remap_timestamp(s_ms, silence_plan) + clip.in_ms
                rem_e = remap_timestamp(e_ms, silence_plan) + clip.in_ms
                if rem_e <= rem_s:
                    rem_e = rem_s + 100
                s_ms, e_ms = rem_s, rem_e
            face_box_intervals.append((s_ms, e_ms, f_top_px, f_bot_px))

    return (*layout_avoidance, *face_box_intervals)


_EXCITED_SCORE_THRESHOLD: Final[float] = 0.65


def _compute_sentence_audio_metrics(
    ingested: IngestResult,
    sentences: Sequence[Sentence],
) -> tuple[SentenceAudioMetrics, ...] | None:
    """Compute Stage 3 CPU acoustic metrics over the Stage 0 WAV when available."""
    audio_path = Path(ingested.audio_path) if ingested.audio_path else None
    if (
        sentences
        and audio_path is not None
        and audio_path.suffix.lower() == ".wav"
        and audio_path.is_file()
    ):
        try:
            return analyze_sentence_audio(audio_path, sentences)
        except (wave.Error, EOFError, ValueError):
            # Synthetic tests may stub Stage 0's audio.wav with non-WAV or zero-frame bytes.
            return None
    return None


def _sentence_excitement_intervals(
    sentences: Sequence[Sentence],
    audio_metrics: Sequence[SentenceAudioMetrics] | None,
    *,
    clip_in_ms: int,
    clip_out_ms: int,
    silence_plan: SilencePlan | None = None,
    selected_sentences: Sequence[Sentence] | None = None,
) -> tuple[tuple[int, int, SentenceAudioMetrics], ...]:
    """Return clip-relative `(start_ms, end_ms, metrics)` for sentences overlapping the clip."""
    if not audio_metrics:
        return ()
    has_trim = silence_plan is not None and silence_plan.total_removed_ms > 0
    result: list[tuple[int, int, SentenceAudioMetrics]] = []
    for metric in audio_metrics:
        idx = metric.sentence_index
        if not (0 <= idx < len(sentences)):
            continue
        sent = sentences[idx]
        if sent.end_ms <= clip_in_ms or sent.start_ms >= clip_out_ms:
            continue
        if selected_sentences is not None and not any(
            sent.start_ms < sel.end_ms and sent.end_ms > sel.start_ms for sel in selected_sentences
        ):
            continue
        if has_trim and silence_plan is not None:
            s_rel = remap_timestamp(max(sent.start_ms, clip_in_ms), silence_plan)
            e_rel = remap_timestamp(min(sent.end_ms, clip_out_ms), silence_plan)
        else:
            s_rel = max(0, sent.start_ms - clip_in_ms)
            e_rel = min(clip_out_ms - clip_in_ms, sent.end_ms - clip_in_ms)
        if e_rel > s_rel:
            result.append((s_rel, e_rel, metric))
    return tuple(result)


def _trim_trailing_flash_cut(
    boundary: Boundary,
    shot_cuts_ms: Sequence[int],
    *,
    min_tail_pad_ms: int = 30,
    frame_guard_ms: int = 40,
    max_flash_ms: int = 350,
) -> Boundary:
    """Trim a trailing 1-9 frame camera-cut flash that lands in the post-speech tail (D-364).

    When the final word ends at ``anchor_out_ms`` and a new camera shot cuts in during the
    post-speech tail ``(anchor_out_ms + min_tail_pad_ms, final_out_ms]`` within
    ``max_flash_ms`` of ``final_out_ms`` (whether extended by ``tail``, ``natural_silence``,
    or ``shot_cut``), snapping ``final_out_ms`` one frame (``frame_guard_ms``) before that
    cut prevents flashing the incoming camera angle as the reel stops while preserving
    ``anchor_out_ms + min_tail_pad_ms`` E3 padding.
    """
    trailing_cuts = sorted(
        cut
        for cut in shot_cuts_ms
        if boundary.anchor_out_ms + min_tail_pad_ms < cut <= boundary.final_out_ms
        and boundary.final_out_ms - cut <= max_flash_ms
    )
    if not trailing_cuts:
        return boundary
    snapped_out = max(boundary.anchor_out_ms + min_tail_pad_ms, trailing_cuts[0] - frame_guard_ms)
    if snapped_out >= boundary.final_out_ms:
        return boundary
    trimmed = replace(boundary, final_out_ms=snapped_out)
    assert_boundary_invariant(trimmed)
    return trimmed


def _build_clip_punch_ins(
    pts: Sequence[int],
    dur_ms: int,
    cuts: Sequence[int],
    *,
    config: EffectiveConfiguration,
    eased_push: bool,
    profile: str,
    sentences: Sequence[Sentence],
    audio_metrics: Sequence[SentenceAudioMetrics] | None,
    clip_in_ms: int,
    clip_out_ms: int,
    payoff_at_ms: int | None,
    silence_plan: SilencePlan | None = None,
) -> tuple[tuple[int, float], ...]:
    """Build punch-in / content-aware eased push keyframes for one clip timeline (D-363)."""
    if config.punch_in_cadence_ms == 0:
        return ()
    if eased_push or profile == "deliverable" or config.eased_push:
        spans = shot_spans(
            pts,
            dur_ms,
            source_cuts_ms=cuts,
            min_shot_ms=config.punch_in_cadence_ms,
        )
        sent_intervals = _sentence_excitement_intervals(
            sentences,
            audio_metrics,
            clip_in_ms=clip_in_ms,
            clip_out_ms=clip_out_ms,
            silence_plan=silence_plan,
        )
        if sent_intervals:
            excitement_by_span = tuple(
                max(
                    (
                        metric.excitement_score
                        for s_rel, e_rel, metric in sent_intervals
                        if s_rel < span_end and e_rel > span_start
                    ),
                    default=0.5,
                )
                for span_start, span_end in spans
            )
            has_trim = silence_plan is not None and silence_plan.total_removed_ms > 0
            if payoff_at_ms is None:
                clip_rel_payoff_ms: int | None = None
            elif has_trim and silence_plan is not None:
                clip_rel_payoff_ms = remap_timestamp(payoff_at_ms, silence_plan)
            else:
                clip_rel_payoff_ms = max(0, min(dur_ms, payoff_at_ms - clip_in_ms))
            schedule = content_aware_push_schedule(
                spans,
                excitement_by_span=excitement_by_span,
                payoff_at_ms=clip_rel_payoff_ms,
                step_ms=40,
                min_push_span_ms=15_000,
            )
            return () if all(abs(factor - 1.0) <= 1e-6 for _, factor in schedule) else schedule
        return eased_push_schedule(spans, step_ms=40)
    return punch_in_schedule(
        pts,
        dur_ms,
        avoid_ms=cuts,
        min_shot_ms=config.punch_in_cadence_ms,
    )


def _resolve_cinema_motion(
    *,
    eased_push: bool,
    profile: str,
    config: EffectiveConfiguration,
    reframe_mode: Reframe,
    render_duration_ms: int,
    source_cuts: Sequence[int],
    silence_plan: SilencePlan | None,
    excited_intervals_ms: Sequence[tuple[int, int]],
    clip_in_ms: int,
    payoff_at_ms: int | None,
    fps: float,
    face_center_y: int | None = None,
    source_height: int = 0,
    extra_jump_cuts_ms: Sequence[int] = (),
) -> CinemaMotionPlan | None:
    """Resolve V5–V7 sub-pixel zoompan motion + studio grade when eased push is active (D-370)."""
    if not (eased_push or profile == "deliverable" or config.eased_push):
        return None
    if config.punch_in_cadence_ms == 0 or render_duration_ms < 3_000:
        return None
    if reframe_mode in (Reframe.STATIC_CENTRE, Reframe.BLURRED_FILL, Reframe.TWO_PERSON_SPLIT):
        return None
    silence_jumps = (
        silence_plan.cut_points_ms
        if (silence_plan is not None and silence_plan.total_removed_ms > 0)
        else ()
    )
    jump_cuts = tuple(sorted({*silence_jumps, *(int(t) for t in extra_jump_cuts_ms if t > 0)}))
    rel_excited = tuple(
        (max(0, s - clip_in_ms), min(render_duration_ms, e - clip_in_ms))
        for s, e in excited_intervals_ms
        if e > clip_in_ms and s < clip_in_ms + render_duration_ms
    )
    if payoff_at_ms is None:
        rel_payoff: int | None = None
    elif silence_plan is not None and silence_plan.total_removed_ms > 0:
        rel_payoff = remap_timestamp(payoff_at_ms, silence_plan)
    else:
        rel_payoff = max(0, min(render_duration_ms, payoff_at_ms - clip_in_ms))
    # D-374: `crop_filter` already positions faces onto the upper-third eye line (~0.33) in the
    # 1080x1920 vertical canvas; locking `anchor_y=0.33` preserves full face framing even when
    # raw source `face_center_y` sits lower in wide/cooking shots.
    _ = (face_center_y, source_height)
    return build_cinema_motion_filter(
        render_duration_ms,
        shot_cuts_ms=source_cuts,
        jump_cuts_ms=jump_cuts,
        excitement_intervals_ms=rel_excited,
        payoff_at_ms=rel_payoff,
        fps=fps,
        anchor_y=0.33,
        cinema_grade=True,
    )


_WORD_PEAK_MIN_WORDS: Final[int] = 12


def _excited_caption_intervals_ms(
    sentences: Sequence[Sentence],
    audio_metrics: Sequence[SentenceAudioMetrics] | None,
    *,
    clip_in_ms: int,
    clip_out_ms: int,
    silence_plan: SilencePlan | None = None,
    selected_sentences: Sequence[Sentence] | None = None,
    audio_path: Path | None = None,
    payoff_at_ms: int | None = None,
) -> tuple[tuple[int, int], ...]:
    """Return `build_ass`-timeline intervals for vocal-peak & payoff bursts (D-363 / D-365).

    On real clips (`>= 12` words with a readable Stage 0 WAV), computes sub-phrase word-level
    acoustic peaks + payoff spotlight so ~20-30% of genuine vocal punches accent in electric
    lime while ~70-80% normal speech sweeps in crisp gold. Falls back cleanly to sentence-level
    `audio_metrics` for short synthetic clips or when WAV audio is unavailable.
    """
    has_trim = silence_plan is not None and silence_plan.total_removed_ms > 0
    if (
        audio_path is not None
        and audio_path.suffix.lower() == ".wav"
        and audio_path.is_file()
        and selected_sentences
    ):
        clip_words = tuple(w for s in selected_sentences for w in s.words)
        if len(clip_words) >= _WORD_PEAK_MIN_WORDS:
            try:
                peak_spans = analyze_word_energy_peaks(
                    audio_path,
                    clip_words,
                    payoff_at_ms=payoff_at_ms,
                )
            except (wave.Error, EOFError, ValueError, OSError):
                peak_spans = ()
            if peak_spans:
                mapped: list[tuple[int, int]] = []
                for s_ms, e_ms in peak_spans:
                    if has_trim and silence_plan is not None:
                        s_rel = remap_timestamp(max(s_ms, clip_in_ms), silence_plan)
                        e_rel = remap_timestamp(min(e_ms, clip_out_ms), silence_plan)
                    else:
                        s_rel = max(0, s_ms - clip_in_ms)
                        e_rel = min(clip_out_ms - clip_in_ms, e_ms - clip_in_ms)
                    if e_rel > s_rel:
                        mapped.append((s_rel + clip_in_ms, e_rel + clip_in_ms))
                if mapped:
                    return tuple(mapped)

    sent_intervals = _sentence_excitement_intervals(
        sentences,
        audio_metrics,
        clip_in_ms=clip_in_ms,
        clip_out_ms=clip_out_ms,
        silence_plan=silence_plan,
        selected_sentences=selected_sentences,
    )
    return tuple(
        (s_rel + clip_in_ms, e_rel + clip_in_ms)
        for s_rel, e_rel, metric in sent_intervals
        if metric.excitement_score >= _EXCITED_SCORE_THRESHOLD or "burst" in metric.tags
    )


def _resolve_polish_client(judge: object) -> StructuredJsonClient | None:
    """Return the LLM client for `--polish-captions` (D-381).

    Uses the active `StructuredJsonClient` judge when present, else constructs a fail-loud
    `LocalLlmJsonClient` when `HAWEDIT_LOCAL_LLM_URL` is configured, else `None` (so
    deterministic Sorani ASR orthography repair always runs cleanly without network I/O).
    """
    if isinstance(judge, StructuredJsonClient):
        return judge
    local_url = os.environ.get("HAWEDIT_LOCAL_LLM_URL", "").strip()
    if local_url:
        return LocalLlmJsonClient(base_url=local_url)
    return None


def _tighten_clip_word_onsets(
    selected: tuple[Sentence, ...],
    clip: Clip,
    audio_path: Path | None,
    *,
    max_outer_in_pad_ms: int = 200,
    max_outer_out_pad_ms: int = 200,
) -> tuple[tuple[Sentence, ...], Clip, tuple[Word, ...]]:
    """Run D-377 audio-VAD sub-word onset tightening on clip words before silence trimming."""
    orig_words = tuple(word for sentence in selected for word in sentence.words)
    if (
        not orig_words
        or audio_path is None
        or audio_path.suffix.lower() != ".wav"
        or not audio_path.is_file()
    ):
        return selected, clip, orig_words

    tightened = list(tighten_ctc_word_onsets(orig_words, audio_path))
    if tightened[0].start_ms - clip.in_ms > max_outer_in_pad_ms:
        tightened[0] = Word(
            w=tightened[0].w,
            start_ms=orig_words[0].start_ms,
            end_ms=tightened[0].end_ms,
            conf=tightened[0].conf,
        )
    if clip.out_ms - tightened[-1].end_ms > max_outer_out_pad_ms:
        tightened[-1] = Word(
            w=tightened[-1].w,
            start_ms=tightened[-1].start_ms,
            end_ms=orig_words[-1].end_ms,
            conf=tightened[-1].conf,
        )
    tightened_tuple = tuple(tightened)
    rebuilt_sentences: list[Sentence] = []
    cursor = 0
    for sentence in selected:
        count = len(sentence.words)
        rebuilt_sentences.append(
            Sentence(words=tightened_tuple[cursor : cursor + count], complete=sentence.complete)
        )
        cursor += count
    vad_selected = tuple(rebuilt_sentences)
    vad_clip = replace(
        clip,
        transcript=replace(clip.transcript, words=tightened_tuple),
    )
    return vad_selected, vad_clip, tightened_tuple


@dataclass(frozen=True, slots=True)
class _PreparedStoryAssembly:
    """Resolved V7 cold-open / condensed story assembly with exact output-timeline remapping."""

    final_spans: tuple[AssemblySpan, ...]
    critic_spans: tuple[AssemblySpan, ...]
    remapped_sentences: tuple[Sentence, ...]
    total_output_ms: int
    remapped_focus_points: tuple[FocusPoint, ...]
    remapped_per_shot_boxes: tuple[tuple[int, int, int | None, int | None], ...]
    source_cuts_rel_ms: tuple[int, ...]
    jump_cuts_rel_ms: tuple[int, ...]
    remapped_excited_ms: tuple[tuple[int, int], ...]
    remapped_payoff_ms: int | None
    body_retained_intervals_ms: tuple[tuple[int, int], ...]
    body_filler_edges_ms: tuple[int, ...]
    body_words: tuple[Word, ...]
    dropped_words: tuple[Word, ...]


def _remap_focus_points_to_spans(
    focus_points: Sequence[FocusPoint],
    spans: Sequence[AssemblySpan],
) -> tuple[FocusPoint, ...]:
    """Map source-timeline FocusPoints onto the concatenated output timeline [0..total_ms].

    Inserts a 1 ms hold-and-step pair `(offset_ms - 1, prev_x) -> (offset_ms, next_x)` at every
    span boundary so `crop_filter._interpolated()` snaps instantaneously on the splice cut
    instead of linearly panning off the speaker's face across the preceding span.
    """
    if not focus_points:
        return ()
    ordered = sorted(focus_points, key=lambda p: p.at_ms)
    remapped: list[FocusPoint] = []
    offset_ms = 0
    for sp_idx, sp in enumerate(spans):
        inside = [p for p in ordered if sp.source_in_ms <= p.at_ms <= sp.source_out_ms]
        preceding = [p for p in ordered if p.at_ms <= sp.source_in_ms]
        start_pt = (
            inside[0]
            if (inside and inside[0].at_ms == sp.source_in_ms)
            else (preceding[-1] if preceding else ordered[0])
        )
        if sp_idx > 0 and remapped:
            hold_ms = max(remapped[-1].at_ms, offset_ms - 1)
            if hold_ms > remapped[-1].at_ms:
                remapped.append(replace(remapped[-1], at_ms=hold_ms))
        if not remapped or remapped[-1].at_ms < offset_ms:
            remapped.append(replace(start_pt, at_ms=offset_ms))
        else:
            remapped.append(replace(start_pt, at_ms=remapped[-1].at_ms + 1))
        for p in inside:
            if p.at_ms == sp.source_in_ms:
                continue
            mapped_at = offset_ms + (p.at_ms - sp.source_in_ms)
            if mapped_at >= offset_ms + sp.duration_ms:
                continue
            if remapped and remapped[-1].at_ms >= mapped_at:
                remapped[-1] = replace(p, at_ms=remapped[-1].at_ms)
            else:
                remapped.append(replace(p, at_ms=mapped_at))
        offset_ms += sp.duration_ms
    return tuple(remapped)


def _remap_per_shot_boxes_to_spans(
    per_shot_boxes: Sequence[tuple[int, int, int | None, int | None]],
    spans: Sequence[AssemblySpan],
) -> tuple[tuple[int, int, int | None, int | None], ...]:
    """Map source-timeline per-shot face boxes onto the concatenated output timeline."""
    if not per_shot_boxes:
        return ()
    ordered = sorted(per_shot_boxes, key=lambda b: b[0])
    remapped: list[tuple[int, int, int | None, int | None]] = []
    offset_ms = 0
    for sp in spans:
        s_in, s_out = sp.source_in_ms, sp.source_out_ms
        for b_start, b_end, fy, fh in ordered:
            ov_start = max(b_start, s_in)
            ov_end = min(b_end, s_out)
            if ov_end > ov_start:
                remapped.append(
                    (offset_ms + (ov_start - s_in), offset_ms + (ov_end - s_in), fy, fh)
                )
        offset_ms += sp.duration_ms
    return tuple(remapped)


def _prepare_viral_story_assembly(
    *,
    selected: tuple[Sentence, ...],
    clip: Clip,
    all_shot_cuts_ms: Sequence[int],
    focus_points: Sequence[FocusPoint],
    per_shot_boxes: Sequence[tuple[int, int, int | None, int | None]],
    raw_excited_intervals_ms: Sequence[tuple[int, int]],
    payoff_at_ms: int | None,
    condense: bool,
    cold_open: bool,
    silence_threshold_ms: int,
    silence_target_gap_ms: int,
    excise_fillers: bool,
    filler_tokens: Collection[str] | None,
) -> _PreparedStoryAssembly | None:
    """Plan D-378 viral story cut (condensation + cold-open) with interior silence tightening."""
    if not (condense or cold_open) or not selected:
        return None
    story_plan = plan_viral_story_cut(
        selected,
        clip_in_ms=clip.in_ms,
        clip_out_ms=clip.out_ms,
        payoff_at_ms=payoff_at_ms,
        excited_intervals_ms=raw_excited_intervals_ms,
        enable_cold_open=cold_open,
        enable_condense=condense,
    )
    if story_plan.is_noop:
        return None

    use_silence = silence_threshold_ms > 0 or excise_fillers or filler_tokens is not None
    effective_threshold = (
        silence_threshold_ms if silence_threshold_ms > 0 else DEFAULT_SILENCE_THRESHOLD_MS
    )
    resolved_fillers: frozenset[str] | None = (
        KURDISH_FILLER_TOKENS if (excise_fillers or filler_tokens is not None) else None
    )
    if filler_tokens is not None:
        resolved_fillers = frozenset(filler_tokens)

    final_spans: list[AssemblySpan] = []
    remapped_sentences: list[Sentence] = []
    body_retained_intervals: list[tuple[int, int]] = []
    body_filler_edges: list[int] = []
    body_words: list[Word] = []
    jump_cuts_rel: list[int] = []
    span_out_offsets: list[int] = []
    offset_ms = 0

    for sp in story_plan.spans:
        if sp.role == "body" and use_silence:
            sp_words = tuple(w for s in sp.sentences for w in s.words)
            sp_plan = plan_silence_tightening(
                sp_words,
                clip_in_ms=sp.source_in_ms,
                clip_out_ms=sp.source_out_ms,
                threshold_ms=effective_threshold,
                target_gap_ms=silence_target_gap_ms,
                filler_tokens=resolved_fillers,
                preserve_emphatic_repeats=True,
            )
            if sp_plan.total_removed_ms > 0:
                tight_sents, _ = tighten_sentences(
                    sp.sentences,
                    threshold_ms=effective_threshold,
                    target_gap_ms=silence_target_gap_ms,
                    filler_tokens=resolved_fillers,
                    preserve_emphatic_repeats=True,
                )
                shift = offset_ms - sp.source_in_ms
                for sent in tight_sents:
                    remapped_sentences.append(
                        Sentence(
                            words=tuple(
                                Word(
                                    w=w.w,
                                    start_ms=w.start_ms + shift,
                                    end_ms=w.end_ms + shift,
                                    conf=w.conf,
                                )
                                for w in sent.words
                            ),
                            complete=sent.complete,
                        )
                    )
                for rel_s, rel_e in sp_plan.retained_intervals_ms:
                    abs_s = sp.source_in_ms + rel_s
                    abs_e = sp.source_in_ms + rel_e
                    if offset_ms > 0:
                        jump_cuts_rel.append(offset_ms)
                    span_out_offsets.append(offset_ms)
                    sub_words = tuple(
                        w for w in sp_words if abs_s <= w.start_ms and w.end_ms <= abs_e
                    )
                    sub_sents = (
                        (Sentence(words=sub_words, complete=True),) if sub_words else sp.sentences
                    )
                    final_spans.append(
                        AssemblySpan(
                            span_index=len(final_spans),
                            source_in_ms=abs_s,
                            source_out_ms=abs_e,
                            duration_ms=abs_e - abs_s,
                            sentences=sub_sents,
                            role="body",
                        )
                    )
                    body_retained_intervals.append((abs_s, abs_e))
                    offset_ms += abs_e - abs_s
                body_filler_edges.extend(sp_plan.filler_cut_edges_ms)
                body_words.extend(sp_words)
                continue

        # Cold-open span or untrimmed body span
        if offset_ms > 0:
            jump_cuts_rel.append(offset_ms)
        span_out_offsets.append(offset_ms)
        final_spans.append(
            AssemblySpan(
                span_index=len(final_spans),
                source_in_ms=sp.source_in_ms,
                source_out_ms=sp.source_out_ms,
                duration_ms=sp.duration_ms,
                sentences=sp.sentences,
                role=sp.role,
            )
        )
        shift = offset_ms - sp.source_in_ms
        for sent in sp.sentences:
            remapped_sentences.append(
                Sentence(
                    words=tuple(
                        Word(
                            w=w.w,
                            start_ms=w.start_ms + shift,
                            end_ms=w.end_ms + shift,
                            conf=w.conf,
                        )
                        for w in sent.words
                    ),
                    complete=sent.complete,
                )
            )
        if sp.role == "body":
            body_retained_intervals.append((sp.source_in_ms, sp.source_out_ms))
            body_words.extend(w for s in sp.sentences for w in s.words)
        offset_ms += sp.duration_ms

    final_spans_tuple = tuple(final_spans)
    source_cuts_rel: list[int] = list(jump_cuts_rel)
    remapped_excited: list[tuple[int, int]] = []
    remapped_payoff: int | None = None

    for sp, sp_off in zip(final_spans_tuple, span_out_offsets, strict=True):
        for cut_ms in all_shot_cuts_ms:
            if sp.source_in_ms < cut_ms < sp.source_out_ms:
                source_cuts_rel.append(sp_off + (cut_ms - sp.source_in_ms))
        for ex_s, ex_e in raw_excited_intervals_ms:
            ov_s = max(ex_s, sp.source_in_ms)
            ov_e = min(ex_e, sp.source_out_ms)
            if ov_e > ov_s:
                remapped_excited.append(
                    (sp_off + (ov_s - sp.source_in_ms), sp_off + (ov_e - sp.source_in_ms))
                )
        if (
            sp.role == "body"
            and payoff_at_ms is not None
            and sp.source_in_ms <= payoff_at_ms <= sp.source_out_ms
        ):
            remapped_payoff = sp_off + (payoff_at_ms - sp.source_in_ms)

    dropped_words = tuple(
        w for idx in story_plan.dropped_sentence_indices for w in selected[idx].words
    )
    return _PreparedStoryAssembly(
        final_spans=final_spans_tuple,
        critic_spans=story_plan.spans,
        remapped_sentences=tuple(remapped_sentences),
        total_output_ms=offset_ms,
        remapped_focus_points=_remap_focus_points_to_spans(focus_points, final_spans_tuple),
        remapped_per_shot_boxes=_remap_per_shot_boxes_to_spans(per_shot_boxes, final_spans_tuple),
        source_cuts_rel_ms=tuple(sorted(set(source_cuts_rel))),
        jump_cuts_rel_ms=tuple(sorted(set(jump_cuts_rel))),
        remapped_excited_ms=tuple(remapped_excited),
        remapped_payoff_ms=remapped_payoff,
        body_retained_intervals_ms=tuple(body_retained_intervals),
        body_filler_edges_ms=tuple(sorted(set(body_filler_edges))),
        body_words=tuple(body_words),
        dropped_words=dropped_words,
    )


def _clip_id(identifier: str, select_sentences: Sequence[int]) -> str:
    """The clip's id, derived in exactly one place.

    Both the overwrite guard and the files the run actually writes read it from here. A guard
    that computes a path a second way is a guard that can pass while the write collides.
    """
    return f"{identifier}-s{select_sentences[0]}-{select_sentences[-1]}"


def _delivery_artifact_paths(work_dir: Path, clip_id: str) -> tuple[Path, ...]:
    """The five files in the atomically published directory for one delivered clip."""
    return ArtifactBundle.final_paths_for(work_dir, clip_id)


def _legacy_delivery_artifact_paths(work_dir: Path, clip_id: str) -> tuple[Path, ...]:
    """Flat paths written before atomic bundle directories existed; never overwrite them."""
    return tuple(
        work_dir / f"{clip_id}.{suffix}" for suffix in ("ass", "mp4", "srt", "edl", "json")
    )


def _assert_no_existing_artifacts(
    work_dir: Path, identifier: str, select_sentences: Sequence[int]
) -> None:
    """Refuse an overwriting run *before* it spends GPU time or money.

    This check used to live beside the render step, ~180 lines after the billed Stage 4
    `generateContent` and after Stage 2/3's model calls — so a re-run into a used work
    directory paid Gemini, held both Qwen checkpoints and VideoChat3 on the GPU, and only then
    refused with nothing to show. The condition was knowable the whole time: it depends on
    `work_dir`, the media id and the sentence selection, and nothing else. D-071.

    Called at each point where the selection first becomes knowable — after an explicit
    selection is validated, and again after `--auto-select` settles one — because those are
    genuinely different times, not two copies of the rule.
    """
    if not select_sentences:
        # No selection, no clip, no artifacts. `run_pipeline` returns before the render step.
        return
    clip_id = _clip_id(identifier, select_sentences)
    final_paths = _delivery_artifact_paths(work_dir, clip_id)
    final_dir = final_paths[0].parent
    candidates = (final_dir, *_legacy_delivery_artifact_paths(work_dir, clip_id))
    existing = [path for path in candidates if os.path.lexists(path)]
    if existing:
        raise FileExistsError(
            "refusing to overwrite existing delivery artifact(s): "
            + ", ".join(str(path) for path in existing)
            + ". Use a new work directory for a new run."
        )


def _natural_silence_for_anchor(ingested: IngestResult, anchor_out_ms: int) -> int | None:
    """Where speech actually stops after the last selected word — §3 Stage 5's natural silence.

    The mirror of `_vad_onset_for_anchor`: that reads the *start* of the VAD region holding the
    first anchor, this reads the *end* of the region holding the last one. That the two are
    measured on different clocks is the whole point — `anchor_out` is a transcript time (a word's
    end, from §4.2's Viterbi alignment) while VAD measured when sound stopped, independently and
    from the audio itself. When the
    audible tail runs past the last word, §3 says the clip may end on the silence rather than
    mid-breath.

    `None` when `anchor_out` is not inside a speech region: the clip already ends in silence, so
    there is nothing to extend to. Deliberately **not** the next speech onset — that is the far
    side of the pause, and reaching across a whole silence to butt against the next speaker is
    the opposite of a natural stop. No threshold is invented here; every value returned is a
    measured region edge, which is also why it cannot run into the following region.
    """
    containing = [
        segment for segment in ingested.speech if segment.start_ms <= anchor_out_ms < segment.end_ms
    ]
    return max(segment.end_ms for segment in containing) if containing else None


def calculate_visual_variety(
    span: tuple[int, int],
    shot_cuts_ms: Sequence[int],
) -> float:
    """Calculate the visual variety (source cuts per second) of a clip span (Task T4.6).

    Count source camera cut points strictly within the interior (start_ms < cut < end_ms)
    and divide by the span duration in seconds.

    Args:
        span: (start_ms, end_ms) interval in milliseconds.
        shot_cuts_ms: sequence of detected source cut timestamps in milliseconds.

    Returns:
        Source camera cuts per second (float >= 0.0).
    """
    start_ms, end_ms = span
    duration_s = (end_ms - start_ms) / 1000.0
    if duration_s <= 0:
        return 0.0
    cuts_in_span = sum(1 for cut_ms in shot_cuts_ms if start_ms < cut_ms < end_ms)
    return cuts_in_span / duration_s


def _ensure_clip_cover_image(
    clip_dir: Path,
    clip_id: str,
    mp4_path: Path,
    cover_ms: int | None = None,
) -> Path:
    """Ensure a valid non-empty cover thumbnail image exists for clip delivery bundle."""
    cover_path = clip_dir / f"{clip_id}.cover.png"
    if cover_path.is_file() and cover_path.stat().st_size > 0:
        return cover_path
    if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
        raise RenderError(f"Cannot extract cover frame from missing or empty MP4: {mp4_path}")
    from hawedit.cover import select_cover_frame

    select_cover_frame(mp4_path, cover_path)
    if not cover_path.is_file() or cover_path.stat().st_size == 0:
        raise RenderError(f"Cover frame extraction produced no image: {cover_path}")
    return cover_path


def _render_episode_single_clip(
    *,
    candidate: MergedCandidate,
    winning_run: tuple[int, ...],
    verdict: JudgeVerdict,
    source: Path,
    work_dir: Path,
    identifier: str,
    ingested: IngestResult,
    normalized: NormalizedTranscript,
    transcript: RawTranscript | None,
    sentences: tuple[Sentence, ...],
    subject_tracker: SubjectTracker | None,
    speaker_tracker: SpeakerSubjectTracker | None,
    temporal_grounder: TemporalGrounder | None,
    first_frame_gate: bool,
    min_face_share: float | None,
    eased_push: bool,
    two_person_split: str,
    brand_kit: BrandKit | None,
    resolved_caption_style: CaptionStyle,
    keyword_emphasis: bool,
    silence_threshold_ms: int,
    silence_target_gap_ms: int,
    excise_fillers: bool,
    filler_tokens: Collection[str] | None,
    music_bed_path: Path | str | None,
    music_ducking_volume: float,
    assemble: bool,
    b_roll: Sequence[BRollItem] = (),
    profile: str,
    is_review_render: bool,
    visual_windows: Sequence[SceneWindow],
    ffmpeg: Path | None,
    fps: float,
    config: EffectiveConfiguration,
    encoder: Encoder | str = Encoder.X264,
    non_face_layout: str = "fail",
    polish_captions: bool = False,
    polish_client: StructuredJsonClient | None = None,
    audio_metrics: Sequence[SentenceAudioMetrics] | None = None,
    condense: bool = False,
    cold_open: bool = False,
) -> tuple[EpisodeClipSummary, Clip, RenderResult]:
    """Render and reconcile a private episode review candidate (AC-19 / D-277)."""
    is_review_render = True
    assert transcript is not None, "transcript required for clip render"
    (
        clip_select_sentences,
        selected,
        selected_anchors,
        assembly_spans,
    ) = _prepare_selection(transcript, sentences, winning_run, allow_assembly=assemble)

    if selected_anchors is None:
        raise ValueError(
            f"No complete sentences in selection for candidate {candidate.candidate_id}"
        )

    anchor_in, anchor_out = selected_anchors
    speaker_turn_start, speaker_turn_end = turn_bounds_for_anchors(
        ingested.diarization or (), anchor_in, anchor_out
    )

    timelens_interval = None
    if temporal_grounder is not None:
        temporal_span = candidate.span
        grounding_windows = tuple(
            window
            for window in visual_windows
            if window.in_ms < temporal_span[1] and window.out_ms > temporal_span[0]
        )
        if grounding_windows:
            with _release_grounder_after_use(temporal_grounder):
                timelens_intervals = temporal_grounder.ground_all(
                    grounding_windows,
                    _candidate_slice_text(normalized, anchor_in, anchor_out),
                )
            timelens_interval = interval_for_fusion(
                timelens_intervals, anchor_in, anchor_out, identifier
            )

    first_frame_validator = None
    if first_frame_gate and subject_tracker is not None:

        def _validate_first_frame(cand_ms: int, _reason: str | None) -> bool:
            try:
                ok, _pt = probe_first_frame_face(source, cand_ms)
                return ok
            except Exception:
                return False

        first_frame_validator = _validate_first_frame

    boundary = fuse_boundary(
        BoundaryInputs(
            anchor_in_ms=anchor_in,
            anchor_out_ms=anchor_out,
            sentence_complete=True,
            shot_cuts_ms=ingested.shot_cuts_ms,
            vad_onset_ms=_vad_onset_for_anchor(ingested, anchor_in, anchor_out),
            natural_silence_ms=_natural_silence_for_anchor(ingested, anchor_out),
            speaker_turn_start_ms=speaker_turn_start,
            speaker_turn_end_ms=speaker_turn_end,
            timelens_interval_start_ms=(
                timelens_interval.start_ms if timelens_interval is not None else None
            ),
            timelens_interval_end_ms=(
                timelens_interval.end_ms if timelens_interval is not None else None
            ),
            media_duration_ms=ingested.duration_ms,
            first_frame_validator=first_frame_validator,
        )
    )
    boundary = _trim_trailing_flash_cut(boundary, ingested.shot_cuts_ms)

    clip_words = tuple(word for sentence in selected for word in sentence.words)
    raw_clip_text = _raw_text_for_words(transcript, clip_words)
    camera = _resolve_camera(
        source,
        ingested,
        boundary,
        speaker_tracker=speaker_tracker,
        subject_tracker=subject_tracker,
        two_person_split=two_person_split,
        profile=profile,
        ffmpeg=ffmpeg,
        non_face_layout=non_face_layout,
    )
    if isinstance(camera, StageSkipped):
        raise RenderError(camera.reason)
    focus_points = camera.focus_points
    split_crops = camera.split_crops
    face_center_y = camera.face_center_y
    face_height = camera.face_height
    reframe_mode = camera.mode
    measured_speaker_turns = tuple(
        (turn.start_ms, turn.end_ms, turn.speaker) for turn in camera.speaker_turns
    )

    crop_target = {
        Reframe.STATIC_CENTRE: "static_centre",
        Reframe.FACE_TRACKED: "face_tracked",
        Reframe.SPEAKER_TRACKED: "speaker_face",
        Reframe.BLURRED_FILL: "blurred_fill",
        Reframe.TWO_PERSON_SPLIT: "two_person_split",
    }[reframe_mode]

    clip_id = candidate.candidate_id
    clip = Clip(
        clip_id=clip_id,
        media_id=identifier,
        media_sha256=ingested.source_sha256,
        in_ms=boundary.final_in_ms,
        out_ms=boundary.final_out_ms,
        discovery_path=candidate.discovery_path,
        boundary=boundary,
        transcript=ClipTranscript(
            raw_ckb=raw_clip_text,
            norm_ckb=normalize_sorani(raw_clip_text),
            en_aux=None,
            words=clip_words,
            asr=transcript.asr,
        ),
        editorial=verdict.to_editorial(),
        output=verdict.to_output(
            crop_target=crop_target,
            durations=(max(1, round((boundary.final_out_ms - boundary.final_in_ms) / 1000)),),
            caption_style=resolved_caption_style.value,
        ),
        qc=None,
        provenance=Provenance.current(profile=profile),
    )
    clip.assert_renderable(for_review=is_review_render)

    bundle_root = work_dir / "review" if is_review_render else work_dir
    bundle = ArtifactBundle.create(bundle_root, clip.clip_id, private=True)
    ass_path = bundle.staged_path("ass")
    render_path = bundle.staged_path("mp4")

    edl_min_dur, edl_max_dur = pipeline_edl_duration_bounds(
        content_type=config.content_type,
        preset=config.preset,
        min_clip_ms=config.min_clip_ms,
        media_duration_ms=ingested.duration_ms,
        auto_select=True,
    )
    edl_min_pad, edl_max_in_pad, edl_max_out_pad = pipeline_edl_padding_bounds(
        in_extended_by=boundary.in_extended_by,
        out_extended_by=boundary.out_extended_by,
        shot_cut_window_ms=SHOT_CUT_WINDOW_MS,
        silence_threshold_ms=silence_threshold_ms,
        silence_target_gap_ms=silence_target_gap_ms,
        min_duration_ms=edl_min_dur,
    )

    silence_plan: SilencePlan | None = None
    render_selected = selected
    render_duration_ms = clip.out_ms - clip.in_ms
    effective_clip = clip
    vad_selected = selected
    vad_clip = clip
    edl_clip_words = clip_words
    audio_wav_path = Path(ingested.audio_path) if ingested.audio_path else None

    resolved_fillers = (
        KURDISH_FILLER_TOKENS if (excise_fillers or filler_tokens is not None) else None
    )
    if filler_tokens is not None:
        resolved_fillers = frozenset(filler_tokens)

    use_silence_trim = silence_threshold_ms > 0 or excise_fillers or filler_tokens is not None
    if use_silence_trim and assembly_spans is None:
        vad_selected, vad_clip, edl_clip_words = _tighten_clip_word_onsets(
            selected,
            clip,
            audio_wav_path,
            max_outer_in_pad_ms=edl_max_in_pad,
            max_outer_out_pad_ms=edl_max_out_pad,
        )
        render_selected = vad_selected
        effective_clip = vad_clip

    all_shot_cuts_ms = (
        tuple(sorted({*ingested.shot_cuts_ms, *camera.intra_shot_switches_ms}))
        if camera.intra_shot_switches_ms
        else ingested.shot_cuts_ms
    )
    raw_excited_for_story = (
        _excited_caption_intervals_ms(
            sentences,
            audio_metrics,
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            silence_plan=None,
            selected_sentences=vad_selected,
            audio_path=audio_wav_path,
            payoff_at_ms=verdict.payoff_at_ms if verdict is not None else None,
        )
        if (assembly_spans is None and (condense or cold_open))
        else ()
    )
    story_assembly = (
        _prepare_viral_story_assembly(
            selected=vad_selected,
            clip=vad_clip,
            all_shot_cuts_ms=all_shot_cuts_ms,
            focus_points=focus_points,
            per_shot_boxes=camera.per_shot_boxes,
            raw_excited_intervals_ms=raw_excited_for_story,
            payoff_at_ms=verdict.payoff_at_ms if verdict is not None else None,
            condense=condense,
            cold_open=cold_open,
            silence_threshold_ms=silence_threshold_ms,
            silence_target_gap_ms=silence_target_gap_ms,
            excise_fillers=excise_fillers,
            filler_tokens=filler_tokens,
        )
        if assembly_spans is None
        else None
    )

    effective_assembly_spans = assembly_spans
    critic_assembly_spans = assembly_spans
    ass_clip_in_ms = clip.in_ms
    active_focus_points = focus_points
    active_per_shot_boxes = camera.per_shot_boxes
    story_jump_cuts_ms: tuple[int, ...] = ()

    if story_assembly is not None:
        effective_assembly_spans = story_assembly.final_spans
        critic_assembly_spans = story_assembly.critic_spans
        render_selected = story_assembly.remapped_sentences
        render_duration_ms = story_assembly.total_output_ms
        ass_clip_in_ms = 0
        active_focus_points = story_assembly.remapped_focus_points
        active_per_shot_boxes = story_assembly.remapped_per_shot_boxes
        story_jump_cuts_ms = story_assembly.jump_cuts_rel_ms
        remapped_words = tuple(w for s in render_selected for w in s.words)
        remapped_raw_text = " ".join(s.text for s in render_selected)
        effective_clip = replace(
            vad_clip,
            in_ms=0,
            out_ms=render_duration_ms,
            boundary=replace(
                vad_clip.boundary,
                anchor_in_ms=0,
                anchor_out_ms=render_duration_ms,
                final_in_ms=0,
                final_out_ms=render_duration_ms,
            ),
            transcript=replace(
                vad_clip.transcript,
                raw_ckb=remapped_raw_text,
                norm_ckb=normalize_sorani(remapped_raw_text),
                words=remapped_words,
            ),
            output=(
                replace(
                    vad_clip.output,
                    durations=(max(1, round(render_duration_ms / 1000)),),
                    silence_removed_ms=0,
                )
                if vad_clip.output is not None
                else None
            ),
        )
    elif use_silence_trim:
        effective_threshold = (
            silence_threshold_ms if silence_threshold_ms > 0 else DEFAULT_SILENCE_THRESHOLD_MS
        )
        silence_plan = plan_silence_tightening(
            edl_clip_words,
            clip_in_ms=vad_clip.in_ms,
            clip_out_ms=vad_clip.out_ms,
            threshold_ms=effective_threshold,
            target_gap_ms=silence_target_gap_ms,
            filler_tokens=resolved_fillers,
            preserve_emphatic_repeats=True,
        )
        if silence_plan.total_removed_ms > 0:
            render_selected, _ = tighten_sentences(
                vad_selected,
                threshold_ms=effective_threshold,
                target_gap_ms=silence_target_gap_ms,
                filler_tokens=resolved_fillers,
                preserve_emphatic_repeats=True,
            )
            render_duration_ms = silence_plan.effective_duration_ms
            effective_clip, _ = tighten_clip(
                vad_clip,
                threshold_ms=effective_threshold,
                target_gap_ms=silence_target_gap_ms,
                filler_tokens=resolved_fillers,
                preserve_emphatic_repeats=True,
            )
            if effective_clip.output is not None:
                effective_clip = replace(
                    effective_clip,
                    output=replace(
                        effective_clip.output,
                        durations=(max(1, round(render_duration_ms / 1000)),),
                    ),
                )

    width, height = proxy_dimensions(source, ffmpeg)
    cut_pts = cut_points_ms(
        tuple(word for sentence in render_selected for word in sentence.words),
        ass_clip_in_ms,
    )
    raw_source_cuts = [
        cut_ms - clip.in_ms for cut_ms in all_shot_cuts_ms if clip.in_ms <= cut_ms <= clip.out_ms
    ]
    raw_focus_points = tuple((point.at_ms, point.center_x) for point in active_focus_points)
    if story_assembly is not None:
        source_cuts = list(story_assembly.source_cuts_rel_ms)
        if story_assembly.jump_cuts_rel_ms:
            cut_pts = tuple(sorted(set(cut_pts + story_assembly.jump_cuts_rel_ms)))
    elif silence_plan is not None and silence_plan.total_removed_ms > 0:
        source_cuts = [
            remap_timestamp(cut_ms, silence_plan)
            for cut_ms in all_shot_cuts_ms
            if clip.in_ms <= cut_ms <= clip.out_ms
        ]
        if silence_plan.cut_points_ms:
            cut_pts = tuple(sorted(set(cut_pts + silence_plan.cut_points_ms)))
    else:
        source_cuts = raw_source_cuts

    planned_punch_ins = _build_clip_punch_ins(
        cut_pts,
        render_duration_ms,
        source_cuts,
        config=config,
        eased_push=eased_push,
        profile=profile,
        sentences=sentences,
        audio_metrics=audio_metrics,
        clip_in_ms=clip.in_ms,
        clip_out_ms=clip.out_ms,
        payoff_at_ms=verdict.payoff_at_ms,
        silence_plan=silence_plan,
    )
    if silence_plan is not None and silence_plan.total_removed_ms > 0:
        raw_cut_pts = cut_points_ms(
            tuple(word for sentence in vad_selected for word in sentence.words),
            clip.in_ms,
        )
        render_punch_ins = _build_clip_punch_ins(
            raw_cut_pts,
            clip.out_ms - clip.in_ms,
            raw_source_cuts,
            config=config,
            eased_push=eased_push,
            profile=profile,
            sentences=sentences,
            audio_metrics=audio_metrics,
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            payoff_at_ms=verdict.payoff_at_ms,
            silence_plan=None,
        )
    else:
        render_punch_ins = planned_punch_ins

    retained_intervals: tuple[tuple[int, int], ...] | None = None
    edl_retained_intervals: tuple[tuple[int, int], ...] | None = None
    if story_assembly is not None:
        retained_intervals = story_assembly.body_retained_intervals_ms
        edl_retained_intervals = tuple(
            (sp.source_in_ms, sp.source_out_ms) for sp in story_assembly.final_spans
        )
    elif silence_plan is not None and silence_plan.total_removed_ms > 0:
        retained_intervals = tuple(
            (start + clip.in_ms, end + clip.in_ms)
            for start, end in silence_plan.retained_intervals_ms
        )
        edl_retained_intervals = retained_intervals

    brief = EditorialBrief(
        viewer_takeaway=(
            effective_clip.output.title_ckb if effective_clip.output else "Kurdish highlight clip"
        ),
        content_type=config.content_type,
        target_duration_ms=(
            config.min_clip_ms,
            max(config.min_clip_ms, clip.out_ms - clip.in_ms),
        ),
        protected_regions=("lower_third_captions", "speaker_face"),
        relation_ids=(),
    )
    reframe_str = reframe_mode.value if hasattr(reframe_mode, "value") else str(reframe_mode)
    visual_config = VisualEffectiveConfiguration.resolve(
        content_type=config.content_type,
        caption_style=resolved_caption_style,
        reframe_mode=reframe_str,
        silence_threshold_ms=silence_threshold_ms,
        silence_target_gap_ms=silence_target_gap_ms,
        punch_in_cadence_ms=config.punch_in_cadence_ms,
        eased_push=eased_push or config.eased_push,
        two_person_split=two_person_split,
        keyword_emphasis=keyword_emphasis,
        fps=fps,
    )
    if retained_intervals is not None:
        time_mapping = SourceTimeMapping(
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            retained_intervals_ms=retained_intervals,
        )
    else:
        time_mapping = SourceTimeMapping.continuous(clip.in_ms, clip.out_ms)

    visual_edit_plan = VisualEditPlan(
        version=CURRENT_PLAN_VERSION,
        clip_id=clip.clip_id,
        media_id=clip.media_id,
        media_sha256=clip.media_sha256 or (ingested.source_sha256 or ""),
        brief=brief,
        config=visual_config,
        time_mapping=time_mapping,
        shot_cuts_ms=tuple(source_cuts),
        punch_in_ms=tuple(p[0] for p in planned_punch_ins),
        speaker_turns=measured_speaker_turns,
        sentences=tuple(vad_selected),
        relation_ids=(),
        filler_cut_edges_ms=(
            story_assembly.body_filler_edges_ms
            if story_assembly is not None
            else (silence_plan.filler_cut_edges_ms if silence_plan is not None else ())
        ),
    )

    edl_outside_words = tuple(
        w for w in transcript.words if w.end_ms <= clip.in_ms or w.start_ms >= clip.out_ms
    )
    if story_assembly is not None:
        edl_check_words = story_assembly.body_words
        edl_check_outside = edl_outside_words + story_assembly.dropped_words
        if render_duration_ms >= edl_min_dur:
            edl_min_dur = min(edl_min_dur, time_mapping.output_duration_ms)
    else:
        edl_check_words = edl_clip_words
        edl_check_outside = edl_outside_words

    try:
        validate_edl(
            visual_edit_plan,
            words=edl_check_words,
            all_words=edl_check_outside,
            media_duration_ms=ingested.duration_ms,
            min_padding_ms=edl_min_pad,
            max_outer_in_padding_ms=edl_max_in_pad,
            max_outer_out_padding_ms=edl_max_out_pad,
            min_duration_ms=edl_min_dur,
            max_duration_ms=edl_max_dur,
        )
        speaker_turns = (
            [(turn.start_ms, turn.end_ms, turn.speaker) for turn in ingested.diarization]
            if (ingested.diarization is not None and brand_kit is not None)
            else None
        )
        speaker_meta = brand_kit.speaker_metadata if brand_kit is not None else None
        end_card = brand_kit.end_card if brand_kit is not None else None
        effective_max_words = (
            4
            if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO
            else (2 if resolved_caption_style is CaptionStyle.VIRAL_POPUP else POPUP_MAX_WORDS)
        )
        if polish_captions:
            render_selected = polish_clip_sentences(
                render_selected,
                client=polish_client,
            ).sentences
        avoidance_intervals = _resolve_caption_avoidance_intervals(
            source,
            effective_clip if story_assembly is not None else clip,
            render_selected,
            silence_plan=None if story_assembly is not None else silence_plan,
            source_dimensions=(width, height),
            focus_points=active_focus_points,
            per_shot_boxes=active_per_shot_boxes,
            face_center_y=face_center_y,
            face_height=face_height,
            max_words_per_event=effective_max_words,
            ffmpeg=ffmpeg,
        )

        if story_assembly is not None:
            excited_intervals_ms = story_assembly.remapped_excited_ms
        else:
            excited_intervals_ms = _excited_caption_intervals_ms(
                sentences,
                audio_metrics,
                clip_in_ms=clip.in_ms,
                clip_out_ms=clip.out_ms,
                silence_plan=silence_plan,
                selected_sentences=vad_selected,
                audio_path=audio_wav_path,
                payoff_at_ms=verdict.payoff_at_ms if verdict is not None else None,
            )
        cinema_plan = _resolve_cinema_motion(
            eased_push=eased_push,
            profile=profile,
            config=config,
            reframe_mode=reframe_mode,
            render_duration_ms=render_duration_ms,
            source_cuts=source_cuts,
            silence_plan=silence_plan,
            excited_intervals_ms=excited_intervals_ms,
            clip_in_ms=ass_clip_in_ms,
            payoff_at_ms=(
                story_assembly.remapped_payoff_ms
                if story_assembly is not None
                else (verdict.payoff_at_ms if verdict is not None else None)
            ),
            fps=fps,
            face_center_y=face_center_y,
            source_height=height,
            extra_jump_cuts_ms=story_jump_cuts_ms,
        )
        callout_cards = (
            extract_kurdish_callout_cards(
                render_selected,
                excited_intervals_ms,
                clip_in_ms=ass_clip_in_ms,
                clip_duration_ms=render_duration_ms,
            )
            if cinema_plan is not None
            else ()
        )
        bundle.write_text(
            "ass",
            build_ass(
                render_selected,
                font_size=(
                    72
                    if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO
                    else VIRAL_FONT_SIZE
                ),
                style=resolved_caption_style,
                clip_in_ms=ass_clip_in_ms,
                clip_duration_ms=render_duration_ms,
                theme=(
                    BROADCAST_THEME
                    if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO
                    else VIRAL_THEME
                ),
                title_ckb=effective_clip.output.title_ckb if effective_clip.output else None,
                max_chars_per_line=POPUP_MAX_CHARS,
                max_words_per_event=effective_max_words,
                max_popup_width_px=POPUP_MAX_WIDTH_PX,
                face_intervals=avoidance_intervals or None,
                speaker_turns=speaker_turns,
                speaker_metadata=speaker_meta,
                end_card=end_card,
                keyword_emphasis=keyword_emphasis,
                margin_v=(
                    480
                    if resolved_caption_style
                    in (CaptionStyle.BROADCAST_STUDIO, CaptionStyle.KINETIC_POP)
                    else None
                ),
                merge_short_orphans=True,
                excited_intervals_ms=excited_intervals_ms,
                callout_cards=callout_cards,
                kinetic_entrance=(cinema_plan is not None),
            ),
        )
        expected_caption_text = " ".join(s.text for s in render_selected)
        verify_caption_integrity(
            ass_path,
            expected_text=expected_caption_text,
            fonts_dir=FONTS_DIR,
        )

        resolved_encoder = (
            encoder if isinstance(encoder, Encoder) else resolve_encoder(encoder, ffmpeg)
        )
        rendered = render_clip(
            effective_clip,
            source,
            ass_path,
            FONTS_DIR,
            render_path,
            source_width=width,
            source_height=height,
            encoder=resolved_encoder,
            focus_points=raw_focus_points,
            face_center_y=face_center_y,
            face_height=face_height,
            punch_ins=() if cinema_plan is not None else render_punch_ins,
            reframe=reframe_mode,
            ffmpeg=ffmpeg,
            fps=fps,
            deliverable=(profile == "production"),
            speech_chain=True,
            two_pass_loudness=True,
            silence_plan=silence_plan,
            split_crops=split_crops,
            brand_kit=brand_kit,
            music_bed_path=(Path(music_bed_path) if music_bed_path else None),
            music_ducking_volume=music_ducking_volume,
            b_roll=b_roll,
            for_review=is_review_render,
            assembly_spans=effective_assembly_spans,
            plan=visual_edit_plan,
            per_shot_boxes=active_per_shot_boxes,
            cinema_motion=(cinema_plan.filter_str if cinema_plan is not None else None),
            cinema_sfx_events_ms=(cinema_plan.jump_cuts_ms if cinema_plan is not None else None),
        )

        if rendered.loudness_pass1 is not None:
            loudness_dict: dict[str, Any] = {
                "pass1": rendered.loudness_pass1.to_dict(),
            }
            if rendered.loudness_pass2 is not None:
                loudness_dict["pass2"] = rendered.loudness_pass2.to_dict()
            if effective_clip.output is not None:
                effective_clip = replace(
                    effective_clip,
                    output=replace(effective_clip.output, loudness=loudness_dict),
                )

        editing_json = json.dumps(effective_clip.to_dict(), ensure_ascii=False, indent=2)
        srt = build_srt(
            render_selected,
            clip_in_ms=ass_clip_in_ms,
            clip_duration_ms=render_duration_ms,
        )
        edl = build_edl(
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            fps=fps,
            title=f"{identifier} {clip.clip_id}",
            retained_intervals=edl_retained_intervals,
        )
        bundle.write_text("json", editing_json)
        bundle.write_text("srt", srt)
        bundle.write_text("edl", edl)
        bundle.write_text("edit_plan.json", visual_edit_plan.to_json())

        measurement = measure_clip(render_path, ass_path=ass_path, ffmpeg=ffmpeg)
        bundle.write_text("measured.json", measurement.to_json())
        reconcile_source_cuts = build_effective_source_cuts(
            effective_clip.in_ms,
            () if story_assembly is not None else ingested.shot_cuts_ms,
            edit_plan_cuts=(
                (*visual_edit_plan.shot_cuts_ms, *cinema_plan.jump_cuts_ms)
                if cinema_plan is not None
                else visual_edit_plan.shot_cuts_ms
            ),
            silence_cuts=(
                silence_plan.cut_points_ms
                if (silence_plan is not None and silence_plan.total_removed_ms > 0)
                else ()
            ),
            ass_path=ass_path,
        )
        reconcile_delivery(
            clip=effective_clip,
            measurement=measurement,
            captions_burned_in=rendered.captions_burned_in,
            planned_punch_ins=() if cinema_plan is not None else planned_punch_ins,
            source_shot_cuts_ms=reconcile_source_cuts,
            fps=fps,
            for_review=is_review_render,
            speaker_turns=measured_speaker_turns,
            min_face_share=min_face_share,
            min_first_frame_face_share=0.08 if first_frame_gate else None,
        )

        from hawedit.render_critic import (
            RenderedSequenceContext,
            inspect_rendered_sequence,
        )

        critic_context = RenderedSequenceContext(
            render_path=render_path,
            duration_ms=int(measurement.video.duration_ms),
            fps=fps,
            source_video_path=source,
            expected_sha256=measurement.file.sha256,
            sentences=tuple(vad_selected),
            assembly_spans=critic_assembly_spans,
            edit_plan=visual_edit_plan,
            edl_words=edl_check_words,
            edl_all_words=edl_check_outside,
            edl_media_duration_ms=ingested.duration_ms,
            edl_min_duration_ms=edl_min_dur,
            edl_max_duration_ms=edl_max_dur,
            edl_min_padding_ms=edl_min_pad,
            edl_max_outer_in_padding_ms=edl_max_in_pad,
            edl_max_outer_out_padding_ms=edl_max_out_pad,
        )
        critique_result = inspect_rendered_sequence(critic_context, claim_all_clear=True)
        if critique_result.has_critical_defects or critique_result.all_clear_refused:
            obs = "; ".join(d.observation for d in critique_result.critical_defects)
            n_defects = len(critique_result.critical_defects)
            raise DeliveryError(
                f"Render critic rejected output sequence with {n_defects} critical defect(s): "
                f"{obs}; {critique_result.refusal_reason or 'grounded defects detected'}"
            )

        bundle.publish()
        final_mp4 = bundle.final_dir / f"{clip.clip_id}.mp4"
        rendered = replace(rendered, path=str(final_mp4))
        _ensure_clip_cover_image(
            bundle.final_dir,
            clip.clip_id,
            final_mp4,
            cover_ms=verdict.payoff_at_ms,
        )
        from hawedit.contact_sheet import render_reel_contact_sheet

        render_reel_contact_sheet(
            final_mp4,
            ass_path=bundle.final_dir / f"{clip.clip_id}.ass",
            edit_plan=visual_edit_plan,
            ffmpeg=ffmpeg,
        )
    except (
        DeliveryError,
        UndeliverableOrder,
        RenderError,
        BundleError,
        OSError,
        ValueError,
        Exception,
    ):
        with suppress(Exception):
            bundle.discard()
        raise

    summary = EpisodeClipSummary(
        clip_id=clip.clip_id,
        in_ms=clip.in_ms,
        out_ms=clip.out_ms,
        duration_ms=rendered.requested_duration_ms,
        hook_score=verdict.hook_score,
        hook_type=verdict.narrative_role,
        title_ckb=verdict.title_ckb,
        title_variants_ckb=tuple(verdict.title_variants_ckb),
        cover_frame_ms=verdict.payoff_at_ms,
        delivery_dir=f"review/{clip.clip_id}" if is_review_render else clip.clip_id,
    )
    return summary, effective_clip, rendered


def _asr_cache_identity(asr: CanonicalTranscriptProducer) -> tuple[str, str | None]:
    """Return `(producer_id, admission_policy)` for canonical Stage 1 cache keying."""
    producer_id = f"{type(asr).__module__}.{type(asr).__qualname__}"
    model_identity = getattr(asr, "model_identity", None)
    if model_identity:
        producer_id = f"{producer_id}+{model_identity}"
    return producer_id, getattr(asr, "admission_policy", None)


def _spans_ms_for_selection(
    sentences: Sequence[Sentence], selection: Sequence[int]
) -> tuple[tuple[int, int], ...]:
    """Return contiguous `(start_ms, end_ms)` windows covering `selection`."""
    spans: list[tuple[int, int]] = []
    for run_indices in _partition_into_contiguous_spans(selection):
        words = [w for idx in run_indices for w in sentences[idx].words]
        if words:
            spans.append((words[0].start_ms, words[-1].end_ms))
    return tuple(spans)


def _remap_selection_to_final_sentences(
    draft_sentences: Sequence[Sentence],
    final_sentences: Sequence[Sentence],
    draft_selection: Sequence[int],
) -> tuple[int, ...]:
    """Map draft sentence indices to matching indices in clip-scoped final sentences."""
    mapped: list[int] = []
    for run_indices in _partition_into_contiguous_spans(draft_selection):
        words = [w for idx in run_indices for w in draft_sentences[idx].words]
        if not words:
            continue
        span_in_ms, span_out_ms = words[0].start_ms, words[-1].end_ms
        matched_run: list[int] = []
        best_idx: int | None = None
        best_overlap = 0
        for j, sentence in enumerate(final_sentences):
            if not sentence.words:
                continue
            s_in = sentence.words[0].start_ms
            s_out = sentence.words[-1].end_ms
            overlap = min(span_out_ms, s_out) - max(span_in_ms, s_in)
            if overlap <= 0:
                continue
            if overlap > best_overlap:
                best_overlap = overlap
                best_idx = j
            if overlap * 2 >= max(1, s_out - s_in):
                matched_run.append(j)
        if not matched_run and best_idx is not None:
            matched_run.append(best_idx)
        if not matched_run:
            raise RuntimeError(
                f"clip-scoped final ASR produced no aligned sentences overlapping "
                f"{span_in_ms}..{span_out_ms} ms"
            )
        mapped.extend(matched_run)
    if not mapped:
        raise RuntimeError("clip-scoped final ASR selection could not be mapped to any sentences")
    return tuple(dict.fromkeys(sorted(mapped)))


def _refine_transcript_for_clips(
    *,
    identifier: str,
    work_dir: Path,
    ingested: IngestResult,
    clip_asr: CanonicalTranscriptProducer,
    clip_spans_ms: Sequence[tuple[int, int]],
    pad_ms: int,
    vad_pauses: Sequence[tuple[int, int]],
    ffmpeg: Path | None,
) -> tuple[
    RawTranscript | None,
    NormalizedTranscript | None,
    tuple[Sentence, ...] | None,
    dict[str, Any],
    StageSkipped | None,
]:
    """Run final canonical ASR only on contextual regions overlapping chosen clip spans."""
    regions = select_contextual_regions_for_spans(
        ingested.speech,
        clip_spans_ms,
        duration_ms=ingested.duration_ms,
        pad_ms=pad_ms,
    )
    audio_ms = sum(region.end_ms - region.start_ms for region in regions)
    region_spec = ",".join(f"{region.start_ms}-{region.end_ms}" for region in regions)
    audio_digest = _file_digest(Path(ingested.audio_path))
    producer_id, base_policy = _asr_cache_identity(clip_asr)
    clip_policy = f"{base_policy or 'clip_asr'};clip_regions={region_spec}"
    clip_store = TranscriptStore(work_dir / "clip_asr" / "transcripts")
    t0 = time.monotonic()
    reused = clip_store.reusable_raw(
        identifier,
        audio_digest,
        producer_id,
        ingested.source_sha256,
        admission_policy=clip_policy,
    )
    final_raw = reused
    if final_raw is None:
        try:
            final_raw = clip_asr.transcribe(
                identifier,
                Path(ingested.audio_path),
                regions,
                work_dir / "clip_asr" / "stage1",
                ffmpeg,
            )
        except RuntimeError as exc:
            metrics: dict[str, Any] = {
                "clip_scoped_asr_wall_s": round(time.monotonic() - t0, 4),
                "clip_scoped_asr_regions": len(regions),
                "clip_scoped_asr_audio_ms": audio_ms,
            }
            return (
                None,
                None,
                None,
                metrics,
                _operational_failure("transcript", "clip-scoped canonical ASR runtime", exc),
            )
    if final_raw.media_id != identifier:
        raise ValueError(
            f"clip-scoped ASR returned media_id {final_raw.media_id!r} for {identifier!r}"
        )
    if final_raw.media_sha256 is None:
        final_raw = replace(final_raw, media_sha256=ingested.source_sha256)
    elif final_raw.media_sha256 != ingested.source_sha256:
        raise ValueError(
            "clip-scoped ASR returned a transcript bound to media SHA-256 "
            f"{final_raw.media_sha256}, not {ingested.source_sha256}"
        )
    known_failure = _unresolved_transcript_failure(final_raw)
    if known_failure is not None:
        metrics = {
            "clip_scoped_asr_wall_s": round(time.monotonic() - t0, 4),
            "clip_scoped_asr_regions": len(regions),
            "clip_scoped_asr_audio_ms": audio_ms,
        }
        return None, None, None, metrics, known_failure
    try:
        assert_kurdish_transcript(final_raw)
    except NotKurdish as exc:
        metrics = {
            "clip_scoped_asr_wall_s": round(time.monotonic() - t0, 4),
            "clip_scoped_asr_regions": len(regions),
            "clip_scoped_asr_audio_ms": audio_ms,
        }
        return (
            None,
            None,
            None,
            metrics,
            StageSkipped(
                stage="transcript",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("Sorani Kurdish source audio",),
            ),
        )
    if reused is None:
        try:
            clip_store.write_raw(
                final_raw,
                audio_sha256=audio_digest,
                producer=producer_id,
                admission_policy=clip_policy,
            )
        except RawTranscriptImmutable:
            stored = clip_store.read_raw(identifier)
            if stored != final_raw:
                raise RawTranscriptImmutable(
                    f"{clip_store.raw_path(identifier)} already contains a different "
                    "clip-scoped transcript; use a new work directory or media_id."
                ) from None
            final_raw = stored
    clip_store.verify_raw_integrity(identifier)
    final_norm = normalize_transcript(final_raw, source_sha256=clip_store.raw_digest(identifier))
    clip_store.write_norm(final_norm)
    final_sentences = segment_sentences(final_raw.words, vad_pauses=vad_pauses)
    metrics = {
        "clip_scoped_asr_wall_s": round(time.monotonic() - t0, 4),
        "clip_scoped_asr_regions": len(regions),
        "clip_scoped_asr_audio_ms": audio_ms,
    }
    return final_raw, final_norm, final_sentences, metrics, None


def _record_pairwise_billed_calls(
    matches: Sequence[PairwiseMatch],
    billed_calls: list[BilledCall],
    log: RunEventLog,
) -> None:
    """Append pairwise bout billing records and emit corresponding telemetry events."""
    for match in matches:
        call = match.billed_call
        if call is None:
            continue
        billed_calls.append(call)
        log.billed(
            stage=call.stage,
            model=call.model,
            tokens=call.tokens,
            cost_usd_estimate=call.cost_usd_estimate,
            candidate_id=call.candidate_id,
        )


def _run_episode_delivery(
    *,
    source: Path,
    work_dir: Path,
    identifier: str,
    run: PipelineRun,
    ingested: IngestResult,
    normalized: NormalizedTranscript,
    transcript: RawTranscript | None,
    sentences: tuple[Sentence, ...],
    judged_candidates: list[tuple[MergedCandidate, tuple[int, ...], JudgeVerdict]],
    billed_calls: list[BilledCall],
    max_clips: int,
    min_separation_ms: int,
    max_text_similarity: float,
    episode_id: str | None,
    ffmpeg: Path | None,
    profile: str,
    is_review_render: bool,
    brand_kit: BrandKit | None,
    subject_tracker: SubjectTracker | None,
    speaker_tracker: SpeakerSubjectTracker | None,
    temporal_grounder: TemporalGrounder | None,
    first_frame_gate: bool,
    min_face_share: float | None,
    eased_push: bool,
    two_person_split: str,
    silence_threshold_ms: int,
    silence_target_gap_ms: int,
    excise_fillers: bool,
    filler_tokens: Collection[str] | None,
    resolved_caption_style: CaptionStyle,
    keyword_emphasis: bool,
    music_bed_path: Path | str | None,
    music_ducking_volume: float,
    assemble: bool,
    config: EffectiveConfiguration,
    visual_windows: Sequence[SceneWindow],
    log: RunEventLog,
    b_roll: Sequence[BRollItem] = (),
    clip_asr: CanonicalTranscriptProducer | None = None,
    clip_asr_pad_ms: int = CLIP_ASR_DEFAULT_PAD_MS,
    vad_pauses: Sequence[tuple[int, int]] = (),
    pairwise_comparator: PairwiseComparator | None = None,
    encoder: Encoder | str = Encoder.X264,
    non_face_layout: str = "fail",
    polish_captions: bool = False,
    polish_client: StructuredJsonClient | None = None,
    audio_metrics: Sequence[SentenceAudioMetrics] | None = None,
    condense: bool = False,
    cold_open: bool = False,
) -> PipelineRun:
    """Orchestrate private multi-clip review candidates with shared preprocessing."""
    is_review_render = True
    episode_config = EpisodePlanConfig(
        max_clips=max_clips,
        min_separation_ms=min_separation_ms,
        max_text_similarity=max_text_similarity,
    )
    pre_rejected_records: list[EpisodeItemRecord] = []
    shippable_candidates: list[tuple[MergedCandidate, tuple[int, ...], JudgeVerdict]] = []
    for item in judged_candidates:
        cand, _indices, verdict = item
        if _verdict_is_shippable(verdict):
            shippable_candidates.append(item)
        else:
            in_ms, out_ms = cand.span
            pre_rejected_records.append(
                EpisodeItemRecord(
                    candidate_id=cand.candidate_id,
                    status=EpisodeItemStatus.REJECTED.value,
                    in_ms=in_ms,
                    out_ms=out_ms,
                    duration_ms=out_ms - in_ms,
                    hook_score=verdict.hook_score,
                    title_ckb=verdict.title_ckb,
                    rejection_reason=(
                        f"Failed editorial thresholds (hook={verdict.hook_score:.2f}, "
                        f"fidelity={verdict.meaning_fidelity:.2f}, "
                        f"cultural_landing={verdict.cultural_landing:.2f}, "
                        f"risk={verdict.misleading_edit_risk:.2f}, "
                        f"self_contained={verdict.self_contained})"
                    ),
                )
            )

    matches_out: list[PairwiseMatch] = []
    try:
        selected_items, plan_records = plan_episode(
            shippable_candidates,
            episode_config,
            normalized_transcript=normalized,
            require_eligible=True,
            comparator=pairwise_comparator,
            matches_out=matches_out,
        )
    except (GeminiUnavailable, JudgeUnusable, NotRoutable, RequestTooLarge) as exc:
        _record_pairwise_billed_calls(matches_out, billed_calls, log)
        return replace(
            run,
            editorial=_operational_failure("editorial", "Stage 4 pairwise ranking", exc),
            billed_calls=tuple(billed_calls),
        )
    _record_pairwise_billed_calls(matches_out, billed_calls, log)
    item_records = [*pre_rejected_records, *plan_records]

    fps = frame_rate(source, ffmpeg)

    if clip_asr is not None and selected_items:
        clip_spans = [
            span
            for _cand, winning_run, _verdict in selected_items
            for span in _spans_ms_for_selection(sentences, winning_run)
        ]
        final_raw, final_norm, final_sentences, clip_metrics, failure_skip = (
            _refine_transcript_for_clips(
                identifier=identifier,
                work_dir=work_dir,
                ingested=ingested,
                clip_asr=clip_asr,
                clip_spans_ms=clip_spans,
                pad_ms=clip_asr_pad_ms,
                vad_pauses=vad_pauses,
                ffmpeg=ffmpeg,
            )
        )
        run = replace(run, **clip_metrics)
        remapped_items: list[tuple[MergedCandidate, tuple[int, ...], JudgeVerdict]] = []
        if (
            failure_skip is None
            and final_raw is not None
            and final_norm is not None
            and final_sentences is not None
        ):
            try:
                for candidate, winning_run, item_verdict in selected_items:
                    new_run = _remap_selection_to_final_sentences(
                        sentences, final_sentences, winning_run
                    )
                    remapped_items.append((candidate, new_run, item_verdict))
            except RuntimeError as exc:
                failure_skip = _operational_failure(
                    "transcript", "clip-scoped canonical ASR alignment", exc
                )
        if (
            failure_skip is not None
            or final_raw is None
            or final_norm is None
            or final_sentences is None
        ):
            skip = failure_skip or StageSkipped(
                stage="transcript",
                reason="clip-scoped final ASR produced no usable transcript",
                blocked_by=("canonical ASR completion",),
            )
            selected_ids = {cand.candidate_id for cand, _, _ in selected_items}
            failed_items = tuple(
                replace(rec, status=EpisodeItemStatus.FAILED.value, error=skip.reason)
                if rec.candidate_id in selected_ids
                else rec
                for rec in item_records
            )
            manifest = EpisodeManifest(
                episode_id=episode_id or f"ep-{identifier}",
                media_id=identifier,
                media_sha256=ingested.source_sha256 or "",
                clips_count=0,
                total_duration_ms=0,
                clips=(),
                reconciled=False,
                total_cost_usd=round(sum(call.cost_usd_estimate for call in billed_calls), 6),
                items=failed_items,
            )
            manifest.write_json(work_dir / "episode.json")
            return replace(
                run,
                transcript=skip,
                render=skip,
                delivery=StageSkipped("delivery", skip.reason, blocked_by=skip.blocked_by),
                episode_manifest=manifest,
                billed_calls=tuple(billed_calls),
            )
        selected_items = remapped_items
        transcript = final_raw
        normalized = final_norm
        sentences = final_sentences
        audio_metrics = _compute_sentence_audio_metrics(ingested, final_sentences)
        run = replace(
            run,
            transcript=final_norm,
            sentences=final_sentences,
            transcript_gaps=final_raw.unaligned,
            rejected_validator_corrections=final_raw.rejected_validator_corrections,
            escalation=select_for_validation(scores_from_transcript(final_raw)),
            raw_diagnostics=final_raw,
        )

    if not selected_items:
        manifest = EpisodeManifest(
            episode_id=episode_id or f"ep-{identifier}",
            media_id=identifier,
            media_sha256=ingested.source_sha256 or "",
            clips_count=0,
            total_duration_ms=0,
            clips=(),
            reconciled=True,
            total_cost_usd=round(sum(call.cost_usd_estimate for call in billed_calls), 6),
            items=tuple(item_records),
        )
        manifest_path = work_dir / "episode.json"
        manifest.write_json(manifest_path)
        reconcile_episode_manifest(manifest, work_dir, fps=fps)
        return replace(
            run,
            episode_manifest=manifest,
            editorial=(
                None
                if any(_verdict_is_shippable(it[2]) for it in judged_candidates)
                else StageSkipped(
                    stage="editorial",
                    reason=_no_shippable_verdict_reason(judged_candidates)
                    if judged_candidates
                    else "no eligible candidates for episode delivery",
                    blocked_by=("§2 editorial thresholds",),
                )
            ),
            billed_calls=tuple(billed_calls),
        )

    delivered_summaries: list[EpisodeClipSummary] = []
    first_rendered: tuple[Clip, RenderResult] | None = None
    records_by_id: dict[str, EpisodeItemRecord] = {r.candidate_id: r for r in item_records}
    episode_encoder: Encoder | str = encoder
    if selected_items and isinstance(encoder, str) and encoder.strip().lower() == "auto":
        episode_encoder = resolve_encoder(encoder, ffmpeg)

    for candidate, winning_run, verdict in selected_items:
        rec = records_by_id.get(candidate.candidate_id)
        try:
            summary, clip_obj, render_obj = _render_episode_single_clip(
                candidate=candidate,
                winning_run=winning_run,
                verdict=verdict,
                source=source,
                work_dir=work_dir,
                identifier=identifier,
                ingested=ingested,
                normalized=normalized,
                transcript=transcript,
                sentences=sentences,
                subject_tracker=subject_tracker,
                speaker_tracker=speaker_tracker,
                temporal_grounder=temporal_grounder,
                first_frame_gate=first_frame_gate,
                min_face_share=min_face_share,
                eased_push=eased_push,
                two_person_split=two_person_split,
                brand_kit=brand_kit,
                resolved_caption_style=resolved_caption_style,
                keyword_emphasis=keyword_emphasis,
                silence_threshold_ms=silence_threshold_ms,
                silence_target_gap_ms=silence_target_gap_ms,
                excise_fillers=excise_fillers,
                filler_tokens=filler_tokens,
                music_bed_path=music_bed_path,
                music_ducking_volume=music_ducking_volume,
                assemble=assemble,
                b_roll=b_roll,
                profile=profile,
                is_review_render=is_review_render,
                visual_windows=visual_windows,
                ffmpeg=ffmpeg,
                fps=fps,
                config=config,
                encoder=episode_encoder,
                non_face_layout=non_face_layout,
                polish_captions=polish_captions,
                polish_client=polish_client,
                audio_metrics=audio_metrics,
                condense=condense,
                cold_open=cold_open,
            )
            delivered_summaries.append(summary)
            if first_rendered is None:
                first_rendered = (clip_obj, render_obj)
            if rec is not None:
                status = (
                    EpisodeItemStatus.PENDING_REVIEW.value
                    if is_review_render
                    else EpisodeItemStatus.PUBLISHED.value
                )
                delivery_dir_str = (
                    f"review/{candidate.candidate_id}"
                    if is_review_render
                    else candidate.candidate_id
                )
                records_by_id[candidate.candidate_id] = replace(
                    rec,
                    status=status,
                    delivery_dir=delivery_dir_str,
                )
        except Exception as exc:
            if rec is not None:
                records_by_id[candidate.candidate_id] = replace(
                    rec,
                    status=EpisodeItemStatus.FAILED.value,
                    error=str(exc),
                )

    final_records = [records_by_id.get(r.candidate_id, r) for r in item_records]
    manifest = EpisodeManifest(
        episode_id=episode_id or f"ep-{identifier}",
        media_id=identifier,
        media_sha256=ingested.source_sha256 or "",
        clips_count=len(delivered_summaries),
        total_duration_ms=sum(c.duration_ms for c in delivered_summaries),
        clips=tuple(delivered_summaries),
        reconciled=False,
        total_cost_usd=round(sum(call.cost_usd_estimate for call in billed_calls), 6),
        items=tuple(final_records),
    )
    manifest_path = work_dir / "episode.json"
    manifest.write_json(manifest_path)

    if delivered_summaries or not manifest.failed_items:
        reconcile_episode_manifest(manifest, work_dir, fps=fps)
        manifest = replace(manifest, reconciled=True)
        manifest.write_json(manifest_path)

    updated_run = replace(
        run,
        episode_manifest=manifest,
        editorial=None,
        billed_calls=tuple(billed_calls),
    )
    if first_rendered is not None:
        updated_run = replace(
            updated_run,
            clip=first_rendered[0],
            render=first_rendered[1],
        )
    return updated_run


def _unresolved_transcript_failure(transcript: RawTranscript) -> StageSkipped | None:
    if not transcript.unaligned and not transcript.rejected_validator_corrections:
        return None
    first = (
        transcript.unaligned[0]
        if transcript.unaligned
        else transcript.rejected_validator_corrections[0]
    )
    return StageSkipped(
        stage="transcript",
        reason=_safe_exception_text(
            f"canonical ASR refused: {len(transcript.unaligned)} unaligned speech regions, "
            f"{len(transcript.rejected_validator_corrections)} rejected validator corrections; "
            f"first recorded failure at {first.start_ms}..{first.end_ms} ms: {first.reason}",
            budget=1_024,
        ),
        blocked_by=("complete canonical ASR and successful selected corrections",),
    )


def _copy_file_atomic(source: Path, destination: Path) -> None:
    """Copy a delivered artifact cleanly via a sibling temp file + fsync + replace."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    try:
        with source.open("rb") as src_stream, staging.open("wb") as dst_stream:
            shutil.copyfileobj(src_stream, dst_stream, 1024 * 1024)
            dst_stream.flush()
            os.fsync(dst_stream.fileno())
        staging.replace(destination)
    except OSError:
        staging.unlink(missing_ok=True)
        raise


def _export_output_dir(work_dir: Path, run: PipelineRun, output_dir: Path) -> None:
    """Export delivered clip .mp4 files and .mp4.measured.json sidecars into output_dir (A2)."""
    manifest = run.episode_manifest
    if manifest is not None and manifest.clips:
        output_dir.mkdir(parents=True, exist_ok=True)
        for clip_sum in manifest.clips:
            bundle_dir = work_dir / clip_sum.delivery_dir
            mp4_src = bundle_dir / f"{clip_sum.clip_id}.mp4"
            if mp4_src.is_file():
                _copy_file_atomic(mp4_src, output_dir / f"{clip_sum.clip_id}.mp4")
            measured_src = bundle_dir / f"{clip_sum.clip_id}.measured.json"
            if measured_src.is_file():
                _copy_file_atomic(
                    measured_src, output_dir / f"{clip_sum.clip_id}.mp4.measured.json"
                )
            cover_src = bundle_dir / f"{clip_sum.clip_id}.cover.png"
            if cover_src.is_file():
                _copy_file_atomic(cover_src, output_dir / f"{clip_sum.clip_id}.cover.png")
            sheet_src = bundle_dir / f"{clip_sum.clip_id}.contact-sheet.jpg"
            if sheet_src.is_file():
                _copy_file_atomic(sheet_src, output_dir / f"{clip_sum.clip_id}.contact-sheet.jpg")
        return
    if (
        run.delivery is not None
        and not isinstance(run.delivery, StageSkipped)
        and run.render is not None
        and not isinstance(run.render, StageSkipped)
        and run.clip is not None
    ):
        mp4_src = Path(run.render.path)
        if mp4_src.is_file():
            _copy_file_atomic(mp4_src, output_dir / f"{run.clip.clip_id}.mp4")
        measured_src = Path(run.delivery.measured_path)
        if measured_src.is_file():
            _copy_file_atomic(measured_src, output_dir / f"{run.clip.clip_id}.mp4.measured.json")
        sheet_src = mp4_src.with_name(f"{run.clip.clip_id}.contact-sheet.jpg")
        if sheet_src.is_file():
            _copy_file_atomic(sheet_src, output_dir / f"{run.clip.clip_id}.contact-sheet.jpg")


def _run_pipeline_impl(
    source: Path,
    work_dir: Path,
    media_id: str | None = None,
    transcript: RawTranscript | None = None,
    asr: CanonicalTranscriptProducer | None = None,
    diarizer: Diarizer | None = None,
    select_sentences: tuple[int, ...] = (),
    qc: Qc | None = None,
    verdict: JudgeVerdict | None = None,
    discover: Callable[[NormalizedTranscript], Sequence[Candidate]] | None = None,
    read_scenes: VideoUnderstanding | None = None,
    visual_composer: VisualComposer | None = None,
    visual_query: str | None = None,
    judge: EditorialJudge | None = None,
    screener: CandidateScreener | str | None = None,
    temporal_grounder: TemporalGrounder | None = None,
    subject_tracker: SubjectTracker | None = None,
    auto_select: bool = False,
    judge_top_n: int = 1,
    min_clip_ms: int = MIN_CANDIDATE_SPAN_MS,
    visual_fps: float | None = None,
    visual_max_frames: int = MAX_FRAMES_PER_WINDOW,
    ffmpeg: Path | None = None,
    on_event: EventSink = discard,
    speaker_tracker: SpeakerSubjectTracker | None = None,
    profile: str = "default",
    first_frame_gate: bool = False,
    min_face_share: float | None = None,
    eased_push: bool = False,
    visual_variety: bool = False,
    content_type: ContentType | str | None = None,
    silence_threshold_ms: int = 0,
    silence_target_gap_ms: int = 150,
    excise_fillers: bool = True,
    filler_tokens: Collection[str] | None = None,
    two_person_split: str = "auto",
    brand_kit: BrandKit | None = None,
    caption_style: CaptionStyle | str | None = None,
    keyword_emphasis: bool = True,
    visual_nonverbal: bool = False,
    hook_banner: HookBannerConfig | bool | None = None,
    hook_text: str | None = None,
    music_bed_path: Path | str | None = None,
    music_ducking_volume: float = 0.25,
    assemble: bool = False,
    b_roll: Sequence[BRollItem] | str | Path | None = None,
    config: EffectiveConfiguration | None = None,
    max_clips: int | None = None,
    min_separation_ms: int = DEFAULT_MIN_SEPARATION_MS,
    max_text_similarity: float = DEFAULT_MAX_TEXT_SIMILARITY,
    episode_id: str | None = None,
    ingest_threads: int = 1,
    clip_asr: CanonicalTranscriptProducer | None = None,
    clip_asr_pad_ms: int = CLIP_ASR_DEFAULT_PAD_MS,
    topic_candidates: bool = False,
    pairwise_comparator: PairwiseComparator | None = None,
    encoder: Encoder | str = Encoder.X264,
    non_face_layout: str = "fail",
    polish_captions: bool = False,
    condense: bool = False,
    cold_open: bool = False,
) -> PipelineRun:
    """Internal pipeline execution wrapped by ``run_pipeline`` for timings and exports."""
    if not source.exists():
        raise FileNotFoundError(f"no media at {source}")
    if non_face_layout not in ("fail", "blurred_fill"):
        raise ValueError(
            f"invalid non_face_layout {non_face_layout!r}; expected 'fail' or 'blurred_fill'"
        )
    if read_scenes is not None:
        raise ValueError(
            "unranked read_scenes injection is not a valid Path B producer; use VisualComposer "
            "so Qwen retrieval/reranking bounds the scenes sent to VideoChat3"
        )

    if brand_kit is not None:
        brand_kit.assert_valid()

    if config is None:
        config = resolve_effective_configuration(
            content_type=content_type,
            caption_style=caption_style,
            min_clip_ms=min_clip_ms,
            eased_push=eased_push,
            silence_threshold_ms=silence_threshold_ms,
            silence_target_gap_ms=silence_target_gap_ms,
            excise_fillers=excise_fillers,
            two_person_split=two_person_split,
            hook_banner=bool(hook_banner) if hook_banner is not None else None,
            keyword_emphasis=keyword_emphasis,
            brand_kit=(
                brand_kit.logo_path.as_posix() if (brand_kit and brand_kit.logo_path) else None
            ),
            work_dir=work_dir,
        )

    resolved_caption_style: CaptionStyle = config.caption_style
    min_clip_ms = config.min_clip_ms
    silence_threshold_ms = config.silence_threshold_ms
    silence_target_gap_ms = config.silence_target_gap_ms
    excise_fillers = config.excise_fillers
    two_person_split = config.two_person_split
    if hook_banner is None:
        hook_banner = config.hook_banner

    resolved_screener: CandidateScreener | None = (
        get_screener(screener) if isinstance(screener, str) else screener
    )

    if profile == "production" and not assemble:
        assemble = True

    if max_clips is not None:
        if not select_sentences and not auto_select:
            auto_select = True
        if judge_top_n == 1:
            judge_top_n = max(DEFAULT_JUDGE_TOP_N, max_clips * 2)

    resolved_b_roll: tuple[BRollItem, ...] = ()
    if b_roll is not None:
        if isinstance(b_roll, str | Path):
            b_path = Path(b_roll)
            if b_path.is_file() and b_path.suffix.lower() == ".json":
                try:
                    b_data = json.loads(b_path.read_text(encoding="utf-8"))
                    if isinstance(b_data, list):
                        items_list = []
                        for item in b_data:
                            if isinstance(item, dict):
                                items_list.append(
                                    BRollItem(
                                        path=Path(item["path"]),
                                        start_ms=int(item.get("start_ms", 1000)),
                                        duration_ms=int(item.get("duration_ms", 2500)),
                                        position=str(item.get("position", "upper")),
                                        width=int(item.get("width", 920)),
                                    )
                                )
                        resolved_b_roll = tuple(items_list)
                except Exception as exc:
                    raise ValueError(f"invalid b-roll JSON file {b_path}: {exc}") from exc
            elif b_path.is_file():
                resolved_b_roll = (BRollItem(path=b_path, start_ms=1000, duration_ms=2500),)
            else:
                try:
                    b_data = json.loads(str(b_roll))
                    if isinstance(b_data, list):
                        items_list = []
                        for item in b_data:
                            if isinstance(item, dict):
                                items_list.append(
                                    BRollItem(
                                        path=Path(item["path"]),
                                        start_ms=int(item.get("start_ms", 1000)),
                                        duration_ms=int(item.get("duration_ms", 2500)),
                                        position=str(item.get("position", "upper")),
                                        width=int(item.get("width", 920)),
                                    )
                                )
                        resolved_b_roll = tuple(items_list)
                    else:
                        raise ValueError("b-roll inline JSON must be a list of objects")
                except Exception as exc:
                    raise ValueError(f"unrecognized b-roll input: {b_roll}") from exc
        else:
            resolved_b_roll = tuple(b_roll)

    identifier = validate_media_id(media_id or source.stem)
    if transcript is not None and transcript.media_id != identifier:
        raise ValueError(
            f"transcript media_id {transcript.media_id!r} is not {identifier!r}. A transcript "
            f"of another episode would render a clip whose captions are fiction."
        )

    work_dir.mkdir(parents=True, exist_ok=True)
    log = RunEventLog(identifier, on_event)
    billed_calls: list[BilledCall] = []

    # --- §3 Stage 0 ----------------------------------------------------------------------
    log.started("ingest")
    source_sha = _file_digest(source)
    try:
        cache = IngestCache(source, work_dir, identifier, source_sha, ffmpeg)
        ingested = cache.load()
        if ingested is None:
            if cache.reason is not None:
                log.started("ingest_cache_reuse")
                retained = cache.preserve()
                cache.invalidate_extractions()
                log.finished(
                    "ingest_cache_reuse",
                    f"{cache.reason}; preserved at {retained.relative_to(cache.work_dir)}; "
                    "fresh ingest required",
                )
            ingested = (
                ingest(
                    source,
                    work_dir / "stage0",
                    media_id=identifier,
                    ffmpeg=cache.ffmpeg,
                    threads=ingest_threads,
                )
                if ingest_threads != 1
                else ingest(source, work_dir / "stage0", media_id=identifier, ffmpeg=cache.ffmpeg)
            )
            cache.save(ingested)
            log.finished("ingest")
        else:
            log.finished("ingest", "resumed from checkpoint")
    except (IngestError, OSError) as exc:
        return _ingest_failure_run(identifier, source, work_dir, exc)

    if transcript is not None:
        if transcript.media_sha256 is None:
            raise ValueError(
                "supplied transcript has no source-media SHA-256; this legacy artifact cannot be "
                "matched to this source video's bytes. Regenerate it from this media."
            )
        if transcript.media_sha256 != ingested.source_sha256:
            raise ValueError(
                f"supplied transcript was created for source media SHA-256 "
                f"{transcript.media_sha256}, "
                f"but {source} hashes to {ingested.source_sha256}"
            )

    diarization_stage: StageSkipped | None = _STAGE_0_DIARIZATION
    if diarizer is not None:
        if ingested.diarization is not None:
            diarization_stage = None
        else:
            try:
                ingested = attach_diarization(ingested, diarizer)
            except DiarizationUnavailable as exc:
                diarization_stage = _operational_failure(
                    "diarization", "Stage 0 diarization runtime", exc
                )
            else:
                diarization_stage = None
                # The base cache has no diarizer weight binding; keep current turns in the run.

    log.started("transcript")
    asr_failure: StageSkipped | None = None
    audio_digest: str | None = None
    producer_id: str | None = None
    admission_policy: str | None = None
    if transcript is None and asr is not None:
        # Before the 1,547 s, not after it. `TranscriptStore` was only consulted once Stage 1 had
        # already run, so a second run over the same work directory transcribed 545 segments
        # again — and if the second pass differed by one character, invariant #1's immutability
        # guard refused *after* the full spend. D-071's lesson one stage over. D-136.
        audio_digest = _file_digest(Path(ingested.audio_path))
        # The producer's own identity (class + weights) is part of the key: a test double or
        # base model transcript must never be reused by a champion run. D-136.
        producer_id, admission_policy = _asr_cache_identity(asr)
        reused = TranscriptStore(work_dir / "transcripts").reusable_raw(
            identifier,
            audio_digest,
            producer_id,
            ingested.source_sha256,
            admission_policy=admission_policy,
        )
        transcript = reused
        if transcript is None:
            try:
                transcript = asr.transcribe(
                    identifier,
                    Path(ingested.audio_path),
                    ingested.speech,
                    work_dir / "stage1",
                    ffmpeg,
                )
            except RuntimeError as exc:
                asr_failure = _operational_failure("transcript", "canonical ASR runtime", exc)
        if transcript is not None and transcript.media_id != identifier:
            raise ValueError(
                f"canonical ASR returned media_id {transcript.media_id!r} for {identifier!r}"
            )
        if transcript is not None:
            if transcript.media_sha256 is None:
                transcript = replace(transcript, media_sha256=ingested.source_sha256)
            elif transcript.media_sha256 != ingested.source_sha256:
                raise ValueError(
                    "canonical ASR returned a transcript bound to media SHA-256 "
                    f"{transcript.media_sha256}, not {ingested.source_sha256}"
                )

    # --- §3 Stage 2 (visual half, the part that needs no weights) --------------------------
    # "one embedding per scene … ~1 fps with a maximum of 64 frames, so segment before
    # embedding". The segmenting is arithmetic over the cuts Stage 0 just found on this video,
    # so it runs now and is real; only the embedding itself waits on the model.
    known_transcript_failure = (
        _unresolved_transcript_failure(transcript) if transcript is not None else None
    )
    windows: tuple[SceneWindow, ...] = ()
    if asr_failure is None and known_transcript_failure is None:
        log.started("visual_windows")
        effective_visual_fps = (
            visual_fps
            if visual_fps is not None
            else (DECLARED_SAMPLING_FPS if visual_composer is not None else REFERENCE_FPS)
        )
        windows = plan_scene_windows(
            identifier,
            ingested.duration_ms,
            ingested.shot_cuts_ms,
            fps=effective_visual_fps,
            max_frames=visual_max_frames,
        )
        log.finished("visual_windows")

    run = PipelineRun(
        media_id=identifier,
        source=str(source),
        work_dir=str(work_dir),
        ingest=ingested,
        diarization=diarization_stage,
        transcript=_STAGE_1_ASR,
        index=_not_reached("index", "a transcript"),
        visual_windows=windows,
        visual_index=_STAGE_2_VISUAL,
        discovery=_STAGE_3_DISCOVERY,
        editorial=None if verdict is not None else _STAGE_4_JUDGE,
        boundary=_not_reached("boundary", "complete selected sentences"),
        render=_not_reached("render", "a judged boundary and QC pass"),
        delivery=_not_reached("delivery", "a successful render"),
        config=config,
    )
    if asr_failure is not None:
        log.finished("transcript", asr_failure.reason)
        return replace(run, transcript=asr_failure)
    if transcript is None:
        log.finished("transcript", _STAGE_1_ASR.reason)
        return run

    # Before anything persists it. `--transcript` and `--omni-asr` both land here, so one
    # check covers both routes, and it runs before `write_raw` because Kurdish invariant #1
    # makes the canonical transcript write-once — a wrong-language transcript committed to the
    # store would have to be deleted by hand before the media could be run again.
    try:
        assert_kurdish_transcript(transcript)
    except NotKurdish as exc:
        log.finished("transcript", str(exc))
        return replace(
            run,
            transcript=StageSkipped(
                stage="transcript",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("Sorani Kurdish source audio",),
            ),
        )

    # --- §3 Stage 1 (supplied) + §4.1 -----------------------------------------------------
    store = TranscriptStore(work_dir / "transcripts")
    try:
        store.write_raw(
            transcript,
            audio_sha256=audio_digest,
            producer=producer_id,
            admission_policy=admission_policy,
        )
    except RawTranscriptImmutable:
        # Invariant #1: the canonical transcript is never rewritten. A second run over the
        # same work directory reads what is already there rather than overwriting it.
        stored = store.read_raw(identifier)
        if stored != transcript:
            raise RawTranscriptImmutable(
                f"{store.raw_path(identifier)} already contains a different canonical "
                "transcript. Reusing it would silently ignore the newly supplied words; use "
                "a new work directory or media_id."
            ) from None
        transcript = stored
    store.verify_raw_integrity(identifier)
    run = replace(
        run,
        transcript_gaps=transcript.unaligned,
        rejected_validator_corrections=transcript.rejected_validator_corrections,
        escalation=select_for_validation(scores_from_transcript(transcript)),
        raw_diagnostics=transcript,
    )
    if known_transcript_failure is not None:
        log.finished("transcript", known_transcript_failure.reason)
        return replace(run, transcript=known_transcript_failure)
    # Stamp the norm with the digest of the raw *file* — the same value `verify_raw_integrity`
    # checked one line above — so the link survives a later release adding a transcript field.
    normalized = normalize_transcript(transcript, source_sha256=store.raw_digest(identifier))
    store.write_norm(normalized)
    log.finished("transcript")
    save_stage_checkpoint(
        work_dir,
        "stage1_transcript",
        {"media_id": identifier, "source_sha256": ingested.source_sha256},
        metadata={"words": len(transcript.words)},
    )

    # --- §4.2 sentence segmentation, against this run's own VAD ---------------------------
    log.started("sentences")
    vad_pauses = _pauses_between(ingested)
    sentences = segment_sentences(transcript.words, vad_pauses=vad_pauses)
    log.finished("sentences")

    # --- §3 Stage 2 (text half) -----------------------------------------------------------
    log.started("index")
    # BM25 ranks passages, not a one-document episode. On the measured 38-minute transcript,
    # the old shape returned one 38.6-minute hit for every query; sentence documents produce
    # bounded windows and term rarity across 186 documents (D-164).
    index = Bm25Index.from_sentences(sentences, normalized)
    log.finished("index")
    save_stage_checkpoint(
        work_dir,
        "stage2_index",
        {"sentences": str(len(sentences))},
        metadata={"media_id": identifier},
    )

    run = replace(run, transcript=normalized, index=index, sentences=sentences)

    select_sentences, selected, selected_anchors, assembly_spans = _prepare_selection(
        transcript, sentences, select_sentences, allow_assembly=assemble
    )
    # Before Stage 2/3 touch the GPU and before Stage 4 is billed. Deliberately after
    # `_prepare_selection`, so a selection naming a sentence that does not exist is still
    # reported as that error rather than as a collision.
    _assert_no_existing_artifacts(work_dir, identifier, select_sentences)

    # --- §3 Stage 3, both paths -------------------------------------------------------------
    log.started("discovery")
    merged: tuple[MergedCandidate, ...] = ()
    visual_result: VisualDiscoveryResult | None = None
    visual_skipped: StageSkipped | None = None
    visual_query_source: str | None = None
    discovery_skipped: StageSkipped | None = None
    audio_metrics: tuple[SentenceAudioMetrics, ...] | None = _compute_sentence_audio_metrics(
        ingested, sentences
    )
    if discover is not None or topic_candidates or visual_composer is not None:
        verbal: tuple[Candidate, ...] = ()
        if discover is not None:
            try:
                discover_params = signature(discover).parameters
                discover_kwargs: dict[str, Any] = {}
                if "sentences" in discover_params:
                    discover_kwargs["sentences"] = sentences
                if "audio_metrics" in discover_params and audio_metrics is not None:
                    discover_kwargs["audio_metrics"] = audio_metrics
                if discover_kwargs:
                    verbal = tuple(cast(Any, discover)(normalized, **discover_kwargs))
                else:
                    verbal = tuple(discover(normalized))
                call = getattr(discover, "last_billed_call", None) or getattr(
                    getattr(discover, "__self__", None), "last_billed_call", None
                )
                if isinstance(call, BilledCall):
                    billed_calls.append(call)
                    log.billed(
                        stage=call.stage,
                        model=call.model,
                        tokens=call.tokens,
                        cost_usd_estimate=call.cost_usd_estimate,
                        candidate_id=call.candidate_id,
                    )
            except (GeminiUnavailable, JudgeUnusable, NotRoutable, RequestTooLarge) as exc:
                discovery_skipped = _operational_failure(
                    "discovery", "Path A discovery runtime", exc
                )
        if topic_candidates:
            topic_verbal = discover_topics(
                normalized,
                sentences=sentences,
                audio_metrics=audio_metrics,
            )
            verbal = combine_verbal_candidates(verbal, topic_verbal)
        # Path B usually has no composed producer here, and §3 is explicit that
        # a one-sided union is correct rather than degraded: candidates from *either* path
        # proceed, and a verbal-only moment is the case the dual path exists to protect. When
        # a composer *is* supplied it retrieves and reranks before reading any scene.
        visual_candidates_tuple: tuple[Candidate, ...] = ()
        # Reported only inside Stage 3, because outside it the visual index is genuinely never
        # reached — the discovery skip below is the whole explanation, and a second event
        # repeating it would suggest two independent stages declined.
        log.started("visual_index")
        if visual_composer is not None:
            query_with_source = _visual_retrieval_query(
                normalized, verbal, visual_query, nonverbal=visual_nonverbal
            )
            if query_with_source is None:
                visual_skipped = StageSkipped(
                    stage="visual_index",
                    reason=(
                        "Path B requires --visual-query or a Path A candidate whose aligned "
                        "transcript slice can scope retrieval; refusing the whole episode "
                        "transcript because the measured fallback exhausted GPU memory"
                    ),
                    blocked_by=("a retrieval query",),
                )
            else:
                query, visual_query_source = query_with_source
                _assert_source_unchanged(source, ingested.source_sha256, "Path B visual retrieval")
                try:
                    visual_result = visual_composer.discover(
                        source,
                        run.visual_windows,
                        query,
                        work_dir / "visual",
                        media_id=identifier,
                        ffmpeg=ffmpeg,
                    )
                except VisualPipelineError as exc:
                    visual_skipped = StageSkipped(
                        stage="visual_index",
                        reason=_safe_exception_text(str(exc), budget=1_024),
                        blocked_by=("visual retrieval refused this media",),
                    )
                else:
                    visual_candidates_tuple = visual_result.candidates
                _assert_source_unchanged(
                    source, ingested.source_sha256, "Path B visual retrieval completion"
                )
            log.finished("visual_index", visual_skipped.reason if visual_skipped else None)
        else:
            log.finished("visual_index", _STAGE_2_VISUAL.reason)
        merged = merge_candidates(list(verbal), list(visual_candidates_tuple))
        run = replace(
            run,
            discovery=discovery_skipped or (None if merged else _STAGE_3_NOTHING_FOUND),
            candidates=merged,
            visual_index=visual_result or visual_skipped or _STAGE_2_VISUAL,
            visual_query_source=visual_query_source,
            billed_calls=tuple(billed_calls),
        )
        log.finished("discovery", None if merged else _STAGE_3_NOTHING_FOUND.reason)
        if merged:
            save_stage_checkpoint(
                work_dir,
                "stage3_discovery",
                {"candidates": str(len(merged))},
                metadata={"top_candidate": merged[0].candidate_id},
            )
    else:
        log.finished("discovery", _STAGE_3_DISCOVERY.reason)

    judge_plans: tuple[tuple[MergedCandidate, tuple[int, ...]], ...] = ()
    allow_padding = not assemble and profile != "production"
    if auto_select and not select_sentences and merged:
        # Up to `judge_top_n` of them, not one. Stage 4 judged the best-ranked survivor and the
        # run lived or died on that single sample: measured twice on real episodes, 26
        # candidates and 18 candidates, one judged each time, hook 0.20 both times.
        # `_candidate_priority` orders by discovery rank and knows nothing about editorial
        # quality, so nothing established rank #1 was the *best* candidate.
        if resolved_screener is not None:
            all_plans = _judgeable_plans(
                merged, sentences, len(merged), min_clip_ms, allow_padding=allow_padding
            )
            if all_plans:
                candidate_pairs = [
                    (cand, _candidate_slice_text(normalized, cand.in_ms, cand.out_ms))
                    for cand, _ in all_plans
                ]
                screened = resolved_screener.screen(candidate_pairs, top_k=judge_top_n)
                ordered_plans: list[tuple[MergedCandidate, tuple[int, ...]]] = []
                for s in screened:
                    for cand, run_indices in all_plans:
                        if cand.candidate_id == s.candidate_id:
                            ordered_plans.append((cand, run_indices))
                            break
                judge_plans = tuple(ordered_plans)
        else:
            judge_plans = _judgeable_plans(
                merged, sentences, judge_top_n, min_clip_ms, allow_padding=allow_padding
            )
        automatic = judge_plans[0][1] if judge_plans else ()
        if not automatic:
            # `--auto-select` ran, examined every candidate and chose nothing. Reported as a
            # skip naming the measurement, because the downstream skip says only "complete
            # selected sentences was not available" — the symptom, not the cause — and an
            # operator reading that goes looking for a broken selector. The cause is arithmetic
            # between two numbers this run already has, and neither is a defect.
            #
            # Measured on the real 38-minute file with the champion transcript: 7 candidates
            # spanning 3.48–3.96 s, 184 complete sentences running 0.41–102.52 s with a median
            # of 6.72 s, and **0** wholly inside any candidate. The window ceiling is
            # `max_frames / fps`, so this machine's 8-frame limit (`BLOCKED.md` #17) at the
            # declared 2.0 fps yields a 4 s retrieval unit against §3's 32 s. D-185.
            run = replace(
                run,
                boundary=_nothing_fits_a_candidate(
                    merged, sentences, min_clip_ms, allow_padding=allow_padding
                ),
            )
        select_sentences, selected, selected_anchors, assembly_spans = _prepare_selection(
            transcript, sentences, automatic, allow_assembly=assemble
        )
        if not select_sentences:
            # The survivor exists, but none of it can become a sentence-complete clip. Stop
            # before extracting source pixels or making the billed Stage 4 call: a verdict for
            # footage the automatic path already knows it cannot cut has no downstream use.
            if max_clips is not None:
                is_review = qc is None or not qc.human_reviewed
                return _run_episode_delivery(
                    source=source,
                    work_dir=work_dir,
                    identifier=identifier,
                    run=run,
                    ingested=ingested,
                    normalized=normalized,
                    transcript=transcript,
                    sentences=sentences,
                    judged_candidates=[],
                    billed_calls=billed_calls,
                    max_clips=max_clips,
                    min_separation_ms=min_separation_ms,
                    max_text_similarity=max_text_similarity,
                    episode_id=episode_id,
                    ffmpeg=ffmpeg,
                    profile=profile,
                    is_review_render=is_review,
                    brand_kit=brand_kit,
                    subject_tracker=subject_tracker,
                    speaker_tracker=speaker_tracker,
                    temporal_grounder=temporal_grounder,
                    first_frame_gate=first_frame_gate,
                    min_face_share=min_face_share,
                    eased_push=eased_push,
                    two_person_split=two_person_split,
                    silence_threshold_ms=silence_threshold_ms,
                    silence_target_gap_ms=silence_target_gap_ms,
                    excise_fillers=excise_fillers,
                    filler_tokens=filler_tokens,
                    resolved_caption_style=resolved_caption_style,
                    keyword_emphasis=keyword_emphasis,
                    music_bed_path=music_bed_path,
                    music_ducking_volume=music_ducking_volume,
                    assemble=assemble,
                    config=config,
                    visual_windows=windows,
                    log=log,
                    b_roll=resolved_b_roll,
                    encoder=encoder,
                    non_face_layout=non_face_layout,
                    polish_captions=polish_captions,
                    polish_client=_resolve_polish_client(judge),
                    audio_metrics=audio_metrics,
                    condense=condense,
                    cold_open=cold_open,
                )
            return replace(
                run,
                editorial=StageSkipped(
                    stage="editorial",
                    reason=(
                        "automatic selection found no complete contiguous sentence inside any "
                        "Stage 3 survivor, so Stage 4 was not called"
                    ),
                    blocked_by=("complete sentence anchors",),
                ),
            )
        # `--auto-select` only knows which sentences it wants once Stage 3 has ranked
        # candidates, so this is the first moment the artifact names exist in that mode. Still
        # ahead of the billed Stage 4 call below.
        _assert_no_existing_artifacts(work_dir, identifier, select_sentences)

    # The survivor is chosen once, here, rather than again inside Stage 4. §5 makes rejection a
    # first-class outcome — "that set is your only measure of recall" — and a candidate ruled out
    # by two decisions would otherwise be recorded twice and counted twice. Choosing in one place
    # also means the record exists on a run whose Stage 4 is blocked, which is every run on this
    # machine until `BLOCKED.md` #3 clears.
    selected_candidate: MergedCandidate | None = None
    if judge_plans:
        # Already chosen, and already grown. Searching `merged` for a candidate *containing*
        # the selected span would fail by construction here: the span was grown outward past
        # the seed on purpose, so the seed no longer contains it.
        selected_candidate = judge_plans[0][0]
    elif merged and selected_anchors is not None:
        selected_candidate = _candidate_for_judging(merged, selected_anchors)
    elif merged and judge is not None and not selected:
        selected_candidate = _candidate_for_judging(merged, None)
    if selected_candidate is not None:
        run = replace(
            run,
            rejected=_rejected_candidates(
                merged,
                selected_candidate,
                sentences,
                selected_anchors,
                min_clip_ms,
                allow_padding=allow_padding,
            ),
        )

    # --- §3 Stage 4 -----------------------------------------------------------------------
    log.started("editorial")
    judged_candidates: list[tuple[MergedCandidate, tuple[int, ...], JudgeVerdict]] = []
    active_comparator: PairwiseComparator | None = pairwise_comparator
    if active_comparator is None and judge is not None and isinstance(judge, StructuredJsonClient):
        active_comparator = GeminiPairwiseJudge(judge)
    if judge is not None and merged and (not selected or selected_anchors is not None):
        assert selected_candidate is not None, "Stage 4's condition implies a chosen survivor"
        # One span when the operator named sentences explicitly; up to N when the automatic
        # path ranked candidates. `--sentences` is a decision already made, and re-ranking it
        # against other candidates would judge footage the operator did not ask for.
        to_judge: tuple[tuple[MergedCandidate, tuple[int, int] | None], ...] = (
            tuple(
                (candidate, anchors_for(tuple(sentences[i] for i in run)))
                for candidate, run in judge_plans
            )
            if judge_plans
            else ((selected_candidate, selected_anchors),)
        )
        for candidate, anchors in to_judge:
            request_candidate = (
                replace(candidate, in_ms=anchors[0], out_ms=anchors[1])
                if anchors is not None
                else candidate
            )
            component = _candidate_work_component(request_candidate.candidate_id)
            _assert_source_unchanged(source, ingested.source_sha256, "Stage 4 keyframe extraction")
            try:
                judge_frames = (
                    extract_judge_frames(
                        source,
                        request_candidate.in_ms,
                        request_candidate.out_ms,
                        work_dir / "stage4" / component,
                        ffmpeg=ffmpeg,
                    )
                    if getattr(judge, "requires_keyframes", False)
                    else ()
                )
            except KeyframeError as exc:
                if judged_candidates:
                    # Later candidates are a bonus, not a dependency. One that cannot be framed
                    # must not discard verdicts already paid for.
                    break
                return replace(
                    run,
                    editorial=_operational_failure("editorial", "Stage 4 keyframe extraction", exc),
                )
            _assert_source_unchanged(
                source, ingested.source_sha256, "Stage 4 keyframe extraction completion"
            )
            request = JudgeRequest.for_survivor(
                request_candidate,
                text_ckb=_candidate_slice_text(
                    normalized, request_candidate.in_ms, request_candidate.out_ms
                ),
                keyframes=judge_frames,
            )
            try:
                if hasattr(judge, "judge_with_count"):
                    counted, judged = judge.judge_with_count(request)
                    call = BilledCall(
                        model=judge.model_id,
                        tokens=counted,
                        cost_usd_estimate=estimate_cost_usd(counted),
                        stage="editorial",
                        candidate_id=request_candidate.candidate_id,
                    )
                else:
                    judged = judge.judge(request)
                    call = getattr(judge, "last_billed_call", None)
                    if not isinstance(call, BilledCall):
                        tokens = request.tokens or 0
                        call = BilledCall(
                            model=getattr(judge, "model_id", KURDISH_EDITORIAL_JUDGE),
                            tokens=tokens,
                            cost_usd_estimate=estimate_cost_usd(tokens) if tokens else 0.0,
                            stage="editorial",
                            candidate_id=request_candidate.candidate_id,
                        )
                billed_calls.append(call)
                log.billed(
                    stage=call.stage,
                    model=call.model,
                    tokens=call.tokens,
                    cost_usd_estimate=call.cost_usd_estimate,
                    candidate_id=call.candidate_id,
                )
            except (GeminiUnavailable, JudgeUnusable, NotRoutable, RequestTooLarge) as exc:
                if judged_candidates:
                    break
                return replace(
                    run,
                    editorial=_operational_failure("editorial", "Stage 4 judge runtime", exc),
                    billed_calls=tuple(billed_calls),
                )
            _assert_verdict_matches_request(judged, request)
            if judged.sv6d is None and candidate.sv6d is not None:
                judged = replace(judged, sv6d=candidate.sv6d)
            # Persisted before anything decides whether to keep it. §2's gate can refuse the
            # render, and a refused render used to take the billed verdict with it.
            _persist_verdict(work_dir, request_candidate.candidate_id, judged)
            selection_for_candidate = next(
                (run for plan_candidate, run in judge_plans if plan_candidate is candidate),
                select_sentences,
            )
            judged_candidates.append((candidate, tuple(selection_for_candidate), judged))
        if judged_candidates:
            shippable = [item for item in judged_candidates if _verdict_is_shippable(item[2])]
            if not shippable:
                # Not an error and not a silent pass: the judge answered, and the answer was no.
                if max_clips is not None:
                    is_review = qc is None or not qc.human_reviewed
                    return _run_episode_delivery(
                        source=source,
                        work_dir=work_dir,
                        identifier=identifier,
                        run=run,
                        ingested=ingested,
                        normalized=normalized,
                        transcript=transcript,
                        sentences=sentences,
                        judged_candidates=judged_candidates,
                        billed_calls=billed_calls,
                        max_clips=max_clips,
                        min_separation_ms=min_separation_ms,
                        max_text_similarity=max_text_similarity,
                        episode_id=episode_id,
                        ffmpeg=ffmpeg,
                        profile=profile,
                        is_review_render=is_review,
                        brand_kit=brand_kit,
                        subject_tracker=subject_tracker,
                        speaker_tracker=speaker_tracker,
                        temporal_grounder=temporal_grounder,
                        first_frame_gate=first_frame_gate,
                        min_face_share=min_face_share,
                        eased_push=eased_push,
                        two_person_split=two_person_split,
                        silence_threshold_ms=silence_threshold_ms,
                        silence_target_gap_ms=silence_target_gap_ms,
                        excise_fillers=excise_fillers,
                        filler_tokens=filler_tokens,
                        resolved_caption_style=resolved_caption_style,
                        keyword_emphasis=keyword_emphasis,
                        music_bed_path=music_bed_path,
                        music_ducking_volume=music_ducking_volume,
                        assemble=assemble,
                        config=config,
                        visual_windows=windows,
                        log=log,
                        b_roll=resolved_b_roll,
                        clip_asr=clip_asr,
                        clip_asr_pad_ms=clip_asr_pad_ms,
                        vad_pauses=vad_pauses,
                        pairwise_comparator=active_comparator,
                        encoder=encoder,
                        non_face_layout=non_face_layout,
                        polish_captions=polish_captions,
                        polish_client=_resolve_polish_client(judge),
                        audio_metrics=audio_metrics,
                        condense=condense,
                        cold_open=cold_open,
                    )
                return replace(
                    run,
                    editorial=StageSkipped(
                        stage="editorial",
                        reason=_no_shippable_verdict_reason(judged_candidates),
                        blocked_by=("§2 editorial thresholds",),
                    ),
                    billed_calls=tuple(billed_calls),
                )

            win_rates: dict[str, float] = {}
            buchholz: dict[str, float] = {}
            if max_clips is None and len(shippable) >= 2 and active_comparator is not None:
                pairwise_matches: list[PairwiseMatch] = []
                candidate_texts = {
                    verd.candidate_id: _candidate_slice_text(normalized, cand.in_ms, cand.out_ms)
                    for cand, _win, verd in shippable
                }
                try:
                    pairwise_rank_verdicts(
                        [item[2] for item in shippable],
                        comparator=active_comparator,
                        candidate_texts=candidate_texts,
                        require_eligible=True,
                        matches_out=pairwise_matches,
                    )
                except (GeminiUnavailable, JudgeUnusable, NotRoutable, RequestTooLarge) as exc:
                    _record_pairwise_billed_calls(pairwise_matches, billed_calls, log)
                    return replace(
                        run,
                        editorial=_operational_failure(
                            "editorial", "Stage 4 pairwise ranking", exc
                        ),
                        billed_calls=tuple(billed_calls),
                    )
                _record_pairwise_billed_calls(pairwise_matches, billed_calls, log)
                ship_ids = [item[2].candidate_id for item in shippable]
                win_rates, buchholz = _pairwise_standings(ship_ids, pairwise_matches)

            def _shippable_sort_key(
                item: tuple[MergedCandidate, tuple[int, ...], JudgeVerdict],
            ) -> tuple[float, float, tuple[float, float, float, float, bool, int], float]:
                cand, _winning, verd = item
                variety = (
                    calculate_visual_variety(cand.span, ingested.shot_cuts_ms)
                    if visual_variety
                    else 0.0
                )
                return (
                    win_rates.get(verd.candidate_id, 0.0),
                    buchholz.get(verd.candidate_id, 0.0),
                    _unweighted_tiebreak(verd),
                    variety,
                )

            winner, winning_run, verdict = max(shippable, key=_shippable_sort_key)
            if judge_plans and tuple(winning_run) != tuple(select_sentences):
                # A later candidate won, so everything downstream — captions, boundary, clip id
                # and artifact names — has to follow it rather than rank #1's selection.
                select_sentences, selected, selected_anchors, assembly_spans = _prepare_selection(
                    transcript, sentences, winning_run, allow_assembly=assemble
                )
                # The winner's artifact names were never checked; rank #1's were. Checked before
                # any pixels are extracted, as the original ordering guarantees.
                _assert_no_existing_artifacts(work_dir, identifier, select_sentences)
                selected_candidate = winner
                run = replace(
                    run,
                    rejected=_rejected_candidates(
                        merged,
                        winner,
                        sentences,
                        selected_anchors,
                        min_clip_ms,
                        allow_padding=allow_padding,
                    ),
                )
            run = replace(run, editorial=None, billed_calls=tuple(billed_calls))
    log.finished("editorial", _skip_reason(run.editorial))
    if run.editorial is None:
        save_stage_checkpoint(
            work_dir,
            "stage4_editorial",
            {"candidate_id": str(verdict.candidate_id if verdict else "direct")},
            metadata={"judge": str(verdict.judge if verdict else "direct")},
        )
    if max_clips is not None:
        is_review = qc is None or not qc.human_reviewed
        if not judged_candidates and verdict is not None and selected_candidate is not None:
            judged_candidates = [(selected_candidate, tuple(select_sentences), verdict)]
        return _run_episode_delivery(
            source=source,
            work_dir=work_dir,
            identifier=identifier,
            run=run,
            ingested=ingested,
            normalized=normalized,
            transcript=transcript,
            sentences=sentences,
            judged_candidates=judged_candidates,
            billed_calls=billed_calls,
            max_clips=max_clips,
            min_separation_ms=min_separation_ms,
            max_text_similarity=max_text_similarity,
            episode_id=episode_id,
            ffmpeg=ffmpeg,
            profile=profile,
            is_review_render=is_review,
            brand_kit=brand_kit,
            subject_tracker=subject_tracker,
            speaker_tracker=speaker_tracker,
            temporal_grounder=temporal_grounder,
            first_frame_gate=first_frame_gate,
            min_face_share=min_face_share,
            eased_push=eased_push,
            two_person_split=two_person_split,
            silence_threshold_ms=silence_threshold_ms,
            silence_target_gap_ms=silence_target_gap_ms,
            excise_fillers=excise_fillers,
            filler_tokens=filler_tokens,
            resolved_caption_style=resolved_caption_style,
            keyword_emphasis=keyword_emphasis,
            music_bed_path=music_bed_path,
            music_ducking_volume=music_ducking_volume,
            assemble=assemble,
            config=config,
            visual_windows=windows,
            log=log,
            b_roll=resolved_b_roll,
            clip_asr=clip_asr,
            clip_asr_pad_ms=clip_asr_pad_ms,
            vad_pauses=vad_pauses,
            pairwise_comparator=active_comparator,
            encoder=encoder,
            non_face_layout=non_face_layout,
            polish_captions=polish_captions,
            polish_client=_resolve_polish_client(judge),
            audio_metrics=audio_metrics,
            condense=condense,
            cold_open=cold_open,
        )

    if clip_asr is not None and select_sentences:
        clip_spans = _spans_ms_for_selection(sentences, select_sentences)
        final_raw, final_norm, final_sentences, clip_metrics, failure_skip = (
            _refine_transcript_for_clips(
                identifier=identifier,
                work_dir=work_dir,
                ingested=ingested,
                clip_asr=clip_asr,
                clip_spans_ms=clip_spans,
                pad_ms=clip_asr_pad_ms,
                vad_pauses=vad_pauses,
                ffmpeg=ffmpeg,
            )
        )
        run = replace(run, **clip_metrics)
        if (
            failure_skip is not None
            or final_raw is None
            or final_norm is None
            or final_sentences is None
        ):
            skip = failure_skip or StageSkipped(
                stage="transcript",
                reason="clip-scoped final ASR produced no usable transcript",
                blocked_by=("canonical ASR completion",),
            )
            log.finished("boundary", skip.reason)
            return replace(run, transcript=skip, render=skip)
        try:
            remapped_selection = _remap_selection_to_final_sentences(
                sentences, final_sentences, select_sentences
            )
        except RuntimeError as exc:
            skip = _operational_failure("transcript", "clip-scoped canonical ASR alignment", exc)
            log.finished("boundary", skip.reason)
            return replace(run, transcript=skip, render=skip)
        if remapped_selection != tuple(select_sentences):
            _assert_no_existing_artifacts(work_dir, identifier, remapped_selection)
        select_sentences, selected, selected_anchors, assembly_spans = _prepare_selection(
            final_raw, final_sentences, remapped_selection, allow_assembly=assemble
        )
        transcript = final_raw
        normalized = final_norm
        sentences = final_sentences
        audio_metrics = _compute_sentence_audio_metrics(ingested, final_sentences)
        run = replace(
            run,
            transcript=final_norm,
            sentences=final_sentences,
            transcript_gaps=final_raw.unaligned,
            rejected_validator_corrections=final_raw.rejected_validator_corrections,
            escalation=select_for_validation(scores_from_transcript(final_raw)),
            raw_diagnostics=final_raw,
        )

    log.started("boundary")
    if not select_sentences:
        log.finished("boundary", _skip_reason(run.boundary))
        return run

    try:
        editorial = verdict.to_editorial() if verdict is not None else None
    except NotRoutable as exc:
        return replace(
            run,
            editorial=_operational_failure("editorial", "Stage 4 verdict routing", exc),
        )

    # --- §3 Stage 5 boundary fusion -------------------------------------------------------
    anchors = selected_anchors
    if anchors is None:
        no_anchor = StageSkipped(
            stage="boundary",
            reason=(
                "no complete sentence in the selection, so §5 has no anchor. Kurdish "
                "invariant #2 is reject, never render — a boundary invented here is how a "
                "clip that starts mid-sentence reaches a client."
            ),
        )
        log.finished("boundary", no_anchor.reason)
        return replace(run, boundary=no_anchor)

    anchor_in, anchor_out = anchors
    speaker_turn_start, speaker_turn_end = turn_bounds_for_anchors(
        ingested.diarization or (), anchor_in, anchor_out
    )
    if (
        verdict is not None
        and judge is None
        and clip_asr is None
        and (
            verdict.clip_in_ms,
            verdict.clip_out_ms,
        )
        != (anchor_in, anchor_out)
    ):
        raise ValueError(
            f"supplied verdict scores {verdict.clip_in_ms}..{verdict.clip_out_ms} ms but the "
            f"selected sentence anchors are exactly {anchor_in}..{anchor_out} ms. Persisted "
            f"and live verdicts must identify the same footage."
        )
    timelens_interval = None
    if temporal_grounder is not None:
        temporal_span = selected_candidate.span if selected_candidate is not None else anchors
        grounding_windows = tuple(
            window
            for window in run.visual_windows
            if window.in_ms < temporal_span[1] and window.out_ms > temporal_span[0]
        )
        if not grounding_windows:
            raise ValueError(
                f"no visual window overlaps the Stage 5 span {temporal_span[0]}.."
                f"{temporal_span[1]} ms"
            )
        _assert_source_unchanged(source, ingested.source_sha256, "TimeLens grounding")
        try:
            with _release_grounder_after_use(temporal_grounder):
                timelens_intervals = temporal_grounder.ground_all(
                    grounding_windows,
                    _candidate_slice_text(normalized, anchor_in, anchor_out),
                )
        except (GroundingError, EmbedderUnavailable, VideoInputError) as exc:
            return replace(
                run,
                boundary=_operational_failure("boundary", "TimeLens temporal grounding", exc),
            )
        _assert_source_unchanged(source, ingested.source_sha256, "TimeLens grounding completion")
        timelens_interval = interval_for_fusion(
            timelens_intervals, anchor_in, anchor_out, identifier
        )

    first_frame_validator = None
    if first_frame_gate and subject_tracker is not None:

        def _validate_first_frame(cand_ms: int, _reason: str | None) -> bool:
            try:
                ok, _pt = probe_first_frame_face(source, cand_ms)
                return ok
            except Exception:
                return False

        first_frame_validator = _validate_first_frame

    try:
        boundary = fuse_boundary(
            BoundaryInputs(
                anchor_in_ms=anchor_in,
                anchor_out_ms=anchor_out,
                sentence_complete=True,
                # The join this runner exists to make: the shot cuts and speech regions below were
                # measured on *this* video by Stage 0 a few lines above, not supplied as fixtures.
                shot_cuts_ms=ingested.shot_cuts_ms,
                vad_onset_ms=_vad_onset_for_anchor(ingested, anchor_in, anchor_out),
                # §3 Stage 5 takes the latest of five out-point signals. This runner computed the
                # VAD silences a few hundred lines above (`_pauses_between`), spent them on §4.2's
                # sentence segmentation and then never handed Stage 5 its own — so `fuse_boundary`
                # had a `natural_silence` branch no caller could reach. Speaker-turn signals now
                # come only from an enabled, validated exclusive diarizer; an absent producer stays
                # an explicit StageSkipped rather than an invented boundary. D-070.
                natural_silence_ms=_natural_silence_for_anchor(ingested, anchor_out),
                speaker_turn_start_ms=speaker_turn_start,
                speaker_turn_end_ms=speaker_turn_end,
                timelens_interval_start_ms=(
                    timelens_interval.start_ms if timelens_interval is not None else None
                ),
                timelens_interval_end_ms=(
                    timelens_interval.end_ms if timelens_interval is not None else None
                ),
                # Stage 0 probed this file's length, so Stage 5 can be told where it stops. Without
                # it the 200 ms tail alone runs past the end of a short source — which is what this
                # runner had been doing, shipping a clip 138 ms shorter than the boundary it
                # recorded, until `render_clip` started measuring the artifact.
                media_duration_ms=ingested.duration_ms,
                first_frame_validator=first_frame_validator,
            )
        )
        boundary = _trim_trailing_flash_cut(boundary, ingested.shot_cuts_ms)
    except FirstFrameLacksSubject as exc:
        skipped = StageSkipped(
            stage="boundary",
            reason=f"first frame lacks active subject: {exc}",
            blocked_by=("first frame subject tracking",),
        )
        log.finished("boundary", skipped.reason)
        return replace(run, boundary=skipped)

    selected_words = {word for sentence in selected for word in sentence.words}
    if assembly_spans is not None:
        uncaptioned = [
            word
            for sentence in sentences
            for word in sentence.words
            if word not in selected_words
            and any(
                span.source_in_ms < word.end_ms and word.start_ms < span.source_out_ms
                for span in assembly_spans
            )
        ]
    else:
        uncaptioned = [
            word
            for sentence in sentences
            for word in sentence.words
            if word not in selected_words
            and word.start_ms < boundary.final_out_ms
            and word.end_ms > boundary.final_in_ms
        ]
    if uncaptioned:
        # Task T4.8: Boundary extension that completes a sentence.
        # If the unselected speech belongs to complete sentences fully enclosed within
        # the fused boundary, absorb those sentences into selected rather than skipping.
        touched_sentences = [
            s for s in sentences if s not in selected and any(w in uncaptioned for w in s.words)
        ]
        can_complete_all = bool(touched_sentences) and all(
            s.complete
            and all(
                w.start_ms >= boundary.final_in_ms and w.end_ms <= boundary.final_out_ms
                for w in s.words
            )
            for s in touched_sentences
        )
        if can_complete_all:
            new_selected = sorted(
                list(selected) + touched_sentences,
                key=lambda s: s.words[0].start_ms if s.words else 0,
            )
            selected = tuple(new_selected)
            selected_words = {word for sentence in selected for word in sentence.words}
            uncaptioned = [
                word
                for sentence in sentences
                for word in sentence.words
                if word not in selected_words
                and word.start_ms < boundary.final_out_ms
                and word.end_ms > boundary.final_in_ms
            ]

    if uncaptioned:
        first = uncaptioned[0]
        would_ship_uncaptioned = StageSkipped(
            stage="boundary",
            reason=(
                f"soft boundary expansion {boundary.final_in_ms}..{boundary.final_out_ms} ms "
                f"would include unselected speech beginning with {first.w!r} at "
                f"{first.start_ms}..{first.end_ms} ms. Rendering it would ship speech "
                "missing from the captions and clip transcript."
            ),
            blocked_by=("uncaptioned speech",),
        )
        log.finished("boundary", would_ship_uncaptioned.reason)
        return replace(run, boundary=would_ship_uncaptioned)

    clip_words = tuple(word for sentence in selected for word in sentence.words)
    raw_clip_text = _raw_text_for_words(transcript, clip_words)
    camera = _resolve_camera(
        source,
        ingested,
        boundary,
        speaker_tracker=speaker_tracker,
        subject_tracker=subject_tracker,
        two_person_split=two_person_split,
        profile=profile,
        ffmpeg=ffmpeg,
        non_face_layout=non_face_layout,
    )
    if isinstance(camera, StageSkipped):
        return replace(run, boundary=boundary, render=camera)
    focus_points = camera.focus_points
    split_crops = camera.split_crops
    source_dimensions = camera.source_dimensions
    face_center_y = camera.face_center_y
    face_height = camera.face_height
    reframe_mode = camera.mode

    crop_target = {
        Reframe.STATIC_CENTRE: "static_centre",
        Reframe.FACE_TRACKED: "face_tracked",
        Reframe.SPEAKER_TRACKED: "speaker_face",
        Reframe.BLURRED_FILL: "blurred_fill",
        Reframe.TWO_PERSON_SPLIT: "two_person_split",
    }[reframe_mode]
    clip = Clip(
        clip_id=_clip_id(identifier, select_sentences),
        media_id=identifier,
        media_sha256=ingested.source_sha256,
        in_ms=boundary.final_in_ms,
        out_ms=boundary.final_out_ms,
        # §3 Stage 3 discovers candidates and did not run. VERBAL records where this clip
        # *came from* — a human reading the transcript — and no clip here may claim BOTH.
        discovery_path=(
            selected_candidate.discovery_path
            if selected_candidate is not None
            else DiscoveryPath.VERBAL
        ),
        boundary=boundary,
        transcript=ClipTranscript(
            raw_ckb=raw_clip_text,
            norm_ckb=normalize_sorani(raw_clip_text),
            en_aux=None,
            words=clip_words,
            asr=transcript.asr,
        ),
        editorial=editorial,
        output=(
            verdict.to_output(
                crop_target=crop_target,
                durations=(max(1, round((boundary.final_out_ms - boundary.final_in_ms) / 1000)),),
                caption_style=resolved_caption_style.value,
            )
            if verdict is not None
            else None
        ),
        qc=_qc_with_measured_flags(qc, selected),
        provenance=Provenance.current(profile=profile),
    )
    run = replace(run, boundary=boundary, clip=clip, selected_sentences=tuple(selected))
    log.finished("boundary")
    save_stage_checkpoint(
        work_dir,
        "stage5_boundary",
        {
            "in_ms": str(boundary.final_in_ms),
            "out_ms": str(boundary.final_out_ms),
        },
        metadata={"clip_id": clip.clip_id},
    )

    # --- §3 Stage 6 render ----------------------------------------------------------------
    log.started("render")
    if verdict is None:
        # Not a shortcut around the gate — the gate's own conclusion, reached before spending
        # an encode on a clip that `assert_renderable` would refuse anyway.
        unjudged = StageSkipped(
            stage="render",
            reason=(
                "§3 Stage 4 did not run, so the clip has no editorial block and §2's "
                "render gate refuses it: an unjudged clip has no meaning fidelity and no "
                "misleading-edit risk. Supply a verdict to render."
            ),
            blocked_by=("Stage 4 verdict",),
        )
        log.finished("render", unjudged.reason)
        return replace(run, render=unjudged)

    (
        _final_ass,
        final_render,
        final_srt,
        final_edl,
        final_json,
        final_measured,
        final_plan,
    ) = _delivery_artifact_paths(work_dir, clip.clip_id)

    # Legacy QC is metadata, never authority. Signed promotion is a separate consumption
    # operation after review; generation can only freeze private candidates (D-277).
    review_candidate_dir = work_dir / "review" / clip.clip_id
    is_review_render = True

    def current_render_request() -> str:
        binary = ffmpeg or find_ffmpeg()
        if binary is None:
            raise ValueError("render request requires the actual FFmpeg executable")
        clip_inputs = clip.to_dict()
        clip_inputs.pop("provenance")
        # QC gates consumption separately; it does not change encoded pixels.
        clip_inputs.pop("qc")
        return render_input_digest(
            {
                "clip": clip_inputs,
                "configuration": config,
                "camera": camera,
                "sentences": sentences,
                "selected": selected,
                "shot_cuts_ms": ingested.shot_cuts_ms,
                "diarization": ingested.diarization,
                "assembly_spans": assembly_spans,
                "profile": profile,
                "caption_style": resolved_caption_style,
                "hook_banner": hook_banner,
                "hook_text": hook_text,
                "keyword_emphasis": keyword_emphasis,
                "silence_threshold_ms": silence_threshold_ms,
                "silence_target_gap_ms": silence_target_gap_ms,
                "excise_fillers": excise_fillers,
                "filler_tokens": frozenset(filler_tokens) if filler_tokens is not None else None,
                "eased_push": eased_push,
                "two_person_split": two_person_split,
                "brand_kit": brand_kit,
                "music_bed": Path(music_bed_path) if music_bed_path else None,
                "music_ducking_volume": music_ducking_volume,
                "b_roll": resolved_b_roll,
                "first_frame_gate": first_frame_gate,
                "min_face_share": min_face_share,
                "encoder": (
                    encoder.value if isinstance(encoder, Encoder) else str(encoder).strip().lower()
                ),
                "non_face_layout": non_face_layout,
                "polish_captions": polish_captions,
                "condense": condense,
                "cold_open": cold_open,
                "fonts": FONTS_DIR,
                "ffmpeg": binary,
            }
        )

    try:
        render_request_sha256 = current_render_request()
        if clip.provenance is None:
            raise ValueError("render request requires clip provenance")
        clip = replace(
            clip,
            provenance=replace(clip.provenance, render_request_sha256=render_request_sha256),
        )
        run = replace(run, clip=clip)
    except (OSError, ValueError, TypeError) as exc:
        reason = "render request identity refused: " + _safe_exception_text(str(exc), budget=768)
        log.finished("render", reason)
        return replace(
            run,
            render=StageSkipped(
                stage="render", reason=reason, blocked_by=("render request identity",)
            ),
        )
    if is_review_render and os.path.lexists(review_candidate_dir):
        cand_mp4 = review_candidate_dir / f"{clip.clip_id}.mp4"
        try:
            _assert_source_unchanged(
                source, ingested.source_sha256, "retained candidate inspection"
            )
            clip.assert_renderable(for_review=True)
            retained_candidate = inspect_existing_review_candidate(
                review_candidate_dir, clip=clip, ffmpeg=ffmpeg
            )
            if current_render_request() != render_request_sha256:
                raise CandidateCacheError("render request changed during retained media inspection")
            _assert_source_unchanged(
                source, ingested.source_sha256, "retained candidate completion"
            )
        except (CandidateCacheError, ValueError, OSError) as exc:
            reason = (
                "existing private candidate refused: "
                + _safe_exception_text(str(exc), budget=768)
                + "; evidence preserved; use a new revision or work directory"
            )
            log.finished("render", reason)
            log.started("delivery")
            log.finished("delivery", reason)
            return replace(
                run,
                render=StageSkipped(
                    stage="render", reason=reason, blocked_by=("private candidate integrity",)
                ),
                delivery=StageSkipped(
                    stage="delivery", reason=reason, blocked_by=("private candidate integrity",)
                ),
                billed_calls=tuple(billed_calls),
            )
        else:
            log.finished("render", "rechecked existing private review candidate")
            log.started("delivery")
            log.finished("delivery", "awaiting human review")
            rendered = RenderResult(
                clip_id=clip.clip_id,
                path=str(cand_mp4),
                width=retained_candidate.measurement.video.width,
                height=retained_candidate.measurement.video.height,
                requested_duration_ms=retained_candidate.edit_plan.time_mapping.output_duration_ms,
                measured_duration_ms=retained_candidate.measurement.video.duration_ms,
                reframe=reframe_mode or Reframe.STATIC_CENTRE,
                encoder=Encoder.X264,
                captions_burned_in=True,
                ffmpeg_version=retained_candidate.measurement.tool_metadata["ffmpeg_version"],
                brand_kit=brand_kit,
            )
            return replace(
                run,
                clip=retained_candidate.clip,
                render=rendered,
                delivery=StageSkipped(
                    stage="delivery",
                    reason="awaiting human review",
                    blocked_by=("human QC review",),
                ),
                billed_calls=tuple(billed_calls),
            )

    # Kept as well as hoisted, and it costs nothing: the guard above runs before the expensive
    # stages, this one runs immediately before the first write. Anything that appeared in the
    # work directory while the models were running is still caught here.
    _assert_no_existing_artifacts(work_dir, identifier, select_sentences)
    _assert_source_unchanged(source, ingested.source_sha256, "Stage 6 render")
    try:
        clip.assert_renderable(for_review=is_review_render)
    except (ValueError, IncompleteSentence) as exc:
        log.finished("render", str(exc))
        return replace(
            run,
            render=StageSkipped(
                stage="render",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("§2 QC/editorial gate",),
            ),
        )

    bundle_root = work_dir / "review" if is_review_render else work_dir
    try:
        bundle = ArtifactBundle.create(bundle_root, clip.clip_id, private=True)
    except BundleError as exc:
        return replace(
            run,
            render=StageSkipped(
                stage="render",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("§2 atomic delivery bundle",),
            ),
            delivery=StageSkipped(
                stage="delivery",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("§2 atomic delivery bundle",),
            ),
        )
    ass_path = bundle.staged_path("ass")
    render_path = bundle.staged_path("mp4")

    edl_min_dur, edl_max_dur = pipeline_edl_duration_bounds(
        content_type=config.content_type,
        preset=config.preset,
        min_clip_ms=config.min_clip_ms,
        media_duration_ms=ingested.duration_ms,
        auto_select=auto_select,
    )
    edl_min_pad, edl_max_in_pad, edl_max_out_pad = pipeline_edl_padding_bounds(
        in_extended_by=boundary.in_extended_by,
        out_extended_by=boundary.out_extended_by,
        shot_cut_window_ms=SHOT_CUT_WINDOW_MS,
        silence_threshold_ms=silence_threshold_ms,
        silence_target_gap_ms=silence_target_gap_ms,
        min_duration_ms=edl_min_dur,
    )

    silence_plan: SilencePlan | None = None
    render_selected = selected
    render_duration_ms = clip.out_ms - clip.in_ms
    effective_clip = clip
    vad_selected = selected
    vad_clip = clip
    edl_clip_words = clip_words
    audio_wav_path = Path(ingested.audio_path) if ingested.audio_path else None

    resolved_fillers = (
        KURDISH_FILLER_TOKENS if (excise_fillers or filler_tokens is not None) else None
    )
    if filler_tokens is not None:
        resolved_fillers = frozenset(filler_tokens)

    use_silence_trim = silence_threshold_ms > 0 or excise_fillers or filler_tokens is not None
    if use_silence_trim and assembly_spans is None:
        vad_selected, vad_clip, edl_clip_words = _tighten_clip_word_onsets(
            selected,
            clip,
            audio_wav_path,
            max_outer_in_pad_ms=edl_max_in_pad,
            max_outer_out_pad_ms=edl_max_out_pad,
        )
        render_selected = vad_selected
        effective_clip = vad_clip

    all_shot_cuts_ms = (
        tuple(sorted({*ingested.shot_cuts_ms, *camera.intra_shot_switches_ms}))
        if camera.intra_shot_switches_ms
        else ingested.shot_cuts_ms
    )
    clip_payoff_at_ms = verdict.payoff_at_ms if verdict is not None else None
    raw_excited_for_story = (
        _excited_caption_intervals_ms(
            sentences,
            audio_metrics,
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            silence_plan=None,
            selected_sentences=vad_selected,
            audio_path=audio_wav_path,
            payoff_at_ms=clip_payoff_at_ms,
        )
        if (assembly_spans is None and (condense or cold_open))
        else ()
    )
    story_assembly = (
        _prepare_viral_story_assembly(
            selected=vad_selected,
            clip=vad_clip,
            all_shot_cuts_ms=all_shot_cuts_ms,
            focus_points=focus_points,
            per_shot_boxes=camera.per_shot_boxes,
            raw_excited_intervals_ms=raw_excited_for_story,
            payoff_at_ms=clip_payoff_at_ms,
            condense=condense,
            cold_open=cold_open,
            silence_threshold_ms=silence_threshold_ms,
            silence_target_gap_ms=silence_target_gap_ms,
            excise_fillers=excise_fillers,
            filler_tokens=filler_tokens,
        )
        if assembly_spans is None
        else None
    )

    effective_assembly_spans = assembly_spans
    critic_assembly_spans = assembly_spans
    ass_clip_in_ms = clip.in_ms
    active_focus_points = focus_points
    active_per_shot_boxes = camera.per_shot_boxes
    story_jump_cuts_ms: tuple[int, ...] = ()

    if story_assembly is not None:
        effective_assembly_spans = story_assembly.final_spans
        critic_assembly_spans = story_assembly.critic_spans
        render_selected = story_assembly.remapped_sentences
        render_duration_ms = story_assembly.total_output_ms
        ass_clip_in_ms = 0
        active_focus_points = story_assembly.remapped_focus_points
        active_per_shot_boxes = story_assembly.remapped_per_shot_boxes
        story_jump_cuts_ms = story_assembly.jump_cuts_rel_ms
        remapped_words = tuple(w for s in render_selected for w in s.words)
        remapped_raw_text = " ".join(s.text for s in render_selected)
        effective_clip = replace(
            vad_clip,
            in_ms=0,
            out_ms=render_duration_ms,
            boundary=replace(
                vad_clip.boundary,
                anchor_in_ms=0,
                anchor_out_ms=render_duration_ms,
                final_in_ms=0,
                final_out_ms=render_duration_ms,
            ),
            transcript=replace(
                vad_clip.transcript,
                raw_ckb=remapped_raw_text,
                norm_ckb=normalize_sorani(remapped_raw_text),
                words=remapped_words,
            ),
            output=(
                replace(
                    vad_clip.output,
                    durations=(max(1, round(render_duration_ms / 1000)),),
                    silence_removed_ms=0,
                )
                if vad_clip.output is not None
                else None
            ),
        )
    elif use_silence_trim:
        effective_threshold = (
            silence_threshold_ms if silence_threshold_ms > 0 else DEFAULT_SILENCE_THRESHOLD_MS
        )
        silence_plan = plan_silence_tightening(
            edl_clip_words,
            clip_in_ms=vad_clip.in_ms,
            clip_out_ms=vad_clip.out_ms,
            threshold_ms=effective_threshold,
            target_gap_ms=silence_target_gap_ms,
            filler_tokens=resolved_fillers,
            preserve_emphatic_repeats=True,
        )
        if silence_plan.total_removed_ms > 0:
            render_selected, _ = tighten_sentences(
                vad_selected,
                threshold_ms=effective_threshold,
                target_gap_ms=silence_target_gap_ms,
                filler_tokens=resolved_fillers,
                preserve_emphatic_repeats=True,
            )
            render_duration_ms = silence_plan.effective_duration_ms
            effective_clip, _ = tighten_clip(
                vad_clip,
                threshold_ms=effective_threshold,
                target_gap_ms=silence_target_gap_ms,
                filler_tokens=resolved_fillers,
                preserve_emphatic_repeats=True,
            )
            if effective_clip.output is not None:
                effective_clip = replace(
                    effective_clip,
                    output=replace(
                        effective_clip.output,
                        durations=(max(1, round(render_duration_ms / 1000)),),
                    ),
                )

    try:
        speaker_turns = (
            [(turn.start_ms, turn.end_ms, turn.speaker) for turn in ingested.diarization]
            if (ingested.diarization is not None and brand_kit is not None)
            else None
        )
        speaker_meta = brand_kit.speaker_metadata if brand_kit is not None else None
        end_card = brand_kit.end_card if brand_kit is not None else None

        resolved_hook_banner: HookBannerConfig | None = None
        if isinstance(hook_banner, HookBannerConfig):
            resolved_hook_banner = hook_banner
        elif hook_banner is True:
            banner_text = (
                hook_text
                or (effective_clip.output.title_ckb if effective_clip.output else None)
                or "گرنگترین وتەکان"
            )
            resolved_hook_banner = HookBannerConfig(text_ckb=banner_text)

        if source_dimensions is None:
            source_dimensions = proxy_dimensions(source, ffmpeg)
        width, height = source_dimensions
        fps = frame_rate(source, ffmpeg)
        effective_max_words = (
            4
            if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO
            else (2 if resolved_caption_style is CaptionStyle.VIRAL_POPUP else POPUP_MAX_WORDS)
        )
        if polish_captions:
            polish_client = _resolve_polish_client(judge)
            render_selected = polish_clip_sentences(
                render_selected,
                client=polish_client,
            ).sentences
        avoidance_intervals = _resolve_caption_avoidance_intervals(
            source,
            effective_clip if story_assembly is not None else clip,
            render_selected,
            silence_plan=None if story_assembly is not None else silence_plan,
            source_dimensions=source_dimensions,
            focus_points=active_focus_points,
            per_shot_boxes=active_per_shot_boxes,
            face_center_y=face_center_y,
            face_height=face_height,
            max_words_per_event=effective_max_words,
            ffmpeg=ffmpeg,
        )

        if story_assembly is not None:
            excited_intervals_ms = story_assembly.remapped_excited_ms
        else:
            excited_intervals_ms = _excited_caption_intervals_ms(
                sentences,
                audio_metrics,
                clip_in_ms=clip.in_ms,
                clip_out_ms=clip.out_ms,
                silence_plan=silence_plan,
                selected_sentences=vad_selected,
                audio_path=audio_wav_path,
                payoff_at_ms=clip_payoff_at_ms,
            )

        cut_pts = cut_points_ms(
            tuple(word for sentence in render_selected for word in sentence.words),
            ass_clip_in_ms,
        )
        raw_source_cuts = [
            cut_ms - clip.in_ms
            for cut_ms in all_shot_cuts_ms
            if clip.in_ms <= cut_ms <= clip.out_ms
        ]
        raw_focus_points = tuple((point.at_ms, point.center_x) for point in active_focus_points)
        if story_assembly is not None:
            source_cuts = list(story_assembly.source_cuts_rel_ms)
            if story_assembly.jump_cuts_rel_ms:
                cut_pts = tuple(sorted(set(cut_pts + story_assembly.jump_cuts_rel_ms)))
        elif silence_plan is not None and silence_plan.total_removed_ms > 0:
            source_cuts = [
                remap_timestamp(cut_ms, silence_plan)
                for cut_ms in all_shot_cuts_ms
                if clip.in_ms <= cut_ms <= clip.out_ms
            ]
            if silence_plan.cut_points_ms:
                cut_pts = tuple(sorted(set(cut_pts + silence_plan.cut_points_ms)))
        else:
            source_cuts = raw_source_cuts

        cinema_plan = _resolve_cinema_motion(
            eased_push=eased_push,
            profile=profile,
            config=config,
            reframe_mode=reframe_mode,
            render_duration_ms=render_duration_ms,
            source_cuts=source_cuts,
            silence_plan=silence_plan,
            excited_intervals_ms=excited_intervals_ms,
            clip_in_ms=ass_clip_in_ms,
            payoff_at_ms=(
                story_assembly.remapped_payoff_ms
                if story_assembly is not None
                else clip_payoff_at_ms
            ),
            fps=fps,
            face_center_y=face_center_y,
            source_height=height,
            extra_jump_cuts_ms=story_jump_cuts_ms,
        )
        callout_cards = (
            extract_kurdish_callout_cards(
                render_selected,
                excited_intervals_ms,
                clip_in_ms=ass_clip_in_ms,
                clip_duration_ms=render_duration_ms,
            )
            if cinema_plan is not None
            else ()
        )
        bundle.write_text(
            "ass",
            # The clip's own timeline. Without this every caption is scheduled at its source
            # time, lands past the end of a clip cut from mid-episode, and libass draws
            # nothing — a playable MP4 with no captions and no error.
            build_ass(
                render_selected,
                font_size=(
                    72
                    if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO
                    else VIRAL_FONT_SIZE
                ),
                style=resolved_caption_style,
                clip_in_ms=ass_clip_in_ms,
                clip_duration_ms=render_duration_ms,
                theme=(
                    BROADCAST_THEME
                    if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO
                    else VIRAL_THEME
                ),
                title_ckb=effective_clip.output.title_ckb if effective_clip.output else None,
                max_chars_per_line=POPUP_MAX_CHARS,
                max_words_per_event=effective_max_words,
                max_popup_width_px=POPUP_MAX_WIDTH_PX,
                face_intervals=avoidance_intervals or None,
                speaker_turns=speaker_turns,
                speaker_metadata=speaker_meta,
                end_card=end_card,
                hook_banner=resolved_hook_banner,
                keyword_emphasis=keyword_emphasis,
                margin_v=(440 if resolved_caption_style is CaptionStyle.BROADCAST_STUDIO else None),
                merge_short_orphans=True,
                excited_intervals_ms=excited_intervals_ms,
                callout_cards=callout_cards,
                kinetic_entrance=(cinema_plan is not None),
            ),
        )
        expected_caption_text = " ".join(s.text for s in render_selected)
        try:
            verify_caption_integrity(
                ass_path,
                expected_text=expected_caption_text,
                fonts_dir=FONTS_DIR,
            )
        except CaptionVerificationError as exc:
            with suppress(BundleError):
                bundle.discard()
            log.finished("render", f"caption integrity verification failed: {exc}")
            return replace(
                run,
                render=StageSkipped(
                    stage="render",
                    reason=f"caption integrity verification failed: {exc}",
                    blocked_by=("§4 caption integrity",),
                ),
                delivery=StageSkipped(
                    stage="delivery",
                    reason=f"caption integrity verification failed: {exc}",
                    blocked_by=("§4 caption integrity",),
                ),
            )

        planned_punch_ins = _build_clip_punch_ins(
            cut_pts,
            render_duration_ms,
            source_cuts,
            config=config,
            eased_push=eased_push,
            profile=profile,
            sentences=sentences,
            audio_metrics=audio_metrics,
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            payoff_at_ms=clip_payoff_at_ms,
            silence_plan=silence_plan,
        )
        if silence_plan is not None and silence_plan.total_removed_ms > 0:
            raw_cut_pts = cut_points_ms(
                tuple(word for sentence in vad_selected for word in sentence.words),
                clip.in_ms,
            )
            render_punch_ins = _build_clip_punch_ins(
                raw_cut_pts,
                clip.out_ms - clip.in_ms,
                raw_source_cuts,
                config=config,
                eased_push=eased_push,
                profile=profile,
                sentences=sentences,
                audio_metrics=audio_metrics,
                clip_in_ms=clip.in_ms,
                clip_out_ms=clip.out_ms,
                payoff_at_ms=clip_payoff_at_ms,
                silence_plan=None,
            )
        else:
            render_punch_ins = planned_punch_ins

        retained_intervals: tuple[tuple[int, int], ...] | None = None
        edl_retained_intervals: tuple[tuple[int, int], ...] | None = None
        if story_assembly is not None:
            retained_intervals = story_assembly.body_retained_intervals_ms
            edl_retained_intervals = tuple(
                (sp.source_in_ms, sp.source_out_ms) for sp in story_assembly.final_spans
            )
        elif silence_plan is not None and silence_plan.total_removed_ms > 0:
            retained_intervals = tuple(
                (start + clip.in_ms, end + clip.in_ms)
                for start, end in silence_plan.retained_intervals_ms
            )
            edl_retained_intervals = retained_intervals

        active_relation_ids: tuple[str, ...] = ()
        if transcript is not None and sentences:
            story_rels = produce_story_relations(transcript, sentences)
            if assembly_spans is not None and len(assembly_spans) > 1:
                runs = _partition_into_contiguous_spans(select_sentences)
                span_groups = [[sentences[i] for i in run] for run in runs]
                _, active_relation_ids = order_moments_by_story_map(
                    span_groups, story_rels, all_sentences=sentences
                )
            elif story_rels:
                active_relation_ids = tuple(r.relation_id for r in story_rels[:1])

        brief = EditorialBrief(
            viewer_takeaway=(
                effective_clip.output.title_ckb
                if effective_clip.output
                else "Kurdish highlight clip"
            ),
            content_type=config.content_type,
            target_duration_ms=(
                config.min_clip_ms,
                max(config.min_clip_ms, clip.out_ms - clip.in_ms),
            ),
            protected_regions=("lower_third_captions", "speaker_face"),
            relation_ids=active_relation_ids,
        )
        reframe_str = reframe_mode.value if hasattr(reframe_mode, "value") else str(reframe_mode)
        visual_config = VisualEffectiveConfiguration.resolve(
            content_type=config.content_type,
            caption_style=resolved_caption_style,
            reframe_mode=reframe_str,
            silence_threshold_ms=silence_threshold_ms,
            silence_target_gap_ms=silence_target_gap_ms,
            punch_in_cadence_ms=config.punch_in_cadence_ms,
            eased_push=eased_push or config.eased_push,
            two_person_split=two_person_split,
            keyword_emphasis=keyword_emphasis,
            fps=fps,
        )
        if retained_intervals is not None:
            time_mapping = SourceTimeMapping(
                clip_in_ms=clip.in_ms,
                clip_out_ms=clip.out_ms,
                retained_intervals_ms=retained_intervals,
            )
        else:
            time_mapping = SourceTimeMapping.continuous(clip.in_ms, clip.out_ms)

        spk_turns = tuple(
            (turn.start_ms, turn.end_ms, turn.speaker) for turn in camera.speaker_turns
        )
        visual_edit_plan = VisualEditPlan(
            version=CURRENT_PLAN_VERSION,
            clip_id=clip.clip_id,
            media_id=clip.media_id,
            media_sha256=clip.media_sha256 or (ingested.source_sha256 or ""),
            brief=brief,
            config=visual_config,
            time_mapping=time_mapping,
            shot_cuts_ms=tuple(source_cuts),
            punch_in_ms=tuple(p[0] for p in planned_punch_ins),
            speaker_turns=spk_turns,
            sentences=tuple(vad_selected),
            relation_ids=active_relation_ids,
            filler_cut_edges_ms=(
                story_assembly.body_filler_edges_ms
                if story_assembly is not None
                else (silence_plan.filler_cut_edges_ms if silence_plan is not None else ())
            ),
        )
        edl_outside_words = tuple(
            w for w in transcript.words if w.end_ms <= clip.in_ms or w.start_ms >= clip.out_ms
        )
        if story_assembly is not None:
            edl_check_words = story_assembly.body_words
            edl_check_outside = edl_outside_words + story_assembly.dropped_words
            if render_duration_ms >= edl_min_dur:
                edl_min_dur = min(edl_min_dur, time_mapping.output_duration_ms)
        else:
            edl_check_words = edl_clip_words
            edl_check_outside = edl_outside_words
        validate_edl(
            visual_edit_plan,
            words=edl_check_words,
            all_words=edl_check_outside,
            media_duration_ms=ingested.duration_ms,
            min_padding_ms=edl_min_pad,
            max_outer_in_padding_ms=edl_max_in_pad,
            max_outer_out_padding_ms=edl_max_out_pad,
            min_duration_ms=edl_min_dur,
            max_duration_ms=edl_max_dur,
        )
        resolved_encoder = resolve_encoder(encoder, ffmpeg)
        use_broadcast_mastering = (
            profile == "production"
            or eased_push
            or config.eased_push
            or render_duration_ms >= 10_000
        )
        rendered = render_clip(
            effective_clip,
            source,
            ass_path,
            FONTS_DIR,
            render_path,
            source_width=width,
            source_height=height,
            encoder=resolved_encoder,
            focus_points=raw_focus_points,
            # From the *raw* track rather than the stabilized keyframes: `stabilize` answers
            # "where should the camera be", which is a question about the horizontal axis only,
            # and its keyframes carry no face box. D-258.
            face_center_y=face_center_y,
            face_height=face_height,
            # Every sentence start after the first is a legal instant to change framing; the
            # schedule drops the ones too close together to hold. A clip whose sentences are all
            # shorter than MIN_SHOT_MS gets an empty schedule and the single framing it had
            # before, which is the honest answer rather than a strobe. D-259.
            punch_ins=() if cinema_plan is not None else render_punch_ins,
            reframe=reframe_mode,
            ffmpeg=ffmpeg,
            fps=fps,
            deliverable=(profile == "production"),
            speech_chain=(True if use_broadcast_mastering else None),
            two_pass_loudness=use_broadcast_mastering,
            silence_plan=silence_plan,
            split_crops=split_crops,
            brand_kit=brand_kit,
            music_bed_path=(Path(music_bed_path) if music_bed_path else None),
            music_ducking_volume=music_ducking_volume,
            b_roll=resolved_b_roll,
            for_review=is_review_render,
            assembly_spans=effective_assembly_spans,
            plan=visual_edit_plan,
            per_shot_boxes=active_per_shot_boxes,
            cinema_motion=(cinema_plan.filter_str if cinema_plan is not None else None),
            cinema_sfx_events_ms=(cinema_plan.jump_cuts_ms if cinema_plan is not None else None),
        )
        _assert_source_unchanged(source, ingested.source_sha256, "Stage 6 render completion")
        if current_render_request() != render_request_sha256:
            raise RenderError("render request changed during native rendering")
    except (IngestError, RenderError, BundleError, OSError, ValueError, BrandKitError) as exc:
        try:
            bundle.discard()
        except BundleError as cleanup_error:
            exc = RenderError(
                "private bundle cleanup also failed: "
                f"{_safe_exception_text(str(cleanup_error), budget=512)}; original failure: "
                f"{_safe_exception_text(str(exc), budget=512)}"
            )
        log.finished("render", str(exc))
        return replace(
            run,
            render=StageSkipped(
                stage="render",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("Stage 6 render runtime",),
            ),
        )

    log.finished("render")
    save_stage_checkpoint(
        work_dir,
        "stage6_render",
        {"output": str(final_render.name)},
        metadata={"output_path": str(final_render)},
    )

    # --- §2's delivery set: MP4 · SRT/ASS · editing JSON · EDL · measured.json ------------
    # Nothing is public yet: the render and all sidecars live in one private sibling directory.
    log.started("delivery")
    try:
        _assert_source_unchanged(source, ingested.source_sha256, "delivery publication")
        if profile == "production" and not is_review_render:
            if qc is None or not qc.human_reviewed or not qc.reviewed_sha256:
                raise DeliveryRefused(
                    "production_profile_unreviewed",
                    expected="valid human review record with sha256 binding in production profile",
                    measured="unreviewed or missing review record",
                )
            skipped_stages = run.skipped()
            if skipped_stages:
                skipped_names = [s[0] for s in skipped_stages]
                raise DeliveryRefused(
                    "production_profile_skipped_stage",
                    expected="zero skipped stages in production profile",
                    measured=f"skipped stages: {skipped_names}",
                )
        # Build all three before writing any. This used to write the JSON, then the SRT, then
        # build the EDL — formerly an NTSC 29.97 fps source legitimately refused because
        # drop-frame support did not exist. The build-first ordering remains load-bearing for
        # Record two-pass linear loudnorm metrics in the editing contract (Task T3.1)
        if rendered.loudness_pass1 is not None:
            loudness_dict: dict[str, Any] = {
                "pass1": rendered.loudness_pass1.to_dict(),
            }
            if rendered.loudness_pass2 is not None:
                loudness_dict["pass2"] = rendered.loudness_pass2.to_dict()
            if effective_clip.output is not None:
                effective_clip = replace(
                    effective_clip,
                    output=replace(effective_clip.output, loudness=loudness_dict),
                )
        editing_json = json.dumps(effective_clip.to_dict(), ensure_ascii=False, indent=2)
        srt = build_srt(
            render_selected,
            clip_in_ms=ass_clip_in_ms,
            clip_duration_ms=render_duration_ms,
        )
        # The EDL's source timecodes are the *source's* timeline — where this clip was cut
        # from — so it takes the source's own frame rate. NTSC 30000/1001 selects SMPTE
        # drop-frame numbering; unsupported rates land here instead of silently drifting.
        edl = build_edl(
            clip_in_ms=clip.in_ms,
            clip_out_ms=clip.out_ms,
            fps=fps,
            title=f"{identifier} {clip.clip_id}",
            retained_intervals=edl_retained_intervals,
        )
        bundle.write_text("json", editing_json)
        bundle.write_text("srt", srt)
        bundle.write_text("edl", edl)
        bundle.write_text("edit_plan.json", visual_edit_plan.to_json())

        # Independent Level C reconciliation gate before publication (T1.2 / ADR D-263)
        measurement = measure_clip(render_path, ass_path=ass_path, ffmpeg=ffmpeg)
        bundle.write_text("measured.json", measurement.to_json())
        reconcile_source_cuts = build_effective_source_cuts(
            effective_clip.in_ms,
            () if story_assembly is not None else ingested.shot_cuts_ms,
            edit_plan_cuts=(
                (*visual_edit_plan.shot_cuts_ms, *cinema_plan.jump_cuts_ms)
                if cinema_plan is not None
                else visual_edit_plan.shot_cuts_ms
            ),
            silence_cuts=(
                silence_plan.cut_points_ms
                if (silence_plan is not None and silence_plan.total_removed_ms > 0)
                else ()
            ),
            ass_path=ass_path,
        )
        reconcile_delivery(
            clip=effective_clip,
            measurement=measurement,
            captions_burned_in=rendered.captions_burned_in,
            planned_punch_ins=() if cinema_plan is not None else planned_punch_ins,
            source_shot_cuts_ms=reconcile_source_cuts,
            fps=fps,
            for_review=is_review_render,
            speaker_turns=spk_turns,
            min_face_share=min_face_share,
            min_first_frame_face_share=0.08 if first_frame_gate else None,
        )

        # Stage 6.5 Post-render sequence critique & join verification (B1 / VE-11)
        from hawedit.render_critic import (
            RenderedSequenceContext,
            inspect_rendered_sequence,
        )

        critic_context = RenderedSequenceContext(
            render_path=render_path,
            duration_ms=int(measurement.video.duration_ms),
            fps=fps,
            source_video_path=source,
            expected_sha256=measurement.file.sha256,
            sentences=tuple(vad_selected),
            assembly_spans=critic_assembly_spans,
            edit_plan=visual_edit_plan,
            edl_words=edl_check_words,
            edl_all_words=edl_check_outside,
            edl_media_duration_ms=ingested.duration_ms,
            edl_min_duration_ms=edl_min_dur,
            edl_max_duration_ms=edl_max_dur,
            edl_min_padding_ms=edl_min_pad,
            edl_max_outer_in_padding_ms=edl_max_in_pad,
            edl_max_outer_out_padding_ms=edl_max_out_pad,
        )
        critique_result = inspect_rendered_sequence(critic_context, claim_all_clear=True)
        if critique_result.has_critical_defects or critique_result.all_clear_refused:
            obs = "; ".join(d.observation for d in critique_result.critical_defects)
            n_defects = len(critique_result.critical_defects)
            raise DeliveryError(
                f"Render critic rejected output sequence with {n_defects} critical defect(s): "
                f"{obs}; {critique_result.refusal_reason or 'grounded defects detected'}"
            )

        _assert_source_unchanged(source, ingested.source_sha256, "delivery publication")
        if current_render_request() != render_request_sha256:
            raise DeliveryError("render request changed before private candidate freeze")
        bundle.publish()
        from hawedit.contact_sheet import render_reel_contact_sheet

        render_reel_contact_sheet(
            bundle.final_dir / f"{clip.clip_id}.mp4",
            ass_path=bundle.final_dir / f"{clip.clip_id}.ass",
            edit_plan=visual_edit_plan,
            ffmpeg=ffmpeg,
        )
    except (
        DeliveryError,
        UndeliverableOrder,
        RenderError,
        BundleError,
        OSError,
        ValueError,
    ) as exc:
        try:
            bundle.discard()
        except BundleError as cleanup_error:
            exc = DeliveryError(
                "private bundle cleanup also failed: "
                f"{_safe_exception_text(str(cleanup_error), budget=512)}; original failure: "
                f"{_safe_exception_text(str(exc), budget=512)}"
            )
        log.finished("delivery", str(exc))
        return replace(
            run,
            render=StageSkipped(
                stage="render",
                reason=(
                    "render completed privately but was not published: "
                    f"{_safe_exception_text(str(exc), budget=1_024)}"
                ),
                blocked_by=("§2 atomic delivery bundle",),
            ),
            delivery=StageSkipped(
                stage="delivery",
                reason=_safe_exception_text(str(exc), budget=1_024),
                blocked_by=("§2 delivery set",),
            ),
        )

    if is_review_render:
        log.finished("delivery", "awaiting human review")
        review_mp4 = bundle_root / clip.clip_id / f"{clip.clip_id}.mp4"
        rendered = replace(rendered, path=str(review_mp4))
        return replace(
            run,
            clip=effective_clip,
            render=rendered,
            delivery=StageSkipped(
                stage="delivery",
                reason="awaiting human review",
                blocked_by=("human QC review",),
            ),
            billed_calls=tuple(billed_calls),
        )

    log.finished("delivery")
    rendered = replace(rendered, path=str(final_render))
    return replace(
        run,
        clip=effective_clip,
        render=rendered,
        delivery=Delivery(
            srt_path=str(final_srt),
            edl_path=str(final_edl),
            editing_json_path=str(final_json),
            measured_path=str(final_measured),
            edit_plan_path=str(final_plan),
        ),
        billed_calls=tuple(billed_calls),
    )


def run_pipeline(
    source: Path,
    work_dir: Path,
    media_id: str | None = None,
    transcript: RawTranscript | None = None,
    asr: CanonicalTranscriptProducer | None = None,
    diarizer: Diarizer | None = None,
    select_sentences: tuple[int, ...] = (),
    qc: Qc | None = None,
    verdict: JudgeVerdict | None = None,
    discover: Callable[[NormalizedTranscript], Sequence[Candidate]] | None = None,
    read_scenes: VideoUnderstanding | None = None,
    visual_composer: VisualComposer | None = None,
    visual_query: str | None = None,
    judge: EditorialJudge | None = None,
    screener: CandidateScreener | str | None = None,
    temporal_grounder: TemporalGrounder | None = None,
    subject_tracker: SubjectTracker | None = None,
    auto_select: bool = False,
    judge_top_n: int = 1,
    min_clip_ms: int = MIN_CANDIDATE_SPAN_MS,
    visual_fps: float | None = None,
    visual_max_frames: int = MAX_FRAMES_PER_WINDOW,
    ffmpeg: Path | None = None,
    on_event: EventSink = discard,
    speaker_tracker: SpeakerSubjectTracker | None = None,
    profile: str = "default",
    first_frame_gate: bool = False,
    min_face_share: float | None = None,
    eased_push: bool = False,
    visual_variety: bool = False,
    content_type: ContentType | str | None = None,
    silence_threshold_ms: int = 0,
    silence_target_gap_ms: int = 150,
    excise_fillers: bool = True,
    filler_tokens: Collection[str] | None = None,
    two_person_split: str = "auto",
    brand_kit: BrandKit | None = None,
    caption_style: CaptionStyle | str | None = None,
    keyword_emphasis: bool = True,
    visual_nonverbal: bool = False,
    hook_banner: HookBannerConfig | bool | None = None,
    hook_text: str | None = None,
    music_bed_path: Path | str | None = None,
    music_ducking_volume: float = 0.25,
    assemble: bool = False,
    b_roll: Sequence[BRollItem] | str | Path | None = None,
    config: EffectiveConfiguration | None = None,
    max_clips: int | None = None,
    min_separation_ms: int = DEFAULT_MIN_SEPARATION_MS,
    max_text_similarity: float = DEFAULT_MAX_TEXT_SIMILARITY,
    episode_id: str | None = None,
    ingest_threads: int = 1,
    output_dir: Path | None = None,
    clip_asr: CanonicalTranscriptProducer | None = None,
    clip_asr_pad_ms: int = CLIP_ASR_DEFAULT_PAD_MS,
    topic_candidates: bool = False,
    pairwise_comparator: PairwiseComparator | None = None,
    encoder: Encoder | str = Encoder.X264,
    non_face_layout: str = "fail",
    polish_captions: bool = False,
    condense: bool = False,
    cold_open: bool = False,
) -> PipelineRun:
    """Run §3 over one media file, as far as the available models allow."""
    started = time.monotonic()
    timings: dict[str, float] = {}
    stage_starts: dict[str, float] = {}

    def _record_event(event: RunEvent) -> None:
        now = time.monotonic()
        if event.state is RunState.STARTED:
            stage_starts[event.stage] = now
        elif event.stage in stage_starts:
            elapsed = max(0.0, now - stage_starts.pop(event.stage))
            timings[event.stage] = round(timings.get(event.stage, 0.0) + elapsed, 4)
        on_event(event)

    result = _run_pipeline_impl(
        source=source,
        work_dir=work_dir,
        media_id=media_id,
        transcript=transcript,
        asr=asr,
        diarizer=diarizer,
        select_sentences=select_sentences,
        qc=qc,
        verdict=verdict,
        discover=discover,
        read_scenes=read_scenes,
        visual_composer=visual_composer,
        visual_query=visual_query,
        judge=judge,
        screener=screener,
        temporal_grounder=temporal_grounder,
        subject_tracker=subject_tracker,
        auto_select=auto_select,
        judge_top_n=judge_top_n,
        min_clip_ms=min_clip_ms,
        visual_fps=visual_fps,
        visual_max_frames=visual_max_frames,
        ffmpeg=ffmpeg,
        on_event=_record_event,
        speaker_tracker=speaker_tracker,
        profile=profile,
        first_frame_gate=first_frame_gate,
        min_face_share=min_face_share,
        eased_push=eased_push,
        visual_variety=visual_variety,
        content_type=content_type,
        silence_threshold_ms=silence_threshold_ms,
        silence_target_gap_ms=silence_target_gap_ms,
        excise_fillers=excise_fillers,
        filler_tokens=filler_tokens,
        two_person_split=two_person_split,
        brand_kit=brand_kit,
        caption_style=caption_style,
        keyword_emphasis=keyword_emphasis,
        visual_nonverbal=visual_nonverbal,
        hook_banner=hook_banner,
        hook_text=hook_text,
        music_bed_path=music_bed_path,
        music_ducking_volume=music_ducking_volume,
        assemble=assemble,
        b_roll=b_roll,
        config=config,
        max_clips=max_clips,
        min_separation_ms=min_separation_ms,
        max_text_similarity=max_text_similarity,
        episode_id=episode_id,
        ingest_threads=ingest_threads,
        clip_asr=clip_asr,
        clip_asr_pad_ms=clip_asr_pad_ms,
        topic_candidates=topic_candidates,
        pairwise_comparator=pairwise_comparator,
        encoder=encoder,
        non_face_layout=non_face_layout,
        polish_captions=polish_captions,
        condense=condense,
        cold_open=cold_open,
    )
    now = time.monotonic()
    for stage, t0 in stage_starts.items():
        timings[stage] = round(timings.get(stage, 0.0) + max(0.0, now - t0), 4)
    timings["total"] = round(now - started, 4)
    if output_dir is not None:
        _export_output_dir(work_dir, result, output_dir)
    return replace(result, stage_timings_s=tuple(timings.items()))


def _pauses_between(ingested: IngestResult) -> tuple[tuple[int, int], ...]:
    """Silences between Stage 0's VAD speech regions, for §4.2's pause-based segmentation.

    §4.2 mandates segmenting on VAD pauses as well as punctuation, and this is where the two
    stages actually meet: the gaps are computed from the speech regions this run detected.
    """
    speech = ingested.speech
    return tuple(
        (speech[i].end_ms, speech[i + 1].start_ms)
        for i in range(len(speech) - 1)
        if speech[i + 1].start_ms > speech[i].end_ms
    )


def proxy_dimensions(source: Path, ffmpeg: Path | None) -> tuple[int, int]:
    """Source frame size, probed rather than assumed — the crop arithmetic depends on it."""
    output = probe_stream(source, "stream=width,height", ffmpeg, video_only=True)
    try:
        width, height = (int(value) for value in output.split("x")[:2])
    except ValueError as exc:
        raise IngestError(f"could not read frame dimensions from {source}: {output!r}") from exc
    return width, height


_proxy_dimensions = proxy_dimensions


def visible_cuda_devices() -> int:
    """How many CUDA devices this machine actually has. Separate so tests can replace it."""
    try:
        import torch
    except ImportError:  # pragma: no cover - the gpu extra is optional
        return 0
    count: int = torch.cuda.device_count()
    return count


def assert_devices_available(assignments: Mapping[str, str]) -> None:
    """Refuse a CUDA device this machine does not have, naming what §6 puts there.

    §6 assigns the video phase across two GPUs — `GPU 0 → VideoChat3-4B`, `GPU 1 → Embedding /
    Reranker / TimeLens2` — so the defaults below are two-GPU defaults. On a machine with fewer,
    a stage would otherwise die inside torch with a device-ordinal error that names neither the
    stage nor the remedy. Refusing here says both. D-137.
    """
    requested = {
        role: device
        for role, device in assignments.items()
        if device.startswith("cuda:") and device.split(":", 1)[1].isdigit()
    }
    if not requested:
        return
    available = visible_cuda_devices()
    missing = {
        role: device for role, device in requested.items() if int(device.split(":")[1]) >= available
    }
    if missing:
        named = "; ".join(f"{role} on {device}" for role, device in sorted(missing.items()))
        raise SystemExit(
            f"✗ this machine reports {available} CUDA device(s), and the run asks for {named}. "
            f"§6 assigns the video phase across two GPUs (GPU 0 → VideoChat3-4B, GPU 1 → "
            f"Embedding / Reranker / TimeLens2), so the defaults assume hawapc01's pair. On "
            f"fewer, pass the devices you have — e.g. --index-device cuda:0 --timelens-device "
            f"cuda:0 — and expect the video phase to serialise."
        )


def _embedding_revision(model_store: ModelStore) -> str | None:
    """The pinned commit of the embedding checkpoint, or `None` if it is not pinned.

    `None` rather than raising: an unpinned checkpoint must not *stop* a run, it must stop the
    embedding cache from claiming a match - vectors from a checkpoint nobody can name are not
    evidence that this run's weights produced them. `VisualComposer` disables the cache for
    `None`, so the run completes and simply re-embeds.

    Restored across the readiness merge, which requires one 40-hex revision and passed
    `revision_for(...)` straight into the composer - correct for a pinned checkpoint, fatal for
    an unpinned one. D-140.
    """
    from hawedit.models import RevisionNotPinned, SourceNotConfigured
    from hawedit.registry import REGISTRY

    entry = REGISTRY["Qwen3-VL-Embedding-2B"]
    try:
        return model_store.revision_for(model_store.source_for(entry))
    except (SourceNotConfigured, RevisionNotPinned):
        return None


def build_visual_composer(args: argparse.Namespace) -> VisualComposer:
    """Wire §3 Stage 2's index and Path B's reader onto the GPUs §6 assigns them.

    A separate function because the *wiring* is the decision, not the flag: the first version of
    D-137's test asserted the parsed defaults and reverting either model to `--visual-device` left
    it green. A default nothing reads is not an assignment. D-137.
    """
    from hawedit.models import ModelStore
    from hawedit.qwen_visual import QwenVisualEmbedder, QwenVisualReranker
    from hawedit.registry import REGISTRY
    from hawedit.video_reader import VideoChat3Reader

    model_store = ModelStore()
    embed_entry = REGISTRY["Qwen3-VL-Embedding-2B"]
    embed_dir = model_store.path_for(embed_entry)
    rerank_dir = model_store.path_for(REGISTRY["Qwen3-VL-Reranker-2B"])
    reader_dir = model_store.path_for(REGISTRY["MCG-NJU/VideoChat3-4B"])
    # §6, VIDEO PHASE: `GPU 0 -> VideoChat3-4B (segmented)` and `GPU 1 -> Embedding / Reranker /
    # TimeLens2 (sequential)`. All three used to take `--visual-device`, so on hawapc01 they landed
    # together on GPU 0 while GPU 1 held 1.3 GiB, and the real 38-minute run died with `CUDA out of
    # memory. Tried to allocate 21.83 GiB … 18.30 GiB is allocated by PyTorch`. Splitting them
    # freed 7.86 GiB on GPU 0. Measured 2026-08-09.
    return VisualComposer(
        QwenVisualEmbedder(embed_dir, device=args.index_device),
        lambda read: QwenVisualReranker(rerank_dir, read, device=args.index_device),
        lambda read, score: VideoChat3Reader(reader_dir, read, score, device=args.visual_device),
        keep=args.visual_keep,
        embedding_revision=_embedding_revision(model_store),
    )


_N = TypeVar("_N")


class HawEditArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that records which option destinations were explicitly passed on argv."""

    @overload
    def parse_known_args(
        self, args: Sequence[str] | None = None, namespace: None = None
    ) -> tuple[argparse.Namespace, list[str]]: ...

    @overload
    def parse_known_args(
        self, args: Sequence[str] | None, namespace: _N
    ) -> tuple[_N, list[str]]: ...

    @overload
    def parse_known_args(self, *, namespace: _N) -> tuple[_N, list[str]]: ...

    def parse_known_args(
        self,
        args: Sequence[str] | None = None,
        namespace: Any = None,
    ) -> tuple[Any, list[str]]:
        argv = list(args) if args is not None else sys.argv[1:]
        options_to_dest: dict[str, str] = {}
        for action in self._actions:
            for opt in action.option_strings:
                options_to_dest[opt] = action.dest

        explicit: set[str] = set()
        for token in argv:
            opt_name = token.split("=")[0]
            if opt_name in options_to_dest:
                explicit.add(options_to_dest[opt_name])

        ns, extra = super().parse_known_args(args=args, namespace=namespace)
        if not hasattr(ns, "_explicit_keys"):
            ns._explicit_keys = explicit
        else:
            ns._explicit_keys.update(explicit)
        return ns, extra


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError(f"expected non-negative integer, got {raw!r}")
    return value


def apply_desktop_pipeline_defaults(args: argparse.Namespace) -> None:
    """Populate multi-clip A2 desktop production defaults when --reels or --output-dir is set."""
    if not (getattr(args, "reels", False) or getattr(args, "output_dir", None) is not None):
        return
    if not getattr(args, "transcript", None) and not getattr(args, "omni_asr", False):
        args.omni_asr = True
    if (
        not getattr(args, "gemini", False)
        and not getattr(args, "vertex_project", None)
        and not getattr(args, "verdict", None)
    ):
        args.gemini = True
    if not getattr(args, "sentences", None) and not getattr(args, "auto_select", False):
        args.auto_select = True
    if getattr(args, "max_clips", None) is None:
        args.max_clips = 10
    if getattr(args, "ingest_threads", None) is None:
        args.ingest_threads = 0


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, built here so its defaults can be asserted without a run.

    §6 assigns the video phase across two GPUs, and the defaults below are that assignment.
    Extracted from `main` because a default nothing can read is a default nothing can hold to
    the blueprint — D-137's test asserts on the parsed values, not on a comment.
    """
    parser = HawEditArgumentParser(
        prog=program_name("hawedit.pipeline"),
        description="Run §3 over one media file, as far as it can go.",
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("--work-dir", type=Path, default=Path("work"))
    parser.add_argument("--media-id")
    parser.add_argument(
        "--transcript", type=Path, help="a transcript.raw.json to stand in for §3 Stage 1"
    )
    parser.add_argument(
        "--omni-asr",
        action="store_true",
        help="run canonical OmniASR LLM-7B + CTC-3B/Viterbi instead of supplying a transcript",
    )
    parser.add_argument(
        "--omni-asr-runtime",
        choices=("auto", "local", "wsl"),
        default="auto",
        help="OmniASR runtime; auto uses WSL2 on Windows and local inference elsewhere",
    )
    parser.add_argument("--wsl-distro", help="optional WSL distribution for canonical OmniASR")
    parser.add_argument(
        "--omni-asr-adapter",
        type=Path,
        help=(
            "a PEFT LoRA bundle to apply to the LLM decoder — a fine-tune of the canonical "
            "model. Only the decoder is adapted; CTC-3B and every timing stay untouched"
        ),
    )
    parser.add_argument(
        "--omni-asr-checkpoint",
        type=Path,
        help=(
            "a fused fine-tuned OmniASR-7B checkpoint on HawEdit's code allowlist (exact name, "
            "size and SHA-256) to draft with instead of the LoRA champion; also "
            "HAWEDIT_CHAMPION_CHECKPOINT. CTC-3B and every timing stay untouched (D-331)"
        ),
    )
    parser.add_argument(
        "--stock-decoder",
        action="store_true",
        help=(
            "draft with the base OmniASR decoder instead of the owner's fine-tuned champion. "
            "The champion is the default because the base hallucinates words it does not emit; "
            "asking for the base is a deliberate choice and is recorded in the transcript"
        ),
    )
    parser.add_argument(
        "--validate-asr",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "enable or explicitly disable the Stage 1 Qwen validator on escalated segments "
            "(D-341: disabled by default pending paired WER measurement)"
        ),
    )
    parser.add_argument(
        "--verdict", type=Path, help="a JudgeVerdict JSON document to stand in for Stage 4"
    )
    parser.add_argument(
        "--gemini",
        action="store_true",
        help="run Path A discovery and the Stage 4 Gemini judge (sends transcript data)",
    )
    parser.add_argument(
        "--vertex-project",
        help="route Path A and Stage 4 through Gemini on this Vertex AI project",
    )
    parser.add_argument("--vertex-location", default="global")
    parser.add_argument(
        "--visual",
        action="store_true",
        help="compose Qwen embedding/reranking and VideoChat3 over only the survivors",
    )
    parser.add_argument("--visual-query", help="Sorani visual retrieval query")
    parser.add_argument(
        "--visual-nonverbal",
        action="store_true",
        help="run Path B independent discovery using canonical non-verbal beats query (T4.2)",
    )
    parser.add_argument("--visual-keep", type=int, default=7)
    parser.add_argument("--visual-fps", type=float, default=None)
    parser.add_argument(
        "--visual-device",
        default="cuda:0",
        help="device for the Path B reader (VideoChat3-4B) — §6: GPU 0",
    )
    parser.add_argument(
        "--visual-max-frames",
        type=int,
        default=MAX_FRAMES_PER_WINDOW,
        help=(
            "most frames any planned window may hold; §3's ceiling by default and only "
            "lowerable. Measured on hawapc01, VideoChat3-4B reads at most 8 on a 3090 Ti "
            "(D-138); a lower ceiling means more, shorter windows (D-143)"
        ),
    )
    parser.add_argument(
        "--index-device",
        default="cuda:1",
        help="device for Stage 2 indexing (Qwen embedding + reranking) — §6: GPU 1",
    )
    parser.add_argument(
        "--auto-select",
        action="store_true",
        help="choose complete contiguous sentences contained by the best Stage 3 survivor",
    )
    parser.add_argument(
        "--assemble",
        action="store_true",
        help=(
            "assemble non-contiguous sentence highlights across an episode into a single "
            "coherent story reel (pro-edit T6, ADR D-262)"
        ),
    )
    parser.add_argument(
        "--diarize",
        action="store_true",
        help="run Stage 0 pyannote speaker diarization",
    )
    parser.add_argument(
        "--diarize-device",
        default="cpu",
        help="device for Stage 0 speaker diarization (pyannote) — §6: CPU",
    )
    parser.add_argument("--timelens", action="store_true", help="run TimeLens2 in Stage 5")
    parser.add_argument("--timelens-device", default="cuda:1")
    parser.add_argument(
        # Kept registered and hidden so D-258's inversion can answer an old invocation with a
        # sentence naming its replacement. Removed from the parser entirely, argparse would
        # answer "unrecognized arguments", which reads as a typo rather than as a decision.
        "--face-reframe",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--static-crop",
        action="store_true",
        help=(
            "hold the vertical crop at the centre of frame instead of tracking faces. The "
            "default tracks, because a centred crop was measured putting an empty wall on "
            "screen with both speakers cut off at the edges (D-258)"
        ),
    )
    parser.add_argument(
        "--min-face-share",
        type=float,
        default=None,
        help=(
            "minimum required face-detected and speaking-face presence share (default: 0.90 / 0.98)"
        ),
    )
    parser.add_argument(
        "--eased-push",
        action="store_true",
        help=(
            "use continuous eased push-ins (1.00->1.08) per shot instead of alternating "
            "mechanical punch-in jumps (Task T2.6)"
        ),
    )
    parser.add_argument(
        "--visual-variety",
        action="store_true",
        help=(
            "break candidate judging ties using source cuts per second within the span "
            "(Task T4.6; default off)"
        ),
    )
    parser.add_argument(
        "--content-type",
        choices=[c.value for c in ContentType],
        default="podcast",
        help=(
            "source content format profile driving editorial defaults (Task T4.5, ADR D-265): "
            "podcast (default), interview, news, social"
        ),
    )
    parser.add_argument(
        "--silence-threshold-ms",
        type=int,
        default=0,
        help=(
            "pause duration threshold in ms above which dead air is tightened "
            "(Task T3.3, ADR D-266; default 0 = disabled)"
        ),
    )
    parser.add_argument(
        "--silence-target-gap-ms",
        type=int,
        default=150,
        help="target pause duration in ms to retain when tightening dead air (default: 150)",
    )
    parser.add_argument(
        "--excise-fillers",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "excise conversational Kurdish filler words ('یەعنی', 'وەڵا', etc.) "
            "and tighten dead air"
        ),
    )
    parser.add_argument(
        "--two-person-split",
        choices=("auto", "always", "never"),
        default="auto",
        help=(
            "stacked top/bottom split screen layout for rapid conversational exchanges "
            "(Task T2.12): auto (default: triggers when turns < 4.0s), always, or never"
        ),
    )
    parser.add_argument(
        "--preset",
        choices=("broadcast", "viral", "split"),
        default=None,
        help=(
            "high-level production preset (Task T5.1): broadcast (studio multi-cam safe framing "
            "and clean editorial subtitles), viral (punchy popup karaoke with silence tightening), "
            "or split (two-person stacked split-screen)"
        ),
    )
    parser.add_argument(
        "--brand-kit",
        type=str,
        default=None,
        help="path to brand kit JSON configuration file (Task T2.13, ADR D-268)",
    )
    parser.add_argument(
        "--speaker-metadata",
        type=str,
        default=None,
        help="path to speaker metadata JSON file or inline JSON string (Task T2.13)",
    )
    parser.add_argument(
        "--logo",
        type=str,
        default=None,
        help="path to logo watermark image overlay (Task T2.13)",
    )
    parser.add_argument(
        "--progress-bar",
        action="store_true",
        help="burn a bottom-edge dynamic viewer retention progress bar into the video (Task T2.13)",
    )
    parser.add_argument(
        "--end-card",
        action="store_true",
        help="append a 2-second outro card with Kurdish call-to-action (Task T2.13)",
    )
    parser.add_argument(
        "--caption-style",
        choices=[member.value for member in CaptionStyle],
        default=None,
        help="caption rendering style (line, word_highlight, viral_popup, rtl_word_highlight)",
    )
    parser.add_argument(
        "--keyword-emphasis",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="highlight key Kurdish emphasis words (names, numbers, alerts) in accent neon colors",
    )
    parser.add_argument(
        "--hook-banner",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="render a top headline banner badge for the first 3.5s hook (ADR D-273)",
    )
    parser.add_argument(
        "--hook-text",
        type=str,
        default=None,
        help="override text for top headline hook banner",
    )
    parser.add_argument(
        "--music-bed",
        type=str,
        default=None,
        help="path to background audio/music loop with auto-sidechain ducking",
    )
    parser.add_argument(
        "--music-ducking-volume",
        type=float,
        default=0.25,
        help="background music volume level under dialogue during ducking (default: 0.25)",
    )
    parser.add_argument(
        "--b-roll",
        type=str,
        default=None,
        help="path to B-roll cutaway media file or JSON specification (Task 5, ADR D-273)",
    )
    parser.add_argument(
        "--confidential", action="store_true", help="mark the source as confidential"
    )
    parser.add_argument(
        "--zero-data-retention",
        action="store_true",
        help="confirm the configured Gemini/Vertex route has zero-data-retention",
    )
    parser.add_argument(
        "--zdr-confirmed-by", default="", help="person who verified zero-data-retention"
    )
    parser.add_argument(
        "--judge-top-n",
        type=int,
        # `None`, not the default value, so an explicit request can be told apart from an
        # absent one — which is what lets the flag be refused where it could not act.
        default=None,
        help=(
            f"how many Stage 3 survivors Stage 4 scores before the best passing one is cut "
            f"(default {DEFAULT_JUDGE_TOP_N}; each is one billed request; requires "
            f"--auto-select)"
        ),
    )
    parser.add_argument(
        "--screener",
        choices=("none", "gemini-flash", "jev"),
        default="none",
        help=(
            "pre-screen candidate spans using fast System One models before Stage 4 judging (D-275)"
        ),
    )
    parser.add_argument(
        "--min-clip-seconds",
        type=float,
        # `None` rather than the value, so "the operator asked for the default" and "the
        # operator asked for 30" are the same run and neither needs special-casing below.
        default=None,
        help=(
            f"the shortest span Stage 4 will score, in seconds (default "
            f"{MIN_CANDIDATE_SPAN_MS // 1_000}, D-254). Lower it only for a source genuinely "
            f"shorter than the target: below it a clip is a fragment, and the judge scores it "
            f"as one"
        ),
    )
    parser.add_argument("--sentences", help="comma-separated sentence indexes to cut, e.g. 0,1")
    parser.add_argument(
        "--qc-record",
        type=str,
        default=None,
        help="path to a JSON file or inline JSON string carrying human review record (Task T1.3)",
    )
    parser.add_argument(
        "--profile",
        choices=("default", "production"),
        default="default",
        help=(
            "execution profile; production refuses delivery if any stage was skipped or unreviewed"
        ),
    )
    parser.add_argument(
        "--max-clips",
        type=int,
        default=None,
        help="maximum number of distinct shippable clips to produce for the episode (AC-19)",
    )
    parser.add_argument(
        "--min-separation-ms",
        type=int,
        default=DEFAULT_MIN_SEPARATION_MS,
        help=(
            f"minimum temporal separation in ms between episode clips "
            f"(default: {DEFAULT_MIN_SEPARATION_MS})"
        ),
    )
    parser.add_argument(
        "--max-text-similarity",
        type=float,
        default=DEFAULT_MAX_TEXT_SIMILARITY,
        help=(
            f"maximum n-gram text similarity between episode clips "
            f"(default: {DEFAULT_MAX_TEXT_SIMILARITY})"
        ),
    )
    parser.add_argument(
        "--episode-id",
        type=str,
        default=None,
        help="custom identifier for the episode delivery manifest",
    )
    parser.add_argument(
        "--reels",
        action="store_true",
        help="enable one-command desktop multi-clip reel production (A2, D-336)",
    )
    parser.add_argument(
        "--strict-runtime",
        action="store_true",
        help="enforce sealed WSL runtime receipt and strict controls (A3, D-337)",
    )
    parser.add_argument(
        "--ingest-threads",
        type=_non_negative_int,
        default=None,
        help="ffmpeg worker threads for Stage 0 ingest (0=auto, default 1 or 0 under --reels)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="export delivered clip .mp4 files and .mp4.measured.json sidecars here",
    )
    parser.add_argument(
        "--clip-scoped-asr",
        action="store_true",
        help=(
            "D-340: use --transcript for draft selection and run --omni-asr final ASR only "
            "on padded regions containing chosen clips"
        ),
    )
    parser.add_argument(
        "--clip-asr-pad-ms",
        type=int,
        default=None,
        help=(
            f"context pad in ms around chosen clip spans when --clip-scoped-asr is active "
            f"({CLIP_ASR_MIN_PAD_MS}..{CLIP_ASR_MAX_PAD_MS}, default {CLIP_ASR_DEFAULT_PAD_MS})"
        ),
    )
    parser.add_argument(
        "--topic-candidates",
        action="store_true",
        help="run zero-API MIT TextTiling topic segmentation as an additive Stage 3 source (D-345)",
    )
    parser.add_argument(
        "--encoder",
        choices=("auto", "h264_nvenc", "libx264"),
        default="libx264",
        help=(
            "H.264 video encoder (D-357): libx264 (default), h264_nvenc (strict fail-stop if "
            "unavailable), or auto (probe NVENC once, else libx264)"
        ),
    )
    parser.add_argument(
        "--non-face-layout",
        choices=("fail", "blurred_fill"),
        default="fail",
        help=(
            "behavior when subject tracking detects zero faces in a clip (D-357): "
            "fail (default strict fail-stop in production) or blurred_fill"
        ),
    )
    parser.add_argument(
        "--polish-captions",
        action="store_true",
        help=(
            "polish display-layer Sorani captions on chosen clips only (deduplicates CTC "
            "micro-stutters and applies guarded spelling fixes without mutating raw.json; D-358)"
        ),
    )
    parser.add_argument(
        "--condense",
        action="store_true",
        help=(
            "condense long multi-sentence clips by dropping low-energy middle tangent sentences "
            "down to viral 30-48s pacing while preserving hook and payoff sentences (D-378)"
        ),
    )
    parser.add_argument(
        "--cold-open",
        action="store_true",
        help=(
            "prepend a 1.8-3.4s peak payoff cold-open hook teaser on clean E3 word boundaries "
            "before the main story body (D-378)"
        ),
    )
    parser.add_argument("--json", action="store_true", help="print the run report as JSON")
    return parser


def _load_persisted_verdict(path: Path) -> JudgeVerdict:
    """Read one local verdict within the same byte budget as a live provider response."""
    try:
        with path.open("rb") as stream:
            payload = stream.read(MAX_PERSISTED_VERDICT_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read persisted verdict {path}: {exc}") from exc
    if len(payload) > MAX_PERSISTED_VERDICT_BYTES:
        raise ValueError(
            f"persisted verdict exceeds {MAX_PERSISTED_VERDICT_BYTES} bytes; refusing "
            "oversized Stage 4 evidence"
        )
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"persisted verdict is not valid UTF-8: {exc}") from exc
    return JudgeVerdict.from_json(text)


def main(argv: list[str] | None = None) -> int:
    """`python -m hawedit.pipeline <video> [--transcript t.json] [--sentences 0,1]`.

    Exits non-zero on an incomplete run. A partial pipeline that exited 0 would be indis-
    tinguishable from a working one to anything scripting it.
    """
    use_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.json:
        return _run_from_args(args, sys.stdout)
    # `--json` promises one JSON document on stdout, and stdout is shared with every library
    # this run loads. Measured on the real 38-minute run: two bare `print`s from
    # `transformers/utils/auto_docstring.py` put 580 bytes ahead of the report and `json.loads`
    # raised at character 0. The report owns the stream; everything else goes to stderr. D-119.
    with machine_readable_stdout() as report_stream:
        return _run_from_args(args, report_stream)


def _build_and_run(
    args: argparse.Namespace,
    on_event: EventSink = discard,
    *,
    judge_transport: Transport | None = None,
    screener_transport: ScreenerTransport | None = None,
) -> PipelineRun:
    """Validate `args`, build every §3 producer they name, and run the pipeline.

    Everything `_run_from_args` used to do between parsing and reporting, extracted so a second
    caller can drive the identical producer wiring — the same `--gemini`/`--visual`/`--omni-asr`
    branches, the same mutual-exclusion checks — without re-deriving any of it.
    `durable_workflow.py`'s DBOS step is that second caller: it needs `on_event` wired to a
    durable sink and it needs the same exceptions this raises (`_run_from_args` still catches
    them; nothing about what is raised or when changed here, only where the try/except now
    sits). D-A2.

    Injected judge and screener transports are separate routes. Guarded judging refuses
    implicit screening egress; supplying callbacks does not itself authenticate spending.

    The body is `main`'s, not this branch's: `main` kept editing this logic in place while this
    branch had moved it, so the merge took `main`'s newer validation wholesale and re-added only
    the `on_event` wiring the extraction exists for.

    Raises:
        Exactly what `run_pipeline` raises, plus `ValueError` for a combination of flags that
        cannot produce a coherent run.
    """
    apply_desktop_pipeline_defaults(args)
    if args.stock_decoder and args.omni_asr_adapter:
        raise ValueError(
            "--stock-decoder and --omni-asr-adapter ask for different decoders; pick one"
        )

    if args.stock_decoder and not args.omni_asr:
        raise ValueError("--stock-decoder applies only to a Stage 1 run; it needs --omni-asr")

    # D-331: a fused champion is a third decoder choice, never combined with the other two.
    if (args.omni_asr_checkpoint or os.environ.get("HAWEDIT_CHAMPION_CHECKPOINT", "").strip()) and (
        args.omni_asr_adapter or args.stock_decoder
    ):
        raise ValueError(
            "--omni-asr-checkpoint (or HAWEDIT_CHAMPION_CHECKPOINT) cannot be combined with "
            "--omni-asr-adapter or --stock-decoder; pick one decoder"
        )

    if args.face_reframe:
        # First, ahead of every other check: an obsolete flag is a fact about the invocation
        # rather than about a combination, and answering it after an unrelated prerequisite
        # sends the operator to fix the wrong thing. Removed from the parser entirely, argparse
        # would say "unrecognized arguments", which reads as a typo instead of a decision.
        # D-258 inverted it.
        raise ValueError(
            "--face-reframe is now the default and the flag is gone; pass --static-crop for "
            "the old centred behaviour"
        )

    effective_cfg = resolve_effective_configuration_from_args(args)
    args.content_type = effective_cfg.content_type.value
    args.caption_style = effective_cfg.caption_style.value
    args.silence_threshold_ms = effective_cfg.silence_threshold_ms
    args.silence_target_gap_ms = effective_cfg.silence_target_gap_ms
    args.excise_fillers = effective_cfg.excise_fillers
    args.two_person_split = effective_cfg.two_person_split
    args.hook_banner = effective_cfg.hook_banner
    if effective_cfg.brand_kit:
        args.brand_kit = effective_cfg.brand_kit
    if effective_cfg.logo:
        args.logo = effective_cfg.logo
    if effective_cfg.speaker_metadata:
        args.speaker_metadata = effective_cfg.speaker_metadata

    clip_scoped_asr = bool(getattr(args, "clip_scoped_asr", False))
    clip_asr_pad_ms = getattr(args, "clip_asr_pad_ms", None)
    if clip_scoped_asr and not (args.transcript and args.omni_asr):
        raise ValueError(
            "--clip-scoped-asr requires both --omni-asr and a --transcript draft source"
        )
    if clip_asr_pad_ms is not None and not clip_scoped_asr:
        raise ValueError("--clip-asr-pad-ms requires --clip-scoped-asr")
    if clip_asr_pad_ms is not None and (
        isinstance(clip_asr_pad_ms, bool)
        or not (CLIP_ASR_MIN_PAD_MS <= clip_asr_pad_ms <= CLIP_ASR_MAX_PAD_MS)
    ):
        raise ValueError("--clip-asr-pad-ms must be between 3000 and 5000")
    if args.transcript and args.omni_asr and not clip_scoped_asr:
        raise ValueError("--transcript and --omni-asr are mutually exclusive Stage 1 sources")
    if (
        args.omni_asr_runtime != "auto" or args.wsl_distro or args.omni_asr_adapter
    ) and not args.omni_asr:
        raise ValueError(
            "--omni-asr-runtime, --wsl-distro and --omni-asr-adapter require --omni-asr"
        )
    if args.omni_asr_checkpoint and not args.omni_asr:
        raise ValueError("--omni-asr-checkpoint requires --omni-asr")
    if getattr(args, "validate_asr", None) is not None and not args.omni_asr:
        raise ValueError("--validate-asr and --no-validate-asr need --omni-asr")
    if args.gemini and args.vertex_project:
        raise ValueError("--gemini and --vertex-project are mutually exclusive cloud routes")
    if (args.gemini or args.vertex_project) and args.verdict:
        raise ValueError("cloud judging and --verdict are mutually exclusive Stage 4 sources")
    if (args.gemini or args.vertex_project) and not (args.transcript or args.omni_asr):
        raise ValueError("cloud discovery requires --transcript or --omni-asr")
    if args.sentences and not (args.transcript or args.omni_asr):
        raise ValueError("--sentences requires --transcript or --omni-asr")
    if args.verdict and (not (args.transcript or args.omni_asr) or not args.sentences):
        raise ValueError("--verdict requires a Stage 1 source and --sentences")
    if args.visual and not (args.transcript or args.omni_asr):
        raise ValueError("--visual requires --transcript or --omni-asr")
    if getattr(args, "topic_candidates", False) and not (args.transcript or args.omni_asr):
        raise ValueError("--topic-candidates requires --transcript or --omni-asr")
    if args.visual_query is not None and not args.visual:
        raise ValueError("--visual-query requires --visual")
    if args.visual_query is not None and not normalize_sorani(args.visual_query).strip():
        raise ValueError("--visual-query must contain non-whitespace Sorani retrieval text")
    if getattr(args, "visual_nonverbal", False):
        args.visual = True
    if args.visual and not (
        args.visual_query
        or args.gemini
        or args.vertex_project
        or getattr(args, "visual_nonverbal", False)
    ):
        raise ValueError("--visual without Path A requires --visual-query")
    if getattr(args, "max_clips", None) is not None:
        if args.max_clips < 1:
            raise ValueError("--max-clips must be at least 1")
        if not args.sentences and not args.auto_select:
            args.auto_select = True
        if args.judge_top_n is None:
            args.judge_top_n = max(DEFAULT_JUDGE_TOP_N, args.max_clips * 2)
    if getattr(args, "min_separation_ms", None) is not None and args.min_separation_ms < 0:
        raise ValueError("--min-separation-ms must be non-negative")
    if getattr(args, "max_text_similarity", None) is not None and not (
        0.0 <= args.max_text_similarity <= 1.0
    ):
        raise ValueError("--max-text-similarity must be between 0.0 and 1.0")

    if args.judge_top_n is not None and not args.auto_select:
        # Accepting it here would silently do nothing: the loop exists only on the automatic
        # path, because `--sentences` is a decision the operator already made and re-ranking
        # it would judge footage they did not ask for. An operator who passed
        # `--judge-top-n 5` would believe five candidates were considered. §1: fail visible.
        raise ValueError(
            "--judge-top-n requires --auto-select; with --sentences the span is already "
            "chosen and only that one is judged"
        )
    if args.judge_top_n is not None and args.judge_top_n < 1:
        raise ValueError("--judge-top-n must be at least 1")

    if getattr(args, "screener", "none") != "none" and not args.auto_select:
        raise ValueError(
            "--screener requires --auto-select; with --sentences the span is already chosen"
        )
    if (
        judge_transport is not None
        and getattr(args, "screener", "none") != "none"
        and screener_transport is None
    ):
        raise ValueError(
            "Guarded generation requires a separately authorized screener transport; "
            "the judge policy does not authorize an independent Flash or TypeSafe route"
        )

    if args.min_clip_seconds is not None and args.min_clip_seconds <= 0:
        raise ValueError("--min-clip-seconds must be greater than 0")
    if args.qc_record and not (args.sentences or args.auto_select):
        raise ValueError("--qc-record requires --sentences or --auto-select")
    visual_query = args.visual_query.strip() if args.visual_query is not None else ""
    # Path B is a producer only when it has something to retrieve against. `--visual`
    # alone plans windows but cannot rank or surface one, so accepting it for auto-selection
    # pays all of Stage 0 for an outcome argv already proves impossible. Path A can either
    # produce directly or anchor the optional Path B query. D-177, D-271.
    stage_3_can_produce = bool(args.gemini or args.vertex_project) or bool(
        args.visual and (visual_query or getattr(args, "visual_nonverbal", False))
    )
    if args.auto_select and not stage_3_can_produce:
        raise ValueError(
            "--auto-select needs a Stage 3 producer that can actually produce: "
            "--gemini/--vertex-project for Path A, or --visual with --visual-query so "
            "Stage 2 has something to retrieve against. --visual alone cannot rank a "
            "window."
        )
    if args.auto_select and not (args.transcript or args.omni_asr):
        raise ValueError("--auto-select requires --transcript or --omni-asr")
    if args.timelens and not (args.sentences or args.auto_select):
        raise ValueError("--timelens requires --sentences or --auto-select")

    if (args.confidential or args.zero_data_retention or args.zdr_confirmed_by) and not (
        args.gemini or args.vertex_project
    ):
        raise ValueError("governance flags apply only with a Gemini or Vertex route")

    screener = (
        get_screener(getattr(args, "screener", None), transport=screener_transport)
        if screener_transport is not None
        else getattr(args, "screener", None)
    )
    transcript = (
        RawTranscript.from_json(args.transcript.read_text(encoding="utf-8"))
        if args.transcript
        else None
    )
    verdict = _load_persisted_verdict(args.verdict) if args.verdict else None
    selection = tuple(int(i) for i in args.sentences.split(",")) if args.sentences else ()

    discover = None
    judge = None
    governance = None
    if args.gemini or args.vertex_project:
        from hawedit.gemini import GeminiJudge, Governance, VertexGeminiJudge
        from hawedit.path_a import PathADiscovery

        governance = Governance(
            confidential=args.confidential,
            zero_data_retention=args.zero_data_retention,
            confirmed_by=args.zdr_confirmed_by,
        )
        judge = (
            VertexGeminiJudge(
                args.vertex_project,
                location=args.vertex_location,
                governance=governance,
                transport=judge_transport,
            )
            if args.vertex_project
            else GeminiJudge(governance=governance, transport=judge_transport)
        )
        path_a = PathADiscovery(client=judge)
        discover = path_a.discover

    canonical_asr = None
    if args.omni_asr:
        from hawedit.asr import (
            create_omni_asr_producer,
            discover_default_champion_checkpoint,
            resolve_champion_adapter,
            resolve_champion_checkpoint,
        )

        # The champion drafts everything unless the operator deliberately says otherwise. Its
        # absence raises rather than falling back to the base decoder: the owner's Champion
        # Supremacy canon (2026-08-11, FINAL) forbids a quiet divert, and the measured reason is
        # that the base emits hallucinations the champion does not. An explicit --stock-decoder
        # is still allowed, because a deliberate choice is not a divert.
        adapter = args.omni_asr_adapter
        # A fused champion (flag or HAWEDIT_CHAMPION_CHECKPOINT) replaces the LoRA default; the
        # preflight above already refused it beside an adapter or --stock-decoder. D-331.
        checkpoint = args.omni_asr_checkpoint
        if checkpoint is None and adapter is None and not args.stock_decoder:
            checkpoint = resolve_champion_checkpoint()
        if checkpoint is None and adapter is None and not args.stock_decoder:
            checkpoint = discover_default_champion_checkpoint()
        if adapter is None and checkpoint is None and not args.stock_decoder:
            adapter = resolve_champion_adapter()
        canonical_asr = create_omni_asr_producer(
            args.omni_asr_runtime,
            distro=args.wsl_distro,
            lora_adapter=adapter,
            fused_checkpoint=checkpoint,
            strict_runtime=bool(getattr(args, "strict_runtime", False)),
            validate_hard_segments=bool(getattr(args, "validate_asr", False)),
        )

    assert_devices_available(
        {
            **({"the Path B reader": args.visual_device} if args.visual else {}),
            **({"Stage 2 indexing": args.index_device} if args.visual else {}),
            **({"TimeLens2": args.timelens_device} if args.timelens else {}),
        }
    )

    visual_composer = None
    if args.visual:
        visual_composer = build_visual_composer(args)

    temporal_grounder = None
    if args.timelens:
        from hawedit.models import ModelStore
        from hawedit.registry import REGISTRY
        from hawedit.video_grounding import TimeLens2Grounder
        from hawedit.video_input import extract_window_frames

        temporal_grounder = TimeLens2Grounder(
            ModelStore().path_for(REGISTRY["MCG-NJU/TimeLens2-4B"]),
            lambda window: extract_window_frames(
                args.source,
                window,
                args.work_dir / "timelens" / "frames" / window.window_id.replace(":", "_"),
            ),
            device=args.timelens_device,
        )

    # Tracking is what an operator gets without asking. Measured on the real 20-minute
    # episode: the centred crop rendered an empty wall and table with both speakers cut off at
    # the edges, and the identical run with tracking rendered a usable clip. A default that
    # produces something nobody would post is not a default. D-258.
    #
    # Only when sentences exist to reframe: `run_pipeline` reaches Stage 6 only through a
    # selection, and constructing a tracker for a run that stops at Stage 2 would import
    # OpenCV to do nothing.
    subject_tracker = None
    reframe_degraded: str | None = None
    if not args.static_crop and (args.sentences or args.auto_select):
        try:
            from hawedit.reframe import OpenCvFaceTracker
        except ImportError as exc:
            # §1 is fail visible, not silent. Falling back without saying so would leave an
            # operator comparing two runs that differ in framing for no stated reason.
            reframe_degraded = (
                f"face tracking is the default but OpenCV is not installed ({exc}); the crop "
                f"was held at the centre of frame. Install the media extra, or pass "
                f"--static-crop to ask for this deliberately."
            )
        else:
            subject_tracker = OpenCvFaceTracker()
    if reframe_degraded is not None:
        print(f"NOTE reframe: {reframe_degraded}", file=sys.stderr)

    diarizer = None
    speaker_tracker = None
    if args.diarize:
        from hawedit.pyannote_adapter import create_diarizer

        diarizer = create_diarizer(device=args.diarize_device)
        if not args.static_crop and (args.sentences or args.auto_select):
            try:
                from hawedit.reframe import MotionSpeakerTracker

                speaker_tracker = MotionSpeakerTracker()
            except ImportError:
                speaker_tracker = None

    qc: Qc | None = None
    if args.qc_record:
        rec_path = Path(args.qc_record)
        rec_text = rec_path.read_text(encoding="utf-8") if rec_path.is_file() else args.qc_record
        parsed_record = QcRecord.from_json(rec_text)
        qc = Qc.from_record(parsed_record)

    brand_kit: BrandKit | None = None
    if args.brand_kit or args.logo or args.progress_bar or args.end_card or args.speaker_metadata:
        base_kit = BrandKit.from_json(Path(args.brand_kit)) if args.brand_kit else BrandKit()
        speakers = dict(base_kit.speaker_metadata)
        if args.speaker_metadata:
            spk_p = Path(args.speaker_metadata)
            raw_spk_text = (
                spk_p.read_text(encoding="utf-8") if spk_p.is_file() else args.speaker_metadata
            )
            try:
                parsed_spk = json.loads(raw_spk_text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"malformed speaker metadata JSON: {exc}") from exc
            if not isinstance(parsed_spk, dict):
                raise ValueError("speaker metadata JSON must be an object")
            for k, v in parsed_spk.items():
                if isinstance(v, dict):
                    speakers[k] = SpeakerBio.from_dict(v)
                elif isinstance(v, str):
                    speakers[k] = SpeakerBio(name_ckb=v.strip())

        logo_path = Path(args.logo) if args.logo else base_kit.logo_path
        pb_config = (
            replace(
                base_kit.progress_bar,
                enabled=True,
                color=("#FFD700" if not args.brand_kit else base_kit.progress_bar.color),
                position=("top" if not args.brand_kit else base_kit.progress_bar.position),
            )
            if args.progress_bar
            else base_kit.progress_bar
        )
        ec_config = replace(base_kit.end_card, enabled=True) if args.end_card else base_kit.end_card
        brand_kit = replace(
            base_kit,
            speaker_metadata=speakers,
            logo_path=logo_path,
            progress_bar=pb_config,
            end_card=ec_config,
        )
        brand_kit.assert_valid()

    return run_pipeline(
        args.source,
        args.work_dir,
        media_id=args.media_id,
        transcript=transcript,
        asr=None if clip_scoped_asr else canonical_asr,
        clip_asr=canonical_asr if clip_scoped_asr else None,
        clip_asr_pad_ms=(
            clip_asr_pad_ms if clip_asr_pad_ms is not None else CLIP_ASR_DEFAULT_PAD_MS
        ),
        diarizer=diarizer,
        select_sentences=selection,
        qc=qc,
        verdict=verdict,
        discover=discover,
        visual_composer=visual_composer,
        visual_query=args.visual_query,
        judge=judge,
        temporal_grounder=temporal_grounder,
        subject_tracker=subject_tracker,
        speaker_tracker=speaker_tracker,
        auto_select=args.auto_select,
        judge_top_n=(DEFAULT_JUDGE_TOP_N if args.judge_top_n is None else args.judge_top_n),
        min_clip_ms=(
            MIN_CANDIDATE_SPAN_MS
            if args.min_clip_seconds is None
            else round(args.min_clip_seconds * 1_000)
        ),
        visual_fps=args.visual_fps,
        visual_max_frames=args.visual_max_frames,
        on_event=on_event,
        profile=getattr(args, "profile", "default"),
        eased_push=args.eased_push,
        visual_variety=args.visual_variety,
        content_type=getattr(args, "content_type", "podcast"),
        silence_threshold_ms=getattr(args, "silence_threshold_ms", 0),
        silence_target_gap_ms=getattr(args, "silence_target_gap_ms", 150),
        excise_fillers=getattr(args, "excise_fillers", True),
        two_person_split=getattr(args, "two_person_split", "auto"),
        brand_kit=brand_kit,
        min_face_share=getattr(args, "min_face_share", None),
        caption_style=getattr(args, "caption_style", None),
        keyword_emphasis=getattr(args, "keyword_emphasis", True),
        visual_nonverbal=getattr(args, "visual_nonverbal", False),
        hook_banner=getattr(args, "hook_banner", None),
        hook_text=getattr(args, "hook_text", None),
        music_bed_path=getattr(args, "music_bed", None),
        music_ducking_volume=getattr(args, "music_ducking_volume", 0.25),
        assemble=getattr(args, "assemble", False)
        or (getattr(args, "profile", "default") == "production"),
        config=effective_cfg,
        max_clips=getattr(args, "max_clips", None),
        min_separation_ms=getattr(args, "min_separation_ms", DEFAULT_MIN_SEPARATION_MS),
        max_text_similarity=getattr(args, "max_text_similarity", DEFAULT_MAX_TEXT_SIMILARITY),
        episode_id=getattr(args, "episode_id", None),
        screener=screener,
        b_roll=getattr(args, "b_roll", None),
        ingest_threads=(
            1 if getattr(args, "ingest_threads", None) is None else args.ingest_threads
        ),
        output_dir=getattr(args, "output_dir", None),
        topic_candidates=getattr(args, "topic_candidates", False),
        encoder=getattr(args, "encoder", "libx264"),
        non_face_layout=getattr(args, "non_face_layout", "fail"),
        polish_captions=bool(getattr(args, "polish_captions", False)),
        condense=bool(getattr(args, "condense", False)),
        cold_open=bool(getattr(args, "cold_open", False)),
    )


# `build_and_run` raises through here; the CLI is the one caller that turns a raised exception
# into a printed line and an exit code rather than propagating it, so the catch stays here and
# not inside `build_and_run` — a second caller (`durable.py`) needs the exception itself, not
# stderr and a 2.
BUILD_ERRORS: Final[tuple[type[Exception], ...]] = (
    BrandKitError,
    CredentialError,
    FileExistsError,
    FileNotFoundError,
    GeminiUnavailable,
    IngestError,
    KeyError,
    RawTranscriptImmutable,
    RuntimeError,
    TypeError,
    ValueError,
)
_BUILD_ERRORS = BUILD_ERRORS
build_and_run = _build_and_run


def cli_json_report(run: PipelineRun) -> dict[str, Any]:
    """Serialize one PipelineRun plus wall-clock stage timings for --json CLI output."""
    payload = run.to_dict()
    if run.stage_timings_s:
        payload["stage_timings_s"] = dict(run.stage_timings_s)
    return payload


def _run_from_args(args: argparse.Namespace, report_stream: TextIO) -> int:
    """Everything after argument parsing. `report_stream` is where the one document goes."""
    try:
        run = _build_and_run(args)
    except BUILD_ERRORS as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(cli_json_report(run), ensure_ascii=False, indent=2), file=report_stream)
    else:
        _print_report(run)
    return 0 if run.complete else 1


def _print_report(run: PipelineRun) -> None:
    print(f"media   {run.media_id}")
    if not isinstance(run.ingest, StageSkipped) and run.ingest is not None:
        turns = run.ingest.diarization
        diarization = (
            f"{len(turns)} diarization turn(s) / {len({turn.speaker for turn in turns})} speaker(s)"
            if turns is not None
            else "diarization unavailable"
        )
        print(
            f"stage 0 {run.ingest.duration_ms} ms · {len(run.ingest.shot_cuts_ms)} shot cut(s) · "
            f"{len(run.ingest.speech)} speech region(s) · {diarization}"
        )
    if run.visual_windows:
        # Printed even though `visual_index` is skipped just below. Stage 2's visual half is
        # two things, and only one of them is blocked; a report that showed the skip alone
        # would say a stage did nothing when part of it ran on this video.
        frames = sum(w.frame_count for w in run.visual_windows)
        suffix = (
            f" · {len(run.visual_index.survivors)} reranked survivor(s)"
            if isinstance(run.visual_index, VisualDiscoveryResult)
            else " · local visual retrieval not enabled"
        )
        print(
            f"stage 2 {len(run.visual_windows)} scene window(s) · {frames} frame(s) at "
            f"{run.visual_windows[0].fps} fps{suffix}"
        )
    ran = run._discovery_ran()
    if ran is not None:
        # D-111's finding, one representation over. That entry fixed `report["discovery"]`
        # reading `null` whether Stage 3 produced candidates or was never attempted — "a stage
        # reporting nothing about itself is the silent case" — and fixed it only in the JSON.
        # The printed report, which is what the documented invocation produces, said nothing
        # about Stage 3 at all: a *skipped* discovery printed a SKIPPED line, a *successful* one
        # printed nothing. Measured on the real 38-minute run with `--visual`: the JSON carried
        # `discovery: {skipped: false, candidates: 7}` and the 14-line printed report went
        # straight from Stage 2's survivors to §4.2's sentences. D-183.
        #
        # Read off `_discovery_ran`, not recounted here, so the two reports cannot disagree
        # about what the same run did.
        by_path = " · ".join(f"{path} {count}" for path, count in sorted(ran["by_path"].items()))
        # §5: "Rejection is a first-class outcome … that set is your only measure of recall."
        # Printed even at zero — the set was computed, so 0 is a measurement, and a line that
        # appears only when something was rejected cannot be told from one that never ran.
        rejected = " · ".join(
            f"{path} {count}" for path, count in sorted(run._rejected_by_path().items())
        )
        # D-254's range is an instruction to a model, so the compliance figure belongs beside
        # the count rather than in the JSON alone. Printed only when Path A ran: on a
        # visual-only run "0 in range" would describe a prompt nobody sent.
        compliance = ran["in_target_span"]
        in_target = (
            f" · {compliance['in_range']}/{compliance['asked']} verbal span(s) in the "
            f"{MIN_CANDIDATE_SPAN_MS // 1_000}-{MAX_CANDIDATE_SPAN_MS // 1_000}s target"
            if compliance["asked"]
            else ""
        )
        print(
            f"stage 3 {ran['candidates']} candidate(s) [{by_path}] · "
            f"{len(run.rejected)} rejected{f' [{rejected}]' if rejected else ''}{in_target}"
        )
    routing = run.to_dict()
    original = routing["escalation"]
    diagnostic = routing["escalation_diagnostics"]
    summary = original if original is not None else diagnostic["summary"] if diagnostic else None
    if summary is None:
        print("stage 1 original ASR routing unavailable")
    elif routing["asr_routing_status"] == "validator-disabled":
        print(
            f"stage 1 {summary['escalated']}/{summary['scored_segments']} segment(s) "
            f"validator disabled (D-341; counterfactual triggers: "
            f"{summary.get('would_escalate', 0)})"
        )
    else:
        description = (
            "routed to ASR validator (original evidence)"
            if original is not None
            else (
                "flagged in selected-output replay; original routing unknown"
                if diagnostic["input_evidence"] == "selected-output-replay"
                else "flagged in unbound reported decisions; original routing unknown"
            )
        )
        reason = f" - {summary['segments'][0]['reason']}" if summary["segments"] else ""
        print(
            f"stage 1 {summary['escalated']}/{summary['scored_segments']} segment(s) "
            f"{description}{reason}"
        )
    if run.sentences:
        print(f"§4.2    {len(run.sentences)} sentence(s)")
    if run.clip is not None:
        print(f"stage 5 clip {run.clip.in_ms}..{run.clip.out_ms} ms")
    # §2 gates on a human, and a human reads this. A measured finding that appears only in
    # `--json` is a finding the documented invocation hides.
    if run.clip is not None and run.clip.qc is not None and run.clip.qc.flags:
        for flag in run.clip.qc.flags:
            print(f"QC FLAG {flag}")
    if run.render is not None and not isinstance(run.render, StageSkipped):
        print(f"stage 6 {run.render.path} ({run.render.width}x{run.render.height})")
        if run.render.brand_kit is not None:
            kit = run.render.brand_kit
            brand_items: list[str] = []
            if kit.logo_path is not None:
                brand_items.append(f"logo ({kit.logo_position})")
            if kit.progress_bar.enabled:
                brand_items.append("progress-bar")
            if kit.end_card.enabled:
                brand_items.append("end-card")
            if kit.speaker_metadata:
                brand_items.append(f"{len(kit.speaker_metadata)} speaker(s)")
            if brand_items:
                print(f"brand   {' · '.join(brand_items)}")
    for name, skip in run.skipped():
        blockers = f" [{', '.join(skip.blocked_by)}]" if skip.blocked_by else ""
        print(f"SKIPPED {name}{blockers}: {skip.reason}")
    if run.billed_calls:
        total_tokens = sum(call.tokens for call in run.billed_calls)
        total_cost = sum(call.cost_usd_estimate for call in run.billed_calls)
        print(
            f"billed  {len(run.billed_calls)} call(s) · {total_tokens:,} tokens · "
            f"~${total_cost:.4f} USD (estimate)"
        )
    if run.stage_timings_s:
        parts = " · ".join(f"{name}={secs:.2f}s" for name, secs in run.stage_timings_s)
        print(f"timings {parts}")
    print(
        "\nrun is COMPLETE"
        if run.complete
        else f"\nrun is INCOMPLETE — {len(run.skipped())} stage(s) did not run"
    )


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
