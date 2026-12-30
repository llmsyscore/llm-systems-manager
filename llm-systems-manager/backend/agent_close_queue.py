"""Closes things on agents in the background, one thread per agent, with retries until a deadline."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Collection

from _best_effort import best_effort  # type: ignore[import-not-found]  # sibling

log = logging.getLogger("llm-systems-manager.agent_close_queue")


class CloseQueue:
    """`close(agent_id, keys)` returns the keys to try again; `forget(key, confirmed)` runs once for each
    key that is finished, with confirmed False when the queue gave up on it."""

    def __init__(self, what: str, close: "Callable[[str, list], Collection]", forget: "Callable[[Any, bool], None]",
                 *, retry_s: float, give_up_s: float, retry_max_s: "float | None" = None) -> None:
        self.what, self.retry_s, self.give_up_s = what, retry_s, give_up_s
        self.retry_max_s = retry_max_s
        self._close, self._forget = close, forget
        self._changed = threading.Condition()
        self._waiting: "dict[str, dict[Any, float]]" = {}   # agent_id -> {key: when to give up}

    def idle(self) -> bool:
        with self._changed:
            return not self._waiting

    def add(self, agent_id: str, key: Any) -> None:
        """Queues one key and returns at once; an agent that is between tries is tried again now."""
        with self._changed:
            running = agent_id in self._waiting
            self._waiting.setdefault(agent_id, {})[key] = time.monotonic() + self.give_up_s
            self._changed.notify_all()
        if not running:
            threading.Thread(target=self._run, args=(agent_id,), name=f"close-{self.what}", daemon=True).start()

    def _run(self, agent_id: str) -> None:
        wait_s = self.retry_s
        while True:
            with self._changed:
                queued = dict(self._waiting[agent_id])
                if not queued:
                    del self._waiting[agent_id]
                    return
            again = set(queued)
            with best_effort(f"close {self.what} on an agent", log=log):
                again = set(self._close(agent_id, list(queued)))
            now = time.monotonic()
            finished = [k for k, deadline in queued.items() if k not in again or now >= deadline]
            with self._changed:
                for k in finished:
                    if self._waiting[agent_id].get(k) == queued[k]:
                        del self._waiting[agent_id][k]
            for k in finished:
                with best_effort(f"forget {self.what}", log=log):
                    self._forget(k, k not in again)
            if len(finished) < len(queued):
                with self._changed:
                    added = self._changed.wait_for(lambda: self._waiting[agent_id].keys() - queued.keys(), wait_s)
                wait_s = self.retry_s if added else min(wait_s * 2, self.retry_max_s or self.retry_s)
