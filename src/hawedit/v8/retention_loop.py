"""HawEdit V22 Pillar 5: SHA-bound Blind-Ballot & Platform Retention Calibration Loop (D-401).

Provides an append-only JSONL outcome ledger uniting native-speaker blind ballots
(``hawedit-review.json`` from ``hawedit.v8.blind_review``) and platform analytics exports
(Instagram Reels / TikTok / YouTube Shorts CSV/JSON) bound to exact rendered clip SHA-256
digests, plus a strictly bounded (``±15%``) calibration profile fitter that refuses to update
ranking weights until at least 10 distinct clips have measured outcomes.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.atomic_fs import exclusive_file_lock, write_text_atomic
from hawedit.events import _heal_incomplete_jsonl_tail

__all__ = [
    "CALIBRATION_MAX_MULT",
    "CALIBRATION_MIN_MULT",
    "CALIBRATION_MIN_SAMPLES",
    "CALIBRATION_WEIGHT_KEYS",
    "RetentionCalibrationProfile",
    "RetentionLoopError",
    "RetentionOutcomeRecord",
    "append_outcome_records",
    "evaluate_retention_policy_dr",
    "extract_manifest_features",
    "fit_bounded_calibration_profile",
    "ingest_blind_ballots",
    "ingest_platform_metrics",
    "load_outcome_ledger",
]

CALIBRATION_MIN_SAMPLES: Final[int] = 10
CALIBRATION_MIN_MULT: Final[float] = 0.85
CALIBRATION_MAX_MULT: Final[float] = 1.15
CALIBRATION_WEIGHT_KEYS: Final[tuple[str, ...]] = (
    "hook_clarity",
    "acoustic_arc",
    "closure_clean",
    "laughter_payoff",
    "visual_motion",
)

_VERDICT_SCORE: Final[dict[str, float]] = {"post": 1.0, "revise": 0.45, "skip": 0.0}
_BALLOT_SCORE_KEYS: Final[tuple[str, ...]] = (
    "opening",
    "payoff",
    "meaning",
    "caption_accuracy",
    "framing",
    "caption_pace",
)
_PLATFORM_METRIC_KEYS: Final[tuple[str, ...]] = (
    "watch_pct_3s",
    "avg_pct_viewed",
    "shares_per_1k",
    "saves_per_1k",
    "rewatches_per_1k",
)


class RetentionLoopError(RuntimeError):
    """Strict fail-stop error for invalid ballots, metrics, ledger rows, or under-sampled fits."""


def _validate_sha256(value: str) -> str:
    cleaned = value.strip().lower()
    if len(cleaned) != 64 or any(ch not in "0123456789abcdef" for ch in cleaned):
        raise RetentionLoopError(f"Expected 64-hex SHA-256 clip digest, got {value!r}")
    return cleaned


def _parse_finite_float(raw: object, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        raise RetentionLoopError(f"Expected numeric value for {name}, got {raw!r}")
    try:
        fv = float(raw)
    except (TypeError, ValueError) as exc:
        raise RetentionLoopError(f"Malformed numeric value for {name}: {raw!r}") from exc
    if not math.isfinite(fv):
        raise RetentionLoopError(f"Non-finite numeric value for {name}: {raw!r}")
    return fv


def _parse_bounded_float(
    raw: object,
    name: str,
    *,
    lo: float = 0.0,
    hi: float = 1.0,
) -> float:
    fv = _parse_finite_float(raw, name)
    return max(lo, min(hi, fv))


def _parse_int(raw: object, name: str) -> int:
    if isinstance(raw, bool):
        raise RetentionLoopError(f"Expected integer for {name}, got {raw!r}")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise RetentionLoopError(f"Malformed integer for {name}: {raw!r}") from exc
    raise RetentionLoopError(f"Expected integer for {name}, got {raw!r}")


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class RetentionOutcomeRecord:
    """One SHA-bound blind-ballot or platform-retention outcome row."""

    clip_sha256: str
    clip_id: str
    source: Literal["blind_ballot", "platform_metrics"]
    recorded_at: str
    reviewer_or_platform: str
    verdict: str | None = None
    scores: dict[str, float] = field(default_factory=dict)
    features: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_sha256(self.clip_sha256)
        if self.source not in ("blind_ballot", "platform_metrics"):
            raise RetentionLoopError(f"Unsupported outcome source: {self.source!r}")
        for k, v in self.scores.items():
            _parse_finite_float(v, f"score {k!r}")
        for k, v in self.features.items():
            _parse_finite_float(v, f"feature {k!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_sha256": self.clip_sha256.lower(),
            "clip_id": self.clip_id,
            "source": self.source,
            "recorded_at": self.recorded_at,
            "reviewer_or_platform": self.reviewer_or_platform,
            "verdict": self.verdict,
            "scores": {str(k): round(float(v), 4) for k, v in self.scores.items()},
            "features": {str(k): round(float(v), 4) for k, v in self.features.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RetentionOutcomeRecord:
        if not isinstance(data, Mapping):
            raise RetentionLoopError("Outcome record must be a JSON object")
        src = str(data.get("source") or "")
        if src not in ("blind_ballot", "platform_metrics"):
            raise RetentionLoopError(f"Invalid outcome source: {src!r}")
        raw_scores = data.get("scores") or {}
        raw_features = data.get("features") or {}
        if not isinstance(raw_scores, Mapping) or not isinstance(raw_features, Mapping):
            raise RetentionLoopError("scores and features must be mappings")
        return cls(
            clip_sha256=_validate_sha256(str(data.get("clip_sha256") or "")),
            clip_id=str(data.get("clip_id") or ""),
            source=src,  # type: ignore[arg-type]
            recorded_at=str(data.get("recorded_at") or _now_iso()),
            reviewer_or_platform=str(data.get("reviewer_or_platform") or "unknown"),
            verdict=str(data["verdict"]) if data.get("verdict") is not None else None,
            scores={str(k): _parse_finite_float(v, f"score {k!r}") for k, v in raw_scores.items()},
            features={
                str(k): _parse_finite_float(v, f"feature {k!r}") for k, v in raw_features.items()
            },
        )


@dataclass(frozen=True, slots=True)
class RetentionCalibrationProfile:
    """Bounded ``±15%`` editorial weight multipliers fitted from >= 10 measured clips."""

    sample_count: int
    multipliers: dict[str, float]
    source_clip_shas: tuple[str, ...]
    generated_at: str
    schema_version: int = 1

    def __post_init__(self) -> None:
        if isinstance(self.schema_version, bool) or self.schema_version != 1:
            raise RetentionLoopError(
                f"Unsupported calibration schema_version: {self.schema_version}"
            )
        if (
            isinstance(self.sample_count, bool)
            or not isinstance(self.sample_count, int)
            or self.sample_count < CALIBRATION_MIN_SAMPLES
        ):
            raise RetentionLoopError(
                f"Calibration profile sample_count ({self.sample_count}) < "
                f"{CALIBRATION_MIN_SAMPLES} minimum"
            )
        normalized_shas: set[str] = set()
        for sha in self.source_clip_shas:
            if not isinstance(sha, str) or not sha.strip():
                raise RetentionLoopError(
                    "Calibration profile source_clip_shas entries must be non-empty strings, "
                    f"got {sha!r}"
                )
            normalized_shas.add(_validate_sha256(sha))
        if len(normalized_shas) < self.sample_count:
            raise RetentionLoopError(
                f"Calibration profile has only {len(normalized_shas)} distinct source_clip_shas "
                f"for sample_count={self.sample_count}"
            )
        for key in CALIBRATION_WEIGHT_KEYS:
            if key not in self.multipliers:
                raise RetentionLoopError(f"Calibration profile missing weight multiplier {key!r}")
            val = _parse_finite_float(self.multipliers[key], f"calibration multiplier {key!r}")
            if not (CALIBRATION_MIN_MULT <= val <= CALIBRATION_MAX_MULT):
                raise RetentionLoopError(
                    f"Calibration multiplier {key!r}={val} outside bounded "
                    f"[{CALIBRATION_MIN_MULT}, {CALIBRATION_MAX_MULT}]"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "sample_count": self.sample_count,
            "multipliers": {
                k: round(float(self.multipliers[k]), 4) for k in CALIBRATION_WEIGHT_KEYS
            },
            "source_clip_shas": list(self.source_clip_shas),
            "generated_at": self.generated_at,
        }

    def save(self, path: Path) -> Path:
        write_text_atomic(path, json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n")
        return path

    @classmethod
    def load(cls, path: Path) -> RetentionCalibrationProfile:
        if not path.is_file():
            raise RetentionLoopError(f"Calibration profile not found: {path}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RetentionLoopError(f"Malformed calibration profile {path}: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise RetentionLoopError(f"Calibration profile must be a JSON object: {path}")
        mults = raw.get("multipliers")
        if not isinstance(mults, Mapping):
            raise RetentionLoopError(f"Calibration profile missing multipliers mapping: {path}")
        shas = raw.get("source_clip_shas", [])
        if not isinstance(shas, list):
            raise RetentionLoopError(f"Calibration profile source_clip_shas must be a list: {path}")
        validated_shas: list[str] = []
        for s in shas:
            if not isinstance(s, str) or not s.strip():
                raise RetentionLoopError(
                    f"Calibration profile source_clip_shas entries must be non-empty strings: "
                    f"{path}"
                )
            validated_shas.append(_validate_sha256(s))
        return cls(
            schema_version=_parse_int(raw.get("schema_version", 1), "calibration schema_version"),
            sample_count=_parse_int(raw.get("sample_count", 0), "calibration sample_count"),
            multipliers={
                str(k): _parse_finite_float(v, f"calibration multiplier {k!r}")
                for k, v in mults.items()
            },
            source_clip_shas=tuple(validated_shas),
            generated_at=str(raw.get("generated_at") or ""),
        )


def append_outcome_records(ledger_path: Path, records: Sequence[RetentionOutcomeRecord]) -> int:
    """Append validated outcome records to an append-only JSONL ledger."""
    if not records:
        return 0
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ledger_path.with_name(f"{ledger_path.name}.lock")
    payload = "".join(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n" for rec in records)
    with exclusive_file_lock(
        lock_path,
        label="retention outcome ledger lock",
        error_cls=RetentionLoopError,
        create_parent=True,
    ):
        _heal_incomplete_jsonl_tail(ledger_path)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    return len(records)


def load_outcome_ledger(ledger_path: Path) -> tuple[RetentionOutcomeRecord, ...]:
    """Load and validate all rows from an outcome JSONL ledger."""
    if not ledger_path.is_file():
        raise RetentionLoopError(f"Outcome ledger not found: {ledger_path}")
    lock_path = ledger_path.with_name(f"{ledger_path.name}.lock")
    with exclusive_file_lock(
        lock_path,
        label="retention outcome ledger lock",
        error_cls=RetentionLoopError,
        create_parent=True,
        exclusive=False,
    ):
        raw_text = ledger_path.read_text(encoding="utf-8")
    records: list[RetentionOutcomeRecord] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise RetentionLoopError(
                f"Malformed JSON in ledger {ledger_path} line {line_no}: {exc}"
            ) from exc
        records.append(RetentionOutcomeRecord.from_dict(parsed))
    return tuple(records)


def extract_manifest_features(manifest_paths: Sequence[Path]) -> dict[str, dict[str, float]]:
    """Extract normalized ``[0, 1]`` editorial feature vectors keyed by rendered clip SHA-256."""
    feature_map: dict[str, dict[str, float]] = {}
    for mp in manifest_paths:
        if not mp.is_file():
            raise RetentionLoopError(f"Manifest file not found: {mp}")
        try:
            doc = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RetentionLoopError(f"Malformed manifest JSON {mp}: {exc}") from exc
        if not isinstance(doc, Mapping):
            raise RetentionLoopError(f"Manifest JSON must be a JSON object: {mp}")
        raw_clips = doc.get("clips")
        clips: list[Any] = raw_clips if isinstance(raw_clips, list) else [doc]
        for entry in clips:
            if not isinstance(entry, Mapping):
                continue
            sha = entry.get("clip_sha256") or entry.get("sha256") or entry.get("media_sha256")
            delivery_pack = entry.get("delivery_pack")
            pack = entry.get("pack")
            mp4_raw = (
                entry.get("mp4_path")
                or (delivery_pack.get("mp4_path") if isinstance(delivery_pack, Mapping) else None)
                or (pack.get("mp4_path") if isinstance(pack, Mapping) else None)
            )
            if not sha and isinstance(mp4_raw, str) and mp4_raw.strip():
                raw_path = Path(mp4_raw)
                cand = raw_path if raw_path.is_absolute() else (mp.parent / raw_path)
                if not cand.is_file() and not raw_path.is_absolute():
                    cand = raw_path
                if cand.is_file():
                    with cand.open("rb") as fh:
                        sha = hashlib.file_digest(fh, "sha256").hexdigest()
            if not isinstance(sha, str) or len(sha.strip()) != 64:
                continue
            clean_sha = _validate_sha256(sha)
            merged_raw: dict[str, Any] = {}
            research = entry.get("research_metrics")
            for rubric_key in ("retention_rubric", "calibration_features"):
                rubric = research.get(rubric_key) if isinstance(research, Mapping) else None
                if isinstance(rubric, Mapping):
                    for k, v in rubric.items():
                        merged_raw[str(k)] = v
                elif isinstance(rubric, Sequence) and not isinstance(rubric, str | bytes):
                    for pair in rubric:
                        if (
                            isinstance(pair, Sequence)
                            and not isinstance(pair, str | bytes)
                            and len(pair) == 2
                            and isinstance(pair[0], str)
                        ):
                            merged_raw[pair[0]] = pair[1]
            raw_feats_obj = entry.get("features")
            if isinstance(raw_feats_obj, Mapping):
                for k, v in raw_feats_obj.items():
                    merged_raw[str(k)] = v
            feats: dict[str, float] = {}
            for key in CALIBRATION_WEIGHT_KEYS:
                if key in merged_raw:
                    feats[key] = _parse_bounded_float(
                        merged_raw[key], f"manifest feature {key!r} in {mp}"
                    )
                else:
                    feats[key] = 0.5
            feature_map[clean_sha] = feats
    return feature_map


def ingest_blind_ballots(
    ballot_paths: Sequence[Path],
    *,
    ledger_path: Path,
    feature_map: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[RetentionOutcomeRecord, ...]:
    """Ingest schema-v2 ``hawedit-review.json`` blind ballots into the append-only ledger."""
    resolved_feats = feature_map or {}
    ingested: list[RetentionOutcomeRecord] = []
    for path in ballot_paths:
        if not path.is_file():
            raise RetentionLoopError(f"Blind ballot JSON not found: {path}")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RetentionLoopError(f"Malformed blind ballot JSON {path}: {exc}") from exc
        if not isinstance(doc, Mapping) or doc.get("schema") != 2:
            raise RetentionLoopError(
                f"Blind ballot {path} must be schema version 2 (hawedit.v8.blind_review)"
            )
        reviewer = str(doc.get("reviewer") or "").strip()
        if not reviewer:
            raise RetentionLoopError(f"Blind ballot {path} missing reviewer identifier")
        reviewed_at = str(doc.get("reviewed_at") or _now_iso())
        reviews = doc.get("reviews")
        if not isinstance(reviews, list) or not reviews:
            raise RetentionLoopError(f"Blind ballot {path} contains no reviews")
        for item in reviews:
            if not isinstance(item, Mapping):
                raise RetentionLoopError(f"Malformed review entry in {path}")
            sha = _validate_sha256(str(item.get("sha256") or ""))
            verdict = str(item.get("verdict") or "").strip().lower()
            if verdict not in _VERDICT_SCORE:
                raise RetentionLoopError(f"Unsupported verdict {verdict!r} in {path}")
            raw_scores = item.get("scores")
            if not isinstance(raw_scores, Mapping) or not raw_scores:
                raise RetentionLoopError(f"Review for {sha[:12]} in {path} missing scores")
            scores: dict[str, float] = {}
            for k, v in raw_scores.items():
                if str(k) in _BALLOT_SCORE_KEYS:
                    fv = _parse_finite_float(v, f"ballot score {k!r} in {path}")
                    if not (1.0 <= fv <= 5.0):
                        raise RetentionLoopError(
                            f"Ballot score {k!r}={fv} out of [1, 5] range in {path}"
                        )
                    scores[str(k)] = fv
            if not scores:
                raise RetentionLoopError(f"Review for {sha[:12]} in {path} has zero known scores")
            feats = {
                k: _parse_bounded_float(v, f"feature {k!r}")
                for k, v in resolved_feats.get(sha, {}).items()
            }
            ingested.append(
                RetentionOutcomeRecord(
                    clip_sha256=sha,
                    clip_id=str(item.get("clip_id") or sha[:12]),
                    source="blind_ballot",
                    recorded_at=reviewed_at,
                    reviewer_or_platform=reviewer,
                    verdict=verdict,
                    scores=scores,
                    features=feats,
                )
            )
    append_outcome_records(ledger_path, ingested)
    return tuple(ingested)


def ingest_platform_metrics(
    metrics_paths: Sequence[Path],
    *,
    ledger_path: Path,
    feature_map: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[RetentionOutcomeRecord, ...]:
    """Ingest platform retention exports (CSV or JSON) keyed by ``clip_sha256``."""
    resolved_feats = feature_map or {}
    ingested: list[RetentionOutcomeRecord] = []
    for path in metrics_paths:
        if not path.is_file():
            raise RetentionLoopError(f"Platform metrics file not found: {path}")
        rows: list[Mapping[str, Any]]
        if path.suffix.lower() == ".csv":
            try:
                with path.open("r", encoding="utf-8", newline="") as fh:
                    rows = list(csv.DictReader(fh))
            except (OSError, csv.Error) as exc:
                raise RetentionLoopError(f"Failed reading CSV metrics {path}: {exc}") from exc
        else:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RetentionLoopError(f"Malformed JSON metrics {path}: {exc}") from exc
            entries = raw.get("clips") if isinstance(raw, Mapping) else raw
            if not isinstance(entries, list):
                raise RetentionLoopError(f"Platform metrics JSON {path} must be a list or object")
            rows = [r for r in entries if isinstance(r, Mapping)]
        if not rows:
            raise RetentionLoopError(f"Platform metrics file {path} contains zero rows")

        for row in rows:
            sha = _validate_sha256(str(row.get("clip_sha256") or row.get("sha256") or ""))
            scores: dict[str, float] = {}
            for key in _PLATFORM_METRIC_KEYS:
                val = row.get(key)
                if val is not None and str(val).strip() != "":
                    scores[key] = _parse_finite_float(val, f"platform metric {key!r} in {path}")
            if not scores:
                raise RetentionLoopError(
                    f"Platform metrics row for {sha[:12]} in {path} has zero recognized metrics"
                )
            feats: dict[str, float] = {
                k: _parse_bounded_float(v, f"feature {k!r}")
                for k, v in resolved_feats.get(sha, {}).items()
            }
            for key in CALIBRATION_WEIGHT_KEYS:
                fval = row.get(key)
                if fval is not None and str(fval).strip() != "":
                    feats[key] = _parse_bounded_float(fval, f"platform feature {key!r} in {path}")
            ingested.append(
                RetentionOutcomeRecord(
                    clip_sha256=sha,
                    clip_id=str(row.get("clip_id") or sha[:12]),
                    source="platform_metrics",
                    recorded_at=str(row.get("recorded_at") or _now_iso()),
                    reviewer_or_platform=str(row.get("platform") or "platform"),
                    verdict=None,
                    scores=scores,
                    features=feats,
                )
            )
    append_outcome_records(ledger_path, ingested)
    return tuple(ingested)


def _record_outcome_quality(rec: RetentionOutcomeRecord) -> float:
    """Map one outcome record onto a unified ``[0.0, 1.0]`` editorial retention score."""
    if rec.source == "blind_ballot":
        vals = [rec.scores[k] for k in _BALLOT_SCORE_KEYS if k in rec.scores]
        mean_norm = ((sum(vals) / len(vals)) - 1.0) / 4.0 if vals else 0.5
        v_bonus = _VERDICT_SCORE.get(rec.verdict or "", 0.5)
        return max(0.0, min(1.0, 0.75 * mean_norm + 0.25 * v_bonus))

    parts: list[float] = []
    if "watch_pct_3s" in rec.scores:
        parts.append(max(0.0, min(1.0, rec.scores["watch_pct_3s"] / 100.0)))
    if "avg_pct_viewed" in rec.scores:
        parts.append(max(0.0, min(1.0, rec.scores["avg_pct_viewed"] / 100.0)))
    if "shares_per_1k" in rec.scores:
        parts.append(max(0.0, min(1.0, rec.scores["shares_per_1k"] / 40.0)))
    if "saves_per_1k" in rec.scores:
        parts.append(max(0.0, min(1.0, rec.scores["saves_per_1k"] / 40.0)))
    if "rewatches_per_1k" in rec.scores:
        parts.append(max(0.0, min(1.0, rec.scores["rewatches_per_1k"] / 80.0)))
    return sum(parts) / len(parts) if parts else 0.5


def _pearson_r(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    denom = math.sqrt(vx * vy)
    if denom <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, cov / denom))


def fit_bounded_calibration_profile(
    ledger_path: Path,
    *,
    min_samples: int = CALIBRATION_MIN_SAMPLES,
) -> RetentionCalibrationProfile:
    """Fit bounded ``[0.85, 1.15]`` ranking multipliers from >= 10 distinct SHA-bound clips."""
    if min_samples < CALIBRATION_MIN_SAMPLES:
        raise RetentionLoopError(
            f"min_samples ({min_samples}) cannot be below floor {CALIBRATION_MIN_SAMPLES}"
        )
    records = load_outcome_ledger(ledger_path)
    by_sha: dict[str, list[RetentionOutcomeRecord]] = {}
    for rec in records:
        by_sha.setdefault(rec.clip_sha256, []).append(rec)

    distinct_shas = sorted(by_sha)
    if len(distinct_shas) < min_samples:
        raise RetentionLoopError(
            f"Insufficient measured clips to calibrate ranking weights: "
            f"{len(distinct_shas)} distinct clips < {min_samples} required"
        )

    clip_outcomes: list[float] = []
    clip_features: list[dict[str, float]] = []
    for sha in distinct_shas:
        group = by_sha[sha]
        y_vals = [_record_outcome_quality(r) for r in group]
        clip_outcomes.append(sum(y_vals) / len(y_vals))
        merged_feats: dict[str, float] = {}
        for key in CALIBRATION_WEIGHT_KEYS:
            fvals = [r.features[key] for r in group if key in r.features]
            merged_feats[key] = (sum(fvals) / len(fvals)) if fvals else 0.5
        clip_features.append(merged_feats)

    multipliers: dict[str, float] = {}
    for key in CALIBRATION_WEIGHT_KEYS:
        xs = [cf[key] for cf in clip_features]
        r = _pearson_r(xs, clip_outcomes)
        mult = max(CALIBRATION_MIN_MULT, min(CALIBRATION_MAX_MULT, 1.0 + 0.15 * r))
        multipliers[key] = round(mult, 4)

    return RetentionCalibrationProfile(
        sample_count=len(distinct_shas),
        multipliers=multipliers,
        source_clip_shas=tuple(distinct_shas),
        generated_at=_now_iso(),
    )


def evaluate_retention_policy_dr(
    logs: Sequence[Any],
    target_policy_probs: Any,
    outcome_model: Any,
    *,
    train_show_ids: Sequence[str] | None = None,
    holdout_show_ids: Sequence[str] | None = None,
    min_propensity: float = 0.05,
    min_ess: float = 20.0,
    bootstrap_rounds: int = 500,
    seed: int = 0,
    cluster_by: Literal["show", "episode"] = "show",
    ablate_learned_term: bool = False,
    baseline_policy_probs: Any | None = None,
) -> Any:
    """Evaluate a retention ranking policy off-policy via ``hawedit.causal_taste`` DR estimator."""
    from hawedit.causal_taste import (
        evaluate_policy_doubly_robust,
        validate_disjoint_show_split,
    )

    if train_show_ids is not None or holdout_show_ids is not None:
        validate_disjoint_show_split(train_show_ids or (), holdout_show_ids or ())
    return evaluate_policy_doubly_robust(
        logs,
        target_policy_probs,
        outcome_model,
        min_propensity=min_propensity,
        min_ess=min_ess,
        bootstrap_rounds=bootstrap_rounds,
        seed=seed,
        cluster_by=cluster_by,
        ablate_learned_term=ablate_learned_term,
        baseline_policy_probs=baseline_policy_probs,
    )
