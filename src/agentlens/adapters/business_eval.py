"""M1: label-free business evaluation input and prediction contracts (zero label knowledge)."""

from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, TypeAdapter, model_validator

from agentlens.contracts import Contract, Decision, Id, Sample

Scheme = Literal["R", "L", "H"]


class BusinessEvalInput(Contract):
    """Label-free business benchmark item safe for R / L / H inference."""

    sample_id: Id
    question_id: Id
    template_id: Id
    split: Literal["dev", "holdout"]
    question: str
    available_columns: tuple[str, ...] = ("order_id", "payment_id", "order_date")
    sample: Sample
    target_week: int | None = None


class BusinessPrediction(Contract):
    """Label-free prediction record produced by Scheme R, L, or H."""

    sample_id: Id
    scheme: Scheme
    state: Literal["COMPLETED", "FAILED"]
    decision: Decision | None = None
    latency_ms: int = Field(ge=0)
    cost_usd: str = "0.000000"
    retry_count: int = Field(default=0, ge=0)
    timed_out: bool = False
    failure_stage: Literal["extract", "rule", "judge", "runtime"] | None = None
    error: str | None = None

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        if self.state == "FAILED" and self.decision is not None:
            raise ValueError("FAILED prediction must leave decision=None")
        if self.state == "COMPLETED" and self.decision is None:
            raise ValueError("COMPLETED prediction requires a business decision")
        return self


_INPUT_BATCH = TypeAdapter(tuple[BusinessEvalInput, ...])


def load_business_inputs(path: Path) -> tuple[BusinessEvalInput, ...]:
    items = _INPUT_BATCH.validate_json(path.read_text(encoding="utf-8-sig"), strict=True)
    if not items or len({x.sample_id for x in items}) != len(items):
        raise ValueError("Expected nonempty business inputs with unique sample_ids")
    return items


def write_business_predictions_jsonl(predictions: Sequence[BusinessPrediction], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [p.model_dump_json() for p in predictions]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def load_business_predictions_jsonl(path: Path) -> tuple[BusinessPrediction, ...]:
    items: list[BusinessPrediction] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        items.append(BusinessPrediction.model_validate_json(stripped))
    return tuple(items)
