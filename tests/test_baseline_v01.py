"""Independent characterization of the v0.1 rules from Appendix A."""

from decimal import ROUND_HALF_UP, Decimal


def legacy(prior, current, reported, method_ok=True):
    if not prior or current is None:
        return "REVIEW"
    a, b = len(prior), len(current)
    pct = (Decimal(b - a) * 100 / a).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return "PASS" if method_ok and (a, b, pct) == reported else "BLOCK"


def test_baseline_grain_and_zero_case():
    weeks = [
        "111111",
        "11211",
        "1211112",
        "11111131",
        "1111111",
        "111111",
        "111111",
        "1112121",
        "111112121",
        "11111211",
        "111111",
        "12121111",
        "11121111",
        "2111111",
    ]
    assert sum(len(w) == sum(map(int, w)) for w in weeks) == 5
    prior, current = weeks[11:13]
    assert (len(prior), len(current)) == (8, 8)
    assert (sum(map(int, prior)), sum(map(int, current))) == (10, 9)
    assert legacy(prior, current, (10, 9, -10), method_ok=False) == "BLOCK"
    assert legacy(prior, current, (8, 8, 0)) == "PASS"
    assert legacy("", current, (8, 8, 0)) == "REVIEW"
