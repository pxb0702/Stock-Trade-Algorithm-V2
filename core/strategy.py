"""
Middle-Frequency Multi-Factor Quantitative Strategy for China A-Shares (V2)
Combines:
1. Zero-Lookahead Multi-Timeframe Daily Macro Regime Alignment
2. 5-Factor Composite Alpha Score (0-100):
   - Trend Alignment (25 pts)
   - Intraday VWAP & Order Flow CMF/OBV (25 pts)
   - Volume Surge & Candle Quality (20 pts)
   - Momentum / KDJ / RSI Timing (20 pts)
   - Volatility Stability (10 pts)
3. High-Conviction Entry Triggers:
   - Mode A: Daily Bull Alignment + (Donchian 20-bar Volume Breakout | EMA8/21 Cross above EMA55 | EMA21 Pullback Reclaim)
   - Mode B (Optional): Intraday Capitulation Mean-Reversion inside bull macro trends
4. Intraday T+0 (做T) Overextension & Dip Signals for Held Positions
"""

import numpy as np
import pandas as pd

from core.data_feed import get_daily_limit_pct


class MiddleFrequencyMultiFactorStrategy:
    """Middle-frequency (5m/15m/30m/60m) multi-factor A-share strategy."""

    def __init__(
        self,
        stock_code: str = "002463",
        enable_daily_regime: bool = True,
        enable_oversold_swing: bool = False,
        entry_score_threshold: float = 55.0,
        volume_surge_ratio: float = 1.10,
        t0_overext_vwap_pct: float = 0.015,
        t0_dip_vwap_pct: float = 0.012,
        lot_size: int = 100,
    ):
        self.stock_code = stock_code
        self.enable_daily_regime = enable_daily_regime
        self.enable_oversold_swing = enable_oversold_swing
        self.entry_score_threshold = entry_score_threshold
        self.volume_surge_ratio = volume_surge_ratio
        self.t0_overext_vwap_pct = t0_overext_vwap_pct
        self.t0_dip_vwap_pct = t0_dip_vwap_pct
        self.lot_size = lot_size

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        data = df.copy()
        limit_pct = get_daily_limit_pct(self.stock_code)

        # Daily macro regime (prior completed day -> zero lookahead)
        if self.enable_daily_regime and "prior_daily_close" in data.columns:
            # Uptrend alignment: price above SMA60 with rising slope, OR price above SMA20 while SMA20 >= SMA60*0.99
            above_sma60_bull = (data["prior_daily_close"] > data["daily_sma60"]) & (data["daily_slope"] > 0)
            golden_daily = (data["prior_daily_close"] > data["daily_sma20"]) & (data["daily_sma20"] >= data["daily_sma60"] * 0.99)
            data["is_bull_regime"] = above_sma60_bull | golden_daily
        else:
            data["is_bull_regime"] = True

        # A-share daily price limit checks
        daily_pct = data.get("daily_pct_from_prev_close", data["pct_change"])
        data["is_limit_up"] = (data["close"] >= data["high"] - 1e-4) & (daily_pct >= limit_pct)
        data["is_limit_down"] = (data["close"] <= data["low"] + 1e-4) & (daily_pct <= -limit_pct)

        # --- 5-Factor Composite Alpha Score (0 - 100) ---
        f_trend = (
            np.where(data["is_bull_regime"], 12.0, 0.0)
            + np.where(data["ema_fast"] > data["ema_slow"], 6.0, 0.0)
            + np.where(data["ema_slow"] > data["ema_trend"], 4.0, 0.0)
            + np.where(data["close"] > data["ema_trend"], 3.0, 0.0)
        )

        f_vwap = (
            np.where(data["close"] >= data["vwap"], 9.0, 0.0)
            + np.where((data["vwap_dev_pct"] > 0.0) & (data["vwap_dev_pct"] < 3.0), 4.0, 0.0)
            + np.where(data["cmf"] > 0.05, 7.0, np.where(data["cmf"] > 0.0, 4.0, 0.0))
            + np.where(data["obv"] > data["obv_ema"], 5.0, 0.0)
        )

        candle_range = (data["high"] - data["low"]).replace(0, 1e-6)
        close_pos = (data["close"] - data["low"]) / candle_range
        f_volume = (
            np.where(data["vol_ratio"] >= self.volume_surge_ratio * 1.25, 10.0,
                     np.where(data["vol_ratio"] >= self.volume_surge_ratio, 7.0,
                              np.where(data["vol_ratio"] >= 0.90, 4.0, 0.0)))
            + np.where((data["close"] > data["open"]) & (close_pos >= 0.55), 10.0,
                       np.where(close_pos >= 0.45, 5.0, 0.0))
        )

        macd_accel = (data["macd_hist"] > 0) & (data["macd_hist"] > data["macd_hist"].shift(1))
        kdj_bull = (data["kdj_k"] > data["kdj_d"]) & (data["kdj_j"] < 92.0)
        rsi_sweet = (data["rsi"] >= 45.0) & (data["rsi"] <= 72.0)
        f_momentum = (
            np.where(macd_accel, 8.0, np.where(data["macd_hist"] > data["macd_hist"].shift(1), 5.0, 0.0))
            + np.where(kdj_bull, 6.0, 0.0)
            + np.where(rsi_sweet, 6.0, np.where((data["rsi"] >= 35.0) & (data["rsi"] < 45.0), 3.0, 0.0))
        )

        f_vol_health = np.where(
            (data["natr_pct"] >= 0.25) & (data["natr_pct"] <= 4.0),
            10.0,
            np.where(data["natr_pct"] <= 6.0, 5.0, 0.0),
        )

        data["score_trend"] = f_trend
        data["score_vwap_flow"] = f_vwap
        data["score_volume"] = f_volume
        data["score_momentum"] = f_momentum
        data["score_volatility"] = f_vol_health
        data["alpha_score"] = np.clip(f_trend + f_vwap + f_volume + f_momentum + f_vol_health, 0.0, 100.0)

        # --- Entry Mode A: Multi-Factor Trend / Breakout / Pullback Reclaim ---
        high20 = data["high"].rolling(20, min_periods=5).max().shift(1)
        donchian_breakout = (data["close"] > high20) & (data["vol_ratio"] >= self.volume_surge_ratio)
        ema_cross = (
            (data["ema_fast"] > data["ema_slow"])
            & (data["ema_fast"].shift(1) <= data["ema_slow"].shift(1))
            & (data["close"] > data["ema_trend"])
        )
        pullback_reclaim = (
            (data["ema_slow"] > data["ema_trend"])
            & (data["low"].shift(1) <= data["ema_slow"].shift(1) * 1.005)
            & (data["close"] > data["ema_fast"])
            & (data["close"] >= data["vwap"])
            & (data["macd_hist"] > data["macd_hist"].shift(1))
        )

        trend_entry = (
            data["is_bull_regime"]
            & (data["ema_fast"] > data["ema_slow"])
            & (donchian_breakout | ema_cross | pullback_reclaim)
            & (data["alpha_score"] >= self.entry_score_threshold)
            & (data["rsi"] < 75.0)
            & (~data["is_limit_up"])
            & (~data["is_limit_down"])
        )

        # --- Entry Mode B (Optional): Intraday Capitulation Mean-Reversion ---
        if self.enable_oversold_swing:
            lower_rejection = (data["close"] > data["open"]) & (close_pos >= 0.45)
            macro_floor_ok = True
            if self.enable_daily_regime and "prior_daily_close" in data.columns and "daily_sma60" in data.columns:
                macro_floor_ok = data["prior_daily_close"] >= data["daily_sma60"]

            oversold_entry = (
                macro_floor_ok
                & ((data["rsi_fast"] < 20.0) | (data["low"] < data["bb_lower"]) | (data["kdj_j"] < 5.0))
                & lower_rejection
                & ((data["macd_hist"] > data["macd_hist"].shift(1)) | (data["kdj_j"] > data["kdj_j"].shift(1)))
                & (~data["is_limit_up"])
                & (~data["is_limit_down"])
            )
        else:
            oversold_entry = pd.Series(False, index=data.index)

        data["raw_buy_trend"] = trend_entry
        data["raw_buy_oversold"] = oversold_entry
        data["raw_buy_signal"] = trend_entry | oversold_entry

        # Structural trend breakdown exit signal
        data["raw_sell_signal"] = (data["close"] < data["ema_slow"]) & (data["ema_fast"] < data["ema_slow"])

        # --- Intraday T+0 (做T) Signals ---
        overext_pct = self.t0_overext_vwap_pct * 100.0
        dip_pct = self.t0_dip_vwap_pct * 100.0

        data["t0_overext_signal"] = (
            (data["vwap_dev_pct"] >= overext_pct)
            & ((data["rsi_fast"] >= 72.0) | (data["bb_pos"] >= 0.92) | (data["kdj_j"] >= 92.0))
            & (~data["is_limit_down"])
        )
        data["t0_dip_signal"] = (
            (data["vwap_dev_pct"] <= -dip_pct)
            & ((data["rsi_fast"] <= 30.0) | (data["bb_pos"] <= 0.14) | (data["kdj_j"] <= 12.0))
            & (~data["is_limit_up"])
            & (~data["is_limit_down"])
        )

        return data
