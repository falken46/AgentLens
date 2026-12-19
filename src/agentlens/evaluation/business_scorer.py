"""M6: independent business R/L/H evaluation scorer (6 metrics + worst-case failure bounds)."""

import math
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

from pydantic import Field

from agentlens.adapters.business_eval import (
    BusinessPrediction,
    Scheme,
    load_business_predictions_jsonl,
)
from agentlens.contracts import Contract
from agentlens.evaluation.business_benchmark import BusinessLabel

__all__ = [
    "BusinessPrediction",
    "BusinessScoreReport",
    "RateMetric",
    "Scheme",
    "load_business_predictions_jsonl",
    "score_business_scheme",
]


class RateMetric(Contract):
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    rate: float | None

    @classmethod
    def from_counts(cls, numerator: int, denominator: int) -> "RateMetric":
        return cls(
            numerator=numerator,
            denominator=denominator,
            rate=round(numerator / denominator, 4) if denominator > 0 else None,
        )


class BusinessScoreReport(Contract):
    scheme: Scheme
    split: str
    total_reports: int = Field(ge=1)
    completed_runs: int = Field(ge=0)
    exact_decision_accuracy: RateMetric
    false_pass_rate: RateMetric
    false_pass_worst_case: RateMetric
    false_block_rate: RateMetric
    false_block_worst_case: RateMetric
    correct_to_review_rate: RateMetric
    missing_evidence_pass_rate: RateMetric
    missing_evidence_pass_worst_case: RateMetric
    review_burden_rate: RateMetric
    technical_failure_rate: RateMetric
    total_cost_usd: str
    avg_cost_usd_per_task: str
    p95_latency_ms: int | None
    total_timeouts: int = Field(ge=0)
    total_retries: int = Field(ge=0)
    missing_ids: tuple[str, ...] = ()


def _p95(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[idx]


def score_business_scheme(
    predictions: Sequence[BusinessPrediction],
    labels: Sequence[BusinessLabel],
    *,
    scheme: Scheme,
    split: str = "all",
) -> BusinessScoreReport:
    """Score R / L / H predictions against isolated labels with failure-rate worst-case bounds."""
    if not labels:
        raise ValueError("Cannot score against an empty business label set")

    label_map = {lbl.sample_id: lbl for lbl in labels}
    pred_map = {p.sample_id: p for p in predictions if p.sample_id in label_map}
    missing = tuple(sorted(set(label_map.keys()) - set(pred_map.keys())))

    total = len(label_map)
    completed = 0
    failed = 0
    exact_hits = 0
    review_total = 0

    err_total = err_pass = err_failed = 0
    cor_total = cor_block = cor_review = cor_failed = 0
    mis_total = mis_pass = mis_failed = 0

    completed_latencies: list[int] = []
    total_cost = Decimal("0")
    total_timeouts = 0
    total_retries = 0

    for sid, lbl in label_map.items():
        if lbl.variant == "error":
            err_total += 1
        elif lbl.variant == "correct":
            cor_total += 1
        else:
            mis_total += 1

        pred = pred_map.get(sid)
        if pred is not None:
            total_cost += Decimal(pred.cost_usd)
            total_timeouts += int(pred.timed_out)
            total_retries += pred.retry_count

        if pred is None or pred.state == "FAILED":
            failed += 1
            if lbl.variant == "error":
                err_failed += 1
            elif lbl.variant == "correct":
                cor_failed += 1
            else:
                mis_failed += 1
            continue

        completed += 1
        completed_latencies.append(pred.latency_ms)
        if pred.decision == lbl.expected_decision:
            exact_hits += 1
        if pred.decision == "REVIEW":
            review_total += 1

        if lbl.variant == "error" and pred.decision == "PASS":
            err_pass += 1
        elif lbl.variant == "correct":
            if pred.decision == "BLOCK":
                cor_block += 1
            elif pred.decision == "REVIEW":
                cor_review += 1
        elif lbl.variant == "missing_evidence" and pred.decision == "PASS":
            mis_pass += 1

    avg_cost = (total_cost / Decimal(total)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    total_cost_q = total_cost.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

    return BusinessScoreReport(
        scheme=scheme,
        split=split,
        total_reports=total,
        completed_runs=completed,
        exact_decision_accuracy=RateMetric.from_counts(exact_hits, total),
        false_pass_rate=RateMetric.from_counts(err_pass, err_total),
        false_pass_worst_case=RateMetric.from_counts(err_pass + err_failed, err_total),
        false_block_rate=RateMetric.from_counts(cor_block, cor_total),
        false_block_worst_case=RateMetric.from_counts(cor_block + cor_failed, cor_total),
        correct_to_review_rate=RateMetric.from_counts(cor_review, cor_total),
        missing_evidence_pass_rate=RateMetric.from_counts(mis_pass, mis_total),
        missing_evidence_pass_worst_case=RateMetric.from_counts(mis_pass + mis_failed, mis_total),
        review_burden_rate=RateMetric.from_counts(review_total, total),
        technical_failure_rate=RateMetric.from_counts(failed, total),
        total_cost_usd=str(total_cost_q),
        avg_cost_usd_per_task=str(avg_cost),
        p95_latency_ms=_p95(completed_latencies),
        total_timeouts=total_timeouts,
        total_retries=total_retries,
        missing_ids=missing,
    )
