"""#472 pure planner: state in -> actions out. No I/O, no clocks."""
from __future__ import annotations
from dataclasses import dataclass

import providers  # type: ignore[import-not-found]  # sibling

COOLDOWN_S = 120
DWELL_S = 600
# In-flight window: ledger placements this recent count as placed. Must
# exceed the executor's load timeout (autopilot._LOAD_TIMEOUT_S = 200).
PLACEMENT_FRESH_S = 240
VRAM_HEADROOM_MB = 1024
# Live-bench runs older than this rank as advisory (#907).
SPEED_MAX_AGE_DAYS = 30
# Providers whose load displaces the resident model (ProviderSpec.single_resident).
SINGLE_RESIDENT_PROVIDERS = providers.single_resident_names()
# Providers with an agent-side unload route (ProviderSpec.unloadable).
UNLOADABLE_PROVIDERS = providers.unloadable_names()

@dataclass(frozen=True)
class Action:
    kind: str
    provider: str
    model: str
    agent_id: str
    reason: str
    auto: bool
    entry_key: str

def _key(e) -> str:
    return f"{e['model']}/{e['provider']}"

def _reporting(a) -> bool:
    """Live or merely stale (heartbeat lag) agents; down/pending/disabled are not."""
    return bool(a["live"]) or a.get("liveness") == "stale"

def _placements(entry, observed) -> "list[str]":
    """Reporting agents whose last sample shows the model loaded; a down
    agent's frozen sample never counts as a placement."""
    return [aid for aid, a in observed["agents"].items()
            if _reporting(a) and entry["model"] in (a["loaded"].get(entry["provider"]) or [])]

def _fresh_placed(k, ledger, now) -> "list[str]":
    # Ledger placements younger than PLACEMENT_FRESH_S that no observed
    # sample has confirmed yet (model still loading).
    if not ledger or now is None:
        return []
    confirmed = (ledger.get("confirmed") or {}).get(k) or ()
    return [aid for aid, ts in ((ledger.get("placed_at") or {}).get(k) or {}).items()
            if now - ts < PLACEMENT_FRESH_S and aid not in confirmed]

def _with_fresh(placed, k, observed, ledger, now) -> "list[str]":
    """New list: placed plus fresh in-flight ledger placements on reporting agents."""
    out = list(placed)
    for aid in _fresh_placed(k, ledger, now):
        if aid not in out and aid in observed["agents"] and _reporting(observed["agents"][aid]):
            out.append(aid)
    return out

def _effective_placements(entry, k, observed, ledger, now) -> "list[str]":
    return _with_fresh(_placements(entry, observed), k, observed, ledger, now)

def _residents(desired, observed, ledger, now) -> dict:
    """(provider, aid) -> resident model on single-resident hosts, seeded
    from observed loads plus fresh in-flight ledger placements."""
    res: dict = {}
    for aid, a in observed["agents"].items():
        if not _reporting(a):
            continue
        for prov in SINGLE_RESIDENT_PROVIDERS:
            models = a["loaded"].get(prov) or []
            if models:
                res[(prov, aid)] = models[0]
    for e in desired.get("entries") or []:
        if e["provider"] not in SINGLE_RESIDENT_PROVIDERS:
            continue
        for aid in _fresh_placed(_key(e), ledger, now):
            a = observed["agents"].get(aid)
            if a is not None and _reporting(a):
                res.setdefault((e["provider"], aid), e["model"])
    return res

def _speed_rows(e, observed) -> dict:
    return (observed.get("speed") or {}).get(f"{e['provider']}:{e['model']}") or {}

def _speed_tier(row, agent, max_age_s, now) -> str:
    """'measured' for a fresh same-build run, 'advisory' when stale or the
    host's llama.cpp build changed since."""
    ts = row.get("ts")
    if now is not None and isinstance(ts, (int, float)) and now - ts > max_age_s:
        return "advisory"
    ran, cur = row.get("llama_build") or "", (agent or {}).get("llama_build") or ""
    if ran and cur and ran != cur:
        return "advisory"
    return "measured"

def _speed_key(e, aid, observed, desired, now):
    """(tier, objective...) sort key; unmeasured hosts share the last tier."""
    row = _speed_rows(e, observed).get(aid)
    if not row:
        return (2, 0.0, 0.0)
    max_age_s = (desired.get("speed_max_age_days") or SPEED_MAX_AGE_DAYS) * 86400.0
    tier = 0 if _speed_tier(row, observed["agents"].get(aid), max_age_s, now) == "measured" else 1
    tps = -(row.get("gen_tps") or 0.0)
    wh = row.get("wh_per_ktok")
    wh = float(wh) if isinstance(wh, (int, float)) else float("inf")
    return (tier, wh, tps) if e.get("rank_by") == "energy" else (tier, tps, wh)

def _ranked_candidates(e, candidates, observed, desired, now) -> "list[str]":
    """Auto-placement order: fresh measured hosts by objective, then advisory,
    then unmeasured in the given order. Pins and rank_by=capacity pass through."""
    if e["placement"] != "auto" or e.get("rank_by", "speed") == "capacity" \
            or not _speed_rows(e, observed):
        return list(candidates)
    return sorted(candidates, key=lambda aid: _speed_key(e, aid, observed, desired, now))

def _candidates(e, observed, desired, now) -> "list[str]":
    cands = [e["placement"]] if e["placement"] != "auto" else list(observed["agents"].keys())
    return _ranked_candidates(e, cands, observed, desired, now)

def _max_age_s(desired) -> float:
    return (desired.get("speed_max_age_days") or SPEED_MAX_AGE_DAYS) * 86400.0

def _speed_note(e, aid, observed, desired, now) -> str:
    """" · measured 65.0 t/s" / " · advisory 65.0 t/s" for a load reason."""
    row = _speed_rows(e, observed).get(aid)
    if not row or not isinstance(row.get("gen_tps"), (int, float)):
        return ""
    tier = _speed_tier(row, observed["agents"].get(aid), _max_age_s(desired), now)
    return f" · {tier} {row['gen_tps']:.1f} t/s"

def _speed_pick(e, placed, candidates, free, free_ram, observed, residents, managed, desired, now):
    """Host the ranking lands on: the best-ranked placed copy, else the first
    live capable candidate that fits without committing budget. None if none fits."""
    if placed:
        return sorted(placed, key=lambda a: _speed_key(e, a, observed, desired, now))[0]
    for aid in _live_capable(e, candidates, observed):
        if _resident_conflict(e, aid, residents, managed):
            continue
        if _fit_and_size(e, aid, free, free_ram, observed, residents, managed)[0]:
            return aid
    return None

def _speed_status(e, pick, observed, desired, now) -> dict:
    """{basis, pick, speed} for entry_status: the pick's tier and the ranked table."""
    rows = _speed_rows(e, observed)
    max_age_s = _max_age_s(desired)
    table = []
    for aid in sorted(rows, key=lambda a: _speed_key(e, a, observed, desired, now)):
        row = rows[aid]
        ts = row.get("ts")
        table.append({"agent_id": aid, "hostname": row.get("hostname") or aid[:8],
                      "gen_tps": row.get("gen_tps"), "latency_s": row.get("latency_s"),
                      "wh_per_ktok": row.get("wh_per_ktok"), "run_id": row.get("run_id"),
                      "llama_build": row.get("llama_build") or "",
                      "age_s": (now - ts) if (now is not None and isinstance(ts, (int, float))) else None,
                      "tier": _speed_tier(row, observed["agents"].get(aid), max_age_s, now)})
    if e["placement"] != "auto" or pick is None:
        basis = None
    elif e.get("rank_by", "speed") == "capacity" or pick not in rows:
        basis = "capacity"
    else:
        basis = _speed_tier(rows[pick], observed["agents"].get(pick), max_age_s, now)
    return {"basis": basis, "pick": pick, "speed": table}

def _model_size_mb(observed, provider, model) -> "int | None":
    return observed.get("model_sizes_mb", {}).get(f"{provider}:{model}")

def _displaced_by(e, aid, residents, managed) -> "str | None":
    """The unmanaged same-provider resident e would displace on aid, else None."""
    if e["provider"] not in SINGLE_RESIDENT_PROVIDERS:
        return None
    cur = residents.get((e["provider"], aid))
    if cur is None or cur == e["model"] or (e["provider"], cur) in managed:
        return None
    return cur

def _displace_credit(e, aid, residents, managed, observed) -> int:
    """MB e's budget on aid gains by displacing the unmanaged resident: the
    resident's known size, clamped to the host's used VRAM on the VRAM budget."""
    cur = _displaced_by(e, aid, residents, managed)
    if cur is None:
        return 0
    ram = _uses_ram_budget(e, observed, aid)
    if ram != _uses_ram_budget({"provider": e["provider"], "model": cur}, observed, aid):
        return 0        # resident lives on the other budget
    size = _model_size_mb(observed, e["provider"], cur)
    if ram:
        return size or 0
    a = observed["agents"][aid]
    used = max(a["vram_total_mb"] - a["vram_free_mb"], 0)
    return min(size, used) if size is not None else used

def _resident_conflict(e, aid, residents, managed) -> bool:
    """True when placing e on aid would displace another managed model
    on a single-resident host."""
    if e["provider"] not in SINGLE_RESIDENT_PROVIDERS:
        return False
    cur = residents.get((e["provider"], aid))
    return (cur is not None and cur != e["model"]
            and (e["provider"], cur) in managed)

def _uses_ram_budget(entry, observed, aid=None) -> bool:
    # RAM budget for llama's CPU-served models (gpu_layers==0) and for any
    # candidate reporting no GPU at all (vram_total_mb==0 — unified memory).
    if aid is not None:
        a = observed["agents"].get(aid)
        if a and not a.get("vram_total_mb"):
            return True
    if entry["provider"] != "llama":
        return False
    gl = observed.get("model_gpu_layers", {}).get(
        f"{entry['provider']}:{entry['model']}")
    return gl == 0

def _unanswered(a, provider) -> bool:
    """True when a llama host's last sample is stale or unknown (#967); other providers and
    legacy agents without `answered` pass (an unreadable LM Studio ps is an older agent, not a dead server)."""
    answered = a.get("answered")
    return provider == "llama" and isinstance(answered, dict) and answered.get(provider) is False

def _fits(entry, aid, observed, size) -> bool:
    """Capability, heartbeat, a fresh answered sample and known size; the budget check lives in _fit_and_size."""
    a = observed["agents"][aid]
    # live is the agent heartbeat, not the llama server's cached sleep state.
    return (entry["provider"] in a["provider_caps"] and bool(a["live"])
            and not _unanswered(a, entry["provider"]) and size is not None)

def _dwell_blocks(k, placed_at, observed, now) -> bool:
    # Recent placement on a now-dead agent is a liveness blip, not a failure.
    for aid, ts in (placed_at.get(k) or {}).items():
        a = observed["agents"].get(aid)
        if (a is None or not a["live"]) and now - ts < DWELL_S:
            return True
    return False

def _has_dead_candidate(entry, candidates, observed) -> bool:
    # A dead, capable candidate means any placement here is a failover.
    for aid in candidates:
        a = observed["agents"].get(aid)
        if a and entry["provider"] in a["provider_caps"] and not a["live"]:
            return True
    return False

def _may_auto(entry, desired, provider) -> bool:
    if not desired.get("enabled"):
        return False
    if provider == "vllm":
        return False            # vLLM never auto (spec)
    return entry["failover"] == "auto"

def evaluate_autoscale(entry, placements, sat_history, now: float) -> str:
    cfg = entry.get("autoscale")
    if not cfg or not sat_history:
        return "hold"
    target = cfg["target_saturation"]
    up_w, down_w = cfg["up_window_s"], cfg["down_window_s"]
    def window(w):
        pts = [s for t, s in sat_history if t >= now - w]
        return pts
    up_pts = window(up_w)
    if (up_pts and all(s > target for s in up_pts)
            and sat_history[0][0] <= now - up_w
            and len(placements) < entry["max_replicas"]):
        return "up"
    down_pts = window(down_w)
    if (down_pts and all(s < target * 0.5 for s in down_pts)
            and sat_history[0][0] <= now - down_w
            and len(placements) > entry["min_replicas"]):
        return "down"
    return "hold"

def _fit_and_size(e, aid, free, free_ram, observed, residents, managed):
    """(fit, size, credit): budget fit for e on aid, where credit is the MB an
    unmanaged same-provider resident gives back when displaced."""
    size = _model_size_mb(observed, e["provider"], e["model"])
    budget = free_ram if _uses_ram_budget(e, observed, aid) else free
    credit = _displace_credit(e, aid, residents, managed, observed)
    fit = _fits(e, aid, observed, size) and \
          budget.get(aid, 0) + credit >= (size or 0) + VRAM_HEADROOM_MB
    return fit, size, credit

def _init_pass(desired, observed, ledger, now):
    """Per-pass budgets, priority-ordered entries, residents and managed set
    shared by plan() and entry_status()."""
    free = {aid: a["vram_free_mb"] for aid, a in observed["agents"].items()}
    free_ram = {aid: a.get("ram_free_mb", 0) for aid, a in observed["agents"].items()}
    entries = sorted(desired.get("entries") or [], key=lambda e: e["priority"])
    residents = _residents(desired, observed, ledger, now)
    managed = {(e["provider"], e["model"]) for e in entries}
    if desired.get("protect_unmanaged"):
        # Every resident counts as managed: nothing gets displaced (#779).
        managed |= {(prov, model) for (prov, _aid), model in residents.items()}
    return free, free_ram, entries, residents, managed

def _commit_budget(e, aid, size, free, free_ram, residents, observed) -> None:
    """Charge e's placement on aid to its budget (a displacement's leftover is
    never handed to later entries this pass) and take over the resident slot."""
    budget = free_ram if _uses_ram_budget(e, observed, aid) else free
    budget[aid] = budget.get(aid, 0) - (size or 0)
    if e["provider"] in SINGLE_RESIDENT_PROVIDERS:
        residents[(e["provider"], aid)] = e["model"]

def _scale_down_target(e, observed_placed, observed, pak, unload_backoff, touched,
                       last_action_ts, now) -> "str | None":
    """First eligible copy in LRU order by placed_at: never the pinned host, and
    the routed copy only when it is the sole other copy. None when nothing is eligible."""
    others = [aid for aid in observed_placed if aid != e["placement"]]
    routed = ((observed.get("route_pins") or {}).get(e["provider"]) or {}).get(e["model"])
    if routed in others and len(others) > 1:
        others.remove(routed)
    for aid in sorted(others, key=lambda x: pak.get(x, 0.0)):
        if (observed["agents"][aid]["live"] and aid not in touched
                and now >= unload_backoff.get(aid, 0)
                and now - last_action_ts.get(aid, 0) >= COOLDOWN_S):
            return aid
    return None

def _live_capable(entry, candidates, observed) -> "list[str]":
    out = []
    for aid in candidates:
        a = observed["agents"].get(aid)
        if a and entry["provider"] in a["provider_caps"] and a["live"]:
            out.append(aid)
    return out

def _held_placements(entry, observed) -> "list[str]":
    """Held hosts that had entry's model loaded when the hold began; they count as placed."""
    return [aid for aid, h in (observed.get("held") or {}).items()
            if entry["model"] in ((h.get("loaded") or {}).get(entry["provider"]) or [])]

def _held_capable(entry, observed) -> "list[str]":
    """Reasons of the held hosts that could take entry (its pinned host only, when pinned)."""
    return [h.get("reason") or "" for aid, h in (observed.get("held") or {}).items()
            if entry["provider"] in (h.get("caps") or ())
            and entry["placement"] in ("auto", aid)]

def entry_status(desired: dict, observed: dict,
                 ledger: "dict | None" = None,
                 now: "float | None" = None) -> dict:
    """Per-entry {placed, want, blocked, basis, pick, speed}; shares plan()'s priority
    order + intra-pass RAM/VRAM budgets (via _fit_and_size) so the two can't disagree."""
    out: "dict[str, dict]" = {}
    free, free_ram, entries, residents, managed = _init_pass(desired, observed, ledger, now)
    for e in entries:
        k = _key(e)
        placed = _effective_placements(e, k, observed, ledger, now)
        held_n = len(_held_placements(e, observed))
        want = e["min_replicas"]
        need = want - len(placed) - held_n
        blocked = None
        candidates = [aid for aid in _candidates(e, observed, desired, now) if aid not in placed]
        speed_st = _speed_status(e, _speed_pick(e, placed, candidates, free, free_ram, observed,
                                                residents, managed, desired, now), observed, desired, now)
        if need > 0:
            live_capable = _live_capable(e, candidates, observed)
            held = _held_capable(e, observed)
            if not live_capable and held:
                blocked = (f"{len(held)} capable host(s) on hold"
                           + (f": {held[0]}" if held[0] else ""))
            elif not live_capable:
                blocked = "no live agent supports this provider"
            else:
                size = _model_size_mb(observed, e["provider"], e["model"])
                if size is None and not placed:
                    blocked = "model size unknown (set entry size MB)"
                else:
                    placeable = 0
                    resident_blocked = 0
                    unanswered = 0
                    avail: "dict[str, int]" = {}   # budget + credit per candidate
                    for aid in live_capable:
                        if placeable >= need:
                            break
                        if _unanswered(observed["agents"][aid], e["provider"]):
                            unanswered += 1
                            continue
                        if _resident_conflict(e, aid, residents, managed):
                            resident_blocked += 1
                            continue
                        fit, sz, credit = _fit_and_size(e, aid, free, free_ram, observed,
                                                        residents, managed)
                        avail[aid] = (free_ram if _uses_ram_budget(e, observed, aid)
                                      else free).get(aid, 0) + credit
                        if fit:
                            _commit_budget(e, aid, sz, free, free_ram,
                                           residents, observed)
                            placeable += 1
                    if placeable < need:
                        if size is None:
                            blocked = "model size unknown (set entry size MB)"
                        elif placeable == 0 and unanswered and not resident_blocked and not avail:
                            blocked = (f"waiting for a fresh {e['provider']} sample from "
                                       f"{unanswered} capable host(s)")
                        elif placeable == 0 and resident_blocked:
                            blocked = (f"capable hosts already serve another "
                                       f"managed {e['provider']} model")
                            if desired.get("protect_unmanaged"):
                                blocked = (f"capable hosts serve a {e['provider']} "
                                           f"model Autopilot does not manage "
                                           f"(protect other models is on)")
                        else:
                            best = max(avail.values(), default=0)
                            blocked = (
                                f"insufficient free VRAM/RAM (need "
                                f"{size + VRAM_HEADROOM_MB} MB incl. "
                                f"{VRAM_HEADROOM_MB} MB headroom; best candidate has "
                                f"{best} MB free)")
        out[k] = {"placed": len(placed) + held_n, "held": held_n, "want": want, "blocked": blocked,
                  **speed_st}
    return out

def plan(desired: dict, observed: dict, ledger: dict, now: float) -> "list[Action]":
    actions: "list[Action]" = []
    last_action_ts = ledger.get("last_action_ts") or {}
    placed_at = ledger.get("placed_at") or {}
    in_flight = ledger.get("in_flight_migrations") or 0
    migrations_this_pass = 0             # failover loads queued so far in this pass
    touched: "set[str]" = set()          # agents with an action this pass
    free, free_ram, entries, residents, managed = _init_pass(desired, observed, ledger, now)
    observed_by_k: "dict[str, list[str]]" = {}    # observed placements, per entry
    for e in entries:
        k = _key(e)
        if now < (ledger.get("backoff_until") or {}).get(k, 0):
            continue
        observed_by_k[k] = _placements(e, observed)
        placed = _with_fresh(observed_by_k[k], k, observed, ledger, now)
        want = max(0, e["min_replicas"] - len(_held_placements(e, observed)))
        if len(placed) >= want:
            continue
        candidates = _candidates(e, observed, desired, now)
        if _dwell_blocks(k, placed_at, observed, now):
            continue
        is_failover = _has_dead_candidate(e, candidates, observed)
        for aid in candidates:
            if len(placed) >= want:
                break
            if aid in placed or aid not in observed["agents"]:
                continue
            if now - last_action_ts.get(aid, 0) < COOLDOWN_S:
                continue
            # Global cap: at most one failover-class load queued per pass.
            if is_failover and in_flight + migrations_this_pass >= 1:
                continue
            if _resident_conflict(e, aid, residents, managed):
                continue
            a = observed["agents"][aid]
            fit, size, credit = _fit_and_size(e, aid, free, free_ram, observed,
                                              residents, managed)
            if not fit:
                continue
            displaced = _displaced_by(e, aid, residents, managed)
            _commit_budget(e, aid, size, free, free_ram, residents, observed)
            placed.append(aid)
            auto = _may_auto(e, desired, e["provider"])
            reason = (f"failover: {k} recovering onto {aid}" if is_failover
                      else f"{k}: {len(placed)}/{want} replicas placed")
            reason += _speed_note(e, aid, observed, desired, now)
            if displaced:
                reason += f" (displacing {displaced})"
            if e["provider"] == "llama" and a["server_state"] == "sleeping":
                actions.append(Action(
                    kind="wake", provider=e["provider"], model=e["model"],
                    agent_id=aid, reason=f"{k}: waking {aid} for placement",
                    auto=auto, entry_key=k))
            actions.append(Action(
                kind="load", provider=e["provider"], model=e["model"],
                agent_id=aid, reason=reason, auto=auto, entry_key=k))
            touched.add(aid)
            if is_failover:
                migrations_this_pass += 1
    # Scale pass: above max_replicas is an unconditional down; otherwise autoscale.
    for e in entries:
        k = _key(e)
        if now < (ledger.get("backoff_until") or {}).get(k, 0):
            continue
        observed_placed = observed_by_k[k]
        placed = _with_fresh(observed_placed, k, observed, ledger, now)
        surplus = len(placed) > e["max_replicas"]
        if surplus:
            decision = "down"
        elif e["max_replicas"] <= e["min_replicas"] or len(placed) < e["min_replicas"]:
            continue
        else:
            hist = (observed.get("sat_history") or {}).get(k, [])
            decision = evaluate_autoscale(e, placed, hist, now)
            if decision == "hold":
                continue
        # Down only once every copy is observed and live (nothing in flight, nothing stale).
        if decision == "down" and (
                len(observed_placed) != len(placed)
                or not all(observed["agents"][aid]["live"] for aid in placed)):
            continue
        auto = _may_auto(e, desired, e["provider"])
        if decision == "up":
            for aid in _candidates(e, observed, desired, now):
                if aid in placed or aid not in observed["agents"] or aid in touched:
                    continue
                if now - last_action_ts.get(aid, 0) < COOLDOWN_S:
                    continue
                if _resident_conflict(e, aid, residents, managed):
                    continue
                a = observed["agents"][aid]
                fit, size, credit = _fit_and_size(e, aid, free, free_ram, observed,
                                                  residents, managed)
                if not fit:
                    continue
                _commit_budget(e, aid, size, free, free_ram, residents, observed)
                if e["provider"] == "llama" and a["server_state"] == "sleeping":
                    actions.append(Action(
                        kind="wake", provider=e["provider"], model=e["model"],
                        agent_id=aid, reason=f"{k}: waking {aid} for scale-up",
                        auto=auto, entry_key=k))
                actions.append(Action(
                    kind="scale_up", provider=e["provider"], model=e["model"],
                    agent_id=aid, reason=f"{k}: autoscale up -> {aid}",
                    auto=auto, entry_key=k))
                touched.add(aid)
                break
        else:                                 # decision == "down"
            if e["provider"] not in UNLOADABLE_PROVIDERS:
                continue
            aid = _scale_down_target(e, observed_placed, observed, placed_at.get(k) or {},
                                     (ledger.get("unload_backoff") or {}).get(k) or {},
                                     touched, last_action_ts, now)
            if aid is None:
                continue
            if surplus:
                reason = (f"{k}: surplus replica ({len(placed)}/{e['max_replicas']}) "
                          f"reclaimed from {aid}")
            else:
                reason = f"{k}: autoscale down -> {aid}"
            actions.append(Action(
                kind="scale_down", provider=e["provider"], model=e["model"],
                agent_id=aid, reason=reason, auto=auto, entry_key=k))
            touched.add(aid)
    return actions
