"""Recover 10 USDT first, then lock profit at 100 USDT of active equity."""

import argparse
from pathlib import Path

from app.actions_small_payout import run_payout, summarize

CASES = [(base_id, ('recover10_lock100', 100, [(20, 10)])) for base_id in (0, 13, 9, 19, 5, 7)]


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize, expected_cases=CASES, prefix='hybrid')
    elif args.case is not None and args.market_data is not None:
        run_payout(args.case, args.market_data, cases=CASES, prefix='hybrid', take_profit_min_withdrawn=10)
    else:
        parser.error('Specify a case and market data, or a summary directory')
