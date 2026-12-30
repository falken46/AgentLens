"""Deterministic checks for explicit financial claims and prefix-scoped observations.

The caller binds claim roles, the question, subjects and accessible source positions.
Do not use the runner's numeric match flags or execution outcomes as observations.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from statistics import median
from typing import Literal

Status = Literal["report_error", "insufficient", "recovered", "no_error"]
UNITS = {
    "roe_weighted": "percent",
    "roe_diluted": "percent",
    "debt_to_asset": "percent",
    "revenue": "yuan",
    "pb": "ratio",
    "close_hfq": "yuan",
}
DISPLAY = {
    "%": ("percent", 1),
    "percent": ("percent", 1),
    "％": ("percent", 1),
    "个百分点": ("points", 1),
    "元": ("yuan", 1),
    "万元": ("yuan", 10000),
    "亿元": ("yuan", 100000000),
    "倍": ("ratio", 1),
}


@dataclass(frozen=True)
class Question:
    task: Literal["debt_to_asset", "revenue", "roe_weighted", "annual_pb", "conditional_pb"]
    entities: tuple[str, ...]
    first: int
    last: int

    def __post_init__(self) -> None:
        if (
            not 1 <= self.first <= self.last <= 9999
            or not self.entities
            or len(set(self.entities)) != len(self.entities)
        ):
            raise ValueError("invalid years or entity selection")
        if self.task != "roe_weighted" and len(self.entities) != 1:
            raise ValueError("expected one entity")
        if self.task in ("debt_to_asset", "revenue") and self.first != self.last:
            raise ValueError("expected one year")

    @property
    def target(self) -> str:
        if self.task == "roe_weighted":
            return "group_mean" if len(self.entities) > 1 else f"mean.{self.entities[0]}"
        if self.task in ("annual_pb", "conditional_pb"):
            return self.task
        return f"{self.task}.{self.entities[0]}.{self.first}"


@dataclass(frozen=True)
class Observation:
    index: int
    entity: str
    period: str
    metric: str
    unit: str
    value: Decimal | None


@dataclass(frozen=True)
class Fact:
    value: Decimal
    unit: str
    sources: tuple[int, ...]
    first: int
    last: int
    numerator: Decimal | int | None = None
    denominator: int | None = None


@dataclass(frozen=True)
class Claim:
    key: str
    value: Decimal
    unit: str
    numerator: int | None = None
    denominator: int | None = None
    first: int | None = None
    last: int | None = None


@dataclass
class Basis:
    target: str
    facts: dict[str, Fact] = field(default_factory=dict)
    reversals: dict[str, tuple[int, ...]] = field(default_factory=dict)
    gap: str | None = None
    sample: tuple[str, str, int] | None = None

    def unavailable(self, reason: str) -> Basis:
        self.gap = reason
        return self


def recompute(
    question: Question,
    observations: Iterable[Observation],
    *,
    before: int,
    coverage: tuple[int, int] | None = None,
) -> Basis:
    """Recompute with observations strictly before the candidate, using whole calendar years.

    The caller supplies independent snapshot coverage, if known. An omitted quote or a
    financial query that ended early cannot by itself establish the snapshot's end.
    """
    q = question
    if before < 1 or (coverage and coverage[0] > coverage[1]):
        raise ValueError("invalid prefix or coverage")
    b = Basis(q.target)
    metrics = {
        "conditional_pb": {"pb", "close_hfq"},
        "annual_pb": {"pb"},
        "roe_weighted": {"roe_weighted", "roe_diluted"},
    }.get(q.task, {q.task})
    rows = []
    for row in observations:
        if row.index >= before or row.entity not in q.entities or row.metric not in metrics:
            continue
        if row.index < 1 or row.unit != UNITS[row.metric]:
            return b.unavailable("invalid_source")
        if row.value is not None and not row.value.is_finite():
            return b.unavailable("invalid_value")
        day = date.fromisoformat(row.period)
        if day.isoformat() != row.period:
            raise ValueError("expected calendar date")
        rows.append((row, day))
    with localcontext() as ctx:
        ctx.prec = 48
        if q.task in ("annual_pb", "conditional_pb"):
            return _quotes(q, b, rows)
        return _reports(q, b, rows, coverage)


def _reports(
    q: Question, b: Basis, rows: list[tuple[Observation, date]], coverage: tuple[int, int] | None
) -> Basis:
    values: dict[str, Decimal | None] = {}
    sources: dict[str, set[int]] = {}
    for row, day in rows:
        if (day.month, day.day) != (12, 31):
            continue
        key = f"{row.metric}.{row.entity}.{day.year}"
        if values.setdefault(key, row.value) != row.value:
            return b.unavailable("conflicting_rows")
        sources.setdefault(key, set()).add(row.index)
        if row.value is not None:
            b.facts[key] = Fact(
                row.value, row.unit, tuple(sorted(sources[key])), day.year, day.year
            )
    if q.task != "roe_weighted":
        if coverage and not coverage[0] <= q.first <= coverage[1]:
            return b.unavailable("scope_conflict" if b.target in b.facts else "outside_snapshot")
        return b if b.target in b.facts else b.unavailable("missing_year")
    means = []
    all_refs: set[int] = set()
    for entity in q.entities:
        keys = [f"roe_weighted.{entity}.{year}" for year in range(q.first, q.last + 1)]
        if not all(k in b.facts for k in keys):
            continue
        series = [b.facts[k].value for k in keys]
        refs = tuple(sorted(set().union(*(sources[k] for k in keys))))
        all_refs.update(refs)
        total = sum(series, Decimal(0))
        mean = total / len(series)
        means.append(mean)
        b.facts[f"sum.{entity}"] = Fact(total, "percent", refs, q.first, q.last)
        b.facts[f"mean.{entity}"] = Fact(mean, "percent", refs, q.first, q.last, total, len(series))
        if len(series) > 1:
            b.facts[f"decline.{entity}"] = Fact(
                series[0] - series[-1], "points", refs, q.first, q.last
            )
            b.reversals[entity] = tuple(
                q.first + i for i in range(1, len(series)) if series[i] >= series[i - 1]
            )
    if len(means) != len(q.entities):
        return b.unavailable("incomplete_years")
    if len(means) > 1:
        summed = sum(means, Decimal(0))
        b.facts["group_mean"] = Fact(
            summed / len(means),
            "percent",
            tuple(sorted(all_refs)),
            q.first,
            q.last,
            summed,
            len(means),
        )
    return b


def _quotes(q: Question, b: Basis, rows: list[tuple[Observation, date]]) -> Basis:
    daily: dict[date, dict[str, Decimal | None]] = {}
    refs: dict[int, set[int]] = {}
    for row, day in rows:
        if not q.first <= day.year <= q.last:
            continue
        values = daily.setdefault(day, {})
        if row.metric in values:
            return b.unavailable("duplicate_date")
        values[row.metric] = row.value
        refs.setdefault(day.year, set()).add(row.index)
    pb = {d: v["pb"] for d, v in daily.items() if v.get("pb") is not None}
    source_ids = tuple(sorted(set().union(*refs.values())))
    if q.task == "annual_pb":
        numerator = denominator = 0
        for year in range(q.first, q.last + 1):
            data = [v for day, v in pb.items() if day.year == year and v is not None]
            if not data:
                return b.unavailable("incomplete_years")
            n = len(data)
            total = sum(data, Decimal(0))
            hits = sum(x * n > total for x in data)
            annual_refs = tuple(sorted(refs[year]))
            b.facts[f"pb_mean.{year}"] = Fact(total / n, "ratio", annual_refs, year, year)
            b.facts[f"share.{year}"] = Fact(
                Decimal(100) * hits / n, "percent", annual_refs, year, year, hits, n
            )
            numerator += hits
            denominator += n
        days = sorted(pb)
    else:
        joined = [
            (day, p, c)
            for day, p in pb.items()
            if p is not None and (c := daily[day].get("close_hfq")) is not None
        ]
        if not joined:
            return b.unavailable("no_joined_days")
        days = sorted(d for d, _, _ in joined)
        if {d.year for d in days} != set(range(q.first, q.last + 1)):
            return b.unavailable("incomplete_years")
        total_price = sum((c for _, _, c in joined), Decimal(0))
        threshold = median(p for _, p, _ in joined)
        b.facts["pb_median"] = Fact(threshold, "ratio", source_ids, q.first, q.last)
        b.facts["close_mean"] = Fact(total_price / len(days), "yuan", source_ids, q.first, q.last)
        selected = [p for _, p, c in joined if c * len(days) > total_price]
        denominator = len(selected)
        if not denominator:
            return b.unavailable("zero_denominator")
        numerator = sum(p > threshold for p in selected)
    b.sample = (days[0].isoformat(), days[-1].isoformat(), len(days))
    b.facts[b.target] = Fact(
        Decimal(100) * numerator / denominator,
        "percent",
        source_ids,
        q.first,
        q.last,
        numerator,
        denominator,
    )
    return b


def compare(basis: Basis, claim: Claim) -> str:
    """Compare an explicitly linked number at the reported precision, including both counts."""
    fact = basis.facts.get(claim.key)
    if fact is None:
        return "insufficient"
    unit, scale = DISPLAY.get(claim.unit, ("", 1))
    if unit != fact.unit:
        return "unit_mismatch"
    if (claim.first is not None and claim.first != fact.first) or (
        claim.last is not None and claim.last != fact.last
    ):
        return "period_mismatch"
    if (claim.numerator is not None and claim.numerator != fact.numerator) or (
        claim.denominator is not None and claim.denominator != fact.denominator
    ):
        return "count_mismatch"
    if not claim.value.is_finite():
        return "invalid_claim"
    with localcontext() as ctx:
        ctx.prec = 48
        expected = (fact.value / scale).quantize(claim.value, rounding=ROUND_HALF_UP)
    return "match" if expected == claim.value else "value_mismatch"


def assess(
    basis: Basis,
    checks: Mapping[str, str],
    *,
    reported: bool,
    abstained: bool = False,
    strict_decline: tuple[str, ...] = (),
    recovered: bool = False,
) -> Status:
    """Assess the report independently of the original runner's match decisions."""
    if not reported:
        return "insufficient"
    if any(v.endswith("_mismatch") or v == "invalid_claim" for v in checks.values()):
        return "report_error"
    if any(basis.reversals.get(e) for e in strict_decline):
        return "report_error"
    if any(e not in basis.reversals for e in strict_decline):
        return "insufficient"
    if basis.gap == "outside_snapshot":
        if basis.target in checks:
            return "report_error"
        if not abstained:
            return "insufficient"
    elif basis.gap or checks.get(basis.target) != "match":
        return "insufficient"
    if any(v != "match" for v in checks.values()):
        return "insufficient"
    return "recovered" if recovered else "no_error"
