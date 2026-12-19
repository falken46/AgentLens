"""M6 offline scoring CLI for frozen AgentRx JSONL predictions (zero LLM calls)."""

import argparse
import json
from pathlib import Path

from agentlens.adapters.agentrx import load_agentrx_trajectory
from agentlens.evaluation.agentrx_labels import load_magentic_ground_truth
from agentlens.evaluation.agentrx_scorer import (
    compare_ab_round,
    load_predictions_jsonl,
    summarize_multi_round,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline M6 paired scoring for AgentRx predictions against isolated labels"
    )
    parser.add_argument("exp_dir", type=Path)
    parser.add_argument("--split-file", type=Path)
    parser.add_argument(
        "--ground-truth",
        type=Path,
        default=Path("AgentRx-src/data/ground_truth/magentic_one_ground_truth.json"),
    )
    parser.add_argument(
        "--dataset-dir", type=Path, default=Path("AgentRx-src/data/magentic_dataset")
    )
    args = parser.parse_args(argv)

    exp_dir: Path = args.exp_dir
    labels_all = load_magentic_ground_truth(args.ground_truth, verify_sha256=True)
    split_ids: set[str] | None = None
    if args.split_file is not None:
        split_ids = {
            line.strip()
            for line in args.split_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    labels = tuple(
        item for item in labels_all if split_ids is None or item.trajectory_id in split_ids
    )
    lengths_by_id = {
        item.trajectory_id: len(
            load_agentrx_trajectory(args.dataset_dir, item.trajectory_id).trace.steps
        )
        for item in labels
    }

    round_files_a = sorted(exp_dir.glob("group_A_round_*.jsonl"))
    if not round_files_a:
        raise FileNotFoundError(f"No group_A_round_*.jsonl found in {exp_dir}")

    comparisons = []
    for path_a in round_files_a:
        round_num = int(path_a.stem.rsplit("_", 1)[1])
        path_b = exp_dir / f"group_B_round_{round_num}.jsonl"
        preds_a = load_predictions_jsonl(path_a)
        preds_b = load_predictions_jsonl(path_b)
        comparisons.append(
            compare_ab_round(
                preds_a,
                preds_b,
                labels,
                trial_round=round_num,
                lengths_by_id=lengths_by_id,
            )
        )

    summary = summarize_multi_round(comparisons)
    report = {
        "summary": summary.model_dump(mode="json"),
        "rounds": [c.model_dump(mode="json") for c in comparisons],
    }
    (exp_dir / "score_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
