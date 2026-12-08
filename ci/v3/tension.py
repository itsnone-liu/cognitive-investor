"""张力检测：认知之间**对不上**时记下来，而不是抹平。

2026-12-07。

## 为什么

"体系性矛盾"是认知重构的候选信号之一——但它必须**有地方表达**。
CI 侧实测：44 条认知、23 条边，但边只有 `depends`（→问题）与 `supports`（→问题）
两种，**没有「认知↔认知」的结构关系**。于是矛盾无处安放。

## 关键实测：措辞层启发式**不适用**（2026-12-07）

初版用"同题 + 一肯定一否定"的措辞启发式。真实 CI 数据上：

- 42/44 条认知含否定词——几乎全是**否定式边界**（"无法可靠识别 X"、"在既有检验中未成立"）
- 两两最大 jaccard 0.445——主题**确实重叠**（阈值 0.12 早就过了）

所以问题不是"没共同主题"，而是**措辞不足以判断结构冲突**：
否定极性相同 → 走不进任何冲突分支 → 两两最大冲突度全是 0.00。

结论：张力必须基于**结构信息**，不是措辞：
- "同题"从认知图（`parent_id` / `derived_from`）来
- "结构不同"从 `kind` 来（同一父节点下的 observation 与 boundary 就是张力）

## 与 dsh-learning 的关系

同一套语义、两份实现（两边 schema 不同，不强行合并）。
本文件是 CI 侧实现；dsh-learning 侧见 `learner/tension.mjs`。
"""

from __future__ import annotations

import re
from typing import Any

# 否定性 kind：这些 kind 的主张本质是"不能/未成立/不成立"。
# 同一题下，一条否定性边界与一条肯定性观察并存 = 张力。
NEGATIVE_KINDS = frozenset({"boundary"})

# 肯定性 kind：正面主张、机制、方法、框架。
POSITIVE_KINDS = frozenset({"observation", "mechanism", "method", "framework", "hypothesis"})

_ID_RE = re.compile(r"nd_[0-9a-f]+")


def _first_id(value: str) -> str:
    """从逗号分隔串里取第一个 id（derived_from 可能是 "a,b"）。"""
    for part in str(value or "").split(","):
        part = part.strip()
        if _ID_RE.fullmatch(part):
            return part
    return ""


def topic_key(node: dict) -> str:
    """节点的"题"：优先 parent_id，其次 derived_from 的第一个。

    没有这两者的节点（自己就是根）按自身 id 单列——
    它们与任何东西都不构成"同题下的张力"。
    """
    parent = str(node.get("parent_id") or "").strip()
    if parent:
        return parent
    derived = _first_id(node.get("derived_from") or "")
    return derived


def polarity(node: dict) -> str:
    """肯定 / 否定。

    kind 优先（结构信息）；kind 缺失时退回复述层的否定词（启发式兜底）。
    """
    kind = str(node.get("kind") or "")
    if kind in NEGATIVE_KINDS:
        return "neg"
    if kind in POSITIVE_KINDS:
        return "pos"
    text = str(node.get("claim") or "")
    if any(w in text for w in ("无法", "未成立", "不成立", "不能", "不等于", "不应")):
        return "neg"
    return "pos"


def find_structural_tensions(store: Any, limit: int = 8) -> list[dict]:
    """在认知图里找"同题但极性相反"的节点对。

    返回 [{src, dst, topic, src_kind, dst_kind}]。
    """
    rows = store._conn.execute(  # noqa: SLF001
        "SELECT id, kind, claim, parent_id, derived_from FROM nodes "
        " WHERE status IN ('active','candidate')"
    ).fetchall()
    nodes = [dict(r) for r in rows]
    by_topic: dict[str, list[dict]] = {}
    for n in nodes:
        key = topic_key(n)
        if not key:
            continue
        by_topic.setdefault(key, []).append(n)

    out: list[dict] = []
    for topic, group in by_topic.items():
        pos = [n for n in group if polarity(n) == "pos"]
        neg = [n for n in group if polarity(n) == "neg"]
        for p in pos:
            for q in neg:
                out.append({
                    "src": q["id"], "dst": p["id"], "topic": topic,
                    "src_kind": q.get("kind"), "dst_kind": p.get("kind"),
                    "src_claim": q.get("claim") or "", "dst_claim": p.get("claim") or "",
                })
    return out[:limit]


def record_structural_tensions(store: Any, limit: int = 8) -> list[str]:
    """把找到的张力写进 node_edges（幂等）。返回写入的关系 id 列表。"""
    written: list[str] = []
    for pair in find_structural_tensions(store, limit=limit):
        try:
            store.add_node_relation(
                pair["src"], pair["dst"], "tensions",
                weight=0.6,
                note=(f"同题（{pair['topic']}）下极性相反："
                      f"{pair['src_kind']} vs {pair['dst_kind']}"),
            )
            written.append(f"{pair['src']}->{pair['dst']}")
        except Exception:
            continue
    return written
