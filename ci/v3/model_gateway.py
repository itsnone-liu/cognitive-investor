"""模型网关：**唯一的模型计量权威** + 凭据不出网关。

## 为什么需要它（用户 2026-12-12）

> 如果模型 API 凭据直接暴露在 Alpha 可以读取的环境变量中，
> 那么 Alpha 理论上可以绕过 DSH 预算网关直接请求模型。

⇒ 网关做两件事：
1. **凭据不出网关**：Alpha 只知道网关地址，不知道真 key；
2. **计量权威在这里**：所有模型消耗都由网关**预留→结算**，
   DSH 侧那道（`budget-gate`）**只做观测与提示，不再重复记账**。

## 计量设计（2026-12-12 审阅后修正）

⚠️ 之前网关是"先查额度、发出请求、再记一笔"——
那是 B2-2 早就排除过的并发设计，而且**与 DSH 侧重复计量**
（实测：同一次物理请求在账本里出现两条记录，
 一条记全量输入、一条记缓存增量 ⇒ 总额虚高近一倍）。

⇒ 现在网关**复用 `BudgetGateway.reserve` / `settle`**：
原子预留（`BEGIN IMMEDIATE` 读-改-写）⇒ 多个并发请求不会同时通过；
预留不足直接拒；结算按**上游返回的真实 usage**，缺失时按预留额保守记账。

## 形态

```
Alpha ──► 模型网关（本进程，持有 key + 账本）──► 真 provider
             │  ① 原子预留（不够 ⇒ 429，请求**根本没发出**）
             │  ② 转发（用网关自己的 key）
             │  ③ 按真实 usage 结算回账本
```

⚠️ DSH 的 `budget-gate` 仍在，但它的角色降级为
**观测 + 提前结束活动**（它能看到"快到上限了"），
**不再自己记账** ⇒ 单一计量权威，不会重复计量。
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ci.v3.budget import BudgetExceeded, BudgetGateway

#: 网关识别的上游（真实 provider）。key 从**环境**读——那是服务进程的，
#: 不是 Alpha 的（Alpha 连 bridge.env 都读不了）。
UPSTREAMS: dict[str, dict[str, str]] = {
    "glm-coding": {
        "base_url": "https://open.bigmodel.cn/api/coding/paas/v4",
        "key_env": "GLM_API_KEY",
    },
}


# ── 上游 provider 表 ─────────────────────────────────────────────

class Upstream:
    """一个上游 provider：真 base_url + 真 key（**只在网关进程里**）。"""

    def __init__(self, name: str, base_url: str, api_key: str,
                 model_map: dict[str, str] | None = None,
                 key_env: str = "", timeout_s: float = 120.0) -> None:
        self.name = name
        # ⚠️ key_env 是**环境变量名**（不是 key 本身）——
        #    留着它是为了诊断"是哪个变量没设"，不是给 Alpha 用的。
        self.key_env = key_env
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        # 网关暴露给 Alpha 的模型名 → 真上游的模型名
        self.model_map = model_map or {}
        self.timeout_s = timeout_s

    def real_model(self, model: str) -> str:
        return self.model_map.get(model, model)


def load_upstreams(spec_path: str | Path) -> dict[str, Upstream]:
    """读上游表。

    ⚠️ **key 不写在这个文件里**——文件里只写**环境变量名**：
    真 key 仍在网关进程的环境里（由服务启动时注入）。
    ⇒ 这个文件本身可以放在 Alpha 能读的地方。
    """
    import yaml
    try:
        raw = yaml.safe_load(Path(spec_path).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        # ⚠️ 文件不存在/读不了 ⇒ **没有上游**（不是错误）。
        #    服务启动时如果 spec 路径错了，网关会一个 provider 都不注册——
        #    那时调用会得到"未知 provider"，一眼看得出配置没生效。
        return {}
    out: dict[str, Upstream] = {}
    # ⚠️ 两种键名都认（`upstreams` / `providers`）——
    #    配置是人写的，别因为拼写不同就静默不注册。
    specs = raw.get("upstreams") or raw.get("providers") or {}
    for name, spec in specs.items():
        env_name = spec.get("api_key_env") or ""
        key = os.environ.get(env_name, "")
        if not key:
            continue                      # 没有 key 的上游不注册
        out[name] = Upstream(name, spec["base_url"], key, spec.get("model_map"),
                             key_env=env_name,
                             timeout_s=float(spec.get("timeout_s", 120.0)))
    return out


def _host_name() -> str:
    """本机主机名（写进预留 meta，供跨机共享账本时判死活）。"""
    import socket
    try:
        return socket.gethostname()
    except Exception:                       # noqa: BLE001
        return "unknown"


# ── 账本日 ───────────────────────────────────────────────────────

def budget_day(now: datetime | None = None, *, offset_hours: int = 8) -> str:
    """**每次请求**按权威时区算账本日。

    ⚠️ 2026-12-12 审阅修正：之前 `gw_day` 在服务启动时算一次就固定了，
    网关连续跑过午夜后会一直用启动那天的池子。
    ⇒ 现在每次请求现算。
    """
    moment = now or datetime.now(timezone.utc)
    return (moment + timedelta(hours=offset_hours)).strftime("%Y-%m-%d")


# ── 额度闸门（原子预留） ──────────────────────────────────────────

class _BudgetGuard:
    """网关侧的额度闸门：**原子预留**，不是"查一下再决定"。

    ⚠️ 2026-12-12 审阅修正（三个问题一次修掉）：

    ① **必须原子预留**（P0-1）
       之前是"查 used → 判断 → 发出请求 → 事后记账"，
       多个并发请求会**同时**通过检查（这正是 B2-2 排除过的设计）。
       ⇒ 现在走 `BudgetGateway.reserve()`：显式事务 `BEGIN IMMEDIATE`
       的读-改-写 ⇒ 并发下不会双花。

    ② **没建额度必须拒绝**（P0-2）
       之前 `if limit is None: return` —— 把控制责任交回 DSH。
       但网关存在的意义就是"防止绕过 DSH"⇒ 交回去等于没有闸门。
       ⇒ 现在没有额度 ⇒ **拒绝**（`reserve()` 本身也是这个语义：
       `未设定额度，拒绝调用（无额度不得外呼）`）。

    ③ **异常/未知用量必须保守记账**（P0-3）
       上游报错、usage 缺失、客户端提前断开 ⇒ 钱**可能已经花了**
       ⇒ 按预留额兜底记账（`settle(input_tokens=None, ...)`
       会计成 `unknown` 状态并按预留额全额计入）。
       ⇒ 绝不按零处理。
    """

    def __init__(self, budget_db: str | Path, pool: str = "default") -> None:
        self.gw = BudgetGateway(budget_db)
        self.pool = pool

    def reserve(self, day: str, est_input: int, max_output: int, *,
                meta: dict[str, Any] | None = None):
        """原子预留。额度不足 / 未设额度 ⇒ 抛 `BudgetExceeded`。"""
        return self.gw.reserve(day, est_input, max_output, pool=self.pool, meta=meta)

    def settle(self, res, *, input_tokens: int | None, output_tokens: int | None,
               provider: str = "", model: str = "", note: str = "") -> dict:
        """按实际 usage 结算；**用量未知时按预留额保守记账**。"""
        return self.gw.settle(res, input_tokens=input_tokens,
                              output_tokens=output_tokens,
                              provider=provider, model=model,
                              cost_basis="reported", note=note)

    def void(self, res, reason: str) -> None:
        """作废预留（**只在请求确实没发出去时**用）。"""
        try:
            self.gw.void(res, reason)
        except Exception:                       # noqa: BLE001
            pass


# ── 用量解析 ─────────────────────────────────────────────────────

def _usage_of(raw: bytes) -> dict:
    """从上游响应里取出 usage。

    ⚠️ 上游可能回**两种**东西：
    - 非流式：普通 JSON，`{"usage": {...}}`
    - 流式：SSE，最后一个 `data:` 事件里带 `usage`
    ⇒ 两种都要认。
    """
    if not raw:
        return {}
    # ① 普通 JSON
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            return data["usage"]
    except (ValueError, json.JSONDecodeError):
        pass
    # ② SSE：找最后一个带 usage 的 data 事件
    best: dict = {}
    for block in raw.split(b"\n\n"):
        for line in block.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except (ValueError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                best = obj["usage"]
    return best


def _safe_json(raw: bytes) -> dict:
    """把上游的响应体解析成 JSON 透传给调用方。

    ⚠️ 解析不了就原样包一层错误——**不要**把上游原文当 JSON 吐出去
    （上游可能是 SSE 流或 HTML 错误页）。
    """
    try:
        data = json.loads(raw or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"error": {"message": "上游返回的不是 JSON", "type": "bad_upstream"}}
    return data if isinstance(data, dict) else {"data": data}


def _estimate_input(payload: dict) -> int:
    """粗估输入 token（**只用来做预留**，不是记账）。

    ⚠️ 记账用的是上游返回的真实 usage。
    这里估高了只是"多占一点额度"，估低了会被结算时的真实值纠正。
    """
    total = 0
    for m in payload.get("messages") or []:
        content = m.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict):
                    total += len(str(blk.get("text") or ""))
    for t in payload.get("tools") or []:
        total += len(json.dumps(t, ensure_ascii=False))
    return total // 2


# ── HTTP 处理 ────────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    """OpenAI 兼容的 `/v1/chat/completions`（够 DSH 的 provider 适配器用）。

    ⚠️ 只代理**白名单里的 provider**：
    Alpha 不能借网关去打任意上游（那等于把它当跳板）。
    """

    server_version = "ci-model-gateway/2.0"

    # -- 工具 -------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:   # noqa: A003
        if self.server.gw_verbose:
            print("[model-gateway] " + fmt % args, flush=True)

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse(self, status: int, content_type: str, body: bytes) -> None:
        """把**原始字节**（SSE）透传给调用方。

        ⚠️ 非流式的 `_send` 会把内容包成 JSON ⇒ SSE 会被破坏。
        ⚠️ 必须给 `Content-Length`：否则 Python 的 handler 会用
        chunked 分帧，而多一层 chunk 边界会让 SSE 解析器读到半个事件
        （实测：pi-ai 报 "malformed server-sent event JSON"）。
        """
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self) -> None:            # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "ci-gateway"}
                for name in self.server.gw_upstreams]})
            return
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:           # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": {"message": "not found"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": {"message": "bad request"}})
            return
        try:
            self.server.gw_handle(self, payload)
        except BudgetExceeded as exc:
            self._send(429, {"error": {"message": str(exc), "type": "budget_exceeded"}})
        except Exception as exc:                    # noqa: BLE001
            self._send(502, {"error": {"message": f"上游失败: {exc}"}})


# ── 服务进程 ──────────────────────────────────────────────────────

class _Server(ThreadingHTTPServer):
    """带一点状态的 HTTP 服务（把网关需要的对象挂在实例上）。"""

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        """⚠️ 默认实现**静默**吞掉异常 ⇒ 请求方只看到"连接被关闭"。

        ⇒ 打印出来，否则排查时完全看不到原因（2026-12-12 踩到）。
        """
        import traceback
        print("[model-gateway] request error:", flush=True)
        traceback.print_exc()

    def __init__(self, addr, handler, *, upstreams, guard, budget_db, pool,
                 day_offset_hours: int = 8, caller_token: str = ""):
        super().__init__(addr, handler)
        self.gw_upstreams = upstreams
        self.gw_guard = guard
        self.gw_budget_db = budget_db
        self.gw_pool = pool
        # ⚠️ 账日**不固定**——每次请求现算（P0-4）。
        self.gw_day_offset_hours = day_offset_hours
        # ⚠️ 调用者令牌（可选）：区分"谁能用这个网关"。
        #    本地 HTTP 地址本身**不是**身份认证（审阅意见四）。
        #    为空 ⇒ 不做校验（单机单用户的旧行为）。
        self.gw_caller_token = caller_token
        self.gw_verbose = os.environ.get("CI_GATEWAY_VERBOSE") == "1"
        self.gw_lock = threading.Lock()

    def _day(self) -> str:
        """本次请求的账本日（**每次现算**）。"""
        return budget_day(offset_hours=self.gw_day_offset_hours)

    def _check_caller(self, handler) -> bool:
        """校验调用者令牌（配置了才校验）。

        ⚠️ 本地 HTTP 地址**不等于**调用者身份认证（审阅意见四）：
        同机任何进程都能打这个端口。
        ⇒ 配了 `caller_token` 就必须在请求头里带对，否则拒绝。
        """
        if not self.gw_caller_token:
            return True
        given = handler.headers.get("X-CI-Caller-Token", "")
        if os.environ.get("CI_GATEWAY_DEBUG"):
            print(f"[model-gateway] incoming headers: "
                  f"{sorted(handler.headers.keys())}", flush=True)
        if given != self.gw_caller_token:
            print("[model-gateway] caller token mismatch — rejecting", flush=True)
            return False
        return True

    def gw_handle(self, handler, payload: dict) -> None:
        """一次模型调用的完整生命周期：**预留 → 转发 → 结算**。

        ⚠️ 顺序很重要（审阅 P0-1/P0-3）：
        - 预留**在发出请求之前** ⇒ 额度不够时请求**根本没发出去**；
        - 结算**在返回响应之后**，但用 try/finally 保证**一定执行**
          ⇒ 客户端提前断开也不会漏记；
        - 上游失败/usage 缺失 ⇒ 按**预留额**保守记账（不按零）。
        """
        if not self._check_caller(handler):
            handler._send(401, {"error": {"message": "调用者令牌不正确",
                                         "type": "unauthorized"}})
            return

        model = str(payload.get("model") or "")
        # ⚠️ 两种命中方式：
        #    ① 模型名**就是** provider 名（上游表直接用它做 key）；
        #    ② 模型名在某个 provider 的 `model_map` 里（"网关名→上游名"）。
        upstream = self.gw_upstreams.get(model)
        if upstream is None:
            for cand in self.gw_upstreams.values():
                if model in (cand.model_map or {}):
                    upstream = cand
                    break
        if upstream is None:
            handler._send(400, {"error": {
                "message": f"网关不代理该模型: {model}",
                "type": "unknown_model"}})
            return

        day = self._day()
        est_input = _estimate_input(payload)
        max_output = int(payload.get("max_tokens")
                         or payload.get("max_completion_tokens") or 4096)

        # ① **原子预留**（P0-1/P0-2）：不够 ⇒ 请求根本没发出。
        try:
            res = self.gw_guard.reserve(day, est_input, max_output, meta={
                "source": "model-gateway",
                "model": model,
                "provider": upstream.name,
                # ⚠️ **持有者身份**——`reap_stale` 靠它判断"进程是否还活着"。
                #   少了它，那笔预留会永远停在 held（额度假占用）。
                #   （2026-12-12 实测：网关预留没记 owner_pid ⇒ 一笔 122,273
                #    的预留 reap 不掉。）
                "owner_pid": os.getpid(),
                "owner_host": _host_name(),
            })
        except BudgetExceeded as exc:
            handler._send(429, {"error": {"message": str(exc),
                                          "type": "budget_exceeded"}})
            return

        # ② 转发（真 key 只在这里用）
        out_payload = dict(payload)
        out_payload["model"] = upstream.real_model(model)
        body = json.dumps(out_payload).encode("utf-8")
        req = urllib.request.Request(
            upstream.base_url, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {upstream.api_key}"})

        # ⚠️ DSH 的适配器默认**流式**⇒ 必须透传 SSE，
        #    缓冲后转成 JSON 会被判成 "Stream ended without finish_reason"。
        if bool(payload.get("stream")):
            self._forward_stream(upstream, payload, out_payload, handler, res, day)
            return

        try:
            with urllib.request.urlopen(req, timeout=upstream.timeout_s) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            # ⚠️ 上游报错**必须转回去**：不转的话客户端只看到"连接被关闭"。
            err_body = exc.read()
            detail = err_body.decode("utf-8", "replace")[:600]
            print(f"[model-gateway] upstream {exc.code}: {detail}", flush=True)
            # ⚠️ 上游可能已经收了钱但没给 usage ⇒ **保守记账**（按预留额）。
            self._settle(res, upstream, model, day, raw=None, note="upstream-error")
            handler._send(exc.code, {
                "error": {"message": f"上游返回 {exc.code}: {detail}",
                          "type": "upstream_error"}})
            return
        except Exception as exc:                # noqa: BLE001
            # ⚠️ 同样：可能已经花了钱 ⇒ 保守记账，不按零。
            self._settle(res, upstream, model, day, raw=None, note=f"error:{exc}")
            handler._send(502, {"error": {"message": f"上游失败: {exc}"}})
            return

        # ③ 结算：按**上游返回的真实 usage**。
        self._settle(res, upstream, model, day, raw=raw)
        handler._send(status, _safe_json(raw))

    def _forward_stream(self, upstream, payload: dict, out_payload: dict,
                        handler, res, day: str) -> None:
        """流式转发：上游的 SSE **原样透传**给调用方。

        ⚠️ 结算仍要发生：流式响应里 usage 在**最后一块**，
        所以转发结束后再从收到的字节里找 usage。
        ⚠️ 客户端提前断开（BrokenPipe）⇒ **仍然要结算**（钱已经花了）。
        """
        req = urllib.request.Request(
            upstream.base_url, data=json.dumps(out_payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {upstream.api_key}",
                     "Accept": "text/event-stream"})
        collected = b""
        try:
            with urllib.request.urlopen(req, timeout=upstream.timeout_s) as resp:
                # ⚠️ 流式的长度事先不知道 ⇒ 不能发 Content-Length
                #    （发了 0 客户端会认为"空响应"）。
                #    ⇒ 改成 HTTP/1.0 风格：**发完就关连接**，
                #    客户端按"读到 EOF"结束（这正是 SSE 的常规做法）。
                handler.protocol_version = "HTTP/1.0"
                handler.send_response(resp.status)
                ctype = resp.headers.get("Content-Type", "text/event-stream")
                handler.send_header("Content-Type", ctype)
                handler.send_header("Cache-Control", "no-cache")
                handler.send_header("Connection", "close")
                handler.end_headers()
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    collected += chunk
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
                handler.close_connection = True
        except urllib.error.HTTPError as exc:
            err_body = exc.read()
            detail = err_body.decode("utf-8", "replace")[:600]
            print(f"[model-gateway] upstream {exc.code}: {detail}", flush=True)
            self._settle(res, upstream, str(payload.get("model") or ""), day,
                         raw=None, note="upstream-error")
            try:
                handler._send(exc.code, {
                    "error": {"message": f"上游返回 {exc.code}: {detail}",
                              "type": "upstream_error"}})
            except Exception:                   # noqa: BLE001
                pass
            return
        except Exception as exc:                # noqa: BLE001
            self._settle(res, upstream, str(payload.get("model") or ""), day,
                         raw=None, note=f"error:{exc}")
            try:
                handler._send(502, {"error": {"message": f"上游失败: {exc}"}})
            except Exception:                   # noqa: BLE001
                pass
            return
        # ⚠️ 诊断：SSE 必须是**完整**的（有 data: 事件 + [DONE]）。
        #    截断的上游流会让客户端报 "malformed server-sent event JSON"，
        #    而网关这边看不出区别 ⇒ 记下来。
        if os.environ.get("CI_GATEWAY_DEBUG"):
            tail = collected[-80:].decode("utf-8", "replace")
            has_done = b"data: [DONE]" in collected
            n_events = collected.count(b"\ndata:")
            print(f"[model-gateway] stream: {len(collected)}B events={n_events} "
                  f"done={has_done} tail={tail!r}", flush=True)
        self._settle(res, upstream, str(payload.get("model") or ""), day,
                     raw=collected)

    def _settle(self, res, upstream, model: str, day: str, *,
                raw: bytes | None, note: str = "") -> None:
        """结算：**用量未知 ⇒ 按预留额保守记账**（P0-3）。

        ⚠️ 绝不按零处理——"上游可能已经收了钱但没报 usage"。
        """
        usage = _usage_of(raw) if raw else {}
        it = int(usage.get("prompt_tokens") or 0) if usage else None
        ot = int(usage.get("completion_tokens") or 0) if usage else None
        if usage and (it or ot):
            it, ot = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        else:
            # ⚠️ usage 缺失 ⇒ 按预留额（settle 内部会标 unknown 并全额计入）。
            it, ot = None, None
        try:
            self.gw_guard.settle(res, input_tokens=it, output_tokens=ot,
                                 provider=upstream.name, model=model,
                                 note=note or "model-gateway")
        except Exception as exc:               # noqa: BLE001
            # ⚠️ 记账失败**不许**把用户的回答弄丢（上游已经付过钱了）。
            #    但**不能静默**：静默 = 账本永远是 0 = 闸门形同虚设。
            print(f"[model-gateway] 记账失败: {exc}", flush=True)


# ── 启动 ──────────────────────────────────────────────────────────

def serve(host: str, port: int, *, spec_path: str | Path,
          budget_db: str | Path, pool: str = "default",
          day_offset_hours: int = 8, port_file: str | Path | None = None,
          caller_token: str = "") -> None:
    """跑网关进程（持有 provider 凭据的那一侧）。"""
    upstreams = load_upstreams(spec_path)
    if not upstreams:
        raise SystemExit("网关：没有可用的上游 provider")
    guard = _BudgetGuard(budget_db, pool=pool)
    server = _Server((host, port), _Handler, upstreams=upstreams, guard=guard,
                     budget_db=budget_db, pool=pool,
                     day_offset_hours=day_offset_hours,
                     caller_token=caller_token)
    bound = server.server_address[1]
    print(f"[model-gateway] listening on {host}:{bound} "
          f"providers={sorted(upstreams)}", flush=True)
    # ⚠️ 端口文件：让"起网关的脚本"能拿到实际端口（port=0 时由系统分配）。
    if port_file:
        Path(port_file).write_text(str(bound), encoding="utf-8")
    server.serve_forever()
    return bound
