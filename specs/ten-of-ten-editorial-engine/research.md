# Research — HawEdit 10/10 Editorial Engine & Cactus Mirage Integration

**Base commit:** `0fc69c1` (`antigravity/overnight-perfection`, CI Run #312 green: `7,720/7,720` tests).
**Source evidence:** Forensic audit of the 4 Beta 1.0 showcase renders (`D:\HawEdit-media\reels\2026-12-06-beta1-best-showcase\`) + primary-source inspection of `cactus-compute/cactus` v4.3.0 (`Apache-2.0`).

## Verified Root Causes (5/10 Showcase Audit)

1. **Cut sentences & micro-fragments (`14–27` spans/reel):**
   - `V8CompileConfig.silence_threshold_ms=420` (`src/hawedit/v8/compiler.py:330`), `V8EpisodeConfig.silence_threshold_ms=420` (`src/hawedit/v8/episode.py:202`), and `_split_span_on_pcm_silences(max_silence_ms=380, min_fragment_ms=500)` (`src/hawedit/v8/story_editor.py:5490-5496`) slice natural mid-clause breathing pauses (`400–620 ms`) into `0.59s–1.09s` micro-fragments.
   - `compile_story_to_assembly_spans` only coalesces `< 450 ms` spans (`story_editor.py:6120`) and permits `max_total_spans = max(8, round(kept_s / 5.0))` (`story_editor.py:6151`).
   - `_splice_breaks_clause` (`story_editor.py:4652`) misses multi-word prepositions (`بە ناوی <X>`), intensifier predicates (`کە زۆر <ADJ>`), and directional verb complements (`ئەچێتەوە <DEST>`).
   - `_snap_keep_spans_to_clause_bounds` (`story_editor.py:4936`) only walks back when the word gap is `<= 420 ms` and misses loanword light-verb predicates (`لیمیت دەکا`) and demonstrative heads (`ئەو` before `گەشتانەی کە...`).
2. **Kurdish text errors:**
   - `enable_audio_proofread=False` by default (`compiler.py:353`, `episode.py:210`).
   - Strict 1:1 single-word repair lock (`editorial_polish.py:513-530`, `director.py:192`) cannot merge split loanwords (`'کاڵکوڵەی'+'شنی' -> 'کاڵکوڵەیشنی'`), split glued Sorani words (`'دابەشیەکەین' -> 'دابەشی ئەکەین'`), or delete stutters (`'ماددە ماددە' -> 'ماددە'`).
3. **Content awareness bypassed (`sv6d_lines=0`, `gestures=0` on all 4 showcase reels):**
   - `VideoChat3-4B` + `TimeLens2-4B` are already provisioned on `HawaPC01` (`D:\HawEdit-media\models`, `cuda:1` `23,594 MiB` free), but `web.py:608` defaulted `enable_local_vlm=False`, and VLM output was not forwarded into `editorial_polish.py`.
   - No zero-VRAM CPU vision layer existed for B-roll watermark/clutter QA, object-mask safe zones, local B-roll visual tagging, or CPU-only laptop VLM operation.
4. **0 B-rolls across 370+ seconds:**
   - `compiler.py:354-361` defaults `enable_broll=False`, `allow_web_stock=False`, `max_broll_items=1`, `show_cards=False`; `v8/__main__.py:1233` disabled B-roll in `--pro` when `--allow-web-stock`/`--broll-dir` were absent.
   - `gemini-nano-banana-2.1` and `gemini-embedding-2` are live on the user's Gemini API key; `PIXABAY_API_KEY` and `search_pixabay_broll` were unimplemented.
5. **Static video (94%+ dead-still, `0` J/L-cuts):**
   - `schema.py:58-61` capped `CAMERA_MAX_SCALE=1.16`, `CAMERA_MAX_MOVING_FRACTION=0.25`, `CAMERA_MOVE_STEP_MS=15_000`; `director.py:2083-2285` capped `<= 3` moves at `1.06–1.08x`; `camera_planner` defaulted to `"locked"` instead of `"semi-markov"`.

## Cactus Compute (`cactus-compute==4.3.0`) Audit

- **Licence:** Apache-2.0 including prebuilt `libcactus` binaries (`win_amd64`, `linux-x86_64`, `macos-arm64`) — passes `DECISIONS.md` D-002.
- **Adopted:**
  - **Mirage** (`mirage.cact`, `21,611,043` bytes, `51.3M` params, SHA-256 `4249a0f7515272ff76b9414bec17d7e7daf84b15b66c7fb4f17fce1e66f9f237`, rev `76c1e9e53381aca8fc3843c636216c96ff220122`): single-pass CPU vision (`objects`, `bbox`, `mask`, `events`, `relations`, Latin OCR, constrained `extract()` forms).
  - **Hybrid confidence-gating pattern** (implemented natively in pure Python with zero extra weights).
- **Explicitly skipped:** `Whistle` (7 European languages only — no `ckb`), `Needle 3` (English tool-caller), `cactus-mlx` (Apple Silicon macOS 26+ only).
- **Security & telemetry fence:** `cactus/_telemetry.py` phones home to Supabase unless `CACTUS_TELEMETRY=0` / `DO_NOT_TRACK=1` is set before import; wrapper MUST enforce kill-switch + runtime assertion + offline pinned SHA-256 verification.
