"""尾盘通道（order_type=close）与 T+1 硬约束的规则测试（不联网、不起模型）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.broker.paper import Broker, OrderRequest
from ci.config import BrokerConfig


@pytest.fixture()
def broker(tmp_path: Path) -> Broker:
    b = Broker(tmp_path / "t.db", BrokerConfig(initial_cash=1_000_000.0))
    b.create_account("a", "test")
    return b


def bars(open_px: float, close_px: float | None = None, prev_close: float | None = None):
    close_px = open_px if close_px is None else close_px

    def get_bar(code, day):
        if code == "MISSING":
            return None
        return {"open": open_px, "close": close_px, "high": max(open_px, close_px),
                "low": min(open_px, close_px)}

    def get_prev_close(code, day):
        return prev_close

    return get_bar, get_prev_close


DAY = "2026-12-02"


# ---------------- 提交窗口 ----------------

def test_close_order_inside_window_accepted(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00")
    assert res["ok"], res
    assert res["status"] == "pending"


def test_close_order_before_window_rejected(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T13:30:00")
    assert not res["ok"]
    assert "14:45" in res["reject_reason"]


def test_close_order_after_cutoff_rejected(broker: Broker) -> None:
    """14:57 起进入收盘集合竞价，系统不再接受当日单。"""
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:57:00")
    assert not res["ok"]
    assert "14:56" in res["reject_reason"] or "14:45" in res["reject_reason"]


def test_close_order_must_be_same_day(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("510300", "buy", 100, "2026-12-03", order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00")
    assert not res["ok"]
    assert "只能作用于当日" in res["reject_reason"]


def test_open_order_still_rejects_same_day_after_0925(broker: Broker) -> None:
    """新通道不能放宽原有开盘点单规则。"""
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="open"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00")
    assert not res["ok"]
    assert "09:25" in res["reject_reason"]


# ---------------- 成交价 ----------------

def test_close_order_fills_at_close_price(broker: Broker) -> None:
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                  today=DAY, submitted_at=f"{DAY}T14:50:00")
    get_bar, get_prev = bars(4.00, close_px=4.20, prev_close=4.10)
    out = broker.execute("a", DAY, get_bar, get_prev,
                         get_meta=lambda c: {"is_st": False},
                         get_close_price=lambda code, day: 4.20)
    assert out["results"][0]["status"] == "filled"
    fill = broker._conn.execute("SELECT * FROM fills").fetchone()
    assert fill["bar_open"] == 4.00        # 当日开盘价（记录用）
    assert fill["bar_close"] == 4.20       # 成交参考价 = 收盘价
    assert 4.20 < fill["price"] < 4.21          # 收盘价 + 5bp 滑点


def test_close_price_missing_rejects_not_guesses(broker: Broker) -> None:
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                  today=DAY, submitted_at=f"{DAY}T14:50:00")
    get_bar, get_prev = bars(4.00, close_px=4.20, prev_close=4.10)
    out = broker.execute("a", DAY, get_bar, get_prev,
                         get_close_price=lambda code, day: None)
    assert out["results"][0]["status"] == "rejected"
    assert broker._conn.execute("SELECT COUNT(*) c FROM fills").fetchone()["c"] == 0


# ---------------- T+1 ----------------

def test_buy_today_cannot_be_sold_today_via_close_channel(broker: Broker) -> None:
    """13:00 买入 → 14:50 想卖 → 必须被拒（可卖数量 0）。"""
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="pm_open"),
                  today=DAY, submitted_at=f"{DAY}T12:40:00")
    get_bar, get_prev = bars(4.00, close_px=4.10, prev_close=4.00)
    broker.execute("a", DAY, get_bar, get_prev, get_pm_price=lambda c, d: 4.00,
                   get_meta=lambda c: {"is_st": False})
    pos = broker.positions("a")[0]
    assert pos["qty"] == 100 and pos["available_qty"] == 0

    res = broker.submit("a", OrderRequest("510300", "sell", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00")
    assert not res["ok"]
    assert "T+1" in res["reject_reason"]


def test_intraday_settle_does_not_unfreeze(broker: Broker) -> None:
    """午盘/尾盘结算（unfreeze=False）不得把当日买入变可卖。"""
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                  today=DAY, submitted_at=f"{DAY}T14:50:00")
    get_bar, get_prev = bars(4.00, close_px=4.10, prev_close=4.00)
    broker.execute("a", DAY, get_bar, get_prev,
                   get_meta=lambda c: {"is_st": False},
                   get_close_price=lambda code, day: 4.10)
    broker.settle("a", DAY, {"510300": 4.10}, unfreeze=False)
    assert broker.positions("a")[0]["available_qty"] == 0

    # 盘后结算才解冻，次日才可卖
    broker.settle("a", DAY, {"510300": 4.10}, unfreeze=True)
    assert broker.positions("a")[0]["available_qty"] == 100


def test_sell_after_eod_settle_next_day_allowed(broker: Broker) -> None:
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                  today=DAY, submitted_at=f"{DAY}T14:50:00")
    get_bar, get_prev = bars(4.00, close_px=4.10, prev_close=4.00)
    broker.execute("a", DAY, get_bar, get_prev,
                   get_meta=lambda c: {"is_st": False},
                   get_close_price=lambda code, day: 4.10)
    broker.settle("a", DAY, {"510300": 4.10}, unfreeze=True)

    nxt = "2026-12-03"
    res = broker.submit("a", OrderRequest("510300", "sell", 100, nxt),
                        today=DAY, submitted_at=f"{DAY}T18:40:00")
    assert res["ok"], res