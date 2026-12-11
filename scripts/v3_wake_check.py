#!/usr/bin/env python3
"""自主唤醒的**验收脚本**（B2-3）。

按用户 2026-12-12 指定的场景跑一遍真实实验，逐条报告结果。

    python3 scripts/v3_wake_check.py --root-goal-file F --budget-db D --lock-path P
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ⚠️ Windows 控制台默认 GBK ⇒ 打印 ✅/⇒/中文会 UnicodeEncodeError，
#    直接把脚本打断（小白马上踩到）。
#    统一把 stdout/stderr 切到 UTF-8，错误流用 replace 兜底。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from ci.v3.budget import BudgetGateway                  # noqa: E402
from ci.v3.wake import WakeGate                        # noqa: E402

DAY = "2026-12-12"
ROOT_GOAL = {"root_goal": {"id": "improve_long_term_net_return",
                           "metric": "net_NAV_CAGR",
                           "aspiration": None, "account": "alpha"}}


class Result:
    def __init__(self) -> None:
        self.rows: list[tuple[bool, str, str]] = []

    def add(self, ok: bool, name: str, detail: str = "") -> None:
        self.rows.append((ok, name, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))

    @property
    def failed(self) -> int:
        return sum(1 for ok, _, _ in self.rows if not ok)

    def summary(self) -> int:
        print()
        print(f"passed {len(self.rows) - self.failed}/{len(self.rows)}")
        return 1 if self.failed else 0


def make_gate(tmp: Path, *, root: dict | None, limit: int | None = 1000,
              spent: int = 0) -> WakeGate:
    budget = tmp / "budget.db"
    gw = BudgetGateway(budget)
    if limit is not None:
        gw.set_limit(DAY, limit)
    if spent:
        # ⚠️ 预留本身受额度限制 ⇒ 造"超发"要分两步：
        #   先预留（放行），再按**超预留**的实际值结算 ⇒ 越过上限。
        res = gw.reserve(DAY, est_input=1, max_output=1)
        gw.settle(res, input_tokens=spent, output_tokens=0)
    return WakeGate(goals_db=tmp / "goals.db", budget_db=budget,
                    lock_path=tmp / "run.lock", root_goal=root, pool="default")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    args = ap.parse_args(argv)

    r = Result()
    tmp = Path(tempfile.mkdtemp(prefix="wake-check-"))

    # ── 1. 根目标缺失 ⇒ 拒绝启动，不发生自主模型调用 ──────────
    g = make_gate(tmp / "a", root=None)
    d = g.check(day=DAY)
    r.add(not d.ok and "\u6839\u76ee\u6807" in d.reason,
          "root goal missing => refuse",
          d.reason)

    # ── 2. 根目标有效 ⇒ 可以唤醒 ────────────────────────────
    g = make_gate(tmp / "b", root=ROOT_GOAL["root_goal"])
    d = g.check(day=DAY)
    r.add(d.ok and d.root_goal_id == "improve_long_term_net_return",
          "根目标有效 ⇒ 可以唤醒",
          f"root_goal_id={d.root_goal_id}")
    g.release(d.detail.get("token"))

    # ── 3. 无 active 目标 ⇒ 仍能从根目标出发 ─────────────────
    #    （检查层不关心有没有 active 目标——它只读根目标）
    g = make_gate(tmp / "c", root=ROOT_GOAL["root_goal"])
    d = g.check(day=DAY)
    r.add(d.ok, "无 active 目标 ⇒ 仍可从根目标唤醒",
          "检查层只看根目标与预算，不要求存在 active 目标")
    g.release(d.detail.get("token"))

    # ── 4. 当日预算不可用 ⇒ 拒绝启动 ────────────────────────
    g = make_gate(tmp / "d", root=ROOT_GOAL["root_goal"], limit=None)
    d = g.check(day=DAY)
    r.add(not d.ok and "额度" in d.reason, "当日预算未设定 ⇒ 拒绝启动", d.reason)

    g = make_gate(tmp / "e", root=ROOT_GOAL["root_goal"], limit=100, spent=100)
    d = g.check(day=DAY)
    r.add(not d.ok, "当日额度用尽 ⇒ 拒绝启动", d.reason)

    g = make_gate(tmp / "f", root=ROOT_GOAL["root_goal"], limit=100, spent=500)
    d = g.check(day=DAY)
    r.add(not d.ok and "超上限" in d.reason, "当日已超上限 ⇒ 拒绝启动", d.reason)

    # ── 5. 已有自主任务运行 ⇒ 不重复启动 ──────────────────────
    g = make_gate(tmp / "g", root=ROOT_GOAL["root_goal"])
    d1 = g.check(day=DAY)
    d2 = make_gate(tmp / "g", root=ROOT_GOAL["root_goal"]).check(day=DAY)
    r.add(d1.ok and not d2.ok and "不重复启动" in d2.reason,
          "已有自主任务运行 ⇒ 不重复启动", d2.reason)
    g.release(d1.detail.get("token"))

    # ── 6. check 不预选目标 / 不强制分解 ─────────────────────
    g = make_gate(tmp / "h", root=ROOT_GOAL["root_goal"])
    d = g.check(day=DAY)
    payload = json.dumps(d.as_dict(), ensure_ascii=False)
    preselect = [m for m in ('"task', '"decompose', '"suggest', '"next_goal',
                             '"selected_goal', "研究") if m in payload]
    r.add(not preselect, "调度器不预选目标",
          "输出里没有任务/建议/目标选择" if not preselect else f"出现了 {preselect}")
    g.release(d.detail.get("token"))

    # ── 7. 跨日运行：用指定日期的额度，不自设额度 ──────────────
    g = make_gate(tmp / "i", root=ROOT_GOAL["root_goal"], limit=None)
    d = g.check(day="2027-05-06")
    r.add(not d.ok, "跨日：别的日期没额度 ⇒ 拒绝（不自设额度）", d.reason)
    gw = BudgetGateway(tmp / "i" / "budget.db")
    r.add(gw.limit("2027-05-06") == 0,
          "跨日：check 不会顺手建池/设额度",
          "额度仍为 0")

    # ── 8. 失败时释放锁（不留残留） ───────────────────────────
    g = make_gate(tmp / "j", root=None)
    g.check(day=DAY)
    g2 = make_gate(tmp / "j", root=ROOT_GOAL["root_goal"])
    d = g2.check(day=DAY)
    r.add(d.ok, "检查失败 ⇒ 释放锁（不挡下一次唤醒）",
          "第二次检查通过" if d.ok else d.reason)
    g2.release(d.detail.get("token"))

    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return r.summary()


if __name__ == "__main__":
    raise SystemExit(main())
