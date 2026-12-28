"""Resample close-only research CSVs to a larger bar interval."""

import csv
import sys
from pathlib import Path


def main() -> None:
    source = Path(sys.argv[1])
    target = Path(sys.argv[2])
    factor = int(sys.argv[3])
    rows = list(csv.DictReader(source.open(encoding="utf-8-sig")))
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close"])
        for index in range(factor - 1, len(rows), factor):
            group = rows[index - factor + 1:index + 1]
            writer.writerow([
                group[0]["timestamp"],
                group[0]["close"],
                max(row["close"] for row in group),
                min(row["close"] for row in group),
                group[-1]["close"],
            ])


if __name__ == "__main__":
    main()
