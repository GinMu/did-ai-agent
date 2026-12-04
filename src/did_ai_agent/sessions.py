"""会话生命周期与并发控制。

这个模块解决三件和"图"无关、但服务必须有的问题:

1. **会话会过期**(`SessionStore`):每个会话记录最后活跃时间,超过 TTL 视为过期,
   并且按 LRU 限制总条数。过期/淘汰时由 app 负责删掉对应的 checkpoint —— 否则
   `MemorySaver` / SQLite 里的会话只会越积越多。
2. **同一会话不能同时跑两轮**(`InFlight`):否则一次 `/chat` 和一次 `/resume`
   可能交错写同一份 state。互斥是"快速失败"(409),不是排队。
3. **`/resume` 要幂等**(`ResumeLedger`):客户端超时重试时,同一个 request_id
   直接回放上次的事件,而不是再进一次图。

时钟是可注入的(`clock` 参数),测试里不用真的等 30 分钟。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class SessionStatus(StrEnum):
    """`SessionStore.begin()` 的返回值。"""

    NEW = "new"  # 第一次见到
    ACTIVE = "active"  # 见过且未过期
    EXPIRED = "expired"  # 见过但已过期(调用方应清掉它的 checkpoint)


@dataclass
class _Session:
    first_seen: float
    last_seen: float


class SessionStore:
    """会话表:TTL + LRU 上限。

    `ttl_seconds <= 0` 关闭过期;`max_count <= 0` 关闭容量上限。
    `clock` 默认用 `time.monotonic`(不受系统时间调整影响)。
    """

    def __init__(
        self,
        ttl_seconds: int = 1800,
        max_count: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max = max_count
        self._clock = clock
        self._sessions: OrderedDict[str, _Session] = OrderedDict()

    def begin(self, session_id: str) -> SessionStatus:
        """标记会话活跃,返回它**在这次请求之前**的状态。"""
        now = self._clock()
        previous = self._sessions.get(session_id)
        status = SessionStatus.NEW
        first_seen = now
        if previous is not None:
            if self._ttl > 0 and now - previous.last_seen > self._ttl:
                status = SessionStatus.EXPIRED
            else:
                status = SessionStatus.ACTIVE
                first_seen = previous.first_seen
        self._sessions[session_id] = _Session(first_seen=first_seen, last_seen=now)
        self._sessions.move_to_end(session_id)
        return status

    def sweep(self, protect: frozenset[str] | set[str] = frozenset()) -> list[str]:
        """清掉过期与超额的会话,返回需要删 checkpoint 的 id。

        `protect` 里的会话(正在跑的那几个)不参与淘汰,避免把正在写的线程删掉。
        """
        now = self._clock()
        dropped: list[str] = []
        if self._ttl > 0:
            for session_id, session in list(self._sessions.items()):
                if session_id in protect:
                    continue
                if now - session.last_seen > self._ttl:
                    del self._sessions[session_id]
                    dropped.append(session_id)
        if self._max > 0:
            while len(self._sessions) > self._max:
                session_id = next(iter(self._sessions))
                if session_id in protect:
                    break  # 不能绕过保护继续淘汰:宁可暂时超额
                self._sessions.popitem(last=False)
                dropped.append(session_id)
        return dropped

    def forget(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def __len__(self) -> int:
        return len(self._sessions)

    def clear(self) -> None:
        self._sessions.clear()


class InFlight:
    """同一会话的在途互斥:进不去就返回 False(调用方转成 409 busy)。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: set[str] = set()

    def enter(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._active:
                return False
            self._active.add(session_id)
            return True

    def leave(self, session_id: str) -> None:
        with self._lock:
            self._active.discard(session_id)

    def active(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._active)


class ResumeLedger:
    """`request_id` → 上一轮 `/resume` 发出的 SSE 事件(用于幂等回放)。

    只保留最近 `size` 条;回放语义是"客户端重试",不是"重新执行"。
    """

    def __init__(self, size: int = 200) -> None:
        self._size = max(1, size)
        self._lock = threading.Lock()
        self._events: OrderedDict[str, list[Any]] = OrderedDict()

    def get(self, request_id: str) -> list[Any] | None:
        with self._lock:
            events = self._events.get(request_id)
            if events is None:
                return None
            self._events.move_to_end(request_id)
            return list(events)

    def record(self, request_id: str, events: list[Any]) -> None:
        if not events or events[-1].type != "done":
            return  # 半截流不记:回放半截流比不回放更糟
        with self._lock:
            self._events[request_id] = list(events)
            self._events.move_to_end(request_id)
            while len(self._events) > self._size:
                self._events.popitem(last=False)

    def __len__(self) -> int:
        return len(self._events)
