"""Section 3F: Causal / Doubly-Robust Taste Engine for HawEdit vNext.

Provides:
- ``EditorialExposureLog`` with strict propensity simplex & feasible-arm validation.
- ``PairwiseBallot`` and ``fit_pairwise_preference_model``: interpretable L2-regularized
  Bradley-Terry / logistic pairwise model in pure NumPy with show & rater intercepts,
  exact rollback policy digest chaining, and hard exclusion/suppression of semantic-vetoed
  arms so clickbait can never beat semantic validity.
- ``evaluate_policy_doubly_robust``: exact Doubly Robust (DR) off-policy evaluator with
  show/episode-cluster bootstrap 95% confidence intervals, strict fail-stop enforcement on
  positivity, effective sample size (ESS), and native semantic vetoes, plus explicit
  learned-term ablation.
- ``validate_disjoint_show_split``: whole-show holdout leakage guard.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

__all__ = [
    "CausalTasteError",
    "DisjointShowSplitReport",
    "DoublyRobustEvalResult",
    "EditorialExposureLog",
    "PairwiseBallot",
    "PairwisePreferenceModel",
    "evaluate_policy_doubly_robust",
    "fit_pairwise_preference_model",
    "validate_disjoint_show_split",
]

_PROB_SUM_TOL = 1e-4

PolicySpec = (
    Callable[["EditorialExposureLog"], Mapping[str, float]]
    | Sequence[Mapping[str, float]]
    | Mapping[str, Mapping[str, float]]
    | Mapping[str, float]
)
OutcomeModelSpec = (
    Callable[["EditorialExposureLog", str], float]
    | Sequence[Mapping[str, float]]
    | Mapping[str, Mapping[str, float]]
    | Mapping[str, float]
)


class CausalTasteError(RuntimeError):
    """Strict fail-stop error for causal taste logging, fitting, or DR evaluation."""


def _require_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CausalTasteError(f"{field_name} must be a non-empty string, got {value!r}")
    return value.strip()


def _canon_float(value: float) -> float:
    rounded = round(float(value), 10)
    return 0.0 if rounded == 0.0 else rounded


def _require_finite_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CausalTasteError(f"{field_name} must be a finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise CausalTasteError(f"{field_name} must be finite, got {value!r}")
    return fval


def _require_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CausalTasteError(f"{field_name} must be a positive integer, got {value!r}")
    return value


def _validate_prob_dist(
    probs: Mapping[str, float],
    feasible_arm_ids: tuple[str, ...],
    label: str,
) -> dict[str, float]:
    expected = set(feasible_arm_ids)
    actual = set(probs.keys())
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise CausalTasteError(
            f"{label} keys must match feasible_arm_ids exactly (missing={missing}, extra={extra})"
        )
    cleaned: dict[str, float] = {}
    total = 0.0
    for arm_id in feasible_arm_ids:
        p = _require_finite_float(probs[arm_id], f"{label}[{arm_id!r}]")
        if p < 0.0 or p > 1.0:
            raise CausalTasteError(f"{label}[{arm_id!r}]={p} outside [0.0, 1.0]")
        cleaned[arm_id] = p
        total += p
    if abs(total - 1.0) > _PROB_SUM_TOL:
        raise CausalTasteError(
            f"{label} probabilities must sum to 1.0 within {_PROB_SUM_TOL}, got {total:.6f}"
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class EditorialExposureLog:
    """One logged randomized editorial exposure with verified propensity simplex."""

    plan_hash: str
    chosen_arm_id: str
    feasible_arm_ids: Sequence[str]
    propensities: dict[str, float]
    episode_id: str
    show_id: str
    channel_id: str
    language: str
    dialect: str
    brief_id: str
    duration_ms: int
    traffic_source: str
    outcome_value: float
    telemetry_unit: str
    semantic_veto: bool = False
    semantic_veto_reason: str = ""

    def __post_init__(self) -> None:
        plan_hash = _require_non_empty_str(self.plan_hash, "plan_hash")
        chosen_arm_id = _require_non_empty_str(self.chosen_arm_id, "chosen_arm_id")
        episode_id = _require_non_empty_str(self.episode_id, "episode_id")
        show_id = _require_non_empty_str(self.show_id, "show_id")
        channel_id = _require_non_empty_str(self.channel_id, "channel_id")
        language = _require_non_empty_str(self.language, "language")
        dialect = _require_non_empty_str(self.dialect, "dialect")
        brief_id = _require_non_empty_str(self.brief_id, "brief_id")
        traffic_source = _require_non_empty_str(self.traffic_source, "traffic_source")
        telemetry_unit = _require_non_empty_str(self.telemetry_unit, "telemetry_unit")
        _require_positive_int(self.duration_ms, "duration_ms")
        _require_finite_float(self.outcome_value, "outcome_value")
        if not isinstance(self.semantic_veto, bool):
            raise CausalTasteError(f"semantic_veto must be bool, got {self.semantic_veto!r}")
        if not isinstance(self.semantic_veto_reason, str):
            raise CausalTasteError(
                f"semantic_veto_reason must be str, got {self.semantic_veto_reason!r}"
            )
        if isinstance(self.feasible_arm_ids, str | bytes) or not self.feasible_arm_ids:
            raise CausalTasteError("feasible_arm_ids must be a non-empty sequence of arm IDs")
        arms = tuple(
            _require_non_empty_str(a, "feasible_arm_ids entry") for a in self.feasible_arm_ids
        )
        if len(set(arms)) != len(arms):
            raise CausalTasteError("feasible_arm_ids must not contain duplicates")
        if chosen_arm_id not in arms:
            raise CausalTasteError(
                f"chosen_arm_id {chosen_arm_id!r} not in feasible_arm_ids {arms!r}"
            )
        cleaned_props = _validate_prob_dist(self.propensities, arms, "propensities")
        if cleaned_props[chosen_arm_id] <= 0.0:
            raise CausalTasteError(f"chosen_arm_id {chosen_arm_id!r} has zero logging propensity")
        object.__setattr__(self, "plan_hash", plan_hash)
        object.__setattr__(self, "chosen_arm_id", chosen_arm_id)
        object.__setattr__(self, "episode_id", episode_id)
        object.__setattr__(self, "show_id", show_id)
        object.__setattr__(self, "channel_id", channel_id)
        object.__setattr__(self, "language", language)
        object.__setattr__(self, "dialect", dialect)
        object.__setattr__(self, "brief_id", brief_id)
        object.__setattr__(self, "traffic_source", traffic_source)
        object.__setattr__(self, "telemetry_unit", telemetry_unit)
        object.__setattr__(self, "feasible_arm_ids", arms)
        object.__setattr__(self, "propensities", cleaned_props)


@dataclass(frozen=True, slots=True)
class PairwiseBallot:
    """One pairwise editorial preference judgment between two candidate arms."""

    ballot_id: str
    episode_id: str
    show_id: str
    rater_id: str
    arm_a_features: dict[str, float]
    arm_b_features: dict[str, float]
    winner: Literal["a", "b", "tie"]
    semantic_veto_a: bool = False
    semantic_veto_b: bool = False

    def __post_init__(self) -> None:
        ballot_id = _require_non_empty_str(self.ballot_id, "ballot_id")
        episode_id = _require_non_empty_str(self.episode_id, "episode_id")
        show_id = _require_non_empty_str(self.show_id, "show_id")
        rater_id = _require_non_empty_str(self.rater_id, "rater_id")
        if self.winner not in ("a", "b", "tie"):
            raise CausalTasteError(f"winner must be 'a', 'b', or 'tie', got {self.winner!r}")
        if not isinstance(self.semantic_veto_a, bool) or not isinstance(self.semantic_veto_b, bool):
            raise CausalTasteError("semantic_veto_a and semantic_veto_b must be booleans")
        if not self.arm_a_features or not self.arm_b_features:
            raise CausalTasteError("arm_a_features and arm_b_features must be non-empty")
        keys_a = set(self.arm_a_features.keys())
        keys_b = set(self.arm_b_features.keys())
        if keys_a != keys_b:
            raise CausalTasteError(
                f"arm_a_features and arm_b_features must share identical keys "
                f"(only_a={sorted(keys_a - keys_b)}, only_b={sorted(keys_b - keys_a)})"
            )
        clean_a = {
            _require_non_empty_str(k, "feature name"): _require_finite_float(
                v, f"arm_a_features[{k!r}]"
            )
            for k, v in self.arm_a_features.items()
        }
        clean_b = {
            _require_non_empty_str(k, "feature name"): _require_finite_float(
                v, f"arm_b_features[{k!r}]"
            )
            for k, v in self.arm_b_features.items()
        }
        if len(clean_a) != len(self.arm_a_features) or len(clean_b) != len(self.arm_b_features):
            raise CausalTasteError("Feature names collide after stripping whitespace")
        if set(clean_a.keys()) != set(clean_b.keys()):
            raise CausalTasteError("Normalized arm_a_features and arm_b_features keys differ")
        object.__setattr__(self, "ballot_id", ballot_id)
        object.__setattr__(self, "episode_id", episode_id)
        object.__setattr__(self, "show_id", show_id)
        object.__setattr__(self, "rater_id", rater_id)
        object.__setattr__(self, "arm_a_features", clean_a)
        object.__setattr__(self, "arm_b_features", clean_b)


@dataclass(frozen=True, slots=True)
class PairwisePreferenceModel:
    """Interpretable L2-regularized Bradley-Terry pairwise preference model."""

    feature_names: tuple[str, ...]
    feature_weights: dict[str, float]
    show_intercepts: dict[str, float]
    rater_intercepts: dict[str, float]
    l2_reg: float
    training_ballots: int
    excluded_veto_ballots: int
    iterations: int
    converged: bool
    log_loss: float
    parent_policy_digest: str
    policy_digest: str

    def score_arm(
        self,
        features: Mapping[str, float],
        *,
        semantic_veto: bool = False,
        ablate_learned_term: bool = False,
    ) -> float:
        """Compute scalar utility for one arm; semantic-vetoed arms receive ``-inf``."""
        if semantic_veto:
            return -math.inf
        missing = [k for k in self.feature_names if k not in features]
        if missing:
            raise CausalTasteError(f"Missing required features for scoring: {missing}")
        vals = {
            name: _require_finite_float(features[name], f"features[{name!r}]")
            for name in self.feature_names
        }
        if ablate_learned_term:
            return 0.0
        total = 0.0
        for name in self.feature_names:
            total += self.feature_weights[name] * vals[name]
        return total

    def predict_win_prob(
        self,
        arm_a_features: Mapping[str, float],
        arm_b_features: Mapping[str, float],
        *,
        show_id: str | None = None,
        rater_id: str | None = None,
        semantic_veto_a: bool = False,
        semantic_veto_b: bool = False,
        ablate_learned_term: bool = False,
    ) -> float:
        """Predict P(arm A beats arm B); vetoed arms strictly lose to valid arms."""
        if semantic_veto_a and semantic_veto_b:
            raise CausalTasteError("Both candidate arms triggered hard semantic_veto")
        if semantic_veto_a:
            return 0.0
        if semantic_veto_b:
            return 1.0
        score_a = self.score_arm(arm_a_features, ablate_learned_term=ablate_learned_term)
        score_b = self.score_arm(arm_b_features, ablate_learned_term=ablate_learned_term)
        eta = score_a - score_b
        if not ablate_learned_term:
            if show_id is not None:
                eta += self.show_intercepts.get(show_id, 0.0)
            if rater_id is not None:
                eta += self.rater_intercepts.get(rater_id, 0.0)
        return float(1.0 / (1.0 + math.exp(-max(-500.0, min(500.0, eta)))))

    def softmax_policy(
        self,
        arm_features: Mapping[str, Mapping[str, float]],
        *,
        vetoed_arms: Collection[str] = (),
        temperature: float = 1.0,
        ablate_learned_term: bool = False,
    ) -> dict[str, float]:
        """Convert candidate arm features into a valid probability simplex over valid arms."""
        temp = _require_finite_float(temperature, "temperature")
        if temp <= 0.0:
            raise CausalTasteError(f"temperature must be > 0, got {temperature!r}")
        if not arm_features:
            raise CausalTasteError("arm_features must be non-empty")
        veto_set = set(vetoed_arms)
        valid_ids = [arm_id for arm_id in arm_features if arm_id not in veto_set]
        if not valid_ids:
            raise CausalTasteError("All candidate arms triggered semantic_veto")
        raw_scores = np.array(
            [
                self.score_arm(arm_features[arm_id], ablate_learned_term=ablate_learned_term)
                for arm_id in valid_ids
            ],
            dtype=np.float64,
        )
        if not np.all(np.isfinite(raw_scores)):
            raise CausalTasteError("Non-finite arm score encountered in softmax_policy")
        max_raw = float(np.max(raw_scores))
        with np.errstate(over="ignore", under="ignore"):
            shifted = raw_scores - max_raw
            scaled = np.clip(shifted / temp, -745.0, 0.0)
        exp_scores = np.exp(scaled)
        probs = exp_scores / float(np.sum(exp_scores))
        result = {arm_id: 0.0 for arm_id in arm_features}
        for arm_id, p in zip(valid_ids, probs, strict=True):
            result[arm_id] = float(p)
        return result


def _compute_policy_digest(
    *,
    parent_policy_digest: str,
    feature_weights: Mapping[str, float],
    show_intercepts: Mapping[str, float],
    rater_intercepts: Mapping[str, float],
    l2_reg: float,
) -> str:
    payload = {
        "parent_policy_digest": parent_policy_digest,
        "l2_reg": _canon_float(l2_reg),
        "feature_weights": {k: _canon_float(v) for k, v in sorted(feature_weights.items())},
        "show_intercepts": {k: _canon_float(v) for k, v in sorted(show_intercepts.items())},
        "rater_intercepts": {k: _canon_float(v) for k, v in sorted(rater_intercepts.items())},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _sigmoid_array(eta: NDArray[np.float64]) -> NDArray[np.float64]:
    clipped = np.clip(eta, -500.0, 500.0)
    return np.asarray(1.0 / (1.0 + np.exp(-clipped)), dtype=np.float64)


def fit_pairwise_preference_model(
    ballots: Sequence[PairwiseBallot],
    *,
    l2_reg: float = 1.0,
    max_iter: int = 200,
    parent_policy_digest: str = "genesis",
) -> PairwisePreferenceModel:
    """Fit an interpretable L2-regularized Bradley-Terry pairwise model in pure NumPy.

    Strictly excludes any ballot containing a semantically vetoed arm so clickbait
    preferences can never gain positive weight over semantic validity.
    """
    reg = _require_finite_float(l2_reg, "l2_reg")
    if reg <= 0.0:
        raise CausalTasteError(f"l2_reg must be strictly positive, got {l2_reg!r}")
    iters_cap = _require_positive_int(max_iter, "max_iter")
    _require_non_empty_str(parent_policy_digest, "parent_policy_digest")
    if not ballots:
        raise CausalTasteError("Cannot fit pairwise preference model on empty ballots")

    seen_ballot_ids: set[str] = set()
    valid_ballots: list[PairwiseBallot] = []
    excluded_veto = 0
    for ballot in ballots:
        if ballot.ballot_id in seen_ballot_ids:
            raise CausalTasteError(f"Duplicate ballot_id in ballots: {ballot.ballot_id!r}")
        seen_ballot_ids.add(ballot.ballot_id)
        if ballot.semantic_veto_a or ballot.semantic_veto_b:
            excluded_veto += 1
            continue
        valid_ballots.append(ballot)

    if not valid_ballots:
        raise CausalTasteError(
            f"All {len(ballots)} ballots triggered semantic_veto; refusing to fit preference model"
        )

    valid_ballots.sort(key=lambda b: b.ballot_id)

    feature_names = tuple(sorted(valid_ballots[0].arm_a_features.keys()))
    expected_keys = set(feature_names)
    for b in valid_ballots[1:]:
        if set(b.arm_a_features.keys()) != expected_keys:
            raise CausalTasteError(
                f"Ballot {b.ballot_id!r} feature schema mismatch against {feature_names!r}"
            )

    show_ids = sorted({b.show_id for b in valid_ballots})
    rater_ids = sorted({b.rater_id for b in valid_ballots})
    show_idx = {sid: idx for idx, sid in enumerate(show_ids)}
    rater_idx = {rid: idx for idx, rid in enumerate(rater_ids)}

    n = len(valid_ballots)
    d = len(feature_names)
    n_shows = len(show_ids)
    n_raters = len(rater_ids)
    p_dim = d + n_shows + n_raters

    x_mat = np.zeros((n, p_dim), dtype=np.float64)
    y_vec = np.zeros(n, dtype=np.float64)
    for i, b in enumerate(valid_ballots):
        for j, fname in enumerate(feature_names):
            x_mat[i, j] = b.arm_a_features[fname] - b.arm_b_features[fname]
        x_mat[i, d + show_idx[b.show_id]] = 1.0
        x_mat[i, d + n_shows + rater_idx[b.rater_id]] = 1.0
        y_vec[i] = 1.0 if b.winner == "a" else (0.0 if b.winner == "b" else 0.5)

    # Scale feature columns internally so |z_mat[:, j]| <= 1 while preserving the exact original
    # L2 objective: 0.5 * reg * ||theta||_2^2 == 0.5 * sum((reg / s_j^2) * theta_s_j^2).
    col_scale = np.ones(p_dim, dtype=np.float64)
    if d > 0:
        feat_max = np.max(np.abs(x_mat[:, :d]), axis=0)
        col_scale[:d] = np.where(feat_max > 0.0, feat_max, 1.0)
    inv_scale = 1.0 / col_scale
    z_mat = x_mat * inv_scale
    with np.errstate(under="ignore"):
        reg_diag = reg * inv_scale * inv_scale

    theta_s: NDArray[np.float64] = np.zeros(p_dim, dtype=np.float64)
    eye = np.eye(p_dim, dtype=np.float64)
    grad_tol = 1e-9
    grad_norm_denom = np.maximum(1.0, col_scale)

    def _residual(eta: NDArray[np.float64]) -> NDArray[np.float64]:
        # Exact (sigmoid(eta) - y) without catastrophic cancellation at large |eta|.
        pos_res = -_sigmoid_array(-eta)
        neg_res = _sigmoid_array(eta)
        tie_res = np.asarray(0.5 * np.tanh(0.5 * np.clip(eta, -500.0, 500.0)), dtype=np.float64)
        return np.asarray(
            np.where(y_vec == 1.0, pos_res, np.where(y_vec == 0.0, neg_res, tie_res)),
            dtype=np.float64,
        )

    def _is_grad_converged(
        grad_s: NDArray[np.float64],
        grad_u: NDArray[np.float64],
    ) -> bool:
        return bool(
            np.all(np.isfinite(grad_s))
            and np.all(np.isfinite(grad_u))
            and float(np.max(np.abs(grad_s))) <= grad_tol
            and float(np.max(np.abs(grad_u / grad_norm_denom))) <= grad_tol
        )

    def _objective(vec_s: NDArray[np.float64]) -> float:
        eta = z_mat @ vec_s
        nll = float(np.sum(np.logaddexp(0.0, eta) - y_vec * eta))
        theta_u = vec_s * inv_scale
        return nll + 0.5 * reg * float(np.dot(theta_u, theta_u))

    def _solve_damped_step(
        hess: NDArray[np.float64],
        grad_s: NDArray[np.float64],
    ) -> NDArray[np.float64]:
        diag_scale = max(1.0, float(np.max(np.abs(np.diag(hess)))))
        for damp in (0.0, 1e-10, 1e-8, 1e-6, 1e-4, 1e-2, 1.0):
            cand_h = hess if damp == 0.0 else (hess + (damp * diag_scale) * eye)
            try:
                cand_step = np.linalg.solve(cand_h, grad_s)
            except np.linalg.LinAlgError:
                continue
            if np.all(np.isfinite(cand_step)) and float(np.dot(grad_s, cand_step)) > 0.0:
                return np.asarray(cand_step, dtype=np.float64)
        try:
            u_mat, s_vals, vt_mat = np.linalg.svd(hess, full_matrices=False)
            if s_vals.size > 0 and math.isfinite(float(s_vals[0])) and float(s_vals[0]) > 0.0:
                cutoff = float(s_vals[0]) * 1e-12
                safe_s = np.where(s_vals > cutoff, s_vals, 1.0)
                inv_s = np.where(s_vals > cutoff, 1.0 / safe_s, 0.0)
                svd_step = (vt_mat.T * inv_s) @ (u_mat.T @ grad_s)
                if np.all(np.isfinite(svd_step)) and float(np.dot(grad_s, svd_step)) > 0.0:
                    return np.asarray(svd_step, dtype=np.float64)
        except np.linalg.LinAlgError:
            pass
        g_norm = float(np.linalg.norm(grad_s))
        if g_norm > 0.0 and math.isfinite(g_norm):
            return np.asarray(grad_s / max(1.0, g_norm), dtype=np.float64)
        return np.zeros_like(grad_s)

    iters_used = 0
    for it in range(1, iters_cap + 1):
        iters_used = it
        eta = z_mat @ theta_s
        res = _residual(eta)
        theta_u = theta_s * inv_scale
        grad_u = x_mat.T @ res + reg * theta_u
        grad_s = z_mat.T @ res + reg_diag * theta_s
        if _is_grad_converged(grad_s, grad_u):
            break

        weights = np.clip(_sigmoid_array(eta) * _sigmoid_array(-eta), 1e-12, 0.25)
        hess = (z_mat.T * weights) @ z_mat + np.diag(reg_diag)
        step = _solve_damped_step(hess, grad_s)

        cur_obj = _objective(theta_s)
        directional = float(np.dot(grad_s, step))
        accepted = False
        if directional > 0.0 and math.isfinite(directional):
            alpha = 1.0
            while alpha >= 1e-12:
                candidate = theta_s - alpha * step
                cand_obj = _objective(candidate)
                if math.isfinite(cand_obj) and cand_obj <= cur_obj - 1e-4 * alpha * directional:
                    theta_s = candidate
                    accepted = True
                    break
                alpha *= 0.5
        if not accepted:
            g_norm = float(np.linalg.norm(grad_s))
            if g_norm > 0.0 and math.isfinite(g_norm):
                sd_step = grad_s / max(1.0, g_norm)
                alpha = 1.0
                while alpha >= 1e-12:
                    candidate = theta_s - alpha * sd_step
                    cand_obj = _objective(candidate)
                    if math.isfinite(cand_obj) and cand_obj < cur_obj:
                        theta_s = candidate
                        accepted = True
                        break
                    alpha *= 0.5
        if not accepted:
            # Never apply an unverified step on line-search failure.
            break

    theta = theta_s * inv_scale
    final_eta = x_mat @ theta
    final_res = _residual(final_eta)
    final_grad_u = x_mat.T @ final_res + reg * theta
    final_grad_s = z_mat.T @ final_res + reg_diag * theta_s
    converged = _is_grad_converged(final_grad_s, final_grad_u)
    log_loss = float(np.mean(np.logaddexp(0.0, final_eta) - y_vec * final_eta))

    feat_weights = {fname: float(theta[j]) for j, fname in enumerate(feature_names)}
    show_intercepts = {sid: float(theta[d + idx]) for sid, idx in show_idx.items()}
    rater_intercepts = {rid: float(theta[d + n_shows + idx]) for rid, idx in rater_idx.items()}
    digest = _compute_policy_digest(
        parent_policy_digest=parent_policy_digest,
        feature_weights=feat_weights,
        show_intercepts=show_intercepts,
        rater_intercepts=rater_intercepts,
        l2_reg=reg,
    )
    return PairwisePreferenceModel(
        feature_names=feature_names,
        feature_weights=feat_weights,
        show_intercepts=show_intercepts,
        rater_intercepts=rater_intercepts,
        l2_reg=reg,
        training_ballots=n,
        excluded_veto_ballots=excluded_veto,
        iterations=iters_used,
        converged=converged,
        log_loss=log_loss,
        parent_policy_digest=parent_policy_digest,
        policy_digest=digest,
    )


def _resolve_target_probs(
    logs: Sequence[EditorialExposureLog],
    target_policy_probs: PolicySpec,
    *,
    ablate_learned_term: bool,
    baseline_policy_probs: PolicySpec | None,
) -> list[dict[str, float]]:
    if ablate_learned_term:
        if baseline_policy_probs is not None:
            return _resolve_target_probs(
                logs,
                baseline_policy_probs,
                ablate_learned_term=False,
                baseline_policy_probs=None,
            )
        return [
            {arm: 1.0 / len(log.feasible_arm_ids) for arm in log.feasible_arm_ids} for log in logs
        ]

    resolved: list[dict[str, float]] = []
    if callable(target_policy_probs):
        for log in logs:
            raw = target_policy_probs(log)
            resolved.append(
                _validate_prob_dist(raw, tuple(log.feasible_arm_ids), "target_policy_probs")
            )
        return resolved

    if isinstance(target_policy_probs, Mapping):
        sample_val = next(iter(target_policy_probs.values()), None)
        if isinstance(sample_val, Mapping):
            nested: Mapping[str, Mapping[str, float]] = target_policy_probs  # type: ignore[assignment]
            for log in logs:
                if log.plan_hash not in nested:
                    raise CausalTasteError(
                        f"target_policy_probs missing plan_hash {log.plan_hash!r}"
                    )
                resolved.append(
                    _validate_prob_dist(
                        nested[log.plan_hash],
                        tuple(log.feasible_arm_ids),
                        f"target_policy_probs[{log.plan_hash!r}]",
                    )
                )
            return resolved
        static_policy: Mapping[str, float] = target_policy_probs  # type: ignore[assignment]
        for log in logs:
            resolved.append(
                _validate_prob_dist(
                    static_policy, tuple(log.feasible_arm_ids), "target_policy_probs"
                )
            )
        return resolved

    if len(target_policy_probs) != len(logs):
        raise CausalTasteError(
            f"target_policy_probs length ({len(target_policy_probs)}) != logs length ({len(logs)})"
        )
    for idx, (log, raw_probs) in enumerate(zip(logs, target_policy_probs, strict=True)):
        resolved.append(
            _validate_prob_dist(
                raw_probs,
                tuple(log.feasible_arm_ids),
                f"target_policy_probs[{idx}]",
            )
        )
    return resolved


def _resolve_outcome_preds(
    logs: Sequence[EditorialExposureLog],
    outcome_model: OutcomeModelSpec,
) -> list[dict[str, float]]:
    preds: list[dict[str, float]] = []
    if callable(outcome_model):
        for log in logs:
            preds.append(
                {
                    arm: _require_finite_float(
                        outcome_model(log, arm), f"outcome_model({log.plan_hash!r}, {arm!r})"
                    )
                    for arm in log.feasible_arm_ids
                }
            )
        return preds

    if isinstance(outcome_model, Mapping):
        sample_val = next(iter(outcome_model.values()), None)
        if isinstance(sample_val, Mapping):
            nested: Mapping[str, Mapping[str, float]] = outcome_model  # type: ignore[assignment]
            for log in logs:
                if log.plan_hash not in nested:
                    raise CausalTasteError(f"outcome_model missing plan_hash {log.plan_hash!r}")
                row = nested[log.plan_hash]
                arm_map: dict[str, float] = {}
                for arm in log.feasible_arm_ids:
                    if arm not in row:
                        raise CausalTasteError(
                            f"outcome_model[{log.plan_hash!r}] missing arm {arm!r}"
                        )
                    arm_map[arm] = _require_finite_float(
                        row[arm], f"outcome_model[{log.plan_hash!r}][{arm!r}]"
                    )
                preds.append(arm_map)
            return preds
        static_q: Mapping[str, float] = outcome_model  # type: ignore[assignment]
        for log in logs:
            arm_map = {}
            for arm in log.feasible_arm_ids:
                if arm not in static_q:
                    raise CausalTasteError(f"outcome_model missing arm {arm!r}")
                arm_map[arm] = _require_finite_float(static_q[arm], f"outcome_model[{arm!r}]")
            preds.append(arm_map)
        return preds

    if len(outcome_model) != len(logs):
        raise CausalTasteError(
            f"outcome_model length ({len(outcome_model)}) != logs length ({len(logs)})"
        )
    for idx, (log, row) in enumerate(zip(logs, outcome_model, strict=True)):
        arm_map = {}
        for arm in log.feasible_arm_ids:
            if arm not in row:
                raise CausalTasteError(f"outcome_model[{idx}] missing arm {arm!r}")
            arm_map[arm] = _require_finite_float(row[arm], f"outcome_model[{idx}][{arm!r}]")
        preds.append(arm_map)
    return preds


@dataclass(frozen=True, slots=True)
class DoublyRobustEvalResult:
    """Result of Doubly Robust off-policy evaluation with cluster-bootstrap 95% CI."""

    dr_estimate: float
    dm_estimate: float
    ips_estimate: float
    ci_low: float
    ci_high: float
    effective_sample_size: float
    min_observed_propensity: float
    num_logs: int
    num_clusters: int
    cluster_by: Literal["show", "episode"]
    ablated_learned_term: bool


def evaluate_policy_doubly_robust(
    logs: Sequence[EditorialExposureLog],
    target_policy_probs: PolicySpec,
    outcome_model: OutcomeModelSpec,
    *,
    min_propensity: float = 0.05,
    min_ess: float = 20.0,
    bootstrap_rounds: int = 500,
    seed: int = 0,
    cluster_by: Literal["show", "episode"] = "show",
    ablate_learned_term: bool = False,
    baseline_policy_probs: PolicySpec | None = None,
    vetoed_arms_by_plan: Mapping[str, Collection[str]] | None = None,
) -> DoublyRobustEvalResult:
    """Evaluate a target editorial policy with the exact Doubly Robust estimator.

    Strictly fails closed (``CausalTasteError``) on:
    - Any hard native ``semantic_veto`` on a logged exposure or supported candidate arm.
    - Any positivity violation (``propensity < min_propensity``) on a supported arm.
    - Effective sample size below ``min_ess``.
    """
    if not logs:
        raise CausalTasteError("Cannot evaluate policy on empty exposure logs")
    min_prop = _require_finite_float(min_propensity, "min_propensity")
    if min_prop <= 0.0 or min_prop > 1.0:
        raise CausalTasteError(f"min_propensity must be in (0, 1], got {min_propensity!r}")
    ess_floor = _require_finite_float(min_ess, "min_ess")
    if ess_floor <= 0.0:
        raise CausalTasteError(f"min_ess must be > 0, got {min_ess!r}")
    n_boot = _require_positive_int(bootstrap_rounds, "bootstrap_rounds")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise CausalTasteError(f"seed must be an integer, got {seed!r}")
    if cluster_by not in ("show", "episode"):
        raise CausalTasteError(f"cluster_by must be 'show' or 'episode', got {cluster_by!r}")

    target_dists = _resolve_target_probs(
        logs,
        target_policy_probs,
        ablate_learned_term=ablate_learned_term,
        baseline_policy_probs=baseline_policy_probs,
    )
    q_preds = _resolve_outcome_preds(logs, outcome_model)

    n = len(logs)
    dr_terms = np.empty(n, dtype=np.float64)
    dm_terms = np.empty(n, dtype=np.float64)
    ips_terms = np.empty(n, dtype=np.float64)
    iw_weights = np.empty(n, dtype=np.float64)
    min_obs_prop = 1.0

    for idx, (log, pi_dist, q_map) in enumerate(zip(logs, target_dists, q_preds, strict=True)):
        if log.semantic_veto:
            reason = log.semantic_veto_reason or "unspecified semantic veto"
            raise CausalTasteError(
                f"Hard native semantic_veto on plan_hash={log.plan_hash!r}, "
                f"arm={log.chosen_arm_id!r}: {reason}"
            )
        plan_vetoes = (
            set(vetoed_arms_by_plan.get(log.plan_hash, ())) if vetoed_arms_by_plan else set()
        )
        for arm_id, pi_a in pi_dist.items():
            if pi_a > 0.0:
                if arm_id in plan_vetoes:
                    raise CausalTasteError(
                        f"Target policy assigns positive mass ({pi_a:.4f}) to "
                        f"semantic-vetoed arm {arm_id!r} in plan_hash={log.plan_hash!r}"
                    )
                prop_a = log.propensities[arm_id]
                if prop_a < min_obs_prop:
                    min_obs_prop = prop_a
                if prop_a < min_prop:
                    raise CausalTasteError(
                        f"Positivity violation on plan_hash={log.plan_hash!r}, arm={arm_id!r}: "
                        f"propensity={prop_a:.6f} < min_propensity={min_prop:.6f}"
                    )

        chosen = log.chosen_arm_id
        pi_chosen = pi_dist[chosen]
        prop_chosen = log.propensities[chosen]
        w_i = pi_chosen / prop_chosen
        dm_i = sum(pi_dist[arm] * q_map[arm] for arm in log.feasible_arm_ids)
        ips_i = w_i * log.outcome_value
        dr_i = dm_i + w_i * (log.outcome_value - q_map[chosen])

        iw_weights[idx] = w_i
        dm_terms[idx] = dm_i
        ips_terms[idx] = ips_i
        dr_terms[idx] = dr_i

    if not (
        np.all(np.isfinite(iw_weights))
        and np.all(np.isfinite(dr_terms))
        and np.all(np.isfinite(dm_terms))
        and np.all(np.isfinite(ips_terms))
    ):
        raise CausalTasteError(
            "Non-finite importance weight or DR estimator term encountered (propensity overflow)"
        )
    max_w = float(np.max(iw_weights))
    if max_w > 0.0:
        scaled_w = iw_weights / max_w
        sum_u = float(np.sum(scaled_w))
        sum_u2 = float(np.sum(scaled_w * scaled_w))
        ess = (sum_u * sum_u / sum_u2) if sum_u2 > 0.0 else 0.0
    else:
        ess = 0.0
    if not math.isfinite(ess) or ess < ess_floor:
        raise CausalTasteError(
            f"Effective sample size ESS={ess:.4f} is below required min_ess={ess_floor:.4f}"
        )

    # Group DR terms by cluster (show or episode) for cluster-robust bootstrap CI.
    cluster_buckets: dict[str, list[float]] = {}
    for log, dr_val in zip(logs, dr_terms, strict=True):
        key = log.show_id if cluster_by == "show" else log.episode_id
        cluster_buckets.setdefault(key, []).append(float(dr_val))

    cluster_keys = sorted(cluster_buckets.keys())
    num_clusters = len(cluster_keys)
    if num_clusters < 2:
        raise CausalTasteError(
            f"Cluster bootstrap requires at least 2 distinct {cluster_by!r} clusters, "
            f"got {num_clusters}"
        )
    cluster_sums = np.array([sum(cluster_buckets[k]) for k in cluster_keys], dtype=np.float64)
    cluster_sizes = np.array([len(cluster_buckets[k]) for k in cluster_keys], dtype=np.float64)

    rng = np.random.default_rng(seed)
    sampled_idx = rng.integers(0, num_clusters, size=(n_boot, num_clusters))
    boot_sums = np.sum(cluster_sums[sampled_idx], axis=1)
    boot_counts = np.sum(cluster_sizes[sampled_idx], axis=1)
    boot_means = boot_sums / boot_counts
    ci_low, ci_high = (float(x) for x in np.quantile(boot_means, [0.025, 0.975]))

    return DoublyRobustEvalResult(
        dr_estimate=float(np.mean(dr_terms)),
        dm_estimate=float(np.mean(dm_terms)),
        ips_estimate=float(np.mean(ips_terms)),
        ci_low=ci_low,
        ci_high=ci_high,
        effective_sample_size=ess,
        min_observed_propensity=min_obs_prop,
        num_logs=n,
        num_clusters=num_clusters,
        cluster_by=cluster_by,
        ablated_learned_term=ablate_learned_term,
    )


@dataclass(frozen=True, slots=True)
class DisjointShowSplitReport:
    """Verification report proving whole-show and episode isolation between train and eval."""

    train_show_count: int
    eval_show_count: int
    train_item_count: int
    eval_item_count: int
    train_shows: frozenset[str]
    eval_shows: frozenset[str]


def validate_disjoint_show_split(
    train_items: Sequence[EditorialExposureLog | PairwiseBallot | str],
    eval_items: Sequence[EditorialExposureLog | PairwiseBallot | str],
) -> DisjointShowSplitReport:
    """Enforce whole-show (and episode) holdout isolation between train and evaluation sets."""
    if not train_items or not eval_items:
        raise CausalTasteError("Both train_items and eval_items must be non-empty")

    def _extract(
        items: Sequence[EditorialExposureLog | PairwiseBallot | str],
        label: str,
    ) -> tuple[frozenset[str], frozenset[str]]:
        shows: set[str] = set()
        episodes: set[str] = set()
        for item in items:
            if isinstance(item, str):
                shows.add(_require_non_empty_str(item, f"{label} show_id"))
            else:
                shows.add(_require_non_empty_str(item.show_id, f"{label}.show_id"))
                episodes.add(_require_non_empty_str(item.episode_id, f"{label}.episode_id"))
        return frozenset(shows), frozenset(episodes)

    train_shows, train_episodes = _extract(train_items, "train_items")
    eval_shows, eval_episodes = _extract(eval_items, "eval_items")

    show_overlap = sorted(train_shows & eval_shows)
    if show_overlap:
        raise CausalTasteError(f"Whole-show holdout violated: overlapping show_ids={show_overlap}")
    episode_overlap = sorted(train_episodes & eval_episodes)
    if episode_overlap:
        raise CausalTasteError(
            f"Episode holdout violated: overlapping episode_ids={episode_overlap}"
        )

    return DisjointShowSplitReport(
        train_show_count=len(train_shows),
        eval_show_count=len(eval_shows),
        train_item_count=len(train_items),
        eval_item_count=len(eval_items),
        train_shows=train_shows,
        eval_shows=eval_shows,
    )
