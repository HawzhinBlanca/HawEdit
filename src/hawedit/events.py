"""Append-only run events: what the pipeline is doing, while it is still doing it.

`PipelineRun` is the record of a finished run. It is complete, it is honest, and it arrives
too late for anything to watch. A 38-minute source spends most of an hour inside
`run_pipeline` with no way for a caller to learn that Stage 0 finished and Stage 3 started —
the function's only report is its return value. That is the one property the agentic upgrade
cannot work around: a durable workflow needs stage transitions to checkpoint, and an editor
watching a run needs them to see anything at all.

So this is the observer boundary, and deliberately nothing more:

**One additive parameter, and existing callers are unaffected.** `run_pipeline` takes an
`on_event` sink defaulting to `discard`. Every current caller — the CLI, the tests, `smoke.py`
— keeps working unchanged and pays one function call per stage for the privilege.

**A skip is not a completion.** `StageSkipped` exists because "did not run" and "ran and found
nothing" are different facts about the world; that distinction would be worthless if the event
stream flattened both to `completed`. `finished(stage, skipped=reason)` carries the reason the
stage record carries, and `RunEvent` refuses a skip with no reason and a completion with one.

**Sequence numbers, because a timestamp is not an order.** §Phase 1's replay contract is
"reconnect by workflow ID and last event ID, then replay the ledger". Two events inside the
same millisecond are ordinary — `at_ms` cannot be the cursor. The counter is per-log, starts
at 1, and never repeats.

**The sink is `Callable[[RunEvent], None]`, so `list.append` already is one.** A test collects
events with a plain list; a durable workflow passes a function that writes a row. Neither
needed a class here, so there is not one.

**A failed write fences the same log.** Sink failure raises a distinct persistence error,
not a media-ingest error. A recovered file or database does not prove whether the failed
write committed: this log cannot retry or continue before separate reconciliation.

**The JSONL ledger format lives here too, both halves.** `JsonlEventSink` writes it and
`read_events` reads it back. They were originally in `durable_workflow.py`, which imports
`dbos` at module level — so anything wanting to *read* a run's event ledger had to import a
durable-execution engine to parse a text file (D-A8). The format is this module's contract, not
the workflow's, so both halves moved here; `durable_workflow.py` imports them like any other
caller.

What this module deliberately does NOT do: run-level start/finish events, or failure events.
Those belong to the durable workflow that calls `run_pipeline`, not to the pipeline being
observed — see the `ponytail:` note on `RunEventLog`.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

__all__ = [
    "EventPersistenceError",
    "EventSink",
    "JsonlEventSink",
    "RunEvent",
    "RunEventLog",
    "RunState",
    "discard",
    "read_events",
]


class RunState(Enum):
    """The states of a stage or event while a run is in flight."""

    STARTED = "started"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    BILLED = "billed"


@dataclass(frozen=True, slots=True)
class RunEvent:
    """One stage transition or billed call, as a value that can be written down and replayed.

    Validated at construction for the same reason `JudgeVerdict` is: this is the record a UI
    timeline and a workflow ledger both read, and a malformed one is discovered later and
    further away, when someone is trying to work out why a run appears to be running still.
    """

    run_id: str
    sequence: int
    at_ms: int
    stage: str
    state: RunState
    reason: str = ""
    model: str = ""
    tokens: int = 0
    cost_usd_estimate: float = 0.0
    candidate_id: str = ""

    def __post_init__(self) -> None:
        if not self.run_id.strip():
            raise ValueError("a run event belongs to a run; run_id is empty")
        if not self.stage.strip():
            raise ValueError(f"run event {self.sequence} names no stage")
        if self.sequence < 1:
            raise ValueError(f"event sequence starts at 1, not {self.sequence}")
        if self.at_ms < 0:
            raise ValueError(f"event timestamp {self.at_ms} is before the epoch")
        if self.state is RunState.BILLED:
            if not self.model.strip():
                raise ValueError(f"billed event {self.sequence} must specify a model")
            if self.tokens < 0:
                raise ValueError(f"billed event {self.sequence} tokens cannot be negative")
            if self.cost_usd_estimate < 0.0:
                raise ValueError(f"billed event {self.sequence} cost cannot be negative")
        if self.state is RunState.SKIPPED and not self.reason.strip():
            # A skip whose reason is blank is the failure this module exists to prevent: it reads
            # as "this stage did not run" with nothing to act on, which is exactly the report
            # `StageSkipped` was built to stop `PipelineRun` from making.
            raise ValueError(
                f"stage {self.stage!r} is reported skipped with no reason. A skip nobody can "
                f"explain is indistinguishable from a stage that was forgotten."
            )
        if self.state is not RunState.SKIPPED and self.reason:
            raise ValueError(
                f"stage {self.stage!r} is {self.state.value} and carries reason "
                f"{self.reason!r}. Only a skip has a reason; anything else here is a note "
                f"that would be read as a refusal."
            )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "run_id": self.run_id,
            "sequence": self.sequence,
            "at_ms": self.at_ms,
            "stage": self.stage,
            "state": self.state.value,
            "reason": self.reason,
        }
        if self.state is RunState.BILLED:
            result["model"] = self.model
            result["tokens"] = self.tokens
            result["cost_usd_estimate"] = round(self.cost_usd_estimate, 6)
            if self.candidate_id:
                result["candidate_id"] = self.candidate_id
        return result

    @staticmethod
    def from_dict(data: Mapping[str, Any]) -> RunEvent:
        """The inverse of `to_dict`, for a sink that persists events as JSON and reads them back.

        `durable.py`'s JSONL ledger is the first caller: one `to_dict()` per line out, one
        `from_dict()` per line back in, with `RunEvent.__post_init__` re-validating every field
        exactly as it did the first time — a line a crash left half-written fails to parse as
        JSON before it ever reaches here, rather than silently reconstructing a truncated event.
        """
        return RunEvent(
            run_id=str(data["run_id"]),
            sequence=int(data["sequence"]),
            at_ms=int(data["at_ms"]),
            stage=str(data["stage"]),
            state=RunState(str(data["state"])),
            reason=str(data.get("reason", "")),
            model=str(data.get("model", "")),
            tokens=int(data.get("tokens", 0)),
            cost_usd_estimate=float(data.get("cost_usd_estimate", 0.0)),
            candidate_id=str(data.get("candidate_id", "")),
        )


EventSink = Callable[[RunEvent], None]


class EventPersistenceError(RuntimeError):
    """An uncertain event write requires stopping and reconciling the attempt."""


def discard(event: RunEvent) -> None:
    """The default sink: a run nobody is watching costs one call per stage."""


class RunEventLog:
    """Stamps and emits stage transitions for one run.

    ponytail: no run-level `run.started`/`run.completed`/`run.failed` events here. For those,
    the run *is* the `run_pipeline` call — its start is the call and its end is the return or
    the exception, both of which the caller already has. The durable workflow that will wrap
    this call in Phase 2 is that caller, and it is also the only layer that can honestly report
    a crash, since a process that dies mid-stage emits nothing from inside itself. Adding them
    here would mean threading a terminal event through seven `return` statements to duplicate
    what a `try/finally` one level up expresses once.
    """

    def __init__(
        self,
        run_id: str,
        sink: EventSink = discard,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not run_id.strip():
            raise ValueError("a run event log belongs to a run; run_id is empty")
        self.run_id = run_id
        self._sink = sink
        self._clock = clock
        self._sequence = 0
        self._failure: BaseException | None = None

    def require_persistence(self) -> None:
        """Refuse admission after any failed write; this does not verify the sink.

        Protected callers must additionally adopt this fence before effects and
        result acceptance. It is neither a reset nor billing reconciliation.
        """
        if self._failure is not None:
            raise EventPersistenceError(
                "Run event persistence is uncertain; stop and reconcile this attempt"
            ) from self._failure

    def started(self, stage: str) -> RunEvent:
        return self._emit(stage, RunState.STARTED)

    def finished(self, stage: str, skipped: str | None = None) -> RunEvent:
        """Report how `stage` ended.

        Args:
            skipped: the stage's own reason for not running, taken from the `StageSkipped` this
                run recorded. `None` means the stage ran. Passing the reason rather than the
                record keeps this module free of a pipeline import — and free of the cycle that
                import would create — while still refusing a reasonless skip.
        """
        if skipped is None:
            return self._emit(stage, RunState.COMPLETED)
        return self._emit(stage, RunState.SKIPPED, skipped)

    def billed(
        self,
        stage: str,
        model: str,
        tokens: int,
        cost_usd_estimate: float,
        candidate_id: str | None = None,
    ) -> RunEvent:
        """Report a billed foundation model call."""
        self.require_persistence()
        event = RunEvent(
            run_id=self.run_id,
            sequence=self._sequence + 1,
            at_ms=int(self._clock() * 1000),
            stage=stage,
            state=RunState.BILLED,
            model=model,
            tokens=tokens,
            cost_usd_estimate=cost_usd_estimate,
            candidate_id=candidate_id or "",
        )
        return self._publish(event)

    def _emit(self, stage: str, state: RunState, reason: str = "") -> RunEvent:
        self.require_persistence()
        event = RunEvent(
            run_id=self.run_id,
            sequence=self._sequence + 1,
            at_ms=int(self._clock() * 1000),
            stage=stage,
            state=state,
            reason=reason,
        )
        return self._publish(event)

    def _publish(self, event: RunEvent) -> RunEvent:
        self._sequence = event.sequence
        try:
            self._sink(event)
        except BaseException as exc:
            self._failure = exc
            if not isinstance(exc, Exception):
                raise
            self.require_persistence()
        return event


def _heal_incomplete_jsonl_tail(path: Path) -> None:
    """Discard a crash-cut trailing JSON line before appending, or add a missing newline."""
    if not path.is_file():
        return
    with path.open("r+b") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size == 0:
            return
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return
        handle.seek(0)
        raw = handle.read()
        last_nl = raw.rfind(b"\n")
        tail = raw[last_nl + 1 :]
        if not tail.strip():
            handle.truncate(last_nl + 1)
        else:
            try:
                parsed = json.loads(tail.decode("utf-8"))
            except (UnicodeError, ValueError):
                handle.truncate(last_nl + 1)
            else:
                if isinstance(parsed, dict):
                    handle.seek(size)
                    handle.write(b"\n")
                else:
                    handle.truncate(last_nl + 1)
        handle.flush()
        os.fsync(handle.fileno())


class JsonlEventSink:
    """Appends every `RunEvent` to one file, flushed immediately.

    Flushed per line so another reader can observe emitted events while the run is in flight.
    This legacy sink does not fsync and therefore does not promise power-loss durability or
    protected attempt persistence. `read_events` tolerates a plausibly torn final JSON write,
    but refuses complete corrupt records rather than hiding later progress.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _heal_incomplete_jsonl_tail(path)
        self._handle = path.open("a", encoding="utf-8")

    def __call__(self, event: RunEvent) -> None:
        self._handle.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def read_events(path: Path) -> tuple[RunEvent, ...]:
    """Read valid records, tolerating only a plausibly incomplete final JSON write.

    Raises:
        FileNotFoundError: no run wrote to `path`.
        ValueError: corrupt encoding or record; preserve the original for reconciliation.
    """
    events: list[RunEvent] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                message = (
                    f"Event ledger {path.name} has a corrupt record at line {number}; "
                    "preserve it for reconciliation"
                )
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as exc:
                    # No newline means the iterator reached the currently visible EOF.
                    # Ambiguous syntax remains a refusal, not proof of a truncated write.
                    incomplete = exc.msg.startswith("Unterminated string") or exc.pos >= len(
                        line.rstrip()
                    )
                    if not line.endswith("\n") and incomplete:
                        break
                    raise ValueError(message) from exc
                try:
                    events.append(RunEvent.from_dict(payload))
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(message) from exc
    except UnicodeError as exc:
        raise ValueError(
            f"Event ledger {path.name} has invalid UTF-8; preserve it for reconciliation"
        ) from exc
    return tuple(events)
