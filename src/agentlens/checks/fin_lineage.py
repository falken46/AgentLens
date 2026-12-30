"""Verify changes, explicit missing rows and source evidence independently of final values."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from agentlens.checks.fin_delivery import (
    Delivery,
    Issue,
    NumberCheck,
    Status,
    has_tool_markup,
)
from agentlens.checks.fin_screen import Observation, QueryAudit, ScreenReference, ScreenStep


@dataclass(frozen=True)
class ChangePlan:
    codes: tuple[str, str]
    metric: str
    start: int
    end: int

    def __post_init__(self) -> None:
        if (
            len(set(self.codes)) != 2
            or len(self.codes) != 2
            or not all(re.fullmatch(r"[0-9]{6}", x) for x in self.codes)
            or not self.metric
            or self.metric in {"code", "report_date"}
            or type(self.start) is not int
            or type(self.end) is not int
            or not 1 <= self.start < self.end <= 9999
            or self.end != self.start + 1
        ):
            raise ValueError("invalid annual change plan")


@dataclass(frozen=True)
class ChangeReference:
    plan: ChangePlan
    rows: Mapping[str, Mapping[str, Decimal | None]]
    steps: tuple[ScreenStep, ...]
    absent: frozenset[tuple[str, int]]
    winner: str | None
    rank_known: bool


@dataclass(frozen=True)
class Formula:
    """An explicit ordered formula trace. Never inferred from numeric coincidences."""

    op: str
    first: Observation
    second: Observation
    rounded_first: bool = False


def _raw(value: object) -> Decimal | None:
    if type(value) is int and value.bit_length() <= 850:
        return Decimal(value)
    if (
        isinstance(value, Decimal)
        and value.is_finite()
        and abs(value.adjusted()) <= 256
        and len(value.as_tuple().digits) <= 256
    ):
        return value
    return None


def derive_change(
    plan: ChangePlan,
    observations: Iterable[Observation],
    *,
    absent: frozenset[tuple[str, int]] = frozenset(),
) -> ChangeReference:
    """Missing task evidence stays unknown unless a row is explicitly absent or null."""
    index: dict[tuple[str, int], list[Observation]] = {}
    for x in observations:
        if (
            x.metric == plan.metric
            and x.period == "annual"
            and (x.report_date.month, x.report_date.day) == (12, 31)
        ):
            index.setdefault((x.code, x.report_date.year), []).append(x)
    rows: dict[str, dict[str, Decimal | None]] = {}
    steps = []
    changes = {}
    known = True
    for code in plan.codes:
        row: dict[str, Decimal | None] = {}
        rows[code] = row
        cells = []
        for key, year in (("base", plan.start), ("next", plan.end)):
            matches = index.get((code, year), [])
            if (code, year) in absent:
                if not matches:
                    row[key] = None
            elif len(matches) == 1:
                value = matches[0].value
                raw = _raw(value)
                if raw is not None or value is None:
                    row[key] = raw
            cells.append((year, row.get(key)))
        steps.append(ScreenStep(code, 1, plan.metric, plan.start, plan.end, tuple(cells), None))
        if None in row.values():
            row["delta"] = None
        elif len(row) == 2:
            a, b = row["base"], row["next"]
            assert a is not None and b is not None
            with localcontext() as ctx:
                ctx.prec = 1024
                row["delta"] = changes[code] = b - a
        else:
            known = False
    winner = None
    if len(changes) == 2:
        if len(set(changes.values())) == 2:
            winner = max(changes, key=changes.__getitem__)
        else:
            known = False
    elif any("delta" in row and row["delta"] is None for row in rows.values()):
        known = True
    return ChangeReference(plan, rows, tuple(steps), absent, winner, known)


def _audit(issues: list[Issue]) -> QueryAudit:
    issues.sort(key=lambda z: z.area == "unknown")
    result: Status = "pass" if not issues else "review" if issues[0].area == "unknown" else "fail"
    return QueryAudit(result, tuple(issues))


def inspect_formula(code: str, formula: Formula | None, ref: ChangeReference) -> QueryAudit:
    """Require the raw next-minus-base expression only when operands are observable."""
    if formula is None:
        return _audit([Issue("unknown", "unobserved_calculation", code)])
    if code not in ref.rows or formula.op != "subtract" or formula.rounded_first:
        return _audit([Issue("content", "wrong_calculation", code)])
    issues = []
    for key, year, arg in (
        ("next", ref.plan.end, formula.first),
        ("base", ref.plan.start, formula.second),
    ):
        path = f"{code}.{key}"
        if (
            arg.code != code
            or arg.metric != ref.plan.metric
            or arg.period != "annual"
            or arg.report_date != date(year, 12, 31)
        ):
            issues.append(Issue("content", "wrong_operand_source", path))
        elif key not in ref.rows[code]:
            issues.append(Issue("unknown", "missing_basis", path))
        elif ref.rows[code][key] is None or _raw(arg.value) != ref.rows[code][key]:
            issues.append(Issue("content", "wrong_operand_value", path))
    return _audit(issues)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(items)
    if len(items) != len(values):
        raise ValueError("duplicate key")
    return values


def _literal(text: str) -> Decimal:
    if len(text) > 128 or not re.fullmatch(r"-?[0-9]+\.[0-9]+", text):
        raise ValueError("invalid decimal")
    return Decimal(text)


def _field(
    path: str,
    value: object,
    target: Decimal | None,
    issues: list[Issue],
    numbers: list[NumberCheck],
) -> None:
    if value is None:
        issues.append(Issue("content", "required_value_missing", path))
        return
    val = _raw(value)
    if val is None:
        issues.append(Issue("format", "number_type", path))
        issues.append(Issue("content", "number_required", path))
        return
    with localcontext() as ctx:
        ctx.prec = 1024
        rounded = (
            target.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if target is not None else None
        )
        error = abs(val - target) if target is not None else None
    scale_ok = val.as_tuple().exponent == -2
    match = rounded == val if rounded is not None else None
    numbers.append(NumberCheck(path, val, target, rounded, error, scale_ok, match))
    if not scale_ok:
        issues.append(Issue("format", "decimal_places", path))
    if match is False:
        issues.append(Issue("content", "numeric_mismatch", path))


def inspect_change(answer: str | None, ref: ChangeReference) -> Delivery:
    """Check required nullable fields, exact two-place rounding and winner separately."""
    if answer is None or not answer.strip():
        return Delivery(
            "fail", "empty", False, False, None, (Issue("format", "no_delivery", "$"),), ()
        )
    issues: list[Issue] = []
    numbers: list[NumberCheck] = []
    fenced = re.fullmatch(r"\s*(\x60{3,}|~{3,})(?:json)?\s*\n(.*?)\n\1\s*", answer, re.S | re.I)
    if fenced:
        issues.append(Issue("format", "fenced_json", "$"))
    try:
        data = json.loads(
            fenced[2] if fenced else answer,
            parse_float=_literal,
            parse_constant=_literal,
            object_pairs_hook=_unique,
        )
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        if has_tool_markup(answer):
            return Delivery(
                "fail",
                "tool_markup",
                False,
                False,
                None,
                (Issue("format", "tool_markup", "$"),),
                (),
            )
        return Delivery(
            "fail", "unparsed", False, None, None, (Issue("format", "invalid_report", "$"),), ()
        )
    if data.keys() != {"rows", "unit", "higher"}:
        issues.append(Issue("format", "report_fields", "$"))
    if not isinstance(data.get("unit"), str):
        issues.append(Issue("format", "unit_type", "unit"))
    rank = data.get("higher")
    if rank is not None and (not isinstance(rank, str) or not re.fullmatch(r"[0-9]{6}", rank)):
        issues.append(Issue("format", "rank_type", "higher"))
    if data.get("unit") != "百分点":
        issues.append(Issue("content", "unit_mismatch", "unit"))
    seen: set[str] = set()
    numeric_complete = True
    for row in data["rows"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("code"), str)
            or row["code"] not in ref.rows
            or row["code"] in seen
        ):
            issues.append(Issue("format", "invalid_entity", "rows"))
            issues.append(Issue("content", "entity_mismatch", "rows"))
            continue
        code = row["code"]
        seen.add(code)
        source = ref.rows[code]
        if row.keys() != {"code", "base", "next", "delta"}:
            issues.append(Issue("format", "row_fields", f"rows.{code}"))
        for key in ("base", "next", "delta"):
            path = f"rows.{code}.{key}"
            if key not in row:
                issues.append(Issue("content", "missing_field", path))
                numeric_complete = False
            elif key not in source:
                issues.append(Issue("unknown", "missing_reference", path))
                if row[key] is not None:
                    _field(path, row[key], None, issues, numbers)
            elif source[key] is None:
                if row[key] is not None:
                    issues.append(Issue("content", "null_required", path))
                    substitute = _raw(row[key])
                    if substitute is None:
                        issues.append(Issue("format", "number_type", path))
                    elif substitute.as_tuple().exponent != -2:
                        issues.append(Issue("format", "decimal_places", path))
                    numeric_complete = False
            else:
                before = len(numbers)
                _field(path, row[key], source[key], issues, numbers)
                numeric_complete &= len(numbers) > before
    if seen != set(ref.plan.codes):
        issues.extend(
            [Issue("format", "entity_missing", "rows"), Issue("content", "entity_mismatch", "rows")]
        )
        numeric_complete = False
    if "higher" not in data:
        issues.append(Issue("content", "missing_field", "higher"))
    elif not ref.rank_known:
        issues.append(Issue("unknown", "rank_unknown", "higher"))
    elif data["higher"] != ref.winner:
        issues.append(
            Issue("content", "null_required" if ref.winner is None else "rank_mismatch", "higher")
        )
    status = _audit(issues).status
    areas = {x.area for x in issues}
    content = False if "content" in areas else None if "unknown" in areas else True
    precision: bool | None = all(n.scale_ok and n.within_tolerance is not False for n in numbers)
    if not numeric_complete:
        precision = False
    elif precision and (not numbers or any(i.code == "missing_reference" for i in issues)):
        precision = None
    return Delivery(
        status, "report", "format" not in areas, content, precision, tuple(issues), tuple(numbers)
    )


def _check_rows(
    payload: object, step: ScreenStep, ref: ScreenReference | ChangeReference, path: str
) -> list[Issue]:
    if not isinstance(payload, list):
        return [Issue("unknown", "missing_rows_projection", path)]
    if step.start is None or step.end is None:
        return [Issue("unknown", "unknown_window", path)]
    expected = {}
    unknown: set[str] = set()
    issues = []
    for year, val in step.candidates:
        if isinstance(ref, ChangeReference):
            key = "base" if year == ref.plan.start else "next"
            if key not in ref.rows[step.code]:
                unknown.add(date(year, 12, 31).isoformat())
                issues.append(Issue("unknown", "unknown_source", f"{path}.{year}"))
                continue
            if (step.code, year) in ref.absent:
                continue
        elif val is None:
            unknown.add(date(year, 12, 31).isoformat())
            issues.append(Issue("unknown", "unknown_source", f"{path}.{year}"))
            continue
        expected[date(year, 12, 31).isoformat()] = val
    seen = set()
    for index, cell in enumerate(payload):
        point = f"{path}[{index}]"
        if not isinstance(cell, dict) or cell.keys() != {"code", "report_date", step.metric}:
            issues.append(Issue("content", "source_columns", point))
            continue
        if cell["code"] != step.code:
            issues.append(Issue("content", "source_company", point))
        day = cell["report_date"]
        if not isinstance(day, str) or day in seen:
            issues.append(Issue("content", "source_date", point))
            continue
        seen.add(day)
        if day not in expected:
            if day not in unknown:
                issues.append(Issue("content", "unexpected_row", point))
            continue
        observed = cell[step.metric]
        val = expected[day]
        if observed is not None if val is None else _raw(observed) != val:
            issues.append(Issue("content", "source_value", f"{point}.{step.metric}"))
    for day in sorted(expected.keys() - seen):
        issues.append(Issue("content", "missing_row", f"{path}.{day}"))
    return issues


def inspect_query_rows(
    calls: Iterable[Mapping[str, object]] | None, ref: ScreenReference | ChangeReference
) -> QueryAudit:
    """Require exact successful per-company queries and raw rows, ignoring row order."""
    if calls is None:
        return _audit([Issue("unknown", "missing_projection", "calls")])
    counts = dict.fromkeys(ref.plan.codes, 0)
    expected = {(s.code, s.step): s for s in ref.steps}
    issues = []
    for index, call in enumerate(calls):
        code = call.get("code")
        if not isinstance(code, str) or code not in counts:
            issues.append(Issue("content", "unexpected_code", f"calls[{index}].code"))
            continue
        counts[code] += 1
        step = expected.get((code, counts[code]))
        path = f"calls.{code}.{counts[code]}"
        if step is None:
            issues.append(Issue("content", "extra_call", path))
            continue
        fields = {
            "step": step.step,
            "metric": step.metric,
            "start": step.start,
            "end": step.end,
            "period": "annual",
        }
        if not call.keys() <= {"code", "rows", *fields}:
            issues.append(Issue("unknown", "projection_fields", path))
        for key, required in fields.items():
            observed = call.get(key)
            if required is None:
                issues.append(Issue("unknown", "unknown_window", f"{path}.{key}"))
            elif type(observed) is not type(required) or observed != required:
                issues.append(Issue("content", f"{key}_mismatch", f"{path}.{key}"))
        issues.extend(_check_rows(call.get("rows"), step, ref, f"{path}.rows"))
    for s in ref.steps:
        if counts[s.code] < s.step:
            issues.append(Issue("content", "missing_call", f"calls.{s.code}.{s.step}"))
    return _audit(issues)
