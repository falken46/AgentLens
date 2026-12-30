"""Reconcile one closed Fin position with a separately trusted billing export.

A model response is not a posted transaction. Checkpoint state and financial
evidence are reported separately. No result permits an automatic replay.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentlens.diagnosis.fin_recovery import InputError, _read, _unique
from agentlens.diagnosis.fin_response import State, _Attempt, _Audit, _Event, diagnose_response
from agentlens.diagnosis.fin_response import _Meter as _ResponseMeter
from agentlens.diagnosis.fin_response_io import load_position

_Nat = Annotated[int, Field(ge=0)]
_Pos = Annotated[int, Field(gt=0)]
_Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Kind = Literal["external", "fixture"]
_Units = Annotated[int, Field(ge=1_000_000_000, le=1_000_000_000)]
_Recovery = Literal["hold", "preserve_stop", "preserve_completion"]
_RecordMap = dict[str, object]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Charge(_Record):
    call: _Pos
    request_sha: _Sha
    response_sha: _Sha | None
    reserved_nano: _Pos
    recorded_nano: _Nat | None
    estimated_nano: _Nat | None


class _Local(_Record):
    rows: list[_Charge]


class _Meter(_Record):
    call: _Pos
    request_sha: _Sha
    response_sha: _Sha
    started_ms: _Pos
    ended_ms: _Pos


class _Source(_Record):
    kind: _Kind
    issuer_sha: _Sha
    account_sha: _Sha


class _Anchor(_Source):
    file_sha: _Sha
    observed_ms: _Pos


class _Payment(_Record):
    transaction_sha: _Sha
    response_sha: _Sha
    state: Literal["posted", "pending", "unknown", "refunded", "voided", "disputed"]
    posted_ms: _Pos | None
    amount_nano: _Nat | None


class _Statement(_Source):
    schema_id: Literal["fin.statement.v1"]
    currency: Literal["CNY"]
    units_per_cny: _Units
    scope_sha: _Sha
    opened_ms: _Nat
    closed_ms: _Pos
    final: bool
    count: _Nat
    total_nano: _Nat | None
    rows: list[_Payment]


class SettlementDiagnosis(_Record):
    status: State
    reason: str
    response_status: State
    response_reason: str
    recovery: _Recovery
    evidence: Literal["none", "fixture", "external"]
    billing: Literal["unknown", "matched"]
    can_resume: Literal[False] = False
    decision: Literal["review", "archive_only"]
    call: int | None
    requests: int
    estimated_nano: int | None
    recorded_nano: int | None
    settled_nano: int | None


class _Problem(NamedTuple):
    status: State
    reason: str
    call: int | None = None


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def response_scope(response_ids: list[str]) -> str:
    """Digest of sorted, redacted response IDs for one complete position."""
    return _digest(json.dumps(sorted(response_ids), separators=(",", ":")).encode("utf8"))


def load_charges(folder: Path) -> _RecordMap:
    """Read only local estimates and holds. Amounts are integer billionths of CNY."""
    path = folder.resolve()
    uri = (path.parent / "campaign.sqlite").as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            rows = db.execute(
                "SELECT id,request_sha,provider_id,reserved,charged,estimated "
                "FROM calls WHERE task=? ORDER BY id",
                (path.name,),
            ).fetchall()
        return {
            "rows": [
                dict(
                    call=k,
                    request_sha=req,
                    response_sha=_digest(reply.encode()) if reply else None,
                    reserved_nano=reserve,
                    recorded_nano=recorded,
                    estimated_nano=estimate,
                )
                for k, req, reply, reserve, recorded, estimate in rows
            ]
        }
    except (AttributeError, sqlite3.Error, OSError):
        raise InputError("unreadable local cost records") from None


def _check_costs(charges: list[_Charge], meter: dict[int, _Meter]) -> _Problem | None:
    seen: set[int] = set()
    for row in charges:
        if row.call in seen:
            return _Problem("conflict", "duplicate_local_charge", row.call)
        seen.add(row.call)
        entry = meter.get(row.call)
        if (
            not entry
            or row.request_sha != entry.request_sha
            or row.response_sha != entry.response_sha
        ):
            return _Problem("conflict", "local_binding", row.call)
        if row.recorded_nano is None or row.estimated_nano is None:
            return _Problem("incomplete", "pending_local_amount", row.call)
        if row.recorded_nano > row.reserved_nano or row.estimated_nano > row.reserved_nano:
            return _Problem("conflict", "local_over_reservation", row.call)
    if seen != meter.keys():
        return _Problem("incomplete", "missing_local_charge")
    return None


def _check_export(
    export: _Statement,
    anchor: _Anchor,
    now_ms: int,
    max_age_ms: int,
    charges: list[_Charge],
    meter: dict[int, _Meter],
) -> _Problem | None:
    if (export.kind, export.issuer_sha, export.account_sha) != (
        anchor.kind,
        anchor.issuer_sha,
        anchor.account_sha,
    ):
        return _Problem("conflict", "source_mismatch")
    if not export.final:
        return _Problem("incomplete", "open_statement")
    if not (
        0 <= now_ms - anchor.observed_ms <= max_age_ms
        and 0 <= now_ms - export.closed_ms <= max_age_ms
        and export.closed_ms <= anchor.observed_ms
    ):
        return _Problem("incomplete", "stale_or_future_statement")
    if export.opened_ms > min(m.started_ms for m in meter.values()) or export.closed_ms < max(
        m.ended_ms for m in meter.values()
    ):
        return _Problem("conflict", "incomplete_window")
    expected = {meter[c.call].response_sha: c for c in charges}
    if export.scope_sha != response_scope(list(expected)):
        return _Problem("conflict", "scope_mismatch")
    if export.count != len(export.rows):
        return _Problem("conflict", "invalid_row_count")
    transactions: set[str] = set()
    seen: set[str] = set()
    total = 0
    for payment in export.rows:
        cost = expected.get(payment.response_sha)
        if not cost:
            return _Problem("conflict", "foreign_payment")
        k = cost.call
        if payment.transaction_sha in transactions:
            return _Problem("conflict", "duplicate_transaction", k)
        if payment.response_sha in seen:
            return _Problem("conflict", "multiple_payments", k)
        transactions.add(payment.transaction_sha)
        seen.add(payment.response_sha)
        if payment.state in {"refunded", "voided", "disputed"}:
            return _Problem("conflict", "adjusted_payment", k)
        if payment.state != "posted" or payment.posted_ms is None or payment.amount_nano is None:
            return _Problem("incomplete", "unconfirmed_payment", k)
        if not meter[k].started_ms <= payment.posted_ms <= export.closed_ms:
            return _Problem("conflict", "payment_time", k)
        if payment.amount_nano != cost.estimated_nano:
            return _Problem("conflict", "amount_mismatch", k)
        total += payment.amount_nano
    if seen != expected.keys():
        return _Problem("incomplete", "missing_payment")
    if export.total_nano is None:
        return _Problem("incomplete", "no_statement_total")
    if export.total_nano != total:
        return _Problem("conflict", "total_mismatch")
    return None


def diagnose_settlement(
    prefix: _RecordMap,
    receipt: _RecordMap | None,
    charges: _RecordMap,
    *,
    statement: bytes | None = None,
    anchor: _RecordMap | None = None,
    now_ms: int | None = None,
    max_age_ms: int = 86_400_000,
) -> SettlementDiagnosis:
    """Compare a normalized export with local estimates under a detached trust anchor.

    The caller must authenticate the issuer, the account and the byte digest out
    of band. Supplying a second copy of untrusted file metadata is insufficient.
    The time limit controls evidence acceptance, never permission to execute.
    """
    response = diagnose_response(prefix, receipt)
    estimated: int | None = None
    recorded: int | None = None
    evidence: Literal["none", "fixture", "external"] = "none"
    recovery: _Recovery = "hold"

    def finish(issue: _Problem) -> SettlementDiagnosis:
        verified = issue.status == "matched" and evidence == "external"
        return SettlementDiagnosis(
            status=issue.status,
            reason=issue.reason,
            response_status=response.status,
            response_reason=response.reason,
            recovery=recovery,
            evidence=evidence,
            billing="matched" if verified else "unknown",
            decision="archive_only" if verified else "review",
            call=issue.call,
            requests=response.requests,
            estimated_nano=estimated,
            recorded_nano=recorded,
            settled_nano=estimated if verified else None,
        )

    if response.status != "matched":
        return finish(_Problem(response.status, "unverified_execution", response.call))
    # The response validator has already bound the session list and per-call meter.
    sessions = prefix["database"]
    rows = prefix["meter"]
    if not isinstance(sessions, list) or not isinstance(rows, list):
        return finish(_Problem("conflict", "invalid_execution"))
    root = next(s for s in sessions if s["owner"] == "p")
    recovery = "preserve_stop" if root["phase"] == "stopped" else "preserve_completion"
    try:
        meter = {
            m["call"]: _Meter.model_validate({k: m[k] for k in _Meter.model_fields}) for m in rows
        }
        local = _Local.model_validate(charges)
    except ValidationError:
        return finish(_Problem("conflict", "invalid_local_ledger"))
    if problem := _check_costs(local.rows, meter):
        return finish(problem)
    estimated = sum(c.estimated_nano or 0 for c in local.rows)
    recorded = sum(c.recorded_nano or 0 for c in local.rows)

    if statement is None:
        return finish(_Problem("incomplete", "no_independent_statement"))
    if anchor is None or now_ms is None:
        return finish(_Problem("incomplete", "no_external_anchor_or_clock"))
    if type(now_ms) is not int or now_ms < 0 or type(max_age_ms) is not int or max_age_ms < 0:
        return finish(_Problem("conflict", "invalid_clock"))
    try:
        trusted = _Anchor.model_validate(anchor)
        if not isinstance(statement, bytes) or trusted.file_sha != _digest(statement):
            return finish(_Problem("conflict", "file_digest_mismatch"))
        data = json.loads(statement.decode("utf-8-sig"), object_pairs_hook=_unique)
        export = _Statement.model_validate(data)
    except (ValueError, RecursionError):
        return finish(_Problem("conflict", "malformed_statement_or_anchor"))
    if problem := _check_export(export, trusted, now_ms, max_age_ms, local.rows, meter):
        return finish(problem)
    evidence = export.kind
    return finish(
        _Problem("matched", "fixture_matched" if evidence == "fixture" else "statement_matched")
    )


class _OpenSession(_Record):
    owner: Literal["p"]
    parent: None
    phase: Literal["model_pending"]
    tokens: _Nat
    tool_count: _Nat
    turn: _Pos
    event_seq: _Pos
    version: _Pos
    checksum: _Sha


class _OpenPrefix(_Record):
    attempts: list[_Attempt]
    checkpoint: None
    trace_sha: _Sha
    events: list[_Event]
    database: list[_OpenSession]
    audit: list[_Audit]
    meter: list[_ResponseMeter]


class OpenRequestDiagnosis(_Record):
    status: Literal["incomplete", "conflict"]
    reason: str
    call: int | None
    held_nano: int | None
    billing: Literal["unknown"] = "unknown"
    decision: Literal["review"] = "review"
    recovery: Literal["hold"] = "hold"
    can_resume: Literal[False] = False


def diagnose_open_request(
    prefix: _RecordMap, receipt: _RecordMap | None, charges: _RecordMap
) -> OpenRequestDiagnosis:
    """Classify an unacknowledged first model attempt without treating it as a closed run.

    This narrow entry point accepts only one root, one intent, no tool effects
    and no observed reply. It neither cancels nor releases the reservation.
    """

    def conflict(reason: str) -> OpenRequestDiagnosis:
        return OpenRequestDiagnosis(status="conflict", reason=reason, call=None, held_nano=None)

    if receipt is not None:
        return conflict("unexpected_reply")
    try:
        data = _OpenPrefix.model_validate(prefix)
        local = _Local.model_validate(charges)
    except ValidationError:
        return conflict("invalid_open_evidence")
    if (
        len(data.attempts) != 1
        or len(data.meter) != 1
        or len(data.database) != 1
        or len(local.rows) != 1
        or data.audit
        or len(data.events) != 2
    ):
        return conflict("unsupported_open_history")
    start, request = data.events
    attempt, session, meter, cost = data.attempts[0], data.database[0], data.meter[0], local.rows[0]
    if (
        session.tokens
        or session.tool_count
        or session.version != 2
        or start.seq != 1
        or start.kind != "start"
        or request.kind != "request"
        or request.seq != 2
        or any(e.owner != "p" or e.parent is not None for e in data.events)
        or session.turn != request.turn
        or request.turn != attempt.turn
        or session.event_seq != request.seq
        or request.seq != attempt.seq
        or attempt.owner != "p"
        or attempt.logical_sha != request.logical_sha
    ):
        return conflict("open_checkpoint_binding")
    if (
        attempt.attempt != 1
        or attempt.attempt_id != str(attempt.call)
        or not (meter.call == attempt.call == cost.call)
        or not (meter.request_sha == attempt.request_sha == cost.request_sha)
        or not start.at_ms <= request.at_ms <= meter.started_ms <= attempt.started_ms
    ):
        return conflict("open_attempt_binding")
    if meter.state != "pending" or any(
        x is not None
        for x in (
            meter.usage,
            meter.ended_ms,
            meter.response_sha,
            cost.response_sha,
            cost.recorded_nano,
            cost.estimated_nano,
        )
    ):
        return conflict("inconsistent_hold")
    return OpenRequestDiagnosis(
        status="incomplete",
        reason="unacknowledged_attempt",
        call=attempt.call,
        held_nano=cost.reserved_nano,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Fin transaction reconciliation")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--statement", type=Path)
    parser.add_argument("--anchor", type=Path)
    parser.add_argument("--now-ms", type=int)
    parser.add_argument("--max-age-ms", type=int, default=86_400_000)
    args = parser.parse_args()
    try:
        data = load_position(args.folder)
        result = diagnose_settlement(
            data.prefix,
            data.receipt,
            load_charges(args.folder),
            statement=None if args.statement is None else args.statement.read_bytes(),
            anchor=None if args.anchor is None else _read(args.anchor),
            now_ms=args.now_ms,
            max_age_ms=args.max_age_ms,
        )
    except (InputError, ValueError, OSError, RecursionError):
        parser.error("unable to verify local evidence")
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
