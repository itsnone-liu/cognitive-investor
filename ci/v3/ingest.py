"""把 cognitive-investor 的历史事件灌进 A（系统 A 的入口适配器）。

方案要求的两条：
- 不重建、不覆盖：CI 的认知（`cog_nodes` 21 条、`problems`、`explanations`）**导入**为 A 的
  节点与问题，保留原 id 作为 `derived_from`，不重新种入覆盖现状。
- 经历与判断分开：决策/预测/反思/成交 → `episodes`（经历层，无上限）；认知 → `nodes`
  （抽象层）。A 的学习循环之后才从 episodes 里提炼新节点。

只读 CI 的库（`file:...?mode=ro`），不写回，不改 Alpha 行为。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ci.v3.cognition import CognitionStore

# CI 的 cog_nodes.kind → A 的节点 kind（A 不合并语义，只做映射，保留原始 kind 于 payload）
_KIND_MAP = {
    "observation": "observation",
    "method": "method",
    "mechanism": "mechanism",
    "framework": "framework",
    "boundary": "boundary",
    "fact": "fact",
}


@dataclass
class IngestReport:
    episodes: int = 0
    nodes: int = 0
    problems: int = 0
    edges: int = 0
    evidence: int = 0
    skipped: int = 0
    by_kind: dict | None = None

    def as_dict(self) -> dict:
        return {"episodes": self.episodes, "nodes": self.nodes, "problems": self.problems,
                "edges": self.edges, "evidence": self.evidence, "skipped": self.skipped,
                "by_kind": self.by_kind or {}}


def _ro(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def ingest_ci(ci_db: str | Path, store: CognitionStore, *, project: str = "cognitive-investor",
              include: tuple[str, ...] = ("decisions", "predictions", "reflections",
                                          "fills", "runs", "cog_nodes", "problems",
                                          "explanations", "edges", "evidence")) -> IngestReport:
    """幂等：同一 (source, source_ref) 已存在则跳过。"""
    rep = IngestReport(by_kind={})
    conn = _ro(ci_db)
    seen = {(r["source"], r["source_ref"]) for r in store._conn.execute(  # noqa: SLF001
        "SELECT source, source_ref FROM episodes")}

    def bump(kind: str) -> None:
        rep.by_kind[kind] = rep.by_kind.get(kind, 0) + 1

    def add_ep(source_ref: str, kind: str, summary: str, at: str, payload: dict) -> bool:
        if ("ci", source_ref) in seen:
            rep.skipped += 1
            return False
        store.add_episode(source="ci", source_ref=source_ref, kind=kind, summary=summary,
                          at=at or "", project=project, payload=payload,
                          tags=[project, kind])
        seen.add(("ci", source_ref))
        rep.episodes += 1
        bump(kind)
        return True

    if "decisions" in include:
        for r in conn.execute("SELECT * FROM decisions ORDER BY trade_date, created_at"):
            summary = (f"[决策 {r['trade_date']} {r['kind']}] {r['chosen']}｜"
                       f"理由：{_clip(r['thesis'], 220)}｜推翻条件：{_clip(r['falsifier'], 120)}")
            add_ep("dec:" + r["id"], "decision", summary,
                   f"{r['trade_date']}T00:00:00", dict(r))

    if "predictions" in include:
        for r in conn.execute("SELECT * FROM predictions ORDER BY created_at"):
            summary = (f"[预测 {r['check_date']}] {_clip(r['statement'], 240)}｜"
                       f"判据：{_clip(r['criteria'], 120)}｜结果：{r['status']}"
                       + (f" / {r['outcome']}" if r["outcome"] else ""))
            add_ep("pred:" + r["id"], "prediction", summary,
                   r["created_at"] or "", dict(r))

    if "reflections" in include:
        for r in conn.execute("SELECT * FROM reflections ORDER BY created_at"):
            summary = f"[反思 {r['trade_date']} {r['kind']}] {_clip(r['content'], 300)}"
            add_ep("refl:" + r["id"], "reflection", summary, r["ts"] or "", dict(r))

    if "fills" in include:
        for r in conn.execute("SELECT * FROM fills ORDER BY id"):
            summary = (f"[成交 {r['trade_date']}] {r['side']} {r['code']} {r['qty']}股 "
                       f"@{r['price']}（费用 {r['commission']:.2f}）")
            add_ep(f"fill:{r['id']}", "trade", summary, f"{r['trade_date']}T15:00:00", dict(r))

    if "runs" in include:
        for r in conn.execute("SELECT * FROM runs WHERE status!='done' ORDER BY started_at"):
            summary = f"[{r['task_type']} 失败] {r['trade_date']}：{_clip(r['error'], 260)}"
            add_ep("run:" + r["id"], "run_error", summary, r["started_at"] or "", dict(r))

    # ---------------- 认知导入（不重新种入覆盖） ----------------
    id_map: dict[str, str] = {}
    # 幂等：认知类记录按 derived_from / 内容去重（episodes 已有 source_ref 去重）
    existing_nodes = {r["derived_from"]: r["id"] for r in store._conn.execute(  # noqa: SLF001
        "SELECT id, derived_from FROM nodes WHERE derived_from IS NOT NULL")}
    existing_problems = {r["question"] for r in store._conn.execute(  # noqa: SLF001
        "SELECT question FROM problems")}
    existing_quotes = {r["quote"] for r in store._conn.execute(  # noqa: SLF001
        "SELECT quote FROM evidence")}
    if "cog_nodes" in include:
        for r in conn.execute("SELECT * FROM cog_nodes ORDER BY created_at"):
            if r["id"] in existing_nodes:
                id_map[r["id"]] = existing_nodes[r["id"]]
                rep.skipped += 1
                continue
            nid = store.add_node(
                kind=_KIND_MAP.get(r["kind"], "note"),
                title=f"[导入] {r['title']}",
                claim=r["claim"] or "",
                boundary=r["boundary"] or "",
                counterexamples=r["counter_examples"] or "",
                action_implication=r["action_implication"] or "",
                derived_from=r["id"],
                status="active" if r["status"] == "active" else "superseded",
                confidence=0.6)
            id_map[r["id"]] = nid
            rep.nodes += 1
            bump("node")

    if "problems" in include:
        for r in conn.execute("SELECT * FROM problems ORDER BY opened_at"):
            q = r["title"] or r["statement"] or ""
            if q in existing_problems:
                rep.skipped += 1
                continue
            pid = store.open_problem(
                question=r["title"] or r["statement"] or "",
                contradiction=" / ".join(x for x in (r["statement"], r["gap"]) if x) or "",
                related_nodes=[id_map[i] for i in [r["id"]] if i in id_map])
            id_map[r["id"]] = pid
            rep.problems += 1
            bump("problem")

    if "explanations" in include:
        for r in conn.execute("SELECT * FROM explanations ORDER BY created_at"):
            if r["id"] in existing_nodes:
                id_map[r["id"]] = existing_nodes[r["id"]]
                rep.skipped += 1
                continue
            title = f"[解释] {_clip(r['statement'], 40)}"
            nid = store.add_node(
                kind="hypothesis", title=title, claim=r["statement"] or "",
                boundary=r["horizon"] or "",
                counterexamples=r["falsifiers"] or "",
                action_implication=r["action_diff"] or "",
                derived_from=r["id"], confidence=0.5)
            rep.nodes += 1
            bump("node")
            parent = id_map.get(r["problem_id"])
            if parent:                       # 解释挂在问题上：problem 用 edges 关联
                store.add_edge(nid, parent, "depends", "解释属于该问题")

    if "edges" in include:
        rel_map = {"abstracts": "abstracts", "supports": "supports", "refutes": "refutes",
                   "depends": "depends", "analogous": "analogous", "revises": "revises"}
        for r in conn.execute("SELECT * FROM cog_edges"):
            src, dst = id_map.get(r["src"]), id_map.get(r["dst"])
            if src and dst and r["relation"] in rel_map:
                store.add_edge(src, dst, rel_map[r["relation"]], r["note"] or "")
                rep.edges += 1
                bump("edge")

    if "evidence" in include:
        for r in conn.execute("SELECT * FROM evidence ORDER BY created_at"):
            quote = _clip(r["excerpt"] or r["title"] or "", 400)
            if quote in existing_quotes:
                rep.skipped += 1
                continue
            store.add_evidence(quote=quote,
                               as_of=r["available_at"] or r["published_at"] or "")
            rep.evidence += 1
            bump("evidence")

    conn.close()
    return rep


def _clip(text: str | None, n: int) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= n else text[:n] + "…"