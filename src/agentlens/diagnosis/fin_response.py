"""Reconcile an archived Fin family against observed model responses.

This is deliberately narrower than settlement or recovery. The caller supplies
redacted observations from a closed run. No output authorizes a retry.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentlens.diagnosis.fin_recovery import InputError, _read

Nat = Annotated[int, Field(ge=0)]
Pos = Annotated[int, Field(gt=0)]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Owner = Annotated[str, Field(pattern=r"^(p|c[1-9][0-9]{0,7})$")]
Tool = Literal["spawn", "read", "other"]
State = Literal["matched", "incomplete", "conflict"]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Usage(_Record):
    prompt: Pos
    completion: Nat
    cached: Nat

    @property
    def tokens(self) -> int:
        return self.prompt + self.completion


class _Attempt(_Record):
    call: Pos
    logical_sha: Sha
    attempt_id: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
    attempt: Pos
    owner: Owner
    turn: Pos
    seq: Pos
    started_ms: Pos
    request_sha: Sha


class _Reply(_Record):
    link: _Attempt
    received_ms: Pos
    response_sha: Sha
    transport_sha: Sha | None
    model_sha: Sha
    usage: _Usage
    total_tokens: Pos
    cache_miss: Nat | None


class _Meter(_Record):
    call: Pos
    request_sha: Sha
    response_sha: Sha | None
    started_ms: Pos
    ended_ms: Pos | None
    state: Literal["settled", "pending"]
    usage: _Usage | None


class _Session(_Record):
    owner: Owner
    parent: Owner | None
    phase: Literal["completed", "stopped"]
    tokens: Nat
    tool_count: Nat
    turn: Nat
    event_seq: Pos
    version: Pos
    checksum: Sha


class _Snapshot(_Record):
    cutoff_ms: Pos
    trace_count: Pos
    trace_sha: Sha
    max_call: Pos
    sessions: list[_Session]


class _Event(_Record):
    owner: Owner
    parent: Owner | None
    seq: Pos
    turn: Nat
    at_ms: Pos
    kind: Literal[
        "start",
        "end",
        "observe",
        "other",
        "request",
        "response",
        "propose",
        "start_tool",
        "finish_tool",
        "start_child",
        "finish_child",
    ]
    logical_sha: Sha | None = None
    usage: _Usage | None = None
    model_sha: Sha | None = None
    retries: Nat | None = None
    tool_sha: Sha | None = None
    tool: Tool | None = None
    name_sha: Sha | None = None
    result_sha: Sha | None = None
    ok: bool | None = None
    child: Owner | None = None


class _Audit(_Record):
    owner: Owner
    seq: Pos
    tool_sha: Sha
    name_sha: Sha
    result_sha: Sha
    ok: bool


class _Prefix(_Record):
    attempts: list[_Attempt] | None = None
    checkpoint: _Snapshot | None = None
    trace_sha: Sha
    events: list[_Event]
    database: list[_Session]
    audit: list[_Audit]
    meter: list[_Meter]


class _Responses(_Record):
    replies: list[_Reply]


class ResponseDiagnosis(_Record):
    status: State
    decision: Literal["review"] = "review"
    billing: Literal["unknown"] = "unknown"
    can_resume: Literal[False] = False
    reason: str
    field: str
    owner: str | None
    call: int | None
    missing: tuple[str, ...]
    requests: int
    attempts: int
    responses: int
    transport_ids: int
    confirmed_tokens: int | None
    tools: int
    started_tools: int
    failed_tools: int
    rejected_tools: int
    sessions: int


class _Issue(Exception):
    def __init__(
        self,
        reason: str,
        field: str,
        owner: str | None = None,
        call: int | None = None,
        *,
        missing: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.field = field
        self.owner = owner
        self.call = call
        self.missing = missing


def _sessions(data: _Prefix) -> dict[str, list[_Event]]:
    sessions = {row.owner: row for row in data.database}
    if "p" not in sessions or len(sessions) != len(data.database):
        raise _Issue("session_membership", "database")
    head = data.checkpoint
    if head is not None:
        if (
            len(head.sessions) != len(sessions)
            or len({row.owner for row in head.sessions}) != len(sessions)
            or any(row != sessions.get(row.owner) for row in head.sessions)
        ):
            raise _Issue("checkpoint_mismatch", "checkpoint.sessions")
        if (
            head.trace_count != len(data.events)
            or head.trace_sha != data.trace_sha
            or head.max_call != max((m.call for m in data.meter), default=0)
        ):
            raise _Issue("checkpoint_watermark", "checkpoint")
    groups: dict[str, list[_Event]] = defaultdict(list)
    for event in data.events:
        if head and event.at_ms > head.cutoff_ms:
            raise _Issue("event_after_cutoff", "events.at_ms", event.owner)
        groups[event.owner].append(event)
    if sessions.keys() != groups.keys():
        raise _Issue("session_membership", "events.owner")
    for owner, events in groups.items():
        row = sessions[owner]
        if row.version != 2 or row.parent != (None if owner == "p" else "p"):
            raise _Issue("session_header", "database", owner)
        if any(e.parent != row.parent for e in events):
            raise _Issue("parent_mismatch", "events.parent", owner)
        if any(e.seq != i for i, e in enumerate(events, 1)):
            raise _Issue("sequence_gap", "events.seq", owner)
        if any(e.at_ms > f.at_ms or e.turn > f.turn for e, f in pairwise(events)):
            raise _Issue("event_order", "events", owner)
        body = events[: row.event_seq]
        tail = events[row.event_seq :]
        if (
            len(body) != row.event_seq
            or body[0].kind != "start"
            or body[-1].kind != "end"
            or body[-1].turn != row.turn
            or any(e.kind in {"start", "end", "observe"} for e in body[1:-1])
            or any(e.kind != "observe" or e.turn != row.turn for e in tail)
        ):
            raise _Issue("terminal_boundary", "database.event_seq", owner)
    return groups


def _tools(data: _Prefix, groups: dict[str, list[_Event]]) -> None:
    audit = {(a.owner, a.seq): a for a in data.audit}
    if len(audit) != len(data.audit):
        raise _Issue("duplicate_audit", "audit")
    counts: Counter[str] = Counter()
    children: set[str] = set()
    for owner, events in groups.items():
        proposed: dict[tuple[int, str], _Event] = {}
        started: set[tuple[int, str]] = set()
        finished: set[tuple[int, str]] = set()
        closed: set[str] = set()
        births = 0
        spawns = 0
        for e in events:
            if e.kind in {"start_child", "finish_child"}:
                if owner != "p" or not e.child or e.child == "p" or e.child not in groups:
                    raise _Issue("unknown_child", "events.child", owner)
                if e.kind == "start_child":
                    if e.child in children or births >= spawns:
                        raise _Issue("unexpected_child_start", "events.child", owner)
                    children.add(e.child)
                    births += 1
                elif e.child in closed or e.child not in children:
                    raise _Issue("unexpected_child_end", "events.child", owner)
                else:
                    closed.add(e.child)
                continue
            if e.kind not in {"propose", "start_tool", "finish_tool"}:
                continue
            if not e.tool_sha or not e.name_sha or e.tool is None:
                raise _Issue("missing_tool_identity", "events.tool_sha", owner, missing=True)
            key = (e.turn, e.tool_sha)
            if e.kind == "propose":
                if key in proposed:
                    raise _Issue("duplicate_tool", "events.tool_sha", owner)
                proposed[key] = e
                continue
            prev = proposed.get(key)
            if not prev or prev.name_sha != e.name_sha or prev.tool != e.tool or key in finished:
                raise _Issue("tool_identity", "events.tool_sha", owner)
            if e.kind == "start_tool":
                if key in started or e.tool == "other" or (e.tool == "spawn" and owner != "p"):
                    raise _Issue("unexpected_tool_start", "events.tool", owner)
                started.add(key)
                if e.tool == "spawn":
                    spawns += 1
                continue
            if e.ok is None or (e.ok and key not in started) or not e.result_sha:
                raise _Issue("tool_state", "events.ok", owner)
            entry = audit.pop((owner, e.seq), None)
            if not entry:
                raise _Issue("missing_tool_audit", "audit", owner, missing=True)
            if (entry.name_sha, entry.tool_sha, entry.result_sha, entry.ok) != (
                e.name_sha,
                e.tool_sha,
                e.result_sha,
                e.ok,
            ):
                raise _Issue("tool_audit_mismatch", "audit", owner)
            counts[owner] += 1
            finished.add(key)
        if proposed.keys() != finished:
            raise _Issue("unclosed_tool", "events.tool_sha", owner, missing=True)
        if owner == "p" and (closed != children or births != spawns):
            raise _Issue("child_lifecycle", "events.child", owner)
    if audit or children != groups.keys() - {"p"}:
        raise _Issue("unpaired_tool_or_child", "audit/events")
    for s in data.database:
        if s.tool_count != (counts.total() if s.owner == "p" else counts[s.owner]):
            raise _Issue("tool_count_mismatch", "database.tool_count", s.owner)


def _trace_calls(
    data: _Prefix, groups: dict[str, list[_Event]]
) -> dict[tuple[str, int, int], tuple[_Event, _Event]]:
    calls = {}
    tokens: Counter[str] = Counter()
    for owner, events in groups.items():
        pending = None
        for e in events:
            if e.kind == "request":
                if pending or not e.logical_sha:
                    raise _Issue("invalid_request", "events.request", owner)
                pending = e
            if e.kind == "response":
                if pending is None or pending.turn != e.turn:
                    raise _Issue("response_order", "events.response", owner)
                if not e.usage or not e.model_sha:
                    raise _Issue("missing_response_usage", "events.usage", owner, missing=True)
                if e.retries != 0 or e.usage.cached > e.usage.prompt:
                    raise _Issue("retry_or_bad_usage", "events.response", owner)
                calls[owner, e.turn, pending.seq] = (pending, e)
                tokens[owner] += e.usage.tokens
                pending = None
        if pending:
            raise _Issue("missing_local_response", "events.response", owner, missing=True)
    for s in data.database:
        if s.tokens != (tokens.total() if s.owner == "p" else tokens[s.owner]):
            raise _Issue("token_count_mismatch", "database.tokens", s.owner)
    if not tokens["p"]:
        raise _Issue("no_parent_request", "events.request", "p", missing=True)
    return calls


def _reconcile(data: _Prefix, proof: _Responses | None) -> int:
    groups = _sessions(data)
    _tools(data, groups)
    calls = _trace_calls(data, groups)
    meter = {m.call: m for m in data.meter}
    if len(meter) != len(data.meter):
        raise _Issue("duplicate_meter_call", "meter.call")
    if not data.attempts:
        raise _Issue("missing_attempts", "attempts", missing=True)
    attempts: dict[int, _Attempt] = {}
    logical: set[str] = set()
    for a in data.attempts:
        if (
            a.attempt != 1
            or a.call in attempts
            or a.logical_sha in logical
            or a.attempt_id != str(a.call)
        ):
            raise _Issue("invalid_attempt", "attempts.attempt_id", a.owner, a.call)
        attempts[a.call] = a
        logical.add(a.logical_sha)
    replies = {r.link.call: r for r in proof.replies} if proof else {}
    if proof and len(replies) != len(proof.replies):
        raise _Issue("duplicate_response", "replies.link.call")
    if replies.keys() - attempts.keys():
        raise _Issue("foreign_response", "replies.link.call")
    if meter.keys() != attempts.keys():
        raise _Issue("unpaired_attempt", "attempts/meter", missing=True)
    identities: set[str] = set()
    transport: set[str] = set()
    missing = []
    total = 0
    for k, a in sorted(attempts.items()):
        pair = calls.pop((a.owner, a.turn, a.seq), None)
        if pair is None or pair[0].logical_sha != a.logical_sha:
            raise _Issue("request_position", "attempts.logical_sha", a.owner, k)
        req, res = pair
        m = meter[k]
        if m.state != "settled" or not m.response_sha or not m.usage or m.ended_ms is None:
            raise _Issue("unconfirmed_meter", "meter", a.owner, k, missing=True)
        if m.request_sha != a.request_sha or m.usage != res.usage:
            raise _Issue("meter_mismatch", "meter.request_sha/usage", a.owner, k)
        if not req.at_ms <= m.started_ms <= a.started_ms <= m.ended_ms <= res.at_ms:
            raise _Issue("attempt_time", "attempts.started_ms", a.owner, k)
        if m.response_sha in identities:
            raise _Issue("duplicate_response_id", "meter.response_sha", a.owner, k)
        identities.add(m.response_sha)
        reply = replies.get(k)
        if not reply:
            missing.append(k)
            continue
        if (
            reply.link != a
            or reply.response_sha != m.response_sha
            or reply.model_sha != res.model_sha
        ):
            raise _Issue("response_identity", "replies.link/response_sha/model_sha", a.owner, k)
        if reply.transport_sha is not None:
            if reply.transport_sha in transport:
                raise _Issue("duplicate_transport_id", "replies.transport_sha", a.owner, k)
            transport.add(reply.transport_sha)
        if not a.started_ms <= reply.received_ms <= m.ended_ms:
            raise _Issue("response_time", "replies.received_ms", a.owner, k)
        if (
            reply.usage != m.usage
            or reply.total_tokens != m.usage.tokens
            or (
                reply.cache_miss is not None and reply.cache_miss != m.usage.prompt - m.usage.cached
            )
        ):
            raise _Issue("response_usage", "replies.usage", a.owner, k)
        total += reply.total_tokens
    if calls:
        raise _Issue("unpaired_request", "events.request", missing=True)
    if missing:
        raise _Issue(
            "missing_provider", "replies", attempts[missing[0]].owner, missing[0], missing=True
        )
    if not data.checkpoint:
        raise _Issue("missing_checkpoint", "checkpoint", missing=True)
    return total


def diagnose_response(
    prefix: dict[str, object], receipt: dict[str, object] | None = None
) -> ResponseDiagnosis:
    """Compare immutable execution records with the optional provider projection."""
    try:
        data = _Prefix.model_validate(prefix)
        proof = None if receipt is None else _Responses.model_validate(receipt)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        if any(e["type"] == "extra_forbidden" for e in errors):
            raise InputError("unexpected field in response evidence") from None
        missing = all(e["type"] == "missing" for e in errors)
        return ResponseDiagnosis(
            status="incomplete" if missing else "conflict",
            reason="invalid_input",
            field="prefix/receipt",
            owner=None,
            call=None,
            missing=("fields",) if missing else (),
            requests=0,
            attempts=0,
            responses=0,
            transport_ids=0,
            confirmed_tokens=None,
            tools=0,
            started_tools=0,
            failed_tools=0,
            rejected_tools=0,
            sessions=0,
        )
    absent = []
    if not data.attempts:
        absent.append("attempts")
    if not data.checkpoint:
        absent.append("checkpoint")
    if not proof or not proof.replies:
        absent.append("provider")
    total = None
    status: State = "matched"
    reason, field = "response_reconciled", "attempts/meter/replies/events/audit/checkpoint"
    owner = None
    call = None
    try:
        total = _reconcile(data, proof)
    except _Issue as issue:
        status = "incomplete" if issue.missing else "conflict"
        reason, field, owner, call = issue.reason, issue.field, issue.owner, issue.call
        if issue.missing:
            label = "provider" if field == "replies" else field
            if label not in absent:
                absent.append(label)
    finished = [e for e in data.events if e.kind == "finish_tool"]
    starts = {(e.owner, e.turn, e.tool_sha) for e in data.events if e.kind == "start_tool"}
    return ResponseDiagnosis(
        status=status,
        reason=reason,
        field=field,
        owner=owner,
        call=call,
        missing=tuple(absent),
        requests=sum(e.kind == "request" for e in data.events),
        attempts=len(data.attempts or []),
        responses=len(proof.replies) if proof else 0,
        confirmed_tokens=total,
        transport_ids=sum(r.transport_sha is not None for r in proof.replies) if proof else 0,
        tools=len(finished),
        started_tools=len(starts),
        failed_tools=sum(e.ok is False for e in finished),
        rejected_tools=sum((e.owner, e.turn, e.tool_sha) not in starts for e in finished),
        sessions=len(data.database),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline response-level Fin reconciliation")
    parser.add_argument("prefix", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        result = diagnose_response(
            _read(args.prefix), None if args.receipt is None else _read(args.receipt)
        )
    except (ValueError, OSError, RecursionError):
        parser.error("unreadable, malformed or non-redacted input")
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
