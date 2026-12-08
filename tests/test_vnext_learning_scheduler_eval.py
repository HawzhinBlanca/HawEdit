"""Exhaustive tests for Section 3F (causal_taste), Section 4 (gpu_scheduler + BOM),
and Section 7 / Phase 1 (blind_eval_protocol + profiler harness).
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Literal

import numpy as np
import pytest

from hawedit.blind_eval_protocol import (
    CORPUS_LANGUAGES,
    KILL_CRITERIA,
    BlindEvalError,
    BlindOutcome,
    CorpusEpisode,
    CorpusLanguage,
    KillCriterion,
    Phase1ProfilerHarness,
    ProfileTrialRecord,
    check_rater_integrity,
    generate_blind_assignments,
    holm_bonferroni,
    score_blind_evaluation,
    validate_corpus_split,
)
from hawedit.causal_taste import (
    CausalTasteError,
    EditorialExposureLog,
    PairwiseBallot,
    evaluate_policy_doubly_robust,
    fit_pairwise_preference_model,
    validate_disjoint_show_split,
)
from hawedit.gpu_scheduler import (
    BOM_CATEGORIES,
    DEFAULT_GPU_RESERVE_MIB,
    STRICT_ALLOWLIST,
    BomAsset,
    GpuDeviceState,
    GpuJobSpec,
    GpuScheduleError,
    ReleaseBomError,
    ReleaseBomManifest,
    audit_release_bom,
    schedule_gpu_jobs,
)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_log(
    idx: int,
    *,
    chosen: str = "arm_a",
    prop_a: float = 0.5,
    outcome: float = 0.7,
    show_id: str | None = None,
    episode_id: str | None = None,
    semantic_veto: bool = False,
    semantic_veto_reason: str = "",
) -> EditorialExposureLog:
    return EditorialExposureLog(
        plan_hash=f"plan-{idx:04d}",
        chosen_arm_id=chosen,
        feasible_arm_ids=("arm_a", "arm_b"),
        propensities={"arm_a": prop_a, "arm_b": 1.0 - prop_a},
        episode_id=episode_id or f"ep-{idx:04d}",
        show_id=show_id or f"show-{idx % 12:02d}",
        channel_id="chan-ckb-01",
        language="ckb",
        dialect="sorani-sulaymaniyah",
        brief_id="brief-podcast-hook",
        duration_ms=42_000,
        traffic_source="reels_feed",
        outcome_value=outcome,
        telemetry_unit="watch_completion_rate",
        semantic_veto=semantic_veto,
        semantic_veto_reason=semantic_veto_reason,
    )


# ---------------------------------------------------------------------------
# Section 3F: Causal / Doubly-Robust Taste Engine
# ---------------------------------------------------------------------------


def test_exposure_log_validation_strict() -> None:
    log = _make_log(0)
    assert log.feasible_arm_ids == ("arm_a", "arm_b")
    assert math.isclose(sum(log.propensities.values()), 1.0)

    # Propensity sum != 1.0 refused.
    with pytest.raises(CausalTasteError, match="sum to 1.0"):
        EditorialExposureLog(
            plan_hash="p1",
            chosen_arm_id="a",
            feasible_arm_ids=("a", "b"),
            propensities={"a": 0.4, "b": 0.4},
            episode_id="ep1",
            show_id="s1",
            channel_id="c1",
            language="ckb",
            dialect="sorani",
            brief_id="b1",
            duration_ms=30_000,
            traffic_source="feed",
            outcome_value=0.5,
            telemetry_unit="completion",
        )

    # Chosen arm outside feasible arms refused.
    with pytest.raises(CausalTasteError, match="not in feasible_arm_ids"):
        EditorialExposureLog(
            plan_hash="p2",
            chosen_arm_id="arm_c",
            feasible_arm_ids=("a", "b"),
            propensities={"a": 0.5, "b": 0.5},
            episode_id="ep1",
            show_id="s1",
            channel_id="c1",
            language="ckb",
            dialect="sorani",
            brief_id="b1",
            duration_ms=30_000,
            traffic_source="feed",
            outcome_value=0.5,
            telemetry_unit="completion",
        )

    # Zero logging propensity on chosen arm refused.
    with pytest.raises(CausalTasteError, match="zero logging propensity"):
        _make_log(1, chosen="arm_a", prop_a=0.0)


def test_pairwise_preference_model_fit_intercepts_digest_and_veto_exclusion() -> None:
    rng = np.random.default_rng(7)
    ballots: list[PairwiseBallot] = []
    # True utility favors hook_clarity (+2.0) and penalizes rush (-1.5), clickbait irrelevant (0.0).
    for i in range(80):
        show = f"show-{i % 4}"
        rater = f"rater-{i % 3}"
        fa = {
            "hook_clarity": float(rng.uniform(0.0, 1.0)),
            "rush": float(rng.uniform(0.0, 1.0)),
            "clickbait": 0.0,
        }
        fb = {
            "hook_clarity": float(rng.uniform(0.0, 1.0)),
            "rush": float(rng.uniform(0.0, 1.0)),
            "clickbait": 0.0,
        }
        # Inject show bias (+0.6 for show-0) and rater bias (-0.5 for rater-0).
        eta = (
            2.0 * (fa["hook_clarity"] - fb["hook_clarity"])
            - 1.5 * (fa["rush"] - fb["rush"])
            + (0.6 if show == "show-0" else -0.2)
            + (-0.5 if rater == "rater-0" else 0.25)
        )
        prob_a = 1.0 / (1.0 + math.exp(-eta))
        winner: str = "tie" if abs(eta) < 0.05 else ("a" if rng.random() < prob_a else "b")
        ballots.append(
            PairwiseBallot(
                ballot_id=f"bal-{i:03d}",
                episode_id=f"ep-{i:03d}",
                show_id=show,
                rater_id=rater,
                arm_a_features=fa,
                arm_b_features=fb,
                winner=winner,  # type: ignore[arg-type]
            )
        )

    # Add 25 poisoned clickbait ballots where arm_a wins by clickbait but triggers semantic_veto_a.
    for j in range(25):
        ballots.append(
            PairwiseBallot(
                ballot_id=f"veto-{j:03d}",
                episode_id=f"ep-veto-{j:03d}",
                show_id="show-0",
                rater_id="rater-1",
                arm_a_features={"hook_clarity": 0.0, "rush": 1.0, "clickbait": 10.0},
                arm_b_features={"hook_clarity": 1.0, "rush": 0.0, "clickbait": 0.0},
                winner="a",
                semantic_veto_a=True,
                semantic_veto_b=False,
            )
        )

    parent_digest = _sha("parent-policy-v0")
    model = fit_pairwise_preference_model(
        ballots,
        l2_reg=0.5,
        max_iter=200,
        parent_policy_digest=parent_digest,
    )
    assert model.converged
    assert model.training_ballots == 80
    assert model.excluded_veto_ballots == 25
    assert model.parent_policy_digest == parent_digest
    assert len(model.policy_digest) == 64

    # Feature signs recovered cleanly; clickbait got zero weight due to strict veto exclusion.
    assert model.feature_weights["hook_clarity"] > 0.5
    assert model.feature_weights["rush"] < -0.3
    assert math.isclose(model.feature_weights["clickbait"], 0.0, abs_tol=1e-9)
    assert set(model.show_intercepts.keys()) == {"show-0", "show-1", "show-2", "show-3"}
    assert set(model.rater_intercepts.keys()) == {"rater-0", "rater-1", "rater-2"}

    # At inference time, a semantic-vetoed clickbait arm NEVER beats a valid arm.
    clickbait_arm = {"hook_clarity": 10.0, "rush": 0.0, "clickbait": 10.0}
    valid_arm = {"hook_clarity": 0.1, "rush": 0.9, "clickbait": 0.0}
    assert model.score_arm(clickbait_arm, semantic_veto=True) == -math.inf
    assert (
        model.predict_win_prob(
            clickbait_arm, valid_arm, semantic_veto_a=True, semantic_veto_b=False
        )
        == 0.0
    )
    assert (
        model.predict_win_prob(
            valid_arm, clickbait_arm, semantic_veto_a=False, semantic_veto_b=True
        )
        == 1.0
    )
    with pytest.raises(CausalTasteError, match="Both candidate arms"):
        model.predict_win_prob(clickbait_arm, valid_arm, semantic_veto_a=True, semantic_veto_b=True)

    # Softmax policy assigns zero mass to vetoed arms; ablated model returns neutral 0.5.
    probs = model.softmax_policy(
        {"bad": clickbait_arm, "good": valid_arm},
        vetoed_arms={"bad"},
    )
    assert probs["bad"] == 0.0
    assert math.isclose(probs["good"], 1.0)
    assert math.isclose(
        model.predict_win_prob(clickbait_arm, valid_arm, ablate_learned_term=True),
        0.5,
    )

    # Rollback digest changes deterministically when parent changes.
    model2 = fit_pairwise_preference_model(
        ballots,
        l2_reg=0.5,
        max_iter=200,
        parent_policy_digest=_sha("different-parent"),
    )
    assert model2.policy_digest != model.policy_digest

    # Refuses if all ballots are semantically vetoed.
    with pytest.raises(CausalTasteError, match="semantic_veto"):
        fit_pairwise_preference_model([b for b in ballots if b.semantic_veto_a])


def test_doubly_robust_accuracy_ablation_and_refusals() -> None:
    rng = np.random.default_rng(123)
    # True expected outcomes: arm_a = 0.80, arm_b = 0.30.
    # Logging policy is biased toward arm_b (prop_a = 0.25, prop_b = 0.75).
    # Target policy strongly prefers arm_a (pi_a = 0.85, pi_b = 0.15) -> true V = 0.725.
    true_target_value = 0.85 * 0.80 + 0.15 * 0.30
    true_uniform_value = 0.50 * 0.80 + 0.50 * 0.30

    logs: list[EditorialExposureLog] = []
    for i in range(400):
        chosen = "arm_a" if rng.random() < 0.25 else "arm_b"
        mean_y = 0.80 if chosen == "arm_a" else 0.30
        noise = float(rng.normal(0.0, 0.05))
        logs.append(
            _make_log(
                i,
                chosen=chosen,
                prop_a=0.25,
                outcome=mean_y + noise,
                show_id=f"show-{i % 25:02d}",
                episode_id=f"ep-{i:04d}",
            )
        )

    target_policy = {"arm_a": 0.85, "arm_b": 0.15}

    # Case 1: Correct outcome model -> DR is spot-on and tightly bounded.
    exact_q = {"arm_a": 0.80, "arm_b": 0.30}
    res_exact = evaluate_policy_doubly_robust(
        logs,
        target_policy,
        exact_q,
        min_propensity=0.05,
        min_ess=20.0,
        bootstrap_rounds=600,
        seed=42,
        cluster_by="show",
    )
    assert abs(res_exact.dr_estimate - true_target_value) < 0.02
    assert res_exact.ci_low <= true_target_value <= res_exact.ci_high
    assert res_exact.num_clusters == 25
    assert not res_exact.ablated_learned_term

    # Case 2: Misspecified outcome model -> DR still unbiased via IPS residual correction!
    bad_q = {"arm_a": 0.10, "arm_b": 0.10}
    res_misspec = evaluate_policy_doubly_robust(
        logs,
        lambda _log: target_policy,
        lambda _log, arm: bad_q[arm],
        min_propensity=0.05,
        min_ess=20.0,
        bootstrap_rounds=600,
        seed=42,
        cluster_by="episode",
    )
    assert abs(res_misspec.dm_estimate - 0.10) < 1e-9
    assert abs(res_misspec.dr_estimate - true_target_value) < 0.05
    assert res_misspec.ci_low <= true_target_value <= res_misspec.ci_high
    assert res_misspec.num_clusters == 400

    # Case 3: Explicit ablation (`ablate_learned_term=True`) drops back to uniform baseline.
    res_ablated = evaluate_policy_doubly_robust(
        logs,
        target_policy,
        exact_q,
        min_propensity=0.05,
        min_ess=20.0,
        bootstrap_rounds=500,
        seed=42,
        ablate_learned_term=True,
    )
    assert res_ablated.ablated_learned_term is True
    assert abs(res_ablated.dr_estimate - true_uniform_value) < 0.02
    assert res_exact.dr_estimate > res_ablated.dr_estimate + 0.10

    # Refusal 1: Positivity violation (supported arm propensity 0.02 < 0.05).
    low_prop_logs = [_make_log(i, chosen="arm_b", prop_a=0.02, outcome=0.5) for i in range(30)]
    with pytest.raises(CausalTasteError, match="Positivity violation"):
        evaluate_policy_doubly_robust(
            low_prop_logs,
            {"arm_a": 0.5, "arm_b": 0.5},
            exact_q,
            min_propensity=0.05,
            min_ess=5.0,
        )

    # Refusal 2: Low Effective Sample Size (ESS < min_ess).
    # 50 logs, only 2 chose arm_a; target puts 100% on arm_a -> ESS == 2.0 < 20.0!
    sparse_logs = [
        _make_log(i, chosen=("arm_a" if i < 2 else "arm_b"), prop_a=0.10, outcome=0.6)
        for i in range(50)
    ]
    with pytest.raises(CausalTasteError, match="Effective sample size"):
        evaluate_policy_doubly_robust(
            sparse_logs,
            {"arm_a": 1.0, "arm_b": 0.0},
            exact_q,
            min_propensity=0.05,
            min_ess=20.0,
        )

    # Refusal 3: Hard native semantic_veto on any exposure log.
    veto_logs = list(logs[:30])
    veto_logs[5] = _make_log(
        5,
        chosen="arm_a",
        prop_a=0.5,
        outcome=0.95,
        semantic_veto=True,
        semantic_veto_reason="meaning_reversal_clickbait",
    )
    with pytest.raises(CausalTasteError, match="semantic_veto"):
        evaluate_policy_doubly_robust(
            veto_logs,
            target_policy,
            exact_q,
            min_propensity=0.05,
            min_ess=5.0,
        )

    # Refusal 4: Target policy placing probability mass on a vetoed candidate arm.
    with pytest.raises(CausalTasteError, match="semantic-vetoed arm"):
        evaluate_policy_doubly_robust(
            logs[:30],
            target_policy,
            exact_q,
            min_propensity=0.05,
            min_ess=5.0,
            vetoed_arms_by_plan={logs[0].plan_hash: {"arm_a"}},
        )


def test_disjoint_show_split_validation() -> None:
    train = [_make_log(i, show_id=f"show-train-{i % 3}", episode_id=f"ep-t-{i}") for i in range(6)]
    eval_ok = [_make_log(i, show_id=f"show-eval-{i % 2}", episode_id=f"ep-e-{i}") for i in range(4)]

    report = validate_disjoint_show_split(train, eval_ok)
    assert report.train_show_count == 3
    assert report.eval_show_count == 2
    assert report.train_shows.isdisjoint(report.eval_shows)

    # Show leakage refused.
    eval_leak_show = [_make_log(99, show_id="show-train-1", episode_id="ep-new-99")]
    with pytest.raises(CausalTasteError, match="Whole-show holdout violated"):
        validate_disjoint_show_split(train, eval_leak_show)

    # Episode leakage refused even with renamed show_id.
    eval_leak_ep = [_make_log(99, show_id="show-eval-99", episode_id="ep-t-0")]
    with pytest.raises(CausalTasteError, match="Episode holdout violated"):
        validate_disjoint_show_split(train, eval_leak_ep)


# ---------------------------------------------------------------------------
# Section 4: Dual-GPU 3 GiB Reserve Scheduler + Release Licence/Asset BOM
# ---------------------------------------------------------------------------


def test_dual_gpu_scheduler_placement_caps_and_cpu_detectors() -> None:
    assert DEFAULT_GPU_RESERVE_MIB == 3072
    devices = [
        GpuDeviceState(device_id=0, total_mib=24576, free_mib=21072, name="RTX 3090 Ti A"),
        GpuDeviceState(device_id=1, total_mib=24576, free_mib=20072, name="RTX 3090 Ti B"),
    ]
    # Usable after 3072 MiB reserve: GPU 0 = 18000 MiB, GPU 1 = 17000 MiB.
    jobs = [
        GpuJobSpec("vad-shot-cpu", "cpu_detector", cap_mib=0, min_required_mib=0),
        GpuJobSpec("asr-omni", "speech", cap_mib=20000, min_required_mib=8000),
        GpuJobSpec("vlm-retrieval", "retrieval", cap_mib=10000, min_required_mib=6000),
        GpuJobSpec(
            "nvenc-render",
            "render",
            cap_mib=4000,
            min_required_mib=2000,
            requires_hw_codec="h264_nvenc",
        ),
    ]
    plan = schedule_gpu_jobs(
        devices,
        jobs,
        reserve_mib=DEFAULT_GPU_RESERVE_MIB,
        available_hw_codecs={"h264_nvenc", "hevc_nvenc"},
    )
    assert plan.wave_count == 1
    assert not plan.serialized
    assert plan.device_usable_mib == {0: 18000, 1: 17000}

    cpu_a = plan.assignment_for("vad-shot-cpu")
    assert cpu_a.device_id is None
    assert cpu_a.allocated_mib == 0

    speech_a = plan.assignment_for("asr-omni")
    assert speech_a.device_id == 0
    # Capped at min(cap_mib=20000, free_mib-reserve=18000) == 18000!
    assert speech_a.allocated_mib == 18000

    ret_a = plan.assignment_for("vlm-retrieval")
    ren_a = plan.assignment_for("nvenc-render")
    assert ret_a.device_id == 1
    assert ret_a.allocated_mib == 10000
    assert ren_a.device_id == 1
    assert ren_a.allocated_mib == 4000


def test_dual_gpu_scheduler_wave_serialization_and_strict_refusals() -> None:
    devices = [
        GpuDeviceState(device_id=0, total_mib=24576, free_mib=15072, name="RTX 3090 Ti A"),
        GpuDeviceState(device_id=1, total_mib=24576, free_mib=15072, name="RTX 3090 Ti B"),
    ]
    # Usable: 12000 MiB each after 3072 MiB reserve.
    jobs = [
        GpuJobSpec("speech-1", "speech", cap_mib=10000, min_required_mib=8000),
        GpuJobSpec("retrieval-1", "retrieval", cap_mib=10000, min_required_mib=8000),
        GpuJobSpec(
            "render-1",
            "render",
            cap_mib=6000,
            min_required_mib=5000,
            requires_hw_codec="h264_nvenc",
        ),
    ]
    plan = schedule_gpu_jobs(devices, jobs, available_hw_codecs={"h264_nvenc"})
    assert plan.serialized is True
    assert plan.wave_count == 2
    assert plan.assignment_for("speech-1").wave == 0
    assert plan.assignment_for("speech-1").device_id == 0
    assert plan.assignment_for("retrieval-1").wave == 0
    assert plan.assignment_for("retrieval-1").device_id == 1
    assert plan.assignment_for("render-1").wave == 1
    assert plan.assignment_for("render-1").device_id == 1
    assert plan.assignment_for("render-1").allocated_mib == 6000

    # Verify per-wave per-device reserve invariant holds strictly.
    for w in range(plan.wave_count):
        for dev in devices:
            used = sum(
                a.allocated_mib
                for a in plan.assignments_for_wave(w)
                if a.device_id == dev.device_id
            )
            assert used <= dev.free_mib - DEFAULT_GPU_RESERVE_MIB

    # Hardware codec unavailable -> strict refusal (zero silent CPU/software fallback).
    with pytest.raises(GpuScheduleError, match="hardware codec"):
        schedule_gpu_jobs(devices, jobs, available_hw_codecs={"hevc_nvenc"})
    with pytest.raises(GpuScheduleError, match="hardware codec"):
        schedule_gpu_jobs(devices, jobs, available_hw_codecs=None)

    # Per-device codec routing: only GPU 0 has h264_nvenc -> render routes to GPU 0.
    per_dev_plan = schedule_gpu_jobs(
        devices,
        [jobs[2]],
        available_hw_codecs={0: {"h264_nvenc"}, 1: set()},
    )
    assert per_dev_plan.assignment_for("render-1").device_id == 0

    # Insufficient VRAM after 3 GiB reserve -> strict refusal.
    tight_devices = [
        GpuDeviceState(device_id=0, total_mib=24576, free_mib=8000, name="Tight GPU"),
    ]
    with pytest.raises(GpuScheduleError, match="requires at least 6000 MiB"):
        schedule_gpu_jobs(
            tight_devices,
            [GpuJobSpec("big-speech", "speech", cap_mib=10000, min_required_mib=6000)],
        )

    # Zero GPUs with GPU job refused; zero GPUs with CPU-only job succeeds.
    with pytest.raises(GpuScheduleError, match="zero GPU devices"):
        schedule_gpu_jobs([], [jobs[0]])
    cpu_only = schedule_gpu_jobs(
        [],
        [GpuJobSpec("silero-vad", "cpu_detector", cap_mib=0, min_required_mib=0)],
    )
    assert cpu_only.assignment_for("silero-vad").device_id is None


def test_release_bom_audit_strict_allowlist_and_studio_vs_redistributed_profiles() -> None:
    assert set(STRICT_ALLOWLIST) == {
        "Apache-2.0",
        "MIT",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "CC-BY-4.0",
    }
    assert set(BOM_CATEGORIES) == {"code", "weights", "fonts", "footage", "music", "codecs"}

    # Clean redistributed-software manifest spanning all 6 categories.
    clean_assets = [
        BomAsset(
            "hawedit-core",
            "1.0.0",
            "code",
            "Apache-2.0",
            _sha("a1"),
            "abc123",
            True,
            "redistributed-software",
        ),
        BomAsset(
            "qwen3-vl",
            "1.0.0",
            "weights",
            "Apache-2.0",
            _sha("a2"),
            "def456",
            True,
            "redistributed-software",
        ),
        BomAsset(
            "cc-font",
            "1.0.0",
            "fonts",
            "CC-BY-4.0",
            _sha("a3"),
            "ghi789",
            True,
            "redistributed-software",
        ),
        BomAsset(
            "studio-broll",
            "1.0.0",
            "footage",
            "CC-BY-4.0",
            _sha("a4"),
            "jkl012",
            True,
            "redistributed-software",
        ),
        BomAsset(
            "intro-bed",
            "1.0.0",
            "music",
            "MIT",
            _sha("a5"),
            "mno345",
            True,
            "redistributed-software",
        ),
        BomAsset(
            "dav1d",
            "1.4.0",
            "codecs",
            "BSD-2-Clause",
            _sha("a6"),
            "pqr678",
            True,
            "redistributed-software",
        ),
    ]
    clean_manifest = ReleaseBomManifest("rel-clean-1", "redistributed-software", clean_assets)
    clean_report = audit_release_bom(clean_manifest, raise_on_blocking=True)
    assert clean_report.strict_allowlist_compliant is True
    assert clean_report.release_allowed is True
    assert clean_report.conflicts == ()
    assert clean_report.categories_present == frozenset(BOM_CATEGORIES)
    assert len(clean_report.manifest_sha256) == 64

    # Policy conflict detection matrix across every known HawEdit boundary asset.
    conflict_assets = [
        BomAsset(
            "klpt", "0.1.7", "code", "CC-BY-SA-4.0", _sha("c1"), "k1", True, "studio-installation"
        ),
        BomAsset(
            "vazirmatn", "33.003", "fonts", "OFL-1.1", _sha("c2"), "k2", True, "studio-installation"
        ),
        BomAsset(
            "ffmpeg",
            "7.1",
            "codecs",
            "LGPL-2.1-or-later",
            _sha("c3"),
            "k3",
            True,
            "studio-installation",
        ),
        BomAsset(
            "ffmpeg-gpl",
            "7.1",
            "codecs",
            "GPL-3.0-only",
            _sha("c4"),
            "k4",
            True,
            "studio-installation",
        ),
        BomAsset(
            "nvidia-nvenc-sdk",
            "12.2",
            "codecs",
            "Proprietary-EULA",
            _sha("c5"),
            "k5",
            True,
            "studio-installation",
        ),
        BomAsset(
            "libvmaf",
            "3.0.0",
            "codecs",
            "BSD-2-Clause-Patent",
            _sha("c6"),
            "k6",
            True,
            "studio-installation",
        ),
        BomAsset(
            "nc-checkpoint",
            "1.0",
            "weights",
            "CC-BY-NC-4.0",
            _sha("c7"),
            "k7",
            True,
            "studio-installation",
        ),
        BomAsset(
            "agpl-tool",
            "2.0",
            "code",
            "AGPL-3.0-or-later",
            _sha("c8"),
            "k8",
            True,
            "studio-installation",
        ),
        BomAsset(
            "unverified-onnx",
            "0.9",
            "weights",
            "MIT",
            _sha("c9"),
            "k9",
            False,
            "studio-installation",
        ),
    ]
    redist_bad = ReleaseBomManifest("rel-bad", "redistributed-software", conflict_assets)
    redist_report = audit_release_bom(redist_bad)
    codes = {c.code for c in redist_report.conflicts}
    assert {
        "share_alike_conflict",
        "ofl_font_obligation",
        "copyleft_conflict",
        "proprietary_eula_conflict",
        "patent_clause_conflict",
        "non_commercial_prohibited",
        "agpl_prohibited",
        "unverified_training_data",
        "studio_asset_in_redistributed_manifest",
    }.issubset(codes)
    assert redist_report.strict_allowlist_compliant is False
    assert redist_report.release_allowed is False
    with pytest.raises(ReleaseBomError, match="blocking conflict"):
        audit_release_bom(redist_bad, raise_on_blocking=True)

    # Studio-installation profile allows documented studio obligations (CC-BY-SA, OFL, LGPL, EULA,
    # BSD-2-Clause-Patent) while STILL hard-rejecting NonCommercial, AGPL, and uncleared ONNX!
    studio_obligations_only = conflict_assets[:6]
    studio_ok_manifest = ReleaseBomManifest(
        "rel-studio-ok", "studio-installation", studio_obligations_only
    )
    studio_ok_report = audit_release_bom(studio_ok_manifest, raise_on_blocking=True)
    assert studio_ok_report.release_allowed is True
    assert studio_ok_report.strict_allowlist_compliant is False
    assert len(studio_ok_report.documented_obligations) == 6
    assert studio_ok_report.blocking_conflicts == ()

    # Adding NonCommercial, AGPL, or uncleared ONNX weights still blocks studio-installation.
    for hard_asset in conflict_assets[6:]:
        studio_bad = ReleaseBomManifest(
            f"rel-studio-bad-{hard_asset.name}",
            "studio-installation",
            [*studio_obligations_only, hard_asset],
        )
        rep = audit_release_bom(studio_bad)
        assert rep.release_allowed is False
        assert any(c.severity == "hard_reject" for c in rep.blocking_conflicts)


# ---------------------------------------------------------------------------
# Section 7: Executable Falsifiable Blind-Evaluation Protocol & Phase 1 Profiler
# ---------------------------------------------------------------------------


def _build_valid_corpus() -> list[CorpusEpisode]:
    episodes: list[CorpusEpisode] = []
    # 30 dev episodes (6 per language), isolated dev shows/hosts.
    for lang_idx, lang in enumerate(CORPUS_LANGUAGES):
        for i in range(6):
            episodes.append(
                CorpusEpisode(
                    episode_id=f"dev-{lang}-{i:02d}",
                    show_id=f"dev-show-{lang}-{i // 2}",
                    host_id=f"dev-host-{lang}-{i // 2}",
                    language=lang,
                    has_code_switching=(i == 0 and lang_idx < 3),
                    split="dev",
                )
            )
    # 120 sealed episodes (24 per language), strictly disjoint sealed shows/hosts.
    for lang_idx, lang in enumerate(CORPUS_LANGUAGES):
        for i in range(24):
            episodes.append(
                CorpusEpisode(
                    episode_id=f"sealed-{lang}-{i:02d}",
                    show_id=f"sealed-show-{lang}-{i // 3}",
                    host_id=f"sealed-host-{lang}-{i // 3}",
                    language=lang,
                    has_code_switching=(i % 6 == 0 and lang_idx < 4),
                    split="sealed",
                )
            )
    return episodes


def test_corpus_split_validation_isolation_and_manifest_hash() -> None:
    corpus = _build_valid_corpus()
    report = validate_corpus_split(
        corpus, expected_dev=30, expected_sealed=120, per_language_sealed=24
    )
    assert report.dev_count == 30
    assert report.sealed_count == 120
    assert all(report.sealed_counts_by_language[lang] == 24 for lang in CORPUS_LANGUAGES)
    assert report.code_switching_dev_count > 0
    assert report.code_switching_sealed_count > 0
    assert len(report.manifest_sha256) == 64

    # Committed manifest SHA-256 verification succeeds on identical corpus and fails on tamper.
    report_again = validate_corpus_split(corpus, expected_manifest_sha256=report.manifest_sha256)
    assert report_again.manifest_sha256 == report.manifest_sha256
    with pytest.raises(BlindEvalError, match="SHA-256 mismatch"):
        validate_corpus_split(corpus, expected_manifest_sha256=_sha("tampered"))

    # Show leakage between dev and sealed refused.
    leaked_show = list(corpus)
    leaked_show[30] = CorpusEpisode(
        episode_id=leaked_show[30].episode_id,
        show_id=leaked_show[0].show_id,
        host_id=leaked_show[30].host_id,
        language=leaked_show[30].language,
        has_code_switching=True,
        split="sealed",
    )
    with pytest.raises(BlindEvalError, match="Whole-show isolation violated"):
        validate_corpus_split(leaked_show)

    # Host leakage between dev and sealed refused.
    leaked_host = list(corpus)
    leaked_host[30] = CorpusEpisode(
        episode_id=leaked_host[30].episode_id,
        show_id=leaked_host[30].show_id,
        host_id=leaked_host[0].host_id,
        language=leaked_host[30].language,
        has_code_switching=True,
        split="sealed",
    )
    with pytest.raises(BlindEvalError, match="Host isolation violated"):
        validate_corpus_split(leaked_host)

    # Unbalanced language stratum refused.
    skewed = list(corpus)
    skewed[30] = CorpusEpisode(
        episode_id=skewed[30].episode_id,
        show_id=skewed[30].show_id,
        host_id=skewed[30].host_id,
        language="kmr",
        has_code_switching=True,
        split="sealed",
    )
    with pytest.raises(BlindEvalError, match="Sealed stratum for language"):
        validate_corpus_split(skewed)

    # Missing code-switching refused.
    no_cs = [
        CorpusEpisode(
            episode_id=e.episode_id,
            show_id=e.show_id,
            host_id=e.host_id,
            language=e.language,
            has_code_switching=False,
            split=e.split,
        )
        for e in corpus
    ]
    with pytest.raises(BlindEvalError, match="code-switching"):
        validate_corpus_split(no_cs)


def test_blind_assignments_balance_no_self_review_and_controls() -> None:
    episodes = [f"ep-{i:03d}" for i in range(20)]
    raters = [f"rater-{i}" for i in range(10)]
    submitters = {ep: f"rater-{idx % 10}" for idx, ep in enumerate(episodes)}

    plan = generate_blind_assignments(
        episodes,
        raters,
        submitter_by_episode=submitters,
        raters_per_episode=5,
        identical_control_rate=0.10,
        seed=17,
    )
    assert plan.total_non_control_count == 100
    assert plan.control_count == 10

    # Zero self-review across both normal and identical-control pairs!
    for a in plan.assignments:
        assert a.rater_id != submitters[a.episode_id]
        if a.is_identical_control:
            assert a.left_system == a.right_system
        else:
            assert a.left_system != a.right_system

    # Every rater is balanced left vs right within +-1.
    for r in raters:
        diff = abs(plan.left_candidate_count_by_rater[r] - plan.right_candidate_count_by_rater[r])
        assert diff <= 1

    # Refuses when excluding submitter leaves too few eligible raters.
    with pytest.raises(BlindEvalError, match="non-submitter raters"):
        generate_blind_assignments(
            ["ep-only"],
            ["r1", "r2", "r3"],
            submitter_by_episode={"ep-only": "r1"},
            raters_per_episode=3,
        )

    # BlindOutcome itself refuses self-review immediately.
    with pytest.raises(BlindEvalError, match="Self-review violation"):
        BlindOutcome(
            episode_id="ep-001",
            show_id="show-1",
            language="ckb",
            rater_id="editor-1",
            submitter_id="editor-1",
            winner="candidate",
        )


def test_holm_bonferroni_exact_step_down() -> None:
    # Example 1: step-down stops at rank 2 (0.03 > 0.05/2 = 0.025) so rank 3 also fails.
    res = holm_bonferroni({"c1": 0.01, "c2": 0.03, "c3": 0.04}, alpha=0.05)
    assert res["c1"].rejected is True
    assert math.isclose(res["c1"].adjusted_p_value, 0.03)
    assert res["c2"].rejected is False
    assert math.isclose(res["c2"].adjusted_p_value, 0.06)
    assert res["c3"].rejected is False
    assert math.isclose(res["c3"].adjusted_p_value, 0.06)

    # Example 2: all rejected when each clears alpha / (m - rank + 1).
    res2 = holm_bonferroni({"a": 0.005, "b": 0.020, "c": 0.045}, alpha=0.05)
    assert all(r.rejected for r in res2.values())
    assert math.isclose(res2["a"].adjusted_p_value, 0.015)
    assert math.isclose(res2["b"].adjusted_p_value, 0.040)
    assert math.isclose(res2["c"].adjusted_p_value, 0.045)


def test_score_blind_evaluation_thresholds_kills_denominator_and_secondary_holm() -> None:
    outcomes: list[BlindOutcome] = []
    # Build 50 primary ratings across 25 shows & all 5 languages:
    # 42 wins, 4 ties, 2 clean losses, 2 failed exports -> total=50 (includes failed exports!).
    # Exact score_0_10 = 10 * (42 + 0.5*4) / 50 = 8.80.
    for i in range(50):
        lang: CorpusLanguage = CORPUS_LANGUAGES[i % 5]
        show = f"show-{i // 2:02d}"
        ep = f"ep-{i // 2:02d}"
        rater = f"rater-{i % 5}"
        failed = i >= 48
        winner: Literal["candidate", "baseline", "tie"] = (
            "candidate" if i < 42 else ("tie" if i < 46 else "baseline")
        )
        # Balanced unblinding guesses (~50% correct -> blinding intact).
        guess: Literal["left", "right"] = "left" if (i % 2 == 0) else "right"
        outcomes.append(
            BlindOutcome(
                episode_id=ep,
                show_id=show,
                language=lang,
                rater_id=rater,
                competitor_id="primary",
                winner="candidate" if failed else winner,  # even if marked candidate, fail -> loss!
                left_system="candidate",
                right_system="baseline",
                failed_export=failed,
                guessed_candidate_side=guess,
            )
        )

    # Add 5 clean identical-output control pairs (all tied -> no bias).
    for c in range(5):
        outcomes.append(
            BlindOutcome(
                episode_id=f"ep-0{c}",
                show_id=f"show-0{c}",
                language="ckb",
                rater_id=f"rater-{c}",
                left_system="candidate",
                right_system="candidate",
                is_identical_control=True,
                control_preferred_side="tie",
            )
        )

    # Add two secondary competitors: comp_strong (clear win) and comp_tie (50/50 parity).
    for i in range(30):
        lang = CORPUS_LANGUAGES[i % 5]
        outcomes.append(
            BlindOutcome(
                episode_id=f"sec-ep-{i:02d}",
                show_id=f"sec-show-{i:02d}",
                language=lang,
                rater_id=f"rater-{i % 5}",
                competitor_id="comp_strong",
                winner="candidate" if i < 27 else "baseline",
            )
        )
        outcomes.append(
            BlindOutcome(
                episode_id=f"sec-ep-{i:02d}",
                show_id=f"sec-show-{i:02d}",
                language=lang,
                rater_id=f"rater-{i % 5}",
                competitor_id="comp_tie",
                winner="candidate" if i % 2 == 0 else "baseline",
            )
        )

    report = score_blind_evaluation(outcomes, primary_threshold=0.65, bootstrap_rounds=800, seed=99)
    assert report.primary.total == 50
    assert report.primary.wins == 42
    assert report.primary.ties == 4
    assert report.primary.failed_or_killed == 2
    assert math.isclose(report.primary.score_0_10, 8.8, rel_tol=1e-9)
    assert report.primary.beats_parity is True
    assert report.primary.meets_strict_superiority is True
    assert report.hard_kill_triggered is False
    assert report.failed_export_count == 2
    assert report.rater_integrity.blinding_compromised is False
    assert report.rater_integrity.control_bias_detected is False
    assert report.rater_integrity.pairwise_agreement_rate is not None
    assert report.rater_integrity.fleiss_kappa is not None
    assert report.overall_passed is True
    assert set(report.per_language.keys()) == set(CORPUS_LANGUAGES)

    # Secondary Holm-Bonferroni: comp_strong significant, comp_tie not significant.
    assert report.secondary_competitors["comp_strong"].holm_significant is True
    assert report.secondary_competitors["comp_tie"].holm_significant is False

    # Parity-beating (ci_low > 0.50) vs strict superiority (ci_low > 0.65) distinction!
    parity_only: list[BlindOutcome] = [
        BlindOutcome(
            episode_id=f"pe-{i:03d}",
            show_id=f"ps-{i:03d}",
            language=CORPUS_LANGUAGES[i % 5],
            rater_id=f"r-{i % 5}",
            winner="candidate" if i < 62 else "baseline",
        )
        for i in range(100)
    ]
    parity_report = score_blind_evaluation(
        parity_only, primary_threshold=0.65, bootstrap_rounds=800, seed=11
    )
    assert parity_report.primary.beats_parity is True
    assert parity_report.primary.meets_strict_superiority is False
    assert parity_report.overall_passed is False

    # Every one of the 6 hard kill criteria forces hard_kill_triggered=True, overall_passed=False,
    # and counts as a 0-credit loss in the primary denominator!
    assert len(KILL_CRITERIA) == 6
    for criterion in sorted(KILL_CRITERIA):
        killed_outcomes = [
            *outcomes[:49],
            BlindOutcome(
                episode_id="ep-kill",
                show_id="show-kill",
                language="ckb",
                rater_id="rater-0",
                winner="candidate",  # overridden to loss by hard kill!
                kill_violations=(criterion,),  # type: ignore[arg-type]
            ),
        ]
        k_rep = score_blind_evaluation(killed_outcomes, bootstrap_rounds=200, seed=5)
        assert k_rep.hard_kill_triggered is True
        assert k_rep.kill_violation_counts[criterion] == 1
        assert k_rep.overall_passed is False

    # Unblinding compromise check: 100% accurate side guesses triggers blinding_compromised.
    unblinded = [
        BlindOutcome(
            episode_id=f"ub-{i}",
            show_id=f"ubs-{i}",
            language="ckb",
            rater_id="r1",
            winner="candidate",
            left_system="candidate",
            right_system="baseline",
            guessed_candidate_side="left",
        )
        for i in range(20)
    ]
    ub_integrity = check_rater_integrity(unblinded)
    assert ub_integrity.unblinding_guess_rate == 1.0
    assert ub_integrity.blinding_compromised is True
    ub_report = score_blind_evaluation(unblinded, bootstrap_rounds=200, seed=1)
    assert ub_report.overall_passed is False

    # Unknown kill criterion rejected immediately.
    bad_kill: KillCriterion = "invented_words"
    assert bad_kill in KILL_CRITERIA
    with pytest.raises(BlindEvalError, match="Unknown kill criterion"):
        BlindOutcome(
            episode_id="e1",
            show_id="s1",
            language="ckb",
            rater_id="r1",
            kill_violations=("not_a_real_kill",),  # type: ignore[arg-type]
        )


def test_phase1_profiler_harness_lcb_and_bit_exact_parity(tmp_path: Path) -> None:
    harness = Phase1ProfilerHarness()

    # Run real callable trials against a fixed input file and verify SHA-256 + failure capture.
    sample_file = tmp_path / "fixture.bin"
    sample_file.write_bytes(b"sorani-kurdish-media-fixture")
    rec_ok = harness.run_trial("live_base", "case-file", sample_file, lambda b: b[::-1])
    assert not rec_ok.failed
    assert rec_ok.input_sha256 == hashlib.sha256(b"sorani-kurdish-media-fixture").hexdigest()
    assert rec_ok.output_sha256 == hashlib.sha256(b"sorani-kurdish-media-fixture"[::-1]).hexdigest()

    def _boom(_b: bytes) -> bytes:
        raise ValueError("simulated codec crash")

    rec_fail = harness.run_trial("live_fail", "case-file", sample_file, _boom)
    assert rec_fail.failed is True
    assert rec_fail.output_sha256 is None
    assert "simulated codec crash" in rec_fail.error_message
    assert harness.summarize("live_fail").failure_count == 1

    # Paired held-out speedup comparison with bit-exact parity -> ACCEPTED.
    for i in range(20):
        cid = f"clip-{i:02d}"
        in_sha = _sha(f"in-{cid}")
        out_sha = _sha(f"out-{cid}")
        base_wall = 100.0 + i * 2.0
        cand_wall = base_wall * 0.72  # consistent 28% speedup
        harness.record_trial(
            "baseline",
            ProfileTrialRecord(cid, in_sha, out_sha, wall_ms=base_wall, cpu_ms=base_wall * 0.8),
        )
        harness.record_trial(
            "fast_exact",
            ProfileTrialRecord(cid, in_sha, out_sha, wall_ms=cand_wall, cpu_ms=cand_wall * 0.8),
        )
        # Noisy candidate with zero net speedup (LCB <= 0).
        noisy_wall = base_wall * (0.95 if i % 2 == 0 else 1.08)
        harness.record_trial(
            "noisy_same",
            ProfileTrialRecord(cid, in_sha, out_sha, wall_ms=noisy_wall, cpu_ms=noisy_wall * 0.8),
        )
        # Fast candidate that breaks bit-exact parity on one clip!
        bad_out = _sha("corrupted-output") if i == 7 else out_sha
        harness.record_trial(
            "fast_nonexact",
            ProfileTrialRecord(
                cid, in_sha, bad_out, wall_ms=base_wall * 0.5, cpu_ms=base_wall * 0.4
            ),
        )

    base_sum = harness.summarize("baseline")
    assert base_sum.trial_count == 20
    assert base_sum.failure_count == 0
    assert base_sum.p95_wall_ms >= base_sum.p50_wall_ms

    ok_cmp = harness.compare_speedup(
        "baseline", "fast_exact", bootstrap_rounds=600, seed=3, strict=True
    )
    assert ok_cmp.accepted is True
    assert ok_cmp.bit_exact_parity is True
    assert ok_cmp.speedup_lcb_95 > 0.20

    # Non-positive LCB rejected.
    noisy_cmp = harness.compare_speedup("baseline", "noisy_same", bootstrap_rounds=600, seed=3)
    assert noisy_cmp.speedup_lcb_95 <= 0.0
    assert noisy_cmp.accepted is False
    with pytest.raises(BlindEvalError, match="speedup_lcb_95"):
        harness.compare_speedup("baseline", "noisy_same", bootstrap_rounds=600, seed=3, strict=True)

    # Bit-exact parity violation rejected even with 50% speedup!
    parity_cmp = harness.compare_speedup("baseline", "fast_nonexact", bootstrap_rounds=600, seed=3)
    assert parity_cmp.speedup_lcb_95 > 0.40
    assert parity_cmp.bit_exact_parity is False
    assert parity_cmp.parity_mismatches == ("clip-07",)
    assert parity_cmp.accepted is False
    with pytest.raises(BlindEvalError, match="output parity mismatch"):
        harness.compare_speedup(
            "baseline", "fast_nonexact", bootstrap_rounds=600, seed=3, strict=True
        )

    # Input SHA-256 drift between baseline and candidate fails closed.
    drift_harness = Phase1ProfilerHarness()
    drift_harness.record_trial(
        "b", ProfileTrialRecord("c1", _sha("in-v1"), _sha("out-v1"), wall_ms=50.0, cpu_ms=40.0)
    )
    drift_harness.record_trial(
        "c", ProfileTrialRecord("c1", _sha("in-v2"), _sha("out-v1"), wall_ms=25.0, cpu_ms=20.0)
    )
    with pytest.raises(BlindEvalError, match="Fixed-input SHA-256 mismatch"):
        drift_harness.compare_speedup("b", "c")


def test_causal_taste_additional_policy_specs_and_ballot_splits() -> None:
    logs = [
        _make_log(i, chosen=("arm_a" if i % 2 == 0 else "arm_b"), outcome=0.6) for i in range(40)
    ]
    seq_pi = [{"arm_a": 0.6, "arm_b": 0.4} for _ in logs]
    map_pi = {log.plan_hash: {"arm_a": 0.6, "arm_b": 0.4} for log in logs}
    seq_q = [{"arm_a": 0.6, "arm_b": 0.6} for _ in logs]
    map_q = {log.plan_hash: {"arm_a": 0.6, "arm_b": 0.6} for log in logs}

    r_seq = evaluate_policy_doubly_robust(logs, seq_pi, seq_q, min_ess=10.0, bootstrap_rounds=100)
    r_map = evaluate_policy_doubly_robust(logs, map_pi, map_q, min_ess=10.0, bootstrap_rounds=100)
    assert math.isclose(r_seq.dr_estimate, r_map.dr_estimate, rel_tol=1e-9)

    r_custom_base = evaluate_policy_doubly_robust(
        logs,
        seq_pi,
        seq_q,
        min_ess=10.0,
        bootstrap_rounds=100,
        ablate_learned_term=True,
        baseline_policy_probs={"arm_a": 0.25, "arm_b": 0.75},
    )
    assert r_custom_base.ablated_learned_term is True

    split_str = validate_disjoint_show_split(["show-a", "show-b"], ["show-c"])
    assert split_str.train_show_count == 2
    assert split_str.eval_show_count == 1

    b_train = [
        PairwiseBallot("b1", "ep1", "s1", "r1", {"x": 1.0}, {"x": 0.0}, "a"),
        PairwiseBallot("b2", "ep2", "s2", "r1", {"x": 0.0}, {"x": 1.0}, "b"),
    ]
    b_eval = [PairwiseBallot("b3", "ep3", "s3", "r1", {"x": 1.0}, {"x": 0.0}, "a")]
    assert validate_disjoint_show_split(b_train, b_eval).eval_show_count == 1

    model = fit_pairwise_preference_model(b_train, l2_reg=1.0)
    with pytest.raises(CausalTasteError, match="Missing required features"):
        model.score_arm({"wrong_key": 1.0})
    with pytest.raises(CausalTasteError, match="All candidate arms"):
        model.softmax_policy({"a": {"x": 1.0}}, vetoed_arms={"a"})


def test_gpu_scheduler_and_bom_additional_edge_cases() -> None:
    # cpu_detector requesting VRAM or hw codec refused.
    with pytest.raises(GpuScheduleError, match="min_required_mib == 0"):
        GpuJobSpec("bad-cpu", "cpu_detector", cap_mib=0, min_required_mib=512)
    with pytest.raises(GpuScheduleError, match="cannot require GPU hardware codec"):
        GpuJobSpec(
            "bad-cpu-codec",
            "cpu_detector",
            cap_mib=0,
            min_required_mib=0,
            requires_hw_codec="h264_nvenc",
        )

    devices = [
        GpuDeviceState(0, 24576, 18000, "GPU0"),
        GpuDeviceState(1, 24576, 18000, "GPU1"),
    ]
    # Preferred device routing honored; nonexistent preferred device refused.
    pref_job = GpuJobSpec(
        "speech-on-1", "speech", cap_mib=8000, min_required_mib=4000, preferred_device_id=1
    )
    plan = schedule_gpu_jobs(devices, [pref_job])
    assert plan.assignment_for("speech-on-1").device_id == 1

    bad_pref = GpuJobSpec(
        "speech-on-9", "speech", cap_mib=8000, min_required_mib=4000, preferred_device_id=9
    )
    with pytest.raises(GpuScheduleError, match="preferred_device_id=9"):
        schedule_gpu_jobs(devices, [bad_pref])

    # Studio manifest STILL blocks a non-allowlist asset mistakenly tagged redistributed-software!
    mismatched_asset = BomAsset(
        "klpt", "0.1.7", "code", "CC-BY-SA-4.0", _sha("klpt"), "c1", True, "redistributed-software"
    )
    studio_m = ReleaseBomManifest("studio-bad-tag", "studio-installation", [mismatched_asset])
    rep = audit_release_bom(studio_m)
    assert rep.release_allowed is False
    assert len(rep.blocking_conflicts) == 1

    # Invalid SHA-256 and duplicate BOM assets refused.
    with pytest.raises(ReleaseBomError, match="64-hex SHA-256"):
        BomAsset("bad", "1.0", "code", "MIT", "not-a-sha", "c1", True, "redistributed-software")
    good = BomAsset("ok", "1.0", "code", "MIT", _sha("ok"), "c1", True, "redistributed-software")
    with pytest.raises(ReleaseBomError, match="Duplicate BOM asset"):
        ReleaseBomManifest("dup", "redistributed-software", [good, good])


def test_blind_eval_control_bias_episode_cluster_and_profiler_failure_rejection() -> None:
    # Control pairs showing severe left-side bias trigger control_bias_detected, yet stay
    # strictly outside the A/B denominator!
    outcomes: list[BlindOutcome] = [
        BlindOutcome(
            episode_id=f"ep-{i}",
            show_id=f"show-{i // 2}",
            language=CORPUS_LANGUAGES[i % 5],
            rater_id=f"r-{i % 3}",
            winner="candidate",
        )
        for i in range(10)
    ]
    for c in range(4):
        outcomes.append(
            BlindOutcome(
                episode_id=f"ep-{c}",
                show_id=f"show-{c // 2}",
                language="ckb",
                rater_id="r-0",
                left_system="candidate",
                right_system="candidate",
                is_identical_control=True,
                control_preferred_side="left",  # 100% position bias on identical output!
            )
        )
    rep_ep = score_blind_evaluation(outcomes, cluster_by="episode", bootstrap_rounds=200, seed=1)
    assert rep_ep.primary.total == 10  # 4 controls excluded from A/B denominator
    assert rep_ep.cluster_by == "episode"
    assert rep_ep.rater_integrity.control_count == 4
    assert rep_ep.rater_integrity.control_non_tie_rate == 1.0
    assert rep_ep.rater_integrity.control_bias_detected is True

    # Profiler rejects candidate with a failure trial even when passing trials were faster.
    harness = Phase1ProfilerHarness()
    in_sha = _sha("fixed-in")
    out_sha = _sha("fixed-out")
    harness.record_trial(
        "base", ProfileTrialRecord("c1", in_sha, out_sha, wall_ms=100.0, cpu_ms=80.0)
    )
    harness.record_trial(
        "cand_fail",
        ProfileTrialRecord(
            "c1", in_sha, None, wall_ms=10.0, cpu_ms=5.0, failed=True, error_message="oom"
        ),
    )
    cmp_fail = harness.compare_speedup("base", "cand_fail", bootstrap_rounds=100, seed=0)
    assert cmp_fail.accepted is False
    assert cmp_fail.candidate_summary.failure_count == 1
    with pytest.raises(BlindEvalError, match="failures"):
        harness.compare_speedup("base", "cand_fail", bootstrap_rounds=100, seed=0, strict=True)

    # Mismatched case_id sets refused.
    harness.record_trial(
        "cand_mismatch", ProfileTrialRecord("c2", in_sha, out_sha, wall_ms=50.0, cpu_ms=40.0)
    )
    with pytest.raises(BlindEvalError, match="Paired case mismatch"):
        harness.compare_speedup("base", "cand_mismatch")


# ---------------------------------------------------------------------------
# Adversarial Audit Regression Tests (Board #234 Findings 1-7)
# ---------------------------------------------------------------------------


def test_causal_taste_audit_regressions_single_cluster_dups_digest_and_nan() -> None:
    from hawedit.causal_taste import _compute_policy_digest

    # Finding 1: single-cluster DR bootstrap refuses degenerate zero-width CI.
    single_show_logs = [_make_log(i, show_id="ONLY_SHOW") for i in range(30)]
    with pytest.raises(CausalTasteError, match="at least 2 distinct 'show' clusters"):
        evaluate_policy_doubly_robust(
            single_show_logs,
            {"arm_a": 0.5, "arm_b": 0.5},
            {"arm_a": 0.7, "arm_b": 0.7},
            min_ess=10.0,
        )

    # Finding 2: duplicate ballot_id refused (including across whitespace).
    b1 = PairwiseBallot("SAME_ID", "ep1", "s1", "r1", {"x": 1.0}, {"x": 0.0}, "a")
    b2 = PairwiseBallot("SAME_ID ", "ep2", "s2", "r2", {"x": 0.0}, {"x": 1.0}, "b")
    with pytest.raises(CausalTasteError, match="Duplicate ballot_id"):
        fit_pairwise_preference_model([b1, b2])

    # Finding 3a: signed zero (-0.0 vs +0.0) produces identical policy_digest.
    d_neg = _compute_policy_digest(
        parent_policy_digest="root",
        feature_weights={"x": -1e-13},
        show_intercepts={"s1": -1e-13},
        rater_intercepts={"r1": -0.0},
        l2_reg=1.0,
    )
    d_pos = _compute_policy_digest(
        parent_policy_digest="root",
        feature_weights={"x": 1e-13},
        show_intercepts={"s1": 1e-13},
        rater_intercepts={"r1": 0.0},
        l2_reg=1.0,
    )
    assert d_neg == d_pos

    # Finding 3b: ballot order invariance of policy_digest.
    ballots = [
        PairwiseBallot("b1", "ep1", "s1", "r1", {"x": 1.0, "y": 0.2}, {"x": 0.0, "y": 0.8}, "a"),
        PairwiseBallot("b2", "ep2", "s2", "r2", {"x": 0.1, "y": 0.9}, {"x": 0.9, "y": 0.1}, "b"),
        PairwiseBallot("b3", "ep3", "s1", "r2", {"x": 0.6, "y": 0.4}, {"x": 0.5, "y": 0.5}, "tie"),
    ]
    m_fwd = fit_pairwise_preference_model(ballots)
    m_rev = fit_pairwise_preference_model(list(reversed(ballots)))
    assert m_fwd.policy_digest == m_rev.policy_digest

    # Finding 3c: ablate_learned_term=True still rejects NaN / Inf features.
    with pytest.raises(CausalTasteError, match="finite"):
        m_fwd.score_arm({"x": float("nan"), "y": 0.5}, ablate_learned_term=True)
    with pytest.raises(CausalTasteError, match="finite"):
        m_fwd.score_arm({"x": float("inf"), "y": 0.5}, ablate_learned_term=True)


def test_gpu_scheduler_and_bom_audit_regressions_variants_and_bare_str_codecs() -> None:
    # Finding 4a: AGPL and NonCommercial variants hard-rejected even in studio-installation!
    hard_reject_cases = [
        ("AGPLv3", "agpl_prohibited"),
        ("(AGPL-3.0-only)", "agpl_prohibited"),
        ("GNU AGPL v3", "agpl_prohibited"),
        ("CC-BY-NC4.0", "non_commercial_prohibited"),
        ("Non.Commercial", "non_commercial_prohibited"),
        ("Non-Commercial", "non_commercial_prohibited"),
    ]
    for spdx, expected_code in hard_reject_cases:
        manifest = ReleaseBomManifest(
            "rel-studio",
            "studio-installation",
            [BomAsset("pkg", "1.0", "code", spdx, _sha(spdx), "c1", True, "studio-installation")],
        )
        rep = audit_release_bom(manifest)
        assert rep.release_allowed is False, f"Expected hard reject for {spdx!r}"
        assert {c.code for c in rep.blocking_conflicts} == {expected_code}
        assert all(c.severity == "hard_reject" for c in rep.blocking_conflicts)

    # Finding 4b: specific conflict codes for GPLv3, LGPLv2.1, SIL-OFL-1.1, CC BY-SA 4.0.
    specific_cases = [
        ("GPLv3", "copyleft_conflict"),
        ("LGPLv2.1", "copyleft_conflict"),
        ("SIL-OFL-1.1", "ofl_font_obligation"),
        ("CC BY-SA 4.0", "share_alike_conflict"),
    ]
    for spdx, expected_code in specific_cases:
        manifest = ReleaseBomManifest(
            "rel-redist",
            "redistributed-software",
            [
                BomAsset(
                    "pkg", "1.0", "code", spdx, _sha(spdx), "c1", True, "redistributed-software"
                )
            ],
        )
        rep = audit_release_bom(manifest)
        assert rep.release_allowed is False
        assert {c.code for c in rep.conflicts} == {expected_code}

    # Finding 4c: bare str / bytes rejected for available_hw_codecs (global or per-device).
    devs = [GpuDeviceState(0, 24576, 20000, "GPU0")]
    job = GpuJobSpec("ren", "render", 4000, 2000, requires_hw_codec="h264_nvenc")
    with pytest.raises(GpuScheduleError, match="not bare str"):
        schedule_gpu_jobs(devs, [job], available_hw_codecs="h264_nvenc")
    with pytest.raises(GpuScheduleError, match="not bare str"):
        schedule_gpu_jobs(devs, [job], available_hw_codecs={0: "h264_nvenc"})


def test_blind_eval_audit_regressions_overflow_clusters_whitespace_and_consistency() -> None:
    from hawedit.blind_eval_protocol import _binomial_upper_tail_half

    # Finding 5: _binomial_upper_tail_half works cleanly for n >= 1024 without OverflowError.
    p_1200 = _binomial_upper_tail_half(650, 1200)
    assert 0.0 < p_1200 < 0.01
    assert math.isclose(_binomial_upper_tail_half(600, 1200), 0.5115, abs_tol=0.01)
    assert _binomial_upper_tail_half(0, 2000) == 1.0
    assert _binomial_upper_tail_half(2001, 2000) == 0.0

    # Finding 6a: single-cluster blind eval refuses degenerate zero-width CI.
    only_show_outcomes = [
        BlindOutcome(
            episode_id=f"ep-{i}",
            show_id="ONLY_SHOW",
            language="ckb",
            rater_id=f"r-{i % 5}",
            winner="candidate" if i < 14 else "baseline",
        )
        for i in range(20)
    ]
    with pytest.raises(BlindEvalError, match="at least 2 distinct 'show' clusters"):
        score_blind_evaluation(only_show_outcomes, cluster_by="show")

    # Finding 6b: single-case Phase 1 profiler refuses accepted=True.
    harness = Phase1ProfilerHarness()
    in_s, out_s = _sha("single-in"), _sha("single-out")
    harness.record_trial("b", ProfileTrialRecord("c1", in_s, out_s, wall_ms=100.0, cpu_ms=80.0))
    harness.record_trial("c", ProfileTrialRecord("c1", in_s, out_s, wall_ms=99.9, cpu_ms=79.9))
    rep_one = harness.compare_speedup("b", "c", bootstrap_rounds=200, seed=0)
    assert rep_one.paired_case_count == 1
    assert rep_one.accepted is False
    with pytest.raises(BlindEvalError, match="insufficient paired cases"):
        harness.compare_speedup("b", "c", bootstrap_rounds=200, seed=0, strict=True)

    # Finding 7a: whitespace isolation bypass in validate_corpus_split refused.
    corpus = _build_valid_corpus()
    ws_show_leak = list(corpus)
    ws_show_leak[30] = CorpusEpisode(
        episode_id=ws_show_leak[30].episode_id,
        show_id=f"{ws_show_leak[0].show_id} ",
        host_id=ws_show_leak[30].host_id,
        language=ws_show_leak[30].language,
        has_code_switching=True,
        split="sealed",
    )
    with pytest.raises(BlindEvalError, match="Whole-show isolation violated"):
        validate_corpus_split(ws_show_leak)

    ws_host_leak = list(corpus)
    ws_host_leak[30] = CorpusEpisode(
        episode_id=ws_host_leak[30].episode_id,
        show_id=ws_host_leak[30].show_id,
        host_id=f" {ws_host_leak[0].host_id} ",
        language=ws_host_leak[30].language,
        has_code_switching=True,
        split="sealed",
    )
    with pytest.raises(BlindEvalError, match="Host isolation violated"):
        validate_corpus_split(ws_host_leak)

    # Whitespace self-review refused.
    with pytest.raises(BlindEvalError, match="Self-review violation"):
        BlindOutcome("ep1", "s1", "ckb", "rater-1", submitter_id="rater-1 ")

    # Finding 7b: inconsistent is_identical_control vs left_system/right_system refused.
    with pytest.raises(BlindEvalError, match="Inconsistent control flag"):
        BlindOutcome(
            episode_id="ep1",
            show_id="s1",
            language="ckb",
            rater_id="r1",
            left_system="candidate",
            right_system="candidate",
            is_identical_control=False,
        )
    with pytest.raises(BlindEvalError, match="Inconsistent control flag"):
        BlindOutcome(
            episode_id="ep1",
            show_id="s1",
            language="ckb",
            rater_id="r1",
            left_system="candidate",
            right_system="baseline",
            is_identical_control=True,
        )


# ---------------------------------------------------------------------------
# Deep Math & Fuzz Audit Regression Tests (Board #271 #2, #7, #8, #9, #11, #20, #21, #26)
# ---------------------------------------------------------------------------


def test_causal_taste_ess_overflow_guard_irls_hardening_and_softmax_stability() -> None:
    # #271 #2 (CRITICAL): tiny propensities (1e-200) must NOT overflow iw_weights^2 to inf/inf=NaN
    # bypassing the min_ess fail-stop guard!
    extreme_logs = [
        EditorialExposureLog(
            plan_hash=f"ext-{i}",
            chosen_arm_id="a",
            feasible_arm_ids=("a", "b"),
            propensities={"a": 1e-200, "b": 1.0},
            episode_id=f"ep-{i}",
            show_id=f"sh-{i}",
            channel_id="ch",
            language="ckb",
            dialect="sorani",
            brief_id="br",
            duration_ms=30_000,
            traffic_source="feed",
            outcome_value=0.75,
            telemetry_unit="completion",
        )
        for i in range(4)
    ]
    with pytest.raises(CausalTasteError, match=r"Effective sample size ESS=4\.0000"):
        evaluate_policy_doubly_robust(
            extreme_logs,
            {"a": 1.0, "b": 0.0},
            {"a": 0.5, "b": 0.5},
            min_propensity=1e-250,
            min_ess=20.0,
        )

    # #271 #7 (HIGH): Bradley-Terry IRLS must never raise raw LinAlgError on large collinear
    # features (f2 = 2*f1 at mag=1e8) and must never falsely report converged=True while gradient
    # is huge (mag=1e12).
    collinear_ballots = [
        PairwiseBallot(
            ballot_id=f"col-{i}",
            episode_id=f"ep-{i}",
            show_id=f"s-{i % 2}",
            rater_id=f"r-{i % 2}",
            arm_a_features={"f1": float(1e8 * (i + 1)), "f2": float(2e8 * (i + 1))},
            arm_b_features={"f1": 0.0, "f2": 0.0},
            winner="a" if i % 2 == 0 else "b",
        )
        for i in range(6)
    ]
    m_col = fit_pairwise_preference_model(collinear_ballots, l2_reg=1.0)
    assert m_col.converged is True
    assert all(math.isfinite(w) for w in m_col.feature_weights.values())
    assert math.isfinite(m_col.log_loss)

    huge_ballots = [
        PairwiseBallot(
            ballot_id=f"huge-{i}",
            episode_id=f"hep-{i}",
            show_id=f"hs-{i % 2}",
            rater_id="hr-0",
            arm_a_features={"x": 1e12, "y": 2e12},
            arm_b_features={"x": 0.0, "y": 0.0},
            winner="a" if i < 2 else "b",
        )
        for i in range(3)
    ]
    # Capped at max_iter=1 (before gradient convergence), MUST report converged=False!
    m_huge_iter1 = fit_pairwise_preference_model(huge_ballots, l2_reg=1.0, max_iter=1)
    assert m_huge_iter1.converged is False

    m_huge = fit_pairwise_preference_model(huge_ballots, l2_reg=1.0, max_iter=100)
    assert m_huge.converged is True
    assert all(math.isfinite(w) for w in m_huge.feature_weights.values())
    # Verify exact scaled gradient norm is <= 1e-9 (zero false convergence!).
    grad_x = 0.0
    for b in huge_ballots:
        dx = b.arm_a_features["x"] - b.arm_b_features["x"]
        dy = b.arm_a_features["y"] - b.arm_b_features["y"]
        eta = (
            m_huge.feature_weights["x"] * dx
            + m_huge.feature_weights["y"] * dy
            + m_huge.show_intercepts[b.show_id]
            + m_huge.rater_intercepts[b.rater_id]
        )
        y = 1.0 if b.winner == "a" else 0.0
        grad_x += (dx / 1e12) * (1.0 / (1.0 + math.exp(-max(-500.0, min(500.0, eta)))) - y)
    grad_x += (1.0 / 1e12) * m_huge.feature_weights["x"]
    assert abs(grad_x) <= 1e-9

    # #271 #8 (HIGH): softmax_policy must never return NaN on extreme scores / tiny temperature.
    m_base = fit_pairwise_preference_model(
        [
            PairwiseBallot(
                "sb1", "e1", "s1", "r1", {"x": 1.0, "y": 1.0}, {"x": 0.0, "y": 0.0}, "a"
            ),
            PairwiseBallot(
                "sb2", "e2", "s2", "r1", {"x": 0.0, "y": 0.0}, {"x": 1.0, "y": 1.0}, "b"
            ),
        ],
        l2_reg=1.0,
    )
    probs = m_base.softmax_policy(
        {"a": {"x": 1e100, "y": 1e100}, "b": {"x": 0.0, "y": 0.0}},
        temperature=1e-250,
    )
    assert all(math.isfinite(p) for p in probs.values())
    assert probs["a"] == pytest.approx(1.0)
    assert probs["b"] == pytest.approx(0.0)
    assert math.isclose(sum(probs.values()), 1.0)


def test_gpu_scheduler_spdx_expressions_cpu_detector_guards_and_bom_strip() -> None:
    # #271 #11 (HIGH): SPDX OR/AND + parentheses + case-insensitive matching.
    allow_cases = [
        "MIT OR AGPL-3.0-only",
        "MIT OR Apache-2.0",
        "Apache-2.0 AND MIT",
        "mit",
        "APACHE-2.0",
        "(MIT OR AGPL-3.0-only) AND Apache-2.0",
        "(MIT AND AGPL-3.0-only) OR BSD-3-Clause",
        "MIT OR (Apache-2.0 AND CC-BY-NC-4.0)",
    ]
    for expr in allow_cases:
        m = ReleaseBomManifest(
            "rel-spdx-ok",
            "redistributed-software",
            [
                BomAsset(
                    "pkg", "1.0", "code", expr, _sha(expr), "c1", True, "redistributed-software"
                )
            ],
        )
        rep = audit_release_bom(m, raise_on_blocking=True)
        assert rep.strict_allowlist_compliant is True, f"Expected allowlisted for {expr!r}"
        assert rep.release_allowed is True
        assert rep.conflicts == ()

    hard_reject_exprs = [
        ("MIT AND AGPL-3.0-only", "agpl_prohibited"),
        ("Apache-2.0 AND CC-BY-NC-4.0", "non_commercial_prohibited"),
        ("AGPL-3.0-only OR CC-BY-NC-4.0", "agpl_prohibited"),
        ("MIT AND (AGPL-3.0-only OR CC-BY-NC-4.0)", "agpl_prohibited"),
        ("NonCommercial", "non_commercial_prohibited"),
        ("AGPL-3.0-only", "agpl_prohibited"),
    ]
    for expr, expected_code in hard_reject_exprs:
        for profile in ("redistributed-software", "studio-installation"):
            m = ReleaseBomManifest(
                "rel-spdx-rej",
                profile,
                [BomAsset("pkg", "1.0", "code", expr, _sha(expr), "c1", True, profile)],
            )
            rep = audit_release_bom(m)
            assert rep.release_allowed is False, f"Expected hard reject for {expr!r} in {profile}"
            assert {c.code for c in rep.blocking_conflicts} == {expected_code}
            assert all(c.severity == "hard_reject" for c in rep.blocking_conflicts)

    # #271 #26 (LOW): cpu_detector rejects non-zero cap_mib and preferred_device_id;
    # BomAsset strips name/version before duplicate detection.
    with pytest.raises(GpuScheduleError, match="cap_mib == 0"):
        GpuJobSpec("bad-cpu-cap", "cpu_detector", cap_mib=1024, min_required_mib=0)
    with pytest.raises(GpuScheduleError, match="preferred_device_id"):
        GpuJobSpec(
            "bad-cpu-pref", "cpu_detector", cap_mib=0, min_required_mib=0, preferred_device_id=9
        )

    a1 = BomAsset(
        "ffmpeg", "7.1", "codecs", "MIT", _sha("f1"), "c1", True, "redistributed-software"
    )
    a2 = BomAsset(
        " ffmpeg ", " 7.1 ", "codecs", "MIT", _sha("f2"), "c2", True, "redistributed-software"
    )
    assert a2.name == "ffmpeg" and a2.version == "7.1"
    with pytest.raises(ReleaseBomError, match="Duplicate BOM asset"):
        ReleaseBomManifest("rel-dup-ws", "redistributed-software", [a1, a2])


def test_blind_eval_control_bias_gate_single_cluster_stratum_and_holm_precision() -> None:
    # #271 #9 (HIGH): overall_passed MUST be False when control_bias_detected is True, even if
    # primary candidate wins 20/20 trials cleanly!
    outcomes: list[BlindOutcome] = [
        BlindOutcome(
            episode_id=f"ep-{i}",
            show_id=f"show-{i}",
            language="ckb",
            rater_id=f"r-{i % 5}",
            winner="candidate",
        )
        for i in range(20)
    ]
    for c in range(10):
        outcomes.append(
            BlindOutcome(
                episode_id=f"ep-{c}",
                show_id=f"show-{c}",
                language="ckb",
                rater_id=f"r-{c % 5}",
                left_system="candidate",
                right_system="candidate",
                is_identical_control=True,
                control_preferred_side="left",
            )
        )
    rep_bias = score_blind_evaluation(outcomes, bootstrap_rounds=200, seed=7)
    assert rep_bias.primary.meets_strict_superiority is True
    assert rep_bias.rater_integrity.control_bias_detected is True
    assert rep_bias.overall_passed is False

    # #271 #20 (MEDIUM): valid >=2-show overall corpus where each language stratum has only 1 show
    # must NOT crash; instead report ci_low=None, ci_high=None, insufficient_clusters=True.
    two_show_mixed = [
        BlindOutcome("ep-ckb-1", "sh_0", "ckb", "r1", winner="candidate"),
        BlindOutcome("ep-ckb-2", "sh_0", "ckb", "r2", winner="candidate"),
        BlindOutcome("ep-en-1", "sh_1", "en", "r1", winner="candidate"),
        BlindOutcome("ep-en-2", "sh_1", "en", "r2", winner="baseline"),
    ]
    rep_mixed = score_blind_evaluation(
        two_show_mixed, cluster_by="show", bootstrap_rounds=200, seed=3
    )
    assert rep_mixed.primary.total == 4
    assert set(rep_mixed.per_language.keys()) == {"ckb", "en"}
    for lang in ("ckb", "en"):
        iv = rep_mixed.per_language[lang]
        assert iv.ci_low is None
        assert iv.ci_high is None
        assert iv.insufficient_clusters is True
        assert iv.beats_parity is False
        assert iv.meets_strict_superiority is False

    # #271 #21 (MEDIUM): holm_bonferroni `rejected` MUST ALWAYS equal `adjusted_p_value <= alpha`
    # even at float boundary m=11, alpha=0.05, raw_p=0.05/11.
    alpha = 0.05
    boundary_p = {f"h{i}": alpha / 11 for i in range(11)}
    hb = holm_bonferroni(boundary_p, alpha=alpha)
    for res in hb.values():
        assert res.rejected == (res.adjusted_p_value <= alpha)
