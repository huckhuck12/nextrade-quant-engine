"""Independent 10 USDT historical experiments with actual exchange rules."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from statistics import median

from app import replay, weekly_rotation
from app.actions_market_data import bind
from app.stress import write_json

DATA = Path('/app/data')
WINDOWS = [
    ('2026-05-11', '2026-06-08'), ('2026-07-06', '2026-08-03'),
    ('2026-09-07', '2026-10-05'), ('2026-11-16', '2026-12-14'),
    ('2026-05-11', '2026-08-31'), ('2026-08-31', '2026-12-24'),
]
# leverage, initial first margin, initial side cap, slots, preset, drawdown stop
CASES = [
    (10, 1, 20, 1, '1h_4h', 50), (20, .5, 20, 1, '1h_4h', 50),
    (20, 1, 40, 2, '1h_4h', 50), (30, .5, 40, 2, '1h_4h', 50),
    (30, 1, 40, 1, '1h_4h', 0), (50, .5, 40, 2, '1h_4h', 50),
    (20, 2, 40, 1, '1h_4h', 0), (50, 1, 40, 1, '1h_4h', 0),
    (20, 1, 40, 2, '15m_1h', 50), (30, .5, 40, 2, '15m_1h', 50),
    (50, .5, 40, 2, '15m_1h', 0), (30, 1, 40, 3, '15m_1h', 0),
]


def day(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def run_case(case_id, market_data, *, parameters=None, windows=None, output=None, take_profit=1.5,
             ranker=weekly_rotation.rank, rebalance_days=7, minimum_score=None, selection=None,
             compound_exposure=False, account_take_profit=None, withdrawal_steps=None, take_profit_min_withdrawn=0,
             stress=False, add_multiplier=1.0):
    parameters = CASES[case_id] if parameters is None else parameters
    windows = WINDOWS if windows is None else windows
    leverage, margin, cap, slots, preset, stop = parameters
    config = json.loads(Path('/app/config/side200-compound.json').read_text())
    minutes, filter_minutes = {'1h_4h': (60, 240), '15m_1h': (15, 60), '5m_30m': (5, 30)}[preset]
    config.update(initial_cash=10, leverage=leverage, long_first_margin=margin, short_first_margin=margin,
                  max_notional_per_side=cap, max_one_sided_notional=cap, timeframe_preset=preset,
                  timeframe_minutes=minutes, funding_interval_bars=480 // minutes, take_profit_pct=take_profit,
                  add_multiplier=add_multiplier)
    config['entry'].update(trend_timeframe_minutes=minutes, filter_timeframe_minutes=filter_minutes)
    config['risk'].update(gross_exposure_limit=cap*2, net_exposure_limit=cap, portfolio_stop_enabled=bool(stop),
                          max_drawdown_pct=stop, sample_minutes=min(minutes, 15), stop_on_maintenance=True)
    config['sizing'].update(first_margin_pct=margin*10, side_cap_pct=cap*10, monthly_withdraw_pct=0)
    if compound_exposure:
        config['sizing'].update(gross_exposure_mode='equity_pct', gross_exposure_pct=cap*20,
                                net_exposure_mode='equity_pct', net_exposure_pct=cap*10)
    if account_take_profit is not None:
        config['risk']['account_take_profit_equity'] = account_take_profit
        config['risk']['account_take_profit_min_withdrawn'] = take_profit_min_withdrawn
    if withdrawal_steps:
        config['sizing']['equity_withdrawal_steps'] = withdrawal_steps
    # Selection checks the initial order after the same side cap as the strategy.
    ranking_config = dict(config, long_first_margin=min(margin, cap/leverage))
    market, historical = bind(market_data, day(min(start for start, _ in windows)), day(max(end for _, end in windows)))
    tiers = json.loads((DATA / 'binance-margin-tiers.json').read_text())['brackets']
    pool = [s for s in weekly_rotation.POOL if tiers[s][0]['initialLeverage'] >= leverage]
    rows = []
    output = DATA / f'small-case-{case_id}.json' if output is None else output
    config_path = DATA / 'small-config.json'
    write_json(config_path, config)
    for index, (begin, finish) in enumerate(windows):
        start, end = day(begin), day(finish)
        cutoff = start - timedelta(days=start.weekday()) if rebalance_days == 7 else start
        history = historical(pool, cutoff, end)
        weeks = []
        while cutoff < end:
            ranked = ranker(cutoff, market, history, ranking_config)
            eligible = [r for r in ranked if minimum_score is None or r['score'] >= minimum_score]
            picked = eligible[:slots]
            weeks.append(dict(start=cutoff.isoformat(), symbols=[r['symbol'] for r in picked],
                              eligible_count=len(eligible), scores={r['symbol']: r['score'] for r in picked}))
            cutoff += timedelta(days=rebalance_days)
        base = dict(start=begin, end=finish, days=(end-start).days, selected=weeks)
        if not any(week['symbols'] for week in weeks):
            rows.append(dict(base, equity=10, return_pct=0, drawdown_pct=0, trades=0, fees=0, funding=0,
                             targets={}, breached=False, stop=False, eligible=False, entries=0, below_minimum=0,
                             average_initial_margin_utilization_pct=0, average_active_symbols=0, peak_active_symbols=0,
                             account_equity=10, withdrawn=0, withdrawals=[], wealth_targets={}, stop_reason=None, open_cycles=0))
            continue
        schedule = DATA / f'small-schedule-{index}.json'
        write_json(schedule, dict(max_symbols=slots, weeks=weeks, allow_empty_weeks=True))
        window = DATA / f'small-window-{index}.json'
        write_json(window, dict(start=start.isoformat(), end_exclusive=end.isoformat()))
        write_json(DATA / 'binance-portfolio-60d.json', dict(start=start.isoformat(), end_exclusive=end.isoformat(),
                   warmup_days=14, symbols=pool, config=config))
        args = ['--config', str(config_path), '--window', str(window), '--schedule', str(schedule)]
        if stress:
            args.append('--stress')
        report = replay.main(args)
        audit = report['cross_margin_audit']
        breached = audit['first_maintenance_breach'] is not None
        # A maintenance breach is a failed trial; conservatively score it as a lost 10U stake.
        account_equity = 0 if breached else audit['final_equity']
        equity = account_equity + audit['withdrawn']
        trigger = report['stop_loss']['portfolio_trigger']
        rows.append(dict(base, equity=equity, marked_equity=audit['final_equity'], return_pct=(equity/10-1)*100,
                         drawdown_pct=audit['max_drawdown_pct'], trades=report['completed_cycles'], fees=report['total_trade_fees'],
                         funding=report['funding_net'], targets=audit['first_equity_targets'], breached=breached,
                         stop=bool(trigger), stop_reason=trigger.get('reason') if trigger else None, eligible=True,
                         account_equity=account_equity, withdrawn=audit['withdrawn'], withdrawals=report.get('withdrawals', []),
                         wealth_targets=audit['first_wealth_targets'], open_cycles=report['open_cycles'],
                         minimum_maintenance_headroom=audit['minimum_maintenance_headroom'],
                         adverse_slice_min_headroom=audit['adverse_hour_min_headroom'],
                         adverse_slice_breach_count=audit['adverse_hour_breach_upper_bound_count'],
                         average_initial_margin_utilization_pct=audit['average_initial_margin_utilization_pct'],
                         average_active_symbols=audit['average_active_symbols'], peak_active_symbols=audit['peak_active_symbols'],
                         entries=sum(s['fills'].get('entry', 0) for s in report['symbols'].values()),
                         below_minimum=sum(s['below_minimum'].get('entry', 0) for s in report['symbols'].values())))
        write_json(output, dict(case_id=case_id, parameters=parameters, take_profit=take_profit, selection=selection,
                                compound_exposure=compound_exposure, account_take_profit=account_take_profit,
                                withdrawal_steps=withdrawal_steps, take_profit_min_withdrawn=take_profit_min_withdrawn,
                                add_multiplier=add_multiplier, windows=rows))
    write_json(output, dict(case_id=case_id, parameters=parameters, take_profit=take_profit, selection=selection,
                            compound_exposure=compound_exposure, account_take_profit=account_take_profit,
                            withdrawal_steps=withdrawal_steps, take_profit_min_withdrawn=take_profit_min_withdrawn,
                            add_multiplier=add_multiplier, windows=rows))
    print('SMALL_CASE', case_id, len(rows), 'windows completed', flush=True)


def summarize(folder):
    cases = [json.loads(path.read_text()) for path in folder.rglob('small-case-*.json')]
    if len(cases) != len(CASES) or any(len(case['windows']) != len(WINDOWS) for case in cases):
        raise ValueError('Incomplete case results')
    for case in cases:
        rows = case['windows']
        case['short_doubles'] = sum('2' in row['targets'] for row in rows[:4])
        case['long_doubles'] = sum('2' in row['targets'] for row in rows[4:])
        case['short_median_return'] = median(row['return_pct'] for row in rows[:4])
        case['breaches'] = sum(row['breached'] for row in rows)
    cases.sort(key=lambda case: (-case['short_doubles'], -case['long_doubles'], case['breaches'], -case['short_median_return']))
    write_json(folder / 'small-summary.json', cases)
    print('| Case | Leverage | First margin | Cap | Slots | Preset | Stop | 28d doubles | Long doubles | 28d median | Breaches | Long returns |')
    print('|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---|')
    for case in cases:
        leverage, margin, cap, slots, preset, stop = case['parameters']
        returns = ' / '.join(f"{row['return_pct']:+.2f}%" for row in case['windows'][4:])
        print(f"| {case['case_id']} | {leverage} | {margin} | {cap} | {slots} | {preset} | {stop} | "
              f"{case['short_doubles']}/4 | {case['long_doubles']}/2 | {case['short_median_return']:+.2f}% | {case['breaches']}/6 | {returns} |")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', type=int, choices=range(len(CASES)))
    parser.add_argument('--market-data', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        summarize(args.summarize)
    elif args.case is not None and args.market_data is not None:
        run_case(args.case, args.market_data)
    else:
        parser.error('Specify a case and market data, or a summary directory')
