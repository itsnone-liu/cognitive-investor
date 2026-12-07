"""只读分钟数据桥测试：输入白名单（防注入）、缓存、pm/am 计算、取不到就明说。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.remote_data import BridgeError, MinuteBridge

ROWS = [
    {"code": "510300", "trade_date": "2026-12-04", "hm": "09:30", "price": 4.10, "vol": 100},
    {"code": "510300", "trade_date": "2026-12-04", "hm": "10:00", "price": 4.10, "vol": 100},
    {"code": "510300", "trade_date": "2026-12-04", "hm": "11:29", "price": 4.10, "vol": 100},
    {"code": "510300", "trade_date": "2026-12-04", "hm": "13:30", "price": 4.00, "vol": 100},
    {"code": "510300", "trade_date": "2026-12-04", "hm": "14:50", "price": 4.00, "vol": 900},
]


@pytest.fixture()
def bridge(tmp_path: Path) -> MinuteBridge:
    calls: list[list[str]] = []

    def runner(cmd: list[str], timeout_s: int) -> str:
        calls.append(cmd)
        return json.dumps(ROWS, ensure_ascii=False)
    b = MinuteBridge(tmp_path / "cache.db", runner=runner)
    b.calls = calls            # type: ignore[attr-defined]
    return b


def test_rejects_bad_code_and_date(bridge: MinuteBridge) -> None:
    for bad in ("510300' OR 1=1 --", "';DROP TABLE x;--", "../../etc/passwd", "", "12345"):
        with pytest.raises(BridgeError):
            bridge.minutes(bad, "2026-12-04")
    for bad_date in ("2026-12-04' OR '1'='1", "20261204", ""):
        with pytest.raises(BridgeError):
            bridge.minutes("510300", bad_date)


def test_query_is_parameter_isolated(bridge: MinuteBridge) -> None:
    bridge.minutes("sh510300", "2026-12-04")
    cmd = bridge.calls[0]                      # type: ignore[attr-defined]
    joined = " ".join(cmd)
    assert "intraday_minute" in joined and "mode=ro" in joined
    assert "sh510300" not in joined.split("intraday_minute")[1][:200]  # 用 6 位码
    assert "shell=True" not in joined


def test_pm_am_ratio(bridge: MinuteBridge) -> None:
    out = bridge.pm_am_ratio("510300", "2026-12-04")
    assert out["ok"] is True
    # 上午 3 根 × 4.10×100=410，下午 4.00×100 + 4.00×900 = 4000 → 4000/1230
    assert abs(out["pm_am"] - round(4000 / 1230, 3)) < 1e-6
    assert out["bars"] == 5 and out["source"] == "remote"
    assert out["tail_bars"][-1]["hm"] == "14:50"


def test_cache_prevents_second_fetch(bridge: MinuteBridge) -> None:
    bridge.minutes("510300", "2026-12-04")
    bridge.minutes("510300", "2026-12-04")
    assert len(bridge.calls) == 1               # type: ignore[attr-defined]


def test_missing_data_is_reported_not_faked(tmp_path: Path) -> None:
    b = MinuteBridge(tmp_path / "c.db", runner=lambda cmd, t: "[]")
    out = b.pm_am_ratio("510300", "2026-12-05")
    assert out["ok"] is False and "没有分钟数据" in out["error"]


def test_ssh_failure_is_explicit(tmp_path: Path) -> None:
    def boom(cmd, t):
        raise BridgeError("ssh 退出码 255")
    b = MinuteBridge(tmp_path / "c.db", runner=boom)
    with pytest.raises(BridgeError) as exc:
        b.minutes("510300", "2026-12-04")
    assert "远端" in str(exc.value) or "ssh" in str(exc.value)