"""唤醒触发源的语义（Alpha 自己发现的三个缺陷，2026-12-13）。

Alpha 在真实回合里报告：

1. **事件从不被消费** ⇒ 同一条消息会让检查器每 5 分钟起一次新 Run，
   直到预算耗尽。
2. **continuation 只从 next_wake.json 读** ⇒ 事件唤醒落回 "end"
   ⇒ 每次事件唤醒都开新 Run / 新 Session，丢上下文。
3. **唤醒成功后无条件清 next_wake.json** ⇒ Alpha 排好的下一次预约被吃掉。

⇒ 这里锁住修正后的行为。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ci.v3.activity import ActivityStore, RunController, WakeIntent  # noqa: E402


def test_events_can_carry_continuation(tmp_path: Path) -> None:
    """事件可以带 continuation（只是参考，不是指令）。"""
    store = ActivityStore(tmp_path)
    rec = store.append_event(kind="user_message", text="hi",
                             continuation="new_session")
    assert rec["continuation"] == "new_session"
    assert store.pending_events()[0]["continuation"] == "new_session"


def test_event_without_continuation_is_accepted(tmp_path: Path) -> None:
    """不带 continuation 的事件也合法（默认空 = 不指定）。"""
    store = ActivityStore(tmp_path)
    rec = store.append_event(kind="user_message", text="hi")
    assert rec["continuation"] == ""


def test_external_event_still_wakes(tmp_path: Path) -> None:
    """事件仍然能唤醒（这是入口）。"""
    store = ActivityStore(tmp_path)
    store.append_event(kind="user_message", text="hi")
    d = RunController(store).decide()
    assert d["start"] is True
    assert d["reason"] == "external_event"


def test_consume_events_clears_pending(tmp_path: Path) -> None:
    """消费后事件不再触发唤醒（缺陷①的正解）。"""
    store = ActivityStore(tmp_path)
    store.append_event(kind="user_message", text="hi")
    pending = store.pending_events()
    assert len(pending) == 1
    store.consume_events([pending[0]["id"]])
    assert store.pending_events() == []


def test_intent_and_event_coexist(tmp_path: Path) -> None:
    """意图和事件可以并存——事件唤醒**不消费**意图（缺陷③）。

    ⇒ Alpha 排好的"周一 16:30"不会被一次聊天吃掉。
    """
    store = ActivityStore(tmp_path)
    store.save_wake(WakeIntent.make(delay_seconds=3600, reason="周一"))
    store.append_event(kind="user_message", text="聊两句")
    # 事件在 ⇒ 立刻醒
    d = RunController(store).decide()
    assert d["reason"] == "external_event"
    # 消费事件后，意图还在（预约没被吃掉）
    store.consume_events([store.pending_events()[0]["id"]])
    assert store.load_wake() is not None


def test_same_second_messages_are_distinguished(tmp_path: Path) -> None:
    """⚠️ 同一秒内的多条消息**不能**一起被消费（2026-12-13 审阅指出）。

    之前用秒级时间戳做标识 ⇒ 同秒多消息会一起标记消费，
    其中一条可能根本没被模型看到。
    """
    store = ActivityStore(tmp_path)
    a = store.append_event(kind="user_message", text="first")
    b = store.append_event(kind="user_message", text="second")
    assert a["id"] != b["id"]
    store.consume_events([a["id"]])
    left = store.pending_events()
    assert len(left) == 1
    assert left[0]["text"] == "second"
