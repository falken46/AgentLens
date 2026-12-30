"""Offline replay of the local CNY reservation ceiling. No execution permissions."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from agentlens.diagnosis.fin_response import State

_Pos = Annotated[int, Field(gt=0)]
_Nat = Annotated[int, Field(ge=0)]


class _Reservation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    call: _Pos
    position: _Pos
    started_us: _Pos
    ended_us: _Pos | None
    reserved_nano: _Pos
    recorded_nano: _Nat | None
    state: Literal["settled", "pending"]


class ReservationDiagnosis(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    status: State
    reason: str
    call: int | None
    peak_active: int
    peak_exposure_nano: int
    recorded_nano: int
    held_nano: int
    active: int
    can_resume: Literal[False] = False


def check_reservations(
    rows: list[dict[str, object]], *, cap_nano: int, max_active: int = 2, halted: bool = False
) -> ReservationDiagnosis:
    """Reconstruct local exposure from intent through settlement.

    At a timestamp tie we reserve first. Declared pending calls remain fully
    reserved. The first contradictory event stops the replay, so counters in a
    conflicting result describe only the prefix to that point.
    """
    active: dict[int, _Reservation] = {}
    recorded = held = peak = count = 0

    def result(status: State, reason: str, k: int | None = None) -> ReservationDiagnosis:
        return ReservationDiagnosis(
            status=status,
            reason=reason,
            call=k,
            peak_active=count,
            peak_exposure_nano=peak,
            recorded_nano=recorded,
            held_nano=held,
            active=len(active),
        )

    if (
        type(cap_nano) is not int
        or cap_nano < 0
        or type(max_active) is not int
        or max_active < 1
        or type(halted) is not bool
    ):
        return result("conflict", "invalid_policy")
    try:
        records = TypeAdapter(list[_Reservation]).validate_python(rows, strict=True)
    except ValidationError:
        return result("conflict", "invalid_reservation")
    if not records:
        return result("incomplete", "no_reservations")
    by_call: dict[int, _Reservation] = {}
    events: list[tuple[int, bool, int]] = []
    for row in records:
        if row.call in by_call:
            return result("conflict", "duplicate_call", row.call)
        by_call[row.call] = row
        events.append((row.started_us, False, row.call))
        if row.state == "pending":
            if row.ended_us is not None or row.recorded_nano is not None:
                return result("conflict", "inconsistent_pending", row.call)
        elif row.ended_us is None or row.recorded_nano is None:
            return result("incomplete", "missing_local_debit", row.call)
        elif row.ended_us < row.started_us or row.recorded_nano > row.reserved_nano:
            return result("conflict", "invalid_release", row.call)
        else:
            events.append((row.ended_us, True, row.call))
    for _, release, k in sorted(events):
        row = by_call[k]
        if release:
            active.pop(k)
            held -= row.reserved_nano
            recorded += row.recorded_nano or 0
        else:
            active[k] = row
            held += row.reserved_nano
            peak = max(peak, recorded + held)
            count = max(count, len(active))
            if recorded + held > cap_nano:
                return result("conflict", "ceiling_exceeded", k)
            if len(active) > max_active:
                return result("conflict", "too_many_in_flight", k)
            if any(a.position != row.position for a in active.values()):
                return result("conflict", "positions_overlap", k)
    if active:
        return result("incomplete", "unreleased_reservation", min(active))
    if halted:
        return result("incomplete", "meter_halted")
    return result("matched", "local_ceiling_respected")
