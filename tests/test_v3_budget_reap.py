"""held 预留的回收（2026-12-12 用户指出的泄漏）。

## 问题

预算网关的预留发生在**迭代开始时**；若那之后进程被杀掉（超时/kill/重启），
结算跑不到 ⇒ 预留永远停在 `held` ⇒ **额度被假占用**。

实测：小白马账本里挂着一笔 109,506 token 的 held 预留，calls=0
—— 请求根本没发出去，额度却被占着。

## 回收判据：进程存活，不是时间

用户明确指出：
> 不要简单地按时间自动释放预留额度，
> 因为相关模型请求可能已经发生并产生消耗。

⇒ 回收只在**持有者进程已死**时发生，且按**保守上界**结算
（`unknown` = 按预留额计入），不是 void（一分不扣）。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from ci.v3.budget import BudgetGateway

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-12"


def _reserve(gw: BudgetGateway, *, pid: int, host: str, amount: int = 1000):
    return gw.reserve(DAY, est_input=amount - 100, max_output=100,
                     meta={"owner_pid": pid, "owner_host": host,
                           "provider": "mock-a", "model": "m1"})


def test_dead_owner_is_reaped_at_upper_bound(tmp_path: Path) -> None:
    """持有者已死 ⇒ 回收，且按**预留额**计入（不是 0）。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(DAY, 100_000)
    # 一个几乎肯定不存在的 pid
    res = _reserve(gw, pid=999_999, host=socket.gethostname())
    assert res.reserved == 1000

    reaped = gw.reap_stale(day=DAY)
    assert len(reaped) == 1
    assert reaped[0]["id"] == res.id

    spent, held = gw.used(DAY)
    assert spent == 1000, "应按预留额（保守上界）计入"
    assert held == 0, "held 应被清掉"

    row = gw._conn.execute(
        "SELECT cost_basis FROM calls WHERE reservation_id=?", (res.id,)).fetchone()
    assert row["cost_basis"] == "reaped"
    rrow = gw._conn.execute(
        "SELECT status FROM reservations WHERE id=?", (res.id,)).fetchone()
    assert rrow["status"] == "unknown"


def test_live_owner_is_not_reaped(tmp_path: Path) -> None:
    """持有者还活着 ⇒ 不动（请求可能正在进行）。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(DAY, 100_000)
    res = _reserve(gw, pid=os.getpid(), host=socket.gethostname())
    assert gw.reap_stale(day=DAY) == []
    _, held = gw.used(DAY)
    assert held == 1000, "活着的持有者 ⇒ 预留继续占用"


def test_other_host_is_not_reaped(tmp_path: Path) -> None:
    """持有者在**别的机器** ⇒ 不动（本机判不了死活）。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(DAY, 100_000)
    _reserve(gw, pid=999_999, host="some-other-machine")
    assert gw.reap_stale(day=DAY) == []
    _, held = gw.used(DAY)
    assert held == 1000


def test_missing_owner_info_is_not_reaped(tmp_path: Path) -> None:
    """没有 pid / host ⇒ 不动（判不出来 ⇒ 保守）。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(DAY, 100_000)
    gw.reserve(DAY, est_input=900, max_output=100)          # 没有 meta
    assert gw.reap_stale(day=DAY) == []
    _, held = gw.used(DAY)
    assert held == 1000


def test_reap_does_not_double_count(tmp_path: Path) -> None:
    """回收过的预留不会被再回收（不会重复计入）。"""
    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit(DAY, 100_000)
    res = _reserve(gw, pid=999_999, host=socket.gethostname())
    assert len(gw.reap_stale(day=DAY)) == 1
    assert gw.reap_stale(day=DAY) == [], "已回收的不应再回收"
    spent, held = gw.used(DAY)
    assert spent == 1000 and held == 0
    n = gw._conn.execute(
        "SELECT count(*) FROM calls WHERE reservation_id=?", (res.id,)).fetchone()[0]
    assert n == 1, "不应产生重复的 calls 记录"


def test_cli_reap_subcommand(tmp_path: Path) -> None:
    """CLI 的 reap 子命令可用。"""
    db = tmp_path / "b.db"
    env = {**os.environ, "CI_BUDGET_DB": str(db)}

    def run(*args: str):
        p = subprocess.run([sys.executable, "-m", "ci.v3.budget_cli", *args],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, json.loads(p.stdout.strip())

    assert run("set-limit", "--day", DAY, "--limit-tokens", "100000")[0] == 0
    gw = BudgetGateway(db)
    gw.reserve(DAY, est_input=900, max_output=100,
               meta={"owner_pid": 999999, "owner_host": socket.gethostname()})
    code, out = run("reap", "--day", DAY)
    assert code == 0
    assert out["reaped"] == 1
