"""把 ModelRouter 接到预算网关：让"单一出口"对现有 CI 调用链也成立。

为什么需要 adapter 而不是改 router：
- `ModelRouter.complete()` 内部会做 fallback（一次调用可能变成 3 次 provider 请求），
  返回 `list[CallRecord]`；如果在 router 里记账，就会在"预留→fallback→结算"之间
  产生多次口径不一致。这里统一成：**一次逻辑调用 = 一次预留 = 结算时按 router
  自己记录的全部 CallRecord 求和**。fallback 因此自然计入。

用法：
    gw = BudgetGateway(path); gw.set_limit(day, 50_000_000); gw.set_limit(day, 1_000_000, pool="trade")
    router_b = BudgetedRouter(gw, router)
    completion, records = router_b.complete(day, messages, est_input=..., max_output=...)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ci.llm.router import Completion, ModelRouter
from ci.v3.budget import BudgetGateway, BudgetExceeded, Reservation


@dataclass
class BudgetedRouter:
    gateway: BudgetGateway
    router: ModelRouter
    pool: str = "default"

    def complete(self, day: str, messages: list[dict], tools: list[dict] | None = None, *,
                 est_input: int, max_output: int = 4096, task_id: str = "-",
                 step: str = "chat", meta: dict[str, Any] | None = None,
                 **kwargs: Any) -> tuple[Completion, list]:
        """先预留再调用；结算按全部 CallRecord 求和（含 fallback 的每一次）。"""
        res: Reservation = self.gateway.reserve(
            day, est_input, max_output, pool=self.pool,
            meta={"task_id": task_id, "step": step, **(meta or {})})
        try:
            completion, records = self.router.complete(
                messages, tools, task_id=task_id, step=step,
                max_tokens=max_output, **kwargs)
        except BudgetExceeded:
            self.gateway.void(res, "budget exceeded before dispatch")
            raise
        except Exception:
            # 失败也记账：否则重试会漏账（H04）
            self.gateway.settle(res, input_tokens=None, output_tokens=None, cost_basis="error")
            raise

        prompt = sum(int(getattr(r, "prompt_tokens", 0) or 0) for r in records)
        completion_tokens = sum(int(getattr(r, "completion_tokens", 0) or 0) for r in records)
        model = getattr(completion, "model", "") or (getattr(records[-1], "target", "") if records else "")
        note = f"fallbacks={max(0, len(records) - 1)}"
        # 逐次判定 usage 是否缺失（2026-12-07 修 §6 审计项）：
        # 旧实现把每层 usage 求和后按 settled 记账——fallback 中超时/网络失败的那层
        # 供应商没给 usage，它的真实消耗被当成 0 抹掉了。这与 budget.py 的
        # "宁可高估，不许漏记"直接矛盾。现在有缺失就走 settle_partial，
        # 标 unknown 并按保守上界计入。
        missing = sum(1 for r in records if _usage_missing(r))
        if missing:
            self.gateway.settle_partial(
                res, known_input=prompt, known_output=completion_tokens,
                unknown_count=missing, model=str(model),
                note=note + f"；{missing} 次调用 usage 缺失")
        else:
            self.gateway.settle(res, input_tokens=prompt, output_tokens=completion_tokens,
                                model=str(model), note=note)
        return completion, records


def _usage_missing(rec: Any) -> bool:
    """这一层调用有没有拿到 usage。

    router 记录失败层时 prompt_tokens/completion_tokens 都是 0，且 `ok=False`。
    成功但供应商没返回 usage 时也是 0/0。所以判据是"失败 或 token 全 0"。
    """
    ok = bool(getattr(rec, "ok", True))
    p = int(getattr(rec, "prompt_tokens", 0) or 0)
    c = int(getattr(rec, "completion_tokens", 0) or 0)
    if not ok:
        return True
    return p <= 0 and c <= 0