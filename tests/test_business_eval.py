"""Tests for 10-question/30-report benchmark, M6 business scorer, R/L/H runner, ablation & demo."""

import json
from types import SimpleNamespace

from agentlens.adapters.business_eval import (
    BusinessPrediction,
    load_business_inputs,
    load_business_predictions_jsonl,
    write_business_predictions_jsonl,
)
from agentlens.claims.extractor import ExtractionResponse, RawClaimDraft
from agentlens.cli import main as cli_main
from agentlens.evaluation.business_benchmark import (
    build_business_benchmark_30,
    write_business_benchmark_files,
)
from agentlens.evaluation.business_scorer import score_business_scheme
from agentlens.evaluation.demo import run_demo
from agentlens.evaluation.mutation_ablation import run_mutation_ablation
from agentlens.workflow.business_rlh import run_business_scheme_batch


def test_business_benchmark_has_30_reports_disjoint_templates_and_physical_split(tmp_path):
    inputs, labels = build_business_benchmark_30()
    assert len(inputs) == 30 and len(labels) == 30
    assert [i.sample_id for i in inputs] == [lbl.sample_id for lbl in labels]

    dev_q = {lbl.question_id for lbl in labels if lbl.split == "dev"}
    holdout_q = {lbl.question_id for lbl in labels if lbl.split == "holdout"}
    assert len(dev_q) == 6 and len(holdout_q) == 4
    assert dev_q.isdisjoint(holdout_q)

    # Zero template overlap between dev and holdout splits.
    dev_tpl = {lbl.template_id for lbl in labels if lbl.split == "dev"}
    holdout_tpl = {lbl.template_id for lbl in labels if lbl.split == "holdout"}
    assert dev_tpl.isdisjoint(holdout_tpl)

    # Every question has exact (correct -> PASS, error -> BLOCK, missing_evidence -> REVIEW).
    for qid in dev_q | holdout_q:
        by_var = {lbl.variant: lbl.expected_decision for lbl in labels if lbl.question_id == qid}
        assert by_var == {"correct": "PASS", "error": "BLOCK", "missing_evidence": "REVIEW"}

    # Physical directory separation: inputs/ files carry zero label fields.
    write_business_benchmark_files(tmp_path)
    dev_loaded = load_business_inputs(tmp_path / "inputs" / "dev.json")
    holdout_loaded = load_business_inputs(tmp_path / "inputs" / "holdout.json")
    assert len(dev_loaded) == 18 and len(holdout_loaded) == 12
    raw_inputs_text = (tmp_path / "inputs" / "holdout.json").read_text(encoding="utf-8")
    assert "expected_decision" not in raw_inputs_text
    assert "source_kind" not in raw_inputs_text


def test_scheme_r_achieves_zero_false_pass_and_zero_false_block_on_all_30_reports(tmp_path):
    inputs, labels = build_business_benchmark_30()
    preds_r = run_business_scheme_batch(inputs, scheme="R")
    out_file = write_business_predictions_jsonl(preds_r, tmp_path / "predictions_R.jsonl")
    reloaded = load_business_predictions_jsonl(out_file)

    for split in ("dev", "holdout"):
        split_labels = tuple(lbl for lbl in labels if lbl.split == split)
        report = score_business_scheme(reloaded, split_labels, scheme="R", split=split)
        assert report.exact_decision_accuracy.rate == 1.0
        assert report.false_pass_rate.numerator == 0
        assert report.false_block_rate.numerator == 0
        assert report.missing_evidence_pass_rate.numerator == 0
        assert report.technical_failure_rate.numerator == 0
        assert report.total_cost_usd == "0.000000"


def test_business_scorer_reports_worst_case_bounds_on_failed_runs_and_handles_l_and_h():
    inputs, labels = build_business_benchmark_30()
    holdout_inputs = tuple(i for i in inputs if i.split == "holdout")
    holdout_labels = tuple(lbl for lbl in labels if lbl.split == "holdout")

    # Simulate Scheme L making 1 false pass on an error report and 1 technical failure.
    l_preds: list[BusinessPrediction] = []
    for idx, lbl in enumerate(holdout_labels):
        if idx == 1:  # Q07-error -> falsely passed
            l_preds.append(
                BusinessPrediction(
                    sample_id=lbl.sample_id,
                    scheme="L",
                    state="COMPLETED",
                    decision="PASS",
                    latency_ms=850,
                    cost_usd="0.000400",
                )
            )
        elif idx == 4:  # Q08-error -> technical timeout failure
            l_preds.append(
                BusinessPrediction(
                    sample_id=lbl.sample_id,
                    scheme="L",
                    state="FAILED",
                    decision=None,
                    latency_ms=30000,
                    cost_usd="0.000100",
                    timed_out=True,
                    failure_stage="judge",
                    error="timeout",
                )
            )
        else:
            l_preds.append(
                BusinessPrediction(
                    sample_id=lbl.sample_id,
                    scheme="L",
                    state="COMPLETED",
                    decision=lbl.expected_decision,
                    latency_ms=420,
                    cost_usd="0.000300",
                )
            )

    rep_l = score_business_scheme(l_preds, holdout_labels, scheme="L", split="holdout")
    assert rep_l.false_pass_rate.numerator == 1 and rep_l.false_pass_rate.denominator == 4
    # Worst-case adds the 1 failed error sample to false_pass (2/4).
    assert rep_l.false_pass_worst_case.numerator == 2
    assert rep_l.technical_failure_rate.numerator == 1
    assert rep_l.total_timeouts == 1
    assert rep_l.p95_latency_ms == 850  # P95 across completed tasks only

    # Smoke-test Scheme H with a stub invoker echoing structured claims from input.
    by_report = {item.sample.report: item for item in holdout_inputs}

    class _EchoExtractor:
        def invoke_structured(self, *, user_prompt: str, **_kwargs):
            for rep_text, item in by_report.items():
                if rep_text in user_prompt:
                    drafts = [
                        RawClaimDraft(
                            claim_id=c.claim_id,
                            text=c.text,
                            claim_type=c.claim_type,
                            metric_id=c.metric_id,
                            reported={
                                k: str(v) if v is not None else None for k, v in c.reported.items()
                            },
                            method=c.method,
                            method_step=c.method_step,
                            evidence_ids=list(c.evidence_ids),
                        )
                        for c in item.sample.claims
                    ]
                    return SimpleNamespace(parsed=ExtractionResponse(claims=drafts))
            return SimpleNamespace(parsed=None)

    preds_h = run_business_scheme_batch(holdout_inputs, scheme="H", invoker=_EchoExtractor())
    rep_h = score_business_scheme(preds_h, holdout_labels, scheme="H", split="holdout")
    assert rep_h.exact_decision_accuracy.rate == 1.0


def test_sql_mutation_operator_ablation_proves_progressive_kill_rate_and_zero_fpr():
    rows = {row.strategy: row for row in run_mutation_ablation()}
    assert rows["digits_only"].hidden_kill_rate == 0.0
    assert rows["digits_plus_MA"].hidden_kill_rate < rows["digits_plus_MA_MB"].hidden_kill_rate
    assert rows["digits_plus_MA_MB_MC"].hidden_kill_rate == 1.0
    assert all(row.false_positives == 0 for row in rows.values())


def test_90s_demo_cli_text_and_json(capsys):
    assert cli_main(["demo", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["act1_grain_and_hidden_sql"] == {
        "T01_orders_10_to_9": "BLOCK",
        "T02_payments_10_to_9_valid_sql": "PASS",
        "T01b_payments_10_to_9_left_join_count_star": "BLOCK",
    }
    assert payload["act2_t06_four_state_replay"]["T06b_sql_fixed_stale_text"]["decision"] == "BLOCK"
    assert (
        payload["act2_t06_four_state_replay"]["T06c_numbers_fixed_unsupported_advice"]["decision"]
        == "REVIEW"
    )
    assert (
        payload["act2_t06_four_state_replay"]["T06d_advice_evidence_verified"]["decision"] == "PASS"
    )
    assert payload["act3_fin_derived_no_false_block"]["T04_decision"] == "PASS"
    assert payload["act4_offline_policy_diff"]["changed_samples"] == ["E1", "E2", "E5"]
    text = run_demo(as_json=False)
    assert "AgentLens 90-Second Offline Walkthrough" in text
