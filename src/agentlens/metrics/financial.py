from decimal import Decimal

from agentlens.contracts import MetricSpec, Snapshot
from agentlens.metrics.base import Metric, growth, rounded


def compute(data: Snapshot) -> dict[str, Decimal | None]:
    a, b = data.revenue or (None, None)
    x, y = data.roe or (None, None)
    return {
        "delta": rounded((b - a) / 10**8) if a is not None and b is not None else None,
        "growth": growth(a, b),
        "roe_pp": rounded(y - x) if x is not None and y is not None else None,
    }


FINANCIAL = Metric(
    MetricSpec(
        metric_id="financial",
        version="1",
        entity="issuer",
        grain="reporting_period",
        time_column="period_end",
        allowed_sources=("revenue", "roe"),
        fields=("delta", "growth", "roe_pp"),
        method="derive_financial",
    ),
    compute,
)
