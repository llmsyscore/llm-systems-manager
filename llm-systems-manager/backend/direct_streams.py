"""Log and progress streams a browser opens straight to an agent, each with the sign-in it was handed to (#1561).

The agent knows a stream by its id, the SHA-256 of the token in its link. When the user's access
ends, the agent is asked to end the stream and to refuse the link; the job behind it keeps running.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from typing import NamedTuple, Optional

from flask import g, has_request_context, request as flask_request

import agent_registry  # type: ignore[import-not-found]  # sibling
import auth  # type: ignore[import-not-found]  # sibling
import open_connections  # type: ignore[import-not-found]  # sibling
from agent_close_queue import CloseQueue  # type: ignore[import-not-found]  # sibling

log = logging.getLogger("llm-systems-manager.direct_streams")

_STARTED = time.monotonic()
# Links remembered; past this the oldest is ended.
_MAX_LINKS = 2000
# An expired link counts as closed once its agent has not listed it this long after.
_CLOSED_AFTER_S = 120.0
# A sign-in asking for the same stream again gets the same link while this share of its time is left.
_REUSE_SHARE = 0.8
# Queue key that ends the streams an agent opened before this start.
_EARLIER = "earlier"


class _Asker(NamedTuple):
    """Who asked for which stream."""
    who: "Optional[auth.SignIn]"
    admin_only: bool
    agent_id: str
    path: str


class _Link(NamedTuple):
    agent_id: str
    expiry: int
    token: str
    asker: _Asker
    entry: "Optional[open_connections.Entry]"


_lock = threading.Lock()
_links: "OrderedDict[str, _Link]" = OrderedDict()
_latest: "dict[_Asker, str]" = {}                 # asker -> id of the last link handed out
_ended: "dict[str, tuple[str, int]]" = {}         # id -> (agent, expiry) of links ended before they expire
_boots: "dict[str, str]" = {}                     # agent -> the id its present process reports


def link_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _asker(agent_id: str, path: str) -> _Asker:
    if not has_request_context():
        return _Asker(None, False, agent_id, path)
    admin_only = bool(g.get("admin_required")) or auth._operator_denied(flask_request.path)
    return _Asker(auth.sign_in(), admin_only, agent_id, path)


def reuse(agent_id: str, path: str, ttl: float) -> "Optional[str]":
    """The token this sign-in was last given for a stream, while most of its time is left."""
    asker = _asker(agent_id, path)
    with _lock:
        link = _links.get(_latest.get(asker, ""))
    if link is None or (link.entry is not None and link.entry.ended):
        return None
    left = link.expiry - time.time()
    return link.token if ttl * _REUSE_SHARE <= left <= ttl + agent_registry._EXPIRY_SLACK_S else None


def track(agent_id: str, path: str, token: str) -> None:
    """Remembers a link that is about to be handed out, with the sign-in that asked for it."""
    lid, expiry, asker = link_id(token), int(token.split(".", 1)[0]), _asker(agent_id, path)
    entry = open_connections.add(asker.who, f"direct stream {path}", admin_only=asker.admin_only,
                                 close=lambda: _end(lid, agent_id, expiry))
    with _lock:
        _links[lid] = _Link(agent_id, expiry, token, asker, entry)
        _latest[asker] = lid
        oldest = [(k, _links[k]) for k in list(_links)[:max(0, len(_links) - _MAX_LINKS)]]
    for old, link in oldest:
        _end(old, link.agent_id, link.expiry)
    if entry is not None:
        open_connections.opened()


def _drop(lid: str) -> None:
    """Forgets a link; call with _lock held."""
    link = _links.pop(lid, None)
    if link is not None:
        if _latest.get(link.asker) == lid:
            del _latest[link.asker]
        open_connections.remove(link.entry)


def _end(lid: str, agent_id: str, expiry: int) -> None:
    """Has the agent end a link's streams and refuse the link; returns at once."""
    now = time.time()
    with _lock:
        _drop(lid)
        for k in [k for k, (_agent, until) in _ended.items() if until < now]:
            del _ended[k]
        _ended[lid] = (agent_id, expiry)
    _queue.add(agent_id, (lid, expiry))


def agent_seen(agent_id: str, boot: object, open_links: object = None) -> None:
    """Runs for every heartbeat: forgets expired links the agent has no open stream for, and tells an
    agent that restarted again which links to refuse."""
    if not boot or not isinstance(boot, str):
        return
    now, refuse = time.time(), []
    still_open = set(map(str, open_links)) if isinstance(open_links, list) else None
    with _lock:
        before, _boots[agent_id] = _boots.get(agent_id), boot
        if before not in (None, boot):
            refuse = [(lid, until) for lid, (agent, until) in _ended.items() if agent == agent_id and until >= now]
        if still_open is not None:
            for lid in [k for k, link in _links.items()
                        if link.agent_id == agent_id and link.expiry < now - _CLOSED_AFTER_S and k not in still_open]:
                _drop(lid)
    for key in refuse:
        _queue.add(agent_id, key)


def _finished(key: object, confirmed: bool) -> None:
    if not confirmed:
        log.warning("gave up ending a direct stream: its agent did not confirm it")


def _end_on_agent(agent_id: str, keys: list) -> list:
    """Asks an agent to end streams; returns the keys to try again."""
    agent = (agent_registry.load_agents().get("agents") or {}).get(agent_id)
    if not agent or not agent.get("token"):
        return []
    # A disabled agent sends no heartbeats, so it is asked once without them.
    disabled = agent.get("status") == "disabled"
    if not disabled and agent_registry.agent_liveness(agent) != "live":
        return keys
    body: "dict" = {"links": dict(k for k in keys if k != _EARLIER)}
    if _EARLIER in keys:
        body["older_than_s"] = time.monotonic() - _STARTED
    r, _tried, err = agent_registry.agent_request(
        "POST", agent, "/streams/end", json=body,
        headers={"Authorization": f"Bearer {agent['token']}"}, timeout=15)
    if r is not None and r.status_code in (404, 405):
        log.debug("%s runs an agent that can't end direct streams", agent.get("hostname"))
        return []
    if r is None or r.status_code >= 300:
        log.debug("could not end direct streams on %s: %s", agent.get("hostname"),
                  err if r is None else f"HTTP {r.status_code}")
        return [] if disabled else keys
    ended = (r.json() or {}).get("ended")
    if ended:
        log.info("ended %s direct stream(s) on %s", ended, agent.get("hostname"))
    return []


_queue = CloseQueue("direct streams", _end_on_agent, _finished, retry_s=5.0, retry_max_s=60.0, give_up_s=86400.0)


def end_earlier() -> None:
    """Ends the direct streams opened before this start; a restart signs every user out."""
    for agent_id, agent in (agent_registry.load_agents().get("agents") or {}).items():
        if agent.get("status") in ("approved", "disabled") and agent.get("token"):
            _queue.add(agent_id, _EARLIER)
