#!/usr/bin/env python3
"""只补当日东财板块资金流快照（一次 5 页、496 个板块）。

用途：
- `refresh_data.py` 晚间刷新时的 EM 步骤失败（上游 502 / 限流）后，
  在次日盘前再试一次；比整条 refresh 轻，不会重复跑 ETF/基金/两融。
- 单独手工补数：`python3 scripts/em_snapshot_once.py`

⚠️ JobRunner 的游标是单条 item 的字面量 "latest"，当天重跑会因
   `todo = [i for i in items if i > cursor]` 为空而 ok=0。先清游标。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
from pathlib import Path

CAPOBS = Path("/root/project/workspace/capital-observer")
sys.path.insert(0, str(CAPOBS))

from ingestion.adapters.em_flow import EMSectorFlowSnapshotAdapter  # noqa: E402
from ingestion.base import JobRunner  # noqa: E402


def main() -> int:
    db = CAPOBS / "data" / "capobs.db"
    key = f"em.flow_snapshot:{dt.date.today().isoformat()}"
    with sqlite3.connect(db) as conn:
        conn.execute("update job_run set cursor='' where job_key=?", (key,))
    runner = JobRunner(f"sqlite:///{db}", CAPOBS / "data" / "raw")
    summary = runner.run(EMSectorFlowSnapshotAdapter(), job_key=key)
    print(summary)
    return 0 if summary.get("status") == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
