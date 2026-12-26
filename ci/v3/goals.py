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
  evidence_basis TEXT, evidence_note TEXT,
  status TEXT NOT NULL DEFAULT 'proposed', revision INTEGER NOT NULL DEFAULT 1,
  last_review_at TEXT,
  -- 2026-12-12 (R1)：**存续状态**与**激活状态**分离。
  --   status  = 存续（长期有效 / 暂未激活 / 退役）
  --   下面两列 = 激活（当前认知活动在关注哪些）
  --   ⚠️ 激活**不改变** status：active 且已激活 ⇒ 长期有效+当前激活；
  --      active 但未激活 ⇒ 长期有效+暂未激活。
  last_activated_at TEXT, activation_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);

CREATE TABLE IF NOT EXISTS goal_events(
  id TEXT PRIMARY KEY, goal_id TEXT NOT NULL, action TEXT NOT NULL, reason TEXT,
  cognition_refs TEXT, evidence_refs TEXT, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_events_goal ON goal_events(goal_id, at);

-- 2026-12-12（R1）：激活是**认知活动的临时属性**（用户指出的会话作用域问题）。
--
-- ⚠️ 原来的做法：`last_activated_at IS NOT NULL` ⇒ 激活**全局持久**，
--    今天激活的目标明天还是"当前激活" ⇒ 长期运行会累积出一堆僵尸激活，
--    正好回到最初要解决的问题。
--
-- ⇒ 激活按**会话/轮次**记：谁激活的、哪一轮、什么时候。
--    新的一轮开始时，上一轮的激活**自然不在这一轮的工作集里**
--    （但目标本身仍然长期有效，只是不在这一轮的关注范围）。
CREATE TABLE IF NOT EXISTS goal_activation(
  goal_id TEXT NOT NULL, scope TEXT NOT NULL,
  at TEXT NOT NULL, reason TEXT,
  PRIMARY KEY(goal_id, scope));
CREATE INDEX IF NOT EXISTS idx_activation_scope ON goal_activation(scope, at DESC);

CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, goal_id TEXT, objective TEXT NOT NULL, constraints TEXT,
  budget_tokens INTEGER, expected_artifact TEXT, checkpoint TEXT,
  status TEXT NOT NULL DEFAULT 'pending', run_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""

STATUSES = ("proposed", "active", "blocked", "suspended", "achieved", "retired")
ACTIONS = ("propose", "activate", "deactivate", "suspend", "block", "resume",
           "achieve", "retire", "decompose", "merge", "review", "revise", "reparent")

# ── 目标依据的四种来源（2026-12-11 审阅后放开）────────────────────────
#
# 原来只有一种：必须引用 A 里的真实认知节点（cognition_refs）。
# 那条闸门防的是**引用幻觉**（凭空编一个 nd_xxx），但它连坐了正常探索：
# 一个方向可能来自模型自身的知识、外部信息，或一个尚未验证的假设——
# 这些都不是"已有认知节点"，却是完全正当的目标来源。
#
# ⇒ 拆成两类处理：
#   1. **引用了具体认知 id** ⇒ 程序必须验它真实存在（防幻觉，不放松）。
#   2. **没有引用 id** ⇒ 必须用自然语言说明依据（evidence_note），
#      程序检查"有没有说明"，但不检查"这个方向值不值得做"——
#      那是模型的判断，不是程序能验的。
#
# 依据类型（evidence_basis）只是给模型和读者看的分类，不构成硬约束。
EVIDENCE_BASES = ("cognition", "model_knowledge", "external_info", "hypothesis")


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
        self._migrate_columns()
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
                evidence_basis: str = "", evidence_note: str = "",
                activate: bool = False, purpose: str = "investigate") -> str:
        """提出派生目标。缺贡献路径/退役条件/依据说明 → 直接拒（不是警告）。

        `purpose` 决定**认知引用的状态门槛**（修 B05）：
          "investigate"（默认）——研究/验证一个假设。允许引用 candidate 认知：
            ✓ 因为存在尚未验证的假设，所以建立研究目标去验证它
          "act"——据以决策/交易。只允许 active 认知：
            ✗ 不允许因为存在一个候选假设，就把它当作已经成立的认识采取行动

        **依据的两种形态**（2026-12-11 审阅后放开，见 EVIDENCE_BASES）：
          - 给了 cognition_refs ⇒ 程序**必须**验每个 id 真实存在（防幻觉，不放松）
          - 没给 cognition_refs ⇒ 必须给 evidence_note 说明依据
            （模型知识 / 外部信息 / 探索性假设都可以）
        程序检查"有没有说明依据"，**不检查**"这个方向值不值得做"——后者是模型的判断。
        """
        missing = [k for k, v in (("why_contributes", why_contributes),
                                  ("falsifier_or_retire", falsifier_or_retire)) if not (v or "").strip()]
        refs = [r for r in cognition_refs if r]
        if missing:
            raise GoalError(f"无效目标：缺少 {missing}；目标必须能说明「为什么值得做」和「何时该退」")
        # 给了 id 就严格验（防引用幻觉）；没给 id 就要求说明依据（不逼它用已有认知）。
        if refs:
            self._validate_cognition_refs(refs, purpose=purpose)
        elif not (evidence_note or "").strip():
            raise GoalError(
                "无效目标：既没有引用任何认知，也没有说明依据（evidence_note）。"
                "目标必须建立在某种依据上——可以引用已有的认知 id，"
                "也可以说明它来自模型自身知识、外部信息或一个待验证的假设")
        basis = (evidence_basis or ("cognition" if refs else "")).strip()
        if basis and basis not in EVIDENCE_BASES:
            raise GoalError(f"未知依据类型 {basis!r}（允许：{', '.join(EVIDENCE_BASES)}）")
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
                "expected_cost,priority_rationale,evidence_basis,evidence_note,"
                "status,revision,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (gid, self._root["id"], json.dumps(parents, ensure_ascii=False), title,
                 desired_state, why_contributes, json.dumps(refs, ensure_ascii=False),
                 falsifier_or_retire, uncertainty, json.dumps(list(dependencies), ensure_ascii=False),
                 review_condition, expected_cost, priority_rationale, basis, evidence_note,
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

        ⚠️ 2026-12-11：调用方负责决定"要不要有引用"（有 id 就必须验真，
        没 id 就要求写 evidence_note）。这里**只管验 id**，不再要求非空。
        """
        if not refs:
            return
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
               evidence_basis=None, evidence_note=None,
               reason="", evidence_refs=()) -> dict:
        """修订一个已有目标的可变字段。至少提供一个要改的字段。

        cognition_refs 给了就**替换**（不是追加），且会经过与 propose 相同的
        引用校验（purpose="investigate" 口径，允许 active + candidate）。
        已退役目标不能修订（与 set_status 一致：退役不复活）。

        ⚠️ 2026-12-11：修订 cognition_refs 时如果**清空**了引用，
        目标就必须还有别的依据说明（evidence_note），否则它会变成无依据的目标。
        """
        # 1. 收集要改的字段——纯文本字段直接入 updates，JSON 字段先序列化
        updates: dict[str, Any] = {}
        for key, val in (("title", title), ("desired_state", desired_state),
                         ("why_contributes", why_contributes),
                         ("falsifier_or_retire", falsifier_or_retire),
                         ("uncertainty", uncertainty),
                         ("review_condition", review_condition),
                         ("expected_cost", expected_cost),
                         ("evidence_basis", evidence_basis),
                         ("evidence_note", evidence_note)):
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

        # 2b. 修订后目标必须仍有依据。
        # ⚠️ 清空 cognition_refs 会让原本"有依据"的目标变成无依据——
        #    所以清空引用时必须同时给 evidence_note（或别的依据说明）。
        final_refs = (new_cognition_refs if cognition_refs is not None
                      else list(row.get("cognition_refs") or []))
        final_note = (evidence_note if evidence_note is not None
                      else (row.get("evidence_note") or ""))
        if not final_refs and not final_note.strip():
            raise GoalError(
                "无效修订：清空认知引用后目标将没有任何依据说明。"
                "要么保留/补充 cognition_refs，要么给出 evidence_note "
                "（依据可以来自模型知识、外部信息或一个待验证的假设）")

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

    # ---------------- 激活（R1：存续 vs 激活） ----------------

    def activate(self, goal_id: str, *, reason: str = "", scope: str = "") -> dict:
        """把目标放进**当前工作集**（激活）。

        ## 关键语义（R1，用户 2026-12-12）

        激活**不改变** `status`。
        - `status=active` 且已激活 ⇒ 「长期有效 + 当前激活」
        - `status=active` 但未激活 ⇒ 「长期有效 + 暂未激活」
        - `status=proposed/blocked/suspended` ⇒ 激活它表示
          「这次要看它」，但它**仍未**成为长期有效的目标。

        ⇒ 这样"哪些目标值得长期追求"（存续）与
        "这次认知活动关注哪些"（激活）是**两件事**，
        模型可以独立地表达与调整它们。

        ⚠️ 激活**不是**"设置状态"——那会把"这次要看"误记成"长期有效"。
        """
        row = self._conn.execute(
            "SELECT id, status FROM goals WHERE id=?", (goal_id,)).fetchone()
        if row is None:
            raise GoalError(f"目标不存在: {goal_id}")
        if row["status"] == "retired":
            raise GoalError(
                f"{goal_id} 已退役，不能激活（退役的目标不该回到工作集）")
        now = _now()
        self._conn.execute(
            "UPDATE goals SET last_activated_at=?, activation_count=activation_count+1, "
            "updated_at=? WHERE id=?", (now, now, goal_id))
        # ⚠️ 激活是**认知活动的临时属性**（2026-12-12 用户指出）：
        #    昨天激活了 A、没取消，今天的会话不该还把 A 当"当前激活"。
        #    ⇒ 激活记录带 **scope**（会话/回合），工作集按 scope 查。
        self._conn.execute(
            "INSERT OR REPLACE INTO goal_activation(goal_id,scope,at,reason) VALUES(?,?,?,?)",
            (goal_id, scope or "default", now, reason[:300]))
        self._conn.commit()
        self._log(goal_id, "activate", reason=reason)
        return {"goal_id": goal_id, "activated": True,
                "status": row["status"], "at": now, "scope": scope or "default"}

    def deactivate(self, goal_id: str, *, reason: str = "", scope: str = "") -> dict:
        """把目标移出当前工作集（**不改变存续状态**）。

        ⚠️ **只影响这个 scope**：别的会话激活了同一个目标时，
        这里取消激活**不该**把它们的记录一起清掉。
        ⇒ `last_activated_at` 只在**没有任何 scope 记录**时才置空。
        """
        row = self._conn.execute(
            "SELECT id, status FROM goals WHERE id=?", (goal_id,)).fetchone()
        if row is None:
            raise GoalError(f"目标不存在: {goal_id}")
        self._conn.execute(
            "DELETE FROM goal_activation WHERE goal_id=? AND scope=?",
            (goal_id, scope or "default"))
        still = self._conn.execute(
            "SELECT count(*) FROM goal_activation WHERE goal_id=?",
            (goal_id,)).fetchone()[0]
        self._conn.execute(
            "UPDATE goals SET last_activated_at=?, updated_at=? WHERE id=?",
            (self._conn.execute(
                "SELECT max(at) FROM goal_activation WHERE goal_id=?",
                (goal_id,)).fetchone()[0] if still else None,
             _now(), goal_id))
        self._conn.commit()
        self._log(goal_id, "deactivate", reason=reason)
        return {"goal_id": goal_id, "activated": False,
                "status": row["status"], "scope": scope or "default"}

    def activated(self, limit: int = 20, *, scope: str = "") -> list[dict]:
        """当前工作集：这个 scope 下**还没被取消激活**的目标。

        ## scope 是 **Run**，不是 Session（R2-1 的修正）

        用户 2026-12-12 的表：
        | 情况 | 激活状态处理 |
        |---|---|
        | 继续当前 Session | 保留 |
        | **同一个 Run 切换 Session** | 按 Alpha 的交接决定延续 |
        | Run 暂时休眠 | 保存，恢复时按需重新激活 |
        | Run 完成 | 释放 |
        | **开启独立的新 Run** | 默认空工作集 |

        ⇒ scope 必须是 **Run 身份**：Run 内换 Session 激活跟着走
        （Alpha 说"延续"就在交接里说），换 Run 则是新 scope ⇒ 空工作集。
        ⚠️ Session 级视图由调用方按需过滤，不另设一套状态机。
        """
        # 存续状态与激活状态分离（方案 §7.1）：一个目标被退役/达成后，
        # 它在这个 scope 里遗留的激活记录**不该**让它继续留在当前工作集。
        # blocked / suspended 仍可出现（激活它表示"这次要看它"，不是改存续状态）。
        rows = self._conn.execute(
            "SELECT g.* FROM goals g JOIN goal_activation a ON a.goal_id = g.id "
            "WHERE a.scope=? AND g.status NOT IN ('retired','achieved') "
            "ORDER BY a.at DESC LIMIT ?", (scope or "default", limit)
        ).fetchall()
        return [self._as_dict(r) for r in rows]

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
    def injection(self, *, budget_tokens: int = 1500, max_goals: int = 6,
                 scope: str = "", workset_known: bool = True) -> dict:
        """把根目标 + 当前激活分支压进上下文（默认 ≤1.5k token）。

        没有激活目标时**就是只有根目标**——空不是缺陷，"今天没有值得推进的目标"
        是允许的结论（§9.3）。

        ⚠️ 2026-12-11 审阅修正：**根目标与动态目标分支必须分开**。

        根目标是用户设定的权威状态，**始终可见**；动态分支是会变的东西
        （新目标提出、目标退役、分支切换）。把两者混在一段文本里，
        DSH 侧就没法判断"该保留哪部分"——一旦目标集合变化，
        根目标也会跟着旧批次一起被替换掉，这正是"没有 active 目标时
        连根目标都不注入"的根因。

        ⇒ 返回值分开给：
          root_text     —— 权威部分，永不替换
          branch_text   —— 动态部分，状态一变就整体替换
          state_version —— 目标库的权威版本号（变了就说明该换分支了）
        """
        budget = max(200, int(budget_tokens))
        root_lines = [f"## 根目标：{self._root.get('id')}"]
        metric = self._root.get("metric")
        if metric:
            root_lines.append(f"- 度量：{metric}；aspiration：{self._root.get('aspiration') or '未设（只记实际值）'}")
        if self._root.get("account"):
            root_lines.append(f"- 账户：{self._root['account']}（模拟）")
        root_text = "\n".join(root_lines)

        # ── R1（2026-12-12）：**存续状态**与**激活状态**分离 ──────────
        #
        # ⚠️ 之前这里只有两段（根目标 + "当前目标分支"），而分支 = 全部
        #    `status=active` 的目标 ⇒ **"长期值得推进"被当成了"这次要处理"**。
        #
        # ⇒ 现在三段：
        #   ① 根目标            —— 永远可见（权威，用户设定）
        #   ② 长期有效的目标     —— status=active（值得追求，但这次未必处理）
        #   ③ 当前激活的目标     —— 工作集（这次认知活动在关注）
        #
        # ⚠️ 三段分开，模型才能区分"这是长期的事"和"这是这次的事"。
        # ⚠️ ③ 为空是**正常状态**：不代表没有长期目标，只代表这次没选。
        active = self.goals(status="active")
        active_ids = {g["id"] for g in active}
        candidates = self.goals(status="proposed")
        visible = active + candidates
        # 先按"有父在活跃集合中"排（自上而下），保证注入的是主干而不是散点
        roots_first = sorted(active, key=lambda g: (
            0 if not [p for p in (g["parent_ids"] or []) if p in active_ids] else 1,
            g["updated_at"] or ""))
        used = estimate_tokens(root_text)
        shown = 0
        shown_ids: list[str] = []

        # ② 当前激活（工作集）——⚠️ **优先占预算**（2026-12-12 用户指出）
        #    原来先注入"长期有效"，长期目标一多就把预算占满，
        #    **当前激活的目标反而进不去**（次序颠倒）。
        #    ⇒ 现在：先给激活段留预算，长期有效段用剩下的。
        act = self.activated(limit=max_goals, scope=scope) if workset_known else []
        act_lines = ["## 当前激活（这次认知活动在关注）"]
        act_shown = 0
        act_used = 0
        for g in act:
            block = (f"- [{g['id']}] {g['title']}｜为什么：{_clip(g['why_contributes'], 60)}"
                     f"｜退条件：{_clip(g['falsifier_or_retire'], 40)}")
            cost = estimate_tokens(block)
            if used + cost > budget or act_shown >= max_goals:
                break
            act_lines.append(block)
            used += cost
            act_used += cost
            act_shown += 1
        if not workset_known:
            act_lines.append("- （当前工作集未知；根目标仍有效，可用 goal_list 查看研究方向）")
        if act_shown == 0 and workset_known:
            act_lines.append("- （本次没有特别关注的目标；这不是缺陷——"
                             "可以推进下面的长期目标，也可以直接探索新方向，"
                             "或者判断现在没有值得做的事）")
        activated_text = "\n".join(act_lines)

        # ③ 长期有效（用激活段剩下的预算）
        standing_lines = ["## 目标目录（选择之一；允许并行、暂缓、修订、合并、退役；未列入目录的方向也可以探索）"]
        for g in roots_first + [g for g in candidates if g["id"] not in {a["id"] for a in active}]:
            indent = "  " * len([p for p in (g["parent_ids"] or []) if p in active_ids])
            block = (f"{indent}- [{g['id']}] {g['title']}｜为什么：{_clip(g['why_contributes'], 60)}"
                     f"｜退条件：{_clip(g['falsifier_or_retire'], 40)}")
            cost = estimate_tokens(block)
            if used + cost > budget or shown >= max_goals:
                break
            standing_lines.append(block)
            used += cost
            shown += 1
            shown_ids.append(g["id"])
        standing_lines.append("- （还有未穷举的状态与方向；可用 goal_list 浏览全部；空闲处可探索、等待或重看旧判断，不是必须填满）")
        if not shown:
            standing_lines.append("- （目录目前为空；根目标始终在上面——"
                                  "这恰恰是重新思考方向的时候："
                                  "可以从根目标出发提出新方向，"
                                  "也可以判断现在没有值得做的事）")
        standing_text = "\n".join(standing_lines)

        branch_text = f"{standing_text}\n\n{activated_text}"
        text = f"{root_text}\n\n{branch_text}"
        return {
            "text": text,
            "root_text": root_text,
            "branch_text": branch_text,
            "standing_text": standing_text,
            "activated_text": activated_text,
            "activated_ids": [g["id"] for g in act[:act_shown]],
            "used_tokens": estimate_tokens(text),
            "budget_tokens": budget,
            "goals_shown": shown,
            "activated_shown": act_shown,
            "state_version": self.state_version(),
        }

    def state_version(self) -> str:
        """目标库的权威状态版本号。

        ## 为什么需要它

        目标状态**时效性很强**：同一个目标从 active 变 retired，
        模型上下文里的旧注入如果还写着 active，那就是**错的**。

        与系统 A 的记忆不同——记忆是"召回相关的旧经历"，新旧有交集是合理的；
        目标是"当前应该推进什么"，**库是唯一权威**。

        ⇒ DSH 侧不需要再靠"新旧 id 有没有交集"来判断该不该替换，
        只要版本号变了就整体替换当前目标分支。机制反而更简单。

        版本号 = 最近一次目标变更的事件 id + 计数（事件流是 append-only 的，
        所以最新事件的 id 单调反映状态变化）。
        """
        row = self._conn.execute(
            "SELECT id FROM goal_events ORDER BY at DESC, rowid DESC LIMIT 1").fetchone()
        last_id = row["id"] if row else "none"
        count = self._conn.execute("SELECT COUNT(*) FROM goal_events").fetchone()[0]
        return f"{last_id}:{count}"

    # ---------------- 内部 ----------------
    def close(self) -> None:
        """关掉底层连接（账本服务每次请求都建一个 store，不关会泄漏）。"""
        try:
            self._conn.close()
        except Exception:                   # noqa: BLE001
            pass


    def _migrate_columns(self) -> None:
        """给老库补列（R1 的激活字段）。"""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(goals)")}
        if "last_activated_at" not in cols:
            self._conn.execute("ALTER TABLE goals ADD COLUMN last_activated_at TEXT")
        if "activation_count" not in cols:
            self._conn.execute(
                "ALTER TABLE goals ADD COLUMN activation_count INTEGER NOT NULL DEFAULT 0")
        self._conn.commit()
        """给已有的 goals 表补上后加的列。

        ## 为什么需要

        `CREATE TABLE IF NOT EXISTS` **不会**给已存在的表加新列。
        所以 2026-12-11 加的 evidence_basis / evidence_note 两列，
        在既有库（~/.dsh-v3/data/goals.db、小白马那份）上不会自动出现
        ⇒ 之后 INSERT 会报 "table goals has no column named evidence_basis"。

        ⇒ 这里做一次幂等的补列（ADD COLUMN 在已存在时会报错，忽略即可）。
        """
        try:
            existing = {r["name"] for r in self._conn.execute("PRAGMA table_info(goals)")}
        except sqlite3.Error:
            return
        for name, decl in (("evidence_basis", "TEXT"), ("evidence_note", "TEXT")):
            if name in existing:
                continue
            try:
                self._conn.execute(f"ALTER TABLE goals ADD COLUMN {name} {decl}")
            except sqlite3.Error:
                pass          # 已被别的进程加过——忽略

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