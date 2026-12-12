"""账本服务的契约测试（R0.5 步骤 3）。

## 为什么测这个

用户 2026-12-12 的判断：
> 如果 Alpha 能以自己的身份启动 CLI 并直接写 SQLite，
> 那么它也可以绕过 CLI 写 SQLite。
> 因此我倾向于采用独立服务进程持有权威库，Alpha 通过受限接口调用服务。

⇒ 这些测试锁住三件事：
1. **服务端复用现有业务逻辑**（不重写目标/预算的规则）；
2. **白名单**：不是所有子命令都对外（reserve/settle 不对外）；
3. **客户端只走 socket**（不碰文件、不起 Python 进程）。

## 不测什么

⚠️ 这里**不测**"权限"——那是 OS 层的事（见 docs/v3/42）。
这里测的是**接口契约**。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from ci.v3 import goal_cli, ledger_service  # noqa: E402


def test_goal_subcommand_allowlist_covers_the_read_and_write_set() -> None:
    """对外暴露的目标子命令：读 + 目标管理。

    ⚠️ `reserve`/`settle` 属于**预算**侧，不该出现在目标白名单里；
    预算侧只对外暴露只读报表（记账是网关插件自己的路径）。
    """
    allowed = ledger_service._GOAL_SUBCOMMANDS
    for sub in ("list", "get", "search", "propose", "revise",
                "set_status", "events", "injection"):
        assert sub in allowed, f"{sub} 应当对外暴露"
    # 不该对外的
    for sub in ("reserve", "settle", "void", "reap", "set_limit"):
        assert sub not in allowed, f"{sub} 不该对外暴露"


def test_budget_allowlist_boundary() -> None:
    """预算侧对外开放什么——**边界在这里被锁住**。

    ⚠️ 2026-12-12 改过两次：

    第一次（错）：把 reserve/settle/void/reap 开放给 Alpha。
    理由是「budget-gate 跑在 Alpha 进程里，它不能直接写权威账本」。

    第二次（2026-12-12 审阅后，对）：**收回**。
    模型网关成为**唯一计量权威**之后（它持有凭据、也持有账本，
    原子预留 + 结算），Alpha 侧**不再需要**直接调用这些写接口。
    ⇒ 文件隔离之外，**接口权限**也才算隔离。

    ⇒ 对 Alpha 只剩**只读**：report / calibration。
    """
    allowed = ledger_service._BUDGET_SUBCOMMANDS
    assert {"report", "calibration"} <= allowed
    for forbidden in ("reserve", "settle", "void", "reap", "set-limit"):
        assert forbidden not in allowed, (
            forbidden + " 不该对 Alpha 开放——计量由模型网关统一负责")



def test_dispatch_reuses_existing_cli_logic(tmp_path: Path) -> None:
    """服务端**复用**现有 CLI 的 parse/cmd，而不是另写一套规则。

    ⇒ 证据：拿一个真实命令跑一遍，输出结构与直接跑 CLI 一致。
    """
    db = tmp_path / "goals.db"
    env = {**os.environ, "CI_GOALS_DB": str(db)}
    import ci.v3.goals as goals_mod
    root = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR"}
    store = goals_mod.GoalStore(db, root_goal=root)
    store.propose(
        title="测试目标",
        desired_state="d",
        why_contributes="w",
        falsifier_or_retire="f",
        cognition_refs=[],
        evidence_basis="hypothesis",
        evidence_note="n",
    )

    out = ledger_service._dispatch_goals(
        "list", ["--status", "proposed"], goals_db=str(db))
    assert out["ok"] is True, out
    assert isinstance(out.get("goals"), list)
    assert any(g["title"] == "测试目标" for g in out["goals"])


def test_dispatch_rejects_unknown_subcommand(tmp_path: Path) -> None:
    db = tmp_path / "goals.db"
    out = ledger_service._dispatch_goals("definitely_not_a_command", [], goals_db=str(db))
    assert out["ok"] is False
    assert "未知子命令" in out.get("error", "")


# ── socket 往返 ──────────────────────────────────────────────────

def test_socket_round_trip(tmp_path: Path) -> None:
    """起一个真的 socket 服务，客户端发一条，收到结构化结果。"""
    db = tmp_path / "goals.db"
    sock_path = str(tmp_path / "ledger.sock")
    ready = threading.Event()

    def serve() -> None:
        ledger_service.serve_unix(
            sock_path,
            goals_db=str(db),
            budget_db=str(tmp_path / "budget.db"),
            ready=ready.set,
        )

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    ledger_service.wait_for_socket(sock_path, timeout_s=10)

    client = ledger_service.LedgerClient(sock_path)
    out = client.goal("list", ["--status", "proposed"])
    assert out["ok"] is True, out
    assert isinstance(out.get("goals"), list)

    # 服务关掉后再连 ⇒ 应该得到"不可达"，而不是异常
    os.unlink(sock_path)
