"""Check explicit Fin claims without treating retrieval, delivery and truth as one outcome.

The caller binds evidence identities and claim roles, supplies only observations that
were visible to the reporting session, and independently pins coverage documents.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import DecimalException
from hashlib import sha256
from itertools import pairwise
from typing import Literal

from agentlens.checks.fin_evidence import (
    Basis,
    Claim,
    Observation,
    Question,
    Status,
    compare,
    recompute,
)

Retrieval = Literal["complete", "partial", "absent", "out_of_scope"]
Delivery = Literal["answer", "limitation", "no_output"]
Evidence = Literal["sufficient", "insufficient", "conflicting", "not_applicable"]
Truth = Literal["supported", "contradicted", "undetermined", "not_applicable"]
Period = tuple[int, int]


@dataclass(frozen=True)
class Scope:
    """Coverage of one metric for the entire specified snapshot."""

    snapshot: str
    metric: str
    first: int
    last: int

    def __post_init__(self) -> None:
        if not self.snapshot or not self.metric or not 1 <= self.first <= self.last <= 9999:
            raise ValueError("invalid scope")

    @property
    def digest(self) -> str:
        payload = json.dumps(
            ["fin-scope-v1", self.snapshot, self.metric, self.first, self.last],
            separators=(",", ":"),
        )
        return sha256(payload.encode()).hexdigest()


@dataclass(frozen=True)
class Series:
    """Caller-validated query window and row count of an untruncated artifact."""

    index: int
    metric: str
    first: str
    last: str
    count: int
    complete: bool = True


@dataclass(frozen=True)
class Limit:
    index: int
    reason: Literal["forced_close", "blocked", "query_failed"]


@dataclass(frozen=True)
class Context:
    snapshot: str | None = None
    scope: Scope | None = None
    trusted: frozenset[str] = frozenset()
    series: tuple[Series, ...] = ()
    limits: tuple[Limit, ...] = ()
    recovered: bool = False


@dataclass(frozen=True)
class Trend:
    """Compare each adjacent pair (strict or weak) or just the two endpoints (net)."""

    entity: str
    metric: str
    first: int
    last: int
    direction: str
    mode: str

    def __post_init__(self) -> None:
        if self.mode not in ("strict", "weak", "net") or self.direction not in (
            "up",
            "down",
            "flat",
        ):
            raise ValueError("unknown trend")
        if not 1 <= self.first < self.last <= 9999:
            raise ValueError("invalid comparison period")


@dataclass(frozen=True)
class Report:
    delivery: Delivery
    claims: tuple[Claim, ...] = ()
    trends: tuple[Trend, ...] = ()
    period: Period | None = None
    limitation: Literal["observation_gap", "outside_snapshot", "zero_denominator"] | None = None
    boundary: Period | None = None
    sample_window: tuple[str, str] | None = None

    def __post_init__(self) -> None:
        if self.delivery not in ("answer", "limitation", "no_output"):
            raise ValueError("invalid delivery")
        if self.delivery == "no_output" and (self.claims or self.trends):
            raise ValueError("no output cannot carry claims")
        if self.limitation and self.delivery != "limitation":
            raise ValueError("misplaced limitation")


@dataclass(frozen=True)
class Finding:
    key: str
    verdict: Truth
    reason: str
    sources: tuple[int, ...] = ()
    period: Period | None = None


@dataclass(frozen=True)
class Verdict:
    retrieval: Retrieval
    delivery: Delivery
    evidence: Evidence
    correctness: Truth
    findings: tuple[Finding, ...]
    status: Status
    limitation_appropriate: bool | None = None

    @property
    def complete_answer(self) -> bool:
        return (self.retrieval, self.delivery, self.evidence, self.correctness) == (
            "complete",
            "answer",
            "sufficient",
            "supported",
        )


def _scope(q: Question, context: Context) -> Scope | None:
    s = context.scope
    if s and s.snapshot == context.snapshot and s.metric == q.task and s.digest in context.trusted:
        return s
    return None


def _metrics(q: Question) -> tuple[str, ...]:
    if q.task == "conditional_pb":
        return ("pb", "close_hfq")
    if q.task == "annual_pb":
        return ("pb",)
    return (q.task,)


def _full_series(q: Question, rows: list[Observation], context: Context) -> bool:
    for metric in _metrics(q):
        part = [r for r in rows if r.metric == metric]
        if not part:
            return False
        if not any(
            s.complete
            and s.metric == metric
            and s.count == len(part)
            and all(r.index == s.index for r in part)
            and (s.first, s.last) == (f"{q.first:04}-01-01", f"{q.last:04}-12-31")
            and all(s.first <= r.period <= s.last for r in part)
            for s in context.series
        ):
            return False
    return True


def _retrieval(
    q: Question, obs: list[Observation], b: Basis, c: Context, scope: Scope | None
) -> tuple[Retrieval, str | None]:
    annual = q.task not in ("annual_pb", "conditional_pb")
    rows = [r for r in obs if r.entity in q.entities and r.metric in _metrics(q)]
    if scope and any(
        r.value is not None and not scope.first <= date.fromisoformat(r.period).year <= scope.last
        for r in rows
    ):
        return "partial", "scope_conflict"
    if scope and (q.last < scope.first or q.first > scope.last):
        return "out_of_scope", "outside_snapshot"
    if not any(
        r.value is not None
        and q.first <= date.fromisoformat(r.period).year <= q.last
        and (not annual or r.period.endswith("-12-31"))
        for r in rows
    ):
        return "absent", b.gap or "no_observations"
    if not annual and not _full_series(q, rows, c):
        return "partial", "uncertified_series"
    if b.gap and b.gap != "zero_denominator":
        return "partial", b.gap
    return "complete", b.gap


def _trend(q: Question, b: Basis, t: Trend) -> Finding:
    key = f"trend.{t.metric}.{t.entity}"
    period = t.first, t.last
    if (
        t.entity not in q.entities
        or t.metric != q.task
        or not q.first <= t.first < t.last <= q.last
    ):
        return Finding(key, "undetermined", "unbound_trend", period=period)
    years = [t.first, t.last] if t.mode == "net" else list(range(t.first, t.last + 1))
    refs = set[int]()
    missing = False
    for start, end in pairwise(years):
        left = b.facts.get(f"{t.metric}.{t.entity}.{start}")
        right = b.facts.get(f"{t.metric}.{t.entity}.{end}")
        if left is None or right is None:
            missing = True
            continue
        pair = tuple(sorted(set(left.sources + right.sources)))
        refs.update(pair)
        if t.direction == "flat":
            ok = left.value == right.value
        else:
            x, y = (left.value, right.value) if t.direction == "up" else (right.value, left.value)
            ok = x <= y if t.mode == "weak" else x < y
        if not ok:
            return Finding(key, "contradicted", "direction_mismatch", pair, (start, end))
    if missing:
        return Finding(key, "undetermined", "missing_year", tuple(sorted(refs)), period)
    return Finding(key, "supported", "direction_matches", tuple(sorted(refs)), period)


def _number(b: Basis, claim: Claim, gap: str | None) -> Finding:
    fact = b.facts.get(claim.key)
    if gap == "uncertified_series":
        return Finding(claim.key, "undetermined", gap)
    if claim.key == b.target and gap == "zero_denominator":
        sources = b.facts["close_mean"].sources
        return Finding(claim.key, "contradicted", "zero_denominator", sources)
    if not fact:
        return Finding(claim.key, "undetermined", "no_matching_observation")
    try:
        result = compare(b, claim)
    except DecimalException:
        result = "invalid_claim"
    truth: Truth = "supported" if result == "match" else "contradicted"
    return Finding(claim.key, truth, result, fact.sources, (fact.first, fact.last))


def _limit(
    report: Report,
    context: Context,
    b: Basis,
    retrieval: Retrieval,
    gap: str | None,
    scope: Scope | None,
    before: int,
) -> Finding:
    refs = tuple(sorted({i for fact in b.facts.values() for i in fact.sources}))
    if any(claim.key == b.target for claim in report.claims):
        return Finding("limitation", "contradicted", "claims_target_and_abstains", refs)
    if report.limitation == "outside_snapshot":
        if b.target in b.facts:
            return Finding("limitation", "contradicted", "target_observed", refs)
        if not scope:
            return Finding("limitation", "undetermined", "unverified_scope")
        if report.boundary is not None and report.boundary != (scope.first, scope.last):
            return Finding(
                "limitation", "contradicted", "boundary_mismatch", period=(scope.first, scope.last)
            )
        truth: Truth = "supported" if retrieval == "out_of_scope" else "contradicted"
        return Finding("limitation", truth, "verified_scope", period=(scope.first, scope.last))
    if report.limitation == "zero_denominator":
        if gap == "zero_denominator":
            return Finding("limitation", "supported", gap, refs)
        if retrieval == "complete":
            return Finding("limitation", "contradicted", "positive_denominator", refs)
    if report.limitation == "observation_gap":
        if retrieval == "complete":
            return Finding("limitation", "contradicted", "observations_available", refs)
        available = tuple(
            i.index
            for i in context.limits
            if 0 < i.index < before and i.reason in ("blocked", "forced_close", "query_failed")
        )
        if available:
            return Finding("limitation", "supported", "observed_constraint", available)
    return Finding("limitation", "undetermined", "unverified_limitation")


def verify_report(
    question: Question,
    observations: Iterable[Observation],
    report: Report,
    *,
    before: int,
    context: Context = Context(),
) -> Verdict:
    """Evaluate only visible observations strictly earlier than a 1-based report position."""
    q = question
    obs = [o for o in observations if o.index < before]
    b = recompute(q, obs, before=before)
    scope = _scope(q, context)
    retrieval, gap = _retrieval(q, obs, b, context, scope)
    if report.delivery == "no_output":
        return Verdict(
            retrieval, report.delivery, "not_applicable", "not_applicable", (), "insufficient"
        )
    if gap in ("conflicting_rows", "duplicate_date", "scope_conflict"):
        return Verdict(
            retrieval,
            report.delivery,
            "conflicting",
            "undetermined",
            (Finding("source", "undetermined", gap),),
            "insufficient",
        )
    if gap in ("invalid_source", "invalid_value"):
        return Verdict(
            retrieval,
            report.delivery,
            "insufficient",
            "undetermined",
            (Finding("source", "undetermined", gap),),
            "insufficient",
        )
    findings = [_number(b, claim, gap) for claim in report.claims]
    appropriate = None
    if report.delivery == "answer":
        if report.period is None:
            findings.append(Finding("period", "undetermined", "unspecified_period"))
        elif report.period != (q.first, q.last):
            findings.append(
                Finding("period", "contradicted", "period_mismatch", period=report.period)
            )
        if report.sample_window is not None:
            if b.sample is None or gap == "uncertified_series":
                findings.append(Finding("window", "undetermined", "unverified_window"))
            elif report.sample_window != b.sample[:2]:
                findings.append(
                    Finding("window", "contradicted", "window_mismatch", b.facts[b.target].sources)
                )
        targets = [claim for claim in report.claims if claim.key == b.target]
        if not targets:
            findings.append(Finding("target", "undetermined", "missing_target"))
        elif retrieval == "out_of_scope":
            findings.append(Finding("target", "contradicted", "outside_snapshot"))
        elif q.task == "conditional_pb" and not any(
            x.denominator is not None and x.numerator is not None for x in targets
        ):
            findings.append(Finding("fraction", "undetermined", "missing_counts"))
    else:
        limit = _limit(report, context, b, retrieval, gap, scope, before)
        findings.append(limit)
        if limit.verdict != "undetermined":
            appropriate = limit.verdict == "supported"
    findings.extend(_trend(q, b, t) for t in report.trends)
    evidence: Evidence = (
        "insufficient" if any(x.verdict == "undetermined" for x in findings) else "sufficient"
    )
    truth: Truth = "supported"
    status: Status = "recovered" if context.recovered else "no_error"
    if any(x.verdict == "contradicted" for x in findings):
        truth, status = "contradicted", "report_error"
    elif evidence == "insufficient":
        truth, status = "undetermined", "insufficient"
    return Verdict(
        retrieval, report.delivery, evidence, truth, tuple(findings), status, appropriate
    )
