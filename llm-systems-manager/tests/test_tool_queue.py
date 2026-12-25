"""#897: tool_run job kind — start on the agent, wait on tools/state, cancel, restart re-entry, start-or-queue."""
from __future__ import annotations

import contextlib
import sqlite3
import threading
import types

import pytest

import jobs
import tool_queue as tq

A1, A2 = "a" * 32, "b" * 32
AGENTS = {A1: {"agent_id": A1, "token": "t1", "hostname": "gpu-01"},
          A2: {"agent_id": A2, "token": "t2", "hostname": "gpu-02"}}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeAgent:
    """Scripted agent: `starts` answers POST start paths, `states` is a list of tools/state bodies
    consumed one per GET (the last one repeats), None entries mean unreachable."""
    def __init__(self, starts=None, states=None, clock=None):
        self.starts = starts if starts is not None else {"ok": True, "run_id": "r1"}
        self.states = list(states or [{"bench_active": False, "autotune_active": False, "quality_active": False}])
        self.calls = []
        self.clock = clock

    def __call__(self, method, agent, path, **kw):
        self.calls.append((method, agent["agent_id"], path, kw.get("json")))
        if method == "POST":
            if self.starts is None:
                return None
            if path.endswith("/stop"):
                return _Resp({"ok": True})
            if isinstance(self.starts, list):
                body = self.starts.pop(0) if len(self.starts) > 1 else self.starts[0]
            else:
                body = self.starts
            return _Resp(body, body.get("_status", 200))
        if self.clock is not None:
            self.clock.t += 3.0
        body = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if body is None:
            return None
        if body.get("_status", 200) != 200:
            return _Resp({}, body["_status"])
        return _Resp(body)


def _env(agent, clock=None, held=None, holder=None, max_queued=5, quiet=None):
    clock = clock or Clock()
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    jobs.init_table(conn)
    svc = jobs.Service(jobs.Store(lambda: conn), cfg=lambda: types.SimpleNamespace(workers=4, history_days=30),
                       now=clock, inline=True)
    deps = tq.Deps(agent_for=lambda aid: AGENTS.get(aid), agent_call=agent,
                   held_agents=lambda: set(held or ()), holder_tool=lambda aid: (holder or {}).get(aid),
                   hostname=lambda aid: AGENTS.get(aid, {}).get("hostname", ""),
                   note_start=lambda aid, p, t: agent.calls.append(("note", aid, p, t)),
                   max_queued=lambda: max_queued, sleep=lambda s: None, now=clock, quiet_build_change=quiet)
    q = tq.Queue(svc, deps)
    return q, svc, clock


def _spec(tool="benchmark", agent_id=A1, provider="llama", body=None):
    return {"provider": provider, "agent_id": agent_id, "tool": tool,
            "path": f"/{provider}/bench/run", "cancel": f"/{provider}/bench/cancel",
            "body": body or {"model_ids": ["org/m"]}, "model_id": "org/m"}


BUSY = {"bench_active": True, "autotune_active": False, "quality_active": False}
IDLE = {"bench_active": False, "autotune_active": False, "quality_active": False}


def test_run_starts_waits_for_flag_and_finishes_when_it_drops():
    agent = FakeAgent(states=[IDLE, BUSY, BUSY, IDLE])
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice", role="operator", source="ui")
    svc.tick()
    done = svc.get(row["id"])
    assert done["status"] == "done" and done["result"] == {"run_id": "r1"}
    assert [c for c in agent.calls if c[0] == "POST"][0] == ("POST", A1, "/llama/bench/run", {"model_ids": ["org/m"]})
    assert ("note", A1, "llama", "benchmark") in agent.calls
    assert done["state"]["run_id"] == "r1" and done["state"]["seen"] is True


def test_run_without_run_id_waits_on_flag():
    agent = FakeAgent(starts={"ok": True}, states=[IDLE, BUSY, IDLE])
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    done = svc.get(row["id"])
    assert done["status"] == "done" and done["result"] == {"run_id": "started"}


def test_refusal_at_start_keeps_the_row_queued():
    agent = FakeAgent(starts={"ok": False, "error": "a benchmark is already in progress"})
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "queued" and after["message"] == "waiting for the host"
    assert after["next_run"] == pytest.approx(1000.0 + tq.POLL_S)


def test_other_start_errors_fail_the_job():
    agent = FakeAgent(starts={"ok": False, "error": "model not found"})
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    assert svc.get(row["id"])["status"] == "failed"
    assert svc.get(row["id"])["message"] == "model not found"


def test_flag_never_seen_fails_after_grace():
    clock = Clock()
    agent = FakeAgent(states=[IDLE], clock=clock)
    q, svc, _ = _env(agent, clock=clock)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    assert svc.get(row["id"])["status"] == "failed"
    assert svc.get(row["id"])["message"] == "run did not start"


def test_unreachable_agent_fails_after_window():
    clock = Clock()
    agent = FakeAgent(states=[IDLE, BUSY, None], clock=clock)
    q, svc, _ = _env(agent, clock=clock)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    assert svc.get(row["id"])["status"] == "failed"
    assert svc.get(row["id"])["message"] == "agent unreachable"
    assert clock.t - 1000.0 >= tq.UNREACHABLE_MAX_S


def test_restart_reentry_skips_the_start_and_only_waits():
    agent = FakeAgent(states=[BUSY, IDLE])
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.set_state(row["id"], {"run_id": "r9", "started": 990.0, "seen": True})
    svc.tick()
    done = svc.get(row["id"])
    assert done["status"] == "done" and done["result"] == {"run_id": "r9"}
    assert not [c for c in agent.calls if c[0] == "POST"]
    # The tiles and the gate read the host busy again after the restart (#1132).
    assert ("note", A1, "llama", "benchmark") in agent.calls


def test_flag_never_seen_records_the_failure_without_paging():
    clock = Clock()
    agent = FakeAgent(states=[IDLE], clock=clock)
    q, svc, _ = _env(agent, clock=clock)
    alerts = []
    svc._alert = alerts.append
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    assert svc.get(row["id"])["status"] == "failed" and alerts == []


def test_start_errors_still_page():
    agent = FakeAgent(starts={"ok": False, "error": "model not found"})
    q, svc, _ = _env(agent)
    alerts = []
    svc._alert = alerts.append
    svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    assert len(alerts) == 1 and "model not found" in alerts[0]["message"]


def test_cancel_landing_during_the_start_stops_the_run_it_began():
    agent = FakeAgent(states=[IDLE, BUSY])
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    inner = agent.__call__

    def racing(method, a, path, **kw):
        resp = inner(method, a, path, **kw)
        if method == "POST" and path.endswith("/bench/run"):
            svc.cancel(row["id"], actor="alice")   # lands while the start is in flight
        return resp
    q.d.agent_call = racing
    svc.tick()
    assert ("POST", A1, "/llama/bench/cancel", None) in agent.calls
    assert svc.get(row["id"])["status"] == "cancelled"


def test_pre_step_failure_is_logged_as_a_warning(caplog):
    agent = FakeAgent(states=[IDLE, BUSY, IDLE])
    q, svc, _ = _env(agent)
    inner = agent.__call__

    def flaky(method, a, path, **kw):
        if path.endswith("/stop"):
            raise RuntimeError("boom")
        return inner(method, a, path, **kw)
    q.d.agent_call = flaky
    row = svc.submit(tq.KIND, {**_spec(), "pre": "/llama/server/stop"}, user="alice")
    with caplog.at_level("WARNING", logger="tool_queue"):
        svc.tick()
    assert svc.get(row["id"])["status"] == "done"
    assert any("pre-step /llama/server/stop failed: RuntimeError: boom" in r.getMessage() for r in caplog.records)


def test_cancel_running_job_posts_the_tool_cancel_path():
    agent = FakeAgent(states=[BUSY])
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.set_state(row["id"], {"run_id": "r1", "started": 1000.0, "seen": True})
    svc._store.update(row["id"], status="running", started=1000.0, lease=1030.0)
    svc.cancel(row["id"], actor="alice")
    assert ("POST", A1, "/llama/bench/cancel", None) in agent.calls
    assert svc.get(row["id"])["status"] == "cancelled"


def test_cancel_queued_job_never_touches_the_agent():
    agent = FakeAgent()
    q, svc, _ = _env(agent)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.cancel(row["id"], actor="alice")
    assert agent.calls == []
    assert svc.get(row["id"])["status"] == "cancelled"


def test_kind_metadata():
    q, svc, _ = _env(FakeAgent())
    k = svc.kind(tq.KIND)
    assert k.exclusive(_spec()) == [f"perf:{A1}"]
    assert k.label(_spec(tool="autotune")) == "Autotune · m · gpu-01"
    assert k.resume == "requeue" and k.limit_s(_spec()) == tq.MAX_RUN_S
    assert k.validate({"provider": "llama", "agent_id": A1, "tool": "nope"}, {})[1]
    assert k.validate({"provider": "lms", "agent_id": A1, "tool": "quality"}, {})[1]


# ── start-or-queue questions ──

def test_held_by_activity_by_live_row_and_by_batch():
    q, svc, _ = _env(FakeAgent(), held={A2})
    assert q.held(A2) is True and q.held(A1) is False
    svc.submit(tq.KIND, _spec(agent_id=A1), user="alice")
    assert q.held(A1) is True
    svc.register(jobs.Kind("autotune_batch", "Autotune batch", run=lambda j: jobs.ok(),
                           exclusive=lambda spec: [f"perf:{a}" for a in spec["agent_ids"]]))
    assert q.held("c" * 32) is False
    batch = svc.submit("autotune_batch", {"agent_ids": ["c" * 32]}, user="bob", not_before=5000.0)
    assert q.held("c" * 32) is False          # a batch that has not started holds nothing yet
    svc._store.update(batch["id"], status="running", started=1000.0, lease=1030.0)
    assert q.held("c" * 32) is True


def test_submit_positions_are_fifo_per_host_and_capped():
    q, svc, _ = _env(FakeAgent(), held={A1}, max_queued=2)
    first = q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
                     cancel="/llama/bench/cancel", body={"model_ids": ["org/m"]}, user="alice", role="operator")
    second = q.submit(provider="llama", agent=AGENTS[A1], tool="autotune", path="/llama/autotune/run",
                      cancel="/llama/autotune/cancel", body={"model_ids": ["org/n"]}, user="bob", role="operator")
    assert first["position"] == 1 and second["position"] == 2
    assert first["wait_for"] == "the run in progress"
    with pytest.raises(tq.QueueFull, match="2 runs already queued on gpu-01"):
        q.submit(provider="llama", agent=AGENTS[A1], tool="quality", path="/llama/autotune/run",
                 cancel="/llama/autotune/cancel", body={"model_ids": ["org/m"]}, user="alice", role="operator")
    other = q.submit(provider="llama", agent=AGENTS[A2], tool="benchmark", path="/llama/bench/run",
                     cancel="/llama/bench/cancel", body={}, user="alice", role="operator")
    assert other["position"] == 1
    row = svc.get(first["job_id"])
    assert row["spec"]["model_id"] == "org/m" and row["label"] == "Benchmark · m · gpu-01"
    assert row["exclusive"] == [f"perf:{A1}"] and row["source"] == "ui" and row["user"] == "alice"


def test_wait_for_names_the_holder():
    q, svc, _ = _env(FakeAgent(), held={A1}, holder={A1: "autotune"})
    assert q.wait_for(A1) == "Autotune on gpu-01"
    q2, svc2, _ = _env(FakeAgent())
    row = svc2.submit(tq.KIND, _spec(tool="quality"), user="alice")
    svc2._store.update(row["id"], status="running", started=1000.0, lease=2000.0)
    assert q2.wait_for(A1) == "Quality guard on gpu-01"


def test_snapshot_groups_by_host_running_first():
    q, svc, clock = _env(FakeAgent(), held={A1})
    a = svc.submit(tq.KIND, _spec(agent_id=A1, tool="benchmark"), user="alice")
    clock.t += 1
    b = svc.submit(tq.KIND, _spec(agent_id=A1, tool="autotune"), user="bob")
    clock.t += 1
    c = svc.submit(tq.KIND, _spec(agent_id=A2, tool="quality"), user="alice")
    svc._store.update(b["id"], status="running", started=clock.t, lease=clock.t + 30)
    snap = q.snapshot()
    assert [r["job_id"] for r in snap[A1]] == [b["id"], a["id"]]
    assert snap[A1][0]["status"] == "running" and snap[A1][1]["user"] == "alice"
    assert snap[A2] == [{"job_id": c["id"], "tool": "quality", "provider": "llama", "model_id": "org/m", "user": "alice",
                         "status": "queued", "created": c["created"], "path": "/llama/bench/run", "run_id": ""}]


def test_can_wait_needs_a_readable_tools_state():
    q, _, _ = _env(FakeAgent(states=[IDLE]))
    assert q.can_wait(AGENTS[A1], "llama") is True
    q2, _, _ = _env(FakeAgent(states=[{"_status": 404}]))
    assert q2.can_wait(AGENTS[A1], "llama") is False
    q3, _, _ = _env(FakeAgent(states=[None]))
    assert q3.can_wait(AGENTS[A1], "llama") is False


def test_model_of_reads_every_body_shape():
    assert tq.model_of({"model_id": "a/b:Q4"}) == "a/b:Q4"
    assert tq.model_of({"model_ids": ["x/y", "z"]}) == "x/y"
    assert tq.model_of({"model": "vllm/m"}) == "vllm/m"
    assert tq.model_of({}) == "" and tq.model_of(None) == ""


def test_host_held_by_activity_waits_before_posting():
    agent = FakeAgent(states=[IDLE, BUSY, IDLE])
    held = {A1}
    q, svc, clock = _env(agent, held=held)
    row = svc.submit(tq.KIND, _spec(), user="alice")
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "queued" and after["message"] == "waiting for the host"
    assert not [c for c in agent.calls if c[0] == "POST"]
    held.clear()
    clock.t += tq.POLL_S + 1
    svc.tick()
    assert svc.get(row["id"])["status"] == "done"
    assert [c for c in agent.calls if c[0] == "POST"][0] == ("POST", A1, "/llama/bench/run", {"model_ids": ["org/m"]})


def test_max_run_scales_with_the_autotune_budget():
    q, svc, _ = _env(FakeAgent())
    k = svc.kind(tq.KIND)
    assert k.limit_s(_spec(tool="autotune", body={"model_ids": ["a", "b"], "budget_min": 240})) == 240 * 60 * 2 + 1800
    assert k.limit_s(_spec()) == tq.MAX_RUN_S
    assert k.limit_s(_spec(tool="autotune", body={"model_ids": ["a", "b", "c"], "budget_min": 600})) == tq.MAX_RUN_CEIL_S


def test_pre_path_posts_before_the_start():
    agent = FakeAgent(states=[IDLE, BUSY, IDLE])
    q, svc, _ = _env(agent)
    spec = dict(_spec(), pre="/llama/server/stop")
    row = svc.submit(tq.KIND, spec, user="alice")
    assert svc.get(row["id"])["spec"]["pre"] == "/llama/server/stop"
    svc.tick()
    posts = [c[2] for c in agent.calls if c[0] == "POST"]
    assert posts == ["/llama/server/stop", "/llama/bench/run"]
    assert svc.get(row["id"])["status"] == "done"


def test_no_pre_path_posts_only_the_start():
    agent = FakeAgent(states=[IDLE, BUSY, IDLE])
    q, svc, _ = _env(agent)
    q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
             cancel="/llama/bench/cancel", body={"model_ids": ["org/m"]}, user="alice", role="operator")
    svc.tick()
    assert [c[2] for c in agent.calls if c[0] == "POST"] == ["/llama/bench/run"]


def test_submit_carries_pre_into_the_spec():
    q, svc, _ = _env(FakeAgent())
    info = q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
                    cancel="/llama/bench/cancel", body={}, user="alice", role="operator", pre="/llama/server/stop")
    assert svc.get(info["job_id"])["spec"]["pre"] == "/llama/server/stop"


def test_busy_agent_state_holds_the_pre_step_and_the_start():
    agent = FakeAgent(states=[{**IDLE, "autotune_active": True}, IDLE, BUSY, IDLE])
    q, svc, clock = _env(agent)
    row = svc.submit(tq.KIND, dict(_spec(), pre="/llama/server/stop"), user="alice")
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "queued" and after["message"] == "waiting for the host"
    assert not [c for c in agent.calls if c[0] == "POST"]
    clock.t += tq.POLL_S + 1
    svc.tick()
    assert [c[2] for c in agent.calls if c[0] == "POST"] == ["/llama/server/stop", "/llama/bench/run"]
    assert svc.get(row["id"])["status"] == "done"


def test_pre_step_posts_once_across_refusals():
    refuse = {"ok": False, "error": "a benchmark is already in progress"}
    agent = FakeAgent(starts=[refuse, refuse, {"ok": True, "run_id": "r1"}], states=[IDLE, IDLE, IDLE, BUSY, IDLE])
    q, svc, clock = _env(agent)
    row = svc.submit(tq.KIND, dict(_spec(), pre="/llama/server/stop"), user="alice")
    for _ in range(3):
        svc.tick()
        clock.t += tq.POLL_S + 1
    posts = [c[2] for c in agent.calls if c[0] == "POST"]
    assert posts == ["/llama/server/stop", "/llama/bench/run", "/llama/bench/run", "/llama/bench/run"]
    done = svc.get(row["id"])
    assert done["status"] == "done" and done["state"]["run_id"] == "r1"


def test_queued_live_run_with_builds_arms_quiet_at_dispatch():
    clock = Clock()
    agent = FakeAgent(states=[IDLE, BUSY, IDLE], clock=clock)
    held, armed = {A1}, []
    q, svc, _ = _env(agent, clock=clock, held=held, quiet=lambda aid: armed.append((aid, clock.t)))
    live = dict(_spec(body={"model_id": "org/m", "builds": ["/x/llama-server"]}), path="/llama/bench/live/run")
    plain = dict(_spec(body={"model_id": "org/m"}), path="/llama/bench/live/run")
    offline = _spec(body={"model_ids": ["org/m"], "builds": ["/x/llama-server"]})
    rows = [svc.submit(tq.KIND, s, user="alice") for s in (live, plain, offline)]
    svc.tick()
    assert armed == [] and svc.get(rows[0]["id"])["status"] == "queued"
    held.clear()
    clock.t += 5000
    t0 = clock.t
    svc.tick()
    assert len(armed) == 1 and armed[0][0] == A1 and armed[0][1] >= t0
    assert svc.get(rows[0]["id"])["status"] == "done"
    assert len([c for c in agent.calls if c[0] == "POST"]) == 3


def test_max_run_ignores_malformed_budget_fields():
    q, svc, _ = _env(FakeAgent())
    k = svc.kind(tq.KIND)
    assert k.limit_s({"body": {"budget_min": "abc", "model_ids": "x"}}) == tq.MAX_RUN_S
    assert k.limit_s({"body": "nope"}) == tq.MAX_RUN_S


# ── report_card kind (#1136) ─────────────────────────────────────────────

class FakeCards:
    """Scripted in-manager Report Card runner: `script` is the status answers per run (last repeats)."""
    def __init__(self, script=None, start_ok=True, on_status=None):
        self.script = list(script or [None, {"event": "done", "card": {"result": {"model": "m", "gen_tps": 40.0}}}])
        self.start_ok, self.on_status = start_ok, on_status
        self.runs, self.started, self.cancelled = {}, [], []

    def start(self, req):
        if not self.start_ok:
            return None
        rid = f"rc{len(self.started) + 1}"
        self.started.append(req)
        self.runs[rid] = list(self.script)
        return rid

    def status(self, rid):
        if self.on_status:
            self.on_status(rid)
        if rid not in self.runs:
            return {"event": "lost"}
        seq = self.runs[rid]
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def cancel(self, rid):
        self.cancelled.append(rid)
        self.runs[rid] = [{"event": "cancelled"}]


def _card_env(cards, agent=None, clock=None, held=None, max_queued=5):
    agent = agent or FakeAgent()
    clock = clock or Clock()
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    jobs.init_table(conn)
    svc = jobs.Service(jobs.Store(lambda: conn), cfg=lambda: types.SimpleNamespace(workers=4, history_days=30),
                       now=clock, inline=True)
    deps = tq.Deps(agent_for=lambda aid: AGENTS.get(aid), agent_call=agent,
                   held_agents=lambda: set(held or ()), holder_tool=lambda aid: None,
                   hostname=lambda aid: AGENTS.get(aid, {}).get("hostname", ""),
                   note_start=lambda aid, p, t: None, max_queued=lambda: max_queued,
                   sleep=lambda s: None, now=clock,
                   card_start=cards.start, card_status=cards.status, card_cancel=cards.cancel)
    return tq.Queue(svc, deps), svc, clock


REQ = {"agent": A1, "provider": "llama", "mode": "standard", "model": "", "model_key": "small",
       "price_kwh": 0.15, "confirm_vllm": False, "confirm_download": False}


def _card_spec(agent_id=A1, provider="llama", req=None):
    return {"provider": provider, "agent_id": agent_id, "req": req or dict(REQ, agent=agent_id)}


def test_card_kind_is_registered_only_with_runner_deps():
    q, svc, _ = _env(FakeAgent())
    assert svc.kind(tq.CARD_KIND) is None
    q, svc, _ = _card_env(FakeCards())
    assert svc.kind(tq.CARD_KIND).exclusive(_card_spec()) == [f"perf:{A1}"]


def test_card_validate_requires_agent_provider_and_req():
    q, svc, _ = _card_env(FakeCards())
    with pytest.raises(jobs.JobError):
        svc.submit(tq.CARD_KIND, {"provider": "llama", "agent_id": A1}, user="alice")
    row = svc.submit(tq.CARD_KIND, _card_spec(req=dict(REQ, mode="custom", model="org/big:q4")), user="alice")
    assert row["spec"]["tool"] == tq.CARD_TOOL and row["spec"]["model_id"] == "org/big:q4"
    assert row["label"] == "Report Card · big · gpu-01"


def test_card_job_waits_for_a_held_host_then_runs_to_done():
    cards = FakeCards()
    held = {A1}
    q, svc, clock = _card_env(cards, held=held)
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice", role="operator", source="ui")
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "queued" and after["message"] == "waiting for the host"
    assert cards.started == []
    held.clear()
    clock.t += tq.POLL_S + 1
    svc.tick()
    done = svc.get(row["id"])
    assert done["status"] == "done"
    assert done["result"] == {"run_id": "rc1", "model": "m", "gen_tps": 40.0}
    assert done["state"]["run_id"] == "rc1"
    assert cards.started == [dict(REQ)]


def test_card_job_waits_while_the_agent_reports_a_tool_running():
    cards = FakeCards()
    q, svc, clock = _card_env(cards, agent=FakeAgent(states=[BUSY, IDLE]))
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice")
    svc.tick()
    assert svc.get(row["id"])["status"] == "queued" and cards.started == []
    clock.t += tq.POLL_S + 1
    svc.tick()
    assert svc.get(row["id"])["status"] == "done"


def test_card_job_waits_when_the_runner_refuses_the_start():
    cards = FakeCards(start_ok=False)
    q, svc, _ = _card_env(cards)
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice")
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "queued" and after["message"] == "waiting for the host"


def test_card_job_reports_the_runner_error():
    cards = FakeCards(script=[{"event": "error", "error": "reference model is not installed"}])
    q, svc, _ = _card_env(cards)
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice")
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "failed" and after["message"] == "reference model is not installed"


def test_card_job_cancelled_by_the_runner_fails_quietly():
    cards = FakeCards(script=[{"event": "cancelled"}])
    q, svc, _ = _card_env(cards)
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice")
    svc.tick()
    assert svc.get(row["id"])["status"] == "failed" and svc.get(row["id"])["message"] == "cancelled"


def test_card_cancel_hook_stops_the_runner():
    box = {}
    cards = FakeCards(script=[None, None, {"event": "done", "card": {}}],
                      on_status=lambda rid: box["svc"].cancel(box["id"], actor="alice"))
    q, svc, _ = _card_env(cards)
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice")
    box.update(svc=svc, id=row["id"])
    svc.tick()
    after = svc.get(row["id"])
    assert after["status"] == "cancelled"
    assert cards.cancelled == ["rc1"]


def test_card_job_restarts_from_scratch_after_a_manager_restart():
    cards = FakeCards()
    q, svc, _ = _card_env(cards)
    row = svc.submit(tq.CARD_KIND, _card_spec(), user="alice")
    svc.set_state(row["id"], {"run_id": "gone", "started": 1.0})
    svc.tick()
    done = svc.get(row["id"])
    assert done["status"] == "done" and done["state"]["run_id"] == "rc1"
    assert cards.started == [dict(REQ)]


def test_card_rows_hold_the_host_and_show_in_the_snapshot():
    q, svc, _ = _card_env(FakeCards())
    assert q.held(A1) is False
    info = q.submit_card(provider="llama", agent=AGENTS[A1], req=dict(REQ), user="alice", role="operator")
    assert info["position"] == 1 and q.held(A1) is True
    rows = q.snapshot()[A1]
    assert rows[0]["tool"] == tq.CARD_TOOL and rows[0]["run_id"] == "" and rows[0]["job_id"] == info["job_id"]
    svc._store.update(info["job_id"], status="running", state={"run_id": "rc7"})
    assert q.snapshot()[A1][0]["run_id"] == "rc7"
    assert q.wait_for(A1) == "Report Card on gpu-01"
    second = q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
                      cancel="/llama/bench/cancel", body={"model_ids": ["org/m"]}, user="bob", role="operator")
    assert second["position"] == 1 and second["wait_for"] == "Report Card on gpu-01"


def test_card_and_tool_rows_share_the_queue_cap():
    q, svc, _ = _card_env(FakeCards(), max_queued=2)
    q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
             cancel="/llama/bench/cancel", body={}, user="alice", role="operator")
    q.submit_card(provider="llama", agent=AGENTS[A1], req=dict(REQ), user="alice", role="operator")
    with pytest.raises(tq.QueueFull):
        q.submit_card(provider="llama", agent=AGENTS[A1], req=dict(REQ), user="alice", role="operator")
    with pytest.raises(tq.QueueFull):
        q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
                 cancel="/llama/bench/cancel", body={}, user="alice", role="operator")


@pytest.mark.parametrize("card", [False, True])
def test_two_submits_at_once_never_pass_the_cap(card):
    q, svc, _ = _card_env(FakeCards(), max_queued=5)
    # sqlite's shared in-memory connection is not safe across threads, so each store call is serialised.
    store, guard = svc._store, threading.Lock()
    for name in ("insert", "rows"):
        def locked(*a, _fn=getattr(store, name), **k):
            with guard:
                return _fn(*a, **k)
        setattr(store, name, locked)

    def submit():
        if card:
            return q.submit_card(provider="llama", agent=AGENTS[A1], req=dict(REQ), user="alice", role="operator")
        return q.submit(provider="llama", agent=AGENTS[A1], tool="benchmark", path="/llama/bench/run",
                        cancel="/llama/bench/cancel", body={}, user="alice", role="operator")

    for _ in range(4):
        submit()
    both, check, out = threading.Barrier(2), q._queued_or_full, []

    def slow_check(aid):
        rows = check(aid)
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait(0.3)
        return rows

    q._queued_or_full = slow_check

    def click():
        try:
            out.append(submit()["position"])
        except tq.QueueFull:
            out.append("full")

    clicks = [threading.Thread(target=click) for _ in range(2)]
    for t in clicks:
        t.start()
    for t in clicks:
        t.join(10)
    assert sorted(out, key=str) == [5, "full"] and len(q.rows_for(A1)) == 5
