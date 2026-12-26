"""系统 B 目标层的 JSON CLI 契约层：供 DSH 侧 Agent 通过 execFile 调用。

设计判据：
- DSH 侧只做薄适配（execFile + JSON.parse），业务逻辑全部留在 Python 侧。
- **成功时 stdout 只输出一个 JSON 对象**，退出码 0。
- **失败时 stdout 输出 {"ok":false,"error":"..."}**，退出码 2。
  traceback 如需保留，打到 stderr——**绝对不把 traceback 打到 stdout**。
- 所有闸门（贡献路径/认知引用/退役条件）、环检测、状态合法性校验，
  全部复用 ci/v3/goals.py 的 GoalStore 已有方法。

用法：python3 -m ci.v3.goal_cli <子命令> [--参数 值] [--json]
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import traceback
from pathlib import Path
from typing import Any

import yaml

from ci.v3.goals import GoalError, GoalStore

STATUSES = ("proposed", "active", "blocked", "suspended", "achieved", "retired")

# ——— 内置根目标默认值（与 workspace.py DEFAULT_CONFIG 保持一致） ———
_DEFAULT_ROOT_GOAL: dict[str, Any] = {
    "id": "improve_long_term_net_return",
    "metric": "net_NAV_CAGR",
    "aspiration": "盈利不是正收益：长期风险调整后净收益必须显著超过同等期限的平均无风险利率（银行存款/货币基金等基准），否则不算盈利",
    "account": "alpha",
}


def _dsh_root() -> Path:
    """DSH V3 根目录：${DSH_V3_ROOT:-~/.dsh-v3}"""
    return Path(os.environ.get("DSH_V3_ROOT", os.path.expanduser("~/.dsh-v3")))


def _resolve_goals_db() -> Path:
    """解析数据库路径。CI_GOALS_DB 优先；否则用 DSH V3 默认路径。"""
    if "CI_GOALS_DB" in os.environ:
        return Path(os.environ["CI_GOALS_DB"])
    return _dsh_root() / "data" / "goals.db"


def _resolve_goals_db_explicit() -> Path | None:
    """写操作用的库路径：**必须显式指定**。

    ## 为什么写操作要更严

    2026-12-11 实测踩到：手工跑 `goal_cli propose` 验证新功能时
    没设 `CI_GOALS_DB` ⇒ 命令**静默写进了真实目标库**
    （~/.dsh-v3/data/goals.db），留下 3 个占位符目标
    （desired_state=x / why_contributes=y / falsifier=z）。
    它们看起来像"Alpha 自己提出的探索性方向"，会污染目标体系、
    也会被注入到上下文里。

    ⇒ 写操作（propose / revise / set_status / merge / reparent）
       没有显式目标就**拒绝执行**，并说清楚该设什么环境变量。
       读操作不受影响（读默认值是合理的）。
    """
    raw = os.environ.get("CI_GOALS_DB")
    return Path(raw) if raw else None


def _resolve_cognition_db() -> Path:
    """认知库路径：${DSH_V3_ROOT:-~/.dsh-v3}/data/cognition.db"""
    return _dsh_root() / "data" / "cognition.db"


def _resolve_system_a_db() -> Path:
    """系统 A 的认知库（**唯一权威**）路径。

    ⚠️ 2026-12-12（R1）：认知主体统一之后，**目标引用的校验必须查系统 A**，
    不能再查 CI 自己那份 `cognition.db`——
    那份已经不再是权威（它只是迁移的**源**）。
    ⇒ 查错了 ⇒ Alpha 用系统 A 召回的认知去建目标会被拒。

    路径：`$DSH_LEARNING_DB`（系统 A 自己的约定），否则退回默认位置。
    """
    env = os.environ.get("DSH_LEARNING_DB")
    if env:
        return Path(env)
    home = os.environ.get("DSH_LEARNING_HOME")
    if home:
        return Path(home) / "learning.db"
    return Path.home() / ".dsh-learning" / "learning.db"


def _resolve_config_path() -> Path:
    """v3 配置路径：${DSH_V3_ROOT:-~/.dsh-v3}/config/v3.yaml"""
    return _dsh_root() / "config" / "v3.yaml"


def _load_root_goal(*, strict: bool = False) -> dict[str, Any]:
    """从 v3.yaml 加载 root_goal 段。

    ⚠️ 2026-12-11 审阅修正：根目标是**用户设定的权威状态**，
    不是"有个默认值就够"的配置项。

    - strict=False（默认，测试/首次部署用）：读不到就用内置默认值。
    - strict=True（Alpha 正式自主运行用）：读不到就**抛错**，
      让调用方暂停自主行动并报告问题——**不允许静默替换成默认目标**。

    理由：根目标错了，Agent 会朝错误的方向自主投入资源，
    而"静默用默认值"让这个错误无法被察觉。
    """
    config_path = _resolve_config_path()
    if config_path.exists():
        try:
            cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            root_goal = cfg.get("root_goal")
            if root_goal and root_goal.get("id"):
                return dict(root_goal)
        except (yaml.YAMLError, OSError) as exc:
            if strict:
                raise GoalError(
                    f"无法读取权威根目标（{config_path}）：{exc}。"
                    "请修复配置或恢复该文件；在根目标不可信时不应自主行动") from exc
    if strict:
        raise GoalError(
            f"找不到权威根目标配置（{config_path}）。"
            "根目标由用户设定，缺失时不得静默套用默认值——"
            "请恢复该配置，或显式传入 --allow-default-root")
    return dict(_DEFAULT_ROOT_GOAL)


def _build_cognition_validators() -> tuple[object, object] | None:
    """构造认知引用校验器（存在性 + 状态）。

    ## 权威是**系统 A**（2026-12-12 R1）

    认知主体统一之后，唯一权威认知库是系统 A 的 `learning.db`
    （`cognition` 表）。目标引用**必须能在那里查到**。

    ⚠️ 之前这里读的是 CI 自己的 `data/cognition.db` 的 `nodes` 表
    ——那是迁移前的旧权威。两套并存的后果是：
    Alpha 能从系统 A 召回认知，但**建/改目标时引用系统 A 的认知会被拒**
    （"认知主体统一"就只完成了一半）。

    ⇒ 现在只读系统 A。CI 的旧库不再参与校验。

    ## 缺失时**不能静默跳过校验**

    原来"库不存在就跳过"意味着：一旦认知库没装好，任何编造的 nd_xxx 都能通过。
    ⇒ 返回一个"全部判否"的校验器（引用一律不通过），
    调用方据此要求改用 evidence_note 说明依据——而不是放行假引用。

    ## 状态语义

    系统 A 的 `cognition.status` ∈ {active, candidate, retired}，
    与 CI 的语义一致（active=已确立 / candidate=候选 / retired=已失效）。
    """
    # ⚠️ 2026-12-12（R1 收尾）：**查系统 A**，不再查 CI 本地的 cognition.db。
    #    认知主体统一之后，CI 那份只是迁移的**源**，不再是权威。
    cog_path = _resolve_system_a_db()
    if not cog_path.exists():
        def _no_refs(ref_id: str) -> bool:
            return False

        def _no_status(ref_id: str) -> str | None:
            return None

        return _no_refs, _no_status

    try:
        conn = sqlite3.connect(str(cog_path), timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        def _no_refs(ref_id: str) -> bool:
            return False

        def _no_status(ref_id: str) -> str | None:
            return None

        return _no_refs, _no_status

    def _cache_all() -> dict[str, str]:
        """一次性加载系统 A 里所有认知 id → status，避免逐个查询。

        ⚠️ 系统 A 的表是 `cognition`（不是 CI 的 `nodes`）。
        ⇒ 连历史版本一起查（`superseded`/`retired` 也是合法引用对象，
        只是**不能**用来支撑新目标——由 status 白名单把关）。
        """
        try:
            rows = conn.execute("SELECT id, status FROM cognition")
            return {r["id"]: r["status"] for r in rows}
        except sqlite3.Error:
            return {}

    _cache: dict[str, str] | None = None

    def _get_cache() -> dict[str, str]:
        nonlocal _cache
        if _cache is None:
            _cache = _cache_all()
        return _cache

    def ref_validator(ref_id: str) -> bool:
        return ref_id in _get_cache()

    def ref_status(ref_id: str) -> str | None:
        return _get_cache().get(ref_id)

    return ref_validator, ref_status



def _service_socket_path() -> str | None:
    """账本服务的 socket 路径（没配就没有 ⇒ 走本地直连）。

    ⚠️ **这是"服务模式"的开关**：
    - 配了 ⇒ 全部请求转发给服务进程（它持有权威库）；
    - 没配 ⇒ 现在的行为（本地直连），保持向后兼容。
    """
    path = os.environ.get("CI_LEDGER_SOCKET", "").strip()
    return path or None


#: 本进程打开、需要在退出时关掉的 store（见 _build_store 里的说明）。
_OPEN_STORES: set[Any] = set()


def _close_all_stores() -> None:
    """关掉本次运行打开的所有 store。"""
    while _OPEN_STORES:
        st = _OPEN_STORES.pop()
        try:
            st.close()
        except Exception:               # noqa: BLE001
            pass


def _build_store(*, strict_root: bool = False,
                 require_explicit_db: bool = False) -> GoalStore:
    """构造 GoalStore：解析数据库路径、根目标，接入认知校验。

    `strict_root=True` 时，权威根目标读不到就抛错（不让 Agent 用默认目标自主行动）。
    `require_explicit_db=True` 时，必须显式指定 `CI_GOALS_DB`（写操作专用）。
    """
    if require_explicit_db:
        db_path = _resolve_goals_db_explicit()
        if db_path is None:
            raise GoalError(
                "写操作必须显式指定目标库：请设置环境变量 CI_GOALS_DB "
                "（指向要写入的 goals.db）。不指定就默认写真实库这件事已经踩过——"
                "手工验证时留下的占位数据混进了目标体系。"
                "如果确实要写真实库，就显式把它指出来。")
    else:
        db_path = _resolve_goals_db()
    root_goal = _load_root_goal(strict=strict_root)
    store = GoalStore(db_path, root_goal=root_goal)
    # ⚠️ **连接必须关**：账本服务每个请求都建一个 store，
    #    不关会泄漏连接、其中一个可能**持有写锁**
    #    ⇒ 别的进程写同一本库时报 "database is locked"
    #    （2026-12-12 实测：模型网关记 usage 一直失败，
    #      而错误被 except:pass 吞了 ⇒ 账本永远是 0 ⇒ 额度闸门形同虚设）。
    _OPEN_STORES.add(store)

    validators = _build_cognition_validators()
    if validators is not None:
        store.ref_validator = validators[0]
        store.ref_status = validators[1]

    return store


# ——— JSON 输出工具 ———

def _ensure_utf8_stdout() -> None:
    """把 stdout/stderr 设成 UTF-8。

    ## 为什么（2026-12-12 由 Alpha 自己发现并报上来）

    Windows 控制台默认 GBK ⇒ 目标文本里只要有一个 U+2212（−）
    或 emoji，`json.dumps(..., ensure_ascii=False)` 写出去就抛
    `UnicodeEncodeError` ⇒ **整个目标工具报错**，
    而不是"某一个字符显示不出来"。

    ⇒ 在输出**之前**统一改成 UTF-8（errors="replace" 兜底）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                    # noqa: BLE001
            pass


def _ok(data: dict[str, Any]) -> None:
    """输出成功 JSON 到 stdout。"""
    data["ok"] = True
    sys.stdout.write(json.dumps(data, ensure_ascii=False))
    sys.stdout.write("\n")


def _fail(message: str, *, exc_info: bool = False) -> int:
    """输出错误 JSON 到 stdout，traceback 到 stderr。返回退出码 2。"""
    sys.stdout.write(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    sys.stdout.write("\n")
    if exc_info:
        traceback.print_exc(file=sys.stderr)
    return 2


# ——— 参数解析 ———

def _parse_list(argv: list[str]) -> dict[str, Any]:
    """解析 list 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--status" and i + 1 < len(argv):
            params["status"] = [s.strip() for s in argv[i + 1].split(",") if s.strip()]
            i += 2
        elif argv[i] == "--limit" and i + 1 < len(argv):
            params["limit"] = int(argv[i + 1])
            i += 2
        elif argv[i].startswith("--"):
            i += 1  # 跳过未知参数
        else:
            i += 1
    return params


def _parse_get(argv: list[str]) -> dict[str, Any]:
    """解析 get 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--id" and i + 1 < len(argv):
            params["id"] = argv[i + 1]
            i += 2
        else:
            i += 1
    return params


def _parse_search(argv: list[str]) -> dict[str, Any]:
    """解析 search 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--query" and i + 1 < len(argv):
            params["query"] = argv[i + 1]
            i += 2
        elif argv[i] == "--limit" and i + 1 < len(argv):
            params["limit"] = int(argv[i + 1])
            i += 2
        else:
            i += 1
    return params


def _parse_propose(argv: list[str]) -> dict[str, Any]:
    """解析 propose 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--title" and i + 1 < len(argv):
            params["title"] = argv[i + 1]; i += 2
        elif argv[i] == "--desired-state" and i + 1 < len(argv):
            params["desired_state"] = argv[i + 1]; i += 2
        elif argv[i] == "--why-contributes" and i + 1 < len(argv):
            params["why_contributes"] = argv[i + 1]; i += 2
        elif argv[i] == "--cognition-refs" and i + 1 < len(argv):
            val = argv[i + 1]
            params["cognition_refs"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--falsifier-or-retire" and i + 1 < len(argv):
            params["falsifier_or_retire"] = argv[i + 1]; i += 2
        elif argv[i] == "--parent-ids" and i + 1 < len(argv):
            val = argv[i + 1]
            params["parent_ids"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--uncertainty" and i + 1 < len(argv):
            params["uncertainty"] = argv[i + 1]; i += 2
        elif argv[i] == "--dependencies" and i + 1 < len(argv):
            val = argv[i + 1]
            params["dependencies"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--review-condition" and i + 1 < len(argv):
            params["review_condition"] = argv[i + 1]; i += 2
        elif argv[i] == "--evidence-basis" and i + 1 < len(argv):
            params["evidence_basis"] = argv[i + 1]; i += 2
        elif argv[i] == "--evidence-note" and i + 1 < len(argv):
            params["evidence_note"] = argv[i + 1]; i += 2
        elif argv[i] == "--activate":
            params["activate"] = True; i += 1
        else:
            i += 1
    return params


def _parse_revise(argv: list[str]) -> dict[str, Any]:
    """解析 revise 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--id" and i + 1 < len(argv):
            params["id"] = argv[i + 1]; i += 2
        elif argv[i] == "--title" and i + 1 < len(argv):
            params["title"] = argv[i + 1]; i += 2
        elif argv[i] == "--desired-state" and i + 1 < len(argv):
            params["desired_state"] = argv[i + 1]; i += 2
        elif argv[i] == "--why-contributes" and i + 1 < len(argv):
            params["why_contributes"] = argv[i + 1]; i += 2
        elif argv[i] == "--cognition-refs" and i + 1 < len(argv):
            val = argv[i + 1]
            params["cognition_refs"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--falsifier-or-retire" and i + 1 < len(argv):
            params["falsifier_or_retire"] = argv[i + 1]; i += 2
        elif argv[i] == "--uncertainty" and i + 1 < len(argv):
            params["uncertainty"] = argv[i + 1]; i += 2
        elif argv[i] == "--dependencies" and i + 1 < len(argv):
            val = argv[i + 1]
            params["dependencies"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--review-condition" and i + 1 < len(argv):
            params["review_condition"] = argv[i + 1]; i += 2
        elif argv[i] == "--evidence-basis" and i + 1 < len(argv):
            params["evidence_basis"] = argv[i + 1]; i += 2
        elif argv[i] == "--evidence-note" and i + 1 < len(argv):
            params["evidence_note"] = argv[i + 1]; i += 2
        elif argv[i] == "--reason" and i + 1 < len(argv):
            params["reason"] = argv[i + 1]; i += 2
        else:
            i += 1
    return params


def _resolve_scope(params: dict[str, Any]) -> str:
    """激活作用域（= 当前认知活动）。

    ⚠️ 2026-12-12（R1，用户指出）：激活**不该跨会话泄漏**——
    今天激活了目标 A、没取消激活，明天的会话不该还把 A 当"当前激活"。
    长期运行后会积累出一堆"激活中"的目标，又回到最初要解决的问题。

    ⇒ 激活记录带 **scope**（DSH 侧传 session id），工作集按 scope 查。
    缺 scope 时退回 "default"（单机单会话的退化情形）。
    """
    val = params.get("scope")
    return str(val) if val else "default"


def _parse_activate(argv: list[str]) -> dict[str, Any]:
    """解析 activate / deactivate 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--id" and i + 1 < len(argv):
            params["id"] = argv[i + 1]; i += 2
        elif argv[i] == "--reason" and i + 1 < len(argv):
            params["reason"] = argv[i + 1]; i += 2
        elif argv[i] == "--scope" and i + 1 < len(argv):
            params["scope"] = argv[i + 1]; i += 2
        else:
            i += 1
    return params


def _parse_activated(argv: list[str]) -> dict[str, Any]:
    """解析 activated 子命令参数（当前工作集）。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--limit" and i + 1 < len(argv):
            params["limit"] = argv[i + 1]; i += 2
        elif argv[i] == "--scope" and i + 1 < len(argv):
            params["scope"] = argv[i + 1]; i += 2
        else:
            i += 1
    return params


def _cmd_activate(params: dict[str, Any]) -> int:
    """把目标放进**当前工作集**（激活）。

    ⚠️ 激活**不改变**存续状态（`status`）。
    「长期有效」与「当前激活」是两件事（R1，用户 2026-12-12）。
    """
    goal_id = params.get("id")
    if not goal_id:
        return _fail("缺少必需参数 --id")
    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    if not store.goal(goal_id):
        return _fail(f"目标不存在: {goal_id}")
    out = store.activate(goal_id, reason=params.get("reason", ""),
                         scope=_resolve_scope(params))
    _ok(out)
    return 0


def _cmd_deactivate(params: dict[str, Any]) -> int:
    """把目标移出当前工作集（**不改变存续状态**）。"""
    goal_id = params.get("id")
    if not goal_id:
        return _fail("缺少必需参数 --id")
    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    if not store.goal(goal_id):
        return _fail(f"目标不存在: {goal_id}")
    out = store.deactivate(goal_id, reason=params.get("reason", ""),
                           scope=_resolve_scope(params))
    _ok(out)
    return 0


def _cmd_activated(params: dict[str, Any]) -> int:
    """列出当前工作集（本次认知活动在关注的目标）。"""
    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    limit = int(params.get("limit") or 20)
    rows = store.activated(limit=limit, scope=_resolve_scope(params))
    _ok({"activated": [{"id": g["id"], "title": g["title"],
                        "status": g["status"],
                        "why_contributes": g.get("why_contributes", ""),
                        "falsifier_or_retire": g.get("falsifier_or_retire", ""),
                        "last_activated_at": g.get("last_activated_at")}
                       for g in rows],
         "count": len(rows)})
    return 0


def _parse_set_status(argv: list[str]) -> dict[str, Any]:
    """解析 set_status 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--id" and i + 1 < len(argv):
            params["id"] = argv[i + 1]; i += 2
        elif argv[i] == "--status" and i + 1 < len(argv):
            params["status"] = argv[i + 1]; i += 2
        elif argv[i] == "--reason" and i + 1 < len(argv):
            params["reason"] = argv[i + 1]; i += 2
        else:
            i += 1
    return params


def _parse_events(argv: list[str]) -> dict[str, Any]:
    """解析 events 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--id" and i + 1 < len(argv):
            params["id"] = argv[i + 1]; i += 2
        elif argv[i] == "--limit" and i + 1 < len(argv):
            params["limit"] = int(argv[i + 1]); i += 2
        else:
            i += 1
    return params


def _parse_injection(argv: list[str]) -> dict[str, Any]:
    """解析 injection 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--budget-tokens" and i + 1 < len(argv):
            params["budget_tokens"] = int(argv[i + 1]); i += 2
        elif argv[i] == "--max-goals" and i + 1 < len(argv):
            params["max_goals"] = int(argv[i + 1]); i += 2
        elif argv[i] == "--scope" and i + 1 < len(argv):
            params["scope"] = argv[i + 1]; i += 2
        elif argv[i] == "--no-scope":
            params["no_scope"] = True; i += 1
        else:
            i += 1
    return params


# ——— 子命令处理 ———

def _cmd_list(params: dict[str, Any]) -> int:
    """列出目标。"""
    store = _build_store(strict_root=params.get("strict_root", False))
    status_list = params.get("status")
    limit = params.get("limit", 50)

    if status_list:
        # 多状态：逐个查询后合并
        all_goals: list[dict] = []
        seen: set[str] = set()
        for s in status_list:
            if s in STATUSES:
                for g in store.goals(status=s, limit=limit):
                    if g["id"] not in seen:
                        all_goals.append(g)
                        seen.add(g["id"])
        # 按 updated_at 降序
        all_goals.sort(key=lambda g: g.get("updated_at") or "", reverse=True)
        all_goals = all_goals[:limit]
    else:
        all_goals = store.goals(status=None, limit=limit)

    _ok({"goals": all_goals})
    return 0


def _cmd_get(params: dict[str, Any]) -> int:
    """取单个目标详情。"""
    goal_id = params.get("id")
    if not goal_id:
        return _fail("缺少必需参数 --id")

    store = _build_store(strict_root=params.get("strict_root", False))
    goal = store.goal(goal_id)
    if not goal:
        return _fail(f"目标不存在: {goal_id}")

    children = store.children(goal_id)
    events = store.events(goal_id)
    tasks = store.tasks(goal_id=goal_id)

    _ok({"goal": goal, "children": children, "events": events, "tasks": tasks})
    return 0


def _cmd_search(params: dict[str, Any]) -> int:
    """按关键词搜目标。

    匹配 title / desired_state / why_contributes / falsifier_or_retire 四个字段，
    大小写不敏感，子串匹配。多个关键词（空格分隔）取交集。
    """
    query = params.get("query")
    if not query:
        return _fail("缺少必需参数 --query")

    limit = params.get("limit", 10)
    keywords = [kw.lower() for kw in query.split() if kw]

    store = _build_store(strict_root=params.get("strict_root", False))
    # 取所有非 retired 目标做内存过滤（数据量小，足够）
    candidates = store.goals(status=None, limit=500)
    matches: list[dict] = []
    for g in candidates:
        # 拼接四个可搜索字段
        haystack = " ".join([
            g.get("title") or "",
            g.get("desired_state") or "",
            g.get("why_contributes") or "",
            g.get("falsifier_or_retire") or "",
        ]).lower()
        if all(kw in haystack for kw in keywords):
            matches.append(g)
        if len(matches) >= limit:
            break

    _ok({"goals": matches})
    return 0


def _cmd_propose(params: dict[str, Any]) -> int:
    """提出新目标。"""
    required = ["title", "desired_state", "why_contributes", "falsifier_or_retire"]
    missing = [k for k in required if not params.get(k)]
    if missing:
        return _fail(f"缺少必需参数: {missing}")

    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    try:
        goal_id = store.propose(
            title=params["title"],
            desired_state=params["desired_state"],
            why_contributes=params["why_contributes"],
            cognition_refs=params.get("cognition_refs", []),
            falsifier_or_retire=params["falsifier_or_retire"],
            parent_ids=params.get("parent_ids", []),
            uncertainty=params.get("uncertainty", ""),
            dependencies=params.get("dependencies", []),
            review_condition=params.get("review_condition", ""),
            evidence_basis=params.get("evidence_basis", ""),
            evidence_note=params.get("evidence_note", ""),
            activate=params.get("activate", False),
        )
        _ok({"goal_id": goal_id})
        return 0
    except GoalError as e:
        return _fail(str(e))


def _cmd_revise(params: dict[str, Any]) -> int:
    """修订目标。"""
    goal_id = params.get("id")
    if not goal_id:
        return _fail("缺少必需参数 --id")

    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    # 检查目标是否存在
    if not store.goal(goal_id):
        return _fail(f"目标不存在: {goal_id}")

    # 构建要修订的字段（只传非 None 的）
    kwargs: dict[str, Any] = {}
    for key in ("title", "desired_state", "why_contributes", "falsifier_or_retire",
                "uncertainty", "reason"):
        val = params.get(key)
        if val is not None:
            kwargs[key] = val
    for list_key in ("cognition_refs", "dependencies"):
        val = params.get(list_key)
        if val is not None:
            kwargs[list_key] = val
    for str_key in ("review_condition", "evidence_basis", "evidence_note"):
        val = params.get(str_key)
        if val is not None:
            kwargs[str_key] = val

    try:
        result = store.revise(goal_id, **kwargs)
        _ok({"goal": result})
        return 0
    except GoalError as e:
        return _fail(str(e))


def _cmd_set_status(params: dict[str, Any]) -> int:
    """改目标状态。"""
    goal_id = params.get("id")
    status = params.get("status")
    if not goal_id:
        return _fail("缺少必需参数 --id")
    if not status:
        return _fail("缺少必需参数 --status")
    if status not in STATUSES:
        return _fail(f"未知状态 {status}（允许：{STATUSES}）")

    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    if not store.goal(goal_id):
        return _fail(f"目标不存在: {goal_id}")

    try:
        store.set_status(goal_id, status, reason=params.get("reason", ""))
        goal = store.goal(goal_id)
        _ok({"goal": goal})
        return 0
    except GoalError as e:
        return _fail(str(e))


def _parse_reparent(argv: list[str]) -> dict[str, Any]:
    """解析 reparent 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--id" and i + 1 < len(argv):
            params["id"] = argv[i + 1]; i += 2
        elif argv[i] == "--parent-ids" and i + 1 < len(argv):
            val = argv[i + 1]
            # 空字符串表示"清空父目标"——要能和"没传"区分开。
            params["parent_ids"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--reason" and i + 1 < len(argv):
            params["reason"] = argv[i + 1]; i += 2
        else:
            i += 1
    return params


def _cmd_reparent(params: dict[str, Any]) -> int:
    """改变目标的父目标集合（重组目标结构）。"""
    goal_id = params.get("id")
    if not goal_id:
        return _fail("缺少必需参数 --id")
    if "parent_ids" not in params:
        return _fail("缺少必需参数 --parent-ids（传空字符串表示清空父目标）")

    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    if not store.goal(goal_id):
        return _fail(f"目标不存在: {goal_id}")
    try:
        goal = store.reparent(goal_id, parent_ids=params["parent_ids"],
                              reason=params.get("reason", ""))
        _ok({"goal": goal})
        return 0
    except GoalError as e:
        return _fail(str(e))


def _parse_merge(argv: list[str]) -> dict[str, Any]:
    """解析 merge 子命令参数。"""
    params: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--ids" and i + 1 < len(argv):
            val = argv[i + 1]
            params["ids"] = [s.strip() for s in val.split(",") if s.strip()] if val else []
            i += 2
        elif argv[i] == "--into" and i + 1 < len(argv):
            params["into"] = argv[i + 1]; i += 2
        elif argv[i] == "--reason" and i + 1 < len(argv):
            params["reason"] = argv[i + 1]; i += 2
        else:
            i += 1
    return params


def _cmd_merge(params: dict[str, Any]) -> int:
    """把若干目标合并进另一个目标（源目标退役，保留记录）。"""
    ids = params.get("ids") or []
    into = params.get("into")
    if not ids:
        return _fail("缺少必需参数 --ids（要合并的目标 id，逗号分隔）")
    if not into:
        return _fail("缺少必需参数 --into（合并到的目标 id）")

    store = _build_store(strict_root=params.get("strict_root", False),
                         require_explicit_db=True)
    if not store.goal(into):
        return _fail(f"目标不存在: {into}")
    missing = [i for i in ids if not store.goal(i)]
    if missing:
        return _fail(f"目标不存在: {missing}")
    try:
        store.merge(ids, into=into, reason=params.get("reason", ""))
        _ok({"into": into, "merged": ids,
             "goals": [store.goal(i) for i in ids]})
        return 0
    except GoalError as e:
        return _fail(str(e))


def _cmd_events(params: dict[str, Any]) -> int:
    """目标演化事件流。"""
    goal_id = params.get("id")
    limit = params.get("limit", 50)
    store = _build_store(strict_root=params.get("strict_root", False))
    events = store.events(goal_id=goal_id, limit=limit)
    _ok({"events": events})
    return 0


def _cmd_injection(params: dict[str, Any]) -> int:
    """取上下文注入块；身份未知时只列长期索引，不混入共享 default 工作集。"""
    budget_tokens = params.get("budget_tokens", 1500)
    max_goals = params.get("max_goals", 6)
    store = _build_store(strict_root=params.get("strict_root", False))
    result = store.injection(budget_tokens=budget_tokens, max_goals=max_goals,
                             scope=_resolve_scope(params), workset_known=not params.get("no_scope", False))
    _ok(result)
    return 0


# ——— 主入口 ———

_SUBCOMMANDS: dict[str, tuple] = {
    "list":      (_parse_list,      _cmd_list),
    "get":       (_parse_get,       _cmd_get),
    "search":    (_parse_search,    _cmd_search),
    "propose":   (_parse_propose,   _cmd_propose),
    "revise":    (_parse_revise,    _cmd_revise),
    "set_status":(_parse_set_status,_cmd_set_status),
    "activate":  (_parse_activate,  _cmd_activate),
    "deactivate":(_parse_activate,  _cmd_deactivate),
    "activated": (_parse_activated, _cmd_activated),
    "events":    (_parse_events,    _cmd_events),
    "injection": (_parse_injection, _cmd_injection),
    "reparent":  (_parse_reparent,  _cmd_reparent),
    "merge":     (_parse_merge,     _cmd_merge),
}


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。

    Args:
        argv: 命令行参数列表（不含脚本名）。None 时用 sys.argv[1:]。

    Returns:
        退出码：0 成功，2 失败。
    """
    if argv is None:
        argv = sys.argv[1:]

    # ⚠️ 先把 stdout/stderr 换成 UTF-8（Windows 控制台默认 GBK，
    #    目标文本里出现 U+2212 之类的字符就会让整个命令报错）。
    _ensure_utf8_stdout()

    # ⚠️ 全局开关：--strict-root 让"权威根目标读不到"变成显式失败。
    #    Alpha 正式自主运行必须用它（读不到根目标就不该自主行动）；
    #    测试与首次部署用默认的宽松模式。
    strict_root = "--strict-root" in argv
    argv = [a for a in argv if a != "--strict-root"]

    if not argv:
        return _fail("缺少子命令。可用：list / get / search / propose / revise / "
                     "set_status / activate / deactivate / activated / events / injection / reparent / merge")

    sub = argv[0]
    if sub not in _SUBCOMMANDS:
        return _fail(f"未知子命令: {sub}。可用：list / get / search / propose / revise / "
                     f"set_status / activate / deactivate / activated / events / injection / reparent / merge")

    # ⚠️ R0.5：账本**服务模式**。
    #
    # 若设了 `CI_LEDGER_SOCKET`，说明调用方**没有**库的写权限
    # （Alpha 跑在独立身份下）⇒ 转发给持有权威库的服务进程，
    # 而不是自己打开 SQLite。
    #
    # 为什么必须这样（2026-12-12 实测）：
    #   Alpha 以 alpha-svc 身份跑时，`GoalStore.__init__` 的
    #   `executescript(SCHEMA)`（建表）会失败 ⇒
    #   `sqlite3.OperationalError: unable to open database file`
    #   ⇒ **连只读操作都做不了**（建表在 __init__ 里）。
    #
    # ⇒ 服务模式下，CLI 不碰文件、不开库，只发一条 JSON 请求。
    socket_path = os.environ.get("CI_LEDGER_SOCKET")
    if socket_path:
        from ci.v3.ledger_service import LedgerClient, _GOAL_SUBCOMMANDS
        if sub not in _GOAL_SUBCOMMANDS:
            return _fail(f"服务模式不允许该子命令: {sub}")
        client = LedgerClient(socket_path)
        result = client.goal(sub, argv[1:])
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2

    parse_fn, cmd_fn = _SUBCOMMANDS[sub]
    try:
        params = parse_fn(argv[1:])
        # 全局开关对所有子命令生效（读权威根目标，缺了就显式失败）。
        params["strict_root"] = strict_root
        try:
            return cmd_fn(params)
        finally:
            # ⚠️ 关掉 store：账本服务每个请求都建一个，
            #    不关会一直留着、可能**持有写锁**
            #    ⇒ 别的进程写同一本账报 "database is locked"
            #    （2026-12-12 实测：模型网关记 usage 一直失败）。
            _close_all_stores()
    except (ValueError, TypeError) as e:
        return _fail(f"参数解析错误: {e}")
    except GoalError as e:
        return _fail(str(e))
    except Exception:
        return _fail("内部错误", exc_info=True)


if __name__ == "__main__":
    sys.exit(main())