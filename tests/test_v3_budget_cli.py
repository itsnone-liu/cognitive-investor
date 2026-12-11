"""B2-2 预算网关的账本侧契约测试。

对应 `ci/v3/budget_cli.py`——DSH 侧 `plugins/budget-gate.js` 通过 execFile
调用的那层 JSON CLI 契约。

这些测试锁住三件事：
1. **写操作必须显式指定库**（与目标库同一条纪律，2026-12-11 在 goals.db 上踩过）；
2. **结算的字段只能来自账本**（调用方只给 id，不给 day/pool/reserved）；
3. **失败按保守上界结算，不记 0**。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-12"


def run_cli(db: Path | None, *args: str, env_extra: dict | None = None):
    """跑一次 budget_cli，返回 (退出码, 解析后的 JSON)。"""
    env = {**os.environ}
    env.pop("CI_BUDGET_DB", None)
    if db is not None:
        env["CI_BUDGET_DB"] = str(db)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.budget_cli", *args],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60,
    )
    out = proc.stdout.strip()
    assert out, f"CLI 没有 stdout（stderr: {proc.stderr[:400]}）"
    return proc.returncode, json.loads(out)


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    p = tmp_path / "budget.db"
    code, _ = run_cli(p, "set-limit", "--day", DAY, "--limit-tokens", "100000")
    assert code == 0
    return p


def test_reserve_then_settle(db: Path) -> None:
    code, out = run_cli(db, "reserve", "--day", DAY,
                        "--est-input", "5000", "--max-output", "4096")
    assert code == 0 and out["ok"] is True
    assert out["reserved"] == 9096
    rid = out["reservation_id"]

    code, out = run_cli(db, "settle", "--reservation-id", rid,
                        "--input-tokens", "5222", "--output-tokens", "12",
                        "--provider", "mock-a", "--model", "mock-model-a")
    assert code == 0 and out["ok"] is True
    assert out["charged"] == 5234
    # ⚠️ 差额必须正确释放：reserved(9096) - charged(5234) = 3862。
    #    这条正是"结算字段必须来自账本"的判据——若调用方拼了一个
    #    reserved=0 的 Reservation，released 会变成负数。
    assert out["released"] == 3862


def test_settle_uses_ledger_fields_not_caller_fields(db: Path) -> None:
    """结算后的调用记录必须挂在**账本里的**那个池/那天上。"""
    _, out = run_cli(db, "reserve", "--day", DAY,
                     "--est-input", "1000", "--max-output", "1000")
    rid = out["reservation_id"]
    run_cli(db, "settle", "--reservation-id", rid,
            "--input-tokens", "500", "--output-tokens", "100",
            "--model", "m1")
    code, rep = run_cli(db, "report", "--day", DAY)
    assert code == 0
    assert rep["models"]["m1"]["calls"] == 1
    assert rep["pools"]["default"]["spent"] == 600


def test_usage_missing_charges_upper_bound(db: Path) -> None:
    """usage 缺失 ⇒ 按**预留额**计入，不记 0。"""
    _, out = run_cli(db, "reserve", "--day", DAY,
                     "--est-input", "2000", "--max-output", "3000")
    rid = out["reservation_id"]
    code, out = run_cli(db, "settle", "--reservation-id", rid, "--usage-missing")
    assert code == 0
    assert out["status"] == "unknown"
    assert out["charged"] == 5000          # == reserved
    assert out["released"] == 0            # 未知部分不释放

    code, rep = run_cli(db, "report", "--day", DAY)
    assert rep["pools"]["default"]["spent"] == 5000


def test_over_limit_denies_with_exit_code_two(db: Path) -> None:
    code, out = run_cli(db, "reserve", "--day", DAY,
                        "--est-input", "999999", "--max-output", "0")
    assert code == 2
    assert out["ok"] is False
    assert "额度不足" in out["error"]


def test_write_requires_explicit_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """写操作没显式指定库 ⇒ 拒绝执行（不许静默写进默认库）。"""
    monkeypatch.delenv("CI_BUDGET_DB", raising=False)
    env = {**os.environ}
    env.pop("CI_BUDGET_DB", None)
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.budget_cli", "set-limit",
         "--day", DAY, "--limit-tokens", "1000"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2
    out = json.loads(proc.stdout.strip())
    assert out["ok"] is False
    assert "CI_BUDGET_DB" in out["error"]


def test_unknown_reservation_rejected(db: Path) -> None:
    code, out = run_cli(db, "settle", "--reservation-id", "nope",
                        "--input-tokens", "1", "--output-tokens", "1")
    assert code == 2
    assert out["ok"] is False


def test_double_settle_rejected(db: Path) -> None:
    _, out = run_cli(db, "reserve", "--day", DAY,
                     "--est-input", "100", "--max-output", "100")
    rid = out["reservation_id"]
    assert run_cli(db, "settle", "--reservation-id", rid,
                   "--input-tokens", "10", "--output-tokens", "10")[0] == 0
    code, out2 = run_cli(db, "settle", "--reservation-id", rid,
                         "--input-tokens", "10", "--output-tokens", "10")
    assert code == 2
    assert out2["ok"] is False


def test_stdout_is_pure_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """stdout 必须只有 JSON——traceback 只能去 stderr。"""
    env = {**os.environ, "CI_BUDGET_DB": str(tmp_path / "b.db")}
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.budget_cli", "reserve", "--day", DAY],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2
    json.loads(proc.stdout.strip())          # 不抛 ⇒ stdout 是纯 JSON
    assert "Traceback" not in proc.stdout
