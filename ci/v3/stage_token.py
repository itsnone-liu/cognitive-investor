"""V3 阶段令牌：把"什么时候、由谁、能下哪种单"从时间判断变成签名凭证。

现状（P0 审计）：交易准入只有两处时间判断——`cli.py` 的阶段窗口守卫与
`paper.submit()` 的时间戳校验。二者都不绑定"谁在调用"，所以任何能执行
`ci.cli` 的进程只要赶上时间窗就能下单；也没有把订单与具体任务绑定。

本模块给出：签发 → 校验 → 一次性消费。

不变量：
1. 一个阶段一枚令牌，绑定 `账户 / 交易日 / 阶段 / 通道 / 任务`；
2. `order_type` 必须等于令牌里的 `channel`（从根上消灭跨通道换仓的误用）；
3. `nonce` 只能消费一次（重放即拒）；
4. 过期、日期/账户/阶段不符一律拒绝，并留下可读的拒绝码供 A 学习；
5. 签发只对调度器身份开放——研究任务拿不到令牌（服务侧职责，见 05 §3）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# 阶段 → 允许的订单通道。post_market 不下单（只做结算），故不在表内。
STAGE_CHANNEL = {
    "pre_market": "open",
    "noon": "pm_open",
    "tail": "close",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS stage_tokens(
  nonce TEXT PRIMARY KEY, acct TEXT NOT NULL, trade_date TEXT NOT NULL,
  stage TEXT NOT NULL, channel TEXT NOT NULL, task_id TEXT NOT NULL,
  issued_at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT);
CREATE INDEX IF NOT EXISTS idx_stage_tokens_slot
  ON stage_tokens(acct, trade_date, stage);
"""


class StageTokenError(RuntimeError):
    """令牌校验失败。`code` 供调用方区分"该重试"与"该放弃"。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class StageToken:
    nonce: str
    acct: str
    trade_date: str
    stage: str
    channel: str
    task_id: str
    issued_at: str
    expires_at: str

    def to_payload(self) -> dict[str, Any]:
        return {"v": 1, "nonce": self.nonce, "acct": self.acct,
                "trade_date": self.trade_date, "stage": self.stage,
                "channel": self.channel, "task_id": self.task_id,
                "issued_at": self.issued_at, "expires_at": self.expires_at}


def _now() -> datetime:
    return datetime.now()


class StageTokenService:
    def __init__(self, db_path: str | Path, secret: bytes | str) -> None:
        if isinstance(secret, str):
            secret = secret.encode()
        if len(secret) < 16:
            raise ValueError("secret 太短（至少 16 字节）")
        self._secret = secret
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # ---------------- 签发 ----------------
    def issue(self, *, acct: str, trade_date: str, stage: str, task_id: str,
              ttl_minutes: int = 30, now: datetime | None = None) -> str:
        if stage not in STAGE_CHANNEL:
            raise StageTokenError("BAD_STAGE", f"{stage} 不签发令牌（可签发：{list(STAGE_CHANNEL)}）")
        if not task_id:
            raise StageTokenError("NO_TASK", "令牌必须绑定任务")
        base = now or _now()
        tok = StageToken(
            nonce=uuid.uuid4().hex, acct=acct, trade_date=trade_date, stage=stage,
            channel=STAGE_CHANNEL[stage], task_id=task_id,
            issued_at=base.isoformat(timespec="seconds"),
            expires_at=(base + timedelta(minutes=ttl_minutes)).isoformat(timespec="seconds"))
        payload = json.dumps(tok.to_payload(), sort_keys=True, ensure_ascii=False).encode()
        sig = hmac.new(self._secret, payload, hashlib.sha256).hexdigest()
        with self._conn:
            self._conn.execute(
                "INSERT INTO stage_tokens(nonce,acct,trade_date,stage,channel,task_id,"
                "issued_at,expires_at,used_at) VALUES(?,?,?,?,?,?,?,?,NULL)",
                (tok.nonce, acct, trade_date, stage, tok.channel, task_id,
                 tok.issued_at, tok.expires_at))
        # 令牌串 = base64url(payload) + "." + sig，便于日志留证
        import base64
        body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        return f"{body}.{sig}"

    # ---------------- 校验 ----------------
    def _decode(self, token: str) -> dict[str, Any]:
        import base64
        try:
            body, sig = token.rsplit(".", 1)
            pad = "=" * (-len(body) % 4)
            payload = base64.urlsafe_b64decode(body + pad)
        except Exception as exc:  # noqa: BLE001
            raise StageTokenError("MALFORMED", str(exc)) from exc
        expect = hmac.new(self._secret, payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expect, sig):
            raise StageTokenError("BAD_SIGNATURE")
        return json.loads(payload)

    def verify(self, token: str, *, acct: str, trade_date: str, stage: str,
               order_type: str, now: datetime | None = None) -> dict[str, Any]:
        """只校验、不消费。真正的消费在 `consume()`。"""
        data = self._decode(token)
        if data.get("acct") != acct:
            raise StageTokenError("ACCT_MISMATCH", f"{data.get('acct')} != {acct}")
        if data.get("trade_date") != trade_date:
            raise StageTokenError("DATE_MISMATCH", f"{data.get('trade_date')} != {trade_date}")
        if data.get("stage") != stage:
            raise StageTokenError("STAGE_MISMATCH", f"{data.get('stage')} != {stage}")
        if data.get("channel") != order_type:
            raise StageTokenError(
                "CHANNEL_MISMATCH",
                f"{stage} 阶段只允许 {data.get('channel')} 单，收到 {order_type}")
        cur = (now or _now()).isoformat(timespec="seconds")
        if cur >= data.get("expires_at", ""):
            raise StageTokenError("EXPIRED", f"{cur} >= {data.get('expires_at')}")
        row = self._conn.execute(
            "SELECT used_at FROM stage_tokens WHERE nonce=?", (data["nonce"],)).fetchone()
        if row is None:
            raise StageTokenError("UNKNOWN_TOKEN")
        if row["used_at"]:
            raise StageTokenError("ALREADY_USED", row["used_at"])
        return data

    def consume(self, token: str, *, acct: str, trade_date: str, stage: str,
                order_type: str, now: datetime | None = None) -> dict[str, Any]:
        """校验并一次性消费。成功返回令牌载荷。"""
        data = self.verify(token, acct=acct, trade_date=trade_date, stage=stage,
                           order_type=order_type, now=now)
        with self._conn:
            cur = self._conn.execute(
                "UPDATE stage_tokens SET used_at=? WHERE nonce=? AND used_at IS NULL",
                ((now or _now()).isoformat(timespec="seconds"), data["nonce"]))
            if cur.rowcount != 1:                     # 并发下被别人抢先消费
                raise StageTokenError("ALREADY_USED", "并发消费")
        return data

    # ---------------- 观测 ----------------
    def issued(self, *, acct: str, trade_date: str) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT nonce,stage,channel,task_id,issued_at,expires_at,used_at"
            " FROM stage_tokens WHERE acct=? AND trade_date=? ORDER BY issued_at",
            (acct, trade_date))]