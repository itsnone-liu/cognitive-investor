#!/usr/bin/env python3
"""合并两处目标库，并把测试残留清掉（2026-12-11）。

## 背景

系统 B 的目标层现在有两份库：
  - 处暑本机  ~/.dsh-v3/data/goals.db      （DSH feishu profile 写）
  - 小白马 MINGT  D:\\dsh\\ci\\data\\goals.db （DSH ci profile 写）

两边从同一份种子出发，但已经分叉：
  - 小白马多一条 `block` 事件（12-07 00:28:51）
  - 处暑多 3 个 `propose` 事件与 3 个目标（12-11，我手工跑 CLI 验证时留下的）
    —— **这些是测试残留，不是真实研究目标**（desired_state=x / why=y / falsifier=z）

## 本脚本做什么

1. 把小白马的独有事件与目标并入处暑那份（按 id 去重）。
2. 删除**测试残留目标**（特征：title/字段全是占位值 x/y/z）。
3. 输出合并后的统计。

## 用法

    python3 scripts/v3_ledger_consolidate.py --source <另一份 goals.db> [--dry-run]

⚠️ 合并方向：**以目标多的一方为基底**，把另一方独有的行并进去。
   不要整库覆盖——那会丢掉一方的演化事件。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from pathlib import Path

# 测试残留的特征：这些字段是占位值（x/y/z），且 evidence_basis 是 hypothesis。
PLACEHOLDER_VALUES = {"x", "y", "z", ""}


def is_test_artifact(goal: dict) -> bool:
    """判断一个目标是不是手工验证留下的测试残留。

    真实研究目标的字段不会是 x/y/z 这种占位符。
    """
    return (
        str(goal.get("desired_state") or "").strip() in PLACEHOLDER_VALUES
        and str(goal.get("why_contributes") or "").strip() in PLACEHOLDER_VALUES
        and str(goal.get("falsifier_or_retire") or "").strip() in PLACEHOLDER_VALUES
    )


def merge_events(base: sqlite3.Connection, other: sqlite3.Connection) -> int:
    """把 other 里 base 没有的事件插进来（按 id 去重）。"""
    have = {r[0] for r in base.execute("SELECT id FROM goal_events")}
    rows = other.execute(
        "SELECT id,goal_id,action,reason,cognition_refs,evidence_refs,at FROM goal_events"
    ).fetchall()
    added = 0
    for r in rows:
        if r[0] in have:
            continue
        base.execute(
            "INSERT INTO goal_events(id,goal_id,action,reason,cognition_refs,evidence_refs,at)"
            " VALUES(?,?,?,?,?,?,?)",
            tuple(r),
        )
        added += 1
    base.commit()
    return added


def merge_goals(base: sqlite3.Connection, other: sqlite3.Connection) -> int:
    """把 other 里 base 没有的目标插进来（按 id 去重）。"""
    have = {r[0] for r in base.execute("SELECT id FROM goals")}
    cols = [d[1] for d in base.execute("PRAGMA table_info(goals)")]
    other_cols = {d[1] for d in other.execute("PRAGMA table_info(goals)")}
    wanted = [c for c in cols if c in other_cols]
    rows = other.execute(f"SELECT {','.join(wanted)} FROM goals").fetchall()
    added = 0
    for r in rows:
        d = dict(zip(wanted, r))
        if d["id"] in have:
            continue
        # 只取两边都有的列；缺列用默认值。
        base.execute(
            f"INSERT INTO goals({','.join(wanted)}) VALUES({','.join('?' * len(wanted))})",
            tuple(d[c] for c in wanted),
        )
        added += 1
    base.commit()
    return added


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default=str(Path.home() / ".dsh-v3/data/goals.db"),
                    help="要合并进去的目标库（基底）")
    ap.add_argument("--source", required=True, help="另一份目标库（来源）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    target = Path(args.target).expanduser()
    source = Path(args.source).expanduser()
    if not target.exists():
        print(f"目标库不存在: {target}")
        return 1
    if not source.exists():
        print(f"来源库不存在: {source}")
        return 1

    backup = target.with_suffix(target.suffix + f".pre-consolidate.{args.dry_run and 'dry' or 'now'}")
    if not args.dry_run:
        shutil.copy2(target, backup)
        print(f"已备份 → {backup}")

    base = sqlite3.connect(target)
    other = sqlite3.connect(source)
    base.row_factory = sqlite3.Row
    other.row_factory = sqlite3.Row

    # 1) 清测试残留
    removed_goals, removed_events = 0, 0
    for r in list(base.execute("SELECT * FROM goals")):
        if is_test_artifact(dict(r)):
            gid = r["id"]
            if args.dry_run:
                print(f"  [dry] 删测试残留目标 {gid} {str(r['title'])[:20]}")
            else:
                base.execute("DELETE FROM goal_events WHERE goal_id=?", (gid,))
                base.execute("DELETE FROM tasks WHERE goal_id=?", (gid,))
                base.execute("DELETE FROM goals WHERE id=?", (gid,))
            removed_goals += 1
            removed_events += base.execute(
                "SELECT COUNT(*) FROM goal_events WHERE goal_id=?", (gid,)
            ).fetchone()[0]
    if not args.dry_run:
        base.commit()

    # 2) 合并来源库独有的行
    added_events = merge_events(base, other)
    added_goals = merge_goals(base, other)

    stats = {
        "目标库": str(target),
        "来源库": str(source),
        "清理的测试残留目标": removed_goals,
        "并入的事件": added_events,
        "并入的目标": added_goals,
        "合并后目标数": base.execute("SELECT COUNT(*) FROM goals").fetchone()[0],
        "合并后事件数": base.execute("SELECT COUNT(*) FROM goal_events").fetchone()[0],
    }
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    base.close()
    other.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
