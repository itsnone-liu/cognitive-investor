"""目标选择：程序提供事实、模型决定方向（2026-12-07 架构修正）。

锁住三件事：
1. **程序不排序**——事实以**原始顺序**给出，不按任何分数排（旧实现按分数排，
   "可续跑 +30"压过了实质判断）
2. **模型可以选"分数低但更重要"的目标**——这正是旧设计做不到的
3. **模型输出无效时程序校验并回退**，不静默接受
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goals import GoalStore
from ci.v3.goal_choice import (
    GoalFacts,
    choose_goal,
    decide_next_goal,
    gather_facts,
)

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def env(tmp_path: Path):
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    goals.ref_validator = lambda rid: cog.node(rid) is not None
    goals.ref_status = lambda rid: (cog.node(rid) or {}).get("status")
    nid = cog.add_node(kind="observation", title="t", claim="c")
    # 老目标：有可续跑任务（旧实现给它 +30）
    old = goals.propose(
        title="老目标：尾盘放量阈值标定", desired_state="ds",
        why_contributes="wc", cognition_refs=[nid],
        falsifier_or_retire="fr", activate=True)
    goals.add_task(objective="研究老目标", goal_id=old, budget_tokens=100)
    # 新方向：刚发现，没有任务
    new = goals.propose(
        title="新方向：宏观 regime 变化的传导阈值", desired_state="ds2",
        why_contributes="wc2", cognition_refs=[nid],
        falsifier_or_retire="fr2", activate=True)
    return cog, goals, old, new


def test_facts_are_not_ranked_by_score(env) -> None:
    """程序只陈述事实，不排序——排序是模型的事。"""
    cog, goals, old, new = env
    facts = gather_facts(goals, cog=cog)
    assert len(facts) == 2
    ids = [f.goal_id for f in facts]
    # 程序给的顺序应���跟"创建顺序"或"任何分数"有关——
    # 关键是：它不因为"可续跑"就把老的排前面。
    old_facts = next(f for f in facts if f.goal_id == old)
    assert old_facts.resumable_task_id, "事实里要有可续跑任务（这是事实，不是评分）"
    assert all("score" not in f.as_dict() for f in facts), "事实里不该有分数"


def test_model_can_pick_the_lower_scoring_but_more_important_goal(env) -> None:
    """**模型可以选"旧实现评分低但更重要"的方向**——这正是修正的目的。"""
    cog, goals, old, new = env

    def llm(prompt: str):
        # 模型判断新方向更值得做（按根本目标的长期价值）
        return json.dumps({
            "action": "switch", "goal_id": new,
            "reason": "老目标已反复研究 5 次无进展；宏观 regime 变化是更根本的变量",
        }, ensure_ascii=False), {"total_tokens": 100}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.goal_id == new, "模型的选择必须被采纳"
    assert decision.reason
    assert facts, "事实列表要保留供审计"


def test_invalid_model_output_is_rejected_and_falls_back(env) -> None:
    """模型输出无效 → 程序校验 → 回退，不静默接受。"""
    cog, goals, old, new = env

    def llm(prompt: str):
        return json.dumps({"action": "continue", "goal_id": "不存在的目标"},
                          ensure_ascii=False), {"total_tokens": 10}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.rejected, "无效输出要留痕"
    assert decision.goal_id in {old, new}, "回退到某个真实候选"


def test_stop_is_a_valid_decision(env) -> None:
    """模型可以决定"都不做"——这是它应有的权力。"""
    cog, goals, old, new = env

    def llm(prompt: str):
        return json.dumps({"action": "stop", "reason": "两个方向都在等数据，先不烧 token"},
                          ensure_ascii=False), {"total_tokens": 10}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.action == "stop"
    assert decision.goal_id == ""


def test_explore_requires_a_new_goal(env) -> None:
    """explore（开新方向）必须给出 new_goal。"""
    cog, goals, old, new = env

    def llm(prompt: str):
        return json.dumps({"action": "explore"}, ensure_ascii=False), {"total_tokens": 10}

    decision, _ = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.rejected
