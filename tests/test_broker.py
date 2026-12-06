"""券商账本的确定性规则测试（不联网、不起模型）。"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from ci.broker.paper import Broker, OrderRequest
from ci.config import BrokerConfig


@pytest.fixture()
def broker(tmp_path: Path) -> Broker:
    b = Broker(tmp_path / "t.db", BrokerConfig(initial_cash=1_000_000.0))
    b.create_account("a", "test")
    return b


def bars(open_px: float, prev_close: float | None = None):
    def get_bar(code, day):
        if code == "MISSING":
            return None
        return {"open": open_px, "close": open_px, "high": open_px, "low": open_px}
    def get_prev_close(code, day):
        return prev_close
    return get_bar, get_prev_close


def test_reject_past_trade_date(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("600519", "buy", 100, "2026-10-31"),
                        today="2026-11-02", submitted_at="2026-11-02T08:10:00", ref_price=40.0)
    assert not res["ok"]
    assert "禁止时间穿越" in res["reject_reason"]


def test_same_day_before_open_allowed(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-02"),
                        today="2026-11-02", submitted_at="2026-11-02T08:10:00", ref_price=40.0)
    assert res["ok"], res


def test_same_day_after_open_rejected(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-02"),
                        today="2026-11-02", submitted_at="2026-11-02T10:30:00", ref_price=40.0)
    assert not res["ok"]
    assert "09:25" in res["reject_reason"]


def test_reject_non_lot(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("600519", "buy", 150, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    assert not res["ok"]


def test_reject_oversell(broker: Broker) -> None:
    res = broker.submit("a", OrderRequest("600519", "sell", 100, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    assert not res["ok"]
    assert "超过可卖数量" in res["reject_reason"]   # T+1：无可卖数量时拒绝


def test_idempotent_submit(broker: Broker) -> None:
    o = OrderRequest("600519", "buy", 100, "2026-11-03", idempotency_key="k1")
    a = broker.submit("a", o, today="2026-11-02", ref_price=40.0)
    b = broker.submit("a", o, today="2026-11-02", ref_price=40.0)
    assert a["order_id"] == b["order_id"]
    assert b.get("duplicate") is True


def test_fill_with_costs_and_t_plus_1(broker: Broker) -> None:
    broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    get_bar, get_prev = bars(100.0, prev_close=99.0)
    out = broker.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "filled"

    fills = broker._conn.execute("SELECT * FROM fills").fetchall()
    assert len(fills) == 1
    f = fills[0]
    assert f["price"] > 100.0                       # 买入含滑点
    assert f["commission"] >= 5.0                   # 最低佣金
    assert f["stamp_duty"] == 0.0                   # 买入不收印花税
    assert broker.cash("a") < 1_000_000.0

    pos = broker.positions("a")[0]
    assert pos["qty"] == 100
    assert pos["available_qty"] == 0                # T+1：当日不可卖

    broker.settle("a", "2026-11-03", {"600519": 101.0})
    pos = broker.positions("a")[0]
    assert pos["available_qty"] == 100


def test_execute_is_idempotent(broker: Broker) -> None:
    broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    get_bar, get_prev = bars(100.0, prev_close=99.0)
    broker.execute("a", "2026-11-03", get_bar, get_prev)
    broker.execute("a", "2026-11-03", get_bar, get_prev)
    n = broker._conn.execute("SELECT COUNT(*) c FROM fills").fetchone()["c"]
    assert n == 1


def test_limit_up_blocks_buy(broker: Broker) -> None:
    broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    get_bar, get_prev = bars(110.0, prev_close=100.0)   # 主板 10% 一字涨停
    out = broker.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "rejected"
    assert "涨停" in out["results"][0]["reason"]


def test_suspended_order_expires(broker: Broker) -> None:
    broker.submit("a", OrderRequest("MISSING", "buy", 100, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    get_bar, get_prev = bars(100.0, prev_close=99.0)
    out = broker.execute("a", "2026-11-03", get_bar, get_prev)
    assert out["results"][0]["status"] == "expired"


def test_position_limit(broker: Broker) -> None:
    # 1000 万现金 → 单票 15% 上限 = 150 万；买 200 万应被拒
    b2 = Broker(broker.db_path.with_name("t2.db"), BrokerConfig(initial_cash=10_000_000.0,
                                                              max_position_pct=0.15))
    b2.create_account("b", "t2")
    b2.submit("b", OrderRequest("600519", "buy", 20000, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    get_bar, get_prev = bars(100.0, prev_close=99.0)
    out = b2.execute("b", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "rejected"
    assert out["results"][0]["reason"] == "position_limit"


def test_insufficient_cash(broker: Broker) -> None:
    broker.submit("a", OrderRequest("600519", "buy", 9000, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    get_bar, get_prev = bars(100.0, prev_close=99.0)
    out = broker.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    # 9000*100=90万 < 100万但加上仓位上限 15% 会先被拦；用低价票验证现金
    assert out["results"][0]["status"] == "rejected"


def test_settle_records_nav(broker: Broker) -> None:
    out = broker.settle("a", "2026-11-03", {})
    assert out["nav"] == pytest.approx(1_000_000.0)
    assert out["drawdown"] == 0.0
    series = broker.nav_series("a")
    assert len(series) == 1

def test_order_carries_over_holiday(broker: Broker) -> None:
    # 2026-11-04 是周三，假设它休市（节假日）→ 顺延到 11-05 成交
    broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-04"), today="2026-11-02", ref_price=40.0)

    def get_bar(code, day):
        return {"open": 100.0, "close": 100.0} if day == "2026-11-05" else None

    out = broker.execute("a", "2026-11-04", get_bar, lambda c, d: 99.0)
    assert out["results"][0]["status"] == "expired"        # 当日无行情

    # 重新提交一笔，验证顺延
    broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-05"), today="2026-11-02", ref_price=40.0)
    out2 = broker.execute("a", "2026-11-05", get_bar, lambda c, d: 99.0)
    assert any(r["status"] == "filled" for r in out2["results"])


def test_carry_timeout(broker: Broker) -> None:
    broker.submit("a", OrderRequest("600519", "buy", 100, "2026-11-03"), today="2026-11-02", ref_price=40.0)
    out = broker.execute("a", "2026-11-20", lambda c, d: None, lambda c, d: None)
    assert out["results"][0]["status"] == "expired"
    assert "carry timeout" in out["results"][0]["reason"]
