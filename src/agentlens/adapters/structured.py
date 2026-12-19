"""Load pre-extracted reports. Expected decisions are never part of this schema."""

from pathlib import Path

from pydantic import TypeAdapter

from agentlens.contracts import Sample

_BATCH = TypeAdapter(tuple[Sample, ...])


def load_samples(path: Path) -> tuple[Sample, ...]:
    samples = _BATCH.validate_json(path.read_text(encoding="utf-8-sig"), strict=True)
    if not samples or len({s.sample_id for s in samples}) != len(samples):
        raise ValueError("A batch requires nonempty, unique sample IDs")
    return samples
