"""
China A-Share Middle-Frequency Backtesting Engine (V2)
Event-driven bar-level simulator honoring:
- Strict calendar-day T+1 settlement (frozen shares unlock only on next trading date)
- 100-share lot size & 10%/20%/30% limit-up / limit-down execution locks
- Board-aware risk scaling for 20% ChiNext(300)/STAR(688) vs 10% main board
- Realistic A-share fees (万三 min ¥5 commission, 0.05% sell stamp duty, transfer fee, slippage)
- Close-confirmed Chandelier ATR trailing profit lock & trend breakdown exits
- Optional Intraday T+0 (底仓做T: Reverse 高抛低吸 & Forward 低吸高抛) with exact PnL reconciliation
"""

from dataclasses import dataclass
from typing import List, Dict, Any, Optional
import pandas as pd

from config import TradingConfigV2, TIMEFRAME_BARS_PER_DAY


@dataclass
class TradeRecordV2:
    trade_id: int
    stock_code: str
    trade_type: str       # "SWING" | "T0_REVERSE" | "T0_FORWARD" | "PARTIAL_TP"
    entry_time: str
    entry_price: float
    exit_time: str
    exit_price: float
    shares: int
    gross_pnl: float
    total_fees: float
    net_pnl: float
    return_pct: float
    holding_bars: int
    holding_hours: float
    exit_reason: str


@dataclass
class BarSnapshotV2:
    datetime: str
    trade_date: str
    cash: float
    shares: int
    shares_available: int
    shares_frozen: int
    stock_value: float
    total_equity: float
    bar_return: float
    drawdown: float
    benchmark_equity: float
    in_position: bool
    alpha_score: float


class BacktestEngineV2:
    """Middle-frequency A-share bar-level backtesting engine."""

    def __init__(self, config: Optional[TradingConfigV2] = None):
        self.config = config or TradingConfigV2()

    def calculate_buy_fees(self, gross_cost: float) -> float:
        commission = max(gross_cost * self.config.commission_rate, self.config.min_commission)
        transfer_fee = gross_cost * self.config.transfer_fee_rate
        return commission + transfer_fee

    def calculate_sell_fees(self, gross_proceeds: float) -> float:
        commission = max(gross_proceeds * self.config.commission_rate, self.config.min_commission)
        transfer_fee = gross_proceeds * self.config.transfer_fee_rate
        stamp_duty = gross_proceeds * self.config.stamp_duty_rate
        return commission + transfer_fee + stamp_duty

    def _bars_per_day(self) -> int:
        return TIMEFRAME_BARS_PER_DAY.get(self.config.timeframe, 8)

    def _bar_hours(self) -> float:
        return 4.0 / self._bars_per_day()

    def _effective_risk_params(self, stock_code: str) -> Dict[str, float]:
        clean_code = "".join(filter(str.isdigit, str(stock_code)))
        is_20pct = self.config.auto_board_risk_scaling and clean_code.startswith(("300", "301", "688", "689"))
        scale = 1.30 if is_20pct else 1.0
        return {
            "take_profit_pct": self.config.take_profit_pct * (1.25 if is_20pct else 1.0),
            "stop_loss_pct": min(0.12, self.config.stop_loss_pct * scale),
            "trailing_activate_pct": self.config.trailing_activate_pct * scale,
            "atr_multiplier": self.config.atr_multiplier * (1.15 if is_20pct else 1.0),
        }

    def evaluate_exit_rule(
        self,
        entry_price: float,
        highest_price_seen: float,
        high_p: float,
        low_p: float,
        close_p: float,
        atr_val: float,
        ema_fast: float,
        ema_slow: float,
        vwap_val: float,
        holding_bars: int,
        stock_code: str = "002463",
        is_live: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if entry_price <= 0:
            return None

        rp = self._effective_risk_params(stock_code)
        cur_gain = (close_p - entry_price) / entry_price
        gate_gain = (highest_price_seen - entry_price) / entry_price

        # 1. Target Take Profit
        if cur_gain >= rp["take_profit_pct"]:
            return {
                "exit_price": close_p * (1.0 - self.config.slippage_pct),
                "exit_reason": f"Target Take Profit (+{rp['take_profit_pct'] * 100:.1f}%)",
            }

        # 2. Close-Confirmed Hard Stop Loss (avoids wick shakeouts; live uses real-time price)
        if cur_gain <= -rp["stop_loss_pct"]:
            return {
                "exit_price": close_p * (1.0 - self.config.slippage_pct),
                "exit_reason": f"Hard Stop Loss (-{rp['stop_loss_pct'] * 100:.1f}%)",
            }

        # 3. ATR Chandelier Trailing Profit Lock (close-confirmed)
        if gate_gain >= rp["trailing_activate_pct"]:
            breakeven_floor = entry_price * 1.015
            trailing_level = max(breakeven_floor, highest_price_seen - atr_val * rp["atr_multiplier"])
            if close_p <= trailing_level:
                return {
                    "exit_price": close_p * (1.0 - self.config.slippage_pct),
                    "exit_reason": "ATR Chandelier Profit Lock",
                }

        # 4. Trend Breakdown
        if close_p < ema_slow and ema_fast < ema_slow and cur_gain < -0.025:
            return {
                "exit_price": close_p * (1.0 - self.config.slippage_pct),
                "exit_reason": "Trend Breakdown",
            }

        # 5. Optional Stagnant Time-Stop
        if self.config.max_holding_days > 0:
            max_bars = self.config.max_holding_days * self._bars_per_day()
            if holding_bars >= max_bars and cur_gain < 0.015:
                return {
                    "exit_price": close_p * (1.0 - self.config.slippage_pct),
                    "exit_reason": f"Time-Stop ({self.config.max_holding_days}d Stagnant)",
                }

        return None

    def run(self, df: pd.DataFrame, stock_code: str = "002463") -> Dict[str, Any]:
        data = df.copy().reset_index(drop=True)
        n_bars = len(data)
        if n_bars < 30:
            raise ValueError(f"Insufficient intraday bars ({n_bars})")

        cash = float(self.config.initial_cash)
        shares_held = 0
        shares_available = 0
        shares_frozen = 0

        entry_price = 0.0
        entry_buy_fees = 0.0
        entry_time = ""
        entry_index = 0
        highest_price_seen = 0.0

        prev_trade_date = ""
        trading_day_idx = 0
        cooldown_until_day_idx = -1
        t0_leg: Optional[str] = None
        t0_ref_price: float = 0.0
        t0_ref_time: str = ""
        t0_ref_index: int = 0
        t0_qty: int = 0
        t0_open_fees: float = 0.0
        t0_done_today: bool = False

        trades: List[TradeRecordV2] = []
        equity_curve: List[BarSnapshotV2] = []

        bench_start_close = float(data.loc[0, "close"])
        bench_shares = int(self.config.initial_cash / bench_start_close) if bench_start_close > 0 else 0
        bench_cash = self.config.initial_cash - bench_shares * bench_start_close

        peak_equity = cash
        trade_counter = 0
        warmup = min(55, max(20, n_bars // 10))
        bar_hours = self._bar_hours()

        for i in range(n_bars):
            row = data.iloc[i]
            dt_str = str(row["datetime"])[:16]
            trade_date = str(row.get("trade_date", dt_str[:10]))
            bar_time = str(row.get("bar_time", dt_str[11:16]))
            high_p = float(row["high"])
            low_p = float(row["low"])
            close_p = float(row["close"])
            atr_val = float(row.get("atr", close_p * 0.012))
            ema_fast = float(row.get("ema_fast", close_p))
            ema_slow = float(row.get("ema_slow", close_p))
            vwap_val = float(row.get("vwap", close_p))
            alpha_score = float(row.get("alpha_score", 0.0))
            is_limit_up = bool(row.get("is_limit_up", False))
            is_limit_down = bool(row.get("is_limit_down", False))

            # --- 1. Calendar-Day T+1 Settlement ---
            if trade_date != prev_trade_date:
                # If a Reverse T+0 sell was not bought back before day rollover, record it as PARTIAL_TP
                if t0_leg == "REVERSE_OPEN" and t0_qty > 0:
                    trade_counter += 1
                    total_before = shares_held + t0_qty
                    alloc_buy = entry_buy_fees * (t0_qty / max(total_before, 1))
                    entry_buy_fees = max(0.0, entry_buy_fees - alloc_buy)
                    gross_pnl = (t0_ref_price - entry_price) * t0_qty
                    total_fees = alloc_buy + t0_open_fees
                    net_pnl = gross_pnl - total_fees
                    inv_cost = t0_qty * entry_price
                    trades.append(TradeRecordV2(
                        trade_id=trade_counter,
                        stock_code=stock_code,
                        trade_type="PARTIAL_TP",
                        entry_time=entry_time,
                        entry_price=round(entry_price, 3),
                        exit_time=t0_ref_time,
                        exit_price=round(t0_ref_price, 3),
                        shares=t0_qty,
                        gross_pnl=round(gross_pnl, 2),
                        total_fees=round(total_fees, 2),
                        net_pnl=round(net_pnl, 2),
                        return_pct=round((net_pnl / inv_cost) * 100.0 if inv_cost > 0 else 0.0, 2),
                        holding_bars=max(1, t0_ref_index - entry_index),
                        holding_hours=round(max(1, t0_ref_index - entry_index) * bar_hours, 1),
                        exit_reason="T+0 高抛部分止盈",
                    ))

                shares_available += shares_frozen
                shares_frozen = 0
                prev_trade_date = trade_date
                trading_day_idx += 1
                t0_leg = None
                t0_ref_price = 0.0
                t0_qty = 0
                t0_open_fees = 0.0
                t0_done_today = False

            stock_value = shares_held * close_p
            total_equity = cash + stock_value
            peak_equity = max(peak_equity, total_equity)
            drawdown = (total_equity - peak_equity) / peak_equity if peak_equity > 0 else 0.0
            bench_equity = bench_cash + bench_shares * close_p

            # --- 2. Check Full Swing Exits ---
            exited_this_bar = False
            if shares_held > 0 and shares_available > 0 and i > entry_index and not is_limit_down:
                highest_price_seen = max(highest_price_seen, high_p)
                holding_bars = i - entry_index

                exit_decision = self.evaluate_exit_rule(
                    entry_price=entry_price,
                    highest_price_seen=highest_price_seen,
                    high_p=high_p,
                    low_p=low_p,
                    close_p=close_p,
                    atr_val=atr_val,
                    ema_fast=ema_fast,
                    ema_slow=ema_slow,
                    vwap_val=vwap_val,
                    holding_bars=holding_bars,
                    stock_code=stock_code,
                    is_live=False,
                )

                exit_triggered = False
                exit_price = 0.0
                exit_reason = ""
                if exit_decision is not None:
                    exit_triggered = True
                    exit_price = exit_decision["exit_price"]
                    exit_reason = exit_decision["exit_reason"]
                elif i == n_bars - 1:
                    exit_triggered = True
                    exit_price = close_p
                    exit_reason = "End of Backtest Period"

                if exit_triggered:
                    # Flush any open Reverse T+0 leg before closing remaining position
                    if t0_leg == "REVERSE_OPEN" and t0_qty > 0:
                        trade_counter += 1
                        total_before = shares_held + t0_qty
                        alloc_buy = entry_buy_fees * (t0_qty / max(total_before, 1))
                        entry_buy_fees = max(0.0, entry_buy_fees - alloc_buy)
                        g_pnl = (t0_ref_price - entry_price) * t0_qty
                        t_fees = alloc_buy + t0_open_fees
                        n_pnl = g_pnl - t_fees
                        inv_c = t0_qty * entry_price
                        trades.append(TradeRecordV2(
                            trade_id=trade_counter,
                            stock_code=stock_code,
                            trade_type="PARTIAL_TP",
                            entry_time=entry_time,
                            entry_price=round(entry_price, 3),
                            exit_time=t0_ref_time,
                            exit_price=round(t0_ref_price, 3),
                            shares=t0_qty,
                            gross_pnl=round(g_pnl, 2),
                            total_fees=round(t_fees, 2),
                            net_pnl=round(n_pnl, 2),
                            return_pct=round((n_pnl / inv_c) * 100.0 if inv_c > 0 else 0.0, 2),
                            holding_bars=max(1, t0_ref_index - entry_index),
                            holding_hours=round(max(1, t0_ref_index - entry_index) * bar_hours, 1),
                            exit_reason="T+0 高抛部分止盈",
                        ))
                        t0_leg = None
                        t0_qty = 0

                    trade_counter += 1
                    sell_shares = shares_available
                    gross_proceeds = sell_shares * exit_price
                    sell_fees = self.calculate_sell_fees(gross_proceeds)
                    cash += gross_proceeds - sell_fees

                    ratio = sell_shares / max(shares_held, 1)
                    alloc_buy_fees = entry_buy_fees * ratio
                    entry_buy_fees = max(0.0, entry_buy_fees - alloc_buy_fees)

                    invested_cost = sell_shares * entry_price
                    gross_pnl = (exit_price - entry_price) * sell_shares
                    total_fees = alloc_buy_fees + sell_fees
                    net_pnl = gross_pnl - total_fees
                    ret_pct = (net_pnl / invested_cost) * 100.0 if invested_cost > 0 else 0.0

                    trades.append(TradeRecordV2(
                        trade_id=trade_counter,
                        stock_code=stock_code,
                        trade_type="SWING",
                        entry_time=entry_time,
                        entry_price=round(entry_price, 3),
                        exit_time=dt_str,
                        exit_price=round(exit_price, 3),
                        shares=sell_shares,
                        gross_pnl=round(gross_pnl, 2),
                        total_fees=round(total_fees, 2),
                        net_pnl=round(net_pnl, 2),
                        return_pct=round(ret_pct, 2),
                        holding_bars=max(1, holding_bars),
                        holding_hours=round(max(1, holding_bars) * bar_hours, 1),
                        exit_reason=exit_reason,
                    ))

                    shares_held -= sell_shares
                    shares_available = 0
                    exited_this_bar = True
                    t0_leg = None
                    if net_pnl < 0 and self.config.loss_cooldown_days > 0:
                        cooldown_until_day_idx = trading_day_idx + self.config.loss_cooldown_days
                    if shares_held == 0:
                        entry_price = 0.0
                        entry_buy_fees = 0.0
                        entry_time = ""
                        highest_price_seen = 0.0

            # --- 3. Optional Intraday T+0 (底仓做T) ---
            if self.config.enable_t0 and not exited_this_bar and shares_held > 0 and i < n_bars - 1:
                t0_overext = bool(row.get("t0_overext_signal", False))
                t0_dip = bool(row.get("t0_dip_signal", False))

                if t0_leg == "REVERSE_OPEN" and t0_qty >= self.config.lot_size and not is_limit_up:
                    target_buyback = t0_ref_price * (1.0 - self.config.t0_buyback_drop_pct)
                    vwap_pullback = close_p <= vwap_val * 0.998 and close_p <= t0_ref_price * 0.992
                    if close_p <= target_buyback or vwap_pullback:
                        exec_buy_p = close_p * (1.0 + self.config.slippage_pct)
                        affordable = (int((cash * 0.98) / exec_buy_p) // self.config.lot_size) * self.config.lot_size
                        buy_qty = min(t0_qty, affordable)
                        if buy_qty >= self.config.lot_size:
                            gross_cost = buy_qty * exec_buy_p
                            buy_fees = self.calculate_buy_fees(gross_cost)
                            if cash >= gross_cost + buy_fees:
                                cash -= gross_cost + buy_fees
                                shares_held += buy_qty
                                shares_frozen += buy_qty
                                trade_counter += 1
                                gross_pnl = (t0_ref_price - exec_buy_p) * buy_qty
                                total_fees = t0_open_fees + buy_fees
                                net_pnl = gross_pnl - total_fees
                                base_val = t0_ref_price * buy_qty
                                trades.append(TradeRecordV2(
                                    trade_id=trade_counter,
                                    stock_code=stock_code,
                                    trade_type="T0_REVERSE",
                                    entry_time=t0_ref_time,
                                    entry_price=round(t0_ref_price, 3),
                                    exit_time=dt_str,
                                    exit_price=round(exec_buy_p, 3),
                                    shares=buy_qty,
                                    gross_pnl=round(gross_pnl, 2),
                                    total_fees=round(total_fees, 2),
                                    net_pnl=round(net_pnl, 2),
                                    return_pct=round((net_pnl / base_val) * 100.0 if base_val > 0 else 0.0, 2),
                                    holding_bars=max(1, i - t0_ref_index),
                                    holding_hours=round(max(1, i - t0_ref_index) * bar_hours, 1),
                                    exit_reason="T+0 高抛低吸回补",
                                ))
                                t0_leg = None
                                t0_qty = 0
                                t0_done_today = True

                elif t0_leg == "FORWARD_OPEN" and t0_qty >= self.config.lot_size and shares_available >= t0_qty and not is_limit_down:
                    target_rebound = t0_ref_price * (1.0 + self.config.t0_rebound_gain_pct)
                    if close_p >= target_rebound:
                        exec_sell_p = close_p * (1.0 - self.config.slippage_pct)
                        sell_qty = t0_qty
                        gross_proceeds = sell_qty * exec_sell_p
                        sell_fees = self.calculate_sell_fees(gross_proceeds)
                        cash += gross_proceeds - sell_fees
                        old_shares = max(shares_held - sell_qty, 1)
                        entry_price = max(0.01, (shares_held * entry_price - sell_qty * t0_ref_price) / old_shares)
                        entry_buy_fees = max(0.0, entry_buy_fees - t0_open_fees)
                        shares_held -= sell_qty
                        shares_available -= sell_qty
                        trade_counter += 1
                        gross_pnl = (exec_sell_p - t0_ref_price) * sell_qty
                        total_fees = t0_open_fees + sell_fees
                        net_pnl = gross_pnl - total_fees
                        base_val = t0_ref_price * sell_qty
                        trades.append(TradeRecordV2(
                            trade_id=trade_counter,
                            stock_code=stock_code,
                            trade_type="T0_FORWARD",
                            entry_time=t0_ref_time,
                            entry_price=round(t0_ref_price, 3),
                            exit_time=dt_str,
                            exit_price=round(exec_sell_p, 3),
                            shares=sell_qty,
                            gross_pnl=round(gross_pnl, 2),
                            total_fees=round(total_fees, 2),
                            net_pnl=round(net_pnl, 2),
                            return_pct=round((net_pnl / base_val) * 100.0 if base_val > 0 else 0.0, 2),
                            holding_bars=max(1, i - t0_ref_index),
                            holding_hours=round(max(1, i - t0_ref_index) * bar_hours, 1),
                            exit_reason="T+0 低吸高抛获利",
                        ))
                        t0_leg = None
                        t0_qty = 0
                        t0_done_today = True

                elif t0_leg is None and not t0_done_today and bar_time <= "14:35":
                    if (
                        t0_overext
                        and shares_available >= self.config.lot_size * 2
                        and not is_limit_down
                        and entry_price > 0
                        and (close_p - entry_price) / entry_price >= 0.008
                    ):
                        qty = (int(shares_available * self.config.t0_fraction) // self.config.lot_size) * self.config.lot_size
                        qty = max(self.config.lot_size, min(qty, shares_available - self.config.lot_size))
                        if qty >= self.config.lot_size:
                            exec_sell_p = close_p * (1.0 - self.config.slippage_pct)
                            gross_proceeds = qty * exec_sell_p
                            sell_fees = self.calculate_sell_fees(gross_proceeds)
                            cash += gross_proceeds - sell_fees
                            shares_held -= qty
                            shares_available -= qty
                            t0_leg = "REVERSE_OPEN"
                            t0_ref_price = exec_sell_p
                            t0_ref_time = dt_str
                            t0_ref_index = i
                            t0_qty = qty
                            t0_open_fees = sell_fees

                    elif (
                        t0_dip
                        and shares_available >= self.config.lot_size
                        and not is_limit_up
                        and not is_limit_down
                    ):
                        exec_buy_p = close_p * (1.0 + self.config.slippage_pct)
                        max_cash_qty = (int((cash * 0.90) / exec_buy_p) // self.config.lot_size) * self.config.lot_size
                        qty = min(shares_available, max_cash_qty)
                        if qty >= self.config.lot_size:
                            gross_cost = qty * exec_buy_p
                            buy_fees = self.calculate_buy_fees(gross_cost)
                            if cash >= gross_cost + buy_fees:
                                cash -= gross_cost + buy_fees
                                new_total = shares_held + qty
                                entry_price = (shares_held * entry_price + qty * exec_buy_p) / new_total
                                entry_buy_fees += buy_fees
                                shares_held = new_total
                                shares_frozen += qty
                                t0_leg = "FORWARD_OPEN"
                                t0_ref_price = exec_buy_p
                                t0_ref_time = dt_str
                                t0_ref_index = i
                                t0_qty = qty
                                t0_open_fees = buy_fees

            # --- 4. Check Swing Entries if Flat ---
            in_cooldown = trading_day_idx < cooldown_until_day_idx
            if shares_held == 0 and not in_cooldown and i >= warmup and i < n_bars - 1:
                buy_signal = bool(row.get("raw_buy_signal", False))
                if buy_signal and not is_limit_up and not is_limit_down:
                    exec_buy_price = close_p * (1.0 + self.config.slippage_pct)
                    available_budget = cash * self.config.max_position_pct
                    buy_shares = (int(available_budget / exec_buy_price) // self.config.lot_size) * self.config.lot_size

                    if buy_shares >= self.config.lot_size:
                        gross_cost = buy_shares * exec_buy_price
                        buy_fees = self.calculate_buy_fees(gross_cost)
                        if cash >= gross_cost + buy_fees:
                            cash -= gross_cost + buy_fees
                            shares_held = buy_shares
                            shares_frozen = buy_shares
                            shares_available = 0

                            entry_price = exec_buy_price
                            entry_buy_fees = buy_fees
                            entry_time = dt_str
                            entry_index = i
                            highest_price_seen = high_p

            bar_total_equity = cash + shares_held * close_p
            prev_eq = equity_curve[-1].total_equity if equity_curve else self.config.initial_cash
            bar_ret = (bar_total_equity - prev_eq) / prev_eq if prev_eq > 0 else 0.0

            equity_curve.append(BarSnapshotV2(
                datetime=dt_str,
                trade_date=trade_date,
                cash=round(cash, 2),
                shares=shares_held,
                shares_available=shares_available,
                shares_frozen=shares_frozen,
                stock_value=round(shares_held * close_p, 2),
                total_equity=round(bar_total_equity, 2),
                bar_return=round(bar_ret, 6),
                drawdown=round(drawdown * 100.0, 2),
                benchmark_equity=round(bench_equity, 2),
                in_position=shares_held > 0,
                alpha_score=round(alpha_score, 1),
            ))

        return {
            "trades": trades,
            "equity_curve": equity_curve,
            "data": data,
            "config": self.config,
        }
