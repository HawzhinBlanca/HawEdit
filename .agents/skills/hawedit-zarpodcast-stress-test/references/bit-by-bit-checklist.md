# HawEdit 14-Bit Stress-Test Rubric & Root-Cause Fix Guide

Reference guide for `scripts/hawedit_stress_monitor.py`. Consult this whenever any bit fails
during a ZARPODCAST stress test to locate the responsible HawEdit subsystem, diagnose the root
cause, and write a permanent behavioral regression test before re-running from scratch.

## Contents

- [Automated Bits 1–14 Rubric](#automated-bits-114-rubric)
- [Live `remux-subs` Verification Rubric](#live-remux-subs-verification-rubric)
- [Visual Pixel Inspection Rubric (Bit 14 Manual Sign-Off)](#visual-pixel-inspection-rubric-bit-14-manual-sign-off)
- [Root-Cause Fix & Re-Run Gate Checklist](#root-cause-fix--re-run-gate-checklist)

---

## Automated Bits 1–14 Rubric

### Bit 1 — `source_landscape`
- **Check:** `ffprobe` on `--source-mp4`.
- **Pass criteria:** File exists and non-empty; video stream has `width > height`, `width >= 1280`, `height >= 720`; audio stream present; duration `>= 180.0 s`.
- **Why it matters:** Stress-testing on vertical pre-cropped clips or 20-second toys hides reframing, ASD tracking, wide-shot splitting, and long-form story discovery defects.
- **Root-cause fix:** Point `--source-mp4` at a real ZARPODCAST master under `D:\HawEdit-media\sources\` (or `D:\HawEdit-media\excerpts\zar-ai-lamo__RO1PmSoqmCM__05m00-10m00.mp4`, 300 s 4K VP9) or re-download cleanly via `python -m hawedit.v8 episode <youtube_url> --source-library D:\HawEdit-media\sources`. Inspect `src/hawedit/v8/youtube.py` if YouTube download picked a low-res or vertical format.

### Bit 2 — `output_vertical_9_16`
- **Check:** `ffprobe` on `<clip_dir>/<clip_id>.v8.mp4`.
- **Pass criteria:** Video stream is `1080x1920`, `codec_name == "h264"`; audio stream is `codec_name == "aac"`; duration within adaptive bounds `[min_dur_s, max_dur_s]` (default `[30.0, 180.0]`).
- **Why it matters:** Catches broken NVENC/x264 muxing, aspect-ratio distortion, truncated encodes, or `--pro`'s 58 s cap prematurely chopping a rich multi-minute deep-dive story.
- **Root-cause fix:** Check `src/hawedit/v8/__main__.py` (`--min-duration-ms 30000 --max-duration-ms 180000` explicit override), `src/hawedit/v8/compiler.py` filtergraph scaling/crop, and `src/hawedit/render.py` encoder probe. Add regression test in `tests/test_v8_compiler.py` or `tests/test_v8_episode.py`.

### Bit 3 — `kurdish_sorani_invariant1`
- **Check:** `.words.json` + `.v8.srt` (parsed structurally by SRT cue block so numeric Kurdish/Arabic-Indic or ASCII payloads like `٢٠٢٥` / `2025` are never mistaken for cue index numbers; falls back to `.v8.ass` only when `--require-client-pack` is unset).
- **Pass criteria:** Non-empty Sorani Kurdish tokens (`\u0600-\u06FF` present); zero Arabic-only `\u064a` (`ي`) or `\u0643` (`ك`) regressions in any word, `hook_title_ckb`, or subtitle file; strictly valid monotonic word timestamps (`start_ms >= 0`, `end_ms > start_ms`, non-decreasing `start_ms`, no >5 ms backwards overlap); every canonical word appears in order in `.v8.srt` (or present in `.v8.ass`).
- **Why it matters:** Upheld by `BLUEPRINT.md §4.1` Invariant #1 — silently dropping words, corrupting Sorani `ی`/`ک` into Arabic `ي`/`ك`, or letting timestamps drift backwards breaks karaoke highlighting and viewer trust.
- **Root-cause fix:** Inspect `src/hawedit/normalize.py` (`normalize_sorani`), `src/hawedit/forced_alignment.py`, `src/hawedit/v8/compiler.py` (`rebase_words_to_clip`, `WordRepair` application), and `src/hawedit/v8/delivery_pack.py` (`build_srt` export). Add regression test in `tests/test_normalize.py` or `tests/test_v8_delivery_pack.py`.

### Bit 4 — `story_context_closure`
- **Check:** Segments compiled `.words.json` sentences (`segment_sentences`, re-segmenting at `pause_ms=300` when silence tightening compressed pauses below 500 ms), checks `detect_discourse_cues` on the opening sentence, builds `StoryContextGraph(nodes, dialect="ckb")`, and runs `verify_context_closure(...)`.
- **Pass criteria:** `is_closed == True`, `has_meaning_reversal == False`, `violations == []`, `unresolved_referents == []`.
- **Why it matters:** Dropping a trailing negation/qualifier (`بەڵام`, `نییە`, conditional clause) or starting cold on an unresolved referent (`ئەوە`, `ئەمە`) reverses what the podcast guest actually meant.
- **Root-cause fix:** Inspect `src/hawedit/story_context_graph.py` and `src/hawedit/v8/story_editor.py` (`plan_episode_multicut_stories`, `refine_story_pruning`, `verify_story_meaning_preservation`). Ensure pruning cannot excise a dependent qualifier/negation or open on an unresolved pronoun. Add regression test in `tests/test_story_context_graph.py` or `tests/test_v8_story_editor.py`.

### Bit 5 — `guarded_cut_picker_audio`
- **Check:** `.grill.json` (`seam_click_defects`, `max_seam_click_db`, `lra_lu`, `long_silences`) cross-checked with `.words.json` (`seam_cuts_ms`) + ITU-R BS.1770-5 true peak via `hawedit.audio_craft.measure_true_peak_dbfs` on decoded 48 kHz stereo PCM from `.v8.mp4`.
- **Pass criteria:** `seam_click_defects == []`, non-null `max_seam_click_db` whenever `seam_cuts_ms` is non-empty (prevents dropped seam-click checks after `remux-subs`), `lra_lu <= 8.0`, `long_silences == []`, `-60.0 < true_peak_dbfs <= -0.5`.
- **Why it matters:** Mid-phoneme cuts produce audible pops/clicks (`seam_click_defects`); hot mastering clips mobile speakers (`> -0.5 dBTP`); wild loudness range (`> 8 LU`) makes viewers lunge for the volume button; dead air kills retention.
- **Root-cause fix:** Verify `--cut-picker-mode guarded` is wired through `src/hawedit/v8/episode.py` -> `src/hawedit/v8/compiler.py` -> `src/hawedit/audio_craft.py` (Ballium `1.10x` RMS valley guard, equal-power crossfades, limiter ceiling). Add regression test in `tests/test_audio_craft.py`.

### Bit 6 — `semi_markov_camera_craft`
- **Check:** `.camera_plan.json` + `.grill.json` (`double_cuts`).
- **Pass criteria:** `.camera_plan.json` exists and valid; non-empty `shots` with `min_shot_ms >= 1000` and `0` flash shots (`<= 250 ms`); `eyeline_violation_count == 0` (present & non-negative int); `decision_log` length matches `shots` with non-empty `chosen_camera_id` and `rationale` on every entry; `.grill.json` `double_cuts == []`.
- **Why it matters:** Sub-second flash cuts and double-cuts right after source camera switches look amateurish and cause motion sickness; missing `decision_log` means the semi-Markov DP planner did not actually run.
- **Root-cause fix:** Verify `--camera-planner semi-markov` propagation in `src/hawedit/v8/episode.py` and `src/hawedit/v8/compiler.py`, and inspect `src/hawedit/editorial_camera.py` minimum dwell / J-cut / L-cut handle constraints. Add regression test in `tests/test_editorial_camera.py`.

### Bit 7 — `asd_framing_stability`
- **Check:** `.grill.json` (`crop_jitter_px_rms`, `eye_line_y_ratio`) + `.words.json` (`locked_crops`).
- **Pass criteria:** `crop_jitter_px_rms <= 1.0`, `0.20 <= eye_line_y_ratio <= 0.45`, `len(locked_crops) >= 1`.
- **Why it matters:** Raw per-frame face bounding boxes create nauseating 5 Hz jitter; empty `locked_crops` signals a forbidden silent fallback to static center crop; wrong eye line puts faces behind top banners or bottom captions.
- **Root-cause fix:** Inspect `src/hawedit/v8/asd.py` (YuNet + Light-ASD/LR-ASD track clustering, sunglasses robustness, crop locking) and `src/hawedit/v8/compiler.py` vertical crop clamping. Add regression test in `tests/test_v8_asd.py`.

### Bit 8 — `visual_saliency_and_platform`
- **Check:** `.words.json` (`platform_profile`, `protected_boxes_ms`) + `.saliency.json` (if present).
- **Pass criteria:** `platform_profile` in `{"reels", "tiktok", "shorts", "generic"}`; `protected_boxes_ms` is a list of valid 4-int boxes; when `.saliency.json` exists, `backends_used` is non-empty and `protected_regions`, `reaction_spans`, `emphasis_peaks_ms` are valid lists.
- **Why it matters:** Prevents dead `--platform-profile` flags and guarantees zero-VRAM saliency signals (`yunet_landmark_kinematics`, `temporal_graphic_persistence`, optional CPU-ONNX graphic/pose detectors) reach caption/card layout avoidance.
- **Root-cause fix:** Inspect `src/hawedit/visual_saliency.py` and `--platform-profile` persistence in `src/hawedit/v8/compiler.py` (including `remux_v8_clip_subtitles` preserving `platform_profile` and `protected_boxes_ms`!). Add regression test in `tests/test_visual_saliency.py` or `tests/test_v8_compiler.py`.

### Bit 9 — `subtitles_and_rtl_pacing`
- **Check:** `.grill.json` (`subtitle_p95_cps`, `trailing_cuts`) + `.words.json` (`sub_engine`) + `.v8.srt` (or `.v8.ass`).
- **Pass criteria:** `0.0 < subtitle_p95_cps <= 28.0`, `trailing_cuts == []`, valid `sub_engine`, subtitle sidecar non-empty with `>= 1` cue.
- **Why it matters:** Pacing above 28 CPS makes Sorani Kurdish unreadable on phones; trailing cuts leave a frozen/orphan caption straddling a camera cut; zero CPS means subtitles never rendered.
- **Root-cause fix:** Inspect `src/hawedit/v8/tiktok_subs.py` (`pace_viral_captions`), `src/hawedit/v8/hyperframes_subs.py`, and `src/hawedit/caption_layout.py`. Add regression test in `tests/test_v8_tiktok_subs.py`.

### Bit 10 — `watch_before_ship_and_grill`
- **Check:** `.grill.json` (`passed`, `defects`, `mp4_path`, `max_seam_click_db`) cross-checked against final `.v8.mp4` and `.words.json` (`seam_cuts_ms`) + `.director.json` (`DirectorScript.from_json`).
- **Pass criteria:** `grill_passed == True`, `defects == []`, `.grill.json` `mp4_path` exists on disk, never contains `.remux_stage.`, and resolves to the final `.v8.mp4`; `max_seam_click_db` is non-null whenever `seam_cuts_ms` is non-empty; `DirectorScript` validates strictly with `>= 1` `caption_beats`.
- **Why it matters:** Forensic Video Grill and Watch-Before-Ship critique are HawEdit's last automated quality gates; a stale `.grill.json` pointing to a deleted `.remux_stage.*` file or dropping seam checks masks post-remux regressions, and a malformed `.director.json` breaks deterministic replay.
- **Root-cause fix:** Read every entry in `.grill.json`'s `defects` list, verify `remux_v8_clip_subtitles` rewrites `mp4_path` to the final promoted `.v8.mp4` and forwards `seam_cuts_ms` in `src/hawedit/v8/compiler.py`, fix the root defect (never silence the grill!), and add a regression test.

### Bit 11 — `editorial_ir_signed`
- **Check:** `.editorial_plan.json` loaded via `EditorialPlan.from_json`, signature checked against `f"sha256:{plan.plan_digest()}"`, `verify_editorial_plan(plan)` run, cross-checked against `.camera_plan.json`, `.words.json`, `--source-mp4`, and `--confidential`.
- **Pass criteria:**
  - `verify_editorial_plan(plan).passed == True` and `signature` matches `sha256:<plan_digest>`.
  - When `.camera_plan.json` has `decision_log`, `plan.decisions` contains `>= len(decision_log)` `camera_shot_*` decisions.
  - When `plan.revisions` is non-empty, `plan.display_views[0].canonical_text` equals immutable raw ASR tokens AND `plan.display_views[0].display_text` equals the Sorani-normalized revised text after applying all `plan.revisions`.
  - When `words.json` has `"confidential": true` or `--confidential` is passed, every `Source.uri` is strictly `file://<basename>` with zero host drive letters or directory separators.
  - `plan.target_profile["platform"]` matches `.words.json`'s `platform_profile`.
  - `Source.uri` matches `--source-mp4`, every `src_range` lies within `[0, source_duration_s + 0.15]`, and when `.words.json` supplies `retained_intervals_ms` or `clip_in_ms > 500`, `plan.span_uses` conforms to real source timecodes (never collapsing multi-interval edits into an unconformed flat `0.0` span).
- **Why it matters:** Unsigned, un-conformed, un-revised, or path-leaking `.editorial_plan.json` (especially after `remux-subs` or under `--confidential`!) breaks cryptographic provenance, camera shot traceability, Invariant #1, and downstream NLE conform.
- **Root-cause fix:** Inspect `src/hawedit/editorial/compile.py` (`plan_from_v8_artifacts`), `src/hawedit/editorial/plan.py`, `src/hawedit/editorial/verify.py`, and `export_v8_editorial_artifacts` in `src/hawedit/v8/compiler.py`. Add regression test in `tests/test_editorial_ir.py` or `tests/test_vnext_wiring.py`.

### Bit 12 — `otio_roundtrip_verified`
- **Check:** `.v8.otio` loaded via `import_otio_json` and checked against `EditorialPlan` via `verify_otio_roundtrip`.
- **Pass criteria:** `passed == True`, `max_audio_dst_error_samples <= 1.0` (target `0.0`), `max_video_dst_error_frames <= 1.0`, `source_hashes_preserved == True`, `span_count_matched == True`.
- **Why it matters:** Guarantees Premiere Pro / DaVinci Resolve editors opening `.v8.otio` get sample-accurate audio edits and intact SHA-256 source hashes with zero timeline drift.
- **Root-cause fix:** Inspect `src/hawedit/editorial/otio_adapter.py` rational rate conversion and metadata serialization. Add regression test in `tests/test_otio_adapter.py`.

### Bit 13 — `clean_base_and_delivery_pack`
- **Check:** `.v8.clean.mp4` (`ffprobe` 1080x1920 valid A/V), plus delivery pack files (`.v8.cover.png` valid non-blank PNG, `.v8.srt`, `.v8.social.zip` valid non-empty zip, `client-review.html`).
- **Pass criteria:** `.v8.clean.mp4` exists and valid; when client pack is built or `--require-client-pack` is set, `.v8.cover.png`, `.v8.srt`, `.v8.social.zip`, and `client-review.html` all exist and pass integrity checks.
- **Why it matters:** Without `.v8.clean.mp4`, 15-second Kurdish typo fixes via `remux-subs` fail; without the delivery pack, agencies cannot review or publish the reel.
- **Root-cause fix:** Ensure `--keep-clean-base` and `--client-pack` (or `python -m hawedit.v8 episode`) are enabled, and inspect `src/hawedit/v8/delivery_pack.py` (`write_client_delivery_pack`, `write_client_review_html`, `verify_client_pack_complete`).

### Bit 14 — `visual_contact_sheet`
- **Check:** Renders `3x2` labeled contact sheet JPG (`10%, 25%, 45%, 65%, 80%, 92%`, `1080x1352`) plus full-res `1080x1920` grabs at hook (`1.2 s`) and mid-clip (`50%`); verifies non-blank pixel variance (`std > 2.0`) and clean JPEG decode.
- **Pass criteria:** Script exits `0` AND the agent completes the manual pixel inspection below via `read_file`.

---

## Live `remux-subs` Verification Rubric

During every full stress test, run one live 1:1 Sorani word fix against the compiled clip:

1. Pick a real ASR typo in `<clip_id>.words.json` (or if none exist, confirm a valid 1:1 Sorani spelling polish on a real word index `IDX`).
2. Record the pre-remux `len(plan.revisions)` and `plan.signature` from `.editorial_plan.json`.
3. Run:
   ```powershell
   .venv\Scripts\python.exe -m hawedit.v8 remux-subs "<clip_dir>\<clip_id>.v8.mp4" --fix "<IDX>=<CORRECTED_SORANI_WORD>"
   ```
4. Verify ALL five invariants after `remux-subs` completes:
   - Wall-clock runtime is fast (uses `.v8.clean.mp4`, no full re-crop/ASD rerun).
   - `.words.json` word `IDX` equals `<CORRECTED_SORANI_WORD>` while every other word and timestamp is unchanged (Invariant #1).
   - `.editorial_plan.json` was atomically refreshed: `verify_editorial_plan` passes, signature matches `sha256:<plan_digest>`, base `tokens` remain immutable, and `revisions` chained cleanly (`len(revisions)` increased with `base_version` matching prior `new_version`).
   - `.v8.otio` was refreshed and passes `verify_otio_roundtrip` (`max_audio_dst_error_samples == 0.0`).
   - Re-running `hawedit_stress_monitor.py --require-client-pack` passes 14/14!

---

## Visual Pixel Inspection Rubric (Bit 14 Manual Sign-Off)

Automated metrics cannot catch visual craft bugs. Call `read_file` on the `3x2` contact sheet,
both full-res grabs (`*_hook_1p2s.jpg`, `*_mid_50pct.jpg`), and any J-cut/reaction, grounded card,
split-screen banter, or end-card frames. Fail immediately if ANY defect below appears:

| Check | Pass (10/10) | Fail-Stop Defect |
|---|---|---|
| **Kurdish RTL shaping** | Connected Sorani ligatures (`ڕ ڵ ۆ ێ چ ژ پ گ ە ه ھ ک ی`), crisp diacritics, right-to-left word order. | Disconnected Arabic letters, tofu boxes `□`, clipped diacritics, reversed RTL word order, raw `ي`/`ك`. |
| **Hook banner & top margin** | Cleanly inside top safe zone, high contrast, zero overlap with speaker's forehead/hair. | Banner touching head/eyes, clipped off top edge, or colliding with status bar. |
| **Active-word karaoke pill** | High contrast, centered in safe lower-middle band, zero overlap with face/chin or bottom platform UI. | Pill covering speaker mouth/chin, overlapping right-rail Reels/TikTok buttons, or buried in bottom caption zone. |
| **Burned-in source text clearance** | Subtitles & cards shift cleanly away from ZARPODCAST `"لەم پۆدکاستەدا:"` teaser bars or lower-thirds. | Subtitle text stamped directly on top of burned-in source captions/logos. |
| **Grounded cards & end-card** | Clean typography, legible contrast, zero overlap with active subtitle pill or eyes. | Card colliding with subtitles/face, empty placeholder card, or cropped edge text. |
| **Subject framing & reactions** | Active speaker centered with eyes in upper third (`0.20–0.45`), crisp 50/50 split on banter, natural J-cut reactions. | Cropped-off speaker ear/chin, wrong silent person framed while other speaks, black/corrupt frame. |

---

## Root-Cause Fix & Re-Run Gate Checklist

Whenever ANY automated bit (1–14) or visual check fails:

1. **Halt** — Do not present the failed video as complete or weaken thresholds.
2. **Isolate** — Trace the failing bit to its exact root cause in `src/hawedit/**` using this rubric.
3. **Fix + Regression Test** — Implement the smallest clean root-cause fix and add a real behavioral test in `tests/` that fails before the fix and passes after.
4. **Sync VEX & Static/Unit Gates** — If any file under `src/hawedit/**` changed:
   - Run `ruff format src tests scripts` and re-pin `source_sha256` in `security/wsl-asr-vex.json`, `REVIEWED_VEX_SOURCE` in `tests/test_vex.py`, and `DECISIONS.md` if required.
   - Run `ruff check src tests scripts`, `ruff format --check src tests scripts`, `mypy src tests scripts`, affected `pytest` suites + `tests/test_vex.py`.
   - With `HAWEDIT_MEDIA_ROOT` unset, verify `bash scripts/verify.sh` passes before claiming completion.
5. **Clean-Slate Re-Run** — Re-run the FULL ZARPODCAST pipeline into a fresh output folder, re-run `remux-subs`, re-run `hawedit_stress_monitor.py --require-client-pack`, and re-inspect the new contact sheet + closeup frames via `read_file` until **14/14 + visual 10/10** holds.
