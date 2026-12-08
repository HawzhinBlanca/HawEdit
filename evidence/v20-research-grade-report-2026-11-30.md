```yaml
commit: 21c3d2659e227d66e49bdc742c7cac801af18bbf
media_sha256: bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2
host: HAWAPC01 Windows-11 Python-3.12.10 Dual-RTX-3090-Ti-24564MiB FFmpeg-8.1.1-full-libvmaf
director: local-omni qwen3.8-27b-obliterated (LM Studio 127.0.0.1:1234, text modality, --no-local-vlm)
command: .venv\Scripts\python.exe -m hawedit.v8 episode <SOURCE_MP4> --transcript <TRANSCRIPT_JSON> --out-dir <OUT_DIR> --director local-omni --director-model qwen3.8-27b-obliterated --local-modality text --style-preset <PRESET> --max-clips <N> --pro --no-broll --no-local-vlm
```

# V20 Research-Grade Broadcast, Linguistic & Signal Forensics Report (D-399, 2026-11-30)

Every measurement below was collected on `HAWAPC01` (2× NVIDIA GeForce RTX 3090 Ti, FFmpeg 8.1.1-full with `libvmaf`/`libass`/`HarfBuzz`/`FriBidi`/`h264_nvenc`, Python 3.12.10, `qwen3.8-27b-obliterated`) at V20 code commit `21c3d2659e227d66e49bdc742c7cac801af18bbf` (`antigravity/overnight-perfection`) and compared directly against the V19 baseline (`89fb396`).

## 1. Perceptual Video Quality (`libvmaf` Codec Transparency)

Measured via `hawedit.v8.compiler.measure_clip_vmaf` (delegating to `hawedit.measure.probe_vmaf`) comparing HawEdit's production `h264_nvenc` (`-preset p5 -rc vbr -cq 19 -b:v 10M -maxrate 16M -bufsize 24M`) against a lossless `libx264 -crf 0` reference of the identical 1080×1920 Lanczos crop (10 s @ 30 fps):

| Podcast Sample | Source Resolution | Production NVENC Bitrate | Measured VMAF | Broadcast Target |
|---|---|---:|---:|---|
| `zar-ai-half-episode-lamo...__1440p.mp4` | 2560×1440 (1440p) | `5.05 Mbps` | **`97.04`** | `>= 93.0` (PASS) |
| `zar-mjewr-cooking-with-hawzhin...__1440p.mp4` | 2560×1440 (1440p) | `7.19 Mbps` | **`97.51`** | `>= 93.0` (PASS) |
| `zar-cosmos-5m.mp4` | 1920×1080 (1080p) | `5.73 Mbps` | **`97.09`** | `>= 93.0` (PASS) |

## 2. V19 Baseline vs V20 Research-Grade Quantitative Ablation

| Metric | V19 Baseline (`89fb396`, 4 reels) | V20 Research-Grade (`21c3d26`, 6 reels) | Measured Delta |
|---|---|---|---|
| Clean-mode `editorial_polish` wall time (120 words, `qwen3.8-27b`) | `99.36 s` | **`15.59 s`** | **6.37× faster** |
| Automatic Sorani orthography `word_repairs` applied across showcase | `0` | **`7`** (`4` Cosmos + `3` AI) | Real live `یی`/`ێ` fixes |
| Worst-case subtitle speed spike (`max_cps`) | `60.00 CPS` | **`22.32–31.67 CPS`** | **−47% to −63% peak reduction** |
| Subtitle 95th-percentile speed (`p95_cps`) | `21.57–27.73 CPS` | **`21.94–24.67 CPS`** | Tighter, consistent mobile band |
| Locked-shot camera framing jitter (`crop_jitter_px_rms`) | unmeasured | **`0.00 px` (6/6 clips)** | Mathematically zero drift |
| Upper-third eye-line placement (`eye_line_y_ratio`) | unmeasured | **`0.2735–0.3419` (6/6 clips)** | 100% in golden `0.26–0.40` band |
| Integrated loudness (`LUFS`) / True Peak (`dBTP`) / LRA (`LU`) | `-14.08..-14.00` / `<= -4.04` / `1.6–2.4` | **`-14.03..-13.98` / `<= -4.46` / `1.3–2.7`** | `±0.05 LUFS` precision |
| Edit-seam Dirac click defects (`measure_audio_seam_clicks_db`) | unmeasured | **`0` defects (6/6 clips after Pass 2)** | Pass 2 fixed 1.73× speech wave FP |
| Forensic Grill pass rate | `4/4` (`100%`) | **`6/6` (`100%`, `0` quarantines)** | Zero silent fallbacks |

## 3. Per-Reel V20 Showcase Scorecard

Showcase gallery: `D:\HawEdit-media\reels\2026-11-30-v20-research-grade\V20_RESEARCH_SHOWCASE\client-review.html`
Anonymized blind A/B study (`V19` vs `V20`): `D:\HawEdit-media\reels\2026-11-30-v20-research-grade\BLIND_AB_STUDY\kurdish-ab-ballot.md`

| # | Showcase Clip | Source & Preset | Duration | LUFS / dBTP / LRA | Jitter / Eye-Y | Sub P95 / Max CPS | Repairs | Grill |
|---|---|---|---:|---|---|---|---:|---|
| 1 | `01-cosmos-science-loyalty` | Cosmos 1080p · `viral_gold` | `45.73 s` | `-14.00 / -4.46 / 1.6` | `0.00 px / 0.274` | `24.67 / 26.32` | `4` | `PASSED` |
| 2 | `02-cooking-going-dutch` | Cooking 1080p · `luxury_minimal` | `27.68 s` | `-14.02 / -4.92 / 2.1` | `0.00 px / 0.306` | `21.94 / 22.32` | `0` | `PASSED` |
| 3 | `03-ai-1440p-kurdish-data` | AI 35m 1440p · `crimson_punch` | `45.20 s` | `-14.00 / -6.29 / 2.7` | `0.00 px / 0.311` | `22.78 / 31.67` | `0` | `PASSED` |
| 4 | `04-ai-1440p-50-ideas-train` | AI 35m 1440p · `crimson_punch` | `32.45 s` | `-14.00 / -7.02 / 1.6` | `0.00 px / 0.342` | `21.99 / 28.47` | `0` | `PASSED` |
| 5 | `05-ai-1440p-ai-skills-workflow` | AI 35m 1440p · `crimson_punch` | `45.84 s` | `-13.98 / -6.72 / 1.8` | `0.00 px / 0.315` | `22.08 / 26.47` | `3` | `PASSED` |
| 6 | `06-ai-1440p-erbil-tomato-data` | AI 5m 1440p · `executive_cyan` | `36.06 s` | `-14.03 / -7.13 / 1.3` | `0.00 px / 0.338` | `24.33 / 28.95` | `0` | `PASSED` |

## 4. Known Limits & Honest Notes

- **WSL `wsl_setup` receipt build:** `python -m hawedit.wsl_setup` encountered an upstream WSL2 `uv` standalone CPython 3.12 flag incompatibility (`c++: unrecognized command-line option '-fdebug-default-version=4'`) while compiling `kenlm==0.3.0`; live HTTP `kurdish-omniasr-7b` endpoints (`127.0.0.1:8000` & `8001`) remain healthy, and V20 `hawedit.v8 doctor` now explicitly flags missing `.ready` receipts instead of failing silently. Because `wsl_setup` did not mint a new `.ready` receipt, all 6 Phase 3/4/5 renders used pre-aligned `kurdish-omniasr-7b` transcripts on real 1080p/1440p podcasts rather than an unsupervised 1-hour live-ASR pass.
- **Pass 2 signal-forensics catch:** Live PCM waveform inspection of `cand-01-s1.v8.mp4` at `17.565 s` revealed that Pass 1's seam-click check false-positived on a smooth 4 kHz sinusoidal speech oscillation (`+22.5 ms` past the cut, local impulse crest ratio `1.73×`). Pass 2 added Dirac impulse-isolation (`>= 6.0×` over `±3..16` immediate neighbors within `±12 ms`), eliminating the false-positive quarantine (`28.32 dB`, `0` defects) while preserving `100%` detection of true un-faded DC-step discontinuities.
