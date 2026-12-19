"""Anti-leakage redlines, AgentRx ID normalization (43/44 -> 44/44), and split verification."""

import ast
import json
from collections import Counter
from pathlib import Path
from statistics import mean, median

import pytest

from agentlens.adapters.agentrx import (
    FORBIDDEN_LABEL_KEYS,
    load_agentrx_trajectory,
    normalize_agentrx_events,
)
from agentlens.evaluation.agentrx_labels import (
    HOLDOUT_38_SHA256,
    PILOT_6_SHA256,
    build_magentic_split,
    load_magentic_ground_truth,
    parse_agentrx_labels,
    write_split_files,
)

AGENTRX_DATA = Path(__file__).parents[1] / "AgentRx-src" / "data"


def test_inference_layers_never_import_evaluation_labels():
    """Physical architecture guardrail: M1-M5 code may never import M6 evaluation modules."""
    root = Path(__file__).parents[1] / "src" / "agentlens"
    for path in root.rglob("*.py"):
        layer = path.relative_to(root).parts[0]
        if layer in {"evaluation", "cli.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                assert not name.startswith("agentlens.evaluation"), path


@pytest.mark.parametrize("leaked_key", sorted(FORBIDDEN_LABEL_KEYS))
def test_agentrx_adapter_rejects_leaked_label_fields(leaked_key):
    events = [
        {"role": "human", "content": "Find the latest revenue."},
        {"role": "assistant", "content": "Calling tool...", leaked_key: "secret"},
    ]
    with pytest.raises(ValueError, match="Label leakage"):
        normalize_agentrx_events("traj-001", events)


def test_agentrx_adapter_produces_label_free_trace():
    events = [
        {"role": "human", "content": "Check Q4 order count."},
        {"role": "assistant", "content": "Running query..."},
    ]
    traj = normalize_agentrx_events("traj-clean", events)
    assert traj.instruction == "Check Q4 order count."
    assert len(traj.trace.steps) == 2
    assert traj.trace.steps[0].source_ids == ("1",)
    serialized = traj.model_dump_json()
    for forbidden in ("root_cause", "failure_category", "failure_id", "ground_truth"):
        assert forbidden not in serialized


def test_str_id_normalization_fixes_type_mismatch():
    """Offline synthetic proof of the 43/44 -> 44/44 str vs int failure_id bug."""
    raw = [
        {
            "trajectory_id": "t-ok",
            "failures": [
                {"failure_id": 1, "step_number": 3, "failure_category": "System Failure"},
            ],
            "root_cause": {"failure_id": 1},
        },
        {
            "trajectory_id": "t-mismatch",
            "failures": [
                {
                    "failure_id": 1,
                    "step_number": 5,
                    "failure_category": "Misinterpretation of Tool Output",
                },
            ],
            "root_cause": {"failure_id": "1"},
        },
    ]
    labels = parse_agentrx_labels(raw)
    assert len(labels) == 2
    assert [label.had_id_type_mismatch for label in labels] == [False, True]
    assert labels[1].root_failure_id == "1"
    assert labels[1].root_step == 5
    assert labels[1].root_category == 4


@pytest.mark.skipif(
    not (AGENTRX_DATA / "ground_truth" / "magentic_one_ground_truth.json").exists(),
    reason="Local AgentRx-src repository not present",
)
def test_live_agentrx_magentic_integrity_and_split(tmp_path):
    """Full live verification against pinned commit 7a18c79708e7671be15124460f4f7296107c2a55."""
    gt_path = AGENTRX_DATA / "ground_truth" / "magentic_one_ground_truth.json"
    dataset_dir = AGENTRX_DATA / "magentic_dataset"

    labels = load_magentic_ground_truth(gt_path, verify_sha256=True)
    assert len(labels) == 44

    # Exactly 1 trajectory has str vs int root_cause.failure_id mismatch (43/44 raw -> 44/44 norm)
    mismatched = [label for label in labels if label.had_id_type_mismatch]
    assert [m.trajectory_id for m in mismatched] == ["08cae58d-4084-4616-b6dd-dd6534e4825b"]

    lengths_by_id: dict[str, int] = {}
    cats: Counter[int] = Counter()
    total_failures = multi = late = inside = 0
    distances: list[int] = []

    for label in labels:
        traj = load_agentrx_trajectory(dataset_dir, label.trajectory_id)
        step_count = len(traj.trace.steps)
        assert all(1 <= s <= step_count for s in label.failure_steps)
        lengths_by_id[label.trajectory_id] = step_count
        cats[label.root_category] += 1
        total_failures += label.total_failures
        multi += label.total_failures > 1
        late += min(label.failure_steps) < label.root_step
        inside += min(label.failure_steps) < label.root_step < max(label.failure_steps)
        distances.append(step_count - label.root_step)
        # Ensure inference object never leaks ground truth
        payload = json.loads(traj.model_dump_json())
        assert not (FORBIDDEN_LABEL_KEYS & set(payload.keys()))

    assert (total_failures, multi, late, inside) == (295, 30, 17, 8)
    assert sum(lengths_by_id.values()) == 2201
    assert median(lengths_by_id.values()) == 31.5
    assert distances.count(0) == 9
    assert round(mean(distances), 2) == 35.66
    assert [cats[i] for i in range(1, 10)] == [8, 4, 0, 15, 4, 0, 3, 9, 1]

    plan = build_magentic_split(lengths_by_id, seed=42)
    assert len(plan.pilot) == 6 and len(plan.holdout) == 38
    assert not (set(plan.pilot) & set(plan.holdout))
    assert plan.pilot_sha256 == PILOT_6_SHA256
    assert plan.holdout_sha256 == HOLDOUT_38_SHA256
    assert [tid[:8] for tid in plan.pilot] == [
        "f88066d2",
        "42576abe",
        "b36ef2d8",
        "8ad84bd6",
        "c7afe008",
        "55f42584",
    ]
    assert [lengths_by_id[tid] for tid in plan.pilot] == [17, 5, 21, 44, 91, 86]

    split_dir = tmp_path / "split-v1"
    write_split_files(split_dir, plan)
    assert (split_dir / "pilot-6.txt").read_text(encoding="utf-8").splitlines() == list(plan.pilot)
    with pytest.raises(FileExistsError):
        write_split_files(split_dir, plan)
