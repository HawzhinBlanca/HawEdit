---
name: hawedit-zarpodcast-stress-test
description: >-
  Runs a strict fail-stop, 14-bit end-to-end real-media stress test of HawEdit on long-form
  landscape YouTube ZARPODCAST episodes (local D:\HawEdit-media\sources library or YouTube URL),
  discovering top stories and compiling one adaptive-length (30 s to 3 min) high-grade Kurdish
  Sorani 9:16 vertical reel exercising EVERY HawEdit feature at highest quality — including
  Kurdish ASR/alignment, Invariant #1, story_context_graph closure, Ballium 1.10x guarded cut
  picker, semi-Markov DP virtual camera with L/J-cuts, YuNet + Light-ASD + 50/50 split-screen,
  zero-VRAM visual saliency + platform safe zones + grounded cards/hook banner, Skia/uHarfBuzz
  or HyperFrames animated RTL subtitles, Watch-Before-Ship + Forensic Grill, live remux-subs
  1:1 word fix, signed EditorialPlan + OTIO 0.18.1 roundtrip, client delivery pack, and mandatory
  pixel inspection via read_file. Make sure to use this skill whenever the user asks to
  stress-test HawEdit on real media or ZARPODCAST, test every HawEdit feature end-to-end on a
  long Kurdish podcast, build an adaptive 30s-to-3-minute reel and verify every single bit, or
  find and fix real-media pipeline defects in a closed loop until 10/10. Do NOT use merely for
  a plain one-shot render without 14-bit auditing (use pro-kurdish-reel) or pure code audits
  without running real ZARPODCAST media (use hawedit-principal-team).
---

# HawEdit ZARPODCAST Real-Media 14-Bit Stress Test

Execute a relentless, closed-loop real-media stress test of HawEdit on a **real long-form
landscape Kurdish (Sorani/`ckb`) ZARPODCAST episode**. Every HawEdit subsystem runs together at
maximum quality on real 4K multi-camera footage, monitored across **14 deterministic bits** plus
mandatory **pixel-level visual inspection**. If ANY bit fails, halt immediately, fix the root
cause in HawEdit source code with a regression test, pass static/unit gates, and re-run from
scratch until all 14 bits and visual inspection score **10/10**.

Why this discipline matters: unit tests on synthetic clips cannot catch dead CLI flags, stale
sidecars after `remux-subs`, subtle Kurdish diacritic clipping, burned-in teaser collisions,
4K VP9 multi-camera ASD drift, or meaning-reversing story cuts. Only a real-media full-stack
run with zero silent fallbacks proves HawEdit is ship-ready.

---

## Phase 0: Preflight & Real ZARPODCAST Source Selection

1. **Verify environment readiness** from the HawEdit repository root (Windows venv
   `.venv\Scripts\python.exe`, POSIX `.venv/bin/python`):
   ```powershell
   .venv\Scripts\python.exe -m hawedit.v8 doctor --json --work-dir D:\HawEdit-media\reels
   ```
   Confirm pinned `ffmpeg`/`ffprobe`, NVENC/encoder availability, Kurdish fonts (`Vazirmatn` /
   `Noto Naskh Arabic`), YuNet/Light-ASD models, and free disk space before spending GPU time.
2. **Choose the real long-form landscape ZARPODCAST source** (never mutate or delete files in
   `D:\HawEdit-media\sources\`):
   - **YouTube URL** (downloaded & cached automatically): pass the full YouTube URL to
     `python -m hawedit.v8 episode <youtube_url> --source-library D:\HawEdit-media\sources`.
   - **Canonical local 4K ZARPODCAST masters** under `D:\HawEdit-media\sources\`:
     - `zar-ai-half-episode-lamo-2026-07-08__RO1PmSoqmCM.mp4` (39:52, 3 cameras + wide two-shot + lower-thirds + teaser — best all-around full-episode test).
     - `zar-mjewr-cooking-with-hawzhin-2026-10-26__k_jxP903t5w.mp4` (1:07:42, guest wears sunglasses — hardest YuNet/ASD stress).
     - `zar-ep54-younis-gardwni-cosmos-2026-11-12__xMEcurfWjic.mp4` (1:47:41, ~16k words — long-episode story discovery & memory stress).
   - **Fast 5-minute 4K excerpt** (for tight fix-verify iterations before full-episode sign-off):
     `D:\HawEdit-media\excerpts\zar-ai-lamo__RO1PmSoqmCM__05m00-10m00.mp4` (300 s, both speakers + wide two-shot).
3. **Transcript acquisition**: pass an existing aligned word transcript (`--transcript <path>`)
   or run Stage 0/1 Kurdish OmniASR + forced alignment live (`--use-omni-asr` or `--asr-url` +
   `--align-url`). Never invent or uniformly interpolate word timestamps.

---

## Phase 1: Full-Feature Adaptive Compile (30 s – 3 min)

Discover the top stories and subjects across the episode, then compile **ONE consistent,
self-contained, high-grade story** whose duration adapts naturally to subject depth from
**30 seconds to 3 minutes (`30_000..180_000 ms`)**:
- Never artificially pad a tight 40-second punchline with filler.
- Never prematurely chop a rich 2.5-minute deep-dive — passing explicit `--min-duration-ms 30000
  --max-duration-ms 180000` overrides `--pro`'s 58-second default cap so HawEdit lets the story
  breathe to its true narrative payoff.

Run the full-episode compiler into a clean run folder (e.g.
`D:\HawEdit-media\reels\<YYYY-MM-DD>-zarpodcast-stress-<iter>`), activating **EVERY** HawEdit
feature at highest quality:

```powershell
.venv\Scripts\python.exe -m hawedit.v8 episode `
  "D:\HawEdit-media\sources\zar-ai-half-episode-lamo-2026-07-08__RO1PmSoqmCM.mp4" `
  --transcript "<aligned_words.json>" `
  --out-dir "<run_dir>" `
  --max-clips 1 `
  --min-duration-ms 30000 `
  --max-duration-ms 180000 `
  --story-mode semantic-multicut `
  --cold-open `
  --cut-picker-mode guarded `
  --camera-planner semi-markov `
  --platform-profile reels `
  --sub-engine skia `
  --style-preset viral_gold `
  --music-mood curious `
  --show-hook-banner `
  --show-cards `
  --keep-clean-base `
  --export-otio `
  --director gemini
```

Configuration notes:
- Swap `--platform-profile` to `tiktok` or `shorts` when the user targets those platforms,
  `--sub-engine hyperframes` when testing HyperFrames motion graphics, and `--director local-omni`
  (or `offline`) when running fully local without Gemini credentials. Pass `--speaker-name` /
  `--end-card-title` when stress-testing lower-thirds and outro end-cards as well.
- If compiling a specific discovered sentence range directly (single-clip mode), include
  `--client-pack` alongside every flag above so `.v8.srt`, `.v8.edl`, `.v8.cover.png`,
  `.v8.social.zip`, and `client-review.html` are all emitted:
  ```powershell
  .venv\Scripts\python.exe -m hawedit.v8 "<source_mp4>" `
    --transcript "<aligned_words.json>" --sentences "<start>-<end>" `
    --out-dir "<run_dir>" --clip-id "<clip_id>" `
    --cut-picker-mode guarded --camera-planner semi-markov --platform-profile reels `
    --sub-engine skia --style-preset viral_gold --music-mood curious `
    --show-hook-banner --show-cards --keep-clean-base --export-otio --client-pack
  ```
- **Zero-compromise flags:** NEVER pass `--no-asd`, `--no-critique`, `--no-cinema-grade`,
  `--no-banter-split`, or `--no-grill`. Every quality engine must stay live.

---

## Phase 2: Live `remux-subs` 1:1 Sorani Word Fix Proof

A real production pipeline must survive post-render Kurdish spelling corrections without
re-rendering video or leaving stale signed plans and OTIO timelines behind. After Phase 1
succeeds:

1. Inspect `<clip_dir>\<clip_id>.words.json` and pick a real Sorani ASR typo (or, if ASR was
   already spotless, a clean 1:1 Sorani spelling polish at a real `idx`). Note the pre-remux
   `revisions` count and `signature` in `<clip_id>.editorial_plan.json`.
2. Apply the live 1:1 fix against the clean base:
   ```powershell
   .venv\Scripts\python.exe -m hawedit.v8 remux-subs "<clip_dir>\<clip_id>.v8.mp4" `
     --fix "<IDX>=<CORRECTED_SORANI_WORD>"
   ```
3. Confirm in the JSON response and updated sidecars that:
   - `.v8.clean.mp4` was reused (fast ~15 s subtitle re-composite, no full video re-encode).
   - Invariant #1 holds: word `IDX` updated cleanly while every other word & timestamp stayed intact.
   - `.editorial_plan.json` chained a new `TokenRevision` (`base_version` -> `new_version`),
     kept immutable base `tokens`, and refreshed its `sha256:` signature.
   - `.v8.otio` refreshed cleanly and still round-trips with `max_audio_dst_error_samples == 0.0`.
   - If `.editorial_plan.json` or `.v8.otio` went stale after `remux-subs`, treat that as a
     **real HawEdit bug** — halt, fix `remux_v8_clip_subtitles` in `src/hawedit/v8/compiler.py`,
     add a regression test, and re-run from scratch!

---

## Phase 3: Run the 14-Bit Deterministic Monitor

Run the bundled monitor script (use `.agents\skills\hawedit-zarpodcast-stress-test\scripts\hawedit_stress_monitor.py`
inside the HawEdit repo or `C:\Users\Wareen\.agents\skills\hawedit-zarpodcast-stress-test\scripts\hawedit_stress_monitor.py`
globally):

```powershell
.venv\Scripts\python.exe ".agents\skills\hawedit-zarpodcast-stress-test\scripts\hawedit_stress_monitor.py" `
  --clip-dir "<clip_dir>" `
  --clip-id "<clip_id>" `
  --source-mp4 "<source_mp4>" `
  --contact-sheet-out "<clip_dir>\<clip_id>.stress_contact_sheet.jpg" `
  --min-dur-s 30 --max-dur-s 180 `
  --require-client-pack `
  --json
```

The script exits `0` **only** if all 14 bits pass, and exits `2` listing every failed bit and
root-cause hint if even one bit regresses:

| Bit | Name | Core Pass Gate |
|---|---|---|
| 1 | `source_landscape` | Landscape `>=1280x720`, `width > height`, audio present, `>=180 s` |
| 2 | `output_vertical_9_16` | `1080x1920` H.264/AAC, valid A/V, duration in `[30 s, 180 s]` |
| 3 | `kurdish_sorani_invariant1` | Sorani tokens (incl. Arabic-Indic/ASCII numerals), `0` Arabic `ي`/`ك`, monotonic timestamps, `.v8.srt` matches |
| 4 | `story_context_closure` | `story_context_graph.verify_context_closure` -> `0` meaning-reversal violations |
| 5 | `guarded_cut_picker_audio` | `seam_click_defects == 0`, non-null `max_seam_click_db` when `seam_cuts_ms` present, `lra_lu <= 8.0`, `long_silences == []`, `true_peak <= -0.5 dBTP` |
| 6 | `semi_markov_camera_craft` | `.camera_plan.json` `min_shot_ms >= 1000`, `0` flash shots `<=250ms`, `eyeline_violation_count == 0`, valid `decision_log`, `double_cuts == 0` |
| 7 | `asd_framing_stability` | `crop_jitter_px_rms <= 1.0`, `eye_line_y_ratio` in `[0.20, 0.45]`, non-empty `locked_crops` |
| 8 | `visual_saliency_and_platform` | Valid `.saliency.json` (if present), `.words.json` records `platform_profile` + `protected_boxes_ms` |
| 9 | `subtitles_and_rtl_pacing` | `0 < subtitle_p95_cps <= 28.0`, `trailing_cuts == []`, non-empty `.v8.srt` |
| 10 | `watch_before_ship_and_grill` | `grill_passed == true`, `0` defects, `.grill.json` `mp4_path` resolves to final `.v8.mp4` (never `.remux_stage.*`), strict `DirectorScript` valid |
| 11 | `editorial_ir_signed` | `verify_editorial_plan == true`, `sha256:` matches `plan_digest()`, `camera_shot_*` decisions, revised `display_views`, platform match, conformed source timecodes, confidential `file://<basename>` URI redaction (with `--confidential` or `words.confidential`) |
| 12 | `otio_roundtrip_verified` | `import_otio_json` + `verify_otio_roundtrip == true`, `max_audio_dst_error_samples <= 1.0`, hashes intact |
| 13 | `clean_base_and_delivery_pack` | Valid `.v8.clean.mp4` + `.v8.cover.png`, `.v8.srt`, `.v8.social.zip`, `client-review.html` |
| 14 | `visual_contact_sheet` | Crisp `3x2` contact sheet (`10/25/45/65/80/92%`) + full-res hook (`1.2s`) & mid (`50%`) grabs |

Read `references/bit-by-bit-checklist.md` whenever any bit fails or needs deeper threshold context.

---

## Phase 4: Mandatory Visual Pixel Inspection (`read_file`)

Passing automated exit code `0` is **necessary but never sufficient** — pixels never lie.
Immediately open and inspect ALL generated images using `read_file`:

1. **6-frame `3x2` contact sheet** (`<contact_sheet_out>`).
2. **Full-res hook grab** (`<stem>_hook_1p2s.jpg`) — inspect hook banner clearance, top safe zone,
   Sorani ligatures/diacritics, and active-word pill placement at native `1080x1920`.
3. **Full-res mid-clip grab** (`<stem>_mid_50pct.jpg`) — inspect face framing, subtitle outline,
   and bottom platform UI clearance.
4. **Targeted closeup grabs** whenever present in `.camera_plan.json`, `.director.json`, or
   `.words.json` (extract one frame via `ffmpeg -v error -ss <ts> -i <mp4> -frames:v 1 <out.jpg>`
   and open with `read_file`):
   - A **J-cut / L-cut reaction frame** (first `cut_type` in `{"j_cut", "l_cut"}`),
   - A **grounded card frame** (first card interval if `--show-cards` placed one),
   - A **50/50 split-screen banter frame** (if `split_screen_windows_ms` is non-empty),
   - An **end-card frame** (final `1.0 s` if `--end-card-title` was set).

Verify every item in the Visual Pixel Inspection Rubric (`references/bit-by-bit-checklist.md`):
zero broken RTL glyphs, zero forehead/chin/caption overlap, zero burned-in `"لەم پۆدکاستەدا:"`
collisions, zero cropped faces, zero dead/corrupt frames.

---

## Phase 5: Strict Fail-Stop Closed Loop

If **ANY** automated bit (1–14) exits non-zero OR **ANY** visual pixel defect is spotted:

1. **HALT immediately** — do NOT show a failing reel to the user as complete, do NOT disable a
   flag, and do NOT relax a threshold.
2. **Diagnose & fix root cause** in HawEdit source code (`src/hawedit/**`) using
   `references/bit-by-bit-checklist.md` while upholding every `AGENTS.md` invariant (zero silent
   fallbacks, exact clock separation, Sorani Invariants #1–#4, tamper boundaries).
3. **Add a permanent regression test** in `tests/` that reproduces the failure without the fix.
4. **Pass static & unit gates** before re-running media:
   - Run `ruff format src tests scripts` (and re-pin `security/wsl-asr-vex.json` +
     `tests/test_vex.py` if `src/hawedit/**` changed).
   - Run `ruff check src tests scripts`, `ruff format --check src tests scripts`,
     `mypy src tests scripts`, plus affected `pytest` suites and `tests/test_vex.py`.
   - Unset `HAWEDIT_MEDIA_ROOT` before running `bash scripts/verify.sh`.
5. **RE-RUN THE ENTIRE PIPELINE FROM SCRATCH** into a fresh output directory (Phases 1 -> 2 -> 3
   -> 4). Loop until **14/14 automated bits pass AND visual inspection is 10/10**.

---

## Final Deliverable Format (Only After 14/14 + Visual 10/10)

Present a crisp, evidence-backed summary with clickable `file:///` links:

1. **Final Reel & Delivery Pack**: links to `.v8.mp4`, `.v8.clean.mp4`, `.v8.social.zip`,
   `client-review.html`, `.v8.cover.png`, `.v8.srt`, `.editorial_plan.json`, and `.v8.otio`.
2. **Visual Proof**: links to the `3x2` contact sheet, hook/mid full-res grabs, and any targeted
   J-cut/card/end-card grabs inspected, with concrete pixel observations.
3. **Story Selection & Adaptive Duration**: top subjects discovered across the ZARPODCAST
   episode, why the chosen story won, and why its final duration (`XX.X s` inside `30–180 s`)
   fits the subject depth.
4. **Live `remux-subs` Proof**: exact word fix applied, runtime, chained `TokenRevision` count,
   refreshed `.editorial_plan.json` signature, and `0.0`-sample OTIO roundtrip confirmation.
5. **Full 14-Bit Scorecard Table**: Bit 1–14 status (`PASS`), exact measured metrics, and
   hardware/library provenance (GPU, ffmpeg version, HawEdit commit).
6. **Loop Iterations & Fixes** (if any defects were caught and repaired): root cause, file:line
   patch, regression test added, and gate results.
7. **Skipped / Residual Risks** (1–2 honest lines): explicitly state anything not checked (e.g.
   clean-runner CI `verify.sh`, alternate platform profiles, or external YouTube download if a
   cached local master was used).
