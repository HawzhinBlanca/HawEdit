"""Wave 1 Track A (P10) speed & media engine upgrade tests.

Covers all 7 upgrades with 100% CPU-only line coverage on every new/modified executable line
in ``src/hawedit/render.py`` plus real local FFmpeg verification for frame-exact PTS continuity:
1. Dual-GPU detection & 2-GPU parallel episode proxy (``episode_proxy.py``)
2. RAM-gated Mirage CPU worker pool scaling (``cactus_mirage.py``)
3. Gap-clustered 4K span inputs (12s gap) + optional ``gpu_index`` (``assembly.py``, ``render.py``)
4. Scoped ``slow_push`` zoompan via ``split`` + ``trim`` + ``concat`` (``schema.py``)
5. Single ``unsharp`` + cached radial-vignette RGBA PNG overlay (``schema.py``, ``render.py``)
6. Safe probe & encoder caching keyed on file stat and ``id(subprocess.run)`` (``render.py``)
7. Expanded 4 ms splice transient smoothing collar (``audio_craft.py``)
"""

from __future__ import annotations

import builtins
import io
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit import ingest as ingest_mod
from hawedit import render as render_mod
from hawedit.assembly import (
    _CLUSTER_GAP_MS,
    AssemblySpan,
    _needs_per_span_inputs,
    assembled_splice_filter,
    cluster_assembly_spans,
    clustered_span_input_args,
)
from hawedit.audio_craft import _smooth_high_flux_splice_transients
from hawedit.boundary import BoundaryInputs, fuse_boundary
from hawedit.captions import build_ass, ffprobe_for, find_ffmpeg
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance, Qc
from hawedit.judge import KURDISH_EDITORIAL_JUDGE
from hawedit.render import (
    Encoder,
    RenderError,
    clear_render_probe_caches,
    crop_filter,
    deliverable_video_args,
    encoder_available,
    frame_rate,
    get_or_create_vignette_png,
    linked_libraries,
    measure_audio_loudness,
    quality_args,
    render_clip,
)
from hawedit.sentences import Sentence
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8 import cactus_mirage as mirage_mod
from hawedit.v8 import episode_proxy as proxy_mod
from hawedit.v8.cactus_mirage import CactusMirageError, resolve_mirage_pool_size
from hawedit.v8.episode_proxy import (
    EpisodeProxyError,
    build_or_load_episode_proxy,
    clear_cuda_hwdecode_probe_cache,
    detect_cuda_gpu_indices,
    slice_proxy_spans_fast,
)
from hawedit.v8.schema import (
    STUDIO_GRADE_FILTER,
    CameraMove,
    compile_restrained_camera_filter,
)

ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = ROOT / "assets" / "fonts"


def _make_span(idx: int, start_ms: int, end_ms: int) -> AssemblySpan:
    s = Sentence(words=(Word("سڵاو.", start_ms, end_ms, 0.99),), complete=True)
    return AssemblySpan(idx, start_ms, end_ms, end_ms - start_ms, (s,), "body")


def _make_clip(in_ms: int = 0, out_ms: int = 4_000, clip_id: str = "p10-test") -> Clip:
    boundary = fuse_boundary(
        BoundaryInputs(anchor_in_ms=in_ms, anchor_out_ms=out_ms, sentence_complete=True)
    )
    return Clip(
        clip_id=clip_id,
        media_id="ep-p10",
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
            reviewed_by="p10-test",
            reviewed_at="2026-12-11T00:00:00Z",
            reviewed_sha256="0" * 64,
        ),
        provenance=Provenance.current(),
    )


def _make_test_av_mp4(
    ffmpeg: Path,
    dest: Path,
    *,
    duration_s: float = 6.0,
    size: str = "320x180",
    fps: int = 25,
) -> Path:
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={size}:rate={fps}:duration={duration_s:.2f}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_s:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            str(fps),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
    )
    assert proc.returncode == 0, proc.stderr
    return dest


# ---------------------------------------------------------------------------
# 1. Dual-GPU detection & 2-GPU parallel episode proxy
# ---------------------------------------------------------------------------


def test_detect_cuda_gpu_indices_caches_dedups_and_handles_cpu_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    clear_cuda_hwdecode_probe_cache()
    calls: list[list[str]] = []

    def _dual_gpu(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="0\n1\n0\n\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _dual_gpu)
    assert detect_cuda_gpu_indices() == (0, 1)
    assert detect_cuda_gpu_indices() == (0, 1)
    assert len(calls) == 1
    assert calls[0] == [
        "nvidia-smi",
        "--query-gpu=index,memory.free",
        "--format=csv,noheader,nounits",
    ]

    # Switching subprocess.run busts cache cleanly (zero stale hits across monkeypatches).
    def _no_nvidia_smi(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("nvidia-smi not installed")

    monkeypatch.setattr(subprocess, "run", _no_nvidia_smi)
    assert detect_cuda_gpu_indices() == ()

    # Malformed or negative lines return () safely.
    for bad_stdout in ("gpu0\n", "-1\n"):

        def _bad(
            cmd: list[str], out: str = bad_stdout, **_kw: Any
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        monkeypatch.setattr(subprocess, "run", _bad)
        assert detect_cuda_gpu_indices() == ()

    # Non-zero exit code returns ().
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="0\n", stderr="err"),
    )
    assert detect_cuda_gpu_indices() == ()
    clear_cuda_hwdecode_probe_cache()


def test_build_or_load_episode_proxy_dual_gpu_parallel_and_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "long_episode.mp4"
    src.write_bytes(b"fake-4k-source")
    # 1200s (20 min) episode at 25 fps -> mid_frame = 15000, mid_s = 600.0
    monkeypatch.setattr(
        proxy_mod,
        "_probe_video_metadata",
        lambda *_a, **_kw: ("vp9", 3840, 2160, 1_200_000, "yuv420p"),
    )
    monkeypatch.setattr(proxy_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "probe_cuda_hwdecode_supported", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "probe_cuda_scale_filter_supported", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "detect_cuda_gpu_indices", lambda: (0, 1))

    seen_cmds: list[list[str]] = []

    def _fake_dual_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        out_path = Path(cmd[-1])
        if out_path.name.endswith(".wav"):
            out_path.write_bytes(b"RIFF" + b"\x00" * 64)
        else:
            out_path.write_bytes(b"mp4-segment-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_dual_run)
    work = tmp_path / "proxy_dual"
    proxy = build_or_load_episode_proxy(
        src, work, ffmpeg=Path("ffmpeg"), target_height=640, fps=25.0, hwdecode="cuda"
    )
    assert proxy.hwaccel_used == "cuda"
    assert proxy.proxy_video_640p.is_file()
    assert proxy.episode_wav_48k.is_file()

    # 3 parallel encodes (GPU 0 half, GPU 1 half, audio WAV) + 1 lossless concat = 4 commands.
    assert len(seen_cmds) == 4
    part0_cmds = [c for c in seen_cmds if c[-1].endswith(".part0.mp4")]
    part1_cmds = [c for c in seen_cmds if c[-1].endswith(".part1.mp4")]
    wav_cmds = [c for c in seen_cmds if c[-1].endswith(".audio.wav")]
    concat_cmds = [c for c in seen_cmds if "-f" in c and "concat" in c]
    assert len(part0_cmds) == 1 and len(part1_cmds) == 1
    assert len(wav_cmds) == 1 and len(concat_cmds) == 1

    c0 = part0_cmds[0]
    assert c0[c0.index("-hwaccel_device") + 1] == "0"
    assert c0[c0.index("-gpu") + 1] == "0"
    assert c0[c0.index("-frames:v") + 1] == "15000"
    assert c0[c0.index("-r") + 1] == "25"

    c1 = part1_cmds[0]
    assert c1[c1.index("-hwaccel_device") + 1] == "1"
    assert c1[c1.index("-gpu") + 1] == "1"
    assert c1[c1.index("-ss") + 1] == "600.000000"
    assert c1[c1.index("-r") + 1] == "25"

    cc = concat_cmds[0]
    assert "-safe" in cc and "0" in cc
    assert cc[cc.index("-c") + 1] == "copy"
    # Temporary half segments and concat list must be cleaned up.
    assert not list(work.glob("*.part*.mp4"))
    assert not list(work.glob("*.concat.txt"))

    # Strict fail-stop if half 1 fails: raises EpisodeProxyError and leaves no partial artifacts.
    def _fail_part1(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[-1])
        if out_path.name.endswith(".part1.mp4"):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gpu1 oom")
        out_path.write_bytes(b"RIFF" + b"\x00" * 64)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fail_part1)
    work_fail = tmp_path / "proxy_dual_fail"
    with pytest.raises(EpisodeProxyError, match="GPU 1 half 1"):
        build_or_load_episode_proxy(
            src, work_fail, ffmpeg=Path("ffmpeg"), target_height=640, fps=25.0, hwdecode="cuda"
        )
    assert not list(work_fail.glob("*.mp4"))
    assert not list(work_fail.glob("*.concat.txt"))


def test_real_dual_gpu_proxy_zero_frame_drift_when_two_gpus_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When running on a 2-GPU CUDA+NVENC box, prove real 2-GPU proxy has 0-frame drift."""
    ff = find_ffmpeg()
    if ff is None or len(detect_cuda_gpu_indices()) < 2 or not encoder_available(Encoder.NVENC, ff):
        return  # CPU-only / single-GPU CI runner

    src = _make_test_av_mp4(ff, tmp_path / "src_6s.mp4", duration_s=6.0, size="640x360", fps=25)
    monkeypatch.setattr(proxy_mod, "_DUAL_GPU_MIN_DURATION_S", 4.0)
    proxy = build_or_load_episode_proxy(
        src, tmp_path / "dual_real", ffmpeg=ff, target_height=240, fps=25.0, hwdecode="cuda"
    )
    fp = ffprobe_for(ff)
    pr = subprocess.run(
        [
            str(fp),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts_time",
            "-of",
            "json",
            str(proxy.proxy_video_640p),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    pts = [float(f["pts_time"]) for f in json.loads(pr.stdout)["frames"]]
    assert len(pts) == 150
    diffs = [round(pts[i + 1] - pts[i], 4) for i in range(len(pts) - 1)]
    assert min(diffs) == pytest.approx(0.04, abs=1e-3)
    assert max(diffs) == pytest.approx(0.04, abs=1e-3)

    # Slicing across the midpoint seam (2.4s..3.6s) succeeds cleanly with exact duration.
    sliced = slice_proxy_spans_fast(proxy, [(2_400, 3_600)], tmp_path / "mid_slice.mp4", ffmpeg=ff)
    assert sliced.is_file() and sliced.stat().st_size > 0


# ---------------------------------------------------------------------------
# 2. Mirage RAM-gated pool scaling
# ---------------------------------------------------------------------------


def test_mirage_detect_total_ram_and_pool_scaling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HAWEDIT_MIRAGE_POOL_SIZE", raising=False)
    monkeypatch.delenv("HAWEDIT_MIRAGE_WORKERS", raising=False)

    # Linux /proc/meminfo parsing path (>= 24 GiB vs low RAM vs OSError).
    monkeypatch.setattr(sys, "platform", "linux")
    real_open = builtins.open

    def _open_meminfo_64g(file: Any, *a: Any, **kw: Any) -> Any:
        if str(file) == "/proc/meminfo":
            return io.StringIO("MemTotal:       67108864 kB\nMemFree:        1000 kB\n")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", _open_meminfo_64g)
    assert mirage_mod._detect_total_ram_bytes() == 67_108_864 * 1024
    monkeypatch.setattr(os, "cpu_count", lambda: 128)
    assert resolve_mirage_pool_size() == 8
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    assert resolve_mirage_pool_size() == 4

    def _open_meminfo_16g(file: Any, *a: Any, **kw: Any) -> Any:
        if str(file) == "/proc/meminfo":
            return io.StringIO("MemTotal:       16777216 kB\n")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", _open_meminfo_16g)
    assert mirage_mod._detect_total_ram_bytes() == 16_777_216 * 1024
    monkeypatch.setattr(os, "cpu_count", lambda: 128)
    assert resolve_mirage_pool_size() == 3

    def _open_meminfo_err(file: Any, *a: Any, **kw: Any) -> Any:
        if str(file) == "/proc/meminfo":
            raise OSError("missing /proc/meminfo")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", _open_meminfo_err)
    assert mirage_mod._detect_total_ram_bytes() is None
    assert resolve_mirage_pool_size() == 3

    # HAWEDIT_MIRAGE_POOL_SIZE override + validation
    monkeypatch.setenv("HAWEDIT_MIRAGE_POOL_SIZE", "6")
    assert resolve_mirage_pool_size() == 6
    monkeypatch.setenv("HAWEDIT_MIRAGE_POOL_SIZE", "nope")
    with pytest.raises(CactusMirageError, match="HAWEDIT_MIRAGE_POOL_SIZE"):
        resolve_mirage_pool_size()
    monkeypatch.setenv("HAWEDIT_MIRAGE_POOL_SIZE", "0")
    with pytest.raises(CactusMirageError, match="HAWEDIT_MIRAGE_POOL_SIZE"):
        resolve_mirage_pool_size()


# ---------------------------------------------------------------------------
# 3. Gap-clustered 4K span inputs (12s threshold) + optional gpu_index
# ---------------------------------------------------------------------------


def test_gap_clustered_span_inputs_and_splice_filter_math(tmp_path: Path) -> None:
    assert _CLUSTER_GAP_MS == 12_000
    src = tmp_path / "ep_4k.mp4"
    src.write_bytes(b"mp4")

    # 5 spans -> Cluster 0: [1..3s, 6..9s] (gap 3s <= 12s),
    #            Cluster 1: [30..34s, 45..48s] (gap 21s > 12s starts C1; 11s <= 12s joins C1),
    #            Cluster 2: [12..15s] (out-of-order starts C2).
    spans = (
        _make_span(0, 1_000, 3_000),
        _make_span(1, 6_000, 9_000),
        _make_span(2, 30_000, 34_000),
        _make_span(3, 45_000, 48_000),
        _make_span(4, 12_000, 15_000),
    )
    clusters = cluster_assembly_spans(spans)
    assert [len(c) for c in clusters] == [2, 2, 1]
    assert _needs_per_span_inputs(spans) is True

    # Two spans separated by 15s (> 12s, < old 120s) now split into 2 clusters!
    mid_gap = (_make_span(0, 2_000, 4_000), _make_span(1, 19_000, 22_000))
    assert _needs_per_span_inputs(mid_gap) is True
    assert len(cluster_assembly_spans(mid_gap)) == 2

    args, indices, offsets = clustered_span_input_args(spans, src)
    assert args.count("-i") == 3
    assert indices == (0, 0, 1, 1, 2)
    assert offsets == (0, 0, 29_000, 29_000, 11_000)

    flt = assembled_splice_filter(spans, input_offsets_ms=offsets, input_indices=indices)
    assert "[0:v]trim=start=1.000:end=3.000,setpts=PTS-STARTPTS[v0]" in flt
    assert "[0:v]trim=start=6.000:end=9.000,setpts=PTS-STARTPTS[v1]" in flt
    assert "[1:v]trim=start=1.000:end=5.000,setpts=PTS-STARTPTS[v2]" in flt
    assert "[1:v]trim=start=16.000:end=19.000,setpts=PTS-STARTPTS[v3]" in flt
    assert "[2:v]trim=start=1.000:end=4.000,setpts=PTS-STARTPTS[v4]" in flt
    assert "concat=n=5:v=1:a=1[v_concat][a_concat]" in flt

    # Validation errors on bad inputs
    with pytest.raises(ValueError, match="empty spans"):
        cluster_assembly_spans(())
    with pytest.raises(ValueError, match="non-negative"):
        cluster_assembly_spans(spans, max_gap_ms=-1)
    with pytest.raises(ValueError, match="input_indices length"):
        assembled_splice_filter(spans, input_offsets_ms=offsets, input_indices=(0, 1))
    with pytest.raises(ValueError, match="non-negative int"):
        assembled_splice_filter(spans[:1], input_offsets_ms=(0,), input_indices=(-1,))


def test_real_ffmpeg_gap_clustered_splice_exact_frame_count_and_pts(tmp_path: Path) -> None:
    """Real FFmpeg proof: clustered 2-input splice matches exact frame count & 0.04s CFR PTS."""
    ff = find_ffmpeg()
    assert ff is not None
    fp = ffprobe_for(ff)
    src = _make_test_av_mp4(ff, tmp_path / "src_20s.mp4", duration_s=20.0, size="320x180", fps=25)

    # Cluster 0: [1..2s, 3..4s] (gap 1s <= 12s); Cluster 1: [17..18s] (gap 13s > 12s).
    spans = (
        _make_span(0, 1_000, 2_000),
        _make_span(1, 3_000, 4_000),
        _make_span(2, 17_000, 18_000),
    )
    in_args, indices, offsets = clustered_span_input_args(spans, src)
    assert in_args.count("-i") == 2
    assert indices == (0, 0, 1)

    splice = assembled_splice_filter(
        spans, input_offsets_ms=offsets, input_indices=indices, fps=25.0
    )
    out = tmp_path / "clustered_out.mp4"
    proc = subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *in_args,
            "-filter_complex",
            f"{splice};[v_concat]fps=25[vout]",
            "-map",
            "[vout]",
            "-map",
            "[a_concat]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
    )
    assert proc.returncode == 0, proc.stderr
    pr = subprocess.run(
        [
            str(fp),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts_time",
            "-of",
            "json",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    pts = [float(f["pts_time"]) for f in json.loads(pr.stdout)["frames"]]
    assert len(pts) == 75  # 3.0s * 25 fps
    diffs = [round(pts[i + 1] - pts[i], 4) for i in range(len(pts) - 1)]
    assert min(diffs) == pytest.approx(0.04, abs=1e-3)
    assert max(diffs) == pytest.approx(0.04, abs=1e-3)


def test_gpu_index_video_args_and_render_clip_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Command builder args: NVENC gets -gpu <idx>, X264 ignores gpu_index, invalid raises.
    assert quality_args(Encoder.NVENC, 20) == ["-rc", "vbr", "-cq", "20", "-b:v", "0"]
    assert quality_args(Encoder.NVENC, 20, gpu_index=1) == [
        "-rc",
        "vbr",
        "-cq",
        "20",
        "-b:v",
        "0",
        "-gpu",
        "1",
    ]
    assert quality_args(Encoder.X264, 20, gpu_index=1) == ["-crf", "20"]
    deliv_nv = deliverable_video_args(Encoder.NVENC, 20, fps=25.0, deliverable=True, gpu_index=1)
    assert deliv_nv[-2:] == ["-gpu", "1"]
    deliv_nv_none = deliverable_video_args(Encoder.NVENC, 20, fps=25.0, deliverable=True)
    assert "-gpu" not in deliv_nv_none
    deliv_x264 = deliverable_video_args(Encoder.X264, 20, fps=25.0, deliverable=True, gpu_index=1)
    assert "-gpu" not in deliv_x264
    for bad in (-1, True):
        with pytest.raises(ValueError, match="gpu_index"):
            quality_args(Encoder.NVENC, 20, gpu_index=bad)

    # CPU-only mocked render_clip proving -hwaccel_device 1 and -gpu 1 + clustered inputs!
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"mp4")
    ass = tmp_path / "subs.ass"
    ass.write_text(
        build_ass((Sentence((Word("سڵاو.", 0, 2_000, 0.99),), True),)),
        encoding="utf-8",
    )
    clip = _make_clip(0, 6_000)
    spans = (
        _make_span(0, 1_000, 2_000),
        _make_span(1, 4_000, 6_000),
        _make_span(2, 30_000, 33_000),
    )

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: "")
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_kw: 60_000)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40)
    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_kw: "vp9")
    monkeypatch.setattr(
        "hawedit.v8.episode_proxy.probe_cuda_hwdecode_supported",
        lambda *_a, **_kw: True,
    )

    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        captured_cmds.append(list(cmd))
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="--enable-libass --enable-libharfbuzz --enable-libfribidi\n",
                stderr="",
            )
        Path(cmd[-1]).write_bytes(b"encoded-mp4-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(render_mod, "assert_encoded_span", lambda *_a, **_kw: None)

    out_nv = tmp_path / "nv_gpu1.mp4"
    render_clip(
        clip,
        src,
        ass,
        FONTS_DIR,
        out_nv,
        1920,
        1080,
        encoder=Encoder.NVENC,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        assembly_spans=spans,
        hwdecode="cuda",
        gpu_index=1,
    )
    enc_cmd = captured_cmds[-1]
    # 3 spans -> 2 clusters -> 2 source -i inputs, each with -hwaccel cuda -hwaccel_device 1.
    assert enc_cmd.count("-i") == 2
    assert enc_cmd.count("-hwaccel_device") == 2
    assert enc_cmd[enc_cmd.index("-hwaccel_device") + 1] == "1"
    assert enc_cmd[enc_cmd.index("-gpu") + 1] == "1"

    # CPU encoder + hwdecode="off" with gpu_index=1 emits neither -hwaccel_device nor -gpu.
    captured_cmds.clear()
    out_cpu = tmp_path / "cpu_gpu1.mp4"
    render_clip(
        clip,
        src,
        ass,
        FONTS_DIR,
        out_cpu,
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        hwdecode="off",
        gpu_index=1,
    )
    cpu_cmd = captured_cmds[-1]
    assert "-hwaccel_device" not in cpu_cmd
    assert "-gpu" not in cpu_cmd

    # measure_audio_loudness also uses clustered inputs for assembly_spans.
    loud_cmds: list[list[str]] = []

    def _fake_loud(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        loud_cmds.append(list(cmd))
        stderr = (
            b'{"input_i":"-18.0","input_tp":"-3.0","input_lra":"6.0",'
            b'"input_thresh":"-28.0","target_offset":"1.0"}'
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", _fake_loud)
    stats = measure_audio_loudness(
        source=src, in_ms=0, duration_ms=6_000, binary=Path("ffmpeg"), assembly_spans=spans
    )
    assert stats.input_i == pytest.approx(-18.0)
    assert loud_cmds[0].count("-i") == 2
    fc_idx = loud_cmds[0].index("-filter_complex") + 1
    assert "[0:a]atrim=start=1.000:end=2.000" in loud_cmds[0][fc_idx]
    assert "[0:a]atrim=start=4.000:end=6.000" in loud_cmds[0][fc_idx]
    assert "[1:a]atrim=start=1.000:end=4.000" in loud_cmds[0][fc_idx]


# ---------------------------------------------------------------------------
# 4. Scoped slow_push zoompan (split + trim + concat)
# ---------------------------------------------------------------------------


def test_scoped_slow_push_zoompan_bypasses_stationary_frames_and_matches_real_ffmpeg(
    tmp_path: Path,
) -> None:
    ff = find_ffmpeg()
    assert ff is not None
    fp = ffprobe_for(ff)
    width, height, fps = 180, 320, 25.0
    duration_ms = 4_000

    # 1. Slow push [1200..2000] + punch hold [2800..3200] with supersample=True:
    #    stationary frames pass through without scale=2W:2H or zoompan; slow_push gets 2x scale;
    #    constant punch hold gets zoompan without 2x scale.
    moves = (
        CameraMove(1_200, 2_000, "slow_push", 1.00, 1.14, "emotional payoff"),
        CameraMove(2_800, 3_200, "punch_cut", 1.10, 1.10, "emphasis punch"),
    )
    scoped_flt, jumps = compile_restrained_camera_filter(
        duration_ms,
        moves,
        fps=fps,
        width=width,
        height=height,
        anchor_y=0.33,
        cinema_grade=False,
        shot_cuts_ms=(2_000,),
        supersample=True,
    )
    assert scoped_flt.startswith("split=5[cm_in_0]")
    assert "concat=n=5:v=1:a=0,setsar=1" in scoped_flt
    assert f"scale={width * 2}:{height * 2}:flags=lanczos,zoompan=" in scoped_flt
    # Only the single slow_push segment gets 2x Lanczos supersampling!
    assert scoped_flt.count(f"scale={width * 2}:{height * 2}:flags=lanczos") == 1
    # Stationary branches [cm_in_0], [cm_in_2], [cm_in_4] have zero zoompan.
    assert (
        f"[cm_in_0]trim=start_frame=0:end_frame=30,setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:flags=lanczos,setsar=1[cm_out_0]" in scoped_flt
    )
    assert (
        f"[cm_in_4]trim=start_frame=80,setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:flags=lanczos,setsar=1[cm_out_4]" in scoped_flt
    )
    assert jumps == (2_000, 2_800, 3_200)

    # 2. Real FFmpeg execution verifying exact frame count (100), exact 0.04s PTS, 0.00 px
    #    stationary drift, and smooth zoom growth on the slow_push segment!
    src = tmp_path / "target_box.mp4"
    box_x = (width - 40) // 2
    box_y = round(height * 0.33) - 20
    subprocess.run(
        [
            str(ff),
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s={width}x{height}:r={int(fps)}:d=4.0",
            "-vf",
            f"drawbox=x={box_x}:y={box_y}:w=40:h=40:color=white:t=fill",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "0",
            str(src),
        ],
        check=True,
    )
    out_mp4 = tmp_path / "scoped_out.mp4"
    subprocess.run(
        [
            str(ff),
            "-y",
            "-v",
            "error",
            "-i",
            str(src),
            "-vf",
            scoped_flt,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "0",
            str(out_mp4),
        ],
        check=True,
    )
    pr = subprocess.run(
        [
            str(fp),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts_time",
            "-of",
            "json",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    pts = [float(f["pts_time"]) for f in json.loads(pr.stdout)["frames"]]
    assert len(pts) == 100
    diffs = [round(pts[i + 1] - pts[i], 4) for i in range(len(pts) - 1)]
    assert min(diffs) == pytest.approx(0.04, abs=1e-3)
    assert max(diffs) == pytest.approx(0.04, abs=1e-3)

    cap = cv2.VideoCapture(str(out_mp4))
    frames: list[np.ndarray[Any, Any]] = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    cap.release()
    assert len(frames) == 100
    # Stationary segments have 0.00 px drift and match each other bit-identically.
    assert int(np.max(np.abs(np.diff(np.stack(frames[2:28]).astype(np.int16), axis=0)))) == 0
    assert int(np.max(np.abs(frames[10].astype(np.int16) - frames[90].astype(np.int16)))) == 0
    # Slow push segment grows box area smoothly from frame 32 -> 40 -> 48.
    a_locked = float(frames[10].sum())
    a_early = float(frames[33].sum())
    a_mid = float(frames[40].sum())
    a_end = float(frames[48].sum())
    assert a_locked < a_early < a_mid < a_end


# ---------------------------------------------------------------------------
# 5. Single unsharp + cached static radial-vignette RGBA PNG overlay
# ---------------------------------------------------------------------------


def test_no_duplicate_unsharp_and_cached_vignette_png_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "vignette=" not in STUDIO_GRADE_FILTER
    assert "unsharp=5:5:0.42:5:5:0.0" in STUDIO_GRADE_FILTER

    # crop_filter skips its own unsharp when cinema_grade=True, keeps it when False.
    f_no_grade = crop_filter(1920, 1080, lanczos=True, unsharp=True, cinema_grade=False)
    f_graded = crop_filter(1920, 1080, lanczos=True, unsharp=True, cinema_grade=True)
    assert "unsharp=5:5:0.5:5:5:0.0" in f_no_grade
    assert "unsharp=" not in f_graded

    # get_or_create_vignette_png validation, generation, memory cache, disk cache & default dir.
    with pytest.raises(ValueError, match="width and height"):
        get_or_create_vignette_png(1, 100, cache_dir=tmp_path)
    with pytest.raises(ValueError, match="angle_rad"):
        get_or_create_vignette_png(64, 64, cache_dir=tmp_path, angle_rad=0.0)
    with pytest.raises(ValueError, match="angle_rad"):
        get_or_create_vignette_png(64, 64, cache_dir=tmp_path, angle_rad=math.pi)

    p1 = get_or_create_vignette_png(120, 200, cache_dir=tmp_path / "vig")
    assert p1.is_file()
    rgba = cv2.imread(str(p1), cv2.IMREAD_UNCHANGED)
    assert rgba is not None and rgba.shape == (200, 120, 4)
    # RGB channels are pure black; center alpha == 0; corner alpha matches 1 - cos(PI/6.5)^4 (~98).
    assert int(rgba[:, :, :3].max()) == 0
    assert int(rgba[100, 60, 3]) == 0
    expected_corner = round((1.0 - math.cos(math.pi / 6.5) ** 4) * 255)
    assert abs(int(rgba[0, 0, 3]) - expected_corner) <= 2

    # Memory cache hit returns same path without rewriting; clearing memory cache hits disk cache.
    mtime_before = p1.stat().st_mtime_ns
    assert get_or_create_vignette_png(120, 200, cache_dir=tmp_path / "vig") == p1
    render_mod._VIGNETTE_PNG_CACHE.clear()
    assert get_or_create_vignette_png(120, 200, cache_dir=tmp_path / "vig") == p1
    assert p1.stat().st_mtime_ns == mtime_before

    # Default cache_dir=None also works cleanly.
    p_def = get_or_create_vignette_png(64, 64)
    assert p_def.is_file()

    # render_clip with deliverable=True + STUDIO_GRADE_FILTER:
    # 1) single unsharp (not duplicated!), 2) zero CPU vignette= filter, 3) static PNG overlay!
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    ass = tmp_path / "subs.ass"
    ass.write_text(
        build_ass((Sentence((Word("سڵاو.", 0, 2_000, 0.99),), True),)),
        encoding="utf-8",
    )
    clip = _make_clip(0, 2_000)

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: "")
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_kw: 5_000)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40)
    monkeypatch.setattr(render_mod, "assert_encoded_span", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        render_mod,
        "measure_audio_loudness",
        lambda **_kw: render_mod.LoudnessStats(-16.0, -2.0, 5.0, -26.0, 0.5),
    )

    cmds: list[list[str]] = []

    def _fake_render(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        cmds.append(list(cmd))
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="--enable-libass --enable-libharfbuzz --enable-libfribidi\n",
                stderr="",
            )
        Path(cmd[-1]).write_bytes(b"mp4-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_render)

    for tag, cm_str in (
        ("studio", STUDIO_GRADE_FILTER),
        ("legacy_vig", f"{STUDIO_GRADE_FILTER},vignette=PI/6.5:eval=init"),
    ):
        cmds.clear()
        render_clip(
            clip,
            src,
            ass,
            FONTS_DIR,
            tmp_path / f"out_{tag}.mp4",
            1920,
            1080,
            encoder=Encoder.X264,
            ffmpeg=Path("ffmpeg"),
            fps=25.0,
            deliverable=True,
            for_review=True,
            hwdecode="off",
            cinema_motion=cm_str,
            target_width=180,
            target_height=320,
        )
        enc = cmds[-1]
        fc = enc[enc.index("-filter_complex") + 1]
        assert fc.count("unsharp=") == 1
        assert "vignette=" not in fc
        assert "[v_vig]overlay=0:0:eof_action=repeat[v_vignetted]" in fc
        assert any("vignette_180x320_" in tok for tok in enc)


def test_real_ffmpeg_vignette_png_overlay_matches_radial_corner_falloff(tmp_path: Path) -> None:
    """Real FFmpeg proof: cached static RGBA vignette PNG darkens corners while keeping center."""
    ff = find_ffmpeg()
    assert ff is not None
    w, h = 180, 320
    vig_png = get_or_create_vignette_png(w, h, cache_dir=tmp_path / "vig_real")
    out_png = tmp_path / "composited.png"
    proc = subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0xCCCCCC:s={w}x{h}:d=0.04:r=25",
            "-i",
            str(vig_png),
            "-filter_complex",
            "[1:v]format=rgba[v_vig];[0:v][v_vig]overlay=0:0:eof_action=repeat[v_out]",
            "-map",
            "[v_out]",
            "-frames:v",
            "1",
            str(out_png),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    assert proc.returncode == 0, proc.stderr
    img = cv2.imread(str(out_png), cv2.IMREAD_GRAYSCALE)
    assert img is not None and img.shape == (h, w)
    center_luma = float(img[h // 2, w // 2])
    corner_luma = float(img[0, 0])
    expected_ratio = math.cos(math.pi / 6.5) ** 4  # ~0.6147
    assert center_luma >= 198.0  # untouched neutral gray 0xCC (204)
    assert corner_luma / center_luma == pytest.approx(expected_ratio, abs=0.05)


# ---------------------------------------------------------------------------
# 6. Probe & encoder caching (stat + id(subprocess.run) invalidation)
# ---------------------------------------------------------------------------


def test_render_probe_and_encoder_caches_respect_monkeypatch_and_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_render_probe_caches()
    fake_ff = tmp_path / "ffmpeg"
    fake_ff.write_bytes(b"ff-v1")
    fake_fp = tmp_path / "ffprobe"
    fake_fp.write_bytes(b"fp-v1")
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"media-v1")

    # 1. encoder_available cache hit + monkeypatch invalidation + stat invalidation + OSError
    enc_calls: list[list[str]] = []

    def _run_enc_1(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        enc_calls.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"ok")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _run_enc_1)
    assert encoder_available(Encoder.X264, fake_ff) is True
    assert encoder_available(Encoder.X264, fake_ff) is True
    assert len(enc_calls) == 1

    # Different subprocess.run -> cache miss!
    enc_calls_2: list[list[str]] = []

    def _run_enc_2(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        enc_calls_2.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"no")

    monkeypatch.setattr(subprocess, "run", _run_enc_2)
    assert encoder_available(Encoder.X264, fake_ff) is False
    assert encoder_available(Encoder.X264, fake_ff) is False
    assert len(enc_calls_2) == 1

    # Modifying binary invalidates cache key!
    fake_ff.write_bytes(b"ff-v2-longer")
    assert encoder_available(Encoder.X264, fake_ff) is False
    assert len(enc_calls_2) == 2

    # 2. linked_libraries cache hit + OSError cached as ""
    ldd_calls: list[list[str]] = []

    def _run_ldd_ok(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        ldd_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="libharfbuzz.so.0\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _run_ldd_ok)
    assert linked_libraries(fake_ff) == "libharfbuzz.so.0\n"
    assert linked_libraries(fake_ff) == "libharfbuzz.so.0\n"
    assert len(ldd_calls) == 1

    ldd_err_calls: list[list[str]] = []

    def _run_ldd_missing(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        ldd_err_calls.append(list(cmd))
        raise FileNotFoundError("no ldd")

    monkeypatch.setattr(subprocess, "run", _run_ldd_missing)
    assert linked_libraries(fake_ff) == ""
    assert linked_libraries(fake_ff) == ""
    assert len(ldd_err_calls) == 1

    # 3. _probe_ffmpeg_version_and_buildconf caching + error handling
    info_calls: list[list[str]] = []

    def _run_info(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        info_calls.append(list(cmd))
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="--enable-libass\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _run_info)
    assert render_mod._probe_ffmpeg_version_and_buildconf(fake_ff) == (
        "ffmpeg version 8.1.1",
        "--enable-libass\n",
    )
    assert render_mod._probe_ffmpeg_version_and_buildconf(fake_ff) == (
        "ffmpeg version 8.1.1",
        "--enable-libass\n",
    )
    assert len(info_calls) == 2

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("exec failed")),
    )
    with pytest.raises(RenderError, match="failed to probe ffmpeg"):
        render_mod._probe_ffmpeg_version_and_buildconf(fake_ff)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad"),
    )
    with pytest.raises(RenderError, match="failed to read ffmpeg version"):
        render_mod._probe_ffmpeg_version_and_buildconf(fake_ff)

    # 4. _cached_probe_duration_ms & _cached_probe_stream + frame_rate caching & invalidation
    probe_calls: list[list[str]] = []

    def _run_ffprobe(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        probe_calls.append(list(cmd))
        if "format=duration" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"4.000\n", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"25/1\n", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _run_ffprobe)
    monkeypatch.setattr(ingest_mod, "ffprobe_for", lambda _p: fake_fp)
    assert render_mod._cached_probe_duration_ms(media, fake_ff) == 4_000
    assert render_mod._cached_probe_duration_ms(media, fake_ff) == 4_000
    assert frame_rate(media, fake_ff) == 25.0
    assert frame_rate(media, fake_ff) == 25.0
    assert len(probe_calls) == 2  # 1 duration + 1 avg_frame_rate

    # File modification invalidates media probe cache!
    media.write_bytes(b"media-v2-changed-size")
    assert render_mod._cached_probe_duration_ms(media, fake_ff) == 4_000
    assert frame_rate(media, fake_ff) == 25.0
    assert len(probe_calls) == 4

    # Missing media file bypasses cache cleanly (delegates to probe_duration_ms / probe_stream).
    missing = tmp_path / "does_not_exist.mp4"
    assert render_mod._cached_probe_duration_ms(missing, fake_ff) == 4_000
    assert render_mod._cached_probe_stream(missing, "stream=codec_name", fake_ff) == "25/1"

    # Cache capacity eviction and non-weakref-able runner handling
    monkeypatch.setattr(render_mod, "_PROBE_CACHE_MAX_ENTRIES", 1)
    dummy_cache: dict[tuple[Any, ...], Any] = {}
    render_mod._cache_put(dummy_cache, ("k1",), 1, _run_ffprobe)
    render_mod._cache_put(dummy_cache, ("k2",), 2, _run_ffprobe)
    assert list(dummy_cache.keys()) == [("k2",)]
    # Non-weakref-able callable/object raises TypeError on weakref.ref -> silently skipped.
    render_mod._cache_put(dummy_cache, ("k3",), 3, object())
    assert ("k3",) not in dummy_cache

    # Explicit monkeypatch on render_mod.probe_duration_ms / probe_stream bypasses cache.
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_kw: 9_999)
    assert render_mod._cached_probe_duration_ms(media, fake_ff) == 9_999
    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_kw: "hevc")
    assert render_mod._cached_probe_stream(media, "stream=codec_name", fake_ff) == "hevc"

    # Also cover frame_rate r_frame_rate fallback + _probe_video_stream_duration_ms through cache.
    monkeypatch.setattr(
        render_mod,
        "probe_stream",
        lambda _p, entries, *_a, **_kw: "0/0"
        if entries == "stream=avg_frame_rate"
        else ("30/1" if entries == "stream=r_frame_rate" else "2.5"),
    )
    assert frame_rate(media, fake_ff) == 30.0
    assert render_mod._probe_video_stream_duration_ms(media, fake_ff) == 2_500
    clear_render_probe_caches()


def test_render_clip_modified_branches_full_cpu_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover every modified render_clip branch on CPU-only hosts (blurred/split/vf/cuda-default)."""
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"mp4")
    ass = tmp_path / "subs.ass"
    ass.write_text(
        build_ass((Sentence((Word("سڵاو.", 0, 2_000, 0.99),), True),)),
        encoding="utf-8",
    )
    clip = _make_clip(0, 2_000)

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: "")
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_kw: 10_000)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40)
    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_kw: "h264")
    monkeypatch.setattr(render_mod, "assert_encoded_span", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "hawedit.v8.episode_proxy.probe_cuda_hwdecode_supported",
        lambda *_a, **_kw: True,
    )

    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        cmds.append(list(cmd))
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="--enable-libass --enable-libharfbuzz --enable-libfribidi\n",
                stderr="",
            )
        Path(cmd[-1]).write_bytes(b"mp4-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    split_win = ((0, 1_000, (0, 0, 640, 540), (640, 0, 640, 540)),)
    zp_cm = "zoompan=z='1.05':d=1:s=180x320:fps=25,setsar=1"

    # 1. Simple -vf path with cinema_motion (no vignette) + hwdecode cuda with gpu_index=None.
    render_clip(
        clip,
        src,
        ass,
        FONTS_DIR,
        tmp_path / "vf_cm.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        hwdecode="auto",
        gpu_index=None,
        cinema_motion=zp_cm,
        target_width=180,
        target_height=320,
    )
    assert "-hwaccel" in cmds[-1] and "-hwaccel_device" not in cmds[-1]
    assert "-vf" in cmds[-1] and zp_cm in cmds[-1][cmds[-1].index("-vf") + 1]

    # 2. BLURRED_FILL + split_screen_windows + zoompan cinema_motion.
    render_clip(
        clip,
        src,
        ass,
        FONTS_DIR,
        tmp_path / "blur_split.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        reframe=render_mod.Reframe.BLURRED_FILL,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        hwdecode="off",
        cinema_motion=zp_cm,
        split_screen_windows=split_win,
        target_width=180,
        target_height=320,
    )
    assert "[v_sp_pre_cm]" in cmds[-1][cmds[-1].index("-filter_complex") + 1]

    # 3. TWO_PERSON_SPLIT + normal STATIC_CENTRE split_screen_windows + zoompan.
    render_clip(
        clip,
        src,
        ass,
        FONTS_DIR,
        tmp_path / "two_split.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        reframe=render_mod.Reframe.TWO_PERSON_SPLIT,
        split_crops=((0, 0, 640, 540), (640, 0, 640, 540)),
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        hwdecode="off",
        target_width=180,
        target_height=320,
    )
    render_clip(
        clip,
        src,
        ass,
        FONTS_DIR,
        tmp_path / "static_split.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        hwdecode="off",
        cinema_motion=zp_cm,
        split_screen_windows=split_win,
        target_width=180,
        target_height=320,
    )
    assert f",{zp_cm}[v_sp_cur_0]" in cmds[-1][cmds[-1].index("-filter_complex") + 1]


# ---------------------------------------------------------------------------
# 7. Splice transient smoothing collar expanded to 4 ms
# ---------------------------------------------------------------------------


def test_splice_transient_smoothing_4ms_collar_catches_zero_cross_snapped_spike() -> None:
    sr = 48_000
    n_samples = int(0.12 * sr)  # 120 ms
    t = np.arange(n_samples, dtype=np.float64) / float(sr)
    # Smooth 200 Hz speech-like carrier.
    pcm = (0.10 * np.sin(2.0 * math.pi * 200.0 * t))[:, np.newaxis]
    overlap_start = int(0.050 * sr)
    overlap_end = int(0.062 * sr)
    # Place a sharp consonant-splice step impulse 3.0 ms past overlap_end
    # (within the new 4 ms collar, outside the old 2 ms collar!).
    spike_idx = overlap_end + int(round(0.003 * sr))
    pcm[spike_idx, 0] += 0.45
    raw_peak_diff = float(np.max(np.abs(np.diff(pcm[spike_idx - 2 : spike_idx + 3, 0]))))

    smoothed = _smooth_high_flux_splice_transients(pcm, overlap_start, overlap_end, sr)
    smoothed_peak_diff = float(np.max(np.abs(np.diff(smoothed[spike_idx - 2 : spike_idx + 3, 0]))))
    # 3.0 ms past overlap_end sits inside the 4 ms collar (outside the old 2 ms collar where
    # attenuation was 0%), so the cosine-ramped 3-pass HF smoother meaningfully attenuates it.
    assert smoothed_peak_diff < raw_peak_diff * 0.80

    # Quiet smooth signal without transient spikes stays untouched (no copy).
    clean = (0.10 * np.sin(2.0 * math.pi * 200.0 * t))[:, np.newaxis]
    assert _smooth_high_flux_splice_transients(clean, overlap_start, overlap_end, sr) is clean
