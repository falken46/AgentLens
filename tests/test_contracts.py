import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentlens.contracts import Claim, Diagnosis, Finding, Step, Trace


def test_claim_validates_span_and_advice_fields():
    with pytest.raises(ValidationError):
        Claim(claim_id="bad", text="abc", span=(5, 3))
    with pytest.raises(ValidationError):
        Claim(claim_id="bad", text="abc", span=(0, 5))
    with pytest.raises(ValidationError):
        Claim(claim_id="adv", text="建议投放", span=(0, 4), claim_type="advice", metric_id="orders")


def test_trace_retains_native_ids_and_rejects_ambiguous_mapping():
    step = Step(index=2, source_ids=("21", "24"), actor="tool")
    assert Trace(trace_id="fin", steps=(step,)).steps[0].source_ids == ("21", "24")
    with pytest.raises(ValidationError):
        Trace(trace_id="fin", steps=(step, step))
    with pytest.raises(ValidationError):
        Step(index=0, source_ids=(), actor="tool")


def test_recovery_requires_a_later_step():
    with pytest.raises(ValidationError):
        Finding(
            sample_id="x",
            claim_id="c",
            check_id="m",
            status="VIOL",
            step=4,
            lifecycle="recovered",
            recovered_by_step=3,
        )


def test_inconclusive_is_distinct_from_failure():
    base = dict(step=None, evidence_ids=(), reason="no evidence")
    assert Diagnosis(category=10, **base) != Diagnosis(category=None, **base)
    with pytest.raises(ValidationError):
        Diagnosis(step=4, category=10, evidence_ids=(), reason="inconclusive")


def test_domain_stays_offline():
    root = Path(__file__).parents[1] / "src" / "agentlens"
    blocked = {"requests", "urllib", "http", "httpx", "aiohttp", "openai", "anthropic"}
    for path in root.rglob("*.py"):
        layer = path.relative_to(root).parts[0]
        if layer in {"llm", "workflow"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                assert name.split(".")[0] not in blocked, path
                assert not name.startswith(("langchain", "langgraph")), path
