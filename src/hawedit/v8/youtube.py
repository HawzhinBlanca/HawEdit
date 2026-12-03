"""Resolve a single YouTube podcast into the local episode source library."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Final
from urllib.parse import parse_qs, urlsplit

from hawedit.atomic_fs import (
    exclusive_file_lock,
    is_reparse_point,
    rename_directory_noreplace,
    rmtree_readonly_safe,
)

YOUTUBE_MAX_BYTES_ENV: Final[str] = "HAWEDIT_YOUTUBE_MAX_BYTES"
DEFAULT_YOUTUBE_MAX_BYTES: Final[int] = 20 * 1024 * 1024 * 1024
_MIN_DISK_FREE_BYTES: Final[int] = 1024 * 1024 * 1024


def _resolve_youtube_max_bytes() -> int:
    raw = os.environ.get(YOUTUBE_MAX_BYTES_ENV, "").strip()
    if not raw:
        return DEFAULT_YOUTUBE_MAX_BYTES
    try:
        limit = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{YOUTUBE_MAX_BYTES_ENV} must be a positive integer, got {raw!r}"
        ) from exc
    if limit <= 0:
        raise ValueError(f"{YOUTUBE_MAX_BYTES_ENV} must be a positive integer, got {raw!r}")
    return limit


def youtube_video_id(url: str) -> str:
    parsed = urlsplit(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path[:-1] if parsed.path.endswith("/") and len(parsed.path) > 1 else parsed.path
    video_id = ""
    if parsed.scheme == "https":
        if host == "youtu.be":
            video_id = path.removeprefix("/")
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
            if path == "/watch":
                ids = parse_qs(parsed.query).get("v", [])
                video_id = ids[0] if len(ids) == 1 else ""
            elif path.startswith(("/shorts/", "/live/")):
                video_id = path.split("/", 2)[-1]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
        raise ValueError("Enter an HTTPS YouTube video URL for one episode")
    return video_id


def _archived_movie(info: Path, video_id: str) -> Path | None:
    try:
        metadata = json.loads(info.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(metadata, dict) or metadata.get("id") != video_id:
        return None
    if str(metadata.get("extractor_key") or metadata.get("extractor")).lower() != "youtube":
        return None
    movie = info.with_name(info.name.removesuffix(".info.json") + ".mp4")
    return movie if movie.is_file() and movie.stat().st_size else None


def _find_cached_movie(library: Path, cached: Path, info_name: str, video_id: str) -> Path | None:
    candidates = [cached / info_name]
    if library.is_dir():
        candidates.extend(sorted(library.glob("*.info.json")))
    for info in candidates:
        movie = _archived_movie(info, video_id)
        if movie is not None:
            return movie
    return None


def resolve_youtube_source(url: str, library: Path) -> Path:
    """Reuse a matching local download, or fetch the canonical video into an isolated directory."""
    video_id = youtube_video_id(url)
    cached = library / video_id
    info_name = video_id + ".info.json"
    # Fast read-only cache check before touching library dir or creating a lock file.
    hit = _find_cached_movie(library, cached, info_name, video_id)
    if hit is not None:
        return hit
    library.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(
        library / f".{video_id}.lock",
        label=f"YouTube download lock for {video_id}",
        error_cls=ValueError,
        timeout_s=3 * 60 * 60,
        create_parent=True,
    ):
        hit = _find_cached_movie(library, cached, info_name, video_id)
        if hit is not None:
            return hit
        executable = shutil.which("yt-dlp")
        if executable is None:
            uv_tool = (
                Path.home() / ".local" / "bin" / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
            )
            executable = str(uv_tool) if uv_tool.is_file() else None
        if executable is None:
            raise ValueError(
                "Install yt-dlp for new downloads or select an existing source library"
            )
        from hawedit.captions import find_ffmpeg

        ff = find_ffmpeg()
        if ff is None or not ff.is_file():
            raise ValueError(
                "Pinned FFmpeg binary is required for YouTube downloads; "
                "run scripts/fetch-ffmpeg.sh"
            )
        ffmpeg_args = ["--ffmpeg-location", str(ff.parent)]
        max_bytes = _resolve_youtube_max_bytes()
        required_free = min(max_bytes, _MIN_DISK_FREE_BYTES)
        free_bytes = shutil.disk_usage(library).free
        if free_bytes < required_free:
            raise ValueError(
                f"Insufficient free disk space in {library} for YouTube download "
                f"({free_bytes} bytes free; require at least {required_free} bytes)"
            )
        with tempfile.TemporaryDirectory(prefix=f".{video_id}-tmp-", dir=library) as staging:
            bundle = Path(staging) / f"{video_id}.{uuid.uuid4().hex[:8]}"
            bundle.mkdir()
            cmd = [
                executable,
                "--ignore-config",
                "--no-playlist",
                "--no-progress",
                "--write-info-json",
                "--max-filesize",
                str(max_bytes),
                *ffmpeg_args,
                "-f",
                "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]",
                "--merge-output-format",
                "mp4",
                "-o",
                "%(id)s.%(ext)s",
                "--",
                "https://www.youtube.com/watch?v=" + video_id,
            ]
            result = subprocess.run(
                cmd,
                cwd=bundle,
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=3 * 60 * 60,
            )
            if result.returncode or _archived_movie(bundle / info_name, video_id) is None:
                err_lines = [ln.strip() for ln in (result.stderr or "").splitlines() if ln.strip()]
                detail = f": {err_lines[-1][:200]}" if err_lines else ""
                raise ValueError(f"YouTube download failed to produce a matching MP4{detail}")
            if cached.exists() and _archived_movie(cached / info_name, video_id) is None:
                try:
                    cached_stat = os.lstat(cached)
                except OSError as exc:
                    raise ValueError(f"Invalid YouTube cache path blocks {cached}: {exc}") from exc
                if (
                    cached.is_dir()
                    and not cached.is_symlink()
                    and not is_reparse_point(cached_stat)
                ):
                    stale = library / f".stale-{video_id}-{uuid.uuid4().hex[:8]}"
                    try:
                        cached.rename(stale)
                    except OSError as exc:
                        raise ValueError(
                            f"Stale YouTube cache directory {cached} could not be replaced: {exc}"
                        ) from exc
                    rmtree_readonly_safe(stale, ignore_errors=True)
                else:
                    raise ValueError(f"Invalid YouTube cache path blocks {cached}")
            try:
                rename_directory_noreplace(bundle, cached)
            except OSError as exc:
                if _archived_movie(cached / info_name, video_id) is None:
                    raise ValueError(
                        f"Failed to publish YouTube download into {cached}: {exc}"
                    ) from exc
    return cached / (video_id + ".mp4")
