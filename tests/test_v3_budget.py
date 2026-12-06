"""预算网关的硬约束测试：两阶段记账、失败计入、缺 usage 不放过、跨日归属、并发。"

这些测试对应 02-runtime-contract §4 与 06 预注册的 H04。
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from ci.v3.budget import BudgetExceeded, BudgetGateway

DAY = "2026-12-08"
LIMIT = 1_000_000


@pytest.fixture()
def gw(tmp_path: Path) -> BudgetGateway:
    g = BudgetGateway(tmp_path / "budget.db")
    g.set_limit(DAY, LIMIT)
    return g


def test_reserve_then_settle_releases_difference(gw: BudgetGateway) -> None:
    res = gw.reserve(DAY, est_input=10_000, max_output=5_000)
    assert res.reserved == 15_000
    assert gw.remaining(DAY) == LIMIT - 15_000

    out = gw.settle(res, input_tokens=8_000, output_tokens=2_000)
    assert out["charged"] == 10_000
    assert out["released"] == 5_000
    assert gw.remaining(DAY) == LIMIT - 10_000


def test_reservation_blocks_overcommit_before_call(gw: BudgetGateway) -> None:
    """未结算的预留继续占额度：并发/挂死都不能突破上限。"""
    gw.reserve(DAY, est_input=900_000, max_output=50_000)
    with pytest.raises(BudgetExceeded) as exc:
        gw.reserve(DAY, est_input=40_000, max_output=20_000)
    assert "额度不足" in str(exc.value)


def test_missing_usage_charges_reserved(gw: BudgetGateway) -> None:
    """供应商没给 usage → 按预留额全额计入，状态 unknown，不允许"没数据就不算"。"""
    res = gw.reserve(DAY, est_input=100_000, max_output=50_000)
    out = gw.settle(res, input_tokens=None, output_tokens=None, cost_basis="unknown")
    assert out["status"] == "unknown"
    assert out["charged"] == 150_000
    assert gw.remaining(DAY) == LIMIT - 150_000


def test_failed_call_is_still_charged(gw: BudgetGateway) -> None:
    """调用失败也要记：否则重试循环会漏账。"""

    def boom() -> dict:
        raise RuntimeError("provider down")

    with pytest.raises(RuntimeError):
        gw.call(DAY, boom, est_input=20_000, max_output=10_000)
    spent, held = gw.used(DAY)
    assert spent == 30_000 and held == 0


def test_retry_and_fallback_both_counted(gw: BudgetGateway) -> None:
    for _ in range(3):
        gw.call(DAY, lambda: {"input_tokens": 5_000, "output_tokens": 1_000,
                              "model": "deepseek-v4-pro"},
                est_input=6_000, max_output=2_000)
    spent, _ = gw.used(DAY)
    assert spent == 18_000
    rep = gw.report(DAY)
    assert rep["models"]["deepseek-v4-pro"]["calls"] == 3


def test_cross_midnight_attributes_to_creation_day(gw: BudgetGateway) -> None:
    """跨午夜未结调用按创建日归属，不漂到次日。"""
    gw.set_limit("2026-12-09", LIMIT)
    res = gw.reserve(DAY, est_input=100_000, max_output=0)
    gw.settle(res, input_tokens=90_000, output_tokens=0)     # 结算发生在"次日"
    assert gw.used(DAY)[0] == 90_000
    assert gw.used("2026-12-09") == (0, 0)


def test_no_limit_means_no_calls(gw: BudgetGateway) -> None:
    """没设额度不等于无限额：直接拒绝外呼。"""
    with pytest.raises(BudgetExceeded):
        gw.reserve("2026-12-10", est_input=1, max_output=1)


def test_double_settle_rejected(gw: BudgetGateway) -> None:
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    gw.settle(res, input_tokens=500, output_tokens=500)
    with pytest.raises(ValueError):
        gw.settle(res, input_tokens=500, output_tokens=500)


def test_concurrent_reserves_never_exceed_limit(gw: BudgetGateway) -> None:
    """并发预留：只有能装下的那些成功，总占用不超上限。"""
    ok, failed = [], []

    def worker() -> None:
        try:
            ok.append(gw.reserve(DAY, est_input=100_000, max_output=0).id)
        except BudgetExceeded:
            failed.append(1)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(ok) == 10 and len(failed) == 10          # 100 万 / 10 万
    _, held = gw.used(DAY)
    assert held == LIMIT


def test_pools_are_independent(gw: BudgetGateway) -> None:
    """交易保底池与自主研究池分开：研究花光不影响交易。"""
    gw.set_limit(DAY, 200_000, pool="trade")
    gw.call(DAY, lambda: {"input_tokens": 900_000, "output_tokens": 0},
            est_input=900_000, max_output=0)
    assert gw.remaining(DAY, pool="trade") == 200_000