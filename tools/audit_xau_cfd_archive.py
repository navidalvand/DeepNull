"""Offline, metadata-only audit of a pinned Sepaul Research XAU/USD CFD H1 CSV."""

import argparse
import csv
import io
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

SOURCE_COMMIT = "8a133f5bf704babc4633ed76afb4e9a85aa184ae"
SOURCE_SHA256 = "50e80d0cc3639cfb2e7170d887d8529d39bfadb15f0c86b7c03441748a29ac1c"
MAX_BYTES = 4 * 1024 * 1024
HEADER = ["time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"]
HOUR = timedelta(hours=1)


def audit_bytes(payload: bytes, expected_sha256: str) -> dict[str, object]:
    if len(payload) > MAX_BYTES or sha256(payload).hexdigest() != expected_sha256:
        raise ValueError("archive size or digest mismatch")
    rows = csv.reader(io.StringIO(payload.decode("ascii")), strict=True)
    if next(rows, None) != HEADER:
        raise ValueError("unexpected CSV schema")
    first = previous = None
    months: Counter[str] = Counter()
    count = gaps = missing = max_gap = zero_ticks = zero_spread = 0
    for row in rows:
        if len(row) != 8 or count >= 50_000:
            raise ValueError("unexpected CSV shape or row limit")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:00:00", row[0]):
            raise ValueError("invalid UTC hour")
        stamp = datetime.fromisoformat(row[0]).replace(tzinfo=UTC)
        if previous is not None:
            gap = (stamp - previous) // HOUR
            if gap <= 0:
                raise ValueError("duplicate or non-increasing timestamp")
            if gap > 1:
                gaps += 1
                missing += gap - 1
            max_gap = max(max_gap, gap)
        if any(not re.fullmatch(r"\d{1,12}(?:\.\d{1,10})?", v) for v in row[1:5]):
            raise ValueError("invalid price encoding")
        op, hi, lo, close = map(Decimal, row[1:5])
        if not 0 < lo <= min(op, close) <= max(op, close) <= hi:
            raise ValueError("invalid OHLC relationship")
        if any(not re.fullmatch(r"\d{1,12}", v) for v in row[5:]):
            raise ValueError("invalid count encoding")
        ticks, spread, real_volume = map(int, row[5:])
        if real_volume != 0:
            raise ValueError("unexpected real volume for pinned CFD schema")
        zero_ticks += int(ticks == 0)
        zero_spread += int(spread == 0)
        if first is None:
            first = stamp
        previous = stamp
        count += 1
        months[row[0][:7]] += 1
    if first is None or previous is None:
        raise ValueError("empty archive")
    return {
        "schema": "deepnull.xau-cfd-h1-audit.v1",
        "status": "RESEARCH_ONLY",
        "sha256": expected_sha256,
        "rows": count,
        "first_bar_open_utc": first.isoformat(),
        "last_bar_open_utc": previous.isoformat(),
        "gap_intervals": gaps,
        "calendar_hours_absent": missing,
        "max_spacing_hours": max_gap,
        "zero_tick_volume_rows": zero_ticks,
        "zero_spread_rows": zero_spread,
        "monthly_counts": dict(sorted(months.items())),
        "availability": "UNKNOWN",
        "calendar_verified": False,
        "eligible_training_rows": 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    args = parser.parse_args()
    try:
        with args.csv.open("rb") as handle:
            payload = handle.read(MAX_BYTES + 1)
        report = audit_bytes(payload, SOURCE_SHA256)
    except (OSError, ValueError, csv.Error):
        parser.exit(2, "archive audit failed; verify source pin and schema\n")
    print(json.dumps({**report, "source_commit": SOURCE_COMMIT}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
