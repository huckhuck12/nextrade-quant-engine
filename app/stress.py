"""Compare leverage and first-order sizing on a recent directional BTC window."""
import argparse
from datetime import datetime, timedelta, timezone
from itertools import product
import json
from pathlib import Path

from app.baseline import candles, utc, HOUR
from app.replay import main as replay

DATA = Path("/app/data")


def write_json(path, data):
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(data, indent=2) + "\n")
    staged.replace(path)


def recent_trend():
    latest = int(datetime.now(timezone.utc).timestamp() * 1000) // (4 * HOUR) * (4 * HOUR)
    rows = candles("BTCUSDT", latest - 90 * 24 * HOUR, latest)
    points = [(int(row[6]) + 1, float(row[4])) for row in rows]
    periods = [(end_time, start_time, end_px / start_px - 1)
               for (start_time, start_px), (end_time, end_px) in zip(points, points[72:])]
    qualifying = [period for period in periods if abs(period[2]) >= 0.10]
    end, start, change = qualifying[-1] if qualifying else max(periods, key=lambda item: abs(item[2]))
    first = (start - 7 * 24 * HOUR) // (4 * HOUR) * (4 * HOUR)
    last = min(latest, (end + 2 * 24 * HOUR + 4 * HOUR - 1) // (4 * HOUR) * (4 * HOUR))
    return dict(start=utc(first), end_exclusive=utc(last), move_start=utc(start), move_end=utc(end),
                btc_72h_return_pct=round(change * 100, 6), met_threshold=bool(qualifying),
                selection="Most recent BTC 72-hour absolute return >=10% in 90 days; strongest if none")


def summarize(report, first_margin):
    symbols = report["symbols"]
    risk = report["cross_margin_audit"]
    return dict(leverage=report["leverage"], first_margin=first_margin,
                target_first_notional=report["leverage"] * first_margin,
                marked_equity=risk["final_equity"], mark_drawdown_pct=risk["max_drawdown_pct"],
                min_headroom=risk["minimum_maintenance_headroom"], close_breaches=risk["maintenance_breach_hours"],
                min_estimated_free_margin=risk["minimum_estimated_free_margin"],
                first_breach=risk.get("first_maintenance_breach"),
                min_adverse_hour_headroom=risk["adverse_hour_min_headroom"],
                adverse_hour_breach_bound=risk["adverse_hour_breach_upper_bound_count"],
                shock_headroom=risk["common_shock_min_headroom"],
                fees=report["total_trade_fees"], funding=report["funding_net"],
                entries={s: row["fills"].get("entry", 0) for s, row in symbols.items()},
                skipped_entries={s: row["below_minimum"].get("entry", 0) for s, row in symbols.items()},
                rejections=sum(sum(row["rejections"].values()) for row in symbols.values()))


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--full-window", action="store_true")
    group.add_argument("--prior-window", action="store_true")
    parser.add_argument("--candidate-only", action="store_true")
    args = parser.parse_args()
    reference = json.loads((DATA / "binance-portfolio-60d.json").read_text())
    window = {key: reference[key] for key in ("start", "end_exclusive")} if args.full_window else recent_trend()
    if args.prior_window:
        prior_end = datetime.fromisoformat(reference["start"])
        prior_start = prior_end - timedelta(days=60)
        window = dict(start=prior_start.isoformat(), end_exclusive=prior_end.isoformat())
    print(json.dumps(window), flush=True)
    window_file = "prior-60d.json" if args.prior_window else (
        "full-60d.json" if args.full_window else "latest-btc-trend.json")
    window_path = DATA / window_file
    write_json(window_path, window)
    baseline = json.loads((DATA / "binance-portfolio-60d.json").read_text())
    config_dir = DATA / "stress-configs"
    config_dir.mkdir(exist_ok=True)
    rows = []
    combinations = [(10, 15)]
    if not args.candidate_only:
        combinations = list(product((5, 10, 20, 30), (5, 10, 20))) + combinations
    for leverage, first_margin in combinations:
        config = dict(baseline["config"], leverage=leverage,
                      long_first_margin=first_margin, short_first_margin=first_margin)
        path = config_dir / f"{leverage}x-{first_margin}u.json"
        write_json(path, config)
        report = replay(["--config", str(path), "--window", str(window_path), "--stress"])
        row = summarize(report, first_margin)
        rows.append(row)
        print("GRID", json.dumps(row), flush=True)
    name = "binance-prior-60d-grid.json" if args.prior_window else (
        "binance-60d-grid.json" if args.full_window else "binance-stress-grid.json")
    if args.candidate_only:
        name = "candidate-" + name
    write_json(DATA / name, dict(window=window, comparisons=rows))
    print(f"GRID_DONE rows={len(rows)}", flush=True)


if __name__ == "__main__":
    main()
