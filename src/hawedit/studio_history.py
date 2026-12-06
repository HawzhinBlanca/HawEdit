"""Read-only historical projections; original flags cannot authorize work or publication."""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import sys
import time
from collections.abc import Collection
from pathlib import Path, PureWindowsPath
from typing import Any, cast
from urllib.parse import quote

from hawedit.studio_artifacts import ArtifactError, read_studio_record
from hawedit.transcripts import validate_media_id

__all__ = ["HistoryError", "read_historical_job", "read_history"]

_REQUIRED = {
    "job_id",
    "source",
    "status",
    "stage",
    "stage_index",
    "progress_percent",
    "created_at",
    "updated_at",
    "headline",
    "clips",
}
_OPTIONAL = {"error", "client_token", "options", "stages"}
_STATES = {
    "queued",
    "running",
    "awaiting-review",
    "partially-completed",
    "completed",
    "failed",
    "cancelled",
    "interrupted",
    "unverified-historical",
}


class HistoryError(RuntimeError):
    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.status = status
        self.code = "history_storage_unavailable" if status == 503 else "history_record_refused"


def _root(root: Path) -> None:
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or (
            sys.platform == "win32"
            and getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise HistoryError("Historical storage must be an unlinked directory", status=503)
    except OSError as exc:
        raise HistoryError("Historical storage is unavailable", status=503) from exc


def _text(value: object, *, limit: int = 4096) -> str:
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise HistoryError("Historical text fields are invalid")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise HistoryError("Historical text fields must be valid Unicode") from exc
    return value


def _timestamp(value: object) -> float:
    if type(value) not in {int, float}:
        raise HistoryError("Historical timestamps must be finite nonnegative numbers")
    try:
        number = float(cast(int | float, value))
    except OverflowError as exc:
        raise HistoryError("Historical timestamp exceeds the numeric bound") from exc
    if not math.isfinite(number) or number < 0:
        raise HistoryError("Historical timestamps must be finite nonnegative numbers")
    return number


def _validate_record(data: dict[str, Any], job_id: str) -> None:
    if not data.keys() >= _REQUIRED or data.keys() - (_REQUIRED | _OPTIONAL):
        raise HistoryError("Historical record has missing or unsupported fields")
    if data["job_id"] != job_id:
        raise HistoryError("Historical record does not match its job directory")
    if not isinstance(data["status"], str) or data["status"] not in _STATES:
        raise HistoryError("Historical job state is unsupported")
    for key in ("source", "headline", "stage"):
        _text(data[key])
    if not data["source"] or not data["stage"]:
        raise HistoryError("Historical source and stage must be nonempty")
    for key in ("stage_index", "progress_percent"):
        if type(data[key]) is not int or not 0 <= data[key] <= 100:
            raise HistoryError("Historical progress fields are invalid")
    for key in ("created_at", "updated_at"):
        _timestamp(data[key])
    if (
        not isinstance(data["clips"], list)
        or len(data["clips"]) > 1000
        or any(not isinstance(clip, dict) for clip in data["clips"])
        or not isinstance(data.get("options", {}), dict)
    ):
        raise HistoryError("Historical clip/options fields are invalid")
    if data.get("error") is not None:
        _text(data["error"], limit=16384)
    if data.get("client_token") is not None:
        _text(data["client_token"], limit=128)
    raw_stages = data.get("stages")
    if raw_stages is not None:
        if (
            not isinstance(raw_stages, list)
            or len(raw_stages) > 64
            or any(
                not isinstance(row, dict)
                or set(row.keys()) != {"stage", "state"}
                or not isinstance(row.get("stage"), str)
                or not isinstance(row.get("state"), str)
                or not row["stage"].strip()
                or not row["state"].strip()
                for row in raw_stages
            )
        ):
            raise HistoryError("Historical stages field is invalid")
        for row in raw_stages:
            _text(row["stage"], limit=128)
            _text(row["state"], limit=64)


def _diagnostic(job_id: str | None, code: str, message: str) -> dict[str, Any]:
    return {"job_id": job_id, "code": code, "message": message}


def _finite_float(value: object) -> float | None:
    if type(value) not in {int, float}:
        return None
    try:
        number = float(cast(int | float, value))
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _candidates(
    root: Path, job_id: str, *, include_clips: bool = True
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, bool, int]:
    report_bytes = 0
    try:
        report_snapshot = read_studio_record(root, job_id, "report")
        report_bytes = report_snapshot.size_bytes
        report = report_snapshot.document
        is_v8_report = report.get("engine") == "v8"
        if not include_clips and not is_v8_report:
            return [], [], None, False, report_bytes
        manifest = report.get("episode_manifest")
        if not isinstance(manifest, dict):
            raise HistoryError("A scoped private candidate manifest is required")
        rows = manifest.get("clips")
        if not isinstance(rows, list) or len(rows) > 1000:
            raise HistoryError("Private candidate manifest entries are invalid")
        encoded_job_id = quote(job_id, safe="")
        v8_ep = report.get("v8_episode") if is_v8_report else None
        v8_clips_map = v8_ep.get("clips") if isinstance(v8_ep, dict) else None
        v8_meta_map = v8_ep.get("clip_meta") if isinstance(v8_ep, dict) else None
        review_sheet_url: str | None = None
        if isinstance(v8_ep, dict) and isinstance(v8_ep.get("review_sheet"), str):
            raw_review = _text(v8_ep["review_sheet"], limit=512)
            if include_clips:
                review_parts = [p for p in raw_review.split("/") if p]
                if review_parts and all(p not in {".", ".."} for p in review_parts):
                    review_sheet_url = (
                        f"/api/jobs/{encoded_job_id}/artifacts/"
                        f"{'/'.join(quote(p, safe='') for p in review_parts)}"
                    )
        if not include_clips and (not rows or not isinstance(v8_meta_map, dict)):
            return [], [], None, False, report_bytes
        ids: set[str] = set()
        clips: list[dict[str, Any]] = []
        all_verified = bool(is_v8_report and rows)
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("clip_id"), str):
                raise HistoryError("Private candidate ID is invalid")
            clip_id = row["clip_id"]
            validate_media_id(clip_id)
            if clip_id in ids:
                raise HistoryError("Private candidate IDs must be unique")
            ids.add(clip_id)
            directory = _text(row.get("delivery_dir"), limit=1024)
            for part in directory.split("/"):
                validate_media_id(part)
            title = row.get("title_ckb")
            if title is not None:
                _text(title)
            meta = v8_meta_map.get(clip_id) if isinstance(v8_meta_map, dict) else None
            editorial_reason: str | None = None
            hook_title_ckb: str | None = None
            grill_summary: str | None = None
            duration_s: float | None = None
            sha256: str | None = None
            if isinstance(meta, dict):
                if isinstance(meta.get("editorial_reason"), str):
                    editorial_reason = _text(meta["editorial_reason"])
                if isinstance(meta.get("hook_title_ckb"), str):
                    hook_title_ckb = _text(meta["hook_title_ckb"])
                if isinstance(meta.get("grill_summary"), str):
                    grill_summary = _text(meta["grill_summary"])
                raw_duration = _finite_float(meta.get("duration_s"))
                if raw_duration is not None:
                    duration_s = round(raw_duration, 2)
                if isinstance(meta.get("sha256"), str) and meta["sha256"]:
                    sha256 = _text(meta["sha256"], limit=128)
            preview_verified = bool(sha256 and duration_s is not None and duration_s > 0)
            if not preview_verified:
                all_verified = False
            if not include_clips:
                if not all_verified:
                    return [], [], None, False, report_bytes
                continue
            encoded_cid = quote(clip_id, safe="")
            clip_entry: dict[str, Any] = {
                "clip_id": clip_id,
                "headline": title,
                "state": "unverified",
                "duration_s": None,
                "hook_score": None,
                "sha256": None,
                "preview_url": (f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/preview"),
                "preview_verified": False,
                "publication_verified": False,
            }
            if isinstance(v8_clips_map, dict) and isinstance(v8_clips_map.get(clip_id), dict):
                rel_map = v8_clips_map[clip_id]
                download_urls: dict[str, str] = {}
                for dl_kind in (
                    "mp4",
                    "social_zip",
                    "srt",
                    "edl",
                    "otio",
                    "capcut_zip",
                    "premiere_xml",
                    "fcpxml",
                    "director_json",
                    "grill_json",
                ):
                    if isinstance(rel_map.get(dl_kind), str) and rel_map[dl_kind]:
                        download_urls[dl_kind] = (
                            f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/artifacts/{dl_kind}"
                        )
                clip_entry["download_urls"] = download_urls
                if isinstance(rel_map.get("cover"), str) and rel_map["cover"]:
                    base_cover_url = f"/api/jobs/{encoded_job_id}/clips/{encoded_cid}/cover.png"
                    meta_cover = meta.get("cover_url") if isinstance(meta, dict) else None
                    if (
                        isinstance(meta_cover, str)
                        and meta_cover.startswith(base_cover_url)
                        and len(meta_cover) <= len(base_cover_url) + 32
                    ):
                        clip_entry["cover_url"] = meta_cover
                    else:
                        clip_entry["cover_url"] = base_cover_url
                if review_sheet_url is not None:
                    clip_entry["review_sheet_url"] = review_sheet_url
            if isinstance(meta, dict):
                if editorial_reason is not None:
                    clip_entry["editorial_reason"] = editorial_reason
                quotes = meta.get("source_quotes")
                if isinstance(quotes, list):
                    clip_entry["source_quotes"] = [
                        q
                        for q in quotes
                        if isinstance(q, dict)
                        and type(q.get("in_ms")) is int
                        and type(q.get("out_ms")) is int
                        and isinstance(q.get("quote"), str)
                        and isinstance(q.get("words", []), list)
                        and all(
                            isinstance(w, dict)
                            and type(w.get("index")) is int
                            and isinstance(w.get("original"), str)
                            for w in q.get("words", [])
                        )
                    ]
                if hook_title_ckb is not None:
                    clip_entry["hook_title_ckb"] = hook_title_ckb
                if duration_s is not None:
                    clip_entry["duration_s"] = duration_s
                face_share = _finite_float(meta.get("face_share"))
                if face_share is not None:
                    clip_entry["face_share"] = round(face_share, 4)
                if type(meta.get("grill_passed")) is bool:
                    clip_entry["grill_passed"] = meta["grill_passed"]
                if grill_summary is not None:
                    clip_entry["grill_summary"] = grill_summary
                loudness_lufs = _finite_float(meta.get("loudness_lufs"))
                if loudness_lufs is not None:
                    clip_entry["loudness_lufs"] = round(loudness_lufs, 2)
                true_peak_dbtp = _finite_float(meta.get("true_peak_dbtp"))
                if true_peak_dbtp is not None:
                    clip_entry["true_peak_dbtp"] = round(true_peak_dbtp, 2)
                if sha256 is not None:
                    clip_entry["sha256"] = sha256
                    if preview_verified:
                        clip_entry["preview_verified"] = True
            clips.append(clip_entry)
        return clips, [], review_sheet_url, all_verified, report_bytes
    except (ArtifactError, HistoryError, ValueError, OverflowError) as exc:
        if not include_clips:
            return [], [], None, False, report_bytes
        code = (
            "candidate_manifest_missing"
            if isinstance(exc, ArtifactError) and exc.status == 404
            else "candidate_manifest_refused"
        )
        return (
            [],
            [
                _diagnostic(
                    job_id,
                    code,
                    "Private candidate manifest is missing or invalid; "
                    "original evidence is preserved",
                )
            ],
            None,
            False,
            report_bytes,
        )


def _read_historical_job_with_bytes(
    jobs_root: Path, job_id: str, *, include_candidates: bool = True
) -> tuple[dict[str, Any], int]:
    _root(jobs_root)
    try:
        validate_media_id(job_id)
    except ValueError as exc:
        raise HistoryError("Invalid historical job ID", status=400) from exc
    try:
        record = read_studio_record(jobs_root, job_id, "job")
    except ArtifactError as exc:
        raise HistoryError(str(exc), status=exc.status) from exc
    data = record.document
    _validate_record(data, job_id)
    recorded_status = data["status"]
    recovery = recorded_status in {"queued", "running", "interrupted"}
    terminal = recorded_status in {"failed", "cancelled", "interrupted"}
    if include_candidates:
        clips, diagnostics, review_sheet_url, v8_verified, report_bytes = _candidates(
            jobs_root, job_id
        )
    elif recorded_status == "completed":
        _, _, _, v8_verified, report_bytes = _candidates(jobs_root, job_id, include_clips=False)
        clips, diagnostics, review_sheet_url = [], [], None
    else:
        clips, diagnostics, review_sheet_url, v8_verified, report_bytes = [], [], None, False, 0
    if recovery:
        status = "interrupted"
    elif terminal:
        status = recorded_status
    elif recorded_status == "completed" and v8_verified and not diagnostics:
        status = "completed"
    else:
        status = "unverified-historical"
    persisted_stages = (
        [{"stage": row["stage"], "state": row["state"]} for row in data.get("stages", [])]
        if isinstance(data.get("stages"), list) and (v8_verified or terminal)
        else []
    )
    record_out: dict[str, Any] = {
        "job_id": job_id,
        "source": PureWindowsPath(data["source"]).name,
        "headline": data["headline"],
        "status": status,
        "recorded_status": recorded_status,
        "historical": True,
        "v8_verified": v8_verified,
        "record_sha256": record.sha256,
        "record_bytes": record.size_bytes,
        "created_at": _timestamp(data["created_at"]),
        "updated_at": _timestamp(data["updated_at"]),
        "recorded_stage": data["stage"],
        "stage": data["stage"] if (v8_verified and not recovery) else None,
        "progress_percent": 100 if (status == "completed" and v8_verified) else None,
        "work_progress": None,
        "stages": persisted_stages,
        "clips": clips,
        "diagnostics": diagnostics,
        "publication_verified": False,
        "published_count": 0,
        "recovery_required": recovery,
        "recorded_error_present": bool(data.get("error")),
        "code": (
            "legacy_recovery_required"
            if recovery
            else ("v8_verified_complete" if v8_verified else "historical_evidence_unverified")
        ),
        "error": "Recovery reconciliation is required before retrying this historical job"
        if recovery
        else None,
    }
    source_id = data.get("options", {}).get("episode_source_id")
    if (
        include_candidates
        and isinstance(source_id, str)
        and re.fullmatch("[a-f0-9]{32}", source_id)
    ):
        record_out["options"] = {"episode_source_id": source_id}
    if review_sheet_url is not None:
        record_out["review_sheet_url"] = review_sheet_url
    return record_out, report_bytes


def read_historical_job(
    jobs_root: Path, job_id: str, *, include_candidates: bool = True
) -> dict[str, Any]:
    record_out, _ = _read_historical_job_with_bytes(
        jobs_root, job_id, include_candidates=include_candidates
    )
    return record_out


_JOB_TS_RE = re.compile(r"job-(\d+)(?:-|\Z)")


def _entry_sort_key(entry: os.DirEntry[str]) -> tuple[int, int, str]:
    match = _JOB_TS_RE.match(entry.name)
    if match is not None:
        return (1, int(match.group(1)), entry.name)
    return (0, 0, entry.name)


def read_history(
    jobs_root: Path,
    *,
    max_entries: int = 1000,
    skip_job_ids: Collection[str] = (),
) -> dict[str, Any]:
    """Bound enumeration and expose refused entries; never rewrite or re-enqueue originals."""
    if type(max_entries) is not int or not 1 <= max_entries <= 1000:
        raise ValueError("History entry limit must be an integer from 1 to 1000")
    skip_set = frozenset(skip_job_ids)
    jobs: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    result = {
        "schema": 1,
        "available": True,
        "truncated": False,
        "jobs": jobs,
        "diagnostics": diagnostics,
    }
    deadline, read_bytes = time.monotonic() + 5, 0
    try:
        _root(jobs_root)
        with os.scandir(jobs_root) as entries:
            ordered = sorted(entries, key=_entry_sort_key, reverse=True)
        scanned = 0
        for entry in ordered:
            if entry.name in skip_set:
                continue
            if scanned >= max_entries or read_bytes >= 8 * 1024**2 or time.monotonic() > deadline:
                result["truncated"] = True
                diagnostics.append(
                    _diagnostic(
                        None,
                        "history_scan_limit",
                        "Historical scan is partial; history reduction requires owner approval",
                    )
                )
                break
            scanned += 1
            job_id: str | None = None
            try:
                validate_media_id(entry.name)
                job_id = entry.name
                if not entry.is_dir(follow_symlinks=False):
                    raise HistoryError(
                        "Unrecognized historical storage entry is preserved but refused"
                    )
                try:
                    record_size = (jobs_root / job_id / "job.json").lstat().st_size
                    read_bytes += min(max(0, record_size), 2 * 1024**2)
                except OSError:
                    read_bytes += 2 * 1024**2
                job, report_bytes = _read_historical_job_with_bytes(
                    jobs_root, job_id, include_candidates=False
                )
                read_bytes += report_bytes
                jobs.append(job)
            except (HistoryError, ValueError, OSError) as exc:
                code = exc.code if isinstance(exc, HistoryError) else "history_record_refused"
                diagnostic = _diagnostic(
                    job_id,
                    code,
                    "Historical entry is missing, malformed or linked; "
                    "original bytes are preserved",
                )
                diagnostic["entry_sha256"] = hashlib.sha256(
                    entry.name.encode("utf-8", errors="surrogatepass")
                ).hexdigest()
                diagnostics.append(diagnostic)
    except (HistoryError, OSError):
        result["available"] = False
        diagnostics.append(
            _diagnostic(
                None,
                "history_storage_unavailable",
                "Historical storage is unavailable; no complete history is asserted",
            )
        )
    jobs.sort(key=lambda job: (job["created_at"], job["job_id"]), reverse=True)
    return result
