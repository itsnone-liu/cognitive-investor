"""P1-B：Run/Session 最小会话网络与检查点健康（方案 §5.2/§5.5）。

- Session 历史 append-only，字段：session_id/run_id/previous_session/continuation/status/rc；
- 同一 Run 换 Session ⇒ previous_session 指向上一个 Session（continues_from 语义）；
- 新 Run（continuation=end）⇒ 不连旧 Session；
- 记录不复制 transcript 正文（只有元数据）；
- checkpoint-health：missing/empty/changed/ok 显式可识别（E10 不伪造进度）。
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
FAKE = (
    '#!/bin/sh\n'
    'echo \'{"type":"session","sessionId":"session-new-2"}\'\n'
    'exit ${FAKE_RC:-0}\n'
)


def _iso(delta_min: int) -> str:
    return (datetime.now().astimezone() + timedelta(minutes=delta_min)).isoformat(timespec="seconds")


def test_activity_store_session_log_basic(tmp_path):
    from ci.v3.activity import ActivityStore
    st = ActivityStore(tmp_path)
    st.record_session(run_id="r1", session_id="s1", status="ok", rc=0, source="stdout-json")
    st.record_session(run_id="r1", session_id="s2", previous_session="s1",
                      continuation="new_session", status="ok", rc=0)
    rows = st.load_sessions(run_id="r1")
    assert [r["session_id"] for r in rows] == ["s1", "s2"]
    assert rows[1]["previous_session"] == "s1"
    assert all("transcript" not in json.dumps(r, ensure_ascii=False) for r in rows)


def test_session_log_skips_bad_lines(tmp_path):
    from ci.v3.activity import ActivityStore
    st = ActivityStore(tmp_path)
    (tmp_path / "session_log.jsonl").write_text('{"session_id":"s1"}\nnot-json\n{"session_id":"s2"}\n', encoding="utf-8")
    assert [r["session_id"] for r in st.load_sessions()] == ["s1", "s2"]


def test_checkpoint_health_states(tmp_path):
    from ci.v3.activity import ActivityStore
    st = ActivityStore(tmp_path)
    assert st.checkpoint_health()["status"] == "missing"
    (tmp_path / "checkpoint.md").write_text("  \n", encoding="utf-8")
    assert st.checkpoint_health()["status"] == "empty"
    st.save_checkpoint("## 交接\n- 下一步：x\n")
    assert st.checkpoint_health()["status"] == "ok"
    # 外部改了文件 ⇒ 显式 changed（不假装还是元数据当时那份）
    (tmp_path / "checkpoint.md").write_text("被外部覆盖", encoding="utf-8")
    h = st.checkpoint_health()
    assert h["status"] == "changed" and h["chars"] > 0


def test_cli_sessions_and_checkpoint_check(tmp_path, monkeypatch):
    monkeypatch.setenv("CI_ACTIVITY_DIR", str(tmp_path))
    from ci.v3.activity_cli import main
    assert main(["sessions"]) == 0
    assert main(["checkpoint-check"]) == 0


def _run(tmp_path, fake):
    cfg = tmp_path / "config"; cfg.mkdir()
    (cfg / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n  metric: net_NAV_CAGR\n"
        "budget:\n  pools: {default: 1000000, trade: 1000000}\n", encoding="utf-8")
    from ci.v3.budget import BudgetGateway
    BudgetGateway(tmp_path / "budget.db").ensure_day(DAY, {"default": 1000000, "trade": 1000000})
    env = {**os.environ, "DSH_V3_ROOT": str(tmp_path)}
    cmd = [sys.executable, "scripts/v3_wake_run.py",
           "--activity-dir", str(tmp_path / "activity"),
           "--goals-db", str(tmp_path / "goals.db"),
           "--budget-db", str(tmp_path / "budget.db"),
           "--lock-path", str(tmp_path / "run.lock"),
           "--day", DAY, "--dsh-bin", str(fake),
           "--dsh-home", str(tmp_path / "dshhome"), "--max-sleep-minutes", "0"]
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120, env=env)


def test_wake_run_appends_session_log_with_previous_session(tmp_path):
    from ci.v3.activity import ActivityStore, RunState, WakeIntent
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    st = ActivityStore(tmp_path / "activity")
    st.save_run(RunState(run_id="run_X", session_id="session-old-1", status="active",
                         last_wake_at=_iso(-60)))
    st.upsert_intent(WakeIntent.make(wake_at=_iso(-1), reason="换会话",
                                     continuation="new_session", run_id="run_X", kind="research"))
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    rows = [x for x in st.load_sessions(run_id="run_X") if x.get("event") == "end"]
    assert len(rows) == 1
    r = rows[0]
    assert r["session_id"] == "session-new-2"
    assert r["previous_session"] == "session-old-1"   # 同一 Run 换会话 ⇒ 连上
    assert r["continuation"] == "new_session"
    assert r["source"] == "stdout-json"


def test_wake_run_new_run_does_not_link_old_session(tmp_path):
    """continuation=end ⇒ 新 Run，previous_session 不回指旧 Session。"""
    from ci.v3.activity import ActivityStore, RunState, WakeIntent
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    st = ActivityStore(tmp_path / "activity")
    st.save_run(RunState(run_id="run_old", session_id="session-old-1", status="active",
                         last_wake_at=_iso(-60)))
    st.upsert_intent(WakeIntent.make(wake_at=_iso(-1), reason="结束",
                                     continuation="end", kind="research"))
    p = _run(tmp_path, fake)
    assert p.returncode == 0, p.stderr
    rows = [x for x in st.load_sessions() if x.get("event") == "end"]
    assert len(rows) == 1
    assert rows[0]["previous_session"] == ""
    assert rows[0]["run_id"] != "run_old"


def test_status_reads_context_from_projcache(tmp_path, monkeypatch):
    """P1-C 状态感知：activity status 从 DSH projcache 读上下文/token（读不到不猜）。"""
    import json as _json
    from ci.v3.activity import ActivityStore, RunState
    monkeypatch.setenv("CI_ACTIVITY_DIR", str(tmp_path))
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    st = ActivityStore(tmp_path)
    st.save_run(RunState(run_id="r1", session_id="session-x"))
    d = tmp_path / "storages" / "session_projcache" / "sessions"
    d.mkdir(parents=True)
    (d / "session-x.json").write_text(_json.dumps({"version": 7, "record": {"rows": {
        "contextPressure": {"val": {"surfaceTokens": 1234, "contextWindow": 1000000, "pressureTokens": 1500}},
        "tokenUsage": {"val": {"totals": {"outputTokens": 10}}},
        "turnBoundary": {"val": {"lastTurn": 5}},
    }}}), encoding="utf-8")
    from ci.v3.activity_cli import _context_from_projcache
    ctx = _context_from_projcache("session-x")
    assert ctx["available"] is True
    assert ctx["surface_tokens"] == 1234 and ctx["context_window"] == 1000000
    # 没有该 session 的缓存 ⇒ available False（不编造）
    assert _context_from_projcache("session-unknown")["available"] is False


def test_context_fallback_from_session_log_when_projcache_missing(tmp_path, monkeypatch):
    """P1-C 修正：回合初 projcache 还没写 ⇒ 从 DSH 会话日志最近一步 usage 估算。
    surface_tokens = inputTokens + cacheReadTokens（DSH 的 inputTokens 只算未缓存部分）。
    """
    import json as _json
    try:
        import zstandard  # noqa: F401
    except Exception:
        import pytest
        pytest.skip("zstandard unavailable")
    import zstandard as zstd
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    d = tmp_path / "sessions" / "--x--" / "session-log-1"
    d.mkdir(parents=True)
    lines = [
        _json.dumps({"type": "request/context", "data": {"contextWindow": 128000}}),
        _json.dumps({"type": "assistant/message", "data": {"turn": 1, "usage": {
            "inputTokens": 3734, "cacheReadTokens": 6144, "outputTokens": 1162}}}),
        _json.dumps({"type": "assistant/message", "data": {"turn": 1, "usage": {
            "inputTokens": 584, "cacheReadTokens": 10752, "outputTokens": 23}}}),
    ]
    with open(d / "session.v4.jsonl.zstd", "wb") as fh:
        fh.write(zstd.ZstdCompressor().compress(("\n".join(lines) + "\n").encode("utf-8")))
    from ci.v3.activity_cli import _context_from_projcache
    ctx = _context_from_projcache("session-log-1")
    assert ctx["available"] is True
    assert ctx["surface_tokens"] == 584 + 10752
    assert ctx["context_window"] == 128000
    assert ctx["source"] == "session_log"
    # 两个来源都没有 ⇒ 仍然 available False（不编造）
    assert _context_from_projcache("session-none")["available"] is False
