"""Open streams, terminals and WebSockets, each with the sign-in that opened it (#1555).

A checker ends the ones whose user was reset, disabled or deleted, and the admin-only
ones of a user who is no longer an admin. Connections opened without a sign-in are not listed.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from flask import g

import auth  # type: ignore[import-not-found]  # sibling
import manager_users  # type: ignore[import-not-found]  # sibling
from _best_effort import best_effort  # type: ignore[import-not-found]  # sibling

log = logging.getLogger("llm-systems-manager.open_connections")

CHECK_EVERY_S = 5.0
# Agent updates, which stop when their stream closes.
_NEVER_ENDED_SUFFIX = "/self-update"

_lock = threading.Lock()
_entries: "set[Entry]" = set()
_owners: "dict[str, tuple[float, Optional[auth.SignIn]]]" = {}
# Sign-ins that changed their own password in the last _RENEWED_S -> (when, the same sign-in now).
_RENEWED_S = 300.0
_renewed: "dict[auth.SignIn, tuple[float, auth.SignIn]]" = {}
# Held by a check, and by an own password change until its connections carry the new stamp.
_check_lock = threading.RLock()
_wake = threading.Event()
# A connection opened this soon after a user change is checked at once.
_RECENT_SAVE_S = 60.0
_last_save = float("-inf")
_PURGE_EVERY_S = 10.0
_next_purge = 0.0


class Entry:
    """One open connection; `ended` turns True once its user may no longer hold it."""
    __slots__ = ("who", "what", "admin_only", "close", "ended")

    def __init__(self, who: "auth.SignIn", what: str, admin_only: bool, close: "Optional[Callable[[], None]]"):
        self.who, self.what, self.admin_only, self.close = who, what, admin_only, close
        self.ended = False


def _current(who: "Optional[auth.SignIn]") -> "Optional[auth.SignIn]":
    """The sign-in with its present stamp; call with _lock held."""
    when, new = _renewed.get(who, (0.0, None))
    return new if new is not None and time.monotonic() - when <= _RENEWED_S else who


def add(who: "Optional[auth.SignIn]", what: str, *, admin_only: bool = False,
        close: "Optional[Callable[[], None]]" = None) -> "Optional[Entry]":
    """Lists an open connection; None when no sign-in opened it. `close` must return at once."""
    if who is None:
        return None
    with _lock:
        entry = Entry(_current(who), what, admin_only, close)
        _entries.add(entry)
    return entry


def remove(entry: "Optional[Entry]") -> None:
    with _lock:
        _entries.discard(entry)


def wake() -> None:
    """Asks the checker to run now."""
    _wake.set()


def user_saved() -> None:
    """Runs the checker after a write to the user store."""
    global _last_save
    _last_save = time.monotonic()
    wake()


def opened() -> None:
    """Runs the checker for a new connection when a user was saved while it was opening."""
    if time.monotonic() - _last_save < _RECENT_SAVE_S:
        wake()


def allowed(who: "Optional[auth.SignIn]", admin_only: bool = False) -> bool:
    """True while a sign-in may hold a connection; always True without one."""
    if who is None:
        return True
    role, valid = auth.live_role(who.user, who.pw_at, None)
    return valid and (role == "admin" or not admin_only)


def check() -> int:
    """Ends every listed connection its user may no longer hold; returns how many."""
    with _check_lock:
        with _lock:
            entries = list(_entries)
        store = manager_users.STORE
        if not entries or (store is not None and store.is_empty()):
            return 0
        verdicts = {key: allowed(*key) for key in {(e.who, e.admin_only) for e in entries}}
        gone = [e for e in entries if not verdicts[(e.who, e.admin_only)]]
        with _lock:
            _entries.difference_update(gone)
        for e in gone:
            e.ended = True
            if e.close is not None:
                with best_effort(f"open connections: close {e.what}", log=log):
                    e.close()
    for user in sorted({e.who.user for e in gone}):
        log.info("ended %d open connection(s) of %s", sum(e.who.user == user for e in gone), user)
    return len(gone)


@contextmanager
def own_password_change(who: "Optional[auth.SignIn]") -> "Iterator[Callable[[str], None]]":
    """Holds the checker while a user changes their own password; call the yielded function with
    the new stamp to keep this sign-in's connections open. A sign-in without its own id keeps none."""
    def keep(pw_at: str) -> None:
        if who is None or not who.login:
            return
        new, now = who._replace(pw_at=pw_at), time.monotonic()
        with _lock:
            for old in [o for o, (when, _new) in _renewed.items() if now - when > _RENEWED_S]:
                del _renewed[old]
            for old, (_when, renewed) in list(_renewed.items()):
                if renewed == who:
                    _renewed[old] = (now, new)
            _renewed[who] = (now, new)
            for e in _entries:
                e.who = _current(e.who)
            for token, (expiry, owner) in list(_owners.items()):
                _owners[token] = (expiry, _current(owner))
    with _check_lock:
        yield keep


# ── streamed HTTP responses ──────────────────────────────────────────
class _Guarded:
    """Relays a response body until its entry is ended."""

    def __init__(self, body, entry: Entry) -> None:
        self._body, self._it, self._entry = body, iter(body), entry

    def __iter__(self):
        return self

    def __next__(self):
        if self._entry.ended:
            raise StopIteration
        item = next(self._it)
        if self._entry.ended:
            raise StopIteration
        return item

    def close(self) -> None:
        close = getattr(self._body, "close", None)
        if close is not None:
            close()


def track_response(resp, path: str):
    """Lists a signed-in user's streamed response until it closes."""
    if not resp.is_streamed or resp.direct_passthrough or path.endswith(_NEVER_ENDED_SUFFIX):
        return resp
    entry = add(auth.sign_in(), path, admin_only=bool(g.get("admin_required")) or auth._operator_denied(path))
    if entry is None:
        return resp
    resp.response = _Guarded(resp.response, entry)
    resp.call_on_close(lambda: remove(entry))
    if not auth._checked_since_last_save():
        wake()
    return resp


# ── one-time tickets and stream tokens ───────────────────────────────
def note_owner(token: str, who: "Optional[auth.SignIn]", ttl_s: float) -> None:
    """Remembers which sign-in a ticket or stream token was handed to."""
    global _next_purge
    now = time.time()
    with _lock:
        if time.monotonic() >= _next_purge:
            _next_purge = time.monotonic() + _PURGE_EVERY_S
            for t in [t for t, (expiry, _who) in _owners.items() if expiry < now]:
                del _owners[t]
        _owners[token] = (now + ttl_s, _current(who))


def owner_of(token: str) -> "Optional[auth.SignIn]":
    """The sign-in a ticket or stream token was handed to, if any."""
    with _lock:
        return _owners.get(token, (0.0, None))[1]


def admit(token: str) -> "tuple[bool, Optional[auth.SignIn]]":
    """(may connect, sign-in) for a token; refused when it is unknown or its user's access ended."""
    with _lock:
        expiry, who = _owners.get(token, (0.0, None))
    if expiry < time.time():
        return False, None
    try:
        return allowed(who), who
    except Exception:
        log.warning("sign-in check failed; connection refused", exc_info=True)
        return False, None


def track(who: "Optional[auth.SignIn]", close: "Callable[[], None]") -> "Callable[[], None]":
    """Lists a live-state stream; returns the function that unlists it."""
    entry = add(who, "live state stream", close=close)
    opened()
    return lambda: remove(entry)


def start(is_shutting_down: "Callable[[], bool]") -> threading.Thread:
    """Runs check() after every user change and every CHECK_EVERY_S."""
    def loop() -> None:
        failing = False
        while not is_shutting_down():
            _wake.wait(CHECK_EVERY_S)
            _wake.clear()
            try:
                check()
                failing = False
            except Exception:
                if not failing:
                    log.warning("open connection check failed; trying again", exc_info=True)
                failing = True

    t = threading.Thread(target=loop, name="open-connections", daemon=True)
    t.start()
    return t
