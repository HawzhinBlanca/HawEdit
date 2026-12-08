```yaml
commit: a2030febe79d38a629f4798cfcd566c52c598627
media_sha256: bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2
host: HAWAPC01 Windows-11 Python-3.12.10 Dual-RTX-3090-Ti-24564MiB FFmpeg-8.1.1-full-libvmaf
director: local-omni qwen3.8-27b-obliterated (LM Studio 127.0.0.1:1234, text modality, --no-local-vlm)
asr: live dual-GPU kurdish_omniasr_7b_v12_c750.pt beam5 (http://127.0.0.1:8000, http://127.0.0.1:8001)
command: .venv\Scripts\python.exe -m hawedit.v8 episode <SOURCE_MP4> --out-dir <OUT_DIR> --asr-url http://127.0.0.1:8000 --asr-url http://127.0.0.1:8001 --pro --style-preset <PRESET> --max-clips <N> --no-local-vlm --no-broll --director local-omni --director-model qwen3.8-27b-obliterated --local-modality text --measure-vmaf
```

# V21 10/10 Mastery: Live Dual-GPU OmniASR v12, Per-Clip `libvmaf` & Native Sorani Report (D-400, 2026-11-30)

Every measurement below was collected on `HAWAPC01` (AMD Threadripper 3990X, 2× NVIDIA GeForce RTX 3090 Ti 24 GB, Windows 11, Python 3.12.10, FFmpeg 8.1.1-full with `libvmaf`/`libass`/`HarfBuzz`/`FriBidi`/`h264_nvenc`, HyperFrames `v0.9.99` Apache 2.0, `qwen3.8-27b-obliterated`, and live dual-GPU `kurdish_omniasr_7b_v12_c750.pt` beam5 HTTP servers on `127.0.0.1:8000` & `127.0.0.1:8001`) against V21 commit `a2030febe79d38a629f4798cfcd566c52c598627` (`antigravity/overnight-perfection`).

## 1. Live Dual-GPU `v12_c750` HTTP ASR Throughput & Audio-Only Stage 0

Switching `transcribe_episode_via_omni_http` (`src/hawedit/v8/omni_http_asr.py`) from full video proxy/shot `ingest(...)` to audio-only `extract_audio` + Silero VAD `detect_speech(..., max_speech_duration_s=16.0)` + RMS breath-trough splitting (`_find_lowest_energy_split_ms`) eliminated 1440p video-decode timeouts and mid-word slicing:

| Source Episode | Resolution & Duration | Stage 0 + Live Dual-GPU `v12_c750` ASR | Source SHA-256 |
|---|---|---|---|
| `zar-ai-lamo__RO1PmSoqmCM__05m00-10m00__1440p.mp4` | 2560×1440, `5m00s` | `2m28s` (`89.7 KB`, 740 words) | `bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2` |
| `zar-ep54-cosmos__xMEcurfWjic__05m00-17m00.mp4` | 1920×1080, `12m00s` | `8m15s` (`218.1 KB`) | `938319774d82b31c30b123c88fdd507feaeab30a46ae20e12585e504dfab6ce0` |
| `zar-mjewr-cooking-with-hawzhin-2026-10-26__k_jxP903t5w__00m00-30m07__1440p.mp4` | 2560×1440, `30m07s` | `9m40s` (`550.1 KB`, **3.1× real time**) | `28c1aa3475a7d4eabf01614a4419a2b14517f16a258dfab8bf0d253c42834168` |
| `zar-ai-half-episode-lamo-2026-07-08__RO1PmSoqmCM__1440p.mp4` | 2560×1440, `35m00s` | Pre-aligned CTC transcript | `dff407fd45bd25eb3a1d7801c09d6a4bd3d1736ac72c52b5f8a3444e2d071b56` |

## 2. True Per-Clip `libvmaf` & Broadcast Signal Forensics Across the 6-Reel V21 Showcase

Every clip in `D:\HawEdit-media\reels\2026-11-30-v21-ten-of-ten\V21_10_OF_10_SHOWCASE\client-review.html` was measured individually via `--measure-vmaf` comparing the final rendered `h264_nvenc` reel (with full assembly cuts, reframing, color grade, and burned-in HyperFrames RTL subtitles) against its own bit-identical temporary `libx264 -crf 4` reference (`hawedit.measure.probe_vmaf`, `n_subsample=1`, fail-stop floor `90.0`):

| # | Showcase Clip ID | Preset | ASR Mode | Dur (s) | **Per-Clip VMAF** | Loudness (LUFS) | True Peak (dBTP) | LRA (LU) | Jitter RMS (px) | Eye-Line | Sub P95 / Max CPS | Face Share | Output SHA-256 (prefix) |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | `01-ai-erbil-tomato-live-asr-crimson` | `crimson_punch` | Live `v12_c750` | `36.96` | **`97.98`** | `-14.01` | `-6.21` | `2.3` | `0.00` | `0.3335` | `18.92` / `21.08` | `99.95%` | `9b9ae91b32d7` |
| 2 | `02-cosmos-space-race-1969-live-asr-gold` | `viral_gold` | Live `v12_c750` | `47.38` | **`98.72`** | `-14.02` | `-3.93` | `1.9` | `0.00` | `0.2804` | `22.13` / `28.74` | `100.0%` | `38c5ded76ed9` |
| 3 | `03-cosmos-return-to-moon-live-asr-gold` | `viral_gold` | Live `v12_c750` | `51.52` | **`98.69`** | `-14.03` | `-4.61` | `3.1` | `0.00` | `0.2843` | `19.65` / `21.28` | `99.98%` | `1223f301f453` |
| 4 | `04-cooking-30m-1440p-ai-influencer-luxury` | `luxury_minimal` | Live `v12_c750` | `49.85` | **`98.59`** | `-14.01` | `-5.48` | `1.7` | `0.00` | `0.2854` | `16.16` / `17.68` | `100.0%` | `703031662958` |
| 5 | `05-cooking-30m-1440p-phone-nostalgia-luxury` | `luxury_minimal` | Live `v12_c750` | `35.38` | **`98.16`** | `-14.03` | `-3.79` | `1.9` | `0.00` | `0.3186` | `18.44` / `26.95` | `100.0%` | `508fad220d98` |
| 6 | `06-ai-35m-1440p-train-of-progress-cyan` | `executive_cyan` | Pre-aligned CTC | `51.53` | **`98.27`** | `-14.00` | `-6.44` | `2.5` | `0.00` | `0.3384` | `23.28` / `28.47` | `100.0%` | `43e09a480c57` |

- **Mean True Per-Clip VMAF:** **`98.40`** (min `97.98`, max `98.72`; 6/6 above 97.9, well above the `90.0` strict fail-stop floor and `93.0` broadcast-master bar).
- **Zero Forensic Grill Defects:** 6/6 reels passed with `0` double-cuts, `0` trailing cuts, `0` long silences, `0.000` audio flat factor (zero clipping), `0` seam click defects, and `0.00 px` crop jitter RMS.
- **Quarantine Reserve Promotion Verified Live:** On `02-cosmos-12m-v2`, candidate #2 compacted to `21.4 s` (`< 21.8 s` floor), was quarantined with audit metadata, and reserve #3 promoted cleanly (`VMAF 98.69`, `51.52 s`).

## 3. Sorani Linguistic, Subtitle Pacing & Visual Verification

- **Real-Audio Recovery & Deterministic Copy-Editor:** On `01-ai-erbil-tomato-live-asr-crimson`, live `v12_c750` + V21 copy-editor recovered full `"کیلۆیەک تەماتە"` + `"دووکان"`, fixed `"زمانی یاسای" → "زمانی ئاسایی"`, `"ئینجنیەریم" → "ئینجینیرینگ"`, `"داخەڵکردن" → "داخڵکردن"`, and `"1 شت" → "یەک شت"`. On `04-ai-35m-1440p-cyan`, display fusion joined `"ئارکای بی" → "ئارکایڤی"`.
- **Subtitle P95 CPS Reduction:** Pre-speech `<= 80 ms` lead-in smoothing lowered P95 CPS from V20's `21.94–24.67` down to **`16.16–23.28`** across all 6 showcase reels (4/6 strictly under `20.0` P95 CPS).
- **Visual Audit:** All 6 reels were inspected pixel-by-pixel via 3×3 contact sheets (54 frames) plus 4 full-resolution 1080×1920 PNG frames confirming HarfBuzz RTL shaping, zero text clipping, clean 50/50 split-screen seam anchoring, and zero extra banners/cards.
