"""Cap on concurrent long-lived SSE streams served by the agent.

Each sync-generator SSE response pins one anyio worker thread for the
stream's whole life. Without a cap, enough concurrent streams exhaust the
worker pool and the agent stops answering sync control requests (terminal
create/output, status, the manager's polls). The cap stays below the pool
size, reserving workers for non-stream requests. Over the cap the endpoint
returns 503 and the browser/manager reconnects.
"""
from __future__ import annotations

import contextvars
import hashlib
import logging
import secrets
import threading
import time

from _best_effort import best_effort  # type: ignore[import-not-found]  # sibling

log = logging.getLogger("llm-systems-agent.stream_pool")

_worker_threads = 64
_reserve = 24


def configure(worker_threads: int, reserve: int) -> None:
    global _worker_threads, _reserve
    _worker_threads = max(1, int(worker_threads))
    _reserve = max(0, int(reserve))


class StreamPool:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._peak = 0          # high-water mark since boot (survives self-heal)
        self._refusals = 0      # total try_acquire failures (503s)
        self._last_warn = 0.0

    def limit(self) -> int:
        """Max concurrent SSE streams = worker pool minus the reserve kept
        free for control requests."""
        return max(1, _worker_threads - _reserve)

    def try_acquire(self) -> bool:
        with self._lock:
            lim = self.limit()
            if self._active >= lim:
                self._refusals += 1
                now = time.monotonic()
                if now - self._last_warn > 10.0:
                    self._last_warn = now
                    log.warning("SSE stream pool at capacity: active=%d limit=%d "
                                "refusals=%d — returning 503", self._active, lim, self._refusals)
                return False
            self._active += 1
            if self._active > self._peak:
                self._peak = self._active
            return True

    def release(self) -> None:
        with self._lock:
            if self._active > 0:
                self._active -= 1

    def active(self) -> int:
        with self._lock:
            return self._active

    def stats(self) -> dict:
        with self._lock:
            return {"active": self._active, "limit": self.limit(),
                    "peak": self._peak, "refusals": self._refusals}


POOL = StreamPool()


def link_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class _Stream:
    """One open stream of a direct link; `ended` turns True once it must stop."""
    __slots__ = ("ended", "since")

    def __init__(self) -> None:
        self.ended, self.since = False, time.monotonic()


class DirectLinks:
    """Streams that browsers opened with a link from the manager, by link id, so the manager can end them."""
    MAX_USED = 4096
    MAX_KEEP_S = 7200.0

    def __init__(self) -> None:
        self.boot = secrets.token_hex(8)         # tells the manager when this process is a new one
        self._lock = threading.Lock()
        self._open: "dict[str, set[_Stream]]" = {}
        self._used: "dict[str, float]" = {}      # link id -> when it expires, for links seen here
        self._since: "dict[str, float]" = {}     # link id -> when it was first seen here
        self._refused: "dict[str, float]" = {}   # link id -> when it expires, for ended links
        self._current: "contextvars.ContextVar[str | None]" = contextvars.ContextVar("direct_link", default=None)

    def _until(self, expiry) -> float:
        now = time.time()
        try:
            return min(max(float(expiry), now), now + self.MAX_KEEP_S)
        except (TypeError, ValueError):
            return now + self.MAX_KEEP_S

    def _purge(self) -> None:
        """Drops expired links; call with _lock held."""
        now = time.time()
        for links in (self._used, self._refused):
            for lid in [k for k, until in links.items() if until < now]:
                del links[lid]
                self._since.pop(lid, None)

    def admit(self, token: "str | None") -> bool:
        """Notes the link this request came with (None for none); False when that link was ended."""
        self._current.set(None)
        if not token:
            return True
        lid = link_id(token)
        with self._lock:
            self._purge()
            if lid in self._refused:
                return False
            self._used[lid] = self._until(token.split(".", 1)[0])
            self._since.setdefault(lid, time.monotonic())
            while len(self._used) > self.MAX_USED:
                oldest = next(iter(self._used))
                del self._used[oldest], self._since[oldest]
        self._current.set(lid)
        return True

    def current(self) -> "str | None":
        return self._current.get()

    def opened(self, lid: "str | None") -> _Stream:
        stream = _Stream()
        if lid is not None:
            with self._lock:
                stream.ended = lid in self._refused
                self._open.setdefault(lid, set()).add(stream)
        return stream

    def open_ids(self) -> "list[str]":
        """Ids of the links that have an open stream."""
        with self._lock:
            return list(self._open)

    def closed(self, lid: "str | None", stream: _Stream) -> None:
        with self._lock:
            streams = self._open.get(lid)
            if streams is not None:
                streams.discard(stream)
                if not streams:
                    del self._open[lid]

    def end(self, links: dict, older_than_s: "float | None" = None) -> int:
        """Ends the streams of these links ({id: expiry}) and refuses the links until they expire; with
        older_than_s, also every link first seen longer ago. Returns how many open streams were ended."""
        ended = 0
        with self._lock:
            self._purge()
            gone = {str(k): self._until(v) for k, v in links.items()}
            if older_than_s is not None:
                before = time.monotonic() - older_than_s
                old = [lid for lid, since in self._since.items() if since < before and lid in self._used]
                old += [lid for lid, streams in self._open.items() if any(s.since < before for s in streams)]
                for lid in old:
                    gone.setdefault(lid, self._used.get(lid, 0.0))
            self._refused.update(gone)
            for lid in gone:
                for stream in self._open.get(lid, ()):
                    ended += not stream.ended
                    stream.ended = True
        return ended


LINKS = DirectLinks()


def guarded_async(sync_gen, pooled: bool = True):
    """_relay() for the stream being answered; stops once the link it was opened with is ended."""
    return _relay(sync_gen, pooled, LINKS.current())


async def _relay(sync_gen, pooled: bool, lid: "str | None"):
    """Async wrapper that drains a sync SSE generator and frees the slot in an
    async finally (`pooled=False`: no slot to free, just close the generator). Starlette delivers disconnect-cancel into a native async
    generator, so this finally runs deterministically — unlike a sync-generator
    finally wrapped by iterate_in_threadpool, which only runs at cyclic GC and
    leaks the slot on disconnect. Closes the inner generator so its own finally
    (e.g. terminal _reap_session) fires too."""
    import anyio

    _sentinel = object()

    def _step():
        try:
            return next(sync_gen)
        except StopIteration:
            return _sentinel

    stream = LINKS.opened(lid)
    try:
        while not stream.ended:
            chunk = await anyio.to_thread.run_sync(_step)
            if chunk is _sentinel or stream.ended:
                break
            yield chunk
    finally:
        LINKS.closed(lid, stream)
        if pooled:
            POOL.release()
        with best_effort("stream pool: close sync generator", log=log):
            sync_gen.close()
