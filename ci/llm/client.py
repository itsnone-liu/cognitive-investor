"""OpenAI 兼容的对话客户端（stdlib urllib，无第三方依赖）。

只做一件事：发一次 chat/completions 请求，把结果结构化返回。
重试/切换/熔断由 router 负责，这里不藏逻辑。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from ci.config import ModelTarget


class LLMError(Exception):
    """统一错误，带分类，供 router 决策。"""

    def __init__(self, kind: str, message: str, *, status: int | None = None,
                 retry_after: float | None = None, retryable: bool = False,
                 provider_body: str = ""):
        super().__init__(message)
        self.kind = kind          # network | timeout | rate_limit | auth | quota | server | bad_request | unknown
        self.status = status
        self.retry_after = retry_after
        self.retryable = retryable
        self.provider_body = provider_body[:2000]

    def __str__(self) -> str:  # pragma: no cover - 便于日志
        return f"LLMError({self.kind}, status={self.status}): {self.args[0] if self.args else ''}"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments_raw: str
    arguments: dict = field(default_factory=dict)

    def parse(self) -> dict:
        if self.arguments:
            return self.arguments
        try:
            self.arguments = json.loads(self.arguments_raw or "{}")
        except json.JSONDecodeError:
            self.arguments = {}
        return self.arguments


@dataclass
class Completion:
    text: str
    tool_calls: list[ToolCall]
    finish_reason: str
    model: str
    usage: dict
    raw: dict
    latency_s: float
    reasoning: str = ""

    @property
    def prompt_tokens(self) -> int:
        return int(self.usage.get("prompt_tokens") or 0)

    @property
    def completion_tokens(self) -> int:
        return int(self.usage.get("completion_tokens") or 0)


def _classify_http(status: int, body: str, headers: dict) -> LLMError:
    low = body.lower()
    retry_after = None
    ra = headers.get("retry-after")
    if ra:
        try:
            retry_after = float(ra)
        except (TypeError, ValueError):
            retry_after = None

    if status == 429:
        return LLMError("rate_limit", f"429 rate limited: {body[:300]}", status=status,
                        retry_after=retry_after, retryable=True, provider_body=body)
    if status in (401, 403):
        return LLMError("auth", f"{status} auth failed: {body[:300]}", status=status,
                        retryable=False, provider_body=body)
    if status == 402 or "insufficient" in low or "quota" in low or "arrearage" in low:
        return LLMError("quota", f"{status} quota/balance: {body[:300]}", status=status,
                        retryable=False, provider_body=body)
    if status >= 500:
        # 服务端错误：先原地重试，再切层
        return LLMError("server", f"{status} server error: {body[:300]}", status=status,
                        retryable=True, provider_body=body)
    if status in (400, 404, 422):
        return LLMError("bad_request", f"{status} bad request: {body[:400]}", status=status,
                        retryable=False, provider_body=body)
    return LLMError("unknown", f"{status}: {body[:300]}", status=status,
                    retryable=False, provider_body=body)


def call(target: ModelTarget, messages: list[dict], tools: list[dict] | None = None,
         *, max_tokens: int | None = None, temperature: float | None = None,
         response_format: dict | None = None) -> Completion:
    url = target.base_url.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": target.model,
        "messages": messages,
        "max_tokens": max_tokens or target.max_tokens,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    elif target.temperature is not None:
        payload["temperature"] = target.temperature
    if tools and target.supports_tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if response_format:
        payload["response_format"] = response_format
    payload.update(target.extra_body or {})

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {target.api_key}",
        },
    )

    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=target.timeout_s) as resp:
            body = resp.read().decode("utf-8", "replace")
            headers = {k.lower(): v for k, v in resp.headers.items()}
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        raise _classify_http(exc.code, body, headers) from None
    except (socket.timeout, TimeoutError) as exc:
        raise LLMError("timeout", f"timeout after {target.timeout_s}s: {exc}", retryable=True) from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise LLMError("timeout", f"timeout: {reason}", retryable=True) from None
        raise LLMError("network", f"network error: {reason}", retryable=True) from None
    except OSError as exc:
        raise LLMError("network", f"os error: {exc}", retryable=True) from None

    if status >= 400:
        raise _classify_http(status, body, headers)

    latency = time.time() - started
    try:
        doc = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LLMError("unknown", f"invalid json response: {body[:300]}", retryable=True) from exc

    if "error" in doc and doc.get("error"):
        err = doc["error"]
        msg = json.dumps(err, ensure_ascii=False)
        raise _classify_http(int(err.get("code") or 500) if str(err.get("code", "")).isdigit() else 500,
                            msg, headers)

    choices = doc.get("choices") or []
    if not choices:
        raise LLMError("unknown", "empty choices in response", retryable=True,
                       provider_body=body[:500])
    msg = choices[0].get("message") or {}
    tool_calls = []
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        tool_calls.append(ToolCall(
            id=tc.get("id") or f"call_{idx}",
            name=fn.get("name") or "",
            arguments_raw=fn.get("arguments") or "{}",
        ))

    return Completion(
        text=msg.get("content") or "",
        tool_calls=tool_calls,
        finish_reason=choices[0].get("finish_reason") or "",
        model=doc.get("model") or target.model,
        usage=doc.get("usage") or {},
        raw=doc,
        latency_s=latency,
        reasoning=msg.get("reasoning_content") or "",
    )