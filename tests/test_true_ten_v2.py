"""EARS acceptance tests for HawEdit True 10/10 Lean Content-Aware Engine (ADR D-425)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import os
import re
import subprocess
import threading
import time
import wave
import zipfile
from collections.abc import Mapping, Sequence
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

import hawedit.web as web
from hawedit.assembly import AssemblySpan
from hawedit.audio_craft import assemble_seamless_dialogue_wav
from hawedit.boundary import Boundary
from hawedit.caption_polish import repair_kurdish_asr_orthography
from hawedit.captions import find_ffmpeg
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance
from hawedit.judge import KURDISH_EDITORIAL_JUDGE
from hawedit.render import Encoder, ProvenanceViolation, render_clip
from hawedit.sentences import Sentence
from hawedit.sound_design import resolve_mood_music_stem, write_cinema_sfx_wav
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8._card_wire import format_card_cue_label, format_card_for_post, parse_card_wire
from hawedit.v8.broll import (
    _cache_key,
    extract_studio_visual_mood,
    generate_bespoke_broll_image,
    resolve_visual_cues_to_broll,
)
from hawedit.v8.cactus_mirage import (
    MirageStripEntry,
    scan_episode_strip_with_mirage,
)
from hawedit.v8.compiler import (
    DefaultV8ClipRenderer,
    ExportMasterResult,
    LockedCropWindow,
    RemuxSubsResult,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    compile_v8_clip,
    export_v8_clip_master,
)
from hawedit.v8.editorial_polish import (
    EditorialPolishResult,
    audit_sorani_coherence_ckb,
    repair_kurdish_spoken_numbers_and_compounds,
)
from hawedit.v8.episode import V8EpisodeConfig
from hawedit.v8.hyperframes_subs import _parse_stat_card, build_hyperframes_overlay_html
from hawedit.v8.schema import (
    CaptionBeat,
    DirectorScript,
    WordRepair,
)
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    _format_indexed_episode_transcript,
    _is_clean_clause_end,
    plan_episode_multicut_stories,
    trim_recipe_to_max_duration,
)
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import (
    _draw_visual_interrupt,
    _frame_state_key,
    _parse_visual_interrupt_card,
    _SkiaHarfBuzzShaper,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FONTS_DIR = _REPO_ROOT / "assets" / "fonts"
_VAZIRMATN_TTF = _FONTS_DIR / "Vazirmatn.ttf"


def _make_words(
    tokens: Sequence[str],
    *,
    step_ms: int = 340,
    gap_ms: int = 60,
    start_ms: int = 0,
    confs: Sequence[float] | None = None,
) -> tuple[Word, ...]:
    out: list[Word] = []
    t = start_ms
    for idx, tok in enumerate(tokens):
        c = float(confs[idx]) if confs is not None else 0.96
        out.append(Word(w=tok, start_ms=t, end_ms=t + step_ms, conf=c))
        t += step_ms + gap_ms
    return tuple(out)


def _write_provenance(asset_path: Path, *, license_name: str = "CC0-1.0") -> Path:
    digest = hashlib.sha256(asset_path.read_bytes()).hexdigest()
    prov = asset_path.with_name(f"{asset_path.name}.provenance.json")
    prov.write_text(
        json.dumps(
            {
                "sha256": digest,
                "license": license_name,
                "source": "unit-test-fixture",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return prov


def _write_test_wav(path: Path, samples: NDArray[np.float64], sample_rate: int = 48_000) -> Path:
    clipped = np.clip(samples, -0.99, 0.99)
    pcm16 = (clipped * 32767.0).astype("<i2")
    channels = 1 if pcm16.ndim == 1 else int(pcm16.shape[1])
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return path


def _make_synthetic_av_mp4(path: Path, duration_s: float = 4.0) -> Path:
    ffmpeg = find_ffmpeg()
    assert ffmpeg is not None
    cmd = [
        str(ffmpeg),
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#182436:s=640x360:r=25:d={duration_s:.2f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=220:sample_rate=48000:duration={duration_s:.2f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    assert res.returncode == 0, res.stderr[-400:]
    return path


def _http_req(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers: dict[str, str] = {"Host": f"127.0.0.1:{port}"}
    if extra_headers:
        headers.update(extra_headers)
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=raw_body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    parsed = json.loads(data.decode("utf-8")) if data.startswith(b"{") else {}
    return resp.status, parsed, data


# ---------------------------------------------------------------------------
# EARS 1: Zero-Seam Room-Tone Audio Splice
# ---------------------------------------------------------------------------


def test_seamless_dialogue_wav_exact_sample_length_and_no_silence_suckout(tmp_path: Path) -> None:
    """D-425 EARS 1: 0-drift splice with room-tone fill and zero fade-to-zero dip."""
    sr = 48_000
    t = np.arange(sr * 4, dtype=np.float64) / sr
    rng = np.random.default_rng(7)
    noise = rng.normal(0.0, 0.008, size=t.shape)
    tone = 0.25 * np.sin(2.0 * np.pi * 240.0 * t)
    # Include a quiet 0.5 s room-tone valley at [1.5 s, 2.0 s] for genuine room-tone extraction.
    env = np.ones_like(t)
    env[int(1.5 * sr) : int(2.0 * sr)] = 0.0
    mono = tone * env + noise
    stereo = np.stack([mono, mono], axis=1)
    src_wav = _write_test_wav(tmp_path / "src_dialogue.wav", stereo, sample_rate=sr)

    s1 = Sentence(words=(Word(w="سڵاو", start_ms=200, end_ms=1_400, conf=1.0),), complete=True)
    s2 = Sentence(words=(Word(w="تەواو", start_ms=2_200, end_ms=3_600, conf=1.0),), complete=True)
    spans = (
        AssemblySpan(0, 200, 1_400, 1_200, (s1,)),
        AssemblySpan(1, 2_200, 3_600, 1_400, (s2,)),
    )
    out_wav = tmp_path / "seamless.wav"
    result = assemble_seamless_dialogue_wav(
        src_wav, spans, out_wav, sample_rate=sr, channels=2, handle_ms=24.0, room_tone_mix=0.35
    )
    assert result == out_wav and out_wav.is_file()

    with wave.open(str(out_wav), "rb") as wf:
        assert wf.getframerate() == sr
        assert wf.getnchannels() == 2
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    expected_frames = int(round((1_200 + 1_400) * sr / 1000.0))
    assert n_frames == expected_frames

    pcm = np.frombuffer(raw, dtype="<i2").reshape(-1, 2).astype(np.float64) / 32768.0
    # Inspect the exact seam center at 1,200 ms (±6 ms): must NOT collapse to near-zero silence.
    seam_idx = int(round(1.2 * sr))
    seam_win = pcm[seam_idx - 288 : seam_idx + 288, 0]
    seam_rms = float(np.sqrt(np.mean(seam_win**2)))
    assert seam_rms > 0.05, f"Seam collapsed to silence suck-out (rms={seam_rms:.5f})"
    assert float(np.max(np.abs(pcm))) <= 0.90


# ---------------------------------------------------------------------------
# EARS 2: Provenance-Verified CC0 Mood Stems & B-Roll-Synced SFX
# ---------------------------------------------------------------------------


def test_resolve_mood_music_stem_enforces_provenance_and_cc0_fail_stop(tmp_path: Path) -> None:
    """D-425 EARS 2a: stem dir checks SHA-256 provenance and rejects NC/GPL licences."""
    stem_dir = tmp_path / "stems"
    stem_dir.mkdir()
    assert resolve_mood_music_stem(None, "curious") is None
    assert resolve_mood_music_stem(stem_dir, "none") is None
    assert resolve_mood_music_stem(stem_dir, "curious") is None

    # 1. Missing provenance sidecar -> ProvenanceViolation (strict fail-stop).
    curious_wav = _write_test_wav(stem_dir / "curious.wav", np.zeros((4_800, 2), dtype=np.float64))
    with pytest.raises(ProvenanceViolation):
        resolve_mood_music_stem(stem_dir, "curious")

    # 2. NonCommercial, empty, or proprietary licence -> ValueError hard reject (D-002).
    _write_provenance(curious_wav, license_name="CC-BY-NC-4.0")
    with pytest.raises(ValueError, match="non-commercial"):
        resolve_mood_music_stem(stem_dir, "curious")
    _write_provenance(curious_wav, license_name="")
    with pytest.raises(ValueError, match="missing/empty"):
        resolve_mood_music_stem(stem_dir, "curious")
    _write_provenance(curious_wav, license_name="All Rights Reserved")
    with pytest.raises(ValueError, match="non-commercial|restricted"):
        resolve_mood_music_stem(stem_dir, "curious")

    # 3. Valid CC0-1.0 provenance -> resolved cleanly.
    _write_provenance(curious_wav, license_name="CC0-1.0")
    assert resolve_mood_music_stem(stem_dir, "curious") == curious_wav


def test_broll_synced_whoosh_events_placed_on_broll_not_dialogue_seams(tmp_path: Path) -> None:
    """D-425 EARS 2b: B-roll entries get organic air-whooshes while dialogue seams stay clean."""
    sfx_wav = tmp_path / "broll_sfx.wav"
    write_cinema_sfx_wav(
        sfx_wav,
        duration_ms=4_000,
        transition_ms=(),
        broll_events_ms=(2_000,),
        include_hook_thump=False,
        music_mood="none",
    )
    with wave.open(str(sfx_wav), "rb") as wf:
        sr = wf.getframerate()
        pcm = (
            np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
            .reshape(-1, wf.getnchannels())
            .astype(np.float64)
            / 32768.0
        )

    # Energy must appear around B-roll entry at 2,000 ms, while 1,000 ms (unmarked seam) is silent.
    seam_window = pcm[int(0.95 * sr) : int(1.05 * sr), 0]
    broll_window = pcm[int(1.88 * sr) : int(2.12 * sr), 0]
    assert float(np.sqrt(np.mean(seam_window**2))) < 1e-6
    assert float(np.sqrt(np.mean(broll_window**2))) > 0.002


# ---------------------------------------------------------------------------
# EARS 3: Zero-VRAM Cached Mirage Episode Strip & Pulse Map
# ---------------------------------------------------------------------------


def test_mirage_episode_strip_resizes_caches_atomically_and_enforces_zero_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 3a: Mirage strip caps <= 480 px, uses objects+events only, caches atomically."""
    vid = tmp_path / "ep_hd.mp4"
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(vid), fourcc, 10.0, (1280, 720))
    assert writer.isOpened()
    for i in range(40):
        frame = np.full((720, 1280, 3), 40 + (i % 20) * 5, dtype=np.uint8)
        writer.write(frame)
    writer.release()

    seen_widths: list[int] = []
    seen_settings: list[dict[str, Any]] = []
    seen_telemetry_env: list[str | None] = []

    class _StripRunner:
        def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
            seen_widths.append(int(image.shape[1]))
            seen_settings.append(dict(settings))
            seen_telemetry_env.append(os.environ.get("CACTUS_TELEMETRY"))
            return {
                "objects": [{"label": "microphone", "confidence": 0.92}],
                "events": ["animated discussion"],
                "summary": "two hosts debating at studio desk",
            }

        def extract(
            self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
        ) -> Mapping[str, Any]:
            return {}

    monkeypatch.setenv("CACTUS_TELEMETRY", "1")
    cache_dir = tmp_path / "mirage-strip-cache"
    runner = _StripRunner()
    entries_1 = scan_episode_strip_with_mirage(
        vid,
        duration_ms=4_000,
        step_ms=1_500,
        max_width=480,
        cache_dir=cache_dir,
        runner=runner,
    )
    assert len(entries_1) >= 2
    assert all(isinstance(e, MirageStripEntry) for e in entries_1)
    assert all(w <= 480 for w in seen_widths)
    assert all(s.get("sections") == ["objects", "events"] for s in seen_settings)
    assert all(v == "0" for v in seen_telemetry_env)

    # Second call hits SHA-256 atomic disk cache with zero runner invocations.
    calls_before = len(seen_widths)
    entries_2 = scan_episode_strip_with_mirage(
        vid,
        duration_ms=4_000,
        step_ms=1_500,
        max_width=480,
        cache_dir=cache_dir,
        runner=runner,
    )
    assert entries_2 == entries_1
    assert len(seen_widths) == calls_before


def test_pulse_annotations_injected_into_gemini_transcript_and_checkpoint_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 3b: [PEAK]/[LAUGH]/[SCENE] land inline in transcript and vary checkpoint hash."""
    # Use ~65 words (~32 s) so a single nominated story passes min_duration_ms validation.
    story_tokens = [
        "ئەمڕۆ",
        "باس",
        "لە",
        "ژیری",
        "دەستکرد",
        "دەکەین",
        "کە",
        "جیهان",
        "بە",
        "تەواوی",
        "دەگۆڕێت.",
    ] * 6
    words = _make_words(story_tokens, step_ms=400, gap_ms=100)
    pulse_a = (
        (0, 1_500, "PEAK"),
        (1_500, 2_500, "LAUGH"),
        (0, 5_000, "SCENE: hosts pointing at chart"),
    )
    formatted = _format_indexed_episode_transcript(words, pulse_annotations=pulse_a)
    assert "[PEAK]" in formatted
    assert "[LAUGH]" in formatted
    assert "[SCENE: hosts pointing at chart]" in formatted

    prompts_seen: list[str] = []

    def _fake_http_transport(
        _url: str, body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, str]:
        assert body is not None
        req_doc = json.loads(body.decode("utf-8"))
        user_txt = req_doc["contents"][0]["parts"][0]["text"]
        prompts_seen.append(user_txt)
        story_payload = {
            "stories": [
                {
                    "story_id": "s1",
                    "hook_title_ckb": "ژیری دەستکرد",
                    "viral_score": 0.9,
                    "rationale_ckb": "چیرۆکێکی گرنگ",
                    "keep_spans": [
                        {"start_word_idx": 0, "end_word_idx": len(words) - 1, "role": "setup"}
                    ],
                    "drop_ranges": [],
                    "visual_cues": [],
                }
            ]
        }
        resp_doc = {"candidates": [{"content": {"parts": [{"text": json.dumps(story_payload)}]}}]}
        return 200, json.dumps(resp_doc)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-d425")
    ckpt = tmp_path / "ckpts"
    plan_episode_multicut_stories(
        words,
        backend="gemini",
        checkpoint_dir=ckpt,
        pulse_annotations=pulse_a,
        transport=_fake_http_transport,
    )
    # Changing pulse_annotations must miss the prior checkpoint and re-query with updated signals.
    plan_episode_multicut_stories(
        words,
        backend="gemini",
        checkpoint_dir=ckpt,
        pulse_annotations=((0, 1_500, "SCENE: demo table"),),
        transport=_fake_http_transport,
    )
    assert len(prompts_seen) == 2
    assert "[SCENE: hosts pointing at chart]" in prompts_seen[0]
    assert "[SCENE: demo table]" in prompts_seen[1]


# ---------------------------------------------------------------------------
# EARS 4: Clause-Bounded Hard Duration Ceiling (40-60s)
# ---------------------------------------------------------------------------


def test_trim_recipe_to_max_duration_trims_on_clean_clause_boundary_without_ezafe_break() -> None:
    """D-425 EARS 4: 77 s recipe trims backwards to <= 60 s on clean Kurdish clause."""
    # Construct ~79 s of words with clean sentence-final verbs/punctuation every 11 words
    # and deliberate ezafe/conjunction tokens in between so naive truncation breaks syntax.
    clause_templates = [
        [
            "ئەمڕۆ",
            "چیرۆکێکی",
            "سەیرمان",
            "بۆ",
            "هێناون",
            "کە",
            "لە",
            "ئەمستردام",
            "بە",
            "ڕاستی",
            "ڕوویداوە.",
        ],
        [
            "کاتێک",
            "چووینە",
            "ئەو",
            "چێشتخانە",
            "کۆنەی",
            "شار",
            "هەموو",
            "شتێک",
            "زۆر",
            "جیاواز",
            "بوو.",
        ],
        [
            "خاوەنی",
            "ماڵەکە",
            "بە",
            "زەردەخەنەوە",
            "پێی",
            "وتین",
            "نرخی",
            "قاوەکە",
            "تەنها",
            "شەست",
            "سەنتە.",
        ],
    ]
    tokens: list[str] = []
    for i in range(18):
        tokens.extend(clause_templates[i % len(clause_templates)])
    words = _make_words(tokens, step_ms=340, gap_ms=60)  # 198 * 400 ms = 79.2 s
    recipe = MultiCutStoryRecipe(
        story_id="cooking-overlong",
        hook_title_ckb="چیرۆکی ئەمستردام",
        viral_score=0.9,
        rationale_ckb="چیرۆکێکی سەرنجڕاکێش",
        keep_spans=(WordSpan(0, len(words) - 1, role="setup"),),
        drop_ranges=(),
        visual_cues=(),
        cold_open_span=WordSpan(len(words) - 8, len(words) - 1, role="cold_open"),
    )

    trimmed = trim_recipe_to_max_duration(
        words, recipe, max_duration_ms=58_000, min_duration_ms=35_000
    )
    last_span = trimmed.keep_spans[-1]
    kept_dur_ms = sum(
        words[sp.end_word_idx].end_ms - words[sp.start_word_idx].start_ms
        for sp in trimmed.keep_spans
    )
    assert 35_000 <= kept_dur_ms <= 58_000
    assert _is_clean_clause_end(words, last_span.end_word_idx, last_span.start_word_idx)
    assert words[last_span.end_word_idx].w.endswith(".")
    # Dangling cold-open pointing at trimmed tail words must be cleared (audit #9).
    assert trimmed.cold_open_span is None


# ---------------------------------------------------------------------------
# EARS 5: Studio Palette-Matched AI B-Roll & Concurrent Resolution
# ---------------------------------------------------------------------------


def test_extract_studio_visual_mood_changes_broll_prompt_and_cache_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 5a: studio visual mood folds into Nano-Banana prompt and diverges cache keys."""
    dark_vid = tmp_path / "dark_studio.mp4"
    bright_vid = tmp_path / "bright_studio.mp4"
    for vid, bgr in ((dark_vid, (20, 28, 45)), (bright_vid, (215, 225, 235))):
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
        w = cv2.VideoWriter(str(vid), fourcc, 5.0, (320, 180))
        assert w.isOpened()
        frame = np.full((180, 320, 3), bgr, dtype=np.uint8)
        cv2.rectangle(frame, (80, 40), (240, 140), (30, 180, 240), -1)
        for _ in range(8):
            w.write(frame)
        w.release()

    dark_mood = extract_studio_visual_mood(dark_vid)
    bright_mood = extract_studio_visual_mood(bright_vid)
    assert "dark" in dark_mood
    assert "bright" in bright_mood
    assert _cache_key("ai_nano_banana", "lunar base", "broll_fullscreen", mood=dark_mood) != (
        _cache_key("ai_nano_banana", "lunar base", "broll_fullscreen", mood=bright_mood)
    )

    seen_prompts: list[str] = []

    def _fake_broll_transport(
        _url: str, body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        assert body is not None
        req_doc = json.loads(body.decode("utf-8"))
        seen_prompts.append(req_doc["contents"][0]["parts"][0]["text"])
        img = np.full((128, 128, 3), 120, dtype=np.uint8)
        ok, buf = cv2.imencode(".png", img)
        assert ok
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(buf.tobytes()).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
        return 200, json.dumps(payload).encode("utf-8")

    out = generate_bespoke_broll_image(
        "lunar base at night",
        tmp_path / "broll_cache",
        layout="broll_fullscreen",
        studio_mood=dark_mood,
        api_key="test-key-d425",
        transport=_fake_broll_transport,
    )
    assert out is not None and out.path.is_file()
    assert seen_prompts and dark_mood in seen_prompts[0]


def test_broll_parallel_resolution_locks_mirage_tags_and_preserves_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 5b: concurrent B-roll resolution preserves order and locks Mirage stats."""
    local_dir = tmp_path / "local_broll"
    local_dir.mkdir()
    for idx, topic in enumerate(("rocket", "galaxy", "telescope")):
        p = local_dir / f"{idx:02d}_{topic}.jpg"
        img = np.full((240, 320, 3), 90 + idx * 20, dtype=np.uint8)
        cv2.circle(img, (160, 120), 50, (230, 180, 40), -1)
        assert cv2.imwrite(str(p), img)
        _write_provenance(p)

    class _TagStubRunner:
        def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
            return {"objects": [{"label": "space"}], "events": [], "summary": "space"}

        def extract(
            self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
        ) -> Mapping[str, Any]:
            return {}

    active = 0
    max_concurrent = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=3.0)

    def _slow_mirage_audit(asset_path: Path, query_en: str, **_kw: Any) -> Any:
        nonlocal active, max_concurrent
        with lock:
            active += 1
            max_concurrent = max(max_concurrent, active)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        with lock:
            active -= 1

        class _Verdict:
            passed = True
            reason = "clean"
            detected_tags = (asset_path.stem, query_en)

        return _Verdict()

    monkeypatch.setattr(
        "hawedit.v8.cactus_mirage.audit_broll_frame_with_mirage", _slow_mirage_audit
    )

    cues = (
        VisualCue(
            anchor_word_idx=2, duration_ms=3_000, layout="broll_fullscreen", query_en="rocket"
        ),
        VisualCue(
            anchor_word_idx=10, duration_ms=3_000, layout="broll_fullscreen", query_en="galaxy"
        ),
        VisualCue(
            anchor_word_idx=18, duration_ms=3_000, layout="broll_fullscreen", query_en="telescope"
        ),
        VisualCue(
            anchor_word_idx=22,
            duration_ms=2_400,
            layout="stat_card",
            query_en="space stat",
            stat_hero="99%",
            label_ckb="دڵنیایی",
        ),
    )
    word_map = {2: 3_000, 10: 14_000, 18: 25_000, 22: 30_000}
    mirage_stats: dict[str, int] = {}
    items, interrupts = resolve_visual_cues_to_broll(
        cues,
        word_map,
        duration_ms=36_000,
        cache_dir=tmp_path / "cache",
        broll_dir=local_dir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_mirage=True,
        mirage_runner=_TagStubRunner(),
        mirage_stats=mirage_stats,
        max_broll_items=3,
    )
    assert len(items) == 3
    # Trailing stat_card after max_broll_items cap MUST NOT be dropped (audit #7).
    assert len(interrupts) == 1 and "99%" in interrupts[0].text_ckb
    assert [it.start_ms for it in items] == sorted(it.start_ms for it in items)
    assert mirage_stats.get("approved") == 3
    assert max_concurrent >= 2
    prov_doc = json.loads((local_dir / "00_rocket.jpg.provenance.json").read_text(encoding="utf-8"))
    assert "00_rocket" in prov_doc.get("mirage_tags", [])


# ---------------------------------------------------------------------------
# EARS 6: Kinetic Cards Parity (Stat Counter, 2-Col VS Split, Timeline Bar)
# ---------------------------------------------------------------------------


def test_timeline_wire_parser_and_hyperframes_skia_ass_parity() -> None:
    """D-425 EARS 6: TIMELINE/VS/Stat cards work across wire parser, HyperFrames, and Skia."""
    tl_wire = "TIMELINE:گەشەی ژیری | ٢٠٢٠ دەستپێک ;; ٢٠٢٤ بازدان ;; ٢٠٢٦ شۆڕش"
    vs_wire = "VS:بەراورد | ڕێگای کۆن ;; ڕێگای نوێ"
    stat_wire = "75% | گەشەی خێرای بەکارهێنەران"

    parsed = parse_card_wire(tl_wire)
    assert parsed.kind == "timeline"
    assert parsed.title == "گەشەی ژیری"
    assert parsed.items == ("٢٠٢٠ دەستپێک", "٢٠٢٤ بازدان", "٢٠٢٦ شۆڕش")
    assert "→" in format_card_for_post(tl_wire)
    assert format_card_cue_label(tl_wire).startswith("→ ")

    # HyperFrames parser & generated DOM/JS parity.
    hf_tl = _parse_stat_card(tl_wire)
    assert hf_tl["card_kind"] == "timeline"
    assert len(hf_tl["items"]) == 3
    html = build_hyperframes_overlay_html(
        (),
        duration_ms=10_000,
        visual_interrupts=(
            (1_000, 3_500, stat_wire, "ئامار"),
            (4_000, 6_500, vs_wire, "بەراورد"),
            (7_000, 9_500, tl_wire, "تایملاین"),
        ),
    )
    assert "mode-timeline" in html
    assert "stat-tl-nodes" in html
    assert "stat-tl-fill" in html

    # Skia HarfBuzz layout + 600 ms kinetic animation stepping + real canvas draw.
    skia = pytest.importorskip("skia")
    assert _parse_visual_interrupt_card(tl_wire).kind == "timeline"
    shaper = _SkiaHarfBuzzShaper(_VAZIRMATN_TTF)
    preset = get_client_style_preset("viral_gold")

    stat_lay = shaper.layout_visual_interrupt(
        1_000, 3_500, stat_wire, "chest", width=1080, height=1920, y_center_px=1380, preset=preset
    )
    vs_lay = shaper.layout_visual_interrupt(
        4_000, 6_500, vs_wire, "chest", width=1080, height=1920, y_center_px=1380, preset=preset
    )
    tl_lay = shaper.layout_visual_interrupt(
        7_000, 9_500, tl_wire, "chest", width=1080, height=1920, y_center_px=1380, preset=preset
    )

    assert len(stat_lay.stat_hero_frames) >= 2
    assert stat_lay.stat_bar_pct is not None and 70.0 <= stat_lay.stat_bar_pct <= 80.0
    assert vs_lay.vs_boxes is not None and vs_lay.vs_pill_rect is not None
    assert vs_lay.divider_rect is not None and vs_lay.secondary_divider_rect is not None
    assert tl_lay.card_kind == "timeline" and tl_lay.timeline_track_rect is not None
    assert len(tl_lay.timeline_nodes) == 3

    # Stepped kinetic animation keys must change across the 600 ms entrance window.
    k_early = _frame_state_key((), None, (tl_lay,), None, None, 7_060.0, preset)
    k_mid = _frame_state_key((), None, (tl_lay,), None, None, 7_360.0, preset)
    k_settled = _frame_state_key((), None, (tl_lay,), None, None, 7_750.0, preset)
    assert k_early != k_mid != k_settled

    # Draw all 3 cards onto an offscreen RGBA Skia surface and verify non-blank pixels.
    for lay, t_sample in ((stat_lay, 1_300.0), (vs_lay, 4_300.0), (tl_lay, 7_300.0)):
        surf = skia.Surface(1080, 1920)
        canvas = surf.getCanvas()
        canvas.clear(skia.Color4f(0, 0, 0, 0))
        _draw_visual_interrupt(skia, canvas, lay, t_sample, preset)
        arr = np.asarray(surf.makeImageSnapshot().toarray(), dtype=np.uint8)
        assert int(arr[:, :, 3].max()) > 200


# ---------------------------------------------------------------------------
# EARS 7: Sorani Numbers, Currency, Split Compounds & Fast Coherence Pass
# ---------------------------------------------------------------------------


def test_spoken_numbers_currency_and_split_loanword_repairs_preserve_ctc_timing() -> None:
    """D-425 EARS 7a: spoken numbers, currency collocates, and split loanwords repair cleanly."""
    # 1. Deterministic compound-number and split-loanword merges.
    words = _make_words(
        ["ئەو", "2", "سەو", "پەنجا", "دینارە", "سەپتای", "تڵ", "ئاپلیکەی", "شن", "باشە"]
    )
    repairs = repair_kurdish_spoken_numbers_and_compounds(words)
    by_idx = {r.word_index: r for r in repairs}
    assert 1 in by_idx and by_idx[1].op == "merge" and by_idx[1].repaired == "250"
    assert by_idx[1].span_end_index == 3
    assert 5 in by_idx and by_idx[5].op == "merge" and by_idx[5].repaired == "سەبتایتڵ"
    assert 7 in by_idx and by_idx[7].op == "merge" and by_idx[7].repaired == "ئەپلیکەیشن"

    # Guard against 4-token hundreds corruption ("دوو سەد و پەنجا" must NOT become "دوو 150")
    # and false positives on "پەنجە" ("finger") / "دە" (audit #3 & #15).
    guard_words = _make_words(
        ["دوو", "سەد", "و", "پەنجا", "و", "پەنجە", "و", "یەک", "دە", "و", "دوو"]
    )
    assert repair_kurdish_spoken_numbers_and_compounds(guard_words) == ()

    # 2. Currency collocates in caption_polish ("1 یۆرۆ" -> "یەک یۆرۆ", "2 دینار" -> "دوو دینار").
    curr_words = _make_words(["تەنها", "1", "یۆرۆ", "و", "2", "دینار", "و", "1", "سەنت", "دەدەیت"])
    curr_sent = Sentence(words=curr_words, complete=True)
    fixed_sents, fixed_count = repair_kurdish_asr_orthography((curr_sent,))
    assert fixed_count >= 3
    fixed_eur = " ".join(w.w for w in fixed_sents[0].words)
    assert "یەک یۆرۆ" in fixed_eur
    assert "دوو دینار" in fixed_eur
    assert "یەک سەنت" in fixed_eur


def test_coherence_pass_composes_index_maps_and_skips_in_confidential_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 7b: fast coherence pass uses thinkingBudget=0 and skips confidential mode."""
    words = _make_words(["2", "سەو", "پەنجا", "یۆرۆ", "لە", "بازاڕ", "دەکەوێت"])
    seen_budgets: list[int | None] = []

    def _fake_polish_llm(
        user_prompt: str,
        *,
        backend: str,
        model_id: str,
        base_url: str | None,
        transport: Any = None,
        system_prompt: str = "",
        schema: Mapping[str, Any] | None = None,
        max_tokens: int = 2048,
        gemini_thinking_budget: int | None = None,
    ) -> dict[str, Any]:
        seen_budgets.append(gemini_thinking_budget)
        return {
            "word_repairs": [
                {
                    "word_index": 3,
                    "original": "بازاڕ",
                    "repaired": "بازاڕدا",
                    "op": "replace",
                    "reason": "grammatical suffix",
                }
            ]
        }

    monkeypatch.setattr("hawedit.v8.editorial_polish._call_polish_llm", _fake_polish_llm)
    coherence = audit_sorani_coherence_ckb(
        _make_words(["250", "یۆرۆ", "لە", "بازاڕ", "دەکەوێت"]), backend="gemini"
    )
    assert seen_budgets == [0]
    assert len(coherence) == 1
    assert coherence[0].word_index == 3 and coherence[0].repaired == "بازاڕدا"

    # End-to-end confidential=True MUST NOT invoke coherence pass even when enabled in config.
    coherence_calls = 0

    def _boom_coherence(*_a: Any, **_kw: Any) -> tuple[WordRepair, ...]:
        nonlocal coherence_calls
        coherence_calls += 1
        raise AssertionError("coherence pass must never run when confidential=True")

    monkeypatch.setattr("hawedit.v8.editorial_polish.audit_sorani_coherence_ckb", _boom_coherence)

    class _StubSub:
        def render_subtitles(
            self,
            *,
            words: Sequence[Word],
            script: DirectorScript,
            clip_duration_ms: int,
            out_dir: Path,
            engine: str,
        ) -> SubtitleArtifact:
            p = out_dir / f"{script.clip_id}.ass"
            p.write_text("", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p)

    class _StubRnd:
        def render_clip_media(
            self,
            *,
            source_mp4: Path,
            clip_in_ms: int,
            clip_out_ms: int,
            script: DirectorScript,
            words: Sequence[Word],
            camera_filter: str,
            camera_jump_cuts_ms: tuple[int, ...],
            subtitles: SubtitleArtifact,
            locked_crops: Sequence[Any],
            output_mp4: Path,
            config: V8CompileConfig,
        ) -> Path:
            output_mp4.write_bytes(b"fake-mp4")
            return output_mp4

    src = tmp_path / "src.mp4"
    src.write_bytes(b"src")
    compile_v8_clip(
        source_mp4=src,
        clip_id="conf-test",
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        words=words,
        out_dir=tmp_path / "out",
        config=V8CompileConfig(
            director_backend="offline",
            confidential=True,
            enable_coherence_pass=True,
            enable_critique=False,
            enable_grill=False,
            deliverable=False,
            sub_engine="libass",
        ),
        subtitle_renderer=_StubSub(),
        clip_renderer=_StubRnd(),
    )
    assert coherence_calls == 0


# ---------------------------------------------------------------------------
# EARS 8: Decoupled Parallel Speedup & Studio Draft-to-Master UX
# ---------------------------------------------------------------------------


def test_gemini_parallel_polish_broll_and_director_matches_sequential_outputs_and_stays_serial_for_local_omni(  # noqa: E501
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 8a: Gemini overlaps polish+broll with direct_clip; local-omni remains serial."""
    words = _make_words(
        ["سڵاو", "ئەمڕۆ", "باس", "لە", "ژیری", "دەستکرد", "و", "داهاتوو", "دەکەین", "تەواو."],
        step_ms=260,
        gap_ms=40,
    )
    src = _make_synthetic_av_mp4(tmp_path / "ep.mp4", duration_s=3.5)

    active_calls = 0
    peak_overlap = 0
    lock = threading.Lock()
    active_barrier: list[threading.Barrier | None] = [threading.Barrier(2, timeout=3.0)]

    def _enter() -> None:
        nonlocal active_calls, peak_overlap
        with lock:
            active_calls += 1
            peak_overlap = max(peak_overlap, active_calls)

    def _leave() -> None:
        nonlocal active_calls
        with lock:
            active_calls -= 1

    def _sync_wait() -> None:
        b = active_barrier[0]
        if b is not None:
            with contextlib.suppress(threading.BrokenBarrierError):
                b.wait()
        else:
            time.sleep(0.05)

    def _fake_polish(*_a: Any, **_kw: Any) -> EditorialPolishResult:
        _enter()
        _sync_wait()
        _leave()
        return EditorialPolishResult(
            hook_title_ckb="داهاتووی ژیری",
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
        )

    class _FakeGeminiDirector:
        def direct_clip(
            self,
            *,
            words: Sequence[Word],
            clip_id: str,
            source_mp4: Path | None = None,
            clip_in_ms: int = 0,
            clip_out_ms: int | None = None,
            shot_cuts_ms: Sequence[int] = (),
            jump_cuts_ms: Sequence[int] = (),
            visual_context: str = "",
            **_kw: Any,
        ) -> DirectorScript:
            _enter()
            _sync_wait()
            _leave()
            return DirectorScript(
                clip_id=clip_id,
                hook_title_ckb="سەرناوی سەرەکی",
                caption_beats=(CaptionBeat(word_indices=(0, 1, 2), power_word_index=1),),
            )

    class _StubTracker:
        def plan_locked_crops(
            self,
            *,
            source_mp4: Path,
            clip_in_ms: int,
            clip_out_ms: int,
            shot_cuts_ms: Sequence[int] = (),
        ) -> tuple[LockedCropWindow, ...]:
            _ = (source_mp4, shot_cuts_ms)
            dur = max(1, clip_out_ms - clip_in_ms)
            return (
                LockedCropWindow(
                    start_ms=0,
                    end_ms=dur,
                    focus_x_px=320,
                    face_center_y_px=150,
                    face_height_px=90,
                    active_track_id=1,
                ),
            )

    class _StubSub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            p = kw["out_dir"] / f"{kw['script'].clip_id}.ass"
            p.write_text("", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p)

    def _fast_render_media(self: Any, **kw: Any) -> Path:
        out_p = Path(kw["output_mp4"])
        out_p.write_bytes(b"mp4")
        return out_p

    monkeypatch.setattr("hawedit.v8.editorial_polish.polish_clip_editorial_ckb", _fake_polish)
    monkeypatch.setattr(
        "hawedit.v8.compiler.create_director_brain", lambda *_a, **_kw: _FakeGeminiDirector()
    )
    monkeypatch.setattr(DefaultV8ClipRenderer, "render_clip_media", _fast_render_media)

    # 1. Gemini without injected director MUST run polish and direct_clip concurrently.
    compile_v8_clip(
        source_mp4=src,
        clip_id="par-gem",
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        words=words,
        out_dir=tmp_path / "out_gem",
        config=V8CompileConfig(
            director_backend="gemini",
            enable_critique=False,
            enable_grill=False,
            enable_coherence_pass=False,
            enable_broll=False,
            enable_mirage_qa=False,
            vlm_backend="off",
            silence_threshold_ms=0,
            deliverable=False,
            sub_engine="libass",
        ),
        speaker_tracker=_StubTracker(),
        subtitle_renderer=_StubSub(),
    )
    assert peak_overlap >= 2

    # 2. local-omni MUST stay strictly sequential (single GPU guard).
    active_calls = 0
    peak_overlap = 0
    active_barrier[0] = None
    compile_v8_clip(
        source_mp4=src,
        clip_id="ser-omni",
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        words=words,
        out_dir=tmp_path / "out_omni",
        config=V8CompileConfig(
            director_backend="local-omni",
            enable_critique=False,
            enable_grill=False,
            enable_coherence_pass=False,
            enable_broll=False,
            enable_mirage_qa=False,
            vlm_backend="off",
            silence_threshold_ms=0,
            deliverable=False,
            sub_engine="libass",
        ),
        speaker_tracker=_StubTracker(),
        subtitle_renderer=_StubSub(),
    )
    assert peak_overlap == 1


def test_render_clip_honors_draft_480x854_and_master_2160x3840_dimensions(tmp_path: Path) -> None:
    """D-425 EARS 8b: draft tier defaults to 480x854 and render_clip honors target size."""
    draft_cfg = V8CompileConfig(render_tier="draft")
    assert (draft_cfg.width, draft_cfg.height) == (480, 854)
    assert draft_cfg.enable_critique is False
    assert draft_cfg.deliverable is False

    src_mp4 = _make_synthetic_av_mp4(tmp_path / "mini_src.mp4", duration_s=2.0)
    ass_path = tmp_path / "empty.ass"
    ass_path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
        "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding\n"
        "Style: Default,Vazirmatn,54,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,3,0,2,40,40,120,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:01.40,Default,,0,0,0,,سڵاو\n",
        encoding="utf-8",
    )
    clip = Clip(
        clip_id="draft-clip-01",
        media_id="mini_src",
        media_sha256=hashlib.sha256(src_mp4.read_bytes()).hexdigest(),
        in_ms=0,
        out_ms=1_500,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(
            anchor_in_ms=0,
            anchor_out_ms=1_500,
            final_in_ms=0,
            final_out_ms=1_500,
            in_extended_by=None,
            out_extended_by=None,
            sentence_complete=True,
        ),
        transcript=ClipTranscript(
            raw_ckb="سڵاو",
            norm_ckb="سڵاو",
            en_aux=None,
            words=_make_words(["سڵاو"]),
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.8,
            self_contained=True,
            meaning_fidelity=0.9,
            misleading_edit_risk=0.05,
            cultural_landing=0.7,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="سڵاو",
            description_ckb="سڵاو",
            crop_target="9:16",
            caption_style="kinetic_pop",
            durations=(1_500,),
        ),
        provenance=Provenance.current(),
    )
    out_draft = tmp_path / "draft_480.mp4"
    res = render_clip(
        clip,
        src_mp4,
        ass_path,
        _FONTS_DIR,
        out_draft,
        source_width=640,
        source_height=360,
        encoder=Encoder.X264,
        fps=25.0,
        for_review=True,
        burn_subtitles=False,
        target_width=480,
        target_height=854,
    )
    assert res.width == 480 and res.height == 854
    assert out_draft.is_file() and out_draft.stat().st_size > 1_000
    cap = cv2.VideoCapture(str(out_draft))
    try:
        assert int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) == 480
        assert int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) == 854
    finally:
        cap.release()
    # Also verify DefaultV8ClipRenderer.render_clean_base_media succeeds without ASS dialogue
    # (critical audit #1 regression test for overlapped clean-base Skia/HyperFrames render).
    clean_base_out = tmp_path / "clean_base_480.mp4"
    clean_rnd = DefaultV8ClipRenderer(source_width=640, source_height=360)
    clean_res = clean_rnd.render_clean_base_media(
        source_mp4=src_mp4,
        clip_in_ms=0,
        clip_out_ms=1_500,
        script=DirectorScript(clip_id="draft-clip-01", hook_title_ckb="سڵاو"),
        words=_make_words(["سڵاو"]),
        camera_filter="",
        camera_jump_cuts_ms=(),
        locked_crops=(
            LockedCropWindow(
                start_ms=0,
                end_ms=1_500,
                focus_x_px=320,
                face_center_y_px=150,
                face_height_px=90,
                active_track_id=1,
            ),
        ),
        clean_base_mp4=clean_base_out,
        config=V8CompileConfig(render_tier="draft", encoder="libx264", fps=25.0),
        sub_engine="skia",
    )
    assert clean_res == clean_base_out and clean_base_out.is_file()
    cap_clean = cv2.VideoCapture(str(clean_base_out))
    try:
        assert int(cap_clean.get(cv2.CAP_PROP_FRAME_WIDTH)) == 480
        assert int(cap_clean.get(cv2.CAP_PROP_FRAME_HEIGHT)) == 854
    finally:
        cap_clean.release()


def test_studio_keep_clean_base_default_card_toggle_broll_swap_and_export_master_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-425 EARS 8c: Studio clean-base default, card toggle, B-roll swap, export guards."""
    # 1. _build_v8_episode_config defaults keep_clean_base=True and honors render_tier="draft".
    _sid, _tok, parsed_opts = web._parse_v8_repurpose_payload(
        {
            "schema": 1,
            "source_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
            "client_token": "client-token-d425-0001",
            "options": {"engine": "v8", "director": "offline", "render_tier": "draft"},
        }
    )
    assert parsed_opts["render_tier"] == "draft"
    ep_cfg = web._build_v8_episode_config(V8EpisodeConfig, parsed_opts)
    assert ep_cfg.keep_clean_base is True
    assert ep_cfg.render_tier == "draft"

    # 2. Seed a Studio job with visual interrupts + B-roll + clean base for HTTP testing.
    jobs_dir = tmp_path / "jobs"
    job_dir = jobs_dir / "d425-job"
    v8_dir = job_dir / "v8"
    broll_dir = tmp_path / "broll_pool"
    v8_dir.mkdir(parents=True)
    broll_dir.mkdir()

    clip_id = "clip-01"
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"src-bytes")
    mp4 = v8_dir / f"{clip_id}.v8.mp4"
    clean = v8_dir / f"{clip_id}.v8.clean.mp4"
    cover = v8_dir / f"{clip_id}.v8.cover.png"
    srt = v8_dir / f"{clip_id}.v8.srt"
    social_zip = v8_dir / f"{clip_id}.v8.social.zip"
    mp4.write_bytes(b"draft-mp4")
    clean.write_bytes(b"clean-base")
    cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    with zipfile.ZipFile(social_zip, "w") as zf:
        zf.writestr("reel.mp4", b"draft-mp4")

    b1 = broll_dir / "old_scene.jpg"
    b2 = broll_dir / "alt_scene.jpg"
    for p in (b1, b2):
        p.write_bytes(b"\xff\xd8\xff\xd9")
        _write_provenance(p)

    (v8_dir / f"{clip_id}.director.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "hook_title_ckb": "ناونیشان",
                "visual_interrupts": [
                    {
                        "start_ms": 1_000,
                        "end_ms": 3_000,
                        "text_ckb": "TIMELINE:قۆناغەکان | ٢٠٢٠ ;; ٢٠٢٥",
                        "position": "chest",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (v8_dir / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "source_mp4": str(src_mp4),
                "render_tier": "draft",
                "width": 480,
                "height": 854,
                "duration_ms": 10_000,
                "fps": 25.0,
                "show_cards": True,
                "disabled_card_indices": [],
                "assembly_spans": [
                    {"source_in_ms": 0, "source_out_ms": 2_000, "role": "cold_open"},
                    {"source_in_ms": 2_500, "source_out_ms": 4_500, "role": "body"},
                ],
                "broll_dir": str(broll_dir),
                "b_roll": [
                    {
                        "slot": 0,
                        "path": str(b1),
                        "filename": b1.name,
                        "start_ms": 1_500,
                        "duration_ms": 1_500,
                        "position": "fullscreen",
                    }
                ],
                "words": [{"w": "سڵاو", "start_ms": 100, "end_ms": 900, "conf": 0.99}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (job_dir / "report.json").write_text(
        json.dumps(
            {
                "engine": "v8",
                "episode_manifest": {"clips": [{"clip_id": clip_id, "delivery_dir": "v8"}]},
                "v8_episode": {
                    "clips": {
                        clip_id: {
                            "mp4": f"v8/{clip_id}.v8.mp4",
                            "cover": f"v8/{clip_id}.v8.cover.png",
                            "social_zip": f"v8/{clip_id}.v8.social.zip",
                            "srt": f"v8/{clip_id}.v8.srt",
                        }
                    },
                    "clip_meta": {clip_id: {"hook_title_ckb": "ناونیشان", "revision": 1}},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (job_dir / "job.json").write_text(
        json.dumps(
            web.JobInfo(
                job_id="d425-job",
                status="completed",
                stage="done",
                stage_index=1,
                progress_percent=100,
                created_at=1_700_000_000.0,
                updated_at=1_700_000_001.0,
                source="source.mp4",
                headline="ناونیشان",
                options={"engine": "v8", "render_tier": "draft"},
                clips=[{"clip_id": clip_id, "revision": 1}],
            ).to_dict(),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 3. Path traversal in export_v8_clip_master broll_swaps MUST fail-stop.
    with pytest.raises(V8CompileError, match="path traversal"):
        export_v8_clip_master(
            mp4,
            width=1080,
            height=1920,
            broll_swaps={0: "../secrets.jpg"},
            enable_grill=False,
        )

    # 4. Zero-LLM master export re-renders cleanly with swapped local B-roll & disabled card,
    # and recompiles camera_filter at target 2160x3840 (never replaying stale draft s=480x854).
    rendered_sizes: list[tuple[int, int]] = []
    rendered_cards: list[int] = []
    rendered_broll_paths: list[Path] = []
    rendered_cam_filters: list[str] = []

    class _MockSub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            rendered_cards.append(len(kw["script"].visual_interrupts))
            p = kw["out_dir"] / f"{kw['script'].clip_id}.ass"
            p.write_text("", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p)

    class _MockRnd(DefaultV8ClipRenderer):
        def render_clip_media(self, **kw: Any) -> Path:
            rendered_sizes.append((kw["config"].width, kw["config"].height))
            rendered_cam_filters.append(str(kw["camera_filter"]))
            rendered_broll_paths.extend([bi.path for bi in self._b_roll])
            kw["output_mp4"].write_bytes(b"master-4k-bytes")
            return Path(kw["output_mp4"])

    # Inject a stale 480x854 draft camera_filter into words.json + a slow_push move in director.
    w_doc_stale = json.loads((v8_dir / f"{clip_id}.words.json").read_text(encoding="utf-8"))
    w_doc_stale["camera_filter"] = "zoompan=z='1.0':s=480x854:fps=25"
    (v8_dir / f"{clip_id}.words.json").write_text(
        json.dumps(w_doc_stale, ensure_ascii=False), encoding="utf-8"
    )
    d_doc_move = json.loads((v8_dir / f"{clip_id}.director.json").read_text(encoding="utf-8"))
    d_doc_move["camera_moves"] = [
        {
            "kind": "slow_push",
            "start_ms": 6_500,
            "end_ms": 10_000,
            "scale_start": 1.0,
            "scale_end": 1.08,
            "reason": "payoff emphasis",
        }
    ]
    (v8_dir / f"{clip_id}.director.json").write_text(
        json.dumps(d_doc_move, ensure_ascii=False), encoding="utf-8"
    )

    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, dst, **_kw: (dst.write_bytes(b"\x89PNG\r\n\x1a\n" + b"M" * 16), dst)[1],
    )
    master_res = export_v8_clip_master(
        mp4,
        width=2160,
        height=3840,
        broll_swaps={0: "alt_scene.jpg"},
        show_cards=True,
        disabled_card_indices=[0],
        enable_grill=False,
        subtitle_renderer=_MockSub(),
        clip_renderer=_MockRnd(source_width=1920, source_height=1080),
    )
    assert isinstance(master_res, ExportMasterResult)
    assert (master_res.width, master_res.height) == (2160, 3840)
    assert rendered_sizes == [(2160, 3840)]
    assert rendered_cards == [0]
    assert rendered_broll_paths == [b2.resolve()]
    assert rendered_cam_filters and "480x854" not in rendered_cam_filters[0]
    assert "2160x3840" in rendered_cam_filters[0]

    # 5. Live Studio HTTP endpoints: editor-state, revise toggle, export-master, Origin block.
    monkeypatch.setattr(web.JOB_MANAGER, "_jobs_dir", jobs_dir)
    captured_revise: dict[str, Any] = {}
    captured_master: dict[str, Any] = {}

    def _fake_remux(clip_target: Path, repairs: Any, **kw: Any) -> RemuxSubsResult:
        captured_revise.update(kw)
        return RemuxSubsResult(
            clip_id=clip_id,
            mp4_path=clip_target,
            clean_base_path=clean,
            srt_path=srt,
            cover_png_path=cover,
            words_json_path=v8_dir / f"{clip_id}.words.json",
            director_json_path=v8_dir / f"{clip_id}.director.json",
            social_zip_path=social_zip,
            repairs_applied=tuple(repairs),
            wall_seconds=1.1,
            grill_passed=True,
            vmaf_score=None,
        )

    def _fake_export(clip_target: Path, **kw: Any) -> ExportMasterResult:
        captured_master.update(kw)
        return ExportMasterResult(
            clip_id=clip_id,
            mp4_path=clip_target,
            clean_base_path=clean,
            cover_png_path=cover,
            words_json_path=v8_dir / f"{clip_id}.words.json",
            width=int(kw["width"]),
            height=int(kw["height"]),
            render_tier="master",
            wall_seconds=3.2,
            grill_passed=True,
        )

    monkeypatch.setattr("hawedit.v8.compiler.remux_v8_clip_subtitles", _fake_remux)
    monkeypatch.setattr("hawedit.v8.compiler.export_v8_clip_master", _fake_export)

    server = ThreadingHTTPServer(("127.0.0.1", 0), web.HawEditWebHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        st_ed, doc_ed, _ = _http_req(
            port, "GET", f"/api/jobs/d425-job/clips/{clip_id}/editor-state"
        )
        assert st_ed == 200
        assert doc_ed["render_tier"] == "master"
        assert len(doc_ed["visual_interrupts"]) == 1
        assert "alt_scene.jpg" in doc_ed["available_broll_assets"]

        st_rev, doc_rev, _ = _http_req(
            port,
            "POST",
            f"/api/jobs/d425-job/clips/{clip_id}/revise",
            {"show_cards": False, "disabled_card_indices": [0]},
        )
        assert st_rev == 200
        assert captured_revise["show_cards"] is False
        assert captured_revise["disabled_card_indices"] == [0]
        assert "elapsed_s" in doc_rev

        # Cross-origin POST /export-master MUST be rejected by _local_write guard (403).
        st_bad_origin, _, _ = _http_req(
            port,
            "POST",
            f"/api/jobs/d425-job/clips/{clip_id}/export-master",
            {"resolution": "4k"},
            extra_headers={"Origin": "https://evil.example"},
        )
        assert st_bad_origin == 403

        # Null-byte filename in broll_swaps MUST be rejected with 400 (audit #14).
        st_null, _, _ = _http_req(
            port,
            "POST",
            f"/api/jobs/d425-job/clips/{clip_id}/export-master",
            {"resolution": "1080p", "broll_swaps": {"0": "alt\x00.jpg"}},
        )
        assert st_null == 400

        st_exp, doc_exp, _ = _http_req(
            port,
            "POST",
            f"/api/jobs/d425-job/clips/{clip_id}/export-master",
            {"resolution": "4k", "show_cards": True, "broll_swaps": {"0": "alt_scene.jpg"}},
        )
        assert st_exp == 200
        assert (doc_exp["width"], doc_exp["height"]) == (2160, 3840)
        assert captured_master["broll_swaps"] == {0: "alt_scene.jpg"}

        # Studio HTML includes D-425 Draft/Master + Card/B-roll UX controls cleanly.
        assert "optRenderTier" in web.DASHBOARD_HTML
        assert "editorShowCardsToggle" in web.DASHBOARD_HTML
        assert "exportMaster1080Btn" in web.DASHBOARD_HTML
        assert "exportMaster4kBtn" in web.DASHBOARD_HTML
        script_m = re.search(r"<script>(.*?)</script>", web.DASHBOARD_HTML, re.S)
        assert script_m is not None
    finally:
        server.shutdown()
        server.server_close()


def test_render_clip_seamless_audio_keeps_av_concat_frame_locked_across_fractional_spans(
    tmp_path: Path,
) -> None:
    """Live 4K regression: seamless_audio_wav must keep v=1:a=1 concat clock (no 40-88 ms drift)."""
    ffmpeg = find_ffmpeg()
    assert ffmpeg is not None
    ffprobe = ffmpeg.with_name("ffprobe.exe" if ffmpeg.suffix.lower() == ".exe" else "ffprobe")
    src = _make_synthetic_av_mp4(tmp_path / "src_frac.mp4", duration_s=5.2)

    # 6 fractional spans (623 ms = 15.575 frames -> 138 ms cumulative drift if concat uses v=1:a=0).
    spans = tuple(
        AssemblySpan(
            span_index=idx,
            source_in_ms=100 + idx * 780,
            source_out_ms=100 + idx * 780 + 623,
            duration_ms=623,
            sentences=(
                Sentence(
                    words=(
                        Word(
                            w="تاقی",
                            start_ms=100 + idx * 780,
                            end_ms=723 + idx * 780,
                            conf=0.95,
                        ),
                    ),
                    complete=True,
                ),
            ),
        )
        for idx in range(6)
    )
    total_ms = sum(sp.duration_ms for sp in spans)
    seamless_wav = assemble_seamless_dialogue_wav(
        src, spans, tmp_path / "seamless.wav", ffmpeg=ffmpeg
    )
    dummy_ass = tmp_path / "dummy.ass"
    dummy_ass.write_text("", encoding="utf-8")
    out_mp4 = tmp_path / "rendered_frac.mp4"
    clip_obj = Clip(
        clip_id="frac-sync",
        media_id="src_frac",
        media_sha256=hashlib.sha256(src.read_bytes()).hexdigest(),
        in_ms=spans[0].source_in_ms,
        out_ms=spans[0].source_in_ms + total_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(
            anchor_in_ms=spans[0].source_in_ms,
            anchor_out_ms=spans[0].source_in_ms + total_ms,
            final_in_ms=spans[0].source_in_ms,
            final_out_ms=spans[0].source_in_ms + total_ms,
            in_extended_by=None,
            out_extended_by=None,
            sentence_complete=True,
        ),
        transcript=ClipTranscript(
            raw_ckb="تاقی",
            norm_ckb="تاقی",
            en_aux=None,
            words=_make_words(["تاقی"]),
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.8,
            self_contained=True,
            meaning_fidelity=0.9,
            misleading_edit_risk=0.05,
            cultural_landing=0.7,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="تاقی",
            description_ckb="تاقی",
            crop_target="9:16",
            caption_style="kinetic_pop",
            durations=(total_ms,),
        ),
        provenance=Provenance.current(),
    )
    render_clip(
        clip_obj,
        src,
        dummy_ass,
        _FONTS_DIR,
        out_mp4,
        source_width=640,
        source_height=360,
        assembly_spans=spans,
        seamless_audio_wav=seamless_wav,
        burn_subtitles=False,
        encoder=Encoder.X264,
        ffmpeg=ffmpeg,
        fps=25.0,
        for_review=True,
        target_width=480,
        target_height=854,
    )
    assert out_mp4.is_file()
    probe_raw = subprocess.check_output(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,duration",
            "-of",
            "json",
            str(out_mp4),
        ],
        text=True,
    )
    streams = {
        s["codec_type"]: float(s["duration"]) * 1000.0 for s in json.loads(probe_raw)["streams"]
    }
    assert "video" in streams and "audio" in streams
    assert abs(streams["video"] - streams["audio"]) <= 45.0, streams
    assert abs(streams["video"] - total_ms) <= 60.0, (streams["video"], total_ms)


def test_critique_retry_after_split_repair_does_not_fail_caption_beat_bounds(
    tmp_path: Path,
) -> None:
    """Live 4K regression: split repairs grow word count; critique retries must restore beats."""
    from hawedit.v8.schema import CaptionBeat, CritiqueVerdict, DirectorScript, WordRepair

    words = _make_words(["سڵاو", "ئەمڕۆ", "کەسیباش", "زۆر", "خۆشە"], step_ms=300, gap_ms=40)
    src = tmp_path / "dummy.mp4"
    src.write_bytes(b"fake-mp4")

    class _SplitCritiqueDirector:
        def __init__(self) -> None:
            self.critique_calls = 0

        def direct_clip(
            self,
            *,
            words: Sequence[Word],
            clip_id: str,
            **_kw: Any,
        ) -> DirectorScript:
            # Split word[2] into 3 tokens -> 5 words become 7 words; beat hits last word (4 -> 6).
            return DirectorScript(
                clip_id=clip_id,
                hook_title_ckb="تاقیکردنەوە",
                word_repairs=(
                    WordRepair(
                        word_index=2,
                        original=words[2].w,
                        repaired="کەسی زۆر باش",
                        op="split",
                        reason="split merged token",
                    ),
                ),
                caption_beats=(CaptionBeat(word_indices=(4,), power_word_index=4),),
            )

        def critique_clip(
            self,
            *,
            rendered_mp4: Path,
            script: DirectorScript,
            words: Sequence[Word],
        ) -> CritiqueVerdict:
            _ = (rendered_mp4, script, words)
            self.critique_calls += 1
            if self.critique_calls == 1:
                return CritiqueVerdict(
                    approved=False,
                    score=6.0,
                    issues=("adjust moves",),
                    patch={"camera_moves": []},
                )
            return CritiqueVerdict(approved=True, score=9.5, issues=(), patch=None)

    class _StubSub:
        def render_subtitles(
            self,
            *,
            words: Sequence[Word],
            script: DirectorScript,
            clip_duration_ms: int,
            out_dir: Path,
            engine: str,
        ) -> SubtitleArtifact:
            _ = (words, clip_duration_ms, engine)
            p = out_dir / f"{script.clip_id}.ass"
            p.write_text("", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p)

    class _StubRnd:
        def render_clip_media(
            self,
            *,
            output_mp4: Path,
            **_kw: Any,
        ) -> Path:
            output_mp4.write_bytes(b"fake-out")
            return output_mp4

    director = _SplitCritiqueDirector()
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="split-critique",
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        words=words,
        out_dir=tmp_path / "out",
        config=V8CompileConfig(
            director_backend="offline",
            enable_critique=True,
            max_critique_revisions=1,
            enable_grill=False,
            enable_coherence_pass=False,
            deliverable=False,
            sub_engine="libass",
        ),
        director=director,
        subtitle_renderer=_StubSub(),
        clip_renderer=_StubRnd(),
    )
    assert director.critique_calls == 2
    assert len(res.repaired_words) == 7
    assert res.script.caption_beats == (CaptionBeat(word_indices=(6,), power_word_index=6),)


def test_stress_a_regressions_atomic_acronyms_neighbor_cps_and_one_shweni(
    tmp_path: Path,
) -> None:
    """Stress Run A regressions: atomic 'ئەی ئای', <=80 ms CPS smoothing, and '1 شوێنی'->'یەک'."""
    from hawedit.v8.tiktok_subs import measure_subtitle_readability, pace_viral_captions

    # 1. Atomic 'ئەی ئای' must never split across caption cues, and rapid >26 CPS burst next to
    #    a slow cue borrows <=80 ms slack so p95/max CPS stays <=26 without crossing hard breaks.
    words = (
        Word("حساب", 1_000, 1_260, 0.99),
        Word("کە", 1_260, 1_360, 0.99),
        Word("ئەگەر", 1_360, 1_510, 0.99),
        Word("ئەی", 1_510, 1_620, 0.99),
        Word("ئای", 1_620, 1_750, 0.99),
        Word("ئەو", 1_750, 1_960, 0.99),
        Word("بدۆزێتەوە", 1_960, 3_050, 0.99),
        Word("ئینێرجییەکە", 3_050, 3_420, 0.99),  # 11 chars in 370 ms = 29.7 CPS next to slow cue!
        Word("بچێتە", 3_420, 3_950, 0.99),
        Word("دەرەوە", 3_950, 4_650, 0.99),
    )
    paced = pace_viral_captions(words, duration_ms=4_800)
    assert not any(
        c.text.endswith(" ئەی") or c.text == "ئەی" or c.text.startswith("ئای ") for c in paced
    ), [c.text for c in paced]
    metrics = measure_subtitle_readability(paced)
    assert metrics.p95_cps <= 27.5, (metrics, [(c.text, c.end_ms - c.start_ms) for c in paced])
    en_chunk = next(c for c in paced if c.text == "ئینێرجییەکە")
    assert en_chunk.end_ms - en_chunk.start_ms >= 440  # smoothed from 370 ms (29.7 -> <=25 CPS)
    for i in range(1, len(paced)):
        assert paced[i].start_ms >= paced[i - 1].end_ms

    # 2. Hard-break isolation: neighbor-slack CPS smoothing must never cross a hard_break_ms.
    hard_paced = pace_viral_captions(words, duration_ms=4_800, hard_breaks_ms=(3_420,))
    for ch in hard_paced:
        assert not (ch.start_ms < 3_420 < ch.end_ms), ch

    # 3. '1 شوێنی' normalizes deterministically to 'یەک شوێنی'.
    s_in = (Sentence(words=_make_words(["1", "شوێنی", "بچووکەوە"]), complete=True),)
    s_out, n_fix = repair_kurdish_asr_orthography(s_in)
    assert n_fix >= 1
    assert " ".join(w.w for w in s_out[0].words) == "یەک شوێنی بچووکەوە"

    # 4. Flushed-prefix uniform gain_guard continuity in assemble_seamless_dialogue_wav on hot PCM.
    sr = 48_000
    t = np.arange(sr * 3, dtype=np.float64) / float(sr)
    # Hot 0.98-amplitude 220 Hz sine across 3 spans -> triggers true-peak gain_guard across seams.
    hot_stereo = np.stack([0.98 * np.sin(2.0 * np.pi * 220.0 * t)] * 2, axis=1)
    src_wav = _write_test_wav(tmp_path / "hot_src.wav", hot_stereo, sample_rate=sr)
    spans = tuple(
        AssemblySpan(
            span_index=k,
            source_in_ms=100 + k * 900,
            source_out_ms=100 + k * 900 + 700,
            duration_ms=700,
            sentences=(
                Sentence(
                    words=(Word("سڵاو", 100 + k * 900, 800 + k * 900, 0.99),),
                    complete=True,
                ),
            ),
        )
        for k in range(3)
    )
    out_wav = assemble_seamless_dialogue_wav(
        src_wav, spans, tmp_path / "hot_out.wav", sample_rate=sr, channels=2, room_tone_mix=0.0
    )
    with wave.open(str(out_wav), "rb") as wf:
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").reshape(-1, 2)[:, 0]
    # No giant step click anywhere at keep_start (~650 ms) or seam boundaries (~700 ms, ~1400 ms).
    max_step = float(np.max(np.abs(np.diff(pcm.astype(np.float64)))))
    assert max_step < 3_000.0, f"unexpected gain-step click in hot spliced WAV: {max_step}"


def test_pass1_and_pass2_editing_same_token_chains_editorial_revision_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stress Run B regression: Pass-1 + Pass-2 touching the same token must chain cleanly."""
    from hawedit.v8.compiler import export_v8_editorial_artifacts
    from hawedit.v8.director import DIRECTOR_SYSTEM_PROMPT
    from hawedit.v8.schema import DirectorScript, WordRepair

    # Prompt regression: Gemini must be told to emit cold_open_span_ms: null.
    assert "cold_open_span_ms: null" in DIRECTOR_SYSTEM_PROMPT

    words = _make_words(
        ["سڵاو", "ئەمڕۆ", "بەسەیرەکەی", "ستۆری", "داناوە", "بەس", "جواب", "ناداتەوە"],
        step_ms=320,
        gap_ms=40,
    )
    src = _make_synthetic_av_mp4(tmp_path / "src_chain.mp4", duration_s=3.5)

    class _Pass1Director:
        def direct_clip(self, *, words: Sequence[Word], clip_id: str, **_kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=clip_id,
                hook_title_ckb="تاقیکردنەوەی زنجیرە",
                word_repairs=(
                    WordRepair(
                        word_index=2,
                        original=words[2].w,
                        repaired="سەیرەکەی",
                        op="replace",
                        reason="pass1 trim prefix",
                    ),
                ),
            )

    # Pass-2 coherence audit splits the exact same token index 2 ('سەیرەکەی' -> 'سەیر ئەکەی').
    def _fake_coherence(repaired_in: Sequence[Word], **_kw: Any) -> tuple[WordRepair, ...]:
        assert repaired_in[2].w == "سەیرەکەی"
        return (
            WordRepair(
                word_index=2,
                original="سەیرەکەی",
                repaired="سەیر ئەکەی",
                op="split",
                reason="pass2 split verb",
            ),
        )

    class _StubSub:
        def render_subtitles(
            self,
            *,
            words: Sequence[Word],
            script: DirectorScript,
            clip_duration_ms: int,
            out_dir: Path,
            engine: str,
        ) -> SubtitleArtifact:
            _ = (words, clip_duration_ms, engine)
            p = out_dir / f"{script.clip_id}.ass"
            p.write_text("", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p)

    class _StubTracker:
        def plan_locked_crops(
            self,
            *,
            source_mp4: Path,
            clip_in_ms: int,
            clip_out_ms: int,
            shot_cuts_ms: Sequence[int] = (),
        ) -> tuple[LockedCropWindow, ...]:
            _ = (source_mp4, shot_cuts_ms)
            return (
                LockedCropWindow(
                    start_ms=0,
                    end_ms=max(1, clip_out_ms - clip_in_ms),
                    focus_x_px=320,
                    face_center_y_px=150,
                    face_height_px=90,
                    active_track_id=1,
                ),
            )

    def _fast_render_media(self: Any, **kw: Any) -> Path:
        out_p = Path(kw["output_mp4"])
        out_p.write_bytes(b"fake-out")
        return out_p

    monkeypatch.setattr(DefaultV8ClipRenderer, "render_clip_media", _fast_render_media)
    monkeypatch.setattr("hawedit.v8.editorial_polish.audit_sorani_coherence_ckb", _fake_coherence)
    monkeypatch.setattr(
        "hawedit.v8.compiler.create_director_brain", lambda *_a, **_kw: _Pass1Director()
    )
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="تاقیکردنەوەی زنجیرە",
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
        ),
    )
    out_dir = tmp_path / "out_chain"
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="chain-test",
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        words=words,
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="gemini",
            enable_critique=False,
            enable_grill=False,
            enable_coherence_pass=True,
            enable_broll=False,
            enable_mirage_qa=False,
            vlm_backend="off",
            silence_threshold_ms=0,
            deliverable=False,
            sub_engine="libass",
        ),
        subtitle_renderer=_StubSub(),
        speaker_tracker=_StubTracker(),
    )
    wj = json.loads((out_dir / "chain-test.words.json").read_text(encoding="utf-8"))
    revs = wj["revision_history"]
    assert len(revs) == 2
    assert revs[0]["repairs"][0]["original"] == "بەسەیرەکەی"
    assert revs[0]["repairs"][0]["repaired"] == "سەیرەکەی"
    assert revs[1]["repairs"][0]["original"] == "سەیرەکەی"
    assert revs[1]["repairs"][0]["repaired"] == "سەیر"
    out_plan = out_dir / "chain-test.editorial_plan.json"
    out_otio = out_dir / "chain-test.v8.otio"
    meta = export_v8_editorial_artifacts(
        director_json_path=out_dir / "chain-test.director.json",
        words_json_path=out_dir / "chain-test.words.json",
        source_mp4=src,
        out_plan_path=out_plan,
        out_otio_path=out_otio,
    )
    assert res.output_mp4.is_file()
    assert out_plan.is_file() and out_otio.is_file()
    assert meta["verification_passed"] is True and meta["roundtrip_passed"] is True

    # Stress Run B pixel-inspection regression: VS cards without ';;' ('VS:A | B') must populate
    # both VS columns instead of putting A in the title and leaving the second box empty.
    vs_two_col = parse_card_wire("VS:دەعوەتی پێشوەختە | شەڕی بەردەم کاشێر")
    assert vs_two_col.kind == "vs"
    assert vs_two_col.title == "بەراورد"
    assert vs_two_col.items == ("دەعوەتی پێشوەختە", "شەڕی بەردەم کاشێر")
    vs_titled = parse_card_wire("VS:کولتوور | ڕەزیلی ;; ئاسایی")
    assert vs_titled.kind == "vs" and vs_titled.title == "کولتوور"
    assert vs_titled.items == ("ڕەزیلی", "ئاسایی")
    vs_one = parse_card_wire("VS:تەنیا یەک دانە")
    assert vs_one.kind == "plain" and vs_one.title == "تەنیا یەک دانە"


def test_wide_structured_cards_avoid_upper_left_and_use_fullscreen_broll() -> None:
    """Stress Run C regression: wide TIMELINE/VS cards never squash into upper_left."""
    from hawedit.v8.schema import VisualInterrupt
    from hawedit.visual_saliency import solve_overlay_card_placements

    tl = VisualInterrupt(
        start_ms=10_000,
        end_ms=13_000,
        text_ckb="TIMELINE:ئیشی تازە | نووسینی پڕۆمپت ;; ڕیسێرچی کوردستان",
        position="top",
    )
    closeup_crop = LockedCropWindow(
        start_ms=0,
        end_ms=20_000,
        focus_x_px=960,
        face_center_y_px=420,
        face_height_px=420,
        active_track_id=1,
    )

    class _CloseupHandProf:
        start_ms = 0
        end_ms = 20_000
        shot_scale = "closeup"
        safe_overlay_zone = "top"

    # Without fullscreen B-roll, all 3 wide zones are occluded by closeup face+hands -> suppress
    # rather than squishing a TIMELINE rail into the 25.5% upper_left corner stamp.
    placed_no_broll, decs_no_broll = solve_overlay_card_placements(
        (tl,),
        (),
        shot_profiles=(_CloseupHandProf(),),
        locked_crops=(closeup_crop,),
        source_height=1080,
        source_width=1920,
        platform_profile="shorts",
    )
    assert placed_no_broll == ()
    assert decs_no_broll[0].action == "suppressed"
    assert "wide_structured_card_exceeds_corner_badge" in decs_no_broll[0].colliding_regions

    # Fully covered by fullscreen B-roll: hidden speaker face/hands ignored -> keeps wide top!
    placed_broll, decs_broll = solve_overlay_card_placements(
        (tl,),
        (),
        shot_profiles=(_CloseupHandProf(),),
        locked_crops=(closeup_crop,),
        source_height=1080,
        source_width=1920,
        fullscreen_broll_windows_ms=((9_500, 13_500),),
        platform_profile="shorts",
    )
    assert len(placed_broll) == 1
    assert placed_broll[0].position == "top"
    assert decs_broll[0].action == "kept"


def test_translate_sidecar_supports_gemini_backend_without_local_omni(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gemini localization translates Sorani SRT to ar/en with zero local-omni dependency."""
    from hawedit.v8.localization import translate_sidecar

    srt = tmp_path / "clip.v8.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nبۆچی ژیری دەستکرد کوردی نازانێت؟\n",
        encoding="utf-8",
    )
    seen: list[dict[str, Any]] = []

    def _fake_llm(**kw: Any) -> tuple[dict[str, Any], str]:
        seen.append(kw)
        return ({"cues": [{"id": 1, "text": "لماذا لا يعرف الذكاء الاصطناعي الكردية؟"}]}, "gemini")

    monkeypatch.setattr("hawedit.v8.localization._call_structured_llm", _fake_llm)
    out = translate_sidecar(srt, "ar", None, backend="gemini")
    assert out.is_file()
    assert "الذكاء الاصطناعي" in out.read_text(encoding="utf-8")
    assert seen and seen[0]["backend"] == "gemini"
    assert seen[0]["base_url"] is None
    assert seen[0]["gemini_thinking_budget"] == 0


def test_stress_d_regressions_srt_preserves_lead_in_and_rejects_dangling_preposition_tail() -> None:
    """Stress Run D regressions: SRT preserves chunk.start_ms lead-in; offline rejects tail 'لە'."""
    from hawedit.sentences import segment_sentences
    from hawedit.v8.compiler import V8CompileResult
    from hawedit.v8.delivery_pack import _sentences_for_v8_srt
    from hawedit.v8.episode import _ends_with_dangling

    # 1. Dangling Sorani preposition 'لە' after a pause must never mark a complete sentence/tail.
    frag_words = (
        Word("تەماتە", 0, 400, 0.95),
        Word("ئێستا", 450, 800, 0.95),
        Word("لە", 850, 1000, 0.95),
    )
    segs = segment_sentences(frag_words, pause_ms=500)
    assert segs and segs[-1].complete is False
    assert _ends_with_dangling(Sentence(words=frag_words, complete=True)) is True

    # 2. _sentences_for_v8_srt MUST preserve pace_viral_captions' chunk.start_ms pre-speech lead-in
    # so rapid 'لە یەک' (7364..7545 = 181ms) gets its 80ms lead-in (7284..7545 = 261ms, <= 23 CPS).
    words = (
        Word("بۆ", 6222, 6302, 0.92),
        Word("تەرجومە", 6623, 7004, 0.92),
        Word("بکە", 7084, 7244, 0.92),
        Word("لە", 7364, 7424, 0.92),
        Word("یەک", 7485, 7505, 0.92),
        Word("کاتە", 7545, 7805, 0.92),
        Word("تەنانەت", 7905, 8246, 0.92),
    )
    fake_res = V8CompileResult(
        clip_id="stress-d-srt",
        output_mp4=Path("out.mp4"),
        script_path=Path("out.director.json"),
        script=DirectorScript(clip_id="stress-d-srt", hook_title_ckb="تاقیکردنەوە"),
        subtitles=SubtitleArtifact(engine="skia", ass_path=Path("out.ass")),
        repaired_words=words,
        locked_crops=(),
        camera_filter="null",
        camera_jump_cuts_ms=(),
        grill_report=None,
        critique=None,
        critique_revisions=0,
        director_backend="offline",
        sub_engine="skia",
        effective_fps=25.0,
    )
    srt_sents = _sentences_for_v8_srt(fake_res, None, 9_000)
    le_yek = next(s for s in srt_sents if "لە یەک" in s.text)
    assert le_yek.end_ms - le_yek.start_ms >= 240
    assert le_yek.start_ms < 7364


def test_true_ten_phase1_sorani_bookend_closure_and_llm_snap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 1: quotatives, 1-word mid-quotes, trailing starters, and izafe heads are rejected."""
    from hawedit.v8.story_editor import (
        _BOOKEND_SNAP_SCHEMA,
        MultiCutStoryRecipe,
        WordSpan,
        _is_clean_clause_end,
        snap_story_bookends_with_llm,
    )

    # Gemini response_schema OpenAPI subset rejects 'additionalProperties' with HTTP 400.
    assert "additionalProperties" not in _BOOKEND_SNAP_SCHEMA

    # 1. Deterministic closure rules reject all 4 real PR #28 watched defects + 'بەو'.
    cases = [
        (["کە", "ئەچنە", "دەرەوە", "ئەڵێ"], False),  # quotative tail
        (["ئەڵێ", "نەبەخوا"], False),  # 1-word mid-quote after quotative
        (["ئەمە", "تەواو", "بوو", "خۆم", "جاری", "وایە"], False),  # new-sentence opener bigram
        (["من", "ماوەیەک", "زۆرە"], False),  # temporal clause opener idiom
        (["حساب", "ئەکەن", "کە", "شتێکە"], False),  # dangling relative clause tail
        (["بە", "60", "سەنتەکەش", "حسابەکەن"], True),  # ASR-fused Sorani compound verb
        (["هەموو", "و", "زۆر", "بەشی"], False),  # izafe noun head
        (["دێت", "بەو"], False),  # prepositional clitic tail
        (["لە", "کۆتاییدا", "بابەتەکە", "تەواو", "بوو"], True),  # finite verb closer
    ]
    for tokens, expected in cases:
        ws = _make_words(tokens)
        assert _is_clean_clause_end(ws, len(ws) - 1, 0) is expected, (tokens, expected)

    # 2. snap_story_bookends_with_llm trims garbled opener + trailing 'خۆم جاری وایە' with budget=0.
    story_tokens = [
        "ئەمان",
        "بەڵێ",
        "تەنیشت",
        "سەیرکە",
        "بۆچی",
        "ژیری",
        "دەستکرد",
        "لە",
        "کوردی",
        "تێناگات",
        *[f"وشە{i}" for i in range(45)],
        "ڕیسێرچێ",
        "بکا",
        "خۆم",
        "جاری",
        "وایە",
    ]
    story_words = tuple(Word(w, i * 450, i * 450 + 380, 0.95) for i, w in enumerate(story_tokens))
    recipe = MultiCutStoryRecipe(
        story_id="snap-test",
        hook_title_ckb="بۆچی ژیری دەستکرد تێناگات؟",
        keep_spans=(WordSpan(0, len(story_words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="clear hook",
        viral_score=88.0,
    )
    seen_budgets: list[int | None] = []

    def _fake_snap_llm(**kw: Any) -> tuple[dict[str, Any], str]:
        seen_budgets.append(kw.get("gemini_thinking_budget"))
        return (
            {
                "opening_start_word_idx": 4,
                "closing_end_word_idx": len(story_words) - 4,  # lands on 'بکا'
                "reason": "skip garbled intro and drop trailing opener",
            },
            "gemini",
        )

    monkeypatch.setattr("hawedit.v8.story_editor._call_structured_llm", _fake_snap_llm)
    snapped = snap_story_bookends_with_llm(
        story_words,
        recipe,
        backend="gemini",
        max_duration_ms=45_000,
        min_duration_ms=18_000,
    )
    assert seen_budgets == [0]
    assert snapped.keep_spans[0].start_word_idx == 4
    assert story_words[snapped.keep_spans[0].end_word_idx].w == "بکا"


def test_true_ten_phase2_offline_hooks_cards_and_sorani_repairs() -> None:
    """Phase 2: offline hooks reject verb fragments, cards reject weak edges, ASR repairs run."""
    from hawedit.v8.broll import _extract_clean_ckb_phrase
    from hawedit.v8.editorial_polish import repair_kurdish_spoken_numbers_and_compounds
    from hawedit.v8.episode import _ends_with_dangling
    from hawedit.v8.story_editor import _source_quote_hook

    # 1. _source_quote_hook rejects bare verb starter 'بکە خۆ لەوانەیە ئەکەم' and picks crisp quote.
    words = (
        Word("بکە", 0, 200, 0.9),
        Word("خۆ", 220, 380, 0.9),
        Word("لەوانەیە", 400, 750, 0.9),
        Word("ئەکەم", 770, 1050, 0.9),
        Word("ژیری", 1600, 1950, 0.95),
        Word("دەستکرد", 1980, 2400, 0.95),
        Word("کوردی", 2430, 2800, 0.95),
        Word("تێناگات", 2830, 3300, 0.95),
        Word("ئیتر", 3900, 4200, 0.95),
    )
    hook = _source_quote_hook("بکە خۆ لەوانەیە ئەکەم", words)
    assert not hook.startswith("بکە")
    assert hook == "ژیری دەستکرد کوردی تێناگات"

    # 2. _extract_clean_ckb_phrase refuses slicing mid-izafe ('خەڵکی خۆمان'), 'بابەتی',
    # or discourse/postverbal particles ('نموونە جگەرت وا لێ').
    izafe_words = _make_words(["بۆ", "خەڵکی", "خۆمان", "تێبگات", "بۆ", "بابەتی"])
    phrase = _extract_clean_ckb_phrase(izafe_words, 2)
    assert phrase != ["خۆمان", "تێبگات", "بۆ", "بابەتی"]
    assert not (phrase and phrase[-1] in {"بابەتی", "بۆ", "بەشی"})
    particle_words = _make_words(["بۆ", "نموونە", "جگەرت", "وا", "لێ", "بکات"])
    particle_phrase = _extract_clean_ckb_phrase(particle_words, 2)
    assert not (particle_phrase and particle_phrase[0] == "نموونە")
    assert not (particle_phrase and particle_phrase[-1] in {"لێ", "وا", "بکات"})

    # 3. _ends_with_dangling rejects quotatives, 1-word mid-quotes, trailing starters, izafe heads.
    for bad in (
        ["ئەوە", "ئەڵێ"],
        ["ئەڵێ", "نەبەخوا"],
        ["تەواو", "جاری", "وایە"],
        ["زۆر", "بەشی"],
    ):
        assert _ends_with_dangling(Sentence(words=_make_words(bad), complete=True)) is True

    # 4. Deterministic offline Sorani repairs fix real ZarPodcast ASR garbles.
    asr_words = _make_words(
        ["ئەوەی", "دیقەت", "میاوە", "ئەتوانی", "بوو", "پێشکەشکا", "ئەژیری", "دەست", "کردا"]
    )
    comp_repairs = repair_kurdish_spoken_numbers_and_compounds(asr_words)
    assert "دەستکردا" in {r.repaired for r in comp_repairs}
    ortho_sents, ortho_n = repair_kurdish_asr_orthography(
        (
            Sentence(
                words=_make_words(
                    ["ئەوەی", "دیقەت", "میاوە", "ئەتوانی", "بوو", "پێشکەشکا", "ئەژیری", "دەستکرد"]
                ),
                complete=True,
            ),
        )
    )
    assert ortho_n >= 4
    ortho_text = ortho_sents[0].text
    assert "دیقەتم یاوە" in ortho_text
    assert "ئەتوانێ بۆت پێشکەشکا" in ortho_text
    assert "ژیری دەستکرد" in ortho_text


def test_true_ten_phase3_distinct_hook_banner_layouts_skia_and_hyperframes() -> None:
    """Phase 3: all 5 presets carry distinct validated hook_layout in Skia and HyperFrames."""
    from hawedit.v8.styles import ClientStylePreset
    from hawedit.v8.tiktok_subs import _draw_hook_title

    assert get_client_style_preset("viral_gold").hook_layout == "pill_card"
    assert get_client_style_preset("crimson_punch").hook_layout == "kinetic_headline"
    assert get_client_style_preset("executive_cyan").hook_layout == "editorial_ribbon"
    assert get_client_style_preset("luxury_minimal").hook_layout == "editorial_ribbon"
    assert get_client_style_preset("broadcast_news").hook_layout == "editorial_ribbon"

    # Backwards-compatible from_dict default + invalid hook_layout rejection.
    base_dict = get_client_style_preset("executive_cyan").to_dict()
    assert ClientStylePreset.from_dict(base_dict).hook_layout == "editorial_ribbon"
    legacy = dict(base_dict)
    legacy.pop("hook_layout", None)
    assert ClientStylePreset.from_dict(legacy).hook_layout == "pill_card"
    with pytest.raises(ValueError, match="hook_layout"):
        ClientStylePreset.from_dict({**base_dict, "hook_layout": "unknown_layout"})

    # HyperFrames parity: HTML includes hook-layout-<mode> class for all 3 modes.
    for preset_name, expected_cls in (
        ("viral_gold", "hook-layout-pill_card"),
        ("executive_cyan", "hook-layout-editorial_ribbon"),
        ("crimson_punch", "hook-layout-kinetic_headline"),
    ):
        html = build_hyperframes_overlay_html(
            (),
            duration_ms=5_000,
            hook_title_ckb="بۆچی ژیری دەستکرد گرنگە؟",
            style_preset=get_client_style_preset(preset_name),
        )
        assert expected_cls in html

    # Skia pixel proof: all 3 layouts render non-blank AND visually distinct alpha masks.
    skia = pytest.importorskip("skia")
    shaper = _SkiaHarfBuzzShaper(_VAZIRMATN_TTF)
    hook_lay = shaper.layout_hook_title("بۆچی ژیری دەستکرد گرنگە؟", width=1080)
    rendered: dict[str, np.ndarray[Any, Any]] = {}
    for preset_name in ("viral_gold", "executive_cyan", "crimson_punch"):
        preset = get_client_style_preset(preset_name)
        surf = skia.Surface(1080, 600)
        canvas = surf.getCanvas()
        canvas.clear(skia.Color4f(0, 0, 0, 0))
        _draw_hook_title(skia, canvas, hook_lay, 1_000.0, preset)
        arr = np.asarray(surf.makeImageSnapshot().toarray(), dtype=np.uint8)
        assert int(arr[:, :, 3].max()) > 220
        rendered[preset_name] = arr
    assert not np.array_equal(rendered["viral_gold"], rendered["executive_cyan"])
    assert not np.array_equal(rendered["viral_gold"], rendered["crimson_punch"])
    assert not np.array_equal(rendered["executive_cyan"], rendered["crimson_punch"])


def test_true_ten_phase4_post_compile_reexports_and_canonical_srt_sentences() -> None:
    """Phase 4: compiler re-exports post_compile APIs and chunks_to_srt_sentences is canonical."""
    from hawedit.v8 import compiler, post_compile
    from hawedit.v8.tiktok_subs import chunks_to_srt_sentences, pace_viral_captions

    for name in (
        "ExportMasterResult",
        "RemuxSubsResult",
        "export_v8_editorial_artifacts",
        "remux_v8_clip_subtitles",
        "export_v8_clip_master",
        "parse_word_fix_specs",
        "_safe_social_zip_member",
    ):
        assert getattr(compiler, name) is getattr(post_compile, name)

    words = (
        Word("سڵاو", 1_000, 1_300, 0.95),
        Word("هاوڕێیان", 1_320, 1_750, 0.95),
        Word("ئەمڕۆ", 2_200, 2_500, 0.95),
        Word("باسێک", 2_520, 2_900, 0.95),
    )
    chunks = pace_viral_captions(words, duration_ms=3_500)
    sents = chunks_to_srt_sentences(chunks, words)
    assert len(sents) == len(chunks)
    assert sents[0].start_ms == chunks[0].start_ms
    assert sents[0].text == "سڵاو هاوڕێیان"
    assert sents[-1].text == "ئەمڕۆ باسێک"


def test_semi_markov_500ms_j_cut_overhang_absorbs_to_zero_intra_shot_jitter() -> None:
    """Run 1 regression: 500 ms J/L-cut overhang inside a single shot must not cause crop jitter."""
    from hawedit.v8.asd import measure_crop_stability
    from hawedit.v8.compiler import LockedCropWindow, _absorb_crop_micro_slivers

    # Exact geometry from Run 1 Shot 4: 500 ms J-cut overhang (30580..31080) + 3960 ms main shot.
    shot_windows = (
        LockedCropWindow(
            start_ms=30_580,
            end_ms=31_080,
            focus_x_px=785,
            face_center_y_px=769,
            face_height_px=266,
            active_track_id=5,
        ),
        LockedCropWindow(
            start_ms=31_080,
            end_ms=35_040,
            focus_x_px=588,
            face_center_y_px=744,
            face_height_px=270,
            active_track_id=5,
        ),
    )
    # Without handle-aware floor (300ms default), 500ms sliver survived with 198.58px RMS jitter.
    raw_jitter, _ = measure_crop_stability(shot_windows, source_height=2160)
    assert raw_jitter > 190.0

    # With handle_ms + 1 = 501 ms overhang floor, the 500 ms overhang merges cleanly -> 0.0 px.
    absorbed = _absorb_crop_micro_slivers(shot_windows, min_sliver_ms=501)
    assert len(absorbed) == 1
    assert absorbed[0].start_ms == 30_580
    assert absorbed[0].end_ms == 35_040
    assert absorbed[0].focus_x_px == 588
    fixed_jitter, _ = measure_crop_stability(absorbed, source_height=2160)
    assert fixed_jitter == 0.0
