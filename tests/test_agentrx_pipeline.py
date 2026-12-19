"""Offline tests for AgentRx A/B diagnosis pipeline, short debug traces, and M6 paired scorer."""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentlens.diagnosis.constraints import (
    ConstraintSpec,
    ConstraintSynthesisResult,
    ViolationEvidence,
    synthesize_and_check_constraints,
)
from agentlens.diagnosis.judge import PredictionRecord, build_judge_prompts, run_judge
from agentlens.diagnosis.pipeline import (
    build_debug_short_trajectories,
    run_ab_batch,
    write_ab_input_diff,
)
from agentlens.evaluation.agentrx_labels import AgentRxLabel
from agentlens.evaluation.agentrx_scorer import (
    compare_ab_round,
    load_predictions_jsonl,
    score_round,
    summarize_multi_round,
)


class _ScriptedInvoker:
    """Deterministic stub responding by purpose + trajectory_id substring in user_prompt."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def invoke_structured(
        self,
        *,
        purpose: str,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        schema,
    ):
        del prompt_version, system_prompt
        self.calls.append((purpose, user_prompt))
        payload = self._handler(purpose, user_prompt, schema)
        parsed = schema.model_validate(payload) if payload is not None else None
        return SimpleNamespace(parsed=parsed)


def test_group_a_cannot_receive_violations_and_b_preserves_identical_prefix(tmp_path):
    t1, _, _ = build_debug_short_trajectories()
    vio = ConstraintSynthesisResult(
        trajectory_id=t1.trajectory_id,
        prompt_version="v1",
        constraints=(
            ConstraintSpec(
                constraint_id="C1",
                scope="dynamic",
                applies_when="After query_revenue returns JSON",
                assertion="Reported revenue must match tool output 1250000",
            ),
        ),
        violations=(
            ViolationEvidence(
                constraint_id="C0",
                step=2,
                evidence_id="event-2",
                lifecycle="recovered",
                recovered_by_step=4,
                summary="Initial timeout recovered on retry.",
            ),
            ViolationEvidence(
                constraint_id="C1",
                step=5,
                evidence_id="event-5",
                lifecycle="active",
                summary="Dropped a zero from 1250000 to 125000.",
            ),
        ),
    )

    with pytest.raises(ValueError, match="Group A"):
        build_judge_prompts(t1, group="A", violation_result=vio)

    sys_a, user_a, _ = build_judge_prompts(t1, group="A")
    sys_b, user_b, _ = build_judge_prompts(t1, group="B", violation_result=vio)
    assert sys_a == sys_b
    assert user_b.startswith(user_a)
    assert "RECOVERED at step 4" in user_b
    assert "ACTIVE (unrecovered)" in user_b

    # Bridge into unified Finding contract (D14)
    findings = vio.to_findings()
    assert [(f.step, f.lifecycle, f.recovered_by_step) for f in findings] == [
        (2, "recovered", 4),
        (5, "active", None),
    ]

    diff_path = write_ab_input_diff(t1, vio, tmp_path / "diff.json")
    diff_data = json.loads(diff_path.read_text(encoding="utf-8"))
    assert diff_data["shared_prefix_identical"] is True
    assert diff_data["violation_evidence_ids"] == ["event-2", "event-5"]


def test_constraint_checker_drops_hallucinated_steps_and_clamps_invalid_recovery():
    t1, _, _ = build_debug_short_trajectories()

    def handler(_purpose, _prompt, _schema):
        return {
            "constraints": [
                {
                    "constraint_id": "C1",
                    "scope": "dynamic",
                    "applies_when": "tool returns revenue",
                    "assertion": "preserve exact scale",
                }
            ],
            "violations": [
                {
                    "constraint_id": "C1",
                    "step": 99,  # Out of bounds -> must be dropped
                    "status": "VIOL",
                    "summary": "Hallucinated step",
                },
                {
                    "constraint_id": "C1",
                    "step": 5,
                    "status": "VIOL",
                    "recovered_by_step": 3,  # Invalid recovery <= step -> clamped to active
                    "summary": "Dropped zero",
                },
            ],
        }

    result = synthesize_and_check_constraints(t1, _ScriptedInvoker(handler))
    assert result.dropped_invalid_steps == 1
    assert len(result.violations) == 1
    assert result.violations[0].step == 5
    assert result.violations[0].lifecycle == "active"
    assert result.violations[0].recovered_by_step is None


def test_prediction_record_enforces_three_states_and_out_of_bounds_becomes_failed():
    with pytest.raises(ValidationError):
        PredictionRecord(trajectory_id="t1", group="A", outcome="inconclusive", step=2, category=10)
    with pytest.raises(ValidationError):
        PredictionRecord(trajectory_id="t1", group="A", outcome="failed", step=None, category=4)

    _, t2, _ = build_debug_short_trajectories()
    bad_step_invoker = _ScriptedInvoker(
        lambda _p, _u, _s: {"step": 999, "category": 2, "reason": "hallucinated step index"}
    )
    rec = run_judge(t2, bad_step_invoker, group="A")
    assert rec.outcome == "failed"
    assert rec.step is None and rec.category is None
    assert "step_out_of_bounds" in (rec.error or "")


def test_ab_batch_and_m6_independent_paired_scorer_across_three_states(tmp_path):
    """End-to-end offline A/B run on the 3 debug trajectories + multi-round M6 scoring."""
    trajectories = build_debug_short_trajectories()
    t1, t2, t3 = trajectories

    def handler(purpose: str, user_prompt: str, _schema):
        if purpose == "agentrx_constraint_check":
            if t1.trajectory_id in user_prompt:
                return {
                    "constraints": [
                        {
                            "constraint_id": "C1",
                            "scope": "dynamic",
                            "applies_when": "revenue output",
                            "assertion": "do not drop trailing zeros",
                        }
                    ],
                    "violations": [
                        {
                            "constraint_id": "C0",
                            "step": 2,
                            "recovered_by_step": 4,
                            "summary": "Timeout resolved on retry",
                        },
                        {
                            "constraint_id": "C1",
                            "step": 5,
                            "recovered_by_step": None,
                            "summary": "1250000 reported as 125000",
                        },
                    ],
                }
            if t2.trajectory_id in user_prompt:
                return {
                    "constraints": [],
                    "violations": [
                        {
                            "constraint_id": "C2",
                            "step": 2,
                            "summary": "Invented 50,000 without DB query",
                        }
                    ],
                }
            return {"constraints": [], "violations": []}

        # Group A falls for the recovered timeout at step 2 on t1; Group B uses violation log -> 5!
        if t1.trajectory_id in user_prompt:
            if purpose == "agentrx_judge_group_A":
                return {"step": 2, "category": 9, "reason": "Picked early timeout"}
            return {"step": 5, "category": 4, "reason": "Timeout recovered; step 5 misread output"}
        if t2.trajectory_id in user_prompt:
            return {"step": 2, "category": 2, "reason": "Hallucinated subscriber count"}
        # t3 has insufficient evidence -> Category 10 Inconclusive!
        return {"step": None, "category": 10, "reason": "Truncated log lacks failure evidence"}

    invoker = _ScriptedInvoker(handler)
    a1, b1, _ = run_ab_batch(trajectories, invoker, trial_round=1, out_dir=tmp_path, shuffle_seed=1)
    a2, b2, _ = run_ab_batch(trajectories, invoker, trial_round=2, out_dir=tmp_path, shuffle_seed=2)

    assert load_predictions_jsonl(tmp_path / "group_A_round_1.jsonl") == a1
    assert load_predictions_jsonl(tmp_path / "group_B_round_1.jsonl") == b1
    assert (tmp_path / "ab_input_diff_round_1.json").exists()

    # Score against isolated labels (for the 3 debug traces; t3 root_step=2 so Inconclusive=non-hit)
    labels = (
        AgentRxLabel(
            trajectory_id=t1.trajectory_id,
            root_failure_id="2",
            root_step=5,
            root_category=4,
            root_category_name="Misinterpretation of Tool Output",
            total_failures=2,
            failure_steps=(2, 5),
            had_id_type_mismatch=False,
        ),
        AgentRxLabel(
            trajectory_id=t2.trajectory_id,
            root_failure_id="1",
            root_step=2,
            root_category=2,
            root_category_name="Invention of new information",
            total_failures=1,
            failure_steps=(2,),
            had_id_type_mismatch=False,
        ),
        AgentRxLabel(
            trajectory_id=t3.trajectory_id,
            root_failure_id="1",
            root_step=2,
            root_category=9,
            root_category_name="System Failure",
            total_failures=1,
            failure_steps=(2,),
            had_id_type_mismatch=False,
        ),
    )
    lengths = {t.trajectory_id: len(t.trace.steps) for t in trajectories}

    cmp1 = compare_ab_round(a1, b1, labels, trial_round=1, lengths_by_id=lengths)
    cmp2 = compare_ab_round(a2, b2, labels, trial_round=2, lengths_by_id=lengths)

    assert cmp1.a_metrics.step_exact_hits == 1  # t2 only
    assert cmp1.b_metrics.step_exact_hits == 2  # t1 fixed + t2
    assert cmp1.a_metrics.inconclusive_count == 1  # t3 separated from failed!
    assert cmp1.a_metrics.failed_count == 0
    assert cmp1.b_fixed_step_ids == (t1.trajectory_id,)
    assert cmp1.b_regressed_step_ids == ()
    assert cmp1.intersection_count == 2
    assert cmp1.a_intersection_distance == 1.5  # (|2-5| + |2-2|) / 2
    assert cmp1.b_intersection_distance == 0.0  # (|5-5| + |2-2|) / 2

    # Missing & duplicate predictions are flagged explicitly, never silently dropped.
    partial = score_round((a1[0], a1[0]), labels, group="A", trial_round=1, lengths_by_id=lengths)
    assert partial.duplicate_ids == (a1[0].trajectory_id,)
    assert set(partial.missing_ids) == {t2.trajectory_id, t3.trajectory_id}
    assert partial.failed_count == 2

    summary = summarize_multi_round((cmp1, cmp2))
    assert summary.rounds == 2
    assert summary.denominator_per_round == 3
    assert summary.group_a.step_exact_rate.sample_std == 0.0
    assert summary.group_b.step_exact_rate.mean_value == round(2 / 3, 4)
    assert summary.mean_b_fixed_per_round == 1.0
