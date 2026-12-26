#!/usr/bin/env python3
"""自主唤醒的**运行器**：给 Alpha 一次活动机会（系统 B · B2-3）。

## 它做什么

    检查（根目标/预算/不重复启动）
      → 起一次 alpha 回合（DSH headless，独立进程）
      → 等它结束
      → 放锁

## 它**不**做什么（用户 2026-12-12 的要求）

- **不预选目标**：唤醒提示里不出现"该研究什么"。
- **不强制分解**：不调 decompose、不塞任务清单。
- **不打断正在进行的回合**：上一轮还在跑 ⇒ 直接跳过这次唤醒。
- **不设额度**：只读当日额度；额度由 `ensure_day()` 按配置建。

## 唤醒提示有多短

提示只回答一个问题："你现在有机会自主活动，要做什么？"
**不告诉它研究什么**——那是 Alpha 自己该决定的事。
（用户原话："现在最重要的是让 Alpha 第一次真正自主地开始工作。
我们应该观察它自然会选择做什么，而不是通过唤醒提示词提前告诉它应该研究什么。"）

## 用法

    python3 scripts/v3_wake_run.py --dry-run          # 只跑检查，不起回合
    python3 scripts/v3_wake_run.py                    # 跑一次
    python3 scripts/v3_wake_run.py --status            # 看状态，不唤醒
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ci.v3.wake import WakeGate, load_root_goal       # noqa: E402

# ── 唤醒提示 ──────────────────────────────────────────────────
#
# ⚠️ 刻意写得很短、很中性。
#   它只说"你有机会自主活动"，**不列方向、不列候选目标**。
#   方向由 Alpha 自己从根目标 + 当前目标体系 + 认知里去找。
#
# 不写"请检查是否有值得做的事"这类措辞——那是在暗示它做判断题；
# 我们要的是它**自己**判断，而不是回答我们的判断题。
WAKE_PROMPT = (
    "这是一次自主活动机会。\n"
    "你现在可以自己决定要不要做事、做什么——继续推进已有的方向、"
    "探索新的方向、或者什么都不做。\n"
    "没有需要你完成的任务清单；目标体系里也没有为你选好的活。\n"
    "如果决定做事，就用你手上的工具真去做；如果觉得现在不值得投入，"
    "直接说明理由并结束。"
)

DEFAULT_LOCK = Path.home() / ".dsh-v3" / "run" / "alpha-wake.lock"


def _default_db() -> tuple[Path, Path, Path]:
    """默认的三个路径（小白马部署时的布局）。"""
    root = Path(os.environ.get("DSH_V3_ROOT", Path.home() / ".dsh-v3"))
    return (root / "data" / "goals.db",
            root / "data" / "budget.db",
            root / "run" / "alpha-wake.lock")


def _load_env_file(path: str) -> dict[str, str]:
    """从 env 文件里加载模型凭据。

    ⚠️ 只取**看起来像凭据**的键（KEY / TOKEN / SECRET / BASE_URL）——
    那个文件里还有别的运维配置，全量塞进环境会给子进程带来意外。
    """
    out: dict[str, str] = {}
    p = Path(path)
    if not p.exists():
        return out
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        i = line.find("=")
        if i <= 0:
            continue
        key = line[:i].strip()
        value = line[i + 1:].strip().strip('"').strip("'")
        if not value:
            continue
        upper = key.upper()
        if any(tag in upper for tag in ("KEY", "TOKEN", "SECRET", "BASE_URL")):
            out[key] = value
    return out


def _load_root_goal(path: str) -> dict[str, Any] | None:
    """读权威根目标（读不到 ⇒ None ⇒ 拒绝唤醒）。

    默认来源是 **v3.yaml 的 `root_goal` 段**——与 `goal_cli` 同一来源，
    单一事实源。`--root-goal-file` 可以指向别的文件（测试用）。
    """
    if not path:
        return load_root_goal(None)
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


def _newest_session_id(dsh_home: str) -> str:
    """DSH 自己铸的 Session id（`session-<uuid>`）——Runtime 事先不知道。

    ⚠️ 只在**刚跑完一个回合**之后调用：那时候最新的 session 目录
    就是这次用的那个。
    """
    if not dsh_home:
        return ""
    sess_dir = Path(dsh_home) / "sessions"
    if not sess_dir.is_dir():
        return ""
    newest = ""
    newest_mtime = -1.0
    for p in sess_dir.rglob("session-*"):
        if not p.is_dir():
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime > newest_mtime:
            newest_mtime = mtime
            newest = p.name
    return newest


def _round_budget_denied(result: dict[str, Any], log_path: Path | None = None) -> bool:
    """回合是否因当日预算拒绝而失败（预算耗尽不空转的判断依据）。

    budget-gate 在预留被拒时抛 `预算拒绝：本次请求未发出…` 并标 `budgetExceeded`；
    子进程（DSH）把这段错误写进 stdout/stderr（已由 _run_round 落进 log 文件）。
    """
    blob = ""
    try:
        if log_path is not None and Path(log_path).exists():
            blob = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        blob = ""
    blob += "\n" + str(result.get("stdout_tail") or "")
    return ("预算拒绝" in blob) or ("budgetExceeded" in blob) or ("budget_exceeded" in blob)


def _backoff_path(activity_dir: str) -> Path:
    return Path(activity_dir) / "wake_backoff.json"


def _session_id_from_json_log(log_path: str | Path) -> str:
    """从 `--json` 模式的 stdout 里取本次 sessionId（首行 `type=="session"`）。

    依据（dsh-headless `lib/json-stream-*.js`）：`--json` 第一行写
    `{"type":"session","sessionId":"session-...","cwd":...}`，
    新建与 `--session-id` 采纳同一路径；默认（非 json）模式不打印。
    """
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    i = text.find("--- stdout ---")
    j = text.find("--- stderr ---", i if i >= 0 else 0)
    blob = text[i + len("--- stdout ---"):j] if i >= 0 and j > i else text
    for line in blob.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "session" and obj.get("sessionId"):
            return str(obj["sessionId"])
    return ""


def _budget_day(offset_hours: int) -> str:
    """账本日（本地日历日，与 budget-gate 的 dayOffsetHours 一致）。"""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc) + timedelta(hours=offset_hours)
    return now.strftime("%Y-%m-%d")


def _alpha_workspace() -> str | None:
    """Alpha 会话该在哪个目录里工作。

    ⚠️ **必须是 Alpha 自己的工作空间**，不是 CI 源码根。理由（2026-12-12 实测）：

    DSH 的 Windows ACL 沙箱要在 workspace 根上做 `grantWrite`——
    写 capability-SID 的 ACE **和** Low 完整性标签（SACL）。
    沙箱文档原话：
        "The directory must be owned by the caller AND grant WRITE_OWNER
         (the label lives in the SACL; owner-implicit rights cover only
         READ_CONTROL and WRITE_DAC)."

    而 CI 源码根 `D:\\dsh\\ci\\cognitive-investor` 的 owner 是 alpha-svc，
    它只有 (R)/(RX) ⇒ **没有 WRITE_OWNER** ⇒ grantWrite 报 Win32 5
    ⇒ Alpha 连只读命令都跑不了（它自己报上来的）。

    ⇒ 把会话 cwd 指到 Alpha 自己的工作空间：
      ① 沙箱能正常 provision（实测 init OK、子进程可写）；
      ② **顺带加强了隔离**——Alpha 的沙箱本来就只该写自己的工作空间，
         而 CI 源码根由权威服务与生产身份负责。

    返回 None 表示"沿用调用者的 cwd"（本地开发时保持原行为）。
    """
    dsh_home = os.environ.get("DSH_HOME", "")
    if not dsh_home:
        return None
    home = Path(dsh_home)
    # DSH_HOME=<...>/alpha/home ⇒ 工作空间是 <...>/alpha/work
    work = home.parent / "work"
    return str(work) if work.is_dir() else None

def _extract_session_event(line: str) -> str:
    """从一行 stdout 里取 DSH `--json` 的 session 事件 sessionId（没有则空串）。"""
    line = line.strip()
    if not line.startswith("{"):
        return ""
    try:
        obj = json.loads(line)
    except ValueError:
        return ""
    if isinstance(obj, dict) and obj.get("type") == "session" and obj.get("sessionId"):
        return str(obj["sessionId"])
    return ""


def _run_round(cmd: list[str], *, cwd: str | None, env: dict[str, str],
               timeout: int | None, log_path: Path,
               on_session: Any = None) -> dict[str, Any]:
    """跑一次 alpha 回合，输出落文件。

    P0-R（2026-12-27）：stdout 逐行读，**首行 session 事件出现时立刻回调**
    `on_session(sessionId)` —— 回合进行中 activity_status 就能看到真实 Session
    （之前要等回合结束才写 run.json，新会话里查状态得到空 session_id）。
    """
    started = time.time()
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    rc = -1
    timed_out = False
    proc = None
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace",
                                bufsize=1)
        import threading

        def _drain_err():
            try:
                for line in proc.stderr:
                    err_chunks.append(line)
            except Exception:            # noqa: BLE001
                pass

        th = threading.Thread(target=_drain_err, daemon=True)
        th.start()
        _seen_session = False
        for line in proc.stdout:
            out_chunks.append(line)
            if not _seen_session:
                sid = _extract_session_event(line)
                if sid:
                    _seen_session = True
                    if callable(on_session):
                        try:
                            on_session(sid)
                        except Exception:    # noqa: BLE001
                            pass
        try:
            proc.wait(timeout=timeout if timeout and timeout > 0 else None)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = -1
            timed_out = True
        th.join(timeout=5)
    except Exception as exc:             # noqa: BLE001
        err_chunks.append(f"[_run_round] {exc}\n")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:            # noqa: BLE001
                pass
    out = "".join(out_chunks)
    err = "".join(err_chunks)
    elapsed = time.time() - started
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            f"=== started {started} ===\nrc={rc} elapsed={elapsed:.0f}s\n"
            f"--- stdout ---\n{out}\n--- stderr ---\n{err}\n",
            encoding="utf-8")
    except OSError:
        pass
    return {"rc": rc, "elapsed_s": round(elapsed), "timed_out": timed_out,
            "log": str(log_path), "stdout_tail": out[-2000:]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="自主唤醒运行器（B2-3）")
    ap.add_argument("--dry-run", action="store_true", help="只跑检查，不起回合")
    ap.add_argument("--status", action="store_true", help="看状态，不唤醒")
    ap.add_argument("--goals-db", default="")
    ap.add_argument("--budget-db", default="")
    ap.add_argument("--lock-path", default="")
    ap.add_argument("--root-goal-file", default="")
    ap.add_argument("--pool", default="default")
    ap.add_argument("--day", default="")
    ap.add_argument("--day-offset-hours", type=int, default=8)
    ap.add_argument("--max-sleep-minutes", type=int,
                    default=int(os.environ.get("CI_MAX_SLEEP_MIN", "30")),
                    help="额度未耗尽时，单次自主休眠的上限（分钟）")
    ap.add_argument("--dsh-bin", default="")
    ap.add_argument("--node-dir", default="",
                    help="node 所在目录（dsh.CMD 是调 node 的 batch shim）")
    ap.add_argument("--dsh-home", default="",
                    help="DSH_HOME（profile 目录在 DSH_HOME\\profiles\\<name> 下）")
    ap.add_argument("--env-file", default="",
                    help="模型凭据所在的 env 文件（只加载 KEY/TOKEN/SECRET/BASE_URL）")
    ap.add_argument("--profile", default="alpha")
    ap.add_argument("--cwd", default="",
                    help="Alpha 会话的工作目录（= 沙箱的 workspace root）。"
                         "⚠️ 必须是 **Alpha 自己的**工作空间：沙箱要在 workspace 根上"
                         "写 capability-SID 的 ACE 和 Low 标签，那需要对该目录有 "
                         "WRITE_DAC **且** WRITE_OWNER；CI 源码根没有 ⇒ "
                         "grantWrite 报 Win32 5（2026-12-12 实测）。"
                         "留空则自动取 DSH_HOME 同级的 work 目录。")
    ap.add_argument("--timeout", type=int, default=None,
                    help="旧参数；总时限不作为约束，0 或未给表示不限。每日 token 额度仍由预算网关约束。")
    ap.add_argument("--activity-dir", default="",
                    help="Alpha 的活动状态目录（next_wake.json / checkpoint.md / run.json）"
                         "⚠️ 默认取 **--dsh-home 同级的 work 目录**——"
                         "那是 Alpha 自己的工作空间（用户 2026-12-12："
                         "唤醒意图放在 Alpha 自己的工作空间，不经权威账本服务）。"
                         "⚠️ 绝不能落到**生产身份**的家目录里。")
    ap.add_argument("--ignore-wake-intent", action="store_true",
                    help="忽略 Alpha 的唤醒意图（调试/保底用）")
    ap.add_argument("--fallback-minutes", type=int, default=0,
                    help="保底唤醒间隔（分钟）；0=不启用。Alpha 明确安排了休眠时不打断它。")
    ap.add_argument("--log", default="")
    ap.add_argument("--release-token", default="",
                    help="只放锁不唤醒（配合 --status 用）")
    ap.add_argument("--budget-backoff-minutes", type=int,
                    default=int(os.environ.get("CI_BUDGET_BACKOFF_MIN", "30")),
                    help="因预算拒绝失败后的冷却分钟数（期内不调模型；预算池有余额则解除）")
    ap.add_argument("--no-reap", action="store_true",
                    help="不回收陈旧 held 预留（默认每次唤醒前回收）")
    args = ap.parse_args(argv)
    # ⚠️ **默认从 --dsh-home 推导**（Alpha 的 DSH_HOME 同级 work/）——
    #    否则会落到**生产身份**的家目录（2026-12-12 实测踩到）。
    if not args.activity_dir:
        _home = args.dsh_home or os.environ.get("DSH_HOME") or ""
        args.activity_dir = (str(Path(_home).parent / "work") if _home
                             else str(Path.home() / ".dsh-v3" / "activity"))

    goals_db, budget_db, lock_path = _default_db()
    goals_db = Path(args.goals_db or goals_db)
    budget_db = Path(args.budget_db or budget_db)
    lock_path = Path(args.lock_path or lock_path)

    if args.status:
        from ci.v3.wake import _RunLock
        lock = _RunLock(lock_path)
        owner = lock.owner()
        out: dict[str, Any] = {"running": owner is not None, "owner": owner}
        try:
            from ci.v3.budget import BudgetGateway
            gw = BudgetGateway(budget_db)
            day = args.day or _budget_day(args.day_offset_hours)
            spent, held = gw.used(day, args.pool)
            out["budget"] = {"day": day, "pool": args.pool,
                             "limit": gw.limit(day, args.pool),
                             "spent": spent, "held": held}
        except Exception as exc:                       # noqa: BLE001
            out["budget_error"] = str(exc)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.release_token:
        from ci.v3.wake import _RunLock
        _RunLock(lock_path).release(args.release_token)
        print(json.dumps({"released": True}, ensure_ascii=False))
        return 0

    # ── 0. 回收"持有进程已死"的 held 预留 ────────────────────
    # ⚠️ 上一轮如果被 kill/超时，结算跑不到 ⇒ 预留永远停在 held
    #    ⇒ 额度被假占用（实测：小白马账本里挂着 109,506 token 的 held）。
    #    判据是**进程存活**不是时间（请求可能已发出并产生消耗）。
    day = args.day or _budget_day(args.day_offset_hours)

    # ── 0.4 当日额度池：每天自动建（2026-12-14 用户要求）─────────
    # 之前只有别的一次性脚本跑过才建池 ⇒ 跨日后第一次唤醒 limit=0 被拒，
    # 变成"先查、再手工补"。这里按 v3.yaml 的 budget.pools 幂等 ensure。
    _budget_remaining = 0
    try:
        import yaml
        _root_env = os.environ.get("DSH_V3_ROOT", str(Path.home() / ".dsh-v3"))
        _cfg_path = Path(_root_env) / "config" / "v3.yaml"
        _cfg = yaml.safe_load(_cfg_path.read_text(encoding="utf-8")) or {}
        _pools = (_cfg.get("budget") or {}).get("pools") or {}
        from ci.v3.budget import BudgetGateway
        if _pools:
            BudgetGateway(budget_db).ensure_day(day, _pools)
        _gw = BudgetGateway(budget_db)
        _spent, _held = _gw.used(day, args.pool)
        _budget_remaining = max(0, _gw.limit(day, args.pool) - _spent - _held)
    except Exception as exc:                       # noqa: BLE001
        print(json.dumps({"ensure_day_error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)

    reaped: list[dict[str, Any]] = []
    if not args.no_reap:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "ci.v3.budget_cli", "reap", "--day", day],
                cwd=str(ROOT), env={**os.environ, "CI_BUDGET_DB": str(budget_db),
                                   "DSH_V3_ROOT": str(budget_db.parent.parent)},
                capture_output=True, timeout=120)
            out = (proc.stdout or b"").decode("utf-8", "replace").strip()
            if out:
                reaped = (json.loads(out) or {}).get("reservations") or []
        except Exception as exc:                       # noqa: BLE001
            # 回收失败不许挡住唤醒——但要留下线索。
            print(json.dumps({"reap_error": str(exc)}, ensure_ascii=False), file=sys.stderr)

    # ── 1. 前置检查 ──────────────────────────────────────────
    # ── 0.5 自主活动意图：Alpha 自己安排的下次醒来时间 ──────────
    # ⚠️ **Runtime 不审批**这个时间（用户 2026-12-12）：
    #    > Runtime 不应审批 Alpha 选择的唤醒时间，
    #    > 也不应判断它提出的唤醒理由是否有价值。
    #    > 只需要检查实际运行是否满足外部权威约束。
    # ⇒ 意图没到期就**不启动**任何认知活动（"定期检查文件"≠"定期唤醒大模型"）。
    # ⚠️ 记录**这次是被什么触发的**——决定后面消费什么：
    #    · 意图到期 ⇒ 消费意图（它是"用掉了"）
    #    · 外部事件 ⇒ 消费事件，但**保留** Alpha 排好的下一次预约
    _wake_intent_due = False
    # ⚠️ **触发源**（观察期要用它区分"自主产生" vs "受用户引导"）：
    #    wake_intent_due  = Alpha 自己排的时间到了（自主）
    #    external_event   = 外部消息激活（受影响）
    #    fallback         = 保底间隔（自主，但非它主动安排）
    #    no_intent        = 没有意图（自主）
    _trigger = "unknown"
    _active_intents = []
    _occasion_intents = []
    _resume_session_id = ""
    _restore_run = None
    # ⚠️ 2026-12-19 (boris) fix: hoist the import out of the conditional.
    # `--ignore-wake-intent` skipped this block, so the later
    # `RunController(...)` call (section 2.5) raised
    #   NameError: cannot access local variable 'RunController' ...
    # which silently disabled event/intent consumption.
    from ci.v3.activity import ActivityStore, RunController
    if not args.ignore_wake_intent:
        try:
            _ctl = RunController(ActivityStore(args.activity_dir))
            _dec = _ctl.decide(now=datetime.now(),
                              fallback_minutes=args.fallback_minutes,
                              max_sleep_minutes=args.max_sleep_minutes,
                              budget_remaining=_budget_remaining)
            _wake_intent_due = (_dec.get("reason") == "wake_intent_due")
            _occasion_intents = [ _dec["intent"] ] if _dec.get("intent") else []
            _active_intents = [ _dec["intent"] ] if _wake_intent_due and _dec.get("intent") else []
            _trigger = str(_dec.get("reason") or "unknown")
            _resume_session_id = str(_dec.get("session_id") or "")
            if not _dec.get("start"):
                # ⚠️ 单行 JSON：调用方（测试、运维脚本）按第一行解析。
                print(json.dumps({
                    "woke": False,
                    "reason": "alpha_asked_to_wait",
                    "detail": _dec,
                }, ensure_ascii=False))
                return 0
        except Exception as exc:                    # noqa: BLE001
            # 读不到意图**不该**挡住唤醒——那等于让 Alpha 永远醒不了。
            print(json.dumps({"wake_intent_error": str(exc)},
                             ensure_ascii=False), file=sys.stderr)

    # ── 0.6 Run / Session 身份 ────────────────────────────
    # ⚠️ **Run ≠ Session**（用户 2026-12-12）：
    #    > Run 是一个相对完整的自主活动过程；Session 是其中的临时认知空间。
    #    > 一个 Run 可以跨越多个 Session，也可以中途休眠。
    # ⇒ 这里维护 run.json（Run 身份 + 当前 Session），
    #    下一�� Session 由 Alpha 的意图（continuation）决定。
    run_state = None
    try:
        from ci.v3.activity import ActivityStore, RunState
        _store = ActivityStore(args.activity_dir)
        run_state = _store.load_run()
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"run_state_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)

    # ── 0.55 预算拒绝退避：同一批未交付事件不在预算耗尽时空转 ──
    # 实测（boris 2026-12-26 07:00–09:00）：预算池见底后，未消费事件让同一批
    # 事件每 5 分钟换一轮失败（24 轮），每轮都起 DSH、读上下文、被拒。
    # 设定：因「预算拒绝」失败 ⇒ 写一条冷却记录（默认 30 分钟，可配）；
    # 冷却期内只做锁/状态检查并打印退避原因，不调模型；预算池有余额或跨日即解除。
    _backoff = None
    try:
        _bpath = _backoff_path(args.activity_dir)
        if _bpath.exists():
            _bdata = json.loads(_bpath.read_text(encoding="utf-8"))
            _until = str(_bdata.get("until") or "")
            if _until:
                _until_dt = datetime.fromisoformat(_until)
                if _until_dt.tzinfo is not None:
                    _until_dt = _until_dt.astimezone().replace(tzinfo=None)
                # 只认同一天写下的冷却记录（跨日 ⇒ 新额度，自动解除）。
                if datetime.now() < _until_dt and str(_bdata.get("day") or "") == day:
                    _backoff = _bdata
    except Exception as exc:                       # noqa: BLE001
        print(json.dumps({"backoff_error": str(exc)}, ensure_ascii=False), file=sys.stderr)

    if _backoff is not None and not args.ignore_wake_intent:
        print(json.dumps({"woke": False, "reason": "budget_backoff",
                          "backoff": _backoff}, ensure_ascii=False))
        return 0

    gate = WakeGate(
        goals_db=goals_db, budget_db=budget_db, lock_path=lock_path,
        root_goal=_load_root_goal(args.root_goal_file),
        pool=args.pool,
    )
    decision = gate.check(day=day)
    if not decision.ok:
        print(json.dumps({"woke": False, "reason": decision.reason,
                          "detail": decision.detail},
                         ensure_ascii=False, indent=2))
        return 3      # 3 = "本次不唤醒"（不是错误）

    token = decision.detail.get("token")
    print(json.dumps({"woke": True, "reason": decision.reason,
                      "root_goal_id": decision.root_goal_id,
                      "budget": {k: decision.detail.get(k) for k in
                                 ("day", "pool", "limit", "spent", "held", "remaining")}},
                     ensure_ascii=False))

    if args.dry_run:
        gate.release(token)
        print(json.dumps({"dry_run": True}, ensure_ascii=False))
        return 0

    # ── 2.0 记录待消费的事件（**先不消费**）─────────────────
    #    ⚠️ **顺序是 P0**（2026-12-13 审阅指出，用户已独立核对源码）：
    #    接收消息 → 唤醒 Alpha → **正文进入上下文** → 确认交付 → 标记消费。
    #    之前是"启动模型之前就标记消费" ⇒
    #    Runtime 认为消息已交付，但 goal-inject 只注入**未消费**的事件
    #    ⇒ **模型可能根本没看到那条消息**。
    #    ⇒ 消费必须**推迟到回合成功之后**（见 §3）；
    #    回合失败 ⇒ 消息保留，下一轮还在。
    #
    #    ⚠️ **也不能无条件清 next_wake.json**（Alpha 发现的第三个缺陷）：
    #    唤醒意图是 Alpha 自己排的**下一次**预约；
    #    事件触发的唤醒**保留**预约。
    #    ⇒ 只有"确实是意图到期触发的唤醒"才消费意图。
    _pending_event_ids: list[str] = []
    try:
        _ctl2 = RunController(ActivityStore(args.activity_dir))
        _events2 = _ctl2.store.pending_events()
        if _events2:
            # ⚠️ 用**稳定 id**（飞书 message_id / uuid），不是秒级时间戳
            _pending_event_ids = [str(e.get("id") or e.get("at") or "")
                                  for e in _events2]
            print(json.dumps({"events_pending_delivery": len(_pending_event_ids)},
                             ensure_ascii=False), file=sys.stderr)
        # Multi-intent accounting is delayed until the round confirms delivery.
        # Do not clear next_wake here: only after its snapshot is used.
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"wake_consume_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)

    # ── 2. 起一次 alpha 回合 ────────────────────────────────
    # ⚠️⚠️ 先**接管**预约锁：把持有者从"刚做完 check、马上要退出的进程"
    #    换成"真正在跑回合的这个进程"。
    #
    #    不接管的后果（2026-12-12 实测踩到）：
    #    check 进程退出后，锁的持有者是一个**已死的进程** ⇒
    #    下一个调度器会把它当"已有自主回合在运行"而拒绝 ⇒
    #    **一次被 kill 的唤醒会永久锁死后续所有唤醒**。
    #
    #    接管之后，回收判据回到"持有者进程是否还活着"：
    #    被 kill 的回合 ⇒ 锁被回收 ⇒ 下次能唤醒。
    try:
        gate.lock.take_over()
    except Exception as exc:                   # noqa: BLE001
        # 接管失败（如锁已被别人接管）⇒ 不该继续跑（可能有别的回合在跑）。
        print(json.dumps({"woke": False, "reason": f"锁接管失败：{exc}"},
                         ensure_ascii=False, indent=2))
        return 3

    dsh_bin = args.dsh_bin or "dsh"
    cmd = [dsh_bin, "--profile", args.profile]
    # ── Run / Session 归属：继续、开新的、还是结束？────────────
    # ⚠️ 由 **Alpha 的唤醒意图**（continuation）决定，不是程序定的：
    #    "continue"     → 接着上次的上下文（同一个 Session，同一个 Run）
    #    "new_session"  → 同一个 Run，换个 Session（交接信息从 checkpoint.md 取）
    #    "end"          → **结束这个 Run**，下次是**独立的新 Run**（空工作集）
    session_id = ""
    continuation = "end"
    run_id = run_state.run_id if run_state is not None else ""
    try:
        from ci.v3.activity import ActivityStore as _AS
        _st = _AS(args.activity_dir)
        _selected_for_start = _active_intents if _active_intents else _occasion_intents
        _wake = _st.load_wake() if not _selected_for_start else None
        if _selected_for_start:
            sample = _selected_for_start[0]
            continuation = str(sample.get("continuation") or "new_session")
            # Intent id is the durable link. Never use an old Research Run for
            # a new routine appointment. Explicit continue can restore its Run.
            _restore_run = str(sample.get("run_id") or "")
            if continuation == "new_session" and not _restore_run:
                run_id = ""
        elif _wake is not None:
            continuation = _wake.continuation or "end"
        # ⚠️ **Alpha 自己发现的第二个缺陷**（2026-12-13）：
        #    continuation **只从 next_wake.json 读** ⇒ 事件唤醒时读不到
        #    ⇒ 落回 "end" ⇒ 每次事件唤醒都开新 Run / 新 Session，丢上下文。
        # ⇒ **事件唤醒时**，接续方式由**事件本身**决定；
        #    没有事件（或事件没指定）⇒ 保持 Alpha 排的意图里的方式。
        _evs = _st.pending_events()
        if _evs:
            _ev_cont = str(_evs[-1].get("continuation") or "").strip()
            if _ev_cont in ("continue", "new_session", "end"):
                continuation = _ev_cont
            elif _wake is None:
                # 事件没指定接续方式 ⇒ 保守：延续当前 Run/Session
                #（"end" 会开新 Run ⇒ 丢上下文）
                continuation = "continue"
        if continuation == "continue" and run_state is not None:
            if not _restore_run or _restore_run == run_id:
                session_id = run_state.session_id or ""
                if run_state is not None and not getattr(run_state, "session_id_verified", True):
                    # 猜出来的 session id 不能成为恢复依据（P0-R）
                    session_id = ""
                    print(json.dumps({"session_id_unverified": "上次 session_id 来自 mtime 扫描，不用于 continue 恢复"},
                                     ensure_ascii=False), file=sys.stderr)
            else:
                # 恢复到**另一个历史 Run**（多意图交错时的暂停-恢复）：
                # 从 session_log 找该 Run 最近一次可核验的 Session。
                try:
                    _hist = [r for r in _st.load_sessions(run_id=_restore_run, limit=50)
                             if r.get("session_id") and r.get("source") in ("stdout-json", "explicit")]
                    if _hist:
                        run_id = _restore_run
                        session_id = str(_hist[-1]["session_id"])
                        print(json.dumps({"run_restored": _restore_run, "session_id": session_id},
                                         ensure_ascii=False), file=sys.stderr)
                    else:
                        print(json.dumps({"run_restore_unavailable": _restore_run},
                                         ensure_ascii=False), file=sys.stderr)
                except Exception as exc:            # noqa: BLE001
                    print(json.dumps({"run_restore_error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        if continuation == "end" or (_trigger == "root_review" and continuation == "new_session"):
            # A root-level or ended occasion does not inherit a local workset.
            run_id = ""
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"session_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)
    _prev_session_id = str(getattr(run_state, "session_id", "") or "") if run_state is not None else ""
    if not run_id:
        run_id = f"run_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    # ⚠️ **Run 身份必须在活动开始前就落盘**（用户 2026-12-12 指出）：
    #    之前是"回合结束后才写" ⇒ 回合中途被杀 ⇒ run.json 还是旧的
    #    ⇒ 下次醒来认不出这个 Run 属于谁。
    try:
        from ci.v3.activity import ActivityStore as _AS3, RunState as _RS3
        _st3 = _AS3(args.activity_dir)
        _prev3 = _st3.load_run()
        _st3.save_run(_RS3(
            run_id=run_id,
            status="active",
            session_id=session_id,
            started_at=(_prev3.started_at if _prev3 and _prev3.run_id == run_id else ""),
            last_wake_at=datetime.now().isoformat(timespec="seconds"),
            continuation=continuation,
            session_id_verified=bool(session_id),
        ))
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"run_prewrite_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)
    _want_json_sid = not session_id   # 新会话：让 DSH 首行报出本次 sessionId（可核验）
    if session_id:
        cmd += ["--session-id", session_id]
    if _want_json_sid:
        cmd.append("--json")
    _occasion = []
    for _i in _occasion_intents:
        _occasion.append("- [" + str(_i.get("kind") or "research") + "] " + str(_i.get("reason") or "（没有指定主题；这是重新审视方向的机会）"))
    _occasion_text = ("\n\n本次通过调度进入活动的线索（仅为线索，不是必须执行的任务）：\n" + "\n".join(_occasion)) if _occasion else ""
    if _trigger in ("root_review", "max_sleep"):
        _occasion_text += "\n\n现在可以自主选择是否有值得投入的方向，也可以重新审视已有目标、探索或等待；没有必须做的事。"
    cmd.append(WAKE_PROMPT + _occasion_text)
    env = {**os.environ}
    # ⚠️ `dsh.CMD` 是个 batch shim，里面调 `node` ⇒ node 必须在 PATH 上。
    #    小白马上 node 在 D:\dsh\node（小白马部署脚本会把它加进 PATH，
    #    但从 SSH 直接起的进程没有那个环境）。
    if args.node_dir and args.node_dir.lower() not in env.get("PATH", "").lower():
        env["PATH"] = args.node_dir + os.pathsep + env.get("PATH", "")
    # ⚠️ DSH_HOME 必须显式传：profile 目录在 DSH_HOME\profiles\<name> 下。
    #    不设的话 DSH 用 ~/.dsh ⇒ 找不到 alpha profile
    #    （实测报 "profile \"alpha\" does not exist"）。
    if args.dsh_home:
        env["DSH_HOME"] = args.dsh_home
    # ⚠️ 模型凭据在共享 env 文件里（小白马：D:\dsh\env\bridge.env）。
    #    不加载 ⇒ DSH 报 MISSING_CREDENTIAL（llm-deepseek: no API key）。
    #    只加载**白名单前缀**的键，不把整个文件塞进环境。
    if args.env_file:
        env.update(_load_env_file(args.env_file))
    # ── Run 预写之后：记一条 start 生命周期事件（P1-B-R）──
    try:
        from ci.v3.activity import ActivityStore as _AS_ST
        _AS_ST(args.activity_dir).record_session(
            run_id=run_id, session_id=session_id,
            continuation=continuation, source="start", status="active",
            event="start",
        )
    except Exception as exc:                   # noqa: BLE001
        print(json.dumps({"session_start_log_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)

    log_path = Path(args.log or (lock_path.parent / "wake-last.log"))
    _stream_sid = {"sid": ""}

    def _on_session(sid: str) -> None:
        """DSH 首行 session 事件到达 ⇒ 立刻写进 run.json（回合进行中可查状态）。"""
        _stream_sid["sid"] = sid
        try:
            from ci.v3.activity import ActivityStore as _AS_S, RunState as _RS_S
            _st_s = _AS_S(args.activity_dir)
            _cur = _st_s.load_run()
            if _cur is not None and not _cur.session_id:
                _cur.session_id = sid
                _cur.session_id_verified = True
                _st_s.save_run(_cur)
        except Exception as exc:                # noqa: BLE001
            print(json.dumps({"session_id_midwrite_error": str(exc)},
                             ensure_ascii=False), file=sys.stderr)

    # ⚠️ 锁在**所有收尾**（session 解析、事件/意图消费、activity_log、run.json）
    #    完成之后才放（P0-R）：之前 `_run_round` 返回就放锁，下一轮唤醒可能
    #    在上一轮状态落盘前进来，造成状态竞争。
    result = _run_round(cmd, cwd=args.cwd or _alpha_workspace(), env=env,
                        timeout=(args.timeout if args.timeout and args.timeout > 0 else None),
                        log_path=log_path, on_session=_on_session)

    # ── 2.4 本次 Session id（可核验来源）──────────────────────
    #    新会话（未传 --session-id）时命令带 `--json`；DSH 首行 `type=="session"`
    #    的 sessionId 就是本次实际会话（dsh-headless json-stream）。
    #    取不到才退回按 mtime 扫描（并显式告警，不静默绑错）。
    _sid, _sid_src = "", "none"
    try:
        _home_r = args.dsh_home or os.environ.get("DSH_HOME", "")
        if session_id:
            _sid, _sid_src = session_id, "explicit"
        if not _sid and _stream_sid["sid"]:
            _sid, _sid_src = _stream_sid["sid"], "stdout-json"
        if not _sid and _want_json_sid:
            _sid = _session_id_from_json_log(result.get("log") or "")
            if _sid:
                _sid_src = "stdout-json"
        if not _sid:
            _sid = _newest_session_id(_home_r)
            if _sid:
                _sid_src = "scan-newest"
                print(json.dumps({"session_id_warning":
                                  "未从 --json 取到本次 sessionId，退回按 mtime 扫描（可能绑错）"},
                                 ensure_ascii=False), file=sys.stderr)
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"session_id_error": str(exc)}, ensure_ascii=False), file=sys.stderr)

    # ── 2.5 确认交付 ⇒ 标记事件已消费 ─────────────────────
    #    ⚠️ **只有回合成功（rc=0）才消费**：
    #    回合失败 ⇒ 消息**保留**，下一轮还能看到（不丢用户的话）。
    #    ⇒ 这就是"接续 → 入上下文 → 确认 → 消费"里的最后一步。
    _round_ok = (result.get("rc") == 0)
    try:
        _bpath2 = _backoff_path(args.activity_dir)
        if _round_ok:
            if _bpath2.exists():
                _bpath2.unlink()
        elif _round_budget_denied(result, Path(result.get("log") or "")):
            from datetime import timedelta
            _mins = max(1, int(args.budget_backoff_minutes))
            _rec = {"until": (datetime.now() + timedelta(minutes=_mins)).isoformat(timespec="seconds"),
                    "minutes": _mins, "reason": "budget_denied", "day": day,
                    "at": datetime.now().isoformat(timespec="seconds")}
            _bpath2.write_text(json.dumps(_rec, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({"budget_backoff_set": _rec}, ensure_ascii=False), file=sys.stderr)
    except Exception as exc:                       # noqa: BLE001
        print(json.dumps({"backoff_set_error": str(exc)}, ensure_ascii=False), file=sys.stderr)
    if _round_ok:
        try:
            from ci.v3.activity import ActivityStore as _AS4, WakeIntent as _WI4
            _st4 = _AS4(args.activity_dir)
            for selected in _active_intents:
                _st4.remove_intent(str(selected.get("intent_id") or ""), wake_at=str(selected.get("wake_at") or ""))
            _kinds = {str(x.get("kind") or "research") for x in _active_intents}
            _rest = _st4.load_intents()
            if _active_intents and _kinds <= {"routine"} and not any(i.kind in ("research", "global") for i in _rest):
                from datetime import timedelta
                # One recovered root occasion, consumed once. Do not let routine
                # decide the next root activity; nor fabricate a repeated loop.
                _next_root = datetime.now().astimezone() + timedelta(minutes=1)
                _st4.upsert_intent(_WI4.make(
                    wake_at=_next_root.isoformat(timespec="seconds"), kind="research",
                    reason="局部履约已经结束；现在可以回到根目标自行决定是否继续研究、换方向、或休息。不是必须执行的任务。",
                    continuation="new_session"))
            if not _active_intents and _wake_intent_due:
                legacy = _st4.load_wake()
                if legacy is not None and legacy.wake_at == _dec.get("intent", {}).get("wake_at"):
                    _st4.clear_wake()
        except Exception as exc:
            print(json.dumps({"wake_consume_error": str(exc)}, ensure_ascii=False), file=sys.stderr)
    if _pending_event_ids:
        try:
            _ctl3 = RunController(ActivityStore(args.activity_dir))
            _n3 = _ctl3.store.consume_events(_pending_event_ids) if _round_ok else 0
            print(json.dumps({
                "events_consumed": _n3,
                "events_kept": 0 if _round_ok else len(_pending_event_ids),
                "round_ok": _round_ok,
            }, ensure_ascii=False), file=sys.stderr)
        except Exception as exc:                # noqa: BLE001
            print(json.dumps({"event_consume_error": str(exc)},
                             ensure_ascii=False), file=sys.stderr)

    # ── 2.8 记一条活动记录（**触发源在这里**）─────────────────
    #    ⚠️ 观察期要区分「Alpha 自主产生的活动」与「受用户引导的活动」
    #    ⇒ 必须把**触发源**持久化，否则汇总里只能靠猜。
    try:
        _rec = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "session_id_source": _sid_src,
            "trigger": _trigger,
            "run_id": run_id,
            "session_id": _sid,
            "rc": result.get("rc"),
            "elapsed_s": result.get("elapsed_s"),
            "timed_out": result.get("timed_out"),
            "continuation": continuation,
            "events_delivered": len(_pending_event_ids) if _round_ok else 0,
        }
        _al = Path(args.activity_dir) / "activity_log.jsonl"
        with _al.open("a", encoding="utf-8") as _fh:
            _fh.write(json.dumps(_rec, ensure_ascii=False) + "\n")
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"activity_log_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)

    # ── 2.9 Session 历史（P1-B 最小会话网络）──────────────────
    #   每次活动追加一行：session_id / run_id / 上一个 Session（仅当同一 Run
    #   换会话时非空）/ 生命周期 / 来源。原始 transcript 仍只在 DSH 会话目录，
    #   不复制正文（方案 §5.2：不重复存放 transcript 与产物正文）。
    try:
        from ci.v3.activity import ActivityStore as _AS5
        _st5 = _AS5(args.activity_dir)
        _this_run = run_id or (_st5.load_run().run_id if _st5.load_run() else "")
        _status = "ok" if _round_ok else ("interrupted" if result.get("timed_out") else "failed")
        _prev_s = ""
        _prev_run_id = str(getattr(run_state, "run_id", "") or "") if run_state is not None else ""
        # 只有**同一个 Run 换会话**才连 previous_session（continues_from）。
        # continuation=end ⇒ 独立新 Run：不与旧 Session 连线。
        if (_sid and _prev_session_id and _sid != _prev_session_id
                and _this_run and _this_run == _prev_run_id):
            _prev_s = _prev_session_id
        _goal_ids: list[str] = []
        try:
            import sqlite3 as _sq
            _gdb = Path(args.goals_db) if getattr(args, "goals_db", "") else None
            if _gdb and _gdb.exists() and _this_run:
                _gc = _sq.connect(f"file:{_gdb}?mode=ro", uri=True)
                try:
                    _goal_ids = [str(r[0]) for r in _gc.execute(
                        "SELECT goal_id FROM goal_activation WHERE scope=? ORDER BY at",
                        (_this_run,)).fetchall()]
                finally:
                    _gc.close()
        except Exception:                     # noqa: BLE001
            _goal_ids = []
        _st5.record_session(
            run_id=_this_run, session_id=_sid, previous_session=_prev_s,
            continuation=continuation, source=_sid_src, rc=result.get("rc"),
            status=_status, goals=_goal_ids,
        )
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"session_log_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)

    # ── 3. 落 Run 状态（Run 身份 + 本次用的 Session）──────────
    # ⚠️ **Run 跨 Session**：Session 换了，但 Run 还在
    #    （用户 2026-12-12：> 一个 Run 可以跨越多个 Session）。
    try:
        from ci.v3.activity import ActivityStore as _AS2, RunState as _RS
        _st2 = _AS2(args.activity_dir)
        _prev = _st2.load_run()
        # ⚠️ **用上面算出来的 run_id**（end ⇒ 新 Run），
        #    不要在这里又从 _prev 取一次——那会把"结束旧 Run"抹掉。
        _run_id = run_id or (_prev.run_id if _prev else "") or (
            "run_" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        # ⚠️ **Session id 要从 DSH 实际生成的会话里取**——
        #    我们没传 --session-id 时是 DSH 自己铸的（session-<uuid>），
        #    Runtime 事先不知道。
        # ⚠️ `--dsh-home` 没传时**回落��环境变量**——
        #    否则 Session id 永远取不到（DSH_HOME 是 DSH 真正用的家目录）。
        _after = _st2.load_run()
        _explicit_end = bool(_after and _after.run_id in (_run_id, "") and _after.status == "ended" and _after.note == "ended by alpha")
        if _explicit_end:
            # Preserve activity_end's terminal state and associate its session.
            # Retain the run wake time so max_sleep cooldown is not reset to
            # never-woken after every explicit end (which caused rapid root reviews).
            _ended = _after
            _ended.session_id = _ended.session_id or _sid
            _ended.started_at = _ended.started_at or (_prev.started_at if _prev else "")
            _ended.last_wake_at = datetime.now().isoformat(timespec="seconds")
            _ended.continuation = continuation
            _st2.save_run(_ended)
        else:
            _st2.save_run(_RS(
                run_id=_run_id, status="active", session_id=_sid,
                started_at=(_prev.started_at if _prev else ""),
                last_wake_at=datetime.now().isoformat(timespec="seconds"),
                continuation=continuation,
                session_id_verified=(_sid_src in ("explicit", "stdout-json"))))
    except Exception as exc:                    # noqa: BLE001
        print(json.dumps({"run_persist_error": str(exc)},
                         ensure_ascii=False), file=sys.stderr)

    # ⚠️ Windows 控制台默认 GBK ⇒ 打印模型输出里的中文/符号会抛
    #    UnicodeEncodeError，**把一次成功的回合变成失败**（2026-12-12 实测）。
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                        # noqa: BLE001
        pass
    try:
        gate.release(token)
    except Exception:                          # noqa: BLE001
        pass
    print(json.dumps({"woke": True, "round": result}, ensure_ascii=False, indent=2))
    return 0 if result["rc"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
