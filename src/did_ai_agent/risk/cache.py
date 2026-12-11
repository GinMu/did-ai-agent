"""进程内风险报告缓存:同一笔已上链交易在 TTL 内不重复取证。

只缓存 `tx_hash` 报告;unsignedTx 依赖当前链上状态,不能缓存。
key 里带 rules 版本与 origin,TTL 兜住情报更新;多实例部署时各自缓存,可换 Redis。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from .schema import RiskReport


@dataclass
class _Entry:
    report: RiskReport
    expires_at: float


class ReportCache:
    def __init__(
        self,
        max_size: int = 256,
        ttl_seconds: float = 60.0,
        clock: Any = time.monotonic,
    ) -> None:
        self.max_size = max(0, max_size)
        self.ttl_seconds = max(0.0, ttl_seconds)
        self._clock = clock
        self._entries: OrderedDict[tuple[Any, ...], _Entry] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[Any, ...]) -> RiskReport | None:
        if self.max_size == 0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if self._clock() >= entry.expires_at:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry.report

    def put(self, key: tuple[Any, ...], report: RiskReport) -> None:
        if self.max_size == 0:
            return
        with self._lock:
            self._entries[key] = _Entry(report, self._clock() + self.ttl_seconds)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_size:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
