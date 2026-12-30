"""Controlled reversals and collisions with independently bound annual observations."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from agentlens.checks.fin_alignment import (
    Claim,
    Evidence,
    Target,
    inspect_alignment,
)

TARGETS = (
    Target("A", "first", 2014, "margin", "%"),
    Target("A", "last", 2015, "margin", "%"),
    Target("B", "first", 2014, "margin", "%"),
    Target("B", "last", 2015, "margin", "%"),
)
DATA = tuple(
    Evidence(t.code, t.year, t.metric, t.unit, D(x), i)
    for i, (t, x) in enumerate(zip(TARGETS, ["12.004", "-2.005", "3.101", "0"], strict=True), 1)
)
CLAIMS = tuple(
    Claim(t.code, t.field, D(x), t.year)
    for t, x in zip(TARGETS, ["12.00", "-2.01", "3.10", "0.00"], strict=True)
)


def swap(i: int, j: int) -> list[Claim]:
    result = list(CLAIMS)
    result[i] = replace(CLAIMS[i], value=CLAIMS[j].value)
    result[j] = replace(CLAIMS[j], value=CLAIMS[i].value)
    return result


def test_consistent_by_identity_not_input_order() -> None:
    records = inspect_alignment(TARGETS, reversed(DATA), reversed(CLAIMS), before=5)
    assert [r.pattern for r in records] == ["aligned"] * 4
    assert all(r.value_ok and r.year_ok for r in records)
    assert records[1].expected == DATA[1]
    assert records[1].candidates == (DATA[1],)


@pytest.mark.parametrize(
    ("peer", "kind"), [(1, "other_year"), (2, "other_company"), (3, "other_company_year")]
)
def test_unique_two_way_match(peer: int, kind: str) -> None:
    result = inspect_alignment(TARGETS, DATA, swap(0, peer), before=5)
    for i in [0, peer]:
        assert result[i].pattern == kind
        assert result[i].reciprocal
        assert result[i].value_ok is False
    assert result[0].year_ok is True
    assert result[0].candidates == (DATA[peer],)
    assert sum(r.reciprocal for r in result) == 2


def test_copy_is_not_exchange() -> None:
    result = inspect_alignment(TARGETS, DATA, [swap(0, 1)[0], *CLAIMS[1:]], before=5)
    assert result[0].pattern == "other_year" and not result[0].reciprocal
    assert result[1].pattern == "aligned"


def test_year_label_separate_from_value() -> None:
    result = inspect_alignment(
        TARGETS, DATA, [replace(CLAIMS[0], year=2015), *CLAIMS[1:]], before=5
    )
    assert result[0].year_ok is False and result[0].value_ok
    assert result[0].pattern == "year_label"
    assert not result[0].reciprocal


@pytest.mark.parametrize("amount", ["12.004", "12.0009", "12.003999"])
def test_nonidentifiable_same_display(amount: str) -> None:
    source = [DATA[0], replace(DATA[1], value=D(amount)), *DATA[2:]]
    claims = [CLAIMS[0], replace(CLAIMS[1], value=D("12.00")), *CLAIMS[2:]]
    result = inspect_alignment(TARGETS, source, claims, before=5)
    assert all(r.pattern == "ambiguous" and r.value_ok for r in result[:2])
    assert all(not r.reciprocal for r in result)
    assert len(result[0].candidates) == 2


def test_ambiguous_wrong_value_keeps_proven_error() -> None:
    result = inspect_alignment(
        TARGETS, [*DATA[:3], replace(DATA[3], value=D("3.1001"))], swap(0, 2), before=5
    )
    assert result[0].value_ok is False and result[0].pattern == "ambiguous"
    assert not result[0].reciprocal and not result[2].reciprocal


def test_raw_reference_can_distinguish_display_collision() -> None:
    source = [DATA[0], replace(DATA[1], value=D("12.0041"))]
    claims = [replace(CLAIMS[0], value=source[1].value), replace(CLAIMS[1], value=DATA[0].value)]
    result = inspect_alignment(TARGETS[:2], source, claims, before=5, places=None)
    assert all(r.reciprocal for r in result)


def test_timing_and_incomplete_evidence_do_not_certify_correspondence() -> None:
    result = inspect_alignment(TARGETS, DATA, swap(0, 1), before=4)
    assert result[0].value_ok is False
    assert result[3].value_ok is None
    assert all(r.pattern == "incomplete" and not r.reciprocal for r in result)


def test_extra_unrelated_rows_do_not_create_ambiguity() -> None:
    extra = [
        replace(DATA[0], year=2010),
        replace(DATA[0], code="C"),
        replace(DATA[0], metric="another"),
        replace(DATA[0], unit="ratio"),
        replace(DATA[1], position=5),
    ]
    result = inspect_alignment(TARGETS, [*DATA, *extra], CLAIMS, before=5)
    assert all(r.pattern == "aligned" for r in result)


@pytest.mark.parametrize(
    "changed",
    [
        replace(DATA[0], value=None),
        replace(DATA[0], value=D("NaN")),
        replace(DATA[0], position=0),
        replace(DATA[0], unit="ratio"),
        replace(DATA[0], metric="different"),
        replace(DATA[0], year=2012),
    ],
)
def test_invalid_evidence_cannot_certify(changed: Evidence) -> None:
    result = inspect_alignment(TARGETS, [changed, *DATA[1:]], CLAIMS, before=5)
    assert result[0].pattern == "incomplete" and result[0].expected is None


def test_multiple_sources_or_claims_keep_uncertainty() -> None:
    result = inspect_alignment(TARGETS, [*DATA, replace(DATA[0], value=1)], CLAIMS, before=5)
    assert result[0].pattern == "conflict" and result[0].value_ok is None
    duplicate = inspect_alignment(TARGETS, DATA, [*CLAIMS, CLAIMS[0]], before=5)
    assert duplicate[0].pattern == "duplicate_claim" and duplicate[0].value_ok is None


def test_missing_non_numeric_unmatched_and_unexpected() -> None:
    result = inspect_alignment(
        TARGETS,
        DATA,
        [
            replace(CLAIMS[1], value=None),
            replace(CLAIMS[2], value=D("10.67")),
            CLAIMS[3],
            replace(CLAIMS[0], code="C"),
        ],
        before=5,
    )
    assert [r.pattern for r in result] == [
        "missing_claim",
        "invalid_claim",
        "unmatched",
        "aligned",
        "unexpected_claim",
    ]
    assert result[2].value_ok is False
    assert all(r.pattern == "missing_claim" for r in inspect_alignment(TARGETS, DATA, [], before=5))


def test_no_year_provided_does_not_assert_year_label() -> None:
    r = inspect_alignment(TARGETS[:1], DATA, [replace(CLAIMS[0], year=None)], before=5)[0]
    assert r.pattern == "aligned" and r.year_ok is None


def test_contract_validation() -> None:
    with pytest.raises(ValueError):
        inspect_alignment((*TARGETS, TARGETS[0]), DATA, CLAIMS, before=5)
    with pytest.raises(ValueError):
        inspect_alignment(TARGETS, DATA, CLAIMS, before=0)
    with pytest.raises(ValueError):
        inspect_alignment(TARGETS, DATA, CLAIMS, before=5, places=-1)
