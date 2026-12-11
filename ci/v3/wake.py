"""自主唤醒的**前置检查**（系统 B · B2-3）。

## 这个模块做什么

唤醒不是派发任务，而是**给予 Alpha 一次自主活动的机会**。
调度器只负责"什么时候给机会"，**不决定 Alpha 做什么**。

⇒ 唤醒之前有三件事必须先确认，否则这次机会不该发生：

1. **根目标有效** —— 读不到权威根目标 ⇒ 拒绝启动。
   Alpha 没有根目标就没有方向，这种"自主"是乱跑，不是自主。
   （`--strict-root` 的语义：读不到就**显式失败**，不静默套默认值。）

2. **当日预算可用** —— 当天的额度池必须已建、且还有余额。
   没有额度 ⇒ 不许外呼（网关侧也会拒，但那时已经产生了调用尝试）。

3. **没有正在进行的自主回合** —— 上一轮还在跑 ⇒ 不重复启动。
   （"如果 Alpha 正在工作，则不重复启动新的自主回合。"）

## 为什么不预选目标

用户的设计明确要求：
> 不要由调度器预先选择目标，也不要在唤醒时强制调用目标分解模块。
> DSH 已经具备正常的推理与任务执行能力，应该让 Alpha 自己决定
> 是否需要分解、查询记忆、调用子 Agent 或开展新的研究。

⇒ 这个模块**只做检查**，不选目标、不给建议、不提示研究什么。
它返回的是一个"准不准跑"的判断与原因，不是任务清单。

## 用法

    from ci.v3.wake import WakeGate
    gate = WakeGate(goals_db=..., budget_db=...)
    decision = gate.check(now=...)
    if decision.ok:
        ...启动一次自主回合...
        gate.release()
    else:
        print(decision.reason)
"""
from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ci.v3.budget import BudgetGateway

DEFAULT_POOL = "default"


def load_root_goal(config_path: str | Path | None = None) -> dict[str, Any] | None:
    """读**权威根目标**。

    ## 来源：v3.yaml 的 `root_goal` 段

    这与 `goal_cli._load_root_goal()` 是同一个来源——**单一事实源**。
    （不许另存一份 JSON 根目标：两份会漂移，而根目标错了，
    Agent 会朝错误的方向自主投入资源，且这个错误无法被察觉。）

    读不到 ⇒ 返回 None ⇒ 上层**拒绝唤醒**（strictRoot 语义：
    不允许静默套用内置默认值）。

    ⚠️ 这个文件被标成只读（0444）——那是**保护**不是障碍，
    我们只读不写。
    """
    if config_path is None:
        base = Path(os.environ.get("DSH_V3_ROOT", Path.home() / ".dsh-v3"))
        config_path = base / "config" / "v3.yaml"
    p = Path(config_path)
    if not p.exists():
        return None
    try:
        import yaml
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:                       # noqa: BLE001
        return None
    if not isinstance(cfg, dict):
        return None
    root = cfg.get("root_goal")
    if isinstance(root, dict) and root.get("id"):
        return dict(root)
    return None


def load_root_goal_from_v3_config(root: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """`load_root_goal` 的显式入口（供 CLI/脚本用）。

    ⚠️ 保留这个包装是为了让"读不到根目标"这件事只有一个地方判断，
    避免各处自己写一份读法然后各自漏掉 fallback。
    """
    if root is not None:
        return root
    return load_root_goal(None)


@dataclass
class WakeDecision:
    """一次唤醒前置检查的结果。

    `ok` 为 False 时 `reason` 必须说清**是哪一条不满足**——
    运行者要看的是"为什么这次没跑"，不是一句"拒绝"。
    """

    ok: bool
    reason: str = ""
    #: 检查细节（根目标 id、预算余额、锁持有者……），供日志与审计。
    detail: dict[str, Any] = field(default_factory=dict)
    #: 根目标 id（读到了才有）。
    root_goal_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "root_goal_id": self.root_goal_id,
        }


class WakeBusy(RuntimeError):
    """已经有自主回合在跑。"""


class _RunLock:
    """跨进程的"只允许一个自主回合"锁。

    ## 为什么不用文件锁 API

    - `fcntl.flock` 在 Linux 上好用，但小白马是 Windows（`msvcrt.locking`
      语义完全不同）；
    - `os.mkdir` 是**跨平台原子**的（已存在就失败）⇒ 用它当锁。

    ⇒ 目录里放 `owner.json`，便于判断是不是**陈旧锁**。

    ## 两种持有模式（2026-12-12 踩到两次）

    锁有两个用途，**回收规则不同**：

    | 模式 | 谁持有 | 回收规则 |
    |---|---|---|
    | `run` | 跑整个自主回合的进程 | pid 不在了 ⇒ 陈旧，回收 |
    | `reserve` | "检查通过、这一轮归我"的**预约** | 见下 |

    ### `reserve` 为什么不能简单地"按 pid 回收"

    预约是 `check` 进程拿到的，而 `check` 进程**本来就该立刻退出**
    （它只是问一句"能不能跑"）。
    ⇒ 按 pid 回收会把"刚预约好的锁"当成陈旧锁清掉 ⇒ 两个调度器能同时开跑。

    ### 但纯按时长回收也不行（2026-12-12 实测踩到）

    实测：一次被 timeout 杀掉的唤醒，预约锁**永久留在盘上**
    （持有者 pid 已死，但锁还在）⇒ **之后的每一次唤醒都被拒绝**
    ⇒ "已有自主回合在运行，不重复启动" —— 而实际上没有任何回合在跑。
    ⇒ 自主性被一个死进程锁死了。

    ### 现在的做法：预约 + 接管

    `reserve` 模式下：
    1. `check` 拿预约锁（记 check 进程的 pid）；
    2. **回合进程启动后，用自己的 pid 接管这把锁**（`take_over()`）——
       此时锁的持有者就是真正在跑回合的进程；
    3. 回收判据回到"持有者进程是否还活着"：
       - 同机 + pid 已死 ⇒ **回收**（这正是被 kill 的那一种）；
       - 同机 + pid 还活着 ⇒ 不动；
       - 别的机器 ⇒ 不动；
       - 时长超限 ⇒ 兜底回收。

    ⇒ 既不会把"刚预约好的锁"误判成陈旧（因为回合进程会接管），
    也不会被死进程永久锁死。

    ### 为什么 `check` 之后必须接管

    `check` 的 pid 退出后，若不接管，锁的持有者就是**已死的 check 进程**
    ⇒ 下一个调度器会把它当陈旧锁回收 ⇒ **两个调度器可能同时开跑**。
    接管把"持有者"换成真正在跑的回合进程，问题就不存在了。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._acquired = False
        self._token: str | None = None

    def owner(self) -> dict[str, Any] | None:
        """读锁的持有者信息；没有锁 ⇒ None。"""
        owner_file = self.path / "owner.json"
        if not owner_file.exists():
            return None
        try:
            return json.loads(owner_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"pid": None, "unknown": True}

    def _alive(self, pid: int | None) -> bool:
        """pid 是否还活着（只在本机能判断）。"""
        if not pid:
            return True          # 判不出来 ⇒ 保守当作活着
        if os.name == "nt":     # pragma: no cover - Windows 分支
            return _pid_alive_win(pid)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True          # 存在但无权限 ⇒ 活着
        except OSError:
            return True
        return True

    def take_over(self, *, now: float | None = None) -> dict[str, Any]:
        """把预约锁的持有者换成**当前进程**（回合真正开始时调用）。

        ⚠️ 只在**持有者是 check 进程**时接管——若锁已被别的回合接管
        （mode 已是 run），说明真的有人在跑 ⇒ 不碰。
        """
        now = now if now is not None else time.time()
        owner = self.owner()
        if owner is None:
            raise WakeBusy("锁已不存在（可能被别人释放），无法接管")
        if owner.get("mode") == "run":
            raise WakeBusy(f"锁已被运行中的回合接管：{owner}")
        (self.path / "owner.json").write_text(
            json.dumps({"pid": os.getpid(), "started_at": now, "host": _hostname(),
                        "token": owner.get("token"), "mode": "run"}, ensure_ascii=False),
            encoding="utf-8")
        self._acquired = True
        return self.owner() or {}

    def acquire(self, *, now: float | None = None, stale_after_s: int = 6 * 3600,
                mode: str = "run") -> dict[str, Any]:
        """拿到锁。已被占用 ⇒ 抛 WakeBusy。

        `stale_after_s` 是兜底：超过这个时长即便持有者"看起来活着"
        也当陈旧处理（防止 pid 复用/容器重启导致永久锁死）。

        `mode="reserve"` 时**不**按 pid 回收 check 进程（它马上要退出），
        但**会**回收"持有者已死的 run 模式锁"（被 kill 的回合）——
        见类文档。
        """
        now = now if now is not None else time.time()
        token = uuid.uuid4().hex
        self.path.mkdir(parents=True, exist_ok=True)
        try:
            self.path.rmdir()          # 空目录才能删
        except OSError:
            pass
        try:
            self.path.mkdir(parents=True)
        except FileExistsError:
            owner = self.owner() or {}
            age = now - float(owner.get("started_at") or now)
            same_host = owner.get("host") == _hostname()
            owner_mode = owner.get("mode")
            reclaim = False
            # ⚠️ 判据分两种（见类文档）：
            #  · `run` 模式（持有者 = 真正在跑的回合进程）⇒ pid 死了就回收。
            #    这解决了"被 kill 的回合永久锁死后续唤醒"的问题。
            #  · `reserve` 模式（持有者 = 刚做完 check、马上要退出的进程）
            #    ⇒ **不**按 pid 回收（它马上就没了，回收会把活着的预约误杀）。
            if owner_mode == "run" and same_host and not self._alive(owner.get("pid")):
                # ⚠️⚠️ 判据要看**持有者的模式**，不是请求者的。
                #
                # 之前的写法是 `mode != "reserve"`（请求者的模式）⇒
                # check 永远用 reserve ⇒ **死掉的 run 锁永远收不掉**
                # ⇒ 一次被 kill 的回合会永久挡住后续唤醒
                # （实测：pid 38236 已 DEAD，锁还在，后续唤醒全被拒）。
                #
                # ⇒ 只有"持有者是 check 的短暂预约"（owner_mode == "reserve"）
                #    才不按 pid 回收——那个 check 进程本来就马上要退出。
                reclaim = True
            elif age > stale_after_s:
                reclaim = True
            if reclaim:
                self._force_release()
                try:
                    self.path.mkdir(parents=True)
                except FileExistsError:
                    raise WakeBusy(f"自主回合已在运行：{owner}")
            else:
                raise WakeBusy(f"自主回合已在运行：{owner}")
        (self.path / "owner.json").write_text(
            json.dumps({"pid": os.getpid(), "started_at": now, "host": _hostname(),
                        "token": token, "mode": mode}, ensure_ascii=False),
            encoding="utf-8")
        self._acquired = True
        self._token = token
        return self.owner() or {}

    def _force_release(self) -> None:
        try:
            owner_file = self.path / "owner.json"
            if owner_file.exists():
                owner_file.unlink()
            self.path.rmdir()
        except OSError:
            pass

    def release(self, token: str | None = None) -> None:
        """释放锁。

        - 给了 `token` ⇒ 必须与锁里的 token 一致才放（`reserve` 模式用）。
        - 没给 ⇒ 按 pid 认领（`run` 模式用）。
        """
        owner = self.owner()
        if owner is None:
            self._acquired = False
            return
        if token is not None:
            if owner.get("token") != token:
                return                   # 不是我们预约的锁，别动
        elif owner.get("pid") not in (None, os.getpid()):
            return                       # 不是我们的锁，别动
        self._force_release()
        self._acquired = False
        self._token = None

    @property
    def token(self) -> str | None:
        """本次 acquire 拿到的 token（`reserve` 模式凭它放锁）。"""
        return self._token

    def __enter__(self) -> "_RunLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _hostname() -> str:
    try:
        import socket
        return socket.gethostname()
    except Exception:                       # noqa: BLE001
        return "unknown"


def _pid_alive_win(pid: int) -> bool:
    """Windows 上判断 pid 是否还活着。

    ⚠️ Windows 没有 POSIX 的 `kill(pid, 0)` ⇒ 用 ctypes 查进程句柄。
    判不出来时返回 True（保守）。
    """
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32          # type: ignore[attr-defined]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:                           # noqa: BLE001
        return True


class WakeGate:
    """自主唤醒的前置检查。

    ## 参数

    - `goals_db`：目标库路径（权威那份）。
    - `budget_db`：预算账本路径。
    - `lock_path`：自主回合的运行锁路径。
    - `root_goal`：权威根目标（`{"id": ..., "metric": ..., ...}`）。
      **必须显式给**——读不到就不许唤醒（`strictRoot` 语义）。
    - `pool`：预算池名。
    """

    def __init__(self, *, goals_db: str | Path, budget_db: str | Path,
                 lock_path: str | Path, root_goal: dict[str, Any] | None,
                 pool: str = DEFAULT_POOL,
                 root_goal_config: str | Path | None = None) -> None:
        self.goals_db = Path(goals_db)
        self.budget_db = Path(budget_db)
        # 根目标没显式给 ⇒ 从 v3.yaml 读（单一事实源）。
        if root_goal is None and root_goal_config is not None:
            root_goal = load_root_goal(root_goal_config)
        self.root_goal = root_goal
        self.pool = pool
        self.lock = _RunLock(Path(lock_path))

    # —— 检查 1：根目标 ——

    def _check_root(self) -> tuple[bool, str, str | None]:
        """根目标必须存在且有效。

        有效性判据：必须是一个 dict，有非空 `id`。
        没有 `id` 的根目标没法作为"方向"——那不是根目标，是配置残缺。
        """
        if self.root_goal is None:
            return False, "根目标缺失（strictRoot：读不到权威根目标就不许自主行动）", None
        if not isinstance(self.root_goal, dict):
            return False, "根目标格式错误（不是对象）", None
        rid = str(self.root_goal.get("id") or "").strip()
        if not rid:
            return False, "根目标缺少 id", None
        return True, "", rid

    # —— 检查 2：当日预算 ——

    def _check_budget(self, day: str) -> tuple[bool, str, dict[str, Any]]:
        """当日额度池必须已建，且还有余额。

        ⚠️ 不在这里建池——额度由 `ensure_day()` 按配置建。
        自主唤醒**只消费**额度，不决定额度是多少（那会变成"自设额度"，
        而交接明确要求"不使用错误日期或自设额度"）。
        """
        try:
            gw = BudgetGateway(self.budget_db)
        except Exception as exc:                       # noqa: BLE001
            return False, f"预算账本不可用：{exc}", {}
        limit = gw.limit(day, self.pool)
        spent, held = gw.used(day, self.pool)
        detail = {"day": day, "pool": self.pool, "limit": limit,
                  "spent": spent, "held": held,
                  "remaining": limit - spent - held}
        if limit <= 0:
            return False, (f"{day}/{self.pool} 未设定额度（不允许外呼）"), detail
        if spent > limit:
            return False, (f"{day}/{self.pool} 已超上限 {limit}（已用 {spent}），停止新增调用"), detail
        if limit - spent - held <= 0:
            return False, (f"{day}/{self.pool} 额度已用尽（已用 {spent}，占用 {held}）"), detail
        return True, "", detail

    # —— 检查 3：没有正在进行的自主回合 ——

    def _check_lock(self, *, now: float | None) -> tuple[bool, str, dict[str, Any]]:
        """拿运行锁。

        ⚠️ 用 `reserve` 模式：**不按 pid 回收**。
        检查进程本来就该立刻退出（它只是问一句"能不能跑"），
        按 pid 回收会把"刚预约好的锁"当成陈旧锁清掉 ⇒ 两个调度器能同时开跑。
        """
        try:
            self.lock.acquire(now=now, mode="reserve")
        except WakeBusy as exc:
            return False, f"已有自主回合在运行，不重复启动（{exc}）", {"lock": str(self.lock.path)}
        return True, "", {"lock": str(self.lock.path), "token": self.lock.token}

    # —— 总检查 ——

    def check(self, *, day: str | None = None, now: float | None = None,
              hold: bool = True) -> WakeDecision:
        """跑完三条检查。

        ⚠️ 顺序有意义：**先查锁**——已经在跑的时候，
        不该再做根目标/预算的读取（那是无用功），
        而且更不该因为根目标读不到而给出"根目标缺失"的误导性原因。

        ## `hold` 参数

        - `hold=True`（默认）：检查通过后**持有**锁，直到调用 `release()`。
          这是"检查 + 占位"——调度器据此知道"这一轮归我了"，
          避免两个调度器同时开跑。
        - `hold=False`：只做**只读检查**，不碰锁（用于"我只想知道能不能跑"）。
          此时不会因为"已有回合在跑"而失败——那由 `check_busy()` 单独判断。

        ⇒ 检查**失败**时一律释放锁（不留残留）。
        """
        detail: dict[str, Any] = {}

        if hold:
            ok, reason, lock_detail = self._check_lock(now=now)
            detail.update(lock_detail)
            if not ok:
                return WakeDecision(ok=False, reason=reason, detail=detail)
        else:
            owner = self.lock.owner()
            detail["lock"] = str(self.lock.path)
            detail["lock_holder"] = owner

        try:
            ok, reason, rid = self._check_root()
            detail["root_goal_id"] = rid
            if not ok:
                if hold:
                    self.lock.release()
                return WakeDecision(ok=False, reason=reason, detail=detail,
                                    root_goal_id=rid)

            day = day or date.today().isoformat()
            ok, reason, budget_detail = self._check_budget(day)
            detail.update(budget_detail)
            if not ok:
                if hold:
                    self.lock.release()
                return WakeDecision(ok=False, reason=reason, detail=detail,
                                    root_goal_id=rid)

            return WakeDecision(ok=True, reason="可以唤醒", detail=detail,
                                root_goal_id=rid)
        except Exception:
            if hold:
                self.lock.release()
            raise

    def check_busy(self) -> tuple[bool, dict[str, Any]]:
        """只判断"有没有自主回合在跑"（不碰根目标/预算）。

        调度器用它来决定"要不要跳过这次唤醒"，
        而不会因为"根目标缺失"给出误导性的跳过理由。
        """
        owner = self.lock.owner()
        return owner is not None, {"lock": str(self.lock.path), "owner": owner}

    def release(self, token: str | None = None) -> None:
        """结束本次自主回合（释放运行锁）。

        `token`：`reserve` 模式下 `check` 返回的那个 token
        （跨进程放锁时用它认领——`check` 进程已经退出了，
        不能靠 pid）。
        """
        self.lock.release(token)

    def __enter__(self) -> "WakeGate":
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
