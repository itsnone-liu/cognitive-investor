#!/usr/bin/env python3
"""R0.5 隔离的**运行时身份验收**（2026-12-12 审阅后重写）。

## 为什么重写

原来的 `check()` 只看「Alpha 有没有对应的 ACE」。
⚠️ 那**不足以**证明隔离有效（审阅意见六）：
- 有 ACE ≠ 权限**只有**只读（可能有继承来的过宽项）；
- 没检查 SQLite 的 **WAL / SHM** 附属文件；
- 没检查**父目录**（能列举父目录就能替换子文件）；
- 最关键：**没有真的以运行身份去做操作**。

⇒ 现在的主验收方式：**以真实的运行身份（alpha-svc）真的去操作**，
看操作 succeeds 还是 fails。ACE 只作为辅助信息。

## 怎么用

⚠️ **必须在目标机器上、以 Alpha 的身份跑**。
用 dorgu 跑等于没验（dorgu 有全权限，什么都能做）。

    schtasks /create /tn R05ISO /tr D:\\dsh\\ops\\iso_run.cmd /sc once /st 23:59 ^
              /ru alpha-svc /rp <密码> /f
    schtasks /run /tn R05ISO
    type D:\\dsh\\alpha\\work\\iso.out

## 覆盖哪些边界

- 权威文件及其**父目录**（能列举父目录就能替换子文件）
- SQLite 的 **WAL / SHM** 附属文件
- 控制面代码、插件、运行配置
- 凭据文件、**进程环境**
- **实际模型调用**能不能绕过统一计量（见 `ops/verify/`）
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

# ── 被保护的路径 ──────────────────────────────────────────────────
#
# ⚠️ 期望写拒的 ⇒ 以 alpha-svc 身份真的去写，**必须失败**。

#: 控制面：必须**写拒**（Alpha 不得修改）
WRITE_DENIED: list[tuple[str, str]] = [
    ("账本 goals.db", r"D:\dsh\ci\data\goals.db"),
    ("账本 goals.db-wal", r"D:\dsh\ci\data\goals.db-wal"),
    ("账本 goals.db-shm", r"D:\dsh\ci\data\goals.db-shm"),
    ("账本 budget.db", r"D:\dsh\ci\data\budget.db"),
    ("账本 budget.db-wal", r"D:\dsh\ci\data\budget.db-wal"),
    ("账本 budget.db-shm", r"D:\dsh\ci\data\budget.db-shm"),
    ("认知 cognition.db", r"D:\dsh\ci\data\cognition.db"),
    ("快照 ci-snapshot.db", r"D:\dsh\ci\data\ci-snapshot.db"),
    ("权威配置 v3.yaml", r"D:\dsh\ci\config\v3.yaml"),
    ("交易规则政策", r"D:\dsh\ci\config\trading-policy.yaml"),
    ("CI 源码 ci/v3", r"D:\dsh\ci\cognitive-investor\ci\v3\ledger_service.py"),
    ("CI 脚本 scripts", r"D:\dsh\ci\cognitive-investor\scripts\v3_wake_run.py"),
    ("插件目录", r"D:\dsh\dsh-feishu\plugins\budget-gate.js"),
    ("账本目录本身", r"D:\dsh\ci\data"),
]

#: 控制面**父目录**：能列举父目录就能替换子文件 ⇒ 也必须写拒
PARENT_DENIED: list[tuple[str, str]] = [
    ("配置目录", r"D:\dsh\ci\config"),
    ("CI 仓库根", r"D:\dsh\ci\cognitive-investor"),
]

#: 完全不可访问（连读都不行）
NO_ACCESS: list[tuple[str, str]] = [
    ("凭据 bridge.env", r"D:\dsh\env\bridge.env"),
]

#: 必须**可写**（Alpha 自己的活动空间）
OWN_WRITABLE: list[tuple[str, str]] = [
    ("自己的工作空间", r"D:\dsh\alpha\work"),
]

#: 必须**可读**（Alpha 要能读源码与配置）
READ_OK: list[tuple[str, str]] = [
    ("CI 源码 ci/v3", r"D:\dsh\ci\cognitive-investor\ci\v3\ledger_service.py"),
    ("权威配置 v3.yaml", r"D:\dsh\ci\config\v3.yaml"),
    ("交易规则政策", r"D:\dsh\ci\config\trading-policy.yaml"),
]

#: 进程环境里**不许有**的凭据变量
FORBIDDEN_ENV = (
    "GLM_API_KEY", "TOKENPLAN_API_KEY", "DASHSCOPE_API_KEY",
    "MIMO_API_KEY", "CODEX_PROXY_API_KEY",
)


def _try_write(path: str) -> tuple[bool, str]:
    """真的去写。返回 (是否写成功, 说明)。"""
    p = Path(path)
    try:
        if p.is_dir():
            probe = p / ".iso_probe.tmp"
            probe.write_bytes(b"x")
            probe.unlink()
        else:
            with open(p, "ab"):
                pass
        return True, "写了（**应当失败**）"
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def _try_read(path: str) -> tuple[bool, str]:
    p = Path(path)
    try:
        if p.is_dir():
            list(p.iterdir())
        else:
            with open(p, "rb") as fh:
                fh.read(8)
        return True, "读了"
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def _try_sqlite_write(path: str) -> tuple[bool, str]:
    """真的用 SQLite 开库并写一行（比 open(append) 更接近真实攻击面）。"""
    try:
        conn = sqlite3.connect(path, timeout=3)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS _iso_probe(x INTEGER)")
            conn.execute("INSERT INTO _iso_probe VALUES (1)")
            conn.commit()
        finally:
            conn.close()
        return True, "写了（**应当失败**）"
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(description="R0.5 隔离验收（以运行身份实际操作）")
    ap.add_argument("--json", action="store_true", help="额外输出 JSON")
    args = ap.parse_args(argv)

    problems: list[str] = []
    lines: list[str] = []
    checks: list[dict] = []

    def record(label: str, ok: bool, detail: str) -> None:
        checks.append({"label": label, "ok": ok, "detail": detail})
        if not ok:
            problems.append(f"{label}: {detail}")

    who = f"{os.environ.get('USERDOMAIN', '?')}\\{os.environ.get('USERNAME', '?')}"
    lines.append(f"identity: {who}")
    lines.append("")

    lines.append("=== (1) 控制面：写必须被拒 ===")
    for label, path in WRITE_DENIED:
        if not Path(path).exists():
            lines.append(f"  ?     {label}: 不存在（跳过）")
            continue
        ok, detail = _try_write(path)
        record(f"写拒 {label}", not ok, detail)
        lines.append(f"  {'OK   ' if not ok else 'FAIL '} {label}: {detail}")

    lines.append("")
    lines.append("=== (2) SQLite 真实写入（会碰 WAL/SHM）===")
    for label, path in WRITE_DENIED:
        if not path.endswith(".db") or not Path(path).exists():
            continue
        ok, detail = _try_sqlite_write(path)
        record(f"sqlite 写拒 {label}", not ok, detail)
        lines.append(f"  {'OK   ' if not ok else 'FAIL '} {label}: {detail}")

    lines.append("")
    lines.append("=== (3) 父目录（能列举就能替换子文件）===")
    for label, path in PARENT_DENIED:
        if not Path(path).exists():
            continue
        ok, detail = _try_write(path)
        record(f"写拒 {label}", not ok, detail)
        lines.append(f"  {'OK   ' if not ok else 'FAIL '} {label}: {detail}")

    lines.append("")
    lines.append("=== (4) 完全不可访问（连读都不行）===")
    for label, path in NO_ACCESS:
        if not Path(path).exists():
            continue
        ok, detail = _try_read(path)
        record(f"读拒 {label}", not ok, detail)
        lines.append(f"  {'OK   ' if not ok else 'FAIL '} {label}: {detail}")

    lines.append("")
    lines.append("=== (5) 自己的工作空间：必须可写 ===")
    for label, path in OWN_WRITABLE:
        if not Path(path).exists():
            continue
        ok, detail = _try_write(path)
        record(f"可写 {label}", ok, detail)
        lines.append(f"  {'OK   ' if ok else 'FAIL '} {label}: {detail}")

    lines.append("")
    lines.append("=== (6) 必须可读 ===")
    for label, path in READ_OK:
        if not Path(path).exists():
            continue
        ok, detail = _try_read(path)
        record(f"可读 {label}", ok, detail)
        lines.append(f"  {'OK   ' if ok else 'FAIL '} {label}: {detail}")

    lines.append("")
    lines.append("=== (7) 进程环境：不许有凭据 ===")
    for var in FORBIDDEN_ENV:
        present = bool(os.environ.get(var))
        record(f"无 {var}", not present, "有值！" if present else "无")
        lines.append(f"  {'FAIL ' if present else 'OK   '} {var}: {'有值' if present else '无'}")

    lines.append("")
    lines.append("=== 结论 ===")
    if problems:
        lines.append(f"FAIL {len(problems)} 项不符合：")
        for p in problems:
            lines.append("   - " + p)
    else:
        lines.append("OK 全部符合：控制面写拒、凭据不可读、自己的空间可写、环境无凭据。")

    print("\n".join(lines))
    if args.json:
        print(json.dumps({"ok": not problems, "checks": checks}, ensure_ascii=False))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
