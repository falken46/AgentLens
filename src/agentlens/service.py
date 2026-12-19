"""Application boundary. No CLI, file I/O, or model calls inside verification."""

import json
import sqlite3
from hashlib import sha256

from agentlens.checks.inspector import Registry, inspect, plan_checks
from agentlens.claims.coverage import coverage_for
from agentlens.contracts import (
    Contract,
    Evidence,
    Id,
    Index,
    Number,
    Record,
    Sample,
    Span,
    Text,
    Trace,
)
from agentlens.metrics.registry import METRICS
from agentlens.policy import evaluate


class ReplayPatch(Contract):
    """Single-factor patch applied to an immutable Sample for controlled replay."""

    claim_id: Id
    step_index: Index | None = None
    sql: str | None = None
    method: Id | None = None
    report: Text | None = None
    claim_text: Text | None = None
    claim_span: Span | None = None
    reported: dict[Id, Number | None] | None = None
    attach_evidence: tuple[Evidence, ...] = ()
    bind_evidence_ids: tuple[str, ...] | None = None


def fingerprint(data: object) -> str:
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def verify(
    sample: Sample,
    registry: Registry = METRICS,
    *,
    sql_conn: sqlite3.Connection | None = None,
    target_week: int | None = None,
) -> Record:
    use_sql = sql_conn is not None and target_week is not None
    coverage = coverage_for(sample)
    manifest = plan_checks(sample, registry, enable_sql_mutations=use_sql)
    raw = tuple(
        f
        for claim in sample.claims
        for f in inspect(
            sample,
            claim,
            registry,
            sql_conn=sql_conn,
            target_week=target_week,
        )
    )
    findings, verdict = evaluate(raw, manifest, coverage)
    inputs = sample.model_dump(mode="json", exclude={"snapshot"})
    inputs["claims"].sort(key=lambda claim: (claim["span"], claim["claim_id"]))
    return Record(
        sample_id=sample.sample_id,
        input_hash=fingerprint(inputs),
        snapshot_hash=fingerprint(sample.snapshot.model_dump(mode="json")),
        check_manifest=manifest,
        coverage=coverage,
        findings=findings,
        verdict=verdict,
    )


def apply_replay_patch(sample: Sample, patch: ReplayPatch) -> Sample:
    """Return a validated new Sample with only the patched factor changed; parent stays immutable."""
    target_ids = {c.claim_id for c in sample.claims}
    if patch.claim_id not in target_ids:
        raise ValueError(f"Unknown claim_id in replay patch: {patch.claim_id}")

    trace = sample.trace
    if patch.sql is not None:
        if trace is None or patch.step_index is None:
            raise ValueError("Patching SQL requires sample.trace and patch.step_index")
        step_found = False
        new_steps = []
        for step in trace.steps:
            if step.index == patch.step_index:
                new_steps.append(step.model_copy(update={"sql": patch.sql}))
                step_found = True
            else:
                new_steps.append(step)
        if not step_found:
            raise ValueError(f"Unknown trace step {patch.step_index}")
        trace = Trace(trace_id=trace.trace_id, steps=tuple(new_steps), evidence=trace.evidence)

    if patch.attach_evidence:
        if trace is None:
            raise ValueError("Attaching evidence requires sample.trace")
        existing = {e.evidence_id: e for e in trace.evidence}
        for item in patch.attach_evidence:
            existing[item.evidence_id] = item
        trace = Trace(
            trace_id=trace.trace_id,
            steps=trace.steps,
            evidence=tuple(existing.values()),
        )

    new_report = patch.report if patch.report is not None else sample.report
    new_claims = []
    for claim in sample.claims:
        if claim.claim_id == patch.claim_id:
            updates: dict[str, object] = {}
            if patch.method is not None:
                updates["method"] = patch.method
            if patch.claim_text is not None:
                updates["text"] = patch.claim_text
            if patch.claim_span is not None:
                updates["span"] = patch.claim_span
            if patch.reported is not None:
                updates["reported"] = patch.reported
            if patch.bind_evidence_ids is not None:
                updates["evidence_ids"] = patch.bind_evidence_ids
            # Re-validate Claim invariants cleanly via model_validate.
            merged = claim.model_dump()
            merged.update(updates)
            new_claims.append(type(claim).model_validate(merged))
        else:
            # If report text changed, adjust other claims' spans if their exact substring shifted.
            if patch.report is not None:
                pos = new_report.find(claim.text)
                if pos != -1:
                    merged = claim.model_dump()
                    merged["span"] = (pos, pos + len(claim.text))
                    new_claims.append(type(claim).model_validate(merged))
                    continue
            new_claims.append(claim)

    return Sample(
        sample_id=sample.sample_id,
        report=new_report,
        claims=tuple(new_claims),
        snapshot=sample.snapshot,
        trace=trace,
    )


def replay(
    parent_sample: Sample,
    patch: ReplayPatch,
    registry: Registry = METRICS,
    *,
    sql_conn: sqlite3.Connection | None = None,
    target_week: int | None = None,
) -> tuple[Sample, Record]:
    """Apply a single-factor patch and verify the resulting isolated child sample."""
    child_sample = apply_replay_patch(parent_sample, patch)
    child_record = verify(
        child_sample,
        registry,
        sql_conn=sql_conn,
        target_week=target_week,
    )
    return child_sample, child_record
