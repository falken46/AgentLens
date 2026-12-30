"""Run the public growth example against small, local fin-bundle-v1 inputs."""

import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/check_fin_growth.py"


def write_bundle(folder: Path, prior: str | None, current: str) -> None:
    common = dict(session_id="s1", parent_session_id=None, turn=1)
    events = [
        dict(index=1, seq=1, type="session_start", **common),
        dict(index=2, seq=2, type="tool_finished", tool="query_financials", ok=True, **common),
    ]
    rows = [
        dict(entity="e1", report_date="2017-12-31", revenue=prior),
        dict(entity="e1", report_date="2018-12-31", revenue=current),
    ]
    facts = dict(financials=[dict(index=2, rows=rows)], number_checks=[])
    parts = {
        "evidence.json": json.dumps(facts),
        "task.json": json.dumps({"question": "hidden question"}),
        "answer.md": "hidden answer",
        "trace.jsonl": "\n".join(map(json.dumps, events)),
        "budget.json": "[]",
        "checkpoints.jsonl": "",
    }
    for name, text in parts.items():
        (folder / name).write_bytes(text.encode())
    manifest = dict(
        version="fin-bundle-v1",
        run_id="a" * 32,
        snapshot=None,
        counts=dict(
            events=2, sessions=1, queries=1, rows=2, checks=0, budget_pairs=0, checkpoints=0
        ),
        missing=["budget", "checkpoints", "number_checks", "snapshot"],
        sha256={name: sha256(text.encode()).hexdigest() for name, text in parts.items()},
    )
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def run_example(folder: Path) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(EXAMPLE), str(folder)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    for private in ("hidden", "a" * 32, str(folder)):
        assert private not in result.stdout + result.stderr
    return result


@pytest.mark.parametrize(
    ("current", "match", "other"), [("1000000", "25", "20"), ("960000", "20", "25")]
)
def test_growth_uses_both_periods(tmp_path: Path, current: str, match: str, other: str) -> None:
    write_bundle(tmp_path, "800000", current)
    result = run_example(tmp_path)
    assert result.returncode == 0 and not result.stderr
    assert f"复算增幅 {match}.00%" in result.stdout
    assert f"一致    {match}.00%" in result.stdout.splitlines()
    assert f"不一致  {other}.00%" in result.stdout.splitlines()


@pytest.mark.parametrize("prior", [None, "0"])
def test_growth_requires_a_nonzero_base(tmp_path: Path, prior: str | None) -> None:
    write_bundle(tmp_path, prior, "1000000")
    result = run_example(tmp_path)
    assert result.returncode == 2 and not result.stdout
    assert "无法复算" in result.stderr


def test_growth_rejects_invalid_bundle(tmp_path: Path) -> None:
    write_bundle(tmp_path, "800000", "1000000")
    (tmp_path / "evidence.json").write_bytes(b"{}")
    result = run_example(tmp_path)
    assert result.returncode == 2 and not result.stdout
    assert "无法核验" in result.stderr
