# Plan: True 10/10 Lean Content-Aware Engine (D-425)

Approved-by: User (2026-12-07 via `hawedit_true_ten_plan.md`)

## Ordered Tasks

1. **Component 1 — Audio-First Zero-Seam & Sound Design:** `audio_craft.py` (`assemble_seamless_dialogue_wav`), `assembly.py` (`video_only`), `render.py` (`seamless_audio_wav`, `cinema_broll_events_ms`), `sound_design.py` (`resolve_mood_music_stem`, B-roll-synced whooshes), `v8/compiler.py`, `v8/episode.py`, `v8/__main__.py` (`--pro` defaults `cut_picker_mode="guarded"`, `--music-stem-dir`).
2. **Component 2 — Episode Pulse Map & 40–58s Pacing:** `v8/cactus_mirage.py` (`scan_episode_strip_with_mirage`), `v8/story_editor.py` (`pulse_annotations`, `trim_recipe_to_max_duration`), `v8/episode.py` (pulse map fusion + post-cold-open ceiling trim).
3. **Component 3 — Hybrid 3-Layer Visual Grammar:** `v8/broll.py` (`extract_studio_visual_mood`, `studio_mood`, locked 3-worker pool), `v8/_card_wire.py` (`timeline`), `v8/editorial_polish.py` (`timeline` card), `v8/hyperframes_subs.py` (`.mode-timeline`), `v8/tiktok_subs.py` (animated Stat Counter, 2-col VS Split, Timeline Bar, `600 ms` stepped key).
4. **Component 4 — Sorani Precision:** `caption_polish.py` (currency collocates), `v8/editorial_polish.py` (`repair_kurdish_spoken_numbers_and_compounds`, `_SPLIT_SUFFIX_FRAGMENTS`, `_is_safe_multi_token_repair`, `audit_sorani_coherence_ckb`), `v8/compiler.py` (chained index maps + `confidential` guard).
5. **Component 5 — Parallel Speedup & Studio Draft-to-Master UX:** `v8/compiler.py` (parallel Gemini branch, overlapped subtitle/clean-base, parallel grill, `render_tier`, `export_v8_clip_master`), `v8/episode.py` (hoisted probes + parallel Gemini pruning/verification), `render.py` (`target_width`/`target_height`), `web.py` (`keep_clean_base=True`, `render_tier`, card toggle + B-roll swap in `revise`, `POST .../export-master`), `studio_ui.py` (Beta Editor controls).
6. **Tests, Audit, VEX Re-Pin, Full Gate & Live 4K Verification:** `tests/test_true_ten_v2.py`, adversarial review, `security/wsl-asr-vex.json` + `tests/test_vex.py` re-pin, `bash scripts/verify.sh`, live 4K showcase re-renders on AI / Cosmos / Cooking, and Ubuntu Linux GitHub Actions CI green.
