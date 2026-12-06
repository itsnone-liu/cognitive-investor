"""V3 P0-2 回归：提交期资金/数量占用（B3 修法）。

背景：`submit()` 原本对买入单不校验现金、不预留资金，全部推迟到 `execute()`；
三个决策窗口因此共享同一笔未扣减的现金视图，Agent 在 11:33 看到"08:10 那笔单还没花掉钱"。
P0 实测确认真正的失效不是"超买被拒"，而是**当日换仓被伪拒绝**：08:10 挂卖单（18:30 才成交），
11:33 的换仓买单 13:05 因 gross_limit 被拒，而"卖出已结算"的世界里它们完全合法。

修法（2026-12-06，用户选 B3）：
1. 买入单在**提交期**占住现金（`orders.est_notional` = 参考价 × 数量）；
2. 未成交卖单占用 `available_qty`，防止同一批股份被重复挂出；
3. 区分「真的没钱」与「钱在更晚成交的卖单里」——后者在决策窗口内就明确拒绝，
   并指出正确做法（换仓走同一通道）；
4. 同通道卖单（同 order_type 同 trade_date）的回款可被本通道买单使用，
   因为 `execute()` 内部卖单先于买单执行。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ci.broker.paper import Broker, OrderRequest
from ci.config import BrokerConfig

D1, D2 = "2026-12-02", "2026-12-03"
PX = 40.0


@pytest.fixture()
def broker(tmp_path: Path) -> Broker:
    b = Broker(tmp_path / "ledger.db", BrokerConfig(initial_cash=1_000_000.0))
    b.create_account("alpha", "test")
    return b


def _bar(px: float):
    return lambda code, day: {"open": px, "close": px, "high": px, "low": px}


def _prev(px: float):
    return lambda code, day: px


def _meta(code: str) -> dict:
    return {"board": "main", "is_st": False}


def _seed_positions(broker: Broker, codes: list[str], qty: int = 3700) -> None:
    """D1 盘前买入并成交、盘后解冻，建出可卖持仓。"""
    for code in codes:
        broker.submit("alpha", OrderRequest(code, "buy", qty, D1),
                      today=D1, submitted_at=f"{D1}T08:10:00", ref_price=PX)
    out = broker.execute("alpha", D1, _bar(PX), _prev(PX), get_meta=_meta)
    assert [r["status"] for r in out["results"]] == ["filled"] * len(codes)
    broker.settle("alpha", D1, {c: PX for c in codes}, unfreeze=True)


# ---------------------------------------------------------------------------
# 1. 买入单在提交期占住现金（现金账本不变，但可用额度变了）
# ---------------------------------------------------------------------------
def test_pending_buy_reserves_cash(broker: Broker) -> None:
    r1 = broker.submit("alpha", OrderRequest("600519", "buy", 3700, D1),
                       today=D1, submitted_at=f"{D1}T08:10:00", ref_price=PX)
    assert r1["ok"] is True, r1

    # 现金账本没动（没成交就不该动），但"已占用"必须被记下来
    assert broker.cash("alpha") == 1_000_000.0
    reserved, same, other = broker._commitment("alpha", order_type="open", trade_date=D1)
    assert reserved == pytest.approx(3700 * PX)
    assert same == 0 and other == 0

    # 再下一张把可用额度用光的单 → 提交期就拒绝，理由要说明"已扣除未成交买单占用"
    r2 = broker.submit("alpha", OrderRequest("600036", "buy", 22000, D1),
                       today=D1, submitted_at=f"{D1}T08:11:00", ref_price=PX)
    assert r2["ok"] is False
    assert "已扣除未成交买单占用" in r2["reject_reason"]


# ---------------------------------------------------------------------------
# 2. 没有参考价 → 拒绝下单（宁可拒绝，也不要制造决策期假账）
# ---------------------------------------------------------------------------
def test_missing_ref_price_fails_closed(broker: Broker) -> None:
    r = broker.submit("alpha", OrderRequest("600519", "buy", 100, D1),
                      today=D1, submitted_at=f"{D1}T08:10:00")
    assert r["ok"] is False
    assert "缺少参考价" in r["reject_reason"]


# ---------------------------------------------------------------------------
# 3. 跨通道换仓：在决策窗口内就被拒绝，并指向正确做法
# ---------------------------------------------------------------------------
def test_cross_channel_rotation_rejected_at_decision_time(broker: Broker) -> None:
    holds = ["600519", "600036", "601318", "600030"]
    _seed_positions(broker, holds)
    free_before = broker.cash("alpha")
    assert free_before > 400_000          # 现金充裕，"没钱"不是原因

    # 08:10 卖两只（open 单，18:30 才成交）
    for code in holds[:2]:
        r = broker.submit("alpha", OrderRequest(code, "sell", 3700, D2),
                          today=D2, submitted_at=f"{D2}T08:10:00", ref_price=PX)
        assert r["ok"] is True, r

    # 11:33 买三只新的（pm_open 单，13:05 成交）—— 依赖卖单回款 → 提交期就拒
    r = broker.submit("alpha", OrderRequest("601888", "buy", 12000, D2, order_type="pm_open"),
                      today=D2, submitted_at=f"{D2}T11:33:00", ref_price=PX)
    assert r["ok"] is False
    assert "回款未到账" in r["reject_reason"]
    assert "更晚成交" in r["reject_reason"]          # 拒绝理由要说清时序，不只是"换个通道"


# ---------------------------------------------------------------------------
# 4. 同通道换仓：尾盘卖+买合法，且执行时卖单先行、买单吃到回款
# ---------------------------------------------------------------------------
def test_same_channel_rotation_executes_sells_first(broker: Broker) -> None:
    holds = ["600519", "600036", "601318", "600030"]
    _seed_positions(broker, holds)

    for code in holds[:2]:
        r = broker.submit("alpha", OrderRequest(code, "sell", 3700, D2, order_type="close"),
                          today=D2, submitted_at=f"{D2}T14:49:00", ref_price=PX)
        assert r["ok"] is True, r

    buys = []
    for code in ["601888", "600276", "600309"]:
        r = broker.submit("alpha", OrderRequest(code, "buy", 3700, D2, order_type="close"),
                          today=D2, submitted_at=f"{D2}T14:49:30", ref_price=PX)
        assert r["ok"] is True, r            # 同通道卖单回款可用
        buys.append(r["order_id"])

    out = broker.execute("alpha", D2, _bar(PX), _prev(PX), get_meta=_meta,
                         get_close_price=lambda c, d: PX, only="close")
    by_id = {r["order_id"]: r for r in out["results"]}
    for oid in buys:
        assert by_id[oid]["status"] == "filled", by_id[oid]


# ---------------------------------------------------------------------------
# 5. 未成交卖单占用可卖数量：同一批股份不能被挂两次
# ---------------------------------------------------------------------------
def test_pending_sell_reserves_available_qty(broker: Broker) -> None:
    _seed_positions(broker, ["600519"])
    r1 = broker.submit("alpha", OrderRequest("600519", "sell", 3700, D2),
                       today=D2, submitted_at=f"{D2}T08:10:00", ref_price=PX)
    assert r1["ok"] is True, r1

    r2 = broker.submit("alpha", OrderRequest("600519", "sell", 2000, D2),
                       today=D2, submitted_at=f"{D2}T11:30:00", ref_price=PX)
    assert r2["ok"] is False
    assert "已被未成交卖单占用" in r2["reject_reason"]

# ---------------------------------------------------------------------------
# 6. 同日跨通道换仓：午盘卖（13:05 成交）→ 尾盘买（15:12 成交）可行
# ---------------------------------------------------------------------------
def test_noon_sell_then_tail_buy_works(broker: Broker) -> None:
    """卖单先于买单成交即可换仓，不必同一通道。

    执行顺序 pm_open 13:05 < close 15:12 < open 18:30，所以午盘卖→尾盘买
    是合法的同日跨通道换仓：13:05 回款已到账，14:49 提交买单时用的是真钱。
    """
    holds = ["600519", "600036", "601318", "600030"]
    _seed_positions(broker, holds)

    # 11:33 午盘卖两只 → 13:05 成交
    sales = []
    for code in holds[:2]:
        r = broker.submit("alpha", OrderRequest(code, "sell", 3700, D2, order_type="pm_open"),
                          today=D2, submitted_at=f"{D2}T11:33:00", ref_price=PX)
        assert r["ok"] is True, r
        sales.append(r["order_id"])
    out = broker.execute("alpha", D2, _bar(PX), _prev(PX), get_pm_price=lambda c, d: PX,
                         get_meta=_meta, only="pm_open")
    assert {r["order_id"]: r["status"] for r in out["results"]}[sales[0]] == "filled"
    cash_after_sale = broker.cash("alpha")
    assert cash_after_sale > 700_000          # 两只卖了约 29.6 万，回款已到账

    # 14:49 尾盘买三只 → 提交期用的是真钱，不该被"回款未到账"拒
    buys = []
    for code in ["601888", "600276", "600309"]:
        r = broker.submit("alpha", OrderRequest(code, "buy", 3700, D2, order_type="close"),
                          today=D2, submitted_at=f"{D2}T14:49:00", ref_price=PX)
        assert r["ok"] is True, (code, r)
        buys.append(r["order_id"])
    out = broker.execute("alpha", D2, _bar(PX), _prev(PX), get_meta=_meta,
                         get_close_price=lambda c, d: PX, only="close")
    by_id = {r["order_id"]: r for r in out["results"]}
    for oid in buys:
        assert by_id[oid]["status"] == "filled", by_id[oid]
