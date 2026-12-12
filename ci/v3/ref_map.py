"""认知引用映射表：CI 的 id ↔ 系统 A 的 id（+ 版本）。

## 为什么需要这张表

用户 2026-12-12 的决定：
> 目标中的认知引用建立**稳定映射**，不丢失历史依据。

认知主体统一之后：
- 目标的 `cognition_refs` 里存的是 **CI 旧 id**（`nd_1d3632dcb9d8` 这种）；
- 权威认知在**系统 A**（`learning.db` 的 `cognition` 表）；
- ⇒ 必须有一张表说清「`nd_xxx` 现在是系统 A 的哪一条、第几版」。

## 映射的键

| 字段 | 含义 |
|---|---|
| `legacy_id` | CI 原来的 id（`nd_xxx`）——目标里引用的就是它 |
| `store` | 权威库标识（`system-a`） |
| `node_id` | 系统 A 里的 id（**保持 legacy_id 不变**⇒ 引用天然可解析） |
| `revision` | 第几版（版本链上的位置；最新版本用其 `version`） |

⚠️ **node_id 与 legacy_id 相同**是刻意的：
迁移时**保留原 id**（最新版本沿用 `nd_xxx`，历史版本 `nd_xxx__v<N>`），
这样目标里已有的引用**不需要改写**就能解析到权威认知，
而历史版本仍然可追溯（`__v2` 这种 id 就是"当时的第 2 版"）。

## 为什么不用"另起一套映射 id"

如果给每条认知分配新的 `cog_xxx`，那么：
- 目标里已有的 `nd_*` 引用**全部失效**（要么改写、要么加映射）；
- 改写 = 动了目标的历史记录；
⇒ 保留原 id 更省事也更保真。**但仍要有这张表**——
因为系统 A 那边可能已经有自己的 `cog_*`，需要能区分"哪个库的哪条"。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS cognition_ref_map(
  legacy_id TEXT PRIMARY KEY,
  store     TEXT NOT NULL,
  node_id   TEXT NOT NULL,
  revision  INTEGER NOT NULL DEFAULT 1,
  kind      TEXT,
  status    TEXT,
  title     TEXT,
  note      TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_refmap_node ON cognition_ref_map(store, node_id);
"""

#: 权威库标识
STORE_SYSTEM_A = "system-a"


def ensure_schema(db: sqlite3.Connection) -> None:
    """建表（幂等）。"""
    db.executescript(SCHEMA)
    db.commit()


def record(db: sqlite3.Connection, *, legacy_id: str, node_id: str,
           revision: int = 1, store: str = STORE_SYSTEM_A,
           kind: str = "", status: str = "", title: str = "",
           note: str = "") -> None:
    """登记一条映射（幂等：同 legacy_id 覆盖更新）。"""
    ensure_schema(db)
    db.execute(
        "INSERT INTO cognition_ref_map(legacy_id,store,node_id,revision,kind,status,title,note)"
        " VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(legacy_id) DO UPDATE SET"
        "   store=excluded.store, node_id=excluded.node_id, revision=excluded.revision,"
        "   kind=excluded.kind, status=excluded.status, title=excluded.title,"
        "   note=excluded.note",
        (legacy_id, store, node_id, int(revision), kind, status, title, note))
    db.commit()


def lookup(db: sqlite3.Connection, legacy_id: str) -> dict[str, Any] | None:
    """查一条映射（查不到返回 None）。"""
    ensure_schema(db)
    row = db.execute(
        "SELECT legacy_id,store,node_id,revision,kind,status,title,note"
        " FROM cognition_ref_map WHERE legacy_id=?", (legacy_id,)).fetchone()
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def lookup_many(db: sqlite3.Connection, legacy_ids: list[str]) -> dict[str, dict[str, Any]]:
    """批量查映射（只返回查到的）。"""
    if not legacy_ids:
        return {}
    ensure_schema(db)
    q = ",".join("?" * len(legacy_ids))
    rows = db.execute(
        f"SELECT legacy_id,store,node_id,revision,kind,status,title,note"
        f" FROM cognition_ref_map WHERE legacy_id IN ({q})", legacy_ids).fetchall()
    return {r["legacy_id"]: {k: r[k] for k in r.keys()} for r in rows}


def dangling(db: sqlite3.Connection, legacy_ids: list[str]) -> list[str]:
    """列出**没有映射**的引用（历史依据不可恢复的那些）。"""
    found = set(lookup_many(db, legacy_ids))
    return [x for x in legacy_ids if x not in found]
