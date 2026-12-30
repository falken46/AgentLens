"""Synthetic arithmetic and prefix checks. No runner, model, labels or archived data."""

from decimal import Decimal as D

import pytest

from agentlens.checks.fin_evidence import (
    Claim,
    Observation,
    Question,
    assess,
    compare,
    recompute,
)


def row(
    index: int,
    year: int,
    value: str | None,
    *,
    entity: str = "e1",
    metric: str = "roe_weighted",
    unit: str = "percent",
    day: str = "12-31",
) -> Observation:
    return Observation(
        index, entity, f"{year}-{day}", metric, unit, None if value is None else D(value)
    )


def test_equal_weighting_uses_unrounded_means_and_separates_diluted() -> None:
    req = Question("roe_weighted", ("e1", "e2"), 2020, 2021)
    rows = (
        row(1, 2020, "10.004"),
        row(1, 2021, "10.004"),
        row(2, 2020, "90", metric="roe_diluted"),
        row(3, 2020, "20.005", entity="e2"),
        row(3, 2021, "20.005", entity="e2"),
    )
    b = recompute(req, rows, before=4)
    assert b.target == "group_mean"
    assert b.facts[b.target].value == D("15.0045")
    assert b.facts[b.target].sources == (1, 3)
    assert b.facts[b.target].denominator == 2
    assert compare(b, Claim("group_mean", D("15.00"), "%")) == "match"
    assert compare(b, Claim("group_mean", D("15.01"), "%")) == "value_mismatch"
    assert compare(b, Claim("group_mean", D("15.00"), "个百分点")) == "unit_mismatch"
    assert recompute(req, rows, before=3).gap == "incomplete_years"


@pytest.mark.parametrize("bad", [None, "missing", "conflicting", "wrong_unit", "quarter"])
def test_no_imputation_or_silent_duplicates(bad: str | None) -> None:
    req = Question("roe_weighted", ("e1",), 2021, 2022)
    rows = [row(1, 2021, "7")]
    if bad == "conflicting":
        rows.extend([row(1, 2022, "1"), row(2, 2022, "2")])
    elif bad == "quarter":
        rows.append(row(1, 2022, "6", day="09-30"))
    elif bad == "wrong_unit":
        rows.append(row(1, 2022, "7", unit="ratio"))
    elif bad is None:
        rows.append(row(1, 2022, None))
    b = recompute(req, rows, before=3)
    assert b.gap and b.target not in b.facts
    assert compare(b, Claim(b.target, D("7"), "%")) == "insufficient"


def test_endpoints_do_not_prove_monotonicity() -> None:
    req = Question("roe_weighted", ("e1",), 2020, 2022)
    b = recompute(req, [row(1, 2020, "20"), row(1, 2021, "4"), row(1, 2022, "7")], before=2)
    assert compare(b, Claim("decline.e1", D("13"), "个百分点")) == "match"
    assert compare(b, Claim("decline.e1", D("13"), "%")) == "unit_mismatch"
    assert b.reversals["e1"] == (2022,)
    assert assess(b, {"mean.e1": "match"}, reported=True, strict_decline=("e1",)) == "report_error"
    assert assess(b, {"mean.e1": "match"}, reported=True) == "no_error"


def price(i: int, y: int, d: int, num: str | None, metric: str = "pb") -> Observation:
    return row(
        i, y, num, day=f"01-{d:02}", metric=metric, unit="ratio" if metric == "pb" else "yuan"
    )


def test_annual_day_weighting_and_strict_bound() -> None:
    req = Question("annual_pb", ("e1",), 2020, 2021)
    rows = [price(3, 2020, 1, "1"), price(3, 2020, 2, "3"), price(3, 2020, 3, None)]
    rows.extend(price(3, 2021, i, "2") for i in range(1, 5))
    b = recompute(req, rows, before=4)
    x = b.facts[b.target]
    assert (x.numerator, x.denominator) == (1, 6)
    assert compare(b, Claim(b.target, D("16.67"), "%", 1, 6)) == "match"
    assert compare(b, Claim(b.target, D("16.67"), "%", 2, 12)) == "count_mismatch"
    assert compare(b, Claim(b.target, D("16.67"), "%", 1, 6, 2020, 2020)) == "period_mismatch"
    assert compare(b, Claim(b.target, D("25"), "%")) == "value_mismatch"
    assert recompute(req, rows[:-4], before=4).gap == "incomplete_years"


def test_condition_joins_before_thresholds_and_retains_denominator() -> None:
    req = Question("conditional_pb", ("e1",), 2020, 2020)
    pb = [price(2, 2020, i, x) for i, x in enumerate(["1", "3", "5", "7", "1000", None], 1)]
    close = [
        price(3, 2020, i, x, "close_hfq")
        for i, x in enumerate(["1", "9", "3", "7", None, "4000", "999"], 1)
    ]
    b = recompute(req, pb + close, before=4)
    assert b.facts["pb_median"].value == D(4)
    assert b.facts["close_mean"].value == D(5)
    assert compare(b, Claim(b.target, D("50.00"), "%", 1, 2)) == "match"
    assert recompute(req, pb + close[:1], before=4).gap == "zero_denominator"
    assert recompute(req, pb + close, before=3).gap is not None
    assert recompute(req, pb + close + pb[:1], before=4).gap == "duplicate_date"


def test_snapshot_scope_is_independent_of_last_query_year() -> None:
    req = Question("revenue", ("e1",), 2024, 2024)
    rows = [row(2, 2023, "3212345678", metric="revenue", unit="yuan")]
    b = recompute(req, rows, before=3)
    assert assess(b, {}, reported=True, abstained=True) == "insufficient"
    outside = recompute(req, rows, before=3, coverage=(2020, 2023))
    assert assess(outside, {}, reported=True, abstained=True) == "no_error"
    assert assess(outside, {}, reported=False, abstained=True) == "insufficient"
    assert compare(outside, Claim("revenue.e1.2023", D("32.12"), "亿元")) == "match"
    assert compare(outside, Claim("revenue.e1.2023", D("32.12"), "元")) == "value_mismatch"
    assert assess(outside, {outside.target: "insufficient"}, reported=True) == "report_error"


def test_use_only_prefix_and_explicit_recovery() -> None:
    req = Question("debt_to_asset", ("e1",), 2023, 2023)
    b = recompute(
        req,
        [row(4, 2023, "3.355", metric="debt_to_asset"), row(8, 2023, "1", metric="debt_to_asset")],
        before=8,
    )
    assert compare(b, Claim(b.target, D("3.36"), "%")) == "match"
    assert assess(b, {}, reported=True) == "insufficient"
    assert assess(b, {b.target: "match"}, reported=True, recovered=True) == "recovered"
    assert assess(b, {b.target: "value_mismatch"}, reported=True, recovered=True) == "report_error"
    assert assess(b, {b.target: "match"}, reported=False) == "insufficient"


def test_percent_code_is_not_a_ratio_or_a_percentage_point() -> None:
    q = Question("debt_to_asset", ("e1",), 2020, 2020)
    b = recompute(q, [row(1, 2020, "42.63", metric="debt_to_asset")], before=2)
    assert compare(b, Claim(b.target, D("42.63"), "percent")) == "match"
    assert compare(b, Claim(b.target, D(".4263"), "percent")) == "value_mismatch"
    assert compare(b, Claim(b.target, D("42.63"), "ratio")) == "unit_mismatch"
