"""Alpha 响应慢 ≠ 链路慢：拆解时间构成（观察期工具）。

## 三个不同的"慢"

| 环节 | 机制 | 观测来源 | 典型值（2026-12-13 实测） |
|---|---|---|---|
| ① **唤醒等待** | 检查器每 5 分钟轮询 | 事件写入 → 回合开始 | 88s（平均），最多 5 分钟 |
| ② **回合本身** | 模型思考 + 工具调用 | 回合 `elapsed_s` | 366s（平均）/ 6.1 分钟 |
| ③ **投递** | 桥每 15 秒轮询 outbox | outbox `created_at` → `sent_at` | 10s |

⇒ **慢的主因通常是 ②**（Alpha 在做事），不是链路有问题。

⚠️ 别把 ② 当成"故障"去优化它：
   纯对话轮次可能只要 29 秒；涉及拉数据/写脚本的轮次要 4-7 分钟
   —— 那是**它在真的干活**，正是我们要的。

## 用法

    python scripts/v3_time_breakdown.py
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import sys
from datetime import datetime

for s in (sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ACT = pathlib.Path(
    __import__("os").environ.get("CI_ACTIVITY_DIR", r"D:\dsh\alpha\work"))
MAILBOX = pathlib.Path(
    __import__("os").environ.get("CI_MAILBOX_DB", r"D:\dsh\alpha\data\mailbox.db"))


def dt(s: str):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _load(path: pathlib.Path, key: str) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def main() -> int:
    events = _load(ACT / "external_events.jsonl", "at")
    rounds = _load(ACT / "activity_log.jsonl", "at")

    print("=" * 66)
    print("Alpha 响应时间构成")
    print("=" * 66)

    print("\n--- 最近的回合 ---")
    for r in rounds[-6:]:
        print(f"  {r.get('at')}  trigger={r.get('trigger'):<16} "
              f"耗时={r.get('elapsed_s')}s  rc={r.get('rc')}")

    waits, elaps = [], []
    for e in events:
        ed = dt(e.get("at", ""))
        if not ed:
            continue
        for r in rounds:
            rd = dt(r.get("at", ""))
            if not rd:
                continue
            wait = (rd.timestamp() - (r.get("elapsed_s") or 0)) - ed.timestamp()
            if 0 <= wait <= 900:
                waits.append(wait)
                elaps.append(r.get("elapsed_s") or 0)
                break

    if waits:
        aw = sum(waits) / len(waits)
        ae = sum(elaps) / len(elaps)
        print(f"\n  ① 唤醒等待  平均 {aw:.0f}s ({aw/60:.1f} 分钟)  "
              f"[检查器 5 分钟轮询 ⇒ 上限 5 分钟]")
        print(f"  ② 回合本身  平均 {ae:.0f}s ({ae/60:.1f} 分钟)  "
              f"[Alpha 在思考 + 调工具]")
        print(f"  ⇒ 慢的主因: {'唤醒等待' if aw > ae else '回合本身耗时'}")

    try:
        conn = sqlite3.connect(f"file:{MAILBOX}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT created_at, sent_at FROM outbox WHERE sent_at IS NOT NULL "
            "ORDER BY created_at DESC LIMIT 5").fetchall()
        delays = []
        for r in rows:
            c, s = dt(r["created_at"]), dt(r["sent_at"])
            if c and s:
                d = (s - c).total_seconds()
                delays.append(d)
                print(f"  ③ 投递延迟  {d:.0f}s  [桥 15 秒轮询]")
        if delays:
            print(f"     平均 {sum(delays)/len(delays):.0f}s")
        conn.close()
    except Exception as e:
        print(f"  ③ 投递: 读不到 ({e})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
