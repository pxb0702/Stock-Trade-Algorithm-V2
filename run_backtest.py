"""
CLI Backtest Runner for Stock Trade Algo V2 (Middle-Frequency A-Share Quant)
Usage:
    python algo_trading_v2/run_backtest.py --code 603986 --tf 60m
    python algo_trading_v2/run_backtest.py --portfolio --tf 60m
"""

import argparse
import os
import sys

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rich.console import Console
from rich.table import Table
from rich.panel import Panel

from config import TradingConfigV2
from core.data_feed import load_multiframe_data
from core.indicators import add_all_indicators
from core.strategy import MiddleFrequencyMultiFactorStrategy
from core.engine import BacktestEngineV2
from core.metrics import calculate_performance_metrics
from core.watchlist import load_watchlist


def run_single(
    code: str = "002463",
    timeframe: str = "30m",
    start_date: str = None,
    end_date: str = None,
    initial_cash: float = 100_000.0,
    take_profit_pct: float = 0.25,
    stop_loss_pct: float = 0.055,
    atr_multiplier: float = 3.2,
    entry_score: float = 55.0,
    enable_t0: bool = True,
    enable_daily_regime: bool = True,
    enable_oversold: bool = False,
):
    console = Console()
    cfg = TradingConfigV2(
        initial_cash=initial_cash,
        timeframe=timeframe,
        take_profit_pct=take_profit_pct,
        stop_loss_pct=stop_loss_pct,
        atr_multiplier=atr_multiplier,
        entry_score_threshold=entry_score,
        enable_t0=enable_t0,
        enable_daily_regime=enable_daily_regime,
        enable_oversold_swing=enable_oversold,
    )

    df, _ = load_multiframe_data(code=code, timeframe=timeframe, start_date=start_date, end_date=end_date)
    stock_name = df.attrs.get("stock_name", code)
    if df is None or len(df) < 30:
        console.print(f"[bold red]Insufficient intraday data for {code}[/bold red]")
        return

    console.print(Panel(
        f"[bold cyan]Stock Trade Algo V2 — Middle-Frequency A-Share Backtest[/bold cyan]\n"
        f"Asset: [yellow]{stock_name} ({code})[/yellow] | Timeframe: [green]{timeframe}[/green] | Bars: [white]{len(df)}[/white]\n"
        f"Range: {str(df['datetime'].iloc[0])[:16]} ~ {str(df['datetime'].iloc[-1])[:16]} | T+0做T: {'ON' if enable_t0 else 'OFF'}",
        border_style="cyan",
    ))

    df_ind = add_all_indicators(df)
    strat = MiddleFrequencyMultiFactorStrategy(
        stock_code=code,
        enable_daily_regime=cfg.enable_daily_regime,
        enable_oversold_swing=cfg.enable_oversold_swing,
        entry_score_threshold=cfg.entry_score_threshold,
    )
    df_sig = strat.generate_signals(df_ind)
    res = BacktestEngineV2(cfg).run(df_sig, stock_code=code)
    m = calculate_performance_metrics(res["equity_curve"], res["trades"], initial_cash)

    tbl = Table(title="V2 Middle-Frequency Performance Summary", header_style="bold magenta")
    tbl.add_column("Metric", style="cyan", width=26)
    tbl.add_column("V2 Strategy", style="bold white", width=20)
    tbl.add_column("Buy & Hold", style="dim white", width=20)
    tbl.add_row("Total Return", f"{m['total_return_pct']:+.2f}%", f"{m['benchmark_return_pct']:+.2f}%")
    tbl.add_row("Excess Alpha", f"{m['excess_return_pct']:+.2f}%", "-")
    tbl.add_row("CAGR (Annualized)", f"{m['cagr_pct']:+.2f}%", f"{m['benchmark_cagr_pct']:+.2f}%")
    tbl.add_row("Sharpe / Sortino", f"{m['sharpe_ratio']:.2f} / {m['sortino_ratio']:.2f}", "-")
    tbl.add_row("Max Drawdown", f"-{m['max_drawdown_pct']:.2f}%", "-")
    tbl.add_row("Win Rate / Profit Factor", f"{m['win_rate_pct']:.1f}% / {m['profit_factor']:.2f}", "-")
    tbl.add_row("Trades (Swing / T+0)", f"{m['total_trades']} ({m['swing_trades']} / {m['t0_trades']})", "-")
    tbl.add_row("T+0 Net PnL", f"¥{m['t0_net_pnl']:+,.2f}", "-")
    tbl.add_row("Final Equity", f"¥{m['final_equity']:,.2f}", "-")
    console.print(tbl)


def run_portfolio(timeframe: str = "60m", initial_cash: float = 100_000.0, enable_t0: bool = True):
    console = Console()
    watchlist = load_watchlist()
    tbl = Table(title=f"V2 Watchlist Batch Backtest ({timeframe} · T+0={'ON' if enable_t0 else 'OFF'})", header_style="bold cyan")
    for col in ("Code", "Name", "Bars", "Days", "Strategy%", "Bench%", "Sharpe", "MaxDD%", "Trades(T0)", "T0 PnL", "WinRate%", "PF"):
        tbl.add_column(col)

    tot_final = 0.0
    tot_init = 0.0
    for item in watchlist:
        code = item["code"]
        cfg = TradingConfigV2(initial_cash=initial_cash, timeframe=timeframe, enable_t0=enable_t0)
        df, _ = load_multiframe_data(code=code, timeframe=timeframe)
        df_ind = add_all_indicators(df)
        strat = MiddleFrequencyMultiFactorStrategy(stock_code=code)
        df_sig = strat.generate_signals(df_ind)
        res = BacktestEngineV2(cfg).run(df_sig, stock_code=code)
        m = calculate_performance_metrics(res["equity_curve"], res["trades"], initial_cash)
        tot_final += m["final_equity"]
        tot_init += initial_cash
        tbl.add_row(
            code,
            item["name"],
            str(m["total_bars"]),
            str(m["trading_days"]),
            f"{m['total_return_pct']:+.2f}%",
            f"{m['benchmark_return_pct']:+.2f}%",
            f"{m['sharpe_ratio']:.2f}",
            f"-{m['max_drawdown_pct']:.2f}%",
            f"{m['total_trades']}({m['t0_trades']})",
            f"¥{m['t0_net_pnl']:+,.0f}",
            f"{m['win_rate_pct']:.1f}%",
            f"{m['profit_factor']:.2f}",
        )
    console.print(tbl)
    port_ret = (tot_final - tot_init) / tot_init * 100.0 if tot_init else 0.0
    console.print(f"[bold green]Portfolio Total: ¥{tot_init:,.0f} -> ¥{tot_final:,.0f} ({port_ret:+.2f}%)[/bold green]")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stock Trade Algo V2 CLI Backtest")
    parser.add_argument("--code", type=str, default="002463")
    parser.add_argument("--tf", type=str, default="30m", choices=["5m", "15m", "30m", "60m"])
    parser.add_argument("--start", type=str, default=None)
    parser.add_argument("--end", type=str, default=None)
    parser.add_argument("--capital", type=float, default=100_000.0)
    parser.add_argument("--tp", type=float, default=0.25)
    parser.add_argument("--sl", type=float, default=0.055)
    parser.add_argument("--atrm", type=float, default=3.2)
    parser.add_argument("--score", type=float, default=55.0)
    parser.add_argument("--no_t0", action="store_true")
    parser.add_argument("--no_regime", action="store_true")
    parser.add_argument("--oversold", action="store_true")
    parser.add_argument("--portfolio", action="store_true")
    args = parser.parse_args()

    if args.portfolio:
        run_portfolio(timeframe=args.tf, initial_cash=args.capital, enable_t0=not args.no_t0)
    else:
        run_single(
            code=args.code,
            timeframe=args.tf,
            start_date=args.start,
            end_date=args.end,
            initial_cash=args.capital,
            take_profit_pct=args.tp,
            stop_loss_pct=args.sl,
            atr_multiplier=args.atrm,
            entry_score=args.score,
            enable_t0=not args.no_t0,
            enable_daily_regime=not args.no_regime,
            enable_oversold=args.oversold,
        )
