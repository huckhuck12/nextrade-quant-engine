"""Focused stress replay of the strongest observed 72-hour market moves."""

import argparse
import json
from pathlib import Path

from app.actions_small_payout import run_payout
from app.stress import write_json

# Include seven days before each peak move and at least two complete days after.
WINDOWS = [('2026-05-27', '2026-06-09'), ('2026-08-11', '2026-08-25'), ('2026-11-25', '2026-12-08')]
CASES = [(0, ('recover10_lock100', 100, [(20, 10)])), (19, ('recover10_lock100', 100, [(20, 10)])),
         (9, ('recover10_lock100', 100, [(20, 10)])), (19, ('lock100', 100, []))]


def summarize(folder):
    cases = sorted((json.loads(path.read_text()) for path in folder.rglob('directional-case-*.json')),
                   key=lambda case: case['case_id'])
    if [case['case_id'] for case in cases] != list(range(len(CASES))):
        raise ValueError('Incomplete directional stress scan')
    print('| Case | Base | Policy | Start | End | Final wealth | Drawdown | Maintenance breach | Adverse slice minimum | Adverse slice breach upper bound |')
    print('|---|---|---|---|---|---:|---:|---|---:|---:|')
    for case in cases:
        if [(row['start'], row['end']) for row in case['windows']] != WINDOWS:
            raise ValueError('Incomplete directional stress windows')
        for row in case['windows']:
            print(f"| {case['case_id']} | {case['selection']['base_id']} | {case['selection']['policy']} | {row['start']} | {row['end']} | {row['equity']:.2f} | {row['drawdown_pct']:.2f}% | {row['breached']} | {row.get('adverse_slice_min_headroom')} | {row.get('adverse_slice_breach_count')} |")
    write_json(folder / 'directional-summary.json', dict(cases=cases))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        run_payout(args.case, args.market_data, cases=CASES, prefix='directional', windows=WINDOWS,
                   take_profit_min_withdrawn=10 if CASES[args.case][1][2] else 0, stress=True)
    else:
        parser.error('Specify a case and market data, or a summary directory')
