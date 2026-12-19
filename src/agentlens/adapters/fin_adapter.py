"""M1: Fin-Research-Agent JSONL event adapter -> unified Trace, Evidence, and Snapshot."""

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from agentlens.contracts import Contract, Evidence, Snapshot, Step, Trace


class FinIngestionResult(Contract):
    """Normalized trace and financial snapshot extracted from Fin-Research-Agent JSONL logs."""

    session_id: str
    trace: Trace
    snapshot: Snapshot
    direct_matched_numbers: int
    unmatched_numbers: tuple[str, ...] = ()


def _canonical_hash(payload: object) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return sha256(encoded).hexdigest()


def parse_fin_events(
    events: Sequence[Mapping[str, object]],
    *,
    source_version: str = "fin-jsonl-v1",
) -> FinIngestionResult:
    """Convert raw Fin-Research-Agent events into unified Trace + authoritative Snapshot.

    Raw event sequence numbers (e.g. seq=21, seq=24) are strictly preserved in Step.source_ids
    and are never confused with 1-based business Step.index values.
    """
    if not events:
        raise ValueError("Fin event stream cannot be empty")

    session_id = str(events[0].get("session_id") or "").strip()
    if not session_id:
        raise ValueError("Missing session_id in Fin event stream")

    ordered = sorted(events, key=lambda e: int(str(e["seq"])))
    steps: list[Step] = []
    evidence_items: list[Evidence] = []
    revenue_pair: tuple[Decimal | None, Decimal | None] | None = None
    roe_pair: tuple[Decimal | None, Decimal | None] | None = None
    direct_matched = 0
    unmatched: list[str] = []

    for step_idx, event in enumerate(ordered, start=1):
        ev_session = str(event.get("session_id") or "").strip()
        if ev_session != session_id:
            raise ValueError(f"Mixed session_id in Fin stream: {ev_session!r} != {session_id!r}")
        seq = int(str(event["seq"]))
        ev_type = str(event.get("type") or "event").strip()
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError(f"Fin event seq={seq} payload must be a JSON object")

        tool_raw = payload.get("tool")
        tool_name = (
            str(tool_raw).strip() if isinstance(tool_raw, str) and tool_raw.strip() else None
        )
        ev_id = f"fin-seq-{seq}"
        src_ref = f"{session_id}:seq-{seq}"

        steps.append(
            Step(
                index=step_idx,
                source_ids=(src_ref,),
                actor=str(event.get("actor") or ev_type),
                tool=tool_name,
                output_ref=ev_id,
            )
        )
        evidence_items.append(
            Evidence(
                evidence_id=ev_id,
                source="fin-research-agent",
                version=source_version,
                locator=src_ref,
                summary=f"{ev_type}:{tool_name or 'record'}",
                content_hash=_canonical_hash(payload),
            )
        )

        if tool_name == "query_financials":
            periods = payload.get("periods")
            if isinstance(periods, Mapping):
                period_keys = sorted(periods.keys())
                if len(period_keys) >= 2:
                    prior = periods[period_keys[-2]]
                    current = periods[period_keys[-1]]
                    if isinstance(prior, Mapping) and isinstance(current, Mapping):
                        p_rev = prior.get("revenue")
                        c_rev = current.get("revenue")
                        p_roe = prior.get("weighted_roe")
                        c_roe = current.get("weighted_roe")
                        revenue_pair = (
                            Decimal(str(p_rev)) if p_rev is not None else None,
                            Decimal(str(c_rev)) if c_rev is not None else None,
                        )
                        roe_pair = (
                            Decimal(str(p_roe)) if p_roe is not None else None,
                            Decimal(str(c_roe)) if c_roe is not None else None,
                        )
        elif ev_type == "number_trace":
            matched_val = payload.get("direct_matched")
            if isinstance(matched_val, int):
                direct_matched = matched_val
            raw_unmatched = payload.get("unmatched")
            if isinstance(raw_unmatched, list):
                unmatched = [str(item) for item in raw_unmatched]

    trace = Trace(
        trace_id=session_id,
        steps=tuple(steps),
        evidence=tuple(evidence_items),
    )
    snapshot = Snapshot(revenue=revenue_pair, roe=roe_pair)
    return FinIngestionResult(
        session_id=session_id,
        trace=trace,
        snapshot=snapshot,
        direct_matched_numbers=direct_matched,
        unmatched_numbers=tuple(unmatched),
    )


def load_fin_jsonl(path: Path, *, source_version: str = "fin-jsonl-v1") -> FinIngestionResult:
    """Load a Fin-Research-Agent JSONL audit file from disk."""
    events: list[dict[str, object]] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError(f"{path}:{line_no}: expected JSON object")
        events.append(parsed)
    return parse_fin_events(events, source_version=source_version)


def build_reconstructed_fin_t04_events() -> tuple[dict[str, object], ...]:
    """Reconstructed public T04 financial report fixture (not private production data).

    Preserves source event seq=21 (query_financials) and seq=24 (number_trace).
    """
    return (
        {
            "session_id": "fin-public-t04",
            "parent_session_id": None,
            "turn": 1,
            "seq": 21,
            "actor": "tool",
            "type": "tool_result",
            "payload": {
                "tool": "query_financials",
                "issuer": "public_case_t04",
                "periods": {
                    "2023-12-31": {
                        "revenue": "150560330316.44998",
                        "weighted_roe": "34.19",
                    },
                    "2024-12-31": {
                        "revenue": "174144069958.24997",
                        "weighted_roe": "36.02",
                    },
                },
            },
        },
        {
            "session_id": "fin-public-t04",
            "parent_session_id": None,
            "turn": 1,
            "seq": 24,
            "actor": "auditor",
            "type": "number_trace",
            "payload": {
                "total_numbers": 11,
                "direct_matched": 8,
                "unmatched": ["235.84", "15.66", "1.83"],
            },
        },
    )
