"""P2 目标四维分离的核查：存续状态 / 激活状态 / 演化版本 / 执行进度。

发现并锁住：activated() 只按 scope 查激活记录，不约束存续状态 ——
一个已被退役或已达成（achieved）的目标，如果之前被激活过，会继续留在
当前工作集并被注入（「退役了还在当前关注」）。修法：工作集排除
retired / achieved（blocked / suspended 仍可被激活——那表示"这次要看它"）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.v3.goals import GoalStore  # noqa: E402


def _store(tmp_path: Path) -> GoalStore:
    s = GoalStore(tmp_path / "goals.db", root_goal={
        "id": "improve_long_term_net_return", "metric": "net_NAV_CAGR"})
    return s


def _mk(s, title="方向一"):
    return s.propose(title=title, desired_state="d", why_contributes="w",
                     cognition_refs=[], falsifier_or_retire="f",
                     evidence_basis="model_knowledge", evidence_note="n")


def test_retired_goal_drops_out_of_activated_workset(tmp_path):
    s = _store(tmp_path)
    g = _mk(s)
    s.activate(g, scope="run_1", reason="focus")
    assert [x["id"] for x in s.activated(scope="run_1")] == [g]
    s.set_status(g, "retired", reason="done")
    assert s.activated(scope="run_1") == [], "退役目标不该留在当前工作集"
    out = s.injection(scope="run_1", budget_tokens=1500, max_goals=6)
    assert out["activated_shown"] == 0
    assert "退役" not in out["activated_text"].split("\n")[1] if len(out["activated_text"].split("\n")) > 1 else True


def test_achieved_goal_drops_out_of_activated_workset(tmp_path):
    s = _store(tmp_path)
    g = _mk(s)
    s.activate(g, scope="run_1")
    s.set_status(g, "achieved", reason="达成")
    assert s.activated(scope="run_1") == []


def test_blocked_goal_can_still_be_activated(tmp_path):
    """blocked/suspended 的激活是合法的：「这次要看它」不等于重新标记为长期有效。"""
    s = _store(tmp_path)
    g = _mk(s)
    s.set_status(g, "blocked", reason="等数据")
    s.activate(g, scope="run_1", reason="这次看看阻塞点")
    assert [x["id"] for x in s.activated(scope="run_1")] == [g]
    # 激活不改变存续状态
    assert s.goal(g)["status"] == "blocked"


def test_activation_does_not_survive_into_new_run_scope(tmp_path):
    s = _store(tmp_path)
    g = _mk(s)
    s.activate(g, scope="run_1")
    assert s.activated(scope="run_2") == []
    assert [x["id"] for x in s.activated(scope="run_1")] == [g]


def test_revision_preserves_history_and_sets_revision(tmp_path):
    s = _store(tmp_path)
    g = _mk(s)
    r1 = s.goal(g)["revision"]
    s.revise(g, title="方向一（修订）", reason="新证据")
    r2 = s.goal(g)["revision"]
    assert r2 == r1 + 1
    ev = [e for e in s.events(g) if e["action"] == "revise"]
    assert ev, "修订必须留事件"
