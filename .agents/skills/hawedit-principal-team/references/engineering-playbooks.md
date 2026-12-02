# HawEdit Principal Engineering Playbooks

Read only the playbook(s) matching the active task.

---

## Playbook A — Deep Whole-Repo or Subsystem Hardening Audit

Use when auditing HawEdit for bugs, security holes, concurrency races, crash corruption,
performance bottlenecks, or bloat.

1. **Slice by Architecture, Not Alphabetically**:
   Split read-only audit subagents across clean domain seams so each auditor sees the whole
   data flow (callers + callees + tests):
   - Slice 1: Core Media, Reframe, Render, Captions, Assembly, Critic (`pipeline.py`,
     `render.py`, `assembly.py`, `reframe.py`, `captions.py`, `caption_layout.py`,
     `render_critic.py`).
   - Slice 2: ASR, Alignment, Discovery, Gemini, Judge, Screener (`asr*.py`, `path_a.py`,
     `path_b.py`, `gemini.py`, `judge.py`, `screener.py`, `visual_pipeline.py`).
   - Slice 3: V8 Content-Aware Engine (`src/hawedit/v8/**`, `resolve.py`).
   - Slice 4: Studio Web, UI, DBOS Runtime, Private Storage & Billing (`web.py`,
     `studio_*.py`, `durable*.py`, `workflow_*.py`, `proposals.py`, `promotion.py`).
   - Slice 5: Security, OS Primitives, Acceptance, WSL/VEX, Release & Bloat (`atomic_fs.py`,
     `windows_security.py`, `native_*.py`, `omni_assets.py`, `*_acceptance.py`,
     `release_approval.py`, `.github/workflows/**`, `scripts/`).
2. **Verify Every Finding on Disk & Report Both FAIL and PASS**:
   Never report a subagent claim unchecked. Open the exact `file:line`, confirm the bug still
   exists at `HEAD`, trace its callers, and drop false positives or already-fixed issues.
   In the written audit/review, always include BOTH ranked **Defects (`FAIL`)** AND a compact
   **Verified Healthy Invariants (`PASS`)** table citing exact `file:line` for every checked
   checklist item (for example, all 4 `--assemble` clock channels including
   `_resolve_caption_avoidance_intervals`, and all 6 Kurdish caption/card invariants including
   `ffmpeg=` forwarding through measurement and wrapping, `shaping=complex`, no `\kf`/inline
   multi-word `{\c...}`, `.isdecimal()`, `_card_wire.py`, and `hawedit-hyperframes.lock`) so
   the reader can distinguish verified-healthy paths from unreviewed paths. Before marking any
   invariant `PASS`, verify **every call site** — not just the callee's signature (for example,
   check every caller of `compute_rtl_word_positions()` for `ffmpeg=ffmpeg` and every caption
   style branch for inline `{\c...}{\r}`).
3. **Rank Ruthlessly**:
   Order findings by real user/security/data-loss impact:
   - *Must-fix*: security/confidentiality leaks, data corruption, silent wrong output, broken
     release/CI, lock hangs or leaks under load.
   - *Should-fix*: subtle edge cases, multi-span drift, crash recovery gaps, O(n^2) scaling.
   - *Lean cleanup*: genuinely dead scripts/modules and high-duplication helpers (always
     verifying test-count floor impact first).
4. **Fix in Cohesive Waves**:
   Group fixes by subsystem so each wave is independently testable, write real-behavior
   regression tests covering every numbered finding, record an ADR (`D-NNN`), re-pin VEX, and
   finish with Playbook E (Adversarial Verification).

---

## Playbook B — Content-Aware AI & Media Intelligence Research ("Make HawEdit Smarter")

Use when researching better models, algorithms, prompts, or architectural upgrades for Kurdish
ASR/alignment, editorial discovery, visual awareness, active-speaker reframing, captioning,
story condensation, or retention calibration.

1. **Audit Current Capability & Repo Evidence First**:
   Read the exact current implementation in HawEdit (`src/hawedit/` + `BLUEPRINT.md` § +
   relevant `DECISIONS.md`, `BLOCKED.md`, and `evidence/*.md` measurements) so you never
   propose something HawEdit already built, contradict measured VRAM numbers, or overlook
   existing override/cap bugs (such as contradictory post-merge overrides or GPU-0-only doctor
   checks).
2. **Research SOTA Rigorously**:
   Use web search / literature / model cards to compare 2–3 concrete options across:
   - **Sorani Kurdish (`ckb`) support**: actual dialect/script fidelity (verify dictionary/glyph
     coverage for `ڕ ڵ ۆ ێ ە`, not generic Arabic claims).
   - **License compliance (Hard Gate)**: Apache-2.0 / MIT / BSD / permissive commercial OK.
     **Any NonCommercial, AGPL/copyleft, or revenue-capped commercial license (CC-BY-NC,
     AffectNet-tainted weights, YOLO AGPL, revenue-capped OpenRAIL-M, research-only weights)
     is a hard reject** — reject it explicitly and document why.
   - **Hardware fit & measurement hygiene**: cite exact `HAWAPC01` RTX 3090 Ti measurements
     from `evidence/*.md` (`Qwen3-VL-Embedding-2B`: `7.94 GiB`, `Emb+Rerank-2B`: `8.17 GiB`,
     `TimeLens2-4B`: `8.53 GiB`, `VideoChat3-4B`: `21.57 GiB` @ 8f) — never guess VRAM for
     existing §7 models. Account for dual-GPU coexistence (OmniASR / 4B VLM `>= 9000 MiB`
     floor / Chatterbox dubbing via `exclusive_file_lock`), tag **every** unmeasured figure in
     **every** section/table inline as `(unmeasured estimate)`, and never subtract an
     unmeasured guess (such as NVENC VRAM) from live `nvidia-smi` telemetry to claim a margin.
   - **Failure-mode & Kurdish Invariant discipline**: enforce all 4 Kurdish Invariants
     (`BLUEPRINT.md §4`: canonical surface text, complete sentences `final_in <= anchor_in` /
     `final_out >= anchor_out`, verified forced alignment, verified RTL `shaping=complex` +
     zero `\kf`/`{\c...}` in `libass`) and zero silent fallbacks.
3. **Require Measurable Evaluation Before Swapping**:
   Every AI upgrade proposal must specify:
   - Concrete metric & dataset (`BLUEPRINT.md` §8.1 ASR CER/WER + boundary error, §8.2
     editorial agreement / misleading-edit rate <= 0.05 / hook precision, §8.3 pixel/shaping
     regression, or V8 `blind_review` / `retention_loop` rubric), written in `AGENTS.md`'s
     EARS format (`WHEN <trigger>, THE <system> SHALL <response>`) plus a compact file-level
     Impact Map.
   - Shadow/A-B rollout plan with zero breakage to existing production paths.
   - Exact ADR (`D-NNN`, checked for consistent numbering across all sections) requirements and
     what stays untouched.
4. **Build the Smallest Vertical Slice**:
   Only after the design is clear (and approved for major architectural shifts), implement a
   clean, minimal, strictly typed slice with unit tests that verify schema, bounds, and
   fail-stop error paths without fabricating real-media measurements.

---

## Playbook C — Performance, Latency & Dual-GPU VRAM Optimization

Use when speeding up ingest, ASR, captions, rendering, V8 compilation, or Studio API latency.

1. **Measure Before Touching Code**:
   Identify where wall-clock time, RAM, disk I/O, or VRAM actually goes (e.g., per-caption
   FFmpeg subprocess spawning, redundant full-file SHA-256 reads on multi-GB podcasts, full
   45-minute WAV loads for 2 short spans, O(n^2) SQLite JSON re-decodes, unserialized concurrent
   GPU workers). Record the exact hardware and input size.
2. **Attack Algorithmic & I/O Waste First**:
   - Batch subprocesses (pattern: `captions.prewarm_caption_widths()` multi-frame FFmpeg pass).
   - Window/cluster media extraction instead of decoding full episodes (pattern:
     `v8/story_editor.py` <=30 s gap WAV clustering; per-span `-ss`/`-t`/`-i` FFmpeg inputs).
   - Cache expensive pure derivations safely with **identity + tamper verification** (patterns:
     `atomic_fs.cached_file_sha256` with `force_full=True` at publication; `asr._ADAPTER_FINGERPRINTS`
     stat-keyed + `lstat`-verified cache; `studio_attempts._VERIFIED_EVENTS` SHA-256 cache).
   - Serialize shared GPU or headless browser resources with `atomic_fs.exclusive_file_lock`
     rather than letting OOM kills cascade.
3. **Mandatory Tamper-Safety Self-Audit Before Proposing Any Cache**:
   Before recommending or writing a cache, read the corresponding security tests
   (`tests/test_studio_artifacts.py`, `tests/test_studio_attempts.py`,
   `tests/test_studio_billing.py`, `tests/test_studio_history.py`, `tests/test_vex.py`,
   `tests/test_ponytail_audit_fixes.py`) and **reject any optimization violating these red-lines**:
   - **RED-LINE 1 — No stat-tuple-only caching on cryptographic/tamper boundaries**: NEVER gate
     `open_preview()`/`HEAD`, `font_bytes()`, `wsl_setup.package_digest()`, `studio_history.py`,
     or `studio_host.py:verify_checkpoint()` on `(dev, ino, size, mtime_ns, ctime_ns)`. On
     Windows NTFS, same-size in-place overwrites within one ~15.6 ms mtime tick leave the stat
     tuple unchanged (`tests/test_studio_artifacts.py::test_studio_preview_snapshot_survives_source_change`,
     `tests/test_studio_history.py`). Safe alternative: verify bytes in a streaming pass without
     spooling a temp file (`spool=False` on `HEAD`), hash-while-copying in one pass, or key
     parsed derivations by freshly computed content SHA-256.
   - **RED-LINE 2 — No `PRAGMA data_version` on fresh connections & no long-lived Windows DB
     handles**: `AttemptStore._connection()` and `GuardedGeminiTransport` open fresh per-call
     connections where `PRAGMA data_version` resets to `1` (missing external DB tampering and
     cross-DB checks like `submissions.sqlite`). Holding a persistent open `sqlite3.Connection`
     across calls on Windows breaks `os.replace(clone, path)` and `path.parent.rename(retained)`
     security tests (`tests/test_studio_billing.py`) with `PermissionError`.
   - **RED-LINE 3 — Never skip `_OwnedEngine._inspect()` via `sqlite3.Connection.total_changes`**:
     `sqlite3_total_changes()` counts only DML (`INSERT`/`UPDATE`/`DELETE`), silently ignoring
     DDL (`CREATE`/`DROP`/`ALTER`) and `PRAGMA` mutations against `sqlite_schema`
     (`studio_admission.py::_raw`) and missing external mutations to `outbox.sqlite`.
   - **RED-LINE 4 — Never weaken security-envelope invariants (`studio_*.py`, `path_a.py`)**:
     Read the matching `tests/test_studio_*.py` negative-security tests before proposing ANY
     change inside `studio_*.py` or `path_a.py`, and NEVER:
     - short-circuit deliberate empty/`WHERE 0` storage verification (`recovery_snapshot([])` ->
       `tests/test_studio_intake.py::test_empty_recovery_snapshot_does_not_hide_lost_storage`),
     - replace canonical finite-number validation with `json.loads(..., parse_constant=...)`
       alone (float overflow `1e999 -> inf` bypasses `parse_constant`) or move a post-call
       tamper verify across an exception-reclassification boundary (`studio_billing.py`
       `StudioStorageError -> ExternalReconciliationError`,
       `tests/test_studio_billing.py::test_studio_billing_database_replacement_during_count_refuses_generation`),
     - hoist per-unlink/per-call ACL verification (`remove_owned`, `PrivateDirectory`) outside
       a loop or skip it on an LRU hit, or memoize OpenSSH `ssh-keygen -Y verify` when
       `allowed_signers` can carry time-dependent `valid-before`/`valid-after` options,
     - wire an unverified disk cache ahead of an authorization, billing, or governance gate
       (e.g., `path_a.py` `cache_dir` bypassing `self._judge` / `SignedStudioTransport`).
     Prefer optimizing pure media/compute/subprocess hot paths first, verify whether a cache
     already exists (`web.py` `_V8_DOCTOR_CACHE` + `?refresh=1`, `_VERIFIED_EVENTS`), and key
     safe verification caches strictly by freshly computed content SHA-256.
   - **Pre-emission check**: re-read every item in your final plan against Red-Lines 1–4; drop
     or replace any violator before emitting the report, and verify all monkeypatch /
     `.cache_info()` seams remain intact.

---

## Playbook D — Lean Maintenance & Safe Deduplication

Use when reducing code bloat, consolidating repeated logic, or deleting dead code.

1. **Verify Callers Everywhere (Same-File + Repo-Wide + `__all__`)**:
   Before claiming any symbol is dead or deleting a module/function/script, search the **same
   file**, `__all__`, `src/`, `tests/`, `scripts/`, and `.github/` (watch out for intentional
   circular-import helpers and `.cache_info()` test assertions). Never delete a symbol that
   live tests or production paths depend on unless explicitly part of the agreed cleanup scope.
2. **Check BOTH Floors (`test-count.floor` AND `coverage.floor`)**:
   Read `scripts/test-count.floor` AND `scripts/coverage.floor` (plus `TARGET_COVERAGE_MODULES`
   in `src/hawedit/gate.py`), and run `hawedit_preflight.py --check-tests`. Isolate edits to
   `TARGET_COVERAGE_MODULES` (`reframe.py`, `captions.py`, etc.) into their own verification
   wave so covered lines never drop below `coverage.floor`, and never hand-edit either floor file.
3. **Reuse Existing Shared Primitives Before Creating New Modules**:
   - File I/O, hashing, atomic replace, locks, strict JSON → `hawedit.atomic_fs`
   - JSONL crash-tail healing → `hawedit.events._heal_incomplete_jsonl_tail`
   - Redirect-free HTTP with retries → `hawedit.http_transport` / `hawedit.v8._llm_http`
   - Acceptance JSON / private dir publish / OpenSSH `-Y verify` → `hawedit._acceptance_common`
   - V8 visual-interrupt card wire syntax → `hawedit.v8._card_wire`
4. **Preserve Exact Error Classes & Monkeypatch Seams**:
   When extracting a shared helper, keep each caller's exact domain exception class (`error_cls=`)
   and check whether tests monkeypatch module-level helpers (e.g., `_read_bound_file`,
   `rename_directory_noreplace`, `measure_rendered_caption_width`) so refactors cause zero
   spurious test breakage.

---

## Playbook E — Independent Adversarial Verification & Release/VEX Hygiene

Run before declaring any multi-file, security, or core-pipeline task complete.

1. **Finalize Code Bytes, VEX Pin & CI Coupling**:
   - Confirm no forbidden VEX substrings (`save_pretrained`, `custom_generate`) were introduced
     in WSL ASR paths and `pyproject.toml` `[project.scripts]` stays synced with `release.yml`.
   - Run `ruff format src tests scripts` FIRST, then `ruff check src tests scripts` (0 errors)
     and `mypy src tests scripts` (0 errors under `--strict`).
   - If `src/hawedit/**` changed: compute `package_digest(Path("src/hawedit"))`, update
     `security/wsl-asr-vex.json`, `tests/test_vex.py` (`REVIEWED_VEX_SOURCE`), and
     `DECISIONS.md` (`D-NNN`), then run `pytest -q tests/test_vex.py`.
   - On a clean non-proxied runner/CI, `unset HAWEDIT_MEDIA_ROOT` before `bash scripts/verify.sh`
     (so real-media tests never inflate `test-count.floor`) and refresh self-hosted WSL runner
     snapshots (`scripts/setup-wsl-asr.ps1`) when WSL ASR code changed.
2. **Commit Cleanly & Prove Reproducible Packaging**:
   Commit without `--no-verify`, confirm clean `git status`, and run `pytest -q tests/test_build.py`
   on the committed tree (4/4 reproducible wheel builds).
3. **Spawn an Independent Read-Only Verifier Subagent**:
   Give a fresh read-only subagent the exact commit range (`base..HEAD`) and numbered checklist
   of claims. Instruct it to be skeptical, inspect exact `file:line`, live-reproduce edge cases,
   and mark each item `SOLVED` / `PARTIAL` / `NOT SOLVED`.
4. **Close Every Verifier-Reproduced Defect**:
   If anything comes back `PARTIAL` or `NOT SOLVED`, fix it cleanly, add a regression test for
   the exact repro, re-pin VEX if `src/hawedit/**` changed, re-run static gates + `test_build.py`,
   and re-verify with the verifier until **100% SOLVED**.

---

## Playbook F — Multi-Wave Live Code Surgery & Coverage-Floor Discipline

Use when executing multi-file or overnight engineering improvements directly against the repo.

1. **Pre-Wave Scan & Wave Isolation**:
   Run `hawedit_preflight.py` + `hawedit_audit_scan.py` first. Partition changes into cohesive
   subsystem waves (e.g., Security/Governance -> Kurdish RTL & Clocks -> Content-Aware AI ->
   Performance -> Lean Dedup). Keep edits to `TARGET_COVERAGE_MODULES` (`gate.py`) in an
   explicit wave so statement coverage is measured cleanly.
2. **Test-First Implementation & Coverage Check**:
   Write failing real-behavior regression tests for every bug or feature in the wave, apply the
   smallest complete fix, run `ruff format`, `ruff check`, `mypy --strict`, and all affected
   pytest suites. Whenever `hawedit_preflight.py` reports `CovHit:` (a touched
   `TARGET_COVERAGE_MODULES` file), run `pytest --cov=hawedit.<mod>` to confirm covered
   statement count stayed >= baseline before committing.
3. **Clean Per-Wave Commits + Final VEX / ADR / Build Closeout**:
   Commit each green wave cleanly without `--no-verify`. After the final `src/hawedit/**` wave,
   run `ruff format src tests scripts`, recompute `package_digest(Path("src/hawedit"))`, update
   `security/wsl-asr-vex.json` + `tests/test_vex.py` (`REVIEWED_VEX_SOURCE`) + `DECISIONS.md`
   (`D-NNN`), run `hawedit_audit_scan.py` (confirm targeted hazards dropped to 0), run
   `pytest -q tests/test_vex.py tests/test_build.py` on the clean committed tree, and finish
   with Playbook E Step 3 (independent read-only adversarial verifier across `base..HEAD`).
