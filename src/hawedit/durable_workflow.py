"""§3's runner, wrapped so it survives the process dying partway through it.

`run_pipeline` already reports every stage as it happens (`events.py`, D-A1). What it still
cannot do is come back: kill the Windows process during a real multi-hour run and the next
invocation starts from argv again, paying for whatever GPU work happened to not be
digest-cached. `AGENT_ARCHITECTURE_DEFINITIVE_2026-08-11.md` Phase 1 calls for exactly one
more thing on top of the event stream — "wrap the current CLI/pipeline invocation as a coarse
DBOS workflow and durable step" — and this module is that wrapper, nothing more.

**Coarse, deliberately.** One `@DBOS.step()` around the entire `_build_and_run` call, not one
step per §3 stage. The architecture record is explicit about why a coarse step is *correct*
here rather than merely simple: "a recovered DBOS workflow can safely re-enter a coarse HawEdit
stage and let the pipeline's existing digest checks reuse completed work" — `TranscriptStore`
already refuses to re-transcribe a digest it has seen, visual embeddings are already cached per
window, delivery already resumes over an abandoned attempt (`resumed_over`, D-146). Splitting
into per-stage DBOS steps would duplicate resumability the pipeline already has and is Phase
5's job, triggered only if HawEdit becomes a genuinely distributed service — see that document.

**What "durable" buys, verified rather than assumed.** Two properties, checked against the
installed `dbos==2.29.0` source before being relied on — its Python API is not fully documented
publicly at the time of writing, and guessing decorator signatures for a system whose entire
job is correctness under a crash would be exactly the wrong place to guess:

1. *Crash/restart.* `DBOS.launch()` calls `startup_recovery_thread` for every workflow this
   executor left `PENDING`, unconditionally (`dbos/_dbos.py::_launch`, "Recover local workflows
   if not using a recovery service") — a process that starts back up and calls `configure_dbos`
   resumes work it did not finish, with no code in this module deciding to. `tests/
   test_durable.py::test_a_process_killed_mid_step_resumes_in_the_next_process` proves this
   against a real second OS process, not a same-process reconstruction.
2. *Duplicate submission.* A `start_workflow`/direct call under `SetWorkflowID(same_id)`, made
   after the first has completed, returns the recorded result rather than re-invoking the
   function (`dbos/_core.py`, "Directly return the result if the workflow is already
   completed") — measured directly, not read off a docstring: calling the workflow twice under
   one ID executes the step body exactly once.

**Small references across the DBOS boundary, per the same document's constraint.** The
workflow's argument is `argv: list[str]` — the same shape `hawedit.pipeline.main` already
accepts — and its return is `run.to_dict()`, the same JSON-safe document `--json` already
produces and `tests/test_pipeline.py::test_the_run_report_serializes_to_json` already pins.
Neither is new surface to trust: no transcript text, no frame bytes, no live producer object
(a `GeminiJudge` holds an API key in memory — pickling it into DBOS's checkpoint store would
write that key into `.dbos/hawedit.sqlite`) crosses the boundary. The step reconstructs every
producer from `argv` exactly as `_build_and_run` always has.

**The Run Event Ledger, minimally.** `events.py`'s `on_event` sink is wired here to an
append-only JSONL file beside the run's other artifacts (`work_dir / "events.jsonl"`), flushed
per line, and the step's own return value is mirrored to `work_dir / "report.json"` — the same
document, on disk, atomically written. Both exist for the same reason: DBOS checkpoints the
step's result in its own opaque system database, which answers "what did the workflow return"
to a caller holding the workflow ID, not "what is on disk for this run" to `agent.py`'s tools
(Phase 2), which are a separate process with only the work directory to read.
`AGENT_ARCHITECTURE_DEFINITIVE_2026-08-11.md` describes a Postgres Artifact Ledger as the
agent's eventual world model — that is real scope, and it is not this file's: nothing reads
these back except `read_events`/`agent.py`'s tools, there is no derivation graph, and Postgres
buys nothing Phase 1 or 2 needs when the only reader is a human or one read-only agent replaying
a single run's own history. ponytail: two flat files are the whole ledger for now; move to the
Postgres schema in that document's "Artifact
Ledger" section when a second reader (a UI, a second process) actually needs to query across
runs rather than replay one.

**SQLite, not Postgres, and that is also the document's own call, not a shortcut around it.**
DBOS's own system database — where it checkpoints workflow/step state, the mechanism the two
properties above depend on — defaults to a local SQLite file when `system_database_url` is
unset (verified: `dbos/_dbos_config.py`, `f"sqlite:///{name}.sqlite"`). The architecture record
scopes Postgres to when HawEdit becomes distributed or multi-host; neither is true of a single
Windows box running one CLI at a time, so `configure_dbos` uses SQLite by default and accepts an
override for the day that changes.

**Why this is its own module, separate from `durable.py`.** `dbos` lives in the `agentic` extra,
not a base dependency — matching `torch`, `transformers`, `omnilingual_asr`, every other heavy
optional import in this codebase, all of which are deferred behind a function-local `try:
import ... except ImportError`. `@DBOS.workflow()`/`@DBOS.step()` cannot be deferred that way:
they decorate module-level functions, so `from dbos import DBOS` has to run at import time for
this module to exist at all. `durable.py`'s `main()` imports this module only *after* handling
`--help` — measured on a clean wheel install with no extras: `hawedit-durable --help` raised
`ModuleNotFoundError: No module named 'dbos'` before this split, because `--help` is supposed to
be a pure no-op and importing this module is not one.
"""

from __future__ import annotations

import atexit
import errno
import importlib
import json
import os
import stat
import sys
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO

from dbos import DBOS, DBOSPortableJSONSerializer, SetWorkflowID

from hawedit.atomic_fs import is_reparse_point, write_text_atomic
from hawedit.events import JsonlEventSink, read_events
from hawedit.pipeline import build_and_run, build_parser
from hawedit.windows_security import (
    WindowsSecurityError,
    assert_private_windows_path,
    create_private_directory,
)

_build_and_run = build_and_run

__all__ = [
    "configure_dbos",
    "is_dbos_locked_by_other_process",
    # Re-exported: `read_events` moved to `events.py` (D-A8, the ledger format's own home), and
    # every existing caller imported it from here. Kept so that move is not a breaking change
    # for them, rather than making the format's relocation their problem.
    "read_events",
    "run_durable",
    "run_pipeline_workflow",
]

_DEFAULT_SYSTEM_DB = Path(".dbos") / "hawedit.sqlite"
_DBOS_LOCK_GUARD = threading.Lock()
_DBOS_PROCESS_LOCKS: dict[Path, BinaryIO] = {}


def _unlock_and_close_dbos_stream(stream: BinaryIO) -> None:
    with suppress(OSError):
        if os.name == "nt":
            msvcrt = importlib.import_module("msvcrt")
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl = importlib.import_module("fcntl")
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    with suppress(OSError):
        stream.close()


def _release_dbos_process_lock(db_path: Path) -> None:
    lock_path = _dbos_lock_path(db_path)
    with _DBOS_LOCK_GUARD:
        stream = _DBOS_PROCESS_LOCKS.pop(lock_path, None)
    if stream is not None:
        _unlock_and_close_dbos_stream(stream)


def _release_dbos_process_locks() -> None:
    with _DBOS_LOCK_GUARD:
        held = list(_DBOS_PROCESS_LOCKS.items())
        _DBOS_PROCESS_LOCKS.clear()
    for _, stream in held:
        _unlock_and_close_dbos_stream(stream)


atexit.register(_release_dbos_process_locks)


def _dbos_lock_path(db_path: Path) -> Path:
    return db_path.parent.resolve() / f"{db_path.name}.lock"


def _try_nonblocking_os_lock(stream: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            msvcrt = importlib.import_module("msvcrt")
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl = importlib.import_module("fcntl")
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, 36):
            return False
        raise


def _open_dbos_lock_stream(lock_path: Path) -> BinaryIO:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    stream = os.fdopen(fd, "r+b", buffering=0)
    try:
        if stream.seek(0, os.SEEK_END) == 0:
            try:
                os.write(stream.fileno(), b"\0")
            except PermissionError as exc:
                if os.name != "nt" or (
                    exc.errno != errno.EACCES and getattr(exc, "winerror", None) not in (5, 32, 33)
                ):
                    raise
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def _acquire_dbos_process_lock(db_path: Path) -> bool:
    """Hold a process-lifetime non-blocking lock on ``db_path`` so two workers never collide."""
    lock_path = _dbos_lock_path(db_path)
    with _DBOS_LOCK_GUARD:
        if lock_path in _DBOS_PROCESS_LOCKS:
            return False
        stream = _open_dbos_lock_stream(lock_path)
        try:
            if not _try_nonblocking_os_lock(stream):
                raise RuntimeError(
                    f"Another live HawEdit DBOS process already owns {db_path}; "
                    "refusing to launch a competing recovery worker"
                )
        except BaseException:
            stream.close()
            raise
        _DBOS_PROCESS_LOCKS[lock_path] = stream
        return True


def is_dbos_locked_by_other_process(db_path: Path) -> bool:
    """Return True when another live OS process currently holds the DBOS launch lock."""
    lock_path = _dbos_lock_path(db_path)
    with _DBOS_LOCK_GUARD:
        if lock_path in _DBOS_PROCESS_LOCKS:
            return False
    if not lock_path.exists():
        return False
    stream = _open_dbos_lock_stream(lock_path)
    try:
        acquired = _try_nonblocking_os_lock(stream)
        if acquired:
            with suppress(OSError):
                if os.name == "nt":
                    msvcrt = importlib.import_module("msvcrt")
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl = importlib.import_module("fcntl")
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return not acquired
    finally:
        stream.close()


def _sqlite_path_from_url(url: str) -> Path | None:
    if not url.startswith("sqlite:///"):
        return None
    raw = url[len("sqlite:///") :].split("?", 1)[0]
    if not raw or raw == ":memory:":
        return None
    return Path(raw)


def _ensure_private_db_dir(db_dir: Path, *, tighten_existing_posix: bool = False) -> None:
    try:
        info = os.lstat(db_dir)
    except FileNotFoundError:
        info = None
    if info is not None and (
        db_dir.is_symlink() or stat.S_ISLNK(info.st_mode) or is_reparse_point(info)
    ):
        raise OSError(f"refusing symlinked DBOS directory: {db_dir}")
    if info is None:
        if db_dir.parent != db_dir:
            db_dir.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            try:
                create_private_directory(db_dir)
            except WindowsSecurityError:
                if not db_dir.is_dir():
                    raise
                assert_private_windows_path(db_dir, require_protected=True)
        else:
            db_dir.mkdir(mode=0o700, exist_ok=True)
            os.chmod(db_dir, 0o700)
    elif tighten_existing_posix and os.name != "nt":
        os.chmod(db_dir, 0o700)


def configure_dbos(system_database_url: str | None = None) -> None:
    """Construct and launch the process-wide DBOS instance.

    Safe to call more than once: both `DBOS(config=...)` and `DBOS.launch()` guard against
    double-init internally (`dbos/_dbos.py`: `__init__` returns immediately once
    `self._initialized`, `_launch` returns with a warning once `self._launched`) — checked
    against the installed source rather than assumed, since a silent *second* real init would
    mean a second recovery pass racing the first. This function therefore carries no flag of
    its own; DBOS's is authoritative.

    Args:
        system_database_url: where DBOS checkpoints workflow/step state. Omit for the default
            of `.dbos/hawedit.sqlite` under the current working directory — deliberately not
            the library's own bare default of `{name}.sqlite`, which would land wherever the
            process happened to be launched from. Tests pass an explicit `tmp_path` URL so a
            fixture never touches this default file.
    """
    url = system_database_url or f"sqlite:///{_DEFAULT_SYSTEM_DB}"
    db_path = _sqlite_path_from_url(url)
    dbos_mod = sys.modules.get("dbos._dbos")
    instance = getattr(dbos_mod, "_dbos_global_instance", None) if dbos_mod is not None else None
    if instance is None:
        # Release any stale locks left over after an in-process DBOS.destroy().
        _release_dbos_process_locks()
    already_launched = instance is not None and bool(getattr(instance, "_launched", False))
    acquired_db_lock: Path | None = None
    if db_path is not None:
        _ensure_private_db_dir(db_path.parent, tighten_existing_posix=(system_database_url is None))
        if not already_launched and _acquire_dbos_process_lock(db_path):
            acquired_db_lock = db_path
    try:
        DBOS(
            config={
                "name": "hawedit",
                "system_database_url": url,
                "serializer": DBOSPortableJSONSerializer(),
            }
        )
        DBOS.launch()
    except BaseException:
        if acquired_db_lock is not None:
            _release_dbos_process_lock(acquired_db_lock)
        raise


@DBOS.step()
def _run_pipeline_step(argv: list[str]) -> dict[str, Any]:
    """The one durable step: parse `argv`, build every producer it names, run, report.

    Everything inside is exactly what `hawedit.pipeline.main` already does for the same argv —
    `_build_and_run` is the shared function, not a reimplementation — plus a JSONL sink DBOS
    itself never sees or checkpoints; the step's checkpointed *result* is the returned dict,
    not the events along the way.
    """
    args = build_parser().parse_args(argv)
    sink = JsonlEventSink(args.work_dir / "events.jsonl")
    try:
        run = _build_and_run(args, on_event=sink)
    finally:
        sink.close()
    payload = run.to_dict()
    # `report.json`, beside `events.jsonl`: DBOS checkpoints this dict in its own opaque system
    # database, which answers "what did the workflow return" but not "what is on disk for this
    # run" — and the agent framework (`agent.py`, Phase 2) is a separate process that has only
    # the work directory to read. Written through `atomic_fs.write_text_atomic`'s staging-file-
    # and-rename, so a process killed mid-write leaves no half-written report for a reader to
    # trust. (That helper lived in `pipeline.py` as `_write_atomic` until the merge that brought
    # directory-shaped `artifact_bundle.py` publication in — D-A26.)
    write_text_atomic(
        args.work_dir / "report.json", json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return payload


@DBOS.workflow()
def run_pipeline_workflow(argv: list[str]) -> dict[str, Any]:
    """The coarse Phase 1 workflow: one step, wrapping one call to `_build_and_run`."""
    return _run_pipeline_step(argv)


def run_durable(argv: list[str], run_id: str | None = None) -> dict[str, Any]:
    """Run `argv` through the durable workflow. Configures and launches DBOS if not already.

    Args:
        run_id: the DBOS workflow ID. Omit for a fresh UUID every call — the ordinary case, and
            what a fresh submission should get. Supply one when the caller already has an
            idempotency key of its own (a queued job's ID, a request that might be retried by
            its transport) and a second submission under the same key must return the first
            run's result rather than pay for the work twice.

    Raises:
        Exactly what `_build_and_run` raises for a bad `argv` — this call is synchronous, so a
        malformed combination of flags fails here, before DBOS records anything durable to
        recover.
    """
    configure_dbos()
    if run_id is None:
        return run_pipeline_workflow(argv)
    with SetWorkflowID(run_id):
        return run_pipeline_workflow(argv)
