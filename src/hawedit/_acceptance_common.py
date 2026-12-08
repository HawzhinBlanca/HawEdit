"""Shared strict JSON, directory-bound, and OpenSSH verification helpers for acceptance modules."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final

from hawedit.atomic_fs import (
    is_reparse_point,
    read_bound_file,
    reject_duplicate_json_keys,
    rename_directory_noreplace,
    strict_json_object,
)

__all__ = [
    "OPENSSH_ARMOR_RE",
    "PLACEHOLDERS",
    "RFC3339_UTC_RE",
    "SHA256_RE",
    "SIGNER_FINGERPRINT_RE",
    "VerifiedSshSignature",
    "assert_directory",
    "bound_directory",
    "discard_private_staging",
    "load_strict_json_file",
    "publish_exact_private_dir",
    "validate_exact_bool",
    "validate_exact_fields",
    "validate_exact_int",
    "validate_one_line",
    "validate_relative_path",
    "validate_sha256_digest",
    "verify_openssh_signature",
]

SHA256_RE: Final = re.compile(r"[0-9a-f]{64}\Z")
RFC3339_UTC_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
SIGNER_FINGERPRINT_RE: Final = re.compile(rb"\bkey (SHA256:[A-Za-z0-9+/=]{20,})\b")
OPENSSH_ARMOR_RE: Final = re.compile(
    r"-----BEGIN SSH SIGNATURE-----\n(?:[A-Za-z0-9+/=]+\n)+-----END SSH SIGNATURE-----\n"
)
PLACEHOLDERS: Final = frozenset(
    {"", "unknown", "tbd", "todo", "none", "n/a", "unrecorded", "placeholder"}
)


def validate_one_line(
    value: object,
    field: str,
    *,
    error_cls: type[Exception],
    allow_placeholder: bool = False,
    maximum: int | None = None,
) -> str:
    """Validate one non-empty trimmed printable single-line string."""
    if not isinstance(value, str):
        raise error_cls(f"{field} must be a string")
    if (
        not value
        or value.strip() != value
        or not value.isprintable()
        or value.splitlines() != [value]
        or (maximum is not None and len(value) > maximum)
    ):
        if maximum is not None:
            raise error_cls(
                f"{field} must be non-empty, trimmed, printable, one line, and at most "
                f"{maximum} characters"
            )
        raise error_cls(f"{field} must be non-empty, trimmed, printable, and one line")
    if not allow_placeholder and value.casefold() in PLACEHOLDERS:
        raise error_cls(f"{field} is placeholder text, not acceptance evidence")
    return value


def validate_exact_bool(value: object, field: str, *, error_cls: type[Exception]) -> bool:
    """Validate an exact JSON boolean (refusing ints)."""
    if type(value) is not bool:
        raise error_cls(f"{field} must be a JSON boolean")
    return value


def validate_exact_int(
    value: object,
    field: str,
    *,
    error_cls: type[Exception],
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    """Validate an exact JSON integer (refusing bools) within optional bounds."""
    if type(value) is not int:
        raise error_cls(f"{field} must be a JSON integer (>= {minimum})")
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is not None:
            raise error_cls(f"{field} must be {minimum}..{maximum}")
        raise error_cls(f"{field} must be an integer >= {minimum}")
    return value


def validate_sha256_digest(value: object, field: str, *, error_cls: type[Exception]) -> str:
    """Validate a lowercase 64-hex SHA-256 digest."""
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise error_cls(f"{field} must be a lowercase SHA-256 digest")
    return value


def validate_exact_fields(
    value: Mapping[str, Any],
    expected: set[str],
    field: str,
    *,
    error_cls: type[Exception],
) -> None:
    """Assert that a JSON object has the exact expected key set."""
    actual = set(value)
    if actual != expected:
        raise error_cls(
            f"{field} fields do not match schema; "
            f"missing={sorted(expected - actual)}, extra={sorted(actual - expected)}"
        )


def validate_relative_path(value: object, field: str, *, error_cls: type[Exception]) -> str:
    """Validate one forward-slash contained relative path without traversal segments."""
    text = validate_one_line(value, field, error_cls=error_cls)
    if "\\" in text:
        raise error_cls(f"{field} must use forward slashes")
    relative = PurePosixPath(text)
    if relative.is_absolute() or any(
        part in {"", ".", ".."} or ":" in part for part in relative.parts
    ):
        raise error_cls(f"{field} must be one contained relative path")
    return text


def load_strict_json_file(
    path: Path,
    label: str,
    *,
    max_bytes: int,
    error_cls: type[Exception],
    read_file: Callable[[Path, str, int | None], bytes] | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Read a bound file and parse it as a duplicate-key-free UTF-8 JSON object."""
    payload = (
        read_file(path, label, max_bytes)
        if read_file is not None
        else read_bound_file(path, label, max_bytes=max_bytes, error_cls=error_cls)
    )
    try:
        value = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=lambda pairs: reject_duplicate_json_keys(pairs, error_cls=error_cls),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise error_cls(f"{label} is not strict UTF-8 JSON: {exc}") from exc
    return strict_json_object(value, label, error_cls=error_cls), payload


def bound_directory(
    path: Path, label: str, *, error_cls: type[Exception]
) -> tuple[Path, tuple[int, int]]:
    """Return ``(abspath, (st_dev, st_ino))`` for a real, non-link directory."""
    absolute = Path(os.path.abspath(path))
    try:
        info = os.lstat(absolute)
    except OSError as exc:
        raise error_cls(f"cannot inspect {label} {absolute}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or is_reparse_point(info):
        raise error_cls(f"{label} must be one real directory: {absolute}")
    return absolute, (info.st_dev, info.st_ino)


def assert_directory(
    path: Path, identity: tuple[int, int], label: str, *, error_cls: type[Exception]
) -> None:
    """Assert that ``path`` still refers to the same real directory inode."""
    _, current = bound_directory(path, label, error_cls=error_cls)
    if current != identity:
        raise error_cls(f"{label} identity changed: {path}")


def discard_private_staging(
    staging: Path,
    identity: tuple[int, int],
    expected: frozenset[str],
    *,
    label: str,
    error_cls: type[Exception],
    assert_dir: Callable[[Path, tuple[int, int], str], None] | None = None,
) -> None:
    """Safely clean up a private staging directory containing only expected regular files."""
    if not os.path.lexists(staging):
        return
    if assert_dir is not None:
        assert_dir(staging, identity, label)
    else:
        assert_directory(staging, identity, label, error_cls=error_cls)
    try:
        children = tuple(staging.iterdir())
        unexpected = sorted(child.name for child in children if child.name not in expected)
        if unexpected:
            raise error_cls(
                "refusing to clean unexpected private evidence: " + ", ".join(unexpected)
            )
        for child in children:
            info = os.lstat(child)
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or is_reparse_point(info)
                or info.st_nlink != 1
            ):
                raise error_cls(f"refusing to clean unsafe evidence file {child}")
            child.unlink()
        staging.rmdir()
    except error_cls:
        raise
    except OSError as exc:
        raise error_cls(f"cannot clean private evidence {staging}: {exc}") from exc


def publish_exact_private_dir(
    output_dir: Path,
    payloads: Mapping[str, bytes],
    expected: frozenset[str],
    *,
    subject: str,
    error_cls: type[Exception],
    create_staging: Callable[[Path, str, str], tuple[Path, tuple[int, int]]],
    write_file: Callable[[Path, bytes], None],
    assert_staging: Callable[[Path, tuple[int, int], str], None],
    rename_dir: Callable[[Path, Path], None] = rename_directory_noreplace,
) -> Path:
    """Stage exact evidence files privately and atomically publish without overwrite."""
    if frozenset(payloads) != expected:
        raise error_cls(f"{subject} evidence is not an exact supported file set")
    destination = Path(os.path.abspath(output_dir))
    parent, parent_identity = bound_directory(
        destination.parent, f"{subject} output parent", error_cls=error_cls
    )
    if os.path.lexists(destination):
        raise error_cls(
            f"refusing to overwrite {subject} evidence: already exists at {destination}"
        )
    staging, staging_identity = create_staging(parent, f".{destination.name}.", ".staging")
    staging_label = f"private {subject}-evidence directory"
    try:
        for name in sorted(expected):
            write_file(staging / name, payloads[name])
        assert_directory(parent, parent_identity, f"{subject} output parent", error_cls=error_cls)
        assert_staging(staging, staging_identity, staging_label)
        if frozenset(path.name for path in staging.iterdir()) != expected:
            raise error_cls(f"private {subject} evidence set changed")
        rename_dir(staging, destination)
        assert_staging(destination, staging_identity, f"published {subject} evidence")
        assert_directory(parent, parent_identity, f"{subject} output parent", error_cls=error_cls)
    except BaseException as primary:
        try:
            discard_private_staging(
                staging,
                staging_identity,
                expected,
                label=staging_label,
                error_cls=error_cls,
                assert_dir=assert_staging,
            )
        except (OSError, error_cls) as cleanup:
            primary.add_note(f"HawEdit {subject}-evidence cleanup also failed: {cleanup}")
        if isinstance(primary, FileExistsError):
            raise error_cls(
                f"refusing to overwrite {subject} evidence at {destination}; another publisher won"
            ) from primary
        if isinstance(primary, OSError):
            raise error_cls(
                f"cannot atomically publish {subject} evidence {destination}: {primary}"
            ) from primary
        raise
    return destination


@dataclass(frozen=True, slots=True)
class VerifiedSshSignature:
    """Digests and signing key identity proved by ``ssh-keygen -Y verify``."""

    document_sha256: str
    signature_sha256: str
    allowed_signers_sha256: str
    key_fingerprint: str | None


def verify_openssh_signature(
    *,
    document_bytes: bytes,
    signature_bytes: bytes,
    allowed_signers_bytes: bytes,
    identity: str,
    namespace: str,
    ssh_keygen: str,
    temp_prefix: str,
    error_cls: type[Exception],
    label: str = "approval signature",
    signature_filename: str = "approval.sig",
    resolve_which: bool = True,
    require_ascii_armor: bool = False,
    verify_temp_unchanged: bool = False,
    require_fingerprint: bool = True,
    fingerprint_pattern: re.Pattern[bytes] = SIGNER_FINGERPRINT_RE,
) -> VerifiedSshSignature:
    """Verify a detached OpenSSH signature against pinned ``allowed_signers`` bytes."""
    if require_ascii_armor:
        try:
            signature_text = signature_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise error_cls(f"{label} is not canonical OpenSSH ASCII") from exc
        if OPENSSH_ARMOR_RE.fullmatch(signature_text) is None:
            raise error_cls(f"{label} is not canonical OpenSSH armor")
    if resolve_which:
        executable = shutil.which(ssh_keygen)
        if executable is None:
            raise error_cls(f"OpenSSH verifier {ssh_keygen!r} is unavailable")
    else:
        executable = ssh_keygen
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as temporary:
        directory = Path(temporary)
        signature_snapshot = directory / signature_filename
        signers_snapshot = directory / "allowed_signers"
        signature_snapshot.write_bytes(signature_bytes)
        signers_snapshot.write_bytes(allowed_signers_bytes)
        try:
            result = subprocess.run(
                [
                    executable,
                    "-Y",
                    "verify",
                    "-f",
                    str(signers_snapshot),
                    "-I",
                    identity,
                    "-n",
                    namespace,
                    "-s",
                    str(signature_snapshot),
                ],
                input=document_bytes,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise error_cls(f"{label} verification failed: {exc}") from exc
        if verify_temp_unchanged:
            sig_after = read_bound_file(
                signature_snapshot, f"private {label}", max_bytes=1024 * 1024, error_cls=error_cls
            )
            signers_after = read_bound_file(
                signers_snapshot,
                "private allowed signers",
                max_bytes=1024 * 1024,
                error_cls=error_cls,
            )
            if sig_after != signature_bytes or signers_after != allowed_signers_bytes:
                raise error_cls(f"private {label} evidence changed during verification")
    if result.returncode != 0:
        raise error_cls(f"{label} verification failed")
    key_fingerprint: str | None = None
    if require_fingerprint:
        output = result.stdout + b"\n" + result.stderr
        if len(output) > 8192:
            raise error_cls("OpenSSH signature-verifier output exceeded 8192 bytes")
        fingerprints = {
            match.group(1).decode("ascii") for match in fingerprint_pattern.finditer(output)
        }
        if len(fingerprints) != 1:
            raise error_cls(
                "OpenSSH signature verification did not identify exactly one signing key"
            )
        key_fingerprint = fingerprints.pop()
    return VerifiedSshSignature(
        document_sha256=hashlib.sha256(document_bytes).hexdigest(),
        signature_sha256=hashlib.sha256(signature_bytes).hexdigest(),
        allowed_signers_sha256=hashlib.sha256(allowed_signers_bytes).hexdigest(),
        key_fingerprint=key_fingerprint,
    )
