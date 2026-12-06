"""固定基线账户：给演化账户一个可比的对照。

基线完全机械、规则冻结、不经模型：
  1. 每日用固定的筛选参数取候选（与 market_screen 同口径，参数写死）；
  2. 空仓位时按综合分从高到低填入，等权，单票不超过上限；
  3. 收盘价跌破 60 日均线 → 次日开盘卖出。

为什么不用决策栈 gate：实测 2026-11-02 全市场候选跑 decide 全部返回 watch
（月线门槛在下跌市里直接卡死），基线会零成交、失去对照意义。
因此基线取"纯机械动量 top-N"，并把 decide 通过率作为诊断单独记录。

它的意义不是"跑赢"，而是让"演化"有参照：如果演化账户没有稳定超过这个机械基线，
那么"方法论改变"的实际价值就值得怀疑。

基线参数一旦确定就冻结，登记在 docs/CHANGELOG.md。改参数 = 换基线，必须新开账户。
"""
from __future__ import annotations

from datetime import datetime

from ci.app import App, execute_pending
from ci.broker.paper import OrderRequest

BASELINE_ACCOUNT = "baseline-v1"
BASELINE_CASH = 1_000_000.0

# 冻结参数（v1）
PARAMS = {
    "screen_min_amount_yi": 0.5,
    "screen_require_monthly_bull": False,
    "screen_limit": 30,
    "per_position_pct": 0.15,      # 单票 15%（5 只 = 75%，低于 80% 总仓上限）
    "max_positions": 5,
    "entry_rule": "screen composite top-N, no model gate",
    "exit_ma": 60,
    "exit_rule": "close < MA60",
    "rebalance": "daily",
    "version": "v1",
}


def ensure(app: App) -> None:
    try:
        app.broker.create_account(BASELINE_ACCOUNT, "机械基线 v1", BASELINE_CASH)
    except ValueError:
        pass


def run(app: App, trade_date: str, *, dry_run: bool = False) -> dict:
    """跑一次基线调仓。返回动作明细。"""
    ensure(app)
    acct = BASELINE_ACCOUNT
    # 先结算当日（按当日开盘价执行到期订单），再决定下一步调仓
    settle = execute_pending(app, trade_date, account_id=acct, only="open")
    state = app.broker.state(acct)
    cash = state["cash"]
    positions = {p["code"]: p for p in state["positions"]}
    actions: list[dict] = []

    # ---- 1. 退出：跌破 MA60 ----
    for code, pos in positions.items():
        bars = app.gateway.bars(code, None, trade_date, 90).get("bars") or []
        if len(bars) < PARAMS["exit_ma"]:
            continue
        closes = [b["close"] for b in bars]
        ma60 = sum(closes[-PARAMS["exit_ma"]:]) / PARAMS["exit_ma"]
        if closes[-1] < ma60:
            did = app.cognition.record_decision(
                trade_date=trade_date, kind="baseline_exit",
                thesis=f"[基线] {code} 收盘 {closes[-1]} < MA60 {ma60:.2f}，按冻结规则退出",
                chosen=f"sell {code} {pos['available_qty']}",
                falsifier="基线规则本身不试图预测，本决策不做认知假设",
                decision_id=f"bl-exit-{trade_date}-{code}", account=acct)
            if pos["available_qty"] > 0:
                if not dry_run:
                    res = app.broker.submit(acct, OrderRequest(
                        code=code, side="sell", qty=pos["available_qty"],
                        trade_date=_next_day(app, trade_date), decision_id=did,
                        reason="[基线] MA60 破位"), today=trade_date,
                        submitted_at=f"{trade_date}T18:00:00")
                    actions.append({"exit": code, **res})
                else:
                    actions.append({"exit": code, "dry_run": True})

    # ---- 2. 入场：机械动量 top-N（无模型 gate）----
    slots = PARAMS["max_positions"] - len(positions)
    diag = {"decide_checked": 0, "decide_buy": 0}
    if slots > 0:
        screen = app.gateway.screen(
            min_amount_yi=PARAMS["screen_min_amount_yi"],
            require_monthly_bull="0",
            limit=PARAMS["screen_limit"]).get("candidates") or []
        for cand in screen:
            if slots <= 0:
                break
            code = cand["code"]
            if code in positions:
                continue
            px = cand["close"]
            # 诊断：记录既有决策栈对同一标的的判断，不参与基线交易
            if diag["decide_checked"] < 5:
                try:
                    dec = app.gateway.decision(code, asof=trade_date).get("payload") or {}
                    diag["decide_checked"] += 1
                    if dec.get("action") == "buy":
                        diag["decide_buy"] += 1
                except Exception:  # noqa: BLE001
                    pass
            budget = min(BASELINE_CASH * PARAMS["per_position_pct"], cash * 0.95)
            qty = int(budget / px / 100) * 100
            if qty <= 0:
                actions.append({"skip": code, "reason": "资金不足一手"})
                continue
            did = app.cognition.record_decision(
                trade_date=trade_date, kind="baseline_entry",
                thesis=f"[基线] {code} 进入固定筛选前 N（composite={cand.get('composite')},"
                       f" 月线多头={cand['monthly_ma_bull']}, 20日均额={cand['amount_20d_avg_yi']}亿）",
                chosen=f"buy {code} {qty}",
                falsifier="基线不做认知假设；退出由 MA60 规则决定",
                decision_id=f"bl-entry-{trade_date}-{code}", account=acct)
            if not dry_run:
                res = app.broker.submit(acct, OrderRequest(
                    code=code, side="buy", qty=qty,
                    trade_date=_next_day(app, trade_date), decision_id=did,
                    reason="[基线] 固定规则入场"), today=trade_date,
                    submitted_at=f"{trade_date}T18:00:00", ref_price=px)
                actions.append({"entry": code, "qty": qty, "price": px, **res})
            else:
                actions.append({"entry": code, "qty": qty, "dry_run": True})
            cash -= qty * px
            slots -= 1

    return {"account": acct, "trade_date": trade_date, "params": PARAMS,
            "settlement": settle, "diagnostics": diag, "actions": actions,
            "generated_at": datetime.now().isoformat(timespec="seconds")}


def _next_day(app: App, trade_date: str) -> str:
    """下一个工作日。真正的节假日由 broker 的顺延机制处理（订单 trade_date<=当日即可执行）。"""
    from datetime import date, timedelta
    d = date.fromisoformat(trade_date) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()