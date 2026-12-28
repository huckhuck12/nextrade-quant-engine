"""Research-oriented symbol selection for NexTrade-style strategies."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path


def load(path: Path) -> dict[str, list[float]]:
    closes, turnovers = [], []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            closes.append(float(row["close"]))
            turnovers.append(float(row.get("turnover", row.get("quote_volume", 0)) or 0))
    return {"closes": closes, "turnovers": turnovers}


def metrics(series: dict[str, list[float]], timeframe_minutes: int = 15) -> dict[str, float]:
    closes = series["closes"]
    turnovers = series["turnovers"]
    returns = [(right / left - 1) for left, right in zip(closes, closes[1:]) if left > 0]
    signs = [1 if value > 0 else -1 if value < 0 else 0 for value in returns]
    changes = sum(left * right < 0 for left, right in zip(signs, signs[1:]))
    max_run = 0
    run = 0
    previous = 0
    for sign in signs:
        if sign and sign == previous:
            run += 1
        else:
            run = 1 if sign else 0
        max_run = max(max_run, run)
        previous = sign
    high, low = max(closes), min(closes)
    average_abs = sum(abs(value) for value in returns) / len(returns) if returns else 0
    return {
        "range_pct": (high / low - 1) * 100 if low else 0,
        "average_bar_move_pct": average_abs * 100,
        "reversal_rate_pct": changes / max(1, len(returns) - 1) * 100,
        "max_one_sided_days": max_run * timeframe_minutes / 1440,
        "net_return_pct": (closes[-1] / closes[0] - 1) * 100 if closes else 0,
        "average_turnover": sum(turnovers) / len(turnovers) if turnovers else 0,
    }


def score(item: dict[str, float]) -> float:
    volatility = min(item["range_pct"] / 80, 1) * 35
    reversal = min(item["reversal_rate_pct"] / 65, 1) * 30
    one_sided = max(0, 1 - item["max_one_sided_days"] / 10) * 20
    liquidity = min(math.log10(max(1, item["average_turnover"])) / 8, 1) * 15
    return round(volatility + reversal + one_sided + liquidity, 2)


def main() -> None:
    files = {
        "BTCUSDT": Path("data/BTCUSDT_bybit_15m.csv"),
        "ETHUSDT": Path("data/ETHUSDT_bybit_15m.csv"),
        "SOLUSDT": Path("data/SOLUSDT_bybit_15m.csv"),
        "HYPEUSDT": Path("data/HYPEUSDT_bybit_15m_180d.csv"),
    }
    output = []
    for symbol, path in files.items():
        item = metrics(load(path))
        item["symbol"] = symbol
        item["score"] = score(item)
        output.append(item)
    output.sort(key=lambda item: item["score"], reverse=True)
    Path("artifacts/nextrade-symbol-selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
