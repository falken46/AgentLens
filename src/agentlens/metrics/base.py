from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from agentlens.contracts import MetricSpec, Snapshot


@dataclass(frozen=True)
class Metric:
    spec: MetricSpec
    compute: Callable[[Snapshot], dict[str, Decimal | None]]


def rounded(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def growth(prior: Decimal | None, current: Decimal | None) -> Decimal | None:
    if prior is None or not prior or current is None:
        return None
    return rounded((current - prior) * 100 / prior)
