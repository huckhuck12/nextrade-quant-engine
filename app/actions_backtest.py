"""Standalone, reproducible entry point for the Actions backtest."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from app.replay import exchange_info, main as replay
from app.replay_costs import account_fees
from app.stress import write_json
from app.weekly_rotation import FIXED, POOL, inputs, rank

DATA = Path('/app/data')


def day(value):
    return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=timezone.utc)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--start', required=True, type=day)
    parser.add_argument('--end', required=True, type=day)
    parser.add_argument('--preset', choices=['1h_4h', '15m_1h', '15m_4h'], default='1h_4h')
    parser.add_argument('--portfolio', choices=['aggressive', 'normal', 'conservative'], default='aggressive')
    parser.add_argument('--compounding', action='store_true')
    parser.add_argument('--market-data', type=Path)
    args = parser.parse_args()
    if not args.start < args.end <= datetime.now(timezone.utc) or (args.end - args.start).days > 366:
        parser.error('Use a completed historical window of 1–366 days')

    DATA.mkdir(exist_ok=True)
    config = json.loads(Path('/app/config/side200-compound.json').read_text())
    if not args.compounding:
        config.pop('sizing', None)
    minutes, filter_minutes = {'1h_4h': (60, 240), '15m_1h': (15, 60), '15m_4h': (15, 240)}[args.preset]
    config.update(timeframe_preset=args.preset, timeframe_minutes=minutes, funding_interval_bars=480 // minutes)
    config['entry'].update(trend_timeframe_minutes=minutes, filter_timeframe_minutes=filter_minutes)
    config_path = DATA / 'actions-config.json'
    write_json(config_path, config)

    slots = {'aggressive': 5, 'normal': 4, 'conservative': 1}[args.portfolio]
    symbols = FIXED if args.portfolio == 'normal' else POOL
    account_fees(symbols)
    tiers = json.loads((DATA / 'binance-margin-tiers.json').read_text())['brackets']
    if not set(symbols).issubset(tiers):
        raise ValueError('Binance margin snapshot must cover all candidate symbols')

    # At a midweek start, use the decision from the preceding Monday.
    cutoff = args.start - timedelta(days=args.start.weekday())
    market_reader, history_reader = exchange_info, inputs
    if args.market_data:
        from app.actions_market_data import bind
        market, history_reader = bind(args.market_data, args.start, args.end)
        market_reader = lambda: market
    market = market_reader()
    for symbol in symbols:
        spec = market[symbol]
        if (spec['underlyingType'], spec['contractType'], spec['quoteAsset'], spec['marginAsset']) != ('COIN', 'PERPETUAL', 'USDT', 'USDT'):
            raise ValueError(f'{symbol}: unexpected contract type')
    historical = history_reader(symbols, cutoff, args.end) if args.portfolio != 'normal' else None
    weeks = []
    while cutoff < args.end:
        ranking = rank(cutoff, market, historical, config) if historical is not None else []
        selected = [row['symbol'] for row in ranking[:slots]] if historical is not None else list(FIXED)
        if len(selected) != slots:
            raise ValueError(f'{cutoff.date()}: insufficient eligible symbols')
        weeks.append(dict(start=cutoff.isoformat(), symbols=selected, ranking=ranking))
        cutoff += timedelta(days=7)
    schedule = DATA / 'actions-schedule.json'
    write_json(schedule, dict(max_symbols=slots, weeks=weeks))
    window = DATA / 'actions-window.json'
    write_json(window, dict(start=args.start.isoformat(), end_exclusive=args.end.isoformat()))
    # replay only needs this metadata when a full config and window are supplied.
    write_json(DATA / 'binance-portfolio-60d.json', dict(start=args.start.isoformat(),
               end_exclusive=args.end.isoformat(), warmup_days=14, symbols=list(symbols), config=config))
    report = replay(['--config', str(config_path), '--window', str(window), '--schedule', str(schedule), '--stress'])
    audit = report['cross_margin_audit']
    withdrawn = sum(item['amount'] for item in report.get('withdrawals', []))
    summary = '\n'.join([
        '# NexTrade backtest', '',
        f'- Window (UTC): {args.start.date()} to {args.end.date()} (exclusive)',
        f'- Portfolio: {args.portfolio}, {slots} slots; timeframe: {args.preset}',
        f'- Initial equity: {report["initial_cash"]:.2f} USDT',
        f'- Final marked equity: {audit["final_equity"]:.2f} USDT',
        f'- Withdrawals: {withdrawn:.2f} USDT',
        f'- Net return including withdrawals: {(audit["final_equity"] + withdrawn) / report["initial_cash"] - 1:.2%}',
        f'- Maximum marked drawdown: {audit["max_drawdown_pct"]:.2f}%',
        f'- Completed trades: {report["completed_cycles"]}; win rate: {report["win_rate_pct"]}',
        f'- Trading fees: {report["total_trade_fees"]:.2f} USDT; funding: {report["funding_net"]:+.2f} USDT',
        f'- Maintenance breaches: {audit["maintenance_breach_hours"]}; portfolio stop: {bool(report["stop_loss"]["portfolio_trigger"])}',
        f'- Risk sampling: {report["sample_minutes"]} minutes. Current contract rules and fee/tier snapshots; historical funding.', '',
    ])
    (DATA / 'actions-summary.md').write_text(summary, encoding='utf-8')
    print(summary, flush=True)


if __name__ == '__main__':
    main()
