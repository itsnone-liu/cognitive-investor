"""证券元信息：名称、板块、ST 标记（用于涨跌幅限制判定）。

来源：腾讯行情 qt.gtimg.cn（GBK），按需批量拉取并缓存到本地 SQLite。
缓存是必要的：否则每天判涨跌停都要联网。
"""
from __future__ import annotations

import os
import sqlite3
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

CACHE = Path(os.environ.get("CI_META_DB", "/root/project/workspace/cognitive-investor/var/security_meta.db"))
UA = "Mozilla/5.0 (compatible; cognitive-investor/0.1)"
TTL_DAYS = 7


def _conn() -> sqlite3.Connection:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE, timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS security_meta(
        code TEXT PRIMARY KEY, name TEXT, board TEXT, is_st INTEGER,
        updated_at TEXT)""")
    return conn


def board_of(code: str) -> str:
    c = str(code)[-6:]
    if c.startswith("688") or c.startswith("689"):
        return "star"
    if c.startswith("300") or c.startswith("301"):
        return "gem"
    if c[0] in ("4", "8") or c.startswith("920"):
        return "bj"
    return "main"


def price_limit_pct(code: str, is_st: bool) -> float:
    board = board_of(code)
    if board == "bj":
        return 0.30
    if board in ("star", "gem"):
        return 0.20
    return 0.05 if is_st else 0.10


def _fetch_names(codes: list[str]) -> dict[str, str]:
    if not codes:
        return {}
    symbols = []
    for c in codes:
        c6 = str(c)[-6:]
        mkt = "sh" if c6[0] == "6" else ("sz" if c6[0] in "03" else "bj")
        symbols.append(f"{mkt}{c6}")
    out: dict[str, str] = {}
    for i in range(0, len(symbols), 60):
        batch = symbols[i:i + 60]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Referer": "https://finance.qq.com"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
        except Exception:  # noqa: BLE001
            continue
        try:
            text = raw.decode("gb18030", "replace")
        except Exception:  # noqa: BLE001
            continue
        for line in text.split(";"):
            line = line.strip()
            if not line.startswith("v_") or "=" not in line:
                continue
            _, _, payload = line.partition("=")
            parts = payload.strip().strip('"').split("~")
            if len(parts) < 3:
                continue
            code6 = parts[2]
            out[code6] = parts[1]
    return out


def ensure(codes: list[str], force: bool = False) -> dict[str, dict]:
    """返回 {code6: {name, board, is_st}}；缺失或过期时联网补齐。"""
    codes6 = sorted({str(c)[-6:] for c in codes})
    conn = _conn()
    cutoff = (datetime.now() - timedelta(days=TTL_DAYS)).isoformat()
    have: dict[str, dict] = {}
    stale: list[str] = []
    for i in range(0, len(codes6), 500):
        chunk = codes6[i:i + 500]
        q = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT code, name, board, is_st, updated_at FROM security_meta WHERE code IN ({q})",
            chunk).fetchall()
        for code, name, board, is_st, updated in rows:
            if force or not updated or updated < cutoff:
                stale.append(code)
            else:
                have[code] = {"name": name, "board": board, "is_st": bool(is_st)}
    missing = [c for c in codes6 if c not in have and c not in stale]

    to_fetch = missing + stale
    if to_fetch:
        names = _fetch_names(to_fetch)
        now = datetime.now().isoformat(timespec="seconds")
        for c in to_fetch:
            name = names.get(c, "")
            if not name:
                continue
            is_st = 1 if ("ST" in name.upper() or "退" in name) else 0
            row = {"name": name, "board": board_of(c), "is_st": bool(is_st)}
            have[c] = row
            conn.execute(
                "INSERT OR REPLACE INTO security_meta(code,name,board,is_st,updated_at)"
                " VALUES(?,?,?,?,?)", (c, name, row["board"], is_st, now))
    conn.commit()
    conn.close()

    return {c: have.get(c) or {"name": "", "board": board_of(c), "is_st": False}
            for c in codes6}