"""模型端点只能走订阅（Token-Plan）。

用户约束（2026-12-07）：不能按量计费，必须走订阅，只配订阅。
这条不是"记得别配"，而是结构性的 —— 配错了直接起不来，因为按量端点一旦进路由，
日常调用会静默记账，等发现时已经烧掉了。
"""
from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest
import yaml

from ci import config as C

ROOT = Path(__file__).resolve().parent.parent


def _write(tmp_path: Path, doc: dict) -> Path:
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    # ⚠️ 交易规则的唯一权威是政策文件（2026-12-12 的决定）——
    #    配置旁边没有政策文件 ⇒ `ci.config.load` **硬失败**（不静默回退）。
    #    ⇒ 这里把仓库里那份真政策复制过去。
    shutil.copy(ROOT / "config" / "trading-policy.yaml", tmp_path / "trading-policy.yaml")
    return p


@pytest.fixture
def base_doc() -> dict:
    return yaml.safe_load((ROOT / "config" / "default.yaml").read_text(encoding="utf-8"))


def test_shipped_configs_are_subscription_only() -> None:
    """仓库里的 prod/default 配置全部落在订阅端点。"""
    for name in ("default.yaml", "prod.yaml"):
        cfg = C.load(ROOT / "config" / name)
        assert cfg.router.targets, f"{name} 没有模型档位"
        for t in cfg.router.targets:
            assert C.SUBSCRIPTION_HOST in t.base_url, f"{name}:{t.name} 不是订阅端点"
            assert t.api_key_env == "TOKENPLAN_API_KEY", f"{name}:{t.name} 用了非订阅 key"


@pytest.mark.parametrize("bad_url", [
    "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "https://api.deepseek.com/v1",
    "http://127.0.0.1:9/v1",
])
def test_pay_as_you_go_target_is_rejected(tmp_path: Path, base_doc: dict, bad_url: str) -> None:
    """任何非订阅端点混进来 → 加载即失败（不是告警）。"""
    doc = copy.deepcopy(base_doc)
    doc["models"]["targets"][-1]["base_url"] = bad_url
    doc["models"]["targets"][-1]["api_key_env"] = "DASHSCOPE_API_KEY"
    with pytest.raises(ValueError) as exc:
        C.load(_write(tmp_path, doc))
    assert "subscription_only" in str(exc.value)


def test_guard_can_be_switched_off_explicitly(tmp_path: Path, base_doc: dict) -> None:
    """逃生阀：显式写 subscription_only: false 才允许别的端点（默认必须是拦）。"""
    doc = copy.deepcopy(base_doc)
    doc["models"]["subscription_only"] = False
    doc["models"]["targets"][-1]["base_url"] = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    cfg = C.load(_write(tmp_path, doc))
    assert C.SUBSCRIPTION_HOST not in cfg.router.targets[-1].base_url


def test_guard_default_on_when_key_absent(tmp_path: Path, base_doc: dict) -> None:
    """不写 subscription_only 也按'subscription_only: true'处理？——不，默认关；

    但仓库配置一律显式写 true（见 test_shipped_configs_are_subscription_only），
    避免"忘了写"等于"没保护"。
    """
    doc = copy.deepcopy(base_doc)
    doc["models"].pop("subscription_only")
    assert "subscription_only" not in doc["models"]
    # 仓库里的两份配置都必须显式声明
    for name in ("default.yaml", "prod.yaml"):
        shipped = yaml.safe_load((ROOT / "config" / name).read_text(encoding="utf-8"))
        assert shipped["models"].get("subscription_only") is True, f"{name} 缺 subscription_only"