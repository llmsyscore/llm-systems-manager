"""#1526: concurrent callers for one repo share a single Hugging Face fetch."""
from __future__ import annotations

import configparser
import threading
import time
import types
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor

import pytest
from flask import Flask

import draft_candidates as dc
import model_meta as mm

WAIT_S = 5


def _count_waits(monkeypatch):
    """Records each Future.result() call; callers sharing a running fetch land here first."""
    waits = []

    class Counting(Future):
        def result(self, timeout=None):
            waits.append(1)
            return super().result(timeout)

    monkeypatch.setattr(mm, "Future", Counting)
    return waits


def _wait_for(cond):
    deadline = time.monotonic() + WAIT_S
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


@pytest.mark.parametrize("module, path", [(mm, "model-meta"), (dc, "draft-candidates")])
@pytest.mark.parametrize("query", ["", "&refresh=1"])
def test_concurrent_requests_make_one_set_of_fetches(tmp_path, monkeypatch, module, path, query):
    made, gate, waits = [], threading.Event(), _count_waits(monkeypatch)

    class Blocking:
        def __init__(self, token=""):
            made.append(token)

        def get(self, url):
            gate.wait(WAIT_S)
            return 404, ""

    app = Flask(__name__)
    module.register_routes(app, types.SimpleNamespace(settings=None), db_path=str(tmp_path / "t.db"),
                           read_ini=configparser.ConfigParser, fetcher_factory=Blocking)
    url = f"/api/llm/{path}?model_id=org/Model-7B{query}"
    with ThreadPoolExecutor(4) as pool:
        futs = [pool.submit(lambda: app.test_client().get(url).get_json()) for _ in range(4)]
        try:
            _wait_for(lambda: len(waits) == 3)
        finally:
            gate.set()
        docs = [f.result(WAIT_S) for f in futs]
    assert len(made) == 1
    assert all(d == docs[0] and d["ok"] and d["cached"] is False for d in docs)


def test_different_keys_run_side_by_side():
    flight, both = mm.SingleFlight(), threading.Barrier(2, timeout=WAIT_S)
    with ThreadPoolExecutor(2) as pool:
        futs = [pool.submit(flight.do, k, lambda: both.wait() >= 0) for k in ("a", "b")]
        assert [f.result(WAIT_S) for f in futs] == [True, True]


def test_an_error_reaches_every_waiter_and_the_next_call_runs_again(monkeypatch):
    waits = _count_waits(monkeypatch)
    flight, gate, runs = mm.SingleFlight(), threading.Event(), []

    def boom():
        runs.append(1)
        gate.wait(WAIT_S)
        raise RuntimeError("boom")

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(flight.do, "k", boom)
        _wait_for(lambda: runs)
        second = pool.submit(flight.do, "k", boom)
        try:
            _wait_for(lambda: waits)
        finally:
            gate.set()
        for f in (first, second):
            with pytest.raises(RuntimeError, match="boom"):
                f.result(WAIT_S)
    assert len(runs) == 1 and flight._running == {}
    assert flight.do("k", lambda: 7) == 7


def test_a_fetch_that_exits_early_releases_its_waiters(monkeypatch):
    waits = _count_waits(monkeypatch)
    flight, gate, runs = mm.SingleFlight(), threading.Event(), []

    def leave():
        runs.append(1)
        gate.wait(WAIT_S)
        raise SystemExit

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(flight.do, "k", leave)
        _wait_for(lambda: runs)
        second = pool.submit(flight.do, "k", leave)
        try:
            _wait_for(lambda: waits)
        finally:
            gate.set()
        with pytest.raises(SystemExit):
            first.result(WAIT_S)
        with pytest.raises(CancelledError):
            second.result(WAIT_S)
    assert len(runs) == 1 and flight._running == {}


def test_a_caller_that_missed_just_before_the_write_reads_the_cache():
    class Cache:
        reads = 0

        def get(self, key, ttl_s):
            self.reads += 1
            return None if self.reads == 1 else {"fetched_ts": int(time.time())}

    doc, cached = mm.cached_or_built(Cache(), mm.SingleFlight(), "k", 60, False,
                                     lambda: pytest.fail("built again"))
    assert cached is True and doc["fetched_ts"]
