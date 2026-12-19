"""M6 ablation benchmark: SQL semantic mutation operators vs hidden incorrect SQL queries."""

import time
from dataclasses import dataclass
from decimal import Decimal
from itertools import product

from agentlens.adapters.jaffle import build_orders_memory_db
from agentlens.checks.mutations import MutationOp, measure_mutation_delta
from agentlens.checks.sql_sandbox import execute_week_metric
from agentlens.contracts import Contract
from agentlens.metrics.registry import METRICS

_SQL_GOOD_ORDERS = (
    "SELECT COUNT(DISTINCT o.order_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_SQL_GOOD_PAYMENTS = (
    "SELECT COUNT(p.payment_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_SQL_GOOD_WITH_PAYMENT = (
    "SELECT COUNT(DISTINCT p.order_id) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_SQL_BUGGY_COUNT_STAR = (
    "SELECT COUNT(*) FROM orders o "
    "LEFT JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)
_SQL_BUGGY_INNER_ORDERS = (
    "SELECT COUNT(DISTINCT o.order_id) FROM orders o "
    "INNER JOIN payments p ON o.order_id = p.order_id WHERE o.iso_week = 13"
)


@dataclass(frozen=True)
class _SqlCase:
    name: str
    metric_id: str
    sql: str
    is_buggy: bool
    counts: tuple[int, ...]


class AblationRow(Contract):
    strategy: str
    operators: tuple[str, ...]
    buggy_total: int
    buggy_detected: int
    kill_rate: float
    hidden_bug_total: int
    hidden_bug_detected: int
    hidden_kill_rate: float
    valid_total: int
    false_positives: int
    false_positive_rate: float
    mean_latency_ms: float


def _true_metric_value(metric_id: str, counts: tuple[int, ...]) -> Decimal:
    if metric_id == "orders":
        return Decimal(len(counts))
    if metric_id == "payments":
        return Decimal(sum(counts))
    if metric_id == "orders_with_payment":
        return Decimal(sum(n > 0 for n in counts))
    raise ValueError(metric_id)


def _build_ablation_cases() -> tuple[_SqlCase, ...]:
    """Construct diverse hidden-bug and valid-control SQL cases across synthetic snapshots."""
    cases: list[_SqlCase] = []
    # 1. All 30 synthetic configs (out of 120) where LEFT JOIN COUNT(*) silently matches payments!
    for idx, cfg in enumerate(
        (c for n in (1, 2, 3, 4) for c in product((0, 1, 2), repeat=n) if all(x > 0 for x in c)),
        start=1,
    ):
        cases.append(_SqlCase(f"pay-countstar-{idx}", "payments", _SQL_BUGGY_COUNT_STAR, True, cfg))

    # 2. Hidden orders fan-out bug on snapshots where all orders happen to have 1 payment (match!)
    for idx, cfg in enumerate([(1, 1, 1), (1, 1, 1, 1), (1, 1, 1, 1, 1)], start=1):
        cases.append(
            _SqlCase(f"ord-fanout-hidden-{idx}", "orders", _SQL_BUGGY_COUNT_STAR, True, cfg)
        )

    # 3. Hidden INNER JOIN bug on orders where all orders currently happen to be paid (match!)
    for idx, cfg in enumerate([(1, 2, 1), (1, 1, 2, 1), (2, 1, 1, 1)], start=1):
        cases.append(
            _SqlCase(f"ord-inner-hidden-{idx}", "orders", _SQL_BUGGY_INNER_ORDERS, True, cfg)
        )

    # 4. Confusing orders vs orders_with_payment on snapshots where all orders are paid (match!)
    for idx, cfg in enumerate([(1, 2, 1), (1, 1, 1, 2), (2, 2, 1)], start=1):
        cases.append(
            _SqlCase(
                f"wp-uses-orders-hidden-{idx}", "orders_with_payment", _SQL_GOOD_ORDERS, True, cfg
            )
        )

    # 5. Forgetting DISTINCT on orders_with_payment on snapshots with max 1 payment per order (match!)
    for idx, cfg in enumerate([(0, 1, 1), (1, 0, 1, 1), (0, 1, 0, 1)], start=1):
        cases.append(
            _SqlCase(
                f"wp-no-distinct-hidden-{idx}", "orders_with_payment", _SQL_GOOD_PAYMENTS, True, cfg
            )
        )

    # 6. Valid SQL controls across varied snapshots (must yield 0% false positives!)
    control_snaps = [(0, 1, 2), (1, 1, 1, 2), (0, 0, 1), (1, 2, 1, 2, 1, 1, 1, 1)]
    for idx, cfg in enumerate(control_snaps, start=1):
        cases.append(_SqlCase(f"valid-orders-{idx}", "orders", _SQL_GOOD_ORDERS, False, cfg))
        cases.append(_SqlCase(f"valid-payments-{idx}", "payments", _SQL_GOOD_PAYMENTS, False, cfg))
        cases.append(
            _SqlCase(f"valid-wp-{idx}", "orders_with_payment", _SQL_GOOD_WITH_PAYMENT, False, cfg)
        )

    return tuple(cases)


def run_mutation_ablation() -> tuple[AblationRow, ...]:
    """Compare Digits-Only vs M-A vs M-A+M-B vs M-A+M-B+M-C on kill rate, FPR, and latency."""
    cases = _build_ablation_cases()
    strategies: tuple[tuple[str, tuple[MutationOp, ...]], ...] = (
        ("digits_only", ()),
        ("digits_plus_MA", ("M-A",)),
        ("digits_plus_MA_MB", ("M-A", "M-B")),
        ("digits_plus_MA_MB_MC", ("M-A", "M-B", "M-C")),
    )

    results: list[AblationRow] = []
    for name, ops in strategies:
        buggy_total = buggy_detected = 0
        hidden_total = hidden_detected = 0
        valid_total = false_positives = 0
        latencies_ms: list[float] = []

        for case in cases:
            spec = METRICS[case.metric_id].spec
            expected_deltas = {rule.op: Decimal(rule.delta) for rule in spec.mutations}
            conn = build_orders_memory_db({13: case.counts})
            try:
                start = time.perf_counter()
                actual_val = execute_week_metric(conn, case.sql, 13)
                expected_val = _true_metric_value(case.metric_id, case.counts)
                digit_mismatch = actual_val != expected_val
                mut_mismatch = False
                for op in ops:
                    delta = measure_mutation_delta(conn, case.sql, 13, op)
                    if delta != expected_deltas[op]:
                        mut_mismatch = True
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                latencies_ms.append(elapsed_ms)

                flagged = digit_mismatch or mut_mismatch
                if case.is_buggy:
                    buggy_total += 1
                    if flagged:
                        buggy_detected += 1
                    if not digit_mismatch:
                        hidden_total += 1
                        if flagged:
                            hidden_detected += 1
                else:
                    valid_total += 1
                    if flagged:
                        false_positives += 1
            finally:
                conn.close()

        results.append(
            AblationRow(
                strategy=name,
                operators=ops,
                buggy_total=buggy_total,
                buggy_detected=buggy_detected,
                kill_rate=round(buggy_detected / buggy_total, 4),
                hidden_bug_total=hidden_total,
                hidden_bug_detected=hidden_detected,
                hidden_kill_rate=round(hidden_detected / hidden_total, 4) if hidden_total else 0.0,
                valid_total=valid_total,
                false_positives=false_positives,
                false_positive_rate=round(false_positives / valid_total, 4),
                mean_latency_ms=round(sum(latencies_ms) / len(latencies_ms), 3),
            )
        )

    return tuple(results)
