"""飞书通道的 outbox / inbox：Alpha 只写队列，投递器独立发送。

设计要点（02-runtime-contract §7）：

1. **Alpha 不直接调飞书 API**：它只 enqueue，发送由独立投递器做——这样"发消息"
   不会成为模型的一次工具调用，也无法在被暂停时继续外发。
2. **dedup_key**：同一件事 7 天内只发一次；重复 enqueue 返回已存在的 id，
   不新增行（避免"反复提醒换注意力"）。
3. **频率分级**：urgent 立即发；其余合并，每日上限（默认 3 条）。超限时
   enqueue 返回 `queued_for_digest=True`，不丢消息也不催。
4. **inbox** 记录用户回复，带 `consumed_at`：Agent 在**下一次 tick**读取，
   不打断当前任务；回复是"待验证输入"，不是事实。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, urgency TEXT NOT NULL,
  why_now TEXT, body TEXT NOT NULL, evidence_refs TEXT,
  task_id TEXT, goal_id TEXT, dedup_key TEXT NOT NULL,
  status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, sent_at TEXT, message_id TEXT, last_error TEXT);

CREATE TABLE IF NOT EXISTS inbox(
  id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, message_id TEXT,
  text TEXT NOT NULL, received_at TEXT NOT NULL, consumed_at TEXT,
  linked_task_id TEXT, note TEXT);
"""

URGENT = "urgent"
NORMAL = "normal"
DIGEST = "digest"


def _now() -> datetime:
    return datetime.now()


class Outbox:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # ---------------- 入队 ----------------
    def enqueue(self, *, kind: str, body: str, dedup_key: str,
                urgency: str = NORMAL, why_now: str = "",
                evidence_refs: list[str] | None = None,
                task_id: str = "", goal_id: str = "",
                dedup_days: int = 7, daily_limit: int = 3,
                now: datetime | None = None) -> dict:
        """入队一条消息。返回 {id, status, duplicate?, queued_for_digest?}。"""
        base = now or _now()
        since = (base - timedelta(days=dedup_days)).isoformat(timespec="seconds")
        dup = self._conn.execute(
            "SELECT id,status FROM outbox WHERE dedup_key=? AND created_at>=?",
            (dedup_key, since)).fetchone()
        if dup:
            return {"id": dup["id"], "status": dup["status"], "duplicate": True}

        status = "pending"
        digest = False
        if urgency != URGENT and self._count_sent_today(base) >= daily_limit:
            status = DIGEST          # 超过每日上限：不丢，留在摘要里
            digest = True

        oid = uuid.uuid4().hex
        with self._conn:
            self._conn.execute(
                "INSERT INTO outbox(id,kind,urgency,why_now,body,evidence_refs,task_id,goal_id,"
                "dedup_key,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (oid, kind, urgency, why_now, body,
                 json.dumps(evidence_refs or [], ensure_ascii=False),
                 task_id, goal_id, dedup_key, status,
                 base.isoformat(timespec="seconds")))
        return {"id": oid, "status": status, "duplicate": False, "queued_for_digest": digest}

    def _count_sent_today(self, now: datetime) -> int:
        day = now.date().isoformat()
        row = self._conn.execute(
            "SELECT count(*) FROM outbox WHERE status='sent' AND sent_at LIKE ?",
            (f"{day}%",)).fetchone()
        return int(row[0])

    # ---------------- 投递 ----------------
    def pending(self, limit: int = 10) -> list[dict]:
        """待投递的消息。

        ⚠️ **必须包含 `digest`**（2026-12-13 Alpha 自己发现的缺陷）：
        超过每日上限（默认 3 条）的消息会进 `digest` 状态，
        意思是"不立刻发，等额度"——**不是**"永远不发"。
        之前投递器只取 `pending/retry` ⇒ digest 的消息**永久滞留**，
        实测 10 条回复（含恒科分析、12-11 判断）全部没发出去。

        ⇒ 语义：
          · pending/retry ⇒ 立刻发
          · digest      ⇒ 每日上限内**择机**发（按创建时间排队）
          · urgent      ⇒ 不受每日上限限制，插队
        """
        return [dict(r) for r in self._conn.execute(
            # retry 也要能被投递器捞起来，否则"失败重试"永远不会发生（实测发现）
            # digest 同样要能被捞起来（见上面的说明）
            "SELECT * FROM outbox WHERE status IN ('pending','retry','digest') ORDER BY"
            " CASE urgency WHEN 'urgent' THEN 0 ELSE 1 END, created_at LIMIT ?", (limit,))]

    def mark_sent(self, oid: str, message_id: str, now: datetime | None = None) -> None:
        # ⚠️ digest 也要能被标记为已发（它现在会被投递器捞起来）
        with self._conn:
            self._conn.execute(
                "UPDATE outbox SET status='sent', sent_at=?, message_id=?, attempts=attempts+1"
                " WHERE id=? AND status IN ('pending','retry','digest')",
                ((now or _now()).isoformat(timespec="seconds"), message_id, oid))

    def mark_failed(self, oid: str, error: str, *, max_attempts: int = 3) -> str:
        """失败重试：超过上限转 `dead`，不静默丢弃也不无限重试。"""
        with self._conn:
            self._conn.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?", (error, oid))
            row = self._conn.execute("SELECT attempts FROM outbox WHERE id=?", (oid,)).fetchone()
            status = "dead" if row and row["attempts"] >= max_attempts else "retry"
            self._conn.execute("UPDATE outbox SET status=? WHERE id=?", (status, oid))
        return status

    # ---------------- 入站 ----------------
    def receive(self, *, chat_id: str, text: str, message_id: str = "",
                now: datetime | None = None) -> str:
        # 飞书重试会导致同一条消息重复投递 → 按 message_id 去重
        if message_id:
            row = self._conn.execute(
                "SELECT id FROM inbox WHERE message_id=?", (message_id,)).fetchone()
            if row:
                return row[0]
        iid = uuid.uuid4().hex
        with self._conn:
            self._conn.execute(
                "INSERT INTO inbox(id,chat_id,message_id,text,received_at)"
                " VALUES(?,?,?,?,?)",
                (iid, chat_id, message_id, text,
                 (now or _now()).isoformat(timespec="seconds")))
        return iid

    def unread(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM inbox WHERE consumed_at IS NULL ORDER BY received_at LIMIT ?",
            (limit,))]

    def consume(self, iid: str, *, linked_task_id: str = "",
                now: datetime | None = None) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE inbox SET consumed_at=?, linked_task_id=? WHERE id=?",
                ((now or _now()).isoformat(timespec="seconds"), linked_task_id, iid))

    def stats(self) -> dict[str, Any]:
        rows = {r["status"]: r["n"] for r in self._conn.execute(
            "SELECT status, count(*) AS n FROM outbox GROUP BY status")}
        return {"outbox": rows, "inbox_unread": len(self.unread())}