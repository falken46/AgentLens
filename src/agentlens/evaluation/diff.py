"""M6. Compare like-for-like evidence. Without labels a change is never a fix."""

from typing import Literal

from agentlens.contracts import CheckKey, Contract, Decision, Finding, Record, Verdict
from agentlens.policy import evaluate
from agentlens.storage import Batch


class Change(Contract):
    sample_id: str
    status: Literal["changed", "unchanged", "incomparable"]
    before: Decision | None = None
    after: Decision | None = None
    module: Literal["M2", "M3", "M4", "M5"] | None = None
    reason: str | None = None
    changed_keys: tuple[CheckKey, ...] = ()
    evidence: tuple[Finding, ...] = ()
    removed_evidence: tuple[Finding, ...] = ()


def _simulate_priorities(verdict: Verdict, rows: tuple[Finding, ...]) -> Verdict:
    """Appendix C counterfactual, deliberately unavailable in live verification."""
    unknown = {r.claim_id for r in rows if r.lifecycle == "active" and r.status == "UNKNOWN"}
    return Verdict(
        decision="REVIEW" if unknown else verdict.decision,
        claims={k: "REVIEW" if k in unknown else v for k, v in verdict.claims.items()},
    )


def rejudge(batch: Batch, *, simulate_missing_first: bool = False) -> tuple[Record, ...]:
    result = []
    for record in batch.records:
        rows, verdict = evaluate(record.findings, record.check_manifest, record.coverage)
        if simulate_missing_first:
            verdict = _simulate_priorities(verdict, rows)
        result.append(record.model_copy(update={"verdict": verdict, "findings": rows}))
    return tuple(result)


def _active(record: Record) -> dict[CheckKey, Finding]:
    rows = [f for f in record.findings if f.lifecycle == "active"]
    index = {f.key: f for f in rows}
    if len(index) != len(rows):
        raise ValueError("Duplicate active check key")
    return index


def _compare_record(left: Record, right: Record) -> Change:
    for attr in ("input_hash", "snapshot_hash"):
        if getattr(left, attr) != getattr(right, attr):
            return Change(sample_id=left.sample_id, status="incomparable", reason=attr)

    a, b = _active(left), _active(right)
    changed = tuple(sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k)))
    module: Literal["M2", "M3", "M4", "M5"] | None = None
    if left.coverage != right.coverage:
        module = "M2"
    elif left.check_manifest.rule_versions != right.check_manifest.rule_versions:
        module = "M3"
    elif changed or set(left.check_manifest.required_checks) != set(
        right.check_manifest.required_checks
    ):
        module = "M4"
    elif left.verdict != right.verdict:
        module = "M5"

    evidence = tuple(
        f
        for k, f in b.items()
        if k in changed or (module is not None and f.status in {"VIOL", "UNKNOWN"})
    )
    removed_evidence = tuple(a[k] for k in changed if k in a and k not in b)
    return Change(
        sample_id=left.sample_id,
        status="changed" if module else "unchanged",
        before=left.verdict.decision,
        after=right.verdict.decision,
        module=module,
        changed_keys=changed,
        evidence=evidence,
        removed_evidence=removed_evidence,
    )


def compare(before: Batch, after: Batch) -> tuple[Change, ...]:
    left = {r.sample_id: r for r in before.records}
    right = {r.sample_id: r for r in after.records}
    return tuple(
        _compare_record(left[key], right[key])
        if key in left and key in right
        else Change(sample_id=key, status="incomparable", reason="missing_sample")
        for key in sorted(left.keys() | right.keys())
    )
