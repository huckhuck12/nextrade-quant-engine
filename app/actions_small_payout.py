"""Compare account profit locks and milestone withdrawals after actual close fills."""

import argparse
from datetime import datetime, timedelta
from functools import partial
from itertools import product
import json
from pathlib import Path
from statistics import median

from app import weekly_rotation
from app.actions_small_account import DATA, run_case
from app.actions_small_aggressive import CASES as AGGRESSIVE_CASES
from app.actions_small_refine import TRAIN, VALIDATION, WINDOWS
from app.actions_small_selection import alternative_score
from app.stress import write_json

BASE_IDS = (0, 13, 9, 19)
POLICIES = [('hold', None, []), ('lock20', 20, []), ('lock50', 50, []), ('lock100', 100, []),
            ('recover10', None, [(20, 10)]), ('ladder', None, [(20, 10), (50, 20), (100, 50)])]
CASES = list(product(BASE_IDS, POLICIES))


def run_payout(case_id, market_data, cases=CASES, prefix='payout', take_profit_min_withdrawn=0,
               windows=WINDOWS, stress=False):
    base_id, (policy, target, steps) = cases[case_id]
    (leverage, margin, cap, stop), compound, profile = AGGRESSIVE_CASES[base_id]
    days = 3 if profile == 'baseline' else 7
    scorer = None if profile == 'baseline' else partial(alternative_score, profile=profile)
    run_case(case_id, market_data, parameters=(leverage, margin, cap, 3, '15m_1h', stop),
             windows=windows, output=DATA / f'{prefix}-case-{case_id}.json',
             ranker=partial(weekly_rotation.rank, score=scorer), rebalance_days=days,
             selection=dict(profile=profile, days=days, base_id=base_id, policy=policy),
             compound_exposure=compound, account_take_profit=target,
             withdrawal_steps=[dict(equity=equity, amount=amount) for equity, amount in steps],
             take_profit_min_withdrawn=take_profit_min_withdrawn, stress=stress)


def recovery_days(row):
    total = 0
    for payout in row['withdrawals']:
        total += payout['amount']
        if total >= 10 - 1e-8:
            start = datetime.fromisoformat(row['start'] + 'T00:00:00+00:00')
            return (datetime.fromisoformat(payout['at']) - start) / timedelta(days=1)
    return None


def outcomes(rows):
    recovery = [days for row in rows if (days := recovery_days(row)) is not None]
    return dict(windows=len(rows), median_wealth=median(row['equity'] for row in rows),
                final_doubles=sum(row['equity'] >= 20 for row in rows),
                final_fivefold=sum(row['equity'] >= 50 for row in rows),
                final_tenfold=sum(row['equity'] >= 100 for row in rows),
                wealth_doubles=sum('2' in row['wealth_targets'] for row in rows),
                wealth_fivefold=sum('5' in row['wealth_targets'] for row in rows),
                wealth_tenfold=sum('10' in row['wealth_targets'] for row in rows),
                breaches=sum(row['breached'] for row in rows), near_loss=sum(row['equity'] <= 1 for row in rows),
                principal_recovered=len(recovery), fastest_recovery_days=min(recovery) if recovery else None,
                profit_locked=sum(row['stop_reason'] == 'account_take_profit' and row['open_cycles'] == 0 and not row['breached'] for row in rows))


def summarize(folder, expected_cases=CASES, prefix='payout'):
    cases = [json.loads(path.read_text()) for path in folder.rglob(f'{prefix}-case-*.json')]
    if sorted(case['case_id'] for case in cases) != list(range(len(expected_cases))):
        raise ValueError('Incomplete payout scan')
    for case in cases:
        if [(row['start'], row['end']) for row in case['windows']] != WINDOWS:
            raise ValueError('Inconsistent payout scan')
        case['training'] = outcomes(case['windows'][:len(TRAIN)])
        case['validation'] = outcomes(case['windows'][len(TRAIN):len(TRAIN)+len(VALIDATION)])
        case['all'] = outcomes(case['windows'])
    cases.sort(key=lambda case: (-case['training']['final_doubles'], -case['training']['median_wealth'],
                                 case['training']['near_loss'], case['case_id']))
    finalists = list(dict.fromkeys([case['case_id'] for case in cases[:4]] + [index for index, (_, p) in enumerate(expected_cases) if p[0] == 'hold']))
    write_json(folder / f'{prefix}-summary.json', dict(cases=cases, finalists=finalists))
    print('| ID | Base | Policy | Train final 2x | Train median wealth | Validation final 2x | All recovered | All locked | All final 5x/10x | Breaches | Long account | Long withdrawn | Long total |')
    print('|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|')
    for case in cases:
        s, t, v, a = case['selection'], case['training'], case['validation'], case['all']
        long = case['windows'][-1]
        print(f"| {case['case_id']} | {s['base_id']} | {s['policy']} | {t['final_doubles']}/4 | {t['median_wealth']:.2f} | {v['final_doubles']}/2 | {a['principal_recovered']}/7 | {a['profit_locked']}/7 | {a['final_fivefold']}/{a['final_tenfold']} | {a['breaches']}/7 | {long['account_equity']:.2f} | {long['withdrawn']:.2f} | {long['equity']:.2f} |")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        run_payout(args.case, args.market_data)
    else:
        parser.error('Specify a case and market data, or a summary directory')
