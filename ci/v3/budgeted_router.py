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
        self.gateway.settle(res, input_tokens=prompt, output_tokens=completion_tokens,
                            model=str(model), note=f"fallbacks={max(0, len(records) - 1)}")
        return completion, records