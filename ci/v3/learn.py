"""A 的学习回路：从经历里抽出可修订的认知（不产规则、只产可证伪的判断）。

设计约束（方案 §8.2 + §2.2）：
- **低频**：不在每步调用 LLM，按需跑一次（夜间/触发），单次种子有上限。
- **种子不是清单**：种子来自"重复失败、被推翻的假设、自相矛盾的反思、没被任何认知
  覆盖的经历"——不是让模型自由发挥。
- **证据闸门**：一条抽象必须能指回至少 N 条真实 episode 与具体引用；缺 boundary
  （适用条件）或缺少反例声明的一律不收，转成 `insufficient` 计数。
- **不写死结论**：产出落 `candidate`，只有满足证据跨度才升 `active`；用户/审计可退役。
- **抽象不是"生成新概念比赛"**：允许本轮什么都没学到（`nothing`），这也是合格结果。

LLM 由调用方注入（`llm_call(prompt) -> (text, usage)`），便于用预算网关记账与测试打桩。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable

from ci.v3.cognition import CognitionStore

LLM = Callable[[str], tuple[str, dict]]

SYSTEM = """你在做**认知抽象**，不是写报告。任务：从给定的若干条真实经历里，
提炼一条可修订、可证伪的认知，或者明确说"这组经历里没有可提炼的东西"。

硬性要求：
1. 只允许使用给定经历中的信息；不得引入外部知识、常识或新的事实断言。
2. 必须写「适用条件」（什么情况下成立/不成立）与「反例」（什么证据会推翻它）。
   写不出反例的，说明它不是认知，是信念——直接返回 {"learned": false}。
3. 不要写操作规则（"出现X则买入Y"）。要写对世界如何运作的判断。
4. 允许返回 {"learned": false, "why": "..."}，这不会被视为失败。

只输出 JSON，不要 markdown 代码块：
{"learned": true,
 "kind": "observation|method|mechanism|boundary|framework|hypothesis",
 "title": "≤18字",
 "claim": "一句话判断（≤120字）",
 "boundary": "适用条件（≤120字）",
 "counterexamples": "什么证据会推翻它（≤120字）",
 "action_implication": "若成立，对决策意味着什么（≤80字，可为空）",
 "evidence_quotes": ["从经历原文摘录的短句", ...],
 "confidence": 0.0-1.0,
 "open_question": "仍未解决、需要新证据的问题（可为空）"}
"""


@dataclass
class Seed:
    kind: str                     # refuted_prediction | contradiction | repeated_failure | uncovered
    question: str
    episode_ids: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)


@dataclass
class LearningReport:
    seeds: int = 0
    learned: int = 0
    insufficient: int = 0
    nothing: int = 0
    failed: int = 0
    node_ids: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    tokens: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"seeds": self.seeds, "learned": self.learned, "insufficient": self.insufficient,
                "nothing": self.nothing, "failed": self.failed,
                "node_ids": self.node_ids, "problems": self.problems, "tokens": self.tokens}


# ---------------------------------------------------------------- 选种子
def select_seeds(store: CognitionStore, *, limit: int = 6) -> list[Seed]:
    """按"最可能产出认知"的顺序取种子；同一类不重复占满。"""
    seeds: list[Seed] = []
    covered = {r["derived_from"] for r in store._conn.execute(  # noqa: SLF001
        "SELECT derived_from FROM nodes WHERE derived_from IS NOT NULL") if r["derived_from"]}

    # 1) 被推翻的预测：最直接的"哪个理解错了"
    for ep in store.episodes(kind="prediction", limit=200):
        if "结果：refuted" in ep["summary"] and ep["id"] not in covered:
            seeds.append(Seed("refuted_prediction",
                              f"这条预测被推翻了：{ep['summary'][:120]}",
                              [ep["id"]], [ep["summary"]]))
            if len(seeds) >= limit // 2 + 1:
                break

    # 2) 自相矛盾的反思：模型自己抓到的错
    for ep in store.episodes(kind="reflection", limit=100):
        if any(k in ep["summary"] for k in ("矛盾", "不实", "错", "推翻")) and ep["id"] not in covered:
            seeds.append(Seed("contradiction", "这条复盘指出了一个判断错误",
                              [ep["id"]], [ep["summary"]]))
            if len(seeds) >= limit - 2:
                break

    # 3) 重复失败：同类失败 ≥2 次才值得抽象
    errs = store.episodes(kind="run_error", limit=20)
    if len(errs) >= 2:
        seeds.append(Seed("repeated_failure", "同类运行失败重复出现",
                          [e["id"] for e in errs[:2]],
                          [e["summary"] for e in errs[:2]]))

    # 4) 开放抽样：最近但没被任何认知引用的决策（防"只学熟悉的")
    for ep in store.episodes(kind="decision", limit=80):
        if ep["id"] in covered:
            continue
        if any(ep["id"] in s.episode_ids for s in seeds):
            continue
        seeds.append(Seed("uncovered", "这条决策还没有任何认知解释它",
                          [ep["id"]], [ep["summary"]]))
        if len(seeds) >= limit:
            break
    return seeds[:limit]


# ---------------------------------------------------------------- 抽象
def _extract_json(text: str) -> dict | None:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None


def _prompt_for(seed: Seed, related: Iterable[str]) -> str:
    body = "\n\n".join(f"【经历{i+1}】{t}" for i, t in enumerate(seed.texts))
    rel = "\n".join(f"- {t}" for t in related) or "（无）"
    return (f"{SYSTEM}\n\n## 这批经历要回答的问题\n{seed.question}\n\n"
            f"## 经历原文（只能用这些）\n{body}\n\n"
            f"## 已有相关认知（不要重复它们，可以指出它们的错误）\n{rel}\n\n"
            f"## 输出\n只输出 JSON。")


def learn(store: CognitionStore, llm: LLM, *, limit: int = 6,
          min_episodes: int = 1, promote_span: int = 3) -> LearningReport:
    """跑一轮抽象。返回可审计的统计；不抛异常（单种子失败只计 failed）。"""
    rep = LearningReport()
    seeds = select_seeds(store, limit=limit)
    rep.seeds = len(seeds)
    for seed in seeds:
        if len(seed.episode_ids) < min_episodes:
            rep.insufficient += 1
            continue
        related_hits = store.recall(seed.question, budget_tokens=600,
                                   include_open_problems=False)
        related = [i["text"] for i in related_hits["items"] if i["kind"] == "node"][:4]
        try:
            text, usage = llm(_prompt_for(seed, related))
        except Exception as exc:                       # noqa: BLE001 单种子失败不打断整轮
            name = type(exc).__name__
            if name in ("BudgetExceeded", "OutOfBudget") or getattr(exc, "fatal", False):
                raise                                  # 额度/致命错误必须中断，不许静默计失败
            rep.failed += 1
            rep.notes.append(f"{seed.kind}: {type(exc).__name__}: {exc}")
            continue
        rep.tokens += int((usage or {}).get("total_tokens", 0) or 0)

        data = _extract_json(text)
        if not data:
            rep.failed += 1
            rep.notes.append(f"{seed.kind}: 无法解析 JSON")
            continue
        if not data.get("learned"):
            rep.nothing += 1
            continue

        claim = (data.get("claim") or "").strip()
        boundary = (data.get("boundary") or "").strip()
        counter = (data.get("counterexamples") or "").strip()
        if not claim or not boundary or not counter:
            rep.insufficient += 1                       # 缺条件或缺反例：不收
            rep.notes.append(f"{seed.kind}: 缺 boundary/counterexamples")
            continue

        span = seed.episode_ids
        status = "active" if len(span) >= promote_span else "candidate"
        nid = store.add_node(
            kind=(data.get("kind") or "observation"),
            title=(data.get("title") or claim[:18]),
            claim=claim, boundary=boundary, counterexamples=counter,
            action_implication=(data.get("action_implication") or ""),
            derived_from=",".join(span),
            confidence=float(data.get("confidence") or 0.5),
            status=status)
        for q in (data.get("evidence_quotes") or [])[:3]:
            if isinstance(q, str) and q.strip():
                store.add_evidence(quote=q.strip(), node_id=nid, episode_id=span[0])
        if data.get("open_question"):
            pid = store.open_problem(question=str(data["open_question"])[:200],
                                     contradiction="（由抽象过程提出）",
                                     related_nodes=[nid])
            rep.problems.append(pid)
        rep.learned += 1
        rep.node_ids.append(nid)
    return rep