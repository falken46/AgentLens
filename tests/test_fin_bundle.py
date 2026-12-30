"""Offline fin-bundle-v1 ingestion, including independent semantic corruption tests."""

import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from agentlens.adapters.fin_bundle import load_fin_bundle


def write(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf8", newline="\n")


def obj(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def fixture(root: Path) -> None:
    def evt(
        i: int, seq: int, kind: str, s: str = "s1", p: str | None = None, **data: object
    ) -> dict[str, object]:
        return dict(index=i, seq=seq, type=kind, turn=1, session_id=s, parent_session_id=p, **data)

    trace = [
        evt(1, 1, "session_start"),
        evt(2, 2, "budget_forecast"),
        evt(3, 3, "budget_actual"),
        evt(4, 4, "subagent_started", child_id="s2"),
        evt(5, 1, "session_start", "s2", "s1"),
        evt(6, 2, "tool_finished", "s2", "s1", tool="query_financials", ok=True),
        evt(7, 3, "hook_result", "s2", "s1", stage="before_output"),
        evt(8, 5, "resume_decision"),
        evt(9, 6, "resume_result"),
    ]
    budget = [
        dict(
            request_id="q1",
            forecast=2,
            actual=3,
            prompt=100,
            estimate=120,
            remaining_tokens=800,
            actual_prompt=105,
            output=15,
        )
    ]
    checks = [
        dict(
            index=i,
            phase="tool_pending",
            action="check_receipt",
            reason="receipt_pending",
            remaining_tokens=680,
            remaining_tools=2,
            result=res,
        )
        for i, res in [(8, None), (9, "needs_review")]
    ]
    evidence = dict(
        financials=[
            dict(
                index=6,
                rows=[
                    dict(
                        entity="e1",
                        report_date="2022-12-31",
                        revenue="123456789012.67891",
                        roe_weighted="22.1",
                    ),
                    dict(entity="e1", report_date="2023-12-31", revenue="100", roe_weighted=None),
                ],
            )
        ],
        number_checks=[dict(index=7, checked=2, traced=["123 元"], untraced=["2.00%"])],
    )
    count = dict(events=9, sessions=2, budget_pairs=1, queries=1, rows=2, checks=1, checkpoints=2)
    files = {
        "trace.jsonl": "".join(obj(e) + "\n" for e in trace),
        "task.json": obj(dict(question=None)),
        "answer.md": "",
        "evidence.json": obj(evidence),
        "budget.json": obj(budget),
        "checkpoints.jsonl": "".join(obj(e) + "\n" for e in checks),
    }
    for name, text in files.items():
        write(root / name, text)
    m: dict[str, object] = dict(
        version="fin-bundle-v1",
        run_id="a" * 32,
        snapshot="d" * 64,
        counts=count,
        missing=["answer", "question"],
        sha256={},
    )
    seal(root, m)


def seal(root: Path, m: dict[str, object] | None = None) -> None:
    path = root / "manifest.json"
    if m is None:
        m = json.loads(path.read_text("utf8"))
    m["sha256"] = {f.name: sha256(f.read_bytes()).hexdigest() for f in root.iterdir() if f != path}
    write(path, obj(m))


def test_evidence_and_cross_session_refs(tmp_path: Path) -> None:
    fixture(tmp_path)
    before = {x: x.read_bytes() for x in tmp_path.iterdir()}
    data = load_fin_bundle(tmp_path)
    assert all(x.read_bytes() == b for x, b in before.items())
    assert len(data.trace.steps) == len(data.trace.evidence) == 9
    assert len({e.evidence_id for e in data.trace.evidence}) == 9
    row = data.events[5]
    assert row.session_id == "s2" and row.parent_session_id == "s1"
    assert data.position("s2", 2) == 6
    assert data.trace.steps[5].source_ids == (data.locator(6),)
    assert data.trace.evidence[5].locator == data.locator(6)
    assert data.budget[0].actual_prompt == 105
    assert data.checkpoints[1].result == "needs_review"
    assert data.evidence.number_checks[0].untraced == ("2.00%",)
    snapshot = data.snapshot("e1", "2022-12-31", "2023-12-31")
    assert snapshot.revenue == (Decimal("123456789012.67891"), Decimal("100"))
    assert snapshot.roe == (Decimal("22.1"), None)
    assert data.snapshot("e2", "2022-12-31", "2023-12-31").revenue is None
    assert set(data.manifest.missing) == {"question", "answer"}


@pytest.mark.parametrize(
    "fault",
    [
        "seq",
        "order",
        "parent",
        "reference",
        "count",
        "trace_digest",
        "label",
        "nan",
        "traversal",
        "missing",
        "budget_order",
        "dup_key",
        "sensitive",
        "check_count",
        "spare",
        "bad_stage",
        "lost_evidence",
        "cross_session",
        "missing_call",
        "tool_contradiction",
        "renamed_tool",
        "unsafe_number",
    ],
)
def test_corrupt_even_after_rehashing(tmp_path: Path, fault: str) -> None:
    fixture(tmp_path)
    root = tmp_path
    tp = root / "trace.jsonl"
    ev = [json.loads(x) for x in tp.read_text("utf8").splitlines()]
    manifest = json.loads((root / "manifest.json").read_text("utf8"))
    ep = root / "evidence.json"
    facts = json.loads(ep.read_text("utf8"))
    if fault == "seq":
        ev[5]["seq"] = 1
    if fault == "order":
        ev[2], ev[3] = ev[3], ev[2]
    if fault == "parent":
        ev[5]["parent_session_id"] = "s3"
    if fault == "reference":
        facts["financials"][0]["index"] = 7
    if fault == "count":
        manifest["counts"]["events"] = 8
    if fault == "trace_digest":
        ev[0]["turn"] = 3
    if fault == "label":
        ev[1]["root_cause"] = "hidden"
    if fault == "nan":
        facts["financials"][0]["rows"][0]["revenue"] = "NaN"
    if fault == "traversal":
        manifest["run_id"] = "../mapping"
    if fault == "missing":
        manifest["missing"] = []
    if fault == "budget_order":
        bp = root / "budget.json"
        b = json.loads(bp.read_text("utf8"))
        b[0]["actual"] = 2
        write(bp, obj(b))
    if fault == "sensitive":
        write(root / "answer.md", "api_key=not-a-real-credential")
    if fault == "check_count":
        facts["number_checks"][0]["checked"] = 0
    if fault == "bad_stage":
        ev[6]["stage"] = "spoof"
    if fault == "cross_session":
        ev[2].update(session_id="s2", parent_session_id="s1", seq=1)
        ev[3]["seq"] = 3
        for row in ev[4:7]:
            row["seq"] += 1
        for row in ev[7:]:
            row["seq"] -= 1
    if fault == "missing_call":
        ev[0].update(type="tool_reconciled", decision="rejected", tool="export_report")
    if fault == "tool_contradiction":
        ev[5]["error_code"] = "tool_error"
    if fault == "renamed_tool":
        ev[0].update(type="tool_started", call_id="c1", tool="export_report")
        ev[5].update(call_id="c1")
    if fault == "unsafe_number":
        facts["number_checks"][0]["traced"][0] = "secret 123 元"
    if fault == "lost_evidence":
        facts["financials"] = []
    write(tp, "".join(obj(x) + "\n" for x in ev))
    write(ep, obj(facts))
    if fault == "dup_key":
        write(root / "task.json", '{"question":null,"question":null}')
    if fault == "spare":
        write(root / "extra", "sensitive")
    if fault != "trace_digest":
        seal(root, manifest)
    with pytest.raises(ValueError):
        load_fin_bundle(root)


def test_conflicting_period_is_not_coalesced(tmp_path: Path) -> None:
    fixture(tmp_path)
    path = tmp_path / "evidence.json"
    facts = json.loads(path.read_text("utf8"))
    facts["financials"][0]["rows"][1]["report_date"] = "2022-12-31"
    write(path, obj(facts))
    seal(tmp_path)
    with pytest.raises(ValueError, match="conflicting evidence"):
        load_fin_bundle(tmp_path).snapshot("e1", "2022-12-31", "2023-12-31")
