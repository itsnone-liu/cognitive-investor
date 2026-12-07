"""预算记账的保守性测试（2026-12-07）。

背景：`budget.py` 的 docstring 写"宁可高估，不许漏记"，但 `budgeted_router`
把每次 fallback 的 usage 求和后按 `settled` 记账——其中超时/网络失败的那层
供应商根本没给 usage，它的真实消耗被当成 0 抹掉了。这与设计意图直接矛盾。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.budget import BudgetGateway, BudgetExceeded
from ci.v3.budgeted_router import BudgetedRouter

DAY = "2026-12-08"


class _Rec:
    """模拟 router 的一条 CallRecord。"""

    def __init__(self, p: int, c: int, target: str, ok: bool = True) -> None:
        self.prompt_tokens, self.completion_tokens = p, c
        self.target, self.ok = target, ok


class _Completion:
    model = "deepseek-v4-pro"


class _Router:
    def __init__(self, records, fail: bool = False) -> None:
        self.records, self.fail = records, fail
        self.calls = 0

    def complete(self, messages, tools=None, **kw):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return _Completion(), self.records


@pytest.fixture()
def gw(tmp_path: Path) -> BudgetGateway:
    g = BudgetGateway(tmp_path / "b.db")
    g.set_limit(DAY, 1_000_000)
    return g


def test_partial_missing_usage_is_marked_unknown(gw: BudgetGateway) -> None:
    """有一层没给 usage → 状态必须是 unknown，不能是 settled。"""
    br = BudgetedRouter(gw, _Router([_Rec(10_000, 2_000, "tp-pro"),
                                     _Rec(0, 0, "bailian-pro", ok=False)]))
    br.complete(DAY, [{"role": "user", "content": "hi"}],
                est_input=12_000, max_output=4_000)
    row = gw._conn.execute(
        "SELECT status,spent FROM reservations ORDER BY created_at DESC LIMIT 1").fetchone()
    assert row["status"] == "unknown", f"缺 usage 却标成了 {row['status']}"


def test_partial_missing_usage_is_not_undercounted(gw: BudgetGateway) -> None:
    """缺 usage 的那次不能被当成 0——总额必须高于已知部分。"""
    br = BudgetedRouter(gw, _Router([_Rec(10_000, 2_000, "tp-pro"),
                                     _Rec(0, 0, "bailian-pro", ok=False)]))
    br.complete(DAY, [{"role": "user", "content": "hi"}],
                est_input=12_000, max_output=4_000)
    spent, held = gw.used(DAY)
    assert held == 0
    assert spent > 12_000, f"缺 usage 的那次被当成 0 抹掉了（spent={spent}）"
    assert spent <= 16_000, "保守上界不应超过预留额"


def test_all_known_usage_still_settles(gw: BudgetGateway) -> None:
    """全部拿到 usage → 正常 settled，不受影响。"""
    br = BudgetedRouter(gw, _Router([_Rec(10_000, 2_000, "tp-pro"),
                                     _Rec(9_000, 1_500, "bailian-pro")]))
    br.complete(DAY, [{"role": "user", "content": "hi"}], est_input=12_000, max_output=4_000)
    spent, held = gw.used(DAY)
    assert spent == 22_500 and held == 0
    row = gw._conn.execute(
        "SELECT status FROM reservations ORDER BY created_at DESC LIMIT 1").fetchone()
    assert row["status"] == "settled"


def test_settle_partial_directly(gw: BudgetGateway) -> None:
    """settle_partial 的记账语义：已知 + 未知层 × 单层上界，且不释放差额。"""
    res = gw.reserve(DAY, 10_000, 4_000)
    out = gw.settle_partial(res, known_input=3_000, known_output=1_000, unknown_count=1)
    assert out["status"] == "unknown"
    assert out["charged"] > 4_000
    assert out["released"] == 0
    spent, held = gw.used(DAY)
    assert spent == out["charged"] and held == 0


def test_settle_partial_zero_unknown_is_normal_settle(gw: BudgetGateway) -> None:
    res = gw.reserve(DAY, 10_000, 4_000)
    out = gw.settle_partial(res, known_input=3_000, known_output=1_000, unknown_count=0)
    assert out["status"] == "settled" and out["charged"] == 4_000


def test_double_settle_rejected(gw: BudgetGateway) -> None:
    res = gw.reserve(DAY, 1_000, 1_000)
    gw.settle_partial(res, known_input=10, known_output=10, unknown_count=1)
    with pytest.raises(ValueError):
        gw.settle_partial(res, known_input=10, known_output=10, unknown_count=1)


def test_budget_exhausted_still_blocks_dispatch(gw: BudgetGateway) -> None:
    gw.set_limit(DAY, 10_000)
    router = _Router([_Rec(1, 1, "x")])
    br = BudgetedRouter(gw, router)
    with pytest.raises(BudgetExceeded):
        br.complete(DAY, [], est_input=20_000, max_output=100)
    assert router.calls == 0
