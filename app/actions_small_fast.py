"""Native 5-minute execution, tighter aggregate exits and early capital recovery."""

import argparse
from functools import partial
import json
from pathlib import Path
from statistics import median

from app import weekly_rotation
from app.actions_small_account import DATA, run_case
from app.actions_small_directional import WINDOWS as STRESS_WINDOWS
from app.actions_small_payout import outcomes
from app.actions_small_refine import TRAIN, VALIDATION, CONTINUOUS
from app.select_binance import alternative_score
from app.stress import write_json

WINDOWS = TRAIN + VALIDATION + CONTINUOUS + STRESS_WINDOWS
# leverage, first margin, side cap, drawdown stop, proportional portfolio caps, score
B = (50, 1, 80, 70, True, 'reversal')
C = (50, .75, 80, 70, True, 'baseline')
# base, preset, aggregate take-profit, recovery threshold, add multiplier
CASES = [(base, '15m_1h', 1.5, 20, 1.0) for base in (B, C)]
CASES += [(base, '5m_30m', tp, recover, add) for base in (B, C) for tp, recover, add in (
    (1.5, 20, 1), (1, 20, 1), (.5, 20, 1), (1, 15, 1), (.5, 15, 1), (1, 15, 1.2), (1, 15, 1.5))]
CASES += [((50, 1.5, 120, 80, True, 'baseline'), '5m_30m', 1, 15, 1.2),
          ((75, 1.5, 120, 80, True, 'baseline'), '5m_30m', 1, 15, 1.2),
          ((50, 2, 160, 90, True, 'baseline'), '5m_30m', .5, 15, 1.5),
          ((30, .5, 40, 50, False, 'baseline'), '5m_30m', .5, 15, 1)]


def run_fast(case_id, market_data):
    (leverage, margin, cap, stop, compound, profile), preset, tp, recover, add = CASES[case_id]
    days = 7 if profile == 'reversal' else 3
    scorer = None if profile == 'baseline' else partial(alternative_score, profile=profile)
    run_case(case_id, market_data, parameters=(leverage, margin, cap, 3, preset, stop),
             windows=WINDOWS, output=DATA / f'fast-case-{case_id}.json', take_profit=tp,
             ranker=partial(weekly_rotation.rank, score=scorer), rebalance_days=days,
             selection=dict(profile=profile, days=days), compound_exposure=compound,
             add_multiplier=add, account_take_profit=100, take_profit_min_withdrawn=10,
             withdrawal_steps=[dict(equity=recover, amount=10)])


def summarize(folder):
    cases = [json.loads(path.read_text()) for path in folder.rglob('fast-case-*.json')]
    if sorted(case['case_id'] for case in cases) != list(range(len(CASES))):
        raise ValueError('Incomplete fast scan')
    for case in cases:
        if [(row['start'], row['end']) for row in case['windows']] != WINDOWS:
            raise ValueError('Inconsistent fast scan windows')
        rows = case['windows']
        case['training'] = outcomes(rows[:len(TRAIN)])
        case['validation'] = outcomes(rows[len(TRAIN):len(TRAIN)+len(VALIDATION)])
        case['long'] = rows[len(TRAIN)+len(VALIDATION)]
        case['stress'] = outcomes(rows[-len(STRESS_WINDOWS):])
        case['all'] = outcomes(rows)
        case['median_trades_30d'] = median(row['trades'] for row in rows[:len(TRAIN)+len(VALIDATION)])
    cases.sort(key=lambda case: (-case['training']['principal_recovered'], -case['training']['median_wealth'],
                                 case['training']['breaches'], case['case_id']))
    write_json(folder / 'fast-summary.json', dict(cases=cases, finalists=[case['case_id'] for case in cases[:4]]))
    print('| ID | Leverage | Margin | Cap | Preset | TP | Recover | Add | Train recovered | Train median | Validation recovered | All recovered | All breached | 100U locked | Median 30d cycles | Long wealth | Stress worst |')
    print('|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|')
    for case in cases:
        leverage, margin, cap, _, preset, _ = case['parameters']
        t, v, a = case['training'], case['validation'], case['all']
        stress_worst = min(row['equity'] for row in case['windows'][-len(STRESS_WINDOWS):])
        print(f"| {case['case_id']} | {leverage} | {margin} | {cap} | {preset} | {case['take_profit']} | {case['withdrawal_steps'][0]['equity']} | {case['add_multiplier']} | {t['principal_recovered']}/4 | {t['median_wealth']:.2f} | {v['principal_recovered']}/2 | {a['principal_recovered']}/{len(WINDOWS)} | {a['breaches']}/{len(WINDOWS)} | {a['profit_locked']} | {case['median_trades_30d']} | {case['long']['equity']:.2f} | {stress_worst:.2f} |")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        run_fast(args.case, args.market_data)
    else:
        parser.error('Specify a case and market data, or a summary directory')
