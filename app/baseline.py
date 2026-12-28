import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from functools import lru_cache
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import urlopen

HOUR = 3_600_000


@lru_cache(maxsize=64)
def candles(symbol, start, end, minutes=60):
    step = minutes * 60000
    rows = []
    cursor = start
    while cursor < end:
        query = urlencode(dict(symbol=symbol, interval={5: "5m", 15: "15m", 60: "1h"}[minutes], startTime=cursor,
                               endTime=end - 1, limit=1000))
        with urlopen(f"https://fapi.binance.com/fapi/v1/klines?{query}", timeout=30) as response:
            batch = json.load(response)
        if not batch:
            break
        rows.extend(batch)
        cursor = batch[-1][0] + step
    if [row[0] for row in rows] != list(range(start, end, step)):
        raise ValueError(f"{symbol}: incomplete or unaligned hourly candles")
    return rows


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def main():
    settings = json.loads(Path("/app/config/settings.json").read_text())
    research = Path("/app/research")
    end = int(datetime.now(timezone.utc).timestamp() * 1000) // (4 * HOUR) * (4 * HOUR)
    trade_start = end - 60 * 24 * HOUR
    start = trade_start - 14 * 24 * HOUR
    config = json.loads((research / "config.example.json").read_text())
    config.update(timeframe_preset="1h_4h", timeframe_minutes=60, funding_interval_bars=8,
                  initial_cash=settings["initial_cash"], leverage=settings["leverage"],
                  long_first_margin=settings["first_margin"], short_first_margin=settings["first_margin"],
                  max_notional_per_side=settings["max_notional_per_side"],
                  trading_fee_rate=settings["trading_fee_rate"],
                  funding_rate_per_8h=settings["funding_rate_per_8h"],
                  take_profit_pct=settings["take_profit_pct"] * 100)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ("artifacts", "data"):
            (root / name).mkdir()
        (root / "artifacts/config_1h4h_500u.json").write_text(json.dumps(config))
        for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT"):
            rows = candles(symbol, start, end)
            # The existing portfolio runner uses this basename for its CSV inputs.
            path = root / "data" / f"{symbol}_bybit_1h_native_binance.csv"
            with path.open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["timestamp", "open", "high", "low", "close"])
                writer.writerows([utc(row[0]), *row[1:5]] for row in rows)
        subprocess.run([sys.executable, str(research / "portfolio_backtest.py"),
                        "--suffix", "_binance", "--trade-start", utc(trade_start)],
                       cwd=root, check=True, stdout=subprocess.DEVNULL)
        result = json.loads((root / "artifacts/nextrade-portfolio-backtest.json").read_text())
    result.update(engine="NexTrade research prototype", source="Binance USD-M public klines",
                  start=utc(trade_start), end_exclusive=utc(end), warmup_days=14,
                  symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT"],
                  timeframe="1h", filter="4h aggregated", config=config)
    report = Path("/app/data/binance-portfolio-60d.json")
    staged = report.with_suffix(".tmp")
    staged.write_text(json.dumps(result, indent=2) + "\n")
    staged.replace(report)
    print(json.dumps({k: v for k, v in result.items() if k != "config"}, indent=2))
    print(f"Saved {report}")


if __name__ == "__main__":
    main()
