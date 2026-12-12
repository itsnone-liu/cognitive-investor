"""模型网关的契约测试（R0.5 步骤 4）。

## 为什么测这个

用户 2026-12-12 明确指出：
> 如果模型 API 凭据直接暴露在 Alpha 可以读取的环境变量中，
> 那么 Alpha 理论上可以绕过 DSH 预算网关直接请求模型。

⇒ 这些测试锁住网关的两条职责：
1. **凭据不出网关**：转发时用网关自己的 key，不透传调用方的；
2. **额度在网关侧也拦一道**：超上限直接 429，不打到上游。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ci.v3.budget import BudgetGateway  # noqa: E402

from conftest import post, start_gateway  # noqa: E402
from ci.v3.model_gateway import (  # noqa: E402
    _estimate_input,
    load_upstreams,
    serve,
)


# ── 上游表 ────────────────────────────────────────────────────────

def test_upstream_table_keeps_keys_out_of_config(tmp_path: Path) -> None:
    """上游表**不存明文 key**——只存"从哪个环境变量取"。"""
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        "  glm-coding:\n"
        "    base_url: https://example.invalid/v1\n"
        "    api_key_env: GLM_API_KEY\n",
        encoding="utf-8")
    # ⚠️ 没设 GLM_API_KEY ⇒ 该上游**不注册**（网关不持��的 key 就不用它）。
    assert load_upstreams(spec) == {}
    import os
    os.environ["GLM_API_KEY"] = "test-key-not-a-real-one"
    try:
        ups = load_upstreams(spec)
        assert "glm-coding" in ups
        up = ups["glm-coding"]
        assert up.key_env == "GLM_API_KEY"
        # ⚠️ 绝对不能把 key 本身写进**配置文件**
        #    （Upstream 对象里当然有 key——它就住在网关进程里）
        assert "test-key-not-a-real-one" not in spec.read_text(encoding="utf-8")
    finally:
        os.environ.pop("GLM_API_KEY", None)


def test_upstream_table_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_upstreams(tmp_path / "nope.yaml") == {}


# ── 输入估算 ──────────────────────────────────────────────────────

def test_estimate_input_counts_messages_and_tools() -> None:
    payload = {
        "messages": [
            {"role": "user", "content": "x" * 400},
            {"role": "assistant", "content": "y" * 100},
        ],
        "tools": [{"name": "t", "description": "z" * 200}],
    }
    n = _estimate_input(payload)
    assert n > 0
    # 多加一条消息应当估得更高
    more = dict(payload)
    more["messages"] = payload["messages"] + [{"role": "user", "content": "w" * 100}]
    assert _estimate_input(more) > n


def test_estimate_input_handles_empty() -> None:
    assert _estimate_input({}) == 0
    assert _estimate_input({"messages": []}) == 0


# ── 网关行为（真起一个服务） ──────────────────────────────────────

class _FakeUpstream:
    """假的上游：记录收到的 key 与请求，返回固定 usage。"""

    def __init__(self) -> None:
        self.seen_key = None
        self.seen_body = None
        self.hits = 0

    def __call__(self, path: str, body: bytes, headers: dict) -> tuple[int, bytes]:
        self.hits += 1
        self.seen_key = headers.get("authorization")
        self.seen_body = json.loads(body)
        payload = {
            "id": "cmpl-fake",
            "object": "chat.completion",
            "created": 0,
            "model": "fake-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1234, "completion_tokens": 56,
                      "total_tokens": 1290},
        }
        return 200, json.dumps(payload).encode("utf-8")


# ── 网关行为（真起一个服务） ──────────────────────────────────────
def _today() -> str:
    """网关用的"账本日"（本地日历日，+8 区）——必须和网关算的一致。"""
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def test_upstream_table_keeps_keys_out_of_config(tmp_path: Path) -> None:
    """上游表**不存明文 key**——只存"从哪个环境变量取"。"""
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        "  glm-coding:\n"
        "    base_url: https://example.invalid/v1\n"
        "    api_key_env: GLM_API_KEY\n",
        encoding="utf-8")
    # ⚠️ 没设 GLM_API_KEY ⇒ 该上游**不注册**（网关不持��的 key 就不用它）。
    assert load_upstreams(spec) == {}
    import os
    os.environ["GLM_API_KEY"] = "test-key-not-a-real-one"
    try:
        ups = load_upstreams(spec)
        assert "glm-coding" in ups
        up = ups["glm-coding"]
        assert up.key_env == "GLM_API_KEY"
        # ⚠️ 绝对不能把 key 本身写进**配置文件**
        #    （Upstream 对象里当然有 key——它就住在网关进程里）
        assert "test-key-not-a-real-one" not in spec.read_text(encoding="utf-8")
    finally:
        os.environ.pop("GLM_API_KEY", None)


def test_upstream_table_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_upstreams(tmp_path / "nope.yaml") == {}


# ── 输入估算 ──────────────────────────────────────────────────────

def test_estimate_input_counts_messages_and_tools() -> None:
    payload = {
        "messages": [
            {"role": "user", "content": "x" * 400},
            {"role": "assistant", "content": "y" * 100},
        ],
        "tools": [{"name": "t", "description": "z" * 200}],
    }
    n = _estimate_input(payload)
    assert n > 0
    # 多加一条消息应当估得更高
    more = dict(payload)
    more["messages"] = payload["messages"] + [{"role": "user", "content": "w" * 100}]
    assert _estimate_input(more) > n


def test_estimate_input_handles_empty() -> None:
    assert _estimate_input({}) == 0
    assert _estimate_input({"messages": []}) == 0


# ── 网关行为（真起一个服务） ──────────────────────────────────────

class _FakeUpstream:
    """假的上游：记录收到的 key 与请求，返回固定 usage。"""

    def __init__(self) -> None:
        self.seen_key = None
        self.seen_body = None
        self.hits = 0

    def __call__(self, path: str, body: bytes, headers: dict) -> tuple[int, bytes]:
        self.hits += 1
        self.seen_key = headers.get("authorization")
        self.seen_body = json.loads(body)
        payload = {
            "id": "cmpl-fake",
            "object": "chat.completion",
            "created": 0,
            "model": "fake-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1234, "completion_tokens": 56,
                      "total_tokens": 1290},
        }
        return 200, json.dumps(payload).encode("utf-8")


# ── 网关行为（真起一个服务） ──────────────────────────────────────
def _today() -> str:
    """网关用的"账本日"（本地日历日，+8 区）——必须和网关算的一致。"""
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def fake_upstream_unused() -> tuple[str, list[dict]]:
    """起一个假的 OpenAI 兼容上游，记录收到的请求头与体。"""
    seen: list[dict] = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:      # noqa: A003
            pass

        def do_POST(self) -> None:             # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            seen.append({"headers": dict(self.headers), "body": json.loads(raw)})
            if (json.loads(raw or b"{}").get("stream")):
                # 流式：SSE（真实 provider 就是这样）
                sse = (
                    'data: {"id":"up-1","object":"chat.completion.chunk",'
                    '"model":"glm-5.3","choices":[{"index":0,"delta":'
                    '{"role":"assistant","content":"PONG"},"finish_reason":null}]}\n\n'
                    'data: {"id":"up-1","object":"chat.completion.chunk",'
                    '"model":"glm-5.3","choices":[{"index":0,"delta":{},'
                    '"finish_reason":"stop"}],"usage":{"prompt_tokens":1234,'
                    '"completion_tokens":56,"total_tokens":1290}}\n\n'
                    "data: [DONE]\n\n"
                )
                body = sse.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            payload = {
                "id": "up-1", "object": "chat.completion", "created": 0,
                "model": "glm-5.3",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "PONG"}}],
                "usage": {"prompt_tokens": 1234, "completion_tokens": 56,
                          "total_tokens": 1290},
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_port}/v1", seen



def _post(port: int, payload: dict, *, path: str = "/v1/chat/completions"
          ) -> tuple[int, bytes]:
    """打一次网关（**不带 Authorization**——模拟"Alpha 只有网关地址"）。"""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()

def _start_gateway(spec: Path, budget_db: Path, *, port: int = 0
                   ) -> tuple[int, callable]:
    """起一个网关（线程），返回 (端口, 停止函数)。"""
    import time
    from ci.v3.model_gateway import serve

    port_file = budget_db.parent / "gw.port"
    if port_file.exists():
        port_file.unlink()

    holder: dict[str, object] = {}

    def run() -> None:
        try:
            serve("127.0.0.1", port, spec_path=spec,
                  budget_db=budget_db, port_file=port_file)
        except Exception as exc:      # noqa: BLE001
            holder["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    for _ in range(100):
        if holder.get("error") is not None:
            raise holder["error"]
        if port_file.exists():
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("网关没起来")
    bound = int(port_file.read_text(encoding="utf-8").strip())

    def stop() -> None:
        holder["stop"] = True

    return bound, stop


def test_gateway_proxies_with_its_own_key(tmp_path: Path, fake_upstream) -> None:
    """网关转发时用的是**网关自己的 key**，不要求调用方带 key。

    ⇒ Alpha 只需要知道网关地址；真 key 不出网关。
    """
    upstream, seen = fake_upstream
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        f"  test-prov:\n"
        f"    base_url: {upstream}\n"
        "    api_key_env: TEST_GW_KEY\n"
        "    model_map:\n"
        "      test-prov: real-model\n",
        encoding="utf-8")
    os.environ["TEST_GW_KEY"] = "gateway-own-key"
    try:
        db = tmp_path / "budget.db"
        gw = BudgetGateway(db)
        gw.set_limit(_today(), 100_000)
        port, stop = start_gateway(spec, db)
        try:
            status, body = post(port, {"model": "test-prov",
                                        "messages": [{"role": "user",
                                                      "content": "hi"}]})
            assert status == 200, body
            assert seen and seen[0]["headers"].get("Authorization") == "Bearer gateway-own-key", seen
            assert seen[0]["body"]["model"] == "real-model", "网关该把模型名映射成真的"
        finally:
            stop()
    finally:
        os.environ.pop("TEST_GW_KEY", None)




def test_gateway_refuses_when_budget_exhausted(tmp_path: Path, fake_upstream) -> None:
    """额度用完 ⇒ 网关直接 429，**不打到上游**。

    ⇒ 这就是"绕过 DSH 也绕不过额度"的那一道。
    """
    upstream, seen = fake_upstream
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        f"  test-prov:\n"
        f"    base_url: {upstream}\n"
        "    api_key_env: TEST_GW_KEY\n",
        encoding="utf-8")
    os.environ["TEST_GW_KEY"] = "k"
    try:
        db = tmp_path / "budget.db"
        gw = BudgetGateway(db)
        gw.set_limit(_today(), 10)          # 10 token 额度
        # 先把它花掉（模拟"已经用超了"）
        res = gw.reserve(_today(), est_input=9, max_output=1)
        gw.settle(res, input_tokens=10, output_tokens=0)
        port, stop = start_gateway(spec, db)
        try:
            status, body = post(port, {"model": "test-prov",
                                        "messages": [{"role": "user",
                                                      "content": "hi"}]})
            assert status == 429, body
            assert not seen, "额度不足时不该打到上游"
        finally:
            stop()
    finally:
        os.environ.pop("TEST_GW_KEY", None)


def test_settlement_failure_is_visible_not_silent() -> None:
    """记账失败**必须留痕**——静默 = 账本永远是 0 = 闸门形同虚设。

    ⚠️ 2026-12-12 实测踩过：写库失败被 `except: pass` 吞掉，
       账本一直是 0，而闸门看着"在工作"。
    """
    import inspect

    from ci.v3 import model_gateway

    src = inspect.getsource(model_gateway._Server._settle)
    assert "except Exception" in src
    # 不允许出现裸 except（会让日志里的 exc 未定义 ⇒ 报错被自己盖住）
    assert "except Exception:" not in src, "裸 except 会让日志里的 exc 未定义"
    assert "except Exception as exc" in src
    # 而且必须真的打印出来（不能只是 pass）
    assert "pass" not in src, "记账失败不能静默"


def test_gateway_streams_sse_through(tmp_path: Path, fake_upstream) -> None:
    """流式请求必须**透传字节**（SSE），不能缓冲成 JSON。

    ⇒ DSH 的 provider 适配器默认 `stream: true`；
    网关若缓冲，客户端会报 "Stream ended without finish_reason"。
    """
    upstream, seen = fake_upstream
    spec = tmp_path / "upstreams.yaml"
    spec.write_text(
        "providers:\n"
        "  test-prov:\n"
        f"    base_url: {upstream}\n"
        "    api_key_env: TEST_GW_KEY\n",
        encoding="utf-8")
    os.environ["TEST_GW_KEY"] = "gateway-own-key"
    try:
        db = tmp_path / "budget.db"
        gw = BudgetGateway(db)
        gw.set_limit(_today(), 100_000)
        port, stop = start_gateway(spec, db)
        try:
            status, body = post(port, {
                "model": "test-prov",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            })
            assert status == 200, body
            text = body.decode("utf-8", "replace")
            assert "data: " in text, f"应是 SSE 原文：{text[:200]}"
            assert "finish_reason" in text, "SSE 里应含 finish_reason"
        finally:
            stop()
    finally:
        os.environ.pop("TEST_GW_KEY", None)
