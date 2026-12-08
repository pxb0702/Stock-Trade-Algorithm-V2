# 中频突破做T (`midfreq_t0`) — A股中频自适应量化交易系统

专为 **中国 A 股中频交易 (5m / 15m / 30m / 60m)** 设计的自适应量化回测与模拟盯盘系统。与运行在 `http://127.0.0.1:5000` 的 `swing_daily`（日线稳健波段）完全隔离，`midfreq_t0` Web 终端运行在 **`http://127.0.0.1:5002`**，支持多 Agent **同时运行、同屏对比**。

## 核心特性

1. **多周期中频数据源 (`core/data_feed.py`)**：
   - 支持 `5m` / `15m` / `30m` / `60m` 前复权分钟线（AkShare 新浪分钟线主源达 1,970 根，约 6~24 个月历史；腾讯 mkline 与东方财富 K 线作容错备份）+ 本地磁盘增量缓存。
   - **零未来函数多周期对齐**：将 `prior_daily_close`、`daily_sma20`、`daily_sma60` 严格向后平移 1 个交易日映射至盘中 K 线，避免任何未来数据泄露，并精准计算主板 10% / 创业板与科创板 20% 涨跌停限制。
2. **5 因子量化打分 + 双模策略 (`core/strategy.py`)**：
   - **日内重置 VWAP**（每日开盘重置基准线）+ **CMF 资金流** + **OBV 能量潮** + **EMA(8/21/55)** + **KDJ** + **MACD** + **量比**，生成 `0~100` 实时 **Alpha 综合评分**。
   - 结合 Donchian 20-bar 放量突破、EMA8/21 金叉与 EMA21 回踩确认触发波段开仓。
3. **严格 T+1 与盘中底仓做T (`core/engine.py`)**：
   - 严格按日历交易日切换解锁 `shares_frozen -> shares_available`，绝不违规当日卖出新买股份。
   - **可选盘中 T+0 (底仓做T)**：支持对已解锁底仓执行**高抛低吸 (Reverse T+0)** 与 **低吸高抛 (Forward T+0)**，完整扣除万三佣金（最低 5 元）、千 0.5 印花税、过户费与滑点。
   - 收盘确认的 **ATR 吊灯追踪止盈** 与科创/创业板 20% 振幅自适应风控。
4. **9 股 ¥90 万实时中频模拟盘 & 微信通知 (`core/paper_trader.py`)**：
   - 交易时段每 30 分钟自动扫描 9 只自选股，触发买卖/做T 即时通过 Server酱/PushPlus/企业微信推送（标题自动标注 `[30m突破做T]`），15:05 自动生成闭市汇总表格。

## 快速启动

### 1. 命令行回测
```bash
# 单股 60m 中频回测 (兆易创新)
python midfreq_t0/run_backtest.py --code 603986 --tf 60m

# 9 股组合一键回测
python midfreq_t0/run_backtest.py --portfolio --tf 60m
```

### 2. 启动 Web 终端 (Port 5002)
```bash
python midfreq_t0/start_dashboard.py
```
访问地址：**http://127.0.0.1:5002**（`swing_daily` 保持在 `http://127.0.0.1:5000`）
