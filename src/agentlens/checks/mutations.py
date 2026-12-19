"""M4: metric-semantics SQL mutation testing matrix (M-A / M-B / M-C)."""

import sqlite3
from datetime import date
from decimal import Decimal
from typing import Literal

from agentlens.checks.sql_sandbox import (
    UnsafeSqlError,
    audit_sql,
    clone_to_memory,
    execute_week_metric,
)
from agentlens.contracts import Finding, MetricSpec

MutationOp = Literal["M-A", "M-B", "M-C"]


def _next_id(conn: sqlite3.Connection, table: str, column: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX({column}), 0) + 1 FROM {table}").fetchone()
    return int(row[0]) if row else 1


def _sample_week_date(conn: sqlite3.Connection, target_week: int) -> str:
    row = conn.execute(
        "SELECT order_date FROM orders WHERE iso_week = ? ORDER BY order_id LIMIT 1",
        (target_week,),
    ).fetchone()
    if row and isinstance(row[0], str):
        return row[0]
    return date.fromisocalendar(2018, target_week, 3).isoformat()


def _find_order_by_payment_state(
    conn: sqlite3.Connection, target_week: int, *, has_payment: bool
) -> int | None:
    op = ">" if has_payment else "="
    row = conn.execute(
        f"""
        SELECT o.order_id
        FROM orders o
        LEFT JOIN payments p ON o.order_id = p.order_id
        WHERE o.iso_week = ?
        GROUP BY o.order_id
        HAVING COUNT(p.payment_id) {op} 0
        ORDER BY o.order_id
        LIMIT 1
        """,
        (target_week,),
    ).fetchone()
    return int(row[0]) if row else None


def _insert_unpaid_order(conn: sqlite3.Connection, target_week: int, order_date: str) -> int:
    order_id = _next_id(conn, "orders", "order_id")
    conn.execute(
        "INSERT INTO orders (order_id, order_date, iso_week, status) VALUES (?, ?, ?, ?)",
        (order_id, order_date, target_week, "placed"),
    )
    conn.commit()
    return order_id


def _insert_payment(conn: sqlite3.Connection, order_id: int) -> int:
    payment_id = _next_id(conn, "payments", "payment_id")
    conn.execute(
        "INSERT INTO payments (payment_id, order_id, amount_cents, payment_method) "
        "VALUES (?, ?, ?, ?)",
        (payment_id, order_id, 1000, "credit_card"),
    )
    conn.commit()
    return payment_id


def measure_mutation_delta(
    base_conn: sqlite3.Connection,
    sql: str,
    target_week: int,
    op: MutationOp,
) -> Decimal:
    """Measure the isolated behavioral delta of a single semantic mutation on cloned SQLite DBs.

    - M-A: add 1 payment to an already-paid order in target_week
    - M-B: add 1 new order with 0 payments in target_week
    - M-C: add the first payment to an existing unpaid order in target_week

    When the base snapshot lacks a prerequisite entity (e.g. no unpaid order for M-C, or no
    paid order for M-A), an isolated paired baseline S1/S2 is constructed so the measured
    delta still isolates the exact single semantic perturbation.
    """
    order_date = _sample_week_date(base_conn, target_week)
    before_conn = clone_to_memory(base_conn)
    after_conn: sqlite3.Connection | None = None
    try:
        if op == "M-B":
            after_conn = clone_to_memory(before_conn)
            _insert_unpaid_order(after_conn, target_week, order_date)
        elif op == "M-A":
            paid_order = _find_order_by_payment_state(before_conn, target_week, has_payment=True)
            if paid_order is None:
                paid_order = _insert_unpaid_order(before_conn, target_week, order_date)
                _insert_payment(before_conn, paid_order)
            after_conn = clone_to_memory(before_conn)
            _insert_payment(after_conn, paid_order)
        else:  # M-C
            unpaid_order = _find_order_by_payment_state(before_conn, target_week, has_payment=False)
            if unpaid_order is None:
                unpaid_order = _insert_unpaid_order(before_conn, target_week, order_date)
            after_conn = clone_to_memory(before_conn)
            _insert_payment(after_conn, unpaid_order)

        before_val = execute_week_metric(before_conn, sql, target_week)
        after_val = execute_week_metric(after_conn, sql, target_week)
        return after_val - before_val
    finally:
        before_conn.close()
        if after_conn is not None:
            after_conn.close()


def check_sql_mutations(
    *,
    sample_id: str,
    claim_id: str,
    sql: str,
    step: int | None,
    spec: MetricSpec,
    conn: sqlite3.Connection,
    target_week: int,
) -> tuple[Finding, ...]:
    """Run all semantic SQL mutation checks declared on MetricSpec and emit Finding rows."""
    if not spec.mutations:
        return ()

    evidence = (
        f"trace/step-{step}" if step is not None else "trace/sql",
        f"sql/week-{target_week}",
    )
    audit = audit_sql(sql)
    if not audit.safe:
        return tuple(
            Finding(
                sample_id=sample_id,
                claim_id=claim_id,
                check_id=f"sql_mutation_{rule.op}",
                status="VIOL",
                expected=str(rule.delta),
                observed=None,
                step=step,
                evidence_ids=evidence,
                reason=f"unsafe_sql:{audit.reason}",
            )
            for rule in spec.mutations
        )

    findings: list[Finding] = []
    for rule in spec.mutations:
        check_id = f"sql_mutation_{rule.op}"
        expected = Decimal(rule.delta)
        try:
            actual = measure_mutation_delta(conn, sql, target_week, rule.op)
        except (UnsafeSqlError, sqlite3.Error, ValueError) as exc:
            findings.append(
                Finding(
                    sample_id=sample_id,
                    claim_id=claim_id,
                    check_id=check_id,
                    status="UNKNOWN",
                    expected=str(rule.delta),
                    observed=None,
                    step=step,
                    evidence_ids=evidence,
                    reason=f"sql_execution_error:{type(exc).__name__}",
                )
            )
            continue

        if actual == expected:
            findings.append(
                Finding(
                    sample_id=sample_id,
                    claim_id=claim_id,
                    check_id=check_id,
                    status="SAT",
                    expected=str(rule.delta),
                    observed=str(actual),
                    evidence_ids=evidence,
                )
            )
        else:
            diagnostic = f"sql_mutation_mismatch:{rule.op}"
            if audit.has_count_star and audit.joins:
                diagnostic = f"{diagnostic}:count_star_with_join"
            findings.append(
                Finding(
                    sample_id=sample_id,
                    claim_id=claim_id,
                    check_id=check_id,
                    status="VIOL",
                    expected=str(rule.delta),
                    observed=str(actual),
                    step=step,
                    evidence_ids=evidence,
                    reason=diagnostic,
                )
            )
    return tuple(findings)
