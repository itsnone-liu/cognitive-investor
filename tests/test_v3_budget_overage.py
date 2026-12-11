"""超发的记账与硬停（2026-12-12 用户指出的准确性问题）。

## 问题

预算是**估算**上界。实际消耗可能超过预留（估算偏低），
而 `settle()` 允许 `charged > reserved` ⇒ 已结算额可能超过当日上限。

⇒ 多进程并发测试证明了"预留事务不会超发"，
   但**没有**证明"真实消耗不超每日上限"。

## 这三条测试锁住的行为

1. 实际消耗超过预留 ⇒ **真实记账**（charged 就是实际值，不截断）。
2. 一旦已结算额超过上限 ⇒ **停止新增调用**（即使还有名义额度）。
3. 每次结算都留下偏差样本（reserved/charged/deviation/ratio），
   供按模型校准估算系数。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ci.v3.budget import BudgetExceeded, BudgetGateway

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-12"


@pytest.fixture()
def gw(tmp_path: Path) -> BudgetGateway:
    g = BudgetGateway(tmp_path / "budget.db")
    g.set_limit(DAY, 10_000)
    return g


def test_overage_is_charged_truthfully(gw: BudgetGateway) -> None:
    """实际消耗 > 预留 ⇒ 账上记实际值（不截断、不抹零）。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    assert res.reserved == 2_000
    out = gw.settle(res, input_tokens=5_000, output_tokens=3_000)
    assert out["charged"] == 8_000
    assert out["status"] == "settled"
    # 差额为负 = 实际超出预留
    assert out["released"] == -6_000
    spent, held = gw.used(DAY)
    assert spent == 8_000
    assert held == 0


def test_over_limit_stops_new_reservations(gw: BudgetGateway) -> None:
    """已结算额超过上限 ⇒ 停止新增调用。

    ⚠️ 注意"名义额度"与"真实超发"的区别：
    预留时按 `spent + held + need <= limit` 判断 ⇒ 正常情况下不会越上限。
    越上限只能发生在**结算时**（实际消耗 > 预留，即估算偏低）。
    """
    # 预留 6,000（6,000 + 0 <= 10,000，放行），实际结算 9,000（未越上限）
    res = gw.reserve(DAY, est_input=5_000, max_output=1_000)
    gw.settle(res, input_tokens=9_000, output_tokens=0)
    spent, _ = gw.used(DAY)
    assert spent == 9_000
    assert spent < 10_000, "此时还没越上限"

    # 再预留 500（9,000 + 500 <= 10,000，放行），实际结算 2,000 ⇒ 累计 11,000 > 10,000
    res2 = gw.reserve(DAY, est_input=400, max_output=100)
    gw.settle(res2, input_tokens=2_000, output_tokens=0)
    spent, _ = gw.used(DAY)
    assert spent > 10_000, "已用应超过上限"

    # ⇒ 新的预留必须被拒
    with pytest.raises(BudgetExceeded) as exc:
        gw.reserve(DAY, est_input=100, max_output=100)
    msg = str(exc.value)
    assert "已超上限" in msg, f"错误信息应说明是超发后停机：{msg}"
    assert "估算系数" in msg, "错误信息应提示估算可能偏低"


def test_nominal_credit_does_not_resume_after_overage(gw: BudgetGateway) -> None:
    """超发后，即使上限被调大，也要能恢复——但默认是停的。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    gw.settle(res, input_tokens=20_000, output_tokens=0)
    with pytest.raises(BudgetExceeded):
        gw.reserve(DAY, est_input=10, max_output=10)
    # 调大上限后恢复
    gw.set_limit(DAY, 50_000)
    r = gw.reserve(DAY, est_input=10, max_output=10)
    assert r.reserved == 20


def test_deviation_is_recorded_per_call(gw: BudgetGateway) -> None:
    """每次结算都留偏差样本。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000,
                     meta={"est_input": 1_000, "max_output": 1_000,
                           "purpose": None, "breakdown": {"totalChars": 6000}})
    gw.settle(res, input_tokens=1_500, output_tokens=500,
              provider="mock-a", model="mock-model-a")
    rows = gw._conn.execute(          # noqa: SLF001
        "SELECT reserved, charged, deviation, ratio, provider, model, breakdown"
        " FROM deviations").fetchall()
    assert len(rows) == 1
    r = rows[0]
    assert r["reserved"] == 2_000
    assert r["charged"] == 2_000
    assert r["deviation"] == 0
    assert r["provider"] == "mock-a"
    assert r["model"] == "mock-model-a"
    assert json.loads(r["breakdown"])["totalChars"] == 6000


def test_calibration_summarises_by_model(gw: BudgetGateway) -> None:
    """按模型汇总偏差——用来校准估算系数。"""
    for est, actual_in, actual_out in ((1_000, 1_000, 500), (1_000, 3_000, 500)):
        r = gw.reserve(DAY, est_input=est, max_output=1_000)
        gw.settle(r, input_tokens=actual_in, output_tokens=actual_out,
                  provider="mock-a", model="m-under")
    out = gw.calibration(DAY)
    m = out["models"]["mock-a/m-under"]
    assert m["samples"] == 2
    assert m["underestimated_rate"] == 0.5     # 一次实际超过预留
    assert m["median_ratio"] is not None


def test_cli_report_flags_over_limit(tmp_path: Path) -> None:
    """report 要显式标出超发状态。"""
    db = tmp_path / "b.db"
    env = {**os.environ, "CI_BUDGET_DB": str(db)}

    def run(*args: str):
        p = subprocess.run([sys.executable, "-m", "ci.v3.budget_cli", *args],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, json.loads(p.stdout.strip())

    run("set-limit", "--day", DAY, "--limit-tokens", "1000")
    code, out = run("reserve", "--day", DAY, "--est-input", "500", "--max-output", "500")
    rid = out["reservation_id"]
    # 结算成 2000（超上限 1000）
    run("settle", "--reservation-id", rid, "--input-tokens", "2000", "--output-tokens", "0")
    code, rep = run("report", "--day", DAY)
    assert rep["pools"]["default"]["over_limit"] is True
    assert rep["pools"]["default"]["over_by"] == 1000

    # 新的调用必须被拒
    code, out = run("reserve", "--day", DAY, "--est-input", "10", "--max-output", "10")
    assert code == 2
    assert "已超上限" in out["error"]


def test_cli_calibration_subcommand(tmp_path: Path) -> None:
    """calibration 子命令可用。"""
    db = tmp_path / "b.db"
    env = {**os.environ, "CI_BUDGET_DB": str(db)}

    def run(*args: str):
        p = subprocess.run([sys.executable, "-m", "ci.v3.budget_cli", *args],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, json.loads(p.stdout.strip())

    run("set-limit", "--day", DAY, "--limit-tokens", "100000")
    _, out = run("reserve", "--day", DAY, "--est-input", "1000", "--max-output", "1000")
    run("settle", "--reservation-id", out["reservation_id"],
        "--input-tokens", "1500", "--output-tokens", "500", "--model", "m1")
    code, cal = run("calibration", "--day", DAY)
    assert code == 0
    assert "?/m1" in cal["models"]
    assert cal["models"]["?/m1"]["samples"] == 1


def test_record_usage_is_counted_by_used(tmp_path) -> None:
    """`record_usage` 记的账要被 `used()` 算进去。

    ⚠️ 网关那一侧的消耗**没有预留**（钱已经花了），
    如果 `used()` 不认它，网关那道闸门就永远看不到消耗。
    """
    from ci.v3.budget import BudgetGateway

    gw = BudgetGateway(tmp_path / "b.db")
    gw.set_limit("2026-12-12", 1000)
    gw.record_usage("2026-12-12", input_tokens=300, output_tokens=20)
    spent, held = gw.used("2026-12-12")
    assert spent == 320, spent
    assert held == 0, held
