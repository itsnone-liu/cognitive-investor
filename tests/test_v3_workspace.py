"""工作区骨架：幂等初始化、配置不被覆盖、影子账户、预算池。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from ci.v3.workspace import Workspace, init_workspace


@pytest.fixture()
def ws(tmp_path: Path) -> Workspace:
    return init_workspace(tmp_path / "v3", secret="s" * 32)


def test_layout_and_idempotent(ws: Workspace) -> None:
    for p in (ws.config_path, ws.budget_db, ws.stage_db, ws.mailbox_db,
              ws.shadow_db, ws.work_dir, ws.log_dir):
        assert p.exists(), p
    again = init_workspace(ws.root, secret="s" * 32)      # 第二次不炸
    assert again.config_path == ws.config_path


def test_config_not_overwritten(ws: Workspace) -> None:
    """配置是实验条件：已存在时不得覆盖（否则改过的阈值会被悄悄回滚）。"""
    cfg = ws.load()
    assert cfg["budget"]["daily_tokens"] == 50_000_000
    assert cfg["root_goal"]["aspiration"] and "平均无风险利率" in cfg["root_goal"]["aspiration"]

    raw = ws.config_path.read_text(encoding="utf-8")
    assert "50000000" in raw          # yaml dump 不带下划线
    text = raw.replace("50000000", "7")
    import os
    os.chmod(ws.config_path, 0o644)                       # 模拟人工修改
    ws.config_path.write_text(text, encoding="utf-8")

    init_workspace(ws.root, secret="s" * 32)
    assert ws.load()["budget"]["daily_tokens"] == 7        # 保留人工值


def test_shadow_account_created_once(ws: Workspace) -> None:
    broker = ws.shadow_broker()
    acct = ws.load()["shadow"]["account"]
    assert broker.state(acct)["cash"] == 1_000_000
    init_workspace(ws.root, secret="s" * 32)               # 不应重复建户而报错
    assert len([r for r in broker._conn.execute("SELECT id FROM accounts")]) == 1


def test_budget_pools_from_config(ws: Workspace) -> None:
    gw = ws.budget()
    day = date.today().isoformat()
    assert gw.limit(day, "default") == 49_000_000
    assert gw.limit(day, "trade") == 1_000_000
    assert gw.remaining(day, "trade") == 1_000_000


def test_stage_token_service_ready(ws: Workspace) -> None:
    svc = ws.stage_tokens("s" * 32)
    tok = svc.issue(acct="alpha", trade_date="2026-12-08", stage="pre_market", task_id="t1")
    data = svc.verify(tok, acct="alpha", trade_date="2026-12-08",
                      stage="pre_market", order_type="open")
    assert data["channel"] == "open"