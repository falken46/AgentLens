"""Versioned, append-only batch artifacts. No scoring labels or raw reports."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from pydantic import Field

from agentlens.contracts import Contract, Finding, Id, Record
from agentlens.policy import POLICY_VERSION

PARTS = ("check_manifest", "coverage", "findings", "verdict")
SIMULATION = "simulation-missing-first-v1"


class SampleRef(Contract):
    sample_id: Id
    input_hash: str
    snapshot_hash: str


class Manifest(Contract):
    schema_version: Literal["batch-1"]
    run_id: Id
    parent_id: Id | None
    created_at: datetime
    mode: Literal["verify", "rejudge", "replay"]
    policy_version: str
    llm_calls: int = Field(ge=0)
    samples: tuple[SampleRef, ...]
    checksums: dict[str, str]


class Batch(Contract):
    manifest: Manifest
    records: tuple[Record, ...]


def _encode(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def save_run(
    records: tuple[Record, ...],
    destination: Path | None,
    *,
    parent: Batch | None = None,
    mode: Literal["verify", "rejudge", "replay"] | None = None,
    simulate_missing_first: bool = False,
) -> Batch:
    """Publish all five files together. Never update an existing run in place."""
    run_id = uuid4().hex
    if destination is None:
        destination = Path("runs") / run_id
    if destination.exists():
        raise FileExistsError(f"Output already exists: {destination}")
    if not records or len({r.sample_id for r in records}) != len(records):
        raise ValueError("Expected a nonempty batch with unique sample IDs")
    resolved_mode: Literal["verify", "rejudge", "replay"] = (
        mode if mode is not None else ("rejudge" if parent else "verify")
    )
    if resolved_mode in {"rejudge", "replay"} and not parent:
        raise ValueError(f"Mode '{resolved_mode}' requires a frozen parent run")
    if resolved_mode == "verify" and parent is not None:
        raise ValueError("A fresh verify run cannot have a parent")
    if simulate_missing_first and resolved_mode != "rejudge":
        raise ValueError("A simulation requires a frozen parent rejudge run")

    refs = tuple(
        SampleRef(sample_id=r.sample_id, input_hash=r.input_hash, snapshot_hash=r.snapshot_hash)
        for r in records
    )
    if resolved_mode == "rejudge" and parent and refs != parent.manifest.samples:
        raise ValueError("Rejudging must preserve the input and snapshot list")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as staging:
        folder = Path(staging) / "batch"
        folder.mkdir()
        checksums = {}
        serialized = {r.sample_id: r.model_dump(mode="json") for r in records}
        for part in PARTS:
            payload = _encode({key: data[part] for key, data in serialized.items()})
            (folder / f"{part}.json").write_bytes(payload)
            checksums[part] = sha256(payload).hexdigest()

        manifest = Manifest(
            schema_version="batch-1",
            run_id=run_id,
            parent_id=parent.manifest.run_id if parent else None,
            created_at=datetime.now(UTC),
            mode=resolved_mode,
            policy_version=SIMULATION if simulate_missing_first else POLICY_VERSION,
            llm_calls=0,
            samples=refs,
            checksums=checksums,
        )
        (folder / "manifest.json").write_bytes(_encode(manifest.model_dump(mode="json")))
        folder.rename(destination)
    return Batch(manifest=manifest, records=records)


def load_run(folder: Path) -> Batch:
    manifest = Manifest.model_validate_json((folder / "manifest.json").read_bytes())
    indexed = {ref.sample_id: ref.model_dump() for ref in manifest.samples}
    if not indexed or len(indexed) != len(manifest.samples):
        raise ValueError("Missing or duplicate samples in manifest")
    for part in PARTS:
        raw = (folder / f"{part}.json").read_bytes()
        if sha256(raw).hexdigest() != manifest.checksums.get(part):
            raise ValueError(f"Integrity check failed for {part}.json")
        values = json.loads(raw)
        if not isinstance(values, dict) or values.keys() != indexed.keys():
            raise ValueError(f"Sample mismatch in {part}.json")
        for key, item in indexed.items():
            item[part] = values[key]
    records = tuple(Record.model_validate_json(_encode(item)) for item in indexed.values())
    for record in records:
        # Defaults are for new checks only. Old files must state how each check ran.
        if any(f.model_fields_set != Finding.model_fields.keys() for f in record.findings):
            raise ValueError(f"Incomplete finding for {record.sample_id}")
        if (
            record.check_manifest.sample_id != record.sample_id
            or record.coverage.sample_id != record.sample_id
            or any(f.sample_id != record.sample_id for f in record.findings)
        ):
            raise ValueError(f"Mismatched sample references for {record.sample_id}")
    return Batch(manifest=manifest, records=records)
