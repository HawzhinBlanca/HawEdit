"""HawEdit V9 Team Preflight Diagnostic ``doctor`` (D-391).

Fast (< 3 s), read-only subsystem preflight checks returning both structured JSON
(``DoctorReport.to_dict()``) and a clean CLI checklist (``format_doctor_report``):

1. ``gpu_nvenc``: queries ``nvidia-smi`` + FFmpeg ``h264_nvenc`` probe.
2. ``ffmpeg_rtl``: locates FFmpeg via ``find_ffmpeg()`` + ``assert_rtl_stack``.
3. ``skia_harfbuzz``: verifies ``skia`` + ``uharfbuzz`` imports + Vazirmatn Kurdish coverage.
4. ``wsl_asr``: probes ``127.0.0.1:8000/health`` and ``127.0.0.1:8001/health`` (2 s timeout).
5. ``gemini_director``: checks ``GEMINI_API_KEY`` presence (never prints or returns secret).
6. ``local_omni_director``: probes ``HAWEDIT_OMNI_URL`` / ``127.0.0.1:1234/v1/models``.
7. ``disk_space``: verifies free GB on work/output drive (warns if ``< 10 GB``).

Stdlib + existing HawEdit modules only; zero silent fallbacks; zero side effects.
"""

from __future__ import annotations

import concurrent.futures
import importlib
import json
import math
import os
import platform
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.captions import (
    FontCoverageError,
    MissingRtlStack,
    _default_fonts_dir,
    assert_font_covers_kurdish,
    assert_rtl_stack,
    find_ffmpeg,
)
from hawedit.credentials import GEMINI_API_KEY, read_credential
from hawedit.http_transport import open_without_redirects, validate_local_endpoint_url
from hawedit.render import Encoder, encoder_available, linked_libraries
from hawedit.v8.director import DEFAULT_OMNI_URL, OMNI_URL_ENV
from hawedit.wsl_setup import WslRuntimeError, configured_wsl_runtime, package_digest

__all__ = [
    "CORE_PRODUCTION_CHECKS",
    "DEFAULT_HTTP_TIMEOUT_S",
    "DEFAULT_MIN_DISK_GB",
    "DEFAULT_MIN_PRIMARY_VRAM_MIB",
    "DEFAULT_WSL_ASR_URLS",
    "DoctorCheck",
    "DoctorReport",
    "DoctorStatus",
    "format_doctor_report",
    "probe_hyperframes_readiness",
    "run_v8_doctor",
]

DoctorStatus = Literal["ok", "warn", "fail"]

DEFAULT_WSL_ASR_URLS: Final[tuple[str, ...]] = (
    "http://127.0.0.1:8000/health",
    "http://127.0.0.1:8001/health",
)
DEFAULT_MIN_DISK_GB: Final[float] = 10.0
DEFAULT_MIN_PRIMARY_VRAM_MIB: Final[int] = 4096
DEFAULT_HTTP_TIMEOUT_S: Final[float] = 2.0
CORE_PRODUCTION_CHECKS: Final[tuple[str, ...]] = (
    "ffmpeg_rtl",
    "skia_harfbuzz",
    "disk_space",
)

_MAX_PROBE_BYTES: Final[int] = 64 * 1024
_SUBPROCESS_TIMEOUT_S: Final[float] = 2.0
_GIB: Final[float] = float(1024**3)
_VAZIRMATN_CANDIDATES: Final[tuple[str, ...]] = (
    "Vazirmatn-ExtraBold.ttf",
    "Vazirmatn.ttf",
)


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Single read-only subsystem preflight probe result."""

    name: str
    status: DoctorStatus
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("DoctorCheck.name must be non-empty")
        if self.status not in ("ok", "warn", "fail"):
            raise ValueError(f"Invalid DoctorCheck.status: {self.status!r}")
        if not math.isfinite(self.elapsed_ms) or self.elapsed_ms < 0.0:
            raise ValueError(f"DoctorCheck.elapsed_ms must be finite >= 0, got {self.elapsed_ms!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize this check to a JSON-safe dictionary."""
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "details": dict(self.details),
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregated V8/V9 team preflight report."""

    checks: tuple[DoctorCheck, ...]
    ready_for_production: bool
    elapsed_ms: float
    gpu_note: str
    hyperframes: DoctorCheck | None = None
    wsl_asr_receipt: DoctorCheck | None = None
    vram_headroom: DoctorCheck | None = None
    local_vlm_4b: DoctorCheck | None = None
    cactus_mirage: DoctorCheck | None = None
    broll_providers: DoctorCheck | None = None

    def get(self, name: str) -> DoctorCheck | None:
        """Look up a check by its canonical name."""
        for check in self.checks:
            if check.name == name:
                return check
        for extra in (
            self.hyperframes,
            self.wsl_asr_receipt,
            self.vram_headroom,
            self.local_vlm_4b,
            self.cactus_mirage,
            self.broll_providers,
        ):
            if extra is not None and extra.name == name:
                return extra
        return None

    def displayed_checks(self) -> tuple[DoctorCheck, ...]:
        """Return every check rendered in the CLI checklist, without duplicates."""
        seen = {c.name for c in self.checks}
        extras = tuple(
            extra
            for extra in (
                self.vram_headroom,
                self.wsl_asr_receipt,
                self.local_vlm_4b,
                self.cactus_mirage,
                self.broll_providers,
            )
            if extra is not None and extra.name not in seen
        )
        return self.checks + extras

    def summary_counts(self) -> dict[str, int]:
        """Return ok/warn/fail totals across every check rendered in the CLI checklist."""
        displayed = self.displayed_checks()
        return {
            "ok": sum(1 for c in displayed if c.status == "ok"),
            "warn": sum(1 for c in displayed if c.status == "warn"),
            "fail": sum(1 for c in displayed if c.status == "fail"),
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full doctor report to structured JSON."""
        checks_list = [c.to_dict() for c in self.checks]
        return {
            "ready_for_production": self.ready_for_production,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "gpu_note": self.gpu_note,
            # Core 7-check counts match `checks` for V9 JSON contract compatibility.
            "counts": {
                "ok": sum(1 for c in self.checks if c.status == "ok"),
                "warn": sum(1 for c in self.checks if c.status == "warn"),
                "fail": sum(1 for c in self.checks if c.status == "fail"),
            },
            # Totals including vram_headroom and wsl_asr_receipt shown in the checklist.
            "summary_counts": self.summary_counts(),
            "checks": checks_list,
            "checks_by_name": {c.name: c.to_dict() for c in self.checks},
            "hyperframes": self.hyperframes.to_dict() if self.hyperframes is not None else None,
            "wsl_asr_receipt": (
                self.wsl_asr_receipt.to_dict() if self.wsl_asr_receipt is not None else None
            ),
            "vram_headroom": (
                self.vram_headroom.to_dict() if self.vram_headroom is not None else None
            ),
            "local_vlm_4b": (
                self.local_vlm_4b.to_dict() if self.local_vlm_4b is not None else None
            ),
            "cactus_mirage": (
                self.cactus_mirage.to_dict() if self.cactus_mirage is not None else None
            ),
            "broll_providers": (
                self.broll_providers.to_dict() if self.broll_providers is not None else None
            ),
            "gpu_schedule": (
                dict(self.vram_headroom.details["gpu_schedule"])
                if self.vram_headroom is not None
                and isinstance(self.vram_headroom.details.get("gpu_schedule"), Mapping)
                else None
            ),
        }


def _bounded_text(raw: str, limit: int = 200) -> str:
    printable = "".join(ch if ch.isprintable() else " " for ch in raw)
    collapsed = " ".join(printable.split())
    if len(collapsed) > limit:
        return f"{collapsed[: limit - 3]}..."
    return collapsed


def _normalize_models_url(raw_url: str) -> str:
    clean = validate_local_endpoint_url(raw_url, label="doctor.omni_url", require_loopback=True)
    if clean.endswith("/models"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/models"
    return f"{clean}/v1/models"


def _probe_http_json(
    url: str, *, timeout_s: float
) -> tuple[int, dict[str, Any] | None, str | None]:
    """Perform a read-only GET probe with redirect refusal and bounded body read."""
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with open_without_redirects(req, timeout=timeout_s) as resp:
            status = int(resp.status)
            raw = resp.read(_MAX_PROBE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return int(exc.code), None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return 0, None, _bounded_text(str(exc))

    text = raw[:_MAX_PROBE_BYTES].decode("utf-8", errors="replace")
    if status != 200:
        return status, None, f"HTTP {status}: {_bounded_text(text)}"
    try:
        decoded: object = json.loads(text)
    except ValueError as exc:
        return status, None, f"invalid JSON: {exc}"
    if not isinstance(decoded, dict):
        return status, None, f"expected JSON object, got {type(decoded).__name__}"
    return status, decoded, None


def _query_nvidia_smi(
    *, timeout_s: float = _SUBPROCESS_TIMEOUT_S
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Query NVIDIA GPU names and total/free MiB via ``nvidia-smi``."""
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,memory.total,memory.free",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_s,
        )
    except FileNotFoundError:
        return False, [], "nvidia-smi not found on PATH"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, [], _bounded_text(str(exc))

    if proc.returncode != 0:
        detail = _bounded_text(proc.stderr or proc.stdout)
        return False, [], f"nvidia-smi exited {proc.returncode}: {detail}"

    gpus: list[dict[str, Any]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            idx = int(parts[0])
            name = parts[1]
            total_mib = int(float(parts[2]))
            free_mib = int(float(parts[3]))
        except ValueError:
            continue
        gpus.append(
            {
                "index": idx,
                "name": name,
                "memory_total_mib": total_mib,
                "memory_free_mib": free_mib,
            }
        )
    return True, gpus, None


def _run_ffmpeg_buildconf(
    binary: Path, *, timeout_s: float = _SUBPROCESS_TIMEOUT_S
) -> tuple[bool, str, str]:
    """Return ``(ok, buildconf_output, linked_libs_output)`` for ``binary``."""
    try:
        proc = subprocess.run(
            [str(binary), "-hide_banner", "-buildconf"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc), ""
    if proc.returncode != 0:
        return False, _bounded_text(proc.stderr or proc.stdout), ""
    linked = linked_libraries(binary) if platform.system() == "Linux" else ""
    return True, proc.stdout + proc.stderr, linked


def _import_module(module_name: str) -> Any:
    return importlib.import_module(module_name)


def _check_gpu_nvenc(ffmpeg_bin: Path | None) -> tuple[DoctorCheck, str]:
    t0 = time.perf_counter()
    smi_ok, gpus, smi_err = _query_nvidia_smi()
    nvenc_ok = False
    if ffmpeg_bin is not None and ffmpeg_bin.is_file():
        nvenc_ok = encoder_available(Encoder.NVENC, ffmpeg_bin)

    elapsed = (time.perf_counter() - t0) * 1000.0
    if nvenc_ok and gpus:
        gpu_desc = "; ".join(
            f"GPU {g['index']}: {g['name']} "
            f"({g['memory_free_mib']}/{g['memory_total_mib']} MiB free)"
            for g in gpus
        )
        plural = "GPU" if len(gpus) == 1 else "GPUs"
        gpu_note = f"NVENC ready on {gpus[0]['name']} ({len(gpus)} {plural})"
        return (
            DoctorCheck(
                name="gpu_nvenc",
                status="ok",
                summary=f"h264_nvenc ready - {gpu_desc}",
                details={
                    "gpus": gpus,
                    "nvenc_available": True,
                    "nvidia_smi_ok": True,
                    "cpu_fallback_note": "hardware NVENC active",
                },
                elapsed_ms=elapsed,
            ),
            gpu_note,
        )
    if nvenc_ok:
        gpu_note = "NVENC ready (nvidia-smi unavailable)"
        return (
            DoctorCheck(
                name="gpu_nvenc",
                status="ok",
                summary="h264_nvenc ready (nvidia-smi unavailable)",
                details={
                    "gpus": [],
                    "nvenc_available": True,
                    "nvidia_smi_ok": False,
                    "nvidia_smi_error": smi_err,
                    "cpu_fallback_note": "hardware NVENC active",
                },
                elapsed_ms=elapsed,
            ),
            gpu_note,
        )

    if gpus:
        reason = "FFmpeg missing" if ffmpeg_bin is None else "FFmpeg h264_nvenc probe failed"
        gpu_note = f"GPU detected ({gpus[0]['name']}) but {reason} - explicit CPU libx264 required"
        return (
            DoctorCheck(
                name="gpu_nvenc",
                status="warn",
                summary=(
                    f"GPU detected ({len(gpus)}) but {reason}; explicit --encoder libx264 required"
                ),
                details={
                    "gpus": gpus,
                    "nvenc_available": False,
                    "nvidia_smi_ok": smi_ok,
                    "cpu_fallback_note": gpu_note,
                },
                elapsed_ms=elapsed,
            ),
            gpu_note,
        )

    gpu_note = "No NVIDIA GPU / h264_nvenc unavailable - explicit CPU libx264 required"
    return (
        DoctorCheck(
            name="gpu_nvenc",
            status="warn",
            summary=(
                f"No NVIDIA GPU or h264_nvenc available ({smi_err or 'CPU only'}); "
                "explicit --encoder libx264 required"
            ),
            details={
                "gpus": [],
                "nvenc_available": False,
                "nvidia_smi_ok": smi_ok,
                "nvidia_smi_error": smi_err,
                "cpu_fallback_note": gpu_note,
            },
            elapsed_ms=elapsed,
        ),
        gpu_note,
    )


def _check_ffmpeg_rtl(ffmpeg_bin: Path | None) -> DoctorCheck:
    t0 = time.perf_counter()
    if ffmpeg_bin is None or not ffmpeg_bin.is_file():
        return DoctorCheck(
            name="ffmpeg_rtl",
            status="fail",
            summary=(
                "FFmpeg binary not found; run bash scripts/fetch-ffmpeg.sh or set HAWEDIT_FFMPEG"
            ),
            details={"ffmpeg_path": str(ffmpeg_bin) if ffmpeg_bin is not None else None},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    ok, buildconf, linked = _run_ffmpeg_buildconf(ffmpeg_bin)
    if not ok:
        return DoctorCheck(
            name="ffmpeg_rtl",
            status="fail",
            summary=f"FFmpeg at {ffmpeg_bin} failed -buildconf: {buildconf}",
            details={"ffmpeg_path": str(ffmpeg_bin), "error": buildconf},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    try:
        report = assert_rtl_stack(buildconf, linked)
    except MissingRtlStack as exc:
        return DoctorCheck(
            name="ffmpeg_rtl",
            status="fail",
            summary=f"FFmpeg missing Kurdish RTL stack: {_bounded_text(str(exc))}",
            details={"ffmpeg_path": str(ffmpeg_bin), "error": str(exc)},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    return DoctorCheck(
        name="ffmpeg_rtl",
        status="ok",
        summary=f"FFmpeg RTL stack verified (libass + HarfBuzz + FriBidi) at {ffmpeg_bin.name}",
        details={
            "ffmpeg_path": str(ffmpeg_bin),
            "libass": report.libass,
            "harfbuzz": report.harfbuzz,
            "fribidi": report.fribidi,
            "harfbuzz_source": report.harfbuzz_source,
            "fribidi_source": report.fribidi_source,
        },
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _resolve_vazirmatn_font(fonts_dir: Path) -> Path | None:
    for filename in _VAZIRMATN_CANDIDATES:
        candidate = fonts_dir / filename
        if candidate.is_file():
            return candidate
    return None


def _check_skia_harfbuzz(fonts_dir: Path | None) -> DoctorCheck:
    t0 = time.perf_counter()
    skia_ok = False
    skia_ver: str | None = None
    hb_ok = False
    hb_ver: str | None = None
    import_errors: list[str] = []

    try:
        skia_mod = _import_module("skia")
        skia_ok = True
        raw_ver = getattr(skia_mod, "__version__", None)
        skia_ver = str(raw_ver) if raw_ver is not None else None
    except Exception as exc:
        import_errors.append(f"skia: {_bounded_text(str(exc))}")

    try:
        hb_mod = _import_module("uharfbuzz")
        hb_ok = True
        raw_hb = getattr(hb_mod, "__version__", None)
        hb_ver = str(raw_hb) if raw_hb is not None else None
    except Exception as exc:
        import_errors.append(f"uharfbuzz: {_bounded_text(str(exc))}")

    resolved_fonts_dir = fonts_dir if fonts_dir is not None else _default_fonts_dir()
    font_path = _resolve_vazirmatn_font(resolved_fonts_dir)

    if not skia_ok or not hb_ok:
        return DoctorCheck(
            name="skia_harfbuzz",
            status="fail",
            summary=f"Missing Skia/HarfBuzz runtime: {'; '.join(import_errors)}",
            details={
                "skia_available": skia_ok,
                "skia_version": skia_ver,
                "uharfbuzz_available": hb_ok,
                "uharfbuzz_version": hb_ver,
                "font_path": str(font_path) if font_path is not None else None,
                "kurdish_coverage": False,
                "errors": import_errors,
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    if font_path is None:
        expected = ", ".join(str(resolved_fonts_dir / f) for f in _VAZIRMATN_CANDIDATES)
        return DoctorCheck(
            name="skia_harfbuzz",
            status="fail",
            summary=f"Vazirmatn font missing in {resolved_fonts_dir}",
            details={
                "skia_available": True,
                "skia_version": skia_ver,
                "uharfbuzz_available": True,
                "uharfbuzz_version": hb_ver,
                "font_path": None,
                "expected_candidates": expected,
                "kurdish_coverage": False,
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    try:
        assert_font_covers_kurdish(font_path)
    except (FontCoverageError, OSError, ValueError) as exc:
        return DoctorCheck(
            name="skia_harfbuzz",
            status="fail",
            summary=(
                f"Font {font_path.name} failed Kurdish glyph coverage: {_bounded_text(str(exc))}"
            ),
            details={
                "skia_available": True,
                "skia_version": skia_ver,
                "uharfbuzz_available": True,
                "uharfbuzz_version": hb_ver,
                "font_path": str(font_path),
                "kurdish_coverage": False,
                "error": str(exc),
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    return DoctorCheck(
        name="skia_harfbuzz",
        status="ok",
        summary=(
            f"skia {skia_ver or 'ok'} + uharfbuzz {hb_ver or 'ok'} ready; "
            f"{font_path.name} covers Sorani Kurdish"
        ),
        details={
            "skia_available": True,
            "skia_version": skia_ver,
            "uharfbuzz_available": True,
            "uharfbuzz_version": hb_ver,
            "font_path": str(font_path),
            "kurdish_coverage": True,
        },
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _check_wsl_asr(
    urls: Sequence[str],
    *,
    timeout_s: float,
) -> DoctorCheck:
    t0 = time.perf_counter()
    if not urls:
        return DoctorCheck(
            name="wsl_asr",
            status="warn",
            summary="No WSL ASR health endpoints configured",
            details={"endpoints": [], "healthy_count": 0, "total_count": 0},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def _probe_one(url: str) -> dict[str, Any]:
        try:
            validated_url = validate_local_endpoint_url(
                url, label="doctor.wsl_asr", require_loopback=True
            )
        except ValueError as exc:
            return {
                "url": url,
                "ok": False,
                "http_status": 0,
                "status": None,
                "model": None,
                "device": None,
                "vram_allocated_gb": None,
                "error": _bounded_text(str(exc)),
            }
        status, body, err = _probe_http_json(validated_url, timeout_s=timeout_s)
        ok = status == 200 and body is not None
        return {
            "url": validated_url,
            "ok": ok,
            "http_status": status,
            "status": body.get("status") if isinstance(body, Mapping) else None,
            "model": body.get("model") if isinstance(body, Mapping) else None,
            "device": body.get("device") if isinstance(body, Mapping) else None,
            "vram_allocated_gb": body.get("vram_allocated_gb")
            if isinstance(body, Mapping)
            else None,
            "error": err,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as pool:
        endpoints = list(pool.map(_probe_one, urls))

    healthy = [ep for ep in endpoints if ep["ok"]]
    elapsed = (time.perf_counter() - t0) * 1000.0
    details = {
        "endpoints": endpoints,
        "healthy_count": len(healthy),
        "total_count": len(endpoints),
    }

    if len(healthy) == len(endpoints):
        models = sorted({str(ep["model"]) for ep in healthy if ep.get("model")})
        model_note = f" ({', '.join(models)})" if models else ""
        return DoctorCheck(
            name="wsl_asr",
            status="ok",
            summary=f"WSL ASR healthy on {len(healthy)}/{len(endpoints)} endpoints{model_note}",
            details=details,
            elapsed_ms=elapsed,
        )

    if healthy:
        up_urls = ", ".join(str(ep["url"]) for ep in healthy)
        return DoctorCheck(
            name="wsl_asr",
            status="warn",
            summary=f"WSL ASR partially healthy ({len(healthy)}/{len(endpoints)} up: {up_urls})",
            details=details,
            elapsed_ms=elapsed,
        )

    return DoctorCheck(
        name="wsl_asr",
        status="warn",
        summary=(
            f"WSL ASR unreachable on 0/{len(endpoints)} endpoints "
            "(existing transcripts still usable)"
        ),
        details=details,
        elapsed_ms=elapsed,
    )


def _check_gemini_director(
    *,
    live_check: bool = False,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> DoctorCheck:
    t0 = time.perf_counter()
    try:
        secret = read_credential(GEMINI_API_KEY)
    except (OSError, UnicodeError) as exc:
        return DoctorCheck(
            name="gemini_director",
            status="warn",
            summary=f"{GEMINI_API_KEY} credential store unreadable: {_bounded_text(str(exc))}",
            details={
                "configured": False,
                "credential_name": GEMINI_API_KEY,
                "error": _bounded_text(str(exc)),
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    cleaned_secret = secret.strip() if secret else ""
    if not cleaned_secret:
        return DoctorCheck(
            name="gemini_director",
            status="warn",
            summary=f"{GEMINI_API_KEY} not configured (cloud Gemini director unavailable)",
            details={"configured": False, "credential_name": GEMINI_API_KEY},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    if not live_check:
        return DoctorCheck(
            name="gemini_director",
            status="ok",
            summary=f"{GEMINI_API_KEY} configured (secret redacted)",
            details={"configured": True, "credential_name": GEMINI_API_KEY},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    # D-417: Optional live zero-token model metadata probe to catch revoked keys or quota blocks.
    from hawedit.v8.director import DEFAULT_GEMINI_DIRECTOR_MODEL

    probe_url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{DEFAULT_GEMINI_DIRECTOR_MODEL}"
    )
    req = urllib.request.Request(
        probe_url,
        headers={"x-goog-api-key": cleaned_secret, "Accept": "application/json"},
        method="GET",
    )
    try:
        with open_without_redirects(req, timeout=timeout_s) as resp:
            http_status = int(resp.status)
            resp.read(4096)
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        elapsed = (time.perf_counter() - t0) * 1000.0
        if http_status in (401, 403):
            return DoctorCheck(
                name="gemini_director",
                status="fail",
                summary=f"{GEMINI_API_KEY} live auth rejected (HTTP {http_status})",
                details={
                    "configured": True,
                    "live_checked": True,
                    "http_status": http_status,
                    "credential_name": GEMINI_API_KEY,
                },
                elapsed_ms=elapsed,
            )
        if http_status == 429:
            return DoctorCheck(
                name="gemini_director",
                status="warn",
                summary=f"{GEMINI_API_KEY} live check rate-limited / quota exhausted (HTTP 429)",
                details={
                    "configured": True,
                    "live_checked": True,
                    "http_status": http_status,
                    "credential_name": GEMINI_API_KEY,
                },
                elapsed_ms=elapsed,
            )
        return DoctorCheck(
            name="gemini_director",
            status="warn",
            summary=f"{GEMINI_API_KEY} live probe returned HTTP {http_status}",
            details={
                "configured": True,
                "live_checked": True,
                "http_status": http_status,
                "credential_name": GEMINI_API_KEY,
            },
            elapsed_ms=elapsed,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return DoctorCheck(
            name="gemini_director",
            status="warn",
            summary=f"{GEMINI_API_KEY} live probe unreachable: {_bounded_text(str(exc))}",
            details={
                "configured": True,
                "live_checked": True,
                "error": _bounded_text(str(exc)),
                "credential_name": GEMINI_API_KEY,
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    return DoctorCheck(
        name="gemini_director",
        status="ok",
        summary=f"{GEMINI_API_KEY} configured & live auth verified (HTTP {http_status})",
        details={
            "configured": True,
            "live_checked": True,
            "http_status": http_status,
            "credential_name": GEMINI_API_KEY,
        },
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _check_local_omni_director(
    omni_url: str | None,
    *,
    timeout_s: float,
) -> DoctorCheck:
    t0 = time.perf_counter()
    raw_url = (
        (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
        if omni_url is None
        else omni_url.strip()
    )
    try:
        models_url = _normalize_models_url(raw_url)
    except ValueError as exc:
        return DoctorCheck(
            name="local_omni_director",
            status="warn",
            summary=f"Invalid local Omni URL: {_bounded_text(str(exc))}",
            details={
                "url": raw_url,
                "reachable": False,
                "http_status": 0,
                "models": [],
                "embedding_models_filtered": 0,
                "error": str(exc),
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    status, body, err = _probe_http_json(models_url, timeout_s=timeout_s)
    elapsed = (time.perf_counter() - t0) * 1000.0
    if status != 200 or body is None:
        return DoctorCheck(
            name="local_omni_director",
            status="warn",
            summary=(
                f"Local Omni/LM Studio server unreachable at {models_url} "
                f"({err or f'HTTP {status}'})"
            ),
            details={
                "url": models_url,
                "reachable": False,
                "http_status": status,
                "models": [],
                "embedding_models_filtered": 0,
                "error": err,
            },
            elapsed_ms=elapsed,
        )

    raw_models = body.get("data")
    if not isinstance(raw_models, list):
        return DoctorCheck(
            name="local_omni_director",
            status="warn",
            summary=f"Local server at {models_url} returned /models without 'data' list",
            details={
                "url": models_url,
                "reachable": True,
                "http_status": status,
                "models": [],
                "embedding_models_filtered": 0,
                "error": "missing data list",
            },
            elapsed_ms=elapsed,
        )

    models: list[str] = []
    embed_count = 0
    for item in raw_models:
        if not isinstance(item, Mapping):
            continue
        mid = item.get("id")
        if not isinstance(mid, str) or not mid.strip():
            continue
        clean_id = mid.strip()
        if "embed" in clean_id.lower():
            embed_count += 1
        else:
            models.append(clean_id)

    details = {
        "url": models_url,
        "reachable": True,
        "http_status": status,
        "models": models,
        "embedding_models_filtered": embed_count,
        "error": None,
    }
    if not models:
        return DoctorCheck(
            name="local_omni_director",
            status="warn",
            summary=f"Local server reachable at {models_url} but 0 non-embedding models loaded",
            details=details,
            elapsed_ms=elapsed,
        )

    preview = ", ".join(models[:4])
    suffix = f" (+{len(models) - 4} more)" if len(models) > 4 else ""
    return DoctorCheck(
        name="local_omni_director",
        status="ok",
        summary=f"Local LLM ready at {models_url} ({len(models)} model(s): {preview}{suffix})",
        details=details,
        elapsed_ms=elapsed,
    )


def _resolve_existing_dir(work_dir: Path | None) -> Path:
    if work_dir is None:
        return Path.cwd()
    candidate = work_dir.expanduser()
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    return candidate if candidate.exists() else Path.cwd()


def _check_disk_space(work_dir: Path | None, *, min_disk_gb: float) -> DoctorCheck:
    t0 = time.perf_counter()
    target = _resolve_existing_dir(work_dir)
    try:
        usage = shutil.disk_usage(target)
    except OSError as exc:
        return DoctorCheck(
            name="disk_space",
            status="fail",
            summary=f"Unable to read disk space for {target}: {_bounded_text(str(exc))}",
            details={"path": str(target), "min_free_gb": min_disk_gb, "error": str(exc)},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    free_gb = usage.free / _GIB
    total_gb = usage.total / _GIB
    used_gb = usage.used / _GIB
    elapsed = (time.perf_counter() - t0) * 1000.0
    details = {
        "path": str(target),
        "free_gb": round(free_gb, 2),
        "total_gb": round(total_gb, 2),
        "used_gb": round(used_gb, 2),
        "min_free_gb": min_disk_gb,
    }
    if free_gb < min_disk_gb:
        return DoctorCheck(
            name="disk_space",
            status="warn",
            summary=f"Low disk space: {free_gb:.1f} GB free on {target} (< {min_disk_gb:.1f} GB)",
            details=details,
            elapsed_ms=elapsed,
        )
    return DoctorCheck(
        name="disk_space",
        status="ok",
        summary=f"{free_gb:.1f} GB free / {total_gb:.1f} GB total on {target}",
        details=details,
        elapsed_ms=elapsed,
    )


def probe_hyperframes_readiness() -> DoctorCheck:
    """Read-only probe for local Node.js, HyperFrames CLI, gsap.min.js, and Chrome (D-396)."""
    from hawedit.v8.hyperframes_subs import (
        find_hyperframes_chrome,
        find_hyperframes_cli,
        find_vendored_gsap,
    )

    t0 = time.perf_counter()
    node_bin = shutil.which("node")
    cli_path = find_hyperframes_cli()
    gsap_path = find_vendored_gsap(cli_path) if cli_path is not None else None
    chrome_path = find_hyperframes_chrome()
    elapsed = (time.perf_counter() - t0) * 1000.0
    details = {
        "node_path": node_bin,
        "cli_path": str(cli_path) if cli_path is not None else None,
        "gsap_path": str(gsap_path) if gsap_path is not None else None,
        "chrome_path": str(chrome_path) if chrome_path is not None else None,
    }
    if node_bin and cli_path is not None and gsap_path is not None and chrome_path is not None:
        return DoctorCheck(
            name="hyperframes",
            status="ok",
            summary=f"HyperFrames ready ({cli_path.name} + node + {chrome_path.name})",
            details=details,
            elapsed_ms=elapsed,
        )
    missing = [
        part
        for part, present in (
            ("node", bool(node_bin)),
            ("hyperframes CLI", cli_path is not None),
            ("vendored gsap.min.js", gsap_path is not None),
            ("Chrome/Chromium", chrome_path is not None),
        )
        if not present
    ]
    return DoctorCheck(
        name="hyperframes",
        status="warn",
        summary=f"HyperFrames optional engine unavailable (missing: {', '.join(missing)})",
        details=details,
        elapsed_ms=elapsed,
    )


def _summarize_gpu_schedule(
    gpus: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute a read-only 3 GiB reserve GPU schedule summary via ``hawedit.gpu_scheduler``."""
    from hawedit.gpu_scheduler import (
        DEFAULT_GPU_RESERVE_MIB,
        GpuDeviceState,
        GpuJobSpec,
        GpuScheduleError,
        schedule_gpu_jobs,
    )

    devices: list[GpuDeviceState] = []
    for gpu in gpus:
        try:
            total_mib = int(gpu.get("memory_total_mib", 0))
            free_mib = int(gpu.get("memory_free_mib", 0))
            if total_mib <= 0:
                continue
            devices.append(
                GpuDeviceState(
                    device_id=int(gpu.get("index", len(devices))),
                    total_mib=total_mib,
                    free_mib=max(0, min(total_mib, free_mib)),
                    name=str(gpu.get("name") or f"GPU {len(devices)}"),
                )
            )
        except (GpuScheduleError, TypeError, ValueError):
            continue

    usable_by_device = {
        str(dev.device_id): dev.usable_mib(DEFAULT_GPU_RESERVE_MIB) for dev in devices
    }
    if not devices:
        return {
            "reserve_mib": DEFAULT_GPU_RESERVE_MIB,
            "device_usable_mib": usable_by_device,
            "schedulable": False,
            "wave_count": 0,
            "serialized": False,
            "assignments": [],
            "reason": "no_nvidia_gpu_detected",
        }

    probe_jobs = (
        GpuJobSpec(job_id="speech_asr", role="speech", cap_mib=4096, min_required_mib=1024),
        GpuJobSpec(job_id="nvenc_render", role="render", cap_mib=2048, min_required_mib=512),
        GpuJobSpec(job_id="yunet_asd", role="cpu_detector", cap_mib=0, min_required_mib=0),
    )
    try:
        plan = schedule_gpu_jobs(devices, probe_jobs, reserve_mib=DEFAULT_GPU_RESERVE_MIB)
        return {
            "reserve_mib": plan.reserve_mib,
            "device_usable_mib": {str(k): int(v) for k, v in plan.device_usable_mib.items()},
            "schedulable": True,
            "wave_count": plan.wave_count,
            "serialized": plan.serialized,
            "assignments": [
                {
                    "job_id": a.job_id,
                    "role": a.role,
                    "wave": a.wave,
                    "device_id": a.device_id,
                    "allocated_mib": a.allocated_mib,
                }
                for a in plan.assignments
            ],
            "reason": None,
        }
    except GpuScheduleError as exc:
        return {
            "reserve_mib": DEFAULT_GPU_RESERVE_MIB,
            "device_usable_mib": usable_by_device,
            "schedulable": False,
            "wave_count": 0,
            "serialized": False,
            "assignments": [],
            "reason": _bounded_text(str(exc)),
        }


def _check_vram_headroom(
    gpus: Sequence[Mapping[str, Any]],
    *,
    min_primary_free_mib: int = DEFAULT_MIN_PRIMARY_VRAM_MIB,
) -> DoctorCheck:
    """Report combined free VRAM from already-probed GPU telemetry (zero extra nvidia-smi)."""
    t0 = time.perf_counter()
    gpu_schedule = _summarize_gpu_schedule(gpus)
    if not gpus:
        return DoctorCheck(
            name="vram_headroom",
            status="warn",
            summary=(
                "No NVIDIA GPU VRAM telemetry available; pass --no-local-vlm to prevent "
                "CPU-offload crawl"
            ),
            details={
                "gpu_count": 0,
                "primary_gpu": None,
                "primary_free_mib": 0,
                "primary_total_mib": 0,
                "combined_free_mib": 0,
                "combined_total_mib": 0,
                "min_primary_free_mib": min_primary_free_mib,
                "recommend_no_local_vlm": True,
                "gpu_schedule": gpu_schedule,
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    from hawedit.v8.visual_aware import MIN_LOCAL_VLM_FREE_VRAM_MIB

    primary = min(gpus, key=lambda g: int(g.get("index", 0)))
    primary_name = str(primary.get("name", "GPU 0"))
    primary_free_mib = int(primary.get("memory_free_mib", 0))
    primary_total_mib = int(primary.get("memory_total_mib", 0))
    best = max(gpus, key=lambda g: (int(g.get("memory_free_mib", 0)), int(g.get("index", 0))))
    best_name = str(best.get("name", primary_name))
    best_free_mib = int(best.get("memory_free_mib", 0))
    combined_free_mib = sum(int(g.get("memory_free_mib", 0)) for g in gpus)
    combined_total_mib = sum(int(g.get("memory_total_mib", 0)) for g in gpus)
    local_vlm_ready = best_free_mib >= MIN_LOCAL_VLM_FREE_VRAM_MIB
    low_headroom = primary_free_mib < min_primary_free_mib or not local_vlm_ready
    details: dict[str, Any] = {
        "gpu_count": len(gpus),
        "primary_gpu": primary_name,
        "primary_free_mib": primary_free_mib,
        "primary_total_mib": primary_total_mib,
        "best_gpu": best_name,
        "best_free_mib": best_free_mib,
        "min_local_vlm_free_mib": MIN_LOCAL_VLM_FREE_VRAM_MIB,
        "local_vlm_ready": local_vlm_ready,
        "combined_free_mib": combined_free_mib,
        "combined_total_mib": combined_total_mib,
        "min_primary_free_mib": min_primary_free_mib,
        "recommend_no_local_vlm": low_headroom,
        "gpu_schedule": gpu_schedule,
    }
    elapsed = (time.perf_counter() - t0) * 1000.0
    if low_headroom:
        return DoctorCheck(
            name="vram_headroom",
            status="warn",
            summary=(
                f"Low GPU VRAM headroom: primary {primary_name} has "
                f"{primary_free_mib}/{primary_total_mib} MiB free, best GPU {best_name} has "
                f"{best_free_mib} MiB free (need >= {min_primary_free_mib} MiB primary and "
                f">= {MIN_LOCAL_VLM_FREE_VRAM_MIB} MiB on best GPU for local 4B VLM; combined "
                f"{combined_free_mib}/{combined_total_mib} MiB across {len(gpus)} GPU(s)); "
                "pass --no-local-vlm to prevent CPU-offload crawl"
            ),
            details=details,
            elapsed_ms=elapsed,
        )
    return DoctorCheck(
        name="vram_headroom",
        status="ok",
        summary=(
            f"VRAM headroom OK: {combined_free_mib}/{combined_total_mib} MiB combined free "
            f"across {len(gpus)} GPU(s) (primary {primary_name}: {primary_free_mib} MiB free)"
        ),
        details=details,
        elapsed_ms=elapsed,
    )


def _safe_package_digest(pkg_dir: Path) -> tuple[str | None, str | None]:
    try:
        return package_digest(pkg_dir), None
    except (OSError, RuntimeError, WslRuntimeError) as exc:
        return None, _bounded_text(str(exc))


def _check_wsl_asr_receipt(
    wsl_asr_running: bool,
    *,
    digest_result: tuple[str | None, str | None] | None = None,
) -> DoctorCheck:
    """Verify the canonical WSL ASR ``.ready`` receipt matches the host package digest."""
    t0 = time.perf_counter()
    pkg_dir = Path(__file__).resolve().parents[1]
    sync_cmd = "python -m hawedit.wsl_setup"
    digest, digest_err = (
        digest_result if digest_result is not None else _safe_package_digest(pkg_dir)
    )
    if digest is None:
        return DoctorCheck(
            name="wsl_asr_receipt",
            status="warn",
            summary=(
                f"WSL ASR digest receipt unavailable ({digest_err or 'digest error'}); "
                f"sync with '{sync_cmd}' (hawedit-asr-setup)"
            ),
            details={
                "source_sha256": None,
                "source_prefix": None,
                "ready_path": None,
                "receipt_present": False,
                "digest_matched": False,
                "wsl_asr_running": wsl_asr_running,
                "sync_command": sync_cmd,
                "error": digest_err,
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    prefix = digest[:16]
    try:
        runtime_root = configured_wsl_runtime(package_dir=pkg_dir)
    except (OSError, WslRuntimeError) as exc:
        err = _bounded_text(str(exc))
        return DoctorCheck(
            name="wsl_asr_receipt",
            status="warn",
            summary=f"WSL ASR runtime root invalid ({err}); sync with '{sync_cmd}'",
            details={
                "source_sha256": digest,
                "source_prefix": prefix,
                "ready_path": None,
                "receipt_present": False,
                "digest_matched": False,
                "wsl_asr_running": wsl_asr_running,
                "sync_command": sync_cmd,
                "error": err,
            },
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    ready_path = runtime_root / "sources" / prefix / ".ready"
    details: dict[str, Any] = {
        "source_sha256": digest,
        "source_prefix": prefix,
        "ready_path": str(ready_path),
        "receipt_present": False,
        "digest_matched": False,
        "wsl_asr_running": wsl_asr_running,
        "sync_command": sync_cmd,
    }
    if ready_path.is_file() and not ready_path.is_symlink():
        details["receipt_present"] = True
        try:
            doc = json.loads(ready_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            details["error"] = _bounded_text(str(exc))
            return DoctorCheck(
                name="wsl_asr_receipt",
                status="warn",
                summary=(
                    f"WSL ASR .ready receipt unreadable for {prefix}; "
                    f"sync with '{sync_cmd}' (hawedit-asr-setup)"
                ),
                details=details,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
        receipt_sha = doc.get("source_sha256") if isinstance(doc, Mapping) else None
        if receipt_sha == digest:
            details["digest_matched"] = True
            details["sync_command"] = None
            return DoctorCheck(
                name="wsl_asr_receipt",
                status="ok",
                summary=f"WSL ASR .ready receipt synced for source digest {prefix}",
                details=details,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
        details["receipt_sha256"] = receipt_sha
        return DoctorCheck(
            name="wsl_asr_receipt",
            status="warn",
            summary=(
                f"WSL ASR .ready receipt digest mismatch for {prefix}; "
                f"sync with '{sync_cmd}' (hawedit-asr-setup)"
            ),
            details=details,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    elapsed = (time.perf_counter() - t0) * 1000.0
    if wsl_asr_running:
        return DoctorCheck(
            name="wsl_asr_receipt",
            status="warn",
            summary=(
                f"WSL ASR running without .ready receipt for source {prefix}; "
                f"sync with '{sync_cmd}' (hawedit-asr-setup)"
            ),
            details=details,
            elapsed_ms=elapsed,
        )
    return DoctorCheck(
        name="wsl_asr_receipt",
        status="warn",
        summary=(
            f"WSL ASR offline and no .ready receipt for source {prefix}; "
            f"provision with '{sync_cmd}' (hawedit-asr-setup)"
        ),
        details=details,
        elapsed_ms=elapsed,
    )


def _check_local_vlm_4b() -> DoctorCheck:
    t0 = time.perf_counter()
    from hawedit.v8.visual_aware import VisualAwareError, preflight_local_video_awareness

    try:
        vc, tl, py, dev = preflight_local_video_awareness(device="auto")
    except VisualAwareError as exc:
        return DoctorCheck(
            name="local_vlm_4b",
            status="warn",
            summary=f"Local 4B CUDA VLM unavailable: {_bounded_text(str(exc), 140)}",
            details={"ready": False},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    return DoctorCheck(
        name="local_vlm_4b",
        status="ok",
        summary=f"VideoChat3-4B + TimeLens2-4B ready on {dev}",
        details={
            "ready": True,
            "device": dev,
            "videochat3": str(vc) if vc else None,
            "timelens2": str(tl) if tl else None,
            "gpu_python": str(py),
        },
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _check_cactus_mirage() -> DoctorCheck:
    t0 = time.perf_counter()
    from hawedit.v8.cactus_mirage import CactusMirageError, preflight_cactus_mirage

    try:
        w_path, lib_path, digest = preflight_cactus_mirage()
    except CactusMirageError as exc:
        return DoctorCheck(
            name="cactus_mirage",
            status="warn",
            summary=f"Cactus Mirage CPU vision not staged: {_bounded_text(str(exc), 140)}",
            details={"ready": False, "telemetry_disabled": True},
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    return DoctorCheck(
        name="cactus_mirage",
        status="ok",
        summary=f"Cactus Mirage ready (CPU 0-VRAM, telemetry=0, sha256={digest[:12]})",
        details={
            "ready": True,
            "weights_path": str(w_path),
            "lib_path": str(lib_path) if lib_path else None,
            "sha256": digest,
            "telemetry_disabled": True,
        },
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _check_broll_providers() -> DoctorCheck:
    t0 = time.perf_counter()
    from hawedit.credentials import GEMINI_API_KEY, PEXELS_API_KEY, PIXABAY_API_KEY, read_credential

    has_gemini = bool(read_credential(GEMINI_API_KEY))
    has_pexels = bool(read_credential(PEXELS_API_KEY))
    has_pixabay = bool(read_credential(PIXABAY_API_KEY))
    active = [
        name
        for name, ok in (
            ("gemini-nano-banana-2.1", has_gemini),
            ("pexels", has_pexels),
            ("pixabay", has_pixabay),
            ("wikimedia-cc0", True),
        )
        if ok
    ]
    return DoctorCheck(
        name="broll_providers",
        status="ok" if (has_gemini or has_pexels or has_pixabay) else "warn",
        summary=f"B-roll providers: {', '.join(active)}",
        details={
            "gemini": has_gemini,
            "pexels": has_pexels,
            "pixabay": has_pixabay,
            "wikimedia": True,
        },
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def run_v8_doctor(
    *,
    work_dir: Path | None = None,
    ffmpeg: Path | None = None,
    fonts_dir: Path | None = None,
    omni_url: str | None = None,
    wsl_asr_urls: Sequence[str] = DEFAULT_WSL_ASR_URLS,
    min_disk_gb: float = DEFAULT_MIN_DISK_GB,
    http_timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    live_check: bool = False,
) -> DoctorReport:
    """Run all 7 read-only V8/V9 team preflight probes in parallel (< 3 s)."""
    if not math.isfinite(min_disk_gb) or min_disk_gb <= 0.0:
        raise ValueError(f"min_disk_gb must be positive finite, got {min_disk_gb!r}")
    if not math.isfinite(http_timeout_s) or http_timeout_s <= 0.0:
        raise ValueError(f"http_timeout_s must be positive finite, got {http_timeout_s!r}")

    t_start = time.perf_counter()
    resolved_ffmpeg = ffmpeg if ffmpeg is not None else find_ffmpeg()
    pkg_dir = Path(__file__).resolve().parents[1]

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        fut_gpu = pool.submit(_check_gpu_nvenc, resolved_ffmpeg)
        fut_ffmpeg = pool.submit(_check_ffmpeg_rtl, resolved_ffmpeg)
        fut_skia = pool.submit(_check_skia_harfbuzz, fonts_dir)
        fut_asr = pool.submit(_check_wsl_asr, tuple(wsl_asr_urls), timeout_s=http_timeout_s)
        fut_gemini = pool.submit(
            _check_gemini_director, live_check=live_check, timeout_s=http_timeout_s
        )
        fut_omni = pool.submit(_check_local_omni_director, omni_url, timeout_s=http_timeout_s)
        fut_disk = pool.submit(_check_disk_space, work_dir, min_disk_gb=min_disk_gb)
        fut_hf = pool.submit(probe_hyperframes_readiness)
        fut_digest = pool.submit(_safe_package_digest, pkg_dir)
        fut_vlm4b = pool.submit(_check_local_vlm_4b)
        fut_mirage = pool.submit(_check_cactus_mirage)
        fut_broll = pool.submit(_check_broll_providers)

        gpu_check, gpu_note = fut_gpu.result()
        asr_check = fut_asr.result()
        checks = (
            gpu_check,
            fut_ffmpeg.result(),
            fut_skia.result(),
            asr_check,
            fut_gemini.result(),
            fut_omni.result(),
            fut_disk.result(),
        )
        hf_check = fut_hf.result()
        vlm4b_check = fut_vlm4b.result()
        mirage_check = fut_mirage.result()
        broll_check = fut_broll.result()
        raw_gpus = gpu_check.details.get("gpus")
        vram_check = _check_vram_headroom(raw_gpus if isinstance(raw_gpus, list) else ())
        receipt_check = _check_wsl_asr_receipt(
            int(asr_check.details.get("healthy_count", 0)) > 0,
            digest_result=fut_digest.result(),
        )

    by_name = {c.name: c for c in checks}
    ready = all(by_name[name].status == "ok" for name in CORE_PRODUCTION_CHECKS)
    total_ms = (time.perf_counter() - t_start) * 1000.0
    return DoctorReport(
        checks=checks,
        ready_for_production=ready,
        elapsed_ms=total_ms,
        gpu_note=gpu_note,
        hyperframes=hf_check,
        wsl_asr_receipt=receipt_check,
        vram_headroom=vram_check,
        local_vlm_4b=vlm4b_check,
        cactus_mirage=mirage_check,
        broll_providers=broll_check,
    )


def format_doctor_report(report: DoctorReport) -> str:
    """Render a clean, ASCII-safe CLI preflight checklist."""
    tags: dict[DoctorStatus, str] = {
        "ok": "[OK]  ",
        "warn": "[WARN]",
        "fail": "[FAIL]",
    }
    verdict = "READY FOR PRODUCTION" if report.ready_for_production else "NOT READY FOR PRODUCTION"
    lines = [
        f"HawEdit V8/V9 Preflight Doctor - {verdict} ({report.elapsed_ms:.0f} ms)",
        f"GPU/Encoder: {report.gpu_note}",
        "-" * 76,
    ]
    for check in report.displayed_checks():
        lines.append(
            f"{tags[check.status]} {check.name:<20} {check.summary} ({check.elapsed_ms:.0f} ms)"
        )
    lines.append("-" * 76)
    counts = report.summary_counts()
    lines.append(
        f"Summary: {counts['ok']} ok, {counts['warn']} warn, {counts['fail']} fail | "
        f"ready_for_production={report.ready_for_production}"
    )
    return "\n".join(lines)
