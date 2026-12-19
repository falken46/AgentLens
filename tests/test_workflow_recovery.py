"""Tests for M5 LangGraph bounded retry, SQLite idempotency, and T07 cross-process recovery."""

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from agentlens.contracts import Finding, Review, Sample
from agentlens.persistence import BusinessStore, compute_request_key
from agentlens.service import verify
from agentlens.workflow.graph import WorkflowDependencies, build_verification_graph


def test_business_store_idempotency_trial_rounds_and_append_only_reviews(tmp_path, samples):
    store = BusinessStore(tmp_path / "business.db")
    record = verify(samples["T05"])

    key_r1 = compute_request_key(
        sample_id=record.sample_id,
        input_hash=record.input_hash,
        snapshot_hash=record.snapshot_hash,
        config_hash="cfg-1",
        experiment_batch="exp-1",
        trial_round=1,
    )
    key_r2 = compute_request_key(
        sample_id=record.sample_id,
        input_hash=record.input_hash,
        snapshot_hash=record.snapshot_hash,
        config_hash="cfg-1",
        experiment_batch="exp-1",
        trial_round=2,
    )
    assert key_r1 != key_r2

    first = store.commit_run_idempotent(
        request_key=key_r1,
        sample_id=record.sample_id,
        mode="verify",
        state="COMPLETED",
        decision=record.verdict.decision,
        snapshot_hash=record.snapshot_hash,
        input_hash=record.input_hash,
        versions={"policy": "v1"},
        record=record,
    )
    dup = store.commit_run_idempotent(
        request_key=key_r1,
        sample_id=record.sample_id,
        mode="verify",
        state="COMPLETED",
        decision="PASS",  # Must NOT overwrite existing REVIEW row on retry!
        snapshot_hash=record.snapshot_hash,
        input_hash=record.input_hash,
        versions={"policy": "v1"},
        record=record,
    )
    assert first.inserted is True
    assert dup.inserted is False
    assert dup.run_id == first.run_id
    assert dup.decision == "REVIEW"
    assert store.count_runs() == 1

    # Different trial round executes and commits independently.
    round2 = store.commit_run_idempotent(
        request_key=key_r2,
        sample_id=record.sample_id,
        mode="verify",
        state="COMPLETED",
        decision=record.verdict.decision,
        snapshot_hash=record.snapshot_hash,
        input_hash=record.input_hash,
        versions={"policy": "v1"},
        record=record,
    )
    assert round2.inserted is True
    assert store.count_runs() == 2

    # Appending human reviews preserves original machine verdict untouched.
    review = Review(
        review_id="rev-1",
        run_id=first.run_id,
        reviewer="analyst_a",
        action="request_channel_data",
        rationale="Waiting for ad spend snapshot",
        created_at=datetime.now(UTC),
    )
    assert store.append_review(review) is True
    assert store.append_review(review) is False  # Idempotent review insert
    stored = store.get_run(first.run_id)
    assert stored is not None and stored.decision == "REVIEW"
    assert len(store.list_reviews(first.run_id)) == 1

    # FAILED runs may never carry a business decision.
    with pytest.raises(ValueError, match="FAILED"):
        store.commit_run_idempotent(
            request_key="bad-key",
            sample_id="X",
            mode="verify",
            state="FAILED",
            decision="BLOCK",
            snapshot_hash="h",
            input_hash="i",
            versions={},
        )


def test_langgraph_bounded_evidence_retry_resolves_once_and_never_loops(tmp_path, samples):
    t03 = samples["T03"]
    complete_snapshot = samples["T06"].snapshot

    # Case A: Evidence fetcher resolves missing prior on the single allowed retry -> PASS.
    fetch_calls_a = 0

    def fetch_succeeds(sample: Sample, _unknowns: tuple[Finding, ...]) -> Sample:
        nonlocal fetch_calls_a
        fetch_calls_a += 1
        return sample.model_copy(update={"snapshot": complete_snapshot})

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        saver = SqliteSaver(conn)
        saver.setup()
        app_a = build_verification_graph(
            WorkflowDependencies(
                business_db=tmp_path / "biz_a.db",
                evidence_fetcher=fetch_succeeds,
                max_evidence_retries=1,
                require_human_review=False,
            ),
            checkpointer=saver,
        )
        res_a = app_a.invoke(
            {"sample_json": t03.model_dump_json(), "thread_id": "retry-ok"},
            config={"configurable": {"thread_id": "retry-ok"}},
        )
        assert fetch_calls_a == 1
        assert res_a["retry_count"] == 1
        assert res_a["decision"] == "PASS"
        assert res_a["committed"] is True

        # Case B: Evidence fetcher still cannot find data -> strictly bounded to 1 retry -> REVIEW.
        fetch_calls_b = 0

        def fetch_still_missing(sample: Sample, _unknowns: tuple[Finding, ...]) -> Sample:
            nonlocal fetch_calls_b
            fetch_calls_b += 1
            return sample

        app_b = build_verification_graph(
            WorkflowDependencies(
                business_db=tmp_path / "biz_b.db",
                evidence_fetcher=fetch_still_missing,
                max_evidence_retries=1,
                require_human_review=False,
            ),
            checkpointer=saver,
        )
        res_b = app_b.invoke(
            {"sample_json": t03.model_dump_json(), "thread_id": "retry-bounded"},
            config={"configurable": {"thread_id": "retry-bounded"}},
        )
        assert fetch_calls_b == 1
        assert res_b["retry_count"] == 1
        assert res_b["decision"] == "REVIEW"
    finally:
        conn.close()


def test_t07_cross_process_interrupt_restart_resume_and_idempotency(tmp_path, samples):
    """T07: Pause in OS Process 1 -> process exits -> resume in Process 2 -> retry in Process 3."""
    checkpoint_db = tmp_path / "checkpoints.db"
    business_db = tmp_path / "business.db"
    sample_file = tmp_path / "t05.json"
    sample_file.write_text(samples["T05"].model_dump_json(), encoding="utf-8")

    def run_worker(*args: str) -> dict[str, object]:
        proc = subprocess.run(
            [sys.executable, "-m", "agentlens.workflow.runner", *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    # Process 1: Start workflow on T05 (REVIEW) -> hits human_review interrupt and exits process.
    p1 = run_worker(
        "start",
        "--checkpoint-db",
        str(checkpoint_db),
        "--business-db",
        str(business_db),
        "--thread-id",
        "t07-thread",
        "--sample-file",
        str(sample_file),
    )
    assert p1["interrupted"] is True
    assert p1["committed"] is False
    # Nothing committed to business DB before human review completes.
    assert not business_db.exists() or BusinessStore(business_db).count_runs() == 0

    # Process 2: Completely fresh OS process resumes exact thread_id from SqliteSaver.
    p2 = run_worker(
        "resume",
        "--checkpoint-db",
        str(checkpoint_db),
        "--business-db",
        str(business_db),
        "--thread-id",
        "t07-thread",
        "--reviewer",
        "analyst_01",
        "--review-action",
        "hold_until_ad_data",
        "--rationale",
        "Numbers verified; ad spend evidence pending.",
    )
    assert p2["interrupted"] is False
    assert p2["committed"] is True
    assert p2["inserted"] is True
    assert p2["decision"] == "REVIEW"
    run_id = str(p2["run_id"])

    store = BusinessStore(business_db)
    assert store.count_runs() == 1
    stored = store.get_run(run_id)
    assert stored is not None and stored.decision == "REVIEW"
    reviews = store.list_reviews(run_id)
    assert len(reviews) == 1
    assert reviews[0].reviewer == "analyst_01"

    # Process 3 & 4: Duplicate submission of identical request on a new thread -> 0 extra rows!
    p3 = run_worker(
        "start",
        "--checkpoint-db",
        str(checkpoint_db),
        "--business-db",
        str(business_db),
        "--thread-id",
        "t07-dup-thread",
        "--sample-file",
        str(sample_file),
    )
    assert p3["interrupted"] is True
    p4 = run_worker(
        "resume",
        "--checkpoint-db",
        str(checkpoint_db),
        "--business-db",
        str(business_db),
        "--thread-id",
        "t07-dup-thread",
        "--reviewer",
        "analyst_02",
        "--review-action",
        "confirm",
        "--rationale",
        "Duplicate submission check.",
    )
    assert p4["committed"] is True
    assert p4["inserted"] is False
    assert p4["run_id"] == run_id
    # Still strictly ONE run row in business DB, machine verdict untouched, both reviews logged.
    assert store.count_runs() == 1
    assert len(store.list_reviews(run_id)) == 2
