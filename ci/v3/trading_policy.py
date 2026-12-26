"""交易规则的**唯一权威来源**（R0.5-b）。

## 为什么是"唯一权威"

用户 2026-12-12 的决定：
> 最终以部署环境中的 `v3.yaml` 及其明确引用的受保护交易规则配置为唯一权威来源。
> 可以独立设置一份 `trading-policy.yaml`，由用户管理，`v3.yaml` 引用。
> 但这不是要求重新设计交易规则。先逐项核实当前实际执行的规则，
> 将已有数值完整迁移过去。

⇒ 这份文件里的值**不是文档，是运行时事实**：
`ci/config.py` 的 BrokerConfig 与 `ci/broker/paper.py` 的时间窗
**都从这里读**。

## 三条铁律

1. **不静默回退**：政策文件读不到 ⇒ 直接失败。
   （静默回退 = 又变成"代码里的默认值说了算"，
   那这份文件就只是一张纸。）
2. **代码里的默认值不再是权威**：它们只是"政策文件没写这一项时用谁"的
   兜底，且**必须在政策文件里显式存在**才能用。
3. **改政策 ⇒ 改行为**：政策文件里 `enforced: false` 的条目
   明确标注"当前没有执行点"——那是**事实陈述**，不是待办。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

#: 政策文件的默认位置（相对 `v3.yaml` 同目录）。
DEFAULT_POLICY_FILENAME = "trading-policy.yaml"

#: 环境变量：显式指定政策文件（优先于 v3.yaml 的引用）。
POLICY_ENV = "CI_TRADING_POLICY"


class TradingPolicyError(RuntimeError):
    """交易规则政策读不到/不自洽 ⇒ 硬失败。"""


@dataclass(frozen=True)
class DecisionWindow:
    """一个下单通道的时间窗。"""

    start: str | None
    cutoff: str

    def contains(self, hm: str) -> bool:
        """`hm`（"HH:MM"）是否落在窗口内。"""
        if self.start is None:
            return hm < self.cutoff
        return self.start <= hm < self.cutoff


@dataclass(frozen=True)
class TradingPolicy:
    """交易规则的权威视图。"""

    path: Path
    raw: dict[str, Any]

    # ── 时间窗 ──────────────────────────────────────────────
    @property
    def open_window(self) -> DecisionWindow:
        w = self._window("open")
        return DecisionWindow(start=None, cutoff=w["cutoff"])

    @property
    def pm_open_window(self) -> DecisionWindow:
        w = self._window("pm_open")
        return DecisionWindow(start=w.get("start"), cutoff=w["cutoff"])

    @property
    def close_window(self) -> DecisionWindow:
        w = self._window("close")
        return DecisionWindow(start=w.get("start"), cutoff=w["cutoff"])

    def _window(self, name: str) -> dict[str, Any]:
        try:
            return self.raw["windows"][name]
        except (KeyError, TypeError) as exc:
            raise TradingPolicyError(
                f"{self.path}: 缺少时间窗 windows.{name}") from exc

    # ── Broker 参数 ─────────────────────────────────────────
    def broker_params(self) -> dict[str, Any]:
        """返回可以喂给 `BrokerConfig` 的参数字典。

        ⚠️ 只返回 `BrokerConfig` **真的声明过**的字段——
        政策文件里多写的键会被忽略（并在测试里被盯住）。
        """
        try:
            return dict(self.raw["broker"])
        except (KeyError, TypeError) as exc:
            raise TradingPolicyError(f"{self.path}: 缺少 broker 段") from exc

    # ── 其它段 ─────────────────────────────────────────────
    @property
    def account_id(self) -> str:
        return str((self.raw.get("account") or {}).get("id") or "")

    @property
    def stage_limits(self) -> dict[str, Any]:
        return dict(self.raw.get("stage_limits") or {})

    @property
    def stages(self) -> dict[str, Any]:
        return dict(self.raw.get("stages") or {})

    @property
    def cash_management(self) -> dict[str, Any]:
        """2026-12-26 用户裁定 A（aq_00c3b5331d）：现金等价物白名单与上限。

        执行点在 `ci/broker/paper.py` 的 `Broker.execute()`（买入白名单代码豁免
        单票/总仓上限，并受 `max_nav_pct` 约束）。缺省（未配置）⇒ 不豁免任何标的。
        """
        return dict(self.raw.get("cash_management") or {})


def policy_path_from_v3(v3_path: str | Path) -> Path:
    """从 `v3.yaml` 解析出政策文件路径。

    `v3.yaml` 里这样写：

        trading_policy:
          path: trading-policy.yaml     # 相对 v3.yaml 所在目录

    ⇒ 相对路径相对 **v3.yaml**，不是相对当前工作目录
    （否则换个地方启动就找不到——那是静默失败的重灾区）。
    """
    v3 = Path(v3_path)
    raw = yaml.safe_load(v3.read_text(encoding="utf-8")) or {}
    ref = (raw.get("trading_policy") or {}).get("path")
    if not ref:
        raise TradingPolicyError(
            f"{v3}: 没有 trading_policy.path —— "
            f"交易规则必须由 v3.yaml 明确引用（唯一权威来源）")
    p = Path(ref)
    return p if p.is_absolute() else (v3.parent / p)


def load_policy(path: str | Path | None = None) -> TradingPolicy:
    """读交易规则政策。

    优先级：显式参数 > 环境变量 > `v3.yaml` 的引用。
    ⚠️ **读不到就抛**——不静默回退到代码默认值。
    """
    if path is None:
        env = os.environ.get(POLICY_ENV)
        if env:
            path = env
        else:
            base = Path(os.environ.get("DSH_V3_ROOT", Path.home() / ".dsh-v3"))
            path = policy_path_from_v3(base / "config" / "v3.yaml")
    p = Path(path)
    if not p.exists():
        raise TradingPolicyError(f"交易规则政策文件不存在: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise TradingPolicyError(f"{p}: 政策文件格式不对（应是映射）")
    return TradingPolicy(path=p, raw=raw)
