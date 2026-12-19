import json
from pathlib import Path

import pytest

from agentlens.evaluation.diff import compare, rejudge
from agentlens.service import verify
from agentlens.storage import load_run, save_run


def test_freeze_and_rejudge_without_upstream(tmp_path, samples, monkeypatch):
    records = tuple(verify(s) for s in samples.values())
    parent = tmp_path / "first"
    run = save_run(records, parent)
    assert {p.name for p in parent.iterdir()} == {
        "manifest.json",
        "check_manifest.json",
        "coverage.json",
        "findings.json",
        "verdict.json",
    }
    original = {p: p.read_bytes() for p in parent.iterdir()}

    def forbidden(*args):
        pytest.fail("Policy-only runs cannot call upstream checks")

    monkeypatch.setattr("agentlens.service.inspect", forbidden)
    frozen = load_run(parent)
    assert frozen == run
    assert frozen.records == records
    simulated = rejudge(frozen, simulate_missing_first=True)
    legacy = save_run(simulated, tmp_path / "simulated", parent=run, simulate_missing_first=True)
    assert legacy.manifest.parent_id == run.manifest.run_id
    assert legacy.manifest.llm_calls == 0
    with pytest.raises(FileExistsError):
        save_run(records, parent)
    assert original == {p: p.read_bytes() for p in parent.iterdir()}

    rows = compare(load_run(tmp_path / "simulated"), frozen)
    assert {row.sample_id for row in rows if row.status == "changed"} == {"E1", "E2", "E5"}
    row = next(row for row in rows if row.sample_id == "E2")
    assert (row.before, row.after, row.module) == ("REVIEW", "BLOCK", "M5")
    assert any((f.check_id, f.observed, f.expected) == ("current", "9", "8") for f in row.evidence)
    assert rejudge(legacy) == run.records


def test_snapshot_and_missing_sample_are_incomparable(samples, tmp_path):
    sample = samples["T06"]
    a = save_run((verify(sample), verify(samples["T01"])), tmp_path / "a")
    b = save_run(
        (verify(sample.model_copy(update={"snapshot": samples["E2"].snapshot})),), tmp_path / "b"
    )
    changes = compare(a, b)
    assert {item.reason for item in changes} == {"missing_sample", "snapshot_hash"}
    assert {item.status for item in changes} == {"incomparable"}


def test_stable_keys_ignore_array_order_and_report_finding_changes(samples, tmp_path):
    original = verify(samples["T01"])
    a = save_run((original,), tmp_path / "a")
    swapped = original.model_copy(update={"findings": original.findings[::-1]})
    b = save_run((swapped,), tmp_path / "b")
    assert compare(a, b)[0].status == "unchanged"
    changed = original.findings[0].model_copy(update={"observed": "99"})
    revised = original.model_copy(update={"findings": (changed, *original.findings[1:])})
    c = save_run((revised,), tmp_path / "c")
    row = compare(a, c)[0]
    assert row.status == "changed"
    assert row.module == "M4"
    assert row.changed_keys == (("numbers", "prior"),)
    dropped = original.model_copy(update={"findings": original.findings[1:]})
    d = save_run((dropped,), tmp_path / "d")
    removed_row = compare(a, d)[0]
    assert removed_row.status == "changed"
    assert removed_row.removed_evidence == (original.findings[0],)


def test_reject_corrupt_or_partial_artifact(samples, tmp_path):
    path = tmp_path / "bad"
    save_run((verify(samples["E2"]),), path)
    (path / "findings.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="findings"):
        load_run(path)


def test_cli_end_to_end(tmp_path, capsys):
    from agentlens.cli import main

    source = Path(__file__).parents[1] / "examples" / "reports.json"
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    assert main(["verify", str(source), "--out", a, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["manifest"]["llm_calls"] == 0
    assert len(result["records"]) == 12
    assert main(["rejudge", a, "--simulate-missing-first", "--out", b]) == 0
    capsys.readouterr()
    assert main(["diff", b, a, "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["changes"]) == 12
    Path(b, "coverage.json").unlink()
    assert main(["diff", b, a, "--json"]) != 0
    assert json.loads(capsys.readouterr().out)["status"] == "incomparable"


def test_bad_input_is_not_a_business_decision(tmp_path, capsys):
    from agentlens.cli import main

    path = tmp_path / "invalid.json"
    path.write_text('[{"ground_truth":"BLOCK"}]', encoding="utf-8")
    assert main(["verify", str(path), "--out", str(tmp_path / "result"), "--json"]) != 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "FAILED" and result["decision"] is None
    assert not (tmp_path / "result").exists()


def test_claim_order_is_not_an_input_change(samples, tmp_path):
    sample = samples["T05"]
    swapped = sample.model_copy(update={"claims": sample.claims[::-1]})
    a = save_run((verify(sample),), tmp_path / "a")
    b = save_run((verify(swapped),), tmp_path / "b")
    assert compare(a, b)[0].status == "unchanged"


def test_incomplete_finding_does_not_take_defaults_during_load(tmp_path, samples):
    from hashlib import sha256

    path = tmp_path / "old"
    save_run((verify(samples["E2"]),), path)
    rows = json.loads((path / "findings.json").read_bytes())
    del rows["E2"][0]["lifecycle"]
    data = json.dumps(rows).encode()
    (path / "findings.json").write_bytes(data)
    manifest = json.loads((path / "manifest.json").read_bytes())
    manifest["checksums"]["findings"] = sha256(data).hexdigest()
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="Incomplete finding"):
        load_run(path)
