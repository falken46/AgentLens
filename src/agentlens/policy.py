"""M5: pure decision rules shared by verification and offline re-evaluation."""

from collections.abc import Iterable

from agentlens.contracts import CheckManifest, Coverage, Decision, Finding, Verdict

POLICY_VERSION = "conflict-first-v1"


def enforce_checks(
    findings: tuple[Finding, ...], check_manifest: CheckManifest, coverage: Coverage
) -> tuple[Finding, ...]:
    sample_id = check_manifest.sample_id
    if coverage.sample_id != sample_id or any(f.sample_id != sample_id for f in findings):
        raise ValueError("Cross-sample evidence")
    active = {f.key: f for f in findings if f.lifecycle == "active"}
    if len(active) != sum(f.lifecycle == "active" for f in findings):
        raise ValueError("Duplicate active check key")

    rows = list(findings)
    for key in check_manifest.required_checks:
        if key not in active:
            rows.append(
                Finding(
                    sample_id=sample_id,
                    claim_id=key[0],
                    check_id=key[1],
                    status="UNKNOWN",
                    reason="missing_required_check",
                )
            )

    gaps = [f"span-{a}-{b}" for a, b in coverage.uncovered_spans]
    if not coverage.covered_spans:
        gaps.append("no_covered_text")
    if not check_manifest.required_checks:
        gaps.append("no_required_checks")
    for gap in gaps:
        gate = Finding(
            sample_id=sample_id,
            claim_id="@report",
            check_id=gap,
            status="UNKNOWN",
            reason="uncovered_span" if gap.startswith("span-") else gap,
        )
        if gate.key not in active:
            rows.append(gate)
        elif active[gate.key] != gate:
            raise ValueError("Conflicting coverage check")
    return tuple(rows)


def _aggregate(rows: Iterable[Finding]) -> Decision:
    states = {f.status for f in rows if f.lifecycle == "active"} - {"SKIP"}
    if "VIOL" in states:
        return "BLOCK"
    return "PASS" if states == {"SAT"} else "REVIEW"


def decide(
    findings: tuple[Finding, ...], check_manifest: CheckManifest, coverage: Coverage
) -> Decision:
    return evaluate(findings, check_manifest, coverage)[1].decision


def evaluate(
    findings: tuple[Finding, ...], check_manifest: CheckManifest, coverage: Coverage
) -> tuple[tuple[Finding, ...], Verdict]:
    rows = enforce_checks(findings, check_manifest, coverage)
    groups: dict[str, list[Finding]] = {}
    for row in rows:
        if row.claim_id != "@report" and row.lifecycle == "active":
            groups.setdefault(row.claim_id, []).append(row)
    claims = {key: _aggregate(group) for key, group in groups.items()}
    decision = _aggregate(rows)
    if decision == "PASS" and "REVIEW" in claims.values():
        # A second, well-supported claim cannot supply evidence for an all-SKIP claim.
        decision = "REVIEW"
    return rows, Verdict(decision=decision, claims=claims)
