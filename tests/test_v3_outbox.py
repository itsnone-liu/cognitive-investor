"""outbox/inbox 行为测试：去重、频率、重试、入站去重。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ci.v3.outbox import Outbox

DAY0 = datetime(2026, 12, 8, 9, 0, 0)


@pytest.fixture()
def ob(tmp_path: Path) -> Outbox:
    return Outbox(tmp_path / "mb.db")


def test_dedup_within_window(ob: Outbox) -> None:
    a = ob.enqueue(kind="finding", body="发现 159915 承接异常", dedup_key="etf-abs-1", now=DAY0)
    b = ob.enqueue(kind="finding", body="发现 159915 承接异常", dedup_key="etf-abs-1",
                   now=DAY0 + timedelta(days=1))
    assert a["duplicate"] is False and b["duplicate"] is True
    assert a["id"] == b["id"]

    # 超过 7 天可以再发
    c = ob.enqueue(kind="finding", body="复现", dedup_key="etf-abs-1",
                   now=DAY0 + timedelta(days=8))
    assert c["duplicate"] is False and c["id"] != a["id"]


def test_daily_limit_goes_to_digest_not_dropped(ob: Outbox) -> None:
    for i in range(3):
        oid = ob.enqueue(kind="research", body=f"n{i}", dedup_key=f"k{i}", now=DAY0)["id"]
        ob.mark_sent(oid, f"m{i}", now=DAY0)
    out = ob.enqueue(kind="research", body="第四条", dedup_key="k9", now=DAY0)
    assert out["queued_for_digest"] is True
    assert out["status"] == "digest"          # 不丢、不催，进摘要
    assert ob.stats()["outbox"]["digest"] == 1


def test_urgent_bypasses_daily_limit(ob: Outbox) -> None:
    for i in range(5):
        oid = ob.enqueue(kind="research", body=f"n{i}", dedup_key=f"k{i}", now=DAY0)["id"]
        ob.mark_sent(oid, f"m{i}", now=DAY0)
    out = ob.enqueue(kind="anomaly", body="预算被异常消耗", dedup_key="urgent-1",
                     urgency="urgent", now=DAY0)
    assert out["status"] == "pending" and out["queued_for_digest"] is False


def test_retry_then_dead(ob: Outbox) -> None:
    oid = ob.enqueue(kind="report", body="x", dedup_key="r1", now=DAY0)["id"]
    assert ob.mark_failed(oid, "timeout") == "retry"
    assert ob.mark_failed(oid, "timeout") == "retry"
    assert ob.mark_failed(oid, "timeout") == "dead"
    assert ob.stats()["outbox"]["dead"] == 1


def test_inbound_dedup_and_consume(ob: Outbox) -> None:
    i1 = ob.receive(chat_id="oc_x", text="同意", message_id="om_1", now=DAY0)
    i2 = ob.receive(chat_id="oc_x", text="同意", message_id="om_1", now=DAY0)
    assert i1 == i2                            # 飞书重试不产生两条
    assert len(ob.unread()) == 1
    ob.consume(i1, linked_task_id="task-7", now=DAY0)
    assert ob.unread() == []


def test_pending_orders_urgent_first(ob: Outbox) -> None:
    ob.enqueue(kind="research", body="普通", dedup_key="a", now=DAY0)
    ob.enqueue(kind="anomaly", body="紧急", dedup_key="b", urgency="urgent", now=DAY0)
    first = ob.pending()[0]
    assert first["urgency"] == "urgent"