import argparse
import json
from pathlib import Path

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["backtest", "paper", "sandbox", "live"])
    args, remaining = parser.parse_known_args()
    mode = args.mode or json.loads(Path("/app/config/settings.json").read_text())["mode"]
    if mode == "backtest":
        from app.replay import main as replay
        return replay(remaining)
    if mode == "paper":
        from app.paper import main as paper
        return paper(remaining)
    if mode == "sandbox":
        from app.sandbox import main as sandbox
        return sandbox(remaining)
    raise SystemExit("Live execution is disabled. No Binance order client is connected.")


if __name__ == '__main__':
    main()
