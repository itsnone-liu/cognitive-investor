"""模型网关作为**唯一计量权威**的契约测试。

对应 2026-12-12 审阅的 P0：
- P0-1 必须**原子预留**（不是"查一下再决定"）
- P0-2 **没建额度必须拒绝**（不放行）
- P0-3 **未知用量必须保守记账**（不按零）
- P0-4 **账本日每次现算**（不固定在启动时）
- 双重记账：网关与 DSH 侧**不能**各记一次
- 调用者认证：本地 HTTP 地址**不等于**身份认证
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ci.v3.budget import BudgetExceeded, BudgetGateway
from ci.v3.model_gateway import budget_day


# ── P0-4：账本日 ──────────────────────────────────────────────────

def test_budget_day_is_computed_per_request() -> None:
    """账本日必须**每次现算**——不能固定在服务启动那一刻。"""
    assert budget_day(datetime(2026, 12, 12, 4, 0, tzinfo=timezone.utc)) == "2026-12-12"
    # 跨过日界（UTC+8 的 16:00 = 次日 00:00）⇒ 换日
    assert budget_day(datetime(2026, 12, 12, 15, 59, tzinfo=timezone.utc)) == "2026-12-12"
    assert budget_day(datetime(2026, 12, 12, 16, 1, tzinfo=timezone.utc)) == "2026-12-13"


def test_budget_day_uses_configured_offset() -> None:
    moment = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)
    assert budget_day(moment, offset_hours=8) == "2026-12-13"
    assert budget_day(moment, offset_hours=0) == "2026-12-12"


# ── P0-2：没建额度 ⇒ 拒绝 ─────────────────────────────────────────

def test_gateway_refuses_when_no_limit_set(tmp_path: Path) -> None:
    """**没建额度 ⇒ 拒绝**，不许"交回 DSH 那道"。

    ⚠️ 网关存在的意义就是防止绕过 DSH ⇒ 放行等于没有闸门。
    """
    gw = BudgetGateway(tmp_path / "b.db")
    assert gw.limit(budget_day(), "default") <= 0
    with pytest.raises(BudgetExceeded):
        gw.reserve(budget_day(), est_input=100, max_output=100)


def test_gateway_guard_refuses_without_limit(tmp_path: Path) -> None:
    """网关的闸门本身也必须拒绝（不依赖调用方先检查）。"""
    from ci.v3.model_gateway import _BudgetGuard

    guard = _BudgetGuard(tmp_path / "b.db")
    with pytest.raises(BudgetExceeded):
        guard.reserve(budget_day(), 100, 100)


# ── P0-1：原子预留 ───────────────────────────────────────────────

def test_reservation_is_held_before_request_goes_out(tmp_path: Path) -> None:
    """预留必须**先于**请求发出 ⇒ 额度不够时请求根本没发出去。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(budget_day(), 1000)
    gw.reserve(budget_day(), est_input=800, max_output=100)
    spent, held = gw.used(budget_day(), "default")
    assert held == 900
    with pytest.raises(BudgetExceeded):
        gw.reserve(budget_day(), est_input=300, max_output=100)


def test_concurrent_reservations_do_not_overspend(tmp_path: Path) -> None:
    """并发预留**不能**双花（这是"查一下再决定"做不到的）。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(budget_day(), 1000)
    results: list[str] = []
    lock = threading.Lock()

    def attempt() -> None:
        try:
            gw.reserve(budget_day(), est_input=600, max_output=100)
            with lock:
                results.append("ok")
        except BudgetExceeded:
            with lock:
                results.append("refused")

    threads = [threading.Thread(target=attempt) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1, results
    assert results.count("refused") == 4, results


# ── P0-3：未知用量 ⇒ 保守记账 ────────────────────────────────────

def test_unknown_usage_is_billed_at_reserved_amount(tmp_path: Path) -> None:
    """usage 缺失 ⇒ 按**预留额**记账（状态 unknown），不按零。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(budget_day(), 10_000)
    res = gw.reserve(budget_day(), est_input=5000, max_output=500)
    gw.settle(res, input_tokens=None, output_tokens=None)
    spent, held = gw.used(budget_day(), "default")
    assert spent == 5500, spent
    assert held == 0, held


def test_gateway_settles_conservatively_when_usage_missing(tmp_path: Path) -> None:
    """网关侧的结算：usage 缺失 ⇒ 保守记账，不按零。"""
    from ci.v3.model_gateway import _BudgetGuard

    db = tmp_path / "b.db"
    gw = BudgetGateway(db)
    gw.set_limit(budget_day(), 10_000)
    guard = _BudgetGuard(db)
    res = guard.reserve(budget_day(), 4000, 400)
    guard.settle(res, input_tokens=None, output_tokens=None)
    spent, _ = gw.used(budget_day(), "default")
    assert spent == 4400, spent


# ── 双重记账：网关是唯一权威 ─────────────────────────────────────

def test_gateway_writes_one_reservation_per_request(tmp_path: Path) -> None:
    """网关记一次 ⇒ 账本里就**一条**预留/结算，不是两条。

    ⚠️ 之前的实现（网关自己 record_usage + DSH 侧 budget-gate 也 settle）
       会让同一次物理请求出现两条记录 ⇒ 总额虚高。
    """
    from ci.v3.model_gateway import _BudgetGuard

    db = tmp_path / "b.db"
    gw = BudgetGateway(db)
    gw.set_limit(budget_day(), 100_000)
    guard = _BudgetGuard(db)
    res = guard.reserve(budget_day(), 1000, 100)
    guard.settle(res, input_tokens=900, output_tokens=80)

    conn = sqlite3.connect(db)
    n_res = conn.execute("SELECT count(*) FROM reservations").fetchone()[0]
    n_calls = conn.execute("SELECT count(*) FROM calls").fetchone()[0]
    conn.close()
    assert n_res == 1, n_res
    assert n_calls == 1, n_calls
    spent, held = gw.used(budget_day(), "default")
    assert spent == 980, spent
    assert held == 0, held


# ── 调用者认证（审阅意见四）──────────────────────────────────────

def test_gateway_rejects_wrong_caller_token(tmp_path: Path, fake_upstream) -> None:
    """本地 HTTP 地址**不等于**调用者身份认证。

    ⚠️ 同机任何进程都能打这个端口 ⇒ 配了令牌就必须校验，
    否则"别的任务的模型消耗"也会记到 Alpha 的账上。
    """
    from conftest import post, start_gateway

    upstream, _seen = fake_upstream
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        "  test-prov:\n"
        f"    base_url: {upstream}\n"
        "    api_key_env: TEST_GW_KEY\n",
        encoding="utf-8")
    os.environ["TEST_GW_KEY"] = "k"
    try:
        db = tmp_path / "budget.db"
        BudgetGateway(db).set_limit(budget_day(), 100_000)
        port, stop = start_gateway(spec, db, caller_token="right-token")
        try:
            payload = {"model": "test-prov",
                       "messages": [{"role": "user", "content": "hi"}]}
            assert post(port, payload, token=None)[0] == 401
            assert post(port, payload, token="wrong")[0] == 401
            assert post(port, payload, token="right-token")[0] == 200
        finally:
            stop()
    finally:
        os.environ.pop("TEST_GW_KEY", None)


def test_gateway_without_token_accepts_any_caller(tmp_path: Path, fake_upstream) -> None:
    """没配令牌 ⇒ 不校验（单机单用户的旧行为）。"""
    from conftest import post, start_gateway

    upstream, _seen = fake_upstream
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        "  test-prov:\n"
        f"    base_url: {upstream}\n"
        "    api_key_env: TEST_GW_KEY\n",
        encoding="utf-8")
    os.environ["TEST_GW_KEY"] = "k"
    try:
        db = tmp_path / "budget.db"
        BudgetGateway(db).set_limit(budget_day(), 100_000)
        port, stop = start_gateway(spec, db)
        try:
            status, _ = post(port, {"model": "test-prov",
                                    "messages": [{"role": "user", "content": "hi"}]})
            assert status == 200, status
        finally:
            stop()
    finally:
        os.environ.pop("TEST_GW_KEY", None)


def test_gateway_reservation_records_owner_pid(tmp_path: Path) -> None:
    """网关的预留必须记 **owner_pid**——否则 reap 收不掉它。

    ⚠️ 2026-12-12 实测：网关预留没记 owner_pid ⇒ 一笔 122,273 token
    的预留永远停在 held ⇒ 额度被**假占用**。
    """
    from ci.v3.model_gateway import _BudgetGuard

    db = tmp_path / "b.db"
    gw = BudgetGateway(db)
    gw.set_limit(budget_day(), 100_000)
    guard = _BudgetGuard(db)
    guard.reserve(budget_day(), 1000, 100, meta={
        "source": "model-gateway", "owner_pid": os.getpid(), "owner_host": "test"})

    conn = sqlite3.connect(db)
    row = conn.execute("SELECT meta_json FROM reservations").fetchone()
    conn.close()
    assert row is not None
    import json as _json
    meta = _json.loads(row[0])
    assert meta.get("owner_pid") == os.getpid()
    assert meta.get("source") == "model-gateway"
