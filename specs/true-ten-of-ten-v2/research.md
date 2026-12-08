# Research: True 10/10 Lean Content-Aware Engine (D-425)

**Date:** 2026-12-07
**Base commit:** `103dd7d` (`antigravity/overnight-perfection`)
**Target repo:** `C:\Users\Wareen\source\HawEdit-antigravity`

## Grounded Findings

1. **Audio Seams & Sound Design (`audio_craft.py`, `assembly.py`, `render.py`, `sound_design.py`, `compiler.py`):**
   - `measure_audio_seam_clicks_db` (`v8/compiler.py:3469-3538`) logs raw `max(20*log10(seam_peak / outer_median))` before gating defects on `impulse_ratio >= 6.0` and `_SEAM_CLICK_MIN_JUMP` (`5898.06`).
   - `assembled_splice_filter` (`assembly.py:389-489`) uses sequential fade-to-zero (`afade=t=out` + `afade=t=in`, `32 ms` each = `64 ms` dead-air dip at every cut) + `concat=n=N:v=1:a=1` (zero `acrossfade` in repo, avoiding A/V drift across 30+ spans).
   - `audio_craft.py` already implements and tests `extract_local_room_tone` (`:916`) and `blend_audio_splice` (`:1040`) with symmetric `±half_h` handles that preserve **exact sample-accurate 0.000 ms A/V drift** when passed `left_cut_ms` / `right_cut_ms`.
   - `sound_design.write_cinema_sfx_wav` (`:181-414`) already loads external provenance-checked WAV stems (`assert_asset_provenance`, `render.py:1699-1802`), while jump-cut whooshes currently fire directly on dialogue seam timestamps.

2. **Content-Aware Nomination & Duration Ceiling (`episode.py`, `story_editor.py`, `cactus_mirage.py`, `audio_signals.py`):**
   - `local-omni` already runs `compute_block_visual_motion`, `analyze_sentence_audio`, and `detect_laughter_and_reaction_spans`, whereas `gemini` (`plan_episode_multicut_stories:1186`) only sees per-line `_line_rms` (`[ENERGY:HIGH]`) and `[PAUSE]` — zero burst/laughter/scene awareness.
   - `_parse_and_validate_recipes` (`story_editor.py:1027`) accepts up to `1.35 * max_duration_ms` (`87.75 s`) untrimmed, and `episode.py:1660` enforces only `< min_compacted_ms` with no post-verification/cold-open upper cap — explaining why Cooking rendered `77.41 s`.
   - `cactus_mirage.py` (`_get_mirage_runner:552`) enforces `CACTUS_TELEMETRY=0`, `HF_HUB_OFFLINE=1`, SHA-256 weight verification, and 0 MB GPU VRAM. Downscaling keyframes to `<= 480 px` (`INTER_AREA`) + `sections=["objects", "events"]` + SHA-256 atomic disk cache makes a 1-frame/15s episode strip fast and reusable.

3. **Visual Grammar & Kinetic Cards (`broll.py`, `style_cloner.py`, `_card_wire.py`, `editorial_polish.py`, `hyperframes_subs.py`, `tiktok_subs.py`):**
   - `generate_bespoke_broll_image` (`broll.py:1579-1584`) uses a hardcoded dark-studio prompt; reusing HSV palette extraction from `style_cloner._extract_palette_offline_cv` (`:109`) yields a deterministic `studio_mood` directive (included in `_cache_key:985`).
   - `resolve_visual_cues_to_broll` (`broll.py:1633`) runs cues serially; pre-computing spacing sequentially and locking `ai_generated`, `mirage_stats`, and `.provenance.json` updates makes a bounded 3-worker pool thread-safe.
   - `hyperframes_subs.py` already renders Animated Stat Counter (`:1579-1587`) and 3-col VS Split Card (`:1074-1107`), missing only `timeline`. `tiktok_subs.py` (`Skia`) renders static stats, stacked 2-line VS, and caches `"hold"` after `140 ms` (`_frame_state_key:2676`), which needs a `600 ms` stepped window for animated card kinds.

4. **Sorani Precision (`caption_polish.py`, `editorial_polish.py`, `compiler.py`):**
   - `repair_kurdish_spoken_years` (`editorial_polish.py:620`) handles only 4-digit years; `_is_safe_multi_token_repair` (`:677`) blocks general integer merges; `_SPLIT_SUFFIX_FRAGMENTS` (`:527`) lacks `تڵ`, `مۆڵ`, `شن`, `لاوەیە`; `_SORANI_ONE_COLLOCATES` (`caption_polish.py:192`) lacks currency words (`یۆرۆ`, `سەنت`, `دینار`).
   - A fast post-repair `gemini-4-hydrogen` (`thinkingBudget=0`) coherence pass over ~120 words catches residual split/number artifacts while preserving CTC timing via composed index maps.

5. **Speedup & Studio Draft-to-Master UX (`compiler.py`, `episode.py`, `render.py`, `web.py`, `studio_ui.py`):**
   - `active_dir.direct_clip` (`compiler.py:6035`) consumes zero outputs from `polish_clip_editorial_ckb` or `resolve_visual_cues_to_broll`, allowing decoupled parallel execution for `gemini` only (keeping `local-omni`, `offline`, and replay sequential).
   - `render_subtitles` and clean-base `render_clip`, plus video MAD and audio PCM passes in `grill_rendered_v8_video` (`:3672`, `:3719`), are independent and safely parallelizable.
   - `_build_v8_episode_config` (`web.py:656`) omits `keep_clean_base=True`; `render_clip` (`render.py:2241`) hardcodes `1080x1920`; `.words.json` (`compiler.py:7159`) does not yet persist `b_roll` or `assembly_spans` needed for zero-LLM 4K master re-render.
