#!/usr/bin/env python3
"""迁移：node_edges.relation `tensions` → `compare`（2026-12-08）。

2026-12-08 按审阅意见做了语义反转：程序不再判定"矛盾"，只挑
"同题、值得放在一起比较"的认知对。所以关系名从 `tensions` 改成 `compare`。

代码已改，但**历史数据还是旧名**——不迁移的话：
- 旧边永远不会被新查询读到（`WHERE relation='compare'`）
- 旧边的 basis 文本还在说"极性相反"——那是已经不成立的判据

幂等：已经是 compare 的不动。

用法：
    python3 scripts/migrate_relation_compare.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

WS = Path(__file__).resolve().parents[1]
DB = WS / "data" / "cognition.db"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args(argv)

    if not Path(args.db).exists():
        print(f"库不存在: {args.db}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(args.db)
    rows = conn.execute(
        "SELECT src, dst, basis, note FROM node_edges WHERE relation = 'tensions'",
    ).fetchall()
    if not rows:
        print("没有需要迁移的 tensions 边")
        return 0

    print(f"待迁移: {len(rows)} 条")
    for r in rows:
        print(f"  {r[0][:10]}.. {r[1][:10]}.. basis={str(r[2])[:70]}")

    if args.dry_run:
        print("(dry-run，未写库)")
        return 0

    conn.execute("UPDATE node_edges SET relation = 'compare' WHERE relation = 'tensions'")
    # basis 里"极性相反"的说法已经不成立——改成如实描述
    conn.execute(
        "UPDATE node_edges SET basis = REPLACE(basis, '且极性相反 pos↔neg', '') "
        "WHERE relation = 'compare' AND basis LIKE '%极性相反%'",
    )
    conn.commit()
    left = conn.execute(
        "SELECT COUNT(*) FROM node_edges WHERE relation = 'tensions'").fetchone()[0]
    now = conn.execute(
        "SELECT COUNT(*) FROM node_edges WHERE relation = 'compare'").fetchone()[0]
    print(f"迁移完成：tensions 剩 {left} 条，compare {now} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
