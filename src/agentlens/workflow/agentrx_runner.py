"""Label-free CLI runner for live AgentRx A/B inference (strictly zero evaluation imports)."""

import argparse
import json
import os
from pathlib import Path

from agentlens.adapters.agentrx import AgentRxTrajectory, load_agentrx_trajectory
from agentlens.diagnosis.pipeline import build_debug_short_trajectories, run_ab_batch
from agentlens.llm.accounting import CostTracker
from agentlens.llm.client import LangChainStructuredClient, LLMConfig


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _load_split_trajectories(
    split: str, dataset_dir: Path, split_dir: Path
) -> tuple[AgentRxTrajectory, ...]:
    if split == "debug":
        return build_debug_short_trajectories()
    filename = "pilot-6.txt" if split == "pilot" else "holdout-38.txt"
    id_file = split_dir / filename
    if not id_file.exists():
        raise FileNotFoundError(f"Missing split file: {id_file}")
    ids = [
        line.strip() for line in id_file.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    return tuple(load_agentrx_trajectory(dataset_dir, tid) for tid in ids)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run label-free AgentRx A/B inference and save frozen JSONL predictions"
    )
    parser.add_argument("--split", choices=("debug", "pilot", "holdout"), required=True)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--dataset-dir", type=Path, default=Path("AgentRx-src/data/magentic_dataset")
    )
    parser.add_argument("--split-dir", type=Path, default=Path("data/agentrx/split-v1"))
    args = parser.parse_args(argv)

    _load_dotenv(Path(".env"))
    config = LLMConfig.from_env()
    tracker = CostTracker(max_cost_usd=config.max_cost_usd)
    client = LangChainStructuredClient(config, tracker=tracker)

    trajectories = _load_split_trajectories(args.split, args.dataset_dir, args.split_dir)
    out_dir: Path = args.out
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"Output directory is non-empty: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    for round_idx in range(1, args.rounds + 1):
        run_ab_batch(
            trajectories,
            client,
            trial_round=round_idx,
            out_dir=out_dir,
            shuffle_seed=42 + round_idx,
        )

    cost_report = {
        "split": args.split,
        "trajectories": len(trajectories),
        "rounds": args.rounds,
        "model": config.model,
        "base_url": config.base_url,
        "structured_method": config.structured_method,
        "total_calls": tracker.total_calls,
        "total_input_tokens": tracker.total_input_tokens,
        "total_output_tokens": tracker.total_output_tokens,
        "total_estimated_cost_usd": str(tracker.total_cost_usd),
        "calls": [r.model_dump(mode="json") for r in tracker.records],
    }
    (out_dir / "cost_report.json").write_text(
        json.dumps(cost_report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"Completed split={args.split} ({len(trajectories)} trajectories x {args.rounds} rounds) | "
        f"calls={tracker.total_calls} tokens={tracker.total_input_tokens}/"
        f"{tracker.total_output_tokens} est_cost=${tracker.total_cost_usd}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
