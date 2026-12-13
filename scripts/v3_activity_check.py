"""活动状态定期检查（R2-3，观察期基础设施）。

## 为什么是"检查"不是"唤醒"

用户 2026-12-13：
> 定期检查文件不等于定期唤醒大模型。
> 没有达到唤醒条件，就不启动任何认知活动。

⇒ 这个脚本**只读** `next_wake.json`，判断到期与否，
**只有到期才**调用唤醒脚本。

## 检查逻辑

    ① 有到期的唤醒意图 ⇒ 启动（Runtime 不审批时间与理由）
    ② 意图没到期         ⇒ 不启动（Alpha 安排了就别打扰）
    ③ 没有意图           ⇒ 看保底间隔：
                            距上次醒来超过 fallback_minutes ⇒ 启动
                            否则不启动

## 保底间隔

默认 24 小时（用户 2026-12-13：「默认保底间隔 24 小时」）。
⚠️ **保底不打断 Alpha 明确安排的休眠**——只有"没有意图"时才用它。
⇒ Alpha 若安排三天后醒来，三天里一次都不会被打扰。

## 用法

    python scripts/v3_activity_check.py --activity-dir D:\\dsh\\alpha\\work
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ci.v3.activity import ActivityStore, RunController  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="检查 Alpha 的活动意图（只读）")
    ap.add_argument("--activity-dir", default="",
                    help="Alpha 的活动状态目录")
    ap.add_argument("--fallback-minutes", type=int, default=1440,
                    help="保底唤醒间隔（分钟）。默认 1440 = 24 小时。"
                         "0 = 禁用保底（只有 Alpha 自己安排的唤醒才生效）")
    ap.add_argument("--wake-script", default=str(ROOT / "scripts" / "v3_wake_run.py"),
                    help="到期时调用哪个唤醒脚本")
    ap.add_argument("--dry-run", action="store_true",
                    help="只报告决策，不真的启动")
    ap.add_argument("--wake-arg", dest="extra_wake_args", action="append",
                    default=[],
                    help="透传给唤醒脚本的参数（可重复）。"
                         "⚠️ **必须**把 --dsh-bin / --lock-path / --goals-db 等传过去，"
                         "否则唤醒脚本会用默认路径 ⇒ 回合失败。")
    args = ap.parse_args(argv)

    activity_dir = args.activity_dir or os.environ.get("CI_ACTIVITY_DIR") or ""
    if not activity_dir:
        home = os.environ.get("DSH_HOME", "")
        activity_dir = (str(Path(home).parent / "work") if home
                        else str(Path.home() / ".dsh-v3" / "activity"))

    store = ActivityStore(activity_dir)
    ctl = RunController(store)
    decision = ctl.decide(now=datetime.now(),
                          fallback_minutes=args.fallback_minutes)

    if not decision.get("start"):
        # ⚠️ **不启动任何认知活动**——这只是"看了一下"。
        print(json.dumps({"checked": True, "started": False,
                          "reason": decision.get("reason"),
                          "wake_at": decision.get("wake_at", "")},
                         ensure_ascii=False))
        return 0

    if args.dry_run:
        print(json.dumps({"checked": True, "started": False,
                          "reason": decision.get("reason"),
                          "would_start": True}, ensure_ascii=False))
        return 0

    # 到期了 ⇒ 启动（Runtime 只执行，不审批时间与理由）
    #
    # ⚠️ **必须把唤醒脚本的完整参数传过去**（2026-12-13 实测踩到）：
    #    只传 --activity-dir 会让唤醒脚本退回**默认路径** ⇒
    #    日志写到 D:\dsh\ci\run\wake-last.log、锁也在那儿
    #    ⇒ Alpha 的运行锁与观察状态对不上，而且缺少 DSH 二进制路径
    #    ⇒ 回合直接失败（rc=1）。
    wake_args = [sys.executable, args.wake_script,
                 "--activity-dir", activity_dir,
                 "--fallback-minutes", str(args.fallback_minutes)]
    for extra in args.extra_wake_args:
        wake_args.append(extra)
    # ⚠️ **不要用 text=True**（2026-12-13 实测踩到）：
    #    Windows 控制台默认 GBK ⇒ 子进程输出里的中文/符号会让
    #    `fh.read()` 抛 UnicodeDecodeError ⇒ **检查器自己崩掉**，
    #    回合其实已经在跑，但没人知道结果。
    # ⇒ 自己按 utf-8 解码，replace 掉坏字节。
    proc = subprocess.run(
        wake_args,
        cwd=str(ROOT), capture_output=True, timeout=7200)
    err = (proc.stderr or b"").decode("utf-8", "replace")
    if err.strip():
        print(json.dumps({"wake_stderr": err[:600]}, ensure_ascii=False),
              file=sys.stderr)
    print(json.dumps({"checked": True, "started": True,
                      "reason": decision.get("reason"),
                      "rc": proc.returncode}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
