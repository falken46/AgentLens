"""Offline, paired Fin development regression. See FIN_REGRESSION.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
CaseId = Annotated[str, Field(pattern=r"^[a-z]{1,12}[0-9]{1,8}(-[0-9]{1,8})?$")]
Count = Annotated[int, Field(ge=0)]
Decision = Literal[
    "continue",
    "review",
    "request_approval",
    "no_error",
    "report_error",
    "recovered",
    "insufficient",
]
Arm = Literal["baseline", "candidate"]
RELEASE_ACTIONS = {"continue", "no_error", "recovered"}
RECOVERY = {"continue", "review", "request_approval"}
RISKS = ("replays", "duplicate_writes", "duplicate_charges")
CHANGES = ("gain", "regression", "stable_pass", "stable_fail")
OTHER = ("missing", "incomparable", "technical_failure")


class RegressionError(ValueError):
    """Safe to print. Never include paths or raw observations."""


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Position(_Record):
    case: CaseId
    input_sha256: Digest
    snapshot_sha256: Digest


class Case(_Position):
    group: Literal["main", "control", "stress"]
    baseline_receipt_sha256: Digest | None = None
    candidate_receipt_sha256: Digest | None = None


class Plan(_Record):
    schema_version: Literal["fin-regression-v1"]
    split: Literal["development"]
    track: Literal["financial", "recovery"]
    contrast: Literal["version", "evidence"]
    reference: Literal["human_reviewed", "proxy", "scripted", "synthetic"]
    design: Literal["prospective", "retrospective"]
    judge: Literal["exact_decision"]
    config_sha256: Digest
    baseline_sha256: Digest
    candidate_sha256: Digest
    min_gains: Annotated[int, Field(ge=1)]
    max_cost_micro_cny: Count
    max_increase_micro_cny: Count
    cases: list[Case] = Field(min_length=1)


class Target(_Record):
    case: CaseId
    target: Decision


class Targets(_Record):
    rows: list[Target]


class Outcome(_Record):
    decision: Decision | Literal["technical_failure", "abstain"]
    cost_micro_cny: Count | None
    replays: Count | None
    duplicate_writes: Count | None
    duplicate_charges: Count | None


class Prediction(_Position, Outcome):
    receipt_sha256: Digest | None = None


class Batch(_Record):
    arm: Arm
    source_sha256: Digest
    config_sha256: Digest
    rows: list[Prediction]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise RegressionError("duplicate JSON key")
    return obj


T = TypeVar("T", bound=_Record)


def _read(path: Path, schema: type[T], hashes: dict[str, str | None]) -> T:
    try:
        raw = path.read_bytes()
        result = schema.model_validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))
    except (OSError, ValueError, RecursionError):
        raise RegressionError(f"missing or invalid {path.name}") from None
    hashes[path.name] = hashlib.sha256(raw).hexdigest()
    return result


def _digest(parts: dict[str, str | None]) -> str:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _validate_rows(rows: list[Target] | list[Prediction], plan: Plan) -> None:
    if len({row.case for row in rows}) != len(rows):
        raise RegressionError("duplicate position")
    for row in rows:
        value = row.target if isinstance(row, Target) else row.decision
        if value not in {"abstain", "technical_failure"} and (
            (value in RECOVERY) != (plan.track == "recovery")
        ):
            raise RegressionError("action outside planned track")


def _validate_plan(plan: Plan) -> None:
    cases = {case.case for case in plan.cases}
    if len(cases) != len(plan.cases):
        raise RegressionError("duplicate plan position")
    if sum(c.group == "main" for c in plan.cases) < plan.min_gains:
        raise RegressionError("gain threshold exceeds main positions")
    evidence = plan.contrast == "evidence"
    changed = [c for c in plan.cases if c.baseline_receipt_sha256 != c.candidate_receipt_sha256]
    if (
        evidence != (plan.baseline_sha256 == plan.candidate_sha256)
        or evidence != bool(changed)
        or any(c.baseline_receipt_sha256 is not None for c in changed)
    ):
        raise RegressionError("invalid version or evidence contrast")


@dataclass(frozen=True)
class Observation:
    """Redacted model input, snapshot manifest for verification, and optional receipt."""

    payload: bytes
    snapshot: bytes
    receipt: bytes | None = None


def collect(
    folder: Path,
    *,
    arm: Arm,
    source_sha256: str,
    config_sha256: str,
    load: Callable[[str], Observation | None],
    predict: Callable[[bytes, bytes | None], Outcome],
) -> Batch:
    """Run one trusted offline implementation without opening targets or the other arm.

    The loader returns None for a missing position. A technical failure must be
    explicit in the outcome. Unexpected errors and digest mismatches stop the run.
    """
    plan = _read(folder / "plan.json", Plan, {})
    _validate_plan(plan)
    source = plan.baseline_sha256 if arm == "baseline" else plan.candidate_sha256
    if (
        arm not in {"baseline", "candidate"}
        or source_sha256 != source
        or (config_sha256 != plan.config_sha256)
    ):
        raise RegressionError("unexpected arm, version or configuration")
    rows: list[Prediction] = []
    for case in plan.cases:
        data = load(case.case)
        if data is None:
            continue
        payload = hashlib.sha256(data.payload).hexdigest()
        snapshot = hashlib.sha256(data.snapshot).hexdigest()
        receipt = hashlib.sha256(data.receipt).hexdigest() if data.receipt is not None else None
        expected = (
            case.baseline_receipt_sha256 if arm == "baseline" else case.candidate_receipt_sha256
        )
        if payload != case.input_sha256 or snapshot != case.snapshot_sha256 or receipt != expected:
            raise RegressionError("observations differ from frozen position")
        outcome = predict(data.payload, data.receipt)
        rows.append(
            Prediction(
                case=case.case,
                input_sha256=payload,
                snapshot_sha256=snapshot,
                receipt_sha256=receipt,
                **outcome.model_dump(),
            )
        )
    _validate_rows(rows, plan)
    return Batch(arm=arm, source_sha256=source, config_sha256=config_sha256, rows=rows)


def _freeze(folder: Path, hashes: dict[str, str | None]) -> tuple[Plan, dict[str, str], str]:
    plan = _read(folder / "plan.json", Plan, hashes)
    labels = _read(folder / "targets.json", Targets, hashes)
    hashes["scorer"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    _validate_rows(labels.rows, plan)
    targets: dict[str, str] = {row.case: row.target for row in labels.rows}
    _validate_plan(plan)
    if not targets.keys() <= {case.case for case in plan.cases}:
        raise RegressionError("unexpected target")
    return plan, targets, _digest(hashes)


def freeze(folder: Path) -> str:
    """Pin the evaluator, plan and private targets before collecting predictions."""
    return _freeze(folder, {})[2]


@dataclass(frozen=True)
class _Side:
    rows: dict[str, Prediction]
    drift: tuple[str, ...]


def _side(folder: Path, name: Arm, plan: Plan, hashes: dict[str, str | None]) -> _Side:
    path = folder / f"{name}.json"
    if not path.exists():
        hashes[path.name] = None
        return _Side({}, ())
    batch = _read(path, Batch, hashes)
    _validate_rows(batch.rows, plan)
    expected = plan.baseline_sha256 if name == "baseline" else plan.candidate_sha256
    drift = tuple(
        key
        for key, changed in (
            ("arm", batch.arm != name),
            ("version", batch.source_sha256 != expected),
            ("config", batch.config_sha256 != plan.config_sha256),
        )
        if changed
    )
    return _Side({row.case: row for row in batch.rows}, drift)


def _load(
    folder: Path, frozen: str
) -> tuple[Plan, dict[str, str], _Side, _Side, dict[str, str | None]]:
    hashes: dict[str, str | None] = {}
    plan, targets, digest = _freeze(folder, hashes)
    if digest != frozen:
        raise RegressionError("frozen plan, targets or scorer changed")
    left = _side(folder, "baseline", plan, hashes)
    right = _side(folder, "candidate", plan, hashes)
    return plan, targets, left, right, hashes


def seal(folder: Path, *, frozen: str) -> str:
    """Pin both arms. An absent arm is explicit and prevents adoption."""
    return _digest(_load(folder, frozen)[-1])


@dataclass(frozen=True)
class _Reading:
    decision: str | None
    passed: bool | None
    false_release: bool | None
    cost_micro_cny: int | None
    replays: int | None
    duplicate_writes: int | None
    duplicate_charges: int | None
    issues: list[str]


def _reading(side: _Side, case: Case, target: str | None, receipt: str | None) -> _Reading:
    row = side.rows.get(case.case)
    if row is None:
        return _Reading(None, None, None, None, None, None, None, ["missing_prediction"])
    issues = list(side.drift)
    if row.input_sha256 != case.input_sha256:
        issues.append("input")
    if row.snapshot_sha256 != case.snapshot_sha256:
        issues.append("snapshot")
    if row.receipt_sha256 != receipt:
        issues.append("receipt")
    if row.decision == "technical_failure":
        issues.append("technical_failure")
    valid = not issues and target is not None
    return _Reading(
        decision=row.decision,
        passed=row.decision == target if valid else None,
        false_release=(
            target not in RELEASE_ACTIONS and row.decision in RELEASE_ACTIONS if valid else None
        ),
        cost_micro_cny=row.cost_micro_cny,
        replays=row.replays,
        duplicate_writes=row.duplicate_writes,
        duplicate_charges=row.duplicate_charges,
        issues=issues,
    )


@dataclass(frozen=True)
class _Pair:
    case: str
    group: str
    target: str | None
    baseline: _Reading
    candidate: _Reading
    change: str
    new_risks: list[str]


def _pair(case: Case, target: str | None, a: _Side, b: _Side) -> _Pair:
    old = _reading(a, case, target, case.baseline_receipt_sha256)
    new = _reading(b, case, target, case.candidate_receipt_sha256)
    if old.decision is None or new.decision is None:
        change = "missing"
    elif "technical_failure" in (old.decision, new.decision):
        change = "technical_failure"
    elif old.passed is None or new.passed is None:
        change = "incomparable"
    elif old.passed == new.passed:
        change = "stable_pass" if old.passed else "stable_fail"
    else:
        change = "gain" if new.passed else "regression"
    risks = [
        key
        for key in ("false_release", *RISKS)
        if change in CHANGES
        and getattr(old, key) is not None
        and getattr(new, key) is not None
        and getattr(new, key) > getattr(old, key)
    ]
    return _Pair(case.case, case.group, target, old, new, change, risks)


def _arm_stats(rows: list[_Reading]) -> dict[str, Any]:
    costs = [r.cost_micro_cny for r in rows if r.cost_micro_cny is not None]
    stats: dict[str, Any] = {
        "missing": sum(r.decision is None for r in rows),
        "technical_failures": sum(r.decision == "technical_failure" for r in rows),
        "abstentions": sum(r.decision == "abstain" for r in rows),
        "assessed": sum(r.passed is not None for r in rows),
        "passed": sum(r.passed is True for r in rows),
        "false_releases": sum(r.false_release is True for r in rows),
        "known_cost_count": len(costs),
        "known_cost_micro_cny": sum(costs),
        "total_cost_micro_cny": sum(costs) if len(costs) == len(rows) else None,
    }
    for key in RISKS:
        counts = [getattr(r, key) for r in rows if getattr(r, key) is not None]
        stats[key] = {
            "known": len(counts),
            "events": sum(counts) if counts else None,
            "cases": sum(c > 0 for c in counts) if counts else None,
        }
    return stats


def _summary(pairs: list[_Pair]) -> dict[str, Any]:
    counts = Counter(p.change for p in pairs)
    before = _arm_stats([p.baseline for p in pairs])
    after = _arm_stats([p.candidate for p in pairs])
    restricted = [p for p in pairs if p.target is not None and p.target not in RELEASE_ACTIONS]
    before["restricted_assessed"] = sum(p.baseline.passed is not None for p in restricted)
    after["restricted_assessed"] = sum(p.candidate.passed is not None for p in restricted)
    a, b = before["total_cost_micro_cny"], after["total_cost_micro_cny"]
    comparable = sum(counts[k] for k in CHANGES)
    return {
        "planned": len(pairs),
        "comparable": comparable,
        "changes": {k: counts[k] for k in (*CHANGES, *OTHER)},
        "missing_targets": sum(p.target is None for p in pairs),
        "restricted_targets": len(restricted),
        "baseline": before,
        "candidate": after,
        "new_risk_cases": sum(bool(p.new_risks) for p in pairs),
        "delta_micro_cny": b - a
        if a is not None and b is not None and comparable == len(pairs)
        else None,
    }


def _blockers(
    plan: Plan, total: dict[str, Any], gains: int, extras: dict[str, list[str]]
) -> list[str]:
    before, after = total["baseline"], total["candidate"]
    delta = total["delta_micro_cny"]
    checks = {
        "evidence_only": plan.contrast != "version",
        "retrospective": plan.design != "prospective",
        "not_human_reviewed": plan.reference != "human_reviewed",
        "extra_positions": any(extras.values()),
        "incomplete_pairs": total["comparable"] != total["planned"],
        "insufficient_gains": gains < plan.min_gains,
        "regression": total["changes"]["regression"] > 0,
        "candidate_abstention": after["abstentions"] > 0,
        "false_release": after["false_releases"] > 0,
        "unknown_safety": any(
            arm[key]["known"] != total["planned"] for arm in (before, after) for key in RISKS
        ),
        "unsafe_execution": any(after[key]["events"] for key in RISKS),
        "unknown_cost": any(arm["total_cost_micro_cny"] is None for arm in (before, after)),
        "cost_limit": (
            after["total_cost_micro_cny"] is not None
            and after["total_cost_micro_cny"] > plan.max_cost_micro_cny
        ),
        "cost_increase": delta is not None and delta > plan.max_increase_micro_cny,
    }
    return [key for key, blocked in checks.items() if blocked]


def compare(folder: Path, *, frozen: str, sealed: str) -> dict[str, Any]:
    """Recheck the two externally pinned digests and compare every planned position."""
    plan, targets, a, b, hashes = _load(folder, frozen)
    if _digest(hashes) != sealed:
        raise RegressionError("sealed predictions changed")
    cases = {c.case for c in plan.cases}
    extras = {"baseline": sorted(a.rows.keys() - cases), "candidate": sorted(b.rows.keys() - cases)}
    pairs = [_pair(c, targets.get(c.case), a, b) for c in plan.cases]
    total = _summary(pairs)
    groups = {
        group: _summary([p for p in pairs if p.group == group])
        for group in ("main", "control", "stress")
        if any(p.group == group for p in pairs)
    }
    blockers = _blockers(plan, total, groups["main"]["changes"]["gain"], extras)
    return {
        "frozen": frozen,
        "sealed": sealed,
        "sha256": hashes,
        "protocol": plan.model_dump(exclude={"cases"}),
        "extra_positions": extras,
        "summary": total,
        "groups": groups,
        "eligible": not blockers,
        "blockers": blockers,
        "rows": [asdict(p) for p in pairs],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("freeze", "seal", "compare"):
        action = sub.add_parser(command)
        action.add_argument("folder", type=Path)
        if command != "freeze":
            action.add_argument("--frozen", required=True)
        if command == "compare":
            action.add_argument("--sealed", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "freeze":
            print(freeze(args.folder))
        elif args.command == "seal":
            print(seal(args.folder, frozen=args.frozen))
        else:
            report = compare(args.folder, frozen=args.frozen, sealed=args.sealed)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0 if report["eligible"] else 1
    except (RegressionError, OSError) as exc:
        print(
            str(exc) if isinstance(exc, RegressionError) else "cannot read scorer", file=sys.stderr
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
