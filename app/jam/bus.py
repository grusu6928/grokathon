"""In-process pub/sub bus for jam SSE fan-out."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any


class JamBus:
    """Thread-safe fan-out: each subscriber gets its own Queue."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subs: dict[str, list[queue.Queue]] = {}

    def subscribe(self, jam_id: str) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subs.setdefault(jam_id, []).append(q)
        return q

    def unsubscribe(self, jam_id: str, q: queue.Queue) -> None:
        with self._lock:
            subs = self._subs.get(jam_id) or []
            try:
                subs.remove(q)
            except ValueError:
                pass
            if not subs and jam_id in self._subs:
                del self._subs[jam_id]

    def publish(self, jam_id: str, msg_type: str, data: dict[str, Any]) -> None:
        msg = {"type": msg_type, "data": data, "ts": time.time()}
        with self._lock:
            subs = list(self._subs.get(jam_id) or [])
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                # Drop oldest then retry once so slow clients don't block
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass

    def subscriber_count(self, jam_id: str) -> int:
        with self._lock:
            return len(self._subs.get(jam_id) or [])
