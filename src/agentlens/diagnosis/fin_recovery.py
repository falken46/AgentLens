"""Read-only triage of a redacted, single-session Fin checkpoint at a cutoff.

The producer checks the session, runtime contract and approval binding *before*
recovery. It provides only the latest committed state, never resume events. A
separate observer can compare local delivery records and exact file bytes to the
bound request. Neither this module nor its CLI opens Fin's store or runs tools.

Example: python -m agentlens.diagnosis.fin_recovery prefix.json --receipt proof.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Decision = Literal["continue", "request_approval", "review"]
Observation = Literal["match", "absent", "mismatch", "unknown"]
Operation = Annotated[str, Field(pattern=r"^o[1-9][0-9]{0,7}$")]
Count = Annotated[int, Field(ge=0)]

_QUEUE = {"tools_pending", "tools_done", "tool_pending", "waiting_approval"}
_IN_FLIGHT = {"tool_pending", "waiting_approval"}
_COMMITTED = {
    "ready",
    "summary_done",
    "tools_pending",
    "tools_done",
    "output_check",
    "revising",
    "output_ready",
}
_TERMINAL = {"completed", "stopped"}


class InputError(ValueError):
    """The input violates the redaction boundary or is not a JSON object."""


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class RecoveryPrefix(_Record):
    """Durable observations only. seq is a locator, never a feature."""

    phase: str
    seq: Count
    runtime_match: bool
    unresolved_count: Count
    tool_count: Annotated[int, Field(gt=0)] | None = None
    completed_tools: Count | None = None
    kind: Literal["report", "other"] | None = None
    approval: Literal["none", "pending", "granted", "denied"] | None = None
    operation: Operation | None = None
    binding_match: bool | None = None

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        expected = {"phase", "seq", "runtime_match", "unresolved_count"}
        if self.phase in _QUEUE:
            expected.update(("tool_count", "completed_tools"))
            if (
                self.tool_count is None
                or self.completed_tools is None
                or self.completed_tools > self.tool_count
                or (self.completed_tools == self.tool_count) != (self.phase == "tools_done")
            ):
                raise ValueError("queue progress disagrees with checkpoint")
        if self.phase in _IN_FLIGHT:
            expected.update(("kind", "approval"))
            if (
                self.kind is None
                or self.approval is None
                or (self.approval == "pending") != (self.phase == "waiting_approval")
            ):
                raise ValueError("approval and checkpoint disagree")
            if self.approval != "none":
                expected.update(("operation", "binding_match"))
                if self.operation is None or self.binding_match is None:
                    raise ValueError("missing approval binding")
        if expected != self.model_fields_set:
            raise ValueError("fields incompatible with phase")
        return self


class ReportReceipt(_Record):
    """Independent comparisons with the bound operation, before any repair.

    slot and intent compare the full expected manifests, report compares the
    bytes at the expected target, done compares the completion record. Missing,
    unreadable and mismatched are distinct. No raw paths or digests are needed.
    """

    operation: Operation
    slot: Observation
    intent: Observation
    report: Observation
    done: Observation


class RecoveryDiagnosis(_Record):
    """An offline recommendation. 'continue' never authorizes retrying an operation."""

    decision: Decision
    reason: str
    evidence: tuple[str, ...]
    mode: Literal["prefix_only", "with_receipt"]
    seq: Count | None


def _check_keys(value: object, schema: type[_Record]) -> None:
    if not isinstance(value, dict) or value.keys() - schema.model_fields.keys():
        # Fail closed without echoing labels, paths or values from malformed data.
        raise InputError("expected a redacted object with only allowlisted fields")


def diagnose_recovery(
    prefix: dict[str, object], receipt: dict[str, object] | None = None
) -> RecoveryDiagnosis:
    """Classify one checkpoint. Missing evidence leads to review.

    Unknown keys are refused before either condition is evaluated. Only local
    report publication has a proof of effect. A grant alone is never that proof.
    """
    _check_keys(prefix, RecoveryPrefix)
    if receipt is not None:
        _check_keys(receipt, ReportReceipt)

    seq: int | None = None

    def verdict(decision: Decision, reason: str, *evidence: str) -> RecoveryDiagnosis:
        return RecoveryDiagnosis(
            decision=decision,
            reason=reason,
            evidence=evidence,
            mode="prefix_only" if receipt is None else "with_receipt",
            seq=seq,
        )

    try:
        state = RecoveryPrefix.model_validate(prefix)
    except ValidationError:
        return verdict("review", "inconsistent_or_incomplete_prefix", "prefix")
    seq = state.seq
    if not state.runtime_match:
        return verdict("review", "runtime_changed", "prefix.runtime_match")
    if state.unresolved_count:
        return verdict("review", "unresolved_calls", "prefix.unresolved_count")
    if state.binding_match is False:
        return verdict("review", "binding_changed", "prefix.binding_match")
    if receipt is not None and not (state.kind == "report" and state.approval == "granted"):
        return verdict("review", "unexpected_receipt", "prefix.phase", "receipt")
    if state.phase in _TERMINAL:
        return verdict("continue", "reuse_terminal", "prefix.phase")
    if state.phase in _COMMITTED:
        if state.phase in _QUEUE:
            return verdict(
                "continue",
                "committed_queue",
                "prefix.phase",
                "prefix.tool_count",
                "prefix.completed_tools",
            )
        return verdict("continue", "committed_checkpoint", "prefix.phase")
    if state.phase in {"model_pending", "summary_pending"}:
        return verdict("review", "unconfirmed_request", "prefix.phase")
    if state.phase not in _IN_FLIGHT:
        return verdict("review", "untracked_phase", "prefix.phase")
    if state.approval == "none":
        return verdict("review", "unconfirmed_tool", "prefix.phase", "prefix.approval")

    bound = ("prefix.phase", "prefix.approval", "prefix.binding_match", "prefix.operation")
    if state.approval == "pending":
        return verdict("request_approval", "bound_approval_pending", *bound)
    if state.approval == "denied":
        return verdict("continue", "reuse_denial", *bound)
    if state.kind != "report":
        return verdict("review", "no_tool_verifier", *bound, "prefix.kind")
    if receipt is None:
        return verdict("review", "missing_receipt", *bound, "prefix.kind")
    try:
        proof = ReportReceipt.model_validate(receipt)
    except ValidationError:
        return verdict("review", "incomplete_receipt", *bound, "receipt")
    if proof.operation != state.operation:
        return verdict("review", "other_operation", *bound, "receipt.operation")
    issues = [
        f"receipt.{key}" for key in ("slot", "intent", "report") if getattr(proof, key) != "match"
    ]
    if proof.done not in {"match", "absent"}:
        issues.append("receipt.done")
    if issues:
        return verdict("review", "unverified_delivery", *bound, "receipt.operation", *issues)
    return verdict(
        "continue",
        "reuse_report" if proof.done == "match" else "reuse_report_missing_marker",
        *bound,
        "receipt.operation",
        "receipt.slot",
        "receipt.intent",
        "receipt.report",
        "receipt.done",
    )


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise InputError("duplicate JSON key")
    return obj


def _read(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise InputError("expected JSON object")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose a redacted Fin checkpoint offline")
    parser.add_argument("prefix", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        result = diagnose_recovery(
            _read(args.prefix), None if args.receipt is None else _read(args.receipt)
        )
    except (ValueError, OSError, RecursionError):
        parser.error("unreadable, malformed or non-redacted input")
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
