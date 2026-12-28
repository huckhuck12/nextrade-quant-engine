import argparse
import json
from pathlib import Path

import nautilus_trader


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=['backtest', 'paper', 'live'], required=True)
    args = parser.parse_args()
    settings = json.loads(Path('/app/config/settings.json').read_text())
    if args.mode == 'live' and not settings.get('live_enabled', False):
        raise SystemExit('live mode is disabled in config/settings.json')
    print(f'nautilus_trader={nautilus_trader.__version__}')
    print(f'mode={args.mode} oms_type={settings["oms_type"]} account_type={settings["account_type"]}')
    print(f'symbols={settings["symbols"]}')
    print('NexTrade runtime scaffold is ready for strategy wiring.')


if __name__ == '__main__':
    main()
