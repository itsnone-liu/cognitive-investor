"""系统 B：revise / reparent 方法测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.goals import GoalError, GoalStore

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR",
        "aspiration": None, "account": "alpha"}


@pytest.fixture()
def goals(tmp_path: Path) -> GoalStore:
    return GoalStore(tmp_path / "goals.db", root_goal=ROOT)


def _propose(goals: GoalStore, title: str = "识别潜在卖压的可观察代理", **kw) -> str:
    base = dict(title=title, desired_state="能提前识别卖压", why_contributes="卖压识别→减少回撤→提高净收益",
                cognition_refs=["nd_0f89137af4"], falsifier_or_retire="三个季度无增量价值即退役")
    base.update(kw)
    return goals.propose(**base)


# ---------------------------------------------------------------------------
# revise
# ---------------------------------------------------------------------------

def test_revise_updates_fields_and_increments_revision(goals: GoalStore) -> None:
    """revise 改字段成功：返回值反映新值，revision 递增，事件表多一条 revise。"""
    gid = _propose(goals, activate=True)
    orig = goals.goal(gid)
    assert orig["revision"] == 1
    assert orig["title"] == "识别潜在卖压的可观察代理"

    result = goals.revise(gid, title="修正后的标题", reason="原来的标题不够精确")
    assert result["title"] == "修正后的标题"
    assert result["revision"] == 2
    assert result["desired_state"] == "能提前识别卖压"  # 没改的字段不变

    events = goals.events(gid)
    revise_events = [e for e in events if e["action"] == "revise"]
    assert len(revise_events) >= 1
    assert revise_events[0]["reason"] == "原来的标题不够精确"


def test_revise_no_fields_raises(goals: GoalStore) -> None:
    """revise 不给任何字段 → GoalError。"""
    gid = _propose(goals, activate=True)
    with pytest.raises(GoalError, match="没有任何要修订的字段"):
        goals.revise(gid)


def test_revise_nonexistent_ref_raises(goals: GoalStore) -> None:
    """revise 引用不存在的认知 → GoalError（复用 propose 的 ref_validator 校验）。"""
    gid = _propose(goals, activate=True)
    # 注入一个 ref_validator：只认 nd_0f89137af4
    goals.ref_validator = lambda r: r == "nd_0f89137af4"

    with pytest.raises(GoalError, match="引用了不存在的认知"):
        goals.revise(gid, cognition_refs=["nd_nonexistent_123"])


def test_revise_candidate_ref_allowed_investigate(goals: GoalStore) -> None:
    """revise 引用 candidate 认知（investigate 口径）→ 允许。"""
    gid = _propose(goals, activate=True)
    # 注入 ref_validator 和 ref_status：认知存在但状态是 candidate
    goals.ref_validator = lambda r: r == "nd_candidate_1"
    goals.ref_status = lambda r: "candidate" if r == "nd_candidate_1" else None

    # investigate 口径允许 candidate → 不应报错
    result = goals.revise(gid, cognition_refs=["nd_candidate_1"], reason="改用候选认知")
    assert "nd_candidate_1" in result["cognition_refs"]


def test_revise_retired_goal_raises(goals: GoalStore) -> None:
    """revise 一个 retired 目标 → GoalError（退役不复活）。"""
    gid = _propose(goals, activate=True)
    goals.retire(gid, reason="已无价值")
    with pytest.raises(GoalError, match="已退役目标不能复活"):
        goals.revise(gid, title="试图复活")


def test_revise_nonexistent_goal_raises(goals: GoalStore) -> None:
    """revise 不存在的目标 → GoalError。"""
    with pytest.raises(GoalError, match="未知目标"):
        goals.revise("gl_not_exist", title="不存在")


def test_revise_updates_multiple_fields(goals: GoalStore) -> None:
    """revise 一次改多个字段，全都生效。"""
    gid = _propose(goals, activate=True)
    result = goals.revise(gid,
                          title="新标题",
                          desired_state="新期望",
                          uncertainty="高",
                          reason="批量修订")
    assert result["title"] == "新标题"
    assert result["desired_state"] == "新期望"
    assert result["uncertainty"] == "高"
    assert result["revision"] == 2


def test_revise_dependencies_serialized(goals: GoalStore) -> None:
    """revise 修改 dependencies，返回的是列表而非字符串。"""
    gid = _propose(goals, activate=True)
    result = goals.revise(gid, dependencies=["dep_a", "dep_b"], reason="加依赖")
    assert result["dependencies"] == ["dep_a", "dep_b"]


def test_revise_cognition_refs_replaces_not_appends(goals: GoalStore) -> None:
    """cognition_refs 给了就替换，不是追加。"""
    gid = _propose(goals, cognition_refs=["nd_0f89137af4", "nd_extra"], activate=True)
    goals.ref_validator = lambda r: r in ("nd_0f89137af4", "nd_only")
    goals.ref_status = lambda r: "active"

    goals.revise(gid, cognition_refs=["nd_only"], reason="精简引用")
    result = goals.goal(gid)
    assert result["cognition_refs"] == ["nd_only"]


# ---------------------------------------------------------------------------
# reparent
# ---------------------------------------------------------------------------

def test_reparent_changes_parents(goals: GoalStore) -> None:
    """reparent 改父成功，children() 能查到新关系。"""
    old_parent = _propose(goals, "旧父", activate=True)
    new_parent = _propose(goals, "新父", activate=True)
    child = _propose(goals, "子", parent_ids=[old_parent], activate=True)

    assert {g["id"] for g in goals.children(old_parent)} == {child}
    assert goals.children(new_parent) == []

    goals.reparent(child, parent_ids=[new_parent], reason="重新归属")

    assert goals.children(old_parent) == []
    assert {g["id"] for g in goals.children(new_parent)} == {child}


def test_reparent_nonexistent_parent_raises(goals: GoalStore) -> None:
    """reparent 指向不存在的父 → GoalError。"""
    gid = _propose(goals, activate=True)
    with pytest.raises(GoalError, match="父目标不存在"):
        goals.reparent(gid, parent_ids=["gl_not_exist"])


def test_reparent_self_parent_raises(goals: GoalStore) -> None:
    """reparent 把自己当父 → GoalError。"""
    gid = _propose(goals, activate=True)
    with pytest.raises(GoalError, match="不能以自己为父目标"):
        goals.reparent(gid, parent_ids=[gid])


def test_reparent_cycle_rolls_back(goals: GoalStore) -> None:
    """reparent 造成环 → GoalError 且数据库里的 parent_ids 没被改脏。

    这是最重要的一条：断言失败后 goal 的 parent_ids 仍是原值。
    """
    a = _propose(goals, "A", activate=True)
    b = _propose(goals, "B", parent_ids=[a], activate=True)
    c = _propose(goals, "C", parent_ids=[b], activate=True)

    # 把 a 的父设为 c → 形成 a→b→c→a 环路
    original_parents = goals.goal(a)["parent_ids"]
    with pytest.raises(GoalError, match="环路"):
        goals.reparent(a, parent_ids=[c], reason="尝试制造环路")

    # 数据库不能被改脏：a 的 parent_ids 必须仍是原值
    after = goals.goal(a)
    assert after["parent_ids"] == original_parents


def test_reparent_multiple_parents(goals: GoalStore) -> None:
    """reparent 支持多个父目标。"""
    p1 = _propose(goals, "P1", activate=True)
    p2 = _propose(goals, "P2", activate=True)
    child = _propose(goals, "子", parent_ids=[p1], activate=True)

    goals.reparent(child, parent_ids=[p1, p2], reason="多归属")
    result = goals.goal(child)
    assert set(result["parent_ids"]) == {p1, p2}


def test_reparent_logs_event(goals: GoalStore) -> None:
    """reparent 写入一条 goal_events 事件，action 为 reparent。"""
    p = _propose(goals, "父", activate=True)
    child = _propose(goals, "子", activate=True)

    goals.reparent(child, parent_ids=[p], reason="归属调整")
    events = goals.events(child)
    reparent_events = [e for e in events if e["action"] == "reparent"]
    assert len(reparent_events) >= 1
    assert reparent_events[0]["reason"] == "归属调整"


# ---------------------------------------------------------------------------
# WAL
# ---------------------------------------------------------------------------

def test_wal_enabled_on_new_db(tmp_path: Path) -> None:
    """新建 GoalStore 后 journal_mode 应为 WAL。"""
    gs = GoalStore(tmp_path / "wal_test.db", root_goal=ROOT)
    row = gs._conn.execute("PRAGMA journal_mode").fetchone()  # noqa: SLF001
    # SQLite 返回的 journal_mode 通常是 "wal"（小写）或 "wal" 的变体
    assert row[0].lower() == "wal"