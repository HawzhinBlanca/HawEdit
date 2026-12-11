"""Wave 1 Track C (P10) tests: story purity, generic-kicker ban, EN/CKB closure & monitor parity."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from hawedit.caption_polish import repair_kurdish_asr_orthography
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8 import broll as broll_mod
from hawedit.v8 import editorial_polish as ep_mod
from hawedit.v8.broll import (
    _derive_kurdish_insight_kicker,
    _extract_clean_ckb_phrase,
    extract_english_stat_interrupts,
    extract_kurdish_insight_callouts,
    resolve_visual_cues_to_broll,
)
from hawedit.v8.ckb_lexicon import CKB_WEAK_START_WORDS
from hawedit.v8.editorial_polish import (
    _CLEAN_CARD_KICKERS,
    _is_safe_multi_token_repair,
    _is_safe_single_word_repair,
    _normalize_card_kicker,
    _normalize_mixed_digits,
    detect_kurdish_asr_suspects,
    is_hallucinated_fused_echo_repair,
    polish_clip_editorial_ckb,
)
from hawedit.v8.story_editor import (
    _SUBJUNCTIVE_COND_VERBS,
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    _ends_on_unclosed_conditional,
    _is_clean_clause_end,
    _is_cold_open_weak_start,
    _snap_keep_spans_to_clause_bounds,
    _trim_trailing_dangling_clause,
    compile_story_to_assembly_spans,
    snap_story_bookends_with_llm,
    synthesize_cold_open_span,
    trim_recipe_to_max_duration,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MONITOR_SCRIPT = (
    REPO_ROOT
    / ".agents"
    / "skills"
    / "hawedit-zarpodcast-stress-test"
    / "scripts"
    / "hawedit_stress_monitor.py"
)


def _words(
    tokens: list[str], *, start_ms: int = 0, step_ms: int = 420, gap_ms: int = 40
) -> list[Word]:
    out: list[Word] = []
    t = start_ms
    for tok in tokens:
        out.append(Word(tok, t, t + step_ms - gap_ms, 0.96))
        t += step_ms
    return out


def _load_stress_monitor() -> Any:
    spec = importlib.util.spec_from_file_location("hawedit_stress_monitor_p10_test", MONITOR_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Ban generic "تێبینی گرنگ" kicker + reject filler card bodies
# ---------------------------------------------------------------------------


def test_p10_ban_generic_tebini_grng_kicker_and_reject_filler_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'تێبینی گرنگ' is completely banned; generic candidates skip under forbid_generic_kicker."""
    assert "تێبینی گرنگ" not in _CLEAN_CARD_KICKERS
    assert _normalize_card_kicker("تێبینی گرنگ", "insight", set()) == "خاڵی سەرەکی"
    assert _derive_kurdish_insight_kicker(["تێبینی", "بیرۆکە", "مەرج"]) == "خاڵی سەرەکی"
    assert _derive_kurdish_insight_kicker(["مۆبایلەکە", "وردەوردە", "تەنک"]) == "گۆڕانکاری"
    assert _derive_kurdish_insight_kicker(["کاریگەری", "گەورەیە"]) == "دەرەنجام"

    # Filler bodies ('ئەگەرێکی هەیە', 'وایە باشە', 'شتێکە') are rejected by phrase extractor.
    for filler_toks in (
        ["ئەگەرێکی", "هەیە", "لێرەدا"],
        ["وایە", "باشە", "پێکەوە"],
        ["ئەمە", "شتێکە", "نەبوو"],
        ["ئەگەری", "هەیە"],
    ):
        ws = _words(filler_toks, start_ms=14_000, step_ms=320, gap_ms=30)
        assert _extract_clean_ckb_phrase(ws, 0) == [], filler_toks

    # With forbid_generic_kicker=True, non-topical phrases skip (never emit 'تێبینی گرنگ').
    generic_words = _words(
        ["سەرەتا", "بابەتی", "زانستی", "پێویستییەکی", "گرینگە", "بۆ", "کۆمەڵگا"],
        start_ms=14_000,
    )
    skipped = extract_kurdish_insight_callouts(
        generic_words,
        duration_ms=34_000,
        max_cards=1,
        forbid_generic_kicker=True,
    )
    assert skipped == ()

    # Topical phrases still emit their real topical kicker when forbid_generic_kicker=True.
    risk_words = _words(
        ["سەرەتا", "باس", "وەرگێڕان", "گەورە", "مەترسی", "سەرەکییە", "بۆ", "بازاڕ"],
        start_ms=14_000,
    )
    kept = extract_kurdish_insight_callouts(
        risk_words,
        duration_ms=34_000,
        max_cards=1,
        forbid_generic_kicker=True,
    )
    assert len(kept) == 1
    assert kept[0].text_ckb.startswith("ئاگاداری گرنگ | ")

    # polish_clip_editorial_ckb never substitutes "تێبینی گرنگ" on generic insight cards.
    clip_words = _words(
        ["کەسێکی", "گەورە", "پلانێکی", "تازەی", "بۆ", "ژیان", "و", "بازاڕ", "داناوە."],
        start_ms=0,
        step_ms=1_000,
        gap_ms=50,
    )
    payload = {
        "hook_title_ckb": "کەسێکی گەورە پلانێکی تازەی داناوە",
        "word_repairs": [],
        "insight_cards": [
            {
                "anchor_word_idx": 4,
                "card_type": "insight",
                "kicker_ckb": "تێبینی گرنگ",
                "headline_ckb": "پلانێکی تازەی بۆ ژیان",
                "stat_hero": "",
                "bullets_ckb": [],
            }
        ],
        "visual_cues": [],
    }
    gemini_bytes = json.dumps(
        {
            "candidates": [
                {"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}}
            ]
        }
    ).encode("utf-8")
    monkeypatch.setattr(ep_mod, "read_credential", lambda _k: "test-key")
    res = polish_clip_editorial_ckb(
        clip_words,
        duration_ms=14_000,
        backend="gemini",
        include_cards=True,
        include_visual_cues=False,
        transport=lambda _u, _b, _h: (200, gemini_bytes),
    )
    assert all("تێبینی گرنگ" not in vi.text_ckb for vi in res.insight_interrupts)


# ---------------------------------------------------------------------------
# 2. English deterministic stat card extractor + smart Wikimedia/AI B-roll path
# ---------------------------------------------------------------------------


def test_p10_english_stat_extractor_and_skip_wikimedia_when_ai_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """English stat extractor catches %, $, scale, years, x; smart flag skips Wikimedia for AI."""
    en_toks = [
        "Welcome",
        "back",
        "everyone",
        "today",
        "nearly",
        "85%",
        "of",
        "engineering",
        "teams",
        "ship",
        "faster",
        "after",
        "spending",
        "$10",
        "million",
        "on",
        "GPU",
        "clusters",
        "over",
        "10",
        "years",
        "getting",
        "10x",
        "faster",
        "inference",
        "speeds",
        "globally.",
    ]
    ws = [Word(tok, i * 1_100, i * 1_100 + 800, 0.98) for i, tok in enumerate(en_toks)]
    cards = extract_english_stat_interrupts(
        ws,
        max_cards=3,
        clip_duration_ms=34_000,
        min_spacing_ms=7_000,
    )
    assert len(cards) >= 2
    texts = [c.text_ckb for c in cards]
    assert any(t.startswith("85% | ") for t in texts)
    assert any(t.startswith(("$10M | ", "10x | ")) for t in texts)

    # Also catches spoken 'million'/'billion'/'thousand' and standalone '$500'.
    en_scale = [
        Word("They", 1_000, 1_300, 0.98),
        Word("reached", 1_400, 1_800, 0.98),
        Word("5", 5_000, 5_300, 0.98),
        Word("billion", 5_400, 5_900, 0.98),
        Word("active", 6_000, 6_400, 0.98),
        Word("users", 6_500, 6_900, 0.98),
        Word("within", 14_000, 14_400, 0.98),
        Word("20", 15_000, 15_300, 0.98),
        Word("years", 15_400, 15_800, 0.98),
        Word("of", 15_900, 16_100, 0.98),
        Word("mobile", 16_200, 16_600, 0.98),
        Word("growth", 16_700, 17_100, 0.98),
    ]
    scale_cards = extract_english_stat_interrupts(en_scale, max_cards=2, clip_duration_ms=26_000)
    assert len(scale_cards) == 2
    assert scale_cards[0].text_ckb.startswith("5 billion | ")
    assert scale_cards[1].text_ckb.startswith("20 years | ")

    # Smart Wikimedia skip: when skip_wikimedia_when_ai_enabled=True, no Pexels/Pixabay keys,
    # and enable_ai_images=True, Wikimedia is skipped and Phase 2 Nano Banana resolves directly.
    seen_urls: list[str] = []
    cache_dir = tmp_path / "broll_cache"
    ai_img = cache_dir / "nb_fake.png"

    def _fake_read_cred(name: str) -> str | None:
        if name == "GEMINI_API_KEY":
            return "gem-key"
        return None

    def _fake_wm(*_a: Any, **_k: Any) -> list[Any]:
        seen_urls.append("wikimedia")
        return []

    def _fake_ai(
        query_en: str,
        cdir: Path,
        **_k: Any,
    ) -> broll_mod.BRollAsset:
        cdir.mkdir(parents=True, exist_ok=True)
        ai_img.write_bytes(b"\x89PNG\r\n\x1a\nfake-ai-bytes")
        broll_mod.write_asset_provenance(
            ai_img,
            provider="gemini_nano_banana",
            license_name="Generated Editorial Asset",
            query_en=query_en,
            verified_broll=True,
        )
        return broll_mod.BRollAsset(
            path=ai_img,
            provider="gemini_nano_banana",
            license_name="Generated Editorial Asset",
            query_en=query_en,
            similarity=0.9,
            is_video=False,
        )

    monkeypatch.setattr(broll_mod, "read_credential", _fake_read_cred)
    monkeypatch.setattr(broll_mod, "_search_wikimedia_candidates", _fake_wm)
    monkeypatch.setattr(broll_mod, "generate_bespoke_broll_image", _fake_ai)

    cues = (
        VisualCue(anchor_word_idx=3, duration_ms=2_600, layout="broll_pip", query_en="server rack"),
    )
    items_fast, _ = resolve_visual_cues_to_broll(
        cues,
        {3: 6_000},
        duration_ms=24_000,
        cache_dir=cache_dir,
        enable_web_stock=True,
        enable_ai_images=True,
        skip_wikimedia_when_ai_enabled=True,
        verify_with_gemini=True,
        api_key="gem-key",
    )
    assert seen_urls == []
    assert len(items_fast) == 1

    # Default skip_wikimedia_when_ai_enabled=False preserves Wikimedia search completely.
    resolve_visual_cues_to_broll(
        cues,
        {3: 6_000},
        duration_ms=24_000,
        cache_dir=tmp_path / "broll_cache_default",
        enable_web_stock=True,
        enable_ai_images=False,
        verify_with_gemini=True,
        api_key="gem-key",
    )
    assert seen_urls == ["wikimedia"]


# ---------------------------------------------------------------------------
# 3. Cure ALL R7 tail-cut (cand-07) & watched-story flaws (r03, r06, r08, r09)
# ---------------------------------------------------------------------------


def test_p10_cure_r03_r06_r08_r09_and_cand07_story_flaws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cures تا weak start, negated subjunctive/short ئەگەر, directional verbs, tail & bookends."""
    # r03: تا / تاکو / تاکوو in CKB_WEAK_START_WORDS and blocked as cold-open start.
    for tok in ("تا", "تاکو", "تاکوو"):
        assert tok in CKB_WEAK_START_WORDS
    r03_ws = _words(["تا", "وای", "لێدێت", "تەواو", "دەبێت."])
    assert _is_cold_open_weak_start(r03_ws, 0, len(r03_ws) - 1) is True

    # r06 & cand-07: negated نەـ subjunctives + short single-clause 'ئەگەر ڕاستە'.
    for verb in (
        "نەبێ",
        "نەبێت",
        "نەبێتن",
        "نەکا",
        "نەکات",
        "نەکەی",
        "نەکەیت",
        "نەکەین",
        "نەتوانێ",
        "نەتوانێت",
        "نەبوایە",
        "نەهەبێ",
    ):
        assert verb in _SUBJUNCTIVE_COND_VERBS

    r06_ws = _words(
        ["ئەم", "شتە", "تەواو", "دەبێت", "ئەگەر", "چۆیسەکەی", "باش", "نەبێ"],
        step_ms=5_000,
    )
    assert _ends_on_unclosed_conditional(r06_ws, 0, len(r06_ws) - 1) == 4

    cand07_ws = _words(
        ["ئەم", "مۆدێلە", "زۆر", "خێرایە", "تەواو", "دەبێت", "ئەگەر", "ڕاستە"],
        step_ms=4_000,
    )
    assert _ends_on_unclosed_conditional(cand07_ws, 0, len(cand07_ws) - 1) == 6

    # Complete 2-clause conditional MUST NOT be false-flagged.
    closed_cond = _words(["ئەگەر", "قبووڵی", "نەکەین", "کارەساتە", "بۆ", "کۆمەڵگاکەمان"])
    assert _ends_on_unclosed_conditional(closed_cond, 0, len(closed_cond) - 1) is None

    # _trim_trailing_dangling_clause checks _ends_on_unclosed_conditional BEFORE early return!
    r06_rec = MultiCutStoryRecipe(
        story_id="r06",
        hook_title_ckb="هەڵبژاردنی باش",
        keep_spans=(WordSpan(0, len(r06_ws) - 1, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    r06_trimmed = _trim_trailing_dangling_clause(r06_ws, r06_rec, min_duration_ms=10_000)
    assert r06_ws[r06_trimmed.keep_spans[-1].end_word_idx].w == "دەبێت"

    cand07_rec = MultiCutStoryRecipe(
        story_id="cand07",
        hook_title_ckb="خێرایی مۆدێل",
        keep_spans=(WordSpan(0, len(cand07_ws) - 1, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    cand07_trimmed = _trim_trailing_dangling_clause(cand07_ws, cand07_rec, min_duration_ms=10_000)
    assert cand07_ws[cand07_trimmed.keep_spans[-1].end_word_idx].w == "دەبێت"

    # Directional-verb closers pass _is_clean_clause_end; bare prep+postposition rejected.
    for pair in (
        ["نرخەکە", "چۆتە", "سەرەوە"],
        ["پلەی", "گەرما", "هاتۆتە", "خوارەوە"],
        ["خەڵک", "بچێتە", "دەرەوە"],
        ["کەسەکە", "دێتە", "ژوورەوە"],
        ["تیمەکە", "چووە", "پێشەوە"],
        ["تیمەکە", "هاتە", "دواوە"],
    ):
        dws = _words(pair)
        assert _is_clean_clause_end(dws, len(dws) - 1, 0) is True, pair
    bare_dir = _words(["تەنها", "لە", "سەرەوە"])
    assert _is_clean_clause_end(bare_dir, len(bare_dir) - 1, 0) is False

    # _snap_keep_spans_to_clause_bounds refuses extending forward across 'ئەگەر'.
    ext_toks = [
        *[f"وشە{i}" for i in range(18)],
        "تەواو",
        "دەبێت",
        "بە",
        "تەواوی",
        "ئەگەر",
        "ڕاستە",
    ]
    ext_ws = _words(ext_toks)
    snapped_ext = _snap_keep_spans_to_clause_bounds(ext_ws, (WordSpan(0, 21, "payoff"),))
    assert ext_ws[snapped_ext[0].end_word_idx].w != "ڕاستە"
    assert snapped_ext[0].end_word_idx <= 21

    # r09: backward subject recovery on prev_tok='ئەوەیە' & bare 'زۆر زۆر سنووردارە'.
    r09_ws = _words(
        [
            "تاکە",
            "کێشەکە",
            "ئەوەیە",
            "زۆر",
            "زۆر",
            "سنووردارە",
            "لە",
            "هەموو",
            "شوێنێک",
            "کار",
            "دەکات.",
        ],
        step_ms=420,
        gap_ms=40,
    )
    snapped_r09 = _snap_keep_spans_to_clause_bounds(r09_ws, (WordSpan(3, len(r09_ws) - 1, "hook"),))
    assert snapped_r09[0].start_word_idx == 0

    # r08: backward walk stops on fresh turn opener ('ئێستا') and never pulls prior 'زۆر کەم',
    # AND 1-word leftover adjective tail 'کەم ئێستا' is trimmed unconditionally even on short clips.
    r08_ws = _words(
        [
            "غەڵەتیشی",
            "زۆر",
            "کەم",
            "ئێستا",
            "لە",
            "دنیایا",
            "ئەو",
            "ئیشانە",
            "گۆڕاون",
            "بە",
            "تەواوی.",
        ],
        step_ms=420,
        gap_ms=40,
    )
    snapped_r08_mid = _snap_keep_spans_to_clause_bounds(
        r08_ws, (WordSpan(4, len(r08_ws) - 1, "hook"),)
    )
    assert snapped_r08_mid[0].start_word_idx == 3  # lands on 'ئێستا', never pulls 'کەم'!
    snapped_r08_tail = _snap_keep_spans_to_clause_bounds(
        r08_ws, (WordSpan(2, len(r08_ws) - 1, "hook"),)
    )
    assert snapped_r08_tail[0].start_word_idx == 3  # trims 'کەم' before 'ئێستا' unconditionally!

    # compile_story_to_assembly_spans: <900ms clean tail within 0..900ms gap -> COALESCE;
    # <900ms unclosed conditional ('ئەگەر ڕاستە') -> POP (zero <900ms spliced tail).
    coal_words = (
        Word("ئەم", 0, 400, 0.98),
        Word("سیستەمە", 440, 900, 0.98),
        Word("زۆر", 940, 1_300, 0.98),
        Word("خێرا", 1_340, 1_800, 0.98),
        Word("کار", 1_840, 2_200, 0.98),
        Word("دەکات.", 2_240, 2_700, 0.98),
        # Separate span 600ms later (0 <= tail_gap_ms <= 900), duration 460ms < 900ms, clean!
        Word("تەواو", 3_300, 3_520, 0.98),
        Word("دەبێت.", 3_540, 3_760, 0.98),
    )
    coal_rec = MultiCutStoryRecipe(
        story_id="tail-coalesce",
        hook_title_ckb="خێرایی سیستەم",
        keep_spans=(WordSpan(0, 5, "setup"), WordSpan(6, 7, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    coal_tl = compile_story_to_assembly_spans(
        coal_words, coal_rec, auto_prune_fillers=False, clip_pad_before_ms=60, clip_pad_after_ms=60
    )
    assert len(coal_tl.assembly_spans) == 1
    assert coal_tl.assembly_spans[0].duration_ms >= 900
    assert coal_tl.remapped_words[-1].w == "دەبێت."
    assert coal_tl.semantic_cut_times_ms == ()

    # Unclosed conditional <900ms tail ('ئەگەر ڕاستە') within 600ms is POPPED, never coalesced/left!
    pop_words = (
        Word("ئەم", 0, 400, 0.98),
        Word("سیستەمە", 440, 900, 0.98),
        Word("زۆر", 940, 1_300, 0.98),
        Word("خێرا", 1_340, 1_800, 0.98),
        Word("کار", 1_840, 2_200, 0.98),
        Word("دەکات.", 2_240, 2_700, 0.98),
        Word("ئەگەر", 3_300, 3_520, 0.98),
        Word("ڕاستە", 3_540, 3_760, 0.98),
    )
    pop_rec = MultiCutStoryRecipe(
        story_id="tail-pop-cand07",
        hook_title_ckb="خێرایی سیستەم",
        keep_spans=(WordSpan(0, 5, "setup"), WordSpan(6, 7, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    pop_tl = compile_story_to_assembly_spans(
        pop_words, pop_rec, auto_prune_fillers=False, clip_pad_before_ms=60, clip_pad_after_ms=60
    )
    assert all(sp.duration_ms >= 900 for sp in pop_tl.assembly_spans)
    assert pop_tl.remapped_words[-1].w == "دەکات."

    # snap_story_bookends_with_llm steps backward up to -6 words (bounded by max_duration_ms)
    # and includes bilingual topic heading guidance ('مێدیسن پزیشکی').
    snap_toks = [
        "ژیری",
        "دەستکرد",
        "لەم",
        "بوارەدا",
        "زۆر",
        "خێرا",
        *[f"وشە{i}" for i in range(44)],
        "تەواو",
        "دەبێت.",
    ]
    snap_ws = tuple(Word(t, i * 450, i * 450 + 400, 0.96) for i, t in enumerate(snap_toks))
    snap_rec = MultiCutStoryRecipe(
        story_id="snap-back",
        hook_title_ckb="خێرایی ژیری دەستکرد",
        keep_spans=(WordSpan(4, len(snap_ws) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    seen_sys: list[str] = []
    seen_usr: list[str] = []

    def _fake_snap_back(**kw: Any) -> tuple[dict[str, Any], str]:
        seen_sys.append(str(kw.get("system_prompt") or ""))
        seen_usr.append(str(kw.get("user_prompt") or ""))
        return (
            {
                "opening_start_word_idx": 0,  # -4 words backward to recover subject 'ژیری دەستکرد'
                "closing_end_word_idx": len(snap_ws) - 1,
                "opening_reason": "recover missing subject",
                "closing_reason": "clean",
            },
            "gemini",
        )

    monkeypatch.setattr("hawedit.v8.story_editor._call_structured_llm", _fake_snap_back)
    snapped_ok = snap_story_bookends_with_llm(
        snap_ws, snap_rec, backend="gemini", max_duration_ms=30_000, min_duration_ms=15_000
    )
    assert snapped_ok.keep_spans[0].start_word_idx == 0
    assert "مێدیسن پزیشکی" in seen_sys[0]
    assert "allowed range: 0.." in seen_usr[0]

    # When stepping backward would exceed max_duration_ms, backward step is rejected cleanly.
    snapped_capped = snap_story_bookends_with_llm(
        snap_ws, snap_rec, backend="gemini", max_duration_ms=22_000, min_duration_ms=15_000
    )
    assert snapped_capped.keep_spans[0].start_word_idx == 4


# ---------------------------------------------------------------------------
# 4. Indefinite "1" -> "یەک" + preserve mixed-vs-pure Eastern digits
# ---------------------------------------------------------------------------


def test_p10_indefinite_one_and_mixed_vs_pure_eastern_digits() -> None:
    """Bare '1' before ێک/ێکم/ێکی/ێکت & پەتای -> 'یەک'; mixed vs pure Eastern digits preserved."""
    sent = Sentence(
        words=tuple(
            _words(
                [
                    "1",
                    "دەرمانێکم",
                    "١",
                    "کتێبێک",
                    "1",
                    "کارێکی",
                    "1",
                    "شتێکت",
                    "1",
                    "پەتای",
                    # Protected numerals remain untouched:
                    "100",
                    "دەرمانێکم",
                    "1.5",
                    "کتێبێک",
                    "$1",
                    "دەرمانێکم",
                    "1.",
                    "کتێبێک",
                ]
            )
        ),
        complete=True,
    )
    repaired, count = repair_kurdish_asr_orthography((sent,))
    assert count == 5
    assert [w.w for w in repaired[0].words] == [
        "یەک",
        "دەرمانێکم",
        "یەک",
        "کتێبێک",
        "یەک",
        "کارێکی",
        "یەک",
        "شتێکت",
        "یەک",
        "پەتای",
        "100",
        "دەرمانێکم",
        "1.5",
        "کتێبێک",
        "$1",
        "دەرمانێکم",
        "1.",
        "کتێبێک",
    ]
    # Strictly idempotent.
    repaired2, count2 = repair_kurdish_asr_orthography(repaired)
    assert count2 == 0 and repaired2 == repaired

    # Mixed vs pure Eastern digit contract preserved 100%.
    assert (
        _normalize_mixed_digits("نهێنی ١٥٪ی گۆرانی لە ١٠٠ ساڵدا")
        == "نهێنی ١٥٪ی گۆرانی لە ١٠٠ ساڵدا"
    )
    assert _normalize_mixed_digits("100 ساڵ و ١ گرامی") == "100 ساڵ و 1 گرامی"


# ---------------------------------------------------------------------------
# 5. Sorani ASR typo & hallucinated fused-echo repair guards
# ---------------------------------------------------------------------------


def test_p10_sorani_asr_suspects_typos_and_hallucinated_fused_echo_guard() -> None:
    """Doubled morphemes + لەدایکە flagged; typos repaired 1:1; fused-echo hallucination blocked."""
    suspect_ws = _words(["من", "ئیشەکەکەم", "شتێکێک", "کەسانان", "لەدایکە", "بە", "باشە"])
    suspects = detect_kurdish_asr_suspects(suspect_ws)
    assert 1 in suspects and "doubled-morpheme" in suspects[1]
    assert 2 in suspects and "doubled-morpheme" in suspects[2]
    assert 3 in suspects and "doubled-morpheme" in suspects[3]
    assert 4 in suspects and "split-candidate" in suspects[4]

    # Deterministic 1:1 repairs for لەدایکە بە/بێ and ئیشەکەکەم.
    typo_sent = Sentence(
        words=tuple(
            _words(["مناڵ", "لەدایکە", "بە", "دواتر", "لەدایکە", "بێ", "من", "ئیشەکەکەم."])
        ),
        complete=True,
    )
    fixed_sents, n_fixed = repair_kurdish_asr_orthography((typo_sent,))
    assert n_fixed == 5
    assert [w.w for w in fixed_sents[0].words] == [
        "مناڵ",
        "لەدایک",
        "ئەبێ",
        "دواتر",
        "لەدایک",
        "ئەبێ",
        "من",
        "ئیش ئەکەم.",
    ]
    assert [(w.start_ms, w.end_ms) for w in fixed_sents[0].words] == [
        (w.start_ms, w.end_ms) for w in typo_sent.words
    ]
    fixed_again, n_again = repair_kurdish_asr_orthography(fixed_sents)
    assert n_again == 0 and fixed_again == fixed_sents

    # Hallucinated fused-echo repair guard blocks 'جارێکە -> بەوجۆرەیە' after ['بەو', 'جۆرەیە'].
    assert is_hallucinated_fused_echo_repair("جارێکە", "بەوجۆرەیە", ["بەو", "جۆرەیە"]) is True
    assert is_hallucinated_fused_echo_repair("بەوجۆرەیا", "بەوجۆرەیە", ["بەو", "جۆرەیە"]) is False
    assert is_hallucinated_fused_echo_repair("مۆدەڵە", "مۆدێلە", ["بەو", "جۆرەیە"]) is False

    assert not _is_safe_single_word_repair("جارێکە", "بەوجۆرەیە", prev_tokens=("بەو", "جۆرەیە"))
    assert _is_safe_single_word_repair("مۆدەڵە", "مۆدێلە", prev_tokens=("بەو", "جۆرەیە"))

    echo_ws = _words(["ئەمە", "بەو", "جۆرەیە", "جارێکە", "تەواو", "دەبێت."])
    assert not _is_safe_multi_token_repair(
        echo_ws, op="replace", word_index=3, end_word_index=None, repaired="بەوجۆرەیە"
    )


# ---------------------------------------------------------------------------
# 6. Complete --lang en story editor parity
# ---------------------------------------------------------------------------


def test_p10_english_story_editor_parity() -> None:
    """English stories preserve punchlines, trim cleanly, and synthesize English cold opens."""
    en_punch = _words(
        ["The", "real", "secret", "is", "verification", "at", "every", "edge", "case"]
    )
    assert _is_clean_clause_end(en_punch, len(en_punch) - 1, 0, language="en") is True
    en_dang = _words(["The", "real", "secret", "is", "verification", "because"])
    assert _is_clean_clause_end(en_dang, len(en_dang) - 1, 0, language="en") is False

    # _trim_trailing_dangling_clause keeps clean EN punchlines, trims trailing 'and because'.
    en_clean_ws = [Word(f"word{i}", i * 600, i * 600 + 500, 0.98) for i in range(40)]
    en_clean_ws[-1] = Word("case", 39 * 600, 39 * 600 + 500, 0.98)
    clean_rec = MultiCutStoryRecipe(
        story_id="en-clean",
        hook_title_ckb="Why verification wins",
        keep_spans=(WordSpan(0, 39, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    kept_en = _trim_trailing_dangling_clause(
        en_clean_ws, clean_rec, min_duration_ms=15_000, language="en"
    )
    assert kept_en.keep_spans[-1].end_word_idx == 39

    en_dang_ws = [
        *en_clean_ws,
        Word("and", 40 * 600, 40 * 600 + 400, 0.98),
        Word("because", 41 * 600, 41 * 600 + 400, 0.98),
    ]
    dang_rec = MultiCutStoryRecipe(
        story_id="en-dang",
        hook_title_ckb="Why verification wins",
        keep_spans=(WordSpan(0, 41, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    trimmed_en = _trim_trailing_dangling_clause(
        en_dang_ws, dang_rec, min_duration_ms=15_000, language="en"
    )
    assert en_dang_ws[trimmed_en.keep_spans[-1].end_word_idx].w == "case"

    # trim_recipe_to_max_duration trims English cleanly to sentence boundary punctuation.
    en_sent_toks = [
        "First",
        "story",
        "sentence",
        "opens",
        "strong",
        "with",
        "real",
        "evidence",
        "today.",
        "Second",
        "sentence",
        "builds",
        "real",
        "tension",
        "around",
        "testing",
        "systems.",
        "Third",
        "sentence",
        "delivers",
        "the",
        "final",
        "payoff",
        "clearly.",
        "Fourth",
        "sentence",
        "adds",
        "extra",
        "bonus",
        "commentary",
        "afterwards.",
    ]
    en_long_ws = [
        Word(tok, i * 1_500, i * 1_500 + 1_200, 0.98) for i, tok in enumerate(en_sent_toks)
    ]
    long_rec = MultiCutStoryRecipe(
        story_id="en-long",
        hook_title_ckb="Why testing systems matters",
        keep_spans=(WordSpan(0, len(en_long_ws) - 1, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    trimmed_dur = trim_recipe_to_max_duration(
        en_long_ws, long_rec, max_duration_ms=36_000, min_duration_ms=20_000, language="en"
    )
    end_w = en_long_ws[trimmed_dur.keep_spans[-1].end_word_idx].w
    assert end_w == "clearly."

    # synthesize_cold_open_span synthesizes a clean 1.6-3.8s English cold open.
    co_toks = [
        # Beat 0
        "Engineers",
        "often",
        "skip",
        "automated",
        "verification",
        "checks.",
        # Beat 1 (starts with weak 'and' then a strong punchy climax sentence!)
        "and",
        "Verification",
        "caught",
        "90%",
        "of",
        "production",
        "bugs!",
    ]
    co_ws: list[Word] = []
    cur = 0
    for idx, tok in enumerate(co_toks):
        co_ws.append(Word(tok, cur, cur + 420, 0.98))
        cur += 420 + (350 if idx in (5, 6) else 50)
    co_rec = MultiCutStoryRecipe(
        story_id="en-co",
        hook_title_ckb="Verification catches 90% of bugs",
        keep_spans=(WordSpan(0, 5, "hook"), WordSpan(6, len(co_ws) - 1, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.95,
    )
    co_span = synthesize_cold_open_span(co_ws, co_rec, language="en")
    assert co_span is not None
    assert co_ws[co_span.start_word_idx].w == "Verification"
    assert co_ws[co_span.end_word_idx].w == "bugs!"


# ---------------------------------------------------------------------------
# 7. Complete --lang en 14-bit stress monitor parity + ckb unclosed conditional
# ---------------------------------------------------------------------------


def test_p10_stress_monitor_en_parity_and_ckb_unclosed_conditional(tmp_path: Path) -> None:
    """Stress monitor supports --lang en (Bits 3/4/9) and flags ckb unclosed conditionals in SRT."""
    mon = _load_stress_monitor()

    # English clip: Bit 3 checks Latin tokens & skips ي/ك; Bits 4 & 9 use EN language profile.
    en_srt = tmp_path / "en_clip.v8.srt"
    en_srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nVerification wins every time.\n\n"
        "2\n00:00:02,200 --> 00:00:04,400\nEngineers test every critical path.\n",
        encoding="utf-8",
    )
    en_words_data: dict[str, Any] = {
        "language": "en",
        "hook_title_ckb": "Why verification wins every time",
        "sub_engine": "skia",
        "words": [
            {"w": "Verification", "start_ms": 0, "end_ms": 500, "conf": 0.98},
            {"w": "wins", "start_ms": 520, "end_ms": 950, "conf": 0.98},
            {"w": "every", "start_ms": 980, "end_ms": 1_400, "conf": 0.98},
            {"w": "time.", "start_ms": 1_420, "end_ms": 1_950, "conf": 0.98},
            {"w": "Engineers", "start_ms": 2_200, "end_ms": 2_700, "conf": 0.98},
            {"w": "test", "start_ms": 2_720, "end_ms": 3_100, "conf": 0.98},
            {"w": "every", "start_ms": 3_120, "end_ms": 3_500, "conf": 0.98},
            {"w": "critical", "start_ms": 3_520, "end_ms": 3_950, "conf": 0.98},
            {"w": "path.", "start_ms": 3_980, "end_ms": 4_400, "conf": 0.98},
        ],
    }
    bit3_en, word_objs_en = mon._check_bit_3_kurdish_sorani(
        en_words_data,
        srt_path=en_srt,
        ass_path=tmp_path / "missing.ass",
        require_client_pack=True,
        language="en",
    )
    assert bit3_en.passed is True, bit3_en.summary
    assert bit3_en.details["latin_word_count"] == 9
    assert bit3_en.details["arabic_regression_count"] == 0

    bit4_en = mon._check_bit_4_story_context_closure(
        "en_clip",
        word_objs_en,
        words_data=en_words_data,
        grill_data=None,
        srt_path=en_srt,
        out_dur_s=4.5,
        language="en",
    )
    assert bit4_en.passed is True, bit4_en.summary

    bit9_en = mon._check_bit_9_subtitles_rtl_pacing(
        {"subtitle_p95_cps": 18.0, "subtitle_max_cps": 22.0, "trailing_cuts": []},
        en_words_data,
        srt_path=en_srt,
        ass_path=tmp_path / "missing.ass",
        require_client_pack=True,
        language="en",
    )
    assert bit9_en.passed is True, bit9_en.summary

    # English weak start / dangling end caught in Bits 4 & 9.
    bad_en_srt = tmp_path / "bad_en.v8.srt"
    bad_en_srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nAnd teams ship fast\n\n"
        "2\n00:00:02,100 --> 00:00:04,000\nverification matters because\n",
        encoding="utf-8",
    )
    bad_en_findings = mon._find_srt_dangling_clauses(bad_en_srt, language="en")
    assert len(bad_en_findings) == 2

    # CKB unclosed conditionals ('ئەگەر چۆیسەکەی باش نەبێ' and 'ئەگەر ڕاستە') caught in SRT!
    ckb_unclosed_srt = tmp_path / "ckb_unclosed.v8.srt"
    ckb_unclosed_srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\nئەمە تەواو دەکرێت\n\n"
        "2\n00:00:02,600 --> 00:00:05,000\nئەگەر چۆیسەکەی باش نەبێ\n",
        encoding="utf-8",
    )
    ckb_findings = mon._find_srt_dangling_clauses(ckb_unclosed_srt, language="ckb")
    assert any("unclosed conditional" in msg for msg in ckb_findings), ckb_findings

    ckb_short_srt = tmp_path / "ckb_short.v8.srt"
    ckb_short_srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\nئەمە تەواو دەکرێت\n\n"
        "2\n00:00:02,600 --> 00:00:05,000\nئەگەر ڕاستە\n",
        encoding="utf-8",
    )
    ckb_short_findings = mon._find_srt_dangling_clauses(ckb_short_srt, language="ckb")
    assert any("unclosed conditional" in msg for msg in ckb_short_findings), ckb_short_findings

    # Complete 2-clause CKB conditional passes cleanly.
    ckb_closed_srt = tmp_path / "ckb_closed.v8.srt"
    ckb_closed_srt.write_text(
        "1\n00:00:00,000 --> 00:00:03,000\nئەگەر قبووڵی نەکەین کارەساتە بۆ کۆمەڵگاکەمان\n",
        encoding="utf-8",
    )
    assert mon._find_srt_dangling_clauses(ckb_closed_srt, language="ckb") == []

    # CLI parser accepts optional --lang flag.
    parsed_args = mon._build_parser().parse_args(
        [
            "--clip-dir",
            str(tmp_path),
            "--clip-id",
            "en_clip",
            "--source-mp4",
            str(tmp_path / "src.mp4"),
            "--lang",
            "en",
        ]
    )
    assert parsed_args.lang == "en"
