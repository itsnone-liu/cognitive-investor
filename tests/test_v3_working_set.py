"""工作集组装测试：分层预算、必要状态不截断、A/B 各自截断、留痕。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goals import GoalStore
from ci.v3.working_set import WorkingSetBuilder

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def parts(tmp_path: Path):
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "b.db", root_goal=ROOT)
    for i in range(20):
        cog.add_node(kind="observation", title=f"承接观察 {i}",
                     claim="日内承接结构性差异" * 8, boundary="同日内比较")
    return cog, goals


def test_fixed_state_is_never_truncated(parts) -> None:
    cog, goals = parts
    fixed = "## 账户\n现金 407550｜持仓 4 只｜数据截止 2026-12-04（资金面 12-03）"
    ws = WorkingSetBuilder(cog, goals, recall_budget=300, goal_budget=300).build(
        situation="承接 差异", project="cognitive-investor", fixed_state=fixed)
    assert fixed in ws.text                       # 必要状态完整保留
    assert "不可逾越的规则" in ws.text


def test_sections_budgeted_independently(parts) -> None:
    cog, goals = parts
    goals.propose(title="识别卖压代理", desired_state="能提前识别",
                  why_contributes="减少回撤", cognition_refs=["nd_x"],
                  falsifier_or_retire="三季无增量", activate=True)
    ws = WorkingSetBuilder(cog, goals, recall_budget=200, goal_budget=600).build(
        situation="承接 差异 结构性", project="cognitive-investor")
    assert ws.sections["cognition"]["used_tokens"] <= 200
    assert ws.sections["goals"]["used_tokens"] <= 600
    assert ws.sections["goals"]["goals_shown"] == 1


def test_no_relevant_memory_does_not_fill_context(parts) -> None:
    cog, goals = parts
    ws = WorkingSetBuilder(cog, goals).build(situation="量子色动力学", project="x")
    assert ws.sections["cognition"]["items"] == 0
    assert "不为填满上下文而注入" in ws.sections["cognition"]["note"]


def test_recall_traceable_and_markable(parts) -> None:
    cog, goals = parts
    ws = WorkingSetBuilder(cog, goals).build(situation="承接 结构性", project="cognitive-investor")
    assert ws.recall_log_id
    builder = WorkingSetBuilder(cog, goals)
    builder.mark_used(ws, used_by="decision:d_42", outcome="prediction_hit")
    row = cog._conn.execute("SELECT * FROM recall_log WHERE id=?", (ws.recall_log_id,)).fetchone()
    assert row["used_by"] == "decision:d_42" and row["outcome"] == "prediction_hit"


def test_works_without_goals_system(parts) -> None:
    cog, _ = parts
    ws = WorkingSetBuilder(cog, None).build(situation="承接", project="")
    assert "goals" not in ws.sections          # A 可脱离 B 使用（方案 §8.4）


def test_totals_reported(parts) -> None:
    cog, goals = parts
    ws = WorkingSetBuilder(cog, goals).build(situation="承接 差异", project="cognitive-investor")
    assert ws.used_tokens > 0 and ws.as_dict()["chars"] == len(ws.text)