#!/usr/bin/env python3
"""生成张力质量评测集的**候选清单**（不含标注）。

2026-12-08。为什么要评测集：张力检测现在只产出十几个样本，
而"假张力"会误导认知重构触发器。没有评测就没有验收标准
（这与我在"去重幂等"上吃过的亏是同一类）。

用法：
    python3 scripts/build_tension_evalset.py --out docs/v3/tension-evalset-candidates.md

产出：按重叠度分层的候选对，附 A/B 全文，供人工标注
（真张力 / 语义重复 / 无关 / 版本迭代）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci.v3.cognition import CognitionStore          # noqa: E402
from ci.v3.structure import structural_tension_pairs  # noqa: E402

# 分层抽样：重叠度高的最可能真，低的最可能误报——都要看
BANDS = [(0.50, 1.01, "高重叠（≥0.50）"), (0.30, 0.50, "中重叠（0.30~0.50）"),
         (0.20, 0.30, "低重叠（0.20~0.30）"), (0.00, 0.20, "极低重叠（<0.20）")]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/root/.dsh-v3/data/cognition.db")
    ap.add_argument("--out", default="docs/v3/tension-evalset-candidates.md")
    ap.add_argument("--per-band", type=int, default=8)
    ap.add_argument("--min-overlap", type=float, default=0.18)
    args = ap.parse_args(argv)

    store = CognitionStore(args.db)
    pairs = structural_tension_pairs(store, min_overlap=args.min_overlap, limit=500)

    lines = [
        "# 张力候选清单（待人工标注）",
        "",
        f"生成时间：{__import__('datetime').datetime.now().isoformat(timespec='seconds')}",
        f"候选总数：{len(pairs)}（min_overlap={args.min_overlap}）",
        "",
        "标注方式：每条选一个 —— `真张力` / `语义重复` / `无关` / `版本迭代`。",
        "「语义重复」与「版本迭代」是**必须区分**的两类误报：",
        "前者是同一件事换个说法（不该算张力），后者是新版本取代旧版本",
        "（算演进，不算矛盾）。",
        "",
    ]
    n = 0
    for lo, hi, label in BANDS:
        band = [p for p in pairs if lo <= p["overlap"] < hi]
        band.sort(key=lambda p: -p["overlap"])
        lines += [f"## {label} —— 抽 {min(args.per_band, len(band))} / 共 {len(band)}", ""]
        for p in band[:args.per_band]:
            n += 1
            lines += [
                f"### #{n}  重叠={p['overlap']:.2f}  极性={p['polarity']}",
                "",
                f"- **A** [{p['src_kind']}] `{p['src']}`",
                f"  {p['src_claim']}",
                f"- **B** [{p['dst_kind']}] `{p['dst']}`",
                f"  {p['dst_claim']}",
                "",
                "**标注：** 真张力 / 语义重复 / 无关 / 版本迭代",
                "",
            ]
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")
    print(f"写出 {n} 条候选 → {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
