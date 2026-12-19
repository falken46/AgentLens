"""Label-free runner for Business Evaluation Schemes R (Rules), L (Direct LLM), and H (Hybrid).

Strictly zero evaluation/label imports. Reads ONLY data/business_eval/inputs/.
"""

import argparse
import json
import os
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from agentlens.adapters.business_eval import (
    BusinessEvalInput,
    BusinessPrediction,
    Scheme,
    load_business_inputs,
    write_business_predictions_jsonl,
)
from agentlens.adapters.jaffle import build_orders_memory_db
from agentlens.claims.extractor import StructuredInvoker, extract_claims
from agentlens.contracts import Decision
from agentlens.llm.accounting import CostTracker
from agentlens.llm.client import LangChainStructuredClient, LLMConfig
from agentlens.metrics.registry import METRICS
from agentlens.service import verify

DIRECT_LLM_PROMPT_VERSION = "biz-direct-L-v1"


class _DirectJudgeResponse(BaseModel):
    decision: Decision
    rationale: str = Field(min_length=1)


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _sql_conn_for(item: BusinessEvalInput) -> sqlite3.Connection | None:
    if item.target_week is None or item.sample.snapshot.current is None:
        return None
    week_map: dict[int, tuple[int, ...]] = {item.target_week: item.sample.snapshot.current}
    if item.sample.snapshot.prior is not None:
        week_map[item.target_week - 1] = item.sample.snapshot.prior
    return build_orders_memory_db(week_map)


def run_scheme_r(item: BusinessEvalInput) -> BusinessPrediction:
    """Scheme R: deterministic rules + Decimal recomputation + SQL mutation matrix (0 LLM calls)."""
    start = time.perf_counter()
    conn = _sql_conn_for(item)
    try:
        record = verify(item.sample, METRICS, sql_conn=conn, target_week=item.target_week)
        latency_ms = int((time.perf_counter() - start) * 1000)
        return BusinessPrediction(
            sample_id=item.sample_id,
            scheme="R",
            state="COMPLETED",
            decision=record.verdict.decision,
            latency_ms=latency_ms,
        )
    except Exception as exc:
        latency_ms = int((time.perf_counter() - start) * 1000)
        return BusinessPrediction(
            sample_id=item.sample_id,
            scheme="R",
            state="FAILED",
            decision=None,
            latency_ms=latency_ms,
            failure_stage="rule",
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if conn is not None:
            conn.close()


def _format_direct_prompts(item: BusinessEvalInput) -> tuple[str, str]:
    specs = "\n".join(
        f"- {m.spec.metric_id}: entity={m.spec.entity}, fields={m.spec.fields}, "
        f"expected_method={m.spec.method}"
        for m in METRICS.values()
    )
    sqls = [
        f"Step {s.index}: {s.sql}"
        for s in (item.sample.trace.steps if item.sample.trace else ())
        if s.sql
    ]
    evidence_lines = [
        f"- {e.evidence_id}: {e.summary}"
        for e in (item.sample.trace.evidence if item.sample.trace else ())
    ]
    system_prompt = (
        "你是数据分析报告审核员（直接模型对照组 L）。\n"
        "请根据问题、报告原文、可见工具 SQL、证据和只读数据快照，直接给出报告级判定：\n"
        "- PASS：口径明确、数字与 SQL 语义一致且建议有证据支撑；\n"
        "- BLOCK：与可信证据明确冲突或 SQL 聚合口径错误（如联表 COUNT(*) 膨胀或漏计）；\n"
        "- REVIEW：缺数据、零基数环比未定义、口径歧义（如缺支付状态）或建议缺证据。\n\n"
        f"指标定义：\n{specs}"
    )
    user_prompt = (
        f"问题：{item.question}\n"
        f"可用列：{', '.join(item.available_columns)}\n"
        f"报告原文：{item.sample.report}\n"
        f"只读快照：{item.sample.snapshot.model_dump_json()}\n"
        f"可见 SQL：\n{chr(10).join(sqls) or '(无)'}\n"
        f"可见补充证据：\n{chr(10).join(evidence_lines) or '(无)'}"
    )
    return system_prompt, user_prompt


def run_scheme_l(
    item: BusinessEvalInput,
    invoker: StructuredInvoker,
    *,
    tracker: CostTracker | None = None,
) -> BusinessPrediction:
    """Scheme L: direct LLM verdict without deterministic recomputation or SQL mutations."""
    start = time.perf_counter()
    before_cost = tracker.total_cost_usd if tracker else 0
    before_calls = tracker.total_calls if tracker else 0
    sys_prompt, usr_prompt = _format_direct_prompts(item)
    try:
        result = invoker.invoke_structured(
            purpose="biz_direct_judge_L",
            prompt_version=DIRECT_LLM_PROMPT_VERSION,
            system_prompt=sys_prompt,
            user_prompt=usr_prompt,
            schema=_DirectJudgeResponse,
        )
        latency_ms = int((time.perf_counter() - start) * 1000)
        delta_cost = str((tracker.total_cost_usd - before_cost) if tracker else "0.000000")
        retries = (
            tracker.records[-1].retry_count if tracker and tracker.total_calls > before_calls else 0
        )
        if result.parsed is None:
            return BusinessPrediction(
                sample_id=item.sample_id,
                scheme="L",
                state="FAILED",
                decision=None,
                latency_ms=latency_ms,
                cost_usd=delta_cost,
                retry_count=retries,
                failure_stage="judge",
                error="direct_judge_parse_failed",
            )
        return BusinessPrediction(
            sample_id=item.sample_id,
            scheme="L",
            state="COMPLETED",
            decision=result.parsed.decision,
            latency_ms=latency_ms,
            cost_usd=delta_cost,
            retry_count=retries,
        )
    except Exception as exc:
        latency_ms = int((time.perf_counter() - start) * 1000)
        delta_cost = str((tracker.total_cost_usd - before_cost) if tracker else "0.000000")
        return BusinessPrediction(
            sample_id=item.sample_id,
            scheme="L",
            state="FAILED",
            decision=None,
            latency_ms=latency_ms,
            cost_usd=delta_cost,
            timed_out="timeout" in str(exc).lower(),
            failure_stage="judge",
            error=f"{type(exc).__name__}: {exc}",
        )


def run_scheme_h(
    item: BusinessEvalInput,
    invoker: StructuredInvoker,
    *,
    tracker: CostTracker | None = None,
) -> BusinessPrediction:
    """Scheme H (AgentLens Hybrid): M2 LLM extraction + ambiguity guard -> M3/M4 rules + SQL -> M5."""
    start = time.perf_counter()
    before_cost = tracker.total_cost_usd if tracker else 0
    before_calls = tracker.total_calls if tracker else 0
    conn = _sql_conn_for(item)
    try:
        outcome = extract_claims(
            sample_id=item.sample_id,
            question=item.question,
            report=item.sample.report,
            snapshot=item.sample.snapshot,
            registry=METRICS,
            invoker=invoker,
            trace=item.sample.trace,
            available_columns=item.available_columns,
        )
        # Preserve trace SQL step binding if the extractor omitted method_step on a 1-SQL trace.
        sample = outcome.sample
        if item.sample.trace is not None:
            sql_steps = [s.index for s in item.sample.trace.steps if s.sql]
            if len(sql_steps) == 1:
                updated_claims = tuple(
                    c.model_copy(update={"method_step": sql_steps[0]})
                    if c.claim_type != "advice" and c.method_step is None
                    else c
                    for c in sample.claims
                )
                sample = sample.model_copy(update={"claims": updated_claims})

        record = verify(sample, METRICS, sql_conn=conn, target_week=item.target_week)
        latency_ms = int((time.perf_counter() - start) * 1000)
        delta_cost = str((tracker.total_cost_usd - before_cost) if tracker else "0.000000")
        retries = (
            tracker.records[-1].retry_count if tracker and tracker.total_calls > before_calls else 0
        )
        return BusinessPrediction(
            sample_id=item.sample_id,
            scheme="H",
            state="COMPLETED",
            decision=record.verdict.decision,
            latency_ms=latency_ms,
            cost_usd=delta_cost,
            retry_count=retries,
        )
    except Exception as exc:
        latency_ms = int((time.perf_counter() - start) * 1000)
        delta_cost = str((tracker.total_cost_usd - before_cost) if tracker else "0.000000")
        stage: Literal["extract", "rule", "runtime"] = (
            "rule" if isinstance(exc, ValueError) else "extract"
        )
        return BusinessPrediction(
            sample_id=item.sample_id,
            scheme="H",
            state="FAILED",
            decision=None,
            latency_ms=latency_ms,
            cost_usd=delta_cost,
            timed_out="timeout" in str(exc).lower(),
            failure_stage=stage,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if conn is not None:
            conn.close()


def run_business_scheme_batch(
    inputs: Sequence[BusinessEvalInput],
    *,
    scheme: Scheme,
    invoker: StructuredInvoker | None = None,
    tracker: CostTracker | None = None,
) -> tuple[BusinessPrediction, ...]:
    if scheme == "R":
        return tuple(run_scheme_r(item) for item in inputs)
    if invoker is None:
        raise ValueError(f"Scheme {scheme} requires a StructuredInvoker")
    if scheme == "L":
        return tuple(run_scheme_l(item, invoker, tracker=tracker) for item in inputs)
    return tuple(run_scheme_h(item, invoker, tracker=tracker) for item in inputs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run label-free business scheme R, L, or H")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--scheme", choices=("R", "L", "H"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    inputs = load_business_inputs(args.input)
    tracker: CostTracker | None = None
    client: LangChainStructuredClient | None = None
    if args.scheme in ("L", "H"):
        _load_dotenv(Path(".env"))
        cfg = LLMConfig.from_env()
        tracker = CostTracker(max_cost_usd=cfg.max_cost_usd)
        client = LangChainStructuredClient(cfg, tracker=tracker)

    preds = run_business_scheme_batch(inputs, scheme=args.scheme, invoker=client, tracker=tracker)
    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    pred_path = write_business_predictions_jsonl(
        preds, out_dir / f"predictions_{args.scheme}.jsonl"
    )
    meta = {
        "scheme": args.scheme,
        "input": str(args.input),
        "samples": len(preds),
        "total_calls": tracker.total_calls if tracker else 0,
        "total_cost_usd": str(tracker.total_cost_usd) if tracker else "0.000000",
    }
    (out_dir / f"meta_{args.scheme}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Wrote {len(preds)} predictions to {pred_path} (calls={meta['total_calls']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
