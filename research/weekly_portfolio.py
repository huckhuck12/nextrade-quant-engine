"""Run the shared-wallet portfolio once per calendar week."""

import csv
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path


SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT"]


def main() -> None:
    source = {symbol: list(csv.DictReader(open(f"data/{symbol}_bybit_1h_native_180d.csv", encoding="utf-8"))) for symbol in SYMBOLS}
    timestamps = [datetime.fromisoformat(row["timestamp"]) for row in source[SYMBOLS[0]]]
    first = datetime.fromisoformat("2026-07-08T00:00:00+00:00")
    weeks = []
    cursor = first
    while cursor <= timestamps[-1]:
        end = cursor + timedelta(days=7)
        weeks.append((cursor, end))
        cursor = end
    results = []
    for index, (start, end) in enumerate(weeks, 1):
        suffix = f"_week_{index:02d}"
        for symbol in SYMBOLS:
            warmup_start = start - timedelta(days=14)
            rows = [row for row in source[symbol] if warmup_start <= datetime.fromisoformat(row["timestamp"]) < end]
            path = Path(f"data/{symbol}_bybit_1h_native{suffix}.csv")
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["timestamp", "open", "high", "low", "close"])
                writer.writeheader()
                writer.writerows({key: row[key] for key in writer.fieldnames} for row in rows)
        completed = subprocess.run(["python", "nextrade_strategy/portfolio_backtest.py", "--suffix", suffix, "--trade-start", start.isoformat()], capture_output=True, text=True, check=True)
        result = json.loads(completed.stdout)
        result["week"] = index
        result["start"] = start.isoformat()
        result["end"] = end.isoformat()
        results.append(result)
    Path("artifacts/nextrade-weekly-portfolio.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
