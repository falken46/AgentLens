import pytest

from agentlens.contracts import CheckManifest, Coverage
from agentlens.policy import decide, enforce_checks
from agentlens.service import verify


def test_one_entirely_skipped_claim_prevents_report_pass(samples):
    record = verify(samples["T05"])
    rows = tuple(
        f.model_copy(update={"status": "SKIP"}) if f.claim_id == "advice" else f
        for f in record.findings
    )
    assert decide(rows, record.check_manifest, record.coverage) == "REVIEW"


def test_delete_every_required_result(samples):
    for sample in samples.values():
        record = verify(sample)
        for i, finding in enumerate(record.findings):
            reduced = record.findings[:i] + record.findings[i + 1 :]
            args = (reduced, record.check_manifest, record.coverage)
            assert decide(*args) != "PASS"
            assert any(
                f.key == finding.key and f.reason == "missing_required_check"
                for f in enforce_checks(*args)
            )


def test_missing_claim_prevents_pass(samples):
    sample = samples["T05"]
    record = verify(sample.model_copy(update={"claims": sample.claims[:1]}))
    assert record.coverage.uncovered_spans == (sample.claims[1].span,)
    assert record.verdict.decision == "REVIEW"
    assert any(f.reason == "uncovered_span" for f in record.findings)


def test_recovered_is_neither_active_nor_proof_of_recheck(samples):
    record = verify(samples["T06"])
    first, *rest = record.findings
    recovered = first.model_copy(
        update={"status": "VIOL", "lifecycle": "recovered", "step": 2, "recovered_by_step": 3}
    )
    assert decide((recovered, *record.findings), record.check_manifest, record.coverage) == "PASS"
    assert decide((recovered, *rest), record.check_manifest, record.coverage) == "REVIEW"
    with pytest.raises(ValueError):
        decide((first, *record.findings), record.check_manifest, record.coverage)


def test_empty_all_skip_and_mixed_sources(samples):
    record = verify(samples["T06"])
    skipped = tuple(f.model_copy(update={"status": "SKIP"}) for f in record.findings)
    assert decide(skipped, record.check_manifest, record.coverage) == "REVIEW"
    assert (
        decide(
            (),
            CheckManifest(sample_id="empty", required_checks=(), rule_versions={}),
            Coverage(sample_id="empty", total_key_spans=0, covered_spans=(), uncovered_spans=()),
        )
        == "REVIEW"
    )
    with pytest.raises(ValueError):
        decide(record.findings, record.check_manifest, verify(samples["T01"]).coverage)
