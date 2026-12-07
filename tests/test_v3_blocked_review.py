"""B04 blocked 目标自动复评的测试（2026-12-07）。

核心行为：
- 卡点映射到能力，能力全部可用 → 恢复 active
- 只解除一部分 → 仍 blocked 但写清"还差什么"
- 卡点无法映射 → 不动（不猜）
- dry_run 默认 True（复评会改目标状态，应先看再落）
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.blocked_review import build_capability_map, review_blocked_goals
from ci.v3.goals import GoalStore

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}

CAP_MAP = {
    "批量获取历史日内分钟线": "intraday_minutes_batch",
    "历史 pm/am 分段成交额": "pmam_history_bulk",
}

BLOCKER = ("缺少批量获取历史日内分钟线或历史 pm/am 分段成交额的数据接口。"
           "当前工具只能逐日查询，无法积累 N≥20 的历史样本。")


@pytest.fixture()
def goals(tmp_path: Path) -> GoalStore:
    g = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    gid = g.propose(
        title="阈值标定", desired_state="给出可编程阈值",
        why_contributes="提升识别力", cognition_refs=["nd_x"],
        falsifier_or_retire="无增益则退役", activate=True,
    )
    g.set_status(gid, "blocked", reason=BLOCKER)
    return g


def _blocked_id(goals: GoalStore) -> str:
    return goals.goals(status="blocked", limit=10)[0]["id"]


def test_all_capabilities_available_resumes(goals: GoalStore) -> None:
    gid = _blocked_id(goals)
    r = review_blocked_goals(
        goals, capability_map=CAP_MAP,
        available=["intraday_minutes_batch", "pmam_history_bulk"],
        dry_run=False,
    )
    assert len(r.resumed) == 1
    assert r.resumed[0]["goal_id"] == gid
    assert goals.goal(gid)["status"] == "active"
    # 恢复必须有理由（可审计）
    events = [e for e in goals.events(gid, limit=10) if e["action"] == "activate"]
    assert events and "解除" in events[0]["reason"]


def test_partial_resolution_stays_blocked_with_precise_gap(goals: GoalStore) -> None:
    gid = _blocked_id(goals)
    r = review_blocked_goals(
        goals, capability_map=CAP_MAP,
        available=["intraday_minutes_batch"],       # pmam_history_bulk 还没有
        dry_run=False,
    )
    assert r.resumed == []
    assert len(r.still_blocked) == 1
    assert r.still_blocked[0]["missing"] == ["pmam_history_bulk"]
    assert goals.goal(gid)["status"] == "blocked"
    # 卡点原因应更新成"还差什么"
    events = [e for e in goals.events(gid, limit=10) if e["action"] == "block"]
    assert events and "pmam_history_bulk" in events[0]["reason"]


def test_dry_run_does_not_change_state(goals: GoalStore) -> None:
    gid = _blocked_id(goals)
    r = review_blocked_goals(
        goals, capability_map=CAP_MAP,
        available=["intraday_minutes_batch", "pmam_history_bulk"],
        dry_run=True,
    )
    assert r.resumed and r.resumed[0]["action"] == "would_resume"
    assert goals.goal(gid)["status"] == "blocked", "dry_run 不该改状态"


def test_dry_run_is_the_default(goals: GoalStore) -> None:
    gid = _blocked_id(goals)
    review_blocked_goals(goals, capability_map=CAP_MAP,
                         available=["intraday_minutes_batch", "pmam_history_bulk"])
    assert goals.goal(gid)["status"] == "blocked"


def test_unmappable_blocker_is_skipped_not_guessed(goals: GoalStore) -> None:
    """卡点里没有已知能力 → 不动。不猜。"""
    gid = _blocked_id(goals)
    goals.set_status(gid, "blocked", reason="需要有人给我打个电话")
    r = review_blocked_goals(
        goals, capability_map=CAP_MAP,
        available=["intraday_minutes_batch", "pmam_history_bulk"],
        dry_run=False,
    )
    assert r.resumed == [] and r.still_blocked == []
    assert len(r.skipped) == 1
    assert goals.goal(gid)["status"] == "blocked"


def test_no_block_event_is_skipped(goals: GoalStore) -> None:
    gid = _blocked_id(goals)
    # 手工插一条没有 block 事件的 blocked 目标
    with goals._conn:  # noqa: SLF001
        goals._conn.execute(  # noqa: SLF001
            "INSERT INTO goals(id,root_id,parent_ids,title,desired_state,why_contributes,"
            "cognition_refs,falsifier_or_retire,status,revision,created_at,updated_at)"
            " VALUES('gl_noblock','improve_long_term_net_return','','无事件目标','x','y','',"
            "'z','blocked',1,'2026-12-01T00:00:00','2026-12-01T00:00:00')")
        goals._conn.commit()  # noqa: SLF001
    r = review_blocked_goals(goals, capability_map=CAP_MAP,
                             available=["intraday_minutes_batch"], dry_run=False)
    assert any(s["goal_id"] == "gl_noblock" for s in r.skipped)


def test_no_capability_map_means_nothing_resumes(goals: GoalStore) -> None:
    """没有映射表 → 一条都不能恢复（不能凭文本猜）。"""
    gid = _blocked_id(goals)
    r = review_blocked_goals(goals, capability_map={},
                             available=["intraday_minutes_batch", "pmam_history_bulk"],
                             dry_run=False)
    assert r.resumed == []
    assert goals.goal(gid)["status"] == "blocked"


def test_build_capability_map_extracts_identifiers() -> None:
    """自动构造只做候选，结果需人工复核。"""
    cands = build_capability_map([
        "缺少 intraday_minutes_batch 接口或 pmam_bulk 端点",
        "工具 market_bars 只返回日线",
    ])
    assert "intraday_minutes_batch" in cands
    assert "pmam_bulk" in cands
    assert "market_bars" in cands
    # 普通词不应进候选
    assert "data" not in cands and "tool" not in cands


def test_active_goals_untouched(goals: GoalStore) -> None:
    """复评只看 blocked，不该动 active。"""
    # 另建一个 active 目标（fixture 里那唯一的已被 block）
    other = goals.propose(
        title="另一个目标", desired_state="x", why_contributes="y",
        cognition_refs=["nd_x"], falsifier_or_retire="z", activate=True,
    )
    r = review_blocked_goals(goals, capability_map=CAP_MAP,
                             available=["intraday_minutes_batch"], dry_run=False)
    assert all(g["goal_id"] != other for g in r.resumed)
    assert goals.goal(other)["status"] == "active"
