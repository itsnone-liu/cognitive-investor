"""Agent 运行器：有状态、可恢复、可审计的任务循环。

不是"一次长对话"，而是：加载状态 → 组装上下文 → 工具循环 → 落检查点 → 可由下次任务续接。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from ci.agent import prompts
from ci.agent.context import build_context
from ci.cognition.store import CognitionStore
from ci.config import AppConfig
from ci.llm.router import ModelRouter
from ci.tools.registry import ToolBox

RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, task_type TEXT, trade_date TEXT, status TEXT,
  started_at TEXT, finished_at TEXT, step INTEGER, messages_json TEXT,
  error TEXT, model_used TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
  transcript_path TEXT);
"""


class AgentRunner:
    def __init__(self, cfg: AppConfig, router: ModelRouter, cognition: CognitionStore,
                 toolbox: ToolBox, *, max_steps: int = 30):
        self.cfg = cfg
        self.router = router
        self.cog = cognition
        self.toolbox = toolbox
        self.max_steps = max_steps
        self.db = sqlite3.connect(cfg.db_path, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(RUN_SCHEMA)
        self.db.commit()
        self.transcripts = cfg.data_root / "transcripts"
        self.transcripts.mkdir(parents=True, exist_ok=True)

    # ---------------- public ----------------
    def run(self, *, task_type: str, trade_date: str, task_text: str,
            freshness: dict, resume: bool = True) -> dict:
        prior = self._find_open_run(task_type, trade_date) if resume else None
        if prior:
            run_id = prior["id"]
            messages = json.loads(prior["messages_json"])
            start_step = int(prior["step"])
            status_note = f"resume from step {start_step}"
        else:
            run_id = f"{task_type}-{trade_date}-{uuid.uuid4().hex[:8]}"
            context = build_context(cognition=self.cog, broker=self.toolbox.broker,
                                    account_id=self.toolbox.account_id,
                                    trade_date=trade_date, freshness=freshness)
            messages = [
                {"role": "system", "content": prompts.SYSTEM},
                {"role": "user", "content": f"# 当前状态\n\n{context}\n\n---\n\n{task_text}"},
            ]
            start_step = 0
            status_note = "fresh start"
            self._insert_run(run_id, task_type, trade_date, messages)

        steps_used = 0
        last_model = ""
        pt = ct = 0
        try:
            for step in range(start_step, self.max_steps):
                comp, _records = self.router.complete(
                    messages, self.toolbox.schemas(), task_id=run_id, step=f"s{step}")
                last_model = f"{comp.model}"
                pt += comp.prompt_tokens
                ct += comp.completion_tokens
                steps_used = step + 1

                assistant_msg: dict = {"role": "assistant", "content": comp.text or ""}
                if comp.tool_calls:
                    assistant_msg["tool_calls"] = [
                        {"id": tc.id, "type": "function",
                         "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                        for tc in comp.tool_calls
                    ]
                messages.append(assistant_msg)

                if not comp.tool_calls:
                    self._checkpoint(run_id, messages, steps_used, "done", last_model, pt, ct)
                    self._write_transcript(run_id, messages)
                    return {"run_id": run_id, "status": "done", "steps": steps_used,
                            "final": comp.text, "model": last_model}

                for tc in comp.tool_calls:
                    args = tc.parse()
                    result = self.toolbox.call(tc.name, args)
                    messages.append({
                        "role": "tool", "tool_call_id": tc.id,
                        "content": json.dumps(result, ensure_ascii=False)[:12000],
                    })
                self._checkpoint(run_id, messages, steps_used, "running", last_model, pt, ct)

            self._checkpoint(run_id, messages, steps_used, "step_limit", last_model, pt, ct)
            self._write_transcript(run_id, messages)
            return {"run_id": run_id, "status": "step_limit", "steps": steps_used,
                    "final": "", "model": last_model,
                    "note": f"达到最大步数 {self.max_steps}，任务未完成；下次可续跑"}
        except Exception as exc:  # noqa: BLE001
            self._checkpoint(run_id, messages, steps_used, "error", last_model, pt, ct,
                             error=f"{type(exc).__name__}: {exc}")
            self._write_transcript(run_id, messages)
            raise

    # ---------------- internals ----------------
    def _insert_run(self, run_id: str, task_type: str, trade_date: str,
                    messages: list[dict]) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO runs(id,task_type,trade_date,status,started_at,step,messages_json,"
                "error) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, task_type, trade_date, "running", _now(), 0,
                 json.dumps(messages, ensure_ascii=False), None))

    def _checkpoint(self, run_id: str, messages: list[dict], step: int, status: str,
                    model: str = "", pt: int = 0, ct: int = 0, error: str = "") -> None:
        with self.db:
            self.db.execute(
                "UPDATE runs SET status=?, step=?, messages_json=?, model_used=?,"
                " prompt_tokens=?, completion_tokens=?, error=?, finished_at=?"
                " WHERE id=?",
                (status, step, json.dumps(messages, ensure_ascii=False), model, pt, ct,
                 error or None, _now() if status in ("done", "error", "step_limit") else None,
                 run_id))

    def _find_open_run(self, task_type: str, trade_date: str) -> sqlite3.Row | None:
        # step_limit 也算"未完成"，可以续跑；done/error 不续跑。
        return self.db.execute(
            "SELECT * FROM runs WHERE task_type=? AND trade_date=?"
            " AND status IN ('running','step_limit')"
            " ORDER BY started_at DESC LIMIT 1", (task_type, trade_date)).fetchone()

    def _write_transcript(self, run_id: str, messages: list[dict]) -> None:
        path = self.transcripts / f"{run_id}.json"
        path.write_text(json.dumps(messages, ensure_ascii=False, indent=1), encoding="utf-8")
        with self.db:
            self.db.execute("UPDATE runs SET transcript_path=? WHERE id=?", (str(path), run_id))

    def runs(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT id,task_type,trade_date,status,step,model_used,prompt_tokens,"
            "completion_tokens,error,started_at,finished_at FROM runs"
            " ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")