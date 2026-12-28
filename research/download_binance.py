"""Download public Binance Futures klines for research backtests."""

from __future__ import annotations

import argparse
import csv
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import urllib3


URL = "https://fapi.binance.com/fapi/v1/klines"


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def download(symbol: str, start: datetime, end: datetime, interval: str) -> list[list]:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    rows: dict[int, list] = {}
    cursor = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    with requests.Session() as session:
        while cursor < end_ms:
            response = session.get(
                URL,
                params={"symbol": symbol, "interval": interval, "startTime": cursor, "endTime": end_ms, "limit": 1500},
                timeout=30,
                verify=False,
            )
            response.raise_for_status()
            batch = response.json()
            if not batch:
                break
            for row in batch:
                if start.timestamp() * 1000 <= row[0] < end_ms:
                    rows[int(row[0])] = row
            next_cursor = int(batch[-1][0]) + 1
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            time.sleep(0.15)
    return [rows[key] for key in sorted(rows)]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="HYPEUSDT")
    parser.add_argument("--days", type=int, default=60)
    parser.add_argument("--interval", default="15m")
    parser.add_argument("--output", type=Path, default=Path("data/HYPEUSDT_15m.csv"))
    args = parser.parse_args()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    rows = download(args.symbol, start, end, args.interval)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume", "quote_volume", "trades"])
        for row in rows:
            writer.writerow([
                datetime.fromtimestamp(row[0] / 1000, timezone.utc).isoformat(),
                row[1], row[2], row[3], row[4], row[5], row[7], row[8],
            ])
    print(f"saved {len(rows)} candles to {args.output}")
    if rows:
        print(f"range {datetime.fromtimestamp(rows[0][0] / 1000, timezone.utc).isoformat()} to {datetime.fromtimestamp(rows[-1][0] / 1000, timezone.utc).isoformat()}")


if __name__ == "__main__":
    main()
