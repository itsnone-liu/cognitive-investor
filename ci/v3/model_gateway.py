"""模型网关：持有 provider 凭据，并在这条路径上**再拦一道额度**。

## 为什么需要它（用户 2026-12-12）

> 如果模型 API 凭据直接暴露在 Alpha 可以读取的环境变量中，
> 那么 Alpha 理论上可以绕过 DSH 预算网关直接请求模型。
> 这个问题也要纳入最小隔离研究。

⇒ 网关做两件事：
1. **凭据不出网关**：Alpha 只知道网关地址，不知道真 key；
2. **额度在网关侧也拦一道**：DSH 侧那道（`llm/stream` 拦截）挡不住
   "Alpha 绕过 DSH 直接打网关"；网关这道按**账本**判，绕不过。

## 形态

```
Alpha ──► 模型网关（本进程，持有 key + 账本）──► 真 provider
             │  ① 查账本：没额度 ⇒ 429
             │  ② 转发 + 记 usage（结算回账本）
```

⚠️ 网关**不是**唯一的一道：DSH 侧 `llm/stream` 仍在，
两道叠加（任一道都能拦住）。
"""


from __future__ import annotations

import json
import os
import threading
from pathlib import Path
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        # 网关暴露给 Alpha 的模型名 → 真模型名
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
                             key_env=env_name)
    return out


# ── 额度检查 ─────────────────────────────────────────────────────

class _BudgetGuard:
    """网关侧的额度闸门。

    ⚠️ 与 DSH 侧那道**独立**：DSH 侧按请求预留、结算；
    这里按"已结算额"判有没有超上限——
    ⇒ 即使有人绕过 DSH 直接打网关，这道也拦得住。
    """

    def __init__(self, budget_db: str | Path, pool: str = "default") -> None:
        from ci.v3.budget import BudgetGateway
        self.gw = BudgetGateway(budget_db)
        self.pool = pool

    def check(self, day: str, est_input: int, max_output: int) -> None:
        """网关侧的额度闸门。

        ⚠️ 判据用**已结算额**（spent），不是估算：
        "有人绕过 DSH 直接打网关"这种绕过**不会**产生预留，
        只有已结算的真实消耗才拦得住它。
        """
        spent, held = self.gw.used(day, pool=self.pool)
        limit = self._limit(day)
        if limit is None:
            return                          # 没设额度 ⇒ 不由网关拦（交回 DSH 那道）
        need = max(0, int(est_input)) + max(0, int(max_output))
        if spent + held + need > limit:
            raise BudgetExceeded(
                f"网关额度不足：{day}/{self.pool} 上限 {limit}，"
                f"已用 {spent}，占用 {held}，本次需 {need}")

    def _limit(self, day: str) -> int | None:
        row = self.gw._conn.execute(
            "SELECT limit_tokens FROM pools WHERE day=? AND pool=?",
            (day, self.pool)).fetchone()
        return int(row["limit_tokens"]) if row else None
    def _limit(self, day: str) -> int | None:
        row = self.gw._conn.execute(
            "SELECT limit_tokens FROM pools WHERE day=? AND pool=?",
            (day, self.pool)).fetchone()
        return int(row["limit_tokens"]) if row else None


# ── HTTP 处理 ────────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    """OpenAI 兼容的 `/v1/chat/completions`（够 DSH 的 provider 适配器用）。

    ⚠️ 只代理**白名单里的 provider**：
    Alpha 不能借网关去打任意上游（那等于把它当跳板）。
    """

    server_version = "ci-model-gateway/1.0"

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

    def do_GET(self) -> None:            # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "ci-gateway"}
                for name in self.server.gw_upstreams]})
            return
        self._send(404, {"error": {"message": "not found"}})

    def _send_raw(self, status: int, ctype: str, body: bytes) -> None:
        """把**原始字节**（SSE）透传。

        ⚠️ 非流式的 `_send` 会把内容包成 JSON ⇒ SSE 会被破坏。
        ⚠️ 必须带 Content-Length：Python 的 handler 默认用 chunked，
        会多写一段结尾的 "0\r\n\r\n" ⇒ 客户端把 SSE 解析坏
        （实测：pi-ai 报 "malformed server-sent event JSON"）。
        """
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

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
                 day_offset_hours: int = 8):
        super().__init__(addr, handler)
        self.gw_upstreams = upstreams
        self.gw_guard = guard
        self.gw_budget_db = budget_db
        self.gw_pool = pool
        from datetime import datetime, timedelta, timezone
        self.gw_day = (datetime.now(timezone.utc)
                       + timedelta(hours=day_offset_hours)).strftime("%Y-%m-%d")
        self.gw_verbose = os.environ.get("CI_GATEWAY_VERBOSE") == "1"
        self.gw_lock = threading.Lock()

    def gw_handle(self, handler, payload: dict) -> None:
        """转发一次补全请求，并结算 usage。"""
        import urllib.error
        import urllib.request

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

        # ① 额度闸门（绕过 DSH 也拦得住）
        est_input = _estimate_input(payload)
        max_output = int(payload.get("max_tokens") or 4096)
        try:
            self.gw_guard.check(self.gw_day, est_input, max_output)
        except Exception as exc:                # noqa: BLE001
            handler._send(429, {"error": {
                "message": str(exc), "type": "budget_exceeded"}})
            return

        # ② 转发（真 key 只在这里用）
        # ⚠️ 网关暴露给 Alpha 的模型名 → 真模型名（映射在**配置**里，不给 Alpha 看）。
        if os.environ.get("CI_GW_DEBUG"):
            print(f"[model-gateway] req keys={sorted(payload)} "
                  f"stream={payload.get('stream')} model={payload.get('model')} "
                  f"opts={payload.get('stream_options')}", flush=True)
        out_payload = dict(payload)
        out_payload["model"] = upstream.real_model(str(payload.get("model") or ""))
        body = json.dumps(out_payload).encode("utf-8")
        req = urllib.request.Request(
            upstream.base_url, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {upstream.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=upstream.timeout_s) as resp:
                status = resp.status
                ctype = resp.headers.get("Content-Type", "")
                # ⚠️ **流式必须透传字节**，不能缓冲后转成 JSON
                #    （DSH 的 provider 适配器默认 stream:true；
                #     缓冲会让客户端判成 "Stream ended without finish_reason"）。
                if "text/event-stream" in ctype or bool(payload.get("stream")):
                    raw = resp.read()
                    handler._send_sse(status, ctype or "text/event-stream", raw)
                else:
                    raw = resp.read()
                    handler._send(status, _safe_json(raw))
        except urllib.error.HTTPError as exc:
            # ⚠️ 上游报错**必须转回去**：不转的话客户端只看到
            #    "连接被关闭"，排查时完全看不到上游说了什么
            #    （2026-12-12 实测：DSH 报 "malformed server-sent event JSON"，
            #      真因是上游 4xx，而网关把错误吞了）。
            err_body = exc.read()
            try:
                detail = err_body.decode("utf-8", "replace")[:600]
            except Exception:                   # noqa: BLE001
                detail = repr(err_body)[:600]
            print(f"[model-gateway] upstream {exc.code}: {detail}", flush=True)
            handler._send(exc.code, {
                "error": {"message": f"上游返回 {exc.code}: {detail}",
                          "type": "upstream_error"}})
            return
        except Exception as exc:                # noqa: BLE001
            handler._send(502, {"error": {"message": f"上游失败: {exc}"}})
            return


        # ③ 结算：把**上游返回的真实 usage** 记回账本。
        #    ⚠️ 这是网关那道闸门成立的前提——
        #    不结算 ⇒ 账本永远是 0 ⇒ 闸门形同虚设。
        self._settle(upstream, payload, raw)

    def _settle(self, upstream, payload: dict, raw: bytes) -> None:
        """把上游返回的**真实 usage** 记进账本。

        ⚠️ 这是网关那道闸门成立的前提——
        不结算 ⇒ 账本永远是 0 ⇒ 闸门形同虚设。
        """
        usage = _usage_of(raw)
        it = int(usage.get("prompt_tokens") or 0)
        ot = int(usage.get("completion_tokens") or 0)
        if it <= 0 and ot <= 0:
            return                          # 上游没报 usage ⇒ 没法按实际记账
        from ci.v3.budget import BudgetGateway
        gw = BudgetGateway(self.gw_budget_db)
        # ⚠️ 网关这道**不走 reserve→settle**：
        #   请求**已经打到上游**（钱已经花了），
        #   这时额度可能刚好触顶 ⇒ reserve 会抛 ⇒ 记不进去
        #   ⇒ 账本永远偏小 ⇒ 闸门形同虚设。
        # ⇒ 真实发生的消耗**无条件记进去**（`record_usage`），超了由 report 暴露。
        try:
            gw.record_usage(self.gw_day, input_tokens=it, output_tokens=ot,
                            provider=upstream.name,
                            model=str(payload.get("model") or ""),
                            pool=self.gw_pool, note="model-gateway")
        except Exception as exc:         # noqa: BLE001
            # ⚠️ 记账失败**不许**把用户的回答弄丢（上游已经付过钱了）。
            #    账本会因此少记这一笔——但那比"把回答弄丢"好。
            # ⚠️ 但**不能静默**：静默 = 账本永远是 0 = 闸门形同虚设
            #    （2026-12-12 实测踩过：写库失败被吞掉，
            #      账本一直是 0，而闸门看着"在工作"）。
            print(f"[model-gateway] 记账失败: {exc}", flush=True)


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
    """粗估输入 token（网关侧只用来判"够不够"，不是记账）。

    ⚠️ **记账用的是上游返回的真实 usage**，不是这个估算。
    这里估高了只是"更早触顶"，估低了也只是多放行一点——
    真正的闸门在结算后（真实 usage 计入账本）。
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


def serve(host: str, port: int, *, spec_path: str | Path,
          budget_db: str | Path, pool: str = "default",
          day_offset_hours: int = 8, port_file: str | Path | None = None) -> None:
    """跑网关进程（持有 provider 凭据的那一侧）。"""
    upstreams = load_upstreams(spec_path)
    if not upstreams:
        raise SystemExit("网关：没有可用的上游 provider")
    guard = _BudgetGuard(budget_db, pool=pool)
    server = _Server((host, port), _Handler, upstreams=upstreams, guard=guard,
                     budget_db=budget_db, pool=pool, day_offset_hours=day_offset_hours)
    bound = server.server_address[1]
    print(f"[model-gateway] listening on {host}:{bound} "
          f"providers={sorted(upstreams)}", flush=True)
    # ⚠️ 端口文件：让"起网关的脚本"能拿到实际端口（port=0 时由系统分配）。
    if port_file:
        Path(port_file).write_text(str(bound), encoding="utf-8")
    server.serve_forever()
    return bound
