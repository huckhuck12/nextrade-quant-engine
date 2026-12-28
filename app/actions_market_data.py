"""Export public market observations and replay them offline."""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import gzip
import json
from pathlib import Path

from app import replay, replay_margin, weekly_rotation
from app.select_binance import DAY, funding_rows, get


def day(value):
    return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=timezone.utc)


def milliseconds(value):
    return int(value.timestamp() * 1000)


def export(start, end, path):
    if not start < end <= datetime.now(timezone.utc):
        raise ValueError('Invalid historical window')
    cutoff = start - timedelta(days=start.weekday())
    start_ms, end_ms = milliseconds(start), milliseconds(end)
    history_start = milliseconds(cutoff) - 61 * DAY
    warmup = start_ms - 14 * DAY
    market = replay.exchange_info()
    data = dict(start=start_ms, end=end_ms, specs={s: market[s] for s in weekly_rotation.POOL}, symbols={})
    for symbol in weekly_rotation.POOL:
        daily = []
        cursor = history_start
        while cursor < end_ms:
            rows = get('klines', symbol=symbol, interval='1d', startTime=cursor, endTime=end_ms-1, limit=500)
            if not rows:
                raise ValueError(f'{symbol}: missing daily candles')
            daily.extend(rows)
            cursor = rows[-1][0] + DAY
        entry = dict(daily=daily, funding=funding_rows(symbol, history_start, end_ms), bars={}, marks={})
        for minutes in (15, 60):
            entry['bars'][str(minutes)] = replay.candles(symbol, warmup, end_ms, minutes)
            marks = replay_margin.mark_closes(symbol, start_ms, end_ms, minutes)
            entry['marks'][str(minutes)] = [[stamp, *map(str, values)] for stamp, values in marks.items()]
        data['symbols'][symbol] = entry
        print('Exported', symbol, flush=True)
    with gzip.open(path, 'wt', encoding='utf-8') as handle:
        json.dump(data, handle, separators=(',', ':'))


def bind(path, start, end):
    with gzip.open(path, 'rt', encoding='utf-8') as handle:
        data = json.load(handle)
    if milliseconds(start) < data['start'] or milliseconds(end) > data['end']:
        raise ValueError('Requested window is outside the public market-data bundle')

    def candles(symbol, start_ms, end_ms, minutes=60):
        rows = [row for row in data['symbols'][symbol]['bars'][str(minutes)] if start_ms <= row[0] < end_ms]
        if [row[0] for row in rows] != list(range(start_ms, end_ms, minutes * 60000)):
            raise ValueError(f'{symbol}: incomplete candles in the bundle')
        return rows

    def marks(symbol, start_ms, end_ms, minutes=60):
        rows = data['symbols'][symbol]['marks'][str(minutes)]
        result = {stamp: tuple(Decimal(x) for x in values) for stamp, *values in rows
                  if start_ms * 1000000 < stamp <= end_ms * 1000000}
        if list(result) != list(range((start_ms+minutes*60000)*1000000, end_ms*1000000+1, minutes*60000*1000000)):
            raise ValueError(f'{symbol}: incomplete marks in the bundle')
        return result

    def funding(symbol, start_ms, end_ms):
        rows = data['symbols'][symbol]['funding']
        events = [(int(row['fundingTime'])*1000000, symbol, Decimal(row['fundingRate']), Decimal(row['markPrice']))
                  for row in rows if start_ms <= int(row['fundingTime']) < end_ms]
        if not events:
            raise ValueError(f'{symbol}: missing funding settlements')
        return events

    def historical(symbols, window_start, window_end):
        return {s: (data['symbols'][s]['daily'], data['symbols'][s]['funding']) for s in symbols}

    replay.exchange_info = lambda: data['specs']
    replay.candles = candles
    replay.funding_history = funding
    replay_margin.mark_closes = marks
    return data['specs'], historical


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--start', type=day, required=True)
    parser.add_argument('--end', type=day, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    export(args.start, args.end, args.output)
