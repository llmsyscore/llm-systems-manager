// Model Autopilot admin panel (#472) — entry editor, plan queue, wiring.
// IIFE-scoped; exposes window.AP only. Pure testables + thin DOM glue.
(function (root) {

const PROVIDERS = [
  { v: 'llama', label: 'llama.cpp' },
  { v: 'vllm', label: 'vLLM' },
  { v: 'lms', label: 'LM Studio' },
];
const RANK_BY = [
  { v: 'speed', label: 'speed' },
  { v: 'energy', label: 'energy' },
  { v: 'capacity', label: 'capacity' },
];
const FAILOVER_TIP = 'On: auto — placements, failovers and scaling execute on their own. Off: semi — the plan waits for your approval.';
const PLACEMENT_TIP = 'On: the planner picks the host (ranked by the measured speed table, capacity-checked). Off: pin the entry to one host.';
const NUMERIC_FIELDS = ['priority', 'min_replicas', 'max_replicas', 'size_mb'];

// createElement + textContent only — never innerHTML with server data.
function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text != null) e.textContent = text;
  return e;
}

function _cell(control, className) {
  const td = document.createElement('td');
  if (className) td.className = className;
  if (control) td.appendChild(control);
  return td;
}

function _select(field, options, value, className) {
  const s = document.createElement('select');
  s.className = className || 'sel';
  s.dataset.field = field;
  options.forEach(o => {
    const opt = document.createElement('option');
    opt.value = o.v;
    opt.textContent = o.label;
    s.appendChild(opt);
  });
  s.value = value;
  return s;
}

// Number input with themed ▴▾ steppers (the native spinner is hidden);
// returns the wrapper, `.input` is the data-field control.
function _num(field, value, min, placeholder, width, stepAmt) {
  const i = document.createElement('input');
  i.type = 'number';
  i.min = String(min);
  i.className = 'st-in';
  i.dataset.field = field;
  i.value = value == null ? '' : String(value);
  if (placeholder) i.placeholder = placeholder;
  const wrap = el('span', 'ap-num');
  wrap.style.width = width || '64px';
  wrap.appendChild(i);
  const arrows = el('span', 'arrows');
  [['up', '▴'], ['down', '▾']].forEach(([dir, glyph]) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.tabIndex = -1;
    b.className = 'ap-step ' + dir;
    b.textContent = glyph;
    b.setAttribute('aria-label', (dir === 'up' ? 'Increase ' : 'Decrease ') + field.replace(/_/g, ' '));
    b.addEventListener('click', () => {
      const step = stepAmt || 1;
      const blank = i.value === '';
      if (blank && dir === 'down') return;
      const cur = blank ? 0 : (parseInt(i.value, 10) || 0);
      i.value = String(Math.max(min, dir === 'up' ? cur + step : cur - step));
      i.dispatchEvent(new Event('input', { bubbles: true }));
      i.dispatchEvent(new Event('change', { bubbles: true }));
    });
    arrows.appendChild(b);
  });
  wrap.appendChild(arrows);
  wrap.input = i;
  return wrap;
}

// In-row mc-toggle: state in the class + aria-pressed; `value` holds the
// field value so _entryFromRow reads it like any input.
function _toggleBtn(field, on, label, tip, values) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'mc-toggle ap-tgl' + (on ? ' on' : '');
  b.setAttribute('aria-pressed', String(!!on));
  if (field) b.dataset.field = field;
  if (tip) b.setAttribute('data-tip', tip);
  b.appendChild(el('span', 'track'));
  b.appendChild(el('span', 'tlbl', label));
  const sync = () => { b.value = values ? values[_toggleOn(b) ? 1 : 0] : String(_toggleOn(b)); };
  sync();
  b.addEventListener('click', () => {
    _setToggle(b, !_toggleOn(b));
    sync();
    b.dispatchEvent(new Event('change', { bubbles: true }));
  });
  return b;
}

// mc-toggle buttons carry state in a class; a legacy checkbox still works.
function _toggleOn(e) {
  if (!e) return false;
  return e.tagName === 'BUTTON' ? e.classList.contains('on') : !!e.checked;
}
function _setToggle(e, on) {
  if (!e) return;
  if (e.tagName === 'BUTTON') {
    e.classList.toggle('on', !!on);
    e.setAttribute('aria-pressed', String(!!on));
  } else {
    e.checked = !!on;
  }
}

// Injectable model/placement datalist source (#472) — wiring populates this
// from admin.js's provider-models endpoint + agent cache; tests inject
// fixtures directly (AP.setCatalog) so entryRow needs no network.
let _catalog = { models: {}, agents: [] };
function setCatalog(catalog) {
  _catalog = { models: (catalog && catalog.models) || {},
               agents: (catalog && catalog.agents) || [] };
}

let _rowSeq = 0;

// Discovered model ids for a provider; an unknown current value stays
// selectable so an edit can never drop it.
function _modelOptions(provider, current) {
  const opts = (_catalog.models[provider] || []).map(m => ({ v: m.id, label: m.id }));
  if (!current) opts.unshift({ v: '', label: 'choose a model' });
  else if (!opts.some(o => o.v === current)) opts.unshift({ v: current, label: current + ' · not discovered' });
  return opts;
}

function _fillModelSelect(sel, provider, current) {
  sel.replaceChildren();
  _modelOptions(provider, current).forEach(o => {
    const opt = document.createElement('option');
    opt.value = o.v;
    opt.textContent = o.label;
    sel.appendChild(opt);
  });
  sel.value = current || '';
}

// "auto" plus every approved agent advertising provider's capability;
// value = agent id (what readEntries needs back), label = hostname.
// An unknown current value stays selectable so an edit can't drop it.
function _placementOptions(provider, current) {
  const opts = [{v: 'auto', label: 'auto (pool logic)'}];
  _catalog.agents
    .filter(a => a && a.status === 'approved' && (a.capabilities || {})[provider])
    .forEach(a => opts.push({v: a.agent_id,
                             label: a.hostname || (a.agent_id || '').slice(0, 8)}));
  if (current && !opts.some(o => o.v === current)) {
    const known = _catalog.agents.find(a => a && a.agent_id === current);
    let label;
    if (!known) label = `${current.slice(0, 8)}… (unknown agent)`;
    else if (known.status !== 'approved') label = `${known.hostname || current.slice(0, 8)} (not approved)`;
    else label = `${known.hostname || current.slice(0, 8)} (not ${provider}-capable)`;
    opts.push({v: current, label});
  }
  return opts;
}

// Host chips for a pinned placement: one per capable approved agent (plus
// the current value when it is not among them); clicking one pins the entry.
function _fillHostChips(box, hidden, provider) {
  box.replaceChildren();
  const current = hidden.value !== 'auto' ? hidden.value : '';
  const opts = _placementOptions(provider, current).slice(1);
  if (!opts.length) {
    box.appendChild(el('span', 'ap-hosts-none', `no approved ${provider} host`));
    return;
  }
  opts.forEach(o => {
    const chip = el('span', 'bl-chip ap-host-chip' + (o.v === hidden.value ? ' on' : ''), o.label);
    chip.dataset.agent = o.v;
    chip.addEventListener('click', () => {
      if (hidden.value === o.v) return;
      hidden.value = o.v;
      box.querySelectorAll('.ap-host-chip').forEach(c => c.classList.toggle('on', c.dataset.agent === o.v));
      hidden.dispatchEvent(new Event('change', { bubbles: true }));
    });
    box.appendChild(chip);
  });
}

// Placement cell: an "auto" toggle over a hidden data-field input; off
// reveals the host chips and pins to the first capable host when none is set.
function _placementControl(provider, current) {
  const wrap = el('div', 'ap-place');
  const hidden = document.createElement('input');
  hidden.type = 'hidden';
  hidden.dataset.field = 'placement';
  hidden.value = current || 'auto';
  const auto = hidden.value === 'auto';
  const tgl = _toggleBtn(null, auto, 'auto', PLACEMENT_TIP);
  const chips = el('div', 'bl-chips ap-hosts');
  chips.hidden = auto;
  const pick = el('span', 'ap-place-pick');   // filled from entry_status by _fillStatusCell
  pick.hidden = true;
  wrap.appendChild(tgl);
  wrap.appendChild(hidden);
  wrap.appendChild(chips);
  wrap.appendChild(pick);
  let prov = provider;
  const refill = () => _fillHostChips(chips, hidden, prov);
  refill();
  tgl.addEventListener('click', () => {
    const on = _toggleOn(tgl);
    if (on) {
      hidden.value = 'auto';
    } else if (hidden.value === 'auto') {
      const first = _placementOptions(prov, '').slice(1)[0];
      if (!first) { _setToggle(tgl, true); return; }   // nothing to pin to
      hidden.value = first.v;
    }
    chips.hidden = _toggleOn(tgl);
    pick.hidden = !_toggleOn(tgl) || !pick.textContent;
    refill();
    hidden.dispatchEvent(new Event('change', { bubbles: true }));
  });
  wrap.setProvider = (p) => { prov = p; refill(); };
  return wrap;
}

// One entry's table row: every control tagged data-field, plus the status
// cell (filled by _renderEntries) and the remove button.
function entryRow(entry) {
  const row = document.createElement('tr');
  row.className = 'ap-entry-row';
  // Preserves autoscale (not editable here) so an unrelated Save doesn't
  // silently reset a customized target_saturation/up_window_s/down_window_s.
  if (entry && entry.autoscale) {
    try { row.dataset.autoscale = JSON.stringify(entry.autoscale); } catch (_) { /* ignore */ }
  }
  const prov = entry.provider || 'llama';

  const modelSel = document.createElement('select');
  modelSel.className = 'sel full';
  modelSel.dataset.field = 'model';
  _fillModelSelect(modelSel, prov, entry.model);
  row.appendChild(_cell(modelSel));

  const provider = _select('provider', PROVIDERS, prov);
  row.appendChild(_cell(provider));

  const placement = _placementControl(prov, entry.placement || 'auto');
  row.appendChild(_cell(placement));

  row.appendChild(_cell(_toggleBtn('failover', (entry.failover || 'semi') === 'auto', 'auto',
    FAILOVER_TIP, ['semi', 'auto'])));
  row.appendChild(_cell(_num('priority', entry.priority ?? 100, 0, '', '52px')));

  const rep = el('div', 'rep');
  rep.appendChild(_num('min_replicas', entry.min_replicas ?? 1, 1, '', '40px'));
  rep.appendChild(el('span', 'unit', '–'));
  rep.appendChild(_num('max_replicas', entry.max_replicas ?? 1, 1, '', '40px'));
  row.appendChild(_cell(rep));

  // Optional VRAM-fit size override (#474); blank = discovered size.
  // vLLM has no discovery source, so its placeholder says "required".
  const sizeNum = _num('size_mb', entry.size_mb, 1,
    (prov === 'vllm') ? 'required' : 'auto', '66px', 256);
  const sizeInput = sizeNum.input;
  sizeInput.title = 'Model size in MB for the VRAM/RAM-fit check. Leave blank to use ' +
    'the discovered size; required for vLLM (no discovery source).';
  row.appendChild(_cell(sizeNum));

  // Placement objective (#907); only llama entries have a measured table.
  const rankSel = _select('rank_by', RANK_BY, entry.rank_by || 'speed');
  rankSel.title = 'Which host auto placement tries first. speed: fastest measured decode t/s. ' +
    'energy: lowest measured Wh per 1k tokens. capacity: ignore measurements (registry order). ' +
    'Memory fit is always checked first.';
  row.appendChild(_cell(rankSel));

  const statusCell = document.createElement('td');
  statusCell.className = 'ap-entry-status';
  row.appendChild(statusCell);

  provider.addEventListener('change', () => {
    sizeInput.placeholder = (provider.value === 'vllm') ? 'required' : 'auto';
    _fillModelSelect(modelSel, provider.value, modelSel.value);
    placement.setProvider(provider.value);
  });

  const removeBtn = document.createElement('button');
  removeBtn.type = 'button';
  removeBtn.className = 'ib crith ap-remove-btn';
  removeBtn.dataset.act = 'remove';
  removeBtn.setAttribute('data-tip', 'Remove entry');
  removeBtn.textContent = '✕';
  removeBtn.addEventListener('click', () => { row.remove(); _markDirty(); });
  const act = document.createElement('div');
  act.className = 'act';
  act.appendChild(removeBtn);
  row.appendChild(_cell(act, 'r'));

  return row;
}

// One typed entry from a row's [data-field] controls; numeric fields parseInt'd.
function _entryFromRow(row) {
  const entry = {};
  row.querySelectorAll('[data-field]').forEach(input => {
    const f = input.dataset.field;
    entry[f] = NUMERIC_FIELDS.includes(f) ? parseInt(input.value, 10) : input.value;
  });
  if (Number.isNaN(entry.size_mb)) delete entry.size_mb;
  if (row.dataset.autoscale) {
    try { entry.autoscale = JSON.parse(row.dataset.autoscale); } catch (_) { /* ignore */ }
  }
  return entry;
}

// Entries from every .ap-entry-row under container; blank-model rows are dropped.
function readEntries(container) {
  const out = [];
  container.querySelectorAll('.ap-entry-row').forEach(row => {
    const entry = _entryFromRow(row);
    if ((entry.model || '').trim() !== '') out.push(entry);
  });
  return out;
}

// One pending-proposal row: reason, meta line and Apply / Dismiss, wired
// to the given callbacks.
function proposalRow(p, callbacks) {
  const cb = callbacks || {};
  const action = p.action || {};
  const row = document.createElement('div');
  row.className = 'rt-pp ap-proposal-row';

  // Server always sets top-level p.reason; action.reason is a defensive
  // fallback only, for callers that don't (e.g. hand-built fixtures).
  row.appendChild(el('div', 'why ap-proposal-reason', p.reason || action.reason || ''));

  const meta = document.createElement('div');
  meta.className = 'pm ap-proposal-meta';
  meta.appendChild(el('span', 'pill info', action.kind || '—'));
  if (action.provider) meta.appendChild(el('span', 'ap-proposal-model', action.provider));
  if (action.model) meta.appendChild(el('span', 'ap-proposal-model', action.model));
  if (action.agent_id) meta.appendChild(el('span', 'ap-proposal-agent', String(action.agent_id).slice(0, 8)));
  row.appendChild(meta);

  const actions = document.createElement('div');
  actions.className = 'pa ap-proposal-actions';

  const applyBtn = document.createElement('button');
  applyBtn.type = 'button';
  applyBtn.className = 'mcbtn mcbtn-pri mcbtn-sm';
  applyBtn.dataset.act = 'apply';
  applyBtn.textContent = 'Apply';
  applyBtn.addEventListener('click', () => { if (typeof cb.onApply === 'function') cb.onApply(p.id); });
  actions.appendChild(applyBtn);

  const dismissBtn = document.createElement('button');
  dismissBtn.type = 'button';
  dismissBtn.className = 'mcbtn mcbtn-ghost mcbtn-sm';
  dismissBtn.dataset.act = 'dismiss';
  dismissBtn.textContent = 'Dismiss';
  dismissBtn.addEventListener('click', () => { if (typeof cb.onDismiss === 'function') cb.onDismiss(p.id); });
  actions.appendChild(dismissBtn);

  row.appendChild(actions);
  return row;
}

// Status badge: "N pending" wins over placed/want + blocked reason;
// "stable" only when no entry_status was passed (#472 back-compat).
// First clause of a planner reason, without the parenthetical detail.
function shortReason(text) {
  const t = String(text || '').split(' (')[0].split(' — ')[0].trim();
  return t.length > 28 ? t.slice(0, 27) + '…' : t;
}

// Same model/provider key the backend's entry_status + proposals use.
function _entryKey(entry) { return `${entry.model}/${entry.provider}`; }

function statusChip(entry, placements, status) {
  const key = _entryKey(entry);
  const list = Array.isArray(placements) ? placements : [];
  const pending = list.filter(p => {
    const ek = p && (p.entry_key || (p.action && p.action.entry_key));
    return ek === key;
  }).length;
  if (pending > 0) return el('span', 'pill warn ap-entry-chip', `${pending} pending`);
  if (status) {
    const placed = status.placed || 0;
    const want = status.want || 0;
    if (status.blocked) {
      const chip = el('span', 'pill warn ap-entry-chip', `${placed}/${want} · ${shortReason(status.blocked)}`);
      chip.title = status.blocked;
      return chip;
    }
    if (status.held) return el('span', 'pill warn ap-entry-chip', `${placed}/${want} · ${status.held} on hold`);
    const cls = placed >= want ? 'pill ok ap-entry-chip' : 'pill dim ap-entry-chip';
    return el('span', cls, `${placed}/${want} placed`);
  }
  return el('span', 'pill dim ap-entry-chip', 'stable');
}

// "3m" / "5h" / "12d" for a measurement's age.
function _ago(s) {
  if (typeof s !== 'number' || !isFinite(s) || s < 0) return '?';
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m`;
  if (s < 2 * 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

// One tooltip line per measured host: name · t/s · Wh/1k · age [· advisory].
function _speedLines(rows) {
  return (rows || []).map(r => {
    const tps = typeof r.gen_tps === 'number' ? `${r.gen_tps.toFixed(1)} t/s` : '— t/s';
    const wh = typeof r.wh_per_ktok === 'number' ? ` · ${r.wh_per_ktok.toFixed(2)} Wh/1k` : '';
    const adv = r.tier === 'advisory' ? ' · advisory' : '';
    return `${r.hostname || String(r.agent_id || '').slice(0, 8)} · ${tps}${wh} · ${_ago(r.age_s)} ago${adv}`;
  });
}

// Placement-basis chip (#907): the pick's tier (measured / advisory /
// capacity only) with the ranked table in its title; null when there is no pick.
function basisChip(entry, status) {
  if (!status || !status.basis) return null;
  const rows = status.speed || [];
  const pick = rows.find(r => r.agent_id === status.pick);
  const host = pick ? pick.hostname : '';
  let text, cls;
  if (status.basis === 'measured') { text = `measured · ${host}`; cls = 'pill info'; }
  else if (status.basis === 'advisory') { text = `advisory · ${host}`; cls = 'pill dim'; }
  else { text = 'capacity only'; cls = 'pill dim'; }
  const chip = el('span', cls + ' ap-basis-chip');
  chip.appendChild(el('span', 't', text));
  chip.tabIndex = 0;
  const objective = (RANK_BY.find(o => o.v === (entry.rank_by || 'speed')) || RANK_BY[0]).label;
  const lines = [`ranked by ${objective === 'capacity' ? 'capacity only' : 'measured ' + objective}`];
  if (rows.length) lines.push(..._speedLines(rows));
  else lines.push('no live benchmark run for this model yet');
  chip.setAttribute('data-tip', lines.join('\n'));
  return chip;
}

// "↗" to Benchmark · Live with the autopilot ranking on, to refresh the table.
function benchLink(entry) {
  if ((entry.provider || 'llama') !== 'llama' || !entry.model) return null;
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'ib ap-bench-link';
  b.textContent = '↗';
  b.setAttribute('data-tip', 'Refresh the measured table in Benchmark · Live');
  b.addEventListener('click', (ev) => {
    ev.preventDefault();
    if (typeof toolsDeepLink === 'function') toolsDeepLink('benchmark', entry.model, { fleet: true });
  });
  return b;
}

// ── DOM wiring (untested glue) ─────────────────────────────────────────

let _lastState = null;
let _lastPlanTs = null;
let _tickPeriodS = 30;

// "last plan 9:13 PM · next in 47 s" for the card header.
function _planMetaText(lastTs, periodS, now) {
  if (!lastTs) return 'no plan yet';
  const d = new Date(lastTs * 1000);
  let h = d.getHours(); const ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12;
  const t = `${h}:${String(d.getMinutes()).padStart(2, '0')} ${ap}`;
  const left = Math.max(0, Math.round(lastTs + periodS - now));
  return `last plan ${t} · next in ${left} s`;
}

function _renderPlanMeta() {
  const el = document.getElementById('apPlanMeta');
  if (!el) return;
  el.replaceChildren();
  const txt = _planMetaText(_lastPlanTs, _tickPeriodS, Date.now() / 1000);
  const parts = txt.split(/(\d+:\d\d [AP]M|\d+ s)/);
  parts.forEach(p => {
    if (!p) return;
    if (/^\d+:\d\d [AP]M$|^\d+ s$/.test(p)) { const b = document.createElement('b'); b.textContent = p; el.appendChild(b); }
    else el.appendChild(document.createTextNode(p));
  });
}
let _lastProposals = [];
let _lastEntryStatus = {};
let _wired = false;
// True once the editor has unsaved user edits; blocks the 10s poll from
// clobbering them (#472). Cleared on init() and on a successful save().
let _dirty = false;

function _markDirty() { _dirty = true; _renderDirtyNote(); }

// Delegated input/change handler: flags the edited row, then marks dirty.
function _onEntryEdit(ev) {
  const t = ev.target;
  const row = t && t.closest ? t.closest('#apEntriesBody .ap-entry-row') : null;
  if (!row) return;
  row.dataset.edited = '1';
  _markDirty();
}

function _visible() {
  return typeof _activeTab !== 'undefined' && _activeTab === 'admin' &&
    typeof _subTabState !== 'undefined' && _subTabState.admin === 'routing';
}

function _setStatus(msg, isErr) {
  const s = document.getElementById('apSaveStatus');
  if (!s) return;
  s.style.color = isErr ? 'var(--bad-text)' : 'var(--fg-muted)';
  s.textContent = msg;
}

function _renderEntries() {
  const body = document.getElementById('apEntriesBody');
  if (!body || !_lastState) return;
  body.replaceChildren();
  const entries = _lastState.entries || [];
  if (!entries.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 10;
    td.appendChild(el('div', 'm-empty', 'No autopilot entries — add one to declare a desired model placement.'));
    tr.appendChild(td);
    body.appendChild(tr);
  }
  entries.forEach(entry => {
    const row = entryRow(entry);
    const cell = row.querySelector('.ap-entry-status');
    if (cell) _fillStatusCell(cell, entry);
    body.appendChild(row);
  });
}

// Hostname for an agent id: catalog first, then the status' speed rows.
function _hostName(aid, status) {
  const a = _catalog.agents.find(x => x && x.agent_id === aid);
  if (a && a.hostname) return a.hostname;
  const r = ((status && status.speed) || []).find(x => x.agent_id === aid);
  return (r && r.hostname) || String(aid || '').slice(0, 8);
}

// Beside an "auto" placement toggle: the host the planner lands on (#907).
function _fillPlacePick(row, entry, status) {
  const pick = row && row.querySelector('.ap-place-pick');
  if (!pick) return;
  const show = (entry.placement || 'auto') === 'auto' && status && status.pick;
  pick.textContent = show ? `→ ${_hostName(status.pick, status)}` : '';
  pick.hidden = !show;
  if (show) {
    pick.setAttribute('data-tip', `${_hostName(status.pick, status)} — ` + ((status.placed || 0) > 0
      ? 'where this entry is placed now (best-ranked copy).'
      : 'the host the planner would try first.'));
  }
}

function _fillStatusCell(cell, entry) {
  cell.replaceChildren();
  cell.appendChild(_chipFor(entry));
  _fillPlacePick(cell.closest('tr'), entry, _lastEntryStatus[_entryKey(entry)]);
  const basis = basisChip(entry, _lastEntryStatus[_entryKey(entry)]);
  const link = benchLink(entry);
  if (!basis && !link) return;
  const row = el('div', 'ap-basis-row');
  if (basis) row.appendChild(basis);
  if (link) row.appendChild(link);
  cell.appendChild(row);
}

function _renderDirtyNote() {
  const n = document.getElementById('apDirtyNote');
  if (n) n.textContent = _dirty ? 'unsaved changes' : '';
}

// The plan card shows only while a proposal waits or an entry is on semi (#909).
function _planCardRelevant(state, proposals) {
  if (proposals && proposals.length) return true;
  return ((state && state.entries) || []).some(e => (e.failover || 'semi') === 'semi');
}

function _renderProposals() {
  const card = document.getElementById('apProposalsCard');
  if (card) card.hidden = !_planCardRelevant(_lastState, _lastProposals);
  const body = document.getElementById('apProposalsBody');
  if (!body) return;
  body.replaceChildren();
  const pill = document.getElementById('apProposalsPill');
  if (pill) {
    pill.className = 'pill ' + (_lastProposals.length ? 'warn' : 'dim');
    pill.textContent = `${_lastProposals.length} waiting`;
  }
  if (!_lastProposals.length) {
    body.appendChild(el('div', 'rt-pp m-empty', 'No plan waiting.'));
    return;
  }
  _lastProposals.forEach(p => {
    body.appendChild(proposalRow(p, { onApply: applyProposal, onDismiss: dismissProposal }));
  });
}

function _chipFor(entry) {
  return statusChip(entry, _lastProposals, _lastEntryStatus[_entryKey(entry)]);
}

// Repaints the status chip of every row the operator has not edited, from
// the latest poll; edited rows keep their last chip until save() or init().
function _refreshStatusChips() {
  const body = document.getElementById('apEntriesBody');
  if (!body) return;
  body.querySelectorAll('.ap-entry-row').forEach(row => {
    if (row.dataset.edited) return;
    const cell = row.querySelector('.ap-entry-status');
    if (cell) _fillStatusCell(cell, _entryFromRow(row));
  });
}

function _render() {
  // Proposals, plan meta and unedited status chips always follow the poll;
  // the editor's controls only take server state while clean.
  _renderProposals();
  _renderPlanMeta();
  if (typeof adminRenderRoutingSummary === 'function') adminRenderRoutingSummary();
  if (_dirty) {
    _refreshStatusChips();
  } else {
    const toggle = document.getElementById('apEnabledToggle');
    if (toggle && _lastState) _setToggle(toggle, !!_lastState.enabled);
    const protect = document.getElementById('apProtectToggle');
    if (protect && _lastState) _setToggle(protect, !!_lastState.protect_unmanaged);
    _renderEntries();
  }
  _renderDirtyNote();
}

// Providers with a /api/admin/<name>-models endpoint (same one admin.js's
// pin editor uses — pool_provider_names() server-side; lms since #479).
const _MODEL_LIST_PROVIDERS = ['llama', 'vllm', 'lms'];

// Guards against worker-thread pileup on a slow/flapping fleet (#472):
// the backend handler is a sequential per-agent fan-out with 5s timeouts,
// so a 10s poll cadence can otherwise stack overlapping refreshes.
let _catalogInFlight = false;
let _catalogLastRefresh = 0;
const _CATALOG_MIN_INTERVAL_MS = 30000;

// Refreshes the model/placement datalist source. Skips if a refresh is
// already running, and skips a non-forced call inside the 30s floor —
// init() (tab entry) passes force=true so re-entry always gets fresh lists.
async function _refreshCatalog(force) {
  if (_catalogInFlight) return;
  if (!force && Date.now() - _catalogLastRefresh < _CATALOG_MIN_INTERVAL_MS) return;
  _catalogInFlight = true;
  try {
    const models = { ..._catalog.models };
    await Promise.all(_MODEL_LIST_PROVIDERS.map(async prov => {
      try {
        const r = await fetch(`/api/admin/${prov}-models`);
        if (!r.ok) return;
        const d = await r.json();
        models[prov] = d.models || [];
      } catch (_) { /* keep the previous list for this provider */ }
    }));
    // _adminAgentsCache is admin.js's agent cache (same script scope, kept
    // fresh by its own 20s refresh) — reused rather than a parallel fetch.
    const agents = typeof _adminAgentsCache !== 'undefined' ? _adminAgentsCache : _catalog.agents;
    setCatalog({ models, agents });
    _catalogLastRefresh = Date.now();
  } finally {
    _catalogInFlight = false;
  }
}

async function fetchState(forceCatalog) {
  // Runs alongside the state fetch (not serially); awaited below so a
  // refresh that actually ran finishes before entries render. A skipped
  // refresh resolves immediately, so this costs nothing when guarded off.
  const catalogP = _refreshCatalog(forceCatalog);
  try {
    const r = await fetch('/api/autopilot');
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    _lastState = d.state || { enabled: false, entries: [], hosts: {} };
    _lastPlanTs = d.last_plan_ts || null;
    if (d.tick_period_s) _tickPeriodS = Number(d.tick_period_s);
    _lastProposals = d.proposals || [];
    _lastEntryStatus = d.entry_status || {};
    await catalogP;
    _render();
  } catch (e) {
    _setStatus('load failed: ' + e.message, true);
  }
}

async function save() {
  const body = document.getElementById('apEntriesBody');
  const toggle = document.getElementById('apEnabledToggle');
  if (!body) return;
  const state = {
    enabled: _toggleOn(toggle),
    protect_unmanaged: _toggleOn(document.getElementById('apProtectToggle')),
    entries: readEntries(body),
    hosts: (_lastState && _lastState.hosts) || {},
    speed_max_age_days: (_lastState && _lastState.speed_max_age_days) || undefined,
  };
  _setStatus('saving…');
  try {
    const r = await fetch('/api/autopilot', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(state),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { _setStatus('✗ ' + (d.error || ('HTTP ' + r.status)), true); return; }
    _lastState = d.state || state;
    _dirty = false;
    _renderDirtyNote();
    _setStatus('✓ saved');
    _render();
  } catch (e) {
    _setStatus('✗ ' + e.message, true);
  }
}

// POSTs one proposal action; a refusal shows its reason on the status line.
async function _postProposal(id, verb) {
  try {
    const r = await fetch(`/api/autopilot/proposals/${encodeURIComponent(id)}/${verb}`, { method: 'POST' });
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      _setStatus('✗ ' + (d.error || ('HTTP ' + r.status)), true);
    }
  } catch (e) {
    _setStatus('✗ ' + e.message, true);
  }
  fetchState();
}

async function applyProposal(id) {
  await _postProposal(id, 'apply');
}

async function dismissProposal(id) {
  await _postProposal(id, 'dismiss');
}

// Surfaces the tick result on apSaveStatus; zero actions only reads as
// "satisfied" when nothing is blocked, else reports the blocked count (#472).
async function planNow() {
  try {
    const r = await fetch('/api/autopilot/tick', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      _setStatus('✗ plan failed: ' + (d.error || ('HTTP ' + r.status)), true);
    } else {
      const actions = d.actions || [];
      const proposals = d.proposals || [];
      if (actions.length) {
        _setStatus(`plan: ${actions.length} action(s), ${proposals.length} waiting for approval`);
      } else {
        const blocked = Object.values(d.entry_status || {}).filter(s => s && s.blocked).length;
        _setStatus(blocked
          ? `plan: no plannable actions — ${blocked} entr${blocked === 1 ? 'y' : 'ies'} blocked (see status chips)`
          : 'plan: no actions needed — desired state satisfied');
      }
    }
  } catch (e) {
    _setStatus('✗ plan failed: ' + e.message, true);
  }
  fetchState();
}

function addEntry() {
  const body = document.getElementById('apEntriesBody');
  if (!body) return;
  _dirty = true;
  const empty = body.querySelector('td .m-empty');
  if (empty) body.replaceChildren();
  const row = entryRow({ model: '', provider: 'llama', placement: 'auto',
    failover: 'semi', priority: 100, min_replicas: 1, max_replicas: 1 });
  row.dataset.edited = '1';
  body.appendChild(row);
  _renderDirtyNote();
}

function _wire() {
  if (_wired) return;
  _wired = true;
  const save_ = document.getElementById('apSaveBtn');
  if (save_) save_.addEventListener('click', save);
  const add_ = document.getElementById('apAddEntryBtn');
  if (add_) add_.addEventListener('click', addEntry);
  const plan_ = document.getElementById('apPlanNowBtn');
  if (plan_) plan_.addEventListener('click', planNow);
  const refresh_ = document.getElementById('apProposalsRefreshBtn');
  if (refresh_) refresh_.addEventListener('click', fetchState);
  _wireHelp();
  // Delegated at document level so it covers rows added after wiring —
  // typing (input) and select/checkbox changes (change) both mark dirty.
  document.addEventListener('input', _onEntryEdit);
  document.addEventListener('change', _onEntryEdit);
  ['apEnabledToggle', 'apProtectToggle'].forEach(id => {
    const toggle_ = document.getElementById(id);
    if (!toggle_) return;
    toggle_.addEventListener('change', _markDirty);
    if (toggle_.tagName === 'BUTTON') {
      toggle_.addEventListener('click', () => {
        _setToggle(toggle_, !_toggleOn(toggle_));
        _markDirty();
        _renderDirtyNote();
      });
    }
  });
}

// Help dialog (#907): the "How placement works" overlay under the card.
function openHelp() {
  const ov = document.getElementById('apHelpOverlay');
  if (!ov) return;
  ov.classList.add('open');
  const x = document.getElementById('apHelpClose');
  if (x) x.focus();
}
function closeHelp() {
  const ov = document.getElementById('apHelpOverlay');
  if (ov) ov.classList.remove('open');
}
// Delegated at document level so it survives any re-render of the card.
function _wireHelp() {
  document.addEventListener('click', (ev) => {
    const t = ev.target;
    if (!t || !t.closest) return;
    if (t.closest('#apHelpBtn')) openHelp();
    else if (t.closest('#apHelpClose') || t.id === 'apHelpOverlay') closeHelp();
  });
  document.addEventListener('keydown', (ev) => {
    const ov = document.getElementById('apHelpOverlay');
    if (ev.key === 'Escape' && ov && ov.classList.contains('open')) closeHelp();
  });
}

// Called on sub-tab entry (mirrors adminAuditLoad/initReportCard). Forces
// the catalog refresh past the 30s floor so re-entry always sees fresh
// model/agent lists; returns the promise so callers/tests can await it.
function init() {
  _wire();
  _dirty = false;
  return fetchState(true);
}

// Called by the boot-time 10s setInterval; only fetches while the
// admin Routing sub-tab is actually visible.
function poll() {
  if (!_visible()) return;
  fetchState();
}

const AP = { entryRow, readEntries, proposalRow, statusChip, basisChip, benchLink, setCatalog, init, poll, save, planCardRelevant: _planCardRelevant,
             openHelp, closeHelp,
             addEntry, applyProposal, dismissProposal, planNow, fetchState,
             state: () => _lastState, proposals: () => _lastProposals };

if (typeof root !== 'undefined') root.AP = AP;
if (typeof module !== 'undefined' && module.exports) module.exports.AP = AP;

})(typeof window !== 'undefined' ? window : globalThis);
