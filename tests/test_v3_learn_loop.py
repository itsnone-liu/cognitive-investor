"""A 学习闭环的回归测试（2026-12-07）。

覆盖四条新行为：
- A02：`kind=research` 的自主研究产出必须进入学习种子（原来完全不看）。
- A05：`nodes.derived_from` 存逗号拼接的多 ID，覆盖判定必须逐 ID 展开
      （原来按整串比较，已消化的种子会被反复选中）。
- 跨轮验证：候选升 active 要求存在严格更早轮次的证据。
- 自证链条：只由"自己产出的 episode"支撑的候选不得升 active。
"""
from __future__ import annotations

import json
from pathlib import Path

from ci.v3.cognition import CognitionStore
from ci.v3.learn import learn, select_seeds


def _llm(payload: dict, tokens: int = 100):
    def call(prompt: str):
        return json.dumps(payload, ensure_ascii=False), {"total_tokens": tokens}
    return call


_CLAIM = {
    "learned": True, "kind": "observation", "title": "研究结论",
    "claim": "研究得出的判断", "boundary": "仅在本数据窗口内成立",
    "counterexamples": "若窗口外不成立则推翻", "confidence": 0.6,
}


# ------------------------------------------------------------------ A02
def test_research_episodes_become_seeds(tmp_path: Path) -> None:
    """自主研究的产出必须能被选为学习种子——这是最贵的一类产出。"""
    st = CognitionStore(tmp_path / "a.db")
    st.add_episode(source="v3_runtime", kind="research", at="2026-12-05T10:00:00",
                   summary="[研究 尾盘承接] 结论：尾盘承接强度与次日开盘正相关")
    seeds = select_seeds(st, limit=6)
    assert any(s.kind == "research_result" for s in seeds), \
        "research episode 没有进入种子——主动性循环的产出 100% 不回流学习"


def test_research_seed_points_back_to_the_episode(tmp_path: Path) -> None:
    st = CognitionStore(tmp_path / "a.db")
    eid = st.add_episode(source="v3_runtime", kind="research", at="2026-12-05T10:00:00",
                         summary="[研究 X] 某个结论")
    seeds = [s for s in select_seeds(st, limit=6) if s.kind == "research_result"]
    assert seeds and eid in seeds[0].episode_ids


def test_research_seeds_group_by_topic(tmp_path: Path) -> None:
    """同一主题的多次研究必须聚成一组——单条研究永远凑不够晋升跨度。"""
    st = CognitionStore(tmp_path / "a.db")
    for i, day in enumerate(("01", "02", "03")):
        st.add_episode(source="v3_runtime", kind="research", at=f"2026-12-{day}T10:00:00",
                       summary=f"[研究 尾盘承接强度] 第{i}次研究结论")
    st.add_episode(source="v3_runtime", kind="research", at="2026-12-04T10:00:00",
                   summary="[研究 另一个主题] 无关结论")
    seeds = [s for s in select_seeds(st, limit=6) if s.kind == "research_result"]
    assert seeds
    biggest = max(seeds, key=lambda s: len(s.episode_ids))
    assert len(biggest.episode_ids) == 3, "同一主题的研究没有聚成一组"


# ------------------------------------------------------------------ A05
def test_covered_expands_comma_separated_ids(tmp_path: Path) -> None:
    """derived_from 存 'ep1,ep2' 时，两条 episode 都算已被覆盖。"""
    st = CognitionStore(tmp_path / "a.db")
    e1 = st.add_episode(source="ci", kind="research", at="2026-12-01T10:00:00", summary="研究一")
    e2 = st.add_episode(source="ci", kind="research", at="2026-12-02T10:00:00", summary="研究二")
    st.add_node(kind="observation", title="t", claim="c", boundary="b",
                counterexamples="x", derived_from=f"{e1},{e2}")
    seeds = select_seeds(st, limit=6)
    covered = {e for s in seeds for e in s.episode_ids}
    assert e1 not in covered and e2 not in covered, \
        "逗号拼接的多 ID 没被逐个展开——已消化的种子被反复选中"


def test_single_id_covered_still_blocks(tmp_path: Path) -> None:
    """单 ID 覆盖不能被回归破坏。"""
    st = CognitionStore(tmp_path / "a.db")
    e1 = st.add_episode(source="ci", kind="research", at="2026-12-01T10:00:00", summary="研究一")
    st.add_node(kind="observation", title="t", claim="c", boundary="b",
                counterexamples="x", derived_from=e1)
    seeds = select_seeds(st, limit=6)
    assert e1 not in {e for s in seeds for e in s.episode_ids}


# ------------------------------------------------------------------ 跨轮
def test_same_round_evidence_does_not_promote(tmp_path: Path) -> None:
    """同一轮产生的多条经历不算事后验证——不得升 active。"""
    st = CognitionStore(tmp_path / "a.db")
    for i in range(3):
        st.add_episode(source="ci", kind="run_error", at="2026-12-01T10:00:00",
                       summary=f"[失败 {i}] 同一轮的失败")
    rep = learn(st, _llm(_CLAIM), limit=6, promote_span=3)
    assert rep.learned >= 1
    assert rep.promoted == 0, "同一轮的 3 条证据被当成事后验证，升了 active"
    assert all(store_status(st, n) == "candidate" for n in rep.node_ids)


def test_cross_round_evidence_promotes(tmp_path: Path) -> None:
    """跨轮（时间严格更早）的一组证据够跨度时可以升 active。

    用同一主题的多次研究做跨轮证据组（repeated_failure 只带 2 条，凑不满 3 的跨度）。
    """
    st = CognitionStore(tmp_path / "a.db")
    for day in ("01", "02", "03"):
        st.add_episode(source="v3_runtime", kind="research", at=f"2026-12-{day}T10:00:00",
                       summary=f"[研究 尾盘承接强度] 第{day}号研究")
    rep = learn(st, _llm(_CLAIM), limit=6, promote_span=3)
    assert rep.learned >= 1
    assert rep.promoted >= 1, "跨轮证据未升 active"
    assert any(store_status(st, n) == "active" for n in rep.node_ids)


def test_research_group_across_rounds_promotes(tmp_path: Path) -> None:
    """同一主题的多次研究（跨天）应当能升 active——这是 A02 修复的核心目标。"""
    st = CognitionStore(tmp_path / "a.db")
    for day in ("01", "02", "03"):
        st.add_episode(source="v3_runtime", kind="research", at=f"2026-12-{day}T10:00:00",
                       summary=f"[研究 尾盘承接强度] 第{day}号研究")
    rep = learn(st, _llm(_CLAIM), limit=6, promote_span=3)
    assert rep.learned >= 1
    assert rep.promoted >= 1, "跨天的同一主题研究组没有升 active"
    assert rep.self_referential == 0


# ------------------------------------------------------------------ 自证链条
def test_same_topic_self_confirmation_blocks_promotion(tmp_path: Path) -> None:
    """同题自证：A 注入认知 → 带认知做同题研究 → 研究回流 A → 再研究同题。

    这组证据始终来自自己，不得自我加冕升 active。
    """
    st = CognitionStore(tmp_path / "a.db")
    # 一条由"同题旧研究"抽象出的认知节点
    old = st.add_episode(source="v3_runtime", kind="research", at="2026-11-01T10:00:00",
                         summary="[研究 尾盘承接强度] 旧的研究")
    parent = st.add_node(kind="observation", title="旧认知", claim="之前的判断",
                         boundary="b", counterexamples="x", derived_from=old)
    # 本轮的两条同题研究，都"用到了"这条旧认知
    e1 = st.add_episode(source="v3_runtime", kind="research", at="2026-12-01T10:00:00",
                        summary="[研究 尾盘承接强度] 本轮研究一")
    e2 = st.add_episode(source="v3_runtime", kind="research", at="2026-12-09T10:00:00",
                        summary="[研究 尾盘承接强度] 本轮研究二")
    st.record_episode_inputs(e1, [parent])
    st.record_episode_inputs(e2, [parent])

    rep = learn(st, _llm(_CLAIM), limit=6, promote_span=2)
    assert rep.learned >= 1
    assert rep.self_referential >= 1, "同题自证没被识别"
    assert rep.promoted == 0, "同题自证的候选被升成了 active"


def test_different_topic_evidence_is_not_self_confirmation(tmp_path: Path) -> None:
    """对照组：依赖的认知来自**别的**题目 → 不是自证，可以正常晋升。"""
    st = CognitionStore(tmp_path / "a.db")
    old = st.add_episode(source="v3_runtime", kind="research", at="2026-11-01T10:00:00",
                         summary="[研究 另一个主题] 无关的旧研究")
    parent = st.add_node(kind="observation", title="旧认知", claim="之前的判断",
                         boundary="b", counterexamples="x", derived_from=old)
    e1 = st.add_episode(source="v3_runtime", kind="research", at="2026-12-01T10:00:00",
                        summary="[研究 尾盘承接强度] 本轮研究一")
    e2 = st.add_episode(source="v3_runtime", kind="research", at="2026-12-09T10:00:00",
                        summary="[研究 尾盘承接强度] 本轮研究二")
    st.record_episode_inputs(e1, [parent])
    st.record_episode_inputs(e2, [parent])

    rep = learn(st, _llm(_CLAIM), limit=6, promote_span=2)
    assert rep.learned >= 1
    assert rep.self_referential == 0, "跨题依赖被误判成自证"
    assert rep.promoted >= 1, "跨题证据组没有晋升"


def test_record_episode_inputs_roundtrip(tmp_path: Path) -> None:
    st = CognitionStore(tmp_path / "a.db")
    eid = st.add_episode(source="v3_runtime", kind="research", summary="研究")
    n1 = st.add_node(kind="observation", title="t", claim="c")
    n2 = st.add_node(kind="observation", title="t", claim="c")
    st.record_episode_inputs(eid, [n1, n2, ""])
    assert sorted(st.episode_inputs(eid)) == sorted([n1, n2])
    m = st.episode_input_map([eid, "ep_nonexistent"])
    assert m[eid] and m["ep_nonexistent"] == []


def test_injected_nodes_reported_by_recall(tmp_path: Path) -> None:
    """recall 必须回报注入了哪些认知节点——自证判定依赖它。"""
    st = CognitionStore(tmp_path / "a.db")
    nid = st.add_node(kind="observation", title="承接倒挂",
                      claim="权重ETF承接与创业板承接可背离",
                      boundary="同日内比较", counterexamples="若两者同向则推翻")
    r = st.recall("承接", budget_tokens=2000)
    assert nid in r["injected_nodes"]
    assert r["log_id"]


# ------------------------------------------------------------------ helper
def store_status(st: CognitionStore, node_id: str) -> str:
    return st.node(node_id)["status"]
