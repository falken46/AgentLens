"""M4: trajectory constraint synthesis, auditable violation checks, and recovery modeling."""

from typing import Literal

from pydantic import BaseModel, Field

from agentlens.adapters.agentrx import AgentRxTrajectory
from agentlens.claims.extractor import StructuredInvoker
from agentlens.contracts import Contract, Finding, Id, Index, Text
from agentlens.diagnosis.taxonomy import format_trajectory_steps

CONSTRAINT_PROMPT_VERSION = "agentrx-constraints-v2"


class ConstraintSpec(Contract):
    constraint_id: Id
    scope: Literal["global", "dynamic"]
    applies_when: Text
    assertion: Text


class ViolationEvidence(Contract):
    constraint_id: Id
    step: Index
    evidence_id: Text
    status: Literal["VIOL", "UNKNOWN"] = "VIOL"
    lifecycle: Literal["active", "recovered"] = "active"
    recovered_by_step: Index | None = None
    summary: Text


class ConstraintSynthesisResult(Contract):
    trajectory_id: Id
    prompt_version: Text
    constraints: tuple[ConstraintSpec, ...]
    violations: tuple[ViolationEvidence, ...]
    dropped_invalid_steps: int = Field(default=0, ge=0)
    truncated: bool = False
    succeeded: bool = True

    def to_findings(self) -> tuple[Finding, ...]:
        """Bridge AgentRx violation evidence into the unified Finding contract (D14)."""
        return tuple(
            Finding(
                sample_id=self.trajectory_id,
                claim_id="trajectory",
                check_id=f"{v.constraint_id}@step-{v.step}",
                status=v.status,
                lifecycle=v.lifecycle,
                recovered_by_step=v.recovered_by_step,
                step=v.step,
                evidence_ids=(v.evidence_id,),
                reason=v.summary,
            )
            for v in self.violations
        )


class _ConstraintDraft(BaseModel):
    constraint_id: str = Field(min_length=1)
    scope: Literal["global", "dynamic"] = "dynamic"
    applies_when: str = Field(min_length=1)
    assertion: str = Field(min_length=1)


class _ViolationDraft(BaseModel):
    constraint_id: str = Field(min_length=1)
    step: int
    status: Literal["VIOL", "UNKNOWN"] = "VIOL"
    recovered_by_step: int | None = None
    summary: str = Field(min_length=1)


class _ConstraintResponse(BaseModel):
    constraints: list[_ConstraintDraft] = Field(default_factory=list)
    violations: list[_ViolationDraft] = Field(default_factory=list)


def _safe_id(raw: str, fallback: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in raw.strip())
    if not cleaned or not cleaned[0].isalnum():
        return fallback
    return cleaned


def build_constraint_prompts(traj: AgentRxTrajectory) -> tuple[str, str, bool]:
    formatted_steps, truncated = format_trajectory_steps(traj)
    system_prompt = (
        "You are an execution-trajectory constraint auditor (AgentRx).\n"
        "Given a failed agent trajectory:\n"
        "1. Synthesize concise global and dynamic behavioral constraints implied by the user "
        "task, tool outputs, and agent handoffs.\n"
        "2. Audit each step against applicable constraints and emit ONLY high-signal violations: "
        "concrete misreadings of tool output, fabricated/ungrounded claims, hard guardrail/infra "
        "failures, or unrecovered loops.\n"
        "3. Do NOT flag benign initial exploratory actions (such as an initial search query or "
        "first page visit) as active violations merely because the final answer was not yet found.\n"
        "4. Crucial: if a violation at step S was subsequently fixed or resolved by a later "
        "step R > S, set recovered_by_step = R; otherwise set recovered_by_step = null.\n"
        "5. Only cite valid 1-based step numbers that actually appear in the trajectory."
    )
    user_prompt = (
        f"Trajectory ID: {traj.trajectory_id}\n"
        f"Total Steps: {len(traj.trace.steps)}\n"
        f"Task Instruction: {traj.instruction or '(see step 1)'}\n\n"
        f"Trajectory:\n{formatted_steps}"
    )
    return system_prompt, user_prompt, truncated


def synthesize_and_check_constraints(
    traj: AgentRxTrajectory,
    invoker: StructuredInvoker,
) -> ConstraintSynthesisResult:
    """Generate trajectory-level constraints and validated violation evidence (Group B)."""
    system_prompt, user_prompt, truncated = build_constraint_prompts(traj)
    response = invoker.invoke_structured(
        purpose="agentrx_constraint_check",
        prompt_version=CONSTRAINT_PROMPT_VERSION,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema=_ConstraintResponse,
    )
    if response.parsed is None:
        return ConstraintSynthesisResult(
            trajectory_id=traj.trajectory_id,
            prompt_version=CONSTRAINT_PROMPT_VERSION,
            constraints=(),
            violations=(),
            truncated=truncated,
            succeeded=False,
        )

    max_step = len(traj.trace.steps)
    evidence_by_step = {
        step.index: step.output_ref or f"event-{step.index}" for step in traj.trace.steps
    }

    constraints: list[ConstraintSpec] = []
    seen_cids: set[str] = set()
    for idx, c in enumerate(response.parsed.constraints, start=1):
        cid = _safe_id(c.constraint_id, f"C{idx}")
        if cid in seen_cids:
            cid = f"{cid}_{idx}"
        seen_cids.add(cid)
        if not c.applies_when.strip() or not c.assertion.strip():
            continue
        constraints.append(
            ConstraintSpec(
                constraint_id=cid,
                scope=c.scope,
                applies_when=c.applies_when.strip(),
                assertion=c.assertion.strip(),
            )
        )

    violations: list[ViolationEvidence] = []
    dropped = 0
    for idx, v in enumerate(response.parsed.violations, start=1):
        if v.step < 1 or v.step > max_step or not v.summary.strip():
            dropped += 1
            continue
        cid = _safe_id(v.constraint_id, f"V{idx}")
        rec_step = v.recovered_by_step
        if rec_step is not None and v.step < rec_step <= max_step:
            lifecycle: Literal["active", "recovered"] = "recovered"
        else:
            lifecycle = "active"
            rec_step = None
        violations.append(
            ViolationEvidence(
                constraint_id=cid,
                step=v.step,
                evidence_id=evidence_by_step[v.step],
                status=v.status,
                lifecycle=lifecycle,
                recovered_by_step=rec_step,
                summary=v.summary.strip(),
            )
        )

    violations.sort(key=lambda item: (item.step, item.constraint_id))
    return ConstraintSynthesisResult(
        trajectory_id=traj.trajectory_id,
        prompt_version=CONSTRAINT_PROMPT_VERSION,
        constraints=tuple(constraints),
        violations=tuple(violations),
        dropped_invalid_steps=dropped,
        truncated=truncated,
        succeeded=True,
    )


def format_violation_log(result: ConstraintSynthesisResult) -> str:
    """Render auditable violation evidence with explicit active vs recovered markers."""
    if not result.violations:
        return "No concrete constraint violations were flagged by the automated checker."
    lines = ["Audited Constraint Violations (every entry cites an observed trajectory event):"]
    for v in result.violations:
        tag = (
            f"RECOVERED at step {v.recovered_by_step}"
            if v.lifecycle == "recovered"
            else "ACTIVE (unrecovered)"
        )
        lines.append(
            f"- Step {v.step} [{v.evidence_id}] | {v.constraint_id} | {v.status} | {tag}: "
            f"{v.summary}"
        )
    return "\n".join(lines)
