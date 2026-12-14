"""
Configuration for Stock Trade Algo V2 — Middle-Frequency A-Share Quantitative System.
Supports 5m / 15m / 30m / 60m intraday bars, daily macro regime alignment,
multi-factor composite alpha scoring, strict T+1 settlement, and optional intraday T+0 (做T).
"""

from dataclasses import dataclass
from typing import Dict, Any, List


TIMEFRAME_BARS_PER_DAY: Dict[str, int] = {
    "5m": 48,
    "15m": 16,
    "30m": 8,
    "60m": 4,
}


@dataclass
class TradingConfigV2:
    # Capital & Timeframe
    initial_cash: float = 100_000.0      # Default RMB 100,000 per stock
    timeframe: str = "60m"               # "5m" | "15m" | "30m" | "60m"

    # A-Share Market Microstructure Rules
    lot_size: int = 100                  # Minimum order unit: 100 shares (1 手)
    t_plus_one: bool = True              # Strict T+1 settlement rule
    max_position_pct: float = 0.85       # Max capital for swing entry (leaves room for T+0 dip buys)
    auto_board_risk_scaling: bool = True # Automatically scale stops/targets for 20% STAR(688)/ChiNext(300) boards

    # Costs & Slippage (Realistic A-Share Broker Structure)
    commission_rate: float = 0.0003      # 0.03% (万三)
    min_commission: float = 5.0          # Minimum 5 RMB per order
    stamp_duty_rate: float = 0.0005      # 0.05% sell-side stamp duty
    transfer_fee_rate: float = 0.00001   # 0.001% CSDC transfer fee
    slippage_pct: float = 0.0008         # 0.08% execution slippage

    # Intraday Indicators
    fast_ema: int = 8                    # Fast intraday EMA
    slow_ema: int = 21                   # Slow intraday EMA
    trend_ema: int = 55                  # Intraday medium-term baseline EMA
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    rsi_period: int = 14
    rsi_fast_period: int = 6
    atr_period: int = 14
    bb_period: int = 20
    bb_std: float = 2.0
    cmf_period: int = 20                 # Chaikin Money Flow period
    vol_ma_period: int = 10              # Volume MA period for volume ratio

    # Multi-Timeframe Daily Macro Filter (shifted 1 day to avoid lookahead bias)
    enable_daily_regime: bool = True
    daily_sma_fast: int = 20
    daily_sma_trend: int = 60
    daily_slope_lookback: int = 5

    # Strategy Entry Controls
    entry_score_threshold: float = 55.0  # Composite Alpha Score threshold (0-100)
    enable_oversold_swing: bool = False  # Optional capitulation bounce mode (off by default to avoid falling knives)
    volume_surge_ratio: float = 1.10     # Minimum volume surge ratio for Donchian breakout

    # Multi-Stage Risk & Profit Management (Middle-Frequency Trend-Riding Tuned)
    take_profit_pct: float = 0.25        # Target swing take profit (+25%, let winners run)
    stop_loss_pct: float = 0.055         # Hard stop loss (-5.5% main board, scaled for 20% boards)
    atr_multiplier: float = 3.2          # ATR Chandelier trailing stop distance
    trailing_activate_pct: float = 0.06  # Activate ATR Chandelier lock after +6% gain
    max_holding_days: int = 0            # Optional stagnant time-stop in trading days (0 disables)
    loss_cooldown_days: int = 2          # Cooldown trading days after a losing exit on same stock
    avoid_open_minutes: int = 20         # Avoid opening-bell spike buys (09:30 - 09:50)

    # Optional Intraday T+0 (底仓做T) on T+1-Unlocked Shares
    enable_t0: bool = True
    t0_fraction: float = 0.50            # Fraction of unlocked shares to rotate in T+0
    t0_overext_vwap_pct: float = 0.015   # Reverse T+0 sell trigger: price > VWAP*(1+pct) & RSI6/BB high
    t0_buyback_drop_pct: float = 0.009   # Reverse T+0 buyback trigger: drop >= pct from sell price
    t0_dip_vwap_pct: float = 0.012       # Forward T+0 buy trigger: price < VWAP*(1-pct) & RSI6/BB low
    t0_rebound_gain_pct: float = 0.009   # Forward T+0 sell trigger: rebound >= pct above dip buy


# Server configuration (distinct from V1's port 5000)
SERVER_HOST = "0.0.0.0"
SERVER_PORT = 5002

# Default 9-stock A-share watchlist (RMB 100k per stock = RMB 900k total)
DEFAULT_WATCHLIST: List[Dict[str, Any]] = [
    {
        "code": "002463",
        "name": "沪电股份",
        "market": "SZ",
        "desc": "PCB印制电路板龙头 | AI服务器高多层板及新能源汽车车载板核心供应商"
    },
    {
        "code": "688629",
        "name": "华丰科技",
        "market": "SH",
        "desc": "防务与通讯连接器龙头 | 高速背板连接器核心标的，深度受益算力基础设施"
    },
    {
        "code": "002475",
        "name": "立讯精密",
        "market": "SZ",
        "desc": "精密制造与消费电子龙头 | 苹果核心供应链，汽车线束与通信业务多轮驱动"
    },
    {
        "code": "600176",
        "name": "中国巨石",
        "market": "SH",
        "desc": "玻璃纤维全球绝对龙头 | 规模与成本壁垒极高，风电与高端复材需求支撑"
    },
    {
        "code": "600183",
        "name": "生益科技",
        "market": "SH",
        "desc": "覆铜板CCL全球领先 | 高频高速覆铜板技术领先，AI算力及通信升级受益"
    },
    {
        "code": "603986",
        "name": "兆易创新",
        "market": "SH",
        "desc": "存储芯片与MCU龙头 | NOR Flash全球前列，汽车级MCU与DRAM协同布局"
    },
    {
        "code": "601995",
        "name": "中金公司",
        "market": "SH",
        "desc": "头部投行券商旗舰 | 跨境业务与投资银行综合实力卓越，财富管理快速增长"
    },
    {
        "code": "688825",
        "name": "长鑫科技",
        "market": "SH",
        "desc": "存储芯片自主创新核心标的 | 国产DRAM存储产业链核心基石，成长空间广阔"
    },
    {
        "code": "600089",
        "name": "特变电工",
        "market": "SH",
        "desc": "输变电与多晶硅龙头 | 全球特高压核心设备供应商，兼具新能源与煤电双轮驱动"
    }
]
