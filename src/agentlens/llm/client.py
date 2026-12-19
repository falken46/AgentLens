"""Thin LangChain structured-output adapter supporting DeepSeek and OpenAI-compatible APIs."""

import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Generic, Literal, TypeVar
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, SecretStr

from agentlens.contracts import Contract, Number, Text
from agentlens.llm.accounting import (
    CallRecord,
    CostTracker,
    ModelPricing,
    estimate_cost,
    prompt_digest,
)

T = TypeVar("T", bound=BaseModel)
StructuredMethod = Literal["function_calling", "json_mode", "json_schema"]


class LLMConfig(Contract):
    """Provider-agnostic LLM config. Never embeds raw secrets."""

    model: Text = "deepseek-chat"
    base_url: str | None = "https://api.deepseek.com/v1"
    api_key_env: Text = "AGENTLENS_LLM_API_KEY"
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    timeout_s: float = Field(default=60.0, gt=0.0)
    max_retries: int = Field(default=1, ge=0, le=3)
    structured_method: StructuredMethod = "function_calling"
    max_cost_usd: Number = Decimal("1.00")

    @classmethod
    def from_env(cls) -> "LLMConfig":
        method_raw = os.environ.get("AGENTLENS_LLM_STRUCTURED_METHOD", "function_calling")
        method: StructuredMethod
        if method_raw == "function_calling":
            method = "function_calling"
        elif method_raw == "json_mode":
            method = "json_mode"
        elif method_raw == "json_schema":
            method = "json_schema"
        else:
            raise ValueError(f"Unsupported structured method: {method_raw!r}")
        return cls(
            model=os.environ.get("AGENTLENS_LLM_MODEL", "deepseek-chat"),
            base_url=os.environ.get("AGENTLENS_LLM_BASE_URL", "https://api.deepseek.com/v1"),
            api_key_env="AGENTLENS_LLM_API_KEY",
            structured_method=method,
            max_cost_usd=Decimal(os.environ.get("AGENTLENS_LLM_MAX_COST_USD", "1.00")),
        )


@dataclass(frozen=True)
class StructuredCallResult(Generic[T]):
    parsed: T | None
    record: CallRecord
    raw_text: str | None = None


def _extract_usage(raw_message: object) -> tuple[int, int, str | None]:
    input_tokens = 0
    output_tokens = 0
    usage = getattr(raw_message, "usage_metadata", None)
    if isinstance(usage, Mapping):
        in_val = usage.get("input_tokens", 0)
        out_val = usage.get("output_tokens", 0)
        if isinstance(in_val, int):
            input_tokens = in_val
        if isinstance(out_val, int):
            output_tokens = out_val
    content = getattr(raw_message, "content", None)
    raw_text = content if isinstance(content, str) else (str(content) if content else None)
    return input_tokens, output_tokens, raw_text


class LangChainStructuredClient:
    """Invokes any LangChain chat model with include_raw=True, retries, and cost accounting."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        tracker: CostTracker | None = None,
        pricing: ModelPricing | None = None,
        chat_model: object | None = None,
    ) -> None:
        self.config = config
        self.tracker = tracker or CostTracker(max_cost_usd=config.max_cost_usd)
        self.pricing = pricing
        self._chat_model = chat_model

    def _get_chat_model(self) -> object:
        if self._chat_model is not None:
            return self._chat_model
        api_key = os.environ.get(self.config.api_key_env)
        if not api_key:
            raise ValueError(f"Missing API key in environment variable {self.config.api_key_env!r}")
        self._chat_model = ChatOpenAI(
            model=self.config.model,
            base_url=self.config.base_url,
            api_key=SecretStr(api_key),
            temperature=self.config.temperature,
            timeout=self.config.timeout_s,
            max_retries=0,  # Retries are controlled explicitly here for exact accounting.
        )
        return self._chat_model

    def invoke_structured(
        self,
        *,
        purpose: str,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
    ) -> StructuredCallResult[T]:
        self.tracker.check_budget()
        model = self._get_chat_model()
        builder = getattr(model, "with_structured_output", None)
        if not callable(builder):
            raise TypeError("Configured chat model does not support with_structured_output")
        runnable: Runnable[object, object] = builder(
            schema,
            method=self.config.structured_method,
            include_raw=True,
        )
        messages = [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        digest = prompt_digest(system_prompt, user_prompt)
        call_id = uuid4().hex[:12]

        total_in = 0
        total_out = 0
        last_raw: str | None = None
        last_error: str | None = None
        start = time.perf_counter()

        for attempt in range(self.config.max_retries + 1):
            try:
                response = runnable.invoke(messages)
                if not isinstance(response, Mapping):
                    raise ValueError(f"Expected include_raw dict, got {type(response).__name__}")
                raw_msg = response.get("raw")
                in_tok, out_tok, raw_text = _extract_usage(raw_msg)
                total_in += in_tok
                total_out += out_tok
                last_raw = raw_text
                parsing_error = response.get("parsing_error")
                parsed = response.get("parsed")
                if parsing_error is None and isinstance(parsed, schema):
                    latency_ms = int((time.perf_counter() - start) * 1000)
                    cost = estimate_cost(
                        self.config.model, total_in, total_out, pricing=self.pricing
                    )
                    rec = CallRecord(
                        call_id=call_id,
                        purpose=purpose,
                        model=self.config.model,
                        prompt_version=prompt_version,
                        prompt_hash=digest,
                        temperature=self.config.temperature,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        latency_ms=latency_ms,
                        retry_count=attempt,
                        estimated_cost_usd=str(cost),
                        succeeded=True,
                        raw_excerpt=raw_text[:200] if raw_text else None,
                    )
                    self.tracker.record(rec)
                    return StructuredCallResult(parsed=parsed, record=rec, raw_text=raw_text)
                last_error = str(parsing_error or "Parsed payload did not match target schema")
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"

        latency_ms = int((time.perf_counter() - start) * 1000)
        cost = estimate_cost(self.config.model, total_in, total_out, pricing=self.pricing)
        rec = CallRecord(
            call_id=call_id,
            purpose=purpose,
            model=self.config.model,
            prompt_version=prompt_version,
            prompt_hash=digest,
            temperature=self.config.temperature,
            input_tokens=total_in,
            output_tokens=total_out,
            latency_ms=latency_ms,
            retry_count=self.config.max_retries,
            estimated_cost_usd=str(cost),
            succeeded=False,
            error=last_error,
            raw_excerpt=last_raw[:200] if last_raw else None,
        )
        self.tracker.record(rec)
        return StructuredCallResult(parsed=None, record=rec, raw_text=last_raw)
