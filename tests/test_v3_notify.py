"""投递器测试：不重复发、失败重试到 dead、拒绝空收件人、消息自带三要素。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.notify import _compose, send_pending
from ci.v3.outbox import Outbox


@pytest.fixture()
def mb(tmp_path: Path) -> Outbox:
    return Outbox(tmp_path / "mb.db")


def test_sends_and_marks_sent(mb: Outbox) -> None:
    mb.enqueue(kind="research", body="发现 159915 承接反转", dedup_key="k1",
               why_now="目标已推进到验证阶段", task_id="tk_1", goal_id="gl_1")
    sent: list[tuple[str, str]] = []
    rep = send_pending(mb, chat_id="oc_x", api=lambda c, t: (sent.append((c, t)), "om_1")[1])
    assert rep.sent == 1 and rep.failed == 0
    assert sent[0][0] == "oc_x"
    assert "研究结果" in sent[0][1] and "为什么现在" in sent[0][1]
    assert mb.stats()["outbox"]["sent"] == 1
    # 再发一次不会重复
    rep2 = send_pending(mb, chat_id="oc_x", api=lambda c, t: "om_2")
    assert rep2.sent == 0


def test_urgent_first(mb: Outbox) -> None:
    mb.enqueue(kind="report", body="普通", dedup_key="a", now=__import__("datetime").datetime(2026, 12, 8, 9))
    mb.enqueue(kind="anomaly", body="预算异常消耗", dedup_key="b", urgency="urgent",
               now=__import__("datetime").datetime(2026, 12, 8, 9))
    order = []
    send_pending(mb, chat_id="oc_x", limit=1, api=lambda c, t: (order.append(t), "om")[1])
    assert "异常" in order[0]


def test_failure_retries_then_dead(mb: Outbox) -> None:
    mb.enqueue(kind="report", body="x", dedup_key="k")
    def boom(chat: str, text: str) -> str:
        raise RuntimeError("feishu 500")
    for _ in range(3):
        rep = send_pending(mb, chat_id="oc_x", api=boom)
    assert mb.stats()["outbox"]["dead"] == 1
    assert rep.dead == 1


def test_requires_chat_id(mb: Outbox) -> None:
    mb.enqueue(kind="report", body="x", dedup_key="k")
    with pytest.raises(ValueError):
        send_pending(mb, chat_id="", api=lambda c, t: "om")


def test_compose_has_three_parts() -> None:
    text = _compose({"kind": "resource_request", "body": "需要一份付费数据",
                     "why_now": "三个免费源都不可用", "task_id": "tk_9", "goal_id": "gl_9"})
    assert "资源申请" in text and "为什么现在" in text and "任务 tk_9" in text


def test_digest_messages_eventually_sent(mb: Outbox) -> None:
    """超每日上限进 digest 的消息**最终要发出去**。

    ⚠️ **2026-12-13 Alpha 自己发现的缺陷**（并被用户审阅确认）：
    之前这个测试断言"digest 不走 pending 通道"⇒
    投递器只取 pending/retry ⇒ **digest 永久滞留**。
    实测 10 条回复（含恒科分析、12-11 判断）全部没发出去。

    ⇒ 正确语义：digest = "不立刻发，等额度"⇒ **择机发**。
    """
    from datetime import datetime
    for i in range(3):
        oid = mb.enqueue(kind="report", body=f"n{i}", dedup_key=f"k{i}",
                         now=datetime(2026, 12, 8, 9))["id"]
        mb.mark_sent(oid, f"m{i}", now=datetime(2026, 12, 8, 9))
    mb.enqueue(kind="report", body="第四条", dedup_key="k9", now=datetime(2026, 12, 8, 9))
    # 它在 digest 状态，但**投递器必须能捞到它**
    assert any(r["status"] == "digest" for r in mb.pending(limit=10))
    rep = send_pending(mb, chat_id="oc_x", api=lambda c, t: "om")
    assert rep.sent >= 1, "digest 的消息不该永久滞留"


def test_urgent_bypasses_daily_limit(mb: Outbox) -> None:
    """urgent 不受每日上限限制。"""
    from datetime import datetime
    for i in range(3):
        oid = mb.enqueue(kind="report", body=f"n{i}", dedup_key=f"k{i}",
                         now=datetime(2026, 12, 8, 9))["id"]
        mb.mark_sent(oid, f"m{i}", now=datetime(2026, 12, 8, 9))
    r = mb.enqueue(kind="anomaly", body="急事", dedup_key="urgent-1",
                   urgency="urgent", now=datetime(2026, 12, 8, 9))
    assert r["status"] == "pending", "urgent 不该进 digest"