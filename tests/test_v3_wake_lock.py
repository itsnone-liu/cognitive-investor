"""预约锁的接管与回收（2026-12-12 实测踩到的"死进程锁死后续唤醒"）。

## 问题

一次被 timeout 杀掉的唤醒，预约锁**永久留在盘上**：

```
lock owner: {'pid': 9124, 'started_at': ..., 'host': 'MINGT', 'mode': 'reserve'}
⇒ pid 9124 已 DEAD，但锁还在
⇒ 之后每一次唤醒都被拒："已有自主回合在运行，不重复启动"
```

而实际上**没有任何回合在跑** ⇒ 自主性被一个死进程锁死了。

## 修法：预约 + 接管

1. `check` 拿预约锁（记 check 进程的 pid）；
2. **回合进程启动后用自己的 pid 接管**（`take_over()`）；
3. 回收判据回到"持有者进程是否还活着"：
   - `run` 模式 + 同机 + pid 已死 ⇒ 回收；
   - `reserve` 模式 ⇒ **不**按 pid 回收（check 进程马上要退出，
     回收会把活着的预约误杀 ⇒ 两个调度器同时开跑）。
"""
from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

import pytest

from ci.v3.wake import WakeBusy, WakeGate, _RunLock


@pytest.fixture()
def lock_path(tmp_path: Path) -> Path:
    return tmp_path / "run.lock"


def test_reserve_lock_not_reclaimed_by_pid(lock_path: Path) -> None:
    """reserve 模式：持有者（check 进程）pid 已死也不回收。

    因为 check 进程马上要退出——回收会把**活着的**预约误杀。
    """
    lock_path.mkdir(parents=True)
    (lock_path / "owner.json").write_text(
        json.dumps({"pid": 999999, "started_at": time.time(),
                    "host": socket.gethostname(), "mode": "reserve"}),
        encoding="utf-8")
    with pytest.raises(WakeBusy):
        _RunLock(lock_path).acquire(mode="reserve")


def test_dead_run_lock_is_reclaimed(lock_path: Path) -> None:
    """run 模式：持有者（回合进程）已死 ⇒ 回收。

    这就是"被 kill 的回合永久锁死后续唤醒"的修法。

    ⚠️ 2026-12-12 实测踩到：判据一度写成"请求者的模式"
    （`mode != "reserve"`）⇒ check（永远 reserve 模式）**从不**回收
    死掉的 run 模式锁 ⇒ 后续唤醒全被拒。
    ⇒ 判据必须看**持有者的模式**。
    """
    lock_path.mkdir(parents=True)
    (lock_path / "owner.json").write_text(
        json.dumps({"pid": 999999, "started_at": time.time(),
                    "host": socket.gethostname(), "mode": "run"}),
        encoding="utf-8")
    lock = _RunLock(lock_path)
    lock.acquire(mode="reserve")          # 不该抛（reserve 请求也要能回收 run 锁）
    assert lock.owner()["pid"] == os.getpid()
    lock.release()


def test_take_over_moves_holder_to_current_process(lock_path: Path) -> None:
    """接管：持有者从 check 进程换成回合进程，token 保留。"""
    lock = _RunLock(lock_path)
    lock.acquire(mode="reserve")
    token = lock.owner()["token"]
    assert lock.owner()["mode"] == "reserve"

    owner = lock.take_over()
    assert owner["pid"] == os.getpid()
    assert owner["mode"] == "run"
    assert owner["token"] == token, "token 必须保留（放锁时要用）"


def test_release_by_token_after_take_over(lock_path: Path) -> None:
    """接管后仍能凭 token 放锁（跨进程放锁的唯一凭据）。"""
    lock = _RunLock(lock_path)
    lock.acquire(mode="reserve")
    token = lock.owner()["token"]
    lock.take_over()
    lock.release(token)
    assert lock.owner() is None


def test_take_over_refuses_when_already_taken(lock_path: Path) -> None:
    """已被别的回合接管 ⇒ 不许再接管（那意味着真有回合在跑）。"""
    lock = _RunLock(lock_path)
    lock.acquire(mode="reserve")
    lock.take_over()
    other = _RunLock(lock_path)
    with pytest.raises(WakeBusy):
        other.take_over()


def test_take_over_without_lock_fails(lock_path: Path) -> None:
    """没有锁 ⇒ 接管失败（不能凭空造一个）。"""
    with pytest.raises(WakeBusy):
        _RunLock(lock_path).take_over()


def test_dead_run_lock_does_not_block_next_wake(tmp_path: Path) -> None:
    """端到端：上轮被 kill（run 模式锁留在盘上）⇒ 下轮能唤醒。"""
    lock_path = tmp_path / "run.lock"
    lock_path.mkdir(parents=True)
    (lock_path / "owner.json").write_text(
        json.dumps({"pid": 999999, "started_at": time.time() - 10,
                    "host": socket.gethostname(), "mode": "run"}),
        encoding="utf-8")
    from ci.v3.budget import BudgetGateway
    budget = tmp_path / "b.db"
    gw = BudgetGateway(budget)
    gw.set_limit("2026-12-12", 1_000_000)

    gate = WakeGate(goals_db=tmp_path / "g.db", budget_db=budget,
                    lock_path=lock_path,
                    root_goal={"id": "improve_long_term_net_return"})
    d = gate.check(day="2026-12-12")
    assert d.ok, f"上轮被 kill 不应挡住本轮：{d.reason}"
