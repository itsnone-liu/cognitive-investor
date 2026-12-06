"""飞书投递器：把 outbox 里排队的消息真正发出去（幂等、重试、不重复）。

设计（02-runtime-contract §7）：
- Alpha 只写 outbox，**发送是独立进程**的事：暂停时不会有消息偷偷外发。
- 收件人固定为登记的 chat_id，不接受模型指定的收件人。
- 失败重试 ≤3 次后转 dead 并留错误；成功写回 message_id。
- 发送前按 dedup_key/status 过滤，重复调用不会重复发。

本模块只依赖标准库；`api` 是 `(chat_id, text) -> message_id` 的可注入函数，
便于离线测试与换 transport。
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Callable

from ci.v3.outbox import Outbox

Sender = Callable[[str, str], str]


@dataclass
class NotifyReport:
    sent: int = 0
    failed: int = 0
    dead: int = 0
    skipped: int = 0

    def as_dict(self) -> dict:
        return {"sent": self.sent, "failed": self.failed, "dead": self.dead,
                "skipped": self.skipped}


def send_pending(mailbox: Outbox, *, chat_id: str, api: Sender,
                 limit: int = 5) -> NotifyReport:
    """把 pending 的消息发出去。urgent 优先（Outbox.pending 已排序）。"""
    rep = NotifyReport()
    if not chat_id:
        raise ValueError("未登记 chat_id，拒绝发送（不允许模型指定收件人）")
    for row in mailbox.pending(limit=limit):
        text = _compose(row)
        try:
            message_id = api(chat_id, text)
        except Exception as exc:                     # noqa: BLE001
            status = mailbox.mark_failed(row["id"], f"{type(exc).__name__}: {exc}"[:400])
            rep.failed += 1
            if status == "dead":
                rep.dead += 1
            continue
        mailbox.mark_sent(row["id"], message_id or "")
        rep.sent += 1
    rep.skipped = len(mailbox.pending(limit=50)) - len(mailbox.pending(limit=limit))
    return rep


def _compose(row: dict) -> str:
    """消息必须自带：是什么、为什么现在、需要用户做什么。"""
    title = {"research": "研究结果", "finding": "发现", "anomaly": "异常",
             "resource_request": "资源申请", "report": "进度"}.get(row["kind"], row["kind"])
    lines = [f"【{title}】"]
    lines.append(row["body"].strip())
    if row.get("why_now"):
        lines.append(f"为什么现在：{row['why_now']}")
    refs = []
    if row.get("task_id"):
        refs.append(f"任务 {row['task_id']}")
    if row.get("goal_id"):
        refs.append(f"目标 {row['goal_id']}")
    if refs:
        lines.append("（" + "，".join(refs) + "）")
    return "\n".join(lines)


def feishu_sender(app_id: str, app_secret: str, *, base: str = "https://open.feishu.cn") -> Sender:
    """标准库实现的飞书发送；token 每次调用重新取（简单优先，出错可重试）。"""
    import urllib.error

    def _post(url: str, payload: dict, token: str = "") -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode()
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8",
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def send(chat_id: str, text: str) -> str:
        tok = _post(f"{base}/open-apis/auth/v3/tenant_access_token/internal",
                    {"app_id": app_id, "app_secret": app_secret}).get("tenant_access_token", "")
        if not tok:
            raise RuntimeError("取 tenant_access_token 失败")
        out = _post(f"{base}/open-apis/im/v1/messages?receive_id_type=chat_id",
                    {"receive_id": chat_id, "msg_type": "text",
                     "content": json.dumps({"text": text}, ensure_ascii=False)}, token=tok)
        if out.get("code") != 0:
            raise RuntimeError(f"feishu code={out.get('code')} msg={out.get('msg')}")
        return (out.get("data") or {}).get("message_id", "")

    return send