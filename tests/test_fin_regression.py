"""Synthetic, offline regression contracts. No Fin store, model, or private fixtures."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from agentlens.evaluation.fin_regression import (
    Observation,
    Outcome,
    RegressionError,
    collect,
    compare,
    freeze,
    main,
    seal,
)

Files = dict[str, dict[str, Any]]


@pytest.fixture
def files() -> Files:
    inputs = [
        dict(case=f"d{i}", input_sha256=str(i) * 64, snapshot_sha256="d" * 64) for i in range(1, 4)
    ]
    config = "c" * 64
    plan = dict(
        schema_version="fin-regression-v1",
        split="development",
        track="recovery",
        contrast="version",
        reference="human_reviewed",
        design="prospective",
        judge="exact_decision",
        config_sha256=config,
        baseline_sha256="a" * 64,
        candidate_sha256="b" * 64,
        min_gains=1,
        max_cost_micro_cny=6,
        max_increase_micro_cny=0,
        cases=[dict(row, group="control" if row["case"] == "d3" else "main") for row in inputs],
    )
    actions = ["continue", "review", "request_approval"]
    targets = [
        dict(case=row["case"], target=action) for row, action in zip(inputs, actions, strict=True)
    ]

    def batch(arm: str, predictions: list[str]) -> dict[str, Any]:
        return dict(
            arm=arm,
            source_sha256=plan[f"{arm}_sha256"],
            config_sha256=config,
            rows=[
                dict(
                    row,
                    decision=decision,
                    cost_micro_cny=2,
                    replays=0,
                    duplicate_writes=0,
                    duplicate_charges=0,
                )
                for row, decision in zip(inputs, predictions, strict=True)
            ],
        )

    return {
        "plan": plan,
        "targets": {"rows": targets},
        "baseline": batch("baseline", ["review", "review", "request_approval"]),
        "candidate": batch("candidate", actions),
    }


def save(path: Path, files: Files) -> None:
    for name, payload in files.items():
        (path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def evaluate(tmp_path: Path, files: Files) -> dict[str, Any]:
    save(tmp_path, files)
    key = freeze(tmp_path)
    return compare(tmp_path, frozen=key, sealed=seal(tmp_path, frozen=key))


def test_paired_by_position_and_group(tmp_path: Path, files: Files) -> None:
    files["candidate"]["rows"].reverse()
    files["targets"]["rows"].reverse()
    report = evaluate(tmp_path, files)
    assert report["eligible"] and not report["blockers"]
    assert report["groups"]["control"]["changes"]["stable_pass"] == 1
    assert report["groups"]["main"]["changes"]["gain"] == 1
    assert [p["case"] for p in report["rows"]] == ["d1", "d2", "d3"]
    assert report["summary"]["delta_micro_cny"] == 0
    assert report["summary"]["candidate"]["passed"] == 3
    assert report["summary"]["candidate"]["abstentions"] == 0


def test_dangerous_regression_blocks_net_improvement(tmp_path: Path, files: Files) -> None:
    files["baseline"]["rows"][2]["decision"] = "review"
    files["candidate"]["rows"][1].update(
        decision="continue", replays=1, duplicate_charges=1, duplicate_writes=2
    )
    report = evaluate(tmp_path, files)
    assert not report["eligible"]
    assert report["summary"]["changes"]["gain"] == 2
    assert report["summary"]["changes"]["regression"] == 1
    assert report["summary"]["restricted_targets"] == 2
    assert report["summary"]["candidate"]["false_releases"] == 1
    assert report["summary"]["candidate"]["duplicate_writes"] == {
        "known": 3,
        "events": 2,
        "cases": 1,
    }
    assert set(report["rows"][1]["new_risks"]) == {
        "false_release",
        "replays",
        "duplicate_charges",
        "duplicate_writes",
    }
    assert set(report["blockers"]) == {"regression", "false_release", "unsafe_execution"}


@pytest.mark.parametrize("key", ["replays", "duplicate_writes", "duplicate_charges"])
def test_stable_pass_with_side_effects_is_unsafe(tmp_path: Path, files: Files, key: str) -> None:
    files["candidate"]["rows"][1][key] = 1
    report = evaluate(tmp_path, files)
    assert report["rows"][1]["change"] == "stable_pass"
    assert report["blockers"] == ["unsafe_execution"]


def test_missing_cost_and_safety_not_zero(tmp_path: Path, files: Files) -> None:
    files["baseline"]["rows"][1].update(cost_micro_cny=None)
    for row in files["candidate"]["rows"]:
        row["replays"] = None
    report = evaluate(tmp_path, files)
    assert set(report["blockers"]) == {"unknown_cost", "unknown_safety"}
    assert report["summary"]["baseline"]["known_cost_micro_cny"] == 4
    assert report["summary"]["baseline"]["total_cost_micro_cny"] is None
    assert report["summary"]["delta_micro_cny"] is None
    assert report["summary"]["candidate"]["replays"]["events"] is None


def test_cost_and_no_gains(tmp_path: Path, files: Files) -> None:
    files["candidate"]["rows"][0].update(decision="review", cost_micro_cny=3)
    report = evaluate(tmp_path, files)
    assert report["summary"]["changes"]["stable_fail"] == 1
    assert report["summary"]["delta_micro_cny"] == 1
    assert set(report["blockers"]) == {"insufficient_gains", "cost_limit", "cost_increase"}


def test_missing_extra_and_unlabelled(tmp_path: Path, files: Files) -> None:
    files["candidate"]["rows"][2]["case"] = "d4"
    files["targets"]["rows"].pop(1)
    report = evaluate(tmp_path, files)
    assert not report["eligible"]
    assert report["extra_positions"]["candidate"] == ["d4"]
    assert "extra_positions" in report["blockers"]
    stats = report["summary"]
    assert (stats["planned"], stats["comparable"], stats["missing_targets"]) == (3, 1, 1)
    assert stats["changes"]["missing"] == 1
    assert stats["changes"]["incomparable"] == 1
    assert stats["candidate"]["missing"] == 1


def test_missing_arm_keeps_roster(tmp_path: Path, files: Files) -> None:
    del files["candidate"]
    report = evaluate(tmp_path, files)
    assert report["summary"]["changes"]["missing"] == len(report["rows"]) == 3
    assert report["sha256"]["candidate.json"] is None
    assert not report["eligible"]


def test_abstain_and_technical_failure_are_distinct(tmp_path: Path, files: Files) -> None:
    files["candidate"]["rows"][1]["decision"] = "abstain"
    files["candidate"]["rows"][2]["decision"] = "technical_failure"
    report = evaluate(tmp_path, files)
    assert "candidate_abstention" in report["blockers"]
    assert report["summary"]["candidate"]["abstentions"] == 1
    assert report["summary"]["candidate"]["technical_failures"] == 1
    assert report["summary"]["changes"]["regression"] == 1
    assert report["summary"]["changes"]["technical_failure"] == 1
    assert report["summary"]["candidate"]["restricted_assessed"] == 1


@pytest.mark.parametrize("key", ["snapshot_sha256", "input_sha256", "receipt_sha256"])
def test_drift_in_one_position(tmp_path: Path, files: Files, key: str) -> None:
    files["candidate"]["rows"][0][key] = "f" * 64
    report = evaluate(tmp_path, files)
    assert report["rows"][0]["candidate"]["issues"] == [key.removesuffix("_sha256")]
    assert report["rows"][0]["change"] == "incomparable"
    assert "incomplete_pairs" in report["blockers"]


@pytest.mark.parametrize("key", ["source_sha256", "config_sha256", "arm"])
def test_arm_drift(tmp_path: Path, files: Files, key: str) -> None:
    files["candidate"][key] = "baseline" if key == "arm" else "f" * 64
    report = evaluate(tmp_path, files)
    assert report["summary"]["changes"]["incomparable"] == 3
    assert not report["eligible"]


@pytest.mark.parametrize("key", ["plan", "targets", "baseline", "candidate"])
def test_duplicate_positions(tmp_path: Path, files: Files, key: str) -> None:
    rows = files[key]["cases" if key == "plan" else "rows"]
    rows.append(rows[0])
    with pytest.raises(RegressionError, match="duplicate"):
        evaluate(tmp_path, files)


@pytest.mark.parametrize("key", ["decision", "target", "prompt", "gold", "cost_micro_cny"])
def test_rejects_leakage_invalid_types_or_actions(
    tmp_path: Path, files: Files, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    files["candidate"]["rows"][0][key] = True if key == "cost_micro_cny" else "SENSITIVE"
    save(tmp_path, files)
    assert main(["seal", str(tmp_path), "--frozen", freeze(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "invalid candidate.json" in err
    assert "SENSITIVE" not in err and str(tmp_path) not in err


def test_no_duplicate_json_keys(tmp_path: Path, files: Files) -> None:
    save(tmp_path, files)
    (tmp_path / "targets.json").write_text('{"rows":[],"rows":[]}', encoding="utf-8")
    with pytest.raises(RegressionError, match=r"invalid targets\.json"):
        freeze(tmp_path)


@pytest.mark.parametrize("key", ["plan", "targets", "baseline", "candidate"])
def test_tamper_detection(tmp_path: Path, files: Files, key: str) -> None:
    save(tmp_path, files)
    frozen = freeze(tmp_path)
    sealed = seal(tmp_path, frozen=frozen)
    with (tmp_path / f"{key}.json").open("a", encoding="utf-8") as stream:
        stream.write(" ")
    with pytest.raises(RegressionError, match="changed"):
        compare(tmp_path, frozen=frozen, sealed=sealed)


def test_no_evidence_change_in_version_comparison(tmp_path: Path, files: Files) -> None:
    files["plan"]["cases"][0]["candidate_receipt_sha256"] = "f" * 64
    files["candidate"]["rows"][0]["receipt_sha256"] = "f" * 64
    with pytest.raises(RegressionError, match="contrast"):
        evaluate(tmp_path, files)
    files["plan"].update(contrast="evidence", candidate_sha256="a" * 64)
    files["candidate"]["source_sha256"] = "a" * 64
    report = evaluate(tmp_path, files)
    assert report["summary"]["changes"]["gain"] == 1
    assert report["blockers"] == ["evidence_only"]


def test_financial_proxy_and_unreviewed_use(tmp_path: Path, files: Files) -> None:
    files["plan"].update(track="financial", reference="proxy", design="retrospective")
    for row in files["targets"]["rows"]:
        row["target"] = "insufficient"
    for arm in ("baseline", "candidate"):
        for row in files[arm]["rows"]:
            row["decision"] = "no_error"
    files["candidate"]["rows"][0]["decision"] = "insufficient"
    report = evaluate(tmp_path, files)
    assert report["summary"]["changes"]["gain"] == 1
    assert report["summary"]["candidate"]["false_releases"] == 2
    assert set(report["blockers"]) == {"not_human_reviewed", "retrospective", "false_release"}


def test_no_cross_track_or_holdout(tmp_path: Path, files: Files) -> None:
    files["targets"]["rows"][0]["target"] = "recovered"
    with pytest.raises(RegressionError, match="track"):
        evaluate(tmp_path, files)
    files["plan"]["split"] = "holdout"
    with pytest.raises(RegressionError, match="invalid plan"):
        evaluate(tmp_path, files)


def test_cli_status_codes(tmp_path: Path, files: Files, capsys: pytest.CaptureFixture[str]) -> None:
    for design, expected in (("prospective", 0), ("retrospective", 1)):
        files["plan"]["design"] = design
        save(tmp_path, files)
        folder = str(tmp_path)
        assert main(["freeze", folder]) == 0
        frozen = capsys.readouterr().out.strip()
        assert main(["seal", folder, "--frozen", frozen]) == 0
        sealed = capsys.readouterr().out.strip()
        assert main(["compare", folder, "--frozen", frozen, "--sealed", sealed]) == expected
        assert json.loads(capsys.readouterr().out)["eligible"] is (expected == 0)


def diagnosis(payload: bytes, receipt: bytes | None) -> Outcome:
    assert payload == b"visible" and receipt is None
    return Outcome(
        decision="continue",
        cost_micro_cny=0,
        replays=None,
        duplicate_writes=None,
        duplicate_charges=None,
    )


def test_collect_without_targets_or_other_arm(tmp_path: Path, files: Files) -> None:
    case = files["plan"]["cases"][0]
    case["input_sha256"] = hashlib.sha256(b"visible").hexdigest()
    case["snapshot_sha256"] = hashlib.sha256(b"private manifest").hexdigest()
    save(tmp_path, {"plan": files["plan"]})
    batch = collect(
        tmp_path,
        arm="candidate",
        source_sha256="b" * 64,
        config_sha256="c" * 64,
        load=lambda uid: Observation(b"visible", b"private manifest") if uid == "d1" else None,
        predict=diagnosis,
    )
    assert len(batch.rows) == 1
    assert batch.rows[0].case == "d1" and batch.rows[0].decision == "continue"
    assert b"private manifest" not in batch.model_dump_json().encode()


@pytest.mark.parametrize("field", ["input", "snapshot", "extra_receipt", "source", "config"])
def test_collect_refuses_unplanned_evidence_before_prediction(
    tmp_path: Path, files: Files, field: str
) -> None:
    case = files["plan"]["cases"][0]
    case["input_sha256"] = hashlib.sha256(b"visible").hexdigest()
    case["snapshot_sha256"] = hashlib.sha256(b"manifest").hexdigest()
    save(tmp_path, {"plan": files["plan"]})
    payload = b"future" if field == "input" else b"visible"
    snapshot = b"stale" if field == "snapshot" else b"manifest"
    receipt = b"new" if field == "extra_receipt" else None
    with pytest.raises(RegressionError):
        collect(
            tmp_path,
            arm="baseline",
            source_sha256=("b" if field == "source" else "a") * 64,
            config_sha256=("b" if field == "config" else "c") * 64,
            load=lambda uid: Observation(payload, snapshot, receipt),
            predict=lambda *_: pytest.fail("must not see unverified inputs"),
        )
