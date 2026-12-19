"""M4: Group A (baseline) vs Group B (baseline + auditable violation log) LLM judge."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, model_validator

from agentlens.adapters.agentrx import AgentRxTrajectory
from agentlens.claims.extractor import StructuredInvoker
from agentlens.contracts import Contract, Diagnosis, Id, Index
from agentlens.diagnosis.constraints import ConstraintSynthesisResult, format_violation_log
from agentlens.diagnosis.taxonomy import format_taxonomy_prompt, format_trajectory_steps

JUDGE_PROMPT_VERSION = "agentrx-judge-v1"


class PredictionRecord(Contract):
    """3-state prediction record separating predicted, inconclusive (Cat 10), and failed."""

    trajectory_id: Id
    group: Literal["A", "B", "C"]
    trial_round: Annotated[int, Field(ge=1)] = 1
    outcome: Literal["predicted", "inconclusive", "failed"]
    step: Index | None = None
    category: Annotated[int, Field(ge=1, le=10)] | None = None
    reason: str | None = None
    error: str | None = None
    evidence_ids: tuple[str, ...] = ()
    truncated: bool = False

    @model_validator(mode="after")
    def validate_three_states(self) -> Self:
        if self.outcome == "predicted":
            if self.step is None or self.category is None or self.category == 10:
                raise ValueError("predicted outcome requires a concrete step and category 1..9")
        elif self.outcome == "inconclusive":
            if self.step is not None or self.category != 10:
                raise ValueError("inconclusive outcome requires step=None and category=10")
        elif self.step is not None or self.category is not None:
            raise ValueError("failed outcome requires step=None and category=None")
        return self

    def to_diagnosis(self) -> Diagnosis:
        return Diagnosis(
            step=self.step,
            category=self.category,
            evidence_ids=self.evidence_ids,
            reason=(self.reason or self.error or self.outcome).strip() or self.outcome,
            recovered=False,
        )


class _JudgeDraft(BaseModel):
    step: int | None = None
    category: int = Field(ge=1, le=10)
    reason: str = Field(min_length=1)


def build_judge_prompts(
    traj: AgentRxTrajectory,
    *,
    group: Literal["A", "B", "C"],
    violation_result: ConstraintSynthesisResult | None = None,
) -> tuple[str, str, bool]:
    """Construct identical baseline prompts for A and B, differing ONLY in B's violation log."""
    if group == "A" and violation_result is not None:
        raise ValueError("Group A baseline must NEVER receive violation evidence")
    formatted_steps, truncated = format_trajectory_steps(traj)
    taxonomy = format_taxonomy_prompt()

    system_prompt = (
        "You are an expert root-cause failure attribution judge for AI agent trajectories.\n"
        "ROOT-CAUSE DETECTION ALGORITHM:\n"
        "1. Scan the trajectory from Step 1 onward to identify failure points.\n"
        "2. For each failure, check whether subsequent steps resolved/recovered from it.\n"
        "3. Do NOT mechanically pick an early error that was later recovered.\n"
        "4. Output the FIRST UNRECOVERED CRITICAL FAILURE step (1-based) and its category (1-9).\n"
        "5. Only if the evidence is genuinely insufficient or none of 1-9 apply, output "
        "category = 10 (Inconclusive) and step = null.\n\n"
        f"{taxonomy}"
    )

    user_parts = [
        f"Trajectory ID: {traj.trajectory_id}",
        f"Total Steps: {len(traj.trace.steps)}",
        f"Task Instruction: {traj.instruction or '(see step 1)'}",
        f"Trajectory:\n{formatted_steps}",
    ]
    if group in {"B", "C"} and violation_result is not None:
        user_parts.append(
            "ADDITIONAL AUDITED EVIDENCE (evaluate critically; recovered violations are NOT root "
            "causes):\n" + format_violation_log(violation_result)
        )

    return system_prompt, "\n\n".join(user_parts), truncated


def run_judge(
    traj: AgentRxTrajectory,
    invoker: StructuredInvoker,
    *,
    group: Literal["A", "B", "C"],
    trial_round: int = 1,
    violation_result: ConstraintSynthesisResult | None = None,
) -> PredictionRecord:
    """Invoke the judge and strictly normalize into predicted / inconclusive / failed."""
    system_prompt, user_prompt, truncated = build_judge_prompts(
        traj, group=group, violation_result=violation_result
    )
    response = invoker.invoke_structured(
        purpose=f"agentrx_judge_group_{group}",
        prompt_version=JUDGE_PROMPT_VERSION,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema=_JudgeDraft,
    )
    if response.parsed is None:
        return PredictionRecord(
            trajectory_id=traj.trajectory_id,
            group=group,
            trial_round=trial_round,
            outcome="failed",
            error="llm_call_or_parse_failed",
            truncated=truncated,
        )

    draft = response.parsed
    max_step = len(traj.trace.steps)

    if draft.category == 10:
        return PredictionRecord(
            trajectory_id=traj.trajectory_id,
            group=group,
            trial_round=trial_round,
            outcome="inconclusive",
            step=None,
            category=10,
            reason=draft.reason.strip(),
            truncated=truncated,
        )

    if draft.step is None or draft.step < 1 or draft.step > max_step:
        return PredictionRecord(
            trajectory_id=traj.trajectory_id,
            group=group,
            trial_round=trial_round,
            outcome="failed",
            step=None,
            category=None,
            error=f"step_out_of_bounds:{draft.step} (valid 1..{max_step})",
            truncated=truncated,
        )

    evidence_ids: tuple[str, ...] = (f"event-{draft.step}",)
    if violation_result is not None:
        cited = tuple(
            dict.fromkeys(
                [
                    *evidence_ids,
                    *(v.evidence_id for v in violation_result.violations if v.step == draft.step),
                ]
            )
        )
        evidence_ids = cited

    return PredictionRecord(
        trajectory_id=traj.trajectory_id,
        group=group,
        trial_round=trial_round,
        outcome="predicted",
        step=draft.step,
        category=draft.category,
        reason=draft.reason.strip(),
        evidence_ids=evidence_ids,
        truncated=truncated,
    )
