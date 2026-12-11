"""账本卫生：测试残留**不能**落进真实的目标库。

## 为什么要有这条

2026-12-11 发现处暑的 `~/.dsh-v3/data/goals.db` 里有 3 个测试残留目标
（`desired_state=x` / `why_contributes=y` / `falsifier=z`）——
来源是**手工跑 `goal_cli propose` 验证新功能**时忘了指向临时库。

它们混进了真实的目标库，看起来像"Alpha 自己提出的探索性方向"，
但其实是占位值 ⇒ 会污染目标体系，也会被注入到上下文里。

⇒ 这条测试守住两件事：
1. 识别测试残留的能力本身可用（`is_test_artifact`）。
2. 真实库里**没有**测试残留。

第 2 条要能在 CI/别的机器上跑（那里可能没有真实库），
所以库不存在时**跳过**而不是失败。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ci.v3.goals import GoalStore
from scripts.v3_ledger_consolidate import is_test_artifact

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}

PLACEHOLDER_GOALS = [
    {"id": "gl_a", "desired_state": "x", "why_contributes": "y", "falsifier_or_retire": "z"},
    {"id": "gl_b", "desired_state": "", "why_contributes": "", "falsifier_or_retire": ""},
]


@pytest.mark.parametrize("goal", PLACEHOLDER_GOALS)
def test_placeholder_goals_recognised_as_artifacts(goal: dict) -> None:
    """占位值特征的目标被识别为测试残留。"""
    assert is_test_artifact(goal) is True


def test_real_goals_not_mistaken_for_artifacts() -> None:
    """真实研究目标**不能**被误判成测试残留。

    这一条很重要：误判会让清理脚本删掉真的目标。
    """
    real = {
        "id": "gl_real",
        "desired_state": "得到一个可量化的尾盘异常放量过滤阈值",
        "why_contributes": "修复该指标有效性的前提",
        "falsifier_or_retire": "若样本不足则退役",
    }
    assert is_test_artifact(real) is False

    # 只有一个字段是占位值 ⇒ 也不该判为残留（真实目标可能有一处简写）
    mostly_real = dict(real, desired_state="x")
    assert is_test_artifact(mostly_real) is False


def test_real_ledger_has_no_test_artifacts() -> None:
    """真实目标库里没有测试残留。"""
    db = Path.home() / ".dsh-v3/data/goals.db"
    if not db.exists():
        pytest.skip("本机没有真实目标库（别的机器上跳过）")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM goals")]
    conn.close()
    bad = [r["id"] for r in rows if is_test_artifact(r)]
    assert not bad, f"真实目标库里有测试残留：{bad}"


def test_goal_store_writes_only_where_told(tmp_path: Path) -> None:
    """目标存储写到**指定的**库，不写别处。

    这是"手工跑 CLI 时指向临时库"能成立的前提。
    """
    gs = GoalStore(tmp_path / "g.db", root_goal=ROOT)
    gid = gs.propose(title="T", desired_state="ds", why_contributes="wc",
                     cognition_refs=["nd_1"], falsifier_or_retire="fr")
    assert gs.goal(gid) is not None
    # 库里只有这一条目标
    assert len(gs.goals(status=None, limit=100)) == 1
