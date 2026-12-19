"""Tests for SQLite sandbox, sqlglot security guard, M-A/M-B/M-C mutations, and T06a-T06d replay."""

from decimal import Decimal
from itertools import product

import pytest

from agentlens.adapters.jaffle import (
    build_jaffle_db,
    build_orders_memory_db,
    open_readonly,
    snapshot_from_db,
)
from agentlens.checks.mutations import check_sql_mutations, measure_mutation_delta
from agentlens.checks.sql_sandbox import UnsafeSqlError, audit_sql, execute_week_metric
from agentlens.contracts import Claim, Evidence, Sample, Step, Trace
from agentlens.metrics.registry import METRICS
from agentlens.service import ReplayPatch, replay, verify
from agentlens.storage import load_run, save_run

BUGGY_LEFT_JOIN_COUNT_STAR = """
SELECT COUNT(*)
FROM orders o
LEFT JOIN payments p ON o.order_id = p.order_id
WHERE o.iso_week = 13
"""

GOOD_ORDERS_SQL = """
SELECT COUNT(DISTINCT o.order_id)
FROM orders o
LEFT JOIN payments p ON o.order_id = p.order_id
WHERE o.iso_week = 13
"""

GOOD_PAYMENTS_SQL = """
SELECT COUNT(p.payment_id)
FROM orders o
LEFT JOIN payments p ON o.order_id = p.order_id
WHERE o.iso_week = 13
"""

GOOD_WITH_PAYMENT_SQL = """
SELECT COUNT(DISTINCT p.order_id)
FROM orders o
LEFT JOIN payments p ON o.order_id = p.order_id
WHERE o.iso_week = 13
"""

INNER_JOIN_ORDERS_SQL = """
SELECT COUNT(DISTINCT o.order_id)
FROM orders o
INNER JOIN payments p ON o.order_id = p.order_id
WHERE o.iso_week = 13
"""


def test_jaffle_db_canonical_counts_and_readonly_snapshot(tmp_path):
    db_path = tmp_path / "jaffle.sqlite"
    conn = build_jaffle_db(db_path)
    conn.close()

    ro = open_readonly(db_path)
    try:
        assert ro.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 99
        assert ro.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 113
        snap = snapshot_from_db(ro, prior_week=12, current_week=13)
        assert snap.prior == (1, 2, 1, 2, 1, 1, 1, 1)
        assert snap.current == (1, 1, 1, 2, 1, 1, 1, 1)
        assert execute_week_metric(ro, BUGGY_LEFT_JOIN_COUNT_STAR, 13) == Decimal("9")
        assert execute_week_metric(ro, GOOD_ORDERS_SQL, 13) == Decimal("8")
        assert execute_week_metric(ro, GOOD_PAYMENTS_SQL, 13) == Decimal("9")
    finally:
        ro.close()


@pytest.mark.parametrize(
    "unsafe_sql",
    [
        "",
        "DROP TABLE orders",
        "DELETE FROM orders WHERE order_id = 1",
        "INSERT INTO orders VALUES (999, '2018-03-28', 13, 'placed')",
        "UPDATE orders SET status = 'hacked'",
        "PRAGMA table_info(orders)",
        "ATTACH DATABASE ':memory:' AS extra",
        "SELECT COUNT(*) FROM orders; DROP TABLE orders;",
        "SELECT load_extension('evil.so')",
    ],
)
def test_sqlglot_blocks_unsafe_sql(unsafe_sql):
    audit = audit_sql(unsafe_sql)
    assert not audit.safe
    conn = build_jaffle_db()
    try:
        with pytest.raises(UnsafeSqlError):
            execute_week_metric(conn, unsafe_sql, 13)
        findings = check_sql_mutations(
            sample_id="sec",
            claim_id="numbers",
            sql=unsafe_sql,
            step=2,
            spec=METRICS["orders"].spec,
            conn=conn,
            target_week=13,
        )
        assert len(findings) == 3
        assert all(
            f.status == "VIOL" and (f.reason or "").startswith("unsafe_sql:") for f in findings
        )
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("metric_id", "sql"),
    [
        ("orders", GOOD_ORDERS_SQL),
        ("payments", GOOD_PAYMENTS_SQL),
        ("orders_with_payment", GOOD_WITH_PAYMENT_SQL),
    ],
)
def test_correct_sql_passes_full_mutation_matrix(metric_id, sql):
    conn = build_jaffle_db()
    try:
        findings = check_sql_mutations(
            sample_id="ok",
            claim_id="numbers",
            sql=sql,
            step=2,
            spec=METRICS[metric_id].spec,
            conn=conn,
            target_week=13,
        )
        assert len(findings) == 3
        assert all(f.status == "SAT" for f in findings)
    finally:
        conn.close()


def test_t01_t01b_and_inner_join_exposed_by_semantic_mutations():
    conn = build_jaffle_db()
    try:
        # T01: LEFT JOIN COUNT(*) used for orders -> M-A catches fan-out (+1 vs 0)
        t01 = {
            f.check_id: f
            for f in check_sql_mutations(
                sample_id="T01",
                claim_id="numbers",
                sql=BUGGY_LEFT_JOIN_COUNT_STAR,
                step=2,
                spec=METRICS["orders"].spec,
                conn=conn,
                target_week=13,
            )
        }
        assert t01["sql_mutation_M-A"].status == "VIOL"
        assert t01["sql_mutation_M-A"].step == 2
        assert "count_star_with_join" in (t01["sql_mutation_M-A"].reason or "")

        # T01b: LEFT JOIN COUNT(*) used for payments on all-paid week 13 ->
        # M-A passes (+1 == +1), but M-B catches NULL-row overcount (+1 vs 0)!
        t01b = {
            f.check_id: f
            for f in check_sql_mutations(
                sample_id="T01b",
                claim_id="numbers",
                sql=BUGGY_LEFT_JOIN_COUNT_STAR,
                step=2,
                spec=METRICS["payments"].spec,
                conn=conn,
                target_week=13,
            )
        }
        assert t01b["sql_mutation_M-A"].status == "SAT"
        assert t01b["sql_mutation_M-B"].status == "VIOL"
        assert t01b["sql_mutation_M-C"].status == "VIOL"

        # INNER JOIN DISTINCT order_id drops unpaid orders -> M-A passes, M-B & M-C expose it!
        inner = {
            f.check_id: f
            for f in check_sql_mutations(
                sample_id="inner",
                claim_id="numbers",
                sql=INNER_JOIN_ORDERS_SQL,
                step=2,
                spec=METRICS["orders"].spec,
                conn=conn,
                target_week=13,
            )
        }
        assert inner["sql_mutation_M-A"].status == "SAT"
        assert inner["sql_mutation_M-B"].status == "VIOL"
        assert inner["sql_mutation_M-C"].status == "VIOL"
    finally:
        conn.close()


def test_120_synthetic_configs_mutation_kill_rate():
    """Verify the empirical finding: M-A misses 30/30 accidental LEFT JOIN payment matches;
    M-B exposes 100% (30/30) of them."""
    # Enumerate 120 non-empty synthetic order payment configs:
    # 1..4 orders, payment counts in {0, 1, 2} (ordered combinations with replacement + permutations)
    configs: list[tuple[int, ...]] = []
    for n_orders in (1, 2, 3, 4):
        configs.extend(product((0, 1, 2), repeat=n_orders))
    assert len(configs) == 120  # 3 + 9 + 27 + 81 = 120

    accidental_matches = 0
    escaped_ma = 0
    caught_by_mb = 0

    for cfg in configs:
        conn = build_orders_memory_db({13: cfg})
        try:
            true_payments = Decimal(sum(cfg))
            buggy_val = execute_week_metric(conn, BUGGY_LEFT_JOIN_COUNT_STAR, 13)
            if buggy_val == true_payments:
                accidental_matches += 1
                delta_ma = measure_mutation_delta(conn, BUGGY_LEFT_JOIN_COUNT_STAR, 13, "M-A")
                delta_mb = measure_mutation_delta(conn, BUGGY_LEFT_JOIN_COUNT_STAR, 13, "M-B")
                if delta_ma == Decimal("1"):
                    escaped_ma += 1
                if delta_mb != Decimal("0"):
                    caught_by_mb += 1
        finally:
            conn.close()

    assert (
        accidental_matches == 30
    )  # 2 + 4 + 8 + 16 = 30 configs with all orders having >=1 payment
    assert escaped_ma == 30
    assert caught_by_mb == 30


def test_t06a_through_t06d_four_state_controlled_replay(tmp_path):
    """T06a -> T06b (SQL fixed, stale text -> still BLOCK!) -> T06c (PASS/REVIEW) -> T06d (PASS)."""
    conn = build_jaffle_db()
    try:
        snap = snapshot_from_db(conn, prior_week=12, current_week=13)
        report_bad = "下单量从 10 单降至 9 单，环比下降 10%。建议追加广告投放。"
        t06a_sample = Sample(
            sample_id="T06",
            report=report_bad,
            claims=(
                Claim(
                    claim_id="numbers",
                    text="下单量从 10 单降至 9 单，环比下降 10%。",
                    span=(0, 25),
                    metric_id="orders",
                    reported={"prior": "10", "current": "9", "pct": "-10"},
                    method_step=2,
                ),
                Claim(
                    claim_id="advice",
                    text="建议追加广告投放。",
                    span=(25, 34),
                    claim_type="advice",
                ),
            ),
            snapshot=snap,
            trace=Trace(
                trace_id="t06-trace",
                steps=(
                    Step(index=1, source_ids=("evt-1",), actor="planner"),
                    Step(
                        index=2,
                        source_ids=("evt-2",),
                        actor="sql_tool",
                        tool="query_orders",
                        sql=BUGGY_LEFT_JOIN_COUNT_STAR,
                    ),
                ),
            ),
        )

        # T06a: Original broken run
        rec_a = verify(t06a_sample, sql_conn=conn, target_week=13)
        assert rec_a.verdict.decision == "BLOCK"
        assert rec_a.verdict.claims == {"numbers": "BLOCK", "advice": "REVIEW"}
        dir_a = tmp_path / "t06a"
        batch_a = save_run((rec_a,), dir_a)
        parent_bytes_a = {p.name: p.read_bytes() for p in dir_a.iterdir()}

        # T06b: Fix ONLY Step 2 SQL, keep stale report text ("10 -> 9") -> MUST STILL BE BLOCK!
        sample_b, rec_b = replay(
            t06a_sample,
            ReplayPatch(claim_id="numbers", step_index=2, sql=GOOD_ORDERS_SQL),
            sql_conn=conn,
            target_week=13,
        )
        b_by_check = {f.check_id: f for f in rec_b.findings if f.claim_id == "numbers"}
        assert b_by_check["sql_mutation_M-A"].status == "SAT"
        assert b_by_check["sql_mutation_M-B"].status == "SAT"
        assert b_by_check["sql_mutation_M-C"].status == "SAT"
        assert b_by_check["prior"].status == "VIOL"
        assert rec_b.verdict.claims == {"numbers": "BLOCK", "advice": "REVIEW"}
        assert rec_b.verdict.decision == "BLOCK"
        dir_b = tmp_path / "t06b"
        batch_b = save_run((rec_b,), dir_b, parent=batch_a, mode="replay")
        assert batch_b.manifest.mode == "replay"
        assert batch_b.manifest.parent_id == batch_a.manifest.run_id
        # Parent T06a remains strictly immutable on disk!
        assert {p.name: p.read_bytes() for p in dir_a.iterdir()} == parent_bytes_a

        # T06c: Regenerate report numbers ("8 -> 8"), keep unsupported advice -> PASS / REVIEW!
        report_fixed_nums = "下单量从 8 单到 8 单，环比 0%。建议追加广告投放。"
        sample_c, rec_c = replay(
            sample_b,
            ReplayPatch(
                claim_id="numbers",
                report=report_fixed_nums,
                claim_text="下单量从 8 单到 8 单，环比 0%。",
                claim_span=(0, 20),
                reported={"prior": "8", "current": "8", "pct": "0"},
            ),
            sql_conn=conn,
            target_week=13,
        )
        assert rec_c.verdict.claims == {"numbers": "PASS", "advice": "REVIEW"}
        assert rec_c.verdict.decision == "REVIEW"
        dir_c = tmp_path / "t06c"
        batch_c = save_run((rec_c,), dir_c, parent=batch_b, mode="replay")

        # T06d-guard: Citing nonexistent phantom evidence MUST NOT pass advice!
        _, rec_phantom = replay(
            sample_c,
            ReplayPatch(claim_id="advice", bind_evidence_ids=("phantom_doc",)),
            sql_conn=conn,
            target_week=13,
        )
        assert rec_phantom.verdict.claims == {"numbers": "PASS", "advice": "REVIEW"}
        assert any(f.reason == "unverified_advice_evidence" for f in rec_phantom.findings)

        # T06d: Attach verified evidence to Trace and bind to advice -> PASS / PASS!
        _, rec_d = replay(
            sample_c,
            ReplayPatch(
                claim_id="advice",
                attach_evidence=(
                    Evidence(
                        evidence_id="channel_cost_w13",
                        source="ads_snapshot",
                        version="v1",
                        locator="campaigns/w13",
                        summary="Marginal CPA below target",
                        content_hash="sha256:aaa111",
                    ),
                    Evidence(
                        evidence_id="conversion_ab_w13",
                        source="experiment_report",
                        version="v1",
                        locator="exp/42",
                        summary="Lift +4.2% (p<0.05)",
                        content_hash="sha256:bbb222",
                    ),
                ),
                bind_evidence_ids=("channel_cost_w13", "conversion_ab_w13"),
            ),
            sql_conn=conn,
            target_week=13,
        )
        assert rec_d.verdict.claims == {"numbers": "PASS", "advice": "PASS"}
        assert rec_d.verdict.decision == "PASS"
        dir_d = tmp_path / "t06d"
        batch_d = save_run((rec_d,), dir_d, parent=batch_c, mode="replay")
        assert load_run(dir_d) == batch_d
    finally:
        conn.close()
