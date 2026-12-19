"""Token, latency, retry, and USD budget accounting for external LLM calls."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256

from agentlens.contracts import Contract, Text

_MILLION = Decimal("1000000")


class BudgetExceededError(RuntimeError):
    """Raised before dispatching a model request once cumulative cost hits the ceiling."""


@dataclass(frozen=True)
class ModelPricing:
    """USD per 1M tokens (input, output)."""

    input_per_million: Decimal
    output_per_million: Decimal


DEFAULT_PRICING: dict[str, ModelPricing] = {
    "deepseek-chat": ModelPricing(Decimal("0.27"), Decimal("1.10")),
    "deepseek-reasoner": ModelPricing(Decimal("0.55"), Decimal("2.19")),
    "gemini-2.5-flash": ModelPricing(Decimal("0.15"), Decimal("0.60")),
    "gpt-4o-mini": ModelPricing(Decimal("0.15"), Decimal("0.60")),
}


class CallRecord(Contract):
    call_id: Text
    purpose: Text
    model: Text
    prompt_version: Text
    prompt_hash: Text
    temperature: float
    input_tokens: int
    output_tokens: int
    latency_ms: int
    retry_count: int
    estimated_cost_usd: str
    succeeded: bool
    error: str | None = None
    raw_excerpt: str | None = None


def prompt_digest(system_prompt: str, user_prompt: str) -> str:
    payload = f"{system_prompt}\n---\n{user_prompt}".encode()
    return sha256(payload).hexdigest()


def estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    pricing: ModelPricing | None = None,
) -> Decimal:
    rates = pricing or DEFAULT_PRICING.get(model, ModelPricing(Decimal("0.50"), Decimal("1.50")))
    raw = (
        Decimal(input_tokens) * rates.input_per_million
        + Decimal(output_tokens) * rates.output_per_million
    ) / _MILLION
    return raw.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


class CostTracker:
    """In-memory ledger enforcing a hard USD budget ceiling across a run or experiment."""

    def __init__(self, max_cost_usd: Decimal = Decimal("1.00")) -> None:
        if max_cost_usd < 0:
            raise ValueError("max_cost_usd must be non-negative")
        self.max_cost_usd = max_cost_usd
        self._records: list[CallRecord] = []
        self._total_cost = Decimal("0")

    @property
    def records(self) -> tuple[CallRecord, ...]:
        return tuple(self._records)

    @property
    def total_calls(self) -> int:
        return len(self._records)

    @property
    def total_cost_usd(self) -> Decimal:
        return self._total_cost

    @property
    def total_input_tokens(self) -> int:
        return sum(r.input_tokens for r in self._records)

    @property
    def total_output_tokens(self) -> int:
        return sum(r.output_tokens for r in self._records)

    def check_budget(self) -> None:
        if self._total_cost >= self.max_cost_usd:
            raise BudgetExceededError(
                f"LLM budget exceeded: spent ${self._total_cost} >= ceiling ${self.max_cost_usd}"
            )

    def record(self, item: CallRecord) -> None:
        self._records.append(item)
        self._total_cost += Decimal(item.estimated_cost_usd)
