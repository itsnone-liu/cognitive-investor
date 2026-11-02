"""capital-observer 的 SQLite 只读访问（PIT 感知）。

关键约束：任何返回都必须带 available_at 语义 —— 实验要求"当时可得"，
所以默认按 available_at <= as_of 过滤，而不是按 effective_at。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path

DB = Path(os.environ.get("CI_CAPOBS_DB",
                         "/root/project/workspace/capital-observer/data/capobs.db"))


def _conn() -> sqlite3.Connection:
    if not DB.exists():
        raise FileNotFoundError(f"capobs db missing: {DB}")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def coverage() -> dict:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT metric, COUNT(*) n, MIN(effective_at) first_eff, MAX(effective_at) last_eff"
            " FROM fact_observation GROUP BY metric ORDER BY n DESC"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) c FROM fact_observation").fetchone()["c"]
    metrics = [
        {"metric": r["metric"], "rows": r["n"],
         "first_effective": r["first_eff"], "last_effective": r["last_eff"]}
        for r in rows
    ]
    last = max((m["last_effective"] or "" for m in metrics), default="")
    return {
        "database": str(DB),
        "rows": total,
        "metrics": metrics,
        "data_through": last,
        "stale_days": _days_since(last),
        "pit_fields": ["available_at", "published_at", "effective_at",
                       "revision_id", "supersedes_id", "quality_status"],
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


def facts(metric: str | None = None, subject: str | None = None,
          start: str | None = None, end: str | None = None,
          as_of: str | None = None, limit: int = 2000) -> list[dict]:
    sql = ["SELECT source_id, subject_key, asset_key, metric, value, unit, currency,",
           "       effective_at, published_at, available_at, quality_status",
           "FROM fact_observation WHERE 1=1"]
    args: list = []
    if metric:
        sql.append("AND metric = ?")
        args.append(metric)
    if subject:
        sql.append("AND (subject_key = ? OR asset_key = ?)")
        args.extend([subject, subject])
    if start:
        sql.append("AND effective_at >= ?")
        args.append(start)
    if end:
        sql.append("AND effective_at <= ?")
        args.append(end)
    if as_of:
        # PIT：只看当时已发布的
        sql.append("AND (available_at IS NULL OR available_at <= ?)")
        args.append(as_of)
    sql.append("ORDER BY effective_at DESC LIMIT ?")
    args.append(int(limit))

    with _conn() as conn:
        rows = conn.execute(" ".join(sql), args).fetchall()
    return [dict(r) for r in rows]


def latest_available_through() -> str:
    with _conn() as conn:
        row = conn.execute("SELECT MAX(effective_at) m FROM fact_observation").fetchone()
    return row["m"] or ""


def _days_since(iso_date: str) -> int | None:
    if not iso_date:
        return None
    try:
        d = datetime.fromisoformat(iso_date[:10]).date()
    except ValueError:
        return None
    return (datetime.now().date() - d).days