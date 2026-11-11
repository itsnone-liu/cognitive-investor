"""候选筛选：把 5000 只股票压成一份可研究的候选表。

这不是"选股建议"，是一个**机械过滤器**：把明显不适格和流动性不足的排除掉，
并把关键特征摆出来，供 Agent 自己判断。所有阈值都写在参数里，可复现。

纯 stdlib，不依赖 pandas（本机 pandas 环境是坏的）。
"""
from __future__ import annotations

import math
import os
import struct
from datetime import datetime
from pathlib import Path

from ci.gateway import tdx
from ci.gateway.meta import board_of, ensure as ensure_meta

RECORD = struct.Struct("<IIIIIfII")
DEFAULT_BARS = 260


def _tail_bars(path: Path, n: int = DEFAULT_BARS) -> list[tuple]:
    size = path.stat().st_size
    count = min(size // RECORD.size, n)
    if count < 60:
        return []
    with open(path, "rb") as fh:
        fh.seek(size - count * RECORD.size)
        blob = fh.read(count * RECORD.size)
    out = []
    for i in range(count):
        d, o, h, l, c, amt, vol, _ = RECORD.unpack_from(blob, i * RECORD.size)
        out.append((d, o / 100.0, h / 100.0, l / 100.0, c / 100.0, float(amt), int(vol)))
    return out


def _ma(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    seg = values[-n:]
    return sum(seg) / n


def _agg(bars: list[tuple], key: str) -> list[float]:
    """按周/月聚合收盘价（用自然周/自然月）。"""
    groups: dict[str, list[tuple]] = {}
    for b in bars:
        d = b[0]
        if key == "w":
            from datetime import date
            dd = date(d // 10000, (d // 100) % 100, d % 100)
            iso = dd.isocalendar()
            k = f"{iso[0]}-{iso[1]:02d}"
        else:
            k = f"{d // 100}"
        groups.setdefault(k, []).append(b)
    return [g[-1][4] for _, g in sorted(groups.items())]


def compute(code: str, bars: list[tuple]) -> dict | None:
    if len(bars) < 120:
        return None
    closes = [b[4] for b in bars]
    last = bars[-1]
    prev = bars[-2]
    amount20 = sum(b[5] for b in bars[-20:]) / min(20, len(bars))
    vol20 = sum(b[6] for b in bars[-20:]) / min(20, len(bars))
    ma5, ma20, ma60 = _ma(closes, 5), _ma(closes, 20), _ma(closes, 60)
    w = _agg(bars, "w")
    m = _agg(bars, "m")
    wma10, wma20 = _ma(w, 10), _ma(w, 20)
    mma6, mma12 = _ma(m, 6), _ma(m, 12)
    high60 = max(b[2] for b in bars[-60:])
    low60 = min(b[3] for b in bars[-60:])
    return {
        "code": code,
        "board": board_of(code),
        "close": round(last[4], 2),
        "pct_chg": round((last[4] / prev[4] - 1) * 100, 2) if prev[4] else None,
        "amount_20d_avg_yi": round(amount20 / 1e8, 2),          # 亿元
        "volume_ratio": round(last[6] / vol20, 2) if vol20 else None,
        "ma5": round(ma5, 2) if ma5 else None,
        "ma20": round(ma20, 2) if ma20 else None,
        "ma60": round(ma60, 2) if ma60 else None,
        "daily_ma_bull": bool(ma5 and ma20 and ma60 and ma5 > ma20 > ma60),
        "weekly_ma_bull": bool(wma10 and wma20 and wma10 > wma20),
        "monthly_ma_bull": bool(mma6 and mma12 and mma6 > mma12),
        "above_ma60": bool(ma60 and last[4] > ma60),
        "ret_20d_pct": round((last[4] / closes[-21] - 1) * 100, 2) if len(closes) > 21 else None,
        "ret_60d_pct": round((last[4] / closes[-61] - 1) * 100, 2) if len(closes) > 61 else None,
        "drawdown_from_60d_high_pct": round((last[4] / high60 - 1) * 100, 2) if high60 else None,
        "range_60d_pct": round((high60 / low60 - 1) * 100, 2) if low60 else None,
        "last_date": f"{last[0] // 10000:04d}-{(last[0] // 100) % 100:02d}-{last[0] % 100:02d}",
        "bars": len(bars),
    }


def screen(*, min_amount_yi: float = 0.5, min_bars: int = 250,
           exclude_st: bool = True, max_price: float | None = None,
           min_price: float = 2.0, require_monthly_bull: bool = False,
           sort_by: str = "composite", limit: int = 60,
           market: str | None = None) -> dict:
    codes = tdx.list_codes(market, "stock")
    meta = ensure_meta(codes) if exclude_st else {}
    rows: list[dict] = []
    skipped = {"no_data": 0, "too_new": 0, "st": 0, "illiquid": 0, "price": 0}

    for code in codes:
        path = tdx.day_path(code)
        if not path.exists():
            skipped["no_data"] += 1
            continue
        bars = _tail_bars(path, DEFAULT_BARS)
        if len(bars) < min_bars:
            skipped["too_new"] += 1
            continue
        m = meta.get(code[2:]) or {}
        if exclude_st and m.get("is_st"):
            skipped["st"] += 1
            continue
        feat = compute(code, bars)
        if not feat:
            skipped["too_new"] += 1
            continue
        if (feat["amount_20d_avg_yi"] or 0) < min_amount_yi:
            skipped["illiquid"] += 1
            continue
        px = feat["close"]
        if px < min_price or (max_price and px > max_price):
            skipped["price"] += 1
            continue
        if require_monthly_bull and not feat["monthly_ma_bull"]:
            continue
        feat["name"] = m.get("name", "")
        rows.append(feat)

    for r in rows:
        r["composite"] = _composite(r)

    key = sort_by if sort_by in (rows[0] if rows else {}) else "composite"
    reverse = True
    rows.sort(key=lambda r: (r.get(key) is None, r.get(key)), reverse=reverse)

    return {
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "universe": len(codes),
        "passed": len(rows),
        "skipped": skipped,
        "params": {"min_amount_yi": min_amount_yi, "min_bars": min_bars,
                   "exclude_st": exclude_st, "min_price": min_price,
                   "max_price": max_price, "require_monthly_bull": require_monthly_bull,
                   "sort_by": sort_by},
        "candidates": rows[:limit],
        "note": "机械过滤器，不是买入建议。特征在同一口径下计算，缺数据字段为 null；"
                "是否值得参与由你自己的方法论判断。",
    }


def _composite(r: dict) -> float:
    """一个透明可见的打分，仅用于排序；不做胜率承诺。"""
    score = 0.0
    if r["monthly_ma_bull"]:
        score += 2.0
    if r["weekly_ma_bull"]:
        score += 1.5
    if r["daily_ma_bull"]:
        score += 1.0
    if r["above_ma60"]:
        score += 0.5
    ret = r.get("ret_20d_pct")
    if ret is not None:
        score += max(-1.5, min(1.5, ret / 20.0))     # 温和动量加分，过热不加
    dd = r.get("drawdown_from_60d_high_pct")
    if dd is not None:
        score += max(-1.0, min(1.0, (dd + 20) / 20.0))  # 回撤 0→+1，-40%→-1
    vr = r.get("volume_ratio")
    if vr:
        score += max(-0.5, min(0.5, (vr - 1) * 0.5))
    return round(score, 3)

def data_stamp() -> str:
    """数据版本戳：日线目录最新 mtime（秒级），用作缓存键的一部分。

    盘后落新日线 → mtime 变 → 缓存键变 → 旧结果自然失效，
    不会把"昨天的筛选结果"当今天发出去。
    """
    best = 0.0
    for m in ("sh", "sz"):
        d = tdx.VIPDOC / m / "lday"
        try:
            for f in d.glob("*.day"):
                mt = f.stat().st_mtime
                if mt > best:
                    best = mt
                break
        except OSError:
            continue
    return f"{int(best)}"
