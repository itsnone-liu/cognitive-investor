"""会话外置状态（checkpoint）：让长任务的进度不被上下文压缩吃掉。

2026-12-07 补 B 体系的会话治理层（CI 专属）。

## 为什么需要

实测（真实 V3 数据）：5 次自主研究的 `summary` 全是"今天没有值得推进的"，
但 payload 里的 `learned` 字段**写满了详实诊断**——

```
ep_418060d6f300  learned = "当前研究目标 gl_c2c717012c 要求对尾盘异常放量过滤阈值
                             进行量化标定，需要在 N≥20 的历史案例中提取统计特征。
                             但现有数据存在两个关键瓶颈：(1) 记忆中的污染案例仅 N=5……
                             (2) 要识别异常放量 bar，需要 ETF 的日内 5 分钟线数据……
                             没有日内数据就无法识别哪些日期存在异常 bar……"
```

⇒ **长任务的诊断信息在摘要层被丢掉了**，只剩一句废话。
这不是模型能力问题，是**状态存放在上下文里**的必然结果——压缩时一起被压掉。

## 核心设计：状态放在会话外

如果 checkpoint 存在会话里，它会随压缩一起被压掉——那就白做了。
所以它必须是**独立文件**，keyed by task/goal。

```
~/.dsh-v3/checkpoints/<task_id>.json
```

写入时机：每步工具调用后（不等回合结束——长任务的中途也要能续）。
读取时机：任务开始时（把上次的进度注入工作集）。

## 存什么

只存**下次能直接用**的东西，不存可以重算的：

| 字段 | 用途 |
|---|---|
| `objective` | 这个任务要做什么 |
| `goal_id` | 属于哪个目标（决定"该不该续"） |
| `steps_done` | 已完成的步骤（按序号） |
| `current_step` | 现在该做第几步 |
| `data_cutoff` | 数据截止日（防止续跑时用了更新的数据而前后不可比） |
| `confirmed_facts` | 已确认的事实（带来源 episode id） |
| `excluded` | **已排除的路径**——省 token 的关键（不再重复试同一个死路） |
| `blocked_on` | 卡在哪（什么能力缺失） |
| `open_questions` | 未解决的问题 |
| `pending_calls` | 已发起但结果未回的工具调用 |
| `token_estimate` | 粗估体积（决定该不该续跑） |

`excluded` 特别重要：实测 5 次研究里有 4 次撞在同一个墙上
（"market_bars 只返回日线"）。如果前一次排除过，下一次就不该再试。

## 为什么不用模型总结

checkpoint 是"有损压缩"，用主模型压会引入模型的自我美化，
也可能漏掉关键细节（正如上面 `learned` 字段被丢的教训）。
所以这里的 checkpoint **由代码维护**（结构化累积），模型只负责填空部分。
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

DEFAULT_DIR = Path.home() / ".dsh-v3" / "checkpoints"


@dataclass
class Checkpoint:
    """一个任务的外置状态。"""

    task_id: str
    objective: str = ""
    goal_id: str = ""
    steps_done: list[str] = field(default_factory=list)
    current_step: int = 0
    data_cutoff: str = ""
    confirmed_facts: list[dict] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    blocked_on: str = ""
    open_questions: list[str] = field(default_factory=list)
    pending_calls: list[dict] = field(default_factory=list)
    token_estimate: int = 0
    updated_at: str = ""

    # ---------------- 序列化 ----------------
    def as_dict(self) -> dict:
        data = asdict(self)
        data["updated_at"] = self.updated_at or datetime.now().isoformat(timespec="seconds")
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Checkpoint":
        known = {f for f in cls.__dataclass_fields__}          # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (data or {}).items() if k in known})

    # ---------------- 累积 ----------------
    def note_done(self, step: str) -> None:
        if step and step not in self.steps_done:
            self.steps_done.append(step)

    def exclude(self, path: str) -> None:
        """记下"这条路走不通"——下次不再试。"""
        if path and path not in self.excluded:
            self.excluded.append(path)

    def confirm(self, fact: str, source: str = "") -> None:
        if not fact:
            return
        entry = {"fact": fact, "source": source}
        if not any(f.get("fact") == fact for f in self.confirmed_facts):
            self.confirmed_facts.append(entry)

    def ask(self, question: str) -> None:
        if question and question not in self.open_questions:
            self.open_questions.append(question)

    def start_call(self, tool: str, args: Any = None, call_id: str = "") -> None:
        self.pending_calls.append({"tool": tool, "args": args, "call_id": call_id})

    def finish_call(self, call_id: str, result_summary: str = "") -> None:
        self.pending_calls = [c for c in self.pending_calls if c.get("call_id") != call_id]
        if result_summary:
            self.note_done(result_summary)

    # ---------------- 渲染 ----------------
    def as_prompt(self, *, max_chars: int = 1200) -> str:
        """渲染成可注入上下文的文本。有界——它本身不能吃掉上下文。"""
        lines: list[str] = []
        if self.objective:
            lines.append(f"任务目标：{self.objective[:120]}")
        if self.data_cutoff:
            lines.append(f"数据截止日：{self.data_cutoff}（续跑时不得使用更新的数据，否则前后不可比）")
        if self.steps_done:
            lines.append("已完成：")
            lines.extend(f"  ✓ {s[:100]}" for s in self.steps_done[-6:])
        if self.current_step:
            lines.append(f"当前该做：第 {self.current_step} 步")
        if self.confirmed_facts:
            lines.append("已确认的事实：")
            lines.extend(f"  · {f['fact'][:110]}"
                         + (f"（{f['source']}）" if f.get("source") else "")
                         for f in self.confirmed_facts[-5:])
        if self.excluded:
            lines.append("已排除（不要再试）：")
            lines.extend(f"  ✗ {s[:100]}" for s in self.excluded[-5:])
        if self.blocked_on:
            lines.append(f"卡点：{self.blocked_on[:160]}")
        if self.open_questions:
            lines.append("未解决：")
            lines.extend(f"  ? {q[:100]}" for q in self.open_questions[-4:])
        if self.pending_calls:
            lines.append("已发起未回：" + "、".join(c.get("tool", "?") for c in self.pending_calls))
        text = "\n".join(lines)
        if len(text) > max_chars:
            # 超长时优先保留"已排除"和"卡点"（最贵的省 token 部分）
            head = "\n".join(lines[:3])
            tail = "\n".join(lines[-6:])
            text = head + "\n…（中间略）\n" + tail
        return text


# ------------------------------------------------------------------ 存储

class CheckpointStore:
    """checkpoint 的文件存储。目录 per-task，一个任务一个文件。"""

    def __init__(self, directory: str | Path = DEFAULT_DIR) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: str) -> Path:
        safe = "".join(c for c in task_id if c.isalnum() or c in "-_") or "unknown"
        return self.dir / f"{safe}.json"

    def load(self, task_id: str) -> Checkpoint | None:
        path = self._path(task_id)
        if not path.exists():
            return None
        try:
            return Checkpoint.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            return None

    def save(self, checkpoint: Checkpoint) -> Path:
        checkpoint.updated_at = datetime.now().isoformat(timespec="seconds")
        path = self._path(checkpoint.task_id)
        # 原子写：崩了不能留下半个文件
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(checkpoint.as_dict(), fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return path

    def delete(self, task_id: str) -> None:
        path = self._path(task_id)
        try:
            path.unlink()
        except OSError:
            pass

    def list_ids(self) -> list[str]:
        return sorted(p.stem for p in self.dir.glob("*.json"))


# ------------------------------------------------------------------ 辅助

def checkpoint_for(goals: Any, task_id: str, *,
                   store: CheckpointStore | None = None) -> Checkpoint | None:
    """从 goals 表取任务信息，构造/加载它的 checkpoint。"""
    store = store or CheckpointStore()
    existing = store.load(task_id)
    task = next((t for t in goals.tasks(limit=500) if t["id"] == task_id), None)
    if task is None:
        return existing
    if existing is None:
        existing = Checkpoint(task_id=task_id, objective=str(task.get("objective") or ""))
    existing.objective = existing.objective or str(task.get("objective") or "")
    existing.goal_id = existing.goal_id or str(task.get("goal_id") or "")
    return existing


def merge_task_checkpoint(task: dict, checkpoint: Checkpoint | None) -> str:
    """把 checkpoint 渲染成能塞进任务 objective 的文本（给旧路径用）。"""
    if checkpoint is None:
        return ""
    body = checkpoint.as_prompt(max_chars=800)
    return f"\n\n# 上轮进度（外置状态）\n{body}" if body else ""
