"""认知内部结构：同题比较候选（2026-12-08 按审阅意见改）。

## 语义变更（重要）

原设计把"张力"定义为程序判定的**矛盾**（kind 极性白名单 + 重叠度区间）。
审阅指出这在逻辑上不成立：

    "一条认识具备反例和适用边界，恰恰可能说明它是一条更加成熟的认识，
     而不意味着它与其他认识构成矛盾。同样，一个 hypothesis 也可能是
     肯定性的假设。"

所以现在：**程序只挑出"同题、值得放在一起比较"的认知对**；
**它们是否真的矛盾，由模型判断**（见 ci/v3/reconstruct.py）。

## 背景

实测发现 CI 的 `nodes.derived_from` 存的是**外部源系统的记录 id**
（ingest.py:131），不是内部认知节点 id——43 个"父节点"里 21 个 nd_ 型
**全部不在 nodes 表**。于是认知图是断的，"体系性矛盾"无处表达。

所以同题判定不能靠 derived_from，要靠**题面词**（claim 的主题短语）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.structure import (
    comparison_pairs,
    theme_of,
    record_comparison_pairs,
)


def _node(store: CognitionStore, nid: str, kind: str, claim: str) -> str:
    """建一个节点并**返回它的真实 id**。

    ⚠️ `add_node` 自己生成 id（nd_xxx），传入的 nid 只能当 title 用——
    实测踩过：断言 {p["src"], p["dst"]} == {"n1","n2"} 会失败。
    """
    real = store.add_node(kind=kind, title=nid, claim=claim, status="active")
    assert real.startswith("nd_")
    return real


def test_theme_strips_version_marker() -> None:
    assert theme_of("承接有价格敏感区间，不是均匀分布（v3）：承接不是均匀分布") == "承接有价格敏感区间，不是均匀分布"
    assert theme_of("三层过滤（v1）：区分回落放量") == "三层过滤"


def test_same_topic_pair_is_selected(tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    # kind 组合用评测集验证过的：boundary + observation（精确率 100% 那组）
    n1 = _node(store, "n1", "boundary", "已测试过的支撑位在首次回踩时，承接资金的价格敏感区间可能远低于支撑位")
    n2 = _node(store, "n2", "observation", "承接有价格敏感区间，不是均匀分布：承接集中在特定价位")

    pairs = comparison_pairs(store, min_overlap=0.2)
    assert pairs, "同题一肯定一否定应检出张力"
    ids = {p["src"] for p in pairs} | {p["dst"] for p in pairs}
    assert ids == {n1, n2}


def test_unrelated_topics_are_not_selected(tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    _node(store, "n1", "boundary", "项目根目录为 /root/project/workspace/stock-selector-v2")
    _node(store, "n2", "observation", "生成中文公文 Word 文档优先用 python-docx")

    pairs = comparison_pairs(store, min_overlap=0.2)
    assert not pairs, "主题不沾边不该判为张力"


def test_record_writes_node_edges(tmp_path: Path) -> None:
    store = CognitionStore(tmp_path / "a.db")
    n1 = _node(store, "n1", "boundary", "已测试过的支撑位在首次回踩时，承接资金的价格敏感区间可能远低于支撑位")
    _node(store, "n2", "observation", "承接有价格敏感区间，不是均匀分布：承接集中在特定价位")

    ids = record_comparison_pairs(store, min_overlap=0.2)
    assert ids, "应记录张力边"
    rels = store.node_relations(n1)
    assert any(r["relation"] == "compare" for r in rels)


def test_polarity_is_not_used_to_filter(tmp_path: Path) -> None:
    """评测集结论：`hypothesis`+`observation` **不是张力**。

    评测集（docs/v3/tension-evalset.json，20 条人工标注）里这一组 11 对
    只有 2 对是真张力——绝大多数是"假说 vs 支持它的观察"（**证据关系**，
    不是矛盾）。所以它被排除在张力白名单外。

    这是"宁缺毋滥"的取舍：精确率 100%、召回率 50%。
    """
    store = CognitionStore(tmp_path / "a.db")
    _node(store, "n1", "hypothesis", "承接有价格敏感区间，不是均匀分布：承接集中在特定价位")
    _node(store, "n2", "observation", "承接不是均匀分布：存在价格敏感区间")

    pairs = comparison_pairs(store, min_overlap=0.2)
    assert not pairs, "假说与它的证据不该判为张力"
