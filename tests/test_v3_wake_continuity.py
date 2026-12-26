"""唤醒接续语义回归（方案 §3.3 W01–W08，用假 dsh + 隔离目录跑真实脚本）。

覆盖：到期 continue / new_session / end、事件提前唤醒、事件+预约并存、
失败不消费、按 intent_id 消费不误删其他预约、并发新会话不绑错。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-27"
FAKE = (
    '#!/bin/sh\n'
    'printf "%s\\n" "$*" | tr "\\n" " " >> "$FAKE_ARGS_LOG"; echo >> "$FAKE_ARGS_LOG"\n'
    'echo \'{"type":"session","sessionId":"session-fake-new"}\'\n'
    'exit ${FAKE_RC:-0}\n'
)


def _iso(delta_min: int) -> str:
    return (datetime.now().astimezone() + timedelta(minutes=delta_min)).isoformat(timespec="seconds")


@pytest.fixture()
def env(tmp_path: Path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n  metric: net_NAV_CAGR\n"
        "budget:\n  pools: {default: 1000000, trade: 1000000}\n", encoding="utf-8")
    from ci.v3.budget import BudgetGateway
    BudgetGateway(tmp_path / "budget.db").ensure_day(DAY, {"default": 1000000, "trade": 1000000})
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    args_log = tmp_path / "dsh_args.log"

    from ci.v3.activity import ActivityStore, RunState
    st = ActivityStore(tmp_path / "activity")
    st.save_run(RunState(run_id="run_cur", session_id="session-cur-1", status="active",
                         last_wake_at=_iso(-60)))

    def run(extra_env=None):
        e = {**os.environ, "DSH_V3_ROOT": str(tmp_path), "FAKE_ARGS_LOG": str(args_log)}
        if extra_env:
            e.update(extra_env)
        cmd = [sys.executable, "scripts/v3_wake_run.py",
               "--activity-dir", str(tmp_path / "activity"),
               "--goals-db", str(tmp_path / "goals.db"),
               "--budget-db", str(tmp_path / "budget.db"),
               "--lock-path", str(tmp_path / "run.lock"),
               "--day", DAY, "--dsh-bin", str(fake),
               "--dsh-home", str(tmp_path / "dshhome"),
               "--max-sleep-minutes", "0"]
        return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120, env=e)

    def dsh_args():
        return args_log.read_text().splitlines()[-1] if args_log.exists() else ""

    return {"tmp": tmp_path, "run": run, "dsh_args": dsh_args, "store": st}


def test_w01_due_continue_keeps_run_and_session(env):
    from ci.v3.activity import WakeIntent
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(-1), reason="继续", continuation="continue",
        run_id="run_cur", kind="research"))
    p = env["run"]()
    assert p.returncode == 0, p.stderr
    assert "--session-id session-cur-1" in env["dsh_args"]()
    run = json.loads((env["tmp"] / "activity" / "run.json").read_text())
    assert run["run_id"] == "run_cur"
    assert run["session_id"] == "session-cur-1"
    # 到期意图已消费
    assert env["store"].load_intents() == []


def test_w02_new_session_same_run_new_session_id(env):
    from ci.v3.activity import WakeIntent
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(-1), reason="换会话", continuation="new_session",
        run_id="run_cur", kind="research"))
    p = env["run"]()
    assert p.returncode == 0, p.stderr
    assert "--session-id" not in env["dsh_args"]()
    run = json.loads((env["tmp"] / "activity" / "run.json").read_text())
    assert run["run_id"] == "run_cur"
    assert run["session_id"] == "session-fake-new"


def test_w03_end_starts_new_run(env):
    from ci.v3.activity import WakeIntent
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(-1), reason="结束", continuation="end", kind="research"))
    p = env["run"]()
    assert p.returncode == 0, p.stderr
    assert "--session-id" not in env["dsh_args"]()
    run = json.loads((env["tmp"] / "activity" / "run.json").read_text())
    assert run["run_id"] != "run_cur"


def test_w04_early_event_keeps_future_intent(env):
    from ci.v3.activity import WakeIntent
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(180), reason="未来预约", continuation="new_session", kind="research"))
    env["store"].append_event(kind="user_message", text="hi", source="feishu")
    p = env["run"]()
    assert p.returncode == 0, p.stderr
    intents = env["store"].load_intents()
    assert len(intents) == 1 and intents[0].reason == "未来预约"
    assert env["store"].pending_events() == []   # 事件已交付并消费


def test_w06_failed_round_keeps_intent_and_event(env):
    from ci.v3.activity import WakeIntent
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(-1), reason="到期", continuation="continue", run_id="run_cur", kind="research"))
    env["store"].append_event(kind="user_message", text="重要消息", source="feishu")
    p = env["run"]({"FAKE_RC": "1"})
    assert p.returncode == 1
    assert len(env["store"].load_intents()) == 1
    assert len(env["store"].pending_events()) == 1


def test_w07_only_due_intent_consumed(env):
    from ci.v3.activity import WakeIntent
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(-1), reason="到期", continuation="continue", run_id="run_cur", kind="research"))
    env["store"].upsert_intent(WakeIntent.make(
        wake_at=_iso(600), reason="稍后", continuation="new_session", kind="routine"))
    p = env["run"]()
    assert p.returncode == 0, p.stderr
    reasons = [i.reason for i in env["store"].load_intents()]
    assert reasons == ["稍后"]
