"""Run the same strategy over consecutive market windows."""

import json
from pathlib import Path

from backtest import load_closes, load_config, run


def classify(start: float, end: float, high: float, low: float) -> str:
    change = end / start - 1
    span = high / low - 1
    if change > 0.08 and span > 0.15:
        return "上涨高波动"
    if change < -0.08 and span > 0.15:
        return "下跌高波动"
    if span > 0.25:
        return "宽幅震荡"
    return "窄幅震荡"


def main() -> None:
    closes = load_closes(Path("data/HYPEUSDT_bybit_15m.csv"))
    config = load_config(Path("nextrade_strategy/config.example.json"))
    window = len(closes) // 4
    results = []
    for index in range(4):
        start_at = index * window
        end_at = len(closes) if index == 3 else (index + 1) * window
        segment = closes[start_at:end_at]
        result = run(segment, config)
        high = max(segment)
        low = min(segment)
        results.append({
            "window": index + 1,
            "start_price": segment[0],
            "end_price": segment[-1],
            "market_return_pct": round((segment[-1] / segment[0] - 1) * 100, 4),
            "range_pct": round((high / low - 1) * 100, 4),
            "regime": classify(segment[0], segment[-1], high, low),
            **result,
        })
    output = Path("artifacts/nextrade-regime-backtest.json")
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
