"""自主唤醒的前置检查（系统 B · B2-3）。

对应用户 2026-12-12 指定的七个验收场景：

| 场景 | 预期 |
|---|---|
| 无用户消息 | Alpha 自主醒来并决定行动 |
| 无 active 目标 | 能够从根目标出发思考新方向 |
| 根目标缺失 | 拒绝启动，不发生自主模型调用 |
| 当日预算不可用 | 拒绝启动 |
| 已有自主任务运行 | 不重复启动 |
| Agent 判断无需行动 | 正常结束，不强制产生新目标 |
| 跨日运行 | 正确初始化当天预算，不使用错误日期或自设额度 |

## 本文件测的是**检查层**（能跑/不能跑、为什么）

"Agent 判断无需行动"与"无用户消息自主醒来"这两条**不在这层**——
它们取决于唤醒后的实际回合（Alpha 自己决定做什么）。
本文件锁住的是：调度器**不预选目标**、**不强制分解**、**不设额度**，
以及三条硬检查（根目标/预算/不重复启动）的行为。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ci.v3.budget import BudgetGateway
from ci.v3.wake import WakeBusy, WakeGate, _RunLock

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-12"
ROOT = {"root_goal": {"id": "improve_long_term_net_return",
                      "metric": "net_NAV_CAGR",
                      "aspiration": None, "account": "alpha"}}


@pytest.fixture()
def env(tmp_path: Path) -> dict:
    """一套可用的账本 + 锁 + 根目标文件。"""
    budget = tmp_path / "budget.db"
    gw = BudgetGateway(budget)
    gw.set_limit(DAY, 1_000_000)
    root_file = tmp_path / "root.json"
    root_file.write_text(json.dumps(ROOT), encoding="utf-8")
    return {
        "goals_db": tmp_path / "goals.db",
        "budget_db": budget,
        "lock_path": tmp_path / "run.lock",
        "root_file": root_file,
        "tmp": tmp_path,
    }


def gate(env: dict, root: dict | None = ...) -> WakeGate:
    """构造 WakeGate。`root=...` 表示"读文件"，`root=None` 表示"读不到"。"""
    if root is ...:
        root = json.loads(env["root_file"].read_text(encoding="utf-8"))["root_goal"]
    return WakeGate(
        goals_db=env["goals_db"], budget_db=env["budget_db"],
        lock_path=env["lock_path"], root_goal=root, pool="default",
    )


# ── 场景：根目标缺失 ⇒ 拒绝启动 ──────────────────────────────

def test_missing_root_goal_refuses(env: dict) -> None:
    """根目标缺失 ⇒ 拒绝（strictRoot：读不到就不许自主行动）。"""
    d = gate(env, root=None).check(day=DAY)
    assert d.ok is False
    assert "根目标" in d.reason
    assert "strictRoot" in d.reason


def test_root_goal_without_id_refuses(env: dict) -> None:
    """根目标缺 id ⇒ 拒绝（那是配置残缺，不是根目标）。"""
    d = gate(env, root={"metric": "net_NAV_CAGR"}).check(day=DAY)
    assert d.ok is False
    assert "id" in d.reason


def test_failed_check_releases_lock(env: dict) -> None:
    """检查失败时不能留下锁——否则下一次唤醒会被自己的残留锁挡住。"""
    gate(env, root=None).check(day=DAY)
    d = gate(env).check(day=DAY)
    assert d.ok is True, "上一次失败不该留下锁"


# ── 场景：当日预算不可用 ⇒ 拒绝启动 ──────────────────────────

def test_no_budget_pool_refuses(env: dict) -> None:
    """当日没有额度池 ⇒ 拒绝（不允许外呼）。"""
    d = gate(env).check(day="2026-01-01")
    assert d.ok is False
    assert "未设定额度" in d.reason


def test_exhausted_budget_refuses(env: dict) -> None:
    """额度用尽 ⇒ 拒绝。"""
    gw = BudgetGateway(env["budget_db"])
    gw.set_limit(DAY, 100)
    res = gw.reserve(DAY, est_input=60, max_output=40)
    gw.settle(res, input_tokens=100, output_tokens=0)
    d = gate(env).check(day=DAY)
    assert d.ok is False
    assert "额度" in d.reason


def test_over_limit_budget_refuses(env: dict) -> None:
    """已超上限（估算偏低导致）⇒ 拒绝，并说明原因。"""
    gw = BudgetGateway(env["budget_db"])
    gw.set_limit(DAY, 100)
    res = gw.reserve(DAY, est_input=50, max_output=50)
    gw.settle(res, input_tokens=500, output_tokens=0)
    d = gate(env).check(day=DAY)
    assert d.ok is False
    assert "超上限" in d.reason


def test_check_does_not_create_pool(env: dict) -> None:
    """⚠️ check **只读**额度，不建池、不改上限。

    额度由 `ensure_day()` 按配置建。自主唤醒若自己建池/设额度，
    就成了"自设额度"（交接明确禁止）。
    """
    gw = BudgetGateway(env["budget_db"])
    before = gw.limit(DAY)
    d = gate(env).check(day=DAY)
    assert d.ok is True
    assert gw.limit(DAY) == before
    # 换一个没有池的日子：check 必须拒绝，且**不能**顺手建池。
    d2 = gate(env).check(day="2026-02-02")
    assert d2.ok is False
    assert BudgetGateway(env["budget_db"]).limit("2026-02-02") == 0


def test_check_uses_the_given_day_not_today(env: dict) -> None:
    """跨日运行要用**指定日期**的额度，不是"今天"。"""
    gw = BudgetGateway(env["budget_db"])
    gw.set_limit("2027-03-04", 500)
    d = gate(env).check(day="2027-03-04")
    assert d.ok is True
    assert d.detail["day"] == "2027-03-04"


# ── 场景：已有自主任务运行 ⇒ 不重复启动 ─────────────────────

def test_second_wake_refused_while_running(env: dict) -> None:
    """已有自主回合在跑 ⇒ 不重复启动。"""
    g1 = gate(env)
    d1 = g1.check(day=DAY)
    assert d1.ok is True
    # 第一轮还没结束
    d2 = gate(env).check(day=DAY)
    assert d2.ok is False
    assert "已在运行" in d2.reason
    assert "不重复启动" in d2.reason


def test_after_release_can_wake_again(env: dict) -> None:
    """上一轮结束后可以再次唤醒。"""
    g1 = gate(env)
    g1.check(day=DAY)
    g1.release()
    d = gate(env).check(day=DAY)
    assert d.ok is True


def test_lock_is_cross_process(env: dict) -> None:
    """锁是跨进程的（另一个进程持有的锁，本进程拿不到）。"""
    lock = _RunLock(Path(env["lock_path"]))
    lock.acquire()
    try:
        with pytest.raises(WakeBusy):
            _RunLock(Path(env["lock_path"])).acquire()
    finally:
        lock.release()


def test_stale_lock_is_reclaimed(env: dict) -> None:
    """持有者已死的陈旧锁要被回收——否则一次崩溃就永久锁死。

    ⚠️ 只在 `run` 模式（真正跑回合的进程）按 pid 回收；
    `reserve` 模式（检查进程的预约）不按 pid 回收（见 wake.py 的类文档）。
    """
    import socket
    lock_path = Path(env["lock_path"])
    lock_path.mkdir(parents=True, exist_ok=True)
    (lock_path / "owner.json").write_text(
        json.dumps({"pid": 999999, "started_at": time.time() - 10,
                    "host": socket.gethostname(), "mode": "run"}),
        encoding="utf-8")
    lock = _RunLock(lock_path)
    lock.acquire(mode="run")          # run 模式 ⇒ pid 不在 ⇒ 应当回收
    lock.release()


def test_reserve_lock_is_not_reclaimed_by_pid(env: dict) -> None:
    """⚠️ `reserve` 模式的锁**不**按 pid 回收。

    否则：调度器 A 刚 check 完（进程退出，pid 已不存在），
    调度器 B 马上 check ⇒ 把 A 的预约当陈旧锁清掉 ⇒ 两个同时开跑。
    """
    import socket
    lock_path = Path(env["lock_path"])
    lock_path.mkdir(parents=True, exist_ok=True)
    (lock_path / "owner.json").write_text(
        json.dumps({"pid": 999999, "started_at": time.time() - 10,
                    "host": socket.gethostname(), "mode": "reserve"}),
        encoding="utf-8")
    d = gate(env).check(day=DAY)
    assert d.ok is False, "reserve 预约不应被 pid 回收"


def test_live_lock_is_not_reclaimed(env: dict) -> None:
    """持有者还活着 ⇒ 不许抢。"""
    lock = _RunLock(Path(env["lock_path"]))
    lock.acquire()
    try:
        d = gate(env).check(day=DAY)
        assert d.ok is False
    finally:
        lock.release()


# ── 调度器不预选目标 / 不强制分解 ────────────────────────────

def test_check_does_not_preselect_a_goal(env: dict) -> None:
    """⚠️ check 的输出里**不能**有"该研究什么"。

    用户明确要求：不要由调度器预先选择目标。

    ⚠️ `root_goal_id` 是**允许**的——那是根目标（方向），
    不是"这次该研究哪个目标"。禁止的是**具体目标/任务**。
    """
    d = gate(env).check(day=DAY)
    assert d.ok is True
    payload = json.dumps(d.as_dict(), ensure_ascii=False)
    # ⚠️ `root_goal_id` 是允许的（那是根目标＝方向，不是"该研究哪个"）。
    #    所以检查的是**具体目标/任务**类字段。
    for forbidden in ('"task', '"decompose', '"suggest', '"next_goal',
                      '"selected_goal', '"goal_ids', '"goal_id"', "研究"):
        assert forbidden not in payload, f"check 不应预选目标，但输出里出现了 {forbidden}"


def test_check_does_not_call_decompose(env: dict) -> None:
    """check 不触发目标分解。"""
    import ci.v3.wake as wake_mod
    src = Path(wake_mod.__file__).read_text(encoding="utf-8")
    # 去掉注释里的说明性出现
    code_lines = [l for l in src.splitlines()
                  if not l.strip().startswith("#")]
    code = "\n".join(code_lines)
    assert "decompose" not in code, "wake 模块不应引用 decompose"


# ── CLI 契约 ────────────────────────────────────────────────

def _cli(env: dict, *args: str) -> tuple[int, dict]:
    p = subprocess.run(
        [sys.executable, "-m", "ci.v3.wake_cli",
         "--goals-db", str(env["goals_db"]),
         "--budget-db", str(env["budget_db"]),
         "--lock-path", str(env["lock_path"]),
         "--root-goal-file", str(env["root_file"]),
         "--day", DAY, *args],
        cwd=REPO, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    return p.returncode, json.loads(p.stdout.strip())


def test_cli_check_ok(env: dict) -> None:
    code, out = _cli(env, "check")
    assert code == 0
    assert out["can_wake"] is True
    assert out["root_goal_id"] == "improve_long_term_net_return"


def test_cli_check_refuses_when_root_missing(env: dict) -> None:
    env2 = dict(env)
    env2["root_file"] = env["tmp"] / "nope.json"
    code, out = _cli(env2, "check")
    assert code == 2
    assert out["ok"] is False
    assert "根目标" in out["error"]


def test_cli_check_refuses_when_running(env: dict) -> None:
    code, _ = _cli(env, "check")
    assert code == 0
    code2, out2 = _cli(env, "check")
    assert code2 == 2
    assert "不重复启动" in out2["error"]


def test_cli_release_then_check(env: dict) -> None:
    """check → release（带 token）→ check 应当能再跑。"""
    code, out = _cli(env, "check")
    assert code == 0
    token = out["token"]
    assert token, "check 必须返回 token（跨进程放锁要用）"
    p = subprocess.run(
        [sys.executable, "-m", "ci.v3.wake_cli", "--lock-path", str(env["lock_path"]),
         "--token", token, "release"],
        cwd=REPO, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    assert _cli(env, "check")[0] == 0


def test_cli_release_without_token_does_not_free_someone_elses_lock(env: dict) -> None:
    """不带 token 的 release 不能放掉别人的预约。"""
    code, out = _cli(env, "check")
    assert code == 0
    p = subprocess.run(
        [sys.executable, "-m", "ci.v3.wake_cli", "--lock-path", str(env["lock_path"]),
         "release"],
        cwd=REPO, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0
    # 锁还在 ⇒ 第二次 check 仍被拒
    assert _cli(env, "check")[0] == 2


def test_cli_status(env: dict) -> None:
    code, out = _cli(env, "status")
    assert code == 0
    assert out["running"] is False
    assert out["budget"]["day"] == DAY


# ── 根目标来源：v3.yaml（单一事实源） ──────────────────────────

def test_root_goal_comes_from_v3_yaml(tmp_path: Path, monkeypatch) -> None:
    """⚠️ 根目标的来源是 **v3.yaml 的 root_goal 段**。

    回归测试（2026-12-12 小白马实测踩到）：
    运行器在"没给 --root-goal-file"时直接把 root_goal 传成 None，
    于是 v3.yaml 的加载器**根本没被调用** ⇒ 明明有权威根目标，
    唤醒却被拒（"根目标缺失"）。
    """
    from ci.v3.wake import load_root_goal

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "v3.yaml").write_text(
        "root_goal:\n"
        "  id: improve_long_term_net_return\n"
        "  metric: net_NAV_CAGR\n"
        "  aspiration: null\n"
        "  account: alpha\n",
        encoding="utf-8")
    monkeypatch.setenv("DSH_V3_ROOT", str(tmp_path))
    got = load_root_goal(None)
    assert got is not None, "v3.yaml 里的根目标必须能读到"
    assert got["id"] == "improve_long_term_net_return"


def test_wake_run_reads_root_goal_without_explicit_file(tmp_path: Path,
                                                       monkeypatch) -> None:
    """回归：运行器不给 --root-goal-file 时也要读到 v3.yaml 的根目标。"""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n  metric: net_NAV_CAGR\n",
        encoding="utf-8")
    monkeypatch.setenv("DSH_V3_ROOT", str(tmp_path))

    budget = tmp_path / "budget.db"
    gw = BudgetGateway(budget)
    gw.set_limit(DAY, 1_000_000)

    p = subprocess.run(
        [sys.executable, "scripts/v3_wake_run.py", "--dry-run",
         "--goals-db", str(tmp_path / "goals.db"),
         "--budget-db", str(budget),
         "--lock-path", str(tmp_path / "run.lock"),
         "--day", DAY],
        cwd=REPO, capture_output=True, text=True, timeout=90,
    )
    out = json.loads(p.stdout.strip().splitlines()[0])
    assert out["woke"] is True, f"应能唤醒：{p.stdout}{p.stderr}"
    assert out["root_goal_id"] == "improve_long_term_net_return"


def test_wake_run_reap_does_not_crash_on_missing_day(tmp_path: Path) -> None:
    """回归（2026-12-12 小白马实测）：reap 步骤不能因为 `day` 未定义而崩。

    实测报错：`cannot access local variable 'day' where it is not associated
    with a value` —— reap 用了 day，但它在后面才被赋值。
    ⇒ reap 失败会打一行 reap_error，但**不能**让整个唤醒失败。
    """
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "v3.yaml").write_text(
        "root_goal:\n  id: improve_long_term_net_return\n", encoding="utf-8")
    budget = tmp_path / "budget.db"
    BudgetGateway(budget).set_limit(DAY, 1_000_000)

    p = subprocess.run(
        [sys.executable, "scripts/v3_wake_run.py", "--dry-run",
         "--goals-db", str(tmp_path / "goals.db"),
         "--budget-db", str(budget),
         "--lock-path", str(tmp_path / "run.lock"),
         "--day", DAY],
        cwd=REPO, capture_output=True, text=True, timeout=90,
        env={**os.environ, "DSH_V3_ROOT": str(tmp_path)},
    )
    assert "reap_error" not in p.stderr, f"reap 不该报错：{p.stderr}"
    out = json.loads(p.stdout.strip().splitlines()[0])
    assert out["woke"] is True
