```yaml
commit: 19045b600546858fd33d6d591499bf79a1a9cc17
media_sha256: bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2
host: HAWAPC01 Windows-11-10.0.26300 Threadripper-3990X Python-3.12.10 Dual-RTX-3090-Ti-24564MiB FFmpeg-8.1.1-full-libvmaf
command: bash scripts/verify.sh
```

# Overnight Reliability Hardening (Waves 1–5) & Full Gate Verification Report (2026-12-01)

All measurements below were collected on `HAWAPC01` (Windows 11 Pro `10.0.26300`, AMD Ryzen Threadripper 3990X 64C/128T, 255.9 GB RAM, 2× NVIDIA GeForce RTX 3090 Ti 24,564 MiB each, driver `621.40` / CUDA `13.5`, `.venv` CPython `3.12.10`, FFmpeg `8.1.1-full` with `libass`/`HarfBuzz`/`FriBidi`/`libvmaf`/`h264_nvenc`, `skia-python 144.0.post2`, `uharfbuzz 0.56.0`, Node `v24.15.0`) on branch `antigravity/overnight-perfection`.

## 1. Waves 1–5 Commit Ledger & Independent Adversarial Review Scores

Baseline before overnight hardening: `1f9c3e0` (`7,147` tests, `59m08s` pytest wall time, `7,952` coverage floor inflated by 9 test files).

| Wave | Scope | Commits | Independent OCR Adversarial Review |
|---|---|---|---|
| Wave 1 | Full read-only audit (core media, Studio/web/recovery, V8 engine, CI/harness/live E2E) | Audit-only baseline (`1f9c3e0`) | Read-only discovery |
| Wave 2 | Core media escaping, VFR, provenance, OOM bounds, and Linux paths | `8d93dfb`, `b2ff170` | **CLEAN (`0` Critical, `0` High, `0` Medium)** |
| Wave 3 | Studio web, recovery, uploads, doctor, V8 CLI, and Linux-CI test portability | `b6adae1`, `25de0e4` | **CLEAN (`0` Critical, `0` High, `0` Medium)** |
| Wave 4 | V8 timeline sync, wire tokens, ASR abort, UTF-8, fail-stop, and live E2E findings | `f89dd86`, `8084376` | **CLEAN (`0` Critical, `0` High, `0` Medium)** |
| Wave 5 | `CoverageTracer` exact-path isolation + PEP 669 `sys.monitoring`, `gate.yml`/`release.yml` portability, `test_build.py` fixture reuse, floor ratchet (`D-402`) | `5ad0bbe`, `19045b6`, `0b9e657` | **CLEAN (`0` Critical, `0` High, `0` Medium)** |

## 2. Full Mandatory Gate Result (`bash scripts/verify.sh` on `19045b6`, 2026-12-01)

- **Gate verdict:** `VERIFY OK — hawedit gate green` (exit `0`)
- **Static checks:** `ruff check` (`All checks passed!`), `mypy --strict` (`Success: no issues found in 508 source files`), `ruff format --check` (`508 files already formatted`), `scripts/guard-test.sh` (`GUARD OK — 56 checks passed`)
- **Test evidence (2026-12-01):** **`7,276` collected, `7,276` passed, `0` failed, `0` errored, `0` skipped** (`+129` tests vs `1f9c3e0` baseline; `scripts/test-count.floor` ratcheted `7147 -> 7276` in `0b9e657`)
- **Wall-clock timing:**
  - Pytest wall time: **`2750.97 s` (`45m50s`)** vs baseline `3548.42 s` (`59m08s`) on `1f9c3e0` — **`797.45 s` (`13m17s`, `-22.5%`) faster** while executing `+129` additional tests
  - Full `scripts/verify.sh` wall time (lint + mypy + format + pytest + evidence grader): **`2794.35 s` (`46m34s`)**
- **VEX binding:** `security/wsl-asr-vex.json` `source_sha256` = `b82f345a97ce21d07c4eb53939480edfde29a1cc8996ed5bd6d936c7910c1b59` (`reviewed=2026-11-25`, `expires=2026-12-25`, synced with `tests/test_vex.py` and `DECISIONS.md` `D-402`).

### Truthful Core Statement Coverage (`CoverageTracer` with Zero Test-File Contamination)

Eliminating `fn.endswith(name)` contamination (`D-402`) and switching to PEP 669 `sys.monitoring` yielded **`7,997 / 8,652` statements (`92.4%`)** on CPython `3.12.10` (exceeding the prior inflated `7952` floor by `+45` statements; `scripts/coverage.floor` ratcheted `7952 -> 7997` in `0b9e657`):

| Core Module (`src/hawedit/`) | Covered | Executable (Py 3.12.10) | Executable (Py 3.11.15) | Coverage (Py 3.12.10) |
|---|---:|---:|---:|---:|
| `boundary.py` | `246` | `250` | `244` | `98.4%` |
| `captions.py` | `2,370` | `2,556` | `2,469` | `92.7%` |
| `clip.py` | `834` | `877` | `875` | `95.1%` |
| `delivery.py` | `499` | `526` | `506` | `94.9%` |
| `measure.py` | `1,044` | `1,129` | `1,104` | `92.5%` |
| `reframe.py` | `1,283` | `1,416` | `1,345` | `90.6%` |
| `render.py` | `1,721` | `1,898` | `1,841` | `90.7%` |
| **Total** | **`7,997`** | **`8,652`** | **`8,384`** (`-268` `co_lines()`) | **`92.4%`** |

## 3. Live Dual-GPU E2E & Operational Stress Proofs (Wave 4, `f89dd86`, 2026-12-01)

Executed against real 1440p Kurdish podcast media (`zar-ai-lamo__RO1PmSoqmCM__05m00-10m00__1440p.mp4`, SHA-256 `bbc2acc40bb9f69a0e1fc31b7fadc7353e628eae8acd9d69638fcda513fd95a2`) and live local services on `HAWAPC01`:

1. **`v8 doctor` under `PYTHONIOENCODING=cp1252`:** PASS — exit `0` (`1.30 s` text / `1.21 s` `--json`), zero `UnicodeEncodeError`, `ready_for_production=true` (`7 ok, 2 warn, 0 fail`).
2. **Real-Media Test Tier (`tests/media/test_current_media_tier.py`):** PASS — `2 passed, 0 failed, 0 skipped` in `77.83 s` (`HAWEDIT_MEDIA_ROOT=D:\HawEdit-media`).
3. **Live Dual-GPU NVENC + HTTP OmniASR 7B + CTC-1B + `local-omni` E2E (`v8 episode`):** PASS — exit `0`, wall `660.70 s` (dual-GPU same-GPU pairing `8000|8003` + `8001|8002` ~`105 s` -> `739` words `omni_http_ctc_1b_viterbi`), pure JSON stdout (`10,223 B`, `0 B` stderr). Clip `r01-mc` (`1080x1920`, `35.84 s`, `25.0 fps`): **`grill_passed=true`** (`0` defects), **`VMAF=98.14`**, **`loudness_lufs=-14.0`**, **`true_peak_dbtp=-6.22`**, `lra_lu=2.3`, `crop_jitter_px_rms=0.0`, `eye_line_y_ratio=0.3315`, `face_share=0.9998`, `subtitle_p95_cps=23.33`, `0` leaked `.v8.overlay.mov` or `.remux_stage.mp4`, `0` literal wire tokens (`LIST:`/`VS:`/`;;`), `client-review.html` inline JS `node --check` exit `0`.
4. **Live `remux-subs` E2E Round-Trip (`--fix 0=تاقیکردنەوە`):** PASS — exit `0`, wall `26.68 s`, `grill_passed=true` (`0` defects), SHA-256 refreshed across all 6 artifacts (`.v8.mp4`, `.words.json`, `.v8.ass`, `.v8.srt`, `.v8.social.zip`, `.grill.json`) with exact `.v8.social.zip:reel.mp4` parity and `0` leaked temps.
5. **Live Studio HTTP Server Smoke (`127.0.0.1:0`):** PASS — `SO_EXCLUSIVEADDRUSE` blocked duplicate bind (`WinError 10048`/`10013`), `GET /`, `/api/status`, `/api/history`, `/api/v8/doctor`, `/api/v8/presets` all returned `200` (inline JS `node --check` exit `0`), clean shutdown with `0` leaked threads.

## 4. Honest Unchecked Scope / Known CI Caveats

- Remote GitHub Actions `ubuntu-latest` execution of `.github/workflows/gate.yml` is pending push/PR CI; local verification was performed on Windows 11 (`HAWAPC01`).
- Two pre-existing cross-environment caveats remain documented rather than masked: (a) Python 3.11 (`gate`) vs Python 3.12 (`python-312-compat`) exhibits a `-268` `co_lines()` executable-line delta against a single integer `scripts/coverage.floor` (`D-402`), and (b) Windows FFmpeg `8.1.1-full` vs Linux pinned FFmpeg `n8.0.1` pixel rendering differences for `tests/golden/kurdish-*.png` remain untouched (enforcement surface, requires owner approval).
