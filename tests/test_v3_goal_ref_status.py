"""B05：认知引用必须验状态，不只验存在（2026-12-07）。

原问题：`GoalStore.ref_validator` 只回答"这个认知 id 存在吗"，
于是目标可以引用 candidate（候选）认知——拿没确立的判断当已确立用，
目标建在沙上。

修法：`ref_status` 校验器返回该认知的 status，
GoalStore 只接受 `allowed_ref_statuses`（默认只允许 active）。

注意：candidate 认知**不是废的**——它仍在候选池里（learn 层会把它升 active），
只是不能用来支撑**新目标**。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goals import GoalError, GoalStore
from ci.v3.runtime import Runtime

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def env(tmp_path: Path):
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    goals.ref_validator = lambda rid: cog.node(rid) is not None
    goals.ref_status = lambda rid: (cog.node(rid) or {}).get("status")
    return cog, goals


def _propose(goals: GoalStore, refs, **kw) -> str:
    return goals.propose(
        title=kw.pop("title", "目标"), desired_state="x",
        why_contributes="y", cognition_refs=refs,
        falsifier_or_retire="z", activate=True, **kw)


def test_active_ref_accepted(env) -> None:
    cog, goals = env
    nid = cog.add_node(kind="observation", title="t", claim="c")
    gid = _propose(goals, [nid])
    assert goals.goal(gid)["status"] == "active"


def test_candidate_ref_rejected_for_action(env) -> None:
    """**据以行动**时，候选认知不能支撑——B05 的核心。

    审阅意见的区分：
      ✗ 不允许因为存在一个候选假设，就把它当作已经成立的认识采取行动
    """
    cog, goals = env
    nid = cog.add_node(kind="observation", title="t", claim="c", status="candidate")
    with pytest.raises(GoalError) as exc:
        _propose(goals, [nid], purpose="act")
    assert "未确立" in str(exc.value)
    assert "candidate" in str(exc.value)


def test_candidate_ref_allowed_for_investigation(env) -> None:
    """**研究/验证**时，候选认知可以支撑目标——审阅意见的另一半。

    ✓ 允许：因为存在尚未验证的假设，所以建立研究目标去验证它。
    很多有价值的研究恰恰是为了验证一个尚未成立的假设。
    """
    cog, goals = env
    nid = cog.add_node(kind="observation", title="t", claim="c", status="candidate")
    gid = _propose(goals, [nid], purpose="investigate")
    assert goals.goal(gid)["status"] == "active"


def test_candidate_ref_allowed_by_default(env) -> None:
    """默认就是 investigate——建目标本身就是在研究。"""
    cog, goals = env
    nid = cog.add_node(kind="observation", title="t", claim="c", status="candidate")
    gid = _propose(goals, [nid])
    assert goals.goal(gid)["status"] == "active"


def test_superseded_ref_rejected(env) -> None:
    cog, goals = env
    nid = cog.add_node(kind="observation", title="t", claim="c", status="superseded")
    with pytest.raises(GoalError):
        _propose(goals, [nid])


def test_retired_ref_rejected(env) -> None:
    cog, goals = env
    nid = cog.add_node(kind="observation", title="t", claim="c", status="retired")
    with pytest.raises(GoalError):
        _propose(goals, [nid])


def test_mixed_refs_reports_the_bad_ones(env) -> None:
    cog, goals = env
    good = cog.add_node(kind="observation", title="t", claim="c")
    bad = cog.add_node(kind="observation", title="t", claim="c", status="candidate")
    with pytest.raises(GoalError) as exc:
        _propose(goals, [good, bad], purpose="act")
    message = str(exc.value)
    assert bad in message, "应指出是哪条引用有问题"
    assert "candidate" in message


def test_allowed_statuses_configurable(env) -> None:
    """允许引用哪些状态是**配置**决定，不是硬编码。

    默认 investigate 允许 active+candidate；act 只允许 active。
    """
    cog, goals = env
    goals.allowed_ref_statuses = ("active", "candidate")
    nid = cog.add_node(kind="observation", title="t", claim="c", status="candidate")
    gid = _propose(goals, [nid], purpose="investigate")
    assert goals.goal(gid)["status"] == "active"


def test_runtime_wires_the_status_validator(tmp_path: Path) -> None:
    """Runtime 必须自动接上 ref_status——否则 B05 在真实路径上不生效。"""
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    Runtime(cognition=cog, goals=goals, llm=lambda p: ("{}", {}), tools=[])
    assert goals.ref_status is not None
    nid = cog.add_node(kind="observation", title="t", claim="c", status="candidate")
    # 状态校验器接上了：act 用途下 candidate 会被拒
    with pytest.raises(GoalError):
        _propose(goals, [nid], purpose="act")
