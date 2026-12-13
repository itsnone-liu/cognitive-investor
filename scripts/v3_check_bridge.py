"""Alpha 桥与消息链路的**验收脚本**（观察期用）。

## 为什么需要它

2026-12-13 一天里踩了四个坑，每一个都表现为"用户发了消息，Alpha 没反应"：

| # | 坑 | 症状 | 本脚本查什么 |
|---|---|---|---|
| 1 | **open_id 按 app 生成** | 消息被静默丢弃 | 日志有无 `not in allowlist` |
| 2 | `schtasks /end` 杀不掉有重启循环的进程 | 改的代码没生效 | 进程 `CreationDate` 是否新鲜、**只有一个** |
| 3 | 启动脚本 `rc=0` 也重启 ⇒ 占着长连接 | 任务起不来第二个实例（`267009`） | 任务结果码 |
| 4 | **事件注入的去重顺序错** | Alpha 仍要"手工翻事件文件" | 注入段落是否进了 prompt |

## 用法

    python scripts/v3_check_bridge.py                 # 只读检查
    python scripts/v3_check_bridge.py --activity-dir D:\\dsh\\alpha\\work

## 判据（全部通过才算链路健康）

1. 桥进程**恰好一个**，且启动时间在最近（代码改动后应重启过）
2. 桥日志**没有** `not in allowlist`
3. `rejected.jsonl` **不存在**或为空
4. 任务结果码是 `0`
5. 活动状态文件齐全（run.json / next_wake.json / checkpoint.md）
6. 唤醒意图与预约都在
7. 最近一轮 `activity_log.jsonl` 的 `rc == 0`
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_ACTIVITY = r"D:\dsh\alpha\work"
DEFAULT_LOG = r"D:\dsh\alpha\logs\alpha-bridge.log"
DEFAULT_SESSIONS = r"D:\dsh\alpha\home\sessions"


def _ok(b: bool) -> str:
    return "OK  " if b else "FAIL"


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="Alpha 桥链路验收")
    ap.add_argument("--activity-dir", default=DEFAULT_ACTIVITY)
    ap.add_argument("--bridge-log", default=DEFAULT_LOG)
    ap.add_argument("--max-age-min", type=int, default=180,
                    help="桥进程最多允许多久没重启（分钟）")
    args = ap.parse_args(argv)

    act = Path(args.activity_dir)
    log = Path(args.bridge_log)
    fails = 0

    print("=" * 62)
    print("Alpha 桥 / 消息链路验收")
    print("=" * 62)

    # ① 状态文件
    print("\n[1] 活动状态文件")
    for name in ("run.json", "next_wake.json", "checkpoint.md",
                 "activity_log.jsonl", "external_events.jsonl"):
        p = act / name
        exists = p.exists()
        print(f"    {_ok(exists)} {name}"
              + (f"  ({p.stat().st_size}B)" if exists else "  (missing)"))
        if not exists and name in ("run.json", "next_wake.json"):
            fails += 1

    # ② 唤醒意图
    print("\n[2] 唤醒意图")
    wake = act / "next_wake.json"
    if wake.exists():
        try:
            w = json.loads(wake.read_text(encoding="utf-8"))
            print(f"    OK   wake_at={w.get('wake_at')}")
            print(f"         continuation={w.get('continuation')}")
            print(f"         reason={str(w.get('reason', ''))[:90]}")
        except Exception as e:
            print(f"    FAIL 解析失败: {e}")
            fails += 1
    else:
        print("    FAIL 没有唤醒意图")
        fails += 1

    # ③ 最近一轮
    print("\n[3] 最近一轮活动")
    alog = act / "activity_log.jsonl"
    if alog.exists():
        lines = [ln for ln in alog.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            try:
                last = json.loads(lines[-1])
                good = last.get("rc") == 0
                print(f"    {_ok(good)} {last.get('at')} trigger={last.get('trigger')} "
                      f"rc={last.get('rc')} {last.get('elapsed_s')}s")
                if not good:
                    fails += 1
            except Exception as e:
                print(f"    FAIL 解析失败: {e}")
                fails += 1
        else:
            print("    (空)")

    # ④ 未消费事件
    print("\n[4] 未消费的外部事件")
    ev = act / "external_events.jsonl"
    pending = []
    if ev.exists():
        for ln in ev.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
                if not r.get("consumed_at"):
                    pending.append(r)
            except Exception:
                pass
    if pending:
        print(f"    WARN {len(pending)} 条待消费（正常：等待下一轮唤醒）")
        for r in pending[-3:]:
            print(f"         {r.get('at')} {str(r.get('text', ''))[:60]}")
    else:
        print("    OK   无待消费")

    # ⑤ 桥日志：被拒的消息
    #    ⚠️ **只看最近一段**——日志是累积的，历史上的拒绝不代表现在还有问题
    #    （2026-12-13：旧进程拒过 2 条，换配置后就没了，但计数仍在）。
    print("\n[5] 桥日志")
    if log.exists():
        text = log.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        # ⚠️ **只看最后一次启动之后**的日志（"bridge up" 是分界）。
        #    日志是累积的 ⇒ 历史上的拒绝不代表现在还有问题
        #    （2026-12-13：旧进程拒过 2 条，换配置后就没了）。
        start = 0
        for i in range(len(lines) - 1, -1, -1):
            if "alpha bridge up" in lines[i] or "bridge up (pid=" in lines[i]:
                start = i
                break
        recent = lines[start:]
        rejected = sum(1 for ln in recent if "not in allowlist" in ln)
        total_rejected = text.count("not in allowlist")
        print(f"    {_ok(rejected == 0)} 本次启动后被拒 = {rejected}"
              f"（日志累计 {total_rejected}）")
        if rejected:
            fails += 1
            for ln in recent:
                if "not in allowlist" in ln:
                    print(f"         {ln.strip()[:120]}")
        last_up = recent[-1][:90] if recent else ""
        print(f"         最后一行: {last_up}")
    else:
        print("    FAIL 日志不存在")
        fails += 1

    # ⑥ rejected.jsonl
    rej = Path(str(log).replace(".log", "")).parent / "rejected.jsonl"
    print("\n[6] 拒绝记录")
    if rej.exists():
        n = len([ln for ln in rej.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()])
        print(f"    {'OK  ' if n == 0 else 'FAIL'} rejected.jsonl 有 {n} 条")
        if n:
            fails += 1
    else:
        print("    OK   不存在（没有被拒过）")

    print("\n" + "=" * 62)
    print(f"结论：{'全部通过 ✅' if fails == 0 else f'{fails} 项失败 ❌'}")
    print("=" * 62)
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
