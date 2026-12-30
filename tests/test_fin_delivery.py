"""Synthetic delivery checks. No production data or historical labels."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from agentlens.checks.fin_delivery import DeliverySpec, Ranking, has_tool_markup, inspect_delivery

SPEC = DeliverySpec(
    codes=("000001", "000002"),
    value_fields=("2021", "2022"),
    unit="%",
    metric="roe_weighted",
    trend=("2021", "2022"),
    ranking=Ranking("higher_2022", "2022", "max"),
)
REF = {
    "000001": {"2021": D("8.2051"), "2022": D("10.998614")},
    "000002": {"2021": D("13.1"), "2022": D("10.7")},
}
GOOD = (
    '{"metric":"roe_weighted","unit":"%","rows":['
    '{"code":"000001","2021":8.21,"2022":11.00,"trend":"上升"},'
    '{"code":"000002","2021":13.10,"2022":10.70,"trend":"下降"}],'
    '"higher_2022":"000001"}'
)
TOOL = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="lookup">\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>'
FENCE = chr(96) * 3


def test_exact_rounding_and_carry() -> None:
    valid = inspect_delivery(GOOD, SPEC, REF)
    assert valid.status == "pass" and valid.format_ok and valid.content_ok and valid.precision_ok
    assert len(valid.numbers) == 4 and not valid.issues
    bad = inspect_delivery(GOOD.replace("11.00", "10.99"), SPEC, REF)
    assert bad.status == "fail" and bad.format_ok and not bad.content_ok and not bad.precision_ok
    assert bad.problem == "numeric_mismatch"
    item = next(n for n in bad.numbers if n.within_tolerance is False)
    assert item.path == "rows.000001.2022"
    assert item.expected == D("11.00") and item.error == D("0.008614")


@pytest.mark.parametrize(
    "raw,expected", [("8.20499999", True), ("8.204999989999999999", False), ("8.205", True)]
)
def test_inclusive_decimal_tolerance_does_not_use_float(raw: str, expected: bool) -> None:
    refs = {**REF, "000001": {**REF["000001"], "2021": D(raw)}}
    assert inspect_delivery(GOOD, SPEC, refs).precision_ok is expected


def test_explicit_tolerance_and_rounding_advice() -> None:
    refs = {**REF, "000001": {**REF["000001"], "2021": D("8.205")}}
    check = inspect_delivery(GOOD.replace("8.21", "8.20"), SPEC, refs)
    assert check.status == "pass"
    assert check.numbers[0].expected == D("8.21") and check.numbers[0].error == D("0.005")
    spec = DeliverySpec(("000003",), ("profit",), "万元", places=3, tolerance=D("0.0005"))
    text = '{"rows":[{"code":"000003","profit":-1.235}],"unit":"万元"}'
    result = inspect_delivery(text, spec, {"000003": {"profit": D("-1.2345")}})
    assert result.status == "pass" and result.numbers[0].expected == D("-1.235")


@pytest.mark.parametrize("text", [None, "", " \t \n"])
def test_missing_delivery(text: str | None) -> None:
    result = inspect_delivery(text, SPEC, REF)
    assert result.kind == "empty" and result.problem == "no_delivery"
    assert result.status == "fail" and not result.format_ok and result.content_ok is False
    assert result.precision_ok is None


@pytest.mark.parametrize(
    "text",
    [
        TOOL,
        "前言\n" + TOOL,
        '<tool_call>{"name":"lookup","arguments":{}}</tool_call>',
        '<function_calls><invoke name="lookup"></invoke></function_calls>',
        '{"tool_calls":[{"function":{"name":"lookup","arguments":"{}"}}]}',
    ],
)
def test_raw_tool_requests_are_not_results(text: str) -> None:
    assert has_tool_markup(text)
    out = inspect_delivery(text, SPEC, REF)
    assert out.kind == "tool_markup" and out.problem == "tool_markup"
    assert out.status == "fail" and out.content_ok is False


@pytest.mark.parametrize(
    "text",
    [
        "文档中的 <tool_call> 标签用于举例。",
        "引用示例 " + chr(96) + "<tool_call>{}</tool_call>" + chr(96),
        "关于 query_financials 的普通说明。",
        FENCE + "xml\n" + TOOL + "\n" + FENCE,
        "~~~xml\n" + TOOL + "\n~~~",
        "\n".join("> " + line for line in TOOL.splitlines()),
        "“<tool_call>引用文字</tool_call>”",
        '{"citation":"<tool_call>{}</tool_call>"}',
        '{"note":"<｜｜DSML｜｜ calls>","rows":[]}',
        "<toolbox>方法示例</toolbox>",
        '{"tool_calls":[]}',
        "引用文档中的一组标签\n<tool_call>说明</tool_call>",
    ],
)
def test_legitimate_references_are_not_pseudo_calls(text: str) -> None:
    assert not has_tool_markup(text)
    assert inspect_delivery(text, SPEC, REF).kind != "tool_markup"


def test_format_and_content_are_distinct() -> None:
    wrapped = inspect_delivery(" \n" + FENCE + "json\n" + GOOD + "\n" + FENCE, SPEC, REF)
    assert wrapped.status == "fail" and not wrapped.format_ok and wrapped.content_ok
    assert wrapped.precision_ok
    short = inspect_delivery(GOOD.replace("11.00", "11.0"), SPEC, REF)
    assert not short.format_ok and short.content_ok and short.precision_ok is False


@pytest.mark.parametrize(
    "text",
    [
        GOOD.replace('"2022":11.00', '"2022":10.00,"2022":11.00'),
        GOOD.replace("11.00", "NaN"),
        GOOD.replace("11.00", "Infinity"),
        GOOD + " extra",
        "[]",
        "{bad",
    ],
)
def test_unparseable_is_not_a_numeric_error(text: str) -> None:
    v = inspect_delivery(text, SPEC, REF)
    assert v.status == "fail" and not v.format_ok
    assert v.content_ok is None and v.precision_ok is None


@pytest.mark.parametrize("bad", ["true", "null", '"11.00"', '"11,000.00"', "1.1e1"])
def test_noncanonical_numbers(bad: str) -> None:
    result = inspect_delivery(GOOD.replace("11.00", bad), SPEC, REF)
    assert result.status == "fail" and not result.format_ok


@pytest.mark.parametrize(
    "old,new",
    [
        ('"unit":"%"', '"unit":"元"'),
        ("roe_weighted", "roe_diluted"),
        ("上升", "下降"),
        ('"higher_2022":"000001"', '"higher_2022":"000002"'),
    ],
)
def test_wrong_semantics_can_be_well_formed(old: str, new: str) -> None:
    out = inspect_delivery(GOOD.replace(old, new), SPEC, REF)
    assert out.format_ok and not out.content_ok and out.precision_ok
    assert out.status == "fail"


def test_extra_claims_bad_codes_and_duplicate_rows_are_not_accepted() -> None:
    for raw in (
        GOOD.replace('"000002"', '"000001"'),
        GOOD.replace('"000002"', "2"),
        GOOD.replace('"unit":"%"', '"unit":"%","extra":"unverified"'),
        GOOD.replace('"000002"', '"000003"'),
    ):
        assert inspect_delivery(raw, SPEC, REF).status == "fail"


def test_uncertain_missing_values_and_ties_do_not_become_passes() -> None:
    missing = {"000002": REF["000002"]}
    out = inspect_delivery(GOOD, SPEC, missing)
    assert out.status == "review" and out.content_ok is None and out.precision_ok is None
    tied = {k: {**v, "2022": D("11.00")} for k, v in REF.items()}
    tie = inspect_delivery(GOOD.replace("10.70", "11.00"), SPEC, tied)
    assert tie.status == "review" and tie.problem == "ambiguous_rank"
    assert inspect_delivery(GOOD.replace("13.10", "13.00"), SPEC, missing).status == "fail"


def test_exact_years_are_not_within_amount_tolerance() -> None:
    spec = DeliverySpec(
        ("000004", "000005"),
        ("a", "b"),
        "%",
        year_fields=("base", "next"),
        ranking=Ranking("lower", "b", "min"),
    )
    ref = {
        "000004": {"base": 2013, "next": 2014, "a": D("7"), "b": D("2")},
        "000005": {"base": 2017, "next": 2018, "a": D("4"), "b": D("3")},
    }
    raw = (
        '{"rows":[{"code":"000004","base":2013,"next":2014,"a":7.00,"b":2.00},'
        '{"code":"000005","base":2017,"next":2018,"a":4.00,"b":3.00}],"unit":"%","lower":"000004"}'
    )
    assert inspect_delivery(raw, spec, ref).status == "pass"
    year = inspect_delivery(raw.replace("2014", "2015"), spec, ref)
    assert year.problem == "year_mismatch" and year.precision_ok and year.format_ok
    assert inspect_delivery(raw.replace("2014", "2014.001"), spec, ref).status == "fail"


def test_bad_specs_and_nonfinite_inputs() -> None:
    for tol in (D("-0.01"), D("Infinity"), D("NaN")):
        with pytest.raises(ValueError):
            replace(SPEC, tolerance=tol)
    with pytest.raises(ValueError):
        replace(SPEC, year_fields=("2021",))
    with pytest.raises(ValueError):
        replace(SPEC, codes=("1", "2"))
    with pytest.raises(ValueError):
        replace(SPEC, ranking=Ranking("unit", "2022", "max"))
    nonfinite = {"000001": {**REF["000001"], "2021": D("NaN")}, "000002": REF["000002"]}
    assert inspect_delivery(GOOD, SPEC, nonfinite).status == "review"


@pytest.mark.parametrize(
    "prefix,suffix", [("“\n", "\n”"), ("《引用》\n<blockquote>\n", "\n</blockquote>")]
)
def test_multiline_quoted_calls_are_not_live(prefix: str, suffix: str) -> None:
    assert not has_tool_markup(prefix + TOOL + suffix)


def test_indented_code_is_a_reference() -> None:
    assert not has_tool_markup("\n".join("    " + line for line in TOOL.splitlines()))


def test_structural_function_field_and_inline_example() -> None:
    assert has_tool_markup('{"function_call":{"name":"read","arguments":"{}"}}')
    quoted = '{"example":{"function_call":{"name":"read","arguments":"{}"}}}'
    assert not has_tool_markup(quoted)


def test_missing_evidence_and_raw_precision_control_rank() -> None:
    tied_display = {
        "000001": {**REF["000001"], "2022": D("10.704")},
        "000002": {**REF["000002"], "2022": D("10.701")},
    }
    text = GOOD.replace("11.00", "10.70")
    assert inspect_delivery(text, SPEC, tied_display).status == "pass"
    wrong = text.replace('"higher_2022":"000001"', '"higher_2022":"000002"')
    assert inspect_delivery(wrong, SPEC, tied_display).problem == "rank_mismatch"
    incomplete: dict[str, dict[str, D | None]] = {
        "000001": {"2021": D("8.2051"), "2022": None},
        "000002": {**REF["000002"]},
    }
    assert inspect_delivery(GOOD, SPEC, incomplete).status == "review"
