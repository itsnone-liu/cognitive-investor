"""学习回路测试：种子选择、证据闸门、允许"什么都没学到"、不写操作规则。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.learn import learn, select_seeds


@pytest.fixture()
def store(tmp_path: Path) -> CognitionStore:
    st = CognitionStore(tmp_path / "a.db")
    st.add_episode(source="ci", kind="prediction", at="2026-12-01T08:20:00",
                   summary="[预测 2026-12-02] 创业板收复 2444｜判据：收盘价>2444｜结果：refuted / 未收复")
    st.add_episode(source="ci", kind="reflection", at="2026-12-04T18:33:00",
                   summary="[反思 2026-12-04 contradiction] 我之前说承接恢复不实：510300 是 1.40x，159915 不是")
    st.add_episode(source="ci", kind="run_error", at="2026-11-30T11:33:00",
                   summary="[noon 失败] 2026-11-30：all_targets_failed")
    st.add_episode(source="ci", kind="run_error", at="2026-11-11T08:10:00",
                   summary="[pre_market 失败] 2026-11-11：PermissionError audit jsonl")
    st.add_episode(source="ci", kind="decision", at="2026-12-03T08:10:00",
                   summary="[决策 2026-12-03 hold_cash] 空仓｜理由：乘数=0")
    return st


def _llm_returning(payload: dict, tokens: int = 500):
    calls = []

    def call(prompt: str):
        calls.append(prompt)
        return json.dumps(payload, ensure_ascii=False), {"total_tokens": tokens}
    call.calls = calls          # type: ignore[attr-defined]
    return call


def test_selects_seeds_from_evidence_not_wishlist(store: CognitionStore) -> None:
    seeds = select_seeds(store, limit=6)
    kinds = {s.kind for s in seeds}
    assert "refuted_prediction" in kinds
    assert "contradiction" in kinds
    assert "repeated_failure" in kinds          # 两条失败才成种子
    assert all(s.episode_ids for s in seeds)    # 每个种子都指回真实经历


def test_learn_writes_candidate_with_evidence(store: CognitionStore) -> None:
    payload = {"learned": True, "kind": "observation", "title": "ETF 承接不可外推",
               "claim": "权重ETF 承接恢复不能外推到创业板ETF，两者可背离",
               "boundary": "仅在同一交易日的日内承接比较中成立",
               "counterexamples": "若同日两者 pm/am 比值差 <10% 则本判断不成立",
               "action_implication": "单看 510300 不得推断 159915",
               "evidence_quotes": ["510300 是 1.40x，159915 不是"], "confidence": 0.6,
               "open_question": "两者背离能否作为卖出条件？"}
    llm = _llm_returning(payload)
    rep = learn(store, llm, limit=3)
    assert rep.learned >= 1
    node = store.node(rep.node_ids[0])
    assert node["status"] == "candidate"        # 单条证据不升 active
    assert node["boundary"] and node["counterexamples"]
    assert node["derived_from"]
    # 2026-12-07 修审阅 #4：引用逐条核验。本轮选中的种子是 prediction
    # （refuted_prediction 优先级高于 contradiction），而 quote 出自 reflection
    # episode——不在该 span 里 ⇒ 不记（记了就是假引用）。
    assert rep.unverified_quotes >= 1, "未核验的引用要计数"
    assert not store.evidence_for(node["id"]), "未核验的引用不该入库"
    assert rep.problems                          # 开放问题被登记


def test_missing_boundary_is_rejected(store: CognitionStore) -> None:
    payload = {"learned": True, "kind": "mechanism", "title": "x", "claim": "一句判断",
               "boundary": "", "counterexamples": "有反例", "confidence": 0.9}
    rep = learn(store, _llm_returning(payload), limit=2)
    assert rep.learned == 0 and rep.insufficient >= 1


def test_missing_counterexample_is_rejected(store: CognitionStore) -> None:
    payload = {"learned": True, "kind": "method", "title": "y", "claim": "判断",
               "boundary": "有条件", "counterexamples": "", "confidence": 0.4}
    rep = learn(store, _llm_returning(payload), limit=2)
    assert rep.learned == 0 and rep.insufficient >= 1


def test_nothing_learned_is_legitimate(store: CognitionStore) -> None:
    rep = learn(store, _llm_returning({"learned": False, "why": "只有一条弱证据"}), limit=2)
    assert rep.nothing >= 1 and rep.learned == 0 and rep.failed == 0


def test_llm_failure_does_not_abort_round(store: CognitionStore) -> None:
    def boom(prompt: str):
        raise RuntimeError("provider down")
    rep = learn(store, boom, limit=2)
    assert rep.failed >= 1 and rep.learned == 0
    assert rep.notes


def test_unparsable_output_counted(store: CognitionStore) -> None:
    rep = learn(store, lambda p: ("这不是 JSON", {"total_tokens": 10}), limit=2)
    assert rep.failed >= 1


def test_prompt_forbids_operating_rules(store: CognitionStore) -> None:
    llm = _llm_returning({"learned": False, "why": "x"})
    learn(store, llm, limit=1)
    prompt = llm.calls[0]                        # type: ignore[attr-defined]
    assert "不要写操作规则" in prompt
    assert "允许返回" in prompt and "不得引入外部知识" in prompt
    assert "经历原文" in prompt


def test_promote_when_enough_span(store: CognitionStore) -> None:
    """证据跨度 ≥3 才升 active：本轮种子里 repeated_failure 有 2 条经历。"""
    payload = {"learned": True, "kind": "mechanism", "title": "失败同源",
               "claim": "两次失败同源于外部依赖不可用", "boundary": "仅限外部服务类失败",
               "counterexamples": "若同一服务恢复后仍失败则推翻", "confidence": 0.5}
    rep = learn(store, _llm_returning(payload), limit=6, promote_span=2)
    assert rep.learned >= 1
    # 只有"重复失败"这个种子带 2 条经历 → 它升 active，其余仍是 candidate
    statuses = {store.node(i)["status"] for i in rep.node_ids}
    assert "active" in statuses and "candidate" in statuses