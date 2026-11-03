"""本机数据网关客户端（部署在汤圆侧）。"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass


@dataclass
class GatewayClient:
    base_url: str
    token: str
    timeout_s: float = 30.0

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = self.base_url.rstrip("/") + path
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
        req = urllib.request.Request(url, headers={"X-CI-Token": self.token,
                                                  "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:600]
            raise RuntimeError(f"gateway {path} HTTP {exc.code}: {body}") from None
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"gateway {path} unreachable: {type(exc).__name__}: {exc}") from None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gateway {path} bad json: {raw[:300]}") from exc

    # ---- endpoints ----
    def health(self) -> dict:
        return self._get("/health")

    def freshness(self) -> dict:
        return self._get("/market/freshness")

    def bars(self, code: str, start: str | None = None, end: str | None = None,
             limit: int | None = None) -> dict:
        return self._get("/market/bars", {"code": code, "start": start, "end": end,
                                          "limit": limit})

    def quotes(self, codes: list[str]) -> dict:
        return self._get("/market/last", {"codes": ",".join(codes)})

    def universe(self, market: str | None = None, kind: str = "stock") -> dict:
        return self._get("/market/universe", {"market": market, "kind": kind})

    def screen(self, **params) -> dict:
        return self._get("/market/screen", params)

    def is_trading_day(self, day: str) -> dict:
        return self._get("/market/is_trading_day", {"date": day})

    def trading_days(self, start: str | None = None, end: str | None = None) -> dict:
        return self._get("/market/days", {"start": start, "end": end})

    def capital_coverage(self) -> dict:
        return self._get("/capital/coverage")

    def capital_facts(self, **params) -> dict:
        return self._get("/capital/facts", params)

    def decision(self, code: str, asof: str | None = None, context: bool = False) -> dict:
        return self._get("/decision", {"code": code, "asof": asof,
                                       "context": "1" if context else None})

    def selector_selfcheck(self) -> dict:
        return self._get("/selector/selfcheck")