r"""Alpha 的**活动状态**（R2）——它自己的，不是权威状态。

## 归属（用户 2026-12-12 的划分）

| 状态 | 控制主体 |
|---|---|
| 根目标、交易规则 | 用户 |
| 资源额度、权限范围 | 用户 |
| 派生目标体系 | Alpha |
| 下一次活动时间及条件 | Alpha |
| 工作状态、交接内容 | Alpha |
| 实际启动进程、运行锁、资源检查 | Runtime |

Alpha 决定自己什么时候需要再次思考，Runtime 负责在适当的时候启动认知活动。
Runtime **不审批** Alpha 选择的唤醒时间，也**不判断**它提出的唤醒理由是否有价值——
只检查实际运行是否满足外部权威约束（权限、额度、运行锁）。

## 为什么不经过账本服务

唤醒意图、Run 身份、交接内容都是 **Alpha 自己的**状态，不是权威状态。
⇒ 放在 Alpha 自己的工作空间（`D:\dsh\alpha\work`），程序只读执行。

## 三个文件（不建库）

| 文件 | 用途 |
|---|---|
| `run.json` | 当前 Run 的身份与状态 |
| `next_wake.json` | 下一次活动意图 |
| `checkpoint.md` | 交接内容（复用 `ci/v3/checkpoint.py` 的结构） |
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CONTINUATIONS = ("continue", "new_session", "end")


@dataclass
class WakeIntent:
    """Alpha 的下一次活动意图。

    ⚠️ **这是参考，不是任务指令**（用户 2026-12-12）：
    > 下一次醒来以后，Alpha 可能发现环境已经改变，原来的研究不再有价值，
    > 于是选择其他方向。这应该是允许的。
    """

    wake_at: str = ""
    reason: str = ""
    continuation: str = "continue"
    run_id: str = ""
    created_at: str = ""
    intent_id: str = ""
    kind: str = "research"

    @classmethod
    def make(cls, *, wake_at: str = "", reason: str = "",
               continuation: str = "continue", run_id: str = "",
               delay_seconds: int | None = None, intent_id: str = "",
               kind: str = "research") -> "WakeIntent":
        """造一个意图。`delay_seconds` 是**相对延迟**（比绝对时间好用）。

        ⚠️ 时区：本地时间（Asia/Shanghai），带偏移量存，
        避免跨时区/夏令时算错。routine 是局部履约，不决定根层面的休止。
        """
        if kind not in ("routine", "research", "global"):
            raise ValueError("kind 只能是 routine / research / global")
        if continuation not in CONTINUATIONS:
            raise ValueError(f"continuation 只能是 {CONTINUATIONS}")
        now = datetime.now().astimezone()
        if not wake_at and delay_seconds is not None:
            wake_at = (now + timedelta(seconds=delay_seconds)).isoformat()
        return cls(wake_at=wake_at, reason=reason, continuation=continuation,
                   run_id=run_id, created_at=now.isoformat(timespec="seconds"),
                   intent_id=intent_id or ("wi_" + uuid.uuid4().hex[:12]), kind=kind)

    def to_dict(self) -> dict[str, Any]:
        return {"wake_at": self.wake_at, "reason": self.reason,
                "continuation": self.continuation, "run_id": self.run_id,
                "created_at": self.created_at, "intent_id": self.intent_id,
                "kind": self.kind}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WakeIntent":
        return cls(wake_at=str(data.get("wake_at") or ""),
                   reason=str(data.get("reason") or ""),
                   continuation=str(data.get("continuation") or "continue"),
                   run_id=str(data.get("run_id") or ""),
                   created_at=str(data.get("created_at") or ""),
                   intent_id=str(data.get("intent_id") or ""),
                   kind=("routine" if data.get("kind") == "legacy" or str(data.get("intent_id") or "").startswith("legacy-")
                         else str(data.get("kind") or "research")))

    def due(self, now: datetime | None = None) -> bool:
        """到了唤醒时间吗。

        ⚠️ **没有意图 = 永不唤醒**（由外部保底机制兜底）。
        """
        if not self.wake_at:
            return False
        moment = now or datetime.now().astimezone()
        try:
            when = datetime.fromisoformat(self.wake_at)
        except ValueError:
            return False
        # ⚠️ **两边必须同为 naive 或同为 aware**，否则比较会抛
        #    TypeError（offset-naive vs offset-aware）。
        #    `wake_at` 可能来自 ISO 串（带不带时区都可能），
        #    `now` 也可能来自 naive 的 datetime.now()。
        if when.tzinfo is None and moment.tzinfo is not None:
            when = when.replace(tzinfo=moment.tzinfo)
        elif when.tzinfo is not None and moment.tzinfo is None:
            moment = moment.replace(tzinfo=when.tzinfo)
        return moment >= when

    def is_valid(self) -> bool:
        return self.continuation in CONTINUATIONS


@dataclass
class RunState:
    """当前**活动**（Run）的身份与状态。

    ## Run vs Session

    用户 2026-12-12：
    > Run 是一个相对完整的自主活动过程。
    > Session 是这个活动过程中的临时认知空间。
    > 一个 Run 可以跨越多个 Session，也可以中途休眠，
    > 在条件满足之后继续。

    ⇒ `run_id` 在 Session 之间**不变**；`session_id` 每个 Session 换一个。
    """

    run_id: str
    session_id: str = ""
    started_at: str = ""
    updated_at: str = ""
    status: str = "active"
    note: str = ""
    #: 上次真正醒来的时间（保底间隔用它算）
    last_wake_at: str = ""
    #: 本次醒来**怎么接续**（continue / new_session / end）
    continuation: str = "end"
    #: session_id 是否来自可核验来源（stdout-json / 显式传入 / DSH 回报）。
    #: 按 mtime 扫描猜出来的 ID 记 False —— 不得作为后续 continue 恢复的权威依据。
    session_id_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "note": self.note,
            "last_wake_at": self.last_wake_at,
            "continuation": self.continuation,
            "session_id_verified": bool(self.session_id_verified),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunState":
        return cls(
            run_id=str(data.get("run_id") or ""),
            session_id=str(data.get("session_id") or ""),
            started_at=str(data.get("started_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            status=str(data.get("status") or "active"),
            note=str(data.get("note") or ""),
            last_wake_at=str(data.get("last_wake_at") or ""),
            continuation=str(data.get("continuation") or "end"),
            session_id_verified=bool(data.get("session_id_verified", True)),
        )


class ActivityStore:
    r"""Alpha 活动状态的**文件存储**（R2 第一版：几个文件，不建库）。

    ## 为什么是文件

    用户 2026-12-12：
    > 第一版甚至可以只使用几个持久化文件，不需要再建数据库。

    ## 位置

    默认在 Alpha 自己的活动空间（`D:\dsh\alpha\work`）——
    这是 **Alpha 自己的状态**，不是权威状态 ⇒ 不经过账本服务。
    """

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    # ---------------- 路径 ----------------

    @property
    def run_path(self) -> Path:
        return self.dir / "run.json"

    @property
    def wake_path(self) -> Path:
        return self.dir / "next_wake.json"

    @property
    def intents_path(self) -> Path:
        return self.dir / "wake_intents.json"

    @property
    def checkpoint_path(self) -> Path:
        return self.dir / "checkpoint.md"

    @property
    def checkpoint_meta_path(self) -> Path:
        return self.dir / "checkpoint.meta.json"

    @property
    def sessions_path(self) -> Path:
        """Session 历史（P1-B 最小会话网络）：一行一次活动，append-only。"""
        return self.dir / "session_log.jsonl"

    def events_path(self) -> Path:
        """外部激活事件（用户消息等）在 Alpha 工作空间里的落点。"""
        return self.dir / "external_events.jsonl"

    # ---------------- 外部激活事件 ----------------

    def append_event(self, *, kind: str, text: str, source: str = "",
                     ref: str = "", continuation: str = "",
                     message_id: str = "") -> dict[str, Any]:
        """记一条**外部激活事件**（用户消息、观察者通知……）。

        ⚠️ 这是**激活事件**，不是**任务指令**：
        它只说明"外面有东西变了，值得再看一眼"，
        **不规定** Alpha 该做什么、往哪走。

        ⇒ Alpha 醒来后可以采纳、可以忽略、也可以判定当前环境变了而改方向。

        `continuation`（可选）：外部激活方**希望**怎么接续
        （continue / new_session / end）。只是**参考**——
        Alpha 自己仍然可以改（用户 2026-12-12：
        "之前 Alpha 设置的唤醒理由只是下一次认知活动的参考，
        不是不可改变的任务指令"）。
        """
        # ⚠️ **稳定的 id**（2026-12-13 审阅指出）：
        #    之前用**秒级时间戳**做消费标识 ⇒ 同一秒内的多条消息
        #    会一起被标记消费（其中一条可能根本没被模型看到）。
        # ⇒ id = message_id（飞书原始 ID，去重天然可靠），
        #    没有就用内容哈希 + 微秒时间戳。
        _mid = message_id or ref
        if not _mid:
            _mid = uuid.uuid4().hex
        rec = {"id": _mid,
               "message_id": message_id,
               "kind": kind, "text": text, "source": source, "ref": ref,
               "continuation": continuation,
               "at": datetime.now().isoformat(timespec="microseconds"),
               "consumed_at": ""}
        # ⚠️ **追加，不重写**（2026-12-13 审阅指出）：
        #    之前消费事件时 read_text → 改 → write_text **重写整个文件**；
        #    若此刻飞书桥恰好追加了一条新消息 ⇒ **那条消息被抹掉**。
        # ⇒ 这里只 append（单行写，Windows 上足够原子）。
        with self.events_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec

    def pending_events(self, limit: int = 20) -> list[dict[str, Any]]:
        """还没被消费的外部事件。"""
        path = self.events_path()
        if not path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not rec.get("consumed_at"):
                out.append(rec)
            if len(out) >= limit:
                break
        return out

    def consume_events(self, ids: list[str]) -> int:
        """标记事件已消费（**模型确实看到了**之后才调用）。

        ⚠️ **不要重写整个文件**（2026-12-13 审阅指出）：
        之前的实现是 read_text → 改 → write_text，
        若此刻飞书桥恰好追加了一条新消息 ⇒ **那条消息被抹掉**。

        ⇒ 改成**行级就地改写**：只重写**命中的那几行**，
        且用 **append + 读全部 → 写临时文件 → 原子替换** 的方式，
        但**先重新读一次**（避免用陈旧的快照覆盖新追加的行）。

        ⇒ 仍然有一个窄窗口（读→写之间桥又追加）。
        完全消除它需要 append-only + 墓碑文件（消费记录单独存），
        那是更大的改动 ⇒ **观察期不做**，但先把窗口收窄。
        """
        if not ids:
            return 0
        path = self.events_path()
        if not path.exists():
            return 0
        ids = set(ids)
        now = datetime.now().isoformat(timespec="seconds")
        n = 0
        # 先读一次（最新），再决定改哪些行
        lines = path.read_text(encoding="utf-8").splitlines()
        out: list[str] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                out.append(line)
                continue
            # ⚠️ 优先按 **id** 匹配；没有 id 才回退到 at
            if rec.get("id") in ids or (
                    not rec.get("id") and rec.get("at") in ids):
                if not rec.get("consumed_at"):
                    rec["consumed_at"] = now
                    n += 1
            out.append(json.dumps(rec, ensure_ascii=False))
        # ⚠️ 写回前**再读一次**，把期间新增的行补回来（收窄并发窗口）
        #    ⚠️ 按 **id** 判断"是不是新行"——
        #       若按原始行文本比对，被消费的行（内容已改）会被当成"新行"补回去
        #       ⇒ **消费被撤销**（实测踩到）。
        try:
            current = path.read_text(encoding="utf-8").splitlines()
            seen_ids: set[str] = set()
            for ln in out:
                try:
                    seen_ids.add(str(json.loads(ln).get("id") or ""))
                except json.JSONDecodeError:
                    pass
            for ln in current:
                if not ln.strip():
                    continue
                try:
                    lid = str(json.loads(ln).get("id") or "")
                except json.JSONDecodeError:
                    lid = ""
                if lid and lid in seen_ids:
                    continue          # 已处理（含刚被消费的）
                if any(ln == o for o in out):
                    continue          # 逐字相同的行
                out.append(ln)      # 期间新增 ⇒ 补回来
        except OSError:
            pass
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return n

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def load_run(self) -> RunState | None:
        try:
            raw = self.run_path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        try:
            return RunState.from_dict(data)
        except (TypeError, ValueError):
            return None

    def save_run(self, state: RunState) -> None:
        atomic_write(self.run_path, json.dumps(
            state.to_dict(), ensure_ascii=False, indent=2))

    # ---------------- 唤醒意图 ----------------

    def load_wake(self) -> WakeIntent | None:
        try:
            raw = self.wake_path.read_text(encoding="utf-8")
            return WakeIntent.from_dict(json.loads(raw))
        except (OSError, ValueError):
            return None

    def save_wake(self, intent: WakeIntent) -> None:
        atomic_write(self.wake_path, json.dumps(
            intent.to_dict(), ensure_ascii=False, indent=2))

    def clear_wake(self) -> None:
        try:
            self.wake_path.unlink()
        except OSError:
            pass
    def load_intents(self) -> list[WakeIntent]:
        """All independent appointments. Legacy next_wake remains readable."""
        if not self.intents_path.exists():
            old = self.load_wake()
            if old is not None and old.is_valid():
                old.intent_id = "legacy-" + old.created_at
                old.kind = old.kind or "routine"
                return [old]
            return []
        try:
            rows = json.loads(self.intents_path.read_text(encoding="utf-8-sig"))
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                return []
            parsed = [WakeIntent.from_dict(r) for r in rows if isinstance(r, dict)]
            changed = False
            for old in parsed:
                if not old.intent_id:
                    old.intent_id = "wi_" + uuid.uuid4().hex[:12]
                    changed = True
                if not old.kind:
                    old.kind = "research"
                    changed = True
            if changed and parsed:
                self.save_intents(parsed)
            return parsed
        except (OSError, ValueError, TypeError):
            return []

    def save_intents(self, intents: list[WakeIntent]) -> None:
        atomic_write(self.intents_path, json.dumps(
            [i.to_dict() for i in intents if i.is_valid()], ensure_ascii=False, indent=2))

    def upsert_intent(self, intent: WakeIntent) -> WakeIntent:
        rows = self.load_intents()
        if not intent.intent_id:
            intent = WakeIntent.from_dict({**intent.to_dict(), "intent_id": "wi_" + uuid.uuid4().hex[:12]})
        row = next((i for i in rows if i.intent_id == intent.intent_id), None)
        if row:
            rows[rows.index(row)] = intent
        else:
            rows.append(intent)
        # Persist all old appointments before removing the legacy single file.
        self.save_intents(rows)
        if self.wake_path.exists():
            self.clear_wake()
        return intent

    def remove_intent(self, intent_id: str, *, wake_at: str = "") -> bool:
        rows = self.load_intents()
        found = next((i for i in rows if i.intent_id == intent_id), None)
        if found is None or (wake_at and found.wake_at != wake_at):
            return False
        rows.remove(found)
        self.save_intents(rows)
        if intent_id.startswith("legacy-"):
            self.clear_wake()
        return True

    # ---------------- Session 历史（P1-B） ----------------
    #
    # 方案 §5.2：Session 记录 session_id、Run 归属、上一个 Session、生命周期、
    # 交接引用。这里只追加不重写（与 activity_log.jsonl 同风格的轻量投影），
    # 原始 transcript 仍在 DSH 会话目录里，不复制正文。

    def record_session(self, *, run_id: str, session_id: str,
                       previous_session: str = "", continuation: str = "",
                       source: str = "", rc: Any = None, status: str = "ended",
                       model: str = "", note: str = "",
                       goals: list[str] | None = None,
                       event: str = "end") -> dict[str, Any]:
        rec = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "event": event,                 # start | end（生命周期事件，P1-B-R）
            "run_id": run_id or "",
            "session_id": session_id or "",
            "previous_session": previous_session or "",
            "continuation": continuation or "",
            "source": source or "",
            "rc": rc,
            "status": status,
            "model": model or "",
            "note": note or "",
            # P1-B-R：Run/Session ↔ 目标 的稳定引用（只存 id，不复制目标正文）
            "goals": list(goals or []),
        }
        # 可选字段：能识别出模型时（profile 配置 / 调用侧给）记下来；
        # 读不到就写空串——不把 unknown 伪造成具体模型。
        with self.sessions_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def load_sessions(self, run_id: str = "", limit: int = 200) -> list[dict[str, Any]]:
        """Session 历史（坏行跳过，不抛）。可按 run_id 过滤。"""
        out: list[dict[str, Any]] = []
        try:
            lines = self.sessions_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return out
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if run_id and str(row.get("run_id") or "") != run_id:
                continue
            out.append(row)
        return out[-limit:] if limit and limit > 0 else out

    # ---------------- 交接 ----------------

    def checkpoint_health(self, expect_run_id: str = "") -> dict[str, Any]:
        """检查点是否可信（E10：损坏/缺失要显式识别，不伪造进度）。

        checkpoint.md 是 Alpha 自己写的自由文本；这里只做**存在性与完整性**
        判定（记录过元数据后比对 sha256）。«changed» 不等于损坏——Alpha 可能
        在外部编辑过；只有明确读不到/空文件/元数据不一致时标出。
        """
        p = self.checkpoint_path
        out: dict[str, Any] = {"present": p.exists(), "chars": 0, "sha256": "",
                               "status": "missing", "reason": ""}
        try:
            text = p.read_text(encoding="utf-8") if p.exists() else ""
        except OSError as exc:                       # noqa: BLE001
            out["status"] = "unreadable"
            out["reason"] = str(exc)
            return out
        out["chars"] = len(text)
        out["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if not p.exists():
            return out
        if not text.strip():
            out["status"] = "empty"
            return out
        try:
            meta = json.loads(self.checkpoint_meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out["status"] = "ok"            # 无元数据 ⇒ 按原文可用
            return out
        want = str(meta.get("sha256") or "")
        out["meta_run_id"] = str(meta.get("run_id") or "")
        out["meta_session_id"] = str(meta.get("session_id") or "")
        if want and want != out["sha256"]:
            out["status"] = "changed"
            out["reason"] = f"元数据 sha={want[:12]} 与当前 {out['sha256'][:12]} 不一致"
            return out
        # 归属隔离：交接写于另一个 Run ⇒ 新 Run 不应把它当作自己的交接
        if expect_run_id and out["meta_run_id"] and out["meta_run_id"] != expect_run_id:
            out["status"] = "other_run"
            out["reason"] = f"交接属于 {out['meta_run_id']}，当前 Run 是 {expect_run_id}"
            return out
        out["status"] = "ok"
        return out

    def load_checkpoint(self) -> str:
        try:
            return self.checkpoint_path.read_text(encoding='utf-8')
        except OSError:
            return ''

    def save_checkpoint(self, text, *, run_id: str = "", session_id: str = ""):
        body = text or ''
        atomic_write(self.checkpoint_path, body)
        try:
            run = self.load_run()
            atomic_write(self.checkpoint_meta_path, json.dumps(
                {"at": datetime.now().isoformat(timespec="seconds"),
                 "chars": len(body),
                 "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                 # 绑定归属（P0-R）：交接属于哪个 Run/Session，防止新 Run 误用旧交接
                 "run_id": run_id or (run.run_id if run else ""),
                 "session_id": session_id or (run.session_id if run else "")},
                ensure_ascii=False, indent=2))
        except OSError:
            pass


def atomic_write(path: Path, text: str) -> None:
    """原子写：崩了不能留下半个文件。

    ⚠️ 交接文件与唤醒意图都可能被**读到一半**——
    先写临时文件再 rename ⇒ 读到的永远是完整的旧版或完整的新版。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)



class RunController:
    """Runtime 侧的活动控制：**只执行，不审批**。

    ## 边界（用户 2026-12-12）

    > Runtime 不应审批 Alpha 选择的唤醒时间，
    > 也不应判断它提出的唤醒理由是否有价值。
    > 只需要检查实际运行是否满足外部权威约束。
    """

    # ⇒ 本类**不**判断 Alpha 的选择对不对，只管执行与边界。


    def __init__(self, store: ActivityStore) -> None:
        self.store = store

    def due_intent(self, now: datetime | None = None) -> WakeIntent | None:
        """当前**到期**的唤醒意图（没有则 None）。

        ⚠️ **没有到期就不启动任何认知活动**——
        「定期检查文件」≠「定期唤醒大模型」。
        """
        intent = self.store.load_wake()
        if intent is None or not intent.is_valid():
            return None
        return intent if intent.due(now) else None

    def decide(self, *, now: datetime | None = None,
               fallback_minutes: int = 0,
               max_sleep_minutes: int = 0,
               budget_remaining: float = 0) -> dict[str, Any]:
        """**该不该现在开始一次认知活动**？

        ⚠️ 三种情形：
        ① 有到期的唤醒意图 ⇒ 启动（**不审批**它的时间与理由）
        ② 没到期 ⇒ **不启动**（Alpha 明确安排了就别打扰它）
        ③ 没有任何意图且超过保底间隔 ⇒ 启动（防失活）
        """

        moment = now or datetime.now()
        intent = self.store.load_wake()

        # ⓪ **外部激活事件**（用户消息等）⇒ 启动
        #    ⚠️ 它是**激活事件**，不是任务指令：
        #    只说明"外面有东西变了，值得再看一眼"。
        #    ⇒ Alpha 醒来后可以采纳、可以忽略、可以改方向。
        #    ⚠️ 但**不能打断进行中的活动**——那是 Runtime 的运行锁管的，
        #    这里只决定"要不要起一次新的"。
        events = self.store.pending_events()
        if events:
            return {"start": True, "reason": "external_event",
                    "events": events,
                    "continuation": "resume"}

        intents = self.store.load_intents()
        due_intents = sorted((i for i in intents if i.is_valid() and i.due(moment)),
                             key=lambda i: i.wake_at)
        if due_intents:
            chosen = due_intents[0]
            return {"start": True, "reason": "wake_intent_due",
                    "intent": chosen.to_dict(), "intent_id": chosen.intent_id,
                    "kind": chosen.kind, "due_intents": len(due_intents),
                    "due_intents_list": [i.to_dict() for i in due_intents],
                    "continuation": chosen.continuation}

        # ① 有到期意图 ⇒ 启动（不审批时间与理由）——legacy only if no new log
        if not intents and intent is not None and intent.is_valid() and intent.due(moment):
            return {"start": True, "reason": "wake_intent_due",
                    "intent": intent.to_dict(),
                    "continuation": intent.continuation}

        # ② 有意图但没到期
        #    ⚠️ 2026-12-14 用户要求：额度没耗尽就不该长期闲着。
        #    给"自己排的睡眠"设上限；超上限且当日额度还有剩余 ⇒ 提前唤醒。
        #    额度耗尽后照旧尊重意图（没额度就不该空转）。
        if intents or (intent is not None and intent.is_valid()):
            if not intents or not any(i.is_valid() for i in intents):
                intents = [intent] if intent is not None and intent.is_valid() else []
            if max_sleep_minutes > 0 and budget_remaining > 0:
                # ⚠️ 2026-12-15 修：先看"距上次唤醒多久"。
                # 没有这个冷却，max_sleep 会在每轮结束后立刻再次触发
                # ⇒ 变成每分钟一轮的空转（实测 7 小时 171 轮、62M token）。
                run = self.store.load_run()
                last = getattr(run, "last_wake_at", "") if run else ""
                age_min = None
                if last:
                    try:
                        prev = datetime.fromisoformat(str(last))
                        if prev.tzinfo is not None and moment.tzinfo is None:
                            prev = prev.astimezone().replace(tzinfo=None)
                        elif moment.tzinfo is not None and prev.tzinfo is None:
                            prev = prev.replace(tzinfo=moment.tzinfo)
                        age_min = (moment - prev).total_seconds() / 60.0
                    except ValueError:
                        age_min = None
                if age_min is None or age_min >= max_sleep_minutes:
                    root_wake = [i for i in intents if i.kind in ("research", "global")]
                    selected = min(root_wake, key=lambda i: i.wake_at) if root_wake else None
                    if selected is None:
                        return {"start": True, "reason": "root_review",
                                "sleep_minutes": round(age_min or 0.0, 1),
                                "continuation": "new_session"}
                    try:
                        when = datetime.fromisoformat(str(selected.wake_at))
                        if when.tzinfo is not None and moment.tzinfo is None:
                            when = when.astimezone().replace(tzinfo=None)
                        elif moment.tzinfo is not None and when.tzinfo is None:
                            when = when.replace(tzinfo=moment.tzinfo)
                        sleep_min = (when - moment).total_seconds() / 60.0
                    except ValueError:
                        sleep_min = 0.0
                    if sleep_min > max_sleep_minutes:
                        return {"start": True, "reason": "max_sleep",
                                "intent": selected.to_dict(), "intent_id": selected.intent_id,
                                "sleep_minutes": round(sleep_min, 1),
                                "continuation": "new_session"}
                else:
                    return {"start": False, "reason": "max_sleep_cooldown",
                            "age_minutes": round(age_min, 1),
                            "cooldown_minutes": max_sleep_minutes}
            upcoming = sorted(intents, key=lambda i: i.wake_at)
            return {"start": False, "reason": "wake_intent_not_due",
                    "wake_at": upcoming[0].wake_at if upcoming else intent.wake_at,
                    "intent_id": upcoming[0].intent_id if upcoming else ""}

        # ③ 没意图 ⇒ 正常启动（Alpha 没说要等，那就照常干活）
        #    ⚠️ `fallback_minutes` 是**保底间隔**：它限制的是
        #    「没有意图时多久可以起一次」，**不是**「要不要起」。
        if fallback_minutes <= 0:
            return {"start": True, "reason": "no_intent",
                    "continuation": "end"}
        run = self.store.load_run()
        last = getattr(run, "last_wake_at", "") if run else ""
        if last:
            try:
                prev = datetime.fromisoformat(last)
            except ValueError:
                prev = None
            if prev is not None:
                age = (moment - prev).total_seconds() / 60.0
                if age < fallback_minutes:
                    return {"start": False, "reason": "fallback_not_due",
                            "age_minutes": round(age, 1)}
        return {"start": True, "reason": "fallback",
                "continuation": "end"}

