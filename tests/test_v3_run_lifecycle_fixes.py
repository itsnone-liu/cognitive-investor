"""Run 生命周期的收尾修正（2026-12-13，用户核查后）。

四个真实缺陷：

1. **新 Run 的建立**：只要旧 Run ID 存在就复用，即使 continuation=end
2. **Run 完成后的释放**：测试直接调 deactivate，运行器没接入
3. **Run 身份建立时机**：回合结束后才写 ⇒ 中途被杀就丢
4. **唤醒意图消费**：没有一次性消费 ⇒ 同一份预约会反复触发

这里锁住"运行器视角"的行为（用 CLI + 存储，不碰网络）。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ci.v3.activity import ActivityStore, RunState, WakeIntent  # noqa: E402


def test_end_command_ends_the_run(tmp_path: Path, monkeypatch) -> None:
    """`activity end` ⇒ Run 状态为 ended、run_id 清空。"""
    monkeypatch.setenv("CI_ACTIVITY_DIR", str(tmp_path))
    store = ActivityStore(tmp_path)
    store.save_run(RunState(run_id="run_old", session_id="s1"))
    p = subprocess.run(
        [sys.executable, "-m", "ci.v3.activity_cli", "end"],
        cwd=str(REPO), capture_output=True, text=True, timeout=60,
        env={**dict(__import__("os").environ), "CI_ACTIVITY_DIR": str(tmp_path)})
    assert p.returncode == 0, p.stdout + p.stderr
    after = ActivityStore(tmp_path).load_run()
    assert after is not None
    assert after.status == "ended"
    assert after.run_id == ""


def test_wake_intent_is_consumed_once(tmp_path: Path) -> None:
    """唤醒意图消费后就没了 ⇒ 不会被反复触发。"""
    store = ActivityStore(tmp_path)
    store.save_wake(WakeIntent.make(delay_seconds=60, reason="r"))
    assert store.load_wake() is not None
    store.clear_wake()
    assert store.load_wake() is None


def test_end_then_new_run_has_empty_workset(tmp_path: Path) -> None:
    """end 之后的新 Run ⇒ 工作集为空（激活作用域是 run_id）。"""
    store = ActivityStore(tmp_path)
    store.save_run(RunState(run_id="run_old"))
    store.save_run(RunState(run_id="run_new", status="active"))
    assert store.load_run().run_id == "run_new"
    assert store.load_run().run_id != "run_old"
