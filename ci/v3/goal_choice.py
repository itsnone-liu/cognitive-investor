"""目标选择：程序提供**事实**，**模型决定方向**。

2026-12-07 架构修正（按审阅意见）。

## 为什么改

原来的 `goal_selection.py` 用确定性评分选目标。我当时的理由是"不让模型选，
避免自己给自己派活的循环；选择依据必须可核验"。

**实测证明这个设计是错的**：

    尾盘异常放量阈值标定    可续跑 +30，其余分 8.0
    外部利好传导失效研究     可续跑  0，其余分 8.0

两个目标的实质分**完全相同**（都是 8.0），差别全在"有没有旧任务挂着"。
于是"可续跑"这种**执行成本信号**压倒了"这件事值不值得做"——
系统一直研究旧问题，无法做方向调整。

我把"可审计/可复现"（手段）当成了目的。系统的目的��**自主认知演化**，
而我在目标选择这一层就把判断权收走了。

## 现在的分层

| 层 | 归属 | 内容 |
|---|---|---|
| **提供事实** | 程序（确定性） | 每个目标的进度、数据可用性、历史成本、剩余预算、认知支撑、阻塞状态 |
| **决定价值** | 模型 | 比较不同研究方向的潜在价值，决定继续/切换/探索/停止 |
| **校验与记录** | 程序 | 检查资源、权限、目标引用合法性；记录选择及理由 |

触发时机：**任务结束 / 新证据出现 / 阻塞解除**——不是每一步都重新选。
（每次都问模型"接下来做什么"会让它陷入自我确认循环，且很贵。）

程序**不再给目标排序**。它只提供事实，并保留一个**兜底**：模型输出无效时
退回第一个候选，保证流程不停摆——但那是异常路径，不是常规路径。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

from ci.v3.goals import GoalStore

LLM = Callable[[str], tuple[str, dict]]

# 允许的决策动作
ACTIONS = ("continue", "switch", "explore", "stop")


@dataclass
class GoalFacts:
    """一个目标的可核验事实（程序提供，模型只能基于这些判断）。"""

    goal_id: str
    title: str
    desired_state: str
    why_contributes: str
    status: str
    # 进度
    tasks: list[dict] = field(default_factory=list)
    resumable_task_id: str = ""
    # 成本与预算
    days_open: float = 0.0
    attempts: int = 0
    spent_tokens: int = 0
    budget_tokens: int = 0
    # 认知支撑
    active_refs: int = 0
    candidate_refs: int = 0
    cognition_refs: list[str] = field(default_factory=list)
    # 阻塞
    blocked_on: str = ""
    blocked_days: float = 0.0
    # 数据可得性——决定"这个方向现在能不能做"
    data_available: bool = True
    # 其他
    uncertainty: str = ""
    review_overdue: bool = False
    last_review_at: str = ""

    def as_dict(self) -> dict:
        return {
            "goal_id": self.goal_id, "title": self.title,
            "desired_state": self.desired_state[:200],
            "why_contributes": self.why_contributes[:200],
            "status": self.status,
            "tasks": [{"id": t.get("id"), "status": t.get("status"),
                       "objective": str(t.get("objective") or "")[:80]} for t in self.tasks],
            "resumable_task_id": self.resumable_task_id,
            "days_open": round(self.days_open, 1),
            "attempts": self.attempts,
            "spent_tokens": self.spent_tokens,
            "budget_tokens": self.budget_tokens,
            "active_refs": self.active_refs,
            "candidate_refs": self.candidate_refs,
            "cognition_refs": self.cognition_refs[:8],
            "blocked_on": self.blocked_on[:200],
            "blocked_days": round(self.blocked_days, 1),
            "data_available": self.data_available,
            "uncertainty": self.uncertainty[:200],
            "review_overdue": self.review_overdue,
            "last_review_at": self.last_review_at,
        }


@dataclass
class GoalDecision:
    """模型的决定 + 程序校验的结果。"""

    action: str = "continue"
    goal_id: str = ""
    reason: str = ""
    alternatives: list[dict] = field(default_factory=list)
    new_goal: dict | None = None
    rejected: list[str] = field(default_factory=list)
    tokens: int = 0

    def as_dict(self) -> dict:
        return {"action": self.action, "goal_id": self.goal_id, "reason": self.reason,
                "alternatives": self.alternatives, "rejected": self.rejected,
                "new_goal": self.new_goal, "tokens": self.tokens}


def _parse_refs(raw: Any) -> list[str]:
    """cognition_refs 存的是逗号串或 JSON 数组，两种都收。"""
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [str(x) for x in data if x]
        except json.JSONDecodeError:
            pass
    return [p.strip() for p in text.split(",") if p.strip()]


def _days_since(stamp: str | None) -> float:
    if not stamp:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(stamp))
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now() - dt).total_seconds() / 86400.0)


def _node_statuses(cog: Any) -> dict[str, str]:
    """认知节点 id → status。拿不到就返回空（不阻塞选择）。"""
    if cog is None:
        return {}
    try:
        rows = cog._conn.execute("SELECT id,status FROM nodes").fetchall()  # noqa: SLF001
        return {r["id"]: r["status"] for r in rows}
    except Exception:                                     # noqa: BLE001
        return {}


def _parse_days(text: str) -> float | None:
    """从条件文本里抓天数。'每 7 天复评一次' → 7.0。"""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(天|日|d|day)", text)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+(?:\.\d+)?)\s*(周|星期|week|w)", text)
    if m:
        return float(m.group(1)) * 7
    return None


def _review_overdue(goal: dict) -> bool:
    """是否该复评了：有 review_condition 且距上次复评已超过天数。"""
    cond = str(goal.get("review_condition") or "").strip()
    if not cond:
        return False
    days = _parse_days(cond)
    if days is None:
        return False
    last = goal.get("last_review_at") or goal.get("created_at")
    return _days_since(last) > days


def gather_facts(goals: GoalStore, *, cog: Any = None,
                 statuses: Iterable[str] = ("active",)) -> list[GoalFacts]:
    """收集每个候选目标的**可核验事实**。

    这一层是确定性的——它只**陈述事实**，不排序、不打分、不暗示哪个更值得做。
    （旧实现在这里直接加分排序，于是"可续跑 +30"压过了实质判断。）
    """
    statuses = tuple(statuses)
    node_status = _node_statuses(cog)
    out: list[GoalFacts] = []
    for g in goals.goals(status=None, limit=500):
        if g.get("status") not in statuses:
            continue
        tasks = [t for t in goals.tasks(goal_id=str(g.get("id")))]
        pending = [t for t in tasks
                   if t.get("status") in ("pending", "running", "failed")]
        pending.sort(key=lambda t: str(t.get("created_at") or ""))
        refs = _parse_refs(g.get("cognition_refs"))
        spent = sum(int(t.get("budget_tokens") or 0) for t in tasks)
        facts = GoalFacts(
            goal_id=str(g.get("id")),
            title=str(g.get("title") or ""),
            desired_state=str(g.get("desired_state") or ""),
            why_contributes=str(g.get("why_contributes") or ""),
            status=str(g.get("status") or ""),
            tasks=tasks[:8],
            resumable_task_id=str(pending[-1].get("id")) if pending else "",
            days_open=_days_since(g.get("created_at")),
            attempts=len(tasks),
            spent_tokens=spent,
            budget_tokens=int(g.get("expected_cost") or 0) if str(
                g.get("expected_cost") or "").isdigit() else 0,
            active_refs=sum(1 for r in refs if node_status.get(r) == "active"),
            candidate_refs=sum(1 for r in refs if node_status.get(r) == "candidate"),
            cognition_refs=refs,
            blocked_on=str(g.get("dependencies") or "") if g.get("status") == "blocked" else "",
            blocked_days=_days_since(g.get("updated_at")) if g.get("status") == "blocked" else 0.0,
            uncertainty=str(g.get("uncertainty") or ""),
            review_overdue=_review_overdue(g),
            last_review_at=str(g.get("last_review_at") or ""),
        )
        out.append(facts)
    return out


SYSTEM = """你在为一个持续演化的研究型 agent 选择**本轮该推进的方向**。

你会收到若干个目标，每个附带一组**可核验的事实**（进度、成本、认知支撑、
阻塞状态、数据可得性）。事实由系统采集，是真的；**哪个方向更值得做，由你判断**。

判断依据是根本目标：这些目标最终要服务什么。事实只是约束，不是结论。

## 允许的动作

- "continue"  继续推进某个已有目标
- "switch"    换一个已有目标（说明为什么原方向不值得继续）
- "explore"   开一个新的研究方向（必须给出 title/desired_state/why_contributes/
               falsifier_or_retire，并说明它为什么比现有目标更值得做）
- "stop"      停下来（本轮不推进任何目标——这本身是合法且重要的答案）

## 硬性要求

1. **不要只按"哪个有现成任务"来选**。续跑成本低只是执行成本，
   不等于方向有价值。
2. **必须给出理由**，理由要指向"这件事对根本目标的价值"，不是"它最容易做"。
3. 如果选 "explore"，新方向**可以**需要尚未拥有的数据或工具资源；
   但如果它需要**外部成本或授权**（购买数据、扩大权限、增加服务器），
   请通过 new_goal.resource_need 字段说明缺什么——那是"资源申请"而不是
   "研究方向"，会走 resource_request 通道由用户批准。
4. 只输出 JSON。

## 输出格式

{"action": "continue|switch|explore|stop",
 "goal_id": "<被选中的目标 id；explore 时为空>",
 "reason": "<为什么这个方向值得做，一到三句，要指向价值而非难度>",
 "alternatives": [{"goal_id": "...", "why_not": "<为什么没选它>"}],
 "new_goal": {"title": "...", "desired_state": "...", "why_contributes": "...",
              "cognition_refs": ["nd_..."], "falsifier_or_retire": "...",
              "resource_need": "（可选）描述这个方向缺什么外部资源/授权"}}

（new_goal 只在 action="explore" 时需要。）"""


def choose_goal(facts: list[GoalFacts], *, llm: LLM,
                root_goal: dict | None = None) -> GoalDecision:
    """让模型基于事实决定本轮方向。

    程序**不排序**——它把事实原样给模型，让模型比较价值。
    模型输出无效时（动作非法 / 选了不存在的目标），
    返回的 decision.rejected 会说明原因，调用方据此回退。
    """
    known = {f.goal_id for f in facts}
    if facts:
        facts_text = json.dumps([f.as_dict() for f in facts], ensure_ascii=False, indent=1)
    else:
        facts_text = "当前没有活跃的候选目标。"
    prompt = (
        f"{SYSTEM}\n\n## 根本目标\n{json.dumps(root_goal or {}, ensure_ascii=False)}\n\n"
        f"## 候选目标与事实\n"
        + facts_text
        + "\n\n只输出 JSON："
    )
    text, usage = llm(prompt)
    data = _parse_json(text)
    decision = GoalDecision(tokens=int((usage or {}).get("total_tokens", 0) or 0))
    if not data:
        decision.rejected.append("模型输出无法解析为 JSON")
        return decision
    action = str(data.get("action") or "").strip()
    if action not in ACTIONS:
        decision.rejected.append(f"未知动作 {action!r}（允许：{', '.join(ACTIONS)}）")
        return decision
    decision.action = action
    decision.reason = str(data.get("reason") or "")[:500]
    decision.alternatives = data.get("alternatives") or []
    if action in ("continue", "switch"):
        goal_id = str(data.get("goal_id") or "")
        if goal_id not in known:
            decision.rejected.append(f"选了不存在的目标 {goal_id!r}")
            return decision
        decision.goal_id = goal_id
    elif action == "explore":
        new_goal = data.get("new_goal")
        if not isinstance(new_goal, dict) or not new_goal.get("title"):
            decision.rejected.append("explore 必须给出 new_goal")
            return decision
        decision.new_goal = new_goal
    return decision


def decide_next_goal(goals: GoalStore, *, llm: LLM, cog: Any = None,
                     root_goal: dict | None = None,
                     statuses: Iterable[str] = ("active",)) -> tuple[GoalDecision, list[GoalFacts]]:
    """完整流程：采集事实 → 模型决定 → 校验。

    返回 (决定, 事实列表)。事实列表给调用方做日志与审计。
    """
    facts = gather_facts(goals, cog=cog, statuses=statuses)
    decision = choose_goal(facts, llm=llm, root_goal=root_goal or goals.root())
    if decision.rejected:
        if facts:
            # 兜底：模型输出无效时退回第一个候选（异常路径，不是常规路径）
            decision.action = "continue"
            decision.goal_id = facts[0].goal_id
            decision.reason = (f"模型决定无效（{'；'.join(decision.rejected)}），"
                               f"回退到第一个候选")
        else:
            # 无候选可回退 → 停止，由调用方决定后续策略
            decision.action = "stop"
            decision.reason = (f"模型决定无效（{'；'.join(decision.rejected)}），"
                               f"无候选目标可回退")
    return decision, facts


def _parse_json(text: str) -> dict | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None
    return None
