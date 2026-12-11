"""V3 预算网关：所有模型调用的唯一出口 + 两阶段记账。

为什么需要它（P0 实测）：
- `ci/llm/router.py` 的 `daily_usage()` 只是**事后统计**，没有预留；
- `ci/agent/runner.py` 的 token 按单 run 累加，续跑从零开始；
- `dsh-learning`（A 线夜间学习）**完全没有 token 计量**——19 张表无 usage 列。

于是"每日 token 上限"无法成为硬约束。本模块给出最小可用实现：

1. **两阶段**：调用前按 `估计输入 + 最大输出` 原子预留；完成后按实际 usage 结算，
   差额释放。未结算的请求继续占额度，所以并发/挂死都不会突破上限。
2. **失败与重试计入**：每次调用（含 fallback、子 Agent）都是一条记录。
3. **usage 缺失**：按预留额（保守上界）扣，并标记 `unknown`，不允许"没数据就不算"。
4. **跨日归属**：以创建时的自然日归属，跨午夜未结调用不会漂到次日（固定规则）。
5. **不可核验即停**：`remaining()` 触底后 `reserve()` 直接抛异常；调用方必须停止
   自主调用（交易保底额度由调用方在 reserve 时用不同 pool 区分）。

只用 stdlib（sqlite3），不引入依赖；单进程单写者假设下 SQLite 足够。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

SCHEMA = """
CREATE TABLE IF NOT EXISTS pools(
  day TEXT NOT NULL, pool TEXT NOT NULL, limit_tokens INTEGER NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY(day, pool));

CREATE TABLE IF NOT EXISTS reservations(
  id TEXT PRIMARY KEY, day TEXT NOT NULL, pool TEXT NOT NULL,
  reserved INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- held | settled | unknown | void
  meta_json TEXT, created_at TEXT NOT NULL, settled_at TEXT);

CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, reservation_id TEXT NOT NULL, day TEXT NOT NULL, pool TEXT NOT NULL,
  provider TEXT, model TEXT, request_id TEXT,
  input_tokens INTEGER, output_tokens INTEGER,
  reasoning_tokens INTEGER, cache_tokens INTEGER,
  cost_basis TEXT, note TEXT, created_at TEXT NOT NULL);

-- 预留与实际消耗的偏差（2026-12-12）。
-- 用途：估算系数（charsPerToken 等）需要按**模型**校准，
-- 而校准需要历史偏差样本。正数 = 实际超过预留（估算偏低）。
CREATE TABLE IF NOT EXISTS deviations(
  id TEXT PRIMARY KEY, reservation_id TEXT NOT NULL, day TEXT NOT NULL, pool TEXT NOT NULL,
  provider TEXT, model TEXT, purpose TEXT,
  reserved INTEGER NOT NULL, charged INTEGER NOT NULL,
  deviation INTEGER NOT NULL, ratio REAL,
  est_input INTEGER, max_output INTEGER, breakdown TEXT,
  cache_tokens INTEGER DEFAULT 0,
  created_at TEXT NOT NULL);
"""

DEFAULT_POOL = "default"
TRADE_POOL = "trade"


def _pid_alive(pid: int) -> bool:
    """pid 是否还活着（只在本机能判断）。

    ⚠️ 跨机器时**判不出来** ⇒ 调用方必须保守（当作活着，不回收）。
    """
    if not pid or pid <= 0:
        return True
    if os.name == "nt":                       # pragma: no cover - Windows 分支
        # Windows 没有 POSIX kill(pid,0) ⇒ 用 ctypes 查进程句柄。
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32      # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:                        # noqa: BLE001
            return True                         # 判不出来 ⇒ 保守
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                             # 存在但无权限 ⇒ 活着
    except OSError:
        return True
    return True


class BudgetExceeded(RuntimeError):
    """额度不足。调用方必须停止自主调用，不得降级为"少记一点"。"""


@dataclass
class Reservation:
    id: str
    day: str
    pool: str
    reserved: int


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class BudgetGateway:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False + 进程内 RLock：DSH 主子 Agent 可能在多个线程里
        # 同时记账；跨进程互斥由 BEGIN IMMEDIATE 保证。
        self._conn = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        self._lock = threading.RLock()
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        # ⚠️ **WAL**：让"读"不挡"写"。
        #    账本服务（dorgu）长期开着 budget.db；模型网关（另一个进程）
        #    要写同一本账。默认的 rollback journal 是**一人写**⇒ 报
        #    "database is locked"（2026-12-12 实测：网关记 usage 一直失败）。
        #    WAL 下读者不挡写者 ⇒ 两边能共存。
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.commit()
        self._migrate_columns()

    def _migrate_columns(self) -> None:
        """给已有的表补上后加的列。

        ## 为什么需要

        `CREATE TABLE IF NOT EXISTS` **不会**给已存在的表加新列。
        2026-12-12 加的 `deviations.cache_tokens` 在既有库
        （小白马那份 budget.db）上不会自动出现
        ⇒ 之后 INSERT 会报 "table deviations has no column named cache_tokens"。

        ⇒ 幂等补列（ADD COLUMN 在已存在时报错，忽略即可）。
        """
        try:
            existing = {r["name"] for r in self._conn.execute(
                "PRAGMA table_info(deviations)")}
        except sqlite3.Error:
            return
        if "cache_tokens" in existing:
            return
        try:
            self._conn.execute(
                "ALTER TABLE deviations ADD COLUMN cache_tokens INTEGER DEFAULT 0")
            self._conn.commit()
        except sqlite3.Error:
            pass          # 已被别的进程加过——忽略

    # ---------------- 额度池 ----------------
    def set_limit(self, day: str, limit_tokens: int, pool: str = DEFAULT_POOL) -> None:
        """设定某日某池上限。重复设定视为修正（只影响当日，不改历史记录）。"""
        if limit_tokens <= 0:
            raise ValueError("limit_tokens 必须 > 0")
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO pools(day,pool,limit_tokens,created_at) VALUES(?,?,?,?)"
                " ON CONFLICT(day,pool) DO UPDATE SET limit_tokens=excluded.limit_tokens",
                (day, pool, int(limit_tokens), _now()))

    def ensure_day(self, day: str, limits: dict[str, int]) -> dict[str, int]:
        """按策略给某日建池（已存在的不动）。跨日不自动继承额度——必须显式建。"""
        created = {}
        for pool, limit in limits.items():
            if self.limit(day, pool) <= 0:
                self.set_limit(day, int(limit), pool=pool)
                created[pool] = int(limit)
        return created

    def limit(self, day: str, pool: str = DEFAULT_POOL) -> int:
        row = self._conn.execute(
            "SELECT limit_tokens FROM pools WHERE day=? AND pool=?", (day, pool)).fetchone()
        return int(row[0]) if row else 0

    def used(self, day: str, pool: str = DEFAULT_POOL) -> tuple[int, int]:
        """返回 (已结算实际, 仍被占用的预留)。"""
        spent = self._conn.execute(
            "SELECT coalesce(sum(spent),0) FROM reservations"
            " WHERE day=? AND pool=? AND status IN ('settled','unknown')",
            (day, pool)).fetchone()[0]
        held = self._conn.execute(
            "SELECT coalesce(sum(reserved),0) FROM reservations"
            " WHERE day=? AND pool=? AND status='held'", (day, pool)).fetchone()[0]
        return int(spent), int(held)

    def remaining(self, day: str, pool: str = DEFAULT_POOL) -> int:
        limit = self.limit(day, pool)
        spent, held = self.used(day, pool)
        return limit - spent - held

    # ---------------- 两阶段 ----------------
    def reserve(self, day: str, est_input: int, max_output: int, *,
                pool: str = DEFAULT_POOL, meta: dict[str, Any] | None = None) -> Reservation:
        """原子预留。额度不足抛 BudgetExceeded；不提供"先调用后补记"。

        ## 超发怎么办（2026-12-12）

        预留是**估算**上界，实际消耗可能超过预留（估算偏低）。
        `settle()` 允许 charged > reserved ⇒ 已结算额可能超过当日上限。
        ⇒ 这里在预留时**额外检查已结算额**：一旦已用超过上限，
        即使还有"名义额度"也拒绝新的调用。

        这不是"提前熔断"，是**真实记账后的硬停**：超发已经发生了，
        继续放行只会让偏离更大。
        """
        need = max(0, int(est_input)) + max(0, int(max_output))
        if self.limit(day, pool) <= 0:
            raise BudgetExceeded(f"{day}/{pool} 未设定额度，拒绝调用（无额度不得外呼）")
        with self._lock, self._conn:          # 显式事务：读-改-写原子
            self._conn.execute("BEGIN IMMEDIATE")
            spent, held = self.used(day, pool)
            limit = self.limit(day, pool)
            if spent > limit:
                # ⚠️ 已经超发（估算偏低导致）⇒ 停止新增调用。
                self._conn.execute("ROLLBACK")
                raise BudgetExceeded(
                    f"{day}/{pool} 已超上限：上限 {limit}，已实际用 {spent}"
                    f"（超发 {spent - limit}）。停止新增调用；"
                    f"请检查估算系数是否偏低。")
            if spent + held + need > limit:
                self._conn.execute("ROLLBACK")
                raise BudgetExceeded(
                    f"{day}/{pool} 额度不足：上限 {limit}，"
                    f"已用 {spent}，占用 {held}，本次需 {need}")
            rid = uuid.uuid4().hex
            self._conn.execute(
                "INSERT INTO reservations(id,day,pool,reserved,status,meta_json,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (rid, day, pool, need, "held",
                 json.dumps(meta or {}, ensure_ascii=False), _now()))
        return Reservation(id=rid, day=day, pool=pool, reserved=need)

    def settle(self, res: Reservation, *, input_tokens: int | None,
               output_tokens: int | None, provider: str = "", model: str = "",
               request_id: str = "", reasoning_tokens: int = 0, cache_tokens: int = 0,
               cost_basis: str = "reported", note: str = "") -> dict:
        """按实际 usage 结算并释放差额。

        `input_tokens`/`output_tokens` 为 None（供应商没给/超时）时按**预留额**
        全额计入，状态标 `unknown`——宁可高估，不许漏记。

        `usage_partial=True` 表示"部分 usage 已知、部分未知"（例如一次逻辑调用里
        有一层 fallback 超时没给 usage，其余层正常返回）。这种情况不能当成完整
        usage 结算：未知的部分按预留额兜底，总额取"已知部分 + 未知部分的保守估计"，
        状态标 `unknown`。见 `settle_partial`。
        """
        unknown = input_tokens is None or output_tokens is None
        # ⚠️⚠️ 2026-12-12 修正：**billed input 是三个互斥字段之和**。
        #
        # DSH 的 TokenUsage 文档原话（dsh-llm/lib/types/types.d.ts:155-157）：
        #   "Counts are DISJOINT: `inputTokens` is uncached input only;
        #    cached input is reported separately as `cacheReadTokens`/
        #    `cacheWriteTokens` (billed input = sum of the three)."
        #
        # ⇒ 只算 `input + output` 会把**缓存命中的输入整段丢掉**。
        #   实测（小白马 alpha）：真实 usage 是
        #     {inputTokens:58, outputTokens:3, totalTokens:10557, cacheReadTokens:10496}
        #   旧口径只记 61 ⇒ 偏差比 0.017（少记 ~170 倍）。
        #
        #   缓存命中是最省钱的那些 token，但它仍然是 provider 侧的计量
        #   （占上下文窗口、占 provider 配额）⇒ 必须记。
        actual = int(res.reserved if unknown else
                     int(input_tokens) + int(output_tokens) + int(cache_tokens))
        actual = max(0, actual)
        status = "unknown" if unknown else "settled"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT status,reserved FROM reservations WHERE id=?", (res.id,)).fetchone()
            if row is None:
                self._conn.execute("ROLLBACK")
                raise ValueError(f"未知预留: {res.id}")
            if row["status"] != "held":
                self._conn.execute("ROLLBACK")
                raise ValueError(f"预留 {res.id} 已结算（{row['status']}），拒绝重复结算")
            self._conn.execute(
                "UPDATE reservations SET status=?, spent=?, settled_at=? WHERE id=?",
                (status, actual, _now(), res.id))
            self._conn.execute(
                "INSERT INTO calls(id,reservation_id,day,pool,provider,model,request_id,"
                "input_tokens,output_tokens,reasoning_tokens,cache_tokens,cost_basis,note,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, res.id, res.day, res.pool, provider, model, request_id,
                 input_tokens, output_tokens, reasoning_tokens, cache_tokens, cost_basis,
                 note or ("usage 缺失，按预留额计入" if unknown else ""), _now()))
            self._record_deviation(res, actual, provider, model, cache_tokens)
        return {"reservation_id": res.id, "status": status, "charged": actual,
                "released": res.reserved - actual if not unknown else 0}

    def _record_deviation(self, res: Reservation, actual: int,
                          provider: str = "", model: str = "",
                          cache_tokens: int = 0) -> None:
        """记一条"预留 vs 实际"的偏差样本。

        ## 为什么要有这张表（2026-12-12）

        预算是**估算**上界。实际消耗可能超过预留（估算偏低）。
        要校准估算系数（`charsPerToken` 等），就需要**按模型**的历史偏差样本：
        哪些模型经常低估、低估多少倍。

        ⇒ 每次结算都记一条：reserved / charged / deviation / ratio，
        外加预留时的估算明细（est_input / max_output / breakdown）。
        """
        meta: dict[str, Any] = {}
        try:
            row = self._conn.execute(
                "SELECT meta_json FROM reservations WHERE id=?", (res.id,)).fetchone()
            if row and row["meta_json"]:
                meta = json.loads(row["meta_json"])
        except (json.JSONDecodeError, TypeError):
            meta = {}
        breakdown = meta.get("breakdown")
        self._conn.execute(
            "INSERT INTO deviations(id,reservation_id,day,pool,provider,model,purpose,"
            "reserved,charged,deviation,ratio,est_input,max_output,breakdown,"
            "cache_tokens,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, res.id, res.day, res.pool, provider, model,
             meta.get("purpose"), res.reserved, actual, actual - res.reserved,
             (actual / res.reserved) if res.reserved else None,
             meta.get("est_input"), meta.get("max_output"),
             json.dumps(breakdown, ensure_ascii=False) if breakdown else None,
             int(cache_tokens or 0),
             _now()))

    def calibration(self, day: str, pool: str = DEFAULT_POOL) -> dict:
        """按模型汇总偏差——用来校准估算系数。

        返回每个模型的：样本数、预留均值、实际均值、比值中位数、
        以及"实际超过预留"的次数（低估率）。
        """
        rows = self._conn.execute(
            "SELECT provider, model, reserved, charged, deviation FROM deviations"
            " WHERE day=? AND pool=?", (day, pool)).fetchall()
        by: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = f"{r['provider'] or '?'}/{r['model'] or '?'}"
            b = by.setdefault(key, {
                "samples": 0, "reserved_sum": 0, "charged_sum": 0,
                "over_count": 0, "ratios": [],
            })
            b["samples"] += 1
            b["reserved_sum"] += int(r["reserved"] or 0)
            b["charged_sum"] += int(r["charged"] or 0)
            if int(r["deviation"] or 0) > 0:
                b["over_count"] += 1
            if r["reserved"]:
                b["ratios"].append(int(r["charged"] or 0) / int(r["reserved"]))
        out: dict[str, Any] = {}
        for key, b in by.items():
            ratios = sorted(b["ratios"])
            mid = len(ratios) // 2
            median = ratios[mid] if ratios else None
            if ratios and len(ratios) % 2 == 0:
                median = (ratios[mid - 1] + ratios[mid]) / 2
            out[key] = {
                "samples": b["samples"],
                "avg_reserved": b["reserved_sum"] // max(1, b["samples"]),
                "avg_charged": b["charged_sum"] // max(1, b["samples"]),
                "median_ratio": round(median, 3) if median is not None else None,
                "underestimated_rate": round(b["over_count"] / max(1, b["samples"]), 3),
            }
        return {"day": day, "pool": pool, "models": out}

    def settle_partial(self, res: Reservation, *, known_input: int, known_output: int,
                       unknown_count: int, provider: str = "", model: str = "",
                       request_id: str = "", note: str = "") -> dict:
        """部分 usage 已知、部分未知时的结算（保守高估，不许漏记）。

        一次逻辑调用内部可能 fallback 多次；其中某一层超时/网络失败时**供应商没给
        usage**。旧实现把每层 usage 求和后按 `settled` 记账——那一层的真实消耗被
        当成 0 抹掉了。这与本模块 docstring 的"宁可高估，不许漏记"直接矛盾。

        现在：未知层按"该层预留上界"折算。总计 = 已知部分 + 未知部分 × 单层上界，
        状态标 `unknown`，差额不释放。
        """
        unknown_count = max(0, int(unknown_count))
        known = max(0, int(known_input) + int(known_output))
        if unknown_count == 0:
            return self.settle(res, input_tokens=known_input, output_tokens=known_output,
                               provider=provider, model=model, note=note)
        # 单层上界：预留额按层数摊（至少 1）
        per_layer = max(1, res.reserved // max(1, unknown_count + 1))
        charged = known + per_layer * unknown_count
        charged = max(charged, known)
        charged = min(charged, res.reserved) if res.reserved > 0 else charged
        status = "unknown"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT status,reserved FROM reservations WHERE id=?", (res.id,)).fetchone()
            if row is None:
                self._conn.execute("ROLLBACK")
                raise ValueError(f"未知预留: {res.id}")
            if row["status"] != "held":
                self._conn.execute("ROLLBACK")
                raise ValueError(f"预留 {res.id} 已结算（{row['status']}），拒绝重复结算")
            self._conn.execute(
                "UPDATE reservations SET status=?, spent=?, settled_at=? WHERE id=?",
                (status, charged, _now(), res.id))
            self._conn.execute(
                "INSERT INTO calls(id,reservation_id,day,pool,provider,model,request_id,"
                "input_tokens,output_tokens,reasoning_tokens,cache_tokens,cost_basis,note,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, res.id, res.day, res.pool, provider, model, request_id,
                 known_input, known_output, 0, 0, "partial",
                 (note or "") + f"；{unknown_count} 次调用 usage 缺失，按保守上界计入",
                 _now()))
        return {"reservation_id": res.id, "status": status, "charged": charged,
                "released": 0, "unknown_calls": unknown_count}

    def reap_stale(self, *, day: str | None = None, pool: str = DEFAULT_POOL,
                    host: str | None = None) -> list[dict[str, Any]]:
        """回收**持有者已死**的 held 预留。

        ## 为什么需要它（2026-12-12 实测）

        预算网关的预留发生在**迭代开始时**（async generator 的第一次 `next()`）。
        如果那之后进程被杀掉（超时、被 kill、机器重启），
        结算永远跑不到 ⇒ 预留永远停在 `held` ⇒
        **可用额度越来越少，且是假占用**。

        实测：小白马账本里挂着一笔 109,506 token 的 held 预留，calls=0
        —— 请求根本没发出去，额度却被占着。

        ## 判定规则（不是"按时间盲放"）

        用户 2026-12-12 明确指出：
        > 不要简单地按时间自动释放预留额度，
        > 因为相关模型请求可能已经发生并产生消耗。

        ⇒ 回收依据是**持有者进程是否还活着**：

        | 情况 | 处理 |
        |---|---|
        | 持有者 pid 在**同一台机器**且**已不存在** | 回收（按 `unknown` 结算＝按预留额计入） |
        | 持有者 pid 还活着 | **不动**（请求可能正在进行） |
        | 持有者在**别的机器** | **不动**（本机判不了死活） |
        | 记录里没有 pid | **不动**（判不出来 ⇒ 保守） |

        ⇒ 回收时按**保守上界**结算（`unknown`，等于按预留额计入），
        而不是 void（= 一分不扣）。因为"进程死了"不等于"请求没发生"：
        请求可能已经发出并产生了消耗，只是结算没跑到。
        宁可高估，不许漏记（与本模块一贯口径一致）。

        `host` 缺省用当前主机名——**跨机器共享账本时要显式传**，
        否则会把别的机器的预留误判成"同机且已死"。

        返回被回收的预留摘要。
        """
        import socket
        my_host = host or socket.gethostname()
        rows = self._conn.execute(
            "SELECT id,day,pool,reserved,meta_json,created_at FROM reservations"
            " WHERE status='held'" + (" AND day=?" if day else "") +
            " AND pool=?", (day, pool) if day else (pool,)).fetchall()
        reaped: list[dict[str, Any]] = []
        for row in rows:
            meta: dict[str, Any] = {}
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (json.JSONDecodeError, TypeError):
                meta = {}
            owner_pid = meta.get("owner_pid")
            owner_host = meta.get("owner_host")
            if not owner_pid or owner_host != my_host:
                continue                      # 判不出来 ⇒ 不动
            if _pid_alive(int(owner_pid)):
                continue                      # 持有者还活着 ⇒ 不动
            # 持有者已死 ⇒ 按保守上界结算（unknown）
            with self._lock, self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                cur = self._conn.execute(
                    "SELECT status FROM reservations WHERE id=?", (row["id"],)).fetchone()
                if cur is None or cur["status"] != "held":
                    self._conn.execute("ROLLBACK")
                    continue
                self._conn.execute(
                    "UPDATE reservations SET status='unknown', spent=reserved,"
                    " settled_at=?, meta_json=? WHERE id=?",
                    (_now(), json.dumps({**meta, "reaped": "owner-dead"},
                                       ensure_ascii=False), row["id"]))
                self._conn.execute(
                    "INSERT INTO calls(id,reservation_id,day,pool,provider,model,request_id,"
                    "input_tokens,output_tokens,reasoning_tokens,cache_tokens,cost_basis,note,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, row["id"], row["day"], row["pool"],
                     meta.get("provider", ""), meta.get("model", ""), "",
                     None, None, 0, 0, "reaped",
                     "持有进程已死，按预留额（保守上界）计入", _now()))
            reaped.append({"id": row["id"], "day": row["day"], "pool": row["pool"],
                           "reserved": row["reserved"], "created_at": row["created_at"]})
        return reaped

    def record_usage(self, day: str, *, input_tokens: int, output_tokens: int,
                     provider: str = "", model: str = "",
                     cost_basis: str = "reported", note: str = "",
                     pool: str = DEFAULT_POOL) -> dict:
        """**直接**记一笔已发生的消耗（不走预留）。

        ## 为什么需要（2026-12-12 模型网关）

        模型网关那一侧：请求**已经打到上游了**（钱已经花了），
        这时候额度可能刚好触顶 ⇒ `reserve()` 会抛 BudgetExceeded
        ⇒ 如果记账依赖"先预留后结算"，这笔就**记不进去**
        ⇒ 账本会永远偏小 ⇒ 网关那道闸门形同虚设。

        ⇒ 真实发生的消耗必须**无条件记进去**（哪怕超了上限）。
        超额由 `report` 的 `over_limit`/`over_by` 暴露，由上层决定停机。

        ⚠️ 这**不是**给普通调用方开后门：普通路径仍走 reserve→settle。
        这里只给"钱已经花了、必须记账"的情形用。
        """
        actual = max(0, int(input_tokens) + int(output_tokens))
        self._conn.execute(
            "INSERT INTO calls(id,reservation_id,day,pool,provider,model,request_id,"
            "input_tokens,output_tokens,reasoning_tokens,cache_tokens,cost_basis,note,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"rc_{uuid.uuid4().hex}", "", day, pool, provider, model, "",
             int(input_tokens), int(output_tokens), 0, 0, cost_basis, note, _now()))
        # ⚠️ 已结算额住在 `reservations.spent` 里（`pools` 只有上限）⇒
        #    要让 `used()` 算得到它，得建一条**已结算**的预留记录。
        #    （2026-12-12 实测：先写成 "UPDATE pools SET spent_tokens..." ⇒
        #     报 "no such column: spent_tokens" ⇒ 账本一直是 0。）
        rid = f"rc_{uuid.uuid4().hex}"
        self._conn.execute(
            "INSERT INTO reservations(id,day,pool,reserved,spent,status,meta_json,"
            "created_at,settled_at) VALUES(?,?,?,?,?,'settled',?,?,?)",
            (rid, day, pool, actual, actual,
             json.dumps({"note": note, "source": "record_usage"}, ensure_ascii=False),
             _now(), _now()))
        self._conn.commit()
        return {"charged": actual, "day": day, "pool": pool}

    def load(self, reservation_id: str) -> Reservation:
        """按 id 取回预留的**权威**记录。

        ## 为什么需要这个方法（2026-12-12）

        结算方（DSH 侧的预算插件）只拿着 `reservation_id`——它没有、也不该有
        day/pool/reserved 这些字段（那是账本自己的事实）。
        若调用方自己拼一个 `Reservation` 传进来，`day`/`pool`/`reserved`
        会是错的 ⇒ 结算会写到错误的池子、差额释放量也会算错
        （实测：charged 正确但 released 变成负数，calls 表按模型汇总也是空的）。

        ⇒ **账本的字段只能来自账本自己**。调用方给 id，本方法读权威行。
        """
        row = self._conn.execute(
            "SELECT id,day,pool,reserved FROM reservations WHERE id=?",
            (reservation_id,)).fetchone()
        if row is None:
            raise ValueError(f"未知预留: {reservation_id}")
        return Reservation(id=row["id"], day=row["day"], pool=row["pool"],
                           reserved=int(row["reserved"]))

    def void(self, res: Reservation, note: str = "") -> None:
        """取消预留（例如调用前就失败、根本没发出请求）。已发请求不得 void。"""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE reservations SET status='void', spent=0, settled_at=?, meta_json=?"
                " WHERE id=? AND status='held'",
                (_now(), json.dumps({"void_note": note}, ensure_ascii=False), res.id))

    # ---------------- 便捷包装 ----------------
    def call(self, day: str, fn: Callable[[], dict], *, est_input: int, max_output: int,
             pool: str = DEFAULT_POOL, meta: dict[str, Any] | None = None) -> dict:
        """预留 → 执行 → 结算。`fn` 需返回含 input_tokens/output_tokens 的 dict。

        异常路径：`fn` 抛错时按预留额结算并标记 unknown（失败也要记，否则重试会漏账）。
        """
        res = self.reserve(day, est_input, max_output, pool=pool, meta=meta)
        try:
            out = fn()
        except Exception:
            self.settle(res, input_tokens=None, output_tokens=None, cost_basis="error")
            raise
        return self.settle(res, input_tokens=out.get("input_tokens"),
                           output_tokens=out.get("output_tokens"),
                           provider=out.get("provider", ""), model=out.get("model", ""),
                           request_id=out.get("request_id", ""),
                           reasoning_tokens=out.get("reasoning_tokens", 0) or 0,
                           cache_tokens=out.get("cache_tokens", 0) or 0,
                           cost_basis=out.get("cost_basis", "reported"))

    def report(self, day: str) -> dict:
        """按池与按模型汇总，供日报/审计。"""
        by_pool = {}
        for pool in {r[0] for r in self._conn.execute(
                "SELECT DISTINCT pool FROM reservations WHERE day=?", (day,))}:
            spent, held = self.used(day, pool)
            by_pool[pool] = {"limit": self.limit(day, pool), "spent": spent, "held": held,
                             "remaining": self.limit(day, pool) - spent - held}
        by_model = {}
        for r in self._conn.execute(
                "SELECT model, count(*), sum(coalesce(input_tokens,0)+coalesce(output_tokens,0)),"
                " sum(CASE WHEN cost_basis='unknown' OR cost_basis='error' THEN 1 ELSE 0 END)"
                " FROM calls WHERE day=? GROUP BY model", (day,)):
            by_model[r[0] or "?"] = {"calls": r[1], "tokens": int(r[2] or 0),
                                     "unmetered": int(r[3] or 0)}
        return {"day": day, "pools": by_pool, "models": by_model}

    @contextmanager
    def closed(self):
        try:
            yield self
        finally:
            self._conn.close()

    def close(self) -> None:
        """关掉底层连接。

        ## 为什么需要（2026-12-12 实测）

        账本服务**每个请求**开一个 `BudgetGateway`；不关的话连接会一直留着，
        其中一个可能**持有写锁** ⇒ 别的进程写同一本账时报
        "database is locked"（实测：网关记 usage 一直失败，
        而 `except: pass` 把这个错误吞了 ⇒ 账本永远是 0 ⇒ 闸门形同虚设）。
        """
        try:
            self._conn.close()
        except Exception:                       # noqa: BLE001
            pass