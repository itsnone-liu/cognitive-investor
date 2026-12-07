#!/usr/bin/env python3
"""影子跑一轮完整的 V3 闭环：目标 → 任务 → 工具 → 证据 → 结论（不下真单）。

用法：
    python3 scripts/v3_shadow_run.py --dry-run      # 只打印工作集，不调模型
    python3 scripts/v3_shadow_run.py                # 真跑（会花 token、会写 A/B 的库）

结构性保证：本脚本注册的工具里没有下单能力；即使模型请求 order_submit，
Runtime 也会拦掉（见 ci/v3/runtime.py 的 _forbidden）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.config import ModelTarget                            # noqa: E402
from ci.llm import client as llm_client                      # noqa: E402
from ci.tools.gateway_client import GatewayClient            # noqa: E402
from ci.v3.budget import BudgetExceeded, BudgetGateway       # noqa: E402
from ci.v3.cognition import CognitionStore                   # noqa: E402
from ci.v3.goals import GoalStore                            # noqa: E402
from ci.v3.outbox import Outbox                              # noqa: E402
from ci.v3.remote_data import MinuteBridge                    # noqa: E402
from ci.v3.runtime import Runtime, ToolSpec                  # noqa: E402

WS = Path.home() / ".dsh-v3"
BASE_URL = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def _env(name: str, *files: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    for f in files:
        p = Path(f)
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def build_tools(gw_client: GatewayClient, cog: CognitionStore, goals: GoalStore,
                bridge: MinuteBridge | None = None) -> list[ToolSpec]:
    def freshness() -> dict:
        return gw_client._get("/market/freshness")

    def bars(code: str, limit: int = 60) -> dict:
        return gw_client._get("/market/bars", {"code": code, "limit": int(limit)})

    def quotes(codes: list[str] | str) -> dict:
        codes = codes if isinstance(codes, str) else ",".join(codes)
        return gw_client._get("/market/last", {"codes": codes})

    def screen(limit: int = 20) -> dict:
        return gw_client._get("/market/screen", {"limit": int(limit)})

    def cog_search(query: str, budget_tokens: int = 1500) -> dict:
        out = cog.recall(query, budget_tokens=int(budget_tokens), project="cognitive-investor")
        return {"items": [{"kind": i["kind"], "id": i["id"], "text": i["text"][:400]}
                          for i in out["items"]],
                "used_tokens": out["used_tokens"], "dropped": out["dropped"]}

    def cog_neighbors(node_id: str) -> dict:
        return {"neighbors": [{"id": n["id"], "title": n["title"], "via": n["via"]}
                              for n in cog.neighbors(node_id)]}

    def goal_detail(goal_id: str) -> dict:
        g = goals.goal(str(goal_id))
        if not g:
            return {"error": f"未知目标 {goal_id}（认知节点请用 cognition_neighbors）"}
        return {k: g[k] for k in ("id", "title", "desired_state", "why_contributes",
                                  "cognition_refs", "falsifier_or_retire", "status")}

    def goals_list() -> dict:
        return {"active": [{"id": g["id"], "title": g["title"],
                            "why": g["why_contributes"][:120],
                            "falsifier": g["falsifier_or_retire"][:120]}
                           for g in goals.goals(status="active")]}

    def intraday_pm_am(code: str, date: str) -> dict:
        if bridge is None:
            return {"error": "分钟数据桥未启用"}
        return bridge.pm_am_ratio(code, date)

    def intraday_pm_am_batch(codes: list[str], dates: list[str]) -> dict:
        if bridge is None:
            return {"error": "分钟数据桥未启用"}
        codes = codes if isinstance(codes, list) else [str(codes)]
        dates = dates if isinstance(dates, list) else [str(dates)]
        return bridge.pm_am_batch(codes, dates)

    def intraday_minutes(code: str, date: str) -> dict:
        if bridge is None:
            return {"error": "分钟数据桥未启用"}
        out = bridge.minutes(code, date)
        rows = out["rows"][-12:]
        return {"code": out["code"], "trade_date": out["trade_date"], "rows": len(out["rows"]),
                "source": out["source"], "last_bars": rows}

    return [
        ToolSpec("intraday_pm_am", "算某标的某日的下午/上午成交额比（pm/am），并给尾盘 6 根 bar",
                 {"code": "str", "date": "str"}, intraday_pm_am),
        ToolSpec("intraday_pm_am_batch",
                 "批量算多标的多日期的 pm/am（一次最多 40 组，样本研究用这个）",
                 {"codes": "list[str]", "dates": "list[str]"}, intraday_pm_am_batch),
        ToolSpec("intraday_minutes", "取某标的某日的分钟线末段（240 根里的最后 12 根）",
                 {"code": "str", "date": "str"}, intraday_minutes),
        ToolSpec("market_freshness", "检查行情/资金数据截止日期，判断能做什么", {}, freshness),
        ToolSpec("market_bars", "取个股/指数日线（不复权）", {"code": "str", "limit": "int"}, bars),
        ToolSpec("market_quotes", "批量取最近一根日线", {"codes": "list[str]"}, quotes),
        ToolSpec("market_screen", "机械筛选候选（不是买入理由）", {"limit": "int"}, screen),
        ToolSpec("cognition_search", "按情境检索自己的记忆（认知节点/经历/未解问题）",
                 {"query": "str", "budget_tokens": "int"}, cog_search),
        ToolSpec("cognition_neighbors", "查某个认知节点的结构邻居（上下层/反例）",
                 {"node_id": "str"}, cog_neighbors),
        ToolSpec("goals_list", "列出当前激活目标", {}, goals_list),
        ToolSpec("goal_detail", "查看某个目标的详情（贡献路径/认知引用/退条件）",
                 {"goal_id": "str"}, goal_detail),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", default="deepseek-v4-pro")
    ap.add_argument("--max-goals", type=int, default=3)
    ap.add_argument("--max-steps", type=int, default=5)
    args = ap.parse_args(argv)

    cfg = yaml_load(WS / "config" / "v3.yaml")
    root_goal = cfg.get("root_goal") or {"id": "improve_long_term_net_return",
                                         "metric": "net_NAV_CAGR", "account": "alpha"}
    cog = CognitionStore(WS / "data" / "cognition.db")
    goals = GoalStore(WS / "data" / "goals.db", root_goal=root_goal)
    mailbox = Outbox(WS / "data" / "mailbox.db")
    gw_token = _env("CI_GATEWAY_TOKEN", "/etc/cognitive-investor/agent.env")
    gw_client = GatewayClient((cfg.get("gateway") or {}).get("base_url", "http://100.94.254.42:8770"),
                              gw_token, timeout_s=30)

    fresh = gw_client._get("/market/freshness")
    fixed_state = (f"## 数据截止\n行情截止 {fresh.get('index_last_date')}；"
                   f"现在 {fresh.get('checked_at', '')}。\n"
                   f"## 账户\n影子模式：无真单，不持有仓位（V3 端到端验证）。")
    situation = f"行情截至 {fresh.get('index_last_date')}，需要判断当前最值得研究的问题"

    if args.dry_run:
        print("数据截止:", fresh.get("index_last_date"))
        print("激活目标:", len(goals.goals(status="active")))
        print("A 库:", cog.stats())
        return 0

    today = date.today().isoformat()
    gwb = BudgetGateway(WS / "data" / "budget.db")
    pools = ((cfg.get("budget") or {}).get("pools") or {"default": 50_000_000})
    created = gwb.ensure_day(today, pools)
    if created:
        print("今日建池:", created)

    key = _env("TOKENPLAN_API_KEY", "/root/.hermes/.env")
    if not key:
        print("没有 TOKENPLAN_API_KEY", file=sys.stderr)
        return 1
    target = ModelTarget(name="tp-pro", provider="openai", base_url=BASE_URL,
                         model=args.model, api_key_env="TOKENPLAN_API_KEY", api_key=key,
                         max_tokens=900, temperature=0.3,
                         extra_body={"enable_thinking": False})
    spent = {"tokens": 0}

    def llm_call(prompt: str) -> tuple[str, dict]:
        est_in = max(200, len(prompt) // 2)
        try:
            res = gwb.reserve(today, est_in, 900, pool="default", meta={"task": "shadow_run"})
        except BudgetExceeded as exc:
            raise RuntimeError(f"额度不足：{exc}") from exc
        try:
            comp = llm_client.call(target, [{"role": "user", "content": prompt}])
        except Exception:
            gwb.settle(res, input_tokens=None, output_tokens=None, cost_basis="error")
            raise
        u = comp.usage or {}
        gwb.settle(res, input_tokens=u.get("prompt_tokens"), output_tokens=u.get("completion_tokens"),
                   model=args.model, cost_basis="reported")
        n = int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)
        spent["tokens"] += n
        return comp.text, {"total_tokens": n}

    bridge = MinuteBridge(WS / "data" / "intraday_cache.db")
    rt = Runtime(cognition=cog, goals=goals, llm=llm_call,
                 tools=build_tools(gw_client, cog, goals, bridge), project="cognitive-investor",
                 max_steps=args.max_steps, min_tool_calls=2)

    print("=== 第 1 步：目标 ===")
    plan = rt.plan_goals(situation=situation, max_new=args.max_goals, fixed_state=fixed_state)
    print(json.dumps(plan, ensure_ascii=False)[:800])

    active = goals.goals(status="active")
    if not active:
        print("没有可执行目标（这可以是正确结论）")
        return 0
    goal = active[0]
    print(f"选中目标: [{goal['id']}] {goal['title']}")

    print("=== 第 2 步：任务 ===")
    tid = goals.add_task(objective=f"研究：{goal['title']}（{goal['desired_state'][:60]}）",
                         goal_id=goal["id"], constraints="只读数据、无下单权限、免费资源",
                         budget_tokens=500_000, expected_artifact="带边界与反例的结论")
    res = rt.run_task(tid, situation=situation, fixed_state=fixed_state)
    print(json.dumps(res.as_dict(), ensure_ascii=False)[:1500])

    print("=== 第 3 步：回流 ===")
    if res.ok:
        mailbox.enqueue(kind="research", dedup_key=f"shadow-{tid}",
                        body=f"[影子研究] {goal['title']}\n结论：{res.conclusion[:300]}",
                        why_now="影子模式端到端验证", task_id=tid, goal_id=goal["id"])
        print("已写入 outbox（未发送）")
    print("本轮 token:", spent["tokens"])
    print("A 库:", cog.stats())
    print("B 库:", {"active": len(goals.goals(status="active")),
                    "tasks": len(goals.tasks(limit=200))})
    return 0 if res.ok else 1


def yaml_load(path: Path) -> dict:
    try:
        import yaml
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:                                   # noqa: BLE001
        return {}


if __name__ == "__main__":
    raise SystemExit(main())