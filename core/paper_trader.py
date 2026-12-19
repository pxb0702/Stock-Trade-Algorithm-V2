"""
Live Paper Trading & Middle-Frequency Monitoring Engine (V2)
- Allocates RMB 100,000 per stock across the watchlist (9 stocks = RMB 900,000 total).
- Evaluates 30m / 60m intraday bars + prior-day daily macro regime + live real-time quote.
- Honors A-share T+1 settlement, 100-share lot sizing, limit-up/down locks, commission, stamp duty.
- Supports live intraday T+0 (底仓做T) on T+1-unlocked base shares.
- Runs on a configurable 30-minute middle-frequency cadence during A-share trading hours
  and dispatches a daily closing table report after 15:05 via WeChat.
"""

import os
import sys
import json
import time
import ctypes
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional

from config import TradingConfigV2
from core.data_feed import load_multiframe_data, fetch_realtime_quote, resolve_stock_name
from core.indicators import add_all_indicators
from core.strategy import MiddleFrequencyMultiFactorStrategy
from core.engine import BacktestEngineV2
from core.watchlist import load_watchlist
from core.notifier import send_wechat_message
from core.csi800_selector import select_top_candidates

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
PORTFOLIO_FILE = os.path.join(DATA_DIR, "paper_portfolio.json")
LATEST_REPORT_MD = os.path.join(DATA_DIR, "daily_closing_report_latest.md")

INITIAL_CASH_PER_STOCK = 100_000.0
CSI800_SLOT_COUNT = 9
DEFAULT_START_TRADING_DATE = "2026-12-21"
DEFAULT_SCAN_INTERVAL_SEC = 3600  # 60 minutes middle-frequency cadence
BAR_CLOSE_SLOTS_60M = [
    (10 * 60 + 25, "10:25"),
    (11 * 60 + 25, "11:25"),
    (13 * 60 + 55, "13:55"),
    (14 * 60 + 55, "14:55"),
]


def _add_trading_days(date_str: str, n_days: int) -> str:
    """Advance YYYY-MM-DD by N Mon-Fri trading days for stop-loss cooldown."""
    if not date_str or n_days <= 0:
        return ""
    try:
        dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
    except Exception:
        return ""
    added = 0
    while added < n_days:
        dt += timedelta(days=1)
        if dt.weekday() < 5:
            added += 1
    return dt.strftime("%Y-%m-%d")


def _default_account(code: str, name: str, initial_cash: float = INITIAL_CASH_PER_STOCK, slot_id: int = 0) -> Dict[str, Any]:
    return {
        "code": code,
        "name": name,
        "slot_id": slot_id,
        "initial_cash": initial_cash,
        "cash": initial_cash,
        "shares_held": 0,
        "shares_available": 0,
        "shares_frozen": 0,
        "entry_price": 0.0,
        "entry_time": "",
        "entry_date": "",
        "highest_price_seen": 0.0,
        "last_price": 0.0,
        "prev_close": 0.0,
        "pct_change": 0.0,
        "quote_time": "",
        "quote_date": "",
        "last_settlement_date": "",
        "realized_pnl": 0.0,
        "t0_realized_pnl": 0.0,
        "total_fees": 0.0,
        "signal_status": "待扫描",
        "is_bull_regime": False,
        "alpha_score": 0.0,
        "vwap": 0.0,
        "vwap_dev_pct": 0.0,
        "trailing_stop_price": 0.0,
        "ema_fast": 0.0,
        "ema_slow": 0.0,
        "rsi": 0.0,
        "macd_hist": 0.0,
        # Intraday T+0 state & cooldown
        "t0_leg": None,
        "t0_ref_price": 0.0,
        "t0_qty": 0,
        "t0_open_fees": 0.0,
        "t0_done_date": "",
        "cooldown_until_date": "",
        "selection_reason": "",
        "selection_score": 0.0,
        "selection_tier": 0,
        "selected_date": "",
    }


def _is_a_share_trading_window(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)


def _is_after_market_close(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    return (now.hour * 60 + now.minute) >= (15 * 60 + 5)


class PaperTradingManagerV2:
    """Manages persistent 9-stock middle-frequency simulated trading & WeChat reporting."""

    def __init__(self):
        self._lock = threading.Lock()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def _default_portfolio(self, use_csi800: bool = True) -> Dict[str, Any]:
        strategy_params = {
            "timeframe": "60m",
            "scan_interval_sec": DEFAULT_SCAN_INTERVAL_SEC,
            "take_profit_pct": 0.25,
            "stop_loss_pct": 0.055,
            "atr_multiplier": 3.2,
            "trailing_activate_pct": 0.06,
            "max_position_pct": 0.85,
            "entry_score_threshold": 55.0,
            "loss_cooldown_days": 2,
            "avoid_open_minutes": 20,
            "enable_daily_regime": True,
            "enable_oversold_swing": False,
            "enable_t0": True,
        }
        accounts: Dict[str, Dict[str, Any]] = {}
        selection_history: List[Dict[str, Any]] = []
        last_stats: Dict[str, Any] = {}

        if use_csi800:
            cfg = self._build_config({"strategy_params": strategy_params, "initial_cash_per_stock": INITIAL_CASH_PER_STOCK})
            res = select_top_candidates(cfg, top_n=CSI800_SLOT_COUNT, min_slot_cash=INITIAL_CASH_PER_STOCK)
            last_stats = res.get("stats", {})
            sel_date = last_stats.get("market_date") or datetime.now().strftime("%Y-%m-%d")
            for idx, item in enumerate(res.get("selected", []), start=1):
                acc = _default_account(item["code"], item["name"], INITIAL_CASH_PER_STOCK, slot_id=idx)
                acc["last_price"] = item["price"]
                acc["prev_close"] = item["prev_close"]
                acc["pct_change"] = item["pct_change"]
                acc["quote_date"] = item["quote_date"]
                acc["quote_time"] = item["quote_time"]
                acc["is_bull_regime"] = item["is_bull_regime"]
                acc["alpha_score"] = item["alpha_score"]
                acc["vwap"] = item["vwap"]
                acc["vwap_dev_pct"] = item["vwap_dev_pct"]
                acc["ema_fast"] = item["ema_fast"]
                acc["ema_slow"] = item["ema_slow"]
                acc["rsi"] = item["rsi"]
                acc["macd_hist"] = item["macd_hist"]
                acc["signal_status"] = f"待下周开盘 ({item['signal_type']} · Score {item['alpha_score']:.0f})"
                acc["selection_reason"] = item["selection_reason"]
                acc["selection_score"] = item["score"]
                acc["selection_tier"] = item["tier"]
                acc["selected_date"] = sel_date
                for bk in ("bt_return_pct", "bt_benchmark_pct", "bt_win_rate_pct", "bt_profit_factor", "bt_trades", "bt_max_dd_pct", "bt_window", "fit_passed", "fit_tier"):
                    if bk in item:
                        acc[bk] = item[bk]
                accounts[item["code"]] = acc
                selection_history.append({
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "slot_id": idx,
                    "old_code": "",
                    "new_code": item["code"],
                    "new_name": item["name"],
                    "cash_carried": INITIAL_CASH_PER_STOCK,
                    "score": item["score"],
                    "reason": item["selection_reason"],
                })
        else:
            watchlist = load_watchlist()
            for idx, item in enumerate(watchlist, start=1):
                code = item["code"]
                name = item.get("name") or resolve_stock_name(code)
                accounts[code] = _default_account(code, name, INITIAL_CASH_PER_STOCK, slot_id=idx)

        return {
            "version": "2.1-csi800",
            "selection_mode": "csi800_auto" if use_csi800 else "manual_watchlist",
            "universe": "csi800" if use_csi800 else "watchlist",
            "slot_count": CSI800_SLOT_COUNT,
            "start_trading_date": DEFAULT_START_TRADING_DATE,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "initial_cash_per_stock": INITIAL_CASH_PER_STOCK,
            "strategy_params": strategy_params,
            "accounts": accounts,
            "trades": [],
            "daily_reports": [],
            "selection_history": selection_history[:200],
            "last_universe_stats": last_stats,
            "last_reselect_date": "",
            "cooldowns": {},
            "archived_realized_pnl": 0.0,
            "archived_t0_pnl": 0.0,
            "archived_fees": 0.0,
            "last_scan_time": "",
            "last_scan_epoch": 0.0,
            "last_scan_slot": "",
            "last_daily_report_date": "",
        }

    def load_portfolio(self) -> Dict[str, Any]:
        os.makedirs(DATA_DIR, exist_ok=True)
        portfolio = None
        if os.path.exists(PORTFOLIO_FILE):
            try:
                with open(PORTFOLIO_FILE, "r", encoding="utf-8") as f:
                    portfolio = json.load(f)
            except Exception as e:
                print(f"[PaperTraderV2] Error reading {PORTFOLIO_FILE}: {e}")

        if not isinstance(portfolio, dict) or "accounts" not in portfolio:
            portfolio = self._default_portfolio(use_csi800=True)
            self.save_portfolio(portfolio)
            return portfolio

        if portfolio.get("selection_mode") == "csi800_auto":
            changed = False
            for idx, acc in enumerate(portfolio["accounts"].values(), start=1):
                for k, v in (("slot_id", idx), ("cooldown_until_date", ""), ("selection_reason", ""), ("selection_score", 0.0), ("selection_tier", 0), ("selected_date", "")):
                    if k not in acc:
                        acc[k] = v
                        changed = True
            for k, v in (("cooldowns", {}), ("archived_realized_pnl", 0.0), ("archived_t0_pnl", 0.0), ("archived_fees", 0.0), ("selection_history", []), ("last_universe_stats", {}), ("last_reselect_date", ""), ("start_trading_date", DEFAULT_START_TRADING_DATE), ("universe", "csi800"), ("slot_count", CSI800_SLOT_COUNT)):
                if k not in portfolio:
                    portfolio[k] = v
                    changed = True
            if changed:
                self.save_portfolio(portfolio)
            return portfolio

        watchlist = load_watchlist()
        watch_map = {item["code"]: item.get("name") or resolve_stock_name(item["code"]) for item in watchlist}
        changed = False
        for code, name in watch_map.items():
            if code not in portfolio["accounts"]:
                portfolio["accounts"][code] = _default_account(code, name, INITIAL_CASH_PER_STOCK)
                changed = True
            elif portfolio["accounts"][code].get("name") != name:
                portfolio["accounts"][code]["name"] = name
                changed = True

        for code in list(portfolio["accounts"].keys()):
            if code not in watch_map and portfolio["accounts"][code].get("shares_held", 0) == 0:
                del portfolio["accounts"][code]
                changed = True

        # Migrate legacy 30m paper portfolio params to 60m & risk-guard defaults
        params = portfolio.setdefault("strategy_params", {})
        if params.get("timeframe") == "30m":
            params["timeframe"] = "60m"
            params["scan_interval_sec"] = DEFAULT_SCAN_INTERVAL_SEC
            changed = True
        for k, v in (("loss_cooldown_days", 2), ("avoid_open_minutes", 20)):
            if k not in params:
                params[k] = v
                changed = True
        for acc in portfolio["accounts"].values():
            if "cooldown_until_date" not in acc:
                acc["cooldown_until_date"] = ""
                changed = True

        if changed:
            self.save_portfolio(portfolio)
        return portfolio

    def save_portfolio(self, portfolio: Dict[str, Any]) -> None:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(PORTFOLIO_FILE, "w", encoding="utf-8") as f:
            json.dump(portfolio, f, ensure_ascii=False, indent=2)

    def reset_portfolio(self) -> Dict[str, Any]:
        with self._lock:
            portfolio = self._default_portfolio()
            self.save_portfolio(portfolio)
            return self._build_summary(portfolio)

    def _build_config(self, portfolio: Dict[str, Any]) -> TradingConfigV2:
        p = portfolio.get("strategy_params", {})
        return TradingConfigV2(
            initial_cash=float(portfolio.get("initial_cash_per_stock", INITIAL_CASH_PER_STOCK)),
            timeframe=str(p.get("timeframe", "60m")),
            take_profit_pct=float(p.get("take_profit_pct", 0.25)),
            stop_loss_pct=float(p.get("stop_loss_pct", 0.055)),
            atr_multiplier=float(p.get("atr_multiplier", 3.2)),
            trailing_activate_pct=float(p.get("trailing_activate_pct", 0.06)),
            max_position_pct=float(p.get("max_position_pct", 0.85)),
            entry_score_threshold=float(p.get("entry_score_threshold", 55.0)),
            loss_cooldown_days=int(p.get("loss_cooldown_days", 2)),
            avoid_open_minutes=int(p.get("avoid_open_minutes", 20)),
            enable_daily_regime=bool(p.get("enable_daily_regime", True)),
            enable_oversold_swing=bool(p.get("enable_oversold_swing", False)),
            enable_t0=bool(p.get("enable_t0", True)),
        )

    def _build_summary(self, portfolio: Dict[str, Any]) -> Dict[str, Any]:
        rows = []
        total_initial = 0.0
        total_cash = 0.0
        total_mv = 0.0
        total_realized = 0.0
        total_t0_pnl = 0.0
        total_fees = 0.0

        for code, acc in portfolio["accounts"].items():
            last_p = float(acc.get("last_price") or acc.get("entry_price") or 0.0)
            shares = int(acc.get("shares_held", 0))
            avail = int(acc.get("shares_available", 0))
            frozen = int(acc.get("shares_frozen", 0))
            cash = float(acc.get("cash", 0.0))
            init_c = float(acc.get("initial_cash", INITIAL_CASH_PER_STOCK))
            mv = shares * last_p
            eq = cash + mv
            pnl = eq - init_c
            ret_pct = (pnl / init_c) * 100.0 if init_c > 0 else 0.0
            entry_p = float(acc.get("entry_price", 0.0))
            pos_pnl = (last_p - entry_p) * shares if (shares > 0 and entry_p > 0) else 0.0
            pos_ret_pct = ((last_p - entry_p) / entry_p) * 100.0 if (shares > 0 and entry_p > 0) else 0.0

            total_initial += init_c
            total_cash += cash
            total_mv += mv
            total_realized += float(acc.get("realized_pnl", 0.0))
            total_t0_pnl += float(acc.get("t0_realized_pnl", 0.0))
            total_fees += float(acc.get("total_fees", 0.0))

            rows.append({
                "code": code,
                "name": acc.get("name", code),
                "initial_cash": round(init_c, 2),
                "cash": round(cash, 2),
                "shares_held": shares,
                "shares_available": avail,
                "shares_frozen": frozen,
                "entry_price": round(entry_p, 3),
                "entry_date": acc.get("entry_date", ""),
                "last_price": round(last_p, 3),
                "pct_change": round(float(acc.get("pct_change", 0.0)), 2),
                "market_value": round(mv, 2),
                "total_equity": round(eq, 2),
                "total_pnl": round(pnl, 2),
                "total_return_pct": round(ret_pct, 2),
                "position_pnl": round(pos_pnl, 2),
                "position_return_pct": round(pos_ret_pct, 2),
                "realized_pnl": round(float(acc.get("realized_pnl", 0.0)), 2),
                "t0_realized_pnl": round(float(acc.get("t0_realized_pnl", 0.0)), 2),
                "total_fees": round(float(acc.get("total_fees", 0.0)), 2),
                "signal_status": acc.get("signal_status", "待扫描"),
                "is_bull_regime": bool(acc.get("is_bull_regime", False)),
                "alpha_score": round(float(acc.get("alpha_score", 0.0)), 1),
                "vwap": round(float(acc.get("vwap", 0.0)), 3),
                "vwap_dev_pct": round(float(acc.get("vwap_dev_pct", 0.0)), 2),
                "trailing_stop_price": round(float(acc.get("trailing_stop_price", 0.0)), 3),
                "quote_date": acc.get("quote_date", ""),
                "quote_time": acc.get("quote_time", ""),
                "rsi": round(float(acc.get("rsi", 0.0)), 1),
                "macd_hist": round(float(acc.get("macd_hist", 0.0)), 4),
                "t0_leg": acc.get("t0_leg"),
                "slot_id": int(acc.get("slot_id", 0)),
                "selection_reason": acc.get("selection_reason", ""),
                "selection_score": round(float(acc.get("selection_score", 0.0)), 1),
                "selected_date": acc.get("selected_date", ""),
                "bt_return_pct": round(float(acc.get("bt_return_pct", 0.0)), 2),
                "bt_benchmark_pct": round(float(acc.get("bt_benchmark_pct", 0.0)), 2),
                "bt_win_rate_pct": round(float(acc.get("bt_win_rate_pct", 0.0)), 2),
                "bt_profit_factor": round(float(acc.get("bt_profit_factor", 0.0)), 2),
                "bt_trades": int(acc.get("bt_trades", 0)),
                "bt_max_dd_pct": round(float(acc.get("bt_max_dd_pct", 0.0)), 2),
                "bt_window": acc.get("bt_window", ""),
                "fit_passed": bool(acc.get("fit_passed", False)),
                "fit_tier": int(acc.get("fit_tier", 0)),
            })

        total_equity = total_cash + total_mv
        total_pnl = total_equity - total_initial
        total_ret_pct = (total_pnl / total_initial) * 100.0 if total_initial > 0 else 0.0
        total_realized += float(portfolio.get("archived_realized_pnl", 0.0))
        total_t0_pnl += float(portfolio.get("archived_t0_pnl", 0.0))
        total_fees += float(portfolio.get("archived_fees", 0.0))

        return {
            "selection_mode": portfolio.get("selection_mode", "manual_watchlist"),
            "universe": portfolio.get("universe", "watchlist"),
            "slot_count": portfolio.get("slot_count", len(rows)),
            "start_trading_date": portfolio.get("start_trading_date", ""),
            "last_reselect_date": portfolio.get("last_reselect_date", ""),
            "last_universe_stats": portfolio.get("last_universe_stats", {}),
            "selection_history": portfolio.get("selection_history", [])[:50],
            "summary": {
                "stock_count": len(rows),
                "total_initial": round(total_initial, 2),
                "total_cash": round(total_cash, 2),
                "total_market_value": round(total_mv, 2),
                "total_equity": round(total_equity, 2),
                "total_pnl": round(total_pnl, 2),
                "total_return_pct": round(total_ret_pct, 2),
                "total_realized_pnl": round(total_realized, 2),
                "total_t0_pnl": round(total_t0_pnl, 2),
                "total_fees": round(total_fees, 2),
                "last_scan_time": portfolio.get("last_scan_time", ""),
                "last_daily_report_date": portfolio.get("last_daily_report_date", ""),
                "timeframe": portfolio.get("strategy_params", {}).get("timeframe", "60m"),
                "scheduler_running": bool(self._scheduler_thread and self._scheduler_thread.is_alive()),
            },
            "accounts": sorted(rows, key=lambda r: (int(r.get("slot_id", 99)), r["code"])),
            "trades": portfolio.get("trades", [])[:100],
            "daily_reports": portfolio.get("daily_reports", [])[:30],
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            portfolio = self.load_portfolio()
            return self._build_summary(portfolio)

    def _settle_t_plus_one(self, acc: Dict[str, Any], market_date: str) -> None:
        if not market_date:
            return
        last_settle = acc.get("last_settlement_date", "")
        if last_settle != market_date:
            if acc.get("shares_frozen", 0) > 0:
                acc["shares_available"] = int(acc.get("shares_available", 0)) + int(acc.get("shares_frozen", 0))
                acc["shares_frozen"] = 0
            acc["last_settlement_date"] = market_date
            acc["t0_leg"] = None
            acc["t0_ref_price"] = 0.0
            acc["t0_qty"] = 0
            acc["t0_open_fees"] = 0.0

    def _notify_trade(self, ev: Dict[str, Any]) -> None:
        action = ev["action"]
        emoji = "🔴 买入" if "BUY" in action else "🟢 卖出"
        tf_label = ev.get("timeframe", "60m")
        title = f"{emoji} {ev['name']}({ev['code']}) ¥{ev['price']:.2f}"
        md = (
            f"### {emoji}成交播报（{tf_label} 突破做T模拟盘）\n\n"
            f"- **标的**: {ev['name']} (`{ev['code']}`)\n"
            f"- **信号周期**: `{tf_label}`\n"
            f"- **操作类型**: `{ev['trade_type']}` | **{ev['reason']}**\n"
            f"- **成交时间**: `{ev['timestamp']}`\n"
            f"- **成交价格**: `¥{ev['price']:.3f}`\n"
            f"- **成交数量**: `{ev['shares']} 股`\n"
            f"- **成交金额**: `¥{ev['amount']:,.2f}`\n"
            f"- **手续费**: `¥{ev['fees']:.2f}`\n"
            f"- **Alpha 评分**: `{ev.get('alpha_score', 0):.1f}/100`\n"
        )
        if "SELL" in action:
            md += (
                f"- **本次净盈亏**: `{'+' if ev['net_pnl'] >= 0 else ''}¥{ev['net_pnl']:,.2f} ({ev['return_pct']:+.2f}%)`\n"
            )
        else:
            md += "- **T+1 锁定**: 本次买入股份今日冻结，次一交易日开盘解锁可卖\n"
        md += f"- **当前可用现金**: `¥{ev['cash_after']:,.2f}`\n"
        send_wechat_message(title, md, event_type=action)

    def _evaluate_single_stock(
        self,
        acc: Dict[str, Any],
        config: TradingConfigV2,
        strategy: MiddleFrequencyMultiFactorStrategy,
        engine: BacktestEngineV2,
        allow_trade: bool,
        trade_events: List[Dict[str, Any]],
    ) -> None:
        code = acc["code"]
        df, quote = load_multiframe_data(
            code=code,
            timeframe=config.timeframe,
            daily_sma_fast=config.daily_sma_fast,
            daily_sma_trend=config.daily_sma_trend,
            daily_slope_lookback=config.daily_slope_lookback,
            use_cache=True,
            merge_live=True,
        )
        if df is None or len(df) < 30:
            acc["signal_status"] = "数据不足"
            return

        df_ind = add_all_indicators(
            df,
            fast_ema=config.fast_ema,
            slow_ema=config.slow_ema,
            trend_ema=config.trend_ema,
            macd_fast=config.macd_fast,
            macd_slow=config.macd_slow,
            macd_signal=config.macd_signal,
            atr_period=config.atr_period,
            rsi_period=config.rsi_period,
            rsi_fast_period=config.rsi_fast_period,
            bb_period=config.bb_period,
            bb_std=config.bb_std,
            cmf_period=config.cmf_period,
            vol_ma_period=config.vol_ma_period,
        )
        strategy.stock_code = code
        df_sig = strategy.generate_signals(df_ind)
        last = df_sig.iloc[-1]

        market_date = quote["date"] if quote else str(last.get("trade_date", ""))
        quote_time = quote["time"] if quote else str(last.get("bar_time", "15:00"))
        live_price = float(quote["price"]) if quote else float(last["close"])
        prev_close = float(quote["prev_close"]) if quote else float(last.get("prior_daily_close", live_price))
        pct_change = float(quote["pct_change"]) if quote else float(last.get("daily_pct_from_prev_close", 0.0))

        self._settle_t_plus_one(acc, market_date)

        acc["last_price"] = round(live_price, 3)
        acc["prev_close"] = round(prev_close, 3)
        acc["pct_change"] = round(pct_change, 2)
        acc["quote_date"] = market_date
        acc["quote_time"] = quote_time
        acc["is_bull_regime"] = bool(last.get("is_bull_regime", False))
        acc["alpha_score"] = round(float(last.get("alpha_score", 0.0)), 1)
        acc["vwap"] = round(float(last.get("vwap", live_price)), 3)
        acc["vwap_dev_pct"] = round(float(last.get("vwap_dev_pct", 0.0)), 2)
        acc["ema_fast"] = round(float(last.get("ema_fast", live_price)), 3)
        acc["ema_slow"] = round(float(last.get("ema_slow", live_price)), 3)
        acc["rsi"] = round(float(last.get("rsi", 50.0)), 2)
        acc["macd_hist"] = round(float(last.get("macd_hist", 0.0)), 4)

        atr_val = float(last.get("atr", live_price * 0.015))
        ema_fast = float(last.get("ema_fast", live_price))
        ema_slow = float(last.get("ema_slow", live_price))
        vwap_val = float(last.get("vwap", live_price))
        is_limit_up = bool(last.get("is_limit_up", False))
        is_limit_down = bool(last.get("is_limit_down", False))

        shares_held = int(acc.get("shares_held", 0))
        shares_avail = int(acc.get("shares_available", 0))
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rp = engine._effective_risk_params(code)

        # --- Case 1: Holding Position -> Check Exits & T+0 ---
        if shares_held > 0:
            acc["highest_price_seen"] = max(float(acc.get("highest_price_seen", live_price)), live_price)
            entry_p = float(acc.get("entry_price", live_price))
            highest_p = float(acc["highest_price_seen"])
            if (highest_p - entry_p) / max(entry_p, 1e-6) >= rp["trailing_activate_pct"]:
                acc["trailing_stop_price"] = round(max(entry_p * 1.015, highest_p - atr_val * rp["atr_multiplier"]), 3)
            else:
                acc["trailing_stop_price"] = round(entry_p * (1.0 - rp["stop_loss_pct"]), 3)

            if shares_avail > 0 and acc.get("entry_date") != market_date and not is_limit_down:
                exit_decision = engine.evaluate_exit_rule(
                    entry_price=entry_p,
                    highest_price_seen=highest_p,
                    high_p=live_price,
                    low_p=live_price,
                    close_p=live_price,
                    atr_val=atr_val,
                    ema_fast=ema_fast,
                    ema_slow=ema_slow,
                    vwap_val=vwap_val,
                    holding_bars=10,
                    stock_code=code,
                    is_live=True,
                )
                if exit_decision is not None:
                    if allow_trade:
                        exec_p = exit_decision["exit_price"]
                        gross = shares_avail * exec_p
                        fees = engine.calculate_sell_fees(gross)
                        net_proceeds = gross - fees
                        net_pnl = (exec_p - entry_p) * shares_avail - fees
                        ret_pct = (net_pnl / (shares_avail * entry_p)) * 100.0 if entry_p > 0 else 0.0

                        acc["cash"] = round(float(acc["cash"]) + net_proceeds, 2)
                        acc["realized_pnl"] = round(float(acc.get("realized_pnl", 0.0)) + net_pnl, 2)
                        acc["total_fees"] = round(float(acc.get("total_fees", 0.0)) + fees, 2)
                        acc["shares_held"] -= shares_avail
                        acc["shares_available"] = 0
                        if acc["shares_held"] <= 0:
                            acc["shares_held"] = 0
                            acc["entry_price"] = 0.0
                            acc["entry_date"] = ""
                            acc["entry_time"] = ""
                            acc["highest_price_seen"] = 0.0
                            acc["trailing_stop_price"] = 0.0
                        acc["t0_leg"] = None
                        if net_pnl < 0 and config.loss_cooldown_days > 0:
                            acc["cooldown_until_date"] = _add_trading_days(market_date, config.loss_cooldown_days)
                        acc["signal_status"] = f"触发卖出: {exit_decision['exit_reason']}"

                        ev = {
                            "timestamp": now_ts,
                            "code": code,
                            "name": acc["name"],
                            "action": "SELL",
                            "trade_type": "SWING",
                            "timeframe": config.timeframe,
                            "price": round(exec_p, 3),
                            "shares": shares_avail,
                            "amount": round(gross, 2),
                            "fees": round(fees, 2),
                            "net_pnl": round(net_pnl, 2),
                            "return_pct": round(ret_pct, 2),
                            "alpha_score": acc["alpha_score"],
                            "reason": exit_decision["exit_reason"],
                            "cash_after": acc["cash"],
                        }
                        trade_events.append(ev)
                        self._notify_trade(ev)
                        return
                    acc["signal_status"] = f"卖出信号({exit_decision['exit_reason']})"
                    return

            # Live T+0 (做T) check
            if allow_trade and config.enable_t0 and acc.get("t0_done_date") != market_date:
                t0_leg = acc.get("t0_leg")
                t0_qty = int(acc.get("t0_qty", 0))
                t0_ref = float(acc.get("t0_ref_price", 0.0))

                if t0_leg == "REVERSE_OPEN" and t0_qty >= config.lot_size and not is_limit_up:
                    if live_price <= t0_ref * (1.0 - config.t0_buyback_drop_pct) or (live_price <= vwap_val * 0.998 and live_price <= t0_ref * 0.992):
                        exec_buy = live_price * (1.0 + config.slippage_pct)
                        affordable = (int((float(acc["cash"]) * 0.98) / exec_buy) // config.lot_size) * config.lot_size
                        buy_qty = min(t0_qty, affordable)
                        if buy_qty >= config.lot_size:
                            gross_c = buy_qty * exec_buy
                            b_fees = engine.calculate_buy_fees(gross_c)
                            if float(acc["cash"]) >= gross_c + b_fees:
                                acc["cash"] = round(float(acc["cash"]) - gross_c - b_fees, 2)
                                acc["shares_held"] += buy_qty
                                acc["shares_frozen"] += buy_qty
                                acc["total_fees"] = round(float(acc.get("total_fees", 0.0)) + b_fees, 2)
                                spread_pnl = (t0_ref - exec_buy) * buy_qty - (float(acc.get("t0_open_fees", 0.0)) + b_fees)
                                acc["t0_realized_pnl"] = round(float(acc.get("t0_realized_pnl", 0.0)) + spread_pnl, 2)
                                acc["realized_pnl"] = round(float(acc.get("realized_pnl", 0.0)) + spread_pnl, 2)
                                acc["t0_leg"] = None
                                acc["t0_done_date"] = market_date
                                acc["signal_status"] = "T+0 高抛低吸完成"
                                ev = {
                                    "timestamp": now_ts, "code": code, "name": acc["name"],
                                    "action": "BUY_T0", "trade_type": "T0_REVERSE", "timeframe": config.timeframe,
                                    "price": round(exec_buy, 3), "shares": buy_qty,
                                    "amount": round(gross_c, 2), "fees": round(b_fees, 2),
                                    "net_pnl": round(spread_pnl, 2),
                                    "return_pct": round(spread_pnl / (t0_ref * buy_qty) * 100.0, 2),
                                    "alpha_score": acc["alpha_score"],
                                    "reason": "T+0 高抛低吸回补", "cash_after": acc["cash"],
                                }
                                trade_events.append(ev)
                                self._notify_trade(ev)
                                return

                elif t0_leg is None and shares_avail >= config.lot_size * 2 and bool(last.get("t0_overext_signal", False)) and (live_price - entry_p) / max(entry_p, 1e-6) >= 0.008:
                    qty = (int(shares_avail * config.t0_fraction) // config.lot_size) * config.lot_size
                    qty = max(config.lot_size, min(qty, shares_avail - config.lot_size))
                    if qty >= config.lot_size and not is_limit_down:
                        exec_sell = live_price * (1.0 - config.slippage_pct)
                        gross_p = qty * exec_sell
                        s_fees = engine.calculate_sell_fees(gross_p)
                        acc["cash"] = round(float(acc["cash"]) + gross_p - s_fees, 2)
                        acc["shares_held"] -= qty
                        acc["shares_available"] -= qty
                        acc["total_fees"] = round(float(acc.get("total_fees", 0.0)) + s_fees, 2)
                        acc["t0_leg"] = "REVERSE_OPEN"
                        acc["t0_ref_price"] = round(exec_sell, 3)
                        acc["t0_qty"] = qty
                        acc["t0_open_fees"] = round(s_fees, 2)
                        acc["signal_status"] = f"T+0 高抛 {qty}股待回补"
                        ev = {
                            "timestamp": now_ts, "code": code, "name": acc["name"],
                            "action": "SELL_T0", "trade_type": "T0_REVERSE_OPEN", "timeframe": config.timeframe,
                            "price": round(exec_sell, 3), "shares": qty,
                            "amount": round(gross_p, 2), "fees": round(s_fees, 2),
                            "net_pnl": round((exec_sell - entry_p) * qty - s_fees, 2),
                            "return_pct": round((exec_sell - entry_p) / max(entry_p, 1e-6) * 100.0, 2),
                            "alpha_score": acc["alpha_score"],
                            "reason": "T+0 偏离VWAP高抛做T", "cash_after": acc["cash"],
                        }
                        trade_events.append(ev)
                        self._notify_trade(ev)
                        return

            if shares_avail == 0:
                acc["signal_status"] = f"持仓中 (T+1锁定 · Score {acc['alpha_score']:.0f})"
            else:
                acc["signal_status"] = f"持仓中 (可卖 · Score {acc['alpha_score']:.0f})"
            return

        # --- Case 2: Flat -> Evaluate Middle-Frequency Entry ---
        acc["trailing_stop_price"] = 0.0
        now_dt = datetime.now()
        now_hm = now_dt.hour * 60 + now_dt.minute
        in_open_spike = _is_a_share_trading_window(now_dt) and now_hm < (9 * 60 + 30 + config.avoid_open_minutes)
        cooldown_until = acc.get("cooldown_until_date", "")
        in_cooldown = bool(cooldown_until and market_date and market_date <= cooldown_until)

        buy_signal = bool(last.get("raw_buy_signal", False))
        if in_cooldown:
            acc["signal_status"] = f"止损冷静期 (至 {cooldown_until} · Score {acc['alpha_score']:.0f})"
            return
        if in_open_spike:
            acc["signal_status"] = f"早盘避刺期 (09:50前不追高 · Score {acc['alpha_score']:.0f})"
            return

        if buy_signal and not is_limit_up and not is_limit_down:
            mode_label = "突破顺势" if bool(last.get("raw_buy_trend", False)) else "超跌反弹"
            if allow_trade:
                exec_buy_p = live_price * (1.0 + config.slippage_pct)
                budget = float(acc["cash"]) * config.max_position_pct
                buy_shares = (int(budget / exec_buy_p) // config.lot_size) * config.lot_size
                if buy_shares >= config.lot_size:
                    gross_cost = buy_shares * exec_buy_p
                    buy_fees = engine.calculate_buy_fees(gross_cost)
                    if float(acc["cash"]) >= gross_cost + buy_fees:
                        acc["cash"] = round(float(acc["cash"]) - gross_cost - buy_fees, 2)
                        acc["shares_held"] = buy_shares
                        acc["shares_frozen"] = buy_shares
                        acc["shares_available"] = 0
                        acc["entry_price"] = round(exec_buy_p, 3)
                        acc["entry_date"] = market_date
                        acc["entry_time"] = now_ts
                        acc["highest_price_seen"] = round(live_price, 3)
                        acc["total_fees"] = round(float(acc.get("total_fees", 0.0)) + buy_fees, 2)
                        acc["trailing_stop_price"] = round(exec_buy_p * (1.0 - rp["stop_loss_pct"]), 3)
                        acc["signal_status"] = f"触发买入 ({mode_label})"

                        ev = {
                            "timestamp": now_ts,
                            "code": code,
                            "name": acc["name"],
                            "action": "BUY",
                            "trade_type": "SWING",
                            "timeframe": config.timeframe,
                            "price": round(exec_buy_p, 3),
                            "shares": buy_shares,
                            "amount": round(gross_cost, 2),
                            "fees": round(buy_fees, 2),
                            "net_pnl": 0.0,
                            "return_pct": 0.0,
                            "alpha_score": acc["alpha_score"],
                            "reason": f"{config.timeframe}中频{mode_label} (Score {acc['alpha_score']:.0f})",
                            "cash_after": acc["cash"],
                        }
                        trade_events.append(ev)
                        self._notify_trade(ev)
                        return
            acc["signal_status"] = f"买入信号 ({mode_label} · Score {acc['alpha_score']:.0f})"
        elif not acc["is_bull_regime"]:
            acc["signal_status"] = f"空仓避险 (日线弱势 · Score {acc['alpha_score']:.0f})"
        else:
            acc["signal_status"] = f"持币观望 (Score {acc['alpha_score']:.0f})"

    def _reselect_flat_slots_locked(
        self,
        portfolio: Dict[str, Any],
        force_refresh_cache: bool = False,
        send_wechat: bool = False,
        mark_reselect_date: str = "",
    ) -> List[Dict[str, Any]]:
        """Rotate only FLAT slots using CSI 800 two-stage funnel, honoring cooldowns and preserving exact slot cash."""
        accounts = portfolio["accounts"]
        today_str = datetime.now().strftime("%Y-%m-%d")
        cooldowns = portfolio.setdefault("cooldowns", {})
        # Prune expired cooldowns & include active ones
        active_cooldown_codes = {c for c, dt in list(cooldowns.items()) if dt and dt >= today_str}
        for c in list(cooldowns.keys()):
            if not cooldowns[c] or cooldowns[c] < today_str:
                del cooldowns[c]

        held_codes = {code for code, acc in accounts.items() if int(acc.get("shares_held", 0)) > 0}
        flat_items = sorted(
            [(code, acc) for code, acc in accounts.items() if int(acc.get("shares_held", 0)) == 0],
            key=lambda kv: (int(kv[1].get("slot_id", 99)), kv[0]),
        )
        if not flat_items:
            return []

        config = self._build_config(portfolio)
        min_flat_cash = min(float(acc.get("cash", INITIAL_CASH_PER_STOCK)) for _, acc in flat_items)
        sel_res = select_top_candidates(
            config=config,
            top_n=len(flat_items),
            exclude_codes=held_codes | active_cooldown_codes,
            min_slot_cash=min_flat_cash,
            force_refresh_cache=force_refresh_cache,
        )
        candidates = sel_res.get("selected", [])
        portfolio["last_universe_stats"] = sel_res.get("stats", {})
        if not candidates:
            return []

        swaps: List[Dict[str, Any]] = []
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sel_date = mark_reselect_date or sel_res.get("stats", {}).get("market_date") or today_str

        cand_map = {c["code"]: c for c in candidates}
        staying_codes = {code for code, _ in flat_items if code in cand_map}
        new_cands = [c for c in candidates if c["code"] not in staying_codes]

        for code, acc in flat_items:
            if code in staying_codes:
                c = cand_map[code]
                acc["selection_reason"] = c["selection_reason"]
                acc["selection_score"] = c["score"]
                acc["selection_tier"] = c["tier"]
                acc["selected_date"] = sel_date
                continue
            if not new_cands:
                continue
            c = new_cands.pop(0)
            slot_id = int(acc.get("slot_id", 0))
            carry_cash = round(float(acc.get("cash", INITIAL_CASH_PER_STOCK)), 2)
            carry_init = round(float(acc.get("initial_cash", INITIAL_CASH_PER_STOCK)), 2)
            portfolio["archived_realized_pnl"] = round(float(portfolio.get("archived_realized_pnl", 0.0)) + float(acc.get("realized_pnl", 0.0)), 2)
            portfolio["archived_t0_pnl"] = round(float(portfolio.get("archived_t0_pnl", 0.0)) + float(acc.get("t0_realized_pnl", 0.0)), 2)
            portfolio["archived_fees"] = round(float(portfolio.get("archived_fees", 0.0)) + float(acc.get("total_fees", 0.0)), 2)
            if acc.get("cooldown_until_date") and acc["cooldown_until_date"] >= today_str:
                cooldowns[code] = acc["cooldown_until_date"]

            del accounts[code]
            new_acc = _default_account(c["code"], c["name"], initial_cash=carry_init, slot_id=slot_id)
            new_acc["cash"] = carry_cash
            new_acc["last_price"] = c["price"]
            new_acc["prev_close"] = c["prev_close"]
            new_acc["pct_change"] = c["pct_change"]
            new_acc["quote_date"] = c["quote_date"]
            new_acc["quote_time"] = c["quote_time"]
            new_acc["is_bull_regime"] = c["is_bull_regime"]
            new_acc["alpha_score"] = c["alpha_score"]
            new_acc["vwap"] = c["vwap"]
            new_acc["vwap_dev_pct"] = c["vwap_dev_pct"]
            new_acc["ema_fast"] = c["ema_fast"]
            new_acc["ema_slow"] = c["ema_slow"]
            new_acc["rsi"] = c["rsi"]
            new_acc["macd_hist"] = c["macd_hist"]
            new_acc["selection_reason"] = c["selection_reason"]
            new_acc["selection_score"] = c["score"]
            new_acc["selection_tier"] = c["tier"]
            new_acc["selected_date"] = sel_date
            for bk in ("bt_return_pct", "bt_benchmark_pct", "bt_win_rate_pct", "bt_profit_factor", "bt_trades", "bt_max_dd_pct", "bt_window", "fit_passed", "fit_tier"):
                if bk in c:
                    new_acc[bk] = c[bk]
            new_acc["signal_status"] = f"中证800新选 ({c['signal_type']} · Score {c['alpha_score']:.0f})"
            accounts[c["code"]] = new_acc

            swap_rec = {
                "timestamp": now_ts,
                "slot_id": slot_id,
                "old_code": code,
                "old_name": acc.get("name", code),
                "new_code": c["code"],
                "new_name": c["name"],
                "cash_carried": carry_cash,
                "score": c["score"],
                "reason": c["selection_reason"],
            }
            swaps.append(swap_rec)
            portfolio.setdefault("selection_history", []).insert(0, swap_rec)

        portfolio["selection_history"] = portfolio.get("selection_history", [])[:200]
        if mark_reselect_date:
            portfolio["last_reselect_date"] = mark_reselect_date

        if send_wechat and swaps:
            lines = [f"### 🔄 中证800自动选股调仓（{sel_date} · 60m中频）", "", f"共调整 **{len(swaps)}** 个空仓槽位（已持仓位不变，槽位资金精确结转）：", ""]
            for sw in swaps:
                lines.append(f"- 槽位#{sw['slot_id']}: `{sw['old_code']} {sw['old_name']}` → **`{sw['new_code']} {sw['new_name']}`**（¥{sw['cash_carried']:,.0f}）| {sw['reason']}")
            send_wechat_message(f"🔄 中证800调仓 {len(swaps)} 股 ({sel_date})", "\n".join(lines), event_type="RESELECT")
        return swaps

    def reselect_csi800_slots(self, force_refresh_cache: bool = False, send_wechat: bool = False) -> Dict[str, Any]:
        with self._lock:
            portfolio = self.load_portfolio()
            today_str = datetime.now().strftime("%Y-%m-%d")
            swaps = self._reselect_flat_slots_locked(
                portfolio,
                force_refresh_cache=force_refresh_cache,
                send_wechat=send_wechat,
                mark_reselect_date=today_str if datetime.now().weekday() < 5 else "",
            )
            self.save_portfolio(portfolio)
            return {"swaps": swaps, "portfolio": self._build_summary(portfolio)}

    def run_scan(self, allow_trade: bool = True, verify_today_quote: bool = False) -> Dict[str, Any]:
        with self._lock:
            portfolio = self.load_portfolio()
            today_str = datetime.now().strftime("%Y-%m-%d")
            start_dt = str(portfolio.get("start_trading_date", ""))
            if start_dt and today_str < start_dt:
                allow_trade = False

            config = self._build_config(portfolio)
            strategy = MiddleFrequencyMultiFactorStrategy(
                enable_daily_regime=config.enable_daily_regime,
                enable_oversold_swing=config.enable_oversold_swing,
                entry_score_threshold=config.entry_score_threshold,
                volume_surge_ratio=config.volume_surge_ratio,
                t0_overext_vwap_pct=config.t0_overext_vwap_pct,
                t0_dip_vwap_pct=config.t0_dip_vwap_pct,
                lot_size=config.lot_size,
            )
            engine = BacktestEngineV2(config=config)
            trade_events: List[Dict[str, Any]] = []

            if verify_today_quote:
                first_code = next(iter(portfolio["accounts"]), None)
                if first_code:
                    q = fetch_realtime_quote(first_code)
                    if not q or q.get("date") != today_str:
                        return {
                            "skipped": True,
                            "reason": f"今日 ({today_str}) 非A股交易日或暂未开盘",
                            "portfolio": self._build_summary(portfolio),
                        }

            # Daily CSI 800 refresh for flat slots on trading days before executing entries
            if (
                portfolio.get("selection_mode") == "csi800_auto"
                and allow_trade
                and portfolio.get("last_reselect_date") != today_str
            ):
                print(f"[PaperTraderV2] Running daily CSI 800 two-stage auto-selection ({today_str})...")
                self._reselect_flat_slots_locked(
                    portfolio,
                    force_refresh_cache=False,
                    send_wechat=True,
                    mark_reselect_date=today_str,
                )

            for code, acc in list(portfolio["accounts"].items()):
                self._evaluate_single_stock(
                    acc=acc,
                    config=config,
                    strategy=strategy,
                    engine=engine,
                    allow_trade=allow_trade,
                    trade_events=trade_events,
                )
                # Persist any newly triggered cooldown into portfolio-level cooldowns dict
                if acc.get("cooldown_until_date"):
                    portfolio.setdefault("cooldowns", {})[code] = acc["cooldown_until_date"]

            for ev in reversed(trade_events):
                portfolio["trades"].insert(0, ev)
            portfolio["trades"] = portfolio["trades"][:500]
            portfolio["last_scan_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            portfolio["last_scan_epoch"] = time.time()

            self.save_portfolio(portfolio)
            return {
                "skipped": False,
                "executed_trades": trade_events,
                "portfolio": self._build_summary(portfolio),
            }

    def format_closing_table_markdown(self, summary_data: Dict[str, Any], report_date: str) -> str:
        s = summary_data["summary"]
        mode_tag = "中证800自选" if summary_data.get("selection_mode") == "csi800_auto" else "自选池"
        lines = [
            f"### 📊 中频突破做T模拟盘闭市汇报（{report_date} · {s['timeframe']}周期 · {mode_tag}）",
            "",
            f"- **选股范围**: 中证800（自主精选 9 支）| **起算交易日**: `{summary_data.get('start_trading_date') or '-'}`",
            f"- **总初始本金**: ¥{s['total_initial']:,.2f}（{s['stock_count']} 支 × ¥100,000）",
            f"- **当前总资产**: **¥{s['total_equity']:,.2f}**（持仓 ¥{s['total_market_value']:,.2f} | 现金 ¥{s['total_cash']:,.2f}）",
            f"- **组合总盈亏**: **{'+' if s['total_pnl'] >= 0 else ''}¥{s['total_pnl']:,.2f} ({'+' if s['total_return_pct'] >= 0 else ''}{s['total_return_pct']:.2f}%)** | **做T累计**: ¥{s['total_t0_pnl']:+,.2f}",
            "",
            "| 代码 | 名称 | 最新价 | 今日涨跌 | Alpha分 | 策略状态 | 持股(可卖) | 成本价 | 总资产(¥) | 累计盈亏 |",
            "| :---: | :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: |",
        ]
        for r in summary_data["accounts"]:
            cost_str = f"¥{r['entry_price']:.2f}" if r["shares_held"] > 0 else "-"
            shares_str = f"{r['shares_held']}({r['shares_available']})" if r["shares_held"] > 0 else "0"
            pct_str = f"{r['pct_change']:+.2f}%"
            pnl_str = f"{r['total_pnl']:+,.2f} ({r['total_return_pct']:+.2f}%)"
            lines.append(
                f"| {r['code']} | {r['name']} | ¥{r['last_price']:.2f} | {pct_str} | {r['alpha_score']:.0f} | "
                f"{r['signal_status']} | {shares_str} | {cost_str} | ¥{r['total_equity']:,.2f} | {pnl_str} |"
            )
        return "\n".join(lines)

    def generate_daily_report(self, send_wechat: bool = True, verify_today_quote: bool = False) -> Dict[str, Any]:
        res = self.run_scan(allow_trade=False, verify_today_quote=verify_today_quote)
        if res.get("skipped"):
            return res

        with self._lock:
            portfolio = self.load_portfolio()
            summary_data = self._build_summary(portfolio)
            quote_dates = [r.get("quote_date") for r in summary_data["accounts"] if r.get("quote_date")]
            report_date = max(quote_dates) if quote_dates else datetime.now().strftime("%Y-%m-%d")

            md_table = self.format_closing_table_markdown(summary_data, report_date)
            with open(LATEST_REPORT_MD, "w", encoding="utf-8") as f:
                f.write(md_table + "\n")

            report_record = {
                "date": report_date,
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "summary": summary_data["summary"],
                "rows": [
                    {
                        "code": r["code"],
                        "name": r["name"],
                        "last_price": r["last_price"],
                        "pct_change": r["pct_change"],
                        "alpha_score": r["alpha_score"],
                        "signal_status": r["signal_status"],
                        "shares_held": r["shares_held"],
                        "shares_available": r["shares_available"],
                        "entry_price": r["entry_price"],
                        "cash": r["cash"],
                        "market_value": r["market_value"],
                        "total_equity": r["total_equity"],
                        "total_pnl": r["total_pnl"],
                        "total_return_pct": r["total_return_pct"],
                    }
                    for r in summary_data["accounts"]
                ],
                "markdown": md_table,
            }

            reports = [rp for rp in portfolio.get("daily_reports", []) if rp.get("date") != report_date]
            reports.insert(0, report_record)
            portfolio["daily_reports"] = reports[:90]
            portfolio["last_daily_report_date"] = report_date
            self.save_portfolio(portfolio)

        if send_wechat:
            s = summary_data["summary"]
            title = f"📊 闭市汇报 {report_date}：¥{s['total_equity']:,.0f} ({s['total_return_pct']:+.2f}%)"
            send_wechat_message(title, md_table, event_type="DAILY_REPORT")

        return {
            "skipped": False,
            "report": report_record,
            "portfolio": summary_data,
        }

    def _keep_system_awake(self) -> None:
        if sys.platform == "win32":
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
            except Exception:
                pass

    def start_scheduler(self) -> None:
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            return

        def _loop():
            print("[PaperSchedulerV2] Background 60m middle-frequency A-share monitor started (checkpoints: 10:25/11:25/13:55/14:55).")
            self._keep_system_awake()
            while not self._stop_event.wait(30.0):
                try:
                    self._keep_system_awake()
                    now = datetime.now()
                    today_str = now.strftime("%Y-%m-%d")
                    portfolio = self.load_portfolio()
                    tf = str(portfolio.get("strategy_params", {}).get("timeframe", "60m"))
                    interval = int(portfolio.get("strategy_params", {}).get("scan_interval_sec", DEFAULT_SCAN_INTERVAL_SEC))

                    if _is_a_share_trading_window(now):
                        hm = now.hour * 60 + now.minute
                        if tf == "60m":
                            # Trigger near each 60m bar completion (avoids 09:30 opening spike)
                            due_slot = None
                            for slot_hm, slot_label in BAR_CLOSE_SLOTS_60M:
                                if slot_hm <= hm <= slot_hm + 4:
                                    due_slot = f"{today_str}_{slot_label}"
                                    break
                            if due_slot and portfolio.get("last_scan_slot") != due_slot:
                                print(f"[PaperSchedulerV2] Running 60m bar-close scan ({due_slot})...")
                                res = self.run_scan(allow_trade=True, verify_today_quote=True)
                                if not res.get("skipped"):
                                    with self._lock:
                                        pf = self.load_portfolio()
                                        pf["last_scan_slot"] = due_slot
                                        self.save_portfolio(pf)
                        else:
                            last_epoch = float(portfolio.get("last_scan_epoch", 0.0))
                            last_date = str(portfolio.get("last_scan_time", ""))[:10]
                            if (last_date != today_str or (time.time() - last_epoch) >= interval) and hm >= (9 * 60 + 50):
                                print(f"[PaperSchedulerV2] Running scheduled {tf} scan at {now.strftime('%H:%M:%S')}...")
                                self.run_scan(allow_trade=True, verify_today_quote=True)

                    elif _is_after_market_close(now):
                        if portfolio.get("last_daily_report_date") != today_str:
                            print(f"[PaperSchedulerV2] Generating daily closing report for {today_str}...")
                            self.generate_daily_report(send_wechat=True, verify_today_quote=True)
                except Exception as e:
                    print(f"[PaperSchedulerV2] Loop error: {e}")

        self._scheduler_thread = threading.Thread(target=_loop, daemon=True, name="PaperTradingSchedulerV2")
        self._scheduler_thread.start()


paper_manager_v2 = PaperTradingManagerV2()
