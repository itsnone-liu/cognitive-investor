"""目标分解的测试（2026-12-07，补 B 体系缺的"目标→步骤"层）。

锁住几条：
- 空洞的动作被拒（"深入研究 X"）
- 不可判定的产出被拒（"形成更深的理解"）
- 缺产出/缺放弃条件的处理
- 结构化 checkpoint 真能续跑（不再是"今天没有值得推进的"）
- 模型输出不合规时进 rejected 而不是静默丢弃
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.decompose import (
    Decomposition,
    decompose_goal,
    parse_decomposition,
    persist_steps,
    validate_step,
)
from ci.v3.goals import GoalStore

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def goals(tmp_path: Path) -> GoalStore:
    return GoalStore(tmp_path / "g.db", root_goal=ROOT)


def _goal(goals: GoalStore, title: str = "尾盘放量阈值标定") -> str:
    return goals.propose(
        title=title,
        desired_state="给出可编程的异常放量过滤阈值",
        why_contributes="提升 pm/am 比率对次日超额收益的识别力",
        cognition_refs=["nd_fake"],
        falsifier_or_retire="若过滤后无预测增益则退役",
        activate=True,
    )


# ------------------------------------------------------------------ 校验
def test_valid_step_passes() -> None:
    step, reason = validate_step({
        "action": "调 intraday_minutes 取 510300 近 20 日的 5 分钟 bar",
        "deliverable": "一张含 20 日 × 48 bar 的成交量表（CSV）",
        "needs": ["intraday_minutes"],
        "give_up_if": "工具只返回日线则放弃并申请分钟数据",
        "est_minutes": 30,
    })
    assert reason == "" and step is not None
    assert step.needs == ["intraday_minutes"]
    assert step.est_minutes == 30


def test_vague_action_rejected() -> None:
    step, reason = validate_step({
        "action": "深入研究",
        "deliverable": "一份报告",
    })
    assert step is None and "空洞" in reason


def test_vague_deliverable_rejected() -> None:
    step, reason = validate_step({
        "action": "统计 20 日尾盘放量与次日收益",
        "deliverable": "形成对两者关系的更深理解",
    })
    assert step is None and "不可判定" in reason


def test_missing_deliverable_rejected() -> None:
    step, reason = validate_step({"action": "取数据"})
    assert step is None and "deliverable" in reason


def test_missing_action_rejected() -> None:
    step, reason = validate_step({"deliverable": "一个数"})
    assert step is None and "action" in reason


# ------------------------------------------------------------------ 解析
def test_parse_keeps_valid_and_records_rejected() -> None:
    text = json.dumps({
        "steps": [
            {"action": "取 20 日 5 分钟 bar", "deliverable": "CSV 表", "needs": ["x"]},
            {"action": "深入研究", "deliverable": "报告"},
            {"action": "算阈值", "deliverable": "形成更深的理解"},
        ],
        "blocked_on": "",
        "open_questions": ["历史 pm/am 分段成交额从哪来？"],
    }, ensure_ascii=False)
    result = parse_decomposition("gl_x", text)
    assert len(result.valid_steps) == 1
    assert len(result.rejected) == 2
    assert result.open_questions


def test_parse_tolerates_fenced_json() -> None:
    text = "```json\n{\"steps\":[{\"action\":\"a\",\"deliverable\":\"b\"}]}\n```"
    result = parse_decomposition("gl_x", text)
    assert len(result.valid_steps) == 1


def test_parse_garbage_does_not_crash() -> None:
    result = parse_decomposition("gl_x", "完全不是 JSON")
    assert result.valid_steps == []
    assert result.open_questions


def test_blocked_on_recorded_as_open_question() -> None:
    text = json.dumps({"steps": [], "blocked_on": "缺批量日内分钟数据"}, ensure_ascii=False)
    result = parse_decomposition("gl_x", text)
    assert result.valid_steps == []
    assert any("受阻" in q for q in result.open_questions)


# ------------------------------------------------------------------ 落库
def test_persist_writes_structured_checkpoint(goals: GoalStore) -> None:
    gid = _goal(goals)
    text = json.dumps({
        "steps": [{
            "action": "取 510300 近 20 日 5 分钟 bar",
            "deliverable": "CSV 表",
            "needs": ["intraday_minutes"],
            "give_up_if": "只返回日线则放弃",
            "est_minutes": 30,
        }],
    }, ensure_ascii=False)
    result = parse_decomposition(gid, text)
    ids = persist_steps(goals, gid, result, constraints="只读", budget_tokens=1000)
    assert len(ids) == 1

    task = goals.tasks(goal_id=gid)[0]
    assert task["status"] == "pending"
    assert task["goal_id"] == gid
    assert task["expected_artifact"] == "CSV 表"
    # checkpoint 是结构化 JSON，不是"今天没有值得推进的"
    cp = json.loads(task["checkpoint"])
    assert cp["action"].startswith("取 510300")
    assert cp["needs"] == ["intraday_minutes"]
    assert cp["give_up_if"]


def test_checkpoint_is_not_the_useless_phrase(goals: GoalStore) -> None:
    """核心回归：checkpoint 不能是"今天没有值得推进的"。"""
    gid = _goal(goals)
    text = json.dumps({
        "steps": [{"action": "算 20 日样本的 spearman 相关", "deliverable": "rho 值与 p 值"}],
    }, ensure_ascii=False)
    result = parse_decomposition(gid, text)
    persist_steps(goals, gid, result)
    task = goals.tasks(goal_id=gid)[0]
    assert "今天没有值得推进的" not in (task["checkpoint"] or "")
    assert task["checkpoint"]


# ------------------------------------------------------------------ 端到端
def test_decompose_goal_end_to_end(goals: GoalStore) -> None:
    gid = _goal(goals)
    calls = []

    def llm(prompt: str):
        calls.append(prompt)
        return json.dumps({
            "steps": [{
                "action": "用 intraday_minutes 取 510300 近 20 日 5 分钟 bar",
                "deliverable": "CSV：20 日 × 48 bar 的成交量",
                "needs": ["intraday_minutes"],
                "give_up_if": "工具不支持批量则改为逐日并放弃",
                "est_minutes": 40,
            }],
            "open_questions": [],
        }, ensure_ascii=False), {"total_tokens": 100}

    goal = goals.goal(gid)
    result, ids = decompose_goal(goals, goal, llm=llm, situation="收盘后",
                                 available_tools=["intraday_minutes", "market_bars"])
    assert len(ids) == 1
    assert result.valid_steps[0].deliverable.startswith("CSV")
    # 提示词里必须带上可用工具与目标上下文
    assert "intraday_minutes" in calls[0]
    assert goal["title"] in calls[0]


def test_decompose_dry_run_does_not_persist(goals: GoalStore) -> None:
    gid = _goal(goals)

    def llm(prompt: str):
        return json.dumps({"steps": [{"action": "a", "deliverable": "b"}]}), {"total_tokens": 1}

    result, ids = decompose_goal(goals, goals.goal(gid), llm=llm, persist=False)
    assert ids == []
    assert goals.tasks(goal_id=gid) == []
    assert len(result.valid_steps) == 1
