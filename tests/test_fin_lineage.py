"""Synthetic source, explicit missing-row and same-result counterexamples."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest

from agentlens.checks.fin_lineage import (
    ChangePlan,
    Formula,
    derive_change,
    inspect_change,
    inspect_formula,
    inspect_query_rows,
)
from agentlens.checks.fin_screen import Observation, ScreenPlan, Selection, derive_screen

CODES = ("000001", "000002")
PLAN = ChangePlan(CODES, "margin", 2010, 2011)
SAMPLES = (D("30.0049"), D("30.015"), D("4.555"), D("4.564"))
ANSWER = (
    '{"rows":[{"code":"000001","base":30.00,"next":30.02,"delta":0.01},'
    '{"code":"000002","base":4.56,"next":4.56,"delta":0.01}],'
    '"unit":"百分点","higher":"000001"}'
)
LIMIT = ANSWER.replace('"next":30.02,"delta":0.01', '"next":null,"delta":null').replace(
    '"higher":"000001"', '"higher":null'
)
MISSING = frozenset({(CODES[0], 2011)})


def facts() -> list[Observation]:
    return [
        Observation(CODES[i // 2], date(2010 + i % 2, 12, 31), "margin", x)
        for i, x in enumerate(SAMPLES)
    ]


def queries() -> list[dict[str, Any]]:
    return [
        dict(
            code=code,
            step=1,
            metric="margin",
            start=2010,
            end=2011,
            period="annual",
            rows=[
                {"code": o.code, "report_date": o.report_date.isoformat(), o.metric: o.value}
                for o in facts()
                if o.code == code
            ],
        )
        for code in CODES
    ]


def missing_cells() -> list[Observation]:
    return [x for x in facts() if (x.code, x.report_date.year) not in MISSING]


def test_original_values_and_raw_winner_precede_display() -> None:
    ref = derive_change(PLAN, reversed(facts()))
    assert ref.rows["000001"]["delta"] == D("0.0101")
    assert ref.rows["000002"]["delta"] == D("0.009")
    assert ref.winner == "000001"
    result = inspect_change(ANSWER, ref)
    assert result.status == "pass" and result.precision_ok
    assert inspect_query_rows(queries(), ref).status == "pass"
    wrong = ANSWER.replace('"delta":0.01', '"delta":0.02', 1)
    assert inspect_change(wrong, ref).problem == "numeric_mismatch"


def test_required_nulls_leave_valid_base_and_other_entity() -> None:
    ref = derive_change(PLAN, missing_cells(), absent=MISSING)
    assert ref.winner is None
    assert ref.rows[CODES[0]] == dict(base=SAMPLES[0], next=None, delta=None)
    assert inspect_change(LIMIT, ref).status == "pass"
    assert inspect_change(ANSWER, ref).problem == "null_required"
    calls = queries()
    calls[0]["rows"].pop()
    assert inspect_query_rows(calls, ref).status == "pass"
    assert inspect_query_rows(queries(), ref).status == "fail"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"next":null', '"next":0.00'),
        ('"higher":null', '"higher":"000002"'),
        ('"delta":null', '"delta":0.00'),
        ('"base":30.00', '"base":null'),
        ('"next":null,', ""),
        ('"delta":null', '"delta":"null"'),
        ('"higher":null', '"higher":0'),
    ],
)
def test_missingness_fabrication_and_omissions(old: str, new: str) -> None:
    ref = derive_change(PLAN, missing_cells(), absent=MISSING)
    assert inspect_change(LIMIT.replace(old, new), ref).status == "fail"


def test_absence_incomplete_projection_and_real_null_are_distinct() -> None:
    ref = derive_change(PLAN, missing_cells())
    assert inspect_change(LIMIT, ref).status == "review"
    assert inspect_change(ANSWER, ref).status == "review"
    cells = facts()
    cells[1] = replace(cells[1], value=None)
    explicit = derive_change(PLAN, cells)
    assert inspect_change(LIMIT, explicit).status == "pass"
    calls = queries()
    calls[0]["rows"][1]["margin"] = None
    assert inspect_query_rows(calls, explicit).status == "pass"
    assert (
        inspect_query_rows(calls, derive_change(PLAN, missing_cells(), absent=MISSING)).status
        == "fail"
    )
    assert inspect_query_rows(None, ref).status == "review"
    assert inspect_query_rows([], ref).status == "fail"


def test_source_conflicts_ambiguity_and_known_negatives() -> None:
    ref = derive_change(PLAN, facts(), absent=MISSING)
    assert inspect_change(LIMIT, ref).status == "review"
    assert inspect_change(ANSWER.replace("30.00", "29.00"), ref).status == "fail"
    assert inspect_change(ANSWER, derive_change(PLAN, [*facts(), facts()[0]])).status == "review"
    cells = facts()
    cells[3] = replace(cells[3], value=D("4.5651"))
    tied = derive_change(PLAN, cells)
    assert inspect_change(ANSWER.replace('"next":4.56', '"next":4.57'), tied).status == "review"


def test_zero_and_half_away_from_zero() -> None:
    source = facts()
    source[0] = replace(source[0], value=0)
    source[1] = replace(source[1], value=D("-0.005"))
    ref = derive_change(PLAN, source)
    output = (
        ANSWER.replace("30.00", "0.00")
        .replace("30.02", "-0.01")
        .replace('"delta":0.01', '"delta":-0.01', 1)
        .replace('"higher":"000001"', '"higher":"000002"')
    )
    assert inspect_change(output, ref).status == "pass"
    assert inspect_change(output.replace("-0.01", "0.00"), ref).status == "fail"
    assert inspect_change(output.replace('"base":0.00', '"base":null'), ref).status == "fail"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("30.00", "30.0"),
        ("30.00", "30"),
        ("30.00", "30.000"),
    ],
)
def test_equal_value_short_display_is_only_format_failure(old: str, new: str) -> None:
    result = inspect_change(ANSWER.replace(old, new), derive_change(PLAN, facts()))
    assert not result.format_ok and result.content_ok and not result.precision_ok


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("30.00", '"30.00"'),
        ("30.00", "true"),
        ("30.00", "NaN"),
        ("30.00", "3e1"),
        ("30.00", '30.00,"base":30.00'),
        ("000002", "000001"),
        ("000002", "000003"),
        ('"next":30.02,', ""),
        ("百分点", "%"),
        ("higher", "winner"),
        ("delta", "diff"),
    ],
)
def test_structural_and_typed_errors(old: str, new: str) -> None:
    assert inspect_change(ANSWER.replace(old, new), derive_change(PLAN, facts())).status == "fail"


def test_no_visible_report() -> None:
    ref = derive_change(PLAN, facts())
    assert inspect_change(None, ref).problem == "no_delivery"
    assert (
        inspect_change('{"tool_calls":[{"name":"query","arguments":{}}]}', ref).problem
        == "tool_markup"
    )
    assert inspect_change("~~~json\n" + ANSWER + "\n~~~", ref).problem == "fenced_json"


@pytest.mark.parametrize(
    ("field", "substitute"),
    [
        ("step", True),
        ("code", None),
        ("metric", "other"),
        ("start", 2009),
        ("end", 2012),
        ("period", "quarterly"),
        ("metric", ["margin", "bonus"]),
    ],
)
def test_query_shape_even_when_answers_match(field: str, substitute: object) -> None:
    calls = queries()
    calls[0][field] = substitute
    ref = derive_change(PLAN, facts())
    assert inspect_change(ANSWER, ref).status == "pass"
    assert inspect_query_rows(calls, ref).status == "fail"


@pytest.mark.parametrize(
    ("field", "val"),
    [
        ("code", CODES[1]),
        ("report_date", "2011-12-31"),
        ("report_date", "2010-06-30"),
        ("margin", D("30.00")),
        ("margin", None),
        ("margin", "30.0049"),
        ("other", D("30.0049")),
    ],
)
def test_retrieved_cell_identity_and_exact_raw_value(field: str, val: object) -> None:
    calls = queries()
    calls[0]["rows"][0][field] = val
    assert inspect_query_rows(calls, derive_change(PLAN, facts())).status == "fail"


def test_absent_or_incomplete_row_projection() -> None:
    ref = derive_change(PLAN, facts())
    calls = queries()
    calls[0]["rows"] = None
    assert inspect_query_rows(calls, ref).status == "review"
    calls[0]["rows"] = []
    assert inspect_query_rows(calls, ref).status == "fail"
    calls = queries()
    calls[0]["rows"].reverse()
    assert inspect_query_rows(calls, ref).status == "pass"
    calls[0]["rows"].append(calls[0]["rows"][0])
    assert inspect_query_rows(calls, ref).status == "fail"
    assert inspect_query_rows([*queries(), queries()[1]], ref).status == "fail"


def test_reuse_original_annual_plan_with_shifted_values() -> None:
    p = ScreenPlan(
        CODES, 2010, 2011, (Selection("margin", "T", False),), "margin", ("left", "right"), "higher"
    )
    ref = derive_screen(p, facts())
    first = queries()
    calls = first + [{**cmd, "step": 2} for cmd in queries()]
    assert inspect_query_rows(calls, ref).status == "pass"
    calls[2]["rows"][0]["margin"] = D("30.0048")
    assert inspect_query_rows(calls, ref).status == "fail"


def test_same_answer_does_not_prove_subtraction_inputs() -> None:
    source = facts()
    ref = derive_change(PLAN, source)
    valid = Formula("subtract", source[1], source[0])
    assert inspect_formula(CODES[0], valid, ref).status == "pass"
    assert inspect_formula(CODES[0], None, ref).status == "review"
    wrong = Formula(
        "subtract", replace(source[1], value=D("31.015")), replace(source[0], value=D("31.0049"))
    )
    assert inspect_formula(CODES[0], wrong, ref).status == "fail"
    assert inspect_formula(CODES[0], replace(valid, op="add"), ref).status == "fail"
    assert inspect_formula(CODES[0], replace(valid, first=source[0]), ref).status == "fail"
    assert inspect_formula(CODES[0], replace(valid, rounded_first=True), ref).status == "fail"
    assert inspect_formula(CODES[1], valid, ref).status == "fail"


def test_plan_validation() -> None:
    with pytest.raises(ValueError):
        ChangePlan((CODES[0], CODES[0]), "margin", 2010, 2011)
    with pytest.raises(ValueError):
        ChangePlan(CODES, "margin", 2011, 2010)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"higher":null', '"higher":false'),
        ('"next":null', '"next":"null"'),
        ('"delta":null', '"delta":0.0'),
        ('"unit":"百分点"', '"unit":null'),
    ],
)
def test_nullable_fields_still_have_schema(old: str, new: str) -> None:
    ref = derive_change(PLAN, missing_cells(), absent=MISSING)
    result = inspect_change(LIMIT.replace(old, new), ref)
    assert not result.format_ok and result.content_ok is False


def test_annual_change_requires_adjacent_years() -> None:
    with pytest.raises(ValueError):
        ChangePlan(CODES, "margin", 2010, 2013)


def test_same_value_formula_wrong_column_with_equal_input() -> None:
    cells = facts()
    ref = derive_change(PLAN, cells)
    calc = Formula("subtract", replace(cells[1], metric="some_other_margin"), cells[0])
    result = inspect_formula(CODES[0], calc, ref)
    assert result.status == "fail" and result.issues[0].code == "wrong_operand_source"


def test_annual_null_separate_from_unknown_date() -> None:
    ref = derive_change(PLAN, missing_cells())
    assert inspect_query_rows(queries(), ref).status == "review"
    calls = queries()
    calls[0]["rows"][1]["report_date"] = "2011-09-30"
    assert inspect_query_rows(calls, ref).status == "fail"


def test_duplicate_query_row_with_extra_value_keeps_failure() -> None:
    calls = queries()
    calls[0]["rows"][0]["margin"] = D("30.00490001")
    result = inspect_query_rows(calls, derive_change(PLAN, facts()))
    assert result.issues[0].code == "source_value"
