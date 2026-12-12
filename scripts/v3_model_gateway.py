#!/usr/bin/env python3
"""模型网关的启动器（R0.5 步骤 4）。

用法：
    python scripts/v3_model_gateway.py --spec <upstreams.yaml> \
        --port 8788 --budget-db <db> [--pool default]

⚠️ **这个进程持有 provider 凭据** ⇒ 必须以有读权限的身份运行
（小白马上是 `dorgu`）。Alpha 那个 `alpha-svc` 身份**只**知道网关地址。

⚠️ 凭据**从环境变量取**（`api_key_env` 指定的那些），不写在配置文件里：
配置文件本身是可以放在 Alpha 能读的地方的。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.v3.model_gateway import serve   # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模型网关（R0.5 步骤 4）")
    ap.add_argument("--spec", required=True,
                    help="上游 provider 表（YAML：名字 → base_url/api_key_env/model_map）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--budget-db", required=True, help="权威预算账本路径")
    ap.add_argument("--pool", default="default")
    ap.add_argument("--day-offset-hours", type=int, default=8)
    ap.add_argument("--port-file", default="",
                    help="把实际监听的端口写到这个文件（端口写 0 时有用）")
    ap.add_argument("--caller-token", default="",
                    help="调用者令牌（可选）。本地 HTTP 地址**不等于**身份认证"
                         "（同机任何进程都能打这个端口）⇒ 配了就必须在"
                         "请求头 X-CI-Caller-Token 里带对，否则 401。")
    args = ap.parse_args(argv)

    serve(args.host, args.port,
          spec_path=args.spec, budget_db=args.budget_db,
          pool=args.pool, day_offset_hours=args.day_offset_hours,
          port_file=args.port_file or None,
          caller_token=args.caller_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
