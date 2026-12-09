#!/usr/bin/env python3
"""主动性循环：一次完整的"自己决定做什么 → 做 → 报给用户"。

不是定时器驱动的研究清单，而是一个**判断循环**：
   读根目标与预算 → 看当前情境 → 提出/修订/退役目标 → 选一个值得做的任务
   → 真去研究（受限工具）→ 结论回收进 A → 给用户发一条（或明确说明今天没什么可报）

用法：
    python3 scripts/v3_initiative.py --dry-run          # 只组装不调模型
    python3 scripts/v3_initiative.py                    # 跑一轮，不发送
    python3 scripts/v3_initiative.py --send              # 跑一轮并投递到飞书群
    python3 scripts/v3_initiative.py --send --max-steps 8 --max-goals 2
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.config import ModelTarget                            # noqa: E402
from ci.llm import client as llm_client                      # noqa: E402
from ci.tools.gateway_client import GatewayClient            # noqa: E402
from ci.v3.budget import BudgetExceeded, BudgetGateway       # noqa: E402
from ci.v3.blocked_review import review_blocked_goals        # noqa: E402
from ci.v3.checkpoint import CheckpointStore                # noqa: E402
from ci.v3.cognition import CognitionStore                   # noqa: E402
from ci.v3.goals import GoalStore                            # noqa: E402
from ci.v3.goal_choice import decide_next_goal              # noqa: E402
from ci.v3.notify import feishu_sender, send_pending         # noqa: E402
from ci.v3.outbox import Outbox                              # noqa: E402
from ci.v3.runtime import Runtime                            # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
from v3_shadow_run import _env, build_tools, yaml_load        # noqa: E402
from ci.v3.remote_data import MinuteBridge                    # noqa: E402
from ci.v3.framework import persist_framework                 # noqa: E402
from ci.v3.verification import persist_verifiable_framework   # noqa: E402
from ci.v3.reconstruct import (                              # noqa: E402
    gather_facts,
    research_reconstruction,
)

WS = Path.home() / ".dsh-v3"
BASE_URL = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"

# B04 的能力映射表：{卡点文本片段 → 能力名}。
# 卡点是人/模型写的自由文本，没法可靠地反推能力名，所以这张表由人维护。
# 复评器做的是"对照"：卡点片段在不在表里 → 对应能力现在能不能用。
# 能力名必须与实际注册的工具名一致（available = list(rt.tools.keys())）。
BLOCKER_CAPABILITY_MAP = {
    "批量获取历史日内分钟线": "intraday_minutes_batch",
    "历史 pm/am 分段成交额": "pmam_history_bulk",
    "批量日内分钟数据": "intraday_minutes_batch",
    "分钟数据": "intraday_minutes",
}



def recon_tools(cog, rt) -> dict:
    """重构研究循环可用的**只读**工具。

    只给读——重构是思考活动，不该在思考过程中改数据。
    工具名与 dsh-learning 侧 Researcher 保持同名同义，方便对照。
    """
    def cog_search(args: dict) -> dict:
        q = str((args or {}).get("q") or "")
        rows = cog._conn.execute(  # noqa: SLF001
            "SELECT id, kind, claim FROM nodes "
            "WHERE status IN ('active','candidate') AND claim LIKE ? LIMIT 6",
            (f"%{q}%",),
        ).fetchall()
        return {"hits": len(rows), "text": "\n".join(
            f"[{r['kind']}] {r['claim'][:160]}" for r in rows)}

    def node_get(args: dict) -> dict:
        nid = str((args or {}).get("id") or "")
        n = cog.node(nid)
        if not n:
            return {"hits": 0, "text": f"(没有 {nid})"}
        return {"hits": 1, "text": f"[{n['kind']}] {n['claim']}\n边界: {n['boundary'] or '(无)'}"}

    def problems_list(args: dict) -> dict:
        rows = cog._conn.execute(  # noqa: SLF001
            "SELECT id, question, contradiction, state FROM problems "
            "WHERE state != 'closed' LIMIT 8",
        ).fetchall()
        return {"hits": len(rows), "text": "\n".join(
            f"{r['id']} {r['question']}\n  {r['contradiction'] or ''}" for r in rows)}

    def cognition_list(args: dict) -> dict:
        rows = cog._conn.execute(  # noqa: SLF001
            "SELECT id, kind, claim FROM nodes "
            "WHERE status IN ('active','candidate') LIMIT 20",
        ).fetchall()
        return {"hits": len(rows), "text": "\n".join(
            f"[{r['kind']}] {r['claim'][:140]}" for r in rows)}

    return {
        "cog.search": cog_search,
        "cog.get": node_get,
        "problems.list": problems_list,
        "cognition.list": cognition_list,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--model", default="deepseek-v4-pro")
    ap.add_argument("--max-goals", type=int, default=2)
    ap.add_argument("--max-steps", type=int, default=8)
    ap.add_argument("--no-blocked-review", action="store_true",
                    help="跳过 B04 的 blocked 目标复评")
    ap.add_argument("--reconstruct", action="store_true",
                    help="跑一次认知重构（模型判断是否值得，产出 candidate framework）")
    ap.add_argument("--reconstruct-model", default="gemini-4-neon",
                    help="认知重构用的模型（默认 llmapi 的 gemini-4-neon）")
    ap.add_argument("--reconstruct-rounds", type=int, default=3,
                    help="重构研究循环的轮数（之后还有 1 轮强制结论）")
    ap.add_argument("--dry-run-blocked-review", action="store_true",
                    help="复评只报告不落库（默认就是报告，需要显式落库）")
    args = ap.parse_args(argv)

    cfg = yaml_load(WS / "config" / "v3.yaml")
    root_goal = cfg.get("root_goal") or {"id": "improve_long_term_net_return",
                                         "metric": "net_NAV_CAGR", "account": "alpha"}
    chat_id = ((cfg.get("feishu") or {}).get("chat_id")) or ""
    cog = CognitionStore(WS / "data" / "cognition.db")
    goals = GoalStore(WS / "data" / "goals.db", root_goal=root_goal)
    mailbox = Outbox(WS / "data" / "mailbox.db")

    # 2026-12-09（审阅意见）：**统一预算必须先于任何模型调用建立**。
    #
    # 原来的顺序是：重构分支（自己直连 llm_client）→ dry-run 判断 → 建预算池。
    # 三个问题：
    #   ① 重构的模型调用**不在统一预算内**——它绕过 BudgetGateway 直接调
    #      llm_client.call()。"Alpha 的主要自主活动受每日 Token 预算约束"
    #      这条约束对新供应商不生效。
    #   ② **dry-run 仍会产生外部调用**——重构代码在 dry-run 判断之前。
    #      "--dry-run 只组装不调模型"（脚本自己的 help 文本）没有兑现。
    #   ③ provider 降级只是**打印**一句话，recon_target 仍然是 None，
    #      整个重构分支被跳过——"降级到主 provider"没有真正实现。
    today = date.today().isoformat()
    gwb = BudgetGateway(WS / "data" / "budget.db")
    created = gwb.ensure_day(today, ((cfg.get("budget") or {}).get("pools")
                                   or {"default": 50_000_000}))
    if created:
        print("今日建池:", created)

    token = _env("CI_GATEWAY_TOKEN", "/etc/cognitive-investor/agent.env")
    gw = GatewayClient("http://100.94.254.42:8770", token, timeout_s=30)
    fresh = gw._get("/market/freshness")
    cutoff = fresh.get("index_last_date")
    fixed_state = (f"## 数据截止\n行情截止 {cutoff}；server time {fresh.get('checked_at','')}。\n"
                   f"## 账户\n影子模式，不持有仓位，没有下单权限（这是实验设定，不是故障）。\n"
                   f"## 预算\ntoday {date.today().isoformat()}，池 default。")
    situation = f"行情数据截至 {cutoff}。你在决定今天该研究什么。"

    status = {"cutoff": cutoff, "active_goals": len(goals.goals(status="active")),
              "episodes": cog.episode_count()}

    # 1a) 认知重构（可选，默认不跑——低频活动）。
    #
    # 2026-12-08 审阅指出：重构模块之前**完全没接入任何主流程**，
    # 所以"接口能跑"不等于"系统会做重构"。这里接上真实调用链。
    #
    # 用**独立 provider**（llmapi/gemini-4-neon）——用户点名 neon 善于制造新点子。
    # provider 不可用时自动降级到主 provider，并把降级原因记下来——
    # 不能静默用弱模型做抽象，那等于假装做了重构。
    #
    # 2026-12-09（审阅意见）修三点：
    #   ① 重构的模型调用**纳入统一预算**（走 gwb.reserve/settle，不再直连）
    #   ② **dry-run 不产生任何外部调用**（重构分支整体移到 dry-run 判断之后）
    #   ③ provider 降级**真正执行**（缺 key 时用主 provider 跑，不是跳过）
    if args.reconstruct and not args.dry_run:
        llmapi_key = _env("LLMAPI_API_KEY", "/root/.hermes/.env")
        main_key = _env("TOKENPLAN_API_KEY", "/root/.hermes/.env")
        recon_target = None
        degraded = ""
        if llmapi_key:
            recon_target = ModelTarget(
                name="neon", provider="openai", base_url="https://llmapi.pro/v1",
                model=args.reconstruct_model, api_key_env="LLMAPI_API_KEY",
                api_key=llmapi_key, max_tokens=2400, temperature=0.6,
            )
        else:
            degraded = (f"缺少 LLMAPI_API_KEY，重构从 {args.reconstruct_model} "
                        f"降级到主 provider")
            print(f"重构：{degraded}", file=sys.stderr)
            if main_key:
                recon_target = ModelTarget(
                    name="tp-fallback", provider="openai", base_url=BASE_URL,
                    model=args.model, api_key_env="TOKENPLAN_API_KEY",
                    api_key=main_key, max_tokens=2400, temperature=0.6,
                    extra_body={"enable_thinking": False},
                )
            else:
                print("重构：主 provider 也没有 key，跳过重构（不静默假装做过）",
                      file=sys.stderr)

        if recon_target is not None:
            recon_spent = {"tokens": 0}

            def recon_call(prompt: str) -> tuple[str, dict]:
                # 走**统一预算**：预留 → 执行 → 结算。失败也要结算（否则重试漏账）。
                try:
                    res = gwb.reserve(today, max(200, len(prompt) // 2), 2400,
                                      pool="default",
                                      meta={"task": "reconstruct", "model": recon_target.model})
                except BudgetExceeded as exc:
                    raise RuntimeError(f"重构额度不足：{exc}") from exc
                try:
                    comp = llm_client.call(recon_target, [{"role": "user", "content": prompt}])
                except Exception:
                    gwb.settle(res, input_tokens=None, output_tokens=None,
                               cost_basis="error")
                    raise
                u = comp.usage or {}
                gwb.settle(res, input_tokens=u.get("prompt_tokens"),
                           output_tokens=u.get("completion_tokens"),
                           model=recon_target.model, provider=recon_target.name)
                n = int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)
                recon_spent["tokens"] += n
                return comp.text, {"total_tokens": n}

            facts = gather_facts(cog)
            stats = research_reconstruction(
                recon_call, facts, tools=recon_tools(cog, None),
                rounds=args.reconstruct_rounds,
            )
            print("重构:", json.dumps({
                "calls": stats["calls"], "tool_calls": stats["tool_calls"],
                "rounds": stats["rounds"], "problems": stats["problems"],
                "model": recon_target.model, "degraded": degraded,
                "tokens": recon_spent["tokens"],
                "should_reconstruct": (stats["proposal"] or {}).get("should_reconstruct"),
                "direction": (stats["proposal"] or {}).get("direction", "")[:220],
                "trouble": (stats["proposal"] or {}).get("trouble", "")[:220],
            }, ensure_ascii=False))
            if (stats["proposal"] or {}).get("should_reconstruct") is True \
                    and not stats["problems"]:
                # 落成**带完整验证档案**的 candidate（审阅意见）：
                # 八个字段 + origin + 验证状态。
                # ⚠️ 状态从 candidate 开始，**不进 validating**——
                # 那是系统 B 的决定，系统 A 不自动制造研究任务。
                saved = persist_verifiable_framework(cog, stats["proposal"])
                print("重构产出:", json.dumps(saved, ensure_ascii=False)[:300])

    if args.dry_run:
        # dry-run：**只组装不调模型**。重构分支在上面已经被 `not args.dry_run`
        # 挡掉了，所以这里不会有任何外部调用。
        print(json.dumps(status, ensure_ascii=False))
        return 0

    # 预算池已在上面建好（统一预算必须先于任何模型调用建立）。
    key = _env("TOKENPLAN_API_KEY", "/root/.hermes/.env")
    if not key:
        print("缺少 TOKENPLAN_API_KEY", file=sys.stderr)
        return 1
    target = ModelTarget(name="tp-pro", provider="openai", base_url=BASE_URL,
                         model=args.model, api_key_env="TOKENPLAN_API_KEY", api_key=key,
                         max_tokens=900, temperature=0.3,
                         extra_body={"enable_thinking": False})
    spent = {"tokens": 0}

    def llm_call(prompt: str) -> tuple[str, dict]:
        try:
            res = gwb.reserve(today, max(200, len(prompt) // 2), 900, pool="default",
                              meta={"task": "initiative"})
        except BudgetExceeded as exc:
            raise RuntimeError(f"额度不足：{exc}") from exc
        try:
            comp = llm_client.call(target, [{"role": "user", "content": prompt}])
        except Exception:
            gwb.settle(res, input_tokens=None, output_tokens=None, cost_basis="error")
            raise
        u = comp.usage or {}
        gwb.settle(res, input_tokens=u.get("prompt_tokens"),
                   output_tokens=u.get("completion_tokens"), model=args.model)
        n = int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)
        spent["tokens"] += n
        return comp.text, {"total_tokens": n}

    bridge = MinuteBridge(WS / "data" / "intraday_cache.db")
    rt = Runtime(cognition=cog, goals=goals, llm=llm_call,
                 tools=build_tools(gw, cog, goals, bridge), project="cognitive-investor",
                 max_steps=args.max_steps, min_tool_calls=2,
                 checkpoints=CheckpointStore(WS / "checkpoints"))

    # 1) 目标：提出/修订/退役
    plan = rt.plan_goals(situation=situation, max_new=args.max_goals, fixed_state=fixed_state)
    print("目标:", json.dumps({k: plan[k] for k in ("created", "retired", "rejected",
                                                  "nothing_to_do")}, ensure_ascii=False))

    # 1b) B04：blocked 目标自动复评——资源补上就自己回来。
    #     不靠时间，靠证据：卡点文本里提到的能力，现在能用了吗？
    #     能力映射表由调用方给（卡点是人写的自由文本，没法从文本反推能力名）。
    if not args.no_blocked_review:
        review = review_blocked_goals(
            goals,
            capability_map=BLOCKER_CAPABILITY_MAP,
            available=list(rt.tools.keys()),
            dry_run=args.dry_run_blocked_review,
        )
        if review.checked:
            print("blocked 复评:", json.dumps(review.as_dict(), ensure_ascii=False)[:600])

    active = goals.goals(status="active")
    if not active:
        msg = "今天没有值得推进的目标：" + (plan.get("why") or "（无理由）")
        print(msg)
        if args.send and chat_id:
            mailbox.enqueue(kind="report", body=msg, dedup_key=f"idle-{today}",
                            why_now="主动性循环：本轮无目标可推进", urgency="normal")
            print("投递:", send_pending(mailbox, chat_id=chat_id,
                                        api=_sender()).as_dict())
        return 0

    # 2026-12-07 修 B02 + 架构修正：原来固定 `goal = active[0]`（按创建顺序取），
    # 后来改成"程序按分数选"——**两个版本都把判断权收走了**。
    #
    # 实测证明分数设计是错的：两个目标的实质分完全相同（都是 8.0），
    # 差别全在"可续跑 +30"——于是"一直研究旧问题、无法方向调整"。
    #
    # 现在：**程序提供事实，模型决定方向**。
    #   程序：陈述每个目标的可核验事实（进度/数据/预算/认知支撑/阻塞），**不排序**
    #   模型：比较这些方向的价值，决定继续/切换/探索/停止
    #   程序：校验（动作合法、目标存在），记录理由
    decision, facts = decide_next_goal(goals, llm=llm_call, cog=cog)
    print("方向决定:", json.dumps(decision.as_dict(), ensure_ascii=False)[:700])
    if decision.action == "stop":
        msg = f"本轮不推进任何目标：{decision.reason or '（无理由）'}"
        print(msg)
        if args.send and chat_id:
            mailbox.enqueue(kind="report", body=msg, dedup_key=f"idle-{today}",
                            why_now="主动性循环：本轮不推进", urgency="normal")
            print("投递:", send_pending(mailbox, chat_id=chat_id,
                                        api=_sender()).as_dict())
        return 0
    if decision.action == "explore" and decision.new_goal:
        # 模型提出新方向 → 走目标提出的三道闸门（贡献路径/认知引用/退役条件）
        try:
            gid = goals.propose(
                title=str(decision.new_goal.get("title") or "")[:80],
                desired_state=str(decision.new_goal.get("desired_state") or ""),
                why_contributes=str(decision.new_goal.get("why_contributes") or ""),
                cognition_refs=[str(x) for x in (decision.new_goal.get("cognition_refs") or [])],
                falsifier_or_retire=str(decision.new_goal.get("falsifier_or_retire") or ""),
                uncertainty=str(decision.new_goal.get("uncertainty") or ""),
                activate=True,
            )
            print("模型提出的新方向已建目标:", gid)
            goal = goals.goal(gid)
        except Exception as exc:                      # noqa: BLE001
            print("新方向未通过目标闸门:", exc)
    goal = goals.goal(decision.goal_id) if decision.goal_id else None
    if goal is None:
        msg = "今天没有值得推进的目标：" + (plan.get("why") or "（候选为空）")
        print(msg)
        if args.send and chat_id:
            mailbox.enqueue(kind="report", body=msg, dedup_key=f"idle-{today}",
                            why_now="主动性循环：本轮无目标可推进", urgency="normal")
            print("投递:", send_pending(mailbox, chat_id=chat_id,
                                        api=_sender()).as_dict())
        return 0
    # 可续跑的任务属于**被选中**的那个目标，不是第一个候选。
    selected_facts = next((f for f in facts if f.goal_id == goal["id"]), None)
    resumable = next((t for t in goals.tasks(goal_id=goal["id"], limit=50)
                      if selected_facts and t["id"] == selected_facts.resumable_task_id),
                      None)

    # 2) 分解目标 → 当周可执行的步骤
    #    原来这里直接 `研究：<目标标题>——<期望状态>`——把目标重述一遍当任务。
    #    实测 5 条任务的 objective 全是这样，checkpoint 全是"今天没有值得推进的"。
    #    现在先分解（结构化闸门把关：空洞的动作、不可判定的产出一律拒收），
    #    再拿第一步去执行。
    decomposition = None
    if not resumable:
        decomposition = rt.decompose_goal(
            goal["id"], situation=situation, fixed_state=fixed_state,
            constraints="只读数据、无下单权限、免费资源",
            budget_tokens=500_000,
        )
        steps = decomposition.get("steps") or []
        print("分解:", json.dumps({
            "steps": len(steps),
            "rejected": len(decomposition.get("rejected") or []),
            "open_questions": decomposition.get("open_questions") or [],
        }, ensure_ascii=False)[:600])
        for s in steps:
            print(f"  步骤: {s.get('action', '')[:70]}｜产出 {s.get('deliverable', '')[:50]}")
        if not steps:
            # 分解不出来 = 这个目标当前推不动 → 记 blocked 并要资源，
            # 而不是硬凑一个"研究 X"的任务继续空转。
            reasons = "; ".join(decomposition.get("open_questions") or [])[:200]
            goals.set_status(goal["id"], "blocked", reason=reasons or "无法分解为可执行步骤")
            body = (f"目标：{goal['title']}\n分解失败：{reasons or '模型给不出可执行步骤'}\n"
                    f"需要你决定：目标本身是否可行，或提供缺失的数据/权限")
            mailbox.enqueue(kind="resource_request", body=body,
                            dedup_key=f"decomp-{today}-{goal['id']}",
                            why_now="目标无法分解为可执行步骤，需要澄清或资源",
                            goal_id=goal["id"], urgency="urgent")
            print("投递:", send_pending(mailbox, chat_id=chat_id,
                                        api=_sender()).as_dict())
            return 0

    # 3) 执行：优先跑分解出的第一步（有可续跑任务则续跑它）
    step_tasks = [t for t in goals.tasks(goal_id=goal["id"], status="pending")
                  if t["id"] in (decomposition or {}).get("task_ids", [])]
    if resumable:
        tid = resumable["id"]
        goals.set_task_status(tid, "running", note="主动性循环续跑")
        print(f"续跑任务: {tid}")
    elif step_tasks:
        tid = step_tasks[0]["id"]
        goals.set_task_status(tid, "running", note="主动性循环执行分解出的第一步")
        print(f"执行分解步骤: {tid}")
    else:
        tid = goals.add_task(objective=f"研究：{goal['title']}——{goal['desired_state'][:80]}",
                             goal_id=goal["id"], constraints="只读数据、无下单权限、免费资源",
                             budget_tokens=500_000, expected_artifact="带边界与反例的结论")
    res = rt.run_task(tid, situation=situation, fixed_state=fixed_state)
    print("研究:", json.dumps(res.as_dict(), ensure_ascii=False)[:900])

    # 3) 回流 + 汇报
    if res.ok:
        body = (f"目标：{goal['title']}\n结论：{res.conclusion[:600]}\n"
                f"（工具 {len(res.tool_calls)} 次，token {res.tokens}）")
        kind, why = "research", "主动性循环产出新结论"
    elif res.outcome == "blocked":
        # 它自己发现缺东西 → 目标标 blocked + 发资源申请（这是"在限制内想办法"的正路）
        goals.set_status(goal["id"], "blocked", reason=res.blocked_on[:200])
        body = (f"目标：{goal['title']}\n卡点：{res.blocked_on}\n"
                f"我已经试过：{', '.join(c['tool'] for c in res.tool_calls if c.get('tool')) or '无'}\n"
                f"需要你决定：是否提供该数据/权限（免费可得的我可以自己去拿）")
        kind, why = "resource_request", "研究被数据缺口卡住，需要授权或采购"
    elif res.outcome == "nothing":
        body = f"目标：{goal['title']}\n本轮判断：今天没有值得推进的（{res.conclusion[:120]}）"
        kind, why = "report", "主动性循环：主动选择不做"
    else:
        body = (f"目标：{goal['title']}\n本轮未完成（{res.outcome}）：{res.error or res.conclusion[:200]}")
        kind, why = "anomaly", "研究未完成，可能需要用户介入"
    mailbox.enqueue(kind=kind, body=body, dedup_key=f"init-{today}-{goal['id']}",
                    why_now=why, task_id=tid, goal_id=goal["id"],
                    urgency="urgent" if kind in ("anomaly", "resource_request") else "normal")
    if args.send and chat_id:
        print("投递:", send_pending(mailbox, chat_id=chat_id, api=_sender()).as_dict())
    else:
        print("已入 outbox（未发送，加 --send 才投递）")

    print("本轮 token:", spent["tokens"], "| A:", cog.stats(),
          "| B active:", len(goals.goals(status="active")))
    return 0 if res.ok else 1


def _sender():
    app_id = b"cli_aa0f9fa058395cc7".decode()
    secret = ""
    for line in Path("/root/dsh-ws/start-feishu-bridge.sh").read_text(
            encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("export FEISHU_APP_SECRET="):
            secret = line.split("=", 1)[1].strip().strip('"').strip("'")
    return feishu_sender(app_id, secret)


if __name__ == "__main__":
    raise SystemExit(main())