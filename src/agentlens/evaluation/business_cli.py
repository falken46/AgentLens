"""M6 offline CLI for materializing the 30-report benchmark and scoring R / L / H predictions."""

import argparse
import json
from pathlib import Path

from pydantic import TypeAdapter

from agentlens.evaluation.business_benchmark import BusinessLabel, write_business_benchmark_files
from agentlens.evaluation.business_scorer import (
    Scheme,
    load_business_predictions_jsonl,
    score_business_scheme,
)

_LABEL_BATCH = TypeAdapter(tuple[BusinessLabel, ...])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M6 business benchmark builder and R/L/H scorer")
    sub = parser.add_subparsers(dest="command", required=True)

    build_p = sub.add_parser(
        "build", help="Materialize inputs/ and labels/ under data/business_eval"
    )
    build_p.add_argument("--out", type=Path, default=Path("data/business_eval"))

    score_p = sub.add_parser("score", help="Score frozen predictions_{R,L,H}.jsonl against labels")
    score_p.add_argument("exp_dir", type=Path)
    score_p.add_argument("--labels", type=Path, required=True)
    score_p.add_argument("--split", default="holdout")

    args = parser.parse_args(argv)
    if args.command == "build":
        write_business_benchmark_files(args.out)
        print(f"Materialized 10-question / 30-report benchmark in {args.out}")
        return 0

    labels = _LABEL_BATCH.validate_json(args.labels.read_text(encoding="utf-8-sig"), strict=True)
    reports = {}
    for scheme in ("R", "L", "H"):
        pred_file = args.exp_dir / f"predictions_{scheme}.jsonl"
        if not pred_file.exists():
            continue
        typed_scheme: Scheme = scheme
        preds = load_business_predictions_jsonl(pred_file)
        report = score_business_scheme(preds, labels, scheme=typed_scheme, split=args.split)
        reports[scheme] = report.model_dump(mode="json")

    if not reports:
        raise FileNotFoundError(f"No predictions_{{R,L,H}}.jsonl found in {args.exp_dir}")

    (args.exp_dir / "business_score_report.json").write_text(
        json.dumps(reports, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(reports, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
