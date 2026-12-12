"""目标激活的生命周期（R2-1）。

用户 2026-12-12 的表：

| 情况 | 激活状态处理 |
|---|---|
| 继续当前 Session | 保留 |
| 同一个 Run 切换 Session | 按 Alpha 的交接决定延续 |
| Run 暂时休眠 | 保存，恢复时按需重新激活 |
| Run 完成 | 释放 |
| 开启独立的新 Run | 默认空工作集 |
| 异常退出 | 保留可恢复状态，不污染其他活动 |

⇒ 作用域是 **Run**（跨 Session 稳定），不是 Session。
"""
from __future__ import annotations

import pytest

from ci.v3.goals import GoalStore

ROOT_GOAL = {
    "id": "improve_long_term_net_return",
    "metric": "net_NAV_CAGR",
    "desired_state": "x",
    "why_contributes": "w",
    "falsifier_or_retire": "f",
}


@pytest.fixture
def store(tmp_path):
    s = GoalStore(tmp_path / "goals.db", root_goal=ROOT_GOAL)
    yield s
    s.close()


def _propose(store, title="t"):
    return store.propose(
        title=title, desired_state="d", why_contributes="w",
        cognition_refs=[], falsifier_or_retire="f",
        evidence_basis="model_knowledge", evidence_note="n",
    )


def test_activation_survives_session_switch(store) -> None:
    """同一个 Run 换 Session ⇒ 激活**延续**（scope 是 Run）。"""
    gid = _propose(store)
    store.activate(gid, reason="r", scope="run_001")
    # 换了一个 Session，但 scope 还是同一个 Run
    got = store.activated(scope="run_001")
    assert [g["id"] for g in got] == [gid]


def test_new_run_has_empty_workset(store) -> None:
    """开启独立的新 Run ⇒ 默认空工作集。"""
    gid = _propose(store)
    store.activate(gid, reason="r", scope="run_001")
    assert store.activated(scope="run_002") == []


def test_run_completion_releases(store) -> None:
    """Run 完成 ⇒ 释放激活（但**存续状态不变**）。"""
    gid = _propose(store)
    store.activate(gid, reason="r", scope="run_001")
    store.deactivate(gid, reason="done", scope="run_001")
    assert store.activated(scope="run_001") == []
    assert store.goal(gid)["status"] == "proposed"
