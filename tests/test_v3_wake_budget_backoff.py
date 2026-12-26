"""预算拒绝后的退避（P0，2026-12-26 生产观察）。

现象（boris 2026-12-26 07:00–09:00，activity_log 24 轮 rc=1）：
每日预算池见底后，同一批未消费事件让调度器每 5 分钟起一轮 DSH，
每轮都被 budget-gate 拒绝（预算拒绝：本次请求未发出）。
⇒ 预算拒绝不丢事件是对的；缺的是"拒绝后冷却"。

锁住：
1. 回合输出含预算拒绝 ⇒ 写 wake_backoff.json；
2. 冷却期内再次调用 ⇒ 不调模型（fake dsh 不被执行），
   且不消费事件（事件保留）；
3. 回合成功后 backoff 清除；
4. 预算池有余额时不受旧 backoff 阻挡（跨日/改额度即解除）。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-27"


def _setup(tmp_path: Path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n  metric: net_NAV_CAGR\n"
        "budget:\n  pools: {default: 1000000, trade: 1000000}\n", encoding="utf-8")
    from ci.v3.budget import BudgetGateway
    BudgetGateway(tmp_path / "budget.db").ensure_day(DAY, {"default": 1000000, "trade": 1000000})
    from ci.v3.activity import ActivityStore
    st = ActivityStore(tmp_path / "activity")
    st.append_event(kind="user_message", text="用户消息", source="feishu")
    fake = tmp_path / "fake_dsh.sh"
    fake.write_text("#!/bin/sh\necho \"$*\" >> \"$FAKE_LOG\"\n"
                    "if [ \"${FAKE_RC:-0}\" = 1 ]; then echo '预算拒绝：本次请求未发出（估算需 5000 token）' >&2; fi\n"
                    "exit ${FAKE_RC:-0}\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return cfg, fake


def _run(tmp_path, fake, monkeypatch, **extra):
    env = {**os.environ, "DSH_V3_ROOT": str(tmp_path),
           "FAKE_LOG": str(tmp_path / "calls.log")}
    env.update({k: str(v) for k, v in extra.pop("env", {}).items()})
    cmd = [sys.executable, "scripts/v3_wake_run.py",
           "--activity-dir", str(tmp_path / "activity"),
           "--goals-db", str(tmp_path / "goals.db"),
           "--budget-db", str(tmp_path / "budget.db"),
           "--lock-path", str(tmp_path / "run.lock"),
           "--day", DAY, "--dsh-bin", str(fake),
           "--dsh-home", str(tmp_path / "dshhome"),
           "--max-sleep-minutes", "0"] + extra.pop("args", [])
    p = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120, env=env)
    return p


def _calls(tmp_path):
    f = tmp_path / "calls.log"
    return len(f.read_text().splitlines()) if f.exists() else 0


def test_budget_denied_sets_backoff_and_skips_next_round(tmp_path, monkeypatch):
    _setup(tmp_path)
    fake = tmp_path / "fake_dsh.sh"
    # 第一轮：预算拒绝，rc=1
    monkeypatch.setenv("FAKE_RC", "1")
    p1 = _run(tmp_path, fake, monkeypatch)
    assert p1.returncode == 1
    bo = json.loads((tmp_path / "activity" / "wake_backoff.json").read_text())
    assert bo["reason"] == "budget_denied"
    n1 = _calls(tmp_path)
    assert n1 >= 1
    # 事件未消费
    from ci.v3.activity import ActivityStore
    assert len(ActivityStore(tmp_path / "activity").pending_events()) == 1
    # 第二轮：仍在冷却期 ⇒ 不调模型（calls 不增加）
    monkeypatch.setenv("FAKE_RC", "0")
    p2 = _run(tmp_path, fake, monkeypatch)
    assert p2.returncode == 0
    assert json.loads(p2.stdout.strip().splitlines()[0])["reason"] == "budget_backoff"
    assert _calls(tmp_path) == n1
    # 事件仍在（未消费）
    assert len(ActivityStore(tmp_path / "activity").pending_events()) == 1


def test_success_clears_backoff(tmp_path, monkeypatch):
    cfg, fake = _setup(tmp_path)
    (tmp_path / "activity" / "wake_backoff.json").write_text(
        json.dumps({"until": "2000-01-01T00:00:00", "reason": "budget_denied"}))
    monkeypatch.setenv("FAKE_RC", "0")
    p = _run(tmp_path, fake, monkeypatch)
    assert p.returncode == 0
    assert not (tmp_path / "activity" / "wake_backoff.json").exists()
    from ci.v3.activity import ActivityStore
    assert len(ActivityStore(tmp_path / "activity").pending_events()) == 0


def test_backoff_is_day_scoped(tmp_path, monkeypatch):
    """冷却记录只对同一天生效：新的一天（新预算池）不再受旧冷却阻挡。"""
    _setup(tmp_path)
    fake = tmp_path / "fake_dsh.sh"
    (tmp_path / "activity").mkdir(exist_ok=True)
    (tmp_path / "activity" / "wake_backoff.json").write_text(
        json.dumps({"until": "2999-01-01T00:00:00", "reason": "budget_denied",
                    "day": "2000-01-01"}))
    monkeypatch.setenv("FAKE_RC", "0")
    p = _run(tmp_path, fake, monkeypatch)
    first = json.loads(p.stdout.strip().splitlines()[0])
    assert first.get("woke") is True
    assert first.get("reason") != "budget_backoff"
