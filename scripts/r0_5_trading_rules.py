"""R0.5-b：逐项核实**当前实际执行**的交易规则（不重新设计）。

用户 2026-12-12 的决定：
> 最终以部署环境中的 `v3.yaml` 及其明确引用的受保护交易规则配置为唯一权威来源。
> 可以独立设置一份 `trading-policy.yaml`，由用户管理，`v3.yaml` 引用。
> 但这不是要求重新设计交易规则。**先逐项核实当前实际执行的规则，
> 将已有数值完整迁移过去。**

⇒ 本脚本的产出就是那份"已有数值完整清单"的依据：
**以代码里真正被强制执行的常量/配置为准**，而不是以某份 yaml 为准。

用法：python3 scripts/r0_5_trading_rules.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def scan_source(rel: str, patterns: tuple[str, ...]) -> list[tuple[str, str]]:
    """从源码里抽出常量与其值（按行）。"""
    out: list[tuple[str, str]] = []
    path = ROOT / rel
    if not path.exists():
        return out
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = re.match(r"\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.+?)\s*(#.*)?$", line)
        if not m:
            continue
        name, value = m.group(1), m.group(2)
        if any(re.search(p, name) for p in patterns):
            out.append((f"{rel}:{i} {name}", value))
    return out


def main() -> int:
    print("=" * 74)
    print("交易规则：当前**实际被强制执行**的数值（按代码，不按 yaml）")
    print("=" * 74)

    groups = {
        "① 盘中下单时间窗（paper broker 强制）": (
            "ci/broker/paper.py",
            (r"^(OPEN|PM_OPEN|CLOSE)_", r"^MAX_CARRY_DAYS$")),
        "② 仓位/资金限制（BrokerConfig）": (
            "ci/broker/paper.py",
            (r"max_position_pct", r"max_", r"^FEE|^SLIPPAGE|^COMMISSION")),
        "③ V3 侧的交易窗口映射与阶段订单上限（workspace DEFAULT_CONFIG）": (
            "ci/v3/workspace.py",
            (r"stages", r"max_orders_per_stage")),
    }
    for title, (rel, pats) in groups.items():
        print(f"\n{title}")
        rows = scan_source(rel, pats)
        for k, v in rows:
            print(f"    {k} = {v}")
        if not rows:
            print("    （未在该文件按常量形式找到）")

    print()
    print("=" * 74)
    print("BrokerConfig 的实际字段与默认值（构造处）")
    print("=" * 74)
    text = (ROOT / "ci/broker/paper.py").read_text(encoding="utf-8")
    for m in re.finditer(r"class BrokerConfig\b.*?(?=\n@dataclass|\nclass |\n    def )",
                         text, re.S):
        block = m.group(0)
        print("\n".join("    " + l for l in block.splitlines()[:40]))
        break

    print()
    print("=" * 74)
    print("config/default.yaml 的 trading/shadow 段（**另一份**规则来源）")
    print("=" * 74)
    y = (ROOT / "config/default.yaml").read_text(encoding="utf-8")
    in_block = False
    for line in y.splitlines():
        if re.match(r"^(trading|shadow|budget):", line):
            in_block = True
            print(f"  {line}")
            continue
        if in_block:
            if line and not line[0].isspace():
                in_block = False
                continue
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
