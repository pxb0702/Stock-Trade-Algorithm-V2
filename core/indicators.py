"""
Middle-Frequency Technical & Order-Flow Indicators (V2)
Includes session-aware intraday VWAP (daily reset), Chaikin Money Flow (CMF),
OBV momentum, KDJ, Bollinger Bands, EMA Ribbon, MACD, ATR, and Volume Ratio.
"""

import numpy as np
import pandas as pd
from typing import Tuple


def calculate_ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def calculate_sma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window=window, min_periods=1).mean()


def calculate_macd(
    close: pd.Series,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    ema_fast = calculate_ema(close, fast_period)
    ema_slow = calculate_ema(close, slow_period)
    dif = ema_fast - ema_slow
    dea = calculate_ema(dif, signal_period)
    macd_hist = 2.0 * (dif - dea)
    return dif, dea, macd_hist


def calculate_atr(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int = 14,
) -> pd.Series:
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    return atr.bfill().fillna(0.0)


def calculate_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / (avg_loss + 1e-10)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def calculate_bollinger_bands(
    close: pd.Series,
    period: int = 20,
    num_std: float = 2.0,
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    middle = close.rolling(window=period, min_periods=1).mean()
    std = close.rolling(window=period, min_periods=1).std(ddof=0).fillna(0.0)
    upper = middle + num_std * std
    lower = middle - num_std * std
    return upper, middle, lower


def calculate_session_vwap(df: pd.DataFrame) -> pd.Series:
    """
    Calculate intraday VWAP that resets at the start of every trading day (`trade_date`).
    """
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].clip(lower=0.0)
    pv = typical_price * vol

    if "trade_date" in df.columns:
        cum_pv = pv.groupby(df["trade_date"]).cumsum()
        cum_vol = vol.groupby(df["trade_date"]).cumsum()
    else:
        cum_pv = pv.cumsum()
        cum_vol = vol.cumsum()

    vwap = np.where(cum_vol > 0, cum_pv / cum_vol, df["close"])
    return pd.Series(vwap, index=df.index)


def calculate_cmf(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    volume: pd.Series,
    period: int = 20,
) -> pd.Series:
    """Chaikin Money Flow (CMF) measuring buying vs selling pressure."""
    hl_range = (high - low).replace(0, np.nan)
    mf_mult = ((close - low) - (high - close)) / hl_range
    mf_mult = mf_mult.fillna(0.0)
    mf_vol = mf_mult * volume
    sum_mf = mf_vol.rolling(window=period, min_periods=1).sum()
    sum_vol = volume.rolling(window=period, min_periods=1).sum().replace(0, np.nan)
    return (sum_mf / sum_vol).fillna(0.0)


def calculate_obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    direction = np.sign(close.diff()).fillna(0.0)
    return (direction * volume).cumsum()


def calculate_kdj(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    n: int = 9,
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    low_min = low.rolling(window=n, min_periods=1).min()
    high_max = high.rolling(window=n, min_periods=1).max()
    denom = (high_max - low_min).replace(0, np.nan)
    rsv = ((close - low_min) / denom * 100.0).fillna(50.0)
    k = rsv.ewm(com=2, adjust=False).mean()
    d = k.ewm(com=2, adjust=False).mean()
    j = 3.0 * k - 2.0 * d
    return k, d, j


def add_all_indicators(
    df: pd.DataFrame,
    fast_ema: int = 8,
    slow_ema: int = 21,
    trend_ema: int = 55,
    macd_fast: int = 12,
    macd_slow: int = 26,
    macd_signal: int = 9,
    atr_period: int = 14,
    rsi_period: int = 14,
    rsi_fast_period: int = 6,
    bb_period: int = 20,
    bb_std: float = 2.0,
    cmf_period: int = 20,
    vol_ma_period: int = 10,
) -> pd.DataFrame:
    """Enrich intraday OHLCV dataframe with middle-frequency technical & flow indicators."""
    data = df.copy()

    # Intraday EMA Ribbon & SMAs
    data["ema_fast"] = calculate_ema(data["close"], fast_ema)
    data["ema_slow"] = calculate_ema(data["close"], slow_ema)
    data["ema_trend"] = calculate_ema(data["close"], trend_ema)
    data["sma_20"] = calculate_sma(data["close"], 20)
    data["sma_60"] = calculate_sma(data["close"], 60)

    # Session VWAP & Deviation
    data["vwap"] = calculate_session_vwap(data)
    data["vwap_dev_pct"] = ((data["close"] - data["vwap"]) / data["vwap"].replace(0, np.nan) * 100.0).fillna(0.0)

    # Volume & Order-Flow
    data["vol_ma"] = calculate_sma(data["volume"], vol_ma_period)
    data["vol_ratio"] = (data["volume"] / data["vol_ma"].replace(0, np.nan)).fillna(1.0)
    data["cmf"] = calculate_cmf(data["high"], data["low"], data["close"], data["volume"], period=cmf_period)
    data["obv"] = calculate_obv(data["close"], data["volume"])
    data["obv_ema"] = calculate_ema(data["obv"], 20)

    # MACD
    dif, dea, hist = calculate_macd(data["close"], macd_fast, macd_slow, macd_signal)
    data["macd_dif"] = dif
    data["macd_dea"] = dea
    data["macd_hist"] = hist

    # ATR & Normalized Volatility
    data["atr"] = calculate_atr(data["high"], data["low"], data["close"], atr_period)
    data["natr_pct"] = (data["atr"] / data["close"].replace(0, np.nan) * 100.0).fillna(1.0)

    # Momentum Oscillators
    data["rsi"] = calculate_rsi(data["close"], rsi_period)
    data["rsi_fast"] = calculate_rsi(data["close"], rsi_fast_period)
    k, d, j = calculate_kdj(data["high"], data["low"], data["close"], n=9)
    data["kdj_k"] = k
    data["kdj_d"] = d
    data["kdj_j"] = j

    # Bollinger Bands
    bb_up, bb_mid, bb_low = calculate_bollinger_bands(data["close"], bb_period, bb_std)
    data["bb_upper"] = bb_up
    data["bb_middle"] = bb_mid
    data["bb_lower"] = bb_low
    bb_width = (bb_up - bb_low).replace(0, np.nan)
    data["bb_pos"] = ((data["close"] - bb_low) / bb_width).fillna(0.5)

    return data
