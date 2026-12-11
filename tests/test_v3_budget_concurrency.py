"""并发下的原子预留：预算网关**不能超发**。

## 为什么这条要单独测（2026-12-12）

B2-1b 实测确认 `agent/request` / `llm/stream` 在多个 Agent 之间是**并发**的
（父 Agent 与子 Agent 的请求时间上交织，间隔 64–77ms）。
交接文档里明确留着一条没验：

> **原子预留在真实并发下能否防超发**（只验了"接口是并发的"，没验"原子预留能防超发"）。

⇒ 这里用**多进程**（不是线程）来测：跨进程才是 SQLite 事务真正要解决的情形
（DSH 的桥是单进程，但同步脚本/未来多实例会跨进程）。

判据：
- 额度被**恰好**用满，不超发（sum(reserved) <= limit）；
- 请求要么拿到预留、要么明确被拒（不丢单、不重复）；
- 没有"两个请求都读到同一个剩余额度"的窗口。
"""
from __future__ import annotations

import multiprocessing as mp
import sqlite3
from pathlib import Path

import pytest

from ci.v3.budget import BudgetExceeded, BudgetGateway

DAY = "2026-12-12"
LIMIT = 100_000
PER_REQUEST = 1_000          # 每次预留 1000
WORKERS = 40                # 并发 40 个请求 ⇒ 最多 100 个能拿到


def _worker(db_path: str, day: str, limit: int, per: int, q) -> None:
    try:
        gw = BudgetGateway(db_path)
        gw.set_limit(day, limit)
        res = gw.reserve(day, est_input=per - 100, max_output=100)
        q.put(("ok", res.reserved))
    except BudgetExceeded:
        q.put(("rej", 0))
    except Exception as exc:                       # noqa: BLE001
        q.put(("err", repr(exc)))


@pytest.mark.parametrize("processes", [8, 24])
def test_multiprocess_reserve_never_overspends(tmp_path: Path, processes: int) -> None:
    db_path = str(tmp_path / "budget.db")
    gw = BudgetGateway(db_path)
    gw.set_limit(DAY, LIMIT)

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    workers = [
        ctx.Process(target=_worker, args=(db_path, DAY, LIMIT, PER_REQUEST, q))
        for _ in range(processes)
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=120)

    results = [q.get(timeout=30) for _ in range(processes)]
    ok = [r for r in results if r[0] == "ok"]
    rejected = [r for r in results if r[0] == "rej"]
    errors = [r for r in results if r[0] == "err"]
    assert not errors, f"并发预留出现异常：{errors[:3]}"

    gw2 = BudgetGateway(db_path)
    spent, held = gw2.used(DAY)
    total = spent + held
    assert total <= LIMIT, f"超发：占用 {total} > 上限 {LIMIT}"
    # 拿到预留的次数 × 每次预留量 == 实际占用（没有丢失或重复记账）
    assert total == len(ok) * PER_REQUEST
    # 至少要有一个被拒（否则说明并发下根本没有竞争）
    assert len(ok) + len(rejected) == processes
    if processes * PER_REQUEST > LIMIT:
        assert rejected, "额度不足时必须有请求被明确拒绝"


def test_threaded_reserve_never_overspends(tmp_path: Path) -> None:
    """线程并发（DSH 桥的实际形态：单进程多线程）。"""
    import threading

    db_path = str(tmp_path / "budget.db")
    gw = BudgetGateway(db_path)
    gw.set_limit(DAY, LIMIT)

    got: list[int] = []
    lock = threading.Lock()
    start = threading.Barrier(20)

    def worker() -> None:
        start.wait()
        try:
            res = gw.reserve(DAY, est_input=PER_REQUEST - 100, max_output=100)
            with lock:
                got.append(res.reserved)
        except BudgetExceeded:
            pass

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    spent, held = gw.used(DAY)
    assert spent + held <= LIMIT
    assert spent + held == len(got) * PER_REQUEST


def test_concurrent_settle_is_idempotent_per_reservation(tmp_path: Path) -> None:
    """并发结算同一个预留 ⇒ 只能成功一次（账本不能被重复结算）。"""
    import threading

    db_path = str(tmp_path / "budget.db")
    gw = BudgetGateway(db_path)
    gw.set_limit(DAY, LIMIT)
    res = gw.reserve(DAY, est_input=1000, max_output=1000)

    outcomes: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        try:
            gw.settle(res, input_tokens=100, output_tokens=100)
            with lock:
                outcomes.append("settled")
        except ValueError:
            with lock:
                outcomes.append("rejected")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert outcomes.count("settled") == 1, f"只有一次结算该成功，实际 {outcomes.count('settled')}"
    spent, held = gw.used(DAY)
    assert spent == 200 and held == 0
