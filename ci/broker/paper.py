"""模拟券商：确定性账本。

设计要点（全部为实验诚信服务）：
1. **不允许时间穿越**：订单只能指定"今天之后"的交易日；V1 只在次日开盘成交，
   杜绝"用收盘价做决定再按同日收盘价成交"。
2. **幂等**：每个订单有 idempotency_key，重复提交不会重复下单；每次成交写入
   fills 表，重复执行 execute() 不会重复成交。
3. **规则独立**：涨跌停、停牌、T+1、费用、最小交易单位都在这里判定，
   Agent 无权修改；被拒绝的订单必须留下拒绝理由。
4. **只追加**：账本行不改写，修正用反向记录。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from ci.config import BrokerConfig
from ci.gateway.meta import board_of, price_limit_pct

BarFn = Callable[[str, str], dict | None]
MAX_CARRY_DAYS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id TEXT PRIMARY KEY, name TEXT, initial_cash REAL, created_at TEXT, config_json TEXT);

CREATE TABLE IF NOT EXISTS positions(
  account_id TEXT, code TEXT, qty INTEGER, available_qty INTEGER,
  avg_cost REAL, opened_at TEXT, updated_at TEXT,
  PRIMARY KEY(account_id, code));

CREATE TABLE IF NOT EXISTS orders(
  id TEXT PRIMARY KEY, account_id TEXT, submitted_on TEXT, trade_date TEXT,
  code TEXT, side TEXT, qty INTEGER, order_type TEXT, limit_price REAL,
  status TEXT, reject_reason TEXT, decision_id TEXT, reason TEXT,
  idempotency_key TEXT UNIQUE, created_at TEXT);

CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, account_id TEXT,
  trade_date TEXT, code TEXT, side TEXT, qty INTEGER, price REAL,
  gross REAL, commission REAL, stamp_duty REAL, transfer_fee REAL,
  slippage_cost REAL, net_cash_flow REAL, executed_at TEXT, bar_open REAL);

CREATE TABLE IF NOT EXISTS cash_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, trade_date TEXT,
  kind TEXT, amount REAL, balance_after REAL, ref TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS nav_history(
  account_id TEXT, trade_date TEXT, cash REAL, market_value REAL, nav REAL,
  peak_nav REAL, drawdown REAL, positions_json TEXT, PRIMARY KEY(account_id, trade_date));

CREATE TABLE IF NOT EXISTS run_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, trade_date TEXT,
  stage TEXT, ok INTEGER, detail TEXT, created_at TEXT);
"""


@dataclass
class OrderRequest:
    code: str
    side: str            # buy / sell
    qty: int
    trade_date: str      # YYYY-MM-DD，必须是未来交易日
    decision_id: str = ""
    reason: str = ""
    order_type: str = "open"   # V1 仅支持 open
    limit_price: float | None = None
    idempotency_key: str = ""

    def key(self) -> str:
        if self.idempotency_key:
            return self.idempotency_key
        base = f"{self.code}:{self.side}:{self.qty}:{self.trade_date}:{self.decision_id}"
        # 通道不同就是不同的单：否则同标的同数量的 close 单会"吞掉"后一张 open/pm_open 单，
        # 幂等去重会直接返回上一张的状态，连窗口规则都不再校验。
        return base if self.order_type == "open" else f"{base}:{self.order_type}"


class Broker:
    def __init__(self, db_path: str | Path, cfg: BrokerConfig, *,
                 policy=None):
        self.db_path = Path(db_path)
        self.cfg = cfg
        # ⚠️ 时间窗以**交易规则政策**为准（R0.5-b，用户 2026-12-12 的决定）。
        #    没给 policy 就用类里的兜底常量（那是"政策文件不可用时"的应急，
        #    正常路径一定会传进来——`ci.config.load` 会加载政策并传下去）。
        if policy is not None:
            self.apply_policy(policy)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._ensure_column("fills", "bar_close", "REAL")
        # 2026-12-06 (V3 P0-2)：订单名义金额占用。买入单必须在提交期就占住现金，
        # 否则三个决策窗口共享同一笔未扣减的现金视图，模型会误判"钱还够"。
        self._ensure_column("orders", "est_notional", "REAL")

    def _ensure_column(self, table: str, column: str, decl: str) -> None:
        """轻量迁移：老库补列，不改历史行。"""
        cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            self._conn.commit()

    # ---------------- account ----------------
    def create_account(self, account_id: str, name: str, initial_cash: float | None = None) -> None:
        cash = float(initial_cash if initial_cash is not None else self.cfg.initial_cash)
        with self._conn:
            cur = self._conn.execute("SELECT id FROM accounts WHERE id=?", (account_id,))
            if cur.fetchone():
                raise ValueError(f"account exists: {account_id}")
            self._conn.execute(
                "INSERT INTO accounts(id,name,initial_cash,created_at,config_json) VALUES(?,?,?,?,?)",
                (account_id, name, cash, _now(), json.dumps(self.cfg.__dict__, ensure_ascii=False)))
            self._conn.execute(
                "INSERT INTO cash_ledger(account_id,trade_date,kind,amount,balance_after,ref,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (account_id, "0000-00-00", "init", cash, cash, "initial", _now()))

    def cash(self, account_id: str) -> float:
        row = self._conn.execute(
            "SELECT balance_after FROM cash_ledger WHERE account_id=? ORDER BY id DESC LIMIT 1",
            (account_id,)).fetchone()
        if not row:
            raise ValueError(f"no cash ledger for {account_id}")
        return float(row["balance_after"])

    def positions(self, account_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT code, qty, available_qty, avg_cost FROM positions"
            " WHERE account_id=? AND qty>0 ORDER BY code", (account_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 占用（V3 P0-2） ----------------
    def _pending(self, account_id: str) -> list[sqlite3.Row]:
        """该账户当前未成交的订单。"""
        return self._conn.execute(
            "SELECT id,code,side,qty,order_type,trade_date,est_notional FROM orders"
            " WHERE account_id=? AND status='pending'", (account_id,)).fetchall()

    def _commitment(self, account_id: str, *, order_type: str = "",
                    trade_date: str = "") -> tuple[float, float, float]:
        """返回 (已占用现金, 同通道待成交卖单回款, 其他通道待成交卖单回款)。

        `est_notional` 是提交时用参考价折出来的名义金额；历史行可能为 NULL，
        按 0 计（不虚增占用、也不虚增回款）。
        """
        reserved = same = other = 0.0
        for o in self._pending(account_id):
            est = float(o["est_notional"] or 0.0)
            if o["side"] == "buy":
                reserved += est
            elif order_type and o["order_type"] == order_type and o["trade_date"] == trade_date:
                same += est
            else:
                other += est
        return reserved, same, other

    # ---------------- ordering ----------------
    # ⚠️ 下面这六个值**不是权威**——权威是 `config/trading-policy.yaml`
    #    （用户 2026-12-12 的决定：v3.yaml 引用的受保护交易规则配置 = 唯一权威）。
    #    它们在这里只是"政策文件没给这一项时的兜底"，
    #    而且**启动时会与政策文件核对**：对不上 ⇒ 硬失败（TradingPolicyError），
    #    不静默用代码里的值。
    #    ⇒ 换句话说：政策文件改一个数，这里就**必须**跟着改（或改成读政策的）。
    #
    # 集合竞价前。过此时间不得再对当日下单。
    OPEN_CUTOFF = "09:25"
    # 2026-11-30: 午盘通道——11:25~12:55 提交的当日 pm_open 单，按 13:00 开盘价成交
    PM_OPEN_START = "11:25"
    PM_OPEN_CUTOFF = "12:55"
    # 2026-12-02: 尾盘通道——14:45~14:56 提交的当日 close 单，按 15:00 收盘价（收盘
    # 集合竞价结果）成交。决策时最多看到 14:45 前后的数据，而成交价在 15:00 才产生，
    # 因此不存在"看收盘价做收盘价"的穿越；当日买入当日不可卖（T+1）。
    CLOSE_START = "14:45"
    CLOSE_CUTOFF = "14:56"

    @classmethod
    def apply_policy(cls, policy) -> None:
        """用交易规则政策**覆盖**类里的时间窗。

        ⚠️ 这不是"可选的补丁"：政策文件是唯一权威，
        代码里的常量只是兜底 ⇒ 启动时一定调用这个方法。
        """
        cls.OPEN_CUTOFF = policy.open_window.cutoff
        cls.PM_OPEN_START = policy.pm_open_window.start
        cls.PM_OPEN_CUTOFF = policy.pm_open_window.cutoff
        cls.CLOSE_START = policy.close_window.start
        cls.CLOSE_CUTOFF = policy.close_window.cutoff

    def submit(self, account_id: str, order: OrderRequest, *, today: str,
               submitted_at: str | None = None, ref_price: float | None = None) -> dict:
        """校验并登记订单。

        `ref_price`：该标的的最近收盘价（或调用方认为合理的参考价）。买入单用它折算
        名义金额并做提交期资金占用校验；不提供就无法校验，按"缺少参考价"拒绝下单
        （宁可拒绝，也不要制造决策期假账）。

        防穿越规则：
        - 不能对过去的交易日下单；
        - 可以对**今日**下单，但必须在开盘集合竞价前（09:25）提交。
          此时当日 K 线尚不存在，不可能"看着今天的收盘价决定今天的开盘价"。
        - 盘后提交的订单只能作用于之后的交易日。
        """
        key = order.key()
        existing = self._conn.execute(
            "SELECT id, status, reject_reason FROM orders WHERE idempotency_key=?", (key,)).fetchone()
        if existing:
            return {"ok": True, "duplicate": True, "order_id": existing["id"],
                    "status": existing["status"], "reject_reason": existing["reject_reason"]}

        reasons = []
        now_hm = (submitted_at or _now_same_day(today))[-8:-3]
        if not _is_tradable_date(order.trade_date, today):
            reasons.append(f"trade_date {order.trade_date} 早于今天 {today}（禁止时间穿越）")
        elif order.trade_date == today and order.order_type == "pm_open":
            # 午盘单：只在 11:25~12:55 之间接受，13:00 开盘价成交
            if not (self.PM_OPEN_START <= now_hm < self.PM_OPEN_CUTOFF):
                reasons.append(
                    f"pm_open 单只能在 {self.PM_OPEN_START}-{self.PM_OPEN_CUTOFF} 提交，当前 {now_hm}")
        elif order.trade_date == today and order.order_type == "close":
            # 尾盘单：只在 14:45~14:56 之间接受，15:00 收盘价成交
            if not (self.CLOSE_START <= now_hm < self.CLOSE_CUTOFF):
                reasons.append(
                    f"close 单只能在 {self.CLOSE_START}-{self.CLOSE_CUTOFF} 提交，当前 {now_hm}")
        elif order.trade_date == today and now_hm >= self.OPEN_CUTOFF:
            reasons.append(f"当日订单必须在 {self.OPEN_CUTOFF} 前提交，当前 {now_hm}")
        if order.order_type == "close" and order.trade_date != today:
            reasons.append(f"close 单只能作用于当日，trade_date={order.trade_date} 今天={today}")
        if order.side not in ("buy", "sell"):
            reasons.append(f"side 非法: {order.side}")
        if order.qty <= 0:
            reasons.append("qty 必须>0")
        if order.side == "buy" and order.qty % self.cfg.lot_size != 0:
            reasons.append(f"买入数量必须是 {self.cfg.lot_size} 的整数倍")

        pos = self._conn.execute(
            "SELECT qty, available_qty FROM positions WHERE account_id=? AND code=?",
            (account_id, order.code)).fetchone()
        if order.side == "sell":
            # T+1 在此处硬约束：只能卖「可卖数量」，当日买入的股份 available_qty=0，
            # 因此尾盘/午盘通道也无法把当天买到的票当天卖掉。
            # 2026-12-06 (V3 P0-2)：未成交的卖单同样占用可卖数量，否则同一批股份会被
            # 重复挂出，第二张要等到 18:30 才知道被拒。
            held = pos["qty"] if pos else 0
            available = pos["available_qty"] if pos else 0
            reserved_sell = sum(
                int(o["qty"]) for o in self._pending(account_id)
                if o["side"] == "sell" and o["code"] == order.code)
            sellable = available - reserved_sell
            if order.qty > sellable:
                extra = f"（其中 {reserved_sell} 股已被未成交卖单占用）" if reserved_sell else ""
                reasons.append(
                    f"卖出 {order.qty} 超过可卖数量 {sellable}{extra}（持仓 {held}，"
                    f"T+1：当日买入部分当日不可卖）")

        est = _estimate_notional(order, ref_price)
        if order.side == "buy":
            # 2026-12-06 (V3 P0-2)：买入单在提交期就必须占住现金，且要区分
            # 「真的没钱」与「钱在还没成交的卖单里」——后者是本项目换仓的死因，
            # 必须在决策窗口内说清楚，而不是拖到 18:30 静默拒绝。
            #
            # 换仓的可行条件是**卖单先于买单成交**，通道只是手段：
            #   执行时点顺序：pm_open 13:05 < close 15:12 < open 18:30
            #   ✅ 同通道（close 卖+close 买，15:12，卖先执行）
            #   ✅ 午盘卖（13:05 成交）→ 尾盘买（15:12 成交）——同日跨通道可行
            #   ✅ 尾盘卖 / 盘前卖 → 次日买
            #   ❌ 盘前卖（18:30 才成交）→ 同日午盘或尾盘买
            # 所以这里只在"回款所属通道比本单更晚成交"时拒绝。
            reserved_cash, incoming_same, incoming_other = self._commitment(
                account_id, order_type=order.order_type, trade_date=order.trade_date)
            free = self.cash(account_id) - reserved_cash
            if est is None:
                reasons.append(
                    "缺少参考价（最近收盘价/限价），无法校验资金占用；拒绝下单以免形成"
                    "决策期假账（上游需提供 ref_price）")
            elif est > free + incoming_same:
                if est <= free + incoming_same + incoming_other:
                    reasons.append(
                        f"回款未到账：可用 {free:.0f} + 本通道待成交卖单 {incoming_same:.0f} + "
                        f"其他通道卖单 {incoming_other:.0f} ≥ 需 {est:.0f}，但那些卖单比本单"
                        f"更晚成交（执行顺序 pm_open 13:05 < close 15:12 < open 18:30）→ 届时"
                        f"必然因资金/仓位未释放被拒。可行替代：①同通道（尾盘 close 卖+买，卖单"
                        f"先行）②午盘卖（13:05）→ 尾盘买（15:12）③盘前卖的款项要到收盘后才到账，"
                        f"只能次日用")
                else:
                    reasons.append(
                        f"可用现金不足（已扣除未成交买单占用 {reserved_cash:.0f}）："
                        f"可用 {free:.0f} + 本通道卖单 {incoming_same:.0f} < 需 {est:.0f}")

        order_id = f"{account_id}:{order.trade_date}:{order.code}:{order.side}:{abs(hash(key)) % 10**10}"
        status = "pending" if not reasons else "rejected"
        with self._conn:
            self._conn.execute(
                "INSERT INTO orders(id,account_id,submitted_on,trade_date,code,side,qty,order_type,"
                "limit_price,status,reject_reason,decision_id,reason,idempotency_key,created_at,"
                "est_notional)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, account_id, today, order.trade_date, order.code, order.side, order.qty,
                 order.order_type, order.limit_price, status, "; ".join(reasons) or None,
                 order.decision_id, order.reason, key, _now(), est))
        return {"ok": not reasons, "order_id": order_id, "status": status,
                "reject_reason": "; ".join(reasons) or None}

    # ---------------- execution ----------------
    def execute(self, account_id: str, trade_date: str, get_bar: BarFn,
                get_prev_close: Callable[[str, str], float | None],
                get_pm_price: Callable[[str, str], float | None] | None = None,
                get_meta: Callable[[str], dict] | None = None,
                marks: dict[str, float] | None = None,
                get_close_price: Callable[[str, str], float | None] | None = None,
                only: str | None = None) -> dict:
        """在该交易日执行 pending 订单。可重复调用（幂等）。

        `only` 限定本条执行通道负责的 order_type：
          - exec-noon(13:05) -> "pm_open"、exec-tail(15:12) -> "close"、post(18:30) -> "open"。
        为什么必须分通道：盘中执行时当日的日线还不存在，get_bar 返回 None；旧实现不区分通道，
        13:05 的午盘执行会把 08:10 下的当日 open 单判成"停牌或无行情数据"直接 expired ——
        于是"次日开盘卖出"这类 T+1 平仓单在 13:05 就被无声作废了。
        非本通道、且下单日已经过去的单子（错过了自己的窗口）在这里作废；
        非本通道但当日的单子跳过，等它自己的通道来执行。"""
        # trade_date <= 当日：节假日/停牌顺延到下一个真正有行情的交易日，
        # 超过 MAX_CARRY_DAYS 仍未成交则作废（不允许订单无限期挂着）。
        pending = self._conn.execute(
            "SELECT * FROM orders WHERE account_id=? AND status='pending' AND trade_date<=?"
            " ORDER BY CASE side WHEN 'sell' THEN 0 ELSE 1 END, created_at",
            (account_id, trade_date)).fetchall()

        results = []
        for od in pending:
            otype = dict(od).get("order_type") or "open"
            if only is not None and otype != only:
                if od["trade_date"] < trade_date:
                    self._set_status(od["id"], "expired",
                                     f"{otype} 单错过当日窗口（trade_date={od['trade_date']}）")
                    results.append({"order_id": od["id"], "status": "expired",
                                    "reason": f"missed {otype} window"})
                continue
            carried = _days_between(od["trade_date"], trade_date)
            if carried > MAX_CARRY_DAYS:
                self._set_status(od["id"], "expired",
                                 f"超过 {MAX_CARRY_DAYS} 天未获得成交机会（顺延 {carried} 天）")
                results.append({"order_id": od["id"], "status": "expired",
                                "reason": "carry timeout"})
                continue
            already = self._conn.execute(
                "SELECT 1 FROM fills WHERE order_id=?", (od["id"],)).fetchone()
            if already:
                self._set_status(od["id"], "filled")
                continue

            bar = get_bar(od["code"], trade_date)
            if not bar and otype in ("pm_open", "close"):
                # 盘中当日日线尚不存在，属正常；成交价走对应分钟价（13:00 / 15:00）
                bar = None
            elif not bar:
                self._set_status(od["id"], "expired", "停牌或无行情数据")
                results.append({"order_id": od["id"], "status": "expired", "reason": "无行情"})
                continue

            res = self._try_fill(account_id, dict(od), bar, trade_date,
                                 get_prev_close, get_meta, marks or {},
                                 get_pm_price=get_pm_price,
                                 get_close_price=get_close_price)
            results.append(res)

        self._conn.commit()
        return {"trade_date": trade_date, "processed": len(pending), "results": results}

    def _try_fill(self, account_id: str, od: dict, bar: dict, trade_date: str,
                  get_prev_close: Callable[[str, str], float | None],
                  get_meta: Callable[[str], dict] | None,
                  marks: dict[str, float],
                  get_pm_price: Callable[[str, str], float | None] | None = None,
                  get_close_price: Callable[[str, str], float | None] | None = None) -> dict:
        code, side, qty = od["code"], od["side"], int(od["qty"])
        if dict(od).get("order_type") == "close":
            # 尾盘单按 15:00 收盘价（收盘集合竞价结果）成交；取不到就拒单，绝不用别的价
            px = get_close_price(code, trade_date) if get_close_price else None
            if not px or px <= 0:
                self._set_status(od["id"], "rejected", "收盘价不可用（当日末根分钟缺失），close 单拒绝成交")
                return {"order_id": od["id"], "status": "rejected", "reason": "无收盘价"}
            open_px = float(px)
        elif dict(od).get("order_type") == "pm_open":
            # 午盘单按 13:00 开盘价成交；取不到价就拒单，绝不回退到早盘开盘价
            px = get_pm_price(code, trade_date) if get_pm_price else None
            if not px or px <= 0:
                self._set_status(od["id"], "rejected", "13:00 价格不可用，pm_open 单拒绝成交")
                return {"order_id": od["id"], "status": "rejected", "reason": "无13:00价"}
            open_px = float(px)
        else:
            if not bar:
                self._set_status(od["id"], "expired", "停牌或无行情数据")
                return {"order_id": od["id"], "status": "expired", "reason": "无行情"}
            open_px = float(bar["open"])
        if open_px <= 0:
            self._set_status(od["id"], "rejected", "开盘价异常")
            return {"order_id": od["id"], "status": "rejected", "reason": "开盘价异常"}

        prev_close = get_prev_close(code, trade_date)
        meta = get_meta(code) if get_meta else {}
        is_st = bool(meta.get("is_st"))
        limit_pct = price_limit_pct(code, is_st)
        if prev_close:
            up = round(prev_close * (1 + limit_pct), 2)
            down = round(prev_close * (1 - limit_pct), 2)
            if side == "buy" and open_px >= up - 1e-9:
                self._set_status(od["id"], "rejected", f"开盘一字涨停({open_px}>={up})，无法买入")
                return {"order_id": od["id"], "status": "rejected", "reason": "涨停"}
            if side == "sell" and open_px <= down + 1e-9:
                self._set_status(od["id"], "rejected", f"开盘一字跌停({open_px}<={down})，无法卖出")
                return {"order_id": od["id"], "status": "rejected", "reason": "跌停"}

        slip = self.cfg.slippage_bps / 10000.0
        price = round(open_px * (1 + slip) if side == "buy" else open_px * (1 - slip), 4)
        gross = round(price * qty, 4)
        commission = max(gross * self.cfg.commission_rate, self.cfg.min_commission)
        transfer_fee = gross * self.cfg.transfer_fee
        stamp = gross * self.cfg.stamp_duty_sell if side == "sell" else 0.0
        slippage_cost = abs(price - open_px) * qty

        cash = self.cash(account_id)
        nav_snapshot = self._last_nav(account_id)
        pos_rows = self.positions(account_id)
        local_marks = dict(marks)
        local_marks.setdefault(code, open_px)
        mv = self._market_value(pos_rows, local_marks)

        if side == "buy":
            need = gross + commission + transfer_fee
            if cash < need:
                self._set_status(od["id"], "rejected", f"现金不足 {cash:.2f} < {need:.2f}")
                return {"order_id": od["id"], "status": "rejected", "reason": "cash"}
            held = next((p for p in pos_rows if p["code"] == code), None)
            new_qty = (held["qty"] if held else 0) + qty
            base_nav = nav_snapshot if nav_snapshot > 0 else cash + mv
            if base_nav > 0 and price * new_qty / base_nav > self.cfg.max_position_pct:
                self._set_status(od["id"], "rejected",
                                 f"单票仓位超限 {price * new_qty / base_nav:.2%} > "
                                 f"{self.cfg.max_position_pct:.0%}")
                return {"order_id": od["id"], "status": "rejected", "reason": "position_limit"}
            held_value = (held["qty"] * local_marks.get(code, price)) if held else 0.0
            gross_after = mv - held_value + price * new_qty
            if base_nav > 0 and gross_after / base_nav > self.cfg.max_gross_pct:
                self._set_status(od["id"], "rejected",
                                 f"总仓位超限 {gross_after / base_nav:.2%} > {self.cfg.max_gross_pct:.0%}")
                return {"order_id": od["id"], "status": "rejected", "reason": "gross_limit"}
            new_cash = cash - need
        else:
            held = next((p for p in pos_rows if p["code"] == code), None)
            if not held or held["qty"] < qty:
                self._set_status(od["id"], "rejected", "持仓不足")
                return {"order_id": od["id"], "status": "rejected", "reason": "position"}
            if int(held.get("available_qty", 0)) < qty:
                self._set_status(od["id"], "rejected",
                                 f"T+1：可卖 {held.get('available_qty', 0)} < 卖出 {qty}")
                return {"order_id": od["id"], "status": "rejected", "reason": "t_plus_1"}
            new_cash = cash + gross - commission - transfer_fee - stamp

        self._conn.execute(
            "INSERT INTO fills(order_id,account_id,trade_date,code,side,qty,price,gross,"
            "commission,stamp_duty,transfer_fee,slippage_cost,net_cash_flow,executed_at,bar_open,"
            "bar_close) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (od["id"], account_id, trade_date, code, side, qty, price, gross,
             commission, stamp, transfer_fee, slippage_cost,
             (-(gross + commission + transfer_fee) if side == "buy"
              else gross - commission - transfer_fee - stamp),
             _now(),
             float(bar["open"]) if bar else None,
             open_px if od.get("order_type") == "close" else None))
        self._conn.execute(
            "INSERT INTO cash_ledger(account_id,trade_date,kind,amount,balance_after,ref,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (account_id, trade_date, side, round(new_cash - cash, 4), round(new_cash, 4),
             od["id"], _now()))
        self._apply_position(account_id, code, side, qty, price, trade_date)
        self._set_status(od["id"], "filled")
        return {"order_id": od["id"], "status": "filled", "code": code, "side": side,
                "qty": qty, "price": price, "fees": round(commission + transfer_fee + stamp, 2)}

    def _apply_position(self, account_id: str, code: str, side: str, qty: int,
                        price: float, trade_date: str) -> None:
        row = self._conn.execute(
            "SELECT qty, available_qty, avg_cost FROM positions WHERE account_id=? AND code=?",
            (account_id, code)).fetchone()
        if side == "buy":
            if row:
                new_qty = row["qty"] + qty
                avg = (row["avg_cost"] * row["qty"] + price * qty) / new_qty
                self._conn.execute(
                    "UPDATE positions SET qty=?, avg_cost=?, updated_at=? WHERE account_id=? AND code=?",
                    (new_qty, round(avg, 4), _now(), account_id, code))
            else:
                self._conn.execute(
                    "INSERT INTO positions(account_id,code,qty,available_qty,avg_cost,opened_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (account_id, code, qty, 0, round(price, 4), trade_date, _now()))
            # T+1：当日买入不可卖
        else:
            new_qty = (row["qty"] if row else 0) - qty
            if new_qty <= 0:
                self._conn.execute("DELETE FROM positions WHERE account_id=? AND code=?",
                                   (account_id, code))
            else:
                self._conn.execute(
                    "UPDATE positions SET qty=?, available_qty=MIN(available_qty,?), updated_at=?"
                    " WHERE account_id=? AND code=?",
                    (new_qty, new_qty, _now(), account_id, code))

    # ---------------- EOD settlement ----------------
    def settle(self, account_id: str, trade_date: str, closes: dict[str, float],
               *, unfreeze: bool = True) -> dict:
        """收盘估值 + NAV/回撤（幂等）。`unfreeze` 控制是否执行 T+1 解冻。

        `unfreeze=True`（盘后结算）→ available_qty=qty：当日买入的份额「下一个交易日」
        起可卖，这也是次日下单时的可卖口径。
        `unfreeze=False`（盘中结算：午盘 13:05 / 尾盘 15:12）→ 不动 available_qty，
        否则当日买入会在盘中就被解冻，尾盘通道就能把 13:00 买到的票 15:00 卖掉，T+1 被架空。
        """
        if unfreeze:
            with self._conn:
                self._conn.execute(
                    "UPDATE positions SET available_qty=qty, updated_at=? WHERE account_id=?",
                    (_now(), account_id))
        positions = self.positions(account_id)
        mv = 0.0
        detail = []
        for p in positions:
            mark = closes.get(p["code"])
            if mark is None:
                mark = self._last_known_close(account_id, p["code"], trade_date) or p["avg_cost"]
            value = mark * p["qty"]
            mv += value
            detail.append({**p, "mark": mark, "value": round(value, 2)})
        cash = self.cash(account_id)
        nav = cash + mv
        prev = self._conn.execute(
            "SELECT peak_nav FROM nav_history WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
            (account_id,)).fetchone()
        peak = max(prev["peak_nav"] if prev else nav, nav)
        dd = 0.0 if peak <= 0 else 1 - nav / peak
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO nav_history(account_id,trade_date,cash,market_value,nav,"
                "peak_nav,drawdown,positions_json) VALUES(?,?,?,?,?,?,?,?)",
                (account_id, trade_date, round(cash, 2), round(mv, 2), round(nav, 2),
                 round(peak, 2), round(dd, 6), json.dumps(detail, ensure_ascii=False)))
        return {"trade_date": trade_date, "cash": round(cash, 2), "market_value": round(mv, 2),
                "nav": round(nav, 2), "peak_nav": round(peak, 2), "drawdown": round(dd, 6),
                "positions": detail}

    # ---------------- state ----------------
    def state(self, account_id: str) -> dict:
        acc = self._conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not acc:
            raise ValueError(f"unknown account: {account_id}")
        nav_row = self._conn.execute(
            "SELECT * FROM nav_history WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
            (account_id,)).fetchone()
        orders = self._conn.execute(
            "SELECT id,code,side,qty,trade_date,status,reject_reason,reason FROM orders"
            " WHERE account_id=? ORDER BY created_at DESC LIMIT 20", (account_id,)).fetchall()
        fills = self._conn.execute(
            "SELECT trade_date,code,side,qty,price,gross,commission,stamp_duty,transfer_fee"
            " FROM fills WHERE account_id=? ORDER BY id DESC LIMIT 20", (account_id,)).fetchall()
        return {
            "account_id": account_id,
            "name": acc["name"],
            "initial_cash": acc["initial_cash"],
            "cash": round(self.cash(account_id), 2),
            "positions": self.positions(account_id),
            "nav": dict(nav_row) if nav_row else None,
            "recent_orders": [dict(o) for o in orders],
            "recent_fills": [dict(f) for f in fills],
        }

    def nav_series(self, account_id: str, limit: int = 250) -> list[dict]:
        rows = self._conn.execute(
            "SELECT trade_date,cash,market_value,nav,drawdown FROM nav_history"
            " WHERE account_id=? ORDER BY trade_date DESC LIMIT ?", (account_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ---------------- helpers ----------------
    def _set_status(self, order_id: str, status: str, reason: str | None = None) -> None:
        self._conn.execute("UPDATE orders SET status=?, reject_reason=COALESCE(?,reject_reason)"
                           " WHERE id=?", (status, reason, order_id))

    def _last_nav(self, account_id: str) -> float:
        row = self._conn.execute(
            "SELECT nav FROM nav_history WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
            (account_id,)).fetchone()
        return float(row["nav"]) if row else 0.0

    def _last_known_close(self, account_id: str, code: str, trade_date: str) -> float | None:
        row = self._conn.execute(
            "SELECT positions_json FROM nav_history WHERE account_id=? AND trade_date<?"
            " ORDER BY trade_date DESC LIMIT 1", (account_id, trade_date)).fetchone()
        if not row:
            return None
        try:
            for p in json.loads(row["positions_json"]):
                if p.get("code") == code:
                    return float(p.get("mark") or 0) or None
        except (json.JSONDecodeError, TypeError):
            return None
        return None

    def _market_value(self, positions: list[dict], marks: dict[str, float]) -> float:
        total = 0.0
        for p in positions:
            mark = marks.get(p["code"]) or p["avg_cost"]
            total += mark * p["qty"]
        return total


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _is_tradable_date(trade_date: str, today: str) -> bool:
    return trade_date >= today


def _days_between(a: str, b: str) -> int:
    try:
        from datetime import date
        da = date.fromisoformat(str(a)[:10])
        db = date.fromisoformat(str(b)[:10])
        return (db - da).days
    except ValueError:
        return 0


def _now_same_day(today: str) -> str:
    """用 today 的日期 + 当前时钟，构造提交时间。"""
    return f"{today}T{datetime.now().strftime('%H:%M:%S')}"


def _estimate_notional(order: OrderRequest, ref_price: float | None) -> float | None:
    """订单的名义金额：限价优先，其次参考价。都没有则返回 None（→ 拒绝下单）。

    用参考价而不是成交价，是为了"提交期就占住一块保守的额度"；真实成交后
    以 fills 为准，占用随订单终态释放。
    """
    px = None
    if order.limit_price and order.limit_price > 0:
        px = float(order.limit_price)
    elif ref_price and ref_price > 0:
        px = float(ref_price)
    if px is None:
        return None
    return round(px * int(order.qty), 2)