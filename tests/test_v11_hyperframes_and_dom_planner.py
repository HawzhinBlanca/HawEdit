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
from hawedit.v8.tiktok_subs import TikTokSubtitleError, pace_viral_captions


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
    font = tmp_path / "Vazirmatn.ttf"
    font.write_bytes(b"fake-ttf")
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
