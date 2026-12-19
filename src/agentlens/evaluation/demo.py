"""90-second offline interview demo showcasing AgentLens end-to-end capabilities."""

import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from agentlens.adapters.fin_adapter import build_reconstructed_fin_t04_events, parse_fin_events
from agentlens.adapters.jaffle import build_jaffle_db, snapshot_from_db
from agentlens.adapters.structured import load_samples
from agentlens.contracts import Claim, Evidence, Sample, Step, Trace
from agentlens.evaluation.diff import compare, rejudge
from agentlens.evaluation.mutation_ablation import run_mutation_ablation
from agentlens.service import ReplayPatch, replay, verify
from agentlens.storage import save_run

_BUGGY_SQL = (
    "SELECT COUNT(*) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_GOOD_ORDERS_SQL = (
    "SELECT COUNT(DISTINCT o.order_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_GOOD_PAYMENTS_SQL = (
    "SELECT COUNT(p.payment_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)


def run_demo(*, as_json: bool = False) -> str:
    """Execute the 5-act 90-second offline walkthrough and return formatted output."""
    conn = build_jaffle_db()
    try:
        snap = snapshot_from_db(conn, prior_week=12, current_week=13)

        # Act 1: T01 (orders 10->9 BLOCK) vs T02 (payments 10->9 PASS) vs T01b (hidden LEFT JOIN)
        t01_sample = Sample(
            sample_id="T01",
            report="下单量从 10 单降至 9 单，环比下降 10%。建议追加广告投放。",
            claims=(
                Claim(
                    claim_id="numbers",
                    text="下单量从 10 单降至 9 单，环比下降 10%。",
                    span=(0, 25),
                    metric_id="orders",
                    reported={
                        "prior": Decimal("10"),
                        "current": Decimal("9"),
                        "pct": Decimal("-10"),
                    },
                    method_step=2,
                ),
                Claim(
                    claim_id="advice",
                    text="建议追加广告投放。",
                    span=(25, 34),
                    claim_type="advice",
                ),
            ),
            snapshot=snap,
            trace=Trace(
                trace_id="demo-t01",
                steps=(
                    Step(index=1, source_ids=("e1",), actor="planner"),
                    Step(index=2, source_ids=("e2",), actor="sql_tool", sql=_BUGGY_SQL),
                ),
            ),
        )
        t01_rec = verify(t01_sample, sql_conn=conn, target_week=13)

        t02_sample = Sample(
            sample_id="T02",
            report="支付明细从 10 笔降至 9 笔，环比下降 10%。",
            claims=(
                Claim(
                    claim_id="numbers",
                    text="支付明细从 10 笔降至 9 笔，环比下降 10%。",
                    span=(0, 26),
                    metric_id="payments",
                    reported={
                        "prior": Decimal("10"),
                        "current": Decimal("9"),
                        "pct": Decimal("-10"),
                    },
                    method_step=2,
                ),
            ),
            snapshot=snap,
            trace=Trace(
                trace_id="demo-t02",
                steps=(
                    Step(index=1, source_ids=("e1",), actor="planner"),
                    Step(index=2, source_ids=("e2",), actor="sql_tool", sql=_GOOD_PAYMENTS_SQL),
                ),
            ),
        )
        t02_rec = verify(t02_sample, sql_conn=conn, target_week=13)

        t01b_sample = t02_sample.model_copy(
            update={
                "sample_id": "T01b",
                "trace": Trace(
                    trace_id="demo-t01b",
                    steps=(
                        Step(index=1, source_ids=("e1",), actor="planner"),
                        Step(index=2, source_ids=("e2",), actor="sql_tool", sql=_BUGGY_SQL),
                    ),
                ),
            }
        )
        t01b_rec = verify(t01b_sample, sql_conn=conn, target_week=13)

        # Act 2: T06a -> T06b -> T06c -> T06d four-state controlled replay
        sample_b, rec_b = replay(
            t01_sample,
            ReplayPatch(claim_id="numbers", step_index=2, sql=_GOOD_ORDERS_SQL),
            sql_conn=conn,
            target_week=13,
        )
        sample_c, rec_c = replay(
            sample_b,
            ReplayPatch(
                claim_id="numbers",
                report="下单量从 8 单到 8 单，环比 0%。建议追加广告投放。",
                claim_text="下单量从 8 单到 8 单，环比 0%。",
                claim_span=(0, 20),
                reported={
                    "prior": Decimal("8"),
                    "current": Decimal("8"),
                    "pct": Decimal("0"),
                },
            ),
            sql_conn=conn,
            target_week=13,
        )
        _, rec_d = replay(
            sample_c,
            ReplayPatch(
                claim_id="advice",
                attach_evidence=(
                    Evidence(
                        evidence_id="ad_roi_w13",
                        source="experiment",
                        version="v1",
                        locator="ab/w13",
                        summary="Verified positive marginal ROI",
                        content_hash="sha256:demo",
                    ),
                ),
                bind_evidence_ids=("ad_roi_w13",),
            ),
            sql_conn=conn,
            target_week=13,
        )

        # Act 3: Fin derived financial verification (T04)
        fin_ingested = parse_fin_events(build_reconstructed_fin_t04_events())
        fin_report = "营收增加 235.84 亿元，增长 15.66%，加权 ROE 提升 1.83 个百分点。"
        fin_rec = verify(
            Sample(
                sample_id="T04",
                report=fin_report,
                claims=(
                    Claim(
                        claim_id="numbers",
                        text=fin_report,
                        span=(0, len(fin_report)),
                        claim_type="derived",
                        metric_id="financial",
                        reported={
                            "delta": Decimal("235.84"),
                            "growth": Decimal("15.66"),
                            "roe_pp": Decimal("1.83"),
                        },
                        method="derive_financial",
                        evidence_ids=("fin-seq-21", "fin-seq-24"),
                    ),
                ),
                snapshot=fin_ingested.snapshot,
                trace=fin_ingested.trace,
            )
        )

        # Act 4: Offline zero-LLM policy diff across 12 structured reports
        examples_path = Path(__file__).parents[3] / "examples" / "reports.json"
        diff_changed: list[str] = []
        if examples_path.exists():
            with TemporaryDirectory() as tmp:
                base_dir = Path(tmp)
                recs = tuple(verify(s) for s in load_samples(examples_path))
                cur_batch = save_run(recs, base_dir / "current")
                sim_recs = rejudge(cur_batch, simulate_missing_first=True)
                sim_batch = save_run(
                    sim_recs, base_dir / "simulated", parent=cur_batch, simulate_missing_first=True
                )
                changes = compare(sim_batch, cur_batch)
                diff_changed = [c.sample_id for c in changes if c.status == "changed"]

        # Act 5: Live SQL mutation operator ablation
        ablation = run_mutation_ablation()
    finally:
        conn.close()

    summary = {
        "act1_grain_and_hidden_sql": {
            "T01_orders_10_to_9": t01_rec.verdict.decision,
            "T02_payments_10_to_9_valid_sql": t02_rec.verdict.decision,
            "T01b_payments_10_to_9_left_join_count_star": t01b_rec.verdict.decision,
        },
        "act2_t06_four_state_replay": {
            "T06a_broken": t01_rec.verdict.model_dump(),
            "T06b_sql_fixed_stale_text": rec_b.verdict.model_dump(),
            "T06c_numbers_fixed_unsupported_advice": rec_c.verdict.model_dump(),
            "T06d_advice_evidence_verified": rec_d.verdict.model_dump(),
        },
        "act3_fin_derived_no_false_block": {
            "T04_decision": fin_rec.verdict.decision,
            "unmatched_in_raw_trace": list(fin_ingested.unmatched_numbers),
        },
        "act4_offline_policy_diff": {
            "changed_samples": diff_changed,
            "llm_calls": 0,
        },
        "act5_sql_mutation_ablation": [row.model_dump() for row in ablation],
    }

    if as_json:
        return json.dumps(summary, ensure_ascii=False, indent=2)

    lines = [
        "=== AgentLens 90-Second Offline Walkthrough (llm_calls=0) ===",
        "",
        "[1] 同一组 10 -> 9 (-10%)：粒度核验 + 隐蔽 SQL 语义证伪",
        f"    T01  下单量 (LEFT JOIN COUNT(*))         -> {t01_rec.verdict.decision} (真实下单量 8->8, M-A 捕获联表膨胀)",
        f"    T02  支付明细 (COUNT(payment_id))        -> {t02_rec.verdict.decision} (口径一致且通过 M-A/M-B/M-C)",
        f"    T01b 支付明细 (LEFT JOIN COUNT(*), 巧对) -> {t01b_rec.verdict.decision} (数字碰巧算对，仍被 M-B 空支付订单打穿)",
        "",
        "[2] T06 四态单因素受控回放（父运行只读）",
        f"    T06a 原始错报              -> {t01_rec.verdict.decision}  claims={t01_rec.verdict.claims}",
        f"    T06b 仅修 SQL 保留旧文案   -> {rec_b.verdict.decision}  claims={rec_b.verdict.claims}",
        f"    T06c 修 SQL+重算数字留建议 -> {rec_c.verdict.decision}  claims={rec_c.verdict.claims}",
        f"    T06d 补齐并核验建议证据    -> {rec_d.verdict.decision}  claims={rec_d.verdict.claims}",
        "",
        "[3] Fin 财报派生复算防误拦（T04）",
        f"    原文未直接匹配 3 项 {list(fin_ingested.unmatched_numbers)} -> Decimal 独立复算 -> {fin_rec.verdict.decision}",
        "",
        "[4] 离线版本 Diff（模拟旧策略 -> 当前策略，0 次模型调用）",
        f"    受影响样本: {diff_changed} (均为含 VIOL+UNKNOWN 的样本由 REVIEW 纠正为 BLOCK)",
        "",
        "[5] SQL 语义变异算子消融实测（42 隐蔽错法 + 12 合法对照）",
    ]
    for row in ablation:
        lines.append(
            f"    {row.strategy:22} hidden_kill={row.hidden_bug_detected}/{row.hidden_bug_total} "
            f"({row.hidden_kill_rate * 100:5.1f}%)  FPR={row.false_positives}/{row.valid_total}  "
            f"avg={row.mean_latency_ms:.2f}ms"
        )
    return "\n".join(lines)
