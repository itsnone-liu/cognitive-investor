"""系统 B（分级目标）的存储与生命周期：根目标只读，派生目标自建、可修订、可淘汰。

用户 2026-12-06 定的两条：
1. B **要有注入**——根目标 + 当前激活的目标分支每轮进上下文（预算 0.5–2k token），
   否则目标只活在数据库里，不驱动行动。
2. B 是**动态分级**的——Agent 自己提出、分解、合并、暂停、淘汰；用户只控制根目标
   与授权约束。

与 A 的边界（方案 §4）：目标提出问题，认知判断证据。目标**不能**裁定事实，也不
决定"什么算证据"；反过来，认知修订可以让旧目标失去价值，也可以生出新目标。

有效性门槛（§9.2，缺一即视为无效目标，propose 直接拒）：
- `why_contributes`：到根目标的贡献路径
- `cognition_refs`：引用了 A 的哪几条认知（不许凭空想目标）
- `falsifier_or_retire_condition`：什么情况下应该退役
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS goals(
  id TEXT PRIMARY KEY, root_id TEXT NOT NULL, parent_ids TEXT, title TEXT NOT NULL,
  desired_state TEXT NOT NULL, why_contributes TEXT NOT NULL,
  cognition_refs TEXT NOT NULL, falsifier_or_retire TEXT NOT NULL,
  uncertainty TEXT, dependencies TEXT, review_condition TEXT,
  expected_cost TEXT, priority_rationale TEXT,
  status TEXT NOT NULL DEFAULT 'proposed', revision INTEGER NOT NULL DEFAULT 1,
  last_review_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);

CREATE TABLE IF NOT EXISTS goal_events(
  id TEXT PRIMARY KEY, goal_id TEXT NOT NULL, action TEXT NOT NULL, reason TEXT,
  cognition_refs TEXT, evidence_refs TEXT, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_events_goal ON goal_events(goal_id, at);

CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, goal_id TEXT, objective TEXT NOT NULL, constraints TEXT,
  budget_tokens INTEGER, expected_artifact TEXT, checkpoint TEXT,
  status TEXT NOT NULL DEFAULT 'pending', run_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""

STATUSES = ("proposed", "active", "blocked", "suspended", "achieved", "retired")
ACTIONS = ("propose", "activate", "suspend", "block", "resume", "achieve", "retire",
           "decompose", "merge", "review", "revise", "reparent")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def estimate_tokens(text: str) -> int:
    return max(1, int(len(text or "") / 2))


class GoalError(ValueError):
    """目标层拒绝：语义不合规（缺贡献路径/认知引用/退役条件）或结构非法（环路）。"""


class GoalStore:
    def __init__(self, db_path: str | Path, *, root_goal: dict[str, Any]) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.commit()
        if not root_goal.get("id"):
            raise GoalError("根目标必须有 id")
        self._root = dict(root_goal)          # 只读副本；不落库、不可由模型修改
        # 由 runtime 注入：判断某个认知 id 是否真实存在（防"引用幻觉"）
        self.ref_validator: Callable[[str], bool] | None = None
        # 2026-12-07 修 B05：认知引用的**状态**校验器。
        # 原先只有 ref_validator（验存在），于是目标可以引用 candidate（候选）
        # 认知——拿没确立的判断当已确立用，目标建在沙上。
        # 这个校验器返回该认知的 status；GoalStore 据此决定是否拒收。
        self.ref_status: Callable[[str], str | None] | None = None
        # 允许引用哪些状态的认知（默认只允许 active）。
        # superseded/retired 是历史版本，不该支撑新目标；
        # candidate 是"尚未确立"，也拒（要引就引 active）。
        self.allowed_ref_statuses: tuple[str, ...] = ("active",)

    # ---------------- 根目标 ----------------
    def root(self) -> dict[str, Any]:
        return dict(self._root)

    # ---------------- 提出 / 变更 ----------------
    def propose(self, *, title: str, desired_state: str, why_contributes: str,
                cognition_refs: Iterable[str], falsifier_or_retire: str,
                parent_ids: Iterable[str] = (), uncertainty: str = "",
                dependencies: Iterable[str] = (), review_condition: str = "",
                expected_cost: str = "", priority_rationale: str = "",
                activate: bool = False, purpose: str = "investigate") -> str:
        """提出派生目标。缺贡献路径/认知引用/退役条件 → 直接拒（不是警告）。

        `purpose` 决定**认知引用的状态门槛**（修 B05）：
          "investigate"（默认）——研究/验证一个假设。允许引用 candidate 认知：
            ✓ 因为存在尚未验证的假设，所以建立研究目标去验证它
          "act"——据以决策/交易。只允许 active 认知：
            ✗ 不允许因为存在一个候选假设，就把它当作已经成立的认识采取行动
        """
        missing = [k for k, v in (("why_contributes", why_contributes),
                                  ("falsifier_or_retire", falsifier_or_retire)) if not (v or "").strip()]
        refs = [r for r in cognition_refs if r]
        if missing:
            raise GoalError(f"无效目标：缺少 {missing}；目标必须能说明「为什么值得做」和「何时该退」")
        self._validate_cognition_refs(refs, purpose=purpose)
        parents = [p for p in parent_ids if p]
        for p in parents:
            if not self.goal(p):
                raise GoalError(f"父目标不存在: {p}")
        gid = f"gl_{uuid.uuid4().hex[:10]}"
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO goals(id,root_id,parent_ids,title,desired_state,why_contributes,"
                "cognition_refs,falsifier_or_retire,uncertainty,dependencies,review_condition,"
                "expected_cost,priority_rationale,status,revision,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (gid, self._root["id"], json.dumps(parents, ensure_ascii=False), title,
                 desired_state, why_contributes, json.dumps(refs, ensure_ascii=False),
                 falsifier_or_retire, uncertainty, json.dumps(list(dependencies), ensure_ascii=False),
                 review_condition, expected_cost, priority_rationale,
                 "active" if activate else "proposed", now, now))
        self._log(gid, "propose", priority_rationale or why_contributes, refs)
        if parents:
            self._check_acyclic(gid)
        return gid

    def set_status(self, goal_id: str, status: str, *, reason: str = "") -> None:
        if status not in STATUSES:
            raise GoalError(f"未知状态 {status}（允许：{STATUSES}）")
        row = self.goal(goal_id)
        if not row:
            raise GoalError(f"未知目标: {goal_id}")
        if row["status"] == "retired" and status != "retired":
            raise GoalError("已退役目标不能复活；请新建目标并注明替代关系")
        with self._conn:
            self._conn.execute("UPDATE goals SET status=?, updated_at=? WHERE id=?",
                               (status, _now(), goal_id))
        action = {"active": "activate", "suspended": "suspend", "blocked": "block",
                  "achieved": "achieve", "retired": "retire"}.get(status, "review")
        self._log(goal_id, action, reason)

    def retire(self, goal_id: str, *, reason: str, evidence_refs: Iterable[str] = ()) -> None:
        if not (reason or "").strip():
            raise GoalError("退役必须写理由（失败证据也是知识，A 会收）")
        self.set_status(goal_id, "retired", reason=reason)
        self._log(goal_id, "retire", reason, [], evidence_refs)

    def review(self, goal_id: str, *, note: str = "") -> None:
        with self._conn:
            self._conn.execute("UPDATE goals SET last_review_at=?, updated_at=? WHERE id=?",
                               (_now(), _now(), goal_id))
        self._log(goal_id, "review", note)

    def merge(self, source_ids: Iterable[str], *, into: str, reason: str = "") -> None:
        """合并目标：把源目标标记退役并记 merge 事件，不删记录。"""
        for sid in source_ids:
            if sid == into:
                continue
            self.set_status(sid, "retired", reason=f"合并到 {into}：{reason}")
            self._log(sid, "merge", f"merged into {into}: {reason}")

    # ---------------- 修订 ----------------
    def _validate_cognition_refs(self, refs: list[str], *, purpose: str = "investigate") -> None:
        """校验认知引用：存在性 + 状态门槛。与 propose / revise 共用同一口径。

        不另写一套口径——所有路径（提出、修订）都走这里。
        """
        if not refs:
            raise GoalError("无效目标：cognition_refs 为空——目标必须引用 A 的认知，"
                            "否则就是模型凭空想出来的任务清单")
        if self.ref_validator is not None:
            bad = [r for r in refs if not self.ref_validator(r)]
            if bad:
                raise GoalError(f"无效目标：引用了不存在的认知 {bad}——引用必须来自 A 的真实节点")
        # 2026-12-07 修 B05（按审阅意见改）：**引用状态与引用用途要分开看**。
        #
        # 旧实现：只有 active 的认知能支撑目标（allowed_ref_statuses = ("active",)）。
        # 问题：它把两件事混为一谈了——
        #   ✓ 因为存在尚未验证的假设，所以建立研究目标去验证它   ← 应该允许
        #   ✗ 因为存在一个候选假设，所以把它当作已经成立的认识采取行动  ← 应该拒绝
        #
        # 很多有价值的研究恰恰是为了验证一个尚未成立的假设。所以现在按**用途**区分：
        #   purpose="investigate"（研究/验证一个假设）→ 允许引用 candidate
        #   purpose="act"（据以决策/交易）          → 只允许 active
        allowed = self.allowed_ref_statuses
        if purpose == "act":
            allowed = ("active",)
        else:
            allowed = tuple(dict.fromkeys(("active", "candidate"))) + tuple(
                s for s in allowed if s not in ("active", "candidate"))
        if self.ref_status is not None:
            wrong = []
            for r in refs:
                status = self.ref_status(r)
                if status is not None and status not in allowed:
                    wrong.append(f"{r}({status})")
            if wrong:
                raise GoalError(
                    f"无效目标：引用了未确立的认知 {wrong}——"
                    f"purpose={purpose} 时只允许 {'/'.join(allowed)}"
                    f"（candidate 是候选、superseded/retired 是历史版本）")

    def revise(self, goal_id, *, title=None, desired_state=None, why_contributes=None,
               falsifier_or_retire=None, cognition_refs=None, uncertainty=None,
               dependencies=None, review_condition=None, expected_cost=None,
               reason="", evidence_refs=()) -> dict:
        """修订一个已有目标的可变字段。至少提供一个要改的字段。

        cognition_refs 给了就**替换**（不是追加），且会经过与 propose 相同的
        引用校验（purpose="investigate" 口径，允许 active + candidate）。
        已退役目标不能修订（与 set_status 一致：退役不复活）。
        """
        # 1. 收集要改的字段——纯文本字段直接入 updates，JSON 字段先序列化
        updates: dict[str, Any] = {}
        for key, val in (("title", title), ("desired_state", desired_state),
                         ("why_contributes", why_contributes),
                         ("falsifier_or_retire", falsifier_or_retire),
                         ("uncertainty", uncertainty),
                         ("review_condition", review_condition),
                         ("expected_cost", expected_cost)):
            if val is not None:
                updates[key] = val
        if dependencies is not None:
            updates["dependencies"] = json.dumps(list(dependencies), ensure_ascii=False)
        # cognition_refs 特殊处理：要校验
        new_cognition_refs: list[str] | None = None
        if cognition_refs is not None:
            new_cognition_refs = [r for r in cognition_refs if r]
            self._validate_cognition_refs(new_cognition_refs, purpose="investigate")
            updates["cognition_refs"] = json.dumps(new_cognition_refs, ensure_ascii=False)

        if not updates:
            raise GoalError("没有任何要修订的字段")

        # 2. 查现有记录，做前置检查
        row = self.goal(goal_id)
        if not row:
            raise GoalError(f"未知目标: {goal_id}")
        if row["status"] == "retired":
            raise GoalError("已退役目标不能复活；请新建目标并注明替代关系")

        # 3. 写库：revision +1，刷新 updated_at
        updates["revision"] = row["revision"] + 1
        updates["updated_at"] = _now()
        set_clause = ", ".join(f"{k}=?" for k in updates)
        values = list(updates.values()) + [goal_id]
        with self._conn:
            self._conn.execute(f"UPDATE goals SET {set_clause} WHERE id=?", values)

        # 4. 记事件
        self._log(goal_id, "revise", reason,
                  cognition_refs=new_cognition_refs if cognition_refs is not None
                  else row.get("cognition_refs", []),
                  evidence_refs=evidence_refs)

        return self.goal(goal_id)  # type: ignore[return-value]

    def reparent(self, goal_id, *, parent_ids, reason="") -> dict:
        """改变一个目标的父目标集合。先验存在、反身，再在事务内写候选值→验环→提交或回滚。"""
        row = self.goal(goal_id)
        if not row:
            raise GoalError(f"未知目标: {goal_id}")

        parents = [p for p in parent_ids if p]
        # 不能把自己当自己的父
        if goal_id in parents:
            raise GoalError("目标不能以自己为父目标")
        # 每个父必须存在
        for p in parents:
            if not self.goal(p):
                raise GoalError(f"父目标不存在: {p}")

        # 先在内存里算好候选值，在事务内写库→验证无环→提交（有环则自动回滚）。
        # _check_acyclic 只抛不恢复，所以必须在事务里先写再验——顺序不能反。
        candidate_json = json.dumps(parents, ensure_ascii=False)
        with self._conn:
            self._conn.execute("UPDATE goals SET parent_ids=?, updated_at=? WHERE id=?",
                               (candidate_json, _now(), goal_id))
            self._check_acyclic(goal_id)

        self._log(goal_id, "reparent", reason)
        return self.goal(goal_id)  # type: ignore[return-value]

    # ---------------- 查询 ----------------
    def goal(self, goal_id: str) -> dict | None:
        r = self._conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
        return self._as_dict(r) if r else None

    def goals(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        sql, args = "SELECT * FROM goals WHERE 1=1", []
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(limit)
        return [self._as_dict(r) for r in self._conn.execute(sql, args)]

    def children(self, goal_id: str) -> list[dict]:
        out = []
        for g in self.goals(status=None, limit=500):
            if goal_id in (g["parent_ids"] or []):
                out.append(g)
        return out

    def orphans(self) -> list[dict]:
        """孤儿：父目标全部退役/不存在的活动目标——需要重建或退役。"""
        live = {g["id"] for g in self.goals(status="active")}
        out = []
        for g in self.goals(status="active"):
            parents = g["parent_ids"] or []
            if parents and not any(p in live for p in parents):
                out.append(g)
        return out

    def events(self, goal_id: str | None = None, limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM goal_events"
        args: list[Any] = []
        if goal_id:
            sql += " WHERE goal_id=?"
            args.append(goal_id)
        sql += " ORDER BY at DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._conn.execute(sql, args)]

    # ---------------- 任务 ----------------
    def add_task(self, *, objective: str, goal_id: str = "", constraints: str = "",
                 budget_tokens: int = 0, expected_artifact: str = "") -> str:
        if goal_id and not self.goal(goal_id):
            raise GoalError(f"未知目标: {goal_id}")
        tid = f"tk_{uuid.uuid4().hex[:10]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO tasks(id,goal_id,objective,constraints,budget_tokens,"
                "expected_artifact,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,'pending',?,?)",
                (tid, goal_id, objective, constraints, budget_tokens, expected_artifact,
                 _now(), _now()))
        return tid

    def set_task_status(self, task_id: str, status: str, *, note: str = "") -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE tasks SET status=?, checkpoint=coalesce(nullif(?,''),checkpoint),"
                " updated_at=? WHERE id=?", (status, note, _now(), task_id))

    def tasks(self, *, status: str | None = None, goal_id: str | None = None,
              limit: int = 50) -> list[dict]:
        sql, args = "SELECT * FROM tasks WHERE 1=1", []
        if status:
            sql += " AND status=?"
            args.append(status)
        if goal_id:
            sql += " AND goal_id=?"
            args.append(goal_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._conn.execute(sql, args)]

    # ---------------- 注入 ----------------
    def injection(self, *, budget_tokens: int = 1500, max_goals: int = 6) -> dict:
        """把根目标 + 当前激活分支压进上下文（默认 ≤1.5k token）。

        没有激活目标时**就是只有根目标**——空不是缺陷，"今天没有值得推进的目标"
        是允许的结论（§9.3）。
        """
        budget = max(200, int(budget_tokens))
        lines = [f"## 根目标：{self._root.get('id')}"]
        metric = self._root.get("metric")
        if metric:
            lines.append(f"- 度量：{metric}；aspiration：{self._root.get('aspiration') or '未设（只记实际值）'}")
        if self._root.get("account"):
            lines.append(f"- 账户：{self._root['account']}（模拟）")

        active = [g for g in self.goals(status="active") if g["id"] in
                  {x["id"] for x in self.goals(status="active")}]
        # 先按"有父在活跃集合中"排（自上而下），保证注入的是主干而不是散点
        active_ids = {g["id"] for g in active}
        roots_first = sorted(active, key=lambda g: (
            0 if not [p for p in (g["parent_ids"] or []) if p in active_ids] else 1,
            g["updated_at"] or ""))
        lines.append("\n## 当前目标分支（你自己提出并维护的）")
        used = estimate_tokens("\n".join(lines))
        shown = 0
        for g in roots_first:
            indent = "  " * len([p for p in (g["parent_ids"] or []) if p in active_ids])
            block = (f"{indent}- [{g['id']}] {g['title']}｜为什么：{_clip(g['why_contributes'], 60)}"
                     f"｜退条件：{_clip(g['falsifier_or_retire'], 40)}")
            cost = estimate_tokens(block)
            if used + cost > budget or shown >= max_goals:
                break
            lines.append(block)
            used += cost
            shown += 1
        if shown == 0:
            lines.append("- （当前无激活目标；如果没有值得推进的事，就保持空并休眠，"
                         "不要为表现主动而造目标）")
        text = "\n".join(lines)
        return {"text": text, "used_tokens": estimate_tokens(text),
                "budget_tokens": budget, "goals_shown": shown}

    # ---------------- 内部 ----------------
    def _log(self, goal_id: str, action: str, reason: str = "",
             cognition_refs: Iterable[str] = (), evidence_refs: Iterable[str] = ()) -> None:
        if action not in ACTIONS:
            raise GoalError(f"未知动作 {action}（允许：{ACTIONS}）")
        with self._conn:
            self._conn.execute(
                "INSERT INTO goal_events(id,goal_id,action,reason,cognition_refs,evidence_refs,"
                "at) VALUES(?,?,?,?,?,?,?)",
                (f"ge_{uuid.uuid4().hex[:10]}", goal_id, action, reason[:500],
                 json.dumps(list(cognition_refs), ensure_ascii=False),
                 json.dumps(list(evidence_refs), ensure_ascii=False), _now()))

    def _check_acyclic(self, goal_id: str) -> None:
        seen: set[str] = set()
        stack = [goal_id]
        while stack:
            cur = stack.pop()
            if cur in seen:
                raise GoalError(f"目标图出现环路（经由 {cur}）")
            seen.add(cur)
            node = self.goal(cur)
            if node:
                stack.extend(p for p in (node["parent_ids"] or []) if p)

    @staticmethod
    def _as_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        for k in ("parent_ids", "cognition_refs", "dependencies"):
            try:
                d[k] = json.loads(d.get(k) or "[]")
            except json.JSONDecodeError:
                d[k] = []
        return d


def _clip(text: str, n: int) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= n else text[:n] + "…"