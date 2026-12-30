"""Synthetic gate decisions and allocation counterexamples."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from agentlens.diagnosis.fin_closing import diagnose_closing, expected_reserve, main
from agentlens.diagnosis.fin_recovery import InputError

Row = dict[str, Any]


@pytest.fixture()
def cut() -> Row:
    # 10,001 unspent. Normal retention ceil(10001/5)=2001 dominates 500+768.
    return dict(
        parent=dict(
            token_limit=11001,
            tool_limit=10,
            tokens_before=1000,
            tools_before=0,
            last_prompt=500,
            added_chars=0,
        ),
        members=[
            dict(
                id="c1",
                quota_tokens=4000,
                quota_tools=4,
                used_tokens=2772,
                used_tools=1,
                phase="ready",
                unresolved=False,
            ),
            dict(
                id="c2",
                quota_tokens=4000,
                quota_tools=3,
                used_tokens=3500,
                used_tools=1,
                phase="active",
                unresolved=False,
            ),
        ],
        request=dict(owner="c1", last_prompt=910, added_chars=200, turns_used=3, turn_limit=7),
    )


def test_exact_and_one_short(cut: Row) -> None:
    before = deepcopy(cut)
    out = diagnose_closing(cut)
    assert cut == before and out.gate == "fits" and out.reason == "local_quota"
    assert (out.prompt, out.margin, out.remaining, out.minimum_request) == (1000, 100, 1228, 1228)
    assert out.local_shortfall == 0 and not out.can_retry and out.billing == "unknown"
    cut["members"][0]["used_tokens"] += 1
    short = diagnose_closing(cut)
    assert short.local_shortfall == 1 and short.gate == "blocked"
    assert short.parent_known_remaining == 3728 and short.parent_retained == 2001
    assert not short.can_resume and short.incremental_fee_nano is None


@pytest.mark.parametrize(
    ("phase", "pending", "can_lend"),
    [
        ("active", False, False),
        ("model_pending", False, False),
        ("completed", True, False),
        ("stopped", False, False),
        ("completed", False, True),
    ],
)
def test_sibling_lending(cut: Row, phase: str, pending: bool, can_lend: bool) -> None:
    cut["members"][0]["used_tokens"] += 100
    cut["members"][1].update(phase=phase, unresolved=pending)
    out = diagnose_closing(cut)
    assert (out.gate == "fits") == can_lend
    assert out.transferable == (500 if can_lend else 0)
    assert out.projected_transfer == (484 if can_lend else 0)
    assert out.pending_siblings == int(phase == "model_pending")


def test_no_partial_grants(cut: Row) -> None:
    cut["members"][0]["used_tokens"] += 100
    cut["members"][1].update(phase="completed", used_tokens=3901)
    out = diagnose_closing(cut)
    assert (out.local_shortfall, out.uncovered_tokens, out.projected_transfer) == (100, 1, 0)
    cut["members"][1]["used_tokens"] -= 1
    assert diagnose_closing(cut).projected_transfer == 100


@pytest.mark.parametrize("bits", list(product([False, True], repeat=4)))
def test_every_binding_must_hold(cut: Row, bits: tuple[bool, ...]) -> None:
    keys = ("annual_step", "binding_complete", "parent_reducible", "children_reducible")
    cut["policy"] = dict(zip(keys, bits, strict=True))
    assert expected_reserve(511, 2, **cut["policy"]) == 511
    assert expected_reserve(2001, 2, **cut["policy"]) == (768 if all(bits) else 2001)
    cut["reported_reserve"] = 768
    for row, quota in zip(cut["members"], [4617, 4616], strict=True):
        row["quota_tokens"] = quota
    out = diagnose_closing(cut)
    assert (out.gate == "fits") == all(bits)
    if not all(bits):
        assert out.reason == "token_allocation_mismatch"


@pytest.mark.parametrize(("delta", "other"), [(-1, 0), (1, 0), (-1, 1), (1, -1)])
def test_misallocation_by_one(cut: Row, delta: int, other: int) -> None:
    cut["members"][0]["quota_tokens"] += delta
    cut["members"][1]["quota_tokens"] += other
    assert diagnose_closing(cut).reason == "token_allocation_mismatch"


def test_reserve_is_not_usage(cut: Row) -> None:
    cut["reported_parent_used"] = 7272
    cut["reported_reserve"] = 2001
    assert diagnose_closing(cut).gate == "fits"
    cut["reported_parent_used"] += 2001
    assert diagnose_closing(cut).reason == "parent_usage_mismatch"


@pytest.mark.parametrize(
    ("key", "value", "why"),
    [
        ("phase", "model_pending", "unconfirmed_request_position"),
        ("unresolved", True, "unconfirmed_request_position"),
        ("quota_tools", 3, "invalid_family_allocation"),
        ("used_tools", 4, "tool_limit"),
        ("used_tokens", 4000, "empty_quota_before_request_gate"),
        ("used_tokens", 4001, "child_over_quota"),
        ("id", "c2", "allocation_order_or_owner"),
        ("used_tokens", True, "invalid_or_missing_prefix"),
    ],
)
def test_invalid_or_blocking_conditions(cut: Row, key: str, value: object, why: str) -> None:
    cut["members"][0][key] = value
    out = diagnose_closing(cut)
    assert out.gate != "fits" and out.reason == why and not out.can_retry


def test_turn_limit_and_short_view(cut: Row) -> None:
    cut["request"]["view_prompt"] = 150
    out = diagnose_closing(cut)
    assert (out.prompt, out.margin, out.minimum_request) == (150, 64, 342)
    cut["request"]["turns_used"] = 7
    assert diagnose_closing(cut).reason == "turn_limit"


@pytest.mark.parametrize(("count", "index"), [(2, 0), (2, 1), (3, 1), (4, 3)])
def test_minimum_is_tight_by_independent_enumeration(cut: Row, count: int, index: int) -> None:
    cut["parent"]["tool_limit"] = count * 4 + 1
    pool = 10001 - max(2001, 500 + 128 * count + 512)
    members = []
    for i in range(count):
        members.append(
            dict(
                id=f"c{i + 1}",
                quota_tokens=pool // count + int(i < pool % count),
                quota_tools=3,
                used_tokens=1000,
                used_tools=1,
                phase="ready",
                unresolved=False,
            )
        )
    cut["members"] = members
    cut["request"]["owner"] = members[index]["id"]
    out = diagnose_closing(cut)

    def share(total: int) -> int:
        left = total - 1000
        reserved = max((left + 4) // 5, 500 + 128 * count + 512)
        return len(range(index, left - reserved, count))

    first = next(total for total in range(1001, 20000) if share(total) >= 1000 + 1228)
    assert out.standard_minimum_parent_limit == first


def test_cli_rejects_hidden_outcomes(
    cut: Row, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "cut.json"
    file.write_text(json.dumps(cut), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["fin_closing", str(file)])
    main()
    assert json.loads(capsys.readouterr().out)["gate"] == "fits"
    cut["outcome"] = "hidden"
    with pytest.raises(InputError):
        diagnose_closing(cut)
    file.write_text(json.dumps(cut), encoding="utf8")
    with pytest.raises(SystemExit):
        main()
    assert "hidden" not in capsys.readouterr().err
