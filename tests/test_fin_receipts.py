"""Offline checks of the new, opt-in reconciliation interface."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from agentlens.diagnosis.fin_family import diagnose_family
from agentlens.diagnosis.fin_receipts import diagnose_receipts, main, prefix_digest
from agentlens.diagnosis.fin_recovery import InputError

Record = dict[str, Any]


def _op(n: int, owner: str, kind: str, **kw: object) -> Record:
    return dict(
        owner=owner,
        request_id=f"r{n}",
        attempt_id=f"a{n}",
        attempt=1,
        kind=kind,
        binding=f"{n:064x}",
        state="committed",
        **kw,
    )


def _bundle(*, merged: bool = False) -> Record:
    prefix: Record = dict(
        phase="tool_pending",
        match=True,
        unresolved=0,
        members=["c1"],
        base=[10, 1],
        used=[30, 2],
        limit=[50, 4],
        children=[
            dict(id="c1", phase="completed", match=True, unresolved=0, used=[20, 1], quota=[40, 3])
        ],
    )
    data: Record = dict(children=[dict(id="c1", used=[20, 1], unresolved=0)])
    if merged:
        prefix.update(phase="tools_done", members=[], children=[], base=[30, 2])
        data.update(children=[])
    head: Record = dict(
        batch="b1",
        version=10,
        cutoff_ms=2000,
        prefix_sha256=prefix_digest(prefix),
        currency="CNY",
        members=["c1"],
    )
    bills = [
        _op(1, "p", "model", tokens=10, fee_micros=3),
        _op(3, "c1", "model", tokens=20, fee_micros=5),
    ]
    tools = [_op(2, "p", "spawn", child_id="c1"), _op(4, "c1", "write", effect_id="w1")]
    for source, rows in (("billing", bills), ("tools", tools), ("checkpoint", tools + bills)):
        data[source] = dict(source=source, head=deepcopy(head), rows=deepcopy(rows))
    return dict(prefix=prefix, receipt=data, head=head, now_ms=2500)


@pytest.mark.parametrize("merged", [False, True])
def test_success_is_read_only_and_order_independent(merged: bool) -> None:
    data = _bundle(merged=merged)
    before = deepcopy(data)
    result = diagnose_receipts(**data)
    assert data == before
    assert result.decision == "continue"
    assert (result.fee_micros, result.currency) == (8, "CNY")
    for source in ("billing", "tools", "checkpoint"):
        data["receipt"][source]["rows"].reverse()
    assert diagnose_receipts(**data) == result


def test_unchanged_summary_api_and_optional_new_entry() -> None:
    data = _bundle()
    receipt = {"children": data["receipt"]["children"]}
    assert diagnose_family(data["prefix"], receipt).decision == "continue"
    result = diagnose_receipts(data["prefix"], receipt)
    assert result.reason == "missing_sources"
    assert result.missing == ("checkpoint", "billing", "tools", "head", "now_ms")
    assert result.fee_micros is None
    data["prefix"]["children"][0]["quota"] = [10, 1]
    assert diagnose_receipts(**data).reason == "child_over_quota"


@pytest.mark.parametrize("source", ["children", "checkpoint", "billing", "tools", "head", "now_ms"])
def test_no_source_means_review(source: str) -> None:
    data = _bundle()
    (data if source in {"head", "now_ms"} else data["receipt"]).pop(source)
    result = diagnose_receipts(**data)
    assert result.decision == "review"
    assert source in result.missing


@pytest.mark.parametrize(
    ("now", "reason"),
    [
        (1999, "stale_or_future_head"),
        (2000, "reconciled"),
        (62000, "reconciled"),
        (62001, "stale_or_future_head"),
        (True, "invalid_clock"),
    ],
)
def test_trusted_clock(now: int, reason: str) -> None:
    assert diagnose_receipts(**{**_bundle(), "now_ms": now}).reason == reason


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("version", 9),
        ("currency", "USD"),
        ("batch", "b2"),
        ("cutoff_ms", 1999),
        ("members", ["c2"]),
    ],
)
def test_sources_need_a_common_latest_head(key: str, value: object) -> None:
    data = _bundle()
    data["receipt"]["billing"]["head"][key] = value
    result = diagnose_receipts(**data)
    assert result.reason == "source_conflict" and result.evidence == ("billing.head",)


def test_prefix_cannot_be_swapped() -> None:
    data = _bundle()
    data["prefix"]["limit"][0] += 1
    assert diagnose_receipts(**data).reason == "checkpoint_digest_mismatch"


@pytest.mark.parametrize(
    ("source", "idx", "change", "reason"),
    [
        ("billing", 0, {"owner": "c1"}, "owner_mismatch"),
        ("billing", 0, {"request_id": "r9"}, "unpaired_request"),
        ("billing", 0, {"fee_micros": None}, "invalid_charge"),
        ("billing", 0, {"fee_micros": False}, "invalid_receipt"),
        ("billing", 0, {"fee_micros": -1}, "invalid_receipt"),
        ("billing", 0, {"fee_micros": 0}, "fee_micros_mismatch"),
        ("billing", 0, {"attempt": 2}, "additional_attempt"),
        ("billing", 0, {"attempt_id": "a9"}, "attempt_id_mismatch"),
        ("billing", 0, {"state": "pending"}, "unconfirmed_operation"),
        ("tools", 1, {"attempt_id": "a1"}, "duplicate_attempt"),
        ("tools", 1, {"binding": "a" * 64}, "binding_mismatch"),
        ("tools", 1, {"effect_id": "w2"}, "effect_id_mismatch"),
        ("tools", 1, {"effect_id": None}, "invalid_effect"),
        ("tools", 1, {"state": "unknown"}, "unconfirmed_operation"),
        ("tools", 0, {"child_id": "c2"}, "invalid_spawn"),
        ("checkpoint", 1, {"owner": "c7"}, "unknown_owner"),
    ],
)
def test_identity_charge_and_write_conflicts(
    source: str, idx: int, change: Record, reason: str
) -> None:
    data = _bundle()
    data["receipt"][source]["rows"][idx].update(change)
    result = diagnose_receipts(**data)
    assert result.decision == "review" and result.reason == reason
    assert result.fee_micros is None


@pytest.mark.parametrize("field", ["tokens", "fee_micros"])
def test_equal_totals_do_not_mask_wrong_rows(field: str) -> None:
    data = _bundle()
    rows = data["receipt"]["billing"]["rows"]
    rows[0][field] += 1
    rows[1][field] -= 1
    result = diagnose_receipts(**data)
    assert result.reason == f"{field}_mismatch"
    assert (result.member, result.request_id) == ("parent", "r1")


def test_duplicate_even_when_free_and_reused_write_effect() -> None:
    data = _bundle()
    rows = data["receipt"]["billing"]["rows"]
    rows.append({**rows[0], "attempt": 2, "attempt_id": "a5", "fee_micros": 0})
    assert diagnose_receipts(**data).reason == "duplicate_request"
    rows.pop()
    data["receipt"]["tools"]["rows"].append(_op(5, "p", "write", effect_id="w1"))
    assert diagnose_receipts(**data).reason == "duplicate_write"


def test_operation_sum_is_checked_against_prefix() -> None:
    data = _bundle()
    data["receipt"]["billing"]["rows"][0]["tokens"] = 11
    data["receipt"]["checkpoint"]["rows"][2]["tokens"] = 11
    assert diagnose_receipts(**data).reason == "total_mismatch"


@pytest.mark.parametrize(
    ("sent", "charges", "returned", "reason"),
    [
        (1, [8], [8], "missing_sources"),
        (2, [8, 0], [8], "repeated_local_request"),
        (1, [], [], "unconfirmed_local_charge"),
        (1, [8], [], "unconfirmed_local_response"),
        (1, [8], [7], "local_token_mismatch"),
    ],
)
def test_local_observations_only_explain(
    sent: int, charges: list[int], returned: list[int], reason: str
) -> None:
    data = _bundle()
    summary: Record = dict(
        children=data["receipt"]["children"],
        observations=[
            dict(
                owner="p",
                slot="a",
                sent=["d" * 64] * sent,
                charged_tokens=charges,
                returned_tokens=returned,
            )
        ],
    )
    result = diagnose_receipts(data["prefix"], summary)
    assert result.reason == reason and result.decision == "review"


def test_unknown_annotations_are_refused() -> None:
    data = _bundle()
    data["receipt"]["tools"]["rows"][0]["target"] = "DO_NOT_ECHO"
    with pytest.raises(InputError) as exc:
        diagnose_receipts(**data)
    assert "DO_NOT_ECHO" not in str(exc.value)


def test_cli_rejects_duplicate_json_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = _bundle()
    for name in ("prefix", "receipt", "head"):
        (tmp_path / name).write_text(json.dumps(sample[name]), encoding="utf8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fin_receipts",
            str(tmp_path / "prefix"),
            "--receipt",
            str(tmp_path / "receipt"),
            "--head",
            str(tmp_path / "head"),
            "--now-ms",
            "2500",
        ],
    )
    main()
    assert json.loads(capsys.readouterr().out)["decision"] == "continue"
    (tmp_path / "head").write_text('{"x":"DO_NOT_ECHO","x":1}', encoding="utf8")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "DO_NOT_ECHO" not in capsys.readouterr().err
