"""Alpha 工作空间的**卫生检查**（观察期用）。

## 看什么

Alpha 在自主活动里会留下大量**一次性探针脚本**（`_probe_*.py`）——
拉一个数据、算一个指标、看一眼就扔。

⚠️ 这**不是**缺陷，是它的工作方式。
但它关系到研究重点 **3.3「能力的自主发展」**：

| 现象 | 含义 |
|---|---|
| 探针脚本**只增不减** | 工具只增不复用 ⇒ 反向信号 |
| 探针脚本**被复用**（同名被改写） | 工具在迭代 ⇒ 正向信号 |
| 出现**配对结构**（采集 + 分析） | 工具链开始组织 ⇒ 强正向信号 |

⇒ 本脚本**只统计，不清理**。
   ⚠️ **不要替它清理** —— 删掉它的探针会破坏"它自己决定保留什么"这个观察对象。
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
from collections import Counter
from datetime import datetime, timedelta

for s in (sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ACT = pathlib.Path(
    os.environ.get("CI_ACTIVITY_DIR", r"D:\dsh\alpha\work"))


def main() -> int:
    work = ACT
    if not work.is_dir():
        print(f"工作空间不存在: {work}")
        return 1

    print("=" * 66)
    print(f"Alpha 工作空间卫生检查: {work}")
    print("=" * 66)

    # ① 探针脚本（一次性）
    probes = sorted(p for p in work.glob("_*.py"))
    probes += sorted(p for p in work.glob("_*.mjs"))
    print(f"\n[1] 一次性探针脚本（_*）: {len(probes)}")
    if probes:
        by_day = Counter()
        for p in probes:
            try:
                d = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d")
            except OSError:
                d = "?"
            by_day[d] += 1
        for d, n in sorted(by_day.items()):
            print(f"    {d}: {n}")

    # ② 常驻工具（非 _ 前缀的脚本）
    tools = sorted(p for p in work.glob("*.py") if not p.name.startswith("_"))
    print(f"\n[2] 常驻工具（去掉 _ 前缀）: {len(tools)}")
    for p in tools:
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
        except OSError:
            mt = "?"
        print(f"    {p.name:<34} {p.stat().st_size:>7}B  {mt}")

    # ③ 配对结构（xxx.py + xxx 的输出/日志）
    print("\n[3] 采集/分析配对（同名 py + 同名前缀的其他文件）")
    stems = {p.stem for p in tools}
    pairs = []
    for st in sorted(stems):
        sibs = [q.name for q in work.glob(st + "*")
                if q.name != st + ".py" and q.is_file()]
        if sibs:
            pairs.append((st, sibs))
    if pairs:
        for st, sibs in pairs:
            print(f"    {st}.py  +  {', '.join(sibs)}")
    else:
        print("    （没有配对结构）")

    # ④ 研究材料
    for sub in ("research", "data"):
        d = work / sub
        if not d.is_dir():
            continue
        files = [p for p in d.iterdir() if p.is_file()]
        print(f"\n[4] {sub}/: {len(files)} 个文件")
        recent = sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:5]
        for p in recent:
            mt = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
            print(f"    {p.name:<46} {p.stat().st_size:>8}B  {mt}")

    # ⑤ 最近 3 天的新增
    print("\n[5] 最近 3 天新增文件（工作空间根 + research/data）")
    cutoff = (datetime.now() - timedelta(days=3)).timestamp()
    added = []
    for p in list(work.iterdir()) + list((work / "research").glob("*")) \
            + list((work / "data").glob("*")):
        if p.is_file():
            try:
                if p.stat().st_mtime > cutoff:
                    added.append(p)
            except OSError:
                pass
    for p in sorted(added, key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
        mt = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
        print(f"    {p.name:<46} {p.stat().st_size:>8}B  {mt}")
    print(f"    共 {len(added)} 个")

    print("\n⚠️ 只统计不清理 —— 它的探针脚本是研究重点 3.3 的观察对象。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
