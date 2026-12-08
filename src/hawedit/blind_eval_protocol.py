"""Section 7 Executable Falsifiable Blind-Evaluation Protocol & Phase 1 Profiler Harness.

Provides:
- ``CorpusEpisode`` and ``validate_corpus_split``: enforces whole-show and host isolation
  across dev/sealed splits (default 30/120 with 24 per language across 5 strata:
  ``ckb``, ``kmr``, ``ar``, ``fa``, ``en``), code-switching presence, and committed
  manifest SHA-256 verification.
- ``generate_blind_assignments``: balanced A/B left-right randomization per rater, strict
  prohibition of submitters reviewing their own edits, and identical-output control pairs.
- ``score_blind_evaluation`` and ``holm_bonferroni``: ``score_0_10 = 10*(wins+0.5*ties)/total``
  with failed exports and hard kill criteria in the primary denominator, show/episode-cluster
  bootstrap 95% CI distinguishing parity-beating (``ci_low > 0.50``) vs strict superiority
  (``ci_low > 0.65``), per-language intervals, Holm-Bonferroni correction across secondary
  competitors, and rater agreement + unblinding guess rate auditing.
- ``Phase1ProfilerHarness``: fixed-input SHA-256 digest verification, p50/p95 wall & CPU
  latency tracking, failure counts, and paired bootstrap lower confidence bound on held-out
  speedup requiring strictly positive LCB and bit-exact output parity.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

import numpy as np

__all__ = [
    "CORPUS_LANGUAGES",
    "KILL_CRITERIA",
    "BlindAssignment",
    "BlindAssignmentPlan",
    "BlindEvalError",
    "BlindEvalReport",
    "BlindOutcome",
    "CompetitorEvalResult",
    "CorpusEpisode",
    "CorpusLanguage",
    "CorpusSplitReport",
    "HolmBonferroniResult",
    "KillCriterion",
    "LanguageEvalInterval",
    "Phase1ProfilerHarness",
    "ProfileSummary",
    "ProfileTrialRecord",
    "RaterIntegrityReport",
    "SpeedupComparisonReport",
    "check_rater_integrity",
    "generate_blind_assignments",
    "holm_bonferroni",
    "score_blind_evaluation",
    "validate_corpus_split",
]

CorpusLanguage = Literal["ckb", "kmr", "ar", "fa", "en"]
SplitName = Literal["dev", "sealed"]
SystemSide = Literal["candidate", "baseline"]
Verdict = Literal["candidate", "baseline", "tie"]
SideChoice = Literal["left", "right", "tie"]
KillCriterion = Literal[
    "invented_words",
    "meaning_reversal",
    "wrong_reaction_attribution",
    "confidential_egress",
    "unlicensed_asset",
    "severe_av_defect",
]

CORPUS_LANGUAGES: Final[tuple[CorpusLanguage, ...]] = ("ckb", "kmr", "ar", "fa", "en")
KILL_CRITERIA: Final[frozenset[str]] = frozenset(
    {
        "invented_words",
        "meaning_reversal",
        "wrong_reaction_attribution",
        "confidential_egress",
        "unlicensed_asset",
        "severe_av_defect",
    }
)
_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


class BlindEvalError(RuntimeError):
    """Strict fail-stop error for corpus split, blinding, scoring, or profiler violations."""


def _require_non_empty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BlindEvalError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BlindEvalError(f"{name} must be a positive integer, got {value!r}")
    return value


def _require_non_neg_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BlindEvalError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _require_finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise BlindEvalError(f"{name} must be a finite number, got {value!r}")
    fv = float(value)
    if not math.isfinite(fv):
        raise BlindEvalError(f"{name} must be finite, got {value!r}")
    return fv


def _require_sha256(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise BlindEvalError(f"{name} must be a 64-hex SHA-256 string, got {value!r}")
    cleaned = value.strip().lower()
    if not _HEX_RE.match(cleaned):
        raise BlindEvalError(f"{name} must be a 64-hex SHA-256 string, got {value!r}")
    return cleaned


@dataclass(frozen=True, slots=True)
class CorpusEpisode:
    """One episode in the Section 7 stratified dev/sealed evaluation corpus."""

    episode_id: str
    show_id: str
    host_id: str
    language: CorpusLanguage
    has_code_switching: bool
    split: SplitName

    def __post_init__(self) -> None:
        episode_id = _require_non_empty_str(self.episode_id, "episode_id")
        show_id = _require_non_empty_str(self.show_id, "show_id")
        host_id = _require_non_empty_str(self.host_id, "host_id")
        if self.language not in CORPUS_LANGUAGES:
            raise BlindEvalError(
                f"language must be one of {CORPUS_LANGUAGES}, got {self.language!r}"
            )
        if not isinstance(self.has_code_switching, bool):
            raise BlindEvalError(
                f"has_code_switching must be bool, got {self.has_code_switching!r}"
            )
        if self.split not in ("dev", "sealed"):
            raise BlindEvalError(f"split must be 'dev' or 'sealed', got {self.split!r}")
        object.__setattr__(self, "episode_id", episode_id)
        object.__setattr__(self, "show_id", show_id)
        object.__setattr__(self, "host_id", host_id)


@dataclass(frozen=True, slots=True)
class CorpusSplitReport:
    """Verified isolation, stratification, and committed manifest digest of the corpus split."""

    dev_count: int
    sealed_count: int
    dev_counts_by_language: dict[CorpusLanguage, int]
    sealed_counts_by_language: dict[CorpusLanguage, int]
    code_switching_dev_count: int
    code_switching_sealed_count: int
    dev_show_count: int
    sealed_show_count: int
    dev_host_count: int
    sealed_host_count: int
    manifest_sha256: str


def _corpus_manifest_sha256(episodes: Sequence[CorpusEpisode]) -> str:
    canonical = [
        {
            "episode_id": ep.episode_id,
            "show_id": ep.show_id,
            "host_id": ep.host_id,
            "language": ep.language,
            "has_code_switching": ep.has_code_switching,
            "split": ep.split,
        }
        for ep in sorted(episodes, key=lambda e: e.episode_id)
    ]
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_corpus_split(
    episodes: Sequence[CorpusEpisode],
    *,
    expected_dev: int = 30,
    expected_sealed: int = 120,
    per_language_sealed: int = 24,
    expected_manifest_sha256: str | None = None,
) -> CorpusSplitReport:
    """Validate dev/sealed corpus isolation, 5-language stratification, and manifest digest."""
    exp_dev = _require_non_neg_int(expected_dev, "expected_dev")
    exp_sealed = _require_positive_int(expected_sealed, "expected_sealed")
    exp_per_lang = _require_positive_int(per_language_sealed, "per_language_sealed")
    if exp_per_lang * len(CORPUS_LANGUAGES) != exp_sealed:
        raise BlindEvalError(
            f"per_language_sealed ({exp_per_lang}) * {len(CORPUS_LANGUAGES)} languages "
            f"!= expected_sealed ({exp_sealed})"
        )
    if not episodes:
        raise BlindEvalError("Corpus episodes list is empty")

    seen_ids: set[str] = set()
    dev_eps: list[CorpusEpisode] = []
    sealed_eps: list[CorpusEpisode] = []
    for ep in episodes:
        if ep.episode_id in seen_ids:
            raise BlindEvalError(f"Duplicate episode_id in corpus: {ep.episode_id!r}")
        seen_ids.add(ep.episode_id)
        if ep.split == "dev":
            dev_eps.append(ep)
        else:
            sealed_eps.append(ep)

    if len(dev_eps) != exp_dev:
        raise BlindEvalError(f"Dev split count {len(dev_eps)} != expected {exp_dev}")
    if len(sealed_eps) != exp_sealed:
        raise BlindEvalError(f"Sealed split count {len(sealed_eps)} != expected {exp_sealed}")

    dev_shows = {ep.show_id for ep in dev_eps}
    sealed_shows = {ep.show_id for ep in sealed_eps}
    show_leak = sorted(dev_shows & sealed_shows)
    if show_leak:
        raise BlindEvalError(
            f"Whole-show isolation violated across dev/sealed splits: shows={show_leak}"
        )

    dev_hosts = {ep.host_id for ep in dev_eps}
    sealed_hosts = {ep.host_id for ep in sealed_eps}
    host_leak = sorted(dev_hosts & sealed_hosts)
    if host_leak:
        raise BlindEvalError(f"Host isolation violated across dev/sealed splits: hosts={host_leak}")

    dev_lang_counts: dict[CorpusLanguage, int] = {lang: 0 for lang in CORPUS_LANGUAGES}
    sealed_lang_counts: dict[CorpusLanguage, int] = {lang: 0 for lang in CORPUS_LANGUAGES}
    for ep in dev_eps:
        dev_lang_counts[ep.language] += 1
    for ep in sealed_eps:
        sealed_lang_counts[ep.language] += 1

    for lang in CORPUS_LANGUAGES:
        if sealed_lang_counts[lang] != exp_per_lang:
            raise BlindEvalError(
                f"Sealed stratum for language {lang!r} has {sealed_lang_counts[lang]} episodes, "
                f"expected {exp_per_lang}"
            )
        if exp_dev >= len(CORPUS_LANGUAGES) and dev_lang_counts[lang] == 0:
            raise BlindEvalError(f"Dev split is missing language stratum {lang!r}")

    cs_dev = sum(1 for ep in dev_eps if ep.has_code_switching)
    cs_sealed = sum(1 for ep in sealed_eps if ep.has_code_switching)
    if cs_sealed == 0:
        raise BlindEvalError("Sealed split must include at least one code-switching episode")
    if exp_dev > 0 and cs_dev == 0:
        raise BlindEvalError("Dev split must include at least one code-switching episode")

    digest = _corpus_manifest_sha256(episodes)
    if expected_manifest_sha256 is not None:
        expected_clean = _require_sha256(expected_manifest_sha256, "expected_manifest_sha256")
        if digest != expected_clean:
            raise BlindEvalError(
                f"Corpus manifest SHA-256 mismatch: computed={digest}, expected={expected_clean}"
            )

    return CorpusSplitReport(
        dev_count=len(dev_eps),
        sealed_count=len(sealed_eps),
        dev_counts_by_language=dev_lang_counts,
        sealed_counts_by_language=sealed_lang_counts,
        code_switching_dev_count=cs_dev,
        code_switching_sealed_count=cs_sealed,
        dev_show_count=len(dev_shows),
        sealed_show_count=len(sealed_shows),
        dev_host_count=len(dev_hosts),
        sealed_host_count=len(sealed_hosts),
        manifest_sha256=digest,
    )


@dataclass(frozen=True, slots=True)
class BlindAssignment:
    """One randomized blind A/B (or identical-output control) rating assignment."""

    assignment_id: str
    episode_id: str
    rater_id: str
    left_system: SystemSide
    right_system: SystemSide
    is_identical_control: bool = False

    def __post_init__(self) -> None:
        assignment_id = _require_non_empty_str(self.assignment_id, "assignment_id")
        episode_id = _require_non_empty_str(self.episode_id, "episode_id")
        rater_id = _require_non_empty_str(self.rater_id, "rater_id")
        if self.left_system not in ("candidate", "baseline") or self.right_system not in (
            "candidate",
            "baseline",
        ):
            raise BlindEvalError("left_system and right_system must be 'candidate' or 'baseline'")
        if not isinstance(self.is_identical_control, bool):
            raise BlindEvalError("is_identical_control must be bool")
        if self.is_identical_control != (self.left_system == self.right_system):
            raise BlindEvalError(
                f"Inconsistent control flag: is_identical_control={self.is_identical_control}, "
                f"left_system={self.left_system!r}, right_system={self.right_system!r}"
            )
        object.__setattr__(self, "assignment_id", assignment_id)
        object.__setattr__(self, "episode_id", episode_id)
        object.__setattr__(self, "rater_id", rater_id)


@dataclass(frozen=True, slots=True)
class BlindAssignmentPlan:
    """Complete balanced A/B assignment plan including identical-output control pairs."""

    assignments: tuple[BlindAssignment, ...]
    left_candidate_count_by_rater: dict[str, int]
    right_candidate_count_by_rater: dict[str, int]
    control_count: int
    total_non_control_count: int
    seed: int


def generate_blind_assignments(
    episode_ids: Sequence[str],
    rater_ids: Sequence[str],
    *,
    submitter_by_episode: Mapping[str, str] | None = None,
    raters_per_episode: int = 5,
    identical_control_rate: float = 0.10,
    seed: int = 0,
) -> BlindAssignmentPlan:
    """Generate per-rater left/right-balanced blind assignments with identical control pairs.

    Strictly forbids any submitter from reviewing their own episode and fails closed if
    fewer than ``raters_per_episode`` eligible non-submitter raters exist.
    """
    if not episode_ids:
        raise BlindEvalError("episode_ids must be non-empty")
    if not rater_ids:
        raise BlindEvalError("rater_ids must be non-empty")
    ep_list = [_require_non_empty_str(e, "episode_id") for e in episode_ids]
    rater_list = [_require_non_empty_str(r, "rater_id") for r in rater_ids]
    if len(set(ep_list)) != len(ep_list):
        raise BlindEvalError("episode_ids must not contain duplicates")
    if len(set(rater_list)) != len(rater_list):
        raise BlindEvalError("rater_ids must not contain duplicates")
    rpe = _require_positive_int(raters_per_episode, "raters_per_episode")
    ctrl_rate = _require_finite_float(identical_control_rate, "identical_control_rate")
    if ctrl_rate < 0.0 or ctrl_rate > 1.0:
        raise BlindEvalError(
            f"identical_control_rate must be in [0.0, 1.0], got {identical_control_rate!r}"
        )
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise BlindEvalError(f"seed must be an integer, got {seed!r}")

    submitters: dict[str, str] = {}
    if submitter_by_episode is not None:
        for raw_ep, raw_sub in submitter_by_episode.items():
            clean_ep = _require_non_empty_str(raw_ep, "submitter_by_episode key")
            clean_sub = _require_non_empty_str(raw_sub, "submitter_by_episode value")
            if clean_ep in submitters and submitters[clean_ep] != clean_sub:
                raise BlindEvalError(f"Conflicting submitter entries for episode {clean_ep!r}")
            submitters[clean_ep] = clean_sub
    rng = np.random.default_rng(seed)

    load_by_rater: dict[str, int] = {r: 0 for r in rater_list}
    pairs_by_rater: dict[str, list[str]] = {r: [] for r in rater_list}
    normal_pairs: list[tuple[str, str]] = []

    for ep in ep_list:
        submitter = submitters.get(ep)
        eligible = [r for r in rater_list if r != submitter]
        if len(eligible) < rpe:
            raise BlindEvalError(
                f"Episode {ep!r} has only {len(eligible)} non-submitter raters available, "
                f"need {rpe} (submitter={submitter!r})"
            )
        tie_breakers = {r: float(rng.random()) for r in eligible}
        chosen = sorted(eligible, key=lambda r: (load_by_rater[r], tie_breakers[r]))[:rpe]
        for r in chosen:
            load_by_rater[r] += 1
            pairs_by_rater[r].append(ep)
            normal_pairs.append((ep, r))

    # Balance left/right placement per rater (within +-1) and globally (within +-1).
    left_counts: dict[str, int] = {r: 0 for r in rater_list}
    right_counts: dict[str, int] = {r: 0 for r in rater_list}
    global_left_minus_right = 0
    assignments: list[BlindAssignment] = []
    seq = 0

    for r in rater_list:
        eps_for_r = list(pairs_by_rater[r])
        k = len(eps_for_r)
        if k == 0:
            continue
        if k % 2 == 0:
            n_left = k // 2
        elif global_left_minus_right <= 0:
            n_left = k // 2 + 1
            global_left_minus_right += 1
        else:
            n_left = k // 2
            global_left_minus_right -= 1
        left_choices: list[SystemSide] = ["candidate" for _ in range(n_left)]
        right_choices: list[SystemSide] = ["baseline" for _ in range(k - n_left)]
        orientations: list[SystemSide] = [*left_choices, *right_choices]
        perm = rng.permutation(k)
        for ep_idx, ori_idx in enumerate(perm):
            ep = eps_for_r[ep_idx]
            left_sys = orientations[int(ori_idx)]
            right_sys: SystemSide = "baseline" if left_sys == "candidate" else "candidate"
            if left_sys == "candidate":
                left_counts[r] += 1
            else:
                right_counts[r] += 1
            seq += 1
            assignments.append(
                BlindAssignment(
                    assignment_id=f"ab-{seq:05d}",
                    episode_id=ep,
                    rater_id=r,
                    left_system=left_sys,
                    right_system=right_sys,
                    is_identical_control=False,
                )
            )

    n_controls = 0 if ctrl_rate == 0.0 else max(1, round(len(normal_pairs) * ctrl_rate))
    n_controls = min(n_controls, len(normal_pairs))
    if n_controls > 0:
        ctrl_indices = rng.choice(len(normal_pairs), size=n_controls, replace=False)
        for idx_pos, pair_idx in enumerate(ctrl_indices):
            ep, r = normal_pairs[int(pair_idx)]
            ctrl_sys: SystemSide = "candidate" if idx_pos % 2 == 0 else "baseline"
            seq += 1
            assignments.append(
                BlindAssignment(
                    assignment_id=f"ctrl-{seq:05d}",
                    episode_id=ep,
                    rater_id=r,
                    left_system=ctrl_sys,
                    right_system=ctrl_sys,
                    is_identical_control=True,
                )
            )

    return BlindAssignmentPlan(
        assignments=tuple(assignments),
        left_candidate_count_by_rater=left_counts,
        right_candidate_count_by_rater=right_counts,
        control_count=n_controls,
        total_non_control_count=len(normal_pairs),
        seed=seed,
    )


@dataclass(frozen=True, slots=True)
class BlindOutcome:
    """One recorded blind A/B judgment (or identical-output control / failed export)."""

    episode_id: str
    show_id: str
    language: CorpusLanguage
    rater_id: str
    winner: Verdict = "tie"
    competitor_id: str = "primary"
    left_system: SystemSide = "candidate"
    right_system: SystemSide = "baseline"
    is_identical_control: bool = False
    control_preferred_side: SideChoice | None = None
    failed_export: bool = False
    kill_violations: Sequence[KillCriterion] = ()
    guessed_candidate_side: Literal["left", "right"] | None = None
    submitter_id: str | None = None

    def __post_init__(self) -> None:
        episode_id = _require_non_empty_str(self.episode_id, "episode_id")
        show_id = _require_non_empty_str(self.show_id, "show_id")
        if self.language not in CORPUS_LANGUAGES:
            raise BlindEvalError(
                f"language must be one of {CORPUS_LANGUAGES}, got {self.language!r}"
            )
        rater_id = _require_non_empty_str(self.rater_id, "rater_id")
        competitor_id = _require_non_empty_str(self.competitor_id, "competitor_id")
        if self.winner not in ("candidate", "baseline", "tie"):
            raise BlindEvalError(f"winner must be candidate/baseline/tie, got {self.winner!r}")
        if self.left_system not in ("candidate", "baseline") or self.right_system not in (
            "candidate",
            "baseline",
        ):
            raise BlindEvalError("left_system and right_system must be 'candidate' or 'baseline'")
        if not isinstance(self.is_identical_control, bool):
            raise BlindEvalError("is_identical_control must be bool")
        if self.is_identical_control != (self.left_system == self.right_system):
            raise BlindEvalError(
                f"Inconsistent control flag: is_identical_control={self.is_identical_control}, "
                f"left_system={self.left_system!r}, right_system={self.right_system!r}"
            )
        if not isinstance(self.failed_export, bool):
            raise BlindEvalError("failed_export must be bool")
        if self.control_preferred_side is not None and self.control_preferred_side not in (
            "left",
            "right",
            "tie",
        ):
            raise BlindEvalError(
                "control_preferred_side must be left/right/tie, "
                f"got {self.control_preferred_side!r}"
            )
        if self.guessed_candidate_side is not None and self.guessed_candidate_side not in (
            "left",
            "right",
        ):
            raise BlindEvalError(
                f"guessed_candidate_side must be 'left' or 'right', "
                f"got {self.guessed_candidate_side!r}"
            )
        clean_submitter: str | None = None
        if self.submitter_id is not None:
            clean_submitter = _require_non_empty_str(self.submitter_id, "submitter_id")
            if clean_submitter == rater_id:
                raise BlindEvalError(
                    f"Self-review violation: submitter {clean_submitter!r} cannot rate "
                    f"episode {episode_id!r}"
                )
        if isinstance(self.kill_violations, str | bytes):
            raise BlindEvalError("kill_violations must be a sequence of kill criterion names")
        frozen_kills = tuple(self.kill_violations)
        for kv in frozen_kills:
            if kv not in KILL_CRITERIA:
                raise BlindEvalError(
                    f"Unknown kill criterion {kv!r}; valid criteria: {sorted(KILL_CRITERIA)}"
                )
        object.__setattr__(self, "episode_id", episode_id)
        object.__setattr__(self, "show_id", show_id)
        object.__setattr__(self, "rater_id", rater_id)
        object.__setattr__(self, "competitor_id", competitor_id)
        object.__setattr__(self, "submitter_id", clean_submitter)
        object.__setattr__(self, "kill_violations", frozen_kills)


@dataclass(frozen=True, slots=True)
class RaterIntegrityReport:
    """Inter-rater agreement, identical-control bias, and unblinding guess-rate audit."""

    pairwise_agreement_rate: float | None
    fleiss_kappa: float | None
    unblinding_guess_count: int
    unblinding_correct_count: int
    unblinding_guess_rate: float | None
    unblinding_p_value: float | None
    blinding_compromised: bool
    control_count: int
    control_non_tie_rate: float | None
    control_bias_detected: bool


def _binomial_upper_tail_half(k: int, n: int) -> float:
    """Exact P(Binomial(n, 0.5) >= k) computed in log-space (overflow-safe for any n)."""
    if n <= 0 or k <= 0:
        return 1.0
    if k > n:
        return 0.0
    log_n_fact = math.lgamma(n + 1)
    n_log_2 = n * math.log(2.0)
    total = 0.0
    for i in range(k, n + 1):
        log_p = log_n_fact - math.lgamma(i + 1) - math.lgamma(n - i + 1) - n_log_2
        if log_p > -745.0:
            total += math.exp(log_p)
    return min(1.0, total)


def check_rater_integrity(
    outcomes: Sequence[BlindOutcome],
    *,
    max_unblinding_guess_rate: float = 0.60,
    max_control_non_tie_rate: float = 0.30,
) -> RaterIntegrityReport:
    """Audit inter-rater agreement (pairwise + Fleiss' kappa), controls, and unblinding."""
    max_guess = _require_finite_float(max_unblinding_guess_rate, "max_unblinding_guess_rate")
    max_ctrl = _require_finite_float(max_control_non_tie_rate, "max_control_non_tie_rate")

    # Inter-rater agreement across non-control items grouped by (competitor_id, episode_id).
    by_item: dict[tuple[str, str], list[Verdict]] = {}
    guess_total = 0
    guess_correct = 0
    ctrl_total = 0
    ctrl_non_ties = 0

    for o in outcomes:
        if o.is_identical_control:
            ctrl_total += 1
            if o.control_preferred_side is not None:
                if o.control_preferred_side != "tie":
                    ctrl_non_ties += 1
            elif o.winner != "tie":
                ctrl_non_ties += 1
            continue

        eff_verdict: Verdict = (
            "baseline" if (o.failed_export or len(o.kill_violations) > 0) else o.winner
        )
        by_item.setdefault((o.competitor_id, o.episode_id), []).append(eff_verdict)

        if o.guessed_candidate_side is not None and o.left_system != o.right_system:
            guess_total += 1
            actual_side = "left" if o.left_system == "candidate" else "right"
            if o.guessed_candidate_side == actual_side:
                guess_correct += 1

    categories: tuple[Verdict, ...] = ("candidate", "baseline", "tie")
    multi_items = [verdicts for verdicts in by_item.values() if len(verdicts) >= 2]
    pairwise_agreement: float | None = None
    fleiss_kappa: float | None = None

    if multi_items:
        agree_pairs = 0
        total_pairs = 0
        p_i_list: list[float] = []
        cat_counts: dict[Verdict, int] = {c: 0 for c in categories}
        total_ratings = 0
        for verdicts in multi_items:
            m = len(verdicts)
            total_ratings += m
            counts = {c: 0 for c in categories}
            for v in verdicts:
                counts[v] += 1
                cat_counts[v] += 1
            item_pairs = m * (m - 1) // 2
            item_agree = sum(cnt * (cnt - 1) // 2 for cnt in counts.values())
            agree_pairs += item_agree
            total_pairs += item_pairs
            p_i_list.append(item_agree / item_pairs)

        pairwise_agreement = agree_pairs / total_pairs if total_pairs > 0 else None
        p_bar = sum(p_i_list) / len(p_i_list)
        p_e = sum((cat_counts[c] / total_ratings) ** 2 for c in categories)
        if abs(1.0 - p_e) <= 1e-12:
            fleiss_kappa = 1.0 if abs(1.0 - p_bar) <= 1e-12 else 0.0
        else:
            fleiss_kappa = (p_bar - p_e) / (1.0 - p_e)

    guess_rate = (guess_correct / guess_total) if guess_total > 0 else None
    guess_p = _binomial_upper_tail_half(guess_correct, guess_total) if guess_total > 0 else None
    blinding_compromised = guess_rate is not None and guess_rate > max_guess

    ctrl_rate = (ctrl_non_ties / ctrl_total) if ctrl_total > 0 else None
    ctrl_bias = ctrl_rate is not None and ctrl_rate > max_ctrl

    return RaterIntegrityReport(
        pairwise_agreement_rate=pairwise_agreement,
        fleiss_kappa=fleiss_kappa,
        unblinding_guess_count=guess_total,
        unblinding_correct_count=guess_correct,
        unblinding_guess_rate=guess_rate,
        unblinding_p_value=guess_p,
        blinding_compromised=blinding_compromised,
        control_count=ctrl_total,
        control_non_tie_rate=ctrl_rate,
        control_bias_detected=ctrl_bias,
    )


@dataclass(frozen=True, slots=True)
class HolmBonferroniResult:
    """One adjusted hypothesis result from the step-down Holm-Bonferroni procedure."""

    name: str
    raw_p_value: float
    adjusted_p_value: float
    rejected: bool
    rank: int


def holm_bonferroni(
    p_values: Mapping[str, float],
    *,
    alpha: float = 0.05,
) -> dict[str, HolmBonferroniResult]:
    """Apply exact step-down Holm-Bonferroni multiple-comparison correction."""
    a = _require_finite_float(alpha, "alpha")
    if a <= 0.0 or a >= 1.0:
        raise BlindEvalError(f"alpha must be in (0, 1), got {alpha!r}")
    if not p_values:
        return {}
    validated: list[tuple[str, float]] = []
    for name, raw_p in p_values.items():
        p = _require_finite_float(raw_p, f"p_values[{name!r}]")
        if p < 0.0 or p > 1.0:
            raise BlindEvalError(f"p_values[{name!r}]={p} outside [0.0, 1.0]")
        validated.append((name, p))

    ordered = sorted(validated, key=lambda pair: (pair[1], pair[0]))
    m = len(ordered)
    results: dict[str, HolmBonferroniResult] = {}
    running_max = 0.0
    for idx, (name, raw_p) in enumerate(ordered):
        mult = m - idx
        adj = min(1.0, max(running_max, mult * raw_p))
        running_max = adj
        # Because `adj` is monotonically non-decreasing across ranks, `adj <= a` is exact
        # step-down Holm-Bonferroni and guarantees `rejected == (adjusted_p_value <= alpha)`.
        rejected = adj <= a
        results[name] = HolmBonferroniResult(
            name=name,
            raw_p_value=raw_p,
            adjusted_p_value=adj,
            rejected=rejected,
            rank=idx + 1,
        )
    return results


@dataclass(frozen=True, slots=True)
class LanguageEvalInterval:
    """Per-language primary blind evaluation summary with cluster-bootstrap 95% CI."""

    language: CorpusLanguage
    total: int
    wins: int
    ties: int
    losses: int
    failed_or_killed: int
    win_rate: float
    score_0_10: float
    ci_low: float | None
    ci_high: float | None
    beats_parity: bool
    meets_strict_superiority: bool
    insufficient_clusters: bool = False


@dataclass(frozen=True, slots=True)
class CompetitorEvalResult:
    """Scored comparison against one competitor with cluster-bootstrap CI and p-value."""

    competitor_id: str
    total: int
    wins: int
    ties: int
    losses: int
    failed_or_killed: int
    win_rate: float
    score_0_10: float
    ci_low: float
    ci_high: float
    score_0_10_ci_low: float
    score_0_10_ci_high: float
    beats_parity: bool
    meets_strict_superiority: bool
    raw_p_value: float
    holm_adjusted_p_value: float | None = None
    holm_significant: bool | None = None


@dataclass(frozen=True, slots=True)
class BlindEvalReport:
    """Full Section 7 falsifiable blind-evaluation verdict report."""

    primary: CompetitorEvalResult
    secondary_competitors: dict[str, CompetitorEvalResult]
    per_language: dict[CorpusLanguage, LanguageEvalInterval]
    kill_violation_counts: dict[str, int]
    hard_kill_triggered: bool
    failed_export_count: int
    rater_integrity: RaterIntegrityReport
    primary_threshold: float
    cluster_by: Literal["show", "episode"]
    overall_passed: bool


def _outcome_credit(outcome: BlindOutcome) -> tuple[float, int, int, int, int]:
    """Return ``(credit, win, tie, loss, failed_or_killed)`` with fails/kills in denominator."""
    if outcome.failed_export or len(outcome.kill_violations) > 0:
        return (0.0, 0, 0, 1, 1)
    if outcome.winner == "candidate":
        return (1.0, 1, 0, 0, 0)
    if outcome.winner == "tie":
        return (0.5, 0, 1, 0, 0)
    return (0.0, 0, 0, 1, 0)


def _cluster_bootstrap_win_rate(
    items: Sequence[BlindOutcome],
    *,
    cluster_by: Literal["show", "episode"],
    bootstrap_rounds: int,
    rng: np.random.Generator,
    null_threshold: float = 0.50,
) -> tuple[float, float, float, float]:
    """Return ``(win_rate, ci_low, ci_high, one_sided_p_value)`` via cluster bootstrap."""
    clusters: dict[str, list[float]] = {}
    total_credit = 0.0
    for item in items:
        credit, _, _, _, _ = _outcome_credit(item)
        total_credit += credit
        key = item.show_id if cluster_by == "show" else item.episode_id
        clusters.setdefault(key, []).append(credit)

    win_rate = total_credit / len(items)
    cluster_keys = sorted(clusters.keys())
    c_count = len(cluster_keys)
    if c_count < 2:
        raise BlindEvalError(
            f"Cluster bootstrap requires at least 2 distinct {cluster_by!r} clusters, got {c_count}"
        )
    c_sums = np.array([sum(clusters[k]) for k in cluster_keys], dtype=np.float64)
    c_sizes = np.array([len(clusters[k]) for k in cluster_keys], dtype=np.float64)

    sampled = rng.integers(0, c_count, size=(bootstrap_rounds, c_count))
    boot_rates = np.sum(c_sums[sampled], axis=1) / np.sum(c_sizes[sampled], axis=1)
    ci_low, ci_high = (float(x) for x in np.quantile(boot_rates, [0.025, 0.975]))
    below_or_eq = int(np.sum(boot_rates <= null_threshold))
    p_val = float((1 + below_or_eq) / (bootstrap_rounds + 1))
    return win_rate, ci_low, ci_high, p_val


def _summarize_competitor(
    competitor_id: str,
    items: Sequence[BlindOutcome],
    *,
    primary_threshold: float,
    cluster_by: Literal["show", "episode"],
    bootstrap_rounds: int,
    rng: np.random.Generator,
) -> CompetitorEvalResult:
    wins = ties = losses = failed_or_killed = 0
    for item in items:
        _, w, t, lo, fk = _outcome_credit(item)
        wins += w
        ties += t
        losses += lo
        failed_or_killed += fk

    total = len(items)
    win_rate, ci_low, ci_high, p_val = _cluster_bootstrap_win_rate(
        items,
        cluster_by=cluster_by,
        bootstrap_rounds=bootstrap_rounds,
        rng=rng,
        null_threshold=0.50,
    )
    score_0_10 = 10.0 * (wins + 0.5 * ties) / total
    return CompetitorEvalResult(
        competitor_id=competitor_id,
        total=total,
        wins=wins,
        ties=ties,
        losses=losses,
        failed_or_killed=failed_or_killed,
        win_rate=win_rate,
        score_0_10=score_0_10,
        ci_low=ci_low,
        ci_high=ci_high,
        score_0_10_ci_low=10.0 * ci_low,
        score_0_10_ci_high=10.0 * ci_high,
        beats_parity=ci_low > 0.50,
        meets_strict_superiority=ci_low > primary_threshold,
        raw_p_value=p_val,
    )


def score_blind_evaluation(
    outcomes: Sequence[BlindOutcome],
    *,
    primary_threshold: float = 0.65,
    bootstrap_rounds: int = 1000,
    seed: int = 0,
    primary_competitor_id: str | None = None,
    cluster_by: Literal["show", "episode"] = "show",
    alpha: float = 0.05,
    max_unblinding_guess_rate: float = 0.60,
    max_control_non_tie_rate: float = 0.30,
) -> BlindEvalReport:
    """Score blind A/B evaluation outcomes with cluster bootstrap, kills, and Holm-Bonferroni."""
    if not outcomes:
        raise BlindEvalError("Cannot score empty blind evaluation outcomes")
    thresh = _require_finite_float(primary_threshold, "primary_threshold")
    if thresh <= 0.50 or thresh >= 1.0:
        raise BlindEvalError(f"primary_threshold must be in (0.50, 1.0), got {primary_threshold!r}")
    n_boot = _require_positive_int(bootstrap_rounds, "bootstrap_rounds")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise BlindEvalError(f"seed must be an integer, got {seed!r}")
    if cluster_by not in ("show", "episode"):
        raise BlindEvalError(f"cluster_by must be 'show' or 'episode', got {cluster_by!r}")

    integrity = check_rater_integrity(
        outcomes,
        max_unblinding_guess_rate=max_unblinding_guess_rate,
        max_control_non_tie_rate=max_control_non_tie_rate,
    )

    non_control = [o for o in outcomes if not o.is_identical_control]
    if not non_control:
        raise BlindEvalError("Outcomes contain only identical-control pairs and zero A/B trials")

    by_comp: dict[str, list[BlindOutcome]] = {}
    kill_counts: dict[str, int] = {}
    failed_export_count = 0
    for o in non_control:
        by_comp.setdefault(o.competitor_id, []).append(o)
        if o.failed_export:
            failed_export_count += 1
        for kv in o.kill_violations:
            kill_counts[kv] = kill_counts.get(kv, 0) + 1

    if primary_competitor_id is not None:
        if primary_competitor_id not in by_comp:
            raise BlindEvalError(
                f"primary_competitor_id {primary_competitor_id!r} not found in outcomes"
            )
        prim_id = primary_competitor_id
    elif "primary" in by_comp:
        prim_id = "primary"
    elif len(by_comp) == 1:
        prim_id = next(iter(by_comp.keys()))
    else:
        raise BlindEvalError(
            f"Multiple competitors found ({sorted(by_comp.keys())}) without 'primary'; "
            f"specify primary_competitor_id explicitly"
        )

    rng = np.random.default_rng(seed)
    primary_items = by_comp[prim_id]
    primary_res = _summarize_competitor(
        prim_id,
        primary_items,
        primary_threshold=thresh,
        cluster_by=cluster_by,
        bootstrap_rounds=n_boot,
        rng=rng,
    )

    # Secondary competitors with Holm-Bonferroni correction across them.
    secondary_raw: dict[str, CompetitorEvalResult] = {}
    for comp_id in sorted(by_comp.keys()):
        if comp_id == prim_id:
            continue
        secondary_raw[comp_id] = _summarize_competitor(
            comp_id,
            by_comp[comp_id],
            primary_threshold=thresh,
            cluster_by=cluster_by,
            bootstrap_rounds=n_boot,
            rng=rng,
        )

    secondary_final: dict[str, CompetitorEvalResult] = {}
    if secondary_raw:
        hb = holm_bonferroni(
            {cid: res.raw_p_value for cid, res in secondary_raw.items()},
            alpha=alpha,
        )
        for cid, res in secondary_raw.items():
            adj = hb[cid]
            secondary_final[cid] = CompetitorEvalResult(
                competitor_id=res.competitor_id,
                total=res.total,
                wins=res.wins,
                ties=res.ties,
                losses=res.losses,
                failed_or_killed=res.failed_or_killed,
                win_rate=res.win_rate,
                score_0_10=res.score_0_10,
                ci_low=res.ci_low,
                ci_high=res.ci_high,
                score_0_10_ci_low=res.score_0_10_ci_low,
                score_0_10_ci_high=res.score_0_10_ci_high,
                beats_parity=res.beats_parity,
                meets_strict_superiority=res.meets_strict_superiority,
                raw_p_value=res.raw_p_value,
                holm_adjusted_p_value=adj.adjusted_p_value,
                holm_significant=adj.rejected,
            )

    # Per-language intervals on primary competitor outcomes.
    by_lang: dict[CorpusLanguage, list[BlindOutcome]] = {}
    for o in primary_items:
        by_lang.setdefault(o.language, []).append(o)

    per_language: dict[CorpusLanguage, LanguageEvalInterval] = {}
    for lang in CORPUS_LANGUAGES:
        lang_items = by_lang.get(lang)
        if not lang_items:
            continue
        lw = lt = ll = lfk = 0
        for item in lang_items:
            _, w, t, lo, fk = _outcome_credit(item)
            lw += w
            lt += t
            ll += lo
            lfk += fk
        lang_clusters = {
            item.show_id if cluster_by == "show" else item.episode_id for item in lang_items
        }
        if len(lang_clusters) < 2:
            l_rate = (lw + 0.5 * lt) / len(lang_items)
            per_language[lang] = LanguageEvalInterval(
                language=lang,
                total=len(lang_items),
                wins=lw,
                ties=lt,
                losses=ll,
                failed_or_killed=lfk,
                win_rate=l_rate,
                score_0_10=10.0 * l_rate,
                ci_low=None,
                ci_high=None,
                beats_parity=False,
                meets_strict_superiority=False,
                insufficient_clusters=True,
            )
            continue
        l_rate, l_lo, l_hi, _ = _cluster_bootstrap_win_rate(
            lang_items,
            cluster_by=cluster_by,
            bootstrap_rounds=n_boot,
            rng=rng,
            null_threshold=0.50,
        )
        per_language[lang] = LanguageEvalInterval(
            language=lang,
            total=len(lang_items),
            wins=lw,
            ties=lt,
            losses=ll,
            failed_or_killed=lfk,
            win_rate=l_rate,
            score_0_10=10.0 * (lw + 0.5 * lt) / len(lang_items),
            ci_low=l_lo,
            ci_high=l_hi,
            beats_parity=l_lo > 0.50,
            meets_strict_superiority=l_lo > thresh,
            insufficient_clusters=False,
        )

    hard_kill = len(kill_counts) > 0
    overall_passed = (
        primary_res.meets_strict_superiority
        and not hard_kill
        and not integrity.blinding_compromised
        and not integrity.control_bias_detected
    )
    return BlindEvalReport(
        primary=primary_res,
        secondary_competitors=secondary_final,
        per_language=per_language,
        kill_violation_counts=kill_counts,
        hard_kill_triggered=hard_kill,
        failed_export_count=failed_export_count,
        rater_integrity=integrity,
        primary_threshold=thresh,
        cluster_by=cluster_by,
        overall_passed=overall_passed,
    )


@dataclass(frozen=True, slots=True)
class ProfileTrialRecord:
    """One timed Phase 1 benchmark execution bound to input and output SHA-256 digests."""

    case_id: str
    input_sha256: str
    output_sha256: str | None
    wall_ms: float
    cpu_ms: float
    failed: bool = False
    error_message: str = ""

    def __post_init__(self) -> None:
        case_id = _require_non_empty_str(self.case_id, "case_id")
        clean_in = _require_sha256(self.input_sha256, "input_sha256")
        if self.output_sha256 is not None:
            clean_out = _require_sha256(self.output_sha256, "output_sha256")
            object.__setattr__(self, "output_sha256", clean_out)
        elif not self.failed:
            raise BlindEvalError("Successful trial must record a valid 64-hex output_sha256")
        wall = _require_finite_float(self.wall_ms, "wall_ms")
        cpu = _require_finite_float(self.cpu_ms, "cpu_ms")
        if wall < 0.0 or cpu < 0.0:
            raise BlindEvalError(f"wall_ms ({wall}) and cpu_ms ({cpu}) must be non-negative")
        if not isinstance(self.failed, bool):
            raise BlindEvalError("failed must be bool")
        object.__setattr__(self, "case_id", case_id)
        object.__setattr__(self, "input_sha256", clean_in)


@dataclass(frozen=True, slots=True)
class ProfileSummary:
    """Aggregated p50/p95 wall & CPU latency, failure counts, and fixed-input digests."""

    label: str
    trial_count: int
    failure_count: int
    p50_wall_ms: float
    p95_wall_ms: float
    p50_cpu_ms: float
    p95_cpu_ms: float
    input_digests: dict[str, str]


@dataclass(frozen=True, slots=True)
class SpeedupComparisonReport:
    """Paired held-out speedup comparison requiring positive LCB and bit-exact parity."""

    baseline_summary: ProfileSummary
    candidate_summary: ProfileSummary
    paired_case_count: int
    mean_speedup_ratio: float
    median_speedup_ratio: float
    speedup_lcb_95: float
    speedup_ucb_95: float
    bit_exact_parity: bool
    parity_mismatches: tuple[str, ...]
    accepted: bool


class Phase1ProfilerHarness:
    """Fixed-input benchmark & profiler harness with paired bootstrap speedup LCB checks."""

    def __init__(self) -> None:
        self._trials: dict[str, list[ProfileTrialRecord]] = {}

    def record_trial(self, label: str, record: ProfileTrialRecord) -> None:
        """Record one validated benchmark trial under ``label``."""
        clean_label = _require_non_empty_str(label, "label")
        bucket = self._trials.setdefault(clean_label, [])
        for existing in bucket:
            if existing.case_id == record.case_id and existing.input_sha256 != record.input_sha256:
                raise BlindEvalError(
                    f"Input SHA-256 drift for case {record.case_id!r} under label {clean_label!r}"
                )
        bucket.append(record)

    def run_trial(
        self,
        label: str,
        case_id: str,
        input_payload: bytes | Path,
        fn: Callable[[bytes], bytes],
    ) -> ProfileTrialRecord:
        """Execute ``fn`` on fixed input bytes/path, capturing wall/CPU latency and SHA-256."""
        raw_input = input_payload.read_bytes() if isinstance(input_payload, Path) else input_payload
        in_sha = hashlib.sha256(raw_input).hexdigest()
        t_wall0 = time.perf_counter_ns()
        t_cpu0 = time.process_time_ns()
        try:
            out_bytes = fn(raw_input)
        except Exception as exc:  # intentional trial failure capture
            wall_ms = (time.perf_counter_ns() - t_wall0) / 1_000_000.0
            cpu_ms = (time.process_time_ns() - t_cpu0) / 1_000_000.0
            rec = ProfileTrialRecord(
                case_id=case_id,
                input_sha256=in_sha,
                output_sha256=None,
                wall_ms=wall_ms,
                cpu_ms=cpu_ms,
                failed=True,
                error_message=str(exc),
            )
        else:
            wall_ms = (time.perf_counter_ns() - t_wall0) / 1_000_000.0
            cpu_ms = (time.process_time_ns() - t_cpu0) / 1_000_000.0
            if not isinstance(out_bytes, bytes):
                raise BlindEvalError(
                    f"Profiler target must return bytes for SHA-256 parity, got {type(out_bytes)}"
                )
            out_sha = hashlib.sha256(out_bytes).hexdigest()
            rec = ProfileTrialRecord(
                case_id=case_id,
                input_sha256=in_sha,
                output_sha256=out_sha,
                wall_ms=wall_ms,
                cpu_ms=cpu_ms,
                failed=False,
            )
        self.record_trial(label, rec)
        return rec

    def summarize(self, label: str) -> ProfileSummary:
        """Compute p50/p95 wall & CPU latency, failure counts, and input digests for ``label``."""
        clean_label = _require_non_empty_str(label, "label")
        records = self._trials.get(clean_label)
        if not records:
            raise BlindEvalError(f"No trials recorded for profiler label {clean_label!r}")
        walls = np.array([r.wall_ms for r in records], dtype=np.float64)
        cpus = np.array([r.cpu_ms for r in records], dtype=np.float64)
        digests = {r.case_id: r.input_sha256 for r in records}
        failures = sum(1 for r in records if r.failed)
        return ProfileSummary(
            label=clean_label,
            trial_count=len(records),
            failure_count=failures,
            p50_wall_ms=float(np.percentile(walls, 50)),
            p95_wall_ms=float(np.percentile(walls, 95)),
            p50_cpu_ms=float(np.percentile(cpus, 50)),
            p95_cpu_ms=float(np.percentile(cpus, 95)),
            input_digests=digests,
        )

    def compare_speedup(
        self,
        baseline_label: str,
        candidate_label: str,
        *,
        bootstrap_rounds: int = 1000,
        seed: int = 0,
        min_speedup_lcb: float = 0.0,
        strict: bool = False,
    ) -> SpeedupComparisonReport:
        """Compare paired held-out cases with bootstrap speedup LCB and bit-exact parity gate."""
        n_boot = _require_positive_int(bootstrap_rounds, "bootstrap_rounds")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise BlindEvalError(f"seed must be an integer, got {seed!r}")
        min_lcb = _require_finite_float(min_speedup_lcb, "min_speedup_lcb")

        base_summary = self.summarize(baseline_label)
        cand_summary = self.summarize(candidate_label)
        base_records = self._trials[base_summary.label]
        cand_records = self._trials[cand_summary.label]

        base_by_case: dict[str, list[ProfileTrialRecord]] = {}
        cand_by_case: dict[str, list[ProfileTrialRecord]] = {}
        for r in base_records:
            base_by_case.setdefault(r.case_id, []).append(r)
        for r in cand_records:
            cand_by_case.setdefault(r.case_id, []).append(r)

        base_cases = set(base_by_case.keys())
        cand_cases = set(cand_by_case.keys())
        if base_cases != cand_cases:
            raise BlindEvalError(
                f"Paired case mismatch between {baseline_label!r} and {candidate_label!r}: "
                f"only_base={sorted(base_cases - cand_cases)}, "
                f"only_cand={sorted(cand_cases - base_cases)}"
            )

        paired_speedups: list[float] = []
        parity_mismatches: list[str] = []
        for cid in sorted(base_cases):
            b_recs = base_by_case[cid]
            c_recs = cand_by_case[cid]
            if b_recs[0].input_sha256 != c_recs[0].input_sha256:
                raise BlindEvalError(
                    f"Fixed-input SHA-256 mismatch on case {cid!r}: "
                    f"baseline={b_recs[0].input_sha256}, candidate={c_recs[0].input_sha256}"
                )
            b_outs = {r.output_sha256 for r in b_recs}
            c_outs = {r.output_sha256 for r in c_recs}
            if (
                None in b_outs
                or None in c_outs
                or len(b_outs) != 1
                or len(c_outs) != 1
                or b_outs != c_outs
            ):
                parity_mismatches.append(cid)

            b_mean = float(np.mean([r.wall_ms for r in b_recs]))
            c_mean = float(np.mean([r.wall_ms for r in c_recs]))
            if b_mean <= 0.0:
                raise BlindEvalError(f"Baseline wall_ms must be > 0 for case {cid!r}, got {b_mean}")
            paired_speedups.append((b_mean - c_mean) / b_mean)

        arr = np.array(paired_speedups, dtype=np.float64)
        rng = np.random.default_rng(seed)
        sampled = rng.integers(0, len(arr), size=(n_boot, len(arr)))
        boot_means = np.mean(arr[sampled], axis=1)
        lcb_95, ucb_95 = (float(x) for x in np.quantile(boot_means, [0.025, 0.975]))

        sufficient_cases = len(arr) >= 2
        bit_exact = len(parity_mismatches) == 0
        accepted = (
            sufficient_cases
            and bit_exact
            and base_summary.failure_count == 0
            and cand_summary.failure_count == 0
            and lcb_95 > min_lcb
        )
        report = SpeedupComparisonReport(
            baseline_summary=base_summary,
            candidate_summary=cand_summary,
            paired_case_count=len(arr),
            mean_speedup_ratio=float(np.mean(arr)),
            median_speedup_ratio=float(np.median(arr)),
            speedup_lcb_95=lcb_95,
            speedup_ucb_95=ucb_95,
            bit_exact_parity=bit_exact,
            parity_mismatches=tuple(parity_mismatches),
            accepted=accepted,
        )
        if strict and not accepted:
            reasons: list[str] = []
            if not sufficient_cases:
                reasons.append(f"insufficient paired cases ({len(arr)} < 2)")
            if not bit_exact:
                reasons.append(f"output parity mismatch on cases {parity_mismatches}")
            if base_summary.failure_count > 0 or cand_summary.failure_count > 0:
                reasons.append(
                    f"failures baseline={base_summary.failure_count}, "
                    f"candidate={cand_summary.failure_count}"
                )
            if lcb_95 <= min_lcb:
                reasons.append(f"speedup_lcb_95={lcb_95:.4f} <= {min_lcb:.4f}")
            raise BlindEvalError(
                f"Phase 1 speedup gate rejected {candidate_label!r} vs {baseline_label!r}: "
                + "; ".join(reasons)
            )
        return report
