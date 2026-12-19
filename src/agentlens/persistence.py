"""SQLite business persistence: UNIQUE(request_key) idempotency + append-only reviews.

Deliberately separated from LangGraph checkpoint tables (D10): graph state recovery
must never be relied upon as business-level write idempotency.
"""

import json
import sqlite3
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4

from agentlens.contracts import Contract, Decision, Id, Record, Review, Text

RunState = Literal["RUNNING", "PAUSED", "COMPLETED", "FAILED"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    request_key TEXT UNIQUE NOT NULL,
    parent_id TEXT,
    thread_id TEXT,
    sample_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    state TEXT NOT NULL,
    decision TEXT,
    snapshot_hash TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    versions_json TEXT NOT NULL,
    record_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    reviewer TEXT NOT NULL,
    action TEXT NOT NULL,
    rationale TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class CommitResult(Contract):
    run_id: Id
    request_key: Text
    inserted: bool
    state: RunState
    decision: Decision | None


class StoredRun(Contract):
    run_id: Id
    request_key: Text
    parent_id: Id | None
    thread_id: str | None
    sample_id: Id
    mode: Text
    state: RunState
    decision: Decision | None
    snapshot_hash: Text
    input_hash: Text
    versions: dict[str, str]
    record: Record | None
    error: str | None
    created_at: datetime


def compute_request_key(
    *,
    sample_id: str,
    input_hash: str,
    snapshot_hash: str,
    config_hash: str,
    experiment_batch: str = "default",
    trial_round: int = 1,
) -> str:
    """Canonical idempotency key binding input, snapshot, config, batch, and trial round."""
    if trial_round < 1:
        raise ValueError("trial_round must be >= 1")
    payload = {
        "sample_id": sample_id,
        "input_hash": input_hash,
        "snapshot_hash": snapshot_hash,
        "config_hash": config_hash,
        "experiment_batch": experiment_batch,
        "trial_round": trial_round,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


class BusinessStore:
    """Transactional SQLite store enforcing single-write idempotency and append-only reviews."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def commit_run_idempotent(
        self,
        *,
        request_key: str,
        sample_id: str,
        mode: str,
        state: RunState,
        decision: Decision | None,
        snapshot_hash: str,
        input_hash: str,
        versions: dict[str, str],
        record: Record | None = None,
        parent_id: str | None = None,
        thread_id: str | None = None,
        error: str | None = None,
        run_id: str | None = None,
    ) -> CommitResult:
        """Atomically persist a run exactly once per request_key."""
        if state == "FAILED" and decision is not None:
            raise ValueError("FAILED runs must leave business decision as None")

        candidate_id = run_id or uuid4().hex
        now = datetime.now(UTC).isoformat()
        versions_json = json.dumps(versions, ensure_ascii=False, sort_keys=True)
        record_json = record.model_dump_json() if record is not None else None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO runs (
                    run_id, request_key, parent_id, thread_id, sample_id, mode, state,
                    decision, snapshot_hash, input_hash, versions_json, record_json,
                    error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    request_key,
                    parent_id,
                    thread_id,
                    sample_id,
                    mode,
                    state,
                    decision,
                    snapshot_hash,
                    input_hash,
                    versions_json,
                    record_json,
                    error,
                    now,
                ),
            )
            inserted = cur.rowcount == 1
            row = conn.execute(
                "SELECT run_id, state, decision FROM runs WHERE request_key = ?",
                (request_key,),
            ).fetchone()
            conn.execute("COMMIT")
            assert row is not None
            return CommitResult(
                run_id=str(row[0]),
                request_key=request_key,
                inserted=inserted,
                state=row[1],
                decision=row[2],
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def append_review(self, review: Review) -> bool:
        """Append a human review without ever overwriting the original machine decision."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO reviews (
                    review_id, run_id, reviewer, action, rationale, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    review.review_id,
                    review.run_id,
                    review.reviewer,
                    review.action,
                    review.rationale,
                    review.created_at.isoformat(),
                ),
            )
            conn.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def count_runs(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM runs").fetchone()
            return int(row[0]) if row else 0

    def get_run(self, run_id: str) -> StoredRun | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT run_id, request_key, parent_id, thread_id, sample_id, mode, state,
                       decision, snapshot_hash, input_hash, versions_json, record_json,
                       error, created_at
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return StoredRun(
            run_id=row[0],
            request_key=row[1],
            parent_id=row[2],
            thread_id=row[3],
            sample_id=row[4],
            mode=row[5],
            state=row[6],
            decision=row[7],
            snapshot_hash=row[8],
            input_hash=row[9],
            versions=json.loads(row[10]),
            record=Record.model_validate_json(row[11]) if row[11] is not None else None,
            error=row[12],
            created_at=datetime.fromisoformat(row[13]),
        )

    def list_reviews(self, run_id: str) -> tuple[Review, ...]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT review_id, run_id, reviewer, action, rationale, created_at
                FROM reviews WHERE run_id = ? ORDER BY created_at, review_id
                """,
                (run_id,),
            ).fetchall()
        return tuple(
            Review(
                review_id=r[0],
                run_id=r[1],
                reviewer=r[2],
                action=r[3],
                rationale=r[4],
                created_at=datetime.fromisoformat(r[5]),
            )
            for r in rows
        )
