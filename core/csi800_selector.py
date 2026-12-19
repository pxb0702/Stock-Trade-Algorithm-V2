"""
CSI 800 (中证800 = 沪深300 + 中证500) Two-Stage Autonomous Stock Selector for 中频突破做T (midfreq_t0 / V2).

Stage 1 (Daily Macro Funnel across all 800 stocks):
- Exact V2 daily macro alignment: (close > SMA60 & slope > 0) | (close > SMA20 & SMA20 >= SMA60*0.99)
- Excludes ST/*ST/退市, suspended, illiquid (< ¥50M/day avg turnover), and 1-lot unaffordable stocks (<= slot_cash * 0.85)
- Selects top 90 candidates for Stage 2

Stage 2 (60m Full-History Backtest Fit Audit + Live Alpha Score):
- Loads ~1,970 real 60m bars (~2 years) via AkShare Sina minute (fallback Tencent HTTP 640 bars),
  caches into `data/cache/{code}_60m.csv` so the Web dashboard matches 100% identically!
- Attaches strictly prior-day daily macro context (640-bar Tencent daily qfq, zero lookahead)
- Runs V2's EXACT `MiddleFrequencyMultiFactorStrategy` + `BacktestEngineV2` + `calculate_performance_metrics`
- Strict Fit Gate: return > 0%, profit_factor >= 1.15, trades >= 4, max_drawdown <= 25%
- Fallback Positive Gate (if < top_n pass strict): return > 0%, profit_factor >= 1.05, trades >= 2
- Excludes held codes & codes in 2-day loss cooldown
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import os
import time
from typing import Any, Dict, List, Optional, Set
import urllib.request

import numpy as np
import pandas as pd

from config import TradingConfigV2
from core.data_feed import get_daily_limit_pct, _attach_daily_macro_context, _normalize_intraday_df
from core.engine import BacktestEngineV2
from core.indicators import add_all_indicators
from core.metrics import calculate_performance_metrics
from core.strategy import MiddleFrequencyMultiFactorStrategy

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PARENT_DIR = os.path.dirname(BASE_DIR)
DATA_DIR = os.path.join(BASE_DIR, "data")
PRIMARY_CACHE_DIR = os.path.join(DATA_DIR, "cache")
UNIVERSE_FILE = os.path.join(DATA_DIR, "universe_csi800.json")
CSI800_CACHE_DIR = os.path.join(PRIMARY_CACHE_DIR, "csi800")

SIBLING_UNIVERSE_FILES = [
    os.path.join(PARENT_DIR, "swing_daily", "data", "universe_csi800.json"),
    os.path.join(PARENT_DIR, "mean_revert", "data", "universe_csi800.json"),
]
SIBLING_CSI800_CACHE_DIRS = [
    os.path.join(PARENT_DIR, "swing_daily", "data", "cache", "csi800"),
    os.path.join(PARENT_DIR, "mean_revert", "data", "cache", "csi800"),
]

os.makedirs(CSI800_CACHE_DIR, exist_ok=True)


def _market_prefix(code: str) -> str:
    clean = "".join(filter(str.isdigit, str(code))).zfill(6)
    if clean.startswith(("6", "5", "9")):
        return "sh"
    if clean.startswith(("0", "3", "1", "2")):
        return "sz"
    if clean.startswith(("8", "4", "92")):
        return "bj"
    return "sh"


def _is_excluded_name(name: str) -> bool:
    u = str(name or "").upper().replace(" ", "")
    return any(tok in u for tok in ("ST", "退", "PT")) or (u.startswith(("N", "C")) and len(u) <= 5)


def fetch_csi800_universe(force_refresh: bool = False) -> List[Dict[str, str]]:
    os.makedirs(DATA_DIR, exist_ok=True)
    if not force_refresh:
        for path in [UNIVERSE_FILE] + SIBLING_UNIVERSE_FILES:
            if os.path.exists(path) and (time.time() - os.path.getmtime(path)) < 7 * 86400:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, list) and len(data) >= 700:
                        if path != UNIVERSE_FILE:
                            with open(UNIVERSE_FILE, "w", encoding="utf-8") as out:
                                json.dump(data, out, ensure_ascii=False, indent=2)
                        return data
                except Exception:
                    pass

    import akshare as ak
    seen: Dict[str, Dict[str, str]] = {}
    for sym in ("000300", "000905"):
        df = ak.index_stock_cons_csindex(symbol=sym)
        if df is not None and not df.empty:
            for _, row in df.iterrows():
                code = str(row.get("成分券代码", "")).strip().zfill(6)
                name = str(row.get("成分券名称", code)).strip()
                if len(code) == 6 and code.isdigit() and code not in seen:
                    seen[code] = {"code": code, "name": name, "index": sym}

    result = list(seen.values())
    if len(result) >= 700:
        with open(UNIVERSE_FILE, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return result
    if os.path.exists(UNIVERSE_FILE):
        with open(UNIVERSE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return result


def fetch_tencent_daily_qfq(code: str, start_date: str = "2024-01-01", count: int = 640, timeout: float = 6.0) -> Optional[pd.DataFrame]:
    clean = "".join(filter(str.isdigit, str(code))).zfill(6)
    sym = f"{_market_prefix(clean)}{clean}"
    url = f"http://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{start_date},2030-12-31,{count},qfq"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        node = ((payload or {}).get("data") or {}).get(sym) or {}
        raw_rows = node.get("qfqday") or node.get("day") or []
        if not raw_rows:
            return None
        is_star = clean.startswith(("688", "689"))
        rows = []
        for r in raw_rows:
            if len(r) < 6:
                continue
            open_p, close_p, high_p, low_p, raw_vol = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
            if close_p <= 0 or open_p <= 0:
                continue
            vol_shares = raw_vol if is_star else raw_vol * 100.0
            rows.append({
                "date": str(r[0])[:10],
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": raw_vol,
                "turnover": round(vol_shares * close_p, 2),
            })
        if not rows:
            return None
        df = pd.DataFrame(rows)
        df["date"] = pd.to_datetime(df["date"])
        df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
        df["pct_change"] = (df["close"].pct_change().fillna(0.0) * 100.0).round(2)
        return df
    except Exception:
        return None


def _read_fresh_csv(path: str, min_bars: int, max_age_hours: float = 24.0) -> Optional[pd.DataFrame]:
    if not os.path.exists(path):
        return None
    try:
        if (time.time() - os.path.getmtime(path)) > max_age_hours * 3600.0:
            return None
        df = pd.read_csv(path)
        if df.empty or "date" not in df.columns or len(df) < min_bars:
            return None
        df["date"] = pd.to_datetime(df["date"])
        df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
        if "pct_change" not in df.columns or df["pct_change"].isna().all():
            df["pct_change"] = (df["close"].pct_change().fillna(0.0) * 100.0).round(2)
        if "turnover" not in df.columns:
            df["turnover"] = df["volume"] * df["close"]
        return df
    except Exception:
        return None


def _load_daily(code: str, min_bars: int = 65, force_refresh: bool = False) -> Optional[pd.DataFrame]:
    own_path = os.path.join(CSI800_CACHE_DIR, f"{code}_daily.csv")
    if not force_refresh:
        df = _read_fresh_csv(own_path, min_bars=min_bars, max_age_hours=24.0)
        if df is not None and len(df) >= 500:
            return df
        for sib_dir in SIBLING_CSI800_CACHE_DIRS:
            df = _read_fresh_csv(os.path.join(sib_dir, f"{code}_daily.csv"), min_bars=min_bars, max_age_hours=24.0)
            if df is not None and len(df) >= 500:
                try:
                    df.to_csv(own_path, index=False)
                except Exception:
                    pass
                return df
    df = fetch_tencent_daily_qfq(code, start_date="2024-01-01", count=640)
    if df is not None and len(df) >= min_bars:
        try:
            df.to_csv(own_path, index=False)
        except Exception:
            pass
        return df
    if os.path.exists(own_path):
        return _read_fresh_csv(own_path, min_bars=min_bars, max_age_hours=24 * 14)
    return None


def _load_m_bars_for_audit(code: str, timeframe: str = "60m") -> Optional[pd.DataFrame]:
    """Load real 60m bars (~1,970 bars from AkShare minute; fallback Tencent 640 bars) and cache in primary cache."""
    clean = "".join(filter(str.isdigit, str(code))).zfill(6)
    cache_path = os.path.join(PRIMARY_CACHE_DIR, f"{clean}_{timeframe}.csv")
    if os.path.exists(cache_path) and (time.time() - os.path.getmtime(cache_path)) < 16 * 3600.0:
        try:
            cached = pd.read_csv(cache_path)
            if len(cached) >= 400:
                return _normalize_intraday_df(cached, clean)
        except Exception:
            pass

    df = None
    try:
        import akshare as ak
        mins = timeframe.replace("m", "")
        raw = ak.stock_zh_a_minute(symbol=f"{_market_prefix(clean)}{clean}", period=mins, adjust="qfq")
        if raw is not None and not raw.empty and len(raw) >= 120:
            raw = raw.rename(columns={"day": "datetime", "amount": "turnover"})
            if "turnover" not in raw.columns:
                raw["turnover"] = pd.to_numeric(raw["volume"], errors="coerce") * pd.to_numeric(raw["close"], errors="coerce")
            df = _normalize_intraday_df(raw, clean)
    except Exception:
        df = None

    if df is None or len(df) < 120:
        sym = f"{_market_prefix(clean)}{clean}"
        mins = timeframe.replace("m", "")
        url = f"http://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},m{mins},,640"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
            bars = ((payload or {}).get("data") or {}).get(sym, {}).get(f"m{mins}", [])
            if bars:
                is_star = clean.startswith(("688", "689"))
                rows = []
                for b in bars:
                    ts = str(b[0])
                    dt_str = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:00"
                    open_p, close_p, high_p, low_p, raw_vol = float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])
                    vol_shares = raw_vol if is_star else raw_vol * 100.0
                    rows.append({
                        "datetime": dt_str, "open": open_p, "high": high_p, "low": low_p,
                        "close": close_p, "volume": vol_shares, "turnover": vol_shares * close_p,
                    })
                df = _normalize_intraday_df(pd.DataFrame(rows), clean)
        except Exception:
            df = None

    if df is not None and len(df) >= 120:
        try:
            df.to_csv(cache_path, index=False)
        except Exception:
            pass
    return df


def fetch_batch_live_quotes(codes: List[str], chunk_size: int = 60, timeout: float = 4.0) -> Dict[str, Dict[str, Any]]:
    quotes: Dict[str, Dict[str, Any]] = {}
    clean_codes = [str(c).strip().zfill(6) for c in codes]
    for i in range(0, len(clean_codes), chunk_size):
        chunk = clean_codes[i : i + chunk_size]
        url = "http://qt.gtimg.cn/q=" + ",".join(f"{_market_prefix(c)}{c}" for c in chunk)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("gbk", errors="ignore")
            for line in raw.strip().split("\n"):
                parts = line.split("~")
                if len(parts) < 38:
                    continue
                code = str(parts[2]).strip().zfill(6)
                name = str(parts[1]).strip()
                try:
                    price = float(parts[3] or 0.0)
                    prev_close = float(parts[4] or 0.0)
                    open_p = float(parts[5] or 0.0)
                    raw_vol = float(parts[6] or 0.0)
                    high_p = float(parts[33] or 0.0)
                    low_p = float(parts[34] or 0.0)
                    raw_amt_wan = float(parts[37] or 0.0)
                    raw_ts = str(parts[30]).strip()
                except Exception:
                    continue
                if price <= 0 or open_p <= 0 or prev_close <= 0:
                    continue
                q_date = f"{raw_ts[0:4]}-{raw_ts[4:6]}-{raw_ts[6:8]}" if len(raw_ts) >= 8 and raw_ts[:8].isdigit() else datetime.now().strftime("%Y-%m-%d")
                q_time = f"{raw_ts[8:10]}:{raw_ts[10:12]}:{raw_ts[12:14]}" if len(raw_ts) >= 14 and raw_ts[:14].isdigit() else "15:00:00"
                quotes[code] = {
                    "code": code, "name": name, "date": q_date, "time": q_time,
                    "open": open_p, "high": max(high_p, price, open_p),
                    "low": min(low_p, price, open_p) if low_p > 0 else min(price, open_p),
                    "price": price, "prev_close": prev_close, "volume": raw_vol,
                    "turnover": max(0.0, raw_amt_wan * 10_000.0),
                    "pct_change": round((price - prev_close) / prev_close * 100.0, 2),
                }
        except Exception:
            continue
    return quotes


def _merge_live_daily(df: pd.DataFrame, quote: Optional[Dict[str, Any]]) -> pd.DataFrame:
    if not quote or df is None or df.empty:
        return df
    live_dt = pd.to_datetime(quote["date"])
    last_dt = pd.to_datetime(df["date"].iloc[-1])
    if live_dt < last_dt:
        return df
    out = df.copy()
    row = {
        "date": live_dt, "open": float(quote["open"]), "high": float(quote["high"]),
        "low": float(quote["low"]), "close": float(quote["price"]), "volume": float(quote["volume"]),
        "turnover": float(quote["turnover"]), "pct_change": float(quote["pct_change"]),
    }
    if live_dt == last_dt:
        idx = out.index[-1]
        for k, v in row.items():
            out.at[idx, k] = v
    else:
        out = pd.concat([out, pd.DataFrame([row])], ignore_index=True)
    return out


def select_top_candidates(
    config: TradingConfigV2,
    top_n: int = 9,
    exclude_codes: Optional[Set[str]] = None,
    min_slot_cash: float = 100_000.0,
    stage1_limit: int = 90,
    force_refresh_cache: bool = False,
    max_workers: int = 12,
) -> Dict[str, Any]:
    """
    Two-stage CSI 800 selection with full 60m BacktestEngineV2 Fit Audit + Live Alpha Score.
    """
    t0 = time.time()
    universe = fetch_csi800_universe()
    exclude = {str(c).strip().zfill(6) for c in (exclude_codes or set())}
    quotes = fetch_batch_live_quotes([item["code"] for item in universe])

    targets = []
    for item in universe:
        code = item["code"]
        if code in exclude:
            continue
        q = quotes.get(code)
        name = (q.get("name") if q else None) or item.get("name") or code
        if _is_excluded_name(name):
            continue
        targets.append({"code": code, "name": name})

    daily_panel: Dict[str, pd.DataFrame] = {}
    names = {t["code"]: t["name"] for t in targets}

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_load_daily, t["code"], 65, force_refresh_cache): t["code"] for t in targets}
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                df = fut.result()
                if df is not None and len(df) >= 65:
                    daily_panel[code] = _merge_live_daily(df, quotes.get(code))
            except Exception:
                continue

    if not daily_panel:
        return {"selected": [], "stats": {"universe_count": len(universe), "scanned_count": 0, "elapsed_sec": round(time.time() - t0, 2)}}

    market_last_dt = max(df["date"].max() for df in daily_panel.values())
    fresh_cutoff = market_last_dt - pd.Timedelta(days=10)
    budget = min_slot_cash * config.max_position_pct

    # --- Stage 1: Daily Macro Funnel ---
    stage1_bull: List[Dict[str, Any]] = []
    stage1_fallback: List[Dict[str, Any]] = []
    for code, ddf in daily_panel.items():
        if ddf["date"].max() < fresh_cutoff:
            continue
        c_ser, v_ser = ddf["close"], ddf["volume"]
        close_p, vol_cur = float(c_ser.iloc[-1]), float(v_ser.iloc[-1])
        if close_p <= 0 or vol_cur <= 0:
            continue
        exec_buy_p = close_p * (1.0 + config.slippage_pct)
        min_lot_cost = config.lot_size * exec_buy_p
        min_lot_fee = max(min_lot_cost * config.commission_rate, config.min_commission) + min_lot_cost * config.transfer_fee_rate
        if (min_lot_cost + min_lot_fee) > budget:
            continue
        avg_to20 = float(ddf["turnover"].tail(20).mean()) if "turnover" in ddf.columns else 0.0
        if avg_to20 > 0 and avg_to20 < 5e7:
            continue
        if abs(float(ddf["pct_change"].iloc[-1])) >= get_daily_limit_pct(code):
            continue

        sma20 = float(c_ser.rolling(config.daily_sma_fast).mean().iloc[-1])
        sma60_ser = c_ser.rolling(config.daily_sma_trend).mean()
        sma60 = float(sma60_ser.iloc[-1])
        sma60_prev = float(sma60_ser.iloc[-1 - config.daily_slope_lookback]) if len(sma60_ser) > config.daily_slope_lookback else sma60
        slope = sma60 - sma60_prev
        high20_prev = float(ddf["high"].iloc[-21:-1].max()) if len(ddf) >= 21 else close_p
        vol_ma10 = float(v_ser.iloc[-11:-1].mean()) if len(v_ser) >= 11 else vol_cur
        vol_ratio = vol_cur / max(vol_ma10, 1e-6)

        is_bull_daily = ((close_p > sma60) and (slope > 0)) or ((close_p > sma20) and (sma20 >= sma60 * 0.99))
        prox_breakout = close_p / max(high20_prev, 1e-6)
        slope_pct = (slope / sma60 * 100.0) if sma60 > 0 else 0.0
        s1_score = (prox_breakout - 0.90) * 100.0 + min(vol_ratio, 3.0) * 8.0 + float(np.clip(slope_pct * 3.0, -5.0, 15.0))
        entry = {"code": code, "s1_score": s1_score, "daily_df": ddf}
        (stage1_bull if is_bull_daily else stage1_fallback).append(entry)

    stage1_bull.sort(key=lambda x: x["s1_score"], reverse=True)
    stage1_fallback.sort(key=lambda x: x["s1_score"], reverse=True)
    stage1_pool = (stage1_bull + stage1_fallback[:20])[:stage1_limit]

    # --- Stage 2: Exact 60m Backtest Fit Audit + Live Alpha Score ---
    tf = config.timeframe if config.timeframe in ("5m", "15m", "30m", "60m") else "60m"
    engine = BacktestEngineV2(config=config)
    audited: List[Dict[str, Any]] = []

    def _audit_stage2(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        code = item["code"]
        mdf = _load_m_bars_for_audit(code, timeframe=tf)
        if mdf is None or len(mdf) < 120:
            return None
        df_daily = item["daily_df"]
        mdf = _attach_daily_macro_context(
            mdf, df_daily,
            daily_sma_fast=config.daily_sma_fast,
            daily_sma_trend=config.daily_sma_trend,
            daily_slope_lookback=config.daily_slope_lookback,
        )
        df_ind = add_all_indicators(
            mdf,
            fast_ema=config.fast_ema, slow_ema=config.slow_ema, trend_ema=config.trend_ema,
            macd_fast=config.macd_fast, macd_slow=config.macd_slow, macd_signal=config.macd_signal,
            atr_period=config.atr_period, rsi_period=config.rsi_period, rsi_fast_period=config.rsi_fast_period,
            bb_period=config.bb_period, bb_std=config.bb_std, cmf_period=config.cmf_period, vol_ma_period=config.vol_ma_period,
        )
        strat = MiddleFrequencyMultiFactorStrategy(
            stock_code=code,
            enable_daily_regime=config.enable_daily_regime,
            enable_oversold_swing=config.enable_oversold_swing,
            entry_score_threshold=config.entry_score_threshold,
            volume_surge_ratio=config.volume_surge_ratio,
            t0_overext_vwap_pct=config.t0_overext_vwap_pct,
            t0_dip_vwap_pct=config.t0_dip_vwap_pct,
            lot_size=config.lot_size,
        )
        df_sig = strat.generate_signals(df_ind)
        lat = df_sig.iloc[-1]

        if bool(lat.get("is_limit_up", False)) or bool(lat.get("is_limit_down", False)):
            return None
        is_bull = bool(lat.get("is_bull_regime", False))
        if not is_bull:
            return None

        q = quotes.get(code, {})
        cur_p = float(q.get("price") or lat["close"])
        prev_c = float(q.get("prev_close") or df_daily["close"].iloc[-2])
        pct_chg = float(q.get("pct_change") if "pct_change" in q else df_daily["pct_change"].iloc[-1])
        exec_buy_p = cur_p * (1.0 + config.slippage_pct)
        min_lot_cost = config.lot_size * exec_buy_p
        min_lot_fee = max(min_lot_cost * config.commission_rate, config.min_commission) + min_lot_cost * config.transfer_fee_rate
        if (min_lot_cost + min_lot_fee) > budget:
            return None

        bt = engine.run(df_sig, stock_code=code)
        m = calculate_performance_metrics(bt["equity_curve"], bt["trades"], config.initial_cash)
        bt_ret = float(m.get("total_return_pct", 0.0))
        bt_bench = float(m.get("benchmark_return_pct", 0.0))
        bt_wr = float(m.get("win_rate_pct", 0.0))
        bt_pf = float(m.get("profit_factor", 0.0))
        bt_trades = int(m.get("total_trades", 0))
        bt_dd = float(m.get("max_drawdown_pct", 100.0))

        if bt_ret > 0.0 and bt_pf >= 1.15 and bt_trades >= 4 and bt_dd <= 25.0:
            fit_tier, fit_label = 2, "体检通过"
        elif bt_ret > 0.0 and bt_pf >= 1.05 and bt_trades >= 2:
            fit_tier, fit_label = 1, "正收益备选"
        else:
            fit_tier, fit_label = 0, "历史负/弱拟合"

        buy_trend = bool(lat.get("raw_buy_trend", False))
        buy_signal = bool(lat.get("raw_buy_signal", False))
        alpha_score = float(lat.get("alpha_score", 0.0))
        vol_ratio = float(lat.get("vol_ratio", 1.0))
        cmf = float(lat.get("cmf", 0.0))
        vwap = float(lat.get("vwap", cur_p))
        vwap_dev = float(lat.get("vwap_dev_pct", 0.0))

        if buy_signal:
            tier, signal_type = 2, (f"{tf}突破顺势" if buy_trend else f"{tf}超跌反弹")
        elif alpha_score >= config.entry_score_threshold:
            tier, signal_type = 1, "多头高分·待触发"
        else:
            tier, signal_type = 0, "多头观察"

        fit_bonus = min(bt_pf, 3.0) * 12.0 + min(max(bt_ret, 0.0), 80.0) * 0.25 + bt_wr * 0.20
        composite = 0.65 * alpha_score + 0.35 * fit_bonus
        win_span = f"{str(df_sig['datetime'].iloc[0])[:10]}~{str(df_sig['datetime'].iloc[-1])[:10]}"
        reason = (
            f"[{signal_type} · {fit_label}] "
            f"回测{bt_ret:+.1f}% | 胜率{bt_wr:.0f}% | PF={bt_pf:.2f} | {bt_trades}笔 | DD={bt_dd:.1f}% | "
            f"α={alpha_score:.0f} | 量比{vol_ratio:.2f}"
        )
        return {
            "code": code,
            "name": names[code],
            "fit_tier": fit_tier,
            "fit_passed": fit_tier >= 1,
            "tier": tier,
            "score": round(composite, 2),
            "alpha_score": round(alpha_score, 1),
            "signal_type": signal_type,
            "selection_reason": reason,
            "price": round(cur_p, 3),
            "prev_close": round(prev_c, 3),
            "pct_change": round(pct_chg, 2),
            "quote_date": str(q.get("date") or market_last_dt.strftime("%Y-%m-%d")),
            "quote_time": str(q.get("time", "15:00:00")),
            "vwap": round(vwap, 3),
            "vwap_dev_pct": round(vwap_dev, 2),
            "ema_fast": round(float(lat.get("ema_fast", cur_p)), 3),
            "ema_slow": round(float(lat.get("ema_slow", cur_p)), 3),
            "rsi": round(float(lat.get("rsi", 50.0)), 1),
            "macd_hist": round(float(lat.get("macd_hist", 0.0)), 4),
            "vol_ratio": round(vol_ratio, 2),
            "cmf": round(cmf, 3),
            "is_bull_regime": is_bull,
            "buy_signal": buy_signal,
            "limit_pct": get_daily_limit_pct(code),
            "bt_return_pct": bt_ret,
            "bt_benchmark_pct": bt_bench,
            "bt_win_rate_pct": bt_wr,
            "bt_profit_factor": bt_pf,
            "bt_trades": bt_trades,
            "bt_max_dd_pct": bt_dd,
            "bt_window": win_span,
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_audit_stage2, item) for item in stage1_pool]
        for fut in as_completed(futs):
            try:
                res = fut.result()
                if res is not None:
                    audited.append(res)
            except Exception:
                continue

    audited.sort(key=lambda r: (r["fit_tier"], r["tier"], r["score"], r["bt_profit_factor"], r["code"]), reverse=True)
    selected = audited[:top_n]
    stats = {
        "universe": "csi800",
        "selection_policy": "fit_audited_live_alpha",
        "universe_count": len(universe),
        "scanned_count": len(daily_panel),
        "stage1_bull_count": len(stage1_bull),
        "audited_count": len(audited),
        "fit_strict_count": sum(1 for r in audited if r["fit_tier"] == 2),
        "fit_positive_count": sum(1 for r in audited if r["fit_tier"] >= 1),
        "tier_buy_active": sum(1 for r in selected if r["tier"] == 2),
        "timeframe": tf,
        "market_date": market_last_dt.strftime("%Y-%m-%d"),
        "elapsed_sec": round(time.time() - t0, 2),
    }
    return {"selected": selected, "candidates_top20": audited[:20], "stats": stats}
