# Implementation Plan — HawEdit 10/10 Editorial Engine & Cactus Mirage

**Approved-by:** User (approved artifact `hawedit_ten_of_ten_plan.md` on 2026-12-07).

## Ordered Task Ledger

1. `T1` — Governance specs, ADR `D-424` in `DECISIONS.md`, and optional `cactus` extra + mypy override in `pyproject.toml`.
2. `T2` — `src/hawedit/v8/cactus_mirage.py` + `tests/test_cactus_mirage.py`: telemetry kill-switch, SHA-256 verification, B-roll watermark/subject gate, object/mask obstacle extractor, local B-roll visual tagger, CPU VLM timeline builder.
3. `T3` — Clause-safe cutting & tight `38–65s` pacing in `story_editor.py`, `compiler.py`, `episode.py` + clause regression tests.
4. `T4` — Backward-compatible multi-token `WordRepair` (`replace`/`merge`/`split`/`delete`) in `schema.py`, `compiler.py`, `editorial_polish.py`, `director.py` + confidence-gated `detect_kurdish_asr_suspects` + auto audio proofread on audio-capable directors.
5. `T5` — `vlm_backend` (`auto`/`cuda-4b`/`cactus-mirage`/`off`) in `visual_aware.py`, Mirage obstacle wiring in `visual_saliency.py`, Pixabay stock video (`credentials.py` + `broll.py`), Mirage-indexed `search_local_broll`, hybrid Mirage+Gemini B-roll gate (`max_broll_items=4`), dynamic `1.00x–1.18x` motion + varied Ken Burns (`render.py`) + J/L-cut choreography.
6. `T6` — Studio UI (`web.py`, `studio_ui.py`), CLI `--pro` (`v8/__main__.py`), `doctor.py` probes, `VideoGrillReport` 10/10 metrics, and superseded D-382/D-401 test updates cited to `D-424`.
7. `T7` — Full `bash scripts/verify.sh` gate + stage `cactus-compute==4.3.0` + pinned `mirage.cact` (`SHA-256` verified) on `HawaPC01`.
8. `T8` — Re-render live 4K showcase reels (AI, Cosmos, Cooking) + forensic/visual 10/10 audit & walkthrough.
