"""Replay the recorded strategy inputs in an isolated Nautilus Sandbox."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from app import paper
from app.sandbox import StreamingSandbox


def replay(state_dir, start=None, end=None):
    initial = json.loads((state_dir / "initial.json").read_text(encoding="utf-8"))
    if end is not None and end <= initial["end"]:
        raise ValueError("Replay end must follow account initialization")

    uri = (state_dir / "events.sqlite").resolve().as_uri() + "?mode=ro"
    previous_root = paper.ROOT
    with TemporaryDirectory() as scratch, closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        journal_end = db.execute("SELECT MAX(ms) FROM events").fetchone()[0]
        if journal_end is None or (end is not None and end > journal_end):
            raise ValueError("Replay end is beyond the recorded events")
        cutoff = journal_end if end is None else end
        paper.ROOT = Path(scratch)
        try:
            account = StreamingSandbox(initial)
            try:
                return compare(db, account, start, cutoff)
            finally:
                if account.node.is_built():
                    account.loop.run_until_complete(account.node.kernel.stop_async())
                account.node.dispose()
        finally:
            paper.ROOT = previous_root


def compare(db, account, start, cutoff):
    events = fills = expected_fills = mismatched_events = 0
    first_difference = None
    rows = db.execute(
        "SELECT e.ms, e.payload, n.text FROM events e "
        "LEFT JOIN notifications n ON e.ms=n.ms WHERE e.ms<=? ORDER BY e.ms",
        (cutoff,),
    )
    for ms, payload, notification in rows:
        for strategy in account.strategies.values():
            strategy.paper_fills = []
        account.apply(json.loads(payload))
        if start is not None and ms < start:
            continue
        events += 1
        actual = paper.fill_messages(account.strategies)
        expected = [line for line in (notification or "").splitlines() if " 成交 " in line]
        fills += len(actual)
        expected_fills += len(expected)
        if expected != actual:
            mismatched_events += 1
            if first_difference is None:
                first_difference = dict(ms=ms, recorded=expected, replayed=actual)
    if not events:
        raise ValueError("No recorded events in the requested interval")
    status = account.status()
    summary = {key: status[key] for key in (
        "last_event", "orders", "equity", "drawdown", "withdrawn", "positions", "selection"
    )}
    return dict(events=events, recorded_fills=expected_fills, replayed_fills=fills,
                mismatched_events=mismatched_events, first_difference=first_difference,
                status=summary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--start", type=int, help="First event time to compare, inclusive (Unix milliseconds)")
    parser.add_argument("--end", type=int, help="Last event time to replay, inclusive (Unix milliseconds)")
    args = parser.parse_args(argv)
    if args.start is not None and args.end is not None and args.start > args.end:
        parser.error("--start must be <= --end")
    try:
        report = replay(args.state_dir, args.start, args.end)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
