"""认知重构的产出通路（2026-12-08）。

关键断言：
- 重构产出的 `framework` **默认只能是 candidate**——它是"一个可能很有价值的新视角"，
  不是"已确立的认知"（讨论里那条区分的直接落实）
- claim 里必须带上"借自哪里"（可追溯）与"推出什么新问题"
- boundary 里必须有检验方式——不能只是听起来深刻
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.framework import framework_claim, persist_framework
from ci.v3.reconstruct import ReconstructionProposal


def _proposal(**kw) -> ReconstructionProposal:
    base = dict(
        should_reconstruct=True,
        direction="把承接看作价格敏感的需求曲线，而非均匀流动性",
        reason="三条边界都在否定同一个'均匀承接'前提",
        borrowed_from="经济学中的需求弹性",
        new_question="承接强度对价格的敏感度函数形状是什么？",
        how_to_check="用 pm/am 分段数据拟合 log(承接) 对 log(价格) 的斜率",
    )
    base.update(kw)
    return ReconstructionProposal(**base)


def test_framework_is_candidate_not_active(tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    r = persist_framework(store, _proposal())
    assert r["status"] == "candidate", "重构产出的框架不该是已确立的认知"
    node = store.node(r["id"])
    assert node["kind"] == "framework"
    assert node["status"] == "candidate"


def test_claim_records_source_and_new_question() -> None:
    claim = framework_claim(_proposal())
    assert "需求弹性" in claim, "要写清借自哪里（可追溯）"
    assert "敏感度函数形状" in claim, "要写清推出了什么新问题"


def test_missing_new_question_is_rejected(tmp_path: Path) -> None:
    """没有可检验新问题的"框架"不是框架——不能入库。"""
    store = CognitionStore(tmp_path / "a.db")
    r = persist_framework(store, _proposal(new_question=""))
    assert r["action"] == "rejected", "没有新问题的框架要拒收"
    assert r["reason"] == "no_new_question"


def test_missing_how_to_check_is_rejected(tmp_path: Path) -> None:
    """没有检验方式的框架只是听起来深刻。"""
    store = CognitionStore(tmp_path / "a.db")
    r = persist_framework(store, _proposal(how_to_check=""))
    assert r["action"] == "rejected", "没有检验方式的框架要拒收"
