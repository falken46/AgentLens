"""Synthetic redacted inputs only. No Fin session, labels or post-cut trace required."""

from __future__ import annotations

import json
import sys
from itertools import product
from pathlib import Path

import pytest

from agentlens.diagnosis.fin_recovery import InputError, diagnose_recovery, main


def prefix(phase: str, **fields: object) -> dict[str, object]:
    return {"seq": 4, "phase": phase, "runtime_match": True, "unresolved_count": 0, **fields}


def pending(**fields: object) -> dict[str, object]:
    record = prefix(
        "tool_pending",
        tool_count=2,
        completed_tools=1,
        kind="report",
        approval="granted",
        operation="o2",
        binding_match=True,
    )
    return {**record, **fields}


def proof(**fields: object) -> dict[str, object]:
    return dict(operation="o2", slot="match", intent="match", report="match", done="match") | fields


@pytest.mark.parametrize(
    "phase",
    ["ready", "summary_done", "output_check", "output_ready", "revising", "completed", "stopped"],
)
def test_committed_state_or_normal_end(phase: str) -> None:
    result = diagnose_recovery(prefix(phase))
    assert result.decision == "continue" and result.mode == "prefix_only"
    assert (result.reason == "reuse_terminal") == (phase in {"completed", "stopped"})
    assert result.evidence == ("prefix.phase",) and result.seq == 4


@pytest.mark.parametrize("phase", ["summary_pending", "model_pending", "untracked", "unknown"])
def test_pending_request_never_infers_delivery(phase: str) -> None:
    state = prefix(phase)
    assert diagnose_recovery(state).decision == "review"
    assert diagnose_recovery(state, proof()).decision == "review"


def test_queue_progress_and_single_outstanding_call() -> None:
    for phase, n in product(("tools_pending", "tools_done"), range(4)):
        result = diagnose_recovery(prefix(phase, tool_count=2, completed_tools=n))
        assert (result.decision == "continue") == (n <= 2 and (n == 2) == (phase == "tools_done"))
    assert diagnose_recovery(pending(completed_tools=2), proof()).decision == "review"
    assert diagnose_recovery(pending(tool_count=0), proof()).decision == "review"
    assert diagnose_recovery(prefix("tools_done")).decision == "review"


def test_approval_is_distinct_from_grant_and_delivery() -> None:
    waiting = pending(phase="waiting_approval", approval="pending")
    assert diagnose_recovery(waiting).decision == "request_approval"
    assert diagnose_recovery(waiting, proof()).decision == "review"
    assert diagnose_recovery(waiting | {"binding_match": False}).decision == "review"
    denied = pending(approval="denied")
    assert diagnose_recovery(denied).reason == "reuse_denial"
    assert diagnose_recovery(denied).decision == "continue"
    assert diagnose_recovery(denied, proof()).decision == "review"
    assert diagnose_recovery(pending()).decision == "review"
    assert diagnose_recovery(pending(kind="other"), proof()).decision == "review"


def test_unbound_tool_always_pauses_even_if_report_exists() -> None:
    state = prefix("tool_pending", kind="other", approval="none", tool_count=1, completed_tools=0)
    assert diagnose_recovery(state).reason == "unconfirmed_tool"
    assert diagnose_recovery(state | {"kind": "report"}, proof()).decision == "review"


def test_only_two_of_256_delivery_observations_can_reuse_bound_report() -> None:
    options = ("match", "absent", "mismatch", "unknown")
    accepted = set()
    for slot, intent, report, done in product(options, repeat=4):
        receipt = proof(slot=slot, intent=intent, report=report, done=done)
        result = diagnose_recovery(pending(), receipt)
        assert result.mode == "with_receipt"
        if result.decision == "continue":
            accepted.add((slot, intent, report, done))
            assert ("missing_marker" in result.reason) == (done == "absent")
        else:
            assert result.decision == "review"
            assert any(
                e.startswith("receipt.") and e != "receipt.operation" for e in result.evidence
            )
    assert accepted == {
        ("match", "match", "match", "match"),
        ("match", "match", "match", "absent"),
    }


def test_same_prefix_with_and_without_independent_evidence() -> None:
    state, receipt = pending(), proof(done="absent")
    before = state.copy(), receipt.copy()
    assert diagnose_recovery(state).reason == "missing_receipt"
    assert diagnose_recovery(state, receipt).decision == "continue"
    assert diagnose_recovery(state, receipt | {"operation": "o3"}).reason == "other_operation"
    assert diagnose_recovery(state, receipt | {"report": "absent"}).decision == "review"
    assert "receipt.report" in diagnose_recovery(state, proof(report="mismatch")).evidence
    assert diagnose_recovery(state).decision == "review"
    assert (state, receipt) == before


def test_locator_and_anonymous_alias_do_not_encode_decisions() -> None:
    expected = diagnose_recovery(pending(), proof()).model_dump(exclude={"seq"})
    for seq, alias in ((0, "o1"), (999, "o125")):
        changed = diagnose_recovery(pending(seq=seq, operation=alias), proof(operation=alias))
        assert changed.seq == seq and changed.model_dump(exclude={"seq"}) == expected


def test_missing_fields_always_fail_closed() -> None:
    for data in (pending(), prefix("ready"), pending(phase="waiting_approval", approval="pending")):
        for key in data:
            short = {k: v for k, v in data.items() if k != key}
            receipt = proof() if data["phase"] == "tool_pending" else None
            assert diagnose_recovery(short, receipt).decision == "review"
    for key in proof():
        short_proof = {k: v for k, v in proof().items() if k != key}
        assert diagnose_recovery(pending(), short_proof).decision == "review"


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("runtime_match", False),
        ("runtime_match", "true"),
        ("runtime_match", 1),
        ("binding_match", False),
        ("binding_match", None),
        ("unresolved_count", 1),
        ("unresolved_count", -1),
        ("seq", False),
        ("seq", 1.0),
        ("seq", -1),
        ("tool_count", "2"),
        ("completed_tools", False),
        ("completed_tools", -1),
        ("operation", "o0"),
        ("operation", "o01"),
        ("operation", "o999999999"),
        ("operation", "private-path"),
        ("approval", "pending"),
        ("approval", "none"),
        ("phase", "waiting_approval"),
        ("phase", "completed"),
        ("kind", "unknown"),
    ],
)
def test_invalid_or_conflicting_state_cannot_be_repaired_by_receipt(
    field: str, bad: object
) -> None:
    assert diagnose_recovery(pending() | {field: bad}, proof()).decision == "review"


@pytest.mark.parametrize(
    "field",
    ["case", "node", "path", "label", "action", "resume_decision", "result", "future", "expected"],
)
def test_refuse_non_allowlisted_metadata_in_either_channel(field: str) -> None:
    for state, receipt in (
        (pending() | {field: "secret"}, proof()),
        (pending(), proof() | {field: "secret"}),
    ):
        with pytest.raises(InputError) as exc:
            diagnose_recovery(state, receipt)
        assert "secret" not in str(exc.value)


def test_cli_is_read_only_and_returns_machine_readable_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state, receipt = tmp_path / "x.json", tmp_path / "y.json"
    state.write_text(json.dumps(pending()), encoding="utf-8-sig")
    receipt.write_text(json.dumps(proof()), encoding="utf-8")
    contents = {f: f.read_bytes() for f in tmp_path.iterdir()}
    for extra, action in (([], "review"), (["--receipt", str(receipt)], "continue")):
        monkeypatch.setattr(sys, "argv", ["fin_recovery", str(state), *extra])
        main()
        output = json.loads(capsys.readouterr().out)
        assert output["decision"] == action and output["seq"] == 4
    assert contents == {f: f.read_bytes() for f in tmp_path.iterdir()}


@pytest.mark.parametrize(
    "source", ['{"seq":0,"seq":1}', '{"result":"secret"}', "null", "[]", "{invalid"]
)
def test_cli_rejects_malformed_data_without_echoing_it(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "case.json"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["fin_recovery", str(path)])
    with pytest.raises(SystemExit) as exc:
        main()
    captured = capsys.readouterr()
    assert exc.value.code == 2 and captured.out == "" and "secret" not in captured.err
