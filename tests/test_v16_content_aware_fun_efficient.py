"""HawEdit V16 'Content-Aware, Efficient, Smart, Reliable & Fun' regression suite.

Covers:
1. Editorial polish (`editorial_polish.py`): topically-grounded `hook_synthesized`,
   rejecting off-topic hallucinations and garbled ASR copies, plus validated `checklist`
   (`LIST:...`) and `vs` (`VS:...`) visual motion-card synthesis.
2. HyperFrames motion-graphics engine (`hyperframes_subs.py`): animated checklist and
   VS comparison card parsing & rendering, semantic vector icon detection (`_detect_content_icon`),
   face-safe Y placement for tall checklist/VS cards, and auto-scaled Chromium workers
   (`_optimal_hyperframes_workers` + `HAWEDIT_HYPERFRAMES_WORKERS`).
3. Interactive agency review gallery (`delivery_pack.py`): 1-click Copy Post button,
   clean `LIST:` / `VS:` cue labels, and keyboard shortcuts (`Space` / `J` / `L`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from hawedit.transcripts import Word
from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
from hawedit.v8.editorial_polish import polish_clip_editorial_ckb
from hawedit.v8.hyperframes_subs import (
    HYPERFRAMES_WORKERS_ENV,
    _detect_content_icon,
    _optimal_hyperframes_workers,
    _parse_stat_card,
    build_hyperframes_overlay_html,
)
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import ViralCaptionChunk, ViralCaptionWord


def _words(tokens: list[str], *, step_ms: int = 380, gap_ms: int = 60) -> list[Word]:
    out: list[Word] = []
    cur = 0
    for tok in tokens:
        out.append(Word(w=tok, start_ms=cur, end_ms=cur + step_ms, conf=0.98))
        cur += step_ms + gap_ms
    return out


def test_editorial_polish_synthesizes_grounded_hook_checklist_and_vs_cards() -> None:
    wlist = _words(
        [
            "ژیری",
            "دەستکرد",
            "ئێستا",
            "ئەتوانێ",
            "لە",
            "ساڵۆنێکای",
            "گەورە",
            "وەڵامت",
            "بداتەوە",
            "و",
            "مەوعیدت",
            "بۆ",
            "دابنێت",
            "و",
            "داتای",
            "گووگەڵ",
            "درایڤ",
            "دەربهێنێت",
            "لە",
            "کاتێکدا",
            "مرۆڤ",
            "تەنها",
            "بیست",
            "لەسەد",
            "دەتوانێت",
            "بەرامبەر",
            "هەشتا",
            "لەسەد",
            "ئۆتۆماتیکی",
            "کار",
            "بکات",
        ],
        step_ms=520,
        gap_ms=80,
    )

    def _tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        payload = {
            "hook_title_ckb": "سێ توانای سەرسوڕهێنەری ژیری دەستکرد",
            "word_repairs": [
                {
                    "word_index": 5,
                    "original": "ساڵۆنێکای",
                    "repaired": "ساڵۆنێکدا",
                    "reason": "asr_locative",
                }
            ],
            "insight_cards": [
                {
                    "anchor_word_idx": 11,
                    "card_type": "checklist",
                    "kicker_ckb": "تواناکانی AI",
                    "headline_ckb": "سێ کاری سەرەکی",
                    "stat_hero": "",
                    "bullets_ckb": [
                        "وەڵامدانەوەی خێرا",
                        "دانانی مەوعید",
                        "دەرهێنانی داتای درایڤ",
                    ],
                },
                {
                    "anchor_word_idx": 27,
                    "card_type": "vs",
                    "kicker_ckb": "بەراورد",
                    "headline_ckb": "جیاوازی کارایی",
                    "stat_hero": "",
                    "bullets_ckb": ["٢٠٪ کاری دەستی", "٨٠٪ ئۆتۆماتیکی"],
                },
            ],
            "visual_cues": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res = polish_clip_editorial_ckb(
        wlist,
        duration_ms=26_000,
        backend="local-omni",
        model_id="qwen3.8-27b-obliterated",
        base_url="http://127.0.0.1:1234/v1",
        transport=_tx,
    )
    assert res.hook_synthesized is True
    assert res.hook_title_ckb == "سێ توانای سەرسوڕهێنەری ژیری دەستکرد"
    assert len(res.insight_interrupts) == 2
    assert res.insight_interrupts[0].text_ckb.startswith("LIST:تواناکانی AI |")
    assert ";;" in res.insight_interrupts[0].text_ckb
    assert res.insight_interrupts[1].text_ckb == "VS:بەراورد | ٢٠٪ کاری دەستی ;; ٨٠٪ ئۆتۆماتیکی"


def test_editorial_polish_rejects_ungrounded_hook_and_garbled_card() -> None:
    wlist = _words(["سڵاو", "ئەمڕۆ", "باس", "لە", "خواردن", "دەکەین", "لە", "شناوەکەن", "ماڵەوە"])

    def _tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        payload = {
            # Completely off-topic hallucination (no shared stem with transcript) -> rejected!
            "hook_title_ckb": "ئابووری بازاڕی زێڕی جیهانی",
            "word_repairs": [
                {
                    "word_index": 7,
                    "original": "شناوەکەن",
                    "repaired": "ئاشپەزخانە",
                    "reason": "asr_fix",
                }
            ],
            "insight_cards": [
                {
                    "anchor_word_idx": 5,
                    "card_type": "insight",
                    "kicker_ckb": "خاڵی سەرەکی",
                    # Copies the garbled original ASR word -> rejected!
                    "headline_ckb": "شناوەکەن زۆر گرنگە",
                    "stat_hero": "",
                    "bullets_ckb": [],
                },
                {
                    "anchor_word_idx": 6,
                    "card_type": "insight",
                    "kicker_ckb": "ئاماری گرنگ",
                    # Conversational filler 'بڵێین' -> rejected!
                    "headline_ckb": "دنیای با بڵێین",
                    "stat_hero": "",
                    "bullets_ckb": [],
                },
            ],
            "visual_cues": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res = polish_clip_editorial_ckb(
        wlist,
        duration_ms=14_000,
        backend="local-omni",
        current_hook_ckb="باس لە خواردن دەکەین",
        model_id="test",
        base_url="http://127.0.0.1:1234/v1",
        transport=_tx,
    )
    assert res.hook_synthesized is False
    assert res.hook_title_ckb == "باس لە خواردن دەکەین"
    assert res.insight_interrupts == ()


def test_hyperframes_checklist_vs_icons_and_worker_scaling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _detect_content_icon("کێشەیە بەڕاستی") == "alert"
    assert _detect_content_icon("ژیری دەستکرد چییە؟") == "question"
    assert _detect_content_icon("ژیری دەستکرد و گووگەڵ درایڤ") == "brain"
    assert _detect_content_icon("80% دیکەی کۆمەڵگا") == "chart"
    assert _detect_content_icon("نهێنی نوخبەی کۆمەڵگا") == "flame"

    chk = _parse_stat_card("LIST:تواناکان | وەڵامدانەوە ;; دانانی مەوعید ;; داتای درایڤ")
    assert chk["card_kind"] == "checklist"
    assert chk["items"] == ["وەڵامدانەوە", "دانانی مەوعید", "داتای درایڤ"]

    vs = _parse_stat_card("VS:بەراورد | ٢٠٪ نوخبە ;; ٨٠٪ کۆمەڵگا")
    assert vs["card_kind"] == "vs"
    assert vs["items"] == ["٢٠٪ نوخبە", "٨٠٪ کۆمەڵگا"]

    chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "ژیری", 200, 700, True),),
        start_ms=200,
        end_ms=700,
        has_power_word=True,
    )
    html = build_hyperframes_overlay_html(
        (chunk,),
        duration_ms=14_000,
        hook_title_ckb="تواناکانی ژیری دەستکرد",
        visual_interrupts=(
            (4000, 7400, "LIST:تواناکان | وەڵامدانەوە ;; دانانی مەوعید", "chest"),
            (8500, 11800, "VS:بەراورد | ٢٠٪ نوخبە ;; ٨٠٪ کۆمەڵگا", "chest"),
        ),
        style_preset=get_client_style_preset("viral_gold"),
        face_boxes_ms=((0, 14_000, 120, 820),),
    )
    assert '"card_kind": "checklist"' in html
    assert '"card_kind": "vs"' in html
    assert '"icon_kind": "brain"' in html
    assert "mode-checklist" in html
    assert "mode-vs" in html
    assert "ICON_SVGS" in html

    monkeypatch.setenv(HYPERFRAMES_WORKERS_ENV, "8")
    assert _optimal_hyperframes_workers() == 8
    monkeypatch.setenv(HYPERFRAMES_WORKERS_ENV, "99")
    assert _optimal_hyperframes_workers() == 16
    monkeypatch.delenv(HYPERFRAMES_WORKERS_ENV, raising=False)
    assert 4 <= _optimal_hyperframes_workers() <= 12


def test_client_review_html_formats_list_vs_cues_copy_post_and_hotkeys(tmp_path: Path) -> None:
    mp4 = tmp_path / "r01.v8.mp4"
    mp4.write_bytes(b"mp4")
    srt = tmp_path / "r01.v8.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    edl = tmp_path / "r01.v8.edl"
    edl.write_text("TITLE: r01\n", encoding="utf-8")
    otio = tmp_path / "r01.v8.otio"
    otio.write_text("{}", encoding="utf-8")
    cover = tmp_path / "r01.v8.cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n")
    director = tmp_path / "r01.director.json"
    director.write_text(
        json.dumps(
            {
                "clip_id": "r01",
                "visual_interrupts": [
                    {
                        "start_ms": 5000,
                        "end_ms": 8200,
                        "text_ckb": "LIST:تواناکان | وەڵامدانەوە ;; دانانی مەوعید",
                        "position": "chest",
                    },
                    {
                        "start_ms": 10000,
                        "end_ms": 13000,
                        "text_ckb": "VS:بەراورد | ٢٠٪ نوخبە ;; ٨٠٪ کۆمەڵگا",
                        "position": "chest",
                    },
                ],
                "camera_moves": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pack = ClientDeliveryPack(
        clip_id="r01",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cover,
        director_json_path=director,
        grill_json_path=None,
        duration_ms=34_000,
        face_share=1.0,
        hook_title_ckb="تواناکانی ژیری دەستکرد",
        grill_passed=True,
        grill_summary="PASSED",
    )
    out_html = write_client_review_html((pack,), tmp_path / "client-review.html")
    text = out_html.read_text(encoding="utf-8")
    assert "copy-post-btn" in text
    assert "✓ تواناکان" in text
    assert "VS · بەراورد" in text
    assert 'ev.code === "Space"' in text
    assert 'ev.key === "j"' in text
