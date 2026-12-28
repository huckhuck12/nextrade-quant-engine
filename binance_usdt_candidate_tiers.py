"""Snapshot account-specific USD-M maintenance tiers from Binance."""
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent


def main():
    credentials = ROOT / ".env.binance"
    if credentials.stat().st_mode & 0o077:
        raise ValueError("Credentials must have owner-only permissions")
    fields = dict(line.strip().split("=", 1) for line in credentials.read_text(encoding="utf-8-sig").splitlines()
                  if line.strip() and not line.lstrip().startswith("#"))
    if fields["BINANCE_TESTNET"].strip().lower() != "false":
        raise ValueError("A production account snapshot is required")
    key, secret = (fields[name].strip() for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET"))
    data = ROOT / "data"
    # Fixed shortlist from the public scan; verify USDT classification before each signed request.
    symbols = ("UNIUSDT", "NEARUSDT", "ADAUSDT", "INTCUSDT", "SNXXUSDT", "TQQQUSDT", "CBRSUSDT", "LITEUSDT")
    exchange_info = Request("https://fapi.binance.com/fapi/v1/exchangeInfo", method="GET")
    with urlopen(exchange_info, timeout=12) as response:
        specs = {row["symbol"]: row for row in json.load(response)["symbols"]}
    allowed = {("COIN", "PERPETUAL"), ("EQUITY", "TRADIFI_PERPETUAL")}
    for symbol in symbols:
        spec = specs[symbol]
        if (spec["quoteAsset"], spec["marginAsset"], spec["status"]) != ("USDT", "USDT", "TRADING") or (
                spec["underlyingType"], spec["contractType"]) not in allowed:
            raise ValueError("Candidate is outside the approved USDT shortlist")
    tiers = {}
    for symbol in symbols:
        query = urlencode(dict(symbol=symbol, timestamp=int(time() * 1000), recvWindow=5000))
        signature = hmac.new(secret.encode(), query.encode(), sha256).hexdigest()
        request = Request(f"https://fapi.binance.com/fapi/v1/leverageBracket?{query}&signature={signature}",
                          headers={"X-MBX-APIKEY": key})
        try:
            with urlopen(request, timeout=12) as response:
                body = json.load(response)
        except HTTPError as error:
            try:
                code = int(json.load(error)["code"])
            except (ValueError, KeyError, TypeError):
                code = "unknown"
            raise SystemExit(f"{symbol}: HTTP {error.code}, Binance code {code}") from None
        if isinstance(body, list):
            body, = body
        if body["symbol"] != symbol or not body["brackets"]:
            raise ValueError("Missing leverage tiers")
        tiers[symbol] = body["brackets"]
        print(f"{symbol}: {len(tiers[symbol])} tiers")
    with NamedTemporaryFile(mode="w", dir=data, encoding="utf-8", delete=False) as handle:
        json.dump(dict(source="Binance USD-M leverageBracket", checked_at=datetime.now(timezone.utc).isoformat(),
                       brackets=tiers), handle, indent=2)
    os.replace(handle.name, data / "binance-usdt-candidate-tiers.json")
    print("Saved data/binance-usdt-candidate-tiers.json")


if __name__ == "__main__":
    try:
        main()
    except (OSError, URLError, ValueError, KeyError) as error:
        raise SystemExit(f"Margin tier query failed ({type(error).__name__}).") from None
