"""B04：blocked 目标的自动复评——资源补上后自己恢复。

2026-12-07 补。

## 为什么需要

实测（真实 goals.db）：6 条目标里 1 条 blocked（"缺批量日内分钟数据"）。
而 5 次自主研究的结论全是"今天没有值得推进的"，全部卡在同一处：
**日内分钟数据不可得**。

没有复评机制时，blocked 就是**终态**——目标卡住 → 记 blocked → 永远不再看它。
哪怕资源后来补上了（数据接口通了、权限给了、工具加了），它也躺在那儿。
这正是审阅 B04 指出的问题。

## 复评靠什么触发

**不靠时间，靠证据。** "过了几天就复评"是错的做法——资源没补，复评只是
再撞一次同样的墙。

正确的触发条件是**卡点所指的东西真的变了**。所以复评需要一张
"卡点 → 解除条件"的对照表，由调用方（知道当前有哪些工具/数据/权限可用的人）
提供。复评器做的是**对照**：

    卡点描述里提到的能力，现在能用了吗？

对照的粒度是**能力名**，不是自然语言全文匹配——卡点是人/模型写的
自由文本，能力是工具名/端点名/权限名。所以映射表由人给：

    {"批量日内分钟数据": "intraday_minutes_batch"}

## 复评做什么

1. 取出所有 blocked 目标
2. 对每个目标，找它最近一次 block 事件的原因
3. 把原因里的能力名映射到当前可用的能力集合
4. **全部解除** → 目标恢复 active（并记 reason：凭什么恢复）
5. **部分解除** → 仍 blocked，但更新"还差什么"（这比原卡点更精确）
6. **无法判定** → 不动（不猜）

## 为什么不自动恢复成 active

恢复 active 意味着"这个目标现在该被推进"。但**卡点解除 ≠ 目标可推进**：
可能目标本身已经过时（数据来了才发现假设不成立）。
所以恢复只是**让它重新进入候选池**，由 B02 的目标选择按证据排序决定
本轮是否真的做它。这保持了"选择依据可核验"的原则。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

# 能力名在卡点文本里的提及形式——够用即可，不追求完备。
# 标识符形态（工具名、端点名），如 intraday_minutes_batch。
_CAPABILITY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass
class BlockedReview:
    """一次复评的结果。"""

    resumed: list[dict] = field(default_factory=list)     # 恢复 active 的目标
    still_blocked: list[dict] = field(default_factory=list)  # 仍 blocked（原因更新）
    skipped: list[dict] = field(default_factory=list)      # 无法判定，未动
    checked: int = 0

    def as_dict(self) -> dict:
        return {"checked": self.checked,
                "resumed": list(self.resumed),
                "still_blocked": list(self.still_blocked),
                "skipped": list(self.skipped)}


def _mentioned_capabilities(text: str) -> set[str]:
    """从卡点文本里抽出"能力名"候选（标识符形态的词）。"""
    return {m.group(0) for m in _CAPABILITY_PATTERN.finditer(str(text or ""))}


def _match_blocker(blocker: str, capability_map: dict[str, str]) -> set[str]:
    """把卡点文本映射成它依赖的能力集合。

    `capability_map`: {能力描述片段 → 当前可用的能力名}。
    只有在当前**不可用**的能力集合里出现的依赖才算"还差"。
    """
    needed: set[str] = set()
    text = str(blocker or "")
    for fragment, capability in capability_map.items():
        if fragment and fragment in text:
            needed.add(capability)
    return needed


def review_blocked_goals(goals: Any, *, capability_map: dict[str, str],
                         available: Iterable[str],
                         reason_prefix: str = "卡点已解除",
                         dry_run: bool = True) -> BlockedReview:
    """复评所有 blocked 目标。

    参数：
    - `capability_map`：{卡点文本片段 → 能力名}。**必须由调用方给**——
      卡点是人写的自由文本，没有可靠的办法从文本反推能力名。
    - `available`：当前可用的能力名集合（工具名 / 端点名 / 权限名）。
    - `dry_run`：True 时只报告不落库（默认 True——复评会改目标状态，
      应当先看一眼再落）。

    返回 `BlockedReview`。
    """
    out = BlockedReview()
    available_set = set(available or ())
    blocked = goals.goals(status="blocked", limit=200)
    out.checked = len(blocked)

    for goal in blocked:
        gid = goal["id"]
        # 最近一次 block 事件的原因 = 卡点描述
        events = [e for e in goals.events(gid, limit=50) if e.get("action") == "block"]
        if not events:
            out.skipped.append({"goal_id": gid, "reason": "没有 block 事件，无法确定卡点"})
            continue
        blocker = str(events[0].get("reason") or "").strip()
        if not blocker:
            out.skipped.append({"goal_id": gid, "reason": "block 事件没有写原因"})
            continue

        needed = _match_blocker(blocker, capability_map)
        if not needed:
            out.skipped.append({"goal_id": gid,
                                "reason": f"卡点未映射到任何已知能力，无法判定：{blocker[:80]}"})
            continue

        missing = sorted(needed - available_set)
        if not missing:
            # 全部解除 → 恢复 active
            entry = {"goal_id": gid, "title": goal.get("title", ""),
                     "blocker": blocker, "resolved": sorted(needed)}
            if dry_run:
                out.resumed.append({**entry, "action": "would_resume"})
            else:
                goals.set_status(gid, "active",
                                 reason=f"{reason_prefix}：{', '.join(sorted(needed))}")
                goals.review(gid, note=f"自动复评：{reason_prefix}")
                out.resumed.append({**entry, "action": "resumed"})
        else:
            # 还差一部分 → 仍是 blocked，但把"还差什么"写清楚
            entry = {"goal_id": gid, "title": goal.get("title", ""),
                     "blocker": blocker, "missing": missing}
            if dry_run:
                out.still_blocked.append({**entry, "action": "would_update"})
            else:
                goals.set_status(gid, "blocked",
                                 reason=f"还差：{', '.join(missing)}（原卡点：{blocker[:120]}）")
                out.still_blocked.append({**entry, "action": "updated"})
    return out


def build_capability_map(blockers: Iterable[str]) -> dict[str, str]:
    """从一批卡点文本里自动构造映射表（供人工复核后使用）。

    自动构造只做**候选**：找出所有标识符形态的词当作能力名。
    它不知道哪个是"能力"哪个是普通词，所以结果必须人工过一遍。
    """
    candidates: set[str] = set()
    for blocker in blockers:
        candidates |= _mentioned_capabilities(blocker)
    # 常见的非能力词，排掉降低复核成本
    noise = {"the", "and", "for", "with", "this", "that", "data", "tool", "tools",
             "api", "url", "http", "https", "json", "csv", "sql", "id", "ids"}
    return {c: c for c in sorted(candidates) if c.lower() not in noise and len(c) > 2}
