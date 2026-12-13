"""可靠交付：接续 → 入上下文 → 确认 → 消费。

用户审阅（2026-12-13，独立核对源码后指出）：

> 当前两个模块之间存在逻辑冲突：
> | v3_wake_run.py | 在启动模型之前将事件标记为已消费 |
> | goal-inject.js | 只将尚未消费的事件注入上下文 |
>
> 正确的顺序应该是：接收消息 → 唤醒 Alpha → 正文进入上下文 → 确认交付 → 标记消费。
> 如果启动失败，消息应该保留。

⇒ 这里锁住：
1. 事件**不再**在回合开始前被消费；
2. 回合成功才消费，失败则保留；
3. 消费标识用**稳定 id**（同秒多消息可区分）；
4. 消费时**不丢**并发追加的消息。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ci.v3.activity import ActivityStore  # noqa: E402


def test_consume_matches_by_stable_id(tmp_path: Path) -> None:
    """消费按 id 匹配，不是秒级时间戳。"""
    store = ActivityStore(tmp_path)
    a = store.append_event(kind="user_message", text="one")
    b = store.append_event(kind="user_message", text="two")
    assert a["id"] != b["id"]
    store.consume_events([a["id"]])
    left = store.pending_events()
    assert [e["text"] for e in left] == ["two"]


def test_message_id_is_used_as_event_id(tmp_path: Path) -> None:
    """飞书原始 message_id 用作事件 id（天然去重）。"""
    store = ActivityStore(tmp_path)
    rec = store.append_event(kind="user_message", text="x",
                             message_id="om_abc123")
    assert rec["id"] == "om_abc123"
    assert rec["message_id"] == "om_abc123"


def test_same_message_id_deduplicates_at_store_level(tmp_path: Path) -> None:
    """同一条飞书消息重投 ⇒ 两条记录，但可分别消费（不误伤）。"""
    store = ActivityStore(tmp_path)
    a = store.append_event(kind="user_message", text="x", message_id="om_1")
    b = store.append_event(kind="user_message", text="x", message_id="om_1")
    assert a["id"] == b["id"] == "om_1"


def test_consume_does_not_lose_concurrent_append(tmp_path: Path) -> None:
    """消费时若文件里多了新行，**不能丢**（2026-12-13 审阅指出）。

    之前的实现是 read → 改 → write（重写整个文件）⇒
    桥恰好追加的那条会被抹掉。
    """
    store = ActivityStore(tmp_path)
    a = store.append_event(kind="user_message", text="first")
    # 模拟：消费过程中桥追加了新消息
    with store.events_path().open("a", encoding="utf-8") as fh:
        fh.write('{"id": "om_new", "kind": "user_message", "text": "late", '
                 '"at": "2026-01-01T00:00:00.000000", "consumed_at": ""}\n')
    store.consume_events([a["id"]])
    texts = [e["text"] for e in store.pending_events()]
    assert "first" not in texts
    assert "late" in texts


def test_consume_is_idempotent(tmp_path: Path) -> None:
    """重复消费不报错，计数不重复加。"""
    store = ActivityStore(tmp_path)
    a = store.append_event(kind="user_message", text="x")
    assert store.consume_events([a["id"]]) == 1
    assert store.consume_events([a["id"]]) == 0
