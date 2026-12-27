// Tools tab controller (#769/#770): launcher (card/list/compact), run ledger,
// module shells. Rendering lives in js/lib/toolcards.js (window.TC).
(function () {
  let _toolsInited = false;
  let _toolsAgents = {};   // agent_id -> hostname
  let _toolsRc = [];       // recent report cards, newest first
  let _toolsRuns = [];     // cross-tool run ledger rows, newest first
  let _toolsRunTotals = {}; // tool -> stored-row count (beyond the fetched page)
  let _toolsRunLatest = {}; // tool -> newest stored run (beyond the fetched page)
  let _toolsDefaultLlama = null;
  let _toolsFetchedAt = 0;
  let _ledgerSort = { key: 'ts', dir: 'desc' };
  let _ledgerTool = 'all';
  let _ledgerPage = 0;
  let _ledgerPicks = [];   // run keys picked for the ledger diff (#892), at most two
  let _toolsActivity = { reportcard: false, benchmark: false, autotune: false };
  let _toolsLocalWas = { rc: false, bench: false, at: false };
  const _LEDGER_CAP = 100, _LEDGER_PAGE = 15;
  // Shared run gate (#888): who is busy where, and one pending run per tool.
  const _TOOL_LABEL = { reportcard: 'Report Card', benchmark: 'Benchmark',
                        autotune: 'Autotune', quality: 'Quality guard', tower_eval: 'Tower eval' };
  let _toolsActivityAgents = {};   // agent_id -> tools running on it
  let _toolsUnqueueable = new Set(); // busy agents whose tools/state cannot be read (never queued against)
  let _toolsDefaultAgent = {};     // provider -> primary agent id
  let _toolsByProvider = {};       // provider -> [{agent_id, hostname, is_default}] (#916 target picker)
  let _toolsTarget = { provider: 'llama', agent: null };   // host the Benchmark/Autotune modules drive (#916)
  let _toolsQueue = {};            // agent_id -> live tool_run rows from the snapshot (#897)
  let _toolsQueueHolds = 0;        // slots holding a job; drives the fast poll
  let _toolsQueueTimer = null;
  let _toolsAgentsLoad = null;
  let _toolsAgentsReady = false;
  let _toolsGateKey = '';
  const _toolsGateSubs = new Set();
  const _toolsPollSubs = new Set();   // run after every successful activity poll
  const _toolsHeldIds = new Set();    // job ids some slot holds, so no two slots adopt one row
  const _TOOLS_HOLD_ABSENT_MAX = 5;

  function _tEl(id) { return document.getElementById(id); }
  function _tLayout() { return (typeof layout === 'object' && layout) ? layout : null; }

  function _tProv(p) {
    return (((typeof RC !== 'undefined' && RC.PROVIDER_LABEL) || {})[p]) || p || '';
  }

  // Streams this browser owns; instant, but private to this session.
  function _toolsRunningLocal() {
    const rc = typeof _rcEventSrc !== 'undefined' && _rcEventSrc;
    const bench = (typeof _benchEventSrc !== 'undefined' && _benchEventSrc) || (window.BL && BL.running());
    const at = (window.AT && AT.running());
    const qg = window.QG && QG.running();
    return { rc: !!rc, bench: !!bench, at: !!at, qg: !!qg };
  }

  // Local streams OR the fleet-wide snapshot, so every dashboard shows the
  // same run indicators (#775). Autotune and the Quality guard share one
  // agent lock but each tile reports only its own run (#921).
  function _toolsRunning() {
    const l = _toolsRunningLocal();
    const rc = l.rc || !!_toolsActivity.reportcard;
    const bench = l.bench || !!_toolsActivity.benchmark;
    const at = l.at || !!_toolsActivity.autotune;
    const qg = l.qg || !!_toolsActivity.quality;
    return { rc, bench, at, qg, any: !!(rc || bench || at || qg), local: l };
  }

  // Fleet-wide run state from GET /api/tools/activity; polled from boot.js.
  function toolsPollActivity() {
    const f = typeof _fetchT === 'function' ? _fetchT : (u => fetch(u));
    return f('/api/tools/activity')
      .then(r => (r.ok ? r.json() : Promise.reject(new Error('http ' + r.status))))
      .then(d => {
        _toolsActivity = {
          reportcard: !!d.reportcard, benchmark: !!d.benchmark,
          autotune: !!d.autotune, quality: !!d.quality,
        };
        _toolsActivityAgents = (d.agents && typeof d.agents === 'object') ? d.agents : {};
        _toolsUnqueueable = new Set(Array.isArray(d.unqueueable) ? d.unqueueable : []);
        _toolsQueue = (d.queue && typeof d.queue === 'object') ? d.queue : {};
        toolsSyncRunDot();
        [..._toolsPollSubs].forEach(fn => { try { fn(); } catch (_) {} });
      })
      .catch(() => {});
  }

  function _tHost(agentId) { return _toolsAgents[agentId] || agentId || ''; }

  // ── shared run gate (#888) ──────────────────────────────────────────────
  function _toolsApplyAgents(byProvider) {
    _toolsAgents = {};
    _toolsDefaultAgent = {};
    _toolsAgentsReady = true;
    _toolsByProvider = byProvider || {};
    Object.entries(byProvider || {}).forEach(([prov, list]) =>
      (list || []).forEach(a => {
        _toolsAgents[a.agent_id] = a.hostname;
        if (a.is_default) _toolsDefaultAgent[prov] = a.agent_id;
      }));
    if (_toolsDefaultAgent.llama) _toolsDefaultLlama = _toolsDefaultAgent.llama;
    toolsRenderTargetPickers();
  }

  // ── tool target (#916): the provider + host the Benchmark and Autotune modules drive ──
  function toolsTarget() { return { provider: _toolsTarget.provider, agent: _toolsTarget.agent }; }
  // Query string for the tool routes: empty for the default llama host, so llama-only
  // dashboards keep their URLs byte-identical.
  function toolsTargetQs(sep) {
    const t = _toolsTarget;
    if (t.provider === 'llama' && !t.agent) return '';
    const parts = ['provider=' + encodeURIComponent(t.provider)];
    if (t.agent) parts.push('agent=' + encodeURIComponent(t.agent));
    return (sep == null ? '?' : sep) + parts.join('&');
  }
  function toolsUrl(path) { return path + toolsTargetQs(path.indexOf('?') >= 0 ? '&' : '?'); }
  // Providers whose runs target one picked host; llama always drives its default host.
  const _TOOLS_HOST_PROVIDERS = ['lms', 'vllm'];
  const _TOOLS_AUTOTUNE_PROVIDERS = ['lms', 'vllm'];
  const _TOOLS_PROVIDER_LABEL = { llama: 'llama.cpp', lms: 'LM Studio', vllm: 'vLLM' };
  function toolsSetTarget(provider, agent) {
    const p = _TOOLS_HOST_PROVIDERS.includes(provider) ? provider : 'llama';
    _toolsTarget = { provider: p, agent: p === 'llama' ? null : (agent || _toolsDefaultAgent[p] || null) };
    document.querySelectorAll('select.tools-target').forEach(sel => { sel.value = _toolsTargetKey(); });
  }
  function toolsDefaultAgentFor(provider) { return _toolsDefaultAgent[provider] || null; }
  function _toolsTargetKey() { return _toolsTarget.provider + '|' + (_toolsTarget.agent || ''); }
  // One picker per module head; hidden until an LM Studio or vLLM host is approved, since
  // llama runs always target the default llama host. Both pickers list every approved LM Studio and vLLM host.
  function toolsRenderTargetPickers() {
    const llama = (_toolsByProvider.llama || []).find(a => a.is_default) || (_toolsByProvider.llama || [])[0];
    const rowsFor = provs => {
      const rows = [];
      if (llama) rows.push({ key: 'llama|', label: 'llama.cpp · ' + (llama.hostname || '') });
      provs.forEach(p => (_toolsByProvider[p] || []).forEach(a =>
        rows.push({ key: p + '|' + a.agent_id, label: _TOOLS_PROVIDER_LABEL[p] + ' · ' + (a.hostname || a.agent_id.slice(0, 8)) })));
      return rows;
    };
    document.querySelectorAll('select.tools-target').forEach(sel => {
      const rows = rowsFor(sel.id === 'toolsTargetAt' ? _TOOLS_AUTOTUNE_PROVIDERS : _TOOLS_HOST_PROVIDERS);
      sel.style.display = rows.some(r => r.key !== 'llama|') ? '' : 'none';
      const cur = _toolsTargetKey();
      sel.innerHTML = rows.map(r => `<option value="${TC.esc(r.key)}">${TC.esc(r.label)}</option>`).join('');
      sel.value = rows.some(r => r.key === cur) ? cur : (rows[0] ? rows[0].key : '');
      if (!sel._tt) {
        sel._tt = 1;
        sel.addEventListener('change', () => {
          const [p, a] = sel.value.split('|');
          toolsSetTarget(p, a || null);
          _toolsRetarget();
        });
      }
    });
    if (_TOOLS_HOST_PROVIDERS.includes(_toolsTarget.provider) && !_toolsTarget.agent) toolsSetTarget(_toolsTarget.provider, null);
    if (_toolsOpenId === 'autotune') _toolsAutotuneTargetFix();
  }
  // Reset a target Autotune cannot drive to llama, unless a live run holds it.
  function _toolsAutotuneTargetFix() {
    const run = _toolsRunningLocal();
    if (run.bench || run.at || run.qg) return;
    if (_toolsTarget.provider !== 'llama' && !_TOOLS_AUTOTUNE_PROVIDERS.includes(_toolsTarget.provider)) toolsSetTarget('llama', null);
  }
  // Re-open the module that is showing so it reads the newly picked host; a live run keeps its target.
  function _toolsRetarget() {
    if (_toolsOpenId === 'benchmark' && window.BL && !BL.running()) BL.onOpen(undefined, { retarget: true });
    if (_toolsOpenId === 'autotune' && window.AT && !AT.running()) AT.onOpen(undefined, { retarget: true });
    _toolsGateNotify();
  }

  // A deep link opens a module before the launcher's own fetch runs.
  // A failed fetch keeps the gate closed and retries; it never reads as idle.
  function _toolsEnsureAgents() {
    if (_toolsAgentsLoad || Object.keys(_toolsDefaultAgent).length) return;
    const f = typeof _fetchT === 'function' ? _fetchT : (u => fetch(u));
    _toolsAgentsLoad = f('/api/agents/list-by-provider')
      .then(r => (r.ok ? r.json() : null))
      .catch(() => null)
      .then(d => {
        if (d) { _toolsApplyAgents(d); toolsSyncRunDot(); return; }
        console.warn('tools gate: agent list failed to load; retrying in 5 s');
        _toolsAgentsLoad = null;
        setTimeout(_toolsEnsureAgents, 5000);
      });
  }

  // Local streams mapped to the agent they drive, so the gate answers instantly.
  function _toolsLocalAgents() {
    const out = {};
    const add = (id, tool) => { if (id) (out[id] = out[id] || []).push(tool); };
    const l = _toolsRunningLocal();
    const rcTarget = typeof _rcRunTarget !== 'undefined' && _rcRunTarget;
    // The Benchmark/Autotune modules drive the picked target host (#916).
    const tgt = _toolsTarget.agent || _toolsDefaultAgent[_toolsTarget.provider] || _toolsDefaultAgent.llama;
    if (l.rc) add((rcTarget && rcTarget.agent) || _toolsDefaultAgent.llama, 'reportcard');
    if (l.bench) add((window.BL && BL.running()) ? tgt : _toolsDefaultAgent.llama, 'benchmark');
    if (l.at) add((window.AT && AT.running()) ? tgt : _toolsDefaultAgent.llama, 'autotune');
    if (l.qg) add(_toolsDefaultAgent.llama, 'quality');
    return out;
  }

  // Which tool holds one provider/agent right now; null when it is free.
  // Fails closed until the agent list resolves — an unknown host is not idle.
  function toolsGateBusy(provider, agentId) {
    _toolsEnsureAgents();
    const id = agentId || _toolsDefaultAgent[provider || 'llama'] || null;
    if (!id) {
      return _toolsAgentsReady ? null
        : { tool: 'unknown', label: 'the agent list to load', agent_id: null,
            host: '', unresolved: true };
    }
    const tools = [...new Set([...(_toolsLocalAgents()[id] || []),
                               ...(_toolsActivityAgents[id] || [])])];
    if (!tools.length) return null;
    return { tool: tools[0], label: _TOOL_LABEL[tools[0]] || tools[0],
             agent_id: id, host: _tHost(id), queueable: !_toolsUnqueueable.has(id) };
  }

  function toolsGateOn(fn) { if (typeof fn === 'function') _toolsGateSubs.add(fn); }

  // Queued rows of one tool across every host, for the tile badge.
  function toolsQueuedCount(tool) {
    let n = 0;
    Object.keys(_toolsQueue).forEach(id => {
      (_toolsQueue[id] || []).forEach(r => { if (r.tool === tool && r.status === 'queued') n++; });
    });
    return n;
  }

  // Polls every 3 s while any slot holds a job, 10 s otherwise (boot.js owns the slow timer).
  function _toolsQueueFast(on) {
    _toolsQueueHolds = Math.max(0, _toolsQueueHolds + (on ? 1 : -1));
    if (_toolsQueueHolds > 0 && !_toolsQueueTimer) _toolsQueueTimer = setInterval(toolsPollActivity, 3000);
    if (_toolsQueueHolds === 0 && _toolsQueueTimer) { clearInterval(_toolsQueueTimer); _toolsQueueTimer = null; }
  }

  // The sentence a module shows under its Run button; noun is "run" or "check".
  function toolsQueueText(st, noun) {
    const n = noun || 'run';
    if (st.queued) {
      if (st.ahead > 0) return `${st.ahead} run${st.ahead === 1 ? '' : 's'} queued ahead of you — this ${n} starts on its own when they finish.`;
      return `Queued behind ${st.waitFor} — this ${n} starts on its own when that finishes.`;
    }
    const b = st.busy;
    const others = st.others > 0 ? ` ${st.others} run${st.others === 1 ? '' : 's'} queued on this host.` : '';
    if (b) return `${b.label} is running on ${b.host}.${others || ` New ${n}s queue behind it.`}`;
    return others.trim();
  }

  function _toolsGateNotify() {
    const key = JSON.stringify([_toolsActivityAgents, _toolsLocalAgents(), [..._toolsUnqueueable],
                                _toolsDefaultAgent, _toolsAgentsReady, _toolsQueue]);
    if (key === _toolsGateKey) return;
    _toolsGateKey = key;
    [..._toolsGateSubs].forEach(fn => { try { fn(); } catch (_) {} });
  }

  // One slot per tool: follows the tool_run job this tab holds (or the current user's
  // queued row on the target host) and fires attach when it starts running (#897).
  // opts.started(row) may defer attach until the running row carries what the module needs (#1136).
  function toolsQueueSlot(toolId, opts) {
    const tool = String(toolId).split(':')[0];
    let held = null, heldAgent = null, info = null, seenRow = false, absent = 0;
    const pick = () => ({ provider: opts.provider ? opts.provider() : 'llama',
                          agent: opts.agent ? opts.agent() : null });
    const liveAgent = () => { const t = pick(); return t.agent || _toolsDefaultAgent[t.provider] || null; };
    const agentId = () => (held && heldAgent) || liveAgent();
    const rows = () => _toolsQueue[agentId()] || [];
    const queuedRows = () => rows().filter(r => r.status === 'queued');
    const rowOf = (id) => rows().find(r => r.job_id === id) || null;
    const take = (id, agent, meta, seen) => {
      held = id; heldAgent = agent; info = meta || null; seenRow = seen; absent = 0;
      _toolsHeldIds.add(id);
      _toolsQueueFast(true);
    };
    const release = () => {
      if (!held) return;
      _toolsHeldIds.delete(held);
      held = null; heldAgent = null; info = null; seenRow = false; absent = 0;
      _toolsQueueFast(false);
    };
    const adopt = () => {
      if (held) return;
      const prov = pick().provider;
      const m = queuedRows().find(r => r.tool === tool && r.provider === prov && r.mine === true
                                  && !_toolsHeldIds.has(r.job_id) && (!opts.match || opts.match(r)));
      if (m) take(m.job_id, liveAgent(), null, true);
    };
    const state = () => {
      adopt();
      const t = pick();
      const b = toolsGateBusy(t.provider, t.agent);
      const busy = (b && b.unresolved) ? null : b;
      const q = queuedRows();
      const idx = held ? q.findIndex(r => r.job_id === held) : -1;
      const mine = !!held && (idx >= 0 || !seenRow);
      const ahead = mine ? (idx >= 0 ? idx : Math.max(0, ((info && info.position) || 1) - 1)) : q.length;
      const waitFor = (info && info.wait_for) || _toolsGateText(busy);
      return { queued: mine, mine, job_id: mine ? held : null, ahead, position: mine ? ahead + 1 : null,
               others: q.length - (mine && idx >= 0 ? 1 : 0), waitFor, busy,
               canQueue: !(busy && busy.queueable === false) };
    };
    const paint = () => { if (opts.render) { try { opts.render(state()); } catch (_) {} } };
    const slot = {
      busy: () => { const t = pick(); return toolsGateBusy(t.provider, t.agent); },
      queued: () => state().queued,
      waitFor: () => state().waitFor,
      jobId: () => (state().queued ? held : null),
      hold(jobId, meta) {
        release();
        take(jobId, (meta && meta.agent_id) || liveAgent(), meta, false);
        paint();
        toolsPollActivity();
      },
      drop() {
        if (!state().queued) return false;
        const id = held, meta = info, aid = agentId();
        release();
        // A refused or failed cancel puts the hold back on the same host.
        const reHold = () => { if (held) return; take(id, aid, meta, false); paint(); toolsPollActivity(); };
        const f = typeof _fetchT === 'function' ? _fetchT : ((u, o) => fetch(u, o));
        f('/api/jobs/' + encodeURIComponent(id) + '/cancel', { method: 'POST' })
          .then(r => (r && r.ok ? r.json().catch(() => ({})) : { ok: false }))
          .then(d => { if (!d || d.ok === false) reHold(); })
          .catch(reHold);
        if (aid && _toolsQueue[aid]) _toolsQueue[aid] = _toolsQueue[aid].filter(r => r.job_id !== id);
        paint();
        _toolsGateNotify();
        return true;
      },
      sync: paint,
    };
    toolsGateOn(() => {
      adopt();
      if (held) {
        const r = rowOf(held);
        if (r) seenRow = true;
        if (r && r.status === 'running' && (!opts.started || opts.started(r))) {
          const row = Object.assign({ agent_id: agentId() }, r);
          release(); paint();
          if (opts.attach) { try { opts.attach(row); } catch (_) {} }
          return;
        }
        if (!r && seenRow) {
          release(); paint();
          if (opts.dropped) { try { opts.dropped(); } catch (_) {} }
          return;
        }
      }
      paint();
    });
    _toolsPollSubs.add(() => {
      if (!held || seenRow) return;
      if (rowOf(held)) { seenRow = true; absent = 0; return; }
      if (++absent < _TOOLS_HOLD_ABSENT_MAX) return;
      release(); paint();
      if (opts.dropped) { try { opts.dropped(); } catch (_) {} }
    });
    paint();
    return slot;
  }

  // "Benchmark on gpu-01" — the phrase every module shows while it waits.
  function _toolsGateText(busy) {
    if (!busy) return 'the run in progress';
    return busy.label + (busy.host ? ' on ' + busy.host : '');
  }

  function _tNum(v, dp) {
    return (v == null || !isFinite(v)) ? null : Number(v).toFixed(dp == null ? 1 : dp);
  }

  // Trim "NVIDIA GeForce RTX 4090" and multi-GPU configs to a short tile value.
  function _tGpuShort(cfg) {
    if (!cfg) return null;
    let s = String(cfg).replace(/NVIDIA GeForce\s*/gi, '').replace(/NVIDIA\s*/gi, '')
      .replace(/AMD Radeon\s*/gi, '').split('+')[0].trim();
    return s.length > 14 ? s.slice(0, 13) + '…' : (s || null);
  }

  // Shared shape for a runnable tool tile: status/last/sub/action derived once.
  function _runToolDesc(cfg, row, running, local) {
    const nq = toolsQueuedCount(cfg.id);
    const pending = !running && nq > 0;
    const subVal = row ? (cfg.sub ? cfg.sub(row) : (_tNum(cfg.tps(row)) || '—') + ' t/s') : null;
    const core = row
      ? '<b>' + TC.esc(TC.age(row.ts) || '') + '</b> · '
        + TC.esc(_tProv(row.provider)) + ' · ' + TC.esc(_tHost(row.agent_id))
      : null;
    return {
      id: cfg.id, icon: cfg.icon, tone: cfg.tone, name: cfg.name, desc: cfg.desc,
      status: running ? 'running' : pending ? 'queued' : 'ready',
      statusLabel: pending ? `${nq} queued` : null,
      stats: row ? cfg.stats(row) : null,
      empty: cfg.empty,
      last: pending ? `${nq} run${nq === 1 ? '' : 's'} queued` : core ? 'last run ' + core : 'no runs yet',
      lastShort: row ? '<b>' + TC.esc(TC.when(row.ts) || '—') + '</b>' : '—',
      sub: row ? subVal + ' · ' + (TC.age(row.ts) || '') : null,
      action: local ? 'View run' : (row ? 'Open' : 'Set up'),
      primary: !local,
    };
  }

  function _toolsRunsFor(tool) { return _toolsRuns.filter(r => r.tool === tool); }

  function _toolDescriptors() {
    const run = _toolsRunning();
    const bench = _toolsRunLatest.benchmark || _toolsRunsFor('benchmark')[0] || null;
    const at = _toolsRunLatest.autotune || _toolsRunsFor('autotune')[0] || null;
    const hist = list =>
      String(list.length) + (list.length >= _LEDGER_CAP ? '+' : '');
    const histTool = tool =>
      _toolsRunTotals[tool] != null ? String(_toolsRunTotals[tool])
        : hist(_toolsRunsFor(tool));
    const tools = [
      _runToolDesc({
        id: 'reportcard', icon: '▤', tone: 1, name: 'Report Card',
        desc: 'Measure a GPU’s speed, power draw, and running cost with one standard test.',
        empty: '<b>Never run.</b> Pick a host and a reference model, then run the standard test.',
        tps: c => (c.result || {}).gen_tps,
        stats: c => [
          { v: _tNum((c.result || {}).gen_tps) || '—', u: 't/s', l: 'Last score' },
          { v: _tGpuShort((c.result || {}).gpu_config) || '—', l: 'GPU' },
          { v: hist(_toolsRc), u: 'runs', l: 'History' },
        ],
      }, _toolsRc[0] || null, run.rc, run.local.rc),
      _runToolDesc({
        id: 'benchmark', icon: '◷', tone: 2, name: 'Benchmark',
        desc: 'See how fast a model runs at different prompt sizes.',
        empty: '<b>Never run.</b> Pick one or more models and measure their speed.',
        tps: b => (b.summary || {}).gen_tps,
        stats: b => [
          { v: _tNum((b.summary || {}).gen_tps) || '—', u: 't/s', l: 'Last gen' },
          { v: String(b.model_id || '').slice(0, 14), l: 'Model' },
          { v: (b.summary || {}).bench_tool || '—', l: 'Tool' },
        ],
      }, bench, run.bench, run.local.bench),
      _runToolDesc({
        id: 'autotune', icon: '⌖', tone: 3, name: 'Autotune',
        desc: 'Pick an objective and let Autotune search context, KV cache, offload, threads, speculative decoding, slots, and sampling.',
        empty: '<b>Never run.</b> Pick a model and an objective; Autotune measures each dimension and recommends a config.',
        sub: a => {
          const s = a.summary || {};
          return a.ok && s.ctx_size != null ? 'ctx ' + Number(s.ctx_size).toLocaleString() : 'context tuner';
        },
        stats: a => {
          const s = a.summary || {};
          const gain = s.gain_pct != null ? (s.gain_pct >= 0 ? '+' : '') + Math.round(s.gain_pct) : null;
          return [
            { v: a.ok && s.ctx_size != null ? Number(s.ctx_size).toLocaleString() : '—', l: 'Last ctx' },
            { v: a.ok && gain != null ? gain : '—', u: '%', l: 'Gain' },
            { v: histTool('autotune'), u: 'runs', l: 'History' },
          ];
        },
      }, at, run.at, run.local.at),
      _runToolDesc({
        id: 'quality', icon: '⚖', tone: 4, name: 'Quality guard',
        desc: 'Check any config change against f16 with a KL-divergence pass before you apply it.',
        empty: '<b>Never run.</b> Pick a model, change a key, and measure the quality cost.',
        sub: q => { const s = q.summary || {}; return s.kl != null ? 'KL ' + Number(s.kl).toFixed(3) : 'quality check'; },
        stats: q => {
          const s = q.summary || {};
          return [
            { v: s.kl != null ? Number(s.kl).toFixed(3) : '—', l: 'Last KL' },
            { v: s.kl_pass == null ? '—' : s.kl_pass ? 'pass' : 'fail', l: 'Guard' },
            { v: histTool('quality'), u: 'runs', l: 'History' },
          ];
        },
      }, _toolsRunLatest.quality || _toolsRunsFor('quality')[0] || null, run.qg, run.local.qg),
    ];
    return tools;
  }

  function _toolsView() { return TC.viewOf(_tLayout()); }

  function _toolsSetView(v) {
    const l = _tLayout();
    if (l) {
      l.toolsView = TC.validView(v);
      try { saveLayout(); } catch (_) {}
    }
    _toolsRenderLauncher();
    _toolsSyncSeg();
  }

  function _toolsSyncSeg() {
    const seg = _tEl('toolsViewSeg');
    if (!seg) return;
    const v = _toolsView();
    seg.querySelectorAll('button[data-view]').forEach(b =>
      b.classList.toggle('on', b.dataset.view === v));
  }

  function _toolsRenderLauncher() {
    const host = _tEl('toolsLauncher');
    if (host) host.innerHTML = TC.launcher(_toolDescriptors(), _toolsView());
  }

  function _toolsLedgerRows() {
    const rows = [];
    _toolsRc.forEach(c => {
      const r = c.result || {};
      const bits = [];
      if (r.gen_tps != null) bits.push('<b>' + TC.esc(_tNum(r.gen_tps)) + ' t/s</b>');
      if (r.avg_watts != null) bits.push(TC.esc(_tNum(r.avg_watts, 0)) + ' W');
      if (r.usd_per_mtok != null) bits.push('$' + TC.esc(_tNum(r.usd_per_mtok, 2)) + '/M');
      rows.push({ icon: '▤', tool: 'Report Card', toolId: 'reportcard',
        title: 'Open Report Card', model: r.model || '', host: _tHost(c.agent_id),
        result: bits.join(' · ') || '—', tps: r.gen_tps, ts: c.ts });
    });
    _toolsRuns.forEach(r => {
      const s = r.summary || {};
      // Rows open on the default llama host or any LM Studio / vLLM host (#916);
      // other-host rows stay inert (#769 semantics).
      const clickable = (r.provider === 'llama' && r.agent_id === _toolsDefaultLlama) || _TOOLS_HOST_PROVIDERS.includes(r.provider);
      const target = clickable ? { provider: r.provider, agent: r.provider === 'llama' ? null : r.agent_id } : null;
      if (r.tool === 'benchmark') {
        const bits = [];
        if (s.gen_tps != null) bits.push('<b>' + TC.esc(_tNum(s.gen_tps)) + ' t/s</b> gen');
        if (s.ppt_tps != null) bits.push(TC.esc(_tNum(s.ppt_tps, 0)) + ' pp/s');
        if (s.bench_tool) bits.push(TC.esc(s.bench_tool));
        if (!r.ok) bits.push('<span style="color:var(--bad-text)">failed</span>');
        else if (s.failed_samples) bits.push('<span style="color:var(--warn-text)">' + TC.esc(String(s.failed_samples)) + ' sample' + (s.failed_samples === 1 ? '' : 's') + ' failed</span>');
        // A stored live run opens with its own results (#1162).
        const openRun = clickable && s.bench_tool === 'speed-bench' && r.run_id ? r.run_id : null;
        rows.push({ icon: '◷', tool: 'Benchmark', run: r, openRun,
          toolId: clickable ? 'benchmark' : null, target,
          title: clickable ? (openRun ? "Open this run's results" : 'Open Benchmark') : null, model: r.model_id || '',
          host: _tHost(r.agent_id),
          result: bits.join(' · ') || '—', tps: s.gen_tps, ts: r.ts });
      } else if (r.tool === 'autotune') {
        const bits = [];
        if (r.ok && s.ctx_size != null) bits.push('<b>ctx ' + TC.esc(Number(s.ctx_size).toLocaleString()) + '</b>');
        if (r.ok && s.free_mb != null) bits.push(TC.esc(_tNum(s.free_mb, 0)) + ' MB free');
        if (r.ok && s.objective) bits.push(TC.esc(String(s.objective)));
        if (r.ok && s.gain_pct != null) bits.push('<b>' + (s.gain_pct >= 0 ? '+' : '') + TC.esc(String(Math.round(s.gain_pct))) + ' %</b>');
        if (!r.ok) bits.push('<span style="color:var(--bad-text)">failed</span>');
        else if (s.verify_ok === false) bits.push('verify failed');
        rows.push({ icon: '⌖', tool: 'Autotune', run: r,
          toolId: clickable ? 'autotune' : null, target,
          title: clickable ? 'Open Autotune' : null, model: r.model_id || '',
          host: _tHost(r.agent_id),
          result: bits.join(' · ') || '—', tps: s.decode_tps ?? null, ts: r.ts });
      } else if (r.tool === 'quality') {
        const bits = [];
        if (s.kl != null) bits.push('<b>KL ' + TC.esc(Number(s.kl).toFixed(4)) + '</b>');
        if (s.changed) bits.push(TC.esc(String(s.changed)));
        bits.push(!r.ok ? '<span style="color:var(--bad-text)">failed</span>' : s.kl_pass ? 'pass' : '<span style="color:var(--warn-text)">fail</span>');
        rows.push({ icon: '⚖', tool: 'Quality', toolId: clickable ? 'quality' : null, title: clickable ? 'Open Quality guard' : null,
          model: r.model_id || '', host: _tHost(r.agent_id), result: bits.join(' · '), tps: null, ts: r.ts });
      } else if (r.tool === 'tower_eval') {
        // Tower conversation eval (#1047): scored in Settings › Tower assistant; the row is read-only here.
        const bits = [];
        if (s.passed != null && s.total != null) bits.push('<b>' + TC.esc(s.passed + '/' + s.total) + ' passed</b>');
        if (s.calls_per_case != null) bits.push(TC.esc(Number(s.calls_per_case).toFixed(1)) + ' calls/question');
        if (s.corrections) bits.push(TC.esc(String(s.corrections)) + ' corrected');
        if (s.ms != null) bits.push(TC.esc(String(Math.max(1, Math.round(Number(s.ms) / 1000)))) + ' s');
        rows.push({ icon: '◎', tool: 'Tower eval', toolId: null, model: r.model_id || '', host: _tHost(r.agent_id),
          result: bits.join(' · ') || '—', tps: s.score_pct ?? null, ts: r.ts });
      }
    });
    // Newest 100 overall, then the active tool filter and column sort.
    rows.sort((a, b) => (TC.toMs(b.ts) || 0) - (TC.toMs(a.ts) || 0));
    return rows.slice(0, _LEDGER_CAP);
  }

  function _ledgerSorted(rows) {
    const { key, dir } = _ledgerSort;
    const mul = dir === 'asc' ? 1 : -1;
    const val = r => key === 'ts' ? (TC.toMs(r.ts) || 0)
      : key === 'tps' ? (r.tps == null ? -Infinity : r.tps)
      : String(r[key] || '').toLowerCase();
    return [...rows].sort((a, b) => {
      const x = val(a), y = val(b);
      return (x < y ? -1 : x > y ? 1 : 0) * mul;
    });
  }

  function _toolsRenderLedger() {
    const body = _tEl('toolsLedgerBody');
    const pager = _tEl('toolsLedgerPager');
    if (body) {
      let rows = _toolsLedgerRows();
      if (_ledgerTool !== 'all') rows = rows.filter(r => r.tool === _ledgerTool);
      rows = _ledgerSorted(rows);
      const pages = Math.max(1, Math.ceil(rows.length / _LEDGER_PAGE));
      _ledgerPage = Math.min(Math.max(0, _ledgerPage), pages - 1);
      const page = rows.slice(_ledgerPage * _LEDGER_PAGE,
                              (_ledgerPage + 1) * _LEDGER_PAGE);
      body.innerHTML = TC.ledger(page.map(_ledgerPickOf), _ledgerSort);
      if (pager) {
        pager.innerHTML = pages > 1
          ? `<button class="mcbtn mcbtn-ghost mcbtn-sm" data-pg="prev"${_ledgerPage === 0 ? ' disabled' : ''}>‹</button>` +
            `<span class="pg">${_ledgerPage + 1} / ${pages}</span>` +
            `<button class="mcbtn mcbtn-ghost mcbtn-sm" data-pg="next"${_ledgerPage >= pages - 1 ? ' disabled' : ''}>›</button>`
          : '';
      }
    }
    _toolsRenderDiff();
    const sec = _tEl('toolsLedgerSec');
    const l = _tLayout();
    if (sec) sec.classList.toggle('collapsed', !!(l && l.toolsLedgerCollapsed));
  }

  // Ledger diff (#892): two Benchmark or two Autotune runs of one model.
  function _runKey(r) { return [r.tool, r.agent_id, r.model_id, r.ts].join('|'); }
  function _runCmp(r) { return r.tool + '|' + r.model_id; }
  function _pickedRuns() {
    const byKey = new Map(_toolsRuns.map(r => [_runKey(r), r]));
    _ledgerPicks = _ledgerPicks.filter(k => byKey.has(k));
    return _ledgerPicks.map(k => byKey.get(k));
  }

  function _ledgerPickOf(row) {
    if (!row.run) return row;
    const key = _runKey(row.run);
    const picked = _pickedRuns();
    const on = _ledgerPicks.includes(key);
    let disabled = false, why = null;
    if (!on && picked.length >= 2) { disabled = true; why = 'Two runs are picked; clear one to pick another'; }
    else if (!on && picked.length === 1 && _runCmp(picked[0]) !== _runCmp(row.run)) {
      disabled = true; why = `Compare needs another ${row.tool} run of ${picked[0].model_id}`;
    }
    return { ...row, pick: { key, on, disabled, why } };
  }

  function _toolsRenderDiff() {
    const host = _tEl('toolsLedgerDiff');
    if (!host) return;
    const picked = _pickedRuns();
    if (!picked.length) { host.innerHTML = ''; return; }
    const withHost = r => ({ ...r, host: _tHost(r.agent_id) });
    host.innerHTML = picked.length === 1
      ? TC.diffHint(picked[0].tool === 'autotune' ? 'Autotune' : 'Benchmark', picked[0].model_id)
      : TC.diffHtml(TC.diffRuns(withHost(picked[0]), withHost(picked[1])));
  }

  function _ledgerTogglePick(key) {
    if (_ledgerPicks.includes(key)) _ledgerPicks = _ledgerPicks.filter(k => k !== key);
    else if (_ledgerPicks.length < 2) _ledgerPicks = _ledgerPicks.concat(key);
    _toolsRenderLedger();
  }

  // Called by report-card.js/bench-autotune.js whenever a run stream opens or
  // closes; keeps the sub-tab dot and launcher pills in sync without polling.
  function toolsSyncRunDot() {
    const local = _toolsRunningLocal();
    // A local stream that just ended re-polls, so the pill can't stay busy
    // on a stale snapshot for a whole poll interval.
    ['rc', 'bench', 'at', 'qg'].forEach(k => {
      if (_toolsLocalWas[k] && !local[k]) toolsPollActivity();
      _toolsLocalWas[k] = local[k];
    });
    const dot = _tEl('toolsRunDot');
    if (dot) dot.classList.toggle('on', _toolsRunning().any);
    const home = _tEl('toolsHome');
    if (_toolsInited && home && home.style.display !== 'none') _toolsRenderLauncher();
    _toolsGateNotify();
  }

  const _TOOL_MODS = { reportcard: 'toolsMod', benchmark: 'toolsModBench', autotune: 'toolsModAt', quality: 'toolsModQg' };
  const _TOOL_CHIPS = { reportcard: 'toolsChipReportcard', benchmark: 'toolsChipBenchmark', autotune: 'toolsChipAutotune', quality: 'toolsChipQuality' };

  // Context chip in a module head: the model a deep link pre-filled (#770).
  function _toolsSetChip(id, modelId) {
    const chip = _tEl(_TOOL_CHIPS[id] || '');
    if (!chip) return;
    if (!modelId) {
      chip.style.display = 'none';
      chip.innerHTML = '';
      delete chip.dataset.model;
      return;
    }
    const short = String(modelId).split('/').pop() || modelId;
    chip.innerHTML = TC.esc(short)
      + ' <button class="ctx-chip-x" type="button" title="Clear pre-selected model">✕</button>';
    chip.title = modelId;
    chip.dataset.model = modelId;
    chip.style.display = '';
  }

  // Modules sharing /api/llm/autotune/stream; the outgoing one closes its EventSource.
  const _TOOL_STREAMS = { autotune: () => window.AT, quality: () => window.QG };
  let _toolsOpenId = null;

  function _toolsDetach(id) {
    const mod = id && _TOOL_STREAMS[id] && _TOOL_STREAMS[id]();
    if (mod && typeof mod.detach === 'function') { try { mod.detach(); } catch (_) {} }
  }

  // keepId stays attached; every other open module's stream is closed, never cancelled.
  function _toolsHideModules(keepId) {
    if (_toolsOpenId && _toolsOpenId !== keepId) _toolsDetach(_toolsOpenId);
    _toolsOpenId = keepId || null;
    Object.values(_TOOL_MODS).forEach(m => {
      const el = _tEl(m);
      if (el) el.style.display = 'none';
    });
  }

  function toolsOpenTool(id, modelId, opts) {
    const modId = _TOOL_MODS[id];
    if (!modId) return;
    // Read before _toolsHideModules detaches the outgoing module's stream (#920).
    const run = _toolsRunningLocal();
    // Autotune and the Quality guard share one stream, so either holds both modules.
    const atHeld = run.at || run.qg;
    // A deep link names its host; the picker keeps the last target otherwise (#916).
    if (opts && opts.provider && (id === 'benchmark' || id === 'autotune')) {
      if (!(id === 'benchmark' ? run.bench : atHeld)) toolsSetTarget(opts.provider, opts.agent);
    }
    if (id === 'autotune') _toolsAutotuneTargetFix();
    const home = _tEl('toolsHome');
    if (home) home.style.display = 'none';
    _toolsHideModules(id);
    const mod = _tEl(modId);
    if (mod) mod.style.display = 'block';
    // Chip only when the model actually pre-fills — a live run keeps its state.
    const willInit =
      (id === 'reportcard' && !run.rc && typeof initReportCard === 'function')
      || (id === 'benchmark' && !run.bench && typeof openBench === 'function')
      || (id === 'autotune' && !atHeld && window.AT)
      || (id === 'quality' && !atHeld && window.QG);
    _toolsSetChip(id, willInit && modelId ? modelId : null);
    // A live run keeps its pickers and progress; re-init only when idle.
    if (id === 'reportcard') {
      if (!run.rc && typeof initReportCard === 'function') initReportCard(modelId || undefined);
    } else if (id === 'benchmark') {
      if (window.BL) BL.onOpen(modelId || undefined, opts);
      if (!run.bench && typeof openBench === 'function') openBench(modelId || undefined);
      else if (typeof _benchChart !== 'undefined' && _benchChart) {
        try { _benchChart.resize(); } catch (_) {}
      }
    } else if (id === 'autotune') {
      if (window.AT) AT.onOpen(modelId || undefined, opts);
    } else if (id === 'quality') {
      if (window.QG) QG.onOpen(modelId || undefined, opts);
    }
  }

  // Entry point for model-card ⋯ actions: land on the Tools tab with the
  // tool's module open and the model pre-filled (#770).
  let _toolsPendingOpen = false;
  function toolsDeepLink(id, modelId, opts) {
    if (typeof switchTab === 'function' && typeof _activeTab !== 'undefined'
        && _activeTab !== 'llm') switchTab('llm');
    _toolsPendingOpen = true;
    try {
      if (typeof switchSubTab === 'function') switchSubTab('llm', 'tools');
    } finally { _toolsPendingOpen = false; }
    toolsOpenTool(id, modelId || null, opts);
  }

  async function toolsClearHistory() {
    if (!(await _themedConfirm({ title: 'Clear the run history for all tools?',
      bodyHtml: 'Saved per-model benchmark badges are kept. This cannot be undone.',
      confirmLabel: 'Clear history', danger: true }))) return;
    const f = typeof _fetchT === 'function' ? _fetchT : (u, o) => fetch(u, o);
    Promise.allSettled([
      f('/api/reportcard/history', { method: 'DELETE' }),
      f('/api/tools/runs', { method: 'DELETE' }),
    ]).then(() => {
      _toolsFetchedAt = 0;
      _toolsRefresh();
    });
  }

  function toolsCloseModule() {
    _toolsHideModules();
    const home = _tEl('toolsHome');
    if (home) home.style.display = 'block';
    _toolsFetchedAt = 0;
    _toolsRefresh();
  }

  function _toolsWire() {
    const seg = _tEl('toolsViewSeg');
    if (seg) seg.addEventListener('click', ev => {
      const b = ev.target.closest('button[data-view]');
      if (b) _toolsSetView(b.dataset.view);
    });
    const launcher = _tEl('toolsLauncher');
    const activate = t => toolsOpenTool(t.dataset.tool, null);
    if (launcher) {
      launcher.addEventListener('click', ev => {
        const t = ev.target.closest('[data-tool]');
        if (t) activate(t);
      });
      launcher.addEventListener('keydown', ev => {
        if (ev.key !== 'Enter' && ev.key !== ' ') return;
        const t = ev.target.closest('[data-tool]');
        if (t) { ev.preventDefault(); activate(t); }
      });
    }
    const head = _tEl('toolsLedgerHead');
    if (head) head.addEventListener('click', () => {
      const sec = _tEl('toolsLedgerSec');
      const collapsed = sec && sec.classList.toggle('collapsed');
      const l = _tLayout();
      if (l) { l.toolsLedgerCollapsed = !!collapsed; try { saveLayout(); } catch (_) {} }
    });
    const body = _tEl('toolsLedgerBody');
    if (body) body.addEventListener('click', ev => {
      const th = ev.target.closest('th[data-sort]');
      if (th) {
        const key = th.dataset.sort;
        _ledgerSort = _ledgerSort.key === key
          ? { key, dir: _ledgerSort.dir === 'desc' ? 'asc' : 'desc' }
          : { key, dir: key === 'ts' || key === 'tps' ? 'desc' : 'asc' };
        _ledgerPage = 0;
        _toolsRenderLedger();
        return;
      }
      const pk = ev.target.closest('button[data-pick]');
      if (pk) { if (!pk.disabled) _ledgerTogglePick(pk.dataset.pick); return; }
      if (ev.target.closest('td.pick')) return;
      const tr = ev.target.closest('tr.rowlink');
      if (tr && tr.dataset.tool) {
        const opts = tr.dataset.provider ? { provider: tr.dataset.provider, agent: tr.dataset.agent || null } : undefined;
        if (opts && tr.dataset.run) { opts.run = tr.dataset.run; opts.mode = 'live'; }
        toolsOpenTool(tr.dataset.tool, tr.dataset.model || null, opts);
      }
    });
    const diff = _tEl('toolsLedgerDiff');
    if (diff) diff.addEventListener('click', ev => {
      if (!ev.target.closest('[data-diff="clear"]')) return;
      _ledgerPicks = [];
      _toolsRenderLedger();
    });
    const filter = _tEl('toolsLedgerFilter');
    if (filter) filter.addEventListener('change', () => {
      _ledgerTool = filter.value;
      _ledgerPage = 0;
      _toolsRenderLedger();
    });
    const pager = _tEl('toolsLedgerPager');
    if (pager) pager.addEventListener('click', ev => {
      const b = ev.target.closest('button[data-pg]');
      if (!b || b.disabled) return;
      _ledgerPage += b.dataset.pg === 'next' ? 1 : -1;
      _toolsRenderLedger();
    });
    // Chip dismiss: hide the chip and un-tick the pre-selected model (#770).
    Object.entries(_TOOL_CHIPS).forEach(([id, cid]) => {
      const chip = _tEl(cid);
      if (!chip) return;
      chip.addEventListener('click', ev => {
        if (!ev.target.closest('.ctx-chip-x')) return;
        const model = chip.dataset.model || '';
        _toolsSetChip(id, null);
        if (id === 'reportcard') {
          if (typeof initReportCard === 'function') initReportCard();
          return;
        }
        // The model panel populates after an async fetch — retry the untick
        // briefly so a fast ✕ click still clears the pre-selection.
        const untick = tries => {
          const panel = _tEl(id === 'benchmark' ? 'benchModelPanel' : 'atModelList');
          if (id === 'benchmark') {
            const cb = panel && [...panel.querySelectorAll('input[type=checkbox]')]
              .find(c => c.value === model);
            if (cb) {
              cb.checked = false;
              cb.dispatchEvent(new Event('change'));
            } else if (tries > 0) {
              setTimeout(() => untick(tries - 1), 250);
            }
            return;
          }
          // atModelList: models are mc-toggle buttons now, not checkboxes (#880).
          const btn = panel && [...panel.querySelectorAll('.mc-toggle[data-model]')]
            .find(b => b.dataset.model === model);
          if (btn) {
            if (btn.classList.contains('on')) btn.click();
          } else if (tries > 0) {
            setTimeout(() => untick(tries - 1), 250);
          }
        };
        untick(20);
      });
    });
  }

  function _toolsRefresh() {
    if (Date.now() - _toolsFetchedAt < 10000 || !_claim('toolsRefresh')) {
      _toolsRenderLauncher();
      _toolsRenderLedger();
      return Promise.resolve();
    }
    const f = typeof _fetchT === 'function' ? _fetchT : (u => fetch(u));
    const j = r => (r.ok ? r.json() : Promise.reject(new Error('http ' + r.status)));
    return Promise.allSettled([
      f('/api/agents/list-by-provider').then(j),
      f('/api/reportcard/recent?limit=100').then(j),
      f('/api/tools/runs?limit=100').then(j),
    ]).then(([agents, rc, runs]) => {
      if (agents.status === 'fulfilled') _toolsApplyAgents(agents.value);
      if (rc.status === 'fulfilled') _toolsRc = rc.value.cards || [];
      if (runs.status === 'fulfilled') {
        _toolsRuns = runs.value.runs || [];
        _toolsRunTotals = runs.value.totals || {};
        _toolsRunLatest = runs.value.latest || {};
      }
      if (rc.status === 'fulfilled' || runs.status === 'fulfilled') {
        _toolsFetchedAt = Date.now();
      }
      _toolsRenderLauncher();
      _toolsRenderLedger();
    }).finally(() => _release('toolsRefresh'));
  }

  function initToolsTab() {
    if (!_toolsInited) {
      _toolsInited = true;
      _toolsWire();
    }
    // A deep link opens its module right away — skip the launcher paint
    // and its fetches; toolsCloseModule refreshes on the way back.
    if (_toolsPendingOpen) return;
    // Entry always lands on the launcher; a hidden module keeps no state.
    _toolsHideModules();
    const home = _tEl('toolsHome');
    if (home) home.style.display = 'block';
    _toolsSyncSeg();
    _toolsRefresh();
    toolsSyncRunDot();
  }

  window.initToolsTab = initToolsTab;
  window.toolsCloseModule = toolsCloseModule;
  window.toolsOpenTool = toolsOpenTool;
  window.toolsDeepLink = toolsDeepLink;
  window.toolsClearHistory = toolsClearHistory;
  window.toolsSyncRunDot = toolsSyncRunDot;
  window.toolsPollActivity = toolsPollActivity;
  window.toolsGateBusy = toolsGateBusy;
  window.toolsGateOn = toolsGateOn;
  window.toolsTarget = toolsTarget;
  window.toolsTargetQs = toolsTargetQs;
  window.toolsUrl = toolsUrl;
  window.toolsSetTarget = toolsSetTarget;
  window.toolsDefaultAgentFor = toolsDefaultAgentFor;
  window.toolsHostName = _tHost;
  window.toolsQueueSlot = toolsQueueSlot;
  window.toolsQueueText = toolsQueueText;
  window.toolsQueuedCount = toolsQueuedCount;
})();
