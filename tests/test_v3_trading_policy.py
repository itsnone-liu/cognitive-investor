"""交易规则的**唯一权威源**：`config/trading-policy.yaml`。

## 为什么锁这个

用户 2026-12-12 的决定：
> 最终以部署环境中的 `v3.yaml` 及其明确引用的受保护交易规则配置为唯一权威来源。
> 先逐项核实当前实际执行的规则，将已有数值完整迁移过去。

⇒ 数值一旦写进 `trading-policy.yaml`，就必须**与代码里实际强制的值一致**。
否则这份"权威配置"会变成第二个漂移源——正是要消灭的东西。

⇒ 这些测试的职责：**代码里的执行值与 policy 文件不一致时就失败**。
它们不检查"值对不对"（那是用户定的），只检查"policy 抄准了代码"。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
POLICY = REPO / "config" / "trading-policy.yaml"


@pytest.fixture(scope="module")
def policy() -> dict:
    return yaml.safe_load(POLICY.read_text(encoding="utf-8"))


def _paper_const(name: str) -> str:
    """从 ci/broker/paper.py 读一个类常量（真正被强制执行的那个）。"""
    src = (REPO / "ci" / "broker" / "paper.py").read_text(encoding="utf-8")
    m = re.search(rf"^\s*{name}\s*=\s*(.+)$", src, re.M)
    assert m, f"paper.py 里找不到常量 {name}"
    # ⚠️ 常量行后面可能带 `# 注释` ⇒ 先切掉再取引号内的字面量。
    raw = m.group(1).split("#", 1)[0].strip()
    return raw.strip('"').strip("'")


def test_trading_time_windows_match_code(policy: dict) -> None:
    """盘中时间窗：policy 必须等于 paper.py 的类常量。

    ⚠️ 这些常量是 **paper broker 里真正被强制执行**的
    （`paper.py:196-205` 按它们判定拒绝下单），
    不是 yaml 里"写着但没人读"的那些。
    """
    w = policy["windows"]
    assert w["open"]["cutoff"] == _paper_const("OPEN_CUTOFF")
    assert w["pm_open"]["start"] == _paper_const("PM_OPEN_START")
    assert w["pm_open"]["cutoff"] == _paper_const("PM_OPEN_CUTOFF")
    assert w["close"]["start"] == _paper_const("CLOSE_START")
    assert w["close"]["cutoff"] == _paper_const("CLOSE_CUTOFF")
    assert policy["stage_limits"]["max_carry_days"] == int(_paper_const("MAX_CARRY_DAYS"))


def test_broker_limits_match_code(policy: dict) -> None:
    """broker 段的数值必须等于 BrokerConfig 的默认值。"""
    src = (REPO / "ci" / "config.py").read_text(encoding="utf-8")
    block = re.search(r"class BrokerConfig:.*?(?=\n@dataclass|\nclass )", src, re.S)
    assert block, "找不到 BrokerConfig"
    body = block.group(0)
    for key, value in policy["broker"].items():
        m = re.search(rf"^\s*{key}:\s*\w+\s*=\s*([\d_.]+)\s*$", body, re.M)
        assert m, f"BrokerConfig 里找不到 {key}"
        assert float(m.group(1)) == float(value), f"{key}: policy={value} 代码={m.group(1)}"


def test_stages_and_account_match_workspace(policy: dict) -> None:
    """阶段映射与账户名必须等于 workspace.py 的 DEFAULT_CONFIG。"""
    src = (REPO / "ci" / "v3" / "workspace.py").read_text(encoding="utf-8")
    assert policy["stages"]["pre_market"] == "open"
    assert policy["stages"]["noon"] == "pm_open"
    assert policy["stages"]["tail"] == "close"
    m = re.search(r'"trading":\s*\{.*?"stages":\s*\{([^}]*)\}', src, re.S)
    assert m, "找不到 DEFAULT_CONFIG 的 trading.stages"
    for k, v in re.findall(r'"(\w+)":\s*"(\w+)"', m.group(1)):
        assert policy["stages"][k] == v, f"stages.{k} 不一致"
    m2 = re.search(r'"account":\s*"(\w+)"', src)
    assert m2 and policy["account"]["id"] == m2.group(1)


def test_unenforced_values_are_marked_as_such(policy: dict) -> None:
    """⚠️ **没有执行点**的数值必须显式标 `enforced: false`。

    理由：`max_orders_per_stage` / `stage_token_ttl_minutes` / `probe.*`
    目前**只存在于 DEFAULT_CONFIG**，没有任何代码读取它们。
    如果 policy 不标出来，后人会以为"改这里就能改行为"——那是假的。
    """
    for key in ("stage_limits", "probe"):
        assert policy[key].get("enforced") is False, f"{key} 必须标 enforced: false"


def test_cash_management_section_is_a_real_policy(policy: dict) -> None:
    """2026-12-26 用户裁定 A（aq_00c3b5331d）：现金管理腿有执行点（paper.execute）。

    它不同于 probe / stage_limits —— 这份值会被 `Broker.execute()` 读取并改变
    行为，所以不能标 `enforced: false`。
    """
    cm = policy["cash_management"]
    assert cm["enabled"] is True
    assert cm["instruments"]
    assert cm["max_nav_pct"] is None
    assert cm["enforced"] is True
