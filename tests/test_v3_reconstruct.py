"""认知重构触发器（2026-12-08）。

锁住分工原则：**程序提供事实，模型决定方向**。

- 程序只给事实（张力、未消解张力、认知内容、聚集），**不排序不打分**
  ——讨论里明确："这些不是硬编码的触发词……而是供 Agent 自主判断的依据"
- 模型输出必须通过校验：缺 new_question / how_to_check 就不算合格的框架
- 没有张力时也要能跑（返回"不必重构"而不是报错）
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.reconstruct import (
    ask_model,
    gather_facts,
    validate_proposal,
)


def _mock_llm(payload: dict):
    def llm(prompt: str) -> tuple[str, dict]:
        assert "张力" in prompt, "提示词要带上事实"
        return json.dumps(payload, ensure_ascii=False), {"total_tokens": 50}
    return llm


def test_facts_are_facts_not_scores(tmp_path: Path) -> None:
    """程序提供事实：不给任何"优先级分数"。"""
    store = CognitionStore(tmp_path / "a.db")
    store.add_node(kind="framework", title="f", claim="承接不是均匀分布：存在价格敏感区间")
    store.add_node(kind="boundary", title="b", claim="用单一ETF盘中承接推断整体承接恢复会失效")
    store.add_node_relation(
        store._conn.execute("SELECT id FROM nodes LIMIT 1").fetchone()["id"],
        store._conn.execute("SELECT id FROM nodes LIMIT 1 OFFSET 1").fetchone()["id"],
        "compare", weight=0.2, note="x")

    facts = gather_facts(store)
    assert facts["compare_count"] >= 1, "程序给的比较候选要进材料"
    assert "priority" not in json.dumps(facts, ensure_ascii=False, default=str)
    assert "score" not in json.dumps(facts, ensure_ascii=False, default=str)


def test_no_tension_still_works(tmp_path: Path) -> None:
    """没有张力时也要能跑——返回事实，不是报错。"""
    store = CognitionStore(tmp_path / "a.db")
    facts = gather_facts(store)
    assert facts["compare_count"] == 0
    assert facts["clusters"] == []


def test_model_decides_and_output_is_validated(tmp_path: Path) -> None:
    """模型说值得重构，且给出了可检验的新问题 → 校验通过。"""
    store = CognitionStore(tmp_path / "a.db")
    good = {
        "should_reconstruct": True,
        "direction": "把承接看作价格敏感的需求曲线",
        "reason": "三条边界都在否定同一个前提",
        "borrowed_from": "经济学需求弹性",
        "new_question": "承接强度对价格的敏感度函数形状是什么？",
        "how_to_check": "用 pm/am 分段数据拟合 log-log 斜率",
    }
    p = ask_model(_mock_llm(good), gather_facts(store))
    assert p.should_reconstruct is True
    assert p.borrowed_from == "经济学需求弹性"
    assert validate_proposal(p) == [], "合格的框架不该有校验问题"


def test_framework_without_new_question_is_rejected(tmp_path: Path) -> None:
    """硬判据：框架必须推出**当前体系推不出的、可检验的新问题**。

    否则它只是听起来深刻的话——讨论里明确点名了这个风险。
    """
    store = CognitionStore(tmp_path / "a.db")
    hollow = {
        "should_reconstruct": True,
        "direction": "重新理解市场",
        "reason": "现有体系不够好",
        "borrowed_from": "物理学",
        "new_question": "",
        "how_to_check": "",
    }
    p = ask_model(_mock_llm(hollow), gather_facts(store))
    problems = validate_proposal(p)
    assert problems, "缺可检验新问题的框架应被拒"
    assert any("new_question" in x for x in problems)


def test_model_can_reject_reconstruction(tmp_path: Path) -> None:
    """模型可以判断"不必重构"——这是选择权在模型的体现。"""
    store = CognitionStore(tmp_path / "a.db")
    p = ask_model(_mock_llm({"should_reconstruct": False,
                              "reason": "张力只是边界清晰，没有体系级问题"}),
                  gather_facts(store))
    assert p.should_reconstruct is False
    assert validate_proposal(p) == []


def test_materials_include_all_four_sources(tmp_path: Path) -> None:
    """材料必须覆盖审阅列的四类，不只是张力。

    审阅批评：原实现只给张力，张力为 0 时模型只知道"有 N 条认知"，
    看不到任何实践经历——没有材料就不可能自主发现重构信号。
    """
    store = CognitionStore(tmp_path / "a.db")
    store.add_node(kind="observation", title="t", claim="承接集中在特定价位",
                   boundary="仅在放量条件下成立")
    facts = gather_facts(store)
    for key in ("experiences", "cognitions", "troubles", "compare"):
        assert key in facts, f"材料缺 {key}"
    # 认知要被放进材料里（而不是只给一个计数）
    assert facts["cognitions"], "现有认知必须进材料"
    assert facts["cognition_count"] >= 1
