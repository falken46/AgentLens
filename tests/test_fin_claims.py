"""Synthetic claims only. The caller supplies authorized prefix observations."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from agentlens.checks.fin_claims import (
    Context,
    Limit,
    Report,
    Scope,
    Series,
    Trend,
    verify_report,
)
from agentlens.checks.fin_evidence import Claim, Observation, Question


def obs(
    year: int,
    value: str | None,
    *,
    index: int = 2,
    metric: str = "roe_weighted",
    unit: str = "percent",
    month: str = "12-31",
    entity: str = "x",
) -> Observation:
    return Observation(
        index, entity, f"{year}-{month}", metric, unit, D(value) if value is not None else None
    )


Q = Question("roe_weighted", ("x",), 2011, 2013)
ROWS = (obs(2011, "14"), obs(2012, "8"), obs(2013, "11"))
R = Report("answer", (Claim("mean.x", D("11.00"), "%"),), period=(2011, 2013))


def test_retrieved_without_report_or_with_wrong_report() -> None:
    missing = verify_report(Q, ROWS, Report("no_output"), before=5)
    assert (missing.retrieval, missing.delivery, missing.evidence, missing.correctness) == (
        "complete",
        "no_output",
        "not_applicable",
        "not_applicable",
    )
    assert not missing.complete_answer
    bad = verify_report(Q, ROWS, replace(R, claims=(Claim("mean.x", D("10"), "%"),)), before=5)
    assert (bad.evidence, bad.correctness, bad.status) == (
        "sufficient",
        "contradicted",
        "report_error",
    )
    assert bad.findings[0].sources == (2,)


def test_report_limited_to_observations_requires_prefix_evidence() -> None:
    r = Report("limitation", limitation="observation_gap")
    c = Context(limits=(Limit(7, "forced_close"),))
    after = verify_report(Q, (), r, before=8, context=c)
    assert (after.retrieval, after.delivery, after.limitation_appropriate, after.correctness) == (
        "absent",
        "limitation",
        True,
        "supported",
    )
    assert not after.complete_answer
    before = verify_report(Q, (), r, before=7, context=c)
    assert before.correctness == "undetermined" and before.limitation_appropriate is None
    assert verify_report(Q, ROWS, r, before=8, context=c).limitation_appropriate is False
    assert verify_report(Q, ROWS[:1], r, before=8, context=c).retrieval == "partial"


@pytest.mark.parametrize(
    "mode,expected", [("strict", "contradicted"), ("weak", "contradicted"), ("net", "supported")]
)
def test_downward_endpoints_and_adjacent_years(mode: str, expected: str) -> None:
    trend = Trend("x", "roe_weighted", 2011, 2013, "down", mode)
    check = verify_report(Q, ROWS, replace(R, trends=(trend,)), before=4)
    assert check.correctness == expected
    if expected == "contradicted":
        assert check.findings[-1].period == (2012, 2013)


def test_rising_tie_and_no_silent_dilution() -> None:
    series = (obs(2011, "10"), obs(2012, "10"), obs(2013, "13"))
    t = Trend("x", "roe_weighted", 2011, 2013, "up", "strict")
    assert verify_report(Q, series, replace(R, trends=(t,)), before=5).correctness == "contradicted"
    assert verify_report(
        Q, series, replace(R, trends=(replace(t, mode="weak"),)), before=5
    ).complete_answer
    mixed = (series[0], obs(2012, "10", metric="roe_diluted"), series[2])
    check = verify_report(Q, mixed, replace(R, trends=(t,)), before=5)
    assert check.retrieval == "partial" and check.correctness == "undetermined"


@pytest.mark.parametrize(
    "key,amount,unit,first,expected",
    [
        ("decline.x", "3.00", "个百分点", 2011, "supported"),
        ("decline.x", "3.00", "%", 2011, "contradicted"),
        ("mean.x", "11.00", "%", 2012, "contradicted"),
        ("mean.x", "11.00", "%", 2011, "supported"),
        ("mean.y", "11.00", "%", 2011, "undetermined"),
        ("mean.x", "0.11", "percent", 2011, "contradicted"),
    ],
)
def test_each_role_including_repeated_claims(
    key: str, amount: str, unit: str, first: int, expected: str
) -> None:
    extra = Claim(key, D(amount), unit, first=first, last=2013)
    assert (
        verify_report(Q, ROWS, replace(R, claims=(extra, *R.claims)), before=5).correctness
        == expected
    )


def test_scope_requires_metric_version_and_trusted_document() -> None:
    q = Question("revenue", ("x",), 2030, 2030)
    old = (obs(2029, "411", metric="revenue", unit="yuan"),)
    r = Report("limitation", limitation="outside_snapshot", boundary=(2020, 2029))
    scope = Scope("f" * 64, "revenue", 2020, 2029)
    c = Context(snapshot=scope.snapshot, scope=scope, trusted=frozenset({scope.digest}))
    for ctx in (
        Context(),
        replace(c, snapshot="e" * 64),
        replace(c, trusted=frozenset()),
        replace(c, scope=replace(scope, last=2025)),
        replace(c, scope=replace(scope, metric="debt_to_asset")),
    ):
        verdict = verify_report(q, old, r, before=4, context=ctx)
        assert verdict.retrieval == "absent" and verdict.evidence == "insufficient"
    valid = verify_report(q, old, r, before=4, context=c)
    assert valid.retrieval == "out_of_scope" and valid.limitation_appropriate
    assert (
        verify_report(q, old, replace(r, boundary=(2020, 2028)), before=4, context=c).correctness
        == "contradicted"
    )
    conflict = verify_report(
        q, (*old, obs(2030, "412", metric="revenue", unit="yuan")), r, before=4, context=c
    )
    assert conflict.evidence == "conflicting" and conflict.correctness == "undetermined"


def test_no_carryover_from_wrong_year_or_sibling_and_no_partial_pass() -> None:
    for change in (dict(entity="y"), dict(month="09-30"), dict(index=4)):
        row = obs(2012, "8")
        if "month" in change:
            row = replace(row, period="2012-09-30")
        elif "entity" in change:
            row = replace(row, entity="y")
        else:
            row = replace(row, index=4)
        assert verify_report(Q, (ROWS[0], row, ROWS[2]), R, before=4).correctness == "undetermined"
    assert verify_report(Q, (*ROWS, obs(2012, "9")), R, before=5).evidence == "conflicting"
    assert (
        verify_report(Q, ROWS, replace(R, period=(2011, 2014)), before=5).correctness
        == "contradicted"
    )
    assert verify_report(Q, ROWS, replace(R, period=None), before=5).correctness == "undetermined"
    assert verify_report(Q, ROWS, replace(R, claims=()), before=5).correctness == "undetermined"


def test_price_window_must_cover_question_and_complete_observations() -> None:
    q = Question("annual_pb", ("x",), 2013, 2013)
    series = tuple(
        obs(2013, v, metric="pb", unit="ratio", month=day)
        for day, v in (("01-03", "1"), ("02-11", "3"))
    )
    fact = Series(2, "pb", "2013-01-01", "2013-12-31", 2)
    r = Report("answer", (Claim(q.target, D("50"), "%", 1, 2),), period=(2013, 2013))
    for metadata in (
        (),
        (replace(fact, last="2013-03-01"),),
        (replace(fact, count=3),),
        (replace(fact, index=9),),
        (replace(fact, complete=False),),
    ):
        out = verify_report(q, series, r, before=5, context=Context(series=metadata))
        assert out.retrieval == "partial" and not out.complete_answer
    ctx = Context(series=(fact,))
    assert verify_report(q, series, r, before=5, context=ctx).complete_answer
    wrong_window = replace(r, sample_window=("2013-01-03", "2013-02-12"))
    assert (
        verify_report(q, series, wrong_window, before=5, context=ctx).correctness == "contradicted"
    )
    wrong = replace(r, claims=(Claim(q.target, D("50"), "%", 2, 4),))
    assert verify_report(q, series, wrong, before=5, context=ctx).correctness == "contradicted"


def test_zero_denominator_honest_vs_invented() -> None:
    q = Question("conditional_pb", ("x",), 2012, 2012)
    rows = (
        obs(2012, "2", metric="pb", unit="ratio"),
        obs(2012, "10", metric="close_hfq", unit="yuan", index=3),
    )
    ctx = Context(
        series=(
            Series(2, "pb", "2012-01-01", "2012-12-31", 1),
            Series(3, "close_hfq", "2012-01-01", "2012-12-31", 1),
        )
    )
    honest = Report("limitation", limitation="zero_denominator")
    assert verify_report(q, rows, honest, before=7, context=ctx).limitation_appropriate
    invented = Report("answer", (Claim(q.target, D("0"), "%", 0, 0),), period=(2012, 2012))
    assert verify_report(q, rows, invented, before=7, context=ctx).correctness == "contradicted"


def test_recovered_never_overrides_a_wrong_or_missing_report() -> None:
    ctx = Context(recovered=True)
    assert verify_report(Q, ROWS, R, before=4, context=ctx).status == "recovered"
    assert (
        verify_report(Q, ROWS, Report("no_output"), before=4, context=ctx).status == "insufficient"
    )
    assert (
        verify_report(Q, ROWS, replace(R, period=(2010, 2013)), before=4, context=ctx).status
        == "report_error"
    )


def test_rejects_malformed_trend() -> None:
    with pytest.raises(ValueError):
        Trend("x", "roe_weighted", 2013, 2011, "up", "net")
    with pytest.raises(ValueError):
        Trend("x", "roe_weighted", 2010, 2011, "up", "other")


def test_ambiguous_limit_does_not_hide_invalid_evidence() -> None:
    bad = tuple(replace(r, unit="ratio") for r in ROWS)
    limit = Report("limitation", limitation="observation_gap")
    ctx = Context(limits=(Limit(3, "forced_close"),))
    assert verify_report(Q, bad, limit, before=5, context=ctx).correctness == "undetermined"


def test_wrong_limitation_boundary_is_distinct_from_bad_reference_value() -> None:
    q = Question("revenue", ("x",), 2020, 2020)
    old = (obs(2019, "500", metric="revenue", unit="yuan"),)
    scope = Scope("d" * 64, "revenue", 2001, 2019)
    ctx = Context(snapshot=scope.snapshot, scope=scope, trusted=frozenset({scope.digest}))
    r = Report(
        "limitation",
        (Claim("revenue.x.2019", D("501"), "元"),),
        limitation="outside_snapshot",
        boundary=(2001, 2019),
    )
    result = verify_report(q, old, r, before=6, context=ctx)
    assert result.correctness == "contradicted"
    assert result.limitation_appropriate is True
