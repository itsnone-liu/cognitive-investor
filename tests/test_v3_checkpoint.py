"""会话外置状态（checkpoint）的测试（2026-12-07）。

核心行为：
- 状态存在**会话外**（独立文件），不随上下文压缩丢失
- 已排除的路径被记住 → 下轮不再试同一堵墙（省 token 的关键）
- 已确认的事实带来源留存
- 渲染有界（它本身不能吃掉上下文）
- 原子写（崩了不留半个文件）
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci.v3.checkpoint import Checkpoint, CheckpointStore, checkpoint_for


# ------------------------------------------------------------------ 数据结构
def test_excluded_paths_accumulate_without_duplicates() -> None:
    cp = Checkpoint(task_id="tk_1")
    cp.exclude("market_bars(510300) → 只返回日线")
    cp.exclude("market_bars(510300) → 只返回日线")
    cp.exclude("intraday_minutes(510300) → 缺参数")
    assert len(cp.excluded) == 2


def test_confirmed_facts_dedupe_by_text() -> None:
    cp = Checkpoint(task_id="tk_1")
    cp.confirm("尾盘放量与次日收益正相关", "ep_1")
    cp.confirm("尾盘放量与次日收益正相关", "ep_2")
    cp.confirm("另一条事实", "ep_3")
    assert len(cp.confirmed_facts) == 2
    assert cp.confirmed_facts[0]["source"] == "ep_1"


def test_pending_calls_tracked() -> None:
    cp = Checkpoint(task_id="tk_1")
    cp.start_call("intraday_minutes", {"symbol": "510300"}, call_id="c1")
    assert len(cp.pending_calls) == 1
    cp.finish_call("c1", "取到 48 根 bar")
    assert cp.pending_calls == []
    assert "取到 48 根 bar" in cp.steps_done


def test_render_includes_key_sections() -> None:
    cp = Checkpoint(task_id="tk_1", objective="标定尾盘放量阈值",
                    data_cutoff="2026-12-05")
    cp.note_done("intraday_minutes 成功")
    cp.confirm("pm/am 比率受污染", "ep_9")
    cp.exclude("market_bars → 只返回日线")
    cp.ask("历史 pm/am 分段成交额从哪来？")
    text = cp.as_prompt()
    for expected in ("标定尾盘放量阈值", "2026-12-05", "intraday_minutes 成功",
                     "pm/am 比率受污染", "market_bars", "历史 pm/am"):
        assert expected in text, f"渲染缺少 {expected}"


def test_render_is_bounded() -> None:
    """checkpoint 本身不能吃掉上下文——超长时必须截断。"""
    cp = Checkpoint(task_id="tk_1", objective="目标" * 200)
    for i in range(50):
        cp.confirm(f"事实 {i} " + "长" * 200)
        cp.exclude(f"排除 {i} " + "长" * 200)
    text = cp.as_prompt(max_chars=600)
    assert len(text) <= 1200, f"渲染未受界：{len(text)}"


# ------------------------------------------------------------------ 存储
def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    cp = Checkpoint(task_id="tk_1", objective="目标", goal_id="gl_1")
    cp.confirm("事实", "ep_1")
    cp.exclude("排除项")
    store.save(cp)

    loaded = store.load("tk_1")
    assert loaded is not None
    assert loaded.objective == "目标"
    assert loaded.goal_id == "gl_1"
    assert loaded.confirmed_facts[0]["fact"] == "事实"
    assert loaded.excluded == ["排除项"]
    assert loaded.updated_at


def test_load_missing_returns_none(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    assert store.load("tk_nonexistent") is None


def test_load_corrupt_file_returns_none(tmp_path: Path) -> None:
    """坏文件不许让整轮崩——读不出来就当没有。"""
    store = CheckpointStore(tmp_path)
    (tmp_path / "tk_bad.json").write_text("{ not json", encoding="utf-8")
    assert store.load("tk_bad") is None


def test_save_is_atomic(tmp_path: Path) -> None:
    """不留半个文件：临时文件用完即删。"""
    store = CheckpointStore(tmp_path)
    store.save(Checkpoint(task_id="tk_1"))
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == [], f"残留临时文件：{leftovers}"


def test_delete_removes_file(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    store.save(Checkpoint(task_id="tk_1"))
    store.delete("tk_1")
    assert store.load("tk_1") is None


def test_list_ids(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    store.save(Checkpoint(task_id="tk_a"))
    store.save(Checkpoint(task_id="tk_b"))
    assert set(store.list_ids()) == {"tk_a", "tk_b"}


def test_task_id_sanitised_for_filename(tmp_path: Path) -> None:
    """文件名不能被 task_id 里的路径分隔符带偏。"""
    store = CheckpointStore(tmp_path)
    store.save(Checkpoint(task_id="../../etc/passwd"))
    for p in tmp_path.iterdir():
        assert p.parent == tmp_path
        assert ".." not in p.name


# ------------------------------------------------------------------ 与 goals 联动
def test_checkpoint_for_creates_from_task(tmp_path: Path) -> None:
    from ci.v3.goals import GoalStore
    goals = GoalStore(tmp_path / "g.db", root_goal={
        "id": "r", "metric": "m", "account": "a"})
    tid = goals.add_task(objective="做某事", goal_id="")
    store = CheckpointStore(tmp_path / "cp")
    cp = checkpoint_for(goals, tid, store=store)
    assert cp is not None
    assert cp.objective == "做某事"


def test_checkpoint_for_prefers_existing(tmp_path: Path) -> None:
    from ci.v3.goals import GoalStore
    goals = GoalStore(tmp_path / "g.db", root_goal={
        "id": "r", "metric": "m", "account": "a"})
    tid = goals.add_task(objective="原始目标")
    store = CheckpointStore(tmp_path / "cp")
    store.save(Checkpoint(task_id=tid, objective="已积累的目标",
                           excluded=["走过一次的路"]))
    cp = checkpoint_for(goals, tid, store=store)
    assert cp is not None
    assert cp.excluded == ["走过一次的路"]
    # objective 已存在时不覆盖
    assert cp.objective == "已积累的目标"


def test_serialisable_json(tmp_path: Path) -> None:
    """checkpoint 必须能安全序列化——它是跨进程状态。"""
    cp = Checkpoint(task_id="tk_1", objective="目标")
    cp.confirm("事实", "ep_1")
    data = json.loads(json.dumps(cp.as_dict(), ensure_ascii=False))
    back = Checkpoint.from_dict(data)
    assert back.task_id == "tk_1"
    assert back.confirmed_facts[0]["fact"] == "事实"
