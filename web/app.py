"""
Flask Web Dashboard for Stock Trade Algo V2 — Middle-Frequency A-Share Terminal
Runs on port 5002 (distinct from V1's port 5000) so V1 and V2 can be monitored simultaneously.
"""

import os
import sys
from datetime import datetime

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import numpy as np
import pandas as pd
from flask import Flask, render_template, request, jsonify

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from config import TradingConfigV2, SERVER_HOST, SERVER_PORT
from core.data_feed import load_multiframe_data, COMMON_NAMES, resolve_stock_name
from core.indicators import add_all_indicators
from core.strategy import MiddleFrequencyMultiFactorStrategy
from core.engine import BacktestEngineV2
from core.metrics import calculate_performance_metrics
from core.watchlist import (
    load_watchlist,
    add_stock_to_watchlist,
    remove_stock_from_watchlist,
    reset_watchlist_to_default,
)
from core.paper_trader import paper_manager_v2
from core.notifier import (
    load_wechat_config,
    save_wechat_config,
    load_notification_logs,
    send_wechat_message,
)

app = Flask(
    __name__,
    template_folder=os.path.join(os.path.dirname(__file__), "templates"),
    static_folder=os.path.join(os.path.dirname(__file__), "static"),
)
paper_manager_v2.start_scheduler()


def _clean_series(series, digits: int = 3):
    out = []
    for v in series:
        try:
            fv = float(v)
            out.append(None if np.isnan(fv) or np.isinf(fv) else round(fv, digits))
        except Exception:
            out.append(None)
    return out


@app.route("/")
def index():
    today_date = datetime.now().strftime("%Y-%m-%d")
    pf = paper_manager_v2.get_status()
    target_list = pf.get("accounts", [])
    holdings_list = [a for a in target_list if int(a.get("shares_held", 0)) > 0]
    return render_template(
        "index.html",
        watchlist=load_watchlist(),
        target_list=target_list,
        holdings_list=holdings_list,
        start_trading_date=pf.get("start_trading_date", ""),
        today_date=today_date,
        server_port=SERVER_PORT,
    )


@app.route("/api/watchlist", methods=["GET"])
def get_watchlist():
    return jsonify({"success": True, "watchlist": load_watchlist()})


@app.route("/api/watchlist/add", methods=["POST"])
def add_watchlist_api():
    try:
        data = request.get_json() or {}
        code = str(data.get("code", "")).strip()
        name = str(data.get("name", "")).strip() or None
        desc = str(data.get("desc", "")).strip()
        success, msg, item = add_stock_to_watchlist(code, name, desc)
        return jsonify({
            "success": success,
            "message": msg,
            "item": item,
            "watchlist": load_watchlist(),
        }), (200 if success else 400)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/watchlist/delete", methods=["POST"])
def delete_watchlist_api():
    try:
        data = request.get_json() or {}
        code = str(data.get("code", "")).strip()
        success, msg = remove_stock_from_watchlist(code)
        return jsonify({
            "success": success,
            "message": msg,
            "watchlist": load_watchlist(),
        }), (200 if success else 400)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/watchlist/reset", methods=["POST"])
def reset_watchlist_api():
    try:
        items = reset_watchlist_to_default()
        return jsonify({"success": True, "message": "已成功重置为默认自选股列表", "watchlist": items})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/stock/resolve", methods=["GET"])
def resolve_stock_api():
    code = request.args.get("code", "").strip()
    clean_code = "".join(filter(str.isdigit, str(code)))
    if len(clean_code) != 6:
        return jsonify({"success": False, "code": code, "name": "", "message": "请输入6位A股或ETF代码"}), 400
    name = resolve_stock_name(clean_code)
    if not name or name.startswith("标的 "):
        return jsonify({"success": False, "code": clean_code, "name": "", "message": "未能自动识别该代码的证券名称"}), 404
    return jsonify({"success": True, "code": clean_code, "name": name})


def _build_config_from_payload(data: dict) -> TradingConfigV2:
    timeframe = str(data.get("timeframe", "60m")).strip()
    if timeframe not in ("5m", "15m", "30m", "60m"):
        timeframe = "60m"
    return TradingConfigV2(
        initial_cash=float(data.get("initial_cash", 100_000.0)),
        timeframe=timeframe,
        take_profit_pct=float(data.get("take_profit_pct", 0.25)),
        stop_loss_pct=float(data.get("stop_loss_pct", 0.055)),
        atr_multiplier=float(data.get("atr_multiplier", 3.2)),
        trailing_activate_pct=float(data.get("trailing_activate_pct", 0.06)),
        max_position_pct=float(data.get("position_pct", 0.85)),
        entry_score_threshold=float(data.get("entry_score_threshold", 55.0)),
        enable_daily_regime=bool(data.get("enable_daily_regime", True)),
        enable_oversold_swing=bool(data.get("enable_oversold_swing", False)),
        enable_t0=bool(data.get("enable_t0", True)),
        auto_board_risk_scaling=bool(data.get("auto_board_risk_scaling", True)),
    )


@app.route("/api/backtest", methods=["POST"])
def run_backtest_api():
    try:
        data = request.get_json() or {}
        code = str(data.get("code", "002463")).strip()
        start_date = data.get("start_date") or None
        end_date = data.get("end_date") or None
        config = _build_config_from_payload(data)

        df, _ = load_multiframe_data(
            code=code,
            timeframe=config.timeframe,
            start_date=start_date,
            end_date=end_date,
            daily_sma_fast=config.daily_sma_fast,
            daily_sma_trend=config.daily_sma_trend,
            daily_slope_lookback=config.daily_slope_lookback,
            use_cache=True,
        )
        if df is None or len(df) < 30:
            # Retry without start_date filter in case user picked a date earlier than intraday feed history
            df, _ = load_multiframe_data(code=code, timeframe=config.timeframe, use_cache=True)
        if df is None or len(df) < 30:
            return jsonify({"success": False, "error": f"No sufficient intraday bars found for {code}"}), 400

        clean_code = "".join(filter(str.isdigit, str(code)))
        stock_name = df.attrs.get("stock_name") or COMMON_NAMES.get(clean_code, clean_code)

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
        strategy = MiddleFrequencyMultiFactorStrategy(
            stock_code=clean_code,
            enable_daily_regime=config.enable_daily_regime,
            enable_oversold_swing=config.enable_oversold_swing,
            entry_score_threshold=config.entry_score_threshold,
            volume_surge_ratio=config.volume_surge_ratio,
            t0_overext_vwap_pct=config.t0_overext_vwap_pct,
            t0_dip_vwap_pct=config.t0_dip_vwap_pct,
            lot_size=config.lot_size,
        )
        df_signals = strategy.generate_signals(df_ind)
        engine = BacktestEngineV2(config=config)
        results = engine.run(df_signals, stock_code=clean_code)

        trades = results["trades"]
        equity_curve = results["equity_curve"]
        metrics = calculate_performance_metrics(equity_curve, trades, config.initial_cash)

        dates = [str(d)[:16] for d in df_signals["datetime"]]
        ohlc = df_signals[["open", "close", "low", "high"]].round(3).values.tolist()
        volumes = df_signals["volume"].fillna(0).astype(int).tolist()

        buy_markers = []
        sell_markers = []
        t0_markers = []
        trade_logs = []

        for t in trades:
            is_t0 = t.trade_type.startswith("T0") or t.trade_type == "PARTIAL_TP"
            if is_t0:
                t0_markers.append({
                    "date": t.exit_time,
                    "price": t.exit_price,
                    "shares": t.shares,
                    "pnl": t.net_pnl,
                    "return_pct": t.return_pct,
                    "trade_type": t.trade_type,
                    "reason": t.exit_reason,
                    "trade_id": t.trade_id,
                })
            else:
                buy_markers.append({
                    "date": t.entry_time,
                    "price": t.entry_price,
                    "shares": t.shares,
                    "trade_id": t.trade_id,
                })
                sell_markers.append({
                    "date": t.exit_time,
                    "price": t.exit_price,
                    "shares": t.shares,
                    "pnl": t.net_pnl,
                    "return_pct": t.return_pct,
                    "reason": t.exit_reason,
                    "trade_id": t.trade_id,
                })

            trade_logs.append({
                "trade_id": t.trade_id,
                "trade_type": t.trade_type,
                "entry_date": t.entry_time,
                "entry_price": t.entry_price,
                "exit_date": t.exit_time,
                "exit_price": t.exit_price,
                "shares": t.shares,
                "gross_pnl": t.gross_pnl,
                "fees": t.total_fees,
                "net_pnl": t.net_pnl,
                "return_pct": t.return_pct,
                "holding_bars": t.holding_bars,
                "holding_hours": t.holding_hours,
                "exit_reason": t.exit_reason,
            })

        return jsonify({
            "success": True,
            "stock_code": clean_code,
            "stock_name": stock_name,
            "timeframe": config.timeframe,
            "data_source": df.attrs.get("data_source", "unknown"),
            "date_range": f"{dates[0]} ~ {dates[-1]}" if dates else "",
            "data_count": len(df_signals),
            "metrics": metrics,
            "chart_data": {
                "dates": dates,
                "ohlc": ohlc,
                "volumes": volumes,
                "vwap": _clean_series(df_signals["vwap"], 3),
                "ema_fast": _clean_series(df_signals["ema_fast"], 3),
                "ema_slow": _clean_series(df_signals["ema_slow"], 3),
                "ema_trend": _clean_series(df_signals["ema_trend"], 3),
                "macd_dif": _clean_series(df_signals["macd_dif"], 3),
                "macd_dea": _clean_series(df_signals["macd_dea"], 3),
                "macd_hist": _clean_series(df_signals["macd_hist"], 3),
                "alpha_score": _clean_series(df_signals["alpha_score"], 1),
                "rsi": _clean_series(df_signals["rsi"], 2),
                "buy_markers": buy_markers,
                "sell_markers": sell_markers,
                "t0_markers": t0_markers,
            },
            "equity_data": {
                "dates": [s.datetime for s in equity_curve],
                "strategy": [s.total_equity for s in equity_curve],
                "benchmark": [s.benchmark_equity for s in equity_curve],
                "drawdown": [s.drawdown for s in equity_curve],
                "cash": [s.cash for s in equity_curve],
            },
            "trade_logs": trade_logs,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/backtest/portfolio", methods=["POST"])
def run_portfolio_backtest_api():
    """Batch-backtest all watchlist stocks with RMB 100,000 each and aggregate daily equity."""
    try:
        data = request.get_json() or {}
        config = _build_config_from_payload(data)
        watchlist = load_watchlist()
        rows = []
        daily_frames = []

        for item in watchlist:
            code = item["code"]
            df, _ = load_multiframe_data(code=code, timeframe=config.timeframe, use_cache=True)
            if df is None or len(df) < 30:
                continue
            df_ind = add_all_indicators(df)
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
            res = BacktestEngineV2(config).run(df_sig, stock_code=code)
            m = calculate_performance_metrics(res["equity_curve"], res["trades"], config.initial_cash)
            rows.append({
                "code": code,
                "name": item["name"],
                "bars": m["total_bars"],
                "days": m["trading_days"],
                "final_equity": m["final_equity"],
                "total_return_pct": m["total_return_pct"],
                "benchmark_return_pct": m["benchmark_return_pct"],
                "excess_return_pct": m["excess_return_pct"],
                "sharpe_ratio": m["sharpe_ratio"],
                "max_drawdown_pct": m["max_drawdown_pct"],
                "win_rate_pct": m["win_rate_pct"],
                "profit_factor": m["profit_factor"],
                "total_trades": m["total_trades"],
                "t0_trades": m["t0_trades"],
                "t0_net_pnl": m["t0_net_pnl"],
            })

            eq_df = pd.DataFrame([{"trade_date": s.trade_date, "eq": s.total_equity, "bench": s.benchmark_equity} for s in res["equity_curve"]])
            day_df = eq_df.groupby("trade_date").last().rename(columns={"eq": f"eq_{code}", "bench": f"bench_{code}"})
            daily_frames.append(day_df)

        if not rows:
            return jsonify({"success": False, "error": "No stocks backtested"}), 400

        tot_init = len(rows) * config.initial_cash
        tot_final = sum(r["final_equity"] for r in rows)
        tot_ret = (tot_final - tot_init) / tot_init * 100.0
        avg_bench = sum(r["benchmark_return_pct"] for r in rows) / len(rows)
        tot_t0_pnl = sum(r["t0_net_pnl"] for r in rows)

        # Combine daily equity across stocks (forward-fill stocks that listed later, e.g. 688825)
        merged = pd.concat(daily_frames, axis=1).sort_index()
        eq_cols = [c for c in merged.columns if c.startswith("eq_")]
        bench_cols = [c for c in merged.columns if c.startswith("bench_")]
        for c in eq_cols + bench_cols:
            merged[c] = merged[c].ffill().fillna(config.initial_cash)
        merged["port_eq"] = merged[eq_cols].sum(axis=1)
        merged["port_bench"] = merged[bench_cols].sum(axis=1)

        return jsonify({
            "success": True,
            "timeframe": config.timeframe,
            "summary": {
                "stock_count": len(rows),
                "total_initial": round(tot_init, 2),
                "total_final": round(tot_final, 2),
                "total_return_pct": round(tot_ret, 2),
                "avg_benchmark_pct": round(avg_bench, 2),
                "avg_sharpe": round(sum(r["sharpe_ratio"] for r in rows) / len(rows), 2),
                "avg_max_dd_pct": round(sum(r["max_drawdown_pct"] for r in rows) / len(rows), 2),
                "total_t0_pnl": round(tot_t0_pnl, 2),
            },
            "rows": rows,
            "chart": {
                "dates": merged.index.tolist(),
                "strategy": merged["port_eq"].round(2).tolist(),
                "benchmark": merged["port_bench"].round(2).tolist(),
            },
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


# ============================================================
# Live Paper Trading & WeChat Notification APIs (V2)
# ============================================================

def _mask_secret(val: str) -> str:
    val = (val or "").strip()
    if len(val) <= 8:
        return "*" * len(val)
    return val[:4] + "*" * (len(val) - 8) + val[-4:]


def _public_wechat_config() -> dict:
    cfg = load_wechat_config()
    return {
        "provider": cfg.get("provider", "serverchan"),
        "enabled": bool(cfg.get("enabled", True)),
        "has_serverchan_key": bool((cfg.get("serverchan_key") or "").strip()),
        "has_pushplus_token": bool((cfg.get("pushplus_token") or "").strip()),
        "has_wecom_webhook": bool((cfg.get("wecom_webhook") or "").strip()),
        "serverchan_key_masked": _mask_secret(cfg.get("serverchan_key", "")),
        "pushplus_token_masked": _mask_secret(cfg.get("pushplus_token", "")),
        "wecom_webhook_masked": _mask_secret(cfg.get("wecom_webhook", "")),
    }


@app.route("/api/paper/status", methods=["GET"])
def paper_status_api():
    try:
        return jsonify({
            "success": True,
            "portfolio": paper_manager_v2.get_status(),
            "wechat": _public_wechat_config(),
            "notifications": load_notification_logs(limit=40),
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/paper/scan", methods=["POST"])
def paper_scan_api():
    try:
        data = request.get_json(silent=True) or {}
        allow_trade = bool(data.get("allow_trade", True))
        result = paper_manager_v2.run_scan(allow_trade=allow_trade, verify_today_quote=False)
        return jsonify({
            "success": True,
            "executed_trades": result.get("executed_trades", []),
            "portfolio": result["portfolio"],
            "notifications": load_notification_logs(limit=40),
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/paper/report", methods=["POST"])
def paper_report_api():
    try:
        data = request.get_json(silent=True) or {}
        send_wc = bool(data.get("send_wechat", True))
        result = paper_manager_v2.generate_daily_report(send_wechat=send_wc, verify_today_quote=False)
        return jsonify({
            "success": True,
            "report": result.get("report"),
            "portfolio": result["portfolio"],
            "notifications": load_notification_logs(limit=40),
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/paper/reselect", methods=["POST"])
def paper_reselect_api():
    try:
        data = request.get_json(silent=True) or {}
        force_refresh = bool(data.get("force_refresh", False))
        send_wc = bool(data.get("send_wechat", False))
        result = paper_manager_v2.reselect_csi800_slots(force_refresh_cache=force_refresh, send_wechat=send_wc)
        return jsonify({
            "success": True,
            "swaps": result.get("swaps", []),
            "portfolio": result["portfolio"],
            "notifications": load_notification_logs(limit=40),
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/paper/reset", methods=["POST"])
def paper_reset_api():
    try:
        summary = paper_manager_v2.reset_portfolio()
        return jsonify({
            "success": True,
            "message": "已重置 中频突破做T (midfreq_t0) 模拟盘账户（每只股票 ¥100,000，总计 ¥900,000）",
            "portfolio": summary,
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/paper/wechat/config", methods=["POST"])
def paper_wechat_config_api():
    try:
        data = request.get_json() or {}
        save_wechat_config(data)
        return jsonify({
            "success": True,
            "message": "微信推送配置已保存",
            "wechat": _public_wechat_config(),
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/paper/wechat/test", methods=["POST"])
def paper_wechat_test_api():
    try:
        summary = paper_manager_v2.get_status()["summary"]
        md = (
            f"这是一条来自 **中频突破做T (midfreq_t0 · Port {SERVER_PORT})** 的微信连接测试消息：\n\n"
            f"- 监控股票数：**{summary['stock_count']} 支**\n"
            f"- 模拟总资金：**¥{summary['total_equity']:,.2f}**\n"
            f"- 中频调度频率：**{summary['timeframe']} 周期（60m收盘前扫描 10:25/11:25/13:55/14:55 + T+0 做T + 15:05 闭市汇报表）**\n"
        )
        res = send_wechat_message("🔔 中频突破做T微信通道测试成功", md, event_type="TEST")
        return jsonify({
            "success": True,
            "result": res,
            "notifications": load_notification_logs(limit=40),
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


def start_server(port: int = SERVER_PORT, debug: bool = False):
    print("\n=======================================================")
    print("🚀 中频突破做T (midfreq_t0) Dashboard is running!")
    print(f"🌐 Access Dashboard at: http://127.0.0.1:{port}  (swing_daily runs on :5000)")
    print("=======================================================\n")
    app.run(host=SERVER_HOST, port=port, debug=debug)


if __name__ == "__main__":
    start_server()
