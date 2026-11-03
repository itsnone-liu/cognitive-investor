"""认知层测试：版本、修订、撤回、问题与竞争解释、预期。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.cognition.store import CognitionStore


@pytest.fixture()
def cog(tmp_path: Path) -> CognitionStore:
    return CognitionStore(tmp_path / "c.db", tmp_path / "md")


def test_node_versioning_keeps_history(cog: CognitionStore) -> None:
    nid = cog.add_node(kind="mechanism", title="承接需要购买能力",
                       claim="第一版主张", boundary="仅主板")
    assert cog.nodes("active")[0]["version"] == 1

    v = cog.revise_node(nid, claim="第二版主张", rationale="样本外失效",
                        change_kind="boundary_revision", trigger="连续三次误判",
                        decision_impact="改为只在放量时入场")
    assert v == 2
    node = cog.nodes("active")[0]
    assert node["claim"] == "第二版主张"
    assert node["version"] == 2

    hist = cog.evolution()
    assert len(hist) == 2                     # 1 条新增 + 1 条修订
    assert hist[0]["change_kind"] == "boundary_revision"
    assert hist[0]["from_version"] == 1 and hist[0]["to_version"] == 2


def test_retire_and_supersede(cog: CognitionStore) -> None:
    old = cog.add_node(kind="boundary", title="旧边界", claim="A 永远成立")
    new = cog.add_node(kind="boundary", title="新边界", claim="A 仅在 B 下成立",
                       supersedes=old)
    statuses = {n["id"]: n["status"] for n in cog.nodes("active")} \
        | {r["id"]: r["status"] for r in cog.nodes("superseded")}
    assert statuses[old] == "superseded"
    assert statuses[new] == "active"
    assert cog.nodes("superseded")[0]["superseded_by"] == new


def test_retire_logs_withdrawal(cog: CognitionStore) -> None:
    nid = cog.add_node(kind="method", title="某方法", claim="做法 X")
    cog.retire_node(nid, "样本外持续失败")
    assert cog.nodes("active") == []
    assert cog.evolution()[0]["change_kind"] == "withdrawal"


def test_problem_and_competing_explanations(cog: CognitionStore) -> None:
    pid = cog.open_problem(title="为什么承接失效", statement="同一形态结果相反",
                           gap="无法区分承接与派发")
    x1 = cog.add_explanation(problem_id=pid, statement="解释一：量能代表承接",
                             distinguishing_predictions=["次日缩量下跌"],
                             falsifiers=["次日放量上涨"], action_diff="维持入场")
    x2 = cog.add_explanation(problem_id=pid, statement="解释二：量能代表派发",
                             distinguishing_predictions=["次日继续放量下跌"],
                             falsifiers=["次日缩量企稳"], action_diff="立即退出")
    assert len(cog.explanations(problem_id=pid)) == 2
    cog.set_explanation_status(x2, "adopted", verdict="连续 5 例支持")
    assert cog.explanations(problem_id=pid, status="adopted")[0]["id"] == x2
    cog.close_problem(pid, "旧框架依然合适，只补一个适用条件", status="resolved")
    assert cog.problems(status="resolved")[0]["resolution"].startswith("旧框架依然合适")


def test_predictions_due_and_check(cog: CognitionStore) -> None:
    pid = cog.add_prediction(statement="上证一周内跌破 3600", check_date="2026-11-07",
                             criteria="收盘价 < 3600")
    assert cog.due_predictions("2026-11-06") == []
    assert len(cog.due_predictions("2026-11-07")) == 1
    cog.check_prediction(pid, "未跌破，最低 3612", status="refuted")
    assert cog.due_predictions("2026-11-08") == []


def test_decision_seal_is_deterministic(cog: CognitionStore) -> None:
    a = cog.record_decision(trade_date="2026-11-03", kind="daily", thesis="理由",
                            chosen="空仓", falsifier="放量突破", decision_id="d1")
    first = cog.conn.execute("SELECT sealed_hash FROM decisions WHERE id=?", (a,)).fetchone()[0]
    cog.record_decision(trade_date="2026-11-03", kind="daily", thesis="理由",
                        chosen="空仓", falsifier="放量突破", decision_id="d1")
    second = cog.conn.execute("SELECT sealed_hash FROM decisions WHERE id=?", (a,)).fetchone()[0]
    assert first == second and len(first) == 64


def test_markdown_projection(cog: CognitionStore, tmp_path: Path) -> None:
    cog.add_node(kind="framework", title="宏观资金", claim="看资金约束")
    pid = cog.open_problem(title="测试问题", statement="测试陈述")
    cog.add_explanation(problem_id=pid, statement="候选解释")
    md = tmp_path / "md"
    assert "宏观资金" in (md / "COGNITIVE_FRAMEWORK.md").read_text(encoding="utf-8")
    text = (md / "ACTIVE_PROBLEMS.md").read_text(encoding="utf-8")
    assert "测试问题" in text and "候选解释" in text