"""数据刷新编排：补齐 capital-observer 的日常更新。

背景：capital-observer 的 `jobs/scheduler.py` 覆盖了指数、申万板块、两融、ETF、基金净值，
但**不包含东财板块资金流（em_flow）**，而申万四级资金流 `sf_*` 是 Agent 判断板块承接的
重要输入之一。历史缺口用 EMSectorFlowHistoryAdapter（按板块回补）填。

设计：单一进程顺序执行，避免两个调度器并发写同一个 SQLite。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

CAPOBS = Path("/root/project/workspace/capital-observer")
PY = "/root/.hermes/hermes-agent/venv/bin/python3"


def run_scheduler_once() -> int:
    print("[refresh] capital-observer scheduler --once", flush=True)
    proc = subprocess.run([PY, "-m", "jobs.scheduler", "--once"], cwd=str(CAPOBS),
                          capture_output=True, text=True, timeout=3600)
    for line in (proc.stdout or "").splitlines()[-20:]:
        print("  " + line, flush=True)
    if proc.returncode != 0:
        print("  STDERR: " + (proc.stderr or "")[-800:], flush=True)
    return proc.returncode


def run_em_flow(history_days: int = 40) -> int:
    """当日快照 + 最近 N 天历史回补（按已有板块清单）。"""
    code = f"""
import sys
sys.path.insert(0, {str(CAPOBS)!r})
from pathlib import Path
from ingestion.base import JobRunner
from ingestion.adapters.em_flow import EMSectorFlowSnapshotAdapter, EMSectorFlowHistoryAdapter
import sqlite3, datetime as dt

root = Path({str(CAPOBS)!r})
db = root / "data" / "capobs.db"
runner = JobRunner(f"sqlite:///{{db}}", root / "data" / "raw")
key = lambda n: f"{{n}}:{{dt.date.today().isoformat()}}"

# 1) 当日快照
# 2026-12-14：快照只有单条 item（"latest"），JobRunner 的游标是 "latest"，
# 当天重跑会因 todo 为空而 ok=0（看起来 succeeded 其实没写）。每次先把游标清空。
_conn0 = sqlite3.connect(db)
_conn0.execute("update job_run set cursor='' where job_key=?", (key("em.flow_snapshot"),))
_conn0.commit()
_conn0.close()
s = runner.run(EMSectorFlowSnapshotAdapter(), job_key=key("em.flow_snapshot"))
print("[em] snapshot:", s.get("status"), s.get("writes"))

# 2) 历史回补（已有板块）
conn = sqlite3.connect(db)
boards = [r[0].split(":", 1)[1] for r in conn.execute(
    "select distinct subject_key from fact_observation where metric='sf_main_net'").fetchall()]
conn.close()
print(f"[em] boards: {{len(boards)}}")
if boards:
    s2 = runner.run(EMSectorFlowHistoryAdapter(boards, lmt={history_days}),
                    job_key=key("em.flow_history"))
    print("[em] history:", s2.get("status"), s2.get("writes"))
"""
    print("[refresh] EM sector flow (snapshot + history)", flush=True)
    # 2026-12-14：东财 push2* 对 WARP/本机直连返回 502（中国出口正常），
    # 由 ci-egress.sh 统一选国内出口（mingt → 汤圆 SOCKS → WARP），这里不再剥代理。
    proc = subprocess.run([PY, "-c", code], cwd=str(CAPOBS), capture_output=True,
                          text=True, timeout=3600)
    for line in (proc.stdout or "").splitlines()[-10:]:
        print("  " + line, flush=True)
    if proc.returncode != 0:
        print("  STDERR: " + (proc.stderr or "")[-1500:], flush=True)
    return proc.returncode


def main() -> int:
    """用法: refresh_data.py [history_days] [--em-only] [--scheduler-only]

    2026-12-02 调整：
    - 默认只回补最近 5 天东财板块资金流（45 天深回补要让 90 个板块 × 45 天全部走代理，
      单次轻松超过 3600s，把整条 refresh 拖成 FAILED；而日常增量根本不需要 45 天）。
      深回补单独跑 `refresh_data.py 45 --em-only`（weekend timer）。
    - em_flow 超时/失败只记 WARN，不再让整个 refresh 变红：两融/ETF/指数才是 Agent 的主输入。
    """
    argv = sys.argv[1:]
    em_only = "--em-only" in argv
    sched_only = "--scheduler-only" in argv
    nums = [a for a in argv if not a.startswith("--")]
    days = int(nums[0]) if nums else 5

    rc1 = 0 if em_only else run_scheduler_once()
    rc2 = 0 if sched_only else run_em_flow(days)
    print(f"[refresh] done scheduler={rc1} em_flow={rc2}", flush=True)
    if rc1 != 0:
        return 1                      # 资金面主链路失败 → 红
    if rc2 != 0:
        print("[refresh] WARN: em_flow 失败/超时，仅影响板块资金流；主链路已成功", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())