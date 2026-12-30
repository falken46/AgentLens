"""Offline validation of a delivered financial table against independently supplied facts.

This checks the final response. It never executes markup or infers tool activity.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any, Literal
from unicodedata import normalize

Facts = Mapping[str, Mapping[str, object]]
Status = Literal["pass", "fail", "review"]
Kind = Literal["report", "empty", "tool_markup", "unparsed"]
CODE = re.compile(r"[0-9]{6}")


@dataclass(frozen=True)
class Ranking:
    key: str
    field: str
    order: Literal["min", "max"]


@dataclass(frozen=True)
class DeliverySpec:
    codes: tuple[str, ...]
    value_fields: tuple[str, ...]
    unit: str
    year_fields: tuple[str, ...] = ()
    metric: str | None = None
    trend: tuple[str, str] | None = None
    ranking: Ranking | None = None
    places: int = 2
    tolerance: Decimal = Decimal("0.00500001")

    def __post_init__(self) -> None:
        if (
            not self.codes
            or len(set(self.codes)) != len(self.codes)
            or any(not CODE.fullmatch(x) for x in self.codes)
        ):
            raise ValueError("expected distinct six-digit entity codes")
        names = self.value_fields + self.year_fields
        if (
            not self.value_fields
            or len(set(names)) != len(names)
            or any(not x or x in {"code", "trend"} for x in names)
        ):
            raise ValueError("invalid or duplicate row fields")
        if not self.unit or self.metric == "":
            raise ValueError("missing metric or unit")
        if self.trend and (
            len(set(self.trend)) != 2 or not set(self.trend) <= set(self.value_fields)
        ):
            raise ValueError("invalid trend fields")
        if self.ranking:
            r = self.ranking
            if (
                not r.key
                or r.key in {"metric", "unit", "rows"}
                or r.field not in self.value_fields
                or r.order not in ("min", "max")
            ):
                raise ValueError("invalid ranking")
        if type(self.places) is not int or not 0 <= self.places <= 30:
            raise ValueError("invalid decimal places")
        if (
            not isinstance(self.tolerance, Decimal)
            or not self.tolerance.is_finite()
            or self.tolerance < 0
        ):
            raise ValueError("expected a finite nonnegative Decimal tolerance")


@dataclass(frozen=True)
class Issue:
    area: Literal["format", "content", "unknown"]
    code: str
    path: str


@dataclass(frozen=True)
class NumberCheck:
    path: str
    observed: Decimal
    reference: Decimal | None
    expected: Decimal | None
    error: Decimal | None
    scale_ok: bool
    within_tolerance: bool | None


@dataclass(frozen=True)
class Delivery:
    status: Status
    kind: Kind
    format_ok: bool
    content_ok: bool | None
    precision_ok: bool | None
    issues: tuple[Issue, ...]
    numbers: tuple[NumberCheck, ...]

    @property
    def problem(self) -> str | None:
        return self.issues[0].code if self.issues else None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def _literal(token: str) -> Decimal:
    if len(token) > 128 or "e" in token.lower() or not re.fullmatch(r"-?[0-9]+\.[0-9]+", token):
        raise ValueError("expected a plain decimal")
    return Decimal(token)


def _decode(text: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(
            text, object_pairs_hook=_unique, parse_float=_literal, parse_constant=_literal
        )
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _request(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    fn = obj.get("function", obj)
    return (
        isinstance(fn, dict)
        and isinstance(fn.get("name"), str)
        and bool(fn["name"])
        and "arguments" in fn
    )


def _unquoted(text: str) -> str:
    fence = ""
    closing = ""
    quotes = {"“": "”", "「": "」", "『": "』", '"': '"', "<blockquote>": "</blockquote>"}
    out = []
    for line in normalize("NFKC", text).splitlines():
        if line.expandtabs(4).startswith("    "):
            continue
        line = line.strip()
        if closing:
            if line.endswith(closing):
                closing = ""
            continue
        if fence:
            if line.startswith(fence) and not line.strip(fence[0] + " \t"):
                fence = ""
            continue
        mark = re.match(r"(?:\x60{3,}|~{3,})", line)
        if mark:
            fence = mark[0]
            continue
        if line in quotes:
            closing = quotes[line]
            continue
        if not line.startswith(">"):
            out.append(line)
    return "\n".join(out)


def has_tool_markup(text: str) -> bool:
    """Recognize explicit request envelopes, not words, code examples or JSON citations."""
    obj = _decode(text)
    if obj is not None:
        calls = obj.get("tool_calls")
        return "rows" not in obj and (
            _request(obj.get("function_call"))
            or (isinstance(calls, list) and any(_request(x) for x in calls))
        )
    visible = _unquoted(text)
    if re.search(
        r"(?im)^<(?:\|+DSML\|+\s+)?(?:calls|function_calls|tool_calls)>\s*<(?:\|+DSML\|+\s+)?invoke\s+name\s*=",
        visible,
    ):
        return True
    return any(
        _request(_decode(m[1]))
        for m in re.finditer(r"(?ims)^<tool_call>\s*(.*?)</tool_call>", visible)
    )


def _fact(facts: Facts, code: str, key: str) -> Decimal | None:
    x = facts.get(code, {}).get(key)
    if isinstance(x, int) and not isinstance(x, bool):
        x = Decimal(x)
    if not isinstance(x, Decimal) or not x.is_finite():
        return None
    if abs(x.adjusted()) > 256 or len(x.as_tuple().digits) > 256:
        return None
    return x


def _number(
    path: str, observed: Decimal, target: Decimal | None, spec: DeliverySpec
) -> NumberCheck:
    correct_places = observed.as_tuple().exponent == -spec.places
    if target is None:
        return NumberCheck(path, observed, None, None, None, correct_places, None)
    # Compare to the unrounded reference. The rounded display is diagnostic only.
    with localcontext() as ctx:
        ctx.prec = 1024
        error = abs(observed - target)
        rounded = target.quantize(Decimal(1).scaleb(-spec.places), rounding=ROUND_HALF_UP)
    return NumberCheck(
        path, observed, target, rounded, error, correct_places, error <= spec.tolerance
    )


def _compare_row(
    spec: DeliverySpec,
    code: str,
    row: dict[str, Any],
    facts: Facts,
    issues: list[Issue],
    numbers: list[NumberCheck],
) -> None:
    root = f"rows.{code}"
    expected = {"code", *spec.year_fields, *spec.value_fields}
    if spec.trend:
        expected.add("trend")
    if row.keys() != expected:
        issues.extend(
            [Issue("format", "row_fields", root), Issue("unknown", "unverified_fields", root)]
        )
    for key in spec.year_fields:
        path = f"{root}.{key}"
        observed = row.get(key)
        target = _fact(facts, code, key)
        if type(observed) is not int:
            issues.append(Issue("format", "year_type", path))
            issues.append(Issue("content", "year_required", path))
        elif target is None or target != target.to_integral_value():
            issues.append(Issue("unknown", "missing_reference", path))
        elif observed != target:
            issues.append(Issue("content", "year_mismatch", path))
    for key in spec.value_fields:
        path = f"{root}.{key}"
        value = row.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, Decimal))
            or (isinstance(value, int) and value.bit_length() > 425)
        ):
            issues.extend(
                [Issue("format", "number_type", path), Issue("content", "number_required", path)]
            )
            continue
        check = _number(path, Decimal(value), _fact(facts, code, key), spec)
        numbers.append(check)
        if not check.scale_ok:
            issues.append(Issue("format", "decimal_places", path))
        if check.within_tolerance is None:
            issues.append(Issue("unknown", "missing_reference", path))
        elif not check.within_tolerance:
            issues.append(Issue("content", "numeric_mismatch", path))
    if spec.trend:
        a, b = (_fact(facts, code, key) for key in spec.trend)
        path = f"{root}.trend"
        if not isinstance(row.get("trend"), str):
            issues.append(Issue("format", "trend_type", path))
        if a is None or b is None or a == b:
            issues.append(Issue("unknown", "ambiguous_trend", path))
        elif row.get("trend") != ("上升" if b > a else "下降"):
            issues.append(Issue("content", "trend_mismatch", path))


def _rank(spec: DeliverySpec, obj: dict[str, Any], facts: Facts, issues: list[Issue]) -> None:
    rank = spec.ranking
    if not rank:
        return
    reported = obj.get(rank.key)
    if not isinstance(reported, str) or not CODE.fullmatch(reported):
        issues.append(Issue("format", "rank_type", rank.key))
    values = {}
    for code in spec.codes:
        x = _fact(facts, code, rank.field)
        if x is None:
            issues.append(Issue("unknown", "missing_rank_source", rank.key))
            return
        values[code] = x
    extreme = (min if rank.order == "min" else max)(values.values())
    candidates = [code for code, v in values.items() if v == extreme]
    if reported not in candidates:
        issues.append(Issue("content", "rank_mismatch", rank.key))
    elif len(candidates) > 1:
        issues.append(Issue("unknown", "ambiguous_rank", rank.key))


def _reject(kind: Kind, problem: str, content: bool | None) -> Delivery:
    return Delivery("fail", kind, False, content, None, (Issue("format", problem, "$"),), ())


def inspect_delivery(answer: str | None, spec: DeliverySpec, facts: Facts) -> Delivery:
    """Verify a single JSON object. A missing or conflicting basis cannot earn a pass."""
    if answer is None or not answer.strip():
        return _reject("empty", "no_delivery", False)
    issues: list[Issue] = []
    numbers: list[NumberCheck] = []
    fenced = re.fullmatch(r"\s*(\x60{3,}|~{3,})(?:json)?\s*\n(.*?)\n\1\s*", answer, re.S | re.I)
    if fenced:
        issues.append(Issue("format", "fenced_json", "$"))
    obj = _decode(fenced[2] if fenced else answer)
    if obj is None or "rows" not in obj:
        if has_tool_markup(answer):
            return _reject("tool_markup", "tool_markup", False)
        return _reject("unparsed", "invalid_report", None)
    required = {"rows", "unit"}
    if spec.metric is not None:
        required.add("metric")
    if spec.ranking:
        required.add(spec.ranking.key)
    if obj.keys() != required:
        issues.extend(
            [Issue("format", "report_fields", "$"), Issue("unknown", "unverified_fields", "$")]
        )
    for field, expected in (("metric", spec.metric), ("unit", spec.unit)):
        if expected is None:
            continue
        if not isinstance(obj.get(field), str):
            issues.append(Issue("format", "text_required", field))
        if obj.get(field) != expected:
            issues.append(Issue("content", field + "_mismatch", field))
    rows = obj["rows"]
    if not isinstance(rows, list):
        return _reject("unparsed", "rows_required", None)
    by_code: dict[str, dict[str, Any]] = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("code"), str)
            or not CODE.fullmatch(row["code"])
        ):
            return _reject("report", "invalid_code", False)
        code = row["code"]
        if code in by_code:
            return _reject("report", "duplicate_code", False)
        by_code[code] = row
    if set(by_code) != set(spec.codes):
        return _reject("report", "entity_mismatch", False)
    for code in spec.codes:
        _compare_row(spec, code, by_code[code], facts, issues, numbers)
    _rank(spec, obj, facts, issues)
    issues.sort(key=lambda x: x.area == "unknown")
    areas = {x.area for x in issues}
    fmt = "format" not in areas
    content = False if "content" in areas else None if "unknown" in areas else True
    precision: bool | None = True
    if len(numbers) != len(spec.codes) * len(spec.value_fields) or any(
        not x.scale_ok or x.within_tolerance is False for x in numbers
    ):
        precision = False
    elif any(x.within_tolerance is None for x in numbers):
        precision = None
    status: Status = (
        "fail" if not fmt or content is False else "review" if content is None else "pass"
    )
    return Delivery(status, "report", fmt, content, precision, tuple(issues), tuple(numbers))
