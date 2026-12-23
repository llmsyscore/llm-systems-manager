"""#472: desired-state validation + normalization."""
from __future__ import annotations
import pytest
import agent_registry
import autopilot as ap

def test_minimal_entry_normalizes_defaults():
    st = ap.validate_state({"enabled": True, "entries": [
        {"model": "m1", "provider": "llama"}], "hosts": {}})
    e = st["entries"][0]
    assert e["failover"] == "semi" and e["min_replicas"] == 1
    assert e["max_replicas"] == 1 and e["placement"] == "auto"
    assert "autoscale" not in e

def test_autoscale_defaults_applied_when_range_open():
    st = ap.validate_state({"enabled": False, "entries": [
        {"model": "m1", "provider": "llama", "max_replicas": 3}], "hosts": {}})
    a = st["entries"][0]["autoscale"]
    assert a == {"target_saturation": 0.75, "up_window_s": 120,
                 "down_window_s": 900}

@pytest.mark.parametrize("bad", [
    {"model": "", "provider": "llama"},
    {"model": "m", "provider": "ollama"},
    {"model": "m", "provider": "llama", "failover": "yolo"},
    {"model": "m", "provider": "llama", "min_replicas": 0},
    {"model": "m", "provider": "llama", "min_replicas": 3, "max_replicas": 2},
    {"model": "m", "provider": "llama", "placement": ["x"]},
    {"model": "m", "provider": "llama", "placement": {"a": 1}},
    {"model": "m", "provider": "llama", "placement": 5},
    {"model": "m", "provider": "llama", "placement": ""},
    {"model": "m", "provider": "llama", "min_replicas": ["x"]},
    {"model": "m", "provider": "llama", "max_replicas": ["x"]},
    {"model": "m", "provider": "llama", "priority": ["x"]},
    {"model": "m", "provider": "llama", "min_replicas": {"a": 1}},
    {"model": "m", "provider": "llama", "size_mb": 0},
    {"model": "m", "provider": "llama", "size_mb": -5},
    {"model": "m", "provider": "llama", "size_mb": ["x"]},
    {"model": "m", "provider": "llama", "size_mb": "garbage"},
])
def test_invalid_entries_rejected(bad):
    with pytest.raises(ValueError):
        ap.validate_state({"enabled": True, "entries": [bad], "hosts": {}})


def test_entry_size_mb_kept_and_coerced():
    st = ap.validate_state({"enabled": True, "entries": [
        {"model": "m1", "provider": "vllm", "size_mb": 15000},
        {"model": "m2", "provider": "llama", "size_mb": "8192"}], "hosts": {}})
    assert st["entries"][0]["size_mb"] == 15000
    assert st["entries"][1]["size_mb"] == 8192


@pytest.mark.parametrize("blank", [None, ""])
def test_entry_size_mb_blank_means_absent(blank):
    st = ap.validate_state({"enabled": True, "entries": [
        {"model": "m1", "provider": "vllm", "size_mb": blank}], "hosts": {}})
    assert "size_mb" not in st["entries"][0]


def test_entry_size_mb_absent_key_stays_absent():
    st = ap.validate_state({"enabled": True, "entries": [
        {"model": "m1", "provider": "vllm"}], "hosts": {}})
    assert "size_mb" not in st["entries"][0]


def test_hosts_config_dropped():
    # Any submitted hosts shape is ignored, not validated.
    st = ap.validate_state({"enabled": True, "entries": [],
                            "hosts": {"a" * 32: {"sleep_after_idle_min": -5}}})
    assert st["hosts"] == {}
    st = ap.validate_state({"enabled": True, "entries": [], "hosts": ["junk"]})
    assert st["hosts"] == {}

def test_duplicate_model_provider_rejected():
    with pytest.raises(ValueError):
        ap.validate_state({"enabled": True, "entries": [
            {"model": "m", "provider": "llama"},
            {"model": "m", "provider": "llama"}], "hosts": {}})

def test_non_dict_entry_rejected():
    with pytest.raises(ValueError):
        ap.validate_state({"enabled": True, "entries": ["m1"], "hosts": {}})

def test_non_list_entries_rejected():
    with pytest.raises(ValueError):
        ap.validate_state({"enabled": True, "entries": "m1", "hosts": {}})

def test_non_dict_autoscale_rejected():
    with pytest.raises(ValueError):
        ap.validate_state({"enabled": True, "entries": [
            {"model": "m", "provider": "llama", "min_replicas": 1,
             "max_replicas": 2, "autoscale": "fast"}], "hosts": {}})


def _with_autoscale(asc):
    return {"enabled": True, "entries": [
        {"model": "m1", "provider": "llama", "max_replicas": 2, "autoscale": asc}]}


@pytest.mark.parametrize("bad", [
    {"target_saturation": "high"}, {"target_saturation": 0}, {"target_saturation": 1.01},
    {"target_saturation": float("nan")}, {"target_saturation": float("inf")},
    {"target_saturation": True}, {"target_saturation": None}, {"target_saturation": [0.5]},
    {"up_window_s": 0}, {"up_window_s": 29}, {"up_window_s": 1201}, {"up_window_s": "soon"},
    {"up_window_s": True}, {"down_window_s": 3600}, {"down_window_s": float("inf")},
    {"down_window_s": None}, {"up_window_s": 1200.9},
])
def test_bad_autoscale_values_rejected(bad):
    # #1530: the message names the field.
    with pytest.raises(ValueError, match=next(iter(bad))):
        ap.validate_state(_with_autoscale(bad))


def test_autoscale_values_coerced_and_unknown_keys_dropped():
    st = ap.validate_state(_with_autoscale(
        {"target_saturation": "1", "up_window_s": "30", "down_window_s": 1200.0, "junk": 1}))
    assert st["entries"][0]["autoscale"] == {
        "target_saturation": 1.0, "up_window_s": 30, "down_window_s": 1200}


@pytest.mark.parametrize("bad", [
    {"enabled": True, "entries": [{"model": ["x"], "provider": "llama"}]},
    {"enabled": True, "entries": [{"model": "m", "provider": "llama", "priority": float("inf")}]},
    ["not", "an", "object"], None,
])
def test_malformed_state_is_a_value_error(bad):
    with pytest.raises(ValueError):
        ap.validate_state(bad)


def _patch_registry(monkeypatch):
    """Fake registry store standing in for agents.json, wired the same
    way load_agents()/save_agents() read/write it."""
    store = {"agents": {}, "global": {}}
    monkeypatch.setattr(agent_registry, "load_agents", lambda: store)
    def _save(data):
        store["global"] = data.get("global", {})
        store["agents"] = data.get("agents", {})
    monkeypatch.setattr(agent_registry, "save_agents", _save)
    return store


def test_get_state_default_when_no_autopilot_key(monkeypatch):
    _patch_registry(monkeypatch)
    assert ap.get_state() == {"enabled": False, "protect_unmanaged": False,
                              "entries": [], "hosts": {}, "speed_max_age_days": 30}


def test_get_state_default_mutation_does_not_leak(monkeypatch):
    _patch_registry(monkeypatch)
    first = ap.get_state()
    first["entries"].append({"model": "phantom", "provider": "llama"})
    first["hosts"]["x"] = {"sleep_after_idle_min": 5}
    second = ap.get_state()
    assert second == {"enabled": False, "protect_unmanaged": False,
                      "entries": [], "hosts": {}, "speed_max_age_days": 30}


def test_set_state_get_state_roundtrip(monkeypatch):
    store = _patch_registry(monkeypatch)
    st = ap.validate_state({"enabled": True, "entries": [
        {"model": "m1", "provider": "llama"}], "hosts": {}})
    ap.set_state(st)
    assert store["global"]["autopilot"] == st
    assert ap.get_state() == st


@pytest.mark.parametrize("saved, want", [
    ({"target_saturation": "high", "up_window_s": 0, "down_window_s": 600},
     {"target_saturation": 0.75, "up_window_s": 120, "down_window_s": 600}),
    ("junk", {"target_saturation": 0.75, "up_window_s": 120, "down_window_s": 900}),
])
def test_get_state_repairs_saved_autoscale(monkeypatch, saved, want):
    # #1530: a value saved before the check existed reads back usable and saves again.
    store = _patch_registry(monkeypatch)
    store["global"]["autopilot"] = _with_autoscale(saved)
    st = ap.get_state()
    assert st["entries"][0]["autoscale"] == want
    assert ap.validate_state(st)["entries"][0]["autoscale"] == want
    assert store["global"]["autopilot"]["entries"][0]["autoscale"] == saved


@pytest.mark.parametrize("saved, text", [
    ({"down_window_s": 3600}, "down_window_s 3600"), ("junk", "autoscale 'junk'")])
def test_a_repaired_value_is_logged_once(monkeypatch, caplog, saved, text):
    store = _patch_registry(monkeypatch)
    monkeypatch.setattr(ap, "_repairs_logged", set())
    store["global"]["autopilot"] = _with_autoscale(saved)
    with caplog.at_level("WARNING", logger=ap.log.name):
        ap.get_state()
        ap.get_state()
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1 and "m1/llama" in msgs[0] and text in msgs[0]


def test_get_state_skips_saved_junk(monkeypatch):
    store = _patch_registry(monkeypatch)
    store["global"]["autopilot"] = {"enabled": True, "entries": [None, 5, {"model": "m", "provider": "llama"}]}
    assert ap.get_state()["entries"] == [{"model": "m", "provider": "llama"}]
    store["global"]["autopilot"] = ["junk"]
    assert ap.get_state() == ap._default_state()


# ── #500 follow-up: route sync — pins/pools converge to placements ──────

AGENT_A, AGENT_B = "a" * 32, "b" * 32


def _rs_observed(loaded_a=("m1",), loaded_b=()):
    return {"agents": {
        AGENT_A: {"provider_caps": ["llama"], "live": True,
                  "loaded": {"llama": list(loaded_a)}},
        AGENT_B: {"provider_caps": ["llama"], "live": True,
                  "loaded": {"llama": list(loaded_b)}}}}


def _rs_desired(max_replicas=1, enabled=True):
    return {"enabled": enabled, "entries": [
        {"model": "m1", "provider": "llama", "placement": AGENT_A,
         "failover": "semi", "priority": 1, "min_replicas": 1,
         "max_replicas": max_replicas}], "hosts": {}}


def test_route_sync_pins_placed_single_replica():
    writes = ap.route_sync_writes(_rs_desired(), _rs_observed(), {})
    assert writes == [("pin", "llama", "m1", AGENT_A)]


def test_route_sync_noop_when_pin_matches():
    glob = {"llama_model_pins": {"m1": AGENT_A}}
    assert ap.route_sync_writes(_rs_desired(), _rs_observed(), glob) == []


def test_route_sync_keeps_current_pin_when_still_placed():
    # m1 on both agents; existing pin to B is kept, not flapped to A.
    glob = {"llama_model_pins": {"m1": AGENT_B}}
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    assert ap.route_sync_writes(_rs_desired(), obs, glob) == []


def test_route_sync_repins_when_pinned_agent_lost_model():
    glob = {"llama_model_pins": {"m1": AGENT_B}}
    writes = ap.route_sync_writes(_rs_desired(), _rs_observed(), glob)
    assert writes == [("pin", "llama", "m1", AGENT_A)]


def test_route_sync_pool_add_for_multi_replica():
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    glob = {"llama_pool": [AGENT_A]}
    writes = ap.route_sync_writes(_rs_desired(max_replicas=2), obs, glob)
    assert writes == [("pool_add", "llama", AGENT_B)]


def test_route_sync_never_pools_or_pins_a_dead_agent():
    # Dead B's stale sample still lists m1 (#711).
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    obs["agents"][AGENT_B]["live"] = False
    assert ap.route_sync_writes(_rs_desired(max_replicas=2), obs,
                                {"llama_pool": [AGENT_A]}) == [
        ("pin", "llama", "m1", AGENT_A)]   # no pool_add for dead B
    glob = {"llama_model_pins": {"m1": AGENT_B}}
    assert ap.route_sync_writes(_rs_desired(), obs, glob) == [
        ("pin", "llama", "m1", AGENT_A)]


def test_route_sync_disabled_writes_nothing():
    assert ap.route_sync_writes(_rs_desired(enabled=False),
                                _rs_observed(), {}) == []


def test_route_sync_unplaced_entry_leaves_pin_alone():
    obs = _rs_observed(loaded_a=(), loaded_b=())
    glob = {"llama_model_pins": {"m1": AGENT_B}}
    assert ap.route_sync_writes(_rs_desired(), obs, glob) == []


def test_route_sync_keeps_executors_fresh_pin_after_failover():
    # Stale samples still show m1 on dead A; the executor just loaded and
    # pinned m1 on B this tick (fresh ledger entry). No revert to A.
    obs = {"agents": {
        AGENT_A: {"provider_caps": ["llama"], "live": False,
                  "loaded": {"llama": ["m1"]}},
        AGENT_B: {"provider_caps": ["llama"], "live": True,
                  "loaded": {"llama": []}}}}
    glob = {"llama_model_pins": {"m1": AGENT_B}}
    ledger = {"placed_at": {"m1/llama": {AGENT_B: 1000.0}}}
    assert ap.route_sync_writes(_rs_desired(), obs, glob, ledger, 1000.0) == []


def test_route_sync_prefers_live_placement_for_new_pin():
    # Unpinned model placed on dead A (stale sample) and live B: pin B.
    obs = {"agents": {
        AGENT_A: {"provider_caps": ["llama"], "live": False,
                  "loaded": {"llama": ["m1"]}},
        AGENT_B: {"provider_caps": ["llama"], "live": True,
                  "loaded": {"llama": ["m1"]}}}}
    writes = ap.route_sync_writes(_rs_desired(), obs, {}, None, None)
    assert writes == [("pin", "llama", "m1", AGENT_B)]


def test_route_sync_multi_replica_single_placed_pins():
    # max>1 but only one replica serving: pin it (visible + deterministic).
    obs = _rs_observed(loaded_a=("m1",), loaded_b=())
    glob = {"llama_pool": [AGENT_A, AGENT_B]}
    writes = ap.route_sync_writes(_rs_desired(max_replicas=2), obs, glob)
    assert writes == [("pin", "llama", "m1", AGENT_A)]


def test_route_sync_multi_replica_two_placed_clears_pin():
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    glob = {"llama_pool": [AGENT_A, AGENT_B],
            "llama_model_pins": {"m1": AGENT_A}}
    writes = ap.route_sync_writes(_rs_desired(max_replicas=2), obs, glob)
    assert writes == [("pin", "llama", "m1", None)]


def test_route_sync_multi_replica_two_placed_no_pin_no_write():
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    glob = {"llama_pool": [AGENT_A, AGENT_B]}
    assert ap.route_sync_writes(_rs_desired(max_replicas=2), obs, glob) == []


# ── #779: protect_unmanaged flag + busy-aware route sync ──────────────

def test_validate_state_carries_protect_unmanaged():
    assert ap.validate_state({"entries": []})["protect_unmanaged"] is False
    assert ap.validate_state({"entries": [], "protect_unmanaged": 1})["protect_unmanaged"] is True
    assert ap._default_state()["protect_unmanaged"] is False


def test_route_sync_skips_pool_add_for_a_busy_host():
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    writes = ap.route_sync_writes(_rs_desired(max_replicas=2), obs, {}, busy={AGENT_B})
    assert writes == [("pool_add", "llama", AGENT_A)]


def test_route_sync_pins_past_a_busy_host_to_the_next_placed_copy():
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    writes = ap.route_sync_writes(_rs_desired(), obs, {}, busy={AGENT_A})
    assert writes == [("pin", "llama", "m1", AGENT_B)]


def test_route_sync_writes_nothing_when_the_only_copy_is_busy():
    writes = ap.route_sync_writes(_rs_desired(), _rs_observed(), {}, busy={AGENT_A})
    assert writes == []


def test_route_sync_keeps_a_current_pin_on_a_busy_host():
    glob = {"llama_model_pins": {"m1": AGENT_A}}
    assert ap.route_sync_writes(_rs_desired(), _rs_observed(), glob, busy={AGENT_A}) == []


def test_route_sync_still_clears_a_pin_for_two_replicas_when_hosts_are_busy():
    glob = {"llama_model_pins": {"m1": AGENT_A}, "llama_pool": [AGENT_A, AGENT_B]}
    obs = _rs_observed(loaded_a=("m1",), loaded_b=("m1",))
    writes = ap.route_sync_writes(_rs_desired(max_replicas=2), obs, glob,
                                  busy={AGENT_A, AGENT_B})
    assert writes == [("pin", "llama", "m1", None)]
