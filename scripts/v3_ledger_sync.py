#!/usr/bin/env python3
"""把权威账本（小白马）同步到处暑的**只读副本**。

## 为什么是"拉取"而不是"推送"

2026-12-11 决定：小白马的 `D:\\dsh\\ci\\data\\goals.db` 是**唯一权威**，
处暑的 feishu profile 只读。

拉取方向（处暑 → 小白马）更安全，理由：
1. **处暑不需要小白马的写权限**——只读副本不需要。
2. 小白马的权威库**不会**被一次误操作覆盖。
3. 拉取是幂等的：本地已是最新就直接跳过。

## 同步什么

只同步**目标库**（goals.db）。预算库是另一回事——
B2-2 的预算网关全在小白马，处暑不参与记账。

## 冲突处理

权威库是唯一的真相 ⇒ 同步是**单向覆盖**，不合并。
（2026-12-11 已经把两边合并到一致；此后处暑只读，不再产生分歧。）

## 用法

    python3 scripts/v3_ledger_sync.py            # 拉取并替换
    python3 scripts/v3_ledger_sync.py --check    # 只检查是否一致，不改
    python3 scripts/v3_ledger_sync.py --dry-run  # 拉取到临时文件，打印差异

环境变量：
    CI_LEDGER_SOURCE  权威库路径（默认 ~/.dsh-v3/data/goals.db）
    CI_LEDGER_REMOTE  远端路径（默认 mingt:D:/dsh/ci/data/goals.db）
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_LOCAL = Path.home() / ".dsh-v3/data/goals.db"
DEFAULT_REMOTE = "mingt:D:/dsh/ci/data/goals.db"


def _ssh_opts() -> list[str]:
    """用 ~/.ssh/config 里的 mingt 别名（已配好 IdentityFile）。"""
    return ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]


def fetch_remote(remote: str, dest: Path) -> bool:
    """把远端库拉到本地 dest。成功返回 True。"""
    try:
        proc = subprocess.run(
            ["scp", *_ssh_opts(), remote, str(dest)],
            capture_output=True, text=True, timeout=90)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"拉取失败: {exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        print(f"拉取失败: {proc.stderr.strip()[:300]}", file=sys.stderr)
        return False
    return True


def summary(db: Path) -> dict:
    """库的摘要：目标数、事件数、任务数、state_version 之类的。"""
    if not db.exists():
        return {}
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        goals = conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM goal_events").fetchone()[0]
        tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        last = conn.execute(
            "SELECT id FROM goal_events ORDER BY at DESC, rowid DESC LIMIT 1").fetchone()
        return {
            "goals": goals,
            "events": events,
            "tasks": tasks,
            "last_event": last["id"] if last else "",
        }
    except sqlite3.Error as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查一致性，不改")
    ap.add_argument("--dry-run", action="store_true", help="拉到临时文件，打印差异")
    args = ap.parse_args()

    local = Path(os.environ.get("CI_LEDGER_SOURCE", DEFAULT_LOCAL)).expanduser()
    remote = os.environ.get("CI_LEDGER_REMOTE", DEFAULT_REMOTE)

    if args.check:
        print(f"本地: {summary(local)}")
        print("（--check 只读本地；要看远端请跑一次完整同步）")
        return 0

    tmp = Path(tempfile.mkdtemp(prefix="ledger-sync-")) / "goals.db"
    try:
        if not fetch_remote(remote, tmp):
            print("拉取失败：保留本地副本不动", file=sys.stderr)
            return 1
        remote_sum = summary(tmp)
        local_sum = summary(local)
        print(f"远端（权威）: {remote_sum}")
        print(f"本地（副本）: {local_sum}")

        if remote_sum == local_sum:
            print("已经一致，无需更新")
            return 0
        if args.dry_run:
            print("[dry] 不写入")
            return 0

        # 替换前先备份——只读副本也要能回退。
        if local.exists():
            backup = local.with_suffix(local.suffix + ".pre-sync")
            shutil.copy2(local, backup)
            print(f"已备份 → {backup}")
        shutil.copy2(tmp, local)
        print(f"已更新 → {local}")
        print(f"新摘要: {summary(local)}")
        return 0
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
