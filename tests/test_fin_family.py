"""Offline joint-checkpoint rules. Fixtures describe facts available at a single cutoff."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from itertools import permutations, product
from pathlib import Path
from typing import Any

import pytest

from agentlens.diagnosis.fin_family import diagnose_family, main
from agentlens.diagnosis.fin_recovery import InputError

Record = dict[str, Any]


def child(key: str, tokens: int, tools: int, phase: str = "tools_done") -> Record:
    return dict(id=key, phase=phase, match=True, unresolved=0, quota=[80, 3], used=[tokens, tools])


def family() -> Record:
    return dict(
        phase="tool_pending",
        match=True,
        unresolved=0,
        members=["c1", "c2"],
        base=[20, 2],
        limit=[180, 8],
        used=[120, 5],
        children=[child("c1", 60, 1, "completed"), child("c2", 40, 2)],
    )


def proof() -> Record:
    return {
        "children": [
            {"id": "c2", "used": [40, 2], "unresolved": 0},
            {"id": "c1", "used": [60, 1], "unresolved": 0},
        ]
    }


def merged() -> Record:
    return family() | {"members": [], "children": [], "phase": "tools_done", "base": [120, 5]}


def fresh() -> Record:
    return family() | {
        "used": [20, 2],
        "children": [child(key, 0, 0, "ready") for key in ("c1", "c2")],
    }


def test_absence_of_proof_differs_from_an_incomplete_account_set() -> None:
    assert diagnose_family(fresh()).reason == "batch_registered"
    assert diagnose_family(merged()).reason == "batch_committed"
    assert diagnose_family(family()).reason == "accounts_required"
    for state in (fresh(), family()):
        result = diagnose_family(state, {"children": []})
        assert result.decision == "review" and result.reason == "account_membership"
    assert diagnose_family(merged(), {"children": []}).decision == "continue"


def test_parent_commit_never_folds_child_usage_in_twice() -> None:
    pre, post = family(), merged()
    assert pre["used"] == post["used"]
    assert diagnose_family(pre, proof()).decision == "continue"
    assert diagnose_family(post).decision == "continue"
    assert diagnose_family(post | {"base": pre["base"]}).reason == "usage_mismatch"
    assert diagnose_family(pre | {"phase": "tools_done"}, proof()).reason == "stale_batch"
    assert diagnose_family(post | {"phase": "tool_pending"}).reason == "missing_batch"


@pytest.mark.parametrize(
    "phase",
    ["tool_pending", "model_pending", "summary_pending", "waiting_approval", "untracked", "other"],
)
def test_one_unconfirmed_child_blocks_all_siblings_even_with_equal_counts(phase: str) -> None:
    state = family()
    state["children"][1]["phase"] = phase
    for receipt in (None, proof()):
        result = diagnose_family(state, receipt)
        assert (result.decision, result.member, result.reason) == (
            "review",
            "c2",
            "child_unconfirmed",
        )
        assert "prefix.children[c2].phase" in result.evidence


@pytest.mark.parametrize(
    "phase",
    [
        "ready",
        "tools_pending",
        "tools_done",
        "summary_done",
        "revising",
        "output_check",
        "output_ready",
        "completed",
        "stopped",
    ],
)
def test_genuine_committed_child_positions_still_require_accounts(phase: str) -> None:
    state = family()
    state["children"][1]["phase"] = phase
    assert diagnose_family(state).decision == "review"
    assert diagnose_family(state, proof()).reason == "accounts_verified"


@pytest.mark.parametrize(
    ("scope", "field", "bad", "reason", "member"),
    [
        ("parent", "phase", "ready", "unsupported_parent_phase", "parent"),
        ("parent", "unresolved", 1, "parent_unresolved", "parent"),
        ("parent", "match", False, "parent_binding_changed", "parent"),
        ("child", "unresolved", 1, "child_unresolved", "c1"),
        ("child", "match", False, "child_binding_changed", "c1"),
        ("proof", "unresolved", 2, "account_unresolved", "c2"),
    ],
)
def test_bindings_and_unknown_usage_are_not_repaired_by_equal_totals(
    scope: str, field: str, bad: object, reason: str, member: str
) -> None:
    state, receipt = family(), proof()
    obj = {"parent": state, "child": state["children"][0], "proof": receipt["children"][0]}[scope]
    obj[field] = bad
    result = diagnose_family(state, receipt)
    assert (result.decision, result.reason, result.member) == ("review", reason, member)


def test_membership_must_be_a_bijection_in_all_three_lists() -> None:
    p, r = family(), proof()
    assert diagnose_family(p | {"members": ["c1", "c1"]}, r).reason == "duplicate_member"
    assert diagnose_family(p | {"members": ["c2"]}, r).reason == "extra_child"
    assert diagnose_family(p | {"children": p["children"][:1]}, r).member == "c2"
    p["children"][1]["id"] = "c1"
    assert diagnose_family(p, r).reason == "duplicate_child"
    r["children"][1]["id"] = "c2"
    assert diagnose_family(family(), r).reason == "duplicate_account"
    r["children"][1]["id"] = "c3"
    assert diagnose_family(family(), r).reason == "account_membership"


def test_concurrent_arrival_order_does_not_change_decision_or_localization() -> None:
    p, r = family(), proof()
    p["children"].append(child("c3", 10, 1))
    p.update(members=["c1", "c2", "c3"], limit=[260, 11], used=[130, 6])
    r["children"].append({"id": "c3", "used": [10, 1], "unresolved": 0})
    before = deepcopy((p, r))
    reference = diagnose_family(p, r)
    assert reference.decision == "continue"
    for ids, records, accounts in product(
        permutations(p["members"]), permutations(p["children"]), permutations(r["children"])
    ):
        state = p | {"members": list(ids), "children": list(records)}
        receipt: Record = {"children": list(accounts)}
        assert diagnose_family(state, receipt) == reference
        bad = deepcopy(receipt)
        next(x for x in bad["children"] if x["id"] == "c3")["unresolved"] = 1
        assert diagnose_family(state, bad).member == "c3"
    assert (p, r) == before


@pytest.mark.parametrize("axis", [0, 1])
def test_equal_parent_sum_cannot_hide_shift_between_siblings(axis: int) -> None:
    r = proof()
    r["children"][0]["used"][axis] += 1
    r["children"][1]["used"][axis] -= 1
    result = diagnose_family(family(), r)
    assert result.decision == "review" and result.reason == "account_mismatch"
    assert result.member == "c1" and f"receipt.children[c1].used[{axis}]" in result.evidence


@pytest.mark.parametrize("axis", [0, 1])
def test_quota_and_cumulative_counts_are_checked_on_each_axis(axis: int) -> None:
    p, r = family(), proof()
    child_usage = p["children"][1]["used"][axis]
    p["children"][1]["quota"][axis] = child_usage - 1
    assert diagnose_family(p, r).reason == "child_over_quota"
    p["children"][1]["quota"][axis] = child_usage
    assert diagnose_family(p, r).decision == "continue"
    p["children"][0]["quota"][axis] = p["children"][0]["used"][axis]
    p["limit"][axis] = p["used"][axis]
    assert diagnose_family(p, r).decision == "continue"
    p["limit"][axis] -= 1
    assert diagnose_family(p, r).reason == "parent_over_limit"
    p = family()
    p["limit"][axis] -= 1
    assert diagnose_family(p, r).reason == "overallocated"
    for delta in (-1, 1):
        p = family()
        p["used"][axis] += delta
        assert diagnose_family(p, r).reason == "usage_mismatch"


def test_exhaustive_small_budget_grid() -> None:
    for axis, a, b, cap, qa, qb in product(
        range(2), range(3), range(3), range(5), range(3), range(3)
    ):
        p, r = family(), proof()
        p["base"][axis] = 1
        p["limit"][axis] = 1 + cap
        p["used"][axis] = 1 + a + b
        for i, (seen, quota) in enumerate(((a, qa), (b, qb))):
            p["children"][i]["quota"][axis] = quota
            p["children"][i]["used"][axis] = seen
            r["children"][1 - i]["used"][axis] = seen
        allowed = a <= qa and b <= qb and qa + qb <= cap
        assert (diagnose_family(p, r).decision == "continue") == allowed


@pytest.mark.parametrize("state_factory", [fresh, merged])
def test_unseen_orphan_accounts_expose_a_prefix_only_limit(state_factory: Any) -> None:
    state = state_factory()
    assert diagnose_family(state).decision == "continue"
    assert diagnose_family(state, proof()).decision == "review"


@pytest.mark.parametrize("bad", [-1, False, 1.5, "1", None])
def test_strict_nonnegative_counts(bad: object) -> None:
    p, r = family(), proof()
    p["children"][0]["quota"][0] = bad
    assert diagnose_family(p, r).reason == "invalid_evidence"
    r["children"][0]["used"][1] = bad
    assert diagnose_family(family(), r).decision == "review"


@pytest.mark.parametrize("bad", ["member", "c0", "c01", "c123456789", "c1.json", "c1\n"])
def test_only_anonymous_member_names_are_allowed(bad: str) -> None:
    p = family()
    p["members"][0] = bad
    result = diagnose_family(p, proof())
    assert result.reason == "invalid_evidence" and bad not in result.evidence


def test_every_required_field_and_pair_length_is_checked() -> None:
    for scope in ("parent", "child", "proof", "account"):
        state, receipt = family(), proof()
        target = {
            "parent": state,
            "child": state["children"][1],
            "proof": receipt,
            "account": receipt["children"][0],
        }[scope]
        for key in list(target):
            value = target.pop(key)
            assert diagnose_family(state, receipt).decision == "review"
            target[key] = value
    for used in ([], [100], [100, 2, 3]):
        assert diagnose_family(family() | {"used": used}, proof()).decision == "review"


@pytest.mark.parametrize("key", ["node", "action", "label", "result", "path", "future", "after"])
def test_redaction_before_checks_including_nested_inputs(key: str) -> None:
    for k in range(4):
        p, r = family(), proof()
        p["match"] = False
        target = (p, p["children"][0], r, r["children"][0])[k]
        target[key] = "redacted-value"
        with pytest.raises(InputError) as exc:
            diagnose_family(p, r)
        assert "redacted-value" not in str(exc.value)


def test_read_only_cli_and_duplicate_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = tmp_path / "prefix.json", tmp_path / "account.json"
    a.write_text(json.dumps(family()), encoding="utf8")
    b.write_text(json.dumps(proof()), encoding="utf8")
    old = {p: p.read_bytes() for p in tmp_path.iterdir()}
    monkeypatch.setattr(sys, "argv", ["fin_family", str(a), "--receipt", str(b)])
    main()
    assert json.loads(capsys.readouterr().out) == diagnose_family(family(), proof()).model_dump(
        mode="json"
    )
    assert old == {p: p.read_bytes() for p in tmp_path.iterdir()}
    b.write_text('{"children":[{"id":"c1","id":"private-value"}]}', encoding="utf8")
    with pytest.raises(SystemExit) as exc:
        main()
    output = capsys.readouterr()
    assert exc.value.code == 2 and not output.out and "private-value" not in output.err
