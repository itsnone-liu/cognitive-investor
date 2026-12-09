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
import re
import sqlite3
import sys
from pathlib import Path

WS = Path(__file__).resolve().parents[1]
# 认知库的真实位置（和 scripts/v3_initiative.py / v3_learn_once.py 一致）。
# 2026-12-09 修：原来默认指向 <repo>/data/cognition.db —— 那个目录根本不存在，
# 脚本不带 --db 跑必然"库不存在"退出，看起来像"没东西要迁移"。
DB = Path.home() / ".dsh-v3" / "data" / "cognition.db"

# "且极性相反 neg↔pos" / "且极性相反 pos↔neg" 都要清掉——极性顺序不固定。
_POLARITY_RE = re.compile(r"且极性相反[^，,;；]*")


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
    else:
        print(f"待迁移: {len(rows)} 条")
        for r in rows:
            print(f"  {r[0][:10]}.. {r[1][:10]}.. basis={str(r[2])[:70]}")

    if args.dry_run:
        print("(dry-run，未写库)")
        return 0

    conn.execute("UPDATE node_edges SET relation = 'compare' WHERE relation = 'tensions'")
    # basis 里"极性相反"的说法已经不成立——改成如实描述。
    # 2026-12-09 修：原来用 SQL REPLACE 匹配固定串 '且极性相反 pos↔neg'，
    # 但实际数据是 '且极性相反 neg↔pos'（顺序相反）⇒ 替换从未命中，
    # basis 文本一直留着已经不成立的判据。改成正则：把"且极性相反 xxx"
    # 整段去掉（xxx 是任意极性顺序）。
    fixed = 0
    for src, dst, basis in conn.execute(
        "SELECT src, dst, basis FROM node_edges "
        "WHERE relation = 'compare' AND basis LIKE '%极性相反%'"
    ).fetchall():
        new_basis = _POLARITY_RE.sub("", basis or "").strip()
        conn.execute("UPDATE node_edges SET basis = ? WHERE src = ? AND dst = ? "
                     "AND relation = 'compare'", (new_basis, src, dst))
        fixed += 1
    conn.commit()
    left = conn.execute(
        "SELECT COUNT(*) FROM node_edges WHERE relation = 'tensions'").fetchone()[0]
    now = conn.execute(
        "SELECT COUNT(*) FROM node_edges WHERE relation = 'compare'").fetchone()[0]
    stale = conn.execute(
        "SELECT COUNT(*) FROM node_edges WHERE basis LIKE '%极性相反%'").fetchone()[0]
    print(f"迁移完成：tensions 剩 {left} 条，compare {now} 条；"
          f"清理 basis 极性文本 {fixed} 条，残留 {stale} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
