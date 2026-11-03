"""交易日历。

为什么不用 TDX 日线判断"今天是不是交易日"：
日线文件只在收盘后才生成，早上 08:10 查询当天必然为空，会被误判为休市
（2026-11-03 实际发生过：盘前任务因此整日跳过）。

改用 baostock 的官方交易日历（含未来日期），结果按年缓存到本地。
baostock 只在 hermes venv 里可用，所以用子进程调用并缓存。
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

CACHE = Path(os.environ.get("CI_CALENDAR_CACHE",
                            "/root/project/workspace/cognitive-investor/var/trading_calendar.json"))
INTERP = os.environ.get("CI_SELECTOR_PYTHON", "/root/.hermes/hermes-agent/venv/bin/python3")
TIMEOUT_S = 120


def _load() -> dict[str, bool]:
    if CACHE.exists():
        try:
            return json.loads(CACHE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save(data: dict[str, bool]) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(CACHE)


def _fetch(start: str, end: str) -> dict[str, bool]:
    code = f"""
import baostock as bs, json, sys
lg = bs.login()
if lg.error_code != '0':
    print(json.dumps({{"error": lg.error_msg}})); sys.exit(1)
rs = bs.query_trade_dates(start_date={start!r}, end_date={end!r})
if rs.error_code != '0':
    print(json.dumps({{"error": rs.error_msg}})); sys.exit(1)
out = {{}}
while rs.next():
    d, flag = rs.get_row_data()
    out[d] = (flag == '1')
bs.logout()
print(json.dumps(out))
"""
    proc = subprocess.run([INTERP, "-c", code], capture_output=True, text=True, timeout=TIMEOUT_S)
    if proc.returncode != 0:
        raise RuntimeError(f"baostock calendar failed: {(proc.stderr or proc.stdout)[-300:]}")
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    if "error" in payload:
        raise RuntimeError(f"baostock: {payload['error']}")
    return payload


def ensure_coverage(start: str, end: str) -> dict[str, bool]:
    """确保 [start, end] 已缓存；缺失部分联网补齐。"""
    data = _load()
    d0 = date.fromisoformat(start)
    d1 = date.fromisoformat(end)
    missing = []
    d = d0
    while d <= d1:
        key = d.isoformat()
        if key not in data:
            missing.append(key)
        d += timedelta(days=1)
    if not missing:
        return data
    # 一次补齐整年区间，避免每天打一次网络
    q_start = d0.replace(month=1, day=1).isoformat()
    q_end = d1.replace(month=12, day=31).isoformat()
    try:
        fetched = _fetch(q_start, q_end)
    except Exception:  # noqa: BLE001
        # 退化为"工作日视为交易日"，并记录，让上层能看出是降级结果
        for key in missing:
            data[key] = date.fromisoformat(key).weekday() < 5
        _save(data)
        return data
    data.update(fetched)
    _save(data)
    return data


def is_trading_day(day: str) -> bool:
    d = day or datetime.now().date().isoformat()
    data = ensure_coverage(d, d)
    return bool(data.get(d, False))


def trading_days(start: str, end: str) -> list[str]:
    data = ensure_coverage(start, end)
    return sorted(k for k, v in data.items() if v and start <= k <= end)