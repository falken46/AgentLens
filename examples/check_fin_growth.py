"""Compare two example growth claims with annual revenue in a local Fin bundle."""

import argparse
import sys
from decimal import Decimal
from pathlib import Path

from agentlens.adapters.fin_bundle import load_fin_bundle
from agentlens.metrics.registry import METRICS


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()

    try:
        bundle = load_fin_bundle(args.bundle)
        snapshot = bundle.snapshot("e1", "2017-12-31", "2018-12-31")
        growth = METRICS["financial"].compute(snapshot)["growth"]
    except (OSError, ValueError, ArithmeticError, RecursionError):
        print("无法核验，请检查轨迹包是否完整、财报记录是否一致。", file=sys.stderr)
        return 2

    prior, current = snapshot.revenue or (None, None)
    if prior is None or current is None or growth is None:
        print("无法复算，请检查两期营收是否齐全、上期营收是否为零。", file=sys.stderr)
        return 2

    print(f"营收（元） 2017={prior:,.2f}  2018={current:,.2f}")
    print(f"复算增幅 {growth:.2f}%")
    for reported in (Decimal("25.00"), Decimal("20.00")):
        label = "一致    " if growth == reported else "不一致  "
        print(f"{label}{reported:.2f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
