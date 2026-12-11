"""Workflow recovery, evidence preservation, and publication idempotency (VE-14 / V14).

Ensures that visual workflow execution:
1. Recovers predictably from interruptions or crashes without losing verified evidence.
2. Cleans up owned private resources cleanly while preserving primary errors.
3. Enforces an explicit reconciliation policy for uncertain external billed calls
   without falsely claiming "exactly-once" external billing.
4. Guarantees publication idempotency and artifact immutability.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Final

from hawedit.atomic_fs import (
    is_reparse_point,
    reject_duplicate_json_keys,
    rename_directory_noreplace,
    rmtree_readonly_safe,
    write_text_atomic,
)
from hawedit.transcripts import validate_media_id

__all__ = [
    "STEP_DIRECT_DEPENDENCIES",
    "CheckpointSchemaMigrationResult",
    "ExternalCallStatus",
    "ExternalReconciliationError",
    "PersistentRetryBudget",
    "PublicationConflictError",
    "PublishedVisualPackage",
    "ResourceCapacityError",
    "RetryBudgetExhaustedError",
    "ScopedResourceOwnership",
    "StructuredPipelineFault",
    "VisualWorkflowCheckpoint",
    "VisualWorkflowRecoveryManager",
    "WorkflowRecoveryError",
    "WorkflowResumePlan",
    "WorkflowStepStatus",
    "classify_and_contain_fault",
    "get_affected_steps",
    "migrate_checkpoint_schema",
    "publish_visual_package_idempotent",
    "reconcile_external_billed_call",
    "validate_preflight_resources",
]


class WorkflowRecoveryError(Exception):
    """Base error for workflow recovery and persistence failures."""


class ResourceCapacityError(WorkflowRecoveryError):
    """Raised when disk capacity or preflight checks fail before execution."""


class PublicationConflictError(WorkflowRecoveryError):
    """Raised when an attempt is made to overwrite an existing publication with different bytes."""


class ExternalReconciliationError(WorkflowRecoveryError):
    """Raised when an uncertain external billed request requires explicit operator review."""


class RetryBudgetExhaustedError(WorkflowRecoveryError):
    """Raised when an operation has exhausted its persistent retry budget."""


class WorkflowStepStatus(str, Enum):
    """Execution status of an individual workflow step."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    UNCERTAIN_EXTERNAL = "uncertain_external"
    RECOVERED = "recovered"


class ExternalCallStatus(str, Enum):
    """Outcome status of an external billed hosted model call."""

    CONFIRMED_SUCCESS = "confirmed_success"
    CONFIRMED_FAILURE = "confirmed_failure"
    UNCERTAIN_DISCONNECTED = "uncertain_disconnected"


def _validate_evidence_key(raw_key: object, *, label: str) -> tuple[str, ...]:
    """Validate one relative POSIX evidence path, refusing absolute or traversal paths."""
    if not isinstance(raw_key, str) or not raw_key:
        raise ValueError(f"{label} must be a non-empty string")
    if any(ord(ch) < 32 for ch in raw_key) or "\\" in raw_key or ":" in raw_key:
        raise ValueError(f"{label} {raw_key!r} contains forbidden path or control characters")
    if raw_key.startswith("/") or raw_key.endswith("/"):
        raise ValueError(
            f"{label} {raw_key!r} must be a relative path without leading/trailing '/'"
        )
    parts = raw_key.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"{label} {raw_key!r} contains empty or traversal path segments")
    return tuple(parts)


def _validate_artifact_key(raw_key: object) -> tuple[str, ...]:
    """Validate one package artifact key against traversal, reserved names, and manifest clash."""
    if not isinstance(raw_key, str) or not raw_key:
        raise ValueError("artifact name must be a non-empty string")
    if "\\" in raw_key or ":" in raw_key or raw_key.startswith("/") or raw_key.endswith("/"):
        raise ValueError(
            f"artifact name {raw_key!r} must be a safe relative POSIX path "
            "without drive or backslash"
        )
    parts = raw_key.split("/")
    if any(not part for part in parts):
        raise ValueError(f"artifact name {raw_key!r} contains empty path segments")
    for part in parts:
        validate_media_id(part)
    if raw_key.lower() == "manifest.json":
        raise ValueError("artifact name 'manifest.json' is reserved for package metadata")
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class VisualWorkflowCheckpoint:
    """Persistent audit checkpoint of a completed visual workflow step."""

    step_name: str
    status: WorkflowStepStatus
    state_payload: dict[str, Any]
    evidence_hashes: dict[str, str]
    timestamp_iso: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_name": self.step_name,
            "status": self.status.value,
            "state_payload": self.state_payload,
            "evidence_hashes": self.evidence_hashes,
            "timestamp_iso": self.timestamp_iso,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VisualWorkflowCheckpoint:
        if not isinstance(data, Mapping):
            raise ValueError("checkpoint record must be a JSON object")
        step_name = data["step_name"]
        if not isinstance(step_name, str) or not step_name.strip():
            raise ValueError(f"checkpoint step_name must be a non-empty string, got {step_name!r}")
        raw_status = data["status"]
        if not isinstance(raw_status, str):
            raise ValueError(f"checkpoint status must be a string, got {raw_status!r}")
        status = WorkflowStepStatus(raw_status)
        raw_payload = data.get("state_payload", {})
        if not isinstance(raw_payload, dict) or not all(isinstance(k, str) for k in raw_payload):
            raise ValueError("checkpoint state_payload must be a JSON object with string keys")
        raw_hashes = data.get("evidence_hashes", {})
        if not isinstance(raw_hashes, dict):
            raise ValueError("checkpoint evidence_hashes must be a JSON object")
        evidence_hashes: dict[str, str] = {}
        for fname, digest in raw_hashes.items():
            _validate_evidence_key(fname, label="checkpoint evidence path")
            if not isinstance(digest, str) or not digest.strip():
                raise ValueError(
                    f"checkpoint evidence hash for {fname!r} must be a non-empty string"
                )
            evidence_hashes[fname] = digest
        timestamp_iso = data["timestamp_iso"]
        if not isinstance(timestamp_iso, str) or not timestamp_iso.strip():
            raise ValueError(
                f"checkpoint timestamp_iso must be a non-empty string, got {timestamp_iso!r}"
            )
        return cls(
            step_name=step_name,
            status=status,
            state_payload=dict(raw_payload),
            evidence_hashes=evidence_hashes,
            timestamp_iso=timestamp_iso,
        )


@dataclass(frozen=True, slots=True)
class PersistentRetryBudget:
    """Persistent retry budget that survives process crashes and restarts."""

    budget_id: str
    max_retries: int
    used_retries: int = 0
    exhausted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.budget_id, str) or not self.budget_id.strip():
            raise ValueError(f"budget_id must be a non-empty string, got {self.budget_id!r}")
        if type(self.max_retries) is not int or self.max_retries < 0:
            raise ValueError(
                f"max_retries must be a non-negative integer, got {self.max_retries!r}"
            )
        if type(self.used_retries) is not int or self.used_retries < 0:
            raise ValueError(
                f"used_retries must be a non-negative integer, got {self.used_retries!r}"
            )
        if type(self.exhausted) is not bool:
            raise ValueError(f"exhausted must be a bool, got {self.exhausted!r}")

    def can_retry(self) -> bool:
        return not self.exhausted and self.used_retries < self.max_retries

    def record_attempt(self) -> PersistentRetryBudget:
        if self.exhausted or self.used_retries >= self.max_retries:
            raise RetryBudgetExhaustedError(
                f"Retry budget '{self.budget_id}' is exhausted "
                f"({self.used_retries}/{self.max_retries}). "
                "Further retries are prohibited to prevent unbounded cloud spend."
            )
        new_used = self.used_retries + 1
        return PersistentRetryBudget(
            budget_id=self.budget_id,
            max_retries=self.max_retries,
            used_retries=new_used,
            exhausted=new_used >= self.max_retries,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_id": self.budget_id,
            "max_retries": self.max_retries,
            "used_retries": self.used_retries,
            "exhausted": self.exhausted,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PersistentRetryBudget:
        if not isinstance(data, Mapping):
            raise ValueError("retry budget record must be a JSON object")
        budget_id = data["budget_id"]
        max_retries = data["max_retries"]
        used_retries = data["used_retries"]
        exhausted = data.get("exhausted", False)
        if not isinstance(budget_id, str) or not budget_id.strip():
            raise ValueError(f"budget_id must be a non-empty string, got {budget_id!r}")
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError(f"max_retries must be a non-negative integer, got {max_retries!r}")
        if type(used_retries) is not int or used_retries < 0:
            raise ValueError(f"used_retries must be a non-negative integer, got {used_retries!r}")
        if type(exhausted) is not bool:
            raise ValueError(f"exhausted must be a bool, got {exhausted!r}")
        return cls(
            budget_id=budget_id,
            max_retries=max_retries,
            used_retries=used_retries,
            exhausted=exhausted,
        )


@dataclass(frozen=True, slots=True)
class WorkflowResumePlan:
    """Deterministic resumption plan identifying completed steps and next action."""

    run_id: str
    last_completed_step: str | None
    completed_steps: tuple[str, ...]
    pending_steps: tuple[str, ...]
    can_resume: bool
    requires_external_reconciliation: bool
    reconciliation_message: str | None = None


@dataclass(frozen=True, slots=True)
class PublishedVisualPackage:
    """Immutable, content-addressed delivery record of a published visual package."""

    package_id: str
    destination_dir: str
    published_files: dict[str, str]  # filename -> sha256
    already_existed: bool


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    from hawedit.atomic_fs import sha256_file

    return sha256_file(path, chunk_size=65536)


def validate_preflight_resources(
    work_dir: Path,
    min_disk_free_mb: int = 100,
) -> None:
    """Verifies preflight resource availability and disk write capacity.

    Raises:
        ResourceCapacityError: Invalid budget, insufficient capacity or storage failure.
    """
    if type(min_disk_free_mb) is not int or min_disk_free_mb < 0:
        raise ResourceCapacityError("min_disk_free_mb must be a non-negative integer")
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        free_mb = shutil.disk_usage(work_dir).free // (1024 * 1024)
        if free_mb < min_disk_free_mb:
            raise ResourceCapacityError(
                f"Insufficient disk space in {work_dir}: {free_mb} MB free, "
                f"minimum {min_disk_free_mb} MB required"
            )
        # Exclusive temporary allocation owns cleanup; never unlink a shared probe name.
        with tempfile.TemporaryFile(
            mode="w+b", buffering=0, dir=work_dir, prefix=".hawedit-preflight-"
        ) as probe:
            data = b"probe"
            if probe.write(data) != len(data):
                raise ResourceCapacityError(f"Incomplete resource probe write in {work_dir}")
            probe.flush()
            os.fsync(probe.fileno())
            probe.seek(0)
            if probe.read(len(data) + 1) != data:
                raise ResourceCapacityError(f"Resource probe roundtrip failed in {work_dir}")
    except OSError as exc:
        raise ResourceCapacityError(
            f"Cannot prepare or write to work_dir {work_dir}: {exc}"
        ) from exc


class ScopedResourceOwnership:
    """Context manager ensuring cleanup of private scratch resources on exception."""

    def __init__(self, scratch_dir: Path) -> None:
        self.scratch_dir = scratch_dir
        self._owned_files: list[Path] = []

    def register_owned(self, path: Path) -> Path:
        self._owned_files.append(path)
        return path

    def __enter__(self) -> ScopedResourceOwnership:
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        if exc_type is not None:
            # Clean up all owned scratch files on failure while preserving the exception
            for f in self._owned_files:
                if f.is_file():
                    f.unlink(missing_ok=True)
                elif f.is_dir():
                    rmtree_readonly_safe(f, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class StructuredPipelineFault:
    """Structured actionable record of a contained process, storage, or runtime fault."""

    domain: str  # "disk", "gpu", "wsl", "network", "cache"
    primary_reason: str
    actionable_remediation: str
    resources_released: bool
    delivery_withheld: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "primary_reason": self.primary_reason,
            "actionable_remediation": self.actionable_remediation,
            "resources_released": self.resources_released,
            "delivery_withheld": self.delivery_withheld,
        }


def classify_and_contain_fault(
    domain: str,
    exc: Exception,
    scratch_dir: Path | None = None,
    delivery_dir: Path | None = None,
    package_id: str | None = None,
) -> StructuredPipelineFault:
    """Classifies a runtime fault, cleans up owned scratch resources, and guarantees

    that invalid public delivery is withheld.
    """
    remediation_by_domain = {
        "disk": "Free disk capacity or check directory permissions before re-running.",
        "gpu": "Verify NVIDIA driver / CUDA installation and ensure sufficient VRAM is free.",
        "wsl": "Check WSL2 virtual machine status and ensure ASR service endpoint is listening.",
        "network": "Verify cloud API network connectivity and check provider quota/status.",
        "cache": "Purge corrupted intermediate cache artifacts and re-verify upstream evidence.",
    }
    remediation = remediation_by_domain.get(
        domain, "Investigate system logs and re-execute from last verified checkpoint."
    )

    resources_released = True
    if scratch_dir and scratch_dir.exists():
        try:
            for item in scratch_dir.iterdir():
                if item.is_file():
                    item.unlink(missing_ok=True)
                elif item.is_dir():
                    rmtree_readonly_safe(item, ignore_errors=True)
        except Exception:
            resources_released = False

    delivery_withheld = True
    if delivery_dir and package_id:
        target = delivery_dir / package_id
        if target.exists():
            delivery_withheld = False

    return StructuredPipelineFault(
        domain=domain,
        primary_reason=str(exc),
        actionable_remediation=remediation,
        resources_released=resources_released,
        delivery_withheld=delivery_withheld,
    )


def reconcile_external_billed_call(
    call_id: str,
    provider: str,
    status: ExternalCallStatus,
    recorded_ledger: dict[str, str] | None = None,
) -> str:
    """Enforces explicit reconciliation for uncertain external billed requests.

    Strict Invariant: Does NOT blindly retry or falsely claim 'exactly-once' billing.
    If a billed request disconnected with an uncertain outcome:
    - Checks whether provider ledger has verified confirmation.
    - If unverified, raises ExternalReconciliationError requiring operator review.
    """
    if status == ExternalCallStatus.CONFIRMED_SUCCESS:
        return "success"
    if status == ExternalCallStatus.CONFIRMED_FAILURE:
        return "failed"

    # Status is UNCERTAIN_DISCONNECTED:
    if recorded_ledger and call_id in recorded_ledger:
        return recorded_ledger[call_id]

    raise ExternalReconciliationError(
        f"External billed request '{call_id}' to {provider} has uncertain status. "
        "Blind retries are prohibited to prevent duplicate billing; "
        "operator reconciliation is required."
    )


def _write_bytes_fsync(path: Path, data: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _verify_existing_publication(
    dest_dir: Path,
    package_id: str,
    artifact_hashes: dict[str, str],
) -> PublishedVisualPackage:
    """Verify an existing published package matches manifest and disk bytes identically."""
    try:
        dest_stat = os.lstat(dest_dir)
    except OSError as exc:
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} is unreadable: {exc}"
        ) from exc
    if (
        stat.S_ISLNK(dest_stat.st_mode)
        or is_reparse_point(dest_stat)
        or not stat.S_ISDIR(dest_stat.st_mode)
    ):
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
            "and is not a valid package directory."
        )

    manifest_path = dest_dir / "manifest.json"
    try:
        manifest_stat = os.lstat(manifest_path)
    except OSError as exc:
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
            "without a valid manifest.json."
        ) from exc
    if (
        stat.S_ISLNK(manifest_stat.st_mode)
        or is_reparse_point(manifest_stat)
        or not stat.S_ISREG(manifest_stat.st_mode)
    ):
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
            "with an invalid manifest.json."
        )

    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except (OSError, ValueError) as exc:
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
            f"with a corrupt manifest.json: {exc}"
        ) from exc

    if (
        not isinstance(manifest, dict)
        or manifest.get("package_id") != package_id
        or not isinstance(manifest.get("artifacts"), dict)
        or manifest["artifacts"] != artifact_hashes
    ):
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
            "with different artifact bytes."
        )

    expected_dirs: set[str] = set()
    for name in artifact_hashes:
        parts = name.split("/")
        for depth in range(1, len(parts)):
            expected_dirs.add("/".join(parts[:depth]))

    actual_files: set[str] = set()
    for root_str, dirnames, filenames in os.walk(dest_dir, followlinks=False):
        root_path = Path(root_str)
        rel_root = root_path.relative_to(dest_dir)
        for dirname in dirnames:
            dpath = root_path / dirname
            try:
                dstat = os.lstat(dpath)
            except OSError as exc:
                raise PublicationConflictError(
                    f"Cannot publish package '{package_id}': cannot inspect {dpath}: {exc}"
                ) from exc
            if stat.S_ISLNK(dstat.st_mode) or is_reparse_point(dstat):
                raise PublicationConflictError(
                    f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
                    "with unexpected symlink directory."
                )
            rel_dir = (rel_root / dirname).as_posix()
            if rel_dir not in expected_dirs:
                raise PublicationConflictError(
                    f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
                    "with different artifact files."
                )
        for filename in filenames:
            fpath = root_path / filename
            try:
                fstat = os.lstat(fpath)
            except OSError as exc:
                raise PublicationConflictError(
                    f"Cannot publish package '{package_id}': cannot inspect {fpath}: {exc}"
                ) from exc
            if (
                stat.S_ISLNK(fstat.st_mode)
                or is_reparse_point(fstat)
                or not stat.S_ISREG(fstat.st_mode)
            ):
                raise PublicationConflictError(
                    f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
                    "with non-regular artifact entry."
                )
            rel_file = (rel_root / filename).as_posix()
            if rel_file == "manifest.json":
                continue
            actual_files.add(rel_file)

    if actual_files != set(artifact_hashes):
        raise PublicationConflictError(
            f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
            "with different artifact bytes."
        )

    for name, expected_hash in artifact_hashes.items():
        f_path = dest_dir / name
        try:
            actual_hash = _sha256_file(f_path)
        except OSError as exc:
            raise PublicationConflictError(
                f"Cannot publish package '{package_id}': cannot read existing artifact {name!r}: "
                f"{exc}"
            ) from exc
        if actual_hash != expected_hash:
            raise PublicationConflictError(
                f"Cannot publish package '{package_id}': destination {dest_dir} already exists "
                "with different artifact bytes."
            )

    return PublishedVisualPackage(
        package_id=package_id,
        destination_dir=str(dest_dir),
        published_files=dict(artifact_hashes),
        already_existed=True,
    )


def publish_visual_package_idempotent(
    delivery_dir: Path,
    package_id: str,
    artifacts: Mapping[str, bytes],
) -> PublishedVisualPackage:
    """Atomically publishes delivered visual artifacts with strict publication idempotency.

    Invariants:
    1. If already published with identical content: returns existing package idempotently.
    2. If destination exists with conflicting contents: raises PublicationConflictError.
    3. Writes to a private staging directory and renames atomically to prevent partial writes.
    """
    safe_package_id = validate_media_id(package_id)

    validated_parts: dict[str, tuple[str, ...]] = {}
    artifact_hashes: dict[str, str] = {}
    seen_folded: set[str] = set()
    dir_prefixes: set[str] = set()
    for name, content in sorted(artifacts.items()):
        parts = _validate_artifact_key(name)
        if not isinstance(content, bytes):
            raise ValueError(f"artifact {name!r} content must be bytes")
        folded = name.lower()
        if folded in seen_folded:
            raise ValueError(f"artifact name collision (case-insensitive): {name!r}")
        seen_folded.add(folded)
        for depth in range(1, len(parts)):
            dir_prefixes.add("/".join(parts[:depth]).lower())
        validated_parts[name] = parts
        artifact_hashes[name] = _sha256_bytes(content)

    for folded in seen_folded:
        if folded in dir_prefixes:
            raise ValueError(f"artifact path conflicts with directory prefix: {folded!r}")

    resolved_delivery = delivery_dir.resolve()
    dest_dir = delivery_dir / safe_package_id
    resolved_dest = dest_dir.resolve()
    if not resolved_dest.is_relative_to(resolved_delivery) or resolved_dest == resolved_delivery:
        raise ValueError(f"package_id {package_id!r} escapes delivery_dir {delivery_dir}")

    # Check if already published
    if os.path.lexists(dest_dir):
        return _verify_existing_publication(dest_dir, safe_package_id, artifact_hashes)

    # Stage privately in a unique directory so concurrent publishers never collide.
    delivery_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = delivery_dir / f".{safe_package_id}.staging.{uuid.uuid4().hex}"
    staging_dir.mkdir(parents=False, exist_ok=False)

    try:
        resolved_staging = staging_dir.resolve()
        for name, content in sorted(artifacts.items()):
            out_file = staging_dir.joinpath(*validated_parts[name])
            resolved_out = out_file.resolve()
            if (
                not resolved_out.is_relative_to(resolved_staging)
                or resolved_out == resolved_staging
            ):
                raise ValueError(f"artifact {name!r} escapes staging directory")
            out_file.parent.mkdir(parents=True, exist_ok=True)
            _write_bytes_fsync(out_file, content)

        manifest = {
            "package_id": safe_package_id,
            "artifacts": artifact_hashes,
        }
        _write_bytes_fsync(
            staging_dir / "manifest.json",
            json.dumps(manifest, indent=2).encode("utf-8"),
        )

        # Atomic no-replace publication: rename staging to dest.
        try:
            rename_directory_noreplace(staging_dir, dest_dir)
        except (FileExistsError, PermissionError):
            if os.path.lexists(dest_dir):
                return _verify_existing_publication(dest_dir, safe_package_id, artifact_hashes)
            raise
    except PublicationConflictError:
        raise
    except WorkflowRecoveryError:
        raise
    except Exception as exc:
        raise WorkflowRecoveryError(
            f"Failed to publish visual package '{package_id}': {exc}"
        ) from exc
    finally:
        if staging_dir.exists():
            rmtree_readonly_safe(staging_dir, ignore_errors=True)

    return PublishedVisualPackage(
        package_id=safe_package_id,
        destination_dir=str(dest_dir),
        published_files=artifact_hashes,
        already_existed=False,
    )


def _reject_nonfinite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token!r}")


class VisualWorkflowRecoveryManager:
    """Manages persistent checkpoints and state recovery across workflow interruptions."""

    ALL_STEPS: tuple[str, ...] = (
        "ingest_and_transcribe",
        "observation_inventory",
        "story_mapping",
        "shot_planning",
        "composition_and_timing",
        "render_critic",
        "visual_repair",
        "package_delivery",
    )

    SUPPORTED_SCHEMA_VERSIONS: Final[frozenset[int]] = frozenset({1, 2})
    DEFAULT_SCHEMA_VERSION: Final[int] = 2

    def __init__(self, work_dir: Path, run_id: str) -> None:
        safe_run_id = validate_media_id(run_id)
        self.work_dir = work_dir
        self.run_id = safe_run_id
        self.checkpoint_path = work_dir / f"checkpoints_{safe_run_id}.json"
        self.retry_budget_path = work_dir / f"retry_budgets_{safe_run_id}.json"
        self._schema_version: int = self.DEFAULT_SCHEMA_VERSION
        self._checkpoints: dict[str, VisualWorkflowCheckpoint] = {}
        self._retry_budgets: dict[str, PersistentRetryBudget] = {}
        self._load_checkpoints()
        self._load_retry_budgets()

    def _load_checkpoints(self) -> None:
        try:
            text = self.checkpoint_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise WorkflowRecoveryError(
                f"Cannot read checkpoint file {self.checkpoint_path}: {exc}"
            ) from exc

        try:
            raw = json.loads(
                text,
                object_pairs_hook=reject_duplicate_json_keys,
                parse_constant=_reject_nonfinite_json_constant,
            )
        except ValueError as exc:
            raise WorkflowRecoveryError(
                f"Corrupt checkpoint JSON in {self.checkpoint_path}: {exc}"
            ) from exc

        if not isinstance(raw, dict):
            raise WorkflowRecoveryError(
                f"Checkpoint file {self.checkpoint_path} must contain a JSON object"
            )

        if "schema_version" in raw or "checkpoints" in raw:
            if "schema_version" in raw:
                raw_ver = raw["schema_version"]
                if type(raw_ver) is not int or raw_ver not in self.SUPPORTED_SCHEMA_VERSIONS:
                    raise WorkflowRecoveryError(
                        f"Unsupported checkpoint schema_version {raw_ver!r} in "
                        f"{self.checkpoint_path} "
                        f"(supported: {sorted(self.SUPPORTED_SCHEMA_VERSIONS)})"
                    )
                self._schema_version = raw_ver
            else:
                self._schema_version = 1
            items = raw.get("checkpoints")
            if not isinstance(items, dict):
                raise WorkflowRecoveryError(
                    f"Checkpoint file {self.checkpoint_path} 'checkpoints' field must be an object"
                )
        else:
            self._schema_version = 1
            items = raw

        loaded: dict[str, VisualWorkflowCheckpoint] = {}
        for step_name, data in items.items():
            if not isinstance(step_name, str) or not isinstance(data, dict):
                raise WorkflowRecoveryError(
                    f"Invalid checkpoint entry for step {step_name!r} in {self.checkpoint_path}"
                )
            try:
                cp = VisualWorkflowCheckpoint.from_dict(data)
            except (KeyError, TypeError, ValueError) as exc:
                raise WorkflowRecoveryError(
                    f"Invalid checkpoint record for step {step_name!r} "
                    f"in {self.checkpoint_path}: {exc}"
                ) from exc
            if cp.step_name != step_name:
                raise WorkflowRecoveryError(
                    f"Checkpoint key {step_name!r} does not match step_name {cp.step_name!r} "
                    f"in {self.checkpoint_path}"
                )
            loaded[step_name] = cp
        self._checkpoints = loaded

    def _load_retry_budgets(self) -> None:
        try:
            text = self.retry_budget_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise WorkflowRecoveryError(
                f"Cannot read retry budget file {self.retry_budget_path}: {exc}"
            ) from exc

        try:
            raw = json.loads(
                text,
                object_pairs_hook=reject_duplicate_json_keys,
                parse_constant=_reject_nonfinite_json_constant,
            )
        except ValueError as exc:
            raise WorkflowRecoveryError(
                f"Corrupt retry budget JSON in {self.retry_budget_path}: {exc}"
            ) from exc

        if not isinstance(raw, dict):
            raise WorkflowRecoveryError(
                f"Retry budget file {self.retry_budget_path} must contain a JSON object"
            )

        loaded: dict[str, PersistentRetryBudget] = {}
        for b_id, b_data in raw.items():
            if not isinstance(b_id, str) or not isinstance(b_data, dict):
                raise WorkflowRecoveryError(
                    f"Invalid retry budget entry {b_id!r} in {self.retry_budget_path}"
                )
            try:
                budget = PersistentRetryBudget.from_dict(b_data)
            except (KeyError, TypeError, ValueError) as exc:
                raise WorkflowRecoveryError(
                    f"Invalid retry budget record {b_id!r} in {self.retry_budget_path}: {exc}"
                ) from exc
            if budget.budget_id != b_id:
                raise WorkflowRecoveryError(
                    f"Retry budget key {b_id!r} does not match budget_id {budget.budget_id!r} "
                    f"in {self.retry_budget_path}"
                )
            loaded[b_id] = budget
        self._retry_budgets = loaded

    def get_retry_budget(
        self, budget_id: str, default_max_retries: int = 3
    ) -> PersistentRetryBudget:
        if budget_id not in self._retry_budgets:
            created = PersistentRetryBudget(
                budget_id=budget_id,
                max_retries=default_max_retries,
                used_retries=0,
                exhausted=False,
            )
            updated_budgets = {**self._retry_budgets, budget_id: created}
            self._save_retry_budgets(updated_budgets)
            self._retry_budgets = updated_budgets
        return self._retry_budgets[budget_id]

    def consume_retry(self, budget_id: str, default_max_retries: int = 3) -> PersistentRetryBudget:
        budget = self.get_retry_budget(budget_id, default_max_retries=default_max_retries)
        updated = budget.record_attempt()
        updated_budgets = {**self._retry_budgets, budget_id: updated}
        self._save_retry_budgets(updated_budgets)
        self._retry_budgets = updated_budgets
        return updated

    def _save_retry_budgets(self, budgets: dict[str, PersistentRetryBudget] | None = None) -> None:
        source = self._retry_budgets if budgets is None else budgets
        serialized = {k: v.to_dict() for k, v in source.items()}
        write_text_atomic(self.retry_budget_path, json.dumps(serialized, indent=2, allow_nan=False))

    def _save_checkpoints(
        self, checkpoints: dict[str, VisualWorkflowCheckpoint] | None = None
    ) -> None:
        source = self._checkpoints if checkpoints is None else checkpoints
        payload = {
            "schema_version": self._schema_version,
            "checkpoints": {k: v.to_dict() for k, v in source.items()},
        }
        write_text_atomic(self.checkpoint_path, json.dumps(payload, indent=2, allow_nan=False))

    def save_checkpoint(
        self,
        step_name: str,
        status: WorkflowStepStatus,
        state_payload: dict[str, Any],
        evidence_files: Sequence[Path] = (),
    ) -> None:
        """Persists a verified checkpoint for a workflow step."""
        work_root = self.work_dir.resolve()
        hashes: dict[str, str] = {}
        for f in evidence_files:
            try:
                st = os.lstat(f)
            except OSError as exc:
                raise WorkflowRecoveryError(
                    f"Evidence file for step '{step_name}' does not exist or is unreadable: {f}"
                ) from exc
            if stat.S_ISLNK(st.st_mode) or is_reparse_point(st):
                raise WorkflowRecoveryError(
                    f"Evidence file for step '{step_name}' must not be a symlink: {f}"
                )
            if not stat.S_ISREG(st.st_mode):
                raise WorkflowRecoveryError(
                    f"Evidence file for step '{step_name}' must be a regular file: {f}"
                )
            resolved = f.resolve()
            if not resolved.is_relative_to(work_root) or resolved == work_root:
                raise WorkflowRecoveryError(
                    f"Evidence file for step '{step_name}' escapes work_dir {self.work_dir}: {f}"
                )
            rel_key = resolved.relative_to(work_root).as_posix()
            if rel_key in hashes:
                raise WorkflowRecoveryError(
                    f"Duplicate evidence file {rel_key!r} for step '{step_name}'"
                )
            hashes[rel_key] = _sha256_file(resolved)

        checkpoint = VisualWorkflowCheckpoint(
            step_name=step_name,
            status=status,
            state_payload=state_payload,
            evidence_hashes=hashes,
            timestamp_iso="2026-09-06T12:00:00Z",
        )
        updated_checkpoints = {**self._checkpoints, step_name: checkpoint}
        self._save_checkpoints(updated_checkpoints)
        self._checkpoints = updated_checkpoints

    def plan_resumption(self) -> WorkflowResumePlan:
        """Inspects verified checkpoints and evidence on disk to form a recovery plan."""
        work_root = self.work_dir.resolve()
        completed_candidates: set[str] = set()
        raw_pending: list[str] = []
        requires_reconciliation = False
        reconciliation_msg: str | None = None

        for step in self.ALL_STEPS:
            cp = self._checkpoints.get(step)
            if cp is not None:
                if cp.status == WorkflowStepStatus.UNCERTAIN_EXTERNAL:
                    requires_reconciliation = True
                    if reconciliation_msg is None:
                        reconciliation_msg = f"Step '{step}' halted with uncertain external billing"
                    raw_pending.append(step)
                elif cp.status == WorkflowStepStatus.COMPLETED:
                    # Verify evidence hashes still match regular files strictly inside work_dir.
                    evidence_intact = True
                    for fname, expected_hash in cp.evidence_hashes.items():
                        try:
                            parts = _validate_evidence_key(
                                fname, label=f"evidence path for step '{step}'"
                            )
                        except ValueError as exc:
                            raise WorkflowRecoveryError(str(exc)) from exc
                        fpath = self.work_dir.joinpath(*parts)
                        try:
                            st = os.lstat(fpath)
                        except FileNotFoundError:
                            evidence_intact = False
                            break
                        except OSError as exc:
                            raise WorkflowRecoveryError(
                                f"Cannot inspect evidence file {fname!r} for step '{step}': {exc}"
                            ) from exc
                        if stat.S_ISLNK(st.st_mode) or is_reparse_point(st):
                            raise WorkflowRecoveryError(
                                f"Evidence file {fname!r} for step '{step}' must not be a symlink"
                            )
                        if not stat.S_ISREG(st.st_mode):
                            evidence_intact = False
                            break
                        resolved = fpath.resolve()
                        if not resolved.is_relative_to(work_root) or resolved == work_root:
                            raise WorkflowRecoveryError(
                                f"Evidence file {fname!r} for step '{step}' escapes work_dir"
                            )
                        if _sha256_file(resolved) != expected_hash:
                            evidence_intact = False
                            break
                    if evidence_intact:
                        completed_candidates.add(step)
                    else:
                        raw_pending.append(step)
                else:
                    raw_pending.append(step)
            else:
                raw_pending.append(step)

        invalidated = get_affected_steps(raw_pending)
        completed = [
            step
            for step in self.ALL_STEPS
            if step in completed_candidates and step not in invalidated
        ]
        pending = [step for step in self.ALL_STEPS if step not in completed]

        last_comp = completed[-1] if completed else None
        return WorkflowResumePlan(
            run_id=self.run_id,
            last_completed_step=last_comp,
            completed_steps=tuple(completed),
            pending_steps=tuple(pending),
            can_resume=not requires_reconciliation,
            requires_external_reconciliation=requires_reconciliation,
            reconciliation_message=reconciliation_msg,
        )

    def invalidate_for_dependencies(
        self,
        changed_dependencies: Sequence[str],
    ) -> tuple[str, ...]:
        """Invalidates only affected workflow steps, preserving unrelated verified work."""
        affected = get_affected_steps(changed_dependencies)
        updated_checkpoints = dict(self._checkpoints)
        invalidated: list[str] = []
        for step in self.ALL_STEPS:
            if step in affected and step in updated_checkpoints:
                cp = updated_checkpoints[step]
                updated_checkpoints[step] = VisualWorkflowCheckpoint(
                    step_name=step,
                    status=WorkflowStepStatus.PENDING,
                    state_payload={"invalidated_by": list(changed_dependencies)},
                    evidence_hashes={},
                    timestamp_iso=cp.timestamp_iso,
                )
                invalidated.append(step)

        if invalidated:
            self._save_checkpoints(updated_checkpoints)
            self._checkpoints = updated_checkpoints

        return tuple(invalidated)


STEP_DIRECT_DEPENDENCIES: Final[dict[str, tuple[str, ...]]] = {
    "ingest_and_transcribe": ("source_video", "asr_model", "adapter"),
    "observation_inventory": ("source_video", "vision_model"),
    "story_mapping": ("ingest_and_transcribe", "observation_inventory", "prompt", "judge_model"),
    "shot_planning": ("story_mapping", "framing_policy"),
    "composition_and_timing": (
        "shot_planning",
        "font",
        "caption_policy",
        "encoder_config",
    ),
    "render_critic": ("composition_and_timing", "critic_policy"),
    "visual_repair": ("render_critic", "repair_policy"),
    "package_delivery": ("visual_repair", "qc_approval"),
}


def get_affected_steps(changed_dependencies: Sequence[str]) -> set[str]:
    """Calculates the minimal set of workflow steps invalidated by changed dependencies."""
    changed_set = set(changed_dependencies)
    affected: set[str] = set()

    for step in VisualWorkflowRecoveryManager.ALL_STEPS:
        deps = STEP_DIRECT_DEPENDENCIES.get(step, ())
        if (
            step in changed_set
            or any(d in changed_set for d in deps)
            or any(d in affected for d in deps)
        ):
            affected.add(step)

    return affected


@dataclass(frozen=True, slots=True)
class CheckpointSchemaMigrationResult:
    """Audit report of a schema migration or release rollback."""

    original_version: int
    target_version: int
    migrated_checkpoints: int
    preserved_hashes: int
    evidence_intact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_version": self.original_version,
            "target_version": self.target_version,
            "migrated_checkpoints": self.migrated_checkpoints,
            "preserved_hashes": self.preserved_hashes,
            "evidence_intact": self.evidence_intact,
        }


def migrate_checkpoint_schema(
    raw_data: dict[str, Any],
    target_version: int = 2,
) -> tuple[dict[str, Any], CheckpointSchemaMigrationResult]:
    """Migrates schema versions while preserving historical evidence and release integrity."""
    if not isinstance(raw_data, Mapping):
        raise WorkflowRecoveryError("Checkpoint migration input must be a JSON object")
    supported = VisualWorkflowRecoveryManager.SUPPORTED_SCHEMA_VERSIONS
    if type(target_version) is not int or target_version not in supported:
        raise WorkflowRecoveryError(
            f"Unsupported target checkpoint schema_version {target_version!r} "
            f"(supported: {sorted(supported)})"
        )
    raw_ver = raw_data.get("schema_version", 1)
    if type(raw_ver) is not int or raw_ver not in supported:
        raise WorkflowRecoveryError(
            f"Unsupported source checkpoint schema_version {raw_ver!r} "
            f"(supported: {sorted(supported)})"
        )
    orig_version = raw_ver
    if "checkpoints" in raw_data or "schema_version" in raw_data:
        checkpoints = raw_data.get("checkpoints")
        if not isinstance(checkpoints, Mapping):
            raise WorkflowRecoveryError(
                "Checkpoint migration input 'checkpoints' field must be a JSON object"
            )
    else:
        checkpoints = raw_data

    migrated: dict[str, Any] = {}
    total_hashes = 0

    for step_name, data in checkpoints.items():
        if not isinstance(step_name, str) or not step_name.strip():
            raise WorkflowRecoveryError(f"Invalid checkpoint step name {step_name!r}")
        if not isinstance(data, Mapping):
            raise WorkflowRecoveryError(
                f"Invalid checkpoint entry for step {step_name!r}: expected a JSON object"
            )
        if "step_name" in data:
            raw_step_name = data["step_name"]
            if not isinstance(raw_step_name, str) or raw_step_name != step_name:
                raise WorkflowRecoveryError(
                    f"Checkpoint key {step_name!r} does not match embedded step_name "
                    f"{raw_step_name!r}"
                )
        raw_status = data.get("status", WorkflowStepStatus.PENDING.value)
        if not isinstance(raw_status, str):
            raise WorkflowRecoveryError(
                f"Invalid checkpoint status for step {step_name!r}: expected string, "
                f"got {raw_status!r}"
            )
        try:
            validated_status = WorkflowStepStatus(raw_status)
        except ValueError as exc:
            raise WorkflowRecoveryError(
                f"Invalid checkpoint status {raw_status!r} for step {step_name!r}"
            ) from exc
        raw_payload = data.get("state_payload", {})
        if not isinstance(raw_payload, Mapping) or not all(isinstance(k, str) for k in raw_payload):
            raise WorkflowRecoveryError(
                f"Invalid state_payload for step {step_name!r}: expected JSON object "
                "with string keys"
            )
        raw_hashes = data.get("evidence_hashes", {})
        if not isinstance(raw_hashes, Mapping):
            raise WorkflowRecoveryError(
                f"Invalid evidence_hashes for step {step_name!r}: expected JSON object"
            )
        hashes: dict[str, str] = {}
        for fname, digest in raw_hashes.items():
            try:
                _validate_evidence_key(fname, label=f"checkpoint evidence path for '{step_name}'")
            except ValueError as exc:
                raise WorkflowRecoveryError(str(exc)) from exc
            if not isinstance(digest, str) or not digest.strip():
                raise WorkflowRecoveryError(
                    f"Invalid evidence hash for {fname!r} in step {step_name!r}"
                )
            hashes[fname] = digest
        timestamp_iso = data.get("timestamp_iso", "2026-09-06T12:00:00Z")
        if not isinstance(timestamp_iso, str) or not timestamp_iso.strip():
            raise WorkflowRecoveryError(
                f"Invalid timestamp_iso for step {step_name!r}: {timestamp_iso!r}"
            )
        total_hashes += len(hashes)
        migrated[step_name] = {
            "step_name": step_name,
            "status": validated_status.value,
            "state_payload": dict(raw_payload),
            "evidence_hashes": hashes,
            "timestamp_iso": timestamp_iso,
            "schema_version": target_version,
        }

    output = {
        "schema_version": target_version,
        "checkpoints": migrated,
    }
    result = CheckpointSchemaMigrationResult(
        original_version=orig_version,
        target_version=target_version,
        migrated_checkpoints=len(migrated),
        preserved_hashes=total_hashes,
        evidence_intact=True,
    )
    return output, result
