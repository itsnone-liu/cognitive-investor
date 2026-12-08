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
from ci.v3.structure import comparison_candidates_for_claim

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
    promoted: int = 0
    self_referential: int = 0
    unverified_quotes: int = 0
    tensions: int = 0
    node_ids: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    tokens: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"seeds": self.seeds, "learned": self.learned, "insufficient": self.insufficient,
                "nothing": self.nothing, "failed": self.failed,
                "promoted": self.promoted, "self_referential": self.self_referential,
                "unverified_quotes": self.unverified_quotes, "compare": self.tensions,
                "node_ids": self.node_ids, "problems": self.problems, "tokens": self.tokens}


# ---------------------------------------------------------------- 选种子
def select_seeds(store: CognitionStore, *, limit: int = 6) -> list[Seed]:
    """按"最可能产出认知"的顺序取种子；同一类不重复占满。

    2026-12-07 修 A05：原来 `covered` 直接取 `nodes.derived_from` 整串，
    而该字段存的是逗号拼接的多 ID（"ep1,ep2"），于是 `ep["id"] not in covered`
    永远成立 → 已经被消化过的种子会被反复选中，抽象层无限重复。
    现在改成逐 ID 展开。
    """
    seeds: list[Seed] = []
    covered: set[str] = set()
    for row in store._conn.execute(  # noqa: SLF001
            "SELECT derived_from FROM nodes WHERE derived_from IS NOT NULL"):
        if not row["derived_from"]:
            continue
        for part in str(row["derived_from"]).split(","):
            part = part.strip()
            if part:
                covered.add(part)

    # 0) 自主研究的产出（A02）：这是系统里唯一"自己发现问题、自己查数据"的产物，
    #    也是最有价值的学习素材。但原来 select_seeds 完全不看 kind=research，
    #    导致主动性循环的产出 100% 不回流学习——最贵的那部分被丢掉了。
    #    按主题聚类：同一 objective 的多次研究放在一起，才能形成"跨轮证据组"，
    #    也才能满足晋升所需的证据跨度与跨轮要求。单条研究永远凑不够跨度。
    research_groups: dict[str, list[dict]] = {}
    for ep in store.episodes(kind="research", limit=200):
        if ep["id"] in covered:
            continue
        topic = _research_topic(ep)
        research_groups.setdefault(topic, []).append(ep)
    for topic, eps in sorted(research_groups.items(),
                             key=lambda kv: (-len(kv[1]), kv[1][0]["at"])):
        eps = sorted(eps, key=lambda e: e["at"] or "")
        seeds.append(Seed("research_result",
                          f"关于「{topic}」的多次自主研究：检查结论是否成立、有无反例",
                          [e["id"] for e in eps],
                          [e["summary"] for e in eps]))
        if len(seeds) >= max(2, limit // 3):
            break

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


def _research_topic(ep: dict) -> str:
    """从 research episode 提取主题（用于把多次研究聚成一组）。

    runtime 写的 summary 形如 `[研究 <objective 前40字>] <结论>`。
    payload 里的 task_id / goal_id 是任务维度不是主题维度，所以用 summary。

    注意 objective 本身常以"研究："开头（任务生成器拼的），这里剥掉，
    让"研究：X" 与 "X" 归为同一主题。
    """
    summary = str(ep.get("summary") or "")
    topic = ""
    if summary.startswith("[研究 "):
        end = summary.find("]")
        if end > 0:
            topic = summary[len("[研究 "):end].strip()
    if not topic:
        topic = summary[:40].strip()
    for prefix in ("研究：", "研究:", "课题：", "课题:"):
        if topic.startswith(prefix):
            topic = topic[len(prefix):].strip()
            break
    return topic or "未命名研究"


# ---------------------------------------------------------------- 晋升判定
def _assess_span(store: CognitionStore, span: list[str], promote_span: int) -> dict:
    """判断这组证据够不够把候选升成 active。

    三个判据（任一不过就留在 candidate）：

    1. **条数**：证据条数 ≥ promote_span。
    2. **跨轮**：至少一条证据来自更早的轮次——严格早于本组最新证据的时间。
       同轮产生的多条经历不算"事后验证"。这条照搬 dsh-learning 的做法
       （docs/07 §3「循环验证」：验证必须严格晚于来源 episode 结束时间）。
    3. **非自证**：这组证据不能只由"自己产出的 episode"支撑。
       A 注入认知 → 模型带认知研究 → episode 回流 A → 再抽象成更高层认知，
       这个环闭合后 A 会把自己的输出当独立证据。判定方式：看这组 episode
       各自依赖了哪些认知节点（episode_inputs），如果这些认知节点本身就是
       从这组 episode 派生出来的，就是自证。
    """
    notes: list[str] = []
    episodes = [e for e in span if e]
    unique = list(dict.fromkeys(episodes))

    # 1) 条数
    enough = len(unique) >= promote_span
    if not enough:
        notes.append(f"证据条数 {len(unique)} < {promote_span}")

    # 2) 跨轮
    times = store.episode_times(unique)
    stamps = sorted(t for t in times.values() if t)
    cross_round = False
    if len(stamps) >= 2:
        # 最新一条之外，至少还有一条严格更早的
        cross_round = stamps[0] < stamps[-1]
    if not cross_round:
        notes.append("证据都在同一轮，没有事后验证")

    # 3) 自证链条（可达的判定）
    #
    #    "硬自证环"（节点的祖先就是本组证据本身）在 CI 里结构上不可达——
    #    因为 covered 机制保证已被消化的 episode 不会再被选为种子。所以这里
    #    判的是**同题自证**：本组证据是同一个 objective 的第 N 次研究，而这条
    #    研究"知情于"一条同题的旧研究。
    #
    #    这不是空想：A 注入认知 → 模型带认知做同一题的研究 → 研究回流 A →
    #    下次再研究同一题时带着上次的结论 → 每轮都显得"有进展"，
    #    但证据始终来自自己。
    self_ref = False
    if len(unique) >= 2:
        topics = {_research_topic(e) for e in store.episodes_by_ids(unique)}
        inputs = store.episode_input_map(unique)
        for ep_id, node_ids in inputs.items():
            for nid in node_ids:
                anc = store.node_ancestor_episodes(nid)
                for anc_ep in anc:
                    if anc_ep in unique:
                        continue                      # 同组内互引不算自证
                    anc_eps = store.episodes_by_ids([anc_ep])
                    if not anc_eps:
                        continue
                    if _research_topic(anc_eps[0]) in topics:
                        self_ref = True
                        notes.append(
                            f"同题自证：episode {ep_id} 依赖的认知 {nid} "
                            f"派生自已消化的同题研究 {anc_ep}")
                        break
                if self_ref:
                    break
            if self_ref:
                break

    return {"promotable": bool(enough and cross_round and not self_ref),
            "self_referential": self_ref,
            "cross_round": cross_round,
            "span_count": len(unique),
            "notes": notes}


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
        # 晋升判定（2026-12-07 修 A01 的后半段 + 自证链条）：
        # 原来只看"证据条数 ≥ promote_span"。这不够——同一轮里产生的一组经历
        # 很容易凑够条数，于是候选立刻 active，既没有事后验证，也可能自证。
        # 现在要求两条同时成立：
        #   (a) 跨轮：有至少一条证据来自**更早的轮次**（严格早于最新证据的时间）；
        #   (b) 非自证：不是只靠"自己产出的 episode"支撑的。
        # (a) 的判定照搬 dsh-learning 的做法（docs/07 §3「循环验证」）：
        #     验证必须严格晚于来源 episode 结束时间。
        verdict = _assess_span(store, span, promote_span)
        status = "active" if verdict["promotable"] else "candidate"
        nid = store.add_node(
            kind=(data.get("kind") or "observation"),
            title=(data.get("title") or claim[:18]),
            claim=claim, boundary=boundary, counterexamples=counter,
            action_implication=(data.get("action_implication") or ""),
            derived_from=",".join(span),
            confidence=float(data.get("confidence") or 0.5),
            status=status,
            self_referential=verdict["self_referential"])
        rep.promoted += 1 if status == "active" else 0
        rep.self_referential += 1 if verdict["self_referential"] else 0
        if verdict["notes"]:
            rep.notes.extend(verdict["notes"])

        # 2026-12-08：**张力由归纳过程顺带产出**。
        # 新认知与已有认知对不上时记下来，而不是抹平——
        # "体系性矛盾"必须有地方表达，否则认知重构无从触发。
        # 极性来自 **kind**（语义），不是措辞——实测 CI 的 44 条认知里
        # 42 条含否定词，措辞层启发式全判 0。
        try:
            for cand in comparison_candidates_for_claim(store, claim,
                                           kind=(data.get("kind") or "observation"),
                                           exclude_id=nid, min_overlap=0.25):
                store.add_node_relation(nid, cand["id"], "compare",
                                        weight=cand["conflict"],
                                        basis=f"与 {cand['kind']} 认知冲突"
                                              f"（{cand['conflict']:.2f}）")
                rep.tensions += 1
        except Exception:                                  # noqa: BLE001
            pass                                           # 张力检测失败不影响学习
        for q in (data.get("evidence_quotes") or [])[:3]:
            if not isinstance(q, str) or not q.strip():
                continue
            # 2026-12-07 修审阅 #4：证据引用**逐条核验来源**。
            #
            # 旧实现把所有 quote 统一绑到 span[0]——于是三条引用指向同一段经历，
            # 且不检查 quote 是否真的出现在那段经历里。引用失去了可核验性。
            #
            # 现在：逐条 quote 在**这组证据里**找真正包含它的那条 episode；
            # 找不到就**不记这条引用**（记了就是假引用）。
            quote = q.strip()
            source, _exact = store.find_quote_source(quote, span)
            if not source:
                rep.unverified_quotes += 1
                rep.notes.append(f"引用未在证据原文中找到：{quote[:40]}")
                continue
            store.add_evidence(quote=quote, node_id=nid, episode_id=source)
        if data.get("open_question"):
            pid = store.open_problem(question=str(data["open_question"])[:200],
                                     contradiction="（由抽象过程提出）",
                                     related_nodes=[nid])
            rep.problems.append(pid)
        rep.learned += 1
        rep.node_ids.append(nid)
    return rep