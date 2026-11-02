"""路由与 fallback 测试（monkeypatch，不走网络）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from ci.config import ModelTarget, RouterConfig
from ci.llm import client as llm_client
from ci.llm.client import Completion, LLMError
from ci.llm.router import ModelRouter


def targets() -> list[ModelTarget]:
    return [
        ModelTarget(name="primary", provider="p", base_url="http://x/v1",
                    model="m1", api_key_env="K", api_key="k"),
        ModelTarget(name="secondary", provider="p", base_url="http://x/v1",
                    model="m2", api_key_env="K", api_key="k"),
    ]


def router(tmp_path: Path, **kw) -> ModelRouter:
    cfg = RouterConfig(targets=targets(), backoff_base_s=0.0, rate_limit_wait_s=0.0, **kw)
    return ModelRouter(cfg, tmp_path)


def fake_ok(target, messages, tools=None, **kw):
    return Completion(text="ok", tool_calls=[], finish_reason="stop", model=target.model,
                      usage={"prompt_tokens": 10, "completion_tokens": 5}, raw={},
                      latency_s=0.01)


def test_fallback_on_server_error(tmp_path: Path, monkeypatch) -> None:
    calls = []

    def fake(target, messages, tools=None, **kw):
        calls.append(target.name)
        if target.name == "primary":
            raise LLMError("server", "500", status=500, retryable=True)
        return fake_ok(target, messages)

    monkeypatch.setattr(llm_client, "call", fake)
    r = router(tmp_path)
    comp, records = r.complete([{"role": "user", "content": "hi"}], task_id="t1")
    assert comp.text == "ok"
    assert calls.count("primary") == 2          # 同层重试 2 次
    assert calls[-1] == "secondary"
    assert records[-1].fallback_reason.startswith("primary")


def test_auth_error_escalates_immediately(tmp_path: Path, monkeypatch) -> None:
    calls = []

    def fake(target, messages, tools=None, **kw):
        calls.append(target.name)
        if target.name == "primary":
            raise LLMError("auth", "401", status=401, retryable=False)
        return fake_ok(target, messages)

    monkeypatch.setattr(llm_client, "call", fake)
    r = router(tmp_path)
    comp, _ = r.complete([{"role": "user", "content": "hi"}])
    assert comp.text == "ok"
    assert calls == ["primary", "secondary"]     # 不重试


def test_bad_request_does_not_escalate(tmp_path: Path, monkeypatch) -> None:
    def fake(target, messages, tools=None, **kw):
        raise LLMError("bad_request", "400 context too long", status=400,
                       retryable=False, provider_body="context length exceeded")

    monkeypatch.setattr(llm_client, "call", fake)
    r = router(tmp_path)
    with pytest.raises(LLMError) as ei:
        r.complete([{"role": "user", "content": "hi"}])
    assert ei.value.kind == "bad_request"


def test_all_fail_raises_explicitly(tmp_path: Path, monkeypatch) -> None:
    def fake(target, messages, tools=None, **kw):
        raise LLMError("network", "down", retryable=True)

    monkeypatch.setattr(llm_client, "call", fake)
    r = router(tmp_path)
    with pytest.raises(LLMError) as ei:
        r.complete([{"role": "user", "content": "hi"}])
    assert ei.value.kind == "all_targets_failed"


def test_circuit_opens(tmp_path: Path, monkeypatch) -> None:
    def fake(target, messages, tools=None, **kw):
        raise LLMError("network", "down", retryable=True)

    monkeypatch.setattr(llm_client, "call", fake)
    r = router(tmp_path, circuit_fail_threshold=2, circuit_cooldown_s=600)
    with pytest.raises(LLMError):
        r.complete([{"role": "user", "content": "hi"}])
    assert r.health()["primary"]["circuit_open"] is True


def test_audit_written(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(llm_client, "call", fake_ok)
    r = router(tmp_path)
    r.complete([{"role": "user", "content": "hi"}], task_id="t9")
    usage = r.audit.daily_usage()
    assert usage["calls"] == 1 and usage["ok"] == 1
    assert usage["prompt_tokens"] == 10