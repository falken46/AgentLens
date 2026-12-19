import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from agentlens.adapters.structured import load_samples
from agentlens.contracts import Sample, Snapshot
from agentlens.metrics.registry import METRICS
from agentlens.service import verify


def test_appendix_c_and_extension(samples):
    expected = {
        "T01": "BLOCK",
        "T02": "PASS",
        "T03": "REVIEW",
        "T04": "PASS",
        "T05": "REVIEW",
        "T06": "PASS",
        "E1": "BLOCK",
        "E2": "BLOCK",
        "E3": "REVIEW",
        "E4": "BLOCK",
        "E5": "BLOCK",
        "E6": "REVIEW",
    }
    base = dict(METRICS)
    del base["orders_with_payment"]
    assert samples.keys() == expected.keys()
    for key, sample in samples.items():
        record = verify(sample)
        assert record.verdict.decision == expected[key], key
        assert record.findings == verify(sample, base).findings
        assert all(f.evidence_ids for f in record.findings if f.status == "VIOL")


def test_evidence(samples):
    assert verify(samples["T05"]).verdict.claims == {"numbers": "PASS", "advice": "REVIEW"}
    for name in ("E1", "E2", "E5"):
        assert {"UNKNOWN", "VIOL"} <= {f.status for f in verify(samples[name]).findings}
    assert next(f for f in verify(samples["E4"]).findings if f.check_id == "method").step == 7
    assert all(f.step is None for f in verify(samples["E1"]).findings)
    finance = {f.check_id: f.expected for f in verify(samples["T04"]).findings}
    assert [finance[k] for k in ("delta", "growth", "roe_pp")] == ["235.84", "15.66", "1.83"]


def test_zero_with_false_prior_is_blocked(samples):
    wrong = samples["T06"].model_copy(update={"snapshot": samples["E3"].snapshot})
    assert verify(wrong).verdict.decision == "BLOCK"


def test_extension_and_unknown_metric(samples):
    item = samples["T06"].model_dump(mode="json")
    item["claims"][0].update(
        metric_id="orders_with_payment",
        method="count_orders_with_payment",
        reported={"prior": "2", "current": "2", "pct": "0"},
    )
    item["snapshot"] = {"prior": [0, 1, 2], "current": [0, 2, 3]}
    sample = Sample.model_validate_json(json.dumps(item))
    assert verify(sample, {}).verdict.decision == "REVIEW"
    assert verify(sample).verdict.decision == "PASS"
    changed = Snapshot(prior=(0, 1, 2), current=(1, 2, 3))
    assert verify(sample.model_copy(update={"snapshot": changed})).verdict.decision == "BLOCK"


@pytest.mark.parametrize(
    ("metric", "deltas"),
    [
        ("orders", (0, 1, 0)),
        ("payments", (1, 0, 1)),
        ("orders_with_payment", (0, 0, 1)),
    ],
)
def test_metric_invariants_on_structured_counts(metric, deltas):
    definition = METRICS[metric]
    base = (0, 1, 2)
    variants = [(0, 2, 2), (*base, 0), (1, 1, 2)]
    for variant, delta in zip(variants, deltas, strict=True):
        values = definition.compute(Snapshot(prior=base, current=variant))
        assert values["current"] - values["prior"] == delta
    assert tuple(m.delta for m in definition.spec.mutations) == deltas


def test_rounding_and_precision():
    result = METRICS["financial"].compute(
        Snapshot(revenue=(Decimal("0"), Decimal("100500000")), roe=(Decimal("1.005"), Decimal("1")))
    )
    assert result == {"delta": Decimal("1.01"), "growth": None, "roe_pp": Decimal("-0.01")}


@pytest.mark.parametrize("bad", ["NaN", "-Infinity", 1.1, True, ""])
def test_refuse_invalid_or_floating_point_input(samples, bad):
    item = samples["T06"].model_dump(mode="json")
    item["claims"][0]["reported"]["prior"] = bad
    with pytest.raises(ValidationError):
        Sample.model_validate_json(json.dumps(item))


def test_unexpected_shape_is_technical_error(samples):
    report = samples["T06"].model_dump(mode="json")
    del report["claims"][0]["reported"]["prior"]
    with pytest.raises(ValueError, match="fields"):
        verify(Sample.model_validate_json(json.dumps(report)))


def test_adapter_rejects_labels_duplicate_ids_and_invalid_spans(samples, tmp_path):
    sample = samples["T06"].model_dump(mode="json")
    source = tmp_path / "bad.json"
    for payload in (
        [sample, sample],
        [dict(sample, ground_truth="PASS")],
        [dict(sample, report="different")],
        [],
    ):
        source.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError):
            load_samples(source)
