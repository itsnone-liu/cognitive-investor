"""A 学习闭环的干跑验证（2026-12-07）。

在**真实 V3 数据副本**上验证 A02 修复后的闭环，不写生产库、不调模型：
- research episode 是否进入种子（A02）
- covered 是否逐 ID 展开（A05）
- 主题分组是否形成跨轮证据组
- 晋升判定在真实数据上的结论

用法：
    python3 scripts/v3_learn_closure_check.py [--db PATH]
默认读 /root/.dsh-v3/data/cognition.db 的副本。
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci.v3.cognition import CognitionStore          # noqa: E402
from ci.v3.learn import _assess_span, _research_topic, select_seeds  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/root/.dsh-v3/data/cognition.db")
    args = ap.parse_args()

    src = Path(args.db)
    if not src.exists():
        print(f"找不到 {src}")
        return 1
    tmp = Path(tempfile.mkdtemp()) / "cognition.db"
    shutil.copy2(src, tmp)
    st = CognitionStore(tmp)

    print("=" * 70)
    print("A 学习闭环干跑验证（只读副本）")
    print("=" * 70)
    print(f"源库：{src}")
    print(f"统计：{st.stats()}")

    # ---- 1) research episode 覆盖情况
    research = st.episodes(kind="research", limit=200)
    print(f"\n[1] research episode：{len(research)} 条")
    topics: dict[str, list[dict]] = {}
    for ep in research:
        topics.setdefault(_research_topic(ep), []).append(ep)
    for t, eps in topics.items():
        times = sorted(e["at"] for e in eps)
        print(f"    主题「{t[:44]}」× {len(eps)}")
        print(f"      时间跨度：{times[0]} → {times[-1]}")

    # ---- 2) covered 逐 ID 展开
    raw_derived = [r["derived_from"] for r in st._conn.execute(  # noqa: SLF001
        "SELECT derived_from FROM nodes WHERE derived_from IS NOT NULL")]
    multi = [d for d in raw_derived if d and "," in d]
    print(f"\n[2] nodes.derived_from：{len(raw_derived)} 条，其中逗号拼接多 ID {len(multi)} 条")
    print(f"    旧逻辑（整串比较）能匹配上的 episode 数：0（多 ID 永不匹配单条）")
    total_ids = sum(len([p for p in d.split(",") if p.strip()]) for d in raw_derived if d)
    print(f"    新逻辑（逐 ID 展开）实际覆盖 episode 数：{total_ids}")

    # ---- 3) 种子选择
    seeds = select_seeds(st, limit=6)
    print(f"\n[3] 选出的种子：{len(seeds)} 个")
    for s in seeds:
        print(f"    [{s.kind:18}] {len(s.episode_ids)} 条经历 | {s.question[:56]}")

    # ---- 4) 晋升判定（对每个种子）
    print(f"\n[4] 晋升判定（promote_span=3）：")
    for s in seeds:
        v = _assess_span(st, s.episode_ids, 3)
        verdict = "active" if v["promotable"] else "candidate"
        print(f"    [{s.kind:18}] {verdict:9} 跨度={v['span_count']} "
              f"跨轮={v['cross_round']} 自证={v['self_referential']}")
        for n in v["notes"]:
            print(f"        · {n}")

    # ---- 5) 结论
    print("\n" + "=" * 70)
    research_seeds = [s for s in seeds if s.kind == "research_result"]
    print(f"A02 生效：research 进入种子 —— {'是' if research_seeds else '否'}"
          f"（{len(research_seeds)} 个 research 种子）")
    covered_ids = set()
    for d in raw_derived:
        if d:
            covered_ids.update(p.strip() for p in d.split(",") if p.strip())
    picked = {e for s in seeds for e in s.episode_ids}
    overlap = picked & covered_ids
    print(f"A05 生效：已消化 episode 不再被选 —— "
          f"{'是' if not overlap else '否，重叠 ' + str(overlap)}")
    print("=" * 70)
    shutil.rmtree(tmp.parent, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
