"""外部激活事件（用户消息 → Alpha 的认知活动）。

用户 2026-12-13：
> 用户发来的消息可以是一种外部激活事件，但不能破坏正在进行的自主活动。
> 特别注意，之前 Alpha 设置的唤醒理由只是下一次认知活动的参考，
> 不是不可改变的任务指令。

⇒ 事件是**激活**，不是**指令**；
⇒ 事件让 Alpha **起一次新的活动**，但不打断**进行中**的活动
   （那由 Runtime 的运行锁保证）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci.v3.activity import ActivityStore, RunController, WakeIntent  # noqa: E402


def test_external_event_triggers_wake(tmp_path: Path) -> None:
    """有未消费事件 ⇒ 启动（reason=external_event）。"""
    store = ActivityStore(tmp_path)
    store.append_event(kind="user_message", text="讨论一下资金机制",
                       source="feishu")
    d = RunController(store).decide()
    assert d["start"] is True
    assert d["reason"] == "external_event"
    assert len(d["events"]) == 1


def test_event_is_activation_not_instruction(tmp_path: Path) -> None:
    """事件**不带**"该做什么"——它只是"值得再看一眼"。"""
    store = ActivityStore(tmp_path)
    store.append_event(kind="user_message", text="随便聊聊", source="feishu")
    d = RunController(store).decide()
    # 决策里不该出现任何"任务"字段
    assert "task" not in d
    assert "instruction" not in d
    # 事件内容原样保留（Alpha 自己决定怎么用）
    assert d["events"][0]["text"] == "随便聊聊"


def test_consumed_event_does_not_wake_again(tmp_path: Path) -> None:
    """消费掉的事件不再触发唤醒（不会反复叫醒 Alpha）。"""
    store = ActivityStore(tmp_path)
    store.append_event(kind="user_message", text="t", source="feishu")
    pending = store.pending_events()
    assert len(pending) == 1
    # ⚠️ 用**稳定 id**（不是秒级时间戳）——
    #    同一秒内的多条消息不能一起被消费。
    store.consume_events([pending[0]["id"]])
    assert store.pending_events() == []


def test_explicit_sleep_wins_over_external_event(tmp_path: Path) -> None:
    """⚠️ **Alpha 明确安排的休眠优先于外部事件**？

    这是一个语义选择：外部事件要不要能叫醒 Alpha 安排的休眠？
    当前实现：**能**（外部事件是更高优先级的外部输入），
    但事件本身不打断**进行中**的活动。
    """
    store = ActivityStore(tmp_path)
    store.save_wake(WakeIntent.make(delay_seconds=3600, reason="睡觉"))
    store.append_event(kind="user_message", text="醒醒", source="feishu")
    d = RunController(store).decide()
    assert d["start"] is True
    assert d["reason"] == "external_event"
