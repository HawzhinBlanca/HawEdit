"""Create a local alternate-language audio track using the translated subtitle timeline."""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from argparse import ArgumentParser
from contextlib import suppress
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

from hawedit.atomic_fs import exclusive_file_lock, replace_atomic, sha256_file
from hawedit.captions import find_ffmpeg
from hawedit.delivery import parse_srt_times
from hawedit.ingest import probe_duration_ms

file_digest = sha256_file


def verify_voice_consent(receipt: Path, reference: Path, movie: Path, language: str) -> None:
    data = json.loads(receipt.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("scope") != "podcast-dub":
        raise ValueError("Missing podcast dubbing consent")
    if not all(
        isinstance(data.get(k), str) and data[k].strip()
        for k in ("speaker", "confirmed_by", "expires_at", "evidence_file", "evidence_sha256")
    ):
        raise ValueError("Consent requires speaker, reviewer, evidence file and expiry")
    expires = datetime.fromisoformat(data["expires_at"])
    if expires.tzinfo is None or expires <= datetime.now(UTC):
        raise ValueError("Voice consent is expired or missing a time zone")
    if not isinstance(data.get("languages"), list) or language not in data["languages"]:
        raise ValueError("Voice consent does not cover this language")
    rel_evidence = Path(data["evidence_file"])
    grant_dir = receipt.parent.resolve()
    evidence = (grant_dir / rel_evidence).resolve()
    if rel_evidence.is_absolute() or not evidence.is_relative_to(grant_dir):
        raise ValueError("Consent evidence_file must stay inside the consent directory")
    checks = (
        (reference, "reference_sha256"),
        (movie, "reel_sha256"),
        (evidence, "evidence_sha256"),
    )
    for path, key in checks:
        expected = data.get(key)
        if not isinstance(expected, str) or not path.is_file():
            raise ValueError("Voice consent does not match the reference, reel or evidence")
        if not hmac.compare_digest(expected, file_digest(path)):
            raise ValueError("Voice consent does not match the reference, reel or evidence")


def _atempo_chain(factor: float) -> str:
    if factor > 10.0:
        raise ValueError(f"Dubbed cue exceeds slot duration by {factor:.1f}x")
    parts: list[str] = []
    remaining = max(1.0, factor)
    while remaining > 2.0:
        parts.append("atempo=2.0")
        remaining /= 2.0
    parts.append(f"atempo={remaining:.6f}")
    return ",".join(parts)


def _user_private_gpu_lock_path() -> Path:
    """Return a user-private GPU worker lock path (avoids shared /tmp CWE-377 squatting)."""
    if sys.platform == "win32":
        local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    else:
        xdg_runtime = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
        xdg_state = (os.environ.get("XDG_STATE_HOME") or "").strip()
        base = (
            Path(xdg_runtime)
            if xdg_runtime
            else (Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state"))
        )
    lock_dir = base / "hawedit" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        with suppress(OSError):
            os.chmod(lock_dir, 0o700)
    return lock_dir / "gpu-worker.lock"


def dub_reel(
    movie: Path,
    subtitles: Path,
    language: str,
    *,
    worker: Path,
    weights: Path,
    reference: Path | None = None,
    consent: Path | None = None,
) -> Path:
    if language not in ("en", "ar"):
        raise ValueError("Choose ar or en")
    if (reference is None) != (consent is None):
        raise ValueError("Cloning requires a reference recording and its consent receipt")
    binary = find_ffmpeg()
    if binary is None:
        raise ValueError("FFmpeg is required for dubbing")
    duration = probe_duration_ms(movie, binary)
    txt = "\n".join(subtitles.read_text(encoding="utf-8-sig").splitlines()).strip()
    times = parse_srt_times(txt)
    blocks = re.split(r"\n[ \t]*\n+", txt) if txt else []
    phrases = [" ".join(b.splitlines()[2:]).strip() for b in blocks]
    if (
        not times
        or len(phrases) != len(times)
        or not all(phrases)
        or any(end <= start for start, end in times)
        or times[-1][1] > duration
    ):
        raise ValueError("Dub subtitles must cover speech within the rendered video")
    if any(a[1] > b[0] for a, b in pairwise(times)):
        raise ValueError("Overlapping dub cues")
    output = movie.with_suffix(f".{language}.dub.mp4")
    with tempfile.TemporaryDirectory(dir=movie.parent) as working:
        stage = Path(working)
        ref_path = None
        if reference is not None and consent is not None:
            ref_path = stage / "reference.wav"
            shutil.copyfile(reference, ref_path)
            verify_voice_consent(consent, ref_path, movie, language)
        request = stage / "speech.json"
        request.write_text(
            json.dumps(
                {
                    "phrases": phrases,
                    "weights": str(weights.resolve()),
                    "language": language,
                    "reference": str(ref_path.resolve()) if ref_path else None,
                }
            ),
            encoding="utf-8",
        )
        dub_timeout = 300 + 180 * len(phrases)
        gpu_lock = _user_private_gpu_lock_path()
        with exclusive_file_lock(
            gpu_lock,
            label="local GPU worker lock (worker)",
            error_cls=ValueError,
            timeout_s=float(dub_timeout),
            create_parent=True,
        ):
            try:
                subprocess.run(
                    [
                        str(worker),
                        "-I",
                        str(Path(__file__).with_name("voice_worker.py")),
                        str(request),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=True,
                    timeout=dub_timeout,
                )
            except subprocess.CalledProcessError as exc:
                err = (exc.stderr or "").strip()[:400]
                raise ValueError(f"Voice worker failed (rc={exc.returncode}): {err}") from exc
        cmd = [str(binary), "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(movie)]
        filters = []
        labels = []
        for index, (start, end) in enumerate(times):
            wav = stage / f"cue-{index}.wav"
            with wave.open(str(wav), "rb") as cue:
                rate = cue.getframerate()
                frames = cue.getnframes()
                if rate <= 0 or frames <= 0:
                    raise ValueError(f"Voice worker returned empty audio for cue {index + 1}")
                length = frames / rate
            factor = max(1.0, length * 1000 / (end - start))
            cmd.extend(["-i", str(wav)])
            label = f"v{index}"
            filters.append(
                f"[{index + 1}:a]{_atempo_chain(factor)},atrim=duration={(end - start) / 1000:.3f},"
                f"adelay={start}:all=1[{label}]"
            )
            labels.append(f"[{label}]")
        filters.append("".join(labels) + f"amix=inputs={len(times)}:normalize=0,apad[dub]")
        staged = stage / "dub.mp4"
        filter_script = stage / "dub_filter.txt"
        filter_script.write_text(";".join(filters), encoding="utf-8")
        lang = "eng" if language == "en" else "ara"
        cmd.extend(
            [
                "-filter_complex_script",
                str(filter_script),
                "-map",
                "0:v:0",
                "-map",
                "[dub]",
                "-map",
                "0:a:0",
                "-c:v",
                "copy",
                "-c:a:0",
                "aac",
                "-b:a:0",
                "192k",
                "-c:a:1",
                "copy",
                "-metadata:s:a:0",
                "language=" + lang,
                "-metadata:s:a:1",
                "language=ckb",
                "-disposition:a:0",
                "default",
                "-disposition:a:1",
                "0",
                "-t",
                f"{duration / 1000:.3f}",
                "-movflags",
                "+faststart",
                str(staged),
            ]
        )
        try:
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=600,
            )
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or "").strip()[:400]
            raise ValueError(f"FFmpeg dubbing mux failed (rc={exc.returncode}): {err}") from exc
        replace_atomic(staged, output)
    return output


def dub_cli(argv: list[str]) -> int:
    parser = ArgumentParser(prog="hawedit.v8 dub")
    parser.add_argument("movie", type=Path)
    parser.add_argument("subtitles", type=Path)
    parser.add_argument("--language", required=True, choices=("ar", "en"))
    parser.add_argument("--weights", required=True, type=Path)
    parser.add_argument("--voice-python", required=True, type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--consent", type=Path)
    args = parser.parse_args(argv)
    print(
        dub_reel(
            args.movie,
            args.subtitles,
            args.language,
            worker=args.voice_python,
            weights=args.weights,
            reference=args.reference,
            consent=args.consent,
        )
    )
    return 0
