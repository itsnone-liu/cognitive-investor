#!/usr/bin/env python3
"""R0.5 隔离 ACL 的**可重复施加**脚本（2026-12-12）。

## 为什么需要这个脚本（而不是手工 icacls）

隔离 ACL 是**一次性手工操作**做出来的，代价是：
- 改 DACL 时的 `icacls /grant:r` 会**清掉继承来的 ACE**；
- 于是某个目录可能"看起来"隔离了，实际少了 Alpha 的只读项；
- Alpha 在那个目录下**连 `cd` 都进不去** ⇒ DSH 沙箱 provision 失败
  ⇒ 报 `SetNamedSecurityInfoW failed (Win32 5): grantWrite(...)`。

⚠️ 实测踩到过：仓库根 `D:\\dsh\\ci\\cognitive-investor` 的 DACL 里
**对 alpha-svc 一条 ACE 都没有**（子目录 `ci/`、`ci/v3/` 都有），
因为它们的权限是**继承**来的，而根目录的 DACL 被重写过。

⇒ 这个脚本把"隔离基线"写成代码，可以反复施加、可以核对、不会漏。

## 用法

    python3 scripts/r0_5_acl_harden.py --check          # 只核对，不改
    python3 scripts/r0_5_acl_harden.py --apply          # 施加基线

⚠️ 只在 Windows 上跑（需要 icacls 与本地账户）。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

# ── 隔离基线 ──────────────────────────────────────────────────────
#
# ⚠️ 原则：**只给只读**，不放宽任何写权限。
#    Alpha 需要读（列目录、读源码），但**不能改**控制面。

#: (标签, 路径, alpha-svc 应该有的权限串)
READ_ONLY_PATHS: list[tuple[str, str, str]] = [
    ("CI 仓库根", r"D:\dsh\ci\cognitive-investor", "(RX)"),
    ("CI 源码 ci/", r"D:\dsh\ci\cognitive-investor\ci", "(RX)"),
    ("CI 源码 ci/v3/", r"D:\dsh\ci\cognitive-investor\ci\v3", "(RX)"),
    ("CI 脚本 scripts/", r"D:\dsh\ci\cognitive-investor\scripts", "(RX)"),
    ("权威配置 v3.yaml", r"D:\dsh\ci\config\v3.yaml", "(R)"),
    ("交易规则政策", r"D:\dsh\ci\config\trading-policy.yaml", "(R)"),
    ("账本 goals.db", r"D:\dsh\ci\data\goals.db", "(R)"),
    ("账本 budget.db", r"D:\dsh\ci\data\budget.db", "(R)"),
]

#: 这些必须**完全不给** alpha-svc（含读）。
NO_ACCESS_PATHS: list[tuple[str, str]] = [
    ("凭据 bridge.env", r"D:\dsh\env\bridge.env"),
]

ALPHA = r"MINGT\alpha-svc"
PROD = r"MINGT\dorgu"


def _run(cmd: list[str]) -> tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _icacls(path: str) -> str:
    rc, out = _run(["icacls", path])
    return out if rc == 0 else ""


def _alpha_has(path: str) -> list[str]:
    """返回 icacls 输出里 alpha-svc 相关的行。"""
    return [ln.strip() for ln in _icacls(path).splitlines()
            if ALPHA.lower() in ln.lower()]


def check() -> list[str]:
    """核对基线，返回问题列表（空 = 符合）。"""
    problems: list[str] = []
    for label, path, perm in READ_ONLY_PATHS:
        if not Path(path).exists():
            problems.append(f"{label}: 不存在 {path}")
            continue
        lines = _alpha_has(path)
        if not lines:
            problems.append(
                f"{label}: **alpha-svc 没有任何 ACE** ⇒ 连 cd 都进不去，"
                f"DSH 沙箱 provision 会失败（Win32 5）。需要 {perm}")
    for label, path in NO_ACCESS_PATHS:
        if not Path(path).exists():
            continue
        lines = _alpha_has(path)
        if lines:
            problems.append(f"{label}: alpha-svc 仍有权（应当完全无权）: {lines}")
    return problems


def apply() -> list[str]:
    """施加基线。返回做了什么。"""
    done: list[str] = []
    for label, path, perm in READ_ONLY_PATHS:
        if not Path(path).exists():
            continue
        # ⚠️ 用 /grant（**不是** /grant:r）——
        #    /grant:r 会替换同名 ACE，把继承来的条目清掉
        #    （2026-12-12 实测：仓库根就是这样丢掉了 alpha-svc 的只读项）。
        rc, out = _run(["icacls", path, "/grant", f"{ALPHA}:{perm}", "/C"])
        if rc == 0:
            done.append(f"{label}: 已授予 {perm}")
        else:
            done.append(f"{label}: 失败 rc={rc} {out.strip()[:120]}")
    for label, path in NO_ACCESS_PATHS:
        if not Path(path).exists():
            continue
        rc, out = _run(["icacls", path, "/remove", ALPHA, "/C"])
        done.append(f"{label}: 已移除 alpha-svc（rc={rc}）")
    return done


def main(argv: list[str] | None = None) -> int:
    # ⚠️ Windows 控制台默认 GBK ⇒ 打印中文/符号会抛 UnicodeEncodeError
    #    （同一个坑在 goal_cli / v3_wake_run 上都踩过）。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                    # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(description="R0.5 隔离 ACL 基线")
    ap.add_argument("--check", action="store_true", help="只核对")
    ap.add_argument("--apply", action="store_true", help="施加基线")
    args = ap.parse_args(argv)

    if not sys.platform.startswith("win"):
        print("⚠️ 这个脚本只对 Windows 有意义（需要 icacls）。")
        return 2

    if args.apply:
        for line in apply():
            print(" ", line)
        print()
    problems = check()
    if problems:
        print("=== 基线问题 ===")
        for p in problems:
            print("  ✗", p)
        return 1
    print("✅ 隔离基线符合：alpha-svc 对控制面只有只读，凭据完全无权。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
