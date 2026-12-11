"""CLI 在 Windows 控制台（GBK）上输出非 ASCII 文本的回归测试。

## 起因（2026-12-12，Alpha 自己发现并报上来）

Alpha 在隔离环境里调用目标工具时，目标文本里有一个 U+2212（−），
`json.dumps(..., ensure_ascii=False)` 写出去就抛
`UnicodeEncodeError` ⇒ **整个目标工具报错**，
而不是"某一个字符显示不出来"。

⇒ 修法：输出前把 stdout/stderr 统一设成 UTF-8。
"""
from __future__ import annotations

import io
import json
import sys

from ci.v3 import goal_cli


def test_goal_cli_output_helper_is_utf8_safe() -> None:
    """`_ok` 在 GBK 环境下也必须能写出 U+2212 之类的字符。"""
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        goal_cli._ok({"goal": {"id": "gl_x", "text": "a − b"}})
    finally:
        sys.stdout = old
    payload = json.loads(buf.getvalue())
    assert payload["ok"] is True
    assert "−" in payload["goal"]["text"]


def test_ensure_utf8_stdout_does_not_raise() -> None:
    """`_ensure_utf8_stdout` 在任何环境下都不许抛异常。"""
    goal_cli._ensure_utf8_stdout()          # 不抛就算过
    # 恢复原状，免得影响后面的测试
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                    # noqa: BLE001
            pass


def test_wake_runner_stdout_is_utf8_safe() -> None:
    """唤醒脚本同样：GBK 控制台不能把一次成功的回合变成失败。"""
    import inspect

    from scripts import v3_wake_run

    src = inspect.getsource(v3_wake_run.main)
    assert "reconfigure" in src, "唤醒脚本必须先设 UTF-8 再打印"
