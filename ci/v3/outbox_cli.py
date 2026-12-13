"""outbox 的 CLI 桥（供投递器用）。

## 为什么需要它

Alpha 的消息投递是**独立进程**的事（`outbox.py` 的设计前提）：
Alpha 只 enqueue，发送由投递器做 —— 这样"发消息"不会成为模型的一次工具调用，
也无法在 Alpha 暂停时继续外发。

⇒ 投递器（Alpha 桥）通过这个 CLI 读 outbox、标记已发。
⇒ **Alpha 自己不调用它**（Alpha 只用 `outbox.enqueue`）。

## 用法

    python -m ci.v3.outbox_cli pending
    python -m ci.v3.outbox_cli mark-sent --id <oid> [--message-id <mid>]
    python -m ci.v3.outbox_cli stats
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ci.v3.outbox import Outbox


def _db() -> Path:
    """outbox 数据库路径。

    ⚠️ 优先级：`CI_MAILBOX_DB` → `ALPHA_MAILBOX_DB` → `DSH_V3_ROOT/data/mailbox.db`
    """
    for key in ("CI_MAILBOX_DB", "ALPHA_MAILBOX_DB"):
        v = os.environ.get(key)
        if v:
            return Path(v)
    root = os.environ.get("DSH_V3_ROOT")
    if root:
        return Path(root) / "data" / "mailbox.db"
    return Path.home() / ".dsh-v3" / "data" / "mailbox.db"


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="outbox 投递桥")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("pending")
    sub.add_parser("stats")

    ms = sub.add_parser("mark-sent")
    ms.add_argument("--id", required=True)
    ms.add_argument("--message-id", default="")

    args = ap.parse_args(argv)
    mb = Outbox(_db())

    if args.cmd == "pending":
        print(json.dumps({"ok": True, "rows": mb.pending(limit=10)},
                         ensure_ascii=False))
        return 0
    if args.cmd == "mark-sent":
        mb.mark_sent(args.id, args.message_id)
        print(json.dumps({"ok": True, "id": args.id}, ensure_ascii=False))
        return 0
    if args.cmd == "stats":
        print(json.dumps({"ok": True, **mb.stats()}, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
