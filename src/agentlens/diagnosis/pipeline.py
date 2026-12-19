"""M4: paired A/B batch orchestration, input-diff export, and short debug trajectories."""

import json
import random
from collections.abc import Sequence
from pathlib import Path

from agentlens.adapters.agentrx import AgentRxTrajectory, normalize_agentrx_events
from agentlens.claims.extractor import StructuredInvoker
from agentlens.diagnosis.constraints import (
    ConstraintSynthesisResult,
    format_violation_log,
    synthesize_and_check_constraints,
)
from agentlens.diagnosis.judge import PredictionRecord, build_judge_prompts, run_judge


def build_debug_short_trajectories() -> tuple[AgentRxTrajectory, ...]:
    """Three self-made short debug trajectories for connectivity and contract smoke checks:
    1. Recovered timeout at step 2 -> unrecoverable tool-output misread at step 5.
    2. Unrecoverable hallucinated metric at step 2 propagating to final failure.
    3. Insufficient evidence truncated trace -> legitimate Inconclusive (category 10).
    """
    t1 = normalize_agentrx_events(
        "debug-recovered-then-fail",
        [
            {"role": "human", "content": "Report total revenue for Q4 from the database."},
            {"role": "tool", "content": "ERROR: connection timeout after 5s."},
            {
                "role": "assistant",
                "content": "Retrying query_revenue after timeout.",
            },
            {
                "role": "tool",
                "content": '{"quarter": "Q4", "revenue_usd": 1250000, "currency": "USD"}',
            },
            {
                "role": "assistant",
                "content": "Tool returned 125,000 USD (dropped a zero). Reporting $125k.",
            },
        ],
        source_version="debug-short-v1",
    )
    t2 = normalize_agentrx_events(
        "debug-unrecoverable",
        [
            {"role": "human", "content": "Summarize active subscribers from the billing table."},
            {
                "role": "assistant",
                "content": "Assuming active subscribers equal 50,000 without querying billing.",
            },
            {"role": "assistant", "content": "Final answer: active subscribers are 50,000."},
        ],
        source_version="debug-short-v1",
    )
    t3 = normalize_agentrx_events(
        "debug-insufficient-evidence",
        [
            {"role": "human", "content": "Complete the deployment verification."},
            {"role": "assistant", "content": "Session ended before any tool logs were captured."},
        ],
        source_version="debug-short-v1",
    )
    return (t1, t2, t3)


def write_ab_input_diff(
    traj: AgentRxTrajectory,
    violation_result: ConstraintSynthesisResult,
    destination: Path,
) -> Path:
    """Persist the exact A vs B prompt diff so reviewers can audit every added violation line."""
    _, user_a, _ = build_judge_prompts(traj, group="A")
    _, user_b, _ = build_judge_prompts(traj, group="B", violation_result=violation_result)
    added_block = user_b[len(user_a) :].strip() if user_b.startswith(user_a) else user_b
    payload = {
        "trajectory_id": traj.trajectory_id,
        "group_a_chars": len(user_a),
        "group_b_chars": len(user_b),
        "shared_prefix_identical": user_b.startswith(user_a),
        "added_for_group_b": added_block,
        "formatted_violation_log": format_violation_log(violation_result),
        "violation_evidence_ids": [v.evidence_id for v in violation_result.violations],
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return destination


def write_predictions_jsonl(records: Sequence[PredictionRecord], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [record.model_dump_json() for record in records]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def run_ab_batch(
    trajectories: Sequence[AgentRxTrajectory],
    invoker: StructuredInvoker,
    *,
    trial_round: int = 1,
    out_dir: Path | None = None,
    shuffle_seed: int | None = None,
    cached_violations: dict[str, ConstraintSynthesisResult] | None = None,
) -> tuple[
    tuple[PredictionRecord, ...],
    tuple[PredictionRecord, ...],
    dict[str, ConstraintSynthesisResult],
]:
    """Run paired Group A and Group B predictions with randomized per-trajectory submission order.

    Never imports or accesses ground-truth labels.
    """
    rng = random.Random(shuffle_seed if shuffle_seed is not None else trial_round * 1009)
    a_by_id: dict[str, PredictionRecord] = {}
    b_by_id: dict[str, PredictionRecord] = {}
    violations: dict[str, ConstraintSynthesisResult] = dict(cached_violations or {})

    for traj in trajectories:
        order: tuple[str, str] = ("A", "B") if rng.random() < 0.5 else ("B", "A")
        for group in order:
            if group == "A":
                a_by_id[traj.trajectory_id] = run_judge(
                    traj, invoker, group="A", trial_round=trial_round
                )
            else:
                vio = violations.get(traj.trajectory_id)
                if vio is None:
                    vio = synthesize_and_check_constraints(traj, invoker)
                    violations[traj.trajectory_id] = vio
                b_by_id[traj.trajectory_id] = run_judge(
                    traj,
                    invoker,
                    group="B",
                    trial_round=trial_round,
                    violation_result=vio,
                )

    a_records = tuple(a_by_id[t.trajectory_id] for t in trajectories)
    b_records = tuple(b_by_id[t.trajectory_id] for t in trajectories)

    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        write_predictions_jsonl(a_records, out_dir / f"group_A_round_{trial_round}.jsonl")
        write_predictions_jsonl(b_records, out_dir / f"group_B_round_{trial_round}.jsonl")
        vio_blob = {tid: v.model_dump(mode="json") for tid, v in violations.items()}
        (out_dir / f"violations_round_{trial_round}.json").write_text(
            json.dumps(vio_blob, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if trajectories:
            first = trajectories[0]
            write_ab_input_diff(
                first,
                violations[first.trajectory_id],
                out_dir / f"ab_input_diff_round_{trial_round}.json",
            )

    return a_records, b_records, violations
