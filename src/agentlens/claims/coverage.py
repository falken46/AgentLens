from agentlens.contracts import Coverage, Sample, Span


def coverage_for(sample: Sample) -> Coverage:
    """Conservative textual check. A gap with non-whitespace needs review."""
    covered = tuple(sorted({claim.span for claim in sample.claims}))
    uncovered: list[Span] = []
    cursor = 0
    for left, right in covered:
        if sample.report[cursor:left].strip():
            uncovered.append((cursor, left))
        cursor = max(cursor, right)
    if sample.report[cursor:].strip():
        uncovered.append((cursor, len(sample.report)))
    return Coverage(
        sample_id=sample.sample_id,
        total_key_spans=len(covered) + len(uncovered),
        covered_spans=covered,
        uncovered_spans=tuple(uncovered),
    )
