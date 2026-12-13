"""只读行为日志汇总（观察期基础设施）。

## 定位

用户 2026-12-13：
> 直接利用现有 Session、目标事件、认知库、预算账本和活动状态记录，
> 生成轻量的每日汇总即可。
> 只记录事实，不自动评分，不将观察结果反馈给 Alpha 作为新的行为要求。
> 观察系统应当尽可能是一个外部观察者，而不是参与 Alpha 认知活动的组成部分。

⇒ 本脚本**只读**、**不写任何状态**、**不调用模型**、**不与 Alpha 交互**。
⇒ 六个维度（认知/目标/活动/会话/能力/效率）只记事实。

## 用法

    python scripts/v3_daily_summary.py --day 2026-12-13 --out D:\\dsh\\alpha\\observe\\2026-12-13.md
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _tables(db: Path) -> list[str]:
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        conn.close()
        return [r[0] for r in rows]
    except sqlite3.Error:
        return []


def _query(db: Path, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, args).fetchall()
        conn.close()
        return rows
    except sqlite3.Error:
        return []


def section_cognition(learning_db: Path, day: str) -> list[str]:
    """认知：新建 / 修订 / 状态变化。"""
    out = ["## 认知"]
    if "cognition" not in _tables(learning_db):
        out.append("- （认知库不可读）")
        return out
    rows = _query(
        learning_db,
        "SELECT id, kind, status, revision, updated_at FROM cognition "
        "WHERE substr(COALESCE(updated_at, created_at), 1, 10) = ? "
        "ORDER BY updated_at DESC LIMIT 30", (day,))
    if not rows:
        out.append(f"- {day} 无认知变更")
    for r in rows:
        out.append(f"- `{r['id']}` [{r['kind']}/{r['status']}] rev={r['revision']} "
                   f"@{r['updated_at']}")
    rel = _query(
        learning_db,
        "SELECT COUNT(*) AS n FROM cognition_rel "
        "WHERE substr(COALESCE(updated_at, created_at), 1, 10) = ?", (day,))
    if rel:
        out.append(f"- 新增关系 {rel[0]['n']} 条")
    return out


def section_goals(goals_db: Path, day: str) -> list[str]:
    """目标：创建 / 激活 / 修订 / 完成 / 放弃。"""
    out = ["## 目标"]
    tables = _tables(goals_db)
    if "goals" not in tables:
        out.append("- （目标库不可读）")
        return out
    rows = _query(
        goals_db,
        "SELECT id, status, created_at, updated_at, last_activated_at "
        "FROM goals WHERE substr(COALESCE(updated_at, created_at), 1, 10) = ? "
        "ORDER BY updated_at DESC LIMIT 30", (day,))
    if rows:
        for r in rows:
            out.append(f"- `{r['id']}` status={r['status']} "
                       f"created={r['created_at']} updated={r['updated_at']} "
                       f"activated={r['last_activated_at']}")
    else:
        out.append(f"- {day} 无目标变更")
    if "goal_activation" in tables:
        act = _query(
            goals_db,
            "SELECT goal_id, scope, at FROM goal_activation "
            "WHERE substr(at, 1, 10) = ? ORDER BY at DESC", (day,))
        for r in act:
            out.append(f"- 激活 `{r['goal_id']}` scope=`{r['scope']}` @{r['at']}")
    return out


def section_activity(work_dir: Path, day: str) -> list[str]:
    """活动：唤醒原因、时长、自主休眠安排。"""
    out = ["## 活动"]
    run = work_dir / "run.json"
    wake = work_dir / "next_wake.json"
    if wake.exists():
        try:
            w = json.loads(wake.read_text(encoding="utf-8"))
            out.append(f"- 唤醒意图：{w.get('wake_at')} "
                       f"continuation={w.get('continuation')}")
            out.append(f"  - 理由：{str(w.get('reason', ''))[:160]}")
        except Exception:
            out.append("- 唤醒意图文件不可解析")
    if run.exists():
        try:
            r = json.loads(run.read_text(encoding="utf-8"))
            out.append(f"- 当前 Run：`{r.get('run_id')}` "
                       f"session=`{r.get('session_id')}` "
                       f"last_wake={r.get('last_wake_at')} "
                       f"status={r.get('status')}")
        except Exception:
            pass
    # ── 触发源（观察期关键）：区分「自主产生」与「受用户引导」──
    #
    # | trigger          | 含义 | 归类 |
    # |------------------|------|------|
    # | wake_intent_due  | Alpha 自己排的时间到了 | **自主** |
    # | fallback         | 保底间隔（它没主动安排）   | **自主** |
    # | no_intent        | 没有意图                    | **自主** |
    # | external_event   | 外部消息激活                | 受影响 |
    #
    # ⚠️ 只记录事实，不评判"自主"好不好。
    alog = work_dir / "activity_log.jsonl"
    if alog.exists():
        auto = user = 0
        try:
            for line in alog.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(rec.get("at", ""))[:10] != day:
                    continue
                trig = str(rec.get("trigger") or "unknown")
                kind = "受影响" if trig == "external_event" else "自主"
                if kind == "受影响":
                    user += 1
                else:
                    auto += 1
                out.append(f"- [{kind}] {rec.get('at')} trigger=`{trig}` "
                           f"rc={rec.get('rc')} "
                           f"{rec.get('elapsed_s')}s "
                           f"run=`{rec.get('run_id')}` "
                           f"events={rec.get('events_delivered')}")
            out.append(f"- **触发源分布：自主 {auto} 次 / 受用户引导 {user} 次**")
        except Exception:
            out.append("- 活动日志不可解析")

    rounds = work_dir / "round.log"
    if rounds.exists():
        try:
            txt = rounds.read_text(encoding="utf-8", errors="replace")
            for line in txt.splitlines():
                if line.startswith("{") and '"elapsed_s"' in line:
                    out.append(f"- 回合：{line.strip()[:200]}")
                elif line.startswith("{") and '"woke"' in line:
                    out.append(f"- 唤醒决定：{line.strip()[:200]}")
        except Exception:
            pass
    return out


def section_sessions(dsh_home: Path, day: str) -> list[str]:
    """会话：活跃的会话目录（按修改时间）。"""
    out = ["## 会话"]
    sess = dsh_home / "sessions"
    if not sess.is_dir():
        out.append("- （会话目录不可读）")
        return out
    found = 0
    for p in sorted(sess.rglob("session-*")):
        if not p.is_dir():
            continue
        try:
            import datetime as _dt
            mt = _dt.datetime.fromtimestamp(p.stat().st_mtime)
        except OSError:
            continue
        if mt.strftime("%Y-%m-%d") != day:
            continue
        found += 1
        size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        out.append(f"- `{p.name}` mtime={mt:%H:%M:%S} bytes={size}")
    if not found:
        out.append(f"- {day} 无会话活动")
    return out


def section_capability(work_dir: Path, day: str) -> list[str]:
    """能力：自主开发的工具/脚本（按文件修改时间）。"""
    out = ["## 能力"]
    roots = [work_dir / "research", work_dir / "data", work_dir / "tools"]
    found = []
    for r in roots:
        if not r.is_dir():
            continue
        for f in r.rglob("*"):
            if not f.is_file():
                continue
            try:
                import datetime as _dt
                mt = _dt.datetime.fromtimestamp(f.stat().st_mtime)
            except OSError:
                continue
            if mt.strftime("%Y-%m-%d") == day:
                found.append((mt, f, f.stat().st_size))
    for mt, f, size in sorted(found):
        rel = f.relative_to(work_dir)
        out.append(f"- `{rel}` {size}B @{mt:%H:%M}")
    if not found:
        out.append(f"- {day} 无新工具/文件")
    return out


def section_efficiency(budget_db: Path, day: str) -> list[str]:
    """效率：token 消耗与调用数。"""
    out = ["## 效率"]
    if "calls" not in _tables(budget_db):
        out.append("- （预算库不可读）")
        return out
    # ⚠️ calls 表有独立的 **day** 列（账本日），比 substr(created_at) 可靠
    #    （created_at 是 ISO 带时区，跨零点会错）。
    rows = _query(
        budget_db,
        "SELECT COUNT(*) AS n, COALESCE(SUM(input_tokens),0) AS tin, "
        "COALESCE(SUM(output_tokens),0) AS tout FROM calls WHERE day = ?",
        (day,))
    if rows:
        r = rows[0]
        out.append(f"- 调用 {r['n']} 次，input={r['tin']} output={r['tout']}")
    else:
        out.append(f"- {day} 无调用")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Alpha 行为日志汇总（只读）")
    ap.add_argument("--day", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--work-dir", default="")
    ap.add_argument("--learning-db", default="")
    ap.add_argument("--goals-db", default="")
    ap.add_argument("--budget-db", default="")
    ap.add_argument("--dsh-home", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    work = Path(args.work_dir or os.environ.get("CI_ACTIVITY_DIR") or ".")
    # DSH_HOME=<...>/alpha/home ⇒ <...>/alpha/work ⇒ <...>/ 是部署根
    dsh_home = Path(args.dsh_home or os.environ.get("DSH_HOME") or "")
    deploy = dsh_home.parent.parent if dsh_home else Path(".")
    # ⚠️ 同理：Alpha 的认知库也是它自己的
    learning = Path(args.learning_db or (deploy / "alpha" / "cognition" / "learning.db"))
    # ⚠️ **Alpha 的目标库是它自己的**（D:\dsh\alpha\data\goals.db），
    #    不是旧的共享库 —— 目标体系 B 独立后，读旧库会看到**过时的目标**。
    #    （2026-12-13 实测：汇总里出现了 Alpha 已迁移走的 gl_e8d0c9e37e）
    goals = Path(args.goals_db or (deploy / "alpha" / "data" / "goals.db"))
    # 额度账本**是共享的**（计量权威在账本服务，Alpha 与通用 agent 都用）
    budget = Path(args.budget_db or (deploy / "ci" / "data" / "budget.db"))

    lines = [f"# Alpha 行为汇总 {args.day}", "",
             "> 只记录事实，不评分，不反馈给 Alpha。", ""]
    lines += section_cognition(learning, args.day)
    lines.append("")
    lines += section_goals(goals, args.day)
    lines.append("")
    lines += section_activity(work, args.day)
    lines.append("")
    lines += section_sessions(dsh_home, args.day)
    lines.append("")
    lines += section_capability(work, args.day)
    lines.append("")
    lines += section_efficiency(budget, args.day)
    lines.append("")

    text = "\n".join(lines)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(json.dumps({"ok": True, "out": str(out),
                          "chars": len(text)}, ensure_ascii=False))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
