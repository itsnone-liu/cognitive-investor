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
        # 不能只按首位猜：深市 15xxxx/16xxxx/18xxxx 是 ETF/LOF（首位 1），
        # 沪市 11xxxx 是可转债（同为 1 开头）。按前缀显式判断，猜错时
        # day_path 还有「换个市场找同名文件」的兜底。
        if c.startswith(("6", "9", "5", "11", "13", "50", "51", "52", "56", "58", "68")):
            market = "sh"
        elif c.startswith(("0", "3", "15", "16", "18", "12", "19", "20", "39")):
            market = "sz"
        elif c.startswith(("4", "8", "92")):
            market = "bj"
        else:
            market = "sh"
    return market, c


FUND_PREFIX_SZ = ("15", "16", "18", "10", "11", "12")   # 深市 基金/可转债/债
FUND_PREFIX_SH = ("5", "1", "2")                        # 沪市 ETF/LOF/债（5x）

def price_scale(code: str) -> float:
    """TDX .day 价格标度：股票按分（/100），基金/债券按厘（/1000）。

    实测：sh510300 原始收盘 4159 → /100 得 41.59（错，真值 4.159）→ /1000 正确；
    sh600519 原始 147236 → /100 得 1472.36 正确。不修的话，ETF 的日线、市值、
    NAV 都会大 10 倍（尾盘/午盘成交价用的是分时库，标度是对的，两者会对不上）。
    """
    m, c6 = normalize_code(code)
    try:
        m = day_path(code).parent.parent.name  # 实际文件所在市场
    except Exception:  # noqa: BLE001
        pass
    if m == "sz" and c6[:2] in FUND_PREFIX_SZ:
        return 1000.0
    if m == "sh" and c6[:1] in FUND_PREFIX_SH and not c6.startswith(("60", "68")):
        return 1000.0
    if m == "bj" and c6[:2] in ("43", "83", "87", "92"):
        return 100.0
    return 100.0


def day_path(code: str) -> Path:
    market, c6 = normalize_code(code)
    # 兜底：推断的市场没有该文件时，按 sh/sz/bj 顺序找同名 .day（防止代码段调整/漏配）
    for m in (market, *[x for x in ("sh", "sz", "bj") if x != market]):
        p = VIPDOC / m / "lday" / f"{m}{c6}.day"
        if p.exists():
            return p
    return VIPDOC / market / "lday" / f"{market}{c6}.day"


def read_bars(code: str, start: str | None = None, end: str | None = None,
              limit: int | None = None) -> list[dict]:
    """读取日线。start/end 为 YYYY-MM-DD 或 YYYYMMDD，闭区间。"""
    path = day_path(code)
    if not path.exists():
        raise FileNotFoundError(f"no data file for {code} ({path})")

    s = _to_int(start) if start else 0
    e = _to_int(end) if end else 99991231

    scale = price_scale(code)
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
            "open": round(o / scale, 3),
            "high": round(h / scale, 3),
            "low": round(l / scale, 3),
            "close": round(c / scale, 3),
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
    scale = price_scale(code)
    return {
        "date": _fmt_date(d),
        "open": round(o / scale, 3),
        "high": round(h / scale, 3),
        "low": round(l / scale, 3),
        "close": round(c / scale, 3),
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

# --------------------------------------------------------------------------
# 市场宽度（官方口径复算）
# --------------------------------------------------------------------------
# 为什么不用 880005/880006 的日线：
#   那两个是通达信自编指标，日线接口对这些合成分支经常取不到（get_bars 返回空，
#   于是口径校验里 official_daily 永远是 null，只能人工复核）。这里改为从**本地
#   日线全样本**直接复算：上涨家数 = close > prev_close 的个数，涨停家数 = 收盘价
#   顶到涨停价的个数。口径可解释、可复现、不依赖网络。
BREADTH_CACHE: dict[str, tuple[float, dict]] = {}
BREADTH_TTL_S = 600.0


def _last_two(p: Path) -> tuple[dict, dict] | None:
    try:
        n = p.stat().st_size // 32
        if n < 2:
            return None
        with p.open("rb") as f:
            f.seek((n - 2) * 32)
            raw = f.read(64)
        a, b = RECORD.unpack(raw[:32]), RECORD.unpack(raw[32:])
        return (_rec(a), _rec(b))
    except OSError:
        return None


def _rec(r: tuple) -> dict:
    d, o, h, l, c, amt, vol, _ = r
    return {"date": _fmt_date(d), "open": o / 100, "high": h / 100, "low": l / 100,
            "close": c / 100, "amount": amt, "volume": vol}


def breadth(day: str | None = None, *, markets: tuple[str, ...] = ("sh", "sz", "bj")) -> dict:
    """复算某交易日（默认最新有数据日）的 A 股宽度。

    只统计主市场里有当日成交的股票（停牌/无成交跳过）；ST 用名称缓存里 is_st 判定，
    缓存缺失时按板块给默认涨跌幅（宁可判漏，不虚报涨停）。
    """
    import time as _t

    from ci.gateway import meta as meta_mod  # 延迟导入，避免循环

    stamp = max((f.stat().st_mtime for m in markets
                 for f in (VIPDOC / m / "lday").glob("*.day")), default=0.0)
    ref = last_bar("sh000001") or {}
    day = (day or ref.get("date") or "").replace("-", "")
    day_iso = f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 else day
    key = f"{day}|{','.join(markets)}|{stamp}"
    hit = BREADTH_CACHE.get(key)
    if hit and _t.time() - hit[0] < BREADTH_TTL_S:
        return hit[1]

    latest_iso = (ref.get("date") or "")
    fast = latest_iso == day_iso          # 最新一天：只读每条记录的最后两行
    up = down = flat = limit_up = limit_down = 0
    suspended = no_prev = 0
    per_market = {m: {"up": 0, "down": 0, "n": 0} for m in markets}
    for m in markets:
        d = VIPDOC / m / "lday"
        if not d.is_dir():
            continue
        for p in d.iterdir():
            if p.suffix != ".day":
                continue
            code = p.stem
            if not _is_stock(m, code):
                continue
            if fast:
                pair = _last_two(p)
                if not pair:
                    continue
                prev, cur = pair
            else:
                bars = read_bars(code, day_iso, day_iso)
                if len(bars) < 1:
                    suspended += 1
                    continue
                cur = bars[-1]
                prev = bars[-2] if len(bars) >= 2 else None
                if prev is None:
                    # 历史日：向前取一天的前收盘
                    allb = read_bars(code, None, day_iso, limit=2)
                    prev = allb[-2] if len(allb) >= 2 else None
                    if prev is None:
                        no_prev += 1
                        continue
            if cur["date"] != day_iso:
                suspended += 1
                continue
            pc, c = prev["close"], cur["close"]
            if pc <= 0 or c <= 0:
                no_prev += 1
                continue
            per_market[m]["n"] += 1
            if c > pc:
                up += 1
                per_market[m]["up"] += 1
            elif c < pc:
                down += 1
                per_market[m]["down"] += 1
            else:
                flat += 1
            # 涨停/跌停：收盘价顶在限价上（容差半分钱）
            st = False
            try:
                st = bool(meta_mod.ensure([code]).get(code, {}).get("is_st"))
            except Exception:  # noqa: BLE001 - 元信息不可用时按非 ST 处理
                st = False
            pct = meta_mod.price_limit_pct(code, st)
            if c >= round(pc * (1 + pct), 2) - 0.005:
                limit_up += 1
            elif c <= round(pc * (1 - pct), 2) + 0.005:
                limit_down += 1

    n = up + down + flat
    available = n > 0
    out = {
        "date": day_iso,
        "available": available,
        "data_through": latest_iso,
        "note": None if available else
                f"本地日线还没有 {day_iso} 的数据（最新到 {latest_iso}，约 18:00 落盘）",
        "advancers": up, "decliners": down, "unchanged": flat,
        "limit_up": limit_up, "limit_down": limit_down,
        "universe": n, "stale_or_suspended": suspended, "no_prev_close": no_prev,
        "by_market": per_market,
        "method": "tdx vipdoc lday 全样本（沪深北）复算：advancers=close>prev_close；"
                  "limit_up=close 达 prev_close*(1+涨跌幅限制)（容差 0.005）",
        "as_of": datetime.now().isoformat(timespec="seconds"),
    }
    BREADTH_CACHE[key] = (_t.time(), out)
    return out
