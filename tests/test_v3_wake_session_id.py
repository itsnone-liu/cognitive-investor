"""本次 Session id 的可核验来源（P0-3.2，2026-12-26）。

原实现：新会话（未传 --session-id）后按 mtime 扫描 DSH_HOME/sessions 取最新目录。
问题：共用 DSH_HOME 下其他用户会话/子任务/并发活动会绑错（方案 W08）。

现行：新会话分支给 DSH 传 `--json`；首行 `{"type":"session","sessionId":...}`
即本次真实 sessionId（dsh-headless json-stream 契约），解析不到才退回扫描并告警。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-27"


def _setup(tmp_path: Path, fake_body: str):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n  metric: net_NAV_CAGR\n"
        "budget:\n  pools: {default: 1000000, trade: 1000000}\n", encoding="utf-8")
    from ci.v3.budget import BudgetGateway
    BudgetGateway(tmp_path / "budget.db").ensure_day(DAY, {"default": 1000000, "trade": 1000000})
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text(fake_body)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


def _run(tmp_path: Path, fake: Path):
    env = {**os.environ, "DSH_V3_ROOT": str(tmp_path)}
    cmd = [sys.executable, "scripts/v3_wake_run.py",
           "--activity-dir", str(tmp_path / "activity"),
           "--goals-db", str(tmp_path / "goals.db"),
           "--budget-db", str(tmp_path / "budget.db"),
           "--lock-path", str(tmp_path / "run.lock"),
           "--day", DAY, "--dsh-bin", str(fake),
           "--dsh-home", str(tmp_path / "dshhome"),
           "--max-sleep-minutes", "0"]
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120, env=env)


def test_json_session_event_provides_session_id(tmp_path):
    fake = _setup(tmp_path,
        '#!/bin/sh\necho \'{"type":"session","sessionId":"session-json-abc","cwd":"x"}\'\n'
        'echo \'{"type":"final","text":"done"}\'\n')
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    run = json.loads((tmp_path / "activity" / "run.json").read_text())
    assert run["session_id"] == "session-json-abc"
    rec = json.loads((tmp_path / "activity" / "activity_log.jsonl").read_text().splitlines()[-1])
    assert rec["session_id_source"] == "stdout-json"


def test_new_session_branch_passes_json_flag(tmp_path):
    fake = _setup(tmp_path,
        '#!/bin/sh\necho "$@" > "$(dirname "$0")/args.txt"\n'
        'echo \'{"type":"session","sessionId":"session-json-abc"}\'\n')
    _run(tmp_path, fake)
    args = (tmp_path / "args.txt").read_text()
    assert "--json" in args


def test_fallback_scan_warns(tmp_path):
    fake = _setup(tmp_path, '#!/bin/sh\necho "plain text no json"\n')
    # 造一个“最新”的旧会话目录，验证退回扫描并告警
    sess = tmp_path / "dshhome" / "sessions" / "--x--" / "session-old-scan-1"
    sess.mkdir(parents=True)
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    assert "session_id_warning" in p.stderr
    run = json.loads((tmp_path / "activity" / "run.json").read_text())
    assert run["session_id"] == "session-old-scan-1"
    rec = json.loads((tmp_path / "activity" / "activity_log.jsonl").read_text().splitlines()[-1])
    assert rec["session_id_source"] == "scan-newest"
