"""目标激活的**会话作用域**（R1）。

用户 2026-12-12：
> 当前目标激活通过 `last_activated_at IS NOT NULL` 判断哪些目标处于激活状态。
> 但这个激活状态是全局持久化的，并没有关联当前 Session 或 Run。
> 长期运行后，可能逐渐积累大量处于激活状态的目标，又回到我们最初要解决的问题。

⇒ 激活记录带 **scope**（= 认知活动），工作集按 scope 查。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.v3.goals import GoalStore  # noqa: E402


def _store(tmp_path: Path) -> GoalStore:
    store = GoalStore(tmp_path / "goals.db", root_goal={
        "id": "improve_long_term_net_return", "metric": "net_NAV_CAGR",
    })
    store.propose(title="方向一", desired_state="d", why_contributes="w",
                  cognition_refs=[], falsifier_or_retire="f",
                  evidence_basis="model_knowledge", evidence_note="n")
    store.propose(title="方向二", desired_state="d", why_contributes="w",
                  cognition_refs=[], falsifier_or_retire="f",
                  evidence_basis="model_knowledge", evidence_note="n")
    return store


def test_activation_does_not_leak_across_sessions(tmp_path: Path) -> None:
    """今天激活的目标**不该**出现在明天的会话里。"""
    store = _store(tmp_path)
    goal_id = store.goals(status=None)[0]["id"]
    store.activate(goal_id, reason="今天做这个", scope="session-A")

    assert [g["id"] for g in store.activated(scope="session-A")] == [goal_id]
    # ⚠️ 关键：另一个会话看不到它
    assert store.activated(scope="session-B") == []


def test_same_goal_can_be_activated_in_two_sessions(tmp_path: Path) -> None:
    """两个会话各自激活同一个目标 ⇒ 互不干扰。"""
    store = _store(tmp_path)
    goal_id = store.goals(status=None)[0]["id"]
    store.activate(goal_id, scope="session-A")
    store.activate(goal_id, scope="session-B")
    assert len(store.activated(scope="session-A")) == 1
    assert len(store.activated(scope="session-B")) == 1


def test_deactivate_only_affects_its_own_scope(tmp_path: Path) -> None:
    """取消激活只影响**本会话**的激活记录。"""
    store = _store(tmp_path)
    goal_id = store.goals(status=None)[0]["id"]
    store.activate(goal_id, scope="session-A")
    store.activate(goal_id, scope="session-B")
    store.deactivate(goal_id, scope="session-A")
    assert store.activated(scope="session-A") == []
    assert len(store.activated(scope="session-B")) == 1


def test_activation_does_not_change_status(tmp_path: Path) -> None:
    """激活**不改变**存续状态（长期有效 ≠ 当前激活）。"""
    store = _store(tmp_path)
    goal_id = store.goals(status=None)[0]["id"]
    before = store.goal(goal_id)["status"]
    store.activate(goal_id, scope="s1")
    store.deactivate(goal_id, scope="s1")
    assert store.goal(goal_id)["status"] == before


def test_injection_uses_the_session_scope(tmp_path: Path) -> None:
    """注入的「当前激活」段只含**本会话**激活的目标。"""
    store = _store(tmp_path)
    goal_id = store.goals(status=None)[0]["id"]
    store.activate(goal_id, scope="session-A")
    out_a = store.injection(scope="session-A")
    out_b = store.injection(scope="session-B")
    assert goal_id in out_a["activated_text"]
    assert goal_id not in out_b["activated_text"]
