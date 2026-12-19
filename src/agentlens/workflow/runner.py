"""Standalone process entrypoint for cross-process LangGraph pause/resume (T07)."""

import argparse
import json
import sqlite3
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from agentlens.workflow.graph import WorkflowDependencies, build_verification_graph


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run or resume a persistent AgentLens workflow")
    parser.add_argument("action", choices=("start", "resume"))
    parser.add_argument("--checkpoint-db", type=Path, required=True)
    parser.add_argument("--business-db", type=Path, required=True)
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--sample-file", type=Path)
    parser.add_argument("--reviewer")
    parser.add_argument("--review-action")
    parser.add_argument("--rationale")
    args = parser.parse_args(argv)

    args.checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(args.checkpoint_db), check_same_thread=False)
    try:
        saver = SqliteSaver(conn)
        saver.setup()
        deps = WorkflowDependencies(business_db=args.business_db, require_human_review=True)
        app = build_verification_graph(deps, checkpointer=saver)
        config = {"configurable": {"thread_id": args.thread_id}}

        if args.action == "start":
            if args.sample_file is None:
                raise ValueError("--sample-file is required for start")
            sample_json = args.sample_file.read_text(encoding="utf-8")
            result = app.invoke(
                {"sample_json": sample_json, "thread_id": args.thread_id},
                config=config,
            )
        else:
            payload = {
                "reviewer": args.reviewer or "",
                "action": args.review_action or "",
                "rationale": args.rationale or "",
            }
            result = app.invoke(Command(resume=payload), config=config)

        interrupted = "__interrupt__" in result
        output = {
            "interrupted": interrupted,
            "decision": result.get("decision"),
            "run_id": result.get("run_id"),
            "inserted": result.get("inserted"),
            "committed": result.get("committed", False),
        }
        print(json.dumps(output, ensure_ascii=False))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
