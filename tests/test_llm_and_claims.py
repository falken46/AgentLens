"""Tests for LLM boundary (include_raw, retry, budget) and M2 claim extraction guardrails."""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agentlens.claims.extractor import ExtractionResponse, RawClaimDraft, extract_claims
from agentlens.contracts import Snapshot
from agentlens.llm.accounting import BudgetExceededError, CostTracker
from agentlens.llm.client import LangChainStructuredClient, LLMConfig
from agentlens.metrics.registry import METRICS
from agentlens.service import verify


class _DemoSchema(BaseModel):
    answer: int


class _FakeRunnable:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def invoke(self, _messages: object) -> object:
        self.calls += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeChatModel:
    def __init__(self, responses: list[object]) -> None:
        self.runnable = _FakeRunnable(responses)
        self.seen_kwargs: dict[str, object] = {}

    def with_structured_output(self, schema: object, **kwargs: object) -> _FakeRunnable:
        self.seen_kwargs = {"schema": schema, **kwargs}
        return self.runnable


def _raw_msg(content: str, in_tok: int, out_tok: int) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        usage_metadata={"input_tokens": in_tok, "output_tokens": out_tok},
    )


def test_llm_client_captures_raw_usage_retries_and_enforces_budget():
    fake = _FakeChatModel(
        [
            {
                "raw": _raw_msg("{bad json", 100, 20),
                "parsed": None,
                "parsing_error": ValueError("invalid JSON"),
            },
            {
                "raw": _raw_msg('{"answer": 42}', 120, 30),
                "parsed": _DemoSchema(answer=42),
                "parsing_error": None,
            },
        ]
    )
    tracker = CostTracker(max_cost_usd=Decimal("0.01"))
    client = LangChainStructuredClient(
        LLMConfig(model="deepseek-chat", max_retries=1, max_cost_usd=Decimal("0.01")),
        tracker=tracker,
        chat_model=fake,
    )
    res = client.invoke_structured(
        purpose="unit_test",
        prompt_version="v1",
        system_prompt="sys",
        user_prompt="usr",
        schema=_DemoSchema,
    )
    assert fake.seen_kwargs["include_raw"] is True
    assert fake.seen_kwargs["method"] == "function_calling"
    assert res.parsed == _DemoSchema(answer=42)
    assert res.record.succeeded is True
    assert res.record.retry_count == 1
    assert res.record.input_tokens == 220
    assert res.record.output_tokens == 50
    assert tracker.total_calls == 1

    # Hard budget guardrail triggers before dispatching a new call.
    tiny = CostTracker(max_cost_usd=Decimal("0.000001"))
    tiny.record(res.record)
    client_over = LangChainStructuredClient(
        LLMConfig(model="deepseek-chat", max_cost_usd=Decimal("0.000001")),
        tracker=tiny,
        chat_model=fake,
    )
    with pytest.raises(BudgetExceededError):
        client_over.invoke_structured(
            purpose="blocked",
            prompt_version="v1",
            system_prompt="s",
            user_prompt="u",
            schema=_DemoSchema,
        )


def test_llm_client_records_exhausted_failure_without_hiding_error():
    fake = _FakeChatModel([RuntimeError("timeout"), RuntimeError("timeout")])
    client = LangChainStructuredClient(
        LLMConfig(model="deepseek-chat", max_retries=1),
        chat_model=fake,
    )
    res = client.invoke_structured(
        purpose="failing_call",
        prompt_version="v1",
        system_prompt="s",
        user_prompt="u",
        schema=_DemoSchema,
    )
    assert res.parsed is None
    assert res.record.succeeded is False
    assert "timeout" in (res.record.error or "")
    assert res.record.retry_count == 1


class _StubInvoker:
    def __init__(self, parsed: ExtractionResponse | None) -> None:
        self._parsed = parsed

    def invoke_structured(self, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(parsed=self._parsed)


@pytest.mark.parametrize(
    ("question", "report", "metric_id", "method", "reported", "expected_decision"),
    [
        (
            "本周多少单？",
            "本周下单量从 3 单到 3 单，环比 0%。",
            "orders",
            "count_order_id",
            {"prior": "3", "current": "3", "pct": "0"},
            "PASS",
        ),
        (
            "有过支付记录的订单多少？",
            "有过支付记录的订单从 2 单到 2 单，环比 0%。",
            "orders_with_payment",
            "count_orders_with_payment",
            {"prior": "2", "current": "2", "pct": "0"},
            "PASS",
        ),
        (
            "付了几笔？",
            "支付明细从 3 笔增至 5 笔，环比增长 66.67%。",
            "payments",
            "count_payment_id",
            {"prior": "3", "current": "5", "pct": "66.67"},
            "PASS",
        ),
    ],
)
def test_m2_routes_clear_chinese_phrasings(
    question, report, metric_id, method, reported, expected_decision
):
    snap = Snapshot(prior=(0, 1, 2), current=(0, 2, 3))
    invoker = _StubInvoker(
        ExtractionResponse(
            claims=[
                RawClaimDraft(
                    claim_id="numbers",
                    text=report,
                    metric_id=metric_id,
                    method=method,
                    reported=reported,
                )
            ]
        )
    )
    outcome = extract_claims(
        sample_id="q-clear",
        question=question,
        report=report,
        snapshot=snap,
        registry=METRICS,
        invoker=invoker,
    )
    assert not outcome.ambiguity_guards
    assert verify(outcome.sample).verdict.decision == expected_decision


def test_m2_blocks_payment_success_routing_when_payment_status_missing():
    """Guardrail: '支付成功多少单' cannot route to orders_with_payment without payment_status."""
    snap = Snapshot(prior=(0, 1, 2), current=(0, 2, 3))
    report = "支付成功订单从 2 单到 2 单，环比 0%。"
    # Even if the LLM erroneously guesses orders_with_payment, the deterministic guard overrides it.
    invoker = _StubInvoker(
        ExtractionResponse(
            claims=[
                RawClaimDraft(
                    claim_id="numbers",
                    text=report,
                    metric_id="orders_with_payment",
                    method="count_orders_with_payment",
                    reported={"prior": "2", "current": "2", "pct": "0"},
                )
            ]
        )
    )
    outcome = extract_claims(
        sample_id="q-ambig",
        question="支付成功多少单？",
        report=report,
        snapshot=snap,
        registry=METRICS,
        invoker=invoker,
        available_columns=("order_id", "payment_id"),
    )
    assert outcome.ambiguity_guards == (
        "numbers:payment_status_missing_cannot_route_to_with_payment",
    )
    assert outcome.sample.claims[0].metric_id is None
    record = verify(outcome.sample)
    assert record.verdict.decision == "REVIEW"
    assert any(f.reason == "unrecognized_metric" for f in record.findings)


def test_m2_ungrounded_or_failed_extraction_forces_review_via_coverage():
    snap = Snapshot(prior=(1, 1), current=(1, 1))
    report = "下单量从 2 单到 2 单，环比 0%。"
    hallucinated = _StubInvoker(
        ExtractionResponse(
            claims=[
                RawClaimDraft(
                    claim_id="c1",
                    text="这是一句报告里不存在的幻觉文本",
                    metric_id="orders",
                    reported={"prior": "2", "current": "2", "pct": "0"},
                )
            ]
        )
    )
    out_hallucinated = extract_claims(
        sample_id="hal",
        question="多少单？",
        report=report,
        snapshot=snap,
        registry=METRICS,
        invoker=hallucinated,
    )
    assert out_hallucinated.dropped_ungrounded == ("c1",)
    assert verify(out_hallucinated.sample).verdict.decision == "REVIEW"

    out_failed = extract_claims(
        sample_id="fail",
        question="多少单？",
        report=report,
        snapshot=snap,
        registry=METRICS,
        invoker=_StubInvoker(None),
    )
    assert "extraction_failed" in out_failed.ambiguity_guards
    assert verify(out_failed.sample).verdict.decision == "REVIEW"


def test_m2_partial_reported_fields_align_missing_keys_to_none_without_crashing():
    snap = Snapshot(prior=(1, 1), current=(1, 1))
    report = "下单量从 2 单升至 9 单。"
    partial_invoker = _StubInvoker(
        ExtractionResponse(
            claims=[
                RawClaimDraft(
                    claim_id="c1",
                    text=report,
                    metric_id="orders",
                    method="count_order_id",
                    reported={"prior": "2", "current": "9"},  # Missing 'pct'
                )
            ]
        )
    )
    outcome = extract_claims(
        sample_id="partial",
        question="多少单？",
        report=report,
        snapshot=snap,
        registry=METRICS,
        invoker=partial_invoker,
    )
    assert outcome.sample.claims[0].reported == {
        "prior": Decimal("2"),
        "current": Decimal("9"),
        "pct": None,
    }
    # Confirmed current conflict (9 vs 2) is BLOCKed instead of crashing FAILED!
    assert verify(outcome.sample).verdict.decision == "BLOCK"
