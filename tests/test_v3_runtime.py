"""运行时测试：工具循环、强制收敛、禁止下单、目标门槛、结论回流成经历。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goals import GoalStore
from ci.v3.runtime import Runtime, ToolSpec

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def env(tmp_path: Path):
    cog = CognitionStore(tmp_path / "a.db")
    cog.add_node(kind="observation", title="承接倒挂", claim="权重与创业板承接可背离",
                 boundary="同日内比较", counterexamples="若两者同向则推翻")
    goals = GoalStore(tmp_path / "b.db", root_goal=ROOT)
    return cog, goals


def _tool_calls(*payloads):
    """按顺序返回预置的模型输出，模拟工具调用后收敛。"""
    box = list(payloads)

    def llm(prompt: str):
        out = box.pop(0) if box else {"conclusion": "（兜底收敛）"}
        return json.dumps(out, ensure_ascii=False), {"total_tokens": 100}
    return llm


def test_tool_loop_then_conclude(env) -> None:
    cog, goals = env
    seen = {}

    def fake_market(**kw):
        seen.update(kw)
        return {"bars": [{"date": "2026-12-04", "close": 4.13}]}

    rt = Runtime(cognition=cog, goals=goals,
                 llm=_tool_calls({"tool": "market_bars", "args": {"code": "510300"},
                                  "why": "看承接"},
                                 {"conclusion": "12/04 承接不足，维持空仓",
                                  "evidence": ["bars 4.13"], "learned": "承接与量价需同看",
                                  "open_question": "背离能否作卖出条件？"}),
                 tools=[ToolSpec("market_bars", "取日线", {"code": "str"}, fake_market)])
    tid = goals.add_task(objective="检查 510300 承接", budget_tokens=100000)
    res = rt.run_task(tid)
    assert res.ok and res.steps == 2
    assert seen == {"code": "510300"}
    assert res.tool_calls and res.tool_calls[0]["tool"] == "market_bars"
    assert "维持空仓" in res.conclusion
    # 结论回流成经历
    eps = cog.episodes(kind="research")
    assert len(eps) == 1 and "维持空仓" in eps[0]["summary"]
    assert goals.tasks(status="done")[0]["id"] == tid


def test_order_tools_blocked_structurally(env) -> None:
    cog, goals = env
    def should_not_run(**kw):        # 若被执行就是漏洞
        raise AssertionError("下单工具不该被执行")
    rt = Runtime(cognition=cog, goals=goals,
                 llm=_tool_calls({"tool": "order_submit", "args": {"code": "510300"}},
                                 {"conclusion": "不做"}),
                 tools=[ToolSpec("order_submit", "下单", {}, should_not_run)])
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    assert res.ok
    assert res.tool_calls[0].get("blocked") is True


def test_forced_convergence_on_last_step(env) -> None:
    cog, goals = env
    prompts: list[str] = []

    def llm(prompt: str):
        prompts.append(prompt)
        return json.dumps({"tool": "noop", "args": {}}), {"total_tokens": 10}

    rt = Runtime(cognition=cog, goals=goals, llm=llm,
                 tools=[ToolSpec("noop", "空操作", {}, lambda **k: {})], max_steps=3)
    tid = goals.add_task(objective="永远不收敛")
    res = rt.run_task(tid)
    assert res.steps == 3 and not res.ok          # 到步数上限仍未收敛 → 失败但不是崩溃
    assert "必须收敛" in prompts[-1]
    assert goals.tasks(status="failed")[0]["id"] == tid


def test_task_not_found(env) -> None:
    cog, goals = env
    rt = Runtime(cognition=cog, goals=goals, llm=lambda p: ("{}", {}), tools=[])
    assert rt.run_task("tk_missing").error == "任务不存在"


def test_plan_goals_enforces_gates(env) -> None:
    cog, goals = env
    nd = cog.nodes()[0]["id"]
    rt = Runtime(cognition=cog, goals=goals, tools=[],
                 llm=_tool_calls({"propose": [
                     {"title": "识别卖压代理", "desired_state": "能提前识别",
                      "why_contributes": "卖压识别→减少回撤→提高净收益",
                      "cognition_refs": [nd], "falsifier_or_retire": "三季无增量"},
                     {"title": "无依据说明的目标", "desired_state": "x",
                      "why_contributes": "y", "cognition_refs": [],
                      "falsifier_or_retire": "z"},
                 ]}))
    out = rt.plan_goals(situation="承接不足")
    assert len(out["created"]) == 1
    # 2026-12-11 审阅后：目标不一定非要引用已有认知，但必须说明依据。
    assert out["rejected"] and "evidence_note" in out["rejected"][0]["why"]
    assert goals.goal(out["created"][0])["status"] == "active"


def test_plan_goals_can_retire(env) -> None:
    cog, goals = env
    gid = goals.propose(title="旧目标", desired_state="x", why_contributes="y",
                        cognition_refs=["nd_1"], falsifier_or_retire="z", activate=True)
    rt = Runtime(cognition=cog, goals=goals, tools=[],
                 llm=_tool_calls({"retire": [{"id": gid, "reason": "被新证据否定"}],
                                  "nothing_to_do": False}))
    out = rt.plan_goals(situation="x")
    assert out["retired"] == [gid]
    assert goals.goal(gid)["status"] == "retired"


def test_nothing_to_do_is_reported(env) -> None:
    cog, goals = env
    rt = Runtime(cognition=cog, goals=goals, tools=[],
                 llm=_tool_calls({"propose": [], "nothing_to_do": True,
                                  "why": "现有目标都在等数据"}))
    out = rt.plan_goals(situation="等待财报")
    assert out["nothing_to_do"] is True and out["created"] == []


def test_unparsable_tool_output_retries(env) -> None:
    cog, goals = env
    seq = ["这不是 JSON", json.dumps({"conclusion": "收敛了"}, ensure_ascii=False)]

    def llm(prompt: str):
        return seq.pop(0), {"total_tokens": 5}

    rt = Runtime(cognition=cog, goals=goals, llm=llm, tools=[], max_steps=3)
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    assert res.ok and res.steps == 2

def test_nothing_to_do_is_not_success(env) -> None:
    """'今天没有值得推进的'是合法结论，但不是研究产出——必须与"得出结论"分开记。"""
    cog, goals = env
    rt = Runtime(cognition=cog, goals=goals, tools=[],
                 llm=_tool_calls({"conclusion": "今天没有值得推进的"}))
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    assert res.outcome == "nothing" and res.ok is False
    assert goals.tasks(status="failed")[0]["id"] == tid


def test_tool_error_prevents_success(env) -> None:
    cog, goals = env
    def broken(**kw):
        raise TypeError("market_bars() got an unexpected keyword argument 'symbol'")
    rt = Runtime(cognition=cog, goals=goals,
                 llm=_tool_calls({"tool": "market_bars", "args": {"symbol": "510300"}},
                                 {"conclusion": "12/04 承接不足"}),
                 tools=[ToolSpec("market_bars", "取日线", {"code": "str"}, broken)])
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    assert res.outcome == "error" and res.ok is False
    assert "TypeError" in res.error
    assert res.tool_calls[0]["error"]


def test_step_limit_recorded(env) -> None:
    cog, goals = env
    rt = Runtime(cognition=cog, goals=goals,
                 llm=lambda p: (json.dumps({"tool": "noop", "args": {}}), {"total_tokens": 1}),
                 tools=[ToolSpec("noop", "空", {}, lambda **k: {})], max_steps=2)
    tid = goals.add_task(objective="永不收敛")
    assert rt.run_task(tid).outcome == "step_limit"


def test_hallucinated_cognition_ref_rejected(env) -> None:
    """目标引用不存在的认知 id（幻觉）必须被拒。"""
    cog, goals = env
    rt = Runtime(cognition=cog, goals=goals, tools=[],
                 llm=_tool_calls({"propose": [{
                     "title": "编造引用", "desired_state": "x", "why_contributes": "y",
                     "cognition_refs": ["nd_deadbeef00"], "falsifier_or_retire": "z"}]}))
    out = rt.plan_goals(situation="x")
    assert out["created"] == [] and out["rejected"]
    assert "不存在的认知" in out["rejected"][0]["why"]


def test_repeated_identical_call_is_not_reexecuted(env) -> None:
    """同一工具同一参数重复调用不再执行，只提示——否则模型会原地打转耗步数。"""
    cog, goals = env
    calls = []

    def counter(**kw):
        calls.append(kw)
        return {"n": len(calls)}

    seq = [json.dumps({"tool": "counter", "args": {"x": 1}}),
           json.dumps({"tool": "counter", "args": {"x": 1}}),
           json.dumps({"conclusion": "看过了，结论如下"})]

    def llm(prompt: str):
        return seq.pop(0), {"total_tokens": 5}

    rt = Runtime(cognition=cog, goals=goals, llm=llm, max_steps=4,
                 tools=[ToolSpec("counter", "计数", {"x": "int"}, counter)])
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    assert len(calls) == 1                       # 只真正执行一次
    assert res.tool_calls[1].get("repeat") is True
    assert res.ok and res.outcome == "concluded"


def test_model_repeating_same_call_forever_terminates(env) -> None:
    """模型一直重复同一个调用时，任务必须终止——不能死循环。

    回归测试（2026-12-09）：重复调用原本不占步数（step -= 1），
    模型若永远重复同一个调用，`step` 永不增长 ⇒ while 循环不退出 ⇒
    整个任务挂死（当时把 tests/test_v3_runtime.py 整个文件跑挂）。
    """
    cog, goals = env

    def llm(prompt: str):
        # 永远返回同一个调用，从不收敛
        return json.dumps({"tool": "noop", "args": {}}), {"total_tokens": 5}

    rt = Runtime(cognition=cog, goals=goals, llm=llm, max_steps=3,
                 tools=[ToolSpec("noop", "空操作", {}, lambda **k: {})])
    tid = goals.add_task(objective="永不收敛")
    res = rt.run_task(tid)
    assert not res.ok
    assert res.steps >= 3                          # 步数确实走到了上限
    assert res.outcome in ("step_limit", "error")  # 而不是无限跑


def test_repeat_budget_is_bounded(env) -> None:
    """重复调用的次数有上限——不会无限留痕。"""
    cog, goals = env

    def llm(prompt: str):
        return json.dumps({"tool": "noop", "args": {}}), {"total_tokens": 5}

    rt = Runtime(cognition=cog, goals=goals, llm=llm, max_steps=5, max_repeats=2,
                 tools=[ToolSpec("noop", "空操作", {}, lambda **k: {})])
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    repeats = [c for c in res.tool_calls if c.get("repeat")]
    assert len(repeats) <= 5 + 3                 # 每个 key 最多 max_repeats 次
    assert res.steps <= 5


def test_min_evidence_required_before_conclusion(env) -> None:
    """少于最小工具调用次数时先被退回一次，不直接接受结论。"""
    cog, goals = env
    seq = [json.dumps({"conclusion": "无事可做"}),
           json.dumps({"tool": "peek", "args": {"x": 1}}),
           json.dumps({"tool": "peek", "args": {"x": 2}}),
           json.dumps({"conclusion": "12/04 承接不足，维持空仓"})]

    def llm(prompt: str):
        return seq.pop(0), {"total_tokens": 5}

    rt = Runtime(cognition=cog, goals=goals, llm=llm, max_steps=6, min_tool_calls=2,
                 tools=[ToolSpec("peek", "看一眼", {"x": "int"}, lambda **k: {"ok": 1})])
    tid = goals.add_task(objective="x")
    res = rt.run_task(tid)
    assert res.ok and res.outcome == "concluded"
    assert len([c for c in res.tool_calls if c.get("tool") == "peek"]) == 2


def test_blocked_on_is_not_nothing(env) -> None:
    """缺数据要报 blocked，不能算成"无事可做"——这是两种完全不同的状态。"""
    cog, goals = env
    rt = Runtime(cognition=cog, goals=goals, tools=[],
                 llm=_tool_calls({"conclusion": "无法计算 pm/am",
                                  "blocked_on": "缺 510300 当日分钟线（网关只有日线）"}))
    tid = goals.add_task(objective="标定 pm/am 阈值")
    res = rt.run_task(tid)
    assert res.outcome == "blocked" and res.ok is False
    assert "分钟线" in res.blocked_on
