"""V3 预算账本的 JSON CLI 契约层：供 DSH 侧预算插件通过 execFile 调用。

设计判据与 `goal_cli.py` 同构：
- **成功时 stdout 只输出一个 JSON 对象**，退出码 0。
- **失败时 stdout 输出 {"ok":false,"error":"..."}**，退出码 2。
  traceback 打到 stderr——**绝对不把 traceback 打到 stdout**。
- 写操作（reserve / settle / void / set-limit）必须显式 `CI_BUDGET_DB`，
  否则拒绝执行。

## 为什么需要这一层（2026-12-12，B2-2 实测后）

预算网关的拦截点是 **`llm/stream`**（DSH 的 LLM 服务层 waterfall）。
实测（mock provider 物理 HTTP 层对账）：

- 与物理补全请求**严格 1:1**，含每一次重试（429 场景 7↔7、流中断 7↔7、
  402 场景 2↔2），并发子 Agent 下也成立；
- `options` 是完整 `GenerateOptions`：provider / model / messages / system /
  tools / maxTokens / purpose ⇒ **能估输入规模**；
- 包裹 chunk 迭代器即可抽到 `{type:"usage",usage}` ⇒ **能结算**；
- 监听器 throw ⇒ **物理请求 0** ⇒ 有否决权。

对照 `agent/request`：payload 只有 `{agent,turn,step,signal}`，
拿不到 provider/model/messages/maxTokens ⇒ 既估不出输入、也拿不到 usage，
**只能做事后统计，做不了预留**。

DSH 侧是 Node，账本在 Python 侧（`ci/v3/budget.py:BudgetGateway`）。
⇒ 与 goal-tools 同构：JS 插件只做薄适配，业务逻辑全在 Python 侧。

## 子命令

    reserve    --day D --est-input N --max-output M [--pool P] [--meta JSON]
    settle     --reservation-id R [--input-tokens N] [--output-tokens N]
               [--provider S] [--model S] [--request-id S] [--note S]
               [--usage-missing]
    void       --reservation-id R [--note S]
    report     --day D [--pool P]
    set-limit  --day D --limit-tokens N [--pool P]
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from ci.v3.budget import BudgetExceeded, BudgetGateway, DEFAULT_POOL

DEFAULT_BUDGET_DB = Path(
    os.environ.get("DSH_V3_ROOT", os.path.expanduser("~/.dsh-v3"))
) / "data" / "budget.db"


def _resolve_budget_db() -> Path:
    """预算库路径。CI_BUDGET_DB 优先；否则用 DSH V3 默认路径。"""
    raw = os.environ.get("CI_BUDGET_DB")
    return Path(raw) if raw else DEFAULT_BUDGET_DB


def _resolve_budget_db_explicit() -> Path | None:
    """写操作用：**必须显式指定**。

    与目标库同一条纪律（2026-12-11 在 goals.db 上踩过）：
    写操作若隐式落到默认库，手工验证就会污染真实账本。
    """
    raw = os.environ.get("CI_BUDGET_DB")
    return Path(raw) if raw else None


def _ok(data: dict[str, Any]) -> None:
    data["ok"] = True
    sys.stdout.write(json.dumps(data, ensure_ascii=False))
    sys.stdout.write("\n")


def _fail(message: str, *, exc_info: bool = False) -> int:
    sys.stdout.write(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    sys.stdout.write("\n")
    if exc_info:
        traceback.print_exc(file=sys.stderr)
    return 2


def _gateway(*, write: bool) -> BudgetGateway:
    db = _resolve_budget_db_explicit() if write else _resolve_budget_db()
    if write and db is None:
        raise ValueError(
            "写操作必须显式指定预算库：请设置环境变量 CI_BUDGET_DB"
            "（指向要写入的 budget.db）。不指定就默认写真实库这件事在目标库上已经踩过。")
    # ⚠️ **连接必须关**：账本服务每个请求都会开一个，
    #    不关的话连接会一直留着、其中一个可能**持有写锁**
    #    ⇒ 别的进程写同一本账时报 "database is locked"
    #    （2026-12-12 实测：模型网关记 usage 一直失败，
    #      而错误被 except:pass 吞了 ⇒ 账本永远是 0 ⇒ 额度闸门形同虚设）。
    gw = BudgetGateway(db)  # type: ignore[arg-type]
    _OPEN_GATEWAYS.add(gw)
    return gw


def _close_all() -> None:
    """关掉本次运行打开的所有连接。

    ⚠️ 账本服务每个请求都会开一个 `BudgetGateway`；不关的话连接一直留着，
    其中一个可能**持有写锁** ⇒ 别的进程写同一本账时报 "database is locked"
    （2026-12-12 实测：模型网关记 usage 一直失败，而错误被 `except: pass`
    吞了 ⇒ 账本永远是 0 ⇒ 额度闸门形同虚设）。
    """
    while _OPEN_GATEWAYS:
        gw = _OPEN_GATEWAYS.pop()
        try:
            gw.close()
        except Exception:                       # noqa: BLE001
            pass


def _arg(argv: list[str], name: str, default: str | None = None) -> str | None:
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def _flag(argv: list[str], name: str) -> bool:
    return name in argv


def _int_arg(argv: list[str], name: str, default: int | None = None) -> int | None:
    raw = _arg(argv, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} 必须是整数，收到 {raw!r}")


# ——— 子命令 ———

def _cmd_reserve(params: dict[str, Any]) -> int:
    argv = params["argv"]
    day = _arg(argv, "--day")
    if not day:
        raise ValueError("缺少 --day")
    est_input = _int_arg(argv, "--est-input", 0) or 0
    max_output = _int_arg(argv, "--max-output", 0) or 0
    pool = _arg(argv, "--pool", DEFAULT_POOL) or DEFAULT_POOL
    meta_raw = _arg(argv, "--meta")
    meta: dict[str, Any] = {}
    if meta_raw:
        try:
            meta = json.loads(meta_raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--meta 不是合法 JSON: {exc}")

    gw = _gateway(write=True)
    try:
        res = gw.reserve(day, est_input, max_output, pool=pool, meta=meta)
    except BudgetExceeded as exc:
        # ⚠️ 额度不足**不是内部错误**：插件靠这个拒绝请求。
        #    所以返回 ok:false + error_code=budget_exceeded，退出码 2。
        _fail(str(exc))
        return 2
    _ok({"reservation_id": res.id, "day": res.day, "pool": res.pool,
         "reserved": res.reserved, "remaining": gw.remaining(day, pool)})
    return 0


def _cmd_settle(params: dict[str, Any]) -> int:
    argv = params["argv"]
    rid = _arg(argv, "--reservation-id")
    if not rid:
        raise ValueError("缺少 --reservation-id")
    usage_missing = _flag(argv, "--usage-missing")
    provider = _arg(argv, "--provider", "") or ""
    model = _arg(argv, "--model", "") or ""
    request_id = _arg(argv, "--request-id", "") or ""
    note = _arg(argv, "--note", "") or ""
    reasoning = _int_arg(argv, "--reasoning-tokens", 0) or 0
    # ⚠️ 缓存命中的输入也要计入 billed（三个字段互斥，见 budget.py 的说明）
    cache = _int_arg(argv, "--cache-tokens", 0) or 0

    gw = _gateway(write=True)
    # ⚠️ day/pool/reserved 必须**从账本里读**，不能由调用方拼
    #    （见 BudgetGateway.load() 的说明：拼出来的会把结算写进错误的池）。
    res = gw.load(rid)
    if usage_missing:
        # ⚠️ 失败/无 usage 的请求：**按预留额（保守上界）计入**，不记 0。
        out = gw.settle(res, input_tokens=None, output_tokens=None,
                        provider=provider, model=model, request_id=request_id,
                        reasoning_tokens=reasoning, cache_tokens=cache,
                        cost_basis="error", note=note or "usage 缺失，按预留额计入")
    else:
        it = _int_arg(argv, "--input-tokens")
        ot = _int_arg(argv, "--output-tokens")
        out = gw.settle(res, input_tokens=it, output_tokens=ot,
                        provider=provider, model=model, request_id=request_id,
                        reasoning_tokens=reasoning, cache_tokens=cache,
                        cost_basis="reported", note=note)
    _ok(out)
    return 0


def _cmd_void(params: dict[str, Any]) -> int:
    argv = params["argv"]
    rid = _arg(argv, "--reservation-id")
    if not rid:
        raise ValueError("缺少 --reservation-id")
    note = _arg(argv, "--note", "") or ""
    gw = _gateway(write=True)
    gw.void(gw.load(rid), note)
    _ok({"reservation_id": rid, "voided": True})
    return 0


def _cmd_reap(params: dict[str, Any]) -> int:
    """回收"持有进程已死"的 held 预留。

    ⚠️ 判据是**进程存活**，不是时间。别的机器上的预留动不了
    （本机判不了死活）⇒ 保守留着。
    """
    argv = params["argv"]
    day = _arg(argv, "--day")
    pool = _arg(argv, "--pool", DEFAULT_POOL) or DEFAULT_POOL
    host = _arg(argv, "--host")
    gw = _gateway(write=True)
    reaped = gw.reap_stale(day=day, pool=pool, host=host)
    _ok({"reaped": len(reaped), "reservations": reaped})
    return 0


def _cmd_report(params: dict[str, Any]) -> int:
    argv = params["argv"]
    day = _arg(argv, "--day")
    if not day:
        raise ValueError("缺少 --day")
    gw = _gateway(write=False)
    out = gw.report(day)
    # ⚠️ 超发状态要显眼——"已用 > 上限"是估算偏低造成的，
    #    运行者必须能一眼看到（而且此时网关会停止新增调用）。
    for name, p in (out.get("pools") or {}).items():
        limit = int(p.get("limit") or 0)
        spent = int(p.get("spent") or 0)
        p["over_limit"] = bool(limit > 0 and spent > limit)
        p["over_by"] = max(0, spent - limit)
    _ok(out)
    return 0


def _cmd_calibration(params: dict[str, Any]) -> int:
    """按模型汇总"预留 vs 实际"的偏差——用来校准估算系数。"""
    argv = params["argv"]
    day = _arg(argv, "--day")
    if not day:
        raise ValueError("缺少 --day")
    pool = _arg(argv, "--pool", DEFAULT_POOL) or DEFAULT_POOL
    gw = _gateway(write=False)
    _ok(gw.calibration(day, pool))
    return 0


def _cmd_set_limit(params: dict[str, Any]) -> int:
    argv = params["argv"]
    day = _arg(argv, "--day")
    if not day:
        raise ValueError("缺少 --day")
    limit = _int_arg(argv, "--limit-tokens")
    if not limit or limit <= 0:
        raise ValueError("--limit-tokens 必须是正整数")
    pool = _arg(argv, "--pool", DEFAULT_POOL) or DEFAULT_POOL
    gw = _gateway(write=True)
    gw.set_limit(day, limit, pool=pool)
    _ok({"day": day, "pool": pool, "limit_tokens": limit,
         "remaining": gw.remaining(day, pool)})
    return 0


def _service_socket_path() -> str | None:
    """账本服务的 socket 路径（没配就没有 ⇒ 走本地直连）。

    ⚠️ 与 `goal_cli._service_socket_path()` 同源：
    配了 ⇒ 请求转发给持有权威库的服务进程，
    Alpha 就**不需要**（也做不到）直接打开 SQLite。
    """
    import os
    path = os.environ.get("CI_LEDGER_SOCKET", "").strip()
    return path or None



_OPEN_GATEWAYS: set = set()

_SUBCOMMANDS = {
    "reserve": _cmd_reserve,
    "settle": _cmd_settle,
    "void": _cmd_void,
    "report": _cmd_report,
    "calibration": _cmd_calibration,
    "reap": _cmd_reap,
    "set-limit": _cmd_set_limit,
}


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        return _fail("缺少子命令。可用：" + " / ".join(_SUBCOMMANDS))
    sub = argv[0]
    if sub not in _SUBCOMMANDS:
        return _fail(f"未知子命令: {sub}。可用：" + " / ".join(_SUBCOMMANDS))
    # ⚠️ **服务模式**：配了 socket 就转发给服务进程。
    #    R0.5 的隔离要求：Alpha 不得直接碰权威账本。
    #    （Alpha 自己的预算记账 reserve/settle **不**对外开放——
    #      那是网关插件自己的路径，见 ledger_service._BUDGET_SUBCOMMANDS。）
    sock = _service_socket_path()
    if sock:
        try:
            from ci.v3.ledger_service import LedgerClient
            client = LedgerClient(sock)
            out = client.budget(sub, argv[1:])
        except Exception as exc:  # noqa: BLE001
            return _fail(f"账本服务不可达: {exc}")
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("ok") else 2
    try:
        try:
            return _SUBCOMMANDS[sub]({"argv": argv[1:]})
        finally:
            # ⚠️ 每次 CLI 调用结束都要关连接——
            #    否则账本服务里堆积的连接会持有写锁，
            #    别的进程写同一本账就报 "database is locked"。
            _close_all()
    except (ValueError, TypeError) as exc:
        return _fail(f"参数解析错误: {exc}")
    except Exception:
        return _fail("内部错误", exc_info=True)


if __name__ == "__main__":
    raise SystemExit(main())
