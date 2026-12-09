"""候选认知框架的**验证生命周期**（2026-12-09，审阅意见）。

## 为什么需要它

审阅指出的核心问题：

> 认知不是一条静态结论，而是一个具有自身发展历史的对象。
> 一条新的认知框架，不仅应该记录它是什么，还应该记录：
> 原始问题 / 原有认识 / 新的认识 / 理论来源 / 增量推论 /
> **验证记录** / 当前边界 / **演化历史**。

而且：

> 我不建议为每一条 candidate 自动设置一个必须完成的验证任务。
> 这又会产生大量低价值研究任务。
> 恰恰可以发挥系统 A 与系统 B 的协同作用：
>   系统 A：发现新的认知框架（保存主张、来源、潜在解释、预测、验证状态）
>   系统 B：判断它是否值得研究（根据长期目标判断潜在价值，自主决定验证/暂缓/放弃）
>   系统 A：更新认知（支持、修订、否定或与已有认知融合）

## 本模块做什么

**它不制造研究任务。** 它做三件事：

1. **完整地记录一条候选框架**（八个字段），而不是只存一个 claim
2. **给系统 B 一个可以据此判断的接口**（潜在增量 + 检验方式 + 状态）
3. **记录验证的结论**（支持 / 修订 / 否定 / 融合），并把修订落成新版本

状态机：

    candidate ──(B: 值得研究)──> validating ──(验证结论)──> 
        ├─ supported   （有证据支持）→ active
        ├─ revised     （部分成立，需要改）→ 新版本 candidate
        ├─ refuted     （被证伪）→ retired
        └─ merged      （与已有认知融合）→ 指向被融合的节点
    candidate ──(B: 不值得研究)──> deferred / abandoned

**关键设计**：从 candidate 到 validating **必须由系统 B 显式决定**。
系统 A 不会自动把任何 candidate 变成研究任务——那正是审阅担心的
"大量低价值研究任务"。
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from typing import Any

# 验证状态。
#   candidate  —— 刚发现，还没决定要不要研究
#   validating —— B 决定值得研究，正在验证
#   deferred  —— B 决定暂缓（不是放弃，只是现在不值得）
#   abandoned —— B 决定放弃
#   supported —— 验证支持，升 active
#   revised   —— 部分成立，已产出修订版
#   refuted   —— 被证伪
#   merged    —— 与已有认知融合
VERIFICATION_STATES = (
    "candidate", "validating", "deferred", "abandoned",
    "supported", "revised", "refuted", "merged",
)

# B 侧可以做的决定。
B_DECISIONS = ("research", "defer", "abandon")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _get(obj: Any, key: str, default: str = "") -> str:
    if isinstance(obj, dict):
        return str(obj.get(key) or default)
    return str(getattr(obj, key, default) or default)


def framework_record(proposal: Any) -> dict[str, str]:
    """从重构提案里抽出八个字段（审阅那张表）。

    缺失的字段留空——**不编造**。空字段本身就是信号：
    "理论来源为空"⇒ 这条框架不是从别处借结构来的，
    那它就该按归纳来看（见 origin 的判断）。
    """
    return {
        # 为什么需要这个新框架
        "original_problem": _get(proposal, "trouble"),
        # 它试图突破什么
        "prior_understanding": _get(proposal, "reason"),
        # 它改变了哪些概念及关系
        "new_understanding": _get(proposal, "direction"),
        # 借用了什么知识结构
        "theory_source": _get(proposal, "borrowed_from"),
        # 原框架无法提供的新解释或预测
        "incremental_inference": _get(proposal, "new_question"),
        # 怎么检验
        "how_to_check": _get(proposal, "how_to_check"),
        # 当前边界
        "boundary": _get(proposal, "boundary"),
        # 演化历史（初始为空，后面由验证结论补）
        "history": "",
    }


def origin_of(proposal: Any) -> str:
    """这个方向是怎么来的：induction（我们经历归纳的）/ analogy（借了别的领域）/ external。

    ⚠️ **不能因为 kind 是 framework 就断定是 analogy**——那是 2026-12-07
    已经推翻的错误对应（类比/归纳是**形成方式**，方法论/框架是**形成结果**）。
    一个纯归纳出来的框架也是框架。
    """
    declared = _get(proposal, "origin").strip().lower()
    if declared in ("induction", "analogy", "external"):
        return declared
    # 借用了别的领域的结构 ⇒ analogy；否则按归纳（我们的经历）算。
    return "analogy" if _get(proposal, "borrowed_from").strip() else "induction"


def persist_verifiable_framework(store: Any, proposal: Any, *,
                                 episode_ids: list[str] | None = None,
                                 confidence: float = 0.5) -> dict[str, Any]:
    """把重构产出落成一条**带完整验证档案**的 candidate 框架。

    与旧的 persist_framework 的区别：
      - 八个字段全部落库（旧的只有 claim + boundary）
      - 验证状态从 candidate 开始，**不进 validating**（那是 B 的决定）
      - 记下 origin（不再硬编码）
      - 记下增量推论和检验方式——B 判断"值不值得研究"要用它们
    """
    record = framework_record(proposal)
    if not record["new_understanding"]:
        return {"action": "rejected", "reason": "no_direction"}
    if not record["incremental_inference"]:
        return {"action": "rejected", "reason": "no_new_question"}
    if not record["how_to_check"]:
        return {"action": "rejected", "reason": "no_how_to_check"}

    node_id = store.add_node(
        kind="framework",
        title=(record["new_understanding"] or "认知框架")[:18],
        claim=store_cog_claim(record),
        boundary=record["boundary"] or framework_boundary_text(record),
        counterexamples="",
        action_implication=record["incremental_inference"],
        derived_from=",".join(episode_ids or []),
        confidence=confidence,
        status="candidate",
    )
    # 验证档案单独存（不进 nodes 表：那些列各有用途，档案是另一维）。
    store.save_verification(node_id, {
        **record,
        "origin": origin_of(proposal),
        "state": "candidate",
        "decisions": [],
        "created_at": _now(),
    })
    return {"action": "inserted", "id": node_id, "status": "candidate",
            "claim": store_cog_claim(record), "verification_state": "candidate"}


def store_cog_claim(record: dict[str, str]) -> str:
    """把档案拼成一条可读的 claim（供召回用）。"""
    parts = [record.get("new_understanding", "")]
    if record.get("theory_source"):
        parts.append(f"（借自 {record['theory_source']}）")
    if record.get("incremental_inference"):
        parts.append(f"；由此推出新问题：{record['incremental_inference']}")
    return "".join(p for p in parts if p).strip()


def framework_boundary_text(record: dict[str, str]) -> str:
    if record.get("how_to_check"):
        return f"检验方式：{record['how_to_check']}"
    return ""


def record_b_decision(store: Any, node_id: str, decision: str, *,
                      reason: str = "", decided_at: str | None = None) -> dict[str, Any]:
    """**系统 B 的决定**——这一步只能由 B 显式调用。

    系统 A 不会自动调它（那会产生大量低价值研究任务）。

      research  → 值得研究 ⇒ state=validating（进入验证）
      defer     → 暂缓 ⇒ state=deferred（不是放弃）
      abandon   → 放弃 ⇒ state=abandoned
    """
    decision = str(decision or "").strip().lower()
    if decision not in B_DECISIONS:
        return {"action": "rejected", "reason": f"decision must be one of {B_DECISIONS}"}
    archive = store.load_verification(node_id)
    if not archive:
        return {"action": "rejected", "reason": "no verification record"}

    state = {"research": "validating", "defer": "deferred", "abandon": "abandoned"}[decision]
    archive["state"] = state
    archive.setdefault("decisions", []).append({
        "by": "system_b", "decision": decision, "reason": reason,
        "at": decided_at or _now(),
    })
    store.save_verification(node_id, archive)
    return {"action": "decided", "id": node_id, "state": state, "decision": decision}


def record_verification_outcome(store: Any, node_id: str, outcome: str, *,
                                 evidence: str = "", finding: str = "",
                                 at: str | None = None) -> dict[str, Any]:
    """**系统 A 更新认知**——验证有结论了。

      supported —— 有证据支持 ⇒ 节点升 active
      revised   —— 部分成立 ⇒ 落一个新版本（revision+1），旧版本 superseded
      refuted   —— 被证伪 ⇒ 节点置 retired
      merged    —— 与已有认知融合 ⇒ 记录被融合的节点
    """
    outcome = str(outcome or "").strip().lower()
    if outcome not in ("supported", "revised", "refuted", "merged"):
        return {"action": "rejected",
                "reason": "outcome must be supported|revised|refuted|merged"}
    archive = store.load_verification(node_id)
    if not archive:
        return {"action": "rejected", "reason": "no verification record"}
    if archive.get("state") != "validating":
        return {"action": "rejected",
                "reason": f"state must be validating, got {archive.get('state')!r}"}

    stamp = at or _now()
    archive["state"] = outcome
    archive.setdefault("decisions", []).append({
        "by": "system_a", "outcome": outcome, "evidence": evidence,
        "finding": finding, "at": stamp,
    })
    # 演化历史：每次变化都留一条。
    history = archive.get("history") or ""
    line = f"[{stamp}] {outcome}" + (f"：{finding}" if finding else "")
    archive["history"] = (history + "\n" + line).strip()

    result: dict[str, Any] = {"action": "updated", "id": node_id, "outcome": outcome}

    if outcome == "supported":
        store.set_node_status(node_id, "active")
        result["status"] = "active"
    elif outcome == "refuted":
        store.set_node_status(node_id, "retired")
        result["status"] = "retired"
    elif outcome == "revised":
        # 修订 = 旧行置 superseded + 新行 revision+1（不丢历史）。
        new_id = store.revise_node(
            node_id,
            claim=finding or None,
            boundary=archive.get("boundary") or None,
            action_implication=archive.get("incremental_inference") or None,
            reason=f"verification:revised {stamp}",
            # 修订版**仍是 candidate**：它要靠新证据才能升 active。
            status="candidate",
        )
        archive["state"] = "revised"
        archive["revised_to"] = new_id
        result["revised_to"] = new_id
        result["status"] = "candidate"
    elif outcome == "merged":
        result["merged"] = True

    store.save_verification(node_id, archive)
    return result
