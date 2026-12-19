"""Tests for M1 Fin-Research-Agent JSONL adapter and end-to-end T04 derived verification."""

import json

import pytest

from agentlens.adapters.fin_adapter import (
    build_reconstructed_fin_t04_events,
    load_fin_jsonl,
    parse_fin_events,
)
from agentlens.contracts import Claim, Sample
from agentlens.service import verify


def test_fin_jsonl_preserves_raw_seq_and_verifies_t04(tmp_path):
    jsonl_path = tmp_path / "fin_t04.jsonl"
    events = build_reconstructed_fin_t04_events()
    jsonl_path.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )

    ingested = load_fin_jsonl(jsonl_path)
    assert ingested.session_id == "fin-public-t04"
    # Raw event seq=21 and seq=24 map to 1-based business steps 1 and 2 while keeping exact source_ids.
    assert [(s.index, s.source_ids, s.tool) for s in ingested.trace.steps] == [
        (1, ("fin-public-t04:seq-21",), "query_financials"),
        (2, ("fin-public-t04:seq-24",), None),
    ]
    assert ingested.direct_matched_numbers == 8
    assert ingested.unmatched_numbers == ("235.84", "15.66", "1.83")

    report = "营收增加 235.84 亿元，增长 15.66%，加权 ROE 提升 1.83 个百分点。"
    sample = Sample(
        sample_id="T04",
        report=report,
        claims=(
            Claim(
                claim_id="numbers",
                text=report,
                span=(0, len(report)),
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "235.84", "growth": "15.66", "roe_pp": "1.83"},
                method="derive_financial",
                evidence_ids=("fin-seq-21", "fin-seq-24"),
            ),
        ),
        snapshot=ingested.snapshot,
        trace=ingested.trace,
    )
    record = verify(sample)
    assert record.verdict.decision == "PASS"
    expected = {f.check_id: f.expected for f in record.findings}
    assert (expected["delta"], expected["growth"], expected["roe_pp"]) == (
        "235.84",
        "15.66",
        "1.83",
    )


def test_fin_adapter_rejects_empty_and_mixed_sessions():
    with pytest.raises(ValueError, match="empty"):
        parse_fin_events([])
    e1, e2 = build_reconstructed_fin_t04_events()
    e2_mixed = dict(e2, session_id="other-session")
    with pytest.raises(ValueError, match="Mixed session_id"):
        parse_fin_events([e1, e2_mixed])
