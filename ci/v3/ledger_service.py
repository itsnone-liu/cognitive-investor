"""权威账本的**受限服务接口**（R0.5 步骤 3）。

## 为什么需要它（2026-12-12 实测）

用户 2026-12-12 的判断：
> 现有的 goal_cli 和 budget_cli 虽然具有结构校验能力，
> 但它们本身不构成权限隔离。
> 如果 Alpha 能以自己的身份启动 CLI 并直接写 SQLite，
> 那么它也可以绕过 CLI 写 SQLite。
> 因此我倾向于采用独立服务进程持有权威库，Alpha 通过受限接口调用服务。

**实测印证**：把 alpha profile 跑到 alpha-svc 身份下之后，
`goal-inject` 直接报 `sqlite3.OperationalError: unable to open database file`
—— 因为 GoalStore 初始化时会执行建表（那是写），而 Alpha 对权威库只有读。

⇒ 结论与用户判断一致：**光有 CLI 不够，必须有服务**。

## 形态

| | 谁 |
|---|---|
| 持有权威 goals.db / budget.db | **服务进程**（以有写权限的身份运行） |
| Alpha | 只能通过本地 socket 发请求 |

⚠️ 服务端仍然做结构校验（引用真实性、依据说明、父子关系）：
那是"合法的目标管理操作"的定义的一部分，不是权限。
权限边界由**能不能碰到库**决定。
"""


from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable


@contextlib.contextmanager
def _db_env(**vars_: str):
    """在上下文里设置库路径环境变量（CLI 按它们解析库）。

    ⚠️ 服务进程拿到的库路径是**参数**，而 CLI 自己只认环境变量
    ⇒ 不同步的话，CLI 会去开**默认库**（那是另一个数据库）。
    """
    old = {k: os.environ.get(k) for k in vars_}
    try:
        os.environ.update(vars_)
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


#: Alpha 可以通过服务做的事（白名单）。
#:
#: ⚠️ 目标侧只暴露"目标管理"；预算侧只暴露"只读报表"。
#:    reserve/settle **不**对外——那是网关插件自己的记账路径。
_GOAL_SUBCOMMANDS = frozenset({
    "list", "get", "search", "propose", "revise",
    "set_status", "events", "injection", "reparent", "merge",
    # R1（2026-12-12）：**激活**是对 Alpha 开放的操作——
    #   激活**不改变**存续状态，只改"当前工作集"，
    #   ⇒ 属于 Alpha 该能自己表达的事（哪些目标这次要处理）。
    "activate", "deactivate", "activated",
})
#: 预算侧对 **Alpha 身份**开放的子命令：**只读**。
#:
#: ⚠️ 2026-12-12 审阅修正（意见四）：
#: 之前 `reserve/settle/void/reap` 也在白名单里，理由是
#: "budget-gate 跑在 Alpha 进程里需要记账"。
#: 但那个理由在**模型网关成为唯一计量权威**之后就不成立了：
#:
#:   - 所有模型消耗现在由**模型网关**原子预留+结算（它持有凭据、也持有账本）；
#:   - DSH 侧的 `budget-gate` 降级为**观测 + 提前结束活动**，不再记账；
#:   - ⇒ Alpha 侧**不再需要**直接调用 reserve/settle。
#:
#: ⇒ 收回这些写接口。文件隔离之外，**接口权限**也才算隔离。
#:
#: ⚠️ 这不影响**模型网关**：它是**服务进程**（dorgu 身份），
#:    直接打开权威库，不经过这个对外接口。
_BUDGET_SUBCOMMANDS = frozenset({
    "report", "calibration",
})

#: 预算侧的**写**子命令（只允许**服务进程自己**用，不对外开放）。
#:
#: ⚠️ 保留它们是为了让"服务内部"也能走同一套 CLI 逻辑（不重写业务规则），
#:    但**对外的命名管道接口不再暴露**。
_BUDGET_WRITE_SUBCOMMANDS = frozenset({
    "reserve", "settle", "void", "reap", "set-limit",
})


def _run_cli(mod, sub: str, argv: list[str], *, db_env: dict[str, str]) -> dict[str, Any]:
    """跑一个 CLI 子命令，返回它的 JSON 结果。

    ⚠️ **复用现有的 parse/cmd 对**，不重写业务逻辑：
    现有 CLI 已经在生产里跑着（goal-tools / goal-inject 都调它），
    重写一份就多一个会漂移的实现。
    ⇒ 权威逻辑只有一份，服务端只是换了个入口。
    """
    entry = mod._SUBCOMMANDS.get(sub)
    if entry is None:
        # ⚠️ **返回**错误而不是抛——服务端抛异常会打断这次请求，
        #    而客户端只认 JSON 回应。
        return {"ok": False, "error": f"未知子命令: {sub}"}
    # ⚠️ 两个 CLI 的注册表形状**不一样**：
    #   goal_cli  → {sub: (parse_fn, cmd_fn)}
    #   budget_cli → {sub: cmd_fn}（自己解析 argv）
    if isinstance(entry, tuple):
        parse_fn, cmd_fn = entry
        params = parse_fn(argv)
    else:
        cmd_fn = entry
        params = {"argv": list(argv)}
    if "strict_root" in params:
        params["strict_root"] = "--strict-root" in argv
        argv = [a for a in argv if a != "--strict-root"]

    # cmd_* 直接 print + 返回退出码 ⇒ 这里截获 stdout。
    buf = io.StringIO()
    with _db_env(**db_env):
        with contextlib.redirect_stdout(buf):
            code = cmd_fn(params)
    raw = buf.getvalue().strip()
    try:
        out = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        out = {"raw": raw}
    out.setdefault("ok", code == 0)
    return out


def _dispatch_goals(sub: str, argv: list[str], *, goals_db: str) -> dict[str, Any]:
    from ci.v3 import goal_cli
    return _run_cli(goal_cli, sub, argv, db_env={"CI_GOALS_DB": goals_db})


def _dispatch_budget(sub: str, argv: list[str], *, budget_db: str) -> dict[str, Any]:
    from ci.v3 import budget_cli
    return _run_cli(budget_cli, sub, argv, db_env={"CI_BUDGET_DB": budget_db})


def _is_windows_pipe(sock_path: str | Path) -> bool:
    """这个 socket 路径是不是"命名管道"而不是 AF_UNIX 路径。

    ⚠️ 小白马上 Python **没有 AF_UNIX**（实测 3.14.3），
    所以服务在 Windows 上必须走命名管道。
    ⇒ 用前缀区分：`\\\\.\\pipe\\xxx` ⇒ 命名管道；其它 ⇒ AF_UNIX 路径。
    """
    return str(sock_path).startswith("\\\\.\\pipe\\")


class LedgerClient:
    """Alpha 侧用的客户端：连本地 socket 发一条 JSON 请求。

    ⚠️ **只走 socket**，不碰文件、不起 Python 进程——
       这样"能直接写 SQLite"这件事在权限上就不成立了。
    """

    def __init__(self, sock_path: str | Path, timeout_s: float = 15.0) -> None:
        self.sock_path = str(sock_path)
        self.timeout_s = timeout_s

    def call(self, kind: str, sub: str, argv: list[str] | None = None,
            **kwargs: Any) -> dict[str, Any]:
        if _is_windows_pipe(self.sock_path):
            return self._call_windows(kind, sub, argv or [], **kwargs)
        return self._call_unix(kind, sub, argv or [], **kwargs)

    def _call_unix(self, kind: str, sub: str, argv: list[str],
                   **kwargs: Any) -> dict[str, Any]:
        """AF_UNIX 路径上的调用（Linux/macOS）。"""
        payload = {"kind": kind, "sub": sub, "argv": list(argv or []), "kwargs": kwargs}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout_s)
                sock.connect(self.sock_path)
                # ⚠️ 换行分隔：一行一条 JSON，服务端按行读。
                #    （服务端不能等"对端关闭连接"——客户端要等回应。）
                sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
                chunks = []
                while True:
                    buf = sock.recv(65536)
                    if not buf:
                        break
                    chunks.append(buf)
                    if b"\n" in buf:
                        break
        except socket.timeout:
            return {"ok": False, "error": "账本服务不可达: timed out"}
        except OSError as exc:
            return {"ok": False, "error": f"账本服务不可达: {exc}"}
        raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"ok": False, "error": f"坏回应: {raw[:200]}"}

    def _call_windows(self, kind: str, sub: str, argv: list[str],
                      **kwargs: Any) -> dict[str, Any]:
        """Windows 命名管道上的调用。

        ⚠️ 小白马上 Python **没有 AF_UNIX** ⇒ 必须用 pywintypes 的文件 API
        打开命名管道（`CreateFile`），再按"读一行 JSON / 写一行 JSON"通信。
        """
        import pywintypes
        import win32file

        payload = {"kind": kind, "sub": sub, "argv": list(argv or []), "kwargs": kwargs}
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            handle = win32file.CreateFile(
                self.sock_path,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0, None, win32file.OPEN_EXISTING, 0, None)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"管道连接失败: {exc}"}
        try:
            win32file.WriteFile(handle, line)
            raw = b""
            while b"\n" not in raw:
                chunk = win32file.ReadFile(handle, 65536)[1]
                if not chunk:
                    break
                raw += chunk
            text = raw.split(b"\n", 1)[0].decode("utf-8", "replace")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"ok": False, "error": f"坏回应: {text[:200]}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"管道调用失败: {exc}"}
        finally:
            win32file.CloseHandle(handle)

    def goal(self, sub: str, argv: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return self.call("goal", sub, argv, **kwargs)

    def budget(self, sub: str, argv: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return self.call("budget", sub, argv, **kwargs)


def wait_for_socket(sock_path: str | Path, timeout_s: float = 20.0) -> bool:
    """等服务 socket 出现（客户端启动竞态用）。"""
    import time
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if Path(sock_path).exists():
            return True
        time.sleep(0.05)
    return False


def serve_unix(socket_path: str | Path, *, goals_db: str, budget_db: str,
               ready: Callable[[], None] | None = None) -> None:
    """POSIX 上的服务进程（AF_UNIX socket）。

    ⚠️ socket 文件的权限决定谁能连 ⇒ 服务端要把它 chmod 成只有
    Alpha 身份能连（0600）。
    """
    import socketserver

    sock_path = Path(socket_path)

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            # ⚠️ **读一条 JSON 消息就停**——不能等对端关闭连接。
            #    客户端要等服务端的回应，不会先关闭 ⇒ 等关闭会死锁。
            data = b""
            while not data.endswith(b"\n"):
                chunk = self.request.recv(65536)
                if not chunk:
                    break
                data += chunk
            try:
                req = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                reply = {"ok": False, "error": f"坏请求: {exc}"}
            else:
                reply = _handle_request(req, goals_db=goals_db, budget_db=budget_db)
            self.request.sendall(json.dumps(reply, ensure_ascii=False).encode("utf-8"))

    class Server(socketserver.ThreadingUnixStreamServer):
        allow_reuse_address = True
        daemon_threads = True

    if sock_path.exists():
        sock_path.unlink()
    server = Server(str(sock_path), Handler)
    try:
        os.chmod(sock_path, 0o600)
    except OSError:
        pass
    if ready is not None:
        ready()
    server.serve_forever()


def _handle_request(req: dict[str, Any], *, goals_db: str, budget_db: str) -> dict[str, Any]:
    """处理一条请求：按白名单分派。"""
    kind = str(req.get("kind") or "")
    sub = str(req.get("sub") or "")
    argv = [str(a) for a in (req.get("argv") or [])]
    try:
        if kind == "goal":
            if sub not in _GOAL_SUBCOMMANDS:
                return {"ok": False, "error": f"该子命令不对外开放: {sub}"}
            return _dispatch_goals(sub, argv, goals_db=goals_db)
        if kind == "budget":
            if sub not in _BUDGET_SUBCOMMANDS:
                return {"ok": False, "error": f"该子命令不对外开放: {sub}"}
            return _dispatch_budget(sub, argv, budget_db=budget_db)
        return {"ok": False, "error": f"未知请求类型: {kind}"}
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "error": f"服务端错误: {exc}"}


def _serve_one_pipe(pipe, *, goals_db: str, budget_db: str) -> None:
    """在已连接的命名管道上处理**一条**请求。

    ⚠️ 协议与 AF_UNIX 那边一致：**换行分隔的 JSON**。
    客户端发一行、等服务端回一行，然后各自关闭。
    """
    import win32file
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = win32file.ReadFile(pipe, 4096)[1]
        if not chunk:
            break
        buf += chunk
    text = buf.decode("utf-8", "replace").strip()
    try:
        req = json.loads(text)
    except json.JSONDecodeError:
        reply = {"ok": False, "error": "坏请求"}
    else:
        reply = _handle_request(req, goals_db=goals_db, budget_db=budget_db)
    win32file.WriteFile(pipe, (json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))


def _alpha_sid(account: str = "") -> str:
    """Alpha 运行身份的 SID（用于命名管道的 ACL）。

    ⚠️ **为什么 Alpha 要能连命名管道**：
    管道是"受限服务接口"的**入口**——服务进程持有权威库，
    Alpha 经它做合法的目标管理操作。
    ⇒ 管道权限管的是"**能不能调这个接口**"，
    不是"能不能碰权威库"（那个由服务的文件权限保证）。

    ⇒ 取不到就返回空串（只留 SYSTEM + Administrators），
    服务仍然可用，只是 Alpha 连不上。
    """
    import os
    # ⚠️ 优先用**参数**；环境变量是备选（服务可以用环境变量配置）。
    #    2026-12-12 实测踩到：这里原来只读环境变量、忽略了参数
    #    ⇒ 服务进程里没有那个环境变量 ⇒ SID 一直是空
    #    ⇒ 管道 ACL 里根本没有 Alpha ⇒ 它连不上（"拒绝访问"）。
    account = (account or os.environ.get("CI_ALPHA_ACCOUNT", "")).strip()
    if not account:
        return ""
    try:
        import win32security
        h = win32security.LookupAccountName(None, account)
        return win32security.ConvertSidToStringSid(h[0])
    except Exception:                       # noqa: BLE001
        return ""


def serve_forever_windows(pipe_name: str, *, goals_db: str, budget_db: str,
                          alpha_account: str = "") -> None:
    """Windows 上的服务进程（命名管道）。

    ⚠️ 小白马上 **Python 没有 AF_UNIX**（实测 3.14.3：无该属性），
    所以只能用命名管道。
    ⇒ 好在命名管道**可以按 ACL 限定谁能连**（PipeSecurity），
    这正好是我们要的"只有 Alpha 身份能连"。

    ⚠️ pywin32 在小白马上可用（实测）。
    """
    import pywintypes
    import win32file
    import win32pipe
    import win32security

    # 允许谁连：
    # - SYSTEM + Administrators（服务自己）
    # - **Alpha 那个非管理员身份**（要显式给，否则连不上）
    #   ⚠️ 2026-12-12 实测：不加这一项 ⇒ "拒绝访问" (CreateFile error 5)
    #      —— 命名管道的 ACL 默认只给创建者与管理员。
    # ⚠️ SDDL 里必须用 **SID**，不能用账号名：
    #    `ConvertStringSecurityDescriptorToSecurityDescriptor` 遇到
    #    `(A;;GA;;;MINGT\alpha-svc)` 会报 "参数错误"（error 87）。
    #    ⚠️ SDDL 的一段是 "(A;;GA;;;<SID-or-Name>)" —— 分号**不能少**：
    #    写成 "(A;;GA;;name)" 会被解析成三段（类型/权限/继承），
    #    账号名落在"继承标志"的位置上 ⇒ 整条授权无效 ⇒ "拒绝访问"。
    alpha_sid = _alpha_sid(alpha_account)
    alpha_part = (f"(A;;GRGW;;;{alpha_sid})" if alpha_sid else "")
    if alpha_account:
        print(f"[ledger-service] pipe ACL includes {alpha_account}", flush=True)

    # 服务是给"有写权限的一方"用的；Alpha 走的是另一条受限路径）。
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sd = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        # ⚠️ 必须允许 **Alpha 那个身份**（alpha-svc）连——
        #    否则它连不上 ⇒ 目标/预算操作全部失败。
        #    ⚠️ 但**只给读/写这一个管道**的权限，
        #    它仍然碰不到权威库本身（库的 ACL 是另一层）。
        "D:(A;;GRGW;;;SY)(A;;GRGW;;;BA)" + alpha_part,
        win32security.SDDL_REVISION_1)
    sa.SECURITY_DESCRIPTOR = sd

    while True:
        pipe = win32pipe.CreateNamedPipe(
            pipe_name,
            win32pipe.PIPE_ACCESS_DUPLEX,
            win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE
            | win32pipe.PIPE_WAIT,
            1,                      # max_instances=1 ⇒ 一次一个客户端
            65536, 65536, 0, sa)
        try:
            win32pipe.ConnectNamedPipe(pipe, None)
            _serve_one_pipe(pipe, goals_db=goals_db, budget_db=budget_db)
        finally:
            win32file.CloseHandle(pipe)

def serve(socket_path: str, *, goals_db: str, budget_db: str,
          account: str = '') -> None:
    """按平台选传输：Windows 用命名管道，其它用 AF_UNIX socket。

    ⚠️ 小白马上 Python **没有 AF_UNIX**（实测 3.14.3）⇒ 那里必须走命名管道。
    ⇒ `socket_path` 在 Windows 上被当作**管道名**（如 `\\\\.\\pipe\\ci-ledger`）。
    """
    if os.name == "nt":
        serve_forever_windows(socket_path, goals_db=goals_db, budget_db=budget_db,
                              alpha_account=account)
    else:
        serve_unix(socket_path, goals_db=goals_db, budget_db=budget_db)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="账本服务（R0.5 受限接口）")
    ap.add_argument("--socket", required=True)
    ap.add_argument("--goals-db", required=True)
    ap.add_argument("--budget-db", required=True)
    args = ap.parse_args()
    serve(args.socket, goals_db=args.goals_db, budget_db=args.budget_db)
