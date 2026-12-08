"""认知重构的产出通路：把模型判断落成一条 `framework` 认知。

2026-12-08。

## 为什么单独一层

讨论里的关键区分：

> 允许：因为存在尚未验证的假设，所以建立研究目标去验证它
> 不允许：因为存在一个候选假设，就把它当作已经成立的认识采取行动

所以重构产出的 `framework` **默认只能是 candidate**——
它是"一个可能很有价值的新视角"，不是"已确立的认知"。
它要靠**新的研究**（新证据）才能升 active。

## 与系统 A 的三过程对应

- **发现认知**：常规学习（归纳）——`learn.py`
- **验证认知**：围绕已有候选找支持证据与反例——`blocked_review` + 研究循环
- **重构认知**：本模块——跨领域类比与概念重构
"""


from __future__ import annotations

from typing import Any

from ci.v3.reconstruct import ReconstructionProposal


def _get(proposal, field: str, default: str = "") -> str:
    """兼容 dataclass 与 dict 两种提案形态。

    2026-12-08：研究循环返回的是 dict（模型原始 JSON），
    而单次调用返回的是 ReconstructionProposal——两者都要能落库。
    """
    if isinstance(proposal, dict):
        value = proposal.get(field, default)
    else:
        value = getattr(proposal, field, default)
    return str(value or default)


def framework_claim(proposal: ReconstructionProposal) -> str:
    """把重构判断写成一个**可判定的认知主张**。

    写法上强制带上"借自哪里"与"推出什么问题"——
    没有这两样的重构产物不成立（讨论里的硬判据）。
    """
    direction = _get(proposal, "direction")
    if not direction:
        return ""
    claim = direction.strip()
    borrowed = _get(proposal, "borrowed_from")
    question = _get(proposal, "new_question")
    if borrowed:
        claim += f"（借自 {borrowed.strip()}）"
    if question:
        claim += f"；由此推出新问题：{question.strip()}"
    return claim


def framework_boundary(proposal: ReconstructionProposal) -> str:
    """边界——framework 必须说明它在什么条件下不成立。"""
    how = _get(proposal, "how_to_check")
    if how:
        return f"检验方式：{how.strip()}"
    return ""


def persist_framework(store: Any, proposal: ReconstructionProposal, *,
                      episode_ids: list[str] | None = None,
                      confidence: float = 0.5) -> dict:
    """把重构产出落成一条 candidate 的 `framework` 认知。

    ⚠️ **只能是 candidate**：重构产出的是"一个可能很有价值的新视角"，
    不是已确立的认知。它要靠新研究（新证据）才能升 active。
    """
    claim = framework_claim(proposal)
    if not claim:
        return {"action": "rejected", "reason": "no_direction"}
    if not _get(proposal, "new_question"):
        return {"action": "rejected", "reason": "no_new_question"}
    # 没有检验方式的框架只是听起来深刻——按讨论的判据：
    # "一个新概念……如果它能够推导出原来没有想到的问题、关系和解决路径，
    #  才真正具有认知价值。" 推导出来还得**能检验**。
    if not _get(proposal, "how_to_check"):
        return {"action": "rejected", "reason": "no_how_to_check"}
    node_id = store.add_node(
        kind="framework",
        title=(_get(proposal, "direction") or "认知框架")[:18],
        claim=claim,
        boundary=framework_boundary(proposal),
        derived_from=",".join(episode_ids or []),
        confidence=confidence,
        status="candidate",
    )
    return {"action": "inserted", "id": node_id, "status": "candidate",
            "claim": claim}
