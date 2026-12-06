"""V3 P0 证据用例：`submit()` 不预留资金导致的"决策期假账"。

背景（P0 第 1 步对账结论，见 docs/v3/00-baseline-manifest.md §6）：
`Broker.submit()` 对买入单只做时段/数量/幂等校验，**不校验现金、不预留资金、
不校验单票/总仓上限**；这些约束全部推迟到 `execute()` 才判，判不过即 rejected。

于是三个交易决策窗口（08:10 盘前 / 11:33 午盘 / 14:49 尾盘）在"钱够不够"这件事上
共享同一个未扣减的现金视图：Agent 在 11:33 看到的是"08:10 那笔单还没花掉钱"。

本文件的用例**固化当前行为（缺陷）**，作为 P0 证据与后续回归基准。
修法落地后，这些断言应当反转（届时把断言改成期望行为，并把本注释删掉）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.broker.paper import Broker, OrderRequest
from ci.config import BrokerConfig


@pytest.fixture()
def broker(tmp_path: Path) -> Broker:
    b = Broker(tmp_path / "ledger.db", BrokerConfig(initial_cash=1_000_000.0))
    b.create_account("alpha", "test")
    return b


def _bar(px: float):
    def get_bar(code, day):
        return {"open": px, "close": px, "high": px, "low": px}
    return get_bar


def _prev(px: float):
    return lambda code, day: px


def _flat_pm(px: float):
    return lambda code, day: px


# ---------------------------------------------------------------------------
# 用例 1：盘前买单不占用现金 —— 午盘看到的现金仍是全额
# ---------------------------------------------------------------------------
def test_pending_buy_does_not_reserve_cash(broker: Broker) -> None:
    """08:10 提交 15% 买入后，11:33 的现金视图没有被扣减。"""
    cash_before = broker.cash("alpha")
    res = broker.submit("alpha", OrderRequest("600519", "buy", 3700, "2026-11-02"),
                        today="2026-11-02", submitted_at="2026-11-02T08:10:00")
    assert res["ok"] is True, res
    assert res["status"] == "pending"

    # 现行为：现金毫发无损（没有"已占用/冻结"概念）
    assert broker.cash("alpha") == cash_before
    assert broker.state("alpha")["cash"] == cash_before
    # 订单本身是可见的（context.py 会列 pending），但金额没有被折算进可用资金
    assert any(o["status"] == "pending" for o in broker.state("alpha")["recent_orders"])


# ---------------------------------------------------------------------------
# 用例 2：三个窗口可在同一现金池上重复承诺，全部被 accept
# ---------------------------------------------------------------------------
def test_three_windows_can_overcommit_same_cash(broker: Broker) -> None:
    """盘前 + 午盘 + 尾盘各下一张 15% 的单，三张都被接受。"""
    plan = [
        ("open", "08:10", "600519", 3700),
        ("pm_open", "11:33", "600036", 3700),
        ("close", "14:49", "510300", 36000),
    ]
    accepted = []
    for otype, hm, code, qty in plan:
        res = broker.submit("alpha", OrderRequest(code, "buy", qty, "2026-11-02",
                                                 order_type=otype),
                            today="2026-11-02", submitted_at=f"2026-11-02T{hm}:00")
        accepted.append(res["ok"])

    assert all(accepted), accepted
    # 三单名义金额合计约 45% NAV，但提交时现金仍是 100 万（未被任何一张占用）
    assert broker.cash("alpha") == 1_000_000.0
    pend = [o for o in broker.state("alpha")["recent_orders"] if o["status"] == "pending"]
    assert len(pend) == 3


# ---------------------------------------------------------------------------
# 用例 3：当日换仓（盘前卖、午盘买）被伪拒绝 —— 三次机会设计下最自然的用法
# ---------------------------------------------------------------------------
def test_intraday_rotation_is_falsely_rejected(broker: Broker) -> None:
    """08:10 卖两只（open，18:30 才成交），11:33 买三只新的（pm_open，13:05 成交）。

    11:33 三张买单全部 accept；13:05 只成交第一张，另外两张按 `gross_limit` 被拒——
    因为卖出的仓位要到 18:30 才释放，13:05 时账面 gross 仍是 4×14.8%=59%，
    加上新买的 14.8%×3 会冲到 103%。

    注意：**现金从来不是约束**（本例现金充足），真正卡住换仓的是总仓上限 +
    卖单执行时点在收盘后。且这三张单在"卖出已结算"的世界里完全合法（59%−29.6%+44.4%
    = 74% ≤ 80%），所以这是**伪拒绝**：规划正确，却被账本时序判为超限。
    """
    holds = ["600519", "600036", "601318", "600030"]
    for code in holds:
        broker.submit("alpha", OrderRequest(code, "buy", 3700, "2026-11-02"),
                      today="2026-11-02", submitted_at="2026-11-02T08:10:00")
    out = broker.execute("alpha", "2026-11-02", _bar(40.0), _prev(40.0),
                         get_meta=lambda c: {"board": "main"})
    assert [r["status"] for r in out["results"]] == ["filled"] * 4
    broker.settle("alpha", "2026-11-02", {c: 40.0 for c in holds}, unfreeze=True)
    assert broker.cash("alpha") > 400_000          # 现金充裕，不存在缺钱

    # day2 08:10：卖掉两只（open 单，18:30 成交）
    for code in holds[:2]:
        r = broker.submit("alpha", OrderRequest(code, "sell", 3700, "2026-11-03"),
                          today="2026-11-03", submitted_at="2026-11-03T08:10:00")
        assert r["ok"] is True, r

    # day2 11:33：买三只新的（pm_open 单，13:05 成交）—— 三张全 accept
    buys = []
    for code in ["601888", "600276", "600309"]:
        r = broker.submit("alpha", OrderRequest(code, "buy", 3700, "2026-11-03",
                                                order_type="pm_open"),
                          today="2026-11-03", submitted_at="2026-11-03T11:33:00")
        assert r["ok"] is True, r
        assert r["status"] == "pending"
        buys.append(r["order_id"])

    # 13:05 午盘通道：卖出还没成交，仓位没释放 → 只有第一张买进
    noon = broker.execute("alpha", "2026-11-03", _bar(40.0), _prev(40.0),
                          get_pm_price=_flat_pm(40.0),
                          get_meta=lambda c: {"board": "main"}, only="pm_open")
    by_id = {r["order_id"]: r for r in noon["results"]}
    assert by_id[buys[0]]["status"] == "filled"
    for oid in buys[1:]:
        assert by_id[oid]["status"] == "rejected"
        assert by_id[oid]["reason"] == "gross_limit"   # 不是 cash：现金一直够


# ---------------------------------------------------------------------------
# 用例 4：单票/总仓上限也只到执行期才判，提交期全 accept
# ---------------------------------------------------------------------------
def test_position_limits_enforced_only_at_execution(broker: Broker) -> None:
    """连下 6 张 15% 的买单全部 accept；执行时第 6 张被总仓上限拒绝。"""
    codes = ["600519", "600036", "601318", "600030", "601888", "600276"]
    ids = []
    for code in codes:
        res = broker.submit("alpha", OrderRequest(code, "buy", 3700, "2026-11-02"),
                            today="2026-11-02", submitted_at="2026-11-02T08:10:00")
        assert res["ok"] is True, res      # 提交期不做仓位上限校验
        ids.append(res["order_id"])

    out = broker.execute("alpha", "2026-11-02", _bar(40.0), _prev(40.0),
                         get_meta=lambda c: {"board": "main"})
    statuses = [r["status"] for r in out["results"]]
    assert statuses.count("filled") == 5
    assert statuses.count("rejected") == 1   # 第 6 张：总仓位超限 80%