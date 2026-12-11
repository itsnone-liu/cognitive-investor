"""目标选择自主性测试：没有候选目标时，模型可以自主产生新方向。

2026-12-08 两处硬限制取消：
1. choose_goal 不再在 facts 为空时直接返回 stop——改让模型自己决定
2. 新方向不再被"必须能用现有数据/工具"限制——改成本/授权约束
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goals import GoalStore
from ci.v3.goal_choice import (
    ACTIONS,
    SYSTEM,
    choose_goal,
    decide_next_goal,
    gather_facts,
)

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def empty_env(tmp_path: Path):
    """没有候选目标的环境（GO）——专门测"无事可做时能否自主产生新方向"."""
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    goals.ref_validator = lambda rid: cog.node(rid) is not None
    goals.ref_status = lambda rid: (cog.node(rid) or {}).get("status")
    return cog, goals


@pytest.fixture()
def single_env(tmp_path: Path):
    """有一个活跃目标的环境——测旧约束仍然有效."""
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    goals.ref_validator = lambda rid: cog.node(rid) is not None
    goals.ref_status = lambda rid: (cog.node(rid) or {}).get("status")
    nid = cog.add_node(kind="observation", title="t", claim="c")
    gid = goals.propose(
        title="唯一活跃目标", desired_state="ds",
        why_contributes="wc", cognition_refs=[nid],
        falsifier_or_retire="fr", activate=True,
    )
    return cog, goals, gid


# ── 限制一：没有候选目标时不让程序替模型决定 ──────────────────────


def test_empty_facts_explore_accepted(empty_env) -> None:
    """facts 为空时，模型返回 explore + 合法 new_goal → 被接受（不再被提前 stop 拦掉）."""
    cog, goals = empty_env

    def llm(prompt: str):
        return json.dumps({
            "action": "explore",
            "reason": "当前没有活跃目标，从根本目标出发，研究一个新的定价因子方向",
            "new_goal": {
                "title": "新方向：流动性冲击对 A 股定价的影响",
                "desired_state": "形成可量化的流动性冲击指标与超额收益的关系模型",
                "why_contributes": "流动性是 A 股最重要的定价因子之一，直接贡献 NAV",
                "cognition_refs": [],
                "falsifier_or_retire": "若冲击指标与收益无显著相关性（p > 0.1），退役此方向",
                "resource_need": "需要接入 Wind 或 Tushare 的逐笔成交数据",
            },
        }, ensure_ascii=False), {"total_tokens": 150}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.action == "explore", f"应接受 explore，实际 action={decision.action!r}"
    assert not decision.rejected, f"不应被拒，实际 rejected={decision.rejected}"
    assert decision.new_goal is not None
    assert decision.new_goal.get("title"), "new_goal 必须有标题"
    assert facts == [], "事实应为空列表"


def test_empty_facts_stop_accepted(empty_env) -> None:
    """facts 为空时，模型返回 stop → 仍是合法答案（'无事可做'是允许的）."""
    cog, goals = empty_env

    def llm(prompt: str):
        return json.dumps({
            "action": "stop",
            "reason": "当前没有活跃目标，根本目标方向也缺乏足够信号支撑新方向，本轮暂停",
        }, ensure_ascii=False), {"total_tokens": 50}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.action == "stop", f"stop 应是合法答案，实际 action={decision.action!r}"
    assert not decision.rejected, f"stop 不应被拒，实际 rejected={decision.rejected}"
    assert facts == []


def test_empty_facts_continue_rejected(empty_env) -> None:
    """facts 为空时，模型返回 continue + 某个 goal_id → 应被拒（该目标不在候选里）."""
    cog, goals = empty_env

    def llm(prompt: str):
        return json.dumps({
            "action": "continue",
            "goal_id": "不存在的目标",
            "reason": "继续推进之前的分析",
        }, ensure_ascii=False), {"total_tokens": 30}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.rejected, "continue 了一个不在候选里的目标，应被拒"
    assert "不存在" in str(decision.rejected)
    # 兜底：无候选可回退 → stop
    assert decision.action == "stop", f"无候选回退时应 stop，实际 action={decision.action!r}"


def test_empty_facts_explore_without_new_goal_rejected(empty_env) -> None:
    """facts 为空时，explore 缺 new_goal → 仍应被拒（旧约束在空候选场景下也有效）."""
    cog, goals = empty_env

    def llm(prompt: str):
        return json.dumps({
            "action": "explore",
            "reason": "想探索新方向但没写 new_goal",
        }, ensure_ascii=False), {"total_tokens": 20}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.rejected, "explore 缺 new_goal 应被拒"
    assert "new_goal" in str(decision.rejected).lower() or "new_goal" in str(decision.rejected)


# ── 旧约束在有候选时仍然有效 ──────────────────────────────────────


def test_nonexistent_goal_rejected_and_falls_back(single_env) -> None:
    """模型选了不存在的目标 → 被拒并回退（有候选时回退到第一个候选）."""
    cog, goals, gid = single_env

    def llm(prompt: str):
        return json.dumps({
            "action": "continue",
            "goal_id": "完全不存在的 id",
            "reason": "假想的目标",
        }, ensure_ascii=False), {"total_tokens": 10}

    decision, facts = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.rejected, "选了不存在的目标应被拒"
    assert decision.goal_id == gid, f"应回退到第一个（也是唯一）候选 {gid!r}"
    assert decision.action == "continue"


def test_explore_requires_new_goal_with_candidates(single_env) -> None:
    """有候选时 explore 缺 new_goal → 仍应被拒."""
    cog, goals, gid = single_env

    def llm(prompt: str):
        return json.dumps({
            "action": "explore",
            "reason": "想开新方向但忘记写 new_goal",
        }, ensure_ascii=False), {"total_tokens": 20}

    decision, _ = decide_next_goal(goals, llm=llm, cog=cog)
    assert decision.rejected, "explore 缺 new_goal 应被拒"


# ── prompt 文本里不包含旧硬限制 ────────────────────────────────────


def test_system_no_longer_has_hard_data_tool_constraint():
    """SYSTEM 提示词里不再包含'必须能用现有数据/工具回答'这类措辞."""
    assert "必须能用现有数据/工具回答" not in SYSTEM, (
        "旧硬限制不应该出现在 SYSTEM 里："
        "新方向可以需要尚未拥有的资源——这是防回归锁"
    )
    assert "必须能用现有数据/工具" not in SYSTEM, (
        "旧硬限制变体也不应出现"
    )


def test_system_has_resource_cost_constraint():
    """SYSTEM 提示词里有'资源'/'授权'相关的成本约束措辞（防回归锁）."""
    assert "外部成本" in SYSTEM or "授权" in SYSTEM or "resource_need" in SYSTEM, (
        "SYSTEM 应包含成本/授权约束："
        "新方向可以缺资源但要说明缺什么——这是新约束的落点"
    )
    assert "resource_request" in SYSTEM, (
        "SYSTEM 应提到 resource_request 通道——"
        "让模型知道外部资源需求走哪条路"
    )


def test_output_format_includes_resource_need():
    """输出格式里应有 resource_need 可选字段."""
    assert "resource_need" in SYSTEM, (
        "输出格式里应包含 resource_need 字段——这是新能力"
    )


def test_facts_empty_known_is_empty(empty_env) -> None:
    """空环境 gather_facts 返回空列表（事实层不应虚构数据）."""
    cog, goals = empty_env
    facts = gather_facts(goals, cog=cog)
    assert facts == [], "没有活跃目标时事实应为空"