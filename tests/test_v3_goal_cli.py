"""系统 B 目标层 JSON CLI 契约测试。

测试目标：
- 每个子命令至少一条成功用例（stdout 可 json.loads 且 ok 为 true）
- 失败用例：缺少必需参数 → ok=false 且退出码 2
- 纯 JSON 契约保证：stdout 直接 json.loads 成功，不需要剥前缀
- 认知引用校验：引用不存在的认知 id → 失败
- injection 预算：used_tokens 不超过 budget_tokens
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from ci.v3.goal_cli import main

ROOT_GOAL = {"id": "improve_long_term_net_return", "metric": "net_NAV_CAGR",
             "aspiration": None, "account": "alpha"}


def _write_yaml(path: Path, root_goal: dict | None = None) -> None:
    """写一个最小 v3.yaml。"""
    import yaml
    cfg = {"root_goal": root_goal or ROOT_GOAL}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _init_cognition_db(path: Path, nodes: list[dict] | None = None) -> None:
    """初始化一个最小**系统 A** 认知库（`cognition` 表）。

    ⚠️ 2026-12-12（R1）：认知主体统一之后，目标的认知引用校验
    **查系统 A**（`learning.db` 的 `cognition` 表），不再查 CI 自己的 `nodes`。
    ⇒ 夹具必须建**系统 A 的表结构**，否则校验器读不到 ⇒ 合法引用被拒。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("""CREATE TABLE IF NOT EXISTS cognition(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL,
        machine_id TEXT, project TEXT, content TEXT NOT NULL,
        evidence_refs TEXT NOT NULL, counterexamples TEXT, related TEXT,
        supersedes TEXT, status TEXT NOT NULL DEFAULT 'candidate',
        revision INTEGER NOT NULL DEFAULT 1, confidence REAL NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
    if nodes:
        now = 0
        for n in nodes:
            conn.execute(
                "INSERT OR REPLACE INTO cognition"
                "(id,kind,scope,machine_id,project,content,evidence_refs,status,"
                "revision,confidence,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (n["id"], n.get("kind", "insight"), "project", None, None,
                 n.get("claim", "") or n.get("title", ""), "[]",
                 n.get("status", "active"), n.get("revision", 1),
                 n.get("confidence", 0.5), now, now))
    conn.commit()
    conn.close()


# ——— 夹具 ———

@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    """创建最小 workspace：config/v3.yaml + data/ 目录。"""
    _write_yaml(tmp_path / "config" / "v3.yaml")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture()
def ws_with_cog(tmp_path: Path) -> Path:
    """创建带认知库的 workspace。"""
    _write_yaml(tmp_path / "config" / "v3.yaml")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    # ⚠️ 2026-12-12（R1）：认知引用的校验查**系统 A**（唯一权威），
    #    不是 CI 自己那份 cognition.db —— 那份只是迁移的**源**。
    _init_cognition_db(tmp_path / "data" / "learning.db", nodes=[
        {"id": "nd_test001", "kind": "lesson", "title": "测试认知",
         "claim": "用于校验的测试认知", "status": "active"},
    ])
    return tmp_path


def _run(ws: Path, *args: str) -> tuple[int, dict]:
    """在给定 workspace 下运行 CLI，返回 (退出码, 解析后的 JSON)。"""
    db = ws / "data" / "goals.db"
    env = {
        **os.environ,
        "CI_GOALS_DB": str(db),
        "DSH_V3_ROOT": str(ws),
        "DSH_LEARNING_DB": str(ws / "data" / "learning.db"),
    }
    import subprocess
    import sys
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.goal_cli", *args],
        capture_output=True, text=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1],
        env=env,
    )
    out = proc.stdout.strip()
    data = json.loads(out)
    return proc.returncode, data


def _run_direct(argv: list[str], ws: Path) -> tuple[int, dict]:
    """直接调用 main() 测试（不通过 subprocess）。"""
    db = str(ws / "data" / "goals.db")
    os.environ["CI_GOALS_DB"] = db
    os.environ["DSH_V3_ROOT"] = str(ws)
    try:
        # 捕获 stdout
        import io
        import sys as _sys
        old_stdout = _sys.stdout
        buf = io.StringIO()
        _sys.stdout = buf
        try:
            rc = main(argv)
        finally:
            _sys.stdout = old_stdout
        out = buf.getvalue().strip()
        data = json.loads(out)
        return rc, data
    finally:
        os.environ.pop("CI_GOALS_DB", None)
        os.environ.pop("DSH_V3_ROOT", None)


# ——— list ———

def test_list_empty(ws: Path) -> None:
    """空库 list 返回空列表。"""
    rc, data = _run(ws, "list")
    assert rc == 0
    assert data["ok"] is True
    assert data["goals"] == []


def test_list_with_goals(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """有目标时 list 返回目标列表。"""
    # 先建一个目标
    _run(ws, "propose", "--title", "测试", "--desired-state", "能跑",
         "--why-contributes", "提高收益", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "三个月无价值即退役", "--activate")
    rc, data = _run(ws, "list")
    assert rc == 0
    assert data["ok"] is True
    assert len(data["goals"]) >= 1
    assert data["goals"][0]["title"] == "测试"


def test_list_filter_status(ws: Path) -> None:
    """list --status 过滤。"""
    _run(ws, "propose", "--title", "活跃", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z", "--activate")
    _run(ws, "propose", "--title", "提议", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z")  # 不激活
    rc, data = _run(ws, "list", "--status", "active")
    assert rc == 0
    assert all(g["status"] == "active" for g in data["goals"])


def test_list_multi_status(ws: Path) -> None:
    """list --status 逗号分隔多个状态。"""
    rc, data = _run(ws, "list", "--status", "active,proposed")
    assert rc == 0
    assert data["ok"] is True


# ——— get ———

def test_get_missing_id(ws: Path) -> None:
    """get 缺少 --id 应失败。"""
    rc, data = _run(ws, "get")
    assert rc == 2
    assert data["ok"] is False


def test_get_nonexistent(ws: Path) -> None:
    """get 不存在的 id 应失败。"""
    rc, data = _run(ws, "get", "--id", "gl_nonexistent")
    assert rc == 2
    assert data["ok"] is False


def test_get_with_children(ws_with_cog: Path) -> None:
    """get 返回目标详情，含 children/events/tasks。"""
    ws = ws_with_cog
    _run(ws, "propose", "--title", "父", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z", "--activate")
    list_data = _run(ws, "list")[1]
    parent_id = list_data["goals"][0]["id"]

    _run(ws, "propose", "--title", "子", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z", "--parent-ids", parent_id, "--activate")

    rc, data = _run(ws, "get", "--id", parent_id)
    assert rc == 0
    assert data["ok"] is True
    assert data["goal"]["id"] == parent_id
    assert "children" in data
    assert "events" in data
    assert "tasks" in data
    assert len(data["children"]) >= 1


# ——— search ———

def test_search_missing_query(ws: Path) -> None:
    """search 缺少 --query 应失败。"""
    rc, data = _run(ws, "search")
    assert rc == 2
    assert data["ok"] is False


def test_search_hits(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """search 关键词命中。"""
    _run(ws, "propose", "--title", "卖压识别", "--desired-state", "识别潜在卖压",
         "--why-contributes", "减少回撤→提高净收益",
         "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "三季无增量价值")
    rc, data = _run(ws, "search", "--query", "卖压")
    assert rc == 0
    assert data["ok"] is True
    assert len(data["goals"]) >= 1
    assert any("卖压" in g.get("title", "") for g in data["goals"])


def test_search_no_match(ws: Path) -> None:
    """search 无匹配返回空列表。"""
    rc, data = _run(ws, "search", "--query", "不存在的关键词xyz")
    assert rc == 0
    assert data["ok"] is True
    assert data["goals"] == []


def test_search_intersection(ws: Path) -> None:
    """多个关键词取交集搜索。"""
    _run(ws, "propose", "--title", "测试卖压", "--desired-state", "识别卖压",
         "--why-contributes", "提高收益",
         "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "无价值即退役")
    # "卖压" 应该命中，"不存在的词" 不应该
    rc, data = _run(ws, "search", "--query", "卖压 不存在的词xyz")
    assert rc == 0
    # 交集为空
    assert data["goals"] == []


# ——— propose ———

def test_propose_missing_required(ws: Path) -> None:
    """propose 缺必需参数应失败。"""
    rc, data = _run(ws, "propose", "--title", "x")
    assert rc == 2
    assert data["ok"] is False


def test_propose_success(ws_with_cog: Path) -> None:
    """propose 成功返回 goal_id。"""
    ws = ws_with_cog
    rc, data = _run(ws, "propose", "--title", "测试目标",
                    "--desired-state", "能跑", "--why-contributes", "提高收益",
                    "--cognition-refs", "nd_test001",
                    "--falsifier-or-retire", "三个月无价值即退役")
    assert rc == 0
    assert data["ok"] is True
    assert data["goal_id"].startswith("gl_")


def test_propose_with_activate(ws_with_cog: Path) -> None:
    """propose --activate 创建即为 active。"""
    ws = ws_with_cog
    rc, data = _run(ws, "propose", "--title", "激活目标",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--cognition-refs", "nd_test001",
                    "--falsifier-or-retire", "z", "--activate")
    assert rc == 0
    gid = data["goal_id"]
    # 验证状态
    rc2, gdata = _run(ws, "get", "--id", gid)
    assert rc2 == 0
    assert gdata["goal"]["status"] == "active"


# ——— 依据的两种形态（2026-12-11 审阅后放开）——

def test_propose_without_cognition_ref_but_with_evidence_note(ws: Path) -> None:
    """⚠️ 审阅修正：目标**不一定**要引用已有认知。

    依据可以来自模型自身知识、外部信息或一个待验证的假设——
    这些都不是"已有认知节点"，但完全正当。程序检查"有没有说明依据"，
    不检查"这个方向值不值得做"（那是模型的判断）。
    """
    rc, data = _run(ws, "propose", "--title", "基于外部信息的方向",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--evidence-basis", "external_info",
                    "--evidence-note", "来自公开的行业景气度数据，尚未在本库中沉淀为认知",
                    "--falsifier-or-retire", "z")
    assert rc == 0, data
    assert data["ok"] is True


def test_propose_hypothesis_basis_allowed(ws: Path) -> None:
    """探索性假设是正当的目标依据。"""
    rc, data = _run(ws, "propose", "--title", "待验证的假设",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--evidence-basis", "hypothesis",
                    "--evidence-note", "假设资金行为在特定条件下会反转，尚未验证",
                    "--falsifier-or-retire", "验证不成立即退役")
    assert rc == 0, data


def test_propose_without_any_basis_rejected(ws: Path) -> None:
    """既没引用认知、也没说明依据 ⇒ 拒（不许凭空想目标）。"""
    rc, data = _run(ws, "propose", "--title", "无依据目标",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--falsifier-or-retire", "z")
    assert rc == 2
    assert "evidence_note" in data.get("error", "")


def test_cognition_db_missing_does_not_allow_fake_refs(ws: Path) -> None:
    """⚠️ 审阅修正：认知库缺失时**不能**静默跳过校验。

    原来"库不存在就跳过"意味着：一旦认知库没装好，任何编造的 nd_xxx 都能通过。
    ⇒ 现在引用一律不通过，Agent 必须改用 evidence_note 说明依据。
    """
    assert not (ws / "data" / "cognition.db").exists()
    rc, data = _run(ws, "propose", "--title", "假引用",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--cognition-refs", "nd_invented_00001",
                    "--falsifier-or-retire", "z")
    assert rc == 2
    assert "不存在的认知" in data.get("error", "")


# ——— 认知引用校验 ———

def test_propose_invalid_cognition_ref(ws_with_cog: Path) -> None:
    """propose 引用不存在的认知 id 应失败。"""
    ws = ws_with_cog
    rc, data = _run(ws, "propose", "--title", "引用不存在认知",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--cognition-refs", "nd_does_not_exist_99999",
                    "--falsifier-or-retire", "z")
    assert rc == 2
    assert data["ok"] is False
    assert "不存在的认知" in data.get("error", "")


def test_propose_valid_cognition_ref(ws_with_cog: Path) -> None:
    """propose 引用存在的认知 id 应成功。"""
    ws = ws_with_cog
    rc, data = _run(ws, "propose", "--title", "引用存在认知",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--cognition-refs", "nd_test001",
                    "--falsifier-or-retire", "z")
    assert rc == 0
    assert data["ok"] is True
    assert data["goal_id"].startswith("gl_")


def test_no_cognition_db_does_not_allow_fake_refs(ws: Path) -> None:
    """⚠️ 审阅修正：认知库缺失时**不**跳过校验。

    旧行为（"库不存在就跳过"）意味着：一旦认知库没装好，
    任何编造的 nd_xxx 都能通过——闸门在最需要的时候失效。
    ⇒ 现在引用一律不通过；Agent 必须改用 evidence_note 说明依据。
    """
    assert not (ws / "data" / "cognition.db").exists()
    rc, data = _run(ws, "propose", "--title", "无认知库时创建",
                    "--desired-state", "x", "--why-contributes", "y",
                    "--cognition-refs", "nd_any_random_id",
                    "--falsifier-or-retire", "z")
    assert rc == 2
    assert "不存在的认知" in data.get("error", "")


# ——— 写操作必须显式指定目标库（2026-12-11）———

def test_write_without_explicit_db_is_refused(ws: Path) -> None:
    """⚠️ 写操作不设 CI_GOALS_DB ⇒ 拒绝执行。

    2026-12-11 实测踩到：手工跑 `goal_cli propose` 验证新功能时没设
    `CI_GOALS_DB` ⇒ 命令**静默写进了真实目标库**，留下 3 个占位符目标
    （desired_state=x / why_contributes=y / falsifier=z）。
    它们看起来像"Alpha 自己提出的探索性方向"，会污染目标体系。

    ⇒ 写操作没有显式目标就拒绝，并说清楚该设什么。
    """
    env = {k: v for k, v in os.environ.items()
           if k not in ("CI_GOALS_DB", "DSH_V3_ROOT")}
    import subprocess
    import sys
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.goal_cli", "propose",
         "--title", "不该写进去", "--desired-state", "x",
         "--why-contributes", "y", "--evidence-note", "z",
         "--falsifier-or-retire", "w"],
        capture_output=True, text=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1], env=env)
    assert proc.returncode == 2
    data = json.loads(proc.stdout.strip())
    assert data["ok"] is False
    assert "CI_GOALS_DB" in data.get("error", "")


def test_read_without_explicit_db_still_works(ws: Path) -> None:
    """读操作不受影响——读默认值是合理的（只读不会污染）。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ("CI_GOALS_DB", "DSH_V3_ROOT")}
    import subprocess
    import sys
    proc = subprocess.run(
        [sys.executable, "-m", "ci.v3.goal_cli", "list"],
        capture_output=True, text=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1], env=env)
    # 可能因为真实库不存在而失败，但不能是"写操作"那类拒绝
    if proc.returncode == 0:
        assert json.loads(proc.stdout.strip())["ok"] is True
    else:
        assert "CI_GOALS_DB" not in json.loads(proc.stdout.strip()).get("error", "")


# ——— revise ———

def test_revise_missing_id(ws: Path) -> None:
    """revise 缺少 --id 应失败。"""
    rc, data = _run(ws, "revise", "--title", "新标题")
    assert rc == 2
    assert data["ok"] is False


def test_revise_nonexistent(ws: Path) -> None:
    """revise 不存在的目标应失败。"""
    rc, data = _run(ws, "revise", "--id", "gl_nonexistent", "--title", "新标题")
    assert rc == 2
    assert data["ok"] is False


def test_revise_title(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """revise 修改标题。"""
    _run(ws, "propose", "--title", "旧标题", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z")
    gid = _run(ws, "list")[1]["goals"][0]["id"]

    rc, data = _run(ws, "revise", "--id", gid, "--title", "新标题")
    assert rc == 0
    assert data["ok"] is True
    assert data["goal"]["title"] == "新标题"


# ——— set_status ———

def test_set_status_missing_params(ws: Path) -> None:
    """set_status 缺少参数应失败。"""
    rc, data = _run(ws, "set_status")
    assert rc == 2
    assert data["ok"] is False

    rc, data = _run(ws, "set_status", "--id", "gl_x")
    assert rc == 2
    assert data["ok"] is False


def test_set_status_invalid_status(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """set_status 非法状态值应失败。"""
    _run(ws, "propose", "--title", "t", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z")
    gid = _run(ws, "list")[1]["goals"][0]["id"]
    rc, data = _run(ws, "set_status", "--id", gid, "--status", "invalid_status")
    assert rc == 2
    assert data["ok"] is False


def test_set_status_success(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """set_status 正常改状态。"""
    _run(ws, "propose", "--title", "t", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z")
    gid = _run(ws, "list")[1]["goals"][0]["id"]
    rc, data = _run(ws, "set_status", "--id", gid, "--status", "active", "--reason", "开始执行")
    assert rc == 0
    assert data["ok"] is True
    assert data["goal"]["status"] == "active"


# ——— events ———

def test_events_all(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """events 不带 --id 返回所有事件。"""
    _run(ws, "propose", "--title", "t", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z", "--activate")
    rc, data = _run(ws, "events")
    assert rc == 0
    assert data["ok"] is True
    assert "events" in data
    assert len(data["events"]) >= 1  # 至少有 propose 事件


def test_events_for_goal(ws_with_cog: Path) -> None:
    ws = ws_with_cog
    """events 带 --id 过滤。"""
    _run(ws, "propose", "--title", "t", "--desired-state", "x",
         "--why-contributes", "y", "--cognition-refs", "nd_test001",
         "--falsifier-or-retire", "z")
    gid = _run(ws, "list")[1]["goals"][0]["id"]
    rc, data = _run(ws, "events", "--id", gid)
    assert rc == 0
    assert data["ok"] is True
    assert all(e["goal_id"] == gid for e in data["events"])


# ——— injection ———

def test_injection_default(ws: Path) -> None:
    """injection 默认参数返回注入块。"""
    rc, data = _run(ws, "injection")
    assert rc == 0
    assert data["ok"] is True
    assert "text" in data
    assert "used_tokens" in data
    assert "budget_tokens" in data
    assert "goals_shown" in data
    assert "根目标" in data["text"]
    assert data["goals_shown"] == 0  # 空库，无激活目标


def test_injection_bounded(ws: Path) -> None:
    """injection 的 used_tokens 不超过 budget_tokens。"""
    # 创建多个激活目标
    for i in range(10):
        _run(ws, "propose", "--title", f"目标{i}", "--desired-state", "x",
             "--why-contributes", "y", "--cognition-refs", "nd_test001",
             "--falsifier-or-retire", "z", "--activate")
    rc, data = _run(ws, "injection", "--budget-tokens", "600")
    assert rc == 0
    assert data["ok"] is True
    assert data["used_tokens"] <= data["budget_tokens"]


def test_injection_custom_params(ws: Path) -> None:
    """injection 自定义 budget-tokens 和 max-goals。"""
    rc, data = _run(ws, "injection", "--budget-tokens", "800", "--max-goals", "3")
    assert rc == 0
    assert data["ok"] is True
    assert data["budget_tokens"] == 800


# ——— 纯 JSON 契约 ———

def test_stdout_is_pure_json(ws: Path) -> None:
    """stdout 是纯 JSON——json.loads 直接成功，不需要剥前缀。

    这是给 DSH 侧薄插件的契约保证：execFile 后直接 JSON.parse(stdout) 即可。
    """
    db = ws / "data" / "goals.db"
    env = {
        **os.environ,
        "CI_GOALS_DB": str(db),
        "DSH_V3_ROOT": str(ws),
    }
    import subprocess
    import sys as _sys
    proc = subprocess.run(
        [_sys.executable, "-m", "ci.v3.goal_cli", "list"],
        capture_output=True, text=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1],
        env=env,
    )
    stdout = proc.stdout
    # 断言：第一行就是完整 JSON
    parsed = json.loads(stdout.strip())
    assert isinstance(parsed, dict)
    assert parsed["ok"] is True
    # 断言：stdout 只含一个 JSON 对象 + 可能尾随换行
    stripped = stdout.strip()
    assert stripped.startswith("{") and stripped.endswith("}")


# ——— 未知子命令 ———

def test_unknown_subcommand(ws: Path) -> None:
    """未知子命令应返回错误。"""
    rc, data = _run(ws, "unknown_cmd")
    assert rc == 2
    assert data["ok"] is False


def test_no_subcommand(ws: Path) -> None:
    """无子命令应返回错误。"""
    rc, data = _run(ws, "")
    assert rc == 2
    assert data["ok"] is False


# ——— main() 直接调用 ———

def test_main_direct_list(ws: Path) -> None:
    """通过 main() 直接调用 list。"""
    rc, data = _run_direct(["list"], ws)
    assert rc == 0
    assert data["ok"] is True
    assert "goals" in data


def test_main_direct_error(ws: Path) -> None:
    """main() 直接调用，错误场景也应正常返回。"""
    rc, data = _run_direct(["get"], ws)  # 缺 --id
    assert rc == 2
    assert data["ok"] is False