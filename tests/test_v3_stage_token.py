"""阶段令牌的拒绝用例：对应 02-runtime-contract §5 与 H02。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ci.v3.stage_token import STAGE_CHANNEL, StageTokenError, StageTokenService

DAY = "2026-12-08"
T0 = datetime(2026, 12, 8, 8, 5, 0)


@pytest.fixture()
def svc(tmp_path: Path) -> StageTokenService:
    return StageTokenService(tmp_path / "st.db", "x" * 32)


def _issue(svc: StageTokenService, stage: str = "pre_market", task: str = "task-1") -> str:
    return svc.issue(acct="alpha", trade_date=DAY, stage=stage, task_id=task, now=T0)


def test_happy_path_consume_once(svc: StageTokenService) -> None:
    tok = _issue(svc)
    data = svc.consume(tok, acct="alpha", trade_date=DAY, stage="pre_market",
                       order_type="open", now=T0 + timedelta(minutes=1))
    assert data["task_id"] == "task-1" and data["channel"] == "open"

    with pytest.raises(StageTokenError) as exc:
        svc.consume(tok, acct="alpha", trade_date=DAY, stage="pre_market",
                    order_type="open", now=T0 + timedelta(minutes=2))
    assert exc.value.code == "ALREADY_USED"          # 重放即拒


def test_cross_channel_rejected(svc: StageTokenService) -> None:
    """盘前令牌不能下 pm_open/close 单——跨通道换仓从根上不可用。"""
    tok = _issue(svc, "pre_market")
    for bad in ("pm_open", "close"):
        with pytest.raises(StageTokenError) as exc:
            svc.verify(tok, acct="alpha", trade_date=DAY, stage="pre_market",
                       order_type=bad, now=T0)
        assert exc.value.code == "CHANNEL_MISMATCH"


def test_expired_rejected(svc: StageTokenService) -> None:
    tok = svc.issue(acct="alpha", trade_date=DAY, stage="tail", task_id="t",
                    ttl_minutes=5, now=T0)
    with pytest.raises(StageTokenError) as exc:
        svc.verify(tok, acct="alpha", trade_date=DAY, stage="tail",
                   order_type="close", now=T0 + timedelta(minutes=6))
    assert exc.value.code == "EXPIRED"


def test_wrong_date_account_stage(svc: StageTokenService) -> None:
    tok = _issue(svc)
    with pytest.raises(StageTokenError) as e1:
        svc.verify(tok, acct="alpha", trade_date="2026-12-09", stage="pre_market",
                   order_type="open", now=T0)
    assert e1.value.code == "DATE_MISMATCH"
    with pytest.raises(StageTokenError) as e2:
        svc.verify(tok, acct="baseline-v1", trade_date=DAY, stage="pre_market",
                   order_type="open", now=T0)
    assert e2.value.code == "ACCT_MISMATCH"
    with pytest.raises(StageTokenError) as e3:
        svc.verify(tok, acct="alpha", trade_date=DAY, stage="noon",
                   order_type="open", now=T0)
    assert e3.value.code == "STAGE_MISMATCH"


def test_forged_signature_rejected(svc: StageTokenService) -> None:
    tok = _issue(svc)
    body, sig = tok.rsplit(".", 1)
    forged = f"{body}.{'0' * len(sig)}"
    with pytest.raises(StageTokenError) as exc:
        svc.verify(forged, acct="alpha", trade_date=DAY, stage="pre_market",
                   order_type="open", now=T0)
    assert exc.value.code == "BAD_SIGNATURE"


def test_other_secret_rejected(tmp_path: Path) -> None:
    a = StageTokenService(tmp_path / "a.db", "a" * 32)
    b = StageTokenService(tmp_path / "b.db", "b" * 32)
    tok = a.issue(acct="alpha", trade_date=DAY, stage="pre_market", task_id="t", now=T0)
    with pytest.raises(StageTokenError) as exc:
        b.verify(tok, acct="alpha", trade_date=DAY, stage="pre_market",
                 order_type="open", now=T0)
    assert exc.value.code == "BAD_SIGNATURE"


def test_post_market_has_no_token(svc: StageTokenService) -> None:
    """盘后只做结算，不签发下单令牌。"""
    assert "post_market" not in STAGE_CHANNEL
    with pytest.raises(StageTokenError) as exc:
        svc.issue(acct="alpha", trade_date=DAY, stage="post_market", task_id="t")
    assert exc.value.code == "BAD_STAGE"


def test_token_requires_task(svc: StageTokenService) -> None:
    with pytest.raises(StageTokenError) as exc:
        svc.issue(acct="alpha", trade_date=DAY, stage="pre_market", task_id="")
    assert exc.value.code == "NO_TASK"


def test_audit_trail(svc: StageTokenService) -> None:
    tok = _issue(svc)
    svc.consume(tok, acct="alpha", trade_date=DAY, stage="pre_market",
                order_type="open", now=T0)
    rows = svc.issued(acct="alpha", trade_date=DAY)
    assert len(rows) == 1 and rows[0]["used_at"] and rows[0]["channel"] == "open"