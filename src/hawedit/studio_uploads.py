"""Two-phase local uploads: only finalized, probed bytes become runnable sources.

Original filenames are display metadata, never storage paths. Each reservation is isolated;
a ready record is committed only after the bytes and probe record have been atomically
published. An interrupted reservation cannot be resolved as a source.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol

from hawedit.atomic_fs import is_reparse_point, rename_directory_noreplace, sha256_file
from hawedit.captions import ffprobe_for, find_ffmpeg
from hawedit.studio_private import PrivateDirectory, StudioStorageError, write_text_atomic

DEFAULT_MAX_BYTES = 32 * 1024**3
_FAST_SOURCE_HASH_THRESHOLD_BYTES = 64 * 1024 * 1024
_EDGE_HASH_WINDOW_BYTES = 1024 * 1024
_MAX_TERMINAL_TICKET_CACHE = 2048
_DEMUXERS = {
    ".mp4": ("mov",),
    ".mov": ("mov",),
    ".m4v": ("mov", "m4v"),
    ".mkv": ("matroska", "webm"),
    ".webm": ("matroska", "webm"),
    ".avi": ("avi",),
    ".ts": ("mpegts",),
}
SUPPORTED_CONTAINERS = frozenset(_DEMUXERS)
_ID = re.compile(r"[a-f0-9]{32}\Z")


class UploadError(ValueError):
    """An upload cannot safely become a source; safe to report to the local creator."""


class ByteReader(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def _filename_suffix(filename: object) -> str:
    if (
        not isinstance(filename, str)
        or not filename.strip()
        or len(filename) > 240
        or any(char in filename for char in ("/", "\\", ":", "\x00"))
        or any(ord(char) < 32 for char in filename)
    ):
        raise UploadError("Use a filename, not a server path")
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_CONTAINERS:
        raise UploadError("Unsupported video container")
    return suffix


def _probe(media: Path) -> dict[str, int]:
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        raise UploadError("Media probing unavailable; run hawedit-ffmpeg-setup")
    demuxers = _DEMUXERS[_filename_suffix(media.name)]
    restrictions = [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        ",".join(demuxers),
    ]
    try:
        result = subprocess.run(
            [
                str(ffprobe_for(ffmpeg)),
                "-v",
                "error",
                *restrictions,
                "-show_entries",
                "format=duration,format_name:stream=codec_type,width,height",
                "-of",
                "json",
                str(media),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=60,
        )
        data = json.loads(result.stdout)
        if not set(data["format"]["format_name"].split(",")).intersection(demuxers):
            raise ValueError("Media container does not match the supported filename")
        video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
        width, height = int(video["width"]), int(video["height"])
        duration_s = float(data["format"]["duration"])
        if width <= 0 or height <= 0 or not math.isfinite(duration_s) or duration_s <= 0:
            raise ValueError("No usable video dimensions or duration")
        # Metadata alone is not enough: prove a video frame can actually decode.
        decoded = subprocess.run(
            [
                str(ffmpeg),
                "-v",
                "error",
                "-nostdin",
                "-threads",
                "1",
                *restrictions,
                "-i",
                str(media),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-f",
                "framehash",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=60,
        )
        frames = list(csv.reader(io.StringIO(decoded.stdout)))
        if not any(
            len(row) == 6 and re.fullmatch(r"[a-f0-9]{64}", row[-1].strip()) and int(row[4]) > 0
            for row in frames
        ):
            raise ValueError("No decoded video frame")
        return {"width": width, "height": height, "duration_ms": round(duration_s * 1000)}
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
    ) as exc:
        raise UploadError(
            "Invalid or unsupported media; a readable video stream is required"
        ) from exc


def _edge_sha256(path: Path, size: int) -> str:
    """Fast O(1) edge fingerprint (size + first 1 MiB + last 1 MiB) for >64 MiB sources."""
    digest = hashlib.sha256()
    digest.update(str(size).encode("ascii"))
    digest.update(b":")
    with path.open("rb") as stream:
        head = stream.read(_EDGE_HASH_WINDOW_BYTES)
        digest.update(head)
        if size > _EDGE_HASH_WINDOW_BYTES:
            tail_start = max(_EDGE_HASH_WINDOW_BYTES, size - _EDGE_HASH_WINDOW_BYTES)
            stream.seek(tail_start)
            digest.update(stream.read(_EDGE_HASH_WINDOW_BYTES))
    return digest.hexdigest()


class UploadStore:
    """A single-server upload store with bounded reservations and atomic finalization."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        reserve_bytes: int = 1024**3,
        reservation_seconds: int = 24 * 3600,
    ) -> None:
        if max_bytes <= 0 or reserve_bytes < 0 or reservation_seconds <= 0:
            raise ValueError("Invalid upload storage limits")
        self._storage = PrivateDirectory(root)
        self.root = self._storage.path
        self.max_bytes = max_bytes
        self.reserve_bytes = reserve_bytes
        self.reservation_seconds = reservation_seconds
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._last_prune_monotonic: float = -3600.0
        self._terminal_ticket_cache: OrderedDict[str, tuple[int, int, int, int, int, int]] = (
            OrderedDict()
        )
        self._containers = {
            name: self._storage.child(name, create=True)
            for name in ("tickets", "incoming", "sources")
        }
        self._sweep_abandoned_receiving()

    def _sweep_abandoned_receiving(self) -> None:
        """Reclaim orphan staging bytes for crashed receiving uploads on startup."""
        for path in list((self.root / "tickets").glob("*.json")):
            stem = path.stem
            if (
                not _ID.fullmatch(stem)
                or stem in self._active
                or (self.root / "sources" / stem).exists()
            ):
                continue
            try:
                record = self._record(stem)
            except (UploadError, OSError, StudioStorageError):
                continue
            if record.get("state") == "receiving":
                with suppress(OSError, StudioStorageError):
                    self._remove_orphan_staging(stem)

    def _verify(self) -> None:
        self._storage.verify()
        if self.root != self._storage.path:
            raise StudioStorageError("Studio upload root binding changed")
        for directory in self._containers.values():
            directory.verify()

    def _ticket_path(self, upload_id: str) -> Path:
        if not _ID.fullmatch(upload_id):
            raise UploadError("Unknown upload ID")
        return self.root / "tickets" / f"{upload_id}.json"

    def _record(self, upload_id: str, *, committed: bool = False) -> dict[str, Any]:
        self._verify()
        try:
            path = self._ticket_path(upload_id)
            directory = self._containers["tickets"]
            if committed:
                directory = self._containers["sources"].child(upload_id)
                path = directory.path / "source.json"
            before = directory.member_identity(path.name)
            with path.open("rb") as stream:
                payload = stream.read(8193)
            if directory.member_identity(path.name) != before:
                raise UploadError("Upload record identity changed while reading")
            self._verify()
            if len(payload) > 8192:
                raise UploadError("Invalid upload record")
            try:
                record = json.loads(payload)
            except ValueError as exc:
                raise UploadError("Invalid upload record JSON") from exc
            if not isinstance(record, dict) or record.get("upload_id") != upload_id:
                raise UploadError("Invalid upload record")
            if type(record.get("size")) is not int or record["size"] <= 0:
                raise UploadError("Invalid upload size record")
            try:
                suffix = _filename_suffix(record.get("filename"))
            except UploadError as exc:
                raise UploadError("Invalid upload filename record") from exc
            if record.get("suffix") != suffix:
                raise UploadError("Invalid upload container record")
            state = record.get("state")
            if not isinstance(state, str) or state not in {
                "reserved",
                "receiving",
                "ready",
                "failed",
            }:
                raise UploadError("Invalid upload state record")
            expires = record.get("expires_at")
            if (
                isinstance(expires, bool)
                or not isinstance(expires, int | float)
                or not math.isfinite(expires)
                or expires <= 0
            ):
                raise UploadError("Invalid upload reservation record")
            if record["state"] == "ready":
                if record.get("source_id") != upload_id or not isinstance(
                    record.get("sha256"), str
                ):
                    raise UploadError("Invalid finalized source record")
                if not re.fullmatch(r"[a-f0-9]{64}", record["sha256"]):
                    raise UploadError("Invalid finalized source digest")
                for key in ("width", "height", "duration_ms"):
                    if type(record.get(key)) is not int or record[key] <= 0:
                        raise UploadError("Invalid finalized source measurement")
            return record
        except StudioStorageError as exc:
            raise UploadError("Upload record private storage is unsafe or unavailable") from exc
        except (OSError, UnicodeError, OverflowError) as exc:
            raise UploadError("Upload record is missing or unreadable") from exc

    def _write(self, record: dict[str, Any]) -> None:
        self._verify()
        write_text_atomic(self._ticket_path(record["upload_id"]), json.dumps(record))
        self._verify()

    def _reserved(self) -> int:
        self._verify()
        now = time.time()
        total = 0
        for path in (self.root / "tickets").glob("*.json"):
            stem = path.stem
            cached = self._terminal_ticket_cache.get(stem)
            if cached is not None:
                try:
                    info = path.lstat()
                    identity = (
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                        info.st_nlink,
                    )
                    if (
                        identity == cached
                        and stat.S_ISREG(info.st_mode)
                        and not is_reparse_point(info)
                        and info.st_nlink == 1
                    ):
                        self._terminal_ticket_cache.move_to_end(stem)
                        continue
                except OSError:
                    pass
                self._terminal_ticket_cache.pop(stem, None)
            record = self._record(stem)
            state = record.get("state")
            if (
                state == "reserved" or (state == "receiving" and stem in self._active)
            ) and record.get("expires_at", 0) > now:
                total += record["size"]
            else:
                try:
                    info = path.lstat()
                    if (
                        stat.S_ISREG(info.st_mode)
                        and not is_reparse_point(info)
                        and info.st_nlink == 1
                    ):
                        self._terminal_ticket_cache[stem] = (
                            info.st_dev,
                            info.st_ino,
                            info.st_size,
                            info.st_mtime_ns,
                            info.st_ctime_ns,
                            info.st_nlink,
                        )
                        self._terminal_ticket_cache.move_to_end(stem)
                        while len(self._terminal_ticket_cache) > _MAX_TERMINAL_TICKET_CACHE:
                            self._terminal_ticket_cache.popitem(last=False)
                except OSError:
                    pass
        return total

    def _remove_orphan_staging(self, stem: str) -> None:
        incoming_dir = self._containers["incoming"]
        incoming_path = incoming_dir.path / stem
        try:
            info = incoming_path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISDIR(info.st_mode):
            orphan = incoming_dir.child(stem, create=False)
            for child in list(orphan.path.iterdir()):
                child_identity = orphan.member_identity(child.name)
                orphan.remove_owned(child.name, child_identity)
            orphan.verify()
            orphan.path.rmdir()
        else:
            file_identity = incoming_dir.member_identity(stem)
            incoming_dir.remove_owned(stem, file_identity)

    def prune_expired_tickets(self, *, max_age_s: float = 7 * 24 * 3600) -> int:
        """Delete expired tickets older than ``max_age_s`` and orphan staging data."""
        if max_age_s < 0 or not math.isfinite(max_age_s):
            raise ValueError("max_age_s must be finite and nonnegative")
        removed = 0
        now = time.time()
        with self._lock:
            self._verify()
            tickets_dir = self._containers["tickets"]
            for path in list((self.root / "tickets").glob("*.json")):
                stem = path.stem
                if stem in self._active:
                    continue
                has_source = bool(_ID.fullmatch(stem)) and (self.root / "sources" / stem).exists()
                try:
                    record = self._record(stem)
                except UploadError:
                    try:
                        info = tickets_dir.check_file(path.name)
                        if max_age_s == 0 or now - info.st_mtime >= max_age_s:
                            if not has_source and _ID.fullmatch(stem):
                                self._remove_orphan_staging(stem)
                            identity = tickets_dir.member_identity(path.name)
                            tickets_dir.remove_owned(path.name, identity)
                            self._terminal_ticket_cache.pop(stem, None)
                            removed += 1
                    except (OSError, StudioStorageError):
                        pass
                    continue
                state = record.get("state")
                expires_at = float(record.get("expires_at", 0))
                if state == "ready":
                    if now - expires_at >= max_age_s:
                        try:
                            identity = tickets_dir.member_identity(path.name)
                            tickets_dir.remove_owned(path.name, identity)
                            self._terminal_ticket_cache.pop(stem, None)
                            removed += 1
                        except (OSError, StudioStorageError):
                            continue
                elif state == "receiving":
                    if has_source:
                        if now - expires_at >= max_age_s:
                            try:
                                identity = tickets_dir.member_identity(path.name)
                                tickets_dir.remove_owned(path.name, identity)
                                self._terminal_ticket_cache.pop(stem, None)
                                removed += 1
                            except (OSError, StudioStorageError):
                                continue
                        continue
                    try:
                        self._remove_orphan_staging(stem)
                        raw_created = record.get("created_at")
                        if (
                            isinstance(raw_created, int | float)
                            and not isinstance(raw_created, bool)
                            and math.isfinite(raw_created)
                        ):
                            age_anchor = min(expires_at, float(raw_created))
                        else:
                            age_anchor = expires_at
                        if max_age_s == 0 or now - age_anchor >= max_age_s:
                            identity = tickets_dir.member_identity(path.name)
                            tickets_dir.remove_owned(path.name, identity)
                            self._terminal_ticket_cache.pop(stem, None)
                            removed += 1
                    except (OSError, StudioStorageError):
                        continue
                elif state in {"reserved", "failed"}:
                    if has_source:
                        continue
                    if now - expires_at >= max_age_s:
                        try:
                            self._remove_orphan_staging(stem)
                            identity = tickets_dir.member_identity(path.name)
                            tickets_dir.remove_owned(path.name, identity)
                            self._terminal_ticket_cache.pop(stem, None)
                            removed += 1
                        except (OSError, StudioStorageError):
                            continue
        return removed

    def begin(self, filename: str, size: int) -> dict[str, Any]:
        suffix = _filename_suffix(filename)
        if type(size) is not int or not 0 < size <= self.max_bytes:
            raise UploadError(f"Declared size must be between 1 and {self.max_bytes} bytes")
        if time.monotonic() - self._last_prune_monotonic >= 3600.0:
            self._last_prune_monotonic = time.monotonic()
            self.prune_expired_tickets()
        with self._lock:
            if size + self._reserved() + self.reserve_bytes > shutil.disk_usage(self.root).free:
                raise UploadError("Insufficient free storage space for this upload")
            upload_id = uuid.uuid4().hex
            now = time.time()
            expires_at = now + self.reservation_seconds
            record = {
                "upload_id": upload_id,
                "filename": filename,
                "size": size,
                "suffix": suffix,
                "state": "reserved",
                "created_at": now,
                "expires_at": expires_at,
            }
            self._write(record)
        return {"upload_id": upload_id, "size": size, "expires_at": record["expires_at"]}

    def receive(self, upload_id: str, stream: ByteReader, content_length: int) -> dict[str, Any]:
        with self._lock:
            record = self._record(upload_id)
            if record.get("state") != "reserved":
                raise UploadError("Upload already consumed; request a new upload ID")
            if record.get("expires_at", 0) <= time.time():
                raise UploadError("Upload reservation expired; request a new upload ID")
            if type(content_length) is not int or content_length != record["size"]:
                raise UploadError("Content length does not match the declared upload size")
            if content_length > self.max_bytes:
                raise UploadError(f"Declared size must be between 1 and {self.max_bytes} bytes")
            if content_length + self.reserve_bytes > shutil.disk_usage(self.root).free:
                raise UploadError("Insufficient free storage space for this upload")
            record["state"] = "receiving"
            self._write(record)
            self._active.add(upload_id)
        staging = self.root / "incoming" / upload_id
        target = self.root / "sources" / upload_id
        stage: PrivateDirectory | None = None
        owned: dict[str, tuple[int, int, int]] = {}
        published = False
        try:
            self._verify()
            stage = self._containers["incoming"].child(upload_id, create=True, exclusive=True)
            media = staging / f"source{record['suffix']}"
            digest = hashlib.sha256()
            remaining = content_length
            with stage.open_new_file(media.name) as output:
                owned[media.name] = stage.member_identity(media.name)
                stage.verify()
                self._verify()
                # Verify once before streaming and again on flush/commit instead of calling
                # Windows ACL checks thousands of times inside the 1 MiB chunk hot loop.
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise UploadError("Upload interrupted before its declared length")
                    output.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.fsync(output.fileno())
                fd_info = os.fstat(output.fileno())
                if (
                    fd_info.st_dev,
                    fd_info.st_ino,
                ) != owned[media.name][:2] or fd_info.st_nlink != 1:
                    raise StudioStorageError("Studio upload staging media identity changed")
            stage.verify()
            self._verify()
            if stage.member_identity(media.name) != owned[media.name]:
                raise StudioStorageError("Studio upload staging media identity changed")
            media_stat = stage.check_file(media.name)
            measurement = _probe(media)
            edge_digest = _edge_sha256(media, media_stat.st_size)
            stage.verify()
            self._verify()
            record.update(
                {
                    "source_id": upload_id,
                    "sha256": digest.hexdigest(),
                    "edge_sha256": edge_digest,
                    "mtime_ns": media_stat.st_mtime_ns,
                    **measurement,
                    "state": "ready",
                }
            )
            write_text_atomic(staging / "source.json", json.dumps(record))
            owned["source.json"] = stage.member_identity("source.json")
            stage.verify()
            self._verify()
            rename_directory_noreplace(staging, target)
            published = True
            self._containers["sources"].sync()
            self._verify()
            with self._lock:
                self._write(record)
            return self.describe(upload_id)
        except BaseException:
            # Reclaim staging bytes first so ENOSPC cannot strand multi-GB files or block
            # marking the ticket failed; never clean a moved/published/lost namespace.
            if stage is not None and not published:
                try:
                    self._verify()
                    stage.verify()
                    for name, identity in owned.items():
                        stage.remove_owned(name, identity)
                    stage.verify()
                    stage.path.rmdir()
                except (OSError, StudioStorageError):
                    pass
            if not published:
                try:
                    with self._lock:
                        record["state"] = "failed"
                        self._write(record)
                except (OSError, StudioStorageError):
                    pass
            raise
        finally:
            with self._lock:
                self._active.discard(upload_id)

    def status(self, upload_id: str) -> dict[str, Any]:
        """Recover an uncertain response, verifying committed bytes before acknowledgement."""
        committed_to_verify: dict[str, Any] | None = None
        record_needs_ready_write = False
        with self._lock:
            record = self._record(upload_id)
            result: dict[str, Any] = {
                key: record[key] for key in ("upload_id", "filename", "size", "expires_at")
            }
            if upload_id in self._active:
                return {**result, "state": "receiving"}
            target = self.root / "sources" / upload_id
            if record["state"] == "ready" or target.exists():
                if record["state"] not in {"receiving", "failed", "ready"}:
                    raise UploadError("Committed source has no matching transfer record")
                committed = self._record(upload_id, committed=True)
                if committed["state"] != "ready":
                    raise UploadError("Committed source is not finalized")
                bound = ("upload_id", "filename", "size", "suffix", "created_at", "expires_at")
                if any(committed.get(key) != record.get(key) for key in bound):
                    raise UploadError("Committed source does not match its reservation record")
                if record["state"] == "ready" and committed != record:
                    raise UploadError("Committed source metadata changed after upload")
                for key in ("source_id", "sha256", "width", "height", "duration_ms"):
                    if key in record and record[key] != committed[key]:
                        raise UploadError("Committed source evidence changed after upload")
                committed_to_verify = committed
                record_needs_ready_write = record["state"] != "ready"
            elif record["state"] == "receiving":
                return {
                    **result,
                    "state": "interrupted",
                    "error": "Upload interrupted; request a new upload ID and upload again",
                }
            elif record["state"] == "failed":
                return {
                    **result,
                    "state": "failed",
                    "error": "Upload failed; request a new upload ID and upload again",
                }
            elif record["expires_at"] <= time.time():
                return {
                    **result,
                    "state": "expired",
                    "error": "Upload reservation expired; request a new upload ID",
                }
            else:
                return {**result, "state": "reserved"}

        # Hash/verify committed bytes outside self._lock so multi-GB recovery does not block
        # concurrent uploads for other studio operators.
        if committed_to_verify is None:
            raise UploadError("Committed source is not finalized")
        self._validated_source(committed_to_verify, allow_fast_large_check=True)
        with self._lock:
            if upload_id in self._active:
                return {**result, "state": "receiving"}
            if record_needs_ready_write:
                self._write(committed_to_verify)
            return {**result, "state": "ready", "source": self.describe(upload_id)}

    def _ready_record(self, source_id: str) -> dict[str, Any]:
        # After an old ready ticket is pruned, fall back to the committed manifest in sources/.
        ticket_path = self._ticket_path(source_id)
        try:
            ticket_path.lstat()
        except FileNotFoundError:
            record = self._record(source_id, committed=True)
        else:
            record = self._record(source_id)
        if record.get("state") != "ready":
            raise UploadError("Source is not finalized; upload it again")
        return record

    def describe(self, source_id: str) -> dict[str, Any]:
        record = self._ready_record(source_id)
        return {
            key: record[key]
            for key in (
                "source_id",
                "filename",
                "size",
                "sha256",
                "duration_ms",
                "width",
                "height",
            )
        }

    def source(self, source_id: str) -> Path:
        record = self._ready_record(source_id)
        path, _verified = self._validated_source(record, allow_fast_large_check=False)
        return path

    def source_for_job(self, source_id: str) -> tuple[Path, str, bool]:
        """Resolve a finalized source for HTTP job enqueue without timing out on multi-GB files.

        Returns ``(path, expected_sha256, full_hash_verified)``. Files <= 64 MiB undergo full
        SHA-256 verification inline; larger files verify container ACLs, size, mtime_ns, and
        head+tail edge SHA-256 inline so HTTP 202 returns in milliseconds while the background
        worker performs the single full-file SHA-256 verification before ASR.
        """
        record = self._ready_record(source_id)
        path, full_verified = self._validated_source(record, allow_fast_large_check=True)
        return path, str(record["sha256"]), full_verified

    def _validated_source(
        self, record: dict[str, Any], *, allow_fast_large_check: bool = False
    ) -> tuple[Path, bool]:
        self._verify()
        source_id: str = record["source_id"]
        path = self.root / "sources" / source_id / f"source{record['suffix']}"
        full_verified = False
        try:
            directory = self._containers["sources"].child(source_id)
            before = directory.member_identity(path.name)
            info = directory.check_file(path.name)
            if info.st_size != record["size"]:
                raise UploadError("Source bytes changed after upload; upload it again")
            can_fast_check = (
                allow_fast_large_check
                and info.st_size > _FAST_SOURCE_HASH_THRESHOLD_BYTES
                and isinstance(record.get("edge_sha256"), str)
                and type(record.get("mtime_ns")) is int
                and info.st_mtime_ns == record["mtime_ns"]
            )
            if can_fast_check:
                if _edge_sha256(path, info.st_size) != record["edge_sha256"]:
                    raise UploadError("Source bytes changed after upload; upload it again")
            else:
                if sha256_file(path) != record["sha256"]:
                    raise UploadError("Source bytes changed after upload; upload it again")
                full_verified = True
            if directory.member_identity(path.name) != before:
                raise UploadError("Source identity changed while reading")
            self._verify()
        except StudioStorageError as exc:
            raise UploadError("Source private storage is unsafe or unavailable") from exc
        except OSError as exc:
            raise UploadError("Source bytes are missing or unreadable") from exc
        return path, full_verified
