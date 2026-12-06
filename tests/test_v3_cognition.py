"""A 存储层测试：无存储上限、有召回预算、三路径召回、修订不丢旧版、留痕分段。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore, bigrams, estimate_tokens, jaccard


@pytest.fixture()
def store(tmp_path: Path) -> CognitionStore:
    return CognitionStore(tmp_path / "cog.db")


def test_storage_has_no_char_cap(store: CognitionStore) -> None:
    """存储侧不设上限：灌很多条也不报错、不拒写（上限在召回转）。"""
    for i in range(300):
        store.add_episode(source="test", kind="note",
                          summary=f"经历 {i}：" + "很长的内容" * 50)
    assert store.episode_count() == 300
    assert store.stats()["episodes"] == 300


def test_recall_respects_budget(store: CognitionStore) -> None:
    for i in range(40):
        store.add_node(kind="method", title=f"方法 {i}",
                       claim="关于承接与量能的关系" * 12)
    out = store.recall("承接 量能 关系", budget_tokens=200)
    assert out["used_tokens"] <= 200
    assert out["truncated"] is True          # 有候选因预算被丢弃 → 明确标记
    assert len(out["items"]) >= 1


def test_recall_returns_empty_when_nothing_matches(store: CognitionStore) -> None:
    store.add_node(kind="method", title="完全无关", claim="天气与心情")
    out = store.recall("量子色动力学", budget_tokens=1000)
    kinds = [i["kind"] for i in out["items"]]
    assert "node" not in kinds            # 不为了填满预算而注入无关内容


def test_three_paths(store: CognitionStore) -> None:
    n1 = store.add_node(kind="observation", title="承接倒挂",
                        claim="权重ETF 与创业板ETF 承接背离")
    n2 = store.add_node(kind="boundary", title="吸筹不可识别",
                        claim="筹码观测不足以判定吸筹", parent_id=n1)
    store.add_edge(n1, n2, "depends")
    store.add_episode(source="ci", kind="decision", at="2026-12-01T08:10:00",
                      summary="盘前空仓：承接倒挂且量能不足", project="cognitive-investor")
    store.open_problem(question="承接倒挂能否作为卖出条件？")

    out = store.recall("承接 倒挂 量能", budget_tokens=3000, project="cognitive-investor")
    kinds = {i["kind"] for i in out["items"]}
    ids = {i["id"] for i in out["items"]}
    assert "node" in kinds                # 路径1 情境相似
    assert any(i["kind"] == "problem" for i in out["items"])   # 路径2 未结问题
    assert n2 in ids or n1 in ids         # 路径3 结构邻居（父子可达）


def test_neighbors_two_hops(store: CognitionStore) -> None:
    a = store.add_node(kind="concept", title="A", claim="a")
    b = store.add_node(kind="concept", title="B", claim="b")
    c = store.add_node(kind="concept", title="C", claim="c")
    store.add_edge(a, b, "analogous")
    store.add_edge(b, c, "depends")
    one = {n["id"] for n in store.neighbors(a, depth=1)}
    two = {n["id"] for n in store.neighbors(a, depth=2)}
    assert one == {b} and two == {b, c}


def test_revise_keeps_old_version(store: CognitionStore) -> None:
    nid = store.add_node(kind="method", title="仓位分层", claim="P3 五层",
                         boundary="趋势完好时")
    new = store.revise_node(nid, claim="P3 四层（合并震荡与回调）",
                            reason="五层在小样本下无法区分")
    old = store.node(nid)
    cur = store.node(new)
    assert old["status"] == "superseded" and cur["revision"] == 2
    assert cur["derived_from"] == nid
    assert store.search_nodes("仓位分层")[0].payload["revision"] == 2
    assert "五层" in old["claim"]          # 旧版本不丢


def test_retire_and_problems(store: CognitionStore) -> None:
    nid = store.add_node(kind="boundary", title="吸筹信号", claim="可识别吸筹")
    store.retire_node(nid, reason="两次反例：份额变化≠买入者身份")
    assert store.node(nid)["status"] == "retired"
    assert store.stats()["open_problems"] == 0

    pid = store.open_problem(question="份额变化能否推断买家？")
    assert store.problems()[0]["id"] == pid


def test_recall_logs_injection_vs_use_separately(store: CognitionStore) -> None:
    store.add_node(kind="method", title="三层过滤", claim="回落放量方向判断")
    out = store.recall("回落 放量", budget_tokens=800)
    assert out["log_id"]
    store.mark_used(out["log_id"], used_by="decision:d_1", outcome="prediction_hit")
    row = store._conn.execute("SELECT * FROM recall_log WHERE id=?", (out["log_id"],)).fetchone()
    assert row["used_by"] == "decision:d_1" and row["outcome"] == "prediction_hit"


def test_search_tolerates_special_chars(store: CognitionStore) -> None:
    store.add_node(kind="fact", title="A50 夜盘", claim="低开幅度以 A50 为锚")
    for q in ['A50 "', "(", "OR", "A50 AND", "%"]:
        store.recall(q, budget_tokens=200)      # 不抛异常即可


def test_bigrams_and_estimates() -> None:
    assert jaccard(bigrams("承接倒挂"), bigrams("承接 倒挂")) > 0.5
    assert estimate_tokens("中文" * 100) == 100