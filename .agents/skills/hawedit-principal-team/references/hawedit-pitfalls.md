# HawEdit High-Density Pitfalls & Recurring Bug Taxonomy

Consult this checklist when auditing, editing, or reviewing HawEdit subsystems — each entry
comes from real bugs caught and fixed across HawEdit's production history.

---

## 1. Multi-Clock & Multi-Span (`--assemble`) Drift
- **Trace all 4 `--assemble` clock channels every time**: (1) per-span FFmpeg inputs
  (`_needs_per_span_inputs`, `_per_span_input_args`, `input_offsets_ms`, downstream input
  index shifts), (2) cuts & intra-shot switches (`_resolve_camera()` outputs
  `camera.intra_shot_switches_ms` in **output time**, while `ingested.shot_cuts_ms` is in
  **source time** — never filter output-clock switches by `sp.source_in_ms..sp.source_out_ms`),
  (3) protected-region avoidance (`_resolve_caption_avoidance_intervals` must probe per span
  and remap into output time), and (4) excited/payoff/focus intervals (`_excited_caption_intervals_ms`
  already returns source-clock intervals — never double-add `sp.source_in_ms`; also check
  whether 0-based `selected_anchors` leak into source-clock Stage 4 keyframes/judge or punch-ins).
- **Non-monotonic & wide-gap spans**: Cold-open reels routinely place a late hook span
  (`t=40m`) before an early body span (`t=30s`), or span a 30+ minute gap. Always use
  per-span FFmpeg inputs and cluster WAV slices rather than loading a whole 45-minute WAV.
- **OTIO & Resolve marker origin**: OTIO `Marker.marked_range.start_time` is in the clip's
  `source_range` coordinate system (`span_in_frame + rel_frame`), not `0`-based timeline frames;
  `resolve.py` must subtract `clip_in_frame` and prefer `edl_path.with_suffix(...)` over
  arbitrary directory globs.

## 2. Kurdish (Sorani/`ckb`) Text, Shaping & Protocol Hygiene
- **All 4 Kurdish Invariants (`BLUEPRINT.md §4`)**: (1) preserve canonical Sorani surface form
  byte-for-byte, (2) never clip mid-sentence (`final_in <= anchor_in`, `final_out >= anchor_out`),
  (3) verified Viterbi forced alignment only, (4) verified `shaping=complex` RTL rendering.
- **Never use `\kf` or multi-word inline `{\c...}` overrides in `libass`**: `libass` issue #406
  renders inline override runs LTR, reversing Kurdish word order (`D-269`). Use single unbroken
  RTL popup strings (`VIRAL_POPUP`) or HarfBuzz-measured `\pos(x,y)` (`RTL_WORD_HIGHLIGHT`).
  Note: `DEFAULT_CONTENT_TYPE` is `ContentType.PODCAST` (`CaptionStyle.WORD_HIGHLIGHT` in
  `content_type.py`); `RTL_WORD_HIGHLIGHT` applies to `preset="viral"`. Also watch `_esc_ass`
  in `v8/tiktok_subs.py` for unescaped backslashes (`\N`/`\n`/`\h`) and `BROADCAST_STUDIO`
  in `captions.py` for inline `{\c...}{\r}`. Run `hawedit_audit_scan.py` to detect them live.
- **Always thread `ffmpeg` through caption measurement**: `mobile_caption_layout` →
  `build_ass` → `wrap_caption_lines` / `chunk_caption_events` / `plan_caption_layout` /
  `compute_rtl_word_positions` → `measure_rendered_caption_width` / `prewarm_caption_widths`
  (and `assembly.py`) must all forward `ffmpeg` so pinned HarfBuzz+FriBidi builds are never bypassed.
- **Double ASS escaping**: never call `_escape_ass_text()` twice on the same word.
- **Unicode `.isdigit()` vs `.isdecimal()`**: superscripts like `"²"` (`10²`, `م²`) return
  `True` for `.isdigit()` and crash `int()` or produce bogus stat heroes like `"²%"`. Always
  use `.isdecimal()` when parsing numeric values.
- **Kurdish glyph validation**: allow Sorani joiners/bidi marks (`U+200C`–`U+200F`) and Arabic
  Extended-A (`U+08A0`–`U+08FF`) alongside core Kurdish letters.
- **Card wire protocol & HyperFrames lock**: parse `LIST:`, `VS:`, `HERO | LABEL`, and `;;`
  exclusively via `hawedit.v8._card_wire` so raw wire tokens never leak into OTIO marker names,
  `post.txt`, review HTML, or render empty `("",)` body lines on bare `";;"`. Keep HyperFrames
  renders serialized under `exclusive_file_lock` (and prefer private directories over shared
  `%TEMP%` where multi-user isolation matters).

## 3. Security, Governance & Trust Boundaries
- **Confidential footage governance (Core + V8)**: check confidentiality across `judge`,
  `discover`, `discover.__self__`, `._judge`, and `pairwise_comparator` (both `.governance`
  and `._governance`) **before Stage 0**, resolving string screeners first so CLI default
  `screener="none"` still passes authorized Vertex runs while `"gemini-flash"`, `"jev"`, or
  pre-built screener objects immediately raise `GeminiUnavailable`. Audit `src/hawedit/v8/*`
  for non-ZDR Developer API / web stock egress whenever confidential footage can reach V8.
- **URL, path traversal, model ID & JSON hygiene**: pin external endpoints strictly (scheme,
  host, port, no credentials/fragment, redirect-free `open_without_redirects`; watch
  `HAWEDIT_LOCAL_LLM_URL` / `HAWEDIT_OMNI_URL` non-loopback `http://` even when `api_key is None`),
  sanitize `clip_id` against path traversal (`validate_media_id`), validate model IDs against
  strict regexes, reject duplicate JSON keys (`reject_duplicate_json_keys`), and validate
  `finishReason == "STOP"` + non-thought text parts in Gemini completions.
- **Strict dataclass validation**: validate `isinstance(value, str)` / `type(value) is bool` /
  `type(value) is int` BEFORE calling `.strip()` or membership checks (`in SET`), so malformed
  model JSON raises `ValueError` instead of `AttributeError` or `TypeError: unhashable type`.
- **Custom test protocol compatibility**: when adding an optional optimization parameter (like
  `source_sha256` on `VisualComposer.discover`), guard calls with `isinstance(..., VisualComposer)`
  or signature checks so lightweight protocol doubles in callers/tests never crash with
  `TypeError: unexpected keyword argument`.

## 4. Windows Security, Native Handles, Locks & Crash Durability
- **Elevated Administrator Windows ACLs**: `assert_private_windows_path()` must accept
  `BUILTIN\Administrators` as file owner ONLY when the current process token's own
  `TokenOwner` is `BUILTIN\Administrators`.
- **Read-only temp files (`0o444`) on Windows**: `shutil.rmtree()` fails on Windows when staged
  files were `chmod(0o444)`. Clear `stat.S_IWRITE | stat.S_IREAD` across entries before
  `shutil.rmtree()` (works cleanly across Python 3.11+ without `onexc`/`onerror` drift).
- **Atomic directory publish**: use `atomic_fs.rename_directory_noreplace()`, never bare
  `Path.rename()` (which races/replaces empty dirs on POSIX).
- **Cross-platform file locks**: Windows `msvcrt.locking` only retries contention errnos
  `(EACCES, 36)`; POSIX `fcntl.flock` must use `LOCK_NB` in a deadline loop so `timeout_s` is
  honored instead of blocking forever.
- **Native Win32 processes & pipes**: tolerate short-lived child exit (Win32 error 87 / departed
  job member) in `NativeJob._retain_members()`; pass `None` (`NULL`) for `lpNumberOfBytes*` on
  overlapped Win32 `ReadFile`/`WriteFile`; always release `cv2.VideoCapture` in `finally`.
- **JSONL, SQLite & Cryptographic Caching Traps**: heal crash-truncated JSONL tails via
  `events._heal_incomplete_jsonl_tail()` under `exclusive_file_lock` before appending; never
  narrow SQLite integrity scans by an unverified SQL column (`WHERE state='running'`).
  - **No stat-tuple-only caching `(dev, ino, size, mtime_ns, ctime_ns)` on tamper boundaries**:
    NEVER on `open_preview`/`HEAD`, `font_bytes`, `wsl_setup.package_digest`,
    `studio_history`, or `studio_host.verify_checkpoint` — Windows NTFS same-size in-place
    overwrites within one ~15.6 ms tick defeat it
    (`tests/test_studio_artifacts.py::test_studio_preview_snapshot_survives_source_change`,
    `tests/test_studio_history.py`).
  - **No `PRAGMA data_version` on fresh connections & no held Windows SQLite handles**: fresh
    `sqlite3.connect()` calls reset `data_version` to `1`, and persistent open SQLite handles
    across calls break Windows `os.replace()`/`rename()` security tests
    (`tests/test_studio_billing.py`) with `PermissionError`.
  - **No `sqlite3.Connection.total_changes` to skip `_OwnedEngine._inspect()`**: `total_changes`
    counts only DML (`INSERT`/`UPDATE`/`DELETE`), silently missing DDL/`PRAGMA` mutations to
    `sqlite_schema` (`studio_admission.py::_raw`) and external mutations to `outbox.sqlite`.
  - **No security-envelope shortcuts**: never short-circuit `recovery_snapshot([])`'s `"WHERE 0"`
    storage check (`tests/test_studio_intake.py::test_empty_recovery_snapshot_does_not_hide_lost_storage`);
    never rely on `parse_constant=` alone to reject `1e999 -> float('inf')` or move
    `studio_billing.py`'s post-count check across its `ExternalReconciliationError` fence
    (`tests/test_studio_billing.py`); never hoist per-unlink `remove_owned()` /
    `PrivateDirectory` ACL checks outside loops or memoize OpenSSH `allowed_signers` checks
    that may carry `valid-before`/`valid-after`; never wire an unverified `path_a` `cache_dir`
    ahead of `self._judge` governance/billing gates.
- **Studio DBOS & Web lifecycle**: on startup rollback (`_state == "starting"`), skip active-only
  owner assertions while keeping foreign-instance checks, and always clear owned queues even
  when `self._instance is None`. In Studio HTTP endpoints, re-check `get_live_jobs()` and
  `persisting_job_ids()` after `read_history()` to avoid TOCTOU phantom diagnostics.

## 5. VEX, Floors, Release & Environment Traps
- **VEX re-pin & forbidden tokens**: ANY byte change in `src/hawedit/**` (even formatting!)
  changes `package_digest(Path("src/hawedit"))` and breaks `tests/test_vex.py` unless
  `security/wsl-asr-vex.json`, `tests/test_vex.py` (`REVIEWED_VEX_SOURCE`), and `DECISIONS.md`
  are updated after final `ruff format`. Never introduce forbidden VEX tokens (`save_pretrained`,
  `custom_generate`) in WSL ASR code; refresh the self-hosted GPU runner via
  `scripts/setup-wsl-asr.ps1` after WSL ASR edits.
- **Two ratcheted floors (`test-count.floor` + `coverage.floor`)**: `bash scripts/verify.sh`
  ratchets both `scripts/test-count.floor` and `scripts/coverage.floor` (over the 7
  `TARGET_COVERAGE_MODULES` in `gate.py`). Always `unset HAWEDIT_MEDIA_ROOT` before running
  `verify.sh` so real-media tests do not inflate `test-count.floor` and break CI; isolate edits
  to `TARGET_COVERAGE_MODULES` so coverage never regresses.
- **Media provenance vs §7 model integrity**: `render.assert_asset_provenance()` validates
  `.provenance.json` media sidecars, whereas `models/integrity.json` is auto-managed by
  `models.py` for HF Hub §7 checkpoints (`AGENTS.md` forbids hand-editing `models/**` except
  `sources.json` and `revisions.json`). Do not conflate them.
- **Local VLM VRAM floor**: `compile_v8_clip()` defaults to local VLM preflight requiring
  `>= 9000 MiB` free CUDA VRAM (`visual_aware.py`). On hosts with busy GPUs, `test_v8_schema_compiler.py`'s
  corrupt-media test can hit `VisualAwareError` before media probe; check `hawedit_preflight.py`
  GPU output before misdiagnosing it as a code regression.
- **Sandbox proxy**: sandboxed environments may inject `http_proxy=http://127.0.0.1:<port>`
  without loopback `no_proxy`, blocking live `127.0.0.1` HTTP tests. Never unset or bypass proxy
  controls; report skipped live-loopback tests honestly and require clean CI `verify.sh`.
