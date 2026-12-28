"""Higher-exposure 10 USDT experiments with fixed and proportional portfolio caps."""

import argparse
from functools import partial
from itertools import product
import json
from pathlib import Path
from statistics import mean

from app import weekly_rotation
from app.actions_small_account import DATA, run_case
from app.actions_small_refine import TRAIN, VALIDATION, WINDOWS, metrics, rank_key, target_days
from app.actions_small_selection import alternative_score
from app.stress import write_json

# leverage, initial first margin, initial side cap, drawdown stop
BASES = [(30, .5, 40, 50), (50, 1, 80, 70), (50, 1.5, 120, 80),
         (50, 2, 160, 90), (50, .75, 80, 70), (75, 1, 120, 80),
         (40, 1, 80, 70), (50, 1, 80, 0), (50, 1.5, 120, 0)]
CASES = [(base, compound, 'baseline') for base, compound in product(BASES, (False, True))]
CASES += [(base, compound, 'reversal') for base, compound in product(BASES[1:3], (False, True))]


def run_aggressive(case_id, market_data):
    (leverage, margin, cap, stop), compound, profile = CASES[case_id]
    days = 3 if profile == 'baseline' else 7
    scorer = None if profile == 'baseline' else partial(alternative_score, profile=profile)
    run_case(case_id, market_data, parameters=(leverage, margin, cap, 3, '15m_1h', stop),
             windows=WINDOWS, output=DATA / f'aggressive-case-{case_id}.json',
             ranker=partial(weekly_rotation.rank, score=scorer), rebalance_days=days,
             selection=dict(profile=profile, days=days), compound_exposure=compound)


def outcome(rows):
    result = metrics(rows)
    result.update(final_doubles=sum(row['equity'] >= 20 for row in rows),
                  final_near_loss=sum(row['equity'] <= 1 for row in rows),
                  mean_margin_pct=mean(row['average_initial_margin_utilization_pct'] for row in rows))
    for multiple in (2, 5, 10):
        hits = [days for row in rows if (days := target_days(row, multiple)) is not None]
        result[f'fastest_{multiple}x_days'] = min(hits) if hits else None
    return result


def summarize(folder):
    cases = [json.loads(path.read_text()) for path in folder.rglob('aggressive-case-*.json')]
    if sorted(case['case_id'] for case in cases) != list(range(len(CASES))):
        raise ValueError('Incomplete aggressive scan')
    for case in cases:
        if [(row['start'], row['end']) for row in case['windows']] != WINDOWS:
            raise ValueError('Inconsistent aggressive scan')
        case['training'] = outcome(case['windows'][:len(TRAIN)])
    cases.sort(key=rank_key)
    finalists = list(dict.fromkeys([case['case_id'] for case in cases[:5]] + [0, 1]))
    for case in cases:
        case['validation'] = outcome(case['windows'][len(TRAIN):len(TRAIN)+len(VALIDATION)])
        case['all'] = outcome(case['windows'])
    write_json(folder / 'aggressive-summary.json', dict(cases=cases, finalists=finalists))
    print('| ID | Leverage | Margin | Side cap | Stop | Compound exposure | Score | Train 7/14/30d doubles | Train median | All breaches | All 5x/10x | Validation median | Long equity | Long DD |')
    print('|---|---:|---:|---:|---:|---|---|---|---:|---:|---:|---:|---:|---:|')
    for case in cases:
        leverage, margin, cap, _, _, stop = case['parameters']
        m, a, holdout = case['training'], case['all'], case['validation']
        counts = '/'.join(str(m['doubles'][str(days)]) for days in (7, 14, 30))
        long = case['windows'][-1]
        print(f"| {case['case_id']} | {leverage} | {margin} | {cap} | {stop} | {case['compound_exposure']} | {case['selection']['profile']} | {counts} | {m['median_return']:+.2f}% | {a['breaches']}/7 | {a['fivefold']}/{a['tenfold']} | {holdout['median_return']:+.2f}% | {long['equity']:.2f} | {long['drawdown_pct']:.2f}% |")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        run_aggressive(args.case, args.market_data)
    else:
        parser.error('Specify a case and market data, or a summary directory')
