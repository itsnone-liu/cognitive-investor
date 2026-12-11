#!/usr/bin/env python3
"""账本服务的启动器（服务进程持有权威库的那一侧）。

用法：
    python scripts/v3_ledger_service.py --socket <path> --goals-db <db> --budget-db <db>

⚠️ **这个进程必须以对权威库有写权限的身份运行**
（小白马上是 `dorgu`；Alpha 那个 `alpha-svc` 身份**没有**写权限）。

Alpha 侧通过 `CI_LEDGER_SOCKET` 环境变量指向同一个 socket，
`goal_cli` / `budget_cli` 就会自动转发给服务。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.v3.ledger_service import serve   # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="权威账本服务")
    ap.add_argument("--socket", required=True,
                    help=r"socket 路径；Windows 上用命名管道（\\.\pipe\xxx）")
    ap.add_argument("--goals-db", required=True)
    ap.add_argument("--budget-db", required=True)
    ap.add_argument("--alpha-account", default="",
                    help="允许连管道��� Alpha 账户名（本地账户名即可）")
    ap.add_argument("--ready-file", default="",
                    help="就绪后写这个文件（用来等启动）")
    args = ap.parse_args(argv)

    os.environ["CI_GOALS_DB"] = args.goals_db
    os.environ["CI_BUDGET_DB"] = args.budget_db

    if args.ready_file:
        Path(args.ready_file).write_text("ready\n", encoding="utf-8")
    print(f"[ledger-service] serving on {args.socket}", flush=True)
    serve(args.socket, goals_db=args.goals_db, budget_db=args.budget_db,
          account=args.alpha_account)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
