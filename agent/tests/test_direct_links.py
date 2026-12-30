"""The agent ends direct browser streams by link id and refuses their links afterwards (#1561)."""
from __future__ import annotations

import ast
import asyncio
import hashlib
import hmac
import importlib.util
import sys
import time
import types
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[1]
PATH = "/llama/log/stream"


@pytest.fixture
def pool(monkeypatch):
    """A fresh copy of stream_pool, with an anyio stand-in that runs each step in a thread."""
    async def run_sync(fn):
        return await asyncio.to_thread(fn)
    monkeypatch.setitem(sys.modules, "anyio", types.SimpleNamespace(to_thread=types.SimpleNamespace(run_sync=run_sync)))
    monkeypatch.syspath_prepend(str(AGENT))
    spec = importlib.util.spec_from_file_location("stream_pool_under_test", AGENT / "stream_pool.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HTTPException(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code = status_code


@pytest.fixture
def check(pool):
    """The agent's _check_stream_auth around the fresh stream_pool."""
    tree = ast.parse((AGENT / "llm-systems-agent.py").read_text())
    wanted = [n for n in tree.body if isinstance(n, ast.FunctionDef)
              and n.name in ("_verify_stream_token", "_check_stream_auth", "_check_bearer")]
    ns = {"Optional": __import__("typing").Optional, "hmac": hmac, "time": time, "HTTPException": HTTPException,
          "stream_pool": pool, "_token_provider": lambda: "bearer", "_state": {"manager_secret": b"s", "agent_id": "a1"}}
    exec(compile(ast.Module(wanted, []), "agent", "exec"), ns)
    return ns["_check_stream_auth"], ns["_state"]


def token(offset=60):
    expiry = int(time.time()) + offset
    return f"{expiry}." + hmac.new(b"s", f"a1|{PATH}|{expiry}".encode(), hashlib.sha256).hexdigest()


def endless(closed):
    try:
        for i in range(10_000):
            yield i
    finally:
        closed.append(True)


def ids(*tokens):
    return {hashlib.sha256(t.encode()).hexdigest(): int(t.split(".")[0]) for t in tokens}


def test_ending_one_link_stops_its_streams_only(pool, check):
    auth, _state = check
    a, b, closed = token(60), token(61), []

    async def run():
        auth(None, a, PATH)
        first, second = pool.guarded_async(endless(closed)), pool.guarded_async(endless(closed))
        auth(None, b, PATH)
        other = pool.guarded_async(endless([]))
        for s in (first, second, other):
            assert await anext(s) == 0
        assert set(pool.LINKS.open_ids()) == set(ids(a, b))
        assert pool.LINKS.end(ids(a)) == 2
        for s in (first, second):
            with pytest.raises(StopAsyncIteration):
                await anext(s)
        assert await anext(other) == 1
        await other.aclose()
    asyncio.run(run())
    assert closed == [True, True] and not pool.LINKS._open


def test_an_ended_link_is_refused_and_others_still_work(pool, check):
    auth, _state = check
    a, b = token(60), token(61)
    pool.LINKS.end(ids(a))
    with pytest.raises(HTTPException) as e:
        auth(None, a, PATH)
    assert e.value.status_code == 401
    auth(None, b, PATH)


def test_a_link_ended_before_its_stream_starts_sends_nothing(pool, check):
    auth, _state = check
    a = token()

    async def run():
        auth(None, a, PATH)
        s = pool.guarded_async(endless([]))
        pool.LINKS.end(ids(a))
        return [x async for x in s]
    assert asyncio.run(run()) == []


def test_older_than_ends_what_was_opened_before(pool, check, monkeypatch):
    auth, _state = check
    old, seen, expired, new = token(60), token(61), token(1), token(62)
    clock = [1000.0]
    monkeypatch.setattr(pool, "time", types.SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))

    async def run():
        streams = []
        for t in (old, expired):
            auth(None, t, PATH)
            streams.append(pool.guarded_async(endless([])))
        auth(None, seen, PATH)
        assert [await anext(s) for s in streams] == [0, 0]
        with pool.LINKS._lock:
            pool.LINKS._used[next(iter(ids(expired)))] = 0.0
            pool.LINKS._purge()
        clock[0] += 100
        auth(None, new, PATH)
        s_new = pool.guarded_async(endless([]))
        assert await anext(s_new) == 0
        clock[0] += 10
        assert pool.LINKS.end({}, older_than_s=50) == 2
        for s in streams:
            assert [x async for x in s] == []
        assert await anext(s_new) == 1
        await s_new.aclose()
    asyncio.run(run())
    for t in (old, seen):
        with pytest.raises(HTTPException):
            auth(None, t, PATH)
    auth(None, new, PATH)


def test_streams_opened_with_the_bearer_are_never_ended(pool, check):
    auth, _state = check

    async def run():
        auth(None, token(), PATH)
        auth("Bearer bearer", None, PATH)
        s = pool.guarded_async(endless([]))
        assert await anext(s) == 0
        assert pool.LINKS.end({}, older_than_s=0) == 0
        assert await anext(s) == 1
        await s.aclose()
    asyncio.run(run())


def test_a_bad_token_is_refused_and_not_remembered(pool, check):
    auth, _state = check
    for bad in ("x", "1.x", token(-5), f"{int(time.time()) + 60}.x"):
        with pytest.raises(HTTPException):
            auth(None, bad, PATH)
    assert not pool.LINKS._used


def test_with_the_check_off_links_can_still_be_ended(pool, check):
    auth, state = check
    state["auth_disabled_global"] = True
    a = token()
    auth(None, a, PATH)
    auth(None, None, PATH)
    pool.LINKS.end(ids(a))
    with pytest.raises(HTTPException):
        auth(None, a, PATH)


def test_what_is_remembered_stays_bounded(pool):
    links = pool.LINKS
    links.MAX_USED = 3
    for i in range(10):
        assert links.admit(f"9999999999999.{i}")
    assert len(links._used) == len(links._since) == 3 and max(links._used.values()) <= time.time() + links.MAX_KEEP_S + 1
    links.end({"x": 0, "y": "not a number"})
    time.sleep(0.01)
    links.admit("1.x")
    assert "x" not in links._refused and "y" in links._refused
