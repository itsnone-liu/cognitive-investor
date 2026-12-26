"""本机 V3 工作区骨架：目录、配置、影子账户、四本库。

一次 init 建齐（幂等，不覆盖已有配置——配置是实验条件，改动必须留痕）：

    <root>/
      config/v3.yaml          只读实验配置（根目标/额度/通道/令牌 TTL）
      data/budget.db          预算网关
      data/stage.db           阶段令牌
      data/mailbox.db         outbox / inbox
      shadow/shadow.db        影子账本（alpha-shadow 账户，只对比不下真单）
      shadow/cognition.db     影子认知库（A 的隔离实例）
      work/                   研究隔离工作区（代码、只读数据）
      logs/                   runtime 日志

影子账户的意义（05-migration-plan P1-4）：在把下单指向真账户之前，先用
`alpha-shadow` 跑同一套决策，比对"如果真下单会怎样"，避免直接污染实验账户。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ci.broker.paper import Broker
from ci.config import BrokerConfig
from ci.v3.budget import BudgetGateway
from ci.v3.outbox import Outbox
from ci.v3.stage_token import StageTokenService

DEFAULT_CONFIG: dict[str, Any] = {
    "root_goal": {
        # 用户 2026-12-26：盈利必须显著超过平均无风险利率；正收益本身不够
        "id": "improve_long_term_net_return",
        "metric": "net_NAV_CAGR",
        "aspiration": "盈利不是正收益：长期风险调整后净收益必须显著超过同等期限的平均无风险利率（银行存款/货币基金等基准），否则不算盈利",
        "account": "alpha",
        "constraints_ref": "02-runtime-contract@v0.1",
    },
    "budget": {
        "daily_tokens": 50_000_000,
        "pools": {"default": 49_000_000, "trade": 1_000_000},
        "day_boundary_tz": "Asia/Shanghai",
    },
    "trading": {
        "stages": {"pre_market": "open", "noon": "pm_open", "tail": "close"},
        "max_orders_per_stage": 3,
        "stage_token_ttl_minutes": 30,
    },
    # 2026-12-25 用户裁定 B（aq_ed8def165d）：试探单记入 alpha 并打 is_probe
    # 标记；根指标 net_NAV_CAGR（按 alpha NAV）包含 probe；分账仅作归因口径。
    "probe": {"account": "alpha", "tag": "is_probe",
              "root_metric_includes_probe": True,
              "max_nav_pct_per_order": 0.01,
              "max_nav_pct_total": 0.05, "min_lots": 1},
    # 2026-12-26 用户裁定 A（aq_00c3b5331d）：现金等价物白名单（执行点
    # ci/broker/paper.py；本模板与 trading-policy.yaml 同步）。
    "cash_management": {"enabled": True, "account": "alpha",
                        "instruments": ["sh511360", "sh511880"],
                        "exempt_from_position_cap": True,
                        "exempt_from_gross_cap": True,
                        "max_nav_pct": None},
    "feishu": {"chat_id": "oc_c034ac4717eb5346ad7558c83f3a9d17",
               "name": "股票agent", "daily_nonurgent_limit": 3},
    "shadow": {"account": "alpha-shadow", "initial_cash": 1_000_000},
}


@dataclass
class Workspace:
    root: Path
    config_path: Path
    budget_db: Path
    stage_db: Path
    mailbox_db: Path
    shadow_db: Path
    shadow_cognition_db: Path
    work_dir: Path
    log_dir: Path

    def load(self) -> dict[str, Any]:
        return yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}

    # 便捷构造（都是同一个根下的库，测试里可直接用）
    def budget(self) -> BudgetGateway:
        return BudgetGateway(self.budget_db)

    def stage_tokens(self, secret: str | bytes) -> StageTokenService:
        return StageTokenService(self.stage_db, secret)

    def mailbox(self) -> Outbox:
        return Outbox(self.mailbox_db)

    def shadow_broker(self) -> Broker:
        return Broker(self.shadow_db, BrokerConfig())


def init_workspace(root: str | Path, *, secret: str | bytes | None = None) -> Workspace:
    """建目录与库。已存在则复用；**不覆盖** v3.yaml 与已有账户。"""
    base = Path(root).expanduser()
    ws = Workspace(
        root=base,
        config_path=base / "config" / "v3.yaml",
        budget_db=base / "data" / "budget.db",
        stage_db=base / "data" / "stage.db",
        mailbox_db=base / "data" / "mailbox.db",
        shadow_db=base / "shadow" / "shadow.db",
        shadow_cognition_db=base / "shadow" / "cognition.db",
        work_dir=base / "work",
        log_dir=base / "logs",
    )
    for d in (ws.config_path.parent, ws.budget_db.parent, ws.shadow_db.parent,
              ws.work_dir, ws.log_dir):
        d.mkdir(parents=True, exist_ok=True)

    if not ws.config_path.exists():
        ws.config_path.write_text(
            yaml.safe_dump(DEFAULT_CONFIG, allow_unicode=True, sort_keys=False),
            encoding="utf-8")
        # 尽力而为的只读：root 会绕过权限位，真正的写保护在服务侧（02 §1）
        try:
            os.chmod(ws.config_path, 0o444)
        except OSError:
            pass

    cfg = ws.load()
    # 预算：按配置建当日额度（重复调用不覆盖历史，只更新上限）
    from datetime import date
    gw = ws.budget()
    day = date.today().isoformat()
    pools = (cfg.get("budget") or {}).get("pools") or {}
    for name, limit in pools.items():
        gw.set_limit(day, int(limit), pool=name)

    # 阶段令牌：库里需要有表；secret 由调用方给（不给则只建表）
    if secret:
        ws.stage_tokens(secret)

    # 邮箱
    ws.mailbox()

    # 影子账户
    shadow_cfg = cfg.get("shadow") or {}
    broker = Broker(ws.shadow_db, BrokerConfig(
        initial_cash=float(shadow_cfg.get("initial_cash", 1_000_000))))
    acct = shadow_cfg.get("account", "alpha-shadow")
    try:
        broker.create_account(acct, "影子账户（只对比，不下真单）")
    except ValueError:
        pass                                    # 已存在
    return ws


def config_is_frozen(ws: Workspace) -> bool:
    """配置是否处于只读位（root 下不构成硬保护，仅作提示）。"""
    mode = ws.config_path.stat().st_mode & 0o777
    return (mode & 0o222) == 0