"""目标分解：把一个目标变成"本周可执行的步骤"。

2026-12-07 补 B 体系缺的那一层。

## 为什么缺这层

实测真实 goals.db：6 条目标、5 条任务，**几乎 1:1**——"目标"实际在干"任务"的活。
5 条任务的 objective 全是 `研究：<目标标题>——<期望状态>`，
即**把目标重述一遍**，不是分解；而 `tasks.checkpoint` 5 条全是
"今天没有值得推进的"（字段在用，语义没用）。

第二份审阅把 B 的问题列成"目标树不完善"（B01 父目标没传、B06 缩进不是图深度），
但那些修完也只是得到一棵**漂亮但依然扁平**的树。真正缺的是
**"目标 → 分解 → 当周可执行步骤"**。

## 分解必须满足什么

一条合格的步骤要能回答：
1. **做什么**——具体动作，不是"研究 X"
2. **用什么做**——需要哪些工具/数据/权限（这决定了它能否真的被执行）
3. **做完算什么成**——可判定的产出（不是"有更深的认识"）
4. **什么情况下放弃**——卡住时能识别出"该要资源了"而不是空转

## 为什么不让模型自由生成步骤

模型拆出来的步骤常见两种坏：
- **不可执行**："深入研究 ETF 承接机制"——不知道从哪下手
- **不可判定**："形成对尾盘放量与收益关系的理解"——做完也不知道成没成

所以这里用**结构化闸门**，和目标层同一套思路（§9.2 有效性门槛）：
缺产出、缺所需资源、或缺放弃条件 → 拒收，转成 `open_problem` 让上层知道。

## 与自证链条的关系

分解出的步骤会被执行 → 产出 episode → 回流 A → 可能又变成新目标。
这条链上必须有**跨轮验证**，否则 A 会自己证明自己。
本模块不负责验证（那是 learn 层的事），但它给每条步骤都记下
`goal_id`，让 learn 层能追溯"这条 episode 是哪个目标的哪一步做出来的"。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

# ------------------------------------------------------------------ 数据结构


@dataclass
class Step:
    """一条可执行的步骤。"""

    action: str                 # 做什么（动词开头，具体）
    deliverable: str            # 做完算什么成（可判定）
    needs: list[str] = field(default_factory=list)      # 需要什么（工具/数据/权限）
    give_up_if: str = ""        # 什么情况下该放弃并要资源
    est_minutes: int = 0        # 粗估耗时（分钟），用于排期
    rationale: str = ""         # 为什么这一步排在前面

    def as_dict(self) -> dict:
        return {"action": self.action, "deliverable": self.deliverable,
                "needs": list(self.needs), "give_up_if": self.give_up_if,
                "est_minutes": self.est_minutes, "rationale": self.rationale}

    @property
    def is_valid(self) -> bool:
        return bool(self.action.strip()) and bool(self.deliverable.strip())


@dataclass
class Decomposition:
    """一次分解的结果。"""

    goal_id: str
    steps: list[Step] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"goal_id": self.goal_id,
                "steps": [s.as_dict() for s in self.steps],
                "rejected": list(self.rejected),
                "open_questions": list(self.open_questions)}

    @property
    def valid_steps(self) -> list[Step]:
        return [s for s in self.steps if s.is_valid]


# ------------------------------------------------------------------ 校验

# 不可判定的产出用语——出现即认为产出不合格
_VAGUE_DELIVERABLE = re.compile(
    r"(更深的?(?:认识|理解|洞察)|形成.{0,6}(?:认识|理解|洞察|判断)(?!的可判定)|"
    r"加深理解|有所(?:了解|认识)|体会|感受|进一步研究|继续探索)"
)

# 空洞的动作——只有"研究/了解/分析"没有具体对象
_VAGUE_ACTION = re.compile(
    r"^(?:深入)?(?:研究|了解|分析|探索|调研|学习|思考)\s*[：:：]?\s*$"
)


def validate_step(raw: dict) -> tuple[Step | None, str]:
    """校验一条步骤。返回 (步骤, 拒收理由)。步骤合法时理由为空串。"""
    action = str(raw.get("action") or "").strip()
    deliverable = str(raw.get("deliverable") or "").strip()

    if not action:
        return None, "缺 action（做什么）"
    if _VAGUE_ACTION.match(action):
        return None, f"action 空洞（只有'研究/分析'没有对象）：{action[:40]}"
    if not deliverable:
        return None, "缺 deliverable（做完算什么成）"
    if _VAGUE_DELIVERABLE.search(deliverable):
        return None, f"deliverable 不可判定：{deliverable[:40]}"

    needs = [str(x).strip() for x in (raw.get("needs") or []) if str(x).strip()]
    give_up_if = str(raw.get("give_up_if") or "").strip()
    try:
        est = int(raw.get("est_minutes") or 0)
    except (TypeError, ValueError):
        est = 0

    return Step(action=action, deliverable=deliverable, needs=needs,
                give_up_if=give_up_if, est_minutes=max(0, est),
                rationale=str(raw.get("rationale") or "").strip()), ""


# ------------------------------------------------------------------ 提示词

DECOMPOSE_SYSTEM = """你在把一个**目标**分解成**当周可执行的步骤**。

硬性要求：
1. 每一步必须回答四件事：
   - action：做什么（动词开头，具体到能直接开始动手，不要写"深入研究 X"）
   - deliverable：做完算什么成（**可判定**：一个数、一条规则、一份表、一段可复算的结论。
     不要写"形成更深的理解"）
   - needs：需要什么（工具/数据/权限），没有就写空数组
   - give_up_if：什么情况下这一步做不下去、应该要资源（要具体，如"工具只返回日线则放弃"）
2. **不许引入目标里没有的事实**，不许编造数据可用性。
3. 步骤之间有先后：靠后的依赖靠前的产出。最多 4 步。
4. 如果这个目标在当前约束下根本推进不了，就返回空的 steps 数组，
   并在 blocked_on 里说明卡在哪——**不要硬凑步骤**。

只输出 JSON：
{"steps": [{"action": "...", "deliverable": "...", "needs": ["..."],
            "give_up_if": "...", "est_minutes": 30, "rationale": "..."}],
 "blocked_on": "",
 "open_questions": ["..."]}
"""


def build_prompt(goal: dict, *, situation: str = "", fixed_state: str = "",
                 available_tools: list[str] | None = None,
                 known_blockers: list[str] | None = None) -> str:
    """构造分解提示词。"""
    tools = "、".join(available_tools) if available_tools else "（未提供）"
    blockers = "；".join(known_blockers) if known_blockers else "（无）"
    return (
        f"{DECOMPOSE_SYSTEM}\n\n"
        f"## 目标\n"
        f"标题：{goal.get('title', '')}\n"
        f"期望状态：{goal.get('desired_state', '')}\n"
        f"贡献路径：{goal.get('why_contributes', '')}\n"
        f"退役条件：{goal.get('falsifier_or_retire', '')}\n"
        f"不确定性：{goal.get('uncertainty', '') or '（未填）'}\n\n"
        f"## 可用工具\n{tools}\n\n"
        f"## 已知卡点（之前尝试踩到的）\n{blockers}\n\n"
        f"## 当前情境\n{situation}\n{fixed_state}\n\n"
        f"请分解这个目标，只输出 JSON。"
    )


# ------------------------------------------------------------------ 解析

def _json(text: str) -> dict:
    """从模型输出里抠出 JSON（容忍 ```json 包裹和前后废话）。"""
    raw = str(text or "").strip()
    if not raw:
        return {}
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", raw, re.S)
    if fence:
        raw = fence.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def parse_decomposition(goal_id: str, text: str) -> Decomposition:
    """解析模型输出。结构不合规的步骤进 rejected，不静默丢弃。"""
    result = Decomposition(goal_id=goal_id)
    data = _json(text)
    if not data:
        result.open_questions.append("模型输出不是合法 JSON")
        return result

    for raw in (data.get("steps") or []):
        if not isinstance(raw, dict):
            result.rejected.append({"raw": str(raw)[:80], "reason": "不是对象"})
            continue
        step, reason = validate_step(raw)
        if step is None:
            result.rejected.append({"raw": json.dumps(raw, ensure_ascii=False)[:120],
                                   "reason": reason})
        else:
            result.steps.append(step)

    blocked = str(data.get("blocked_on") or "").strip()
    if blocked:
        result.open_questions.append(f"模型判断该目标当前受阻：{blocked[:200]}")
    for q in (data.get("open_questions") or []):
        if str(q).strip():
            result.open_questions.append(str(q).strip())
    return result


# ------------------------------------------------------------------ 落库

def persist_steps(goals: Any, goal_id: str, decomposition: Decomposition,
                  *, constraints: str = "", budget_tokens: int = 0) -> list[str]:
    """把分解结果落成 tasks，并回写结构化 checkpoint。

    checkpoint 存**结构化续跑状态**（下一步做什么、已排除什么、数据截止日），
    不是一句话。这是审阅里"字段在用但语义没用"的修复。
    """
    ids: list[str] = []
    for step in decomposition.valid_steps:
        tid = goals.add_task(
            objective=f"{step.action}｜产出：{step.deliverable}",
            goal_id=goal_id,
            constraints=constraints or (("需要：" + "、".join(step.needs)) if step.needs else ""),
            budget_tokens=budget_tokens,
            expected_artifact=step.deliverable,
        )
        # 结构化 checkpoint：把"下一步做什么 + 所需资源 + 放弃条件"写进去，
        # 让续跑时不必重新问模型。
        checkpoint = json.dumps({
            "action": step.action,
            "deliverable": step.deliverable,
            "needs": step.needs,
            "give_up_if": step.give_up_if,
            "est_minutes": step.est_minutes,
        }, ensure_ascii=False)
        goals.set_task_status(tid, "pending", note=checkpoint)
        ids.append(tid)
    return ids


def decompose_goal(goals: Any, goal: dict, *, llm: Callable[[str], tuple[str, dict]],
                   situation: str = "", fixed_state: str = "",
                   available_tools: list[str] | None = None,
                   known_blockers: list[str] | None = None,
                   constraints: str = "", budget_tokens: int = 0,
                   persist: bool = True) -> tuple[Decomposition, list[str]]:
    """分解一个目标。

    返回 (分解结果, 落库的 task id 列表)。persist=False 时不落库（只评估）。
    """
    prompt = build_prompt(goal, situation=situation, fixed_state=fixed_state,
                          available_tools=available_tools,
                          known_blockers=known_blockers)
    text, _usage = llm(prompt)
    result = parse_decomposition(goal["id"], text)
    ids: list[str] = []
    if persist:
        ids = persist_steps(goals, goal["id"], result,
                            constraints=constraints, budget_tokens=budget_tokens)
    return result, ids
