
// ---------------------------------------------------------------------------
// LLM Control
// ---------------------------------------------------------------------------
let _llmModels        = [];   // from /v1/models
let _llmConfig        = {};   // from config.ini
let _llamaActiveSlots = 0;    // current active_slots from llama metrics (drives card color)
let _editingId   = null; // current model being edited (null = new)
let _editorIsDownload = false; // true when editor was opened via addDownloadedModel
let _dlLastRepo  = '';   // last downloaded repo for "add to config"
let _dlLastQuant = '';   // last quant filter used for download
let _dlEventSrc  = null;

let _llmAliases = {};   // model_id → friendly display name (manager-side, UI-only)
let _llmProfiles = {};   // model_id -> {active, profiles:{name:values}}

async function refreshLLMTab() {
  try {
    const [mr, cr, ar] = await Promise.all([
      fetch('/api/llm/models').then(r => r.json()),
      fetch('/api/llm/config').then(r => r.json()),
      fetch('/api/llm/aliases').then(r => r.json()).catch(() => ({})),
      // Refresh per-agent benchmark badges for the selected agent on switch.
      (typeof loadBenchmarkData === 'function' ? loadBenchmarkData() : Promise.resolve()),
    ]);
    _llmModels = mr.data || [];
    _llamaMode.setExtra(mr.extra);
    _llmConfig = cr;
    _llmAliases = (ar && typeof ar === 'object') ? ar : {};
    try {
      _llmProfiles = await fetch('/api/llm/profiles').then(r => r.json()) || {};
    } catch (_) { _llmProfiles = {}; }
    // Seed a "default" profile (from current config) for any RENDERED model that
    // has none yet — keyed off the config-id set the cards use, not the live
    // model list, so configured-but-offline models still get controls (#118).
    const _cfgIds = Object.keys(_llmConfig || {}).filter(k => k !== '*' && k !== '__DEFAULTS__');
    const _toSeed = _cfgIds.filter(id => !_llmProfiles[id]);
    await Promise.all(_toSeed.map(async id => {
      try {
        const r = await fetch('/api/llm/profiles/' + encodeURIComponent(id) + '/save', {
          method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({ name: 'default', values: _llmConfig[id] || {}, make_active: true }),
        }).then(r => r.json());
        if (r.ok) _llmProfiles[id] = r.model;
      } catch (_) {}
    }));
    renderModelCards();
    setTimeout(_updateModelPerf, 100);
    if (typeof _cacheListedOnce !== 'undefined' && !_cacheListedOnce) {
      _cacheListedOnce = true;
      loadCacheList();
    }
  } catch(e) { console.error('LLM tab refresh error:', e); }
}

function statusPill(status) {
  const s = (status?.value || 'unloaded').toLowerCase();
  const label = s.charAt(0).toUpperCase() + s.slice(1);
  const MOD_MAP = {
    loaded: 'ok', ready: 'ok',
    loading: 'warn',
    sleeping: 'note',
    unloaded: 'muted', idle: 'muted', 'idle-loaded': 'muted',
  };
  const mod = MOD_MAP[s] || 'muted';
  return `<span class="status status--${mod}"><span class="status__dot"></span>${label}</span>`;
}

function shortName(id) {
  const parts = id.split('/');
  return parts[parts.length - 1];
}

// Pop out a log <div> into a full-viewport themed overlay. We move the
// actual DOM node so every existing 'log.textContent += ...' streamer
// keeps writing into it live; on close the node is restored to its
// original parent at its original position, with its original inline
// style intact.
function popoutLog(logId, title) {
  const log = document.getElementById(logId);
  if (!log || log.dataset.popped === '1') return;
  const origParent  = log.parentNode;
  const origNext    = log.nextSibling;
  const origStyle   = log.getAttribute('style') || '';

  const overlay = document.createElement('div');
  overlay.className = 'log-popped';
  const frame = document.createElement('div');
  frame.className = 'log-popped-frame';
  const toolbar = document.createElement('div');
  toolbar.className = 'log-toolbar';
  const titleEl = document.createElement('span');
  titleEl.className = 'log-popped-title';
  titleEl.textContent = title || logId;
  const closeBtn = document.createElement('button');
  closeBtn.className = 'btn-log';
  closeBtn.textContent = '⤺ Close';
  toolbar.appendChild(titleEl);
  toolbar.appendChild(closeBtn);
  frame.appendChild(toolbar);
  frame.appendChild(log);
  overlay.appendChild(frame);
  document.body.appendChild(overlay);

  log.dataset.popped = '1';
  // Size to content: max-width/max-height let the browser shrink the
  // pre-wrap log to the longest line + line-count instead of forcing the
  // overlay frame to fill the viewport. The min-height keeps short
  // outputs from collapsing to a one-liner.
  log.style.cssText = 'width:auto;height:auto;max-width:92vw;max-height:calc(92vh - 50px);min-height:120px;resize:none;margin:0;border-radius:0;border:none;border-top:1px solid var(--border);overflow:auto;white-space:pre;word-break:normal;';
  log.scrollTop = log.scrollHeight;

  const restore = () => {
    document.removeEventListener('keydown', keyHandler);
    overlay.removeEventListener('click', backdropHandler);
    log.dataset.popped = '';
    log.setAttribute('style', origStyle);
    if (origNext) origParent.insertBefore(log, origNext);
    else          origParent.appendChild(log);
    overlay.remove();
  };
  const keyHandler      = (e) => { if (e.key === 'Escape') restore(); };
  const backdropHandler = (e) => { if (e.target === overlay) restore(); };
  closeBtn.addEventListener('click', restore);
  document.addEventListener('keydown', keyHandler);
  overlay.addEventListener('click', backdropHandler);
}

function aliasOrShort(id) {
  const a = (_llmAliases && _llmAliases[id] || '').trim();
  return a || shortName(id);
}

// Sanitizers for the two operator-supplied strings that hit the dashboard
// + config.ini. _esc()/adminEsc() already HTML-escape on render, but we
// also clamp the raw stored value: aliases never carry control chars or
// tags; Model IDs are restricted to the HF-repo charset so config.ini
// section names stay shell-safe and never collide with TOML special chars.
function _sanitizeAlias(s) {
  return String(s == null ? '' : s)
    .replace(/[\x00-\x1f\x7f<>]/g, '')   // strip control chars + angle brackets
    .trim()
    .slice(0, 80);
}
function _sanitizeModelId(s) {
  return String(s == null ? '' : s)
    .trim()
    .replace(/[^A-Za-z0-9._/:-]/g, '')
    .slice(0, 200);
}

const VALID_MODEL_SORTS = ['group_by_author', 'alphabetical', 'loaded_first'];
function _currentModelSort() {
  const v = (layout && layout.modelSort) || 'loaded_first';
  return VALID_MODEL_SORTS.includes(v) ? v : 'loaded_first';
}
function onModelSortChange(v) {
  if (!VALID_MODEL_SORTS.includes(v)) return;
  if (typeof layout !== 'object' || !layout) layout = {};
  layout.modelSort = v;
  try { saveLayout(); } catch (_) {}
  renderModelCards();
}

function _authorOf(modelId) {
  const i = String(modelId).indexOf('/');
  return i > 0 ? modelId.slice(0, i) : '(no author)';
}

function _statusRank(s) {
  // loaded first, then in-progress states, then everything else
  if (s === 'loaded')   return 0;
  if (s === 'sleeping') return 1;
  if (s === 'loading')  return 2;
  return 3;
}

function _buildSortedGroups(ids, sortMode, statusLookup, authorFn) {
  const _author = authorFn || _authorOf;
  const cmpAlpha = (a, b) => aliasOrShort(a).toLowerCase().localeCompare(aliasOrShort(b).toLowerCase());
  if (sortMode === 'alphabetical') {
    return [{ header: null, ids: [...ids].sort(cmpAlpha) }];
  }
  if (sortMode === 'loaded_first') {
    const sorted = [...ids].sort((a, b) => {
      const r = _statusRank(statusLookup[a]?.value || 'unloaded')
              - _statusRank(statusLookup[b]?.value || 'unloaded');
      if (r !== 0) return r;
      const auth = _author(a).toLowerCase().localeCompare(_author(b).toLowerCase());
      return auth !== 0 ? auth : cmpAlpha(a, b);
    });
    return [{ header: null, ids: sorted }];
  }
  // group_by_author (default)
  const groups = new Map();
  for (const id of ids) {
    const author = _author(id);
    if (!groups.has(author)) groups.set(author, []);
    groups.get(author).push(id);
  }
  const authors = [...groups.keys()].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  return authors.map(author => ({
    header: author,
    ids: groups.get(author).sort(cmpAlpha),
  }));
}

// LMS authors: raw IDs from /v1/models rarely carry a "vendor/" prefix
// (the format is typically "qwen3.5-9b@iq4_xs"). Fall back to the
// displayed name so an alias like "Bartowski / Qwen3.5-9B / IQ4_XS"
// still groups under Bartowski.
function _authorOfLms(id) {
  const raw = _authorOf(id);
  if (raw && raw !== '(no author)') return raw;
  const disp = aliasOrShort(id);
  const i = String(disp).indexOf('/');
  return i > 0 ? disp.slice(0, i).trim() : '(no author)';
}

// Value of a stored bench switch (e.g. '-c') — tolerates value/val key names.
function _llamaSwitchVal(switches, name) {
  const sw = (switches || []).find(s => s && [name, '-' + name, '--' + name].includes(s.flag));
  if (!sw) return null;
  return sw.value != null ? String(sw.value) : (sw.val != null ? String(sw.val) : null);
}

// Live-bench section (#893): newest live run for this model on the selected agent.
function _llamaLiveFor(modelId) {
  const r = (typeof _liveBenchData === 'object' && _liveBenchData) ? _liveBenchData[modelId] : null;
  if (!r || r.gen_tps == null) return null;
  const age = MC.age(r.ts);
  const title = ['Live benchmark against the running server — not live throughput',
    r.bench ? 'bench: ' + r.bench : null, r.hostname ? 'host: ' + r.hostname : null,
    age ? 'last run ' + age : null,
    r.wh_per_ktok != null ? Number(r.wh_per_ktok).toFixed(2) + ' Wh/1k' : null].filter(Boolean).join(' · ');
  const stats = [
    ...(r.ppt_tps != null ? [{ l: 'Prompt', v: Number(r.ppt_tps).toFixed(0), unit: 't/s' }] : []),
    { l: 'Gen', v: Number(r.gen_tps).toFixed(1), unit: 't/s' },
    ...(r.latency_s != null ? [{ l: 'Latency', v: Number(r.latency_s).toFixed(1), unit: 's' }] : []),
  ];
  return { stats, title, age, gen: Number(r.gen_tps).toFixed(1) };
}

// Benchmark freshness: age from the stored ts, stale when the configured
// context size no longer matches the one the benchmark ran with.
function _llamaFresh(modelId, cfg) {
  const b = _benchData[modelId];
  if (!b) return null;
  const benchCtx = _llamaSwitchVal(b.switches, 'c') || _llamaSwitchVal(b.switches, 'ctx-size');
  if (benchCtx != null && cfg['ctx-size'] != null && String(cfg['ctx-size']) !== benchCtx) {
    return { stale: true, staleTitle: 'Context size changed since this benchmark (ran at ' + benchCtx + ') — run a fresh one from the ⋯ menu' };
  }
  return null;
}

// #887: newest tune per model, keyed by model id; the route is scoped to the selected llama host.
var _llamaTuneStatus = {};
var _llamaTuneStatusTs = 0;
var _llamaTuneStatusHost = '';
async function _loadTuneStatus(force) {
  const now = Date.now();
  const host = (typeof _selectedAgent === 'function' && _selectedAgent('llama')) || '';
  if (!force && host === _llamaTuneStatusHost && now - _llamaTuneStatusTs < 60000) return;
  _llamaTuneStatusTs = now; _llamaTuneStatusHost = host;
  try {
    const d = await fetch('/api/llm/autotune/status' + (host ? '?agent_id=' + encodeURIComponent(host) : '')).then(r => r.json());
    const map = {};
    (d && d.items || []).forEach(i => {
      const existing = map[i.model_id];
      if (!existing) { map[i.model_id] = i; return; }
      const newT = Date.parse(i.ts || '');
      const oldT = Date.parse(existing.ts || '');
      if (!isNaN(newT) && (isNaN(oldT) || newT > oldT)) map[i.model_id] = i;
    });
    _llamaTuneStatus = map;
  } catch (e) {
    console.warn('autotune status failed:', e);
  }
}

function _llamaTuneFor(modelId) {
  const t = _llamaTuneStatus[modelId];
  if (!t) return null;
  const day = String(t.ts || '').slice(0, 10);
  if (t.stale === true) {
    const title = t.summary && t.summary.regressed
      ? 'Re-verify on llama.cpp ' + t.llama_build + ' ran slower than the tune — click to re-verify or re-tune'
      : 'Autotuned on llama.cpp ' + t.llama_build + ' · host now runs ' + t.current_build + ' — click to re-verify';
    return { stale: true, label: 'tuned · stale', act: 'reverify', title };
  }
  if (t.stale === false) {
    return { stale: false, label: 'tuned', act: 'autotune',
             title: 'Autotuned' + (t.llama_build ? ' on llama.cpp ' + t.llama_build : '') + (day ? ' (' + day + ')' : '') };
  }
  // stale == null: no build recorded for this tune — unknown, not fresh.
  return { stale: false, label: 'tuned', act: 'reverify',
           title: 'Autotuned' + (day ? ' (' + day + ')' : '') + ' · llama.cpp build unknown — re-verify to confirm' };
}

// <select> option text can't be truncated with CSS in every browser, so cap it here.
function _profShortName(n) {
  const s = String(n == null ? '' : n);
  return s.length > 18 ? s.slice(0, 17) + '\u2026' : s;
}

function _llamaProfileHtml(modelId) {
  const prof = _llmProfiles[modelId] || { active: '', profiles: {} };
  const profNames = Object.keys(prof.profiles || {});
  if (!profNames.length) return '';
  if (profNames.length === 1) {
    return `<span class="mc-profchip mc-prof-edit" role="button" tabindex="0" data-act="profile-rename" `
      + `data-id="${_esc(modelId)}" data-name="${_esc(prof.active)}" title="Click to rename this profile">${_esc(prof.active)}</span>`;
  }
  return `<span class="mc-profchip"><select data-act="profile-manage" data-id="${_esc(modelId)}" `
    + `data-active="${_esc(prof.active)}" title="Active config profile">`
    + profNames.map(n => `<option value="p:${_esc(n)}" title="${_esc(n)}" ${n === prof.active ? 'selected' : ''}>${_esc(_profShortName(n))}</option>`).join('')
    + `<option disabled>──────</option>`
    + `<option value="__rename__">✎ Rename…</option>`
    + `<option value="__delete__">✕ Delete…</option>`
    + `</select></span>`;
}

function _llamaDescriptor(modelId, statusLookup) {
  const status     = statusLookup[modelId]?.value || 'unloaded';
  const cfg        = _llmConfig[modelId] || {};
  const isLoaded   = status === 'loaded';
  const isLoading  = status === 'loading';
  const isSleeping = status === 'sleeping';
  const busy       = MC.busyOf('llama', modelId);
  const safeModelId = modelId.replace(/[^a-z0-9]/gi, '_');

  let pill;
  if      (busy)                              pill = { state: 'busy',     label: busy };
  else if (isLoaded && _llamaActiveSlots > 0) pill = { state: 'active',   label: 'Active' };
  else if (isLoaded)                          pill = { state: 'idle',     label: 'Loaded' };
  else if (isLoading)                         pill = { state: 'busy',     label: 'Loading…' };
  else if (isSleeping)                        pill = { state: 'sleeping', label: 'Sleeping' };
  else                                        pill = { state: 'unloaded', label: 'Unloaded' };

  const specs = [
    cfg['ctx-size'] && { k: 'Context', v: Number(cfg['ctx-size']).toLocaleString() },
    (cfg['temperature'] || cfg['temp']) ? { k: 'Temp', v: (cfg['temperature'] || cfg['temp']) } : null,
    cfg['cache-type-k'] && { k: 'KV cache', v: cfg['cache-type-k'] },
    cfg['reasoning'] && { k: 'Reasoning', v: cfg['reasoning'], em: cfg['reasoning'] === 'on' },
  ].filter(Boolean);

  const b = _benchData[modelId];
  const stats = b ? [
    { l: 'Prompt', v: Number(b.avg_ppt_tps ?? 0).toFixed(0), unit: 't/s' },
    { l: 'Gen',    v: Number(b.avg_gen_tps ?? 0).toFixed(1), unit: 't/s' },
    ...(b.avg_pg_tps != null ? [{ l: 'Pg', v: Number(b.avg_pg_tps).toFixed(0), unit: 't/s' }] : []),
    ...(b.build_name ? [{ l: 'Build', v: b.build_name }] : []),
  ] : [];

  let primary = null;
  const buttons = [];
  if      (isSleeping) { primary = { act: 'wake',   icon: '☀', label: 'Wake' };   buttons.push({ act: 'unload', icon: '⏹', label: 'Unload' }); }
  else if (isLoaded)   { primary = { act: 'unload', icon: '⏹', label: 'Unload' }; }
  else if (!isLoading) { primary = { act: 'load',   icon: '▶', label: 'Load' }; }
  buttons.push({ act: 'edit', icon: '✎', label: 'Edit' });

  const tune = _llamaTuneFor(modelId);
  const menu = [
    ...(isLoaded || isSleeping ? [{ act: 'reload', icon: '↺', label: 'Reload' }] : []),
    ...(tune && tune.act === 'reverify' ? [{ act: 'reverify', icon: '✓', label: 'Re-verify tune' }] : []),
    { act: 'bench',    icon: '◷', label: 'Benchmark' },
    { act: 'autotune', icon: '⌖', label: 'Autotune' },
    '-',
    { act: 'delete', icon: '✕', label: 'Delete model', danger: true },
  ];

  // Live perf block (loaded only) — same element ids _updateModelPerf writes to.
  const perfSeed = (isLoaded && typeof _llamaPerfSeed === 'function')
    ? _llamaPerfSeed(safeModelId) : { gen: '—', ppt: '—', ts: '' };
  const perfHtml = isLoaded ? `<div class="model-card-perf" style="margin:0 15px 10px;" id="perf-${safeModelId}">
      <div style="display:flex;flex-direction:column;gap:4px;padding:1px 1px;flex:1;">
        <div style="display:flex;align-items:center;gap:4px;">
          <span class="perf-val" id="perf-gen-${safeModelId}">${perfSeed.gen}</span>
          <span class="perf-lbl">avg gen t/s</span>
        </div>
        <div style="display:flex;align-items:center;gap:4px;">
          <span class="perf-val" id="perf-ppt-${safeModelId}" style="color:var(--accent);">${perfSeed.ppt}</span>
          <span class="perf-lbl">avg prompt t/s</span>
        </div>
      </div>
      <span style="color:var(--fg-faint);font-size:0.82em;align-self:flex-end;" id="perf-ts-${safeModelId}">${perfSeed.ts}</span>
    </div>` : '';

  const prof = _llmProfiles[modelId] || { active: '', profiles: {} };
  const live = _llamaLiveFor(modelId);
  const csub = [
    b ? `offline <b>${MC.esc(Number(b.avg_gen_tps ?? 0).toFixed(1))} t/s</b>` : null,
    live ? `live <b>${MC.esc(live.gen)} t/s</b>` : null,
    prof.active ? MC.esc(prof.active) : null,
    (modelId in (_llmConfig || {})) ? null : 'not in the presets file yet — Edit and Save adds it',
  ].filter(Boolean).join(' · ');

  const benchAge = b ? MC.age(b.ts) : null;
  return {
    id: modelId, actAttr: 'data-act', renameAct: 'rename',
    name: aliasOrShort(modelId), repo: modelId,
    pill, specs, stats, benchAge, fresh: _llamaFresh(modelId, cfg), tune, live,
    benchTitle: 'Offline benchmark (llama-bench) — not live throughput' + (b && b.bench_tool ? ' · tool: ' + b.bench_tool : '') + (b && b.build_name ? ' · build: ' + b.build_name : '') + (benchAge ? ' · last run ' + benchAge : ''),
    extraJson: b && b.extra_json,
    cfgClick: 'edit',
    benchClick: 'bench', liveClick: 'benchlive',
    profileHtml: _llamaProfileHtml(modelId),
    profileText: prof.active || '',
    primary, buttons, menu, perfHtml,
    transition: !!busy, csub,
    open: MC.isOpen('llama', modelId),
  };
}

// ===== Llama card ids (#1419) begin
// Presets sections first, then models llama-server lists that have no section yet.
function _llamaCardIds(config, models) {
  const ids = Object.keys(config || {}).filter(k => k !== '*' && k !== '__DEFAULTS__');
  const seen = new Set(ids);
  (models || []).forEach(m => { if (m && m.id && !seen.has(m.id)) { seen.add(m.id); ids.push(m.id); } });
  return ids;
}
// ===== Llama card ids (#1419) end

function renderModelCards() {
  const container = document.getElementById('llmModelCards');
  if (!container) return;
  // #887: fetch tune status at most once/min; re-render once the first fetch lands.
  if (!_llamaTuneStatusTs) { _loadTuneStatus().then(() => renderModelCards()); } else { _loadTuneStatus(); }
  // Skip re-render while an inline alias edit is in progress — otherwise
  // a background poll (status flip, periodic refresh) would replace
  // innerHTML and steal focus from the input the user is typing into.
  // The render will catch up on the next tick after the edit commits.
  if (container.querySelector('.mc-name input, .mc-rowname input')) return;
  _llamaMode.render(container);

  const sortSel = document.getElementById('modelSortSel');
  if (sortSel && sortSel.value !== _currentModelSort()) sortSel.value = _currentModelSort();
  MC.syncSeg('llama');

  // config.ini sections plus the models llama-server serves on its own (#1419)
  const configIds = _llamaCardIds(_llmConfig, _llmModels);

  if (!configIds.length) {
    container.className = 'model-cards';
    container.innerHTML = '<div style="color:var(--fg-dim);font-size:0.85em;">No models found in config.</div>';
    return;
  }

  // Build a status lookup from llama-server models
  const statusLookup = {};
  (_llmModels || []).forEach(m => { statusLookup[m.id] = m.status; });

  const view = MC.viewOf(typeof layout === 'object' ? layout : null, 'llama');
  const groups = _buildSortedGroups(configIds, _currentModelSort(), statusLookup)
    .map(g => ({ ...g, ids: g.ids.filter(id => MC.filterMatch('llama', id, aliasOrShort(id))) }))
    .filter(g => g.ids.length);

  if (!groups.length) {
    container.className = 'model-cards';
    container.innerHTML = '<div style="color:var(--fg-dim);font-size:0.85em;">No models match the filter.</div>';
    return;
  }

  if (view === 'list') {
    container.className = '';
    const rows = groups.map(g => {
      const head = g.header ? MC.groupRow(g.header, g.ids.length, MC.isCollapsed('llama', g.header)) : '';
      if (g.header && MC.isCollapsed('llama', g.header)) return head;
      return head + g.ids.map(id => MC.row(_llamaDescriptor(id, statusLookup))).join('');
    }).join('');
    container.innerHTML = `<div class="mc-listwrap"><div class="mc-list">${MC.rowHeader(MC.BENCH_LABELS.offline, 'Profile', 'llama-bench results — not live throughput', MC.BENCH_LABELS.live, 'Newest live benchmark against the running server — not live throughput')}${rows}</div></div>`;
  } else {
    const compactView = view === 'compact';
    container.className = 'mc-grid' + (compactView ? ' mc-compactgrid' : '');
    container.innerHTML = groups.map(g => {
      const head = g.header ? MC.groupHeader(g.header, g.ids.length, MC.isCollapsed('llama', g.header)) : '';
      if (g.header && MC.isCollapsed('llama', g.header)) return head;
      return head + g.ids.map(id => {
        const d = _llamaDescriptor(id, statusLookup);
        return compactView ? MC.compact(d) : MC.card(d);
      }).join('');
    }).join('');
  }

  MC.bindContainer(container, 'llama', renderModelCards);
  // Delegated click handler — avoids string interpolation of modelId into onclick attrs
  if (!container._actBound) {
    container._actBound = true;
    container.addEventListener('click', ev => {
      const el = ev.target.closest('[data-act]');
      if (!el) return;
      const id  = el.dataset.id;
      const act = el.dataset.act;
      if (act === 'load')   confirmLoad(id);
      else if (act === 'wake')   wakeModel(id);
      else if (act === 'unload') confirmUnload(id);
      else if (act === 'reload') confirmReload(id);
      else if (act === 'edit')   openEditModel(id);
      else if (act === 'delete') confirmDelete(id);
      else if (act === 'bench')    { MC.closeMenus(); toolsDeepLink('benchmark', id, { mode: 'offline' }); }
      else if (act === 'benchlive') { MC.closeMenus(); toolsDeepLink('benchmark', id, { mode: 'live' }); }
      else if (act === 'autotune') { MC.closeMenus(); toolsDeepLink('autotune', id); }
      else if (act === 'reverify') { MC.closeMenus(); toolsDeepLink('autotune', id, { verify: true }); }
      else if (act === 'rename') startCardRename(el, id);
      else if (act === 'rename-name') { MC.closeMenus(); startCardRename(MC.nameElOf(el), id); }
      else if (act === 'profile-rename') renameProfile(id, el.dataset.name);
      else if (act === 'profile-delete') deleteProfile(id, el.dataset.name);
    });
    container.addEventListener('change', ev => {
      const sel = ev.target.closest('select[data-act="profile-manage"]');
      if (!sel) return;
      const id = sel.dataset.id, active = sel.dataset.active, v = sel.value;
      if (v === '__rename__')      { sel.value = 'p:' + active; renameProfile(id, active); }
      else if (v === '__delete__') { sel.value = 'p:' + active; deleteProfile(id, active); }
      else if (v.startsWith('p:')) activateProfile(id, v.slice(2));
    });
  }
}


// ===== Llama mode banner (#1419) begin =====
const _llamaMode = (function () {
  const HELP = 'https://github.com/llmsyscore/llm-systems-manager/blob/main/docs/DEPLOYMENT.md#using-a-llama-server-you-installed-yourself';
  const HELP_HELPER = HELP.replace(/#.*$/, '') + '#updating-the-agents-helper';
  const HELP_HELPER_LINK = `<a href="${HELP_HELPER}" target="_blank" rel="noopener">Show me how</a>`;
  let _extra = { cached: [], mode: {} };
  const _deploying = new Set();
  const HIDDEN_KEY = 'llmCachedHidden';
  function _hidden() { try { return new Set(JSON.parse(localStorage.getItem(HIDDEN_KEY) || '[]')); } catch (_) { return new Set(); } }
  function _setHidden(set) { try { localStorage.setItem(HIDDEN_KEY, JSON.stringify([...set])); } catch (_) {} }
  function _rowKey(r) { return String(r.model_id || r.file || ''); }
  function hideCached(i) { const r = (_extra.cached || [])[i]; if (!r) return; const h = _hidden(); h.add(_rowKey(r)); _setHidden(h); _redraw(); }
  function unhideCached() { _setHidden(new Set()); _redraw(); }
  const opts = { pollMs: 2000, maxMs: 60000 };
  function _redraw() { const c = document.getElementById('llmModelCards'); if (c) render(c); }

  function _name() {
    const m = (typeof _llmModels !== 'undefined' && _llmModels && _llmModels[0]) || null;
    return m && m.id ? shortName(m.id) : '';
  }
  function _port(mode) {
    if (mode.port) return mode.port;
    const m = /:(\d+)(?:\/|$)/.exec(String(mode.api_url || ''));
    return m ? m[1] : '';
  }
  function _btn(act, label, cls) {
    return `<button type="button" class="mcbtn ${cls}" data-act="${act}">${_esc(label)}</button>`;
  }
  // Notices to show for a mode object: [{text, buttons}]; empty when nothing is wrong.
  function notices(mode) {
    const out = [];
    if (!mode || !mode.mode) return out;
    const env = mode.configured_by === 'environment';
    if (mode.managed === false) {
      out.push({ text: 'llama-server is running but is not a system service, so the dashboard cannot start, stop or change it. Downloads and the model list still work.', buttons: '' });
    }
    const otherUser = mode.managed !== false && mode.unit_user && mode.agent_user && mode.unit_user !== mode.agent_user;
    if (otherUser && mode.unit_user === 'root') {
      out.push({ html: true, text: `llama-server runs as <b>root</b>, so the agent (<b>${_esc(mode.agent_user)}</b>) cannot change its service. Add <code>User=${_esc(mode.agent_user)}</code> to the server's service file and restart it.`, buttons: '' });
    } else if (otherUser) {
      out.push({ html: true, text: `llama-server runs as <b>${_esc(mode.unit_user)}</b>; the agent runs as <b>${_esc(mode.agent_user)}</b> and cannot see its models or write its presets file. Run both as the same user, or move the server's models to a shared folder.`, buttons: '' });
    }
    const canEdit = mode.managed !== false && !otherUser && !env;
    if (mode.mode === 'single') {
      const n = _name();
      let t = `This llama-server serves one fixed model${n ? ` (${n})` : ''}. To add models from the dashboard it needs to run in multi-model mode with a presets file.`;
      let b = '';
      if (env) t += ' This server is set up through environment variables; edit its service file by hand.';
      else if (canEdit) b += _btn('mode-switch', 'Switch to multi-model mode', 'mcbtn-pri');
      b += `<a class="mcbtn mcbtn-ghost" data-act="mode-help" href="${HELP}" target="_blank" rel="noopener">Show me how</a>`;
      out.push({ text: t, buttons: b });
    } else if (mode.mode === 'router' && !mode.presets_file) {
      out.push({ text: 'This llama-server can switch models but has no presets file, so the dashboard has nowhere to record new ones.',
                 buttons: canEdit ? _btn('mode-switch', 'Add a presets file', 'mcbtn-pri') : '' });
    }
    if (mode.helper_update) {
      out.push({ html: true, text: `The llama-server service on this computer changed and the agent's helper is older than this feature, so start, stop, restart and deploy need a one-time root update there: <pre class="mc-cmd">${_esc(mode.root_update_cmd || '')}</pre>`,
                 buttons: `<a class="mcbtn mcbtn-ghost" href="${HELP_HELPER}" target="_blank" rel="noopener">Show me how</a>` });
    }
    if (mode.settings_source === 'detected') {
      const port = _port(mode);
      out.push({ text: `Found llama-server settings on this computer (${port ? `port ${port}, ` : ''}unit ${mode.unit || ''}). Save them so they survive a restart.`,
                 buttons: _btn('settings-save', 'Save', 'mcbtn-pri') });
    }
    return out;
  }
  function renderBanner(mode, container) {
    if (!container) return;
    const list = notices(mode);
    if (!list.length) { container.innerHTML = ''; container.style.display = 'none'; return; }
    container.style.display = '';
    container.innerHTML = '<div class="mc-mode-banner" data-mode-banner>' + list.map(n =>
      `<div class="mc-mode-note"><span class="mc-mode-text">${n.html ? n.text : _esc(n.text)}</span>`
      + (n.buttons ? `<span class="mc-mode-actions">${n.buttons}</span>` : '') + '</div>').join('') + '</div>';
  }

  // Reason shown instead of Deploy on a cached row that cannot be deployed.
  function _reason(mode) {
    if (mode.managed === false) return 'Not a system service';
    if (mode.mode === 'single') return 'Switch to multi-model mode to deploy';
    if (mode.presets_file && mode.presets_writable === false) return 'Presets file is read-only for the agent';
    return 'Cannot be deployed from here';
  }
  function cachedHtml(extra) {
    const rows = (extra && extra.cached) || [];
    const mode = (extra && extra.mode) || {};
    const hidden = _hidden();
    let nHidden = 0;
    const cards = rows.map((r, i) => {
      if (hidden.has(_rowKey(r))) { nHidden++; return ''; }
      const act = _deploying.has(i) ? '<span class="mc-cached-reason">Deploying…</span>' : (r.deployable
        ? _btn('cached-deploy', 'Deploy', 'mcbtn-pri').replace('<button', `<button data-i="${i}"`)
        : `<span class="mc-cached-reason">${_esc(_reason(mode))}</span>`)
        + ' ' + _btn('cached-hide', 'Hide', 'mcbtn-ghost').replace('<button', `<button data-i="${i}"`);
      return `<div class="mc-card mc-cached" data-cached="${i}"><div class="mc-cached-head">`
        + `<span class="mc-cached-name">${_esc(r.model_id || r.file || '')}</span>`
        + '<span class="mc-pill p-unloaded">Downloaded, not yet served</span></div>'
        + `<div class="mc-cached-sub">${_esc(r.repo || '')} · ${_esc(r.file || '')}</div>`
        + `<div class="mc-cached-act">${act}</div></div>`;
    }).join('');
    const note = nHidden ? `<div class="mc-cached-hidden">${nHidden} downloaded ${nHidden === 1 ? 'model' : 'models'} hidden · `
      + _btn('cached-unhide', 'Show', 'mcbtn-ghost') + '</div>' : '';
    return cards + note;
  }

  async function _post(url, body) {
    const resp = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    let j = {};
    try { j = await resp.json(); } catch (_) {}
    return { ok: resp.ok, status: resp.status, j };
  }
  function _fail(r, verb) {
    const j = r.j || {};
    if (r.status === 409 && j.reason === 'wrapper-outdated') {
      const cmd = j.root_update_cmd || String(j.detail || '').replace(/^[^:]*:\s*/, '');
      _themedAlert({
        title: 'Update the agent\'s helper first',
        bodyHtml: 'This computer\'s agent helper is older than this feature. Run this once on that computer as root, then try again:'
          + `<pre class="mc-cmd">${_esc(cmd)}</pre>` + HELP_HELPER_LINK,
        okLabel: 'Close',
      });
    } else if (r.status === 500 && j.error) {
      _toastErr(String(j.error) + (j.restored === false ? ' — the service may need a manual restart' : ''));
    } else {
      _toastErr(String(j.detail || j.error || (verb + ' failed')));
    }
  }
  async function switchMode() {
    const ok = await _themedConfirm({
      title: 'Switch to multi-model mode?',
      bodyHtml: 'The dashboard will edit the llama-server service file and restart it. The model that is loaded now will be unloaded.',
      confirmLabel: 'Switch', cancelLabel: 'Cancel',
    });
    if (!ok) return;
    try {
      const r = await _post('/api/llm/mode', { to: 'router' });
      if (!r.ok) { _fail(r, 'Switch'); return; }
      await refreshLLMTab();
    } catch (e) { _toastErr('Switch error: ' + e); }
  }
  async function saveSettings() {
    const ok = await _themedConfirm({
      title: 'Save the detected settings?',
      bodyHtml: 'The dashboard will remember the llama-server settings it found so they survive a restart.',
      confirmLabel: 'Save', cancelLabel: 'Cancel',
    });
    if (!ok) return false;
    const r = await _post('/api/llm/settings/save', {});
    if (!r.ok) _fail(r, 'Save');
    return r.ok;
  }
  // Upper-cases the part after the last colon, matching the agent's quant_upper.
  function _quantUpper(id) {
    const i = String(id).lastIndexOf(':');
    return i < 0 ? String(id) : id.slice(0, i + 1) + id.slice(i + 1).toUpperCase();
  }
  function _sleep(ms) { return new Promise(r => setTimeout(r, ms)); }
  // Writes the cached file into the config, restarts the server and waits for the model to be listed.
  // Index of the cached row for repo:quant (quant '' matches any single row of the repo), else -1.
  function cachedIndex(repo, quant) {
    const rows = (_extra.cached || []).map((r, i) => [r, i]).filter(([r]) => r.repo === repo);
    const want = quant ? _quantUpper(`${repo}:${quant}`) : '';
    const hit = want ? rows.filter(([r]) => _quantUpper(r.model_id) === want) : rows;
    return hit.length === 1 ? hit[0][1] : -1;
  }
  function cachedRow(i) { return (_extra.cached || [])[i] || {}; }
  async function deployCached(i, confirmed) {
    const row = (_extra.cached || [])[i];
    if (!row || _deploying.has(i)) return;
    const ok = confirmed || await _themedConfirm({
      title: `Deploy "${adminEsc(row.model_id || row.file)}"?`,
      bodyHtml: 'The downloaded file will be added to the llama-server models and the server will restart.',
      confirmLabel: 'Deploy', cancelLabel: 'Cancel',
    });
    if (!ok) return;
    const id = _quantUpper(row.model_id);
    const have = Object.entries(_llmConfig || {}).find(([k, v]) => k !== '__DEFAULTS__'
      && (_quantUpper(k) === id || (v && v.model && row.path && v.model === row.path)));
    if (have) { _toastErr(`${have[0]} already uses this file — restart llama-server to serve it`); await refreshLLMTab(); return; }
    _deploying.add(i); _redraw();
    try {
      const cfg = { ..._llmConfig };
      delete cfg['__DEFAULTS__'];
      cfg[id] = { model: row.path, 'ctx-size': '4096' };
      if (row.source === 'hf-hub') cfg[id]['hf-file'] = row.file;
      let r = await _post('/api/llm/config', cfg);
      if (!r.ok || (r.j && r.j.ok === false)) { _fail(r, 'Deploy'); return; }
      r = await _post('/api/llm/server/restart', {});
      if (!r.ok || (r.j && r.j.ok === false)) { _fail(r, 'Deploy restart'); return; }
      let seen = false;
      for (let t = 0; t <= opts.maxMs && !seen; t += opts.pollMs) {
        await _sleep(opts.pollMs);
        try {
          const m = await fetch('/api/llm/models').then(x => x.json());
          seen = (m.data || []).some(x => _quantUpper(x.id) === id);
        } catch (_) {}
      }
      if (!seen) _toastErr(`Deploy: the server restarted but ${id} did not appear within ${Math.round(opts.maxMs / 1000)} s`);
      await refreshLLMTab();
    } catch (e) { _toastErr('Deploy error: ' + e); }
    finally { _deploying.delete(i); _redraw(); }
  }
  function bind(el) {
    if (!el || el._modeBound) return;
    el._modeBound = true;
    el.addEventListener('click', ev => {
      const b = ev.target.closest('[data-act]');
      if (!b) return;
      if (b.dataset.act === 'mode-switch') switchMode();
      else if (b.dataset.act === 'settings-save') _settingsSave.run(el, 'settings-save', saveSettings, refreshLLMTab);
      else if (b.dataset.act === 'cached-deploy') deployCached(Number(b.dataset.i));
      else if (b.dataset.act === 'cached-hide') hideCached(Number(b.dataset.i));
      else if (b.dataset.act === 'cached-unhide') unhideCached();
    });
  }
  function setExtra(x) {
    _extra = { cached: (x && x.cached) || [], mode: (x && x.mode) || {} };
  }
  // Draws the banner above the model cards and the cached rows below them.
  function render(cardsEl) {
    if (!cardsEl || !cardsEl.parentNode) return;
    let ban = document.getElementById('llmModeBanner');
    if (!ban) {
      ban = document.createElement('div');
      ban.id = 'llmModeBanner';
      cardsEl.parentNode.insertBefore(ban, cardsEl);
    }
    let cac = document.getElementById('llmCachedCards');
    if (!cac) {
      cac = document.createElement('div');
      cac.id = 'llmCachedCards';
      cardsEl.parentNode.insertBefore(cac, cardsEl.nextSibling);
    }
    bind(ban); bind(cac);
    renderBanner(_extra.mode, ban);
    _settingsSave.sync(ban, 'settings-save', JSON.stringify([typeof _selectedAgent === 'function' ? _selectedAgent('llama') : null, _extra.mode]));
    const html = cachedHtml(_extra);
    cac.className = html ? 'mc-grid mc-cached-grid' : '';
    cac.innerHTML = html;
  }
  return { notices, renderBanner, cachedHtml, setExtra, render, opts, cachedIndex, cachedRow, deployCached };
})();
function renderModeBanner(mode, container) { _llamaMode.renderBanner(mode, container); }
// ===== Llama mode banner (#1419) end =====


// ----- Load / Unload -----

async function confirmLoad(modelId) {
  const loaded = _llmModels.find(m => m.status?.value === 'loaded');
  const title = loaded
    ? `Unload "${adminEsc(shortName(loaded.id))}" and load "${adminEsc(shortName(modelId))}"?`
    : `Load "${adminEsc(shortName(modelId))}"?`;
  const ok = await _themedConfirm({
    title,
    bodyHtml:     loaded ? 'The currently loaded model will be unloaded first.' : '',
    confirmLabel: 'Load',
    cancelLabel:  'Cancel',
  });
  if (!ok) return;
  loadModel(modelId);
}

async function loadModel(modelId) {
  if (!_actionClaim('load:' + modelId)) return;
  MC.setBusy('llama', modelId, 'Loading…');
  renderModelCards();
  try {
    const resp = await _fetchT('/api/llm/load', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({model: modelId})
    }, 60000);
    if (typeof _notePinOverride === 'function') _notePinOverride(resp, modelId);
    const r = await resp.json();
    if (!r.ok) _toastErr('Load failed: ' + (r.error || JSON.stringify(r)));
  } catch(e) {
    _toastErr('Load error: ' + e);
  } finally {
    _actionRelease('load:' + modelId);
    MC.clearBusy('llama', modelId);
  }
  await refreshLLMTab();
}

// Wake a sleeping model in place; sends the clicked model id to the agent.
async function wakeModel(modelId) {
  if (!_actionClaim('wake:' + modelId)) return;
  MC.setBusy('llama', modelId, 'Waking…');
  renderModelCards();
  try {
    const resp = await _fetchT('/api/llm/server/wake', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({model: modelId})
    }, 330000);
    if (typeof _notePinOverride === 'function') _notePinOverride(resp, modelId);
    const r = await resp.json();
    if (!r.ok) _toastErr('Wake failed: ' + (r.error || JSON.stringify(r)));
  } catch(e) {
    _toastErr('Wake error: ' + e);
  } finally {
    _actionRelease('wake:' + modelId);
    MC.clearBusy('llama', modelId);
  }
  await refreshLLMTab();
}

async function confirmUnload(modelId) {
  const ok = await _themedConfirm({
    title:        `Unload "${adminEsc(shortName(modelId))}"?`,
    bodyHtml:     '',
    confirmLabel: 'Unload',
    cancelLabel:  'Cancel',
  });
  if (!ok) return;
  unloadModel(modelId);
}

async function confirmReload(modelId) {
  const ok = await _themedConfirm({
    title:        `Reload "${adminEsc(shortName(modelId))}"?`,
    bodyHtml:     'This will unload, verify unloaded, then reload.',
    confirmLabel: 'Reload',
    cancelLabel:  'Cancel',
  });
  if (!ok) return;
  reloadModel(modelId);
}

// Reloading is a multi-step process: unload the model, poll until it's fully unloaded (with a timeout), then load it again. This is useful for applying config changes that require a reload, without having to manually click unload then load.
async function reloadModel(modelId) {
  if (!_actionClaim('reload:' + modelId)) return;
  MC.setBusy('llama', modelId, 'Reloading…');
  renderModelCards();
  try {
    const ur = await _fetchT('/api/llm/unload', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({model: modelId})
    }, 30000);
    if (typeof _notePinOverride === 'function') _notePinOverride(ur, modelId);
    const ubody = await ur.json();
    if (!ubody.ok) throw new Error('unload refused: ' + (ubody.error || JSON.stringify(ubody)));
    // Poll until unloaded (up to 15s). Don't treat network errors as "still loaded".
    let verified = false;
    let netErrors = 0;
    for (let i = 0; i < 15; i++) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const mr = await _fetchT('/api/llm/models', {}, 8000).then(r => r.json());
        const m = (mr.data || []).find(m => m.id === modelId);
        if (!m || !['loaded','loading'].includes(m.status?.value)) { verified = true; break; }
      } catch(_) {
        if (++netErrors > 5) { _toastErr('Reload: lost connection to backend — aborting.'); return; }
      }
    }
    if (!verified) {
      _toastErr('Reload failed: model did not unload within 15 seconds.');
    } else {
      const lresp = await _fetchT('/api/llm/load', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({model: modelId})
      }, 60000);
      if (typeof _notePinOverride === 'function') _notePinOverride(lresp, modelId);
      const lr = await lresp.json();
      if (!lr.ok) _toastErr('Reload error on load: ' + (lr.error || 'unknown'));
    }
  } catch(e) {
    _toastErr('Reload error: ' + (e.message || e));
  } finally {
    _actionRelease('reload:' + modelId);
    MC.clearBusy('llama', modelId);
  }
  await refreshLLMTab();
}

// Activate a profile: server-side activate, write its values to config.ini,
// then reload-if-loaded (with confirm) else refresh (#118).
// Keep the active profile's values in sync with a config write (#118).
async function _syncActiveProfile(modelId, values) {
  const ap = (_llmProfiles[modelId] || {}).active;
  if (!ap) return;
  try {
    await fetch('/api/llm/profiles/' + encodeURIComponent(modelId) + '/save', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ name: ap, values, make_active: true }),
    });
  } catch (_) {}
}

async function activateProfile(modelId, name) {
  if (!_actionClaim('activate:' + modelId + ':' + name)) return;
  try {
    const r = await fetch('/api/llm/profiles/' + encodeURIComponent(modelId) + '/activate', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ name }),
    }).then(r => r.json());
    if (!r.ok) { await _themedAlert({ title: 'Activate failed', bodyHtml: _esc(r.error || 'unknown error'), danger: true }); return; }
    const cfg = {..._llmConfig};
    cfg[modelId] = r.values || {};
    delete cfg['__DEFAULTS__'];
    const sr = await fetch('/api/llm/config', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(cfg),
    }).then(r => r.json());
    if (!sr.ok) { await _themedAlert({ title: 'Config write failed', bodyHtml: _esc(sr.error || 'unknown error'), danger: true }); return; }
    const m = (_llmModels || []).find(x => x.id === modelId);
    const loaded = m && ['loaded', 'loading'].includes(m.status?.value);
    if (loaded) {
      const ok = await _themedConfirm({
        title: 'Reload model with the "' + _esc(name) + '" profile?',
        bodyHtml: 'This interrupts any active inference on this model.',
        confirmLabel: 'Reload', cancelLabel: 'Later',
      });
      if (ok) { await reloadModel(modelId); return; }
    }
    await refreshLLMTab();
  } finally {
    _actionRelease('activate:' + modelId + ':' + name);
  }
}

// Save the current editor values as a new named profile, then activate it (#118).
async function saveAsNewProfile(modelId) {
  const name = await _themedPrompt({
    title: 'New profile', bodyHtml: 'Name for the new config profile:', placeholder: 'e.g. chat',
  });
  if (!name) return;
  const result = collectEditorValues();
  if (!result) return;
  const r = await fetch('/api/llm/profiles/' + encodeURIComponent(modelId) + '/save', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ name, values: result.values, make_active: true }),
  }).then(r => r.json());
  if (!r.ok) { await _themedAlert({ title: 'Save profile failed', bodyHtml: _esc(r.error || 'unknown error'), danger: true }); return; }
  _llmProfiles[modelId] = r.model;
  await activateProfile(modelId, name);
  // Close the editor so its now-stale values can't be re-saved over the
  // default profile by a follow-up Save click (#162). Matches saveModel /
  // saveAndLoad, which both close on success.
  if (typeof EFL !== 'undefined') EFL.markClean();
  closeEditor();
  _themedToast('Profile "' + name + '" created and activated', { kind: 'ok' });
}

// Rename a profile (#118).
async function renameProfile(modelId, oldName) {
  const to = await _themedPrompt({ title: 'Rename profile', bodyHtml: 'New name:', value: oldName });
  if (!to || to === oldName) return;
  const r = await fetch('/api/llm/profiles/' + encodeURIComponent(modelId) + '/rename', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ from: oldName, to }),
  }).then(r => r.json());
  if (!r.ok) { await _themedAlert({ title: 'Rename failed', bodyHtml: _esc(r.error || 'unknown error'), danger: true }); return; }
  await refreshLLMTab();
}

// Delete a profile (#118).
async function deleteProfile(modelId, name) {
  const ok = await _themedConfirm({
    title: 'Delete profile "' + _esc(name) + '"?',
    bodyHtml: 'This cannot be undone.', confirmLabel: 'Delete', cancelLabel: 'Cancel', danger: true,
  });
  if (!ok) return;
  const wasActive = ((_llmProfiles[modelId] || {}).active) === name;
  const r = await fetch('/api/llm/profiles/' + encodeURIComponent(modelId) + '/delete', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ name }),
  }).then(r => r.json());
  if (!r.ok) { await _themedAlert({ title: 'Delete failed', bodyHtml: _esc(r.error || 'unknown error'), danger: true }); return; }
  _themedToast('Profile "' + name + '" deleted', { kind: 'ok' });
  if (wasActive && r.model && r.model.active) {
    // Deleting the active profile fell back to another — apply it (config + reload).
    await activateProfile(modelId, r.model.active);
  } else {
    await refreshLLMTab();
  }
}

async function unloadModel(modelId) {
  if (!_actionClaim('unload:' + modelId)) return;
  MC.setBusy('llama', modelId, 'Unloading…');
  renderModelCards();
  try {
    const ur = await _fetchT('/api/llm/unload', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({model: modelId})
    }, 30000);
    if (typeof _notePinOverride === 'function') _notePinOverride(ur, modelId);
    const r = await ur.json();
    if (!r.ok) _toastErr('Unload failed: ' + (r.error || JSON.stringify(r)));
  } catch(e) {
    _toastErr('Unload error: ' + e);
  } finally {
    _actionRelease('unload:' + modelId);
    MC.clearBusy('llama', modelId);
  }
  await refreshLLMTab();
}

// ----- Delete -----

async function confirmDelete(modelId) {
  // One modal with a checkbox for cache deletion, instead of two stacked
  // browser confirm() dialogs. The previous pattern was brittle: clicking
  // Cancel on the cache prompt (intended as "don't delete the file") also
  // aborted the config removal because confirm() returning false ended the
  // whole flow.
  const result = await openDeleteModelModal(modelId);
  if (!result) return;  // user clicked Cancel
  deleteModel(modelId, result.deleteCache);
}

// Builds a one-shot delete-confirmation modal with a "Also delete from disk"
// checkbox. Returns a Promise that resolves to {deleteCache: bool} on Confirm,
// or null on Cancel/Esc/backdrop-click.
function openDeleteModelModal(modelId) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;background:color-mix(in srgb, var(--bg) 60%, transparent);'
      + 'z-index:9999;display:flex;align-items:center;justify-content:center;'
      + 'backdrop-filter:blur(4px);';

    const box = document.createElement('div');
    box.style.cssText = 'background:var(--bg-card);border:1px solid var(--border);border-radius:8px;'
      + 'padding:20px 22px;min-width:380px;max-width:520px;color:var(--fg);'
      + 'font-family:system-ui,-apple-system,sans-serif;box-shadow:0 8px 32px color-mix(in srgb, var(--bg) 50%, transparent);';

    const safeName = shortName(modelId);
    const escName  = String(safeName).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    box.innerHTML = `
      <div style="font-size:1.05em;font-weight:600;margin-bottom:8px;color:var(--fg);">Delete model card</div>
      <div style="font-size:0.88em;color:var(--fg);margin-bottom:16px;line-height:1.4;">
        Remove <span style="color:var(--fg);font-family:monospace;">${escName}</span> from the llama.cpp config.
      </div>
      <label class="mc-toggle mc-ckt" style="display:flex;height:auto;align-items:flex-start;gap:8px;font-size:0.88em;color:var(--fg);
                    cursor:pointer;padding:10px 12px;background:var(--bg);border:1px solid var(--border);
                    border-radius:6px;margin-bottom:18px;">
        <input type="checkbox" role="switch" id="delModalCacheCb">
        <span class="track"></span>
        <span>
          <span style="color:var(--fg);">Also delete the model file from the HuggingFace cache</span>
          <span style="display:block;color:var(--fg-muted);font-size:0.82em;margin-top:3px;line-height:1.35;">
            Only this quant is deleted; sibling quants in the same repo (e.g.
            Q4_K_M when you delete Q5_K_M) are kept. Frees disk space.
          </span>
        </span>
      </label>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button id="delModalCancel" style="background:var(--bg-card-alt);color:var(--fg);border:1px solid var(--border);
                border-radius:5px;padding:7px 16px;cursor:pointer;font-size:0.88em;">Cancel</button>
        <button id="delModalConfirm" style="background:var(--crit-fill);color:#fff;border:1px solid var(--border);
                border-radius:5px;padding:7px 16px;cursor:pointer;font-size:0.88em;font-weight:500;">Delete</button>
      </div>`;

    overlay.appendChild(box);
    document.body.appendChild(overlay);

    const cleanup = (val) => {
      document.removeEventListener('keydown', keyHandler);
      overlay.remove();
      resolve(val);
    };
    const keyHandler = (e) => {
      if (e.key === 'Escape') cleanup(null);
      else if (e.key === 'Enter') {
        const cb = document.getElementById('delModalCacheCb');
        cleanup({ deleteCache: !!(cb && cb.checked) });
      }
    };
    document.addEventListener('keydown', keyHandler);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) cleanup(null); });
    document.getElementById('delModalCancel').addEventListener('click', () => cleanup(null));
    document.getElementById('delModalConfirm').addEventListener('click', () => {
      const cb = document.getElementById('delModalCacheCb');
      cleanup({ deleteCache: !!(cb && cb.checked) });
    });
    // Focus the checkbox so keyboard users can toggle it without reaching for the mouse.
    setTimeout(() => {
      const cb = document.getElementById('delModalCacheCb');
      if (cb) cb.focus();
    }, 0);
  });
}

async function deleteModel(modelId, deleteCache = false) {
  const url = '/api/llm/config/' + encodeURIComponent(modelId)
            + (deleteCache ? '?delete_cache=true' : '');
  const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  fetch('/api/llm/aliases/' + encodeURIComponent(modelId), {method: 'DELETE'}).catch(() => {});
  try {
    const r = await fetch(url, {method: 'DELETE'}).then(r => r.json());
    if (deleteCache) {
      if (r.cache_error) {
        await _themedAlert({
          title: 'Cache delete failed',
          bodyHtml: 'The config was removed, but the cache cleanup hit an issue:\n\n' + esc(r.cache_error),
          danger: true,
        });
      } else if (r.deleted_files && r.deleted_files.length) {
        console.log('Deleted from HF cache:', r.deleted_files);
      }
    }
  } catch (e) {
    await _themedAlert({
      title: 'Delete failed',
      bodyHtml: esc(String(e)),
      danger: true,
    });
  }
  if (typeof EFL !== 'undefined') EFL.markClean();
  closeEditor();
  await refreshLLMTab();
  if (deleteCache && document.getElementById('cacheTable')) loadCacheList();
}
// ----- Rename -----
function startCardRename(nameDiv, modelId) {
  if (!nameDiv || nameDiv.querySelector('input')) return; // already editing
  const input = document.createElement('input');
  input.type = 'text';
  // Pre-fill with the current alias (empty if none) — the placeholder shows
  // what the card falls back to when the alias is blank. Editing here NEVER
  // touches the underlying Model ID / config.ini section name.
  input.value = (_llmAliases && _llmAliases[modelId]) || '';
  input.placeholder = shortName(modelId);
  input.title = 'Editing alias (blank = use Model ID)';
  input.style.cssText = 'width:100%;background:var(--bg);border:1px solid var(--accent);border-radius:3px;color:var(--fg);font-size:0.85em;padding:2px 4px;box-sizing:border-box;';
  input.onclick = e => e.stopPropagation();

  let committed = false;
  // Detach the input before triggering the re-render so the polling
  // guard in renderModelCards (which checks for .model-card-name input)
  // doesn't block the commit pass.
  const _detach = () => { try { input.remove(); } catch (_) {} };
  const finish = async () => {
    if (committed) return;
    committed = true;
    const newAlias = _sanitizeAlias(input.value);
    const oldAlias = ((_llmAliases && _llmAliases[modelId]) || '').trim();
    _detach();
    if (newAlias === oldAlias) { renderModelCards(); return; }
    try {
      const r = await fetch('/api/llm/aliases', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({model_id: modelId, alias: newAlias}),
      }).then(r => r.json());
      if (r && r.aliases) _llmAliases = r.aliases;
      else if (newAlias) _llmAliases[modelId] = newAlias;
      else delete _llmAliases[modelId];
    } catch (_) {
      // Network/server error — fall back to optimistic update so the UI
      // doesn't flicker the old value back.
      if (newAlias) _llmAliases[modelId] = newAlias;
      else delete _llmAliases[modelId];
    }
    renderModelCards();
  };

  input.addEventListener('keydown', e => {
    if (e.key === 'Enter')  { e.preventDefault(); finish(); }
    if (e.key === 'Escape') { committed = true; _detach(); renderModelCards(); }
  });
  input.addEventListener('blur', finish);

  nameDiv.textContent = '';
  nameDiv.appendChild(input);
  input.focus();
  input.select();
}

// ----- Editor -----
// Editor fields are populated from EF_DEFAULTS, overridden by any model-specific config, and then by EF_SPECIAL_DEFAULTS for certain fields that should default to "on" or "off" instead of a numeric value.
const EF_DEFAULTS = {
  'temperature':        '0.80',
  'dynatemp-range':     '0.0',
  'dynatemp-exp':       '1.00',
  'top-p':              '0.95',
  'top-k':              '40',
  'min-p':              '0.05',
  'presence-penalty':   '0.0',
  'repeat-penalty':     '1.0',
  'ctx-size':           '65536',
  'batch-size':         '2048',
  'ubatch-size':        '2048',
  'n-gpu-layers':       '99',
  'predict':            '-1',
  'cache-type-k':       'f16',
  'cache-type-v':       'f16',
  'cache-ram':          '0',
  'flash-attn':         'on',
  'reasoning':          'auto',
  'reasoning-budget':   '-1',
  'swa-full':           'off',
  'swa-checkpoints':    '32',
  'fit':                'on',
  'fit-ctx':            '32768',
  'check-tensors':      'off',
};

// Some fields should default to "on" or "off" instead of a numeric value, even if the global default is numeric. This allows them to be toggled on by default for models that support them, without having to set a numeric default that may not make sense for all models.
const EF_SPECIAL_DEFAULTS = { 'load-mode': 'auto' };

// Legacy mmap/direct-io/mlock profile keys collapse onto one --load-mode value.
function efLoadModeFromCfg(cfg) {
  if (cfg['load-mode']) return cfg['load-mode'];
  const noMmap = cfg['no-mmap'] === 'on';
  if (cfg['direct-io'] === 'on') return 'dio';
  if (cfg['mlock'] === 'on' || cfg['mlock'] === 'true') return noMmap ? 'mlock' : 'mmap+mlock';
  if (noMmap) return 'none';
  return EF_SPECIAL_DEFAULTS['load-mode'];
}

function efSetLoadMode(cfg) {
  const sel = document.getElementById('ef-load-mode');
  if (sel) sel.value = efLoadModeFromCfg(cfg || {});
}

// Fills the draft-model datalist from the agent's HF-cache .gguf listing.
async function efLoadDraftList() {
  const dl = document.getElementById('efDraftList');
  if (!dl) return;
  try {
    const r = await fetch('/api/llm/cache/gguf').then(r => r.json());
    const rows = (r && r.ok && Array.isArray(r.data)) ? r.data : [];
    dl.innerHTML = '';
    rows.forEach(e => {
      const o = document.createElement('option');
      o.value = e.path; o.label = `${e.repo} · ${e.file}`;
      dl.appendChild(o);
    });
  } catch (_) { /* datalist unchanged on fetch error */ }
}
// Validation rules for editor fields: min/max values, whether they should be parsed as float or int, etc. Used to validate and clamp values on blur, and to show warnings if values are out of range when saving.
const EF_VALIDATION = {
  'temperature':      { min: 0,    max: 2,   float: true },
  'dynatemp-range':   { min: 0,    max: 2,   float: true },
  'dynatemp-exp':     { min: 0,    max: 2,   float: true },
  'top-p':            { min: 0,    max: 1,   float: true },
  'top-k':            { min: 0,    max: 500, float: false },
  'min-p':            { min: 0,    max: 1,   float: true },
  'presence-penalty': { min: 0,    max: 2,   float: true },
  'repeat-penalty':   { min: 0,    max: 2,   float: true },
  'ctx-size':         { min: 512 },
  'batch-size':       { min: 1 },
  'ubatch-size':      { min: 1 },
  'n-gpu-layers':     { min: 0,    max: 999 },
  'predict':          { min: -1 },
  'cache-ram':        { min: 0 },
  'reasoning-budget': { min: -1 },
  'swa-checkpoints':  { min: 0 },
  'parallel':         { min: 1 },
  'spec-draft-n-max': { min: 0,    max: 256 },
  'spec-draft-n-min': { min: 0,    max: 256 },
  'spec-draft-p-min': { min: 0,    max: 1,   float: true },
  'threads':          { min: -1,   max: 1024 },
  'threads-batch':    { min: -1,   max: 1024 },
  'n-cpu-moe':        { min: 0,    max: 999 },
  'fit-ctx':          { min: 0 },
};
// List of all editor fields, used to populate the editor form and to gather values when saving. Fields that have special default handling (like "mmap" and "direct-io") are still included here, but their defaults are handled in EF_SPECIAL_DEFAULTS instead of EF_DEFAULTS.
const EF_FIELDS = [
  'temperature','dynatemp-range','dynatemp-exp','top-p','top-k','min-p',
  'presence-penalty','repeat-penalty','ctx-size','batch-size','ubatch-size',
  'n-gpu-layers','predict','threads','threads-batch','n-cpu-moe',
  'cache-type-k','cache-type-v','cache-ram',
  'flash-attn','reasoning','reasoning-budget','swa-full','swa-checkpoints',
  'fit','fit-ctx','check-tensors',
  'parallel','reasoning-preserve',
  'spec-type','model-draft','gpu-layers-draft','spec-draft-n-min','spec-draft-n-max','spec-draft-p-min',
  'cache-type-k-draft','cache-type-v-draft'
];

function efId(key) { return 'ef-' + key; }

function setField(key, val) {
  const el = document.getElementById(efId(key));
  if (!el || val == null) return;
  el.value = val;
}

function getField(key) {
  const el = document.getElementById(efId(key));
  return el ? el.value.trim() : '';
}

function attachFieldValidators() {
  Object.entries(EF_VALIDATION).forEach(([key, rules]) => {
    const el = document.getElementById(efId(key));
    if (!el) return;
    el.addEventListener('blur', () => {
      const raw = el.value.trim();
      const def = EF_DEFAULTS[key] ?? '';
      if (raw === '') { el.value = def; return; }
      const num = rules.float ? parseFloat(raw) : parseInt(raw, 10);
      if (isNaN(num)) { el.value = def; return; }
      let clamped = num;
      if (rules.min !== undefined) clamped = Math.max(rules.min, clamped);
      if (rules.max !== undefined) clamped = Math.min(rules.max, clamped);
      el.value = rules.float ? clamped : Math.round(clamped);
    });
  });
}

function addCustomParam(k = '', v = '') {
  const container = document.getElementById('ef-custom-params');
  if (!container) return;
  const row = document.createElement('div');
  row.className = 'custom-param-row ef-kvrow';
  const kInput = document.createElement('input');
  kInput.type = 'text'; kInput.className = 'cp-key k'; kInput.placeholder = 'key'; kInput.value = k;
  const vInput = document.createElement('input');
  vInput.type = 'text'; vInput.className = 'cp-val'; vInput.placeholder = 'value'; vInput.value = v;
  const rm = document.createElement('button');
  rm.className = 'rm'; rm.textContent = '✕'; rm.title = 'Remove parameter';
  rm.onclick = () => { row.remove(); if (typeof EFL !== 'undefined') EFL.refreshDirty(); return false; };
  row.append(kInput, vInput, rm);
  container.appendChild(row);
}

// Inject the "Save as new profile" sibling into the editor footer (idempotent);
// hidden when adding a new (not-yet-saved) model (#118).
function _ensureSaveAsProfileBtn(modelId) {
  const actions = document.querySelector('#llmEditor .editor-actions');
  if (!actions) return;
  let btn = document.getElementById('saveAsProfileBtn');
  if (!btn) {
    btn = document.createElement('button');
    btn.id = 'saveAsProfileBtn';
    btn.className = 'mcbtn mcbtn-ghost';
    btn.textContent = 'Save as new profile';
    btn.onclick = () => saveAsNewProfile(document.getElementById('ef-id').value);
    const saveBtn = [...actions.querySelectorAll('button')].find(b => /^Save$/.test(b.textContent.trim()));
    if (saveBtn) saveBtn.insertAdjacentElement('afterend', btn);
    else actions.appendChild(btn);
  }
  btn.style.display = modelId ? '' : 'none';
}

function openEditModel(modelId) {
  _editingId = modelId;
  _editorIsDownload = false;
  document.getElementById('llmEditorTitle').textContent = 'Edit — ' + aliasOrShort(modelId);
  document.getElementById('ef-id').value    = modelId;
  document.getElementById('ef-id').disabled = true;
  const _aliasEl = document.getElementById('ef-alias');
  if (_aliasEl) _aliasEl.value = (_llmAliases && _llmAliases[modelId]) || '';
  _populateCopyFromProfile(modelId);
  const _slBtn = document.getElementById('saveAndLoadBtn');
  if (_slBtn) { _slBtn.textContent = 'Save & Load Model'; _slBtn.style.display = ''; }
  _ensureSaveAsProfileBtn(modelId);

  const cfg = _llmConfig[modelId] || {};

  EF_FIELDS.forEach(k => setField(k, cfg[k] ?? EF_DEFAULTS[k] ?? ''));

  efSetLoadMode(cfg);
  efLoadDraftList();


  const customContainer = document.getElementById('ef-custom-params');
  if (customContainer) customContainer.innerHTML = '';
  const knownKeys = new Set([
    ...EF_FIELDS, 'load-mode', 'mmap', 'no-mmap', 'direct-io',
    'no-direct-io', 'mlock', 'hf-repo'
  ]);
  Object.entries(cfg).forEach(([k, v]) => { if (!knownKeys.has(k)) addCustomParam(k, v); });

  document.getElementById('llmEditor').style.display = '';
  if (typeof EFL !== 'undefined') EFL.onOpen();
  document.getElementById('llmEditor').scrollIntoView({behavior:'smooth'});
}

function openAddModel() {
  _editingId = null;
  _editorIsDownload = false;
  document.getElementById('llmEditorTitle').textContent = 'Add Profile';
  document.getElementById('ef-id').value    = '';
  document.getElementById('ef-id').disabled = false;
  const _aliasEl2 = document.getElementById('ef-alias');
  if (_aliasEl2) _aliasEl2.value = '';
  const _slBtn = document.getElementById('saveAndLoadBtn');
  if (_slBtn) { _slBtn.textContent = 'Save & Load Model'; _slBtn.style.display = ''; }
  _ensureSaveAsProfileBtn(null);

  EF_FIELDS.forEach(k => setField(k, EF_DEFAULTS[k] ?? ''));

  efSetLoadMode({});
  efLoadDraftList();

  const customContainer = document.getElementById('ef-custom-params');
  if (customContainer) customContainer.innerHTML = '';

  _populateCopyFromProfile(null);

  document.getElementById('llmEditor').style.display = '';
  if (typeof EFL !== 'undefined') EFL.onOpen();
  document.getElementById('llmEditor').scrollIntoView({behavior:'smooth'});
}

// Legacy "copy config from another model" control — distinct from the #118
// named config profiles (those use /api/llm/profiles).
function _populateCopyFromProfile(excludeId) {
  const copyRow = document.getElementById('copyFromProfileRow');
  const copySel = document.getElementById('ef-copy-source');
  if (!copyRow || !copySel) return;
  const profiles = Object.keys(_llmConfig || {})
    .filter(n => n !== '*' && n !== '__DEFAULTS__' && n !== excludeId)
    .sort((a, b) => a.localeCompare(b));
  const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  copySel.value = '';
  copySel.innerHTML = '<option value="">— select a profile —</option>' +
    profiles.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join('');
  copyRow.style.display = profiles.length ? '' : 'none';
}

function copyFromProfile() {
  const sel = document.getElementById('ef-copy-source');
  const src = sel ? sel.value : '';
  if (!src) return;
  const cfg = (_llmConfig || {})[src];
  if (!cfg) { _toastErr('Profile not found — refresh and try again.'); return; }

  // Mirror openEditModel's population logic, but never touch ef-id so the
  // operator's new Model ID stays put.
  EF_FIELDS.forEach(k => setField(k, cfg[k] ?? EF_DEFAULTS[k] ?? ''));

  efSetLoadMode(cfg);

  const customContainer = document.getElementById('ef-custom-params');
  if (customContainer) customContainer.innerHTML = '';
  const knownKeys = new Set([
    ...EF_FIELDS, 'load-mode', 'mmap', 'no-mmap', 'direct-io',
    'no-direct-io', 'mlock', 'hf-repo'
  ]);
  Object.entries(cfg).forEach(([k, v]) => { if (!knownKeys.has(k)) addCustomParam(k, v); });
  if (typeof EFL !== 'undefined') { EFL.syncToggles(); EFL.refreshDirty(); }
}

function _closeEditorNow() {
  document.getElementById('llmEditor').style.display = 'none';
  _editingId = null;
}

function closeEditor() {
  if (typeof EFL !== 'undefined' && EFL.isDirty()) {
    EFL.confirmDiscard().then(ok => {
      if (ok) { EFL.markClean(); _closeEditorNow(); }
    });
    return;
  }
  if (typeof EFL !== 'undefined') EFL.markClean();
  _closeEditorNow();
}

function collectEditorValues() {
  const rawId   = document.getElementById('ef-id').value;
  const modelId = _sanitizeModelId(rawId);
  if (!modelId) { _toastErr('Model ID is required (letters, digits, . _ / : -).'); return null; }
  if (modelId !== rawId.trim()) {
    document.getElementById('ef-id').value = modelId;
  }

  const values = {};
  EF_FIELDS.forEach(k => {
    const v = getField(k);
    if (v !== '') values[k] = v;
  });

  delete values['mmap']; delete values['no-mmap'];
  delete values['direct-io']; delete values['no-direct-io']; delete values['mlock'];
  values['load-mode'] = document.getElementById('ef-load-mode')?.value || 'auto';

  document.querySelectorAll('#ef-custom-params .custom-param-row').forEach(row => {
    const k = row.querySelector('.cp-key').value.trim();
    const v = row.querySelector('.cp-val').value.trim();
    if (k) values[k] = v;
  });

  return {modelId, values};
}

attachFieldValidators();

async function saveModel() {
  const result = collectEditorValues();
  if (!result) return;
  const {modelId, values} = result;

  // Read current full config, update this section, save
  const cfg = {..._llmConfig};
  cfg[modelId] = values;
  delete cfg['__DEFAULTS__'];

  const r = await fetch('/api/llm/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(cfg)
  }).then(r => r.json());

  if (r.ok) {
    // Alias persists to a separate manager-side store so it never leaks
    // into config.ini (where llama-server's --alias flag would intercept).
    const aliasVal = _sanitizeAlias(document.getElementById('ef-alias')?.value);
    fetch('/api/llm/aliases', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({model_id: modelId, alias: aliasVal}),
    }).catch(() => {});
    // Keep the active profile in sync with the edited config (#118).
    await _syncActiveProfile(modelId, values);
    await refreshLLMTab();
    if (typeof EFL !== 'undefined') EFL.markClean();
    closeEditor();
  } else {
    _toastErr('Save failed: ' + (r.error || 'unknown error'));
  }
}

async function saveAndLoad() {
  const result = collectEditorValues();
  if (!result) return;
  const {modelId, values} = result;

  if (_editorIsDownload) {
    {
      const ok = await _themedConfirm({
        title:        'Save config and restart llama.cpp?',
        bodyHtml:     'This will interrupt any active inference.',
        confirmLabel: 'Save & Restart',
        cancelLabel:  'Cancel',
      });
      if (!ok) return;
    }

    const cfg = {..._llmConfig};
    cfg[modelId] = values;
    delete cfg['__DEFAULTS__'];

    const sr = await fetch('/api/llm/config', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(cfg)
    }).then(r => r.json());

    if (!sr.ok) { _toastErr('Save failed: ' + (sr.error || 'unknown')); return; }

    await _syncActiveProfile(modelId, values);
    if (typeof EFL !== 'undefined') EFL.markClean();
    closeEditor();

    const rr = await fetch('/api/llm/server/restart', {method: 'POST'}).then(r => r.json());
    if (rr.ok) {
      setTimeout(() => refreshLLMTab(), 3000);
    } else {
      _toastErr('Restart failed: ' + (rr.error || 'unknown'));
    }

  } else {
    {
      const ok = await _themedConfirm({
        title:        `Save config and load "${adminEsc(shortName(modelId))}"?`,
        bodyHtml:     'This will unload any currently running model.',
        confirmLabel: 'Save & Load',
        cancelLabel:  'Cancel',
      });
      if (!ok) return;
    }

    const cfg = {..._llmConfig};
    cfg[modelId] = values;
    delete cfg['__DEFAULTS__'];

    const sr = await fetch('/api/llm/config', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(cfg)
    }).then(r => r.json());

    if (!sr.ok) { _toastErr('Save failed: ' + (sr.error || 'unknown')); return; }

    await _syncActiveProfile(modelId, values);
    if (typeof EFL !== 'undefined') EFL.markClean();
    closeEditor();
    await loadModel(modelId);
  }
}

// ----- HF Downloader -----

async function startDownload() {
  const repo    = document.getElementById('dlRepo').value.trim();
  const include = document.getElementById('dlInclude').value.trim();
  if (!repo) { _toastErr('Repo ID is required.'); return; }

  // Build include patterns from quant filter + checkboxes. The quant field
  // accepts a comma-separated list ("Q4,Q5") — each entry becomes its own
  // glob so hf gets --include for each.
  const patterns = [];
  include.split(',')
    .map(q => q.trim())
    .filter(q => q.length)
    .forEach(q => patterns.push(`*${q}*`));
  if (document.getElementById('dlChkConfig').checked)   patterns.push('config.json');
  if (document.getElementById('dlChkTemplate').checked) patterns.push('chat_template.jinja');
  if (document.getElementById('dlChkMmproj').checked)   patterns.push('mmproj*.gguf');

  const dryRun = document.getElementById('dlChkDryRun').checked;

  document.getElementById('dlLog').textContent  = '';
  document.getElementById('dlBtn').disabled     = true;
  _setDlRunning(true);
  const _addBox = document.getElementById('dlAddBtn');
  _addBox.style.display = 'none';
  _addBox.innerHTML = '';
  _dlLastRepo  = repo;
  _dlLastQuant = include;

  const r = await fetch('/api/llm/download', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({repo, patterns, dry_run: dryRun})
  }).then(r => r.json());

  if (!r.ok) {
    document.getElementById('dlLog').textContent = 'Error: ' + (r.error || 'unknown');
    document.getElementById('dlBtn').disabled = false;
    _setDlRunning(false);
    return;
  }

  if (_dlEventSrc) { try { _dlEventSrc.close(); } catch(_){} _dlEventSrc = null; }
  const src = await openAgentSse(
    '/api/llm/download/stream-info',
    '/api/llm/download/stream',
  );
  _dlEventSrc = src;
  const log = document.getElementById('dlLog');
  let _dlBuffer = '';
  let _dlBase = '';
  // progress-tagged lines render as a live block at the tail, one line per
  // bar (keyed by prefix), updated in place like a real terminal. _dlFolded
  // remembers each bar's folded text so teardown re-renders are dropped.
  const _dlBars = new Map();
  const _dlFolded = new Map();
  const _isDryRun = dryRun;

  const _renderLog = () => {
    log.textContent = _dlBase + [..._dlBars.values()].map(t => t + '\n').join('');
    log.scrollTop = log.scrollHeight;
  };
  const _foldBars = () => {
    for (const [k, v] of _dlBars) _dlFolded.set(k, v);
    _dlBase += [..._dlBars.values()].map(t => t + '\n').join('');
    _dlBars.clear();
  };

  src.onmessage = e => {
    const msg = JSON.parse(e.data);
    if (msg.type === 'keepalive') return;
    if (msg.type === 'start') {
      _dlBase = `$ ${msg.cmd}\n\n`;
      _dlBars.clear();
      _dlFolded.clear();
      _renderLog();
    } else if (msg.type === 'line') {
      if (!_isDryRun) {
        if (msg.progress) {
          const k = msg.text.split(':')[0];
          const prev = _dlFolded.get(k);
          // A folded line starting with this text is a stale teardown
          // re-render of an already-shown final bar state — drop it.
          if (!(prev && prev.startsWith(msg.text))) _dlBars.set(k, msg.text);
        } else {
          // A plain line identical to a held bar frame supersedes it (tqdm
          // reprints the final bar state with \n) — drop the bar copy.
          for (const [k, v] of _dlBars) {
            if (v === msg.text) { _dlFolded.set(k, v); _dlBars.delete(k); }
          }
          _foldBars();
          _dlBase += msg.text + '\n';
        }
        _renderLog();
      } else {
        _dlBuffer += msg.text + '\n';
        log.scrollTop = log.scrollHeight;
      }
    } else if (msg.type === 'done') {
      if (_isDryRun) {
        // Dry run uses --format json — extract the JSON payload and format it
        let formatted = _dlBuffer;
        try {
          let txt = _dlBuffer.trim();
          const s = txt.search(/[\[{]/);
          const e = Math.max(txt.lastIndexOf(']'), txt.lastIndexOf('}'));
          if (s !== -1 && e > s) txt = txt.slice(s, e + 1);
          const parsed = JSON.parse(txt);
          const files = Array.isArray(parsed) ? parsed : [parsed];
          if (files.length) {
            formatted = 'Files that would be downloaded:\n\n' +
              files.map(f => `  ${f.file}\n    size: ${f.size || '?'}`).join('\n') + '\n';
          }
        } catch(_) {}
        log.textContent += formatted;
        log.textContent += '\n✓ Dry run complete — no files downloaded.\n';
      } else {
        // Real download — output was already streamed line by line
        _foldBars();
        if (msg.cancelled) {
          _dlBase += '\n✕ Cancelled.\n';
        } else if (msg.ok) {
          _dlBase += '\n✓ Download complete.\n';
          _renderAddDownloadedButtons();
          if (document.getElementById('cacheTable')) loadCacheList();
          _afterDownload();
        } else {
          _dlBase += `\n✗ Failed (exit ${msg.rc || msg.error}).\n`;
        }
        _renderLog();
      }
      document.getElementById('dlBtn').disabled = false;
      _setDlRunning(false);
      try { src.close(); } catch(_){}
      if (_dlEventSrc === src) _dlEventSrc = null;
    }
  };
  src.onerror = () => {
    // Ignore errors from a superseded stream
    if (_dlEventSrc !== src) { try { src.close(); } catch(_){} return; }
    log.textContent += '\n[stream disconnected]\n';
    document.getElementById('dlBtn').disabled = false;
    _setDlRunning(false);
    try { src.close(); } catch(_){}
    _dlEventSrc = null;
  };
}

function _setDlRunning(running) {
  const cancel = document.getElementById('dlCancelBtn');
  if (cancel) {
    cancel.style.display = running ? '' : 'none';
    cancel.disabled = false;
  }
}

async function cancelDownload() {
  const cancel = document.getElementById('dlCancelBtn');
  if (cancel) cancel.disabled = true;
  try {
    const r = await fetch('/api/llm/download/cancel', {method: 'POST'}).then(r => r.json());
    if (!r.ok) {
      const log = document.getElementById('dlLog');
      log.textContent += `\n[cancel failed: ${r.error || 'unknown'}]\n`;
      log.scrollTop = log.scrollHeight;
      if (cancel) cancel.disabled = false;
    }
  } catch (e) {
    if (cancel) cancel.disabled = false;
  }
}

let _llamaBuildEventSrc = null;

function closeLlamaBuildPanel() {
  if (_llamaBuildEventSrc) {
    try { _llamaBuildEventSrc.close(); } catch(_){}
    _llamaBuildEventSrc = null;
  }
  const p = document.getElementById('llamaBuildPanel');
  if (p) p.style.display = 'none';
}

// #1389: read-only list of the llama.cpp builds found on the agent host.
function closeLlamaBuildsPanel() {
  const p = document.getElementById('llamaBuildsPanel');
  if (p) p.style.display = 'none';
  const r = document.getElementById('llamaBuildsResult');
  if (r) r.style.display = 'none';
}

function openLlamaBuilds() {
  if (typeof MC !== 'undefined' && MC.closeMenus) MC.closeMenus();
  const p = document.getElementById('llamaBuildsPanel');
  if (p) p.style.display = '';
  loadLlamaBuilds(false);
}

function _llamaBuildVersion(b) {
  const id = b.version || (b.build ? `b${b.build}` : '');
  const c = b.commit ? String(b.commit).slice(0, 8) : '';
  return id && c ? `${id} (${c})` : (id || c || '—');
}

let _llamaBuildsList = [];

function _renderLlamaBuilds(d) {
  const list = (d && Array.isArray(d.builds)) ? d.builds : [];
  _llamaBuildsList = list;
  if (!list.length) return '<div class="ledger-empty">No llama.cpp builds found on this host.</div>';
  const admin = !!(window._me && window._me.admin_access);
  const rows = list.map((b, i) => {
    const tag = b.active ? '<span class="lbi-tag">Active</span>' : '';
    const note = b.note ? `<div class="lbi-note">${_esc(b.note)}</div>` : '';
    const st = b.ok ? '<span class="lbi-ok">OK</span>'
      : `<span class="lbi-err">${_esc(b.error || 'does not run')}</span>`;
    const act = admin && !b.active && b.ok
      ? `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm lbi-switch" onclick="switchLlamaBuild(${i})">Activate</button>` : '';
    return `<tr><td class="m-mono">${_esc(b.dir || '')}${tag}${note}</td>`
      + `<td>${_esc(b.backend || 'Unknown')}</td>`
      + `<td class="m-mono">${_esc(_llamaBuildVersion(b))}</td><td>${st}</td><td>${act}</td></tr>`;
  }).join('');
  const more = d.truncated ? '<div class="ledger-empty">More builds were found; only the first 20 are shown.</div>' : '';
  return '<table class="lbi-table"><thead><tr><th>Folder</th><th>Backend</th><th>Version</th><th>Status</th><th></th></tr></thead>'
    + `<tbody>${rows}</tbody></table>${more}`;
}

function _llamaSwitchBanner(cls, head, rows) {
  const box = document.getElementById('llamaBuildsResult');
  if (!box) return;
  const body = (rows || []).filter(([, v]) => v).map(([k, v]) =>
    `<div class="bld-row"><span class="bld-k">${_esc(k)}</span><span class="bld-v">${_esc(String(v))}</span></div>`).join('');
  box.className = 'bld-banner ' + cls;
  box.innerHTML = `<div class="bld-head">${_esc(head)}</div>${body}`;
  box.style.display = '';
}

async function switchLlamaBuild(i) {
  const b = _llamaBuildsList[i];
  if (!b) return;
  const ok = await _themedConfirm({
    title:        'Activate this build?',
    bodyHtml:     `The llama server restarts using <b>${_esc(b.dir || '')}</b>, and any running inference stops. `
      + 'If this build does not start, the server switches back to the current build automatically.',
    confirmLabel: 'Activate',
    cancelLabel:  'Cancel',
  });
  if (!ok) return;
  const stat = document.getElementById('llamaBuildsStatus');
  document.querySelectorAll('.lbi-switch, #llamaBuildsRescan').forEach(el => { el.disabled = true; });
  const res = document.getElementById('llamaBuildsResult');
  if (res) res.style.display = 'none';
  if (stat) { stat.textContent = 'switching… checking the build, restarting, waiting for the server (up to a few minutes)'; stat.style.color = 'var(--warn-text)'; }
  let r;
  try {
    const resp = await fetch('/api/llm/builds/activate', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: b.path }),
    });
    r = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
  } catch (e) {
    r = { ok: false, error: e.message };
  }
  if (r.ok) {
    _llamaSwitchBanner('ok', '✓ Now active', [['Build', b.dir], ['Previous', r.previous], ['Warning', r.warning]]);
  } else if (r.rolled_back) {
    _llamaSwitchBanner('err', r.restored ? '✗ Didn\'t start — switched back to the previous build'
      : '✗ Didn\'t start, and the previous build did not come back either', [
      ['Reason', r.error], ['Previous', r.previous], ['Restore', r.restore_error],
      ['Server log', (r.log || []).join('\n')]]);
  } else {
    _llamaSwitchBanner('err', '✗ Not switched', [['Reason', r.error || r.detail]]);
  }
  await loadLlamaBuilds(true);
  if (typeof pollServerState === 'function') pollServerState();
}

async function loadLlamaBuilds(rescan) {
  const box  = document.getElementById('llamaBuildsList');
  const stat = document.getElementById('llamaBuildsStatus');
  const btn  = document.getElementById('llamaBuildsRescan');
  if (stat) { stat.textContent = 'scanning…'; stat.style.color = 'var(--fg-dim)'; }
  if (btn) btn.disabled = true;
  try {
    const d = await _jsonOrThrow(await fetch('/api/llm/builds' + (rescan ? '?rescan=1' : '')));
    if (!d.ok) throw new Error(d.error || 'scan failed');
    if (box) box.innerHTML = _renderLlamaBuilds(d);
    if (stat) stat.textContent = d.scanned_at
      ? `scanned ${new Date(d.scanned_at * 1000).toLocaleTimeString()}` : '';
  } catch (e) {
    if (box) box.innerHTML = '';
    if (stat) { stat.textContent = 'Error: ' + e.message; stat.style.color = 'var(--bad-text)'; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// Reset the editor, HF download, cache, and llama build panels to empty state.
function resetLLMControlPanels() {
  if (typeof EFL !== 'undefined') EFL.markClean();
  if (typeof closeEditor === 'function') closeEditor();
  if (typeof closeLlamaBuildPanel === 'function') closeLlamaBuildPanel();
  closeLlamaBuildsPanel();
  if (_dlEventSrc) { try { _dlEventSrc.close(); } catch(_){} _dlEventSrc = null; }
  _dlLastRepo  = '';
  _dlLastQuant = '';
  const _set = (id, prop, val) => { const el = document.getElementById(id); if (el) el[prop] = val; };
  _set('dlRepo', 'value', '');
  _set('dlInclude', 'value', '');
  _set('dlChkConfig', 'checked', true);
  _set('dlChkTemplate', 'checked', true);
  _set('dlChkMmproj', 'checked', true);
  _set('dlChkDryRun', 'checked', true);
  _set('dlLog', 'textContent', 'Download output will appear here...');
  const _add = document.getElementById('dlAddBtn');
  if (_add) { _add.style.display = 'none'; _add.innerHTML = ''; }
  _set('dlBtn', 'disabled', false);
  if (typeof _setDlRunning === 'function') _setDlRunning(false);
  _set('cacheLog', 'textContent', '');
  // LM Studio download panel.
  _set('lmsDlModel', 'value', '');
  _set('lmsDlLog', 'textContent', 'Download status will appear here...');
}

// #929: end-of-run banner — what the update actually did, away from the log.
function _buildBannerRows(rep) {
  const r = rep || {};
  const rows = [];
  const add = (k, v) => { if (v !== '' && v !== null && typeof v !== 'undefined') rows.push([k, v]); };
  add('Method', r.method);
  add('Binary', r.binary);
  const build = [r.version, r.commit].filter(Boolean).join(' ');
  add('Build', build ? (r.ref ? `${build} (${r.ref})` : build) : '');
  if (Array.isArray(r.swapped) && r.swapped.length) add('Files swapped', String(r.swapped.length));
  if (Array.isArray(r.removed) && r.removed.length) add('Tools removed', r.removed.join(', '));
  add('Backup', r.backup);
  add('Restart needed', r.restart);
  add('Error', r.error);
  if (Array.isArray(r.warnings) && r.warnings.length) add('Warnings', r.warnings.join(' · '));
  if (typeof r.elapsed_s === 'number') add('Took', `${r.elapsed_s}s`);
  return rows;
}

function _renderBuildBanner(msg, ok, rc) {
  const box = document.getElementById('llamaBuildBanner');
  if (!box) return;
  const rep = msg.report;
  if (!rep) { box.style.display = 'none'; return; }   // agent too old to report
  const action = rep.action || (ok ? 'built' : 'failed');
  const cls = !ok ? 'err' : (action === 'up to date' ? 'info' : 'ok');
  const ico = !ok ? '✗' : (action === 'up to date' ? '=' : '✓');
  const head = !ok ? `Update failed (exit ${rc})`
    : action === 'up to date' ? 'Already up to date — nothing built'
    : action === 'upgraded' ? 'Update complete — new build installed'
    : 'Update complete';
  const rows = _buildBannerRows(rep).map(([k, v]) =>
    `<div class="bld-row"><span class="bld-k">${_esc(k)}</span><span class="bld-v">${_esc(String(v))}</span></div>`).join('');
  const again = rep.skipped_build
    ? '<div class="bld-act"><button type="button" class="btn btn-sm" '
      + 'onclick="startLlamaBuild(true)">Rebuild anyway</button></div>' : '';
  box.className = 'bld-banner ' + cls;
  box.innerHTML = `<div class="bld-head"><span class="bld-ico">${ico}</span>${_esc(head)}</div>${rows}${again}`;
  box.style.display = '';
}

async function startLlamaBuild(force) {
  {
    const _method = (typeof _llamaBuildMethod !== 'undefined' && _llamaBuildMethod) ? _llamaBuildMethod : '';
    const _label = _method ? ` via ${_method}` : '';
    const ok = await _themedConfirm({
      title:        force ? `Rebuild llama.cpp${_label}?` : `Update llama.cpp${_label}?`,
      bodyHtml:     force
        ? `This rebuilds llama.cpp${_label} from scratch even though the installed build is current. It can take several minutes.`
        : `This installs/upgrades llama.cpp${_label} on the llama agent host. It can take several minutes.`,
      confirmLabel: force ? 'Rebuild' : 'Update',
      cancelLabel:  'Cancel',
    });
    if (!ok) return;
  }

  const panel = document.getElementById('llamaBuildPanel');
  const log   = document.getElementById('llamaBuildLog');
  const stat  = document.getElementById('llamaBuildStatus');
  const btn   = document.getElementById('llamaBtnBuild');
  const banner = document.getElementById('llamaBuildBanner');
  if (panel) panel.style.display = '';
  if (log)   log.textContent = '';
  if (banner) { banner.style.display = 'none'; banner.innerHTML = ''; }
  if (stat)  { stat.textContent = 'starting…'; stat.style.color = 'var(--fg-dim)'; }
  if (btn)   btn.disabled = true;

  let r;
  try {
    r = await fetch('/api/llm/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ force: !!force }),
    }).then(r => r.json().then(j => ({ status: r.status, body: j })));
  } catch (e) {
    if (log) log.textContent = 'Error: ' + e + '\n';
    if (stat) { stat.textContent = 'failed'; stat.style.color = 'var(--bad-text)'; }
    if (btn) btn.disabled = false;
    return;
  }
  if (!r.body || !r.body.ok) {
    const err = (r.body && (r.body.error || r.body.detail)) || ('HTTP ' + r.status);
    if (log) log.textContent = 'Error: ' + err + '\n';
    if (stat) { stat.textContent = 'failed'; stat.style.color = 'var(--bad-text)'; }
    if (btn) btn.disabled = false;
    if (r.status === 409) _toastErr(r.body && r.body.reason === 'binary-not-ours' ? err : 'A build is already running.');
    return;
  }

  if (_llamaBuildEventSrc) { try { _llamaBuildEventSrc.close(); } catch(_){} _llamaBuildEventSrc = null; }
  const src = await openAgentSse('/api/llm/build/stream-info', '/api/llm/build/stream');
  _llamaBuildEventSrc = src;
  if (stat) stat.textContent = 'running…';

  src.onmessage = e => {
    let msg;
    try { msg = JSON.parse(e.data); } catch (_) { return; }
    if (msg.type === 'keepalive') return;
    if (msg.type === 'start') {
      // #929: a short what-is-running summary, not the whole command line.
      const rows = Array.isArray(msg.summary) && msg.summary.length
        ? msg.summary.join('\n')
        : `method: ${msg.method || 'build'}`;
      if (log) log.textContent = rows + '\n\n';
    } else if (msg.type === 'line') {
      if (log) {
        log.textContent += (msg.data || msg.text || '') + '\n';
        log.scrollTop = log.scrollHeight;
      }
    } else if (msg.type === 'done') {
      const rc = (typeof msg.rc !== 'undefined') ? msg.rc : (msg.ok ? 0 : 1);
      const ok = msg.ok === true || rc === 0;
      if (log) log.textContent += ok ? `\n✓ Build complete (exit ${rc}).\n` : `\n✗ Build failed (exit ${rc}).\n`;
      _renderBuildBanner(msg, ok, rc);
      if (stat) {
        stat.textContent = ok ? `done (exit ${rc})` : `failed (exit ${rc})`;
        stat.style.color = ok ? 'var(--good-text)' : 'var(--bad-text)';
      }
      try { src.close(); } catch(_){}
      if (_llamaBuildEventSrc === src) _llamaBuildEventSrc = null;
      if (btn) btn.disabled = false;
      if (!ok) { try { _toastErr('llama.cpp build failed (exit ' + rc + '). See output panel.'); } catch(_){} }
    }
  };
  src.onerror = () => {
    if (_llamaBuildEventSrc !== src) { try { src.close(); } catch(_){} return; }
    if (log) log.textContent += '\n[stream disconnected]\n';
    if (stat) { stat.textContent = 'disconnected'; stat.style.color = 'var(--bad-text)'; }
    try { src.close(); } catch(_){}
    _llamaBuildEventSrc = null;
    if (btn) btn.disabled = false;
  };
}

function extractQuantId(raw) {
  if (!raw) return '';
  // Strip .gguf extension if the user pasted a full filename
  const s = raw.replace(/\.gguf$/i, '');
  // Extract standard GGUF quant identifier from the end of the string
  // Handles: IQ4_XS, Q4_K_M, Q8_0, BF16, F16, F32, etc.
  const m = s.match(/(IQ\d+(?:_[A-Z0-9]+)*|Q\d+(?:_[A-Z0-9]+)*|BF\d+|F\d+)$/i);
  return m ? m[1].toUpperCase() : s;
}

function _quantsFromFilter(raw) {
  // Split the comma-separated filter input into a deduped, ordered list of
  // quant tokens (normalized via extractQuantId). Empty input → [''] so
  // the no-quant single-file case still renders one "Add downloaded model"
  // button addressed to the bare repo.
  if (!raw || !raw.trim()) return [''];
  const seen = new Set();
  const out = [];
  raw.split(',').map(q => q.trim()).filter(q => q.length).forEach(q => {
    const norm = extractQuantId(q);
    if (norm && !seen.has(norm)) { seen.add(norm); out.push(norm); }
  });
  return out.length ? out : [''];
}

// ===== Download quant resolution (#1419) begin
// Quants to offer for "add to config": the repo's cached quants that match the filter
// (all of them for a wildcard/blank filter); the filter's own quants only when nothing is cached.
function _resolveDownloadQuants(filter, repo, cacheRows) {
  const fromFilter = _quantsFromFilter(filter).filter(q => q && q !== '*' && q.toLowerCase() !== 'all');
  const cached = [];
  (cacheRows || []).forEach(r => {
    if (!r || r.repo !== repo) return;
    const q = String(r.model_id || '').split(':').slice(1).join(':');
    if (q && !cached.includes(q)) cached.push(q);
  });
  if (!cached.length) return fromFilter.length ? fromFilter : [''];
  if (!fromFilter.length) return cached;
  const hit = cached.filter(q => fromFilter.some(f => q.toUpperCase().includes(f.toUpperCase())));
  return hit.length ? hit : cached;
}
// ===== Download quant resolution (#1419) end

// After a download: refresh the tab, then offer Deploy (defaults) or a custom config for a single new file.
async function _afterDownload() {
  await refreshLLMTab();
  if (!_dlLastRepo) return;
  let rows = [];
  try { rows = (await fetch('/api/llm/cache/gguf').then(r => r.json())).data || []; } catch (_) {}
  const quants = _resolveDownloadQuants(_dlLastQuant, _dlLastRepo, rows);
  if (quants.length !== 1) return;
  const quant = quants[0];
  const i = _llamaMode.cachedIndex(_dlLastRepo, quant);
  if (i < 0) return;
  const id = quant ? `${_dlLastRepo}:${quant}` : _dlLastRepo;
  const deployable = !!_llamaMode.cachedRow(i).deployable;
  const choice = await _themedConfirm({
    title: `Downloaded ${adminEsc(shortName(id))}`,
    bodyHtml: deployable
      ? 'Deploy it now with the default settings (llama-server restarts), or set up a custom config first?'
      : 'Set up a config for it now?',
    confirmLabel: deployable ? 'Deploy' : 'Custom config',
    altLabel: deployable ? 'Custom config' : '',
    cancelLabel: 'Not now',
  });
  if (choice === 'alt' || (choice === true && !deployable)) addDownloadedModel(quant);
  else if (choice === true) _llamaMode.deployCached(i, true);
}
async function _renderAddDownloadedButtons() {
  const box = document.getElementById('dlAddBtn');
  if (!box || !_dlLastRepo) return;
  let rows = [];
  try { rows = (await fetch('/api/llm/cache/gguf').then(r => r.json())).data || []; } catch (_) {}
  const quants = _resolveDownloadQuants(_dlLastQuant, _dlLastRepo, rows);
  box.innerHTML = quants.map(q => {
    const label = q ? `+ Add ${q} to config` : '+ Add downloaded model to config';
    return `<button class="btn btn-slate-muted-gradient" data-act="add-downloaded" data-quant="${_esc(q)}">${_esc(label)}</button>`;
  }).join('');
  if (!box._addWired) {
    box.addEventListener('click', ev => {
      const b = ev.target.closest('button[data-act="add-downloaded"]');
      if (b) addDownloadedModel(b.dataset.quant);
    });
    box._addWired = true;
  }
  box.style.display = 'flex';
}

function addDownloadedModel(explicitQuant) {
  if (!_dlLastRepo) return;
  let quant   = (explicitQuant !== undefined)
    ? (explicitQuant || '')
    : extractQuantId(_dlLastQuant);
  if (quant === '*' || quant.toLowerCase() === 'all') quant = '';
  const modelId = quant ? `${_dlLastRepo}:${quant}` : _dlLastRepo;
  openAddModel();   // resets _editorIsDownload = false; we override below
  _editorIsDownload = true;
  document.getElementById('ef-id').value = modelId;
  document.getElementById('llmEditorTitle').textContent = 'Add — ' + shortName(modelId);
  const btn = document.getElementById('saveAndLoadBtn');
  if (btn) btn.textContent = 'Save & Restart llama.cpp';
  if (typeof EFL !== 'undefined') EFL.onOpen();
  document.getElementById('llmEditor').scrollIntoView({behavior:'smooth'});
}

// ----- Cache Management -----

// Best-effort byte parse of hf-cli size strings ("19.2G", "412M") for the total.
function _cacheBytes(sz) {
  const m = /^([\d.]+)\s*([KMGT])/i.exec(String(sz || ''));
  if (!m) return 0;
  return parseFloat(m[1]) * ({ K: 1e3, M: 1e6, G: 1e9, T: 1e12 })[m[2].toUpperCase()];
}

async function loadCacheList() {
  const host = document.getElementById('cacheTable');
  const hint = document.getElementById('hfCacheHint');
  if (!host) return;
  host.innerHTML = '<div style="color:var(--fg-dim);font-size:0.85em;">Loading…</div>';
  try {
    const r = await fetch('/api/llm/cache').then(r => r.json());
    if (!r.ok) { host.innerHTML = `<div style="color:var(--bad-text);font-size:0.85em;">Error: ${_esc(r.error || 'unknown')}</div>`; return; }
    const entries = r.data || [];
    if (!entries.length) {
      host.innerHTML = '<div style="color:var(--fg-dim);font-size:0.85em;">Cache is empty.</div>';
      if (hint) hint.textContent = '';
      return;
    }
    const rows = entries.map(e => `<tr>
      <td style="color:var(--fg);">${_esc(e.repo_id || '?')}</td>
      <td class="trending-dl">${_esc(e.size || '?')}</td>
      <td style="color:var(--fg-dim);">${_esc(e.last_accessed || '?')}</td>
      <td style="color:var(--fg-dim);">${_esc((e.refs || []).join(', ') || 'none')}</td>
      <td style="text-align:right;"><button class="mcbtn mcbtn-ghost mcbtn-sm" data-cacherepo="${_esc(e.repo_id || '')}" title="Remove this repo from the cache">✕</button></td>
    </tr>`).join('');
    host.innerHTML = `<table class="trending-table">
      <thead><tr><th>Repo</th><th>Size</th><th>Last accessed</th><th>Refs</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table>`;
    if (!host._rmWired) {
      host._rmWired = true;
      host.addEventListener('click', ev => {
        const b = ev.target.closest('button[data-cacherepo]');
        if (b && b.dataset.cacherepo) confirmCacheRm(b.dataset.cacherepo);
      });
    }
    if (hint) {
      const total = entries.reduce((a, e) => a + _cacheBytes(e.size), 0);
      hint.textContent = (total > 0 ? (total / 1e9).toFixed(1) + ' GB across ' : '')
        + entries.length + ' repo' + (entries.length === 1 ? '' : 's');
    }
  } catch(e) {
    host.innerHTML = `<div style="color:var(--bad-text);font-size:0.85em;">Error: ${_esc(String(e))}</div>`;
  }
}

function _streamCacheOp(url, body) {
  const wrap = document.getElementById('cacheOpWrap');
  if (wrap) wrap.style.display = '';
  const log = document.getElementById('cacheLog');
  log.textContent = '';
  if (_dlEventSrc) { try { _dlEventSrc.close(); } catch(_){} _dlEventSrc = null; }

  fetch(url, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body || {})
  }).then(r => r.json()).then(async r => {
    if (!r.ok) { log.textContent = 'Error: ' + (r.error || 'unknown'); return; }
    const src = await openAgentSse(
      '/api/llm/download/stream-info',
      '/api/llm/download/stream',
    );
    _dlEventSrc = src;
    src.onmessage = e => {
      const msg = JSON.parse(e.data);
      if (msg.type === 'keepalive') return;
      if (msg.type === 'start') {
        log.textContent += `$ ${msg.cmd}\n`;
      } else if (msg.type === 'line') {
        log.textContent += msg.text + '\n';
        log.scrollTop = log.scrollHeight;
      } else if (msg.type === 'done') {
        log.textContent += msg.ok ? '\n✓ Done.\n' : `\n✗ Failed (exit ${msg.rc ?? msg.error}).\n`;
        try { src.close(); } catch(_){}
        if (_dlEventSrc === src) _dlEventSrc = null;
        loadCacheList();
      }
    };
    src.onerror = () => {
      if (_dlEventSrc !== src) { try { src.close(); } catch(_){} return; }
      log.textContent += '\n[stream disconnected]\n';
      try { src.close(); } catch(_){}
      _dlEventSrc = null;
      loadCacheList();
    };
  }).catch(e => { log.textContent = 'Error: ' + e; });
}

function closeCacheOp() {
  const wrap = document.getElementById('cacheOpWrap');
  const log = document.getElementById('cacheLog');
  if (log) log.textContent = '';
  if (wrap) wrap.style.display = 'none';
}

async function confirmPrune() {
  const ok = await _themedConfirm({
    title:        'Prune all detached revisions from the HF cache?',
    bodyHtml:     'This will free disk space used by old/unused model versions. Cannot be undone.',
    confirmLabel: 'Prune',
    cancelLabel:  'Cancel',
    danger:       true,
  });
  if (!ok) return;
  _streamCacheOp('/api/llm/cache/prune');
}

async function confirmCacheRm(repo) {
  if (!repo) return;
  const ok = await _themedConfirm({
    title:        `Remove "${adminEsc(repo)}" from the HF cache?`,
    bodyHtml:     'This deletes the cached model files. Cannot be undone.',
    confirmLabel: 'Remove',
    cancelLabel:  'Cancel',
    danger:       true,
  });
  if (!ok) return;
  _streamCacheOp('/api/llm/cache/rm', {repo});
}

// ----- HF Trending Models -----

const _escHtml = _esc;   // legacy alias — see shared helpers block at top

function _showTrendingError(msg) {
  const container = document.getElementById('hfTrendingTable');
  const div = document.createElement('div');
  div.style.cssText = 'color:var(--bad-text);font-size:0.85em;padding:8px;';
  div.textContent = 'Error: ' + msg;
  container.replaceChildren(div);
}

const _TREND_LIMITS = [5, 10, 20];
const _TREND_SORTS = ['trending', 'downloads', 'newest'];

function _trendCfg() {
  const t = (typeof layout === 'object' && layout && layout.hfTrending) || {};
  return {
    limit: _TREND_LIMITS.includes(Number(t.limit)) ? Number(t.limit) : 5,
    min: /^\d{1,3}B$/.test(t.min || '') ? t.min : '9B',
    max: /^\d{1,3}B$/.test(t.max || '') ? t.max : '27B',
    sort: _TREND_SORTS.includes(t.sort) ? t.sort : 'trending',
  };
}

function _trendSyncUI() {
  const cfg = _trendCfg();
  const set = (id, v) => { const el = document.getElementById(id); if (el && el.value !== String(v)) el.value = String(v); };
  set('trendLimit', cfg.limit); set('trendMin', cfg.min); set('trendMax', cfg.max); set('trendSort', cfg.sort);
  const chip = document.getElementById('trendChip');
  if (chip) chip.textContent = `top ${cfg.limit} · ${cfg.min}–${cfg.max} · ${cfg.sort}`;
}

function onTrendingCfgChange() {
  if (typeof layout !== 'object' || !layout) return;
  layout.hfTrending = {
    limit: Number(document.getElementById('trendLimit')?.value) || 5,
    min: document.getElementById('trendMin')?.value || '9B',
    max: document.getElementById('trendMax')?.value || '27B',
    sort: document.getElementById('trendSort')?.value || 'trending',
  };
  try { saveLayout(); } catch (_) {}
  loadHFTrending();
}

async function loadHFTrending() {
  const container = document.getElementById('hfTrendingTable');
  container.innerHTML = '<div style="color:var(--fg-dim);font-size:0.85em;padding:8px;">Fetching from HuggingFace...</div>';
  const cfg = _trendCfg();
  _trendSyncUI();
  try {
    const q = `limit=${cfg.limit}&min_b=${encodeURIComponent(cfg.min)}&max_b=${encodeURIComponent(cfg.max)}&sort=${cfg.sort}`;
    const r = await fetch('/api/llm/hf-trending?' + q).then(r => r.json());
    if (!r.ok) {
      _showTrendingError(r.error);
      return;
    }
    const models = r.data || [];
    if (!models.length) {
      container.innerHTML = '<div style="color:var(--fg-dim);font-size:0.85em;padding:8px;">No results.</div>';
      return;
    }

    const rows = models.map(m => {
      const repo      = m.id || '?';
      const author    = m.author || '?';
      const created   = m.created_at   ? m.created_at.split('T')[0]   : '?';
      const downloads = m.downloads_all_time != null ? Number(m.downloads_all_time).toLocaleString() : '?';
      const modified  = m.last_modified ? m.last_modified.split('T')[0] : '?';
      const score     = m.trending_score != null ? Number(m.trending_score).toLocaleString() : '?';
      const repoUrl   = repo.split('/').map(encodeURIComponent).join('/');
      const repoJs    = JSON.stringify(repo);
      return `<tr>
        <td><a href="https://huggingface.co/${repoUrl}" target="_blank" style="color:var(--accent);text-decoration:none;">${_escHtml(repo)}</a></td>
        <td style="color:var(--fg);">${_escHtml(author)}</td>
        <td style="color:var(--fg-dim);">${_escHtml(created)}</td>
        <td class="trending-dl">${_escHtml(downloads)}</td>
        <td style="color:var(--fg-dim);">${_escHtml(modified)}</td>
        <td class="trending-dl">${_escHtml(score)}</td>
        <td style="text-align:right;"><button class="mcbtn mcbtn-ghost mcbtn-sm" onclick="prefillDownload(${_escHtml(repoJs)})">↓ Download</button></td>
      </tr>`;
    }).join('');

    container.innerHTML = `
      <table class="trending-table">
        <thead><tr>
          <th>Model</th><th>Author</th><th>Created</th><th>Downloads</th><th>Modified</th><th>Trending Score</th><th></th>
        </tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  } catch(e) {
    _showTrendingError(e);
  }
}

// Wire the llama models toolbar (filter, view segment) once at load.
if (typeof MC !== 'undefined' && document.getElementById('llmMcSeg')) {
  MC.initToolbar('llama', { segId: 'llmMcSeg', filterId: 'llmMcFilter', render: renderModelCards });
}

function prefillDownload(repo) {
  switchTab('llm');
  switchSubTab('llm', 'llamacpp');
  // Ensure the Download section is expanded
  const sec = document.getElementById('secDownload');
  if (sec && sec.classList.contains('collapsed')) sec.classList.remove('collapsed');
  document.getElementById('dlRepo').value = repo;
  document.getElementById('dlInclude').value = '';
  setTimeout(() => {
    document.getElementById('dlRepo').scrollIntoView({behavior: 'smooth', block: 'center'});
    document.getElementById('dlRepo').focus();
  }, 80);
}
