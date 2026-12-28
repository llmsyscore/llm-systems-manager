// Autotune module (#880): objective + seven dimensions, staged search, recommendation.
// Classic script; exposes window.AT. Streams /api/llm/autotune/stream via SG.
(function () {
  const $ = id => document.getElementById(id);
  const esc = s => (window.TC && TC.esc ? TC.esc(String(s ?? '')) : String(s ?? ''));
  const OBJ_HINT = {
    fit: '<b>Fit</b> finds the largest context that leaves the target VRAM free; other dimensions run only if enabled.',
    speed: '<b>Speed</b> spends VRAM on single-request throughput: f16 KV where it fits, one slot, the fastest threads and speculative setup.',
    balanced: '<b>Balanced</b> keeps at least the minimum context per slot and takes any change that is speed-neutral or better.',
    serve: '<b>Serve</b> maximises aggregate tokens/s across parallel slots, accepting lower per-request speed.',
    quiet: '<b>Quiet</b> keeps the host under a watt cap: every candidate is metered and the fastest one under the cap wins. Threads, slots and MoE offload are tuned; KV, speculative and sampling stay off.',
  };
  // Target host (#916): the Tools picker's provider + agent; llama default keeps URLs unchanged.
  const tq = p => (typeof toolsUrl === 'function' ? toolsUrl(p) : p);
  const prov = () => (typeof toolsTarget === 'function' ? toolsTarget().provider : 'llama');
  const tagent = () => (typeof toolsTarget === 'function' ? toolsTarget().agent : null);
  const isLms = () => prov() === 'lms';
  const isVllm = () => prov() === 'vllm';
  const hosted = () => isLms() || isVllm();   // providers whose model list and server come from the autotune preflight
  const LLAMA_MAPS = {
    name: { context: 'Context size', kv: 'KV cache type', moe: 'MoE CPU offload', threads: 'CPU threads',
            spec: 'Speculative decoding', slots: 'Parallel slots', sampling: 'Sampling defaults', verify: 'Verify' },
    flag: { context: '-c', kv: '-ctk -ctv', moe: '--n-cpu-moe', threads: '-t -tb', spec: '--spec-type',
            slots: '-np', sampling: 'sidecar', verify: '' },
    short: { context: 'Context', kv: 'KV cache', moe: 'MoE offload', threads: 'Threads', spec: 'Speculative',
             slots: 'Slots', sampling: 'Sampling', verify: 'Verify' },
    order: ['context', 'kv', 'moe', 'threads', 'spec', 'slots', 'sampling', 'verify'],
    measured: ['threads', 'spec', 'slots'],
    est: { context: 360, kv: 180, moe: 420, threads: 60, spec: 120, slots: 60, sampling: 5, verify: 120 },
  };
  // LM Studio tunes the load options its API accepts; every stage after Context is measured.
  const LMS_MAPS = {
    name: { context: 'Context length', flash: 'Flash attention', batch: 'Batch size', kvgpu: 'KV cache on GPU',
            spec: 'Speculative decoding', slots: 'Parallel slots', verify: 'Verify' },
    flag: { context: 'context_length', flash: 'flash_attention', batch: 'eval_batch_size', kvgpu: 'offload_kv_cache_to_gpu',
            spec: 'speculative_draft_*', slots: 'parallel', verify: '' },
    short: { context: 'Context', flash: 'Flash attn', batch: 'Batch', kvgpu: 'KV on GPU', spec: 'Speculative',
             slots: 'Slots', verify: 'Verify' },
    order: ['context', 'flash', 'batch', 'kvgpu', 'spec', 'slots', 'verify'],
    measured: ['flash', 'batch', 'kvgpu', 'spec', 'slots'],
    est: { context: 150, flash: 60, batch: 60, kvgpu: 60, spec: 120, slots: 60, verify: 120 },
  };
  // vLLM tunes serve flags; every stage after Context is measured; Context is one restart that reads KV capacity.
  const VLLM_MAPS = {
    name: { context: 'Context length', seqs: 'Max sequences', kvdtype: 'KV cache dtype', spec: 'Speculative decoding', prefix: 'Prefix caching', verify: 'Verify' },
    flag: { context: '--max-model-len', seqs: '--max-num-seqs', kvdtype: '--kv-cache-dtype', spec: '--speculative-config', prefix: '--enable-prefix-caching', verify: '' },
    short: { context: 'Context', seqs: 'Sequences', kvdtype: 'KV dtype', spec: 'Speculative', prefix: 'Prefix', verify: 'Verify' },
    order: ['context', 'seqs', 'kvdtype', 'spec', 'prefix', 'verify'],
    measured: ['seqs', 'kvdtype', 'spec', 'prefix'],
    est: { context: 120, seqs: 90, kvdtype: 90, spec: 90, prefix: 90, verify: 150 },
  };
  let STAGE_NAME = LLAMA_MAPS.name, STAGE_FLAG = LLAMA_MAPS.flag, STAGE_SHORT = LLAMA_MAPS.short;
  let ORDER = LLAMA_MAPS.order, MEASURED = LLAMA_MAPS.measured, EST = LLAMA_MAPS.est;
  let _provUi = '';
  const SKIP_TEXT = { off: 'off', runtime: 'no bench runtime', budget: 'out of budget', fits: 'already fits', not_moe: 'dense model',
                      manager: 'from metadata', kv_unified: 'kv-unified', no_candidates: 'nothing to try', not_served: 'not the served model' };
  const LMS_OBJ_HINT = {
    fit: '<b>Fit</b> finds the largest context length that still leaves the target memory free; other dimensions run only if enabled.',
    speed: '<b>Speed</b> spends memory on single-request throughput: one slot, the fastest batch size and speculative setup.',
    balanced: '<b>Balanced</b> keeps at least the minimum context per slot and takes any change that is speed-neutral or better.',
    serve: '<b>Serve</b> maximises aggregate tokens/s across parallel slots, accepting lower per-request speed.',
  };
  const VLLM_OBJ_HINT = {
    fit: '<b>Fit</b> reads the KV cache capacity from one restart and sets the largest context length it holds at the chosen concurrency; other dimensions run only if enabled.',
    speed: '<b>Speed</b> tunes for single-request throughput: one sequence, the faster KV cache dtype and speculative setup.',
    balanced: '<b>Balanced</b> keeps per-request decode within 70 % of a single sequence and takes any change that is speed-neutral or better.',
    serve: '<b>Serve</b> maximises aggregate tokens/s across sequences, accepting lower per-request speed.',
  };
  // Per-provider UI: stage maps, hints and the labels that differ between the three engines.
  const PROV_UI = {
    llama: { maps: LLAMA_MAPS, hints: OBJ_HINT, quiet: true, batch: true, profile: true, target: 'Target free VRAM', ctxName: 'Context size',
             restart: 'Restart server after apply', free: 'free VRAM', server: 'llama-server', tab: 'llama.cpp',
             reverify: '' },
    lms:   { maps: LMS_MAPS, hints: LMS_OBJ_HINT, quiet: false, batch: false, profile: false, target: 'Target free memory', ctxName: 'Context length',
             restart: 'Reload model after apply', free: 'free memory', server: 'LM Studio server', tab: 'LM Studio',
             reverify: 'Re-verify loads the model with its current settings and measures it again.' },
    vllm:  { maps: VLLM_MAPS, hints: VLLM_OBJ_HINT, quiet: false, batch: false, profile: false, target: 'Target free VRAM', ctxName: 'Context length',
             restart: 'Restart server after apply', free: 'free memory', server: 'vLLM server', tab: 'vLLM',
             reverify: 'Re-verify restarts the server with its current flags and measures it again.' },
  };
  const pd = () => PROV_UI[prov()] || PROV_UI.llama;
  // Swaps the stage maps and the rail rows to the picked provider's set.
  function applyProvider() {
    const p = prov(), U = pd(), M = U.maps;
    STAGE_NAME = M.name; STAGE_FLAG = M.flag; STAGE_SHORT = M.short; ORDER = M.order; MEASURED = M.measured; EST = M.est;
    if (_provUi === p) return;
    _provUi = p;
    // data-prov lists the providers an element belongs to ("llama lms"); others hide it.
    document.querySelectorAll('#toolsModAt [data-prov]').forEach(el => { el.style.display = el.dataset.prov.split(' ').includes(p) ? '' : 'none'; });
    document.querySelectorAll('#atSpecChips .bl-chip').forEach(c => {
      if (c.dataset.prov && !c.dataset.prov.split(' ').includes(p)) c.classList.remove('on');
    });
    const quiet = document.querySelector('#atObjSeg button[data-obj="quiet"]');
    if (quiet) quiet.style.display = U.quiet ? '' : 'none';
    if (!U.quiet && objective() === 'quiet') setObjective('balanced');
    const tl = $('atTargetLbl'); if (tl) tl.textContent = U.target;
    const cn = document.querySelector('#toolsModAt .at-dim[data-dim="context"] .n'); if (cn) cn.textContent = U.ctxName;
    // Fields still at the other provider's default take this provider's default.
    const swap = (id, mine, theirs) => { const el = $(id); if (el && (el.value === '' || String(el.value) === String(theirs))) el.value = String(mine); };
    const tm = $('atTargetMb'); if (tm) { tm.max = p === 'lms' ? '65536' : '16384'; tm.step = p === 'lms' ? '256' : '64'; }
    if (p === 'lms') { swap('atTargetMb', 2048, 1024); swap('atToleranceMb', 250, 50); swap('atMinCtxSlot', 8192, 32768); }
    else if (p === 'llama') { swap('atTargetMb', 1024, 2048); swap('atToleranceMb', 50, 250); swap('atMinCtxSlot', 32768, 8192); }
    const rl = $('atRestartLbl'); if (rl) rl.textContent = U.restart;
    const bg = $('atBatchGrp'); if (bg) bg.style.display = U.batch ? '' : 'none';
    ['atProfileBtn', 'atCopyArgsBtn'].forEach(id => { const b = $(id); if (b) b.style.display = U.profile ? '' : 'none'; });
  }
  let _models = [], _pre = null, _sel = new Set(), _runs = [], _facts = {}, _es = null, _attached = false;
  let _run = null, _done = {}, _doneModel = null, _meta = {}, _section = {}, _elapsedIv = null, _multiBuild = false;
  let _status = {};        // model_id → /api/llm/autotune/status item
  let _peak = null;        // /api/energy/host-peak payload, or null
  let _slot = null, _busyOn = false, _statusErr = false, _queuedRun = null, _foreign = false;
  let _draft = null, _draftFor = '', _draftGen = 0, _draftBusy = false, _dl = null;
  let _batch = null, _batchPoll = null, _batchHosts = [];   // batch (#891)
  const _cmpRows = new WeakMap();   // done doc → earlier ledger runs for its compare picker
  const BATCH_POLL_MS = 5000;
  // Newest row per model wins; the route is scoped to the tool's target host.
  async function loadStatus() {
    _status = {}; _statusErr = false;
    try {
      const d = await fetch(tq('/api/llm/autotune/status')).then(r => r.json());
      (d && d.items || []).forEach(i => {
        const cur = _status[i.model_id];
        if (!cur || (Date.parse(i.ts || '') || 0) > (Date.parse(cur.ts || '') || 0)) _status[i.model_id] = i;
      });
    } catch (_) { _statusErr = true; }
  }
  // Appended to the run-history line syncModels wrote, so the objective/ctx/gain text survives.
  function buildNote(prev) {
    let note = prev.querySelector('[data-at-build]');
    if (!note) { note = document.createElement('span'); note.className = 'd'; note.setAttribute('data-at-build', '1'); prev.appendChild(note); }
    return note;
  }
  function syncVerify() {
    const mid = primaryModel(), st = mid ? _status[mid] : null;
    const btn = $('atVerifyBtn'); if (btn) btn.style.display = st && st.stale !== false && !running() ? '' : 'none';
    const prev = $('atPrevTune');
    if (prev && !st && _statusErr) {
      prev.style.display = '';
      buildNote(prev).textContent = 'Tune status could not be loaded, so whether an earlier tune is stale is unknown.';
    }
    if (prev && st && hosted()) { prev.style.display = ''; buildNote(prev).textContent = pd().reverify; } else if (prev && st) {
      prev.style.display = '';
      const note = buildNote(prev);
      // The line above already carries the date, so this sentence only adds the build.
      note.innerHTML = st.stale
        ? `<b>Tune is stale.</b> Autotuned on llama.cpp ${esc(st.llama_build)} · host now runs ${esc(st.current_build)}. Re-verify checks the current config in ~3 min; re-tune if it regressed.`
        : st.llama_build
          ? `Tuned on llama.cpp ${esc(st.llama_build)}${st.current_build ? ' — the build this host still runs.' : '.'}`
          : 'That tune predates build recording, so there is no build to compare against — re-verify to learn whether it still holds.';
    }
  }

  // ── rail state ──
  function dimOn(d) { const t = document.querySelector(`#toolsModAt .at-dim[data-dim="${d}"] [data-dim-on]`); return !!(t && t.classList.contains('on')); }
  function chips(id) { return [...document.querySelectorAll(`#${id} .bl-chip.on`)].map(c => c.dataset.v); }
  function num(id, def) { const el = $(id); const v = el ? parseFloat(el.value) : NaN; return Number.isFinite(v) ? v : def; }
  function moeVisible() { const el = document.querySelector('.at-dim[data-dim="moe"]'); return !el || el.style.display !== 'none'; }
  function dimsState() {
    if (isVllm()) {
      return {
        context: { on: true, probe_len: Math.round(num('atProbeLen', 4096)), concurrency: num('atKvConc', 1), kv_fraction: num('atKvFrac', 100) / 100 },
        seqs: { on: dimOn('seqs'), candidates: chips('atSeqChips').map(Number) },
        kvdtype: { on: dimOn('kvdtype'), candidates: chips('atKvDtypeChips') },
        spec: { on: dimOn('spec'), types: chips('atSpecChips').filter(v => ['auto', 'ngram', 'draft', 'none'].includes(v)),
                draft_model: (($('atVllmDraft') || {}).value || '').trim() || 'none' },
        prefix: { on: dimOn('prefix'), candidates: [true, false] },
      };
    }
    if (isLms()) {
      return {
        context: { on: true, target_mb: num('atTargetMb', 2048), tolerance_mb: num('atToleranceMb', 256) },
        flash: { on: dimOn('flash'), candidates: [true, false] },
        batch: { on: dimOn('batch'), candidates: chips('atBatchChips').map(Number) },
        kvgpu: { on: dimOn('kvgpu'), candidates: [true, false] },
        spec: { on: dimOn('spec'), types: chips('atSpecChips').filter(v => ['auto', 'mtp', 'draft', 'none'].includes(v)),
                draft_model: ($('atDraftSel') || {}).value || 'auto',
                n_min: num('atSpecNmin', 0), n_max: num('atSpecNmax', 16), p_min: num('atSpecPmin', 0.75) },
        slots: { on: dimOn('slots'), candidates: chips('atSlotChips').map(Number), min_ctx_per_slot: num('atMinCtxSlot', 8192) },
      };
    }
    return {
      context: { on: true, target_mb: num('atTargetMb', 1024), tolerance_mb: num('atToleranceMb', 50),
                 custom_args: (($('atCustomArgs') || {}).value || '').trim().split(/\s+/).filter(Boolean) },
      kv: { on: dimOn('kv'), candidates: chips('atKvChips'), guard_kl_max: num('atKvKl', 0.02) },
      moe: { on: dimOn('moe') && moeVisible(), min: num('atMoeMin', 0), max: num('atMoeMax', 16) },
      threads: { on: dimOn('threads'), candidates: chips('atThreadChips').map(Number) },
      slots: { on: dimOn('slots'), candidates: chips('atSlotChips').map(Number), min_ctx_per_slot: num('atMinCtxSlot', 32768) },
      spec: { on: dimOn('spec'), types: chips('atSpecChips'), draft_model: ($('atDraftSel') || {}).value || 'auto',
              n_min: num('atSpecNmin', 0), n_max: num('atSpecNmax', 16), p_min: num('atSpecPmin', 0.75) },
      sampling: { on: dimOn('sampling'), overwrite: !!($('atSamplingOverwrite') && $('atSamplingOverwrite').classList.contains('on')) },
    };
  }
  function objective() { const b = document.querySelector('#atObjSeg button.on'); return (b && b.dataset.obj) || 'balanced'; }
  function setObjective(o) {
    if (!pd().quiet && o === 'quiet') o = 'balanced';
    document.querySelectorAll('#atObjSeg button').forEach(b => b.classList.toggle('on', b.dataset.obj === o));
    const h = $('atObjHint'); if (h) h.innerHTML = pd().hints[o] || '';
    const L = typeof layout !== 'undefined' ? layout : null;
    if (L) { L.atObjective = o; try { saveLayout(); } catch (_) {} }
    if (o === 'quiet') applyQuietDefaults();
    syncCap();
    refreshPlan();
  }
  const QUIET_DIMS = { kv: false, moe: true, threads: true, slots: true, spec: false, sampling: false };
  function setDim(d, on) { const t = document.querySelector(`#toolsModAt .at-dim[data-dim="${d}"] [data-dim-on]`); if (t) t.classList.toggle('on', !!on); }
  // Quiet tunes the power-relevant dims only; the user can switch any back on afterwards.
  function applyQuietDefaults() {
    Object.entries(QUIET_DIMS).forEach(([d, on]) => setDim(d, on));
    document.querySelectorAll('#atSlotChips .bl-chip').forEach(c => c.classList.toggle('on', ['1', '2', '4'].includes(c.dataset.v)));
  }
  function capValue() { const v = parseFloat(($('atPowerCap') || {}).value); return Number.isFinite(v) ? v : null; }
  // Shows the cap field for Quiet only, seeded from the saved value or 80 % of the host peak.
  function syncCap() {
    const row = $('atCapRow'), inp = $('atPowerCap'), hint = $('atCapHint');
    if (!row) return;
    const quiet = objective() === 'quiet';
    row.style.display = quiet ? '' : 'none';
    if (!quiet || !inp) return;
    const L = typeof layout !== 'undefined' ? layout : null;
    const saved = L && Number.isFinite(L.atPowerCap) ? L.atPowerCap : null;
    // Seeded from the busiest hour's draw under load; the hourly mean only stands in when no load was ever metered.
    const load = _peak && Number.isFinite(_peak.peak_active_w) ? _peak.peak_active_w : null;
    const peak = _peak && Number.isFinite(_peak.peak_w) ? _peak.peak_w : null;
    const seed = load != null ? Math.round(0.9 * load) : (peak != null ? Math.round(peak) : null);
    if (!inp.value) inp.value = saved != null ? saved : (seed != null ? seed : '');
    if (hint) hint.textContent = load != null
      ? `busiest hour drew ${Math.round(load)} W under load (${_peak.active_hours} h metered) · 90 % is ${seed} W`
      : peak != null
        ? `no load-draw history yet · hourly peak ${Math.round(peak)} W — set the cap below what the bench draws`
        : 'no power history on this host yet — enter the cap by hand';
  }
  async function loadPeak() {
    try { _peak = await fetch('/api/energy/host-peak').then(r => r.json()); } catch (_) { _peak = null; }
    if (_peak && !_peak.ok) _peak = null;
  }
  function selected() { return [...document.querySelectorAll('#atModelList .mc-toggle.on')].map(b => b.dataset.model); }
  function primaryModel() { return selected()[0] || null; }
  function factsFor(mid) {
    if (_facts[mid]) return _facts[mid];
    const r = _runs.find(x => x.tool === 'autotune' && x.model_id === mid && x.summary && x.summary.n_expert != null);
    return r ? { n_expert: r.summary.n_expert, mtp_layers: r.summary.mtp_layers } : {};
  }
  function isMoe(mid) { const f = factsFor(mid); return f.n_expert == null ? null : f.n_expert > 1; }
  function noFit(mid) {
    if (!_pre || !_pre.sizes || _pre.sizes[mid] == null) return false;
    const total = (_pre.vram_total_mb || 0) + (_pre.ram_total_mb || 0);
    return total > 0 && _pre.sizes[mid] / 1048576 > total;
  }
  function renderModels(preselect) {
    const host = $('atModelList'); if (!host) return;
    const keep = new Set(_sel);
    host.innerHTML = '';
    if (!_models.length) { host.innerHTML = '<div class="at-hint">No models configured.</div>'; return; }
    _sel = new Set();
    _models.forEach(m => {
      const on = m === preselect || keep.has(m);
      const lab = document.createElement('label'); lab.className = 'at-check';
      lab.innerHTML = `<button type="button" class="mc-toggle${on ? ' on' : ''}" data-model="${esc(m)}"><span class="track"></span></button><b>${esc(m)}</b>`;
      const moe = isMoe(m);
      if (moe) { const t = document.createElement('span'); t.className = 'at-tag moe'; t.textContent = `MoE · ${factsFor(m).n_expert} experts`; lab.appendChild(t); }
      const lrow = hosted() && _pre && (_pre.models || []).find(x => x.key === m);
      if (lrow && lrow.loaded) { const t = document.createElement('span'); t.className = 'at-tag moe'; t.textContent = 'loaded'; lab.appendChild(t); }
      if (lrow && lrow.params) { const t = document.createElement('span'); t.className = 'at-tag'; t.textContent = lrow.params + (lrow.quant ? ' · ' + lrow.quant : ''); lab.appendChild(t); }
      if (!hosted() && noFit(m)) { const t = document.createElement('span'); t.className = 'at-tag nofit'; t.textContent = 'no fit'; lab.appendChild(t); }
      host.appendChild(lab);
      if (on) _sel.add(m);
    });
    syncModels();
  }
  function syncModels() {
    const n = selected().length;
    const c = $('atModelsCount'); if (c) c.textContent = `${n} selected`;
    const moeRow = document.querySelector('.at-dim[data-dim="moe"]');
    if (moeRow && !hosted()) { const p = primaryModel(); moeRow.style.display = (p && isMoe(p) === false) ? 'none' : ''; }
    const prev = $('atPrevTune');
    if (prev) {
      const p = primaryModel();
      const r = p && _runs.find(x => x.tool === 'autotune' && x.model_id === p && x.ok);
      if (r) {
        const s = r.summary || {};
        prev.style.display = '';
        prev.innerHTML = `<b>Previous tune</b><span class="d">${esc((r.ts || '').slice(0, 10))} · ${esc(s.objective || 'fit')}${s.ctx_size != null ? ' · ctx ' + esc(Number(s.ctx_size).toLocaleString()) : ''}${s.gain_pct != null ? ' · ' + (s.gain_pct >= 0 ? '+' : '') + esc(Math.round(s.gain_pct)) + ' %' : ''}. The new run compares against it.</span>`;
      } else prev.style.display = 'none';
    }
    syncVerify();
    if (_pre) seedDrafts(_pre.drafts, primaryModel());
    refreshPlan();
    syncDraft();
  }
  function seedThreads(cores) {
    const host = $('atThreadChips'); if (!host || host.childElementCount) return;
    const p = Math.max(1, (cores && cores.physical) || 4), l = Math.max(p, (cores && cores.logical) || p);
    const on = [...new Set([Math.round(p / 2), Math.round(p * 3 / 4), p])].filter(n => n >= 1);
    const all = [...new Set([...on, l])].sort((a, b) => a - b);
    host.innerHTML = all.map(n => `<span class="bl-chip${on.includes(n) ? ' on' : ''}" data-v="${n}">${n}</span>`).join('');
    const hint = $('atThreadHint'); if (hint) hint.textContent = `Physical cores on this host: ${p} (${l} logical). Batch threads are set separately when MoE offload is on.`;
  }
  function familyPrefix(name) { const b = String(name || '').split('/').pop(); const m = b.match(/[-_](\d+(?:\.\d+)?)[bB](?=[-_.]|$)/); return (m ? b.slice(0, m.index) : b).toLowerCase(); }
  // Only same-family files small enough for auto-detect are offered; the rest can never be a draft for this model.
  function draftsFor(drafts, mid) {
    if (!mid) return drafts || [];
    const fam = familyPrefix(mid.split(':')[0]);
    const size = _pre && _pre.sizes ? Number(_pre.sizes[mid]) : NaN;
    return (drafts || []).filter(d => familyPrefix(d.repo) === fam && !/dflash/i.test(d.file || '')
      && (!(size > 0) || Number(d.size || 0) <= size / 8));
  }
  function seedDrafts(drafts, mid) {
    if (isVllm()) return;
    const sel = $('atDraftSel'); if (!sel) return;
    const cur = sel.value;
    if (isLms()) {
      // LM Studio drafts are other downloaded models of the same family; the agent picks the smallest on auto.
      const auto = mid && _pre && _pre.drafts_for ? _pre.drafts_for[mid] : null;
      const rows = (_pre && _pre.models || []).filter(m => m.key !== mid && (!m.type || m.type === 'llm'));
      sel.innerHTML = `<option value="auto">auto${auto ? ' · ' + esc(auto) : ''}</option><option value="none">none</option>` +
        rows.map(m => `<option value="${esc(m.key)}">${esc(m.key)}${m.params ? ' · ' + esc(m.params) : ''}</option>`).join('');
      sel.value = [...sel.options].some(o => o.value === cur) ? cur : 'auto';
      return;
    }
    sel.innerHTML = '<option value="auto">auto</option><option value="none">none</option>' +
      draftsFor(drafts, mid).map(d => `<option value="${esc(d.path)}">${esc(d.file)} · ${esc(d.repo)}</option>`).join('');
    sel.value = [...sel.options].some(o => o.value === cur) ? cur : 'auto';
  }
  function manualDraft() { const v = ($('atDraftSel') || {}).value; return !!v && v !== 'auto' && v !== 'none'; }
  function gb(n) { return `${(Number(n || 0) / 1e9).toFixed(1)} GB`; }
  // A NextN / MTP head is a built-in draft, known from live facts or the last tune's ledger row.
  function hasMtp(mid) { return Number(factsFor(mid).mtp_layers) > 0; }
  function mtpKnown(mid) { return factsFor(mid).mtp_layers != null; }
  const MTP_UNKNOWN = 'Not sure whether this model has a NextN / MTP head? Run Autotune once first: the head is read from the GGUF on load, and a model that has one needs no draft. Download only if that run reports none.';
  function hasDraft(mid) {
    if (hasMtp(mid)) return true;
    const map = (_pre && _pre.drafts_for) || {};
    return !(mid in map) ? null : !!map[mid];
  }
  // The Spec row offers a Hugging Face draft only when the primary model has none on disk and no NextN head.
  async function syncDraft() {
    const row = $('atDraftRow'), note = $('atDraftNote'), btn = $('atDraftDlBtn');
    if (!row) return;
    if (hosted()) { row.style.display = 'none'; dimSummaries(); return; }
    const mid = primaryModel();
    if (!mid || hasDraft(mid) !== false || manualDraft() || _dl) { if (!_dl) { row.style.display = 'none'; dimSummaries(); } return; }
    if (_draftFor !== mid) {
      const gen = ++_draftGen;
      _draftFor = mid; _draft = null; _draftBusy = true;
      row.style.display = ''; note.textContent = 'no draft on disk · looking for one on Hugging Face …'; btn.style.display = 'none';
      let d = null;
      const size = _pre && _pre.sizes ? _pre.sizes[mid] : null;
      const ceil = Number.isFinite(Number(size)) && Number(size) > 0 ? '&max_bytes=' + Math.floor(Number(size) / 8) : '';
      try { d = await fetch('/api/llm/draft-candidates?model_id=' + encodeURIComponent(mid) + ceil).then(r => r.json()); } catch (_) { d = null; }
      if (gen !== _draftGen) return;                                       // a newer lookup owns the shared state
      _draftBusy = false;
      if (primaryModel() !== mid) { _draftFor = ''; return; }
      _draft = d;
      if (_dl) return;
      if (hasDraft(mid) !== false) { row.style.display = 'none'; return; }
    } else if (_draftBusy) return;
    row.style.display = '';
    const c = _draft && _draft.ok ? _draft.candidate : null;
    if (c) {
      note.textContent = `no draft on disk · ${c.repo} · ${c.file} · ${gb(c.size_bytes)}` + (mtpKnown(mid) ? '' : ` · ${MTP_UNKNOWN}`);
      btn.style.display = ''; btn.disabled = false;
    }
    else { note.textContent = `no draft on disk · ${(_draft && (_draft.reason || _draft.error)) || 'lookup failed'}`; btn.style.display = 'none'; }
    refreshPlan();
  }
  async function downloadDraft() {
    const c = _draft && _draft.candidate, note = $('atDraftNote'), btn = $('atDraftDlBtn');
    if (!c || _dl || _draftFor !== primaryModel() || typeof openAgentSse !== 'function') return;
    btn.disabled = true;
    let r;
    try { r = await fetch('/api/llm/download', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repo: c.repo, patterns: [c.file] }) }).then(x => x.json()); }
    catch (e) { r = { ok: false, error: String(e) }; }
    if (!r || !r.ok) { note.textContent = `download failed to start · ${(r && r.error) || 'unknown'}`; btn.disabled = false; return; }
    const src = await openAgentSse('/api/llm/download/stream-info', '/api/llm/download/stream');
    _dl = src;
    note.textContent = `downloading ${c.file} …`;
    src.onmessage = async e => {
      let msg;
      try { msg = JSON.parse(e.data); } catch (_) { return; }
      if (msg.type === 'line' && msg.progress) note.textContent = `downloading · ${msg.text}`;
      else if (msg.type === 'done') {
        try { src.close(); } catch (_) {}
        _dl = null; _draftFor = '';
        if (!msg.ok) { note.textContent = `download failed (exit ${msg.rc ?? msg.error ?? '?'})`; btn.disabled = false; return; }
        const pre = await fetch('/api/llm/autotune/preflight').then(x => x.json()).catch(() => null);
        if (pre && pre.ok) { _pre = pre; seedDrafts(pre.drafts, primaryModel()); }
        syncDraft();
      }
    };
    src.onerror = () => { try { src.close(); } catch (_) {} _dl = null; note.textContent = 'download stream disconnected — check the llama.cpp tab'; btn.disabled = false; };
  }
  function dimSummaries() {
    const d = dimsState();
    const tv = $('atTargetMbVal'); if (tv && d.context.target_mb != null) tv.textContent = `${d.context.target_mb} MB`;
    const tol = $('atToleranceMbVal'); if (tol && d.context.tolerance_mb != null) tol.textContent = `${d.context.tolerance_mb} MB`;
    const kb = $('atKvBudgetVal'); if (kb) kb.textContent = `${Math.round(num('atKvBudget', 90))} %`;
    const s = isVllm() ? {
      context: `probe ${Number(d.context.probe_len).toLocaleString()} · ${d.context.concurrency}× concurrency · ${Math.round(d.context.kv_fraction * 100)} % KV`,
      seqs: `${d.seqs.candidates.join(' · ') || '—'}`,
      kvdtype: `${d.kvdtype.candidates.join(' · ') || '—'}`,
      spec: `${d.spec.types.join(' · ') || '—'}${d.spec.draft_model !== 'none' ? ' · draft ' + d.spec.draft_model : ''}`,
      prefix: 'on · off',
    } : isLms() ? {
      context: `free ${d.context.target_mb} ± ${d.context.tolerance_mb} MB`,
      flash: 'on · off',
      batch: `${d.batch.candidates.join(' · ') || '—'}`,
      kvgpu: 'GPU · system memory',
      spec: `${d.spec.types.join(' · ') || '—'} · window ${d.spec.n_min}–${d.spec.n_max}`,
      slots: `${d.slots.candidates.join(' · ') || '—'} · ≥ ${d.slots.min_ctx_per_slot.toLocaleString()} ctx`,
    } : {
      context: `free ${d.context.target_mb} ± ${d.context.tolerance_mb} MB`,
      kv: `${d.kv.candidates.join(' → ') || '—'} · KL ≤ ${d.kv.guard_kl_max}`,
      moe: `--n-cpu-moe ${d.moe.min} … ${d.moe.max}`,
      threads: `-t ${d.threads.candidates.join(' · ') || '—'}`,
      slots: `-np ${d.slots.candidates.join(' · ') || '—'} · ≥ ${d.slots.min_ctx_per_slot.toLocaleString()} ctx`,
      spec: `${d.spec.types.join(' · ') || '—'} · window ${d.spec.n_min}–${d.spec.n_max}${hasMtp(primaryModel() || '') ? ' · NextN head, no draft needed' : ''}`,
      sampling: d.sampling.overwrite ? 'overwrite' : 'fill blanks',
    };
    document.querySelectorAll('#toolsModAt .at-dim').forEach(row => {
      const k = row.dataset.dim, el = row.querySelector('[data-dim-sum]');
      if (el) el.textContent = s[k] || '';
      row.classList.toggle('off', !dimOn(k));
    });
  }

  // ── plan ──
  function planRowsLms(obj, dims, pre) {
    const rt = !!(pre && pre.runtime && pre.runtime.ok);
    const rows = [];
    ORDER.forEach(stage => {
      const d = dims[stage] || {};
      const on = stage === 'context' || stage === 'verify' || !!d.on;
      let desc = '', n = 1;
      if (stage === 'context') desc = obj === 'fit' ? `largest context that leaves ${dims.context.target_mb} ± ${dims.context.tolerance_mb} MB free · a few loads` : `verify the loaded context leaves ${dims.context.target_mb} ± ${dims.context.tolerance_mb} MB free · 1 load, a few more only if it misses`;
      else if (stage === 'flash') { n = 2; desc = 'on · off — keep the faster decode'; }
      else if (stage === 'batch') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} — keep the fastest prompt processing`; }
      else if (stage === 'kvgpu') { n = 2; desc = 'GPU · system memory — keep the faster decode'; }
      else if (stage === 'spec') { n = 3; desc = `${(d.types || []).join(' · ')} · draft ${d.draft_model === 'auto' ? 'auto-picked' : d.draft_model} · window ${d.n_min}–${d.n_max}`; }
      else if (stage === 'slots') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} with ≥ ${Number(d.min_ctx_per_slot).toLocaleString()} ctx each — live concurrency sweep`; }
      else desc = `reload with the recommended set once, confirm fit + ${rt ? '60 s of chat traffic' : 'free memory'}`;
      const measured = MEASURED.includes(stage);
      if (measured && on && !rt) desc = 'skipped: install the bench runtime (Benchmark · Live) to measure this';
      const est_s = on ? (measured && !rt ? 0 : EST[stage] * n) : 0;
      rows.push({ stage, name: STAGE_NAME[stage], flag: STAGE_FLAG[stage], desc, on, est_s });
    });
    return rows;
  }
  function planRowsVllm(obj, dims, pre) {
    const rt = !!(pre && pre.runtime && pre.runtime.ok);
    const rows = [];
    ORDER.forEach(stage => {
      const d = dims[stage] || {};
      const on = stage === 'context' || stage === 'verify' || !!d.on;
      let desc = '', n = 1;
      if (stage === 'context') desc = `one restart at ${Number(dims.context.probe_len).toLocaleString()} reads the KV capacity · ${obj === 'fit' ? 'sets' : 'keeps or shrinks to'} the largest context for ${dims.context.concurrency}× concurrency`;
      else if (stage === 'seqs') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} — ${obj === 'serve' ? 'keep the highest aggregate' : obj === 'speed' ? 'single sequence' : 'keep ≥ 70 % of single-sequence decode'}`; }
      else if (stage === 'kvdtype') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} — a dtype the engine refuses is skipped`; }
      else if (stage === 'spec') { n = (d.types || []).includes('auto') ? 3 : 1 + (d.types || []).filter(t => t !== 'none').length; desc = `none · ${(d.types || []).join(' · ')}${d.draft_model && d.draft_model !== 'none' ? ' · draft ' + d.draft_model : ''} — keep a setup that gains 5 %`; }
      else if (stage === 'prefix') { n = 2; desc = 'on · off — keep the faster decode'; }
      else desc = `restart with the recommended set once, confirm the server answers + ${rt ? '60 s of chat traffic' : 'readiness'}`;
      const measured = MEASURED.includes(stage);
      if (measured && on && !rt) desc = 'skipped: install the bench runtime (Benchmark · Live) to measure this';
      const est_s = on ? (measured && !rt ? 0 : EST[stage] * n) : 0;
      rows.push({ stage, name: STAGE_NAME[stage], flag: STAGE_FLAG[stage], desc, on, est_s });
    });
    return rows;
  }
  function planRows(obj, dims, pre, facts) {
    if (isVllm()) return planRowsVllm(obj, dims, pre);
    if (isLms()) return planRowsLms(obj, dims, pre);
    const rt = !!(pre && pre.runtime && pre.runtime.ok);
    const moe = facts && facts.n_expert != null ? facts.n_expert > 1 : null;
    const rows = [];
    ORDER.forEach(stage => {
      const d = dims[stage] || {};
      let on = stage === 'context' || stage === 'verify' || !!d.on;
      let desc = '', n = 1;
      if (stage === 'context') desc = `converge -fitt to ${dims.context.target_mb} ± ${dims.context.tolerance_mb} MB free · up to 10 loads`;
      else if (stage === 'kv') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} — re-fit each, KL guard ≤ ${d.guard_kl_max}`; }
      else if (stage === 'moe') {
        if (moe === false) on = false;
        if (obj === 'quiet') { n = 4; desc = 'measure 4 offload counts for draw, fastest under the cap'; }
        else desc = moe === null ? `bisect ${d.min} … ${d.max} if the model is MoE` : `bisect ${d.min} … ${d.max} expert layers on CPU, keep the fewest that fit`;
      }
      else if (stage === 'threads') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} — decode + batch threads`; }
      else if (stage === 'spec') { const nd = hasDraft(primaryModel() || '') === false; n = nd ? 2 : 3; desc = `${(d.types || []).join(' · ')} · draft ${d.draft_model === 'auto' ? 'auto-discovered' : d.draft_model === 'none' ? 'none' : 'from disk'} · window ${d.n_min}–${d.n_max}`; if (nd) desc += ' · no draft yet — download one from the Spec row'; }
      else if (stage === 'slots') { n = Math.max(1, (d.candidates || []).length); desc = `${(d.candidates || []).join(' · ')} with ≥ ${Number(d.min_ctx_per_slot).toLocaleString()} ctx each — live concurrency sweep`; }
      else if (stage === 'sampling') desc = 'generation_config.json → model card → base model · no load needed';
      else desc = `load the recommended set once, confirm fit + ${rt ? '60 s of chat traffic' : 'free VRAM'}`;
      const measured = MEASURED.includes(stage) || (obj === 'quiet' && stage === 'moe');
      if (measured && on && !rt) desc = 'skipped: install the bench runtime (Benchmark · Live) to measure this';
      const est_s = on ? (measured && !rt ? 0 : EST[stage] * n) : 0;
      rows.push({ stage, name: STAGE_NAME[stage], flag: STAGE_FLAG[stage], desc, on, est_s });
    });
    if (obj === 'fit') rows.forEach(r => { if (r.stage === 'sampling') r.desc += ' · reported, applied only if selected'; });
    return rows;
  }
  function durText(s) { return s < 90 ? `~${Math.max(1, Math.round(s))} s` : `~${Math.round(s / 60)} min`; }
  function estimateText(rows) { return durText(rows.reduce((a, r) => a + (r.on ? r.est_s : 0), 0)); }
  function refreshPlan() {
    dimSummaries();
    const rows = planRows(objective(), dimsState(), _pre, factsFor(primaryModel() || ''));
    const host = $('atPlanRows'); if (!host) return;
    host.innerHTML = rows.map((r, i) => `<div class="at-plan-r${r.on ? '' : ' off'}"><span class="i">${i + 1}</span><div class="n"><b>${esc(r.name)}</b><span>${esc(r.desc)}</span></div><span class="c">${esc(r.flag)}</span><span class="t">${r.on ? esc(durText(r.est_s)) : 'off'}</span></div>`).join('');
    const onCount = rows.filter(r => r.on).length;
    const meta = $('atPlanMeta');
    if (meta) {
      meta.textContent = '';
      meta.append(document.createTextNode(`${primaryModel() || 'no model'} · ${objective()} · `));
      const b = document.createElement('b'); b.textContent = `${onCount} stages`; meta.append(b);
      meta.append(document.createTextNode(` · ${estimateText(rows)}`));
    }
    const dc = $('atDimsCount'); if (dc) dc.textContent = `${rows.filter(r => r.on && !['context', 'verify'].includes(r.stage)).length + 1} on · ${estimateText(rows)}`;
    const est = $('atEstimate'); if (est) est.textContent = estimateText(rows);
  }

  // ── preflight / open ──
  async function serverUp() {
    try { const s = await fetch('/api/llama-state').then(r => r.json()); return s.state === 'awake' || s.state === 'sleeping'; } catch (_) { return false; }
  }
  // Re-reads preflight unless the caller passes a fresh doc; a cached unit_active would
  // keep the banner up after a stop.
  const RT_MISSING = '<b>Bench runtime missing.</b> Measured stages will be skipped; install it to tune speed.';
  function runtimeMissing() { return !!(_pre && _pre.runtime && _pre.runtime.ok === false); }
  // Keeps the banner in step with a vLLM server that is loading, stopping or being checked again, and reopens the page once it answers.
  let _vllmSt = null, _opens = 0;
  const hostKey = () => prov() + '|' + (tagent() || '');
  // Returns a check that is true once the page was opened again for another host.
  function hostWatch() { const n = _opens, key = hostKey(); return () => n !== _opens && key !== hostKey(); }
  const _follow = typeof vllmFollow === 'function' ? vllmFollow({
    mod: 'toolsModAt', idle: () => !running(), want: () => !!(_vllmSt && (_vllmSt.starting || _vllmSt.stopping || _vllmSt.checking)),
    read: async () => {
      if (await checkServer()) { await onOpen(); return true; }
      return !!_vllmSt;
    },
  }) : { start() {}, stop() {} };
  // Resolves true when a fresh answer says that the LM Studio or vLLM server is up.
  async function checkServer(pre) {
    const left = hostWatch();
    const banner = $('atPreflight'), msg = $('atPreflightMsg'), btn = $('atStopBtn'), run = $('atRunBtn'), inst = $('atInstallBtn');
    if (!banner) return;
    if (inst) inst.style.display = 'none';
    _vllmSt = null;
    if (hosted()) {
      // LM Studio stays up: the tuner unloads and reloads the model itself.
      let p = pre;
      if (!p) { try { p = await fetch(tq('/api/llm/autotune/preflight')).then(r => r.json()); } catch (_) { p = null; } }
      if (left()) return false;
      if (p && p.ok) _pre = p;
      const srvUp = !!(p && p.ok && p.server && p.server.up);
      let st = null;
      if (!srvUp && isVllm() && typeof vllmServerStatus === 'function') {
        st = vllmServerStatus(await fetch(tq('/api/vllm/metrics?light=1')).then(r => r.json()).catch(() => null));
      }
      if (left()) return false;
      _vllmSt = st;
      banner.style.display = srvUp && !runtimeMissing() ? 'none' : '';
      if (!srvUp && msg) msg.innerHTML = (st && st.text) || `<b>${esc(pd().server)} is not running.</b> ${(st && st.where) || `Start it on the ${esc(pd().tab)} tab, then come back.`}`;
      else if (runtimeMissing() && msg) { msg.innerHTML = RT_MISSING; if (inst) inst.style.display = ''; }
      if (btn) btn.style.display = 'none';
      if (run && !running()) run.disabled = !srvUp;
      return srvUp;
    }
    const up = await serverUp();
    if (left()) return false;
    let active = false, helpBad = false;
    try {
      const p = pre || await fetch('/api/llm/autotune/preflight').then(r => r.json());
      if (left()) return false;
      if (p && p.ok) { _pre = p; active = !!p.unit_active; helpBad = !!(p.help_valued && p.help_valued.ok === false); }
    } catch (_) {}
    if (up || active) {
      banner.style.display = '';
      if (msg) msg.innerHTML = '<b>llama-server is running.</b> Autotune needs the port and the VRAM; stop it first.';
      if (btn) btn.style.display = '';
      if (run) run.disabled = true;
    } else if (helpBad) {
      banner.style.display = '';
      if (msg) msg.textContent = 'Could not read llama-server --help — on/off flags will be guessed; loads may fail.';
      if (btn) btn.style.display = 'none';
      if (run && !running()) run.disabled = false;
    } else if (runtimeMissing()) {
      banner.style.display = '';
      if (msg) msg.innerHTML = RT_MISSING;
      if (btn) btn.style.display = 'none';
      if (inst) inst.style.display = '';
      if (run && !running()) run.disabled = false;
    } else {
      banner.style.display = 'none';
      if (btn) btn.style.display = 'none';
      if (run && !running()) run.disabled = false;
    }
  }
  // Hands the install to the Benchmark module on the same host; it owns the setup stream.
  function installRuntime() {
    if (typeof toolsOpenTool === 'function') toolsOpenTool('benchmark', null, { provider: prov(), agent: tagent(), install: true });
  }
  async function stopServer() {
    try { await fetch('/api/llm/server/stop', { method: 'POST' }); } catch (_) {}
    for (let i = 0; i < 15; i++) {
      if (!(await serverUp())) break;
      await new Promise(r => setTimeout(r, 1000));
    }
    await checkServer();
  }
  let _wired = false;
  function wire() {
    if (_wired) return; _wired = true;
    const mod = $('toolsModAt'); if (!mod) return;
    mod.addEventListener('click', ev => {
      const railEl = ev.target.closest('.at-rail');
      if (railEl && railEl.classList.contains('locked') && !ev.target.closest('.at-runbar')) return;
      const rowTog = ev.target.closest('.at-rt .mc-toggle');
      if (rowTog) { if (window.AT && AT.toggleRow) AT.toggleRow(parseInt(rowTog.dataset.row, 10)); return; }
      const tog = ev.target.closest('.mc-toggle');
      if (tog && mod.contains(tog)) {
        if (tog.disabled) return;
        tog.classList.toggle('on'); ev.stopPropagation();
        if (tog.dataset.batchAgent != null) { syncBatchCount(); return; }
        if (tog.dataset.model != null) {
          if (tog.classList.contains('on')) _sel.add(tog.dataset.model); else _sel.delete(tog.dataset.model);
          syncModels();
          return;
        }
        refreshPlan();
        if (_rows.length && tog.id === 'atRestartAfter') renderRows();
        return;
      }
      const chip = ev.target.closest('.bl-chip');
      if (chip && chip.closest('.at-dim-b')) { chip.classList.toggle('on'); refreshPlan(); return; }
      const head = ev.target.closest('.at-dim-h');
      if (head) { head.parentElement.classList.toggle('closed'); return; }
      const obj = ev.target.closest('#atObjSeg button');
      if (obj) setObjective(obj.dataset.obj);
    });
    mod.addEventListener('input', ev => {
      if (ev.target.id === 'atPowerCap') { const L = typeof layout !== 'undefined' ? layout : null; if (L) { L.atPowerCap = capValue(); try { saveLayout(); } catch (_) {} } return; }
      if (ev.target.id === 'atKvBudget') ev.target._touched = 1;
      if (ev.target.closest('.at-dim-b, .at-grp-b')) refreshPlan();
    });
    mod.addEventListener('change', ev => { if (ev.target.id === 'atDraftSel') syncDraft(); if (ev.target.closest('.at-dim-b, .at-grp-b')) refreshPlan(); });
  }
  async function onOpen(preselect, opts) {
    wire();
    applyProvider();
    const L = typeof layout !== 'undefined' ? layout : null;
    if (L && L.atObjective) setObjective(L.atObjective); else setObjective(objective());
    if (running()) return;
    _follow.stop();
    _opens++;
    const left = hostWatch();
    loadBuilds();
    if (opts && opts.retarget) { _sel = new Set(); _pre = null; _done = {}; _doneModel = null; setPane('Plan'); }
    const lms = hosted();
    const [models, pre, runs] = await Promise.all([
      lms ? Promise.resolve({}) : fetch('/api/benchmark/models').then(r => r.json()).catch(() => ({})),
      fetch(tq('/api/llm/autotune/preflight')).then(r => r.json()).catch(() => null),
      fetch('/api/tools/runs?limit=100').then(r => r.json()).catch(() => ({})),
      loadStatus(),
      lms ? Promise.resolve() : loadPeak(),
      lms ? Promise.resolve() : loadBatchHosts(),
    ]);
    if (left()) return;
    _pre = pre && pre.ok ? pre : _pre;
    if (isVllm()) {
      const kb = $('atKvBudget'), g = _pre && _pre.config ? _pre.config.gpu_memory_utilization : null;
      if (kb && g != null && !kb._touched) { kb.value = String(Math.round(Number(g) * 100)); dimSummaries(); }
    }
    if (lms) {
      // Downloaded LLMs on the host, loaded ones first.
      const rows = ((_pre && _pre.models) || []).filter(m => m.key && (!m.type || m.type === 'llm'));
      rows.sort((a, b) => (b.loaded ? 1 : 0) - (a.loaded ? 1 : 0) || String(a.key).localeCompare(String(b.key)));
      _models = rows.map(m => m.key);
    } else {
      _models = (models && models.models) || [];
    }
    _runs = (runs && runs.runs) || [];
    if (_pre && !lms) seedThreads(_pre.cores);
    renderModels(preselect);
    syncDraft();
    syncCap();
    syncVerify();
    await checkServer(pre && pre.ok ? pre : null);
    if (left()) return;
    _follow.start();
    await resumeBatch();
    if (left()) return;
    // A batch item on this host is watched from the Batch pane, not auto-attached.
    if (_pre && _pre.busy && !running() && !batchActive()) attach();
    const s = slot(); if (s) s.sync();
    // A Re-verify deep link runs the check itself when the button is live.
    if (opts && opts.verify && !running()) {
      const vb = $('atVerifyBtn'), rb = $('atRunBtn');
      if (vb && vb.style.display !== 'none' && !(rb && rb.disabled)) verify();
      else if (vb) vb.focus();
    }
  }

  // ── run / stream ──
  function running() { return !!_es || _attached; }
  function setPane(name) {
    ['Plan', 'Run', 'Done', 'Batch'].forEach(p => { const el = $('atPane' + p); if (el) el.style.display = p === name ? '' : 'none'; });
    const note = $('atModeNote');
    if (note) note.textContent = name === 'Plan' ? 'Plan · nothing has run yet' : name === 'Run' ? 'Running'
      : name === 'Batch' ? (batchActive() ? 'Batch running' : 'Batch complete') : 'Recommendation ready · nothing applied yet';
  }
  function setRailLocked(locked) {
    const rail = document.querySelector('#toolsModAt .at-rail'); if (!rail) return;
    rail.classList.toggle('locked', !!locked);
    rail.querySelectorAll('.at-grp input, .at-grp select, .at-grp button.mc-toggle, #atPreflight input, #atPreflight select, #atPreflight button.mc-toggle')
      .forEach(el => { el.disabled = !!locked; });
  }
  function busy(on) {
    _busyOn = !!on;
    const run = $('atRunBtn'), cancel = $('atCancelBtn'), again = $('atAgainBtn');
    if (run) run.disabled = on || batchActive();
    const vb = $('atVerifyBtn'); if (vb) vb.disabled = on || batchActive();
    if (cancel) cancel.style.display = on && !_attached ? '' : 'none';
    if (again) again.style.display = on ? 'none' : (_doneModel ? '' : 'none');
    setRailLocked(on || batchActive());
    if (_slot) _slot.sync();
    if (typeof toolsSyncRunDot === 'function') toolsSyncRunDot();
  }
  function mmss(s) { s = Math.max(0, Math.floor(s || 0)); return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`; }
  function tick() {
    if (!_run) return;
    const el = $('atStripTime'); if (!el) return;
    const e = (Date.now() - _run.startTs) / 1000;
    const bar = $('atProgBar');
    if (_run.estTotal && e > _run.estTotal) {
      el.innerHTML = `elapsed <b>${esc(mmss(e))}</b> · past estimate`;
      if (bar) bar.style.width = '97%';
    } else {
      const left = Math.max(0, _run.estTotal - e);
      el.innerHTML = `elapsed <b>${esc(mmss(e))}</b>${_run.estTotal ? ` · ~${esc(durText(left).replace('~', ''))} left` : ''}`;
      if (bar && _run.estTotal) bar.style.width = Math.min(97, Math.round(100 * e / _run.estTotal)) + '%';
    }
  }
  function startElapsed() {
    stopElapsed();
    tick();
    _elapsedIv = setInterval(tick, 1000);
  }
  function stopElapsed() { if (_elapsedIv) { clearInterval(_elapsedIv); _elapsedIv = null; } }
  // Re-derives the remaining estimate from live progress: elapsed + this stage's
  // live est_s + the static plan estimate for stages still ahead in the order.
  function recomputeEstTotal(fromStage, curEstS) {
    if (!_run || !fromStage) return;
    const idx = _run.order.indexOf(fromStage);
    if (idx < 0) return;
    const elapsedNow = (Date.now() - _run.startTs) / 1000;
    let rest = 0;
    for (let i = idx + 1; i < _run.order.length; i++) {
      const s = _run.order[i];
      if (_run.stages[s] && _run.stages[s].status === 'skipped') continue;
      rest += (_run.staticEst && _run.staticEst[s]) || 0;
    }
    _run.estTotal = elapsedNow + (curEstS || 0) + rest;
  }
  function log(text, cls) {
    const el = $('atLog'); if (!el) return;
    if (el.childElementCount >= 5000) el.removeChild(el.firstChild);
    const t = new Date().toTimeString().slice(0, 8);
    const div = document.createElement('div');
    div.innerHTML = `<span class="dim">${t}</span> ${cls ? `<span class="${cls}">` : ''}${esc(text)}${cls ? '</span>' : ''}`;
    el.appendChild(div); el.scrollTop = el.scrollHeight;
  }
  function raw(text) {
    const el = $('atRawLog'); if (!el) return;
    if (el.childElementCount >= 10000) el.removeChild(el.firstChild);
    const d = document.createElement('div'); d.textContent = text; el.appendChild(d);
    const c = $('atRawCount'); if (c) c.textContent = String(el.childElementCount);
  }
  function newRun(stages) {
    const rows = planRows(objective(), dimsState(), _pre, factsFor(primaryModel() || ''));
    const staticEst = {}; rows.forEach(r => { staticEst[r.stage] = r.est_s; });
    _run = { order: stages || ORDER, stages: {}, cands: {}, current: null, startTs: Date.now(), staticEst,
             estTotal: rows.reduce((a, r) => a + (r.on ? r.est_s : 0), 0), iters: [], loads: 0, kvTokens: null, kvRec: null };
    _run.order.forEach(s => { _run.stages[s] = { status: 'pending', text: '—' }; });
    const lg = $('atLog'); if (lg) lg.innerHTML = '';
    const rw = $('atRawLog'); if (rw) rw.innerHTML = '';
    const rc = $('atRawCount'); if (rc) rc.textContent = '0';
    renderStepper();
    renderStage();
    startElapsed();
  }
  const DIM_FALLBACK = { kv: ['f16', 'q8_0', 'q4_0'], slots: [1, 2, 4, 8], spec: ['auto'] };
  function dimsProblem(d) {
    if (isVllm()) {
      if (d.context.probe_len < 256) return 'Probe length must be at least 256 tokens.';
      if (d.seqs.on && !d.seqs.candidates.length) return 'Pick at least one sequence count, or switch the Max sequences dimension off.';
      if (d.kvdtype.on && !d.kvdtype.candidates.length) return 'Pick at least one KV cache dtype, or switch that dimension off.';
      if (d.spec.on && !d.spec.types.length) return 'Pick at least one speculative decoding type, or switch that dimension off.';
      return null;
    }
    if (isLms()) {
      if (d.batch.on && !d.batch.candidates.length) return 'Pick at least one batch size, or switch the Batch size dimension off.';
      if (d.slots.on && !d.slots.candidates.length) return 'Pick at least one slot count, or switch the Parallel slots dimension off.';
      if (d.spec.on && !d.spec.types.length) return 'Pick at least one speculative decoding type, or switch that dimension off.';
      if (d.spec.on && d.spec.n_min >= d.spec.n_max) return 'Speculative decoding: the draft window minimum must be below the maximum.';
      return null;
    }
    if (d.kv.on && !d.kv.candidates.length) return 'Pick at least one KV cache type, or switch the KV cache type dimension off.';
    if (d.threads.on && !d.threads.candidates.length) return 'Pick at least one thread count, or switch the CPU threads dimension off.';
    if (d.slots.on && !d.slots.candidates.length) return 'Pick at least one slot count, or switch the Parallel slots dimension off.';
    if (d.spec.on && !d.spec.types.length) return 'Pick at least one speculative decoding type, or switch that dimension off.';
    if (d.moe.on && d.moe.min > d.moe.max) return 'MoE CPU offload: the range minimum must not be above the maximum.';
    if (d.spec.on && d.spec.n_min >= d.spec.n_max) return 'Speculative decoding: the draft window minimum must be below the maximum.';
    return null;
  }
  // The agent validates every candidates key it is sent, empty or not, so an off
  // dimension must carry a usable list or omit the key entirely.
  function fillDimDefaults(d) {
    if (isVllm()) {
      if (!d.seqs.candidates.length) delete d.seqs.candidates;
      if (!d.kvdtype.candidates.length) d.kvdtype.candidates = ['auto', 'fp8'];
      if (!d.spec.types.length) d.spec.types = ['auto'];
      return;
    }
    if (isLms()) {
      if (!d.batch.candidates.length) d.batch.candidates = [512, 1024, 2048];
      if (!d.slots.candidates.length) d.slots.candidates = DIM_FALLBACK.slots.slice();
      if (!d.spec.types.length) d.spec.types = DIM_FALLBACK.spec.slice();
      if (d.spec.n_min >= d.spec.n_max) d.spec.n_max = d.spec.n_min + 1;
      return;
    }
    if (!d.kv.candidates.length) d.kv.candidates = DIM_FALLBACK.kv.slice();
    if (!d.slots.candidates.length) d.slots.candidates = DIM_FALLBACK.slots.slice();
    if (!d.spec.types.length) d.spec.types = DIM_FALLBACK.spec.slice();
    if (!d.threads.candidates.length) delete d.threads.candidates;
    if (d.moe.min > d.moe.max) d.moe.max = d.moe.min;
    if (d.spec.n_min >= d.spec.n_max) d.spec.n_max = d.spec.n_min + 1;
  }
  async function run() {
    const ids = selected();
    if (!ids.length) { _toastErr('Select at least one model.'); return; }
    if (applyNeedsAdmin()) log('Applying the result needs an admin — the tuning run itself works, and the recommendations stay on screen.', 'dim');
    const dims = dimsState();
    if (!isVllm() && (!Number.isFinite(dims.context.target_mb) || dims.context.target_mb < 0)) { _toastErr('Target free VRAM must be a non-negative number.'); return; }
    const problem = dimsProblem(dims);
    if (problem) { _toastErr(problem); return; }
    fillDimDefaults(dims);
    const quiet = pd().quiet && objective() === 'quiet', cap = capValue();
    if (quiet && (cap == null || cap < 20 || cap > 5000)) { _toastErr('Quiet needs a power cap between 20 and 5000 W.'); return; }
    const builds = !hosted() && window.BUILDPICK ? BUILDPICK.payload($('atBuilds')) : null;
    const body = { model_ids: ids, objective: objective(), budget_min: Math.round(num('atBudgetMin', 120)), dims, ...(quiet ? { power_cap_w: cap } : {}), ...(isVllm() ? { gpu_memory_utilization: Math.round(num('atKvBudget', 90)) / 100 } : {}), ...(builds ? { builds } : {}) };
    return startRun(body, ids);
  }
  async function startRun(body, ids) {
    if (!batchActive()) _batch = null;
    const s = slot();
    if (s && s.queued()) { _toastErr('A run is already queued · drop it first.'); return; }
    let r;
    try {
      const resp = await fetch(tq('/api/llm/autotune/run'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      r = await resp.json();
    } catch (e) { _toastErr('Autotune request failed: ' + (e && e.message ? e.message : e)); return; }
    if (r && r.ok && r.queued) {
      _queuedRun = { body, ids };
      if (s) s.hold(r.job_id, r);
      log(`queued${r.position > 1 ? ` · ${r.position - 1} ahead` : ''} · starts when ${r.wait_for || 'the run in progress'} finishes`, 'dim');
      return;
    }
    if (!r || !r.ok) { _toastErr((r && (r.error || r.detail)) || 'Failed to start autotune'); return; }
    began(body, ids);
  }
  // Shows a run this tab started (directly or through the queue) and follows its stream.
  function began(body, ids) {
    _attached = false; _foreign = false; _multiBuild = false;
    _done = {}; _doneModel = null; _meta = {}; _section = {};
    clearCond();
    if (!hosted()) fetchMeta(ids);
    newRun(null);
    _run.powerCap = body.power_cap_w != null ? Number(body.power_cap_w) : null;
    setPane('Run');
    busy(true);
    openStream();
  }
  // The job this tab queued started: follow it as this tab's own run.
  function adoptOwn() {
    const q = _queuedRun || { body: {}, ids: [] };
    _queuedRun = null;
    began(q.body, q.ids);
  }
  async function verify() {
    const mid = primaryModel();
    if (!mid) { _toastErr('Select a model.'); return; }
    const dims = dimsState();
    fillDimDefaults(dims);
    const sm = (_status[mid] || {}).summary || {};
    // Everything the last tune recorded, so the before column is not just decode.
    const baseline = {};
    [['decode_tps', 'decode_tps'], ['prefill_tps', 'prefill_tps'], ['agg_tps', 'agg_tps'], ['ctx', 'ctx_size'], ['free_mb', 'free_mb']]
      .forEach(([k, sk]) => { if (sm[sk] != null) baseline[k] = sm[sk]; });
    const quiet = pd().quiet && objective() === 'quiet', cap = capValue();
    if (quiet && (cap == null || cap < 20 || cap > 5000)) { _toastErr('Quiet needs a power cap between 20 and 5000 W.'); return; }
    const body = { model_ids: [mid], objective: objective(), budget_min: 15, mode: 'verify',
                   baseline_tps: sm.decode_tps ?? null, baseline, dims, ...(quiet ? { power_cap_w: cap } : {}) };
    await startRun(body, [mid]);
  }
  function retune() { again(); run(); }
  function checkQuality() {
    const done = _doneModel ? _done[_doneModel] : null; if (!done) return;
    const overrides = {};
    selectedRows().forEach(c => {
      if (QUALITY_KEYS.has(c.key) && c.recommended != null) overrides[c.key] = String(c.recommended);
    });
    if (typeof toolsOpenTool === 'function') toolsOpenTool('quality', done.model_id, { overrides });
  }
  const QUALITY_KEYS = new Set(['cache-type-k', 'ctk', 'cache-type-v', 'ctv', 'threads', 't', 'threads-batch', 'tb', 'n-gpu-layers', 'ngl', 'n-cpu-moe', 'ncmoe', 'batch-size', 'b', 'ubatch-size', 'ub', 'flash-attn', 'fa', 'load-mode', 'lm']);
  // Server queue slot (#897): holds the job a queued start returns and adopts it when it runs.
  function slot() {
    if (!_slot && typeof toolsQueueSlot === 'function') {
      _slot = toolsQueueSlot('autotune', {
        provider: () => prov(),
        agent: () => tagent(),
        render: (st) => syncQueue(st),
        attach: () => { if (_attached || !running()) adoptOwn(); },
        dropped: () => { _queuedRun = null; log('queued run dropped', 'warn'); syncQueue({ queued: false, busy: null, others: 0 }); },
      });
    }
    return _slot;
  }
  function syncQueue(st) {
    if (running() || _busyOn) return;
    const btn = $('atRunBtn'), c = $('atCancelBtn'), n = $('atQueueNote');
    if (btn) btn.textContent = st.queued ? `⏸ Queued${st.ahead ? ` · ${st.ahead} ahead` : ' · waiting'}`
      : st.busy && st.canQueue !== false ? '▶ Queue autotune' : '▶ Run autotune';
    if (c) {
      c.style.display = st.queued ? '' : 'none';
      c.textContent = st.queued ? '✕ Drop queued run' : '✕ Cancel';
    }
    if (n) {
      n.textContent = typeof toolsQueueText === 'function' ? toolsQueueText(st, 'run') : '';
      n.style.display = n.textContent ? '' : 'none';
    }
  }
  // Builds row (#1395): llama hosts only; each build's own programs run, so no admin gate.
  function loadBuilds() {
    const el = $('atBuilds'); if (!el || !window.BUILDPICK) return;
    if (hosted()) { BUILDPICK.render(el, [], {}); return; }
    BUILDPICK.load(el, tq('/api/llm/builds'), { needsSwitchNote: false, admin: isAdmin() });
  }
  function attach() {
    _attached = true; _foreign = false; _multiBuild = false;
    newRun(null);
    setPane('Run');
    busy(true);
    log('attached to a run already in progress on this host', 'dim');
    openStream();
  }
  function fetchMeta(ids) {
    ids.forEach(mid => {
      fetch('/api/llm/model-meta?model_id=' + encodeURIComponent(mid)).then(r => r.json()).then(d => { _meta[mid] = d; }).catch(() => {});
    });
    fetch('/api/llm/config').then(r => r.json()).then(cfg => { ids.forEach(mid => { _section[mid] = (cfg && cfg[mid]) || {}; }); }).catch(() => {});
  }
  function openStream(agentId) {
    if (_es) { try { _es.close(); } catch (_) {} }
    _es = SG.open({
      url: agentId ? '/api/llm/autotune/stream?agent=' + encodeURIComponent(agentId) : tq('/api/llm/autotune/stream'), maxDrops: 20, bypassPause: true,
      onReconnecting: () => { const p = $('atRunPill'); if (p) p.textContent = 'reconnecting…'; },
      onRestored: () => { const p = $('atRunPill'); if (p) p.textContent = 'running'; },
      onLost: (rs) => { log(`stream lost (readyState=${rs})`, 'crit'); _es = null; _attached = false; stopElapsed(); busy(false); },
      onEvent: (msg) => onEvent(msg),
    });
    if (typeof toolsSyncRunDot === 'function') toolsSyncRunDot();
  }
  function cancel() {
    if (!running() && !_busyOn && _slot && _slot.drop()) { log('queued run dropped', 'warn'); return; }
    fetch(tq('/api/llm/autotune/cancel'), { method: 'POST' }).catch(() => {});
    log('cancel requested', 'warn');
  }
  // Tool switch: drop this module's stream, leaving the run itself alone.
  function detach() {
    stopBatchPoll();
    if (!_es && !_attached) return;
    if (_es) { try { _es.close(); } catch (_) {} _es = null; }
    _attached = false;
    stopElapsed();
    busy(false);
  }
  function again() {
    if (!batchActive()) _batch = null;
    _done = {}; _doneModel = null; _rows = []; setMsg(''); setPane('Plan'); busy(false); refreshPlan();
    const ab = $('atApplyBtn'), rb = $('atRetuneBtn'), qb = $('atQualityBtn');
    if (ab) ab.style.display = '';
    if (rb) rb.style.display = 'none';
    if (qb) qb.style.display = 'none';
  }
  // Host CPU mode note in the run strip; blank when the agent's perf controller is off.
  function perfNote(ev) {
    const el = $('atStripPerf'); if (!el) return;
    el.textContent = typeof perfModeNote === 'function' ? perfModeNote(ev) : '';
  }
  function finish(msg) {
    if (_es) { try { _es.close(); } catch (_) {} _es = null; }
    _attached = false;
    stopElapsed();
    perfNote(null);
    const p = $('atRunPill'); if (p) { p.textContent = msg.cancelled ? 'cancelled' : (msg.ok ? 'done' : 'error'); p.classList.remove('running'); }
    if (msg.error) log(msg.error, 'crit');
    busy(false);
    if (batchActive()) { setPane('Batch'); renderBatch(); return; }
    if (_doneModel && _done[_doneModel]) { renderDone(_done[_doneModel]); setPane('Done'); }
    else if (_run) { const ab = $('atAgainBtn'); if (ab) ab.style.display = ''; }
  }

  // ── stepper + stage cards ──
  function stageIndex(stage) { return _run ? _run.order.indexOf(stage) : -1; }
  function renderStepper() {
    const host = $('atStepper'); if (!host || !_run) return;
    host.innerHTML = _run.order.map(s => {
      const st = _run.stages[s] || { status: 'pending', text: '—' };
      return `<div class="at-step ${esc(st.status)}" data-stage="${esc(s)}"><div class="k"><span class="at-dot"></span>${esc(STAGE_SHORT[s] || s)}</div><div class="v">${esc(st.text)}</div></div>`;
    }).join('');
  }
  function setStrip() {
    if (!_run) return;
    const i = stageIndex(_run.current), n = _run.order.length;
    const c = (_run.cands[_run.current] || []);
    const k = c.filter(x => x.status !== 'pending').length;
    const el = $('atStripStage');
    if (el) el.innerHTML = _run.current ? `stage <b>${i + 1} / ${n}</b> · ${esc(STAGE_NAME[_run.current])}${c.length ? ` · candidate ${k} / ${c.length}` : ''}` : '';
    const pill = $('atStagePill'); if (pill) pill.textContent = c.length ? `candidate ${k} / ${c.length}` : '';
  }
  function gaugeHtml(free, target, tol) {
    if (![free, target, tol].every(Number.isFinite) || tol <= 0) return '';
    const lo = target - 3 * tol, hi = target + 3 * tol, span = hi - lo;
    if (span <= 0) return '';
    const clamp = p => Math.max(0, Math.min(100, p));
    const bandL = clamp((target - tol - lo) / span * 100), bandW = clamp((2 * tol) / span * 100), mark = clamp((free - lo) / span * 100);
    const hit = Math.abs(free - target) <= tol;
    return `<div class="at-gauge"><div class="at-gauge-lbls"><span>${lo} MB</span><span>target ${target} ±${tol}</span><span>${hi} MB</span></div><div class="at-gauge-track"><div class="at-gauge-band" style="left:${bandL}%;width:${bandW}%;"></div><div class="at-gauge-mark${hit ? '' : ' miss'}" style="left:calc(${mark}% - 1px);"></div></div></div>`;
  }
  function fmt(n, d = 1) { return n == null ? '—' : Number(n).toLocaleString(undefined, { maximumFractionDigits: d }); }
  function rng(sp, d) { return window.SPREAD ? window.SPREAD.rangeText(sp, d) : ''; }
  function barsHtml(cands, metric) {
    const vals = cands.map(c => c[metric]).filter(v => typeof v === 'number' && v > 0);
    const max = Math.max(1, ...vals);
    const best = vals.length ? Math.max(...vals) : null;
    return `<div class="at-bars">${cands.map(c => {
      const v = c[metric];
      const cls = c.status === 'pending' ? 'pend' : (c.ok === false ? 'fail' : (v === best ? 'best' : ''));
      const h = c.status === 'pending' ? 40 : (typeof v === 'number' && v > 0 ? Math.max(4, Math.round(100 * v / max)) : 6);
      const top = c.status === 'pending' ? '…' : (c.ok === false ? (c.error && /oom/i.test(c.error) ? 'OOM' : 'failed') : fmt(v, 1) + (metric === 'decode_tps' && rng(c.decode_spread, 1) ? ` (${rng(c.decode_spread, 1)})` : ''));
      const w = typeof c.avg_w === 'number' ? ` · ${Math.round(c.avg_w)} W` : '';
      const cap = _run && _run.powerCap != null ? _run.powerCap : null;
      const over = cap != null && typeof c.avg_w === 'number' && c.avg_w > cap;
      return `<div class="at-bar ${cls}${over ? ' over' : ''}"><span class="t">${esc(top + w)}</span><i style="height:${h}%"></i><span class="l">${esc(c.value)}${v === best && cls === 'best' ? ' ★' : ''}</span></div>`;
    }).join('')}</div>`;
  }
  function renderStage() {
    if (!_run) return;
    const s = _run.current;
    const title = $('atStageTitle'), meta = $('atStageMeta'), body = $('atStageBody');
    if (!s) { if (title) title.textContent = 'Starting'; if (meta) meta.textContent = ''; if (body) body.innerHTML = '<div class="at-hint">Waiting for the first stage…</div>'; return; }
    const cands = _run.cands[s] || [];
    if (title) title.textContent = STAGE_NAME[s];
    if (s === 'context' && isVllm()) {
      if (meta) meta.textContent = 'KV capacity from one restart at the probe length';
      const c = cands[cands.length - 1] || {};
      if (body) body.innerHTML = `<div class="bl-tiles"><div class="bl-tile"><div class="v">${esc(_run.kvTokens != null ? Number(_run.kvTokens).toLocaleString() : (c.status === 'pending' ? '…' : '—'))}<em>tokens</em></div><div class="l">KV capacity</div></div><div class="bl-tile"><div class="v">${esc(_run.kvRec != null ? Number(_run.kvRec).toLocaleString() : '—')}</div><div class="l">context fits</div></div><div class="bl-tile"><div class="v">${esc(fmt(c.decode_tps))}<em>t/s</em></div><div class="l">decode at probe</div></div><div class="bl-tile"><div class="v">${c.status === 'pending' ? '…' : (c.ok ? 'up' : 'failed')}</div><div class="l">${esc(c.error || 'server')}</div></div></div>`;
    } else if (s === 'context' && isLms()) {
      if (meta) meta.textContent = 'free memory after each load · target band';
      const d = dimsState().context;
      if (body) body.innerHTML = `<table class="at-kvt"><thead><tr><th>context</th><th>free</th><th>fits</th></tr></thead><tbody>${cands.map(c => `<tr><td>${esc(c.value === 'current' ? 'as loaded' : Number(c.value).toLocaleString())}</td><td>${c.free_mb != null ? esc(Number(c.free_mb).toLocaleString()) + ' MB' : (c.status === 'pending' ? '…' : '—')}</td><td>${c.fits === true || (c.value === 'current' && c.ok) ? '<span class="ok">yes</span>' : c.fits === false ? '<span class="warn">no</span>' : (c.ok === false ? '<span class="crit">' + esc(c.error || 'failed') + '</span>' : '—')}</td></tr>`).join('')}</tbody></table><div class="at-hint" style="margin-top:6px">target ${esc(d.target_mb)} ± ${esc(d.tolerance_mb)} MB free · probes are read under one request and carry a 512 MB traffic margin; the loaded context and verify are read through real traffic</div>`;
    } else if (s === 'context') {
      if (meta) meta.textContent = 'free VRAM after each -fitt load · target band';
      const last = _run.iters[_run.iters.length - 1];
      const d = dimsState().context;
      if (body) body.innerHTML = (last ? gaugeHtml(Number(last.actual_free_mb), d.target_mb, d.tolerance_mb) : '') +
        `<div class="at-hint" style="margin-top:8px">${_run.iters.map(it => `iter ${it.iter} · -fitt ${it.fitt} → free ${it.actual_free_mb} MB · ctx ${Number(it.n_ctx_seq || 0).toLocaleString()}`).map(esc).join('<br>') || 'loading the current config first…'}</div>`;
    } else if (s === 'kv') {
      if (meta) meta.textContent = 'ctx after re-fit · KL vs f16 · guard';
      if (body) body.innerHTML = `<table class="at-kvt"><thead><tr><th>type</th><th>ctx</th><th>KL</th><th>guard</th></tr></thead><tbody>${cands.map(c => `<tr><td>${esc(c.value)}</td><td>${c.ctx != null ? esc(Number(c.ctx).toLocaleString()) : (c.status === 'pending' ? '…' : '—')}</td><td>${c.kl != null ? esc(c.kl) : '—'}</td><td>${c.guard_pass === true ? '<span class="ok">pass</span>' : c.guard_pass === false ? '<span class="warn">fail</span>' : (c.ok === false ? '<span class="crit">' + esc(c.error || 'failed') + '</span>' : '—')}</td></tr>`).join('')}</tbody></table>`;
    } else if (s === 'sampling') {
      if (meta) meta.textContent = 'author-recommended values';
      if (body) body.innerHTML = '<div class="at-hint">from metadata · no load</div>';
    } else if (s === 'verify') {
      if (meta) meta.textContent = 'recommended set · traffic at the chosen concurrency';
      const c = cands[cands.length - 1] || {};
      if (body) body.innerHTML = `<div class="bl-tiles"><div class="bl-tile"><div class="v">${esc(fmt(c.decode_tps))}<em>t/s</em></div><div class="l">decode</div></div><div class="bl-tile"><div class="v">${esc(fmt(c.agg_tps))}<em>t/s</em></div><div class="l">aggregate</div></div><div class="bl-tile"><div class="v">${esc(fmt(c.free_mb, 0))}<em>MB</em></div><div class="l">${pd().free}</div></div><div class="bl-tile"><div class="v">${c.status === 'pending' ? '…' : (c.ok ? 'pass' : 'fail')}</div><div class="l">attempt ${esc(c.value)}</div></div></div>`;
    } else {
      const metric = s === 'slots' && objective() === 'serve' ? 'agg_tps' : 'decode_tps';
      if (meta) meta.innerHTML = `${metric === 'agg_tps' ? 'aggregate' : 'decode'} t/s per <b>${esc(STAGE_FLAG[s])}</b> · chat preset` + (_run.powerCap != null ? ` · cap ${esc(_run.powerCap)} W` : '');
      if (body) body.innerHTML = barsHtml(cands, metric) + `<div class="at-hint" style="margin-top:6px">${esc(cands.filter(c => c.ok === false).map(c => `${c.value}: ${c.error || 'failed'}`).join(' · '))}</div>`;
    }
    setStrip();
  }
  function candRow(stage, value) {
    const list = _run.cands[stage] || (_run.cands[stage] = []);
    let c = list.find(x => String(x.value) === String(value));
    if (!c) { c = { value, status: 'pending' }; list.push(c); }
    return c;
  }
  // A Quality-guard run on the shared stream is not ours: only its start and end are looked at.
  function foreignEvent(msg) {
    const t = msg.type;
    if (t === 'model_start') {
      _foreign = msg.mode === 'quality';
      if (_foreign) { const p = $('atRunPill'); if (p) p.textContent = 'another tool is running'; }
      return _foreign;
    }
    if (!_foreign) return false;
    if (t === 'done') {
      _foreign = false;
      if (_es) { try { _es.close(); } catch (_) {} _es = null; }
      _attached = false; stopElapsed(); busy(false); setPane('Plan');
      const p = $('atRunPill'); if (p) p.textContent = 'running';
    }
    return true;
  }
  function onEvent(msg) {
    if (!_run) newRun(null);
    if (foreignEvent(msg)) return;
    const t = msg.type;
    if (t === 'model_start') {
      if (Array.isArray(msg.stages) && msg.stages.length) _run.order = msg.stages;
      if (msg.power_cap_w != null) _run.powerCap = Number(msg.power_cap_w);
      _run.stages = {}; _run.order.forEach(s => { _run.stages[s] = { status: 'pending', text: '—' }; });
      _run.cands = {}; _run.iters = []; _run.current = null; _run.curEstS = 0;
      renderStepper(); renderStage(); log(`── ${msg.model_id} · ${msg.objective} ──`, 'acc');
    } else if (t === 'facts') {
      _facts[msg.model_id] = msg;
      syncDraft();
      log(`model: ${msg.arch || '?'} · ${msg.n_layer || '?'} layers · ${msg.n_expert > 1 ? msg.n_expert + ' experts' : 'dense'}${msg.mtp_layers ? ' · MTP head' : ''}`, 'dim');
    } else if (t === 'stage_start') {
      _run.current = msg.stage;
      _run.curEstS = msg.est_s || 0;
      _run.cands[msg.stage] = (msg.candidates || []).map(v => ({ value: v, status: 'pending' }));
      _run.stages[msg.stage] = { status: 'live', text: 'running' };
      recomputeEstTotal(msg.stage, _run.curEstS);
      tick();
      renderStepper(); renderStage();
      log(`stage ${stageIndex(msg.stage) + 1} · ${STAGE_NAME[msg.stage]} · ${(msg.candidates || []).join(', ')} · ${durText(msg.est_s || 0)}`);
    } else if (t === 'candidate_start') {
      const c = candRow(msg.stage, msg.value); c.status = 'running';
      _run.stages[msg.stage] = { status: 'live', text: `trying ${msg.value}` };
      renderStepper(); setStrip();
    } else if (t === 'candidate_result') {
      const c = candRow(msg.stage, msg.value);
      Object.assign(c, msg, { status: 'done' });
      _run.loads += 1;
      renderStage();
      const bits = [msg.ok ? 'ok' : (msg.error || 'failed'), msg.ctx != null ? `ctx ${Number(msg.ctx).toLocaleString()}` : '', msg.free_mb != null ? `free ${msg.free_mb} MB` : '',
                    msg.decode_tps != null ? `decode ${fmt(msg.decode_tps)} t/s${rng(msg.decode_spread, 1) ? ` (${rng(msg.decode_spread, 1)}${Array.isArray(msg.passes) ? ` · ${msg.passes.length} passes` : ''})` : ''}` : '', msg.agg_tps != null && msg.agg_tps !== msg.decode_tps ? `agg ${fmt(msg.agg_tps)} t/s` : '',
                    msg.accept != null ? `accept ${Math.round(msg.accept * 100)} %` : '', msg.kl != null ? `KL ${msg.kl}` : ''].filter(Boolean);
      log(`candidate ${msg.value} · ${bits.join(' · ')}`, msg.ok ? '' : 'warn');
    } else if (t === 'stage_done') {
      _run.stages[msg.stage] = { status: msg.choice == null ? 'failed' : 'done', text: msg.choice == null ? (msg.reason || 'failed') : `${msg.choice}` };
      renderStepper(); setStrip();
      log(`stage ${stageIndex(msg.stage) + 1} done · ${msg.choice != null ? msg.choice + ' · ' : ''}${msg.reason || ''} · ${mmss(msg.seconds)} · ${msg.loads || 0} loads`, 'ok');
    } else if (t === 'stage_skipped') {
      _run.stages[msg.stage] = { status: 'skipped', text: SKIP_TEXT[msg.reason] || msg.reason || 'skipped' };
      recomputeEstTotal(_run.current, _run.curEstS);
      tick();
      renderStepper();
      log(`${STAGE_NAME[msg.stage]} skipped · ${SKIP_TEXT[msg.reason] || msg.reason}`, 'dim');
    } else if (t === 'iter_start') {
      log(`iter ${msg.iter} · ${msg.ctx != null ? '-c ' + msg.ctx : '-fitt ' + msg.fitt + ' MB'} · loading…`, 'dim');
    } else if (t === 'iter_result') {
      _run.iters.push(msg);
      if (_run.current === 'context') renderStage();
      log(`iter ${msg.iter} · -fitt ${msg.fitt} → free ${msg.actual_free_mb} / ${msg.total_vram_mb} MB · ctx ${Number(msg.n_ctx_seq || 0).toLocaleString()}`);
    } else if (t === 'iter_failed') {
      log(`iter ${msg.iter} failed · ${msg.error || msg.reason || 'unknown'}`, 'crit');
    } else if (t === 'sentinel_retry') {
      log(`iter ${msg.iter} · bogus memory reading · doubling -fitt ${msg.old_fitt} → ${msg.new_fitt} (${msg.attempt}/${msg.max_attempts})`, 'warn');
    } else if (t === 'perf_mode') {
      perfNote(msg);
      log(`perf mode → ${msg.mode}${msg.ok ? '' : ' (not applied: ' + (msg.error || 'rc=' + msg.rc) + ')'}`, msg.ok ? 'dim' : 'warn');
    } else if (t === 'candidate_rejected') {
      log(`candidate ${msg.value} rejected · ${msg.reason || 'the engine did not start'}`, 'warn');
    } else if (t === 'kv_capacity') {
      _run.kvTokens = msg.tokens; if (_run.current === 'context') renderStage();
      log(`KV cache capacity · ${Number(msg.tokens || 0).toLocaleString()} tokens`, 'dim');
    } else if (t === 'recommendation') {
      _run.kvRec = msg.max_model_len; if (_run.current === 'context') renderStage();
      log(`context length ${Number(msg.max_model_len || 0).toLocaleString()} fits ${Number(msg.kv_tokens || 0).toLocaleString()} KV tokens at ${msg.concurrency}× · ${Math.round((msg.kv_fraction || 1) * 100)} % KV`, 'dim');
    } else if (t === 'rollback_failed') {
      log(`rollback failed · ${msg.error || 'unknown'}`, 'crit');
    } else if (t === 'line') {
      if (msg.text) raw(msg.text);
    } else if (t === 'loading_progress' || t === 'sentinel_seen_update' || t === 'plateau_detected' || t === 'bracket_precision_reached'
               || t === 'non_monotonic_detected' || t === 'cycle_detected') {
      if (t !== 'loading_progress') log(`${t.replace(/_/g, ' ')}${msg.reason ? ' · ' + msg.reason : ''}`, 'dim');
    } else if (t === 'build_start') {
      _multiBuild = true;
      if (window.BUILDPICK) log(BUILDPICK.eventText(msg), 'acc');
    } else if (t === 'model_done') {
      // A run over several builds keeps one result per model and build.
      const key = _multiBuild && msg.build ? `${msg.model_id} · ${msg.build}` : msg.model_id;
      _done[key] = msg; _doneModel = _doneModel || key;
      if (typeof _recordToolRun === 'function') { try { _recordToolRun('autotune', { model_id: msg.model_id, ok: !!msg.ok, run_id: msg.stored_run_id || msg.run_id || '', provider: prov(), agent_id: tagent() || undefined, objective: msg.objective, mode: msg.mode || 'tune', llama_build: msg.llama_build || undefined, build_name: msg.build || undefined, regressed: msg.regressed ?? undefined, ctx_size: (msg.after || {}).ctx, decode_tps: (msg.after || {}).decode_tps, conditions: msg.conditions }); } catch (_) {} }
      log(msg.ok ? `complete · ${(msg.changes || []).length} changes · verify ${(msg.verify || {}).ok ? 'pass' : 'not passed'}` : `stopped · ${msg.stop_reason || 'no result'}`, msg.ok ? 'ok' : 'warn');
    } else if (t === 'done') {
      finish(msg);
    }
  }

  // ── recommendation ──
  const SRC_LABEL = { measured: 'measured', sidecar: 'sidecar', model_card: 'model card', base_model: 'base model' };
  let _rows = [];
  function pct(a, b) { a = Number(a); b = Number(b); return Number.isFinite(a) && Number.isFinite(b) && b ? (a - b) / b * 100 : null; }
  function today() { return new Date().toISOString().slice(0, 10); }
  function restartOn() { const t = $('atRestartAfter'); return !!(t && t.classList.contains('on')); }
  function metaEvidence(s, meta) {
    if (s.source === 'sidecar') return `generation_config.json · ${meta.repo || ''}`;
    if (s.source === 'model_card') return `${meta.repo || ''} model card`;
    return `${meta.base_model || 'base model'} card`;
  }
  function recRows(done, section, meta, overwrite) {
    const rows = (done.changes || []).map(c => ({ ...c, source: c.source || 'measured',
      note: !c.selected && c.noise_pct > 0 && c.gain_pct != null && c.gain_pct < c.noise_pct ? 'within spread' : '' }));
    ((meta && meta.suggestions) || []).forEach(s => {
      const cur = section && section[s.key] != null ? String(section[s.key]) : '';
      const val = String(s.value);
      const curN = Number(cur), valN = Number(val);
      if (cur !== '' && Number.isFinite(curN) && Number.isFinite(valN) ? curN === valN : cur === val) return;
      const byHand = !overwrite && cur !== '';
      rows.push({ key: s.key, current: cur, recommended: val, source: s.source, evidence: metaEvidence(s, meta || {}),
                  selected: !byHand, note: byHand ? 'you set this by hand, left off' : '' });
    });
    return rows;
  }
  function rows() { return _rows; }
  function setMsg(text, cls) { const el = $('atRecMsg'); if (!el) return; el.textContent = text; el.className = 'msg' + (cls ? ' ' + cls : ''); }
  // vLLM Apply writes the server config, which only an admin may do (#1208).
  const isAdmin = () => !!(window._me && window._me.admin_access);
  const applyNeedsAdmin = () => isVllm() && !isAdmin();
  function renderRows() {
    const tb = $('atRecRows'); if (!tb) return;
    tb.innerHTML = _rows.map((r, i) => `<tr class="${r.selected ? '' : 'skip'}"><td class="m-mono">${esc(r.key)}</td><td class="old">${esc(r.current || '—')}</td><td class="new">${esc(r.recommended)}</td><td class="ev"><span class="at-src ${esc(r.source)}">${esc(SRC_LABEL[r.source] || r.source)}</span>${esc(r.evidence || '')}${r.note ? ` <small>· ${esc(r.note)}</small>` : ''}</td><td><button type="button" class="mc-toggle${r.selected ? ' on' : ''}" data-row="${i}"><span class="track"></span></button></td></tr>`).join('');
    const n = _rows.filter(r => r.selected).length;
    const sel = $('atRecSel'); if (sel) sel.textContent = `${n} of ${_rows.length} changes selected`;
    const btn = $('atApplyBtn');
    if (btn) { btn.textContent = `Apply ${n} change${n === 1 ? '' : 's'}${restartOn() ? ' + restart' : ''}`; btn.disabled = !n || applyNeedsAdmin(); }
    const pb = $('atProfileBtn'); if (pb) { pb.textContent = `Save as profile “tuned ${today()}”`; pb.disabled = !n; }
  }
  function toggleRow(i) { const r = _rows[i]; if (!r) return; r.selected = !r.selected; renderRows(); }
  function renderGuard(done) {
    const g = done.guard || {}, v = done.verify || {}, a = done.after || {};
    const item = (dot, k, val, d) => `<div class="g"><div class="k"><span class="at-dot ${dot}"></span>${k}</div><div class="v">${val}</div><div class="d">${d}</div></div>`;
    const host = $('atGuard'); if (!host) return;
    host.innerHTML =
      item(g.kl == null ? '' : (g.pass ? 'ok' : 'crit'), 'Quality guard', g.kl != null ? `KL ${esc(g.kl)} · ${g.pass ? 'pass' : 'fail'}` : 'not needed',
           esc(g.text || 'No lossy KV type was tried.') + ' · Speculative decoding is lossless by construction.')
      + item(v.ok ? (v.warning ? 'warn' : 'ok') : (v.reason ? 'crit' : ''), 'Verify load', v.ok ? `fit · ${fmt(v.free_mb, 0)} MB free under load${a.avg_w != null ? ` · ${fmt(a.avg_w, 0)} W` : ''}` : (v.reason ? 'failed' : 'not run'),
             (v.ok ? `Recommended set loaded once; ${esc(Math.round(v.seconds || 0))} s of traffic at ${esc(Number(a.concurrency || 1))} slot${Number(a.concurrency || 1) === 1 ? '' : 's'}${v.dropped && v.dropped.length ? '; dropped ' + esc(v.dropped.join(', ')) : ''}.` : esc(v.reason || 'Verify needs the bench runtime.')) + (v.ok && v.warning ? ' · ' + esc(v.warning) : ''))
      + item(a.wh_per_ktok != null ? 'ok' : '', 'Energy', a.wh_per_ktok != null ? `${fmt(a.wh_per_ktok, 2)} Wh / 1k tok` : '—',
             a.wh_per_ktok != null ? `Read from the energy module during verify (${esc(a.energy_source || 'psu')}).` : 'No power reading during verify.');
  }
  function renderCmp(done) {
    const a = done.after || {}, b = done.before || {};
    const row = (k, bv, av, unit, f, neutral, bs, as) => {
      const max = Math.max(Number(bv) || 0, Number(av) || 0, 1), g = pct(av, bv), good = g != null && g > 0 && !neutral;
      const tail = g == null ? '' : (good ? `<b>${g >= 0 ? '+' : ''}${Math.round(g)} %</b>` : `<span style="color:var(--fg-dim)">${g >= 0 ? '+' : ''}${Math.round(g)} %</span>`);
      return `<div class="at-cmp-r"><span class="k">${k}</span><div class="bars"><i style="width:${Math.round(100 * (Number(bv) || 0) / max)}%"></i><i class="new" style="width:${Math.round(100 * (Number(av) || 0) / max)}%"></i></div><span class="r">${f(bv)}${rs(bs)} → ${f(av)}${rs(as)}${unit} ${tail}</span></div>`;
    };
    const rs = sp => { const t = rng(sp, 1); return t ? `<small class="rng">${esc(t)}</small>` : ''; };
    const host = $('atCmp'); if (!host) return;
    const noBase = done.mode === 'verify' && !Object.keys(b).length
      ? '<div class="at-hint" style="margin-bottom:8px">The last tune recorded no measurements to compare against, so this verify becomes the baseline for the next one.</div>' : '';
    host.innerHTML = noBase + row('Decode t/s', b.decode_tps, a.decode_tps, '', v => fmt(v, 1), false, b.decode_spread, a.decode_spread) + row('Context', b.ctx, a.ctx, '', v => fmt(v, 0))
      + row(`Aggregate · ${esc(Number(a.concurrency || 1))} req`, b.agg_tps, a.agg_tps, '', v => fmt(v, 0)) + row('Prefill t/s', b.prefill_tps, a.prefill_tps, '', v => fmt(v, 0))
      + row(pd().free === 'free VRAM' ? 'VRAM free' : 'Memory free', b.free_mb, a.free_mb, ' MB', v => fmt(v, 0), true);
  }
  // Done doc → ledger-shaped run for TC.diffRuns.
  function pseudoRun(done) {
    const a = done.after || {}, b = done.before || {};
    return { tool: 'autotune', model_id: done.model_id, run_id: done.stored_run_id || done.run_id, ts: new Date().toISOString(), ok: !!done.ok,
      summary: { decode_tps: a.decode_tps, prefill_tps: a.prefill_tps, agg_tps: a.agg_tps, ctx_size: a.ctx, free_mb: a.free_mb,
        gain_pct: pct(a.decode_tps, b.decode_tps), objective: done.objective, mode: done.mode || 'tune', llama_build: done.llama_build },
      conditions: done.conditions };
  }
  function stamp(ts) {
    const d = new Date(ts); if (isNaN(d.getTime())) return String(ts || '');
    const p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  function clearCond() {
    const card = $('atCondCard'), c = $('atCond'), h = $('atCompareHost'), sel = $('atCompare');
    if (card) card.style.display = 'none';
    if (c) c.innerHTML = '';
    if (h) h.innerHTML = '';
    if (sel) { sel.innerHTML = '<option value="">none</option>'; sel.disabled = false; }
  }
  // Picker options from earlier ledger runs, newest first, without the current run.
  function fillPicker(done, rows) {
    const sel = $('atCompare'); if (!sel) return;
    const own = done.stored_run_id || done.run_id;
    const list = (rows || []).filter(r => r && !(own && r.run_id === own))
      .sort((x, y) => (Date.parse(y.ts || '') || 0) - (Date.parse(x.ts || '') || 0));
    if (!list.length) { sel.innerHTML = '<option value="">no earlier runs</option>'; sel.disabled = true; return; }
    const head = v => (v == null || v === '' || !isFinite(v) ? '—' : Number(v).toFixed(1));
    sel.innerHTML = '<option value="">none</option>' + list.map(r =>
      `<option value="${esc(r.run_id || r.ts || '')}">${esc(stamp(r.ts))} · ${head((r.summary || {}).decode_tps)} t/s</option>`).join('');
    sel.disabled = false;
  }
  // Conditions card: the run's conditions plus a picker of earlier runs to compare with.
  function renderCond(done) {
    const card = $('atCondCard'); if (!card) return;
    clearCond();
    const has = o => !!o && typeof o === 'object' && Object.keys(o).length > 0;
    if (!has(done.before) && !has(done.after)) return;
    card.style.display = '';
    const c = $('atCond'); if (c && window.COND) c.innerHTML = COND.html(done.conditions, { open: true });
    const sel = $('atCompare'); if (sel) sel.disabled = true;
    if (_cmpRows.has(done)) { fillPicker(done, _cmpRows.get(done)); return; }
    const ag = tagent();
    const q = '/api/tools/runs?tool=autotune&model_id=' + encodeURIComponent(done.model_id || '') + (ag ? '&agent_id=' + encodeURIComponent(ag) : '');
    fetch(q).then(r => r.json()).then(d => {
      const rows = d && Array.isArray(d.runs) ? d.runs : [];
      _cmpRows.set(done, rows);
      if (_done[_doneModel] === done) fillPicker(done, rows);
    }).catch(() => {});
  }
  function compareChange(key) {
    const host = $('atCompareHost'); if (!host) return;
    const done = _doneModel ? _done[_doneModel] : null, rows = done ? _cmpRows.get(done) : null;
    const row = key && rows ? rows.find(r => (r.run_id || r.ts) === key) : null;
    const T = window.TC;
    host.innerHTML = row && T && typeof T.diffRuns === 'function' ? T.diffHtml(T.diffRuns(row, pseudoRun(done)), Date.now()) : '';
  }
  // Verify draw vs the cap: over, at (within the agent's tolerance), or under.
  function capReadout(w, cap, over) {
    const state = over ? 'over' : (w > cap ? 'at' : 'under');
    const cls = over ? ' class="neg"' : '';
    const tail = state === 'at' ? ` (${Math.round(w)} W is within the cap's tolerance)` : '';
    return `<b${cls}>${Math.round(w)} W</b> ${state} the ${Math.round(cap)} W cap${tail}`;
  }
  // One chip per finished model; the pane shows the picked one (a batch of several models shares one run).
  function renderDoneModels() {
    const host = $('atDoneModels'); if (!host) return;
    const ids = Object.keys(_done);
    host.style.display = ids.length > 1 ? '' : 'none';
    host.innerHTML = ids.map(id => { const d = _done[id] || {}; const dot = d.regressed ? 'warn' : (d.ok ? 'ok' : 'crit');
      return `<span class="bl-chip${id === _doneModel ? ' on' : ''}" data-model="${esc(id)}" title="${esc(d.ok ? `${(d.changes || []).length} changes` : (d.stop_reason || 'stopped'))}"><span class="at-dot ${dot}"></span>${esc(id)}</span>`; }).join('');
    host.querySelectorAll('.bl-chip').forEach(c => c.addEventListener('click', () => showModel(c.dataset.model)));
  }
  function showModel(mid) {
    if (!_done[mid] || mid === _doneModel) return;
    _doneModel = mid; setMsg('');
    renderDone(_done[mid]);
  }
  function renderDone(done) {
    renderDoneModels();
    const lms = hosted() || done.provider === 'lms' || done.provider === 'vllm';
    const section = lms ? (done.base_config || {}) : (_section[done.model_id] || {}), meta = lms ? null : (_meta[done.model_id] || null);
    const d = lms ? { on: false, overwrite: false } : dimsState().sampling;
    _rows = recRows(done, section, d.on ? meta : null, d.overwrite);
    const b = done.before || {}, a = done.after || {};
    const g = pct(a.decode_tps, b.decode_tps), x = b.ctx && a.ctx ? a.ctx / b.ctx : null;
    const big = $('atRecBig');
    if (big) big.innerHTML = [g != null ? `decode <b${g < 0 ? ' class="neg"' : ''}>${g >= 0 ? '+' : ''}${Math.round(g)} %</b>` : '', x ? `context <b>${x >= 2 ? Math.round(x) : Math.round(x * 100) / 100}×</b>` : '',
                              a.free_mb != null ? `${pd().free === 'free VRAM' ? 'VRAM' : 'memory'} free ${fmt(a.free_mb, 0)} MB` : '',
                              done.power_cap_w != null && a.avg_w != null
                                ? capReadout(a.avg_w, done.power_cap_w, done.over_cap) : ''].filter(Boolean).join(' · ');
    const warn = $('atRecWarn');
    if (warn) {
      if (g != null && g < -3) {
        warn.style.display = '';
        warn.innerHTML = `<b>Slower than your current config</b> — the recommended set measured −${Math.abs(Math.round(g))} % decode. Review the selected rows before applying.`;
      } else {
        warn.style.display = 'none';
        warn.innerHTML = '';
      }
    }
    renderRows();
    // Done-panel chrome is refreshed for every mode, so a verify never inherits a prior tune's numbers.
    const verifyMode = done.mode === 'verify';
    const good = !!done.ok && !done.regressed;
    const doneStages = (done.stages || []).filter(s => s.status === 'done').length;
    const st = $('atDoneStats'); if (st) st.innerHTML = `<b>${esc(doneStages)} stages</b> · ${esc(mmss(done.elapsed_s))} · ${esc(Number(done.loads || 0))} loads`;
    const v = done.verify || {};
    const setName = verifyMode ? 'current config' : 'recommended set';
    const dv = $('atDoneVerify');
    if (dv) dv.innerHTML = v.ok
      ? `verified <b>${esc(Math.round(v.seconds || 0))} s</b> on the ${esc(setName)}${v.dropped && v.dropped.length ? ' · dropped ' + esc(v.dropped.join(', ')) : ''}${v.warning ? ` · <span class="warn">${esc(v.warning)}</span>` : ''}`
      : `<span class="warn">verify ${v.reason ? 'failed: ' + esc(v.reason) : 'not run'}</span>`;
    const pill = $('atDonePill');
    if (pill) {
      pill.textContent = done.regressed ? 'regressed' : (done.ok ? 'complete' : 'stopped');
      pill.classList.toggle('ok', good); pill.classList.toggle('warn', !good); pill.classList.toggle('running', false);
    }
    renderCmp(done);
    renderCond(done);
    const dl = $('atDoneLog'), src = $('atLog'); if (dl && src) dl.innerHTML = src.innerHTML;
    const dm = $('atDoneLogMeta'); if (dm) dm.textContent = `${doneStages} stages · ${Number(done.loads || 0)} loads`;
    const qb = $('atQualityBtn');
    const guardCard = $('atGuard');
    // A verify proposes nothing, so the empty parameter table stays hidden.
    const recTable = $('atRecRows') && $('atRecRows').closest('.at-card-b'), recSel = $('atRecSel');
    if (recTable) recTable.style.display = verifyMode ? 'none' : '';
    if (recSel && verifyMode) recSel.textContent = 'verify only — nothing to apply';
    if (verifyMode) {
      const rb = $('atRetuneBtn'), ab = $('atApplyBtn');
      if (ab) ab.style.display = 'none';
      if (rb) rb.style.display = '';
      if (qb) qb.style.display = 'none';
      if (guardCard) { guardCard.innerHTML = ''; guardCard.style.display = 'none'; }
      if (warn) {
        if (done.regressed) { warn.style.display = ''; warn.innerHTML = `<b>Slower on this llama.cpp build</b> — ${esc(fmt(a.decode_tps))} t/s vs ${esc(fmt(b.decode_tps))} t/s when tuned. Re-tune to find a better set.`; }
        else if (!done.ok) { warn.style.display = ''; warn.innerHTML = `<b>Verify did not complete</b> — ${esc(v.reason || done.stop_reason || 'the load failed')}. The config was not changed.`; }
        else { warn.style.display = 'none'; warn.innerHTML = ''; }
      }
      setMsg(done.ok && !done.regressed
        ? 'Verified on the current build — the stale chip clears on the next card refresh.'
        : 'Current config still applies; nothing was changed.');
      loadStatus().then(syncVerify);
      return;
    }
    if (qb) qb.style.display = !lms && (done.changes || []).some(c => QUALITY_KEYS.has(c.key)) ? '' : 'none';
    if (guardCard) guardCard.style.display = lms ? 'none' : '';
    if (!lms) renderGuard(done);
    setMsg(applyNeedsAdmin() ? 'Applying these flags needs an admin. Copy them for an admin, or an admin can run Auto-Tune and apply.'
      : isVllm() || done.provider === 'vllm' ? 'Apply writes these flags into the vLLM service file on this host; Restart server after apply restarts it with them.'
      : lms ? 'Apply keeps these load options for this model on this host and reloads it with them.'
      : `Previous config will be kept as profile “before tune ${today()}” for one-click revert.`);
  }
  function selectedRows() { return _rows.filter(r => r.selected); }
  async function postJson(url, body, method) {
    const r = await fetch(url, { method: method || 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    let j = null; try { j = await r.json(); } catch (_) {}
    if (!r.ok || !j || j.ok === false) throw new Error((j && j.error) || `HTTP ${r.status}`);
    return j;
  }
  function putJson(url, body) { return postJson(url, body, 'PUT'); }
  async function readConfig(mid) {
    const cfg = await fetch('/api/llm/config').then(r => r.json());
    if (!cfg || typeof cfg !== 'object' || !cfg[mid] || typeof cfg[mid] !== 'object') throw new Error(`config unavailable for ${mid}`);
    return cfg;
  }
  async function apply() {
    const mid = _doneModel, sel = selectedRows();
    if (!mid || !sel.length) { setMsg('Nothing selected.'); return { ok: false, step: 'nothing selected' }; }
    const restart = restartOn(), enc = encodeURIComponent(mid);
    if (applyNeedsAdmin()) { setMsg('Applying these flags needs an admin.', 'crit'); return { ok: false, step: 'admin role required' }; }
    const btn = $('atApplyBtn'); if (btn) btn.disabled = true;
    let step = 'read config';
    if (isVllm()) {
      try {
        step = 'read server config';
        const cur = await fetch(tq('/api/vllm/server/svcconfig')).then(r => r.json());
        if (!cur || !cur.ok) throw new Error((cur && cur.error) || 'server config unavailable');
        step = 'write server config';
        await postJson(tq('/api/vllm/server/svcconfig'), { binary: cur.binary, args: vllmArgsWith(cur.args || [], sel), restart });
        setMsg(`Applied ${sel.length} change${sel.length === 1 ? '' : 's'}${restart ? ' and restarted the vLLM server' : ' — they take effect on the next restart'}. Revert from Server config on the vLLM tab.`, 'ok');
        if (typeof fetchVllmMetrics === 'function') { try { fetchVllmMetrics(); } catch (_) {} }
        return { ok: true };
      } catch (e) {
        setMsg(`Stopped at “${step}”: ${e && e.message ? e.message : e}. Nothing after that step was attempted.`, 'crit');
        if (btn) btn.disabled = false;
        return { ok: false, step };
      }
    }
    if (isLms()) {
      const config = {};
      sel.forEach(r => { config[r.key] = r.value !== undefined ? r.value : r.recommended; });
      try {
        step = 'save load preferences';
        await putJson(tq('/api/lmstudio/load-prefs'), { model: mid, config, note: `tuned ${today()}` });
        if (restart) { step = 'reload model'; await postJson(tq('/api/lmstudio/load'), { model: mid, reload: true, ...config }); }
        setMsg(`Applied ${sel.length} change${sel.length === 1 ? '' : 's'}${restart ? ' and reloaded the model' : ' — they take effect on the next load from this dashboard'}. Remove them from the model's ⋯ menu on the LM Studio tab.`, 'ok');
        if (typeof fetchLMStudioMetrics === 'function') { try { fetchLMStudioMetrics(); } catch (_) {} }
        return { ok: true };
      } catch (e) {
        setMsg(`Stopped at “${step}”: ${e && e.message ? e.message : e}. Nothing after that step was attempted.`, 'crit');
        if (btn) btn.disabled = false;
        return { ok: false, step };
      }
    }
    try {
      const cfg = await readConfig(mid);
      const section = { ...cfg[mid] };
      step = 'save before-profile';
      await postJson(`/api/llm/profiles/${enc}/save`, { name: `before tune ${today()}`, values: section });
      sel.forEach(r => { section[r.key] = r.recommended; });
      delete cfg.__DEFAULTS__; cfg[mid] = section;
      step = 'write config';
      await postJson('/api/llm/config', cfg);
      _section[mid] = section;
      if (typeof _syncActiveProfile === 'function') { step = 'sync active profile'; await _syncActiveProfile(mid, section); }
      if (restart) { step = 'restart server'; await postJson('/api/llm/server/restart', {}); }
      setMsg(`Applied ${sel.length} change${sel.length === 1 ? '' : 's'}${restart ? ' and restarted llama-server' : ''}. Revert = activate profile “before tune ${today()}”.`, 'ok');
      if (typeof refreshLLMTab === 'function') { try { refreshLLMTab(); } catch (_) {} }
      return { ok: true };
    } catch (e) {
      setMsg(`Stopped at “${step}”: ${e && e.message ? e.message : e}. Nothing after that step was attempted.`, 'crit');
      if (btn) btn.disabled = false;
      return { ok: false, step };
    }
  }
  async function saveProfile() {
    const mid = _doneModel, sel = selectedRows();
    if (!mid || !sel.length) return;
    try {
      const cfg = await readConfig(mid);
      const section = { ...cfg[mid] };
      sel.forEach(r => { section[r.key] = r.recommended; });
      await postJson(`/api/llm/profiles/${encodeURIComponent(mid)}/save`, { name: `tuned ${today()}`, values: section, make_active: false });
      setMsg(`Saved profile “tuned ${today()}” (not activated).`, 'ok');
    } catch (e) { setMsg('Profile save failed: ' + (e && e.message ? e.message : e), 'crit'); }
  }
  function argsText(list) { return (list || []).map(r => (r.recommended === true || r.recommended === 'true') ? `--${r.key}` : `--${r.key} ${r.recommended}`).join(' '); }
  // Rewrites ExecStart flag rows for the selected vLLM recommendations (both --flag v and --flag=v forms).
  const VLLM_ALIASES = { '--speculative-config': ['-sc'], '--enable-prefix-caching': ['--no-enable-prefix-caching'] };
  const VLLM_LIST_FLAGS = ['--api-key', '--served-model-name', '--lora-modules', '--logits-processors', '--ignore-patterns',
    '--collect-detailed-traces', '--cudagraph-capture-sizes', '--allowed-media-domains', '--masked-token-ids',
    '--numa-bind-nodes', '--numa-bind-cpus', '--device-ids', '--cpu-offload-params', '--offload-params',
    '--lora-target-modules', '--kv-cache-dtype-skip-layers'];
  // The flag at the end of rows that would take one more bare value, or null.
  function vllmListOwner(rows) {
    let bare = 0;
    for (let i = rows.length - 1; i >= 0; i--) {
      const flag = String(rows[i].flag || '');
      if (flag.startsWith('-') && flag.includes('=')) return null;
      if (flag.startsWith('-')) return bare || VLLM_LIST_FLAGS.includes(flag.replace(/_/g, '-')) ? flag : null;
      bare++;
    }
    return null;
  }
  // True when flag is an abbreviation or a dotted form of one of names.
  function vllmOverrides(flag, names) {
    const [base, ...rest] = flag.split('.');
    return (base.length > 2 && base.startsWith('--') && names.some(n => n !== base && n.startsWith(base)))
      || (rest.length > 0 && names.includes(base));
  }
  // Existing flags change in place, new ones go first, empty values drop the flag.
  // Throws when that would move a bare row to another flag, or when another spelling of the flag would win.
  function vllmArgsWith(args, rows) {
    const wanted = rows.map(r => {
      const v = r.value !== undefined ? r.value : r.recommended;
      let row = null;
      if (v !== null && v !== undefined && v !== '') {
        row = r.flag === '--enable-prefix-caching'
          ? { flag: (v === true || v === 'true') ? '--enable-prefix-caching' : '--no-enable-prefix-caching', value: null, bool: true }
          : { flag: r.flag, value: typeof v === 'object' ? JSON.stringify(v) : String(v), bool: false };
      }
      return { names: [r.flag, ...(VLLM_ALIASES[r.flag] || [])], row, seen: false };
    });
    // Splits a row whose flag has its value after "=" and also carries the next token.
    const list = (args || []).flatMap(a => (/^-[^=]*=/.test(String(a.flag || '')) && !a.bool && a.value !== null && a.value !== undefined && a.value !== '')
      ? [{ flag: a.flag, value: null, bool: true }, { flag: String(a.value), value: null, bool: true }] : [a]);
    const out = [];
    let dropped = null;
    list.forEach(a => {
      const flag = String(a.flag || ''), written = flag.split('=')[0], name = written.replace(/_/g, '-');
      const beaten = flag.startsWith('-') && wanted.find(x => vllmOverrides(name, x.names));
      if (beaten) throw new Error(`the start command also has ${written}, which vLLM uses instead of ${beaten.names[0]}; edit the service file by hand`);
      const w = wanted.find(x => x.names.includes(name));
      if (w && !w.row) { dropped = flag; return; }
      const owner = dropped && !flag.startsWith('-') ? vllmListOwner(out) : null;
      if (owner) throw new Error(`removing ${dropped} would make ${flag} a value of ${owner}; edit the service file by hand`);
      if (w) w.seen = true;
      out.push(w ? { ...w.row } : a);
      dropped = null;
    });
    return wanted.filter(w => w.row && !w.seen).map(w => w.row).concat(out);
  }
  async function copyArgs() {
    const text = argsText(selectedRows());
    try { await navigator.clipboard.writeText(text); setMsg('Copied: ' + text, 'ok'); }
    catch (_) { _themedPrompt({ title: 'Copy the llama-server args', value: text, maxLength: 20000, confirmLabel: 'Close' }); }
  }
  function exportReport() {
    const doc = _done[_doneModel]; if (!doc) return;
    const name = String(_doneModel || 'model').replace(/[^A-Za-z0-9_.-]/g, '_');
    const blob = new Blob([JSON.stringify({ ...doc, rows: _rows }, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `autotune-${name}-${today()}.json`;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
  }

  // ── batch (#891) ──
  function batchActive() { return !!(_batch && (_batch.status === 'queued' || _batch.status === 'running')); }
  async function loadBatchHosts() {
    let r = null;
    try { r = await fetch('/api/llm/autotune/batch-hosts').then(x => x.json()); } catch (_) { r = null; }
    _batchHosts = (r && r.ok && r.hosts) || [];
    renderBatchHosts();
    const hint = $('atBatchHint');
    if (hint && r && !r.ok) hint.textContent = 'Host list unavailable: ' + (r.error || 'unknown error');
  }
  function renderBatchHosts() {
    const host = $('atBatchHosts'); if (!host) return;
    const keep = new Set(batchItems().map(i => i.agent_id + '\n' + i.model_id));
    host.innerHTML = '';
    if (!_batchHosts.length) { host.innerHTML = '<div class="at-hint">No llama hosts registered.</div>'; syncBatchCount(); return; }
    _batchHosts.forEach(h => {
      const head = document.createElement('div'); head.className = 'at-bhost';
      const tag = !h.online ? 'offline' : h.busy ? 'busy' : (h.models.length ? '' : 'no models');
      head.innerHTML = `<b>${esc(h.hostname)}</b>${tag ? `<span class="at-tag">${esc(tag)}</span>` : ''}`;
      host.appendChild(head);
      if (!h.online) return;
      h.models.forEach(m => {
        const on = keep.has(h.agent_id + '\n' + m);
        const lab = document.createElement('label'); lab.className = 'at-check';
        lab.innerHTML = `<button type="button" class="mc-toggle${on ? ' on' : ''}" data-batch-agent="${esc(h.agent_id)}" data-batch-model="${esc(m)}"><span class="track"></span></button><b>${esc(m)}</b>`;
        host.appendChild(lab);
      });
    });
    syncBatchCount();
  }
  function batchItems() {
    return [...document.querySelectorAll('#atBatchHosts .mc-toggle.on[data-batch-agent]')]
      .map(b => ({ agent_id: b.dataset.batchAgent, model_id: b.dataset.batchModel }));
  }
  function syncBatchCount() { const c = $('atBatchCount'); if (c) c.textContent = `${batchItems().length} queued`; }
  // "HH:MM" → the next unix time that clock reads; null when blank or malformed.
  function batchStartAt(text, nowMs) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(text || '').trim());
    if (!m) return null;
    const h = Number(m[1]), mi = Number(m[2]);
    if (h > 23 || mi > 59) return null;
    const d = new Date(nowMs != null ? nowMs : Date.now());
    d.setHours(h, mi, 0, 0);
    if (d.getTime() <= (nowMs != null ? nowMs : Date.now())) d.setDate(d.getDate() + 1);
    return Math.round(d.getTime() / 1000);
  }
  async function startBatch() {
    const items = batchItems();
    if (!items.length) { _toastErr('Queue at least one host · model.'); return; }
    const dims = dimsState();
    const problem = dimsProblem(dims);
    if (problem) { _toastErr(problem); return; }
    fillDimDefaults(dims);
    const quiet = objective() === 'quiet', cap = capValue();
    if (quiet && (cap == null || cap < 20 || cap > 5000)) { _toastErr('Quiet needs a power cap between 20 and 5000 W.'); return; }
    const body = { items, objective: objective(), dims, budget_min: Math.round(num('atBatchBudget', 480)),
                   start_at: batchStartAt(($('atBatchAt') || {}).value), restart: restartOn(), ...(quiet ? { power_cap_w: cap } : {}) };
    let r;
    try { r = await fetch('/api/llm/autotune/batch', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).then(x => x.json()); }
    catch (e) { _toastErr('Batch request failed: ' + (e && e.message ? e.message : e)); return; }
    if (!r || !r.ok || !r.batch) { _toastErr((r && r.error) || 'Failed to start the batch'); return; }
    adoptBatch(r.batch);
    log(`batch ${r.batch.id} · ${items.length} item${items.length === 1 ? '' : 's'} · ${body.budget_min} min`, 'dim');
  }
  function adoptBatch(b) {
    _batch = b;
    try { sessionStorage.setItem('at.batch', b.id); } catch (_) {}
    setPane('Batch');
    batchBusy(true);
    renderBatch();
    startBatchPoll();
  }
  function batchBusy(on) {
    const start = $('atBatchStartBtn'), cancel = $('atBatchCancelBtn');
    if (start) start.disabled = on;
    if (cancel) cancel.style.display = on ? '' : 'none';
    busy(_busyOn);
  }
  async function resumeBatch() {
    let id = null;
    try { id = sessionStorage.getItem('at.batch'); } catch (_) { id = null; }
    let b = null;
    if (id) {
      try { const r = await fetch('/api/llm/autotune/batch/' + encodeURIComponent(id)).then(x => x.json()); b = r && r.ok ? r.batch : null; } catch (_) { b = null; }
    }
    if (!b) {
      try { const r = await fetch('/api/llm/autotune/batches?limit=1').then(x => x.json()); const top = r && r.ok && r.batches && r.batches[0]; b = top && (top.status === 'queued' || top.status === 'running') ? top : null; } catch (_) { b = null; }
    }
    if (!b) { try { sessionStorage.removeItem('at.batch'); } catch (_) {} return; }
    if (b.status === 'queued' || b.status === 'running') { adoptBatch(b); return; }
    _batch = b; renderBatch(); finishBatch();
    setPane('Batch');
  }
  function stopBatchPoll() { if (_batchPoll) { clearInterval(_batchPoll); _batchPoll = null; } }
  function startBatchPoll() { stopBatchPoll(); _batchPoll = setInterval(batchTick, BATCH_POLL_MS); }
  async function batchTick() {
    if (!_batch) { stopBatchPoll(); return; }
    let r = null;
    try { r = await fetch('/api/llm/autotune/batch/' + encodeURIComponent(_batch.id)).then(x => x.json()); } catch (_) { return; }
    if (!r || !r.ok || !r.batch) { stopBatchPoll(); _batch = null; finishBatch(); log('batch lost', 'warn'); setPane('Plan'); return; }
    _batch = r.batch;
    renderBatch();
    if (!batchActive()) finishBatch();
  }
  function finishBatch() {
    stopBatchPoll();
    try { sessionStorage.removeItem('at.batch'); } catch (_) {}
    batchBusy(false);
    loadStatus().then(() => syncVerify()); loadBatchHosts();
  }
  function batchGain(g) { if (g == null || !Number.isFinite(Number(g))) return '—'; const r = Math.round(Number(g)); return (r >= 0 ? '+' : '−') + Math.abs(r) + ' %'; }
  function batchCtx(c) { const n = Number(c); return Number.isFinite(n) && n > 0 ? n.toLocaleString() : '—'; }
  function batchWhen(ts) { return ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : ''; }
  // Strip line per batch state: start time while queued, elapsed vs budget while running, time taken when over.
  function batchStripText(b, finished, nowS) {
    const items = b.items || [], n = `${finished} / ${items.length} finished · ${b.objective}`;
    if (b.status === 'queued') return `starts at ${batchWhen(b.start_at)} · ${items.length} item${items.length === 1 ? '' : 's'} · budget ${b.budget_min} min`;
    const started = Number(b.started) || nowS;
    if (b.status === 'running') {
      const el = Math.max(0, Math.round((nowS - started) / 60));
      return `${n} · ${el} min of ${b.budget_min} elapsed · ends by ≈ ${batchWhen(started + b.budget_min * 60)}`;
    }
    const took = Math.max(0, Math.round(((Number(b.finished) || nowS) - started) / 60));
    return `${n} · took ${took} min of ${b.budget_min}`;
  }
  function renderBatch() {
    const b = _batch; if (!b) return;
    const pill = $('atBatchPill');
    if (pill) {
      pill.textContent = b.status === 'done' ? 'complete' : b.status;
      pill.className = 'bench-status-pill ' + (b.status === 'done' ? 'ok' : (b.status === 'failed' || b.status === 'cancelled') ? 'err' : 'running');
    }
    const items = b.items || [], finished = items.filter(i => ['done', 'skipped', 'failed', 'cancelled'].includes(i.status)).length;
    const strip = $('atBatchStrip');
    if (strip) strip.textContent = batchStripText(b, finished, Date.now() / 1000);
    const meta = $('atBatchMeta'); if (meta) meta.textContent = b.id ? `batch ${b.id}` : '';
    const cur = items.find(i => i.status === 'running');
    const wb = $('atBatchWatchBtn'); if (wb) wb.style.display = cur && !running() ? '' : 'none';
    const rows = $('atBatchRows');
    if (rows) rows.innerHTML = items.map(i => {
      const cls = i.status === 'done' ? 'ok' : i.status === 'running' ? 'running' : (i.status === 'failed' ? 'err' : '');
      return `<tr><td>${esc(i.hostname)}</td><td>${esc(i.model_id)}</td><td><span class="bench-status-pill ${cls}">${esc(i.status)}</span></td>`
        + `<td class="num">${esc(batchGain(i.gain_pct) + (typeof i.spread_pct === 'number' ? ` ±${Math.round(i.spread_pct / 2)} %` : ''))}</td><td class="num">${esc(batchCtx(i.ctx))}</td>`
        + `<td>${i.status === 'done' ? (i.applied ? 'applied' : 'not applied') : '—'}</td><td class="note" title="${esc(i.note || '')}">${esc(i.note || '')}</td></tr>`;
    }).join('');
    const sum = $('atBatchSummary');
    if (sum) {
      const s = b.summary;
      sum.style.display = s || b.error ? '' : 'none';
      sum.innerHTML = s ? `<b>${esc(s.title)}</b><span class="d">${esc(s.body || '').replace(/\n/g, '<br>')}</span>` : (b.error ? `<b>Batch failed</b><span class="d">${esc(b.error)}</span>` : '');
    }
  }
  function batchWatch() {
    const cur = _batch && (_batch.items || []).find(i => i.status === 'running');
    if (!cur || running()) return;
    _attached = true;
    newRun(null);
    setPane('Run');
    busy(true);
    log(`watching ${cur.hostname} · ${cur.model_id}`, 'dim');
    openStream(cur.agent_id);
  }
  async function cancelBatch() {
    if (!_batch) return;
    try {
      const r = await fetch('/api/llm/autotune/batch/' + encodeURIComponent(_batch.id) + '/cancel', { method: 'POST' }).then(x => x.json());
      if (!r || !r.ok) { _toastErr((r && r.error) || 'Cancel failed'); return; }
      log(r.status === 'cancelled' ? 'batch cancelled' : 'batch stops after the current item', 'warn');
      batchTick();
    } catch (e) { _toastErr('Cancel failed: ' + (e && e.message ? e.message : e)); }
  }

  window.AT = { onOpen, run, verify, retune, checkQuality, cancel, detach, again, stopServer, installRuntime, showModel, running, downloadDraft, startBatch, cancelBatch, batchWatch, batchActive, batchStartAt, dimsState, objective, setObjective, applyQuietDefaults, planRows, estimateText, onEvent,
                state: () => ({ run: _run, done: _done, doneModel: _doneModel, meta: _meta, section: _section, pre: _pre }),
                renderDone, recRows, rows, toggleRow, apply, saveProfile, copyArgs, exportReport, argsText, vllmArgsWith,
                compareChange, _debugDone: (done) => { _done[done.model_id] = done; _doneModel = done.model_id; renderDone(done); },
                _debugSetStart: (ts) => { if (_run) { _run.startTs = ts; tick(); } } };
})();
