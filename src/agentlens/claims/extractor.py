"""M2: pure-domain claim extraction, span grounding, and metric ambiguity guardrails.

Zero LangChain/HTTP imports here. Callers inject any StructuredInvoker satisfying the protocol.
"""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Literal, Protocol, TypeVar

from pydantic import BaseModel, Field

from agentlens.contracts import Claim, Contract, Sample, Snapshot, Trace
from agentlens.metrics.base import Metric

T = TypeVar("T", bound=BaseModel)
T_co = TypeVar("T_co", bound=BaseModel, covariant=True)

EXTRACTOR_PROMPT_VERSION = "m2-claims-v2"

# Guardrail phrases that ask for payment *success* status (requires payment_status/refund columns).
_PAYMENT_SUCCESS_PHRASES = (
    "支付成功",
    "付款成功",
    "成功支付",
    "成单且支付成功",
    "paid successfully",
)


class _StructuredResult(Protocol[T_co]):
    @property
    def parsed(self) -> T_co | None: ...


class StructuredInvoker(Protocol):
    def invoke_structured(
        self,
        *,
        purpose: str,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
    ) -> _StructuredResult[T]: ...


class RawClaimDraft(BaseModel):
    claim_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    claim_type: Literal["numeric", "derived", "advice"] = "numeric"
    metric_id: str | None = None
    time_window: str | None = None
    unit: str | None = None
    reported: dict[str, str | None] = Field(default_factory=dict)
    method: str | None = None
    method_step: int | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    ambiguity_note: str | None = None


class ExtractionResponse(BaseModel):
    claims: list[RawClaimDraft] = Field(default_factory=list)


class ExtractionOutcome(Contract):
    sample: Sample
    dropped_ungrounded: tuple[str, ...] = ()
    ambiguity_guards: tuple[str, ...] = ()


def build_extraction_prompts(
    question: str,
    report: str,
    registry: Mapping[str, Metric],
    *,
    available_columns: tuple[str, ...] = (),
    available_evidence_ids: tuple[str, ...] = (),
) -> tuple[str, str]:
    catalog = "\n".join(
        f"- {spec.metric_id} (version={spec.version}, entity={spec.entity}, "
        f"fields={spec.fields}, method={spec.method})"
        for spec in (m.spec for m in registry.values())
    )
    cols = ", ".join(available_columns) if available_columns else "(未提供支付状态或退款字段)"
    ev_list = ", ".join(available_evidence_ids) if available_evidence_ids else "(无已核验补充证据)"
    system_prompt = (
        "你是数据分析报告的主张提取器（M2）。\n"
        "请把报告拆分为互不重叠的原子主张，区分 numeric（客观指标）、derived（派生指标）"
        "和 advice（行动建议/因果结论）。\n"
        "严格遵守：\n"
        "1. text 必须一字不差地摘自原报告，完整覆盖原文（含句末标点），不得改写或省略关键句；\n"
        "2. 同一句中属于同一个指标的全部字段必须合并放进同一条 numeric/derived 主张的 "
        "reported 字典里，键名必须严格使用指标目录中声明的 fields（例如 orders/payments/"
        "orders_with_payment 必须含 prior/current/pct；financial 必须含 delta/growth/roe_pp），"
        "所有数值用纯十进制字符串（去掉百分号，保留负号），未提及的字段保留键名并填 null；\n"
        "3. 若报告含对应 SQL 轨迹则无需臆造 method（填 null 交由 SQL 变异验证），若为无 SQL "
        "的 financial 派生指标则填 derive_financial；\n"
        "4. 如果问题询问“支付成功多少单”但可用字段缺少支付状态/退款状态，禁止自动路由到 "
        "orders_with_payment，必须把 metric_id 置为 null 并填写 ambiguity_note；\n"
        "5. advice 主张不得填写 metric_id、reported、method 或 method_step；仅当下方列出已核验"
        "补充证据 ID 且与建议相关时才写入 evidence_ids，否则留空 []。\n\n"
        f"可用指标目录：\n{catalog}\n"
        f"当前快照可用补充字段：{cols}\n"
        f"当前 Trace 已核验补充证据 ID：{ev_list}"
    )
    user_prompt = f"用户问题：{question}\n报告原文：{report}"
    return system_prompt, user_prompt


def _requires_payment_status(question: str, claim_text: str) -> bool:
    combined = f"{question} {claim_text}".lower()
    return any(phrase in combined for phrase in _PAYMENT_SUCCESS_PHRASES)


def _normalize_reported(raw: Mapping[str, str | None]) -> dict[str, Decimal | None]:
    normalized: dict[str, Decimal | None] = {}
    for key, val in raw.items():
        if val is None:
            normalized[key] = None
            continue
        cleaned = val.strip().rstrip("%")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Non-decimal extracted value for {key!r}: {val!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"Non-finite extracted value for {key!r}: {val!r}")
        normalized[key] = dec
    return normalized


def _locate_span(report: str, text: str, start_cursor: int) -> tuple[int, int] | None:
    pos = report.find(text, start_cursor)
    if pos == -1:
        pos = report.find(text)
    if pos == -1:
        return None
    return (pos, pos + len(text))


def extract_claims(
    *,
    sample_id: str,
    question: str,
    report: str,
    snapshot: Snapshot,
    registry: Mapping[str, Metric],
    invoker: StructuredInvoker,
    trace: Trace | None = None,
    available_columns: tuple[str, ...] = (),
) -> ExtractionOutcome:
    """Run M2 structured claim extraction with span grounding and semantic ambiguity guards."""
    available_ev_ids = tuple(e.evidence_id for e in trace.evidence) if trace else ()
    system_prompt, user_prompt = build_extraction_prompts(
        question,
        report,
        registry,
        available_columns=available_columns,
        available_evidence_ids=available_ev_ids,
    )
    result = invoker.invoke_structured(
        purpose="m2_claim_extraction",
        prompt_version=EXTRACTOR_PROMPT_VERSION,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema=ExtractionResponse,
    )
    if result.parsed is None:
        # Extraction failure leaves report text uncovered -> Coverage forces REVIEW.
        empty_sample = Sample(
            sample_id=sample_id,
            report=report,
            claims=(),
            snapshot=snapshot,
            trace=trace,
        )
        return ExtractionOutcome(
            sample=empty_sample,
            ambiguity_guards=("extraction_failed",),
        )

    has_payment_status = "payment_status" in {c.lower() for c in available_columns}
    claims: list[Claim] = []
    dropped: list[str] = []
    guards: list[str] = []
    cursor = 0

    for draft in result.parsed.claims:
        span = _locate_span(report, draft.text, cursor)
        if span is None:
            # Never fabricate spans; dropping ungrounded claims forces Coverage -> REVIEW.
            dropped.append(draft.claim_id)
            continue
        cursor = max(cursor, span[1])

        metric_id = draft.metric_id
        reported = _normalize_reported(draft.reported) if draft.claim_type != "advice" else {}
        method = draft.method if draft.claim_type != "advice" else None
        method_step = draft.method_step if draft.claim_type != "advice" else None

        if (
            draft.claim_type != "advice"
            and metric_id == "orders_with_payment"
            and _requires_payment_status(question, draft.text)
            and not has_payment_status
        ):
            # Hard semantic guardrail: never conflate "has payment record" with "payment succeeded".
            metric_id = None
            guards.append(f"{draft.claim_id}:payment_status_missing_cannot_route_to_with_payment")

        # Align known metric fields cleanly: missing keys become None (-> UNKNOWN/REVIEW) rather
        # than crashing downstream shape validation, while never fabricating numeric values.
        metric = registry.get(metric_id or "")
        if draft.claim_type != "advice" and metric is not None and reported:
            aligned: dict[str, Decimal | None] = {
                field: reported.get(field) for field in metric.spec.fields
            }
            if any(k in reported for k in metric.spec.fields):
                reported = aligned

        claims.append(
            Claim(
                claim_id=draft.claim_id,
                text=draft.text,
                span=span,
                claim_type=draft.claim_type,
                metric_id=None if draft.claim_type == "advice" else metric_id,
                time_window=draft.time_window,
                unit=draft.unit,
                reported=reported,
                method=method,
                method_step=method_step,
                evidence_ids=tuple(draft.evidence_ids),
            )
        )

    sample = Sample(
        sample_id=sample_id,
        report=report,
        claims=tuple(claims),
        snapshot=snapshot,
        trace=trace,
    )
    return ExtractionOutcome(
        sample=sample,
        dropped_ungrounded=tuple(dropped),
        ambiguity_guards=tuple(guards),
    )
