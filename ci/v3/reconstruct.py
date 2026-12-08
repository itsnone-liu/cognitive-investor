"""认知重构触发器：张力聚集 → **模型判断** → 走 framework 产出通路。

2026-12-08。

## 分工（用户定的原则：程序提供事实，模型决定）

| 层 | 归属 |
|---|---|
| 程序提供**事实**（张力边、未消解张力、认知内容、数据可用性） | 确定性 |
| 模型**判断**（这是否值得做一次体系级重构？往哪个方向？） | 模型 |
| 程序**校验**（资源/引用合法）并记录选择与理由 | 确定性 |

## 触发信号不是硬编码门槛

讨论里明确："这些不是硬编码的触发词，也不是必须满足多少次失败才能启动的门槛，
而是供 Agent 自主判断是否值得开展认知重构的依据。"

所以这里只**提供事实**（有多少张力、张力是什么、认知讲了什么），
由模型决定做不做、往哪走。

## 触发时机

不在每一步都问。按讨论：任务结束 / 新证据出现 / 阻塞解除这类**关键节点**。
本模块只提供"在某个节点上该不该考虑重构"的判断入口。
"""


from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from ci.v3.structure import tokens_of, jaccard, theme_of

LLM = Callable[[str], tuple[str, dict]]


@dataclass
class ReconstructionProposal:
    """模型对"是否重构"的判断结果。"""
    should_reconstruct: bool = False
    direction: str = ""
    reason: str = ""
    borrowed_from: str = ""
    new_question: str = ""
    how_to_check: str = ""
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"should_reconstruct": self.should_reconstruct,
                "direction": self.direction, "reason": self.reason,
                "borrowed_from": self.borrowed_from,
                "new_question": self.new_question,
                "how_to_check": self.how_to_check}


def gather_facts(store: Any) -> dict:
    """程序提供的**事实**：张力、未消解张力、认知内容、认知数量。

    不排序、不打分——判断权在模型。这里只保证信息**准确且可复算**。
    """
    rows = store._conn.execute(          # noqa: SLF001
        "SELECT src, dst, weight, note FROM node_edges "
        "WHERE relation='tensions' AND resolved_at IS NULL",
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
    # 聚集按**真实主题词**（题面词），不用硬编码关键词表——
    # 硬编码的关键词表等于把"什么算一个体系"固化在代码里，
    # 而这恰恰是模型该判断的事。程序只提供事实。
    for t in tensions:
        key = theme_of(t["src_claim"])[:12] or "其他"
        topics.setdefault(key, []).append(t)

    clusters = [{"topic": k, "count": len(v), "tensions": v}
                for k, v in topics.items() if len(v) >= 2]
    clusters.sort(key=lambda c: -c["count"])

    return {
        "tension_count": len(tensions),
        "tensions": tensions,
        "clusters": clusters,
        "cognition_count": store._conn.execute(   # noqa: SLF001
            "SELECT COUNT(*) AS n FROM nodes WHERE status IN ('active','candidate')").fetchone()["n"],
    }


PROMPT = """你是一个在长期研究中积累了大量认知的 Agent。现在有一个关键问题要你判断：

# 当前认知体系里未消解的张力
{facts}

# 你的任务

判断**是否值得做一次"认知重构"**——即：跳出现有理解框架，换一个角度重新理解
一类问题（可能借用其他领域的结构，比如数学、物理学、控制论、信号处理等）。

重构的判据（不是清单，是判断依据）：
- 已有方法经过多次改进，仍然无法解决根本问题
- 不同问题反复出现相似的失败结构
- 已有认知之间产生无法消解的矛盾
- 局部解决方案越来越多，但整个体系越来越复杂
- 现有理论能够描述现象，却不能解释现象
- 出现具有较高价值、但原有体系无法处理的新问题

⚠️ **不要为了重构而重构**。绝大多数时候答案是"不"——那才是诚实的判断。
重构的价值很高但成本也高，产出必须能落到"新解释 + 新问题 + 可检验"。

# 输出格式

只输出一个 JSON 对象：
{{
  "should_reconstruct": true 或 false,
  "direction": "若要重构，用一两句话说明新方向（从哪个领域借了什么结构）",
  "reason": "为什么现在值得（或不值得）做这次重构",
  "borrowed_from": "借用的结构来自哪个领域/理论",
  "new_question": "新框架提出的、当前体系提不出的问题",
  "how_to_check": "用现有数据怎么检验这个问题"
}}

若 should_reconstruct 为 false，direction/borrowed_from/new_question/how_to_check 留空字符串。
"""


def ask_model(llm: LLM, facts: dict) -> ReconstructionProposal:
    """把事实交给模型，由它判断要不要重构、往哪走。

    模型输出**不直接落库**——必须先过程序校验（见 validate_proposal）。
    """
    raw, _usage = llm(PROMPT.format(facts=json.dumps(facts, ensure_ascii=False, indent=1)))
    data = _parse_json(raw)
    if data is None:
        return ReconstructionProposal(should_reconstruct=False,
                                     reason="模型输出无法解析为 JSON", raw={"raw": raw[:400]})
    return ReconstructionProposal(
        should_reconstruct=bool(data.get("should_reconstruct")),
        direction=str(data.get("direction") or ""),
        reason=str(data.get("reason") or ""),
        borrowed_from=str(data.get("borrowed_from") or ""),
        new_question=str(data.get("new_question") or ""),
        how_to_check=str(data.get("how_to_check") or ""),
        raw=data,
    )


def validate_proposal(proposal: ReconstructionProposal) -> list[str]:
    """程序校验：模型说"要重构"时，它必须给出可检验的新问题。

    这是"认知重构"最重要的一道闸门——讨论里明确：
    "一个新概念如果只是重新命名已有经验，就不是有意义的认知突破；
    如果它能够推导出原来没有想到的问题、关系和解决路径，才真正具有认知价值。"

    没有新问题 = 没有框架，只是换了说法。
    """
    problems = []
    if not proposal.should_reconstruct:
        return problems
    if not proposal.direction.strip():
        problems.append("缺少 direction：说不清往哪个方向重构")
    if not proposal.borrowed_from.strip():
        problems.append("缺少 borrowed_from：重构必须说明借用了什么结构")
    if not proposal.new_question.strip():
        problems.append("缺少 new_question：新框架必须提出当前体系提不出的问题")
    if not proposal.how_to_check.strip():
        problems.append("缺少 how_to_check：无法检验的主张不算认知")
    return problems


def _parse_json(text: str) -> dict | None:
    text = (text or "").strip()
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return None
                return data if isinstance(data, dict) else None
    return None
