// ---------------------------------------------------------------------------
// vLLM metrics + server control — from agent (#125). Mirrors lmstudio.js.
// ---------------------------------------------------------------------------
let _vllmMetrics = {};

// True when a vLLM SUB-tab is the active view (cards + log live there only).
function _vllmLogViewActive() {
  const t = _activeTab;
  const ds = _subTabState && _subTabState['dashboard'];
  const ls = _subTabState && _subTabState['llm'];
  return (t === 'dashboard' && ds === 'vllm') || (t === 'llm' && ls === 'vllm');
}
// Full metrics feed LLM Control · vLLM and Overall; on Dashboards · vLLM the host page
// polls its own data, so there only the header pill is kept current (light fetch).
function _vllmMetricsViewActive() {
  return _activeTab === 'overall' || (_activeTab === 'llm' && !!_subTabState && _subTabState.llm === 'vllm');
}

// What stands in place of the model name while the server refuses requests; '' when it doesn't.
function _vllmKeyWord(settings) {
  const s = settings || {};
  return s.needs_key !== true ? '' : s.rechecking === true ? 'checking again' : 'needs an API key';
}

// Header vLLM state pill from a /api/vllm/metrics payload.
function _updateVllmHeaderPill(d) {
  const vBanner = document.getElementById('vllmStateBanner');
  const vText   = document.getElementById('vllmStateText');
  if (!vBanner || !vText) return;
  const v = d.vllm || {};
  const online = d.agent_online === true;
  if (!online) {
    vBanner.className = 'state-banner state-unknown';
    vText.textContent = 'VLLM · offline';
  } else if (v.state === 'running') {
    const what = _vllmKeyWord(v.settings) || (v.model || '').split('/').pop();
    vBanner.className = 'state-banner state-awake';
    vText.textContent = 'VLLM · Active' + (what && ' · ' + what);
  } else {
    vBanner.className = 'state-banner state-sleeping';
    const failing = v.state === 'starting' && (v.settings || {}).start_failing === true;
    vText.textContent = `VLLM · ${failing ? 'keeps restarting' : v.state || 'server down'}`;
  }
}

let _vllmPillTick = 0;
async function fetchVllmMetrics() {
  if (document.hidden) return;
  // Off-view only the header pill is kept current, on every 5th tick.
  const pillOnly = !_vllmMetricsViewActive();
  _vllmPillTick = (_vllmPillTick + 1) % 5;
  if (pillOnly && (_vllmPillTick !== 0 || _pillHidden('vllmStateBanner'))) return;
  const _lk = _agentClaimKey(pillOnly ? 'fetchVllmMetrics:pill' : 'fetchVllmMetrics', 'vllm');
  if (!_claim(_lk)) return;
  try {
    const d = await _fetchT(pillOnly ? '/api/vllm/metrics?light=1' : '/api/vllm/metrics', {}, 10000).then(r => r.json());
    if (pillOnly) { _updateVllmHeaderPill(d); return; }
    _vllmMetrics = d;

    const v      = d.vllm || {};
    const online = d.agent_online === true;
    const up     = online && v.state === 'running';
    const state  = online ? v.state : undefined;
    const named  = ['stopped', 'starting', 'stopping'].includes(state);
    const failing = state === 'starting' && (v.settings || {}).start_failing === true;

    const srvPill = document.getElementById('vllmSrvPill');
    if (srvPill) {
      srvPill.className = 'mc-pill ' + (up ? 'p-active' : state === 'starting' || state === 'stopping' ? 'p-busy' : 'p-unloaded') + ' llm-sec-pill';
      srvPill.textContent = up ? ('Server ON' + (v.port ? ' · port ' + v.port : '')) : state === 'starting' ? (failing ? 'Keeps restarting' : 'Server starting') : state === 'stopping' ? 'Server stopping' : 'Server OFF';
    }

    _vllmLastEmpty = vllmEmptyText(d);
    renderVllmModelCards(up ? (v.models || []) : [], v.model);
    _setVllmBtns(up, v.settings, state);
    renderVllmSettingsNotices(d, document.getElementById('vllmSettingsBanner'));
    const ctrlBadge = document.getElementById('vllmCtrlBadge');
    if (ctrlBadge) {
      const mod = up ? 'ok' : (online ? 'warn' : 'crit');
      const what = _vllmKeyWord(v.settings) || v.model || '';
      const txt = up ? 'running' + (what && ' — ' + what) : (online ? (failing ? 'keeps restarting' : named ? state : 'server down') : 'agent offline');
      ctrlBadge.className = `status status--${mod}`;
      ctrlBadge.innerHTML = `<span class="status__dot"></span><span class="status__txt">${_esc(txt)}</span>`;
    }
    const full = document.getElementById('vllmModelFull');
    if (full) {
      const long = up && String(v.model || '').length > 30;
      full.textContent = long ? 'Model: ' + v.model : '';
      full.style.display = long ? '' : 'none';
    }

    _updateVllmHeaderPill(d);
  } catch (e) {
    console.warn('fetchVllmMetrics:', e);
  } finally {
    _release(_lk);
  }
}

// Enable/disable vLLM server control buttons (Start only when down, none while stopping); hides those the agent cannot carry out.
// settings and state are the agent's block and server state, undefined from an older or offline agent.
function _setVllmBtns(serverUp, settings, state) {
  const active = serverUp || state === 'starting';
  const off = { vllmBtnStart: active || state === 'stopping', vllmBtnStop: !active, vllmBtnRestart: !active, vllmBtnStatus: !active && !(settings && state) };
  Object.keys(off).forEach(id => { const el = document.getElementById(id); if (el) el.disabled = off[id]; });
  const hide = !!settings && settings.controllable === false;
  ['vllmBtnStart', 'vllmBtnStop', 'vllmBtnRestart', 'vllmBtnConfig', 'vllmModelHint'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = hide ? 'none' : '';
  });
}

// ===== vLLM settings notices (#1421) begin =====
const [vllmSettingsNotices, renderVllmSettingsNotices, vllmServerStatus, vllmEmptyText, vllmFollow] = (function () {
  const DOCS = 'https://github.com/llmsyscore/llm-systems-manager/blob/main/docs/DEPLOYMENT.md#';
  const _help = section => `<a class="mcbtn mcbtn-ghost" href="${DOCS}${section}" target="_blank" rel="noopener">Show me how</a>`;
  const NO_SERVICE = 'No vLLM service was found on this computer.';
  const KEY_PLACE = '<code>VLLM_API_KEY</code> in <code>agent_config.yaml</code> (Admin → Agents → ⋯ → Edit agent config…), then restart the agent.';
  const LOADING = 'Loading a model can take several minutes.', STOPPING = 'This can take up to 3 minutes.', CHECKING = 'The agent is checking the vLLM server again.';
  // Where the reason for a start that keeps failing is.
  const _why = s => (s.container === true ? 'Its log in Docker shows why.' : 'The server log on LLM Control → vLLM shows why.');
  const INSTALLED = { script: 'This agent was installed with the install script. ', package: 'This agent was installed from a package. ' };
  const _obj = v => (v && typeof v === 'object' ? v : {});
  function _port(url) { const m = /:(\d+)(?:\/|$)/.exec(String(url || '')); return m ? m[1] : ''; }
  function _loopback(url) { return !url || /^\w+:\/\/(?:localhost|127\.|\[::1\])/i.test(String(url)); }
  // " (port 8001, model org/name)" from [label, value] pairs, blanks left out; '' when all are blank.
  function _facts(pairs) {
    const parts = pairs.filter(p => p[1]).map(p => _esc(p[0] + p[1]));
    return parts.length ? ` (${parts.join(', ')})` : '';
  }
  function _found(s) {
    const facts = _facts([['port ', _port(s.api_url)], ['model ', s.model], ['service ', s.unit]]);
    const text = `Found vLLM on this computer${facts}.`;
    if (s.settings_source === 'detected') {
      const admin = !window._me || window._me.admin_access !== false;
      return { text: `${text} Save these settings so they are kept after a restart.${admin ? '' : ' Saving needs an admin.'}`,
               buttons: admin ? '<button type="button" class="mcbtn mcbtn-pri" data-act="vllm-settings-save">Save</button>' : '' };
    }
    if (s.settings_source !== 'default' || s.container !== true || _loopback(s.api_url)) return null;
    return { text: `${text} The address of its container can change, so it is not saved. The agent looks for it again each time it restarts.`, buttons: '' };
  }
  // Why the dashboard cannot start and stop the server, or null when it can.
  function _control(s, state) {
    const unit = s.unit ? _esc(s.unit) : 'vLLM', works = state === 'running' && s.needs_key !== true;
    if (s.controllable !== false) return null;
    if (s.container === true) {
      return { text: works ? 'vLLM runs in a container. Models and chat work here; start and stop it with Docker.'
        : 'vLLM runs in a container. Start and stop it with Docker.', buttons: '' };
    }
    if (s.helper_update === true) {
      const cmd = _esc(s.root_update_cmd || '');
      if (s.install_type === 'binary' || !cmd) {
        return { text: `The dashboard cannot start, stop or change ${unit} yet${cmd ? `: ${cmd}` : ''}.`, buttons: _help('using-a-vllm-server-you-run-yourself') };
      }
      return { text: `${INSTALLED[s.install_type] || ''}Run this command once on this computer so the dashboard can start, stop and change ${unit}: <pre class="mc-cmd">${cmd}</pre>`,
               buttons: _help('updating-the-agents-helper') };
    }
    if (s.control_reason === NO_SERVICE && state === 'running') {
      return { text: `vLLM does not run as a service on this computer, so the dashboard cannot start, stop or change it.${works ? ' Models and chat still work.' : ''}`, buttons: '' };
    }
    return { text: _esc(s.control_reason || 'The dashboard cannot start or stop vLLM on this computer.'), buttons: '' };
  }
  // Notices for a vllm.settings block and server state: [{text, buttons}]; empty for an agent without the block.
  function notices(settings, state) {
    const s = _obj(settings), out = [];
    if (!('controllable' in s)) return out;
    if (state !== 'running' || s.rechecking !== true) out.push(_found(s));
    if (state === 'stopped') {
      const facts = _facts([['', s.unit], ['port ', _port(s.api_url)], ['model ', s.model]]);
      out.push({ text: `vLLM is installed but stopped${facts}.${s.controllable === false ? '' : ' Press Start to run it.'}`, buttons: '' });
    } else if (state === 'starting') {
      out.push({ text: s.start_failing === true ? `vLLM has restarted by itself more than once without answering. ${s.container === true ? _why(s) : 'Press Server Log to see why.'}`
        : `vLLM is starting. ${LOADING}`, buttons: '' });
    } else if (state === 'stopping') {
      out.push({ text: `vLLM is stopping. ${STOPPING}`, buttons: '' });
    }
    out.push(_control(s, state));
    if (state === 'running' && s.needs_key === true) {
      out.push({ text: s.key_note ? _esc(s.key_note) : s.key_set === true ? `vLLM refused the API key the agent uses. Check ${KEY_PLACE}`
        : `vLLM is running but needs an API key. Set it as ${KEY_PLACE}`, buttons: '' });
    }
    if (s.config_file && state !== 'running') {
      out.push({ text: `vLLM reads settings from ${_esc(s.config_file)}, so its real port and model can differ from the ones shown here. If the dashboard cannot reach it, set its address as <code>VLLM_API_URL</code> in the agent config.`, buttons: '' });
    }
    return out.filter(Boolean);
  }
  async function save() {
    const ok = await _themedConfirm({
      title: 'Save the detected settings?',
      bodyHtml: 'The agent will keep the vLLM settings it found so they are kept after a restart.',
      confirmLabel: 'Save', cancelLabel: 'Cancel',
    });
    if (!ok) return false;
    const resp = await fetch('/api/vllm/settings/save', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    let j = {};
    try { j = await resp.json(); } catch (_) {}
    if (!resp.ok || j.ok === false) { _toastErr(String(j.error || j.detail || 'Save failed')); return false; }
    return true;
  }
  // Draws the notices of a metrics payload into container; clears it while the agent is offline.
  function render(d, container) {
    if (!container) return;
    if (!container._vllmBound) {
      container._vllmBound = true;
      container.addEventListener('click', ev => { if (ev.target.closest('[data-act="vllm-settings-save"]')) _settingsSave.run(container, 'vllm-settings-save', save, fetchVllmMetrics); });
    }
    const v = _obj(_obj(d).vllm), list = _obj(d).agent_online === true ? notices(v.settings, v.state) : [];
    const html = list.map(n => `<div class="mc-mode-note"><span class="mc-mode-text">${n.text}</span>`
      + (n.buttons ? `<span class="mc-mode-actions">${n.buttons}</span>` : '') + '</div>').join('');
    container.style.display = html ? '' : 'none';
    if (container._vllmHtml !== html) {
      container._vllmHtml = html;
      container.innerHTML = html ? `<div class="mc-mode-banner">${html}</div>` : '';
    }
    _settingsSave.sync(container, 'vllm-settings-save', JSON.stringify([_obj(d).agent_id, v.settings]));
  }
  // What the tools show for a server that does not answer: {text (HTML), checking, starting, stopping, stopped, off, noRun, canStart, where}; null without fresh data.
  // off: neither running nor starting. noRun: an agent with the settings block says the server is not running or wants an API key.
  function status(d) {
    const v = _obj(_obj(d).vllm), s = _obj(v.settings);
    if (_obj(d).agent_online !== true || !v.state) return null;
    const checking = v.state === 'running' && s.needs_key === true && s.rechecking === true;
    const out = { text: '', checking, starting: v.state === 'starting', stopping: v.state === 'stopping', stopped: v.state === 'stopped', off: ['stopping', 'stopped', 'down'].includes(v.state),
      noRun: 'controllable' in s && (['starting', 'stopping', 'stopped', 'down'].includes(v.state) || (v.state === 'running' && s.needs_key === true)), canStart: s.controllable !== false, where: '' };
    if (v.state === 'starting') {
      return { ...out, text: s.start_failing === true ? `<b>vLLM server keeps restarting.</b> ${_why(s)}`
        : `<b>vLLM server is starting.</b> ${LOADING}`, canStart: false };
    }
    if (out.stopping) return { ...out, text: `<b>vLLM server is stopping.</b> ${STOPPING}`, canStart: false };
    if (checking) return { ...out, text: `<b>${CHECKING}</b> Try again in a few seconds.`, canStart: false };
    if (v.state === 'running' && s.needs_key === true) {
      return { ...out, text: '<b>vLLM server needs an API key.</b> LLM Control → vLLM shows what to do.', canStart: false };
    }
    if (!out.canStart) out.where = s.container === true ? 'Start it with Docker.' : _esc(s.control_reason || 'Start it on its own computer.');
    return out;
  }
  const NO_MODELS = 'No models served — start the vLLM unit or check Server Config.';
  // Text shown in place of the model cards. An agent without the settings block gets the default unless its server is running.
  function emptyText(d) {
    const v = _obj(_obj(d).vllm), s = _obj(v.settings);
    if (_obj(d).agent_online !== true) return NO_MODELS;
    if (v.state === 'running') {
      return s.needs_key === true && s.rechecking === true ? CHECKING : s.needs_key === true ? 'The model shows here once the agent has the right API key.' : 'vLLM is running, but the agent cannot read its model.';
    }
    if (!('controllable' in s)) return NO_MODELS;
    if (v.state === 'starting') return s.start_failing === true ? 'No models served — vLLM keeps restarting.' : 'No models served yet — vLLM is starting.';
    if (v.state === 'stopping') return 'No models served — vLLM is stopping.';
    return s.controllable === false ? 'No models served.' : NO_MODELS;
  }
  const FOLLOW_MS = 5000, FOLLOW_READS = 360;
  // Repeats read() every 5 s, one at a time and for up to 30 minutes, while want() holds and Tools module mod is shown and idle.
  // read() returns false when it got no news, which keeps the last answer.
  function follow({ mod, read, want, idle }) {
    let timer = null, left = 0, on = false, busy = false;
    function shown() {
      const el = document.getElementById(mod);
      return !document.hidden && idle() && !(el && el.style.display === 'none')
        && (typeof _activeTab === 'undefined' || _activeTab === 'llm')
        && (typeof _subTabState === 'undefined' || !_subTabState || _subTabState.llm === 'tools');
    }
    function arm() { clearTimeout(timer); timer = setTimeout(tick, FOLLOW_MS); }
    async function tick() {
      timer = null;
      if (!on || busy || !shown()) return;
      if (left-- <= 0) { on = false; return; }
      busy = true;
      let news = false;
      try { news = await read() !== false; } catch (_) {}
      busy = false;
      if (on && news) on = want();
      if (on) arm();
    }
    const resume = () => { if (on && !busy && !timer) tick(); };
    document.addEventListener('lsm:tab', resume);
    document.addEventListener('visibilitychange', resume);
    return {
      start() { on = want(); left = FOLLOW_READS; if (on && !busy) arm(); },
      stop() { on = false; clearTimeout(timer); timer = null; },
    };
  }
  return [notices, render, status, emptyText, follow];
})();
// ===== vLLM settings notices (#1421) end =====

// Stored vllm bench serve results for the model-card badges (moved from the retired overlay, #894).
window._vbenchData = window._vbenchData || {};
async function loadVllmBenchData() {
  try {
    const r = await fetch(window._withAgentParam('/api/benchmark/results?provider=vllm')).then(x => x.json());
    const map = {};
    for (const row of ((r && r.results) || [])) map[row.model_id] = row;
    window._vbenchData = map;
    if (typeof fetchVllmMetrics === 'function') fetchVllmMetrics();
  } catch (e) { /* offline manager: badges simply stay hidden */ }
}
loadVllmBenchData();

let _vllmLastModels = null, _vllmLastActive = null, _vllmLastEmpty = vllmEmptyText(null);

function renderVllmModelCards(models, activeId) {
  const host = document.getElementById('vllmModelCards');
  if (!host) return;
  _vllmLastModels = models;
  _vllmLastActive = activeId;
  if (!models.length) {
    host.className = 'model-cards';
    host.innerHTML = `<div class="sub">${_vllmLastEmpty}</div>`;
    return;
  }

  const descriptor = (id) => {
    const serving = id === activeId;
    const b = (window._vbenchData || {})[id];
    const stats = b ? [
      ...(b.avg_gen_tps != null ? [{ l: 'Gen',   v: Number(b.avg_gen_tps).toFixed(1), unit: 't/s' }] : []),
      ...(b.avg_pg_tps  != null ? [{ l: 'Total', v: Number(b.avg_pg_tps).toFixed(0),  unit: 't/s' }] : []),
    ] : [];
    return {
      id, actAttr: 'data-vllmact',
      name: shortName(id), repo: id,
      pill: serving ? { state: 'active', label: 'Serving' } : { state: 'unloaded', label: 'Adapter' },
      specs: [], stats, benchAge: b && b.ts ? MC.age(b.ts) : null,
      fresh: null,
      benchTitle: 'Benchmark results — not live throughput' + (b && b.ts && MC.age(b.ts) ? ' (last run ' + MC.age(b.ts) + ')' : ''),
      benchClick: serving ? 'bench' : null,
      primary: null, buttons: [],
      menu: serving ? [
        { act: 'bench',    icon: '◷', label: 'Benchmark' },
        { act: 'autotune', icon: '⌖', label: 'Autotune' },
      ] : [],
      csub: [
        b && b.avg_gen_tps != null ? `gen <b>${MC.esc(Number(b.avg_gen_tps).toFixed(1))} t/s</b>` : null,
        serving ? 'serving' : 'adapter',
      ].filter(Boolean).join(' · '),
      open: MC.isOpen('vllm', id),
    };
  };

  const view = MC.viewOf(typeof layout === 'object' ? layout : null, 'vllm');
  MC.syncSeg('vllm');
  if (view === 'list') {
    host.className = '';
    host.innerHTML = `<div class="mc-listwrap"><div class="mc-list">${MC.rowHeader(MC.BENCH_LABELS.offline, '', 'Benchmark results — not live throughput')}${models.map(id => MC.row(descriptor(id))).join('')}</div></div>`;
  } else {
    const compactView = view === 'compact';
    host.className = 'mc-grid' + (compactView ? ' mc-compactgrid' : '');
    host.innerHTML = models.map(id => compactView ? MC.compact(descriptor(id)) : MC.card(descriptor(id))).join('');
  }

  MC.bindContainer(host, 'vllm', () => renderVllmModelCards(_vllmLastModels || [], _vllmLastActive));
  if (!host._actBound) {
    host._actBound = true;
    host.addEventListener('click', ev => {
      const btn = ev.target.closest('button[data-vllmact]');
      if (!btn) return;
      const act = btn.dataset.vllmact;
      const agent = (typeof _selectedAgent === 'function' && _selectedAgent('vllm')) || (typeof toolsDefaultAgentFor === 'function' && toolsDefaultAgentFor('vllm')) || null;
      const id = btn.dataset.id || null;
      if (act === 'bench')         { MC.closeMenus(); toolsDeepLink('benchmark', id, { provider: 'vllm', agent, mode: 'offline' }); }
      else if (act === 'autotune') { MC.closeMenus(); toolsDeepLink('autotune', id, { provider: 'vllm', agent }); }
    });
  }
}

// Wire the vLLM view segment once at load.
if (typeof MC !== 'undefined' && document.getElementById('vllmMcSeg')) {
  MC.initToolbar('vllm', { segId: 'vllmMcSeg', render: () => renderVllmModelCards(_vllmLastModels || [], _vllmLastActive) });
}

async function vllmServerAction(action) {
  const _prompts = {
    stop:    { title: 'Stop the vLLM server?',    body: 'Any active inference will be interrupted.', label: 'Stop' },
    restart: { title: 'Restart the vLLM server?', body: 'Any active inference will be interrupted; the model reloads from scratch.', label: 'Restart' },
  };
  if (_prompts[action]) {
    const p = _prompts[action];
    const ok = await _themedConfirm({
      title: p.title, bodyHtml: p.body, confirmLabel: p.label, cancelLabel: 'Cancel',
    });
    if (!ok) return;
  }
  const statusEl = document.getElementById('vllmCtrlStatus');
  statusEl.style.color = 'var(--warn-text)';
  statusEl.textContent = action === 'status' ? 'Checking...' : `${action.charAt(0).toUpperCase() + action.slice(1).replace(/op$/, 'opp')}ing...`;
  try {
    const r = await fetch(`/api/vllm/server/${action}`, {
      method: action === 'status' ? 'GET' : 'POST'
    }).then(r => r.json());
    statusEl.style.color = r.ok ? 'var(--good-text)' : 'var(--bad-text)';
    statusEl.textContent = r.output?.trim().split('\n')[0] || (r.ok ? 'OK' : 'failed');
    if (!r.ok) _toastErr(String(r.error || r.detail || r.output || `The vLLM server ${action} failed.`));
    if (_vllmLogOpen && r.output) {
      const box = document.getElementById('vllmLogBox');
      if (box) { box.textContent = r.output; box.scrollTop = box.scrollHeight; }
    }
    if (action !== 'status') setTimeout(fetchVllmMetrics, 2000);
  } catch (e) {
    statusEl.style.color = 'var(--bad-text)';
    statusEl.textContent = 'failed';
    _toastErr(String(e));
  }
  setTimeout(() => { statusEl.textContent = ''; statusEl.style.color = 'var(--fg-dim)'; }, 12000);
}

// ---------------------------------------------------------------------------
// Journal log panel — polled tail like the LMS log (#115 view-gating applies).
// ---------------------------------------------------------------------------
let _vllmLogOpen  = false;
let _vllmLogTimer = null;

function startVllmLogRefresh() {
  fetchVllmLog();
  if (_vllmLogTimer) clearInterval(_vllmLogTimer);
  _vllmLogTimer = LivePause.every(fetchVllmLog, 8000);
}
function stopVllmLogRefresh() {
  if (_vllmLogTimer) {
    clearInterval(_vllmLogTimer);
    _vllmLogTimer = null;
  }
}

function toggleVllmLog() {
  const panel = document.getElementById('vllmLogPanel');
  _vllmLogOpen = !_vllmLogOpen;
  panel.style.display = _vllmLogOpen ? '' : 'none';
  if (_vllmLogOpen) startVllmLogRefresh();
  else stopVllmLogRefresh();
}

async function fetchVllmLog() {
  if (!_vllmLogViewActive()) return;
  const box = document.getElementById('vllmLogBox');
  if (!box) return;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  try {
    const r = await fetch('/api/vllm/server/log').then(r => r.json());
    const lines = r.lines || [];
    const text  = lines.length ? lines.join('\n') : (r.error || '(no journal lines found)');
    if (box.textContent !== text) {
      box.textContent = text;
      if (atBottom || box.textContent === '') box.scrollTop = box.scrollHeight;
    }
  } catch (e) {
    box.textContent = 'Error: ' + e;
  }
}

// Open the current vLLM log in a standalone window (mirror popOutLmsLog).
function popOutVllmLog() {
  const box = document.getElementById('vllmLogBox');
  const content = box ? box.textContent : '';
  const win = window.open('', 'vllmlog', 'width=900,height=600,resizable=yes,scrollbars=yes,toolbar=no,menubar=no');
  if (!win) { _toastErr('Pop-out blocked — allow pop-ups for this page.'); return; }
  win.document.write(`<!DOCTYPE html><html><head><title>vLLM Server Log</title>
  <style>*{box-sizing:border-box;margin:0;padding:0;}body{background:#0a0a0a;color:#8a8;font-family:monospace;font-size:0.88em;display:flex;flex-direction:column;height:100vh;}
  #toolbar{background:#0a0a0b;border-bottom:1px solid #232327;display:flex;align-items:center;gap:10px;padding:8px 12px;flex-shrink:0;}
  #toolbar span{color:#b4b4b9;font-size:0.85em;}#log{flex:1;overflow-y:auto;padding:12px;white-space:pre-wrap;word-break:break-all;}</style>
  </head><body><div id="toolbar"><span>vLLM Server Log</span></div>
  <div id="log">${content.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}</div>
  <script>document.getElementById('log').scrollTop=document.getElementById('log').scrollHeight;<\/script>
  </body></html>`);
}

function fullscreenVllmLog() {
  const box = document.getElementById('vllmLogBox');
  if (!box) return;
  if (box.requestFullscreen) box.requestFullscreen();
  else if (box.webkitRequestFullscreen) box.webkitRequestFullscreen();
}

// ---------------------------------------------------------------------------
// LoRA adapters (opt-in on the agent via VLLM_LORA_ENABLED)
// ---------------------------------------------------------------------------
async function _vllmLoraCall(path, body) {
  const statusEl = document.getElementById('vllmCtrlStatus');
  statusEl.style.color = 'var(--warn-text)';
  statusEl.textContent = 'Working…';
  try {
    const r = await fetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(r => r.json());
    statusEl.style.color = r.ok ? 'var(--good-text)' : 'var(--bad-text)';
    statusEl.textContent = r.ok ? '✓ done' : 'failed';
    if (!r.ok) _toastErr(String(r.error || r.detail || r.output || `HTTP ${r.status || '?'}`));
    if (r.ok) setTimeout(fetchVllmMetrics, 2000);
  } catch (e) {
    statusEl.style.color = 'var(--bad-text)';
    statusEl.textContent = 'failed';
    _toastErr(String(e));
  }
  setTimeout(() => { statusEl.textContent = ''; statusEl.style.color = 'var(--fg-dim)'; }, 12000);
}

function vllmLoraLoad() {
  const name = document.getElementById('vllmLoraName')?.value.trim();
  const path = document.getElementById('vllmLoraPath')?.value.trim();
  if (!name || !path) {
    const statusEl = document.getElementById('vllmCtrlStatus');
    if (statusEl) { statusEl.style.color = 'var(--bad-text)'; statusEl.textContent = 'adapter name and path required'; }
    return;
  }
  _vllmLoraCall('/api/vllm/lora/load', { lora_name: name, lora_path: path });
}

function vllmLoraUnload() {
  const name = document.getElementById('vllmLoraName')?.value.trim();
  if (!name) {
    const statusEl = document.getElementById('vllmCtrlStatus');
    if (statusEl) { statusEl.style.color = 'var(--bad-text)'; statusEl.textContent = 'adapter name required'; }
    return;
  }
  _vllmLoraCall('/api/vllm/lora/unload', { lora_name: name });
}
