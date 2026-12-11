"""Focused offline/mocked unit & contract tests for HawEdit V10.2 (D-394).

Covers:
1. Non-contiguous MultiCutStoryRecipe assembly + drop_ranges subtraction + gemini-4-carbon
   meaning-preservation surgical rollback.
2. 16 kHz acoustic prosody RMS-valley snapping (never clips voiced consonants) + equal-power
   quarter-sine splice crossfades in assembly.py.
3. Visual-aware shot-scale profiling, dual-speaker banter 50/50 split-screen detection,
   negative-space overlay routing, and mid-sentence jump-cut cover choreography.
4. B-roll semantic verification threshold gate (< 0.26 hard reject, >= 0.26 accept), NonCommercial
   license refusal, provenance sidecars, and fullscreen/top_pip/Ken Burns FFmpeg clauses.
"""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from hawedit.assembly import AssemblySpan, assembled_splice_filter
from hawedit.render import BRollItem, assert_asset_provenance, build_broll_overlay_clause
from hawedit.sentences import Sentence
from hawedit.silence import KURDISH_FILLER_TOKENS
from hawedit.transcripts import Word
from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame, LockedShotCrop
from hawedit.v8.broll import (
    BRollError,
    cosine_similarity,
    resolve_visual_cues_to_broll,
    verify_broll_relevance,
    write_asset_provenance,
)
from hawedit.v8.story_editor import (
    VisualCue,
    compile_story_to_assembly_spans,
    plan_episode_multicut_stories,
    snap_cut_to_rms_valley,
    verify_story_meaning_preservation,
)
from hawedit.v8.visual_aware import (
    CutCoverAction,
    ShotVisualProfile,
    VisualGroundings,
    analyze_shot_visual_profiles,
    apply_visual_groundings_to_profiles,
    choreograph_cut_covers,
    compute_two_person_split_crops,
    detect_true_camera_angle_cuts_ms,
    protect_visual_gestures_in_cuts,
)


def _make_words(tokens: list[str], *, step_ms: int = 400, gap_ms: int = 80) -> tuple[Word, ...]:
    words: list[Word] = []
    t = 1000
    for tok in tokens:
        words.append(Word(w=tok, start_ms=t, end_ms=t + step_ms, conf=0.95))
        t += step_ms + gap_ms
    return tuple(words)


def _write_test_wav(path: Path, samples: list[int], sr: int = 16_000) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def test_kurdish_filler_tokens_include_spoken_yani() -> None:
    assert "یانی" in KURDISH_FILLER_TOKENS
    assert "یانى" in KURDISH_FILLER_TOKENS
    assert "بە هەر حاڵ" in KURDISH_FILLER_TOKENS


def test_multicut_story_plan_and_meaning_preservation_surgical_restore(tmp_path: Path) -> None:
    tokens = [
        # Beat 0 (0..9): setup with filler "یانی" at idx 3 and negation "نا" at idx 6
        "لە",
        "بۆشایی",
        "ئاسماندا",
        "یانی",
        "مرۆڤ",
        "هەرگیز",
        "نا",
        "ناتوانێت",
        "بێ",
        "ئۆکسجین",
        # Boring tangent (10..24) skipped completely by multi-cut!
        *(f"وشە{i}" for i in range(15)),
        # Beat 1 (25..39): payoff & concrete stat
        "بەڵام",
        "لە",
        "ساڵی",
        "1969",
        "ئەپۆلۆ",
        "گەیشتە",
        "سەر",
        "مانگ",
        "وەڵا",
        "ئەمە",
        "مێژووی",
        "مرۆڤایەتی",
        "بە",
        "تەواوی",
        "گۆڕی",
        # Extra words (40..64) so estimated duration comfortably clears minimum
        *(f"بەردەوام{i}" for i in range(25)),
    ]
    words = _make_words(tokens, step_ms=520, gap_ms=80)

    story_payload = {
        "stories": [
            {
                "story_id": "moon-vs-mars",
                "hook_title_ckb": "مرۆڤ چۆن گەیشتە سەر مانگ؟",
                "viral_score": 0.94,
                "rationale_ckb": "چیرۆکێکی تەواوی گەیشتن بە مانگ",
                "keep_spans": [
                    {"start_word_idx": 0, "end_word_idx": 9, "role": "hook"},
                    {"start_word_idx": 25, "end_word_idx": 64, "role": "payoff"},
                ],
                "drop_ranges": [
                    {"start_word_idx": 3, "end_word_idx": 3, "kind": "filler", "reason": "یانی"},
                    {
                        "start_word_idx": 6,
                        "end_word_idx": 6,
                        "kind": "redundant_clause",
                        "reason": "risky negation drop",
                    },
                    {"start_word_idx": 33, "end_word_idx": 33, "kind": "filler", "reason": "وەڵا"},
                ],
                "visual_cues": [
                    {
                        "anchor_word_idx": 28,
                        "duration_ms": 2800,
                        "layout": "stat_card",
                        "query_en": "apollo 11 moon landing 1969",
                        "stat_hero": "1969",
                        "label_ckb": "گەیشتن بە مانگ",
                    }
                ],
            }
        ]
    }
    gemini_story_resp = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(story_payload)}]}}]}
    )

    def _plan_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert "gemini-4-carbon:generateContent" in url
        assert headers.get("x-goog-api-key") == "test-key"
        return 200, gemini_story_resp

    recipes = plan_episode_multicut_stories(
        words,
        backend="gemini",
        max_stories=2,
        min_duration_ms=20_000,
        max_duration_ms=60_000,
        api_key="test-key",
        transport=_plan_tx,
    )
    assert len(recipes) == 1
    rec = recipes[0]
    assert len(rec.keep_spans) == 2
    assert len(rec.drop_ranges) == 3

    long_words = _make_words(["وشە"] * 2250, step_ms=520, gap_ms=80)
    gemini_calls = 0

    def _counting_plan_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        nonlocal gemini_calls
        gemini_calls += 1
        return _plan_tx(url, body, headers)

    single_win_episode = plan_episode_multicut_stories(
        long_words,
        backend="gemini",
        max_stories=3,
        min_duration_ms=15_000,
        max_duration_ms=55_000,
        api_key="test-key",
        transport=_counting_plan_tx,
    )
    assert gemini_calls == 1
    assert [story.keep_spans[0].start_word_idx for story in single_win_episode] == [0]

    very_long_words = _make_words(["وشە"] * 22_500, step_ms=520, gap_ms=80)
    whole_episode = plan_episode_multicut_stories(
        very_long_words,
        backend="gemini",
        max_stories=3,
        min_duration_ms=15_000,
        max_duration_ms=55_000,
        api_key="test-key",
        transport=_plan_tx,
    )
    assert [story.keep_spans[0].start_word_idx for story in whole_episode] == [0, 10_000, 20_000]
    assert whole_episode[-1].visual_cues[0].anchor_word_idx == 20_028
    assert whole_episode[-1].drop_ranges[0].start_word_idx == 20_003

    requests = []

    def small_context(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert body is not None
        prompt = json.loads(body)["messages"][-1]["content"]
        requests.append(prompt)
        if "1200 total words" in prompt:
            return 400, '{"error": {"code": "context_length_exceeded"}}'
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(story_payload)}}]})

    resized = plan_episode_multicut_stories(
        long_words,
        backend="local-omni",
        model_id="local-test",
        max_stories=3,
        min_duration_ms=15_000,
        max_duration_ms=55_000,
        transport=small_context,
        checkpoint_dir=tmp_path / "nominations",
    )
    assert "1200 total words" in requests[0] and "600 total words" in requests[1]
    assert [story.keep_spans[0].start_word_idx for story in resized] == [0, 400, 800]
    assert "250 total words" in requests[-1]

    # After a restart, the oversized request times out; all smaller completed windows resume.
    def resumed(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert (
            body is not None and "1200 total words" in json.loads(body)["messages"][-1]["content"]
        )
        return 0, "timed out"

    assert (
        plan_episode_multicut_stories(
            long_words,
            backend="local-omni",
            model_id="local-test",
            max_stories=3,
            min_duration_ms=15_000,
            max_duration_ms=55_000,
            transport=resumed,
            checkpoint_dir=tmp_path / "nominations",
        )
        == resized
    )

    # Gemini 4 Hydrogen verifier catches drop[1] (risky negation drop) and restores ONLY drop[1].
    verify_payload = {
        "approved": False,
        "restore_drop_indices": [1],
        "reason_ckb": "لابردنی نەرێنی ماناکە دەگۆڕێت",
    }
    gemini_verify_resp = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(verify_payload)}]}}]}
    )

    def _verify_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert "gemini-4-hydrogen:generateContent" in url
        return 200, gemini_verify_resp

    hardened, vres = verify_story_meaning_preservation(
        words, rec, backend="gemini", api_key="test-key", transport=_verify_tx
    )
    assert vres.approved is False
    assert vres.restored_drop_indices == (1,)
    assert len(hardened.drop_ranges) == 2
    assert all(dr.start_word_idx in (3, 33) for dr in hardened.drop_ranges)

    compiled = compile_story_to_assembly_spans(words, hardened)
    # 2 kept beats split around 2 approved single-word filler drops => 4 contiguous AssemblySpans!
    assert len(compiled.assembly_spans) == 4
    remapped_tokens = [w.w for w in compiled.remapped_words]
    assert "یانی" not in remapped_tokens
    assert "وەڵا" not in remapped_tokens
    assert "نا" in remapped_tokens  # restored by gemini-4-hydrogen!
    assert "وشە0" not in remapped_tokens  # skipped tangent!
    assert compiled.dropped_word_count == 2
    assert compiled.word_idx_to_output_ms[28] >= 0
    assert len(compiled.semantic_cut_times_ms) >= 1


def test_acoustic_rms_valley_snapping_and_crossfade_splice(tmp_path: Path) -> None:
    sr = 16_000
    # 1.0 s audio: loud consonant tone everywhere EXCEPT a quiet valley at 485..505 ms.
    samples: list[int] = []
    for i in range(sr):
        t_ms = (i * 1000) // sr
        if 485 <= t_ms <= 505:
            samples.append(20)
        else:
            samples.append(int(12_000 * math.sin(2.0 * math.pi * 440.0 * i / sr)))
    wav_path = _write_test_wav(tmp_path / "tone.wav", samples, sr=sr)
    assert wav_path.is_file()

    snapped = snap_cut_to_rms_valley(
        samples, sr, target_ms=520, min_ms=460, max_ms=550, search_radius_ms=40
    )
    assert 485 <= snapped <= 505

    w1 = Word(w="یەکەم", start_ms=100, end_ms=450, conf=1.0)
    w2 = Word(w="دووەم", start_ms=900, end_ms=1300, conf=1.0)
    spans = (
        AssemblySpan(0, 80, 480, 400, (Sentence(words=(w1,), complete=True),)),
        AssemblySpan(1, 880, 1320, 440, (Sentence(words=(w2,), complete=True),)),
    )
    filt = assembled_splice_filter(spans, crossfade_ms=24)
    assert "curve=qsin" in filt
    assert "afade=t=out" in filt
    assert "afade=t=in" in filt
    assert "concat=n=2:v=1:a=1[v_concat][a_concat]" in filt


def test_visual_aware_banter_split_and_cut_cover_choreography() -> None:
    # Wide 2-shot (0..6000 ms) with two tracks BOTH speaking within 1.5 s -> dual_active_banter!
    detections = [
        FaceDetectionFrame(at_ms=t, track_id=1, cx=160.0, cy=140.0, w=50.0, h=55.0)
        for t in range(0, 6000, 200)
    ] + [
        FaceDetectionFrame(at_ms=t, track_id=2, cx=480.0, cy=145.0, w=50.0, h=55.0)
        for t in range(0, 6000, 200)
    ]
    scores = [
        ActiveSpeakerScore(
            at_ms=t, track_id=1, score=0.45, is_speaking=True, backend="light_asd_onnx"
        )
        for t in range(400, 2400, 200)
    ] + [
        ActiveSpeakerScore(
            at_ms=t, track_id=2, score=0.52, is_speaking=True, backend="light_asd_onnx"
        )
        for t in range(1200, 3600, 200)
    ]
    crops = (
        LockedShotCrop(
            start_ms=0,
            end_ms=6000,
            focus_x_px=1440,
            face_center_y_px=420,
            face_height_px=165,
            active_track_id=2,
        ),
    )
    profiles = analyze_shot_visual_profiles(
        detections,
        scores,
        crops,
        source_width=1920,
        source_height=1080,
        proxy_width=640,
        proxy_height=360,
    )
    assert len(profiles) == 1
    assert profiles[0].shot_scale == "wide_2shot"
    assert profiles[0].dual_active_banter is True
    assert profiles[0].split_crops is not None
    top_c, bot_c = profiles[0].split_crops
    assert top_c[0] + top_c[2] <= 1920 and top_c[1] + top_c[3] <= 1080
    assert bot_c[0] + bot_c[2] <= 1920 and bot_c[1] + bot_c[3] <= 1080

    # Direct split crop helper bounds check
    tc, bc = compute_two_person_split_crops(400, 300, 180, 1500, 320, 180, 1920, 1080)
    assert tc[2] > 0 and bc[2] > 0

    # Cut cover choreography: near B-roll cue picks B-roll; distant cut picks split/punch
    cues = (
        VisualCue(
            anchor_word_idx=5,
            duration_ms=2600,
            layout="broll_fullscreen",
            query_en="mars planet surface",
        ),
    )
    actions = choreograph_cut_covers(
        semantic_cut_times_ms=((2_200, 800), (4_800, 900)),
        shot_profiles=profiles,
        visual_cues=cues,
        word_idx_to_output_ms={5: 2_300},
        duration_ms=10_000,
    )
    assert len(actions) == 2
    assert actions[0].kind == "broll_fullscreen"
    assert actions[0].start_ms <= 2_200 <= actions[0].end_ms
    assert actions[1].kind == "split_screen"


def test_broll_semantic_gate_provenance_and_filtergraph(tmp_path: Path) -> None:
    broll_dir = tmp_path / "studio_broll"
    broll_dir.mkdir()
    img = broll_dir / "mars_red_planet.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128)
    vid = broll_dir / "rocket_launch_space.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128)

    # NonCommercial license MUST be rejected
    with pytest.raises(BRollError, match="NonCommercial"):
        write_asset_provenance(img, provider="test", license_name="CC BY-NC 4.0", query_en="mars")

    # Commercial-safe license passes render.assert_asset_provenance
    write_asset_provenance(img, provider="local", license_name="CC0 1.0", query_en="mars")
    assert_asset_provenance(img)

    # Cosine similarity gate: < 0.26 rejected, >= 0.26 accepted
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)

    call_idx = {"n": 0}

    def _low_sim_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        call_idx["n"] += 1
        vec = [1.0, 0.0, 0.0] if call_idx["n"] % 2 == 1 else [0.1, 0.99, 0.0]
        return 200, json.dumps({"embedding": {"values": vec}}).encode("utf-8")

    ok_low, sim_low = verify_broll_relevance(
        img, "mars planet", api_key="k", min_similarity=0.26, transport=_low_sim_tx
    )
    assert ok_low is False and sim_low < 0.26

    def _high_sim_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        return 200, json.dumps({"embedding": {"values": [0.8, 0.6, 0.0]}}).encode("utf-8")

    ok_hi, sim_hi = verify_broll_relevance(
        img, "mars planet", api_key="k", min_similarity=0.26, transport=_high_sim_tx
    )
    assert ok_hi is True and sim_hi >= 0.99

    # Resolve visual cues -> BRollItem (provenance-signed) + Stat Card fallback
    cues = (
        VisualCue(
            anchor_word_idx=2,
            duration_ms=2600,
            layout="broll_fullscreen",
            query_en="mars red planet",
        ),
        VisualCue(
            anchor_word_idx=8,
            duration_ms=2800,
            layout="stat_card",
            query_en="fifty years space",
            stat_hero="50 ساڵ",
            label_ckb="دوای گەیشتن بە مانگ",
        ),
    )
    b_items, stat_vis = resolve_visual_cues_to_broll(
        cues,
        {2: 4_000, 8: 12_000},
        duration_ms=30_000,
        cache_dir=tmp_path / "cache",
        broll_dir=broll_dir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=True,
        api_key="k",
        transport=_high_sim_tx,
    )
    assert len(b_items) == 1
    assert b_items[0].position == "fullscreen"
    assert b_items[0].ken_burns is True
    assert len(stat_vis) == 1
    assert stat_vis[0].text_ckb == "50 ساڵ | دوای گەیشتن بە مانگ"

    # FFmpeg filtergraph synthesis: fullscreen Ken Burns still + caption scrim + rounded top_pip
    fs_clause, next_tag = build_broll_overlay_clause(1, b_items[0], 0, "[v_cut]", fps=25.0)
    assert "zoompan=" in fs_clause
    assert "drawbox=x=0:y=1240:w=1080:h=380:color=black@0.38:t=fill" in fs_clause
    assert "overlay=x=0:y=0" in fs_clause
    assert next_tag == "[v_brolled_0]"

    pip_item = BRollItem(path=vid, start_ms=8000, duration_ms=2500, position="top_pip", width=860)
    pip_clause, _ = build_broll_overlay_clause(2, pip_item, 1, next_tag, fps=25.0)
    assert "trim=duration=2.500" in pip_clause
    assert "pad=iw+6:ih+6:3:3:color=0xFFD700@0.92" in pip_clause
    assert "geq=r='r(X,Y)'" in pip_clause
    assert "loop=loop=-1" not in pip_clause


def test_v10_3_timelens2_gesture_protection_and_cc0_music_bed(tmp_path: Path) -> None:
    from hawedit.sound_design import write_cinema_sfx_wav

    groundings = VisualGroundings(
        sv6d_lines=("subject | 2.0 | speaker gestures emphatically",),
        gesture_intervals_ms=((2_000, 4_500, "speaker gesture"),),
        models_used=("MCG-NJU/TimeLens2-4B", "MCG-NJU/VideoChat3-4B"),
    )
    closeup = ShotVisualProfile(
        start_ms=0,
        end_ms=6_000,
        shot_scale="closeup",
        track_ids=(1,),
        dual_active_banter=False,
        hand_motion_energy=0.05,
        safe_overlay_zone="chest",
    )
    upgraded = apply_visual_groundings_to_profiles((closeup,), groundings)
    assert upgraded[0].safe_overlay_zone == "top_pip"

    fs_act = CutCoverAction(
        at_ms=3_000,
        start_ms=2_500,
        end_ms=5_000,
        kind="broll_fullscreen",
        reason="cover cut",
        cue_index=0,
    )
    protected = protect_visual_gestures_in_cuts((fs_act,), groundings)
    assert protected[0].kind == "broll_pip"
    assert "TimeLens2" in protected[0].reason

    # CC0 procedural ambient music bed ducks measurably under active speech intervals
    bed_wav = write_cinema_sfx_wav(
        tmp_path / "bed.wav",
        duration_ms=4_000,
        transition_ms=(2_000,),
        pop_ms=(1_500,),
        include_hook_thump=False,
        music_mood="curious",
        speech_intervals_ms=((2_200, 3_600),),
    )
    assert bed_wav.is_file() and bed_wav.stat().st_size > 100_000
    with wave.open(str(bed_wav), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    pcm = struct.unpack(f"<{len(raw) // 2}h", raw)
    # Idle music energy (800..1300 ms) should be louder than speech-ducked energy (2600..3200 ms).
    sr = 48_000
    idle_rms = math.sqrt(sum(s * s for s in pcm[int(0.8 * sr) : int(1.3 * sr)]) / (0.5 * sr))
    duck_rms = math.sqrt(sum(s * s for s in pcm[int(2.6 * sr) : int(3.2 * sr)]) / (0.6 * sr))
    assert idle_rms > duck_rms * 1.4


def test_v10_3_episode_overgenerate_quarantines_bad_candidate_and_promotes_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hawedit.v8 import episode as ep_mod
    from hawedit.v8.compiler import (
        SubtitleArtifact,
        V8CompileError,
        V8CompileResult,
        VideoGrillReport,
    )
    from hawedit.v8.schema import DirectorScript
    from hawedit.v8.story_editor import (
        MeaningVerificationResult,
        MultiCutStoryRecipe,
        WordSpan,
    )

    src_mp4 = tmp_path / "ep.mp4"
    src_mp4.write_bytes(b"\x00" * 64)
    words = _make_words([f"وشە{i}" for i in range(60)], step_ms=400, gap_ms=50)
    transcript_json = tmp_path / "ep.transcript.json"
    transcript_json.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ]
            }
        ),
        encoding="utf-8",
    )

    recipes = (
        MultiCutStoryRecipe(
            story_id="bad-cand",
            hook_title_ckb="چیرۆکی خراپ",
            keep_spans=(WordSpan(0, 24, "hook"),),
            drop_ranges=(),
            visual_cues=(),
            rationale_ckb="cand 1",
            viral_score=0.95,
        ),
        MultiCutStoryRecipe(
            story_id="good-cand",
            hook_title_ckb="چیرۆکی سەرکەوتوو",
            keep_spans=(WordSpan(30, 59, "hook"),),
            drop_ranges=(),
            visual_cues=(),
            rationale_ckb="cand 2",
            viral_score=0.90,
        ),
    )

    monkeypatch.setattr(ep_mod, "plan_episode_multicut_stories", lambda *a, **kw: recipes)
    monkeypatch.setattr(ep_mod, "refine_story_pruning", lambda w, r, **kw: r)
    monkeypatch.setattr(
        ep_mod,
        "verify_story_meaning_preservation",
        lambda w, r, **kw: (
            r,
            MeaningVerificationResult(True, (), "ok", "gemini-4-carbon"),
        ),
    )
    monkeypatch.setattr(ep_mod, "find_ffmpeg", lambda: None)

    calls = {"n": 0}

    def _fake_compiler(**kwargs: Any) -> V8CompileResult:
        calls["n"] += 1
        out_dir = Path(kwargs["out_dir"])
        cid = str(kwargs["clip_id"])
        mp4 = out_dir / f"{cid}.v8.mp4"
        mp4.write_bytes(b"mp4-bytes")
        if calls["n"] == 1:
            raise V8CompileError("Simulated forensic grill defect on candidate 1")
        ass = out_dir / f"{cid}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        sc_path = out_dir / f"{cid}.director.json"
        script = DirectorScript(
            clip_id=cid,
            hook_title_ckb=str(kwargs.get("semantic_hook_title_ckb") or "چیرۆک"),
            word_repairs=(),
            cuts=(),
            camera_moves=(),
            caption_beats=(),
            visual_interrupts=(),
        )
        sc_path.write_text(script.to_json(), encoding="utf-8")
        intervals = tuple(
            (sp.source_in_ms, sp.source_out_ms) for sp in kwargs["semantic_assembly_spans"]
        )
        duration = sum(end - start for start, end in intervals)
        grill = VideoGrillReport(
            mp4_path=mp4,
            duration_ms=duration,
            fps=25.0,
            frame_count=round(duration / 40),
            cut_times_s=(),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
        )
        (out_dir / f"{cid}.grill.json").write_text(json.dumps(grill.to_dict()), encoding="utf-8")
        return V8CompileResult(
            clip_id=cid,
            output_mp4=mp4,
            script=script,
            script_path=sc_path,
            repaired_words=tuple(kwargs["semantic_words"]),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass, chunk_count=4),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="gemini",
            sub_engine="libass",
            grill_report=grill,
            retained_intervals_ms=intervals,
        )

    def _fake_cover(mp4: Path, out_png: Path, ts: float) -> Path:
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        return out_png

    res = ep_mod.compile_v8_episode(
        source=src_mp4,
        out_dir=tmp_path / "out",
        transcript_path=transcript_json,
        config=ep_mod.V8EpisodeConfig(
            director="gemini",
            max_clips=1,
            overgenerate_candidates=True,
            story_mode="semantic-multicut",
        ),
        clip_compiler=_fake_compiler,
        cover_extractor=_fake_cover,
    )
    assert len(res.clips) == 1
    assert res.clips[0].hook_title_ckb == "چیرۆکی سەرکەوتوو"
    assert len(res.quarantined) == 1
    assert res.quarantined[0]["story_id"] == "bad-cand"
    assert (tmp_path / "out/quarantine/cand-01-bad-cand.v8.mp4").read_bytes() == b"mp4-bytes"
    assert (tmp_path / "out" / "quarantine" / "cand-01-bad-cand.quarantine.json").is_file()


def test_v11_two_pass_cold_open_stumble_refiner_and_acoustic_tags(tmp_path: Path) -> None:
    from hawedit.v8.story_editor import (
        _format_indexed_episode_transcript,
        refine_story_pruning,
    )

    tokens = [
        # Setup with spoken stumble "پۆست پۆدکاستە" (idx 1..2)
        "ئەم",
        "پۆست",
        "پۆدکاستە",
        "باس",
        "لە",
        "نهێنی",
        "گەردوون",
        "دەکات",
        # Pause then high-energy climax words (indices 8..13) used as cold-open teaser
        "مرۆڤ",
        "پەنجا",
        "ساڵە",
        "نەگەڕاوەتەوە",
        "سەر",
        "مانگ",
        # Extra payoff words so duration comfortably passes bounds
        *(f"وردەکاری{i}" for i in range(42)),
    ]
    words: list[Word] = []
    t = 1_000
    for idx, tok in enumerate(tokens):
        if idx == 8:
            t += 1_200  # 1.2 s pause before climax
        words.append(Word(w=tok, start_ms=t, end_ms=t + 480, conf=0.95))
        t += 520

    # Write 16 kHz mono WAV with loud energy on climax (words 8..13) and quiet speech elsewhere.
    sr = 16_000
    total_s = (words[-1].end_ms // 1000) + 2
    samples = [250] * (sr * total_s)
    hi_s = int((words[8].start_ms * sr) // 1000)
    hi_e = int((words[13].end_ms * sr) // 1000)
    for i in range(hi_s, min(len(samples), hi_e)):
        samples[i] = int(14_000 * math.sin(2.0 * math.pi * 320.0 * i / sr))
    wav_path = _write_test_wav(tmp_path / "ep.wav", samples, sr=sr)

    formatted = _format_indexed_episode_transcript(words, audio_wav=wav_path)
    assert "[PAUSE:1.2s]" in formatted
    assert "[ENERGY:HIGH]" in formatted

    plan_payload = {
        "stories": [
            {
                "story_id": "cold-open-moon",
                "hook_title_ckb": "بۆچی نەگەڕاینەوە سەر مانگ؟",
                "viral_score": 0.96,
                "rationale_ckb": "تیزەری بەهێز",
                "cold_open_span": {"start_word_idx": 8, "end_word_idx": 13},
                "keep_spans": [
                    {"start_word_idx": 0, "end_word_idx": 55, "role": "hook"},
                ],
                "drop_ranges": [],
                "visual_cues": [],
            }
        ]
    }
    plan_resp = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(plan_payload)}]}}]}
    )
    recipes = plan_episode_multicut_stories(
        words,
        backend="gemini",
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=60_000,
        audio_wav=wav_path,
        api_key="k",
        transport=lambda u, b, h: (200, plan_resp),
    )
    assert len(recipes) == 1
    assert recipes[0].cold_open_span is not None
    assert recipes[0].cold_open_span.role == "cold_open"

    # Pass 2 refiner catches spoken stumble idx=1 ("پۆست" before "پۆدکاستە") + adds stat cue.
    refine_payload = {
        "hook_title_ckb": "نهێنی ٥٠ ساڵەی سەر مانگ",
        "drop_ranges": [
            {
                "start_word_idx": 1,
                "end_word_idx": 1,
                "kind": "stumble",
                "reason": "spoken false start before پۆدکاستە",
            }
        ],
        "visual_cues": [
            {
                "anchor_word_idx": 9,
                "duration_ms": 2800,
                "layout": "stat_card",
                "query_en": "50 years moon landing",
                "stat_hero": "50 ساڵ",
                "label_ckb": "بێ گەڕانەوە بۆ مانگ",
            }
        ],
    }
    refine_resp = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(refine_payload)}]}}]}
    )
    refined = refine_story_pruning(
        words,
        recipes[0],
        backend="gemini",
        api_key="k",
        transport=lambda u, b, h: (200, refine_resp),
    )
    assert refined.hook_title_ckb == "نهێنی ٥٠ ساڵەی سەر مانگ"
    assert len(refined.drop_ranges) == 1
    assert refined.drop_ranges[0].kind == "stumble"
    assert len(refined.visual_cues) == 1

    compiled = compile_story_to_assembly_spans(words, refined)
    assert compiled.assembly_spans[0].role == "cold_open"
    assert compiled.cold_open_end_ms is not None and compiled.cold_open_end_ms >= 2_500
    assert compiled.remapped_words[0].w == "مرۆڤ"
    assert "پۆست" not in [w.w for w in compiled.remapped_words]
    assert "پۆدکاستە" in [w.w for w in compiled.remapped_words]


def test_v11_dual_query_timelens2_reaction_split_director_context_and_riser(
    tmp_path: Path,
) -> None:
    from hawedit.sound_design import write_cinema_sfx_wav
    from hawedit.v8.director import GeminiVideoDirector
    from hawedit.v8.visual_aware import format_visual_groundings_for_director

    groundings = VisualGroundings(
        sv6d_lines=("subject | 3.0 | host and guest laughing in studio",),
        gesture_intervals_ms=((1_000, 2_200, "hand gesture"),),
        reaction_intervals_ms=((3_000, 5_000, "laughing broadly"),),
        models_used=("MCG-NJU/TimeLens2-4B", "MCG-NJU/VideoChat3-4B"),
    )
    wide = ShotVisualProfile(
        start_ms=0,
        end_ms=6_000,
        shot_scale="wide_2shot",
        track_ids=(1, 2),
        dual_active_banter=False,
        hand_motion_energy=0.04,
        safe_overlay_zone="top",
        split_crops=((0, 0, 960, 854), (960, 0, 960, 854)),
    )
    upgraded = apply_visual_groundings_to_profiles((wide,), groundings)
    assert upgraded[0].dual_active_banter is True

    # TimeLens2 reaction interval also downgrades overlapping fullscreen B-roll to top_pip.
    act = CutCoverAction(
        at_ms=3_500,
        start_ms=3_100,
        end_ms=5_200,
        kind="broll_fullscreen",
        reason="cut cover",
        cue_index=0,
    )
    protected = protect_visual_gestures_in_cuts((act,), groundings)
    assert protected[0].kind == "broll_pip"

    ctx_lines = format_visual_groundings_for_director(groundings, upgraded)
    assert any("VideoChat3 SV6D" in ln for ln in ctx_lines)
    assert any("TimeLens2 reaction" in ln for ln in ctx_lines)
    assert any("50/50 split-screen active" in ln for ln in ctx_lines)

    # Verify GeminiVideoDirector forwards visual_context cleanly into generateContent prompt.
    captured_prompt: dict[str, str] = {}
    dummy_proxy = tmp_path / "proxy.mp4"
    dummy_proxy.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    words = _make_words(["سڵاو", "هاوڕێیان", "ئەمڕۆ", "نهێنی", "گەردوون"], step_ms=400, gap_ms=50)
    script_json = {
        "clip_id": "c1",
        "hook_title_ckb": "نهێنی گەردوون چییە؟",
        "word_repairs": [],
        "cuts": [],
        "camera_moves": [],
        "caption_beats": [{"word_indices": [0, 1], "power_word_index": None, "accent_color": None}],
        "visual_interrupts": [],
        "cold_open_span_ms": None,
    }

    def _cap_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        captured_prompt["text"] = req["contents"][0]["parts"][1]["text"]
        return 200, json.dumps(
            {"candidates": [{"content": {"parts": [{"text": json.dumps(script_json)}]}}]}
        )

    director = GeminiVideoDirector(api_key="k", transport=_cap_tx)
    director.direct_clip(
        source_mp4=dummy_proxy,
        clip_in_ms=0,
        clip_out_ms=6_000,
        clip_id="c1",
        words=words,
        video_proxy=dummy_proxy,
        visual_context=ctx_lines,
    )
    assert "VideoChat3-4B / TimeLens2-4B" in captured_prompt["text"]
    assert "laughing broadly" in captured_prompt["text"]

    # Verify cold-open riser synthesis produces measurable rising energy right before riser_ms.
    riser_wav = write_cinema_sfx_wav(
        tmp_path / "riser.wav",
        duration_ms=5_000,
        riser_ms=(3_000,),
        include_hook_thump=False,
        music_mood="none",
    )
    with wave.open(str(riser_wav), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    pcm = struct.unpack(f"<{len(raw) // 2}h", raw)
    sr = 48_000
    quiet_rms = math.sqrt(sum(s * s for s in pcm[int(1.0 * sr) : int(1.5 * sr)]) / (0.5 * sr))
    riser_rms = math.sqrt(sum(s * s for s in pcm[int(2.7 * sr) : int(3.0 * sr)]) / (0.3 * sr))
    assert quiet_rms < 1.0
    assert riser_rms > 80.0

    # Verify LM Studio's exact input_audio schema rejection steps down cleanly from omni -> vision.
    from hawedit.v8.director import _is_input_audio_rejection

    lm_err = (
        "{\"error\":\"Invalid 'content': 'content' objects must have a 'type' field that is "
        "either 'text' or 'image_url'.\"}"
    )
    assert _is_input_audio_rejection(400, lm_err) is True


def test_v11_1_stumble_dedup_emphatic_preserve_dangling_end_and_split_seam_captions() -> None:
    from hawedit.v8.story_editor import MultiCutStoryRecipe, WordSpan
    from hawedit.v8.tiktok_subs import (
        ViralCaptionChunk,
        ViralCaptionWord,
        render_tiktok_frame_rgba,
    )

    # 1. Adjacent non-emphatic stumble ('ئەوە ئەوە') & 'بەخوا' pruned; emphatic 'زۆر زۆر' kept;
    #    dangling ending ('و ئەمانەیان') trimmed cleanly off the final beat.
    tokens = [
        "زانست",
        "زۆر",
        "زۆر",
        "گرینگە",
        "ئەوە",
        "ئەوە",
        "کێشەیە",
        "نازانم",
        "بەخوا",
        "لە",
        "خوێندنی",
        "حکوومی",
        "و",
        "ئەمانەیان",
    ]
    words = _make_words(tokens, step_ms=300, gap_ms=60)
    rec = MultiCutStoryRecipe(
        story_id="clean-end",
        hook_title_ckb="بۆچی زانست گرینگە؟",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    compiled = compile_story_to_assembly_spans(words, rec)
    out_toks = [w.w for w in compiled.remapped_words]
    assert out_toks.count("زۆر") == 2  # emphatic reduplication preserved!
    assert out_toks.count("ئەوە") == 1  # immediate stumble deduped!
    assert "بەخوا" not in out_toks
    assert "نازانم" not in out_toks
    assert out_toks[-1] == "حکوومی"  # dangling 'و ئەمانەیان' trimmed!

    # 2. Split-screen window shifts caption rendering from y=1380 up to exact center seam y=960.
    font_path = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "Vazirmatn.ttf"
    chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "زانست", 1_000, 1_800, is_power_word=False),),
        start_ms=1_000,
        end_ms=1_800,
    )
    normal_rgba = render_tiktok_frame_rgba(
        (chunk,), t_ms=1_300, font_path=font_path, y_center_px=1380
    )
    split_rgba = render_tiktok_frame_rgba(
        (chunk,),
        t_ms=1_300,
        font_path=font_path,
        y_center_px=1380,
        split_screen_windows_ms=((500, 2_500),),
    )
    row_b = 1080 * 4
    # At y=960 center seam, split_rgba has opaque caption pixels while normal_rgba is transparent.
    seam_alpha_normal = sum(normal_rgba[960 * row_b + 3 : 961 * row_b : 4])
    seam_alpha_split = sum(split_rgba[960 * row_b + 3 : 961 * row_b : 4])
    low_alpha_split = sum(split_rgba[1380 * row_b + 3 : 1381 * row_b : 4])
    assert seam_alpha_normal == 0
    assert seam_alpha_split > 10_000
    assert low_alpha_split == 0
    # Chunk straddling a split-screen start (midpoint / >=50% overlap) snaps to seam.
    straddle_chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "بەڵێ", 500, 860, is_power_word=False),),
        start_ms=500,
        end_ms=860,
    )
    straddle_rgba = render_tiktok_frame_rgba(
        (straddle_chunk,),
        t_ms=780,
        font_path=font_path,
        y_center_px=1380,
        split_screen_windows_ms=((680, 6_680),),
    )
    assert sum(straddle_rgba[960 * row_b + 3 : 961 * row_b : 4]) > 10_000
    assert sum(straddle_rgba[1380 * row_b + 3 : 1381 * row_b : 4]) == 0


def test_v11_2_local_vision_broll_gate_and_kurdish_stat_extraction(tmp_path: Path) -> None:
    from hawedit.v8.broll import (
        extract_kurdish_stat_interrupts,
        verify_broll_relevance_local,
    )

    img = tmp_path / "space_telescope.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 128)

    # 1. Local vision gate rejects book covers/text clutter even if score is high.
    def _clutter_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        verdict = {
            "relevant": True,
            "score": 0.88,
            "has_text_clutter": True,
            "reason": "Book cover with prominent English title text",
        }
        resp = {"choices": [{"message": {"content": json.dumps(verdict)}}]}
        return 200, json.dumps(resp).encode("utf-8")

    ok_clutter, sc_clutter = verify_broll_relevance_local(
        img,
        "deep space nebula stars",
        base_url="http://127.0.0.1:1234/v1",
        model_id="qwen3.8-27b-obliterated",
        transport=_clutter_tx,
    )
    assert ok_clutter is False and sc_clutter == pytest.approx(0.88)

    # 2. Clean high-relevance photograph passes local vision gate.
    def _clean_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        assert body is not None and b"image_url" in body
        verdict = {
            "relevant": True,
            "score": 0.91,
            "has_text_clutter": False,
            "reason": "Clean cinematic night sky nebula photo",
        }
        resp = {"choices": [{"message": {"content": json.dumps(verdict)}}]}
        return 200, json.dumps(resp).encode("utf-8")

    ok_clean, sc_clean = verify_broll_relevance_local(
        img,
        "deep space nebula stars",
        base_url="http://127.0.0.1:1234/v1",
        model_id="qwen3.8-27b-obliterated",
        transport=_clean_tx,
    )
    assert ok_clean is True and sc_clean == pytest.approx(0.91)

    # 3. Deterministic Sorani numeric Stat Card extraction ('سەتا 15 بۆ 20' & 'سەتا هەشتای').
    words = [
        Word("کۆمەڵگەی", 500, 900, 1.0),
        Word("کوردی", 950, 1_300, 1.0),
        Word("ڕەنگە", 4_500, 4_900, 1.0),
        Word("سەتا", 5_000, 5_300, 1.0),
        Word("15", 5_350, 5_650, 1.0),
        Word("بۆ", 5_700, 5_900, 1.0),
        Word("20", 5_950, 6_250, 1.0),
        Word("نوخبەی", 6_300, 6_700, 1.0),
        Word("زانستی", 6_750, 7_200, 1.0),
        Word("کۆمەڵگا", 7_250, 7_800, 1.0),
        Word("ئەوەی", 16_000, 16_400, 1.0),
        Word("تر", 16_450, 16_700, 1.0),
        Word("سەتا", 16_800, 17_100, 1.0),
        Word("هەشتای", 17_150, 17_600, 1.0),
        Word("ئاستی", 17_650, 18_000, 1.0),
        Word("لاوازی", 18_050, 18_500, 1.0),
        Word("زانستی", 18_550, 19_000, 1.0),
    ]
    cards = extract_kurdish_stat_interrupts(words, duration_ms=26_000)
    assert len(cards) == 2
    assert cards[0].text_ckb.startswith("15–20% | ")
    assert "نوخبەی زانستی" in cards[0].text_ckb
    assert cards[1].text_ckb.startswith("80% | ")
    assert "ئاستی لاوازی" in cards[1].text_ckb


def test_local_ranker_can_only_select_measured_source_excerpts() -> None:
    from hawedit.v8.story_editor import StoryEditorError, rank_local_source_spans

    words = _make_words(["word"] * 240, step_ms=500, gap_ms=50)
    spans = [(0, 39), (50, 89), (100, 139), (150, 189)]
    scores = [35, 87, 79, 99]

    def score(url: str, body: bytes | None, headers: Any) -> tuple[int, str]:
        assert body is not None
        request = json.loads(body)
        excerpts = json.loads(request["messages"][1]["content"])
        assert len(excerpts) <= 3
        response = {
            k: {"score": scores[int(k[4:]) - 1], "hook": "headline", "reason": "reason"}
            for k in excerpts
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(response)}}]})

    results = rank_local_source_spans(words, spans, max_stories=2, model_id="test", transport=score)
    assert [r.story_id for r in results] == ["shortlist-150-189", "shortlist-50-89"]
    assert results[0].keep_spans[0].end_word_idx == 189
    assert results[0].hook_title_ckb == "headline"
    with pytest.raises(StoryEditorError, match="every source candidate"):
        rank_local_source_spans(
            words,
            spans,
            max_stories=2,
            model_id="test",
            transport=lambda *_: (200, '{"choices":[{"message":{"content":"{}"}}]}'),
        )

    # A matched prefix inside the spoken sentence must not become a title.
    from hawedit.v8.story_editor import _source_quote_hook

    proposal = "ئێستا بۆچی ئەگەزانی لەم ماوەی"
    clause = [*proposal.split(), "ئەنترۆپیک", "چی", "کرد؟"]
    words = _make_words(clause, step_ms=400, gap_ms=25)
    assert _source_quote_hook(proposal, words) == " ".join(clause)
    assert _source_quote_hook(proposal, words[:5]) == ""

    # Keep a complete source clause even if the proposed headline is unrelated.
    other = ["ئەمڕۆ", "میوانەکە", "هاتە", "ستۆدیۆ؟"]
    source = _make_words(other, step_ms=350, gap_ms=50)
    assert _source_quote_hook("پزیشکی و فێربوون", source) == " ".join(other)
    assert _source_quote_hook("میوانەکە", source[:-1]) == ""

    # A long pause after a hanging word does not make it a usable title.
    incomplete = "واردی فیڵدی کام پیتەر بەم دە واردی"
    complete = "ڕێگەی فێربوون هەر ڕۆژ دەگۆڕێتەوە"
    tokens = _make_words(incomplete.split(), step_ms=320, gap_ms=20)
    following = [
        Word(w.w, w.start_ms + 3000, w.end_ms + 3000, w.conf)
        for w in _make_words([*complete.split(), "کۆتایی"], step_ms=320, gap_ms=20)
    ]
    final = following[-1]
    following[-1] = Word(final.w, final.start_ms + 400, final.end_ms + 400, final.conf)
    assert _source_quote_hook(incomplete, (*tokens, *following)) == complete
    # A measured source pause remains evidence after shortening the pause in the reel.
    retimed = _make_words([*complete.split(), "کۆتایی"], step_ms=320, gap_ms=20)
    assert _source_quote_hook(incomplete, (*tokens, *following), retained_words=retimed) == complete
    assert _source_quote_hook(incomplete, (*tokens, *following), retained_words=retimed[1:]) == ""

    # Continuous unpunctuated OmniASR speech (>12 words, <300ms gaps) still grounds on
    # a complete Sorani verb-closed clause verbatim in retained_words (never stopping on 'هەن').
    continuous = (
        "ڕاستە تۆ ژیری دەستکرد جێگەی هەندێ ئیشەگرێتەوە بەڵام هەن ئیشی تازە دروست ئەبێ "
        "ئیشە تازە دروست بوونەکانیش چییە داواکارێکی تۆ زۆر شتی تیایە"
    ).split()
    cont_words = _make_words(continuous, step_ms=280, gap_ms=20)
    picked = _source_quote_hook("ئیشی تازە دروست ئەبێ", cont_words, retained_words=cont_words)
    assert not picked.endswith("هەن")
    assert picked.endswith(("ئەبێ", "چییە", "تیایە"))

    # Possessive nouns ending in '-ەکەم' ('دەنگەکەم' = "my voice") are not verbs;
    # colloquial Sorani 'کرووە' qualifies while ASR '-ning' split 'ترێی نین' does not.
    asr_nin = _make_words(
        "یەکێک لە هەنە خۆشم هەنێ ترێی نین و ڕاهێنانی هەنێ دەنگەکەم".split(),
        step_ms=300,
        gap_ms=20,
    )
    payoff_offset = asr_nin[-1].end_ms + 500
    payoff_words = [
        Word(w.w, w.start_ms + payoff_offset, w.end_ms + payoff_offset, w.conf)
        for w in _make_words(
            "هەر یەکەو بۆ ئیشی خۆی ئەپلیکەیشنێکی بچووکی دروست کرووە".split(),
            step_ms=300,
            gap_ms=20,
        )
    ]
    all_r1 = (*asr_nin, *payoff_words)
    assert (
        _source_quote_hook("ئەپلیکەیشنێکی بچووکی دروست کردووە", all_r1, retained_words=all_r1)
        == "هەر یەکەو بۆ ئیشی خۆی ئەپلیکەیشنێکی بچووکی دروست کرووە"
    )

    # Adaptive PCM silence split preserves soft sentence-final speech (-37 dB in -28 dB podcast)
    # while still cutting true dead air (-70 dB).
    from hawedit.v8.story_editor import _split_span_on_pcm_silences

    sr = 1000  # 1 kHz synthetic PCM -> 1 sample per ms
    main_amp = int(32768 * (10.0 ** (-28.0 / 20.0)))
    soft_amp = int(32768 * (10.0 ** (-37.0 / 20.0)))
    pcm_samples = (
        [main_amp] * 1000  # 0..1000 ms normal speech (-28 dB)
        + [0] * 500  # 1000..1500 ms true dead air (-inf dB) -> MUST split
        + [main_amp] * 1000  # 1500..2500 ms normal speech (-28 dB)
        + [soft_amp] * 500  # 2500..3000 ms soft sentence-final word (-37 dB) -> MUST keep!
    )
    split_win = _split_span_on_pcm_silences(0, 3000, pcm_samples, sr, max_silence_ms=380)
    assert len(split_win) == 2
    assert split_win[-1][1] == 3000
    # Explicit quiet floor_db below -52 dB is never clamped upward.
    quiet_amp = int(32768 * (10.0 ** (-55.0 / 20.0)))
    quiet_pcm = [main_amp] * 1000 + [quiet_amp] * 500 + [main_amp] * 1000
    assert len(_split_span_on_pcm_silences(0, 2500, quiet_pcm, sr, floor_db=-60.0)) == 1

    # Opening filler words are trimmed from shortlist proposals when duration allows.
    from hawedit.v8.episode import _trim_opening_filler

    filler_words = _make_words(
        [
            "ئەوەیە",
            "ئاوایە",
            "دیارە",
            "عەفو",
            "خەڵکی",
            "زۆرە",
            "ئیش",
            "لەسەر",
            "زمانی",
            "کوردی",
            "ئەکات",
            "ئێستا",
            "بەردەوام",
            "پێشکەوتن",
            "هەیە",
            "لە",
            "جیهاندا",
            "ئەمڕۆ",
            "زۆر",
            "گرنگە",
        ],
        step_ms=1000,
        gap_ms=50,
    )
    trimmed_start, trimmed_end = _trim_opening_filler(
        filler_words, 0, len(filler_words) - 1, min_duration_ms=10_000
    )
    assert filler_words[trimmed_start].w == "خەڵکی"
    assert trimmed_end == len(filler_words) - 1

    # Trailing unclosed cliffhangers after 'بەڵام' are trimmed back to the finished payoff.
    cliff_words = _make_words(
        [
            *[w.w for w in filler_words[4:]],
            "دروست",
            "کرووە",
            "بەڵام",
            "لەوە",
            "موهیمترە",
            "ئەوەیە",
            "ئێستا",
        ],
        step_ms=1000,
        gap_ms=50,
    )
    c_start, c_end = _trim_opening_filler(
        cliff_words, 0, len(cliff_words) - 1, min_duration_ms=10_000
    )
    assert c_start == 0
    assert cliff_words[c_end].w == "کرووە"

    # Short clips (<18 s) still trim cliffhangers and strip dangling 'و' before 'بەڵام'.
    short_cliff = _make_words(
        [
            *[w.w for w in filler_words[4:]],
            "دروست",
            "کرووە",
            "و",
            "بەڵام",
            "لەوە",
            "ئێستا",
        ],
        step_ms=600,
        gap_ms=40,
    )
    s_start, s_end = _trim_opening_filler(
        short_cliff, 0, len(short_cliff) - 1, min_duration_ms=10_000
    )
    assert s_start == 0
    assert short_cliff[s_end].w == "کرووە"

    # Subjectless/demonstrative openings recover their prior subject clause cleanly.
    subj_words = _make_words(
        [
            "ڕاستی",
            "ئێ",
            "بینەری",
            "ئێمە",
            "لە",
            "هەموو",
            "چین",
            "و",
            "توێژەکان",
            "بینەرێکە",
            "مەغدوورە",
            *[w.w for w in filler_words[4:]],
        ],
        step_ms=600,
        gap_ms=40,
    )
    r_start, _ = _trim_opening_filler(
        subj_words, 9, len(subj_words) - 1, min_duration_ms=10_000, max_duration_ms=68_000
    )
    assert subj_words[r_start].w == "بینەری"

    # Deterministic filler + prefix/suffix stumble detector catches real Sorani slips
    # while preserving emphatic 'زۆر زۆر' and function-word pairs like 'بە بەردەوامی'.
    from hawedit.v8.story_editor import WordSpan, _detect_spoken_filler_indices

    stumble_words = _make_words(
        [
            "خەڵکی",
            "لەسەر",
            "سەر",
            "زمانی",
            "کوردی",
            "م",
            "بە",
            "بەردەوامی",
            "زۆر",
            "زۆر",
            "پێ",
            "پێشکەشی",
            "دەکەن",
        ],
        step_ms=300,
        gap_ms=40,
    )
    dropped = _detect_spoken_filler_indices(
        stumble_words, (WordSpan(0, len(stumble_words) - 1, "setup"),)
    )
    kept_tokens = [w.w for i, w in enumerate(stumble_words) if i not in dropped]
    assert kept_tokens == [
        "خەڵکی",
        "لەسەر",
        "زمانی",
        "کوردی",
        "بە",
        "بەردەوامی",
        "زۆر",
        "زۆر",
        "پێشکەشی",
        "دەکەن",
    ]

    # Late-episode assembled spans use fast -ss/-t input seeking with shifted trim bounds.
    from hawedit.assembly import assembly_seek_args
    from hawedit.sentences import Sentence

    dummy_sent = (
        Sentence(words=(Word(w="کوردی", start_ms=0, end_ms=500, conf=1.0),), complete=True),
    )
    late_spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=2_203_659,
            source_out_ms=2_206_097,
            duration_ms=2_438,
            sentences=dummy_sent,
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=2_269_665,
            source_out_ms=2_271_000,
            duration_ms=1_335,
            sentences=dummy_sent,
        ),
    )
    seek_args, seek_offset = assembly_seek_args(late_spans)
    assert seek_args == ["-ss", "2202.659", "-t", "69.341"]
    assert seek_offset == 2_202_659
    shifted = assembled_splice_filter(late_spans, crossfade_ms=24, input_offset_ms=seek_offset)
    assert "trim=start=1.000:end=3.438" in shifted
    assert "trim=start=67.006:end=68.341" in shifted
    assert assembly_seek_args(
        (
            AssemblySpan(
                span_index=0,
                source_in_ms=500,
                source_out_ms=1_500,
                duration_ms=1_000,
                sentences=dummy_sent,
            ),
        )
    ) == ([], 0)


def test_multicut_seams_weak_openers_and_cold_open_synthesis() -> None:
    """Multicut trims weak openers, seam duplicates, dangling tails, and picks a cold open."""
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        synthesize_cold_open_span,
    )

    toks = [
        "ئەوەیە",
        "ئاوایە",
        "دیارە",
        "زمانی",
        "کوردی",
        "بەردەوام",
        "پێشکەوتن",
        "و",
        "خەڵک",  # skipped between beats
        "و",
        "ئێستا",
        "هەر",
        "کەس",
        "ئەپلیکەیشنێکی",
        "تازە",
        "دروست",
        "دەکات",
        "تۆ",
    ]
    words = _make_words(toks, step_ms=420, gap_ms=30)
    recipe = MultiCutStoryRecipe(
        story_id="s-seam",
        hook_title_ckb="ئەپلیکەیشنێکی تازە دروست دەکات",
        keep_spans=(
            WordSpan(start_word_idx=0, end_word_idx=7, role="hook"),
            WordSpan(start_word_idx=9, end_word_idx=17, role="payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="complete",
        viral_score=0.9,
    )
    co = synthesize_cold_open_span(words, recipe)
    assert co is not None and co.role == "cold_open"
    assert co.start_word_idx >= 10 and co.end_word_idx <= 16
    compiled = compile_story_to_assembly_spans(words, recipe)
    out_toks = [w.w for w in compiled.remapped_words]
    assert out_toks[0] == "زمانی"
    assert out_toks[-1] == "دەکات"
    assert "و و" not in " ".join(out_toks)
    from hawedit.v8.tiktok_subs import pace_viral_captions

    co_words = _make_words(["دروست", "بۆ", "من"], step_ms=300, gap_ms=10)
    split_chunks = pace_viral_captions(
        co_words, duration_ms=co_words[-1].end_ms + 200, hard_breaks_ms=(co_words[0].end_ms,)
    )
    assert split_chunks[0].text == "دروست"
    assert split_chunks[1].text == "بۆ من"


def test_acoustic_filler_island_self_correction_and_subject_guards(tmp_path: Path) -> None:
    """Trim CTC-swallowed umm/uh, self-corrections, local content-word drops & subject cuts."""
    import wave

    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        _detect_spoken_filler_indices,
        _parse_and_validate_recipes,
        _snap_keep_spans_to_clause_bounds,
        refine_story_pruning,
    )

    # 1. Spoken false-start self-correction drops the aborted clause, keeps the correction.
    corr_words = _make_words(
        [
            "بینەرێکە",
            "زۆر",
            "زۆر",
            "شتی",
            "بینیوە",
            "یانی",
            "زۆر",
            "زۆر",
            "کەم",
            "شتی",
            "بینیوە",
            "تەواو",
        ],
        step_ms=260,
        gap_ms=40,
    )
    dropped = _detect_spoken_filler_indices(corr_words, (WordSpan(0, len(corr_words) - 1, "hook"),))
    assert {1, 2, 3, 4, 5}.issubset(dropped)
    assert {6, 7, 8, 9, 10}.isdisjoint(dropped)

    # 2. Opening subject recovery + closing verb completion.
    clause_toks = [
        "عەفو",
        "ئەوە",
        "خەڵکی",
        "زۆرە",
        "ئیش",
        "لەسەر",
        "زمانی",
        "کوردی",
        "ئەکات",
        "و",
        "بەردەوام",
        "ئێستا",
        "کۆمەڵێ",
        "کەسی",
        "ئاسایی",
        "بۆ",
        "ئیشی",
        "خۆی",
        "ئەپلیکەیشنێکی",
        "بچووکی",
        "دروست",
        "دەکات",
        "ئینجا",
    ]
    clause_words = _make_words(clause_toks, step_ms=280, gap_ms=30)
    snapped = _snap_keep_spans_to_clause_bounds(clause_words, (WordSpan(6, 20, "hook"),))
    assert snapped[0].start_word_idx == 2  # recovered 'خەڵکی زۆرە ئیش لەسەر'
    assert snapped[0].end_word_idx == 21  # completed on verb 'دەکات'

    # 3. Local refiner protects standalone noun 'بینەرەی' while allowing 'پۆست' slip.
    ref_words = _make_words(
        [
            "ئەم",
            "پۆست",
            "پۆدکاستە",
            "بۆ",
            "ئەو",
            "بینەرەی",
            "بە",
            "پلەی",
            "یەکەم",
            "زانیاری",
            "دروست",
            "پێشکەش",
            "دەکات",
        ],
        step_ms=300,
        gap_ms=20,
    )
    base_rec = MultiCutStoryRecipe(
        story_id="s-ref",
        hook_title_ckb="پێشکەش دەکات",
        keep_spans=(WordSpan(0, len(ref_words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    fake_ref_resp = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "hook_title_ckb": "پێشکەش دەکات",
                                "cold_open_start_word_idx": -1,
                                "cold_open_end_word_idx": -1,
                                "drop_ranges": [
                                    {
                                        "start_word_idx": 1,
                                        "end_word_idx": 1,
                                        "kind": "stumble",
                                        "reason": "slip",
                                    },
                                    {
                                        "start_word_idx": 5,
                                        "end_word_idx": 5,
                                        "kind": "filler",
                                        "reason": "bad",
                                    },
                                ],
                                "visual_cues": [],
                            }
                        )
                    }
                }
            ]
        }
    )
    refined = refine_story_pruning(
        ref_words,
        base_rec,
        backend="local-omni",
        model_id="test-model",
        transport=lambda *_: (200, fake_ref_resp),
    )
    ref_dropped = {dr.start_word_idx for dr in refined.drop_ranges}
    assert 1 in ref_dropped  # 'پۆست' slip allowed
    assert 5 not in ref_dropped  # 'بینەرەی' content noun protected!

    # 4. Touching spans (gap <= 2 words) merge into 1 honest beat.
    long_toks = ["کوردی"] * 80
    long_w = _make_words(long_toks, step_ms=420, gap_ms=30)
    merged_recs = _parse_and_validate_recipes(
        {
            "stories": [
                {
                    "story_id": "s-touch",
                    "hook_title_ckb": "کوردی",
                    "viral_score": 0.85,
                    "rationale_ckb": "test",
                    "keep_spans": [
                        {"start_word_idx": 0, "end_word_idx": 29, "role": "hook"},
                        {"start_word_idx": 31, "end_word_idx": 65, "role": "payoff"},
                    ],
                    "drop_ranges": [],
                    "visual_cues": [],
                }
            ]
        },
        long_w,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=45_000,
    )
    assert len(merged_recs[0].keep_spans) == 1

    # 5. Acoustic island trimmer drops 480ms swallowed voiced 'ئاااا' after 40ms dropped 'ئا'.
    sr = 1000
    wav_path = tmp_path / "hesit.wav"
    loud = int(32768 * 0.25)
    # 0..300ms 'بەڵام', 300..340ms 'ئا' (dropped), 340..1740ms 'لەوە':
    # 340..540 silence, 540..1020 swallowed 'ئاااا', 1020..1220 silence, 1220..1620 real 'لەوە'.
    pcm = (
        [loud] * 300
        + [loud] * 40
        + [0] * 200
        + [loud] * 480
        + [0] * 200
        + [loud] * 400
        + [0] * 120
        + [loud] * 300
        + [loud] * 300
    )
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"".join(int(s).to_bytes(2, "little", signed=True) for s in pcm))
    hesit_words = (
        Word("بەڵام", 0, 300, 1.0),
        Word("ئا", 300, 340, 1.0),
        Word("لەوە", 340, 1740, 1.0),
        Word("موهیمترە", 1740, 2040, 1.0),
        Word("ئێستا", 2040, 2340, 1.0),
    )
    hesit_rec = MultiCutStoryRecipe(
        story_id="s-hesit",
        hook_title_ckb="لەوە موهیمترە",
        keep_spans=(WordSpan(0, 4, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    comp = compile_story_to_assembly_spans(hesit_words, hesit_rec, audio_wav=wav_path)
    # Span starting 'لەوە' must skip the 540..1020ms swallowed 'ئاااا' and start near 1200ms!
    assert comp.assembly_spans[-1].source_in_ms >= 1150

    # 6. Cold-open synthesis rejects mid-clause noun endings ('ژیری') & requires verb-closed clause.
    from hawedit.v8.story_editor import synthesize_cold_open_span

    broken_co_words = _make_words(
        [
            "زمانی",
            "کوردی",
            "زۆر",
            "گرنگە",
            "لەبەر",
            "ئەوەی",
            "ڕاستە",
            "تۆ",
            "ژیری",
            "دەستکرد",
            "هەیە",
        ],
        step_ms=520,
        gap_ms=30,
    )
    broken_rec = MultiCutStoryRecipe(
        story_id="s-co-guard",
        hook_title_ckb="زمانی کوردی گرنگە",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, 9, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert synthesize_cold_open_span(broken_co_words, broken_rec) is None

    # 7. Backward trim-to-last-verb when no closing verb finishes within the next 10 words.
    tail_words = _make_words(
        [
            "ئەمڕۆ",
            "ئەپلیکەیشن",
            "دروست",
            "دەکات",
            "کە",
            "خەڵکی",
            "ئاسایی",
            "لە",
            "شارەکان",
            "بۆ",
            "کاری",
            "خۆیان",
            "بەکاری",
            "دەکەن",
            "لە",
            "هەولێر",
            "سلێمانی",
            "چ",
            "خەڵک",
            "بە",
            "دوو",
        ],
        step_ms=260,
        gap_ms=20,
    )
    trimmed_end = _snap_keep_spans_to_clause_bounds(tail_words, (WordSpan(0, 20, "hook"),))
    assert trimmed_end[0].end_word_idx == 13

    # 8. PCM end-of-word release tracer prevents clipping final syllables after tight CTC spikes.
    from hawedit.v8.story_editor import _extend_end_to_pcm_release
    from hawedit.v8.tiktok_subs import build_viral_tiktok_ass

    # Speech stays active for 220ms past word_end_ms=500, then drops to silence.
    rel_pcm = [loud] * 720 + [0] * 400
    rel_end = _extend_end_to_pcm_release(rel_pcm, 1000, 500, max_end_ms=920, release_pad_ms=120)
    assert 800 <= rel_end <= 920
    ass_sample = build_viral_tiktok_ass([], clip_duration_ms=2000)
    assert "Style: Default,Vazirmatn,114," in ass_sample

    # 9. Unclosed 'ئەگەر ... هەبێتن' conditional trims back; cold-open prefers climax over 'بەڵێ';
    #    paired Stat Cards filter filler words and Sorani orthography fixes common ASR typos.
    from hawedit.caption_polish import repair_kurdish_asr_orthography
    from hawedit.v8.broll import extract_kurdish_stat_interrupts
    from hawedit.v8.episode import _trim_opening_filler

    cond_words = _make_words(
        [
            "بینەری",
            "ئێمە",
            "مەغدوورە",
            "کەمترین",
            "بابەتی",
            "زانستی",
            "هەیە",
            "بۆیە",
            "دەبێ",
            "زانیاری",
            "بگەیەنم",
            "و",
            "بە",
            "پلەی",
            "دووەمیش",
            "غەدری",
            "لێنەکەم",
            "غەدرکردن",
            "چی",
            "تۆ",
            "چۆن",
            "ئەگەر",
            "هاوڕێیەکت",
            "هەبێتن",
        ],
        step_ms=420,
        gap_ms=40,
    )
    _, trim_e = _trim_opening_filler(cond_words, 0, len(cond_words) - 1, min_duration_ms=5_000)
    assert cond_words[trim_e].w != "هەبێتن"
    snapped_cond = _snap_keep_spans_to_clause_bounds(
        cond_words, (WordSpan(0, len(cond_words) - 1, "setup"),)
    )
    assert cond_words[snapped_cond[0].end_word_idx].w == "لێنەکەم"

    climax_words = _make_words(
        [
            "کۆمەڵگەی",
            "کوردی",
            "دابەش",
            "دەبێتن",
            "بەشێکیان",
            "بەڵێ",
            "قبووڵی",
            "ناکەن",
            "چونکە",
            "ئەگەر",
            "قبووڵی",
            "نەکەین",
            "کارەساتە",
            "بۆ",
            "کۆمەڵگاکەمان",
        ],
        step_ms=450,
        gap_ms=40,
    )
    climax_rec = MultiCutStoryRecipe(
        story_id="s-climax",
        hook_title_ckb="کارەساتە بۆ کۆمەڵگاکەمان",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, 14, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.95,
    )
    best_co = synthesize_cold_open_span(climax_words, climax_rec)
    assert best_co is not None
    co_txt = " ".join(
        climax_words[k].w for k in range(best_co.start_word_idx, best_co.end_word_idx + 1)
    )
    assert "بەڵێ" not in co_txt
    assert "کارەساتە" in co_txt

    stat_words = _make_words(
        [
            "مقدمه",
            "یەک",
            "دوو",
            "سێ",
            "چوار",
            "پێنج",
            "شەش",
            "حەوت",
            "هەشت",
            "سەتا",
            "15",
            "بۆ",
            "20",
            "ی",
            "کۆمەڵگا",
            "کەمە",
            "زۆر",
            "ئەوەی",
            "تر",
            "سەتا",
            "هەشتای",
            "دەمێنێتەوە",
            "پێچەوانەوە",
            "ئاستێکی",
            "خراپە",
            "کۆتایی",
            "دەق",
            "تەواو",
            "بوو",
            "بەڵێ",
        ],
        step_ms=450,
        gap_ms=100,
    )
    stats = extract_kurdish_stat_interrupts(
        stat_words, duration_ms=stat_words[-1].end_ms + 3_000, min_spacing_ms=5_000
    )
    assert len(stats) == 2
    assert stats[0].text_ckb.startswith("15–20% |")
    assert "کەمە" not in stats[0].text_ckb
    assert stats[1].text_ckb.startswith("80% |")
    assert "دەمێنێتەوە" not in stats[1].text_ckb

    repaired_s, _ = repair_kurdish_asr_orthography(
        [Sentence(words=_make_words(["نخوبەکە", "فیزیایەکان", "دڵخۆشیە"]), complete=True)]
    )
    assert [w.w for w in repaired_s[0].words] == ["نوخبەکە", "فیزیاییەکان", "دڵخۆشییە"]


def test_r2_cold_open_subject_closure_hook_alignment_and_trailing_orphan_trim() -> None:
    """R2-4: cold-open rejects null-subject/anaphoric fragments and trims stray stubs."""
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        _cold_open_subject_closure_ok,
        _extract_story_subject_stems,
        _trim_cold_open_trailing_orphan,
        synthesize_cold_open_span,
    )

    words: list[Word] = []
    # Index 0: CTC-smeared stray leading interjection stub at start of beat 0.
    words.append(Word(w="سەیرە", start_ms=1_000, end_ms=2_350, conf=0.92))
    t = 2_430
    body_intro = [
        "ئەگەر",
        "تۆ",
        "لە",
        "بازاڕ",
        "ئامێرێک",
        "بکڕیت",
        "ئێستا",
        "هەموو",
        "شتێک",
        "گۆڕاوە",
        "بەڕاستی",
    ]
    for tok in body_intro:
        words.append(Word(w=tok, start_ms=t, end_ms=t + 360, conf=0.95))
        t += 420

    # Beat 1: null-subject 3sg '-ەوە' light-verb fragment (indices 12..19).
    t += 850
    null_subj_1_start = len(words)
    for tok in ["تەنک", "ئەبێتەوە", "تا", "وای", "لێت", "ئەبێت", "لە", "بەردەست"]:
        words.append(Word(w=tok, start_ms=t, end_ms=t + 360, conf=0.95))
        t += 420
    null_subj_1_end = len(words) - 1

    # Null-subject 3sg light-verb + unresolved anaphoric clitic (exact R2 bug, indices 20..26).
    t += 900
    null_subj_2_start = len(words)
    for tok in ["پەیوەندی", "ئەکا", "بە", "کڵاودەوە", "پێویستە", "پێوەی", "نییە"]:
        words.append(Word(w=tok, start_ms=t, end_ms=t + 360, conf=0.95))
        t += 420
    null_subj_2_end = len(words) - 1

    # Self-contained hook sentence with definite subject, internal stutter, and ASR-split verb.
    t += 850
    hook_sent_start = len(words)
    for tok in ["کۆمپیوتەرەکە", "پارچەی", "کاغەزە", "وەکو", "پارچەی", "کاغەزە", "ئەی", "کڕیت"]:
        words.append(Word(w=tok, start_ms=t, end_ms=t + 360, conf=0.95))
        t += 420
    hook_sent_end = len(words) - 1

    # Trailing pause-isolated orphan interjection (indices 35..36).
    t += 520
    words.append(Word(w="سەیرە", start_ms=t, end_ms=t + 400, conf=0.95))
    trailing_orphan_idx = len(words) - 1

    # Unresolved leading demonstrative referent sentence for direct closure check.
    t += 700
    ref_start = len(words)
    for tok in ["ئەوە", "زۆر", "باشە", "بۆ", "هەمووان", "دەبێت"]:
        words.append(Word(w=tok, start_ms=t, end_ms=t + 360, conf=0.95))
        t += 420
    ref_end = len(words) - 1

    recipe = MultiCutStoryRecipe(
        story_id="r2-paper-pc",
        hook_title_ckb="کۆمپیوتەری وەک پارچە کاغەز!",
        keep_spans=(
            WordSpan(0, 11, "hook"),
            WordSpan(null_subj_1_start, trailing_orphan_idx, "payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.94,
    )
    hook_stems, body_stems = _extract_story_subject_stems(
        recipe.hook_title_ckb, words, recipe.keep_spans
    )

    ok_null1, _ = _cold_open_subject_closure_ok(
        words, null_subj_1_start, null_subj_1_end, hook_stems, body_stems
    )
    ok_null2, _ = _cold_open_subject_closure_ok(
        words, null_subj_2_start, null_subj_2_end, hook_stems, body_stems
    )
    ok_ref, _ = _cold_open_subject_closure_ok(words, ref_start, ref_end, hook_stems, body_stems)
    ok_good, bonus_good = _cold_open_subject_closure_ok(
        words, hook_sent_start, hook_sent_end, hook_stems, body_stems
    )
    assert ok_null1 is False
    assert ok_null2 is False
    assert ok_ref is False
    assert ok_good is True
    assert bonus_good > 0

    assert (
        _trim_cold_open_trailing_orphan(words, hook_sent_start, trailing_orphan_idx)
        == hook_sent_end
    )

    best_co = synthesize_cold_open_span(words, recipe)
    assert best_co is not None
    assert best_co.start_word_idx == hook_sent_start
    assert best_co.end_word_idx == hook_sent_end

    recipe_with_co = MultiCutStoryRecipe(
        story_id=recipe.story_id,
        hook_title_ckb=recipe.hook_title_ckb,
        keep_spans=recipe.keep_spans,
        drop_ranges=recipe.drop_ranges,
        visual_cues=recipe.visual_cues,
        rationale_ckb=recipe.rationale_ckb,
        viral_score=recipe.viral_score,
        cold_open_span=best_co,
    )
    comp = compile_story_to_assembly_spans(words, recipe_with_co, auto_prune_fillers=True)
    remapped_tokens = [w.w for w in comp.remapped_words]
    # Cold open splits cleanly around the internal stutter ("پارچەی کاغەزە وەکو") with synced subs.
    assert remapped_tokens[:5] == ["کۆمپیوتەرەکە", "پارچەی", "کاغەزە", "ئەی", "کڕیت"]
    # Stray leading "سەیرە" stub at beat 0 must not leak immediately after the cold open.
    assert remapped_tokens[5] == "ئەگەر"
    assert "سەیرە" not in remapped_tokens[:7]


def test_r2_refine_and_compile_protect_visual_cue_stat_anchor_clause() -> None:
    """R2-4: Pass-2 refinement and auto-filler pruning preserve nominated visual_cues clauses."""
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        refine_story_pruning,
    )

    tokens = [
        "کۆمپیوتەری",
        "داهاتوو",
        "زۆر",
        "جیاوازە",
        "لە",
        "ئەمڕۆ",
        "یەعنی",
        "خەڵک",
        "بە",
        "ئاسانی",
        "ئەتوانن",
        "هەموو",
        "کارەکانیان",
        "بە",
        "کڵاود",
        "بکەن",
        "پەیوەندی",
        "ئەکا",
        "بە",
        "کڵاودەوە",
        "پێویستە",
        "پێوەی",
        "نییە",
        "لەوانەیە",
        "بۆ",
        "بڵێم",
        "بە",
        "1",
        "دۆلار",
        "دوانی",
        "بە",
        "2",
        "سەو",
        "پەنجا",
        "دوانی",
        "کۆمپیوتەرێک",
        "ئەکڕیت",
        "لە",
        "بازاڕدا",
    ]
    words = _make_words(tokens, step_ms=340, gap_ms=60)
    idx_filler = tokens.index("یەعنی")
    idx_null_start = tokens.index("پەیوەندی")
    idx_null_end = tokens.index("نییە")
    idx_stat = tokens.index("1")

    stat_cue = VisualCue(
        anchor_word_idx=idx_stat,
        duration_ms=2_800,
        layout="stat_card",
        query_en="one dollar microchip price tag",
        stat_hero="$1",
        label_ckb="نرخی کۆمپیوتەر",
    )
    recipe = MultiCutStoryRecipe(
        story_id="r2-stat-protect",
        hook_title_ckb="کۆمپیوتەر بە یەک دۆلار!",
        keep_spans=(WordSpan(0, len(words) - 1, "setup"),),
        drop_ranges=(),
        visual_cues=(stat_cue,),
        rationale_ckb="test",
        viral_score=0.92,
    )

    captured_prompts: list[str] = []

    def _fake_gemini_transport(
        _url: str, body: bytes | None, _headers: dict[str, str] | Any
    ) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        captured_prompts.append(str(req["contents"][0]["parts"][0]["text"]))
        resp = {
            "drop_ranges": [
                {
                    "start_word_idx": idx_filler,
                    "end_word_idx": idx_filler,
                    "kind": "filler",
                    "reason": "verbal crutch",
                },
                {
                    "start_word_idx": idx_stat - 3,
                    "end_word_idx": idx_stat + 2,
                    "kind": "redundant_clause",
                    "reason": "false-start near $1 stat",
                },
            ],
            "visual_cues": [
                {
                    "anchor_word_idx": 14,
                    "duration_ms": 2_600,
                    "layout": "broll_pip",
                    "query_en": "cloud data center servers",
                    "stat_hero": "",
                    "label_ckb": "کڵاود",
                }
            ],
            "hook_title_ckb": "کۆمپیوتەر بە یەک دۆلار!",
            "cold_open_start_word_idx": idx_null_start,
            "cold_open_end_word_idx": idx_null_end,
        }
        return (
            200,
            json.dumps(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(resp)}]}}]},
                ensure_ascii=False,
            ),
        )

    refined = refine_story_pruning(
        words,
        recipe,
        backend="gemini",
        api_key="test-key",
        transport=_fake_gemini_transport,
    )

    assert len(captured_prompts) == 1
    assert "Protected Pass-1 visual_cues anchors" in captured_prompts[0]
    assert f"anchor {idx_stat}" in captured_prompts[0]
    assert "$1" in captured_prompts[0]

    # Destructive drop overlapping the $1 stat anchor was rejected; filler drop was accepted.
    assert any(
        dr.start_word_idx == idx_filler and dr.end_word_idx == idx_filler
        for dr in refined.drop_ranges
    )
    assert all(not (dr.start_word_idx <= idx_stat <= dr.end_word_idx) for dr in refined.drop_ranges)
    # Pass-1 stat_card survived refinement alongside the Pass-2 broll_pip cue.
    assert any(
        vc.layout == "stat_card" and vc.anchor_word_idx == idx_stat and vc.stat_hero == "$1"
        for vc in refined.visual_cues
    )
    # Subject-less Pass-2 cold-open candidate was rejected.
    assert refined.cold_open_span is None

    # Compiling with auto_prune_fillers=True must NOT wipe "بە 1 دۆلار" via false-start matching.
    comp = compile_story_to_assembly_spans(words, refined, auto_prune_fillers=True)
    assert idx_stat in comp.original_to_output_word_idx
    out_idx = comp.original_to_output_word_idx[idx_stat]
    assert comp.remapped_words[out_idx].w == "1"
    window_toks = [w.w for w in comp.remapped_words[max(0, out_idx - 1) : out_idx + 2]]
    assert window_toks == ["بە", "1", "دۆلار"]


def test_r3_story_context_graph_fresh_subprocess_import_no_circular_import() -> None:
    """R3-1: importing hawedit.story_context_graph in a fresh Python process must succeed."""
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-c", "import hawedit.story_context_graph"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Circular import regression:\n{proc.stderr}"


def test_d414_cold_open_excludes_internal_dropped_fillers() -> None:
    """D-414 #334 Bug 3: internal dropped fillers ('یانی') must not mask subject-less 3sg verbs."""
    from hawedit.v8.story_editor import (
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        _cold_open_subject_closure_ok,
        _extract_story_subject_stems,
        _trim_cold_open_trailing_orphan,
        refine_story_pruning,
        synthesize_cold_open_span,
    )

    words = [
        Word("ئەگەر", 1_000, 1_350, 0.95),
        Word("سەیری", 1_380, 1_750, 0.95),
        Word("تەکنەلۆژیا", 1_780, 2_250, 0.95),
        Word("بکەین.", 2_280, 2_750, 0.95),
        Word("پەیوەندی", 10_000, 10_500, 0.95),
        Word("یانی", 10_520, 10_800, 0.95),
        Word("ئەکا", 10_820, 11_250, 0.95),
        Word("بە", 11_270, 11_450, 0.95),
        Word("کڵاودەوە", 11_470, 12_050, 0.95),
        Word("ڕاستەوخۆ", 12_070, 12_600, 0.95),
        Word("دەگەڕێتەوە.", 12_620, 13_150, 0.95),
        Word("یانی", 13_170, 13_420, 0.95),
        Word("سەیرە", 13_440, 13_800, 0.95),
    ]
    recipe = MultiCutStoryRecipe(
        story_id="d414-repro3",
        hook_title_ckb="کۆمپیوتەر بە یەک دۆلار!",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, 10, "payoff")),
        drop_ranges=(DropRange(5, 5, "filler", "crutch"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.92,
    )
    hook_stems, body_stems = _extract_story_subject_stems(
        recipe.hook_title_ckb, words, recipe.keep_spans
    )
    ok, _ = _cold_open_subject_closure_ok(
        words, 4, 10, hook_stems, body_stems, dropped=frozenset({5})
    )
    assert ok is False
    assert synthesize_cold_open_span(words, recipe) is None

    # Trailing tacked-on interjection after a dropped filler is trimmed cleanly back to closer.
    assert _trim_cold_open_trailing_orphan(words, 4, 12, dropped=frozenset({5, 11})) == 10

    # refine_story_pruning also rejects both existing and newly proposed cold_open_span when
    # internal dropped filler 'یانی' exposes subject-less 'پەیوەندی ئەکا ...'.
    long_filler = [Word(f"شتێک{i}", 20_000 + i * 400, 20_350 + i * 400, 0.95) for i in range(12)]
    full_words = [*words, *long_filler]
    rec_with_co = MultiCutStoryRecipe(
        story_id="d414-repro3-ref",
        hook_title_ckb="کۆمپیوتەر بە یەک دۆلار!",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, 10, "payoff"), WordSpan(13, 24, "payoff")),
        drop_ranges=(DropRange(5, 5, "filler", "crutch"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.92,
        cold_open_span=WordSpan(4, 10, "cold_open"),
    )
    fake_resp = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "drop_ranges": [
                                            {
                                                "start_word_idx": 5,
                                                "end_word_idx": 5,
                                                "kind": "filler",
                                                "reason": "crutch",
                                            }
                                        ],
                                        "visual_cues": [],
                                        "hook_title_ckb": "کۆمپیوتەر بە یەک دۆلار!",
                                        "cold_open_start_word_idx": 4,
                                        "cold_open_end_word_idx": 10,
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        },
        ensure_ascii=False,
    )
    refined = refine_story_pruning(
        full_words,
        rec_with_co,
        backend="gemini",
        api_key="test-key",
        transport=lambda *_a, **_k: (200, fake_resp),
    )
    assert refined.cold_open_span is None


def test_d415_micro_drop_protection_all_backends_and_splice_density_budget() -> None:
    """D-415: micro-drop syntax protection applies on BOTH gemini & local-omni + splice budget."""
    from hawedit.v8.story_editor import (
        STORY_REFINER_SYSTEM_PROMPT,
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        _apply_splice_density_budget,
        refine_story_pruning,
    )

    assert "SPLICE RESTRAINT (D-415)" in STORY_REFINER_SYSTEM_PROMPT
    assert "COLD-OPEN RELEVANCE" in STORY_REFINER_SYSTEM_PROMPT

    # Build a 35-word beat (~17.5 s):
    # - idx 2: 'یانی' (filler -> allowed)
    # - idx 5: 'دەگۆڕێت' (Sorani clause-closing verb right after object 'ژیانت' -> REJECTED)
    # - idx 9..10: 'ماڵەوە کار' right after 'لە' at idx 8 -> exposes dangling 'لە' -> REJECTED
    tokens = [
        "ئەم",
        "تەکنەلۆژیایە",
        "یانی",
        "بەتەواوی",
        "ژیانت",
        "دەگۆڕێت",
        "کاتێک",
        "ئێمە",
        "لە",
        "ماڵەوە",
        "کار",
        "دەکەین",
        *(f"وشەی{i}" for i in range(22)),
        "باشە.",
    ]
    words = _make_words(tokens, step_ms=420, gap_ms=80)
    base_recipe = MultiCutStoryRecipe(
        story_id="d415-micro-drop",
        hook_title_ckb="تەکنەلۆژیا ژیانت دەگۆڕێت",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    proposed = {
        "hook_title_ckb": "تەکنەلۆژیا ژیانت دەگۆڕێت",
        "drop_ranges": [
            {"start_word_idx": 2, "end_word_idx": 2, "kind": "filler", "reason": "یانی"},
            {"start_word_idx": 5, "end_word_idx": 5, "kind": "redundant_clause", "reason": "verb"},
            {
                "start_word_idx": 9,
                "end_word_idx": 10,
                "kind": "redundant_clause",
                "reason": "dangling لە",
            },
        ],
        "visual_cues": [],
        "cold_open_start_word_idx": -1,
        "cold_open_end_word_idx": -1,
    }
    gem_resp = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(proposed)}]}}]}
    )
    loc_resp = json.dumps({"choices": [{"message": {"content": json.dumps(proposed)}}]})

    gem_ref = refine_story_pruning(
        words,
        base_recipe,
        backend="gemini",
        api_key="test-key",
        transport=lambda *_a, **_k: (200, gem_resp),
    )
    loc_ref = refine_story_pruning(
        words,
        base_recipe,
        backend="local-omni",
        model_id="local-test",
        transport=lambda *_a, **_k: (200, loc_resp),
    )
    assert [(d.start_word_idx, d.end_word_idx) for d in gem_ref.drop_ranges] == [(2, 2)]
    assert [(d.start_word_idx, d.end_word_idx) for d in loc_ref.drop_ranges] == [(2, 2)]

    # Adversarial check (#353): ZERO nearby filler drops to mask _micro_drop_allowed — verify
    # mid-clause finite verbs ('دەگۆڕێت', 'لادەبات', 'دەشکێنێت', 'تێدەپەڕێنێت', 'شکاند', 'لابەن')
    # and 2-word preverb+verb ('لێ لابا') after 'ڕێگرییەکانی' / 'ڕێگریەکانی' are BOTH rejected
    # in refine_story_pruning (gemini & local-omni) AND restored in verify!
    approve_ok = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "approved": True,
                                        "restore_drop_indices": [],
                                        "reason_ckb": "ok",
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
    )
    for obj_tok in ("ڕێگرییەکانی", "ڕێگریەکانی", "بەربەستێک"):
        for verb_phrase in (
            ("دەگۆڕێت",),
            ("لادەبات",),
            ("دەشکێنێت",),
            ("تێدەپەڕێنێت",),
            ("شکاند",),
            ("لابەن",),
            ("لێ", "لابا"),
        ):
            adv_toks = [
                "ژیریی",
                "دەستکرد",
                "هەموو",
                obj_tok,
                *verb_phrase,
                "کاتێک",
                "شتێک",
                "باشە",
                *(f"وشە{i}" for i in range(18)),
                "تەواوە.",
            ]
            adv_words = _make_words(adv_toks, step_ms=420, gap_ms=60)
            ds, de = 4, 4 + len(verb_phrase) - 1
            adv_base = MultiCutStoryRecipe(
                story_id="d415-adv-verb",
                hook_title_ckb="ژیریی دەستکرد ڕێگری لادەبات",
                keep_spans=(WordSpan(0, len(adv_words) - 1, "hook"),),
                drop_ranges=(),
                visual_cues=(),
                rationale_ckb="test",
                viral_score=0.9,
            )
            adv_prop = {
                "hook_title_ckb": "ژیریی دەستکرد ڕێگری لادەبات",
                "drop_ranges": [
                    {
                        "start_word_idx": ds,
                        "end_word_idx": de,
                        "kind": "redundant_clause",
                        "reason": "verb",
                    }
                ],
                "visual_cues": [],
                "cold_open_start_word_idx": -1,
                "cold_open_end_word_idx": -1,
            }
            adv_gem = json.dumps(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(adv_prop)}]}}]}
            )
            adv_loc = json.dumps({"choices": [{"message": {"content": json.dumps(adv_prop)}}]})
            assert (
                refine_story_pruning(
                    adv_words,
                    adv_base,
                    backend="gemini",
                    api_key="test-key",
                    transport=lambda *_a, _r=adv_gem, **_k: (200, _r),
                ).drop_ranges
                == ()
            ), f"gemini leaked {obj_tok} + {verb_phrase}"
            assert (
                refine_story_pruning(
                    adv_words,
                    adv_base,
                    backend="local-omni",
                    model_id="local-test",
                    transport=lambda *_a, _r=adv_loc, **_k: (200, _r),
                ).drop_ranges
                == ()
            ), f"local-omni leaked {obj_tok} + {verb_phrase}"

            with_drop = MultiCutStoryRecipe(
                story_id="d415-adv-verify",
                hook_title_ckb="ژیریی دەستکرد ڕێگری لادەبات",
                keep_spans=(WordSpan(0, len(adv_words) - 1, "hook"),),
                drop_ranges=(DropRange(ds, de, "redundant_clause", "verb"),),
                visual_cues=(),
                rationale_ckb="test",
                viral_score=0.9,
            )
            restored_rec, vres = verify_story_meaning_preservation(
                adv_words,
                with_drop,
                backend="gemini",
                api_key="test-key",
                transport=lambda *_a, **_k: (200, approve_ok),
            )
            assert restored_rec.drop_ranges == (), f"verify leaked {obj_tok} + {verb_phrase}"
            assert vres.restored_drop_indices == (0,)

    # Splice-density budget: 28 s clip (~70 words) -> max(3, round(28/7)) == 4 interior events,
    # >= 5 kept words or >= 2200 ms apart, prioritizing largest pause/filler time gain.
    dense_toks = [f"بابەت{i}" for i in range(70)]
    dense_toks[-1] = "دەکات."
    dense_words = list(_make_words(dense_toks, step_ms=340, gap_ms=60))
    # Give drop @ idx 40 a huge surrounding pause so it ranks #1 by time gain.
    dense_words[41] = Word(
        w=dense_words[41].w,
        start_ms=dense_words[41].start_ms + 1_800,
        end_ms=dense_words[41].end_ms + 1_800,
        conf=0.95,
    )
    for k in range(42, len(dense_words)):
        dense_words[k] = Word(
            w=dense_words[k].w,
            start_ms=dense_words[k].start_ms + 1_800,
            end_ms=dense_words[k].end_ms + 1_800,
            conf=0.95,
        )
    # 8 interior drops, including two only 2 words apart (indices 10 and 13).
    many_drops = [
        DropRange(4, 4, "filler", "d0"),
        DropRange(10, 10, "filler", "d1"),
        DropRange(13, 13, "filler", "too-close-to-10"),
        DropRange(20, 20, "filler", "d3"),
        DropRange(28, 28, "filler", "d4"),
        DropRange(40, 40, "filler", "big-pause-gain"),
        DropRange(50, 50, "filler", "d6"),
        DropRange(60, 60, "filler", "d7"),
    ]
    budgeted = _apply_splice_density_budget(
        dense_words,
        (WordSpan(0, len(dense_words) - 1, "setup"),),
        many_drops,
        frozenset({d.start_word_idx for d in many_drops}),
    )
    kept_starts = [d.start_word_idx for d in budgeted]
    assert 40 in kept_starts  # largest pause gain prioritized
    assert not (10 in kept_starts and 13 in kept_starts)  # < 5 words & < 2200 ms enforced
    assert len(budgeted) <= 5


def test_d415_deterministic_clause_integrity_and_context_graph_gate_plus_90s_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-415: verify_story_meaning_preservation restores broken clauses + uses 90s Hydrogen."""
    import subprocess
    import sys

    from hawedit.v8 import story_editor as se
    from hawedit.v8.story_editor import (
        DEFAULT_STORY_ARCHITECT_MODEL,
        DEFAULT_STORY_VERIFIER_MODEL,
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        verify_story_meaning_preservation,
    )

    assert DEFAULT_STORY_ARCHITECT_MODEL == "gemini-4-carbon"
    assert DEFAULT_STORY_VERIFIER_MODEL == "gemini-4-hydrogen"

    # Fresh subprocess bidirectional import check (zero circular import with story_context_graph).
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import hawedit.story_context_graph; import hawedit.v8.story_editor",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Beat 0: dropping idx 3..4 ('ماڵەوە کار') leaves dangling 'کە لە' before 'بکەین.'.
    # Beat 1: dropping idx 8 ('گرنگە.') removes the SOLE clause-closing predicate of Beat 1.
    # Beat 2: dropping idx 9..12 ('ئەگەر کاتت نەبێت،') drops conditional premise required by Beat 2!
    toks = [
        "شتێک",  # 0
        "کە",  # 1
        "لە",  # 2
        "ماڵەوە",  # 3
        "کار",  # 4
        "بکەین.",  # 5
        "ئەم",  # 6
        "بابەتە",  # 7
        "گرنگە.",  # 8
        "ئەگەر",  # 9
        "کاتت",  # 10
        "نەبێت،",  # 11
        "سەرکەوتوو",  # 12
        "نابیت.",  # 13
        "یانی",  # 14 (pure filler -> stays dropped!)
        "تەواوە.",  # 15
    ]
    words = _make_words(toks, step_ms=420, gap_ms=60)
    recipe = MultiCutStoryRecipe(
        story_id="d415-clause-gate",
        hook_title_ckb="ئەم بابەتە گرنگە",
        keep_spans=(
            WordSpan(0, 5, "hook"),
            WordSpan(6, 8, "setup"),
            WordSpan(9, 15, "payoff"),
        ),
        drop_ranges=(
            DropRange(3, 4, "redundant_clause", "exposes کە لە"),
            DropRange(8, 8, "redundant_clause", "sole closer of beat 1"),
            DropRange(9, 11, "redundant_clause", "conditional premise"),
            DropRange(14, 14, "filler", "pure filler"),
        ),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )

    seen_timeouts: list[float] = []
    seen_urls: list[str] = []
    approve_all = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "approved": True,
                                        "restore_drop_indices": [],
                                        "reason_ckb": "پەسەندە",
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
    )

    def _fake_make_tx(timeout_s: float) -> Any:
        seen_timeouts.append(timeout_s)

        def _tx(url: str, _body: bytes | None, _headers: Any) -> tuple[int, str]:
            seen_urls.append(url)
            return 200, approve_all

        return _tx

    monkeypatch.setattr(se, "_make_story_transport", _fake_make_tx)
    hardened, vres = verify_story_meaning_preservation(
        words, recipe, backend="gemini", api_key="test-key"
    )
    assert seen_timeouts == [35.0]
    assert seen_urls and "gemini-4-hydrogen:generateContent" in seen_urls[0]
    assert vres.restored_drop_indices == (0, 1, 2)
    assert vres.approved is False
    assert [(d.start_word_idx, d.end_word_idx) for d in hardened.drop_ranges] == [(14, 14)]


def test_d415_seam_tail_stripping_chapter_jump_island_and_900ms_closing_verb() -> None:
    """D-415: strip 1-2 word 'کە لە' islands, avoid pre-jump micro-splits, keep <900ms closers."""
    from hawedit.v8.story_editor import (
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        compile_story_to_assembly_spans,
    )

    # 1) A 2-word 'کە لە' connector island before a 2-word jump cut (omitted < 4 words) is
    # dropped whole instead of surviving into captions.
    toks_island = [
        "ئەمە",
        "شتێکە",
        "زۆر",
        "گرنگە",  # 0..3
        "یانی",  # 4 (dropped filler creates separate 'کە لە' run 5..6)
        "کە",  # 5
        "لە",  # 6
        "ژیانی",  # 7 (dropped)
        "ڕۆژانە",  # 8 (dropped -> omitted=2 words!)
        "ئێمە",  # 9
        "سوودی",  # 10
        "لێ",  # 11
        "دەبینین.",  # 12
    ]
    w_island = _make_words(toks_island, step_ms=420, gap_ms=60)
    rec_island = MultiCutStoryRecipe(
        story_id="d415-ke-le-island",
        hook_title_ckb="شتێکی زۆر گرنگە",
        keep_spans=(WordSpan(0, 12, "setup"),),
        drop_ranges=(
            DropRange(4, 4, "filler", "یانی"),
            DropRange(7, 8, "redundant_clause", "short jump"),
        ),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    comp_island = compile_story_to_assembly_spans(w_island, rec_island)
    out_toks = [w.w for w in comp_island.remapped_words]
    assert "کە" not in out_toks and "لە" not in out_toks
    assert out_toks[-1] == "دەبینین."

    # 2) A < 600 ms single-word closing verb ('بکات', 360 ms) after a 620 ms internal pause right
    # before a >= 3000 ms chapter jump is NOT split into a tiny micro-cut span; AND a trailing
    # < 900 ms span carrying the closing verb ('دەگۆڕێت.', 480 ms) is NOT popped!
    w_jump = [
        Word("ئەم", 0, 350, 0.95),
        Word("سیستەمە", 380, 900, 0.95),
        Word("دەتوانێت", 930, 1_450, 0.95),
        Word("کارەکە", 1_480, 1_950, 0.95),
        # 620 ms modest pause before 360 ms closing verb 'بکات', followed by 5000 ms chapter jump!
        Word("بکات", 2_570, 2_930, 0.95),
        # Skipped chapter words (3..5 s away)
        Word("شتێکیتر", 5_000, 5_400, 0.95),
        # Beat 2: main body + 650 ms pause + < 900 ms closing verb ('دەگۆڕێت.', 480 ms)
        Word("بەڵام", 8_000, 8_400, 0.95),
        Word("ئاییندەمان", 8_430, 9_100, 0.95),
        Word("بەتەواوی", 9_130, 9_700, 0.95),
        Word("دەگۆڕێت.", 10_400, 10_880, 0.95),
    ]
    rec_jump = MultiCutStoryRecipe(
        story_id="d415-jump-and-tail",
        hook_title_ckb="ئاییندەمان دەگۆڕێت",
        keep_spans=(WordSpan(0, 4, "hook"), WordSpan(6, 9, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    comp_jump = compile_story_to_assembly_spans(
        w_jump, rec_jump, max_internal_pause_ms=520, target_pause_ms=120
    )
    # Beat 0 stays 1 contiguous span (words 0..4 including 'بکات', zero micro-cut!).
    assert [w.w for w in comp_jump.assembly_spans[0].sentences[0].words] == [
        "ئەم",
        "سیستەمە",
        "دەتوانێت",
        "کارەکە",
        "بکات",
    ]
    # Trailing < 900 ms closing verb 'دەگۆڕێت.' is preserved AND coalesced into a continuous span
    # (zero < 900 ms spliced tail fragment!).
    assert comp_jump.remapped_words[-1].w == "دەگۆڕێت."
    assert len(comp_jump.assembly_spans) == 2
    assert comp_jump.assembly_spans[-1].duration_ms >= 900


def test_d415_r5_micro_span_coalesce_pcm_fragment_floor_and_sorani_craft() -> None:
    """D-415 R5-2 & R5-3: 750ms default pause, >=500ms PCM split guard, <450ms coalesce/drop,
    light-verb cold-open filter, 'کە لە' + finite-verb restore, and right-dislocated payoff."""
    from hawedit.v8.story_editor import (
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        _beat0_stems,
        _deterministic_clause_restore,
        _extract_story_subject_stems,
        _split_span_on_pcm_silences,
        compile_story_to_assembly_spans,
        synthesize_cold_open_span,
    )

    # 1) R5-2a: Default max_internal_pause_ms=750 keeps 620 ms natural Kurdish breathing pauses
    #    in a single span, and _split_span_on_pcm_silences skips sub-splits leaving < 500 ms
    #    fragments or exceeding max_extra_splits.
    w_breath = [
        Word("ئێمە", 0, 420, 0.95),
        Word("ئەمڕۆ", 450, 920, 0.95),
        # 620 ms natural breathing pause (< 750 ms default) -> stays 1 span!
        Word("باسی", 1_540, 2_000, 0.95),
        Word("ژیری", 2_030, 2_500, 0.95),
        Word("دەستکرد", 2_530, 3_050, 0.95),
        Word("دەکەین.", 3_080, 3_620, 0.95),
    ]
    rec_breath = MultiCutStoryRecipe(
        story_id="r5-breath",
        hook_title_ckb="ژیری دەستکرد",
        keep_spans=(WordSpan(0, 5, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    comp_breath = compile_story_to_assembly_spans(w_breath, rec_breath)
    assert len(comp_breath.assembly_spans) == 1

    sr = 1_000
    loud = int(32768 * (10.0 ** (-24.0 / 20.0)))
    # Trough at 280..1100 ms would leave a 335 ms (< 500 ms) left fragment -> MUST NOT split!
    pcm_short_head = [loud] * 280 + [0] * 820 + [loud] * 1_900
    assert _split_span_on_pcm_silences(0, 3_000, pcm_short_head, sr, max_silence_ms=750) == [
        (0, 3_000)
    ]
    # max_extra_splits=1 caps 3 silent troughs to only the single longest silence!
    pcm_three_gaps = (
        [loud] * 800
        + [0] * 800
        + [loud] * 800
        + [0] * 1_200
        + [loud] * 800
        + [0] * 850
        + [loud] * 800
    )
    capped_sub = _split_span_on_pcm_silences(
        0, 6_050, pcm_three_gaps, sr, max_silence_ms=750, max_extra_splits=1
    )
    assert len(capped_sub) == 2
    assert all(e - s >= 500 for s, e in capped_sub)

    # 2) R5-2b: Interior < 450 ms run coalesces across a < 1,500 ms pause into its closer
    #    same-beat neighbor, while an isolated < 450 ms span flanked by >= 1,500 ms chapter jumps
    #    is dropped so ZERO < 450 ms flash spans survive!
    w_micro = [
        # Beat 0: [0..1] (0..1200ms), 1100ms pause, [2] (320ms micro-run!), 820ms pause, [3..4]
        Word("مۆدێلەکان", 0, 580, 0.95),
        Word("ئێستا", 610, 1_200, 0.95),
        Word("بەڵێ", 2_300, 2_620, 0.95),  # 320 ms interior run -> closer to right (820 < 1100)!
        Word("هەموشتێک", 3_440, 4_050, 0.95),
        Word("دەگۆڕن.", 4_080, 4_700, 0.95),
        # Beat 1 (isolated 280ms orphan flanked by >= 1500ms chapter jumps on both sides -> DROP!)
        Word("تەواو", 8_000, 8_240, 0.95),
        # Beat 2 (real closing beat after chapter jump)
        Word("ئاییندە", 12_000, 12_600, 0.95),
        Word("دروست", 12_630, 13_150, 0.95),
        Word("دەکات.", 13_180, 13_800, 0.95),
    ]
    rec_micro = MultiCutStoryRecipe(
        story_id="r5-micro",
        hook_title_ckb="مۆدێلەکان هەموشتێک دەگۆڕن",
        keep_spans=(
            WordSpan(0, 4, "hook"),
            WordSpan(5, 5, "escalation"),
            WordSpan(6, 8, "payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    comp_micro = compile_story_to_assembly_spans(
        w_micro, rec_micro, auto_prune_fillers=False, max_internal_pause_ms=750
    )
    assert all(sp.duration_ms >= 450 for sp in comp_micro.assembly_spans)
    micro_toks = [w.w for w in comp_micro.remapped_words]
    assert "بەڵێ" in micro_toks  # coalesced into closer neighbor!
    assert "تەواو" not in micro_toks  # isolated <450ms chapter-jump flash dropped!
    assert len(comp_micro.assembly_spans) == 3

    # 3) R5-3a: Generic Sorani light-verb stems ('حساب', 'نموون', ...) never let an unrelated
    #    privacy aside pass cold-open Beat-0 topic matching!
    co_words = _make_words(
        [
            "زانیارییەکان",
            "ناچێتە",
            "دەرەوە",
            "لەناو",
            "کۆمپیوتەرەکەی",
            "خۆت",
            "حسابی",
            "ئەکا.",  # 0..7 unrelated privacy aside sharing ONLY 'حساب'
            "بۆ",
            "نموونە",
            "حسابی",
            "کە",
            "یەک",
            "گرام",
            "ماددە",
            "سەد",
            "ساڵ",
            "سەیارە",
            "دەبات.",  # 8..18 Beat 0
        ],
        step_ms=420,
        gap_ms=50,
    )
    co_rec = MultiCutStoryRecipe(
        story_id="r5-lightverb-co",
        hook_title_ckb="نهێنی سنووردارکردنی مۆدێلەکان",
        keep_spans=(WordSpan(8, 18, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    h_stems, b_stems = _extract_story_subject_stems(
        co_rec.hook_title_ckb, co_words, co_rec.keep_spans
    )
    b0 = _beat0_stems(co_words, co_rec.keep_spans)
    assert "حساب" not in h_stems and "حساب" not in b_stems and "حساب" not in b0
    assert "نموون" not in b0
    assert synthesize_cold_open_span(co_words, co_rec) is None

    # 4) R5-3b: Dropping an intervening NP between 'کە لە' and finite verb 'ئەتوانی' is restored
    #    (even when tagged 'stumble' with 'لە' appearing after the verb), while a spoken 1-word
    #    false-start 'لە' directly before 'ئەتوانی لە ...' is pruned cleanly!
    w_np_drop = _make_words(
        ["بڵاو", "بنەوە", "کە", "لە", "لە", "ماڵەوە", "ئەتوانی", "لە", "کۆمپیوتەرەکەی", "بیکەیت."],
        step_ms=420,
        gap_ms=40,
    )
    rec_np_drop = MultiCutStoryRecipe(
        story_id="r5-prep-np",
        hook_title_ckb="مۆدێلەکانی ژیری",
        keep_spans=(WordSpan(0, 9, "setup"),),
        drop_ranges=(DropRange(4, 5, "stumble", "dropped intervening NP before verb"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert 0 in _deterministic_clause_restore(w_np_drop, rec_np_drop)

    w_false_le = _make_words(
        ["بڵاو", "بنەوە", "کە", "لە", "ئەتوانی", "لە", "کۆمپیوتەرەکەی", "دایبەزێنیت."],
        step_ms=450,
        gap_ms=40,
    )
    rec_false_le = MultiCutStoryRecipe(
        story_id="r5-false-le",
        hook_title_ckb="مۆدێلەکانی ژیری",
        keep_spans=(WordSpan(0, 7, "setup"),),
        drop_ranges=(DropRange(3, 3, "filler", "drop false-start لە before ئەتوانی"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert 0 not in _deterministic_clause_restore(w_false_le, rec_false_le)
    comp_false_le = compile_story_to_assembly_spans(w_false_le, rec_false_le)
    assert [w.w for w in comp_false_le.remapped_words[:5]] == [
        "بڵاو",
        "بنەوە",
        "کە",
        "ئەتوانی",
        "لە",
    ]

    # 5) R5-3c: Spoken Sorani right-dislocated subject after a finite verb ('... بدۆزێتەوە ئەو
    #    ژیریی دەستکرد') is NEVER popped as an incomplete trailing run!
    payoff_head = _make_words(
        ["لەبەر", "ئەوە", "هەر", "ئیش", "ئەوە", "نییە"],
        step_ms=420,
        gap_ms=50,
    )
    tail_start = payoff_head[-1].end_ms + 950  # >= 750 ms pause creates separate trailing run
    payoff_tail = [
        Word(tok, tail_start + i * 460, tail_start + i * 460 + 410, 0.96)
        for i, tok in enumerate(
            [
                "جێگەی",
                "موەزەفێکی",
                "بەسیت",
                "بگرێتەوە",
                "شتی",
                "زۆر",
                "زۆر",
                "گەورە",
                "بدۆزێتەوە",
                "ئەو",
                "ژیریی",
                "دەستکرد",
            ]
        )
    ]
    w_payoff = [*payoff_head, *payoff_tail]
    rec_payoff = MultiCutStoryRecipe(
        story_id="r5-right-disloc",
        hook_title_ckb="ژیری دەستکرد شتی گەورە دەدۆزێتەوە",
        keep_spans=(WordSpan(0, len(w_payoff) - 1, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    comp_payoff = compile_story_to_assembly_spans(w_payoff, rec_payoff)
    out_payoff = [w.w for w in comp_payoff.remapped_words]
    assert "بدۆزێتەوە" in out_payoff
    assert out_payoff[-1] == "دەستکرد"


def test_ocr_stumble_restart_ignores_dropped_lookahead_tokens() -> None:
    """OCR Finding 7: stumble restart bypass in _deterministic_clause_restore only counts
    surviving (kept and non-dropped) words, never a token dropped by an adjacent DropRange."""
    from hawedit.v8.story_editor import (
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        _deterministic_clause_restore,
    )

    # Drop 0 ('[بوارەکە کۆن]') is tagged 'stumble' right after connector 'لە' and its repeated
    # anchor token 'بوارەکە' at index 4 is ALSO dropped by Drop 1. Because index 4 is not
    # surviving, Drop 0 must NOT bypass _splice_breaks_clause via stumble-restart!
    words = _make_words(
        ["ئەمە", "لە", "بوارەکە", "کۆن", "بوارەکە", "نوێ", "تەواو", "دەبێت."],
        step_ms=350,
        gap_ms=40,
    )
    rec = MultiCutStoryRecipe(
        story_id="ocr-stumble-dropped",
        hook_title_ckb="ئەمە لە بوارەکەدا تەواو دەبێت",
        keep_spans=(WordSpan(0, 7, "payoff"),),
        drop_ranges=(
            DropRange(2, 3, "stumble", "false stumble drop"),
            DropRange(4, 5, "tangent", "also drops repeated restart word"),
        ),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    restored = _deterministic_clause_restore(words, rec)
    assert 0 in restored


def test_tier1_true_camera_angle_cuts_separate_same_angle_seams_for_cut_covers() -> None:
    """Tier 1: detect_true_camera_angle_cuts_ms separates real angle/scale cuts from same-angle
    jump cuts even when proxy scene-diff fallback_shot_cuts_ms contains the jump-cut seams, and
    choreograph_cut_covers prioritizes B-roll J-cut bridges + largest unmasked punch cuts."""
    crops = (
        LockedShotCrop(0, 4_000, 520, 380, 260, active_track_id=1),
        # 4_000 ms: same-angle jump cut (dx=20 px < 14% of 1920, same face_height 260)
        LockedShotCrop(4_000, 6_500, 540, 382, 260, active_track_id=1),
        # 6_500 ms: TRUE angle cut (dx=860 px >= 14% of 1920)
        LockedShotCrop(6_500, 9_000, 1_400, 380, 260, active_track_id=2),
        # 9_000 ms: same-angle jump cut (dx=10 px, same scale)
        LockedShotCrop(9_000, 11_500, 1_410, 380, 260, active_track_id=2),
        # 11_500 ms: TRUE scale jump (face height 260 -> 420, dfh=38% >= 25%)
        LockedShotCrop(11_500, 18_000, 1_410, 380, 420, active_track_id=2),
    )
    semantic_cuts = (
        (4_000, 900),
        (6_500, 600),
        (9_000, 1_800),
        (16_000, 350),
    )
    true_cuts = detect_true_camera_angle_cuts_ms(
        crops,
        source_width=1920,
        source_height=1080,
        fallback_shot_cuts_ms=(4_000, 9_000, 14_000),
        semantic_cut_times_ms=semantic_cuts,
    )
    assert 6_500 in true_cuts
    assert 11_500 in true_cuts
    assert 14_000 in true_cuts  # non-seam studio cut preserved
    assert 4_000 not in true_cuts  # same-angle jump cut never cancels itself
    assert 9_000 not in true_cuts

    profiles = (
        ShotVisualProfile(0, 11_500, "medium", (1,), False, 0.05, "top_pip"),
        ShotVisualProfile(11_500, 18_000, "closeup", (2,), False, 0.05, "top_pip"),
    )
    cues = (VisualCue(0, 2_400, "broll_fullscreen", "server room datacenter"),)
    actions = choreograph_cut_covers(
        semantic_cuts,
        profiles,
        cues,
        {0: 4_300},
        duration_ms=18_000,
        existing_shot_cuts_ms=true_cuts,
        max_punch_cuts=1,
    )
    by_at = {a.at_ms: a for a in actions}
    assert by_at[4_000].kind == "broll_fullscreen"
    assert 6_500 not in by_at  # real angle cut skipped
    assert by_at[9_000].kind == "punch_cut"  # largest removed_ms=1800 wins 1 punch budget
    assert 16_000 not in by_at  # smaller removed_ms=350 deferred under max_punch_cuts=1
