"""Open streams, terminals and WebSockets end with their user's access (#1555)."""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from types import SimpleNamespace

import pytest
from flask import Response

import auth
import manager_mod as M
import manager_users
import open_connections as oc
import provider_state
import sse_daemon
import terminal

PW = "right-horse-1"
STREAM = "/api/llama-state/stream"
ADMIN_STREAM = "/api/admin/log/stream"


@pytest.fixture
def users(tmp_path, monkeypatch):
    """A store with an admin (boss) and two more admins; everything restored afterwards."""
    monkeypatch.setattr(manager_users, "STORE", None)
    monkeypatch.setattr(manager_users, "LOCKOUT", None)
    monkeypatch.setattr(oc, "_entries", set())
    monkeypatch.setattr(oc, "_owners", {})
    monkeypatch.setattr(oc, "_renewed", {})
    monkeypatch.setattr(auth, "auth_mode", lambda: "required")
    monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True)
    manager_users.init(tmp_path / "users.json", threshold=50, window_s=900, duration_s=900)
    for name in ("boss", "ann", "ben"):
        manager_users.STORE.create(name, auth.scrypt_hash(PW), "admin")
    manager_users.STORE.on_save = oc.user_saved
    return manager_users.STORE


@pytest.fixture
def closed(monkeypatch):
    """Replaces two streamed routes with an endless body; returns the names of the bodies closed."""
    seen = []

    def endless():
        try:
            for _ in range(1000):
                yield b"data: x\n\n"
        finally:
            seen.append("closed")

    for endpoint in ("stream_llama_state", "admin_log_stream"):
        monkeypatch.setitem(M.app.view_functions, endpoint,
                            lambda: Response(endless(), mimetype="text/event-stream"))
    return seen


def sign_in(name, pw=PW):
    c = M.app.test_client()
    r = c.post("/login", data={"username": name, "password": pw})
    assert r.status_code == 302
    return c


def open_stream(client, path=STREAM):
    r = client.get(path)
    assert r.status_code == 200
    body = iter(r.response)
    assert next(body)
    return r, body


def is_open(stream):
    return next(stream[1], None) is not None


def who(name, login="x"):
    return auth.SignIn(name, auth.password_stamp(manager_users.STORE.get(name)), login)


@pytest.mark.parametrize("change", [
    lambda c: c.patch("/api/admin/users/ann", json={"password": "another-horse-2"}),
    lambda c: c.patch("/api/admin/users/ann", json={"disabled": True}),
    lambda c: c.delete("/api/admin/users/ann"),
], ids=["reset", "disable", "delete"])
def test_a_users_streams_end_with_their_access(users, closed, change):
    ann, ben = open_stream(sign_in("ann")), open_stream(sign_in("ben"))
    boss = sign_in("boss")
    assert oc.check() == 0 and is_open(ann)
    assert change(boss).status_code == 200
    assert oc.check() == 1
    assert not is_open(ann) and is_open(ben)
    ann[0].close()
    assert closed == ["closed"]


def test_a_former_admin_keeps_only_what_an_operator_may_open(users, closed):
    ann = sign_in("ann")
    everyone, admin_only = open_stream(ann), open_stream(ann, ADMIN_STREAM)
    users.set_role("ann", "operator")
    assert oc.check() == 1
    assert is_open(everyone) and not is_open(admin_only)


@pytest.mark.parametrize("change", [
    lambda c: c.post("/api/account/password", json={"current_password": PW, "new_password": "another-horse-2"}),
    lambda c: c.patch("/api/admin/users/ann", json={"password": "another-horse-2"}),
], ids=["account page", "admin page"])
def test_an_own_password_change_keeps_this_browser_only(users, closed, change):
    here, there = sign_in("ann"), sign_in("ann")
    kept, ended = open_stream(here), open_stream(there)
    assert change(here).status_code == 200
    assert oc.check() == 1
    assert is_open(kept) and not is_open(ended)
    assert here.get("/api/me").status_code == 200 and there.get("/api/me").status_code == 401


def test_a_sign_in_without_its_own_id_keeps_nothing_open(users, closed):
    here, there = sign_in("ann"), sign_in("ann")
    for c in (here, there):
        with c.session_transaction() as s:
            del s["login"]
    streams = [open_stream(here), open_stream(there)]
    r = here.post("/api/account/password", json={"current_password": PW, "new_password": "another-horse-2"})
    assert r.status_code == 200 and oc.check() == 2
    assert not any(is_open(s) for s in streams)
    assert here.get("/api/me").status_code == 200


def test_connections_and_tokens_from_before_an_own_change_stay_valid(users):
    first = who("ann")
    oc.note_owner("t", first, 60)
    for pw in ("another-horse-2", "another-horse-3"):
        with oc.own_password_change(who("ann")) as keep:
            keep(auth.password_stamp(users.set_password("ann", auth.scrypt_hash(pw))))
    late = oc.add(first, "opened during the change")
    assert oc.check() == 0 and not late.ended
    assert oc.admit("t") == (True, who("ann"))
    users.set_password("ann", auth.scrypt_hash("reset-by-admin-4"))
    assert oc.check() == 1 and oc.admit("t")[0] is False


def test_an_old_sign_in_is_carried_over_only_for_a_while(users, monkeypatch):
    first = who("ann")
    with oc.own_password_change(first) as keep:
        keep(auth.password_stamp(users.set_password("ann", auth.scrypt_hash("another-horse-2"))))
    monkeypatch.setattr(oc, "_RENEWED_S", -1.0)
    late = oc.add(first, "x")
    assert late.who == first and oc.check() == 1


def test_a_stream_behind_the_admin_check_ends_on_demotion(users):
    with M.app.test_request_context("/api/alarm/dbstats"):
        M.g.auth_user, M.g.auth_role, M.g.auth_pw_at = "ann", "admin", who("ann").pw_at
        assert M._require_admin() is None
        oc.track_response(Response(iter([b"x"])), "/api/alarm/dbstats")
        oc.track_response(Response(iter([b"x"])), "/api/admin/log/stream")
    users.set_role("ann", "operator")
    assert oc.check() == 2


def test_a_check_waits_for_an_own_password_change(users):
    entry = oc.add(who("ann"), "x")
    done = threading.Event()
    with oc.own_password_change(who("ann")) as keep:
        u = users.set_password("ann", auth.scrypt_hash("another-horse-2"))
        t = threading.Thread(target=lambda: (oc.check(), done.set()), daemon=True)
        t.start()
        assert not done.wait(0.2)
        keep(auth.password_stamp(u))
    assert done.wait(5) and entry.ended is False


def test_a_dashboard_without_sign_in_is_not_listed(users, closed, monkeypatch):
    monkeypatch.setattr(auth, "auth_mode", lambda: "disabled")
    stream = open_stream(M.app.test_client())
    assert oc._entries == set() and is_open(stream)


def test_a_finished_stream_leaves_the_list(users, closed):
    stream = open_stream(sign_in("ann"))
    assert len(oc._entries) == 1
    stream[0].close()
    assert oc._entries == set() and closed == ["closed"]


def test_an_agent_update_is_never_cut_short(users):
    with M.app.test_request_context("/api/agents/a1/self-update", method="POST"):
        M.g.auth_user, M.g.auth_pw_at = "ann", who("ann").pw_at
        resp = Response(iter([b"x"]))
        assert oc.track_response(resp, "/api/agents/a1/self-update") is resp
    assert oc._entries == set()


def test_a_change_made_by_another_process_is_seen(users):
    entry = oc.add(who("ann"), "x")
    manager_users.UserStore(users._path).set_temporary("ann", auth.scrypt_hash("temporary-pw-3"))
    assert oc.check() == 1 and entry.ended


@pytest.mark.parametrize("content", [None, "", "{broken"], ids=["missing", "empty", "damaged"])
def test_an_unusable_user_file_ends_nothing(users, content):
    entry = oc.add(who("ann"), "x")
    if content is None:
        users._path.unlink()
    else:
        users._path.write_text(content)
    assert oc.check() == 0 and not entry.ended


def test_an_unreadable_user_file_ends_nothing(users, monkeypatch):
    entry = oc.add(who("ann"), "x")

    def refuse():
        raise PermissionError("no")
    monkeypatch.setattr(users, "_doc", refuse)
    with pytest.raises(PermissionError):
        oc.check()
    assert not entry.ended and entry in oc._entries


def test_the_checker_runs_right_after_a_user_change(users, monkeypatch):
    monkeypatch.setattr(oc, "CHECK_EVERY_S", 60.0)
    stop = threading.Event()
    ended = threading.Event()
    t = oc.start(stop.is_set)
    try:
        oc.add(who("ann"), "x", close=ended.set)
        users.set_disabled("ann", True)
        assert ended.wait(5)
    finally:
        stop.set()
        oc.wake()
        t.join(5)
    assert not t.is_alive()


def test_a_new_connection_wakes_the_checker_only_around_a_user_change(users, monkeypatch):
    monkeypatch.setattr(oc, "_last_save", float("-inf"))
    oc._wake.clear()
    oc.opened()
    assert not oc._wake.is_set()
    users.set_disabled("ann", True)
    oc._wake.clear()
    oc.opened()
    assert oc._wake.is_set()


def test_one_failing_close_does_not_stop_the_others(users):
    ended = []

    def broken():
        raise RuntimeError("x")
    oc.add(who("ann"), "a", close=broken)
    oc.add(who("ann"), "b", close=lambda: ended.append("b"))
    users.set_disabled("ann", True)
    assert oc.check() == 2 and ended == ["b"]


# ── terminals ────────────────────────────────────────────────────────
@pytest.fixture
def shells(users, monkeypatch):
    """Terminal routes against a fake agent; returns the paths it was asked for."""
    calls, made = [], iter(range(100))

    def agent_request(method, agent, path, **_kw):
        calls.append(path)
        body = {"ok": True, "sid": f"s{next(made)}"} if path == "/terminal/create" else {"ok": True}
        return SimpleNamespace(status_code=200, content=b"{}", headers={}, json=lambda: body), [], None

    monkeypatch.setattr(terminal, "_pick_agent",
                        lambda _kind: ({"agent_id": "a" * 32, "hostname": "h", "token": "t"}, None))
    monkeypatch.setattr(terminal.agent_registry, "agent_request", agent_request)
    monkeypatch.setattr(terminal.agent_registry, "load_agents",
                        lambda: {"agents": {"a" * 32: {"agent_id": "a" * 32, "hostname": "h", "token": "t"}}})
    monkeypatch.setattr(terminal, "_to_close", {})
    monkeypatch.setattr(terminal, "_CLOSE_RETRY_S", 0.01)
    monkeypatch.setattr(terminal, "_term_owner", type(terminal._term_owner)())
    monkeypatch.setattr(terminal, "_term_entry", {})
    return calls


def new_shell(client):
    return client.post("/api/terminal/create", json={}).get_json()["sid"]


def wait_until(ok):
    end = time.monotonic() + 5
    while not ok() and time.monotonic() < end:
        time.sleep(0.01)
    return ok()


@pytest.mark.parametrize("change", [
    lambda s: s.set_password("ann", "x"), lambda s: s.set_disabled("ann", True),
    lambda s: s.delete("ann"), lambda s: s.set_role("ann", "operator"),
], ids=["reset", "disable", "delete", "operator"])
def test_a_users_shells_are_closed_on_the_agent(users, shells, change):
    anns, bens = new_shell(sign_in("ann")), new_shell(sign_in("ben"))
    change(users)
    assert oc.check() == 1
    assert wait_until(lambda: anns not in terminal._term_owner)
    assert f"/terminal/close/{anns}" in shells and f"/terminal/close/{bens}" not in shells
    assert bens in terminal._term_owner


@pytest.mark.parametrize("failure", ["unreachable", "refused", "raises"])
def test_a_failed_close_is_tried_again(users, shells, monkeypatch, failure):
    sid = new_shell(sign_in("ann"))
    works, tries = terminal.agent_registry.agent_request, []

    def flaky(*a, **kw):
        tries.append(a[2])
        if len(tries) > 2:
            return works(*a, **kw)
        if failure == "raises":
            raise RuntimeError("x")
        return (None if failure == "unreachable" else SimpleNamespace(status_code=500)), [], "down"
    monkeypatch.setattr(terminal.agent_registry, "agent_request", flaky)
    users.set_disabled("ann", True)
    assert oc.check() == 1
    assert wait_until(lambda: not terminal._to_close)
    assert tries == [f"/terminal/close/{sid}"] * 3 and sid not in terminal._term_owner


def test_closing_gives_up_in_the_end(users, shells, monkeypatch):
    sid = new_shell(sign_in("ann"))
    monkeypatch.setattr(terminal, "_CLOSE_GIVE_UP_S", 0.05)
    monkeypatch.setattr(terminal.agent_registry, "agent_request", lambda *_a, **_k: (None, [], "down"))
    users.set_disabled("ann", True)
    assert oc.check() == 1
    assert wait_until(lambda: not terminal._to_close) and sid not in terminal._term_owner


def test_an_own_password_change_keeps_this_browsers_shells(users, shells):
    here, there = sign_in("ann"), sign_in("ann")
    kept, ended = new_shell(here), new_shell(there)
    here.post("/api/account/password", json={"current_password": PW, "new_password": "another-horse-2"})
    assert oc.check() == 1
    assert wait_until(lambda: ended not in terminal._term_owner) and kept in terminal._term_owner


def test_closed_and_evicted_shells_leave_the_list(users, shells, monkeypatch):
    monkeypatch.setattr(terminal, "_TERM_OWNER_MAX", 2)
    c = sign_in("ann")
    sids = [new_shell(c) for _ in range(3)]
    assert len(oc._entries) == 2 and sids[0] not in terminal._term_entry
    assert c.post(f"/api/terminal/close/{sids[1]}").status_code == 200
    assert len(oc._entries) == 1 and list(terminal._term_entry) == [sids[2]]


# ── tickets, the live-state daemon and the WebSocket bridge ──────────
def test_a_ticket_stops_working_when_its_user_is_disabled(users):
    c = sign_in("ann")
    good, late = (c.get("/api/alarm-ws-ticket").get_json()["ticket"] for _ in range(2))
    assert oc.owner_of(good).user == "ann"
    assert M.ws_handshake_denial(f"/ws/alarm?ticket={good}") is None
    users.set_disabled("ann", True)
    assert M.ws_handshake_denial(f"/ws/alarm?ticket={late}") == (1008, "unauthorized")


def test_a_tool_pages_websocket_ticket_belongs_to_its_user(users, monkeypatch):
    monkeypatch.setattr(auth.tool_origin, "listener_kind", lambda: "tools")
    cookie = M._sign_tool_claims({"u": "ann", "r": "admin", "p": who("ann").pw_at,
                                  "e": int(time.time()) + 60}, b"tool-cookie-key")
    c = M.app.test_client()
    c.set_cookie(M._TOOL_COOKIE, cookie)
    ticket = c.get("/api/openclaw-ws-ticket").get_json()["ticket"]
    assert oc.owner_of(ticket) == who("ann", login="")
    users.set_disabled("ann", True)
    assert M.ws_handshake_denial(f"/ws/openclaw?ticket={ticket}") == (1008, "unauthorized")


def test_unknown_and_expired_tokens_are_refused(users, monkeypatch):
    monkeypatch.setattr(oc, "_PURGE_EVERY_S", 0.0)
    monkeypatch.setattr(oc, "_next_purge", 0.0)
    assert oc.admit("never-issued") == (False, None)
    oc.note_owner("old", None, -1)
    assert oc.admit("old") == (False, None)
    oc.note_owner("new", None, 60)
    assert oc.admit("new") == (True, None) and "old" not in oc._owners


async def test_users_asking_in_the_same_second_get_their_own_live_state_token(users, monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(M.settings.manager, "stream_proxy_port", 5445, raising=False)
    monkeypatch.setattr(M, "_custom_manager_tls_files", lambda **_kw: None)
    monkeypatch.setattr(sse_daemon, "is_running", lambda: True)
    monkeypatch.setattr(M.agent_registry, "resolve_agent_by_id", lambda aid, capability=None: {"agent_id": aid})
    monkeypatch.setattr(M.agent_registry, "handoff_key", lambda: b"k" * 32)
    monkeypatch.setattr(M.agent_registry, "time", SimpleNamespace(time=lambda now=time.time(): now))
    clients = [sign_in("ann"), sign_in("ben")]
    urls = [urlsplit(c.get("/api/llama-state/stream-info?agent=ag1").get_json()["url"]) for c in clients]
    ann, ben = (f"{u.path}?{u.query}" for u in urls)
    assert [oc.owner_of(parse_qs(u.query)["token"][0]).user for u in urls] == ["ann", "ben"]
    app = sse_daemon._build_app(secret=b"k" * 32, snapshot_fn=lambda _aid: {}, lifetime_s=30.0, keepalive_s=30.0,
                                store=provider_state._ProviderSampleStore(), admit=oc.admit, track=oc.track)
    async with TestClient(TestServer(app)) as client:
        assert (await client.get(ann[:-1] + ("0" if ann[-1] != "0" else "1"))).status == 401
        a, b = await client.get(ann), await client.get(ben)
        for resp in (a, b):
            assert resp.status == 200
            await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
        users.set_disabled("ann", True)
        assert oc.check() == 1
        assert await asyncio.wait_for(a.content.read(), 5) == b""
        assert not b.content.at_eof()
        assert (await client.get(ann)).status == 401 and (await client.get(ben)).status == 200


async def test_the_live_state_stream_ends_and_cannot_reconnect(users, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(sse_daemon, "_verify_handoff", lambda *_a: True)
    PATH, token = sse_daemon.PATH, "1.sig"
    app = sse_daemon._build_app(secret=b"x", snapshot_fn=lambda _aid: {"state": "x"}, lifetime_s=30.0,
                                keepalive_s=30.0, store=provider_state._ProviderSampleStore(),
                                admit=oc.admit, track=oc.track)
    async with TestClient(TestServer(app)) as client:
        assert (await client.get(f"{PATH}?agent=ag1&token={token}")).status == 401
        oc.note_owner(token, who("ann"), 60)
        resp = await client.get(f"{PATH}?agent=ag1&token={token}")
        await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
        users.set_disabled("ann", True)
        assert oc.check() == 1
        assert await asyncio.wait_for(resp.content.read(), 5) == b""
        assert (await client.get(f"{PATH}?agent=ag1&token={token}")).status == 401
    assert oc._entries == set()


async def test_the_bridge_stops_both_directions_when_ended():
    stopped = []

    async def pipe(name):
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(name)
    ended = asyncio.Event()
    task = asyncio.create_task(M._run_until_ended(ended, pipe("in"), pipe("out")))
    await asyncio.sleep(0.05)
    assert not task.done()
    ended.set()
    await asyncio.wait_for(task, 5)
    assert sorted(stopped) == ["in", "out"]


async def test_the_bridge_waits_for_both_directions():
    done = []

    async def pipe(name, seconds):
        await asyncio.sleep(seconds)
        done.append(name)
    await asyncio.wait_for(M._run_until_ended(asyncio.Event(), pipe("a", 0.01), pipe("b", 0.05)), 5)
    assert done == ["a", "b"]


async def test_a_live_bridge_connection_ends_on_both_sides(users, monkeypatch):
    import websockets
    upstream_gone = asyncio.Event()

    async def engine(ws):
        await ws.send("hello")
        await ws.wait_closed()
        upstream_gone.set()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setitem(M._ws_relay_state, "status", "off")
    monkeypatch.setattr(M.settings.manager, "ws_proxy_port", port, raising=False)
    monkeypatch.setattr(M, "_custom_manager_tls_files", lambda **_kw: None)
    async with websockets.serve(engine, "127.0.0.1", 0) as upstream:
        engine_port = next(iter(upstream.sockets)).getsockname()[1]
        monkeypatch.setattr(M, "_alarm_engine_url", f"http://127.0.0.1:{engine_port}")
        M._maybe_start_alarm_ws_proxy()
        for _ in range(100):
            try:
                (await asyncio.open_connection("127.0.0.1", port))[1].close()
                break
            except OSError:
                await asyncio.sleep(0.05)
        ticket = sign_in("ann").get("/api/alarm-ws-ticket").get_json()["ticket"]
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/alarm?ticket={ticket}") as ws:
            assert await asyncio.wait_for(ws.recv(), 5) == "hello"
            users.set_disabled("ann", True)
            assert oc.check() == 1
            await asyncio.wait_for(ws.wait_closed(), 5)
            assert (ws.close_code, ws.close_reason) == (1008, "signed out")
        await asyncio.wait_for(upstream_gone.wait(), 5)
