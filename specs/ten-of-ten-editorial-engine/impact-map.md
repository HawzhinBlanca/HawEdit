# Impact Map — HawEdit 10/10 Editorial Engine & Cactus Mirage

## Modified & Added Modules

| Module | Symbol(s) Changed / Added | Direct Callers & Affected Tests |
|---|---|---|
| `src/hawedit/v8/cactus_mirage.py` *(NEW)* | `CactusMirageError`, `MirageObjectBox`, `MirageFrameAnalysis`, `MirageBRollVerdict`, `preflight_cactus_mirage`, `audit_broll_frame_with_mirage`, `analyze_video_keyframes_with_mirage`, `tag_local_broll_asset_with_mirage` | `v8/broll.py`, `v8/visual_aware.py`, `v8/compiler.py`, `v8/doctor.py`, `tests/test_cactus_mirage.py` |
| `src/hawedit/v8/story_editor.py` | `_split_span_on_pcm_silences`, `_splice_breaks_clause`, `_snap_keep_spans_to_clause_bounds`, `compile_story_to_assembly_spans` | `v8/episode.py`, `tests/test_v10_semantic_multicut_visual.py`, `tests/test_v22_master_videomaker.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/v8/schema.py` | `CAMERA_MAX_SCALE`, `CAMERA_MAX_MOVING_FRACTION`, `CAMERA_MOVE_STEP_MS`, `WordRepair` (optional `end_word_index`, `op`) | `v8/compiler.py`, `v8/director.py`, `v8/editorial_polish.py`, `tests/test_v8_schema_compiler.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/v8/editorial_polish.py` | `detect_kurdish_asr_suspects`, `_is_safe_word_repair`, `polish_clip_editorial_ckb` (adds optional `visual_context`, multi-token repairs, up to 3 cards / 4 cues) | `v8/compiler.py`, `tests/test_v15_better_than_one.py`, `tests/test_v20_sorani_polish.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/v8/director.py` | `DIRECTOR_SYSTEM_PROMPT`, `CRITIQUE_SYSTEM_PROMPT`, `_plan_restrained_camera_moves`, `critique_clip` | `v8/compiler.py`, `tests/test_v8_schema_compiler.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/v8/visual_aware.py` | `VlmBackend`, `resolve_vlm_backend`, `run_local_video_awareness` (supports `cactus-mirage` CPU tier) | `v8/compiler.py`, `v8/episode.py`, `v8/doctor.py`, `tests/test_v20_ops_vram.py` |
| `src/hawedit/visual_saliency.py` | `analyze_visual_saliency` (optional `extra_protected_regions` for Mirage object masks) | `v8/compiler.py`, `tests/test_cactus_mirage.py` |
| `src/hawedit/credentials.py` | `PIXABAY_API_KEY`, `credential_status` | `v8/broll.py`, `v8/doctor.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/v8/broll.py` | `search_pixabay_broll`, `search_local_broll` (Mirage tag matching), `resolve_visual_cues_to_broll` (Mirage CPU gate + Pixabay + `max_ai_images=3`) | `v8/compiler.py`, `tests/test_v10_semantic_multicut_visual.py`, `tests/test_v22_master_videomaker.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/render.py` | `BRollItem.ken_burns_style` (`zoom_in`, `zoom_out`, `pan_lr`, `pan_rl`) + smooth cutaway alpha fade | `v8/compiler.py`, `tests/test_ten_of_ten_editorial.py` |
| `src/hawedit/v8/compiler.py` | `V8CompileConfig`, `apply_word_repairs_with_index_map`, `remap_caption_beats_after_repairs`, `VideoGrillReport` 10/10 metrics, J/L-cut choreography | `v8/episode.py`, `v8/__main__.py`, `tests/test_v8_schema_compiler.py`, `tests/test_v18_pure_cinema_craft.py` |
| `src/hawedit/v8/episode.py` | `V8EpisodeConfig` (`silence_threshold_ms=650`, `min_duration_ms=38_000`, `max_duration_ms=65_000`, `vlm_backend`, `enable_mirage_qa`, `max_broll_items`) | `v8/__main__.py`, `web.py`, `tests/test_v18_pure_cinema_craft.py`, `tests/test_v9_studio_web.py` |
| `src/hawedit/v8/__main__.py`, `src/hawedit/web.py`, `src/hawedit/studio_ui.py`, `src/hawedit/v8/doctor.py` | 10/10 `--pro` & Studio V8 defaults, new validated controls, Mirage/VLM/Pixabay doctor probes | `tests/test_v9_studio_web.py`, `tests/test_ten_of_ten_editorial.py`, `tests/test_no_telemetry_transmission.py` |
