"""自主唤醒的 JSON CLI（系统 B · B2-3）。

供**外部调度器**调用：cron / 计划任务 / 任何定时器。
调度器只做一件事：定期问一次"现在能不能给 Alpha 一次活动机会"。

## 子命令

    check    --root-goal-file F --goals-db D --budget-db D --lock-path P
             [--day YYYY-MM-DD]
    acquire  --lock-path P                # 拿运行锁（长回合用）
    release  --lock-path P                # 放运行锁
    status   --lock-path P --budget-db D --day D

## 关键约束（用户 2026-12-12 的要求）

- **不预选目标**：check 不返回"该研究什么"，只返回"能不能跑"。
- **不强制分解**：不调用 decompose、不给建议。
- **不设额度**：check 只**读**当日额度，不建池、不改上限。
- **不重复启动**：已有自主回合在跑 ⇒ check 返回 ok=false。
- **根目标缺失 ⇒ 拒绝**：不静默套默认值。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ci.v3.wake import WakeDecision, WakeGate, _RunLock, load_root_goal


def _ok(data: dict[str, Any]) -> int:
    data["ok"] = True
    sys.stdout.write(json.dumps(data, ensure_ascii=False))
    sys.stdout.write("\n")
    return 0


def _fail(message: str, detail: dict[str, Any] | None = None) -> int:
    payload = {"ok": False, "error": message}
    if detail:
        payload["detail"] = detail
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write("\n")
    return 2


def _load_root_goal(path: str | None) -> dict[str, Any] | None:
    """读权威根目标。

    默认来源是 **v3.yaml 的 `root_goal` 段**（与 `goal_cli` 同一来源，
    单一事实源）。`--root-goal-file` 可以指向别的文件（测试用）。

    ⚠️ 读不到就返回 None ⇒ 上层拒绝唤醒（strictRoot 语义）。
    不静默套用默认值——那会让 Agent 朝一个**不是用户设的**目标投入资源。
    """
    if path:
        p = Path(path)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if isinstance(data, dict) and "root_goal" in data:
            data = data["root_goal"]
        return data if isinstance(data, dict) else None
    return load_root_goal(None)


def _cmd_check(args: argparse.Namespace) -> int:
    """检查能不能唤醒。

    ⚠️ 通过时**持有**运行锁（`hold=True`）——这是"检查 + 占位"：
    调度器据此知道"这一轮归我了"，避免两个调度器同时开跑。
    回合结束后要调 `release` 放锁。

    ⚠️ 锁是**跨进程**的（目录 + owner.json），
    所以"先 check 再起回合"之间不会被别人插进来。
    """
    gate = WakeGate(
        goals_db=args.goals_db,
        budget_db=args.budget_db,
        lock_path=args.lock_path,
        root_goal=_load_root_goal(args.root_goal_file),
        pool=args.pool,
    )
    decision = gate.check(day=args.day, hold=not args.no_hold)
    if decision.ok:
        # 锁已经拿到 ⇒ 调度器负责在回合结束后 release。
        # ⚠️ 必须把 token 带走：`check` 进程退出后只能靠 token 放锁
        #    （pid 已经没了）。
        return _ok({"can_wake": True, "token": decision.detail.get("token"),
                    **decision.as_dict()})
    # 没跑起来 ⇒ 锁已在 check 内部释放。
    return _fail(decision.reason, decision.detail)


def _cmd_acquire(args: argparse.Namespace) -> int:
    lock = _RunLock(Path(args.lock_path))
    try:
        owner = lock.acquire()
    except Exception as exc:                       # noqa: BLE001
        return _fail(f"拿不到运行锁：{exc}")
    return _ok({"acquired": True, "owner": owner})


def _cmd_release(args: argparse.Namespace) -> int:
    """放锁。

    ⚠️ 跨进程放锁必须带 token（`check` 给的）——
    `check` 进程已经退出，靠 pid 认领会认错人。
    """
    lock = _RunLock(Path(args.lock_path))
    lock.release(args.token or None)
    return _ok({"released": True})


def _cmd_status(args: argparse.Namespace) -> int:
    from ci.v3.budget import BudgetGateway
    lock = _RunLock(Path(args.lock_path))
    owner = lock.owner()
    out: dict[str, Any] = {"running": owner is not None, "owner": owner}
    try:
        gw = BudgetGateway(args.budget_db)
        day = args.day or ""
        if day:
            spent, held = gw.used(day, args.pool)
            out["budget"] = {
                "day": day, "pool": args.pool,
                "limit": gw.limit(day, args.pool),
                "spent": spent, "held": held,
            }
    except Exception as exc:                       # noqa: BLE001
        out["budget_error"] = str(exc)
    return _ok(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ci.v3.wake_cli")
    ap.add_argument("--goals-db", default="")
    ap.add_argument("--budget-db", default="")
    ap.add_argument("--lock-path", default="")
    ap.add_argument("--root-goal-file", default="")
    ap.add_argument("--pool", default="default")
    ap.add_argument("--day", default="")
    ap.add_argument("--no-hold", action="store_true",
                    help="只读检查：不获取运行锁（用于查询能不能跑）")
    ap.add_argument("--token", default="",
                    help="release 用：check 返回的 token（跨进程放锁必须带）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("acquire")
    sub.add_parser("release")
    sub.add_parser("status")
    args = ap.parse_args(argv)

    if args.cmd == "check":
        return _cmd_check(args)
    if args.cmd == "acquire":
        return _cmd_acquire(args)
    if args.cmd == "release":
        return _cmd_release(args)
    if args.cmd == "status":
        return _cmd_status(args)
    return _fail(f"未知子命令: {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
