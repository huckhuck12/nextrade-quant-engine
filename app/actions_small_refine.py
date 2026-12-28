"""Targeted small-account experiments ranked on chronological training windows."""

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
from statistics import median

from app.actions_small_account import DATA, run_case
from app.stress import write_json

TRAIN = [('2026-05-11', '2026-06-10'), ('2026-06-15', '2026-07-15'),
         ('2026-07-20', '2026-08-19'), ('2026-09-07', '2026-10-07')]
VALIDATION = [('2026-10-12', '2026-11-11'), ('2026-11-23', '2026-12-23')]
CONTINUOUS = [('2026-10-12', '2026-12-24')]
WINDOWS = TRAIN + VALIDATION + CONTINUOUS

# Leverage, initial margin, per-side notional cap, slots, preset, stop, TP.
FAST = (30, .5, 40, 2, '15m_1h', 50, 1.5)
HOURLY = (20, 1, 40, 2, '1h_4h', 50, 1.5)


def variants(base, changes):
    cases = [base]
    for index, values in changes:
        for value in values:
            case = list(base)
            case[index] = value
            cases.append(tuple(case))
    return cases


CASES = variants(FAST, [(0, [20, 40]), (1, [.75, 1]), (2, [20, 30, 60]),
                       (3, [1, 3]), (5, [30, 70]), (6, [.8, 1, 2])])
CASES += variants(HOURLY, [(0, [30, 40]), (1, [.5, .75]), (2, [30, 60]),
                         (3, [1, 3]), (5, [30, 70]), (6, [.8, 1, 2])])


def target_days(row, multiple):
    stamp = row['targets'].get(str(multiple))
    if stamp is None:
        return None
    start = datetime.fromisoformat(row['start'] + 'T00:00:00+00:00')
    return (datetime.fromisoformat(stamp) - start) / timedelta(days=1)


def metrics(rows):
    days = [target_days(row, 2) for row in rows]
    successful = [value for value in days if value is not None]
    return dict(windows=len(rows), doubles={str(limit): sum(value is not None and value <= limit for value in days)
                                          for limit in (7, 14, 30)},
                median_double_days=median(successful) if successful else None,
                fivefold=sum('5' in row['targets'] for row in rows),
                tenfold=sum('10' in row['targets'] for row in rows),
                breaches=sum(row['breached'] for row in rows),
                stops=sum(row['stop'] for row in rows),
                median_return=median(row['return_pct'] for row in rows),
                worst_return=min(row['return_pct'] for row in rows),
                max_drawdown=max(row['drawdown_pct'] for row in rows))


def rank_key(case):
    m = case['training']
    return (-m['doubles']['30'], -m['doubles']['14'], -m['doubles']['7'], m['breaches'],
            -m['median_return'], m['max_drawdown'])


def summarize(folder):
    cases = [json.loads(path.read_text()) for path in folder.rglob('refine-case-*.json')]
    if sorted(case['case_id'] for case in cases) != list(range(len(CASES))):
        raise ValueError('Incomplete case results')
    for case in cases:
        if [(row['start'], row['end']) for row in case['windows']] != WINDOWS:
            raise ValueError('Incomplete or inconsistent case windows')
        case['training'] = metrics(case['windows'][:len(TRAIN)])
    cases.sort(key=rank_key)
    # Freeze finalists using only training results; include both previous baselines.
    baseline_hourly = CASES.index(HOURLY)
    finalists = list(dict.fromkeys([c['case_id'] for c in cases[:4]] + [0, baseline_hourly]))
    for case in cases:
        if case['case_id'] in finalists:
            case['validation'] = metrics(case['windows'][len(TRAIN):len(TRAIN)+len(VALIDATION)])
    write_json(folder / 'refine-summary.json', dict(cases=cases, finalists=finalists))
    print('| ID | Leverage | Margin | Cap | Slots | Preset | Stop | TP | Train 7/14/30d doubles | Train median | Train breaches | Validation doubles | Validation median | Long equity |')
    print('|---|---:|---:|---:|---:|---|---:|---:|---|---:|---:|---:|---:|---:|')
    for case in cases:
        leverage, margin, cap, slots, preset, stop = case['parameters']
        m = case['training']
        counts = '/'.join(str(m['doubles'][str(days)]) for days in (7, 14, 30))
        validation = case.get('validation')
        holdout = (f"{validation['doubles']['30']}/2 | {validation['median_return']:+.2f}% | {case['windows'][-1]['equity']:.2f}"
                   if validation else '— | — | —')
        print(f"| {case['case_id']} | {leverage} | {margin} | {cap} | {slots} | {preset} | {stop} | {case['take_profit']} | {counts} | {m['median_return']:+.2f}% | {m['breaches']}/4 | {holdout} |")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        case = CASES[args.case]
        run_case(args.case, args.market_data, parameters=case[:6], windows=WINDOWS,
                 output=DATA / f'refine-case-{args.case}.json', take_profit=case[6])
    else:
        parser.error('Specify a case and market data, or a summary directory')
