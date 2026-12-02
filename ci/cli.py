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

    nn = sub.add_parser("noon", help="午盘任务（11:30-12:55，基于上午数据做下午计划）")
    nn.add_argument("--date", default=None)

    tl = sub.add_parser("tail", help="尾盘任务（14:45-14:56，基于全天数据决定是否收盘竞价交易）")
    tl.add_argument("--date", default=None)

    po = sub.add_parser("post-market", help="盘后任务")
    po.add_argument("--date", default=None)
    po.add_argument("--skip-execute", action="store_true",
                    help="跳过成交与结算（仅做复盘）")

    rs = sub.add_parser("research", help="专题研究")
    rs.add_argument("--problem", required=True)

    en = sub.add_parser("exec-noon", help="午盘成交：执行今日 pm_open 单（按 13:00 开盘价）")
    en.add_argument("--date", default=None)

    et = sub.add_parser("exec-tail", help="尾盘成交：执行今日 close 单（按 15:00 收盘价）")
    et.add_argument("--date", default=None)

    ex = sub.add_parser("exec-orders", help="单独执行某交易日的待执行订单")
    ex.add_argument("--date", required=True)

    tk = sub.add_parser("tick", help="调度器入口：到点执行某个阶段（幂等，非交易日跳过）")
    tk.add_argument("--stage", required=True,
                    choices=("pre_market", "noon", "tail", "post_market"))
    tk.add_argument("--force", action="store_true", help="当天已完成也重跑")

    sub.add_parser("status", help="汇总：账户/数据/最近运行/认识演化")
    sub.add_parser("usage", help="当日模型用量与切换统计")

    wd = sub.add_parser("watchdog", help="看门狗：检查当日任务是否按时完成，缺失则告警")
    wd.add_argument("--stage", required=True,
                    choices=("pre_market", "noon", "tail", "post_market"))

    rp = sub.add_parser("report", help="生成实验日报")
    rp.add_argument("--date", default=None)

    ev = sub.add_parser("evaluate", help="阶段性评价：投资/认知/运行")

    bl = sub.add_parser("baseline-run", help="机械基线账户调仓（对照用，不经模型）")
    bl.add_argument("--date", default=None)
    bl.add_argument("--dry-run", action="store_true")

    fo = sub.add_parser("failover-test", help="故障注入：验证分层 fallback 真实生效")
    fo.add_argument("--mode", default="network", choices=("network", "auth", "bad_request"))

    rs2 = sub.add_parser("resume-test", help="崩溃续跑：跑到一半中断，再续跑验证检查点")
    rs2.add_argument("--date", default=None)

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

    today = getattr(args, "date", None) or date.today().isoformat()

    if args.cmd == "pre-market":
        ensure_account(app)
        freshness = _safe_freshness(app)
        # 注意：盘前**不**执行订单。08:10 时当日 K 线尚未生成，按当日开盘价成交
        # 无从取值，会把所有订单误判为"停牌失效"。成交统一放在盘后（见 post-market）：
        # 决策在 D-1 盘前作出，成交按 D 日开盘价，D 日收盘后才结算——既无穿越，也可审计。
        if not args.no_execute:
            _print({"note": "盘前不执行订单；到期的订单在当日盘后按开盘价成交"})
        text = prompts.TASK_PRE_MARKET.format(
            trade_date=today, now=datetime.now().isoformat(timespec="minutes"),
            market_through=(freshness.get("market") or {}).get("index_last_date", "未知"),
            capital_through=freshness.get("capital_data_through", "未知"))
        _print(app.runner.run(task_type="pre_market", trade_date=today,
                              task_text=text, freshness=freshness))
        return 0

    if args.cmd == "noon":
        ensure_account(app)
        freshness = _safe_freshness(app)
        text = prompts.TASK_NOON.format(
            trade_date=today, now=datetime.now().isoformat(timespec="minutes"))
        _print(app.runner.run(task_type="noon", trade_date=today,
                              task_text=text, freshness=freshness))
        return 0

    if args.cmd == "tail":
        ensure_account(app)
        freshness = _safe_freshness(app)
        text = prompts.TASK_TAIL.format(
            trade_date=today, now=datetime.now().isoformat(timespec="minutes"))
        _print(app.runner.run(task_type="tail", trade_date=today,
                              task_text=text, freshness=freshness))
        return 0

    if args.cmd == "exec-tail":
        ensure_account(app)
        # 盘中结算不解冻（T+1）：当日买入的份额当日不可卖；只处理 close 通道
        res = execute_pending(app, today, unfreeze=False, only="close")
        _print({"tail_execution": res})
        return 0

    if args.cmd == "exec-noon":
        ensure_account(app)
        # 同上：盘中结算不解冻，避免 13:00 买入的票当天被卖掉；只处理 pm_open 通道
        res = execute_pending(app, today, unfreeze=False, only="pm_open")
        _print({"noon_execution": res})
        return 0

    if args.cmd == "post-market":
        ensure_account(app)
        freshness = _safe_freshness(app)
        if not args.skip_execute:
            # 盘后只执行 open 通道（当日 09:25 前的次日/当日开盘单，以及顺延过来的旧单）
            _print({"execution": execute_pending(app, today, only="open")})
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

    if args.cmd == "tick":
        return _tick(app, args.stage, force=args.force)

    if args.cmd == "status":
        _print(_status(app))
        return 0

    if args.cmd == "usage":
        _print(app.router.audit.daily_usage())
        return 0

    if args.cmd == "watchdog":
        return _watchdog(app, args.stage)

    if args.cmd == "report":
        from ci.reports.daily import build_daily_report
        out = build_daily_report(app, args.date or date.today().isoformat())
        _print({"report": out})
        return 0

    if args.cmd == "baseline-run":
        from ci import baseline
        _print(baseline.run(app, args.date or date.today().isoformat(),
                            dry_run=args.dry_run))
        return 0

    if args.cmd == "evaluate":
        from ci.reports.daily import evaluation_summary
        _print(evaluation_summary(app))
        return 0

    if args.cmd == "failover-test":
        return _failover_test(app, args.mode)

    if args.cmd == "resume-test":
        return _resume_test(app, args.date or date.today().isoformat())

    return 2


def _watchdog(app: App, stage: str) -> int:
    """到点检查当日任务是否真的完成。缺了就写告警并返回非零，让 systemd 标红。"""
    today = date.today().isoformat()
    try:
        days = app.gateway.trading_days(today, today).get("days") or []
    except Exception as exc:  # noqa: BLE001
        _alert(app, stage, today, f"交易日历查询失败: {exc}")
        return 2
    if not days:
        print(json.dumps({"ok": True, "skipped": "非交易日"}, ensure_ascii=False))
        return 0
    row = app.runner.db.execute(
        "SELECT id,status,finished_at FROM runs WHERE task_type=? AND trade_date=?"
        " AND status='done' ORDER BY started_at DESC LIMIT 1", (stage, today)).fetchone()
    if row:
        print(json.dumps({"ok": True, "stage": stage, "run": row["id"],
                          "finished_at": row["finished_at"]}, ensure_ascii=False))
        return 0
    last = app.runner.runs(limit=1)
    detail = (f"当日 {stage} 未完成。最近一次运行: "
              f"{last[0]['task_type']}/{last[0]['status']}" if last else "无任何运行记录")
    _alert(app, stage, today, detail)
    return 2


def _alert(app: App, stage: str, day: str, detail: str) -> None:
    path = app.cfg.data_root / "alerts.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                             "stage": stage, "trade_date": day, "detail": detail},
                            ensure_ascii=False) + "\n")
    print(json.dumps({"ok": False, "stage": stage, "detail": detail,
                      "logged_to": str(path)}, ensure_ascii=False))


def _failover_test(app: App, mode: str) -> int:
    """在真实网络上验证：第一层坏掉时，请求能否切到下一层。

    做法：构造一个"故意坏的"目标插到队首，其余沿用生产配置。
    不改动生产配置，不影响当天正常任务。
    """
    from ci.config import ModelTarget, RouterConfig
    from ci.llm.router import ModelRouter

    if mode == "network":
        bad = ModelTarget(name="INJECTED-bad-host", provider="test",
                          base_url="http://127.0.0.1:9/v1", model="nope",
                          api_key_env="CI_NOPE", api_key="x", timeout_s=3)
    elif mode == "auth":
        bad = ModelTarget(name="INJECTED-bad-key", provider="test",
                          base_url=app.cfg.router.targets[0].base_url,
                          model=app.cfg.router.targets[0].model,
                          api_key_env="CI_NOPE", api_key="sk-invalid-key-for-test",
                          timeout_s=30)
    else:
        bad = ModelTarget(name="INJECTED-bad-model", provider="test",
                          base_url=app.cfg.router.targets[0].base_url,
                          model="model-that-does-not-exist-xyz",
                          api_key_env=app.cfg.router.targets[0].api_key_env,
                          api_key=app.cfg.router.targets[0].api_key, timeout_s=30)

    cfg = RouterConfig(targets=[bad] + app.cfg.router.targets,
                       max_attempts_per_target=1, backoff_base_s=0.5,
                       rate_limit_wait_s=5.0)
    tmp = ModelRouter(cfg, app.cfg.data_root / "audit" / "failover-test")
    try:
        comp, records = tmp.complete(
            [{"role": "user", "content": "只回复两个字：收到"}], task_id="failover-test",
            step=mode, max_tokens=64)
    except Exception as exc:  # noqa: BLE001
        _print({"ok": False, "mode": mode, "error": str(exc),
                "note": "所有层均失败——这本身也是正确行为（宁失败不编造）"})
        return 1

    chain = [{"target": r.target, "tier": r.tier, "ok": r.ok,
              "error_kind": r.error_kind or None} for r in records]
    fell_back = any(r.target == "INJECTED-bad-" + ("host" if mode == "network"
                                                   else "key" if mode == "auth" else "model")
                    for r in records)
    _print({"ok": True, "mode": mode, "answer": comp.text.strip()[:50],
            "served_by": comp.model, "chain": chain,
            "fallback_triggered": fell_back})
    return 0 if fell_back else 1


def _resume_test(app: App, trade_date: str) -> int:
    """先用极小步数跑一半，再以正常步数续跑，验证检查点能接上。"""
    from ci.agent.runner import AgentRunner

    fresh = app.gateway.health()
    task = ("## 续跑测试\n请依次调用 market_freshness 和 capital_coverage 两个工具，"
            "各自记录一行结论，最后用一句话总结。")
    short = AgentRunner(app.cfg, app.router, app.cognition, app.toolbox, max_steps=1)
    r1 = short.run(task_type="resume_test", trade_date=trade_date, task_text=task,
                   freshness=fresh, resume=False)
    full = AgentRunner(app.cfg, app.router, app.cognition, app.toolbox, max_steps=12)
    r2 = full.run(task_type="resume_test", trade_date=trade_date, task_text=task,
                  freshness=fresh, resume=True)
    _print({"first_run": {"status": r1["status"], "steps": r1["steps"]},
            "resumed_run": {"status": r2["status"], "steps": r2["steps"],
                            "run_id": r2["run_id"]},
            "same_run": r1["run_id"] == r2["run_id"],
            "ok": r2["status"] == "done"})
    return 0 if r2["status"] == "done" else 1


def _tick(app: App, stage: str, *, force: bool = False) -> int:
    """调度入口：只在交易日执行；同一交易日同一阶段默认只跑一次。"""
    today = date.today().isoformat()

    # 网关不可达时不要跑模型：拿不到任何行情，模型只能编。
    try:
        app.gateway.health()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "aborted": True,
                          "reason": f"数据网关不可达，拒绝在无数据条件下做投资判断: {exc}"},
                         ensure_ascii=False))
        return 3

    try:
        is_td = app.gateway.is_trading_day(today)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "reason": f"取交易日历失败: {exc}"}, ensure_ascii=False))
        return 3
    if not is_td:
        print(json.dumps({"ok": True, "skipped": True, "reason": "非交易日"}, ensure_ascii=False))
        return 0

    # 时间窗守卫：盘前必须在开盘前跑完，盘后必须在收盘后跑。
    # 否则会用当日收盘数据补做"盘前决策"，污染"事前封存"的实验前提。
    now_hm = datetime.now().strftime("%H:%M")
    windows = {"pre_market": ("00:00", "09:25"), "noon": ("11:25", "12:55"),
               # 尾盘：14:45 起可下单，14:56 截止（14:57 进入收盘集合竞价）
               "tail": ("14:45", "14:56"),
               "post_market": ("15:00", "23:59")}
    lo, hi = windows[stage]
    if not (lo <= now_hm <= hi):
        print(json.dumps({"ok": True, "skipped": True,
                          "reason": f"{stage} 只允许 {lo}-{hi} 运行，当前 {now_hm}；"
                                    f"拒绝用收盘后数据补做盘前决策"},
                         ensure_ascii=False))
        return 0

    done = app.runner.db.execute(
        "SELECT id, status, finished_at FROM runs WHERE task_type=? AND trade_date=?"
        " AND status='done' ORDER BY started_at DESC LIMIT 1", (stage, today)).fetchone()
    if done and not force:
        print(json.dumps({"ok": True, "skipped": True,
                          "reason": f"今日已完成（run {done['id']} {done['finished_at']}）"},
                         ensure_ascii=False))
        return 0

    # post_market 也要执行 execute_pending：此时当日 pending 已由 pre_market 处理完，
    # 这里主要作用是结算 NAV（幂等，不会重复成交）。
    cmd = {"pre_market": "pre-market", "noon": "noon", "tail": "tail",
           "post_market": "post-market"}[stage]
    return main([cmd, "--date", today])


def _status(app: App) -> dict:
    try:
        fresh = app.gateway.health()
    except Exception as exc:  # noqa: BLE001
        fresh = {"error": str(exc)}
    try:
        st = app.broker.state(app.account_id)
    except Exception as exc:  # noqa: BLE001
        st = {"error": str(exc)}
    return {
        "account": st,
        "data": fresh,
        "runs": app.runner.runs(limit=8),
        "active_problems": app.cognition.problems(status="open", limit=5),
        "framework_nodes": len(app.cognition.nodes("active")),
        "recent_evolution": app.cognition.evolution(limit=5),
        "models": app.router.health(),
    }


def _safe_freshness(app: App) -> dict:
    try:
        return app.gateway.health()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "market": {"index_last_date": "网关不可达"},
                "capital_data_through": "网关不可达"}


if __name__ == "__main__":
    raise SystemExit(main())