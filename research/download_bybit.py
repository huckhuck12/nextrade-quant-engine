"""Download public Bybit linear perpetual klines for research backtests."""

from __future__ import annotations

import argparse
import csv
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import urllib3


URL = "https://api.bybit.com/v5/market/kline"


def download(symbol: str, start: datetime, end: datetime, interval: str) -> list[list[str]]:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    cursor_end = end_ms
    rows: dict[int, list[str]] = {}
    with requests.Session() as session:
        while cursor_end > start_ms:
            response = session.get(
                URL,
                params={"category": "linear", "symbol": symbol, "interval": interval, "end": cursor_end, "limit": 1000},
                timeout=30,
                verify=False,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("retCode") != 0:
                if payload.get("retCode") in {10006, 10016}:
                    time.sleep(5)
                    continue
                raise RuntimeError(payload)
            batch = payload["result"]["list"]
            if not batch:
                break
            for row in batch:
                timestamp = int(row[0])
                if start_ms <= timestamp < end_ms:
                    rows[timestamp] = row
            oldest = min(int(row[0]) for row in batch)
            if oldest >= cursor_end:
                break
            cursor_end = oldest - 1
            time.sleep(0.15)
    return [rows[key] for key in sorted(rows)]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="HYPEUSDT")
    parser.add_argument("--days", type=int, default=60)
    parser.add_argument("--interval", default="15")
    parser.add_argument("--output", type=Path, default=Path("data/HYPEUSDT_bybit_15m.csv"))
    args = parser.parse_args()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    rows = download(args.symbol, start, end, args.interval)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume", "turnover"])
        for row in rows:
            writer.writerow([
                datetime.fromtimestamp(int(row[0]) / 1000, timezone.utc).isoformat(),
                row[1], row[2], row[3], row[4], row[5], row[6],
            ])
    print(f"saved {len(rows)} candles to {args.output}")
    if rows:
        print(f"range {datetime.fromtimestamp(int(rows[0][0]) / 1000, timezone.utc).isoformat()} to {datetime.fromtimestamp(int(rows[-1][0]) / 1000, timezone.utc).isoformat()}")


if __name__ == "__main__":
    main()
