# NexTrade strategy prototype

这是根据 `nex-trade` 目录中的视频、PDF、DOCX 和计算器整理出的可回测策略原型。

当前实现覆盖以下部分：

- EMA4、EMA10、EMA60 的顺势信号
- EMA60 过滤
- 多空双开
- 固定金额首单
- 价格间距补仓
- 尾单、首尾和聚合止盈
- 追踪止盈
- 基于盈利的燃烧额度计算函数
- 最大补仓次数、最大名义仓位和最大回撤保护

运行示例：

```powershell
python .\nextrade_strategy\backtest.py .\data\hype_15m.csv --config .\nextrade_strategy\config.example.json
```

下载 Binance Futures 公共 K 线：

```powershell
python .\nextrade_strategy\download_binance.py --symbol HYPEUSDT --days 60 --interval 15m --output .\data\HYPEUSDT_15m.csv
```

当前环境使用 Bybit Linear 永续公开接口下载 HYPEUSDT：

```powershell
python .\nextrade_strategy\download_bybit.py --symbol HYPEUSDT --days 60 --interval 15 --output .\data\HYPEUSDT_bybit_15m.csv
```

CSV 至少需要以下列：`timestamp,open,high,low,close`。

配置中的 `long_first_margin` 和 `short_first_margin` 是基础首单金额。当前按报告实际结果使用 `保证金 × leverage × safety_multiplier`，其中 `safety_multiplier` 暂设为 10，例如 0.3U × 50 倍 × 10 = 150U。

这是一版回测实现。TD 逆势、MACD、AI 信号和完整燃烧执行顺序仍需补齐。交易所 API、订单精度、资金费、手续费、滑点和平台原版的隐藏参数仍需实测校准。

下载脚本使用 Binance Futures 公共接口，数据源与交易所必须在结果中一起记录。
