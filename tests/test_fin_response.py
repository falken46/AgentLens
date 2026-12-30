"""Only synthetic evidence, including an on-disk family and service projection."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from agentlens.diagnosis.fin_recovery import InputError
from agentlens.diagnosis.fin_response import diagnose_response, main
from agentlens.diagnosis.fin_response_io import ResponseInput, load_position

Row = dict[str, Any]


def _tiny_run(folder: Path) -> Path:
    """Produce a tiny archive from a local fixture with one read-only tool."""
    task = folder / "task"
    for d in ("traces", "provider", "attempts"):
        (task / d).mkdir(parents=True)
    raw_id = "internal.synthetic"
    tool = "unredacted.synthetic"
    clock = "2026-01-01T00:00:00+00:00"
    millis = 1767225600000
    events = []
    for seq, (kind, payload) in enumerate(
        [
            ("session_start", {"question": "unredacted.synthetic"}),
            ("model_request", {"messages": ["unredacted.synthetic"]}),
            (
                "model_response",
                dict(
                    model="local",
                    transport_retries=0,
                    usage=dict(prompt_tokens=12, completion_tokens=7, cache_hit_tokens=3),
                ),
            ),
            ("tool_call_proposed", dict(tool_call_id=tool, tool="query_financials")),
            ("tool_started", dict(tool_call_id=tool, tool="query_financials")),
            ("tool_finished", dict(tool_call_id=tool, tool="query_financials", ok=True)),
            ("session_end", {}),
            ("resume_decision", {}),
            ("resume_result", {}),
        ],
        1,
    ):
        events.append(
            dict(
                session_id=raw_id,
                parent_session_id=None,
                turn=int(seq != 1),
                seq=seq,
                ts=clock,
                type=kind,
                payload=payload,
            )
        )
    trace = task / "traces/synthetic.jsonl"
    trace.write_text("\n".join(json.dumps(e) for e in events), encoding="utf8")
    content = json.dumps(
        dict(
            budget=dict(used_tokens=19, used_tool_calls=1),
            execution=dict(phase="stopped"),
            event_seq=7,
        )
    )
    header = (raw_id, None, "p", "a", "b", "[]", "[]", 1, "{}", "done", "budget")
    digest = hashlib.sha256(
        json.dumps([2, header, [], [], content], separators=(",", ":")).encode()
    ).hexdigest()
    with closing(sqlite3.connect(task / "sessions.db")) as db, db:
        db.executescript("""
            CREATE TABLE sessions(id,parent_id,profile,snapshot_sha,prompt_version,plan,enabled_tools,turn,usage,status,stop_reason);
            CREATE TABLE messages(session_id,seq,message);
            CREATE TABLE approvals(session_id,tool_call_id,tool,approved,approver,note,reason);
            CREATE TABLE session_checkpoints(session_id,version,payload,checksum);
            CREATE TABLE audit_log(session_id,seq,tool_call_id,tool,decision,event);
        """)
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?)", header)
        db.execute("INSERT INTO session_checkpoints VALUES (?,2,?,?)", (raw_id, content, digest))
        db.execute(
            "INSERT INTO audit_log VALUES (?,6,?,'query_financials','ok','tool_finished')",
            (raw_id, tool),
        )
    with closing(sqlite3.connect(folder / "campaign.sqlite")) as db, db:
        db.execute(
            "CREATE TABLE calls(id,request_sha,provider_id,started,ended,state,prompt,completion,cached,task)"
        )
        db.execute(
            "INSERT INTO calls VALUES (3,?,?,?,?,'settled',12,7,3,'task')",
            ("a" * 64, raw_id, clock, clock),
        )
    head = dict(
        trace_count=9,
        trace_sha=hashlib.sha256(trace.read_bytes()).hexdigest(),
        cutoff_ms=millis,
        max_call=3,
        sessions=[
            dict(
                session_id=raw_id,
                parent_session_id=None,
                phase="stopped",
                tokens=19,
                tool_count=1,
                turn=1,
                event_seq=7,
                version=2,
                checksum=digest,
            )
        ],
    )
    link = dict(
        call=3,
        session_id=raw_id,
        turn=1,
        seq=2,
        logical_id=raw_id + ":1:2",
        attempt_id="3",
        attempt=1,
        request_sha="a" * 64,
        started_ms=millis,
    )
    service = dict(
        **link,
        status="received",
        id=raw_id,
        received_ms=millis,
        model="local",
        usage=dict(
            prompt_tokens=12,
            completion_tokens=7,
            prompt_cache_hit_tokens=3,
            prompt_cache_miss_tokens=9,
            total_tokens=19,
        ),
    )
    for name, value in (
        ("checkpoint.json", head),
        ("attempts/3.json", {**link, "status": "sent"}),
        ("provider/3.json", service),
    ):
        (task / name).write_text(json.dumps(value), encoding="utf8")
    return task


def test_project_without_disclosure_or_writes(tmp_path: Path) -> None:
    task = _tiny_run(tmp_path)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    local = load_position(task, include_provider=False)
    evidence = load_position(task)
    assert "internal.synthetic" not in json.dumps(evidence)
    assert "unredacted.synthetic" not in json.dumps(evidence)
    assert local.prefix == evidence.prefix and local.receipt is None
    absent = diagnose_response(local.prefix)
    assert (absent.status, absent.missing) == ("incomplete", ("provider",))
    result = diagnose_response(evidence.prefix, evidence.receipt)
    assert result.status == "matched" and result.confirmed_tokens == 19
    assert result.tools == result.started_tools == 1 and result.transport_ids == 0
    assert result.decision == "review" and result.billing == "unknown" and not result.can_resume
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name", ["attempts/3.json", "provider/3.json", "checkpoint.json"])
def test_missing_file_is_not_inferred(tmp_path: Path, name: str) -> None:
    task = _tiny_run(tmp_path)
    (task / name).unlink()
    data = load_position(task)
    result = diagnose_response(data.prefix, data.receipt)
    assert result.status == "incomplete" and result.confirmed_tokens is None


def test_checksum_and_unexpected_fields(tmp_path: Path) -> None:
    task = _tiny_run(tmp_path)
    data = load_position(task)
    extra = deepcopy(data.prefix)
    extra["injection"] = "SECRET"
    with pytest.raises(InputError) as exc:
        diagnose_response(extra)
    assert "SECRET" not in str(exc.value)
    with closing(sqlite3.connect(task / "sessions.db")) as db, db:
        db.execute("UPDATE sessions SET turn=2")
    with pytest.raises(InputError):
        load_position(task)


@pytest.mark.parametrize(
    ("where", "key", "value", "reason"),
    [
        ("attempts", "turn", 2, "request_position"),
        ("attempts", "attempt", 2, "invalid_attempt"),
        ("attempts", "attempt_id", "4", "invalid_attempt"),
        ("attempts", "request_sha", "d" * 64, "meter_mismatch"),
        ("attempts", "started_ms", 2, "attempt_time"),
        ("meter", "state", "pending", "unconfirmed_meter"),
        ("audit", "ok", False, "tool_audit_mismatch"),
        ("events", "seq", 8, "sequence_gap"),
        ("database", "event_seq", 6, "checkpoint_mismatch"),
        ("replies", "total_tokens", 18, "response_usage"),
        ("replies", "received_ms", 1, "response_time"),
        ("replies", "response_sha", "b" * 64, "response_identity"),
        ("replies", "cache_miss", 10, "response_usage"),
        ("replies", "model_sha", "b" * 64, "response_identity"),
    ],
)
def test_row_conflicts(
    template: ResponseInput, where: str, key: str, value: object, reason: str
) -> None:
    data = deepcopy(template)
    assert data.receipt
    source: Row = data.receipt if where == "replies" else data.prefix
    source[where][0][key] = value
    out = diagnose_response(data.prefix, data.receipt)
    assert out.reason == reason and out.status != "matched" and not out.can_resume


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> ResponseInput:
    return load_position(_tiny_run(tmp_path_factory.mktemp("base")))


@pytest.fixture()
def family(template: ResponseInput) -> tuple[Row, Row]:
    data = deepcopy(template)
    assert data.receipt
    prefix: Row = data.prefix
    receipt: Row = data.receipt
    events = prefix["events"]
    child = [dict(e, owner="c1", parent="p") for e in events[:7]]
    child[1]["logical_sha"] = "4" * 64
    for e in events[3:6]:
        e.update(tool="spawn", tool_sha="b" * 64, name_sha="c" * 64)
    events[5:5] = [
        dict(owner="p", parent=None, turn=1, child="c1", at_ms=events[4]["at_ms"], kind=k)
        for k in ("start_child", "finish_child")
    ]
    for i, e in enumerate(events, 1):
        e.update(seq=i)
    events.extend(child)
    prefix["audit"].append(dict(prefix["audit"][0], owner="c1"))
    prefix["audit"][0].update(tool_sha="b" * 64, name_sha="c" * 64, seq=8)
    prefix["database"].append(
        dict(prefix["database"][0], owner="c1", parent="p", checksum="5" * 64)
    )
    prefix["database"][0].update(tool_count=2, tokens=38, event_seq=9)
    prefix["checkpoint"].update(
        sessions=deepcopy(prefix["database"]), trace_count=len(events), max_call=4
    )
    link = dict(
        prefix["attempts"][0],
        owner="c1",
        attempt_id="4",
        call=4,
        logical_sha="4" * 64,
        request_sha="6" * 64,
    )
    prefix["attempts"].append(link)
    prefix["meter"].append(
        dict(prefix["meter"][0], call=4, response_sha="7" * 64, request_sha="6" * 64)
    )
    receipt["replies"].append(
        dict(receipt["replies"][0], link=deepcopy(link), response_sha="7" * 64)
    )
    return prefix, receipt


def test_parent_includes_children_once(family: tuple[Row, Row]) -> None:
    prefix, receipt = family
    result = diagnose_response(prefix, receipt)
    assert result.status == "matched" and result.confirmed_tokens == 38 and result.tools == 2
    before = deepcopy(family)
    receipt["replies"].reverse()
    assert diagnose_response(prefix, receipt) == result
    receipt["replies"].reverse()
    assert family == before


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("tokens", 57, "token_count_mismatch"),
        ("tool_count", 3, "tool_count_mismatch"),
        ("version", 1, "session_header"),
        ("event_seq", 11, "terminal_boundary"),
    ],
)
def test_independent_checks_reject_shared_bad_counts(
    family: tuple[Row, Row], key: str, value: int, reason: str
) -> None:
    prefix, receipt = family
    for session in (prefix["database"][0], prefix["checkpoint"]["sessions"][0]):
        session[key] = value
    assert diagnose_response(prefix, receipt).reason == reason


def test_preserve_failed_and_rejected_observations(family: tuple[Row, Row]) -> None:
    prefix, receipt = family
    for event in prefix["events"]:
        if event["kind"] == "finish_tool":
            event.update(ok=False, result_sha="d" * 64)
        if event["kind"] == "start_tool" and event["owner"] == "c1":
            event.update(kind="other")
    for audit in prefix["audit"]:
        audit.update(ok=False, result_sha="d" * 64)
    result = diagnose_response(prefix, receipt)
    assert result.status == "matched"
    assert (result.tools, result.started_tools, result.failed_tools, result.rejected_tools) == (
        2,
        1,
        2,
        1,
    )
    assert not result.can_resume


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("cutoff_ms", 1, "event_after_cutoff"),
        ("trace_count", 1, "checkpoint_watermark"),
        ("max_call", 1, "checkpoint_watermark"),
        ("trace_sha", "e" * 64, "checkpoint_watermark"),
    ],
)
def test_watermark(family: tuple[Row, Row], field: str, value: object, reason: str) -> None:
    prefix, receipt = family
    prefix["checkpoint"][field] = value
    assert diagnose_response(prefix, receipt).reason == reason


def test_children_transport_and_provider_collisions(family: tuple[Row, Row]) -> None:
    prefix, receipt = family
    for reply in receipt["replies"]:
        reply["transport_sha"] = "f" * 64
    assert diagnose_response(prefix, receipt).reason == "duplicate_transport_id"
    receipt["replies"][1]["transport_sha"] = None
    prefix["meter"][1]["response_sha"] = prefix["meter"][0]["response_sha"]
    assert diagnose_response(prefix, receipt).reason == "duplicate_response_id"


def test_usage_cancel_out_but_observations_conflict(family: tuple[Row, Row]) -> None:
    prefix, receipt = family
    for idx, delta in enumerate((-1, 1)):
        row = receipt["replies"][idx]
        row["usage"] = dict(row["usage"], completion=row["usage"]["completion"] + delta)
        row["total_tokens"] += delta
    assert sum(r["total_tokens"] for r in receipt["replies"]) == 38
    assert diagnose_response(prefix, receipt).reason == "response_usage"


def test_lost_audit_is_not_a_success(family: tuple[Row, Row]) -> None:
    prefix, receipt = family
    prefix["audit"].pop()
    out = diagnose_response(prefix, receipt)
    assert out.status == "incomplete" and out.reason == "missing_tool_audit"


def test_command_line_and_duplicate_key(
    tmp_path: Path,
    template: ResponseInput,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix_file, receipt_file = tmp_path / "p.json", tmp_path / "r.json"
    prefix_file.write_text(json.dumps(template.prefix), encoding="utf8")
    receipt_file.write_text(json.dumps(template.receipt), encoding="utf8")
    monkeypatch.setattr(
        sys, "argv", ["fin_response", str(prefix_file), "--receipt", str(receipt_file)]
    )
    main()
    assert json.loads(capsys.readouterr().out)["status"] == "matched"
    receipt_file.write_text('{"x":1,"x":"NO_ECHO"}', encoding="utf8")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2 and "NO_ECHO" not in capsys.readouterr().err
