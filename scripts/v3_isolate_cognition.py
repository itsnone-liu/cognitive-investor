"""把 Alpha 的认知实例从 DSH 通用认知库里独立出来（幂等）。

## 为什么

用户 2026-12-13：
> DSH 是 Alpha 的运行载体，而不应该成为 Alpha 的认知主体。
> 认知应该跟着 Agent 走，而不是跟着机器、Harness、项目或者会话走。

实测（小白马，2026-12-13）：`D:\\dsh\\learning\\learning.db`（60 MB）
被 5 个 profile 共享（alpha / ci / feishu / headless / pilot-a1），
且库里混着三台机器、三个不相关项目：

    cognition:  330 cognitive-investor(MINGT) / 45 AI-Teaching(mangzhong)
                42 stock-selector-v2(RainYun) / 8 dsh-ws(RainYun)
    episode:  3471 stock-selector-v2 / 1434 dsh-ws / 854 AI-Teaching
    research_trail: 1142 行（`ci-*` 种子 = CI/Alpha 的研究历史）

⇒ Alpha 的股票认知对所有这些 profile 可见；反过来 Alpha 也会召回
   别的 DSH 活动产生的认知。

## 做法（**不改 dsh-learning 内部架构**，用现有配置能力）

系统 A 的 `scope` 是 `{machine, project}`，**没有 Agent 维度**。
但每个 Agent 一个 learning.db ⇒ **物理隔离** ⇒ 天然不互相召回。

    Alpha            → D:\\dsh\\alpha\\cognition\\learning.db   （独立实例 A₁）
    普通 DSH Agent   → D:\\dsh\\learning\\learning.db           （保持现状 A₂）

Alpha 的实例 = 从通用库继承**适合**它的那部分，
其余**原地保留**（别的 profile 继续用它们，不破坏别人）。

## 用法

    python scripts/v3_isolate_cognition.py --src <通用库> --dst <Alpha 实例>
    python scripts/v3_isolate_cognition.py --verify     # 只验证隔离
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

KEEP_PROJECT = "cognitive-investor"
KEEP_MACHINE = "MINGT"
# Alpha 在这台机器上的 episode 归属（实测：cognitive-investor / ws / dorgu）
KEEP_PROJECTS = (KEEP_PROJECT, "ws", "dorgu")


def _conn(path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _counts(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    conn = _conn(path, readonly=True)
    for t in ("cognition", "cognition_rel", "cognition_note", "episode",
              "stage_event", "research_trail"):
        try:
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.Error:
            out[t] = -1
    try:
        out["foreign_cognition"] = conn.execute(
            "SELECT COUNT(*) FROM cognition WHERE NOT ("
            "(scope='project' AND machine_id=? AND project=?)"
            " OR (scope='machine' AND machine_id=?)"
            " OR scope='user')",
            (KEEP_MACHINE, KEEP_PROJECT, KEEP_MACHINE)).fetchone()[0]
    except sqlite3.Error:
        out["foreign_cognition"] = -1
    conn.close()
    return out


def verify(src: Path, dst: Path) -> int:
    for label, path in (("通用库", src), ("Alpha 实例", dst)):
        if not path.exists():
            print(f"{label} 不存在: {path}")
            continue
        c = _counts(path)
        print(f"=== {label}: {path}")
        for k, v in c.items():
            print(f"    {k:<20} {v}")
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

    conn = _conn(dst)
    cur = conn.cursor()

    # ① 认知：Alpha 自己的项目 + 本机机器级 + user 级
    cur.execute(
        "DELETE FROM cognition WHERE NOT ("
        "  (scope='project' AND machine_id=? AND project=?)"
        "  OR (scope='machine' AND machine_id=?)"
        "  OR (scope='user'))",
        (KEEP_MACHINE, KEEP_PROJECT, KEEP_MACHINE))
    d_cog = cur.rowcount

    # ② 关系：两端都要在（列名 src_id/dst_id）
    cur.execute(
        "DELETE FROM cognition_rel WHERE src_id NOT IN (SELECT id FROM cognition) "
        "OR dst_id NOT IN (SELECT id FROM cognition)")
    d_rel = cur.rowcount

    # ③ cognition_note：只留本机的
    cur.execute("DELETE FROM cognition_note WHERE machine_id IS NOT NULL "
                "AND machine_id <> ?", (KEEP_MACHINE,))
    d_note = cur.rowcount

    # ④ episode：只留本机 Alpha 的
    marks = ",".join("?" * len(KEEP_PROJECTS))
    cur.execute(
        f"DELETE FROM episode WHERE NOT ("
        f"  (machine_id=? AND project IN ({marks}))"
        f"  OR (project='*')"
        f"  OR (machine_id=? AND project IS NULL))",
        (KEEP_MACHINE, *KEEP_PROJECTS, KEEP_MACHINE))
    d_ep = cur.rowcount

    # ⑤ stage_event 按 episode
    cur.execute("DELETE FROM stage_event WHERE episode_id NOT IN "
                "(SELECT episode_id FROM episode)")
    d_stage = cur.rowcount

    # ⑥ research_trail：CI/Alpha 的研究历史（`ci-*` 种子）
    cur.execute("DELETE FROM research_trail WHERE seed_kind NOT LIKE 'ci-%'")
    d_trail = cur.rowcount

    conn.commit()
    conn.close()

    print(f"Alpha 认知实例已建立: {dst}")
    print(f"  删除不属于 Alpha 的认知: {d_cog}")
    print(f"  删除断链关系: {d_rel}")
    print(f"  清理 cognition_note: {d_note}")
    print(f"  清理 episode: {d_ep}")
    print(f"  清理 stage_event: {d_stage}")
    print(f"  清理 research_trail: {d_trail}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Alpha 认知实例独立")
    ap.add_argument("--src", default=r"D:\dsh\learning\learning.db")
    ap.add_argument("--dst", default=r"D:\dsh\alpha\cognition\learning.db")
    ap.add_argument("--verify", action="store_true", help="只验证隔离情况")
    args = ap.parse_args(argv)
    src, dst = Path(args.src), Path(args.dst)
    if args.verify:
        return verify(src, dst)
    return isolate(src, dst)


if __name__ == "__main__":
    raise SystemExit(main())
