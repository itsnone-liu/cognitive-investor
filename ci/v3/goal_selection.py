"""目标选择：按证据与准备度挑本轮该推进的目标，而不是"取第一个"。

2026-12-07 修 B02：`v3_initiative.py` 原来固定 `goal = active[0]`——
按创建顺序取第一个 active 目标。这让自主性退化成"按顺序干活"：
目标之间的准备度、紧迫度、阻塞状态、认知支撑度全都没被考虑。

实测（真实 goals.db，6 条目标）：
    active 2 条 / blocked 1 条 / retired 3 条，tasks 5 条 ≈ goals 6 条
⇒ "目标"实际在干"任务"的活，缺的是"目标 → 本轮该推进哪一个"的判断。

## 选择依据（按权重）

1. **可推进性（硬门槛）**：有未完成未阻塞的任务可续跑 → 优先续跑，
   不重开新研究。断点续跑比另起炉灶便宜。
2. **认知支撑度**：目标引用的认知节点里，有多少条是 active（已确立）
   而非 candidate（候选）。**只验存在、不验状态**是审阅 B05 指出的问题——
   拿候选当已确立用会让目标建在沙上。
3. **不确定性**：目标自报的 uncertainty 越低越该先做（信息增益大），
   越高越该先做资源准备。取"未解决的不确定性"。
4. **阻塞年龄**：blocked 越久越该复评（B04 的前置）——但复评本身要资源，
   排在有把握的目标之后。
5. **复习时效**：超过 review_condition 而没复评的目标优先（避免僵尸目标）。

## 为什么不让模型选

模型选目标会引入"自己给自己派活"的循环：它倾向于选看起来容易的、
或者选自己刚提的目标。选择依据必须是**可核验的结构化信号**，
让"为什么这轮做这个目标"可审计、可复现。
模型只在更下游（怎么研究这个目标）发挥作用。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

from ci.v3.goals import GoalStore


@dataclass
class GoalCandidate:
    """一个候选目标及其选择依据（全部可审计）。"""

    goal: dict
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    resumable_task: dict | None = None
    active_refs: int = 0
    candidate_refs: int = 0

    @property
    def id(self) -> str:
        return str(self.goal.get("id", ""))

    @property
    def title(self) -> str:
        return str(self.goal.get("title", ""))

    def as_dict(self) -> dict:
        return {"goal_id": self.id, "title": self.title, "score": round(self.score, 3),
                "reasons": list(self.reasons), "active_refs": self.active_refs,
                "candidate_refs": self.candidate_refs,
                "resumable_task": (self.resumable_task or {}).get("id")}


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


def _node_statuses(cog: Any) -> dict[str, str]:
    """认知节点 id → status。拿不到就返回空（不阻塞选择）。"""
    if cog is None:
        return {}
    try:
        rows = cog._conn.execute("SELECT id,status FROM nodes").fetchall()  # noqa: SLF001
        return {r["id"]: r["status"] for r in rows}
    except Exception:                                     # noqa: BLE001
        return {}


def _days_since(stamp: str | None) -> float:
    if not stamp:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(stamp))
    except ValueError:
        return 0.0
    delta = datetime.now() - dt
    return max(0.0, delta.total_seconds() / 86400.0)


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


def _parse_days(text: str) -> float | None:
    """从条件文本里抓天数。'每 7 天复评一次' → 7.0。"""
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*(天|日|d|day)", text)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+(?:\.\d+)?)\s*(周|星期|week|w)", text)
    if m:
        return float(m.group(1)) * 7
    return None


def collect_candidates(goals: GoalStore, *, cog: Any = None,
                       statuses: Iterable[str] = ("active",)) -> list[GoalCandidate]:
    """收集候选目标并算分。分数最高的排第一。"""
    statuses = tuple(statuses)
    node_status = _node_statuses(cog)
    out: list[GoalCandidate] = []
    for g in goals.goals(status=None, limit=500):
        if g.get("status") not in statuses:
            continue
        cand = GoalCandidate(goal=g)

        # ---- 1) 可推进性：有没有未完成、未阻塞的任务可以续跑 ----
        pending = [
            t for t in goals.tasks(goal_id=cand.id)
            if t.get("status") in ("pending", "running", "failed")
        ]
        if pending:
            # 优先续跑最近创建的那个
            pending.sort(key=lambda t: str(t.get("created_at") or ""))
            cand.resumable_task = pending[-1]
            cand.score += 30.0
            cand.reasons.append(
                f"可续跑未完成任务 {pending[-1].get('id')}"
                f"（status={pending[-1].get('status')}）——断点续跑比另起炉灶便宜")

        # ---- 2) 认知支撑度（只验存在、不验状态是 B05 的问题）----
        refs = _parse_refs(g.get("cognition_refs"))
        if refs:
            active = sum(1 for r in refs if node_status.get(r) == "active")
            candidate = sum(1 for r in refs if node_status.get(r) == "candidate")
            cand.active_refs = active
            cand.candidate_refs = candidate
            cand.score += 4.0 * active
            if candidate:
                cand.score -= 3.0 * candidate
                cand.reasons.append(
                    f"引用的 {candidate} 条认知只是 candidate（未确立），支撑不牢")
            if active:
                cand.reasons.append(f"引用 {active} 条已确立(active)认知")
            else:
                cand.score -= 5.0
                cand.reasons.append("引用的认知都不是 active——目标建在候选上")
        else:
            cand.score -= 8.0
            cand.reasons.append("没有认知引用——按方案 §9.2 这本该被拒，但历史数据里有")

        # ---- 3) 不确定性：越高越该先做（信息增益）----
        unc = str(g.get("uncertainty") or "").strip()
        if unc:
            cand.score += 2.0
            cand.reasons.append(f"有未解决的不确定性：{unc[:60]}")

        # ---- 4) 阻塞年龄：久 blocked 的该复评 ----
        if g.get("status") == "blocked":
            age = _days_since(g.get("updated_at") or g.get("created_at"))
            cand.score += min(8.0, age * 0.5)
            cand.reasons.append(f"已阻塞 {age:.0f} 天——该复评资源缺口")

        # ---- 5) 复习时效 ----
        if _review_overdue(g):
            cand.score += 6.0
            cand.reasons.append("超过复评条件而未复评——避免僵尸目标")

        out.append(cand)
    out.sort(key=lambda c: (-c.score, str(c.goal.get("created_at") or "")))
    return out


def select_goal(goals: GoalStore, *, cog: Any = None,
                statuses: Iterable[str] = ("active",)) -> tuple[dict | None, list[GoalCandidate]]:
    """选出本轮该推进的目标。

    返回 (选中的目标, 全部候选的排序与依据)。
    候选为空时选中 None——调用方据此报"今天没有值得推进的目标"。
    """
    candidates = collect_candidates(goals, cog=cog, statuses=statuses)
    if not candidates:
        return None, []
    return candidates[0].goal, candidates
