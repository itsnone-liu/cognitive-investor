"""查 Alpha 桥（app B）看到的真实 open_id。

⚠️ 背景（2026-12-13 实测踩到）：
**飞书 open_id 按 app 维度生成** ⇒ 同一个用户账号在不同 app 下 open_id 不同。
拿 app A 的 open_id 去配 app B 的白名单 ⇒ 用户的每条消息都被**静默丢弃**。

⇒ 正确做法：查 app B 自己看到的 open_id。
办法：用 app B 的凭据调 `im/v1/chats/{chat_id}/members`，
    列出该群的成员 open_id（**这就是 app B 视角的**）。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

for s in (sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

APP_ID = os.environ.get("FEISHU_APP_ID", "")
APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
CHAT_ID = os.environ.get("ALPHA_CHAT_ID", "")


def _token() -> str:
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": APP_ID, "app_secret": APP_SECRET}).encode(),
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=30) as r:
        obj = json.loads(r.read().decode("utf-8"))
    return obj.get("tenant_access_token", "")


def _get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    if not APP_ID or not APP_SECRET:
        print("FEISHU_APP_ID / FEISHU_APP_SECRET not set")
        return 1
    tok = _token()
    if not tok:
        print("token failed")
        return 1
    print("token OK (app " + APP_ID + ")")

    # ① 群成员（app B 视角的 open_id）
    if CHAT_ID:
        obj = _get(
            f"https://open.feishu.cn/open-apis/im/v1/chats/{CHAT_ID}/members"
            f"?member_id_type=open_id&page_size=50", tok)
        if obj.get("code") == 0:
            print(f"=== members of {CHAT_ID} (as THIS app sees) ===")
            for it in obj.get("data", {}).get("items", []):
                print(f"  {it.get('member_id')}  {it.get('name', '')}")
        else:
            print("members failed:", obj.get("code"), obj.get("msg"))

    # ② 群信息
    if CHAT_ID:
        obj = _get(f"https://open.feishu.cn/open-apis/im/v1/chats/{CHAT_ID}", tok)
        if obj.get("code") == 0:
            d = obj.get("data", {})
            print("=== chat ===")
            print("  name:", d.get("name"))
            print("  owner_id:", d.get("owner_id"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
