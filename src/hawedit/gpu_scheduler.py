"""Section 4: Dual-GPU 3 GiB Reserve Scheduler and Release Licence/Asset BOM Validator.

Provides:
- Deterministic VRAM-capped dual-GPU scheduler reserving ``DEFAULT_GPU_RESERVE_MIB`` (3 GiB)
  per card after WSL/desktop reservations, placing ``speech`` on GPU 0 and
  ``retrieval``/``render`` on GPU 1 when both fit, strictly routing ``cpu_detector`` jobs to
  CPU (0 MiB VRAM), deterministically serializing into sequential waves when buffers do not
  fit simultaneously, and failing closed when VRAM or required hardware codecs are missing.
- Release Asset & Licence BOM validator (``ReleaseBomManifest``, ``BomAsset``,
  ``audit_release_bom``) separating ``code``, ``weights``, ``fonts``, ``footage``, ``music``,
  and ``codecs`` with strict allowlist enforcement and explicit policy conflict reporting
  across ``redistributed-software`` vs ``studio-installation`` profiles.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

__all__ = [
    "BOM_CATEGORIES",
    "DEFAULT_GPU_RESERVE_MIB",
    "REDISTRIBUTION_PROFILES",
    "STRICT_ALLOWLIST",
    "BomAsset",
    "BomAuditReport",
    "BomCategory",
    "BomPolicyConflict",
    "GpuDeviceState",
    "GpuJobAssignment",
    "GpuJobSpec",
    "GpuScheduleError",
    "GpuSchedulePlan",
    "JobRole",
    "RedistributionProfile",
    "ReleaseBomError",
    "ReleaseBomManifest",
    "audit_release_bom",
    "schedule_gpu_jobs",
]

DEFAULT_GPU_RESERVE_MIB: Final[int] = 3072

JobRole = Literal["speech", "retrieval", "render", "cpu_detector"]
BomCategory = Literal["code", "weights", "fonts", "footage", "music", "codecs"]
RedistributionProfile = Literal["redistributed-software", "studio-installation"]
ConflictSeverity = Literal["hard_reject", "redistribution_conflict", "studio_obligation"]

BOM_CATEGORIES: Final[tuple[BomCategory, ...]] = (
    "code",
    "weights",
    "fonts",
    "footage",
    "music",
    "codecs",
)
REDISTRIBUTION_PROFILES: Final[tuple[RedistributionProfile, ...]] = (
    "redistributed-software",
    "studio-installation",
)
STRICT_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {"Apache-2.0", "MIT", "BSD-2-Clause", "BSD-3-Clause", "CC-BY-4.0"}
)
_STRICT_ALLOWLIST_LOWER: Final[frozenset[str]] = frozenset(s.lower() for s in STRICT_ALLOWLIST)
_SPDX_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\(|\)|[^\s()]+")

_JOB_ROLES: Final[frozenset[str]] = frozenset({"speech", "retrieval", "render", "cpu_detector"})
_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NC_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|[^a-z])nc(?:$|[^a-z])")
_AGPL_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|[^a-z])agpl(?:$|[^a-z]|v\d)")
_CC_BY_SA_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[^a-z])cc[^a-z0-9]*by[^a-z0-9]*sa(?:$|[^a-z])"
)
_OFL_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|[^a-z])ofl(?:$|[^a-z]|v\d)")
_LGPL_GPL_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|[^a-z])l?gpl(?:$|[^a-z]|v\d)")
_NON_ALNUM_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")


class GpuScheduleError(RuntimeError):
    """Strict fail-stop error for GPU VRAM budget, device, or hardware codec failures."""


class ReleaseBomError(RuntimeError):
    """Strict fail-stop error for malformed release BOM assets or blocking licence conflicts."""


def _require_non_empty_str(value: object, name: str, err_cls: type[Exception]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise err_cls(f"{name} must be a non-empty string, got {value!r}")
    return value


def _require_non_neg_int(value: object, name: str, err_cls: type[Exception]) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise err_cls(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _require_sha256(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ReleaseBomError(f"{name} must be a 64-hex SHA-256 string, got {value!r}")
    cleaned = value.strip().lower()
    if not _HEX_RE.match(cleaned):
        raise ReleaseBomError(f"{name} must be a 64-hex SHA-256 string, got {value!r}")
    return cleaned


@dataclass(frozen=True, slots=True)
class GpuDeviceState:
    """Measured VRAM state for one GPU card."""

    device_id: int
    total_mib: int
    free_mib: int
    name: str

    def __post_init__(self) -> None:
        _require_non_neg_int(self.device_id, "device_id", GpuScheduleError)
        total = _require_non_neg_int(self.total_mib, "total_mib", GpuScheduleError)
        if total <= 0:
            raise GpuScheduleError(f"total_mib must be > 0, got {self.total_mib!r}")
        free = _require_non_neg_int(self.free_mib, "free_mib", GpuScheduleError)
        if free > total:
            raise GpuScheduleError(f"free_mib ({free}) cannot exceed total_mib ({total})")
        _require_non_empty_str(self.name, "name", GpuScheduleError)

    def usable_mib(self, reserve_mib: int = DEFAULT_GPU_RESERVE_MIB) -> int:
        """Usable VRAM budget after preserving ``reserve_mib`` free headroom."""
        reserve = _require_non_neg_int(reserve_mib, "reserve_mib", GpuScheduleError)
        return max(0, self.free_mib - reserve)


@dataclass(frozen=True, slots=True)
class GpuJobSpec:
    """One pipeline worker job with VRAM cap, minimum budget, and optional codec requirement."""

    job_id: str
    role: JobRole
    cap_mib: int
    min_required_mib: int
    requires_hw_codec: str | None = None
    preferred_device_id: int | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.job_id, "job_id", GpuScheduleError)
        if self.role not in _JOB_ROLES:
            raise GpuScheduleError(f"Unsupported role {self.role!r}; expected one of {_JOB_ROLES}")
        cap = _require_non_neg_int(self.cap_mib, "cap_mib", GpuScheduleError)
        min_req = _require_non_neg_int(self.min_required_mib, "min_required_mib", GpuScheduleError)
        if self.requires_hw_codec is not None:
            _require_non_empty_str(self.requires_hw_codec, "requires_hw_codec", GpuScheduleError)
        if self.preferred_device_id is not None:
            _require_non_neg_int(self.preferred_device_id, "preferred_device_id", GpuScheduleError)
        if self.role == "cpu_detector":
            if cap != 0:
                raise GpuScheduleError(
                    f"cpu_detector job {self.job_id!r} must have cap_mib == 0, got {cap}"
                )
            if min_req != 0:
                raise GpuScheduleError(
                    f"cpu_detector job {self.job_id!r} must have min_required_mib == 0, "
                    f"got {min_req}"
                )
            if self.requires_hw_codec is not None:
                raise GpuScheduleError(
                    f"cpu_detector job {self.job_id!r} cannot require GPU hardware codec "
                    f"{self.requires_hw_codec!r}"
                )
            if self.preferred_device_id is not None:
                raise GpuScheduleError(
                    f"cpu_detector job {self.job_id!r} cannot specify GPU preferred_device_id "
                    f"{self.preferred_device_id!r}"
                )
        else:
            if min_req <= 0:
                raise GpuScheduleError(
                    f"GPU job {self.job_id!r} ({self.role}) must require > 0 MiB VRAM, "
                    f"got {min_req}"
                )
            if cap < min_req:
                raise GpuScheduleError(
                    f"GPU job {self.job_id!r} cap_mib ({cap}) < min_required_mib ({min_req})"
                )


@dataclass(frozen=True, slots=True)
class GpuJobAssignment:
    """Deterministic placement and VRAM allocation cap for one scheduled job."""

    job_id: str
    role: JobRole
    wave: int
    device_id: int | None
    allocated_mib: int
    requires_hw_codec: str | None = None


@dataclass(frozen=True, slots=True)
class GpuSchedulePlan:
    """Complete multi-wave GPU + CPU schedule obeying per-card reserve invariants."""

    reserve_mib: int
    assignments: tuple[GpuJobAssignment, ...]
    wave_count: int
    device_usable_mib: dict[int, int]
    serialized: bool

    def assignment_for(self, job_id: str) -> GpuJobAssignment:
        for item in self.assignments:
            if item.job_id == job_id:
                return item
        raise GpuScheduleError(f"No assignment found for job_id {job_id!r}")

    def assignments_for_wave(self, wave: int) -> tuple[GpuJobAssignment, ...]:
        return tuple(item for item in self.assignments if item.wave == wave)


def _normalize_codecs_by_device(
    devices: Sequence[GpuDeviceState],
    available_hw_codecs: Collection[str] | Mapping[int, Collection[str]] | None,
) -> dict[int, frozenset[str]]:
    if available_hw_codecs is None:
        return {d.device_id: frozenset() for d in devices}
    if isinstance(available_hw_codecs, str | bytes):
        raise GpuScheduleError(
            "available_hw_codecs must be a collection of codec names or per-device mapping, "
            f"not bare {type(available_hw_codecs).__name__}"
        )
    if isinstance(available_hw_codecs, Mapping):
        out: dict[int, frozenset[str]] = {}
        for d in devices:
            raw = available_hw_codecs.get(d.device_id, ())
            if isinstance(raw, str | bytes):
                raise GpuScheduleError(
                    f"available_hw_codecs[{d.device_id}] must be a collection of codec names, "
                    f"not bare {type(raw).__name__}"
                )
            out[d.device_id] = frozenset(str(c).strip().lower() for c in raw if str(c).strip())
        return out
    shared = frozenset(str(c).strip().lower() for c in available_hw_codecs if str(c).strip())
    return {d.device_id: shared for d in devices}


def _preferred_device_order(
    job: GpuJobSpec,
    device_ids: tuple[int, ...],
) -> tuple[int, ...]:
    if job.preferred_device_id is not None:
        if job.preferred_device_id not in device_ids:
            raise GpuScheduleError(
                f"Job {job.job_id!r} requested preferred_device_id={job.preferred_device_id}, "
                f"not in available devices {device_ids}"
            )
        return (
            job.preferred_device_id,
            *(d for d in device_ids if d != job.preferred_device_id),
        )
    # speech defaults to GPU A (0); retrieval and render default to GPU B (1) when present.
    target = 0 if job.role == "speech" else 1
    if target in device_ids:
        return (target, *(d for d in device_ids if d != target))
    return device_ids


def schedule_gpu_jobs(
    devices: Sequence[GpuDeviceState],
    jobs: Sequence[GpuJobSpec],
    *,
    reserve_mib: int = DEFAULT_GPU_RESERVE_MIB,
    available_hw_codecs: Collection[str] | Mapping[int, Collection[str]] | None = None,
) -> GpuSchedulePlan:
    """Schedule GPU and CPU jobs across cards while strictly preserving ``reserve_mib`` per GPU.

    - ``cpu_detector`` jobs run on CPU (``device_id=None``, ``allocated_mib=0``).
    - ``speech`` prefers GPU 0; ``retrieval`` and ``render`` prefer GPU 1.
    - Each GPU worker is capped at ``min(job.cap_mib, remaining_usable_mib)`` where
      ``usable_mib = max(0, device.free_mib - reserve_mib)``.
    - When concurrent buffers do not fit simultaneously, jobs serialize deterministically
      into sequential waves.
    - Strictly raises ``GpuScheduleError`` if any GPU job cannot meet ``min_required_mib`` on
      any compatible GPU or if a required hardware codec is unavailable (zero CPU fallback).
    """
    reserve = _require_non_neg_int(reserve_mib, "reserve_mib", GpuScheduleError)
    seen_devs: set[int] = set()
    for dev in devices:
        if dev.device_id in seen_devs:
            raise GpuScheduleError(f"Duplicate GPU device_id={dev.device_id}")
        seen_devs.add(dev.device_id)

    seen_jobs: set[str] = set()
    for job in jobs:
        if job.job_id in seen_jobs:
            raise GpuScheduleError(f"Duplicate job_id={job.job_id!r}")
        seen_jobs.add(job.job_id)

    sorted_devs = tuple(sorted(devices, key=lambda d: d.device_id))
    device_ids = tuple(d.device_id for d in sorted_devs)
    usable_by_dev = {d.device_id: d.usable_mib(reserve) for d in sorted_devs}
    codecs_by_dev = _normalize_codecs_by_device(sorted_devs, available_hw_codecs)

    if not jobs:
        return GpuSchedulePlan(
            reserve_mib=reserve,
            assignments=(),
            wave_count=0,
            device_usable_mib=usable_by_dev,
            serialized=False,
        )

    gpu_jobs = [j for j in jobs if j.role != "cpu_detector"]
    if gpu_jobs and not sorted_devs:
        raise GpuScheduleError(
            "GPU jobs requested with zero GPU devices available; refusing silent CPU fallback"
        )

    # Validate single-job codec and VRAM feasibility up front before wave packing.
    eligible_devs_by_job: dict[str, tuple[int, ...]] = {}
    for job in gpu_jobs:
        ordered = _preferred_device_order(job, device_ids)
        if job.requires_hw_codec is not None:
            req_codec = job.requires_hw_codec.strip().lower()
            codec_ok = tuple(d for d in ordered if req_codec in codecs_by_dev[d])
            if not codec_ok:
                raise GpuScheduleError(
                    f"Required hardware codec {job.requires_hw_codec!r} for job {job.job_id!r} "
                    f"is unavailable on all GPUs; refusing silent software/CPU fallback"
                )
            ordered = codec_ok

        vram_ok = tuple(d for d in ordered if usable_by_dev[d] >= job.min_required_mib)
        if not vram_ok:
            max_usable = max((usable_by_dev[d] for d in ordered), default=0)
            raise GpuScheduleError(
                f"Job {job.job_id!r} requires at least {job.min_required_mib} MiB VRAM, "
                f"but maximum usable VRAM after {reserve} MiB reserve is {max_usable} MiB; "
                f"refusing silent CPU fallback"
            )
        eligible_devs_by_job[job.job_id] = vram_ok

    # Deterministic wave packing: wave_remaining[wave][device_id] tracks remaining usable MiB.
    wave_remaining: list[dict[int, int]] = []
    assignments: list[GpuJobAssignment] = []

    for job in jobs:
        if job.role == "cpu_detector":
            assignments.append(
                GpuJobAssignment(
                    job_id=job.job_id,
                    role=job.role,
                    wave=0,
                    device_id=None,
                    allocated_mib=0,
                    requires_hw_codec=None,
                )
            )
            continue

        candidates = eligible_devs_by_job[job.job_id]
        placed_wave: int | None = None
        placed_dev: int | None = None
        placed_mib = 0

        for wave_idx, rem_map in enumerate(wave_remaining):
            for dev_id in candidates:
                avail = rem_map[dev_id]
                if avail >= job.min_required_mib:
                    placed_wave = wave_idx
                    placed_dev = dev_id
                    placed_mib = min(job.cap_mib, avail)
                    rem_map[dev_id] -= placed_mib
                    break
            if placed_wave is not None:
                break

        if placed_wave is None:
            new_rem = dict(usable_by_dev)
            dev_id = candidates[0]
            placed_wave = len(wave_remaining)
            placed_dev = dev_id
            placed_mib = min(job.cap_mib, new_rem[dev_id])
            new_rem[dev_id] -= placed_mib
            wave_remaining.append(new_rem)

        assignments.append(
            GpuJobAssignment(
                job_id=job.job_id,
                role=job.role,
                wave=placed_wave,
                device_id=placed_dev,
                allocated_mib=placed_mib,
                requires_hw_codec=job.requires_hw_codec,
            )
        )

    wave_count = max(len(wave_remaining), 1)
    return GpuSchedulePlan(
        reserve_mib=reserve,
        assignments=tuple(assignments),
        wave_count=wave_count,
        device_usable_mib=usable_by_dev,
        serialized=wave_count > 1,
    )


@dataclass(frozen=True, slots=True)
class BomAsset:
    """One release bill-of-materials entry across code, weights, fonts, footage, music, codecs."""

    name: str
    version: str
    category: BomCategory
    license_spdx: str
    sha256: str
    source_commit: str
    training_data_cleared: bool
    redistribution_profile: RedistributionProfile

    def __post_init__(self) -> None:
        clean_name = _require_non_empty_str(self.name, "name", ReleaseBomError).strip()
        clean_version = _require_non_empty_str(self.version, "version", ReleaseBomError).strip()
        if self.category not in BOM_CATEGORIES:
            raise ReleaseBomError(
                f"category must be one of {BOM_CATEGORIES}, got {self.category!r}"
            )
        clean_spdx = _require_non_empty_str(
            self.license_spdx, "license_spdx", ReleaseBomError
        ).strip()
        clean_sha = _require_sha256(self.sha256, "sha256")
        clean_commit = _require_non_empty_str(
            self.source_commit, "source_commit", ReleaseBomError
        ).strip()
        if not isinstance(self.training_data_cleared, bool):
            raise ReleaseBomError(
                f"training_data_cleared must be bool, got {self.training_data_cleared!r}"
            )
        if self.redistribution_profile not in REDISTRIBUTION_PROFILES:
            raise ReleaseBomError(
                f"redistribution_profile must be one of {REDISTRIBUTION_PROFILES}, "
                f"got {self.redistribution_profile!r}"
            )
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "version", clean_version)
        object.__setattr__(self, "license_spdx", clean_spdx)
        object.__setattr__(self, "sha256", clean_sha)
        object.__setattr__(self, "source_commit", clean_commit)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "category": self.category,
            "license_spdx": self.license_spdx,
            "sha256": self.sha256,
            "source_commit": self.source_commit,
            "training_data_cleared": self.training_data_cleared,
            "redistribution_profile": self.redistribution_profile,
        }


@dataclass(frozen=True, slots=True)
class ReleaseBomManifest:
    """Versioned release BOM manifest bound to a redistribution profile."""

    release_id: str
    profile: RedistributionProfile
    assets: Sequence[BomAsset]

    def __post_init__(self) -> None:
        clean_rel = _require_non_empty_str(self.release_id, "release_id", ReleaseBomError).strip()
        if self.profile not in REDISTRIBUTION_PROFILES:
            raise ReleaseBomError(
                f"profile must be one of {REDISTRIBUTION_PROFILES}, got {self.profile!r}"
            )
        if not self.assets:
            raise ReleaseBomError("ReleaseBomManifest must contain at least one BomAsset")
        frozen_assets = tuple(self.assets)
        seen: set[tuple[str, str, str]] = set()
        for asset in frozen_assets:
            key = (asset.category, asset.name.strip(), asset.version.strip())
            if key in seen:
                raise ReleaseBomError(f"Duplicate BOM asset entry: {key}")
            seen.add(key)
        object.__setattr__(self, "release_id", clean_rel)
        object.__setattr__(self, "assets", frozen_assets)

    def manifest_sha256(self) -> str:
        canonical = {
            "release_id": self.release_id,
            "profile": self.profile,
            "assets": [
                a.to_dict()
                for a in sorted(self.assets, key=lambda x: (x.category, x.name, x.version))
            ],
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class BomPolicyConflict:
    """One detected licence, provenance, or profile policy conflict on a BOM asset."""

    asset_name: str
    asset_version: str
    category: BomCategory
    license_spdx: str
    code: str
    severity: ConflictSeverity
    message: str


@dataclass(frozen=True, slots=True)
class BomAuditReport:
    """Audit verdict for a ``ReleaseBomManifest`` under its declared redistribution profile."""

    release_id: str
    profile: RedistributionProfile
    manifest_sha256: str
    total_assets: int
    categories_present: frozenset[BomCategory]
    conflicts: tuple[BomPolicyConflict, ...]
    blocking_conflicts: tuple[BomPolicyConflict, ...]
    documented_obligations: tuple[BomPolicyConflict, ...]
    strict_allowlist_compliant: bool
    release_allowed: bool


class _SpdxParseError(ValueError):
    """Internal error raised for syntactically malformed SPDX boolean expressions."""


def _classify_single_license(atom: str) -> tuple[str, bool, str] | None:
    """Return ``(code, is_hard_reject, reason)`` if single licence ``atom`` is outside allowlist."""
    stripped = atom.strip()
    lower = stripped.lower()
    if lower in _STRICT_ALLOWLIST_LOWER:
        return None
    compact = _NON_ALNUM_RE.sub("", lower)

    if "noncommercial" in compact or _NC_TOKEN_RE.search(lower):
        return (
            "non_commercial_prohibited",
            True,
            f"NonCommercial licence {stripped!r} is strictly prohibited in all profiles",
        )
    if _AGPL_RE.search(lower):
        return (
            "agpl_prohibited",
            True,
            f"AGPL licence {stripped!r} is strictly prohibited in all profiles",
        )
    if _CC_BY_SA_RE.search(lower):
        return (
            "share_alike_conflict",
            False,
            f"Share-alike licence {stripped!r} is outside STRICT_ALLOWLIST "
            f"(requires adaptation isolation or studio-installation profile)",
        )
    if _OFL_RE.search(lower):
        return (
            "ofl_font_obligation",
            False,
            f"SIL OFL font licence {stripped!r} carries bundling/reserved-name obligations "
            f"outside STRICT_ALLOWLIST",
        )
    if _LGPL_GPL_RE.search(lower):
        return (
            "copyleft_conflict",
            False,
            f"Copyleft licence {stripped!r} carries source-offer/relinking obligations "
            f"outside STRICT_ALLOWLIST",
        )
    if "proprietary" in lower or "eula" in lower:
        return (
            "proprietary_eula_conflict",
            False,
            f"Proprietary EULA {stripped!r} cannot be redistributed under STRICT_ALLOWLIST "
            f"(host studio-installation only)",
        )
    if lower == "bsd-2-clause-patent" or "patent" in lower:
        return (
            "patent_clause_conflict",
            False,
            f"Patent-grant licence variant {stripped!r} is outside STRICT_ALLOWLIST and requires "
            f"explicit profile documentation",
        )
    return (
        "outside_strict_allowlist",
        False,
        f"Licence {stripped!r} is not in STRICT_ALLOWLIST {sorted(STRICT_ALLOWLIST)}",
    )


def _combine_spdx_or(
    left: tuple[str, bool, str] | None,
    right: tuple[str, bool, str] | None,
) -> tuple[str, bool, str] | None:
    """Disjunctive SPDX ``OR``: select the most permissive (allowlisted -> obligation -> reject)."""
    if left is None or right is None:
        return None
    if not left[1]:
        return left
    if not right[1]:
        return right
    return left


def _combine_spdx_and(
    left: tuple[str, bool, str] | None,
    right: tuple[str, bool, str] | None,
) -> tuple[str, bool, str] | None:
    """Conjunctive SPDX ``AND``: must satisfy both; worst conflict (hard_reject first) governs."""
    if left is None:
        return right
    if right is None:
        return left
    if left[1]:
        return left
    if right[1]:
        return right
    return left


def _classify_license_conflict(spdx: str) -> tuple[str, bool, str] | None:
    """Evaluate an SPDX licence expression with ``OR``/``AND``, parentheses & case-insensitivity."""
    stripped = spdx.strip()
    if stripped.lower() in _STRICT_ALLOWLIST_LOWER:
        return None

    tokens = _SPDX_TOKEN_RE.findall(stripped)
    if not tokens:
        return _classify_single_license(stripped)

    pos = 0

    def _parse_or() -> tuple[str, bool, str] | None:
        nonlocal pos
        val = _parse_and()
        while pos < len(tokens) and tokens[pos].upper() == "OR":
            pos += 1
            rhs = _parse_and()
            val = _combine_spdx_or(val, rhs)
        return val

    def _parse_and() -> tuple[str, bool, str] | None:
        nonlocal pos
        val = _parse_primary()
        while pos < len(tokens) and tokens[pos].upper() == "AND":
            pos += 1
            rhs = _parse_primary()
            val = _combine_spdx_and(val, rhs)
        return val

    def _parse_primary() -> tuple[str, bool, str] | None:
        nonlocal pos
        if pos >= len(tokens):
            raise _SpdxParseError("unexpected end of SPDX expression")
        if tokens[pos] == "(":
            pos += 1
            val = _parse_or()
            if pos >= len(tokens) or tokens[pos] != ")":
                raise _SpdxParseError("unclosed parenthesis in SPDX expression")
            pos += 1
            return val
        if tokens[pos] == ")" or tokens[pos].upper() in {"AND", "OR"}:
            raise _SpdxParseError(f"unexpected token {tokens[pos]!r} in SPDX expression")
        parts: list[str] = []
        while (
            pos < len(tokens)
            and tokens[pos] not in {"(", ")"}
            and tokens[pos].upper() not in {"AND", "OR"}
        ):
            parts.append(tokens[pos])
            pos += 1
        return _classify_single_license(" ".join(parts))

    try:
        result = _parse_or()
        if pos != len(tokens):
            raise _SpdxParseError(f"unexpected trailing token {tokens[pos]!r} in SPDX expression")
        return result
    except _SpdxParseError:
        # Fail closed on malformed syntax: keep any hard-reject code, else reject expression.
        fallback = _classify_single_license(stripped)
        if fallback is not None and fallback[1]:
            return fallback
        return (
            "malformed_spdx_expression",
            True,
            f"Malformed SPDX licence expression {stripped!r}",
        )


def audit_release_bom(
    manifest: ReleaseBomManifest,
    *,
    raise_on_blocking: bool = False,
) -> BomAuditReport:
    """Audit a release BOM manifest against ``STRICT_ALLOWLIST`` and profile boundaries.

    - Always detects and reports every non-allowlist licence, uncleared weight training data,
      and profile mismatch in ``conflicts``.
    - ``NonCommercial``, ``AGPL``, and ``weights`` with ``training_data_cleared=False`` are
      hard-rejected in BOTH ``redistributed-software`` and ``studio-installation`` profiles.
    - Non-allowlist obligations (e.g. ``CC-BY-SA-4.0``, ``OFL-1.1``, ``LGPL``/``GPL``,
      ``Proprietary-EULA``, ``BSD-2-Clause-Patent``) block ``redistributed-software`` releases
      but are allowed as explicitly documented ``documented_obligations`` in a
      ``studio-installation`` manifest when the asset itself is scoped to ``studio-installation``.
    """
    conflicts: list[BomPolicyConflict] = []
    blocking: list[BomPolicyConflict] = []
    obligations: list[BomPolicyConflict] = []

    for asset in manifest.assets:
        if asset.category == "weights" and not asset.training_data_cleared:
            c = BomPolicyConflict(
                asset_name=asset.name,
                asset_version=asset.version,
                category=asset.category,
                license_spdx=asset.license_spdx,
                code="unverified_training_data",
                severity="hard_reject",
                message=(
                    f"Weight asset {asset.name}=={asset.version} has training_data_cleared=False"
                ),
            )
            conflicts.append(c)
            blocking.append(c)

        if (
            manifest.profile == "redistributed-software"
            and asset.redistribution_profile == "studio-installation"
        ):
            c = BomPolicyConflict(
                asset_name=asset.name,
                asset_version=asset.version,
                category=asset.category,
                license_spdx=asset.license_spdx,
                code="studio_asset_in_redistributed_manifest",
                severity="redistribution_conflict",
                message=(
                    f"Studio-only asset {asset.name}=={asset.version} cannot be included in "
                    f"a redistributed-software manifest"
                ),
            )
            conflicts.append(c)
            blocking.append(c)

        lic_issue = _classify_license_conflict(asset.license_spdx)
        if lic_issue is not None:
            code, is_hard_reject, reason = lic_issue
            if is_hard_reject:
                c = BomPolicyConflict(
                    asset_name=asset.name,
                    asset_version=asset.version,
                    category=asset.category,
                    license_spdx=asset.license_spdx,
                    code=code,
                    severity="hard_reject",
                    message=reason,
                )
                conflicts.append(c)
                blocking.append(c)
            elif (
                manifest.profile == "studio-installation"
                and asset.redistribution_profile == "studio-installation"
            ):
                c = BomPolicyConflict(
                    asset_name=asset.name,
                    asset_version=asset.version,
                    category=asset.category,
                    license_spdx=asset.license_spdx,
                    code=code,
                    severity="studio_obligation",
                    message=reason,
                )
                conflicts.append(c)
                obligations.append(c)
            else:
                c = BomPolicyConflict(
                    asset_name=asset.name,
                    asset_version=asset.version,
                    category=asset.category,
                    license_spdx=asset.license_spdx,
                    code=code,
                    severity="redistribution_conflict",
                    message=reason,
                )
                conflicts.append(c)
                blocking.append(c)

    report = BomAuditReport(
        release_id=manifest.release_id,
        profile=manifest.profile,
        manifest_sha256=manifest.manifest_sha256(),
        total_assets=len(manifest.assets),
        categories_present=frozenset(a.category for a in manifest.assets),
        conflicts=tuple(conflicts),
        blocking_conflicts=tuple(blocking),
        documented_obligations=tuple(obligations),
        strict_allowlist_compliant=len(conflicts) == 0,
        release_allowed=len(blocking) == 0,
    )
    if raise_on_blocking and not report.release_allowed:
        summary = "; ".join(f"{c.asset_name} ({c.code})" for c in report.blocking_conflicts)
        raise ReleaseBomError(
            f"Release BOM {manifest.release_id!r} ({manifest.profile}) failed with "
            f"{len(report.blocking_conflicts)} blocking conflict(s): {summary}"
        )
    return report
