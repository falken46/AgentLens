"""Deterministic Jaffle Shop SQLite snapshot builder and read-only opener."""

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path

from agentlens.contracts import Snapshot

# 2018 ISO weeks 1..14 (complete weeks) + week 15 (1 order, 1 payment) => 99 orders, 113 payments.
JAFFLE_WEEK_PAYMENTS: tuple[tuple[int, str], ...] = (
    (1, "111111"),
    (2, "11211"),
    (3, "1211112"),
    (4, "11111131"),
    (5, "1111111"),
    (6, "111111"),
    (7, "111111"),
    (8, "1112121"),
    (9, "111112121"),
    (10, "11111211"),
    (11, "111111"),
    (12, "12121111"),
    (13, "11121111"),
    (14, "2111111"),
    (15, "1"),
)

_SCHEMA = """
CREATE TABLE orders (
    order_id INTEGER PRIMARY KEY,
    order_date TEXT NOT NULL,
    iso_week INTEGER NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE payments (
    payment_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(order_id),
    amount_cents INTEGER NOT NULL,
    payment_method TEXT NOT NULL
);
"""


def _populate(
    conn: sqlite3.Connection,
    week_counts: Mapping[int, Sequence[int]],
    *,
    iso_year: int = 2018,
) -> None:
    conn.executescript(_SCHEMA)
    order_id = 1
    payment_id = 1
    methods = ("credit_card", "coupon", "bank_transfer", "gift_card")
    for iso_week in sorted(week_counts):
        counts = week_counts[iso_week]
        for idx, pay_count in enumerate(counts):
            weekday = (idx % 7) + 1
            order_day = date.fromisocalendar(iso_year, iso_week, weekday).isoformat()
            status = "completed" if pay_count > 0 else "placed"
            conn.execute(
                "INSERT INTO orders (order_id, order_date, iso_week, status) VALUES (?, ?, ?, ?)",
                (order_id, order_day, iso_week, status),
            )
            for p_idx in range(pay_count):
                conn.execute(
                    "INSERT INTO payments (payment_id, order_id, amount_cents, payment_method) "
                    "VALUES (?, ?, ?, ?)",
                    (payment_id, order_id, 1000 + p_idx * 250, methods[payment_id % len(methods)]),
                )
                payment_id += 1
            order_id += 1
    conn.commit()


def build_orders_memory_db(
    week_counts: Mapping[int, Sequence[int]], *, iso_year: int = 2018
) -> sqlite3.Connection:
    """Create an in-memory SQLite database from per-week payment counts per order."""
    conn = sqlite3.connect(":memory:")
    _populate(conn, week_counts, iso_year=iso_year)
    return conn


def build_jaffle_db(path: Path | None = None) -> sqlite3.Connection:
    """Build the canonical 99-order, 113-payment Jaffle Shop SQLite snapshot."""
    mapping = {week: tuple(int(ch) for ch in pattern) for week, pattern in JAFFLE_WEEK_PAYMENTS}
    if path is None:
        return build_orders_memory_db(mapping)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    _populate(conn, mapping)
    return conn


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open an existing SQLite snapshot strictly in read-only URI mode."""
    resolved = path.resolve().as_posix()
    return sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)


def snapshot_from_db(conn: sqlite3.Connection, prior_week: int, current_week: int) -> Snapshot:
    """Extract per-order payment counts for two ISO weeks from a SQLite snapshot."""

    def read_week(iso_week: int) -> tuple[int, ...]:
        rows = conn.execute(
            """
            SELECT COUNT(p.payment_id)
            FROM orders o
            LEFT JOIN payments p ON o.order_id = p.order_id
            WHERE o.iso_week = ?
            GROUP BY o.order_id
            ORDER BY o.order_id
            """,
            (iso_week,),
        ).fetchall()
        return tuple(int(row[0]) for row in rows)

    return Snapshot(prior=read_week(prior_week), current=read_week(current_week))
