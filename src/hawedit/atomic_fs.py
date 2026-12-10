"""Small cross-platform filesystem publication primitives.

The standard :func:`os.rename` call is no-replace on Windows, but on POSIX it can replace an
empty destination directory.  Publication code that checks for a destination and then calls
``os.rename`` therefore has a race.  This module exposes the native atomic no-replace operation
without silently falling back to that unsafe sequence.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib
import json
import os
import random
import shutil
import stat
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Final

__all__ = [
    "cached_file_sha256",
    "canonical_json_bytes",
    "exclusive_file_lock",
    "file_identity",
    "is_reparse_point",
    "is_windows_reserved_name",
    "read_bound_file",
    "reject_duplicate_json_keys",
    "rename_directory_noreplace",
    "replace_atomic",
    "rmtree_readonly_safe",
    "sha256_bound_file",
    "sha256_file",
    "stream_bound_file",
    "strict_json_object",
    "validate_zip_member",
    "validate_zip_member_name",
    "write_bytes_atomic",
    "write_text_atomic",
]

_DEFAULT_WINDOWS_LOCK_RETRY_ERRNOS: Final[tuple[int, ...]] = (errno.EACCES, 36)
_WINDOWS_REPLACE_TRANSIENT_WINERRORS: Final[frozenset[int]] = frozenset({5, 32, 33})
_WINDOWS_REPLACE_MAX_ATTEMPTS: Final[int] = 120
_WINDOWS_REPLACE_DEADLINE_S: Final[float] = 2.5
_REPLACE_STRIPE_LOCKS: Final[tuple[threading.Lock, ...]] = tuple(
    threading.Lock() for _ in range(64)
)
_WINDOWS_RESERVED_STEMS: Final[frozenset[str]] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{prefix}{num}" for prefix in ("COM", "LPT") for num in range(1, 10)}
)
_FAST_DIGEST_THRESHOLD_BYTES: Final = 16 * 1024 * 1024
_EDGE_SAMPLE_BYTES: Final = 64 * 1024
_DIGEST_CACHE_MAX: Final = 256
_DIGEST_CACHE_LOCK = threading.Lock()
_DIGEST_CACHE: OrderedDict[tuple[str, int, int, int, int, int, bytes], str] = OrderedDict()


def canonical_json_bytes(document: Mapping[str, Any], *, compact: bool = False) -> bytes:
    """Serialize `document` to deterministic UTF-8 JSON bytes with a trailing newline."""
    if compact:
        text = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
    return (text + "\n").encode("utf-8")


def reject_duplicate_json_keys(
    pairs: list[tuple[str, Any]],
    *,
    error_cls: type[Exception] = ValueError,
    label: str = "duplicate JSON key",
) -> dict[str, Any]:
    """`json.loads(..., object_pairs_hook=...)` helper that refuses duplicate keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise error_cls(f"{label} {key!r}")
        result[key] = value
    return result


def strict_json_object(
    value: object,
    field: str,
    *,
    error_cls: type[Exception] = ValueError,
    article: str = "a",
) -> dict[str, Any]:
    """Validate that `value` is a JSON object with string keys."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise error_cls(f"{field} must be {article} JSON object")
    return value


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Compute the hex SHA-256 digest of ``path`` using bounded streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def cached_file_sha256(path: Path, *, force_full: bool = False) -> str:
    """Return SHA-256 of ``path``, caching multi-MB files by stat + head/mid/tail bytes."""
    resolved = path.resolve()
    info = os.lstat(resolved)
    if info.st_size <= _FAST_DIGEST_THRESHOLD_BYTES:
        return sha256_file(resolved)
    with resolved.open("rb") as stream:
        head = stream.read(_EDGE_SAMPLE_BYTES)
        mid_off = max(0, (info.st_size - _EDGE_SAMPLE_BYTES) // 2)
        stream.seek(mid_off)
        mid = stream.read(_EDGE_SAMPLE_BYTES)
        tail_off = max(0, info.st_size - _EDGE_SAMPLE_BYTES)
        stream.seek(tail_off)
        tail = stream.read(_EDGE_SAMPLE_BYTES)
    edge = head + mid + tail
    key = (
        str(resolved),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        edge,
    )
    if not force_full:
        with _DIGEST_CACHE_LOCK:
            cached = _DIGEST_CACHE.get(key)
            if cached is not None:
                _DIGEST_CACHE.move_to_end(key)
                return cached
    digest = sha256_file(resolved)
    after = os.lstat(resolved)
    if (
        after.st_dev == info.st_dev
        and after.st_ino == info.st_ino
        and after.st_size == info.st_size
        and after.st_mtime_ns == info.st_mtime_ns
        and after.st_ctime_ns == info.st_ctime_ns
    ):
        with _DIGEST_CACHE_LOCK:
            _DIGEST_CACHE[key] = digest
            _DIGEST_CACHE.move_to_end(key)
            while len(_DIGEST_CACHE) > _DIGEST_CACHE_MAX:
                _DIGEST_CACHE.popitem(last=False)
    return digest


def is_windows_reserved_name(segment: str) -> bool:
    """Return True when ``segment`` targets a Windows reserved DOS device stem."""
    if not segment:
        return False
    stem = segment.split(".", 1)[0].rstrip(" ").upper()
    return stem in _WINDOWS_RESERVED_STEMS


def validate_zip_member_name(name: str, *, allow_dirs: bool = False) -> PurePosixPath | None:
    """Validate a ZIP member path against zip-slip, drive/ADS paths, and Windows device names."""
    if not isinstance(name, str) or not name:
        return None
    if "\x00" in name or "\\" in name or ":" in name or name.startswith("/"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return None
    if name.endswith("/"):
        if not allow_dirs:
            return None
        check_name = name[:-1]
        if not check_name or check_name.endswith("/"):
            return None
    else:
        check_name = name
    rel = PurePosixPath(check_name)
    if rel.is_absolute() or not rel.parts or rel.as_posix() != check_name:
        return None
    for part in rel.parts:
        if part in ("", ".", "..") or part.endswith((".", " ")) or is_windows_reserved_name(part):
            return None
    return rel


def validate_zip_member(info: zipfile.ZipInfo, *, allow_dirs: bool = False) -> PurePosixPath | None:
    """Validate a :class:`zipfile.ZipInfo` entry against symlinks, special modes, and zip-slip."""
    unix_type = (info.external_attr >> 16) & 0o170000
    if unix_type == 0o120000 or (unix_type != 0 and unix_type not in (0o100000, 0o040000)):
        return None
    if info.is_dir() and not allow_dirs:
        return None
    return validate_zip_member_name(info.filename, allow_dirs=allow_dirs)


def _is_non_symlink_dir(path: Path) -> bool:
    """Return True iff ``path`` is a real directory (not a symlink or reparse point)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not is_reparse_point(st)


def replace_atomic(staging: Path, destination: Path) -> None:
    """Atomically replace ``destination`` with ``staging``, retrying Windows sharing conflicts."""
    if os.name != "nt":
        os.replace(staging, destination)
        return
    stripe_idx = hash(os.path.normcase(os.path.abspath(destination))) & 63
    with _REPLACE_STRIPE_LOCKS[stripe_idx]:
        deadline = time.monotonic() + _WINDOWS_REPLACE_DEADLINE_S
        for attempt in range(_WINDOWS_REPLACE_MAX_ATTEMPTS):
            try:
                os.replace(staging, destination)
                return
            except OSError as exc:
                is_win_transient = (
                    isinstance(exc, PermissionError)
                    or getattr(exc, "winerror", None) in _WINDOWS_REPLACE_TRANSIENT_WINERRORS
                )
                if (
                    not is_win_transient
                    or _is_non_symlink_dir(destination)
                    or attempt == _WINDOWS_REPLACE_MAX_ATTEMPTS - 1
                    or (attempt >= 32 and time.monotonic() >= deadline)
                ):
                    raise
                if attempt < 32:
                    time.sleep(0.0)
                elif attempt < 64:
                    time.sleep(0.0005 + random.random() * 0.0015)
                else:
                    base = min(0.04, 0.003 * (1.15 ** (attempt - 64)))
                    time.sleep(base * (0.5 + random.random()))


def is_reparse_point(info: os.stat_result) -> bool:
    """Return True when ``info`` carries the Windows reparse-point attribute."""
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(getattr(info, "st_file_attributes", 0) & flag)


def file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Return the comparable inode/size/mtime/link identity tuple for ``info``."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def stream_bound_file(
    path: Path,
    label: str,
    consume: Callable[[bytes], None],
    *,
    max_bytes: int | None,
    error_cls: type[Exception] = OSError,
    chunk_size: int = 1024 * 1024,
    require_single_link: bool = True,
) -> int:
    """Stream one regular, non-symlink file into ``consume`` verifying identity before & after."""
    try:
        before_path = os.lstat(path)
    except OSError as exc:
        raise error_cls(f"cannot inspect {label} {path}: {exc}") from exc
    if stat.S_ISLNK(before_path.st_mode) or is_reparse_point(before_path):
        raise error_cls(f"{label} must not be a symlink or reparse point: {path}")
    if not stat.S_ISREG(before_path.st_mode) or (require_single_link and before_path.st_nlink != 1):
        raise error_cls(f"{label} must be one regular, non-hardlinked file: {path}")
    if max_bytes is not None and before_path.st_size > max_bytes:
        raise error_cls(f"{label} exceeds its {max_bytes}-byte limit: {path}")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise error_cls(f"cannot open {label} {path}: {exc}") from exc
    try:
        before_fd = os.fstat(descriptor)
        if file_identity(before_fd) != file_identity(before_path):
            raise error_cls(f"{label} changed while opening: {path}")
        total = 0
        while chunk := os.read(descriptor, chunk_size):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise error_cls(f"{label} exceeds its {max_bytes}-byte limit: {path}")
            consume(chunk)
        after_fd = os.fstat(descriptor)
        if (
            file_identity(after_fd) != file_identity(before_fd)
            or after_fd.st_ctime_ns != before_fd.st_ctime_ns
        ):
            raise error_cls(f"{label} changed while being read: {path}")
    except error_cls:
        raise
    except OSError as exc:
        raise error_cls(f"cannot read {label} {path}: {exc}") from exc
    finally:
        os.close(descriptor)
    try:
        after_path = os.lstat(path)
    except OSError as exc:
        raise error_cls(f"cannot re-inspect {label} {path}: {exc}") from exc
    if (
        file_identity(after_path) != file_identity(before_path)
        or after_path.st_ctime_ns != before_path.st_ctime_ns
    ):
        raise error_cls(f"{label} path changed while being read: {path}")
    return before_path.st_size


def read_bound_file(
    path: Path,
    label: str,
    *,
    max_bytes: int | None,
    error_cls: type[Exception] = OSError,
    require_single_link: bool = True,
) -> bytes:
    """Read one regular, non-symlink file verifying identity before & after read."""
    chunks: list[bytes] = []
    stream_bound_file(
        path,
        label,
        chunks.append,
        max_bytes=max_bytes,
        error_cls=error_cls,
        require_single_link=require_single_link,
    )
    return b"".join(chunks)


def sha256_bound_file(
    path: Path,
    label: str,
    *,
    error_cls: type[Exception] = OSError,
    chunk_size: int = 1024 * 1024,
    require_single_link: bool = True,
) -> str:
    """Stream-hash one regular, non-symlink file verifying identity before & after."""
    digest = hashlib.sha256()
    stream_bound_file(
        path,
        label,
        digest.update,
        max_bytes=None,
        error_cls=error_cls,
        chunk_size=chunk_size,
        require_single_link=require_single_link,
    )
    return digest.hexdigest()


def _atomic_staging_path(path: Path) -> Path:
    """Return a compact sibling staging path safe under Windows MAX_PATH (260 chars)."""
    return path.with_name(f".{uuid.uuid4().hex[:12]}.tmp")


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Atomically write raw bytes through a sibling staging file and fsync+replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = _atomic_staging_path(path)
    try:
        with staging.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        replace_atomic(staging, path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def _invalid_lock_metadata(metadata: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or bool(getattr(metadata, "st_file_attributes", 0) & reparse_flag)
    )


def _validate_lock_identity(
    stream: BinaryIO,
    path: Path,
    *,
    label: str,
    error_cls: type[Exception],
) -> None:
    try:
        opened = os.fstat(stream.fileno())
        named = os.lstat(path)
    except OSError as exc:
        raise error_cls(f"cannot inspect {label} {path}: {exc}") from exc
    if (
        _invalid_lock_metadata(opened)
        or _invalid_lock_metadata(named)
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise error_cls(
            f"{label} must be one regular link (one unlinked regular file; one regular private "
            f"link) without symlinks or reparse points and remain bound to its opened descriptor: "
            f"{path}"
        )


def _open_exclusive_lock_file(
    path: Path,
    *,
    label: str,
    error_cls: type[Exception],
) -> BinaryIO:
    try:
        checked = os.lstat(path)
    except FileNotFoundError:
        checked = None
    except OSError as exc:
        raise error_cls(f"cannot inspect {label} {path}: {exc}") from exc
    if checked is not None and _invalid_lock_metadata(checked):
        raise error_cls(
            f"{label} must be one regular link (one unlinked regular file; one regular private "
            f"link) without symlinks or reparse points: {path}"
        )

    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise error_cls(f"cannot safely open {label} {path}: {exc}") from exc
    stream: BinaryIO | None = None
    try:
        stream = os.fdopen(descriptor, "r+b", buffering=0)
        descriptor = -1
        _validate_lock_identity(stream, path, label=label, error_cls=error_cls)
        opened = os.fstat(stream.fileno())
        if checked is not None and (checked.st_dev, checked.st_ino) != (
            opened.st_dev,
            opened.st_ino,
        ):
            raise error_cls(f"{label} was replaced before open: {path}")
        if stream.seek(0, os.SEEK_END) == 0:
            try:
                os.write(stream.fileno(), b"\0")
                os.fsync(stream.fileno())
            except PermissionError as exc:
                # On Windows, ERROR_LOCK_VIOLATION/EACCES on byte 0 proves a peer already
                # initialized and locked byte 0; proceed to the locking wait loop.
                if os.name != "nt" or (
                    exc.errno != errno.EACCES and getattr(exc, "winerror", None) not in (5, 32, 33)
                ):
                    raise
            _validate_lock_identity(stream, path, label=label, error_cls=error_cls)
        stream.seek(0)
        return stream
    except BaseException as exc:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        elif stream is not None:
            with suppress(OSError):
                stream.close()
        if isinstance(exc, OSError) and not isinstance(exc, error_cls):
            raise error_cls(f"cannot initialize {label} {path}: {exc}") from exc
        raise


@contextmanager
def exclusive_file_lock(
    path: Path,
    *,
    label: str,
    error_cls: type[Exception] = OSError,
    timeout_s: float = 60.0,
    retry_s: float = 0.25,
    create_parent: bool = False,
    resolve_strict: bool = False,
    windows_host: bool | None = None,
    retry_errnos: Collection[int] | None = None,
    timeout_message: str | None = None,
    import_module: Callable[[str], Any] | None = None,
    sleep: Callable[[float], None] | None = None,
    exclusive: bool = True,
) -> Iterator[None]:
    """Serialize across processes using an O_NOFOLLOW, inode-verified file lock."""
    try:
        if create_parent:
            path.parent.mkdir(parents=True, exist_ok=True)
        resolved = path.parent.resolve(strict=resolve_strict) / path.name
    except OSError as exc:
        raise error_cls(f"cannot prepare {label} {path}: {exc}") from exc
    is_windows = (os.name == "nt") if windows_host is None else windows_host
    loader = importlib.import_module if import_module is None else import_module
    sleeper = time.sleep if sleep is None else sleep
    allowed_errnos = _DEFAULT_WINDOWS_LOCK_RETRY_ERRNOS if retry_errnos is None else retry_errnos
    with _open_exclusive_lock_file(resolved, label=label, error_cls=error_cls) as stream:
        if is_windows:
            msvcrt = loader("msvcrt")
            mode = msvcrt.LK_NBLCK if exclusive else getattr(msvcrt, "LK_NBRLCK", msvcrt.LK_NBLCK)
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    stream.seek(0)
                except OSError as exc:
                    raise error_cls(f"cannot position {label} {resolved}: {exc}") from exc
                try:
                    msvcrt.locking(stream.fileno(), mode, 1)
                    break
                except OSError as exc:
                    # Fail fast on non-contention OS errors (EINVAL/ENOSYS/EBADF) instead of
                    # sleeping to timeout_s; allow errno=None only when retry_errnos was omitted.
                    is_permanent = (
                        exc.errno not in allowed_errnos
                        if retry_errnos is not None
                        else (exc.errno is not None and exc.errno not in allowed_errnos)
                    )
                    if is_permanent:
                        raise error_cls(
                            f"cannot acquire {label} {resolved}: {exc}; "
                            "choose a local runtime directory supporting file locks"
                        ) from exc
                    if time.monotonic() >= deadline:
                        raise error_cls(
                            timeout_message or f"timed out waiting for {label} {resolved}"
                        ) from exc
                    sleeper(retry_s)
            try:
                _validate_lock_identity(stream, resolved, label=label, error_cls=error_cls)
                yield
            except BaseException:
                with suppress(OSError):
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                raise
            else:
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as exc:
                    raise error_cls(f"cannot release {label} {resolved}: {exc}") from exc
        else:
            fcntl = loader("fcntl")
            operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            nb_flag = getattr(fcntl, "LOCK_NB", 0)
            posix_retry_errnos = (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(stream.fileno(), operation | nb_flag)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise error_cls(
                            timeout_message or f"timed out waiting for {label} {resolved}"
                        ) from exc
                    sleeper(retry_s)
                except OSError as exc:
                    if nb_flag and exc.errno in posix_retry_errnos:
                        if time.monotonic() >= deadline:
                            raise error_cls(
                                timeout_message or f"timed out waiting for {label} {resolved}"
                            ) from exc
                        sleeper(retry_s)
                        continue
                    raise error_cls(f"cannot acquire {label} {resolved}: {exc}") from exc
            try:
                _validate_lock_identity(stream, resolved, label=label, error_cls=error_cls)
                yield
            except BaseException:
                with suppress(OSError):
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                raise
            else:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                except OSError as exc:
                    raise error_cls(f"cannot release {label} {resolved}: {exc}") from exc


def write_text_atomic(path: Path, text: str) -> None:
    """Write one file through a staging file and a single rename, so a kill cannot half-write it.

    `Path.write_text` truncates first: a process that dies mid-write leaves a file that exists,
    is readable and is wrong — and every reader of these artifacts checks existence, not
    completeness. The rename is the same shape `transcripts.py` and `visual_pipeline.py` already
    use for their own artifacts. D-146.

    Lives here rather than in `pipeline.py` (where it was `_write_atomic` until the merge that
    brought `artifact_bundle.py` in): that module's own atomic publication is now directory-
    shaped, while `proposals.py`'s revision records and `durable_workflow.py`'s `report.json`
    are single files. Two different primitives, and this module already owns the other. D-A26.
    """
    staging = _atomic_staging_path(path)
    try:
        with staging.open("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        replace_atomic(staging, path)
    except BaseException:
        # Otherwise a failed write leaves a dotfile that looks exactly like the partial state
        # this function exists to prevent.
        staging.unlink(missing_ok=True)
        raise


def rename_directory_noreplace(source: Path, destination: Path) -> None:
    """Atomically rename one directory while refusing every existing destination path."""
    if os.name == "nt":
        # Windows MoveFile already has no-replace semantics for os.rename().
        os.rename(source, destination)
        return

    encoded_source = os.fsencode(source)
    encoded_destination = os.fsencode(destination)
    library = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(library, "renameat2", None)
    if renameat2 is not None:
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        # Linux: RENAME_NOREPLACE, relative to the current directory when paths are relative.
        result = renameat2(-100, encoded_source, -100, encoded_destination, 1)
    else:
        renamex_np = getattr(library, "renamex_np", None)
        if renamex_np is None:
            raise OSError(
                errno.ENOTSUP,
                "this platform has no atomic no-replace directory publication primitive",
                destination,
            )
        renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex_np.restype = ctypes.c_int
        # Darwin: RENAME_EXCL.
        result = renamex_np(encoded_source, encoded_destination, 0x00000004)
    if result != 0:
        error = ctypes.get_errno()
        if error in {errno.EEXIST, errno.ENOTEMPTY}:
            raise FileExistsError(error, os.strerror(error), destination)
        raise OSError(error, os.strerror(error), destination)


def _unlink_reparse_or_link(entry: Path) -> None:
    """Remove a symlink or Windows NTFS junction without traversing or modifying its target."""
    try:
        os.unlink(entry)
        return
    except OSError:
        pass
    try:
        os.rmdir(entry)
        return
    except OSError:
        if os.name != "nt":
            raise
    # Windows read-only NTFS junctions (`attrib +R /L`) require clearing FILE_ATTRIBUTE_READONLY
    # on the reparse point itself (GetFileAttributesW/SetFileAttributesW never follow junctions).
    import ctypes

    windll = getattr(ctypes, "windll", None)
    if windll is not None:
        k32 = windll.kernel32
        raw = str(entry)
        attrs = int(k32.GetFileAttributesW(raw))
        if attrs != -1 and (attrs & 0x1):
            k32.SetFileAttributesW(raw, attrs & ~0x1)
    try:
        os.rmdir(entry)
    except OSError:
        os.unlink(entry)


def rmtree_readonly_safe(path: Path, *, ignore_errors: bool = False) -> None:
    """Remove a directory tree even when staged entries were marked read-only (0o444 on Windows).

    Refuses to traverse symlinks/reparse points and clears user write bits top-down before
    calling ``shutil.rmtree``.
    """
    try:
        root_stat = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        if ignore_errors:
            return
        raise
    if stat.S_ISLNK(root_stat.st_mode) or is_reparse_point(root_stat):
        try:
            _unlink_reparse_or_link(path)
        except OSError:
            if not ignore_errors:
                raise
        return
    if not stat.S_ISDIR(root_stat.st_mode):
        shutil.rmtree(path, ignore_errors=ignore_errors)
        return
    with suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    for root, dirs, files in os.walk(path, topdown=True, followlinks=False):
        root_path = Path(root)
        safe_dirs: list[str] = []
        for name in dirs:
            entry = root_path / name
            try:
                entry_stat = os.lstat(entry)
            except OSError:
                continue
            if stat.S_ISLNK(entry_stat.st_mode) or is_reparse_point(entry_stat):
                # Never traverse or chmod external symlink/NTFS-junction targets; remove link only.
                with suppress(OSError):
                    _unlink_reparse_or_link(entry)
                continue
            with suppress(OSError):
                os.chmod(entry, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            safe_dirs.append(name)
        dirs[:] = safe_dirs
        for name in files:
            entry = root_path / name
            with suppress(OSError):
                entry_stat = os.lstat(entry)
                if not (stat.S_ISLNK(entry_stat.st_mode) or is_reparse_point(entry_stat)):
                    os.chmod(entry, stat.S_IWRITE | stat.S_IREAD)
    shutil.rmtree(path, ignore_errors=ignore_errors)
