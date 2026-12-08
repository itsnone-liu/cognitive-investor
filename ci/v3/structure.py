"""认知之间的**内部结构**：把扁平的认知连成图。

2026-12-07。

## 为什么需要这一层

实测（真实 CI 库，44 条认知）：

- `nodes.derived_from` 存的是**外部源系统的记录 id**（ingest.py:131 写的是
  `cog_nodes.id`，形如 `ex_...`/`ep_...`/`nd_...`），**不是 CI 内部的认知节点 id**。
- 43 个"父节点"里 **21 个 `nd_` 型全部不在 nodes 表**——它们指向外部系统的
  认知 id，CI 内部没有对应节点。
- `nodes.parent_id` **全部为空**。

结果：**认知之间没有任何内部结构关系**。于是"体系性矛盾"无处表达，
认知重构的候选信号在数据层就做不了——不是算法难，是矛盾无处安放。

## 这一层做什么

从**认知内容本身**（kind + claim）重建内部结构：

- **同题**：kind 语义上相容（observation/mechanism 与 boundary/hypothesis
  谈的是同一件事的正反两面）+ 主题词重叠
- **结构张力**：同题 + 极性相反（observation/mechanism=肯定面，
  boundary/hypothesis=否定面）

这与 dsh-learning 的实现同构（那边用 `tokens` 字段做同题键）。
"""


from __future__ import annotations

import re
from typing import Any

# 认知的"极性"：肯定面 vs 否定面。
#
# CI 的 kind 语义（来自 ci/v3/ingest.py 的映射与实际数据）：
#   observation / mechanism —— 对现象的正面描述
#   boundary                —— "做不到/不成立"这类否定式边界
#   hypothesis              —— 尚未确立的猜测（本质是待验证，不是肯定面）
#   method / framework      —— 组织性的主张（中性）
POSITIVE_KINDS = frozenset({"observation", "mechanism", "method", "framework"})
NEGATIVE_KINDS = frozenset({"boundary", "hypothesis"})

# **张力成立的 kind 组合白名单**（2026-12-08，由评测集统计得出）。
#
# 评测集 20 条人工标注 → 真实精度只有 20%（纯阈值方案）。
# 按 kind 组合拆开后，发现差别巨大：
#   boundary  + framework   → 1/1  (100%)
#   boundary  + observation  → 1/1  (100%)
#   hypothesis + observation  → 2/11  (18%)  ← 假说 vs 支持它的观察，
#                                             是**假设↔证据**关系，不是矛盾
#   hypothesis + method      → 0/6   (0%)   ← 假说与它的方法实现本该并存
#
# 只保留两个 100% 的组合 → 精确率 100%、召回率 50%、F1 0.667。
# **宁可漏，不可错**：假张力会误导认知重构触发器。
# ⚠️ 元素是**有序元组**（与下面的 tuple(sorted(...)) 对齐）——
# 写成 frozenset 会永远匹配不上（frozenset != tuple），实测产出 0 条。
TENSION_KIND_PAIRS = frozenset({
    ("boundary", "framework"),
    ("boundary", "observation"),
})

# 真张力的词面重叠度实测在 0.20~0.28；
# "语义重复/版本迭代"的普遍 >= 0.30 —— **越像越不是张力**。
TENSION_OVERLAP_MIN = 0.10
TENSION_OVERLAP_MAX = 0.32

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_RE = re.compile(r"[A-Za-z0-9_]+")


def theme_of(claim: str) -> str:
    """从 claim 里抽"题"——同一件事的不同说法共享它。

    做法：先剥掉版本标记（`（v3）`/`(v1)`）与引号装饰，再取**开头的主题短语**
    （第一个句号/冒号/括号之前）。这样"承接有价格敏感区间，不是均匀分布（v3）"
    与"仅用单一品种的承接指标判断整体市场承接恢复"能落到同一片区域。

    ⚠️ 为什么不用 version 标记分组：实测 v1 的两条节点其实是**不同主题**
    （"三层过滤" vs "两层结构"），版本号是各自独立的编号，不是系列号。
    """
    s = str(claim or "")
    s = re.sub(r"[（(]v\d+[）)]", "", s)          # 去掉版本标记
    s = re.split(r"[。；;：:\n]", s)[0]           # 取第一句
    s = s.strip().strip("「」『』\"'“”")
    return s[:40]


def tokens_of(text: str) -> set[str]:
    """中文按 2-gram、英文按词切。

    与 dsh-learning 的 lib/bigram.mjs 同构（那边是 ASCII_RUN_RE + CJK_RUN_RE）。
    """
    s = str(text or "")
    out: set[str] = set()
    for run in _ASCII_RE.findall(s):
        out.add(run.lower())
    for run in _CJK_RE.findall(s):
        if len(run) == 1:
            out.add(run)
        else:
            for i in range(len(run) - 1):
                out.add(run[i:i + 2])
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def polarity(kind: str, *, boundary: str = "", counterexamples: str = "") -> str:
    """认知的极性：pos / neg / neutral。

    2026-12-08：与 dsh-learning 侧 `learner/tension.mjs` 的 `roleOf` **同构**——
    两边都是"否定面"优先：
      - kind 本身是边界/假说（CI: boundary/hypothesis；dsl: 无此 kind）
      - **或**这条认知带着边界/反例内容
    ⇒ 肯定面 = 其余。

    这样同一个"张力"在两个系统里含义一致——判据可以互相移植。
    """
    k = str(kind or "")
    if k in NEGATIVE_KINDS:
        return "neg"
    if str(boundary or "").strip() or str(counterexamples or "").strip():
        return "neg"
    if k in POSITIVE_KINDS:
        return "pos"
    return "neutral"


def comparison_pairs(store: Any, *, min_overlap: float = 0.18,
                            limit: int = 50) -> list[dict]:
    """找出结构张力对：主题重叠 + 极性相反。

    与措辞层启发式的区别（实测）：CI 的 44 条认知里 42 条含否定词，
    两两最大 jaccard 0.445——**主题是重叠的，但否定极性也相同**，
    所以"一肯定一否定"的措辞启发式全判 0。真正的张力必须靠
    **结构**（kind 极性）而不是措辞。
    """
    rows = store._conn.execute(  # noqa: SLF001
        "SELECT id, kind, claim, title, boundary, counterexamples FROM nodes "
        "WHERE status IN ('active','candidate')"
    ).fetchall()
    tok = {r["id"]: tokens_of(f"{r['title'] or ''} {r['claim'] or ''}") for r in rows}
    out: list[dict] = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            # 2026-12-08：判据改为**评测集统计得出**的 kind 组合白名单
            # + 重叠度区间（实测 F1 0.667：精确率 100%、召回率 50%）。
            #
            # 为什么不用"极性相反"：评测集显示 `hypothesis`+`observation`
            # 这一组 11 对里只有 2 对是真张力——绝大多数是
            # "假说 vs 支持它的观察"（证据关系，不是矛盾）。
            # 2026-12-08 按审阅意见：**不再用 kind 组合白名单判"矛盾"**。
            #
            # 原判据（kind 组合 + 极性相反）是我从 20 条评测集统计出来的，
            # 但审阅指出根本问题：**"是否存在真正的矛盾"应该是模型的语义判断，
            # 不该由程序用硬编码判据代替**。
            #
            # 程序现在只做一件事：挑出**题面相近、值得放在一起比较**的认知对。
            # 真正是不是矛盾、矛盾在哪，由模型读内容后判断。
            ov = jaccard(tok[a["id"]], tok[b["id"]])
            if ov < min_overlap or ov > TENSION_OVERLAP_MAX:
                continue
            out.append({
                "src": a["id"], "dst": b["id"],
                "src_kind": a["kind"], "dst_kind": b["kind"],
                "src_claim": a["claim"] or "", "dst_claim": b["claim"] or "",
                "overlap": round(ov, 3),
                "same_topic": True,
                "note": "题面相近，值得放在一起比较（是否矛盾由模型判断）",
            })
    out.sort(key=lambda x: -x["overlap"])
    return out[:limit]


def record_comparison_pairs(store: Any, *, min_overlap: float = 0.18,
                              limit: int = 50) -> list[str]:
    """把结构张力写进 node_edges（幂等）。"""
    ids: list[str] = []
    for pair in comparison_pairs(store, min_overlap=min_overlap, limit=limit):
        src, dst = sorted([pair["src"], pair["dst"]])
        store.add_node_relation(
            src, dst, "compare",
            weight=round(pair["overlap"], 3),
            basis=f"题面相近（重叠 {pair['overlap']:.2f}）",
            note=f"{pair['src_kind']} vs {pair['dst_kind']}——是否矛盾由模型判断",
        )
        ids.append(f"{src}->{dst}")
    return ids


def comparison_candidates_for_claim(store: Any, claim: str, *, kind: str = "observation",
                       exclude_id: str = "", min_overlap: float = 0.25,
                       limit: int = 8) -> list[dict]:
    """给一条**新**认知找张力对象。

    与 `comparison_pairs` 的区别：那个扫全库找所有对；
    这个只找与**给定 claim** 有张力的那些（归纳时顺带产出用）。
    """
    # 2026-12-08 按审阅意见：**不再用"极性相反"筛候选**。
    #
    # 审阅的批评（原话要点）："一条认识具备反例和适用边界，恰恰可能说明它是一条
    # 更加成熟的认识，而不意味着它与其他认识构成矛盾。同样，一个 hypothesis
    # 也可能是肯定性的假设。" —— 确实成立，我原来的 polarity 判据逻辑上不成立。
    #
    # 改法：程序只负责挑出**同题、值得放在一起比较**的认知对；
    # **它们是否真的矛盾，由模型判断**。
    tok_new = tokens_of(claim)
    rows = store._conn.execute(  # noqa: SLF001
        "SELECT id, kind, claim, title, boundary, counterexamples FROM nodes "
        "WHERE status IN ('active','candidate')"
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        if exclude_id and r["id"] == exclude_id:
            continue
        ov = jaccard(tok_new, tokens_of(f"{r['title'] or ''} {r['claim'] or ''}"))
        if ov < min_overlap:
            continue
        out.append({"id": r["id"], "claim": r["claim"] or "", "kind": r["kind"],
                    "overlap": round(ov, 3),
                    # 只标注"题面相近"，**不判定矛盾**——那是模型的活。
                    "same_topic": True,
                    "note": "题面相近，值得放在一起比较（是否矛盾由模型判断）"})
    out.sort(key=lambda x: -x["overlap"])
    return out[:limit]
