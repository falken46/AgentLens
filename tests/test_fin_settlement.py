"""Entirely synthetic local fixtures. Even the external-import branch uses no real bills."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from agentlens.diagnosis.fin_settlement import (
    SettlementDiagnosis,
    diagnose_open_request,
    diagnose_settlement,
    load_charges,
    response_scope,
)
from agentlens.diagnosis.fin_settlement_limits import check_reservations

Row = dict[str, Any]


def _raw(obj: Row) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _hash(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


@pytest.fixture()
def sample() -> Row:
    usage = dict(prompt=8, completion=2, cached=0)
    session: Row = dict(
        owner="p",
        parent=None,
        phase="completed",
        tokens=10,
        tool_count=0,
        turn=1,
        event_seq=4,
        version=2,
        checksum="e" * 64,
    )
    link: Row = dict(
        call=1,
        logical_sha="1" * 64,
        attempt_id="1",
        attempt=1,
        owner="p",
        turn=1,
        seq=2,
        started_ms=110,
        request_sha="2" * 64,
    )
    events: list[Row] = [
        dict(owner="p", parent=None, turn=1, seq=i, kind=kind, at_ms=i * 50)
        for i, kind in enumerate(("start", "request", "response", "end"), 1)
    ]
    events[1].update(logical_sha="1" * 64)
    events[2].update(usage=usage, model_sha="4" * 64, retries=0)
    prefix: Row = dict(
        attempts=[link],
        meter=[
            dict(
                call=1,
                request_sha="2" * 64,
                response_sha="3" * 64,
                started_ms=105,
                ended_ms=140,
                state="settled",
                usage=usage,
            )
        ],
        trace_sha="a" * 64,
        events=events,
        database=[session],
        audit=[],
        checkpoint=dict(
            cutoff_ms=220, max_call=1, trace_sha="a" * 64, trace_count=4, sessions=[session.copy()]
        ),
    )
    receipt: Row = dict(
        replies=[
            dict(
                link=link.copy(),
                received_ms=135,
                response_sha="3" * 64,
                transport_sha=None,
                model_sha="4" * 64,
                usage=usage,
                total_tokens=10,
                cache_miss=8,
            )
        ]
    )
    charges: Row = dict(
        rows=[
            dict(
                call=1,
                request_sha="2" * 64,
                response_sha="3" * 64,
                reserved_nano=100,
                recorded_nano=15,
                estimated_nano=12,
            )
        ]
    )
    origin = dict(kind="fixture", issuer_sha="5" * 64, account_sha="6" * 64)
    statement: Row = dict(
        **origin,
        schema_id="fin.statement.v1",
        units_per_cny=10**9,
        currency="CNY",
        scope_sha=response_scope(["3" * 64]),
        opened_ms=90,
        closed_ms=250,
        final=True,
        count=1,
        total_nano=12,
        rows=[
            dict(
                transaction_sha="7" * 64,
                response_sha="3" * 64,
                state="posted",
                posted_ms=240,
                amount_nano=12,
            )
        ],
    )
    anchor: Row = dict(**origin, observed_ms=260)
    return dict(
        prefix=prefix,
        receipt=receipt,
        charges=charges,
        statement=statement,
        anchor=anchor,
        now_ms=270,
        max_age_ms=20,
    )


def _check(data: Row) -> SettlementDiagnosis:
    blob = _raw(data["statement"])
    args = {**data, "statement": blob, "anchor": {"file_sha": _hash(blob), **data["anchor"]}}
    result = diagnose_settlement(**args)
    assert not result.can_resume
    return result


def test_controlled_proof_never_creates_paid_amount(sample: Row) -> None:
    result = _check(sample)
    assert result.status == "matched" and result.reason == "fixture_matched"
    assert result.recorded_nano == 15 and result.estimated_nano == 12
    assert result.billing == "unknown" and result.settled_nano is None
    assert result.decision == "review" and result.recovery == "preserve_completion"


def test_external_import_contract_with_fake_bytes_only(sample: Row) -> None:
    # Exercise the caller-authenticated branch in memory. No artifact is exported.
    sample["anchor"]["kind"] = sample["statement"]["kind"] = "external"
    result = _check(sample)
    assert result.decision == "archive_only" and result.billing == "matched"
    assert result.settled_nano == 12 and result.recorded_nano == 15
    assert not result.can_resume


@pytest.mark.parametrize("phase", ["completed", "stopped"])
def test_real_response_alone_never_settles(sample: Row, phase: str) -> None:
    for group in (sample["prefix"]["database"], sample["prefix"]["checkpoint"]["sessions"]):
        group[0]["phase"] = phase
    result = diagnose_settlement(sample["prefix"], sample["receipt"], sample["charges"])
    assert result.response_status == "matched" and result.status == "incomplete"
    assert result.reason == "no_independent_statement" and result.billing == "unknown"
    assert result.recovery == ("preserve_stop" if phase == "stopped" else "preserve_completion")
    assert result.settled_nano is None and not result.can_resume


def test_no_provider_means_hold_even_with_billing(sample: Row) -> None:
    sample["receipt"] = None
    result = _check(sample)
    assert result.reason == "unverified_execution" and result.recovery == "hold"


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("opened_ms", 120, "incomplete_window"),
        ("closed_ms", 261, "stale_or_future_statement"),
        ("closed_ms", 249, "stale_or_future_statement"),
        ("currency", "USD", "malformed_statement_or_anchor"),
        ("units_per_cny", 10**6, "malformed_statement_or_anchor"),
        ("units_per_cny", 1e9, "malformed_statement_or_anchor"),
        ("account_sha", "8" * 64, "source_mismatch"),
        ("issuer_sha", "8" * 64, "source_mismatch"),
        ("scope_sha", "9" * 64, "scope_mismatch"),
        ("kind", "external", "source_mismatch"),
        ("final", False, "open_statement"),
        ("count", 0, "invalid_row_count"),
        ("total_nano", 13, "total_mismatch"),
        ("total_nano", None, "no_statement_total"),
        ("expected", "paid", "malformed_statement_or_anchor"),
    ],
)
def test_header_boundaries(sample: Row, key: str, value: object, reason: str) -> None:
    sample["statement"][key] = value
    result = _check(sample)
    assert result.reason == reason and result.status != "matched" and result.settled_nano is None


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("response_sha", "9" * 64, "foreign_payment"),
        ("state", "pending", "unconfirmed_payment"),
        ("state", "refunded", "adjusted_payment"),
        ("state", "voided", "adjusted_payment"),
        ("state", "unknown", "unconfirmed_payment"),
        ("state", "disputed", "adjusted_payment"),
        ("posted_ms", 50, "payment_time"),
        ("posted_ms", 251, "payment_time"),
        ("amount_nano", -1, "malformed_statement_or_anchor"),
        ("amount_nano", 12.0, "malformed_statement_or_anchor"),
        ("amount_nano", False, "malformed_statement_or_anchor"),
        ("amount_nano", None, "unconfirmed_payment"),
        ("amount_nano", 11, "amount_mismatch"),
    ],
)
def test_payment_boundaries(sample: Row, key: str, value: object, reason: str) -> None:
    sample["statement"]["rows"][0][key] = value
    assert _check(sample).reason == reason


def test_zero_requires_explicit_entry(sample: Row) -> None:
    sample["statement"]["rows"][0]["amount_nano"] = 0
    sample["statement"]["total_nano"] = 0
    sample["charges"]["rows"][0].update(recorded_nano=0, estimated_nano=0)
    assert _check(sample).status == "matched"
    sample["statement"].update(count=0, rows=[])
    assert _check(sample).reason == "missing_payment"


def test_duplicate_or_rebilled(sample: Row) -> None:
    rows = sample["statement"]["rows"]
    rows.append(rows[0].copy())
    sample["statement"].update(count=2, total_nano=24)
    assert _check(sample).reason == "duplicate_transaction"
    rows[1]["transaction_sha"] = "8" * 64
    assert _check(sample).reason == "multiple_payments"


def test_untrusted_digest_and_duplicate_json_key(sample: Row) -> None:
    sample["anchor"]["file_sha"] = "0" * 64
    assert _check(sample).reason == "file_digest_mismatch"
    raw = b'{"amount":0,"amount":"NO_ECHO"}'
    sample["statement"] = raw
    sample["anchor"]["file_sha"] = _hash(raw)
    result = diagnose_settlement(**sample)
    assert result.reason == "malformed_statement_or_anchor" and "NO_ECHO" not in str(result)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"response_sha": "7" * 64}, "local_binding"),
        ({"recorded_nano": None}, "pending_local_amount"),
        ({"estimated_nano": 101}, "local_over_reservation"),
        ({"recorded_nano": 101}, "local_over_reservation"),
    ],
)
def test_local_cost_fields(sample: Row, change: Row, reason: str) -> None:
    sample["charges"]["rows"][0].update(change)
    assert _check(sample).reason == reason


def test_import_only_selected_meter_rows(tmp_path: Path) -> None:
    path = tmp_path / "campaign.sqlite"
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(
            "CREATE TABLE calls (task,id,request_sha,provider_id,reserved,charged,estimated)"
        )
        con.executemany(
            "INSERT INTO calls VALUES (?,?,?,?,?,?,?)",
            [("t1", 1, "a" * 64, "no_echo", 99, 9, 8), ("t2", 2, "a" * 64, "other", 10, 1, 1)],
        )
    digest = _hash(path.read_bytes())
    result: Row = load_charges(tmp_path / "t1")
    assert len(result["rows"]) == 1 and result["rows"][0]["response_sha"] == _hash(b"no_echo")
    assert "no_echo" not in str(result) and digest == _hash(path.read_bytes())


def _hold(k: int, start: int, end: int | None, position: int = 1) -> Row:
    return dict(
        call=k,
        position=position,
        started_us=start,
        ended_us=end,
        reserved_nano=100,
        recorded_nano=10 if end is not None else None,
        state="settled" if end is not None else "pending",
    )


def test_hold_release_order_and_integer_ceiling() -> None:
    rows = [_hold(1, 5, 9), _hold(2, 4, 6), _hold(3, 7, 12)]
    result = check_reservations(rows, cap_nano=210)
    assert result.status == "matched" and result.peak_exposure_nano == 210
    assert result.held_nano == 0 and result.recorded_nano == 30 and result.peak_active == 2
    assert not result.can_resume and result == check_reservations(rows[::-1], cap_nano=210)
    assert check_reservations(rows, cap_nano=209).reason == "ceiling_exceeded"


def test_unconfirmed_money_remains_held() -> None:
    rows = [_hold(1, 1, None), _hold(2, 2, 3)]
    result = check_reservations(rows, cap_nano=300)
    assert result.status == "incomplete" and result.held_nano == 100 and result.active == 1
    assert result.recorded_nano == 10 and not result.can_resume


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([], "no_reservations"),
        ([_hold(1, 1, 2), _hold(1, 3, 4)], "duplicate_call"),
        ([_hold(1, 1, 3), _hold(2, 3, 4, 2)], "positions_overlap"),
        ([_hold(1, 1, 3), _hold(2, 2, 4), _hold(3, 2, 3)], "too_many_in_flight"),
        ([_hold(1, 4, 1)], "invalid_release"),
        ([dict(_hold(1, 1, 4), recorded_nano=101)], "invalid_release"),
        ([dict(_hold(1, 1, None), recorded_nano=0)], "inconsistent_pending"),
        ([dict(_hold(1, 1, 4), recorded_nano=None)], "missing_local_debit"),
        ([dict(_hold(1, 1, 4), reserved_nano=False)], "invalid_reservation"),
    ],
)
def test_unsafe_reservation_intervals(rows: list[Row], reason: str) -> None:
    result = check_reservations(rows, cap_nano=400)
    assert result.reason == reason and result.status != "matched" and not result.can_resume


def test_halted_meter_and_invalid_limits() -> None:
    rows = [_hold(1, 3, 4)]
    assert check_reservations(rows, cap_nano=200, halted=True).reason == "meter_halted"
    assert check_reservations(rows, cap_nano=200, max_active=0).reason == "invalid_policy"


@pytest.fixture()
def open_case(sample: Row) -> tuple[Row, Row]:
    prefix = sample["prefix"]
    prefix.update(events=prefix["events"][:2], checkpoint=None)
    prefix["database"][0].update(phase="model_pending", event_seq=2, tokens=0)
    prefix["meter"][0].update(state="pending", response_sha=None, usage=None, ended_ms=None)
    sample["charges"]["rows"][0].update(response_sha=None, recorded_nano=None, estimated_nano=None)
    return prefix, sample["charges"]


def test_unacknowledged_intent_never_releases_money(open_case: tuple[Row, Row]) -> None:
    prefix, charges = open_case
    output = diagnose_open_request(prefix, None, charges)
    assert output.status == "incomplete" and output.held_nano == 100
    assert output.billing == "unknown" and output.recovery == "hold" and not output.can_resume


@pytest.mark.parametrize(
    ("where", "change", "reason"),
    [
        ("events", {"seq": 4}, "open_checkpoint_binding"),
        ("attempts", {"attempt": 2}, "open_attempt_binding"),
        ("attempts", {"logical_sha": "9" * 64}, "open_checkpoint_binding"),
        ("meter", {"state": "settled"}, "inconsistent_hold"),
        ("meter", {"ended_ms": 140}, "inconsistent_hold"),
        ("database", {"phase": "completed"}, "invalid_open_evidence"),
        ("database", {"tokens": 1}, "open_checkpoint_binding"),
        ("rows", {"recorded_nano": 0}, "inconsistent_hold"),
        ("rows", {"response_sha": "1" * 64}, "inconsistent_hold"),
        ("rows", {"request_sha": "1" * 64}, "open_attempt_binding"),
    ],
)
def test_open_attempt_conflicts(
    open_case: tuple[Row, Row], where: str, change: Row, reason: str
) -> None:
    prefix, charges = open_case
    (charges if where == "rows" else prefix)[where][0].update(change)
    result = diagnose_open_request(prefix, None, charges)
    assert result.status == "conflict" and result.reason == reason
    assert result.held_nano is None and result.billing == "unknown" and not result.can_resume


def test_open_attempt_requires_no_replies_and_one_intent(open_case: tuple[Row, Row]) -> None:
    prefix, charges = open_case
    assert diagnose_open_request(prefix, {"replies": []}, charges).reason == "unexpected_reply"
    prefix["attempts"].append(prefix["attempts"][0].copy())
    result = diagnose_open_request(prefix, None, charges)
    assert result.reason == "unsupported_open_history" and not result.can_resume
