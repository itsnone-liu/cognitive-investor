"""通达信 .day 直读（纯 stdlib，不依赖 pandas）。

记录格式（32 字节，小端）：
  uint32 date(YYYYMMDD), uint32 open, high, low, close (价格 * 100),
  float32 amount(元), uint32 volume(股), uint32 reserved
"""
from __future__ import annotations

import os
import struct
from datetime import date, datetime
from pathlib import Path

RECORD = struct.Struct("<IIIIIfII")

VIPDOC = Path(os.environ.get("CI_VIPDOC", "/root/tdx_data/vipdoc"))


def normalize_code(code: str) -> tuple[str, str]:
    """返回 (market, code6)。接受 600519 / sh600519 / SH600519。"""
    c = str(code).strip().lower()
    market = ""
    if c.startswith(("sh", "sz", "bj")):
        market, c = c[:2], c[2:]
    c = c.zfill(6)
    if not market:
        if c[0] == "6" or c.startswith("900"):
            market = "sh"
        elif c[0] in ("0", "3") or c.startswith("200"):
            market = "sz"
        elif c[0] in ("4", "8"):
            market = "bj"
        else:
            market = "sh"
    return market, c


def day_path(code: str) -> Path:
    market, c6 = normalize_code(code)
    return VIPDOC / market / "lday" / f"{market}{c6}.day"


def read_bars(code: str, start: str | None = None, end: str | None = None,
              limit: int | None = None) -> list[dict]:
    """读取日线。start/end 为 YYYY-MM-DD 或 YYYYMMDD，闭区间。"""
    path = day_path(code)
    if not path.exists():
        raise FileNotFoundError(f"no data file for {code} ({path})")

    s = _to_int(start) if start else 0
    e = _to_int(end) if end else 99991231

    out: list[dict] = []
    with open(path, "rb") as fh:
        blob = fh.read()
    n = len(blob) // RECORD.size
    for i in range(n):
        d, o, h, l, c, amt, vol, _ = RECORD.unpack_from(blob, i * RECORD.size)
        if d < s or d > e:
            continue
        out.append({
            "date": _fmt_date(d),
            "open": round(o / 100.0, 2),
            "high": round(h / 100.0, 2),
            "low": round(l / 100.0, 2),
            "close": round(c / 100.0, 2),
            "amount": round(float(amt), 2),
            "volume": int(vol),
        })
    if limit:
        out = out[-limit:]
    return out


def last_bar(code: str) -> dict | None:
    path = day_path(code)
    if not path.exists():
        return None
    size = path.stat().st_size
    if size < RECORD.size:
        return None
    with open(path, "rb") as fh:
        fh.seek(size - RECORD.size)
        blob = fh.read(RECORD.size)
    d, o, h, l, c, amt, vol, _ = RECORD.unpack(blob)
    return {
        "date": _fmt_date(d),
        "open": round(o / 100.0, 2),
        "high": round(h / 100.0, 2),
        "low": round(l / 100.0, 2),
        "close": round(c / 100.0, 2),
        "amount": round(float(amt), 2),
        "volume": int(vol),
    }


def list_codes(market: str | None = None, kinds: str = "stock") -> list[str]:
    out: list[str] = []
    markets = [market] if market else ["sh", "sz", "bj"]
    for m in markets:
        d = VIPDOC / m / "lday"
        if not d.is_dir():
            continue
        for p in d.iterdir():
            if p.suffix != ".day":
                continue
            code = p.stem
            if kinds == "stock" and not _is_stock(m, code):
                continue
            if kinds == "index" and not code[2:].startswith(("000", "399", "899")):
                continue
            out.append(code)
    out.sort()
    return out


def _is_stock(market: str, code: str) -> bool:
    c = code[2:]
    if market == "sh":
        return c.startswith(("600", "601", "603", "605", "688", "689"))
    if market == "sz":
        return c.startswith(("000", "001", "002", "003", "300", "301"))
    if market == "bj":
        return c.startswith(("430", "830", "831", "832", "833", "834", "835", "836",
                             "837", "838", "839", "870", "871", "872", "873", "874",
                             "875", "876", "877", "920"))
    return False


def trading_days(start: str | None = None, end: str | None = None) -> list[str]:
    """用上证指数（或任一活跃个股）的交易日作为交易日历。"""
    for ref in ("sh000001", "sh600000", "sz000001"):
        try:
            bars = read_bars(ref, start, end)
        except FileNotFoundError:
            continue
        if bars:
            return [b["date"] for b in bars]
    return []


def dataset_freshness() -> dict:
    """返回数据截止日期，供上层做时效断言。"""
    ref = last_bar("sh000001")
    files = list((VIPDOC / "sh" / "lday").glob("*.day"))
    mtime = None
    if files:
        mtime = datetime.fromtimestamp(max(p.stat().st_mtime for p in files)).isoformat(timespec="seconds")
    return {
        "index_last_date": ref["date"] if ref else None,
        "lday_files_mtime_max": mtime,
        "vipdoc": str(VIPDOC),
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


def _to_int(value: str) -> int:
    return int(str(value).replace("-", "")[:8])


def _fmt_date(d: int) -> str:
    return f"{d // 10000:04d}-{(d // 100) % 100:02d}-{d % 100:02d}"