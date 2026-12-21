"""本机只读数据/工具网关。

部署：本服务器，绑定 tailscale IP，仅汤圆可访问；Bearer token 鉴权。
原则：只读、无副作用、每次响应都带 as_of / data_through 元信息。
"""
from __future__ import annotations

import hmac
import json
import os
import sys
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ci.gateway import calendar as cal  # noqa: E402
from ci.gateway import capobs, decision, screen, tdx  # noqa: E402
from ci.gateway.cache import SCREEN_CACHE  # noqa: E402

BIND = os.environ.get("CI_GATEWAY_BIND", "100.94.254.42")
PORT = int(os.environ.get("CI_GATEWAY_PORT", "8770"))
TOKEN = os.environ.get("CI_GATEWAY_TOKEN", "")
MAX_CODES = 300


class Handler(BaseHTTPRequestHandler):
    server_version = "ci-gateway/0.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write(f"[{datetime.now().isoformat(timespec='seconds')}] {self.address_string()} "
                         f"{fmt % args}\n")

    # ---- auth ----
    def _authorized(self) -> bool:
        if not TOKEN:
            return True  # 未配置 token 时仅允许本机回环（见 _client_ok）
        supplied = self.headers.get("X-CI-Token") or ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:]
        return hmac.compare_digest(supplied, TOKEN)

    def does_GET(self):  # 防止误写
        return self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        parsed = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            body = self._route(parsed.path, q)
            self._send(200, body)
        except FileNotFoundError as exc:
            self._send(404, {"error": str(exc)})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"{type(exc).__name__}: {exc}",
                             "trace": traceback.format_exc()[-1200:]})

    def _route(self, path: str, q: dict) -> dict:
        if path == "/health":
            return {
                "ok": True,
                "service": "ci-data-gateway",
                "now": datetime.now().isoformat(timespec="seconds"),
                "market": tdx.dataset_freshness(),
                "capital_data_through": capobs.latest_available_through(),
                "capital_core_metric_dates": capobs.core_metric_dates(),
            }

        if path == "/market/freshness":
            return tdx.dataset_freshness()

        if path == "/market/breadth":
            # 官方口径复算（本地日线全样本）：上涨/下跌/涨停/跌停家数。
            # 日线在盘后约 18:00 落盘，因此该端点只对「已收盘且有日线」的日期有效。
            return tdx.breadth(q.get("date") or None)

        if path == "/market/bars":
            code = q.get("code")
            if not code:
                raise ValueError("code required")
            bars = tdx.read_bars(code, q.get("start"), q.get("end"),
                                 int(q["limit"]) if q.get("limit") else None)
            return {"code": code, "count": len(bars), "bars": bars,
                    "as_of": datetime.now().isoformat(timespec="seconds"),
                    "data_through": bars[-1]["date"] if bars else None,
                    "note": "通达信不复权日线"}

        if path == "/market/last":
            codes = [c.strip() for c in (q.get("codes") or "").split(",") if c.strip()]
            if not codes:
                raise ValueError("codes required")
            if len(codes) > MAX_CODES:
                raise ValueError(f"too many codes ({len(codes)} > {MAX_CODES}); 分批查询")
            out = {}
            missing = []
            for c in codes:
                bar = tdx.last_bar(c)
                if bar:
                    out[c] = bar
                else:
                    missing.append(c)
            dates = [b["date"] for b in out.values()]
            return {"quotes": out, "missing": missing, "count": len(out),
                    "data_through": max(dates) if dates else None,
                    "as_of": datetime.now().isoformat(timespec="seconds")}

        if path == "/market/universe":
            codes = tdx.list_codes(q.get("market"), q.get("kind", "stock"))
            return {"codes": codes, "count": len(codes),
                    "kind": q.get("kind", "stock"),
                    "source": "tdx vipdoc lday",
                    "as_of": datetime.now().isoformat(timespec="seconds")}

        if path == "/market/screen":
            def num(k, default):
                v = q.get(k)
                return float(v) if v not in (None, "") else default

            params = dict(
                min_amount_yi=num("min_amount_yi", 0.5),
                min_bars=int(num("min_bars", 250)),
                exclude_st=(q.get("exclude_st", "1") != "0"),
                min_price=num("min_price", 2.0),
                max_price=(num("max_price", 0) or None),
                require_monthly_bull=(q.get("require_monthly_bull") == "1"),
                sort_by=q.get("sort_by", "composite"),
                limit=int(num("limit", 60)),
                market=q.get("market") or None)
            # 同参数单飞 + 短 TTL 缓存（screen 是 CPU 密集，GIL 下并发会互相拖慢）
            key = (screen.data_stamp(), tuple(sorted(params.items())))
            return SCREEN_CACHE.get_or_compute(key, lambda: screen.screen(**params))

        if path == "/market/days":
            start = q.get("start") or "2000-01-01"
            end = q.get("end") or datetime.now().date().isoformat()
            try:
                days = cal.trading_days(start, end)
                src = "baostock"
            except Exception as exc:  # noqa: BLE001
                days = tdx.trading_days(start, end)
                src = f"tdx-fallback({exc})"
            return {"days": days, "count": len(days),
                    "data_through": days[-1] if days else None, "source": src}

        if path == "/market/is_trading_day":
            day = q.get("date") or datetime.now().date().isoformat()
            return {"date": day, "is_trading_day": cal.is_trading_day(day),
                    "source": "baostock"}

        if path == "/capital/coverage":
            return capobs.coverage()

        if path == "/capital/facts":
            rows = capobs.facts(metric=q.get("metric"), subject=q.get("subject"),
                                start=q.get("start"), end=q.get("end"),
                                as_of=q.get("as_of"),
                                limit=int(q.get("limit") or 2000))
            return {"rows": rows, "count": len(rows),
                    "as_of_filter": q.get("as_of"),
                    "pit_note": "按 available_at <= as_of 过滤；未给 as_of 时返回全部（可能含未来数据）"}

        if path == "/decision":
            code = q.get("code")
            if not code:
                raise ValueError("code required")
            return decision.decide(code, q.get("asof"),
                                   use_capital_context=q.get("context") == "1")

        if path == "/selector/selfcheck":
            return decision.selfcheck()

        raise ValueError(f"unknown path: {path}")

    def _send(self, status: int, payload: dict) -> None:
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)


def main() -> int:
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    sys.stderr.write(f"ci-data-gateway listening on {BIND}:{PORT} (auth={'on' if TOKEN else 'OFF'})\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())