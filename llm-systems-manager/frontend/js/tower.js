// Tower drawer (#924): open/pin/resize, state poll, run + SSE, composer.
// DOM only; logic in js/lib/tower-view.js.
(() => {
  'use strict';
  const KEY = 'lsm.tower';
  const $ = id => document.getElementById(id);
  let _api = null, _view = null, _state = null, _thread = null, _sse = null, _runId = null, _notice = null;
  let _openTicks = new Set(), _lastKey = '', _unread = 0, _pending = [];
  let _prefs = { open: false, pinned: false, width: 400, thread: null, noCtx: false };
  let _insights = [], _insightsNew = 0, _insightsRev = null, _openIns = new Set(), _toasted = null, _insNotice = null, _tab = 'conv', _flash = null, _flashT = null;
  let _histOpen = false;
  let _readOnly = false;   // the open conversation belongs to Forecast: shown, never continued
  let _timers = [], _timersAt = 0, _timerPoll = null, _timerTick = null, _timersBusy = false, _reports = [];
  let _checkPoll = 0;
  let _clicked = null, _returnTo = null;
  const _bootS = Date.now() / 1000;
  // The toolbar Tower button and the sidebar Tower item that are on the page.
  const _towerBtns = () => [$('towerBtn'), $('towerNav')].filter(Boolean);
  // Remembers which Tower button was clicked so closing can return focus to it.
  document.addEventListener('click', e => { _clicked = (e.target.closest && e.target.closest('#towerBtn,#towerNav')) || null; }, true);

  function loadPrefs() { try { _prefs = { ..._prefs, ...(JSON.parse(localStorage.getItem(KEY) || '{}')) }; } catch (_) { /* fresh */ } }
  function savePrefs() { try { localStorage.setItem(KEY, JSON.stringify(_prefs)); } catch (_) { /* private mode */ } }

  // Identifies everything the drawer body is rendered from: state view + page.
  function bodyKey(v) {
    if (!v) return '';
    const p = pageContext();
    return [v.off, v.noModel, v.admin, v.chip ? `${v.chip.model}|${v.chip.provider}|${v.chip.host}` : '',
            v.check ? `${v.check.grade}|${v.check.small}` : '',
            p.tab || '', p.sub || ''].join('\u0001');
  }

  // Only a 200 payload replaces the known state; a failed poll changes nothing.
  async function towerRefreshState() {
    let next = null;
    try { const r = await fetch('/api/tower/state'); if (r.ok) next = await r.json(); } catch (_) { /* offline */ }
    if (!next) return;
    _api = next;
    const prevRev = _insightsRev;
    _insightsNew = Number(_api.insights_new || 0);
    _insightsRev = _api.insights_rev ?? null;
    _view = TW.stateView(_api);
    clearTimeout(_checkPoll);
    if (_view.check && _view.check.grade === 'pending') _checkPoll = setTimeout(towerRefreshState, 8000);
    const btns = _towerBtns();
    if (!btns.length) return;
    for (const b of btns) { b.hidden = _view.off && !_view.admin; b.classList.toggle('off', _view.off); }
    if (_view.off && !_view.admin && isOpen()) towerClose();
    paintHeader();
    paintBadge();
    maybeToast();
    if (isOpen() && !_view.off && _insightsRev !== prevRev) {
      loadInsights().then(() => { paintInsights(); markInsightsSeen(); });
    } else if (isOpen()) paintInsights();
    if (isOpen() && bodyKey(_view) !== _lastKey) refreshBody();
    if (!_view.off && (Number(_api.timers || 0) > 0 || TW.liveTimers(_timers).length)) loadTimers();
    else if (_view.off) { _timers = []; paintTimers(); }
  }

  // Timers (#1029): the strip under the tabs lists the user's live timers; a finished one hands its report run to the drawer.
  async function loadTimers() {
    if (_timersBusy) return;
    _timersBusy = true;
    let list = null;
    try { const r = await fetch('/api/tower/timers'); if (r.ok) { const d = await r.json(); if (d.ok) list = d.timers || []; } } catch (_) { /* next poll */ }
    finally { _timersBusy = false; }
    if (!list) return;
    for (const t of TW.finishedTimers(_timers, list)) {
      if (!_reports.some(r => r.run_id === t.run_id)) _reports.push({ run_id: t.run_id, thread_id: t.thread_id });
    }
    _timers = list; _timersAt = Date.now() / 1000;
    paintTimers();
    await attachReports();
  }
  // Hands finished timers' report runs to the drawer: the open thread's run is attached once the drawer is idle,
  // other threads' runs only mark the button while the drawer is closed.
  async function attachReports() {
    const keep = [];
    for (const r of _reports) {
      if (!_thread || r.thread_id !== _thread.id) { if (!isOpen()) markUnread(); continue; }
      if (_runId === r.run_id) continue;
      if (_state && _state.status !== 'idle') { keep.push(r); continue; }
      await reloadThread();
      reopenLastTurn();
      _state = TW.reduce(_state, { event: 'status', state: 'thinking' }); paintBody({ toBottom: true });
      attach(r.run_id);
    }
    _reports = keep;
  }
  function timerRowHtml(t) {
    const line = TW.timerLine(t, Date.now() / 1000 - _timersAt);
    return `<div class="tmr" data-tmr="${TW.esc(t.id)}"><span class="lbl" title="${TW.esc(t.label)}">⏱ ${TW.esc(t.label)}</span><span class="st">${TW.esc(line)}</span>`
      + `<button type="button" class="lnk" data-tmr-cancel="${TW.esc(t.id)}">Cancel</button></div>`;
  }
  function paintTimers() {
    const el = $('twTimers'); if (!el) return;
    const live = _view && !_view.off ? TW.liveTimers(_timers) : [];
    el.hidden = !live.length;
    el.innerHTML = live.map(timerRowHtml).join('');
    if (live.length && !_timerPoll) {
      _timerPoll = setInterval(loadTimers, 5000);
      _timerTick = setInterval(paintTimers, 1000);
    } else if (!live.length && _timerPoll) {
      clearInterval(_timerPoll); clearInterval(_timerTick); _timerPoll = _timerTick = null;
    }
  }
  async function cancelTimer(id) {
    let res = null;
    try { res = await fetch(`/api/tower/timers/${encodeURIComponent(id)}/cancel`, { method: 'POST' }); } catch (_) { /* offline */ }
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok || !d.ok) { _notice = d.error === 'not live' ? 'That timer already finished.' : 'Could not cancel the timer; try again.'; paintBody(); }
    await loadTimers();
    const t = d.timer;
    if (t && _thread && t.thread_id === _thread.id && _state && _state.status === 'idle') reloadThread();
  }

  // One toast per fresh insight while the drawer is closed; nothing older than this page load.
  function maybeToast() {
    const li = _api && _api.latest_insight;
    if (!li || isOpen() || !_insightsNew || _toasted === li.id || Number(li.created || 0) < _bootS) return;
    if (typeof _activeTab !== 'undefined' && _activeTab === 'events') return;
    _toasted = li.id;
    if (typeof showToast === 'function') showToast(`Tower · ${li.rule || 'Alert'}`, li.summary || '', li.severity || 'warning', false, '', 'alert', '', null, 9000);
  }
  async function loadInsights() {
    try { const r = await fetch('/api/tower/insights'); if (r.ok) { const d = await r.json(); if (d.ok) _insights = TW.visibleInsights(d.insights); } } catch (_) { /* keep the last list */ }
  }
  // Marks new insights seen once the Insights tab is on screen in an open drawer.
  function markInsightsSeen() {
    if (!_insightsNew || !isOpen() || _tab !== 'ins') return;
    _insightsNew = 0; paintBadge(); paintInsights();
    fetch('/api/tower/insights/seen', { method: 'POST' }).catch(() => { /* next poll retries */ });
  }

  function isOpen() { return !!($('towerOverlay') && $('towerOverlay').classList.contains('open')); }
  function towerToggle() { isOpen() ? towerClose() : towerOpen(); }

  // Repaints the body; the off and no-model states create no thread.
  function refreshBody() {
    if (!_view || _view.off) { paintBody(); paintInsights(); return; }
    const loads = _view.noModel ? [loadInsights()] : [ensureThread(), loadInsights()];
    Promise.all(loads).then(() => { paintBody(); paintInsights(); markInsightsSeen(); });
  }

  // Badge = replies that landed while closed + new insights while closed; the glow follows replies only.
  function paintBadge() {
    const n = _unread + (isOpen() ? 0 : _insightsNew);
    for (const b of _towerBtns()) b.classList.toggle('unread', _unread > 0);
    for (const badge of [$('towerBadge'), $('towerNavBadge')]) {
      if (badge) { badge.textContent = n ? String(n) : ''; badge.hidden = !n; }
    }
  }
  function markUnread() { _unread += 1; paintBadge(); }
  function clearUnread() { _unread = 0; paintBadge(); }

  function towerOpen() {
    const ov = $('towerOverlay'); if (!ov) return;
    ov.classList.add('open');
    _returnTo = _clicked; _clicked = null;
    for (const b of _towerBtns()) { b.classList.add('open'); b.setAttribute('aria-expanded', 'true'); }
    if (_insightsNew) _tab = 'ins';
    clearUnread();
    document.addEventListener('keydown', onKey);
    _prefs.open = true; savePrefs();
    applyDock();
    refreshBody();
    setTimeout(() => $('towerAside')?.focus({ preventScroll: true }), 0);
  }
  function towerClose(opts) {
    $('towerOverlay')?.classList.remove('open');
    for (const b of _towerBtns()) { b.classList.remove('open'); b.setAttribute('aria-expanded', 'false'); }
    document.body.classList.remove('tw-docked', 'tw-lock');
    _prefs.open = false; savePrefs();
    const back = _returnTo; _returnTo = null; _clicked = null;
    if (opts && opts.returnFocus === false) return;
    // Focus goes to the button that opened the drawer, else the toolbar button.
    if (back && !back.hidden) back.focus({ preventScroll: true });
    const btn = $('towerBtn');
    if (btn && !btn.hidden && (!back || document.activeElement !== back)) btn.focus({ preventScroll: true });
  }
  // Width of the page's vertical scrollbar (0 for overlay scrollbars); measured only while the page can scroll.
  let _sbw = 0;
  function measureScrollbar() {
    if (document.body.classList.contains('tw-lock')) return _sbw;
    const w = window.innerWidth - document.documentElement.clientWidth;
    _sbw = Number.isFinite(w) ? Math.max(0, Math.min(30, w)) : 0;
    return _sbw;
  }
  // Drawer width in px: 400 when unset; at most the larger of 560 and half the window, never wider than the
  // window minus 48 px, and never under 360.
  function drawerWidth(w) {
    const iw = window.innerWidth || 0, max = Math.min(iw - 48, Math.max(560, Math.floor(iw * 0.5)));
    return Math.max(360, Math.min(max, typeof w === 'number' && Number.isFinite(w) ? w : 400));
  }
  // Overlay locks the page behind the drawer; docked insets the drawer by the scrollbar width (#988).
  function applyDock() {
    const open = isOpen(), docked = !!_prefs.pinned && open;
    document.documentElement.style.setProperty('--tw-sbw', measureScrollbar() + 'px');
    document.body.classList.toggle('tw-docked', docked);
    document.body.classList.toggle('tw-lock', open && !docked);
    document.documentElement.style.setProperty('--tw-w', drawerWidth(_prefs.width) + 'px');
    $('twPin')?.classList.toggle('on', !!_prefs.pinned);
    $('twPin')?.setAttribute('aria-pressed', String(!!_prefs.pinned));
  }
  window.addEventListener('resize', () => { if (isOpen()) applyDock(); });
  function onKey(ev) {
    if (ev.key === 'Escape' && isOpen() && !_prefs.pinned) towerClose();
  }
  // Tab and sub-tab switches repaint the context chip and, when the page changed, the body.
  function onTabChange() {
    if (!isOpen() || !_view) return;
    paintHeader();
    if (bodyKey(_view) !== _lastKey) refreshBody();
  }
  document.addEventListener('lsm:tab', onTabChange);
  document.addEventListener('keydown', ev => {
    if (ev.altKey && !ev.ctrlKey && !ev.metaKey && (ev.key === 't' || ev.key === 'T' || ev.key === '†')) {
      const tag = (ev.target && ev.target.tagName) || '';
      if (tag === 'INPUT' || tag === 'TEXTAREA') return;
      const btn = $('towerBtn');
      if (btn && !btn.hidden) { ev.preventDefault(); towerToggle(); }
    }
  });

  function pageContext() {
    const cards = [...document.querySelectorAll('.tab-panel.active [data-card], .sub-tab-panel.active [data-card]')]
      .filter(el => el.offsetParent !== null).map(el => el.dataset.card);
    const alert = (window._activeAlerts || [])[0];
    const tab = typeof _activeTab !== 'undefined' ? _activeTab : '';
    const subs = typeof _subTabState !== 'undefined' ? _subTabState : {};
    return TW.pageContext({ tab, sub: (subs && subs[tab]) || '', cards, alertId: alert && alert.id });
  }

  async function ensureThread() {
    if (_thread) return _thread;
    if (_prefs.thread) {
      const r = await fetch(`/api/tower/threads/${encodeURIComponent(_prefs.thread)}`);
      if (r.ok) { const d = await r.json(); if (d.ok) { _thread = d.thread; _readOnly = !!d.read_only; _state = { ...TW.initial(), turns: TW.threadView(d.messages) }; resumeRun(d.active_run); return _thread; } }
    }
    return newThread();
  }
  // Shows a kept Forecast conversation read-only; false when it no longer exists. The user's own thread is remembered.
  async function openThread(tid) {
    const r = await fetch(`/api/tower/threads/${encodeURIComponent(tid)}`).catch(() => null);
    const d = r && r.ok ? await r.json().catch(() => null) : null;
    if (!d || !d.ok) return false;
    await parkRun();
    _notice = null; _openTicks = new Set(); _pending = [];
    _thread = d.thread; _readOnly = !!d.read_only;
    _state = { ...TW.initial(), turns: TW.threadView(d.messages) };
    if (!_readOnly) { _prefs.thread = _thread.id; savePrefs(); }
    towerOpen(); setTab('conv'); paintBody({ toBottom: true });
    return true;
  }
  // A reloaded thread takes its run back: a parked action card keeps Stop and the decision buttons (#956),
  // and a run still answering is re-attached so the reply lands instead of being cancelled.
  // A stored turn still being answered (a timer report) takes the streamed answer instead of a new turn.
  function reopenLastTurn() {
    const turns = _state.turns.slice(), t = turns[turns.length - 1];
    if (t && t.role === 'tower' && t.done && !t.text && !t.error) { turns[turns.length - 1] = { ...t, done: false }; _state = { ..._state, turns }; }
  }
  function resumeRun(activeRun) {
    const live = TW.liveRun(_state.turns);
    if (live) {
      const turns = _state.turns.slice();
      turns[turns.length - 1] = { ...turns[turns.length - 1], done: false };
      _state = { ..._state, turns, status: live.status === 'running' ? 'thinking' : 'awaiting' };
      if (live.status === 'running') attach(live.runId); else _runId = live.runId;
      return;
    }
    if (activeRun) { reopenLastTurn(); _state = TW.reduce(_state, { event: 'status', state: 'thinking' }); attach(activeRun); }
  }
  async function newThread(opts) {
    await parkRun();
    _notice = null; _openTicks = new Set(); _pending = [];
    const body = { page: pageContext() };
    if (opts && opts.title) body.title = String(opts.title).slice(0, 60);
    const r = await fetch('/api/tower/threads', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const d = r.ok ? await r.json() : { ok: false };
    _thread = d.ok ? d.thread : null;
    _readOnly = false;
    _state = TW.initial();
    _prefs.thread = _thread ? _thread.id : null; savePrefs();
    return _thread;
  }

  function paintHeader(page) {
    const chip = $('twModelChip'), ctx = $('twCtxChip'), check = $('twCheckChips');
    if (chip) {
      const c = _view && _view.chip;
      if (c) {
        const sfx = [c.provider, c.host].filter(Boolean).map(x => `· ${TW.esc(x)}`).join(' ');
        chip.innerHTML = `<i></i><b>${TW.esc(c.model)}</b>${sfx ? `<span class="sfx">${sfx}</span>` : ''}`;
        chip.title = [c.model, c.provider, c.host].filter(Boolean).join(' · ');
      } else if (_view && _view.off) {
        chip.innerHTML = '<i class="dim"></i><b>Off</b>'; chip.title = 'Tower is off';
      } else {
        chip.innerHTML = '<i class="warn"></i><b>No model loaded</b>'; chip.title = 'No chat model is loaded';
      }
    }
    if (check) {
      const chips = _view && _view.chip ? TW.checkChips(_view.check) : [];
      check.innerHTML = chips.map(c => `<span class="chip chk ${c.cls}" data-tip="${TW.esc(c.title)}">${TW.esc(c.short || c.text)}</span>`).join('');
    }
    if (ctx) {
      const p = page || pageContext();
      const label = [p.tab, p.sub].filter(Boolean).join(' · ') || 'no page context';
      ctx.innerHTML = `${TW.esc(label)}<span class="x">✕</span>`;
      ctx.title = _prefs.noCtx ? 'Page context is excluded · click to send it' : 'Page context sent with each question · click to exclude';
      ctx.setAttribute('aria-pressed', String(!_prefs.noCtx));
      ctx.classList.toggle('off', !!_prefs.noCtx);
    }
  }

  function rawHtml(t) {
    if (t.result == null) return '';
    const s = typeof t.result === 'string' ? t.result : JSON.stringify(t.result, null, 2);
    return `<pre class="raw">${TW.esc(s.slice(0, 4000))}</pre>`;
  }
  function tickHtml(t, key) {
    if (t.note) return `<div class="tick note"><span class="k">·</span>${TW.esc(t.note)}</div>`;
    const open = _openTicks.has(key);
    const label = String(t.summary || t.name || '').replace(/\s*·\s*\d+\s*ms\s*$/, '');
    const ms = t.ms == null ? '' : `${t.ms} ms`;
    const snap = t.name === 'timer' ? snapshotHtml(TW.timerSnapshot(t.result))
      : t.name === 'host_history' ? TW.historyCharts(t.result).map(historyChartHtml).join('') : '';
    return `<button type="button" class="tick${t.ok ? '' : ' bad'}${open ? ' open' : ''}" data-tk="${TW.esc(key)}" aria-expanded="${open}">`
      + `<span class="k">${t.ok ? '▸' : '✕'}</span>${TW.esc(label)}<span class="ms">${TW.esc(ms)}</span></button>${snap}${rawHtml(t)}`;
  }
  // A host_history result's chart under its tick: full width, min/max and first/last labels, the peak marked (#1043).
  function historyChartHtml(chart) {
    const c = TW.historyChart(chart, 240, 60);
    if (!c) return '';
    return `<div class="snap hchart"><div class="ax"><span>${TW.esc(c.hi)}</span><span class="pk">${TW.esc(c.peak)}</span></div>`
      + `<div class="plot"><svg viewBox="0 0 ${c.w} ${c.h}" preserveAspectRatio="none" aria-hidden="true"><path d="${c.d}"/></svg>`
      + `<span class="dot" style="left:${c.peakPct.x.toFixed(1)}%;top:${c.peakPct.y.toFixed(1)}%"></span></div>`
      + `<div class="ax"><span>${TW.esc(c.lo)}</span><span>${TW.esc(c.first)} → ${TW.esc(c.last)}</span></div>`
      + `<span class="snapc">${TW.esc(c.caption)}</span></div>`;
  }
  // Keeps the streaming caret inline at the end of the last rendered paragraph.
  function answerHtml(t) {
    const html = TW.md(t.text);
    if (t.done) return html;
    return html.endsWith('</p>') ? `${html.slice(0, -4)}<span class="caret"></span></p>` : `${html}<span class="caret"></span>`;
  }
  const TIER_LABEL = { read: 'answer only', operate: 'answer and act', admin: 'answer and act, incl. admin actions' };
  // Pending and running actions render as a card; every other status is one tick.
  function actionHtml(a) {
    if (a.tool === 'ask_operator') return questionHtml(a);
    const running = a.status === 'running';
    const stale = a.status === 'pending' && a.expires != null && a.expires * 1000 < Date.now();
    if (a.status === 'pending' || running) {
      const who = a.role === 'admin' ? 'admins only' : 'allowed for operators';
      const mine = a.role !== 'admin' || !!(_view && _view.admin);
      const eyebrow = running ? 'Running…' : stale ? 'Approval expired' : mine ? 'Needs your approval' : "Needs an admin's approval";
      const btns = (stale || running || !mine) ? '' : `<div class="btns"><button type="button" class="mcbtn mcbtn-pri mcbtn-sm" data-approve="${TW.esc(a.id)}">Approve</button>`
        + `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" data-deny="${TW.esc(a.id)}">Deny</button></div>`;
      const opts = (!stale && !running && mine) ? optionsHtml(a) : '';
      return `<div class="act${running ? ' running' : ''}" data-act="${TW.esc(a.id)}"><div class="eyebrow">${TW.esc(eyebrow)}</div>`
        + `<h4>${TW.esc(a.card.title || a.tool)}</h4><div class="tgt">${TW.esc(a.card.target || '')}</div>`
        + `<p>${TW.esc(a.card.does || '')}${a.card.not ? ' ' + TW.esc(a.card.not) : ''}</p>${opts}`
        + `<div class="role">${TW.esc(TIER_LABEL[a.tier] || a.tier)} · ${who} · audit: <span class="m-mono">${TW.esc(a.actor)}</span></div>${btns}</div>`;
    }
    const ok = a.status === 'done';
    const tail = ok ? (a.ms != null ? `${a.ms} ms` : '') : a.status;
    const msg = a.message && a.status !== 'done' && a.message !== a.status ? ` · ${TW.esc(a.message)}` : '';
    return `<div class="tick act${ok ? ' ok' : ' bad'}"><span class="k">${ok ? '✓' : '✕'}</span>${TW.esc(a.card.title || a.tool)}${msg}<span class="ms">${TW.esc(tail)}</span></div>`;
  }
  // A question card: one tab per question, one row per choice, Other with a text field, Submit + Dismiss (#1028).
  const _qSel = {}, _qOther = {}, _qTab = {};
  const OTHER = '__other__';
  function questionList(a) {
    const qs = (a.card && a.card.questions) || [];
    return qs.length ? qs : [{ question: (a.card && a.card.question) || '', choices: (a.card && a.card.choices) || [], label: '' }];
  }
  function questionAnswers(a) {
    const sel = _qSel[a.id] || {}, other = _qOther[a.id] || {};
    return questionList(a).map((q, i) => TW.qAnswer(q, sel[i], other[i]));
  }
  function questionHtml(a) {
    const qs = questionList(a), id = TW.esc(a.id), first = (qs[0] && qs[0].question) || '';
    const stale = a.status === 'pending' && a.expires != null && a.expires * 1000 < Date.now();
    if (a.status === 'pending') {
      if (stale) return `<div class="act q" data-act="${id}"><div class="eyebrow">Question expired</div><h4>${TW.esc(first)}</h4></div>`;
      const sel = _qSel[a.id] || {}, other = _qOther[a.id] || {}, answers = questionAnswers(a);
      const cur = Math.min(_qTab[a.id] || 0, qs.length - 1), q = qs[cur];
      const tabs = qs.length > 1 ? '<div class="qtabs">' + qs.map((x, i) =>
        `<button type="button" class="qtab${i === cur ? ' on' : ''}${TW.qAnswered(answers[i]) ? ' done' : ''}" data-qtab="${id}" data-i="${i}">${TW.esc(x.label || `Question ${i + 1}`)}</button>`).join('') + '</div>' : '';
      const on = v => TW.qPicked(q, sel[cur], v);
      const box = q.multi ? `<button type="button" class="qbox" data-pick="${id}" data-i="${cur}" data-val="${OTHER}" aria-label="Remove the typed answer"><i></i></button>` : '<i></i>';
      const rows = (q.choices || []).map(c =>
        `<button type="button" class="choice${on(c) ? ' on' : ''}" data-pick="${id}" data-i="${cur}" data-val="${TW.esc(c)}" aria-pressed="${on(c)}"><i></i>${TW.esc(c)}</button>`).join('')
        + (on(OTHER)
          ? `<div class="choice other on">${box}<input type="text" data-other-input="${id}" data-i="${cur}" maxlength="500" placeholder="Type your answer" aria-label="Your answer" value="${TW.esc(other[cur] || '')}"></div>`
          : `<button type="button" class="choice other" data-pick="${id}" data-i="${cur}" data-val="${OTHER}"><i></i>Other…</button>`);
      const hint = q.multi ? '<div class="qhint">Pick one or more</div>' : '';
      const ready = answers.every(TW.qAnswered);
      const btns = `<div class="btns"><button type="button" class="mcbtn mcbtn-pri mcbtn-sm" data-submit="${id}"${ready ? '' : ' disabled'}>Submit</button>`
        + `<button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" data-dismiss="${id}">Dismiss</button></div>`;
      return `<div class="act q${q.multi ? ' multi' : ''}" data-act="${id}"><div class="eyebrow">Tower asks</div>${tabs}<h4>${TW.esc(q.question)}</h4>${hint}<div class="choices">${rows}</div>${btns}</div>`;
    }
    const ok = a.status === 'done';
    const more = qs.length > 1 ? ` (+${qs.length - 1} more)` : '';
    const tail = ok ? '' : TW.esc(a.message && a.message !== a.status ? `${a.status} · ${a.message}` : a.status);
    return `<div class="tick act${ok ? ' ok' : ' bad'}"><span class="k">${ok ? '✓' : '✕'}</span>${TW.esc(first + more)}<span class="ms">${tail}</span></div>`;
  }
  function forgetQuestion(aid) { delete _qSel[aid]; delete _qOther[aid]; delete _qTab[aid]; }
  // Moves to the next unanswered tab after a pick; false when every question is answered.
  function advanceQuestion(aid) {
    const a = actionById(aid);
    if (!a) return false;
    const answers = questionAnswers(a), cur = _qTab[aid] || 0;
    const order = answers.map((_, i) => (cur + 1 + i) % answers.length);
    const next = order.find(i => !TW.qAnswered(answers[i]));
    if (next == null) return false;
    _qTab[aid] = next;
    return true;
  }
  // Option chips on an approval card; the picks ride along with the approve request (#1002).
  const _optSel = {};
  function optionPicks(a) {
    const sel = _optSel[a.id] || {}, out = {};
    for (const o of (a.card && a.card.options) || []) { if (o && o.name) out[o.name] = sel[o.name] != null ? sel[o.name] : String(o.value == null ? '' : o.value); }
    return out;
  }
  function optionsHtml(a) {
    const list = (a.card && a.card.options) || [];
    if (!list.length) return '';
    const picks = optionPicks(a);
    return '<div class="opts">' + list.map(o => `<div class="opt"><span class="ol">${TW.esc(o.label || o.name)}</span><div class="chips">`
      + (o.choices || []).map(c => { const v = String(c && c.value != null ? c.value : c), l = c && c.label != null ? c.label : v;
        return `<button type="button" class="chip${picks[o.name] === v ? ' on' : ''}" data-opt="${TW.esc(a.id)}" data-name="${TW.esc(o.name)}" data-val="${TW.esc(v)}" aria-pressed="${picks[o.name] === v}">${TW.esc(l)}</button>`; }).join('')
      + '</div></div>').join('') + '</div>';
  }
  function actionById(aid) {
    for (const t of (_state && _state.turns) || []) for (const a of t.actions || []) if (a.id === aid) return a;
    return null;
  }
  function turnHtml(t, i) {
    if (t.role === 'user') return `<div class="u">${TW.esc(t.text)}</div>`;
    const log = t.ticks.length ? `<div class="log">${t.ticks.map((k, j) => tickHtml(k, `${i}:${j}`)).join('')}</div>` : '';
    const acts = (t.actions || []).map(actionHtml).join('');
    const body = t.text ? `<div class="ans">${answerHtml(t)}</div>` : (t.done ? '' : '<div class="ans"><span class="caret"></span></div>');
    const wait = !t.done && _state && _state.wait && i === _state.turns.length - 1 ? `<div class="wait">${TW.esc(TW.waitText(_state.wait))}</div>` : '';
    const drop = t.truncated ? '<div class="drop">some output was dropped</div>' : '';
    const err = t.error ? `<div class="notice"><h4><i></i>${TW.esc(t.error)}</h4></div>` : '';
    const note = t.note ? `<div class="tick"><span class="k">·</span>${TW.esc(t.note)}</div>` : '';
    return `<div class="t">${log}${acts}${wait}${body}${drop}${note}${err}</div>`;
  }
  function sugHtml(s) {
    const hi = TW.HELP_SUGS.includes(s) ? ' hi' : '';
    return `<button type="button" class="sug${hi}" data-sug="${TW.esc(s)}">${TW.esc(s)}</button>`;
  }
  function noticeHtml() {
    return _notice ? `<div class="notice"><h4><i></i>${TW.esc(_notice)}</h4></div>` : '';
  }
  // Banner over a Forecast conversation, with the way back to the user's own thread.
  function readOnlyHtml() {
    return '<div class="notice ro"><h4><i></i>Forecast held this conversation. It is read only.</h4>'
      + '<button type="button" class="lnk" data-tw-leave>Back to my conversation</button></div>';
  }
  // Questions typed while Tower is busy wait here and go out one at a time.
  function pendingHtml() {
    return _pending.map((t, i) => `<div class="u queued"><span class="ql">queued</span>${TW.esc(t)}`
      + `<button type="button" class="qx" data-qx="${i}" title="Remove from queue" aria-label="Remove queued question">✕</button></div>`).join('');
  }
  function insightHtml(r) {
    const v = TW.insightView(r, _view, Date.now() / 1000);
    const open = _openIns.has(v.id), id = TW.esc(v.id);
    const cls = `ins${v.cls ? ' ' + v.cls : ''}${v.id === _flash ? ' flash' : ''}`;
    const top = `<div class="m-top"><span class="rule">${TW.esc(v.rule)}</span>${v.host ? `<span class="host">${TW.esc(v.host)}</span>` : ''}<span class="age">${TW.esc(v.age)}</span></div>`;
    const checks = v.checks.map(c => `<div class="tick${c.ok ? '' : ' bad'}"><span class="k">${c.ok ? '▸' : '✕'}</span>${TW.esc(c.summary || c.name || '')}</div>`).join('');
    const hasDet = !!(v.detail || v.action || v.checks.length || v.auditActor || (v.applied && v.summary));
    const det = hasDet ? `<button type="button" class="lnk" data-ins-det="${id}" aria-expanded="${open}">Details ${open ? '▾' : '▸'}</button>` : '';
    const detb = open ? `<div class="detb">${v.applied && v.summary ? `<p>${TW.esc(v.summary)}</p>` : ''}${v.detail ? `<p>${TW.esc(v.detail)}</p>` : ''}`
      + `${v.action ? `<p><b>Suggested:</b> ${TW.esc(v.action)}</p>` : ''}${checks}${v.auditActor ? `<p class="aud">Audit: ${TW.esc(v.auditActor)}</p>` : ''}</div>` : '';
    const dismiss = `<button type="button" class="lnk" data-ins-dismiss="${id}">Dismiss</button>`;
    const alertLink = v.alertId ? `<button type="button" class="lnk" data-ins-open="${TW.esc(v.alertId)}">Alert</button>` : '';
    const chat = v.alertId && !_view.noModel ? `<button type="button" class="lnk" data-ins-chat="${id}" title="Start a conversation about this alert">Troubleshoot</button>` : '';
    const snap = snapshotHtml(v.snapshot);
    if (v.applied) {
      return `<div class="${cls}" data-ins="${id}">${top}<div class="acts"><span class="ok">✓ ${TW.esc(v.title)}${v.appliedBy ? ` · ${TW.esc(v.appliedBy)}` : ''}</span>${chat}${det}${dismiss}</div>${open ? snap : ''}${detb}</div>`;
    }
    if (v.running) {
      return `<div class="${cls}" data-ins="${id}">${top}<p class="sum">${TW.esc(v.summary)}</p><div class="acts"><span class="run">Running ${TW.esc(v.title)}…</span></div></div>`;
    }
    const apply = v.applyLabel ? `<button type="button" class="mcbtn mcbtn-pri mcbtn-sm" data-ins-apply="${id}">${TW.esc(v.applyLabel)}</button>` : '';
    const notes = (v.failed ? `<div class="fail">Failed: ${TW.esc(v.failed)}</div>` : '') + (v.held ? `<div class="fail">${TW.esc(v.held)}</div>` : '') + (v.adminOnly ? '<div class="fail">Admin only</div>' : '');
    return `<div class="${cls}" data-ins="${id}">${top}<p class="sum">${TW.esc(v.summary)}</p>${snap}${notes}<div class="acts">${apply}${dismiss}${alertLink}${chat}${det}</div>${detb}</div>`;
  }
  // The metric graph captured when the insight was made: series path plus a dashed threshold line (#980).
  function snapshotHtml(snapshot) {
    const sp = snapshot ? TW.sparkline(snapshot, 240, 36) : null;
    if (!sp) return '';
    const thr = sp.thrY !== null ? `<line class="thr" x1="0" x2="${sp.w}" y1="${sp.thrY}" y2="${sp.thrY}"/>` : '';
    return `<div class="snap"><svg viewBox="0 0 ${sp.w} ${sp.h}" preserveAspectRatio="none" aria-hidden="true">${thr}<path d="${sp.d}"/></svg><span class="snapc">${TW.esc(sp.caption)}</span></div>`;
  }
  // Opens a fresh thread about the insight's alert and asks the troubleshooting question first (#980).
  async function troubleshootInsight(id) {
    const r = _insights.find(x => x.id === id);
    if (!r) return;
    setTab('conv');
    await newThread({ title: TW.troubleshootTitle(r) });
    if (!_thread) { _notice = 'Tower could not start a thread; try again.'; paintBody(); return; }
    paintBody();
    send(TW.troubleshootPrompt(r), { tab: 'events', alertId: r.alert_id });
  }
  // Tab row, the one-line notice in the conversation, and the Insights view; off hides all three.
  function paintInsights() {
    const tabs = $('twTabs'), view = $('twInsView'), note = $('twInsNote'), body = $('twBody');
    if (!tabs || !view || !note || !body) return;
    const on = !!(_view && !_view.off);
    if (!on) _tab = 'conv';
    const ins = on && _tab === 'ins';
    tabs.hidden = !on;
    view.hidden = !ins;
    body.hidden = ins;
    paintTitle();
    for (const [elId, sel] of [['twTabConv', !ins], ['twTabIns', ins]]) {
      const b = $(elId); if (b) { b.classList.toggle('on', sel); b.setAttribute('aria-selected', String(sel)); }
    }
    const cnt = $('twInsCount');
    if (cnt) { cnt.textContent = _insightsNew ? String(_insightsNew) : ''; cnt.hidden = !_insightsNew; }
    const li = _api && _api.latest_insight;
    const showNote = !!(on && !ins && _insightsNew && li);
    note.hidden = !showNote;
    note.innerHTML = showNote ? `<span class="dot"></span><span class="txt">${_insightsNew > 1 ? `${_insightsNew} new insights · latest: ` : 'New insight: '}${TW.esc(li.rule || 'Alert')}</span>`
      + `<button type="button" class="lnk" data-ins-view="${TW.esc(li.id)}">View</button>` : '';
    if (!ins) return;
    const prevTop = view.scrollTop;
    const msg = _insNotice ? `<div class="notice"><h4><i></i>${TW.esc(_insNotice)}</h4></div>` : '';
    view.innerHTML = _insights.length
      ? `<div class="ins-h"><h3>Insights</h3><span class="cnt">${TW.esc(TW.insightsHeader(_insights))}</span><button type="button" class="lnk" id="twInsDismissAll">Dismiss all</button></div>`
        + msg + _insights.map(insightHtml).join('')
      : `<div class="m-empty"><h3>No insights</h3><p>${_api && _api.diagnose_alarms ? 'Each new alert gets a read-only look here as it opens.' : 'Turn on Diagnose new alarms in Settings to get a read-only look at each new alert.'}</p></div>` + msg;
    view.scrollTop = prevTop;
    const hit = _flash && [...view.querySelectorAll('[data-ins]')].find(e => e.dataset.ins === _flash);
    if (hit && typeof hit.scrollIntoView === 'function') hit.scrollIntoView({ block: 'nearest' });
  }
  function setTab(t) {
    if (_tab === t) return;
    _tab = t;
    paintInsights();
    markInsightsSeen();
  }
  // Highlights one card on the Insights tab for a moment.
  function flashInsight(id) {
    _flash = id;
    clearTimeout(_flashT);
    _flashT = setTimeout(() => { _flash = null; $('twInsView')?.querySelector('.ins.flash')?.classList.remove('flash'); }, 2500);
  }

  function paintBody(opts) {
    const body = $('twBody'), box = $('twBox'), input = $('twInput'), sugs = $('twSugs');
    if (!body || !_view) return;
    _histOpen = false;
    _lastKey = bodyKey(_view);
    const prevTop = body.scrollTop;
    const atBottom = (opts && opts.toBottom) || body.scrollHeight - prevTop - body.clientHeight < 24;
    body.onclick = null;
    const page = pageContext();
    paintHeader(page);
    if (_view.off) {
      body.innerHTML = `<div class="on-card"><h3>Turn on Tower</h3><p>Answers questions about your hosts, models, alerts and energy using a model you already run behind the gateway. Nothing leaves the lab. It starts <b>read-only</b> and declines anything outside this manager; actions and alarm diagnosis are separate switches in Settings.</p>`
          + `<div class="foot"><button type="button" class="mcbtn mcbtn-pri mcbtn-sm" id="twEnable">Turn on</button><a href="#" id="twSettingsLink">All settings →</a></div></div>`;
      box?.classList.add('dis'); if (input) input.disabled = true; if (sugs) sugs.innerHTML = '';
      paintTitle();
      return;
    }
    if (_view.noModel) {
      body.innerHTML = `<div class="m-empty"><h3>Nothing to think with</h3><p>No chat model is loaded on any host, and Tower never loads one on its own. Load a model in <b>LLM Control</b> and this drawer wakes up.</p>`
        + `<div class="fu"><button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" onclick="switchTab('llm')">Open LLM Control</button></div></div>` + noticeHtml();
      box?.classList.add('dis'); if (input) input.disabled = true; if (sugs) sugs.innerHTML = '';
      paintTitle();
      return;
    }
    box?.classList.toggle('dis', _readOnly); if (input) input.disabled = _readOnly;
    const turns = (_state && _state.turns) || [];
    if (!turns.length) {
      const p = page;
      body.innerHTML = `<div class="m-empty"><h3>Ask about your hosts</h3><p>Tower reads live telemetry, alerts, models, energy and recent runs through the gateway.${p.tab ? ` It knows you are on <b>${TW.esc(p.tab)}</b>.` : ''}</p>`
        + `<div class="fu">${TW.suggestions(p, _view && _view.capabilities).map(sugHtml).join('')}</div></div>` + noticeHtml();
    } else {
      body.innerHTML = (_readOnly ? readOnlyHtml() : '') + turns.map(turnHtml).join('') + pendingHtml() + noticeHtml();
    }
    body.scrollTop = atBottom ? body.scrollHeight : prevTop;
    if (sugs) sugs.innerHTML = turns.length && !_readOnly ? TW.suggestions(page, _view && _view.capabilities).map(sugHtml).join('') : '';
    const busy = !!(_state && _state.status !== 'idle');
    if (input) input.placeholder = _readOnly ? 'Read only' : busy ? 'Ask another — it goes next' : 'Ask Tower…';
    const sendBtn = $('twSend');
    if (sendBtn) {
      sendBtn.classList.toggle('stop', busy);
      sendBtn.textContent = busy ? '■' : '→';
      sendBtn.title = busy ? 'Stop' : 'Send (Enter)';
      sendBtn.setAttribute('aria-label', busy ? 'Stop' : 'Send');
    }
    $('towerAside')?.classList.toggle('streaming', busy);
    for (const b of _towerBtns()) b.classList.toggle('streaming', busy);
    paintTitle();
  }

  function closeStream() {
    if (_sse) { _sse.close(); _sse = null; }
  }
  function endRun() { closeStream(); _runId = null; }
  // Opens (or re-opens) the event stream of a run; the server ends it at confirm/done/error.
  function attach(runId) {
    _runId = runId;
    let dropped = false;
    _sse = SG.open({ url: `/api/tower/runs/${encodeURIComponent(runId)}/stream`, bypassPause: true,
                     onEvent: ev => {
                       if (ev.event === 'reattach') { closeStream(); attach(runId); return; }
                       _state = TW.reduce(_state, ev); paintBody();
                       if (ev.event === 'truncated') dropped = true;
                       if (ev.event === 'action' && ev.action_id) delete _optSel[ev.action_id];
                       if (ev.event === 'answer' && ev.action_id) forgetQuestion(ev.action_id);
                       if (ev.event === 'tool' && ev.name === 'schedule' && ev.ok) loadTimers();
                       if (ev.event === 'confirm' || ev.event === 'question') { closeStream(); if (!isOpen()) markUnread(); return; }
                       if (ev.event === 'done' || ev.event === 'error') { endRun(); if (!isOpen()) markUnread(); if (dropped) reloadThread(); drainPending(); }
                     },
                     onLost: () => {
                       if (_state && _state.status === 'awaiting') { closeStream(); return; }
                       _state = TW.reduce(_state, { event: 'error', message: 'Lost the connection to Tower.' }); paintBody(); endRun();
                     } });
  }
  // Records an approve/deny decision, then re-attaches to the run it releases.
  async function decide(aid, verb) {
    _notice = null;
    let res = null;
    const a = actionById(aid);
    const init = { method: 'POST' };
    if (verb === 'approve' && a && a.card && (a.card.options || []).length) { init.headers = { 'Content-Type': 'application/json' }; init.body = JSON.stringify({ options: optionPicks(a) }); }
    try { res = await fetch(`/api/tower/actions/${encodeURIComponent(aid)}/${verb}`, init); } catch (_) { /* offline */ }
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok || !d.ok) {
      if (d.error === 'expired') {
        _notice = 'That approval expired; ask again.';
        _state = TW.reduce(_state, { event: 'action', action_id: aid, tool: null, status: 'expired', message: 'approval expired', ms: 0 });
        _state = TW.reduce(_state, { event: 'done', ok: false });
        endRun(); paintBody(); drainPending(); return;
      }
      _notice = d.error === 'not allowed' ? 'Your role or the current tier does not allow this action.'
        : d.error === 'not pending' ? 'That action was already decided.'
        : 'Tower could not record the decision; try again.';
      paintBody();
      // Decided elsewhere: the run still owns the outcome, so listen for it.
      if (d.error === 'not pending' && _runId) { closeStream(); attach(_runId); }
      return;
    }
    closeStream();
    if (verb === 'approve') _state = TW.reduce(_state, { event: 'action', action_id: aid, status: 'running' });
    _state = TW.reduce(_state, { event: 'status', state: 'thinking' }); paintBody();
    attach(d.run_id);
  }
  function otherInput(aid, i) {
    return [...($('twBody')?.querySelectorAll('[data-other-input]') || [])].find(e => e.dataset.otherInput === aid && (i == null || e.dataset.i === String(i))) || null;
  }
  // Submit (verb answer) or Dismiss (verb deny) a question card, then re-attach to the run it releases (#1028).
  async function questionDecision(aid, verb, body) {
    _notice = null;
    let res = null;
    const init = { method: 'POST' };
    if (body) { init.headers = { 'Content-Type': 'application/json' }; init.body = JSON.stringify(body); }
    try { res = await fetch(`/api/tower/actions/${encodeURIComponent(aid)}/${verb}`, init); } catch (_) { /* offline */ }
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok || !d.ok) {
      if (d.error === 'expired') {
        _notice = 'That question expired; ask again.';
        _state = TW.reduce(_state, { event: 'answer', action_id: aid, status: 'expired', message: 'no answer from the operator' });
        _state = TW.reduce(_state, { event: 'done', ok: false });
        forgetQuestion(aid); endRun(); paintBody(); drainPending(); return;
      }
      _notice = d.error === 'not pending' ? 'That question was already answered.' : 'Tower could not record the answer; try again.';
      paintBody();
      if (d.error === 'not pending' && _runId) { closeStream(); attach(_runId); }
      return;
    }
    closeStream();
    forgetQuestion(aid);
    _state = TW.reduce(_state, { event: 'status', state: 'thinking' }); paintBody();
    attach(d.run_id);
  }
  function submitQuestion(aid) {
    const a = actionById(aid);
    if (!a) return;
    const answers = questionAnswers(a);
    if (!answers.every(TW.qAnswered)) return;
    questionDecision(aid, 'answer', { answers });
  }
  // The Apply click is the approval: the server re-checks role, tier and the alert, runs the steps, audits.
  async function applyInsight(id) {
    _insNotice = null;
    _insights = _insights.map(r => r.id === id ? { ...r, status: 'applying' } : r); paintInsights();
    let res = null;
    try { res = await fetch(`/api/tower/insights/${encodeURIComponent(id)}/apply`, { method: 'POST' }); } catch (_) { /* offline */ }
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok || !d.ok) {
      _insNotice = d.error === 'not allowed' ? 'Your role or the current tier does not allow this playbook.'
        : d.error === 'stale' ? 'The alert changed or closed; that playbook no longer fits.'
        : d.error === 'not open' ? 'That insight is already being handled.'
        : (d.result && d.result.message) ? `Playbook failed: ${d.result.message}`
        : 'Tower could not apply the playbook; try again.';
    }
    await loadInsights(); paintInsights();
  }
  async function dismissInsight(id) {
    try { await fetch(`/api/tower/insights/${encodeURIComponent(id)}/dismiss`, { method: 'POST' }); } catch (_) { /* offline */ }
    _insights = _insights.filter(r => r.id !== id); paintInsights();
  }
  async function dismissAllInsights() {
    try { await fetch('/api/tower/insights/dismiss_all', { method: 'POST' }); } catch (_) { /* offline */ }
    _insNotice = null;
    _insights = _insights.filter(r => r.status === 'applying'); paintInsights();
  }
  // Re-reads the open thread from the store after a stream that dropped events (a run that ran on while parked).
  async function reloadThread() {
    if (!_thread) return;
    const id = _thread.id;
    const r = await fetch(`/api/tower/threads/${encodeURIComponent(id)}`).catch(() => null);
    const d = r && r.ok ? await r.json().catch(() => null) : null;
    if (d && d.ok && _thread && _thread.id === id) { _state = { ...TW.initial(), turns: TW.threadView(d.messages) }; paintBody({ toBottom: true }); }
  }
  // Leaves a run to finish on its own: the client stream closes, the manager keeps the run for a later re-attach (#994).
  async function parkRun() {
    const rid = _runId, awaiting = !!(_state && _state.status === 'awaiting');
    endRun();
    if (rid && !awaiting) { try { await fetch(`/api/tower/runs/${encodeURIComponent(rid)}/park`, { method: 'POST' }); } catch (_) { /* the grace cancel applies */ } }
  }
  // Drops the client stream and asks the manager to cancel any active run.
  async function abortRun() {
    const rid = _runId;
    endRun();
    if (rid) { try { await fetch(`/api/tower/runs/${encodeURIComponent(rid)}/stop`, { method: 'POST' }); } catch (_) { /* already gone */ } }
  }

  // Sends the composer text; the composer is cleared as soon as the text is taken.
  function sendFromInput() {
    const input = $('twInput');
    const t = input ? input.value : '';
    if (input) { input.value = ''; input.style.height = 'auto'; }
    send(t);
  }

  async function send(text, ctx) {
    const t = String(text || '').trim();
    if (!t) return;
    setTab('conv');
    if (_state && _state.status !== 'idle') {
      if (_pending.length >= 5) { _notice = 'Five questions are already waiting.'; paintBody(); return; }
      _pending.push(t);
      paintBody({ toBottom: true });
      return;
    }
    if (_readOnly) { _thread = null; _readOnly = false; _state = TW.initial(); }
    if (!_thread) await ensureThread();
    if (!_thread) { _notice = 'Tower could not start a thread; try again.'; if ($('twInput')) $('twInput').value = t; paintBody(); return; }
    _notice = null;
    if ((_thread.title || 'New thread') === 'New thread' && !((_state && _state.turns) || []).length) _thread.title = t.slice(0, 60);
    _state = TW.reduce(_state || TW.initial(), { event: 'user', text: t });
    paintBody({ toBottom: true });
    const page = { ...(_prefs.noCtx ? {} : pageContext()), ...(ctx ? TW.pageContext(ctx) : {}) };
    const r = await fetch(`/api/tower/threads/${encodeURIComponent(_thread.id)}/messages`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: t, page }) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || !d.ok) {
      const msg = d.error === 'no_model' ? 'No chat model is loaded right now.'
        : d.error === 'run_active' ? 'Tower is still answering; wait for it to finish.'
        : d.error === 'rate_limited' ? 'Too many questions in a minute; try again shortly.'
        : d.error === 'text required' ? 'That question was empty.'
        : 'Tower could not start; try again.';
      _state = TW.reduce(_state, { event: 'error', message: msg }); paintBody(); return;
    }
    attach(d.run_id);
  }

  function drainPending() {
    if (_state && _state.status !== 'idle') return;
    if (_reports.length) { attachReports(); return; }
    if (_pending.length) send(_pending.shift());
  }

  // Stops the active run; only a 404 also tears the client stream down.
  async function stop() {
    if (!_runId) return;
    let res = null;
    try { res = await fetch(`/api/tower/runs/${encodeURIComponent(_runId)}/stop`, { method: 'POST' }); } catch (_) { /* offline */ }
    if (res && res.status === 404) {
      endRun();
      _state = TW.reduce(_state, { event: 'error', message: 'Tower stopped.' });
      paintBody();
      return;
    }
    // A parked run only reports the denial on its stream, so listen again.
    if (res && res.ok && _state && _state.status === 'awaiting') { closeStream(); attach(_runId); return; }
    if (!res || !res.ok) { _notice = 'Could not stop; the answer will finish on its own.'; paintBody(); }
  }

  function bind() {
    const input = $('twInput'), sendBtn = $('twSend'), body = $('twBody'), sugs = $('twSugs');
    if (!input || input._twBound) return;
    input._twBound = true;
    input.addEventListener('keydown', ev => {
      if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); sendFromInput(); }
    });
    input.addEventListener('input', () => { input.style.height = 'auto'; input.style.height = Math.min(120, input.scrollHeight) + 'px'; });
    sendBtn?.addEventListener('click', () => { if (sendBtn.classList.contains('stop')) stop(); else sendFromInput(); });
    const onSug = ev => { const b = ev.target.closest('[data-sug]'); if (b) send(b.dataset.sug); };
    body?.addEventListener('input', ev => {
      const inp = ev.target.closest('[data-other-input]');
      if (!inp) return;
      const id = inp.dataset.otherInput, i = inp.dataset.i;
      _qOther[id] = { ...(_qOther[id] || {}), [i]: inp.value };
      const btn = body.querySelector(`[data-submit="${id}"]`);
      if (btn) btn.disabled = !questionAnswers(actionById(id) || { id, card: {} }).every(TW.qAnswered);
    });
    body?.addEventListener('keydown', ev => {
      const inp = ev.target.closest('[data-other-input]');
      if (inp && ev.key === 'Enter') {
        ev.preventDefault();
        const id = inp.dataset.otherInput;
        if (advanceQuestion(id)) paintBody(); else submitQuestion(id);
      }
    });
    body?.addEventListener('click', ev => {
      onSug(ev);
      if (ev.target.closest('#twEnable')) { ev.preventDefault(); enable(); }
      if (ev.target.closest('[data-tw-leave]')) { _thread = null; _readOnly = false; ensureThread().then(() => paintBody({ toBottom: true })); return; }
      if (ev.target.closest('#twSettingsLink')) { ev.preventDefault(); towerClose({ returnFocus: false }); switchTab('admin'); switchSubTab('admin', 'settings'); if (typeof adminSettingsOpenGroup === 'function') adminSettingsOpenGroup('tower'); }
      const oc = ev.target.closest('[data-opt]');
      if (oc) { const id = oc.dataset.opt; _optSel[id] = { ...(_optSel[id] || {}), [oc.dataset.name]: oc.dataset.val }; paintBody(); return; }
      const ap = ev.target.closest('[data-approve]'); if (ap) { decide(ap.dataset.approve, 'approve'); return; }
      const dn = ev.target.closest('[data-deny]'); if (dn) { decide(dn.dataset.deny, 'deny'); return; }
      const pk = ev.target.closest('[data-pick]');
      if (pk) {
        const id = pk.dataset.pick, i = pk.dataset.i, q = questionList(actionById(id) || { card: {} })[i] || {};
        _qSel[id] = { ...(_qSel[id] || {}), [i]: TW.qToggle(q, (_qSel[id] || {})[i], pk.dataset.val) };
        if (pk.dataset.val !== OTHER && !q.multi) advanceQuestion(id);
        paintBody(); if (pk.dataset.val === OTHER) otherInput(id, i)?.focus(); return;
      }
      const qt = ev.target.closest('[data-qtab]'); if (qt) { _qTab[qt.dataset.qtab] = Number(qt.dataset.i); paintBody(); return; }
      const sb = ev.target.closest('[data-submit]'); if (sb) { submitQuestion(sb.dataset.submit); return; }
      const dm = ev.target.closest('[data-dismiss]'); if (dm) { questionDecision(dm.dataset.dismiss, 'deny'); return; }
      const qx = ev.target.closest('[data-qx]');
      if (qx) { _pending.splice(Number(qx.dataset.qx), 1); paintBody(); return; }
      const tick = ev.target.closest('.tick[data-tk]');
      if (tick) {
        const open = !_openTicks.has(tick.dataset.tk);
        if (open) _openTicks.add(tick.dataset.tk); else _openTicks.delete(tick.dataset.tk);
        tick.classList.toggle('open', open);
        tick.setAttribute('aria-expanded', String(open));
      }
    });
    sugs?.addEventListener('click', onSug);
    $('twTitle')?.addEventListener('click', () => {
      const pill = $('twTitle');
      if (!pill || !_thread) return;
      editInline(pill, _thread.title || 'New thread', v => renameThread(_thread.id, v), () => paintTitle());
    });
    $('twTabs')?.addEventListener('click', ev => {
      if (ev.target.closest('#twTabConv')) setTab('conv');
      else if (ev.target.closest('#twTabIns')) setTab('ins');
    });
    $('twTimers')?.addEventListener('click', ev => {
      const b = ev.target.closest('[data-tmr-cancel]');
      if (b) cancelTimer(b.dataset.tmrCancel);
    });
    $('twInsNote')?.addEventListener('click', ev => {
      const b = ev.target.closest('[data-ins-view]');
      if (b) { flashInsight(b.dataset.insView); setTab('ins'); }
    });
    $('twInsView')?.addEventListener('click', ev => {
      const ia = ev.target.closest('[data-ins-apply]'); if (ia) { applyInsight(ia.dataset.insApply); return; }
      const idm = ev.target.closest('[data-ins-dismiss]'); if (idm) { dismissInsight(idm.dataset.insDismiss); return; }
      const ic = ev.target.closest('[data-ins-chat]'); if (ic) { troubleshootInsight(ic.dataset.insChat); return; }
      const io = ev.target.closest('[data-ins-open]');
      if (io) {
        if (!_prefs.pinned) towerClose({ returnFocus: false });
        if (typeof focusAlarmAlert === 'function') focusAlarmAlert(io.dataset.insOpen);
        else if (typeof switchTab === 'function') switchTab('events');
        return;
      }
      const idt = ev.target.closest('[data-ins-det]');
      if (idt) { const id = idt.dataset.insDet; if (_openIns.has(id)) _openIns.delete(id); else _openIns.add(id); paintInsights(); return; }
      if (ev.target.closest('#twInsDismissAll')) { dismissAllInsights(); return; }
    });
    $('twNew')?.addEventListener('click', () => { setTab('conv'); newThread().then(paintBody); });
    $('twPin')?.addEventListener('click', () => { _prefs.pinned = !_prefs.pinned; savePrefs(); applyDock(); });
    $('twCtxChip')?.addEventListener('click', () => { _prefs.noCtx = !_prefs.noCtx; savePrefs(); paintHeader(); });
    $('twHist')?.addEventListener('click', () => { setTab('conv'); showHistory(); });
    bindGrip($('twGrip'));
  }

  function bindGrip(grip) {
    grip?.addEventListener('pointerdown', ev => {
      ev.preventDefault();
      try { grip.setPointerCapture(ev.pointerId); } catch (_) { /* no capture */ }
      document.body.style.userSelect = 'none';
      const move = e => { _prefs.width = drawerWidth(window.innerWidth - e.clientX); applyDock(); };
      const up = () => {
        document.body.style.userSelect = '';
        try { grip.releasePointerCapture(ev.pointerId); } catch (_) { /* already released */ }
        savePrefs();
        document.removeEventListener('pointermove', move);
        document.removeEventListener('pointerup', up);
        document.removeEventListener('pointercancel', up);
      };
      document.addEventListener('pointermove', move);
      document.addEventListener('pointerup', up);
      document.addEventListener('pointercancel', up);
    });
  }

  function historyRow(t) {
    return `<div class="hrow" data-row="${TW.esc(t.id)}"><button type="button" class="sug" data-thread="${TW.esc(t.id)}">${TW.esc(t.title)}</button>`
      + (t.time ? `<span class="ht">${TW.esc(t.time)}</span>` : '')
      + `<button type="button" class="rn" data-rn="${TW.esc(t.id)}" title="Rename conversation" aria-label="Rename ${TW.esc(t.title)}">✎</button>`
      + `<button type="button" class="ib del" data-del="${TW.esc(t.id)}" title="Delete conversation" aria-label="Delete ${TW.esc(t.title)}">✕</button></div>`;
  }
  // PATCHes a new title; null on failure (the notice explains).
  async function renameThread(id, title) {
    const t = String(title || '').trim().slice(0, 60);
    if (!t) return null;
    const r = await fetch(`/api/tower/threads/${encodeURIComponent(id)}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title: t }) }).catch(() => null);
    const d = r && r.ok ? await r.json().catch(() => ({})) : {};
    if (!d.ok) { _notice = 'Could not rename that conversation.'; return null; }
    const nt = (d.thread && d.thread.title) || t;
    if (_thread && _thread.id === id) { _thread.title = nt; paintTitle(); }
    return nt;
  }
  // Swaps `label` for an input; Enter saves through onSave(title), Esc or blur restores the label;
  // onDone (when given) repaints the label instead of setting its text.
  function editInline(label, current, onSave, onDone) {
    const input = document.createElement('input');
    input.type = 'text'; input.className = 'rn-in'; input.value = current; input.maxLength = 60; input.setAttribute('aria-label', 'Conversation title');
    label.replaceWith(input);
    let done = false;
    const finish = async save => {
      if (done) return; done = true;
      const v = input.value.trim();
      let nt = null;
      if (save && v && v !== current) nt = await onSave(v);
      input.replaceWith(label);
      if (onDone) onDone(nt); else if (nt) label.textContent = nt;
    };
    input.addEventListener('keydown', ev => { if (ev.key === 'Enter') { ev.preventDefault(); finish(true); } else if (ev.key === 'Escape') { ev.preventDefault(); finish(false); } });
    input.addEventListener('blur', () => finish(false));
    input.focus(); input.select();
  }
  // The active conversation's title pill in the tab row; hidden until the thread has a turn and while History is open (#987).
  function paintTitle() {
    const el = $('twTitle'); if (!el || el.parentElement !== $('twTabs')) return;
    const show = !!(_thread && !_readOnly && _view && !_view.off && !_view.noModel && _tab === 'conv' && !_histOpen && _state && _state.turns.length);
    el.hidden = !show;
    if (!show) return;
    const title = _thread.title || 'New thread';
    el.innerHTML = `<span class="tt">${TW.esc(title)}</span><span class="pen" aria-hidden="true">✎</span>`;
    el.setAttribute('aria-label', `Rename conversation: ${title}`);
  }
  // Day headers (Today, Yesterday, date) over newest-first rows (#987).
  function historyHtml(threads, discord) {
    return TW.historyGroups(threads, undefined, discord).map(g => `<div class="hgrp"><div class="hday">${TW.esc(g.label)}</div>${g.rows.map(historyRow).join('')}</div>`).join('');
  }
  // Deleting the current thread forgets it locally; the next question starts a new one.
  async function deleteThread(id) {
    const r = await fetch(`/api/tower/threads/${encodeURIComponent(id)}`, { method: 'DELETE' }).catch(() => null);
    if (!r || (!r.ok && r.status !== 404)) { _notice = 'Could not delete that conversation.'; return false; }
    if (_thread && _thread.id === id) { await abortRun(); _thread = null; _state = TW.initial(); _openTicks = new Set(); _pending = []; }
    if (_prefs.thread === id) { _prefs.thread = null; savePrefs(); }
    return true;
  }
  async function showHistory() {
    const r = await fetch('/api/tower/threads'); const d = r.ok ? await r.json() : { threads: [] };
    const body = $('twBody'); if (!body) return;
    const threads = d.threads || [], discord = d.discord || [];
    body.innerHTML = `<div class="ins-h"><h3>History</h3><span class="cnt">${threads.length + discord.length}</span><button type="button" class="lnk" id="twHistBack">Back</button></div>`
      + (threads.length || discord.length ? `<div class="hist">${historyHtml(threads, discord)}</div>` : '<p class="hist-empty">No past conversations.</p>')
      + noticeHtml();
    _histOpen = true; paintTitle();
    body.onclick = async ev => {
      const rn = ev.target.closest('[data-rn]');
      if (rn) {
        const row = rn.closest('.hrow'), label = row && row.querySelector('[data-thread]');
        if (label) editInline(label, label.textContent, v => renameThread(rn.dataset.rn, v));
        return;
      }
      const b = ev.target.closest('[data-thread]');
      if (b) {
        await parkRun();
        _notice = null; _openTicks = new Set(); _pending = [];
        _prefs.thread = b.dataset.thread; _thread = null; savePrefs();
        await ensureThread(); paintBody();
      }
      const del = ev.target.closest('[data-del]');
      if (del) {
        if (!del.classList.contains('arm')) {
          body.querySelectorAll('.del.arm').forEach(x => { x.classList.remove('arm'); x.textContent = '✕'; });
          del.classList.add('arm'); del.textContent = 'Delete'; return;
        }
        const ok = await deleteThread(del.dataset.del);
        if (ok) {
          const row = del.closest('.hrow'), grp = row?.closest('.hgrp');
          row?.remove();
          if (grp && !grp.querySelector('.hrow')) grp.remove();
          const cnt = body.querySelector('.cnt'); if (cnt) cnt.textContent = String(body.querySelectorAll('.hrow').length);
        }
        else showHistory();
      }
      if (ev.target.closest('#twHistBack')) paintBody();
    };
  }

  async function enable() {
    const r = await fetch('/api/admin/settings', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ changes: { 'manager.tower.enabled': true } }) });
    if (r.ok) { _thread = null; await towerRefreshState(); }
    else if (typeof showToast === 'function') showToast('Tower', 'Could not turn Tower on — check Admin › Settings.', 'warning');
  }

  function init() {
    loadPrefs(); bind(); applyDock();
    towerRefreshState().then(() => { if (_prefs.open && _api && _api.enabled) towerOpen(); });
    setInterval(towerRefreshState, 30000);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();

  window.towerToggle = towerToggle;
  window.towerOpen = towerOpen;
  window.towerAsk = (text, ctx) => { towerOpen(); return send(text, ctx); };
  window.towerOpenThread = openThread;
  window.towerClose = towerClose;
  window.towerRefreshState = towerRefreshState;
  window.towerLoadTimers = loadTimers;
})();
