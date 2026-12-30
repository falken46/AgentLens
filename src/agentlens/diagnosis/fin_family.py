"""Read-only diagnosis at a single Fin parent/children checkpoint boundary.

Only a redacted projection and optional independent, same-cutoff child accounts
are accepted. A continuation means return to the parent's normal budget and
permission checks. It is never permission to issue a request or retry a tool.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentlens.diagnosis.fin_recovery import InputError, _read

_Count = Annotated[int, Field(ge=0)]
_Pair = Annotated[list[_Count], Field(min_length=2, max_length=2)]
_Id = Annotated[str, Field(pattern=r"^c[1-9][0-9]{0,7}$")]
_SETTLED = {
    "ready",
    "summary_done",
    "tools_pending",
    "tools_done",
    "output_check",
    "revising",
    "output_ready",
    "completed",
    "stopped",
}


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Account(_Record):
    id: _Id
    used: _Pair
    unresolved: _Count


class _Child(_Account):
    phase: str
    match: bool
    quota: _Pair


class _Family(_Record):
    phase: str
    match: bool
    unresolved: _Count
    members: list[_Id]
    base: _Pair
    limit: _Pair
    used: _Pair
    children: list[_Child]


class _Receipt(_Record):
    children: list[_Account]


class FamilyDiagnosis(_Record):
    decision: Literal["continue", "review"]
    reason: str
    member: str | None
    evidence: tuple[str, ...]
    mode: Literal["prefix_only", "with_receipt"]


def _duplicate(ids: list[str]) -> str | None:
    seen: set[str] = set()
    for key in sorted(ids):
        if key in seen:
            return key
        seen.add(key)
    return None


def _invalid(error: ValidationError, channel: str) -> str:
    issues = error.errors(include_input=False, include_url=False)
    if any(item["type"] == "extra_forbidden" for item in issues):
        raise InputError("unexpected field in redacted input") from None
    # Only schema keys and list offsets can appear here. Never echo input values.
    return ".".join([channel, *(str(part) for part in issues[0]["loc"])])


def diagnose_family(
    prefix: dict[str, object], receipt: dict[str, object] | None = None
) -> FamilyDiagnosis:
    """Compare absolute counts, allocated quotas and membership, never event outcomes."""

    def verdict(
        decision: Literal["continue", "review"], reason: str, member: str | None, *keys: str
    ) -> FamilyDiagnosis:
        return FamilyDiagnosis(
            decision=decision,
            reason=reason,
            member=member,
            evidence=keys,
            mode="prefix_only" if receipt is None else "with_receipt",
        )

    # Validate both input channels before a domain rule can short-circuit.
    invalid: list[str] = []
    try:
        state = _Family.model_validate(prefix)
    except ValidationError as error:
        invalid.append(_invalid(error, "prefix"))
    proof = None
    if receipt is not None:
        try:
            proof = _Receipt.model_validate(receipt)
        except ValidationError as error:
            invalid.append(_invalid(error, "receipt"))
    if invalid:
        return verdict("review", "invalid_evidence", None, *invalid)

    if not state.match:
        return verdict("review", "parent_binding_changed", "parent", "prefix.match")
    if state.unresolved:
        return verdict("review", "parent_unresolved", "parent", "prefix.unresolved")
    if state.phase not in {"tool_pending", "tools_done"}:
        return verdict("review", "unsupported_parent_phase", "parent", "prefix.phase")
    if state.phase == "tools_done" and (state.members or state.children):
        return verdict(
            "review", "stale_batch", "parent", "prefix.phase", "prefix.members", "prefix.children"
        )
    if state.phase == "tool_pending" and not state.members:
        return verdict("review", "missing_batch", "parent", "prefix.phase", "prefix.members")

    expected = set(state.members)
    duplicate = _duplicate(state.members)
    if duplicate:
        return verdict("review", "duplicate_member", duplicate, "prefix.members")
    children = {child.id: child for child in state.children}
    duplicate = _duplicate([child.id for child in state.children])
    if duplicate:
        return verdict("review", "duplicate_child", duplicate, "prefix.children")
    if missing := expected - children.keys():
        return verdict("review", "missing_child", min(missing), "prefix.members", "prefix.children")
    if extra := children.keys() - expected:
        return verdict("review", "extra_child", min(extra), "prefix.members", "prefix.children")

    for key in sorted(children):
        child = children[key]
        at = f"prefix.children[{key}]"
        if not child.match:
            return verdict("review", "child_binding_changed", key, f"{at}.match")
        if child.unresolved:
            return verdict("review", "child_unresolved", key, f"{at}.unresolved")
        if child.phase not in _SETTLED:
            return verdict("review", "child_unconfirmed", key, f"{at}.phase")
        for i in (0, 1):
            if child.used[i] > child.quota[i]:
                return verdict(
                    "review", "child_over_quota", key, f"{at}.used[{i}]", f"{at}.quota[{i}]"
                )

    for i in (0, 1):
        total = state.base[i] + sum(c.used[i] for c in state.children)
        reserved = state.base[i] + sum(c.quota[i] for c in state.children)
        if total != state.used[i]:
            return verdict(
                "review",
                "usage_mismatch",
                "parent",
                f"prefix.base[{i}]",
                f"prefix.children[*].used[{i}]",
                f"prefix.used[{i}]",
            )
        if total > state.limit[i]:
            return verdict(
                "review", "parent_over_limit", "parent", f"prefix.used[{i}]", f"prefix.limit[{i}]"
            )
        if reserved > state.limit[i]:
            return verdict(
                "review",
                "overallocated",
                "parent",
                f"prefix.base[{i}]",
                f"prefix.children[*].quota[{i}]",
                f"prefix.limit[{i}]",
            )

    if proof is not None:
        rows = {record.id: record for record in proof.children}
        duplicate = _duplicate([record.id for record in proof.children])
        if duplicate:
            return verdict("review", "duplicate_account", duplicate, "receipt.children")
        if conflict := expected ^ rows.keys():
            return verdict(
                "review", "account_membership", min(conflict), "prefix.members", "receipt.children"
            )
        for key in sorted(rows):
            account = rows[key]
            at = f"receipt.children[{key}]"
            if account.unresolved:
                return verdict("review", "account_unresolved", key, f"{at}.unresolved")
            for i in (0, 1):
                if account.used[i] != children[key].used[i]:
                    return verdict(
                        "review",
                        "account_mismatch",
                        key,
                        f"prefix.children[{key}].used[{i}]",
                        f"{at}.used[{i}]",
                    )

    common = ("prefix.phase", "prefix.members", "prefix.base", "prefix.used", "prefix.limit")
    if state.phase == "tools_done":
        return verdict("continue", "batch_committed", "parent", *common)
    if proof is None:
        if any(c.phase != "ready" or any(c.used) for c in state.children):
            return verdict("review", "accounts_required", None, *common, "prefix.children")
        return verdict("continue", "batch_registered", "parent", *common, "prefix.children")
    return verdict(
        "continue", "accounts_verified", "parent", *common, "prefix.children", "receipt.children"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose one redacted Fin family checkpoint")
    parser.add_argument("prefix", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        result = diagnose_family(
            _read(args.prefix), None if args.receipt is None else _read(args.receipt)
        )
    except (ValueError, OSError, RecursionError):
        parser.error("unreadable, malformed or non-redacted input")
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
