"""包装 stock-selector-v2 的决策栈（decide）。

为什么用子进程而不是直接 import：
  本机 Python 环境是坏的 —— 项目 .venv 是 py3.10+pandas2.0.3（代码要 "ME" 频度，
  需 pandas>=2.2），系统 python3 的 pandas 二进制与 numpy 不兼容。唯一能跑的是
  hermes venv（py3.11 + pandas 3.0.2）。因此固定解释器 + 子进程隔离，
  并在启动时自检；失败要显式报错，绝不静默返回空。
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

PROJECT = Path(os.environ.get("CI_SELECTOR_PROJECT", "/root/project/workspace/stock-selector-v2"))
INTERP = os.environ.get("CI_SELECTOR_PYTHON", "/root/.hermes/hermes-agent/venv/bin/python3")
TIMEOUT_S = float(os.environ.get("CI_SELECTOR_TIMEOUT", "120"))


class DecisionError(RuntimeError):
    pass


def selfcheck() -> dict:
    """确认解释器与依赖可用。"""
    code = "import pandas, numpy, sys; print(sys.version.split()[0], pandas.__version__, numpy.__version__)"
    try:
        out = subprocess.run([INTERP, "-c", code], capture_output=True, text=True,
                             timeout=60)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "interpreter": INTERP, "error": repr(exc)}
    if out.returncode != 0:
        return {"ok": False, "interpreter": INTERP, "stderr": out.stderr[-500:]}
    major = out.stdout.split()
    ok = bool(major) and major[0].startswith("3.1") and tuple(
        int(x) for x in major[1].split(".")[:2]) >= (2, 2)
    return {"ok": ok, "interpreter": INTERP, "versions": out.stdout.strip(),
            "project": str(PROJECT)}


def decide(code: str, asof: str | None = None, *, use_capital_context: bool = False,
           timeout_s: float | None = None) -> dict:
    if not PROJECT.exists():
        raise DecisionError(f"stock-selector project missing: {PROJECT}")
    cmd = [INTERP, "-m", "stock_selector.cli", "decide", "--code", str(code).zfill(6)]
    if asof:
        cmd += ["--asof", asof]
    if not use_capital_context:
        cmd += ["--no-context"]

    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT / "src")
    env.pop("PYTHONHOME", None)

    try:
        proc = subprocess.run(cmd, cwd=str(PROJECT), capture_output=True, text=True,
                              timeout=timeout_s or TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired as exc:
        raise DecisionError(f"decide timed out after {timeout_s or TIMEOUT_S}s for {code}") from exc

    if proc.returncode != 0:
        raise DecisionError(
            f"decide failed rc={proc.returncode} for {code}: "
            f"{(proc.stderr or proc.stdout)[-800:]}")
    text = proc.stdout.strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DecisionError(f"decide returned non-JSON for {code}: {text[:400]}") from exc

    return {
        "source": "stock-selector-v2:decide",
        "code": str(code).zfill(6),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "payload": payload,
    }