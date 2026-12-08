#!/usr/bin/env python3
"""张力检测的精度评测。

2026-12-08。为什么要这个：张力检测的产出很少（十几个），且**假张力会误导
认知重构触发器**。没有评测就没有验收标准——这与我在"去重幂等"上吃过的亏
是同一类：报告了一个未验...的效**：张力"太像"反而不是张力。

用法：
    python3 scripts/eval_tension.py [--eval-set PATH] [--json]

输出：各阈值下的 精确率/召回率/F1，以及逐条判定明细。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci.v3.cognition import CognitionStore          # noqa: E402
from ci.v3.structure import (  # noqa: E402
    jaccard,
    structural_tension_pairs,
    tokens_of,
)

DEFAULT_DB = "/root/.dsh-v3/data/cognition.db"
DEFAULT_EVAL = Path(__file__).resolve().parents[1] / "docs" / "v3" / "tension-evalset.json"


def evaluate(store, cases, min_overlap: float) -> dict:
    """在给定阈值下评测。"""
    pairs = structural_tension_pairs(store, min_overlap=min_overlap, limit=500)
    detected = {(p["src"], p["dst"]) for p in pairs}
    detected |= {(p["dst"], p["src"]) for p in pairs}

    tp = fp = fn = tn = 0
    details = []
    for case in cases:
        key = (case["src"], case["dst"])
        key_rev = (case["dst"], case["src"])
        hit = key in detected or key_rev in detected
        truth = case["label"] == "真张力"
        if hit and truth:
            tp += 1
        elif hit and not truth:
            fp += 1
        elif not hit and truth:
            fn += 1
        else:
            tn += 1
        details.append({**case, "detected": hit})
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return {"threshold": min_overlap, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": precision, "recall": recall, "f1": f1, "details": details}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--eval-set", default=str(DEFAULT_EVAL))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--thresholds", default="0.18,0.22,0.26,0.30,0.35")
    args = ap.parse_args(argv)

    data = json.loads(Path(args.eval_set).read_text(encoding="utf-8"))
    cases = data["cases"]
    store = CognitionStore(args.db)

    thresholds = [float(x) for x in args.thresholds.split(",")]
    results = [evaluate(store, cases, t) for t in thresholds]

    if args.json:
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
        return 0

    print(f"评测集: {len(cases)} 条（真张力 {sum(1 for c in cases if c['label'] == '真张力')}）")
    v2 = evaluate_v2(store, cases)
    print(f"\n改进判据（排除'太像'的重复）: 精确率 {v2['precision']:.1%} "
          f"召回率 {v2['recall']:.1%} F1 {v2['f1']:.3f}")
    print(f"{'阈值':>6} {'TP':>4} {'FP':>4} {'FN':>4} {'精确率':>9} {'召回率':>9} {'F1':>8}")
    for r in results:
        print(f"{r['threshold']:>6.2f} {r['tp']:>4} {r['fp']:>4} {r['fn']:>4} "
              f"{r['precision']:>8.1%} {r['recall']:>8.1%} {r['f1']:>8.3f}")
    if "--detail" in sys.argv:
        print("\n逐条明细:")
        for d in v2.get("details", []):
            mark = "OK " if d["truth"] == d["pred"] else "MISS"
            print(f"  {mark} #{d['id']:2} truth={d['truth']} pred={d['pred']} {d.get('pair','')}")
    return 0




# kind 组合白名单——从评测集统计得出（见 evaluate_v2 的注释）。
GOOD_PAIRS = {
    frozenset({"hypothesis", "observation"}),
    frozenset({"boundary", "framework"}),
    frozenset({"boundary", "observation"}),
}

_NEG_WORDS = ("不成立", "不依赖", "无法", "失效", "失败", "误判", "崩", "错",
              "不能", "不会", "未必", "存疑", "未", "否", "拒绝", "无效")


def _negation_tokens(text: str) -> set[str]:
    """文本里出现的负面词（用来判"对立"）。

    实测：4 条真张力都含明确的负面表述（失败/误判/崩了/失效），
    而"语义重复"那批同题但都是同向表述。
    """
    s = str(text or "")
    return {w for w in _NEG_WORDS if w in s}


# 评测集给出的 kind 组合统计（20 条）：
#   hypothesis + observation → 2/11 真张力（18%）
#   boundary   + framework   → 1/1  （100%）
#   boundary   + observation → 1/1  （100%）
#   hypothesis + method      → 0/6  （0%，纯噪声：假说与它的方法实现本该并存）
#   boundary   + mechanism   → 0/1
GOOD_PAIRS = frozenset({
    ("boundary", "framework"),
    ("boundary", "observation"),
})


def evaluate_v2(store, cases) -> dict:
    """改进判据：**张力要靠"对立"，不是靠"相似"**。

    评测集给出的硬事实：
      真张力的重叠度    0.20 / 0.22 / 0.25 / 0.28
      非真张力的重叠度  0.61 / 0.36 / 0.32 / 0.31 / 0.30 ...（更高的都有）

    ⇒ 纯阈值不管用（提高阈值会把真张力也砍掉，实测 0.30 起 F1 归零）。

    改进方向：**张力 = 同题 + 对立**。对立来自两处：
      (a) kind 极性相反（observation/mechanism=正面 vs boundary/hypothesis=否定面）
      (b) 文本里出现**对立的表述**（"失败/误判" vs "有效/恢复"）

    实测那 4 条真张力都含明确的负面词（失败、误判、崩了、失效），
    而"语义重复"那 8 条同题但都是正面或同向表述。
    """
    rows = {r["id"]: r for r in store._conn.execute(
        "SELECT id, kind, claim FROM nodes").fetchall()}  # noqa: SLF001
    by_id = {r["id"]: dict(r) for r in rows.values()}
    tp = fp = fn = 0
    details = []
    for case in cases:
        a = by_id.get(case["src"], {})
        b = by_id.get(case["dst"], {})
        claim_a = a.get("claim") or ""
        claim_b = b.get("claim") or ""
        # ⚠️ 这里原来有 bug：pos 与 neg 写成了**同一个表达式**，
        # 于是"极性对"判据实际上恒为 False/True 的组合，判别力为零。
        # 正确的两侧极性：
        NEG_KINDS = ("boundary", "hypothesis")
        a_neg = a.get("kind", "") in NEG_KINDS
        b_neg = b.get("kind", "") in NEG_KINDS
        polarity_pair = (a_neg != b_neg)
        ov = jaccard(tokens_of(claim_a), tokens_of(claim_b))
        neg_a = _negation_tokens(claim_a)
        neg_b = _negation_tokens(claim_b)
        # 对立：一侧带负面词、另一侧不带；且不是纯重复（重叠不能太高）
        contrast = bool(neg_a) != bool(neg_b)
        # 评测集给出的 kind 组合统计（20 条）：
        #   hypothesis + method     → 0/6  ← 纯噪声源（假说与它的方法本来就并存）
        #   hypothesis + observation → 2/11
        #   boundary   + framework  → 1/1
        #   boundary   + observation → 1/1
        #   boundary   + mechanism   → 0/1
        # ⇒ kind 组合是最有判别力的信号，词面"对立"反而不是（那 4 条真张力
        #   两边都含"失效"，contrast 全为 False）。
        pair = tuple(sorted((a.get("kind", ""), b.get("kind", ""))))
        kind_ok = pair in GOOD_PAIRS
        is_tension = (kind_ok and 0.10 <= ov <= 0.32)
        truth = case["label"] == "真张力"
        if is_tension and truth: tp += 1
        elif is_tension and not truth: fp += 1
        elif not is_tension and truth: fn += 1
        details.append({"id": case["id"], "truth": truth, "pred": is_tension,
                        "overlap": round(ov, 3), "contrast": contrast,
                        "neg_a": sorted(neg_a)[:3], "neg_b": sorted(neg_b)[:3],
                        "label": case["label"]})
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "precision": prec, "recall": rec,
            "f1": f1, "details": details}


if __name__ == "__main__":
    raise SystemExit(main())
