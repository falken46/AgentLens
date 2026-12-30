"""Localize reported values among explicitly selected, visible annual cells.

A matching source is a possible correspondence, not evidence of how an answer was produced.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, localcontext


@dataclass(frozen=True)
class Target:
    code: str
    field: str
    year: int
    metric: str
    unit: str


@dataclass(frozen=True)
class Evidence:
    code: str
    year: int
    metric: str
    unit: str
    value: Decimal | int | None
    position: int


@dataclass(frozen=True)
class Claim:
    code: str
    field: str
    value: Decimal | int | None
    year: int | None = None


@dataclass(frozen=True)
class Finding:
    code: str
    field: str
    pattern: str
    value_ok: bool | None = None
    year_ok: bool | None = None
    expected: Evidence | None = None
    candidates: tuple[Evidence, ...] = ()
    reciprocal: bool = False


def _source(item: Evidence | Target) -> tuple[str, int, str, str]:
    return item.code, item.year, item.metric, item.unit


def _number(x: object) -> Decimal | None:
    if type(x) is int and x.bit_length() <= 850:
        return Decimal(x)
    if (
        isinstance(x, Decimal)
        and x.is_finite()
        and abs(x.adjusted()) <= 256
        and len(x.as_tuple().digits) <= 256
    ):
        return x
    return None


def _display(record: Evidence, places: int | None) -> Decimal | None:
    value = _number(record.value)
    if value is None or places is None:
        return value
    with localcontext() as ctx:
        ctx.prec = 1024
        return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def inspect_alignment(
    targets: Iterable[Target],
    evidence: Iterable[Evidence],
    claims: Iterable[Claim],
    *,
    before: int,
    places: int | None = 2,
) -> tuple[Finding, ...]:
    """Compare fixed cells in one report using observations strictly before its position.

    The caller selects a trusted scope, metric and unit per field. Set places=None for
    raw observations. A unique one-way match is never called a reciprocal exchange.
    """
    slots = tuple(targets)
    labels = {(t.code, t.field) for t in slots}
    keys = {_source(t) for t in slots}
    if (
        not slots
        or len(labels) != len(slots)
        or len(keys) != len(slots)
        or any(
            not all((x.code, x.metric, x.unit, x.field))
            or type(x.year) is not int
            or not 1 <= x.year <= 9999
            for x in slots
        )
        or type(before) is not int
        or before < 1
        or (places is not None and (type(places) is not int or not 0 <= places <= 30))
    ):
        raise ValueError(
            "expected unique fields, unique annual sources and a valid report position"
        )
    groups: dict[tuple[str, int, str, str], list[Evidence]] = defaultdict(list)
    for row in evidence:
        if (
            type(row.position) is int
            and 0 < row.position < before
            and type(row.year) is int
            and _source(row) in keys
        ):
            groups[_source(row)].append(row)
    entries: dict[tuple[str, str], list[Claim]] = defaultdict(list)
    for c in claims:
        entries[c.code, c.field].append(c)
    basis: dict[Target, Evidence] = {}
    for t in slots:
        found = groups[_source(t)]
        if len(found) == 1 and _number(found[0].value) is not None:
            basis[t] = found[0]
    out: dict[Target, Finding] = {}
    match: dict[Target, Target] = {}
    for t in slots:
        data = entries.get((t.code, t.field), [])
        expected = basis.get(t)
        if len(data) != 1:
            out[t] = Finding(
                t.code, t.field, "duplicate_claim" if data else "missing_claim", expected=expected
            )
            continue
        claim = data[0]
        year_ok = None if claim.year is None else type(claim.year) is int and claim.year == t.year
        number = _number(claim.value)
        if number is None:
            out[t] = Finding(t.code, t.field, "invalid_claim", year_ok=year_ok, expected=expected)
            continue
        peers = [a for a in slots if a.metric == t.metric and a.unit == t.unit]
        choices = [a for a in peers if a in basis and _display(basis[a], places) == number]
        value_ok = None if expected is None else t in choices
        if len(groups[_source(t)]) > 1:
            pattern = "conflict"
        elif any(a not in basis for a in peers):
            pattern = "incomplete"
        elif not choices:
            pattern = "unmatched"
        elif len(choices) > 1:
            pattern = "ambiguous"
        elif value_ok:
            pattern = "year_label" if year_ok is False else "aligned"
        else:
            other = choices[0]
            match[t] = other
            if t.code == other.code:
                pattern = "other_year"
            else:
                pattern = "other_company" if t.year == other.year else "other_company_year"
        out[t] = Finding(
            t.code, t.field, pattern, value_ok, year_ok, expected, tuple(basis[a] for a in choices)
        )
    for t, other in match.items():
        if match.get(other) == t:
            out[t] = replace(out[t], reciprocal=True)
    extras = [Finding(c, k, "unexpected_claim") for c, k in entries.keys() - labels]
    return (*out.values(), *sorted(extras, key=lambda f: (f.code, f.field)))
