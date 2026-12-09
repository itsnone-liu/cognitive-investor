"""V3 运行时：把 A（认知）、B（目标）与工具串成一次真实的"研究—判断—决策"。

刻意保持薄：不做自己的 agent 框架，只做三件事
1. **组装**：用 `WorkingSetBuilder` 把规则/账户/状态（永不截断）+ A 召回 + B 目标压成一次调用；
2. **循环**：模型请求工具 → 这里执行 → 结果回灌，最多 N 步，第 N 步强制收敛；
3. **回流**：结论写成 A 的 episode（经历层）+ 任务状态；需要时给 outbox 投一条待发消息。

影子模式（用户要求"不下真单"）：本模块**不包含任何下单工具**。交易执行属于受限账本服务，
由阶段令牌把关；runtime 拿不到令牌就拿不到 `/orders`。这是一条结构性保证，不靠提示词。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from ci.v3.cognition import CognitionStore, estimate_tokens
from ci.v3.checkpoint import Checkpoint, CheckpointStore
from ci.v3.decompose import decompose_goal
from ci.v3.goals import GoalError, GoalStore
from ci.v3.working_set import WorkingSetBuilder

LLM = Callable[[str], tuple[str, dict]]
Tool = Callable[..., Any]

MAX_STEPS = 6


@dataclass
class ToolSpec:
    name: str
    description: str
    params: dict[str, str]
    fn: Tool


@dataclass
class Turn:
    role: str
    content: str


@dataclass
class RunResult:
    task_id: str
    steps: int = 0
    tool_calls: list[dict] = field(default_factory=list)
    conclusion: str = ""
    outcome: str = "pending"      # concluded | nothing | blocked | step_limit | error
    blocked_on: str = ""          # 缺什么（数据/权限/资源），空=没缺
    ok: bool = False
    error: str = ""
    tokens: int = 0
    episode_id: str = ""

    def as_dict(self) -> dict:
        return {"task_id": self.task_id, "steps": self.steps,
                "tool_calls": self.tool_calls, "conclusion": self.conclusion,
                "outcome": self.outcome, "blocked_on": self.blocked_on,
                "ok": self.ok, "error": self.error,
                "tokens": self.tokens,
                "episode_id": self.episode_id}


SYSTEM = """你是「投资研究员 Alpha」。你在纯研究模式下工作：
- 你没有下单能力，也没有订单工具。你能做的是查数据、查自己的记忆、提出/修订研究目标、写出结论。
- 结论必须落到可检验的东西：你基于什么证据、成立的条件、什么会推翻它。
- 如果没有值得做的事，直接说"今天没有值得推进的"，这是合格结论。

工具调用格式（每步只能用一种，且必须只输出 JSON）：
{"tool": "工具名", "args": {...}, "why": "为什么需要它"}
收敛格式（不再需要工具时）：
{"conclusion": "...", "learned": "...", "open_question": "...", "evidence": ["..."],
 "blocked_on": "（可选）缺什么才能继续：具体到数据/权限/资源；没有就省略"}
"""


class Runtime:
    def __init__(self, *, cognition: CognitionStore, goals: GoalStore, llm: LLM,
                 tools: list[ToolSpec], project: str = "cognitive-investor",
                 recall_budget: int = 4000, goal_budget: int = 1500,
                 max_steps: int = MAX_STEPS, min_tool_calls: int = 0,
                 checkpoints: "CheckpointStore | None" = None,
                 transcript_max_chars: int = 24_000,
                 transcript_keep_steps: int = 4,
                 max_repeats: int = 3) -> None:
        self.cog = cognition
        self.goals = goals
        goals.ref_validator = lambda rid: cognition.node(rid) is not None
        # 2026-12-07 修 B05：认知引用还要验**状态**——candidate（候选）
        # 认知还没确立，拿它支撑目标等于建在沙上。
        goals.ref_status = lambda rid: (cognition.node(rid) or {}).get("status")
        self.llm = llm
        self.tools = {t.name: t for t in tools}
        self.project = project
        self.builder = WorkingSetBuilder(cognition, goals,
                                         recall_budget=recall_budget,
                                         goal_budget=goal_budget)
        self.max_steps = max_steps
        # 外置状态存储（会话外，不随上下文压缩丢失）。None = 不启用。
        self.checkpoints = checkpoints
        # transcript 有界：超过 max_chars 就把中段折叠成摘要（关键信息在 checkpoint 里）。
        self.transcript_max_chars = int(transcript_max_chars)
        self.transcript_keep_steps = max(1, int(transcript_keep_steps))
        # 最小证据要求：没真正查过东西就说"没有值得推进的"，先提醒一次再允许收敛。
        # 实测：不设这条，模型第一步就丢一句"无事可做"交差。默认 0（库语义），
        # 研究型入口（shadow/initiative）设 2。
        self.min_tool_calls = min_tool_calls
        # 2026-12-09 修死循环：重复调用**不占步数**（step -= 1），但如果模型
        # 一直重复同一个调用，`step` 永远回不到 steps ⇒ while 循环不退出 ⇒
        # 整个任务挂死（实测 tests/test_v3_runtime.py 整个文件跑不完）。
        #
        # 原来只防"原地打转"，没防"无限打转"。现在给重复次数设上限：
        # 超过 max_repeats 就**占一个步数**（不再 step -= 1），让循环自然收敛。
        self.max_repeats = max(0, int(max_repeats))
        # 结构性保证：下单类工具即使被误注册也不会执行
        self._forbidden = ("order_submit", "submit_order", "trade", "buy", "sell")

    def _save_checkpoint(self, checkpoint: "Checkpoint | None") -> None:
        """把外置状态落盘。写失败不许影响主流程（checkpoint 是增强不是前提）。"""
        if checkpoint is None or self.checkpoints is None:
            return
        try:
            self.checkpoints.save(checkpoint)
        except OSError:
            pass

    # ---------------- 目标 ----------------
    def _tool_catalog(self) -> str:
        lines = []
        for spec in self.tools.values():
            params = ", ".join(f"{k}: {v}" for k, v in (spec.params or {}).items()) or "无参数"
            lines.append(f"- {spec.name}({params})：{spec.description}")
        return "\n".join(lines) or "（无工具）"

    def decompose_goal(self, goal_id: str, *, situation: str = "",
                       fixed_state: str = "", persist: bool = True,
                       constraints: str = "", budget_tokens: int = 500_000,
                       known_blockers: list[str] | None = None) -> dict:
        """把一个目标分解成"当周可执行的步骤"，并落成 tasks。

        2026-12-07 补 B 体系缺的那一层。实测真实 goals.db：6 条目标 / 5 条任务
        几乎 1:1，任务的 objective 全是 `研究：<目标标题>——<期望状态>`
        ——**把目标重述一遍**，不是分解。

        与 `plan_goals` 的分工：
        - `plan_goals` 决定**该做哪个目标**（目标层）
        - `decompose_goal` 决定**这个目标该怎么做**（步骤层）
        """
        goal = self.goals.goal(goal_id)
        if not goal:
            return {"error": f"未知目标: {goal_id}"}
        # 已知卡点：从这个目标之前的任务里把"受阻"的原因捞出来，
        # 让分解不再重复撞同一个墙。
        blockers = list(known_blockers or [])
        for t in self.goals.tasks(goal_id=goal_id, limit=50):
            if t.get("status") in ("failed", "blocked"):
                note = str(t.get("checkpoint") or "")
                if note and note not in blockers:
                    blockers.append(note)
        result, task_ids = decompose_goal(
            self.goals, goal, llm=self.llm, situation=situation,
            fixed_state=fixed_state, available_tools=list(self.tools.keys()),
            known_blockers=blockers, constraints=constraints,
            budget_tokens=budget_tokens, persist=persist,
        )
        return {"goal_id": goal_id, **result.as_dict(), "task_ids": task_ids}

    def plan_goals(self, *, situation: str, max_new: int = 3,
                   fixed_state: str = "") -> dict:
        """让模型基于根目标 + 现有认知提出/修订目标；由 GoalStore 的三道门槛把关。"""
        active = [g for g in self.goals.goals(status="active")]
        existing = "\n".join(f"- [{g['id']}] {g['title']}｜退条件：{g['falsifier_or_retire'][:60]}"
                             for g in active) or "（无）"
        recall = self.cog.recall(situation, budget_tokens=1500, project=self.project)
        mem = "\n".join(f"- {i['id']}｜{i['text'][:120]}" for i in recall["items"]
                        if i["kind"] == "node") or "（无）"
        prompt = (
            f"{SYSTEM}\n\n## 根目标\n{json.dumps(self.goals.root(), ensure_ascii=False)}\n\n"
            f"## 当前激活目标\n{existing}\n\n"
            f"## 可引用的认知（cognition_refs 只能从这里取 id）\n{mem}\n\n"
            f"## 当前情境\n{situation}\n{fixed_state}\n\n"
            f"请最多提出 {max_new} 个新目标（或修订/退役已有的），只输出 JSON：\n"
            '{"propose": [{"title": "...", "desired_state": "...", '
            '"why_contributes": "到根目标的贡献路径", "cognition_refs": ["nd_..."], '
            '"falsifier_or_retire": "...", "priority_rationale": "..."}], '
            '"retire": [{"id": "gl_...", "reason": "..."}], '
            '"nothing_to_do": false, "why": "..."}')
        text, usage = self.llm(prompt)
        data = _json(text) or {}
        created, retired, rejected = [], [], []
        for item in (data.get("propose") or [])[:max_new]:
            try:
                gid = self.goals.propose(
                    title=str(item.get("title") or "")[:80],
                    desired_state=str(item.get("desired_state") or ""),
                    why_contributes=str(item.get("why_contributes") or ""),
                    cognition_refs=[r for r in (item.get("cognition_refs") or []) if r],
                    falsifier_or_retire=str(item.get("falsifier_or_retire") or ""),
                    priority_rationale=str(item.get("priority_rationale") or ""),
                    activate=True)
                created.append(gid)
            except GoalError as exc:
                rejected.append({"item": item.get("title"), "why": str(exc)})
        for item in (data.get("retire") or []):
            gid = item.get("id")
            if gid and self.goals.goal(gid):
                self.goals.retire(gid, reason=str(item.get("reason") or "模型提议退役"))
                retired.append(gid)
        return {"created": created, "retired": retired, "rejected": rejected,
                "nothing_to_do": bool(data.get("nothing_to_do")),
                "why": data.get("why", ""),
                "tokens": int((usage or {}).get("total_tokens", 0) or 0)}

    # ---------------- 任务 ----------------
    def run_task(self, task_id: str, *, situation: str = "",
                 fixed_state: str = "", max_steps: int | None = None) -> RunResult:
        task = next((t for t in self.goals.tasks(limit=200) if t["id"] == task_id), None)
        if not task:
            return RunResult(task_id=task_id, error="任务不存在")
        res = RunResult(task_id=task_id)
        self.goals.set_task_status(task_id, "running")
        ws = self.builder.build(situation=situation or task["objective"],
                                project=self.project, fixed_state=fixed_state)
        catalog = self._tool_catalog()

        # 2026-12-07：加载外置 checkpoint（会话外，不随上下文压缩丢失）。
        # 实测 5 次自主研究的 summary 全是"今天没有值得推进的"，但 payload 的
        # learned 字段写满详实诊断——长任务的诊断在摘要层被丢掉了。
        cp = None
        if self.checkpoints is not None:
            cp = self.checkpoints.load(task_id)
            if cp is None:
                cp = Checkpoint(task_id=task_id, objective=str(task.get("objective") or ""),
                                goal_id=str(task.get("goal_id") or ""))
            cp.objective = cp.objective or str(task.get("objective") or "")
            cp.goal_id = cp.goal_id or str(task.get("goal_id") or "")
            cp.token_estimate = estimate_tokens(task.get("objective") or "")

        progress_block = ""
        if cp is not None:
            body = cp.as_prompt(max_chars=900)
            if body:
                progress_block = f"\n\n# 上轮进度（外置状态，不在上下文里，别重新摸索）\n{body}"
            if cp.excluded:
                # 已排除的路径直接告诉模型——省掉重复撞同一个墙
                progress_block += ("\n\n**这些已经试过并确认走不通，不要再试**："
                                   + "；".join(cp.excluded[-4:]))

        transcript = [f"{SYSTEM}", f"# 可用工具（参数名必须精确一致）\n{catalog}",
                      f"# 工作集\n{ws.text}",
                      f"# 当前任务\n{task['objective']}\n约束：{task.get('constraints') or '无'}"
                      + progress_block]
        steps = max_steps or self.max_steps
        seen_calls: dict[str, str] = {}          # (tool+args) → 首次返回摘要，防原地打转
        repeat_counts: dict[str, int] = {}       # (tool+args) → 已重复次数
        step = 0

        def _compact_transcript() -> None:
            """把 transcript 收口到有界大小（保留头尾，中间压成摘要）。

            2026-12-07：transcript 原来是**纯 append**（工具结果全堆在里面），
            长任务里前几步的结果全在上下文里，越跑越贵。
            现在超阈值时：保留前 4 段（系统提示/工具目录/工作集/**当前任务**——
            这些不能丢）和最近 N 段，中间压成一段摘要。

            **被压掉的内容不丢**——关键信息已经进了外置 checkpoint
            （confirmed_facts / excluded / steps_done），那才是续跑依据。
            """
            limit = self.transcript_max_chars
            total = sum(len(t) for t in transcript)
            if total <= limit or len(transcript) <= 6:
                return
            head = transcript[:4]          # SYSTEM / 工具目录 / 工作集 / 当前任务
            tail = transcript[-self.transcript_keep_steps:]
            dropped = len(transcript) - len(head) - len(tail)
            summary = (f"# 中间 {dropped} 步已折叠（工具结果太长）。"
                       f"关键结论与已排除路径在『上轮进度』里，"
                       f"需要细节请重新调用工具（不要凭记忆断言）。")
            transcript[:] = head + [summary] + tail

        # 双重保险：steps 是"有效步数"上限，但重复调用会 step -= 1 不占步数，
        # 所以再加一个**绝对迭代次数**上限，保证循环一定终止。
        max_iters = steps * (self.max_repeats + 2) + 8
        iters = 0
        while step < steps:                      # 重复调用被拦下时不消耗步数
            iters += 1
            if iters > max_iters:
                res.error = (f"迭代次数超过上限（{max_iters}）——模型反复要求同一动作，"
                             f"未能在步数内收敛")
                res.outcome = "error"
                break
            step += 1
            res.steps = step
            last = step == steps
            hint = ("\n\n**这是最后一步，必须收敛**：只输出 conclusion。"
                    if last else "")
            prompt = "\n\n".join(transcript) + hint
            try:
                text, usage = self.llm(prompt)
            except Exception as exc:                      # noqa: BLE001
                res.error = f"{type(exc).__name__}: {exc}"
                res.outcome = "error"
                break
            res.tokens += int((usage or {}).get("total_tokens", 0) or 0)
            data = _json(text)
            if data is None:
                transcript.append(f"# 第{step}步\n（输出无法解析为 JSON，重试）")
                continue
            if "conclusion" in data:
                real_calls = [c for c in res.tool_calls if not c.get("repeat")
                              and not c.get("blocked")]
                if len(real_calls) < self.min_tool_calls and not last:
                    transcript.append(
                        f"# 第{step}步\n**证据不足**：你只调用了 {len(real_calls)} 次工具，"
                        f"要求至少 {self.min_tool_calls} 次（数据 + 记忆各一次最好）。"
                        f"先取证据再下结论；若确实无需证据，明确说明理由。")
                    continue
                res.conclusion = str(data.get("conclusion") or "")
                tool_errors = [c for c in res.tool_calls if c.get("error")]
                # "没有值得推进的"是合法结论，但它不是一次研究产出——分开记，
                # 否则评估里"放弃"会被算成"成功"（方案 §16.2 明确反对这种口径）。
                blocked = str(data.get("blocked_on") or "").strip()
                if blocked:
                    # 缺数据/权限不是"无事可做"：要标 blocked 并让上层去申请资源，
                    # 否则模型会把"我拿不到数据"说成"今天没什么可做"，两种状态混成一个。
                    res.blocked_on = blocked
                    res.outcome = "blocked"
                    res.ok = False
                elif _is_nothing(res.conclusion):
                    res.outcome = "nothing"
                    res.ok = False
                else:
                    res.outcome = "concluded" if not tool_errors else "error"
                    res.ok = res.outcome == "concluded"
                if tool_errors and not res.error and res.outcome != "blocked":
                    res.error = f"工具调用失败 {len(tool_errors)} 次：{tool_errors[0].get('error','')[:160]}"
                evidence = [str(x) for x in (data.get("evidence") or []) if x]
                res.episode_id = self.cog.add_episode(
                    source="v3_runtime", kind="research",
                    summary=f"[研究 {task['objective'][:40]}] {res.conclusion[:400]}",
                    project=self.project,
                    payload={"task_id": task_id, "goal_id": task.get("goal_id"),
                             "learned": data.get("learned", ""),
                             "open_question": data.get("open_question", ""),
                             "evidence": evidence,
                             "tool_calls": res.tool_calls},
                    tags=[self.project, "research"])
                # 记录"这条研究是带着哪些认知做出来的"——自证链条判定的前提。
                # 没有这张表，learn 层无法分辨"这条候选是自己证明自己"。
                self.cog.record_episode_inputs(res.episode_id, ws.injected_nodes)
                self.builder.mark_used(ws, used_by=f"task:{task_id}",
                                       outcome="concluded" if res.ok else "failed")
                # 结论落进外置状态：下一轮续跑时"已确认的事实"仍在。
                if cp is not None:
                    learned = str(data.get("learned") or "").strip()
                    if learned:
                        cp.confirm(learned[:400], source=res.episode_id or "")
                    open_q = str(data.get("open_question") or "").strip()
                    if open_q:
                        cp.ask(open_q[:200])
                    if blocked:
                        cp.blocked_on = blocked[:300]
                    self._save_checkpoint(cp)
                break
            name = str(data.get("tool") or "")
            if name in self._forbidden:
                transcript.append(f"# 第{step}步\n工具 `{name}` 不可用：研究模式没有下单权限。")
                res.tool_calls.append({"tool": name, "blocked": True})
                continue
            call_key = f"{name}:{json.dumps(data.get('args') or {}, sort_keys=True, ensure_ascii=False)}"
            if call_key in seen_calls:
                repeats = repeat_counts.get(call_key, 0) + 1
                repeat_counts[call_key] = repeats
                transcript.append(
                    f"# 第{step}步\n**你刚刚已经用相同参数调用过 {name}**，结果就在上面的上下文里。"
                    f"不要重复调用：要么换参数/换工具，要么现在收敛。")
                res.tool_calls.append({"tool": name, "args": data.get("args") or {},
                                       "repeat": True})
                # 前几次重复不占步数（给模型机会改参数），
                # 但超过上限就必须占步数——否则模型一直重复 ⇒ step 永不增长 ⇒ 死循环。
                if repeats <= self.max_repeats:
                    step -= 1                    # 不占步数，但仍留痕
                continue
            spec = self.tools.get(name)
            if not spec:
                transcript.append(f"# 第{step}步\n未知工具 `{name}`；可用：{list(self.tools)}")
                continue
            try:
                out = spec.fn(**(data.get("args") or {}))
            except Exception as exc:                      # noqa: BLE001
                out = {"error": f"{type(exc).__name__}: {exc}"}
            payload = json.dumps(out, ensure_ascii=False, default=str)
            seen_calls[call_key] = payload[:200]
            entry = {"tool": name, "args": data.get("args") or {},
                     "why": data.get("why", ""), "bytes": len(payload)}
            if isinstance(out, dict) and out.get("error"):
                entry["error"] = str(out["error"])[:200]
            res.tool_calls.append(entry)
            if estimate_tokens(payload) > 3000:            # 工具结果进上下文前先收口
                payload = payload[:6000] + "…（已截断，需要细节请改参数重查）"
            transcript.append(f"# 第{step}步\n调用 {name} →\n{payload}")
            _compact_transcript()
            # 外置状态：工具失败 = 这条路走不通，记进 excluded 下轮不再试；
            # 成功则记入已完成步骤。这是省 token 的关键（实测 5 次研究里
            # 4 次撞同一个墙："market_bars 只返回日线"）。
            if cp is not None:
                if entry.get("error"):
                    cp.exclude(f"{name}({json.dumps(entry.get('args') or {}, ensure_ascii=False)[:60]}) "
                               f"→ {entry['error'][:80]}")
                else:
                    cp.note_done(f"{name} 成功")
                    cp.token_estimate = estimate_tokens("\n".join(transcript))
                self._save_checkpoint(cp)
        if res.outcome == "pending":
            res.outcome = "step_limit" if res.steps >= steps else "error"
        self.goals.set_task_status(task_id, "done" if res.ok else "failed",
                                   note=res.conclusion[:200] or res.error[:200])
        return res


_NOTHING_PAT = ("没有值得推进", "无事可做", "无需推进", "nothing to do", "没有可推进")


def _is_nothing(conclusion: str) -> bool:
    c = (conclusion or "").strip().lower()
    return any(p in c for p in _NOTHING_PAT) and len(c) < 120


def _json(text: str) -> dict | None:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t.split("\n", 1)[1] if "\n" in t else t
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except json.JSONDecodeError:
                return None
        return None