"""Zero-VRAM CPU vision sidekick powered by Cactus Compute Mirage (D-424, Apache-2.0).

Provides four strictly fenced, zero-telemetry CPU vision capabilities for HawEdit:
1. **B-Roll Watermark, Clutter & Framing Gate** (``audit_broll_frame_with_mirage``): runs
   Mirage (~21.6 MB, 0 MB GPU VRAM) on stock and AI-generated B-roll frames to hard-reject
   Latin stock watermarks, slide/UI clutter, and blurry frames before spending cloud tokens.
2. **Object-Box Safe-Zone Obstacles** (``analyze_video_keyframes_with_mirage``): projects
   salient foreground objects (props, held items, studio graphics, Latin on-screen text) inside
   the 9:16 vertical crop into ``ProtectedContentRegion``s for ``placement_optimizer``.
3. **Local B-Roll Visual Tagging** (``tag_local_broll_asset_with_mirage``): caches Mirage
   visual object/event tags into ``.provenance.json`` so ``search_local_broll`` matches clips
   by visual content rather than filename keywords alone.
4. **CPU-Only VLM Awareness Tier**: populates ``VisualGroundings``
   (``models_used=("cactus/mirage",)``) for laptops or confidential hosts without a 24 GB CUDA GPU.

Hard security invariants (D-424):
- Telemetry kill-switch: sets ``CACTUS_TELEMETRY=0`` and ``DO_NOT_TRACK=1`` BEFORE importing
  ``cactus``, and refuses to execute if ``cactus._telemetry._enabled()`` reports ``True``.
- Supply-chain pinning: verifies ``mirage.cact`` SHA-256 via ``atomic_fs.sha256_file`` before
  loading weights, and sets ``HF_HUB_OFFLINE=1`` so renders never auto-download unpinned files.
- Strict fail-stop: raises ``CactusMirageError`` on missing weights, SHA mismatch, telemetry
  violations, or engine failures (zero silent fallbacks).
"""

from __future__ import annotations

import atexit
import base64
import ctypes
import hashlib
import hmac
import importlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Final, Literal, Protocol

import cv2
import numpy as np
from numpy.typing import NDArray

from hawedit.atomic_fs import cached_file_sha256, is_reparse_point, sha256_file, write_text_atomic
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind

__all__ = [
    "DEFAULT_CACTUS_PYTHON",
    "DEFAULT_MIRAGE_LIB_PATH",
    "DEFAULT_MIRAGE_WEIGHTS_PATH",
    "MIRAGE_EXPECTED_SHA256",
    "MIRAGE_MODEL_REVISION",
    "CactusMirageError",
    "MirageBRollVerdict",
    "MirageClipFrameCache",
    "MirageFrameAnalysis",
    "MirageObjectBox",
    "MirageRunnerProtocol",
    "MirageStripEntry",
    "MirageVideoScanResult",
    "analyze_video_keyframes_with_mirage",
    "audit_broll_frame_with_mirage",
    "close_cached_mirage_runners",
    "preflight_cactus_mirage",
    "resolve_mirage_paths",
    "resolve_mirage_pool_size",
    "scan_episode_strip_with_mirage",
    "tag_local_broll_asset_with_mirage",
    "verify_mirage_weights",
]

MIRAGE_MODEL_REVISION: Final[str] = "76c1e9e53381aca8fc3843c636216c96ff220122"
MIRAGE_EXPECTED_SHA256: Final[str] = (
    "4249a0f7515272ff76b9414bec17d7e7daf84b15b66c7fb4f17fce1e66f9f237"
)
DEFAULT_MIRAGE_WEIGHTS_PATH: Final[Path] = Path(
    (os.environ.get("HAWEDIT_MIRAGE_WEIGHTS") or "").strip()
    or r"D:\HawEdit-media\models\cactus\mirage.cact"
)
DEFAULT_MIRAGE_LIB_PATH: Final[Path] = Path(
    (os.environ.get("HAWEDIT_CACTUS_LIB") or "").strip()
    or (
        r"D:\HawEdit-media\models\cactus\libcactus.dll"
        if os.name == "nt"
        else "/opt/hawedit/models/cactus/libcactus.so"
    )
)
DEFAULT_CACTUS_PYTHON: Final[Path] = Path(
    (os.environ.get("HAWEDIT_CACTUS_PYTHON") or "").strip()
    or (
        r"D:\HawEdit-media\.cactus-venv\Scripts\python.exe"
        if os.name == "nt"
        else "/opt/hawedit/.cactus-venv/bin/python"
    )
)

_IMAGE_EXTS: Final[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
_WATERMARK_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:shutterstock|getty\s*images|istock|adobe\s*stock|dreamstime|alamy|123rf|"
    r"depositphotos|vecteezy|watermark|preview\s*only|www\.[a-z0-9-]+|\.[a-z]{2,4}/)",
    re.IGNORECASE,
)
_WORD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]{2,}")
_IGNORED_BG_LABELS: Final[frozenset[str]] = frozenset(
    {
        "wall",
        "floor",
        "ceiling",
        "background",
        "sky",
        "room",
        "studio",
        "person",
        "man",
        "woman",
        "face",
        "head",
        "hair",
        "clothing",
        "shirt",
        "jacket",
    }
)
_GRAPHIC_LABELS: Final[frozenset[str]] = frozenset(
    {
        "screen",
        "monitor",
        "tv",
        "television",
        "slide",
        "chart",
        "graph",
        "sign",
        "poster",
        "board",
        "whiteboard",
        "diagram",
    }
)
_DEMO_LABELS: Final[frozenset[str]] = frozenset(
    {
        "phone",
        "smartphone",
        "laptop",
        "tablet",
        "book",
        "document",
        "product",
        "bottle",
        "tool",
        "camera",
        "syringe",
        "medicine",
        "microscope",
        "telescope",
        "instrument",
    }
)
_FOREGROUND_TABLE_LABELS: Final[frozenset[str]] = frozenset(
    {
        "dish",
        "plate",
        "bowl",
        "pot",
        "pan",
        "food",
        "meal",
        "cake",
        "pizza",
        "knife",
        "cutting",
        "ingredient",
        "bread",
        "salad",
        "soup",
        "steak",
    }
)

_BROLL_QA_FORM: Final[dict[str, Any]] = {
    "framing_quality": {"enum": ["clean_cinematic", "cluttered", "blurry_or_bad"]},
    "has_watermark_or_ui_clutter": {"enum": ["no", "yes"]},
    "dominant_subject_region": {"enum": ["center", "top", "bottom", "left", "right", "full_frame"]},
}

_RUNTIME_LOCK = threading.Lock()
_CACHED_MIRAGE: dict[str, Any] = {}


class CactusMirageError(RuntimeError):
    """Raised on any strict fail-stop violation in Cactus Mirage provisioning or inference."""


class MirageRunnerProtocol(Protocol):
    """Minimal duck-typed protocol satisfied by ``cactus.Mirage`` and test doubles."""

    def describe(
        self, image: NDArray[np.uint8], **settings: Any
    ) -> Mapping[str, Any]: ...  # pragma: no cover

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]: ...  # pragma: no cover


@dataclass(frozen=True, slots=True)
class MirageObjectBox:
    """One normalized object/entity detection emitted by Cactus Mirage."""

    label: str
    box: tuple[float, float, float, float]
    confidence: float
    polygon: tuple[tuple[float, float], ...] = ()

    def __post_init__(self) -> None:
        if not self.label.strip():
            raise ValueError("MirageObjectBox.label must be non-empty")
        x0, y0, x1, y1 = self.box
        if not all(math.isfinite(c) for c in (x0, y0, x1, y1)):
            raise ValueError(f"Non-finite MirageObjectBox coordinates: {self.box!r}")
        if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
            raise ValueError(f"Invalid normalized MirageObjectBox: {self.box!r}")
        if not math.isfinite(self.confidence) or not (0.0 <= self.confidence <= 1.0):
            raise ValueError(f"Invalid confidence: {self.confidence!r}")


@dataclass(frozen=True, slots=True)
class MirageFrameAnalysis:
    """Structured single-frame perception output from Mirage."""

    objects: tuple[MirageObjectBox, ...]
    latin_text_lines: tuple[str, ...]
    events: tuple[str, ...]
    relations: tuple[str, ...]
    summary: str

    @property
    def tags(self) -> tuple[str, ...]:
        seen: list[str] = []
        for raw in (*(o.label for o in self.objects), *self.events):
            clean = " ".join(raw.lower().split())
            if clean and clean not in seen:
                seen.append(clean)
        return tuple(seen)


@dataclass(frozen=True, slots=True)
class MirageBRollVerdict:
    """Zero-VRAM CPU B-roll visual quality, watermark, and tag verdict."""

    passed: bool
    has_text_clutter: bool
    framing_quality: Literal["clean_cinematic", "cluttered", "blurry_or_bad"]
    subject_match: Literal["yes", "partial", "no"]
    dominant_region: str
    detected_tags: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class MirageVideoScanResult:
    """Keyframe-level Mirage scan output feeding saliency obstacles and CPU VLM grounding."""

    sv6d_lines: tuple[str, ...]
    protected_regions: tuple[ProtectedContentRegion, ...]
    tags: tuple[str, ...]
    frames_scanned: int


def resolve_mirage_paths(
    *,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
) -> tuple[Path | None, Path | None]:
    """Locate pre-staged ``mirage.cact`` and optional ``libcactus`` native library."""
    w_cand = weights_path
    if w_cand is None:
        env_w = (os.environ.get("HAWEDIT_MIRAGE_WEIGHTS") or "").strip()
        w_cand = Path(env_w) if env_w else DEFAULT_MIRAGE_WEIGHTS_PATH
        if not w_cand.is_file():
            cache_cand = (
                Path.home()
                / ".cache"
                / "cactus"
                / "models"
                / "mirage"
                / MIRAGE_MODEL_REVISION
                / "mirage.cact"
            )
            if cache_cand.is_file():
                w_cand = cache_cand
    resolved_w = w_cand if (w_cand is not None and w_cand.is_file()) else None

    l_cand = lib_path
    if l_cand is None:
        env_l = (
            os.environ.get("HAWEDIT_CACTUS_LIB") or os.environ.get("CACTUS_LIB_PATH") or ""
        ).strip()
        l_cand = Path(env_l) if env_l else DEFAULT_MIRAGE_LIB_PATH
    resolved_l = l_cand if (l_cand is not None and l_cand.is_file()) else None
    return resolved_w, resolved_l


def verify_mirage_weights(
    weights_path: Path,
    *,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
) -> str:
    """Verify ``mirage.cact`` exists, is a plain file, and matches its pinned SHA-256."""
    try:
        st = weights_path.lstat()
    except OSError as exc:
        raise CactusMirageError(f"Cactus Mirage weights not found: {weights_path}") from exc
    if not stat.S_ISREG(st.st_mode) or is_reparse_point(st):
        raise CactusMirageError(f"Cactus Mirage weights missing or unsafe symlink: {weights_path}")
    digest = sha256_file(weights_path)
    if expected_sha256 is not None:
        want = expected_sha256.strip().lower()
        if not hmac.compare_digest(digest.lower(), want):
            raise CactusMirageError(
                f"Cactus Mirage weights SHA-256 mismatch for {weights_path}: "
                f"got {digest}, expected {want}"
            )
    return digest


def _enforce_zero_telemetry_env(*, lib_path: Path | None = None, offline: bool = True) -> None:
    """Force Cactus telemetry OFF and pin offline/library env BEFORE importing ``cactus``."""
    os.environ["CACTUS_TELEMETRY"] = "0"
    os.environ["DO_NOT_TRACK"] = "1"
    if offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    if lib_path is not None:
        os.environ["CACTUS_LIB_PATH"] = str(lib_path)


def _load_cactus_module(*, lib_path: Path | None = None, offline: bool = True) -> Any:
    """Lazy-import ``cactus`` after enforcing zero telemetry and verifying the kill-switch."""
    _enforce_zero_telemetry_env(lib_path=lib_path, offline=offline)
    try:
        mod = importlib.import_module("cactus")
    except ImportError as exc:
        raise CactusMirageError(
            "cactus-compute is not installed; install optional extra `pip install -e '.[cactus]'`"
        ) from exc
    try:
        telemetry = importlib.import_module("cactus._telemetry")
    except ImportError:
        telemetry = None
    if telemetry is not None:
        enabled_fn = getattr(telemetry, "_enabled", None)
        if callable(enabled_fn) and bool(enabled_fn()):
            raise CactusMirageError(
                "Refusing to run Cactus Mirage: cactus._telemetry._enabled() remained True "
                "after enforcing CACTUS_TELEMETRY=0 and DO_NOT_TRACK=1"
            )
    return mod


_MIRAGE_WORKER_CODE: Final[str] = r"""
import base64, json, os, sys
os.environ["CACTUS_TELEMETRY"] = "0"
os.environ["DO_NOT_TRACK"] = "1"
os.environ["HF_HUB_OFFLINE"] = "1"
import cactus
import cactus._telemetry as _tel
if _tel._enabled():
    raise RuntimeError("Cactus telemetry remained enabled in worker")
weights = sys.argv[1]
model = cactus.Mirage(weights=weights)
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rgb = base64.b64decode(req["rgb_b64"])
    w = int(req["width"])
    h = int(req["height"])
    op = req["op"]
    if op == "describe":
        res = model.describe(rgb, width=w, height=h, **req.get("settings", {}))
    elif op == "extract":
        res = model.extract(rgb, req["form"], width=w, height=h, **req.get("settings", {}))
    else:
        raise ValueError(f"Unsupported op: {op!r}")
    print(json.dumps(res, ensure_ascii=False), flush=True)
"""


def _resolve_cactus_python(cactus_python: Path | None = None) -> Path | None:
    if cactus_python is not None:
        return cactus_python if cactus_python.is_file() else None
    env_py = (os.environ.get("HAWEDIT_CACTUS_PYTHON") or "").strip()
    cand = Path(env_py) if env_py else DEFAULT_CACTUS_PYTHON
    return cand if cand.is_file() else None


_HIGH_RAM_THRESHOLD_BYTES: Final[int] = 24 * 1024 * 1024 * 1024


def _detect_total_ram_bytes() -> int | None:
    """Return total physical system RAM in bytes, or ``None`` if unavailable."""
    if sys.platform == "win32":

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = (
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            )

        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        try:
            mem = _MemoryStatusEx()
            mem.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
                total = int(mem.ullTotalPhys)
                return total if total > 0 else None
        except (OSError, AttributeError, ValueError):
            return None
        return None
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        kb = int(parts[1])
                        return kb * 1024 if kb > 0 else None
    except (OSError, ValueError):
        return None
    return None


def resolve_mirage_pool_size(pool_size: int | None = None) -> int:
    """Return bounded Cactus Mirage worker pool size scaled by RAM and logical CPUs.

    - Honors explicit ``pool_size`` first, then ``HAWEDIT_MIRAGE_POOL_SIZE`` /
      ``HAWEDIT_MIRAGE_WORKERS`` env overrides.
    - When system RAM is ``>= 24 GiB``, scales up to ``min(8, max(1, cpus // 8))``.
    - On lower-RAM hosts or probe failure, caps safely at ``min(3, max(1, cpus // 4))``.
    """
    if pool_size is not None:
        if type(pool_size) is not int or pool_size < 1:
            raise CactusMirageError(
                f"Mirage worker pool_size must be a positive int, got {pool_size!r}"
            )
        return pool_size
    for env_name in ("HAWEDIT_MIRAGE_POOL_SIZE", "HAWEDIT_MIRAGE_WORKERS"):
        env_raw = (os.environ.get(env_name) or "").strip()
        if env_raw:
            try:
                parsed = int(env_raw)
            except ValueError as exc:
                raise CactusMirageError(
                    f"Invalid {env_name}={env_raw!r}; expected positive integer"
                ) from exc
            if parsed < 1:
                raise CactusMirageError(f"{env_name} must be >= 1, got {parsed}")
            return parsed
    cpus = os.cpu_count() or 2
    base = min(3, max(1, cpus // 4))
    total_ram = _detect_total_ram_bytes()
    if total_ram is not None and total_ram >= _HIGH_RAM_THRESHOLD_BYTES:
        return max(base, min(8, cpus // 8))
    return base


class _SubprocessMirageRunner:
    """Persistent zero-telemetry CPU worker running Mirage in an isolated venv (D-424)."""

    def __init__(
        self,
        python_exe: Path,
        weights_path: Path,
        lib_path: Path | None,
        *,
        call_timeout_s: float = 120.0,
        register_atexit: bool = True,
    ) -> None:
        self._python_exe = python_exe
        self._weights_path = weights_path
        self._lib_path = lib_path
        self._call_timeout_s = max(0.05, float(call_timeout_s))
        self._call_lock = threading.Lock()
        self._closed = False
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_file: IO[bytes] | None = None
        self._stderr_stack: ExitStack | None = None
        with self._call_lock:
            self._start_proc_locked()
        if register_atexit:
            atexit.register(self.close)

    def _read_stderr_tail_locked(self) -> str:
        fh = self._stderr_file
        if fh is None:
            return ""
        try:
            fh.flush()
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096), os.SEEK_SET)
            return fh.read(4096).decode("utf-8", errors="replace").strip()[:400]
        except OSError:
            return ""

    @staticmethod
    def _readline_with_timeout(stream: IO[str], timeout_s: float) -> tuple[bool, str]:
        result: list[str] = []
        err_box: list[BaseException] = []

        def _reader() -> None:
            try:
                result.append(stream.readline())
            except BaseException as exc:  # pragma: no cover - defensive pipe read guard
                err_box.append(exc)

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        thread.join(timeout=timeout_s)
        if thread.is_alive():
            return False, ""
        if err_box:
            raise CactusMirageError(
                f"Cactus Mirage worker stdout read failed: {err_box[0]}"
            ) from err_box[0]
        return True, (result[0] if result else "")

    def _close_locked(self, *, force_kill: bool = False) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None:
                with suppress(OSError, RuntimeError, ValueError):
                    if proc.stdin is not None:
                        proc.stdin.close()
                if force_kill:
                    with suppress(OSError):
                        proc.kill()
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=3.0)
                else:
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        with suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=3.0)
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    with suppress(OSError, RuntimeError, ValueError):
                        pipe.close()
        self._stderr_file = None
        stderr_stack = self._stderr_stack
        self._stderr_stack = None
        if stderr_stack is not None:
            with suppress(OSError):
                stderr_stack.close()

    def _start_proc_locked(self) -> None:
        self._close_locked()
        env = {
            **os.environ,
            "CACTUS_TELEMETRY": "0",
            "DO_NOT_TRACK": "1",
            "HF_HUB_OFFLINE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        if self._lib_path is not None:
            env["CACTUS_LIB_PATH"] = str(self._lib_path)
        # File-backed stderr cannot fill a 4 KiB/64 KiB OS pipe buffer and deadlock the worker.
        stderr_stack = ExitStack()
        stderr_fh: IO[bytes] = stderr_stack.enter_context(
            tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115 - owned by stderr_stack
        )
        try:
            proc: subprocess.Popen[str] = subprocess.Popen(
                [
                    str(self._python_exe),
                    "-u",
                    "-c",
                    _MIRAGE_WORKER_CODE,
                    str(self._weights_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_fh,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except OSError as exc:
            stderr_stack.close()
            raise CactusMirageError(f"Failed to spawn Cactus Mirage worker: {exc}") from exc
        self._proc = proc
        self._stderr_file = stderr_fh
        self._stderr_stack = stderr_stack
        if proc.stdout is None:
            self._close_locked()
            raise CactusMirageError("Cactus Mirage worker started without stdout pipe")
        ok, ready_line = self._readline_with_timeout(proc.stdout, self._call_timeout_s)
        if not ok:
            err = self._read_stderr_tail_locked()
            self._close_locked(force_kill=True)
            raise CactusMirageError(
                f"Cactus Mirage worker handshake timed out after {self._call_timeout_s:.1f}s: {err}"
            )
        if not ready_line:
            err = self._read_stderr_tail_locked()
            self._close_locked()
            raise CactusMirageError(f"Cactus Mirage worker failed to start: {err}")
        try:
            ready_doc = json.loads(ready_line)
        except ValueError as exc:
            self._close_locked()
            raise CactusMirageError(
                f"Malformed Mirage worker handshake: {ready_line[:200]}"
            ) from exc
        if not isinstance(ready_doc, Mapping) or not ready_doc.get("ready"):
            self._close_locked()
            raise CactusMirageError(f"Unexpected Mirage worker handshake: {ready_doc!r}")

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._call_lock:
            self._closed = True
            self._close_locked()

    def _call(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        wire = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._call_lock:
            if self._closed:
                raise CactusMirageError("Cactus Mirage worker is closed")
            for attempt in range(2):
                if self._closed:
                    raise CactusMirageError("Cactus Mirage worker is closed")
                if (
                    self._proc is None
                    or self._proc.poll() is not None
                    or self._proc.stdin is None
                    or self._proc.stdout is None
                ):
                    self._start_proc_locked()
                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(wire)
                    proc.stdin.flush()
                except OSError as exc:
                    err = self._read_stderr_tail_locked()
                    self._close_locked()
                    if attempt == 0:
                        continue
                    raise CactusMirageError(
                        f"Cactus Mirage worker write failed: {err or exc}"
                    ) from exc
                ok, resp = self._readline_with_timeout(proc.stdout, self._call_timeout_s)
                if not ok:
                    err = self._read_stderr_tail_locked()
                    self._close_locked(force_kill=True)
                    raise CactusMirageError(
                        f"Cactus Mirage worker timed out after {self._call_timeout_s:.1f}s: {err}"
                    )
                if not resp:
                    err = self._read_stderr_tail_locked()
                    self._close_locked()
                    if attempt == 0:
                        continue
                    raise CactusMirageError(f"Cactus Mirage worker returned empty output: {err}")
                try:
                    parsed = json.loads(resp)
                except ValueError as exc:
                    self._close_locked()
                    raise CactusMirageError(
                        f"Malformed JSON from Mirage worker: {resp[:200]}"
                    ) from exc
                if not isinstance(parsed, Mapping):
                    self._close_locked()
                    raise CactusMirageError(
                        f"Expected JSON object from Mirage worker, got {type(parsed)}"
                    )
                return parsed
            raise CactusMirageError("Cactus Mirage worker failed after restart")

    def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
        h, w = int(image.shape[0]), int(image.shape[1])
        return self._call(
            {
                "op": "describe",
                "width": w,
                "height": h,
                "rgb_b64": base64.b64encode(image.tobytes()).decode("ascii"),
                "settings": settings,
            }
        )

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]:
        h, w = int(image.shape[0]), int(image.shape[1])
        return self._call(
            {
                "op": "extract",
                "width": w,
                "height": h,
                "rgb_b64": base64.b64encode(image.tobytes()).decode("ascii"),
                "form": dict(form),
                "settings": settings,
            }
        )


class _LockedMirageRunner:
    """Thread-safe wrapper serializing calls into an in-process native ``cactus.Mirage``."""

    def __init__(self, inner: MirageRunnerProtocol, lock: threading.Lock) -> None:
        self._inner = inner
        self._lock = lock

    def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
        with self._lock:
            return self._inner.describe(image, **settings)

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]:
        with self._lock:
            return self._inner.extract(image, form, **settings)


class _PooledSubprocessMirageRunner:
    """Bounded thread-safe pool of independent ``_SubprocessMirageRunner`` workers.

    Lazily spawns up to ``pool_size`` isolated subprocess workers in parallel (each with its
    own subprocess and ``_call_lock``), avoiding global lock serialization across strip scans
    and concurrent clip workers while ensuring clean ``atexit`` / ``close()`` teardown.
    """

    def __init__(
        self,
        python_exe: Path,
        weights_path: Path,
        lib_path: Path | None,
        *,
        pool_size: int | None = None,
        call_timeout_s: float = 120.0,
    ) -> None:
        self._python_exe = python_exe
        self._weights_path = weights_path
        self._lib_path = lib_path
        self._pool_size = resolve_mirage_pool_size(pool_size)
        self._call_timeout_s = max(0.05, float(call_timeout_s))
        self._slots = threading.Semaphore(self._pool_size)
        self._state_lock = threading.Lock()
        self._idle: list[_SubprocessMirageRunner] = []
        self._all_workers: list[_SubprocessMirageRunner] = []
        self._closed = False
        atexit.register(self.close)

    @property
    def pool_size(self) -> int:
        return self._pool_size

    @property
    def worker_count(self) -> int:
        with self._state_lock:
            return len(self._all_workers)

    def _acquire(self) -> _SubprocessMirageRunner:
        self._slots.acquire()
        try:
            with self._state_lock:
                if self._closed:
                    raise CactusMirageError("Cactus Mirage worker pool is closed")
                if self._idle:
                    return self._idle.pop()
            # Spawn outside _state_lock so up to pool_size workers start in parallel.
            worker = _SubprocessMirageRunner(
                self._python_exe,
                self._weights_path,
                self._lib_path,
                call_timeout_s=self._call_timeout_s,
                register_atexit=False,
            )
            with self._state_lock:
                if self._closed:
                    worker.close()
                    raise CactusMirageError("Cactus Mirage worker pool is closed")
                self._all_workers.append(worker)
            return worker
        except BaseException:
            self._slots.release()
            raise

    def _release(self, worker: _SubprocessMirageRunner) -> None:
        close_now = False
        try:
            with self._state_lock:
                if self._closed:
                    close_now = True
                else:
                    self._idle.append(worker)
        finally:
            self._slots.release()
        if close_now:
            worker.close()

    def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
        worker = self._acquire()
        try:
            return worker.describe(image, **settings)
        finally:
            self._release(worker)

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]:
        worker = self._acquire()
        try:
            return worker.extract(image, form, **settings)
        finally:
            self._release(worker)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._state_lock:
            if self._closed and not self._all_workers:
                return
            self._closed = True
            workers = list(self._all_workers)
            self._all_workers.clear()
            self._idle.clear()
        for worker in workers:
            with suppress(Exception):
                worker.close()


def close_cached_mirage_runners() -> None:
    """Close and clear all cached Mirage runners/worker pools."""
    with _RUNTIME_LOCK:
        runners = list(_CACHED_MIRAGE.values())
        _CACHED_MIRAGE.clear()
    for inst in runners:
        closer = getattr(inst, "close", None)
        if callable(closer):
            with suppress(Exception):
                closer()


def _probe_worker_cactus(python_exe: Path, *, lib_path: Path | None) -> None:
    env = {
        **os.environ,
        "CACTUS_TELEMETRY": "0",
        "DO_NOT_TRACK": "1",
        "HF_HUB_OFFLINE": "1",
    }
    if lib_path is not None:
        env["CACTUS_LIB_PATH"] = str(lib_path)
    code = (
        "import cactus, cactus._telemetry as t; "
        "assert not t._enabled(), 'telemetry enabled'; "
        "assert hasattr(cactus, 'Mirage')"
    )
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
            timeout=15.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CactusMirageError(f"Cactus worker preflight failed ({python_exe}): {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise CactusMirageError(f"Cactus worker preflight failed ({python_exe}): {detail}")


def preflight_cactus_mirage(
    *,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
    cactus_python: Path | None = None,
) -> tuple[Path, Path | None, str]:
    """Verify Cactus Mirage runtime, telemetry kill-switch, and pinned weights SHA-256."""
    resolved_w, resolved_l = resolve_mirage_paths(weights_path=weights_path, lib_path=lib_path)
    if resolved_w is None:
        raise CactusMirageError(
            f"Cactus Mirage weights not found (checked HAWEDIT_MIRAGE_WEIGHTS, "
            f"{DEFAULT_MIRAGE_WEIGHTS_PATH}, and local cactus cache)"
        )
    digest = verify_mirage_weights(resolved_w, expected_sha256=expected_sha256)
    try:
        _load_cactus_module(lib_path=resolved_l, offline=True)
    except CactusMirageError as inproc_exc:
        if "is not installed" not in str(inproc_exc):
            raise
        worker_py = _resolve_cactus_python(cactus_python)
        if worker_py is None:
            raise
        _probe_worker_cactus(worker_py, lib_path=resolved_l)
    return resolved_w, resolved_l, digest


def _get_mirage_runner(
    *,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
    runner: MirageRunnerProtocol | None = None,
    cactus_python: Path | None = None,
    pool_size: int | None = None,
) -> MirageRunnerProtocol:
    _enforce_zero_telemetry_env(lib_path=lib_path)
    if runner is not None:
        return runner
    eff_pool_size = resolve_mirage_pool_size(pool_size)
    resolved_w, resolved_l, _ = preflight_cactus_mirage(
        weights_path=weights_path,
        lib_path=lib_path,
        expected_sha256=expected_sha256,
        cactus_python=cactus_python,
    )
    lib_key = str(resolved_l.resolve()) if resolved_l else ""
    inproc_key = f"{resolved_w.resolve()}|{lib_key}"
    pool_key = f"{inproc_key}|pool={eff_pool_size}"
    with _RUNTIME_LOCK:
        cached = _CACHED_MIRAGE.get(inproc_key) or _CACHED_MIRAGE.get(pool_key)
        if cached is not None:
            return cached  # type: ignore[no-any-return]
        cache_key = inproc_key
        try:
            cactus_mod = _load_cactus_module(lib_path=resolved_l, offline=True)
            mirage_cls = getattr(cactus_mod, "Mirage", None)
            if mirage_cls is None:
                raise CactusMirageError("Installed cactus package does not expose cactus.Mirage")
            inst: Any = _LockedMirageRunner(mirage_cls(weights=str(resolved_w)), _RUNTIME_LOCK)
        except CactusMirageError as inproc_exc:
            if "is not installed" not in str(inproc_exc):
                raise
            worker_py = _resolve_cactus_python(cactus_python)
            if worker_py is None:
                raise
            inst = _PooledSubprocessMirageRunner(
                worker_py, resolved_w, resolved_l, pool_size=eff_pool_size
            )
            cache_key = pool_key
        except Exception as exc:
            raise CactusMirageError(f"Failed to initialize Cactus Mirage: {exc}") from exc
        _CACHED_MIRAGE[cache_key] = inst
        return inst  # type: ignore[no-any-return]


def _normalize_box(
    raw_box: Any, width: int, height: int
) -> tuple[float, float, float, float] | None:
    if isinstance(raw_box, Mapping):
        if all(k in raw_box for k in ("x0", "y0", "x1", "y1")):
            coords = [raw_box["x0"], raw_box["y0"], raw_box["x1"], raw_box["y1"]]
        elif all(k in raw_box for k in ("xmin", "ymin", "xmax", "ymax")):
            coords = [raw_box["xmin"], raw_box["ymin"], raw_box["xmax"], raw_box["ymax"]]
        elif all(k in raw_box for k in ("x", "y", "w", "h")):
            if any(isinstance(raw_box[k], bool) for k in ("x", "y", "w", "h")):
                return None
            try:
                x_v, y_v = float(raw_box["x"]), float(raw_box["y"])
                coords = [x_v, y_v, x_v + float(raw_box["w"]), y_v + float(raw_box["h"])]
            except (TypeError, ValueError):
                return None
        else:
            return None
    elif (
        isinstance(raw_box, Sequence) and not isinstance(raw_box, str | bytes) and len(raw_box) == 4
    ):
        coords = list(raw_box)
    else:
        return None
    if any(isinstance(c, bool) for c in coords):
        return None
    try:
        vals = [float(c) for c in coords]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    x0, y0, x1, y1 = vals
    # Mirage natively emits [0..1000] milli-normalized boxes; larger values fall back to pixels.
    max_coord = max(abs(x0), abs(y0), abs(x1), abs(y1))
    if max_coord > 1.001:
        if max_coord <= 1000.5:
            x0, y0, x1, y1 = x0 / 1000.0, y0 / 1000.0, x1 / 1000.0, y1 / 1000.0
        else:
            w_f = max(1.0, float(width))
            h_f = max(1.0, float(height))
            x0, y0, x1, y1 = x0 / w_f, y0 / h_f, x1 / w_f, y1 / h_f
    x0 = max(0.0, min(1.0, x0))
    y0 = max(0.0, min(1.0, y0))
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    if x1 <= x0 + 1e-4 or y1 <= y0 + 1e-4:
        return None
    return (round(x0, 5), round(y0, 5), round(x1, 5), round(y1, 5))


def _parse_mirage_describe(raw: Mapping[str, Any], width: int, height: int) -> MirageFrameAnalysis:
    objects: list[MirageObjectBox] = []
    raw_objs = raw.get("objects")
    if isinstance(raw_objs, Sequence) and not isinstance(raw_objs, str | bytes):
        for item in raw_objs:
            if not isinstance(item, Mapping):
                continue
            label = str(item.get("label") or item.get("name") or item.get("class") or "").strip()
            if not label:
                continue
            box = _normalize_box(
                item.get("bbox") or item.get("box") or item.get("rect"), width, height
            )
            if box is None:
                continue
            conf_raw = item.get("confidence", item.get("conf", item.get("score", 0.75)))
            if isinstance(conf_raw, bool):
                conf = 0.75
            else:
                try:
                    conf_val = float(conf_raw)
                except (TypeError, ValueError):
                    conf_val = 0.75
                conf = max(0.0, min(1.0, conf_val)) if math.isfinite(conf_val) else 0.75
            objects.append(MirageObjectBox(label=label, box=box, confidence=conf))

    text_lines: list[str] = []
    raw_text = raw.get("text")
    if isinstance(raw_text, str) and raw_text.strip():
        text_lines.append(" ".join(raw_text.split()))
    elif isinstance(raw_text, Sequence) and not isinstance(raw_text, bytes):
        for t_item in raw_text:
            if isinstance(t_item, str) and t_item.strip():
                text_lines.append(" ".join(t_item.split()))
            elif isinstance(t_item, Mapping):
                txt = str(
                    t_item.get("string") or t_item.get("text") or t_item.get("content") or ""
                ).strip()
                if txt:
                    text_lines.append(" ".join(txt.split()))

    events: list[str] = []
    raw_events = raw.get("events")
    if isinstance(raw_events, Sequence) and not isinstance(raw_events, str | bytes):
        for ev in raw_events:
            if isinstance(ev, str) and ev.strip():
                events.append(" ".join(ev.split()))
            elif isinstance(ev, Mapping):
                ev_txt = str(
                    ev.get("label") or ev.get("description") or ev.get("event") or ""
                ).strip()
                if ev_txt:
                    events.append(" ".join(ev_txt.split()))

    relations: list[str] = []
    raw_rels = raw.get("relations")
    if isinstance(raw_rels, Sequence) and not isinstance(raw_rels, str | bytes):
        for rel in raw_rels:
            if isinstance(rel, str) and rel.strip():
                relations.append(" ".join(rel.split()))
            elif isinstance(rel, Mapping):
                rel_txt = str(
                    rel.get("relation") or rel.get("predicate") or rel.get("description") or ""
                ).strip()
                if rel_txt:
                    relations.append(" ".join(rel_txt.split()))

    summary = str(raw.get("summary") or raw.get("caption") or raw.get("description") or "").strip()
    if not summary:
        parts: list[str] = []
        if objects:
            parts.append(", ".join(dict.fromkeys(o.label for o in objects[:6])))
        if events:
            parts.append("; ".join(events[:3]))
        summary = " | ".join(parts)
    return MirageFrameAnalysis(
        objects=tuple(objects),
        latin_text_lines=tuple(text_lines),
        events=tuple(events),
        relations=tuple(relations),
        summary=summary,
    )


def _decode_media_middle_rgb(media_path: Path) -> NDArray[np.uint8]:
    """Decode an image or middle video frame as a contiguous uint8 RGB array via OpenCV."""
    if not media_path.is_file():
        raise CactusMirageError(f"Media file not found for Mirage inspection: {media_path}")
    if media_path.suffix.lower() in _IMAGE_EXTS:
        bgr = cv2.imread(str(media_path), cv2.IMREAD_COLOR)
        if bgr is None or bgr.size == 0:
            raise CactusMirageError(f"Failed to decode image for Mirage: {media_path}")
        return np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint8)
    cap = cv2.VideoCapture(str(media_path))
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total > 1:
            cap.set(cv2.CAP_PROP_POS_FRAMES, float(total // 2))
        ok, bgr = cap.read()
        if (not ok or bgr is None) and total > 1:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0.0)
            ok, bgr = cap.read()
    finally:
        cap.release()
    if not ok or bgr is None or bgr.size == 0:
        raise CactusMirageError(f"Failed to decode video frame for Mirage: {media_path}")
    return np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint8)


def _extract_form_map(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("form", "fields", "extracted"):
        nested = raw.get(key)
        if isinstance(nested, Mapping):
            return nested
    return raw


def _extract_form_value(
    form_vals: Mapping[str, Any], key: str, *, min_prob: float = 0.78
) -> str | None:
    """Unwrap Mirage's ``{"value": ..., "probabilities": {...}}`` or plain string field."""
    entry = form_vals.get(key)
    if isinstance(entry, str) and entry.strip():
        return entry.strip().lower()
    if isinstance(entry, Mapping):
        val = entry.get("value")
        if not isinstance(val, str) or not val.strip():
            return None
        probs = entry.get("probabilities")
        if isinstance(probs, Mapping):
            raw_p = probs.get(val)
            if raw_p is not None:
                if isinstance(raw_p, bool):
                    return None
                try:
                    prob_val = float(raw_p)
                except (TypeError, ValueError):
                    return None
                if not math.isfinite(prob_val) or prob_val < min_prob:
                    return None
        return val.strip().lower()
    return None


def _dominant_region_from_objects(objects: Sequence[MirageObjectBox]) -> str:
    if not objects:
        return "center"
    top = max(objects, key=lambda o: (o.box[2] - o.box[0]) * (o.box[3] - o.box[1]))
    cx = (top.box[0] + top.box[2]) * 0.5
    cy = (top.box[1] + top.box[3]) * 0.5
    if (top.box[2] - top.box[0]) * (top.box[3] - top.box[1]) >= 0.65:
        return "full_frame"
    if cy < 0.35:
        return "top"
    if cy > 0.68:
        return "bottom"
    if cx < 0.35:
        return "left"
    if cx > 0.65:
        return "right"
    return "center"


def audit_broll_frame_with_mirage(
    media_path: Path,
    query_en: str,
    *,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
    runner: MirageRunnerProtocol | None = None,
    max_latin_text_tokens: int = 4,
    use_form_extract: bool = False,
) -> MirageBRollVerdict:
    """Audit a B-roll image or video middle frame on CPU for watermarks, clutter, and tags."""
    rgb = _decode_media_middle_rgb(media_path)
    h, w = int(rgb.shape[0]), int(rgb.shape[1])
    model = _get_mirage_runner(
        weights_path=weights_path,
        lib_path=lib_path,
        expected_sha256=expected_sha256,
        runner=runner,
    )
    try:
        desc_raw = model.describe(
            rgb,
            sections=["objects", "text", "events"],
            fields=["bbox"],
        )
        form_raw: Mapping[str, Any] = model.extract(rgb, _BROLL_QA_FORM) if use_form_extract else {}
    except Exception as exc:
        raise CactusMirageError(f"Mirage B-roll audit failed on {media_path}: {exc}") from exc

    analysis = _parse_mirage_describe(desc_raw if isinstance(desc_raw, Mapping) else {}, w, h)
    form_vals = _extract_form_map(form_raw if isinstance(form_raw, Mapping) else {})

    raw_quality = _extract_form_value(form_vals, "framing_quality") or "clean_cinematic"
    # Deterministic Laplacian variance catches dead-blurry/blank frames cleanly in ~1 ms.
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    framing_quality: Literal["clean_cinematic", "cluttered", "blurry_or_bad"]
    if raw_quality == "blurry_or_bad" or (lap_var < 6.0 and not analysis.objects):
        framing_quality = "blurry_or_bad"
    elif raw_quality == "cluttered":
        framing_quality = "cluttered"
    else:
        framing_quality = "clean_cinematic"
    form_clutter = _extract_form_value(form_vals, "has_watermark_or_ui_clutter") == "yes"
    dominant_region = _extract_form_value(
        form_vals, "dominant_subject_region"
    ) or _dominant_region_from_objects(analysis.objects)

    joined_text = " ".join(analysis.latin_text_lines)
    has_watermark = bool(joined_text and _WATERMARK_RE.search(joined_text) is not None)
    latin_tokens = _WORD_TOKEN_RE.findall(joined_text.lower())
    excessive_text = len(latin_tokens) >= max_latin_text_tokens
    has_text_clutter = has_watermark or excessive_text or form_clutter

    q_tokens = set(_WORD_TOKEN_RE.findall(query_en.lower()))
    tag_tokens = set(_WORD_TOKEN_RE.findall(" ".join((*analysis.tags, analysis.summary)).lower()))
    overlap = len(q_tokens & tag_tokens)
    subject_match: Literal["yes", "partial", "no"]
    if not q_tokens or overlap >= min(2, len(q_tokens)):
        subject_match = "yes"
    elif overlap >= 1:
        subject_match = "partial"
    else:
        subject_match = "no"

    reasons: list[str] = []
    if has_watermark:
        reasons.append(f"watermark detected ({joined_text[:60]!r})")
    elif excessive_text:
        reasons.append(f"heavy Latin text clutter ({len(latin_tokens)} tokens)")
    elif form_clutter:
        reasons.append("UI/watermark clutter flagged by Mirage form")
    if framing_quality == "blurry_or_bad":
        reasons.append("blurry or low-quality framing")

    passed = not reasons
    return MirageBRollVerdict(
        passed=passed,
        has_text_clutter=has_text_clutter,
        framing_quality=framing_quality,
        subject_match=subject_match,
        dominant_region=dominant_region,
        detected_tags=analysis.tags,
        reason="; ".join(reasons) if reasons else "clean visual frame verified by Mirage CPU",
    )


def tag_local_broll_asset_with_mirage(
    asset_path: Path,
    *,
    persist_provenance: bool = True,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
    runner: MirageRunnerProtocol | None = None,
) -> tuple[str, ...]:
    """Extract Mirage object/event tags for a local B-roll asset and cache in provenance."""
    prov_path = asset_path.with_name(f"{asset_path.name}.provenance.json")
    existing_doc: dict[str, Any] | None = None
    if prov_path.is_file():
        try:
            loaded = json.loads(prov_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_doc = loaded
                cached_tags = loaded.get("mirage_tags")
                if isinstance(cached_tags, list) and cached_tags:
                    return tuple(str(t).strip().lower() for t in cached_tags if str(t).strip())
        except (OSError, ValueError):
            existing_doc = None

    rgb = _decode_media_middle_rgb(asset_path)
    h, w = int(rgb.shape[0]), int(rgb.shape[1])
    model = _get_mirage_runner(
        weights_path=weights_path,
        lib_path=lib_path,
        expected_sha256=expected_sha256,
        runner=runner,
    )
    try:
        desc_raw = model.describe(rgb, sections=["objects", "events"], fields=["bbox"])
    except Exception as exc:
        raise CactusMirageError(f"Mirage local tagging failed on {asset_path}: {exc}") from exc
    analysis = _parse_mirage_describe(desc_raw if isinstance(desc_raw, Mapping) else {}, w, h)
    tags = analysis.tags
    if persist_provenance and existing_doc is not None and tags:
        updated = dict(existing_doc)
        updated["mirage_tags"] = list(tags)
        write_text_atomic(prov_path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
    return tags


def _classify_obstacle_kind(label: str) -> ProtectedRegionKind | None:
    low = label.strip().lower()
    if not low or low in _IGNORED_BG_LABELS:
        return None
    toks = set(_WORD_TOKEN_RE.findall(low))
    if toks & _GRAPHIC_LABELS:
        return ProtectedRegionKind.GRAPHIC_OR_CHART
    if toks & _DEMO_LABELS:
        return ProtectedRegionKind.DEMONSTRATION
    if toks & _FOREGROUND_TABLE_LABELS:
        return ProtectedRegionKind.TABLE_OBJECT
    return None


def _validate_crop_source_size(
    crop_source_size: tuple[int, int] | None,
) -> tuple[int, int] | None:
    if crop_source_size is None:
        return None
    if len(crop_source_size) != 2:
        raise CactusMirageError(
            f"crop_source_size must be a (width, height) pair, got {crop_source_size!r}"
        )
    src_w, src_h = crop_source_size
    if type(src_w) is not int or type(src_h) is not int or src_w <= 0 or src_h <= 0:
        raise CactusMirageError(
            f"crop_source_size dimensions must be positive ints, got {crop_source_size!r}"
        )
    return (src_w, src_h)


def _apply_mirage_crop(
    bgr: NDArray[np.uint8],
    active_crop: tuple[int, int, int, int, int, int],
    crop_source_size: tuple[int, int] | None,
) -> NDArray[np.uint8]:
    """Apply an exact or proportionally scaled crop window, failing loudly on out-of-bounds."""
    fh, fw = int(bgr.shape[0]), int(bgr.shape[1])
    _, _, cx, cy, cw_px, ch_px = active_crop
    if cx < 0 or cy < 0 or cw_px <= 0 or ch_px <= 0:
        raise CactusMirageError(
            f"Invalid Mirage crop window ({cx}, {cy}, {cw_px}, {ch_px}): "
            "origin must be >= 0 and dimensions must be > 0"
        )
    if crop_source_size is not None:
        src_w, src_h = crop_source_size
        if cx + cw_px > src_w or cy + ch_px > src_h:
            raise CactusMirageError(
                f"Mirage crop window ({cx}, {cy}, {cw_px}, {ch_px}) exceeds "
                f"crop_source_size ({src_w}x{src_h})"
            )
        sx = fw / float(src_w)
        sy = fh / float(src_h)
        x0 = max(0, min(fw - 1, int(round(cx * sx))))
        y0 = max(0, min(fh - 1, int(round(cy * sy))))
        x1 = max(x0 + 1, min(fw, int(round((cx + cw_px) * sx))))
        y1 = max(y0 + 1, min(fh, int(round((cy + ch_px) * sy))))
        return bgr[y0:y1, x0:x1]
    if cx + cw_px > fw or cy + ch_px > fh:
        raise CactusMirageError(
            f"Mirage crop window ({cx}, {cy}, {cw_px}, {ch_px}) exceeds decoded frame size "
            f"({fw}x{fh}); pass crop_source_size=(src_w, src_h) to scale proportionally "
            "(zero silent clamping)"
        )
    return bgr[cy : cy + ch_px, cx : cx + cw_px]


def analyze_video_keyframes_with_mirage(
    video_mp4: Path,
    duration_ms: int,
    *,
    sample_step_ms: int = 2_000,
    max_samples: int = 24,
    crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
    crop_source_size: tuple[int, int] | None = None,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
    runner: MirageRunnerProtocol | None = None,
    pool_size: int | None = None,
) -> MirageVideoScanResult:
    """Sample clip keyframes on CPU with Mirage to emit safe-zone obstacles and VLM context."""
    if not video_mp4.is_file() or duration_ms <= 0:
        raise CactusMirageError(f"Invalid video input for Mirage keyframe scan: {video_mp4}")
    if sample_step_ms <= 0 or max_samples <= 0:
        raise CactusMirageError("sample_step_ms and max_samples must be positive")
    validated_source_size = _validate_crop_source_size(crop_source_size)

    model = _get_mirage_runner(
        weights_path=weights_path,
        lib_path=lib_path,
        expected_sha256=expected_sha256,
        runner=runner,
        pool_size=pool_size,
    )
    eff_step = max(sample_step_ms, int(math.ceil(duration_ms / float(max_samples))))
    sample_times = list(range(eff_step // 2, duration_ms, eff_step))[:max_samples]
    if not sample_times:
        sample_times = [duration_ms // 2]

    def _run_keyframe_describe(frame_rgb: NDArray[np.uint8], t_ms_val: int) -> Mapping[str, Any]:
        try:
            raw = model.describe(
                frame_rgb,
                sections=["objects", "text", "events"],
                fields=["bbox"],
            )
        except Exception as exc:
            raise CactusMirageError(f"Mirage keyframe scan failed at {t_ms_val} ms: {exc}") from exc
        return raw if isinstance(raw, Mapping) else {}

    max_workers = model.pool_size if isinstance(model, _PooledSubprocessMirageRunner) else 1
    use_parallel = max_workers > 1 and len(sample_times) > 1

    cap = cv2.VideoCapture(str(video_mp4))
    obstacles: list[ProtectedContentRegion] = []
    sv6d_lines: list[str] = []
    all_tags: list[str] = []
    frames_scanned = 0

    def _consume_keyframe(idx_s: int, t_ms: int, cw: int, ch: int, raw: Mapping[str, Any]) -> None:
        nonlocal frames_scanned
        frames_scanned += 1
        analysis = _parse_mirage_describe(raw, cw, ch)
        for tag in analysis.tags:
            if tag not in all_tags:
                all_tags.append(tag)
        win_s = max(0, t_ms - eff_step // 2)
        win_e = min(duration_ms, t_ms + eff_step // 2)
        if win_e <= win_s:
            win_e = min(duration_ms, win_s + 1)
        for oi, obj in enumerate(analysis.objects):
            if obj.confidence < 0.45:
                continue
            kind = _classify_obstacle_kind(obj.label)
            if kind is None:
                continue
            area = (obj.box[2] - obj.box[0]) * (obj.box[3] - obj.box[1])
            if not (0.01 <= area <= 0.28):
                continue
            slug = re.sub(r"[^a-z0-9]+", "_", obj.label.lower()).strip("_")[:16] or "obj"
            obstacles.append(
                ProtectedContentRegion(
                    region_id=f"mirage_{idx_s}_{oi}_{slug}",
                    kind=kind,
                    box=obj.box,
                    importance=min(1.0, max(0.5, obj.confidence)),
                    description=f"Mirage detected {obj.label}",
                    start_ms=win_s,
                    end_ms=win_e,
                )
            )
        if analysis.summary and len(sv6d_lines) < 6:
            sv6d_lines.append(f"subject | {t_ms / 1000.0:.1f} | {analysis.summary[:160]}")

    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames <= 0:
            raise CactusMirageError(f"Video contains no decodable frames: {video_mp4}")
        pending: deque[tuple[int, int, int, int, Future[Mapping[str, Any]]]] = deque()
        with ExitStack() as stack:
            executor = (
                stack.enter_context(ThreadPoolExecutor(max_workers=max_workers))
                if use_parallel
                else None
            )
            try:
                for idx_s, t_ms in enumerate(sample_times):
                    frame_no = (
                        min(total_frames - 1, max(0, int(round((t_ms / 1000.0) * fps))))
                        if fps > 0.0
                        else min(
                            total_frames - 1,
                            int(round((t_ms / float(duration_ms)) * (total_frames - 1))),
                        )
                    )
                    cap.set(cv2.CAP_PROP_POS_FRAMES, float(frame_no))
                    ok, bgr = cap.read()
                    if not ok or bgr is None or bgr.size == 0:
                        continue
                    active_crop = next(
                        (cw for cw in crop_windows if cw[0] <= t_ms < cw[1]),
                        None,
                    )
                    if active_crop is not None:
                        bgr = _apply_mirage_crop(
                            np.asarray(bgr, dtype=np.uint8), active_crop, validated_source_size
                        )
                    rgb = np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint8)
                    ch, cw = int(rgb.shape[0]), int(rgb.shape[1])
                    if executor is None:
                        _consume_keyframe(idx_s, t_ms, cw, ch, _run_keyframe_describe(rgb, t_ms))
                    else:
                        fut = executor.submit(_run_keyframe_describe, rgb, t_ms)
                        pending.append((idx_s, t_ms, cw, ch, fut))
                        if len(pending) >= max_workers * 2:
                            p_idx, p_t, p_cw, p_ch, p_fut = pending.popleft()
                            _consume_keyframe(p_idx, p_t, p_cw, p_ch, p_fut.result())
                while pending:
                    p_idx, p_t, p_cw, p_ch, p_fut = pending.popleft()
                    _consume_keyframe(p_idx, p_t, p_cw, p_ch, p_fut.result())
            except BaseException:
                for _, _, _, _, f in pending:
                    f.cancel()
                raise
    finally:
        cap.release()

    if frames_scanned == 0:
        raise CactusMirageError(f"Mirage scanned 0 keyframes from {video_mp4}")
    return MirageVideoScanResult(
        sv6d_lines=tuple(sv6d_lines),
        protected_regions=tuple(obstacles),
        tags=tuple(all_tags),
        frames_scanned=frames_scanned,
    )


class MirageClipFrameCache:
    """Thread-safe per-clip memo so awareness and saliency share ONE Mirage keyframe scan."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[Any, ...], MirageVideoScanResult] = {}
        self._key_locks: dict[tuple[Any, ...], threading.Lock] = {}
        self._generation = 0
        self._hits = 0
        self._misses = 0

    @property
    def hits(self) -> int:
        with self._lock:
            return self._hits

    @property
    def misses(self) -> int:
        with self._lock:
            return self._misses

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._entries.clear()
            self._key_locks.clear()
            self._hits = 0
            self._misses = 0

    def get_or_analyze(
        self,
        video_mp4: Path,
        duration_ms: int,
        *,
        sample_step_ms: int = 2_000,
        max_samples: int = 24,
        crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
        crop_source_size: tuple[int, int] | None = None,
        weights_path: Path | None = None,
        lib_path: Path | None = None,
        expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
        runner: MirageRunnerProtocol | None = None,
    ) -> MirageVideoScanResult:
        """Return cached Mirage clip scan or run ``analyze_video_keyframes_with_mirage`` once."""
        if not video_mp4.is_file():
            raise CactusMirageError(f"Invalid video input for Mirage keyframe scan: {video_mp4}")
        st = video_mp4.stat()
        key: tuple[Any, ...] = (
            str(video_mp4.resolve()),
            st.st_size,
            st.st_mtime_ns,
            duration_ms,
            sample_step_ms,
            max_samples,
            tuple(crop_windows),
            crop_source_size,
        )
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._hits += 1
                return cached
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        # Serialize only identical keys so distinct clips run concurrently across the pool.
        with key_lock:
            with self._lock:
                cached = self._entries.get(key)
                if cached is not None:
                    self._hits += 1
                    return cached
                gen = self._generation
            result = analyze_video_keyframes_with_mirage(
                video_mp4,
                duration_ms,
                sample_step_ms=sample_step_ms,
                max_samples=max_samples,
                crop_windows=crop_windows,
                crop_source_size=crop_source_size,
                weights_path=weights_path,
                lib_path=lib_path,
                expected_sha256=expected_sha256,
                runner=runner,
            )
            with self._lock:
                if self._generation == gen:
                    self._entries[key] = result
                    self._misses += 1
            return result


@dataclass(frozen=True, slots=True)
class MirageStripEntry:
    """One coarse episode-level visual pulse sample returned by Cactus Mirage (D-425)."""

    t_ms: int
    objects: tuple[str, ...]
    events: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "t_ms": self.t_ms,
            "objects": list(self.objects),
            "events": list(self.events),
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MirageStripEntry:
        raw_objs = data.get("objects")
        raw_evs = data.get("events")
        return cls(
            t_ms=int(data["t_ms"]),
            objects=(
                tuple(str(x) for x in raw_objs if str(x).strip())
                if isinstance(raw_objs, list)
                else ()
            ),
            events=(
                tuple(str(x) for x in raw_evs if str(x).strip())
                if isinstance(raw_evs, list)
                else ()
            ),
            summary=str(data.get("summary", "")).strip(),
        )


def scan_episode_strip_with_mirage(
    video_mp4: Path,
    duration_ms: int,
    *,
    step_ms: int = 15_000,
    max_width: int = 480,
    max_samples: int = 160,
    cache_dir: Path | None = None,
    proxy_video: Path | None = None,
    weights_path: Path | None = None,
    lib_path: Path | None = None,
    expected_sha256: str | None = MIRAGE_EXPECTED_SHA256,
    runner: MirageRunnerProtocol | None = None,
    pool_size: int | None = None,
) -> tuple[MirageStripEntry, ...]:
    """Scan a coarse 480p visual strip across an entire episode on CPU with atomic disk cache.

    Downscales keyframes to ``<= max_width`` (``INTER_AREA``) before IPC and queries only
    ``sections=["objects", "events"]`` (skipping ``bbox`` and ``extract()``) across the
    bounded Mirage worker pool with ``CACTUS_TELEMETRY=0`` and 0 MB GPU VRAM (D-425). When
    ``proxy_video`` is supplied (e.g. a 640p H.264 GOP-25 ``EpisodeMediaProxy``), frames are
    decoded from the fast proxy while preserving the source-video cache identity.
    """
    if not video_mp4.is_file() or duration_ms <= 0:
        raise CactusMirageError(f"Invalid video input for Mirage episode strip: {video_mp4}")
    if proxy_video is not None and not proxy_video.is_file():
        raise CactusMirageError(
            f"Mirage episode strip proxy video not found: {proxy_video} (zero silent fallback)"
        )
    if step_ms <= 0 or max_samples <= 0:
        raise CactusMirageError("step_ms and max_samples must be positive")
    if max_width < 64:
        raise CactusMirageError(f"max_width must be >= 64, got {max_width}")
    eff_pool_size = resolve_mirage_pool_size(pool_size)

    cache_file: Path | None = None
    source_sha: str | None = None
    if cache_dir is not None:
        if os.path.lexists(cache_dir):
            dir_st = os.lstat(cache_dir)
            if stat.S_ISLNK(dir_st.st_mode) or is_reparse_point(dir_st):
                raise CactusMirageError(
                    f"Refusing symlink/reparse Mirage strip cache_dir: {cache_dir}"
                )
        source_sha = cached_file_sha256(video_mp4)
        key_raw = (
            f"v1|{source_sha}|{MIRAGE_MODEL_REVISION}|"
            f"{duration_ms}|{step_ms}|{max_width}|{max_samples}"
        ).encode()
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"mirage-strip-{hashlib.sha256(key_raw).hexdigest()[:24]}.json"
        if os.path.lexists(cache_file):
            cf_st = os.lstat(cache_file)
            if stat.S_ISLNK(cf_st.st_mode) or is_reparse_point(cf_st):
                raise CactusMirageError(
                    f"Refusing symlink/reparse Mirage strip cache file: {cache_file}"
                )
            if stat.S_ISREG(cf_st.st_mode) and cf_st.st_size <= 2_000_000:
                try:
                    saved = json.loads(cache_file.read_text(encoding="utf-8"))
                    if (
                        isinstance(saved, Mapping)
                        and saved.get("version") == 1
                        and saved.get("source_sha256") == source_sha
                        and saved.get("model_revision") == MIRAGE_MODEL_REVISION
                        and saved.get("duration_ms") == duration_ms
                        and isinstance(saved.get("entries"), list)
                    ):
                        return tuple(
                            MirageStripEntry.from_dict(row)
                            for row in saved["entries"]
                            if isinstance(row, Mapping) and "t_ms" in row
                        )
                except (OSError, ValueError, TypeError, KeyError):
                    pass

    model = _get_mirage_runner(
        weights_path=weights_path,
        lib_path=lib_path,
        expected_sha256=expected_sha256,
        runner=runner,
        pool_size=eff_pool_size,
    )
    eff_step = max(step_ms, int(math.ceil(duration_ms / float(max_samples))))
    sample_times = list(range(eff_step // 2, duration_ms, eff_step))[:max_samples]
    if not sample_times:
        sample_times = [duration_ms // 2]

    def _run_strip_describe(frame_rgb: NDArray[np.uint8], t_ms_val: int) -> Mapping[str, Any]:
        try:
            raw = model.describe(frame_rgb, sections=["objects", "events"])
        except Exception as exc:
            raise CactusMirageError(
                f"Mirage episode strip scan failed at {t_ms_val} ms: {exc}"
            ) from exc
        return raw if isinstance(raw, Mapping) else {}

    if isinstance(model, _PooledSubprocessMirageRunner):
        max_workers = model.pool_size
    elif isinstance(model, _LockedMirageRunner):
        max_workers = 1
    else:
        max_workers = eff_pool_size
    use_parallel = max_workers > 1 and len(sample_times) > 1

    decode_path = proxy_video if proxy_video is not None else video_mp4
    cap = cv2.VideoCapture(str(decode_path))
    entries: list[MirageStripEntry] = []
    frames_scanned = 0

    def _append_strip_entry(t_ms_val: int, cw: int, ch: int, raw: Mapping[str, Any]) -> None:
        nonlocal frames_scanned
        frames_scanned += 1
        analysis = _parse_mirage_describe(raw, cw, ch)
        obj_labels = tuple(dict.fromkeys(o.label for o in analysis.objects if o.label))[:6]
        entries.append(
            MirageStripEntry(
                t_ms=t_ms_val,
                objects=obj_labels,
                events=analysis.events[:4],
                summary=analysis.summary[:120],
            )
        )

    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames <= 0:
            raise CactusMirageError(f"Video contains no decodable frames: {decode_path}")
        cur_frame = -1
        last_bgr: NDArray[np.uint8] | None = None
        pending: deque[tuple[int, int, int, Future[Mapping[str, Any]]]] = deque()
        with ExitStack() as stack:
            executor = (
                stack.enter_context(ThreadPoolExecutor(max_workers=max_workers))
                if use_parallel
                else None
            )
            try:
                for t_ms in sample_times:
                    frame_no = (
                        min(total_frames - 1, max(0, int(round((t_ms / 1000.0) * fps))))
                        if fps > 0.0
                        else min(
                            total_frames - 1,
                            int(round((t_ms / float(duration_ms)) * (total_frames - 1))),
                        )
                    )
                    if frame_no == cur_frame and last_bgr is not None:
                        bgr = last_bgr
                    else:
                        if cur_frame >= 0 and 0 < frame_no - cur_frame <= 30:
                            while cur_frame < frame_no - 1 and cap.grab():
                                cur_frame += 1
                        else:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, float(frame_no))
                            cur_frame = frame_no - 1
                        ok, raw_bgr = cap.read()
                        if not ok or raw_bgr is None or raw_bgr.size == 0:
                            cur_frame = -1
                            continue
                        cur_frame += 1
                        bgr = np.asarray(raw_bgr, dtype=np.uint8)
                        last_bgr = bgr
                    fh, fw = int(bgr.shape[0]), int(bgr.shape[1])
                    if fw > max_width and fh > 0:
                        new_h = max(2, int(round(fh * (max_width / float(fw)))))
                        bgr = np.asarray(
                            cv2.resize(bgr, (max_width, new_h), interpolation=cv2.INTER_AREA),
                            dtype=np.uint8,
                        )
                    rgb = np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint8)
                    ch, cw = int(rgb.shape[0]), int(rgb.shape[1])
                    t_int = int(t_ms)
                    if executor is None:
                        _append_strip_entry(t_int, cw, ch, _run_strip_describe(rgb, t_int))
                    else:
                        fut = executor.submit(_run_strip_describe, rgb, t_int)
                        pending.append((t_int, cw, ch, fut))
                        if len(pending) >= max_workers * 2:
                            p_t, p_cw, p_ch, p_fut = pending.popleft()
                            _append_strip_entry(p_t, p_cw, p_ch, p_fut.result())
                while pending:
                    p_t, p_cw, p_ch, p_fut = pending.popleft()
                    _append_strip_entry(p_t, p_cw, p_ch, p_fut.result())
            except BaseException:
                for _, _, _, f in pending:
                    f.cancel()
                raise
    finally:
        cap.release()

    if frames_scanned == 0:
        raise CactusMirageError(f"Mirage scanned 0 frames from {video_mp4}")

    result = tuple(entries)
    if cache_file is not None:
        payload = {
            "version": 1,
            "source_sha256": source_sha or cached_file_sha256(video_mp4),
            "model_revision": MIRAGE_MODEL_REVISION,
            "duration_ms": duration_ms,
            "step_ms": step_ms,
            "max_width": max_width,
            "entries": [e.to_dict() for e in result],
        }
        write_text_atomic(cache_file, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return result
