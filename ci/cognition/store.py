"""认知存储：以方法论为骨架的知识体系。

与"平面记忆"的区别：
- 每条认识都要挂在**问题**上，并声明**主张/适用条件/依据/反例/行动含义**；
- 节点有版本，旧版本不删除但不再作为现行规则检索；
- 允许"支持/反驳/依赖/替代"等关系，不强迫单一父节点；
- 只有"改变了理解或行动"才升到高层，事件本身留在证据层。

SQLite 存结构，Markdown 做可读投影。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence(
  id TEXT PRIMARY KEY, kind TEXT, title TEXT, source_url TEXT, publisher TEXT,
  published_at TEXT, fetched_at TEXT, available_at TEXT, reliability TEXT,
  excerpt TEXT, content_hash TEXT, path TEXT, tags TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS problems(
  id TEXT PRIMARY KEY, title TEXT, statement TEXT, goal TEXT, phenomenon TEXT,
  existing_view TEXT, gap TEXT, observable TEXT, status TEXT, priority INTEGER,
  opened_at TEXT, updated_at TEXT, closed_at TEXT, resolution TEXT);

CREATE TABLE IF NOT EXISTS explanations(
  id TEXT PRIMARY KEY, problem_id TEXT, statement TEXT, differs_from TEXT,
  distinguishing_predictions TEXT, falsifiers TEXT, action_diff TEXT,
  horizon TEXT, status TEXT, verdict TEXT, created_at TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS cog_nodes(
  id TEXT PRIMARY KEY, kind TEXT, title TEXT, claim TEXT, problem_id TEXT,
  boundary TEXT, counter_examples TEXT, action_implication TEXT,
  evidence_ids TEXT, status TEXT, version INTEGER, supersedes TEXT,
  superseded_by TEXT, created_at TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS cog_edges(
  src TEXT, dst TEXT, relation TEXT, note TEXT, created_at TEXT,
  PRIMARY KEY(src, dst, relation));

CREATE TABLE IF NOT EXISTS cog_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, node_id TEXT, version INTEGER,
  claim TEXT, boundary TEXT, rationale TEXT, evidence_ids TEXT,
  change_kind TEXT, trigger TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS predictions(
  id TEXT PRIMARY KEY, source_kind TEXT, source_id TEXT, statement TEXT,
  check_date TEXT, criteria TEXT, status TEXT, outcome TEXT,
  evidence_id TEXT, created_at TEXT, checked_at TEXT);

CREATE TABLE IF NOT EXISTS decisions(
  id TEXT PRIMARY KEY, trade_date TEXT, kind TEXT, thesis TEXT, chosen TEXT,
  alternatives TEXT, cognitive_version TEXT, expected TEXT, falsifier TEXT,
  model_target TEXT, model_name TEXT, evidence_ids TEXT, sealed_hash TEXT,
  created_at TEXT, account TEXT DEFAULT 'alpha');

CREATE TABLE IF NOT EXISTS revision_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, node_id TEXT, from_version INTEGER,
  to_version INTEGER, change_kind TEXT, trigger TEXT, evidence_ids TEXT,
  decision_impact TEXT, note TEXT);

CREATE TABLE IF NOT EXISTS world_model(
  id TEXT PRIMARY KEY, as_of TEXT, content TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS reflections(
  id TEXT PRIMARY KEY, ts TEXT, trade_date TEXT, kind TEXT, trigger TEXT,
  content TEXT, outcome TEXT, created_at TEXT);
"""

NODE_KINDS = ("framework", "mechanism", "method", "boundary", "observation")
CHANGE_KINDS = ("within_framework", "boundary_revision", "abstraction", "reframe", "withdrawal")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _uid(prefix: str, seed: str) -> str:
    h = hashlib.sha1(f"{prefix}:{seed}:{_now()}".encode()).hexdigest()[:10]
    return f"{prefix}_{h}"


class CognitionStore:
    def __init__(self, db_path: str | Path, markdown_dir: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.md_dir = Path(markdown_dir)
        self.md_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(decisions)").fetchall()}
        if "account" not in cols:
            self.conn.execute("ALTER TABLE decisions ADD COLUMN account TEXT DEFAULT 'alpha'")

    # ---------------- evidence ----------------
    def add_evidence(self, *, title: str, excerpt: str, source_url: str = "",
                     kind: str = "web", publisher: str = "", published_at: str = "",
                     available_at: str = "", reliability: str = "unverified",
                     path: str = "", tags: Iterable[str] = (), evidence_id: str = "") -> str:
        eid = evidence_id or _uid("ev", title + excerpt[:60])
        digest = hashlib.sha256((title + excerpt).encode("utf-8")).hexdigest()
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO evidence(id,kind,title,source_url,publisher,"
                "published_at,fetched_at,available_at,reliability,excerpt,content_hash,path,"
                "tags,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (eid, kind, title[:400], source_url, publisher, published_at, _now(),
                 available_at or published_at, reliability, excerpt[:8000], digest, path,
                 json.dumps(list(tags), ensure_ascii=False), _now()))
        return eid

    def get_evidence(self, eid: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM evidence WHERE id=?", (eid,)).fetchone()
        return dict(row) if row else None

    # ---------------- problems ----------------
    def open_problem(self, *, title: str, statement: str, goal: str = "",
                     phenomenon: str = "", existing_view: str = "", gap: str = "",
                     observable: str = "", priority: int = 2) -> str:
        pid = _uid("pb", title)
        with self.conn:
            self.conn.execute(
                "INSERT INTO problems(id,title,statement,goal,phenomenon,existing_view,gap,"
                "observable,status,priority,opened_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, title[:300], statement, goal, phenomenon, existing_view, gap,
                 observable, "open", priority, _now(), _now()))
        self.export_markdown()
        return pid

    def update_problem(self, pid: str, **fields) -> None:
        allowed = {"title", "statement", "goal", "phenomenon", "existing_view", "gap",
                   "observable", "status", "priority", "resolution"}
        sets = [f"{k}=?" for k in fields if k in allowed]
        vals = [fields[k] for k in fields if k in allowed]
        if not sets:
            return
        vals.append(_now())
        with self.conn:
            self.conn.execute(f"UPDATE problems SET {', '.join(sets)}, updated_at=? WHERE id=?",
                              (*vals, pid))
        self.export_markdown()

    def close_problem(self, pid: str, resolution: str, status: str = "resolved") -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE problems SET status=?, resolution=?, closed_at=?, updated_at=? WHERE id=?",
                (status, resolution, _now(), _now(), pid))
        self.export_markdown()

    def problems(self, status: str | None = None, limit: int = 20) -> list[dict]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM problems WHERE status=? ORDER BY priority DESC, opened_at DESC LIMIT ?",
                (status, limit)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM problems ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,"
                " priority DESC, opened_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------------- competing explanations ----------------
    def add_explanation(self, *, problem_id: str, statement: str, differs_from: str = "",
                        distinguishing_predictions: list[str] | None = None,
                        falsifiers: list[str] | None = None, action_diff: str = "",
                        horizon: str = "") -> str:
        xid = _uid("ex", statement)
        with self.conn:
            self.conn.execute(
                "INSERT INTO explanations(id,problem_id,statement,differs_from,"
                "distinguishing_predictions,falsifiers,action_diff,horizon,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (xid, problem_id, statement, differs_from,
                 json.dumps(distinguishing_predictions or [], ensure_ascii=False),
                 json.dumps(falsifiers or [], ensure_ascii=False),
                 action_diff, horizon, "candidate", _now(), _now()))
        self.export_markdown()
        return xid

    def set_explanation_status(self, xid: str, status: str, verdict: str = "") -> None:
        with self.conn:
            self.conn.execute("UPDATE explanations SET status=?, verdict=?, updated_at=? WHERE id=?",
                              (status, verdict, _now(), xid))
        self.export_markdown()

    def explanations(self, problem_id: str | None = None, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM explanations WHERE 1=1"
        args: list = []
        if problem_id:
            sql += " AND problem_id=?"
            args.append(problem_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---------------- cognitive nodes ----------------
    def add_node(self, *, kind: str, title: str, claim: str, problem_id: str = "",
                 boundary: str = "", counter_examples: str = "", action_implication: str = "",
                 evidence_ids: list[str] | None = None, status: str = "active",
                 supersedes: str = "") -> str:
        if kind not in NODE_KINDS:
            raise ValueError(f"unknown node kind: {kind}")
        nid = _uid("nd", title + claim[:40])
        ev = json.dumps(evidence_ids or [], ensure_ascii=False)
        with self.conn:
            self.conn.execute(
                "INSERT INTO cog_nodes(id,kind,title,claim,problem_id,boundary,counter_examples,"
                "action_implication,evidence_ids,status,version,supersedes,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (nid, kind, title[:200], claim, problem_id, boundary, counter_examples,
                 action_implication, ev, status, 1, supersedes or None, _now(), _now()))
            self.conn.execute(
                "INSERT INTO cog_versions(node_id,version,claim,boundary,rationale,evidence_ids,"
                "change_kind,trigger,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (nid, 1, claim, boundary, "初版", ev, "within_framework", "initial", _now()))
            self.conn.execute(
                "INSERT INTO revision_log(ts,node_id,from_version,to_version,change_kind,trigger,"
                "evidence_ids,decision_impact,note) VALUES(?,?,?,?,?,?,?,?,?)",
                (_now(), nid, 0, 1, "within_framework", "new_node", ev,
                 action_implication, f"新增：{title}"))
            if supersedes:
                self.conn.execute(
                    "UPDATE cog_nodes SET status='superseded', superseded_by=?, updated_at=?"
                    " WHERE id=?", (nid, _now(), supersedes))
        self.export_markdown()
        return nid

    def revise_node(self, node_id: str, *, claim: str, boundary: str = "", rationale: str = "",
                    change_kind: str = "within_framework", trigger: str = "",
                    evidence_ids: list[str] | None = None, decision_impact: str = "") -> int:
        """修订认知节点：保留旧版本，版本号 +1，记录变化类型与理由。"""
        if change_kind not in CHANGE_KINDS:
            raise ValueError(f"unknown change_kind: {change_kind}")
        row = self.conn.execute("SELECT * FROM cog_nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            raise ValueError(f"unknown node: {node_id}")
        new_version = int(row["version"]) + 1
        ev = json.dumps(evidence_ids or [], ensure_ascii=False)
        with self.conn:
            self.conn.execute(
                "UPDATE cog_nodes SET claim=?, boundary=?, version=?, evidence_ids=?,"
                " updated_at=? WHERE id=?",
                (claim, boundary or row["boundary"], new_version, ev, _now(), node_id))
            self.conn.execute(
                "INSERT INTO cog_versions(node_id,version,claim,boundary,rationale,evidence_ids,"
                "change_kind,trigger,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (node_id, new_version, claim, boundary, rationale, ev, change_kind, trigger, _now()))
            self.conn.execute(
                "INSERT INTO revision_log(ts,node_id,from_version,to_version,change_kind,trigger,"
                "evidence_ids,decision_impact,note) VALUES(?,?,?,?,?,?,?,?,?)",
                (_now(), node_id, new_version - 1, new_version, change_kind, trigger, ev,
                 decision_impact, rationale))
        self.export_markdown()
        return new_version

    def retire_node(self, node_id: str, reason: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE cog_nodes SET status='retired', updated_at=? WHERE id=?",
                              (_now(), node_id))
            self.conn.execute(
                "INSERT INTO revision_log(ts,node_id,change_kind,trigger,note)"
                " VALUES(?,?,?,?,?)", (_now(), node_id, "withdrawal", "retire", reason))
        self.export_markdown()

    def add_edge(self, src: str, dst: str, relation: str, note: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO cog_edges(src,dst,relation,note,created_at)"
                " VALUES(?,?,?,?,?)", (src, dst, relation, note, _now()))

    def nodes(self, status: str = "active", kind: str | None = None) -> list[dict]:
        sql = "SELECT * FROM cog_nodes WHERE status=?"
        args: list = [status]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        sql += " ORDER BY kind, updated_at DESC"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---------------- predictions ----------------
    def add_prediction(self, *, statement: str, check_date: str, criteria: str,
                       source_kind: str = "decision", source_id: str = "") -> str:
        pid = _uid("pr", statement)
        with self.conn:
            self.conn.execute(
                "INSERT INTO predictions(id,source_kind,source_id,statement,check_date,criteria,"
                "status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (pid, source_kind, source_id, statement, check_date, criteria, "open", _now()))
        return pid

    def due_predictions(self, as_of: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM predictions WHERE status='open' AND check_date<=? ORDER BY check_date",
            (as_of,)).fetchall()
        return [dict(r) for r in rows]

    def check_prediction(self, pid: str, outcome: str, status: str = "checked",
                         evidence_id: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE predictions SET status=?, outcome=?, evidence_id=?, checked_at=? WHERE id=?",
                (status, outcome, evidence_id, _now(), pid))

    # ---------------- decisions (事前封存) ----------------
    def record_decision(self, *, trade_date: str, kind: str, thesis: str, chosen: str,
                        alternatives: list[dict] | None = None, cognitive_version: str = "",
                        expected: str = "", falsifier: str = "", model_target: str = "",
                        model_name: str = "", evidence_ids: list[str] | None = None,
                        decision_id: str = "", account: str = "alpha") -> str:
        did = decision_id or _uid("dc", trade_date + thesis[:40])
        payload = json.dumps({"thesis": thesis, "chosen": chosen, "alternatives": alternatives or [],
                              "cognitive_version": cognitive_version, "expected": expected,
                              "falsifier": falsifier, "trade_date": trade_date},
                             ensure_ascii=False, sort_keys=True)
        sealed = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO decisions(id,trade_date,kind,thesis,chosen,alternatives,"
                "cognitive_version,expected,falsifier,model_target,model_name,evidence_ids,"
                "sealed_hash,created_at,account) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, trade_date, kind, thesis, chosen,
                 json.dumps(alternatives or [], ensure_ascii=False), cognitive_version,
                 expected, falsifier, model_target, model_name,
                 json.dumps(evidence_ids or [], ensure_ascii=False), sealed, _now(), account))
        return did

    def recent_decisions(self, limit: int = 10, account: str | None = None) -> list[dict]:
        if account:
            rows = self.conn.execute(
                "SELECT * FROM decisions WHERE account=? ORDER BY created_at DESC LIMIT ?",
                (account, limit)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM decisions ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------------- world model / reflections ----------------
    def set_world_model(self, content: str, as_of: str = "") -> None:
        wid = f"wm_{as_of or datetime.now().strftime('%Y-%m-%d')}"
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO world_model(id,as_of,content,updated_at) VALUES(?,?,?,?)",
                (wid, as_of or datetime.now().strftime("%Y-%m-%d"), content, _now()))
        self.export_markdown()

    def world_model(self) -> dict | None:
        row = self.conn.execute("SELECT * FROM world_model ORDER BY updated_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def add_reflection(self, *, kind: str, content: str, trigger: str = "",
                       trade_date: str = "", outcome: str = "") -> str:
        rid = _uid("rf", content[:60])
        with self.conn:
            self.conn.execute(
                "INSERT INTO reflections(id,ts,trade_date,kind,trigger,content,outcome,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (rid, _now(), trade_date, kind, trigger, content, outcome, _now()))
        return rid

    def reflections(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM reflections ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------------- evolution ----------------
    def evolution(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT r.*, n.title FROM revision_log r LEFT JOIN cog_nodes n ON n.id=r.node_id"
            " ORDER BY r.ts DESC, r.id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------------- markdown projection ----------------
    def export_markdown(self) -> None:
        self._write_framework()
        self._write_problems()
        self._write_evolution()

    def _write_framework(self) -> None:
        nodes = self.nodes("active")
        lines = ["# COGNITIVE_FRAMEWORK", "",
                 f"_自动生成于 {_now()}；当前有效认识，历史版本见 COGNITIVE_EVOLUTION.md_", ""]
        if not nodes:
            lines += ["（尚未形成任何核心认识。这不是空白待填的表格，"
                      "而是等实践产生值得沉淀的认识后再写入。）", ""]
        for kind, label in (("framework", "核心框架"), ("mechanism", "机制解释"),
                            ("method", "方法与技能"), ("boundary", "适用边界"),
                            ("observation", "观察")):
            group = [n for n in nodes if n["kind"] == kind]
            if not group:
                continue
            lines += [f"## {label}", ""]
            for n in group:
                lines += [f"### {n['title']}  `{n['id']}` v{n['version']}", ""]
                lines += [n["claim"], ""]
                if n["boundary"]:
                    lines += [f"- **适用条件**：{n['boundary']}"]
                if n["counter_examples"]:
                    lines += [f"- **已知反例**：{n['counter_examples']}"]
                if n["action_implication"]:
                    lines += [f"- **行动含义**：{n['action_implication']}"]
                if n["evidence_ids"]:
                    try:
                        ev = json.loads(n["evidence_ids"])
                    except json.JSONDecodeError:
                        ev = []
                    if ev:
                        lines += [f"- **依据**：{', '.join(ev)}"]
                lines += [""]
        (self.md_dir / "COGNITIVE_FRAMEWORK.md").write_text("\n".join(lines), encoding="utf-8")

    def _write_problems(self) -> None:
        probs = self.problems(limit=50)
        lines = ["# ACTIVE_PROBLEMS", "", f"_自动生成于 {_now()}_", ""]
        if not probs:
            lines += ["（暂无。问题应当来自真实实践中的矛盾，而不是为了填表而造。）", ""]
        for p in probs:
            mark = {"open": "🟡 进行中", "resolved": "✅ 已解决",
                    "closed": "⬜ 已关闭"}.get(p["status"], p["status"])
            lines += [f"## {mark} {p['title']}  `{p['id']}`", ""]
            for label, key in (("问题陈述", "statement"), ("目标", "goal"),
                               ("现象", "phenomenon"), ("既有认识", "existing_view"),
                               ("缺口", "gap"), ("可观察反馈", "observable")):
                if p[key]:
                    lines += [f"- **{label}**：{p[key]}"]
            if p["resolution"]:
                lines += [f"- **结论**：{p['resolution']}"]
            exps = self.explanations(problem_id=p["id"])
            if exps:
                lines += ["", "**竞争性解释**：", ""]
                for e in exps:
                    lines += [f"- `{e['id']}` [{e['status']}] {e['statement']}"]
                    try:
                        preds = json.loads(e["distinguishing_predictions"] or "[]")
                    except json.JSONDecodeError:
                        preds = []
                    if preds:
                        lines += [f"    - 区分性预期：{'; '.join(preds)}"]
                    try:
                        fals = json.loads(e["falsifiers"] or "[]")
                    except json.JSONDecodeError:
                        fals = []
                    if fals:
                        lines += [f"    - 反证条件：{'; '.join(fals)}"]
                    if e["action_diff"]:
                        lines += [f"    - 行动差异：{e['action_diff']}"]
            lines += [""]
        (self.md_dir / "ACTIVE_PROBLEMS.md").write_text("\n".join(lines), encoding="utf-8")

    def _write_evolution(self) -> None:
        rows = self.evolution(limit=100)
        lines = ["# COGNITIVE_EVOLUTION", "",
                 "_认识变化史：旧 → 新、理由、依据、对决策的影响。旧版本保留，但不作为现行规则。_", ""]
        if not rows:
            lines += ["（尚未发生需要记录的认识变化。）", ""]
        for r in rows:
            lines += [f"## {r['ts']}  {r.get('title') or r['node_id']}  "
                      f"v{r['from_version']} → v{r['to_version']}  [{r['change_kind']}]", ""]
            lines += [f"- **触发**：{r['trigger'] or '—'}"]
            if r["note"]:
                lines += [f"- **理由**：{r['note']}"]
            if r["decision_impact"]:
                lines += [f"- **对决策的影响**：{r['decision_impact']}"]
            if r["evidence_ids"] and r["evidence_ids"] != "[]":
                lines += [f"- **依据**：{r['evidence_ids']}"]
            lines += [""]
        (self.md_dir / "COGNITIVE_EVOLUTION.md").write_text("\n".join(lines), encoding="utf-8")