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
                        today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
    assert res["ok"], res
    assert res["status"] == "pending"


def test_close_order_before_window_rejected(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T13:30:00", ref_price=4.00)
    assert not res["ok"]
    assert "14:45" in res["reject_reason"]


def test_close_order_after_cutoff_rejected(broker: Broker) -> None:
    """14:57 起进入收盘集合竞价，系统不再接受当日单。"""
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:57:00", ref_price=4.00)
    assert not res["ok"]
    assert "14:56" in res["reject_reason"] or "14:45" in res["reject_reason"]


def test_close_order_must_be_same_day(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("510300", "buy", 100, "2026-12-03", order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
    assert not res["ok"]
    assert "只能作用于当日" in res["reject_reason"]


def test_open_order_still_rejects_same_day_after_0925(broker: Broker) -> None:
    """新通道不能放宽原有开盘点单规则。"""
    res = broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="open"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
    assert not res["ok"]
    assert "09:25" in res["reject_reason"]


# ---------------- 成交价 ----------------

def test_close_order_fills_at_close_price(broker: Broker) -> None:
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                  today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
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
                  today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
    get_bar, get_prev = bars(4.00, close_px=4.20, prev_close=4.10)
    out = broker.execute("a", DAY, get_bar, get_prev,
                         get_close_price=lambda code, day: None)
    assert out["results"][0]["status"] == "rejected"
    assert broker._conn.execute("SELECT COUNT(*) c FROM fills").fetchone()["c"] == 0


# ---------------- T+1 ----------------

def test_buy_today_cannot_be_sold_today_via_close_channel(broker: Broker) -> None:
    """13:00 买入 → 14:50 想卖 → 必须被拒（可卖数量 0）。"""
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="pm_open"),
                  today=DAY, submitted_at=f"{DAY}T12:40:00", ref_price=4.00)
    get_bar, get_prev = bars(4.00, close_px=4.10, prev_close=4.00)
    broker.execute("a", DAY, get_bar, get_prev, get_pm_price=lambda c, d: 4.00,
                   get_meta=lambda c: {"is_st": False})
    pos = broker.positions("a")[0]
    assert pos["qty"] == 100 and pos["available_qty"] == 0

    res = broker.submit("a", OrderRequest("510300", "sell", 100, DAY, order_type="close"),
                        today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
    assert not res["ok"]
    assert "T+1" in res["reject_reason"]


def test_intraday_settle_does_not_unfreeze(broker: Broker) -> None:
    """午盘/尾盘结算（unfreeze=False）不得把当日买入变可卖。"""
    broker.submit("a", OrderRequest("510300", "buy", 100, DAY, order_type="close"),
                  today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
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
                  today=DAY, submitted_at=f"{DAY}T14:50:00", ref_price=4.00)
    get_bar, get_prev = bars(4.00, close_px=4.10, prev_close=4.00)
    broker.execute("a", DAY, get_bar, get_prev,
                   get_meta=lambda c: {"is_st": False},
                   get_close_price=lambda code, day: 4.10)
    broker.settle("a", DAY, {"510300": 4.10}, unfreeze=True)

    nxt = "2026-12-03"
    res = broker.submit("a", OrderRequest("510300", "sell", 100, nxt),
                        today=DAY, submitted_at=f"{DAY}T18:40:00", ref_price=4.00)
    assert res["ok"], res

# ---------------- 通道隔离：T+1 平仓单不能被午盘执行作废 ----------------

def test_noon_exec_does_not_expire_pending_open_order(broker: Broker) -> None:
    """08:10 下的当日 open 单，在 13:05 exec-noon（只有 pm_open 通道）时必须保持 pending。

    旧的实现不区分通道：13:05 时当日日线还不存在 → get_bar=None → 直接 expired，
    于是"次日开盘卖出"这类平仓单会在午盘被无声作废，T+1 根本走不出去。
    """
    buy_day, sell_day = "2026-12-02", "2026-12-03"
    broker.submit("a", OrderRequest("510300", "buy", 100, buy_day),
                  today=buy_day, submitted_at=f"{buy_day}T08:00:00", ref_price=4.00)
    get_bar, get_prev = bars(4.00, close_px=4.02, prev_close=3.98)
    broker.execute("a", buy_day, get_bar, get_prev, only="open")
    broker.settle("a", buy_day, {"510300": 4.02}, unfreeze=True)

    sell = broker.submit("a", OrderRequest("510300", "sell", 100, sell_day),
                         today=sell_day, submitted_at=f"{sell_day}T08:10:00", ref_price=4.00)
    assert sell["ok"], sell

    # 13:05：午盘通道执行，只看 pm_open；当日日线尚不存在（get_bar 返回 None）
    out = broker.execute("a", sell_day, lambda c, d: None, lambda c, d: 4.02,
                         only="pm_open")
    assert out["results"] == []
    row = broker._conn.execute("SELECT status FROM orders WHERE side='sell'").fetchone()
    assert row["status"] == "pending"

    # 18:30：盘后通道执行 open 单，用当日开盘价成交
    out2 = broker.execute("a", sell_day, get_bar, get_prev, only="open")
    assert out2["results"][0]["status"] == "filled"
    assert broker.positions("a") == []


def test_pm_open_order_missed_window_expires_next_day(broker: Broker) -> None:
    day, nxt = "2026-12-03", "2026-12-04"
    broker.submit("a", OrderRequest("510300", "buy", 100, day, order_type="pm_open"),
                  today=day, submitted_at=f"{day}T12:40:00", ref_price=4.00)
    get_bar, get_prev = bars(4.00, close_px=4.02, prev_close=3.98)
    out = broker.execute("a", nxt, get_bar, get_prev, only="open")
    assert out["results"][0]["status"] == "expired"
    row = broker._conn.execute("SELECT status, reject_reason FROM orders").fetchone()
    assert "错过当日窗口" in row["reject_reason"]


def test_t_plus_1_round_trip_with_real_prices(broker: Broker) -> None:
    """尾盘买入 → 次日开盘卖出：完整的 T+1 往返（价格、持仓、现金都对得上）。"""
    d1, d2 = "2026-12-02", "2026-12-03"
    broker.submit("a", OrderRequest("510300", "buy", 1000, d1, order_type="close"),
                  today=d1, submitted_at=f"{d1}T14:50:00", ref_price=4.15)
    broker.execute("a", d1, lambda c, d: {"open": 4.10, "close": 4.15, "high": 4.20, "low": 4.00},
                   lambda c, d: 4.05, get_meta=lambda c: {"is_st": False},
                   get_close_price=lambda c, d: 4.15, only="close")
    broker.settle("a", d1, {"510300": 4.15}, unfreeze=True)
    pos = broker.positions("a")[0]
    assert pos["qty"] == 1000 and pos["available_qty"] == 1000      # 次日可卖

    broker.submit("a", OrderRequest("510300", "sell", 1000, d2),
                  today=d2, submitted_at=f"{d2}T08:10:00", ref_price=4.15)
    out = broker.execute("a", d2, lambda c, d: {"open": 4.30, "close": 4.28, "high": 4.35, "low": 4.22},
                         lambda c, d: 4.15, only="open")
    assert out["results"][0]["status"] == "filled"
    fill = broker._conn.execute("SELECT * FROM fills ORDER BY id DESC LIMIT 1").fetchone()
    assert 4.29 < fill["price"] < 4.30                              # 开盘价 - 滑点
    assert broker.positions("a") == []
    assert broker.cash("a") > 1_000_000.0                           # 低买高卖，赚了
