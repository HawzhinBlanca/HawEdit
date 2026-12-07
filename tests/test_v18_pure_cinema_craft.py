"""V18 Pure Cinema Craft tests (D-397): cut-aligned zooms, clean defaults, gliding subs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hawedit.transcripts import Word
from hawedit.v8.__main__ import build_episode_parser, build_parser
from hawedit.v8.compiler import DefaultV8SubtitleRenderer, V8CompileConfig
from hawedit.v8.director import OfflineRestrainedDirector
from hawedit.v8.episode import V8EpisodeConfig, _build_compile_config
from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
from hawedit.v8.schema import (
    STUDIO_GRADE_FILTER,
    CameraMove,
    DirectorScript,
    VisualInterrupt,
    compile_restrained_camera_filter,
    extract_native_punch_ins,
    snap_camera_moves_to_cuts,
)
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import ViralCaptionChunk, ViralCaptionWord, pace_viral_captions
from hawedit.web import _build_v8_episode_config


def _words(tokens: list[str], step_ms: int = 340) -> tuple[Word, ...]:
    return tuple(
        Word(w=tok, start_ms=i * step_ms + 100, end_ms=i * step_ms + 360, conf=0.95)
        for i, tok in enumerate(tokens)
    )


def test_v18_cut_to_cut_punch_and_no_midshot_rubberband_zoom() -> None:
    """D-397: punch_cut holds cut-to-cut (zero mid-shot pop-out) & slow_push never rubber-bands."""
    # Punch cut at 10s with next real cut at 15.2s must extend to 15.2s (no 12s mid-shot pop-out).
    moves = (
        CameraMove(10_000, 12_000, "punch_cut", 1.08, 1.08, "mask editorial jump"),
        CameraMove(20_000, 23_500, "slow_push", 1.00, 1.06, "payoff push near 24s cut"),
    )
    snapped = snap_camera_moves_to_cuts(
        moves,
        shot_cuts_ms=(15_200, 24_000),
        jump_cuts_ms=(10_000,),
        duration_ms=30_000,
        require_cut_aligned_exit=True,
    )
    assert len(snapped) == 2
    assert snapped[0].kind == "punch_cut"
    assert (snapped[0].start_ms, snapped[0].end_ms) == (10_000, 15_200)
    assert snapped[1].kind == "slow_push"
    assert snapped[1].end_ms == 24_000
    assert snapped[1].end_ms - snapped[1].start_ms == 3_500

    # Orphaned punch_cut with NO exit cut within 8 s and > 6 s left must be dropped (locked 1.00x).
    orphan_punch = (CameraMove(5_000, 7_000, "punch_cut", 1.08, 1.08, "orphan"),)
    assert (
        snap_camera_moves_to_cuts(
            orphan_punch,
            shot_cuts_ms=(),
            jump_cuts_ms=(5_000,),
            duration_ms=30_000,
            require_cut_aligned_exit=True,
        )
        == ()
    )

    # Orphaned mid-shot slow_push far from any cut or clip end must be dropped (zero rubber-band).
    orphan_push = (CameraMove(10_000, 13_500, "slow_push", 1.00, 1.06, "midshot orphan"),)
    assert (
        snap_camera_moves_to_cuts(
            orphan_push,
            shot_cuts_ms=(),
            jump_cuts_ms=(),
            duration_ms=30_000,
            require_cut_aligned_exit=True,
        )
        == ()
    )

    # Forbidden windows (split-screen / closeup) suppress overlapping zooms completely.
    blocked = snap_camera_moves_to_cuts(
        moves,
        shot_cuts_ms=(15_200, 24_000),
        jump_cuts_ms=(10_000,),
        duration_ms=30_000,
        forbidden_windows_ms=((12_000, 16_000), (22_000, 25_000)),
        require_cut_aligned_exit=True,
    )
    assert blocked == ()


def test_v18_native_punch_ins_supersampled_zoompan_and_no_release_sfx() -> None:
    """D-397: native crop punch_ins skip zoompan; slow_push supersamples 2x with eye anchor."""
    punch_only = (CameraMove(10_000, 15_200, "punch_cut", 1.08, 1.08, "cut-to-cut"),)
    schedule = extract_native_punch_ins(punch_only, duration_ms=30_000)
    assert schedule == ((10_000, 1.08), (15_200, 1.0))

    # Empty zoompan_moves (because punches went native) returns pure STUDIO_GRADE_FILTER.
    flt_grade, jumps_grade = compile_restrained_camera_filter(30_000, (), cinema_grade=True)
    assert flt_grade == STUDIO_GRADE_FILTER
    assert "zoompan" not in flt_grade
    assert jumps_grade == ()

    # Supersampled slow_push with custom eye anchor emits 2x scale + zero mid-shot ease-out.
    push_only = (CameraMove(26_500, 30_000, "slow_push", 1.00, 1.06, "ending payoff"),)
    flt_push, jumps_push = compile_restrained_camera_filter(
        30_000,
        push_only,
        fps=25.0,
        width=1080,
        height=1920,
        anchor_x=0.44,
        anchor_y=0.31,
        supersample=True,
        require_cut_aligned_exit=True,
        emit_release_jumps=False,
        cinema_grade=True,
    )
    assert "scale=2160:3840:flags=lanczos,zoompan=" in flt_push
    assert ":x='iw*0.440-(iw/zoom*0.440)'" in flt_push
    assert ":y='ih*0.310-(ih/zoom*0.310)'" in flt_push
    assert flt_push.count("cos(PI*") == 1
    assert jumps_push == ()

    # emit_release_jumps=False suppresses pop-out whoosh SFX on punch release.
    _, entry_only_jumps = compile_restrained_camera_filter(
        30_000,
        punch_only,
        emit_release_jumps=False,
        cinema_grade=False,
    )
    assert entry_only_jumps == (10_000,)


def test_v18_strict_offline_planner_respects_cuts_and_forbidden_windows() -> None:
    words = _words([f"وشە{i}" for i in range(60)], step_ms=450)
    scores = [0.2] * len(words)
    scores[50] = 2.5
    moves = OfflineRestrainedDirector._plan_restrained_camera_moves(
        words=words,
        energy_scores=scores,
        duration_ms=28_000,
        shot_cuts_ms=(13_500, 21_000),
        jump_cuts_ms=((9_000, 950),),
        forbidden_windows_ms=((14_000, 18_000),),
        strict_cut_aligned=True,
    )
    punches = [m for m in moves if m.kind == "punch_cut"]
    pushes = [m for m in moves if m.kind == "slow_push"]
    assert len(punches) == 1
    assert (punches[0].start_ms, punches[0].end_ms) == (9_000, 13_500)
    assert punches[0].scale_start == pytest.approx(1.14)
    assert punches[0].scale_end == pytest.approx(1.14)
    assert len(pushes) == 1
    assert pushes[0].end_ms in (21_000, 28_000)
    assert pushes[0].scale_end == pytest.approx(1.14)
    for m in moves:
        assert not (m.start_ms < 18_000 and m.end_ms > 14_000)


def test_v18_clean_overlay_defaults_across_config_cli_web_and_renderer(tmp_path: Path) -> None:
    """D-397: default reels render zero hook banner, zero cards, zero progress bar, zero bio."""
    ccfg = V8CompileConfig()
    assert ccfg.progress_bar is False
    assert ccfg.show_hook_banner is False
    assert ccfg.show_cards is False
    assert ccfg.speaker_name_ckb is None
    assert ccfg.end_card_title_ckb is None

    ecfg = V8EpisodeConfig()
    assert ecfg.progress_bar is False
    assert ecfg.show_hook_banner is False
    assert ecfg.show_cards is False
    forwarded = _build_compile_config(ecfg)
    assert forwarded.progress_bar is False
    assert forwarded.show_hook_banner is False
    assert forwarded.show_cards is False

    web_cfg = _build_v8_episode_config(V8EpisodeConfig, {"director": "offline"})
    assert web_cfg.progress_bar is False
    assert web_cfg.show_hook_banner is False
    assert web_cfg.show_cards is False

    # CLI defaults are clean; opt-in flags enable them cleanly.
    ep_parser = build_episode_parser()
    ep_default = ep_parser.parse_args(["ep.mp4", "--out-dir", "out", "--pro"])
    assert ep_default.progress_bar is False
    assert ep_default.show_hook_banner is False
    assert ep_default.show_cards is False
    ep_opt_in = ep_parser.parse_args(
        ["ep.mp4", "--out-dir", "out", "--show-hook-banner", "--show-cards", "--progress-bar"]
    )
    assert ep_opt_in.progress_bar is True
    assert ep_opt_in.show_hook_banner is True
    assert ep_opt_in.show_cards is True

    clip_parser = build_parser()
    clip_default = clip_parser.parse_args(
        ["ep.mp4", "--transcript", "t.json", "--sentences", "0-2", "--out-dir", "out"]
    )
    assert clip_default.progress_bar is False
    assert clip_default.show_hook_banner is False
    assert clip_default.show_cards is False

    # DefaultV8SubtitleRenderer omits hook banner & cards from rendered ASS when clean (default),
    # while keeping hook_title_ckb intact on DirectorScript for post.txt/cover metadata.
    script = DirectorScript(
        clip_id="clean-test",
        hook_title_ckb="ئەمە ناونیشانی سەرەکییە",
        visual_interrupts=(VisualInterrupt(4_000, 6_500, "خاڵی سەرەکی | تاقیکردنەوە", "chest"),),
    )
    words = _words(["سڵاو", "هاوڕێیان", "ئەمڕۆ", "بابەتێکی", "گرنگ", "باس", "دەکەین"])
    clean_rnd = DefaultV8SubtitleRenderer()
    art_clean = clean_rnd.render_subtitles(
        words=words,
        script=script,
        clip_duration_ms=8_000,
        out_dir=tmp_path,
        engine="libass",
    )
    assert art_clean.ass_path is not None
    ass_clean = art_clean.ass_path.read_text(encoding="utf-8")
    assert "ئەمە ناونیشانی سەرەکییە" not in ass_clean
    assert "خاڵی سەرەکی" not in ass_clean

    # Opt-in renders both hook banner and card when explicitly requested.
    opt_rnd = DefaultV8SubtitleRenderer(show_hook_banner=True, show_cards=True)
    art_opt = opt_rnd.render_subtitles(
        words=words,
        script=replace_clip_id(script, "opt-in-test"),
        clip_duration_ms=8_000,
        out_dir=tmp_path,
        engine="libass",
    )
    assert art_opt.ass_path is not None
    ass_opt = art_opt.ass_path.read_text(encoding="utf-8")
    assert "ئەمە ناونیشانی سەرەکییە" in ass_opt
    assert "خاڵی سەرەکی" in ass_opt


def replace_clip_id(script: DirectorScript, new_id: str) -> DirectorScript:
    return DirectorScript(
        clip_id=new_id,
        hook_title_ckb=script.hook_title_ckb,
        visual_interrupts=script.visual_interrupts,
    )


def test_v18_gliding_pill_hyperframes_subtitles_and_tight_chunking() -> None:
    """D-397: gliding pill, zero-reflow border, flicker bridge, settle-out, platform-safe Y."""
    chunk = ViralCaptionChunk(
        words=(
            ViralCaptionWord(0, "ژیری", 200, 520, False),
            ViralCaptionWord(1, "دەستکرد", 600, 1_100, True),
        ),
        start_ms=200,
        end_ms=1_100,
        has_power_word=True,
    )
    html_doc = build_hyperframes_overlay_html(
        (chunk,),
        duration_ms=4_000,
        style_preset=get_client_style_preset("luxury_minimal"),
        face_boxes_ms=((0, 4_000, 180, 920),),
        progress_bar=False,
    )
    assert 'id="caption-stage"' in html_doc
    assert 'id="active-pill"' in html_doc
    assert "border: 2px solid transparent;" in html_doc
    assert "left: 72px;" in html_doc
    assert "right: 112px;" in html_doc
    assert "resolveActiveWordIndex" in html_doc
    assert "resolveCaptionY" in html_doc
    assert "settleP" in html_doc
    assert '"face_boxes": [[0, 4000, 180, 920]]' in html_doc
    assert '"progress_bar": false' in html_doc

    # Tighter 21-char merge cap keeps regular beats crisp single-line without awkward 28-char wraps.
    long_seq = (
        Word("تەکنەلۆژیای", 100, 320, 0.95),
        Word("سەردەمی", 350, 560, 0.95),
        Word("نوێیە", 600, 820, 0.95),
    )
    paced = pace_viral_captions(long_seq, duration_ms=1_500)
    for ch in paced:
        assert len(ch.text) <= 21 or len(ch.words) == 1


def test_v18_render_split_screen_immune_to_zoompan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-397: render_clip applies zoompan ONLY to single-speaker base stream before split-screen."""
    import subprocess

    import hawedit.render as render_mod
    from hawedit.boundary import Boundary
    from hawedit.clip import (
        Clip,
        ClipTranscript,
        DiscoveryPath,
        Editorial,
        Output,
        Provenance,
        Qc,
    )
    from hawedit.transcripts import AsrProvenance

    captured: list[str] = []
    ass = tmp_path / "c.ass"
    ass.write_text(
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n"
        "[V4+ Styles]\nStyle: Default,Vazirmatn,60,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n"
        "[Events]\nDialogue: 0,0:00:00.10,0:00:01.00,Default,,0,0,0,,سڵاو\n",
        encoding="utf-8",
    )
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    out = tmp_path / "out.mp4"

    class _FakeProc:
        def __init__(self, stdout: str = "") -> None:
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        if "-version" in cmd:
            return _FakeProc("ffmpeg version 7.0")
        if "-buildconf" in cmd:
            return _FakeProc("--enable-libass --enable-libharfbuzz --enable-libfribidi")
        if "-filter_complex" in cmd:
            captured.append(cmd[cmd.index("-filter_complex") + 1])
        out.with_suffix(".tmp").write_bytes(b"ok")
        for tok in cmd:
            if tok.endswith(".mp4") and tok != str(src):
                Path(tok).write_bytes(b"encoded")
        return _FakeProc()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *a, **k: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *a, **k: set())
    monkeypatch.setattr(render_mod, "encoder_available", lambda *a, **k: True)
    monkeypatch.setattr(render_mod, "assert_ass_fonts_cover_kurdish", lambda *a, **k: None)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *a, **k: 5_000)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *a, **k: 40)

    clip = Clip(
        clip_id="sp-zoom",
        media_id="src",
        media_sha256="0" * 64,
        in_ms=0,
        out_ms=5_000,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(0, 5_000, 0, 5_000, None, None, True, 1.0),
        transcript=ClipTranscript(
            "سڵاو", "سڵاو", None, (Word("سڵاو", 100, 900, 1.0),), AsrProvenance("omniASR_LLM_7B_v2")
        ),
        editorial=Editorial(0.9, True, 1.0, 0.0, 0.9, "v8", "gemini-4-carbon"),
        output=Output("t", "d", "active", "tiktok", (5_000,)),
        qc=Qc(auto_pass=True),
        provenance=Provenance.current(),
    )
    render_mod.render_clip(
        clip,
        src,
        ass,
        fonts,
        out,
        1920,
        1080,
        encoder=render_mod.Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        reframe=render_mod.Reframe.STATIC_CENTRE,
        fps=25.0,
        for_review=True,
        split_screen_windows=((1_000, 3_000, (0, 0, 600, 540), (600, 0, 600, 540)),),
        cinema_motion="zoompan=z='1.05':d=1:s=1080x1920:fps=25",
    )
    assert len(captured) == 1
    fg = captured[0]
    # zoompan MUST run on [v_sp_main] BEFORE split overlay [sp_comp_0], never after [v_sp_cur_1].
    assert "[v_sp_main]" in fg and "zoompan=" in fg.split("[v_sp_cur_0]")[0]
    assert "zoompan=" not in fg.split("[v_sp_cur_1]")[1]
