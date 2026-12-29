import base64
import argparse
from contextlib import ExitStack, closing
import hashlib
import hmac
import json
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


def deliver(text, settings):
    url = settings["DINGTALK_WEBHOOK"]
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "oapi.dingtalk.com" or parts.path != "/robot/send":
        raise ValueError("Invalid DingTalk robot URL")
    secret = settings.get("DINGTALK_SECRET")
    if secret:
        stamp = str(int(time.time() * 1000))
        signature = hmac.new(secret.encode(), f"{stamp}\n{secret}".encode(), hashlib.sha256).digest()
        url += "&" + urlencode(dict(timestamp=stamp, sign=base64.b64encode(signature)))
    body = json.dumps(dict(msgtype="text", text=dict(content=text))).encode()
    request = Request(url, body, {"Content-Type": "application/json"})
    with urlopen(request, timeout=8) as response:
        result = json.load(response)
    if result.get("errcode") != 0:
        raise RuntimeError("DingTalk rejected message")


def account_summary(db, root=Path("/app/data/paper-aggressive")):
    status = json.loads((root / "status.json").read_text())
    if "wallet_balance" in status:
        wallet = status["wallet_balance"]
        floating = status["unrealized_pnl"]
        initial = status["initial_cash"]
        note = ""
    else:
        import re
        positions = {}
        for text, in db.execute("SELECT text FROM notifications ORDER BY ms"):
            for symbol, side, kind, qty, price in re.findall(r"(?m)^([A-Z0-9]+) (多|空) (\S+) 成交 ([0-9.eE+-]+) @ ([0-9.eE+-]+)", text):
                key = (symbol, side)
                quantity, avg = positions.get(key, (0.0, 0.0))
                qty, price = float(qty), float(price)
                if kind in ("开仓", "加仓"):
                    avg = (quantity*avg + qty*price)/(quantity+qty)
                    quantity += qty
                else:
                    quantity = max(0.0, quantity-qty)
                positions[key] = quantity, avg
        floating = 0.0
        for symbol, sides in status["positions"].items():
            for side, legs in sides.items():
                qty = sum(q for _, q in legs)
                label = "多" if side == "long" else "空"
                logged, avg = positions.get((symbol, label), (0,0))
                if abs(logged-qty) > 1e-6*max(1,qty):
                    raise ValueError("Account snapshot and fills differ")
                floating += (float(status["marks"][symbol])-avg)*qty*(1 if side == "long" else -1)
        wallet = status["equity"]-floating
        initial = json.loads((root / "initial.json").read_text())["config"]["initial_cash"]
        note = "（历史成交记录估算）"
    from datetime import datetime, timezone, timedelta
    stamp = datetime.fromisoformat(status["utc"]).astimezone(timezone(timedelta(hours=8)))
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    if age > 120:
        note += f"（最近快照，已{age/60:.0f}分钟未更新）"
    withdrawn = status.get("withdrawn", 0)
    held = " / ".join(sorted(status.get("positions", {}))) or "空仓"
    return "\n".join([f"📊 {status.get('mode', '模拟账户')} {stamp:%m-%d %H:%M:%S} 北京时间{note}", f"钱包余额 {wallet:.2f} U", f"浮动盈亏 {floating:+.2f} U", f"已实现净盈亏（含手续费及资金费） {wallet+withdrawn-initial:+.2f} U", f"账户总权益 {status['equity']:.2f} U", f"累计模拟提款 {withdrawn:.2f} U", f"合计财富 {status['equity']+withdrawn:.2f} U", f"持仓 {held}"])


def heartbeat_due(root, minutes, now):
    if minutes <= 0:
        return False
    path = root / "notification-heartbeat.json"
    try:
        last = float(json.loads(path.read_text())["sent_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return True
    return now - last >= minutes * 60


def mark_heartbeat(root, now):
    path = root / "notification-heartbeat.json"
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(dict(sent_at=now)))
    staged.replace(path)


def urgent(text):
    return any(word in text for word in ("止损", "强平", "爆仓", "STOP", "错误", "异常"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, action="append")
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--batch-seconds", type=float, default=60)
    parser.add_argument("--heartbeat-minutes", type=float, default=0)
    args = parser.parse_args()
    if args.interval <= 0 or args.batch_seconds < 0 or args.heartbeat_minutes < 0:
        parser.error("Notification intervals must be positive; heartbeat 0 disables periodic reports")
    roots = args.state_dir or [Path("/app/data/paper-aggressive")]
    config = Path("/app/.env.dingtalk")
    pending_since = {}
    while True:
        try:
            settings = dict(line.strip().split("=", 1) for line in config.read_text().splitlines() if "=" in line)
            if not settings.get("DINGTALK_WEBHOOK"):
                time.sleep(10)
                continue
            with ExitStack() as connections:
                batches = []
                now = time.time()
                for root in roots:
                    if not (root / "events.sqlite").is_file():
                        continue
                    db = connections.enter_context(closing(sqlite3.connect(root / "events.sqlite", timeout=30)))
                    rows = db.execute("SELECT ms,text FROM notifications WHERE sent=0 ORDER BY ms LIMIT 50").fetchall()
                    heartbeat = heartbeat_due(root, args.heartbeat_minutes, now)
                    if rows:
                        pending_since.setdefault(root, now)
                    ready = bool(rows) and (args.batch_seconds == 0 or now - pending_since[root] >= args.batch_seconds)
                    ready = ready or any(urgent(text) for _, text in rows)
                    if not rows and not heartbeat:
                        continue
                    if rows and not ready and not heartbeat:
                        continue
                    text = "\n\n".join(text for _, text in rows)
                    summarized = False
                    if heartbeat or any(urgent(event) for _, event in rows):
                        try:
                            summary = account_summary(db, root)
                            text = text + "\n\n" + summary if text else summary
                            summarized = True
                        except (OSError, ValueError, KeyError, ZeroDivisionError):
                            print("Account snapshot unavailable", root.name)
                    if text:
                        batches.append((db, rows, text, root, summarized))
                if batches:
                    deliver("\n\n".join(text for _, _, text, _, _ in batches), settings)
                    for db, rows, _, root, summarized in batches:
                        if rows:
                            with db:
                                db.executemany("UPDATE notifications SET sent=1 WHERE ms=?", [(ms,) for ms, _ in rows])
                            pending_since.pop(root, None)
                        if summarized and args.heartbeat_minutes > 0:
                            mark_heartbeat(root, time.time())
                    print("Delivered", sum(len(rows) for _, rows, _, _, _ in batches), "events;", sum(summarized for _, _, _, _, summarized in batches), "account summaries")
            time.sleep(args.interval)
        except Exception as error:
            print("Retry", type(error).__name__)
            time.sleep(60)


if __name__ == "__main__":
    main()
