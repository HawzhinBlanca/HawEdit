# HawEdit Architecture Map & Exact Commands

Use this reference to locate owning modules quickly without blindly grepping the whole repo.

## 1. Six Subsystems & Module Ownership

### A. Core Repurposing Pipeline (`BLUEPRINT.md` Stages 0–6)
- **Orchestrator & CLI**: `src/hawedit/pipeline.py` (Stages 0–6, `--assemble`, `--profile production`, `--screener`, governance guards, multi-span remapping).
- **Stage 0 (Ingest & Audio Signals)**: `ingest.py`, `ingest_cache.py`, `video_input.py`, `video_reader.py`, `audio_signals.py`, `keyframes.py`.
- **Stage 1 (ASR, Alignment & Sorani Text)**: `asr.py`, `asr_worker.py`, `asr_checkpoint.py`, `asr_resume.py`, `asr_completion.py`, `forced_alignment.py`, `alignment.py`, `normalize.py`, `sentences.py`, `transcripts.py`, `diarization.py`, `pyannote_adapter.py`, `omni_assets.py`.
- **Stage 2–3 (Visual Index & Dual-Path Discovery)**: `visual_index.py`, `visual_pipeline.py`, `qwen_visual.py`, `qwen_completion.py`, `path_a.py`, `path_b.py`, `discovery.py`, `topic_segmenter.py`, `screener.py`, `timelens.py`, `video_grounding.py`.
- **Stage 4–5 (Editorial Judge, Boundaries, Assembly & Proposals)**: `gemini.py`, `judge.py`, `editorial_bench.py`, `promotion.py`, `boundary.py`, `silence.py`, `condenser.py`, `assembly.py`, `story.py`, `proposals.py`, `candidate_review.py`, `candidate_publication.py`, `decision_packets.py`, `escalation.py`.
- **Stage 6 (Reframe, Captions, Render, Critic & Delivery)**: `reframe.py`, `shot_plan.py`, `shot_composition.py`, `caption_layout.py`, `captions.py`, `caption_polish.py`, `brand.py`, `sound_design.py`, `render.py`, `render_critic.py`, `render_identity.py`, `visual_repair.py`, `visual_scorecard.py`, `timeline.py`, `timing_continuity.py`, `resolve.py`, `delivery.py`, `artifact_bundle.py`, `cover.py`, `contact_sheet.py`.

### B. V8 Content-Aware Director & Multi-Cut Engine (`src/hawedit/v8/`)
- **Episode & Story Planning**: `v8/episode.py`, `v8/story_editor.py` (multi-cut semantic assembly, clustered WAV audio windows, retention features), `v8/director.py` (offline + Gemini + local-omni director), `v8/editorial_polish.py`, `v8/ckb_lexicon.py`, `v8/schema.py`.
- **Visual Awareness, ASD & B-Roll**: `v8/visual_aware.py` (local 4B VLM, GPU VRAM floor >= 9000 MiB, GPU lock serialization), `v8/asd.py` (active-speaker crops & assembled CFR shot cuts), `v8/broll.py` (Pexels/Gemini/local staged + locked cache).
- **Subtitles, Localization & Dubbing**: `v8/tiktok_subs.py` (Skia/HarfBuzz & libass), `v8/hyperframes_subs.py` (Playwright/HyperFrames serialized under `hawedit-hyperframes.lock`), `v8/styles.py`, `v8/localization.py`, `v8/dubbing.py` (Chatterbox GPU-lock serialized), `v8/voice_worker.py`.
- **Compiler, Delivery, Calibration & Ingestion**: `v8/compiler.py`, `v8/delivery_pack.py` (OTIO, `post.txt`, review HTML), `v8/retention_loop.py`, `v8/blind_review.py`, `v8/team_review.py`, `v8/doctor.py`, `v8/youtube.py`, `v8/instagram.py`, `v8/omni_http_asr.py`.
- **Shared V8 Internals**: `v8/_card_wire.py` (`LIST:`, `VS:`, `|`, `;;` single parser/formatter), `v8/_llm_http.py` (canonical redirect-free HTTP transport).

### C. Studio Web, DBOS Runtime & Private Storage
- **Web Server & UI**: `web.py` (REST API, strict payload parsing, TOCTOU live/history reconciliation), `studio_ui.py` (`DASHBOARD_HTML`), `setup_panel.py`, `studio_youtube.py`.
- **Durable Execution & Admission**: `studio_runtime.py` (`OwnedStudioRuntime`, DBOS 2.29 lifecycle), `studio_admission.py`, `studio_execution.py`, `studio_queue.py`, `studio_host.py`, `durable.py`, `durable_workflow.py`, `workflow_control.py`, `workflow_recovery.py`.
- **Tamper-Evident Private Storage & Billing**: `studio_private.py` (`PrivateDirectory`, `PrivateSqlitePath`), `studio_uploads.py`, `studio_submissions.py`, `studio_attempts.py` (`AttemptStore`), `studio_artifacts.py`, `studio_history.py`, `studio_billing.py` (`GuardedGeminiTransport`), `studio_authorization.py`.

### D. Security, WSL-ASR VEX, Acceptance & Release
- **Acceptance & Approval Trust Envelopes**: `_acceptance_common.py` (shared strict JSON, bound directory publish, OpenSSH `ssh-keygen -Y verify`), `editorial_acceptance.py`, `vertex_acceptance.py`, `diarization_acceptance.py`, `corpus_acceptance.py`, `release_approval.py`, `release.py`.
- **WSL Isolation & VEX Gate**: `wsl_setup.py` (`package_digest(Path("src/hawedit"))`), `wsl_asr_locks.py`, `wsl_audit_locks.py`, `wsl_scanner_storage.py`, `wsl_vex_gate.py`, `vex.py`, `security/wsl-asr-vex.json`, `tests/test_vex.py`.
- **CI Workflows**: `.github/workflows/gate.yml`, `.github/workflows/release.yml` (per-attempt artifact suffixes `-${{ github.run_attempt }}`).

### E. Shared Cross-Platform Primitives (Always Reuse These First)
- `atomic_fs.py`: `exclusive_file_lock` (Windows `msvcrt` + POSIX `LOCK_NB` retry), `write_bytes_atomic`, `write_text_atomic`, `replace_atomic`, `rename_directory_noreplace`, `read_bound_file`, `stream_bound_file`, `sha256_bound_file`, `cached_file_sha256`, `canonical_json_bytes`, `reject_duplicate_json_keys`, `strict_json_object`.
- `windows_security.py`: `create_private_directory`, `assert_private_windows_path` (supports elevated Administrator `TokenOwner`).
- `native_process.py`, `native_io.py`, `bounded_audit_io.py`: Win32 job objects and overlapped pipes.
- `http_transport.py`: `open_without_redirects`, `call_with_transient_retry`.
- `events.py`: `RunEventLog`, `_heal_incomplete_jsonl_tail()`.
- `registry.py`: Frozen §7 model registry and exclusion table (`NonCommercial` rejections).

### F. Reserved / Unwired Linux Stack (Do Not Delete Unless Owner Requests)
- `linux_bootstrap.py`, `linux_control.py`, `linux_rooted_launch.py`, `linux_rooted_worker.py`, `linux_scope.py`, `linux_snapshot.py`, `linux_thread_name.py`, `linux_thread_registry.py`, `linux_worker_resources.py` — intentionally retained with full test coverage (`test_linux_*`, `test_rooted_*`).

---

## 2. Exact Operating & Gate Commands

Windows PowerShell 5.1 (`;` instead of `&&`; `.venv\Scripts\...`):
- Lint: `.venv\Scripts\ruff.exe check src tests scripts`
- Format check: `.venv\Scripts\ruff.exe format --check src tests scripts`
- Strict types: `.venv\Scripts\mypy.exe src tests scripts`
- Targeted pytest: `.venv\Scripts\pytest.exe -q tests/test_<area>.py`
- VEX check: `.venv\Scripts\pytest.exe -q tests/test_vex.py`
- Reproducible wheel build (run on clean commit): `.venv\Scripts\pytest.exe -q tests/test_build.py`
- Test count floor check: `.venv\Scripts\pytest.exe --collect-only | Select-String 'collected'` (must stay strictly >= `scripts/test-count.floor`)
- Full gate (clean non-proxied runner / CI): `bash scripts/verify.sh` (`--fast` for lint + mypy only)
- Compute VEX digest:
  ```powershell
  .venv\Scripts\python.exe -c "from pathlib import Path; from hawedit.wsl_setup import package_digest; print(package_digest(Path('src/hawedit')))"
  ```

## 3. Living Docs, Floors & Release Coupling
- `BLUEPRINT.md`: frozen § specs. Divergences require an ADR in `DECISIONS.md`.
- `DECISIONS.md`: append `## D-NNN` for architectural changes, new runtime deps (with license audit), or remediation waves. Always grep, never read whole.
- `BLOCKED.md`: cite numbered blockers rather than inventing silent workarounds.
- `evidence/*.md`: measured `HAWAPC01` (NVIDIA GeForce RTX 3090 Ti, 23.99 GiB) baselines — run `hawedit_audit_scan.py --include-evidence` or read directly instead of guessing:
  - `evidence/m5-2-embedder.md`: `Qwen3-VL-Embedding-2B` peak VRAM `7.94 GiB`.
  - `evidence/m5-2-reranker.md`: `Qwen3-VL-Embedding-2B + Reranker-2B` resident peak VRAM `8.17 GiB`.
  - `evidence/m6-3-grounding.md`: `TimeLens2-4B` peak VRAM `8.53 GiB`.
  - `evidence/largest-window-a-3090ti-can-read.md`: `VideoChat3-4B` weights `8.68 GiB`, peak `21.57 GiB` @ 8 frames (`4000 ms`, `640x360`, OK), OOM at `>= 9` frames (`196.44 GiB` requested @ 48f).
- `scripts/test-count.floor` & `scripts/coverage.floor`: ratcheted automatically by `bash scripts/verify.sh` (`TARGET_COVERAGE_MODULES` in `src/hawedit/gate.py`). Always `unset HAWEDIT_MEDIA_ROOT` before running `verify.sh` so real-media tests do not inflate `test-count.floor` and break CI.
- Release & dependency locks: `pyproject.toml` `[project.scripts]` stays synced with `.github/workflows/release.yml` smoke checks; host dependency lock changes use `scripts/lock_host_dependencies.py`; WSL ASR changes require refreshing the self-hosted GPU runner snapshot (`scripts/setup-wsl-asr.ps1`).
- Never edit `.gate/**`, `scripts/test-count.floor`, `scripts/coverage.floor`, `.env*`, `secrets/**`, `.venv/**`, `.ffmpeg/**`, or `models/**` (except `sources.json` and `revisions.json`).
