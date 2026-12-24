"""Global cap on concurrent long-lived SSE streams and gateway completions.

Each held SSE response pins one synchronous Cheroot worker for the stream's
whole life. A healthy agent stream (keepalives ≤30s) is never reaped by the
proxied read timeout, so without a cap enough concurrent streams exhaust the
fixed worker pool and the manager stops answering control requests. This caps
concurrent streams below the pool size, reserving workers for non-stream
requests (/health, heartbeat, control). Over the cap → the caller returns a
503 and the browser EventSource retries. A gateway completion, streamed or not,
holds one slot from before its first host is dialed until its answer ends.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque

from config.unified_config import settings  # type: ignore[import-not-found]

log = logging.getLogger("llm-systems-manager.stream_pool")

# Refusals younger than this count as "recent" in stats()/System Health.
REFUSAL_WINDOW_S = 600.0


class StreamPool:
    def __init__(self, now=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._now = now
        self._active = 0
        self._peak = 0          # high-water mark since boot (survives self-heal)
        self._refusals = 0      # total try_acquire failures (= browser "Stream error"s)
        self._recent: deque[float] = deque()   # refusal timestamps inside REFUSAL_WINDOW_S
        self._last_warn = 0.0

    def _prune(self, now: float) -> None:
        while self._recent and now - self._recent[0] > REFUSAL_WINDOW_S:
            self._recent.popleft()

    def limit(self) -> int:
        """Max concurrent SSE streams = pool size minus the reserve kept free
        for control requests. getattr defaults guard a gitignored config that
        predates stream_reserve_threads."""
        threads = int(getattr(settings.manager, "http_threads", 64) or 64)
        reserve = int(getattr(settings.manager, "stream_reserve_threads", 24) or 24)
        return max(1, threads - reserve)

    def try_acquire(self) -> bool:
        with self._lock:
            lim = self.limit()
            if self._active >= lim:
                self._refusals += 1
                now = self._now()
                self._recent.append(now)
                self._prune(now)
                if now - self._last_warn > 10.0:
                    self._last_warn = now
                    log.warning("SSE stream pool at capacity: active=%d limit=%d "
                                "refusals=%d — returning 503 (browser sees 'Stream error')",
                                self._active, lim, self._refusals)
                return False
            self._active += 1
            if self._active > self._peak:
                self._peak = self._active
            return True

    def release(self) -> None:
        with self._lock:
            if self._active > 0:
                self._active -= 1

    def stats(self) -> dict:
        with self._lock:
            self._prune(self._now())
            return {"active": self._active, "limit": self.limit(),
                    "peak": self._peak, "refusals": self._refusals,
                    "refusals_recent": len(self._recent)}


POOL = StreamPool()
