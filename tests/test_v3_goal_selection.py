"""目标选择的测试（2026-12-07，修 B02）。

背景：`v3_initiative.py` 原来固定 `goal = active[0]`——按创建顺序取第一个
active 目标。这让自主性退化成"按顺序干活"。

这些测试锁住：选择依据可审计、认知支撑度区分 active/candidate（审阅 B05）、
可续跑任务优先、复评时效、阻塞年龄。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goal_selection import collect_candidates, select_goal
from ci.v3.goals import GoalStore

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def env(tmp_path: Path):
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "b.db", root_goal=ROOT)
    return cog, goals


def _active_ref(cog: CognitionStore) -> str:
    return cog.add_node(kind="observation", title="支撑认知", claim="已确立的判断",
                        boundary="条件", counterexamples="反例")


def _candidate_ref(cog: CognitionStore) -> str:
    return cog.add_node(kind="observation", title="候选认知", claim="还没确立的判断",
                        boundary="条件", counterexamples="反例", status="candidate")


def _propose(goals: GoalStore, title: str, refs, **kw) -> str:
    return goals.propose(
        title=title, desired_state=kw.pop("desired_state", "达到某个状态"),
        why_contributes=kw.pop("why_contributes", "贡献到根目标"),
        cognition_refs=refs, falsifier_or_retire=kw.pop("falsifier", "证据反驳时退役"),
        activate=True, **kw)


def test_no_candidates_returns_none(env) -> None:
    cog, goals = env
    chosen, cands = select_goal(goals, cog=cog)
    assert chosen is None and cands == []


def test_single_active_goal_selected(env) -> None:
    cog, goals = env
    ref = _active_ref(cog)
    gid = _propose(goals, "唯一目标", [ref])
    chosen, cands = select_goal(goals, cog=cog)
    assert chosen is not None and chosen["id"] == gid
    assert len(cands) == 1


def test_not_taken_by_creation_order(env) -> None:
    """核心回归：不能按创建顺序取第一个。

    先建一个"弱"目标（只有 candidate 认知支撑），后建一个"强"目标
    （active 认知支撑 + 有未完成任务）。旧的 active[0] 会选前者。
    """
    cog, goals = env
    weak_ref = _candidate_ref(cog)
    strong_ref = _active_ref(cog)
    weak = _propose(goals, "弱目标", [weak_ref])
    strong = _propose(goals, "强目标", [strong_ref])
    goals.add_task(objective="推进强目标", goal_id=strong, budget_tokens=1000)

    chosen, cands = select_goal(goals, cog=cog)
    assert chosen is not None and chosen["id"] == strong, \
        f"应选强目标 {strong}，实际选了 {chosen and chosen['id']}（弱={weak}）"
    # 且候选排序里强目标在前
    assert cands[0].id == strong


def test_candidate_refs_lower_score_than_active(env) -> None:
    """审阅 B05：只验存在、不验状态 → 拿 candidate 当 established。"""
    cog, goals = env
    active_ref = _active_ref(cog)
    cand_ref = _candidate_ref(cog)
    _propose(goals, "有active支撑", [active_ref])
    _propose(goals, "只有candidate支撑", [cand_ref])

    cands = collect_candidates(goals, cog=cog)
    by_title = {c.title: c for c in cands}
    strong = by_title["有active支撑"]
    weak = by_title["只有candidate支撑"]
    assert strong.score > weak.score, \
        f"active 支撑应得分更高：{strong.score} vs {weak.score}"
    assert strong.active_refs == 1 and weak.active_refs == 0
    assert weak.candidate_refs == 1
    assert any("candidate" in r for r in weak.reasons)


def test_resumable_task_wins(env) -> None:
    cog, goals = env
    ref = _active_ref(cog)
    a = _propose(goals, "目标A", [ref])
    b = _propose(goals, "目标B", [ref])
    goals.add_task(objective="B的任务", goal_id=b, budget_tokens=1000)
    chosen, _ = select_goal(goals, cog=cog)
    assert chosen is not None and chosen["id"] == b, "有可续跑任务的目标应优先"


def test_reasons_are_auditable(env) -> None:
    cog, goals = env
    ref = _active_ref(cog)
    _propose(goals, "目标", [ref])
    _, cands = select_goal(goals, cog=cog)
    assert cands[0].reasons, "选择依据必须留痕，否则不可审计"
    d = cands[0].as_dict()
    assert d["goal_id"] and isinstance(d["score"], float)
    assert "reasons" in d


def test_only_active_statuses_considered(env) -> None:
    cog, goals = env
    ref = _active_ref(cog)
    gid = _propose(goals, "目标", [ref])
    goals.set_status(gid, "retired", reason="测试")
    chosen, cands = select_goal(goals, cog=cog)
    assert chosen is None and cands == []


def test_no_refs_penalised(env) -> None:
    """没有认知引用的目标（历史脏数据）应被压分。"""
    cog, goals = env
    ref = _active_ref(cog)
    _propose(goals, "有引用", [ref])
    # 直接插一条无引用的（绕过 propose 的门槛，模拟历史脏数据）
    with goals._conn:  # noqa: SLF001
        goals._conn.execute(  # noqa: SLF001
            "INSERT INTO goals(id,root_id,parent_ids,title,desired_state,why_contributes,"
            "cognition_refs,falsifier_or_retire,status,revision,created_at,updated_at)"
            " VALUES('gl_dirty','improve_long_term_net_return','','脏目标','x','y','',"
            "'z','active',1,'2026-12-01T00:00:00','2026-12-01T00:00:00')")
        goals._conn.commit()  # noqa: SLF001
    cands = collect_candidates(goals, cog=cog)
    by_title = {c.title: c for c in cands}
    assert by_title["脏目标"].score < by_title["有引用"].score
    assert any("没有认知引用" in r for r in by_title["脏目标"].reasons)
