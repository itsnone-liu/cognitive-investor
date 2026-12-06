"""BudgetedRouter：让现有 ModelRouter 的调用链也走单一预算出口。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.v3.budget import BudgetGateway, BudgetExceeded
from ci.v3.budgeted_router import BudgetedRouter

DAY = "2026-12-08"


class _Rec:
    def __init__(self, p: int, c: int, target: str) -> None:
        self.prompt_tokens, self.completion_tokens, self.target = p, c, target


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


def test_fallback_records_all_counted(gw: BudgetGateway) -> None:
    """一次逻辑调用内部 fallback 两次 → 三次 usage 全部求和记账。"""
    br = BudgetedRouter(gw, _Router([_Rec(10_000, 2_000, "tp-pro"),
                                     _Rec(9_000, 1_500, "bailian-pro")]))
    br.complete(DAY, [{"role": "user", "content": "hi"}], est_input=12_000, max_output=4_000)
    spent, held = gw.used(DAY)
    assert spent == 22_500 and held == 0


def test_failed_call_charged_at_reserved(gw: BudgetGateway) -> None:
    br = BudgetedRouter(gw, _Router([], fail=True))
    with pytest.raises(RuntimeError):
        br.complete(DAY, [], est_input=50_000, max_output=1_000)
    spent, held = gw.used(DAY)
    assert spent == 51_000 and held == 0        # 失败按预留额计，不留漏洞


def test_budget_exhausted_prevents_dispatch(gw: BudgetGateway) -> None:
    gw.set_limit(DAY, 10_000)
    router = _Router([_Rec(1, 1, "x")])
    br = BudgetedRouter(gw, router)
    with pytest.raises(BudgetExceeded):
        br.complete(DAY, [], est_input=20_000, max_output=100)
    assert router.calls == 0                    # 没预留成功就不许外呼


def test_pool_separation(gw: BudgetGateway) -> None:
    gw.set_limit(DAY, 5_000, pool="trade")
    br = BudgetedRouter(gw, _Router([_Rec(3_000, 0, "x")]), pool="default")
    br.complete(DAY, [], est_input=3_100, max_output=0)
    assert gw.remaining(DAY, pool="trade") == 5_000