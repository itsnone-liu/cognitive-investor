"""缓存命中的 token 必须计入预算（2026-12-12 实测发现的漏记）。

## 问题

DSH 的 `TokenUsage` 里三个输入相关字段是**互斥**的
（`dsh-llm/lib/types/types.d.ts:155-157`）：

> "Counts are DISJOINT: `inputTokens` is uncached input only;
>  cached input is reported separately as `cacheReadTokens`/`cacheWriteTokens`
>  (billed input = sum of the three)."

而结算原来只算 `input + output` ⇒ **缓存命中的输入整段被丢掉**。

实测（小白马 alpha，真实调用）：
```
{inputTokens: 58, outputTokens: 3, totalTokens: 10557, cacheReadTokens: 10496}
```
旧口径只记 61 ⇒ 偏差比 0.017（少记约 170 倍）。

⇒ 后果是**预算形同虚设**：额度按错误的（极小的）数扣，
真实的 provider 消耗没人管。

## 这些测试锁住

1. 缓存命中的 token 必须计入 charged。
2. "有没有 usage" 的判据要包含缓存命中（全缓存命中的调用不是"没 usage"）。
3. `deviations` 里要单独记 cache_tokens（校准时能分开看）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ci.v3.budget import BudgetGateway

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-12"


@pytest.fixture()
def gw(tmp_path: Path) -> BudgetGateway:
    g = BudgetGateway(tmp_path / "b.db")
    g.set_limit(DAY, 1_000_000)
    return g


def test_cache_read_tokens_are_charged(gw: BudgetGateway) -> None:
    """缓存命中的 token 必须计入 charged。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    out = gw.settle(res, input_tokens=58, output_tokens=3,
                    cache_tokens=10_496, provider="glm", model="glm-5.3")
    # 58 + 3 + 10496 = 10557
    assert out["charged"] == 10_557
    spent, held = gw.used(DAY)
    assert spent == 10_557
    assert held == 0


def test_cache_write_tokens_are_charged(gw: BudgetGateway) -> None:
    """缓存写入也算输入计量。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    out = gw.settle(res, input_tokens=100, output_tokens=10, cache_tokens=500)
    assert out["charged"] == 610


def test_no_cache_unchanged(gw: BudgetGateway) -> None:
    """没有缓存时行为不变。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    out = gw.settle(res, input_tokens=8_000, output_tokens=2_000)
    assert out["charged"] == 10_000


def test_cache_tokens_recorded_in_deviations(gw: BudgetGateway) -> None:
    """deviations 里单独记 cache_tokens（校准时能分开看）。"""
    res = gw.reserve(DAY, est_input=1_000, max_output=1_000)
    gw.settle(res, input_tokens=58, output_tokens=3, cache_tokens=10_496,
              provider="glm", model="glm-5.3")
    row = gw._conn.execute(
        "SELECT cache_tokens, reserved, charged, ratio FROM deviations").fetchone()
    assert row["cache_tokens"] == 10_496
    assert row["reserved"] == 2_000
    assert row["charged"] == 10_557


def test_migration_adds_cache_tokens_column(tmp_path: Path) -> None:
    """既有库（没有 cache_tokens 列）要能被补上。"""
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE deviations(id TEXT PRIMARY KEY, reservation_id TEXT NOT NULL,"
        " day TEXT NOT NULL, pool TEXT NOT NULL, provider TEXT, model TEXT, purpose TEXT,"
        " reserved INTEGER NOT NULL, charged INTEGER NOT NULL, deviation INTEGER NOT NULL,"
        " ratio REAL, est_input INTEGER, max_output INTEGER, breakdown TEXT,"
        " created_at TEXT NOT NULL)")
    conn.commit()
    conn.close()

    gw = BudgetGateway(db)
    cols = {r["name"] for r in gw._conn.execute("PRAGMA table_info(deviations)")}
    assert "cache_tokens" in cols, "迁移必须补上 cache_tokens 列"


def test_cli_settle_accepts_cache_tokens(tmp_path: Path) -> None:
    """CLI 的 settle 接受 --cache-tokens 并计入。"""
    db = tmp_path / "b.db"
    env = {**os.environ, "CI_BUDGET_DB": str(db)}

    def run(*args: str):
        p = subprocess.run([sys.executable, "-m", "ci.v3.budget_cli", *args],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, json.loads(p.stdout.strip())

    run("set-limit", "--day", DAY, "--limit-tokens", "100000")
    _, out = run("reserve", "--day", DAY, "--est-input", "1000", "--max-output", "1000")
    rid = out["reservation_id"]
    code, out = run("settle", "--reservation-id", rid,
                    "--input-tokens", "58", "--output-tokens", "3",
                    "--cache-tokens", "10496")
    assert code == 0
    assert out["charged"] == 10_557
