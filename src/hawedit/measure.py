"""Independent measurement of a delivered clip — the ground-truth Level B verification engine.

Derives video, audio, scene, face framing, and caption reality directly from delivered
artifacts (.mp4, .ass), with zero access to the renderer's plan or internal pipeline state.
AST isolation guarantees this module never imports `hawedit.render` or `hawedit.pipeline`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final

from hawedit.captions import (
    DEFAULT_BOTTOM_CAPTION_BAND,
    MIN_LEGIBILITY_CONTRAST_RATIO,
    contrast_ratio,
    ffprobe_for,
    find_ffmpeg,
    parse_ass_colour,
    relative_luminance,
)
from hawedit.studio_private import PrivateDirectory, StudioStorageError

__all__ = [
    "AudioMeasurement",
    "BroadcastScorecard",
    "CaptionMeasurement",
    "ClipMeasurement",
    "FaceSample",
    "FaceTrackMeasurement",
    "FileSummary",
    "MeasureError",
    "SilenceInterval",
    "VideoMeasurement",
    "VmafMeasurement",
    "detect_caption_ink_in_band",
    "evaluate_broadcast_scorecard",
    "measure_caption_events_contrast",
    "measure_clip",
    "probe_caption_ink",
]

_SILENCE_START_RE: Final = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END_RE: Final = re.compile(
    r"silence_end:\s*(-?[\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)"
)
_SCENE_SHOWINFO_RE: Final = re.compile(r"pts_time:([\d.]+)")
_EBUR128_I_RE: Final = re.compile(
    r"Integrated loudness:\s+I:\s*(-?(?:inf|\d+(?:\.\d+)?))\s*LUFS",
    re.IGNORECASE,
)
_EBUR128_TP_RE: Final = re.compile(
    r"True peak:\s+Peak:\s*(-?(?:inf|\d+(?:\.\d+)?))\s*dBFS",
    re.IGNORECASE,
)
_EBUR128_LRA_RE: Final = re.compile(
    r"Loudness range:\s+LRA:\s*(-?(?:inf|\d+(?:\.\d+)?))\s*LU",
    re.IGNORECASE,
)
# Finite floor for FFmpeg ebur128 `-inf` silence readings so serialized JSON stays RFC-8259 valid.
_SILENCE_DB_FLOOR: Final = -120.0

# D-335: a Haar box shorter than this share of the frame height is caption text, not a face.
MIN_FACE_HEIGHT_SHARE: Final = 0.05


class MeasureError(RuntimeError):
    """Failure during independent artifact measurement."""


@dataclass(frozen=True)
class FileSummary:
    path: str
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VideoMeasurement:
    width: int
    height: int
    fps: float
    fps_ratio: str
    duration_ms: int
    frames_count: int
    bitrate_kbps: float
    codec: str
    pix_fmt: str
    color_space: str | None
    color_transfer: str | None
    color_primaries: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SilenceInterval:
    start_ms: int
    end_ms: int
    duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AudioMeasurement:
    codec: str
    sample_rate: int
    channels: int
    duration_ms: int
    integrated_lufs: float
    true_peak_db: float
    lra_lu: float
    silences: list[SilenceInterval]
    total_silence_ms: int
    silence_share: float

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "silences": [s.to_dict() for s in self.silences],
        }


@dataclass(frozen=True)
class FaceSample:
    t_ms: int
    box: list[int] | None
    face_height_share: float | None
    y_center_share: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FaceTrackMeasurement:
    sample_interval_ms: int
    samples_count: int
    face_detected_frames_count: int
    face_detected_share: float
    median_face_height_share: float | None
    median_y_center_share: float | None
    first_frame_face_share: float | None = None
    speaking_samples_count: int = 0
    speaking_face_frames_count: int = 0
    speaking_face_share: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CaptionMeasurement:
    events_count: int
    ink_energy_detected_share: float
    median_contrast_ratio: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VmafMeasurement:
    vmaf_score: float
    psnr_db: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BroadcastScorecard:
    """Deterministic broadcast quality scorecard derived from clip measurements (D-359)."""

    double_cuts_count: int
    zero_double_cuts: bool
    loudness_ok: bool
    contrast_ok: bool
    face_framing_ok: bool
    all_passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "double_cuts_count": self.double_cuts_count,
            "zero_double_cuts": self.zero_double_cuts,
            "loudness_ok": self.loudness_ok,
            "contrast_ok": self.contrast_ok,
            "face_framing_ok": self.face_framing_ok,
            "all_passed": self.all_passed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BroadcastScorecard:
        return cls(
            double_cuts_count=int(data["double_cuts_count"]),
            zero_double_cuts=bool(data["zero_double_cuts"]),
            loudness_ok=bool(data["loudness_ok"]),
            contrast_ok=bool(data["contrast_ok"]),
            face_framing_ok=bool(data["face_framing_ok"]),
            all_passed=bool(data["all_passed"]),
        )


def evaluate_broadcast_scorecard(measured: ClipMeasurement) -> BroadcastScorecard:
    """Evaluate deterministic broadcast delivery quality checks on a measured clip (D-359)."""
    cuts = sorted(int(c) for c in measured.scenes.get("cuts_ms", ()))
    double_cuts_count = sum(1 for a, b in pairwise(cuts) if (b - a) <= 80)
    zero_double_cuts = double_cuts_count == 0

    has_audio = measured.audio.channels > 0 and measured.audio.codec.lower() != "none"
    if has_audio:
        lufs = measured.audio.integrated_lufs
        peak = measured.audio.true_peak_db
        loudness_ok = (
            math.isfinite(lufs)
            and math.isfinite(peak)
            and (-16.0 <= lufs <= -12.5)
            and (peak <= -0.5)
        )
    else:
        loudness_ok = False

    if measured.captions.events_count > 0:
        contrast_ok = (
            measured.captions.median_contrast_ratio is not None
            and math.isfinite(measured.captions.median_contrast_ratio)
            and measured.captions.median_contrast_ratio >= 12.0
        )
    else:
        contrast_ok = True

    faces = measured.faces
    if faces.samples_count <= 0 or faces.face_detected_frames_count <= 0:
        face_framing_ok = True
    elif faces.speaking_samples_count > 0:
        face_framing_ok = faces.speaking_face_share >= 0.90 or faces.face_detected_share >= 0.90
    else:
        face_framing_ok = faces.face_detected_share >= 0.90

    all_passed = zero_double_cuts and loudness_ok and contrast_ok and face_framing_ok
    return BroadcastScorecard(
        double_cuts_count=double_cuts_count,
        zero_double_cuts=zero_double_cuts,
        loudness_ok=loudness_ok,
        contrast_ok=contrast_ok,
        face_framing_ok=face_framing_ok,
        all_passed=all_passed,
    )


@dataclass(frozen=True)
class ClipMeasurement:
    schema: int
    file: FileSummary
    video: VideoMeasurement
    audio: AudioMeasurement
    scenes: dict[str, list[int]]
    faces: FaceTrackMeasurement
    captions: CaptionMeasurement
    vmaf: VmafMeasurement | None
    tool_metadata: dict[str, str]
    broadcast_scorecard: BroadcastScorecard | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "file": self.file.to_dict(),
            "video": self.video.to_dict(),
            "audio": self.audio.to_dict(),
            "scenes": self.scenes,
            "faces": self.faces.to_dict(),
            "captions": self.captions.to_dict(),
            "vmaf": self.vmaf.to_dict() if self.vmaf else None,
            "tool_metadata": self.tool_metadata,
        }
        if self.broadcast_scorecard is not None:
            payload["broadcast_scorecard"] = self.broadcast_scorecard.to_dict()
        return payload

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, allow_nan=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClipMeasurement:
        vmaf_data = data.get("vmaf")
        scorecard_data = data.get("broadcast_scorecard")
        audio_data = data["audio"]
        silences = [
            SilenceInterval(
                start_ms=s["start_ms"],
                end_ms=s["end_ms"],
                duration_ms=s["duration_ms"],
            )
            for s in audio_data.get("silences", [])
        ]
        audio = AudioMeasurement(
            codec=audio_data["codec"],
            sample_rate=audio_data["sample_rate"],
            channels=audio_data["channels"],
            duration_ms=audio_data["duration_ms"],
            integrated_lufs=audio_data["integrated_lufs"],
            true_peak_db=audio_data["true_peak_db"],
            lra_lu=audio_data["lra_lu"],
            silences=silences,
            total_silence_ms=audio_data["total_silence_ms"],
            silence_share=audio_data["silence_share"],
        )
        return cls(
            schema=data["schema"],
            file=FileSummary(
                path=data["file"]["path"],
                sha256=data["file"]["sha256"],
                size_bytes=data["file"]["size_bytes"],
            ),
            video=VideoMeasurement(
                width=data["video"]["width"],
                height=data["video"]["height"],
                fps=data["video"]["fps"],
                fps_ratio=data["video"]["fps_ratio"],
                duration_ms=data["video"]["duration_ms"],
                frames_count=data["video"]["frames_count"],
                bitrate_kbps=data["video"]["bitrate_kbps"],
                codec=data["video"]["codec"],
                pix_fmt=data["video"]["pix_fmt"],
                color_space=data["video"].get("color_space"),
                color_transfer=data["video"].get("color_transfer"),
                color_primaries=data["video"].get("color_primaries"),
            ),
            audio=audio,
            scenes=data.get("scenes", {}),
            faces=FaceTrackMeasurement(
                sample_interval_ms=data["faces"]["sample_interval_ms"],
                samples_count=data["faces"]["samples_count"],
                face_detected_frames_count=data["faces"]["face_detected_frames_count"],
                face_detected_share=data["faces"]["face_detected_share"],
                median_face_height_share=data["faces"].get("median_face_height_share"),
                median_y_center_share=data["faces"].get("median_y_center_share"),
                first_frame_face_share=data["faces"].get("first_frame_face_share"),
                speaking_samples_count=data["faces"].get("speaking_samples_count", 0),
                speaking_face_frames_count=data["faces"].get("speaking_face_frames_count", 0),
                speaking_face_share=data["faces"].get("speaking_face_share", 1.0),
            ),
            captions=CaptionMeasurement(
                events_count=data["captions"]["events_count"],
                ink_energy_detected_share=data["captions"]["ink_energy_detected_share"],
                median_contrast_ratio=data["captions"].get("median_contrast_ratio"),
            ),
            vmaf=VmafMeasurement(
                vmaf_score=vmaf_data["vmaf_score"],
                psnr_db=vmaf_data.get("psnr_db"),
            )
            if vmaf_data
            else None,
            tool_metadata=data.get("tool_metadata", {}),
            broadcast_scorecard=(
                BroadcastScorecard.from_dict(scorecard_data)
                if isinstance(scorecard_data, dict)
                else None
            ),
        )

    @classmethod
    def from_json(cls, raw: str) -> ClipMeasurement:
        return cls.from_dict(json.loads(raw))


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _probe_optional_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or text.lower() == "n/a":
        return None
    return text


def _parse_probe_float(
    value: Any,
    *,
    field: str,
    video_path: Path,
    allow_zero: bool = False,
) -> float | None:
    text = _probe_optional_str(value)
    if text is None:
        return None
    try:
        parsed = float(text)
    except ValueError as exc:
        raise MeasureError(f"invalid ffprobe {field} for {video_path}: {value!r}") from exc
    if not math.isfinite(parsed) or parsed < 0.0 or (not allow_zero and parsed == 0.0):
        raise MeasureError(f"invalid ffprobe {field} for {video_path}: {value!r}")
    return parsed


def _parse_fps_ratio_value(raw: str, video_path: Path) -> float | None:
    try:
        if "/" in raw:
            num_s, den_s = raw.split("/", 1)
            num, den = float(num_s), float(den_s)
            if not (math.isfinite(num) and math.isfinite(den)):
                raise MeasureError(f"invalid frame rate {raw!r} in {video_path}")
            if num <= 0.0 or den <= 0.0:
                return None
            return num / den
        fps = float(raw)
    except ValueError as exc:
        raise MeasureError(f"invalid frame rate {raw!r} in {video_path}") from exc
    if not math.isfinite(fps):
        raise MeasureError(f"invalid frame rate {raw!r} in {video_path}")
    return None if fps <= 0.0 else fps


def _parse_probe_fps(video_stream: dict[str, Any], video_path: Path) -> tuple[float, str]:
    fps: float | None = None
    raw_ratio = ""
    for key in ("avg_frame_rate", "r_frame_rate"):
        candidate = _probe_optional_str(video_stream.get(key))
        if candidate is None:
            continue
        parsed = _parse_fps_ratio_value(candidate, video_path)
        if parsed is not None:
            fps, raw_ratio = parsed, candidate
            break
    if fps is None:
        raise MeasureError(
            f"missing or zero frame rate in {video_path} "
            f"(avg_frame_rate={video_stream.get('avg_frame_rate')!r}, "
            f"r_frame_rate={video_stream.get('r_frame_rate')!r})"
        )
    if not (1.0 <= fps <= 240.0):
        raise MeasureError(
            f"frame rate out of valid range [1.0, 240.0] for {video_path}: {raw_ratio!r} ({fps})"
        )
    return fps, raw_ratio


def probe_container(
    video_path: Path,
    ffprobe: Path,
) -> tuple[VideoMeasurement, dict[str, Any], FileSummary]:
    """Extract container and stream metadata via ffprobe."""
    if not video_path.is_file():
        raise MeasureError(f"video file does not exist: {video_path}")
    if not ffprobe.is_file():
        raise MeasureError(f"ffprobe executable not found: {ffprobe}")

    cmd = [
        str(ffprobe),
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate:"
        "stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,"
        "nb_frames,pix_fmt,color_space,color_transfer,color_primaries,"
        "sample_rate,channels,duration",
        "-of",
        "json",
        str(video_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60.0)
        data = json.loads(proc.stdout)
    except Exception as exc:
        raise MeasureError(f"ffprobe failed on {video_path}: {exc}") from exc

    streams = data.get("streams", [])
    format_info = data.get("format", {})

    video_stream: dict[str, Any] | None = None
    audio_stream: dict[str, Any] | None = None
    for stream in streams:
        if stream.get("codec_type") == "video" and video_stream is None:
            video_stream = stream
        elif stream.get("codec_type") == "audio" and audio_stream is None:
            audio_stream = stream

    if video_stream is None:
        raise MeasureError(f"no video stream found in {video_path}")

    width = int(video_stream.get("width", 0))
    height = int(video_stream.get("height", 0))
    codec = str(video_stream.get("codec_name", "unknown"))
    pix_fmt = str(video_stream.get("pix_fmt", "unknown"))
    fps, fps_ratio = _parse_probe_fps(video_stream, video_path)

    dur_raw = _probe_optional_str(video_stream.get("duration"))
    duration_s = _parse_probe_float(
        video_stream.get("duration"), field="stream duration", video_path=video_path
    )
    if duration_s is None:
        dur_raw = _probe_optional_str(format_info.get("duration"))
        duration_s = _parse_probe_float(
            format_info.get("duration"), field="format duration", video_path=video_path
        )
    if duration_s is None:
        raise MeasureError(f"missing ffprobe duration for {video_path}")
    duration_ms = int(round(duration_s * 1000.0))
    if duration_ms <= 0:
        raise MeasureError(
            f"ffprobe returned non-positive duration for {video_path}: {duration_s!r} s"
        )

    nb_frames = video_stream.get("nb_frames")
    if nb_frames is not None and str(nb_frames).isdecimal():
        frames_count = int(nb_frames)
    else:
        frames_count = int(round(duration_s * fps))

    bitrate_bps = _parse_probe_float(
        format_info.get("bit_rate"),
        field="format bit_rate",
        video_path=video_path,
        allow_zero=True,
    )
    if bitrate_bps is None:
        bitrate_bps = _parse_probe_float(
            video_stream.get("bit_rate"),
            field="stream bit_rate",
            video_path=video_path,
            allow_zero=True,
        )
    bitrate_kbps = (bitrate_bps / 1000.0) if bitrate_bps is not None else 0.0

    video_meas = VideoMeasurement(
        width=width,
        height=height,
        fps=round(fps, 4),
        fps_ratio=fps_ratio,
        duration_ms=duration_ms,
        frames_count=frames_count,
        bitrate_kbps=round(bitrate_kbps, 2),
        codec=codec,
        pix_fmt=pix_fmt,
        color_space=video_stream.get("color_space"),
        color_transfer=video_stream.get("color_transfer"),
        color_primaries=video_stream.get("color_primaries"),
    )

    size_raw = _probe_optional_str(format_info.get("size"))
    if size_raw is None:
        size_bytes = video_path.stat().st_size
    else:
        try:
            size_bytes = int(size_raw)
        except ValueError as exc:
            raise MeasureError(f"invalid ffprobe size for {video_path}: {size_raw!r}") from exc
        if size_bytes < 0:
            raise MeasureError(f"invalid ffprobe size for {video_path}: {size_raw!r}")

    file_summary = FileSummary(
        path=str(video_path.resolve()),
        sha256=_file_sha256(video_path),
        size_bytes=size_bytes,
    )

    audio_info = audio_stream or {
        "codec_name": "none",
        "sample_rate": 0,
        "channels": 0,
        "duration": dur_raw or str(duration_s),
    }
    return video_meas, audio_info, file_summary


def probe_audio_dynamics(
    video_path: Path,
    ffmpeg: Path,
    audio_info: dict[str, Any],
    total_duration_ms: int,
) -> AudioMeasurement:
    """Run ebur128 loudness analysis and silencedetect to measure audio dynamics."""
    cmd = [
        str(ffmpeg),
        "-nostdin",
        "-i",
        str(video_path),
        "-filter_complex",
        "[0:a]ebur128=peak=true,silencedetect=noise=-30dB:d=0.25[outa]",
        "-map",
        "[outa]",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=180.0)
        stderr = proc.stderr
    except Exception as exc:
        raise MeasureError(f"ffmpeg audio analysis failed on {video_path}: {exc}") from exc

    i_match = _EBUR128_I_RE.search(stderr)
    tp_match = _EBUR128_TP_RE.search(stderr)
    lra_match = _EBUR128_LRA_RE.search(stderr)
    if i_match is None or tp_match is None or lra_match is None:
        missing = [
            name
            for name, match in (
                ("integrated_lufs", i_match),
                ("true_peak_db", tp_match),
                ("lra_lu", lra_match),
            )
            if match is None
        ]
        raise MeasureError(
            f"missing ebur128 summary ({', '.join(missing)}) in ffmpeg output for {video_path}"
        )

    integrated_lufs = float(i_match.group(1))
    true_peak_db = float(tp_match.group(1))
    lra_lu = float(lra_match.group(1))
    if (
        math.isnan(integrated_lufs)
        or integrated_lufs == math.inf
        or math.isnan(true_peak_db)
        or true_peak_db == math.inf
        or not math.isfinite(lra_lu)
    ):
        raise MeasureError(
            f"invalid ebur128 summary values for {video_path}: "
            f"I={integrated_lufs}, TP={true_peak_db}, LRA={lra_lu}"
        )

    silences: list[SilenceInterval] = []
    current_start: float | None = None

    for line in stderr.splitlines():
        start_m = _SILENCE_START_RE.search(line)
        if start_m:
            current_start = float(start_m.group(1))
        end_m = _SILENCE_END_RE.search(line)
        if end_m and current_start is not None:
            end_s = float(end_m.group(1))
            dur_s = float(end_m.group(2))
            start_ms = max(0, int(round(current_start * 1000.0)))
            end_ms = int(round(end_s * 1000.0))
            dur_ms = int(round(dur_s * 1000.0))
            silences.append(SilenceInterval(start_ms=start_ms, end_ms=end_ms, duration_ms=dur_ms))
            current_start = None

    audio_dur_s = _parse_probe_float(
        audio_info.get("duration"),
        field="audio stream duration",
        video_path=video_path,
        allow_zero=True,
    )
    audio_duration_ms = (
        int(round(audio_dur_s * 1000.0)) if audio_dur_s is not None else total_duration_ms
    )

    total_silence_ms = sum(s.duration_ms for s in silences)
    silence_share = round(total_silence_ms / audio_duration_ms, 4) if audio_duration_ms > 0 else 0.0

    sr_raw = _probe_optional_str(audio_info.get("sample_rate"))
    ch_raw = _probe_optional_str(audio_info.get("channels"))
    try:
        sample_rate = int(sr_raw) if sr_raw is not None else 0
        channels = int(ch_raw) if ch_raw is not None else 0
    except ValueError as exc:
        raise MeasureError(f"invalid audio stream metadata for {video_path}: {exc}") from exc

    return AudioMeasurement(
        codec=str(audio_info.get("codec_name", "unknown")),
        sample_rate=sample_rate,
        channels=channels,
        duration_ms=audio_duration_ms,
        integrated_lufs=(
            _SILENCE_DB_FLOOR if integrated_lufs == -math.inf else round(integrated_lufs, 2)
        ),
        true_peak_db=_SILENCE_DB_FLOOR if true_peak_db == -math.inf else round(true_peak_db, 2),
        lra_lu=round(lra_lu, 2),
        silences=silences,
        total_silence_ms=total_silence_ms,
        silence_share=silence_share,
    )


def probe_scene_cuts(video_path: Path, ffmpeg: Path) -> list[int]:
    """Detect visual shot cuts using scene change detection filter."""
    cmd = [
        str(ffmpeg),
        "-nostdin",
        "-i",
        str(video_path),
        "-vf",
        "select='gt(scene,0.25)',showinfo",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=180.0)
        stderr = proc.stderr
    except Exception as exc:
        raise MeasureError(f"ffmpeg scene cut detection failed on {video_path}: {exc}") from exc

    cuts_ms: list[int] = []
    for line in stderr.splitlines():
        if "showinfo" in line:
            m = _SCENE_SHOWINFO_RE.search(line)
            if m:
                t_s = float(m.group(1))
                cuts_ms.append(int(round(t_s * 1000.0)))
    return sorted(cuts_ms)


def _ass_time_to_ms(time_str: str) -> int:
    h, m, s_cs = time_str.split(":", 2)
    s, cs = s_cs.split(".", 1)
    return int(h) * 3600000 + int(m) * 60000 + int(s) * 1000 + int(cs.ljust(3, "0")[:3])


def _parse_ass_dialogue_cues_with_bands(ass_path: Path) -> list[tuple[int, int, str]]:
    """Parse dialogue cue start/end times (ms) and vertical screen band from an ASS file."""
    cues: list[tuple[int, int, str]] = []
    if not ass_path.is_file():
        return cues

    content = ass_path.read_text(encoding="utf-8", errors="replace")
    style_alignments: dict[str, int] = {}
    for line in content.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("Style:"):
            s_parts = [p.strip() for p in trimmed.split(":", 1)[1].split(",")]
            if len(s_parts) >= 23:
                with suppress(ValueError):
                    style_alignments[s_parts[0]] = int(s_parts[18])

    for line in content.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            if len(parts) >= 10:
                start_str, end_str = parts[1].strip(), parts[2].strip()
                style_name = parts[3].strip()
                text = parts[9]
                try:
                    start_ms = _ass_time_to_ms(start_str)
                    end_ms = _ass_time_to_ms(end_str)
                except Exception:
                    continue
                if end_ms <= start_ms:
                    continue
                alignment: int | None = None
                an_match = re.search(r"\\an([1-9])\b", text)
                if an_match:
                    alignment = int(an_match.group(1))
                elif style_name in style_alignments:
                    alignment = style_alignments[style_name]
                if alignment in (7, 8, 9):
                    band = "top"
                elif alignment in (4, 5, 6):
                    band = "center"
                elif alignment in (1, 2, 3):
                    band = "bottom"
                elif style_name.startswith(("KurdishTop", "Hook", "Callout")):
                    band = "top"
                elif style_name == "EndCard":
                    band = "center"
                else:
                    band = "bottom"
                cues.append((start_ms, end_ms, band))
    return cues


def _parse_ass_dialogue_cues(ass_path: Path) -> list[tuple[int, int]]:
    """Parse dialogue cue start and end times in milliseconds from ASS file."""
    return [
        (start_ms, end_ms) for start_ms, end_ms, _ in _parse_ass_dialogue_cues_with_bands(ass_path)
    ]


def probe_face_tracking(
    video_path: Path,
    sample_fps: float = 5.0,
    *,
    speech_intervals: list[tuple[int, int]] | None = None,
    ass_path: Path | None = None,
) -> FaceTrackMeasurement:
    """Sample video frames and extract face detection and framing metrics via OpenCV."""
    try:
        import cv2
    except ImportError as exc:
        raise MeasureError("OpenCV is required for face tracking measurement") from exc

    if speech_intervals is None and ass_path is not None and ass_path.is_file():
        speech_intervals = _parse_ass_dialogue_cues(ass_path)

    data_attr = getattr(cv2, "data", None)
    cascades_dir = Path(getattr(data_attr, "haarcascades", "")) if data_attr else Path()
    frontal_path = cascades_dir / "haarcascade_frontalface_default.xml"
    profile_path = cascades_dir / "haarcascade_profileface.xml"

    frontal = cv2.CascadeClassifier(str(frontal_path))
    profile = cv2.CascadeClassifier(str(profile_path))
    if frontal.empty():
        raise MeasureError(f"OpenCV could not load frontal face cascade from {frontal_path}")

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise MeasureError(f"OpenCV cannot open {video_path}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    duration_s = total_frames / fps if fps > 0 else 0.0

    step_s = 1.0 / sample_fps if sample_fps > 0 else 0.2
    step_ms = int(round(step_s * 1000.0))

    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1920

    def faces(cascade: Any, image: Any) -> list[tuple[int, int, int, int]]:
        """One cascade's detections that are tall enough to be a face (D-335)."""
        found = cascade.detectMultiScale(image, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
        return [
            (int(x), int(y), int(w), int(h))
            for (x, y, w, h) in found
            if float(h) / float(height) >= MIN_FACE_HEIGHT_SHARE
        ]

    samples_count = 0
    face_detected_count = 0
    speaking_samples_count = 0
    speaking_face_count = 0
    height_shares: list[float] = []
    y_center_shares: list[float] = []
    first_frame_face_share: float | None = None

    try:
        current_t_s = 0.0
        while current_t_s <= duration_s:
            cap.set(cv2.CAP_PROP_POS_MSEC, current_t_s * 1000.0)
            ret, frame = cap.read()
            if not ret:
                break

            samples_count += 1
            current_t_ms = int(round(current_t_s * 1000.0))
            is_speaking = False
            if speech_intervals is not None:
                is_speaking = any(
                    s_start <= current_t_ms <= s_end for s_start, s_end in speech_intervals
                )
                if is_speaking:
                    speaking_samples_count += 1

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            boxes = faces(frontal, gray)
            if not boxes and not profile.empty():
                boxes = faces(profile, gray)
                if not boxes:
                    frame_w = gray.shape[1]
                    boxes = [
                        (frame_w - (fx + fw), fy, fw, fh)
                        for (fx, fy, fw, fh) in faces(profile, cv2.flip(gray, 1))
                    ]

            if boxes:
                face_detected_count += 1
                if is_speaking:
                    speaking_face_count += 1
                largest = max(boxes, key=lambda b: int(b[2]) * int(b[3]))
                _, y, _, h = largest
                h_share = float(h) / float(height)
                y_center = (float(y) + float(h) / 2.0) / float(height)
                height_shares.append(h_share)
                y_center_shares.append(y_center)
                if samples_count == 1:
                    first_frame_face_share = round(h_share, 4)
            elif samples_count == 1:
                first_frame_face_share = 0.0

            current_t_s += step_s
    finally:
        cap.release()

    face_detected_share = (
        round(face_detected_count / samples_count, 4) if samples_count > 0 else 0.0
    )
    speaking_face_share = (
        round(speaking_face_count / speaking_samples_count, 4)
        if speaking_samples_count > 0
        else 1.0
    )
    median_h_share = (
        round(float(sorted(height_shares)[len(height_shares) // 2]), 4) if height_shares else None
    )
    median_y_center = (
        round(float(sorted(y_center_shares)[len(y_center_shares) // 2]), 4)
        if y_center_shares
        else None
    )

    return FaceTrackMeasurement(
        sample_interval_ms=step_ms,
        samples_count=samples_count,
        face_detected_frames_count=face_detected_count,
        face_detected_share=face_detected_share,
        median_face_height_share=median_h_share,
        median_y_center_share=median_y_center,
        first_frame_face_share=first_frame_face_share,
        speaking_samples_count=speaking_samples_count,
        speaking_face_frames_count=speaking_face_count,
        speaking_face_share=speaking_face_share,
    )


def _caption_stroke_contrast(band: Any, mask: Any) -> float | None:
    """Observe detected stroke pixels against their immediate surround in linear RGB."""
    import cv2
    import numpy as np

    foreground = mask.astype(bool)
    surround = cv2.dilate(mask.astype(np.uint8), np.ones((5, 5), dtype=np.uint8)).astype(bool)
    surround &= ~foreground
    if not np.any(foreground) or not np.any(surround):
        return None

    def luminance(selected: Any) -> float:
        pixels = band[selected]
        if len(band.shape) == 2:
            value = int(round(float(np.median(pixels))))
            return relative_luminance(value, value, value)
        b, g, r = np.median(pixels, axis=0)
        return relative_luminance(int(round(r)), int(round(g)), int(round(b)))

    return round(contrast_ratio(luminance(foreground), luminance(surround)), 2)


def detect_caption_ink_in_band(
    frame: Any,
    band_top: int,
    band_bottom: int,
    *,
    source_frame: Any | None = None,
) -> tuple[bool, float | None]:
    """Detect whether actual caption text ink is present in the frame band.

    Rejects textured backgrounds (high Laplacian variance with no text structure).
    Returns (has_ink, contrast_ratio).
    """
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise MeasureError("OpenCV and numpy are required for caption ink detection") from exc

    height = frame.shape[0]
    scale_y = height / 1920.0
    band = frame[band_top:band_bottom, :]
    if band.size == 0:
        return False, None

    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY) if len(band.shape) == 3 else band

    # Differential observation if source_frame is available
    if (
        source_frame is not None
        and hasattr(source_frame, "shape")
        and source_frame.shape == frame.shape
    ):
        source_band = source_frame[band_top:band_bottom, :]
        source_gray = (
            cv2.cvtColor(source_band, cv2.COLOR_BGR2GRAY)
            if len(source_band.shape) == 3
            else source_band
        )
        diff = cv2.absdiff(gray, source_gray)
        diff_high = (diff > 35).astype(np.uint8)
        diff_count = int(np.sum(diff_high))
        min_diff_pixels = max(10, int(50 * scale_y * scale_y))
        if diff_count >= min_diff_pixels:
            return True, _caption_stroke_contrast(band, diff_high)
        if float(np.mean(diff)) < 3.0:
            return False, None

    # Text stroke detection in candidate frame:
    bright = (gray > 175).astype(np.uint8)
    dark = (gray < 75).astype(np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3) if scale_y < 0.5 else (5, 5))

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(bright)
    text_pixels = 0
    text_comps = 0
    text_mask = np.zeros(gray.shape, dtype=np.uint8)
    min_comp_h = max(4, int(10 * scale_y))
    max_comp_h = max(20, int(120 * scale_y))
    min_comp_w = max(2, int(4 * scale_y))
    max_comp_w = max(30, int(700 * scale_y))
    min_comp_area = max(5, int(15 * scale_y * scale_y))
    min_outline_overlap = max(1, int(4 * scale_y))

    band_h, band_w = gray.shape
    pad = 1 if scale_y < 0.5 else 2
    mean_gray = float(np.mean(gray))
    for i in range(1, num_labels):
        w = int(stats[i, cv2.CC_STAT_WIDTH])
        h_c = int(stats[i, cv2.CC_STAT_HEIGHT])
        area = int(stats[i, cv2.CC_STAT_AREA])
        if (
            min_comp_h <= h_c <= max_comp_h
            and min_comp_w <= w <= max_comp_w
            and area >= min_comp_area
        ):
            left = int(stats[i, cv2.CC_STAT_LEFT])
            top = int(stats[i, cv2.CC_STAT_TOP])
            y0 = max(0, top - pad)
            y1 = min(band_h, top + h_c + pad)
            x0 = max(0, left - pad)
            x1 = min(band_w, left + w + pad)
            comp_mask = (labels[y0:y1, x0:x1] == i).astype(np.uint8)
            comp_outline = cv2.dilate(comp_mask, kernel) & dark[y0:y1, x0:x1]
            if int(np.sum(comp_outline)) >= min_outline_overlap or mean_gray < 70:
                text_pixels += area
                text_comps += 1
                text_mask[y0:y1, x0:x1] |= comp_mask

    row_bright = np.sum(bright, axis=1)
    max_row = float(np.max(row_bright)) if len(row_bright) > 0 else 0.0
    mean_row = float(np.mean(row_bright)) if len(row_bright) > 0 else 0.0
    peak_ratio = max_row / (mean_row + 1e-4)

    min_text_pixels = max(10, int(60 * scale_y * scale_y))
    if (
        text_comps >= 1
        and text_pixels >= min_text_pixels
        and (peak_ratio >= 1.3 or text_pixels >= min_text_pixels * 3)
    ):
        return True, _caption_stroke_contrast(band, text_mask)

    # Dark text / plate on bright background:
    if mean_gray > 165:
        num_dark_labels, dark_labels, dark_stats, _ = cv2.connectedComponentsWithStats(dark)
        dark_text_comps = 0
        dark_pixels = 0
        dark_mask = np.zeros(gray.shape, dtype=np.uint8)
        for i in range(1, num_dark_labels):
            w = int(dark_stats[i, cv2.CC_STAT_WIDTH])
            h_c = int(dark_stats[i, cv2.CC_STAT_HEIGHT])
            area = int(dark_stats[i, cv2.CC_STAT_AREA])
            if (
                min_comp_h <= h_c <= max_comp_h
                and min_comp_w <= w <= max_comp_w
                and area >= min_comp_area
            ):
                left = int(dark_stats[i, cv2.CC_STAT_LEFT])
                top = int(dark_stats[i, cv2.CC_STAT_TOP])
                dark_text_comps += 1
                dark_pixels += area
                dark_mask[top : top + h_c, left : left + w] |= (
                    dark_labels[top : top + h_c, left : left + w] == i
                ).astype(np.uint8)
        if dark_text_comps >= 1 and dark_pixels >= min_text_pixels:
            return True, _caption_stroke_contrast(band, dark_mask)

    return False, None


def probe_caption_ink(
    video_path: Path,
    ass_path: Path | None = None,
    source_video_path: Path | None = None,
) -> CaptionMeasurement:
    """Measure subtitle ink presence and contrast in the caption band."""
    cues = _parse_ass_dialogue_cues_with_bands(ass_path) if ass_path else []
    if not cues:
        return CaptionMeasurement(
            events_count=0,
            ink_energy_detected_share=0.0,
            median_contrast_ratio=None,
        )

    try:
        import cv2
    except ImportError as exc:
        raise MeasureError("OpenCV is required for caption ink measurement") from exc

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return CaptionMeasurement(
            events_count=len(cues),
            ink_energy_detected_share=0.0,
            median_contrast_ratio=None,
        )

    cap_src: Any | None = None
    if source_video_path is not None and source_video_path.is_file():
        cap_src = cv2.VideoCapture(str(source_video_path))
        if not cap_src.isOpened():
            cap_src = None

    try:
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1920
        band_ranges = {
            "top": (int(height * 0.02), int(height * 0.40)),
            "center": (int(height * 0.30), int(height * 0.70)),
            "bottom": (int(height * 0.65), int(height * 0.95)),
        }

        events_with_ink = 0
        contrast_ratios: list[float] = []

        for start_ms, end_ms, band_name in cues:
            mid_ms = (start_ms + end_ms) / 2.0
            cap.set(cv2.CAP_PROP_POS_MSEC, mid_ms)
            ret, frame = cap.read()
            if not ret:
                continue

            src_frame: Any | None = None
            if cap_src is not None:
                cap_src.set(cv2.CAP_PROP_POS_MSEC, mid_ms)
                ret_src, s_frame = cap_src.read()
                if ret_src:
                    src_frame = s_frame

            band_top, band_bottom = band_ranges[band_name]
            has_ink, contrast = detect_caption_ink_in_band(
                frame, band_top, band_bottom, source_frame=src_frame
            )
            if has_ink:
                events_with_ink += 1
                if contrast is not None:
                    contrast_ratios.append(contrast)
    finally:
        cap.release()
        if cap_src is not None:
            cap_src.release()

    ink_share = round(events_with_ink / len(cues), 4) if cues else 0.0
    median_contrast = (
        round(float(sorted(contrast_ratios)[len(contrast_ratios) // 2]), 2)
        if contrast_ratios
        else None
    )

    return CaptionMeasurement(
        events_count=len(cues),
        ink_energy_detected_share=ink_share,
        median_contrast_ratio=median_contrast,
    )


def measure_caption_events_contrast(
    video_path: Path,
    ass_path: Path,
    *,
    text_colour: str = "&H00FFFFFF",
    min_contrast: float = MIN_LEGIBILITY_CONTRAST_RATIO,
    band: tuple[int, int] = DEFAULT_BOTTOM_CAPTION_BAND,
) -> list[tuple[int, int, float, bool]]:
    """Measure per-event contrast between text colour and caption band video luminance.

    Returns a list of (start_ms, end_ms, contrast_ratio, needs_plate) records.
    If contrast_ratio < min_contrast, needs_plate is True.
    """
    cues = _parse_ass_dialogue_cues(ass_path)
    if not cues:
        return []

    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise MeasureError(
            "OpenCV and numpy are required for caption contrast measurement"
        ) from exc

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []

    try:
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1920
        scale_y = height / 1920.0
        band_top = max(0, int(band[0] * scale_y))
        band_bottom = min(height, int(band[1] * scale_y))

        r_t, g_t, b_t = parse_ass_colour(text_colour)
        lum_text = relative_luminance(r_t, g_t, b_t)

        records: list[tuple[int, int, float, bool]] = []
        for start_ms, end_ms in cues:
            mid_ms = (start_ms + end_ms) / 2.0
            cap.set(cv2.CAP_PROP_POS_MSEC, mid_ms)
            ret, frame = cap.read()
            if not ret:
                continue

            band_slice = frame[band_top:band_bottom, :]
            gray = cv2.cvtColor(band_slice, cv2.COLOR_BGR2GRAY)
            float_gray = np.asarray(gray, dtype=float)
            med_val = int(np.median(float_gray))
            lum_bg = relative_luminance(med_val, med_val, med_val)

            cr = round(contrast_ratio(lum_text, lum_bg), 2)
            needs_plate = bool(cr < min_contrast)
            records.append((start_ms, end_ms, cr, needs_plate))
    finally:
        cap.release()
    return records


def _read_vmaf_json(path: Path, *, limit: int) -> object:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("native comparison report is empty or oversized")

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("native comparison report contains a duplicate key")
            result[key] = value
        return result

    def constant(value: str) -> object:
        raise ValueError("native comparison report contains a nonfinite constant: " + value)

    return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _vmaf_observation_score(document: object, expected_frames: int) -> float:
    if (
        not isinstance(document, dict)
        or not isinstance(document.get("version"), str)
        or not document["version"].strip()
        or len(document["version"]) > 128
    ):
        raise ValueError("native VMAF report must have a versioned object")
    frames = document.get("frames")
    if not isinstance(frames, list) or len(frames) != expected_frames or not frames:
        raise ValueError("native VMAF report does not cover the complete frame sequence")

    def score(value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("native VMAF score must be numeric")
        result = float(value)
        if not math.isfinite(result) or not 0 <= result <= 100:
            raise ValueError("native VMAF score must be finite and within 0..100")
        return result

    scores: list[float] = []
    for index, frame in enumerate(frames):
        if (
            not isinstance(frame, dict)
            or type(frame.get("frameNum")) is not int
            or frame["frameNum"] != index
            or not isinstance(frame.get("metrics"), dict)
        ):
            raise ValueError("native VMAF frame indices or metrics are invalid")
        scores.append(score(frame["metrics"].get("vmaf")))
    pooled = document.get("pooled_metrics")
    if not isinstance(pooled, dict) or not isinstance(pooled.get("vmaf"), dict):
        raise ValueError("native VMAF report has no pooled observations")
    mean = score(pooled["vmaf"].get("mean"))
    for field, expected in (
        ("mean", math.fsum(scores) / len(scores)),
        ("min", min(scores)),
        ("max", max(scores)),
    ):
        if not math.isclose(
            score(pooled["vmaf"].get(field)), expected, rel_tol=0, abs_tol=0.000002
        ):
            raise ValueError("native VMAF pooled observations disagree with the frames")
    return mean


def _parse_vmaf_timeline(document: object) -> list[tuple[Fraction, Fraction, int, int, str]]:
    if not isinstance(document, dict) or not isinstance(document.get("frames"), list):
        raise ValueError("native comparison timeline must contain decoded frames")
    result: list[tuple[Fraction, Fraction, int, int, str]] = []
    origin: Fraction | None = None
    previous: Fraction | None = None
    for frame in document["frames"]:
        if not isinstance(frame, dict):
            raise ValueError("native comparison frame must be an object")
        timestamp = frame.get("best_effort_timestamp_time")
        duration = frame.get("duration_time", frame.get("pkt_duration_time"))
        width, height, pixel_format = frame.get("width"), frame.get("height"), frame.get("pix_fmt")
        if (
            not isinstance(timestamp, str)
            or not isinstance(duration, str)
            or type(width) is not int
            or type(height) is not int
            or not isinstance(pixel_format, str)
            or not pixel_format
        ):
            raise ValueError("native comparison frame has missing clock or geometry")
        try:
            time_, length = Fraction(timestamp), Fraction(duration)
        except (ValueError, ArithmeticError) as exc:
            raise ValueError("native comparison frame clocks must be finite numbers") from exc
        if length <= 0 or width <= 0 or height <= 0 or (previous is not None and time_ <= previous):
            raise ValueError("native comparison frame clocks or geometry are invalid")
        if origin is None:
            origin = time_
        result.append((time_ - origin, length, width, height, pixel_format))
        previous = time_
    if not result:
        raise ValueError("native comparison timeline has no decoded frames")
    return result


def _vmaf_input_binding(path: Path) -> tuple[int, str]:
    size = path.stat().st_size
    if not path.is_file() or not 0 < size <= 32 * 1024**3:
        raise ValueError("native comparison input must be a bounded nonempty file")
    digest = hashlib.sha256()
    remaining = size
    with path.open("rb") as stream:
        while remaining:
            chunk = stream.read(min(65536, remaining))
            if not chunk:
                raise ValueError("native comparison input shortened while reading")
            remaining -= len(chunk)
            digest.update(chunk)
        if stream.read(1):
            raise ValueError("native comparison input grew while reading")
    return size, digest.hexdigest()


def probe_vmaf(
    video_path: Path,
    mezzanine_path: Path,
    ffmpeg: Path,
) -> VmafMeasurement | None:
    """Observe optional VMAF on complete compatible frames; refusal is unknown.

    Channel PSNR is not the legacy global-average psnr_db, so it stays unknown.
    These pixel observations are neither editorial fidelity nor publication authority.
    """
    try:
        video, reference, binary = video_path.resolve(), mezzanine_path.resolve(), ffmpeg.resolve()
        ffprobe = ffprobe_for(binary)
        bindings = {path: _vmaf_input_binding(path) for path in (video, reference, binary, ffprobe)}
        with TemporaryDirectory(prefix="hawedit-vmaf-") as temporary:
            private = PrivateDirectory(Path(temporary) / "observations", exclusive=True)
            directory = private.path
            timelines = []
            for index, media in enumerate((video, reference)):
                report = directory / f"timeline-{index}.json"
                with private.open_new_file(report.name) as output:
                    subprocess.run(
                        [
                            str(ffprobe),
                            "-v",
                            "error",
                            "-select_streams",
                            "v:0",
                            "-show_entries",
                            "frame=best_effort_timestamp_time,duration_time,"
                            "pkt_duration_time,width,height,pix_fmt",
                            "-of",
                            "json",
                            str(media),
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.DEVNULL,
                        check=True,
                        timeout=240,
                    )
                private.check_file(report.name)
                timelines.append(_parse_vmaf_timeline(_read_vmaf_json(report, limit=16 * 1024**2)))
            if timelines[0] != timelines[1]:
                raise ValueError("decoded reference clocks or geometry are incompatible")
            with private.open_new_file("observations.json"):
                pass
            subprocess.run(
                [
                    str(binary),
                    "-hide_banner",
                    "-nostdin",
                    "-xerror",
                    "-v",
                    "error",
                    "-i",
                    str(video),
                    "-i",
                    str(reference),
                    "-lavfi",
                    "[0:v]settb=AVTB,setpts=PTS-STARTPTS[main];"
                    "[1:v]settb=AVTB,setpts=PTS-STARTPTS[ref];"
                    "[main][ref]libvmaf=log_fmt=json:log_path=observations.json:"
                    "pool=mean:n_subsample=1:shortest=1:repeatlast=0:eof_action=endall",
                    "-f",
                    "null",
                    "-",
                ],
                cwd=directory,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=240,
            )
            private.check_file("observations.json")
            mean = _vmaf_observation_score(
                _read_vmaf_json(directory / "observations.json", limit=64 * 1024**2),
                len(timelines[0]),
            )
            if any(_vmaf_input_binding(path) != before for path, before in bindings.items()):
                raise ValueError("native comparison inputs changed during observation")
            private.verify()
            return VmafMeasurement(vmaf_score=round(mean, 2), psnr_db=None)
    except (
        OSError,
        StudioStorageError,
        subprocess.SubprocessError,
        ValueError,
        TypeError,
        ArithmeticError,
        RecursionError,
    ):
        return None


def measure_clip(
    video_path: Path,
    ass_path: Path | None = None,
    mezzanine_path: Path | None = None,
    ffmpeg: Path | None = None,
    *,
    speech_intervals: list[tuple[int, int]] | None = None,
) -> ClipMeasurement:
    """Measure a delivered media file independently, returning full ClipMeasurement."""
    resolved_ffmpeg = ffmpeg or find_ffmpeg()
    if resolved_ffmpeg is None or not resolved_ffmpeg.is_file():
        raise MeasureError("ffmpeg binary could not be found")
    ffprobe = ffprobe_for(resolved_ffmpeg)

    video_meas, audio_info, file_summary = probe_container(video_path, ffprobe)
    audio_meas = probe_audio_dynamics(
        video_path, resolved_ffmpeg, audio_info, video_meas.duration_ms
    )
    scene_cuts = probe_scene_cuts(video_path, resolved_ffmpeg)
    face_meas = probe_face_tracking(
        video_path,
        speech_intervals=speech_intervals,
        ass_path=ass_path,
    )
    caption_meas = probe_caption_ink(video_path, ass_path, source_video_path=mezzanine_path)
    vmaf_meas = probe_vmaf(video_path, mezzanine_path, resolved_ffmpeg) if mezzanine_path else None

    proc = subprocess.run(
        [str(resolved_ffmpeg), "-version"],
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    first_line = proc.stdout.splitlines()[0] if proc.stdout else "unknown"

    measurement = ClipMeasurement(
        schema=1,
        file=file_summary,
        video=video_meas,
        audio=audio_meas,
        scenes={"cuts_ms": scene_cuts},
        faces=face_meas,
        captions=caption_meas,
        vmaf=vmaf_meas,
        tool_metadata={
            "ffmpeg_version": first_line,
            "measured_at": datetime.now(UTC).isoformat(),
        },
    )
    return replace(measurement, broadcast_scorecard=evaluate_broadcast_scorecard(measurement))


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint:
    python -m hawedit.measure <clip.mp4> [--ass <clip.ass>] [--out <output.json>]
    """
    parser = argparse.ArgumentParser(
        description="Independent measurement of a delivered media clip"
    )
    parser.add_argument("video", type=Path, help="Delivered MP4 video file path")
    parser.add_argument("--ass", type=Path, default=None, help="Optional ASS subtitle file path")
    parser.add_argument(
        "--mezzanine", type=Path, default=None, help="Optional lossless mezzanine MP4"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output JSON path (default: <video>.measured.json)",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON to stdout")

    args = parser.parse_args(argv)

    try:
        measurement = measure_clip(
            video_path=args.video,
            ass_path=args.ass,
            mezzanine_path=args.mezzanine,
        )
    except Exception as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1

    rendered_json = measurement.to_json()
    if args.json or args.out is None:
        sys.stdout.write(rendered_json + "\n")

    out_path = args.out or args.video.with_suffix(".measured.json")
    out_path.write_text(rendered_json, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
