"""Run fixed-ranking configuration variants on an existing ranked-pool bundle."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from app import replay
from app.actions_market_data import bind
from app.backtest_ranked_pool import run_case


def day(value):
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


VARIANTS = (
    {"name": "20x-7.5-4-1.5-0.5", "leverage": 20, "first_margin": 0.75, "max_adds": 4, "add_spacing_pct": 1.5, "take_profit": 0.5},
    {"name": "30x-7.5-4-1.5-0.5", "leverage": 30, "first_margin": 0.75, "max_adds": 4, "add_spacing_pct": 1.5, "take_profit": 0.5},
    {"name": "50x-7.5-4-1.5-0.5", "leverage": 50, "first_margin": 0.75, "max_adds": 4, "add_spacing_pct": 1.5, "take_profit": 0.5},
    {"name": "30x-5-8-1.5-0.5", "leverage": 30, "first_margin": 0.5, "max_adds": 8, "add_spacing_pct": 1.5, "take_profit": 0.5},
    {"name": "50x-5-8-1.5-0.5", "leverage": 50, "first_margin": 0.5, "max_adds": 8, "add_spacing_pct": 1.5, "take_profit": 0.5},
    {"name": "30x-7.5-8-2-1", "leverage": 30, "first_margin": 0.75, "max_adds": 8, "add_spacing_pct": 2.0, "take_profit": 1.0},
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rankings", type=Path, default=Path("data/all-usdt-rankings.json"))
    parser.add_argument("--bundle", type=Path, default=Path("data/ranked-pool-market.gz"))
    parser.add_argument("--start", type=day, default=day("2026-11-30"))
    parser.add_argument("--end", type=day, default=day("2026-12-30"))
    args = parser.parse_args()
    root = Path.cwd()
    rankings = json.loads(args.rankings.read_text())["rankings"]
    specs, _ = bind(args.bundle, args.start, args.end)
    results = [run_case(args.bundle, rankings, specs, 1, args.start, args.end, root, variant)
               for variant in VARIANTS]
    output = root / "data/ranked-variant-results.json"
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    print("SAVED", output, flush=True)


if __name__ == "__main__":
    main()
