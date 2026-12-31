"""Generate point-in-time rankings from the complete USDT perpetual pool."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from app import paper
from app.replay import exchange_info
from app.weekly_rotation import all_usdt_perpetuals


def parse_date(value):
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config/paper-small-d.json"))
    parser.add_argument("--start", type=parse_date, default=parse_date("2026-12-02"))
    parser.add_argument("--end", type=parse_date, default=parse_date("2026-12-30"))
    parser.add_argument("--step-days", type=int, default=7)
    parser.add_argument("--equity", type=float, default=10)
    parser.add_argument("--output", type=Path, default=Path("data/all-usdt-rankings.json"))
    args = parser.parse_args()

    config = paper.paper_config(args.config)
    specs = exchange_info()
    pool = all_usdt_perpetuals(specs)
    config["paper"]["candidate_pool"] = "all_usdt_perpetuals"

    rankings = []
    cutoff = args.start
    while cutoff < args.end:
        selection = paper.choose(
            int(cutoff.timestamp() * 1000),
            specs,
            config,
            equity=args.equity,
        )
        rankings.append(selection)
        print(selection, flush=True)
        from datetime import timedelta
        cutoff += timedelta(days=args.step_days)

    document = {
        "pool_size": len(pool),
        "pool": pool,
        "start": args.start.isoformat(),
        "end": args.end.isoformat(),
        "step_days": args.step_days,
        "equity": args.equity,
        "rankings": rankings,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"Saved {args.output} with {len(rankings)} ranking periods", flush=True)


if __name__ == "__main__":
    main()
