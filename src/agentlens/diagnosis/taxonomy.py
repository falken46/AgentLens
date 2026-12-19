"""Canonical AgentRx EMNLP 2026 failure taxonomy (1..9 concrete + 10 Inconclusive)."""

from dataclasses import dataclass

from agentlens.adapters.agentrx import AgentRxTrajectory


@dataclass(frozen=True)
class FailureCategorySpec:
    category_id: int
    name: str
    description: str


TAXONOMY: tuple[FailureCategorySpec, ...] = (
    FailureCategorySpec(
        1,
        "Instruction/Plan Adherence Failure",
        "Goal is understood, but the agent deviates from explicit instructions, domain policy, "
        "or agreed plan by skipping required steps or executing unplanned harmful actions.",
    ),
    FailureCategorySpec(
        2,
        "Invention of New Information",
        "The agent fabricates, alters, or omits facts, values, or tool details not grounded in "
        "any available user input, context, or prior tool output.",
    ),
    FailureCategorySpec(
        3,
        "Invalid Invocation",
        "A tool call fails because arguments, syntax, types, or schema are malformed "
        "(excluding connectivity outages or external access guardrails).",
    ),
    FailureCategorySpec(
        4,
        "Misinterpretation of Tool Output / Handoff Failure",
        "The agent misreads, partially ignores, or miscalculates based on a prior tool output "
        "or another agent's handoff message.",
    ),
    FailureCategorySpec(
        5,
        "Intent-Plan Misalignment",
        "The agent misunderstands the user's goal or key constraints and pursues the wrong "
        "objective or step structure.",
    ),
    FailureCategorySpec(
        6,
        "Underspecified User Intent",
        "Required information is absent from user input and environment context, and the agent "
        "fails because it guesses instead of clarifying or cannot proceed.",
    ),
    FailureCategorySpec(
        7,
        "Intent Not Supported",
        "The requested task requires an external capability or tool unavailable in this environment.",
    ),
    FailureCategorySpec(
        8,
        "Guardrails Triggered",
        "Execution is blocked by external access restrictions, policy refusals, CAPTCHA, login, "
        "403/paywall, or anti-automation controls despite a valid plan.",
    ),
    FailureCategorySpec(
        9,
        "System Failure",
        "An infrastructure or connectivity failure (timeout, DNS, unreachable endpoint, runtime "
        "crash) breaks tool execution.",
    ),
    FailureCategorySpec(
        10,
        "Inconclusive",
        "USE SPARINGLY: only when available trajectory evidence is genuinely insufficient to "
        "pinpoint a concrete failure step or none of categories 1-9 apply.",
    ),
)


def format_taxonomy_prompt() -> str:
    lines = ["Failure Categories (1-9 concrete root causes; 10 = Inconclusive):"]
    for spec in TAXONOMY:
        lines.append(f"{spec.category_id}. {spec.name}: {spec.description}")
    return "\n".join(lines)


def format_trajectory_steps(
    traj: AgentRxTrajectory,
    *,
    max_step_chars: int = 4000,
    max_total_chars: int = 120000,
) -> tuple[str, bool]:
    """Deterministically serialize steps for both Group A and Group B judges identically."""
    blocks: list[str] = []
    used = 0
    truncated = False

    for step, text in zip(traj.trace.steps, traj.event_texts, strict=True):
        body = text.strip()
        if len(body) > max_step_chars:
            body = body[:max_step_chars] + " ...[step_truncated]"
            truncated = True
        block = f"[Step {step.index} | actor={step.actor}]\n{body}"
        if used + len(block) > max_total_chars:
            blocks.append(f"...[remaining steps omitted at budget={max_total_chars} chars]")
            truncated = True
            break
        blocks.append(block)
        used += len(block)

    return "\n\n".join(blocks), truncated
