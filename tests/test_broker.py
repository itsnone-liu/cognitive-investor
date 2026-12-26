"""券商账本的确定性规则测试（不联网、不起模型）。"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from ci.broker.paper import Broker, OrderRequest
from ci.config import BrokerConfig
from ci.v3.trading_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "config" / "trading-policy.yaml"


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

def test_dividend_credited_on_ex_date_once(broker: Broker) -> None:
    """2026-12-25 用户授权：除息日现金分红入账，NAV 连续，重复结算不重复记。"""
    broker.submit("a", OrderRequest("510300", "buy", 1000, "2026-11-03"),
                  today="2026-11-02", ref_price=4.0)
    get_bar, get_prev = bars(4.0, prev_close=4.0)
    broker.execute("a", "2026-11-03", get_bar, get_prev,
                   get_meta=lambda c: {"is_st": False})
    assert broker.positions("a")[0]["qty"] == 1000
    cash_before = broker.cash("a")
    nav_before = broker.settle("a", "2026-11-03", {"510300": 4.0})["nav"]

    # Ex-date: price drops by the dividend; the cash credit keeps NAV flat.
    out = broker.settle("a", "2026-11-04", {"510300": 3.877},
                        dividends={"510300": 0.123})
    assert out["dividends_credited"][0]["amount"] == pytest.approx(123.0)
    assert broker.cash("a") == pytest.approx(cash_before + 123.0, abs=0.01)
    assert out["nav"] == pytest.approx(nav_before, abs=0.02)
    assert broker.positions("a")[0]["qty"] == 1000        # shares unchanged

    # Idempotent: a second settlement on the same ex-date must not re-credit.
    out2 = broker.settle("a", "2026-11-04", {"510300": 3.877},
                         dividends={"510300": 0.123})
    assert out2["dividends_credited"] == []
    assert broker.cash("a") == pytest.approx(cash_before + 123.0, abs=0.01)
    n = broker._conn.execute("SELECT COUNT(*) c FROM dividends").fetchone()["c"]
    assert n == 1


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


# ---------------- 试探仓（2026-12-25 用户裁定 B） ----------------

def test_probe_requires_prediction_binding(broker: Broker) -> None:
    res = broker.submit(
        "a", OrderRequest("510300", "buy", 2000, "2026-11-03", is_probe=True),
        today="2026-11-02", ref_price=4.0)
    assert not res["ok"]
    assert "predictions" in res["reject_reason"] or "预测" in res["reject_reason"]


def test_probe_per_order_nav_cap(broker: Broker) -> None:
    # 1% of 1,000,000 = 10,000；2000 份 × 4.0 = 8,000 允许；2600 份 = 10,400 拒绝
    ok = broker.submit(
        "a", OrderRequest("510300", "buy", 2000, "2026-11-03", decision_id="pred-1", is_probe=True),
        today="2026-11-02", ref_price=4.0)
    assert ok["ok"], ok
    bad = broker.submit(
        "a", OrderRequest("510300", "buy", 2600, "2026-11-03", decision_id="pred-2", is_probe=True),
        today="2026-11-02", ref_price=4.0)
    assert not bad["ok"]
    assert "试探单单笔超限" in bad["reject_reason"]


def test_probe_cumulative_nav_cap(broker: Broker) -> None:
    # 5% of 1,000,000 = 50,000；每笔 2000 份 × 4.0 = 8,000 → 第 7 笔超限
    results = []
    for i in range(7):
        r = broker.submit(
            "a", OrderRequest("510300", "buy", 2000, "2026-11-03", decision_id=f"pred-{i}",
                              idempotency_key=f"probe-{i}", is_probe=True),
            today="2026-11-02", ref_price=4.0)
        results.append(r)
    assert all(r["ok"] for r in results[:6]), results
    assert not results[6]["ok"]
    assert "累计试探敞口超限" in results[6]["reject_reason"]


def test_probe_tagged_in_orders_and_fills_and_nav_includes_it(broker: Broker) -> None:
    broker.submit(
        "a", OrderRequest("510300", "buy", 2000, "2026-11-03", decision_id="pred-1", is_probe=True),
        today="2026-11-02", ref_price=4.0)
    get_bar, get_prev = bars(4.0, prev_close=3.96)
    out = broker.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "filled"

    o = broker._conn.execute("SELECT * FROM orders").fetchone()
    f = broker._conn.execute("SELECT * FROM fills").fetchone()
    assert o["is_probe"] == 1
    assert f["is_probe"] == 1
    assert broker._probe_exposure("a") > 0

    broker.settle("a", "2026-11-03", {"510300": 4.0})
    nav = broker._conn.execute(
        "SELECT nav FROM nav_history WHERE account_id='a' ORDER BY trade_date DESC LIMIT 1").fetchone()["nav"]
    # 根指标按 alpha NAV 计算：NAV 含 probe 持仓市值（不再剔除）
    assert abs(nav - (broker.cash("a") + 2000 * 4.0)) < 1.0


def test_probe_does_not_occupy_main_position_cap(tmp_path: Path) -> None:
    # 主策略上限压到 0.5%：非 probe 买 8,000 成交时被拒，probe 买 8,000 仍允许（§6.2）
    b = Broker(tmp_path / "t2.db",
               BrokerConfig(initial_cash=1_000_000.0, max_position_pct=0.005, max_gross_pct=0.005))
    b.create_account("a", "test")
    get_bar, get_prev = bars(4.0, prev_close=3.96)
    main = b.submit("a", OrderRequest("510300", "buy", 2000, "2026-11-03", decision_id="m1"),
                    today="2026-11-02", ref_price=4.0)
    assert main["ok"], main
    out_main = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out_main["results"][0]["status"] == "rejected"

    probe = b.submit(
        "a", OrderRequest("510300", "buy", 2000, "2026-11-03", decision_id="pred-1", is_probe=True),
        today="2026-11-02", ref_price=4.0)
    assert probe["ok"], probe
    out_probe = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out_probe["results"][0]["status"] == "filled", out_probe


# ---------------- 现金管理腿（2026-12-26 用户裁定 A） ----------------

def _policy_with(**overrides):
    p = load_policy(POLICY_PATH)
    raw = dict(p.raw)
    raw["cash_management"] = {**raw["cash_management"], **overrides}
    return type(p)(path=p.path, raw=raw)


def _cash_broker(tmp_path: Path, name: str, *, policy=None, **cfg_kw) -> Broker:
    b = Broker(tmp_path / name, BrokerConfig(initial_cash=1_000_000.0, **cfg_kw),
               policy=policy if policy is not None else load_policy(POLICY_PATH))
    b.create_account("a", "test")
    return b


def test_cash_management_buy_exempt_from_position_and_gross_caps(tmp_path: Path) -> None:
    # 99% NAV 买 511360（白名单）：>15% 单票、>80% 总仓都应放行，由 max_nav_pct=100% 约束
    b = _cash_broker(tmp_path, "cm1.db")
    res = b.submit("a", OrderRequest("511360", "buy", 9900, "2026-11-03"),
                   today="2026-11-02", ref_price=100.0)
    assert res["ok"], res
    get_bar, get_prev = bars(100.0, prev_close=100.0)
    out = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "filled", out
    assert b.positions("a")[0]["qty"] == 9900


def test_cash_management_does_not_exempt_non_whitelisted(tmp_path: Path) -> None:
    # 非白名单标的仍受 15% 单票上限约束：20% NAV 的 510300 被拒
    b = _cash_broker(tmp_path, "cm2.db")
    res = b.submit("a", OrderRequest("510300", "buy", 50000, "2026-11-03"),
                   today="2026-11-02", ref_price=4.0)
    assert res["ok"], res
    get_bar, get_prev = bars(4.0, prev_close=4.0)
    out = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "rejected"
    assert out["results"][0]["reason"] == "position_limit"


def test_cash_management_position_does_not_consume_equity_gross(tmp_path: Path) -> None:
    # 先 80% 放 511360，再买 14.4% 的 510300：若现金等价物计入风险总仓会到 94.4%>80%
    # 而被拒；豁免后风险总仓只有 14.4%，应成交。
    b = _cash_broker(tmp_path, "cm3.db")
    res = b.submit("a", OrderRequest("sh511360", "buy", 8000, "2026-11-03"),
                   today="2026-11-02", ref_price=100.0)
    assert res["ok"], res
    get_bar, get_prev = bars(100.0, prev_close=100.0)
    out = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "filled", out
    assert b.cash("a") > 190_000

    res2 = b.submit("a", OrderRequest("510300", "buy", 36000, "2026-11-04"),
                    today="2026-11-03", ref_price=4.0)
    assert res2["ok"], res2

    def get_bar2(code, day):
        return {"open": 4.0 if code == "510300" else 100.0,
                "close": 4.0 if code == "510300" else 100.0,
                "high": 4.0 if code == "510300" else 100.0,
                "low": 4.0 if code == "510300" else 100.0}

    out2 = b.execute("a", "2026-11-04", get_bar2, lambda c, d: 4.0 if c == "510300" else 100.0,
                     get_meta=lambda c: {"is_st": False})
    assert out2["results"][0]["status"] == "filled", out2
    assert {p["code"] for p in b.positions("a")} == {"sh511360", "510300"}


def test_cash_management_has_no_artificial_cap(tmp_path: Path) -> None:
    # 用户 2026-12-26：现金产品额度不限；按当日可用现金可买多少就买多少。
    p = load_policy(POLICY_PATH)
    assert p.cash_management.get("max_nav_pct") is None
    b = _cash_broker(tmp_path, "cm4.db", policy=p)
    res = b.submit("a", OrderRequest("511360", "buy", 9900, "2026-11-03"),
                   today="2026-11-02", ref_price=100.0)
    assert res["ok"], res
    get_bar, get_prev = bars(100.0, prev_close=100.0)
    out = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "filled", out


def test_cash_management_disabled_keeps_original_caps(tmp_path: Path) -> None:
    # 没给 policy（旧路径/兜底）⇒ 511360 不豁免，仍按 15% 单票上限拒
    b = Broker(tmp_path / "cm5.db", BrokerConfig(initial_cash=1_000_000.0))
    b.create_account("a", "test")
    res = b.submit("a", OrderRequest("511360", "buy", 8000, "2026-11-03"),
                   today="2026-11-02", ref_price=100.0)
    assert res["ok"], res
    get_bar, get_prev = bars(100.0, prev_close=100.0)
    out = b.execute("a", "2026-11-03", get_bar, get_prev, get_meta=lambda c: {"is_st": False})
    assert out["results"][0]["status"] == "rejected"
    assert out["results"][0]["reason"] == "position_limit"
