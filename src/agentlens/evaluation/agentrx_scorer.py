"""M6: independent AgentRx paired scorer (3-state accounting + multi-round mean/stdev).

Reads frozen JSONL prediction files and isolated ground-truth labels. Never invokes any LLM.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from statistics import mean, stdev
from typing import Literal

from pydantic import Field

from agentlens.contracts import Contract, Id
from agentlens.diagnosis.judge import PredictionRecord
from agentlens.evaluation.agentrx_labels import AgentRxLabel


class RoundMetrics(Contract):
    group: Literal["A", "B", "C"]
    trial_round: int = Field(ge=1)
    denominator: int = Field(ge=1)
    step_exact_hits: int = Field(ge=0)
    step_exact_rate: float
    step_within_3_hits: int = Field(ge=0)
    step_within_3_rate: float
    category_exact_hits: int = Field(ge=0)
    category_exact_rate: float
    predicted_count: int = Field(ge=0)
    predicted_rate: float
    inconclusive_count: int = Field(ge=0)
    inconclusive_rate: float
    failed_count: int = Field(ge=0)
    failed_rate: float
    mean_abs_step_distance: float | None
    missing_ids: tuple[str, ...] = ()
    duplicate_ids: tuple[str, ...] = ()
    out_of_bounds_ids: tuple[str, ...] = ()


class PairedComparison(Contract):
    trial_round: int = Field(ge=1)
    denominator: int = Field(ge=1)
    a_metrics: RoundMetrics
    b_metrics: RoundMetrics
    intersection_count: int = Field(ge=0)
    a_intersection_distance: float | None
    b_intersection_distance: float | None
    b_fixed_step_ids: tuple[Id, ...] = ()
    b_regressed_step_ids: tuple[Id, ...] = ()
    b_closer_ids: tuple[Id, ...] = ()
    b_farther_ids: tuple[Id, ...] = ()
    inconclusive_delta: int = 0


class MetricAggregate(Contract):
    mean_value: float | None
    sample_std: float | None


class GroupMultiRoundSummary(Contract):
    group: Literal["A", "B", "C"]
    rounds: int = Field(ge=1)
    denominator_per_round: int = Field(ge=1)
    step_exact_rate: MetricAggregate
    step_within_3_rate: MetricAggregate
    category_exact_rate: MetricAggregate
    predicted_rate: MetricAggregate
    inconclusive_rate: MetricAggregate
    failed_rate: MetricAggregate
    mean_abs_step_distance: MetricAggregate


class MultiRoundSummary(Contract):
    rounds: int = Field(ge=1)
    denominator_per_round: int = Field(ge=1)
    group_a: GroupMultiRoundSummary
    group_b: GroupMultiRoundSummary
    a_intersection_distance: MetricAggregate
    b_intersection_distance: MetricAggregate
    mean_b_fixed_per_round: float
    mean_b_regressed_per_round: float


def load_predictions_jsonl(path: Path) -> tuple[PredictionRecord, ...]:
    records: list[PredictionRecord] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        records.append(PredictionRecord.model_validate_json(stripped))
    return tuple(records)


def _index_predictions(
    predictions: Sequence[PredictionRecord],
    expected_ids: set[str],
    lengths_by_id: Mapping[str, int] | None,
) -> tuple[dict[str, PredictionRecord], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    indexed: dict[str, PredictionRecord] = {}
    duplicates: list[str] = []
    out_of_bounds: list[str] = []

    for pred in predictions:
        if pred.trajectory_id not in expected_ids:
            continue
        if pred.trajectory_id in indexed:
            duplicates.append(pred.trajectory_id)
            continue
        if (
            lengths_by_id is not None
            and pred.outcome == "predicted"
            and pred.step is not None
            and not (1 <= pred.step <= lengths_by_id[pred.trajectory_id])
        ):
            out_of_bounds.append(pred.trajectory_id)
            indexed[pred.trajectory_id] = PredictionRecord(
                trajectory_id=pred.trajectory_id,
                group=pred.group,
                trial_round=pred.trial_round,
                outcome="failed",
                error=f"scorer_out_of_bounds:{pred.step}",
                truncated=pred.truncated,
            )
            continue
        indexed[pred.trajectory_id] = pred

    missing = tuple(sorted(expected_ids - indexed.keys()))
    return indexed, missing, tuple(sorted(set(duplicates))), tuple(sorted(set(out_of_bounds)))


def score_round(
    predictions: Sequence[PredictionRecord],
    labels: Sequence[AgentRxLabel],
    *,
    group: Literal["A", "B", "C"],
    trial_round: int,
    lengths_by_id: Mapping[str, int] | None = None,
) -> RoundMetrics:
    """Compute exact 3-state metrics on a fixed denominator without dropping failed items."""
    if not labels:
        raise ValueError("Cannot score against an empty label set")
    label_map = {label.trajectory_id: label for label in labels}
    denominator = len(label_map)
    indexed, missing, duplicates, out_of_bounds = _index_predictions(
        predictions, set(label_map.keys()), lengths_by_id
    )

    step_exact = 0
    step_within_3 = 0
    cat_exact = 0
    predicted = 0
    inconclusive = 0
    failed = 0
    distances: list[int] = []

    for tid, label in label_map.items():
        pred = indexed.get(tid)
        if pred is None or pred.outcome == "failed":
            failed += 1
            continue
        if pred.outcome == "inconclusive":
            inconclusive += 1
            continue
        predicted += 1
        assert pred.step is not None and pred.category is not None
        dist = abs(pred.step - label.root_step)
        distances.append(dist)
        if dist == 0:
            step_exact += 1
        if dist <= 3:
            step_within_3 += 1
        if pred.category == label.root_category:
            cat_exact += 1

    return RoundMetrics(
        group=group,
        trial_round=trial_round,
        denominator=denominator,
        step_exact_hits=step_exact,
        step_exact_rate=round(step_exact / denominator, 4),
        step_within_3_hits=step_within_3,
        step_within_3_rate=round(step_within_3 / denominator, 4),
        category_exact_hits=cat_exact,
        category_exact_rate=round(cat_exact / denominator, 4),
        predicted_count=predicted,
        predicted_rate=round(predicted / denominator, 4),
        inconclusive_count=inconclusive,
        inconclusive_rate=round(inconclusive / denominator, 4),
        failed_count=failed,
        failed_rate=round(failed / denominator, 4),
        mean_abs_step_distance=round(mean(distances), 2) if distances else None,
        missing_ids=missing,
        duplicate_ids=duplicates,
        out_of_bounds_ids=out_of_bounds,
    )


def compare_ab_round(
    a_predictions: Sequence[PredictionRecord],
    b_predictions: Sequence[PredictionRecord],
    labels: Sequence[AgentRxLabel],
    *,
    trial_round: int = 1,
    lengths_by_id: Mapping[str, int] | None = None,
) -> PairedComparison:
    """Pairwise comparison between Group A and Group B on the exact same trajectories."""
    a_metrics = score_round(
        a_predictions, labels, group="A", trial_round=trial_round, lengths_by_id=lengths_by_id
    )
    b_metrics = score_round(
        b_predictions, labels, group="B", trial_round=trial_round, lengths_by_id=lengths_by_id
    )
    label_map = {label.trajectory_id: label for label in labels}
    a_idx, _, _, _ = _index_predictions(a_predictions, set(label_map.keys()), lengths_by_id)
    b_idx, _, _, _ = _index_predictions(b_predictions, set(label_map.keys()), lengths_by_id)

    b_fixed: list[str] = []
    b_regressed: list[str] = []
    b_closer: list[str] = []
    b_farther: list[str] = []
    a_inter_dists: list[int] = []
    b_inter_dists: list[int] = []

    for tid in sorted(label_map):
        label = label_map[tid]
        pa = a_idx.get(tid)
        pb = b_idx.get(tid)
        a_hit = pa is not None and pa.outcome == "predicted" and pa.step == label.root_step
        b_hit = pb is not None and pb.outcome == "predicted" and pb.step == label.root_step
        if not a_hit and b_hit:
            b_fixed.append(tid)
        elif a_hit and not b_hit:
            b_regressed.append(tid)

        if (
            pa is not None
            and pb is not None
            and pa.outcome == "predicted"
            and pb.outcome == "predicted"
            and pa.step is not None
            and pb.step is not None
        ):
            da = abs(pa.step - label.root_step)
            db = abs(pb.step - label.root_step)
            a_inter_dists.append(da)
            b_inter_dists.append(db)
            if db < da:
                b_closer.append(tid)
            elif db > da:
                b_farther.append(tid)

    return PairedComparison(
        trial_round=trial_round,
        denominator=len(label_map),
        a_metrics=a_metrics,
        b_metrics=b_metrics,
        intersection_count=len(a_inter_dists),
        a_intersection_distance=round(mean(a_inter_dists), 2) if a_inter_dists else None,
        b_intersection_distance=round(mean(b_inter_dists), 2) if b_inter_dists else None,
        b_fixed_step_ids=tuple(b_fixed),
        b_regressed_step_ids=tuple(b_regressed),
        b_closer_ids=tuple(b_closer),
        b_farther_ids=tuple(b_farther),
        inconclusive_delta=b_metrics.inconclusive_count - a_metrics.inconclusive_count,
    )


def _agg(values: Sequence[float | None]) -> MetricAggregate:
    clean = [v for v in values if v is not None]
    if not clean:
        return MetricAggregate(mean_value=None, sample_std=None)
    avg = round(mean(clean), 4)
    sd = round(stdev(clean), 4) if len(clean) >= 2 else None
    return MetricAggregate(mean_value=avg, sample_std=sd)


def _summarize_group(
    group: Literal["A", "B", "C"], rounds: Sequence[RoundMetrics]
) -> GroupMultiRoundSummary:
    denoms = {r.denominator for r in rounds}
    if len(denoms) != 1:
        raise ValueError(f"Inconsistent denominators across rounds: {sorted(denoms)}")
    return GroupMultiRoundSummary(
        group=group,
        rounds=len(rounds),
        denominator_per_round=next(iter(denoms)),
        step_exact_rate=_agg([r.step_exact_rate for r in rounds]),
        step_within_3_rate=_agg([r.step_within_3_rate for r in rounds]),
        category_exact_rate=_agg([r.category_exact_rate for r in rounds]),
        predicted_rate=_agg([r.predicted_rate for r in rounds]),
        inconclusive_rate=_agg([r.inconclusive_rate for r in rounds]),
        failed_rate=_agg([r.failed_rate for r in rounds]),
        mean_abs_step_distance=_agg([r.mean_abs_step_distance for r in rounds]),
    )


def summarize_multi_round(comparisons: Sequence[PairedComparison]) -> MultiRoundSummary:
    """Aggregate K paired rounds into mean +/- sample stdev (never pooling K*N as independent)."""
    if not comparisons:
        raise ValueError("Cannot summarize zero rounds")
    group_a = _summarize_group("A", [c.a_metrics for c in comparisons])
    group_b = _summarize_group("B", [c.b_metrics for c in comparisons])
    return MultiRoundSummary(
        rounds=len(comparisons),
        denominator_per_round=group_a.denominator_per_round,
        group_a=group_a,
        group_b=group_b,
        a_intersection_distance=_agg([c.a_intersection_distance for c in comparisons]),
        b_intersection_distance=_agg([c.b_intersection_distance for c in comparisons]),
        mean_b_fixed_per_round=round(mean(len(c.b_fixed_step_ids) for c in comparisons), 2),
        mean_b_regressed_per_round=round(mean(len(c.b_regressed_step_ids) for c in comparisons), 2),
    )
