# NexTrade 模拟盘换服手册

适用于 Ubuntu、Docker Compose v2 和仓库版本 `672ddca` 的七个 NautilusTrader Sandbox 模拟账户。以下命令在服务器 Bash 中执行。旧机和新机各开一个终端，分别保留本节设置的变量。

| 服务 | 状态目录（位于 data 下） | 本金 | 交易 / 过滤周期 |
|---|---|---:|---|
| paper | paper-aggressive | 500 U | 1h / 4h |
| sandbox | sandbox-aggressive | 500 U | 1h / 4h |
| paper-small-a、b、c | paper-small-a、b、c | 各 10 U | 15m / 1h |
| paper-small-d、e | paper-small-d、e | 各 10 U | 5m / 30m |

两个 500 U 账户分别记账。实际参数以各目录的 `initial.json` 和对应配置为准。新机先构建镜像，旧机停写后再复制账户。恢复时会重新模拟历史成交，耗时随事件量增加。

## 1. 旧机记录版本，新机提前构建

旧机执行，记下完整提交号。若配置有本地修改，先保存对应文件并同步到新机。

```bash
cd /home/ubuntu/nextrade-nautilus
git rev-parse HEAD
git status --short
docker compose ps
du -sh data/{paper-aggressive,sandbox-aggressive,paper-small-{a,b,c,d,e}}
```

新机装好 Docker Engine、Compose 插件、Git 和 Python 3。确认当前用户能运行 Docker，服务器时间同步，能访问 GitHub、币安 HTTPS 和 WebSocket、钉钉。

```bash
docker info >/dev/null
docker compose version
timedatectl status
curl -fsS https://fapi.binance.com/fapi/v1/time
git clone https://github.com/huckhuck12/nextrade-quant-engine.git /home/ubuntu/nextrade-nautilus
cd /home/ubuntu/nextrade-nautilus
read -rp '旧机完整提交号: ' revision
git checkout --detach "$revision"
mkdir -p data
docker compose build sandbox dingtalk
docker run --rm --network none nextrade-nautilus-sandbox:latest python -m app.main --mode sandbox --help
```

在新机用编辑器创建 `.env.dingtalk`，填入 `DINGTALK_WEBHOOK` 和机器人启用签名时的 `DINGTALK_SECRET`。每行一个 `名称=值`，不要加引号。用 `umask 077` 创建文件并执行 `chmod 600 .env.dingtalk`。迁移使用已有费率快照和 `--no-deps`，无需复制交易密钥。若另行运行 `paper-fees`，须配置 `.env.binance`、权限 600、`BINANCE_TESTNET=false` 和只读 API 凭据。

## 2. 旧机停写并导出

先确认新机磁盘能容纳压缩包和解压后的数据。以下命令保留完整账户目录，包括初始状态、事件库、钉钉发送记录和 SQLite WAL 文件。切换前记下账户快照，后面用它核对持仓。

```bash
cd /home/ubuntu/nextrade-nautilus
umask 077
accounts=(paper-aggressive sandbox-aggressive paper-small-{a,b,c,d,e})
services=(paper sandbox paper-small-{a,b,c,d,e})
docker compose stop dingtalk dingtalk-small
docker compose stop "${services[@]}"
docker compose ps --status running
```

确认七个模拟盘与两个通知服务均已停止，再执行以下命令。若旧机有额外手动启动的容器，也要确认它们已停止写入。

```bash
bundle=$(mktemp -d "$HOME/nextrade-transfer.XXXXXX")
files=(data/survival-configs/survival-side200.json data/binance-account-fees.json data/binance-margin-tiers.json)
if [[ -f data/binance-usdt-candidate-tiers.json ]]; then
  files+=(data/binance-usdt-candidate-tiers.json)
fi
for a in "${accounts[@]}"; do files+=("data/$a"); done
tar -czf "$bundle/state.tar.gz" "${files[@]}" &&
  (cd "$bundle" && sha256sum state.tar.gz > state.sha256)
echo "$bundle"
```

通过受信任的 SSH 通道传到新机。若本地无法 SSH，直接在旧机腾讯云终端执行下列命令，或使用云控制台的私有文件传输。压缩包含账户历史，保存在私有目录。

```bash
read -rp '新机 SSH 地址（如 ubuntu@主机名）: ' target
scp -r "$bundle" "$target:"
```

## 3. 新机校验并恢复

新机执行。输入上一步输出的目录名，例如 `nextrade-transfer.ABC123`。在空的 `data` 目录解压，保留原压缩包用于复核。

```bash
cd /home/ubuntu/nextrade-nautilus
read -rp '传入的目录名: ' folder
bundle="$HOME/$folder"
services=(paper sandbox paper-small-{a,b,c,d,e})
accounts=(paper-aggressive sandbox-aggressive paper-small-{a,b,c,d,e})
(cd "$bundle" && sha256sum -c state.sha256) &&
  test -z "$(ls -A data)" && tar -xzf "$bundle/state.tar.gz"
```

校验失败或目录已有数据时先停止。用实际镜像检查配置和快照，并在启动前打印每个账户的基准持仓。这里使用只读挂载。

```bash
docker run --rm -i --network none -v "$PWD/data:/app/data:ro" -v "$PWD/config:/app/config:ro" \
  nextrade-nautilus-sandbox:latest python - <<'PY'
import json, sqlite3
from pathlib import Path
from app import paper
from app.weekly_rotation import POOL
root = Path("/app/data")
fees, _, proxies = paper.r.account_fees(POOL)
tiers = json.loads((root/"binance-margin-tiers.json").read_text())["brackets"]
extra = root/"binance-usdt-candidate-tiers.json"
if extra.exists():
    tiers.update(json.loads(extra.read_text())["brackets"])
assert not proxies and all(tiers[s] for s in POOL)
for name in ["paper-aggressive", "sandbox-aggressive", *["paper-small-"+c for c in "abcde"]]:
    path = root/name
    initial = json.loads((path/"initial.json").read_text())
    config = Path("/app/config")/(name+".json") if name.startswith("paper-small-") else paper.CONFIG
    assert initial["config"] == paper.paper_config(config), name
    status = json.loads((path/"status.json").read_text())
    with sqlite3.connect((path/"events.sqlite").as_uri()+"?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok", name
        count, last = db.execute("SELECT count(*),max(ms) FROM events").fetchone()
        assert count and last == status["last_event"], name
        print(name, count, last, status["orders"], status["wallet_balance"], status["equity"],
              status["funding"], status["positions"])
PY
```

看到七行结果后再启动。先恢复原 500 U，再启动其他账户。资源紧张时分批执行，避免多个大库同时回放。

```bash
docker compose up -d --no-deps paper
docker compose logs -f --tail=10 paper
```

看到 `connected 7 mark streams` 后按 Ctrl+C 退出日志跟踪，再启动其余账户。若服务器只有 2 核，建议先启动两个账户，等它们恢复后再启动下一批。

```bash
docker compose up -d --no-deps sandbox paper-small-{a,b,c,d,e}
docker compose ps
docker compose logs --tail=8 "${services[@]}"
```

## 4. 验收后启用通知

日志中 `warm replay` 表示预回放，`restored` 表示恢复完成，`connected 7 mark streams` 表示行情已连接。逐个对比 `restored` 与旧机基准的订单数、持仓方向、数量、均价、钱包余额和资金费。权益随最新价格变化，应在同一标记价下比较。若日志已滚动，执行下列命令找回恢复快照。

```bash
docker compose logs "${services[@]}" | grep 'restored'
```

历史价格事件缺少真实成交量，Sandbox 会用模拟流动性重新撮合。此前原 500 U 账户切换时曾出现 ETH 多仓未延续。**出现持仓差异时先停对应服务，保留两边的日志和原始归档，核对后再继续。**

```bash
python3 - <<'PY'
import json, time
from pathlib import Path
for name in ["paper-aggressive", "sandbox-aggressive", *["paper-small-"+c for c in "abcde"]]:
    s = json.loads((Path("data")/name/"status.json").read_text())
    age = round(time.time()-s["last_event"]/1000, 1)
    print(name, s.get("engine"), s["timeframe_minutes"], s["equity"], s["positions"], "事件距今秒数", age)
PY
docker compose logs --tail=6 "${services[@]}" | grep -E 'heartbeat|connected|Error'
```

七个账户都应显示 `nautilus-sandbox`，每个服务仅有一个运行容器。持仓账户的事件时间应持续推进。空仓时事件库可能暂停写入，用约 30 秒一次的 `heartbeat` 判断连接。核对通过后启动通知。

```bash
docker compose up -d --no-deps dingtalk dingtalk-small
docker compose logs --tail=10 dingtalk dingtalk-small
```

`dingtalk` 负责原 500 U，`dingtalk-small` 负责 A–E。独立的 `sandbox-aggressive` 目前没有配置钉钉推送。

## 5. 回退

新机先停止全部模拟盘和通知服务，确认进程退出，再回旧机启动。若新机已经写入新事件，先保存新机目录并核对两边的最新事件时间，明确保留哪条历史。直接恢复旧机将从旧机停写时继续。

```bash
# 新机
docker compose stop dingtalk dingtalk-small "${services[@]}"
docker compose ps --status running
# 旧机，使用原终端中定义的 services 数组
docker compose up -d --no-deps "${services[@]}"
docker compose logs --tail=8 "${services[@]}"
docker compose up -d --no-deps dingtalk dingtalk-small
```

若旧机仍保留切换时的已停止容器，使用上面的 `up` 按当前配置创建服务，避免用 `start` 同时唤醒旧引擎和 Sandbox。
