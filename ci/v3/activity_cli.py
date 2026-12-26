"""Alpha 活动状态的 CLI（R2）——Alpha 通过它表达自己的活动意图。

## 边界

> Alpha 可以自行生成、修改或取消唤醒意图。
> Runtime 读取的是数据，而不是执行其中的命令。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from ci.v3.activity import ActivityStore, RunState, WakeIntent


def _dir() -> Path:
    env = os.environ.get("CI_ACTIVITY_DIR")
    if env:
        return Path(env)
    return Path.home() / ".dsh-v3" / "activity"


def _out(obj: dict) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    return 0


def _cmd_sleep(args, store) -> int:
    """Append/update an independent appointment, never overwrite unrelated ones."""
    old = next((i for i in store.load_intents() if i.intent_id == args.intent_id), None)
    intent = WakeIntent.make(
        wake_at=args.at or (old.wake_at if old else ""), delay_seconds=args.delay_seconds,
        reason=args.reason or (old.reason if old else ""), continuation=args.continuation,
        intent_id=args.intent_id, kind=args.kind or (old.kind if old else "research"),
        run_id=args.run_id or (old.run_id if old else ""),
    )
    store.upsert_intent(intent)
    return _out({"ok": True, "intent": intent.to_dict(),
                 "intents": len(store.load_intents())})


def _cmd_wake_now(args, store) -> int:
    if args.id:
        ok = store.remove_intent(args.id)
        return _out({"ok": ok, "cancelled": args.id})
    store.clear_wake()
    # Explicit global cancellation is separate from clearing the legacy file.
    rows = store.load_intents()
    store.save_intents([])
    return _out({"ok": True, "cancelled": len(rows), "global_cancelled": True})


def _context_from_projcache(session_id: str) -> dict:
    """读 DSH 的会话投影缓存（session_projcache）里的上下文/用量指标（P1-C 状态感知）。

    来源：`DSH_HOME/storages/session_projcache/sessions/<session_id>.json`
    （DSH 自己写的派生缓存，version 7）。取 contextPressure.surfaceTokens /
    contextWindow / pressureTokens、tokenUsage.totals、last turn。
    读不到 ⇒ available=False（**不猜**：不拿字符数冒充 token）。
    """
    out: dict = {"available": False, "session_id": session_id}
    home = os.environ.get("DSH_HOME", "")
    if not home or not session_id:
        return out
    p = Path(home) / "storages" / "session_projcache" / "sessions" / f"{session_id}.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if data is None:
        # projcache 还没有这个 session（回合刚起）⇒ 试会话日志回退
        try:
            det = _context_from_session_log(home, session_id)
            if det and det.get("last_input_tokens"):
                out.update({"available": True,
                            "surface_tokens": det["last_input_tokens"],
                            "surface_tokens_kind": "last_step_input_tokens(估计)",
                            "context_window": det.get("context_window"),
                            "last_turn": det.get("last_turn"),
                            "source": "session_log",
                            "note": "projcache 未就绪；数值来自会话日志最近一步 usage"})
        except Exception:                        # noqa: BLE001
            pass
        return out
    rows = ((data or {}).get("record") or {}).get("rows") or {}
    cp = ((rows.get("contextPressure") or {}).get("val") or {})
    tu = ((rows.get("tokenUsage") or {}).get("val") or {})
    tb = ((rows.get("turnBoundary") or {}).get("val") or {})
    out.update({
        "available": True,
        "surface_tokens": cp.get("surfaceTokens"),
        "context_window": cp.get("contextWindow"),
        "pressure_tokens": cp.get("pressureTokens"),
        "token_usage_totals": tu.get("totals"),
        "last_turn": tb.get("lastTurn"),
        "source": "session_projcache",
        "note": "DSH 派生缓存的当前值；不保证是刚写入的精确值",
    })
    # P1-C 修正（2026-12-27）：回合**第一步**时 projcache 还没写（surface_tokens=0 /
    # context_window=null）。回退读 DSH 会话日志的最后一条 assistant/message 的
    # usage（inputTokens 是上一步请求的输入量 ⇒ 现上下文规模的上界估计）与
    # request/context 的 contextWindow。读不到就保持原值——不编造。
    try:
        if not out.get("context_window") or not out.get("surface_tokens"):
            det = _context_from_session_log(home, session_id)
            if det:
                if not out.get("context_window") and det.get("context_window"):
                    out["context_window"] = det["context_window"]
                if not out.get("surface_tokens") and det.get("last_input_tokens"):
                    out["surface_tokens"] = det["last_input_tokens"]
                    out["surface_tokens_kind"] = "last_step_input_tokens(估计)"
                if not out.get("last_turn") and det.get("last_turn"):
                    out["last_turn"] = det["last_turn"]
                out["source"] = "session_projcache+session_log"
                out["note"] = "projcache 尚未更新；surface_tokens 用最近一步的 inputTokens 估计"
    except Exception:                           # noqa: BLE001
        pass
    return out


def _context_from_session_log(home: str, session_id: str) -> dict:
    """从 DSH 会话日志（zstd jsonl）取最近一步 usage 与上下文窗口。

    代价：解压一个会话文件（可能几 MB）；只在 projcache 未就绪（回合初）时走。
    找不到文件/读不了 ⇒ 返回 {}（不猜）。
    """
    import glob as _glob
    base = Path(home) / "sessions"
    if not base.is_dir():
        return {}
    hits = _glob.glob(str(base / "*" / session_id / "session.v4.jsonl.zstd"))
    if not hits:
        return {}
    text = ""
    try:
        import zstandard as _zstd
        with open(hits[0], "rb") as fh:
            dctx = _zstd.ZstdDecompressor()
            with dctx.stream_reader(fh) as rdr:
                text = rdr.read().decode("utf-8", "replace")
    except Exception:                          # noqa: BLE001
        try:
            # Python 3.14 起 stdlib 有 compression.zstd（boris 用 3.14）
            import compression.zstd as _czstd
            with open(hits[0], "rb") as fh:
                text = _czstd.decompress(fh.read()).decode("utf-8", "replace")
        except Exception:                      # noqa: BLE001
            return {}
    out: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        t = o.get("type")
        if t == "request/context":
            d = o.get("data") or {}
            if d.get("contextWindow"):
                out["context_window"] = d["contextWindow"]
        elif t == "assistant/message":
            u = (o.get("data") or {}).get("usage") or {}
            if u.get("inputTokens"):
                # DSH 的 usage.inputTokens 是**未缓存**输入；上下文规模 ≈
                # inputTokens + cacheReadTokens（+ 本步输出）。
                out["last_input_tokens"] = (int(u.get("inputTokens") or 0)
                                            + int(u.get("cacheReadTokens") or 0))
                out["last_turn"] = (o.get("data") or {}).get("turn")
    return out


def _cmd_status(args, store) -> int:
    run = store.load_run()
    wake = store.load_wake()
    sid = str(getattr(run, "session_id", "") or "") if run else ""
    return _out({
        "ok": True,
        "run": run.to_dict() if run else None,
        "wake_intent": wake.to_dict() if wake else None,
        "intents": [i.to_dict() for i in store.load_intents()],
        "context": _context_from_projcache(sid),
    })


def _cmd_end(args, store) -> int:
    """结束本次活动（本次 Run 到此为止）。

    ⚠️ **不是**"取消睡眠"——是"这次活动到此结束"。
    ⇒ 下次醒来是**新的 Run**（新的 run_id ⇒ 工作集为空）。
    ⇒ 和 `wake-now` 的区别：wake-now 是"立刻继续"，end 是"这段结束了"。
    """
    intent = store.load_wake()
    store.save_run(RunState(run_id="", status="ended",
                            note="ended by alpha"))
    out = {"ok": True, "ended": True,
           "previous_wake": intent.to_dict() if intent is not None else None}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_events(args, store) -> int:
    """看未消费的外部激活事件。

    ⚠️ 事件是**激活**，不是任务指令。
    ⇒ Alpha 自己决定要不要采纳、怎么用。
    """
    pending = store.pending_events()
    print(json.dumps({"ok": True, "count": len(pending),
                      "events": pending}, ensure_ascii=False))
    return 0


def _cmd_say(args, store) -> int:
    """把想告诉用户的话写进消息队列（**由独立投递器发出**）。

    ⚠️ Alpha 只 enqueue，发送是投递器的事
    （这样"发消息"不是模型的一次工具调用，也无法在暂停时继续外发）。
    """
    if not args.body.strip():
        print(json.dumps({"ok": False, "error": "body 不能为空"},
                         ensure_ascii=False))
        return 1
    key = args.dedup_key or ("say:" + hashlib.sha256(
        args.body.encode("utf-8")).hexdigest()[:16])
    mb = _mailbox()
    if mb is None:
        print(json.dumps({"ok": False, "error": "消息队列不可用"},
                         ensure_ascii=False))
        return 1
    rec = mb.enqueue(kind=args.kind, body=args.body, why_now=args.why_now,
                     goal_id=args.goal_id, dedup_key=key)
    print(json.dumps({"ok": True, "enqueued": rec}, ensure_ascii=False))
    return 0


def _mailbox():
    """Alpha 自己的消息队列（outbox）。"""
    try:
        from ci.v3.outbox import Outbox
        for key in ("CI_MAILBOX_DB", "ALPHA_MAILBOX_DB"):
            v = os.environ.get(key)
            if v:
                return Outbox(v)
        root = os.environ.get("DSH_V3_ROOT")
        if root:
            return Outbox(Path(root) / "data" / "mailbox.db")
        return Outbox(Path.home() / ".dsh-v3" / "data" / "mailbox.db")
    except Exception:
        return None


def _cmd_event(args, store) -> int:
    """记一条**外部激活事件**（用户消息等）。

    ⚠️ 事件是**激活**，不是**任务指令**：
    Alpha 醒来后可以采纳、可以忽略、也可以判定环境变了而改方向。
    """
    rec = store.append_event(kind=args.kind, text=args.text,
                             source=args.source, ref=args.ref,
                             continuation=args.continuation,
                             message_id=args.message_id)
    print(json.dumps({"ok": True, "event": rec}, ensure_ascii=False))
    return 0


def _cmd_sessions(args, store) -> int:
    """列出 Session 历史（P1-B 最小会话网络）。"""
    rows = store.load_sessions(run_id=args.run_id, limit=args.limit)
    return _out({"ok": True, "count": len(rows), "sessions": rows})


def _cmd_links(args, store) -> int:
    """Session ↔ 认知 的反向引用（P1-B-R）。

    只读 DSH_LEARNING_DB（没设就 unavailable），按 evidence_refs 里是否出现
    该 session id 找 cognition id 列表。不写库、不复制正文；读不到就明说。
    """
    sid = str(args.session or "")
    out: dict = {"ok": True, "session": sid, "available": False, "cognitions": []}
    db = os.environ.get("DSH_LEARNING_DB", "")
    if not db or not sid:
        return _out(out)
    try:
        import sqlite3
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = c.execute(
                "SELECT id, kind, status FROM cognition WHERE evidence_refs LIKE ? LIMIT 50",
                (f"%{sid}%",)).fetchall()
        finally:
            c.close()
        out.update({"available": True,
                    "cognitions": [{"id": r[0], "kind": r[1], "status": r[2]} for r in rows]})
    except Exception as exc:                     # noqa: BLE001
        out["error"] = str(exc)
    return _out(out)


def _cmd_checkpoint_check(args, store) -> int:
    """检查点健康（E10）：missing / empty / unreadable / changed / ok。"""
    run = store.load_run()
    return _out({"ok": True, "checkpoint": store.checkpoint_health(
        expect_run_id=(run.run_id if run else ""))})


def _cmd_handoff(args, store) -> int:
    text = args.text
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    run = store.load_run()
    store.save_checkpoint(text or "", run_id=(run.run_id if run else ""),
                          session_id=(run.session_id if run else ""))
    return _out({"ok": True, "chars": len(text or "")})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Alpha 活动状态（R2）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sleep")
    sp.add_argument("--at", default="")
    sp.add_argument("--delay-seconds", type=float, default=0.0)
    sp.add_argument("--reason", default="")
    sp.add_argument("--continuation", default="new_session")
    sp.add_argument("--kind", choices=["routine", "research", "global"], default="")
    sp.add_argument("--id", dest="intent_id", default="")
    sp.add_argument("--run-id", default="")
    sp.add_argument("--labels", default="")

    wn = sub.add_parser("wake-now")
    wn.add_argument("--id", default="")
    sub.add_parser("intents")
    sub.add_parser("status")
    sub.add_parser("end")
    ss = sub.add_parser("sessions")
    ss.add_argument("--run-id", default="")
    ss.add_argument("--limit", type=int, default=50)
    sub.add_parser("checkpoint-check")
    lk = sub.add_parser("links")
    lk.add_argument("--session", default="", help="按 session id 找引用它的认知（只读）")

    sub.add_parser("events")

    sy = sub.add_parser("say")
    sy.add_argument("--kind", default="report")
    sy.add_argument("--body", default="")
    sy.add_argument("--why-now", default="")
    sy.add_argument("--dedup-key", default="")
    sy.add_argument("--goal-id", default="")
    ev = sub.add_parser("event")
    ev.add_argument("--kind", default="user_message")
    ev.add_argument("--text", default="")
    ev.add_argument("--source", default="")
    ev.add_argument("--ref", default="")
    ev.add_argument("--continuation", default="",
                    help="希望怎么接续（continue/new_session/end）——只是参考")
    ev.add_argument("--message-id", default="",
                    help="外部原始消息 id（飞书 message_id）——用作事件 id")

    hp = sub.add_parser("handoff")
    hp.add_argument("--text", default="")
    hp.add_argument("--file", default="")

    args = ap.parse_args(argv)
    store = ActivityStore(_dir())
    handlers = {
        "sleep": _cmd_sleep,
        "wake-now": _cmd_wake_now,
        "intents": lambda a, st: _out({"ok": True, "intents": [i.to_dict() for i in st.load_intents()]}),
        "status": _cmd_status,
        "handoff": _cmd_handoff,
        "end": _cmd_end,
        "event": _cmd_event,
        "events": _cmd_events,
        "say": _cmd_say,
        "sessions": _cmd_sessions,
        "checkpoint-check": _cmd_checkpoint_check,
        "links": _cmd_links,
    }
    return handlers[args.cmd](args, store)


if __name__ == "__main__":
    raise SystemExit(main())
