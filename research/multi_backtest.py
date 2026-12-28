"""Run the current configuration across multiple symbols."""

import json
from pathlib import Path

from backtest import load_closes, load_config, run


def main() -> None:
    config = load_config(Path("nextrade_strategy/config.example.json"))
    symbols = {
        "BTCUSDT": Path("data/BTCUSDT_bybit_15m.csv"),
        "ETHUSDT": Path("data/ETHUSDT_bybit_15m.csv"),
        "SOLUSDT": Path("data/SOLUSDT_bybit_15m.csv"),
        "HYPEUSDT": Path("data/HYPEUSDT_bybit_15m_180d.csv"),
    }
    output = []
    for symbol, path in symbols.items():
        result = run(load_closes(path), config)
        output.append({"symbol": symbol, **result})
    Path("artifacts/nextrade-multi-backtest.json").write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
