"""transcript 有界化的测试（2026-12-07）。

原问题：transcript 是**纯 append**（工具结果全堆在里面），
长任务里前几步的结果全在上下文里，越跑越贵。

修法：超阈值时保留头（SYSTEM/工具目录/工作集）与尾（最近 N 步），
中间压成一段摘要。**被压掉的内容不丢**——关键信息已进外置 checkpoint。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.cognition import CognitionStore
from ci.v3.goals import GoalStore
from ci.v3.runtime import Runtime, ToolSpec


@pytest.fixture()
def env(tmp_path: Path):
    cog = CognitionStore(tmp_path / "a.db")
    goals = GoalStore(tmp_path / "g.db", root_goal={
        "id": "r", "metric": "m", "account": "a"})
    return cog, goals


def _runtime(cog, goals, llm, *, limit=8000, keep=2):
    def big(**kw):
        return {"data": "X" * 8000}
    return Runtime(cognition=cog, goals=goals, llm=llm,
                  tools=[ToolSpec("big", "大结果", {"i": "int"}, big)],
                  project="t", transcript_max_chars=limit,
                  transcript_keep_steps=keep, max_steps=12)


def test_transcript_stays_bounded(env) -> None:
    """提示词长度必须有界——不能随步数线性增长。"""
    cog, goals = env
    prompts = []

    def llm(prompt: str):
        prompts.append(prompt)
        n = len(prompts)
        if n <= 6:
            return json.dumps({"tool": "big", "args": {"i": n}}), {"total_tokens": 10}
        return json.dumps({"conclusion": "完成"}), {"total_tokens": 10}

    rt = _runtime(cog, goals, llm)
    tid = goals.add_task(objective="测收口")
    rt.run_task(tid)
    sizes = [len(p) for p in prompts]
    assert len(sizes) >= 7
    # 后半段不应继续线性增长
    assert sizes[-1] < sizes[3] * 2.5, f"仍在增长：{sizes}"
    assert max(sizes) < 20_000, f"超过上界：{max(sizes)}"


def test_collapsed_middle_is_marked(env) -> None:
    """折叠后必须留痕——否则模型不知道中间发生了什么。"""
    cog, goals = env
    prompts = []

    def llm(prompt: str):
        prompts.append(prompt)
        n = len(prompts)
        if n <= 6:
            return json.dumps({"tool": "big", "args": {"i": n}}), {"total_tokens": 10}
        return json.dumps({"conclusion": "完成"}), {"total_tokens": 10}

    rt = _runtime(cog, goals, llm)
    tid = goals.add_task(objective="测收口")
    rt.run_task(tid)
    assert any("已折叠" in p for p in prompts), "折叠没有留痕"


def test_head_is_never_dropped(env) -> None:
    """SYSTEM / 工具目录 / 工作集必须一直在——丢了模型就没法干活。"""
    cog, goals = env
    prompts = []

    def llm(prompt: str):
        prompts.append(prompt)
        n = len(prompts)
        if n <= 6:
            return json.dumps({"tool": "big", "args": {"i": n}}), {"total_tokens": 10}
        return json.dumps({"conclusion": "完成"}), {"total_tokens": 10}

    rt = _runtime(cog, goals, llm)
    tid = goals.add_task(objective="测收口")
    rt.run_task(tid)
    for p in prompts:
        assert "可用工具" in p, "工具目录被折叠掉了"
        assert "工作集" in p, "工作集被折叠掉了"
        assert "测收口" in p, "任务目标被折叠掉了"


def test_small_transcript_untouched(env) -> None:
    """没超阈值就不该折叠——无谓的折叠会丢信息。"""
    cog, goals = env
    prompts = []

    def llm(prompt: str):
        prompts.append(prompt)
        n = len(prompts)
        if n <= 3:
            return json.dumps({"tool": "big", "args": {"i": n}}), {"total_tokens": 10}
        return json.dumps({"conclusion": "完成"}), {"total_tokens": 10}

    rt = _runtime(cog, goals, llm, limit=200_000)
    tid = goals.add_task(objective="小任务")
    rt.run_task(tid)
    assert not any("已折叠" in p for p in prompts)


def test_conclusion_still_reachable_after_collapse(env) -> None:
    """折叠不能把模型逼到无法收敛——最后一轮仍能给出结论。"""
    cog, goals = env
    prompts = []

    def llm(prompt: str):
        prompts.append(prompt)
        n = len(prompts)
        if n <= 6:
            return json.dumps({"tool": "big", "args": {"i": n}}), {"total_tokens": 10}
        return json.dumps({"conclusion": "最终结论", "learned": "学到一条"}), {"total_tokens": 10}

    rt = _runtime(cog, goals, llm)
    tid = goals.add_task(objective="测收口")
    res = rt.run_task(tid)
    assert res.ok and res.conclusion == "最终结论"
