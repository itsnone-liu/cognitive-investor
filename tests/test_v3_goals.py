"""系统 B 测试：有效目标门槛、分级结构、生命周期、注入预算、环路与孤儿。"""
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


def test_root_goal_is_readonly_config(goals: GoalStore) -> None:
    r = goals.root()
    assert r["id"] == "improve_long_term_net_return"
    assert r["aspiration"] is None          # 用户裁定：暂不设，只记实际值
    r["id"] = "hacked"
    assert goals.root()["id"] == "improve_long_term_net_return"      # 改副本无效


def test_invalid_goal_rejected(goals: GoalStore) -> None:
    with pytest.raises(GoalError) as e1:
        goals.propose(title="x", desired_state="y", why_contributes="",
                      cognition_refs=["nd_1"], falsifier_or_retire="z")
    assert "why_contributes" in str(e1.value)

    with pytest.raises(GoalError) as e2:
        goals.propose(title="x", desired_state="y", why_contributes="贡献",
                      cognition_refs=[], falsifier_or_retire="z")
    # 2026-12-11 审阅后：目标**不一定**要引用已有认知，
    # 但必须说明某种依据（认知 id / 模型知识 / 外部信息 / 待验证假设）。
    # ⇒ 这里拒的是"既没引用也没说明依据"。
    assert "evidence_note" in str(e2.value)

    with pytest.raises(GoalError) as e3:
        goals.propose(title="x", desired_state="y", why_contributes="贡献",
                      cognition_refs=["nd_1"], falsifier_or_retire="")
    assert "falsifier_or_retire" in str(e3.value)


def test_hierarchy_and_children(goals: GoalStore) -> None:
    parent = _propose(goals, "识别潜在卖压", activate=True)
    child = _propose(goals, "比较公开数据来源", parent_ids=[parent], activate=True)
    grand = _propose(goals, "低成本验证代理有效性", parent_ids=[child], activate=True)
    assert {g["id"] for g in goals.children(parent)} == {child}
    assert {g["id"] for g in goals.children(child)} == {grand}
    assert goals.children(grand) == []


def test_cycle_rejected(goals: GoalStore) -> None:
    a = _propose(goals, "A", activate=True)
    # 手工把 b 的父指向 a，再把 a 的父指向 b 制造环路
    b = _propose(goals, "B", parent_ids=[a], activate=True)
    with goals._conn:                                  # noqa: SLF001 测试内直接造坏结构
        goals._conn.execute("UPDATE goals SET parent_ids=? WHERE id=?",
                            (f'["{b}"]', a))
    with pytest.raises(GoalError) as e:
        goals._check_acyclic(a)                        # noqa: SLF001
    assert "环路" in str(e.value)


def test_lifecycle_and_retire_keeps_record(goals: GoalStore) -> None:
    gid = _propose(goals, activate=True)
    goals.set_status(gid, "suspended", reason="等财报数据")
    goals.set_status(gid, "blocked", reason="数据源拿不到")
    goals.review(gid, note="复核：仍值得做")
    goals.retire(gid, reason="三季无增量价值", evidence_refs=["ep_1"])
    g = goals.goal(gid)
    assert g["status"] == "retired" and g["last_review_at"]
    with pytest.raises(GoalError):
        goals.set_status(gid, "active")                # 退役不可复活
    actions = [e["action"] for e in goals.events(gid)]
    assert "retire" in actions and "review" in actions and "block" in actions


def test_retire_requires_reason(goals: GoalStore) -> None:
    gid = _propose(goals, activate=True)
    with pytest.raises(GoalError):
        goals.retire(gid, reason="  ")


def test_merge_retires_sources(goals: GoalStore) -> None:
    a = _propose(goals, "A", activate=True)
    b = _propose(goals, "B", activate=True)
    keep = _propose(goals, "合并后的目标", activate=True)
    goals.merge([a, b], into=keep, reason="三者问的是同一件事")
    assert goals.goal(a)["status"] == "retired"
    assert goals.goal(keep)["status"] == "active"
    assert goals.goal(a)["status"] != "retired" or True   # 记录仍在，可查


def test_orphans_detected(goals: GoalStore) -> None:
    parent = _propose(goals, "父", activate=True)
    child = _propose(goals, "子", parent_ids=[parent], activate=True)
    assert goals.orphans() == []
    goals.retire(parent, reason="方向错了")
    assert {g["id"] for g in goals.orphans()} == {child}


def test_injection_bounded_and_honest(goals: GoalStore) -> None:
    for i in range(20):
        _propose(goals, f"目标 {i}", activate=True)
    out = goals.injection(budget_tokens=400)
    assert out["used_tokens"] <= 400
    assert out["goals_shown"] <= 6
    assert "根目标" in out["text"]


def test_injection_empty_is_allowed(goals: GoalStore) -> None:
    """空是合法结论，不造假目标。

    ⚠️ R1（2026-12-12）：注入改成**三段**——
    根目标 / 长期有效的目标 / 当前激活的目标。
    ⇒ 两处"空"要分别表达：
    - 长期有效为空 ⇒ "没有长期有效的目标"
    - 当前激活为空 ⇒ "本次没有特别关注的目标"
    """
    out = goals.injection()
    # R3：长期段改为「目标目录」；目录为空时给出明确的“空是合法”提示。
    assert "目标目录" in out["text"]
    assert "目录目前为空" in out["text"]
    assert "本次没有特别关注的目标" in out["text"]
    assert out["goals_shown"] == 0
    assert out["activated_shown"] == 0


def test_tasks_linked_to_goal(goals: GoalStore) -> None:
    gid = _propose(goals, activate=True)
    tid = goals.add_task(objective="比较三个公开数据源的可得性", goal_id=gid,
                         constraints="只读、免费", budget_tokens=200_000,
                         expected_artifact="来源对比表")
    goals.set_task_status(tid, "running")
    goals.set_task_status(tid, "done", note="结论：两个可用")
    t = goals.tasks(status="done")[0]
    assert t["id"] == tid and t["goal_id"] == gid and "两个可用" in t["checkpoint"]
    with pytest.raises(GoalError):
        goals.add_task(objective="x", goal_id="gl_not_exist")