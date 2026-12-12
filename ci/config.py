"""配置加载。

设计原则：配置是实验条件的一部分，必须可版本化、可审计。
所有阈值/费率/模型版本都进配置文件，不写死在代码里。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _expand(value: Any) -> Any:
    """展开 ${ENV} 与 ~，支持嵌套结构。"""
    if isinstance(value, str):
        return os.path.expanduser(os.path.expandvars(value))
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


@dataclass
class ModelTarget:
    """一个可调用的模型端点（路由的一层）。"""
    name: str
    provider: str
    base_url: str
    model: str
    api_key_env: str
    api_key: str = ""
    context_window: int = 131072
    temperature: float | None = None
    max_tokens: int = 4096
    extra_body: dict = field(default_factory=dict)
    supports_tools: bool = True
    timeout_s: float = 180.0

    def resolve(self) -> "ModelTarget":
        if not self.api_key:
            self.api_key = os.environ.get(self.api_key_env, "")
        return self


@dataclass
class RouterConfig:
    targets: list[ModelTarget]
    max_attempts_per_target: int = 2
    backoff_base_s: float = 1.5
    rate_limit_wait_s: float = 60.0
    circuit_fail_threshold: int = 3
    circuit_cooldown_s: float = 300.0
    max_total_calls_per_task: int = 40
    max_cost_usd_per_day: float = 20.0


@dataclass
class BrokerConfig:
    initial_cash: float = 1_000_000.0
    max_position_pct: float = 0.15
    max_gross_pct: float = 0.80
    commission_rate: float = 0.00025
    min_commission: float = 5.0
    stamp_duty_sell: float = 0.0005
    transfer_fee: float = 0.00001
    slippage_bps: float = 5.0
    lot_size: int = 100
    price_limit_pct_main: float = 0.10
    price_limit_pct_star: float = 0.20
    price_limit_pct_gem: float = 0.20
    price_limit_pct_bj: float = 0.30
    drawdown_review_pct: float = 0.10
    drawdown_block_pct: float = 0.15


@dataclass
class GatewayConfig:
    base_url: str = "http://100.94.254.42:8770"
    token: str = ""
    timeout_s: float = 30.0


@dataclass
class AppConfig:
    env: str
    data_root: Path
    db_path: Path
    router: RouterConfig
    broker: BrokerConfig
    gateway: GatewayConfig
    timezone: str = "Asia/Shanghai"
    raw: dict = field(default_factory=dict)
    # ⚠️ 交易规则政策（唯一权威来源）。类型刻意写成 `Any`：
    #    `ci.v3.trading_policy` 不该被 `ci.config` 硬依赖（避免包初始化循环）。
    trading_policy: Any = None

    @property
    def evidence_dir(self) -> Path:
        return self.data_root / "evidence"

    @property
    def cognition_dir(self) -> Path:
        return self.data_root / "cognition"


SUBSCRIPTION_HOST = "token-plan.cn-beijing.maas.aliyuncs.com"
"""唯一允许的模型端点（Token-Plan 订阅）。按量端点一律不许出现，见 _assert_subscription_only。"""


def _assert_subscription_only(targets: list[ModelTarget], cfg_path: Path) -> None:
    """结构性禁按量计费：配置里只要出现一个非订阅端点，直接拒绝加载。

    为什么是硬失败而不是告警：按量端点一旦进路由，日常调用会静默把账记到按量余额上，
    等到发现时已经烧掉了——「静默」才是真正的风险，所以宁可起不来。
    """
    offenders = [f"{t.name} -> {t.base_url}" for t in targets if SUBSCRIPTION_HOST not in t.base_url]
    if offenders:
        raise ValueError(
            f"{cfg_path} 配置了非订阅（按量）端点，但 models.subscription_only=true；"
            f"只允许 {SUBSCRIPTION_HOST}。违规档位：{offenders}"
        )



def _load_trading_policy_for(cfg_path: Path):
    """为某个配置文件找到并读出交易规则政策。

    ⚠️ 政策文件路径的来源（**优先级从高到低**）：
      ① 环境变量 `CI_TRADING_POLICY`（运维显式指定，最高优先级）
      ② **`v3.yaml` 的 `trading_policy.path`**（用户决定的唯一权威引用）
      ③ 配置同目录的 `trading-policy.yaml`（默认名，兜底）

    ⚠️ 2026-12-12 审阅修正：之前是"同目录同名文件**优先**"，
    `v3.yaml` 的显式引用反而排在后面 ⇒ **"唯一权威"名不副实**
    （改配置目录里的同名文件就能换掉权威源，而 v3.yaml 还写着旧路径）。
    ⇒ 现在 **`v3.yaml` 的显式引用优先**。

    ⚠️ **读不到就抛**——不静默回退到代码默认值。
    （静默回退 = 又变成"代码里的默认值说了算"，政策文件就只是一张纸。）
    """
    from ci.v3.trading_policy import (  # 延迟导入：避免包初始化循环
        DEFAULT_POLICY_FILENAME,
        TradingPolicyError,
        load_policy,
        policy_path_from_v3,
    )

    env = os.environ.get("CI_TRADING_POLICY")
    if env:
        return load_policy(env)

    # ② `v3.yaml` 的显式引用优先（**唯一权威**的真正含义）
    v3 = Path(cfg_path).parent / "v3.yaml"
    if v3.exists():
        raw = yaml.safe_load(v3.read_text(encoding="utf-8")) or {}
        if (raw.get("trading_policy") or {}).get("path"):
            return load_policy(policy_path_from_v3(v3))

    # ③ 同目录默认名（兜底）
    sibling = Path(cfg_path).parent / DEFAULT_POLICY_FILENAME
    if sibling.exists():
        return load_policy(sibling)
    raise TradingPolicyError(
        f"找不到交易规则政策文件（{sibling} 不存在，{v3} 也没有）——"
        f"交易规则必须有唯一权威来源，不能回退到代码默认值")

def load(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path) if path else Path(os.environ.get("CI_CONFIG", ROOT / "config" / "default.yaml"))
    with open(cfg_path, "r", encoding="utf-8") as fh:
        raw = _expand(yaml.safe_load(fh))

    base = Path(raw.get("data_root", "~/ci-data"))

    targets = [ModelTarget(**t).resolve() for t in raw["models"]["targets"]]
    if raw["models"].get("subscription_only"):
        _assert_subscription_only(targets, cfg_path)
    router_raw = raw.get("router", {})
    router = RouterConfig(
        targets=targets,
        **{k: v for k, v in router_raw.items() if k in RouterConfig.__dataclass_fields__},
    )

    # ⚠️ 交易规则的**唯一权威**是 `trading-policy.yaml`
    #    （用户 2026-12-12 的决定：v3.yaml 引用的受保护交易规则配置）。
    #    ⇒ 这里**不用** raw["broker"] 当权威（那是配置里的重复副本，会漂移）；
    #      权威值从政策文件来。
    #    ⇒ 但政策文件路径由 `v3.yaml` 的 `trading_policy.path` 决定。
    policy = _load_trading_policy_for(cfg_path)
    broker = BrokerConfig(**{k: v for k, v in policy.broker_params().items()
                             if k in BrokerConfig.__dataclass_fields__})
    gw_raw = raw.get("gateway", {})
    gateway = GatewayConfig(**{k: v for k, v in gw_raw.items()
                               if k in GatewayConfig.__dataclass_fields__})
    if not gateway.token:
        gateway.token = os.environ.get(gw_raw.get("token_env", "CI_GATEWAY_TOKEN"), "")

    cfg = AppConfig(
        trading_policy=policy,
        env=raw.get("env", "dev"),
        data_root=base,
        db_path=base / "ci.db",
        router=router,
        broker=broker,
        gateway=gateway,
        timezone=raw.get("timezone", "Asia/Shanghai"),
        raw=raw,
    )
    cfg.data_root.mkdir(parents=True, exist_ok=True)
    cfg.evidence_dir.mkdir(parents=True, exist_ok=True)
    cfg.cognition_dir.mkdir(parents=True, exist_ok=True)
    return cfg