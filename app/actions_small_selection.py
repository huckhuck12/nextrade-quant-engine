"""Selection-only experiments on a fixed 10 USDT strategy."""

import argparse
from functools import partial
from itertools import product
import json
from pathlib import Path
from statistics import mean

from app import weekly_rotation
from app.actions_small_account import DATA, run_case
from app.actions_small_refine import TRAIN, VALIDATION, WINDOWS, metrics, rank_key
from app.select_binance import points
from app.stress import write_json

# Existing score: full count/frequency comparison. Alternative scores: selected counts.
CASES = [dict(profile='baseline', slots=slots, days=days, minimum_score=None)
         for slots, days in product((1, 2, 3, 4, 5, 7), (7, 3, 1))]
CASES += [dict(profile=profile, slots=slots, days=days, minimum_score=None)
          for profile, slots, days in product(('reversal', 'risk'), (3, 7), (7, 3, 1))]
CASES += [dict(profile=profile, slots=7, days=3, minimum_score=minimum)
          for profile, minimum in product(('baseline', 'reversal', 'risk'), (65, 75))]


def alternative_score(m, candles, profile):
    # Daily tail size is a historical proxy for abrupt reversal risk, not tick-level spikes.
    wicks = sorted(100 * max(float(row[2]) - max(float(row[1]), float(row[4])),
                             min(float(row[1]), float(row[4])) - float(row[3])) / float(row[1])
                   for row in candles)
    m['daily_wick_p90_pct'] = wicks[53]
    original = points(m)
    quality = dict(reversals=original['reversals']/30, range=original['range']/20,
                   daily_range=min(m['average_daily_range_pct']/8, 1),
                   trend=original['low_directionality']/20, streak=original['short_streaks']/15,
                   six_day=max(0, 1-m['max_abs_6d_return_pct']/40),
                   wick=max(0, 1-m['daily_wick_p90_pct']/12),
                   liquidity=original['liquidity']/10, funding=original['lower_funding']/5)
    weights = (35, 5, 15, 10, 10, 10, 10, 3, 2) if profile == 'reversal' else (20, 10, 10, 15, 10, 15, 10, 5, 5)
    return sum(value * weight for value, weight in zip(quality.values(), weights))


def select_case(case_id, market_data):
    case = CASES[case_id]
    scorer = None if case['profile'] == 'baseline' else partial(alternative_score, profile=case['profile'])
    run_case(case_id, market_data, parameters=(30, .5, 40, case['slots'], '15m_1h', 50),
             windows=WINDOWS, output=DATA / f'selection-case-{case_id}.json',
             ranker=partial(weekly_rotation.rank, score=scorer), rebalance_days=case['days'],
             minimum_score=case['minimum_score'], selection=case)


def summarize(folder):
    cases = [json.loads(path.read_text()) for path in folder.rglob('selection-case-*.json')]
    if sorted(case['case_id'] for case in cases) != list(range(len(CASES))):
        raise ValueError('Incomplete selection scan')
    for case in cases:
        if case['selection'] != CASES[case['case_id']] or [(row['start'], row['end']) for row in case['windows']] != WINDOWS:
            raise ValueError('Inconsistent selection scan')
        case['training'] = metrics(case['windows'][:len(TRAIN)])
    cases.sort(key=rank_key)
    control = CASES.index(dict(profile='baseline', slots=3, days=7, minimum_score=None))
    finalists = list(dict.fromkeys([case['case_id'] for case in cases[:5]] + [control]))
    for case in cases:
        case['validation'] = metrics(case['windows'][len(TRAIN):len(TRAIN)+len(VALIDATION)])
        case['average_margin_pct'] = mean(row['average_initial_margin_utilization_pct'] for row in case['windows'][:len(TRAIN)])
        case['average_active'] = mean(row['average_active_symbols'] for row in case['windows'][:len(TRAIN)])
        case['peak_selected'] = max(len(period['symbols']) for row in case['windows'] for period in row['selected'])
        case['peak_active'] = max(row['peak_active_symbols'] for row in case['windows'])
    write_json(folder / 'selection-summary.json', dict(cases=cases, finalists=finalists, control=control))
    print('| ID | Score | Slots | Days | Threshold | Train doubles | Train median | Train breaches | Mean margin % | Mean active | Peak selected/active | Validation median | Long equity |')
    print('|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|')
    for case in cases:
        s, m = case['selection'], case['training']
        holdout = case['validation']
        threshold = '-' if s['minimum_score'] is None else s['minimum_score']
        print(f"| {case['case_id']} | {s['profile']} | {s['slots']} | {s['days']} | {threshold} | {m['doubles']['30']}/4 | {m['median_return']:+.2f}% | {m['breaches']}/4 | {case['average_margin_pct']:.2f} | {case['average_active']:.2f} | {case['peak_selected']}/{case['peak_active']} | {holdout['median_return']:+.2f}% | {case['windows'][-1]['equity']:.2f} |")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        select_case(args.case, args.market_data)
    else:
        parser.error('Specify a case and market data, or a summary directory')
