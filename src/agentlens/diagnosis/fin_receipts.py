"""Offline reconciliation for one Fin family and its complete lifetime ledger.

The caller supplies a trusted latest head and clock separately. This module
does not authenticate sources, open a session store or initiate recovery.
Historical aggregate-only callers may keep using fin_family.diagnose_family.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agentlens.diagnosis.fin_family import diagnose_family
from agentlens.diagnosis.fin_recovery import InputError, _read

_Count = Annotated[int, Field(ge=0)]
_Positive = Annotated[int, Field(gt=0)]
_Child = Annotated[str, Field(pattern=r"^c[1-9][0-9]{0,7}$")]
_Owner = Annotated[str, Field(pattern=r"^(p|c[1-9][0-9]{0,7})$")]
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Pair = Annotated[list[_Count], Field(min_length=2, max_length=2)]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Head(_Record):
    batch: Annotated[str, Field(pattern=r"^b[1-9][0-9]{0,15}$")]
    version: _Positive
    cutoff_ms: _Count
    prefix_sha256: _Digest
    currency: Literal["CNY", "USD"]
    members: Annotated[list[_Child], Field(min_length=1)]

    @field_validator("members")
    @classmethod
    def canonical_ids(cls, ids: list[str]) -> list[str]:
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate batch member")
        return sorted(ids)


class _Entry(_Record):
    owner: _Owner
    request_id: Annotated[str, Field(pattern=r"^r[1-9][0-9]{0,15}$")]
    attempt_id: Annotated[str, Field(pattern=r"^a[1-9][0-9]{0,15}$")]
    attempt: _Positive
    kind: Literal["model", "spawn", "tool", "write"]
    binding: _Digest
    state: Literal["committed", "pending", "unknown"]
    tokens: _Positive | None = None
    fee_micros: _Count | None = None
    child_id: _Child | None = None
    effect_id: Annotated[str, Field(pattern=r"^w[1-9][0-9]{0,15}$")] | None = None


class _Source(_Record):
    source: Literal["checkpoint", "billing", "tools"]
    head: _Head
    rows: list[_Entry]


class _Account(_Record):
    id: _Child
    used: _Pair
    unresolved: _Count


class _Observation(_Record):
    """Weak local observations can explain anomalies but never prove settlement."""

    owner: _Owner
    slot: Annotated[str, Field(pattern=r"^[a-z][0-9]{0,7}$")]
    sent: Annotated[list[_Digest], Field(min_length=1)]
    charged_tokens: list[_Count]
    returned_tokens: list[_Count]


class _Evidence(_Record):
    children: list[_Account] | None = None
    observations: list[_Observation] | None = None
    checkpoint: _Source | None = None
    billing: _Source | None = None
    tools: _Source | None = None


class ReceiptDiagnosis(_Record):
    decision: Literal["continue", "review"]
    reason: str
    member: str | None
    request_id: str | None
    evidence: tuple[str, ...]
    missing: tuple[str, ...]
    fee_micros: int | None = None
    currency: str | None = None


class _Issue(NamedTuple):
    reason: str
    field: str
    member: str | None = None
    request_id: str | None = None


def prefix_digest(prefix: dict[str, object]) -> str:
    """Canonical digest for a redacted checkpoint. It does not authenticate the producer."""
    raw = json.dumps(
        prefix, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode("utf8")).hexdigest()


def _weak_observations(records: list[_Observation]) -> _Issue | None:
    seen: set[tuple[str, str]] = set()
    for item in sorted(records, key=lambda x: (x.owner, x.slot)):
        slot = (item.owner, item.slot)
        field = f"observations[{item.owner}.{item.slot}]"
        if slot in seen or len(item.sent) > 1:
            return _Issue("repeated_local_request", field, item.owner)
        seen.add(slot)
        if len(item.charged_tokens) != 1:
            return _Issue("unconfirmed_local_charge", field, item.owner)
        if len(item.returned_tokens) != 1:
            return _Issue("unconfirmed_local_response", field, item.owner)
        if item.charged_tokens != item.returned_tokens:
            return _Issue("local_token_mismatch", field, item.owner)
    return None


def _entry_error(row: _Entry, source: str, members: list[str]) -> str | None:
    if row.owner != "p" and row.owner not in members:
        return "unknown_owner"
    if row.state != "committed":
        return "unconfirmed_operation"
    if row.attempt != 1:
        return "additional_attempt"
    if source != "checkpoint" and (source == "billing") != (row.kind == "model"):
        return "wrong_ledger"
    if (row.kind == "model") != (row.tokens is not None) or (
        (row.kind == "model") != (row.fee_micros is not None)
    ):
        return "invalid_charge"
    if (row.kind == "spawn") != (row.child_id is not None) or (
        row.kind == "spawn" and (row.owner != "p" or row.child_id not in members)
    ):
        return "invalid_spawn"
    if (row.kind == "write") != (row.effect_id is not None):
        return "invalid_effect"
    return None


def _index(sources: tuple[_Source, ...], members: list[str]) -> dict[str, _Entry] | _Issue:
    index: dict[str, _Entry] = {}
    attempts: set[str] = set()
    effects: set[str] = set()
    for source in sources:
        for row in sorted(source.rows, key=lambda x: x.request_id):
            field = f"{source.source}.rows[{row.request_id}]"
            reason = _entry_error(row, source.source, members)
            if row.request_id in index:
                reason = "duplicate_request"
            elif row.attempt_id in attempts:
                reason = "duplicate_attempt"
            elif row.effect_id and row.effect_id in effects:
                reason = "duplicate_write"
            if reason:
                return _Issue(reason, field, row.owner, row.request_id)
            index[row.request_id] = row
            attempts.add(row.attempt_id)
            if row.effect_id:
                effects.add(row.effect_id)
    return index


def _compare(local: dict[str, _Entry], external: dict[str, _Entry]) -> _Issue | None:
    if absent := local.keys() ^ external.keys():
        key = min(absent)
        row = local[key] if key in local else external[key]
        return _Issue("unpaired_request", "checkpoint/billing/tools.rows", row.owner, key)
    for key in sorted(local):
        claim, actual = local[key], external[key]
        for field in (
            "owner",
            "kind",
            "attempt_id",
            "binding",
            "child_id",
            "effect_id",
            "tokens",
            "fee_micros",
        ):
            if getattr(claim, field) != getattr(actual, field):
                source = "billing" if claim.kind == "model" else "tools"
                return _Issue(
                    f"{field}_mismatch",
                    f"checkpoint/{source}.rows[{key}].{field}",
                    claim.owner,
                    key,
                )
    return None


def _totals(
    prefix: dict[str, object], accounts: list[_Account], head: _Head, local: dict[str, _Entry]
) -> _Issue | None:
    tokens: Counter[str] = Counter()
    tools: Counter[str] = Counter()
    spawned: list[str] = []
    for row in local.values():
        if row.kind == "model":
            tokens[row.owner] += row.tokens or 0
        else:
            tools[row.owner] += 1
        if row.child_id is not None:
            spawned.append(row.child_id)
    if sorted(spawned) != head.members or not tokens["p"]:
        return _Issue("incomplete_parent_history", "checkpoint.rows", "p")
    if [tokens.total(), tools.total()] != prefix["used"]:
        return _Issue("total_mismatch", "prefix.used", "p")
    if prefix["phase"] == "tool_pending":
        if sorted(a.id for a in accounts) != head.members:
            return _Issue("head_membership", "head.members", "p")
        if [tokens["p"], tools["p"]] != prefix["base"]:
            return _Issue("parent_usage_mismatch", "prefix.base", "p")
        for account in sorted(accounts, key=lambda a: a.id):
            if [tokens[account.id], tools[account.id]] != account.used:
                return _Issue("child_usage_mismatch", "receipt.children", account.id)
    return None


def diagnose_receipts(
    prefix: dict[str, object],
    receipt: dict[str, object] | None = None,
    *,
    head: dict[str, object] | None = None,
    now_ms: int | None = None,
    max_age_ms: int = 60_000,
) -> ReceiptDiagnosis:
    """Require parent and child operation-level proof at the latest trusted cutoff.

    Passing only a historical summary can produce a review, never a release.
    now_ms is the independent observation clock, not a timestamp read from a ledger.
    """
    missing: list[str] = []

    def review(issue: _Issue) -> ReceiptDiagnosis:
        return ReceiptDiagnosis(
            decision="review",
            reason=issue.reason,
            member="parent" if issue.member == "p" else issue.member,
            request_id=issue.request_id,
            evidence=(issue.field,),
            missing=tuple(missing),
        )

    try:
        data = _Evidence.model_validate({} if receipt is None else receipt)
        latest = None if head is None else _Head.model_validate(head)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        if any(e["type"] == "extra_forbidden" for e in errors):
            raise InputError("unexpected receipt field") from None
        return review(_Issue("invalid_receipt", "head/receipt"))

    for name in ("children", "checkpoint", "billing", "tools"):
        if getattr(data, name) is None:
            missing.append(name)
    if latest is None:
        missing.append("head")
    if now_ms is None:
        missing.append("now_ms")

    summary: dict[str, object] | None = None
    if data.children is not None:
        summary = {"children": [item.model_dump() for item in data.children]}
    family = diagnose_family(prefix, summary)
    if family.decision != "continue":
        return review(_Issue(family.reason, family.evidence[0], family.member))
    if data.observations is not None:
        if issue := _weak_observations(data.observations):
            return review(issue)
        if any((data.checkpoint, data.billing, data.tools)):
            return review(_Issue("mixed_evidence_formats", "observations"))
    if (
        latest is None
        or now_ms is None
        or data.children is None
        or data.checkpoint is None
        or data.billing is None
        or data.tools is None
    ):
        return review(_Issue("missing_sources", "head/receipt"))
    if type(now_ms) is not int or type(max_age_ms) is not int or now_ms < 0 or max_age_ms < 0:
        return review(_Issue("invalid_clock", "now_ms"))
    if not 0 <= now_ms - latest.cutoff_ms <= max_age_ms:
        return review(_Issue("stale_or_future_head", "head.cutoff_ms"))
    if prefix_digest(prefix) != latest.prefix_sha256:
        return review(_Issue("checkpoint_digest_mismatch", "head.prefix_sha256"))
    for name, source in (
        ("checkpoint", data.checkpoint),
        ("billing", data.billing),
        ("tools", data.tools),
    ):
        if source.source != name or source.head != latest:
            return review(_Issue("source_conflict", f"{name}.head"))

    local = _index((data.checkpoint,), latest.members)
    if isinstance(local, _Issue):
        return review(local)
    external = _index((data.billing, data.tools), latest.members)
    if isinstance(external, _Issue):
        return review(external)
    if issue := _compare(local, external):
        return review(issue)
    if issue := _totals(prefix, data.children, latest, local):
        return review(issue)
    return ReceiptDiagnosis(
        decision="continue",
        reason="reconciled",
        member="parent",
        request_id=None,
        evidence=("head", "prefix.used", "checkpoint.rows", "billing.rows", "tools.rows"),
        missing=(),
        fee_micros=sum(r.fee_micros or 0 for r in external.values()),
        currency=latest.currency,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Fin family ledger reconciliation")
    parser.add_argument("prefix", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--head", type=Path)
    parser.add_argument("--now-ms", type=int)
    parser.add_argument("--max-age-ms", type=int, default=60_000)
    args = parser.parse_args()
    try:
        result = diagnose_receipts(
            _read(args.prefix),
            None if args.receipt is None else _read(args.receipt),
            head=None if args.head is None else _read(args.head),
            now_ms=args.now_ms,
            max_age_ms=args.max_age_ms,
        )
    except (ValueError, OSError, RecursionError):
        parser.error("unreadable, malformed or non-redacted input")
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
