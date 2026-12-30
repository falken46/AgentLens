"""Read a redacted Fin bundle without loading model clients, labels, or an execution database."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import Field, ValidationError, model_validator

from agentlens.contracts import Contract, Count, Evidence, Index, Number, Snapshot, Step, Trace

FILES = {
    "trace.jsonl",
    "budget.json",
    "checkpoints.jsonl",
    "task.json",
    "answer.md",
    "evidence.json",
}
EVENTS = {
    "session_start",
    "resume_decision",
    "resume_result",
    "budget_forecast",
    "budget_actual",
    "budget_tool",
    "budget_action",
    "model_request",
    "model_response",
    "tool_call_proposed",
    "arg_validation_failed",
    "policy_decision",
    "approval_requested",
    "approval_resolved",
    "tool_started",
    "tool_finished",
    "tool_reconciled",
    "sql_attempted",
    "sql_executed",
    "answer_submitted",
    "report_exported",
    "sandbox_executed",
    "artifact_created",
    "plan_updated",
    "skill_loaded",
    "subagent_started",
    "subagent_finished",
    "hook_result",
    "compaction",
    "closing_rejected",
    "final_answer",
    "error",
    "session_end",
}
TOOLS = {
    "query_financials",
    "query_prices",
    "query_valuation",
    "submit_answer",
    "export_report",
    "list_stocks",
    "run_python",
    "load_skill",
    "todo_write",
    "todo_update",
    "spawn_subagent",
    "query_sql",
    "inspect_artifact",
    "read_artifact",
    "other",
}
METRICS = (
    "revenue",
    "net_profit_parent",
    "gross_margin",
    "net_margin",
    "roe_weighted",
    "roe_diluted",
    "debt_to_asset",
    "operating_cash_flow",
    "eps_basic",
)
NUMBER = re.compile(r"[-−]?[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元/股|元|个百分点|%|％|倍)")
UNSAFE = re.compile(
    r"""(?i)(?:[a-z]:[\\/]|\\\\|/(?:home|users|root|var|mnt|tmp|etc)/|(?:https?|file)://|bearer\s|api[_-]?key|secret|token\s*[:=]|password|sk-[a-z0-9_-]{8,}|call_[\w-]+|\b\d{8}-\d{6}-[a-z0-9]+|</?(?:think|budget|reasoning|system)|(?:reasoning|[a-z_]*label|answer_key|arm|strategy|root_cause)\s*["']?\s*[:=])"""
)
SID = Annotated[str, Field(pattern=r"^s[1-9][0-9]*$")]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Counts(Contract):
    events: Index
    sessions: Index
    budget_pairs: Count
    queries: Count
    rows: Count
    checks: Count
    checkpoints: Count


class Manifest(Contract):
    version: Literal["fin-bundle-v1"]
    run_id: Annotated[str, Field(pattern="^[a-f0-9]{32}$")]
    snapshot: Digest | None
    counts: Counts
    missing: tuple[str, ...]
    sha256: dict[str, Digest]


class Task(Contract):
    question: str | None


class Frame(Contract):
    index: Index
    seq: Index
    turn: Count
    session_id: SID
    parent_session_id: SID | None
    type: str
    tool: str | None = None
    call_id: Annotated[str, Field(pattern=r"^c[1-9][0-9]*$")] | None = None
    child_id: SID | None = None
    stage: Literal["before_tool", "after_tool", "before_output"] | None = None
    action: (
        Literal["continue", "shrink", "final_only", "review_retry", "block_tool", "stop", "retry"]
        | None
    ) = None
    decision: Literal["verified", "rejected"] | None = None
    ok: bool | None = None
    error_code: (
        Literal[
            "invalid_arguments",
            "tool_not_available",
            "permission_denied",
            "approval_rejected",
            "blocked_by_hook",
            "tool_error",
            "timeout",
            "unknown_skill",
            "subagent_incomplete",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def validate_fields(self) -> Self:
        if self.type not in EVENTS or (self.tool is not None and self.tool not in TOOLS):
            raise ValueError("unknown event or tool")
        for field, kinds in (
            (self.child_id, ("subagent_started", "subagent_finished")),
            (self.stage, ("hook_result",)),
            (self.action, ("budget_action",)),
            (self.decision, ("tool_reconciled",)),
            (self.ok, ("tool_finished",)),
        ):
            if (field is not None) != (self.type in kinds):
                raise ValueError("missing or incompatible event field")
        if self.type == "tool_reconciled" and (self.tool is None or self.call_id is None):
            raise ValueError("unlinked receipt")
        if self.type == "tool_finished" and self.tool is None:
            raise ValueError("missing tool name")
        if self.error_code is not None and self.ok is not False:
            raise ValueError("inconsistent tool result")
        return self


class BudgetPair(Contract):
    request_id: Annotated[str, Field(pattern=r"^q[1-9][0-9]*$")]
    forecast: Index
    actual: Index
    prompt: Count
    estimate: Count
    remaining_tokens: int
    actual_prompt: Count | None
    output: Count | None

    @property
    def over_by(self) -> int | None:
        if self.output is None or self.actual_prompt is None:
            return None
        return max(0, self.actual_prompt + self.output - self.remaining_tokens)


class Checkpoint(Contract):
    index: Index
    phase: Literal[
        "untracked",
        "ready",
        "summary_pending",
        "summary_done",
        "model_pending",
        "tools_pending",
        "tool_pending",
        "waiting_approval",
        "tools_done",
        "output_check",
        "revising",
        "output_ready",
        "completed",
        "stopped",
    ]
    action: Literal[
        "review",
        "prepare_turn",
        "prepare_request",
        "dispatch_tool",
        "await_approval",
        "finish_round",
        "check_output",
        "prepare_revision",
        "finish_output",
        "done",
        "stop",
        "request_approval",
        "check_receipt",
        "resume_child",
        "resume_batch",
    ]
    reason: Literal[
        "untracked",
        "unconfirmed",
        "approval_required",
        "terminal",
        "linked_budget",
        "missing_contract",
        "unsupported_controller",
        "runtime_changed",
        "checkpoint",
        "approval_requested",
        "receipt_pending",
        "child_checkpoint",
        "family_checkpoint",
        "missing_binding",
    ]
    remaining_tokens: int
    remaining_tools: int
    result: (
        Literal[
            "completed",
            "submitted",
            "max_turns",
            "budget_exceeded",
            "model_error",
            "cancelled",
            "awaiting_approval",
            "output_blocked",
            "needs_review",
        ]
        | None
    )


class FinancialRow(Contract):
    entity: Annotated[str, Field(pattern=r"^e[1-9][0-9]*$")]
    report_date: str
    revenue: Number | None = None
    net_profit_parent: Number | None = None
    gross_margin: Number | None = None
    net_margin: Number | None = None
    roe_weighted: Number | None = None
    roe_diluted: Number | None = None
    debt_to_asset: Number | None = None
    operating_cash_flow: Number | None = None
    eps_basic: Number | None = None

    @model_validator(mode="after")
    def check_date(self) -> Self:
        if date.fromisoformat(self.report_date).isoformat() != self.report_date:
            raise ValueError("invalid period")
        if self.model_fields_set.isdisjoint(METRICS):
            raise ValueError("missing metrics")
        return self


class FinancialResult(Contract):
    index: Index
    rows: tuple[FinancialRow, ...]


class NumberCheck(Contract):
    index: Index
    checked: Count
    traced: tuple[str, ...]
    untraced: tuple[str, ...]

    @model_validator(mode="after")
    def check_numbers(self) -> Self:
        values = self.traced + self.untraced
        if self.checked != len(values) or any(not NUMBER.fullmatch(v) for v in values):
            raise ValueError("invalid number trace")
        return self


class Facts(Contract):
    financials: tuple[FinancialResult, ...]
    number_checks: tuple[NumberCheck, ...]


class FinBundle(Contract):
    manifest: Manifest
    trace: Trace
    events: tuple[Frame, ...]
    budget: tuple[BudgetPair, ...]
    checkpoints: tuple[Checkpoint, ...]
    evidence: Facts
    question: str | None
    answer: str | None

    def position(self, session_id: str, seq: int) -> int:
        """Reverse the anonymous session/seq key inside this run (1-based positions)."""
        for row in self.events:
            if (row.session_id, row.seq) == (session_id, seq):
                return row.index
        raise KeyError("event not present")

    def locator(self, index: int) -> str:
        if not 1 <= index <= len(self.events):
            raise IndexError("invalid position")
        return self.trace.steps[index - 1].source_ids[0]

    def snapshot(self, entity: str, prior: str, current: str) -> Snapshot:
        """Opt in to a single entity and two periods. Don't coalesce conflicting observations."""
        if date.fromisoformat(prior) >= date.fromisoformat(current):
            raise ValueError("periods must be chronological")
        records: dict[tuple[str, str], Decimal | None] = {}
        for group in self.evidence.financials:
            for row in group.rows:
                if row.entity != entity or row.report_date not in {prior, current}:
                    continue
                for field in ("revenue", "roe_weighted"):
                    if field not in row.model_fields_set:
                        continue
                    key = row.report_date, field
                    value = getattr(row, field)
                    if records.setdefault(key, value) != value:
                        raise ValueError("conflicting evidence")

        def pair(field: str) -> tuple[Decimal | None, Decimal | None] | None:
            if not any((d, field) in records for d in (prior, current)):
                return None
            return records.get((prior, field)), records.get((current, field))

        return Snapshot(revenue=pair("revenue"), roe=pair("roe_weighted"))


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def _parse(text: str) -> Any:
    value = json.loads(text, object_pairs_hook=_object)

    # Strict tuple contracts distinguish arrays from strings and repeated object keys.
    def convert(x: Any) -> Any:
        if isinstance(x, list):
            return tuple(convert(v) for v in x)
        if isinstance(x, dict):
            return {k: convert(v) for k, v in x.items()}
        return x

    return convert(value)


def _files(root: Path) -> tuple[Manifest, dict[str, str]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a bundle directory")
    if {f.name for f in root.iterdir()} != FILES | {"manifest.json"}:
        raise ValueError("invalid file inventory")

    def read(name: str) -> bytes:
        p = root / name
        if p.is_symlink() or not p.is_file() or p.resolve().parent != root.resolve():
            raise ValueError("expected a regular file")
        if p.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("bundle file too large")
        return p.read_bytes()

    m = Manifest.model_validate(_parse(read("manifest.json").decode()))
    if m.sha256.keys() != FILES:
        raise ValueError("invalid digest inventory")
    content = {}
    for name in FILES:
        raw = read(name)
        if sha256(raw).hexdigest() != m.sha256[name]:
            raise ValueError("file digest mismatch")
        content[name] = raw.decode()
    return m, content


def _validate_events(events: tuple[Frame, ...]) -> int:
    parents: dict[str, str | None] = {}
    last: dict[str, int] = {}
    children: dict[str, str] = {}
    calls: dict[str, tuple[str, int]] = {}
    tools: dict[str, str] = {}
    for i, event in enumerate(events, 1):
        sid, pid = event.session_id, event.parent_session_id
        if event.index != i or event.seq != last.get(sid, 0) + 1:
            raise ValueError("unordered, repeated or missing event")
        if pid is not None and (pid not in last or sid == pid or parents[pid] is not None):
            raise ValueError("unknown or chained parent")
        if pid is None and last and sid not in last:
            raise ValueError("multiple roots")
        if parents.setdefault(sid, pid) != pid:
            raise ValueError("parent drift")
        if event.child_id and (pid or children.setdefault(event.child_id, sid) != sid):
            raise ValueError("invalid child link")
        if cid := event.call_id:
            binding = sid, event.turn
            if calls.setdefault(cid, binding) != binding:
                raise ValueError("call crosses sessions or turns")
            if event.tool and tools.setdefault(cid, event.tool) != event.tool:
                raise ValueError("tool changed for the same call")
        last[sid] = event.seq
    if any(parents.get(c) != p for c, p in children.items()):
        raise ValueError("unlinked child")
    return len(last)


def _associate(
    events: tuple[Frame, ...],
    budget: tuple[BudgetPair, ...],
    checks: tuple[Checkpoint, ...],
    facts: Facts,
) -> dict[int, Contract]:
    attached: dict[int, Contract] = {}
    forecast = [e.index for e in events if e.type == "budget_forecast"]
    actual = [e.index for e in events if e.type == "budget_actual"]
    if [b.forecast for b in budget] != forecast or sorted(b.actual for b in budget) != actual:
        raise ValueError("incomplete budget events")
    last: dict[str, int] = {}
    for i, b in enumerate(budget, 1):
        sid = events[b.forecast - 1].session_id
        if (
            b.request_id != f"q{i}"
            or sid != events[b.actual - 1].session_id
            or not last.get(sid, 0) < b.forecast < b.actual
            or (b.actual_prompt is None) != (b.output is None)
        ):
            raise ValueError("invalid budget pair")
        attached[b.actual] = attached[b.forecast] = b
        last[sid] = b.actual
    cp = [e.index for e in events if e.type in {"resume_result", "resume_decision"}]
    if cp != [c.index for c in checks]:
        raise ValueError("missing checkpoint")
    for c in checks:
        if (c.result is not None) != (events[c.index - 1].type == "resume_result"):
            raise ValueError("invalid checkpoint result")
        attached[c.index] = c
    queries = [e.index for e in events if e.ok and e.tool == "query_financials"]
    if queries != [g.index for g in facts.financials]:
        raise ValueError("missing financial evidence")
    for g in facts.financials:
        attached[g.index] = g
    positions = [n.index for n in facts.number_checks]
    if positions != sorted(set(positions)) or not set(positions) <= {
        e.index for e in events if e.stage == "before_output"
    }:
        raise ValueError("invalid number check locations")
    for n in facts.number_checks:
        attached[n.index] = n
    return attached


def _trace(m: Manifest, events: tuple[Frame, ...], attachments: dict[int, Contract]) -> Trace:
    evidence = []
    steps = []
    for e in events:
        ref = f"{m.run_id}:{e.session_id}:seq-{e.seq}"
        key = f"{m.run_id}-{e.session_id}-{e.seq}"
        steps.append(
            Step(index=e.index, source_ids=(ref,), actor=e.type, tool=e.tool, output_ref=key)
        )
        extra = attachments.get(e.index)
        data = [
            e.model_dump(mode="json"),
            extra.model_dump(mode="json", exclude_unset=True) if extra else None,
        ]
        digest = sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        evidence.append(
            Evidence(
                evidence_id=key,
                source="fin-research-agent",
                version=m.version,
                locator=ref,
                summary=f"{e.type}:{e.tool or 'record'}",
                content_hash=digest,
            )
        )
    return Trace(trace_id=m.run_id, steps=tuple(steps), evidence=tuple(evidence))


def load_fin_bundle(path: Path) -> FinBundle:
    """Read only the seven known files and cross-check all auxiliary evidence before use."""
    try:
        m, raw = _files(path)
        q = Task.model_validate(_parse(raw["task.json"])).question
        a = raw["answer.md"] or None
        events = tuple(Frame.model_validate(_parse(x)) for x in raw["trace.jsonl"].splitlines())
        checkpoints = tuple(
            Checkpoint.model_validate(_parse(x)) for x in raw["checkpoints.jsonl"].splitlines()
        )
        pairs = _parse(raw["budget.json"])
        if not isinstance(pairs, tuple):
            raise ValueError("invalid budget array")
        budget = tuple(BudgetPair.model_validate(b) for b in pairs)
        facts = Facts.model_validate(_parse(raw["evidence.json"]))
    except (ValidationError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid fin-bundle-v1 structure") from exc
    if any(v is not None and (not v.strip() or UNSAFE.search(v) or "\0" in v) for v in (q, a)):
        raise ValueError("unsafe text")
    sessions = _validate_events(events)
    count = Counts(
        events=len(events),
        sessions=sessions,
        budget_pairs=len(budget),
        checks=len(facts.number_checks),
        queries=len(facts.financials),
        rows=sum(len(g.rows) for g in facts.financials),
        checkpoints=len(checkpoints),
    )
    if count != m.counts:
        raise ValueError("bundle counts do not match")
    attach = _associate(events, budget, checkpoints, facts)
    gaps = {
        "question": q is None,
        "answer": a is None,
        "snapshot": m.snapshot is None,
        "budget": not budget or any(b.actual_prompt is None for b in budget),
        "checkpoints": not checkpoints,
        "number_checks": not facts.number_checks
        or count.checks != sum(e.stage == "before_output" for e in events),
        "financials": not facts.financials or any(not g.rows for g in facts.financials),
    }
    if tuple(sorted(k for k, v in gaps.items() if v)) != m.missing:
        raise ValueError("undeclared or inconsistent evidence gap")
    return FinBundle(
        manifest=m,
        trace=_trace(m, events, attach),
        events=events,
        checkpoints=checkpoints,
        budget=budget,
        evidence=facts,
        question=q,
        answer=a,
    )
