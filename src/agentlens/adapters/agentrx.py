"""M1: label-free AgentRx trajectory normalization into unified Trace and Evidence."""

import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path

from agentlens.contracts import Contract, Evidence, Id, Step, Trace

FORBIDDEN_LABEL_KEYS = frozenset(
    {"root_cause", "failures", "failure_id", "failure_category", "ground_truth", "label"}
)
_SUMMARY_LIMIT = 160


class AgentRxTrajectory(Contract):
    """Sanitized inference input for AgentRx attribution. Never carries ground-truth labels."""

    trajectory_id: Id
    instruction: str
    trace: Trace
    event_texts: tuple[str, ...]


def _assert_no_label_keys(payload: Mapping[str, object], context: str) -> None:
    leaked = FORBIDDEN_LABEL_KEYS.intersection(payload.keys())
    if leaked:
        raise ValueError(f"Label leakage detected in {context}: {sorted(leaked)}")


def normalize_agentrx_events(
    trajectory_id: str,
    raw_events: Sequence[Mapping[str, object]],
    *,
    source_version: str = "agentrx-7a18c797",
) -> AgentRxTrajectory:
    """Convert raw AgentRx event dicts into a label-free unified Trace."""
    if not raw_events:
        raise ValueError(f"Trajectory {trajectory_id} has no events")

    steps: list[Step] = []
    evidence_items: list[Evidence] = []
    texts: list[str] = []
    instruction = ""

    for idx, event in enumerate(raw_events, start=1):
        _assert_no_label_keys(event, f"{trajectory_id}/event-{idx}")
        role_raw = event.get("role")
        content_raw = event.get("content")
        if not isinstance(role_raw, str) or not role_raw.strip():
            raise ValueError(f"{trajectory_id}/event-{idx}: missing valid role")
        if content_raw is None:
            content_text = ""
        elif isinstance(content_raw, str):
            content_text = content_raw
        else:
            content_text = json.dumps(content_raw, ensure_ascii=False, sort_keys=True)

        role_clean = role_raw.strip()
        if not instruction and role_clean.lower() in {"human", "user"}:
            instruction = content_text.strip()

        content_hash = sha256(content_text.encode("utf-8")).hexdigest()
        summary = content_text[:_SUMMARY_LIMIT]
        ev_id = f"event-{idx}"
        steps.append(
            Step(
                index=idx,
                source_ids=(str(idx),),
                actor=role_clean,
                output_ref=ev_id,
            )
        )
        evidence_items.append(
            Evidence(
                evidence_id=ev_id,
                source="agentrx/magentic_dataset",
                version=source_version,
                locator=f"{trajectory_id}.json#event-{idx}",
                summary=summary,
                content_hash=content_hash,
            )
        )
        texts.append(content_text)

    trace = Trace(trace_id=trajectory_id, steps=tuple(steps), evidence=tuple(evidence_items))
    return AgentRxTrajectory(
        trajectory_id=trajectory_id,
        instruction=instruction,
        trace=trace,
        event_texts=tuple(texts),
    )


def load_agentrx_trajectory(
    dataset_dir: Path,
    trajectory_id: str,
    *,
    source_version: str = "agentrx-7a18c797",
) -> AgentRxTrajectory:
    """Load a single raw AgentRx trajectory JSON file without touching ground_truth."""
    path = dataset_dir / f"{trajectory_id}.json"
    raw = json.loads(path.read_bytes())
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError(f"Expected list of event objects in {path}")
    return normalize_agentrx_events(trajectory_id, raw, source_version=source_version)
