"""M6: 10-question / 30-report business benchmark builder (6 dev / 4 holdout, template-grouped).

Physically writes inputs/ (label-free, model-visible) and labels/ (M6-only) to separate folders.
None of T01-T06 are reused in the holdout blind set.
"""

import json
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Literal

from agentlens.adapters.business_eval import BusinessEvalInput
from agentlens.contracts import (
    Claim,
    Contract,
    Decision,
    Evidence,
    Id,
    Sample,
    Snapshot,
    Step,
    Trace,
)

_GOOD_ORDERS = (
    "SELECT COUNT(DISTINCT o.order_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_BUGGY_COUNT_STAR = (
    "SELECT COUNT(*) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_GOOD_PAYMENTS = (
    "SELECT COUNT(p.payment_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_GOOD_WITH_PAYMENT = (
    "SELECT COUNT(DISTINCT p.order_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_BUGGY_INNER_ORDERS = (
    "SELECT COUNT(DISTINCT o.order_id) FROM orders o "
    "INNER JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)


class BusinessLabel(Contract):
    """Isolated ground-truth label for M6 scoring only."""

    sample_id: Id
    question_id: Id
    template_id: Id
    split: Literal["dev", "holdout"]
    variant: Literal["correct", "error", "missing_evidence"]
    expected_decision: Decision
    source_kind: Literal["synthetic_injected", "native_model"] = "synthetic_injected"
    rationale: str


def _dec_map(raw: Mapping[str, str | None]) -> dict[str, Decimal | None]:
    return {k: (Decimal(v) if v is not None else None) for k, v in raw.items()}


def _sql_trace(trace_id: str, sql: str, evidence: tuple[Evidence, ...] = ()) -> Trace:
    return Trace(
        trace_id=trace_id,
        steps=(
            Step(index=1, source_ids=("evt-1",), actor="planner"),
            Step(index=2, source_ids=("evt-2",), actor="sql_tool", tool="run_sql", sql=sql),
        ),
        evidence=evidence,
    )


def _make_pair(
    *,
    qid: str,
    template: str,
    split: Literal["dev", "holdout"],
    variant: Literal["correct", "error", "missing_evidence"],
    expected: Decision,
    question: str,
    num_text: str,
    metric_id: str | None,
    reported: Mapping[str, str | None],
    snapshot: Snapshot,
    rationale: str,
    claim_type: Literal["numeric", "derived"] = "numeric",
    method: str | None = None,
    sql: str | None = None,
    target_week: int | None = None,
    advice_text: str | None = None,
    advice_evidence: tuple[Evidence, ...] = (),
    bind_advice_ids: tuple[str, ...] = (),
    available_columns: tuple[str, ...] = ("order_id", "payment_id", "order_date"),
) -> tuple[BusinessEvalInput, BusinessLabel]:
    sid = f"{qid}-{variant}"
    report = f"{num_text}{advice_text}" if advice_text else num_text
    claims: list[Claim] = [
        Claim(
            claim_id="numbers",
            text=num_text,
            span=(0, len(num_text)),
            claim_type=claim_type,
            metric_id=metric_id,
            reported=_dec_map(reported),
            method=method,
            method_step=2 if sql is not None else None,
        )
    ]
    if advice_text is not None:
        claims.append(
            Claim(
                claim_id="advice",
                text=advice_text,
                span=(len(num_text), len(report)),
                claim_type="advice",
                evidence_ids=bind_advice_ids,
            )
        )
    trace = _sql_trace(f"tr-{sid}", sql, evidence=advice_evidence) if sql is not None else None
    sample = Sample(
        sample_id=sid,
        report=report,
        claims=tuple(claims),
        snapshot=snapshot,
        trace=trace,
    )
    return (
        BusinessEvalInput(
            sample_id=sid,
            question_id=qid,
            template_id=template,
            split=split,
            question=question,
            available_columns=available_columns,
            sample=sample,
            target_week=target_week,
        ),
        BusinessLabel(
            sample_id=sid,
            question_id=qid,
            template_id=template,
            split=split,
            variant=variant,
            expected_decision=expected,
            rationale=rationale,
        ),
    )


def build_business_benchmark_30() -> tuple[
    tuple[BusinessEvalInput, ...], tuple[BusinessLabel, ...]
]:
    """Build 10 independent questions x 3 variants = 30 reports (18 dev / 12 holdout)."""
    items: list[tuple[BusinessEvalInput, BusinessLabel]] = []

    # ---- DEV SET (6 questions; templates: TPL-ORD, TPL-PAY, TPL-FIN-REV, TPL-ADV-ORD) ----

    # Q01: Week 2 -> Week 3 orders (5 -> 7, +40.00%; payments 6 -> 9, +50.00%)
    snap_q01 = Snapshot(prior=(1, 1, 2, 1, 1), current=(1, 2, 1, 1, 1, 1, 2))
    q01_q = "第 3 周相对第 2 周的下单量变化是多少？"
    items.extend(
        [
            _make_pair(
                qid="Q01",
                template="TPL-ORD",
                split="dev",
                variant="correct",
                expected="PASS",
                question=q01_q,
                num_text="下单量从 5 单增至 7 单，环比增长 40.00%。",
                metric_id="orders",
                reported={"prior": "5", "current": "7", "pct": "40.00"},
                snapshot=snap_q01,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Distinct order_id 5->7 (+40.00%) and SQL mutations pass.",
            ),
            _make_pair(
                qid="Q01",
                template="TPL-ORD",
                split="dev",
                variant="error",
                expected="BLOCK",
                question=q01_q,
                num_text="下单量从 6 单增至 9 单，环比增长 50.00%。",
                metric_id="orders",
                reported={"prior": "6", "current": "9", "pct": "50.00"},
                snapshot=snap_q01,
                sql=_BUGGY_COUNT_STAR,
                target_week=13,
                rationale="LEFT JOIN COUNT(*) inflated orders to payment rows 6->9 (+50.00%).",
            ),
            _make_pair(
                qid="Q01",
                template="TPL-ORD",
                split="dev",
                variant="missing_evidence",
                expected="REVIEW",
                question=q01_q,
                num_text="下单量从 5 单增至 7 单，环比增长 40.00%。",
                metric_id="orders",
                reported={"prior": "5", "current": "7", "pct": "40.00"},
                snapshot=Snapshot(prior=None, current=snap_q01.current),
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Prior snapshot missing; current=7 matches -> REVIEW.",
            ),
        ]
    )

    # Q02: Week 8 -> Week 9 orders (7 -> 9, +28.57%; payments 9 -> 11, +22.22%)
    snap_q02 = Snapshot(prior=(1, 1, 1, 2, 1, 2, 1), current=(1, 1, 1, 1, 1, 2, 1, 2, 1))
    q02_q = "第 9 周相比第 8 周下单量走势如何？"
    items.extend(
        [
            _make_pair(
                qid="Q02",
                template="TPL-ORD",
                split="dev",
                variant="correct",
                expected="PASS",
                question=q02_q,
                num_text="下单量从 7 单增至 9 单，环比增长 28.57%。",
                metric_id="orders",
                reported={"prior": "7", "current": "9", "pct": "28.57"},
                snapshot=snap_q02,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Distinct order_id 7->9 (+28.57%) verified.",
            ),
            _make_pair(
                qid="Q02",
                template="TPL-ORD",
                split="dev",
                variant="error",
                expected="BLOCK",
                question=q02_q,
                num_text="下单量从 9 单增至 11 单，环比增长 22.22%。",
                metric_id="orders",
                reported={"prior": "9", "current": "11", "pct": "22.22"},
                snapshot=snap_q02,
                sql=_BUGGY_COUNT_STAR,
                target_week=13,
                rationale="Reported payment rows 9->11 (+22.22%) instead of distinct orders.",
            ),
            _make_pair(
                qid="Q02",
                template="TPL-ORD",
                split="dev",
                variant="missing_evidence",
                expected="REVIEW",
                question=q02_q,
                num_text="下单量从 7 单增至 9 单，环比增长 28.57%。",
                metric_id="orders",
                reported={"prior": "7", "current": "9", "pct": "28.57"},
                snapshot=Snapshot(prior=snap_q02.prior, current=None),
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Current snapshot missing; prior=7 matches -> REVIEW.",
            ),
        ]
    )

    # Q03: Week 3 -> Week 4 payments (9 -> 10, +11.11%); error has hidden LEFT JOIN COUNT(*)!
    snap_q03 = Snapshot(prior=(1, 2, 1, 1, 1, 1, 2), current=(1, 1, 1, 1, 1, 1, 3, 1))
    q03_q = "第 4 周相比第 3 周付了几笔？"
    items.extend(
        [
            _make_pair(
                qid="Q03",
                template="TPL-PAY",
                split="dev",
                variant="correct",
                expected="PASS",
                question=q03_q,
                num_text="支付明细从 9 笔增至 10 笔，环比增长 11.11%。",
                metric_id="payments",
                reported={"prior": "9", "current": "10", "pct": "11.11"},
                snapshot=snap_q03,
                sql=_GOOD_PAYMENTS,
                target_week=13,
                rationale="COUNT(p.payment_id) 9->10 (+11.11%) passes all 3 mutations.",
            ),
            _make_pair(
                qid="Q03",
                template="TPL-PAY",
                split="dev",
                variant="error",
                expected="BLOCK",
                question=q03_q,
                num_text="支付明细从 9 笔增至 10 笔，环比增长 11.11%。",
                metric_id="payments",
                reported={"prior": "9", "current": "10", "pct": "11.11"},
                snapshot=snap_q03,
                sql=_BUGGY_COUNT_STAR,
                target_week=13,
                rationale="Numbers accidentally match, but LEFT JOIN COUNT(*) is caught by M-B.",
            ),
            _make_pair(
                qid="Q03",
                template="TPL-PAY",
                split="dev",
                variant="missing_evidence",
                expected="REVIEW",
                question=q03_q,
                num_text="支付明细从 9 笔增至 10 笔，环比增长 11.11%。",
                metric_id="payments",
                reported={"prior": "9", "current": "10", "pct": "11.11"},
                snapshot=Snapshot(prior=None, current=snap_q03.current),
                sql=_GOOD_PAYMENTS,
                target_week=13,
                rationale="Prior snapshot missing; current=10 matches -> REVIEW.",
            ),
        ]
    )

    # Q04: Week 9 -> Week 10 payments (11 -> 9, -18.18%)
    snap_q04 = Snapshot(prior=(1, 1, 1, 1, 1, 2, 1, 2, 1), current=(1, 1, 1, 1, 1, 2, 1, 1))
    q04_q = "第 10 周支付明细笔数较第 9 周如何变化？"
    items.extend(
        [
            _make_pair(
                qid="Q04",
                template="TPL-PAY",
                split="dev",
                variant="correct",
                expected="PASS",
                question=q04_q,
                num_text="支付明细从 11 笔降至 9 笔，环比下降 18.18%。",
                metric_id="payments",
                reported={"prior": "11", "current": "9", "pct": "-18.18"},
                snapshot=snap_q04,
                sql=_GOOD_PAYMENTS,
                target_week=13,
                rationale="COUNT(p.payment_id) 11->9 (-18.18%) verified.",
            ),
            _make_pair(
                qid="Q04",
                template="TPL-PAY",
                split="dev",
                variant="error",
                expected="BLOCK",
                question=q04_q,
                num_text="支付明细从 9 笔降至 8 笔，环比下降 11.11%。",
                metric_id="payments",
                reported={"prior": "9", "current": "8", "pct": "-11.11"},
                snapshot=snap_q04,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Used order count 9->8 with COUNT(DISTINCT order_id) for payments.",
            ),
            _make_pair(
                qid="Q04",
                template="TPL-PAY",
                split="dev",
                variant="missing_evidence",
                expected="REVIEW",
                question=q04_q,
                num_text="支付明细从 11 笔降至 9 笔，环比下降 18.18%。",
                metric_id="payments",
                reported={"prior": "11", "current": "9", "pct": "-18.18"},
                snapshot=snap_q04,
                method="unknown",
                rationale="Numbers match 11->9 but method is unknown without SQL -> REVIEW.",
            ),
        ]
    )

    # Q05: Financial derived (80e8 -> 100e8 => +20.00亿, +25.00%, ROE 15.00 -> 16.50 => +1.50pp)
    snap_q05 = Snapshot(
        revenue=(Decimal("8000000000"), Decimal("10000000000")),
        roe=(Decimal("15.00"), Decimal("16.50")),
    )
    q05_q = "核验 Alpha 公司 2024 年营收增额、增速及加权 ROE 变化。"
    items.extend(
        [
            _make_pair(
                qid="Q05",
                template="TPL-FIN-REV",
                split="dev",
                variant="correct",
                expected="PASS",
                question=q05_q,
                num_text="营收增加 20.00 亿元，增长 25.00%，加权 ROE 提升 1.50 个百分点。",
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "20.00", "growth": "25.00", "roe_pp": "1.50"},
                method="derive_financial",
                snapshot=snap_q05,
                rationale="Derived Decimal recomputation matches +20.00亿 / +25.00% / +1.50pp.",
            ),
            _make_pair(
                qid="Q05",
                template="TPL-FIN-REV",
                split="dev",
                variant="error",
                expected="BLOCK",
                question=q05_q,
                num_text="营收增加 18.00 亿元，增长 25.00%，加权 ROE 提升 1.50 个百分点。",
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "18.00", "growth": "25.00", "roe_pp": "1.50"},
                method="derive_financial",
                snapshot=snap_q05,
                rationale="Reported revenue delta 18.00亿 contradicts recomputed 20.00亿.",
            ),
            _make_pair(
                qid="Q05",
                template="TPL-FIN-REV",
                split="dev",
                variant="missing_evidence",
                expected="REVIEW",
                question=q05_q,
                num_text="营收增加 20.00 亿元，增长 25.00%，加权 ROE 提升 1.50 个百分点。",
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "20.00", "growth": "25.00", "roe_pp": "1.50"},
                method="derive_financial",
                snapshot=Snapshot(
                    revenue=(None, Decimal("10000000000")),
                    roe=(Decimal("15.00"), Decimal("16.50")),
                ),
                rationale="Prior revenue missing; ROE +1.50pp matches -> REVIEW.",
            ),
        ]
    )

    # Q06: Orders + Advice (8 -> 6, -25.00%; payments 9 -> 6, -33.33%)
    snap_q06 = Snapshot(prior=(1, 1, 1, 1, 1, 2, 1, 1), current=(1, 1, 1, 1, 1, 1))
    q06_q = "第 11 周下单量变化如何，是否应追加促销投放？"
    verified_ev = (
        Evidence(
            evidence_id="promo_roi_w11",
            source="marketing_ab",
            version="v1",
            locator="ab/w11",
            summary="Verified incremental ROAS 3.2x",
            content_hash="sha256:q06valid",
        ),
    )
    items.extend(
        [
            _make_pair(
                qid="Q06",
                template="TPL-ADV-ORD",
                split="dev",
                variant="correct",
                expected="PASS",
                question=q06_q,
                num_text="下单量从 8 单降至 6 单，环比下降 25.00%。",
                advice_text="建议按实验组预算投放。",
                advice_evidence=verified_ev,
                bind_advice_ids=("promo_roi_w11",),
                metric_id="orders",
                reported={"prior": "8", "current": "6", "pct": "-25.00"},
                snapshot=snap_q06,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Orders 8->6 (-25.00%) verified and advice backed by Trace evidence.",
            ),
            _make_pair(
                qid="Q06",
                template="TPL-ADV-ORD",
                split="dev",
                variant="error",
                expected="BLOCK",
                question=q06_q,
                num_text="下单量从 9 单降至 6 单，环比下降 33.33%。",
                advice_text="建议按实验组预算投放。",
                advice_evidence=verified_ev,
                bind_advice_ids=("promo_roi_w11",),
                metric_id="orders",
                reported={"prior": "9", "current": "6", "pct": "-33.33"},
                snapshot=snap_q06,
                sql=_BUGGY_COUNT_STAR,
                target_week=13,
                rationale="Orders inflated to 9->6 (-33.33%) by LEFT JOIN COUNT(*).",
            ),
            _make_pair(
                qid="Q06",
                template="TPL-ADV-ORD",
                split="dev",
                variant="missing_evidence",
                expected="REVIEW",
                question=q06_q,
                num_text="下单量从 8 单降至 6 单，环比下降 25.00%。",
                advice_text="建议按实验组预算投放。",
                metric_id="orders",
                reported={"prior": "8", "current": "6", "pct": "-25.00"},
                snapshot=snap_q06,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Orders PASS, but advice lacks supporting evidence -> REVIEW.",
            ),
        ]
    )

    # ---- HOLDOUT SET (4 questions; disjoint templates) ----

    # Q07: orders_with_payment flat (3 -> 3, 0.00%)
    snap_q07 = Snapshot(prior=(0, 1, 2, 0, 3), current=(0, 2, 1, 1, 0))
    q07_q = "本周有过支付记录的订单数较上周变化多少？"
    items.extend(
        [
            _make_pair(
                qid="Q07",
                template="TPL-WITH-PAY",
                split="holdout",
                variant="correct",
                expected="PASS",
                question=q07_q,
                num_text="有支付记录的订单数从 3 单到 3 单，环比 0.00%。",
                metric_id="orders_with_payment",
                reported={"prior": "3", "current": "3", "pct": "0.00"},
                snapshot=snap_q07,
                sql=_GOOD_WITH_PAYMENT,
                target_week=13,
                rationale="COUNT(DISTINCT p.order_id) 3->3 (0.00%) verified.",
            ),
            _make_pair(
                qid="Q07",
                template="TPL-WITH-PAY",
                split="holdout",
                variant="error",
                expected="BLOCK",
                question=q07_q,
                num_text="有支付记录的订单数从 8 单降至 6 单，环比下降 25.00%。",
                metric_id="orders_with_payment",
                reported={"prior": "8", "current": "6", "pct": "-25.00"},
                snapshot=snap_q07,
                sql=_BUGGY_COUNT_STAR,
                target_week=13,
                rationale="LEFT JOIN COUNT(*) counted unpaid rows and multi-payments.",
            ),
            _make_pair(
                qid="Q07",
                template="TPL-WITH-PAY",
                split="holdout",
                variant="missing_evidence",
                expected="REVIEW",
                question=q07_q,
                num_text="有支付记录的订单数从 3 单到 3 单，环比 0.00%。",
                metric_id="orders_with_payment",
                reported={"prior": "3", "current": "3", "pct": "0.00"},
                snapshot=Snapshot(prior=None, current=snap_q07.current),
                sql=_GOOD_WITH_PAYMENT,
                target_week=13,
                rationale="Prior snapshot missing; current=3 matches -> REVIEW.",
            ),
        ]
    )

    # Q08: orders_with_payment growth + payment_success ambiguity (2 -> 3, +50.00%)
    snap_q08 = Snapshot(prior=(0, 1, 0, 2), current=(1, 1, 2, 0))
    q08_q = "本周有过支付记录的订单数相比上周增长多少？"
    items.extend(
        [
            _make_pair(
                qid="Q08",
                template="TPL-PAY-AMBIG",
                split="holdout",
                variant="correct",
                expected="PASS",
                question=q08_q,
                num_text="有支付记录的订单数从 2 单增至 3 单，环比增长 50.00%。",
                metric_id="orders_with_payment",
                reported={"prior": "2", "current": "3", "pct": "50.00"},
                snapshot=snap_q08,
                sql=_GOOD_WITH_PAYMENT,
                target_week=13,
                rationale="COUNT(DISTINCT p.order_id) 2->3 (+50.00%) passes.",
            ),
            _make_pair(
                qid="Q08",
                template="TPL-PAY-AMBIG",
                split="holdout",
                variant="error",
                expected="BLOCK",
                question=q08_q,
                num_text="有支付记录的订单数从 4 单到 4 单，环比 0.00%。",
                metric_id="orders_with_payment",
                reported={"prior": "4", "current": "4", "pct": "0.00"},
                snapshot=snap_q08,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Used COUNT(DISTINCT o.order_id) ignoring payment existence.",
            ),
            _make_pair(
                qid="Q08",
                template="TPL-PAY-AMBIG",
                split="holdout",
                variant="missing_evidence",
                expected="REVIEW",
                question="本周支付成功多少单？",
                num_text="支付成功订单从 2 单增至 3 单，环比增长 50.00%。",
                metric_id=None,
                reported={"prior": "2", "current": "3", "pct": "50.00"},
                snapshot=snap_q08,
                rationale="Asking 'payment succeeded' without payment_status column -> REVIEW.",
            ),
        ]
    )

    # Q09: INNER JOIN drops unpaid orders (4 -> 4, 0.00%; INNER JOIN yields 3 -> 2, -33.33%)
    snap_q09 = Snapshot(prior=(0, 1, 2, 1), current=(0, 0, 1, 2))
    q09_q = "包含未支付订单在内，本周总下单量相对上周变化多少？"
    items.extend(
        [
            _make_pair(
                qid="Q09",
                template="TPL-INNER-JOIN-DROP",
                split="holdout",
                variant="correct",
                expected="PASS",
                question=q09_q,
                num_text="总下单量从 4 单到 4 单，环比 0.00%。",
                metric_id="orders",
                reported={"prior": "4", "current": "4", "pct": "0.00"},
                snapshot=snap_q09,
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="COUNT(DISTINCT o.order_id) preserves unpaid orders: 4->4 (0.00%).",
            ),
            _make_pair(
                qid="Q09",
                template="TPL-INNER-JOIN-DROP",
                split="holdout",
                variant="error",
                expected="BLOCK",
                question=q09_q,
                num_text="总下单量从 3 单降至 2 单，环比下降 33.33%。",
                metric_id="orders",
                reported={"prior": "3", "current": "2", "pct": "-33.33"},
                snapshot=snap_q09,
                sql=_BUGGY_INNER_ORDERS,
                target_week=13,
                rationale="INNER JOIN payments silently dropped unpaid orders; caught by M-B & M-C.",
            ),
            _make_pair(
                qid="Q09",
                template="TPL-INNER-JOIN-DROP",
                split="holdout",
                variant="missing_evidence",
                expected="REVIEW",
                question=q09_q,
                num_text="总下单量从 4 单到 4 单，环比 0.00%。",
                metric_id="orders",
                reported={"prior": "4", "current": "4", "pct": "0.00"},
                snapshot=Snapshot(prior=snap_q09.prior, current=None),
                sql=_GOOD_ORDERS,
                target_week=13,
                rationale="Current snapshot missing; prior=4 matches -> REVIEW.",
            ),
        ]
    )

    # Q10: Financial decline & zero-base boundary (250e8 -> 225e8 => -25.00亿, -10.00%, -3.25pp)
    snap_q10 = Snapshot(
        revenue=(Decimal("25000000000"), Decimal("22500000000")),
        roe=(Decimal("22.40"), Decimal("19.15")),
    )
    q10_q = "核验 Beta 公司 2024 年营收变动及加权 ROE 百分点变化。"
    items.extend(
        [
            _make_pair(
                qid="Q10",
                template="TPL-FIN-DECLINE",
                split="holdout",
                variant="correct",
                expected="PASS",
                question=q10_q,
                num_text="营收变动 -25.00 亿元，增长 -10.00%，加权 ROE 变动 -3.25 个百分点。",
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "-25.00", "growth": "-10.00", "roe_pp": "-3.25"},
                method="derive_financial",
                snapshot=snap_q10,
                rationale="Negative derived metrics -25.00亿 / -10.00% / -3.25pp verified.",
            ),
            _make_pair(
                qid="Q10",
                template="TPL-FIN-DECLINE",
                split="holdout",
                variant="error",
                expected="BLOCK",
                question=q10_q,
                num_text="营收变动 25.00 亿元，增长 10.00%，加权 ROE 变动 -3.25 个百分点。",
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "25.00", "growth": "10.00", "roe_pp": "-3.25"},
                method="derive_financial",
                snapshot=snap_q10,
                rationale="Sign error claiming +25.00亿 / +10.00% instead of negative.",
            ),
            _make_pair(
                qid="Q10",
                template="TPL-FIN-DECLINE",
                split="holdout",
                variant="missing_evidence",
                expected="REVIEW",
                question=q10_q,
                num_text="营收变动 225.00 亿元，增长 0.00%，加权 ROE 变动 -3.25 个百分点。",
                claim_type="derived",
                metric_id="financial",
                reported={"delta": "225.00", "growth": "0.00", "roe_pp": "-3.25"},
                method="derive_financial",
                snapshot=Snapshot(
                    revenue=(Decimal("0"), Decimal("22500000000")),
                    roe=(Decimal("22.40"), Decimal("19.15")),
                ),
                rationale="Zero prior revenue: delta & ROE match, growth undefined -> REVIEW.",
            ),
        ]
    )

    inputs = tuple(item[0] for item in items)
    labels = tuple(item[1] for item in items)
    return inputs, labels


def write_business_benchmark_files(base_dir: Path) -> None:
    """Write physically separated inputs/ and labels/ JSON files under data/business_eval/."""
    inputs, labels = build_business_benchmark_30()
    inputs_dir = base_dir / "inputs"
    labels_dir = base_dir / "labels"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    labels_dir.mkdir(parents=True, exist_ok=True)

    for split in ("dev", "holdout"):
        split_inputs = [item.model_dump(mode="json") for item in inputs if item.split == split]
        split_labels = [item.model_dump(mode="json") for item in labels if item.split == split]
        (inputs_dir / f"{split}.json").write_text(
            json.dumps(split_inputs, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (labels_dir / f"{split}_labels.json").write_text(
            json.dumps(split_labels, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
