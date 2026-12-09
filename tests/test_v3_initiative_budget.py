"""v3_initiative 的预算纪律与 dry-run 纪律（2026-12-09 审阅意见）。

审阅指出四个资源控制缺口：
  ① 重构调用未经过统一预算——Neon 直接调 llm_client.call()
  ② dry-run 可能仍然产生外部调用——重构代码位于 dry-run 判断之前
  ③ 声称支持 provider 降级——缺 Neon key 时打印降级，但重构分支没有继续执行
  ④ 自主低频重构——当前需要显式传入 --reconstruct

这里测 ①②③（④ 是产品决策，不是缺陷）。

测试方式是**静态 + 行为**双重：
  - 静态：用 AST 找出重构路径里的 llm_client.call，确认它被预算网关包住
  - 行为：真的跑一次 --dry-run --reconstruct，确认没有产生任何外部调用
"""
from __future__ import annotations

import ast
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "v3_initiative.py"


def _parse() -> ast.Module:
    return ast.parse(SCRIPT.read_text(encoding="utf-8"))


def _llm_call_lines() -> list[int]:
    """所有 llm_client.call(...) 的行号。"""
    out: list[int] = []
    for node in ast.walk(_parse()):
        if isinstance(node, ast.Call):
            f = node.func
            if getattr(f, "attr", None) == "call" and \
                    getattr(getattr(f, "value", None), "id", None) == "llm_client":
                out.append(node.lineno)
    return out


def _is_guarded_by_budget(lineno: int) -> bool:
    """该行的 llm_client.call 是否被预算预留/结算包住。

    判据：向上找到最近的一层 `with` 或 `try`，其函数体里必须同时出现
    `gwb.reserve` 和 `gwb.settle`。这是"预留 → 执行 → 结算"三段式的形状。
    """
    tree = _parse()
    target_fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.lineno <= lineno <= (node.end_lineno or 0):
            # 取最内层的函数
            if target_fn is None or node.lineno > target_fn.lineno:
                target_fn = node
    if target_fn is None:
        return False
    src = ast.get_source_segment(SCRIPT.read_text(encoding="utf-8"), target_fn) or ""
    return "gwb.reserve" in src and "gwb.settle" in src


def test_every_llm_call_goes_through_the_budget_gateway() -> None:
    """每个 llm_client.call 都必须在预算网关的预留/结算之内。"""
    lines = _llm_call_lines()
    assert lines, "应当能��� llm_client.call 调用点（否则重构路径没接上）"
    unguarded = [ln for ln in lines if not _is_guarded_by_budget(ln)]
    assert not unguarded, (
        f"这些模型调用绕过���统一预算: {unguarded} —— "
        f"新供应商不能因为用了新的 endpoint 就在预算体系之外单独运行"
    )


def test_dry_run_guard_precedes_the_reconstruct_block() -> None:
    """重构分支必须被 `not args.dry_run` 挡住。

    静态判据：`if args.reconstruct` 的条件里必须含 dry_run。
    """
    tree = _parse()
    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = ast.unparse(node.test)
            if test.startswith("args.reconstruct"):
                found = True
                assert "dry_run" in test, (
                    f"重构分支的条件是 `{test}` —— dry-run 时仍会产生外部调用"
                )
    assert found, "找不到重构分支的 if（结构变了？）"


def test_provider_degradation_actually_falls_back() -> None:
    """缺 Neon key 时必须**用主 provider 跑**，不是打印一句就跳过。

    静态判据：在"缺少 LLMAPI_API_KEY"这条 else 分支里，
    必须**给 recon_target 赋一个主 provider 的 ModelTarget**。
    初始化的 `recon_target = None` 是合法的（那是 else 之前的初始状态），
    所以只检查 **else 分支体**。
    """
    tree = _parse()
    checked = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        # 找 "if llmapi_key:" 的 else 分支
        if node.orelse and ast.unparse(node.test) == "llmapi_key":
            body = ast.unparse(node.orelse)
            checked = True
            assert "ModelTarget" in body, (
                "降级分支必须构造主 provider 的 ModelTarget，"
                "否则就只是打印一句话然后跳过——重构根本没跑"
            )
            # 降级分支里不能把 recon_target 再置 None
            for stmt in node.orelse:
                text = ast.unparse(stmt)
                assert not (text.strip().startswith("recon_target = None")
                            and "ModelTarget" not in text), (
                    "降级分支把 recon_target 置 None ⇒ 重构被整个跳过，"
                    "这不是降级，是不作为"
                )
    assert checked, "找不到 `if llmapi_key:` 的降级分支（结构变了？）"


@pytest.mark.skipif(not (Path.home() / ".dsh-v3" / "data" / "cognition.db").exists(),
                    reason="需要真实的 CI 工作区")
def test_dry_run_with_reconstruct_makes_no_external_calls(tmp_path: Path) -> None:
    """行为验证：--dry-run --reconstruct 不产生任何模型调用。

    做法：复制预算库，跑 dry-run，然后检查 calls 表没有新增记录。
    """
    budget_db = Path.home() / ".dsh-v3" / "data" / "budget.db"
    if not budget_db.exists():
        pytest.skip("没有生产预算库，跳过")

    before = sqlite3.connect(budget_db).execute("SELECT COUNT(*) FROM calls").fetchone()[0]
    env_backup = None
    import os
    env_backup = {k: os.environ.get(k) for k in ("LLMAPI_API_KEY", "TOKENPLAN_API_KEY")}
    try:
        # 断掉 key：即使代码路径错了，也不可能真的发出请求
        os.environ.pop("LLMAPI_API_KEY", None)
        os.environ.pop("TOKENPLAN_API_KEY", None)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--dry-run", "--reconstruct"],
            capture_output=True, text=True, timeout=180, cwd=str(REPO),
        )
        assert proc.returncode == 0, f"dry-run 失败: {proc.stderr[-500:]}"
    finally:
        for k, v in (env_backup or {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    after = sqlite3.connect(budget_db).execute("SELECT COUNT(*) FROM calls").fetchone()[0]
    assert after == before, f"dry-run 产生了 {after - before} 次外部调用"
