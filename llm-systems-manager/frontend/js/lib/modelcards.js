// Shared model-card rendering (#765): card/list/compact views, status pills,
// overflow menus, per-surface filter/collapse/busy state. Dual-mode lib.
(function () {
  const VIEWS = ['card', 'list', 'compact'];

  const esc = s => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');

  function validView(v) { return VIEWS.includes(v) ? v : 'compact'; }

  function viewOf(layoutObj, surface) {
    const mv = layoutObj && layoutObj.modelView;
    return validView(mv && mv[surface]);
  }

  // Short human age for a benchmark timestamp; null when unparsable.
  function age(ts, nowMs) {
    if (!ts) return null;
    const t = Date.parse(ts);
    if (isNaN(t)) return null;
    const s = Math.max(0, ((nowMs != null ? nowMs : Date.now()) - t) / 1000);
    if (s < 90)        return 'just now';
    if (s < 5400)      return Math.round(s / 60) + 'm ago';
    if (s < 129600)    return Math.round(s / 3600) + 'h ago';
    if (s < 5184000)   return Math.round(s / 86400) + 'd ago';
    return Math.round(s / 2592000) + 'mo ago';
  }

  function pill(p) {
    const st = validState(p && p.state);
    return `<span class="mc-pill p-${st}">${esc((p && p.label) || '')}</span>`;
  }
  function validState(s) {
    return ['active', 'idle', 'sleeping', 'unloaded', 'busy'].includes(s) ? s : 'unloaded';
  }
  function dot(state) {
    const st = validState(state);
    return `<span class="mc-dot${st === 'unloaded' ? '' : ' d-' + st}"></span>`;
  }

  function specsHtml(specs) {
    if (!specs || !specs.length) return '';
    return '<dl class="mc-specs">' + specs.map(s =>
      `<div class="mc-spec"><dt>${esc(s.k)}</dt><dd>${s.em ? '<em>' + esc(s.v) + '</em>' : esc(s.v)}</dd></div>`
    ).join('') + '</dl>';
  }

  // Wh/1k suffix for the bench tooltip when the stored extra_json carries it.
  function _whSuffix(extraJson) {
    let e = extraJson;
    if (typeof e === 'string') { try { e = JSON.parse(e); } catch (_) { e = null; } }
    if (!e || e.wh_per_ktok == null) return '';
    const v = Number(e.wh_per_ktok);
    return Number.isFinite(v) ? ` · ${v.toFixed(2)} Wh/1k` : '';
  }

  // #887: tuned / tuned · stale chip; the stale form is a button that re-verifies.
  function tuneTag(tune, d) {
    if (!tune) return '';
    const act = tune.act && d && d.actAttr ? ` ${d.actAttr}="${esc(tune.act)}" data-id="${esc(d.id)}" role="button" tabindex="0"` : '';
    return `<span class="mc-tune${tune.stale ? ' stale' : ''}" title="${esc(tune.title || '')}"${act}>${esc(tune.label)}</span>`;
  }

  function cellsHtml(stats) {
    return (stats || []).map(s =>
      `<div class="mc-stat"><div class="l">${esc(s.l)}</div><div class="v"><b>${esc(s.v)}</b>${s.unit ? ' ' + esc(s.unit) : ''}</div></div>`
    ).join('');
  }

  // Offline vs live benchmark sections; each ends with a "Last run" cell.
  function benchHtml(d) {
    const withAge = (stats, age) => (stats && stats.length && age) ? [...stats, { l: 'Last run', v: age }] : stats;
    const off = cellsHtml(withAge(d && d.stats, d && d.benchAge));
    const live = cellsHtml(withAge(d && d.live && d.live.stats, d && d.live && d.live.age));
    if (!off && !live) return '';
    const none = '<div class="mc-bnone">no run yet</div>';
    return `<div class="mc-bench">
      <div class="mc-bsect mc-bsect-off"${_clickAttrs(d, d && d.benchClick, off)}><div class="mc-bhdr">Offline bench</div>${off ? `<div class="mc-cells">${off}</div>` : none}</div>
      <div class="mc-bsect mc-bsect-live"${_clickAttrs(d, d && d.liveClick, live)}><div class="mc-bhdr">Live bench</div>${live ? `<div class="mc-cells">${live}</div>` : none}</div>
    </div>`;
  }

  // Badges (re-bench / tuned) share the profile row; stats live in benchHtml.
  function badgesHtml(fresh, d) {
    const f = (fresh && fresh.stale)
      ? `<span class="mc-stale" title="${esc(fresh.staleTitle || 'Config changed since this benchmark — run a fresh one from the ⋯ menu')}">re-bench</span>`
      : '';
    const tune = tuneTag(d && d.tune, d);
    return (f || tune) ? `<div class="mc-badges">${f}${tune}</div>` : '';
  }

  function _clickAttrs(d, act, hasCells) {
    if (!d || !act || !hasCells) return '';
    return ` ${d.actAttr}="${esc(act)}" data-id="${esc(d.id)}" role="button" tabindex="0"`;
  }

  function _menuItems(items, d) {
    return (items || []).map(it => it === '-' ? '<hr>' :
      `<button ${d.actAttr}="${esc(it.act)}" data-id="${esc(d.id)}" class="${it.danger ? 'danger' : ''}">${it.icon ? `<span class="mi">${esc(it.icon)}</span>` : ''}${esc(it.label)}</button>`
    ).join('');
  }

  function menuHtml(d, items) {
    const rows = _menuItems(items, d);
    if (!rows) return '';
    return `<div class="mc-menuwrap"><button type="button" class="mcbtn mcbtn-ghost mcbtn-icon mc-menubtn" aria-label="More actions" aria-haspopup="true">⋯</button><div class="mc-menu">${rows}</div></div>`;
  }

  function btnHtml(d, b, cls) {
    const label = (b.icon ? esc(b.icon) + ' ' : '') + esc(b.label);
    return `<button class="mcbtn ${cls}" ${d.actAttr}="${esc(b.act)}" data-id="${esc(d.id)}"${d.transition ? ' disabled' : ''}>${label}</button>`;
  }

  function actionsHtml(d) {
    if (!d.primary && !(d.buttons || []).length && !(d.menu || []).length) return '';
    const parts = [];
    if (d.primary) parts.push(btnHtml(d, d.primary, 'mcbtn-pri'));
    (d.buttons || []).forEach(b => parts.push(btnHtml(d, b, 'mcbtn-ghost')));
    parts.push('<span class="mc-gap"></span>');
    parts.push(menuHtml(d, d.menu));
    return `<div class="mc-actions">${parts.join('')}</div>`;
  }

  function nameHtml(d) {
    const rename = d.renameAct
      ? ` title="Click to edit alias (blank = use Model ID)" ${d.actAttr}="${esc(d.renameAct)}" data-id="${esc(d.id)}"`
      : '';
    return `<div class="mc-title"><div class="mc-name"${rename}>${esc(d.name)}</div>${d.repo ? `<div class="mc-repo" title="${esc(d.repo)}">${esc(d.repo)}</div>` : ''}</div>`;
  }

  function card(d) {
    return `<div class="mc-card${d.transition ? ' mc-transition' : ''}" data-id="${esc(d.id)}">
      <div class="mc-head">${nameHtml(d)}${pill(d.pill)}</div>
      ${specsHtml(d.specs)}
      ${teleHtml(d)}
      ${d.perfHtml || ''}
      ${actionsHtml({ ...d, menu: _menuWithRename(d, d.menu) })}
    </div>`;
  }

  // #887: profile gets its own bounded zone so a long name can't push the
  // badge/stat zones onto another line; missing zones just leave the space.
  function teleHtml(d) {
    const prof = d.profileHtml || '';
    const badges = badgesHtml(d.fresh, d);
    const bench = benchHtml(d);
    if (!prof && !badges && !bench) return '';
    const profZone = prof
      ? `<div class="mc-tele-prof"${d.profileText ? ` title="${esc(d.profileText)}"` : ''}>${prof}</div>`
      : '';
    const tele = (profZone || badges) ? `<div class="mc-tele">${profZone}${badges}</div>` : '';
    return tele + bench;
  }

  // The ⋯ menu items plus "Rename" when the surface supports renaming.
  function _menuWithRename(d, items) {
    const base = items || [];
    return d.renameAct ? [...base, ...(base.length ? ['-'] : []), { act: 'rename-name', icon: '✎', label: 'Rename' }] : base;
  }

  // Compact card: model ID line under a differing name; "Rename" in the ⋯ menu.
  function compact(d) {
    const idLine = d.repo && d.repo !== d.name ? `<div class="mc-repo" title="${esc(d.repo)}">${esc(d.repo)}</div>` : '';
    const menu = _menuWithRename(d, d.menu);
    return `<div class="mc-card${d.open ? ' open' : ''}${d.transition ? ' mc-transition' : ''}" data-id="${esc(d.id)}">
      <div class="mc-ctop" data-mctoggle="${esc(d.id)}" role="button" tabindex="0" aria-expanded="${d.open ? 'true' : 'false'}">
        <span class="mc-chev">▶</span>
        <div class="mc-title"><div class="mc-name">${esc(d.name)}</div>${idLine}${d.csub ? `<div class="mc-csub">${d.csub}</div>` : ''}</div>
        ${pill(d.pill)}
      </div>
      <div class="mc-drawer">
        ${specsHtml(d.specs)}
        ${teleHtml(d)}
        ${d.perfHtml || ''}
        ${actionsHtml({ ...d, menu })}
      </div>
    </div>`;
  }

  // The name element of the card or list row holding `el`, for starting an inline rename from a menu.
  function nameElOf(el) {
    const c = el && el.closest('.mc-card, .mc-row');
    return c ? c.querySelector('.mc-name, .mc-rowname .n') : null;
  }

  // Bench column labels, as the list header shows them.
  const BENCH_LABELS = { offline: 'Offline bench (t/s)', live: 'Live bench (t/s)' };

  function row(d) {
    const cfg = (d.specs || []).map(s => `${esc(String(s.k).toLowerCase())} ${esc(s.v)}`).join('<i>·</i>');
    const rstat = (stats, n) => (stats || []).slice(0, n).map(s =>
      `<span class="mc-rstat"><span class="rl">${esc(s.l)}</span><b>${esc(s.v)}</b></span>`).join('');
    const met = rstat(d.stats, 3);
    const live = rstat(d.live && d.live.stats, 2);
    const offTitle = (d.benchTitle || 'Offline benchmark results — not live throughput') + _whSuffix(d.extraJson);
    const liveTitle = (d.live && d.live.title) || '';
    const menuItems = _menuWithRename(d, [
      ...(d.buttons || []).map(b => ({ act: b.act, label: b.label, icon: b.icon })),
      ...((d.buttons || []).length && (d.menu || []).filter(i => i !== '-').length ? ['-'] : []),
      ...(d.menu || []),
    ]);
    // Collapse doubled separators when buttons is empty but menu leads with one.
    return `<div class="mc-row${d.transition ? ' mc-transition' : ''}" data-id="${esc(d.id)}">
      ${dot(d.pill && d.pill.state)}
      <div class="mc-rowname"><div class="n">${esc(d.name)}</div>${d.repo ? `<div class="r">${esc(d.repo)}</div>` : ''}</div>
      <div class="mc-rowcfg"${d.cfgClick ? ` ${d.actAttr}="${esc(d.cfgClick)}" data-id="${esc(d.id)}" role="button" tabindex="0" title="Edit configuration"` : ''}>${cfg}</div>
      <div class="mc-rowmet"${met ? ` title="${esc(offTitle)}"` : ''}${_clickAttrs(d, d.benchClick, met)}>${met || '<span class="mc-bnone">—</span>'}</div>
      <div class="mc-rowlive"${live ? ` title="${esc(liveTitle)}"` : ''}${_clickAttrs(d, d.liveClick, live)}>${live || '<span class="mc-bnone">—</span>'}</div>
      <div class="mc-rowprof">${d.profileHtml || ''}${d.fresh && d.fresh.stale ? ` <span class="mc-stale" title="${esc(d.fresh.staleTitle || 'Config changed since this benchmark')}">re-bench</span>` : ''}${tuneTag(d.tune, d)}</div>
      <div class="mc-rowact">${d.primary ? btnHtml(d, d.primary, 'mcbtn-pri') : ''}${menuHtml(d, menuItems)}</div>
    </div>`;
  }

  function rowHeader(metLabel, profLabel, metTitle, liveLabel, liveTitle) {
    return `<div class="mc-row mc-row-hdr"><span></span><span>Model</span><span>Configuration</span><div class="mc-rowmet mc-methdr"${metTitle ? ` title="${esc(metTitle)}"` : ''}><span>${esc(metLabel || '')}</span></div><div class="mc-rowlive mc-methdr"${liveTitle ? ` title="${esc(liveTitle)}"` : ''}><span>${esc(liveLabel || '')}</span></div><span class="mc-profhdr">${esc(profLabel || '')}</span><span></span></div>`;
  }

  function groupRow(name, count, collapsed) {
    return `<div class="mc-row mc-grouprow" data-mcgroup="${esc(name)}" role="button"><span></span><span class="g">${collapsed ? '▸' : '▾'} ${esc(name)} — ${count}</span></div>`;
  }

  function groupHeader(name, count, collapsed) {
    return `<div class="model-group-header mc-grouphead" data-mcgroup="${esc(name)}" role="button" style="grid-column:1/-1;cursor:pointer;">
      <span>${collapsed ? '▸' : '▾'} ${esc(name)}</span>
      <span class="rule"></span>
      <span class="count">${count}</span>
    </div>`;
  }

  // ---- per-surface UI state (browser-session only) ----
  const _filter = {};      // surface -> lowercased filter text
  const _collapsed = {};   // surface -> Set(group name)
  const _open = {};        // surface -> Set(model id) for compact drawers
  const _busy = {};        // surface -> { id: 'Loading…' }

  function filterOf(surface) { return _filter[surface] || ''; }
  function filterMatch(surface, ...hay) {
    const q = filterOf(surface);
    if (!q) return true;
    return hay.some(h => String(h || '').toLowerCase().includes(q));
  }
  function isCollapsed(surface, name) { return !!(_collapsed[surface] && _collapsed[surface].has(name)); }
  function toggleGroup(surface, name) {
    const set = _collapsed[surface] = _collapsed[surface] || new Set();
    if (set.has(name)) set.delete(name); else set.add(name);
  }
  function isOpen(surface, id) { return !!(_open[surface] && _open[surface].has(id)); }
  function toggleOpen(surface, id) {
    const set = _open[surface] = _open[surface] || new Set();
    if (set.has(id)) set.delete(id); else set.add(id);
  }
  function setBusy(surface, id, label) { (_busy[surface] = _busy[surface] || {})[id] = label; }
  function clearBusy(surface, id) { if (_busy[surface]) delete _busy[surface][id]; }
  function busyOf(surface, id) { return (_busy[surface] || {})[id] || null; }

  // ---- browser wiring (no-ops under test) ----
  const _renderers = {};

  function setView(surface, v) {
    v = validView(v);
    if (typeof layout === 'object' && layout) {
      layout.modelView = layout.modelView || {};
      layout.modelView[surface] = v;
      try { saveLayout(); } catch (_) {}
    }
    syncSeg(surface);
    if (_renderers[surface]) _renderers[surface]();
  }

  function syncSeg(surface) {
    const seg = typeof document !== 'undefined' && document.getElementById(_segIds[surface] || '');
    if (!seg) return;
    const v = viewOf(typeof layout === 'object' ? layout : null, surface);
    seg.querySelectorAll('button[data-view]').forEach(b => b.classList.toggle('on', b.dataset.view === v));
  }

  const _segIds = {};

  function initToolbar(surface, opts) {
    _renderers[surface] = opts.render;
    if (opts.segId) {
      _segIds[surface] = opts.segId;
      const seg = document.getElementById(opts.segId);
      if (seg && !seg._mcWired) {
        seg._mcWired = true;
        seg.addEventListener('click', ev => {
          const b = ev.target.closest('button[data-view]');
          if (b) setView(surface, b.dataset.view);
        });
      }
      syncSeg(surface);
    }
    if (opts.filterId) {
      const box = document.getElementById(opts.filterId);
      const input = box && box.querySelector('input');
      if (box && input && !box._mcWired) {
        box._mcWired = true;
        input.addEventListener('input', () => {
          _filter[surface] = input.value.trim().toLowerCase();
          box.classList.toggle('has-text', !!_filter[surface]);
          if (_renderers[surface]) _renderers[surface]();
        });
        const clear = box.querySelector('.mc-filter-clear');
        if (clear) clear.addEventListener('click', () => {
          input.value = '';
          input.dispatchEvent(new Event('input'));
          input.focus();
        });
      }
    }
  }

  // Container-level wiring shared by every surface: overflow menus, compact
  // drawers, group collapse. Renderers pass their own re-render fn.
  function bindContainer(container, surface, render) {
    if (!container || container._mcBound) return;
    container._mcBound = true;
    container.addEventListener('click', ev => {
      const mb = ev.target.closest('.mc-menubtn');
      if (mb) {
        const menu = mb.parentElement.querySelector('.mc-menu');
        const wasOpen = menu.classList.contains('open');
        closeMenus();
        if (!wasOpen) { menu.classList.add('open'); _positionMenu(mb, menu); }
        ev.stopPropagation();
        return;
      }
      if (ev.target.closest('.mc-menu')) closeMenus();
      const grp = ev.target.closest('[data-mcgroup]');
      if (grp) { toggleGroup(surface, grp.dataset.mcgroup); render(); return; }
      const tog = ev.target.closest('[data-mctoggle]');
      if (tog && !ev.target.closest('button') && !ev.target.closest('select')) {
        toggleOpen(surface, tog.dataset.mctoggle); render(); return;
      }
    });
    container.addEventListener('keydown', ev => {
      if (ev.key !== 'Enter' && ev.key !== ' ') return;
      if (ev.target.closest('input, textarea, select')) return;
      const tog = ev.target.closest('[data-mctoggle]');
      if (tog) { ev.preventDefault(); toggleOpen(surface, tog.dataset.mctoggle); render(); return; }
      const rb = ev.target.closest('.mc-rowcfg[role="button"], .mc-prof-edit[role="button"], .mc-stats[role="button"], .mc-rowmet[role="button"]');
      if (rb) { ev.preventDefault(); rb.click(); }
    });
  }

  function closeMenus() {
    if (typeof document === 'undefined') return;
    document.querySelectorAll('.mc-menu.open').forEach(m => {
      m.classList.remove('open');
      m.style.position = ''; m.style.top = ''; m.style.right = ''; m.style.left = '';
    });
  }

  // Fixed positioning: escapes the list wrap's overflow clipping; opens upward
  // when there is not enough room below the button.
  function _positionMenu(btn, menu) {
    const r = btn.getBoundingClientRect();
    menu.style.position = 'fixed';
    menu.style.right = 'auto';
    const mw = menu.offsetWidth;
    menu.style.left = Math.max(8, Math.min(r.right - mw, window.innerWidth - mw - 8)) + 'px';
    const mh = menu.offsetHeight;
    const below = window.innerHeight - r.bottom;
    menu.style.top = (below < mh + 12 && r.top > mh + 12 ? r.top - mh - 6 : r.bottom + 6) + 'px';
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('click', ev => {
      if (!ev.target.closest('.mc-menuwrap') && !ev.target.closest('.mc-menu')) closeMenus();
    });
    document.addEventListener('keydown', ev => { if (ev.key === 'Escape') closeMenus(); });
    // Close on scrolls that move an open menu's anchor: the page itself, or a
    // container holding the menu. Inner auto-scrollers (log boxes streaming
    // output) must not slam menus shut.
    document.addEventListener('scroll', ev => {
      const t = ev.target;
      if (t === document || (t.querySelector && t.querySelector('.mc-menu.open'))) closeMenus();
    }, true);
    window.addEventListener('resize', closeMenus);
  }

  const _MC_API = {
    VIEWS, esc, validView, viewOf, age, pill, dot, specsHtml, benchHtml, badgesHtml, tuneTag,
    card, compact, nameElOf, row, rowHeader, BENCH_LABELS, groupRow, groupHeader, actionsHtml, menuHtml,
    filterOf, filterMatch, isCollapsed, toggleGroup, isOpen, toggleOpen,
    setBusy, clearBusy, busyOf, setView, syncSeg, initToolbar, bindContainer, closeMenus,
  };
  if (typeof window !== 'undefined') window.MC = _MC_API;
  if (typeof module !== 'undefined' && module.exports) module.exports = _MC_API;
})();
