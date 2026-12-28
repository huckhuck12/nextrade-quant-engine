"""Filter an ISO-timestamp CSV to an inclusive time window."""

import csv
import sys
from pathlib import Path


def main() -> None:
    source = Path(sys.argv[1])
    target = Path(sys.argv[2])
    start = sys.argv[3]
    end = sys.argv[4]
    with source.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows = [row for row in rows if start <= row["timestamp"][:19] <= end]
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["timestamp", "open", "high", "low", "close"])
        writer.writeheader()
        writer.writerows({key: row[key] for key in writer.fieldnames} for row in rows)
    print(f"saved {len(rows)} rows to {target}")


if __name__ == "__main__":
    main()
