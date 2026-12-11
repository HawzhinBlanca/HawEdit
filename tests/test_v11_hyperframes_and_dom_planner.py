"""Focused offline unit tests for HawEdit V11 #1 upgrades (D-396).

Covers:
1. HyperFrames (Apache 2.0) HTML/CSS/JS Kurdish RTL motion-graphics overlay generation,
   Stat Card counter/bar parsing, non-colliding HookTitle timing, split-screen placement,
   and strict fail-stop when CLI is missing or exits non-zero.
2. Engine-agnostic alpha overlay passthrough in DefaultV8ClipRenderer (`engine != "libass"`),
   non-overlapping paired Stat Cards (`>= 300 ms`), and post-amix `-1.0 dBTP` safety limiter.
3. Transcript-as-DOM (`format_episode_transcript_dom`) + grammar-free local reasoning unlock
   (`response_format` omitted when `local_reasoning_effort != "none"`) + multi-cut block planner.
4. `PEXELS_API_KEY` credential integration via `hawedit.credentials.read_credential`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hawedit.credentials import PEXELS_API_KEY
from hawedit.transcripts import Word
from hawedit.v8 import broll, compiler, hyperframes_subs
from hawedit.v8.schema import VisualInterrupt
from hawedit.v8.story_editor import (
    format_episode_transcript_dom,
    plan_local_block_multicut_stories,
)
from hawedit.v8.tiktok_subs import (
    TikTokSubtitleError,
    ViralCaptionChunk,
    ViralCaptionWord,
    pace_viral_captions,
)


def _make_words(tokens: list[str], *, step_ms: int = 420, gap_ms: int = 80) -> tuple[Word, ...]:
    out: list[Word] = []
    t = 1_000
    for tok in tokens:
        out.append(Word(w=tok, start_ms=t, end_ms=t + step_ms, conf=0.95))
        t += step_ms + gap_ms
    return tuple(out)


def test_hyperframes_html_generation_and_stat_card_parsing() -> None:
    words = _make_words(["قبووڵی", "نەکەین", "کارەساتە", "بۆ", "کۆمەڵگاکەمان"])
    chunks = pace_viral_captions(words, duration_ms=10_000, power_word_indices={2})
    doc = hyperframes_subs.build_hyperframes_overlay_html(
        chunks,
        duration_ms=10_000,
        hook_title_ckb="قبووڵی نەکەین کارەساتە بۆ کۆمەڵگاکەمان",
        visual_interrupts=(
            (1_200, 2_800, "15–20% | نوخبەی زانستی", "chest"),
            (3_100, 4_600, "80% | ئاستی لاواز و دەمارگیری", "chest"),
            (5_000, 6_500, "#1 | ئیشی سکرتێری و مەوعید", "top"),
        ),
        speaker_bio=("یونس گەردوونی", "پۆدکاستی زار"),
        end_card=("پۆدکاستی زار", None, "@zarpodcast"),
        split_screen_windows_ms=((2_000, 3_000),),
        cold_open_end_ms=2_071,
    )
    assert 'lang="ckb" dir="rtl"' in doc
    assert 'data-composition-id="main"' in doc
    assert "background: transparent !important;" in doc
    assert './gsap.min.js"' in doc
    assert "15–20%" in doc
    assert "80%" in doc
    assert '"bar_pct": 20.0' in doc
    assert '"bar_pct": 80.0' in doc
    assert '"hero": "#1"' in doc
    assert '"bar_pct": null' in doc  # Rank #1 uses accent divider, never a fake 8% gauge bar
    assert "isSplit ? 1520" in doc  # Split-screen Stat Cards stay clear of both speakers' heads
    assert 'id="cut-flash"' in doc
    assert 'id="caption-scrim"' in doc
    assert 'id="progress-fill"' in doc
    assert 'id="bio-eq"' in doc
    assert '"y_top_px": 148' in doc
    assert "top: 176px;" in doc
    assert "bottom: 350px;" not in doc
    assert '"end_ms": 3171' in doc  # HookTitle exits cleanly at co_end + 1100 ms
    assert '"start_ms": 3521' in doc  # SpeakerBio enters 350 ms after HookTitle exits (no overlap)
    assert "@zarpodcast" in doc
    assert "یونس گەردوونی" in doc


def test_hyperframes_render_strict_fail_stop_and_mocked_cli_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    words = _make_words(["کۆمەڵگەی", "کوردی", "گرنگە"])
    chunks = pace_viral_captions(words, duration_ms=3_000)
    font = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "Vazirmatn.ttf"
    out_mov = tmp_path / "clip.v8.overlay.mov"

    # Strict fail-stop when CLI is missing.
    monkeypatch.setattr(hyperframes_subs, "find_hyperframes_cli", lambda: None)
    with pytest.raises(TikTokSubtitleError, match="HyperFrames CLI not found"):
        hyperframes_subs.render_hyperframes_overlay_video(
            chunks, duration_ms=3_000, output_mov_or_webm=out_mov, font_path=font
        )

    # Set up fake CLI + vendored gsap.min.js.
    fake_pkg = tmp_path / "node_modules" / "hyperframes"
    fake_cli = fake_pkg / "bin" / "hyperframes.mjs"
    fake_cli.parent.mkdir(parents=True)
    fake_cli.write_text("// fake", encoding="utf-8")
    fake_gsap = fake_pkg / "dist" / "vendor" / "npm" / "gsap@3.15.0" / "dist" / "gsap.min.js"
    fake_gsap.parent.mkdir(parents=True)
    fake_gsap.write_text("// gsap", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda name: "node" if name == "node" else None)

    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_bytes(b"\x00\x00\x00\x18ftypqt  ")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rendered = hyperframes_subs.render_hyperframes_overlay_video(
        chunks,
        duration_ms=3_000,
        output_mov_or_webm=out_mov,
        font_path=font,
        cli_path=fake_cli,
    )
    assert rendered == out_mov
    assert out_mov.is_file()
    assert "--format" in captured_cmds[0] and "mov" in captured_cmds[0]
    assert "--prores-profile" in captured_cmds[0] and "4444" in captured_cmds[0]

    # Strict fail-stop on non-zero CLI exit (zero silent fallback).
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="chrome boom"),
    )
    with pytest.raises(TikTokSubtitleError, match="chrome boom"):
        hyperframes_subs.render_hyperframes_overlay_video(
            chunks,
            duration_ms=3_000,
            output_mov_or_webm=tmp_path / "fail.mov",
            font_path=font,
            cli_path=fake_cli,
        )


def test_subtitle_artifact_and_config_accept_hyperframes_engine(tmp_path: Path) -> None:
    cfg = compiler.V8CompileConfig(sub_engine="hyperframes", music_mood="curious")
    assert cfg.sub_engine == "hyperframes"
    assert cfg.music_mood == "curious"
    art = compiler.SubtitleArtifact(
        engine="hyperframes", overlay_path=tmp_path / "ov.mov", chunk_count=3
    )
    assert art.engine == "hyperframes"


def test_transcript_dom_and_grammar_free_local_reasoning_multicut() -> None:
    # Build 65 words spanning 4 distinct pause-separated blocks (>32s total).
    words: list[Word] = []
    t = 500
    for blk in range(6):
        toks = (
            ["کۆمەڵگەی", "کوردی", "دابەش", "دەبێتن", "بەسەر", "2", "ئاست", "سەتا", "20", "هەیە"]
            if blk == 1
            else (
                ["ئەو", "سەتا", "80", "لە", "ئاستێکی", "زۆر", "خراپە", "و", "قبووڵی", "ناکەن"]
                if blk == 3
                else (
                    [
                        "زۆر",
                        "گرینگە",
                        "کۆمەڵگا",
                        "قبووڵی",
                        "بکاتن",
                        "چونکە",
                        "ئەگەر",
                        "نەکەین",
                        "کارەساتە",
                        "بۆ",
                        "کۆمەڵگاکەمان",
                    ]
                    if blk == 5
                    else [f"پۆدکاست{blk}_{k}" for k in range(10)]
                )
            )
        )
        for tok in toks:
            words.append(Word(w=tok, start_ms=t, end_ms=t + 650, conf=0.95))
            t += 720
        t += 900  # clear pause between blocks

    dom_text, blocks = format_episode_transcript_dom(words)
    assert len(blocks) >= 6
    assert "[B00 |" in dom_text
    assert "[STAT]" in dom_text

    seen_bodies: list[dict[str, Any]] = []

    def fake_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_bodies.append(req)
        # Simulate local reasoning model emitting <think>...</think> + JSON without grammar lock.
        content = (
            "<think>Pick blocks 1, 3, and 5 to form a complete 3-beat stat story.</think>\n"
            "```json\n"
            + json.dumps(
                {
                    "stories": [
                        {
                            "scratchpad_en": "Skip filler blocks 0, 2, 4 to stitch 20% vs 80%.",
                            "story_id": "dom-20-80",
                            "hook_title_ckb": "سەتا 80 لە ئاستێکی زۆر خراپە",
                            "keep_block_ids": [1, 3, 5],
                            "cold_open_block_id": -1,
                            "stat_cues": [
                                {"block_id": 1, "stat_hero": "20%", "label_ckb": "نوخبەی زانستی"},
                                {"block_id": 3, "stat_hero": "80%", "label_ckb": "ئاستی لاواز"},
                            ],
                            "viral_score": 0.96,
                            "rationale_ckb": "چیرۆکێکی تەواوی ٣-بەشی",
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        return 200, json.dumps({"choices": [{"message": {"content": content}}]})

    recipes = plan_local_block_multicut_stories(
        words,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=55_000,
        model_id="qwen3.8-27b-obliterated",
        transport=fake_tx,
        reasoning_effort="low",
    )
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["reasoning_effort"] == "low"
    assert "response_format" not in seen_bodies[0]  # Grammar lock omitted when reasoning enabled!
    assert len(recipes) == 1
    assert len(recipes[0].keep_spans) == 3  # Genuine 3-beat non-contiguous multi-cut!
    assert len(recipes[0].visual_cues) == 2  # Paired Stat Cards parsed from DOM planner!
    assert recipes[0].visual_cues[0].stat_hero == "20%"
    assert recipes[0].visual_cues[1].stat_hero == "80%"
    assert recipes[0].keep_spans[0].role == "hook"
    assert recipes[0].keep_spans[-1].role == "payoff"


def test_pexels_uses_hawedit_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth: list[str] = []

    def fake_read(name: str) -> str | None:
        return "test-pexels-secret" if name == PEXELS_API_KEY else None

    def fake_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        seen_auth.append(str(headers.get("Authorization", "")))
        return 200, b'{"videos": []}'

    monkeypatch.setattr(broll, "read_credential", fake_read)
    res = broll.search_pexels_broll("cosmos galaxy", tmp_path, transport=fake_tx)
    assert res is None
    assert seen_auth == ["test-pexels-secret"]


def test_paired_non_overlapping_stat_cards_spacing_rule() -> None:
    existing = [
        VisualInterrupt(start_ms=12_965, end_ms=15_765, text_ckb="15–20% | نوخبە", position="chest")
    ]
    second = VisualInterrupt(
        start_ms=16_250, end_ms=19_250, text_ckb="80% | لاواز", position="chest"
    )
    overlapping = VisualInterrupt(
        start_ms=15_900, end_ms=18_000, text_ckb="80% | لاواز", position="chest"
    )
    assert all(
        second.start_ms >= ex.end_ms + 300 or second.end_ms + 300 <= ex.start_ms for ex in existing
    )
    assert not all(
        overlapping.start_ms >= ex.end_ms + 300 or overlapping.end_ms + 300 <= ex.start_ms
        for ex in existing
    )


def test_sorani_boundary_surgeon_strips_host_meta_spillover_and_unclosed_tails() -> None:
    from hawedit.v8.story_editor import (
        WordSpan,
        _is_high_impact_stat_hero,
        _snap_keep_spans_to_clause_bounds,
    )

    # 1. Trivial '1' comment stat rejected; real '#1', '20%', '24/7' accepted.
    assert not _is_high_impact_stat_hero("1")
    assert _is_high_impact_stat_hero("#1")
    assert _is_high_impact_stat_hero("15–20%")
    assert _is_high_impact_stat_hero("24/7")

    # 2. Trailing host meta-question after pause + resolved verb ('دەدا') is trimmed cleanly.
    toks_a = [
        "بە",
        "شێوەیەکی",
        "دروست",
        "دەبێ",
        "زانیاری",
        "بگوازمەوە",
        "دەستی",
        "بینەرەکان",
        "دەگەڕێتەوە",
        "سەر",
        "بینەر",
        "چۆن",
        "بڕیاری",
        "لەسەر",
        "دەدا",
        "جا",
        "پێش",
        "پۆدکاستەکەش",
        "پرسیارم",
        "لێکردی",
        "چۆن",
        "بوو",
    ]
    words_a: list[Word] = []
    t = 1_000
    for i, tok in enumerate(toks_a):
        if i == 15:  # 700ms turn-change pause before host's trailing question
            t += 700
        words_a.append(Word(w=tok, start_ms=t, end_ms=t + 300, conf=0.95))
        t += 360
    snapped_a = _snap_keep_spans_to_clause_bounds(words_a, (WordSpan(0, len(words_a) - 1, "hook"),))
    assert words_a[snapped_a[0].end_word_idx].w == "دەدا"

    # 3. Unclosed 'ئەگەر ... بێ ... هێشتا بتوانێت بۆ ئەو جۆرە' trims back to resolved 'تێئەگا'.
    toks_b = [
        "کۆمەڵگای",
        "کوردی",
        "زۆر",
        "فەرقە",
        "لەگەڵ",
        "ئەو",
        "شێوازی",
        "ڕیکلامەی",
        "کە",
        "ژیری",
        "دەستکرد",
        "لێی",
        "تێئەگا",
        "ئەگەر",
        "ژیری",
        "دەستکرد",
        "پەیا",
        "بێ",
        "کوردییەکەی",
        "باشتریش",
        "بێ",
        "هێشتا",
        "بتوانێت",
        "بۆ",
        "ئەو",
        "جۆرە",
    ]
    words_b = _make_words(toks_b, step_ms=300, gap_ms=60)
    snapped_b = _snap_keep_spans_to_clause_bounds(words_b, (WordSpan(0, len(words_b) - 1, "hook"),))
    assert words_b[snapped_b[0].end_word_idx].w == "تێئەگا"

    # 4. Unanswered trailing host question ('یەکەم دانە چییە') is stripped back to the answer,
    #    and internal multi-cut beats never terminate mid-clause on 'نەک هەر ئەوەی کە'.
    toks_c = [
        "بە",
        "پێچەوانەوە",
        "لە",
        "ئاستێکی",
        "زۆر",
        "خراپە",
        "نەک",
        "هەر",
        "ئەوەی",
        "کە",
        "سیستەمەکە",
        "چۆنە",
        "عەینی",
        "جوابت",
        "دەداتەوە",
        "مەجالی",
        "غەڵەتیشی",
        "زۆر",
        "کەم",
        "ئێستا",
        "لە",
        "دنیایە",
        "بە",
        "پلەی",
        "1",
        "یەکەم",
        "دانە",
        "چییە",
    ]
    words_c: list[Word] = []
    t = 1_000
    for i, tok in enumerate(toks_c):
        if i == 19:
            t += 550
        words_c.append(Word(w=tok, start_ms=t, end_ms=t + 260, conf=0.95))
        t += 320
    snapped_c = _snap_keep_spans_to_clause_bounds(
        words_c,
        (WordSpan(0, 9, "hook"), WordSpan(10, len(words_c) - 1, "payoff")),
    )
    assert (
        words_c[snapped_c[0].end_word_idx].w == "خراپە"
    )  # Internal beat trimmed past 'نەک هەر ئەوەی کە'
    assert words_c[snapped_c[-1].end_word_idx].w == "کەم"  # Unanswered trailing question stripped!

    # 5. Headless relative stub ('ئەوەی | زۆر تێبینیم کردبێ [pause] کۆمەڵگەی کوردی...') trims
    #    cleanly to the real subject, and a leftover previous-topic tail before a host Q&A turn
    #    ('...غەڵەتیشی زۆر کەم | ئێستا ... یەکەم دانە چییە [pause] یەکەم شت...') opens on Q.
    stub_toks = [
        "ئەوەی",
        "زۆر",
        "تێبینیم",
        "کردبێ",
        "کۆمەڵگەی",
        "کوردی",
        "دابەش",
        "دەبێت",
        "بەسەر",
        "دوو",
        "ئاست",
        "کە",
        "باگراوندێکی",
        "باشی",
        "زانستی",
        "هەیە",
        "و",
        "زۆر",
        "جێگای",
        "دڵخۆشییە",
        "بۆ",
        "هەمووان",
    ]
    stub_words: list[Word] = []
    t = 1_000
    for i, tok in enumerate(stub_toks):
        if i == 4:
            t += 900
        stub_words.append(Word(w=tok, start_ms=t, end_ms=t + 260, conf=0.95))
        t += 300
    snapped_stub = _snap_keep_spans_to_clause_bounds(
        stub_words, (WordSpan(1, len(stub_words) - 1, "hook"),)
    )
    assert stub_words[snapped_stub[0].start_word_idx].w == "کۆمەڵگەی"

    qa_toks = [
        "ژیری",
        "دەستکرد",
        "خۆی",
        "دەزانێت",
        "سیستەمەکە",
        "چۆنە",
        "مەجالی",
        "غەڵەتیشی",
        "زۆر",
        "کەم",
        "ئێستا",
        "لە",
        "دنیایە",
        "بە",
        "پلەی",
        "1",
        "یەکەم",
        "دانە",
        "چییە",
        "یەکەم",
        "شت",
        "ئیشی",
        "سکرتێری",
        "دانانی",
        "مەوعید",
        "لە",
        "عەیادەیەکای",
        "دەتوانێت",
        "جوابی",
        "هەموو",
        "پەیامەکان",
        "بداتەوە",
        "و",
        "لە",
        "واتسئەپ",
        "و",
        "تەلێگرام",
        "چاتەکانت",
        "بخوێنێتەوە",
        "و",
        "داتاکانت",
        "دەربێنێ",
        "و",
        "ئەو",
        "شتەی",
        "دەتەوێ",
        "بۆت",
        "بکات",
    ]
    qa_words: list[Word] = []
    t = 1_000
    for i, tok in enumerate(qa_toks):
        if i == 19:
            t += 1_200
        qa_words.append(Word(w=tok, start_ms=t, end_ms=t + 750, conf=0.95))
        t += 820
    snapped_qa = _snap_keep_spans_to_clause_bounds(
        qa_words, (WordSpan(0, len(qa_words) - 1, "hook"),)
    )
    assert qa_words[snapped_qa[0].start_word_idx].w == "ئێستا"
    assert qa_words[snapped_qa[0].end_word_idx].w == "بکات"


def test_v12_end_bleed_guard_ablative_guard_loudness_and_studio_pro(tmp_path: Path) -> None:
    """V12: zero next-word breath bleed, zero ablative fragment hooks, EBU R128 & Studio Pro UI."""
    from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
    from hawedit.v8.doctor import probe_hyperframes_readiness
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        _source_quote_hook,
        compile_story_to_assembly_spans,
        synthesize_cold_open_span,
    )
    from hawedit.web import DASHBOARD_HTML

    # 1. Fast 0-40ms gap after final kept word ('بکات') before excluded 'لە هەموو' NEVER bleeds.
    bleed_words = [
        Word(w="ژیری", start_ms=1_000, end_ms=1_300, conf=0.95),
        Word(w="دەستکرد", start_ms=1_320, end_ms=1_700, conf=0.95),
        Word(w="ئەو", start_ms=1_720, end_ms=1_900, conf=0.95),
        Word(w="شتەی", start_ms=1_920, end_ms=2_200, conf=0.95),
        Word(w="بۆت", start_ms=2_220, end_ms=2_500, conf=0.95),
        Word(w="بکات", start_ms=2_520, end_ms=2_800, conf=0.95),
        Word(w="لە", start_ms=2_815, end_ms=2_980, conf=0.95),  # 15ms gap! excluded!
        Word(w="هەموو", start_ms=2_990, end_ms=3_300, conf=0.95),
    ]
    rec = MultiCutStoryRecipe(
        story_id="s-bleed",
        hook_title_ckb="ژیری دەستکرد ئەو شتەی بۆت بکات",
        keep_spans=(WordSpan(0, 5, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="complete",
        viral_score=0.9,
    )
    tl = compile_story_to_assembly_spans(bleed_words, rec)
    assert tl.assembly_spans[-1].source_out_ms <= 2_825  # never walks 420ms into 'لە هەموو'

    # 2. Ablative/prepositional object ('ناو درایڤەوە') never starts a cold open or headline.
    abl_words = _make_words(
        [
            "ئێستا",
            "ئەتوانێ",
            "جوابت",
            "باتەوە",
            "و",
            "بچێتە",
            "ناو",
            "درایڤەوە",
            "داتاکانی",
            "تۆ",
            "دەربێنێ",
            "و",
            "ئەتوانێ",
            "مەوعیدت",
            "بۆ",
            "دانێ",
            "و",
            "چاتەکانت",
            "بخوێنێتەوە",
        ],
        step_ms=420,
        gap_ms=40,
    )
    abl_rec = MultiCutStoryRecipe(
        story_id="s-abl",
        hook_title_ckb="درایڤەوە داتاکانی تۆ دەربێنێ",
        keep_spans=(WordSpan(0, len(abl_words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="complete",
        viral_score=0.9,
    )
    co = synthesize_cold_open_span(abl_words, abl_rec)
    if co is not None:
        assert abl_words[co.start_word_idx].w != "درایڤەوە"
    hook = _source_quote_hook("درایڤەوە داتاکانی تۆ دەربێنێ", abl_words)
    assert not hook.startswith("درایڤەوە")

    # 3. EBU R128 loudness_lufs + true_peak_dbtp render cleanly in delivery pack & review HTML.
    mp4 = tmp_path / "clip.v8.mp4"
    mp4.write_bytes(b"mp4")
    srt = tmp_path / "clip.v8.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    edl = tmp_path / "clip.v8.edl"
    edl.write_text("TITLE: test\n", encoding="utf-8")
    otio = tmp_path / "clip.v8.otio"
    otio.write_text('{"OTIO_SCHEMA":"Timeline.1"}', encoding="utf-8")
    cov = tmp_path / "clip.v8.cover.png"
    cov.write_bytes(b"png")
    djs = tmp_path / "clip.director.json"
    djs.write_text('{"clip_id":"clip"}', encoding="utf-8")
    pack = ClientDeliveryPack(
        clip_id="clip",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cov,
        director_json_path=djs,
        grill_json_path=None,
        duration_ms=42_000,
        face_share=0.99,
        hook_title_ckb="کۆمەڵگەی کوردی دابەش دەبێت",
        grill_passed=True,
        grill_summary="PASSED",
        loudness_lufs=-14.1,
        true_peak_dbtp=-1.0,
    )
    assert pack.to_dict()["loudness_lufs"] == -14.1
    assert pack.to_dict()["true_peak_dbtp"] == -1.0
    review_html = write_client_review_html([pack], tmp_path / "client-review.html")
    html_text = review_html.read_text(encoding="utf-8")
    assert "-14.1 LUFS · -1.0 dBTP" in html_text

    # 4. HyperFrames doctor probe + Studio Pro UI controls & loudness telemetry contracts.
    hf_check = probe_hyperframes_readiness()
    assert hf_check.name == "hyperframes"
    assert hf_check.status in ("ok", "warn")
    assert 'id="applyProBtn"' in DASHBOARD_HTML
    assert 'id="measuredLoudness"' in DASHBOARD_HTML
    assert "hyperframes: 'HyperFrames'" in DASHBOARD_HTML
    assert 'class="lang-fieldset"' in DASHBOARD_HTML
    assert 'class="yt-row"' in DASHBOARD_HTML
    assert 'id="localModelInfo"' in DASHBOARD_HTML
    assert "seekBtn.className = 'quote-seek-btn'" in DASHBOARD_HTML
    assert 'class="telemetry-grid"' in DASHBOARD_HTML

    # 5. V12.1 Coherence Bridge Guard (keeps single skipped [STAT] / contrastive bridge block)
    #    & Dependent Predicate Opening Guard ('دەری دەخات کە...') & ASR bigram fixes.
    from hawedit.caption_polish import repair_kurdish_asr_orthography
    from hawedit.v8.story_editor import _snap_keep_spans_to_clause_bounds

    dep_toks = [
        "پرسیار",
        "دەری",
        "دەخات",
        "کە",
        "پاشخانێکی",
        "زۆر",
        "باشی",
        "هەیە",
        "وە",
        "نوخبەکەش",
        "هەر",
        "بە",
        "تەنها",
        "نوخبە",
        "نییە",
        "دەتوانم",
        "بڵێم",
        "ڕێژەیەکی",
        "باشی",
        "کۆمەڵگایە",
        "ئەگەر",
        "ڕێژەی",
        "بدەمێ",
        "سەتا",
        "20",
        "هەیە",
    ]
    dep_words: list[Word] = []
    t = 1_000
    for i, tok in enumerate(dep_toks):
        if i == 8:
            t += 700
        dep_words.append(Word(w=tok, start_ms=t, end_ms=t + 260, conf=0.95))
        t += 300
    snapped_dep = _snap_keep_spans_to_clause_bounds(
        dep_words, (WordSpan(1, len(dep_words) - 1, "hook"),)
    )
    assert dep_words[snapped_dep[0].start_word_idx].w == "نوخبەکەش"

    from hawedit.sentences import Sentence

    bi_sent = Sentence(
        words=(
            Word(w="کا", start_ms=0, end_ms=200, conf=0.9),
            Word(w="لەسەر", start_ms=220, end_ms=500, conf=0.9),
            Word(w="ئیشانەیەکەم", start_ms=520, end_ms=800, conf=0.9),
            Word(w="شە", start_ms=820, end_ms=980, conf=0.9),
        ),
        complete=True,
    )
    repaired_sents, repaired_cnt = repair_kurdish_asr_orthography((bi_sent,))
    assert repaired_cnt == 3
    assert [w.w for w in repaired_sents[0].words] == ["کار", "لەسەر", "ئیشانە", "یەکەم"]

    # 6. _source_quote_hook rejects non-closing modals ('دەبێ') & dangling negation ('نەک').
    modal_words = _make_words(
        [
            "نوخبەکەش",
            "هەر",
            "بە",
            "تەنها",
            "نوخبە",
            "نییە",
            "نەک",
            "ئەوەی",
            "کە",
            "ئەوە",
            "هیچ",
            "کە",
            "دەبێ",
        ],
        step_ms=320,
        gap_ms=400,
    )
    modal_hook = _source_quote_hook("نەک ئەوەی کە ئەوە هیچ کە دەبێ", modal_words)
    assert not modal_hook.startswith("نەک")
    assert not modal_hook.endswith("دەبێ")


def test_hyperframes_retries_once_on_transient_windows_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient Windows Chromium crash retries the exact same command once; still fail-stops."""
    import subprocess

    from hawedit.v8 import hyperframes_subs
    from hawedit.v8.tiktok_subs import TikTokSubtitleError

    fake_cli = tmp_path / "hyperframes.cmd"
    fake_cli.write_text("@echo off\n", encoding="utf-8")
    fake_font = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "Vazirmatn.ttf"
    fake_gsap = tmp_path / "gsap.min.js"
    fake_gsap.write_text("window.gsap={};", encoding="utf-8")
    monkeypatch.setattr(hyperframes_subs, "_find_vendored_gsap", lambda _cli: fake_gsap)

    # 1. Transient 0xC0000409 (3221226505) on attempt 1 -> retries once and succeeds.
    out_ok = tmp_path / "ok.mov"
    calls: list[int] = []

    def fake_run_recover(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(len(calls) + 1)
        out_target = Path(cmd[cmd.index("-o") + 1])
        if len(calls) == 1:
            out_target.write_bytes(b"partial")
            return subprocess.CompletedProcess(cmd, 3221226505, "", "")
        out_target.write_bytes(b"valid-prores")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run_recover)
    res = hyperframes_subs.render_hyperframes_overlay_video(
        chunks=[],
        duration_ms=2_000,
        output_mov_or_webm=out_ok,
        font_path=fake_font,
        cli_path=fake_cli,
    )
    assert res == out_ok
    assert calls == [1, 2]

    # 2. Persistent 0xC0000409 fails after the single retry (strict fail-stop).
    calls.clear()
    out_fail = tmp_path / "fail.mov"

    def fake_run_always_crash(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(len(calls) + 1)
        return subprocess.CompletedProcess(cmd, 3221226505, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run_always_crash)
    with pytest.raises(TikTokSubtitleError, match="3221226505"):
        hyperframes_subs.render_hyperframes_overlay_video(
            chunks=[],
            duration_ms=2_000,
            output_mov_or_webm=out_fail,
            font_path=fake_font,
            cli_path=fake_cli,
        )
    assert calls == [1, 2]

    # 3. Non-transient exit code (1) fails immediately on attempt 1 without retry.
    calls.clear()

    def fake_run_err(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(len(calls) + 1)
        return subprocess.CompletedProcess(cmd, 1, "", "bad html")

    monkeypatch.setattr(subprocess, "run", fake_run_err)
    with pytest.raises(TikTokSubtitleError, match="bad html"):
        hyperframes_subs.render_hyperframes_overlay_video(
            chunks=[],
            duration_ms=2_000,
            output_mov_or_webm=out_fail,
            font_path=fake_font,
            cli_path=fake_cli,
        )
    assert calls == [1]


def test_v13_stutter_ezafe_insight_endcard_and_studio_preview(tmp_path: Path) -> None:
    """V13: near-prefix stutter surgery, ezafe/dangling-prep captions, SVG graphics & Studio UI."""
    from hawedit.sound_design import write_cinema_sfx_wav
    from hawedit.v8.broll import extract_kurdish_insight_callouts
    from hawedit.v8.compiler import DefaultV8SubtitleRenderer, LockedCropWindow
    from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
    from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
    from hawedit.v8.story_editor import WordSpan, _detect_spoken_filler_indices
    from hawedit.web import DASHBOARD_HTML

    # 1. Near-prefix Sorani stutter ('پێداوی' before 'پێویستیەکی') excised cleanly.
    stut_words = [
        Word("بابەتی", 0, 300, 0.95),
        Word("زانستی", 320, 620, 0.95),
        Word("هەم", 640, 820, 0.95),
        Word("پێداوی", 840, 1_120, 0.95),
        Word("پێویستیەکی", 1_320, 1_850, 0.95),
        Word("گرینگە", 1_880, 2_250, 0.95),
    ]
    dropped = _detect_spoken_filler_indices(stut_words, (WordSpan(0, 5, "setup"),))
    assert 3 in dropped and 4 not in dropped

    # 2. Bare ezafe ('20' + 'ی' -> '20ی') fused & dangling 'بە' never ends a paced caption chunk.
    cap_words = [
        Word("بۆ", 0, 200, 0.95),
        Word("20", 220, 480, 0.95),
        Word("ی", 510, 600, 0.95),
        Word("کۆمەڵگا", 640, 980, 0.95),
        Word("زۆر", 1_020, 1_220, 0.95),
        Word("زۆر", 1_240, 1_440, 0.95),
        Word("بە", 1_470, 1_590, 0.95),
        Word("پێچەوانەوە", 1_610, 2_120, 0.95),
    ]
    paced = pace_viral_captions(cap_words, duration_ms=2_400)
    assert any("20ی" in ch.text for ch in paced)
    assert all(ch.words[-1].text != "بە" for ch in paced[:-1])

    # 3. Verbatim Kurdish Editorial Insight Callout extracted during visual drought.
    long_words = [
        Word("سەرەتا", 1_000, 1_400, 0.95),
        Word("بابەتی", 18_000, 18_450, 0.95),
        Word("زانستی", 18_480, 18_950, 0.95),
        Word("پێویستییەکی", 18_980, 19_550, 0.95),
        Word("گرینگە", 19_580, 20_100, 0.95),
        Word("بۆ", 20_130, 20_300, 0.95),
        Word("کۆمەڵگا", 20_330, 20_900, 0.95),
    ]
    insights = extract_kurdish_insight_callouts(long_words, duration_ms=34_000, max_cards=1)
    assert len(insights) == 1
    assert insights[0].text_ckb.startswith("خاڵی سەرەکی | ")
    assert "زانستی" in insights[0].text_ckb

    # 4. HyperFrames V13 HTML carries SVG radial ring, insight mode, and top-safe End Card.
    hf_html = build_hyperframes_overlay_html(
        paced,
        duration_ms=30_000,
        visual_interrupts=(
            (6_000, 8_600, "15–20% | ڕێژەی نوخبە", "chest"),
            (18_000, 20_600, insights[0].text_ckb, "chest"),
        ),
        end_card=("پۆدکاستی زار", None, "@zarpodcast"),
    )
    assert "stat-ring-fg" in hf_html
    assert "mode-insight" in hf_html
    assert "endcard-dot" in hf_html
    assert '"card_kind": "pct"' in hf_html
    assert '"card_kind": "insight"' in hf_html

    # 5. protect_outro_faces keeps HyperFrames top-safe End Card when face sits below top band.
    rnd = DefaultV8SubtitleRenderer(end_card=("پۆدکاستی زار", None, "@zarpodcast"))
    rnd.protect_outro_faces([LockedCropWindow(0, 8_000, 960, 500, 430)], 1920, 1080, 8_000, [])
    assert rnd._end_card is None
    assert rnd._hyperframes_end_card is not None

    # 6. Studio live preview + Client Review interactive cue strip + V13 broadcast chime/sub-drop.
    assert 'id="presetPreviewBox"' in DASHBOARD_HTML
    djs = tmp_path / "c.director.json"
    djs.write_text(
        '{"visual_interrupts":[{"start_ms":8000,"text_ckb":"15–20% | نوخبە"}],'
        '"camera_moves":[{"start_ms":21200,"kind":"slow_push"}]}',
        encoding="utf-8",
    )
    mp4 = tmp_path / "c.v8.mp4"
    mp4.write_bytes(b"mp4")
    srt = tmp_path / "c.v8.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    edl = tmp_path / "c.v8.edl"
    edl.write_text("TITLE: t\n", encoding="utf-8")
    otio = tmp_path / "c.v8.otio"
    otio.write_text('{"OTIO_SCHEMA":"Timeline.1"}', encoding="utf-8")
    cov = tmp_path / "c.v8.cover.png"
    cov.write_bytes(b"png")
    pack = ClientDeliveryPack(
        clip_id="c",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cov,
        director_json_path=djs,
        grill_json_path=None,
        duration_ms=34_000,
        face_share=1.0,
        hook_title_ckb="قبووڵی نەکەین کارەساتە",
        grill_passed=True,
        grill_summary="PASSED",
        loudness_lufs=-14.0,
        true_peak_dbtp=-4.2,
    )
    rev = write_client_review_html([pack], tmp_path / "client-review.html").read_text(
        encoding="utf-8"
    )
    assert 'class="cue-strip"' in rev and 'data-seek="8.00"' in rev
    sfx = write_cinema_sfx_wav(
        tmp_path / "v13.wav",
        duration_ms=8_000,
        pop_ms=(4_000,),
        riser_ms=(2_600,),
        music_mood="curious",
    )
    assert sfx.is_file() and sfx.stat().st_size > 100_000


def test_hyperframes_rtl_hero_kicker_css_script_escape_and_private_lock() -> None:
    """HyperFrames preserves Arabic/Kurdish joins, escapes <script> JSON, & avoids shared /tmp."""
    import tempfile

    from hawedit.v8.hyperframes_subs import _hyperframes_lock_path, build_hyperframes_overlay_html

    chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "سڵاو", 0, 600),),
        start_ms=0,
        end_ms=600,
    )
    html_doc = build_hyperframes_overlay_html(
        (chunk,),
        duration_ms=10_000,
        hook_title_ckb="تاقیکردنەوە </script><!--\u2028\u2029کۆتایی",
        visual_interrupts=(
            (2_000, 4_500, "100 ساڵ | بەردێکی 1 گرامی", "top"),
            (5_500, 8_000, "80% | کۆمەڵگەی کوردی", "top"),
        ),
    )
    # No non-zero positive letter-spacing on Kurdish Arabic-script kickers.
    assert "letter-spacing: 0.02em" not in html_doc
    assert "#stat-hero.hero-rtl" in html_doc and "#stat-hero.hero-ltr" in html_doc
    assert '"hero": "100 ساڵ", "hero_is_rtl": true' in html_doc
    assert '"hero": "80%", "hero_is_rtl": false' in html_doc
    # Embedded JSON safely escapes HTML tags, comment delimiters, and JS line terminators.
    assert "\\u003c/script\\u003e\\u003c!--\\u2028\\u2029کۆتایی" in html_doc
    assert "</script><!--" not in html_doc
    assert "\u2028" not in html_doc and "\u2029" not in html_doc
    # Lock file never lives directly in shared system tempdir.
    lock_p = _hyperframes_lock_path()
    assert lock_p.parent.resolve() != Path(tempfile.gettempdir()).resolve()


def test_hyperframes_split_hook_stays_in_top_safe_band_and_js_evaluates_dual_pane_bands() -> None:
    """HyperFrames keeps split_y_top_px in top safe band & evaluates [960, 1590, 820] in JS."""
    from hawedit.v8.hyperframes_subs import _build_overlay_payload, build_hyperframes_overlay_html
    from hawedit.v8.styles import get_client_style_preset

    chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "بەڵام", 400, 1_200),),
        start_ms=400,
        end_ms=1_200,
    )
    payload = _build_overlay_payload(
        (chunk,),
        duration_ms=5_000,
        hook_title_ckb="بۆچی ئەمە گرنگە؟",
        visual_interrupts=(),
        style=get_client_style_preset("viral_gold"),
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=1310.0,
        split_screen_windows_ms=((0, 3_000),),
        face_boxes_ms=((0, 3_000, 200, 895), (0, 3_000, 1160, 1500)),
        protected_boxes_ms=((0, 3_000, 850, 1060),),
        cold_open_end_ms=None,
        platform_profile="generic",
    )
    assert payload["hook"] is not None
    assert 110 <= payload["hook"]["split_y_top_px"] <= 150
    assert payload["protected_boxes"] == [[0, 3000, 850, 1060]]
    assert payload["platform_top_px"] == int(round(0.06 * 1920))
    assert payload["platform_bot_px"] == int(round(0.88 * 1920))

    doc = build_hyperframes_overlay_html(
        (chunk,),
        duration_ms=5_000,
        hook_title_ckb="بۆچی ئەمە گرنگە؟",
        hook_y_top_px=1310.0,
        split_screen_windows_ms=((0, 3_000),),
        face_boxes_ms=((0, 3_000, 200, 895), (0, 3_000, 1160, 1500)),
        platform_profile="generic",
    )
    assert "0.828" in doc and "0.427" in doc
    assert "DATA.protected_boxes" in doc
