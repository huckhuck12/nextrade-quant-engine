"""Replay raw Binance WebSocket events through the same Sandbox strategy."""
import argparse
import json
import sqlite3
from pathlib import Path

from app import sandbox


def load_events(state_dir, start=None, end=None, batch_ms=250):
    uri = (state_dir / "events.sqlite").resolve().as_uri() + "?mode=ro"
    query = "SELECT ms, kind, symbol, payload FROM raw_events"
    args = []
    clauses = []
    if start is not None:
        clauses.append("ms >= ?")
        args.append(start)
    if end is not None:
        clauses.append("ms < ?")
        args.append(end)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY sequence"
    grouped = {}
    with sqlite3.connect(uri, uri=True) as db:
        for ms, kind, symbol, payload in db.execute(query, args):
            bucket = (int(ms) // batch_ms) * batch_ms
            item = json.loads(payload)
            event = grouped.setdefault(bucket, {"ms": bucket, "trades": []})
            if kind == "aggTrade":
                event["trades"].append([symbol, item["p"]])
    return [grouped[key] for key in sorted(grouped)]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--start", type=int)
    parser.add_argument("--end", type=int)
    parser.add_argument("--batch-ms", type=int, default=250)
    args = parser.parse_args(argv)
    if args.batch_ms <= 0:
        parser.error("batch-ms must be positive")
    initial = json.loads((args.state_dir / "initial.json").read_text())
    events = load_events(args.state_dir, args.start, args.end, args.batch_ms)
    print(json.dumps(sandbox.run(initial, events), default=str))


if __name__ == "__main__":
    main()
