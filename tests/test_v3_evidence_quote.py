"""证据引用逐条核验（2026-12-07，修审阅 #4）。

旧实现把所有 evidence_quotes 统一绑到 span[0]——三条引用指向同一段经历，
且不检查 quote 是否真的出现在那段经历里。引用失去了可核验性。

现在：逐条 quote 在**这组证据里**找真正包含它的那条 episode；
找不到就**不记这条引用**（记了就是假引用），并计入 unverified_quotes。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.learn import learn


def _episode(store: CognitionStore, eid: str, summary: str, learned: str = "") -> str:
    payload = {"learned": learned, "tool_calls": [{"args": {"symbol": "510300"}}]}
    return store.add_episode(source="ci", kind="research", summary=summary,
                             payload=payload)


def test_quote_bound_to_the_episode_that_contains_it(tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    # 同一主题（研究种子按主题聚类，两条要在同一组里才会同属一个 span）
    e1 = _episode(store, "ep_1", "[研究 主题X] 关于承接的第一手材料")
    e2 = _episode(store, "ep_2", "[研究 主题X] 关于放量阈值的第二手材料")

    def llm(prompt: str):
        return json.dumps({
            "learned": True, "kind": "insight", "title": "承接与放量",
            "claim": "承接与放量是两回事",
            "boundary": "仅在同一交易日的日内比较中成立",
            "counterexamples": "若两者同向则推翻",
            "evidence_quotes": ["关于放量的第二手材料", "关于承接的第一手材料"],
            "confidence": 0.6,
        }, ensure_ascii=False), {"total_tokens": 10}

    rep = learn(store, llm, limit=3)
    assert rep.learned >= 1
    node_id = rep.node_ids[0]
    evs = store.evidence_for(node_id)
    assert len(evs) == 2, f"两条引用都该被记下，实际 {len(evs)}"
    # 每条引用绑到**真正包含它**的那条 episode
    by_quote = {e["quote"]: e["episode_id"] for e in evs}
    assert by_quote["关于放量的第二手材料"] == e2
    assert by_quote["关于承接的第一手材料"] == e1
    assert rep.unverified_quotes == 0


def test_quote_not_found_is_not_recorded(tmp_path: Path) -> None:
    """引用的原话在证据里不存在 → 不记这条引用，并计数。"""
    store = CognitionStore(tmp_path / "a.db")
    _episode(store, "ep_1", "[研究 A] 真实存在的原文")

    def llm(prompt: str):
        return json.dumps({
            "learned": True, "kind": "insight", "title": "t",
            "claim": "一个判断", "boundary": "条件", "counterexamples": "反例",
            "evidence_quotes": ["根本不存在的原话", "真实存在的原文"],
            "confidence": 0.6,
        }, ensure_ascii=False), {"total_tokens": 10}

    rep = learn(store, llm, limit=3)
    assert rep.learned >= 1
    node_id = rep.node_ids[0]
    evs = store.evidence_for(node_id)
    assert len(evs) == 1, f"只该记真实存在的那条，实际 {len(evs)}"
    assert evs[0]["quote"] == "真实存在的原文"
    assert rep.unverified_quotes == 1, "未核验的引用要计数"
