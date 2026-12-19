"""M5: 5-node LangGraph verification workflow with bounded retry, interrupt, and SqliteSaver."""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import TypeAdapter

from agentlens.checks.inspector import Registry, inspect, plan_checks
from agentlens.claims.coverage import coverage_for
from agentlens.claims.extractor import StructuredInvoker, extract_claims
from agentlens.contracts import CheckManifest, Coverage, Finding, Record, Review, Sample, Snapshot
from agentlens.metrics.registry import METRICS
from agentlens.persistence import BusinessStore, compute_request_key
from agentlens.policy import POLICY_VERSION, evaluate
from agentlens.service import fingerprint

_RESOLVABLE_REASONS = frozenset({"missing_or_undefined_value", "missing_advice_evidence"})
_FINDINGS_ADAPTER = TypeAdapter(tuple[Finding, ...])

EvidenceFetcher = Callable[[Sample, tuple[Finding, ...]], Sample]


class WorkflowState(TypedDict, total=False):
    # All fields are plain JSON primitives so SqliteSaver serializes cleanly across OS processes.
    sample_id: str
    question: str
    report: str
    snapshot_json: str
    sample_json: str
    thread_id: str
    experiment_batch: str
    trial_round: int
    retry_count: int
    input_hash: str
    snapshot_hash: str
    request_key: str
    check_manifest_json: str
    coverage_json: str
    findings_json: str
    record_json: str
    decision: str
    claim_decisions: dict[str, str]
    human_review: dict[str, str] | None
    run_id: str
    inserted: bool
    committed: bool


def _default_registry() -> Registry:
    return METRICS


@dataclass(frozen=True)
class WorkflowDependencies:
    business_db: Path
    registry: Registry = field(default_factory=_default_registry)
    invoker: StructuredInvoker | None = None
    sql_conn: sqlite3.Connection | None = None
    target_week: int | None = None
    evidence_fetcher: EvidenceFetcher | None = None
    max_evidence_retries: int = 1
    require_human_review: bool = True
    available_columns: tuple[str, ...] = ()


def build_verification_graph(
    deps: WorkflowDependencies,
    *,
    checkpointer: BaseCheckpointSaver[Any],
) -> Any:
    """Compile the coarse-grained M5 StateGraph with persistent checkpointing."""
    use_sql = deps.sql_conn is not None and deps.target_week is not None

    def ingest_and_extract(state: WorkflowState) -> WorkflowState:
        if state.get("sample_json"):
            sample = Sample.model_validate_json(state["sample_json"])
        else:
            if deps.invoker is None:
                raise ValueError("Raw report ingestion requires an invoker in WorkflowDependencies")
            snapshot = Snapshot.model_validate_json(state["snapshot_json"])
            outcome = extract_claims(
                sample_id=state["sample_id"],
                question=state.get("question", ""),
                report=state["report"],
                snapshot=snapshot,
                registry=deps.registry,
                invoker=deps.invoker,
                available_columns=deps.available_columns,
            )
            sample = outcome.sample
        return {
            "sample_id": sample.sample_id,
            "sample_json": sample.model_dump_json(),
            "retry_count": state.get("retry_count", 0),
        }

    def verify_claims(state: WorkflowState) -> WorkflowState:
        sample = Sample.model_validate_json(state["sample_json"])
        coverage = coverage_for(sample)
        manifest = plan_checks(sample, deps.registry, enable_sql_mutations=use_sql)
        raw = tuple(
            f
            for claim in sample.claims
            for f in inspect(
                sample,
                claim,
                deps.registry,
                sql_conn=deps.sql_conn,
                target_week=deps.target_week,
            )
        )
        inputs = sample.model_dump(mode="json", exclude={"snapshot"})
        inputs["claims"].sort(key=lambda claim: (claim["span"], claim["claim_id"]))
        input_hash = fingerprint(inputs)
        snapshot_hash = fingerprint(sample.snapshot.model_dump(mode="json"))
        config_hash = fingerprint(
            {
                "policy_version": POLICY_VERSION,
                "rule_versions": manifest.rule_versions,
                "use_sql": use_sql,
            }
        )
        request_key = compute_request_key(
            sample_id=sample.sample_id,
            input_hash=input_hash,
            snapshot_hash=snapshot_hash,
            config_hash=config_hash,
            experiment_batch=state.get("experiment_batch", "default"),
            trial_round=state.get("trial_round", 1),
        )
        return {
            "input_hash": input_hash,
            "snapshot_hash": snapshot_hash,
            "request_key": request_key,
            "check_manifest_json": manifest.model_dump_json(),
            "coverage_json": coverage.model_dump_json(),
            "findings_json": json.dumps(
                [f.model_dump(mode="json") for f in raw], ensure_ascii=False
            ),
        }

    def route_after_verify(state: WorkflowState) -> str:
        if deps.evidence_fetcher is None:
            return "policy_decide"
        if state.get("retry_count", 0) >= deps.max_evidence_retries:
            return "policy_decide"
        raw_findings = _FINDINGS_ADAPTER.validate_json(state["findings_json"])
        needs_retry = any(
            f.lifecycle == "active"
            and f.status == "UNKNOWN"
            and (f.reason or "") in _RESOLVABLE_REASONS
            for f in raw_findings
        )
        return "fetch_evidence" if needs_retry else "policy_decide"

    def fetch_evidence(state: WorkflowState) -> WorkflowState:
        assert deps.evidence_fetcher is not None
        sample = Sample.model_validate_json(state["sample_json"])
        raw_findings = _FINDINGS_ADAPTER.validate_json(state["findings_json"])
        unknowns = tuple(
            f for f in raw_findings if f.lifecycle == "active" and f.status == "UNKNOWN"
        )
        updated = deps.evidence_fetcher(sample, unknowns)
        return {
            "sample_json": updated.model_dump_json(),
            "retry_count": state.get("retry_count", 0) + 1,
        }

    def policy_decide(state: WorkflowState) -> WorkflowState:
        manifest = CheckManifest.model_validate_json(state["check_manifest_json"])
        coverage = Coverage.model_validate_json(state["coverage_json"])
        raw_findings = _FINDINGS_ADAPTER.validate_json(state["findings_json"])
        findings, verdict = evaluate(raw_findings, manifest, coverage)
        record = Record(
            sample_id=state["sample_id"],
            input_hash=state["input_hash"],
            snapshot_hash=state["snapshot_hash"],
            check_manifest=manifest,
            coverage=coverage,
            findings=findings,
            verdict=verdict,
        )
        return {
            "record_json": record.model_dump_json(),
            "decision": verdict.decision,
            "claim_decisions": dict(verdict.claims),
        }

    def route_after_policy(state: WorkflowState) -> str:
        if deps.require_human_review and state["decision"] in {"REVIEW", "BLOCK"}:
            return "human_review"
        return "commit_result"

    def human_review(state: WorkflowState) -> WorkflowState:
        record = Record.model_validate_json(state["record_json"])
        active_issues = [
            {
                "claim_id": f.claim_id,
                "check_id": f.check_id,
                "status": f.status,
                "observed": f.observed,
                "expected": f.expected,
                "reason": f.reason,
            }
            for f in record.findings
            if f.lifecycle == "active" and f.status in {"VIOL", "UNKNOWN"}
        ]
        payload = interrupt(
            {
                "sample_id": record.sample_id,
                "decision": record.verdict.decision,
                "claims": dict(record.verdict.claims),
                "issues": active_issues,
                "request_key": state["request_key"],
            }
        )
        if not isinstance(payload, dict):
            raise ValueError("Resume payload for human_review must be a dict")
        reviewer = str(payload.get("reviewer") or "").strip()
        action = str(payload.get("action") or "").strip()
        rationale = str(payload.get("rationale") or "").strip()
        if not (reviewer and action and rationale):
            raise ValueError("human_review resume payload requires reviewer, action, and rationale")
        return {
            "human_review": {
                "reviewer": reviewer,
                "action": action,
                "rationale": rationale,
            }
        }

    def commit_result(state: WorkflowState) -> WorkflowState:
        record = Record.model_validate_json(state["record_json"])
        store = BusinessStore(deps.business_db)
        versions = {
            "policy_version": POLICY_VERSION,
            **record.check_manifest.rule_versions,
        }
        commit = store.commit_run_idempotent(
            request_key=state["request_key"],
            sample_id=record.sample_id,
            mode="workflow_verify",
            state="COMPLETED",
            decision=record.verdict.decision,
            snapshot_hash=record.snapshot_hash,
            input_hash=record.input_hash,
            versions=versions,
            record=record,
            thread_id=state.get("thread_id"),
        )
        review_data = state.get("human_review")
        if review_data is not None:
            review_id = f"{commit.run_id}-review-{state.get('thread_id', 'default')}"
            store.append_review(
                Review(
                    review_id=review_id,
                    run_id=commit.run_id,
                    reviewer=review_data["reviewer"],
                    action=review_data["action"],
                    rationale=review_data["rationale"],
                    created_at=datetime.now(UTC),
                )
            )
        return {
            "run_id": commit.run_id,
            "inserted": commit.inserted,
            "committed": True,
        }

    graph: StateGraph[WorkflowState] = StateGraph(WorkflowState)
    graph.add_node("ingest_and_extract", ingest_and_extract)
    graph.add_node("verify_claims", verify_claims)
    graph.add_node("fetch_evidence", fetch_evidence)
    graph.add_node("policy_decide", policy_decide)
    graph.add_node("human_review", human_review)
    graph.add_node("commit_result", commit_result)

    graph.add_edge(START, "ingest_and_extract")
    graph.add_edge("ingest_and_extract", "verify_claims")
    graph.add_conditional_edges(
        "verify_claims",
        route_after_verify,
        {"fetch_evidence": "fetch_evidence", "policy_decide": "policy_decide"},
    )
    graph.add_edge("fetch_evidence", "verify_claims")
    graph.add_conditional_edges(
        "policy_decide",
        route_after_policy,
        {"human_review": "human_review", "commit_result": "commit_result"},
    )
    graph.add_edge("human_review", "commit_result")
    graph.add_edge("commit_result", END)

    return graph.compile(checkpointer=checkpointer)
