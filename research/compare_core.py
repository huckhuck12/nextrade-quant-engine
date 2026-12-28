"""Compare core components on the same data set."""

import json
from dataclasses import replace
from pathlib import Path

from backtest import load_closes, load_config, run


def main() -> None:
    data = load_closes(Path("data/HYPEUSDT_bybit_15m.csv"))
    base = load_config(Path("nextrade_strategy/config.example.json"))
    cases = {
        "current": base,
        "no_burn": replace(base, burn_enabled=False),
        "full_close": replace(base, aggregate_close_mode="full"),
        "no_adds": replace(base, max_adds=0),
    }
    rows = []
    for name, config in cases.items():
        result = run(data, config)
        rows.append({
            "case": name,
            "net": result["net_profit_before_fees"],
            "realized": result["realized_profit"],
            "open": result["open_profit"],
            "worst_open": result["worst_open_profit"],
            "adds": result["adds"],
            "exits": result["exits"],
            "liquidations": result["liquidations"],
        })
    Path("artifacts/nextrade-core-comparison.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
