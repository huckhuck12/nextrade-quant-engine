# GitHub Actions 历史回测

打开仓库 Actions 中的 `NexTrade historical backtest`，选择 Run workflow。输入 UTC 起止日期（结束日期不含当天）、周期、档位和是否比例复利。每次运行从 500U 独立共享全仓出发，按已提交的激进档基础参数执行。普通档固定四币，保守档和激进档每周从七币候选池选前一或前五。

首次需要在 Settings → Secrets and variables → Actions 中设置两个 repository secrets。

- `NEXTRADE_FEE_SNAPSHOT`：服务器 `data/binance-account-fees.json` 的内容，覆盖全部七币。
- `NEXTRADE_TIER_SNAPSHOT`：将服务器 `data/binance-margin-tiers.json` 和 `data/binance-usdt-candidate-tiers.json` 的 `brackets` 合并后，只保留 BTCUSDT、ETHUSDT、SOLUSDT、HYPEUSDT、UNIUSDT、NEARUSDT、ADAUSDT。保留来源与采样时间。

工作流无需 Binance API key、Secret 或模拟盘数据库。报告会提供费率参数、周榜、标记价权益、手续费、资金费、完整交易次数、回撤及强平风险监测结果。公开仓库的 Actions artifacts 可能公开可见，应只提供可以公开的费率和阶梯参数。

`check` 模式验证 Docker 构建和代码导入，无需数据快照。托管 runner 实测访问 Binance API 返回 HTTP 451，因此完整回测读取 `market-data` 分支中的 `binance-market.json.gz`（仅公开市场数据）。在有合法行情访问的服务器上执行 `docker compose run --rm -T backtest python -m app.actions_market_data --start 2026-05-11 --end 2026-12-24 --output /app/data/binance-market.json.gz` 即可生成数据包，将该单个文件提交到 `market-data` 分支。输入日期必须在数据覆盖范围内。

历史回测使用导出时的交易规则与快照、历史行情与历史资金费。风险采样与交易周期一致，尚不等同于秒级实盘模拟。

## 10U 小本金专项回测

在 Actions 选择 `NexTrade 10 USDT parameter scan`，点击 Run workflow。`refine=false` 为第一轮（12 组、72 次回测），`refine=true` 为第二轮（29 组、203 次回测）。两轮沿用上述公共行情包、手续费与保证金阶梯快照，所有窗口独立从 10U 起步，15 分钟标记价检查全仓风险。汇总 artifact 分别为 `small-summary` 和 `refine-summary`，包含 JSON 数据及 Markdown 排名。

第二轮仅使用前四个 30 天窗口排名，随后汇总入选配置在后段窗口的表现。候选参数、实验结果及后续验证原则见 [10U 小本金激进档](small-account-decision.md)。

启用 `selection=true` 执行第三轮选币专项扫描（36 组、252 次回测），优先于 `refine`。对照现有评分、逆转优先评分、风险权重评分以及持仓币数、换榜频率和评分门槛，交易执行参数统一固定。结果在 `selection-summary` artifact 中，包含实际持仓数量与估计初始保证金使用率。评分与试验参数见 `app/actions_small_selection.py`。

启用 `aggressive=true` 执行第四轮超激进仓位扫描（22 组、154 次回测），优先于其他扫描选项。对照杠杆、首单、方向上限、组合敞口固定或比例模式、回撤止损。`aggressive-summary` artifact 记录首次达到 20U/50U/100U 的时间和期末权益，以及维持保证金线触发次数。

启用 `payout=true` 执行第五轮资金管理扫描（24 组、168 次回测），优先于其他扫描选项。账户级止盈按权益达标后模拟全平、停止交易，阶梯提款按模拟平仓后的现金扣减账户资金，随后继续复利。结果 artifact 为 `payout-summary`，报告分列期末账户权益、累计提款及合计财富。这些功能当前用于历史回测，持续模拟盘使用前需另外接入并验证。

启用 `hybrid=true` 执行第六轮本金回收后 100U 账户止盈扫描（6 组、42 次回测），累计模拟提款达到 10U 后才激活账户止盈。结果 artifact 为 `hybrid-summary`。

启用 `directional=true` 执行极端单边行情专项压力回测（4 组、12 次），优先于其他扫描选项。读取相同公开行情数据，对三段最大 72 小时波动及前后行情进行重放，并使用 15 分钟标记价高低价计算最不利维持保证金余量诊断。结果 artifact 为 `directional-summary`。

启用 `fast=true` 执行原生5分钟周期、紧聚合止盈与提前回本扫描（20组、200次回测），优先于其他扫描选项。读取 `market-data` 分支中的 `binance-market-5m.json.gz`，包含原15m/1h行情和新增5m成交及标记价数据。更新数据时可通过 `python -m app.actions_market_data --extend-five-minute /app/data/binance-market.json.gz --output /app/data/binance-market-5m.json.gz` 扩展既有公开行情包，采集器按币种保存断点并处理429退避。结果 artifact 为 `fast-summary`。
