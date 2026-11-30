```yaml
commit: 8fdcd231a8b6a10361b693ababd5d3428c86a2ed
media_sha256: bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2
host: HAWAPC01 Windows-11 Python-3.12.10 Dual-RTX-3090-Ti-24564MiB FFmpeg-8.1.1-full-libvmaf
director: local-omni qwen3.8-27b-obliterated (LM Studio 127.0.0.1:1234, text modality)
asr: live dual-GPU kurdish_omniasr_7b_v12_c750.pt beam5 (127.0.0.1:8000/8001) + live omniASR_CTC_1B_v2 forced aligners (127.0.0.1:8003/8002)
command: .venv\Scripts\python.exe -m hawedit.v8 episode <SOURCE_MP4> --out-dir <OUT_DIR> --asr-url "http://127.0.0.1:8000|http://127.0.0.1:8003" --asr-url "http://127.0.0.1:8001|http://127.0.0.1:8002" --pro --style-preset <PRESET> --max-clips <N> --director local-omni --director-model qwen3.8-27b-obliterated --local-modality text --measure-vmaf
```

# V22 Research-Grade Kurdish Video Maker Ablation & Verification Report (D-401, 2026-11-30)

Every measurement below was collected on `HAWAPC01` (AMD Threadripper 3990X, 2× NVIDIA GeForce RTX 3090 Ti 24 GB, Windows 11, Python 3.12.10, FFmpeg 8.1.1-full with `libvmaf`/`libass`/`HarfBuzz`/`FriBidi`/`h264_nvenc`, HyperFrames `v0.9.99` Apache 2.0, `qwen3.8-27b-obliterated`, live dual-GPU `kurdish_omniasr_7b_v12_c750.pt` beam5 servers on `:8000`/`:8001`, and paired `omniASR_CTC_1B_v2` Viterbi forced aligners on `:8003`/`:8002`) against V22 commit `8fdcd231a8b6a10361b693ababd5d3428c86a2ed` (`antigravity/overnight-perfection`).

## 1. Pillar 1 Ablation — Live Dual-GPU `v12_c750` + `omniASR_CTC_1B_v2` Onset Sync

Measured on raw 5m 1440p Kurdish AI podcast (`zar-ai-lamo__RO1PmSoqmCM__05m00-10m00__1440p.mp4`, SHA-256 `bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2`) comparing V21's proportional-timing live HTTP output (`timing_source: omni_http_verbose_json`) against V22's paired live CTC-1B Viterbi forced alignment (`timing_source: omni_http_ctc_1b_viterbi`) against the offline CTC-3B Viterbi reference (`zar-ai-lamo__RO1PmSoqmCM__05m00-10m00.transcript.raw.json`, 749 words):

| Sync Metric (vs. CTC-3B Reference) | V21 (`omni_http_verbose_json`) | V22 (`omni_http_ctc_1b_viterbi`) | Delta |
|---|---:|---:|---:|
| Matched identical tokens | `639` | `654` | `+15` |
| **Median word onset error** | `245.0 ms` | **`27.0 ms`** | **9.1× tighter (`-218.0 ms`)** |
| **Mean word onset error** | `300.9 ms` | **`66.8 ms`** | **4.5× tighter (`-234.1 ms`)** |
| **P95 word onset error** | `822.0 ms` | **`223.0 ms`** | **3.7× tighter (`-599.0 ms`)** |
| **Words within `<= 50 ms` onset** | `14.9%` | **`68.2%`** | **`+53.3 pp`** |
| **Words within `<= 80 ms` onset** | `22.2%` | **`82.3%`** | **`+60.1 pp`** |
| **Words within `<= 150 ms` onset** | `35.4%` | **`92.8%`** | **`+57.4 pp`** |
| **Median word offset error** | `255.0 ms` | **`57.0 ms`** | **4.5× tighter (`-198.0 ms`)** |

All live dual-GPU decode + align requests completed in ~2m02s for 5m 1440p with same-GPU `threading.Lock` mutual exclusion and zero OOMs or token-parity fallbacks.

## 2. Pillar 4 Proof — Live Fast `remux-subs` & Bit-Exact Audio Parity

Tested live on two V22 `--pro` renders preserving CQ-14 `.v8.clean.mp4` + `.words.json`:

| Clip & Real Kurdish Typo Fixes | Full Compile Wall | **`remux-subs` Wall** | Speedup | Audio Stream SHA-256 Parity (`-c:a copy`) | Post-Remux Grill & VMAF |
|---|---:|---:|---:|---|---|
| AI 5m r01 (`idx 7: بۆنمە→بۆنموونە`, `idx 57: ئەگەت→ئەگەر`) | `842.81 s` | **`29.56 s`** | **28.5× faster** | **Bit-exact (`1767eb32e091...` before == after)** | `grill_passed=True`, **`libvmaf=98.24`** |
| Cosmos 12m r02 (`idx 83: ئەوەنگ→مانگ`) | `1581.58 s` (2 reels) | **`37.67 s`** | **~21× faster** | Bit-exact (`-c:a copy`) | `grill_passed=True` |

Visual frame inspection confirmed identical 1440p→1080×1920 framing/skin sharpness and exact RTL Kurdish glyph shaping on the repaired words (`بۆنموونە`, `ئەگەر`, `مانگ`).

## 3. Pillar 2 & 3 Live Verification & V22 Master Showcase Forensics

During live runs on `HAWAPC01`, `llama-server.exe` + dual-GPU WSL ASR/aligners held both GPUs at `1,129 MiB` (GPU 0) and `3,252 MiB` (GPU 1) free VRAM (`< 9,000 MiB`). Pillar 3's VRAM gate (`select_local_vlm_device`) detected the headroom ceiling via `nvidia-smi` in `< 50 ms` and skipped local VLM cleanly without triggering CUDA OOM, while Pillar 2's pure-CPU `detect_laughter_and_reaction_spans` populated `.visual.json` on all CTC-aligned reels (1 reaction span on AI 5m, 2 on Cosmos r01, 3 on Cosmos r02) and triggered 50/50 wide 2-shot split-screen during punchline reaction beats.

Every reel in `D:\HawEdit-media\reels\2026-11-30-v22-master\V22_MASTER_SHOWCASE\client-review.html` (plus 8-video shuffled V21-vs-V22 `blind-review-v21-vs-v22.html`):

| # | Showcase Clip ID | Preset | Features Exercised | Dur (s) | **Per-Clip VMAF** | Loudness (LUFS) | True Peak (dBTP) | LRA (LU) | Jitter RMS (px) | Sub P95 CPS | Clean Base (MB) | Output SHA-256 |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | `01-ai-5m-1440p-ctc1b-remuxed-crimson` | `crimson_punch` | Live CTC-1B + laughter split + `remux-subs` (2 fixes) | `25.17` | **`98.24`** | `-13.96` | `-7.04` | `1.6` | `0.00` | `24.09` | `48.9` | `b1e904f0beb7486fe938c4013d00c97f78cb416166306a8a2d60690cf786ff3b` |
| 2 | `02-cosmos-12m-ctc1b-split-gold` | `viral_gold` | Live CTC-1B + 2 acoustic reactions + 50/50 split | `37.60` | **`98.18`** | `-14.03` | `-4.12` | `1.7` | `0.00` | `23.53` | `73.1` | `592818826c263b8addedfe630e8d5e1e1caae470863e5de1be0ae1fc0fd3a60b` |
| 3 | `03-cosmos-12m-ctc1b-remuxed-gold` | `viral_gold` | Live CTC-1B + 3 acoustic reactions + `remux-subs` (`مانگ`) | `30.53` | **`97.82`** | `-14.06` | `-4.55` | `2.2` | `0.00` | `23.81` | `59.7` | `4b6b4fbc74c05db5e4f2341a76a89ece05b45383c0b56a5d187f48dcd66fd522` |
| 4 | `04-cooking-30m-1440p-music-stem-luxury` | `luxury_minimal` | Live custom WAV `--music-stem` (phrase-ducked) + split | `49.85` | **`98.33`** | `-13.99` | `-5.28` | `1.7` | `0.00` | `16.16` | `96.8` | `e1f5e3652f8289ef8f885316bcc27eef4e432e5b9bf71826396fed6dc406922e` |

- **Mean per-clip `libvmaf` across all 4 V22 reels:** **`98.14`** (`97.82`–`98.33`, even across CQ-14 `.v8.clean.mp4` + NVENC subtitle overlay compositing).
- **Forensic grill pass rate:** **`4 / 4` (`100%`)**, `0` double-cuts, `0` trailing cuts, `0` long silences, `0.00 px` jitter, `100%` face share.
- **Unchecked live edge cases (honest scope):** Live `TimeLens2-4B` / `VideoChat3-4B` GPU-1 execution was cleanly gated off during this run because `llama-server.exe` + dual WSL aligners left `< 9,000 MiB` free VRAM on both GPUs (unit-tested for both auto-selection and fail-stop); `--audio-proofread` live call requires `GEMINI_API_KEY` or an audio-capable local omni server (verified via unit test); Pillar 5 `calibrate` awaits `>= 10` real human ballots from `blind-review-v21-vs-v22.html` (unit-tested end-to-end with 9-sample refusal and 12-sample bounded `±15%` fit).
