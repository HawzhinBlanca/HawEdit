"""Track B tests: LanguageProfile, platform duration budgets, Rhapsody prosody, r03 & anti-echo."""

from __future__ import annotations

import json
import math
import struct
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit.audio_signals import ProsodyHighlightPeak, extract_prosody_highlight_peaks
from hawedit.transcripts import Word
from hawedit.v8.ckb_lexicon import (
    CKB_ECHO_CONVERSATIONAL_PREFIXES,
    CKB_PRECEDING_DEMONSTRATIVE_PREPS,
    CKB_WEAK_START_WORDS,
)
from hawedit.v8.director import (
    CRITIQUE_SYSTEM_PROMPT,
    GeminiVideoDirector,
    LocalOmniDirector,
    OfflineRestrainedDirector,
    critique_rendered_clip,
)
from hawedit.v8.editorial_polish import is_echo_or_weak_hook, polish_clip_editorial_ckb
from hawedit.v8.lang_profile import (
    LanguageProfile,
    detect_transcript_language,
    get_language_profile,
)
from hawedit.v8.schema import (
    PLATFORM_DURATION_BUDGETS,
    DirectorScript,
    resolve_platform_duration_budget,
)
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    WordSpan,
    _cold_open_subject_closure_ok,
    _extract_story_subject_stems,
    plan_episode_multicut_stories,
    plan_local_block_multicut_stories,
    refine_story_pruning,
)


def _mk_words(
    tokens: list[str],
    *,
    start_ms: int = 0,
    dur_ms: int = 380,
    step_ms: int = 440,
) -> list[Word]:
    return [
        Word(
            w=tok,
            start_ms=start_ms + i * step_ms,
            end_ms=start_ms + i * step_ms + dur_ms,
            conf=0.95,
        )
        for i, tok in enumerate(tokens)
    ]


def _write_pcm16_wav(path: Path, samples: list[int], *, sr: int = 16_000) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


# ---------------------------------------------------------------------------
# 1. LanguageProfile & detect_transcript_language
# ---------------------------------------------------------------------------


def test_language_profiles_and_auto_detection() -> None:
    ckb = get_language_profile("ckb")
    en = get_language_profile("en")
    ar = get_language_profile("ar")

    assert isinstance(ckb, LanguageProfile)
    assert ckb.code == "ckb"
    assert ckb.is_rtl is True
    assert ckb.requires_arabic_script is True
    assert ckb.weak_start_tokens == CKB_WEAK_START_WORDS
    assert ckb.echo_conversational_prefixes == CKB_ECHO_CONVERSATIONAL_PREFIXES
    assert "ئەگەر" in ckb.dangling_conjunctions

    assert en.code == "en"
    assert en.is_rtl is False
    assert en.requires_arabic_script is False
    assert "um" in en.filler_tokens
    assert "and" in en.weak_start_tokens
    assert "because" in en.dangling_conjunctions
    assert "i mean" in en.echo_conversational_prefixes
    assert "English" in en.hook_instruction_block

    assert ar.code == "ar"
    assert ar.is_rtl is True
    assert ar.requires_arabic_script is True
    assert "يعني" in ar.filler_tokens
    assert "لكن" in ar.dangling_conjunctions
    assert "أنا قصدي" in ar.echo_conversational_prefixes

    assert get_language_profile("auto").code == "ckb"
    assert get_language_profile("Sorani").code == "ckb"
    assert get_language_profile("English").code == "en"
    assert get_language_profile("Arabic").code == "ar"

    with pytest.raises(ValueError, match="Unsupported language profile"):
        get_language_profile("klingon")

    # Script + Sorani marker detection
    assert detect_transcript_language(["بۆچی", "ژیری", "دەستکرد", "سنووردار", "دەکەن؟"]) == "ckb"
    assert (
        detect_transcript_language(_mk_words(["ئەمڕۆ", "AI", "و", "ChatGPT", "ژیانمان", "دەگۆڕن"]))
        == "ckb"
    )
    assert (
        detect_transcript_language(
            _mk_words(["Why", "do", "top", "labs", "restrict", "AI", "models?"])
        )
        == "en"
    )
    assert (
        detect_transcript_language(
            ["لماذا", "يخشى", "الناس", "الذكاء", "الاصطناعي", "في", "هذا", "العصر؟"]
        )
        == "ar"
    )
    assert detect_transcript_language(()) == "ckb"


# ---------------------------------------------------------------------------
# 2. Platform Duration Budgets
# ---------------------------------------------------------------------------


def test_platform_duration_budgets_and_resolver() -> None:
    assert PLATFORM_DURATION_BUDGETS["reels"] == (30_000, 46_000, 58_000)
    assert PLATFORM_DURATION_BUDGETS["shorts"] == (28_000, 44_000, 58_000)
    assert PLATFORM_DURATION_BUDGETS["tiktok"] == (30_000, 48_000, 60_000)
    assert PLATFORM_DURATION_BUDGETS["generic"] == (30_000, 52_000, 68_000)

    assert resolve_platform_duration_budget("reels") == (30_000, 46_000, 58_000)
    assert resolve_platform_duration_budget("Shorts") == (28_000, 44_000, 58_000)
    assert resolve_platform_duration_budget("tiktok", max_duration_ms=42_000) == (
        30_000,
        42_000,
        42_000,
    )
    assert resolve_platform_duration_budget(
        "generic", min_duration_ms=55_000, max_duration_ms=90_000
    ) == (55_000, 55_000, 90_000)

    with pytest.raises(ValueError, match="Unsupported platform_profile"):
        resolve_platform_duration_budget("vine")
    with pytest.raises(ValueError, match="min_duration_ms"):
        resolve_platform_duration_budget("reels", min_duration_ms=50_000, max_duration_ms=40_000)


# ---------------------------------------------------------------------------
# 3. Rhapsody Prosody Highlight Peaks + Story Editor Wiring
# ---------------------------------------------------------------------------


def test_extract_prosody_highlight_peaks_ranks_multimodal_climax_first(tmp_path: Path) -> None:
    sr = 16_000
    dur_s = 25
    n_samples = sr * dur_s
    samples: list[int] = [0] * n_samples

    # Quiet monotone 150 Hz baseline across 0..25 s; expressive climax in 12.5..17.5 s with high
    # energy, wide F0 pitch sweep (115..285 Hz), and rhythmic laughter bursts.
    phase = 0.0
    for i in range(n_samples):
        t = i / sr
        if 12.5 <= t < 17.5:
            local_t = t - 12.5
            # Rhythmic 4 Hz laughter/vocal pulse envelope
            burst_env = 0.25 + 0.75 * max(0.0, math.sin(2.0 * math.pi * 2.5 * local_t))
            freq = 120.0 + 160.0 * (0.5 + 0.5 * math.sin(2.0 * math.pi * 0.8 * local_t))
            amp = 24_000.0 * burst_env
        else:
            freq = 150.0
            amp = 2_400.0
        phase += 2.0 * math.pi * freq / sr
        samples[i] = max(-32767, min(32767, int(amp * math.sin(phase))))

    wav = _write_pcm16_wav(tmp_path / "rhapsody.wav", samples, sr=sr)

    # Dense fast words inside 12.5..17.5 s vs sparse baseline words elsewhere.
    words: list[Word] = []
    for sec in range(0, 25):
        if 12 <= sec < 17:
            for k in range(5):
                s = sec * 1000 + k * 190
                words.append(Word(w=f"خێرا{sec}_{k}", start_ms=s, end_ms=s + 150, conf=0.95))
        else:
            words.append(
                Word(
                    w=f"ئاسایی{sec}", start_ms=sec * 1000 + 100, end_ms=sec * 1000 + 500, conf=0.95
                )
            )

    peaks = extract_prosody_highlight_peaks(wav, words, window_ms=5000, step_ms=2500, top_k=6)
    assert peaks
    top = peaks[0]
    assert isinstance(top, ProsodyHighlightPeak)
    assert 10_000 <= top.start_ms <= 15_000
    assert top.energy_z >= 1.0
    assert top.pitch_var_z >= 1.0
    assert top.speech_rate_z >= 1.0
    assert top.laughter_score >= 0.45
    assert top.composite_score > peaks[-1].composite_score
    assert "high-energy" in top.tags
    assert "pitch-surge" in top.tags
    assert "fast-delivery" in top.tags
    assert "laughter-burst" in top.tags

    # Also works cleanly with words=() and respects top_k=0 and silence.
    peaks_audio_only = extract_prosody_highlight_peaks(
        wav, (), window_ms=5000, step_ms=2500, top_k=3
    )
    assert peaks_audio_only
    assert 10_000 <= peaks_audio_only[0].start_ms <= 15_000
    assert peaks_audio_only[0].speech_rate_z == 0.0
    assert extract_prosody_highlight_peaks(wav, words, top_k=0) == ()

    silent_wav = _write_pcm16_wav(tmp_path / "silent.wav", [0] * (sr * 6), sr=sr)
    assert extract_prosody_highlight_peaks(silent_wav) == ()

    with pytest.raises(ValueError, match="window_ms"):
        extract_prosody_highlight_peaks(wav, window_ms=0)
    with pytest.raises(FileNotFoundError):
        extract_prosody_highlight_peaks(tmp_path / "missing.wav")
    bad_wav = tmp_path / "corrupt.wav"
    bad_wav.write_bytes(b"not-a-valid-wav")
    with pytest.raises(ValueError, match="Malformed WAV"):
        extract_prosody_highlight_peaks(bad_wav)


def test_story_editor_injects_prosody_peaks_and_boosts_local_block_ranking() -> None:
    words = _mk_words([f"وشە{i}" for i in range(90)], start_ms=0, dur_ms=420, step_ms=500)
    peak = ProsodyHighlightPeak(
        start_ms=10_000,
        end_ms=15_000,
        energy_z=2.1,
        pitch_var_z=1.7,
        speech_rate_z=1.4,
        laughter_score=0.6,
        composite_score=0.92,
        tags=("high-energy", "pitch-surge"),
    )

    seen_prompts: list[str] = []

    def _plan_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, headers)
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_prompts.append(str(req["messages"][1]["content"]))
        payload = {
            "stories": [
                {
                    "story_id": "p1",
                    "hook_title_ckb": "بۆچی ئەم گۆڕانکارییە گرنگە؟",
                    "viral_score": 0.9,
                    "rationale_ckb": "بەهێز",
                    "keep_spans": [
                        {"start_word_idx": 0, "end_word_idx": 35, "role": "hook"},
                        {"start_word_idx": 50, "end_word_idx": 85, "role": "payoff"},
                    ],
                    "drop_ranges": [],
                    "visual_cues": [],
                }
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    plan_episode_multicut_stories(
        words,
        backend="local-omni",
        max_stories=1,
        min_duration_ms=26_000,
        max_duration_ms=55_000,
        prosody_peaks=(peak,),
        model_id="local-test",
        transport=_plan_tx,
    )
    assert "[PEAK: high-energy,pitch-surge 0.92]" in seen_prompts[0]

    # Backwards-compatible when prosody_peaks=(): no [PEAK: markers injected.
    plan_episode_multicut_stories(
        words,
        backend="local-omni",
        max_stories=1,
        min_duration_ms=26_000,
        max_duration_ms=55_000,
        model_id="local-test",
        transport=_plan_tx,
    )
    assert "[PEAK:" not in seen_prompts[1]

    # Local block scoring: identical LLM viral_score, but story overlapping peak gets +0.25 boost.
    block_words: list[Word] = []
    t = 0
    for b in range(12):
        for k in range(8):
            block_words.append(Word(w=f"بابەت{b}_{k}", start_ms=t, end_ms=t + 400, conf=0.95))
            t += 480
        t += 750

    def _dom_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        payload = {
            "stories": [
                {
                    "story_id": "early-calm",
                    "hook_title_ckb": "بۆچی زانست هەموو شتێک دەگۆڕێت؟",
                    "keep_block_ids": [0, 1, 2, 3, 4, 5],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.78,
                    "rationale_ckb": "calm",
                },
                {
                    "story_id": "late-peak",
                    "hook_title_ckb": "نهێنی گەورەی ناو ئەم چیرۆکە!",
                    "keep_block_ids": [6, 7, 8, 9, 10, 11],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.78,
                    "rationale_ckb": "peak",
                },
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    # Pick a peak strictly inside blocks 6..11.
    late_start = block_words[6 * 8].start_ms
    late_peak = ProsodyHighlightPeak(
        start_ms=late_start,
        end_ms=late_start + 5_000,
        energy_z=2.4,
        pitch_var_z=2.0,
        speech_rate_z=1.6,
        laughter_score=0.5,
        composite_score=0.90,
        tags=("high-energy", "pitch-surge"),
    )
    baseline = plan_local_block_multicut_stories(
        block_words,
        max_stories=2,
        min_duration_ms=20_000,
        max_duration_ms=45_000,
        model_id="local-test",
        transport=_dom_tx,
    )
    boosted = plan_local_block_multicut_stories(
        block_words,
        max_stories=2,
        min_duration_ms=20_000,
        max_duration_ms=45_000,
        prosody_peaks=(late_peak,),
        model_id="local-test",
        transport=_dom_tx,
    )
    base_by_id = {r.story_id: r.viral_score for r in baseline}
    boost_by_id = {r.story_id: r.viral_score for r in boosted}
    assert boosted[0].story_id == "late-peak"
    assert boost_by_id["late-peak"] - base_by_id["late-peak"] == pytest.approx(
        0.25 * 0.90, abs=0.01
    )
    assert boost_by_id["early-calm"] == pytest.approx(base_by_id["early-calm"], abs=1e-4)


# ---------------------------------------------------------------------------
# 4. Live r03 Cold-Open Bug Fix (refine_story_pruning + _cold_open_subject_closure_ok)
# ---------------------------------------------------------------------------


def test_r03_cold_open_guard_rejects_be_after_awa_and_preserves_agar_conditional() -> None:
    # Exact live r03 failure: "...لەوانەیە بەهۆی ئەوە | بێ کە باوەڕی بە ژیری دەستکرد نییە"
    words = [
        Word("ژیری", 0, 400, 0.95),
        Word("دەستکرد", 420, 900, 0.95),
        Word("کاریگەری", 920, 1_400, 0.95),
        Word("گەورەی", 1_420, 1_850, 0.95),
        Word("هەیە.", 1_870, 2_300, 0.95),
        Word("لەوانەیە", 4_000, 4_400, 0.95),  # 5
        Word("بەهۆی", 4_420, 4_800, 0.95),  # 6
        Word("ئەوە", 4_820, 5_100, 0.95),  # 7 (demonstrative)
        Word("بێ", 5_120, 5_400, 0.95),  # 8 (bare subjunctive weak start!)
        Word("کە", 5_420, 5_650, 0.95),  # 9
        Word("باوەڕی", 5_670, 6_200, 0.95),  # 10
        Word("بە", 6_220, 6_400, 0.95),  # 11
        Word("ژیری", 6_420, 6_900, 0.95),  # 12
        Word("دەستکرد", 6_920, 7_450, 0.95),  # 13
        Word("نییە.", 7_470, 8_000, 0.95),  # 14
        *[Word(f"تەواوکەر{i}", 9_000 + i * 500, 9_420 + i * 500, 0.95) for i in range(15)],
    ]
    recipe_pass1_bad_co = MultiCutStoryRecipe(
        story_id="r03-repro",
        hook_title_ckb="بۆچی باوەڕی بە ژیری دەستکرد نییە؟",
        keep_spans=(WordSpan(0, 4, "hook"), WordSpan(5, 29, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.92,
        cold_open_span=WordSpan(8, 14, "cold_open"),  # starts at "بێ" after "ئەوە"!
    )
    hook_stems, body_stems = _extract_story_subject_stems(
        recipe_pass1_bad_co.hook_title_ckb, words, recipe_pass1_bad_co.keep_spans
    )

    # 1. Direct _cold_open_subject_closure_ok rejects both "بێ..." and mid-NP cuts after preps.
    assert "ئەوە" in CKB_PRECEDING_DEMONSTRATIVE_PREPS
    assert "بەهۆی" in CKB_PRECEDING_DEMONSTRATIVE_PREPS
    ok_be, _ = _cold_open_subject_closure_ok(words, 8, 14, hook_stems, body_stems)
    assert ok_be is False
    # Cutting right after preposition "بە" (idx 11 -> start at idx 12 "ژیری") is also rejected!
    ok_after_ba, _ = _cold_open_subject_closure_ok(words, 12, 14, hook_stems, body_stems)
    assert ok_after_ba is False

    # 2. refine_story_pruning rejects both carried-over and Pass-2 proposed bad cold opens.
    def _bad_co_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        resp = {
            "hook_title_ckb": "بۆچی باوەڕی بە ژیری دەستکرد نییە؟",
            "cold_open_start_word_idx": 8,
            "cold_open_end_word_idx": 14,
            "drop_ranges": [],
            "visual_cues": [],
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(resp)}}]})

    refined = refine_story_pruning(
        words,
        recipe_pass1_bad_co,
        backend="local-omni",
        model_id="local-test",
        transport=_bad_co_tx,
    )
    assert refined.cold_open_span is None

    # 3. Valid "#418" conditional cold open ("چونکە | ئەگەر قبووڵی نەکەین کارەساتە بۆ کۆمەڵگاکەمان")
    #    is preserved cleanly (and snapping forward from "چونکە" lands cleanly on "ئەگەر").
    cond_toks = [
        "کۆمەڵگەی",
        "کوردی",
        "دابەش",
        "دەبێت.",
        "چونکە",  # 4
        "ئەگەر",  # 5
        "قبووڵی",  # 6
        "نەکەین",  # 7
        "کارەساتە",  # 8
        "بۆ",  # 9
        "کۆمەڵگاکەمان.",  # 10
        *[f"زیادە{i}" for i in range(12)],
    ]
    cond_words = _mk_words(cond_toks, start_ms=0, dur_ms=420, step_ms=490)
    cond_rec = MultiCutStoryRecipe(
        story_id="agar-valid",
        hook_title_ckb="کارەساتە بۆ کۆمەڵگاکەمان",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, len(cond_words) - 1, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.95,
    )

    def _agar_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        resp = {
            "hook_title_ckb": "کارەساتە بۆ کۆمەڵگاکەمان",
            "cold_open_start_word_idx": 4,  # proposes "چونکە ئەگەر..." -> must snap to "ئەگەر"
            "cold_open_end_word_idx": 10,
            "drop_ranges": [],
            "visual_cues": [],
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(resp)}}]})

    refined_agar = refine_story_pruning(
        cond_words,
        cond_rec,
        backend="local-omni",
        model_id="local-test",
        transport=_agar_tx,
    )
    assert refined_agar.cold_open_span is not None
    assert refined_agar.cold_open_span.start_word_idx == 5
    assert cond_words[refined_agar.cold_open_span.start_word_idx].w == "ئەگەر"


# ---------------------------------------------------------------------------
# 5. Anti-Echo Curiosity-Gap Hook Validator + Critic + Multi-Language Plumbing
# ---------------------------------------------------------------------------


def test_is_echo_or_weak_hook_rejects_echoes_prefixes_fragments_and_passes_curiosity() -> None:
    ckb_open = _mk_words(["ئەمڕۆ", "باسی", "کۆدی", "یاری", "لە", "بازاڕدا"])

    # Strong curiosity-gap hooks PASS
    assert is_echo_or_weak_hook("چۆن بە کۆدی یاری و سیدی پارەم پەیداکرد!", ckb_open) == (
        False,
        "",
    )
    ai_open = _mk_words(["لە", "ئەمریکا", "کۆمپانیاکان", "ئێستا", "ژیری", "دەستکرد"])
    assert is_echo_or_weak_hook("بۆچی ژیری دەستکرد سنووردار دەکەن؟", ai_open) == (False, "")

    # Verbatim / >=0.70 ordered opening echo REJECTED
    bad_echo, reason_echo = is_echo_or_weak_hook("ئەمڕۆ باسی کۆدی یاری لە بازاڕدا", ckb_open)
    assert bad_echo is True
    assert "verbatim_opening_echo" in reason_echo

    bad_near, _ = is_echo_or_weak_hook("باسی کۆدی یاری لە بازاڕدا", ckb_open)
    assert bad_near is True

    # Conversational clarification prefixes REJECTED (ckb, en, ar)
    for bad_prefix in (
        "من مەبەستم دەنگەکەی بوو",
        "واتە ئەم کارە زۆر گرنگە",
        "یانی هەموو شتێک گۆڕاوە",
        "I mean this changes everything",
        "So basically we built an AI",
    ):
        is_bad, reason = is_echo_or_weak_hook(bad_prefix, ckb_open)
        assert is_bad is True, f"Expected prefix rejection for {bad_prefix!r}"
        assert "conversational_prefix" in reason

    # Arabic conversational prefix & echo
    ar_open = _mk_words(["اليوم", "نتحدث", "عن", "مستقبل", "الذكاء", "الاصطناعي"])
    assert is_echo_or_weak_hook("يعني هذا الموضوع مهم جداً", ar_open, language="ar")[0] is True
    assert is_echo_or_weak_hook("لماذا يخشى الخبراء الذكاء الاصطناعي؟", ar_open, language="ar") == (
        False,
        "",
    )

    # Flat / dangling fragments REJECTED
    assert is_echo_or_weak_hook("کورت", ckb_open)[0] is True
    assert is_echo_or_weak_hook("کۆدی یاری لە", ckb_open)[0] is True
    assert is_echo_or_weak_hook("بێ کە باوەڕی هەیە", ckb_open)[0] is True
    assert (
        is_echo_or_weak_hook("Why models fail and", ["Today", "we", "discuss"], language="en")[0]
        is True
    )


def test_polish_and_director_critic_enforce_anti_echo_and_support_en_ar(tmp_path: Path) -> None:
    # 1. CRITIQUE_SYSTEM_PROMPT flags verbatim opening echoes instead of approving them.
    assert "verbatim source-grounded hook titles" not in CRITIQUE_SYSTEM_PROMPT
    assert "verbatim opening-echo" in CRITIQUE_SYSTEM_PROMPT

    # 2. polish_clip_editorial_ckb rejects verbatim echo hook and keeps clean draft.
    ckb_words = _mk_words(
        [
            "ئەمڕۆ",
            "کۆمپانیاکان",
            "ژیری",
            "دەستکرد",
            "سنووردار",
            "دەکەن",
            "بۆ",
            "ئەوەی",
            "بازاڕ",
            "کۆنتڕۆڵ",
            "بکەن.",
        ]
    )

    def _echo_polish_tx(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, bytes]:
        payload = {
            "hook_title_ckb": "کۆمپانیاکان ژیری دەستکرد سنووردار دەکەن",  # 100% opening echo!
            "word_repairs": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res_echo = polish_clip_editorial_ckb(
        ckb_words,
        duration_ms=12_000,
        backend="local-omni",
        current_hook_ckb="نهێنی کۆنتڕۆڵکردنی بازاڕی ژیری دەستکرد",
        model_id="qwen-test",
        include_cards=False,
        include_visual_cues=False,
        transport=_echo_polish_tx,
    )
    assert res_echo.hook_synthesized is False
    assert res_echo.hook_title_ckb == "نهێنی کۆنتڕۆڵکردنی بازاڕی ژیری دەستکرد"

    # 3. OfflineRestrainedDirector.critique_clip flags echo/prefix hooks and approves strong ones.
    dummy_mp4 = tmp_path / "clip.mp4"
    dummy_mp4.write_bytes(b"mp4-bytes")
    offline = OfflineRestrainedDirector()

    echo_script = DirectorScript(
        clip_id="echo-clip",
        hook_title_ckb="ئەمڕۆ کۆمپانیاکان ژیری دەستکرد سنووردار دەکەن",
    )
    v_echo = offline.critique_clip(rendered_mp4=dummy_mp4, script=echo_script, words=ckb_words)
    assert v_echo.approved is False
    assert any("viral_hook_strength" in issue for issue in v_echo.issues)
    assert v_echo.patch is not None and "hook_title_ckb" in v_echo.patch

    prefix_script = DirectorScript(
        clip_id="prefix-clip",
        hook_title_ckb="من مەبەستم کۆنتڕۆڵی بازاڕ بوو",
    )
    v_prefix = offline.critique_clip(rendered_mp4=dummy_mp4, script=prefix_script, words=ckb_words)
    assert v_prefix.approved is False
    assert any("viral_hook_strength" in issue for issue in v_prefix.issues)

    strong_script = DirectorScript(
        clip_id="strong-clip",
        hook_title_ckb="بۆچی بازاڕی تەکنەلۆژیا سنووردار دەکرێت؟",
    )
    v_strong = offline.critique_clip(rendered_mp4=dummy_mp4, script=strong_script, words=ckb_words)
    assert v_strong.approved is True

    # 4. English language="en" / "auto" flows cleanly through polish, story_editor, and directors
    #    without hitting "NEVER English" or _KURDISH_SCRIPT_RE.
    en_words = _mk_words(
        [
            "Today",
            "many",
            "engineers",
            "notice",
            "why",
            "frontier",
            "modles",
            "suddenly",
            "hit",
            "strict",
            "safety",
            "limits",
            "in",
            "production.",
        ],
        step_ms=2_200,
    )
    seen_en_polish: dict[str, Any] = {}

    def _en_polish_tx(_u: str, body: bytes | None, _h: Mapping[str, str]) -> tuple[int, bytes]:
        assert body is not None
        seen_en_polish.update(json.loads(body.decode("utf-8")))
        payload = {
            "hook_title_ckb": "Why Frontier Models Hit Hidden Limits?",
            "word_repairs": [
                {
                    "word_index": 6,
                    "original": "modles",
                    "repaired": "models",
                    "reason": "typo",
                }
            ],
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode(
            "utf-8"
        )

    res_en = polish_clip_editorial_ckb(
        en_words,
        duration_ms=30_000,
        backend="local-omni",
        model_id="qwen-test",
        include_cards=False,
        include_visual_cues=False,
        transport=_en_polish_tx,
        language="auto",
    )
    assert "Sorani" not in seen_en_polish["messages"][0]["content"]
    assert "NEVER English" not in seen_en_polish["messages"][0]["content"]
    assert res_en.hook_synthesized is True
    assert res_en.hook_title_ckb == "Why Frontier Models Hit Hidden Limits?"
    assert len(res_en.word_repairs) == 1
    assert res_en.word_repairs[0].repaired == "models"

    # Story architect & refiner with language="en" emit clean English prompts.
    seen_story_sys: list[str] = []

    def _en_story_tx(_u: str, body: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_story_sys.append(str(req["messages"][0]["content"]))
        payload = {
            "stories": [
                {
                    "story_id": "en-1",
                    "hook_title_ckb": "Why Frontier Models Hit Hidden Limits?",
                    "viral_score": 0.9,
                    "rationale_ckb": "Strong conflict",
                    "keep_spans": [{"start_word_idx": 0, "end_word_idx": 13, "role": "hook"}],
                    "drop_ranges": [],
                    "visual_cues": [],
                }
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    en_stories = plan_episode_multicut_stories(
        en_words,
        backend="local-omni",
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=40_000,
        language="en",
        model_id="qwen-test",
        transport=_en_story_tx,
    )
    assert len(en_stories) == 1
    assert "NEVER English" not in seen_story_sys[0]
    assert "English" in seen_story_sys[0]

    # LocalOmniDirector & GeminiVideoDirector & critique_rendered_clip accept language="en".
    seen_dir_sys: list[str] = []

    def _en_dir_tx(_u: str, body: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_dir_sys.append(str(req["messages"][0]["content"]))
        payload = {
            "hook_title_ckb": "Why Frontier Models Hit Hidden Limits?",
            "word_repairs": [],
            "cuts": [],
            "camera_moves": [],
            "caption_beats": [],
            "visual_interrupts": [],
            "cold_open_span_ms": None,
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    local_dir = LocalOmniDirector(
        base_url="http://127.0.0.1:1234/v1",
        model_id="qwen-text",
        modality="text",
        transport=_en_dir_tx,
    )
    en_script = local_dir.direct_clip(
        source_mp4=dummy_mp4,
        clip_in_ms=0,
        clip_out_ms=30_000,
        clip_id="en-1",
        words=en_words,
        language="en",
    )
    assert "NEVER English" not in seen_dir_sys[0]
    assert en_script.hook_title_ckb == "Why Frontier Models Hit Hidden Limits?"

    # GeminiVideoDirector with language="en" also omits "NEVER English".
    seen_gem_sys: list[str] = []

    def _en_gem_tx(_u: str, body: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_gem_sys.append(str(req["systemInstruction"]["parts"][0]["text"]))
        payload = {
            "hook_title_ckb": "Why Frontier Models Hit Hidden Limits?",
            "word_repairs": [],
            "cuts": [],
            "camera_moves": [],
            "caption_beats": [],
            "visual_interrupts": [],
            "cold_open_span_ms": None,
        }
        return 200, json.dumps(
            {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}
        )

    gem_dir = GeminiVideoDirector(api_key="test-key", transport=_en_gem_tx)
    gem_dir.direct_clip(
        source_mp4=dummy_mp4,
        clip_in_ms=0,
        clip_out_ms=30_000,
        clip_id="en-gem",
        words=en_words,
        video_proxy=dummy_mp4,
        language="en",
    )
    assert "NEVER English" not in seen_gem_sys[0]

    v_en_ok = critique_rendered_clip(
        offline, rendered_mp4=dummy_mp4, script=en_script, words=en_words, language="en"
    )
    assert v_en_ok.approved is True
    v_en_bad = critique_rendered_clip(
        offline,
        rendered_mp4=dummy_mp4,
        script=DirectorScript(clip_id="en-bad", hook_title_ckb="I mean models hit limits"),
        words=en_words,
        language="en",
    )
    assert v_en_bad.approved is False
    assert any("viral_hook_strength" in issue for issue in v_en_bad.issues)

    # OfflineRestrainedDirector.direct_clip with language="en" skips Kurdish ASR rewrites and
    # cuts isolated English fillers instead of Kurdish-only fillers.
    en_filler_words = [
        Word("Engineers", 0, 400, 0.95),
        Word("noticed", 450, 900, 0.95),
        Word("um", 1_100, 1_350, 0.95),
        Word("frontier", 1_550, 2_000, 0.95),
        Word("models", 2_050, 2_500, 0.95),
        Word("fail", 2_550, 2_950, 0.95),
        Word("silently.", 3_000, 3_500, 0.95),
    ]
    en_offline_script = offline.direct_clip(
        source_mp4=dummy_mp4,
        clip_in_ms=0,
        clip_out_ms=3_600,
        clip_id="en-offline",
        words=en_filler_words,
        language="en",
    )
    assert en_offline_script.word_repairs == ()
    assert any(c.kind == "filler" and c.start_ms == 1_100 for c in en_offline_script.cuts)

    # refine_story_pruning with language="en" sends English prompt and prunes English fillers.
    seen_refine_sys: list[str] = []

    def _en_refine_tx(_u: str, body: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_refine_sys.append(str(req["messages"][0]["content"]))
        payload = {
            "hook_title_ckb": "Why Frontier Models Hit Hidden Limits?",
            "cold_open_start_word_idx": -1,
            "cold_open_end_word_idx": -1,
            "drop_ranges": [
                {"start_word_idx": 2, "end_word_idx": 2, "kind": "filler", "reason": "um"}
            ],
            "visual_cues": [],
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    en_long_words = [
        *en_filler_words,
        *_mk_words([f"detail{i}" for i in range(10)], start_ms=4_000, step_ms=500),
    ]
    en_rec = MultiCutStoryRecipe(
        story_id="en-refine-1",
        hook_title_ckb="Why Frontier Models Hit Hidden Limits?",
        keep_spans=(WordSpan(0, len(en_long_words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="clear",
        viral_score=0.9,
    )
    en_refined = refine_story_pruning(
        en_long_words,
        en_rec,
        backend="local-omni",
        model_id="qwen-test",
        transport=_en_refine_tx,
        language="en",
    )
    assert "English" in seen_refine_sys[0]
    assert "Sorani" not in seen_refine_sys[0]
    assert len(en_refined.drop_ranges) == 1
    assert en_refined.drop_ranges[0].start_word_idx == 2

    # Arabic language="ar" works cleanly in polish_clip_editorial_ckb.
    ar_words = _mk_words(
        ["اليوم", "نتحدث", "عن", "الذكاء", "الاصطناعي", "وتأثيره", "على", "مستقبل", "العمل."]
    )

    def _ar_polish_tx(_u: str, body: bytes | None, _h: Mapping[str, str]) -> tuple[int, bytes]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        assert "Arabic" in req["messages"][0]["content"]
        payload = {
            "hook_title_ckb": "كيف يغير الذكاء الاصطناعي مستقبل العمل؟",
            "word_repairs": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res_ar = polish_clip_editorial_ckb(
        ar_words,
        duration_ms=10_000,
        backend="local-omni",
        model_id="qwen-test",
        include_cards=False,
        include_visual_cues=False,
        transport=_ar_polish_tx,
        language="ar",
    )
    assert res_ar.hook_synthesized is True
    assert res_ar.hook_title_ckb == "كيف يغير الذكاء الاصطناعي مستقبل العمل؟"
