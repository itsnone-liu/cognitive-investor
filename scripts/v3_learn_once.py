#!/usr/bin/env python3
"""跑一轮 A 的学习抽象（真实模型调用，经预算网关记账）。

用法：
    python3 scripts/v3_learn_once.py --limit 3 --dry-run     # 只打印种子，不调模型
    python3 scripts/v3_learn_once.py --limit 3               # 真跑

额度：从 ~/.dsh-v3/config/v3.yaml 的 budget 读；当日池不足则拒绝（不降级偷跑）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.config import ModelTarget                      # noqa: E402
from ci.llm import client as llm_client                # noqa: E402
from ci.v3.budget import BudgetExceeded, BudgetGateway  # noqa: E402
from ci.v3.cognition import CognitionStore             # noqa: E402
from ci.v3.learn import learn, select_seeds            # noqa: E402

DEFAULT_WS = Path.home() / ".dsh-v3"
BASE_URL = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def _env_key(*names: str) -> str:
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    # 允许从 bridge 的 env 里取（只读，不落盘）
    for f in ("/root/.hermes/.env",):
        p = Path(f)
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            for n in names:
                if line.startswith(n + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ws", default=str(DEFAULT_WS))
    ap.add_argument("--limit", type=int, default=3)
    ap.add_argument("--model", default="deepseek-v4-pro")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pool", default="default")
    args = ap.parse_args(argv)

    ws = Path(args.ws)
    store = CognitionStore(ws / "data" / "cognition.db")
    seeds = select_seeds(store, limit=args.limit)
    print(f"种子 {len(seeds)} 个：")
    for s in seeds:
        print(f"  [{s.kind}] {s.question[:70]} | 经历 {len(s.episode_ids)} 条")
    if args.dry_run:
        return 0
    if not seeds:
        print("没有可学的东西（这是合格结果）")
        return 0

    key = _env_key("TOKENPLAN_API_KEY", "DASHSCOPE_TOKENPLAN_API_KEY")
    if not key:
        print("没有 TOKENPLAN_API_KEY，无法调用模型", file=sys.stderr)
        return 1
    target = ModelTarget(name="tokenplan-pro", provider="openai", base_url=BASE_URL,
                         model=args.model, api_key_env="TOKENPLAN_API_KEY", api_key=key,
                         max_tokens=900, temperature=0.3,
                         # 抽象是短输出任务，思考链在这里只烧时间和 token
                         # （2026-09-04 实测 enable_thinking:false 让同配额多跑近一倍）。
                         extra_body={"enable_thinking": False})

    today = date.today().isoformat()
    gw = BudgetGateway(ws / "data" / "budget.db")
    cfg: dict = {}
    try:
        import yaml
        cfg = yaml.safe_load((ws / "config" / "v3.yaml").read_text(encoding="utf-8")) or {}
    except Exception as exc:                       # noqa: BLE001
        print(f"读配置失败（用默认额度继续）：{exc}", file=sys.stderr)
    pools = ((cfg.get("budget") or {}).get("pools") or {})
    created = gw.ensure_day(today, pools or {"default": 50_000_000})
    if created:
        print("今日建池:", created)
    pool_used, pool_held = gw.used(today, args.pool)
    print(f"预算池 {args.pool}：已用 {pool_used}，占用 {pool_held}，剩余 {gw.remaining(today, args.pool)}")

    total_tokens = 0

    def llm_call(prompt: str) -> tuple[str, dict]:
        nonlocal total_tokens
        est_in = max(200, len(prompt) // 2)
        try:
            res = gw.reserve(today, est_in, 1500, pool=args.pool,
                             meta={"task": "v3_learn_once"})
        except BudgetExceeded as exc:
            raise RuntimeError(f"额度不足，停止学习：{exc}") from exc
        try:
            comp = llm_client.call(target, [{"role": "user", "content": prompt}])
        except Exception:
            gw.settle(res, input_tokens=None, output_tokens=None, cost_basis="error")
            raise
        usage = comp.usage or {}
        gw.settle(res, input_tokens=usage.get("prompt_tokens"),
                  output_tokens=usage.get("completion_tokens"),
                  model=args.model, cost_basis="reported")
        used = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        total_tokens += used
        return comp.text, {"total_tokens": used}

    rep = learn(store, llm_call, limit=args.limit)
    print("学习结果:", json.dumps(rep.as_dict(), ensure_ascii=False))
    print("本轮真实 token:", total_tokens)
    for nid in rep.node_ids:
        n = store.node(nid)
        print(f"  + [{n['status']}/{n['kind']}] {n['title']}：{n['claim'][:80]}")
        print(f"     边界：{n['boundary'][:80]}")
        print(f"     反例：{n['counterexamples'][:80]}")
    print("A 库统计:", store.stats())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())