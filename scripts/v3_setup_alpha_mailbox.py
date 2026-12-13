"""给 Alpha 建自己的 outbox（消息队列），与认知库/目标库对称。

用户 2026-12-13：
> Alpha 的消息通道相当于一个聊天入口而已。

⇒ 消息队列是 **Alpha 的身份资产**（它主动说什么、说什么，都属于它），
   不是机器级共享资源。

    认知 A₁ = D:\\dsh\\alpha\\cognition\\learning.db
    目标 B₁ = D:\\dsh\\alpha\\data\\goals.db
    消息 M₁ = D:\\dsh\\alpha\\data\\mailbox.db   ← 本文件建立
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

SRC = Path(r"D:\dsh\ci\data\mailbox.db")
DST = Path(r"D:\dsh\alpha\data\mailbox.db")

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


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    DST.parent.mkdir(parents=True, exist_ok=True)
    if DST.exists() and DST.stat().st_size > 0:
        print(f"已存在，跳过（幂等）: {DST} ({DST.stat().st_size} B)")
    else:
        # 有源库就复制（保留历史消息），否则建空的
        if SRC.exists():
            for suffix in ("", "-wal", "-shm"):
                s_ = Path(str(SRC) + suffix)
                if s_.exists():
                    shutil.copy2(s_, Path(str(DST) + suffix))
            print(f"已从旧库复制: {DST}")
        else:
            conn = sqlite3.connect(str(DST))
            conn.executescript(SCHEMA)
            conn.commit()
            conn.close()
            print(f"已新建空库: {DST}")

    conn = sqlite3.connect(str(DST))
    conn.executescript(SCHEMA)   # 幂等补表
    for t in ("outbox", "inbox"):
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:<8} {n} 行")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
