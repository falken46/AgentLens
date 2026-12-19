from types import MappingProxyType

from agentlens.metrics.financial import FINANCIAL
from agentlens.metrics.orders import ORDERS, PAYMENTS, WITH_PAYMENT

METRICS = MappingProxyType(
    {metric.spec.metric_id: metric for metric in (ORDERS, PAYMENTS, WITH_PAYMENT, FINANCIAL)}
)
