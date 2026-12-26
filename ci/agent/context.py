"""上下文构建：新 Session 默认加载什么。

目标是"有效工作记忆"的规模——不是把历史全灌进去。
默认只装：任务、约束、当前框架、世界模型、账户、活跃问题、到期预期、必要索引。
"""
from __future__ import annotations

import json
from datetime import datetime

from ci.broker.paper import Broker
from ci.cognition.store import CognitionStore

CHAR_BUDGET = 24_000  # 约 6-8k tokens，按模型上下文调整


def build_context(*, cognition: CognitionStore, broker: Broker, account_id: str,
                  trade_date: str, freshness: dict, extra: str = "") -> str:
    parts: list[str] = []

    # 1) 数据可用性（最容易被忽略、后果最严重）
    parts.append(_freshness_block(freshness))

    # 2) 当前框架
    nodes = cognition.nodes("active")
    if nodes:
        parts.append("## 当前认知框架（现行有效）")
        for n in nodes:
            line = f"- [{n['kind']}] **{n['title']}**（v{n['version']}，`{n['id']}`）：{n['claim']}"
            if n["boundary"]:
                line += f"\n  - 适用条件：{n['boundary']}"
            if n["counter_examples"]:
                line += f"\n  - 已知反例：{n['counter_examples']}"
            if n["action_implication"]:
                line += f"\n  - 行动含义：{n['action_implication']}"
            parts.append(line)
    else:
        parts.append("## 当前认知框架\n（尚未形成。先用既有工具与方法工作，"
                     "不要为了填满这里而制造概念。）")

    # 3) 世界模型
    wm = cognition.world_model()
    if wm:
        parts.append(f"## 当前世界模型（as_of {wm['as_of']}）\n{wm['content']}")

    # 4) 账户
    try:
        st = broker.state(account_id)
        parts.append("## 模拟账户")
        parts.append(f"- 现金 {st['cash']:.0f}｜净值 "
                     f"{st['nav']['nav'] if st['nav'] else 'N/A'}｜回撤 "
                     f"{st['nav']['drawdown'] if st['nav'] else 'N/A'}")
        if st["positions"]:
            for p in st["positions"]:
                parts.append(f"- 持仓 {p['code']} {p['qty']}股 成本{p['avg_cost']}"
                             f"（可卖 {p['available_qty']}）")
        else:
            parts.append("- 无持仓")
        pend = [o for o in st["recent_orders"] if o["status"] == "pending"]
        if pend:
            parts.append("- 待执行订单：" + "; ".join(
                f"{o['code']} {o['side']}{o['qty']}@{o['trade_date']}" for o in pend))
            # 2026-12-06 (V3 P0-2)：未成交买单已经占住现金，买单必须按"可用"而不是
            # "现金"规划；未成交卖单的回款要到它自己的通道才到账。
            try:
                reserved, same, other = broker._commitment(account_id)
                if reserved > 0 or same + other > 0:
                    parts.append(
                        f"- 可用现金 {st['cash'] - reserved:.0f}"
                        f"（现金 {st['cash']:.0f} − 未成交买单占用 {reserved:.0f}）"
                        + (f"；待成交卖单预计回款 本通道 {same:.0f} / 其他通道 {other:.0f}"
                           f"（后者在更晚的通道才到账，不能用于更早通道的买单）"
                           if same + other > 0 else ""))
            except Exception:  # noqa: BLE001
                pass
        try:
            cm = broker.cash_management() if hasattr(broker, "cash_management") else {}
        except Exception:  # noqa: BLE001
            cm = {}
        if cm.get("enabled"):
            parts.append(
                "- 现金管理腿（2026-12-26 用户裁定 A）："
                + "、".join(cm.get("instruments") or [])
                + " 为现金等价物，买入不占单票/总仓上限（风险总仓不计它们），"
                + ("额度不另设人工上限，只受实际可用现金和交易规则约束；"
                   if cm.get("max_nav_pct") is None
                   else f"上限 {cm.get('max_nav_pct'):.0%} NAV；")
                + "卖出同普通标的，不占 probe 额度。")
    except Exception as exc:  # noqa: BLE001
        parts.append(f"## 模拟账户\n（读取失败：{exc}）——不要臆测持仓")

    # 5) 活跃问题与竞争解释
    probs = cognition.problems(status="open", limit=6)
    if probs:
        parts.append("## 活跃问题")
        for p in probs:
            parts.append(f"- `{p['id']}` **{p['title']}**：{p['statement'][:200]}")
            for e in cognition.explanations(problem_id=p["id"]):
                if e["status"] in ("candidate", "testing"):
                    parts.append(f"  - 解释[{e['status']}] {e['statement'][:160]}")

    # 6) 到期预期
    due = cognition.due_predictions(trade_date)
    if due:
        parts.append("## 到期待核查的预期")
        for p in due[:10]:
            parts.append(f"- `{p['id']}`（{p['check_date']}）：{p['statement'][:180]}")

    # 7) 近期决策（避免自相矛盾，也避免重复）
    recent = cognition.recent_decisions(3, account=account_id)
    if recent:
        parts.append("## 最近封存的决策")
        for d in recent:
            parts.append(f"- {d['trade_date']} [{d['kind']}] {d['thesis'][:160]}"
                         f"（推翻条件：{d['falsifier'][:100]}）")

    if extra:
        parts.append(extra)

    text = "\n\n".join(parts)
    if len(text) > CHAR_BUDGET:
        text = text[:CHAR_BUDGET] + "\n\n…（上下文已截断：材料过长时请按需用工具查看）"
    return text


def _freshness_block(freshness: dict) -> str:
    market = freshness.get("market") or {}
    lines = ["## 数据可用性（必须据此判断能做什么）"]
    lines.append(f"- 行情：通达信日线，截止 **{market.get('index_last_date', '未知')}**"
                 f"（文件更新于 {market.get('lday_files_mtime_max', '未知')}）")
    cap = freshness.get("capital_data_through") or ""
    if cap:
        try:
            d = datetime.fromisoformat(str(cap)[:10]).date()
            stale = (datetime.now().date() - d).days
        except ValueError:
            stale = None
        warn = f"⚠️ 已过期 {stale} 天，资金面结论要降级使用" if (stale or 0) > 3 else "可用"
        lines.append(f"- 资金面（capital-observer）：截止 **{cap}**，{warn}")
    lines.append("- 规则：数据过期时，不得把过期数据当作当前状态；"
                 "要明确标注'这是 X 日的数据'。")
    return "\n".join(lines)