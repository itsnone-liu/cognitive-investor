"""系统 A（记忆/认知）的存储层：**存储无上限，召回有预算**。

设计判据（用户 2026-12-06 定）：
- 记忆是动态的，**不设物理存储上限**。限制只应出现在"每次调用注入多少"这一侧：
  存储可以无限长，工作集必须有界。
- 所以本模块把两件事彻底分开：
  · 长期库（episodes / nodes / edges / evidence）—— 只增不删，无字符预算，靠归类
    （project/kind/scope）、归纳（节点从多条 episode 提炼）、抽象（node 带边界与反例）
    维持秩序；
  · 召回（recall + working set）—— 有 token 预算，按相关性/证据质量/时间有效性取舍，
    允许返回空。

为什么不用 dsh-evolve 的记忆库做 A：那是"常驻提示词快照"语义（按 kind/scope/importance
挑选后每轮注入），没有情境检索、没有结构关联、没有"被召回 vs 被采用 vs 有改善"的三段
追踪。A 需要的是**按情境召回 + 结构遍历 + 可审计的使用效果**，因此独立建库
（<root>/cognition.db），dsh-evolve 那边保持原样（它服务于我的会话，不服务于 Alpha）。

三条召回路径（方案 §8.3）：
  1. 情境相似：FTS5(BM25) + 二元组 Jaccard 融合，按当前情境取；
  2. 未结/失败：未解决 problems、被推翻的假设、未兑现预测——不问相似也要提醒；
  3. 结构邻居：命中节点的上下层/反例/替代关系（一跳到两跳），解决"措辞不同召不回"。

召回留痕（§8.3.7）：候选 → 实际注入 → 被决策引用 → 验证结果，四段分开记，
禁止用"注入次数"当成功率。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes(
  id TEXT PRIMARY KEY, source TEXT NOT NULL, source_ref TEXT,
  at TEXT NOT NULL, project TEXT, kind TEXT NOT NULL,
  summary TEXT NOT NULL, payload TEXT, tags TEXT,
  created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_ep_at ON episodes(at);
CREATE INDEX IF NOT EXISTS idx_ep_project ON episodes(project, kind);

CREATE TABLE IF NOT EXISTS nodes(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, claim TEXT NOT NULL,
  boundary TEXT, counterexamples TEXT, action_implication TEXT,
  status TEXT NOT NULL DEFAULT 'active', confidence REAL DEFAULT 0.5,
  revision INTEGER NOT NULL DEFAULT 1, parent_id TEXT,
  derived_from TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_nodes_status ON nodes(status, kind);

CREATE TABLE IF NOT EXISTS edges(
  src TEXT NOT NULL, dst TEXT NOT NULL, relation TEXT NOT NULL, note TEXT,
  created_at TEXT NOT NULL, PRIMARY KEY(src, dst, relation));

-- 认知之间的**内部结构关系**（2026-12-07）。
--
-- 实测发现（这是"记忆不该是纯粹扁平结构"的直接证据）：
-- `nodes.derived_from` 存的是**外部源系统的记录 id**（ingest.py:131 写的是
-- `cog_nodes.id`，形如 `ex_...`/`ep_...`/`nd_...`），**不是 CI 内部的认知节点 id**。
-- 实测 44 条认知的 43 个"父节点"里，**21 个 nd_ 型全部不在 nodes 表**。
-- ⇒ 认知图是**断的**，"体系性矛盾"无处表达。
--
-- 所以内部结构关系另存一张表，不复用 derived_from（那是 provenance，不是结构）：
--   relation ∈ supports / tensions / supersedes / analogy_of
--   tensions 未消解的聚集 = 认知重构的候选信号
-- 与 dsh-learning 的 cognition_rel **同构**（两边统一，避免各造一套）：
CREATE TABLE IF NOT EXISTS node_edges(
  src TEXT NOT NULL, dst TEXT NOT NULL, relation TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 0.5,
  basis TEXT,                                        -- 凭什么建立这条关系
  note TEXT,                                         -- 人话说明
  created_at TEXT NOT NULL,
  resolved_at TEXT,                                  -- 张力何时消解
  resolution TEXT,                                   -- 怎么消解的
  PRIMARY KEY(src, dst, relation));
CREATE INDEX IF NOT EXISTS idx_node_edges_tension
  ON node_edges(src) WHERE relation='tensions' AND resolved_at IS NULL;

CREATE TABLE IF NOT EXISTS evidence(
  id TEXT PRIMARY KEY, node_id TEXT, episode_id TEXT, quote TEXT,
  as_of TEXT, created_at TEXT NOT NULL);

-- ── 候选认知框架的验证档案（2026-12-09，审阅意见）────────────────────
--
-- "认知不是一条静态结论，而是一个具有自身发展历史的对象。"
--
-- 一条 candidate framework 除了 claim 之外还要记：
--   original_problem  为什么需要这个新框架
--   prior_understanding 它试图突破什么
--   new_understanding 它改变了哪些概念及关系
--   theory_source     借用了什么知识结构
--   incremental_inference 原框架无法提供的新解释或预测
--   how_to_check       怎么检验
--   boundary           当前边界
--   origin             怎么来的（induction / analogy / external）
--   state              验证状态（candidate/validating/deferred/...）
--   history            演化历史
--   decisions          B 的决定 + A 的更新结论（JSON 数组）
--
-- ⚠️ **candidate → validating 必须由系统 B 显式决定**。
-- 系统 A 不自动把任何 candidate 变成研究任务——那会产生大量低价值研究任务。
CREATE TABLE IF NOT EXISTS node_verification(
  node_id TEXT PRIMARY KEY,
  original_problem TEXT,
  prior_understanding TEXT,
  new_understanding TEXT,
  theory_source TEXT,
  incremental_inference TEXT,
  how_to_check TEXT,
  boundary TEXT,
  origin TEXT,
  state TEXT NOT NULL DEFAULT 'candidate',
  history TEXT,
  decisions TEXT,           -- JSON 数组：B 的决定 + A 的更新结论
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_node_verification_state ON node_verification(state);

-- 自证链条标记（2026-12-07，A02 修复的前置条件）：
-- 当 A 注入认知 → 模型带认知做研究 → research episode 回流 A → 再抽象成更高层认知，
-- 这个环一旦闭合，A 会把自己说过的话当独立证据加固自己，且每轮都显得"有进展"。
-- 记录"这条 episode 是带着哪些认知做出来的"，才能识别自证链条。
CREATE TABLE IF NOT EXISTS episode_inputs(
  episode_id TEXT NOT NULL, node_id TEXT NOT NULL,
  PRIMARY KEY(episode_id, node_id));

CREATE TABLE IF NOT EXISTS problems(
  id TEXT PRIMARY KEY, question TEXT NOT NULL, contradiction TEXT,
  state TEXT NOT NULL DEFAULT 'open', related_nodes TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS recall_log(
  id TEXT PRIMARY KEY, at TEXT NOT NULL, query TEXT,
  candidates TEXT, injected TEXT, used_by TEXT, outcome TEXT,
  budget_tokens INTEGER, used_tokens INTEGER);

CREATE VIRTUAL TABLE IF NOT EXISTS node_fts USING fts5(
  title, claim, boundary, counterexamples, content='nodes', content_rowid='rowid');
CREATE VIRTUAL TABLE IF NOT EXISTS episode_fts USING fts5(
  summary, content='episodes', content_rowid='rowid');
"""

RELATIONS = ("abstracts", "supports", "refutes", "depends", "analogous", "revises")

# 认知之间的**结构关系**（2026-12-07）——与 dsh-learning 的 cognition_rel 同构。
#
# 与上面 RELATIONS 的区别：RELATIONS 是「认知↔问题」的旧关系，
# 这里的是「认知↔认知」的结构关系。分开是因为它们语义不同：
# depends/supports 表达"这条认知解释哪个问题"，
# tensions/supersedes/analogy_of 表达"这两条认知之间是什么结构关系"。
NODE_RELATIONS = ("supports", "compare", "supersedes", "analogy_of")
# 2026-12-08 按审阅意见：原名 "tensions" 暗示"程序已判定这是矛盾"，
# 但程序只能判断"值得放在一起比较"，是否真矛盾要由模型判。
# 所以改名 compare——名实相符。

_WORD = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def bigrams(text: str) -> set[str]:
    """中文按字二元组，英文/数字按词——与 dsh-learning 的召回口径保持一致。"""
    toks = _WORD.findall((text or "").lower())
    out = set(toks)
    for a, b in zip(toks, toks[1:]):
        out.add(a + b)
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def estimate_tokens(text: str) -> int:
    """粗估：中文约 1.6 字符/token，英文约 4 字符/token，取折中 2 字符/token。"""
    return max(1, int(len(text or "") / 2))


def _quote_overlap(needle: str, haystack: str) -> float:
    """引用与原文的公共片段占比（0~1）。

    用来判断"这条引用是不是**转述**了原文里的内容"。
    真实模型很少逐字引用，所以除了逐字命中（由调用方判），还要能识别转述。
    算法：取引用的 4 字滑窗，看多少个出现在原文里。
    """
    blocks = {needle[i:i + 4] for i in range(0, max(1, len(needle) - 3), 2)}
    if not blocks:
        return 0.0
    hits = sum(1 for b in blocks if b in haystack)
    return hits / len(blocks)


@dataclass
class Hit:
    kind: str                 # node | episode
    id: str
    score: float
    text: str
    payload: dict = field(default_factory=dict)


class CognitionStore:
    """A 的长期库。无字符上限；所有写入只增不改（修订产生新 revision 行）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._migrate()

    # ---------------- schema migration ----------------
    def _migrate(self) -> None:
        """向后兼容的列补齐。SCHEMA 用 CREATE TABLE IF NOT EXISTS，
        老库不会自动拿到新列，所以这里补。"""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(nodes)")}
        if "self_referential" not in cols:
            self._conn.execute(
                "ALTER TABLE nodes ADD COLUMN self_referential INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()

    # ---------------- episodes ----------------
    def add_episode(self, *, source: str, kind: str, summary: str, at: str = "",
                    source_ref: str = "", project: str = "",
                    payload: dict | None = None, tags: Iterable[str] = ()) -> str:
        eid = f"ep_{uuid.uuid4().hex[:12]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO episodes(id,source,source_ref,at,project,kind,summary,payload,tags,"
                "created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (eid, source, source_ref, at or _now(), project, kind, summary,
                 json.dumps(payload or {}, ensure_ascii=False),
                 json.dumps(list(tags), ensure_ascii=False), _now()))
            self._conn.execute(
                "INSERT INTO episode_fts(rowid,summary)"
                " SELECT rowid, summary FROM episodes WHERE id=?", (eid,))
        return eid

    def episodes(self, *, project: str | None = None, kind: str | None = None,
                 limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM episodes WHERE 1=1"
        args: list[Any] = []
        if project:
            sql += " AND (project=? OR project='')"
            args.append(project)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        sql += " ORDER BY at DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._conn.execute(sql, args)]

    def episode_count(self) -> int:
        return int(self._conn.execute("SELECT count(*) FROM episodes").fetchone()[0])

    # ---------------- nodes ----------------
    def add_node(self, *, kind: str, title: str, claim: str, boundary: str = "",
                 counterexamples: str = "", action_implication: str = "",
                 parent_id: str = "", derived_from: str = "", confidence: float = 0.5,
                 status: str = "active", self_referential: bool = False) -> str:
        nid = f"nd_{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO nodes(id,kind,title,claim,boundary,counterexamples,"
                "action_implication,status,confidence,revision,parent_id,derived_from,"
                "created_at,updated_at,self_referential) VALUES(?,?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
                (nid, kind, title, claim, boundary, counterexamples, action_implication,
                 status, confidence, parent_id, derived_from, now, now,
                 1 if self_referential else 0))
            self._conn.execute(
                "INSERT INTO node_fts(rowid,title,claim,boundary,counterexamples)"
                " SELECT rowid,title,claim,boundary,counterexamples FROM nodes WHERE id=?", (nid,))
        return nid

    def revise_node(self, node_id: str, *, claim: str | None = None,
                    boundary: str | None = None, counterexamples: str | None = None,
                    action_implication: str | None = None,
                    confidence: float | None = None, reason: str = "",
                    status: str | None = None) -> str:
        """修订 = 旧行置 superseded + 新行 revision+1，旧版本不丢。

        `status` 给新行用（默认沿用 'active'）。验证生命周期里，
        一条**被修订的候选框架**必须仍是 candidate——它要靠新证据才能升 active，
        不能因为"修订过"就自动变成已确立的认知。
        """
        old = self._conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not old:
            raise ValueError(f"未知节点: {node_id}")
        nid = f"nd_{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._conn:
            self._conn.execute("UPDATE nodes SET status='superseded', updated_at=? WHERE id=?",
                               (now, node_id))
            self._conn.execute(
                "INSERT INTO nodes(id,kind,title,claim,boundary,counterexamples,"
                "action_implication,status,confidence,revision,parent_id,derived_from,"
                "created_at,updated_at,self_referential) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (nid, old["kind"], old["title"],
                 claim if claim is not None else old["claim"],
                 boundary if boundary is not None else old["boundary"],
                 counterexamples if counterexamples is not None else old["counterexamples"],
                 action_implication if action_implication is not None
                 else old["action_implication"],
                 status or "active",
                 confidence if confidence is not None else old["confidence"],
                 int(old["revision"]) + 1, old["parent_id"], node_id, now, now,
                 int(old["self_referential"]) if "self_referential" in old.keys() else 0))
            self._conn.execute(
                "INSERT INTO node_fts(rowid,title,claim,boundary,counterexamples)"
                " SELECT rowid,title,claim,boundary,counterexamples FROM nodes WHERE id=?", (nid,))
            if reason:
                self._conn.execute(
                    "INSERT INTO edges(src,dst,relation,note,created_at) VALUES(?,?,?,?,?)",
                    (nid, node_id, "revises", reason, now))
        return nid

    def retire_node(self, node_id: str, *, reason: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE nodes SET status='retired', updated_at=? WHERE id=?",
                               (_now(), node_id))
            self._conn.execute(
                "INSERT INTO edges(src,dst,relation,note,created_at) VALUES(?,?,?,?,?)",
                (node_id, node_id, "refutes", reason, _now()))

    def add_edge(self, src: str, dst: str, relation: str, note: str = "") -> None:
        if relation not in RELATIONS:
            raise ValueError(f"未知关系 {relation}（允许：{RELATIONS}）")
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO edges(src,dst,relation,note,created_at) VALUES(?,?,?,?,?)",
                (src, dst, relation, note, _now()))

    # ---------------- 认知之间的结构关系 ----------------
    def add_node_relation(self, src: str, dst: str, relation: str, *,
                          weight: float = 0.5, basis: str = "",
                          note: str = "") -> None:
        """登记一条认知之间的结构关系。

        relation 取值：supports / tensions / supersedes / analogy_of
        （与 dsh-learning 的 cognition_rel 同构——两边统一，避免各造一套。）
        """
        if relation not in NODE_RELATIONS:
            raise ValueError(f"未知关系 {relation}（允许：{NODE_RELATIONS}）")
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO node_edges(src,dst,relation,weight,basis,note,"
                "created_at,resolved_at,resolution) VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                (src, dst, relation, float(weight), basis, note, _now()))

    def node_relations(self, node_id: str, *, relation: str = "",
                       unresolved_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM node_edges WHERE (src=? OR dst=?)"
        args: list = [node_id, node_id]
        if relation:
            sql += " AND relation=?"
            args.append(relation)
        if unresolved_only:
            sql += " AND resolved_at IS NULL"
        return [dict(r) for r in self._conn.execute(sql + " ORDER BY created_at DESC", args)]

    def resolve_node_relation(self, src: str, dst: str, relation: str,
                              *, resolution: str = "") -> bool:
        """标记一条结构关系已消解（矛盾被解决：一条被推翻、边界被收窄）。

        消解的边不再参与张力聚集——否则重构候选信号会越积越多、永远触发。
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE node_edges SET resolved_at=?, resolution=? "
                "WHERE src=? AND dst=? AND relation=? AND resolved_at IS NULL",
                (_now(), resolution or None, src, dst, relation))
            return cur.rowcount > 0

    def tension_clusters(self, *, min_count: int = 2) -> list[dict]:
        """未消解张力的聚集——**认知重构的候选信号**。

        不是"失败次数够多"，而是"同一个认知与多条认知对不上"。
        这正是审阅说的"体系性矛盾"在数据层的表达。
        """
        rows = self._conn.execute(
            "SELECT src, COUNT(*) AS n FROM node_edges "
            "WHERE relation='tensions' AND resolved_at IS NULL "
            "GROUP BY src HAVING n >= ? ORDER BY n DESC",
            (int(min_count),),
        ).fetchall()
        out = []
        for r in rows:
            partners = self._conn.execute(
                "SELECT dst, weight, note FROM node_edges "
                "WHERE src=? AND relation='tensions' AND resolved_at IS NULL",
                (r["src"],),
            ).fetchall()
            out.append({"src": r["src"], "tension_count": r["n"],
                        "partners": [dict(p) for p in partners]})
        return out

    # ---------------- 自证链条 ----------------
    def record_episode_inputs(self, episode_id: str, node_ids: Iterable[str]) -> None:
        """记录"这条 episode 是带着哪些认知做出来的"。

        这是识别自证链条的前提：A 注入认知 → 模型带认知研究 → episode 回流 A →
        再抽象成更高层认知。环一旦闭合，A 会把自己的输出当独立证据。
        没有这张表就无法判定"这条候选是自己证明自己"。
        """
        ids = [str(x) for x in node_ids if x]
        if not ids:
            return
        with self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO episode_inputs(episode_id,node_id) VALUES(?,?)",
                [(episode_id, nid) for nid in ids])

    def episode_inputs(self, episode_id: str) -> list[str]:
        """这条 episode 用到的认知节点 id 列表。"""
        return [r["node_id"] for r in self._conn.execute(
            "SELECT node_id FROM episode_inputs WHERE episode_id=? ORDER BY node_id",
            (episode_id,))]

    def episode_input_map(self, episode_ids: Iterable[str]) -> dict[str, list[str]]:
        """批量取多条 episode 的输入节点，避免逐条查。"""
        ids = [str(x) for x in episode_ids if x]
        if not ids:
            return {}
        out: dict[str, list[str]] = {eid: [] for eid in ids}
        marks = ",".join("?" * len(ids))
        for r in self._conn.execute(
                f"SELECT episode_id,node_id FROM episode_inputs WHERE episode_id IN ({marks})",
                ids):
            out.setdefault(r["episode_id"], []).append(r["node_id"])
        return out

    def derived_from_ids(self, node_ids: Iterable[str]) -> dict[str, list[str]]:
        """给定候选节点，返回每个节点实际依赖的 episode id 列表。

        `nodes.derived_from` 存的是逗号拼接的多 ID，读的时候必须逐 ID 拆开——
        直接按整串比较会永远匹配不上单条 episode（A05 的根因）。
        """
        out: dict[str, list[str]] = {}
        for nid in node_ids:
            row = self._conn.execute(
                "SELECT derived_from FROM nodes WHERE id=?", (nid,)).fetchone()
            if not row or not row["derived_from"]:
                out[nid] = []
                continue
            parts = [p.strip() for p in str(row["derived_from"]).split(",") if p.strip()]
            out[nid] = parts
        return out

    def episode_times(self, episode_ids: Iterable[str]) -> dict[str, str]:
        """批量取 episode 的 at 时间（跨轮验证要靠它判断先后）。"""
        ids = [str(x) for x in episode_ids if x]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return {r["id"]: (r["at"] or "") for r in self._conn.execute(
            f"SELECT id,at FROM episodes WHERE id IN ({marks})", ids)}

    def nodes_derived_from_any(self, episode_ids: Iterable[str]) -> list[str]:
        """返回派生自这些 episode 中任意一条的节点 id。

        自证链条判定用。`derived_from` 存的是逗号拼接串，所以必须逐条匹配
        （等值比较永远匹配不上多 ID 的情况）。
        """
        ids = [str(x) for x in episode_ids if x]
        if not ids:
            return []
        out: list[str] = []
        for eid in ids:
            for r in self._conn.execute(
                    "SELECT id FROM nodes WHERE derived_from IS NOT NULL"
                    " AND (derived_from=? OR derived_from LIKE ? OR derived_from LIKE ?"
                    " OR derived_from LIKE ?)",
                    (eid, f"{eid},%", f"%,{eid}", f"%,{eid},%")):
                if r["id"] not in out:
                    out.append(r["id"])
        return out

    def node_ancestor_episodes(self, node_id: str, *, depth: int = 6) -> list[str]:
        """返回这个认知节点的祖先 episode id 列表。

        `derived_from` 存的是逗号拼接串，内容可能是：
        - episode id（`ep_...`）—— 节点从这些经历抽象而来；
        - 节点 id（`nd_...`）—— 修订产生的新节点把旧节点 id 记在这里
          （见 `revise_node`），需要继续往上走。

        自证链条判定用：某个认知节点"知情"于一条经历，而这条经历的祖先经历
        与待晋升的证据组同题 → 这组证据在自我印证。
        """
        seen_nodes: set[str] = set()
        out: list[str] = []
        frontier = [node_id]
        for _ in range(max(0, depth)):
            nxt: list[str] = []
            for nid in frontier:
                if nid in seen_nodes:
                    continue
                seen_nodes.add(nid)
                row = self._conn.execute(
                    "SELECT derived_from FROM nodes WHERE id=?", (nid,)).fetchone()
                if not row or not row["derived_from"]:
                    continue
                for part in str(row["derived_from"]).split(","):
                    part = part.strip()
                    if not part:
                        continue
                    if part.startswith("ep_"):
                        if part not in out:
                            out.append(part)
                    elif part.startswith("nd_"):
                        nxt.append(part)
            if not nxt:
                break
            frontier = nxt
        return out

    def episodes_by_ids(self, episode_ids: Iterable[str]) -> list[dict]:
        """按 id 批量取 episode（保持传入顺序）。"""
        ids = [str(x) for x in episode_ids if x]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = {r["id"]: dict(r) for r in self._conn.execute(
            f"SELECT * FROM episodes WHERE id IN ({marks})", ids)}
        return [rows[i] for i in ids if i in rows]

    def node(self, node_id: str) -> dict | None:
        r = self._conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        return dict(r) if r else None

    # ── 验证档案（2026-12-09，审阅意见）─────────────────────────────
    # 一条 candidate framework 的"发展历史"存在这里，不在 nodes 表——
    # nodes 的列各有用途（claim/boundary/...），档案是另一个维度。

    def save_verification(self, node_id: str, record: dict) -> None:
        """存（覆盖）一条认知的验证档案。"""
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO node_verification(node_id,original_problem,prior_understanding,"
                "new_understanding,theory_source,incremental_inference,how_to_check,"
                "boundary,origin,state,history,decisions,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET "
                "original_problem=excluded.original_problem,"
                "prior_understanding=excluded.prior_understanding,"
                "new_understanding=excluded.new_understanding,"
                "theory_source=excluded.theory_source,"
                "incremental_inference=excluded.incremental_inference,"
                "how_to_check=excluded.how_to_check,boundary=excluded.boundary,"
                "origin=excluded.origin,state=excluded.state,history=excluded.history,"
                "decisions=excluded.decisions,updated_at=excluded.updated_at",
                (node_id,
                 record.get("original_problem", ""), record.get("prior_understanding", ""),
                 record.get("new_understanding", ""), record.get("theory_source", ""),
                 record.get("incremental_inference", ""), record.get("how_to_check", ""),
                 record.get("boundary", ""), record.get("origin", ""),
                 record.get("state", "candidate"), record.get("history", ""),
                 json.dumps(record.get("decisions", []), ensure_ascii=False),
                 record.get("created_at", now), now),
            )

    def load_verification(self, node_id: str) -> dict | None:
        """读一条认知的验证档案（decisions 已解析成列表）。"""
        r = self._conn.execute(
            "SELECT * FROM node_verification WHERE node_id=?", (node_id,)).fetchone()
        if not r:
            return None
        out = dict(r)
        try:
            out["decisions"] = json.loads(out.get("decisions") or "[]")
        except (TypeError, ValueError):
            out["decisions"] = []
        return out

    def verifications(self, *, state: str | None = None,
                      limit: int = 100) -> list[dict]:
        """列出验证档案（系统 B 用它判断"哪条值得研究"）。"""
        sql = "SELECT * FROM node_verification WHERE 1=1"
        args: list = []
        if state:
            sql += " AND state=?"
            args.append(state)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(limit)
        out = []
        for r in self._conn.execute(sql, args):
            d = dict(r)
            try:
                d["decisions"] = json.loads(d.get("decisions") or "[]")
            except (TypeError, ValueError):
                d["decisions"] = []
            out.append(d)
        return out

    def set_node_status(self, node_id: str, status: str) -> None:
        """改节点状态（验证结论落地时用：supported→active / refuted→retired）。"""
        with self._conn:
            self._conn.execute("UPDATE nodes SET status=?, updated_at=? WHERE id=?",
                               (status, _now(), node_id))

    def nodes(self, *, status: str | None = "active", kind: str | None = None,
              limit: int = 200) -> list[dict]:
        sql, args = "SELECT * FROM nodes WHERE 1=1", []
        if status:
            sql += " AND status=?"
            args.append(status)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        sql += " ORDER BY revision DESC, updated_at DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._conn.execute(sql, args)]

    def neighbors(self, node_id: str, *, depth: int = 1) -> list[dict]:
        """结构邻居：出走边与入边都算，一跳默认、可两跳。"""
        seen: set[str] = {node_id}
        frontier = [node_id]
        out: list[dict] = []
        for _ in range(max(1, depth)):
            nxt: list[str] = []
            for nid in frontier:
                for r in self._conn.execute(
                        "SELECT src,dst,relation,note FROM edges WHERE src=? OR dst=?",
                        (nid, nid)):
                    other = r["dst"] if r["src"] == nid else r["src"]
                    if other in seen:
                        continue
                    seen.add(other)
                    row = self.node(other)
                    if row:
                        out.append({**row, "via": r["relation"], "from": nid})
                        nxt.append(other)
            frontier = nxt
        return out

    def find_quote_source(self, quote: str, episode_ids: Iterable[str]) -> tuple[str, bool]:
        """找出真正包含这条引用的那条 episode。

        2026-12-07 修审阅 #4：证据引用必须能回到**具体**的一条经历，
        且要核验引用内容确实出自那里（旧实现统一绑 span[0]，不核验）。

        匹配分两档：
        - **逐字命中**：引用原文出现在 episode 文本里（最硬）
        - **近似命中**：引用是模型的转述（去掉空白后有足够长的公共片段）
          ——真实模型很少逐字引用，完全用逐字标准会误杀绝大多数真引用

        @returns (episode_id, 是否逐字命中)；找不到返回 ("", False)
        """
        needle = " ".join(str(quote or "").split())
        if not needle:
            return "", False
        probe = needle[:24]
        best_id, best_score, best_exact = "", 0.0, False
        for eid in episode_ids:
            text = " ".join(self.episode_text(eid).split())
            if not text:
                continue
            if probe and probe in text:
                return eid, True                      # 逐字命中，直接定
            score = _quote_overlap(needle, text)
            if score > best_score:
                best_id, best_score, best_exact = eid, score, False
        # 阈值 0.45：公共片段要占引用的一半以上才算"确实出自那里"
        return (best_id, best_exact) if best_score >= 0.45 else ("", False)

    # ---------------- 证据 / 问题 ----------------
    def episode_text(self, episode_id: str) -> str:
        """取一条 episode 的可引用文本（summary + payload 里的结论/学习/证据/工具参数）。

        证据引用必须能回到**原文**，否则"引用"只是装饰（审阅 A03）。
        """
        row = self._conn.execute(
            "SELECT summary, payload FROM episodes WHERE id = ?", (episode_id,)).fetchone()
        if not row:
            return ""
        parts = [str(row["summary"] or "")]
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            for key in ("learned", "conclusion", "open_question"):
                if payload.get(key):
                    parts.append(str(payload[key]))
            for call in (payload.get("tool_calls") or [])[:6]:
                if isinstance(call, dict):
                    parts.append(str(call.get("args") or ""))
        return "\n".join(parts)

    def add_evidence(self, *, quote: str, node_id: str = "", episode_id: str = "",
                     as_of: str = "") -> str:
        eid = f"ev_{uuid.uuid4().hex[:10]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO evidence(id,node_id,episode_id,quote,as_of,created_at)"
                " VALUES(?,?,?,?,?,?)", (eid, node_id, episode_id, quote, as_of, _now()))
        return eid

    def evidence_for(self, node_id: str) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT e.*, ep.summary AS episode_summary, ep.at AS episode_at"
            " FROM evidence e LEFT JOIN episodes ep ON ep.id=e.episode_id"
            " WHERE e.node_id=? ORDER BY e.created_at DESC", (node_id,))]

    def open_problem(self, *, question: str, contradiction: str = "",
                     related_nodes: Iterable[str] = ()) -> str:
        pid = f"pb_{uuid.uuid4().hex[:10]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO problems(id,question,contradiction,state,related_nodes,"
                "created_at,updated_at) VALUES(?,?,?,'open',?,?,?)",
                (pid, question, contradiction,
                 json.dumps(list(related_nodes), ensure_ascii=False), _now(), _now()))
        return pid

    def problems(self, *, state: str = "open", limit: int = 20) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM problems WHERE state=? ORDER BY created_at DESC LIMIT ?",
            (state, limit))]

    # ---------------- 召回 ----------------
    def search_nodes(self, query: str, *, limit: int = 10,
                     status: str | None = "active") -> list[Hit]:
        """候选生成 = 词面命中（LIKE/FTS），排序 = 二元组 Jaccard + 版本权重。

        不用 FTS 做主路径：FTS5 的 unicode61 把整段中文当一个 token，逐字查询召不回；
        LIKE+bigram 对中文更稳，FTS 只在英文/数字命中有用时作为补充。
        """
        q = (query or "").strip()
        if not q:
            return []
        cands = self._candidates("nodes", ("title", "claim"), q, limit * 4)
        qb = bigrams(q)
        hits: list[Hit] = []
        for r in cands:
            if status and r["status"] != status:
                continue
            text = f"{r['title']}\n{r['claim']}"
            score = 0.75 * jaccard(qb, bigrams(text)) + 0.25 * min(1.0, int(r["revision"]) / 3)
            if score <= 0:
                continue
            hits.append(Hit("node", r["id"], round(score, 4), text, dict(r)))
        hits.sort(key=lambda h: -h.score)
        return hits[:limit]

    def search_episodes(self, query: str, *, limit: int = 10,
                        project: str | None = None) -> list[Hit]:
        q = (query or "").strip()
        if not q:
            return []
        cands = self._candidates("episodes", ("summary",), q, limit * 4)
        qb = bigrams(q)
        hits: list[Hit] = []
        for r in cands:
            if project and r["project"] not in ("", project):
                continue
            score = jaccard(qb, bigrams(r["summary"]))
            if score <= 0:
                continue
            hits.append(Hit("episode", r["id"], round(score, 4), r["summary"], dict(r)))
        hits.sort(key=lambda h: -h.score)
        return hits[:limit]

    def _candidates(self, table: str, cols: tuple[str, ...], query: str,
                    limit: int) -> list[sqlite3.Row]:
        """词面候选：按空白/标点切成 term，任一列 LIKE 命中即入候选。"""
        terms = [t for t in re.split(r"[\s,，。；;：:、/\|()（）\[\]{}]+", query) if t]
        if not terms:
            terms = [query]
        where = " OR ".join(f"{' OR '.join(f'{c} LIKE ?' for c in cols)}" for _ in terms)
        args: list[Any] = []
        for t in terms:
            args.extend([f"%{t}%"] * len(cols))
        sql = f"SELECT * FROM {table} WHERE {where} LIMIT ?"
        try:
            return self._conn.execute(sql, (*args, limit)).fetchall()
        except sqlite3.OperationalError:
            return []

    def recall(self, query: str, *, budget_tokens: int = 4000, project: str = "",
               include_open_problems: bool = True, depth: int = 1) -> dict:
        """三条路径合并 + 结构扩展 + 预算裁剪。返回结构化结果并留痕。"""
        budget = max(200, int(budget_tokens))
        picked: list[dict] = []
        used = 0
        dropped = 0

        def _take(item: dict, cost: int) -> bool:
            nonlocal used, dropped
            if used + cost > budget:
                dropped += 1
                return False
            picked.append(item)
            used += cost
            return True

        # 路径 1：情境相似（节点优先，其次经历）
        node_hits = self.search_nodes(query, limit=8)
        ep_hits = self.search_episodes(query, limit=6, project=project)

        # 路径 3 的种子：相似度最高的节点，向下/向上扩一跳
        neighbor_ids: set[str] = set()
        for h in node_hits[:2]:
            for nb in self.neighbors(h.id, depth=depth):
                if nb["id"] in neighbor_ids:
                    continue
                neighbor_ids.add(nb["id"])
                text = f"{nb['title']}\n{nb['claim']}"
                node_hits.append(Hit("node", nb["id"], round(h.score * 0.7, 4), text, nb))
        node_hits.sort(key=lambda h: -h.score)

        for h in node_hits:
            body = self._render_node(h.payload)
            if _take({"kind": "node", "id": h.id, "text": body,
                      "score": h.score, "title": h.payload.get("title", "")},
                     estimate_tokens(body)):
                continue

        # 路径 2：未结问题与被推翻的东西——不问相似也要提醒（预算内优先于经历）
        if include_open_problems and (node_hits or ep_hits):
            for p in self.problems(limit=5):
                body = f"[未解问题] {p['question']}" + (
                    f"\n矛盾：{p['contradiction']}" if p["contradiction"] else "")
                _take({"kind": "problem", "id": p["id"], "text": body, "score": 1.0}, estimate_tokens(body))

        for h in ep_hits:
            body = f"[经历 {h.payload.get('at','')[:10]}] {h.text}"
            _take({"kind": "episode", "id": h.id, "text": body, "score": h.score},
                  estimate_tokens(body))

        log_id = f"rl_{uuid.uuid4().hex[:10]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO recall_log(id,at,query,candidates,injected,used_by,outcome,"
                "budget_tokens,used_tokens) VALUES(?,?,?,?,?,?,?,?,?)",
                (log_id, _now(), query,
                 json.dumps([{"kind": h.kind, "id": h.id, "score": h.score}
                             for h in node_hits + ep_hits][:20], ensure_ascii=False),
                 json.dumps([p["id"] for p in picked], ensure_ascii=False),
                 "", "", budget, used))
        # 注入的认知节点 id：自证链条判定要用（"这条经历是带着哪些认知做出来的"）
        injected_nodes = [p["id"] for p in picked if p.get("kind") == "node"]
        return {"query": query, "items": picked, "used_tokens": used,
                "budget_tokens": budget, "log_id": log_id,
                "injected_nodes": injected_nodes,
                "dropped": dropped, "truncated": dropped > 0}

    def mark_used(self, log_id: str, *, used_by: str = "", outcome: str = "") -> None:
        """记录"被决策引用"与"事后验证结果"——与"被注入"分开统计。"""
        with self._conn:
            self._conn.execute("UPDATE recall_log SET used_by=?, outcome=? WHERE id=?",
                               (used_by, outcome, log_id))

    @staticmethod
    def _render_node(row: dict) -> str:
        parts = [f"[{row.get('kind','?')}] {row.get('title','')}：{row.get('claim','')}"]
        if row.get("boundary"):
            parts.append(f"  适用条件：{row['boundary']}")
        if row.get("counterexamples"):
            parts.append(f"  反例：{row['counterexamples']}")
        if row.get("action_implication"):
            parts.append(f"  行动含义：{row['action_implication']}")
        return "\n".join(parts)

    def stats(self) -> dict:
        q = lambda s: int(self._conn.execute(s).fetchone()[0])  # noqa: E731
        return {"nodes_active": q("SELECT count(*) FROM nodes WHERE status='active'"),
                "nodes_all": q("SELECT count(*) FROM nodes"),
                "episodes": q("SELECT count(*) FROM episodes"),
                "edges": q("SELECT count(*) FROM edges"),
                "evidence": q("SELECT count(*) FROM evidence"),
                "open_problems": q("SELECT count(*) FROM problems WHERE state='open'"),
                "recalls": q("SELECT count(*) FROM recall_log")}


def _fts_query(text: str) -> str:
    """把自由文本变成安全的 FTS5 查询：按词/字拆开，OR 连接，避免语法错误。"""
    toks = [t for t in _WORD.findall(text or "") if len(t) >= 1][:40]
    if not toks:
        return '""'
    return " OR ".join(f'"{t}"' for t in toks)