"""组件装配：config → router → gateway → broker → cognition → toolbox → runner。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ci.agent.runner import AgentRunner
from ci.broker.paper import Broker
from ci.cognition.store import CognitionStore
from ci.config import AppConfig, load
from ci.gateway.meta import ensure as ensure_meta
from ci.llm.router import ModelRouter
from ci.tools.gateway_client import GatewayClient
from ci.tools.registry import ToolBox


@dataclass
class App:
    cfg: AppConfig
    router: ModelRouter
    gateway: GatewayClient
    broker: Broker
    cognition: CognitionStore
    toolbox: ToolBox
    runner: AgentRunner
    account_id: str

    # ---- helpers ----
    def trading_date(self, day: str | None = None) -> str:
        return day or date.today().isoformat()

    def freshness(self) -> dict:
        return self.gateway.health()

    def meta(self, code: str) -> dict:
        return ensure_meta([code]).get(str(code)[-6:], {"is_st": False})


def build(config_path: str | Path | None = None, *, with_runner: bool = True) -> App:
    cfg = load(config_path)
    router = ModelRouter(cfg.router, cfg.data_root / "audit")
    gateway = GatewayClient(cfg.gateway.base_url, cfg.gateway.token, cfg.gateway.timeout_s)
    # ⚠️ 把**交易规则政策**传给 broker——时间窗以政策为准（R0.5-b）。
    broker = Broker(cfg.db_path, cfg.broker, policy=cfg.trading_policy)
    cognition = CognitionStore(cfg.db_path, cfg.cognition_dir)
    account = (cfg.raw.get("account") or {})
    account_id = account.get("id", "alpha")
    agent_cfg = cfg.raw.get("agent") or {}

    toolbox = ToolBox(gateway=gateway, cognition=cognition, broker=broker,
                      account_id=account_id, today=date.today().isoformat())
    runner = AgentRunner(cfg, router, cognition, toolbox,
                         max_steps=int(agent_cfg.get("max_steps", 30))) if with_runner else None
    app = App(cfg=cfg, router=router, gateway=gateway, broker=broker, cognition=cognition,
              toolbox=toolbox, runner=runner, account_id=account_id)
    if with_runner:
        # 让决策封存记录下"是哪个模型层做的"
        toolbox.model_target = cfg.router.targets[0].name if cfg.router.targets else ""
        toolbox.model_name = cfg.router.targets[0].model if cfg.router.targets else ""
    return app


def ensure_account(app: App, initial_cash: float | None = None) -> None:
    account_cfg = app.cfg.raw.get("account") or {}
    try:
        app.broker.create_account(app.account_id, account_cfg.get("name", "Alpha"),
                                  initial_cash or app.cfg.broker.initial_cash)
    except ValueError:
        pass  # 已存在


def execute_pending(app: App, trade_date: str, account_id: str | None = None,
                    *, unfreeze: bool = True, only: str | None = None,
                    dividends: dict[str, float] | None = None) -> dict:
    """在该交易日开盘执行待执行订单，然后收盘结算。

    行情通过网关获取（本机或远程都一样），不直接读本地文件——
    因为 Agent 部署在汤圆时本地并没有 TDX 数据。
    """

    def get_bar(code: str, day: str) -> dict | None:
        bars = app.gateway.bars(code, day, day).get("bars") or []
        return bars[0] if bars else None

    def prev_close(code: str, day: str) -> float | None:
        bars = app.gateway.bars(code, None, day).get("bars") or []
        return bars[-2]["close"] if len(bars) >= 2 else None

    def get_meta(code: str) -> dict:
        return app.meta(code)

    acct = account_id or app.account_id
    marks = {}
    for p in app.broker.positions(acct):
        bar = get_bar(p["code"], trade_date)
        if bar:
            marks[p["code"]] = bar["close"]

    def get_pm_price(code: str, day: str) -> float | None:
        """13:00 开盘价：读 ci.db.intraday_minute 里 13:00 那根分钟（由 13:02 的 root 探针写入）。

        不跨用户调用 TDX：investor 无权执行 /opt/tdxrec 的 venv。
        取不到就返回 None —— 上层据此拒单，绝不猜价。
        """
        try:
            row = app.broker._conn.execute(
                "SELECT price FROM intraday_minute WHERE code=? AND trade_date=? AND hm>=? "
                "ORDER BY hm LIMIT 1", (code, day, "13:00")).fetchone()
            return float(row["price"]) if row and row["price"] else None
        except Exception:  # noqa: BLE001
            return None

    def get_close_price(code: str, day: str) -> float | None:
        """15:00 收盘价（收盘集合竞价成交价）：读 ci.db.intraday_minute 里 15:00 那根分钟。

        由 /opt/tdxrec/tdx_store.py 在 15:05 落库；取不到就返回 None —— 上层拒单，
        绝不回退到开盘价或现价。
        """
        # TDX 分时的末根 bar（标签 14:59）已经包含 14:57-15:00 收盘集合竞价的成交，
        # 实测 510300/510050/159915 在 11-27、12-01 两日末根价 × 10 与官方日线收盘完全一致，
        # A 股分时没有独立的 15:00 标签。所以取「当日最后一根 bar」，且要求它确实到 14:57 之后。
        try:
            row = app.broker._conn.execute(
                "SELECT hm, price FROM intraday_minute WHERE code=? AND trade_date=? "
                "AND hm>=? ORDER BY hm DESC LIMIT 1", (code, day, "14:57")).fetchone()
            if not row or not row["price"]:
                return None
            return float(row["price"])
        except Exception:  # noqa: BLE001
            return None

    res = app.broker.execute(acct, trade_date, get_bar, prev_close,
                             get_meta=get_meta, marks=marks, get_pm_price=get_pm_price,
                             get_close_price=get_close_price, only=only)
    closes = {}
    for code in {p["code"] for p in app.broker.positions(acct)}:
        bar = get_bar(code, trade_date)
        if bar:
            closes[code] = bar["close"]
    settle = app.broker.settle(acct, trade_date, closes, unfreeze=unfreeze,
                               dividends=dividends)
    return {"execution": res, "settlement": settle}
