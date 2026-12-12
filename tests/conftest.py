"""模型网关测试的共享工具。

放在 conftest 里，两个测试文件共用：
- `tests/test_v3_model_gateway.py`（功能契约）
- `tests/test_v3_gateway_authority.py`（计量权威契约）
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def _today() -> str:
    """账本日（UTC+8 的本地日历日）——必须和网关算的一致。"""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


@pytest.fixture
def fake_upstream() -> tuple[str, list[dict]]:
    """起一个假的 OpenAI 兼容上游，记录收到的请求头与体。"""
    seen: list[dict] = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:      # noqa: A003
            pass

        def do_POST(self) -> None:             # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            seen.append({"headers": dict(self.headers), "body": json.loads(raw or b"{}")})
            if (json.loads(raw or b"{}").get("stream")):
                # 流式：SSE（真实 provider 就是这样）
                sse = (
                    'data: {"id":"up-1","object":"chat.completion.chunk",'
                    '"model":"glm-5.3","choices":[{"index":0,"delta":'
                    '{"role":"assistant","content":"PONG"},"finish_reason":null}]}\\n\\n'
                    'data: {"id":"up-1","object":"chat.completion.chunk",'
                    '"model":"glm-5.3","choices":[{"index":0,"delta":{},'
                    '"finish_reason":"stop"}],"usage":{"prompt_tokens":1234,'
                    '"completion_tokens":56,"total_tokens":1290}}\\n\\n'
                    "data: [DONE]\\n\\n"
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
    threading = __import__("threading")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_port}/v1", seen


def post(port: int, payload: dict, *, path: str = "/v1/chat/completions",
         token: str | None = None) -> tuple[int, bytes]:
    """打一次网关（**不带 Authorization**——模拟"只有网关地址"）。"""
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-CI-Caller-Token"] = token
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode("utf-8"), method="POST",
        headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def start_gateway(spec: Path, budget_db: Path, *, port: int = 0,
                  caller_token: str = "") -> tuple[int, callable]:
    """起一个网关（线程），返回 (端口, 停止函数)。"""
    import threading

    from ci.v3.model_gateway import _BudgetGuard, _Handler, _Server, load_upstreams

    port_file = budget_db.parent / "gw.port"
    if port_file.exists():
        port_file.unlink()

    holder: dict[str, object] = {}

    def run() -> None:
        try:
            server = _Server(("127.0.0.1", port), _Handler,
                             upstreams=load_upstreams(spec),
                             guard=_BudgetGuard(budget_db),
                             budget_db=budget_db, pool="default",
                             caller_token=caller_token)
            holder["server"] = server
            holder["port"] = server.server_address[1]
            server.serve_forever()
        except Exception as exc:      # noqa: BLE001
            holder["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    for _ in range(100):
        if holder.get("error") is not None:
            raise holder["error"]
        if holder.get("port"):
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("网关没起来")

    def stop() -> None:
        server = holder.get("server")
        if server is not None:
            server.shutdown()
            server.server_close()

    return int(holder["port"]), stop
