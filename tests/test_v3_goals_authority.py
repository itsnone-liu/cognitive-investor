"""系统 B 的权威性机制（2026-12-11 审阅后新增）。

审阅指出的三件事，在这里落成可验证的行为：

1. **根目标与动态目标分支分开**——根目标是用户设定的权威状态，
   永远可见；动态分支会变（提出/退役/切换），状态一变就该整体替换。
   ⇒ `injection()` 分开返回 root_text / branch_text，并给出 state_version。

2. **目标库是当前状态的唯一权威**——目标的时效性很强，
   同一个目标从 active 变 retired，模型上下文里还写着 active 就是错的。
   ⇒ state_version 在任何目标变更后都会变。

3. **根目标读不到时不得静默套用默认值**——根目标错了，Agent 会朝错的方向
   自主投入资源，而"静默用默认值"让这个错误无法被察觉。
   ⇒ strict 模式下读不到就显式失败。

另外覆盖：依据的两种形态（引用 id / 说明依据）、reparent 与 merge。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ci.v3.goals import GoalError, GoalStore

ROOT = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR", "account": "alpha"}


@pytest.fixture()
def goals(tmp_path: Path) -> GoalStore:
    return GoalStore(tmp_path / "g.db", root_goal=ROOT)


def _propose(gs: GoalStore, title: str = "T", *, activate: bool = True,
             **kw) -> str:
    return gs.propose(
        title=title, desired_state=kw.pop("desired_state", "ds"),
        why_contributes=kw.pop("why_contributes", "wc"),
        cognition_refs=kw.pop("cognition_refs", ["nd_1"]),
        falsifier_or_retire=kw.pop("falsifier_or_retire", "fr"),
        activate=activate, **kw)


# ── 1. 根目标与动态分支分开 ────────────────────────────────────────

def test_injection_separates_root_and_branch(goals: GoalStore) -> None:
    """injection 分开返回根目标与动态分支。

    ⚠️ R1（2026-12-12）：动态分支进一步分成两段——
    「长期有效的目标」（status=active）与「当前激活的目标」（工作集）。
    ⇒ 存续与激活是**两件事**，模型能分别表达。
    """
    _propose(goals, "方向一")
    out = goals.injection()
    assert out["root_text"].startswith("## 根目标：")
    assert "长期有效的目标" not in out["root_text"], "根目标部分不该混进动态分支"
    assert "长期有效的目标" in out["branch_text"]
    assert "当前激活" in out["branch_text"]
    assert "方向一" in out["branch_text"]
    # 合并后的 text 仍然包含两者（给只读 text 的旧调用方用）
    assert "根目标" in out["text"] and "方向一" in out["text"]


def test_root_goal_present_even_without_active_goals(goals: GoalStore) -> None:
    """⚠️ 审阅修正的核心：没有 active 目标时，根目标**仍然**在注入里。

    这正是"所有旧目标结束之后"最需要根目标的时候——
    没有阶段性目标，恰恰是 Agent 该根据根目标重新思考方向的时候。
    """
    out = goals.injection()
    assert "根目标：improve_long_term_net_return" in out["root_text"]
    assert out["goals_shown"] == 0
    # 动态分支此时要**明确提示**这是重新思考的时机，而不是一句"无事可做"
    assert "重新思考" in out["branch_text"]


def test_root_text_is_stable_across_goal_changes(goals: GoalStore) -> None:
    """目标变了，根目标不变——这是"分开管理"的全部意义。"""
    before = goals.injection()["root_text"]
    _propose(goals, "新方向")
    after = goals.injection()["root_text"]
    assert before == after


# ── 2. 目标库是当前状态的唯一权威 ──────────────────────────────────

def test_state_version_changes_when_goal_status_changes(goals: GoalStore) -> None:
    """状态一变，state_version 就变 ⇒ DSH 侧据此替换旧注入。"""
    gid = _propose(goals, "会变的目标")
    v1 = goals.injection()["state_version"]
    goals.set_status(gid, "retired", reason="不再值得做")
    v2 = goals.injection()["state_version"]
    assert v1 != v2, "目标状态变了，权威版本号必须变"


def test_state_version_changes_when_goal_is_revised(goals: GoalStore) -> None:
    """修订也算状态变化（期望状态变了，注入内容也跟着变）。"""
    gid = _propose(goals, "会被修订的目标")
    v1 = goals.injection()["state_version"]
    goals.revise(gid, desired_state="新的期望状态")
    v2 = goals.injection()["state_version"]
    assert v1 != v2


def test_state_version_stable_when_nothing_changes(goals: GoalStore) -> None:
    """没变化时版本号稳定（否则每轮都在重注入，白白消耗上下文）。"""
    _propose(goals, "稳定目标")
    assert goals.injection()["state_version"] == goals.injection()["state_version"]


# ── 3. 依据的两种形态 ──────────────────────────────────────────────

def test_propose_without_refs_needs_evidence_note(goals: GoalStore) -> None:
    """既没引用也没说明依据 ⇒ 拒。"""
    with pytest.raises(GoalError) as e:
        goals.propose(title="x", desired_state="y", why_contributes="z",
                      cognition_refs=[], falsifier_or_retire="w")
    assert "evidence_note" in str(e.value)


def test_propose_with_evidence_note_only_is_allowed(goals: GoalStore) -> None:
    """只给依据说明也能建目标（探索性假设正当）。"""
    gid = goals.propose(
        title="探索性方向", desired_state="y", why_contributes="z",
        cognition_refs=[], falsifier_or_retire="w",
        evidence_basis="hypothesis", evidence_note="假设资金行为在特定条件下反转")
    row = goals.goal(gid)
    assert row["evidence_basis"] == "hypothesis"
    assert "反转" in row["evidence_note"]


def test_fake_cognition_ref_still_rejected(goals: GoalStore) -> None:
    """给了 id 就必须验真——引用幻觉的闸门没有放松。"""
    goals.ref_validator = lambda rid: rid == "nd_real"
    with pytest.raises(GoalError) as e:
        goals.propose(title="x", desired_state="y", why_contributes="z",
                      cognition_refs=["nd_fake"], falsifier_or_retire="w")
    assert "不存在的认知" in str(e.value)


def test_revise_clearing_refs_requires_evidence_note(goals: GoalStore) -> None:
    """清空引用后目标不能变成无依据的目标。"""
    gid = _propose(goals, "有引用的目标")
    with pytest.raises(GoalError) as e:
        goals.revise(gid, cognition_refs=[])
    assert "evidence_note" in str(e.value)
    # 给上依据说明就允许
    out = goals.revise(gid, cognition_refs=[], evidence_note="改由外部数据支撑")
    assert out["cognition_refs"] == []
    assert out["evidence_note"] == "改由外部数据支撑"


# ── 4. 结构重组 ────────────────────────────────────────────────────

def test_reparent_changes_parent(goals: GoalStore) -> None:
    parent = _propose(goals, "父目标")
    child = _propose(goals, "子目标")
    goals.reparent(child, parent_ids=[parent])
    assert goals.goal(child)["parent_ids"] == [parent]


def test_merge_retires_sources_but_keeps_records(goals: GoalStore) -> None:
    a = _propose(goals, "来源A")
    b = _propose(goals, "来源B")
    into = _propose(goals, "合并目标")
    goals.merge([a, b], into=into, reason="三个方向其实是同一件事")
    assert goals.goal(a)["status"] == "retired"
    assert goals.goal(b)["status"] == "retired"
    assert goals.goal(into)["status"] == "active"
    # 记录保留（不删）
    assert goals.goal(a) is not None


# ── 5. CLI 层：根目标权威 ──────────────────────────────────────────

def _write_ws(tmp_path: Path, *, with_config: bool = True) -> Path:
    ws = tmp_path / "ws"
    (ws / "data").mkdir(parents=True, exist_ok=True)
    if with_config:
        import yaml
        (ws / "config").mkdir(parents=True, exist_ok=True)
        (ws / "config" / "v3.yaml").write_text(
            yaml.safe_dump({"root_goal": ROOT}, allow_unicode=True), encoding="utf-8")
    return ws


def _run(ws: Path, *args: str) -> tuple[int, dict]:
    env = {
        **os.environ,
        "CI_GOALS_DB": str(ws / "data" / "goals.db"),
        "DSH_V3_ROOT": str(ws),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.goal_cli", *args],
        capture_output=True, text=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1], env=env)
    return proc.returncode, json.loads(proc.stdout.strip())


def test_strict_root_fails_when_config_missing(tmp_path: Path) -> None:
    """⚠️ 审阅修正：根目标读不到时**不得**静默套用默认值。

    根目标错了，Agent 会朝错的方向自主投入资源，
    而"静默用默认值"让这个错误无法被察觉。
    """
    ws = _write_ws(tmp_path, with_config=False)
    rc, data = _run(ws, "--strict-root", "list")
    assert rc == 2
    assert data["ok"] is False
    assert "根目标" in data.get("error", "")


def test_lenient_mode_still_uses_default_root(tmp_path: Path) -> None:
    """非 strict 模式（测试/首次部署）仍然可以用默认值。"""
    ws = _write_ws(tmp_path, with_config=False)
    rc, data = _run(ws, "list")
    assert rc == 0
    assert data["ok"] is True


def test_strict_root_works_when_config_present(tmp_path: Path) -> None:
    """配置在时 strict 模式正常工作。"""
    ws = _write_ws(tmp_path, with_config=True)
    rc, data = _run(ws, "--strict-root", "list")
    assert rc == 0
    assert data["ok"] is True


def test_cli_injection_exposes_root_branch_and_version(tmp_path: Path) -> None:
    """CLI 的 injection 要把三样都给出：root_text / branch_text / state_version。"""
    ws = _write_ws(tmp_path, with_config=True)
    rc, data = _run(ws, "injection")
    assert rc == 0
    assert "root_text" in data
    assert "branch_text" in data
    assert data["state_version"]
