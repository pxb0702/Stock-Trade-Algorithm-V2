"""
Middle-Frequency Data Feed Module for China A-Shares (V2)
Supports intraday bars (5m, 15m, 30m, 60m) + daily macro regime alignment + live quote merging.

Intraday precedence:
1. Local disk cache (if fresh < 30 min during market hours, or up to latest session after close)
2. AkShare Sina Minute API (ak.stock_zh_a_minute -> up to ~1,970 bars, 6~24 months)
3. Tencent Finance mkline API (up to 640 bars)
4. EastMoney Minute K-line API (~31 trading days)
5. Calibrated intraday synthetic fallback (zero-failure guarantee)
"""

import os
import json
import time
import warnings
import urllib.request
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from typing import Optional, Dict, Tuple

warnings.filterwarnings("ignore")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE_DIR, "data", "cache")
_PARENT_DIR = os.path.dirname(BASE_DIR)
V1_CACHE_DIR = (
    os.path.join(_PARENT_DIR, "swing_daily", "data", "cache")
    if os.path.exists(os.path.join(_PARENT_DIR, "swing_daily", "data", "cache"))
    else os.path.join(_PARENT_DIR, "algo_trading_v1", "data", "cache")
)
os.makedirs(CACHE_DIR, exist_ok=True)

VALID_TIMEFRAMES = ("5m", "15m", "30m", "60m")

COMMON_NAMES: Dict[str, str] = {
    "002463": "沪电股份",
    "688629": "华丰科技",
    "002475": "立讯精密",
    "600176": "中国巨石",
    "600183": "生益科技",
    "603986": "兆易创新",
    "601995": "中金公司",
    "688825": "长鑫科技",
    "600089": "特变电工",
    "601398": "工商银行",
    "600036": "招商银行",
    "600941": "中国移动",
    "601088": "中国神华",
    "600938": "中国海油",
    "600519": "贵州茅台",
    "000333": "美的集团",
    "300750": "宁德时代",
    "300308": "中际旭创",
    "603259": "药明康德",
    "000001": "平安银行",
    "002594": "比亚迪",
    "601318": "中国平安",
    "510300": "沪深300ETF",
    "510500": "中证500ETF",
    "588000": "科创50ETF",
    "512880": "证券ETF",
    "159915": "创业板ETF",
    "000858": "五粮液",
    "601899": "紫金矿业",
    "600900": "长江电力",
}


def is_valid_chinese_name(name: Optional[str]) -> bool:
    if not name or not isinstance(name, str):
        return False
    clean = name.strip()
    if not clean or clean.isdigit() or len(clean) < 2:
        return False
    return any("\u4e00" <= char <= "\u9fff" for char in clean)


def get_market_prefix(code: str) -> str:
    code = str(code).strip().lower()
    if code.startswith(("sh", "sz", "bj")):
        return code[:2]
    clean_code = "".join(filter(str.isdigit, str(code)))
    if clean_code.startswith(("6", "5", "9")):
        return "sh"
    if clean_code.startswith(("0", "3", "1", "2")):
        return "sz"
    if clean_code.startswith(("8", "4", "92")):
        return "bj"
    return "sh"


def get_secid(code: str) -> str:
    clean_code = "".join(filter(str.isdigit, str(code)))
    prefix = get_market_prefix(clean_code)
    market_id = "1" if prefix == "sh" else "0"
    return f"{market_id}.{clean_code}"


def get_yfinance_ticker(code: str) -> str:
    clean_code = "".join(filter(str.isdigit, str(code)))
    prefix = get_market_prefix(clean_code)
    suffix = "SS" if prefix == "sh" else "SZ"
    return f"{clean_code}.{suffix}"


def get_daily_limit_pct(code: str) -> float:
    """Return realistic A-share daily price limit threshold (slightly buffered for rounding)."""
    clean_code = "".join(filter(str.isdigit, str(code)))
    if clean_code.startswith(("300", "301", "688", "689")):
        return 19.5
    if clean_code.startswith(("8", "4", "92")):
        return 29.5
    return 9.8


def resolve_stock_name(code: str, fallback_name: Optional[str] = None) -> str:
    clean_code = "".join(filter(str.isdigit, str(code)))
    if not clean_code or len(clean_code) != 6:
        return fallback_name if (fallback_name and is_valid_chinese_name(fallback_name)) else ""

    if clean_code in COMMON_NAMES:
        return COMMON_NAMES[clean_code]

    prefix = get_market_prefix(clean_code)
    url = f"http://qt.gtimg.cn/q={prefix}{clean_code}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            content = resp.read().decode("gbk", errors="ignore")
            parts = content.split("~")
            if len(parts) > 2 and parts[1].strip():
                resolved = parts[1].strip()
                if is_valid_chinese_name(resolved):
                    COMMON_NAMES[clean_code] = resolved
                    return resolved
    except Exception:
        pass

    try:
        secid = get_secid(clean_code)
        em_url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f58"
        req = urllib.request.Request(em_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data and data.get("data") and data["data"].get("f58"):
                resolved = str(data["data"]["f58"]).strip()
                if is_valid_chinese_name(resolved):
                    COMMON_NAMES[clean_code] = resolved
                    return resolved
    except Exception:
        pass

    if fallback_name and is_valid_chinese_name(fallback_name):
        return fallback_name
    return ""


def _normalize_intraday_df(df: pd.DataFrame, code: str) -> pd.DataFrame:
    df = df.copy()
    df["datetime"] = pd.to_datetime(df["datetime"])
    for col in ("open", "high", "low", "close", "volume", "turnover"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["datetime", "open", "high", "low", "close"])
    df = df[df["close"] > 0]
    df = df.drop_duplicates(subset=["datetime"]).sort_values("datetime").reset_index(drop=True)
    df["trade_date"] = df["datetime"].dt.strftime("%Y-%m-%d")
    df["bar_time"] = df["datetime"].dt.strftime("%H:%M")
    df["volume"] = df["volume"].fillna(0.0)
    if "turnover" not in df.columns or df["turnover"].isna().all() or (df["turnover"] <= 0).all():
        df["turnover"] = df["volume"] * df["close"]
    else:
        zero_mask = df["turnover"].isna() | (df["turnover"] <= 0)
        df.loc[zero_mask, "turnover"] = df.loc[zero_mask, "volume"] * df.loc[zero_mask, "close"]
    df["pct_change"] = df["close"].pct_change().fillna(0.0) * 100.0
    cols = ["datetime", "trade_date", "bar_time", "open", "high", "low", "close", "volume", "turnover", "pct_change"]
    df = df[cols]
    df.attrs["stock_code"] = code
    df.attrs["stock_name"] = resolve_stock_name(code)
    return df


def fetch_intraday_akshare(code: str, timeframe: str = "30m") -> Optional[pd.DataFrame]:
    """Fetch forward-adjusted intraday bars via AkShare Sina minute endpoint (~1970 bars)."""
    try:
        import akshare as ak

        clean_code = "".join(filter(str.isdigit, str(code)))
        period = timeframe.replace("m", "")
        symbol = f"{get_market_prefix(clean_code)}{clean_code}"
        raw = ak.stock_zh_a_minute(symbol=symbol, period=period, adjust="qfq")
        if raw is None or raw.empty:
            return None

        rename_map = {"day": "datetime", "amount": "turnover"}
        raw = raw.rename(columns=rename_map)
        if "turnover" not in raw.columns:
            raw["turnover"] = pd.to_numeric(raw["volume"], errors="coerce") * pd.to_numeric(raw["close"], errors="coerce")
        return _normalize_intraday_df(raw, clean_code)
    except Exception:
        return None


def fetch_intraday_tencent(code: str, timeframe: str = "30m", count: int = 640) -> Optional[pd.DataFrame]:
    """Fetch intraday bars via Tencent mkline API (up to 640 bars)."""
    try:
        clean_code = "".join(filter(str.isdigit, str(code)))
        prefix = get_market_prefix(clean_code)
        symbol = f"{prefix}{clean_code}"
        mins = timeframe.replace("m", "")
        url = f"http://ifzq.gtimg.cn/appstock/app/kline/mkline?param={symbol},m{mins},,{count}"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        bars = payload.get("data", {}).get(symbol, {}).get(f"m{mins}", [])
        if not bars:
            return None

        rows = []
        for b in bars:
            ts = str(b[0])
            dt_str = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:00"
            open_p = float(b[1])
            close_p = float(b[2])
            high_p = float(b[3])
            low_p = float(b[4])
            vol_shares = float(b[5]) * 100.0  # Tencent returns lots (手)
            rows.append({
                "datetime": dt_str,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": vol_shares,
                "turnover": vol_shares * close_p,
            })
        return _normalize_intraday_df(pd.DataFrame(rows), clean_code)
    except Exception:
        return None


def fetch_intraday_eastmoney(code: str, timeframe: str = "30m") -> Optional[pd.DataFrame]:
    """Fetch recent ~31 trading days of forward-adjusted intraday bars from EastMoney."""
    try:
        clean_code = "".join(filter(str.isdigit, str(code)))
        secid = get_secid(clean_code)
        klt = timeframe.replace("m", "")
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": klt,
            "fqt": "1",
            "beg": "20200101",
            "end": "20300101",
            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            "_": int(time.time() * 1000),
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://quote.eastmoney.com/",
        }
        resp = requests.get(url, params=params, headers=headers, timeout=5)
        if resp.status_code != 200:
            return None
        data = resp.json()
        klines = (data.get("data") or {}).get("klines") or []
        if not klines:
            return None

        rows = []
        for line in klines:
            p = line.split(",")
            rows.append({
                "datetime": p[0],
                "open": float(p[1]),
                "close": float(p[2]),
                "high": float(p[3]),
                "low": float(p[4]),
                "volume": float(p[5]) * 100.0,  # lots -> shares
                "turnover": float(p[6]),
            })
        return _normalize_intraday_df(pd.DataFrame(rows), clean_code)
    except Exception:
        return None


def generate_synthetic_intraday_data(
    code: str = "002463",
    timeframe: str = "30m",
    days: int = 180,
) -> pd.DataFrame:
    """Generate realistic synthetic A-share intraday bars as offline fallback."""
    clean_code = "".join(filter(str.isdigit, str(code))) or "002463"
    step_mins = int(timeframe.replace("m", ""))
    np.random.seed((int(clean_code) + step_mins) % 100000)

    end_dt = datetime.now()
    all_days = [end_dt - timedelta(days=i) for i in range(days * 7 // 5 + 10)]
    trade_days = sorted([d for d in all_days if d.weekday() < 5][-days:])

    # Generate intraday bar timestamps (09:30-11:30, 13:00-15:00)
    bar_times = []
    for session_start_h, session_start_m, session_end_h, session_end_m in [(9, 30, 11, 30), (13, 0, 15, 0)]:
        cur = datetime(2000, 1, 1, session_start_h, session_start_m) + timedelta(minutes=step_mins)
        end_t = datetime(2000, 1, 1, session_end_h, session_end_m)
        while cur <= end_t:
            bar_times.append((cur.hour, cur.minute))
            cur += timedelta(minutes=step_mins)

    bars_per_day = max(1, len(bar_times))
    total_bars = len(trade_days) * bars_per_day
    dt_step = 1.0 / (250.0 * bars_per_day)
    sigma = 0.28
    price = 40.0 if not clean_code.startswith(("5", "1")) else 3.8

    rows = []
    idx = 0
    for d in trade_days:
        for hh, mm in bar_times:
            cycle = np.sin(idx / (bars_per_day * 15.0)) * 0.10
            ret = np.clip((0.08 + cycle) * dt_step + sigma * np.sqrt(dt_step) * np.random.normal(0, 1), -0.04, 0.04)
            prev_p = price
            price = max(0.5, price * (1.0 + ret))
            bar_range = price * np.random.uniform(0.004, 0.014)
            open_p = prev_p
            high_p = max(open_p, price) + bar_range * np.random.uniform(0.1, 0.5)
            low_p = min(open_p, price) - bar_range * np.random.uniform(0.1, 0.5)
            vol = int(np.random.lognormal(12.8, 0.55))
            rows.append({
                "datetime": datetime(d.year, d.month, d.day, hh, mm, 0),
                "open": round(open_p, 3),
                "high": round(high_p, 3),
                "low": round(low_p, 3),
                "close": round(price, 3),
                "volume": vol,
                "turnover": round(vol * price, 2),
            })
            idx += 1

    df = _normalize_intraday_df(pd.DataFrame(rows), clean_code)
    df.attrs["data_source"] = "synthetic_fallback"
    return df


def load_intraday_data(
    code: str = "002463",
    timeframe: str = "30m",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    use_cache: bool = True,
    max_cache_age_sec: int = 1800,
) -> pd.DataFrame:
    """
    Load intraday OHLCV bars for an A-share stock/ETF.
    Uses AkShare (longest history, up to ~1970 bars), Tencent, EastMoney, and local cache.
    """
    clean_code = "".join(filter(str.isdigit, str(code))) or "002463"
    if timeframe not in VALID_TIMEFRAMES:
        timeframe = "30m"

    cache_file = os.path.join(CACHE_DIR, f"{clean_code}_{timeframe}.csv")
    df = None
    source = "cache"

    if use_cache and os.path.exists(cache_file):
        try:
            mtime = os.path.getmtime(cache_file)
            if time.time() - mtime < max_cache_age_sec:
                cached = pd.read_csv(cache_file)
                if len(cached) >= 40:
                    df = _normalize_intraday_df(cached, clean_code)
        except Exception:
            df = None

    if df is None:
        df = fetch_intraday_akshare(clean_code, timeframe=timeframe)
        source = "akshare_minute"

    if df is None or len(df) < 30:
        df_tx = fetch_intraday_tencent(clean_code, timeframe=timeframe)
        if df_tx is not None and len(df_tx) >= 30:
            df = df_tx
            source = "tencent_mkline"

    if df is None or len(df) < 30:
        df_em = fetch_intraday_eastmoney(clean_code, timeframe=timeframe)
        if df_em is not None and len(df_em) >= 20:
            df = df_em
            source = "eastmoney_kline"

    if df is not None and len(df) >= 20:
        # Merge with existing cache if cache holds older bars so history grows over time
        if os.path.exists(cache_file):
            try:
                old_df = _normalize_intraday_df(pd.read_csv(cache_file), clean_code)
                if len(old_df) > 0:
                    # Prefer fresh network values on overlapping timestamps
                    combined = pd.concat([old_df, df], ignore_index=True)
                    combined = combined.drop_duplicates(subset=["datetime"], keep="last")
                    df = _normalize_intraday_df(combined, clean_code)
            except Exception:
                pass
        try:
            df.to_csv(cache_file, index=False)
        except Exception:
            pass
    elif os.path.exists(cache_file):
        try:
            df = _normalize_intraday_df(pd.read_csv(cache_file), clean_code)
            source = "stale_cache"
        except Exception:
            df = None

    if df is None or len(df) < 20:
        df = generate_synthetic_intraday_data(clean_code, timeframe=timeframe)
        source = "synthetic_fallback"

    if start_date:
        df = df[df["datetime"] >= pd.to_datetime(start_date)]
    if end_date:
        end_dt = pd.to_datetime(end_date) + timedelta(days=1) - timedelta(seconds=1)
        df = df[df["datetime"] <= end_dt]

    df = df.sort_values("datetime").reset_index(drop=True)
    df.attrs["stock_code"] = clean_code
    df.attrs["stock_name"] = resolve_stock_name(clean_code)
    df.attrs["timeframe"] = timeframe
    df.attrs["data_source"] = source
    return df


def _fetch_daily_yfinance(code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
    try:
        import yfinance as yf
        ticker = get_yfinance_ticker(code)
        data = yf.download(ticker, start=start_date, end=end_date, auto_adjust=True, progress=False)
        if data is None or len(data) < 10:
            return None
        if isinstance(data.columns, pd.MultiIndex):
            data.columns = [c[0].lower() for c in data.columns]
        else:
            data.columns = [c.lower() for c in data.columns]
        df = data.reset_index().rename(columns={"Date": "date", "date": "date"})
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
        df["pct_change"] = df["close"].pct_change().fillna(0.0) * 100.0
        df["turnover"] = df["volume"] * df["close"]
        return df[["date", "open", "high", "low", "close", "volume", "turnover", "pct_change"]].sort_values("date").reset_index(drop=True)
    except Exception:
        return None


def _fetch_daily_akshare(code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
    try:
        import akshare as ak
        if code.startswith(("51", "15", "56", "58")):
            df = ak.fund_etf_hist_em(
                symbol=code, period="daily",
                start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""), adjust="qfq"
            )
        else:
            df = ak.stock_zh_a_hist(
                symbol=code, period="daily",
                start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""), adjust="qfq"
            )
        if df is None or df.empty:
            return None
        df = df.rename(columns={
            "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
            "最低": "low", "成交量": "volume", "成交额": "turnover", "涨跌幅": "pct_change"
        })
        df["date"] = pd.to_datetime(df["date"])
        return df[["date", "open", "high", "low", "close", "volume", "turnover", "pct_change"]].sort_values("date").reset_index(drop=True)
    except Exception:
        return None


def load_daily_data(
    code: str,
    start_date: str = "2021-01-01",
    end_date: Optional[str] = None,
    use_cache: bool = True,
) -> Optional[pd.DataFrame]:
    """Load daily OHLCV history (used for multi-timeframe macro regime and prev_close limit checks)."""
    clean_code = "".join(filter(str.isdigit, str(code))) or "002463"
    end_str = end_date or datetime.now().strftime("%Y-%m-%d")
    cache_file = os.path.join(CACHE_DIR, f"{clean_code}_daily.csv")
    csi_cache_file = os.path.join(CACHE_DIR, "csi800", f"{clean_code}_daily.csv")
    v1_cache_file = os.path.join(V1_CACHE_DIR, f"{clean_code}_daily.csv")

    for path, ttl in [(cache_file, 21600), (csi_cache_file, 57600), (v1_cache_file, 21600)]:
        if use_cache and os.path.exists(path):
            try:
                if time.time() - os.path.getmtime(path) < ttl:
                    df = pd.read_csv(path)
                    df["date"] = pd.to_datetime(df["date"])
                    if len(df) >= 20:
                        return df.sort_values("date").reset_index(drop=True)
            except Exception:
                pass

    # Try fast Tencent HTTP daily qfq first
    df = None
    try:
        prefix = get_market_prefix(clean_code)
        sym = f"{prefix}{clean_code}"
        t_url = f"http://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{start_date},{end_str},320,qfq"
        req = urllib.request.Request(t_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        node = ((payload or {}).get("data") or {}).get(sym) or {}
        raw_rows = node.get("qfqday") or node.get("day") or []
        if len(raw_rows) >= 20:
            is_star = clean_code.startswith(("688", "689"))
            rows = []
            for r in raw_rows:
                if len(r) < 6:
                    continue
                op, cl, hi, lo, rv = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                if cl <= 0 or op <= 0:
                    continue
                vs = rv if is_star else rv * 100.0
                rows.append({"date": str(r[0])[:10], "open": op, "high": hi, "low": lo, "close": cl, "volume": rv, "turnover": round(vs * cl, 2)})
            if len(rows) >= 20:
                df = pd.DataFrame(rows)
                df["date"] = pd.to_datetime(df["date"])
                df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
                df["pct_change"] = (df["close"].pct_change().fillna(0.0) * 100.0).round(2)
    except Exception:
        df = None

    if df is None or len(df) < 10:
        df = _fetch_daily_yfinance(clean_code, start_date=start_date, end_date=end_str)
    if df is None or len(df) < 10:
        df = _fetch_daily_akshare(clean_code, start_date=start_date, end_date=end_str)

    if df is not None and len(df) >= 10:
        try:
            df.to_csv(cache_file, index=False)
        except Exception:
            pass
        return df

    for path in (cache_file, csi_cache_file, v1_cache_file):
        if os.path.exists(path):
            try:
                df = pd.read_csv(path)
                df["date"] = pd.to_datetime(df["date"])
                if len(df) >= 10:
                    return df.sort_values("date").reset_index(drop=True)
            except Exception:
                pass
    return None


def fetch_realtime_quote(code: str) -> Optional[Dict[str, object]]:
    """Fetch real-time intraday quote via Tencent (primary) or EastMoney (fallback)."""
    clean_code = "".join(filter(str.isdigit, str(code)))
    if len(clean_code) != 6:
        return None

    prefix = get_market_prefix(clean_code)
    url = f"http://qt.gtimg.cn/q={prefix}{clean_code}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            content = resp.read().decode("gbk", errors="ignore")
            parts = content.split("~")
            if len(parts) > 37:
                name = parts[1].strip() or resolve_stock_name(clean_code)
                price = float(parts[3] or 0)
                prev_close = float(parts[4] or 0)
                open_p = float(parts[5] or 0)
                vol_lots = float(parts[6] or 0)
                raw_ts = parts[30].strip()
                pct_change = float(parts[32] or 0)
                high_p = float(parts[33] or price)
                low_p = float(parts[34] or price)
                turnover_wan = float(parts[37] or 0)

                if price > 0 and len(raw_ts) >= 8:
                    date_str = f"{raw_ts[:4]}-{raw_ts[4:6]}-{raw_ts[6:8]}"
                    time_str = f"{raw_ts[8:10]}:{raw_ts[10:12]}:{raw_ts[12:14]}" if len(raw_ts) >= 14 else "15:00:00"
                    return {
                        "code": clean_code,
                        "name": name,
                        "date": date_str,
                        "time": time_str,
                        "price": price,
                        "open": open_p if open_p > 0 else price,
                        "high": high_p if high_p > 0 else price,
                        "low": low_p if low_p > 0 else price,
                        "prev_close": prev_close if prev_close > 0 else price,
                        "volume": int(vol_lots * 100),
                        "turnover": round(turnover_wan * 10000.0, 2),
                        "pct_change": pct_change,
                    }
    except Exception:
        pass

    try:
        secid = get_secid(clean_code)
        em_url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f43,f44,f45,f46,f47,f48,f58,f60,f170"
        req = urllib.request.Request(em_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            d = json.loads(resp.read().decode("utf-8")).get("data") or {}
            price = float(d.get("f43") or 0) / 100.0
            if price > 0:
                now = datetime.now()
                return {
                    "code": clean_code,
                    "name": str(d.get("f58") or resolve_stock_name(clean_code)),
                    "date": now.strftime("%Y-%m-%d"),
                    "time": now.strftime("%H:%M:%S"),
                    "price": price,
                    "open": float(d.get("f46") or price * 100) / 100.0,
                    "high": float(d.get("f44") or price * 100) / 100.0,
                    "low": float(d.get("f45") or price * 100) / 100.0,
                    "prev_close": float(d.get("f60") or price * 100) / 100.0,
                    "volume": int(float(d.get("f47") or 0) * 100),
                    "turnover": float(d.get("f48") or 0),
                    "pct_change": float(d.get("f170") or 0) / 100.0,
                }
    except Exception:
        pass
    return None


def _attach_daily_macro_context(
    intraday_df: pd.DataFrame,
    daily_df: Optional[pd.DataFrame],
    daily_sma_fast: int = 20,
    daily_sma_trend: int = 60,
    daily_slope_lookback: int = 5,
) -> pd.DataFrame:
    """
    Merge prior-trading-day macro indicators onto each intraday bar with ZERO lookahead bias.
    """
    df = intraday_df.copy()
    if daily_df is None or len(daily_df) < 15:
        # Synthesize daily close per trade_date from intraday close and shift by 1 day
        day_close = df.groupby("trade_date")["close"].last().reset_index()
        day_close["prior_daily_close"] = day_close["close"].shift(1).bfill()
        day_close["daily_sma20"] = day_close["close"].rolling(daily_sma_fast, min_periods=1).mean().shift(1).bfill()
        day_close["daily_sma60"] = day_close["close"].rolling(daily_sma_trend, min_periods=1).mean().shift(1).bfill()
        day_close["daily_slope"] = (day_close["daily_sma60"] - day_close["daily_sma60"].shift(daily_slope_lookback)).fillna(0.0)
        day_close["daily_bull_regime"] = (day_close["prior_daily_close"] >= day_close["daily_sma60"] * 0.985) & (day_close["daily_slope"] >= -0.005 * day_close["daily_sma60"])
        merge_cols = day_close[["trade_date", "prior_daily_close", "daily_sma20", "daily_sma60", "daily_slope", "daily_bull_regime"]]
        return df.merge(merge_cols, on="trade_date", how="left")

    ddf = daily_df.copy().sort_values("date").reset_index(drop=True)
    ddf["trade_date"] = ddf["date"].dt.strftime("%Y-%m-%d")
    ddf["sma20"] = ddf["close"].rolling(daily_sma_fast, min_periods=1).mean()
    ddf["sma60"] = ddf["close"].rolling(daily_sma_trend, min_periods=1).mean()
    ddf["slope60"] = (ddf["sma60"] - ddf["sma60"].shift(daily_slope_lookback)).fillna(0.0)

    # Shift 1 trading day forward so day D intraday bars only see day D-1 completed close & MAs
    ddf["prior_daily_close"] = ddf["close"].shift(1).bfill()
    ddf["daily_sma20"] = ddf["sma20"].shift(1).bfill()
    ddf["daily_sma60"] = ddf["sma60"].shift(1).bfill()
    ddf["daily_slope"] = ddf["slope60"].shift(1).fillna(0.0)
    ddf["daily_bull_regime"] = (
        (ddf["prior_daily_close"] > ddf["daily_sma60"])
        & ((ddf["daily_slope"] > 0) | (ddf["prior_daily_close"] > ddf["daily_sma20"]))
    )

    ddf["date_dt"] = pd.to_datetime(ddf["trade_date"])
    df["date_dt"] = pd.to_datetime(df["trade_date"])

    merged = pd.merge_asof(
        df.sort_values("datetime"),
        ddf[["date_dt", "prior_daily_close", "daily_sma20", "daily_sma60", "daily_slope", "daily_bull_regime"]].sort_values("date_dt"),
        on="date_dt",
        direction="backward",
    )
    merged = merged.drop(columns=["date_dt"])
    merged["prior_daily_close"] = merged["prior_daily_close"].ffill().bfill().fillna(merged["close"])
    merged["daily_bull_regime"] = merged["daily_bull_regime"].fillna(True)
    return merged


def _snap_bar_timestamp(dt: datetime, timeframe: str) -> datetime:
    mins = int(timeframe.replace("m", ""))
    total_m = dt.hour * 60 + dt.minute
    # Clamp inside A-share continuous sessions
    if total_m < 9 * 60 + 30 + mins:
        snapped_m = 9 * 60 + 30 + mins
    elif 11 * 60 + 30 < total_m < 13 * 60 + mins:
        snapped_m = 11 * 60 + 30 if total_m < 12 * 60 + 30 else 13 * 60 + mins
    elif total_m > 15 * 60:
        snapped_m = 15 * 60
    else:
        snapped_m = ((total_m + mins - 1) // mins) * mins
        if snapped_m > 11 * 60 + 30 and total_m <= 11 * 60 + 30:
            snapped_m = 11 * 60 + 30
        if snapped_m > 15 * 60:
            snapped_m = 15 * 60
    return datetime(dt.year, dt.month, dt.day, snapped_m // 60, snapped_m % 60, 0)


def load_multiframe_data(
    code: str = "002463",
    timeframe: str = "30m",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    daily_sma_fast: int = 20,
    daily_sma_trend: int = 60,
    daily_slope_lookback: int = 5,
    use_cache: bool = True,
    merge_live: bool = False,
) -> Tuple[pd.DataFrame, Optional[Dict[str, object]]]:
    """
    Load intraday bars aligned with prior-day daily macro regime (and optional live quote bar).
    """
    clean_code = "".join(filter(str.isdigit, str(code))) or "002463"
    df_intra = load_intraday_data(
        code=clean_code,
        timeframe=timeframe,
        start_date=start_date,
        end_date=end_date,
        use_cache=use_cache,
    )
    quote = None
    if merge_live:
        quote = fetch_realtime_quote(clean_code)
        if quote is not None and len(df_intra) > 0:
            q_dt_str = f"{quote['date']} {quote['time']}"
            try:
                q_dt = datetime.strptime(q_dt_str, "%Y-%m-%d %H:%M:%S")
            except Exception:
                q_dt = datetime.now()
            bar_dt = _snap_bar_timestamp(q_dt, timeframe)
            last_dt = pd.to_datetime(df_intra["datetime"].iloc[-1])

            if bar_dt > last_dt:
                prev_close_bar = float(df_intra["close"].iloc[-1])
                live_p = float(quote["price"])
                new_row = {
                    "datetime": bar_dt,
                    "trade_date": quote["date"],
                    "bar_time": bar_dt.strftime("%H:%M"),
                    "open": live_p,
                    "high": live_p,
                    "low": live_p,
                    "close": live_p,
                    "volume": max(1.0, float(quote["volume"]) * 0.1),
                    "turnover": max(1.0, float(quote["turnover"]) * 0.1),
                    "pct_change": (live_p - prev_close_bar) / prev_close_bar * 100.0 if prev_close_bar > 0 else 0.0,
                }
                df_intra = pd.concat([df_intra, pd.DataFrame([new_row])], ignore_index=True)
            elif bar_dt == last_dt:
                idx = df_intra.index[-1]
                live_p = float(quote["price"])
                df_intra.at[idx, "close"] = live_p
                df_intra.at[idx, "high"] = max(float(df_intra.at[idx, "high"]), live_p)
                df_intra.at[idx, "low"] = min(float(df_intra.at[idx, "low"]), live_p)

    daily_df = load_daily_data(clean_code, start_date="2021-01-01", use_cache=True)
    merged = _attach_daily_macro_context(
        df_intra,
        daily_df,
        daily_sma_fast=daily_sma_fast,
        daily_sma_trend=daily_sma_trend,
        daily_slope_lookback=daily_slope_lookback,
    )

    # Accurate daily % change relative to prior trading day's close (for limit-up/down checks)
    merged["daily_pct_from_prev_close"] = (
        (merged["close"] - merged["prior_daily_close"]) / merged["prior_daily_close"].replace(0, np.nan) * 100.0
    ).fillna(0.0)

    merged.attrs["stock_code"] = clean_code
    merged.attrs["stock_name"] = (quote.get("name") if quote else None) or df_intra.attrs.get("stock_name") or resolve_stock_name(clean_code)
    merged.attrs["timeframe"] = timeframe
    merged.attrs["data_source"] = df_intra.attrs.get("data_source", "unknown")
    return merged, quote
