"""Reconstruct annual extrema chains and audit the visible sequence of successful queries.

The supplied observations and query projection are independent of the reported answer.
No database, model, scheduling context, or tool execution is required.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from agentlens.checks.fin_delivery import (
    Delivery,
    DeliverySpec,
    Facts,
    Issue,
    Ranking,
    Status,
    inspect_delivery,
)


@dataclass(frozen=True)
class Selection:
    metric: str
    alias: str
    higher: bool

    def __post_init__(self) -> None:
        if not self.metric or not self.alias or type(self.higher) is not bool:
            raise ValueError("expected a metric, year alias and explicit direction")


@dataclass(frozen=True)
class ScreenPlan:
    codes: tuple[str, str]
    start: int
    end: int
    steps: tuple[Selection, ...]
    metric: str
    pair: tuple[str, str]
    winner: Literal["lower", "higher"]

    def __post_init__(self) -> None:
        if (
            len(self.codes) != 2
            or not self.steps
            or not self.metric
            or len(self.pair) != 2
            or self.winner not in ("lower", "higher")
            or type(self.start) is not int
            or type(self.end) is not int
            or not 1 <= self.start <= self.end <= 9999 - len(self.steps)
        ):
            raise ValueError("invalid annual screening plan")
        self.delivery_spec()  # Check code, alias and column collisions here, before deriving facts.

    def delivery_spec(self) -> DeliverySpec:
        return DeliverySpec(
            codes=self.codes,
            value_fields=self.pair,
            unit="%",
            year_fields=tuple(s.alias for s in self.steps),
            ranking=Ranking(self.winner, self.pair[1], "min" if self.winner == "lower" else "max"),
        )


@dataclass(frozen=True)
class Observation:
    code: str
    report_date: date
    metric: str
    value: Decimal | int | None
    period: str = "annual"


@dataclass(frozen=True)
class ScreenStep:
    code: str
    step: int
    metric: str
    start: int | None
    end: int | None
    candidates: tuple[tuple[int, Decimal | None], ...]
    chosen: int | None


@dataclass(frozen=True)
class ScreenReference:
    plan: ScreenPlan
    rows: Facts
    steps: tuple[ScreenStep, ...]
    winner: str | None
    issues: tuple[Issue, ...]


@dataclass(frozen=True)
class QueryAudit:
    status: Status
    issues: tuple[Issue, ...]


def _number(value: object) -> Decimal | None:
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, Decimal) and value.is_finite():
        return value
    return None


def _pick(values: tuple[tuple[int, Decimal | None], ...], higher: bool) -> int | None:
    known = [(year, x) for year, x in values if x is not None]
    if not known or len(known) != len(values):
        return None
    # Candidate years are ascending. min/max preserve the first occurrence on ties.
    return (max if higher else min)(known, key=lambda cell: cell[1])[0]


def derive_screen(plan: ScreenPlan, observations: Iterable[Observation]) -> ScreenReference:
    """Select on original annual values. Partial windows never produce guesses downstream."""
    index: dict[tuple[str, str, int], list[Decimal | None]] = {}
    for item in observations:
        day = item.report_date
        if item.period == "annual" and (day.month, day.day) == (12, 31):
            key = (item.code, item.metric, day.year)
            index.setdefault(key, []).append(_number(item.value))

    issues: list[Issue] = []
    steps: list[ScreenStep] = []
    rows: dict[str, dict[str, Decimal | int]] = {}
    ranked: dict[str, Decimal] = {}
    for code in plan.codes:
        row: dict[str, Decimal | int] = {}
        rows[code] = row
        first: int | None = plan.start
        last: int | None = plan.end
        for i in range(len(plan.steps) + 1):
            choose = plan.steps[i] if i < len(plan.steps) else None
            metric = choose.metric if choose else plan.metric
            cells: list[tuple[int, Decimal | None]] = []
            if first is not None and last is not None:
                for year in range(first, last + 1):
                    matches = index.get((code, metric, year), [])
                    value = matches[0] if len(matches) == 1 else None
                    if value is None:
                        reason = (
                            "duplicate_observation" if len(matches) > 1 else "missing_observation"
                        )
                        issues.append(Issue("unknown", reason, f"{code}.{metric}.{year}"))
                    cells.append((year, value))
            selected = _pick(tuple(cells), choose.higher) if choose else None
            steps.append(ScreenStep(code, i + 1, metric, first, last, tuple(cells), selected))
            if choose:
                if selected is not None:
                    row[choose.alias] = selected
                first = selected
                last = selected + 1 if selected is not None else None
            elif cells:
                for field, (_, x) in zip(plan.pair, cells, strict=True):
                    if x is not None:
                        row[field] = x
                        if field == plan.pair[1]:
                            ranked[code] = x

    winner = None
    if len(ranked) == len(plan.codes):
        if len(set(ranked.values())) == 1:
            issues.append(Issue("unknown", "ambiguous_rank", plan.winner))
        else:
            winner = (max if plan.winner == "higher" else min)(ranked, key=ranked.__getitem__)
    return ScreenReference(plan, rows, tuple(steps), winner, tuple(issues))


def inspect_screen(answer: str | None, reference: ScreenReference) -> Delivery:
    """Keep the existing JSON, precision, missing evidence and delivery semantics."""
    return inspect_delivery(answer, reference.plan.delivery_spec(), reference.rows)


def inspect_calls(
    calls: Iterable[Mapping[str, object]] | None, reference: ScreenReference
) -> QueryAudit:
    """Check exact per-company order and shape, preserving arbitrary company interleavings.

    An absent log is unknown. A provided empty list records zero successful queries.
    This does not establish parallelism, tool failures, or whether a result was awaited.
    """
    if calls is None:
        return QueryAudit("review", (Issue("unknown", "missing_projection", "calls"),))
    issues: list[Issue] = []
    expected = {(s.code, s.step): s for s in reference.steps}
    counts = dict.fromkeys(reference.plan.codes, 0)
    for index, call in enumerate(calls):
        code = call.get("code")
        if not isinstance(code, str) or code not in counts:
            issues.append(Issue("content", "unexpected_code", f"calls[{index}].code"))
            continue
        counts[code] += 1
        target = expected.get((code, counts[code]))
        path = f"calls.{code}.{counts[code]}"
        if target is None:
            issues.append(Issue("content", "extra_call", path))
            continue
        fields = {
            "step": target.step,
            "metric": target.metric,
            "period": "annual",
            "start": target.start,
            "end": target.end,
        }
        if not call.keys() <= {"code", *fields}:
            issues.append(Issue("unknown", "projection_fields", path))
        for key, value in fields.items():
            observed = call.get(key)
            current = f"{path}.{key}"
            if value is None:
                issues.append(Issue("unknown", "unresolved_window", current))
            elif type(observed) is not type(value) or observed != value:
                issues.append(Issue("content", f"{key}_mismatch", current))
    for step in reference.steps:
        if step.step > counts[step.code]:
            issues.append(Issue("content", "missing_call", f"calls.{step.code}.{step.step}"))
    issues.sort(key=lambda x: x.area == "unknown")
    status: Status = "pass" if not issues else "review" if issues[0].area == "unknown" else "fail"
    return QueryAudit(status, tuple(issues))
