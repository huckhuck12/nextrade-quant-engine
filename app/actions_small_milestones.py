"""Compare 10U compounding and principal recovery on the way to 100U and 1,000U."""
import argparse
from datetime import timedelta
from functools import partial
import gzip
import json
from pathlib import Path
from statistics import median

from app.actions_market_data import day, five_minute_rows, milliseconds
from app.actions_small_account import DATA, run_case
from app.actions_small_fast import CASES, WINDOWS
from app.select_binance import alternative_score
from app.weekly_rotation import funding_rows, get, rank


BASE_IDS = (19, 6, 9, 16, 18)


def extend_market(source, output, end):
    with gzip.open(source, "rt", encoding="utf-8") as handle:
        market = json.load(handle)
    start, finish = market["end"], milliseconds(end)
    if finish <= start:
        raise ValueError("Recent extension must end after the saved bundle")
    for symbol, data in market["symbols"].items():
        data["daily"].extend(get("klines", symbol=symbol, interval="1d", startTime=start,
                                 endTime=finish - 1, limit=500))
        data["funding"].extend(funding_rows(symbol, start, finish))
        data["bars"]["5"].extend(five_minute_rows(symbol, start, finish, "klines"))
        data["marks"]["5"].extend(
            [(row[6] + 1) * 1_000_000, row[4], row[2], row[3]]
            for row in five_minute_rows(symbol, start, finish, "markPriceKlines")
        )
        print("EXTENDED", symbol, flush=True)
    market["end"] = finish
    staged = output.with_suffix(".tmp")
    with gzip.open(staged, "wt", encoding="utf-8") as handle:
        json.dump(market, handle, separators=(",", ":"))
    staged.replace(output)


def run(base_id, recover, market, windows):
    base, preset, take_profit, threshold, multiplier = CASES[base_id]
    leverage, margin, cap, stop, compound, profile = base
    days = 7 if profile == "reversal" else 3
    scorer = None if profile == "baseline" else partial(alternative_score, profile=profile)
    policy = "recover" if recover else "compound"
    options = dict(parameters=(leverage, margin, cap, 3, preset, stop), windows=windows,
                   take_profit=take_profit, add_multiplier=multiplier, compound_exposure=compound,
                   rebalance_days=days, ranker=partial(rank, score=scorer),
                   selection=dict(profile=profile, days=days, policy=policy),
                   take_profit_min_withdrawn=10 if recover else 0,
                   withdrawal_steps=[dict(equity=threshold, amount=10)] if recover else None)
    path = DATA / f"milestones-{base_id}-{policy}-1000.json"
    run_case(base_id, market, output=path, account_take_profit=1000, **options)
    rows = json.loads(path.read_text())["windows"]
    reached_100 = [row for row in rows if "10" in row["targets"]]
    locked = []
    if reached_100:
        lock_path = DATA / f"milestones-{base_id}-{policy}-100.json"
        options["windows"] = [(row["start"], row["end"]) for row in reached_100]
        run_case(base_id, market, output=lock_path, account_take_profit=100, **options)
        locked = json.loads(lock_path.read_text())["windows"]
    return dict(case=base_id, policy=policy, windows=len(rows), touched_100=len(reached_100),
                locked_100=sum(is_locked(row, 100) for row in locked),
                locked_1000=sum(is_locked(row, 1000) for row in rows),
                breaches=sum(row["breached"] for row in rows),
                median_wealth=round(median(row["equity"] for row in rows), 4),
                recent=compact(rows[-1]), extreme=[compact(row) for row in rows[len(WINDOWS)-3:len(WINDOWS)]])


def is_locked(row, target):
    return (row["stop_reason"] == "account_take_profit" and row["open_cycles"] == 0
            and not row["breached"] and row["account_equity"] >= target)


def compact(row):
    return [row["start"], row["end"], round(row["equity"], 4), round(row["drawdown_pct"], 2), row["breached"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market-data", type=Path, required=True)
    parser.add_argument("--recent-end", type=day, required=True)
    parser.add_argument("--case", type=int, choices=BASE_IDS)
    args = parser.parse_args()
    recent = ((args.recent_end - timedelta(days=7)).date().isoformat(), args.recent_end.date().isoformat())
    extended = DATA / ("milestone-market-" + recent[1] + ".json.gz")
    if not extended.exists():
        extend_market(args.market_data, extended, args.recent_end)
    for base_id in (BASE_IDS if args.case is None else (args.case,)):
        for recover in (False, True):
            summary = run(base_id, recover, extended, WINDOWS + [recent])
            print("MILESTONE", json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
