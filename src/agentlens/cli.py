"""Thin terminal and JSON views over the same application functions."""

import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError

from agentlens.adapters.structured import load_samples
from agentlens.contracts import Finding
from agentlens.evaluation.demo import run_demo
from agentlens.evaluation.diff import Change, compare, rejudge
from agentlens.service import verify
from agentlens.storage import Batch, load_run, save_run


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentlens", description="Offline data report verification"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("verify", help="Verify a JSON batch and freeze its evidence")
    check.add_argument("input", type=Path)
    replay = commands.add_parser("rejudge", help="Apply policy to frozen checks only")
    replay.add_argument("run", type=Path)
    replay.add_argument(
        "--simulate-missing-first",
        action="store_true",
        help="Simulate the Appendix C counterfactual for comparison only",
    )
    for sub in (check, replay):
        sub.add_argument("--out", type=Path, help="New output directory (default: runs/<run_id>)")
    diff = commands.add_parser("diff", help="Compare two frozen batches by stable keys")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    demo = commands.add_parser("demo", help="Run the 90-second offline interview walkthrough")
    for sub in (check, replay, diff, demo):
        sub.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    return parser


def _detail(row: Finding) -> str:
    observed = row.observed if row.observed is not None else "?"
    expected = row.expected if row.expected is not None else "?"
    step = f" step={row.step}" if row.step else ""
    reason = f" {row.reason}" if row.reason else ""
    return (
        f"    {row.claim_id}.{row.check_id} {row.status} "
        f"observed={observed} expected={expected}{step}{reason}"
    )


def _show_run(batch: Batch, out: Path | None, as_json: bool) -> None:
    if as_json:
        print(batch.model_dump_json(indent=2))
        return
    path = out or Path("runs") / batch.manifest.run_id
    print(f"{batch.manifest.policy_version} | llm_calls={batch.manifest.llm_calls} | {path}")
    for record in batch.records:
        print(f"{record.sample_id:8} {record.verdict.decision}")
        for row in record.findings:
            if row.status in {"VIOL", "UNKNOWN"} and row.lifecycle == "active":
                print(_detail(row))


def _show_diff(rows: tuple[Change, ...], as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                {"llm_calls": 0, "changes": [r.model_dump() for r in rows]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    for row in rows:
        if row.status == "incomparable":
            print(f"{row.sample_id:8} incomparable ({row.reason})")
        elif row.status == "changed":
            print(f"{row.sample_id:8} {row.before} -> {row.after} [{row.module}]")
            for finding in row.evidence:
                print(_detail(finding))
    summary = "  ".join(
        f"{state}={sum(r.status == state for r in rows)}"
        for state in ("changed", "unchanged", "incomparable")
    )
    print(f"{summary}  llm_calls=0")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "demo":
            print(run_demo(as_json=args.json))
            return 0
        if args.command == "diff":
            _show_diff(compare(load_run(args.before), load_run(args.after)), args.json)
            return 0
        if args.command == "verify":
            records = tuple(verify(s) for s in load_samples(args.input))
            batch = save_run(records, args.out)
        else:
            parent = load_run(args.run)
            simulate = args.simulate_missing_first
            records = rejudge(parent, simulate_missing_first=simulate)
            batch = save_run(records, args.out, parent=parent, simulate_missing_first=simulate)
        _show_run(batch, args.out, args.json)
        return 0
    except (OSError, ValueError, ArithmeticError) as exc:
        message = str(exc)
        if isinstance(exc, ValidationError):
            message = str(exc.errors(include_input=False, include_context=False, include_url=False))
        status = "incomparable" if args.command == "diff" else "failed"
        if args.json:
            print(
                json.dumps(
                    {"state": "FAILED", "status": status, "decision": None, "error": message},
                    ensure_ascii=False,
                )
            )
        else:
            print(f"{status}: {message}", file=sys.stderr)
        return 2
