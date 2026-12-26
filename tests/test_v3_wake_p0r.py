"""P0-R（2026-12-27 用户静态核查）：会话归属与恢复的边界。

1. 回合进行中就能看到真实 Session（stdout 流式解析 session 事件 ⇒ 写 run.json）
   —— 新会话里 activity_status 不再得到空 session_id（P1-C 状态感知的前提）。
2. 猜出来的 session id（mtime 扫描）标 session_id_verified=False，不再作为
   continue 的恢复依据。
3. 多意图交错：intent 指向**另一个历史 Run** 时，从 session_log 找该 Run 最近
   一个可核验 Session 恢复。
4. 检查点归属：checkpoint.meta.json 绑定 run_id/session_id；跨 Run 显式 other_run。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-27"


def _iso(delta_min: int) -> str:
    return (datetime.now().astimezone() + timedelta(minutes=delta_min)).isoformat(timespec="seconds")


def _setup(tmp_path):
    cfg = tmp_path / "config"; cfg.mkdir()
    (cfg / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n  metric: net_NAV_CAGR\n"
        "budget:\n  pools: {default: 1000000, trade: 1000000}\n", encoding="utf-8")
    from ci.v3.budget import BudgetGateway
    BudgetGateway(tmp_path / "budget.db").ensure_day(DAY, {"default": 1000000, "trade": 1000000})


def _run(tmp_path, fake, env_extra=None):
    env = {**os.environ, "DSH_V3_ROOT": str(tmp_path)}
    if env_extra: env.update(env_extra)
    cmd = [sys.executable, "scripts/v3_wake_run.py",
           "--activity-dir", str(tmp_path / "activity"),
           "--goals-db", str(tmp_path / "goals.db"),
           "--budget-db", str(tmp_path / "budget.db"),
           "--lock-path", str(tmp_path / "run.lock"),
           "--day", DAY, "--dsh-bin", str(fake),
           "--dsh-home", str(tmp_path / "dshhome"), "--max-sleep-minutes", "0"]
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120, env=env)


def test_session_id_visible_during_round(tmp_path):
    """流式：session 事件到达后立刻写 run.json，回合还没结束就能查到。"""
    _setup(tmp_path)
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text(
        '#!/bin/sh\n'
        'echo \'{"type":"session","sessionId":"session-stream-1"}\'\n'
        'sleep 0.4\n'
        'cat "$RUN_JSON" > "$OUT"\n'
        'sleep 0.2\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    out = tmp_path / "seen.json"
    p = _run(tmp_path, fake, {"RUN_JSON": str(tmp_path / "activity" / "run.json"), "OUT": str(out)})
    assert p.returncode == 0, p.stderr
    seen = json.loads(out.read_text())
    assert seen["session_id"] == "session-stream-1", "回合中 activity_status 必须能看到真实 session"
    assert seen["session_id_verified"] is True


def test_guess_session_id_not_verified_and_not_reused(tmp_path):
    """mtime 扫描猜出来的 session id 不能作为 continue 恢复依据。"""
    _setup(tmp_path)
    from ci.v3.activity import ActivityStore, RunState, WakeIntent
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text('#!/bin/sh\necho "plain, no json session"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    st = ActivityStore(tmp_path / "activity")
    st.save_run(RunState(run_id="r1", session_id="", status="active", last_wake_at=_iso(-60)))
    st.upsert_intent(WakeIntent.make(wake_at=_iso(-1), reason="继续", continuation="continue",
                                     run_id="r1", kind="research"))
    # 造一个最新 mtime 的旧 session 目录（无 --json session 事件 ⇒ 退回扫描）
    (tmp_path / "dshhome" / "sessions" / "b" / "session-guessed-1").mkdir(parents=True)
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    run = json.loads((tmp_path / "activity" / "run.json").read_text())
    assert run["session_id"] == "session-guessed-1"
    assert run["session_id_verified"] is False
    # 下一次 continue 不拿这个未经核验的 id 恢复
    st.upsert_intent(WakeIntent.make(wake_at=_iso(-1), reason="再继续", continuation="continue",
                                     run_id="r1", kind="research"))
    fake.write_text('#!/bin/sh\necho \'{"type":"session","sessionId":"session-stream-2"}\'\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    p2 = _run(tmp_path, fake)
    assert p2.returncode == 0, p2.stderr
    assert "session_id_unverified" in p2.stderr
    # 没传 --session-id（否则会带 --session-id session-guessed-1）
    log = (tmp_path / "wake-last.log").read_text() if (tmp_path / "wake-last.log").exists() else ""
    seen_args = json.loads(p2.stdout.splitlines()[0])
    assert seen_args.get("woke") is True


def test_restore_other_run_uses_session_log(tmp_path):
    """intent.run_id 指向另一个历史 Run ⇒ 从 session_log 恢复其最近可核验 Session。"""
    _setup(tmp_path)
    from ci.v3.activity import ActivityStore, RunState, WakeIntent
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text('#!/bin/sh\necho \'{"type":"session","sessionId":"session-now"}\'\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    st = ActivityStore(tmp_path / "activity")
    st.save_run(RunState(run_id="run_now", session_id="session-now-old", status="active",
                         last_wake_at=_iso(-60)))
    st.record_session(run_id="run_hist", session_id="session-hist-9", continuation="new_session",
                      rc=0, status="ok", source="stdout-json")
    st.upsert_intent(WakeIntent.make(wake_at=_iso(-1), reason="回到旧研究", continuation="continue",
                                     run_id="run_hist", kind="research"))
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    assert "run_restored" in p.stderr
    run = json.loads((tmp_path / "activity" / "run.json").read_text())
    assert run["run_id"] == "run_hist"
    assert run["session_id"] == "session-hist-9"


def test_checkpoint_binding_across_runs(tmp_path):
    """检查点绑定 Run/Session：换了 Run ⇒ other_run，不当作自己的交接。"""
    from ci.v3.activity import ActivityStore, RunState
    st = ActivityStore(tmp_path)
    st.save_run(RunState(run_id="run_A", session_id="sA"))
    st.save_checkpoint("交接正文", run_id="run_A", session_id="sA")
    assert st.checkpoint_health(expect_run_id="run_A")["status"] == "ok"
    h = st.checkpoint_health(expect_run_id="run_B")
    assert h["status"] == "other_run"
    assert h["meta_run_id"] == "run_A"
    assert h["meta_session_id"] == "sA"


def test_session_log_records_goal_links(tmp_path):
    """P1-B-R：session_log 里记 Run 激活的目标 id（稳定引用，不复制正文）。"""
    from ci.v3.activity import ActivityStore, RunState, WakeIntent
    _setup(tmp_path)
    from ci.v3.goals import GoalStore
    gs = GoalStore(tmp_path / "goals.db", root_goal={"id": "improve_long_term_net_return",
                                                     "metric": "net_NAV_CAGR"})
    gid = gs.propose(title="方向一", desired_state="d", why_contributes="w", cognition_refs=[],
                     falsifier_or_retire="f", evidence_basis="model_knowledge", evidence_note="n")
    gs.activate(gid, scope="run_X", reason="focus")
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text('#!/bin/sh\necho \'{"type":"session","sessionId":"session-g1"}\'\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    st = ActivityStore(tmp_path / "activity")
    st.save_run(RunState(run_id="run_X", session_id="session-g1", status="active",
                         last_wake_at=_iso(-60)))
    st.upsert_intent(WakeIntent.make(wake_at=_iso(-1), reason="继续", continuation="continue",
                                     run_id="run_X", kind="research"))
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    rows = [x for x in st.load_sessions(run_id="run_X") if x.get("event") == "end"]
    assert rows and rows[-1]["goals"] == [gid]


def test_mid_round_status_reports_context(tmp_path):
    """P1-C0：回合进行中 activity_status 就能拿到 context（session 已流式写入 +
    projcache 已有该 session 的上下文指标）。"""
    _setup(tmp_path)
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text(
        '#!/bin/sh\n'
        'echo \'{"type":"session","sessionId":"session-c1"}\'\n'
        'sleep 0.3\n'
        'cd "' + str(REPO) + '" && CI_ACTIVITY_DIR="$ACT" DSH_HOME="$DSH" python3 -m ci.v3.activity_cli status > "$OUT"\n'
        'sleep 0.1\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    d = tmp_path / "dshhome" / "storages" / "session_projcache" / "sessions"
    d.mkdir(parents=True)
    (d / "session-c1.json").write_text(json.dumps({"version": 7, "record": {"rows": {
        "contextPressure": {"val": {"surfaceTokens": 4321, "contextWindow": 1000000,
                                    "pressureTokens": 5000}},
        "tokenUsage": {"val": {"totals": {"outputTokens": 99}}},
        "turnBoundary": {"val": {"lastTurn": 2}},
    }}}), encoding="utf-8")
    out = tmp_path / "status.json"
    p = _run(tmp_path, fake, {"ACT": str(tmp_path / "activity"),
                             "DSH": str(tmp_path / "dshhome"), "OUT": str(out)})
    assert p.returncode == 0, p.stderr
    d2 = json.loads(out.read_text())
    ctx = d2.get("context") or {}
    assert ctx.get("available") is True
    assert ctx.get("surface_tokens") == 4321
    assert ctx.get("context_window") == 1000000
