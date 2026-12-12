"""Alpha 活动状态的 CLI（R2）——Alpha 通过它表达自己的活动意图。

## 边界

> Alpha 可以自行生成、修改或取消唤醒意图。
> Runtime 读取的是数据，而不是执行其中的命令。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ci.v3.activity import ActivityStore, RunState, WakeIntent


def _dir() -> Path:
    env = os.environ.get("CI_ACTIVITY_DIR")
    if env:
        return Path(env)
    return Path.home() / ".dsh-v3" / "activity"


def _out(obj: dict) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    return 0


def _cmd_sleep(args, store) -> int:
    """安排下一次醒来（Alpha 自己的决定，Runtime 不审批）。"""
    intent = WakeIntent.make(
        wake_at=args.at,
        delay_seconds=args.delay_seconds,
        reason=args.reason,
        continuation=args.continuation,
    )
    store.save_wake(intent)
    return _out({"ok": True, "intent": intent.to_dict()})


def _cmd_wake_now(args, store) -> int:
    store.clear_wake()
    return _out({"ok": True, "cancelled": True})


def _cmd_status(args, store) -> int:
    run = store.load_run()
    wake = store.load_wake()
    return _out({
        "ok": True,
        "run": run.to_dict() if run else None,
        "wake_intent": wake.to_dict() if wake else None,
    })


def _cmd_handoff(args, store) -> int:
    text = args.text
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    store.save_checkpoint(text or "")
    return _out({"ok": True, "chars": len(text or "")})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Alpha 活动状态（R2）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sleep")
    sp.add_argument("--at", default="")
    sp.add_argument("--delay-seconds", type=float, default=0.0)
    sp.add_argument("--reason", default="")
    sp.add_argument("--continuation", default="new_session")

    sub.add_parser("wake-now")
    sub.add_parser("status")

    hp = sub.add_parser("handoff")
    hp.add_argument("--text", default="")
    hp.add_argument("--file", default="")

    args = ap.parse_args(argv)
    store = ActivityStore(_dir())
    handlers = {
        "sleep": _cmd_sleep,
        "wake-now": _cmd_wake_now,
        "status": _cmd_status,
        "handoff": _cmd_handoff,
    }
    return handlers[args.cmd](args, store)


if __name__ == "__main__":
    raise SystemExit(main())
