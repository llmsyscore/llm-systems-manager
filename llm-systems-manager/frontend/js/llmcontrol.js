// ─── region 1: assembled from index.html post-F3 lines 1398-1550 ────────────
// ---------------------------------------------------------------------------
// Server Config modal
// ---------------------------------------------------------------------------
const _SVC_ARG_DESCS = {
  '--threads':             'CPU threads for inference',
  '--timeout':             'Request timeout (seconds)',
  '--log-file':            'Path to log output file',
  '--kv-unified':          'Use unified KV cache across parallel slots',
  '--sleep-idle-seconds':  'Seconds idle before server enters sleep mode',
  '--host':                'Bind address (0.0.0.0 = all interfaces)',
  '--port':                'Listen port',
  '--parallel':            'Max parallel inference slots',
  '--models-max':          'Max models loaded simultaneously',
  '--mlock':               'Lock model weights in RAM (prevents swap)',
  '--load-mode':           'Model loading mode (auto/none/mmap/mlock/mmap+mlock/dio)',
  '--models-preset':       'Path to model config INI file',
  '--metrics':             'Enable /metrics Prometheus endpoint',
  '--flash-attn':          'Enable flash attention (faster, less VRAM)',
  '--n-gpu-layers':        'GPU layers to offload (-1 = all)',
  '--ctx-size':            'Context window size (tokens)',
  '--batch-size':          'Logical batch size for prompt processing',
  '--ubatch-size':         'Physical max batch size',
  '--cache-type-k':        'KV cache quantization type for K',
  '--cache-type-v':        'KV cache quantization type for V',
  '--perf':                'Enable internal libllama performance timings',
};

let _svcBinary = '';
let _svcArgs   = [];
let _svcLocked = false;

// Called by rendered inputs — updates _svcArgs without relying on closured index
function _svcArgVal(i, val) { if (_svcArgs[i]) _svcArgs[i].value = val; }

function _renderSvcArgs() {
  const el = document.getElementById('svcArgList');
  if (!el) return;
  if (!_svcArgs.length) {
    el.innerHTML = '<div style="color:var(--fg-dim);font-size:0.82em;padding:8px 0;">No arguments.</div>';
    return;
  }
  // Build rows using DOM so no innerHTML attribute-injection issues
  el.innerHTML = '';
  _svcArgs.forEach((a, i) => {
    const desc = _svcRows.desc(i) || _SVC_ARG_DESCS[a.flag] || '';
    const row = document.createElement('div');
    row.className = 'svcarg-row';
    const info = document.createElement('div');
    info.innerHTML = `<div class="svcarg-flag${a.positional ? ' no-flag' : ''}">${_esc(_svcRows.label(a))}</div><div class="svcarg-desc">${_esc(desc)}</div>`;
    const valWrap = document.createElement('div');
    if (a.positional || a._hidden != null) {
      valWrap.appendChild(_svcRows.input(a));
    } else if (a.bool) {
      valWrap.innerHTML = `<span class="mc-toggle on" style="pointer-events:none;"><span class="track"></span><span class="tlbl">flag only</span></span>`;
    } else {
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.className = 'svcarg-val';
      inp.value = a.value ?? '';
      inp.placeholder = 'value';
      inp.readOnly = _svcLocked;
      inp.addEventListener('input', () => { if (_svcArgs[i]) _svcArgs[i].value = inp.value; });
      valWrap.appendChild(inp);
    }
    if (_svcLocked) { row.append(info, valWrap); el.appendChild(row); return; }
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'svcarg-del';
    del.title = 'Remove';
    del.textContent = '✕';
    del.addEventListener('click', () => _svcDelArg(i));
    row.append(info, valWrap, del);
    el.appendChild(row);
  });
}

function _svcDelArg(i) {
  _svcRows.remove(i);
  _renderSvcArgs();
}

function svcAddArg() {
  const flag = document.getElementById('svcAddFlag').value.trim();
  if (!flag || !flag.startsWith('-')) {
    document.getElementById('svcConfigStatus').textContent = 'Flag must start with -';
    return;
  }
  const isBool = document.getElementById('svcAddBool').checked;
  const val    = document.getElementById('svcAddVal').value.trim();
  _svcArgs.push({ flag, value: isBool ? null : val, bool: isBool });
  document.getElementById('svcAddFlag').value = '';
  document.getElementById('svcAddVal').value  = '';
  document.getElementById('svcAddBool').checked = false;
  document.getElementById('svcConfigStatus').textContent = '';
  _renderSvcArgs();
}

// Parse a JSON response safely — surfaces the actual HTTP status and body
// when the server returns HTML or other non-JSON (e.g. Flask 500 page).
// Safari's native .json() throws an opaque "The string did not match the
// expected pattern" for non-JSON bodies; this makes the real error visible.
async function _jsonOrThrow(resp) {
  const ct = resp.headers.get('Content-Type') || '';
  const text = await resp.text();
  if (!resp.ok) {
    // Try to extract readable message from HTML error page
    const short = text.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 200);
    throw new Error(`HTTP ${resp.status}: ${short || 'no body'}`);
  }
  if (!ct.toLowerCase().includes('json')) {
    throw new Error(`Non-JSON response (${ct || 'no content-type'}): ${text.slice(0, 200)}`);
  }
  try { return JSON.parse(text); }
  catch(e) { throw new Error(`Invalid JSON: ${text.slice(0, 200)}`); }
}

// Which provider the svcconfig modal is editing ('llama' | 'vllm').
let _svcProvider = 'llama';
function _svcConfigRoute() {
  return _svcProvider === 'vllm' ? '/api/vllm/server/svcconfig' : '/api/llm/server/svcconfig';
}

async function openServerConfig(provider) {
  const turn = _svcRows.next();
  _svcProvider = provider === 'vllm' ? 'vllm' : 'llama';
  const _svcTitle = document.getElementById('svcConfigTitle');
  if (_svcTitle) _svcTitle.textContent = (_svcProvider === 'vllm' ? 'vLLM' : 'llama-server') + ' Startup Config';
  const _stEl = document.getElementById('svcConfigStatus');
  _stEl.style.color = '';
  _stEl.textContent = 'Loading…';
  document.getElementById('svcArgList').innerHTML = '';
  document.getElementById('svcConfigBinary').textContent = '…';
  document.getElementById('svcConfigOverlay').classList.add('open');
  _svcRows.lock(true, '');
  try {
    const d = await _jsonOrThrow(await fetch(_svcConfigRoute()));
    if (!_svcRows.current(turn)) return;
    if (!d.ok) throw new Error(d.error);
    _svcBinary = d.binary;
    _svcArgs   = _svcRows.load(d.args || []);
    const fixed = d.editable === false;
    _svcRows.lock(fixed, fixed ? d.reason || 'This start command cannot be changed from the dashboard.' : '');
    document.getElementById('svcConfigBinary').textContent = _svcBinary;
    _stEl.textContent = d.source === 'drop-in'
      ? "Edits go to a small extra settings file; the package's service file is left alone." : '';
    _renderSvcArgs();
  } catch(e) {
    if (!_svcRows.current(turn)) return;
    console.error('openServerConfig failed:', e);
    document.getElementById('svcConfigBinary').textContent = '';
    _stEl.style.color = 'var(--bad-text)';
    _stEl.textContent = 'Error: ' + e.message;
  }
}

// Server config rows: values without a flag, hidden keys, and the read-only state of the dialog.
const _svcRows = (function () {
  const MASK = '********';
  let turns = 0;
  // Numbers each opening of the dialog, so a late reply to an earlier one can be dropped.
  function next() { return ++turns; }
  function now() { return turns; }
  function current(turn) { return turn === turns; }
  const name = a => (a.positional ? '' : String(a.flag || '').split('=')[0]);
  // Copies the agent's rows; _hidden holds what stands in front of a hidden vLLM key in its row.
  function load(args) {
    return args.map(a => {
      const text = _text(a), hidden = _svcProvider === 'vllm' && (text === MASK || (_inFlag(a) && text.endsWith('=' + MASK)));
      return hidden ? { ...a, _hidden: text.slice(0, -MASK.length) } : { ...a };
    });
  }
  const _inFlag = a => !!a.positional || !!a.bool;
  const _text = a => String((_inFlag(a) ? a.flag : a.value) ?? '');
  function _set(a, text) { if (_inFlag(a)) a.flag = text; else a.value = text; }
  function owner(i) {
    for (let j = i - 1; j >= 0; j--) if (!_svcArgs[j].positional) return name(_svcArgs[j]);
    return '';
  }
  function label(a) { return a.positional ? 'Value, no flag' : a._hidden != null ? name(a) : a.flag; }
  function desc(i) {
    const a = _svcArgs[i], after = a.positional ? owner(i) : '';
    return [a.positional ? (after ? `Comes after ${after}` : 'Comes first in the start command') : '',
      a._hidden != null ? ((name(a) || owner(i)).replace(/_/g, '-') === '--api-key' ? 'Hidden API key' : 'Hidden value') + (_svcLocked ? '' : '. Leave blank to keep it.') : ''].filter(Boolean).join(' · ');
  }
  // Text box of a value without a flag or a hidden key; a blank key box keeps the stored key.
  function input(a) {
    const inp = document.createElement('input'), secret = a._hidden != null;
    inp.type = secret ? 'password' : 'text';
    inp.className = 'svcarg-val';
    inp.readOnly = _svcLocked;
    inp.placeholder = secret ? 'Hidden' : 'value';
    if (secret) inp.autocomplete = 'new-password';
    const cur = _text(a);
    inp.value = !secret ? cur : cur === a._hidden + MASK ? '' : cur.slice(a._hidden.length);
    inp.addEventListener('input', () => _set(a, secret ? a._hidden + (inp.value || MASK) : inp.value));
    return inp;
  }
  // Removes a row and marks the flagless values right under a removed flag.
  function remove(i) {
    const gone = _svcArgs[i];
    if (!gone.positional) {
      for (let j = i + 1; j < _svcArgs.length && _svcArgs[j].positional; j++) _svcArgs[j]._from = _svcArgs[j]._from || name(gone);
    }
    _svcArgs.splice(i, 1);
    _notice(_warning());
  }
  // Names the values that lost their flag and the flag they now follow; '' when there are none.
  function _warning() {
    const groups = new Map();
    _svcArgs.forEach((a, i) => {
      if (!a._from) return;
      const key = a._from + '\n' + owner(i);
      if (!groups.has(key)) groups.set(key, { from: a._from, to: owner(i), values: [] });
      groups.get(key).values.push(a._hidden != null ? 'hidden value' : a.flag);
    });
    return [...groups.values()].map(g => `You removed ${g.from}. The values under it (${g.values.join(', ')}) now belong to ${g.to || 'the start of the command'}. Remove them too before you save, unless you want that.`).join(' ');
  }
  function _notice(text) {
    const el = document.getElementById('svcConfigNotice');
    if (!el) return;
    el.textContent = text;
    el.style.display = text ? '' : 'none';
  }
  // Read-only hides everything that changes the command; text is shown above the rows.
  function lock(on, text) {
    _svcLocked = on;
    const panel = document.querySelector('#svcConfigOverlay .svcconfig-panel'), close = document.getElementById('svcConfigCancel');
    if (panel) panel.classList.toggle('svc-readonly', on);
    if (close) close.textContent = on ? 'Close' : 'Cancel';
    _notice(text);
  }
  // Why the rows cannot be saved; '' when they can.
  function problem() {
    return _svcArgs.some(a => a.positional && (!a.flag.trim() || a.flag.startsWith('-')))
      ? 'A value without a flag cannot be blank or start with -. Remove the row, or add a flag below.' : '';
  }
  // Rows as the agent expects them, without the dialog's own marks.
  function payload() { return _svcArgs.map(({ _hidden, _from, ...a }) => a); }
  // Hides typed keys again and drops the warning once the agent has saved the rows.
  function saved() {
    _svcArgs.forEach(a => { if (a._hidden != null) _set(a, a._hidden + MASK); delete a._from; });
    _notice('');
    _renderSvcArgs();
  }
  return { next, now, current, load, label, desc, input, remove, lock, problem, payload, saved };
})();

function closeSvcConfig() {
  document.getElementById('svcConfigOverlay').classList.remove('open');
}

async function saveSvcConfig(doRestart) {
  const statusEl = document.getElementById('svcConfigStatus');
  if (_svcLocked) return;
  const problem = _svcRows.problem();
  if (problem) { statusEl.style.color = 'var(--bad-text)'; statusEl.textContent = problem; return; }
  statusEl.style.color = 'var(--warn-text)';
  statusEl.textContent = doRestart ? 'Saving and restarting…' : 'Saving…';
  const turn = _svcRows.now(), provider = _svcProvider;
  try {
    const resp = await fetch(_svcConfigRoute(), {
      method:  'POST',
      headers: {'Content-Type': 'application/json'},
      body:    JSON.stringify({ binary: _svcBinary, args: _svcRows.payload(), restart: doRestart }),
    });
    const text = await resp.text();
    let r = null;
    try { r = JSON.parse(text); } catch (_) {}
    if (!r || typeof r !== 'object') throw new Error(`HTTP ${resp.status}: ${text.replace(/<[^>]+>/g, ' ').trim().slice(0, 200) || 'no body'}`);
    if (!resp.ok || !r.ok) throw new Error(String(r.error || r.detail || `HTTP ${resp.status}`));
    if (_svcRows.current(turn)) {
      _svcRows.saved();
      statusEl.style.color = 'var(--good-text)';
      statusEl.textContent = doRestart ? '✓ Saved and restarted.' : '✓ Saved. daemon-reload complete.';
    }
    if (doRestart) setTimeout(() => {
      if (provider === 'vllm') { if (typeof fetchVllmMetrics === 'function') fetchVllmMetrics(); }
      else { pollServerState(); fetchMetrics(); }
    }, 4000);
  } catch(e) {
    console.error('saveSvcConfig failed:', e);
    if (_svcRows.current(turn)) {
      statusEl.style.color = 'var(--bad-text)';
      statusEl.textContent = 'Error: ' + e.message;
    }
    _toastErr(e.message);
  }
}

// ─── region 2: assembled from index.html post-F3 lines 1555-1603 ────────────
// ---------------------------------------------------------------------------
// Llama Server Control
// ---------------------------------------------------------------------------
let _logEventSrc   = null;
let _logPanelOpen  = false;

async function serverAction(action) {
  const labels = { start: 'Start', stop: 'Stop', restart: 'Restart' };
  const warnings = {
    start:   { title: 'Start the llama server?',   body: '' },
    stop:    { title: 'Stop the llama server?',    body: 'Any active inference will be interrupted.' },
    restart: { title: 'Restart the llama server?', body: 'Any active inference will be interrupted.' },
  };
  const w = warnings[action] || { title: `${labels[action]} server?`, body: '' };
  const ok = await _themedConfirm({
    title:        w.title,
    bodyHtml:     w.body,
    confirmLabel: labels[action] || 'OK',
    cancelLabel:  'Cancel',
  });
  if (!ok) return;
  const statusEl = document.getElementById('serverCtrlStatus');
  statusEl.style.color = 'var(--warn-text)';
  statusEl.textContent = `${action.charAt(0).toUpperCase() + action.slice(1).replace(/op$/, 'opp')}ing...`;

  try {
    const r = await fetch(`/api/llm/server/${action}`, {method: 'POST'}).then(r => r.json());
    if (r.ok) {
      statusEl.style.color = 'var(--good-text)';
      statusEl.textContent = `✓ ${action.charAt(0).toUpperCase() + action.slice(1)} successful`;
      // Refresh model cards after a moment for restart/start
      if (action !== 'stop') {
        setTimeout(() => refreshLLMTab(), 3000);
      } else {
        setTimeout(() => refreshLLMTab(), 1000);
      }
    } else {
      statusEl.style.color = 'var(--bad-text)';
      statusEl.textContent = `✗ ${r.error || 'failed'}`;
    }
  } catch(e) {
    statusEl.style.color = 'var(--bad-text)';
    statusEl.textContent = `✗ ${e}`;
  }

  // Clear status after 8 seconds
  setTimeout(() => { statusEl.textContent = ''; }, 8000);
}


// ─── region 3: assembled from index.html post-F3 lines 1607-1807 ────────────

async function serverStatus() {
  const statusEl = document.getElementById('serverCtrlStatus');
  statusEl.style.color = 'var(--fg-muted)';
  statusEl.textContent = 'Checking...';
  try {
    const r = await fetch('/api/llm/server/status').then(r => r.json());
    // Pause the live log stream — otherwise new lines keep appending and
    // scroll the status output out of view almost immediately.
    stopLogStream();
    const panel = document.getElementById('serverLogPanel');
    const box   = document.getElementById('serverLogBox');
    panel.style.display = '';
    _logPanelOpen = true;
    box.textContent =
      `── systemctl status ${r.mode && r.mode.unit ? r.mode.unit : 'llama_server'} ─────────────────────────────────\n` +
      (r.output || r.error || '(no output)') +
      `\n\n── log stream paused — click ↺ Refresh to resume ──`;
    box.scrollTop = 0;
    statusEl.textContent = '';
  } catch(e) {
    statusEl.style.color = 'var(--bad-text)';
    statusEl.textContent = `✗ ${e}`;
  }
}

async function serverWake() {
  const statusEl = document.getElementById('serverCtrlStatus');
  const btn = document.getElementById('llamaBtnWake');
  statusEl.style.color = 'var(--fg-muted)';
  statusEl.textContent = 'Waking llama-server…';
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/llm/server/wake', {method:'POST'}).then(r => r.json());
    if (r.ok) {
      statusEl.style.color = 'var(--good-text)';
      statusEl.textContent = `✓ wake request acknowledged (HTTP ${r.status ?? 200})`;
    } else {
      statusEl.style.color = 'var(--bad-text)';
      statusEl.textContent = `✗ wake failed: ${r.error || `HTTP ${r.status}`}`;
    }
  } catch(e) {
    statusEl.style.color = 'var(--bad-text)';
    statusEl.textContent = `✗ ${e}`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

// Short "what was read back" phrase for the perf-mode status line.
function _perfReadbackWords(p) {
  const checks = Array.isArray(p.readback) ? p.readback.filter((c) => c && c.actual != null) : [];
  if (checks.length) return checks.map((c) => `${c.label} ${c.actual}`).join(', ');
  return p.governor ? `governor ${p.governor}` : 'nothing to read back';
}

// Toast when the toaster is loaded; else the inline status span (test harness / stripped pages).
function _perfNotify(statusEl, severity, text) {
  if (typeof window.showToast === 'function') {
    window.showToast('Power mode', text, severity, false, null, 'alert', null, null, 6000);
    if (statusEl) statusEl.textContent = '';
    return;
  }
  if (!statusEl) return;
  statusEl.style.color = severity === 'error' ? 'var(--bad-text)' : (severity === 'warning' ? 'var(--warn-text)' : 'var(--good-text)');
  statusEl.textContent = text;
}

async function serverPerfMode(mode) {
  const statusEl = document.getElementById('serverCtrlStatus');
  const btnIds = {performance:'llamaBtnPerfPerformance', powersave:'llamaBtnPerfPowersave',
                  auto:'llamaBtnPerfAuto'};
  const btn = document.getElementById(btnIds[mode]);
  if (statusEl) {
    statusEl.style.color = 'var(--fg-muted)';
    statusEl.textContent = mode === 'auto'
      ? 'Releasing the manual hold…' : `Switching agent host to ${mode}…`;
  }
  if (btn) btn.disabled = true;
  try {
    // Pin the picker's llama agent so the pool never round-robins the hold.
    const sel = (typeof _selectedAgent === 'function') ? _selectedAgent('llama') : null;
    const url = '/api/benchmark/perf-mode' + (sel ? '?agent=' + encodeURIComponent(sel) : '');
    const r = await fetch(url, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({mode}),
    }).then(r => r.json());
    // Arbiter snapshot keys arrive at the top level on the agent's reply.
    const p = r.power || r;
    if (r.ok && p.outcome === 'skipped') {
      _perfNotify(statusEl, 'warning', `↺ ${mode} outranked by an active hold (${p.owner || 'job'})`);
    } else if (r.ok && p.outcome === 'deferred') {
      _perfNotify(statusEl, 'warning', `↺ ${mode} accepted · deferred (rate-capped) · applied ${p.applied || '—'}`);
    } else if (r.ok) {
      const verified = p.outcome === 'verified' ? ''
        : (p.outcome === 'applied_unverifiable'
            ? ` · unverifiable (${_perfReadbackWords(p)})`
            : '');
      _perfNotify(statusEl, 'success', mode === 'auto'
        ? `✓ policy control restored (applied ${p.applied || '—'})`
        : `✓ ${mode} held by ${p.owner || 'manual'} · applied ${p.applied || '—'}${verified}`);
    } else {
      _perfNotify(statusEl, 'error', `✗ perf-mode ${mode} failed: ${r.error || 'unknown'}`);
    }
  } catch(e) {
    _perfNotify(statusEl, 'error', `✗ ${e}`);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// Drag-to-resize log box
(function() {
  let dragging = false, startY = 0, startH = 0, activeBox = null, activeXtermKey = null;
  function _attachHandle(handle, box) {
    if (!handle || !box) return;
    handle.addEventListener('mousedown', e => {
      dragging = true; activeBox = box;
      activeXtermKey = handle.dataset.fitXterm || null;
      startY = e.clientY; startH = box.offsetHeight;
      document.body.style.userSelect = 'none';
      e.preventDefault();
    });
  }
  function _fitXterm(key) {
    // xterm.js' FitAddon recomputes cols/rows from the mount's pixel
    // dimensions — call it after we change height so the terminal grid
    // actually fills the new space.
    try {
      if (key === 'llama' && typeof _termFit !== 'undefined' && _termFit) _termFit.fit();
      else if (key === 'lms' && typeof _lmsTermFit !== 'undefined' && _lmsTermFit) _lmsTermFit.fit();
      else if (key === 'vllm' && typeof _vllmTermFit !== 'undefined' && _vllmTermFit) _vllmTermFit.fit();
    } catch (_) {}
  }
  function _restoreHeights() {
    const saved = (typeof layout === 'object' && layout && layout.logHeights) || {};
    Object.entries(saved).forEach(([id, h]) => {
      const el = document.getElementById(id);
      if (el && Number(h) >= 80) el.style.height = Number(h) + 'px';
    });
  }
  function _persistHeight(box) {
    if (!box || !box.id || typeof layout !== 'object' || !layout) return;
    layout.logHeights = layout.logHeights || {};
    layout.logHeights[box.id] = box.offsetHeight;
    try { saveLayout(); } catch (_) {}
  }
  document.addEventListener('DOMContentLoaded', () => {
    _attachHandle(document.getElementById('logResizeHandle'),
                  document.getElementById('serverLogBox'));
    document.querySelectorAll('.dl-log-resize').forEach(h => {
      _attachHandle(h, document.getElementById(h.dataset.resizeTarget));
    });
    let tries = 0;
    const t = setInterval(() => {
      if ((typeof layout === 'object' && layout) || ++tries > 100) {
        clearInterval(t); _restoreHeights();
      }
    }, 100);
  });
  document.addEventListener('mousemove', e => {
    if (!dragging || !activeBox) return;
    const newH = Math.max(80, Math.min(window.innerHeight * 0.9, startH + (e.clientY - startY)));
    activeBox.style.height = newH + 'px';
    if (activeXtermKey) _fitXterm(activeXtermKey);
  });
  document.addEventListener('mouseup', () => {
    if (dragging && activeXtermKey) _fitXterm(activeXtermKey);
    if (dragging && activeBox) _persistHeight(activeBox);
    dragging = false; activeBox = null; activeXtermKey = null;
    document.body.style.userSelect = '';
  });
})();
// ---------------------------------------------------------------------------
// Model card performance snapshot — updates every 60s when LLM tab is open
// ---------------------------------------------------------------------------
let _perfTimer    = null;
let _cardPollTimer = null;

// True when the LLM Control llama.cpp sub-tab is the active view — the only
// place the model cards live. Gates the 5s model poll so it doesn't hit
// /api/llm/models from the LM Studio sub-tab (issue #120).
function _llamaCtrlViewActive() {
  return _activeTab === 'llm' && _subTabState && _subTabState['llm'] === 'llamacpp';
}

function _pollModelCards() {
  // Only refresh model status — not full config reload
  if (!_llamaCtrlViewActive()) return;
  fetch('/api/llm/models').then(r => r.json()).then(mr => {
    const newModels = mr.data || [];
    // Check if any status changed
    const changed = newModels.some((m, i) => {
      const old = (_llmModels || []).find(o => o.id === m.id);
      return !old || old.status?.value !== m.status?.value;
    });
    if (changed) {
      _llmModels = newModels;
      renderModelCards();
      setTimeout(_updateModelPerf, 100);
    }
  }).catch(() => {});
}

// Last-known perf values (gen/ppt/ts) for the card with this safeModelId,
// or dashes when the active llama model doesn't match (suffix like "(sleeping)" stripped).
function _llamaPerfSeed(safeModelId) {
  const ll = window._latestMetric && window._latestMetric.llama;
  if (!ll || !ll.model || ll.sleeping) return { gen: '—', ppt: '—', ts: '' };
  const safeId = ll.model.replace(/\s*\([^)]+\)$/, '').trim().replace(/[^a-z0-9]/gi, '_');
  if (safeId !== safeModelId) return { gen: '—', ppt: '—', ts: '' };
  return {
    gen: ll.tokens_per_second        != null ? ll.tokens_per_second.toFixed(1)        : '—',
    ppt: ll.prompt_tokens_per_second != null ? ll.prompt_tokens_per_second.toFixed(1) : '—',
    ts:  new Date().toLocaleTimeString(),
  };
}

function _updateModelPerf() {
  if (document.getElementById('llmTab').style.display === 'none') return;
  const ll = window._latestMetric && window._latestMetric.llama;
  if (!ll || !ll.model || ll.sleeping) return;
  const safeId = ll.model.replace(/\s*\([^)]+\)$/, '').trim().replace(/[^a-z0-9]/gi, '_');
  const genEl = document.getElementById(`perf-gen-${safeId}`);
  if (!genEl) return; // card not rendered yet (still loading)
  const seed = _llamaPerfSeed(safeId);
  const pptEl = document.getElementById(`perf-ppt-${safeId}`);
  const tsEl  = document.getElementById(`perf-ts-${safeId}`);
  genEl.textContent = seed.gen;
  pptEl && (pptEl.textContent = seed.ppt);
  tsEl  && (tsEl.textContent  = seed.ts);
}

function startPerfRefresh() {
  if (_perfTimer) clearInterval(_perfTimer);
  if (_cardPollTimer) clearInterval(_cardPollTimer);
  _updateModelPerf();
  _perfTimer     = LivePause.every(_updateModelPerf, 30000);
  _cardPollTimer = LivePause.every(_pollModelCards, 5000);
}

function stopPerfRefresh() {
  if (_perfTimer)     { clearInterval(_perfTimer);     _perfTimer     = null; }
  if (_cardPollTimer) { clearInterval(_cardPollTimer); _cardPollTimer = null; }
}

let _llmSectionsInited = false;

function _initLLMSections() {
  if (_llmSectionsInited) return;
  _llmSectionsInited = true;

  // Section open/collapse defaults are owned by LLMSections (#767).
  // Open server log panel
  const panel = document.getElementById('serverLogPanel');
  if (panel) {
    panel.style.display = '';
    _logPanelOpen = true;
    startLogStream();
  }
}

let _cacheListedOnce = false;
function toggleSection(id) {
  const sec = document.getElementById(id);
  sec.classList.toggle('collapsed');
  if (typeof LLMSections !== 'undefined') LLMSections.noteToggle(id);
  if (id === 'secDownload' && !sec.classList.contains('collapsed') && !_cacheListedOnce) {
    _cacheListedOnce = true;
    if (typeof loadCacheList === 'function') loadCacheList();
  }
}

