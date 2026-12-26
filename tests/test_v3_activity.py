"""Alpha 活动状态（`ci/v3/activity.py`）的契约测试。

用户 2026-12-12 的划分：

| 状态 | 控制主体 |
|---|---|
| 根目标、交易规则 | 用户 |
| 资源额度、权限范围 | 用户 |
| 派生目标体系 | Alpha |
| 下一次活动时间及条件 | Alpha |
| 工作状态、交接内容 | Alpha |
| 实际启动进程、运行锁、资源检查 | Runtime |

⇒ 唤醒意图是 **Alpha 自己的**，
   **不经过**账本服务（那层只管权威状态）。
   Runtime 只**读**它并执行，不审批。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ci.v3.activity import (
    ActivityStore,
    RunController,
    RunState,
    WakeIntent,
)


@pytest.fixture
def store(tmp_path: Path) -> ActivityStore:
    return ActivityStore(tmp_path / "alpha-work")

def test_wake_intent_relative_delay() -> None:
    """相对延迟：比绝对时间好用（Alpha 说"过一会儿"）。"""
    from datetime import datetime
    from ci.v3.activity import WakeIntent

    before = datetime.now().astimezone()
    intent = WakeIntent.make(delay_seconds=3600, reason="等新数据")
    assert intent.wake_at
    assert intent.due() is False
    assert intent.continuation == "continue"


def test_wake_intent_due_when_time_passes() -> None:
    """到了时间就该 due。"""
    from datetime import datetime, timedelta
    from ci.v3.activity import WakeIntent

    intent = WakeIntent.make(delay_seconds=-10)
    assert intent.due() is True


def test_no_wake_at_means_never_due() -> None:
    """没有唤醒意图 = 永不唤醒（由保底机制兜底）。"""
    from ci.v3.activity import WakeIntent

    assert WakeIntent.make(reason="x").due() is False


def test_run_state_roundtrip(tmp_path) -> None:
    store = ActivityStore(tmp_path)
    st = RunState(run_id="run_001", status="active", session_id="s1")
    store.save_run(st)
    back = store.load_run()
    assert back is not None
    assert back.run_id == st.run_id
    assert back.session_id == st.session_id

def test_checkpoint_roundtrip(tmp_path) -> None:
    store = ActivityStore(tmp_path)
    store.save_checkpoint("# 交接\n未完成：检验 A/B\n")
    assert "未完成" in store.load_checkpoint()

def test_wake_intent_roundtrip(tmp_path) -> None:
    store = ActivityStore(tmp_path)
    intent = WakeIntent.make(delay_seconds=60, reason="等数据")
    store.save_wake(intent)
    back = store.load_wake()
    assert back is not None
    assert back.reason == "等数据"
    assert back.due() is False

def test_clear_wake(tmp_path) -> None:
    store = ActivityStore(tmp_path)
    store.save_wake(WakeIntent.make(delay_seconds=60))
    store.clear_wake()
    assert store.load_wake() is None


def test_lifecycle_states_are_distinct() -> None:
    st = RunState(run_id="r1", status="active")
    for s in ("sleeping", "handoff", "done", "failed"):
        st.status = s
        assert st.status == s


def test_due_intent_starts(tmp_path) -> None:
    """有到期意图 ⇒ 启动（**不审批**时间与理由）。"""
    store = ActivityStore(tmp_path)
    ctl = RunController(store)
    store.save_wake(WakeIntent.make(reason="等数据", delay_seconds=-1))
    d = ctl.decide()
    assert d["start"] is True
    assert d["reason"] == "wake_intent_due"


def test_not_due_intent_does_not_start(tmp_path) -> None:
    """有意图但没到期 ⇒ **不启动**（别打扰 Alpha 安排的休眠）。"""
    store = ActivityStore(tmp_path)
    store.save_wake(WakeIntent.make(
        delay_seconds=3600, reason="等交易日数据", continuation="new_session"))
    d = RunController(store).decide()
    assert d["start"] is False
    assert d["reason"] == "wake_intent_not_due"


def test_no_intent_starts_normally(tmp_path) -> None:
    """没意图 ⇒ **照常启动**（Alpha 没说���等，那就别拦它）。

    ⚠️ `fallback_minutes` 限制的是「没意图时多久起一次」，
    **不是**「要不要起」——这两件事搞反了会让 Alpha 永久失活。
    """
    d = RunController(ActivityStore(tmp_path)).decide()
    assert d["start"] is True
    assert d["reason"] == "no_intent"


def test_cli_sleep_and_status(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CI_ACTIVITY_DIR", str(tmp_path))
    from ci.v3.activity_cli import main
    rc = main(["sleep", "--delay-seconds", "60", "--reason", "等数据"])
    assert rc == 0
    # R3（2026-12-26）：预约改为多意图列表 wake_intents.json（不再覆盖写 next_wake.json）。
    store = ActivityStore(tmp_path)
    intents = store.load_intents()
    assert len(intents) == 1
    assert intents[0].reason == "等数据"
    assert intents[0].kind == "research"


def test_cli_sleep_does_not_overwrite_other_intents(tmp_path, monkeypatch) -> None:
    """独立预约：routine 与研究预约互不覆盖（R3 多意图）。"""
    monkeypatch.setenv("CI_ACTIVITY_DIR", str(tmp_path))
    from ci.v3.activity_cli import main
    assert main(["sleep", "--delay-seconds", "60", "--reason", "收盘卡"]) == 0
    first = ActivityStore(tmp_path).load_intents()[0]
    assert main(["sleep", "--delay-seconds", "120", "--reason", "研究",
                 "--kind", "research"]) == 0
    rows = ActivityStore(tmp_path).load_intents()
    assert len(rows) == 2
    assert {r.reason for r in rows} == {"收盘卡", "研究"}
    # 按 intent_id 更新同一预约，不新建
    assert main(["sleep", "--delay-seconds", "300", "--reason", "收盘卡2",
                 "--id", first.intent_id]) == 0
    rows = ActivityStore(tmp_path).load_intents()
    assert len(rows) == 2
    assert next(r for r in rows if r.intent_id == first.intent_id).reason == "收盘卡2"

