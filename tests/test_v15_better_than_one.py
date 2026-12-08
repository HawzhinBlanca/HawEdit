"""HawEdit V15 'Better Than #1' regression and contract test suite.

Covers:
1. Contextual LLM Sorani editorial polish (`editorial_polish.py`): strict JSON schema,
   `reasoning_effort: "none"`, Sorani ezafe validation, conservative 1:1 ASR repairs,
   rejecting multi-word/numeric/non-Kurdish hallucinations, fail-stop on HTTP errors.
2. Face-aware safe-zone motion-graphics layout (`hyperframes_subs.py` + `compiler.py`):
   zero overlap between HookTitle/Insight/Stat/EndCard overlays and projected face boxes or
   the caption band, plus solid high-contrast caption pill CSS.
3. Monotonic non-overlapping `pace_viral_captions` across multi-cut seams + `پێش` non-trailing
   compound preservation (`tiktok_subs.py`).
4. Multi-stub trailing incomplete-sentence pruning (unclosed conditional + unclosed ezafe),
   strict cold-open modal/preposition guards, and `<60s` trailing-block duration capping
   (`story_editor.py` + `__main__.py`).
5. Opening-hook `>= 4_000 ms` B-roll protection, Wikimedia clutter/resolution/aspect filtering,
   unverified-Wikimedia gating, and ezafe-safe offline insight extraction (`broll.py`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit.transcripts import Word
from hawedit.v8.__main__ import build_episode_parser
from hawedit.v8.broll import (
    _WIKIMEDIA_CLUTTER_TITLE_RE,
    extract_kurdish_insight_callouts,
    resolve_visual_cues_to_broll,
    search_wikimedia_broll,
)
from hawedit.v8.compiler import DefaultV8SubtitleRenderer, LockedCropWindow
from hawedit.v8.editorial_polish import (
    EditorialPolishError,
    has_unclosed_sorani_ezafe,
    polish_clip_editorial_ckb,
)
from hawedit.v8.hyperframes_subs import (
    _compute_face_safe_card_y,
    _face_envelope_in_window,
    build_hyperframes_overlay_html,
)
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    compile_story_to_assembly_spans,
    plan_local_block_multicut_stories,
    synthesize_cold_open_span,
)
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import (
    ViralCaptionChunk,
    ViralCaptionWord,
    chunk_viral_kurdish_words,
    pace_viral_captions,
)


def _words(
    tokens: list[str], *, step_ms: int = 380, gap_ms: int = 60, start_ms: int = 0
) -> list[Word]:
    out: list[Word] = []
    cur = start_ms
    for tok in tokens:
        out.append(Word(w=tok, start_ms=cur, end_ms=cur + step_ms, conf=0.98))
        cur += step_ms + gap_ms
    return out


def test_editorial_polish_validates_schema_repairs_and_rejects_ezafe() -> None:
    assert has_unclosed_sorani_ezafe("پێویستییەکی") is True
    assert has_unclosed_sorani_ezafe("لە ناو کۆمەڵگا بۆ") is True
    assert has_unclosed_sorani_ezafe("نوخبەکە جێگای دڵخۆشییە") is False

    tokens = [
        "لە",
        "کۆمەڵگادا",
        "زۆربەی",
        "خەڵک",
        "سەرقاڵی",
        "ژیانی",
        "ڕۆژانەن",
        "بەڵام",
        "پانزە",
        "لە",
        "سەد",
        "لە",
        "نوخبەکە",
        "بکاتن",
        "گۆڕانکاری",
        "گەورە",
        "لە",
        "ناو",
        "شاردا",
        "دروست",
        "دەکەن",
        "ساڵۆنێکای",
        "گەورە",
        "هەیە",
    ]
    wlist = _words(tokens)
    seen_body: dict[str, Any] = {}

    def _tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        assert url.endswith("/chat/completions")
        assert body is not None
        seen_body.update(json.loads(body.decode("utf-8")))
        resp = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "hook_title_ckb": "نهێنی ١٥٪ی نوخبەی کۆمەڵگا",
                                "word_repairs": [
                                    {
                                        "word_index": 13,
                                        "original": "بکاتن",
                                        "repaired": "بکات",
                                        "reason": "asr_verb",
                                    },
                                    {
                                        "word_index": 21,
                                        "original": "ساڵۆنێکای",
                                        "repaired": "ساڵۆنێکدا",
                                        "reason": "asr_locative",
                                    },
                                    # Multi-word expansion must be rejected.
                                    {
                                        "word_index": 1,
                                        "original": "کۆمەڵگادا",
                                        "repaired": "ناو کۆمەڵگادا",
                                        "reason": "multi_word",
                                    },
                                    # Non-Kurdish ASCII repair must be rejected.
                                    {
                                        "word_index": 2,
                                        "original": "زۆربەی",
                                        "repaired": "most",
                                        "reason": "english",
                                    },
                                ],
                                "insight_cards": [
                                    {
                                        "anchor_word_idx": 14,
                                        "kicker_ckb": "ئاماری گرنگ",
                                        "headline_ckb": "پێویستییەکی",
                                        "stat_hero": "",
                                    },
                                    {
                                        "anchor_word_idx": 15,
                                        "kicker_ckb": "ئاماری گرنگ",
                                        "headline_ckb": "ڕێژەی نوخبەی کارا",
                                        "stat_hero": "15%",
                                    },
                                ],
                                "visual_cues": [
                                    {
                                        "anchor_word_idx": 16,
                                        "query_en": "modern city skyline aerial dusk",
                                        "layout": "broll_pip",
                                        "duration_ms": 2600,
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        return 200, json.dumps(resp).encode("utf-8")

    res = polish_clip_editorial_ckb(
        wlist,
        duration_ms=24_000,
        backend="local-omni",
        model_id="qwen3.8-27b-obliterated",
        base_url="http://127.0.0.1:1234/v1",
        transport=_tx,
    )
    assert seen_body["reasoning_effort"] == "none"
    assert seen_body["temperature"] == 0.0
    assert res.hook_title_ckb == "نهێنی ١٥٪ی نوخبەی کۆمەڵگا"
    assert [(r.word_index, r.repaired) for r in res.word_repairs] == [
        (13, "بکات"),
        (21, "ساڵۆنێکدا"),
    ]
    assert len(res.insight_interrupts) == 1
    assert res.insight_interrupts[0].text_ckb == "15% | ڕێژەی نوخبەی کارا"
    assert len(res.visual_cues) == 1
    assert res.visual_cues[0].query_en == "modern city skyline aerial dusk"


def test_editorial_polish_fail_stops_on_http_error() -> None:
    wlist = _words(["سڵاو", "هاوڕێیان", "ئەمڕۆ", "باس", "دەکەین"])

    def _err_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        return 503, b"service unavailable"

    with pytest.raises(EditorialPolishError, match="HTTP 503"):
        polish_clip_editorial_ckb(
            wlist,
            duration_ms=8_000,
            backend="local-omni",
            model_id="test-model",
            base_url="http://127.0.0.1:1234/v1",
            transport=_err_tx,
        )


def test_face_safe_card_layout_and_solid_caption_pills() -> None:
    # Closeup face occupying y=[140..920]: top headroom too tight (<44), chest [962..1114] fits!
    y_closeup = _compute_face_safe_card_y(
        face_envelope=(140, 920),
        card_height_px=152,
        y_center_px=1420,
        canvas_height=1920,
        preferred_zone="top",
        default_y=148,
    )
    assert y_closeup >= 920 + 42
    assert y_closeup + 152 <= 1420 - 150

    # Wide shot with plenty of headroom y=[460..840]: top preference stays safely above forehead.
    y_wide = _compute_face_safe_card_y(
        face_envelope=(460, 840),
        card_height_px=144,
        y_center_px=1420,
        canvas_height=1920,
        preferred_zone="top",
        default_y=148,
    )
    assert y_wide + 144 <= 460 - 28

    # Window envelope unions multiple shots cleanly.
    env = _face_envelope_in_window(
        [(0, 2000, 200, 760), (2000, 5000, 120, 880)],
        start_ms=1500,
        end_ms=3000,
    )
    assert env == (120, 880)

    # DefaultV8SubtitleRenderer projects locked crops into 1080x1920 face boxes.
    renderer = DefaultV8SubtitleRenderer()
    renderer.set_face_boxes(
        (
            LockedCropWindow(
                start_ms=0,
                end_ms=4000,
                focus_x_px=960,
                face_center_y_px=380,
                face_height_px=240,
            ),
        ),
        source_width=1920,
        source_height=1080,
    )
    assert len(renderer._face_boxes_ms) == 1
    s_ms, e_ms, f_top, f_bot = renderer._face_boxes_ms[0]
    assert (s_ms, e_ms) == (0, 4000)
    assert 0 <= f_top < f_bot <= 1920

    # HyperFrames HTML uses solid gradient gold/lime active pills and face-safe hook placement.
    chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "نوخبەکە", 200, 700, True),),
        start_ms=200,
        end_ms=700,
        has_power_word=True,
    )
    html = build_hyperframes_overlay_html(
        (chunk,),
        duration_ms=8_000,
        hook_title_ckb="پرسیارێکی گرنگ دەربارەی نوخبە",
        visual_interrupts=((3000, 5500, "15% | ڕێژەی نوخبە", "top"),),
        style_preset=get_client_style_preset("viral_gold"),
        face_boxes_ms=((0, 8000, 140, 900),),
    )
    assert "linear-gradient(180deg" in html
    assert "color: #090b10;" in html
    # Hook card must be pushed below the closeup face (y >= 942), not onto the forehead at y=148!
    assert '"y_top_px": 942' in html


def test_tiktok_subs_monotonic_pacing_and_pesh_non_trailing() -> None:
    # Overlapping multi-cut words must be clamped monotonically without violating SRT order.
    overlap_words = [
        Word(w="کۆمەڵگاکەمان.", start_ms=65_800, end_ms=66_180, conf=1.0),
        Word(w="داهاتوو", start_ms=66_082, end_ms=66_450, conf=1.0),
    ]
    paced = pace_viral_captions(
        overlap_words,
        duration_ms=68_000,
    )
    assert len(paced) == 2
    assert paced[0].end_ms <= paced[1].start_ms

    # 'پێش' must stay attached to its following word rather than dangling at chunk tail.
    seq = _words(["کاری", "پێش", "خستنی", "کۆمەڵگا"])
    chunks = chunk_viral_kurdish_words(seq)
    for ch in chunks[:-1]:
        assert ch.words[-1].text != "پێش"


def test_story_editor_multi_stub_pruning_cold_open_guards_and_duration_cap() -> None:
    # Simulate Cosmos ending: complete payoff run, then 1s pause + 4-word unclosed conditional,
    # then 1s pause + 6-word unclosed ezafe tail ('لە خوێندنی').
    body_toks = [
        "لە",
        "ناو",
        "هەموو",
        "کۆمەڵگایەکدا",
        "ژمارەیەکی",
        "کەم",
        "لە",
        "خەڵک",
        "دەبنە",
        "پێشەنگی",
        "گۆڕانکاری",
        "نوخبەکە",
        "جێگای",
        "دڵخۆشییە",
    ]
    wlist = _words(body_toks, step_ms=350, gap_ms=50, start_ms=0)
    # Pause >= 900ms splits into run[-2]: unclosed conditional 'دڵنیام ئەگەر بیرم بێ'
    cond_start = wlist[-1].end_ms + 1_100
    wlist.extend(
        _words(["دڵنیام", "ئەگەر", "بیرم", "بێ"], step_ms=320, gap_ms=40, start_ms=cond_start)
    )
    # Pause >= 900ms splits into run[-1]: unclosed ezafe 'بەس ئەو ١٢ ساڵەی لە خوێندنی'
    ez_start = wlist[-1].end_ms + 1_100
    wlist.extend(
        _words(
            ["بەس", "ئەو", "١٢", "ساڵەی", "لە", "خوێندنی"],
            step_ms=320,
            gap_ms=40,
            start_ms=ez_start,
        )
    )
    recipe = MultiCutStoryRecipe(
        story_id="cosmos-tail",
        hook_title_ckb="نوخبەکە جێگای دڵخۆشییە",
        keep_spans=(WordSpan(0, len(wlist) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    compiled = compile_story_to_assembly_spans(wlist, recipe, max_internal_pause_ms=750)
    final_words = [w.w for w in compiled.remapped_words]
    assert final_words[-1] == "دڵخۆشییە"
    assert "خوێندنی" not in final_words
    assert "ئەگەر" not in final_words

    # Cold-open synthesizer must reject a subjectless bare modal ('دەبێ ...') or cut preposition.
    modal_words = _words(
        [
            "سەرەتا",
            "ئەمە",
            "گرنگە",
            "دەبێ",
            "زوو",
            "ئەم",
            "کارە",
            "تەواو",
            "بکەین",
            "لە",
            "کۆتاییدا",
            "چاک",
            "دەبێت",
        ],
        step_ms=420,
        gap_ms=40,
    )
    co_recipe = MultiCutStoryRecipe(
        story_id="modal-check",
        hook_title_ckb="کارە گرنگەکە",
        keep_spans=(WordSpan(0, len(modal_words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.85,
    )
    co = synthesize_cold_open_span(modal_words, co_recipe)
    if co is not None:
        assert modal_words[co.start_word_idx].w != "دەبێ"

    # Local block planner trims excess trailing blocks so duration stays within max_duration_ms.
    long_words: list[Word] = []
    cur_t = 0
    for i in range(18):
        sent = _words(
            [f"بیرۆکەی{i}", "گەورە", "لە", "کۆمەڵگادا", "گرنگە", "و", "کاریگەری", "هەیە."],
            step_ms=420,
            gap_ms=60,
            start_ms=cur_t,
        )
        long_words.extend(sent)
        cur_t = sent[-1].end_ms + 700

    def _dom_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "stories": [
                                            {
                                                "story_id": "long-trimmed",
                                                "hook_title_ckb": "کاریگەری بیرۆکەی گەورە",
                                                "keep_block_ids": list(range(18)),
                                                "cold_open_block_id": -1,
                                                "stat_cues": [],
                                                "rationale_ckb": "test",
                                                "viral_score": 0.9,
                                            }
                                        ]
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            ),
        )

    planned = plan_local_block_multicut_stories(
        long_words,
        max_stories=1,
        min_duration_ms=24_000,
        max_duration_ms=45_000,
        model_id="local-test",
        transport=_dom_tx,
    )
    assert len(planned) == 1
    total_span_ms = sum(
        long_words[sp.end_word_idx].end_ms - long_words[sp.start_word_idx].start_ms
        for sp in planned[0].keep_spans
    )
    assert total_span_ms <= int(45_000 * 1.15)


def test_broll_hook_guard_wikimedia_clutter_and_ezafe_insight(tmp_path: Path) -> None:
    # Cluttered device/screenshot/eBay titles must be rejected immediately.
    assert _WIKIMEDIA_CLUTTER_TITLE_RE.search("File:Palm_PDA_eBay_screenshot.jpg") is not None
    assert _WIKIMEDIA_CLUTTER_TITLE_RE.search("File:Golden_Gate_Bridge_sunset.jpg") is None

    # Wikimedia search rejects low-res (<800x540) and cluttered titles even when license is CC0.
    def _wm_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        return (
            200,
            json.dumps(
                {
                    "query": {
                        "pages": {
                            "1": {
                                "title": "File:Old_eBay_PDA_screen.jpg",
                                "imageinfo": [
                                    {
                                        "mime": "image/jpeg",
                                        "width": 1600,
                                        "height": 1200,
                                        "url": "https://upload.wikimedia.org/ebay.jpg",
                                        "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                                    }
                                ],
                            },
                            "2": {
                                "title": "File:Tiny_galaxy.jpg",
                                "imageinfo": [
                                    {
                                        "mime": "image/jpeg",
                                        "width": 640,
                                        "height": 480,
                                        "url": "https://upload.wikimedia.org/tiny.jpg",
                                        "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                                    }
                                ],
                            },
                        }
                    }
                }
            ).encode("utf-8"),
        )

    assert search_wikimedia_broll("galaxy stars", tmp_path / "cache", transport=_wm_tx) is None

    # Opening-hook guard: visual B-roll anchored at 1_200 ms is pushed to >= 4_000 ms,
    # and unverified Wikimedia is skipped when both vision verifiers are False.
    local_dir = tmp_path / "local_broll"
    local_dir.mkdir()
    img = local_dir / "galaxy_stars.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128)
    b_items, _ = resolve_visual_cues_to_broll(
        (
            VisualCue(
                anchor_word_idx=1,
                duration_ms=2500,
                layout="broll_fullscreen",
                query_en="galaxy stars",
            ),
            VisualCue(
                anchor_word_idx=2,
                duration_ms=2500,
                layout="broll_pip",
                query_en="unmatched topic",
            ),
        ),
        {1: 1_200, 2: 12_000},
        duration_ms=30_000,
        cache_dir=tmp_path / "cache2",
        broll_dir=local_dir,
        enable_web_stock=True,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=False,
        transport=_wm_tx,
    )
    assert len(b_items) == 1
    assert b_items[0].start_ms >= 4_000

    # Offline insight extractor refuses unclosed Sorani ezafe phrases like 'پێویستییەکی'.
    ins_words = _words(
        [
            "سەرەتا",
            "باس",
            "لە",
            "بابەتێک",
            "دەکەین",
            "کە",
            "زۆر",
            "گرنگە",
            "پێویستییەکی",
            "گەورەی",
            "هەیە",
        ],
        step_ms=1_500,
        gap_ms=500,
        start_ms=10_000,
    )
    cards = extract_kurdish_insight_callouts(ins_words, duration_ms=36_000, max_cards=2)
    for card in cards:
        headline = card.text_ckb.split("|", 1)[-1].strip()
        assert not has_unclosed_sorani_ezafe(headline)


def test_pro_episode_parser_accepts_default_and_override() -> None:
    parser = build_episode_parser()
    args = parser.parse_args(["ep.mp4", "--out-dir", "out", "--pro"])
    assert args.pro is True
    assert args.max_duration_ms == 68_000
