# -*- coding: utf-8 -*-
"""cache.py — 网关侧的「同参数单飞 + TTL 缓存」。

为什么需要
----------
`/market/screen` 是 CPU 密集的（5603 只 × 读 .day + 算 250 日均线，约 6.5s）。
Python 有 GIL，同一个进程内多个 screen 并发不会并行，只会互相拖慢——
实测 3 个并发从 6.5s 拖到 13~26s，客户端 30/45s 超时就会误报"网关不可达"。

两层防护：
  ① **单飞（single-flight）**：同参数并发请求只算一次，其余等待复用结果。
     这是根治并发排队的关键——不会再有 N 个 CPU 任务抢 GIL。
  ② **TTL 缓存**：算完短期复用（默认 120s），失败重试瞬回。

正确性
------
缓存键包含「数据日期」——取自日线文件的最新 mtime 日期串。
数据一更新（盘后落新日线），键自动变化，旧结果自然失效，不会喂过期数据。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

_DEFAULT_TTL_S = 120.0


class SingleFlightCache:
    def __init__(self, ttl_s: float = _DEFAULT_TTL_S):
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._flight: dict[tuple, threading.Event] = {}
        self._data: dict[tuple, tuple[float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get_or_compute(self, key: tuple, fn: Callable[[], Any]) -> Any:
        # 1) 缓存命中
        now = time.time()
        with self._lock:
            hit = self._data.get(key)
            if hit and now - hit[0] < self.ttl_s:
                self.hits += 1
                return hit[1]
            ev = self._flight.get(key)
            if ev is None:
                ev = threading.Event()
                self._flight[key] = ev
                leader = True
            else:
                leader = False

        if not leader:
            # 有人正在算同样的东西 —— 等它，不重复烧 CPU
            ev.wait(timeout=300)
            with self._lock:
                hit = self._data.get(key)
                if hit:
                    self.hits += 1
                    return hit[1]
            # 领导者失败（异常），自己算一次兜底
            return fn()

        try:
            self.misses += 1
            result = fn()
            with self._lock:
                self._data[key] = (time.time(), result)
            return result
        finally:
            with self._lock:
                self._flight.pop(key, None)
            ev.set()

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._data), "hits": self.hits,
                    "misses": self.misses, "ttl_s": self.ttl_s,
                    "in_flight": len(self._flight)}


SCREEN_CACHE = SingleFlightCache()