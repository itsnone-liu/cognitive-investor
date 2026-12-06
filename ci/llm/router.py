"""模型路由：分层 fallback + 熔断 + 全量审计。

原则（写进实验记录）：
- 切层是为可用性，不是为挑答案。任何一次切层都必须留痕。
- 同层重试与切层是两件事，日志里分开记。
- 全部层都失败时，显式失败，绝不返回编造内容。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ci.config import ModelTarget, RouterConfig
from ci.llm import client as llm_client
from ci.llm.client import Completion, LLMError


@dataclass
class TargetState:
    consecutive_failures: int = 0
    opened_until: float = 0.0
    last_error: str = ""


@dataclass
class CallRecord:
    ts: str
    task_id: str
    step: str
    target: str
    model: str
    attempt: int
    tier: int
    ok: bool
    latency_s: float
    prompt_tokens: int
    completion_tokens: int
    error_kind: str = ""
    error_msg: str = ""
    fallback_reason: str = ""
    finish_reason: str = ""


class AuditLog:
    """追加写 JSONL；按天分文件，便于事后按实验段切分。"""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def write(self, rec: CallRecord) -> None:
        day = rec.ts[:10]
        path = self.root / f"llm-{day}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec.__dict__, ensure_ascii=False) + "\n")

    def daily_usage(self, day: str | None = None) -> dict:
        # 2026-12-07 修：文件是按 CallRecord.ts（本地 +08:00）的日期写的，
        # 这里原先用 UTC 日期取 → 每天 00:00–08:00（本地）窗口读不到当天文件，
        # 用量恒为 0。预算归属按 Asia/Shanghai 自然日（02-runtime-contract §4）。
        day = day or datetime.now().strftime("%Y-%m-%d")
        path = self.root / f"llm-{day}.jsonl"
        out = {"calls": 0, "ok": 0, "failed": 0, "prompt_tokens": 0,
               "completion_tokens": 0, "fallbacks": 0, "by_target": {}}
        if not path.exists():
            return out
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                out["calls"] += 1
                out["prompt_tokens"] += rec.get("prompt_tokens", 0)
                out["completion_tokens"] += rec.get("completion_tokens", 0)
                if rec.get("ok"):
                    out["ok"] += 1
                else:
                    out["failed"] += 1
                if rec.get("fallback_reason"):
                    out["fallbacks"] += 1
                bt = out["by_target"].setdefault(rec.get("target", "?"),
                                                 {"calls": 0, "ok": 0, "failed": 0})
                bt["calls"] += 1
                bt["ok" if rec.get("ok") else "failed"] += 1
        return out


class ModelRouter:
    def __init__(self, cfg: RouterConfig, audit_dir: Path):
        self.cfg = cfg
        self.audit = AuditLog(audit_dir)
        self.state: dict[str, TargetState] = {t.name: TargetState() for t in cfg.targets}
        self._calls_this_task = 0

    # ---- 对外主接口 ----
    def complete(self, messages: list[dict], tools: list[dict] | None = None, *,
                 task_id: str = "-", step: str = "chat",
                 max_tokens: int | None = None, temperature: float | None = None,
                 response_format: dict | None = None,
                 allow_fallback: bool = True) -> tuple[Completion, list[CallRecord]]:
        """按层尝试，返回成功结果与本次全部调用记录。"""
        if not self.cfg.targets:
            raise LLMError("unknown", "no model targets configured")

        self._calls_this_task += 1
        if self._calls_this_task > self.cfg.max_total_calls_per_task:
            raise RuntimeError(f"task exceeded max total model calls ({self.cfg.max_total_calls_per_task})")

        records: list[CallRecord] = []
        fallback_reason = ""
        now = time.time()
        targets = self.cfg.targets if allow_fallback else self.cfg.targets[:1]

        for tier_idx, target in enumerate(targets):
            st = self.state[target.name]
            if st.opened_until > now:
                fallback_reason = fallback_reason or f"{target.name} circuit open"
                continue

            for attempt in range(1, self.cfg.max_attempts_per_target + 1):
                try:
                    comp = llm_client.call(
                        target, messages, tools,
                        max_tokens=max_tokens, temperature=temperature,
                        response_format=response_format,
                    )
                    st.consecutive_failures = 0
                    rec = CallRecord(
                        ts=_now_iso(), task_id=task_id, step=step, target=target.name,
                        model=target.model, attempt=attempt, tier=tier_idx, ok=True,
                        latency_s=round(comp.latency_s, 3),
                        prompt_tokens=comp.prompt_tokens,
                        completion_tokens=comp.completion_tokens,
                        finish_reason=comp.finish_reason,
                        fallback_reason=fallback_reason,
                    )
                    records.append(rec)
                    self.audit.write(rec)
                    return comp, records
                except LLMError as exc:
                    rec = CallRecord(
                        ts=_now_iso(), task_id=task_id, step=step, target=target.name,
                        model=target.model, attempt=attempt, tier=tier_idx, ok=False,
                        latency_s=0.0, prompt_tokens=0, completion_tokens=0,
                        error_kind=exc.kind, error_msg=str(exc)[:500],
                        fallback_reason=fallback_reason,
                    )
                    records.append(rec)
                    self.audit.write(rec)

                    st.consecutive_failures += 1
                    st.last_error = str(exc)[:200]
                    if st.consecutive_failures >= self.cfg.circuit_fail_threshold:
                        st.opened_until = time.time() + self.cfg.circuit_cooldown_s

                    if exc.kind == "bad_request":
                        # 参数/上下文错误默认是我方问题，切层只会掩盖 bug
                        if _looks_model_capability(exc.provider_body):
                            fallback_reason = fallback_reason or f"{target.name}: capability"
                            break
                        raise

                    if exc.kind in ("auth", "quota"):
                        fallback_reason = fallback_reason or f"{target.name}: {exc.kind}"
                        break  # 不在同一层浪费时间

                    if exc.kind == "rate_limit":
                        wait = exc.retry_after if exc.retry_after is not None else self.cfg.backoff_base_s * attempt
                        if wait <= self.cfg.rate_limit_wait_s and attempt < self.cfg.max_attempts_per_target:
                            time.sleep(min(wait, self.cfg.rate_limit_wait_s))
                            continue
                        fallback_reason = fallback_reason or f"{target.name}: rate_limit"
                        break

                    if exc.retryable and attempt < self.cfg.max_attempts_per_target:
                        time.sleep(self.cfg.backoff_base_s ** attempt)
                        continue

                    fallback_reason = fallback_reason or f"{target.name}: {exc.kind}"
                    break

        raise LLMError(
            "all_targets_failed",
            "所有模型层均不可用；拒绝返回编造内容。已尝试: " + "; ".join(
                r.target + ":" + (r.error_kind or "ok") for r in records),
            retryable=False,
        )

    def health(self) -> dict:
        now = time.time()
        return {
            t.name: {
                "model": t.model,
                "circuit_open": self.state[t.name].opened_until > now,
                "reopens_in_s": max(0, round(self.state[t.name].opened_until - now)),
                "consecutive_failures": self.state[t.name].consecutive_failures,
                "last_error": self.state[t.name].last_error,
            }
            for t in self.cfg.targets
        }


def _looks_model_capability(body: str) -> bool:
    low = (body or "").lower()
    keys = ("not support", "unsupported", "does not support", "tool_choice",
            "function calling", "tools is not", "invalid model", "model not found",
            "model_not_found", "does not exist", "no permission", "not authorized",
            "not available", "invalid_api_key", "unknown model")
    return any(k in low for k in keys)


def _now_iso() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")