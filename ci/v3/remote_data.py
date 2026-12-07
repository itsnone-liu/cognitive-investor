"""临时数据桥：只读访问汤圆 `ci.db` 的分钟线（等 P1 受限数据服务化了就换掉）。

为什么需要：pm/am（下午/上午成交额比）这类判断必须用日内分钟线，而本机
`/root/tdx_data/vipdoc/*/minline` 是空的——分钟数据只在汤圆的 `ci.db.intraday_minute`
（78,000 行）。网关只暴露日线，于是 V3 的研究目标一碰到日内问题就 blocked。

安全边界（刻意做窄，宁可不灵活）：
- 只允许 **SELECT**，语句由本模块拼装，不接受调用方传 SQL；
- 代码/日期先用正则白名单校验，校验不过直接拒（防拼串注入）；
- 只连 `mode=ro` 的 SQLite URI，无写路径、无 shell 拼接；
- 结果落本地缓存库，重复查询不再打远端。
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

CODE_RE = re.compile(r"^(sh|sz|bj)?\d{6}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

REMOTE_DB = "/var/lib/ci-data/ci.db"
SSH_HOST = "root@100.93.62.110"

CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS minutes(
  code TEXT, trade_date TEXT, hm TEXT, price REAL, vol REAL, captured_at TEXT,
  PRIMARY KEY(code, trade_date, hm));
CREATE TABLE IF NOT EXISTS fetched(
  code TEXT, trade_date TEXT, rows INTEGER, fetched_at TEXT,
  PRIMARY KEY(code, trade_date));
"""


class BridgeError(RuntimeError):
    pass


def _validate(code: str, trade_date: str) -> str:
    code = (code or "").strip().lower()
    if not CODE_RE.match(code):
        raise BridgeError(f"代码不合法：{code!r}（只接受 6 位数字，可带 sh/sz/bj 前缀）")
    if not DATE_RE.match(trade_date or ""):
        raise BridgeError(f"日期不合法：{trade_date!r}（只接受 YYYY-MM-DD）")
    return code[-6:]


@dataclass
class MinuteBridge:
    cache_path: Path
    remote_db: str = REMOTE_DB
    ssh_host: str = SSH_HOST
    timeout_s: int = 25
    runner: Callable[[list[str], int], str] | None = None

    def __post_init__(self) -> None:
        self.cache_path = Path(self.cache_path)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.cache_path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(CACHE_SCHEMA)
        self._conn.commit()

    # ---------------- 查询 ----------------
    def minutes(self, code: str, trade_date: str) -> dict:
        code6 = _validate(code, trade_date)
        cached = self._cached(code6, trade_date)
        if cached:
            return {"code": code6, "trade_date": trade_date, "rows": cached,
                    "source": "cache"}
        rows = self._fetch(code6, trade_date)
        self._store(code6, trade_date, rows)
        return {"code": code6, "trade_date": trade_date, "rows": rows,
                "source": "remote"}

    def pm_am_ratio(self, code: str, trade_date: str) -> dict:
        """下午/上午成交额比（用 price×vol 近似成交额）。取不到数据就明说。"""
        data = self.minutes(code, trade_date)
        rows = data["rows"]
        if not rows:
            return {"code": data["code"], "trade_date": trade_date, "ok": False,
                    "error": "该日没有分钟数据（可能停牌/未落盘）"}
        am = sum((r["price"] or 0) * (r["vol"] or 0) for r in rows if r["hm"] < "11:30")
        pm = sum((r["price"] or 0) * (r["vol"] or 0) for r in rows if r["hm"] >= "13:00")
        if am <= 0:
            return {"code": data["code"], "trade_date": trade_date, "ok": False,
                    "error": "上午成交额为 0，无法计算比率"}
        tail = [r for r in rows if r["hm"] >= "14:45"]
        return {"code": data["code"], "trade_date": trade_date, "ok": True,
                "pm_am": round(pm / am, 3), "am_amount": round(am, 1),
                "pm_amount": round(pm, 1), "bars": len(rows),
                "tail_bars": [{"hm": r["hm"], "vol": r["vol"]} for r in tail[-6:]],
                "source": data["source"]}

    def pm_am_batch(self, codes: list[str], dates: list[str], *, max_pairs: int = 40) -> dict:
        """批量算 pm/am（研究需要样本，不是单点）。上限防一次打爆远端。"""
        pairs = [(c, d) for c in codes for d in dates][:max_pairs]
        out, errors = [], []
        for code, date in pairs:
            try:
                r = self.pm_am_ratio(code, date)
            except BridgeError as exc:
                errors.append({"code": code, "date": date, "error": str(exc)[:120]})
                continue
            if r.get("ok"):
                out.append({"code": r["code"], "date": date, "pm_am": r["pm_am"],
                            "am_amount": r["am_amount"], "pm_amount": r["pm_amount"]})
            else:
                errors.append({"code": code, "date": date, "error": r.get("error")})
        return {"rows": out, "errors": errors, "requested": len(pairs),
                "ok_count": len(out), "truncated": len(codes) * len(dates) > max_pairs}

    # ---------------- 存取 ----------------
    def _cached(self, code: str, trade_date: str) -> list[dict] | None:
        hit = self._conn.execute("SELECT rows FROM fetched WHERE code=? AND trade_date=?",
                                 (code, trade_date)).fetchone()
        if not hit or int(hit["rows"]) == 0:
            return None
        return [dict(r) for r in self._conn.execute(
            "SELECT code,trade_date,hm,price,vol,captured_at FROM minutes"
            " WHERE code=? AND trade_date=? ORDER BY hm", (code, trade_date))]

    def _store(self, code: str, trade_date: str, rows: list[dict]) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO minutes(code,trade_date,hm,price,vol,captured_at)"
                " VALUES(?,?,?,?,?,?)",
                [(r["code"], r["trade_date"], r["hm"], r["price"], r["vol"],
                  r.get("captured_at", "")) for r in rows])
            self._conn.execute(
                "INSERT OR REPLACE INTO fetched(code,trade_date,rows,fetched_at)"
                " VALUES(?,?,?,datetime('now'))", (code, trade_date, len(rows)))

    def _fetch(self, code: str, trade_date: str) -> list[dict]:
        # 语句完全由本模块拼：code/date 已通过白名单校验，不含引号或分号
        sql = ("SELECT code,trade_date,hm,price,vol,captured_at FROM intraday_minute"
               f" WHERE code='{code}' AND trade_date='{trade_date}' ORDER BY hm")
        code_fn = (
            "import sqlite3,json,sys;"
            f"c=sqlite3.connect('file:{self.remote_db}?mode=ro',uri=True);"
            f"rows=[dict(zip([d[0] for d in cur.description],r)) for cur in "
            f"[c.execute(\"{sql}\")] for r in cur];"
            "print(json.dumps(rows,ensure_ascii=False))")
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.timeout_s}",
               self.ssh_host, f"python3 -c {json.dumps(code_fn)}"]
        run = self.runner or _default_runner
        try:
            out = run(cmd, self.timeout_s + 10)
        except Exception as exc:                          # noqa: BLE001
            raise BridgeError(f"读取远端分钟数据失败：{type(exc).__name__}: {exc}") from exc
        try:
            return json.loads(out or "[]")
        except json.JSONDecodeError as exc:
            raise BridgeError(f"远端返回非 JSON：{out[:200]}") from exc


def _default_runner(cmd: list[str], timeout_s: int) -> str:
    """ssh 主机来自模块常量（不接受调用方输入），无 shell=True。"""
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    if proc.returncode != 0:
        raise BridgeError(f"ssh 退出码 {proc.returncode}: {proc.stderr[:300]}")
    return proc.stdout