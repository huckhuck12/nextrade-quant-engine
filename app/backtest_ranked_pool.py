"""Replay the symbols selected by the full USDT candidate scan."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path

from app import replay, replay_margin
from app.actions_market_data import bind, five_minute_rows, milliseconds
from app.select_binance import funding_rows
from app.stress import write_json


def day(value):
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def build_bundle(rankings, specs, start, end, output):
    symbols = sorted({symbol for row in rankings for symbol in row["symbols"]})
    start_ms = milliseconds(start)
    end_ms = milliseconds(end)
    warmup_ms = milliseconds(start - timedelta(days=14))
    market = {
        "start": start_ms,
        "end": end_ms,
        "specs": {symbol: specs[symbol] for symbol in symbols},
        "symbols": {},
    }
    for symbol in symbols:
        bars = five_minute_rows(symbol, warmup_ms, end_ms, "klines")
        marks = five_minute_rows(symbol, start_ms, end_ms, "markPriceKlines")
        market["symbols"][symbol] = {
            "daily": [],
            "funding": funding_rows(symbol, start_ms, end_ms),
            "bars": {"5": bars},
            "marks": {
                "5": [[(row[6] + 1) * 1_000_000, row[4], row[2], row[3]] for row in marks]
            },
        }
        print("downloaded", symbol, flush=True)
    with gzip.open(output, "wt", encoding="utf-8", compresslevel=1) as handle:
        json.dump(market, handle, separators=(",", ":"))
    return symbols


def run_case(bundle, rankings, specs, slots, start, end, root, variant=None):
    variant = variant or {}
    config = json.loads((root / "config/paper-small-d.json").read_text())
    base = json.loads((root / "config/side200-compound.json").read_text())
    for key, value in config.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key].update(value)
        else:
            base[key] = value
    side_cap = variant.get("side_cap", 60)
    base.update(
        initial_cash=10,
        leverage=variant.get("leverage", 50),
        long_first_margin=variant.get("first_margin", 0.75),
        short_first_margin=variant.get("first_margin", 0.75),
        max_notional_per_side=side_cap,
        max_one_sided_notional=side_cap,
        timeframe_preset="5m_30m",
        timeframe_minutes=5,
        funding_interval_bars=96,
        take_profit_pct=variant.get("take_profit", 0.5),
    )
    base["add_spacing_pct"] = variant.get("add_spacing_pct", 1.0)
    base["max_adds"] = variant.get("max_adds", 12)
    base["entry"].update(trend_timeframe_minutes=5, filter_timeframe_minutes=30)
    base["risk"].update(
        max_drawdown_pct=70,
        portfolio_stop_enabled=True,
        gross_exposure_limit=120,
        net_exposure_limit=60,
        stop_on_maintenance=True,
    )
    base["sizing"].update(
        first_margin_pct=variant.get("first_margin", 0.75) * 10,
        side_cap_pct=side_cap * 10,
        gross_exposure_mode="equity_pct",
        gross_exposure_pct=1200,
        net_exposure_mode="equity_pct",
        net_exposure_pct=600,
    )
    base["paper"]["max_symbols"] = slots

    schedule = {
        "max_symbols": slots,
        "allow_empty_weeks": False,
        "weeks": [
            {"start": row["start"], "symbols": row["symbols"][:slots]}
            for row in rankings
        ],
    }
    config_path = root / f"data/ranked-config-{slots}.json"
    schedule_path = root / f"data/ranked-schedule-{slots}.json"
    window_path = root / f"data/ranked-window-{slots}.json"
    write_json(config_path, base)
    write_json(schedule_path, schedule)
    write_json(window_path, {"start": start.isoformat(), "end_exclusive": end.isoformat()})
    write_json(root / "data/binance-portfolio-60d.json", {
        "start": start.isoformat(),
        "end_exclusive": end.isoformat(),
        "warmup_days": 14,
        "symbols": sorted({s for row in rankings for s in row["symbols"]}),
        "config": base,
    })
    data_specs, historical = bind(bundle, start, end)
    replay.exchange_info = lambda: data_specs
    report = replay.main([
        "--config", str(config_path),
        "--window", str(window_path),
        "--schedule", str(schedule_path),
    ])
    audit = report["cross_margin_audit"]
    result = {
        "variant": variant,
        "slots": slots,
        "wealth": audit["total_wealth"],
        "equity": audit["final_equity"],
        "drawdown_pct": audit["max_drawdown_pct"],
        "maintenance_breach": audit["first_maintenance_breach"],
        "completed_cycles": report["completed_cycles"],
        "fees": report["total_trade_fees"],
        "funding": report["funding_net"],
        "symbols": schedule["weeks"],
    }
    print("RESULT", json.dumps(result, ensure_ascii=False), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rankings", type=Path, default=Path("data/all-usdt-rankings.json"))
    parser.add_argument("--start", type=day, default=day("2026-11-30"))
    parser.add_argument("--end", type=day, default=day("2026-12-30"))
    args = parser.parse_args()
    root = Path.cwd()
    document = json.loads(args.rankings.read_text())
    rankings = document["rankings"]
    specs = replay.exchange_info()
    bundle = root / "data/ranked-pool-market.gz"
    symbols = build_bundle(rankings, specs, args.start, args.end, bundle)
    print("POOL", symbols, flush=True)
    results = [run_case(bundle, rankings, specs, slots, args.start, args.end, root) for slots in (1, 2, 3)]
    write_json(root / "data/ranked-pool-results.json", results)


if __name__ == "__main__":
    main()
