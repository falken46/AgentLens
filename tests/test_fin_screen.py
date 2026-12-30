"""Synthetic annual chains with known values, including ambiguous or missing evidence."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest

from agentlens.checks.fin_screen import (
    Observation,
    ScreenPlan,
    Selection,
    derive_screen,
    inspect_calls,
    inspect_screen,
)

CODES = ("000001", "000002")
PLAN = ScreenPlan(
    CODES,
    2015,
    2017,
    (Selection("stability", "P", False), Selection("profit", "Q", True)),
    "ratio",
    ("left", "right"),
    "lower",
)
ANSWER = (
    '{"rows":[{"code":"000001","P":2016,"Q":2017,"left":-3.01,"right":10.00},'
    '{"code":"000002","P":2016,"Q":2017,"left":-3.01,"right":10.00}],'
    '"lower":"000002","unit":"%"}'
)


def observations() -> list[Observation]:
    return [
        Observation(code, date(y, 12, 31), column, value)
        for code, next_ratio in zip(CODES, (D("10.001"), D("9.999")), strict=True)
        for column, y, value in (
            ("stability", 2015, 5),
            ("stability", 2016, 1),
            ("stability", 2017, 1),
            ("profit", 2016, D("-2")),
            ("profit", 2017, D("-1")),
            ("ratio", 2017, D("-3.006")),
            ("ratio", 2018, next_ratio),
        )
    ]


def queries() -> list[dict[str, Any]]:
    return [
        dict(code=code, step=n, metric=m, period="annual", start=a, end=b)
        for n, m, a, b in (
            (1, "stability", 2015, 2017),
            (2, "profit", 2016, 2017),
            (3, "ratio", 2017, 2018),
        )
        for code in CODES
    ]


def test_earliest_extreme_then_next_window_with_negative_values() -> None:
    ref = derive_screen(PLAN, reversed(observations()))
    assert not ref.issues
    assert len(ref.steps) == 6
    assert [s.chosen for s in ref.steps[:3]] == [2016, 2017, None]
    assert ref.steps[1].candidates == ((2016, D("-2")), (2017, D("-1")))
    assert ref.rows[CODES[0]] == {"P": 2016, "Q": 2017, "left": D("-3.006"), "right": D("10.001")}
    assert ref.winner == CODES[1]
    assert inspect_screen(ANSWER, ref).status == "pass"
    assert inspect_calls(queries(), ref).status == "pass"


def test_reverse_ranking_uses_second_raw_value_even_if_same_display() -> None:
    ref = derive_screen(replace(PLAN, winner="higher"), observations())
    assert ref.winner == CODES[0]
    answer = ANSWER.replace('"lower":"000002"', '"higher":"000001"')
    assert inspect_screen(answer, ref).status == "pass"
    assert inspect_screen(ANSWER.replace("lower", "higher"), ref).problem == "rank_mismatch"


def test_cross_company_tie_stays_unresolved() -> None:
    data = observations()
    data[6] = replace(data[6], value=D("9.999"))
    ref = derive_screen(PLAN, data)
    assert ref.winner is None
    result = inspect_screen(ANSWER, ref)
    assert result.status == "review"
    assert result.problem == "ambiguous_rank"


def test_more_steps_and_renamed_columns() -> None:
    plan = replace(
        PLAN, steps=(*PLAN.steps, Selection("ratio", "R", False)), pair=("start", "follow")
    )
    ref = derive_screen(plan, observations())
    assert [s.chosen for s in ref.steps[:4]] == [2016, 2017, 2017, None]
    target = ANSWER.replace('"left"', '"R":2017,"start"').replace("right", "follow")
    assert inspect_screen(target, ref).status == "pass"
    assert inspect_calls(queries(), ref).status == "fail"


@pytest.mark.parametrize(
    "change",
    [
        lambda x: replace(x, value=None),
        lambda x: replace(x, value=D("Infinity")),
        lambda x: replace(x, value=D("NaN")),
        lambda x: replace(x, value=0.1),
        lambda x: replace(x, value=True),
        lambda x: replace(x, period="quarterly"),
        lambda x: replace(x, report_date=date(2016, 9, 30)),
        lambda x: replace(x, metric="stability_adjusted"),
    ],
)
def test_first_stage_partial_evidence_cannot_certify_later_steps(
    change: Callable[[Observation], Observation],
) -> None:
    cells = observations()
    cells[1] = change(cells[1])
    ref = derive_screen(PLAN, cells)
    assert ref.issues and ref.winner is None
    assert ref.steps[0].chosen is None
    assert ref.steps[1].start is None
    assert not ref.rows[CODES[0]]
    assert inspect_screen(ANSWER, ref).status == "review"
    assert inspect_calls(queries(), ref).status == "review"


def test_duplicate_or_missing_final_cell_keeps_known_checks() -> None:
    cells = observations()
    ref = derive_screen(PLAN, [*cells, cells[5]])
    assert ref.winner == CODES[1]
    assert inspect_screen(ANSWER, ref).status == "review"
    assert inspect_screen(ANSWER.replace('"Q":2017', '"Q":2016'), ref).status == "fail"
    assert inspect_calls(queries(), ref).status == "pass"


def test_extraneous_evidence_is_ignored() -> None:
    cells = observations()
    assert derive_screen(PLAN, cells) == derive_screen(
        PLAN,
        [
            *cells,
            replace(cells[0], code="999998"),
            replace(cells[0], period="quarterly"),
            replace(cells[0], report_date=date(2015, 3, 31)),
            replace(cells[0], report_date=date(2019, 12, 31)),
        ],
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("period", "quarterly"),
        ("step", True),
        ("step", 2),
        ("metric", "other"),
        ("metric", ["stability", "profit"]),
        ("start", 2015.0),
        ("start", 2014),
        ("end", 2016),
        ("code", "000003"),
        ("code", ["000001"]),
    ],
)
def test_wrong_call_arguments_and_projection_types(key: str, value: object) -> None:
    calls = queries()
    calls[0][key] = value
    ref = derive_screen(PLAN, observations())
    result = inspect_calls(calls, ref)
    assert result.status == "fail"
    assert key in result.issues[0].path
    assert inspect_screen(ANSWER, ref).status == "pass"


def test_missing_extra_swapped_and_unobserved_are_distinct() -> None:
    calls = queries()
    ref = derive_screen(PLAN, observations())
    assert inspect_calls(None, ref).status == "review"
    assert inspect_calls([], ref).status == "fail"
    assert inspect_calls(calls[:-1], ref).issues[0].code == "missing_call"
    assert inspect_calls([*calls, calls[0]], ref).issues[0].code == "extra_call"
    calls[0], calls[2] = calls[2], calls[0]
    assert inspect_calls(calls, ref).status == "fail"
    assert inspect_calls(calls[1::2] + queries()[::2], ref).status == "pass"


def test_unresolved_window_does_not_hide_wrong_metric() -> None:
    ref = derive_screen(PLAN, observations()[1:])
    calls = queries()
    calls[4]["metric"] = "profit"
    result = inspect_calls(calls, ref)
    assert result.status == "fail"
    assert result.issues[0].code == "metric_mismatch"


@pytest.mark.parametrize(
    ("source", "substitute", "problem"),
    [
        ("-3.01", "-3.00", "numeric_mismatch"),
        ("10.00", "10.0", "decimal_places"),
        ("2016", "2017", "year_mismatch"),
        ("right", "other", "row_fields"),
        ("%", "ratio", "unit_mismatch"),
    ],
)
def test_delivery_regression(source: str, substitute: str, problem: str) -> None:
    ref = derive_screen(PLAN, observations())
    result = inspect_screen(ANSWER.replace(source, substitute), ref)
    assert result.status == "fail" and result.problem == problem


@pytest.mark.parametrize(
    "change",
    [
        dict(codes=("000001",)),
        dict(start=2019),
        dict(end=9999),
        dict(start=False),
        dict(steps=()),
        dict(winner="best"),
        dict(metric=""),
        dict(pair=("P", "Q")),
        dict(steps=(Selection("stability", "X", True), Selection("profit", "X", False))),
    ],
)
def test_bad_contracts(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        replace(PLAN, **change)


def test_invalid_step() -> None:
    with pytest.raises(ValueError):
        Selection("", "P", False)


def test_overlapping_steps_use_annual_evidence_at_full_precision() -> None:
    cells = observations()
    cells[1] = replace(cells[1], value=D("1.000000000000000000000000000001"))
    cells.append(Observation(CODES[0], date(2018, 12, 31), "profit", -5))
    ref = derive_screen(PLAN, cells)
    assert ref.steps[0].chosen == 2017
    assert ref.steps[1].chosen == 2017
    assert ref.steps[1].start == 2017
    assert inspect_screen(ANSWER, ref).problem == "year_mismatch"
    assert inspect_calls(queries(), ref).issues[0].code == "start_mismatch"


def test_final_step_missing_winner_source_is_review() -> None:
    ref = derive_screen(PLAN, observations()[:-1])
    assert ref.winner is None
    result = inspect_screen(ANSWER, ref)
    assert result.status == "review" and result.precision_ok is None
    assert inspect_calls(queries(), ref).status == "pass"


def test_untrusted_extra_fields_in_projection_are_not_silent() -> None:
    calls = queries()
    calls[0]["metrics"] = ["stability", "ratio"]
    result = inspect_calls(calls, derive_screen(PLAN, observations()))
    assert result.status == "review" and result.issues[0].code == "projection_fields"


def test_three_step_first_window_start_matches_end() -> None:
    plan = replace(PLAN, start=2016, end=2016)
    ref = derive_screen(plan, observations())
    assert ref.steps[0].candidates == ((2016, D(1)),)
    assert inspect_screen(ANSWER, ref).status == "pass"
    assert inspect_calls(queries(), ref).status == "fail"


def test_wrong_order_not_repaired_by_correct_ordinals() -> None:
    calls = queries()
    calls[0]["metric"], calls[2]["metric"] = calls[2]["metric"], calls[0]["metric"]
    result = inspect_calls(calls, derive_screen(PLAN, observations()))
    assert result.status == "fail" and result.issues[0].code == "metric_mismatch"
