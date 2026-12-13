"""给**通用任务 agent** 建独立的认知库（与 Alpha 并列）。

## 为什么

用户 2026-12-13：
> 通用 agent 没有目标演化需求，理论上来说认知是客观的是可以共享的，
> 但是我们的设计会有认知根据 agent 实践的演进过程，那还是独立吧。
> 也就是说各 agent 认知体系 A 都是独立的，然后只有 alpha 有体系 B。

⇒ **每个 Agent 一个认知库（A）**；**只有 Alpha 有目标体系（B）**。

    Alpha            → D:\\dsh\\alpha\\cognition\\learning.db    （A₁）
    通用任务 agent   → D:\\dsh\\ci\\cognition\\learning.db        （A₂）

## 实测（本机 MINGT 上通用 agent 自己的认知）

    scope=project project=cognitive-investor   330  ← 这是 **Alpha** 的（股票研究）
    scope=machine (MINGT)                        6  ← 通用 agent 的
    scope=user                                 4  ← 跨机器共享

⇒ 通用 agent 自己只有 **10 条**（6 机器级 + 4 user 级）。
   330 条 `cognitive-investor` 归 Alpha ⇒ **不进**通用 agent 的库。

## research_trail 没有 machine 列

它的列是 id/at/seed_kind/seed_ref/question/round/tool/args/hits/note/
conclusion/cognition_id ⇒ 按 `cognition_id` 关联保留，
无关联的（别的 agent 的研究历史）清掉。
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

SRC = Path(r"D:\dsh\learning\learning.db")
DST = Path(r"D:\dsh\ci\cognition\learning.db")

KEEP_MACHINE = "MINGT"


def _conn(path: Path, ro: bool = False) -> sqlite3.Connection:
    if ro:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    if not SRC.exists():
        print(f"源库不存在: {SRC}")
        return 1

    DST.parent.mkdir(parents=True, exist_ok=True)
    if DST.exists() and DST.stat().st_size > 0:
        print(f"已存在，跳过（幂等）: {DST} ({DST.stat().st_size} B)")
        return 0

    for suffix in ("", "-wal", "-shm"):
        s_ = Path(str(SRC) + suffix)
        if s_.exists():
            shutil.copy2(s_, Path(str(DST) + suffix))

    conn = _conn(DST)
    cur = conn.cursor()

    # ① 认知：通用 agent = 本机机器级 + user 级（它没有"项目"这个维度）
    cur.execute(
        "DELETE FROM cognition WHERE NOT ("
        "  (scope='machine' AND machine_id=?)"
        "  OR (scope='user'))",
        (KEEP_MACHINE,))
    d_cog = cur.rowcount

    # ② 关系：两端都要在
    cur.execute(
        "DELETE FROM cognition_rel WHERE src_id NOT IN (SELECT id FROM cognition) "
        "OR dst_id NOT IN (SELECT id FROM cognition)")
    d_rel = cur.rowcount

    # ③ cognition_note：只留本机的
    cur.execute("DELETE FROM cognition_note WHERE machine_id IS NOT NULL "
                "AND machine_id <> ?", (KEEP_MACHINE,))
    d_note = cur.rowcount

    # ④ episode：本机的（通用 agent 的项目归属：ci / ws / dorgu）
    cur.execute(
        "DELETE FROM episode WHERE NOT ("
        "  (machine_id=? AND project IN ('ci','ws','dorgu'))"
        "  OR (project='*')"
        "  OR (machine_id=? AND project IS NULL))",
        (KEEP_MACHINE, KEEP_MACHINE))
    d_ep = cur.rowcount

    # ⑤ stage_event
    cur.execute("DELETE FROM stage_event WHERE episode_id NOT IN "
                "(SELECT episode_id FROM episode)")
    d_stage = cur.rowcount

    # ⑥ research_trail：**`ci-*` 种子 = CI/Alpha 的研究历史** ⇒ 归 Alpha。
    #    通用 agent 留自己的（open_sample / unexplained_failure / topic …）。
    cur.execute("DELETE FROM research_trail WHERE seed_kind LIKE 'ci-%'")
    d_trail = cur.rowcount

    conn.commit()
    conn.close()

    print(f"通用 agent 认知实例已建立: {DST}")
    print(f"  删除不属于通用 agent 的认知: {d_cog}")
    print(f"  删除断链关系: {d_rel}")
    print(f"  清理 cognition_note: {d_note}")
    print(f"  清理 episode: {d_ep}")
    print(f"  清理 stage_event: {d_stage}")
    print(f"  清理 research_trail: {d_trail}")

    conn = _conn(DST, ro=True)
    print("  剩余：")
    for t in ("cognition", "cognition_rel", "cognition_note", "episode",
              "stage_event", "research_trail"):
        try:
            n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"    {t:<20} {n}")
        except sqlite3.Error:
            print(f"    {t:<20} (无)")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
