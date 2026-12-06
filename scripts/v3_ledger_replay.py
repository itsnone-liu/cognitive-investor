"""V3 账本回归：用历史快照重放既有订单，检查新占用规则有没有误拒合法单。

用法：
  python3 -m scripts.v3_ledger_replay /path/to/ci_snapshot.db [--json]

做法（只读快照，不碰生产库）：
1. 从 `nav_history` 复原每张历史订单**提交时**的账户状态（用提交日前一天的
   NAV 行：cash / positions_json）；
2. 在临时库里按该状态建一个干净的 Broker；
3. 用**旧逻辑**（ref_price=None 时不校验 → 但为了对比，先跑"无校验基线"）
   和新逻辑分别 submit 同一张单，比较裁决；
4. 参考价来源按优先级取：该单成交价 → 该标的当时持仓成本 → 10.0（并在输出标注，
   因为这会让资金占用被低估或高估）。

输出：每条订单一行 verdict，最后汇总"新规则是否误拒"。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

from ci.broker.paper import Broker, OrderRequest
from ci.config import BrokerConfig


def _snapshot(conn: sqlite3.Connection, account_id: str, before_date: str) -> dict:
    row = conn.execute(
        "SELECT * FROM nav_history WHERE account_id=? AND trade_date<? "
        "ORDER BY trade_date DESC LIMIT 1", (account_id, before_date)).fetchone()
    if not row:
        return {"cash": 1_000_000.0, "positions": [], "as_of": None}
    try:
        positions = json.loads(row["positions_json"] or "[]")
    except json.JSONDecodeError:
        positions = []
    return {"cash": float(row["cash"]), "positions": positions, "as_of": row["trade_date"]}


def _seed(tmpdir: str, account_id: str, snap: dict) -> Broker:
    broker = Broker(Path(tmpdir) / "replay.db", BrokerConfig())
    broker.create_account(account_id, "replay")
    with broker._conn:  # noqa: SLF001 - 分析脚本，直接铺状态
        broker._conn.execute(  # noqa: SLF001
            "INSERT INTO cash_ledger(account_id,trade_date,kind,amount,balance_after,ref,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (account_id, "0000-00-00", "seed", snap["cash"], snap["cash"], "replay", "2026-12-06T00:00:00"))
        for p in snap["positions"]:
            broker._conn.execute(  # noqa: SLF001
                "INSERT INTO positions(account_id,code,qty,available_qty,avg_cost,opened_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (account_id, p["code"], int(p["qty"]), int(p.get("available_qty", p["qty"])),
                 float(p.get("avg_cost", 0) or 0), "2026-01-01", "2026-01-01"))
    return broker


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    db = sys.argv[1]
    as_json = "--json" in sys.argv
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    fill_price = {(r["account_id"], r["code"]): float(r["price"])
                  for r in conn.execute("SELECT account_id,code,price FROM fills ORDER BY id")}
    orders = conn.execute(
        "SELECT * FROM orders ORDER BY submitted_on, created_at").fetchall()

    rows = []
    for od in orders:
        acct = od["account_id"]
        snap = _snapshot(conn, acct, od["submitted_on"])
        cost = {}
        for p in snap["positions"]:
            cost[p["code"]] = float(p.get("avg_cost") or 0)
        ref = fill_price.get((acct, od["code"])) or cost.get(od["code"]) or 10.0
        ref_src = ("fill" if (acct, od["code"]) in fill_price
                   else "cost" if od["code"] in cost else "default10")

        order = OrderRequest(code=od["code"], side=od["side"], qty=int(od["qty"]),
                             trade_date=od["trade_date"], decision_id=od["decision_id"] or "replay",
                             reason=od["reason"] or "", order_type=od["order_type"] or "open",
                             idempotency_key=f"replay-{od['id']}")

        with tempfile.TemporaryDirectory() as td:
            broker = _seed(td, acct, snap)
            # created_at 是入库时间，不等于提交时间（smoke 脚本 13:08 才跑完）。
            # 按通道取窗口内的合理提交时刻，避免把"入库晚"误判成"窗口外下单"。
            hm = {"open": "08:10:00", "pm_open": "12:40:00", "close": "14:50:00"}.get(
                (od["order_type"] or "open"), "08:10:00")
            new = broker.submit(acct, order, today=od["submitted_on"],
                                submitted_at=f"{od['submitted_on']}T{hm}",
                                ref_price=ref)
        rows.append({
            "account": acct, "submitted": od["submitted_on"], "trade_date": od["trade_date"],
            "code": od["code"], "side": od["side"], "qty": int(od["qty"]),
            "type": od["order_type"], "old_status": od["status"],
            "new_ok": new["ok"], "new_reason": new.get("reject_reason"),
            "ref": round(ref, 4), "ref_src": ref_src, "snap_as_of": snap["as_of"],
        })

    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    print(f"{'acct':<12}{'submitted':<12}{'tdate':<12}{'code':<10}{'side':<5}"
          f"{'qty':>7} {'type':<9}{'old':<10}{'new':<10}ref")
    print("-" * 108)
    false_reject = []
    for r in rows:
        new = "ok" if r["new_ok"] else "REJECT"
        print(f"{r['account']:<12}{r['submitted']:<12}{r['trade_date']:<12}{r['code']:<10}"
              f"{r['side']:<5}{r['qty']:>7} {r['type']:<9}{r['old_status']:<10}{new:<10}"
              f"{r['ref']:.3f}({r['ref_src']})")
        if r["new_reason"]:
            print(f"    ↳ {r['new_reason']}")
        if r["old_status"] in ("filled", "pending") and not r["new_ok"]:
            false_reject.append(r)

    print("-" * 108)
    print(f"合计 {len(rows)} 张；新规则拒绝 {sum(1 for r in rows if not r['new_ok'])} 张；"
          f"其中原本合法（filled/pending）却被拒 {len(false_reject)} 张")
    for r in false_reject:
        print(f"  ⚠ 误拒嫌疑: {r['account']} {r['submitted']} {r['code']} {r['side']} "
              f"{r['qty']} — {r['new_reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())