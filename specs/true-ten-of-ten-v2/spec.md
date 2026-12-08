# Spec: True 10/10 Lean Content-Aware Engine (D-425)

## Acceptance Criteria (EARS)

1. **Zero-Seam Room-Tone Audio Splice**
   - WHEN compiling a multi-span clip with `seamless_audio_splice=True`, THE system SHALL synthesize a sample-accurate 48 kHz dialogue WAV via `audio_craft.extract_local_room_tone` and equal-power `blend_audio_splice` with symmetric `±12 ms` handles, exact zero sample drift relative to video spans, and no mid-seam fade-to-zero silence dip.
   - Test: `test_seamless_dialogue_wav_exact_sample_length_and_no_silence_suckout`

2. **Provenance-Verified CC0 Mood Stems & B-Roll-Synced SFX**
   - WHEN `--music-stem-dir` supplies a `<mood>.wav` stem, THE system SHALL validate sibling `.provenance.json` (regular file, 64-hex SHA-256, commercial/CC0 license) via `assert_asset_provenance` and fail stop on missing/invalid provenance; WHEN B-roll timestamps are present, THE sound designer SHALL align subtle organic whooshes to B-roll entries rather than raw dialogue seams.
   - Tests: `test_resolve_mood_music_stem_enforces_provenance_and_cc0_fail_stop`, `test_broll_synced_whoosh_events_placed_on_broll_not_dialogue_seams`

3. **Zero-VRAM Cached Mirage Episode Strip & Pulse Map**
   - WHEN compiling an episode with Mirage enabled, THE system SHALL sample a coarse `<= 480 px` strip (1 frame / 15 s) with `objects+events` only, cache atomically by source SHA-256 + model revision, enforce `CACTUS_TELEMETRY=0`, and inject `[PEAK]`, `[LAUGH]`, and `[SCENE: ...]` annotations into Gemini's indexed transcript and nomination checkpoint hash.
   - Tests: `test_mirage_episode_strip_resizes_caches_atomically_and_enforces_zero_telemetry`, `test_pulse_annotations_injected_into_gemini_transcript_and_checkpoint_hash`

4. **Clause-Bounded Hard Duration Ceiling (40–60s)**
   - WHEN a nominated or post-verification story recipe exceeds `max_duration_ms`, THE system SHALL trim tail beats/spans backwards to the nearest clean Kurdish clause end (`_is_clean_clause_end`) without breaking ezafe chains or dropping below `min_duration_ms`.
   - Test: `test_trim_recipe_to_max_duration_trims_on_clean_clause_boundary_without_ezafe_break`

5. **Studio Palette-Matched AI B-Roll & Concurrent Resolution**
   - WHEN resolving multiple visual cues, THE B-roll engine SHALL derive a deterministic `studio_mood` directive from source keyframes (folded into the AI prompt and cache key) and resolve cues concurrently in a bounded worker pool with locked provenance/quota updates and deterministic ordering.
   - Tests: `test_extract_studio_visual_mood_changes_broll_prompt_and_cache_key`, `test_broll_parallel_resolution_locks_mirage_tags_and_preserves_order`

6. **Kinetic Cards Parity (Stat Counter, 2-Col VS Split, Timeline Bar)**
   - WHEN `VisualInterrupt.text_ckb` encodes `TIMELINE:`, `VS:`, or `stat` wire payloads, THE parser (`_card_wire.py`) and BOTH `HyperFrames` and `Skia` engines SHALL render animated Stat Counters, side-by-side 2-column VS Split cards with a center `VS` pill, and horizontal Timeline progression bars with `600 ms` stepped animation keys.
   - Test: `test_timeline_wire_parser_and_hyperframes_skia_ass_parity`

7. **Sorani Numbers, Currency, Split Compounds & Fast Coherence Pass**
   - WHEN repairing Sorani words, THE editorial polish stack SHALL merge spoken compound numbers (`2 سەو پەنجا -> 250`) and split loanword orphans (`سەپتای تڵ -> سەبتایتڵ`), normalize currency collocates (`یۆرۆ`, `سەنت`, `دینار`), and optionally run a slim `gemini-4-hydrogen` (`thinkingBudget=0`) coherence pass composing index maps cleanly while skipping when `confidential=True`.
   - Tests: `test_spoken_numbers_currency_and_split_loanword_repairs_preserve_ctc_timing`, `test_coherence_pass_composes_index_maps_and_skips_in_confidential_mode`

8. **Decoupled Parallel Speedup & Studio Draft-to-Master UX**
   - WHEN running `director_backend="gemini"` without an injected `director`, THE compiler SHALL execute `editorial_polish` + B-roll resolution concurrently with `direct_clip`, overlap `render_subtitles` with clean-base encode, and run grill video+audio passes in parallel (keeping `local-omni`/`offline` strictly sequential).
   - WHEN rendering in Studio, THE server SHALL default `keep_clean_base=True`, support `render_tier="draft"` (`480x854`) and `"master"` (`1080x1920` / `2160x3840`), allow card toggling and local/cached B-roll swapping in `POST .../revise`, and support zero-LLM 4K master re-render via `POST .../export-master` under `_local_write`, strict CSP, and `confidential` zero-egress rules.
   - Tests: `test_gemini_parallel_polish_broll_and_director_matches_sequential_outputs_and_stays_serial_for_local_omni`, `test_render_clip_honors_draft_480x854_and_master_2160x3840_dimensions`, `test_studio_keep_clean_base_default_card_toggle_broll_swap_and_export_master_security`
