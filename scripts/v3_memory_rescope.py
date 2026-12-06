#!/usr/bin/env python3
"""V3 P1：给 evolve 记忆库回填 project 字段（纯归档，不删任何记录）。

为什么需要它：库里有 73 条 `scope=project` 但 `project` 为空的记录（44,685 字符，
占确认记忆预算 39%）。按 dsh-evolve 的可见性规则，空 project 等于"从每个项目都可见"
——这是意外的全局继承，不是设计。回填真实来源项目后，当前项目视野收缩，内容一条不少，
需要时仍可用 allProjects 检索。

**必须在桥/会话停止时运行。** 原因（2026-12-06 实测）：插件在内存里持有整份 store，
直接改 JSON 对运行中的进程不可见，且下一次 memory 写入会用内存副本覆盖文件。
所以流程是：停桥 → 改文件 → 起桥。

用法：
    python3 scripts/v3_memory_rescope.py --map /root/.dsh/backups/rescope_map_20261206.json
    python3 scripts/v3_memory_rescope.py --map ... --dry-run     # 只报告不写
    python3 scripts/v3_memory_rescope.py --map ... --restore     # 从最近备份回滚

映射文件格式：[{"id": "mem_xxx", "project": "thesis-reviser", "head": "..."}]
保存 head 是为了人工复核时能对上内容。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

STORE = Path.home() / ".dsh" / "storages" / "evolve_memory.json"
BACKUP_DIR = Path.home() / ".dsh" / "backups"


def _load(store: Path) -> dict:
    return json.loads(store.read_text(encoding="utf-8"))


def _backup(store: Path) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dst = BACKUP_DIR / f"evolve_memory.rescope.{datetime.now():%Y%m%dT%H%M%S}.json.bak"
    shutil.copy2(store, dst)
    return dst


def _atomic_write(store: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(store.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, store)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="回填 evolve 记忆库的 project 字段")
    ap.add_argument("--map", required=True, help="id→project 映射 JSON")
    ap.add_argument("--store", default=str(STORE))   # 可用 --store 指向别处的库
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restore", action="store_true", help="从最近一次 rescope 备份回滚")
    args = ap.parse_args(argv)

    store = Path(args.store)
    if args.restore:
        cands = sorted(BACKUP_DIR.glob("evolve_memory.rescope.*.json.bak"))
        if not cands:
            print("没有可回滚的备份", file=sys.stderr)
            return 1
        shutil.copy2(cands[-1], store)
        print(f"已回滚到 {cands[-1].name}")
        return 0

    mapping = json.loads(Path(args.map).read_text(encoding="utf-8"))
    data = _load(store)
    recs = data["tables"]["records"]
    changed = missing = 0
    for item in mapping:
        rid, tgt = item["id"], item["project"]
        rec = recs.get(rid) or next((r for r in recs.values() if r.get("id") == rid), None)
        if not rec:
            missing += 1
            continue
        if rec.get("scope") != "project":
            print(f"跳过 {rid}: scope={rec.get('scope')} 不是 project")
            continue
        if rec.get("project") == tgt:
            continue
        rec["project"] = tgt
        changed += 1

    if args.dry_run:
        print(f"[dry-run] 将改动 {changed} 条，缺失 {missing} 条")
        return 0
    if changed:
        bak = _backup(store)
        _atomic_write(store, data)
        print(f"已回填 {changed} 条；备份 {bak.name}；缺失 {missing}")
    else:
        print("没有需要改动的记录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())