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
    proc = subprocess.run([PY, "-c", code], cwd=str(CAPOBS), capture_output=True,
                          text=True, timeout=3600)
    for line in (proc.stdout or "").splitlines()[-10:]:
        print("  " + line, flush=True)
    if proc.returncode != 0:
        print("  STDERR: " + (proc.stderr or "")[-1500:], flush=True)
    return proc.returncode


def main() -> int:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    rc1 = run_scheduler_once()
    rc2 = run_em_flow(days)
    print(f"[refresh] done scheduler={rc1} em_flow={rc2}", flush=True)
    return 0 if rc1 == 0 and rc2 == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())