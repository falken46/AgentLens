import sqlite3
from collections.abc import Mapping
from decimal import Decimal

from agentlens.checks.mutations import check_sql_mutations
from agentlens.contracts import CheckKey, CheckManifest, Claim, Finding, Sample, Status
from agentlens.metrics.base import Metric

Registry = Mapping[str, Metric]


def _resolve_sql_step(sample: Sample, claim: Claim) -> tuple[int, str] | None:
    if sample.trace is None or claim.method_step is None:
        return None
    for step in sample.trace.steps:
        if step.index == claim.method_step and step.sql is not None and step.sql.strip():
            return step.index, step.sql
    return None


def plan_checks(
    sample: Sample,
    registry: Registry,
    *,
    enable_sql_mutations: bool = False,
) -> CheckManifest:
    """Determine obligations independently of the values a checker returns."""
    checks: list[CheckKey] = []
    versions = {}
    for claim in sample.claims:
        metric = registry.get(claim.metric_id or "")
        fields: tuple[str, ...]
        if claim.claim_type == "advice":
            fields = ("support",)
        elif metric is None:
            fields = ("metric",)
        else:
            sql_ref = _resolve_sql_step(sample, claim) if enable_sql_mutations else None
            mutation_ids = (
                tuple(f"sql_mutation_{rule.op}" for rule in metric.spec.mutations)
                if sql_ref is not None
                else ()
            )
            include_method = claim.method is not None or not mutation_ids
            fields = (
                *metric.spec.fields,
                *(("method",) if include_method else ()),
                *mutation_ids,
            )
            versions[metric.spec.metric_id] = metric.spec.version
        checks.extend((claim.claim_id, field) for field in fields)
    return CheckManifest(
        sample_id=sample.sample_id, required_checks=tuple(checks), rule_versions=versions
    )


def _compare(expected: Decimal | None, observed: Decimal | None) -> Status:
    if expected is None or observed is None:
        return "UNKNOWN"
    return "SAT" if expected == observed else "VIOL"


def inspect(
    sample: Sample,
    claim: Claim,
    registry: Registry,
    *,
    sql_conn: sqlite3.Connection | None = None,
    target_week: int | None = None,
) -> tuple[Finding, ...]:
    def unknown(check_id: str, reason: str) -> tuple[Finding, ...]:
        return (
            Finding(
                sample_id=sample.sample_id,
                claim_id=claim.claim_id,
                check_id=check_id,
                status="UNKNOWN",
                reason=reason,
            ),
        )

    if claim.claim_type == "advice":
        if not claim.evidence_ids:
            return unknown("support", "missing_advice_evidence")
        known_evidence = {e.evidence_id for e in sample.trace.evidence} if sample.trace else set()
        missing = tuple(eid for eid in claim.evidence_ids if eid not in known_evidence)
        if missing:
            return (
                Finding(
                    sample_id=sample.sample_id,
                    claim_id=claim.claim_id,
                    check_id="support",
                    status="UNKNOWN",
                    observed=",".join(missing),
                    evidence_ids=claim.evidence_ids,
                    reason="unverified_advice_evidence",
                ),
            )
        return (
            Finding(
                sample_id=sample.sample_id,
                claim_id=claim.claim_id,
                check_id="support",
                status="SAT",
                evidence_ids=claim.evidence_ids,
            ),
        )
    metric = registry.get(claim.metric_id or "")
    if metric is None:
        return unknown("metric", "unrecognized_metric")

    spec = metric.spec
    values = metric.compute(sample.snapshot)
    if set(claim.reported) != set(spec.fields) or set(values) != set(spec.fields):
        raise ValueError(f"{sample.sample_id}/{claim.claim_id}: expected fields {spec.fields}")
    evidence = tuple(f"snapshot/{field}" for field in spec.allowed_sources)
    rows = []
    for field in spec.fields:
        expected, observed = values[field], claim.reported[field]
        status = _compare(expected, observed)
        rows.append(
            Finding(
                sample_id=sample.sample_id,
                claim_id=claim.claim_id,
                check_id=field,
                expected=str(expected) if expected is not None else None,
                observed=str(observed) if observed is not None else None,
                status=status,
                evidence_ids=evidence,
                reason="missing_or_undefined_value" if status == "UNKNOWN" else None,
            )
        )

    sql_ref = (
        _resolve_sql_step(sample, claim)
        if sql_conn is not None and target_week is not None
        else None
    )
    sql_findings: tuple[Finding, ...] = ()
    if sql_ref is not None and sql_conn is not None and target_week is not None and spec.mutations:
        sql_step, sql_text = sql_ref
        sql_findings = check_sql_mutations(
            sample_id=sample.sample_id,
            claim_id=claim.claim_id,
            sql=sql_text,
            step=sql_step,
            spec=spec,
            conn=sql_conn,
            target_week=target_week,
        )

    if claim.method is not None or not sql_findings:
        method_status: Status = "UNKNOWN"
        if claim.method == spec.method:
            method_status = "SAT"
        elif claim.method in spec.incompatible_methods:
            method_status = "VIOL"
        rows.append(
            Finding(
                sample_id=sample.sample_id,
                claim_id=claim.claim_id,
                check_id="method",
                expected=spec.method,
                observed=claim.method,
                status=method_status,
                step=claim.method_step if method_status == "VIOL" else None,
                evidence_ids=claim.evidence_ids or (f"claims/{claim.claim_id}/method",),
                reason="unrecognized_method" if method_status == "UNKNOWN" else None,
            )
        )
    rows.extend(sql_findings)
    return tuple(rows)
