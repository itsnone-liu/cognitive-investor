"""认知重构：材料组织 + 触发筛选 + 产出通路。

2026-12-08 按审阅意见重构。

## 审阅指出的三个问题（都已核实成立）

1. **材料太薄**：原来只给"张力"，张力为 0 时模型只知道"有 N 条认知"，
   看不到任何实践经历。模型没有材料，就不可能自主发现重构信号。
2. **重构对象错位**：重构该面对的是**现实问题与现有认知体系的矛盾**，
   不只是认知节点之间的矛盾。张力只是其中一种信号。
3. **一次提示词调用**：提出一个新视角之后就结束。

## 分工

| 环节 | 归属 |
|---|---|
| 程序**组织材料**（经历/认知/难题/张力，只给事实） | 确定性 |
| 程序**筛选值得比较的认知对**（相似度 + 结构关系） | 确定性 |
| 模型**判断是否值得抽象** | 模型 |
| 模型**研究**（自主查询、联想、否定、修订） | 模型（Researcher 循环） |
| 程序**校验**并记录 | 确定性 |

## 触发筛选也是模型判断

用户明确："抽象不是所有情况都要进行的，只有在需要抽象的时候才做，这一点还是要筛选。"

所以这里**没有硬编码的触发门槛**。程序只提供事实，
由模型根据审阅列出的判据自行判断"是否值得做一次抽象"。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from ci.v3.structure import tokens_of, jaccard, theme_of, comparison_pairs

LLM = Callable[[str], tuple[str, dict]]

# 材料规模上限——不是"筛选阈值"，是"给模型看多少"的预算。
# 真正的筛选由模型做（见 ask_model）。
MAX_EXPERIENCES = 12
MAX_COGNITIONS = 24
MAX_TENSIONS = 12
MAX_TROUBLES = 12


@dataclass
class ReconstructionProposal:
    """模型对"是否值得抽象"的判断。"""

    should_reconstruct: bool = False
    direction: str = ""            # 若为 true：往哪个方向重构
    reason: str = ""               # 为什么值得/不值得
    borrowed_from: str = ""        # 若为 true：借用了哪个领域的什么结构
    new_question: str = ""         # 若为 true：当前体系推不出的新问题（必填）
    how_to_check: str = ""         # 若为 true：怎么检验它（必填）
    needs_new_data: bool = False   # 若为 true：现有数据不够，需要新的数据来源
    data_need: str = ""            # 若 needs_new_data：需要什么数据
    trouble: str = ""              # 触发判断的现实问题（体系性难题）

    def as_dict(self) -> dict:
        return {
            "should_reconstruct": self.should_reconstruct,
            "direction": self.direction,
            "reason": self.reason,
            "borrowed_from": self.borrowed_from,
            "new_question": self.new_question,
            "how_to_check": self.how_to_check,
            "needs_new_data": self.needs_new_data,
            "data_need": self.data_need,
            "trouble": self.trouble,
        }


def gather_facts(store: Any, *, experiences: list[dict] | None = None,
                 troubles: list[dict] | None = None) -> dict:
    """程序提供的**事实**。

    审阅要求的材料组织：
      实践经历（反复遇到的问题、成功与失败）
      现有认知（已形成的概念、方法及框架）
      体系性难题（长期未解决的矛盾与瓶颈）
      认知张力（竞争解释、反例和不一致）

    **不排序、不打分**——判断权在模型。这里只保证信息准确且可复算。
    """
    rows = store._conn.execute(          # noqa: SLF001
        "SELECT src, dst, weight, note FROM node_edges "
        "WHERE relation='compare' AND resolved_at IS NULL",
    ).fetchall()

    tensions = []
    for r in rows:
        a = store.node(r["src"])
        b = store.node(r["dst"])
        if not a or not b:
            continue
        tensions.append({
            "src": r["src"], "dst": r["dst"], "weight": r["weight"],
            "note": r["note"] or "",
            "src_kind": a["kind"], "dst_kind": b["kind"],
            "src_claim": a["claim"], "dst_claim": b["claim"],
            "overlap": round(jaccard(tokens_of(a["claim"]), tokens_of(b["claim"])), 3),
        })

    # 按主题聚一下：同一个"题"下有多条张力 = 体系性矛盾（而不只是两处小分歧）
    topics: dict[str, list[dict]] = {}
    for t in tensions:
        key = theme_of(t["src_claim"])[:12] or "其他"
        topics.setdefault(key, []).append(t)

    clusters = [{"topic": k, "count": len(v), "compare": v}
                for k, v in topics.items() if len(v) >= 2]
    clusters.sort(key=lambda c: -c["count"])

    # 现有认知——按主题分组，让模型看到"同一道题下有哪些不同的说法"
    cog_rows = store._conn.execute(   # noqa: SLF001
        "SELECT id, kind, claim, boundary, counterexamples, status FROM nodes "
        "WHERE status IN ('active','candidate')",
    ).fetchall()
    by_topic: dict[str, list[dict]] = {}
    for r in cog_rows:
        key = theme_of(r["claim"])[:12] or "其他"
        by_topic.setdefault(key, []).append({
            "id": r["id"], "kind": r["kind"], "claim": r["claim"],
            "boundary": r["boundary"] or "",
            "counterexamples": r["counterexamples"] or "",
            "status": r["status"],
        })
    cognitions = []
    for items in by_topic.values():
        cognitions.extend(items[:3])
    cognitions = cognitions[:MAX_COGNITIONS]

    # 体系性难题：反复失败/未解问题——从 problems 表取（若存在）
    trouble_rows = []
    try:
        trouble_rows = store._conn.execute(   # noqa: SLF001
            # problems 表的真实列是 question/contradiction/state
            "SELECT id, question, contradiction, state FROM problems "
            "WHERE state != 'closed' LIMIT ?", (MAX_TROUBLES,),
        ).fetchall()
    except Exception:                                  # noqa: BLE001
        trouble_rows = []

    return {
        "compare_count": len(tensions),
        "compare": tensions[:MAX_TENSIONS],
        "clusters": clusters,
        "cognition_count": len(cog_rows),
        "cognitions": cognitions,
        # 实践经历与体系性难题由调用方注入（runtime 才知道当轮发生了什么）
        "experiences": (experiences or [])[:MAX_EXPERIENCES],
        "troubles": [
            {"id": t["id"], "question": t["question"],
             "contradiction": t["contradiction"] or "", "state": t["state"]}
            for t in (troubles if troubles is not None else [dict(x) for x in trouble_rows])
        ][:MAX_TROUBLES],
    }


PROMPT = """你是一个在长期研究中积累了大量认知的 Agent。现在要你判断一件事。

# 一、现实材料

## 实践经历（反复遇到的问题、成功与失败）
{experiences}

## 现有认知（已经形成的概念、方法及框架）
{cognitions}

## 体系性难题（长期未解决的矛盾与瓶颈）
{troubles}

## 值得比较的认知对（程序按结构关系筛出的候选，**是否真矛盾由你判断**）
{tensions}

# 二、你的任务

先判断：**现在是否需要一次"抽象/重构"？**

判据（是判断依据，不是清单，也不是必须满足的门槛）：
- 已有方法经过多次改进，仍然无法解决根本问题
- 不同问题反复出现相似的失败结构
- 已有认知之间产生无法消解的矛盾
- 局部解决方案越来越多，但整个体系越来越复杂
- 现有理论能够描述现象，却不能解释现象
- 出现具有较高价值、但原有体系无法处理的新问题

注意：**上面那组"值得比较的认知对"只是程序按结构关系筛出的候选**——
它们**不保证**彼此矛盾（程序不判断语义矛盾，见下方说明）。
是否存在真正的矛盾，由你判断。

**张力只是其中一种信号，不是主要入口。** 真正要面对的是
**现实问题与现有认知体系之间的矛盾**。张力为零、或者张力很小，
都不代表没有重构的理由——也可能恰恰是"体系已经僵化到看不出矛盾"。

如果**不需要**抽象，输出：
{{"should_reconstruct": false, "reason": "为什么现在不必抽象"}}

如果**需要**，输出（每项都要填）：
{{
  "should_reconstruct": true,
  "trouble": "触发判断的那个现实问题（用一句话说清）",
  "direction": "往哪个方向重新理解这类问题",
  "borrowed_from": "你借用了哪个领域的什么结构（不是换个说法，是真的结构）",
  "new_question": "当前体系推不出的新问题（必填）",
  "how_to_check": "怎么检验它（必填；可以用现有数据，也可以说明需要什么新数据）",
  "needs_new_data": false,
  "data_need": "若现有数据不够，需要什么数据来源（可留空）",
  "reason": "为什么此刻值得做一次抽象"
}}

**只输出一个 JSON 对象，不要输出别的。**"""

FULL_PROMPT = """你是一个在长期研究中积累了大量认知的 Agent。现在要你判断一件事。

# 一、现实材料

## 实践经历（反复遇到的问题、成功与失败）
{experiences}

## 现有认知（已经形成的概念、方法及框架）
{cognitions}

## 体系性难题（长期未解决的矛盾与瓶颈）
{troubles}

## 值得比较的认知对（程序按结构关系筛出的候选，**是否真矛盾由你判断**）
{tensions}

# 二、你的任务

先判断：**现在是否需要一次"抽象/重构"？**

判据（是判断依据，不是清单，也不是必须满足的门槛）：
- 已有方法经过多次改进，仍然无法解决根本问题
- 不同问题反复出现相似的失败结构
- 已有认知之间产生无法消解的矛盾
- 局部解决方案越来越多，但整个体系越来越复杂
- 现有理论能够描述现象，却不能解释现象
- 出现具有较高价值、但原有体系无法处理的新问题

**上面那组"值得比较的认知对"只是程序按结构关系筛出的候选**——
它们**不保证**彼此矛盾（程序不判断语义矛盾，见下方说明）。
是否存在真正的矛盾，由你判断。

**张力只是其中一种信号，不是主要入口。** 真正要面对的是
**现实问题与现有认知体系之间的矛盾**。张力为零或很小，
都不代表没有重构理由——也可能恰恰是"体系已经僵化到看不出矛盾"。

如果**不需要**抽象：
{{"should_reconstruct": false, "reason": "为什么现在不必抽象"}}

如果**需要**：
{{
  "should_reconstruct": true,
  "trouble": "触发判断的那个现实问题",
  "direction": "往哪个方向重新理解这类问题",
  "borrowed_from": "借用了哪个领域的什么结构",
  "new_question": "当前体系推不出的新问题（必填）",
  "how_to_check": "怎么检验它（必填；可用现有数据，也可说明需要什么新数据）",
  "needs_new_data": false,
  "data_need": "若现有数据不够，需要什么数据来源",
  "reason": "为什么此刻值得做一次抽象"
}}

**只输出一个 JSON 对象。**"""


def _fmt(items: list, limit: int = 12) -> str:
    if not items:
        return "（无）"
    out = []
    for x in items[:limit]:
        if isinstance(x, dict):
            out.append("- " + json.dumps(x, ensure_ascii=False))
        else:
            out.append(f"- {x}")
    return "\n".join(out)


def build_prompt(facts: dict) -> str:
    return FULL_PROMPT.format(
        experiences=_fmt(facts.get("experiences") or []),
        cognitions=_fmt(facts.get("cognitions") or []),
        troubles=_fmt(facts.get("troubles") or []),
        tensions=_fmt(facts.get("compare") or []),
    )


def ask_model(llm: LLM, facts: dict) -> ReconstructionProposal:
    """让模型判断"是否值得抽象"，以及往哪个方向。

    程序不做判断，只把材料摆出来。
    """
    raw, _meta = llm(build_prompt(facts))
    data = _parse_json(raw)
    if data is None:
        return ReconstructionProposal(should_reconstruct=False, reason="模型输出无法解析")
    return ReconstructionProposal(
        should_reconstruct=bool(data.get("should_reconstruct")),
        direction=str(data.get("direction") or ""),
        reason=str(data.get("reason") or ""),
        borrowed_from=str(data.get("borrowed_from") or ""),
        new_question=str(data.get("new_question") or ""),
        how_to_check=str(data.get("how_to_check") or ""),
        needs_new_data=bool(data.get("needs_new_data")),
        data_need=str(data.get("data_need") or ""),
        trouble=str(data.get("trouble") or ""),
    )


def validate_proposal(proposal: ReconstructionProposal) -> list[str]:
    """程序侧的**校验**（不是判断）。

    只在模型说"要重构"时检查它有没有把话说清楚：
    - 必须指出**借自哪里**（否则无法追溯，也可能是随口一说）
    - 必须给出**新问题**（推不出新问题的框架不是新框架，只是换了说法）
    - 必须给出**检验方式**（检验不了的框架只是听起来深刻）
    """
    if not proposal.should_reconstruct:
        return []
    problems = []
    if not proposal.borrowed_from:
        problems.append("缺少 borrowed_from：必须说明借用了哪个领域的什么结构")
    if not proposal.new_question:
        problems.append("缺少 new_question：推不出新问题的框架不是新框架")
    if not proposal.how_to_check:
        problems.append("缺少 how_to_check：检验不了的框架只是听起来深刻")
    return problems


def _parse_json(text: str) -> dict | None:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
