"""命令行入口。

用法示例：
  python -m ci.cli health
  python -m ci.cli init-account
  python -m ci.cli pre-market --date 2026-11-03
  python -m ci.cli post-market --date 2026-11-02
  python -m ci.cli research --problem pb_xxx
  python -m ci.cli state
  python -m ci.cli runs
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta

from ci.agent import prompts
from ci.app import App, build, ensure_account, execute_pending


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser("cognitive-investor")
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="检查网关、模型、数据新鲜度")
    sub.add_parser("init-account", help="初始化模拟账户")
    sub.add_parser("state", help="查看账户状态")
    sub.add_parser("runs", help="查看最近的 Agent 运行")
    sub.add_parser("export", help="导出认知 Markdown")

    pm = sub.add_parser("pre-market", help="盘前任务")
    pm.add_argument("--date", default=None)
    pm.add_argument("--no-execute", action="store_true", help="不执行待执行订单")

    po = sub.add_parser("post-market", help="盘后任务")
    po.add_argument("--date", default=None)
    po.add_argument("--skip-execute", action="store_true")

    rs = sub.add_parser("research", help="专题研究")
    rs.add_argument("--problem", required=True)

    ex = sub.add_parser("exec-orders", help="单独执行某交易日的待执行订单")
    ex.add_argument("--date", required=True)

    args = parser.parse_args(argv)
    app = build(args.config)

    if args.cmd == "health":
        out = {"gateway": None, "models": app.router.health()}
        try:
            out["gateway"] = app.gateway.health()
        except Exception as exc:  # noqa: BLE001
            out["gateway"] = {"ok": False, "error": str(exc)}
        _print(out)
        return 0 if (out["gateway"] or {}).get("ok") else 1

    if args.cmd == "init-account":
        ensure_account(app)
        _print(app.broker.state(app.account_id))
        return 0

    if args.cmd == "state":
        _print(app.broker.state(app.account_id))
        return 0

    if args.cmd == "runs":
        _print(app.runner.runs())
        return 0

    if args.cmd == "export":
        app.cognition.export_markdown()
        _print({"exported": str(app.cfg.cognition_dir)})
        return 0

    if args.cmd == "exec-orders":
        _print(execute_pending(app, args.date))
        return 0

    today = args.date or date.today().isoformat()

    if args.cmd == "pre-market":
        ensure_account(app)
        freshness = _safe_freshness(app)
        if not args.no_execute:
            # 先把昨天提交、今天到期的订单按开盘执行（确定性，不经模型）
            _print({"execution": execute_pending(app, today)})
        text = prompts.TASK_PRE_MARKET.format(
            trade_date=today, now=datetime.now().isoformat(timespec="minutes"),
            market_through=(freshness.get("market") or {}).get("index_last_date", "未知"),
            capital_through=freshness.get("capital_data_through", "未知"))
        _print(app.runner.run(task_type="pre_market", trade_date=today,
                              task_text=text, freshness=freshness))
        return 0

    if args.cmd == "post-market":
        ensure_account(app)
        freshness = _safe_freshness(app)
        if not args.skip_execute:
            _print({"execution": execute_pending(app, today)})
        text = prompts.TASK_POST_MARKET.format(
            trade_date=today, now=datetime.now().isoformat(timespec="minutes"),
            market_through=(freshness.get("market") or {}).get("index_last_date", "未知"))
        _print(app.runner.run(task_type="post_market", trade_date=today,
                              task_text=text, freshness=freshness))
        return 0

    if args.cmd == "research":
        prob = app.cognition.conn.execute(
            "SELECT * FROM problems WHERE id=?", (args.problem,)).fetchone()
        if not prob:
            print(f"问题不存在: {args.problem}", file=sys.stderr)
            return 2
        freshness = _safe_freshness(app)
        text = prompts.TASK_RESEARCH.format(
            problem_title=f"{prob['title']}｜{prob['statement'][:300]}",
            now=datetime.now().isoformat(timespec="minutes"))
        _print(app.runner.run(task_type="research", trade_date=today,
                              task_text=text, freshness=freshness, resume=False))
        return 0

    return 2


def _safe_freshness(app: App) -> dict:
    try:
        return app.gateway.health()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "market": {"index_last_date": "网关不可达"},
                "capital_data_through": "网关不可达"}


if __name__ == "__main__":
    raise SystemExit(main())