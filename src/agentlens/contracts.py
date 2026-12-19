"""Shared value objects. Domain code never receives SDK objects or scoring labels."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

Id = Annotated[str, Field(min_length=1, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")]
Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
Index = Annotated[int, Field(ge=1)]
Count = Annotated[int, Field(ge=0)]
Span = tuple[Count, Index]
CheckKey = tuple[str, str]
Status = Literal["SAT", "VIOL", "UNKNOWN", "SKIP"]
Decision = Literal["PASS", "REVIEW", "BLOCK"]


def _decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Use a decimal string or null")
    try:
        return Decimal(value)
    except ArithmeticError as error:
        raise ValueError("Invalid decimal") from error


Number = Annotated[Decimal, BeforeValidator(_decimal), Field(allow_inf_nan=False)]
Pair = tuple[Number | None, Number | None]


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


class Step(Contract):
    index: Index
    source_ids: Annotated[tuple[Text, ...], Field(min_length=1)]
    actor: Text
    tool: str | None = None
    input_ref: str | None = None
    output_ref: str | None = None
    sql: str | None = None


class Evidence(Contract):
    evidence_id: Id
    source: Text
    version: Text
    locator: Text
    summary: str
    content_hash: Text


class Trace(Contract):
    trace_id: Id
    steps: tuple[Step, ...]
    evidence: tuple[Evidence, ...] = ()

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        indices = [step.index for step in self.steps]
        ids = [e.evidence_id for e in self.evidence]
        if indices != sorted(set(indices)) or len(ids) != len(set(ids)):
            raise ValueError("Expected ordered unique step indices and unique evidence ids")
        return self


class Claim(Contract):
    claim_id: Id
    text: Text
    span: Span
    claim_type: Literal["numeric", "derived", "advice"] = "numeric"
    metric_id: Id | None = None
    time_window: str | None = None
    unit: str | None = None
    reported: dict[Id, Number | None] = Field(default_factory=dict)
    method: Id | None = None
    method_step: Index | None = None
    evidence_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_claim(self) -> Self:
        left, right = self.span
        if left >= right or right - left != len(self.text):
            raise ValueError(f"Claim {self.claim_id} span must match text length")
        if self.claim_type == "advice" and (
            self.metric_id is not None
            or self.reported
            or self.method is not None
            or self.method_step is not None
        ):
            raise ValueError(f"Advice claim {self.claim_id} cannot carry metric or method fields")
        return self


class Snapshot(Contract):
    """Appendix C. Counts are payments per order. None means no evidence."""

    prior: tuple[Count, ...] | None = None
    current: tuple[Count, ...] | None = None
    revenue: Pair | None = None
    roe: Pair | None = None


class Sample(Contract):
    sample_id: Id
    report: Text
    claims: tuple[Claim, ...]
    snapshot: Snapshot
    trace: Trace | None = None

    @model_validator(mode="after")
    def validate_claims(self) -> Self:
        if len({c.claim_id for c in self.claims}) != len(self.claims):
            raise ValueError("Duplicate claim_id")
        step_indices = {s.index for s in self.trace.steps} if self.trace else None
        for claim in self.claims:
            left, right = claim.span
            if right > len(self.report) or self.report[left:right] != claim.text:
                raise ValueError(f"Claim {claim.claim_id} does not match its report span")
            if (
                step_indices is not None
                and claim.method_step is not None
                and claim.method_step not in step_indices
            ):
                raise ValueError(
                    f"Claim {claim.claim_id} references unknown trace step {claim.method_step}"
                )
        return self


class MutationRule(Contract):
    op: Literal["M-A", "M-B", "M-C"]
    delta: int


class MetricSpec(Contract):
    metric_id: Id
    version: Text
    entity: Text
    grain: Text
    time_column: Text
    allowed_sources: tuple[str, ...]
    fields: Annotated[tuple[Id, ...], Field(min_length=1)]
    method: Id
    incompatible_methods: tuple[Id, ...] = ()
    mutations: tuple[MutationRule, ...] = ()
    rounding: Literal["ROUND_HALF_UP"] = "ROUND_HALF_UP"
    zero_policy: Literal["unknown_growth"] = "unknown_growth"


class CheckManifest(Contract):
    sample_id: Id
    required_checks: tuple[CheckKey, ...]
    rule_versions: dict[str, str]

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        if len(set(self.required_checks)) != len(self.required_checks):
            raise ValueError("Duplicate required check")
        return self


class Coverage(Contract):
    sample_id: Id
    total_key_spans: Count
    covered_spans: tuple[Span, ...]
    uncovered_spans: tuple[Span, ...]

    @model_validator(mode="after")
    def complete_counts(self) -> Self:
        spans = self.covered_spans + self.uncovered_spans
        if self.total_key_spans != len(spans) or any(a >= b for a, b in spans):
            raise ValueError("Inconsistent coverage")
        return self


class Finding(Contract):
    schema_version: Literal["finding-2"] = "finding-2"
    sample_id: Id
    claim_id: Text
    check_id: Text
    status: Status
    lifecycle: Literal["active", "recovered"] = "active"
    recovered_by_step: Index | None = None
    expected: str | None = None
    observed: str | None = None
    step: Index | None = None
    evidence_ids: tuple[str, ...] = ()
    reason: str | None = None

    @property
    def key(self) -> CheckKey:
        return self.claim_id, self.check_id

    @model_validator(mode="after")
    def validate_recovery(self) -> Self:
        if (self.lifecycle == "recovered") != (self.recovered_by_step is not None):
            raise ValueError("Only recovered findings must name a recovery step")
        if self.step and self.recovered_by_step and self.recovered_by_step <= self.step:
            raise ValueError("Recovery must follow the violation")
        return self


class Verdict(Contract):
    decision: Decision
    claims: dict[str, Decision]


class Record(Contract):
    sample_id: Id
    input_hash: str
    snapshot_hash: str
    check_manifest: CheckManifest
    coverage: Coverage
    findings: tuple[Finding, ...]
    verdict: Verdict


class Diagnosis(Contract):
    step: Index | None
    category: Annotated[int, Field(ge=1, le=10)] | None
    evidence_ids: tuple[str, ...]
    reason: Text
    recovered: bool = False

    @model_validator(mode="after")
    def validate_category(self) -> Self:
        if self.category in (10, None) and self.step is not None:
            raise ValueError("An inconclusive or failed diagnosis cannot name a step")
        return self


class Review(Contract):
    review_id: Id
    run_id: Id
    reviewer: Text
    action: Text
    rationale: Text
    created_at: datetime
