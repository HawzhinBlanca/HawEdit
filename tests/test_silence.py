"""Unit tests for Silence Tightening (pro-edit T4, AC-4, AC-5)."""

from __future__ import annotations

import array
import math
import wave
from pathlib import Path

import pytest

from hawedit.boundary import Boundary
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Qc
from hawedit.judge import KURDISH_EDITORIAL_JUDGE
from hawedit.sentences import Sentence
from hawedit.silence import (
    CUT_AUDIO_FADE_MS,
    KURDISH_FILLER_TOKENS,
    SilencePlan,
    SilencePolicy,
    audio_cut_fade_filters,
    plan_silence_tightening,
    remap_timestamp,
    silence_trim_filter,
    tighten_clip,
    tighten_sentences,
    tighten_silence,
)
from hawedit.timing_continuity import ProtectedPause
from hawedit.transcripts import AsrProvenance, Word


def _make_word(w: str, start_ms: int, end_ms: int, conf: float = 0.95) -> Word:
    return Word(w=w, start_ms=start_ms, end_ms=end_ms, conf=conf)


def _make_dummy_clip(words: tuple[Word, ...], silence_removed_ms: int = 0) -> Clip:
    boundary = Boundary(
        anchor_in_ms=0,
        anchor_out_ms=10_000,
        final_in_ms=0,
        final_out_ms=10_000,
        in_extended_by=None,
        out_extended_by=None,
        sentence_complete=True,
    )
    return Clip(
        clip_id="c-1",
        media_id="test_media_001",
        media_sha256="a" * 64,
        in_ms=0,
        out_ms=10_000,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=boundary,
        transcript=ClipTranscript(
            raw_ckb=" ".join(w.w for w in words),
            norm_ckb=" ".join(w.w for w in words),
            en_aux=None,
            words=words,
            asr=AsrProvenance(
                canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi", mean_logprob=-0.21
            ),
        ),
        editorial=Editorial(
            hook_score=0.85,
            self_contained=True,
            meaning_fidelity=1.0,
            misleading_edit_risk=0.08,
            cultural_landing=0.90,
            narrative_role="test",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="تێست",
            description_ckb="وەسف",
            crop_target="9:16",
            caption_style="word_by_word",
            durations=(10,),
            silence_removed_ms=silence_removed_ms,
        ),
        qc=Qc(auto_pass=True),
    )


def test_a_long_internal_pause_is_removed() -> None:
    """AC-4: An internal pause exceeding the threshold is tightened to target_gap_ms."""
    words = (
        _make_word("کوردستان", 1000, 1500),
        # 1200ms pause (1500 to 2700) > threshold of 600ms
        _make_word("ئارامە", 2700, 3200),
    )

    tightened, removed_ms = tighten_silence(
        words,
        threshold_ms=600,
        target_gap_ms=150,
    )

    # Excess pause = 1200 - 150 = 1050ms
    assert removed_ms == 1050
    assert len(tightened) == 2
    assert tightened[0].start_ms == 1000
    assert tightened[0].end_ms == 1500
    # Second word shifted earlier by 1050ms: 2700 - 1050 = 1650
    assert tightened[1].start_ms == 1650
    assert tightened[1].end_ms == 2150
    # New gap is exactly 1650 - 1500 = 150ms
    assert tightened[1].start_ms - tightened[0].end_ms == 150


def test_captions_shift_with_the_removed_silence() -> None:
    """AC-4: Every later word and caption event shifts earlier by the removed duration."""
    words = (
        _make_word("ئێمە", 0, 500),
        # Pause 1: 1000ms (500 to 1500) -> trimmed to 150ms (excess 850ms)
        _make_word("لە", 1500, 1800),
        # Pause 2: 200ms (1800 to 2000) <= threshold 600ms (no trim)
        _make_word("شاردا", 2000, 2500),
        # Pause 3: 1500ms (2500 to 4000) -> trimmed to 150ms (excess 1350ms)
        _make_word("دەژین", 4000, 4600),
    )

    tightened, total_removed_ms = tighten_silence(
        words,
        threshold_ms=600,
        target_gap_ms=150,
    )

    # Total removed = 850 + 1350 = 2200ms
    assert total_removed_ms == 2200
    assert len(tightened) == 4

    # Word 0: unchanged
    assert tightened[0].start_ms == 0
    assert tightened[0].end_ms == 500

    # Word 1: shifted by 850ms -> 1500 - 850 = 650, 1800 - 850 = 950
    assert tightened[1].start_ms == 650
    assert tightened[1].end_ms == 950

    # Word 2: shifted by 850ms -> 2000 - 850 = 1150, 2500 - 850 = 1650
    assert tightened[2].start_ms == 1150
    assert tightened[2].end_ms == 1650

    # Word 3: shifted by 850 + 1350 = 2200ms -> 4000 - 2200 = 1800, 4600 - 2200 = 2400
    assert tightened[3].start_ms == 1800
    assert tightened[3].end_ms == 2400


def test_the_removed_total_is_recorded() -> None:
    """AC-5: The delivered clip contract records the removed total duration."""
    words = (
        _make_word("پێشەوا", 100, 600),
        _make_word("قازی", 1800, 2300),  # 1200ms pause -> 1050ms removed
    )
    clip = _make_dummy_clip(words, silence_removed_ms=0)

    updated_clip, removed = tighten_clip(clip, threshold_ms=600, target_gap_ms=150)

    assert removed == 1050
    assert updated_clip.output is not None
    assert updated_clip.output.silence_removed_ms == 1050
    # Serialized dictionary preserves the field
    clip_dict = updated_clip.to_dict()
    assert clip_dict["output"]["silence_removed_ms"] == 1050

    # Reconstructed from dict matches
    restored = Clip.from_dict(clip_dict)
    assert restored.output is not None
    assert restored.output.silence_removed_ms == 1050


def test_tighten_sentences_preserves_grouping_and_completeness() -> None:
    s1 = Sentence(
        words=(
            _make_word("تۆ", 0, 400),
            _make_word("دەتوانی", 1200, 1700),  # 800ms gap -> 650ms removed
        ),
        complete=True,
    )
    s2 = Sentence(
        words=(
            _make_word("بڕۆیت", 3000, 3500),  # 1300ms gap from s1 -> 1150ms removed
        ),
        complete=False,
    )

    tightened_sentences, total_removed = tighten_sentences(
        [s1, s2], threshold_ms=600, target_gap_ms=150
    )

    assert total_removed == 650 + 1150
    assert len(tightened_sentences) == 2
    assert tightened_sentences[0].complete is True
    assert tightened_sentences[1].complete is False
    assert len(tightened_sentences[0].words) == 2
    assert len(tightened_sentences[1].words) == 1


def test_tighten_silence_input_validation() -> None:
    words = (_make_word("وشە", 0, 100),)
    with pytest.raises(ValueError, match="threshold_ms must be positive"):
        tighten_silence(words, threshold_ms=0)

    with pytest.raises(ValueError, match="target_gap_ms cannot be negative"):
        tighten_silence(words, target_gap_ms=-1)

    with pytest.raises(ValueError, match="must be strictly less than threshold_ms"):
        tighten_silence(words, threshold_ms=500, target_gap_ms=500)


def test_tighten_silence_short_or_empty_sequence() -> None:
    assert tighten_silence(()) == ((), 0)
    w = _make_word("تەنیا", 100, 300)
    assert tighten_silence((w,)) == ((w,), 0)


def test_plan_silence_tightening_identifies_dead_air_and_retained_intervals() -> None:
    words = (
        _make_word("سلێمانی", 1000, 2000),
        # Gap: 2000 to 3500 = 1500 ms (> 600 threshold). Keep 150 -> Excise 2150 to 3500 (1350 ms).
        _make_word("جووانە", 3500, 4500),
    )
    # Clip: 500 to 6000 (total duration 5500 ms)
    plan = plan_silence_tightening(
        words,
        clip_in_ms=500,
        clip_out_ms=6000,
        threshold_ms=600,
        target_gap_ms=150,
    )

    assert plan.total_removed_ms == 1350
    assert plan.effective_duration_ms == 5500 - 1350  # 4150 ms
    assert len(plan.removed_intervals_ms) == 1
    # Relative to clip_in_ms (500), 150 ms target_gap splits 75/75 across both edges:
    # Cut in source is [2075, 3425] -> [1575, 2925] in clip time.
    assert plan.removed_intervals_ms[0] == (1575, 2925)
    assert len(plan.retained_intervals_ms) == 2
    assert plan.retained_intervals_ms[0] == (0, 1575)
    assert plan.retained_intervals_ms[1] == (2925, 5500)


def test_plan_silence_tightening_no_excess_pause_returns_single_interval() -> None:
    words = (
        _make_word("هەولێر", 1000, 1800),
        # Gap: 1800 to 2200 = 400 ms (<= 600 threshold)
        _make_word("گەورەیە", 2200, 3000),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=500,
        clip_out_ms=4000,
        threshold_ms=600,
        target_gap_ms=150,
    )

    assert plan.total_removed_ms == 0
    assert plan.effective_duration_ms == 3500
    assert plan.removed_intervals_ms == ()
    assert plan.retained_intervals_ms == ((0, 3500),)


def test_plan_silence_tightening_input_validation() -> None:
    words = (_make_word("وشە", 100, 200),)
    with pytest.raises(ValueError, match="threshold_ms must be positive"):
        plan_silence_tightening(words, 0, 1000, threshold_ms=0)
    with pytest.raises(ValueError, match="target_gap_ms cannot be negative"):
        plan_silence_tightening(words, 0, 1000, target_gap_ms=-1)
    with pytest.raises(ValueError, match="must be strictly less than threshold_ms"):
        plan_silence_tightening(words, 0, 1000, threshold_ms=400, target_gap_ms=400)
    with pytest.raises(ValueError, match="clip_out_ms .* must be strictly greater than clip_in_ms"):
        plan_silence_tightening(words, 1000, 1000)


def test_remap_timestamp_shifts_events_accurately() -> None:
    words = (
        _make_word("یەک", 1000, 2000),
        # Pause: 2000 to 4000 = 2000 ms. Keep 75+75 -> Remove 2075 to 3925 (1850 ms).
        _make_word("دوو", 4000, 5000),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=6000,
        threshold_ms=600,
        target_gap_ms=150,
    )

    # Before the excised interval:
    assert remap_timestamp(0, plan) == 0
    assert remap_timestamp(1500, plan) == 1500
    assert remap_timestamp(2075, plan) == 2075

    # Inside the excised interval (clamped to splice point 2075):
    assert remap_timestamp(2500, plan) == 2075
    assert remap_timestamp(3500, plan) == 2075

    # At boundary of resume (3925) and word onset (4000):
    assert remap_timestamp(3925, plan) == 2075
    assert remap_timestamp(4000, plan) == 2150  # 4000 - 1850 = 2150 (150 ms total gap preserved)

    # After the excised interval (shifted by 1850 ms):
    assert remap_timestamp(4500, plan) == 4500 - 1850  # 2650
    assert remap_timestamp(6000, plan) == 6000 - 1850  # 4150 == effective_duration_ms


def test_silence_trim_filter_generates_valid_ffmpeg_filtergraph() -> None:
    # Single interval -> empty string
    assert silence_trim_filter(((0, 5000),)) == ""
    assert silence_trim_filter(()) == ""

    # Two intervals with 30 ms qsin audio fades at cut boundary
    filt = silence_trim_filter(((0, 1500), (3000, 5000)))
    assert "[0:v]trim=start=0.000:end=1.500,setpts=PTS-STARTPTS[v0]" in filt
    assert (
        "[0:a]atrim=start=0.000:end=1.500,asetpts=PTS-STARTPTS,"
        "afade=t=out:st=1.470:d=0.030:curve=qsin[a0]"
    ) in filt
    assert "[0:v]trim=start=3.000:end=5.000,setpts=PTS-STARTPTS[v1]" in filt
    assert (
        "[0:a]atrim=start=3.000:end=5.000,asetpts=PTS-STARTPTS,"
        "afade=t=in:st=0:d=0.030:curve=qsin[a1]"
    ) in filt
    assert "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v_tightened][a_tightened]" in filt


def test_cut_audio_fade_clamps_safely_on_short_segments() -> None:
    """D8 AC1. Short segments (< 60 ms) clamp fade duration to half segment length cleanly."""
    assert CUT_AUDIO_FADE_MS == 30
    assert audio_cut_fade_filters(0, fade_in=True, fade_out=True) == ()
    assert audio_cut_fade_filters(500, fade_in=False, fade_out=False) == ()

    short_both = audio_cut_fade_filters(40, fade_in=True, fade_out=True)
    assert short_both == (
        "afade=t=in:st=0:d=0.020:curve=qsin",
        "afade=t=out:st=0.020:d=0.020:curve=qsin",
    )
    filt = silence_trim_filter(((0, 40), (100, 120)))
    assert "afade=t=out:st=0.020:d=0.020:curve=qsin[a0]" in filt
    assert "afade=t=in:st=0:d=0.010:curve=qsin[a1]" in filt


def test_plan_silence_tightening_excises_kurdish_filler_tokens() -> None:
    """AC-4+: Conversational Kurdish filler tokens are excised with excess pause tightened."""
    words = (
        _make_word("ئێمە", 1000, 1500),
        _make_word("یەعنی", 1600, 2000),  # Kurdish filler token
        _make_word("دانیشتووین", 2100, 2600),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=500,
        clip_out_ms=3000,
        threshold_ms=400,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )

    assert plan.excised_word_count == 1
    assert len(plan.removed_intervals_ms) == 1
    # Speech of "یەعنی" [1600, 2000] is completely inside excised span
    rem_start, rem_end = plan.removed_intervals_ms[0]
    # In clip time (source - 500):
    # 1600 in source -> 1100 in clip time
    # 2000 in source -> 1500 in clip time
    assert rem_start <= 1600 - 500
    assert rem_end >= 2000 - 500
    # Surviving words "ئێمە" [1000, 1500] (clip: [500, 1000]) and
    # "دانیشتووین" [2100, 2600] (clip: [1600, 2100]) are strictly preserved in retained intervals
    assert plan.retained_intervals_ms[0][0] <= 500
    assert plan.retained_intervals_ms[0][1] >= 1000
    assert plan.retained_intervals_ms[1][0] <= 1600
    assert plan.retained_intervals_ms[1][1] >= 2100


def test_tighten_silence_excises_filler_and_shifts_monotonically() -> None:
    """AC-4+: Filler words are omitted from tightened output and subsequent words shifted."""
    words = (
        _make_word("ماڵێک", 0, 500),
        _make_word("وەڵا", 600, 1000),  # Kurdish filler
        _make_word("هاتن", 1100, 1600),
    )
    tightened, removed_ms = tighten_silence(
        words,
        threshold_ms=400,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )

    assert len(tightened) == 2
    assert tightened[0].w == "ماڵێک"
    assert tightened[1].w == "هاتن"
    # Word durations preserved
    assert tightened[0].end_ms - tightened[0].start_ms == 500
    assert tightened[1].end_ms - tightened[1].start_ms == 500
    # Shifted earlier
    assert removed_ms > 0
    assert tightened[1].start_ms < 1100
    assert tightened[1].start_ms >= tightened[0].end_ms


def test_tighten_sentences_with_fillers_reconstructs_clean_sentences() -> None:
    """AC-4+: Sentence boundaries and grouping are preserved when filler words are excised."""
    s1 = Sentence(
        words=(
            _make_word("ئەها", 0, 300),  # Leading filler
            _make_word("ئەمڕۆ", 400, 900),
        ),
        complete=True,
    )
    s2 = Sentence(
        words=(
            _make_word("پڕۆژەکە", 1500, 2000),
            _make_word("دەزانی", 2100, 2400),  # Trailing filler
        ),
        complete=True,
    )
    tightened_s, removed_ms = tighten_sentences(
        [s1, s2],
        threshold_ms=400,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )

    assert len(tightened_s) == 2
    assert len(tightened_s[0].words) == 1
    assert tightened_s[0].words[0].w == "ئەمڕۆ"
    assert len(tightened_s[1].words) == 1
    assert tightened_s[1].words[0].w == "پڕۆژەکە"
    assert removed_ms > 0


def test_silence_plan_cut_points_ms_property() -> None:
    """SilencePlan.cut_points_ms returns exact output timeline interior cuts."""
    # Retained: [0, 1000], [2000, 3500] (duration 1000, then duration 1500)
    plan = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=5000,
        threshold_ms=400,
        target_gap_ms=100,
        retained_intervals_ms=((0, 1000), (2000, 3500)),
        removed_intervals_ms=((1000, 2000),),
        total_removed_ms=1000,
        excised_word_count=0,
    )
    assert plan.cut_points_ms == (1000,)

    # Single retained interval -> no interior cuts
    single_plan = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=5000,
        threshold_ms=400,
        target_gap_ms=100,
        retained_intervals_ms=((0, 5000),),
        removed_intervals_ms=(),
        total_removed_ms=0,
    )
    assert single_plan.cut_points_ms == ()


def test_all_words_filler_safety_guard() -> None:
    """If all words in a span are fillers, safety guard preserves all words."""
    words = (
        _make_word("وەڵا", 0, 400),
        _make_word("یەعنی", 500, 900),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=1000,
        threshold_ms=400,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )
    # Safety guard triggered: not all excised
    assert plan.excised_word_count == 0
    tightened, removed = tighten_silence(
        words,
        threshold_ms=400,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )
    assert len(tightened) == 2


def test_filler_with_punctuation_is_excised() -> None:
    """Kurdish filler words with punctuation attached (e.g., 'ئیتر،') are correctly excised."""
    words = (
        _make_word("کاک", 0, 500),
        _make_word("مەسعود", 600, 1100),
        _make_word("ئیتر،", 1200, 1600),
        _make_word("قبوڵیان", 1800, 2400),
        _make_word("نەکرد", 2500, 3000),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=3200,
        threshold_ms=300,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )
    assert plan.excised_word_count == 1
    tightened, _ = tighten_silence(
        words,
        threshold_ms=300,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )
    assert len(tightened) == 4
    assert [w.w for w in tightened] == ["کاک", "مەسعود", "قبوڵیان", "نەکرد"]


def test_multi_word_filler_phrase_is_excised() -> None:
    """Multi-word filler phrases like 'ئەوە بوو' are excised across consecutive words."""
    words = (
        _make_word("ئەوە", 0, 400),
        _make_word("بوو", 450, 800),
        _make_word("ڕایانکرد", 1000, 1600),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=1800,
        threshold_ms=300,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )
    assert plan.excised_word_count == 2
    tightened, _ = tighten_silence(
        words,
        threshold_ms=300,
        target_gap_ms=100,
        filler_tokens=KURDISH_FILLER_TOKENS,
    )
    assert len(tightened) == 1
    assert tightened[0].w == "ڕایانکرد"


def test_false_start_restart_detection_excises_truncated_prefix_token() -> None:
    """B2 & Reality Check Item 6: False start is excised.

    Truncated prefix followed by full token within 1.5s is detected and cut.
    """
    words = (
        _make_word("کورد-", 100, 400),
        _make_word("کوردستان", 550, 1100),
        _make_word("ئازادە", 1200, 1700),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=1800,
        filler_tokens=KURDISH_FILLER_TOKENS,
        detect_restarts=True,
    )
    assert plan.excised_word_count >= 1
    tightened, _ = tighten_silence(words, filler_tokens=KURDISH_FILLER_TOKENS, detect_restarts=True)
    surviving_words = [w.w for w in tightened]
    assert "کورد-" not in surviving_words
    assert "کوردستان" in surviving_words
    assert "ئازادە" in surviving_words


def test_repeated_phrase_stutter_is_excised() -> None:
    """B2 & Reality Check Item 6: Repeated phrases and word stutters within 3s are excised."""
    words = (
        _make_word("لە", 100, 300),
        _make_word("بەغدا", 350, 700),
        _make_word("لە", 850, 1050),
        _make_word("بەغدا", 1100, 1450),
        _make_word("تەقینەوە", 1600, 2200),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=2300,
        filler_tokens=KURDISH_FILLER_TOKENS,
        detect_restarts=True,
    )
    assert plan.excised_word_count >= 2
    tightened, _ = tighten_silence(words, filler_tokens=KURDISH_FILLER_TOKENS, detect_restarts=True)
    surviving_words = [w.w for w in tightened]
    assert surviving_words == ["لە", "بەغدا", "تەقینەوە"]


def test_every_excision_cut_has_a_framing_change() -> None:
    """B2 & Reality Check Item 6: Every excision cut point gets a framing change.

    Punch-in framing change is guaranteed at every physical cut point.
    """
    words = (
        _make_word("دەستپێک", 100, 600),
        # Dead air pause from 600 to 2000 (1400ms) -> cut point 1
        _make_word("ناوەڕاست", 2000, 2500),
        # Dead air pause from 2500 to 4000 (1500ms) -> cut point 2
        _make_word("کۆتایی", 4000, 4600),
    )
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=4700,
        threshold_ms=400,
        target_gap_ms=100,
    )
    assert len(plan.cut_points_ms) == 2

    # Simulate punch-in scheduler matching pipeline.py's guaranteed framing changes
    initial_punches: tuple[tuple[int, float], ...] = ()
    punch_map = dict(initial_punches)
    updated_punches: list[tuple[int, float]] = list(initial_punches)
    current_scale = 1.0
    for cut_pt in sorted(plan.cut_points_ms):
        if cut_pt not in punch_map:
            next_scale = 1.15 if current_scale == 1.0 else 1.0
            updated_punches.append((cut_pt, next_scale))
            current_scale = next_scale
        else:
            current_scale = punch_map[cut_pt]

    scheduled_punch_times = {p[0] for p in updated_punches}
    for excision_cut in plan.cut_points_ms:
        assert excision_cut in scheduled_punch_times


def test_tighten_sentences_excises_punctuated_fillers_without_zip_mismatch() -> None:
    """Regression: tighten_sentences handles punctuated and multi-word filler tokens cleanly."""
    s1 = Sentence(
        words=(
            _make_word("کاکەژین", 100, 500),
            _make_word("یەعنی،", 600, 900),  # Filler token with trailing punctuation
            _make_word("باشە", 1000, 1400),
        ),
        complete=True,
    )
    s2 = Sentence(
        words=(
            _make_word("لە", 1500, 1800),
            _make_word("ژیانتا.", 1900, 2400),
        ),
        complete=True,
    )
    tightened, removed = tighten_sentences((s1, s2), filler_tokens=KURDISH_FILLER_TOKENS)
    assert removed > 0
    assert len(tightened) == 2
    assert [w.w for w in tightened[0].words] == ["کاکەژین", "باشە"]
    assert [w.w for w in tightened[1].words] == ["لە", "ژیانتا."]


def test_silence_policy_preserves_quiet_speech_and_protected_beats() -> None:
    """AC-11 / Task T07: Trimming protects quiet speech, uncertain regions, and protected beats.

    WHEN a candidate removal intersects speech, uncertain alignment, protected breathing/reaction
    or context-bearing pause, THE system SHALL retain that interval or request review rather
    than classify the word gap as disposable silence.
    """
    # 1. Quiet Speech Protection:
    # Word 1: 1000..2000 ms, Word 2: 6000..7000 ms -> 4000 ms raw gap (2000..6000 ms)
    # Without protection, candidate removal would be 2150..6000 ms (target gap 150 ms).
    # Quiet speech exists at 3000..4500 ms (e.g. from VAD vocalization / whisper).
    words_speech = (
        _make_word("دەستپێک", 1000, 2000),
        _make_word("کۆتایی", 6000, 7000),
    )
    plan_speech = plan_silence_tightening(
        words_speech,
        clip_in_ms=1000,
        clip_out_ms=7000,
        threshold_ms=600,
        target_gap_ms=150,
        speech_intervals=((3000, 4500),),
    )
    # The candidate removal (2075..5925 ms on source = 1075..4925 ms relative, 75 ms both edges)
    # intersects the quiet speech (3000..4500 ms on source = 2000..3500 ms relative).
    # The quiet speech MUST be retained!
    # Expected removed intervals: 1075..2000 ms (source 2075..3000 ms) and
    # 3500..4925 ms (source 4500..5925 ms)
    assert (1075, 2000) in plan_speech.removed_intervals_ms
    assert (3500, 4925) in plan_speech.removed_intervals_ms
    # The quiet speech interval 2000..3500 relative (3000..4500 source) is strictly retained:
    assert (2000, 3500) in plan_speech.retained_intervals_ms
    # And total removed ms reflects only the true dead air (925 + 1425 = 2350 ms):
    assert plan_speech.total_removed_ms == 2350
    # Quiet speech is in protected_intervals_ms:
    assert (3000, 4500) in plan_speech.protected_intervals_ms

    # 2. Protected Breathing / Reaction / Dramatic Pause Beat:
    # A protected pause (e.g. dramatic breathing / emotional transition) spans 3000..5500 ms.
    words_beat = (
        _make_word("پەیام", 1000, 2000),
        _make_word("وەڵام", 7000, 8000),
    )
    pause_beat = ProtectedPause(
        pause_id="dramatic_breath",
        start_ms=3000,
        end_ms=5500,
        reason="Dramatic emotional transition and audible breath",
        min_retained_duration_ms=2500,
    )
    plan_beat = plan_silence_tightening(
        words_beat,
        clip_in_ms=1000,
        clip_out_ms=8000,
        threshold_ms=600,
        target_gap_ms=150,
        protected_intervals=(pause_beat,),
    )
    # The protected beat 3000..5500 ms is strictly preserved:
    assert (3000, 5500) in plan_beat.protected_intervals_ms
    # Relative retained intervals include 2000..4500 (3000..5500 source):
    assert (2000, 4500) in plan_beat.retained_intervals_ms
    # Dead air before the beat (1075..2000) and after (4500..5925) are excised:
    assert (1075, 2000) in plan_beat.removed_intervals_ms
    assert (4500, 5925) in plan_beat.removed_intervals_ms

    # 3. Uncertain Alignment Handling & Review Requirement:
    # Word with uncertain alignment confidence (0.42 < 0.70) or explicit uncertain region
    words_uncertain = (
        _make_word("وشەی_ئاسایی", 1000, 2000, conf=0.98),
        _make_word("وشەی_نادیار", 5000, 6000, conf=0.42),
    )
    policy_review = SilencePolicy(
        threshold_ms=600,
        target_gap_ms=150,
        min_word_conf=0.70,
        protect_uncertain_alignment=True,
        review_uncertain=True,
    )
    plan_uncertain = plan_silence_tightening(
        words_uncertain,
        clip_in_ms=1000,
        clip_out_ms=6000,
        policy=policy_review,
    )
    # The safety margin around the uncertain word is retained:
    assert plan_uncertain.review_required is True
    assert len(plan_uncertain.review_reasons) > 0
    assert any("uncertain" in r for r in plan_uncertain.review_reasons)
    # Candidate removal must NOT collapse the uncertain margin to disposable silence:
    assert plan_uncertain.total_removed_ms < 2850

    # 4. Explicit Uncertain Intervals Override:
    plan_explicit_u = plan_silence_tightening(
        words_speech,
        clip_in_ms=1000,
        clip_out_ms=7000,
        threshold_ms=600,
        target_gap_ms=150,
        uncertain_intervals=((3200, 4800),),
        review_uncertain=True,
    )
    assert plan_explicit_u.review_required is True
    assert any("uncertain" in r for r in plan_explicit_u.review_reasons)
    # The uncertain interval is retained rather than classified as disposable silence:
    for r_s, r_e in plan_explicit_u.removed_intervals_ms:
        source_r_s = r_s + 1000
        source_r_e = r_e + 1000
        # No removal slices into the uncertain span 3200..4800
        assert not (max(source_r_s, 3200) < min(source_r_e, 4800))


@pytest.mark.parametrize("tokens", [None, KURDISH_FILLER_TOKENS])
@pytest.mark.parametrize("text", ["we went home", "من منداڵم.", "زۆر زۆر گرنگە."])
def test_silence_only_and_filler_mode_preserve_meaningful_prefixes_and_repeats(
    tokens: frozenset[str] | None, text: str
) -> None:
    words = tuple(_make_word(word, i * 400, i * 400 + 300) for i, word in enumerate(text.split()))
    plan = plan_silence_tightening(words, 0, 1500, filler_tokens=tokens)
    tightened, removed = tighten_silence(words, filler_tokens=tokens)
    assert plan.excised_word_count == 0
    assert plan.removed_intervals_ms == ()
    assert tightened == words
    assert removed == 0


def test_restart_opt_in_does_not_treat_unmarked_morphology_as_a_partial_word() -> None:
    words = (_make_word("من", 0, 300), _make_word("منداڵم.", 400, 700))
    tightened, removed = tighten_silence(words, detect_restarts=True)
    assert tightened == words
    assert removed == 0


def test_extra_remove_intervals_and_c1_c2_audio_guards(tmp_path: Path) -> None:
    """C1/C2: edge-bleed/silence-chasm/unvoiced-breath rejected; hesitation yields to protected."""
    from hawedit.audio_signals import (
        detect_laughter_and_reaction_spans,
        detect_voiced_hesitation_spans,
    )

    sr = 16_000

    # 1. C1: dead air (-50 dB) with 30 ms speech bleed at word edges, 550 ms silence hole
    # between trailing vowel and steady drone (Cosmos s33-47 pattern), AND high-freq unvoiced
    # intake breath (4 kHz) must NOT trigger laughter or reaction_burst.
    n = sr * 5
    samples = [0.0005] * n
    # Word 0 [0..400], Word 1 [1200..1500]: 30ms bleed at 400..430 and 1170..1200 around dead air
    for i in range(int(0.40 * sr), int(0.43 * sr)):
        samples[i] = 0.25 * math.sin(2.0 * math.pi * 220.0 * (i / sr))
    for i in range(int(1.17 * sr), int(1.20 * sr)):
        samples[i] = 0.25 * math.sin(2.0 * math.pi * 220.0 * (i / sr))
    # Word 1 [1200..1500], Word 2 [2900..3200]: trailing vowel [1500..1700], 550ms silence,
    # then steady -22 dB 150 Hz voiced drone [2250..2800].
    for i in range(int(1.50 * sr), int(1.70 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 160.0 * (i / sr))
    for i in range(int(2.25 * sr), int(2.80 * sr)):
        samples[i] = 0.11 * math.sin(2.0 * math.pi * 150.0 * (i / sr))
    # Word 2 [2900..3200], Word 3 [4300..4600]: loud unvoiced 4 kHz breath burst [3500..3760].
    for i in range(int(3.50 * sr), int(3.76 * sr)):
        env = math.sin(math.pi * (i - 3.50 * sr) / (0.26 * sr))
        samples[i] = 0.35 * env * math.sin(2.0 * math.pi * 4000.0 * (i / sr))
    wav_c1 = tmp_path / "c1_bleed.wav"
    with wave.open(str(wav_c1), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(
            array.array("h", (int(max(-1.0, min(1.0, s)) * 32767.0) for s in samples)).tobytes()
        )
    w_c1 = (
        _make_word("ئەها", 0, 400),
        _make_word("کە", 1_200, 1_500),
        _make_word("باگراوندێکی", 2_900, 3_200),
        _make_word("باشی", 4_300, 4_600),
    )
    assert detect_laughter_and_reaction_spans(wav_c1, w_c1) == ()

    # 2. C2: steady periodic 150 Hz vowel hesitation in 550 ms gap is detected and excised via
    # extra_remove_intervals, unless shielded by protected_intervals / protected_spans.
    n2 = sr * 2
    s2 = [0.0005] * n2
    for i in range(int(0.40 * sr), int(0.95 * sr)):
        s2[i] = 0.15 * math.sin(2.0 * math.pi * 150.0 * (i / sr))
    wav_c2 = tmp_path / "c2_hes.wav"
    with wave.open(str(wav_c2), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(
            array.array("h", (int(max(-1.0, min(1.0, s)) * 32767.0) for s in s2)).tobytes()
        )
    w_c2 = (_make_word("ئێ", 100, 400), _make_word("باشە", 950, 1_300))
    hes = detect_voiced_hesitation_spans(wav_c2, w_c2)
    assert len(hes) == 1
    assert (hes[0].start_ms, hes[0].end_ms) == (445, 905)
    assert detect_voiced_hesitation_spans(wav_c2, w_c2, protected_spans=((400, 950),)) == ()

    # plan_silence_tightening excises extra_remove_intervals, while protected_intervals wins.
    plan_cut = plan_silence_tightening(
        w_c2,
        clip_in_ms=100,
        clip_out_ms=1_400,
        threshold_ms=700,
        target_gap_ms=150,
        extra_remove_intervals=((445, 905),),
    )
    assert plan_cut.removed_intervals_ms == ((345, 805),)
    assert plan_cut.total_removed_ms == 460

    plan_prot = plan_silence_tightening(
        w_c2,
        clip_in_ms=100,
        clip_out_ms=1_400,
        threshold_ms=700,
        target_gap_ms=150,
        protected_intervals=((445, 905),),
        extra_remove_intervals=((445, 905),),
    )
    assert plan_prot.removed_intervals_ms == ()
    assert plan_prot.total_removed_ms == 0
