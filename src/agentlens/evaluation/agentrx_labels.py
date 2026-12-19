"""M6: isolated AgentRx ground-truth loader, ID normalization, and deterministic split.

This module belongs strictly to evaluation (M6) and must never be imported by M1-M5.
"""

import json
import random
from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from pydantic import Field

from agentlens.contracts import Contract, Id, Index, Text

MAGENTIC_GT_SHA256 = "d10edefb004a2f1e59e8f487a0f0de5f4e6a60c1f2f713b49e6a422402019eae"
PILOT_6_SHA256 = "46888bc95b1ddc14a11e557ba56af4ec3af34db5a384f4d98deec7a88a8fdde9"
HOLDOUT_38_SHA256 = "e4a56a3d0281647811d7dd62585652e2b0aff2442b05d7dff54ca98304a51c89"

# Canonical AgentRx EMNLP 2026 taxonomy (1..9 concrete root causes; 10 = Inconclusive).
CATEGORY_NAME_TO_ID: dict[str, int] = {
    "instruction/plan adherence failure": 1,
    "invention of new information": 2,
    "invalid invocation": 3,
    "misinterpretation of tool output": 4,
    "misinterpretation of tool output / handoff failure": 4,
    "intent plan misalignment": 5,
    "intent-plan misalignment": 5,
    "user intent under-specified": 6,
    "underspecified user intent": 6,
    "intent not supported": 7,
    "guardrails triggered": 8,
    "system failure": 9,
    "inconclusive": 10,
}


class AgentRxLabel(Contract):
    trajectory_id: Id
    root_failure_id: Text
    root_step: Index
    root_category: Annotated[int, Field(ge=1, le=9)]
    root_category_name: Text
    total_failures: int = Field(ge=1)
    failure_steps: tuple[Index, ...]
    had_id_type_mismatch: bool


class SplitPlan(Contract):
    pilot: tuple[Id, ...]
    holdout: tuple[Id, ...]
    pilot_sha256: Text
    holdout_sha256: Text


def canonical_category_id(raw_name: str) -> int:
    key = " ".join(raw_name.strip().lower().split())
    if key not in CATEGORY_NAME_TO_ID:
        raise ValueError(f"Unrecognized AgentRx failure category: {raw_name!r}")
    return CATEGORY_NAME_TO_ID[key]


def parse_agentrx_labels(raw_items: Sequence[Mapping[str, object]]) -> tuple[AgentRxLabel, ...]:
    """Parse ground-truth entries with explicit str() normalization for failure_id joins."""
    labels: list[AgentRxLabel] = []
    seen_ids: set[str] = set()

    for item in raw_items:
        tid = item.get("trajectory_id")
        failures_obj = item.get("failures")
        root_obj = item.get("root_cause")
        if (
            not isinstance(tid, str)
            or not isinstance(failures_obj, list)
            or not failures_obj
            or not isinstance(root_obj, dict)
        ):
            raise ValueError(f"Malformed AgentRx ground-truth entry: {tid!r}")
        if tid in seen_ids:
            raise ValueError(f"Duplicate trajectory_id in ground truth: {tid}")
        seen_ids.add(tid)

        by_raw_id: dict[object, dict[str, object]] = {}
        by_str_id: dict[str, dict[str, object]] = {}
        steps: list[int] = []
        for entry in failures_obj:
            if not isinstance(entry, dict) or "failure_id" not in entry:
                raise ValueError(f"{tid}: malformed failure record")
            fid = entry["failure_id"]
            str_fid = str(fid)
            if str_fid in by_str_id:
                raise ValueError(f"{tid}: duplicate failure_id {str_fid!r}")
            by_raw_id[fid] = entry
            by_str_id[str_fid] = entry
            step_num = entry.get("step_number")
            if not isinstance(step_num, int) or isinstance(step_num, bool) or step_num < 1:
                raise ValueError(f"{tid}: invalid step_number {step_num!r}")
            steps.append(step_num)

        root_fid_raw = root_obj.get("failure_id")
        if root_fid_raw is None:
            raise ValueError(f"{tid}: missing root_cause.failure_id")
        root_fid_str = str(root_fid_raw)
        if root_fid_str not in by_str_id:
            raise ValueError(f"{tid}: root failure_id {root_fid_raw!r} not found in failures")

        had_mismatch = root_fid_raw not in by_raw_id
        root_failure = by_str_id[root_fid_str]
        cat_raw = root_failure.get("failure_category")
        if not isinstance(cat_raw, str):
            raise ValueError(f"{tid}: missing failure_category")
        cat_id = canonical_category_id(cat_raw)
        if cat_id == 10:
            raise ValueError(f"{tid}: ground-truth root cause must be in 1..9, got Inconclusive")
        root_step = root_failure["step_number"]
        assert isinstance(root_step, int)

        labels.append(
            AgentRxLabel(
                trajectory_id=tid,
                root_failure_id=root_fid_str,
                root_step=root_step,
                root_category=cat_id,
                root_category_name=cat_raw.strip(),
                total_failures=len(failures_obj),
                failure_steps=tuple(steps),
                had_id_type_mismatch=had_mismatch,
            )
        )
    return tuple(labels)


def load_magentic_ground_truth(
    gt_path: Path, *, verify_sha256: bool = True
) -> tuple[AgentRxLabel, ...]:
    """Load Magentic-One ground truth with mandatory SHA-256 verification."""
    raw_bytes = gt_path.read_bytes()
    if verify_sha256:
        actual = sha256(raw_bytes).hexdigest()
        if actual != MAGENTIC_GT_SHA256:
            raise ValueError(
                f"Ground-truth SHA-256 mismatch: expected {MAGENTIC_GT_SHA256}, got {actual}"
            )
    payload = json.loads(raw_bytes)
    if not isinstance(payload, list):
        raise ValueError("Expected list of ground-truth items")
    return parse_agentrx_labels(payload)


def build_magentic_split(lengths_by_id: Mapping[str, int], *, seed: int = 42) -> SplitPlan:
    """Reproduce the stratified pilot-6 / holdout-38 split deterministically."""
    if len(lengths_by_id) != 44:
        raise ValueError(f"Expected 44 trajectories, got {len(lengths_by_id)}")
    ordered_ids = [tid for _, tid in sorted((length, tid) for tid, length in lengths_by_id.items())]
    rng = random.Random(seed)
    pilot: list[str] = []
    for bucket in (ordered_ids[:15], ordered_ids[15:30], ordered_ids[30:]):
        pilot.extend(rng.sample(bucket, 2))
    pilot_set = set(pilot)
    holdout = [tid for tid in ordered_ids if tid not in pilot_set]

    pilot_blob = ("\n".join(pilot) + "\n").encode("utf-8")
    holdout_blob = ("\n".join(holdout) + "\n").encode("utf-8")
    return SplitPlan(
        pilot=tuple(pilot),
        holdout=tuple(holdout),
        pilot_sha256=sha256(pilot_blob).hexdigest(),
        holdout_sha256=sha256(holdout_blob).hexdigest(),
    )


def write_split_files(destination: Path, plan: SplitPlan) -> None:
    """Write pilot-6.txt and holdout-38.txt without overwriting an existing split directory."""
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "pilot-6.txt").write_bytes(("\n".join(plan.pilot) + "\n").encode("utf-8"))
    (destination / "holdout-38.txt").write_bytes(("\n".join(plan.holdout) + "\n").encode("utf-8"))
