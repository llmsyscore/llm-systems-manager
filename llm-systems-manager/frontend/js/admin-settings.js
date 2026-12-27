// Admin → Settings sub-tab (#606, redesigned #797, rail layout #945): a group
// rail with a single pane, client-side validation and a sticky save bar.
(() => {
  'use strict';

  let _data = null;
  let _entryByPath = new Map();
  let _gatewayModels = [];
  let _gatewayInfo = {};        // id -> {provider, hosts, loaded} from the Tower model index
  const _SERVER = { llama: 'llama.cpp', lms: 'LM Studio', vllm: 'vLLM' };
  function modelOptionText(id) {
    if (id === 'auto') return 'auto';
    const i = _gatewayInfo[id];
    if (!i) return _gatewayModels.includes(id) ? id : `${id} · not available`;
    const where = [_SERVER[i.provider] || i.provider, (i.hosts || []).join(', ')].filter(Boolean).join(' · ');
    return `${id}${where ? ' · ' + where : ''}${i.loaded ? ' · loaded' : ''}`;
  }
  const _dirty = new Map();     // path -> raw value to submit (null = clear/default)
  const _invalid = new Map();   // path -> message
  const _toolsOpen = new Set();  // chips paths whose editor is expanded
  const MOST_USED = '__most_used__';
  let _group = MOST_USED;       // active rail group key
  let _filter = '';
  // Rail nesting (#1098): parent keys the operator opened / closed by hand.
  const NAV_STATE_KEY = 'st.navOpen';
  const _navOpen = new Set(), _navClosed = new Set();
  try {
    const saved = JSON.parse(localStorage.getItem(NAV_STATE_KEY) || '{}');
    (saved.open || []).forEach(k => _navOpen.add(k));
    (saved.closed || []).forEach(k => _navClosed.add(k));
  } catch (_) { /* private mode */ }
  function navSave() {
    try { localStorage.setItem(NAV_STATE_KEY, JSON.stringify({ open: [..._navOpen], closed: [..._navClosed] })); } catch (_) { /* private mode */ }
  }
  let _towerState = null, _towerBusy = false, _towerAt = 0, _towerPoll = 0;
  let _teleState = null, _teleAt = 0, _teleSending = false;
  // Conversation eval + curated models (#1047): one read each, polled while a job runs.
  let _towerGetHidden = '', _towerGetKey = '', _towerGetAgent = '';
  let _towerEval = null, _towerModels = null, _towerExtrasAt = 0, _towerExtrasPoll = 0, _towerActBusy = '';

  const esc = s => _esc(String(s ?? ''));
  const $ = id => document.getElementById(id);

  async function load() {
    if (_dirty.size && !(await _themedConfirm({ title: 'Discard unsaved settings changes?',
      bodyHtml: 'Your unsaved changes will be lost.', confirmLabel: 'Discard', danger: true }))) return;
    _dirty.clear();
    _invalid.clear();
    _towerAt = 0; _towerExtrasAt = 0;   // the Tower rows re-read on every entry too
    _teleAt = 0;
    const root = $('adminSettingsRoot');
    if (!root) return;
    try {
      const r = await fetch('/api/admin/settings');
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      _data = await r.json();
      if (!_data.ok) throw new Error(_data.error || 'request failed');
    } catch (e) {
      root.innerHTML = `<div class="card"><div class="card-b" style="color:var(--bad-text);">`
        + `Failed to load settings — ${esc(e && e.message || e)}</div></div>`;
      return;
    }
    _entryByPath = new Map(_data.entries.map(e => [e.path, e]));
    if (_data.entries.some(e => e.datalist === 'gateway_models')) {
      try {
        const r = await fetch('/api/gateway/v1/models');
        const d = r.ok ? await r.json() : {};
        _gatewayModels = (d.data || []).map(m => m.id).filter(Boolean);
      } catch (_) { _gatewayModels = []; }
    }
    const keys = orderedGroups().map(g => g.key);
    if (!keys.includes(_group)) _group = keys[0] || MOST_USED;
    render();
  }

  // Sets the active rail group and clears any active filter, then renders.
  function selectGroup(key) {
    _group = key;
    const parent = parentOf(key);
    _navClosed.delete(key);
    if (parent) _navClosed.delete(parent);
    navSave();
    const f = $('stFilter');
    if (f && f.value) f.value = '';
    _filter = '';
    render();
  }

  // Deep link from another module's "Settings" link: selects a group and
  // scrolls the pane into view only if it's currently above the scroller.
  function openGroup(key) {
    selectGroup(key);
    const pane = $('adminSettingsRoot');
    if (!pane) return;
    const scroller = pane.closest('#adminTab') || document.scrollingElement;
    if (pane.getBoundingClientRect().top < scroller.getBoundingClientRect().top) {
      pane.scrollIntoView({ block: 'start' });
    }
  }

  // ── topology helpers ──────────────────────────────────────────────
  function aeUnavailable() {
    const t = (_data && _data.topology) || {};
    return !!t.split && !t.ae_config_reachable;
  }
  function aeLocked(e) { return e.service === 'alarm_engine' && aeUnavailable(); }

  function defaults() { return (_data && _data.defaults) || {}; }
  function defsOf(opt) { return (opt && opt.defs) || defaults(); }
  function hasDefault(e, opt) { return Object.prototype.hasOwnProperty.call(defsOf(opt), e.path); }

  function serverValue(e) {
    const v = _data.values[e.path];
    if (v !== undefined) return v;
    if (hasDefault(e)) return defaults()[e.path];
    if (e.nullable) return null;
    return isList(e) ? [] : (e.type === 'bool' ? false : '');
  }
  function isList(e) { return e.type === 'list' || e.type === 'chips'; }
  function shownValue(e) {
    if (_dirty.has(e.path)) return _dirty.get(e.path);
    return serverValue(e);
  }
  function choiceLabel(e, c) { return (e && e.labels && e.labels[c]) || c; }
  function fmtVal(v, e) {
    if (v === null || v === undefined) return 'unset';
    if (e && e.type === 'choice' && e.labels && e.labels[v] !== undefined) return String(e.labels[v]);
    if (Array.isArray(v) && e && e.exclude) return v.length ? `all but ${v.join(', ')}` : 'all';
    if (Array.isArray(v)) return v.join(', ') || 'empty';
    if (typeof v === 'boolean') return v ? 'on' : 'off';
    return String(v) === '' ? 'blank' : String(v);
  }

  // ── field rendering ───────────────────────────────────────────────
  // "Idle poll interval (s)" → {label: "Idle poll interval", unit: "s"}.
  function splitUnit(e) {
    const m = /^(.*?)\s*\(([^()]{1,12})\)\s*$/.exec(e.label || '');
    if (m && (e.type === 'int' || e.type === 'float')) return { label: m[1], unit: m[2] };
    return { label: e.label || e.path, unit: '' };
  }
  function firstSentence(s) {
    const t = String(s || '').trim();
    const i = t.search(/\.(\s|$)/);
    return i === -1 ? t : t.slice(0, i);
  }

  function tagHtml(e) {
    if (e.service === 'alarm_engine') return ' <span class="tag ae">alarm engine</span>';
    if (e.service === 'both') return ' <span class="tag both">both hosts</span>';
    return '';
  }

  function secretChip(e, secrets) {
    const st = (secrets || {})[e.path];
    const cls = st === 'set' ? 'ok' : (st ? 'dim' : 'dim');
    return `<span class="pill ${cls}">${st ? (st === 'set' ? 'set' : 'not set') : 'unknown'}</span>`;
  }

  function secretControl(e, opt) {
    const p = esc(e.path);
    const isSet = ((opt.secrets || {})[e.path] || 'unset') === 'set';
    const clear = isSet
      ? `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" data-clear="${p}">Clear</button>` : '';
    if (e.type === 'list') {
      return `<div class="st-secret st-secret--list">`
        + `<div class="st-secret-head row">${secretChip(e, opt.secrets)}${clear}</div>`
        + `<textarea class="st-ta st-input" data-path="${p}" rows="2" `
        + `placeholder="${isSet ? 'one per line — replaces all' : 'one per line'}"></textarea></div>`;
    }
    return `<div class="row st-secret st-secret--inline">${secretChip(e, opt.secrets)}`
      + `<input type="password" class="st-in w st-input" data-path="${p}" autocomplete="new-password" `
      + `placeholder="${isSet ? 'enter a new value to replace' : 'enter value'}">${clear}</div>`;
  }

  // ── chips ("Available tools") control ─────────────────────────────
  // `exclude` entries store the off-list, so on = not listed.
  function toolOn(e, cur, c) { return e.exclude ? !cur.includes(c) : cur.includes(c); }
  function toolList(e) {
    const v = shownValue(e);
    return Array.isArray(v) ? v : [];
  }

  // [title, choices] pairs from e.groups; ungrouped choices fall under "Other".
  function toolGroups(e) {
    const all = e.choices || [];
    if (!e.groups) return [['Tools', all]];
    const seen = new Set();
    const out = [];
    Object.keys(e.groups).forEach(title => {
      const list = (e.groups[title] || []).filter(c => all.includes(c));
      list.forEach(c => seen.add(c));
      if (list.length) out.push([title, list]);
    });
    const rest = all.filter(c => !seen.has(c));
    if (rest.length) out.push(['Other', rest]);
    return out;
  }

  function toolsSummary(e, cur) {
    const all = e.choices || [];
    const off = all.filter(c => !toolOn(e, cur, c));
    const noun = /checks_disabled$/.test(e.path) ? 'checks' : 'tools';
    const head = esc(`${all.length - off.length} of ${all.length} ${noun} on`);
    const names = off.map(c => choiceLabel(e, c)).join(', ');
    return off.length ? `${head} · off: <span class="nm">${esc(names)}</span>` : head;
  }

  function toolsGroupsHtml(e, cur) {
    return toolGroups(e).map(([title, list]) => {
      const on = list.filter(c => toolOn(e, cur, c)).length;
      const boxes = list.map(c => {
        const chipOn = toolOn(e, cur, c);
        return `<button type="button" class="st-tool-chip${chipOn ? ' on' : ''}" data-tool="${esc(c)}" `
          + `aria-pressed="${chipOn}">${esc(choiceLabel(e, c))}</button>`;
      }).join('');
      return `<section class="st-tools-grp"><h5>${esc(title)}<span class="cnt">${on}/${list.length}</span>`
        + '<button type="button" class="lnk" data-tools-all="on">All on</button>'
        + '<button type="button" class="lnk" data-tools-all="off">All off</button></h5>'
        + `<div class="st-tools-grid">${boxes}</div></section>`;
    }).join('');
  }

  // Refreshes the summary, group counts and chips from the current value.
  function paintTools(e) {
    const cur = toolList(e);
    document.querySelectorAll(`.st-tools[data-path="${CSS.escape(e.path)}"]`).forEach(box => {
      const sum = box.querySelector('.st-tools-sum');
      if (sum) sum.innerHTML = toolsSummary(e, cur);
      box.querySelectorAll('.st-tools-grp').forEach(grp => {
        const chips = [...grp.querySelectorAll('[data-tool]')];
        chips.forEach(chip => {
          const on = toolOn(e, cur, chip.dataset.tool);
          chip.classList.toggle('on', on);
          chip.setAttribute('aria-pressed', String(on));
        });
        const cnt = grp.querySelector('.cnt');
        if (cnt) cnt.textContent = `${chips.filter(c => c.classList.contains('on')).length}/${chips.length}`;
      });
    });
  }

  // Recomputes the stored list from the editor's toggle chips.
  function writeTools(box) {
    const entry = box && _entryByPath.get(box.dataset.path);
    if (!entry) return;
    const on = [...box.querySelectorAll('[data-tool]')].filter(chip => chip.classList.contains('on')).map(chip => chip.dataset.tool);
    noteChange(entry, entry.exclude ? (entry.choices || []).filter(c => !on.includes(c)) : on);
    paintField(entry);
    updateSaveBar();
  }

  function controlHtml(e, opt) {
    const p = esc(e.path);
    let v = opt.shown(e);
    // A cleared choice shows the default it will take, never the first option.
    if (v === null && e.type === 'choice' && hasDefault(e, opt)) v = defsOf(opt)[e.path];
    const dirty = opt.dirty && opt.dirty.has(e.path) ? ' dirty' : '';
    const { unit } = splitUnit(e);
    if (e.type === 'bool') {
      const on = v === true;
      return `<button type="button" class="mc-toggle st-input${on ? ' on' : ''}" data-path="${p}" `
        + `data-type="bool" aria-pressed="${on}"><span class="track"></span>`
        + `<span class="tlbl">${on ? 'On' : 'Off'}</span></button>`;
    }
    if (e.type === 'choice') {
      return `<div class="row"><select class="sel st-input${dirty}" data-path="${p}">`
        + (e.choices || []).map(c =>
          `<option value="${esc(c)}"${String(c) === String(v) ? ' selected' : ''}>${esc(choiceLabel(e, c))}</option>`).join('')
        + '</select></div>' + `<div class="st-sub">${defaultHtml(e, opt)}${resetHtml(e, opt)}</div>`;
    }
    const fromDom = !!(opt.dirty && opt.dirty.has(e.path));
    if (e.type === 'chips') {
      const cur = Array.isArray(v) ? v : [];
      const open = _toolsOpen.has(e.path);
      return `<div class="st-tools${dirty}${open ? ' open' : ''}" data-path="${p}" role="group">`
        + `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" data-tools-edit>${open ? 'Done' : 'Edit'}</button>`
        + `<span class="st-tools-sum">${toolsSummary(e, cur)}</span>`
        + (open ? toolsGroupsHtml(e, cur) : '') + '</div>'
        + `<div class="st-sub">${defaultHtml(e, opt)}${resetHtml(e, opt)}</div>`;
    }
    if (e.type === 'list') {
      return `<textarea class="st-ta st-input${dirty}" data-path="${p}" rows="3" `
        + `placeholder="one per line">${fromDom ? '' : esc((v || []).join('\n'))}</textarea>`;
    }
    if (e.datalist === 'gateway_models') {
      const cur = (v === null || v === undefined || v === '') ? 'auto' : String(v);
      const opts = ['auto'].concat(_gatewayModels.filter(m => m !== 'auto'));
      if (!opts.includes(cur)) opts.push(cur);
      return `<div class="row"><select class="sel st-input${dirty}" data-path="${p}">`
        + opts.map(c => `<option value="${esc(c)}"${c === cur ? ' selected' : ''}>${esc(modelOptionText(c))}</option>`).join('')
        + '</select></div>' + `<div class="st-sub">${defaultHtml(e, opt)}${resetHtml(e, opt)}</div>`;
    }
    const numeric = e.type === 'int' || e.type === 'float';
    const cls = numeric ? 'st-in' : 'st-in w';
    const ph = e.nullable ? 'inherit' : (hasDefault(e, opt) ? String(defsOf(opt)[e.path] ?? '') : '');
    const val = (v === null || v === undefined) ? '' : (Array.isArray(v) ? v.join(', ') : String(v));
    return `<div class="row"><input type="text" class="${cls} st-input${dirty}" data-path="${p}" `
      + `inputmode="${numeric ? 'numeric' : 'text'}" value="${fromDom ? '' : esc(val)}" placeholder="${esc(ph)}">`
      + (unit ? `<span class="unit">${esc(unit)}</span>` : '') + '</div>'
      + `<div class="st-sub">${defaultHtml(e, opt)}${resetHtml(e, opt)}</div>`;
  }

  // ── joined controls: a setting drawn inside another setting's row ──
  const TIME_PRESETS = ['00:00', '03:00', '06:00', '08:00', '12:00', '17:00', '18:00'];
  function partsOf(host) {
    return ((_data && _data.entries) || []).filter(x => x.joins === host.path);
  }
  function joinShown(part, opt) {
    if (!part.show_when) return true;
    const host = _entryByPath.get(part.joins);
    return !!host && part.show_when.includes(String(opt.shown(host)));
  }
  function joinControl(e, opt) {
    const p = esc(e.path), v = opt.shown(e);
    if (e.type === 'choice') {
      return `<select class="sel st-input" data-path="${p}" aria-label="${esc(e.label)}">`
        + (e.choices || []).map(c =>
          `<option value="${esc(c)}"${String(c) === String(v) ? ' selected' : ''}>${esc(choiceLabel(e, c))}</option>`).join('')
        + '</select>';
    }
    if (e.type === 'time') {
      const cur = String(v || ''), preset = TIME_PRESETS.includes(cur);
      return `<select class="sel" data-time-for="${p}" aria-label="${esc(e.label)}">`
        + TIME_PRESETS.map(t => `<option${t === cur ? ' selected' : ''}>${t}</option>`).join('')
        + `<option value="custom"${preset ? '' : ' selected'}>Custom…</option></select>`
        + `<span class="st-join-under"${preset ? ' hidden' : ''}><span class="st-join-w">time</span>`
        + `<input type="time" class="st-in st-input" data-path="${p}" value="${esc(cur)}" `
        + `aria-label="${esc(e.label)}, custom"></span>`;
    }
    if (e.span === 'hours') {
      const n = Number(v) || 0, days = n >= 24 && n % 24 === 0;
      return `<input type="number" class="st-in" data-span-for="${p}" min="1" value="${days ? n / 24 : n}" aria-label="${esc(e.label)}">`
        + `<select class="sel" data-span-unit="${p}" aria-label="Unit"><option value="1"${days ? '' : ' selected'}>hours</option>`
        + `<option value="24"${days ? ' selected' : ''}>days</option></select>`
        + `<input type="hidden" class="st-input" data-path="${p}" value="${esc(String(v ?? ''))}">`;
    }
    const val = (v === null || v === undefined) ? '' : String(v);
    return `<input type="text" class="st-in st-input" data-path="${p}" value="${esc(val)}" aria-label="${esc(e.label)}">`;
  }
  function joinsHtml(host, opt) {
    return partsOf(host).map(part => {
      const err = opt.invalid && opt.invalid.get(part.path);
      return `<span class="settings-row st-join${err ? ' invalid' : ''}"${part.span ? ' data-span' : ''} data-path="${esc(part.path)}" `
        + `data-label="${esc(part.label)}"${joinShown(part, opt) ? '' : ' hidden'}>`
        + (part.word ? `<span class="st-join-w">${esc(part.word)}</span>` : '')
        + joinControl(part, opt) + (err ? `<div class="err">${esc(err)}</div>` : '') + '</span>';
    }).join('');
  }
  // Helper inputs of a joined control write through to its real .st-input; true when handled.
  function onJoinHelper(ev) {
    const t = ev.target;
    const fire = el => el.dispatchEvent(new Event('input', { bubbles: true }));
    if (t.dataset.timeFor) {
      const inp = t.parentNode.querySelector(`.st-input[data-path="${CSS.escape(t.dataset.timeFor)}"]`);
      if (!inp) return true;
      inp.parentNode.hidden = t.value !== 'custom';
      if (t.value !== 'custom') { inp.value = t.value; fire(inp); } else inp.focus();
      return true;
    }
    const path = t.dataset.spanFor || t.dataset.spanUnit;
    if (path) {
      const box = t.parentNode;
      const n = Number(box.querySelector('[data-span-for]').value), mult = Number(box.querySelector('[data-span-unit]').value);
      const inp = box.querySelector(`.st-input[data-path="${CSS.escape(path)}"]`);
      inp.value = Number.isFinite(n) && n > 0 ? String(n * mult) : '';
      fire(inp);
      return true;
    }
    return false;
  }
  function paintJoins(host) {
    const opt = { shown: shownValue };
    partsOf(host).forEach(part => {
      document.querySelectorAll(`.st-join[data-path="${CSS.escape(part.path)}"]`).forEach(n => { n.hidden = !joinShown(part, opt); });
    });
  }

  // "default 0" / "cleared → default 0" once the field differs from its default.
  function defaultHtml(e, opt) {
    if (e.secret || !hasDefault(e, opt)) return '';
    const d = defsOf(opt)[e.path], dv = fmtVal(d, e);
    const v = opt.shown(e);
    if (opt.dirty && opt.dirty.get(e.path) === null) {
      return `<span class="dflt" data-dflt="${esc(e.path)}" title="default ${esc(dv)}">cleared → default <b>${esc(dv)}</b></span>`;
    }
    if (JSON.stringify(v) === JSON.stringify(d)) return `<span class="dflt" data-dflt="${esc(e.path)}"></span>`;
    return `<span class="dflt" data-dflt="${esc(e.path)}" title="default ${esc(dv)}">default <b>${esc(dv)}</b></span>`;
  }
  function resetHtml(e, opt) {
    if (e.secret || !hasDefault(e, opt)) return '';
    const v = opt.shown(e);
    const same = JSON.stringify(v) === JSON.stringify(defsOf(opt)[e.path]);
    if (same || (opt.dirty && opt.dirty.get(e.path) === null)) return '';
    return `<button type="button" class="ib" data-reset="${esc(e.path)}" data-tip="Reset to default">↺</button>`;
  }

  function driftHtml(e) {
    const d = _data && _data.drift && _data.drift[e.path];
    if (!d) return '';
    const detail = d.secret ? `local <b>${esc(d.local)}</b> / engine <b>${esc(d.ae)}</b>`
      : `local <b>${esc(fmtVal(d.local))}</b> / engine <b>${esc(fmtVal(d.ae))}</b>`;
    return `<div class="drift">Differs on the alarm-engine host — ${detail}</div>`;
  }

  function bothNoteHtml(e) {
    if (e.service === 'both' && aeUnavailable()) {
      return '<div class="drift">Saved locally — also update the alarm-engine host’s copy</div>';
    }
    return '';
  }

  function fieldHtml(e, opt) {
    const { label } = splitUnit(e);
    const isDirty = !!(opt.dirty && opt.dirty.has(e.path));
    const err = opt.invalid && opt.invalid.get(e.path);
    let control;
    if (opt.locked && opt.locked(e)) {
      const v = _data.values[e.path];
      const shown = e.secret ? secretChip(e, opt.secrets)
        : esc(v === undefined ? 'unknown' : (Array.isArray(v) ? v.join(', ') : String(v)));
      control = `<div class="row"><span class="lock">🔒 ${shown}</span></div>`
        + '<div class="st-sub help">read-only; see the alarm-engine notice above</div>';
    } else if (e.secret) {
      control = secretControl(e, opt);
    } else {
      control = controlHtml(e, opt);
      const joined = joinsHtml(e, opt);
      if (joined) control = control.replace('</div>', joined + '</div>');
    }
    return `<div class="settings-row st-fld${isDirty ? ' dirty' : ''}${err ? ' invalid' : ''}" `
      + `data-path="${esc(e.path)}" data-label="${esc(e.label)}">`
      + `<div class="st-lb"><label>${esc(label)}${tagHtml(e)}</label><small class="key">${esc(e.path)}</small>`
      + driftHtml(e) + bothNoteHtml(e) + '</div>'
      + `<div class="help">${esc(e.help || '')}</div>`
      + `<div class="st-ct">${control}${err ? `<div class="err">${esc(err)}</div>` : ''}</div></div>`;
  }

  // Sets typed values by property so a re-render never writes them into HTML strings.
  function applyDirtyValues(root, dirty, byPath) {
    dirty.forEach((val, path) => {
      const e = byPath.get(path);
      if (!e || e.secret || e.type === 'bool' || e.type === 'choice') return;
      const v = (val === null || val === undefined) ? '' : (Array.isArray(val) ? val.join('\n') : String(val));
      root.querySelectorAll(`.st-input[data-path="${CSS.escape(path)}"]`).forEach(el => { el.value = v; });
    });
  }

  // Standalone renderer reused by the Backups settings card (#797).
  function renderFields(entries, values, defs, over, extra) {
    const opt = Object.assign({
      defs: defs || defaults(),
      secrets: (_data && _data.secrets) || {},
      dirty: _dirty, invalid: _invalid, locked: aeLocked,
      shown: e => {
        if (_dirty.has(e.path)) return _dirty.get(e.path);
        if (values && values[e.path] !== undefined) return values[e.path];
        if (defs && Object.prototype.hasOwnProperty.call(defs, e.path)) return defs[e.path];
        return isList(e) ? [] : (e.type === 'bool' ? false : '');
      },
    }, over || {});
    const rows = entries.filter(e => !(e.joins && _entryByPath.has(e.joins)))
      .map(e => ({ path: e.path, html: fieldHtml(e, opt) }));
    // extra: {after, html} or a list of them — each lands right after its anchor field (or last).
    (Array.isArray(extra) ? extra : extra ? [extra] : []).forEach(x => {
      if (!x || !x.html) return;
      const at = rows.findIndex(r => r.path === x.after);
      rows.splice(at >= 0 ? at + 1 : rows.length, 0, { path: null, html: x.html });
    });
    return `<div class="st-rows">${rows.map(r => r.html).join('')}</div>`;
  }

  // ── validation ────────────────────────────────────────────────────
  function rangeText(e) {
    const kind = e.type === 'int' ? 'a whole number' : 'a number';
    if (e.min != null && e.max != null) return `Must be ${kind} from ${e.min} to ${e.max}.`;
    if (e.min != null) return `Must be ${kind} of at least ${e.min}.`;
    if (e.max != null) return `Must be ${kind} of at most ${e.max}.`;
    return `Must be ${kind}.`;
  }
  function validate(e, v) {
    if (v === null || v === undefined) return null;
    if (e.type === 'int' || e.type === 'float') {
      if (typeof v !== 'number' || !isFinite(v)) return rangeText(e);
      if (e.type === 'int' && !Number.isInteger(v)) return rangeText(e);
      if (e.min != null && v < e.min) return rangeText(e);
      if (e.max != null && v > e.max) return rangeText(e);
      return null;
    }
    if (e.type === 'time') return /^([01]\d|2[0-3]):[0-5]\d$/.test(String(v)) ? null : 'Enter a time like 03:00.';
    if (e.type === 'choice' && !(e.choices || []).includes(v)) {
      return `Must be one of: ${(e.choices || []).join(', ')}.`;
    }
    return null;
  }

  // ── group cards ───────────────────────────────────────────────────
  function groupMeta(entries) {
    const m = entries.filter(e => e.service === 'manager').length;
    const a = entries.filter(e => e.service === 'alarm_engine').length;
    const b = entries.filter(e => e.service === 'both').length;
    const label = (m && a) || (m && b) || (!m && !a) ? (m && !a && !b ? 'manager' : 'both hosts')
      : (a ? 'alarm engine' : 'manager');
    const shared = label === 'both hosts' ? 0 : b;
    return `<b>${entries.length}</b> settings · ${label === 'manager' ? 'manager' : `<b>${label}</b>`}`
      + (shared ? ` · ${shared} shared` : '');
  }

  function matchesFilter(e) {
    if (!_filter) return true;
    const q = _filter.toLowerCase();
    return (e.label || '').toLowerCase().includes(q) || (e.path || '').toLowerCase().includes(q)
      || (e.help || '').toLowerCase().includes(q);
  }

  // Alphabetical top-level groups, each followed by its children in catalog order.
  function orderedGroups() {
    const common = _data.entries.some(e => e.common);
    const present = _data.groups.filter(g => _data.entries.some(e => e.group === g.key));
    const byTitle = (a, b) => a.title.localeCompare(b.title);
    const has = k => present.some(g => g.key === k);
    const out = [];
    present.filter(g => !g.parent || !has(g.parent)).sort(byTitle).forEach(g => {
      out.push({ ...g, parent: null });
      present.filter(c => c.parent === g.key).forEach(c => out.push(c));
    });
    return common ? [{ key: MOST_USED, title: 'Most used', parent: null }, ...out] : out;
  }
  function parentOf(key) { return (_data && _data.groups.find(g => g.key === key) || {}).parent || null; }
  function childrenOf(key) { return orderedGroups().filter(g => g.parent === key); }
  function navExpanded(key) {
    if (_filter) return true;
    if (_navClosed.has(key)) return false;
    return _navOpen.has(key) || _group === key || parentOf(_group) === key;
  }
  function navToggle(key) {
    if (navExpanded(key)) { _navClosed.add(key); _navOpen.delete(key); }
    else { _navOpen.add(key); _navClosed.delete(key); }
    navSave();
    const navEl = $('stNav');
    if (navEl) navEl.innerHTML = navHtml().nav;
    navEl?.querySelector(`button[data-group="${CSS.escape(key)}"]`)?.focus();
  }
  function entriesOf(key) {
    return key === MOST_USED ? _data.entries.filter(e => e.common) : _data.entries.filter(e => e.group === key);
  }
  function groupFlag(key, withChildren) {
    const paths = new Set([...(_data.restart_pending_paths || []), ...Object.keys(_data.drift || {})]);
    const keys = withChildren ? [key, ...childrenOf(key).map(c => c.key)] : [key];
    return keys.some(k => entriesOf(k).some(e => paths.has(e.path)));
  }
  function groupDirty(key, withChildren) {
    const keys = withChildren ? [key, ...childrenOf(key).map(c => c.key)] : [key];
    return keys.reduce((n, k) => n + entriesOf(k).filter(e => _dirty.has(e.path) || _invalid.has(e.path)).length, 0);
  }
  function navHtml() {
    const gs = orderedGroups();
    const btn = g => {
      const kids = g.parent ? [] : childrenOf(g.key);
      const open = kids.length ? navExpanded(g.key) : false;
      const n = groupDirty(g.key, kids.length && !open);
      const dim = _filter && (g.key === MOST_USED || !entriesOf(g.key).some(matchesFilter));
      const hidden = g.parent && !navExpanded(g.parent);
      const cls = [g.key === _group && !_filter ? 'on' : '', dim ? 'dim' : '', g.parent ? 'sub' : '', kids.length ? 'has-sub' : '', open ? 'open' : '']
        .filter(Boolean).join(' ');
      return `<button type="button" data-group="${esc(g.key)}" class="${cls}"${hidden ? ' hidden' : ''}${kids.length ? ` aria-expanded="${open}"` : ''}>`
        + `${esc(g.title)}${groupFlag(g.key, kids.length && !open) ? '<span class="flag" data-tip="Restart pending or drift">!</span>' : ''}`
        + `${n ? `<span class="cnt">${n}</span>` : ''}`
        + (kids.length ? `<span class="tog" aria-hidden="true" data-tip="${open ? 'Collapse' : 'Expand'}">${open ? '▾' : '▸'}</span>` : '')
        + '</button>';
    };
    const opt = g => `<option value="${esc(g.key)}"${g.key === _group ? ' selected' : ''}>${g.parent ? '\u00a0\u00a0\u21b3 ' : ''}${esc(g.title)}</option>`;
    return { nav: gs.map(btn).join(''), sel: gs.map(opt).join('') };
  }
  // Tower model check (#1039): the status row above the Tower group's fields.
  function checkChipsHtml(check, model, none) {
    const chips = (window.TW && TW.checkChips) ? TW.checkChips(check) : [];
    const tip = t => esc(model ? `${model} \u00b7 ${t}` : t);
    if (!chips.length) return `<span class="st-chip dim tl" data-tip="${tip(none || 'No tool check has run yet')}">Not checked</span>`;
    return chips.map(c => `<span class="st-chip ${c.cls} tl" data-tip="${tip(c.title)}">${esc(c.text)}</span>`).join('');
  }
  function towerFallbackHtml(s) {
    if (s.fallback) return checkChipsHtml(s.fallback.check, s.fallback.model);
    if (s.fallbackEnabled || s.fallback_enabled) return '<span class="st-chip dim tl" data-tip="No second chat model is loaded">None</span>';
    return '<span class="st-chip dim tl" data-tip="The Fallback model setting is off">Off</span>';
  }
  function towerCheckHtml() {
    const s = _towerState;
    let control, btn = '';
    if (!s) control = '<div class="row"><span class="d">Loading\u2026</span></div>';
    else if (!s.enabled) control = '<div class="row"><span class="d">Tower is off</span></div>';
    else if (!s.model) control = '<div class="row"><span class="d">No model loaded</span></div>';
    else {
      btn = s.admin ? `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="stTowerCheckBtn"${_towerBusy ? ' disabled' : ''}>`
        + `${_towerBusy ? 'Verifying\u2026' : 'Verify'}</button>` : '';
      const th = (window.TW && TW.thinkingChip) ? TW.thinkingChip(s) : null;
      control = `<div class="row"><span class="d w">Primary</span>${checkChipsHtml(s.check, s.model)}</div>`
        + `<div class="row fb"><span class="d w">Fallback</span>${towerFallbackHtml(s)}</div>`
        + (th ? `<div class="row fb"><span class="d w">Thinking</span><span class="st-chip ${th.cls} tl" data-tip="${esc(`${s.model} \u00b7 ${th.title}`)}">${esc(th.text)}</span></div>` : '');
    }
    return '<div class="settings-row st-fld st-checkrow" id="stTowerCheck">'
      + `<div class="st-lb"><label>Tool response check</label>${btn}</div>`
      + '<div class="help">Whether the primary and fallback models answer with a tool call, and how the primary model takes the Thinking levels. Runs when Tower is switched on or a model changes; Verify runs it again now. Hover a status for the model.</div>'
      + `<div class="st-ct">${control}</div></div>`;
  }
  function teleAge(iso) {
    const str = String(iso || '');
    const t = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(str) ? str : str + 'Z');
    if (Number.isNaN(t)) return '\u2014';
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 90) return 'just now';
    if (s < 5400) return `${Math.round(s / 60)}m ago`;
    if (s < 172800) return `${Math.round(s / 3600)}h ago`;
    return `${Math.round(s / 86400)}d ago`;
  }
  function telemetryStatusHtml() {
    const s = _teleState;
    let text = 'Loading…', btn = '';
    if (s && s.failed) text = 'Status unavailable';
    else if (s && !s.last) text = s.pending ? 'One report is waiting to be sent' : 'No report sent yet';
    else if (s) {
      text = `Last report: ${esc(s.last.event)} · ${esc(teleAge(s.last.sent_at))}`;
      btn = '<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="stTelemetryView">View</button>';
    }
    btn += `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="stTelemetrySend"${_teleSending || (s && s.do_not_track) ? ' disabled' : ''}>${_teleSending ? 'Sending…' : 'Send now'}</button>`;
    return '<div class="settings-row st-fld st-checkrow" id="stTelemetryStatus">'
      + '<div class="st-lb"><label>Last report</label></div>'
      + '<div class="help">What left this machine most recently. View shows the exact fields.</div>'
      + `<div class="st-ct"><div class="row"><span class="d">${text}</span>${btn}</div></div></div>`;
  }
  const TELE_NAMES = [['install_report', 'install and update reports'], ['crash_reports', 'crash reports'],
                      ['checkin', 'daily check-in'], ['heartbeat', 'daily diagnostic report']];
  function telemetrySendingHtml() {
    const s = _teleState;
    let text = 'Loading…';
    if (s && s.failed) text = 'Status unavailable';
    else if (s && s.do_not_track) text = 'Nothing is sent: DO_NOT_TRACK is set on this machine';
    else if (s) {
      const on = TELE_NAMES.filter(([k]) => s[k] && !(k === 'checkin' && s.heartbeat)).map(([, n]) => n);
      text = on.length ? on.join(', ') : 'Nothing is being sent';
    }
    const link = s && !s.failed ? ' <a href="https://github.com/llmsyscore/llm-systems-manager/blob/main/docs/DEPLOYMENT.md#anonymous-reports" target="_blank" rel="noopener" class="st-doclink">Field list</a>' : '';
    return '<div class="settings-row st-fld st-checkrow" id="stTelemetrySending">'
      + '<div class="st-lb"><label>Sending</label></div>'
      + '<div class="help">Which reports leave this machine. The field list shows every field of each report.</div>'
      + `<div class="st-ct"><div class="row"><span class="d">${text}</span>${link}</div></div></div>`;
  }
  function telemetryRowsHtml() { return telemetrySendingHtml() + telemetryStatusHtml(); }
  function redrawTelemetryRows() {
    const a = $('stTelemetrySending'), b = $('stTelemetryStatus');
    if (a) a.outerHTML = telemetrySendingHtml();
    if (b) b.outerHTML = telemetryStatusHtml();
  }
  async function loadTelemetryState(force) {
    if (!force && _teleState && Date.now() - _teleAt < 15000) return;
    _teleAt = Date.now();
    let st = null;
    try { const r = await fetch('/api/admin/telemetry'); if (r.ok) st = await r.json(); } catch (_) { /* offline */ }
    _teleState = st && st.ok !== false ? st : { failed: true };
    redrawTelemetryRows();
  }
  async function sendTelemetryNow() {
    if (_teleSending) return;
    _teleSending = true;
    let err = '';
    const redraw = redrawTelemetryRows;
    redraw();
    try {
      const r = await fetch('/api/admin/telemetry/send', { method: 'POST' });
      if (!r.ok) err = r.status === 403 ? 'Nothing is sent while DO_NOT_TRACK is set' : r.status === 409 ? 'A report is already being sent' : 'The report could not be sent';
    } catch (_) { err = 'The report could not be sent'; }
    _teleSending = false;
    if (err) {
      if (typeof _toastErr === 'function') _toastErr(err);
      else if (typeof window._themedToast === 'function') window._themedToast(err, { kind: 'err' });
      redraw();
    } else await loadTelemetryState(true);
  }
  function viewTelemetryPayload() {
    const p = _teleState && _teleState.last && _teleState.last.payload;
    if (!p || typeof window._themedAlert !== 'function') return;
    window._themedAlert({ title: 'Last report sent', bodyHtml: `<pre class="st-pre">${esc(JSON.stringify(p, null, 1))}</pre>` });
  }
  function towerPending(s) {
    const p = c => !!(c && c.grade === 'pending');
    return !!s && (p(s.check) || (s.fallback && p(s.fallback.check)));
  }
  // Re-renders (filter keystrokes, group switches) reuse a state read under 15 s old.
  async function loadTowerState(force) {
    if (!force && _towerState && Date.now() - _towerAt < 15000) return;
    _towerAt = Date.now();
    try { const r = await fetch('/api/tower/state'); if (r.ok) { _towerState = await r.json(); _towerAt = Date.now(); } } catch (_) { /* offline */ }
    const el = $('stTowerCheck');
    if (el) el.outerHTML = towerCheckHtml();
    renderTowerExtras();
    clearTimeout(_towerPoll);
    if (towerPending(_towerState)) _towerPoll = setTimeout(() => loadTowerState(true), 8000);
  }
  async function runTowerCheck() {
    _towerBusy = true;
    const el = $('stTowerCheck'); if (el) el.outerHTML = towerCheckHtml();
    try {
      const r = await fetch('/api/tower/check', { method: 'POST' });
      const d = r.ok ? await r.json() : null;
      if (d && d.check && _towerState) { _towerState.check = d.check; _towerState.fallback = d.fallback || null; }
    } catch (_) { /* offline */ }
    _towerBusy = false;
    const el2 = $('stTowerCheck'); if (el2) el2.outerHTML = towerCheckHtml();
  }

  // ── Conversation eval + Get a Tower model (#1047) ──
  function towerNowS() { return Date.now() / 1000; }
  function evalCasesHtml(r) {
    const cases = (r && r.cases) || [];
    if (!cases.length) return '';
    const rows = cases.map(c => `<tr><td class="${c.passed ? 'ok' : 'bad'}">${c.passed ? '✓' : '✗'}</td><td>${esc(c.title)}</td>`
      + `<td>${esc(String(c.calls ?? 0))}</td><td>${esc(String(Math.max(1, Math.round((c.ms || 0) / 1000))))} s</td><td class="det">${esc(c.detail || '')}</td></tr>`).join('');
    return `<details class="st-evalcases"><summary>Questions</summary><table><tr><th></th><th>Question</th><th>Calls</th><th>Time</th><th>Result</th></tr>${rows}</table></details>`;
  }
  function towerLiveHtml(job) {
    const txt = (window.TW && TW.evalProgress) ? TW.evalProgress(job) : 'Running…';
    const cancel = job.can_cancel ? ` <button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" data-tower-cancel="${esc(job.id)}">Stop</button>` : '';
    return `<div class="row ev st-live" role="status"><span class="d w">Running</span><span class="d line">${esc(job.label || '')} · ${esc(txt)}</span>${cancel}</div>`;
  }
  // One table row per evaluated model; the primary model comes first.
  function evalTableRow(r, label, model) {
    const v = (window.TW && TW.evalSummary) ? TW.evalSummary(r, towerNowS()) : null;
    const name = `<b>${esc(v ? v.short : String(model || '').split('/').pop())}</b>`;
    if (!v) return `<tr><td>${name}</td><td>${esc(label)}</td><td><span class="st-chip dim tl" data-tip="No eval has run for this model yet">Not run</span></td><td></td><td></td></tr>`;
    return `<tr><td>${name}</td><td>${esc(label)}</td><td><span class="st-chip ${v.cls} tl" data-tip="${esc(v.title)}">${esc(v.text)}</span></td>`
      + `<td>${esc(v.line)}</td><td>${esc(v.when === 'now' ? 'just now' : v.when ? v.when + ' ago' : '')}</td></tr>`;
  }
  function towerEvalHtml() {
    const s = _towerState, e = _towerEval;
    let control, body = '';
    if (!s) control = '<div class="row"><span class="d">Loading…</span></div>';
    else if (!s.enabled) control = '<div class="row"><span class="d">Tower is off</span></div>';
    else if (!s.model) control = '<div class="row"><span class="d">No model loaded</span></div>';
    else {
      const live = (e && e.live) || (_towerModels && _towerModels.live) || null;
      const mine = e ? (e.results || []).find(r => r.model === s.model) : null;
      const others = e ? (e.results || []).filter(r => r.model !== s.model) : [];
      control = s.admin
        ? `<span class="acts"><button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="stTowerEvalBtn"${live || _towerActBusy ? ' disabled' : ''}>`
          + `${_towerActBusy === 'eval' ? 'Starting…' : 'Run'}</button>`
          + (mine ? `<a class="mcbtn mcbtn-ghost mcbtn-sm" href="/api/tower/eval/${esc(mine.id)}?export=1" download>Export</a>` : '') + '</span>'
        : '';
      body = (live && live.kind === 'tower_eval' ? towerLiveHtml(live) : '')
        + '<table class="st-evtab"><tr><th>Model</th><th>Role</th><th>Score</th><th>Details</th><th>When</th></tr>'
        + evalTableRow(mine, 'Primary', s.model)
        + others.slice(0, 3).map(r => evalTableRow(r, 'Other', r.model)).join('') + '</table>'
        + (mine ? evalCasesHtml(mine) : '');
    }
    return '<div class="settings-row st-fld st-checkrow st-wide" id="stTowerEval">'
      + '<div class="st-lb"><label>Model evaluation</label></div>'
      + '<div class="help">Asks the primary model a set of canned questions through Tower and scores each. Fewer calls, corrections and retries mean a stronger model.</div>'
      + `<div class="st-ct">${control}</div>`
      + (body ? `<div class="st-body">${body}</div>` : '') + '</div>';
  }
  // The finished download job the operator dismissed from the card, kept per browser.
  const TOWER_GET_SEEN = 'stTowerGetDismissed';
  function towerGetDismissed() { try { return localStorage.getItem(TOWER_GET_SEEN) || ''; } catch (_) { return ''; } }
  function towerGetDismiss(id) { try { localStorage.setItem(TOWER_GET_SEEN, id); } catch (_) { /* private mode */ } _towerGetHidden = id; }
  // provider: the selected host's server; an entry's score on that server wins over its newest one.
  function towerModelOptions(m, provider) {
    const tiers = {};
    (m.models || []).forEach(x => { (tiers[x.tier_gb] = tiers[x.tier_gb] || []).push(x); });
    return Object.keys(tiers).map(Number).sort((a, b) => a - b).map(t => `<optgroup label="${t} GB VRAM">` + tiers[t].map(x => {
      const sc = (x.evals && x.evals[provider]) || x.eval;
      const ev = sc ? ` · scored ${sc.passed}/${sc.total}` : ` · expected ${x.expected}`;
      const have = (x.small ? ' · small' : '') + (x.loaded ? ' · loaded' : x.present ? ' · on host' : '');
      return `<option value="${esc(x.key)}"${x.key === _towerGetKey ? ' selected' : ''}>${esc(`${x.name} · ${x.quant} · ${x.size_gb} GB${ev}${have}`)}</option>`;
    }).join('') + '</optgroup>').join('');
  }
  function towerModelsHtml() {
    const s = _towerState, m = _towerModels;
    let control, btn = '', body = '';
    if (!s) control = '<div class="row"><span class="d">Loading…</span></div>';
    else if (!s.enabled) control = '<div class="row"><span class="d">Tower is off</span></div>';
    else if (!m) control = '<div class="row"><span class="d">Loading…</span></div>';
    else if (!(m.hosts || []).length) control = '<div class="row"><span class="d">No primary llama.cpp or LM Studio host: pick one in Admin › Agents</span></div>';
    else {
      const live = m.live, last = m.last;
      const busy = !!(live || (_towerEval && _towerEval.live) || _towerActBusy);
      if (s.admin) {
        btn = `<span class="acts"><button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="stTowerGetBtn"${busy ? ' disabled' : ''}>`
          + `${_towerActBusy === 'get' ? 'Starting…' : 'Download'}</button></span>`;
      }
      let done = '';
      if (!live && last && last.status !== 'queued' && last.status !== 'running' && last.id !== (_towerGetHidden || towerGetDismissed())) {
        const res = last.result || {};
        const x = ` <button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" data-tower-dismiss="${esc(last.id)}">Dismiss</button>`;
        if (last.status === 'done' && res.model) {
          const listed = _gatewayModels.includes(res.model);
          const pinned = !!(_data && _data.values && _data.values['manager.tower.model'] === res.model);
          const pin = s.admin && listed && !pinned ? ` <button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="stTowerPinBtn" data-model="${esc(res.model)}">Pin as primary</button>` : '';
          const tail = listed ? (pinned ? ' · primary' : '') : ' · no longer on the host';
          done = `<div class="row ev"><span class="d w">${listed ? 'Ready' : 'Gone'}</span><span class="d line">${esc(res.model)} on ${esc(res.host || m.host)} · ${esc(last.message || '')}${tail}</span>${pin}${x}</div>`;
          const failed = ((res.eval && res.eval.cases) || []).filter(c => !c.passed);
          if (failed.length) {
            done = `<div class="st-warnbox" role="status">${done}<div class="d fh">Failed questions</div><ul class="st-fails">`
              + failed.map(c => `<li><b>${esc(c.title || c.id || '')}</b><span>${esc(c.detail || 'failed')}</span></li>`).join('') + '</ul></div>';
          }
        } else if (last.status === 'failed' || last.status === 'cancelled') {
          const lms = last.status === 'cancelled' && last.spec && last.spec.provider === 'lms' && !/LM Studio/.test(last.message || '');
          done = `<div class="row ev"><span class="d w">Last try</span><span class="d line">${esc(last.label || '')} · ${esc(last.message || 'failed')}`
            + `${lms ? ' · LM Studio keeps downloading, cancel it there' : ''}</span>${x}</div>`;
        }
      }
      const hosts = m.hosts || [];
      const curHost = hosts.find(h => h.agent_id === _towerGetAgent) || hosts[0];
      const hostText = h => h.host + ' · ' + h.label + (h.primary ? ' · primary' : '');
      const hostCtl = hosts.length > 1
        ? `<select id="stTowerGetHost" class="sel st-input"${busy ? ' disabled' : ''}>${hosts.map(h => `<option value="${esc(h.agent_id)}" data-provider="${esc(h.provider)}"${h === curHost ? ' selected' : ''}>${esc(hostText(h))}</option>`).join('')}</select>`
        : `<span class="d line" id="stTowerGetHostOne" data-agent="${esc(hosts[0].agent_id)}" data-provider="${esc(hosts[0].provider)}">${esc(hostText(hosts[0]))}</span>`;
      control = btn;
      body = '<div class="st-getgrid">'
        + `<div class="fld"><span class="d">Model</span><select id="stTowerGetSel" class="sel st-input"${busy ? ' disabled' : ''}>${towerModelOptions(m, curHost.provider)}</select></div>`
        + `<div class="fld"><span class="d">Host</span>${hostCtl}</div></div>`
        + (live ? towerLiveHtml(live) : '') + done
        + '<div class="note">A Tower model takes VRAM from the models the host serves. On a llama.cpp host the server restarts after the download, which unloads what it was serving.</div>';
    }
    return '<div class="settings-row st-fld st-checkrow st-getrow st-wide" id="stTowerGet">'
      + '<div class="st-lb"><label>Download a Tower model</label></div>'
      + '<div class="help">Recommended models by the VRAM they need. Download fetches one to the primary llama.cpp or LM Studio host, loads it and scores it; Pin as primary then makes it the Primary model.</div>'
      + `<div class="st-ct">${control}</div>`
      + (body ? `<div class="st-body">${body}</div>` : '') + '</div>';
  }
  function towerExtrasLive() {
    return !!((_towerEval && _towerEval.live) || (_towerModels && _towerModels.live));
  }
  function renderTowerExtras() {
    const e = $('stTowerEval'); if (e) e.outerHTML = towerEvalHtml();
    const g = $('stTowerGet'); if (g) g.outerHTML = towerModelsHtml();
  }
  // The Primary model choices follow the live gateway index: a model deleted on a host drops out
  // on the next read, the value in the field is kept even when it is gone.
  function refreshModelChoices(ids, index) {
    const next = ids.filter(Boolean);
    const info = {};
    (index || []).forEach(m => { if (m && m.id) info[m.id] = { provider: m.provider, hosts: m.hosts || [], loaded: !!m.loaded }; });
    const same = next.join('\n') === _gatewayModels.join('\n') && JSON.stringify(info) === JSON.stringify(_gatewayInfo);
    _gatewayModels = next;
    _gatewayInfo = info;
    if (same) return;
    document.querySelectorAll('select.st-input[data-path="manager.tower.model"]').forEach(sel => {
      const cur = sel.value || 'auto';
      const opts = ['auto'].concat(_gatewayModels.filter(m => m !== 'auto'));
      if (!opts.includes(cur)) opts.push(cur);
      sel.innerHTML = opts.map(c => `<option value="${esc(c)}"${c === cur ? ' selected' : ''}>${esc(modelOptionText(c))}</option>`).join('');
    });
  }
  async function loadTowerExtras(force) {
    if (!force && _towerEval && _towerModels && Date.now() - _towerExtrasAt < 15000) { renderTowerExtras(); return; }
    _towerExtrasAt = Date.now();
    try {
      const [er, mr, gr] = await Promise.all([fetch('/api/tower/eval'), fetch('/api/tower/models'), fetch('/api/gateway/v1/models')]);
      if (er.ok) _towerEval = await er.json();
      if (mr.ok) _towerModels = await mr.json();
      if (gr.ok) refreshModelChoices(((await gr.json()).data || []).map(m => m.id), (_towerModels && _towerModels.index) || []);
    } catch (_) { /* offline */ }
    try { renderTowerExtras(); } catch (e) { console.error('tower rows', e); }
    clearTimeout(_towerExtrasPoll);
    if (towerExtrasLive()) _towerExtrasPoll = setTimeout(() => loadTowerExtras(true), 5000);
  }
  // A pin writes manager.tower.model server-side: show it in the field and drop any unsaved edit of it.
  function setModelField(model) {
    if (!model || !_data) return;
    const path = 'manager.tower.model';
    _data.values[path] = model;
    _dirty.delete(path);
    document.querySelectorAll('select.st-input[data-path="' + path + '"]').forEach(sel => {
      if (![...sel.options].some(o => o.value === model)) sel.add(new Option(model, model));
      sel.value = model;
      sel.classList.remove('dirty');
    });
  }
  async function towerAct(kind, url, opts, model) {
    _towerActBusy = kind;
    renderTowerExtras();
    let msg = '', d = null;
    try {
      const r = await fetch(url, opts);
      d = await r.json().catch(() => null);
      if (!r.ok) msg = (d && d.error) || `HTTP ${r.status}`;
    } catch (_) { msg = 'offline'; }
    _towerActBusy = '';
    if (msg && typeof showToast === 'function') showToast('Tower', msg, 'warning');
    if (kind === 'pin' && !msg) setModelField((d && d.model) || model || '');
    await loadTowerExtras(true);
    if (kind === 'pin') loadTowerState(true);
  }
  // Download: confirm first (a llama.cpp host restarts its server after the download), then queue the job.
  async function towerDownloadClick() {
    const sel = $('stTowerGetSel'), hostSel = $('stTowerGetHost'), one = $('stTowerGetHostOne');
    const key = sel ? sel.value : '';
    if (!key) return;
    const opt = hostSel ? hostSel.options[hostSel.selectedIndex] : null;
    const agentId = opt ? opt.value : (one ? one.dataset.agent : '');
    // Names come from the fetched model list, not from the rendered option text.
    const m = _towerModels || {};
    const hostRec = (m.hosts || []).find(h => h.agent_id === agentId) || (m.hosts || [])[0] || {};
    const provider = hostRec.provider || '';
    const host = hostRec.host || '';
    const modelRec = (m.models || []).find(x => x.key === key);
    if (!modelRec) return;
    const name = modelRec.name;
    if (typeof _themedConfirm === 'function') {
      const restart = provider === 'llama'
        ? `<p><b>llama.cpp on ${esc(host)} restarts after the download.</b> Models it is serving are unloaded until they are loaded again. Stop removes a half-finished download from the host.</p>`
        : '<p>Stop ends the job here only: LM Studio keeps downloading until you cancel it there.</p>';
      const ok = await _themedConfirm({
        title: `Download ${esc(name)} to ${esc(host)}?`,
        bodyHtml: `<p>The download runs on the host, then the model is loaded, checked and scored. It takes VRAM from what the host serves.</p>${restart}`,
        confirmLabel: 'Download', cancelLabel: 'Cancel', danger: provider === 'llama',
      });
      if (!ok) return;
    }
    const body = { key };
    if (agentId) body.agent_id = agentId;
    towerAct('get', '/api/tower/models/get', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  }
  function onTowerExtrasClick(ev) {
    const cancel = ev.target.closest('[data-tower-cancel]');
    if (cancel) { ev.preventDefault(); towerAct('cancel', `/api/jobs/${encodeURIComponent(cancel.dataset.towerCancel)}/cancel`, { method: 'POST' }); return true; }
    const dismiss = ev.target.closest('[data-tower-dismiss]');
    if (dismiss) { ev.preventDefault(); towerGetDismiss(dismiss.dataset.towerDismiss); renderTowerExtras(); return true; }
    if (ev.target.closest('#stTowerEvalBtn')) {
      ev.preventDefault();
      towerAct('eval', '/api/tower/eval', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      return true;
    }
    if (ev.target.closest('#stTowerGetBtn')) {
      ev.preventDefault();
      towerDownloadClick();
      return true;
    }
    const pin = ev.target.closest('#stTowerPinBtn');
    if (pin) {
      ev.preventDefault();
      towerAct('pin', '/api/tower/model', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: pin.dataset.model }) }, pin.dataset.model);
      return true;
    }
    return false;
  }

  function groupCardHtml(g, entries, all) {
    const hot = all.filter(e => e.hot).length;
    const restart = all.length - hot;
    const note = restart ? `<b>${restart}</b> need a restart` : 'all apply without a restart';
    return `<div class="card" data-group="${esc(g.key)}">`
      + `<div class="card-h"><h3>${esc(g.title)}</h3><span class="meta">${groupMeta(all)} · ${note}</span><span class="gap"></span></div>`
      + `<div class="card-b">${renderFields(entries, _data.values, defaults(), null, g.key === 'tower' ? [{ after: 'manager.tower.tool_mode', html: towerCheckHtml() },
                                                                                          { after: 'manager.tower.model', html: towerEvalHtml() + towerModelsHtml() }]
        : g.key === 'telemetry' ? [{ after: 'manager.telemetry.heartbeat', html: telemetryRowsHtml() }] : null)}</div></div>`;
  }
  function paneHtml() {
    if (_filter) {
      return orderedGroups().filter(g => g.key !== MOST_USED).map(g => {
        const all = entriesOf(g.key), entries = all.filter(matchesFilter);
        return entries.length ? groupCardHtml(g, entries, all) : '';
      }).join('') || '<div class="card"><div class="card-b help">No setting matches.</div></div>';
    }
    const g = orderedGroups().find(x => x.key === _group) || orderedGroups()[0];
    if (!g) return '';
    const all = entriesOf(g.key);
    return groupCardHtml(g, all, all);
  }

  function render() {
    const root = $('adminSettingsRoot');
    if (!root || !_data) return;
    const { nav, sel } = navHtml();
    const navEl = $('stNav'), selEl = $('stNavSel');
    const hadFocus = navEl && navEl.contains(document.activeElement);
    if (navEl) navEl.innerHTML = nav;
    if (hadFocus) navEl.querySelector('button.on')?.focus();
    if (selEl) selEl.innerHTML = sel;
    root.innerHTML = noticesHtml() + paneHtml() + saveBarHtml();
    applyDirtyValues(root, _dirty, _entryByPath);
    renderSummary();
    bindOnce(root);
    if (root.querySelector('#stTowerCheck')) { loadTowerState(); loadTowerExtras(); }
    if (root.querySelector('#stTelemetryStatus')) loadTelemetryState();
  }

  function renderSummary() {
    const sum = $('stSummary');
    if (!sum || !_data) return;
    const groups = new Set(_data.entries.map(e => e.group)).size;
    sum.innerHTML = `<span><b>${_data.entries.length}</b> settings</span>`
      + `<span><b>${groups}</b> groups</span>`
      + `<span><b class="${_dirty.size ? 'warn' : ''}">${_dirty.size}</b> unsaved</span>`
      + `<span><b class="${_invalid.size ? 'crit' : ''}">${_invalid.size}</b> invalid</span>`;
  }

  // ── notices ───────────────────────────────────────────────────────
  const _UNIT = { manager: 'llm-systems-manager', alarm_engine: 'llm-systems-alarm-engine' };
  const _LABEL = { manager: 'Manager', alarm_engine: 'Alarm Engine' };
  const _AE_ERR_TITLE = {
    unauthorized: 'Alarm engine rejected this host’s token',
    unsupported: 'Alarm engine has no settings API',
    unreachable: 'Alarm engine unreachable',
  };

  function noticesHtml() {
    let out = '';
    const topo = _data.topology || {};
    const pending = (_data.restart_pending || []).filter(s => _UNIT[s]);
    if (pending.length) {
      const detail = pending.map(svc => {
        const names = pendingLabels(svc).map(n => `<b>${esc(n)}</b>`);
        return `${_LABEL[svc]}: ${names.length ? names.join(', ') : 'changed on its host'}`;
      }).join(' · ');
      out += '<div class="notice" id="adminSettingsRestartBanner"><b>Restart required</b>'
        + `<span class="d">Saved changes take effect after a restart — ${detail}.</span>`
        + pending.map(svc => {
          const remote = svc === 'alarm_engine' && topo.split;
          const cmd = (remote ? '(on the alarm-engine host) ' : '') + `sudo systemctl restart ${_UNIT[svc]}`;
          return `<code>${esc(cmd)}</code>`
            + `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm warn" data-restart="${esc(svc)}">`
            + `Restart ${esc(_LABEL[svc])}</button>`;
        }).join('')
        + '<span class="gap"></span><span class="d" id="adminSettingsRestartMsg"></span></div>';
    }
    if (aeUnavailable()) {
      const err = topo.ae_config_error || {};
      const title = _AE_ERR_TITLE[err.kind] || 'Alarm-engine settings unavailable';
      out += '<div class="notice crit" id="adminSettingsAeConfigBanner">'
        + `<b>${esc(title)}</b><span class="d">Its settings are shown read-only and cannot be edited from here.`
        + (err.remedy ? ` ${esc(err.remedy)}` : '') + (err.detail ? ` (${esc(err.detail)})` : '')
        + '</span></div>';
    }
    const drift = _data.drift || {};
    const paths = Object.keys(drift);
    if (paths.length) {
      const names = paths.map(p => `<b>${esc((_entryByPath.get(p) || { label: p }).label)}</b>`).join(', ');
      out += '<div class="notice" id="adminSettingsDriftBanner"><b>Config drift</b>'
        + `<span class="d">${paths.length} shared setting${paths.length > 1 ? 's' : ''} differ between `
        + `this host and the alarm engine: ${names}.</span><span class="gap"></span>`
        + '<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm warn" id="adminSettingsResyncBtn">'
        + 'Re-sync to alarm engine</button>'
        + '<span class="d" id="adminSettingsResyncMsg"></span></div>';
    }
    const q = _data.ae_sync_pending || [];
    if (q.length) {
      out += '<div class="notice" id="adminSettingsAePending">'
        + `<b>${q.length} alarm-engine setting${q.length === 1 ? '' : 's'} queued</b>`
        + `<span class="d">Not acknowledged yet; ${esc(aeRetryText())}. ${esc(q.join(', '))}</span></div>`;
      clearTimeout(_aePollTimer);
      _aePollTimer = setTimeout(() => {
        if ($('adminSettingsAePending') && !_dirty.size) load();
      }, (((_data && _data.ae_sync_retry_s) || 30) + 5) * 1000);
    }
    return out;
  }

  // Labels of the drifted non-hot paths that belong to svc (both-owned count for each).
  function pendingLabels(svc) {
    return (_data.restart_pending_paths || [])
      .filter(p => { const e = _entryByPath.get(p); return e && (e.service === svc || e.service === 'both'); })
      .map(labelOf);
  }

  // Inline notice for a PUT response that flagged a restart; hosts route the
  // data-restart buttons to _restartService.
  function restartNoticeHtml(d, labelFn) {
    const svcs = (d.restart_required || []).filter(s => _UNIT[s]);
    if (!svcs.length) return '';
    const paths = d.restart_paths || [];
    const names = paths.map(p => `<b>${esc(labelFn ? labelFn(p) : p)}</b>`).join(', ');
    const lead = !names ? 'These changes take' : names + (paths.length === 1 ? ' takes' : ' take');
    return '<div class="notice"><b>Restart required</b>'
      + `<span class="d">${lead} effect after a `
      + `${svcs.map(s => _LABEL[s].toLowerCase()).join(' and ')} restart.</span>`
      + svcs.map(s => `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm warn" data-restart="${esc(s)}">Restart ${esc(_LABEL[s])}</button>`).join('')
      + '</div>';
  }

  // ── save bar ──────────────────────────────────────────────────────
  function labelOf(p) { return (_entryByPath.get(p) || { label: p }).label; }

  function saveNote() {
    if (_invalid.size) {
      return `Fix ${[..._invalid.keys()].map(labelOf).map(esc).join(', ')} to save`;
    }
    const bits = [];
    for (const p of _dirty.keys()) {
      const e = _entryByPath.get(p);
      if (!e) continue;
      bits.push(e.hot
        ? `${esc(e.label)} applies without restart`
        : `${esc(e.label)} needs a <b>${e.service === 'alarm_engine' ? 'alarm engine' : 'manager'} restart</b>`);
    }
    return bits.slice(0, 4).join(' · ');
  }

  function saveBarHtml() {
    if (!_dirty.size && !_invalid.size) return '';
    return '<div class="savebar" id="adminSettingsSaveBar">'
      + `<span class="cnt" id="adminSettingsDirtyCount"><b>${_dirty.size}</b> unsaved change`
      + `${_dirty.size === 1 ? '' : 's'}`
      + (_invalid.size ? ` · <b class="bad">${_invalid.size} invalid</b>` : '') + '</span>'
      + `<button type="button" class="mcbtn mcbtn-pri mcbtn-sm" id="adminSettingsSaveBtn"`
      + `${_invalid.size ? ' disabled' : ''}>Save</button>`
      + '<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" id="adminSettingsDiscardBtn">Discard</button>'
      + `<span class="note">${saveNote()}</span>`
      + '<span class="note" id="adminSettingsSaveMsg"></span></div>';
  }

  function updateSaveBar() {
    const root = $('adminSettingsRoot');
    if (!root) return;
    const { nav } = navHtml();
    const navEl = $('stNav');
    if (navEl) navEl.innerHTML = nav;
    const bar = $('adminSettingsSaveBar');
    if (!_dirty.size && !_invalid.size) { if (bar) bar.remove(); renderSummary(); return; }
    if (!bar) { root.insertAdjacentHTML('beforeend', saveBarHtml()); renderSummary(); return; }
    bar.outerHTML = saveBarHtml();
    renderSummary();
  }

  // ── editing ───────────────────────────────────────────────────────
  function readInput(el, e) {
    if (e.type === 'bool') return el.classList.contains('on');
    if (e.type === 'list') return el.value.split('\n').map(s => s.trim()).filter(Boolean);
    if (e.type === 'int' || e.type === 'float') {
      const raw = el.value.trim();
      if (raw === '') return null;
      const nv = Number(raw);
      return isNaN(nv) ? raw : nv;
    }
    return el.value === '' ? null : el.value;
  }

  function noteChange(e, cur) {
    if (e.secret) {
      const blank = Array.isArray(cur) ? !cur.length : (cur === '' || cur == null);
      if (blank) _dirty.delete(e.path); else _dirty.set(e.path, cur);
      _invalid.delete(e.path);
      return;
    }
    let same;
    if (cur === null) {
      const base = hasDefault(e) ? defaults()[e.path] : (e.nullable ? null : undefined);
      same = base !== undefined && JSON.stringify(serverValue(e)) === JSON.stringify(base);
    } else {
      same = JSON.stringify(cur) === JSON.stringify(serverValue(e));
    }
    if (same) _dirty.delete(e.path); else _dirty.set(e.path, cur);
    const err = validate(e, cur);
    if (err) _invalid.set(e.path, err); else _invalid.delete(e.path);
  }

  // Reflects dirty/invalid state and the default hint onto a setting's row.
  function paintField(e) {
    document.querySelectorAll(`.settings-row[data-path="${CSS.escape(e.path)}"]`).forEach(row => {
      row.classList.toggle('dirty', _dirty.has(e.path));
      const err = _invalid.get(e.path);
      row.classList.toggle('invalid', !!err);
      let node = row.querySelector('.err');
      if (err && !node) {
        node = document.createElement('div');
        node.className = 'err';
        (row.querySelector('.st-ct') || row).appendChild(node);
      }
      if (node) { if (err) node.textContent = err; else node.remove(); }
      const dflt = row.querySelector('[data-dflt]');
      if (dflt && hasDefault(e)) {
        const d = defaults()[e.path];
        const v = shownValue(e);
        if (_dirty.get(e.path) === null) dflt.innerHTML = `cleared → default <b>${esc(fmtVal(d, e))}</b>`;
        else if (JSON.stringify(v) === JSON.stringify(d)) dflt.textContent = '';
        else dflt.innerHTML = `default <b>${esc(fmtVal(d, e))}</b>`;
      }
      row.querySelectorAll('.st-in, .st-ta, .sel, .st-tools').forEach(c => c.classList.toggle('dirty', _dirty.has(e.path)));
    });
    if (e.type === 'chips') paintTools(e);
  }

  // The download card's own selects: remembered across repaints; a host change repaints the scores.
  function onTowerGetChange(ev) {
    if (ev.target.id === 'stTowerGetSel') { _towerGetKey = ev.target.value; return true; }
    if (ev.target.id !== 'stTowerGetHost') return false;
    _towerGetAgent = ev.target.value;
    const sel = $('stTowerGetSel');
    if (sel) _towerGetKey = sel.value;
    renderTowerExtras();
    return true;
  }
  function onInput(ev) {
    if (ev.type === 'change' && onTowerGetChange(ev)) return;
    if (onJoinHelper(ev)) return;
    const el = ev.target.closest('.st-input');
    if (!el || !_data || el.dataset.type === 'bool') return;
    const entry = _entryByPath.get(el.dataset.path);
    if (!entry) return;
    noteChange(entry, entry.secret && entry.type !== 'list' ? el.value : readInput(el, entry));
    if (entry.secret) syncClearButton(entry.path);
    paintField(entry);
    paintJoins(entry);
    updateSaveBar();
  }

  function syncClearButton(path) {
    document.querySelectorAll(`[data-clear="${CSS.escape(path)}"]`).forEach(btn => {
      const queued = _dirty.get(path) === null;
      btn.textContent = queued ? 'Clear queued' : 'Clear';
      btn.disabled = queued;
    });
  }

  function onClick(ev) {
    if (ev.target.closest('#stTowerCheckBtn')) { ev.preventDefault(); runTowerCheck(); return; }
    if (ev.target.closest('#stTelemetrySend')) { ev.preventDefault(); sendTelemetryNow(); return; }
    if (ev.target.closest('#stTelemetryView')) { ev.preventDefault(); viewTelemetryPayload(); return; }
    if (onTowerExtrasClick(ev)) return;
    const tedit = ev.target.closest('.st-tools [data-tools-edit]');
    if (tedit) {
      ev.preventDefault();
      const box = tedit.closest('.st-tools');
      const entry = _entryByPath.get(box.dataset.path);
      if (!entry) return;
      const open = !_toolsOpen.has(entry.path);
      if (open) _toolsOpen.add(entry.path); else _toolsOpen.delete(entry.path);
      box.classList.toggle('open', open);
      tedit.textContent = open ? 'Done' : 'Edit';
      box.querySelectorAll('.st-tools-grp').forEach(n => n.remove());
      if (open) box.insertAdjacentHTML('beforeend', toolsGroupsHtml(entry, toolList(entry)));
      return;
    }
    const tall = ev.target.closest('.st-tools [data-tools-all]');
    if (tall) {
      ev.preventDefault();
      const on = tall.dataset.toolsAll === 'on';
      const grp = tall.closest('.st-tools-grp');
      grp.querySelectorAll('[data-tool]').forEach(chip => { chip.classList.toggle('on', on); chip.setAttribute('aria-pressed', String(on)); });
      writeTools(tall.closest('.st-tools'));
      return;
    }
    const tchip = ev.target.closest('.st-tools-grid [data-tool]');
    if (tchip) {
      ev.preventDefault();
      const on = !tchip.classList.contains('on');
      tchip.classList.toggle('on', on);
      tchip.setAttribute('aria-pressed', String(on));
      writeTools(tchip.closest('.st-tools'));
      return;
    }
    const bool = ev.target.closest('.mc-toggle[data-type="bool"]');
    if (bool) {
      const entry = _entryByPath.get(bool.dataset.path);
      if (!entry) return;
      bool.classList.toggle('on');
      bool.setAttribute('aria-pressed', String(bool.classList.contains('on')));
      const lbl = bool.querySelector('.tlbl');
      if (lbl) lbl.textContent = bool.classList.contains('on') ? 'On' : 'Off';
      noteChange(entry, bool.classList.contains('on'));
      paintField(entry);
      updateSaveBar();
      return;
    }
    const clr = ev.target.closest('[data-clear]');
    if (clr) {
      ev.preventDefault();
      _dirty.set(clr.dataset.clear, null);
      syncClearButton(clr.dataset.clear);
      const e = _entryByPath.get(clr.dataset.clear);
      if (e) paintField(e);
      updateSaveBar();
      return;
    }
    const rst = ev.target.closest('[data-reset]');
    if (rst) {
      ev.preventDefault();
      _dirty.set(rst.dataset.reset, null);
      _invalid.delete(rst.dataset.reset);
      render();
      return;
    }
    const svc = ev.target.closest('[data-restart]');
    if (svc) { ev.preventDefault(); restartService(svc.dataset.restart); return; }
    if (ev.target.closest('#adminSettingsSaveBtn')) { ev.preventDefault(); save(); return; }
    if (ev.target.closest('#adminSettingsDiscardBtn')) {
      ev.preventDefault(); _dirty.clear(); _invalid.clear(); load(); return;
    }
    if (ev.target.closest('#adminSettingsResyncBtn')) {
      ev.preventDefault(); resyncDrift(Object.keys(_data.drift || {}));
    }
  }

  function bindOnce(root) {
    if (root._stBound) return;
    root._stBound = true;
    root.addEventListener('input', onInput);
    root.addEventListener('change', onInput);
    root.addEventListener('click', onClick);
  }

  // ── save ──────────────────────────────────────────────────────────
  async function save() {
    if (_invalid.size) return;
    const changes = Object.fromEntries(_dirty);
    const msg = $('adminSettingsSaveMsg');
    if (msg) msg.textContent = 'saving…';
    let r, d;
    try {
      r = await fetch('/api/admin/settings', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ changes }),
      });
      d = await r.json().catch(() => ({}));
    } catch (e) {
      if (msg) msg.textContent = `save failed — ${String(e)}`;
      return;
    }
    if (r.ok && d.ok) {
      if (d.ae_sync_failed) {
        (d.applied || []).forEach(p => _dirty.delete(p));
        if (_dirty.size) {
          _data.ae_sync_pending = d.ae_sync_pending || [];
          render();
          const m = $('adminSettingsSaveMsg');
          if (m) m.textContent = `saved locally; AE sync failed: ${d.ae_sync_failed}${aeQueuedSuffix(d)}`;
          return;
        }
      }
      _dirty.clear();
      _invalid.clear();
      await load();
      showResult(d);
      if ((d.restart_required || []).length && typeof adminLoadHealth === 'function') adminLoadHealth();
    } else {
      if (msg) msg.textContent = 'save failed — fix the errors below';
      showErrors(d.errors || { _: d.error || `HTTP ${r.status}` });
    }
  }

  function showErrors(errors) {
    for (const [path, m] of Object.entries(errors)) {
      _invalid.set(path, m);
      const e = _entryByPath.get(path);
      if (e) paintField(e);
    }
    updateSaveBar();
  }

  function showResult(d) {
    const note = document.createElement('div');
    note.className = 'notice info';
    note.textContent = d.ae_sync_failed
      ? `Saved locally, but alarm-engine sync failed: ${d.ae_sync_failed}${aeQueuedSuffix(d)}`
      : '✓ Saved';
    const root = $('adminSettingsRoot');
    root.insertBefore(note, root.firstChild);
    setTimeout(() => note.remove(), 6000);
  }

  // ── queued alarm-engine edits (#667) ──────────────────────────────
  let _aePollTimer = null;
  function aeRetryText() {
    const s = Math.round((_data && _data.ae_sync_retry_s) || 30);
    return `the manager retries every ${s} s until the alarm engine acks`;
  }
  function aeQueuedSuffix(d) {
    return d.ae_sync_pending && d.ae_sync_pending.length ? ` — queued; ${aeRetryText()}` : '';
  }

  async function resyncDrift(paths) {
    const msg = $('adminSettingsResyncMsg');
    if (msg) msg.textContent = 're-syncing…';
    let r, d;
    try {
      r = await fetch('/api/admin/settings', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ changes: {}, resync_ae: paths }),
      });
      d = await r.json().catch(() => ({}));
    } catch (e) {
      if (msg) msg.textContent = `re-sync failed — ${e}`;
      return;
    }
    if (r.ok && d.ok && !d.ae_sync_failed) { await load(); return; }
    if (msg) msg.textContent = `re-sync failed — ${d.ae_sync_failed || d.error || `HTTP ${r.status}`}`;
  }

  // ── restart ───────────────────────────────────────────────────────
  function bannerMsg(text, isErr) {
    const el = $('adminSettingsRestartMsg');
    if (!el) return;
    el.textContent = text;
    el.style.color = isErr ? 'var(--bad-text)' : 'var(--fg-dim)';
  }

  // Re-read settings every 4 s until the restarted alarm engine answers again (90 s cap).
  async function reloadUntilAeBack(deadline = Date.now() + 90000) {
    if (_dirty.size) return;
    await load();
    const topo = _data.topology || {};
    if (topo.ae_config_reachable === false && Date.now() < deadline) {
      setTimeout(() => reloadUntilAeBack(deadline), 4000);
    }
  }

  async function restartService(svc) {
    const label = _LABEL[svc] || svc;
    const okGo = await _themedConfirm({
      title: `Restart ${label}?`,
      bodyHtml: svc === 'manager'
        ? 'The manager will restart and the dashboard will be briefly unavailable.'
        : 'The alarm engine will restart. Agents buffer and retry, so no data is lost.',
      confirmLabel: 'Restart', cancelLabel: 'Cancel', danger: true,
    });
    if (!okGo) return;
    bannerMsg(`restarting ${label}…`);
    try {
      const r = await fetch(`/api/admin/service/${svc}/restart`, { method: 'POST' });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok) {
        if (svc === 'manager') {
          bannerMsg('manager restarting — reloading in ~6s');
          setTimeout(() => location.reload(), 6000);
        } else {
          bannerMsg(`✓ ${label} restart requested`);
          setTimeout(reloadUntilAeBack, 4000);
        }
      } else {
        bannerMsg(`${label} restart failed — ${d.error || `HTTP ${r.status}`}`, true);
      }
    } catch (e) {
      if (svc === 'manager') {
        bannerMsg('manager restarting — reloading in ~6s');
        setTimeout(() => location.reload(), 6000);
      } else {
        bannerMsg(`${label} restart error — ${e}`, true);
      }
    }
  }

  // ── header controls ───────────────────────────────────────────────
  function wireHeader() {
    const f = $('stFilter');
    if (f && !f._stBound) {
      f._stBound = true;
      f.addEventListener('input', () => { _filter = f.value.trim(); render(); });
      f.addEventListener('keydown', ev => {
        if (ev.key === 'Escape') { f.value = ''; _filter = ''; render(); f.blur(); }
      });
    }
    if (!document._stSlashBound) {
      document._stSlashBound = true;
      // `/` focuses the filter while Admin › Settings is showing (matches Audit).
      document.addEventListener('keydown', ev => {
        if (ev.key !== '/' || ev.ctrlKey || ev.metaKey || ev.altKey) return;
        const tag = (document.activeElement && document.activeElement.tagName) || '';
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
        if (typeof _subTabState !== 'undefined' && _subTabState.admin !== 'settings') return;
        if (typeof _activeTab !== 'undefined' && _activeTab !== 'admin') return;
        const box = $('stFilter');
        if (!box) return;
        ev.preventDefault(); box.focus();
      });
    }
    const nav = $('stNav');
    if (nav && !nav._stBound) {
      nav._stBound = true;
      nav.addEventListener('click', ev => {
        const b = ev.target.closest('button[data-group]');
        if (!b) return;
        if (ev.target.closest('.tog')) { navToggle(b.dataset.group); return; }
        selectGroup(b.dataset.group);
      });
      nav.addEventListener('keydown', ev => {
        if (ev.key !== 'ArrowRight' && ev.key !== 'ArrowLeft') return;
        const b = ev.target.closest('button.has-sub[data-group]');
        if (!b) return;
        ev.preventDefault();
        if ((ev.key === 'ArrowRight') !== navExpanded(b.dataset.group)) navToggle(b.dataset.group);
      });
    }
    const sel = $('stNavSel');
    if (sel && !sel._stBound) {
      sel._stBound = true;
      sel.addEventListener('change', () => selectGroup(sel.value));
    }
  }
  if (typeof document !== 'undefined') {
    wireHeader();
    document.addEventListener('DOMContentLoaded', wireHeader);
  }

  window.adminSettingsLoad = load;
  window.adminSettingsOpenGroup = openGroup;
  window.adminSettingsRefreshTower = () => loadTowerExtras(true);
  window.SettingsFields = {
    render: (entries, values, defs, over) => renderFields(entries, values, defs, over),
    fieldHtml, validate, splitUnit, groupMeta, readInput, firstSentence, applyDirtyValues,
    restartNotice: restartNoticeHtml,
  };
})();
