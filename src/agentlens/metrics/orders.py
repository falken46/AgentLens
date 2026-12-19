from collections.abc import Callable
from decimal import Decimal

from agentlens.contracts import MetricSpec, MutationRule, Snapshot
from agentlens.metrics.base import Metric, growth


def order_metric(
    metric_id: str,
    entity: str,
    method: str,
    aggregate: Callable[[tuple[int, ...]], int],
    deltas: tuple[int, int, int],
    incompatible: tuple[str, ...] = (),
) -> Metric:
    mutations = (
        MutationRule(op="M-A", delta=deltas[0]),
        MutationRule(op="M-B", delta=deltas[1]),
        MutationRule(op="M-C", delta=deltas[2]),
    )
    spec = MetricSpec(
        metric_id=metric_id,
        version="1",
        entity=entity,
        grain="week",
        time_column="order_date",
        allowed_sources=("prior", "current"),
        fields=("prior", "current", "pct"),
        method=method,
        incompatible_methods=incompatible,
        mutations=mutations,
    )

    def compute(data: Snapshot) -> dict[str, Decimal | None]:
        a = Decimal(aggregate(data.prior)) if data.prior is not None else None
        b = Decimal(aggregate(data.current)) if data.current is not None else None
        return {"prior": a, "current": b, "pct": growth(a, b)}

    return Metric(spec, compute)


ORDERS = order_metric("orders", "order", "count_order_id", len, (0, 1, 0), ("count_payment_id",))
PAYMENTS = order_metric(
    "payments", "payment", "count_payment_id", sum, (1, 0, 1), ("count_order_id",)
)
WITH_PAYMENT = order_metric(
    "orders_with_payment",
    "order_with_payment",
    "count_orders_with_payment",
    lambda values: sum(n > 0 for n in values),
    (0, 0, 1),
    ("count_order_id", "count_payment_id"),
)
