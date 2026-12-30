"""Extract redacted observations from one closed, local Fin run.

No Fin imports, SDK, network, environment lookups or database writes. Only the
caller-selected task and its metering rows are projected. Adapt the producer
when using different tool names or a different checkpoint schema.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from agentlens.diagnosis.fin_recovery import InputError, _unique

Row = dict[str, Any]


class ResponseInput(NamedTuple):
    prefix: dict[str, object]
    receipt: dict[str, object] | None
    sources: dict[str, str]


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _identity(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise InputError("missing identifier")
    return _hash(raw.encode("utf8"))


def _json(raw: str | bytes) -> Row:
    obj = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise InputError("expected object")
    return obj


def _stamp(value: str) -> int:
    point = datetime.fromisoformat(value)
    if point.tzinfo is None:
        raise InputError("naive clock")
    return int(point.timestamp() * 1000)


def _connect(path: Path) -> sqlite3.Connection:
    for suffix in ("-wal", "-journal"):
        side = path.with_name(path.name + suffix)
        if side.exists() and side.stat().st_size:
            raise InputError("require a closed SQLite snapshot")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _usage(raw: Row, cache_key: str) -> Row:
    return dict(
        prompt=raw["prompt_tokens"], completion=raw["completion_tokens"], cached=raw[cache_key]
    )


def _meter(db: Path, task: str) -> list[Row]:
    # Other positions can still be appended to the shared campaign.
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        rows = con.execute(
            "SELECT id, request_sha, provider_id, started, ended, state, prompt, completion, cached "
            "FROM calls WHERE task=? ORDER BY id",
            (task,),
        ).fetchall()
    return [
        dict(
            call=k,
            request_sha=sig,
            response_sha=_identity(sid) if sid else None,
            started_ms=_stamp(start),
            ended_ms=_stamp(end) if end else None,
            state=state,
            usage=dict(prompt=p, completion=c, cached=hits) if p is not None else None,
        )
        for k, sig, sid, start, end, state, p, c, hits in rows
    ]


def _database(db: Path) -> tuple[dict[str, str], list[Row], list[Row]]:
    with closing(_connect(db)) as con:
        con.execute("BEGIN")
        headers = con.execute(
            "SELECT id,parent_id,profile,snapshot_sha,prompt_version,plan,enabled_tools,"
            "turn,usage,status,stop_reason FROM sessions ORDER BY id"
        ).fetchall()
        roots = [r[0] for r in headers if r[1] is None]
        if len(roots) != 1:
            raise InputError("expected one root session")
        children = [r[0] for r in headers if r[1] is not None]
        owners = {sid: f"c{i}" for i, sid in enumerate(children, 1)}
        owners[roots[0]] = "p"
        records = {
            r[0]: r[1:]
            for r in con.execute(
                "SELECT session_id,version,payload,checksum FROM session_checkpoints"
            )
        }
        if records.keys() != owners.keys():
            raise InputError("unpaired database session")
        sessions = []
        for header in headers:
            sid, parent = header[:2]
            version, raw, saved = records[sid]
            messages = con.execute(
                "SELECT session_id, seq, message FROM messages WHERE session_id=? ORDER BY seq",
                (sid,),
            ).fetchall()
            approvals = con.execute(
                "SELECT session_id,tool_call_id,tool,approved,approver,note,reason "
                "FROM approvals WHERE session_id=? ORDER BY rowid",
                (sid,),
            ).fetchall()
            content = json.dumps(
                [version, header, messages, approvals, raw],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if _hash(content.encode("utf8")) != saved:
                raise InputError("checkpoint checksum mismatch")
            payload = _json(raw)
            budget = payload["budget"]
            sessions.append(
                dict(
                    owner=owners[sid],
                    parent=None if parent is None else owners[parent],
                    phase=payload["execution"]["phase"],
                    tokens=budget["used_tokens"],
                    tool_count=budget["used_tool_calls"],
                    turn=header[7],
                    event_seq=payload["event_seq"],
                    version=version,
                    checksum=saved,
                )
            )
        audit = [
            dict(
                owner=owners[sid],
                seq=seq,
                tool_sha=_identity(key),
                name_sha=_identity(tool),
                result_sha=_identity(result),
                ok=result == "ok",
            )
            for sid, seq, key, tool, result in con.execute(
                "SELECT session_id,seq,tool_call_id,tool,decision FROM audit_log "
                "WHERE event='tool_finished' ORDER BY session_id,seq"
            )
        ]
    return owners, sessions, audit


_EVENT = {
    "session_start": "start",
    "session_end": "end",
    "resume_decision": "observe",
    "resume_result": "observe",
    "model_request": "request",
    "model_response": "response",
    "tool_call_proposed": "propose",
    "tool_started": "start_tool",
    "tool_finished": "finish_tool",
    "subagent_started": "start_child",
    "subagent_finished": "finish_child",
}


def _project(event: Row, owners: dict[str, str]) -> Row:
    sid, parent = event["session_id"], event["parent_session_id"]
    seq, turn = event["seq"], event["turn"]
    kind = _EVENT.get(event["type"], "other")
    out: Row = dict(
        owner=owners[sid],
        parent=None if parent is None else owners[parent],
        seq=seq,
        turn=turn,
        at_ms=_stamp(event["ts"]),
        kind=kind,
    )
    if kind == "request":
        out.update(logical_sha=_identity(f"{sid}:{turn}:{seq}"))
    elif kind == "response":
        reply = event["payload"]
        out.update(
            usage=_usage(reply["usage"], "cache_hit_tokens"),
            model_sha=_identity(reply["model"]),
            retries=reply["transport_retries"],
        )
    elif kind in {"propose", "start_tool", "finish_tool"}:
        p = event["payload"]
        name = p["tool"]
        out.update(
            tool_sha=_identity(p["tool_call_id"]),
            name_sha=_identity(name),
            tool={"spawn_subagent": "spawn", "query_financials": "read"}.get(name, "other"),
        )
        if kind == "finish_tool":
            if type(p["ok"]) is not bool or (p["ok"] and p.get("error_code")):
                raise InputError("invalid tool state")
            out.update(ok=p["ok"], result_sha=_identity("ok" if p["ok"] else p["error_code"]))
    elif kind in {"start_child", "finish_child"}:
        out.update(child=owners[event["payload"]["child_session_id"]])
    return out


def _link(path: Path, row: Row, owners: dict[str, str], status: str) -> Row:
    if row["status"] != status or path.stem != str(row["call"]):
        raise InputError("invalid delivery binding")
    return dict(
        call=row["call"],
        logical_sha=_identity(row["logical_id"]),
        attempt_id=row["attempt_id"],
        attempt=row["attempt"],
        owner=owners[row["session_id"]],
        turn=row["turn"],
        seq=row["seq"],
        started_ms=row["started_ms"],
        request_sha=row["request_sha"],
    )


def _reply(path: Path, row: Row, owners: dict[str, str]) -> Row:
    usage = row["usage"]
    transport = row.get("x_request_id")
    return dict(
        link=_link(path, row, owners, "received"),
        received_ms=row["received_ms"],
        response_sha=_identity(row["id"]),
        transport_sha=_identity(transport) if transport else None,
        model_sha=_identity(row["model"]),
        usage=_usage(usage, "prompt_cache_hit_tokens"),
        total_tokens=usage["total_tokens"],
        cache_miss=usage.get("prompt_cache_miss_tokens"),
    )


def _snapshot(row: Row, owners: dict[str, str]) -> Row:
    sessions = []
    for entry in row["sessions"]:
        parent = entry["parent_session_id"]
        sessions.append(
            dict(
                owner=owners[entry["session_id"]],
                parent=None if parent is None else owners[parent],
                **{
                    k: entry[k]
                    for k in (
                        "phase",
                        "tokens",
                        "tool_count",
                        "turn",
                        "event_seq",
                        "version",
                        "checksum",
                    )
                },
            )
        )
    return dict(
        sessions=sessions,
        **{k: row[k] for k in ("cutoff_ms", "max_call", "trace_count", "trace_sha")},
    )


def _collect(folder: Path, include_provider: bool) -> ResponseInput:
    sources = {}

    def take(path: Path) -> bytes:
        raw = path.read_bytes()
        sources[path.relative_to(folder).as_posix()] = _hash(raw)
        return raw

    db = folder / "sessions.db"
    db_hash = _hash(db.read_bytes())
    owners, sessions, audit = _database(db)
    if db_hash != _hash(db.read_bytes()):
        raise InputError("database changed during read")
    sources["sessions.db"] = db_hash
    traces = list((folder / "traces").glob("*.jsonl"))
    if len(traces) != 1:
        raise InputError("expected one family trace")
    raw_trace = take(traces[0])
    # Keep the trace identity without exposing a raw session ID in metadata.
    sources["trace"] = sources.pop(traces[0].relative_to(folder).as_posix())
    events = [_project(_json(line), owners) for line in raw_trace.splitlines()]
    meter = _meter(folder.parent / "campaign.sqlite", folder.name)
    sources["meter_projection"] = _hash(
        json.dumps(meter, sort_keys=True, separators=(",", ":")).encode()
    )
    attempts = sorted((folder / "attempts").glob("*.json"))
    head = folder / "checkpoint.json"
    prefix: dict[str, object] = dict(
        database=sessions,
        audit=audit,
        events=events,
        trace_sha=sources["trace"],
        meter=meter,
        attempts=[_link(p, _json(take(p)), owners, "sent") for p in attempts] if attempts else None,
        checkpoint=_snapshot(_json(take(head)), owners) if head.exists() else None,
    )
    files = sorted((folder / "provider").glob("*.json")) if include_provider else []
    receipt: dict[str, object] | None = (
        {"replies": [_reply(p, _json(take(p)), owners) for p in files]} if files else None
    )
    return ResponseInput(prefix, receipt, sources)


def load_position(folder: Path, *, include_provider: bool = True) -> ResponseInput:
    """Read one immutable task directory alongside its campaign.sqlite file.

    Missing optional sources stay absent. Unreadable or malformed raw material
    raises InputError and must be routed to review by a batch caller.
    """
    try:
        return _collect(folder.resolve(), include_provider)
    except (
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        ValueError,
        OverflowError,
        RecursionError,
        sqlite3.Error,
        OSError,
    ):
        raise InputError("invalid, incomplete or unstable Fin source") from None
