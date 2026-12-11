"""Focused regression tests for Commit 1 (Live 4K tpad/condense + OCR3 Batch 1 & Batch 3B)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import wave
from pathlib import Path
from typing import Any

import pytest

from hawedit import render as render_mod
from hawedit.assembly import AssemblySpan
from hawedit.render import (
    Encoder,
    RenderError,
    encoder_available,
    get_or_create_vignette_png,
)
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8 import cactus_mirage as mirage_mod
from hawedit.v8 import compiler as compiler_mod
from hawedit.v8 import episode as episode_mod
from hawedit.v8 import episode_proxy as proxy_mod
from hawedit.v8.asd import detect_exact_assembled_cuts_ms
from hawedit.v8.compiler import (
    LockedCropWindow,
    SubtitleArtifact,
    V8CompileConfig,
    _remap_crops_to_assembly_spans,
    compile_v8_clip,
)
from hawedit.v8.delivery_pack import ClientDeliveryPack, DeliveryPackError
from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode, discover_viral_arcs_offline
from hawedit.v8.episode_proxy import (
    EpisodeMediaProxy,
    EpisodeProxyError,
    build_or_load_episode_proxy,
    clear_cuda_hwdecode_probe_cache,
    detect_cuda_gpu_indices,
)
from hawedit.v8.schema import CritiqueVerdict, DirectorScript
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    WordSpan,
    _cold_open_subject_closure_ok,
    _ends_on_unclosed_conditional,
    compile_story_to_assembly_spans,
    synthesize_cold_open_span,
)
from hawedit.v8.tiktok_subs import overlay_band_metadata_path
from hawedit.visual_saliency import VisualSaliencyTimeline


def _make_wav(path: Path, duration_s: float = 0.5) -> Path:
    n_frames = max(1, int(round(16_000 * duration_s)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(b"\x00\x00" * n_frames)
    return path


def _load_stress_monitor() -> Any:
    script_path = (
        Path(__file__).resolve().parents[1]
        / ".agents"
        / "skills"
        / "hawedit-zarpodcast-stress-test"
        / "scripts"
        / "hawedit_stress_monitor.py"
    )
    spec = importlib.util.spec_from_file_location("hawedit_stress_monitor_ocr3", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Group A: Live 4K tpad/crop alignment + non-semantic proxy + condense bound
# ---------------------------------------------------------------------------


def _dummy_sentence(start_ms: int, end_ms: int) -> Sentence:
    return Sentence(words=(Word("hello.", start_ms, end_ms, 0.99),), complete=True)


def test_group_a_remap_crops_respects_tpad_head_and_tail_freeze() -> None:
    """_remap_crops_to_assembly_spans projects live trimmed range and extends cloned head/tail."""
    # At 25 fps, frame_ms=40. video_head_freeze_ms=40 => head_cut_ms=80, discarding [0..80)
    # and cloning frame at +80ms back over [0..80) in output!
    crops = (
        LockedCropWindow(0, 60, focus_x_px=300, face_center_y_px=350, face_height_px=280),
        LockedCropWindow(60, 920, focus_x_px=960, face_center_y_px=400, face_height_px=200),
        LockedCropWindow(920, 1_000, focus_x_px=1500, face_center_y_px=360, face_height_px=260),
    )
    span_both = AssemblySpan(
        span_index=0,
        source_in_ms=10_000,
        source_out_ms=11_000,
        duration_ms=1_000,
        sentences=(_dummy_sentence(10_000, 11_000),),
        video_head_freeze_ms=40,
        video_tail_freeze_ms=40,
    )
    remapped = _remap_crops_to_assembly_spans(crops, (span_both,), clip_in_ms=10_000, fps=25.0)
    # Discarded [0..60) close-up (x=300) and [920..1000) tail (x=1500) must NOT appear!
    assert len(remapped) == 1
    assert remapped[0].start_ms == 0
    assert remapped[0].end_ms == 1_000
    assert remapped[0].focus_x_px == 960

    # Short span where head_cut (60+40=100) + tail_cut (60+40=100) = 200 > avail_cut (120)
    # scales cuts down cleanly without crashing.
    short_span = AssemblySpan(
        span_index=0,
        source_in_ms=10_000,
        source_out_ms=10_160,
        duration_ms=160,
        sentences=(_dummy_sentence(10_000, 10_160),),
        video_head_freeze_ms=60,
        video_tail_freeze_ms=60,
    )
    remapped_short = _remap_crops_to_assembly_spans(
        crops, (short_span,), clip_in_ms=10_000, fps=25.0
    )
    assert remapped_short and remapped_short[0].start_ms == 0 and remapped_short[-1].end_ms == 160


def test_group_a_detect_exact_assembled_cuts_ms_tpad_and_non_semantic_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """detect_exact_assembled_cuts_ms honors AssemblySpan tpad and non-semantic slices proxy."""
    src = tmp_path / "src_4k.mp4"
    src.write_bytes(b"4k")
    ff = tmp_path / "ffmpeg.exe"
    ff.write_bytes(b"ff")

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout="", stderr="[Parsed_showinfo_0] n:1 pts_time:2.400\n"
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    tpad_spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=5_000,
            source_out_ms=7_400,
            duration_ms=2_400,
            sentences=(_dummy_sentence(5_000, 7_400),),
            video_head_freeze_ms=40,
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=8_000,
            source_out_ms=10_000,
            duration_ms=2_000,
            sentences=(_dummy_sentence(8_000, 10_000),),
        ),
    )
    cuts = detect_exact_assembled_cuts_ms(src, tpad_spans, fps=25.0, ffmpeg=ff)
    assert cuts == (2_400,)
    assert seen_cmds
    fc = seen_cmds[0][seen_cmds[0].index("-filter_complex") + 1]
    assert "tpad=start_mode=clone" in fc
    assert "[v_concat]scale=320:-2,fps=25,select=" in fc

    # Plain tuple spans and mixed (AssemblySpan(tpad), tuple) also work without crashing!
    cuts_tuple = detect_exact_assembled_cuts_ms(src, ((5_000, 7_400), (8_000, 10_000)), ffmpeg=ff)
    assert cuts_tuple == (2_400,)
    cuts_mixed = detect_exact_assembled_cuts_ms(src, (tpad_spans[0], (8_000, 10_000)), ffmpeg=ff)
    assert cuts_mixed == (2_400,)

    # Non-semantic compile_v8_clip slices episode_proxy and passes assembled_proxy_mp4!
    proxy_mp4 = tmp_path / "episode_proxy_640p.mp4"
    proxy_mp4.write_bytes(b"proxy640")
    wav = _make_wav(tmp_path / "ep.wav")
    ep_proxy = EpisodeMediaProxy(
        source_video=src,
        proxy_video_640p=proxy_mp4,
        episode_wav_48k=wav,
        source_width=3840,
        source_height=2160,
        proxy_width=640,
        proxy_height=360,
        fps=25.0,
        duration_ms=20_000,
        hwaccel_used="cuda",
    )
    words = (
        Word("Hello", 0, 500, 0.98),
        Word("world.", 550, 1_100, 0.98),
    )
    sliced_targets: list[Path] = []
    seen_detect_kwargs: list[dict[str, Any]] = []

    def _fake_slice(_ep: Any, _spans: Any, out_p: Path, **_kw: Any) -> Path:
        out_p.write_bytes(b"sliced-proxy")
        sliced_targets.append(out_p)
        return out_p

    def _fake_detect(_v: Any, spans_arg: Any, **kw: Any) -> tuple[int, ...]:
        seen_detect_kwargs.append({"spans": spans_arg, **kw})
        return ()

    monkeypatch.setattr(compiler_mod, "slice_proxy_spans_fast", _fake_slice)
    monkeypatch.setattr(compiler_mod, "detect_exact_assembled_cuts_ms", _fake_detect)
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=3840,
            source_height=2160,
            source_fps=25.0,
            effective_duration_ms=4_400,
            effective_words=words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=tpad_spans,
            clip_wav_path=wav,
            proxy_mp4_path=proxy_mp4,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )

    def _fake_subs(_self: Any, **kw: Any) -> SubtitleArtifact:
        out_d: Path = kw["out_dir"]
        out_d.mkdir(parents=True, exist_ok=True)
        ass_p = out_d / f"{kw['script'].clip_id}.v8.ass"
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1)

    def _fake_media(_self: Any, **kw: Any) -> Path:
        mp4_p: Path = kw["output_mp4"]
        mp4_p.write_bytes(b"mp4")
        return mp4_p

    monkeypatch.setattr(compiler_mod.DefaultV8SubtitleRenderer, "render_subtitles", _fake_subs)
    monkeypatch.setattr(compiler_mod.DefaultV8ClipRenderer, "render_clip_media", _fake_media)

    class _DirA:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(clip_id=kw["clip_id"], hook_title_ckb="Hello World")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    compile_v8_clip(
        source_mp4=src,
        clip_id="a1-proxy-cuts",
        clip_in_ms=5_000,
        clip_out_ms=10_000,
        words=words,
        out_dir=tmp_path / "out_a1",
        config=V8CompileConfig(
            language="en",
            sub_engine="libass",
            ffmpeg=ff,
            episode_proxy=ep_proxy,
            enable_asd=False,
            enable_grill=False,
            enable_critique=False,
            enable_local_vlm=False,
        ),
        director=_DirA(),
    )
    assert len(sliced_targets) == 1
    assert sliced_targets[0].name == "clip_assembled_cuts_proxy.mp4"
    assert len(seen_detect_kwargs) == 1
    assert seen_detect_kwargs[0]["assembled_proxy_mp4"] == sliced_targets[0]
    assert seen_detect_kwargs[0]["spans"] == tpad_spans


def test_group_a_offline_discovery_condense_target_max_ms_blocks_2sent_overlength(
    tmp_path: Path,
) -> None:
    """condense_target_max_ms rejects 2-sentence spans >target while keeping >=3-sentence spans."""

    def _sent(toks: list[str], s_ms: int, e_ms: int) -> Sentence:
        step = max(1, (e_ms - s_ms) // len(toks))
        return Sentence(
            words=tuple(
                Word(t, s_ms + i * step, min(e_ms, s_ms + (i + 1) * step), 0.98)
                for i, t in enumerate(toks)
            ),
            complete=True,
        )

    # Pair (0, 1) is 2 sentences totaling 69.5s (> 58s condense_target_max_ms -> rejected).
    # Triple (2, 3, 4) is 3 sentences totaling 62s (with (2,3)=20s < 28s min, so (2,3,4) wins!).
    sentences = (
        _sent(["First", "long", "sentence."], 0, 34_000),
        _sent(["Second", "long", "sentence."], 34_500, 69_500),
        _sent(["Third", "clean", "hook."], 110_000, 120_000),
        _sent(["Fourth", "middle", "detail."], 120_500, 130_000),
        _sent(["Fifth", "strong", "payoff."], 130_500, 172_000),
    )
    wav = _make_wav(tmp_path / "cond_guard.wav", duration_s=1.0)
    arcs = discover_viral_arcs_offline(
        sentences,
        wav,
        max_clips=3,
        min_duration_ms=28_000,
        max_duration_ms=95_000,
        min_separation_ms=5_000,
        language="en",
        condense_target_max_ms=58_000,
    )
    assert arcs
    for idxs, _score, _reason in arcs:
        span_ms = sentences[idxs[-1]].end_ms - sentences[idxs[0]].start_ms
        assert not (len(idxs) < 3 and span_ms > 58_000)
    assert any(idxs == (2, 3, 4) for idxs, _, _ in arcs)


# ---------------------------------------------------------------------------
# Group B: OCR3 Batch 1 (100% CPU-only line coverage on render.py new lines!)
# ---------------------------------------------------------------------------


def test_group_b_render_encoder_available_gpu_index_no_nvenc_neg_cache_and_buildconf_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers every changed line in render.py encoder_available & buildconf probe."""
    render_mod.clear_render_probe_caches()
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"ff")

    with pytest.raises(ValueError, match="gpu_index"):
        encoder_available(Encoder.NVENC, fake_ff, gpu_index=-1)

    nvenc_calls: list[list[str]] = []
    nvenc_succeed = False

    def _nvenc_probe(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        nvenc_calls.append(list(cmd))
        if nvenc_succeed:
            Path(cmd[-1]).write_bytes(b"mp4bytes")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"busy")

    monkeypatch.setattr(subprocess, "run", _nvenc_probe)
    # 1. NVENC failure is NOT cached; next call re-probes and succeeds with ["-gpu", "1"].
    assert encoder_available(Encoder.NVENC, fake_ff, gpu_index=1) is False
    nvenc_succeed = True
    assert encoder_available(Encoder.NVENC, fake_ff, gpu_index=1) is True
    assert encoder_available(Encoder.NVENC, fake_ff, gpu_index=1) is True  # cached hit!
    assert len(nvenc_calls) == 2
    assert nvenc_calls[0][nvenc_calls[0].index("-gpu") + 1] == "1"

    # 2. X264 negative probe remains cached (preserving existing behavior).
    x264_calls = 0

    def _x264_fail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal x264_calls
        x264_calls += 1
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"err")

    monkeypatch.setattr(subprocess, "run", _x264_fail)
    assert encoder_available(Encoder.X264, fake_ff) is False
    assert encoder_available(Encoder.X264, fake_ff) is False
    assert x264_calls == 1

    # 3. _probe_ffmpeg_version_and_buildconf rejects non-zero buildconf exit code without caching.
    def _bad_buildconf(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="buildconf fail")

    monkeypatch.setattr(subprocess, "run", _bad_buildconf)
    with pytest.raises(RenderError, match="buildconf"):
        render_mod._probe_ffmpeg_version_and_buildconf(fake_ff)

    # 4. render_clip forwards gpu_index=1 to encoder_available (covering render.py:2894).
    from hawedit.boundary import BoundaryInputs, fuse_boundary
    from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance, Qc
    from hawedit.judge import KURDISH_EDITORIAL_JUDGE
    from hawedit.transcripts import AsrProvenance

    seen_gpu_idx: list[int | None] = []
    monkeypatch.setattr(
        render_mod,
        "_probe_ffmpeg_version_and_buildconf",
        lambda _b: ("ffmpeg version 8.1", "--enable-libass --enable-harfbuzz"),
    )
    monkeypatch.setattr(render_mod, "linked_libraries", lambda _b: frozenset({"libass"}))
    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda _bc, _libs: None)

    def _capture_enc(enc: Encoder, _b: Path, *, gpu_index: int | None = None) -> bool:
        assert enc is Encoder.NVENC
        seen_gpu_idx.append(gpu_index)
        return False

    monkeypatch.setattr(render_mod, "encoder_available", _capture_enc)
    src_vid = tmp_path / "src.mp4"
    src_vid.write_bytes(b"mp4")
    ass_f = tmp_path / "c.ass"
    ass_f.write_text("[Script Info]\n", encoding="utf-8")
    fonts_d = tmp_path / "fonts"
    fonts_d.mkdir()
    boundary = fuse_boundary(
        BoundaryInputs(anchor_in_ms=0, anchor_out_ms=5_000, sentence_complete=True)
    )
    clip_obj = Clip(
        clip_id="gpu-fwd",
        media_id="ep-gpu-fwd",
        media_sha256="a" * 64,
        in_ms=boundary.final_in_ms,
        out_ms=boundary.final_out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=boundary,
        transcript=ClipTranscript(
            raw_ckb="سڵاو.",
            norm_ckb="سڵاو.",
            en_aux=None,
            words=(),
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=1.0,
            misleading_edit_risk=0.0,
            cultural_landing=0.8,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="سڵاو.",
            description_ckb="سڵاو.",
            crop_target="9:16",
            caption_style="word_highlight",
            durations=(30,),
        ),
        qc=Qc(
            auto_pass=True,
            flags=(),
            human_reviewed=True,
            reviewed_by="ocr3-test",
            reviewed_at="2026-12-11T00:00:00Z",
            reviewed_sha256="0" * 64,
        ),
        provenance=Provenance.current(),
    )
    with pytest.raises(RenderError, match="has no h264_nvenc encoder"):
        render_mod.render_clip(
            clip_obj,
            src_vid,
            ass_f,
            fonts_d,
            tmp_path / "out.mp4",
            1920,
            1080,
            encoder=Encoder.NVENC,
            ffmpeg=fake_ff,
            for_review=True,
            gpu_index=1,
        )
    assert seen_gpu_idx == [1]
    monkeypatch.setattr(render_mod, "encoder_available", lambda _e, _b: False)
    with pytest.raises(RenderError, match="has no h264_nvenc encoder"):
        render_mod.render_clip(
            clip_obj,
            src_vid,
            ass_f,
            fonts_d,
            tmp_path / "out_none.mp4",
            1920,
            1080,
            encoder=Encoder.NVENC,
            ffmpeg=fake_ff,
            for_review=True,
        )
    render_mod.clear_render_probe_caches()


def test_group_b_vignette_png_posix_uid_scoping_symlink_reparse_and_png_sig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers every changed line in render.py get_or_create_vignette_png & helpers on CPU."""
    render_mod._VIGNETTE_PNG_CACHE.clear()
    real_lstat = os.lstat

    # 1. POSIX UID-scoped default cache dir (emulated on Windows too via monkeypatch os.getuid).
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    def _lstat_uid1000(path: Any) -> Any:
        st = real_lstat(path)
        return types.SimpleNamespace(
            st_mode=st.st_mode,
            st_size=st.st_size,
            st_uid=1000,
            st_file_attributes=0,
        )

    monkeypatch.setattr(os, "lstat", _lstat_uid1000)
    p1 = get_or_create_vignette_png(16, 16)
    assert p1.parent == tmp_path / "hawedit_vignette_cache_1000"
    assert p1.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    # Memory cache hit with valid PNG header.
    assert get_or_create_vignette_png(16, 16) == p1

    # 2. Bad PNG signature triggers regeneration cleanly.
    render_mod._VIGNETTE_PNG_CACHE.clear()
    p1.write_bytes(b"NOTAPNG!" + b"\x00" * 64)
    p2 = get_or_create_vignette_png(16, 16)
    assert p2.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    # 3. OSError during PNG signature read returns False and regenerates cleanly.
    render_mod._VIGNETTE_PNG_CACHE.clear()
    orig_open = Path.open
    failed_once = False

    def _flaky_open(self: Path, *a: Any, **kw: Any) -> Any:
        nonlocal failed_once
        if self == p1 and not failed_once and a and a[0] == "rb":
            failed_once = True
            raise OSError("transient read error")
        return orig_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", _flaky_open)
    assert get_or_create_vignette_png(16, 16) == p1
    assert failed_once is True
    monkeypatch.setattr(Path, "open", orig_open)

    # 4. Non-directory root rejected.
    render_mod._VIGNETTE_PNG_CACHE.clear()
    file_root = tmp_path / "not_a_dir"
    file_root.write_bytes(b"x")
    with pytest.raises(RenderError, match="not a directory"):
        get_or_create_vignette_png(16, 16, cache_dir=file_root)

    # 5. Symlink / reparse point rejected.
    render_mod._VIGNETTE_PNG_CACHE.clear()
    sym_root = tmp_path / "sym_root"
    sym_root.mkdir()
    monkeypatch.setattr(
        os,
        "lstat",
        lambda _p: types.SimpleNamespace(
            st_mode=stat.S_IFLNK | 0o777, st_size=0, st_uid=1000, st_file_attributes=0
        ),
    )
    with pytest.raises(RenderError, match="symlink/reparse"):
        get_or_create_vignette_png(16, 16, cache_dir=sym_root)

    # 6. Foreign st_uid rejected.
    render_mod._VIGNETTE_PNG_CACHE.clear()
    monkeypatch.setattr(
        os,
        "lstat",
        lambda _p: types.SimpleNamespace(
            st_mode=stat.S_IFDIR | 0o755, st_size=0, st_uid=9999, st_file_attributes=0
        ),
    )
    with pytest.raises(RenderError, match="owned by uid 9999"):
        get_or_create_vignette_png(16, 16, cache_dir=sym_root)

    # 7. Non-POSIX fallback (no os.getuid) uses unsuffixed hawedit_vignette_cache dir.
    monkeypatch.delattr(os, "getuid", raising=False)
    monkeypatch.setattr(os, "lstat", real_lstat)
    render_mod._VIGNETTE_PNG_CACHE.clear()
    p_win = get_or_create_vignette_png(16, 16)
    assert p_win.parent == tmp_path / "hawedit_vignette_cache"
    assert p_win.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    render_mod._VIGNETTE_PNG_CACHE.clear()


def test_group_b_detect_cuda_gpu_indices_ttl_cuda_visible_devices_and_na(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """detect_cuda_gpu_indices respects CUDA_VISIBLE_DEVICES, [N/A], non-finite, and 10s TTL."""
    clear_cuda_hwdecode_probe_cache()
    calls = 0
    now_t = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now_t)

    def _run_out(out: str) -> Any:
        def _fake(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        return _fake

    # Empty / -1 / none CUDA_VISIBLE_DEVICES -> () without spawning nvidia-smi.
    monkeypatch.setattr(subprocess, "run", _run_out("0, 12000\n1, 12000\n"))
    for hidden in ("", "-1", "none"):
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", hidden)
        assert detect_cuda_gpu_indices() == ()
    assert calls == 0

    # Physical IDs remapped to logical 0..k-1 and VRAM filtered on remapped entries.
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1,2")
    monkeypatch.setattr(subprocess, "run", _run_out("0, 12000\n1, 12000\n2, 400\n"))
    assert detect_cuda_gpu_indices() == (0,)
    assert calls == 1
    # Within 10s TTL -> cached!
    now_t = 105.0
    assert detect_cuda_gpu_indices() == (0,)
    assert calls == 1
    # Past 10s TTL -> re-probes!
    now_t = 112.0
    assert detect_cuda_gpu_indices() == (0,)
    assert calls == 2

    # [N/A] treated as free_mib=None (eligible); NaN / negative rejected.
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(subprocess, "run", _run_out("0, [N/A]\n1, [Not Supported]\n"))
    assert detect_cuda_gpu_indices() == (0, 1)
    monkeypatch.setattr(subprocess, "run", _run_out("0, nan\n"))
    assert detect_cuda_gpu_indices() == ()
    monkeypatch.setattr(subprocess, "run", _run_out("0, -5\n"))
    assert detect_cuda_gpu_indices() == ()
    clear_cuda_hwdecode_probe_cache()


def test_group_b_episode_proxy_single_gpu_device_and_dual_gpu_popen_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-GPU proxy pins device/gpu; dual-GPU Popen terminates live siblings on error."""
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"video")
    monkeypatch.setattr(proxy_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "probe_cuda_hwdecode_supported", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "probe_cuda_scale_filter_supported", lambda *_a, **_kw: True)

    # 1. Single-GPU short clip uses VRAM-selected gpu_indices[0] == 1.
    monkeypatch.setattr(
        proxy_mod,
        "_probe_video_metadata",
        lambda *_a, **_kw: ("vp9", 1920, 1080, 120_000, "yuv420p"),
    )
    monkeypatch.setattr(proxy_mod, "detect_cuda_gpu_indices", lambda: (1,))
    seen_single: list[list[str]] = []

    def _fake_single_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_single.append(list(cmd))
        for tok in cmd:
            if tok.endswith(".proxy.mp4"):
                Path(tok).write_bytes(b"proxy-bytes")
            elif tok.endswith(".audio.wav"):
                Path(tok).write_bytes(b"RIFF" + b"\x00" * 64)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_single_run)
    build_or_load_episode_proxy(
        src, tmp_path / "single_gpu", ffmpeg=Path("ffmpeg"), hwdecode="cuda"
    )
    assert seen_single
    c = seen_single[0]
    assert c[c.index("-hwaccel_device") + 1] == "1"
    assert c[c.index("-gpu") + 1] == "1"

    # 2. Dual-GPU Popen path terminates live siblings immediately on first failure.
    monkeypatch.setattr(
        proxy_mod,
        "_probe_video_metadata",
        lambda *_a, **_kw: ("vp9", 3840, 2160, 1_200_000, "yuv420p"),
    )
    monkeypatch.setattr(proxy_mod, "detect_cuda_gpu_indices", lambda: (0, 1))
    terminated_cmds: list[str] = []
    sibling_started = threading.Event()

    class _FakePopen:
        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            self.cmd = list(cmd)
            self.returncode: int | None = None
            self._term = threading.Event()
            self._is_fail = cmd[-1].endswith(".part1.mp4")

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            terminated_cmds.append(Path(self.cmd[-1]).name)
            self.returncode = -15
            self._term.set()

        def kill(self) -> None:
            self.terminate()

        def wait(self, timeout: float | None = None) -> int:
            self._term.wait(timeout=timeout)
            return self.returncode if self.returncode is not None else -15

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            _ = timeout
            if self._is_fail:
                sibling_started.wait(timeout=2.0)
                self.returncode = 1
                return "", "gpu1 boom"
            sibling_started.set()
            self._term.wait(timeout=3.0)
            if self.returncode is None:
                self.returncode = 0
            return "", ""

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    with pytest.raises(EpisodeProxyError, match="GPU 1 half 1"):
        build_or_load_episode_proxy(
            src, tmp_path / "dual_cancel", ffmpeg=Path("ffmpeg"), hwdecode="cuda"
        )
    assert terminated_cmds  # live sibling(s) were actively terminated!


def test_group_b_cli_client_pack_finally_cleans_overlay_and_mirage_ram_monotonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v8 CLI --client-pack finally unlinks temp overlay on error; mirage pool is monotonic."""
    from hawedit.v8 import __main__ as v8_main

    # 1. Mirage pool size monotonic when RAM rises from 16 GiB to 64 GiB.
    monkeypatch.delenv("HAWEDIT_MIRAGE_WORKERS", raising=False)
    monkeypatch.delenv("HAWEDIT_MIRAGE_POOL_SIZE", raising=False)
    for cpus in (1, 4, 8, 12, 16, 32, 64):
        monkeypatch.setattr(os, "cpu_count", lambda c=cpus: c)
        monkeypatch.setattr(mirage_mod, "_detect_total_ram_bytes", lambda: 16 * 1024**3)
        low_ram = mirage_mod.resolve_mirage_pool_size()
        monkeypatch.setattr(mirage_mod, "_detect_total_ram_bytes", lambda: 64 * 1024**3)
        high_ram = mirage_mod.resolve_mirage_pool_size()
        assert high_ram >= low_ram

    # 2. v8 CLI --client-pack finally block unlinks temp overlay + band metadata on pack error.
    src = tmp_path / "cli_src.mp4"
    src.write_bytes(b"mp4")
    tx = tmp_path / "cli_tx.json"
    tx.write_text(
        json.dumps(
            {
                "words": [
                    {"w": "Hello", "start_ms": 0, "end_ms": 500, "conf": 0.98},
                    {"w": "world.", "start_ms": 500, "end_ms": 1_000, "conf": 0.98},
                ]
            }
        ),
        encoding="utf-8",
    )
    out_d = tmp_path / "cli_out"
    out_d.mkdir()
    ov_path = tmp_path / "temp_stage.v8.overlay.mov"
    ov_path.write_bytes(b"mov")
    band_meta = overlay_band_metadata_path(ov_path)
    band_meta.write_text("{}", encoding="utf-8")

    fake_res = types.SimpleNamespace(
        clip_id="c1",
        output_mp4=out_d / "c1.v8.mp4",
        script=DirectorScript(clip_id="c1", hook_title_ckb="Hello World"),
        script_path=out_d / "c1.director.json",
        repaired_words=(),
        subtitles=SubtitleArtifact(
            engine="skia", ass_path=out_d / "c1.v8.ass", overlay_path=ov_path, chunk_count=1
        ),
        effective_fps=25.0,
        cold_open_end_ms=None,
        retained_intervals_ms=((0, 1_000),),
        otio_path=None,
        director_backend="offline",
        sub_engine="skia",
    )
    monkeypatch.setattr(v8_main, "compile_v8_clip", lambda **_kw: fake_res)
    monkeypatch.setattr(
        v8_main,
        "write_client_delivery_pack",
        lambda *_a, **_kw: (_ for _ in ()).throw(DeliveryPackError("disk full")),
    )
    rc = v8_main.main(
        [
            str(src),
            "--transcript",
            str(tx),
            "--sentences",
            "0-0",
            "--out-dir",
            str(out_d),
            "--director",
            "offline",
            "--client-pack",
        ]
    )
    assert rc == 2
    assert not ov_path.exists()
    assert not band_meta.exists()


# ---------------------------------------------------------------------------
# Group C: OCR3 Batch 3B (episode.py, story_editor.py, hawedit_stress_monitor.py)
# ---------------------------------------------------------------------------


def test_group_c_episode_stage1_abort_broll_rollback_and_legacy_reserve_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage-1 error cancels proxy pool; reserve DeliveryPackError never aborts primary clips."""
    src = tmp_path / "c1_ep.mp4"
    src.write_bytes(b"mp4")
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"ff")
    wav = _make_wav(tmp_path / "c1_ep.wav")
    tx = tmp_path / "c1_tx.json"

    tx_words: list[dict[str, Any]] = []
    t_ms = 0
    for s_idx in range(3):
        for w_i in range(6):
            tok = f"word{s_idx}_{w_i}." if w_i == 5 else f"word{s_idx}_{w_i}"
            tx_words.append({"w": tok, "start_ms": t_ms, "end_ms": t_ms + 700, "conf": 0.98})
            t_ms += 750
        t_ms += 1_000
    tx.write_text(json.dumps({"words": tx_words}), encoding="utf-8")

    monkeypatch.setattr(episode_mod, "detect_cuda_gpu_indices", lambda: (0, 1))
    monkeypatch.setattr(episode_mod, "probe_duration_ms", lambda _p, _f: 25_000)
    monkeypatch.setattr(episode_mod, "extract_audio", lambda *_a, **_kw: wav)
    monkeypatch.setattr(
        episode_mod,
        "build_or_load_episode_proxy",
        lambda *_a, **_kw: EpisodeMediaProxy(
            source_video=src,
            proxy_video_640p=src,
            episode_wav_48k=wav,
            source_width=1920,
            source_height=1080,
            proxy_width=640,
            proxy_height=360,
            fps=25.0,
            duration_ms=25_000,
            hwaccel_used="cuda",
        ),
    )
    monkeypatch.setattr(
        episode_mod,
        "discover_viral_arcs_offline",
        lambda *_a, **_kw: [
            ((0,), 0.95, "arc-1"),
            ((1,), 0.90, "arc-2"),
            ((2,), 0.85, "arc-3-failing-reserve"),
        ],
    )

    progress_events: list[tuple[str, str, int]] = []
    shared_broll_sets: list[set[str]] = []

    def _fake_compile(**kw: Any) -> Any:
        cid: str = kw["clip_id"]
        cfg_in: V8CompileConfig = kw["config"]
        out_d: Path = kw["out_dir"]
        out_d.mkdir(parents=True, exist_ok=True)
        mp4_p = out_d / f"{cid}.v8.mp4"
        ass_p = out_d / f"{cid}.v8.ass"
        mp4_p.write_bytes(b"mp4")
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        b_id = f"broll_{cid}"
        if cfg_in._shared_used_broll_ids is not None and cfg_in._shared_used_broll_lock:
            with cfg_in._shared_used_broll_lock:
                cfg_in._shared_used_broll_ids.add(b_id)
                shared_broll_sets.append(cfg_in._shared_used_broll_ids)
        return types.SimpleNamespace(
            clip_id=cid,
            output_mp4=mp4_p,
            script=DirectorScript(clip_id=cid, hook_title_ckb=f"Hook {cid}"),
            script_path=out_d / f"{cid}.director.json",
            repaired_words=kw["words"],
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="offline",
            sub_engine="libass",
            grill_report=None,
            retained_intervals_ms=((kw["clip_in_ms"], kw["clip_out_ms"]),),
            effective_fps=25.0,
            cold_open_end_ms=None,
            editorial_plan_path=None,
            otio_path=None,
            camera_plan_path=None,
            speech_rescue=None,
            lut_applied=None,
            used_broll_asset_ids=(b_id,),
        )

    def _fake_pack(compile_res: Any, **_kw: Any) -> ClientDeliveryPack:
        cid = compile_res.clip_id
        if "-r03-" in cid:
            raise DeliveryPackError("reserve pack boom")
        out_p = compile_res.output_mp4
        for suf in (".v8.srt", ".v8.edl", ".v8.otio", ".v8.cover.png", ".v8.social.zip"):
            out_p.with_name(f"{cid}{suf}").write_bytes(b"ok")
        compile_res.script_path.write_text("{}", encoding="utf-8")
        return ClientDeliveryPack(
            clip_id=cid,
            mp4_path=out_p,
            srt_path=out_p.with_name(f"{cid}.v8.srt"),
            edl_path=out_p.with_name(f"{cid}.v8.edl"),
            otio_path=out_p.with_name(f"{cid}.v8.otio"),
            cover_png_path=out_p.with_name(f"{cid}.v8.cover.png"),
            director_json_path=compile_res.script_path,
            grill_json_path=None,
            social_zip_path=out_p.with_name(f"{cid}.v8.social.zip"),
            hook_title_ckb=compile_res.script.hook_title_ckb,
            duration_ms=5_000,
            overlay_cleaned=True,
            overlay_bytes_reclaimed=0,
            grill_passed=True,
        )

    monkeypatch.setattr(episode_mod, "compile_v8_clip", _fake_compile)
    monkeypatch.setattr(episode_mod, "_REAL_COMPILE_V8_CLIP", _fake_compile)
    monkeypatch.setattr(episode_mod, "write_client_delivery_pack", _fake_pack)
    monkeypatch.setattr(episode_mod, "verify_client_pack_complete", lambda _p: None)
    monkeypatch.setattr(
        episode_mod,
        "write_client_review_html",
        lambda _packs, path, **_kw: (path.write_text("<html></html>", encoding="utf-8"), path)[1],
    )

    out_dir = tmp_path / "out_reserve_iso"
    res = compile_v8_episode(
        source=src,
        out_dir=out_dir,
        transcript_path=tx,
        config=V8EpisodeConfig(
            director="offline",
            language="en",
            max_clips=2,
            min_duration_ms=2_000,
            max_duration_ms=15_000,
            overgenerate_candidates=True,
            ffmpeg=fake_ff,
            enable_asd=False,
            enable_local_vlm=False,
        ),
        on_progress=lambda st, ev, pct: progress_events.append((st, ev, pct)),
    )
    assert len(res.clips) == 2
    assert all(pct <= 90 for _, ev, pct in progress_events if ev == "started")
    assert not any("-r03-" in p.name for p in out_dir.iterdir() if p.is_file())
    if shared_broll_sets:
        assert not any("-r03-" in aid for aid in shared_broll_sets[0])

    # Stage-1 ASR failure shuts down proxy_overlap_pool without blocking on a hung proxy build!
    release_proxy = threading.Event()
    proxy_started = threading.Event()

    def _hung_proxy(*_a: Any, **_kw: Any) -> EpisodeMediaProxy:
        proxy_started.set()
        release_proxy.wait(timeout=10.0)
        raise EpisodeProxyError("cancelled")

    monkeypatch.setattr(episode_mod, "build_or_load_episode_proxy", _hung_proxy)
    t0 = time.monotonic()
    try:
        with pytest.raises(episode_mod.V8EpisodeError, match="asr boom"):
            compile_v8_episode(
                source=src,
                out_dir=tmp_path / "out_stage1_abort",
                asr_runner=lambda _s, _w: (_ for _ in ()).throw(
                    episode_mod.V8EpisodeError("asr boom")
                ),
                config=V8EpisodeConfig(
                    director="offline",
                    language="en",
                    max_clips=1,
                    ffmpeg=fake_ff,
                    enable_asd=False,
                    enable_local_vlm=False,
                ),
            )
        elapsed_s = time.monotonic() - t0
        assert elapsed_s < 2.0
    finally:
        release_proxy.set()


def test_group_c_story_editor_en_cold_open_discourse_and_2clause_conditional() -> None:
    """Verifies EN cold-open boundary/possessive/discourse guards and 2-clause CKB conditionals."""

    def _mk(toks: list[str], step_ms: int = 420, gap_ms: int = 40) -> tuple[Word, ...]:
        out: list[Word] = []
        t = 0
        for tok in toks:
            out.append(Word(tok, t, t + step_ms, 0.98))
            t += step_ms + gap_ms
        return tuple(out)

    # 1. Mid-sentence proper noun after possessive 'our' (no pause) is rejected for EN cold open.
    poss_words = _mk(
        [
            "Floods",
            "hit",
            "many",
            "towns.",
            "Protecting",
            "our",
            "Devon",
            "homes",
            "costs",
            "billions",
            "every",
            "year.",
        ]
    )
    poss_rec = MultiCutStoryRecipe(
        story_id="en-poss",
        hook_title_ckb="Devon Flood Costs",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, len(poss_words) - 1, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    co = synthesize_cold_open_span(poss_words, poss_rec, language="en")
    assert co is None or poss_words[co.start_word_idx].w != "Devon"

    # 2. _cold_open_subject_closure_ok rejects English contrastive/referent starters.
    contrast_ws = _mk(["However,", "storms", "destroyed", "coastal", "homes."])
    assert _cold_open_subject_closure_ok(
        contrast_ws, 0, len(contrast_ws) - 1, frozenset(), language="en"
    ) == (False, -10)

    # 3. _ends_on_unclosed_conditional accepts complete 2-clause Kurdish conditional while still
    #    catching single-clause unclosed subjunctive conditionals.
    complete_2clause = _mk(["ئەگەر", "زوو", "بڕۆیت،", "دەبێت", "کێشەت", "نەبێت"])
    assert _ends_on_unclosed_conditional(complete_2clause, 0, len(complete_2clause) - 1) is None
    unclosed_1clause = _mk(["ئەگەر", "کێشەت", "نەبێت"])
    assert _ends_on_unclosed_conditional(unclosed_1clause, 0, len(unclosed_1clause) - 1) == 0

    # 4. Tail coalesce: 3 spans (cold_open + body ending on dangling 'and' + <900ms tail):
    #    - gap <= 1_500 ms -> coalesces prev_span + last_span cleanly while keeping cold_open.
    #    - gap > 1_500 ms -> breaks rather than popping last_span and exposing dangling 'and'.
    tail_words = (
        Word("Big", 0, 400, 0.98),
        Word("shift", 450, 900, 0.98),
        Word("comes", 950, 1_400, 0.98),
        Word("today.", 1_450, 2_000, 0.98),
        Word("Cities", 2_500, 3_000, 0.98),
        Word("plan", 3_050, 3_500, 0.98),
        Word("and", 3_550, 4_000, 0.98),
        Word("uh", 4_300, 4_700, 0.98),
        Word("thrive.", 5_100, 5_600, 0.98),  # gap from 'and' = 1_100ms <= 1_500ms, dur < 900ms!
        Word("end.", 7_600, 8_100, 0.98),  # gap from 'and' = 3_600ms > 1_500ms, dur < 900ms!
    )
    rec_coal = MultiCutStoryRecipe(
        story_id="en-tail-coal",
        hook_title_ckb="Cities Plan And Thrive",
        keep_spans=(
            WordSpan(0, 3, "hook"),
            WordSpan(4, 6, "escalation"),
            WordSpan(8, 8, "payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
        cold_open_span=WordSpan(0, 3, "cold_open"),
    )
    tl_coal = compile_story_to_assembly_spans(
        tail_words, rec_coal, auto_prune_fillers=False, language="en"
    )
    assert tl_coal.assembly_spans[0].role == "cold_open"
    assert tl_coal.remapped_words[-1].w == "thrive."
    assert len(tl_coal.assembly_spans) == 3  # cold_open + hook + coalesced escalation+tail!

    rec_break = MultiCutStoryRecipe(
        story_id="en-tail-break",
        hook_title_ckb="Cities Plan And End",
        keep_spans=(
            WordSpan(0, 3, "hook"),
            WordSpan(4, 6, "escalation"),
            WordSpan(9, 9, "payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
        cold_open_span=WordSpan(0, 3, "cold_open"),
    )
    tl_break = compile_story_to_assembly_spans(
        tail_words, rec_break, auto_prune_fillers=False, language="en"
    )
    assert tl_break.remapped_words[-1].w == "end."  # did NOT pop to expose dangling 'and'!


def test_group_c_stress_monitor_curly_quotes_raw_cond_en_openers_and_lang_mismatch(
    tmp_path: Path,
) -> None:
    """Stress monitor strips curly quotes, preserves raw conds, narrows EN openers, checks lang."""
    mon = _load_stress_monitor()

    # 1. Curly quotes stripped cleanly.
    assert mon._clean_token("\u201cHello\u201d") == "Hello"
    assert mon._clean_token("\u2018world\u2019") == "world"

    # 2. Complete 2-clause CKB conditional with comma preserved in raw tokens is NOT flagged.
    ckb_2clause_srt = tmp_path / "ckb_2clause.v8.srt"
    ckb_2clause_srt.write_text(
        "1\n00:00:00,000 --> 00:00:03,000\nئەگەر زوو بڕۆیت، دەبێت کێشەت نەبێت.\n",
        encoding="utf-8",
    )
    assert mon._find_srt_dangling_clauses(ckb_2clause_srt, language="ckb") == []

    # 3. EN interrogative/preposition openers pass while true dangling conjunctions fail.
    en_good_srt = tmp_path / "en_good.v8.srt"
    en_good_srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\nHow modern grids survive extreme floods.\n",
        encoding="utf-8",
    )
    assert mon._find_srt_dangling_clauses(en_good_srt, language="en") == []
    en_bad_srt = tmp_path / "en_bad.v8.srt"
    en_bad_srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\nAnd they never recovered from it.\n",
        encoding="utf-8",
    )
    assert len(mon._find_srt_dangling_clauses(en_bad_srt, language="en")) == 1

    # 4. Bit 3 catches language metadata mismatch AND transcript-language mismatch.
    mismatch_data: dict[str, Any] = {
        "language": "ckb",
        "words": [
            {"w": "Engineers", "start_ms": 0, "end_ms": 400, "conf": 0.98},
            {"w": "protect", "start_ms": 420, "end_ms": 800, "conf": 0.98},
            {"w": "coastal", "start_ms": 820, "end_ms": 1_200, "conf": 0.98},
            {"w": "cities.", "start_ms": 1_220, "end_ms": 1_600, "conf": 0.98},
        ],
    }
    bit3_meta, _ = mon._check_bit_3_kurdish_sorani(
        mismatch_data,
        srt_path=en_good_srt,
        ass_path=tmp_path / "missing.ass",
        require_client_pack=False,
        language="en",
    )
    assert bit3_meta.passed is False
    assert "language metadata" in bit3_meta.summary

    mismatch_body: dict[str, Any] = {
        "language": "en",
        "words": [
            {"w": "ئەمە", "start_ms": 0, "end_ms": 400, "conf": 0.98},
            {"w": "بەڕاستی", "start_ms": 420, "end_ms": 800, "conf": 0.98},
            {"w": "گرنگە.", "start_ms": 820, "end_ms": 1_200, "conf": 0.98},
        ],
    }
    bit3_det, _ = mon._check_bit_3_kurdish_sorani(
        mismatch_body,
        srt_path=ckb_2clause_srt,
        ass_path=tmp_path / "missing.ass",
        require_client_pack=False,
        language="en",
    )
    assert bit3_det.passed is False
    assert "detected transcript language" in bit3_det.summary
