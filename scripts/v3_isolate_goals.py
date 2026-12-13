"""目标库独立：给"目标 Agent"（Alpha）自己的 goals.db。

## 为什么

用户 2026-12-13：
> 通用任务 agent 是不设目标库的，也不用体系 B；
> 目前我们只有 alpha 有目标库、需要体系 B。
> 目标库对应的是相应的专门 agent —— 在这里就是股票投资的目标对应于 alpha。

⇒ **目标库是"目标 Agent"的身份资产**，不是机器级共享资源。
⇒ 这与认知库独立是**对称**的：
    认知 A₁ = D:\\dsh\\alpha\\cognition\\learning.db
    目标 B₁ = D:\\dsh\\alpha\\data\\goals.db

## 做法

复制现有 goals.db（11 个目标，多已 retired）到 Alpha 的位置，
然后把**所有**指针切过去：
  ① alpha profile 的 goal-tools / goal-inject 的 goalsDb
  ② ops 脚本（alpha_round.cmd）的 --goals-db
  ③ CI 侧 CLI 的默认解析（靠 CI_GOALS_DB 环境变量）

通用 DSH 实例（ci / agy / feishu / headless / pilot-*）**不设目标库**，
它们本来就没有目标体系 —— 保持指向旧库（只读或不用）即可，
但**不再与 Alpha 共用同一个文件**。
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

SRC = Path(r"D:\dsh\ci\data\goals.db")
DST = Path(r"D:\dsh\alpha\data\goals.db")


def _tables(path: Path) -> list[str]:
    if not path.exists():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    conn.close()
    return [r[0] for r in rows]


def verify(src: Path, dst: Path) -> int:
    for label, path in (("通用库", src), ("Alpha 目标库", dst)):
        if not path.exists():
            print(f"{label} 不存在: {path}")
            continue
        print(f"=== {label}: {path}")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        for t in _tables(path):
            n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"    {t:<20} {n}")
        conn.close()
    return 0


def isolate(src: Path, dst: Path) -> int:
    if not src.exists():
        print(f"源库不存在: {src}")
        return 1
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_size > 0:
        print(f"目标已存在，跳过（幂等）: {dst} ({dst.stat().st_size} B)")
        return 0

    for suffix in ("", "-wal", "-shm"):
        s = Path(str(src) + suffix)
        if s.exists():
            shutil.copy2(s, Path(str(dst) + suffix))
    print(f"目标库已建立: {dst}")
    conn = sqlite3.connect(str(dst))
    for t in _tables(dst):
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"    {t:<20} {n}")
    conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Alpha 目标库独立")
    ap.add_argument("--src", default=str(SRC))
    ap.add_argument("--dst", default=str(DST))
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args(argv)
    src, dst = Path(args.src), Path(args.dst)
    if args.verify:
        return verify(src, dst)
    return isolate(src, dst)


if __name__ == "__main__":
    raise SystemExit(main())
