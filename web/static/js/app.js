/**
 * Stock Trade Algo V2 - Middle-Frequency Frontend Controller
 * Supports 5m/15m/30m/60m ECharts K-line + VWAP + Alpha Score,
 * 9-Stock Batch Portfolio Backtest, Watchlist CRUD, and Live Paper Monitor.
 */

let klineChart = null;
let equityChart = null;
let portfolioChart = null;

document.addEventListener("DOMContentLoaded", () => {
    initCharts();
    initControls();
    initWatchlistHandlers();
    initPaperHandlers();
    runBacktest();
});

function initCharts() {
    if (document.getElementById("klineChart")) klineChart = echarts.init(document.getElementById("klineChart"), "dark");
    if (document.getElementById("equityChart")) equityChart = echarts.init(document.getElementById("equityChart"), "dark");
    if (document.getElementById("portfolioChart")) portfolioChart = echarts.init(document.getElementById("portfolioChart"), "dark");

    window.addEventListener("resize", () => {
        if (klineChart) klineChart.resize();
        if (equityChart) equityChart.resize();
        if (portfolioChart) portfolioChart.resize();
    });
}

function showToast(msg, type = "info") {
    const c = document.getElementById("toastContainer");
    if (!c) return;
    const t = document.createElement("div");
    t.className = `toast ${type}`;
    t.innerHTML = `<i class="fa-solid ${type === "success" ? "fa-circle-check" : type === "error" ? "fa-circle-exclamation" : "fa-circle-info"}"></i><span>${msg}</span>`;
    c.appendChild(t);
    setTimeout(() => { t.remove(); }, 3200);
}

function getStrategyPayload() {
    return {
        code: document.getElementById("stockCode").value.trim(),
        timeframe: document.getElementById("timeframeSelect").value,
        initial_cash: parseFloat(document.getElementById("initialCash").value || 100000),
        take_profit_pct: parseFloat(document.getElementById("takeProfitPct").value),
        stop_loss_pct: parseFloat(document.getElementById("stopLossPct").value),
        atr_multiplier: parseFloat(document.getElementById("atrMultiplier").value),
        entry_score_threshold: parseFloat(document.getElementById("entryScore").value),
        enable_daily_regime: document.getElementById("enableDailyRegime").checked,
        enable_t0: document.getElementById("enableT0").checked,
        auto_board_risk_scaling: document.getElementById("autoBoardScaling").checked,
        enable_oversold_swing: document.getElementById("enableOversoldSwing").checked,
    };
}

function initControls() {
    const bindRange = (id, dispId, fmt) => {
        const el = document.getElementById(id);
        const disp = document.getElementById(dispId);
        if (el && disp) el.addEventListener("input", e => { disp.textContent = fmt(parseFloat(e.target.value)); });
    };
    bindRange("takeProfitPct", "tpVal", v => `+${(v * 100).toFixed(1)}%`);
    bindRange("stopLossPct", "slVal", v => `-${(v * 100).toFixed(1)}%`);
    bindRange("atrMultiplier", "atrVal", v => `${v.toFixed(1)} × ATR`);
    bindRange("entryScore", "scoreVal", v => `${v.toFixed(0)} 分`);

    document.querySelectorAll(".tab-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
            document.querySelectorAll(".tab-content").forEach(c => c.classList.remove("active"));
            btn.classList.add("active");
            const target = document.getElementById(btn.getAttribute("data-tab"));
            if (target) target.classList.add("active");
            setTimeout(() => {
                if (klineChart) klineChart.resize();
                if (equityChart) equityChart.resize();
                if (portfolioChart) portfolioChart.resize();
            }, 50);
            if (btn.getAttribute("data-tab") === "paperTab") refreshPaperStatus();
        });
    });

    document.getElementById("backtestForm")?.addEventListener("submit", e => {
        e.preventDefault();
        runBacktest();
    });

    document.getElementById("runPortfolioBtn")?.addEventListener("click", () => runPortfolioBacktest());
    document.getElementById("timeframeSelect")?.addEventListener("change", () => runBacktest());

    const codeInput = document.getElementById("stockCode");
    if (codeInput) {
        codeInput.addEventListener("input", async () => {
            const code = codeInput.value.replace(/\D/g, "");
            if (code.length === 6) {
                try {
                    const res = await fetch(`/api/stock/resolve?code=${code}`);
                    const data = await res.json();
                    if (data.success) document.getElementById("currentStockName").textContent = data.name;
                } catch {}
            }
        });
    }
}

async function runBacktest() {
    const btn = document.getElementById("runBacktestBtn");
    const orig = btn.innerHTML;
    btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> 计算中...';
    btn.disabled = true;

    try {
        const res = await fetch("/api/backtest", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(getStrategyPayload()),
        });
        const data = await res.json();
        if (!data.success) {
            showToast(data.error || "回测失败", "error");
            return;
        }
        document.getElementById("currentStockName").textContent = data.stock_name;
        document.getElementById("chartInfoBadge").textContent =
            `${data.stock_name} (${data.stock_code}) · ${data.timeframe} · ${data.data_count}根K线 (${data.date_range})`;
        renderMetrics(data.metrics);
        renderKlineChart(data);
        renderEquityChart(data);
        renderTradeLogs(data.trade_logs);
    } catch (err) {
        showToast("请求失败: " + err.message, "error");
    } finally {
        btn.innerHTML = orig;
        btn.disabled = false;
    }
}

function renderMetrics(m) {
    if (!m) return;
    const retEl = document.getElementById("mTotalReturn");
    retEl.textContent = `${m.total_return_pct >= 0 ? "+" : ""}${m.total_return_pct.toFixed(2)}%`;
    retEl.className = `metric-value ${m.total_return_pct >= 0 ? "up" : "down"}`;
    document.getElementById("mExcessAlpha").textContent = `Alpha ${m.excess_return_pct >= 0 ? "+" : ""}${m.excess_return_pct.toFixed(1)}%`;
    document.getElementById("mBenchmarkCompare").textContent = `买入持有: ${m.benchmark_return_pct >= 0 ? "+" : ""}${m.benchmark_return_pct.toFixed(2)}%`;

    document.getElementById("mSharpe").textContent = m.sharpe_ratio.toFixed(2);
    document.getElementById("mCalmar").textContent = `Calmar: ${m.calmar_ratio.toFixed(2)} | Sortino: ${m.sortino_ratio.toFixed(2)}`;
    document.getElementById("mMaxDrawdown").textContent = `-${m.max_drawdown_pct.toFixed(2)}%`;
    document.getElementById("mVolatility").textContent = `年化波动率: ${m.annualized_volatility_pct.toFixed(1)}%`;

    document.getElementById("mWinRate").textContent = `${m.win_rate_pct.toFixed(1)}%`;
    document.getElementById("mProfitFactor").textContent = `PF: ${m.profit_factor.toFixed(2)} | 盈亏比: ${m.win_loss_ratio.toFixed(2)}`;

    document.getElementById("mTotalTrades").textContent = `${m.total_trades} 次 (${m.swing_trades}+${m.t0_trades}T)`;
    document.getElementById("mT0Pnl").textContent = `做T净利: ${m.t0_net_pnl >= 0 ? "+" : ""}¥${m.t0_net_pnl.toLocaleString()}`;

    document.getElementById("mFinalEquity").textContent = `¥${m.final_equity.toLocaleString("en-US", { minimumFractionDigits: 0 })}`;
    document.getElementById("mExposure").textContent = `风险暴露: ${m.market_exposure_pct}% | 均持仓: ${m.avg_holding_hours}h`;
}

function renderKlineChart(data) {
    if (!klineChart) return;
    const c = data.chart_data;
    const dates = c.dates;

    const buyPoints = (c.buy_markers || []).map(m => ({
        name: "买", coord: [m.date, m.price], value: `买\n¥${m.price}`,
        itemStyle: { color: "#ef4444" }, symbol: "arrow", symbolSize: 13, symbolOffset: [0, 10],
    }));
    const sellPoints = (c.sell_markers || []).map(m => ({
        name: "卖", coord: [m.date, m.price], value: `${m.return_pct >= 0 ? "+" : ""}${m.return_pct}%`,
        itemStyle: { color: "#10b981" }, symbol: "arrow", symbolRotate: 180, symbolSize: 13, symbolOffset: [0, -10],
    }));
    const t0Points = (c.t0_markers || []).map(m => ({
        name: "T+0", coord: [m.date, m.price], value: `T\n${m.pnl >= 0 ? "+" : ""}${Math.round(m.pnl)}`,
        itemStyle: { color: "#f59e0b" }, symbol: "diamond", symbolSize: 11,
    }));

    const startIdx = Math.max(0, Math.round((1 - Math.min(260, dates.length) / Math.max(dates.length, 1)) * 100));

    klineChart.setOption({
        backgroundColor: "transparent",
        tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
        axisPointer: { link: [{ xAxisIndex: "all" }] },
        legend: { top: 4, textStyle: { color: "#94a3b8", fontSize: 11 }, data: ["K线", "VWAP", "EMA8", "EMA21", "EMA55", "Alpha分", "MACD"] },
        grid: [
            { left: 56, right: 24, top: 38, height: "48%" },
            { left: 56, right: 24, top: "60%", height: "13%" },
            { left: 56, right: 24, top: "77%", height: "16%" },
        ],
        xAxis: [
            { type: "category", data: dates, boundaryGap: false, axisLine: { lineStyle: { color: "#334155" } }, axisLabel: { show: false } },
            { type: "category", gridIndex: 1, data: dates, boundaryGap: false, axisLabel: { show: false } },
            { type: "category", gridIndex: 2, data: dates, boundaryGap: false, axisLabel: { color: "#64748b", fontSize: 10 } },
        ],
        yAxis: [
            { scale: true, splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } } },
            { scale: true, gridIndex: 1, splitNumber: 2, axisLabel: { show: false }, splitLine: { show: false } },
            { scale: true, gridIndex: 2, splitNumber: 3, splitLine: { lineStyle: { color: "rgba(51,65,85,0.25)" } } },
        ],
        dataZoom: [
            { type: "inside", xAxisIndex: [0, 1, 2], start: startIdx, end: 100 },
            { type: "slider", xAxisIndex: [0, 1, 2], top: "95%", height: 18, start: startIdx, end: 100 },
        ],
        series: [
            {
                name: "K线", type: "candlestick", data: c.ohlc,
                itemStyle: { color: "#ef4444", color0: "#10b981", borderColor: "#ef4444", borderColor0: "#10b981" },
                markPoint: {
                    label: { fontSize: 10, color: "#fff" },
                    data: [...buyPoints, ...sellPoints, ...t0Points],
                },
            },
            { name: "VWAP", type: "line", data: c.vwap, smooth: false, showSymbol: false, lineStyle: { width: 1.4, color: "#f59e0b", type: "dashed" } },
            { name: "EMA8", type: "line", data: c.ema_fast, smooth: true, showSymbol: false, lineStyle: { width: 1.2, color: "#22d3ee" } },
            { name: "EMA21", type: "line", data: c.ema_slow, smooth: true, showSymbol: false, lineStyle: { width: 1.4, color: "#a855f7" } },
            { name: "EMA55", type: "line", data: c.ema_trend, smooth: true, showSymbol: false, lineStyle: { width: 1.3, color: "#64748b" } },
            {
                name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, data: c.volumes,
                itemStyle: {
                    color: p => (c.ohlc[p.dataIndex][1] >= c.ohlc[p.dataIndex][0] ? "rgba(239,68,68,0.6)" : "rgba(16,185,129,0.6)"),
                },
            },
            { name: "Alpha分", type: "line", xAxisIndex: 2, yAxisIndex: 2, data: c.alpha_score, showSymbol: false, lineStyle: { width: 1.5, color: "#34d399" } },
            {
                name: "MACD", type: "bar", xAxisIndex: 2, yAxisIndex: 2, data: c.macd_hist,
                itemStyle: { color: p => (p.value >= 0 ? "rgba(239,68,68,0.75)" : "rgba(16,185,129,0.75)") },
            },
        ],
    }, true);
}

function renderEquityChart(data) {
    if (!equityChart) return;
    const eq = data.equity_data;
    equityChart.setOption({
        backgroundColor: "transparent",
        tooltip: { trigger: "axis" },
        legend: { top: 6, data: ["V2 中频策略净值", "买入持有基准", "回撤 (%)"] },
        grid: [
            { left: 65, right: 30, top: 42, height: "54%" },
            { left: 65, right: 30, top: "70%", height: "22%" },
        ],
        xAxis: [
            { type: "category", data: eq.dates, axisLabel: { show: false } },
            { type: "category", gridIndex: 1, data: eq.dates, axisLabel: { color: "#64748b", fontSize: 10 } },
        ],
        yAxis: [
            { scale: true, splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } } },
            { scale: true, gridIndex: 1, splitLine: { lineStyle: { color: "rgba(51,65,85,0.25)" } } },
        ],
        series: [
            { name: "V2 中频策略净值", type: "line", data: eq.strategy, showSymbol: false, lineStyle: { width: 2.2, color: "#10b981" } },
            { name: "买入持有基准", type: "line", data: eq.benchmark, showSymbol: false, lineStyle: { width: 1.5, color: "#64748b", type: "dashed" } },
            { name: "回撤 (%)", type: "line", xAxisIndex: 1, yAxisIndex: 1, data: eq.drawdown, showSymbol: false, areaStyle: { color: "rgba(239,68,68,0.25)" }, lineStyle: { width: 1.2, color: "#ef4444" } },
        ],
    }, true);
}

function renderTradeLogs(logs) {
    document.getElementById("tradeCountBadge").textContent = logs.length;
    const body = document.getElementById("tradesTableBody");
    if (!logs.length) {
        body.innerHTML = '<tr><td colspan="12" class="empty-state">无成交记录</td></tr>';
        return;
    }
    body.innerHTML = logs.slice().reverse().map(t => {
        const typeCls = t.trade_type.startsWith("T0") ? "t0" : (t.trade_type === "PARTIAL_TP" ? "partial" : "swing");
        const pnlCls = t.net_pnl >= 0 ? "pnl-pos" : "pnl-neg";
        return `<tr>
            <td>${t.trade_id}</td>
            <td><span class="type-badge ${typeCls}">${t.trade_type}</span></td>
            <td>${t.entry_date}</td>
            <td>¥${t.entry_price.toFixed(3)}</td>
            <td>${t.exit_date}</td>
            <td>¥${t.exit_price.toFixed(3)}</td>
            <td>${t.shares}</td>
            <td>¥${t.fees.toFixed(2)}</td>
            <td class="${pnlCls}">${t.net_pnl >= 0 ? "+" : ""}¥${t.net_pnl.toFixed(2)}</td>
            <td class="${pnlCls}">${t.return_pct >= 0 ? "+" : ""}${t.return_pct.toFixed(2)}%</td>
            <td>${t.holding_hours}h (${t.holding_bars}bar)</td>
            <td>${t.exit_reason}</td>
        </tr>`;
    }).join("");
}

async function runPortfolioBacktest() {
    const btn = document.getElementById("runPortfolioBtn");
    const orig = btn.innerHTML;
    btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> 正在批测 9 股...';
    btn.disabled = true;

    document.querySelector('[data-tab="portfolioTab"]')?.click();
    try {
        const res = await fetch("/api/backtest/portfolio", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(getStrategyPayload()),
        });
        const data = await res.json();
        if (!data.success) {
            showToast(data.error || "组合回测失败", "error");
            return;
        }
        const s = data.summary;
        document.getElementById("portfolioSummaryBar").innerHTML = `
            <span>周期: <strong>${data.timeframe}</strong></span>
            <span>标的数: <strong>${s.stock_count} 支</strong></span>
            <span>总初始: <strong>¥${s.total_initial.toLocaleString()}</strong></span>
            <span>总期末: <strong class="${s.total_return_pct >= 0 ? "pnl-pos" : "pnl-neg"}">¥${s.total_final.toLocaleString()} (${s.total_return_pct >= 0 ? "+" : ""}${s.total_return_pct}%)</strong></span>
            <span>均值夏普: <strong>${s.avg_sharpe}</strong></span>
            <span>做T累计贡献: <strong class="pnl-pos">+¥${s.total_t0_pnl.toLocaleString()}</strong></span>
        `;
        if (portfolioChart) {
            portfolioChart.setOption({
                backgroundColor: "transparent",
                tooltip: { trigger: "axis" },
                legend: { top: 4, data: ["9股中频组合总资产", "等权买入持有"] },
                grid: { left: 72, right: 24, top: 38, bottom: 30 },
                xAxis: { type: "category", data: data.chart.dates },
                yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } } },
                series: [
                    { name: "9股中频组合总资产", type: "line", data: data.chart.strategy, showSymbol: false, lineStyle: { width: 2.3, color: "#10b981" } },
                    { name: "等权买入持有", type: "line", data: data.chart.benchmark, showSymbol: false, lineStyle: { width: 1.5, color: "#64748b", type: "dashed" } },
                ],
            }, true);
        }
        document.getElementById("portfolioTableBody").innerHTML = data.rows.map(r => `<tr>
            <td>${r.code}</td><td>${r.name}</td><td>${r.bars}</td><td>${r.days}</td>
            <td class="${r.total_return_pct >= 0 ? "pnl-pos" : "pnl-neg"}">${r.total_return_pct >= 0 ? "+" : ""}${r.total_return_pct}%</td>
            <td>${r.benchmark_return_pct >= 0 ? "+" : ""}${r.benchmark_return_pct}%</td>
            <td class="${r.excess_return_pct >= 0 ? "pnl-pos" : "pnl-neg"}">${r.excess_return_pct >= 0 ? "+" : ""}${r.excess_return_pct}%</td>
            <td>${r.sharpe_ratio.toFixed(2)}</td>
            <td>-${r.max_drawdown_pct.toFixed(2)}%</td>
            <td>${r.win_rate_pct.toFixed(1)}%</td>
            <td>${r.profit_factor.toFixed(2)}</td>
            <td>${r.total_trades} (${r.t0_trades}T)</td>
            <td class="pnl-pos">+¥${r.t0_net_pnl.toFixed(0)}</td>
            <td>¥${r.final_equity.toLocaleString()}</td>
        </tr>`).join("");
        showToast("9股组合批测完成", "success");
    } catch (err) {
        showToast("组合批测错误: " + err.message, "error");
    } finally {
        btn.innerHTML = orig;
        btn.disabled = false;
    }
}

function initWatchlistHandlers() {
    const container = document.getElementById("watchlistContainer");
    const bindPills = () => {
        container?.querySelectorAll(".watchlist-pill").forEach(pill => {
            const code = pill.getAttribute("data-code");
            pill.querySelector(".pill-select-btn")?.addEventListener("click", () => {
                container.querySelectorAll(".watchlist-pill").forEach(p => p.classList.remove("active"));
                pill.classList.add("active");
                document.getElementById("stockCode").value = code;
                runBacktest();
            });
            pill.querySelector(".pill-del-btn")?.addEventListener("click", async e => {
                e.stopPropagation();
                await deleteStock(code);
            });
        });
    };
    bindPills();

    const modal = document.getElementById("addStockModal");
    document.getElementById("openAddModalBtn")?.addEventListener("click", () => { modal.style.display = "flex"; });
    document.getElementById("closeAddModalBtn")?.addEventListener("click", () => { modal.style.display = "none"; });
    document.getElementById("cancelAddModalBtn")?.addEventListener("click", () => { modal.style.display = "none"; });

    document.getElementById("modalStockCode")?.addEventListener("input", async e => {
        const code = e.target.value.replace(/\D/g, "");
        if (code.length === 6) {
            const r = await fetch(`/api/stock/resolve?code=${code}`).then(x => x.json()).catch(() => ({}));
            if (r.success) {
                document.getElementById("modalStockName").value = r.name;
                document.getElementById("modalResolvedBadge").textContent = r.name;
            }
        }
    });

    document.getElementById("addStockForm")?.addEventListener("submit", async e => {
        e.preventDefault();
        const code = document.getElementById("modalStockCode").value.trim();
        const name = document.getElementById("modalStockName").value.trim();
        const desc = document.getElementById("modalStockDesc").value.trim();
        const res = await fetch("/api/watchlist/add", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ code, name, desc }),
        }).then(x => x.json());
        if (res.success) {
            renderWatchlistPills(res.watchlist);
            modal.style.display = "none";
            showToast(res.message, "success");
        } else {
            showToast(res.message || "添加失败", "error");
        }
    });

    document.getElementById("sidebarAddWatchlistBtn")?.addEventListener("click", async () => {
        const code = document.getElementById("stockCode").value.trim();
        const res = await fetch("/api/watchlist/add", {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
        }).then(x => x.json());
        if (res.success) { renderWatchlistPills(res.watchlist); showToast(res.message, "success"); }
        else showToast(res.message || "操作失败", "error");
    });

    document.getElementById("sidebarRemoveWatchlistBtn")?.addEventListener("click", () => {
        deleteStock(document.getElementById("stockCode").value.trim());
    });

    document.getElementById("resetWatchlistBtn")?.addEventListener("click", async () => {
        const res = await fetch("/api/watchlist/reset", { method: "POST" }).then(x => x.json());
        if (res.success) { renderWatchlistPills(res.watchlist); showToast(res.message, "success"); }
    });

    async function deleteStock(code) {
        const res = await fetch("/api/watchlist/delete", {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
        }).then(x => x.json());
        if (res.success) { renderWatchlistPills(res.watchlist); showToast(res.message, "success"); }
        else showToast(res.message || "移除失败", "error");
    }

    function renderWatchlistPills(list) {
        const activeCode = document.getElementById("stockCode").value.trim();
        container.innerHTML = list.map(item => `
            <div class="watchlist-pill ${item.code === activeCode ? "active" : ""}" data-code="${item.code}">
                <button class="pill-select-btn" type="button" title="${item.desc || item.name}">
                    <span class="code">${item.code}</span><span class="name">${item.name}</span>
                </button>
                <button class="pill-del-btn" type="button" data-code="${item.code}"><i class="fa-solid fa-xmark"></i></button>
            </div>
        `).join("");
        bindPills();
    }
}

function initPaperHandlers() {
    document.getElementById("paperScanNowBtn")?.addEventListener("click", async () => {
        showToast("正在扫描9只股票最新中频信号...", "info");
        const res = await fetch("/api/paper/scan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ allow_trade: true }) }).then(x => x.json());
        if (res.success) {
            renderPaperPortfolio(res.portfolio, res.notifications);
            showToast(`扫描完成，触发 ${res.executed_trades.length} 笔成交`, "success");
        }
    });
    document.getElementById("paperReportNowBtn")?.addEventListener("click", async () => {
        const res = await fetch("/api/paper/report", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ send_wechat: true }) }).then(x => x.json());
        if (res.success) {
            renderPaperPortfolio(res.portfolio, res.notifications);
            showToast("今日闭市汇报已生成并推送", "success");
        }
    });
    document.getElementById("paperResetBtn")?.addEventListener("click", async () => {
        if (!confirm("确定重置 V2 90万模拟盘账户？")) return;
        const res = await fetch("/api/paper/reset", { method: "POST" }).then(x => x.json());
        if (res.success) { refreshPaperStatus(); showToast(res.message, "success"); }
    });
    document.getElementById("saveWechatBtn")?.addEventListener("click", async () => {
        const provider = document.getElementById("wechatProvider").value;
        const secret = document.getElementById("wechatSecretInput").value.trim();
        const payload = { provider, enabled: true };
        if (secret) {
            if (provider === "serverchan") payload.serverchan_key = secret;
            else if (provider === "pushplus") payload.pushplus_token = secret;
            else payload.wecom_webhook = secret;
        }
        const res = await fetch("/api/paper/wechat/config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }).then(x => x.json());
        if (res.success) {
            document.getElementById("wechatSecretInput").value = "";
            refreshPaperStatus();
            showToast("微信推送配置已保存", "success");
        }
    });
    document.getElementById("testWechatBtn")?.addEventListener("click", async () => {
        const res = await fetch("/api/paper/wechat/test", { method: "POST" }).then(x => x.json());
        if (res.success) {
            refreshPaperStatus();
            showToast(`测试消息状态: ${res.result.detail}`, res.result.status === "sent" ? "success" : "info");
        }
    });
}

async function refreshPaperStatus() {
    const res = await fetch("/api/paper/status").then(x => x.json()).catch(() => ({}));
    if (!res.success) return;
    renderPaperPortfolio(res.portfolio, res.notifications, res.wechat);
}

function renderStockBoardRows(p) {
    if (!p) return;
    const rows = p.accounts || [];
    const held = rows.filter(r => (r.shares_held || 0) > 0);
    const activeCode = (document.getElementById("stockCode")?.value || "").trim();

    const targetBox = document.getElementById("targetListContainer");
    if (targetBox) {
        if (rows.length === 0) {
            targetBox.innerHTML = '<span class="list-empty-hint">暂未生成中证800目标列表</span>';
        } else {
            targetBox.innerHTML = rows.map(r => `
                <div class="stock-row-pill target-pill ${r.code === activeCode ? "active" : ""}" data-code="${r.code}" data-name="${r.name}">
                    <button class="pill-select-btn" type="button" title="${(r.selection_reason || r.signal_status || r.name).replace(/"/g, '&quot;')}">
                        <span class="code">${r.code}</span>
                        <span class="name">${r.name}</span>
                        <span class="pill-score">α${Math.round(r.alpha_score || r.selection_score || 0)}</span>
                    </button>
                </div>
            `).join("");
        }
    }
    const targetMeta = document.getElementById("targetListMeta");
    if (targetMeta) {
        const startTag = p.start_trading_date ? ` · ${p.start_trading_date}起` : "";
        targetMeta.textContent = `中证800 · ${rows.length} 支${startTag}`;
    }

    const holdBox = document.getElementById("holdingsListContainer");
    if (holdBox) {
        if (held.length === 0) {
            holdBox.innerHTML = '<span class="list-empty-hint">暂无持仓（空仓待开盘 / 等待策略信号）</span>';
        } else {
            holdBox.innerHTML = held.map(r => {
                const pnl = Number(r.position_return_pct || 0);
                const cls = pnl >= 0 ? "pos" : "neg";
                const sign = pnl >= 0 ? "+" : "";
                return `
                    <div class="stock-row-pill holding-pill ${cls} ${r.code === activeCode ? "active" : ""}" data-code="${r.code}" data-name="${r.name}">
                        <button class="pill-select-btn" type="button" title="持股 ${r.shares_held} 股 (可卖 ${r.shares_available}) | 成本 ¥${Number(r.entry_price || 0).toFixed(2)}">
                            <span class="code">${r.code}</span>
                            <span class="name">${r.name}</span>
                            <span class="pill-qty">${r.shares_held}股</span>
                            <span class="pill-pnl">${sign}${pnl.toFixed(2)}%</span>
                        </button>
                    </div>
                `;
            }).join("");
        }
    }
    const holdMeta = document.getElementById("holdingsListMeta");
    if (holdMeta) holdMeta.textContent = `${held.length} 支持仓`;
}

function bindStockBoardRowClicks() {
    ["targetListContainer", "holdingsListContainer"].forEach(id => {
        const box = document.getElementById(id);
        if (!box || box.dataset.bound) return;
        box.dataset.bound = "1";
        box.addEventListener("click", (e) => {
            const pill = e.target.closest(".stock-row-pill");
            if (!pill) return;
            const code = pill.getAttribute("data-code");
            document.querySelectorAll(".watchlist-pill, .stock-row-pill").forEach(p => p.classList.remove("active"));
            pill.classList.add("active");
            const stockInput = document.getElementById("stockCode");
            if (stockInput && code) {
                stockInput.value = code;
                runBacktest();
            }
        });
    });
}
document.addEventListener("DOMContentLoaded", bindStockBoardRowClicks);

function renderPaperPortfolio(p, notifications, wechat) {
    if (!p) return;
    renderStockBoardRows(p);
    const s = p.summary;
    document.getElementById("paperInitialCap").textContent = `¥${s.total_initial.toLocaleString()}`;
    document.getElementById("paperTotalEquity").textContent = `¥${s.total_equity.toLocaleString("en-US", { minimumFractionDigits: 2 })}`;
    const pnlEl = document.getElementById("paperTotalPnl");
    pnlEl.textContent = `${s.total_pnl >= 0 ? "+" : ""}¥${s.total_pnl.toFixed(2)} (${s.total_return_pct >= 0 ? "+" : ""}${s.total_return_pct.toFixed(2)}%) · T+0: ¥${s.total_t0_pnl.toFixed(0)}`;
    pnlEl.className = `paper-stat-value ${s.total_pnl >= 0 ? "pnl-pos" : "pnl-neg"}`;
    document.getElementById("paperSchedulerBadge").textContent = s.scheduler_running ? `运行中 (${s.timeframe} 收盘前扫描)` : "已停止";
    document.getElementById("paperLastCheckText").textContent = `上次扫描：${s.last_scan_time || "尚未扫描"}`;

    if (wechat) {
        const hasKey = wechat.has_serverchan_key || wechat.has_pushplus_token || wechat.has_wecom_webhook;
        document.getElementById("wechatProvider").value = wechat.provider || "serverchan";
        document.getElementById("wechatStatusPill").textContent = hasKey ? `已配置 (${wechat.provider})` : "待配置 Key";
    }

    document.getElementById("paperAccountsBody").innerHTML = p.accounts.map(r => `<tr>
        <td>${r.code}</td><td>${r.name}</td><td>¥${r.last_price.toFixed(2)}</td>
        <td class="${r.pct_change >= 0 ? "pnl-pos" : "pnl-neg"}">${r.pct_change >= 0 ? "+" : ""}${r.pct_change.toFixed(2)}%</td>
        <td><strong>${r.alpha_score.toFixed(0)}</strong></td>
        <td>${r.vwap_dev_pct >= 0 ? "+" : ""}${r.vwap_dev_pct.toFixed(2)}%</td>
        <td>${r.signal_status}</td>
        <td>${r.shares_held} (${r.shares_available})</td>
        <td>${r.shares_held > 0 ? "¥" + r.entry_price.toFixed(2) : "-"}</td>
        <td>¥${r.total_equity.toLocaleString()}</td>
        <td class="${r.total_pnl >= 0 ? "pnl-pos" : "pnl-neg"}">${r.total_pnl >= 0 ? "+" : ""}¥${r.total_pnl.toFixed(2)}</td>
    </tr>`).join("");

    const tList = document.getElementById("paperTradesList");
    tList.innerHTML = p.trades.length ? p.trades.map(t => `<div class="log-item">
        <div><strong>${t.action}</strong> ${t.name}(${t.code}) @ ¥${t.price} × ${t.shares}</div>
        <div style="color:#94a3b8">${t.timestamp} · ${t.reason}</div>
    </div>`).join("") : '<div class="empty-state-mini">暂无成交记录</div>';

    if (notifications) {
        const nList = document.getElementById("paperNotifList");
        nList.innerHTML = notifications.length ? notifications.map(n => `<div class="log-item">
            <div><strong>[${n.status}]</strong> ${n.title}</div>
            <div style="color:#94a3b8">${n.timestamp} · ${n.detail}</div>
        </div>`).join("") : '<div class="empty-state-mini">暂无通知记录</div>';
    }
}
