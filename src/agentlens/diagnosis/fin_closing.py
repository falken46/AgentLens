"""Explain a Fin child model-request gate using an observed pre-request prefix.

This module evaluates resource arithmetic. It never authorizes re-execution,
infers a financial debit, or predicts whether a future answer will be correct.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentlens.diagnosis.fin_recovery import InputError, _read

_Nat = Annotated[int, Field(ge=0)]
_Pos = Annotated[int, Field(ge=1)]
_Id = Annotated[str, Field(pattern=r"^c[1-9][0-9]{0,7}$")]
_MIN_OUTPUT = 128
_TARGET_OUTPUT = 512


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Parent(_Record):
    token_limit: _Pos
    tool_limit: _Pos
    tokens_before: _Nat
    tools_before: _Nat
    last_prompt: _Pos
    added_chars: _Nat


class _Member(_Record):
    id: _Id
    quota_tokens: _Pos
    quota_tools: _Pos
    used_tokens: _Nat
    used_tools: _Nat
    phase: Literal["ready", "active", "model_pending", "completed", "stopped"]
    unresolved: bool


class _Request(_Record):
    owner: _Id
    last_prompt: _Pos
    added_chars: _Nat
    turns_used: _Nat
    turn_limit: _Pos
    view_prompt: _Pos | None = None


class _Policy(_Record):
    annual_step: bool
    binding_complete: bool
    parent_reducible: bool
    children_reducible: bool


class _Cut(_Record):
    policy: _Policy | None = None
    reported_reserve: _Pos | None = None
    reported_parent_used: _Nat | None = None
    parent: _Parent
    members: Annotated[list[_Member], Field(min_length=2)]
    request: _Request


class ClosingDiagnosis(_Record):
    gate: Literal["fits", "blocked", "unknown"]
    reason: str
    owner: str | None = None
    prompt_basis: Literal["history", "view"] | None = None
    parent_before: int | None = None
    parent_known_remaining: int | None = None
    parent_tools_remaining: int | None = None
    pending_siblings: int | None = None
    parent_retained: int | None = None
    standard_floor: int | None = None
    standard_reserve: int | None = None
    expected_reserve: int | None = None
    standard_quota: int | None = None
    actual_quota: int | None = None
    remaining: int | None = None
    tools_remaining: int | None = None
    prompt: int | None = None
    margin: int | None = None
    minimum_output: int = _MIN_OUTPUT
    minimum_request: int | None = None
    local_shortfall: int | None = None
    transferable: int | None = None
    projected_transfer: int | None = None
    uncovered_tokens: int | None = None
    standard_minimum_parent_limit: int | None = None
    billing: Literal["unknown"] = "unknown"
    incremental_fee_nano: None = None
    can_retry: Literal[False] = False
    can_resume: Literal[False] = False


def expected_reserve(
    standard: int,
    count: int,
    *,
    annual_step: bool,
    binding_complete: bool,
    parent_reducible: bool,
    children_reducible: bool,
) -> int:
    """Bound the parent reduction by the ordinary reserve and four explicit preconditions."""
    if type(standard) is not int or type(count) is not int or standard < 1 or count < 2:
        raise ValueError("invalid reserve or member count")
    conditions = (annual_step, binding_complete, parent_reducible, children_reducible)
    if any(type(value) is not bool for value in conditions):
        raise ValueError("unverified policy conditions")
    return min(standard, _TARGET_OUTPUT + 128 * count) if all(conditions) else standard


def _prompt(last_prompt: int, added_chars: int) -> int:
    # Match Fin's estimate_tokens on the uncompressed tail after context_baseline.
    return last_prompt + int(added_chars * 0.45)


def _share(pool: int, n: int, i: int) -> int:
    average, extra = divmod(pool, n)
    return average + int(i < extra)


def _minimum_limit(parent: _Parent, n: int, index: int, required: int, floor: int) -> int:
    # To receive q units at index i, the pool must cover n*(q-1)+i+1.
    # Ordinary allocation gives min(floor(4*x/5), x - parent_floor) to children.
    pool = max(n, n * (required - 1) + index + 1)
    available = max((5 * pool + 3) // 4, pool + floor)
    return parent.tokens_before + available


def diagnose_closing(prefix: dict[str, object]) -> ClosingDiagnosis:
    """Evaluate one target child's next request, without peeking at its outcome.

    Members must be in original allocation order. Totals refer only to issued
    charges known at this cut. Pending siblings' future usage is unobserved.
    """

    def hold(reason: str) -> ClosingDiagnosis:
        return ClosingDiagnosis(gate="unknown", reason=reason)

    try:
        cut = _Cut.model_validate(prefix)
    except ValidationError as error:
        if any(
            e["type"] == "extra_forbidden"
            for e in error.errors(include_input=False, include_url=False)
        ):
            raise InputError("unexpected closing field") from None
        return hold("invalid_or_missing_prefix")

    parent, children, request = cut.parent, cut.members, cut.request
    n = len(children)
    names = [c.id for c in children]
    if names != [f"c{i + 1}" for i in range(n)] or request.owner not in names:
        return hold("allocation_order_or_owner")
    index = names.index(request.owner)
    target = children[index]
    if target.phase != "ready" or target.unresolved:
        return hold("unconfirmed_request_position")
    if any(c.used_tokens > c.quota_tokens or c.used_tools > c.quota_tools for c in children):
        return hold("child_over_quota")

    available = parent.token_limit - parent.tokens_before
    available_tools = parent.tool_limit - parent.tools_before - n
    retained = available - sum(c.quota_tokens for c in children)
    if retained < 1 or sum(c.quota_tools for c in children) + 1 != available_tools:
        return hold("invalid_family_allocation")
    if any(c.quota_tools != _share(available_tools - 1, n, i) for i, c in enumerate(children)):
        return hold("invalid_tool_allocation")
    try:
        parent_floor = _prompt(parent.last_prompt, parent.added_chars) + n * 128 + _TARGET_OUTPUT
        prompt = request.view_prompt or _prompt(request.last_prompt, request.added_chars)
    except OverflowError:
        return hold("invalid_context_size")
    reserve = max((available + 4) // 5, parent_floor)
    expected = (
        reserve if cut.policy is None else expected_reserve(reserve, n, **cut.policy.model_dump())
    )
    if (
        retained != expected
        or (cut.reported_reserve is not None and cut.reported_reserve != retained)
        or any(c.quota_tokens != _share(available - expected, n, i) for i, c in enumerate(children))
    ):
        return hold("token_allocation_mismatch")
    if (
        cut.reported_parent_used is not None
        and cut.reported_parent_used != parent.tokens_before + sum(c.used_tokens for c in children)
    ):
        return hold("parent_usage_mismatch")
    standard = _share(available - reserve, n, index) if available - reserve >= n else None
    margin = max(64, (prompt + 9) // 10)
    need = prompt + margin + _MIN_OUTPUT
    left = target.quota_tokens - target.used_tokens
    tools = target.quota_tools - target.used_tools
    deficit = max(0, need - left)
    eligible = sum(
        max(0, c.quota_tokens - max(c.used_tokens, 1))
        for c in children
        if c.phase == "completed" and not c.unresolved
    )
    transfer = 0
    gate: Literal["fits", "blocked"] = "blocked"
    if request.turns_used >= request.turn_limit:
        reason = "turn_limit"
    elif not tools:
        reason = "tool_limit"
    elif not left:
        reason = "empty_quota_before_request_gate"
    elif not deficit:
        gate, reason = "fits", "local_quota"
    elif deficit <= eligible:
        transfer = min(eligible, prompt + margin + _TARGET_OUTPUT - left)
        gate, reason = "fits", "eligible_completed_sibling"
    else:
        reason = "insufficient_child_quota"

    return ClosingDiagnosis(
        gate=gate,
        reason=reason,
        owner=target.id,
        prompt_basis="history" if request.view_prompt is None else "view",
        parent_before=available,
        parent_known_remaining=available - sum(c.used_tokens for c in children),
        parent_tools_remaining=available_tools - sum(c.used_tools for c in children),
        pending_siblings=sum(c.phase == "model_pending" for c in children),
        parent_retained=retained,
        standard_floor=parent_floor,
        standard_reserve=reserve,
        expected_reserve=expected,
        standard_quota=standard,
        actual_quota=target.quota_tokens,
        remaining=left,
        tools_remaining=tools,
        prompt=prompt,
        margin=margin,
        minimum_request=need,
        local_shortfall=deficit,
        transferable=eligible,
        projected_transfer=transfer,
        uncovered_tokens=max(0, deficit - eligible),
        standard_minimum_parent_limit=_minimum_limit(
            parent, n, index, target.used_tokens + need, parent_floor
        ),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Explain a Fin child closing-request token budget")
    parser.add_argument("prefix", type=Path)
    args = parser.parse_args()
    try:
        result = diagnose_closing(_read(args.prefix))
    except (ValueError, OSError, RecursionError):
        parser.error("invalid or non-redacted closing prefix")
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
