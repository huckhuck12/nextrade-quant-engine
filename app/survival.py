"""Risk-first comparison for the 500 USDT four-symbol hedge replay."""
import json
from pathlib import Path

from app.replay import main as replay
from app.stress import write_json

DATA = Path("/app/data")
VARIANTS = {
    "reference": (500, None, None, 30),
    "stop20": (500, None, None, 20),
    "side350": (350, 1400, 600, 20),
    "side300": (300, 1200, 450, 20),
    "side250": (250, 1050, 350, 20),
    "side250-stop15": (250, 1200, 400, 15),
    "side200": (200, 900, 300, 15),
}


def main():
    base = json.loads((DATA / "stress-configs/10x-15u.json").read_text())
    config_dir = DATA / "survival-configs"
    config_dir.mkdir(exist_ok=True)
    results = {}
    for window in ("prior-60d", "full-60d", "latest-btc-trend"):
        for name, (side, gross, net, drawdown) in VARIANTS.items():
            config = dict(base, max_notional_per_side=side, max_one_sided_notional=side,
                          risk=dict(base.get("risk", {}), portfolio_stop_enabled=True,
                                    max_drawdown_pct=drawdown, gross_exposure_limit=gross, net_exposure_limit=net))
            config_path = config_dir / f"survival-{name}.json"
            write_json(config_path, config)
            report = replay(["--window", str(DATA / f"{window}.json"), "--config", str(config_path), "--stress"])
            audit = report["cross_margin_audit"]
            symbols = report["symbols"]
            summary = dict(equity=audit["final_equity"], drawdown=audit["max_drawdown_pct"],
                           minimum_history_headroom=audit["adverse_hour_min_headroom"],
                           historical_breach_hours=audit["maintenance_breach_hours"],
                           adverse_hour_breaches=audit["adverse_hour_breach_upper_bound_count"],
                           common_30=min(v for pct, v in audit["common_shock_min_headroom"].items() if abs(int(pct)) <= 30),
                           common_40=min(audit["common_shock_min_headroom"].values()),
                           independent_30=audit["independent_30pct_shock_headroom"],
                           entry_fills=sum(row["fills"].get("entry", 0) for row in symbols.values()),
                           symbols_traded=sum(bool(row["fills"].get("entry")) for row in symbols.values()),
                           blocked_count=sum(sum(row["blocked_exposure"].values()) for row in symbols.values()),
                           rejections=sum(sum(row["rejections"].values()) for row in symbols.values()),
                           portfolio_stop=report["stop_loss"]["portfolio_trigger"],
                           portfolio_stop_fills=report["stop_loss"]["portfolio_stop_fills"],
                           open_cycles=report["open_cycles"])
            results.setdefault(name, {})[window] = summary
            print("SURVIVAL", name, window, json.dumps(summary), flush=True)
    write_json(DATA / "binance-survival-grid.json", dict(variants=VARIANTS, windows=results))
    print(f"SURVIVAL_DONE {sum(len(x) for x in results.values())}", flush=True)


if __name__ == "__main__":
    main()
