"""交易规则政策是**唯一权威**（R0.5-b）。

用户 2026-12-12 的决定：
> 最终以部署环境中的 `v3.yaml` 及其明确引用的受保护交易规则配置为唯一权威来源。

⇒ 这些测试锁住三件事：
1. 政策文件**读不到就硬失败**（不静默回退到代码默认值）；
2. `v3.yaml` **必须显式引用**政策文件；
3. broker 的时间窗/参数**真的来自政策**（改了政策就改行为）。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from ci.v3.trading_policy import (
    TradingPolicyError,
    load_policy,
    policy_path_from_v3,
)

ROOT = Path(__file__).resolve().parent.parent
POLICY = ROOT / "config" / "trading-policy.yaml"


# ── 政策文件本身 ──────────────────────────────────────────────────

def test_shipped_policy_parses() -> None:
    p = load_policy(POLICY)
    assert p.path == POLICY
    assert p.raw, "政策文件不应为空"


def test_policy_has_all_three_windows() -> None:
    p = load_policy(POLICY)
    assert p.open_window.cutoff == "09:25"
    assert p.pm_open_window.start == "11:25"
    assert p.pm_open_window.cutoff == "12:55"
    assert p.close_window.start == "14:45"
    assert p.close_window.cutoff == "14:56"


def test_policy_broker_params_match_broker_config() -> None:
    """政策里的 broker 参数必须**全部**是 BrokerConfig 认识的字段。

    ⚠️ 少一个 = 那条规则实际上没被政策管住（还是代码说了算）。
    """
    from ci.config import BrokerConfig

    p = load_policy(POLICY)
    params = p.broker_params()
    fields = set(BrokerConfig.__dataclass_fields__)
    unknown = set(params) - fields
    assert not unknown, f"政策里有 BrokerConfig 不认识的字段: {sorted(unknown)}"
    # 反向：BrokerConfig 的每个字段都要在政策里出现
    missing = fields - set(params)
    assert not missing, f"政策漏了这些 BrokerConfig 字段: {sorted(missing)}"


def test_policy_values_equal_broker_config_defaults() -> None:
    """政策的数值必须与代码默认值**一致**（本轮不重新设计规则）。"""
    from ci.config import BrokerConfig

    p = load_policy(POLICY)
    defaults = BrokerConfig()
    for k, v in p.broker_params().items():
        assert getattr(defaults, k) == v, f"{k}: 政策={v} 代码默认={getattr(defaults, k)}"


# ── 读不到 ⇒ 硬失败 ─────────────────────────────────────────────

def test_missing_policy_file_raises(tmp_path: Path) -> None:
    with pytest.raises(TradingPolicyError):
        load_policy(tmp_path / "nope.yaml")


def test_config_without_policy_fails_loudly(tmp_path: Path) -> None:
    """配置旁边没有政策文件 ⇒ `ci.config.load` **必须**失败。

    ⚠️ 这是本轮最关键的一条：静默回退 = 政策文件只是一张纸。
    """
    import ci.config as C

    doc = yaml.safe_load((ROOT / "config" / "default.yaml").read_text(encoding="utf-8"))
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    with pytest.raises(TradingPolicyError):
        C.load(p)


# ── v3.yaml 必须显式引用 ─────────────────────────────────────────

def test_v3_yaml_must_reference_policy(tmp_path: Path) -> None:
    """`v3.yaml` 里没有 `trading_policy.path` ⇒ 硬失败。"""
    v3 = tmp_path / "v3.yaml"
    v3.write_text("root_goal:\n  id: x\n", encoding="utf-8")
    with pytest.raises(TradingPolicyError):
        policy_path_from_v3(v3)


def test_v3_yaml_reference_is_relative_to_v3_not_cwd(tmp_path: Path) -> None:
    """相对路径相对 **v3.yaml**，不是相对当前工作目录。"""
    (tmp_path / "sub").mkdir()
    v3 = tmp_path / "v3.yaml"
    v3.write_text("trading_policy:\n  path: trading-policy.yaml\n", encoding="utf-8")
    shutil.copy(POLICY, tmp_path / "trading-policy.yaml")
    resolved = policy_path_from_v3(v3)
    assert resolved == tmp_path / "trading-policy.yaml"


# ── 政策真的在管行为 ─────────────────────────────────────────────

def test_broker_windows_follow_policy(tmp_path: Path) -> None:
    """改政策里的时间窗 ⇒ broker 的窗口跟着变。

    ⇒ 证明政策是**运行时事实**，不是文档。
    """
    from ci.broker.paper import Broker

    doc = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    doc["windows"]["pm_open"]["cutoff"] = "13:30"
    p2 = tmp_path / "trading-policy.yaml"
    p2.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")

    policy = load_policy(p2)
    from ci.config import BrokerConfig
    broker = Broker(tmp_path / "b.db", BrokerConfig(), policy=policy)
    assert Broker.PM_OPEN_CUTOFF == "13:30"
    assert broker.PM_OPEN_CUTOFF == "13:30"


def test_policy_window_contains() -> None:
    p = load_policy(POLICY)
    w = p.pm_open_window
    # ⚠️ 11:25~12:55 是**提交**窗口；13:05 才是成交时点（policy 里 execution_order 写了）。
    assert w.contains("11:25")
    assert w.contains("12:54")
    assert not w.contains("12:55")
    assert not w.contains("13:00")
    assert not w.contains("09:00")


def test_v3_explicit_reference_beats_sibling_file(tmp_path: Path) -> None:
    """`v3.yaml` 的**显式引用**优先于同目录的同名文件。

    ⚠️ 2026-12-12 审阅：之前是"同目录同名文件优先"，
    `v3.yaml` 的显式引用排在后面 ⇒ "唯一权威"名不副实
    （换掉配置目录里的同名文件就能换掉权威源）。
    """
    import ci.config as C

    doc = yaml.safe_load((ROOT / "config" / "default.yaml").read_text(encoding="utf-8"))
    # 两个政策文件：同名（兄弟目录）与 v3.yaml 指向的另一个
    sibling = tmp_path / "trading-policy.yaml"
    sibling.write_text(POLICY.read_text(encoding="utf-8"), encoding="utf-8")

    named = tmp_path / "the-real-policy.yaml"
    doc2 = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    doc2["broker"]["max_position_pct"] = 0.42      # 唯一可区分的字段
    named.write_text(yaml.safe_dump(doc2, allow_unicode=True), encoding="utf-8")

    v3 = tmp_path / "v3.yaml"
    v3.write_text("trading_policy:\n  path: the-real-policy.yaml\n", encoding="utf-8")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")

    cfg = C.load(cfg_path)
    assert cfg.broker.max_position_pct == 0.42, (
        "应当走 v3.yaml 显式引用的政策，而不是同目录的同名文件")
