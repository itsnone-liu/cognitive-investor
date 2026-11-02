"""日报与评价。

评价分三层（与实验方案一致）：
- 投资层：净值、回撤、成本、无效交易；
- 认知层：今天有没有认识变化、依据是什么、改变了什么行动；
- 记忆层：恢复上下文规模、过期/矛盾条目、重复错误。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ci.app import App


def build_daily_report(app: App, trade_date: str) -> str:
    cog = app.cognition
    lines = [f"# 实验日报 {trade_date}", "", f"_生成于 {datetime.now().isoformat(timespec='seconds')}_", ""]

    # ---- 1. 投资层 ----
    lines += ["## 一、投资层", ""]
    try:
        st = app.broker.state(app.account_id)
        nav = st.get("nav") or {}
        lines += [f"- 净值：{nav.get('nav', '—')}　现金：{st['cash']}"
                  f"　市值：{nav.get('market_value', '—')}　回撤：{nav.get('drawdown', '—')}"]
        if st["positions"]:
            for p in st["positions"]:
                lines.append(f"  - {p['code']} {p['qty']} 股，成本 {p['avg_cost']}")
        else:
            lines.append("- 持仓：空")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"- ⚠️ 账户读取失败：{exc}")

    fills = app.broker._conn.execute(
        "SELECT code,side,qty,price,commission,stamp_duty,transfer_fee,slippage_cost"
        " FROM fills WHERE account_id=? AND trade_date=?", (app.account_id, trade_date)).fetchall()
    if fills:
        lines.append("")
        lines.append("**当日成交**")
        total_cost = 0.0
        for f in fills:
            cost = f["commission"] + f["stamp_duty"] + f["transfer_fee"]
            total_cost += cost + f["slippage_cost"]
            lines.append(f"- {f['side']} {f['code']} {f['qty']}@{f['price']}"
                         f"（费用 {cost:.2f}，滑点成本 {f['slippage_cost']:.2f}）")
        lines.append(f"- 当日交易摩擦合计：**{total_cost:.2f}** 元")
    else:
        lines.append("- 当日无成交")

    rejected = app.broker._conn.execute(
        "SELECT code,side,qty,reject_reason FROM orders WHERE account_id=? AND trade_date=?"
        " AND status IN ('rejected','expired')", (app.account_id, trade_date)).fetchall()
    if rejected:
        lines += ["", "**被规则拒绝/失效的订单**"]
        for r in rejected:
            lines.append(f"- {r['side']} {r['code']} {r['qty']}：{r['reject_reason']}")

    # ---- 2. 认知层 ----
    lines += ["", "## 二、认知层", ""]
    decisions = app.broker._conn  # noqa: F841  (仅为一致性)
    todays_decisions = cog.conn.execute(
        "SELECT id,trade_date,kind,thesis,falsifier FROM decisions WHERE trade_date=?"
        " OR substr(created_at,1,10)=?", (trade_date, trade_date)).fetchall()
    if todays_decisions:
        lines.append("**当日封存决策**")
        for d in todays_decisions:
            lines.append(f"- `{d['id']}` [{d['kind']}] {d['thesis'][:160]}")
            lines.append(f"  - 推翻条件：{d['falsifier'][:120]}")
    else:
        lines.append("- 当日无封存决策")

    evo = [e for e in cog.evolution(limit=50) if str(e["ts"])[:10] == trade_date]
    lines += ["", "**认识变化**", ""]
    if evo:
        for e in evo:
            lines.append(f"- {e.get('title') or e['node_id']} v{e['from_version']}→v{e['to_version']}"
                         f" [{e['change_kind']}]：{e['trigger'][:120]}")
    else:
        lines.append("- 无（这是正常的：改变认识应当稀少）")

    preds = cog.conn.execute(
        "SELECT id,statement,check_date,status,outcome FROM predictions"
        " WHERE check_date=? OR (checked_at IS NOT NULL AND substr(checked_at,1,10)=?)",
        (trade_date, trade_date)).fetchall()
    lines += ["", "**与预期对照**", ""]
    if preds:
        for p in preds:
            mark = {"open": "⏳ 待核", "checked": "✅ 兑现", "refuted": "❌ 推翻",
                    "inconclusive": "❔ 无法判断"}.get(p["status"], p["status"])
            lines.append(f"- {mark} `{p['id']}` {p['statement'][:140]}")
            if p["outcome"]:
                lines.append(f"  - 结果：{p['outcome'][:200]}")
    else:
        lines.append("- 当日无到期预期")

    # ---- 3. 记忆层与运行 ----
    lines += ["", "## 三、记忆层与运行", ""]
    nodes = cog.nodes("active")
    lines.append(f"- 当前有效认知节点：{len(nodes)} 条；活跃问题："
                 f"{len(cog.problems(status='open', limit=100))} 个")
    stale = _stale_nodes(cog, trade_date)
    if stale:
        lines.append(f"- ⚠️ 超过 90 天未更新的节点：{len(stale)} 条（{', '.join(stale[:5])}）")
    usage = app.router.audit.daily_usage()
    lines.append(f"- 模型调用：{usage['calls']} 次（成功 {usage['ok']}，切层 {usage['fallbacks']}）"
                 f"，prompt {usage['prompt_tokens']} tokens，completion {usage['completion_tokens']}")
    runs = [r for r in app.runner.runs(limit=20) if r["trade_date"] == trade_date]
    for r in runs:
        lines.append(f"- 任务 {r['task_type']}：{r['status']}，{r['step']} 步，模型 {r['model_used']}")

    # ---- 4. 数据 ----
    lines += ["", "## 四、数据状态", ""]
    try:
        f = app.gateway.health()
        lines.append(f"- 行情截止：{(f.get('market') or {}).get('index_last_date')}")
        lines.append(f"- 资金面截止：{f.get('capital_data_through')}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"- ⚠️ 网关不可达：{exc}")

    text = "\n".join(lines) + "\n"
    out = app.cfg.data_root / "reports" / f"{trade_date}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return str(out)


def _stale_nodes(cog, trade_date: str, days: int = 90) -> list[str]:
    from datetime import date
    try:
        ref = date.fromisoformat(trade_date)
    except ValueError:
        return []
    out = []
    for n in cog.nodes("active"):
        try:
            up = date.fromisoformat(str(n["updated_at"])[:10])
        except (ValueError, TypeError):
            continue
        if (ref - up).days > days:
            out.append(n["id"])
    return out


def _account_perf(app: App, account_id: str, initial: float) -> dict:
    try:
        series = app.broker.nav_series(account_id, limit=250)
    except Exception:  # noqa: BLE001
        return {"exists": False}
    return {
        "exists": bool(series),
        "days": len(series),
        "latest_nav": series[-1]["nav"] if series else initial,
        "return": round(series[-1]["nav"] / initial - 1, 6) if series else 0.0,
        "max_drawdown": round(max((r["drawdown"] for r in series), default=0.0), 6),
    }


def index_reference(app: App, code: str = "sh000300", lookback: int = 60) -> dict:
    """市场参照：宽基指数同期涨幅（账户起点越低，越要按同期比）。"""
    try:
        bars = app.gateway.bars(code, limit=lookback).get("bars") or []
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    if len(bars) < 2:
        return {"error": "无数据"}
    return {"code": code, "from": bars[0]["date"], "to": bars[-1]["date"],
            "return": round(bars[-1]["close"] / bars[0]["close"] - 1, 6)}


def evaluation_summary(app: App, limit: int = 60) -> dict:
    """阶段性评价：投资表现 + 认知活跃度 + 运行可靠性。"""
    series = app.broker.nav_series(app.account_id, limit=limit)
    navs = [r["nav"] for r in series]
    peak, mdd = 0.0, 0.0
    for v in navs:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1 - v / peak)
    initial = app.cfg.broker.initial_cash
    fills = app.broker._conn.execute(
        "SELECT COUNT(*) c, SUM(commission+stamp_duty+transfer_fee+slippage_cost) s"
        " FROM fills WHERE account_id=?", (app.account_id,)).fetchone()
    from ci.baseline import BASELINE_ACCOUNT, BASELINE_CASH

    return {
        "alpha_account": _account_perf(app, app.account_id, initial),
        "baseline_account": _account_perf(app, BASELINE_ACCOUNT, BASELINE_CASH),
        "index_reference": index_reference(app),
        "days": len(series),
        "start_nav": navs[0] if navs else initial,
        "latest_nav": navs[-1] if navs else initial,
        "total_return": round((navs[-1] / initial - 1), 6) if navs else 0.0,
        "max_drawdown": round(mdd, 6),
        "trades": fills["c"] or 0,
        "total_costs": round(fills["s"] or 0.0, 2),
        "cost_ratio": round((fills["s"] or 0.0) / initial, 6),
        "cognition_nodes": len(app.cognition.nodes("active")),
        "cognition_changes": len(app.cognition.evolution(limit=1000)),
        "open_problems": len(app.cognition.problems(status="open", limit=100)),
        "checked_predictions": app.cognition.conn.execute(
            "SELECT COUNT(*) c FROM predictions WHERE status!='open'").fetchone()["c"],
        "open_predictions": app.cognition.conn.execute(
            "SELECT COUNT(*) c FROM predictions WHERE status='open'").fetchone()["c"],
    }