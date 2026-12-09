"""候选认知框架的验证生命周期（2026-12-09，审阅意见）。

覆盖审阅那张表里的每一项：
- 原始问题 / 原有认识 / 新的认识 / 理论来源 / 增量推论 / 验证记录 / 当前边界 / 演化历史
- **系统 A 发现 → 系统 B 决定 → 系统 A 更新** 的分工
- **系统 A 不自动制造研究任务**（candidate → validating 必须由 B 显式决定）
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.verification import (
    B_DECISIONS,
    framework_record,
    origin_of,
    persist_verifiable_framework,
    record_b_decision,
    record_verification_outcome,
)


@pytest.fixture()
def store(tmp_path: Path) -> CognitionStore:
    return CognitionStore(tmp_path / "cognition.db")


PROPOSAL = {
    "should_reconstruct": True,
    "trouble": "回落放量是承接还是派发？现有框架给不出可检验的区分标准",
    "reason": "原来的四层资金体系把'吸筹/出逃'当先验互斥标签",
    "direction": "不再猜意图，而是把信号理解为对四类状态变量的约束",
    "borrowed_from": "微观结构里的订单流不平衡",
    "new_question": "承接强度对价格的敏感度函数形状是什么？",
    "how_to_check": "用 pm/am 分段数据拟合斜率并检验残差的自相关",
    "boundary": "只在日频、资金流可测的品种上成立",
}


def test_framework_record_captures_all_eight_fields() -> None:
    rec = framework_record(PROPOSAL)
    for key in ("original_problem", "prior_understanding", "new_understanding",
                "theory_source", "incremental_inference", "how_to_check",
                "boundary", "history"):
        assert key in rec, f"缺少字段 {key}"
    assert rec["original_problem"].startswith("回落放量")
    assert rec["theory_source"] == "微观结构里的订单流不平衡"
    assert rec["incremental_inference"].startswith("承接强度")


def test_origin_is_not_hardcoded_to_analogy() -> None:
    """框架不等于类比——这是 2026-12-07 已推翻的错误对应。"""
    # 借了别的领域的结构 ⇒ analogy
    assert origin_of(PROPOSAL) == "analogy"
    # 没借 ⇒ induction（哪怕产出的是 framework）
    no_borrow = {**PROPOSAL, "borrowed_from": ""}
    assert origin_of(no_borrow) == "induction"
    # 模型显式声明 ⇒ 照它的（即使声明为 induction）
    assert origin_of({**PROPOSAL, "origin": "induction"}) == "induction"
    # 声明了非法值 ⇒ 退回推断，不写脏值
    assert origin_of({**PROPOSAL, "origin": "bogus"}) == "analogy"


def test_persist_records_full_archive_and_stays_candidate(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    assert saved["action"] == "inserted"
    nid = saved["id"]

    arch = store.load_verification(nid)
    assert arch is not None, "必须留下验证档案"
    assert arch["state"] == "candidate"
    assert arch["original_problem"].startswith("回落放量")
    assert arch["theory_source"] == "微观结构里的订单流不平衡"
    assert arch["how_to_check"].startswith("用 pm/am")
    assert arch["origin"] == "analogy"
    assert arch["decisions"] == []

    node = store.node(nid)
    assert node["status"] == "candidate", "重构产出只能是 candidate"


def test_persist_rejects_incomplete_proposals(store: CognitionStore) -> None:
    for missing, reason in (("direction", "no_direction"),
                            ("new_question", "no_new_question"),
                            ("how_to_check", "no_how_to_check")):
        bad = {k: v for k, v in PROPOSAL.items() if k != missing}
        res = persist_verifiable_framework(store, bad)
        assert res["action"] == "rejected", f"缺 {missing} 应该被拒"
        assert res["reason"] == reason


def test_system_a_does_not_automatically_start_validation(store: CognitionStore) -> None:
    """系统 A 发现之后**不进 validating**——那是 B 的决定。

    审阅："我不建议为每一条 candidate 自动设置一个必须完成的验证任务。
    这又会产生大量低价值研究任务。"
    """
    saved = persist_verifiable_framework(store, PROPOSAL)
    arch = store.load_verification(saved["id"])
    assert arch["state"] == "candidate"
    assert arch["decisions"] == [], "没有任何决定发生"


def test_b_decision_research_moves_to_validating(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    res = record_b_decision(store, saved["id"], "research", reason="潜在增量足够大")
    assert res["action"] == "decided"
    assert res["state"] == "validating"

    arch = store.load_verification(saved["id"])
    assert arch["state"] == "validating"
    assert len(arch["decisions"]) == 1
    assert arch["decisions"][0]["by"] == "system_b"
    assert arch["decisions"][0]["decision"] == "research"


def test_b_can_defer_or_abandon(store: CognitionStore) -> None:
    for decision, state in (("defer", "deferred"), ("abandon", "abandoned")):
        saved = persist_verifiable_framework(store, PROPOSAL)
        res = record_b_decision(store, saved["id"], decision, reason="现在不值得")
        assert res["state"] == state
        # 暂缓/放弃之后**不能**直接记验证结论
        out = record_verification_outcome(store, saved["id"], "supported")
        assert out["action"] == "rejected"
        assert "validating" in out["reason"]


def test_unknown_b_decision_is_rejected(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    res = record_b_decision(store, saved["id"], "whatever")
    assert res["action"] == "rejected"
    assert set(B_DECISIONS) == {"research", "defer", "abandon"}


def test_outcome_supported_activates_the_node(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    record_b_decision(store, saved["id"], "research")
    res = record_verification_outcome(store, saved["id"], "supported",
                                      evidence="pm/am 分段拟合斜率显著", finding="成立")
    assert res["action"] == "updated"
    assert res["status"] == "active"
    assert store.node(saved["id"])["status"] == "active"

    arch = store.load_verification(saved["id"])
    assert arch["state"] == "supported"
    assert "成立" in arch["history"], "演化历史必须记下来"
    assert arch["decisions"][-1]["by"] == "system_a"


def test_outcome_refuted_retires_the_node(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    record_b_decision(store, saved["id"], "research")
    res = record_verification_outcome(store, saved["id"], "refuted",
                                      evidence="残差自相关显著 ⇒ 假设不成立")
    assert res["status"] == "retired"
    assert store.node(saved["id"])["status"] == "retired"


def test_outcome_revised_creates_a_new_version_and_keeps_the_old(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    old_id = saved["id"]
    record_b_decision(store, old_id, "research")
    res = record_verification_outcome(store, old_id, "revised",
                                      finding="只在资金流可测的品种上成立")
    assert res["action"] == "updated"
    new_id = res["revised_to"]
    assert new_id != old_id
    # 旧版本不丢，只是 superseded
    assert store.node(old_id)["status"] == "superseded"
    assert store.node(new_id)["revision"] == 2
    # 修订版仍然是 candidate——要靠新证据才能升 active
    assert store.node(new_id)["status"] == "candidate"


def test_outcome_requires_validating_first(store: CognitionStore) -> None:
    saved = persist_verifiable_framework(store, PROPOSAL)
    res = record_verification_outcome(store, saved["id"], "supported")
    assert res["action"] == "rejected"


def test_verifications_lists_candidates_for_system_b(store: CognitionStore) -> None:
    """系统 B 需要一个接口来"判断哪条值得研究"。"""
    a = persist_verifiable_framework(store, PROPOSAL)["id"]
    b = persist_verifiable_framework(store, {**PROPOSAL, "direction": "另一个方向"})["id"]
    cands = store.verifications(state="candidate")
    ids = {c["node_id"] for c in cands}
    assert a in ids and b in ids
    # B 决定了一个之后，它就不再是 candidate 了
    record_b_decision(store, a, "research")
    ids2 = {c["node_id"] for c in store.verifications(state="candidate")}
    assert a not in ids2
    assert b in ids2
