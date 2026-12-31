"""Read USD-M account commission rates without loading an execution client."""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from time import sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent


def main():
    env_path = ROOT / ".env.binance"
    if env_path.stat().st_mode & 0o077:
        raise ValueError("The credentials file must have owner-only permissions.")
    settings = {}
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, value = line.split("=", 1)
            settings[name.strip()] = value.strip()
    key = settings.get("BINANCE_API_KEY", "")
    secret = settings.get("BINANCE_API_SECRET", "")
    if not key or not secret:
        raise ValueError("API Key or Secret is empty.")
    testnet = settings["BINANCE_TESTNET"].lower()
    if testnet not in {"true", "false"}:
        raise ValueError("BINANCE_TESTNET must be true or false.")
    host = "https://demo-fapi.binance.com" if testnet == "true" else "https://fapi.binance.com"
    print("Binance USD-M environment:", "testnet" if testnet == "true" else "production", flush=True)
    data = ROOT / "data"
    cache = data / "binance-account-fees.json"
    rates = {}
    if sys.argv[1:] == ["--paper"]:
        from app.weekly_rotation import POOL, all_usdt_perpetuals
        if testnet != "false":
            raise ValueError("Paper requires production fees")
        if cache.exists():
            report = json.loads(cache.read_text())
            if report["testnet"] or report["source"] != "Binance USD-M commissionRate":
                raise ValueError("Invalid fee cache")
            rates = report["rates"]
        symbols = list(POOL)
        config_files = list((ROOT / "config").glob("paper-small-*.json"))
        if any(json.loads(path.read_text()).get("paper", {}).get("candidate_pool") == "all_usdt_perpetuals"
               for path in config_files):
            request = Request("https://fapi.binance.com/fapi/v1/exchangeInfo", method="GET")
            with urlopen(request, timeout=12) as response:
                specs = {row["symbol"]: row for row in json.load(response)["symbols"]}
            symbols = list(all_usdt_perpetuals(specs))
        symbols = [s for s in symbols if s not in rates or not all(
            Decimal(rates[s].get(k, "NaN")).is_finite() for k in ("maker", "taker"))]
        if not symbols:
            print("Paper fee cache complete")
            return 0
    else:
        symbols = json.loads((ROOT / "config/settings.json").read_text())["symbols"]
    for symbol in symbols:
        for attempt in range(4):
            params = urlencode(dict(symbol=symbol, timestamp=int(time() * 1000), recvWindow=5000))
            signature = hmac.new(secret.encode(), params.encode(), sha256).hexdigest()
            request = Request(f"{host}/fapi/v1/commissionRate?{params}&signature={signature}",
                              headers={"X-MBX-APIKEY": key}, method="GET")
            try:
                with urlopen(request, timeout=12) as response:
                    result = json.load(response)
                break
            except HTTPError as error:
                if error.code == 429 and attempt < 3:
                    delay = 60 * (attempt + 1)
                    print(f"{symbol}: rate limited, retrying in {delay}s", file=sys.stderr, flush=True)
                    sleep(delay)
                    continue
                try:
                    code = int(json.load(error)["code"])
                except (ValueError, KeyError, TypeError):
                    code = "unknown"
                print(f"{symbol}: HTTP {error.code}, Binance code {code}", file=sys.stderr)
                return 1
        if result.get("symbol") != symbol:
            raise ValueError("Commission response symbol is missing or mismatched.")
        maker = Decimal(result["makerCommissionRate"])
        taker = Decimal(result["takerCommissionRate"])
        if not maker.is_finite() or not taker.is_finite():
            raise ValueError("Commission rates must be finite.")
        rates[symbol] = {"maker": str(maker), "taker": str(taker)}
        print(f"{symbol}: maker={maker * 100:f}% taker={taker * 100:f}%", flush=True)
    data = ROOT / "data"
    report = {"source": "Binance USD-M commissionRate", "testnet": testnet == "true",
              "checked_at": datetime.now(timezone.utc).isoformat(), "rates": rates}
    with NamedTemporaryFile(mode="w", dir=data, encoding="utf-8", delete=False) as handle:
        json.dump(report, handle, indent=2)
    os.replace(handle.name, data / "binance-account-fees.json")
    print("Saved data/binance-account-fees.json")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, URLError) as error:
        print(f"Read-only fee check failed ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1)
