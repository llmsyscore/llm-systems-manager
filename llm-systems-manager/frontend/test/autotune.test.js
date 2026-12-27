// #880: Autotune module — dims state, plan card, estimate, stream plumbing, stepper.
import { describe, it, expect, vi } from 'vitest';
import { srcFile, runHarness, flush, QUEUE_SLOT_STUB, TOOLS_GATE_SRC, TOOLS_GATE_BODY, toolsGateFeed, fnSrc, blockSrc } from './helpers/harness.js';

const INDEX = srcFile('index.html');
// The real module markup, so ids and classes cannot drift from index.html.
const BODY = INDEX.slice(INDEX.indexOf('<div id="toolsModAt"'), INDEX.indexOf('<!-- /toolsModAt -->'));

const PRE = {
  ok: true, busy: false, unit_active: false, cores: { physical: 16, logical: 32 }, perplexity: true,
  runtime: { ok: true }, drafts: [{ repo: 'unsloth/Qwen3-0.6B-GGUF', file: 'Qwen3-0.6B-Q8_0.gguf', path: '/h/a.gguf', size: 7e8 }],
  sizes: { 'org/big:Q4': 90e9, 'org/m:Q4': 18e9 }, vram_total_mb: 32768, ram_total_mb: 32768,
  drafts_for: { 'org/m:Q4': null, 'org/big:Q4': { repo: 'unsloth/Qwen3-0.6B-GGUF', file: 'Qwen3-0.6B-Q8_0.gguf', size: 7e8 } },
};

// foundation.js declares `let layout` at top level, so window.layout is undefined;
// its own source string reproduces that classic-script scope.
const LAYOUT = `
  let layout = {}; window.__layout = () => layout; window.saveLayout = function () {};
`;

const STUBS = `
  window.TC = { esc: (s) => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])) };
  window.SG = { open: (opts) => { window.__sse = opts; return { close() { window.__closed = true; } }; } };
  window.toolsSyncRunDot = function () {};
  window.openAgentSse = async () => { const s = { close() { s.closed = true; } }; window.__dl = s; return s; };
  window.__alerts = [];
  window._toastErr = function (m) { window.__alerts.push(String(m)); };
  window._me = { admin_access: true };
  window.__fetches = [];
  window.__syncCalls = [];
  window._syncActiveProfile = function (mid, values) { window.__syncCalls.push([mid, values, window.__fetches.length]); return Promise.resolve(); };
  window.__pre = ${JSON.stringify(PRE)};
  window.toolsOpenTool = function (id, m, o) { window.__opened = [id, m, o]; };
  window._recordToolRun = function (tool, data) {
    fetch('/api/tools/runs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tool, ...data }) }).catch(() => {});
  };
  window.fetch = function (url, opts) {
    window.__fetches.push([String(url), opts]);
    const u = String(url);
    const body = u.startsWith('/api/llm/autotune/preflight') ? window.__pre
      : u.startsWith('/api/llm/autotune/status') ? (window.__status || { ok: true, items: [] })
      : u.startsWith('/api/benchmark/models') ? { models: ['org/m:Q4', 'org/big:Q4'] }
      : u.startsWith('/api/tools/runs') ? { runs: [{ tool: 'autotune', model_id: 'org/m:Q4', ok: true, ts: '2026-08-28T10:00:00Z', summary: { objective: 'fit', ctx_size: 32768, n_expert: 128 } }], latest: {} }
      : u.startsWith('/api/llama-state') ? { state: window.__llamaState || 'stopped' }
      : u.startsWith('/api/llm/config') && !(opts && opts.method) ? { __DEFAULTS__: {}, 'org/m:Q4': { 'ctx-size': '32768', threads: '32', temperature: '0.8' } }
      : u.startsWith('/api/llm/model-meta') ? { repo: 'org/m', base_model: 'org/base', suggestions: [{ key: 'temperature', value: 0.7, source: 'sidecar' }, { key: 'top-p', value: 0.8, source: 'model_card' }, { key: 'min-p', value: 0, source: 'base_model' }] }
      : (u.startsWith('/api/llm/builds') && window.__builds) ? { ok: true, builds: window.__builds }
      : u.startsWith('/api/llm/autotune/run') ? (window.__runAnswer || window.__runReply || { ok: true, run_id: 'r1' })
      : (u === '/api/llm/config' && opts && opts.method === 'POST') ? (window.__failConfig ? { ok: false, error: 'boom' } : { ok: true })
      : u.startsWith('/api/energy/host-peak') ? (window.__peak || { ok: true, peak_w: 312.4, hours: 21, peak_active_w: 300.2, active_hours: 12 })
      : u.startsWith('/api/vllm/server/svcconfig') && !(opts && opts.method) ? (window.__svc || { ok: true, binary: '/opt/vllm/venv/bin/vllm serve org/model-8b', args: [{ flag: '--host', value: '127.0.0.1', bool: false }, { flag: '--max-model-len=8192', value: null, bool: true }, { flag: '--enable-prefix-caching', value: null, bool: true }] })
      : u.startsWith('/api/llm/draft-candidates') ? (window.__draft || { ok: true, candidate: { repo: 'unsloth/Qwen3-0.6B-GGUF', file: 'Qwen3-0.6B-Q4_K_M.gguf', size_bytes: 420e6, params_b: 0.6 }, reason: 'smallest instruct GGUF at ≤ 25 % of the target' })
      : { ok: true };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  };
`;

function boot(bootstrap = '') {
  return runHarness({ sources: [LAYOUT, STUBS, srcFile('js/lib/spread.js'), srcFile('js/autotune.js')], bodyHtml: BODY, bootstrap });
}

async function opened() {
  const win = boot();
  win.AT.onOpen('org/m:Q4');
  for (let i = 0; i < 6; i++) await flush();
  return win;
}

// Same module with the shared run gate wired in (#888).
async function openedGated(bootstrap = '') {
  const win = runHarness({ sources: [LAYOUT, STUBS, QUEUE_SLOT_STUB, srcFile('js/autotune.js')],
                           bodyHtml: BODY, bootstrap });
  win.AT.onOpen('org/m:Q4');
  for (let i = 0; i < 6; i++) await flush();
  return win;
}

describe('AT rail', () => {
  it('reads the dimension state from the DOM with defaults', () => {
    const win = boot();
    const d = win.AT.dimsState();
    expect(d.context).toEqual({ on: true, target_mb: 1024, tolerance_mb: 50, custom_args: [] });
    expect(d.kv.candidates).toEqual(['f16', 'q8_0', 'q4_0']);
    expect(d.slots).toEqual({ on: true, candidates: [1, 2, 4, 8], min_ctx_per_slot: 32768 });
    expect(d.spec.types).toEqual(['auto']);
    expect(d.sampling).toEqual({ on: true, overwrite: false });
  });

  it('seeds thread chips from the physical core count and tags models', async () => {
    const win = await opened();
    const chips = [...win.document.querySelectorAll('#atThreadChips .bl-chip')].map(c => c.dataset.v);
    expect(chips).toEqual(['8', '12', '16', '32']);
    expect(win.AT.dimsState().threads.candidates).toEqual([8, 12, 16]);
    const list = win.document.getElementById('atModelList');
    expect(list.querySelectorAll('.mc-toggle[data-model]').length).toBe(2);
    expect(list.textContent).toContain('MoE · 128 experts');
    expect(list.textContent).toContain('no fit');
    expect(win.document.getElementById('atDraftSel').options.length).toBe(2);   // the cached Qwen draft is another family
    expect(win.document.getElementById('atPrevTune').textContent).toContain('2026-08-28');
  });

  it('objective persists and the MoE row follows the primary model', async () => {
    const win = await opened();
    win.document.querySelector('#atObjSeg [data-obj="serve"]').click();
    expect(win.AT.objective()).toBe('serve');
    expect(win.layout).toBeUndefined();                // real scope: `let layout`, not a window prop
    expect(win.__layout().atObjective).toBe('serve');
    const moe = win.document.querySelector('.at-dim[data-dim="moe"]');
    expect(moe.style.display).toBe('');            // MoE fact from the ledger → shown
    win.document.querySelector('#atModelList .mc-toggle[data-model="org/big:Q4"]').click();
    win.document.querySelector('#atModelList .mc-toggle[data-model="org/m:Q4"]').click();
    expect(moe.style.display).toBe('');            // unknown model (no fact yet) → still shown
    expect(win.AT.planRows('balanced', win.AT.dimsState(), win.__pre, { n_expert: 0 }).find(r => r.stage === 'moe').on).toBe(false);
  });

  it('opens with one preflight fetch and re-reads it after a stop', async () => {
    const win = await opened();
    const pre = () => win.__fetches.filter(([u]) => u.startsWith('/api/llm/autotune/preflight')).length;
    expect(pre()).toBe(1);
    await win.AT.stopServer();
    expect(pre()).toBe(2);                             // stopServer must not reuse the open-time doc
  });

  it('builds the plan rows and the estimate', () => {
    const win = boot();
    const rows = win.AT.planRows('balanced', win.AT.dimsState(), PRE, { n_expert: 128 });
    expect(rows.map(r => r.stage)).toEqual(['context', 'kv', 'moe', 'threads', 'spec', 'slots', 'sampling', 'verify']);
    expect(rows[1].flag).toBe('-ctk -ctv');
    expect(rows.every(r => r.est_s > 0)).toBe(true);
    const off = win.AT.planRows('fit', { ...win.AT.dimsState(), kv: { on: false } }, PRE, { n_expert: 0 });
    expect(off.find(r => r.stage === 'kv').on).toBe(false);
    expect(off.find(r => r.stage === 'moe').on).toBe(false);   // dense model
    expect(win.AT.estimateText(rows)).toMatch(/~\d+ min/);
    const noRt = win.AT.planRows('balanced', win.AT.dimsState(), { ...PRE, runtime: { ok: false } }, {});
    expect(noRt.find(r => r.stage === 'threads').desc).toContain('runtime');
  });
});

describe('AT run + stream', () => {
  it('posts the v2 body and switches to the running pane', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const post = win.__fetches.find(f => f[0] === '/api/llm/autotune/run');
    const body = JSON.parse(post[1].body);
    expect(body.objective).toBe('balanced');
    expect(body.model_ids).toEqual(['org/m:Q4']);
    expect(body.dims.kv.candidates).toEqual(['f16', 'q8_0', 'q4_0']);
    expect(body.budget_min).toBe(120);
    expect(win.__sse.url).toBe('/api/llm/autotune/stream');
    expect(win.AT.running()).toBe(true);
    expect(win.document.getElementById('atPaneRun').style.display).toBe('');
    expect(win.document.getElementById('atCancelBtn').style.display).toBe('');
  });

  it('drives the stepper from the event stream', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'balanced', stages: ['context', 'kv', 'moe', 'threads', 'spec', 'slots', 'sampling', 'verify'] });
    const steps = () => [...win.document.querySelectorAll('#atStepper .at-step')];
    expect(steps().length).toBe(8);
    ev({ type: 'stage_start', stage: 'context', candidates: ['baseline', '-fitt 1024'], est_s: 300 });
    expect(steps()[0].classList.contains('live')).toBe(true);
    ev({ type: 'iter_result', iter: 1, fitt: 1024, n_ctx_seq: 65536, actual_free_mb: 1012, total_vram_mb: 32768 });
    expect(win.document.getElementById('atStageBody').innerHTML).toContain('at-gauge');
    ev({ type: 'stage_done', stage: 'context', choice: '65536', reason: 'converged', seconds: 351, loads: 5 });
    expect(steps()[0].classList.contains('done')).toBe(true);
    expect(steps()[0].textContent).toContain('65536');
    ev({ type: 'stage_start', stage: 'kv', candidates: ['q8_0', 'q4_0'], est_s: 200 });
    ev({ type: 'candidate_result', stage: 'kv', value: 'q8_0', ok: true, ctx: 131072, kl: 0.006, guard_pass: true });
    expect(win.document.getElementById('atStageBody').innerHTML).toContain('0.006');
    ev({ type: 'stage_skipped', stage: 'moe', reason: 'fits' });
    expect(steps()[2].classList.contains('skipped')).toBe(true);
    ev({ type: 'stage_start', stage: 'threads', candidates: [8, 12, 16], est_s: 90 });
    ev({ type: 'candidate_result', stage: 'threads', value: 8, ok: true, decode_tps: 100 });
    ev({ type: 'candidate_result', stage: 'threads', value: 12, ok: false, error: 'OOM' });
    const bars = win.document.querySelectorAll('#atStageBody .at-bar');
    expect(bars.length).toBe(3);
    expect(bars[1].classList.contains('fail')).toBe(true);
    expect(bars[2].classList.contains('pend')).toBe(true);
    expect(win.document.getElementById('atStripStage').textContent).toMatch(/stage 4 \/ 8/);
    ev({ type: 'done', ok: true });
    expect(win.__closed).toBe(true);
    expect(win.AT.running()).toBe(false);
  });

  it('shows the candidate spread in the bar, the log, the recommendation note and the compare row', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'balanced', stages: ['threads', 'verify'] });
    ev({ type: 'stage_start', stage: 'threads', candidates: [8, 12], est_s: 90 });
    ev({ type: 'candidate_start', stage: 'threads', value: 12 });
    ev({ type: 'candidate_result', stage: 'threads', value: 12, ok: true, decode_tps: 41.2,
         decode_spread: { n: 3, min: 40.1, p25: 40.5, p50: 41.2, p75: 41.6, max: 42.0 }, spread_pct: 4.6, passes: [{}, {}, {}] });
    expect(win.document.getElementById('atStageBody').textContent).toContain('41.2 (40.1–42.0)');
    expect(win.document.getElementById('atLog').textContent).toContain('decode 41.2 t/s (40.1–42.0 · 3 passes)');
    ev({ type: 'candidate_result', stage: 'threads', value: 8, ok: true, decode_tps: 39.5 });
    expect(win.document.getElementById('atLog').textContent).toContain('decode 39.5 t/s');
    expect(win.document.getElementById('atLog').textContent).not.toContain('decode 39.5 t/s (');
    ev({ type: 'model_done', ok: true, objective: 'balanced', verify: { ok: true }, stages: [],
         before: { decode_tps: 40, decode_spread: { n: 3, min: 39.0, p25: 39.5, p50: 40, p75: 40.5, max: 41.0 } },
         after: { decode_tps: 41.2, decode_spread: { n: 3, min: 40.1, p25: 40.5, p50: 41.2, p75: 41.6, max: 42.0 } },
         changes: [{ key: 'threads', current: '8', recommended: '12', source: 'measured', selected: false, gain_pct: 4, noise_pct: 6, evidence: '+4 % over 8 · spread ±3 %' },
                   { key: 'ctx-size', current: '8192', recommended: '16384', source: 'measured', selected: true, gain_pct: 2, noise_pct: 6, evidence: 'fits' }] });
    ev({ type: 'done', ok: true }); await flush();
    const tr = [...win.document.querySelectorAll('#atRecRows tr')];
    const thr = tr.find(r => r.textContent.includes('threads'));
    expect(thr.classList.contains('skip')).toBe(true);
    expect(thr.querySelector('.ev').textContent).toContain('within spread');
    expect(tr.find(r => r.textContent.includes('ctx-size')).textContent).not.toContain('within spread');
    const rngs = [...win.document.querySelectorAll('#atCmp .at-cmp-r')[0].querySelectorAll('small.rng')].map(e => e.textContent);
    expect(rngs).toEqual(['39.0–41.0', '40.1–42.0']);
  });

  it('renders bars, log and compare unchanged without spread keys', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'balanced', stages: ['threads', 'verify'] });
    ev({ type: 'stage_start', stage: 'threads', candidates: [8], est_s: 90 });
    ev({ type: 'candidate_result', stage: 'threads', value: 8, ok: true, decode_tps: 41.2 });
    expect(win.document.querySelector('#atStageBody .at-bar .t').textContent).toBe('41.2');
    expect(win.document.getElementById('atLog').textContent).toMatch(/decode 41\.2 t\/s$/);
    ev({ type: 'model_done', ok: true, objective: 'balanced', verify: { ok: true }, stages: [], before: { decode_tps: 40 }, after: { decode_tps: 41.2 },
         changes: [{ key: 'threads', current: '8', recommended: '12', source: 'measured', selected: false, gain_pct: 4 }] });
    ev({ type: 'done', ok: true }); await flush();
    expect(win.document.querySelector('#atRecRows tr').textContent).not.toContain('within spread');
    expect(win.document.querySelectorAll('#atCmp small.rng').length).toBe(0);
  });

  it('shows time left once a stage is live, and re-derives the total from live progress', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    const order = ['context', 'kv', 'moe', 'threads', 'spec', 'slots', 'sampling', 'verify'];
    ev({ type: 'model_start', objective: 'balanced', stages: order });
    ev({ type: 'stage_start', stage: 'context', candidates: ['baseline'], est_s: 300 });
    expect(win.document.getElementById('atStripTime').textContent).toContain('left');

    const rows = win.AT.planRows('balanced', win.AT.dimsState(), win.__pre, { n_expert: 128 });
    const est = {}; rows.forEach(r => { est[r.stage] = r.est_s; });
    ev({ type: 'stage_start', stage: 'threads', candidates: [8, 12, 16], est_s: 600 });
    const expectedRest = order.slice(order.indexOf('threads') + 1).reduce((a, s) => a + (est[s] || 0), 0);
    expect(win.AT.state().run.estTotal).toBeCloseTo(600 + expectedRest, 0);
  });

  it('shows "past estimate" and pins the bar at 97% once elapsed outgrows the total', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'balanced', stages: ['context', 'kv', 'moe', 'threads', 'spec', 'slots', 'sampling', 'verify'] });
    ev({ type: 'stage_start', stage: 'context', candidates: ['baseline'], est_s: 300 });
    const estTotal = win.AT.state().run.estTotal;
    win.AT._debugSetStart(Date.now() - (estTotal + 120) * 1000);
    expect(win.document.getElementById('atStripTime').textContent).toContain('past estimate');
    expect(win.document.getElementById('atProgBar').style.width).toBe('97%');
  });

  it('locks the rail while a run is active and unlocks when it finishes', async () => {
    const win = await opened();
    const rail = win.document.querySelector('#toolsModAt .at-rail');
    const kvChip = win.document.querySelector('#atKvChips .bl-chip.on');
    const wasOn = kvChip.classList.contains('on');
    await win.AT.run();
    await flush();
    expect(rail.classList.contains('locked')).toBe(true);
    expect(win.document.getElementById('atBudgetMin').disabled).toBe(true);
    kvChip.click();
    expect(kvChip.classList.contains('on')).toBe(wasOn);        // click swallowed while locked
    expect(win.document.getElementById('atCancelBtn').disabled).toBe(false);
    win.document.getElementById('atCancelBtn').click();          // still clickable while locked
    expect(win.__fetches.some(f => f[0] === '/api/llm/autotune/cancel')).toBe(true);
    win.__sse.onEvent({ type: 'done', ok: true, model_id: 'org/m:Q4' }, {});
    expect(rail.classList.contains('locked')).toBe(false);
    expect(win.document.getElementById('atBudgetMin').disabled).toBe(false);
    kvChip.click();
    expect(kvChip.classList.contains('on')).toBe(!wasOn);
  });

  it('attaches to a run that is already busy on the agent', async () => {
    const win = boot();
    win.__pre = { ...PRE, busy: true };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    expect(win.__sse && win.__sse.url).toBe('/api/llm/autotune/stream');
    expect(win.AT.running()).toBe(true);
    expect(win.document.getElementById('atRunBtn').disabled).toBe(true);
  });
});

describe('AT preflight gating', () => {
  it('re-reads preflight so the banner clears once the server is really down', async () => {
    const win = boot();
    win.__pre = { ...PRE, unit_active: true };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atRunBtn').disabled).toBe(true);
    expect(win.document.getElementById('atPreflight').style.display).toBe('');
    expect(win.document.getElementById('atStopBtn').style.display).toBe('');
    // The unit is gone; the cached preflight must not keep the banner up.
    win.__pre = { ...PRE, unit_active: false };
    await win.AT.stopServer();
    for (let i = 0; i < 4; i++) await flush();
    expect(win.__fetches.some(f => f[0] === '/api/llm/server/stop')).toBe(true);
    expect(win.document.getElementById('atRunBtn').disabled).toBe(false);
    expect(win.document.getElementById('atPreflight').style.display).toBe('none');
    expect(win.document.getElementById('atStopBtn').style.display).toBe('none');
  });

  it('keeps the banner up while llama-state still reports the server awake', async () => {
    const win = boot();
    win.__llamaState = 'awake';
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atRunBtn').disabled).toBe(true);
    expect(win.document.getElementById('atPreflight').style.display).toBe('');
  });

  it('warns without disabling Run when --help could not be parsed', async () => {
    const win = boot();
    win.__pre = { ...PRE, help_valued: { ok: false, count: 0 } };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atPreflight').style.display).toBe('');
    expect(win.document.getElementById('atPreflightMsg').textContent).toContain('--help');
    expect(win.document.getElementById('atRunBtn').disabled).toBe(false);
  });

  it('offers the bench runtime install when preflight says it is missing, and hands it to Benchmark', async () => {
    const win = boot();
    win.__pre = { ...PRE, runtime: { ok: false, python: null, script: '/s' } };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    const d = win.document;
    expect(d.getElementById('atPreflight').style.display).toBe('');
    expect(d.getElementById('atPreflightMsg').textContent).toContain('Bench runtime missing');
    expect(d.getElementById('atInstallBtn').style.display).toBe('');
    expect(d.getElementById('atStopBtn').style.display).toBe('none');
    expect(d.getElementById('atRunBtn').disabled).toBe(false);
    win.AT.installRuntime();
    expect(win.__opened).toEqual(['benchmark', null, { provider: 'llama', agent: null, install: true }]);
    // a running llama-server outranks the runtime notice
    win.__pre = { ...PRE, runtime: { ok: false }, unit_active: true };
    await win.AT.stopServer();
    for (let i = 0; i < 4; i++) await flush();
    expect(d.getElementById('atInstallBtn').style.display).toBe('none');
    expect(d.getElementById('atPreflightMsg').textContent).toContain('llama-server is running');
  });

  it('hides the banner when --help parsed fine and the server is stopped', async () => {
    const win = boot();
    win.__pre = { ...PRE, help_valued: { ok: true, count: 12 } };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atPreflight').style.display).toBe('none');
  });
});

describe('AT dimension validation', () => {
  it('refuses to post when an enabled dimension has no candidates', async () => {
    const win = await opened();
    win.document.querySelectorAll('#atKvChips .bl-chip.on').forEach(c => c.click());
    expect(win.AT.dimsState().kv.candidates).toEqual([]);
    await win.AT.run();
    await flush();
    expect(win.__alerts.join(' ')).toContain('KV cache type');
    expect(win.__fetches.some(f => f[0] === '/api/llm/autotune/run')).toBe(false);
    expect(win.AT.running()).toBe(false);
  });

  it('refuses an inverted draft window', async () => {
    const win = await opened();
    win.document.getElementById('atSpecNmin').value = '16';
    win.document.getElementById('atSpecNmax').value = '16';
    await win.AT.run();
    await flush();
    expect(win.__alerts.join(' ')).toContain('draft window');
    expect(win.__fetches.some(f => f[0] === '/api/llm/autotune/run')).toBe(false);
  });

  it('refuses an inverted MoE range', async () => {
    const win = await opened();
    win.document.getElementById('atMoeMin').value = '20';
    win.document.getElementById('atMoeMax').value = '4';
    await win.AT.run();
    await flush();
    expect(win.__alerts.join(' ')).toContain('MoE CPU offload');
    expect(win.__fetches.some(f => f[0] === '/api/llm/autotune/run')).toBe(false);
  });

  it('still posts non-empty lists for dimensions that are switched off', async () => {
    const win = await opened();
    win.document.querySelector('.at-dim[data-dim="kv"] [data-dim-on]').click();
    win.document.querySelector('.at-dim[data-dim="slots"] [data-dim-on]').click();
    win.document.querySelectorAll('#atKvChips .bl-chip.on').forEach(c => c.click());
    win.document.querySelectorAll('#atSlotChips .bl-chip.on').forEach(c => c.click());
    const d = win.AT.dimsState();
    expect(d.kv.on).toBe(false);
    expect(d.slots.on).toBe(false);
    await win.AT.run();
    await flush();
    const post = win.__fetches.find(f => f[0] === '/api/llm/autotune/run');
    expect(post).toBeTruthy();
    const body = JSON.parse(post[1].body);
    expect(body.dims.kv.candidates).toEqual(['f16', 'q8_0', 'q4_0']);
    expect(body.dims.slots.candidates).toEqual([1, 2, 4, 8]);
    expect(body.dims.spec.types).toEqual(['auto']);
  });

  it('still posts a valid threads dim when switched off with no chips selected', async () => {
    const win = await opened();
    win.document.querySelector('.at-dim[data-dim="threads"] [data-dim-on]').click();
    win.document.querySelectorAll('#atThreadChips .bl-chip.on').forEach(c => c.click());
    const d = win.AT.dimsState();
    expect(d.threads).toEqual({ on: false, candidates: [] });
    await win.AT.run();
    await flush();
    const post = win.__fetches.find(f => f[0] === '/api/llm/autotune/run');
    expect(post).toBeTruthy();
    const body = JSON.parse(post[1].body);
    // The agent runs _list() on candidates whenever the key is present, and
    // _list() rejects []. Omitted → the agent seeds from the host's cores.
    expect('candidates' in body.dims.threads).toBe(false);
    expect(body.dims.threads.on).toBe(false);
  });

  it('surfaces a FastAPI detail body in the failure alert', async () => {
    const win = await opened();
    win.__runReply = { detail: 'kv candidates must not be empty' };
    await win.AT.run();
    await flush();
    expect(win.__alerts.join(' ')).toContain('kv candidates must not be empty');
    expect(win.AT.running()).toBe(false);
  });
});

describe('AT multi-model + panes', () => {
  it('resets the per-model view on the second model_start but keeps the run clock', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'balanced', stages: ['context', 'kv', 'sampling', 'verify'] });
    ev({ type: 'stage_start', stage: 'context', candidates: ['baseline'], est_s: 300 });
    ev({ type: 'iter_result', iter: 1, fitt: 1024, n_ctx_seq: 65536, actual_free_mb: 1012, total_vram_mb: 32768 });
    ev({ type: 'stage_done', stage: 'context', choice: '65536', reason: 'converged', seconds: 351, loads: 5 });
    const startTs = win.AT.state().run.startTs, estTotal = win.AT.state().run.estTotal;
    expect(win.AT.state().run.iters.length).toBe(1);

    win.__sse.onEvent({ type: 'model_start', model_id: 'org/big:Q4', objective: 'balanced', stages: ['context', 'kv', 'sampling', 'verify'] }, {});
    const st = win.AT.state().run;
    expect(st.iters).toEqual([]);
    expect(st.cands).toEqual({});
    expect(st.current).toBe(null);
    expect(st.startTs).toBe(startTs);
    expect(st.estTotal).toBe(estTotal);
    const steps = [...win.document.querySelectorAll('#atStepper .at-step')];
    expect(steps.every(s => s.classList.contains('pending'))).toBe(true);
    expect(steps[0].textContent).not.toContain('65536');
  });

  it('shows a hint rather than an empty chart for the sampling stage', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    win.__sse.onEvent({ type: 'stage_start', model_id: 'org/m:Q4', stage: 'sampling', candidates: [], est_s: 5 }, {});
    const body = win.document.getElementById('atStageBody');
    expect(body.textContent).toContain('from metadata');
    expect(body.querySelectorAll('.at-bars').length).toBe(0);
  });

  it('again() hides the Run again button and returns to the plan pane', async () => {
    const win = await opened();
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_done', ok: true, objective: 'balanced', changes: [], verify: { ok: true }, after: { ctx: 65536 } });
    ev({ type: 'done', ok: true });
    expect(win.document.getElementById('atPaneDone').style.display).toBe('');
    expect(win.document.getElementById('atAgainBtn').style.display).toBe('');
    win.AT.again();
    expect(win.document.getElementById('atPanePlan').style.display).toBe('');
    expect(win.document.getElementById('atAgainBtn').style.display).toBe('none');
    expect(win.AT.state().doneModel).toBe(null);
  });
});

const DONE = {
  type: 'model_done', model_id: 'org/m:Q4', run_id: 'r1', ok: true, objective: 'balanced',
  facts: { n_expert: 128, n_layer: 48, mtp_layers: 1 },
  changes: [
    { key: 'ctx-size', current: '32768', recommended: '65536', source: 'measured', evidence: 'free 1012 MB after fit · 5 loads', selected: true },
    { key: 'cache-type-k', current: '', recommended: 'q8_0', source: 'measured', evidence: 'KL 0.006', selected: true },
    { key: 'threads', current: '32', recommended: '12', source: 'measured', evidence: '12 = 16 within noise', selected: false },
    { key: 'parallel', current: '', recommended: '4', source: 'measured', evidence: 'aggregate 3.1×', selected: true },
  ],
  before: { decode_tps: 101, prefill_tps: 2355, ctx: 32768, agg_tps: 101, free_mb: 2960 },
  after: { decode_tps: 142.6, prefill_tps: 2310, ctx: 65536, agg_tps: 402, free_mb: 1012, concurrency: 4, wh_per_ktok: 0.24, energy_source: 'psu' },
  guard: { kl: 0.006, max: 0.02, pass: true, text: 'q8_0 KV vs f16 · pass' },
  verify: { ok: true, seconds: 60, free_mb: 1012, dropped: [], reason: null },
  stages: [{ stage: 'context', status: 'done', seconds: 351, loads: 5, choice: '65536' }, { stage: 'kv', status: 'done', seconds: 500, loads: 6, choice: 'q8_0' },
           { stage: 'moe', status: 'skipped', reason: 'fits' }, { stage: 'verify', status: 'done', seconds: 90, loads: 1, choice: 'pass' }],
  stop_reason: null, elapsed_s: 2091, loads: 23,
};

async function finished(win) {
  await win.AT.run();
  for (let i = 0; i < 4; i++) await flush();
  win.__sse.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'balanced', stages: ['context', 'kv', 'moe', 'verify'] }, {});
  win.__sse.onEvent(DONE, {});
  win.__sse.onEvent({ type: 'done', ok: true }, {});
  await flush();
}

describe('AT recommendation', () => {
  it('builds rows from changes and metadata with the overwrite rule', () => {
    const win = boot();
    const meta = { repo: 'org/m', base_model: 'org/base', suggestions: [{ key: 'temperature', value: 0.7, source: 'sidecar' }, { key: 'top-p', value: 0.8, source: 'model_card' }, { key: 'min-p', value: 0, source: 'base_model' }] };
    const rows = win.AT.recRows(DONE, { temperature: '0.8', 'min-p': '0' }, meta, false);
    expect(rows.map(r => r.key)).toEqual(['ctx-size', 'cache-type-k', 'threads', 'parallel', 'temperature', 'top-p']);
    const t = rows.find(r => r.key === 'temperature');
    expect(t.selected).toBe(false);
    expect(t.source).toBe('sidecar');
    expect(t.evidence).toContain('generation_config.json');
    expect(rows.find(r => r.key === 'top-p').selected).toBe(true);
    expect(win.AT.recRows(DONE, { temperature: '0.8' }, meta, true).find(r => r.key === 'temperature').selected).toBe(true);
  });

  it('renders the recommendation pane and toggles rows', async () => {
    const win = await opened();
    await finished(win);
    expect(win.document.getElementById('atPaneDone').style.display).toBe('');
    const rows = win.document.querySelectorAll('#atRecRows tr');
    expect(rows.length).toBe(7);                                  // 4 measured + temperature (by hand) + top-p + min-p (both blank)
    expect(win.document.getElementById('atRecBig').textContent).toContain('+41 %');
    expect(win.document.getElementById('atApplyBtn').textContent).toBe('Apply 5 changes + restart');
    expect(rows[2].classList.contains('skip')).toBe(true);
    win.AT.toggleRow(2);
    expect(win.document.getElementById('atApplyBtn').textContent).toBe('Apply 6 changes + restart');
    expect(win.document.getElementById('atGuard').textContent).toContain('KL 0.006');
    expect(win.document.getElementById('atCmp').textContent).toContain('142.6');
    expect(win.AT.argsText(win.AT.rows().filter(r => r.selected))).toContain('--ctx-size 65536 --cache-type-k q8_0 --threads 12 --parallel 4');
  });

  it('applies in order and stops at the failing step', async () => {
    const win = await opened();
    await finished(win);
    win.__fetches.length = 0;
    const r = await win.AT.apply();
    expect(r.ok).toBe(true);
    const calls = win.__fetches.map(f => [f[0], (f[1] || {}).method || 'GET']);
    expect(calls[0]).toEqual(['/api/llm/config', 'GET']);
    expect(calls[1][0]).toBe('/api/llm/profiles/org%2Fm%3AQ4/save');
    expect(JSON.parse(win.__fetches[1][1].body).name).toMatch(/^before tune \d{4}-\d{2}-\d{2}$/);
    expect(calls[2]).toEqual(['/api/llm/config', 'POST']);
    const cfg = JSON.parse(win.__fetches[2][1].body);
    expect(cfg['org/m:Q4']['ctx-size']).toBe('65536');
    expect(cfg['org/m:Q4'].threads).toBe('32');                   // deselected row untouched
    expect(cfg.__DEFAULTS__).toBeUndefined();
    expect(calls[3]).toEqual(['/api/llm/server/restart', 'POST']);
    // the active profile is re-synced after the config write and before the restart
    expect(win.__syncCalls.length).toBe(1);
    expect(win.__syncCalls[0][0]).toBe('org/m:Q4');
    expect(win.__syncCalls[0][1]['ctx-size']).toBe('65536');
    expect(win.__syncCalls[0][1].threads).toBe('32');
    expect(win.__syncCalls[0][2]).toBe(3);
    // failure path: the config write fails → no restart, no profile sync, message names the step
    win.__failConfig = true;
    win.__fetches.length = 0;
    win.__syncCalls.length = 0;
    const r2 = await win.AT.apply();
    expect(r2.ok).toBe(false);
    expect(r2.step).toBe('write config');
    expect(win.__fetches.some(f => f[0] === '/api/llm/server/restart')).toBe(false);
    expect(win.document.getElementById('atRecMsg').textContent).toContain('write config');
    expect(win.__syncCalls.length).toBe(0);
  });

  it('skips the restart when the toggle is off', async () => {
    const win = await opened();
    win.document.getElementById('atRestartAfter').classList.remove('on');
    await finished(win);
    expect(win.document.getElementById('atApplyBtn').textContent).toBe('Apply 5 changes');
    win.__fetches.length = 0;
    await win.AT.apply();
    expect(win.__fetches.some(f => f[0] === '/api/llm/server/restart')).toBe(false);
    // the rail toggles re-render the footer, so the Apply label cannot lie about the restart
    win.document.getElementById('atRestartAfter').click();
    expect(win.document.getElementById('atApplyBtn').textContent).toBe('Apply 5 changes + restart');
    win.document.getElementById('atRestartAfter').click();
    expect(win.document.getElementById('atApplyBtn').textContent).toBe('Apply 5 changes');
  });
});

describe('AT export, regression warning, recRows numeric guard', () => {
  it('downloads the report as a JSON file instead of opening a blocked tab', async () => {
    const win = await opened();
    await finished(win);
    win.URL.createObjectURL = () => 'blob:mock';
    win.URL.revokeObjectURL = () => {};
    const clickSpy = vi.spyOn(win.HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    win.AT.exportReport();
    expect(clickSpy).toHaveBeenCalledTimes(1);
    const a = win.document.body.querySelector('a[download]');
    expect(a).toBeTruthy();
    expect(a.download).toMatch(/^autotune-.*\.json$/);
    clickSpy.mockRestore();
  });

  it('flags a regression when the recommended set is slower than the current config', async () => {
    const win = await opened();
    const SLOW_DONE = { ...DONE, before: { ...DONE.before, decode_tps: 100 }, after: { ...DONE.after, decode_tps: 55 } };
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    win.__sse.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'balanced', stages: ['context', 'kv', 'moe', 'verify'] }, {});
    win.__sse.onEvent(SLOW_DONE, {});
    win.__sse.onEvent({ type: 'done', ok: true }, {});
    await flush();
    const big = win.document.getElementById('atRecBig');
    expect(big.innerHTML).toContain('class="neg"');
    expect(big.textContent).toContain('-45 %');
    const warn = win.document.getElementById('atRecWarn');
    expect(warn.style.display).toBe('');
    expect(warn.textContent).toContain('Slower than your current config');
    expect(warn.textContent).toContain('45 % decode');
  });

  it('hides the regression warning for a normal (faster) run', async () => {
    const win = await opened();
    await finished(win);
    const warn = win.document.getElementById('atRecWarn');
    expect(warn.style.display).toBe('none');
  });

  it('recRows skips a sampling suggestion that already matches numerically', () => {
    const win = boot();
    const meta = { repo: 'org/m', base_model: 'org/base', suggestions: [{ key: 'temperature', value: 0, source: 'sidecar' }, { key: 'top-p', value: 1, source: 'model_card' }] };
    const rows = win.AT.recRows(DONE, { temperature: '0.00', 'top-p': '1.0' }, meta, false);
    expect(rows.map(r => r.key)).not.toContain('temperature');
    expect(rows.map(r => r.key)).not.toContain('top-p');
  });

  it('shows an amber verify warning without treating verify as failed', async () => {
    const win = await opened();
    const WARN_DONE = { ...DONE, verify: { ...DONE.verify, ok: true, warning: 'free VRAM 925 MB is below the 1024 ± 50 MB target' } };
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    win.__sse.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'balanced', stages: ['context', 'kv', 'moe', 'verify'] }, {});
    win.__sse.onEvent(WARN_DONE, {});
    win.__sse.onEvent({ type: 'done', ok: true }, {});
    await flush();
    const items = win.document.querySelectorAll('#atGuard .g');
    const verifyItem = items[1];
    expect(verifyItem.querySelector('.at-dot').classList.contains('warn')).toBe(true);
    expect(verifyItem.textContent).toContain('below the');
    const dv = win.document.getElementById('atDoneVerify');
    expect(dv.textContent).toContain('below the');
    expect(dv.innerHTML).toContain('class="warn"');
  });
});

describe('re-verify (#887)', () => {
  it('sends every recorded measurement as the baseline, mapped to the before-column keys', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true,
      summary: { decode_tps: 41.5, prefill_tps: 400, agg_tps: 48, ctx_size: 125440, free_mb: 925, gain_pct: null } }] };
    await win.AT.onOpen('org/m:Q4', { verify: true }); await flush();
    const post = win.__fetches.find(([u, o]) => u === '/api/llm/autotune/run' && o && o.method === 'POST');
    expect(JSON.parse(post[1].body).baseline).toEqual({ decode_tps: 41.5, prefill_tps: 400, agg_tps: 48, ctx: 125440, free_mb: 925 });
  });
  it('hides the empty parameter table and explains a missing baseline on a verify', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: { ctx_size: 125440 } }] };
    await win.AT.onOpen('org/m:Q4', { verify: true }); await flush();
    win.AT.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'fit', mode: 'verify', stages: ['verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'verify', llama_build: 'b120', regressed: null,
      before: {}, after: { decode_tps: 63.8, ctx: 125440 }, verify: { ok: true, seconds: 64 }, changes: [], stages: [{ stage: 'verify', status: 'done' }] });
    win.AT.onEvent({ type: 'done', ok: true }); await flush();
    const table = win.document.getElementById('atRecRows').closest('.at-card-b');
    expect(table.style.display).toBe('none');
    expect(win.document.getElementById('atRecSel').textContent).toMatch(/nothing to apply/);
    expect(win.document.getElementById('atCmp').textContent).toMatch(/becomes the baseline/);
  });
  it('disables Re-verify while its own run streams and re-enables it when the run ends', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: { decode_tps: 41.5 } }] };
    await win.AT.onOpen('org/m:Q4', { verify: true }); for (let i = 0; i < 4; i++) await flush();
    const vb = win.document.getElementById('atVerifyBtn');
    expect(win.AT.running()).toBe(true);
    expect(vb.disabled).toBe(true);
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'verify', llama_build: 'b120', regressed: false,
      before: { decode_tps: 41.5 }, after: { decode_tps: 42, ctx: 8192 }, verify: { ok: true, seconds: 60 }, changes: [], stages: [{ stage: 'verify', status: 'done' }] });
    win.AT.onEvent({ type: 'done', ok: true }); await flush();
    expect(vb.disabled).toBe(false);
  });
  it('only focuses the Re-verify button when llama-server still holds the host', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: {} }] };
    win.__llamaState = 'awake';
    await win.AT.onOpen('org/m:Q4', { verify: true }); await flush();
    expect(win.__fetches.filter(([u, o]) => u === '/api/llm/autotune/run' && o && o.method === 'POST')).toHaveLength(0);
    expect(win.document.getElementById('atRunBtn').disabled).toBe(true);
  });
  it('keeps the newest row when two agents tuned the same model', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [
      { agent_id: 'newer', model_id: 'org/m:Q4', llama_build: 'b120', current_build: 'b120', stale: false, ts: '2026-09-05T00:00:00Z', summary: {} },
      { agent_id: 'older', model_id: 'org/m:Q4', llama_build: 'b90', current_build: 'b130', stale: true, ts: '2026-08-01T00:00:00Z', summary: {} },
    ] };
    await win.AT.onOpen('org/m:Q4'); await flush();
    expect(win.document.getElementById('atVerifyBtn').style.display).toBe('none');
    expect(win.document.getElementById('atPrevTune').textContent).toContain('b120');
  });
  it('says so when the tune status could not be loaded', async () => {
    const win = await opened();
    const realFetch = win.fetch;
    win.fetch = (u, o) => (String(u).startsWith('/api/llm/autotune/status') ? Promise.reject(new Error('down')) : realFetch(u, o));
    await win.AT.onOpen('org/m:Q4'); await flush();
    expect(win.document.getElementById('atPrevTune').textContent).toMatch(/could not be loaded/);
  });
  it('opening with {verify:true} on a stale model reveals the Re-verify button and posts a verify-mode body', async () => {
    const win = await opened();     // the file's helper that boots + awaits AT.onOpen('org/m:Q4')
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: { decode_tps: 41.5 } }] };
    await win.AT.onOpen('org/m:Q4', { verify: true }); await flush();
    const btn = win.document.getElementById('atVerifyBtn');
    expect(btn.style.display).not.toBe('none');
    expect(win.document.getElementById('atPrevTune').textContent).toContain('stale');
    // The deep link ran the check itself; no click needed.
    const posts = win.__fetches.filter(([u, o]) => u === '/api/llm/autotune/run' && o && o.method === 'POST');
    expect(posts).toHaveLength(1);
    const post = posts[0];
    const body = JSON.parse(post[1].body);
    expect(body.mode).toBe('verify');
    expect(body.model_ids).toEqual(['org/m:Q4']);
    expect(body.baseline_tps).toBe(41.5);
    expect(body.baseline).toEqual({ decode_tps: 41.5 });
    expect(body.budget_min).toBe(15);
  });
  it('a batch of models gets one chip per result and the pane switches on click', async () => {
    const win = boot();
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    const d = win.document;
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', run_id: 'r1', ok: true, mode: 'tune', objective: 'fit', changes: [],
                     before: { decode_tps: 40, ctx: 32768 }, after: { decode_tps: 41, ctx: 32768 }, verify: { ok: true, seconds: 60 }, stages: [{ stage: 'context', status: 'done' }], elapsed_s: 100, loads: 2 });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/big:Q4', run_id: 'r1', ok: false, mode: 'tune', objective: 'fit', changes: [], stop_reason: 'Insufficient memory',
                     before: {}, after: {}, verify: {}, stages: [], elapsed_s: 5, loads: 1 });
    win.AT.onEvent({ type: 'done', ok: true, count: 2 });
    expect(d.getElementById('atPaneDone').style.display).toBe('');
    const chips = [...d.querySelectorAll('#atDoneModels .bl-chip')];
    expect(d.getElementById('atDoneModels').style.display).toBe('');
    expect(chips.map(c => c.dataset.model)).toEqual(['org/m:Q4', 'org/big:Q4']);
    expect(chips[0].classList.contains('on')).toBe(true);
    expect(d.getElementById('atDoneStats').textContent).toContain('1 stages');
    chips[1].click();
    expect(win.AT.state().doneModel).toBe('org/big:Q4');
    expect(d.getElementById('atDonePill').textContent).toBe('stopped');
    expect(d.getElementById('atDoneStats').textContent).toContain('0 stages');
    expect(d.querySelector('#atDoneModels .bl-chip.on').dataset.model).toBe('org/big:Q4');
    // a single-model run keeps the strip hidden
    const win2 = boot();
    win2.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    win2.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'tune', changes: [], before: {}, after: {}, verify: { ok: true }, stages: [], elapsed_s: 1, loads: 1 });
    win2.AT.onEvent({ type: 'done', ok: true, count: 1 });
    expect(win2.document.getElementById('atDoneModels').style.display).toBe('none');
  });

  it('model_done in verify mode records mode + build in the ledger and shows the regression headline', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: { decode_tps: 41.5 } }] };
    await win.AT.onOpen('org/m:Q4', { verify: true }); await flush();
    win.AT.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'balanced', mode: 'verify', stages: ['verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'verify', llama_build: 'b120', regressed: true,
      before: { decode_tps: 41.5 }, after: { decode_tps: 30.1, ctx: 8192 }, verify: { ok: true, seconds: 60 }, changes: [], stages: [{ stage: 'verify', status: 'done' }] });
    win.AT.onEvent({ type: 'done', ok: true });
    await flush();
    const rec = win.__fetches.filter(([u, o]) => u === '/api/tools/runs' && o && o.method === 'POST').map(([, o]) => JSON.parse(o.body)).pop();
    expect(rec.mode).toBe('verify'); expect(rec.llama_build).toBe('b120');
    expect(win.document.getElementById('atRecWarn').textContent).toMatch(/slower.*re-tune/i);
    expect(win.document.getElementById('atRetuneBtn').style.display).not.toBe('none');
  });
  it('Check quality opens the Quality guard tool with the recommended overrides', async () => {
    const win = await opened();
    win.AT.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'fit', stages: ['context', 'verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'tune', before: { decode_tps: 40 }, after: { decode_tps: 44, ctx: 16384 }, verify: { ok: true },
      changes: [{ key: 'cache-type-k', current: 'f16', recommended: 'q8_0', source: 'measured', selected: true },
                { key: 'ctx-size', current: '8192', recommended: '16384', source: 'measured', selected: true }], stages: [] });
    win.AT.onEvent({ type: 'done', ok: true }); await flush();
    win.AT.checkQuality();
    expect(win.__opened).toEqual(['quality', 'org/m:Q4', { overrides: { 'cache-type-k': 'q8_0' } }]);
  });
  it('Check quality sends only the selected rows and skips a null recommendation', async () => {
    const win = await opened();
    win.AT.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'fit', stages: ['context', 'verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'tune', before: {}, after: { ctx: 16384 }, verify: { ok: true },
      changes: [{ key: 'cache-type-k', current: 'f16', recommended: 'q8_0', source: 'measured', selected: true },
                { key: 'cache-type-v', current: 'f16', recommended: 'q4_0', source: 'measured', selected: false },
                { key: 'threads', current: '32', recommended: null, source: 'measured', selected: true }], stages: [] });
    win.AT.onEvent({ type: 'done', ok: true }); await flush();
    win.AT.checkQuality();
    expect(win.__opened[2]).toEqual({ overrides: { 'cache-type-k': 'q8_0' } });
  });
  it('a quality-mode model_done on the shared stream is ignored by Autotune', async () => {
    const win = await opened();
    await win.AT.run(); for (let i = 0; i < 4; i++) await flush();
    win.__sse.onEvent({ type: 'model_start', model_id: 'org/m:Q4', mode: 'quality', objective: 'quality', stages: ['quality'] }, {});
    win.__sse.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'quality', run_id: 'q1',
      guard: { kl: 0.006, pass: true }, changes: [{ key: 'cache-type-k', current: 'f16', recommended: 'q8_0' }], stages: [] }, {});
    await flush();
    const tools = win.__fetches.filter(([u, o]) => u === '/api/tools/runs' && o && o.method === 'POST').map(([, o]) => JSON.parse(o.body));
    expect(tools.some(t => t.tool === 'autotune')).toBe(false);
    win.AT.checkQuality();
    expect(win.__opened).toBeUndefined();
  });
  // #919: attaching while a Quality guard check runs paints nothing of that run.
  it('ignores every event of a quality-mode run on the shared stream, then returns to Plan', async () => {
    const win = boot();
    win.__pre = { ...PRE, busy: true };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    expect(win.AT.running()).toBe(true);
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'quality', mode: 'quality', stages: ['quality'] });
    ev({ type: 'stage_start', stage: 'quality', candidates: ['f16 base', 'candidate'], est_s: 120 });
    ev({ type: 'candidate_start', stage: 'quality', value: 'f16 base' });
    ev({ type: 'candidate_result', stage: 'quality', value: 'candidate', ok: true, kl: 0.006, guard_pass: true });
    ev({ type: 'line', text: 'perplexity output' });
    ev({ type: 'stage_done', stage: 'quality', choice: 'pass', reason: 'KL 0.006 ≤ 0.02', seconds: 90, loads: 0 });
    ev({ type: 'model_done', ok: true, mode: 'quality', run_id: 'q1', guard: { kl: 0.006, pass: true }, changes: [], stages: [] });
    expect(win.document.getElementById('atRunPill').textContent).toBe('another tool is running');
    expect([...win.document.querySelectorAll('#atStepper .at-step')].some(s => s.classList.contains('live') || s.classList.contains('done'))).toBe(false);
    const log = win.document.getElementById('atLog').textContent;
    expect(log).not.toContain('stage 1');
    expect(log).not.toContain('candidate');
    expect(win.document.getElementById('atRawLog').textContent).not.toContain('perplexity');
    const tools = win.__fetches.filter(([u, o]) => u === '/api/tools/runs' && o && o.method === 'POST');
    expect(tools.length).toBe(0);
    ev({ type: 'done', ok: true });
    expect(win.AT.running()).toBe(false);
    expect(win.document.getElementById('atPanePlan').style.display).toBe('');
    expect(win.document.getElementById('atRunBtn').disabled).toBe(false);
  });
  it('a verify-mode run on the shared stream is still followed', async () => {
    const win = boot();
    win.__pre = { ...PRE, busy: true };
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'model_start', objective: 'fit', mode: 'verify', stages: ['verify'] });
    ev({ type: 'stage_start', stage: 'verify', candidates: [1], est_s: 60 });
    expect([...win.document.querySelectorAll('#atStepper .at-step')][0].classList.contains('live')).toBe(true);
  });
  it('a failed verify repaints the Done panel instead of keeping the previous tune', async () => {
    const win = await opened();
    await finished(win);                                  // a full tune leaves green complete + guard cards
    expect(win.document.getElementById('atDonePill').textContent).toBe('complete');
    expect(win.document.getElementById('atQualityBtn').style.display).toBe('');
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: { decode_tps: 41.5 } }] };
    win.AT.onEvent({ type: 'model_start', model_id: 'org/m:Q4', mode: 'verify', objective: 'balanced', stages: ['verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: false, mode: 'verify', llama_build: 'b120', regressed: null,
      before: { decode_tps: 41.5 }, after: { ctx: 8192, concurrency: 1 }, guard: null,
      verify: { ok: false, seconds: 0, reason: 'OOM under load', dropped: [] }, changes: [], stages: [] });
    win.AT.onEvent({ type: 'done', ok: false }); await flush();
    const pill = win.document.getElementById('atDonePill');
    expect(pill.textContent).toBe('stopped');
    expect(pill.classList.contains('ok')).toBe(false);
    expect(win.document.getElementById('atDoneVerify').textContent).toContain('OOM under load');
    expect(win.document.getElementById('atQualityBtn').style.display).toBe('none');
    expect(win.document.getElementById('atGuard').style.display).toBe('none');
    expect(win.document.getElementById('atGuard').innerHTML).toBe('');
    expect(win.document.getElementById('atCmp').textContent).not.toContain('142.6');
    expect(win.document.getElementById('atRecWarn').textContent).toContain('Verify did not complete');
  });
  it('a regressed verify reads as regressed, not complete', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, summary: { decode_tps: 41.5 } }] };
    win.AT.onEvent({ type: 'model_start', model_id: 'org/m:Q4', mode: 'verify', objective: 'balanced', stages: ['verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, mode: 'verify', llama_build: 'b120', regressed: true,
      before: { decode_tps: 41.5 }, after: { decode_tps: 30.1, ctx: 8192 }, verify: { ok: true, seconds: 60 }, changes: [], stages: [] });
    win.AT.onEvent({ type: 'done', ok: true }); await flush();
    const pill = win.document.getElementById('atDonePill');
    expect(pill.textContent).toBe('regressed');
    expect(pill.classList.contains('ok')).toBe(false);
    expect(win.document.getElementById('atDoneVerify').textContent).toContain('current config');
  });
  it('the previous-tune line keeps its objective text and gains the build sentence', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b100', current_build: 'b120', stale: true, ts: '2026-09-02T00:00:00Z', summary: { decode_tps: 41.5 } }] };
    await win.AT.onOpen('org/m:Q4'); await flush();
    const prev = win.document.getElementById('atPrevTune');
    expect(prev.textContent).toContain('2026-08-28');           // run-history line from syncModels
    expect(prev.textContent).toContain('ctx 32,768');
    expect(prev.textContent).toContain('Tune is stale.');
    expect(prev.querySelectorAll('[data-at-build]').length).toBe(1);
  });
  it('an unknown-build status row still offers Re-verify', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: null, current_build: null, stale: null, ts: '2026-09-02T00:00:00Z', summary: {} }] };
    await win.AT.onOpen('org/m:Q4'); await flush();
    expect(win.document.getElementById('atVerifyBtn').style.display).not.toBe('none');
  });
  it('an unknown build says why re-verifying helps instead of printing "?" or repeating the date', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: null, current_build: null, stale: null, ts: '2026-09-02T00:00:00Z', summary: {} }] };
    await win.AT.onOpen('org/m:Q4'); await flush();
    const note = win.document.querySelector('#atPrevTune [data-at-build]');
    expect(note.textContent).toMatch(/predates build recording/);
    expect(note.textContent).not.toMatch(/\?/);
    expect(note.textContent).not.toContain('2026-09-02');
    expect(note.textContent).not.toMatch(/Last tune/);
  });
  it('a current-build tune names the build once, without the date', async () => {
    const win = await opened();
    win.__status = { ok: true, items: [{ agent_id: 'a1', model_id: 'org/m:Q4', llama_build: 'b120', current_build: 'b120', stale: false, ts: '2026-09-02T00:00:00Z', summary: {} }] };
    await win.AT.onOpen('org/m:Q4'); await flush();
    const note = win.document.querySelector('#atPrevTune [data-at-build]');
    expect(note.textContent).toContain('b120');
    expect(note.textContent).not.toContain('2026-09-02');
  });
  it('detach closes the stream without cancelling the run', async () => {
    const win = await opened();
    await win.AT.run(); for (let i = 0; i < 4; i++) await flush();
    expect(win.AT.running()).toBe(true);
    win.AT.detach();
    expect(win.__closed).toBe(true);
    expect(win.AT.running()).toBe(false);
    expect(win.__fetches.some(([u]) => u === '/api/llm/autotune/cancel')).toBe(false);
  });
});


// #888: the shared run gate — Run becomes Queue while another tool holds the host.
describe('AT queueing behind another tool (#888)', () => {
  const BUSY = "window.__gateBusy = { tool: 'reportcard', label: 'Report Card', host: 'gpu-01', agent_id: 'a1' };";
  const runPosts = (win) => win.__fetches.filter(
    f => f[0] === '/api/llm/autotune/run' && f[1] && f[1].method === 'POST');

  const QUEUED = { ok: true, queued: true, job_id: 'j1', position: 1, wait_for: 'Report Card on gpu-01' };

  it('posts the start while a Report Card holds the host and holds the queued job', async () => {
    const win = await openedGated(BUSY);
    win.__fetches.length = 0;
    win.__runReply = QUEUED;
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    expect(runPosts(win)).toHaveLength(1);
    expect(win.__slots[0].queued()).toBe(true);
    expect(win.__slots[0].jobId()).toBe('j1');
    expect(win.AT.running()).toBe(false);
    expect(win.document.getElementById('atRunBtn').textContent).toContain('Queued');
    expect(win.document.getElementById('atQueueNote').textContent)
      .toContain('Queued behind Report Card on gpu-01');
  });

  it('runs the held job as its own run once it starts', async () => {
    const win = await openedGated(BUSY);
    win.__runReply = QUEUED;
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    win.__fetches.length = 0;
    win.__gateBusy = null;
    win.__slots[0].startHeld();
    await flush();
    expect(runPosts(win)).toHaveLength(0);
    expect(win.AT.running()).toBe(true);
    expect(win.document.getElementById('atCancelBtn').style.display).toBe('');
    expect(win.document.getElementById('atLog').textContent).not.toContain('attached');
  });

  it('drops a queued run on Cancel without cancelling anything on the agent', async () => {
    const win = await openedGated(BUSY);
    win.__runReply = QUEUED;
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    win.__fetches.length = 0;
    win.AT.cancel();
    expect(win.__slots[0].queued()).toBe(false);
    expect(win.__fetches.map(f => f[0])).not.toContain('/api/llm/autotune/cancel');
  });

  it('labels the button Queue while the host is busy and nothing is pending', async () => {
    const win = await openedGated(BUSY);
    expect(win.document.getElementById('atRunBtn').textContent).toContain('Queue autotune');
    expect(win.document.getElementById('atQueueNote').textContent)
      .toContain('Report Card is running on gpu-01');
  });

  it('holds the job the server queued even when the gate looked idle', async () => {
    const win = await openedGated();
    win.__runReply = { ...QUEUED, wait_for: 'Autotune on gpu-01' };
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    expect(win.__slots[0].queued()).toBe(true);
    expect(win.__slots[0].waitFor()).toBe('Autotune on gpu-01');
    expect(win.__alerts).toEqual([]);
  });
});

describe('Autotune on the server queue (#897)', () => {
  const AGENTS = { llama: [{ agent_id: 'a1', hostname: 'gpu-01', is_default: true }] };
  async function bootReal(activity) {
    const win = runHarness({
      sources: [LAYOUT, STUBS, toolsGateFeed(AGENTS), ...TOOLS_GATE_SRC.map(srcFile), srcFile('js/autotune.js')],
      bodyHtml: TOOLS_GATE_BODY + BODY,
      bootstrap: `window.__activity = ${JSON.stringify(activity)}; initToolsTab(); window.__done = toolsPollActivity();`,
    });
    await win.__done; await flush();
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    return win;
  }

  it('holds a queued start and runs it as its own once it starts', async () => {
    const win = await bootReal({ reportcard: false, benchmark: true, autotune: false, quality: false, agents: { a1: ['benchmark'] }, queue: {} });
    win.__runAnswer = { ok: true, queued: true, job_id: 'j1', position: 1, wait_for: 'Benchmark on gpu-01' };
    await win.AT.run();
    for (let i = 0; i < 4; i++) await flush();
    expect(win.AT.running()).toBe(false);
    expect(win.document.getElementById('atQueueNote').textContent).toContain('Queued behind Benchmark on gpu-01');
    win.__activity = { reportcard: false, benchmark: false, autotune: true, quality: false, agents: { a1: ['autotune'] },
      queue: { a1: [{ job_id: 'j1', tool: 'autotune', provider: 'llama', model_id: 'org/m', user: 'alice', mine: true, status: 'running', created: 1 }] } };
    await win.toolsPollActivity(); await flush(); await flush();
    expect(win.AT.running()).toBe(true);
    expect(win.document.getElementById('atCancelBtn').style.display).toBe('');
  });
});

describe('Quiet objective (#890)', () => {
  it('reveals a cap prefilled at 90 % of the busiest hour under load and remembers it', async () => {
    const win = await opened();
    win.AT.setObjective('quiet'); await flush();
    const row = win.document.getElementById('atCapRow'), cap = win.document.getElementById('atPowerCap');
    expect(row.style.display).not.toBe('none');
    expect(cap.value).toBe('270');
    expect(win.document.getElementById('atCapHint').textContent).toMatch(/drew 300 W under load.*12 h.*270 W/);
    cap.value = '200'; cap.dispatchEvent(new win.Event('input', { bubbles: true }));
    expect(win.__layout().atPowerCap).toBe(200);
    win.AT.setObjective('balanced');
    expect(row.style.display).toBe('none');
  });

  it('falls back to the hourly peak itself when no load was ever metered', async () => {
    const win = boot(); win.__peak = { ok: true, peak_w: 312.4, hours: 21, peak_active_w: null, active_hours: 0 };
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    win.AT.setObjective('quiet'); await flush();
    expect(win.document.getElementById('atPowerCap').value).toBe('312');
    expect(win.document.getElementById('atCapHint').textContent).toMatch(/no load-draw history.*312 W/);
  });

  it('asks for a cap when the host has no power history', async () => {
    const win = boot(); win.__peak = { ok: true, peak_w: null, hours: 0, peak_active_w: null, active_hours: 0 };
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    win.AT.setObjective('quiet'); await flush();
    expect(win.document.getElementById('atPowerCap').value).toBe('');
    expect(win.document.getElementById('atCapHint').textContent).toMatch(/no power history/i);
    await win.AT.run();
    expect(win.__alerts.pop()).toMatch(/power cap/i);
    expect(win.__fetches.some(([u, o]) => u === '/api/llm/autotune/run' && o && o.method === 'POST')).toBe(false);
  });

  it('switches the dims to the quiet set and posts the cap', async () => {
    const win = await opened();
    win.AT.setObjective('quiet'); await flush();
    const on = d => win.document.querySelector(`.at-dim[data-dim="${d}"] [data-dim-on]`).classList.contains('on');
    expect(on('kv')).toBe(false); expect(on('spec')).toBe(false); expect(on('sampling')).toBe(false);
    expect(on('threads')).toBe(true); expect(on('slots')).toBe(true);
    expect([...win.document.querySelectorAll('#atSlotChips .bl-chip.on')].map(c => c.dataset.v)).toEqual(['1', '2', '4']);
    await win.AT.run(); for (let i = 0; i < 4; i++) await flush();
    const post = win.__fetches.find(([u, o]) => u === '/api/llm/autotune/run' && o && o.method === 'POST');
    const body = JSON.parse(post[1].body);
    expect(body.objective).toBe('quiet'); expect(body.power_cap_w).toBe(270);
    expect(body.dims.kv.on).toBe(false); expect(body.dims.slots.candidates).toEqual([1, 2, 4]);
    expect(win.document.getElementById('atObjHint').textContent).toMatch(/watt/i);
  });

  it('shows watts on the stage bars, marks over-cap candidates, and reads the draw on the done pane', async () => {
    const win = await opened();
    win.AT.setObjective('quiet'); await flush();
    await win.AT.run(); for (let i = 0; i < 4; i++) await flush();
    win.__sse.onEvent({ type: 'model_start', model_id: 'org/m:Q4', objective: 'quiet', stages: ['context', 'threads', 'verify'] }, {});
    win.__sse.onEvent({ type: 'stage_start', model_id: 'org/m:Q4', stage: 'threads', candidates: [8, 16], est_s: 60 }, {});
    win.__sse.onEvent({ type: 'candidate_result', model_id: 'org/m:Q4', stage: 'threads', value: 8, ok: true, decode_tps: 90, avg_w: 180 }, {});
    win.__sse.onEvent({ type: 'candidate_result', model_id: 'org/m:Q4', stage: 'threads', value: 16, ok: true, decode_tps: 101, avg_w: 310 }, {});
    const bars = win.document.querySelectorAll('#atStageBody .at-bar');
    expect(bars[0].textContent).toContain('180 W'); expect(bars[0].classList.contains('over')).toBe(false);
    expect(bars[1].classList.contains('over')).toBe(true);
    expect(win.document.getElementById('atStageMeta').textContent).toContain('cap 270 W');
    win.__sse.onEvent({ ...DONE, objective: 'quiet', power_cap_w: 250, over_cap: false, after: { ...DONE.after, avg_w: 212.5 } }, {});
    win.__sse.onEvent({ type: 'done', ok: true }, {});
    await flush();
    expect(win.document.getElementById('atRecBig').textContent).toMatch(/213 W under the 250 W cap/);
    expect(win.document.getElementById('atGuard').textContent).toMatch(/MB free under load · 213 W/);
    win.__sse.onEvent({ ...DONE, objective: 'quiet', power_cap_w: 250, over_cap: false, after: { ...DONE.after, avg_w: 252 } }, {});
    win.__sse.onEvent({ type: 'done', ok: true }, {}); await flush();
    expect(win.document.getElementById('atRecBig').textContent).toMatch(/252 W at the 250 W cap \(252 W is within the cap's tolerance\)/);
    win.__sse.onEvent({ ...DONE, objective: 'quiet', power_cap_w: 250, over_cap: true, after: { ...DONE.after, avg_w: 290 } }, {});
    win.__sse.onEvent({ type: 'done', ok: true }, {}); await flush();
    expect(win.document.getElementById('atRecBig').innerHTML).toMatch(/class="neg">290 W<\/b> over the 250 W cap/);
  });

  it('plans the MoE stage as four measured offload counts under Quiet', async () => {
    const win = await opened();
    const dims = win.AT.dimsState(), facts = { n_expert: 128, n_layer: 48 };
    const moe = o => win.AT.planRows(o, dims, win.AT.state().pre, facts).find(r => r.stage === 'moe');
    expect(moe('quiet').desc).toBe('measure 4 offload counts for draw, fastest under the cap');
    expect(moe('quiet').est_s).toBe(4 * moe('balanced').est_s);
    const noRt = win.AT.planRows('quiet', dims, { runtime: { ok: false } }, facts).find(r => r.stage === 'moe');
    expect(noRt.desc).toMatch(/install the bench runtime/);
    expect(noRt.est_s).toBe(0);
  });

  it('sends the cap on a verify run too, since the agent requires it', async () => {
    const win = await opened();
    win.AT.setObjective('quiet'); await flush();
    await win.AT.verify(); for (let i = 0; i < 4; i++) await flush();
    const post = win.__fetches.find(([u, o]) => u === '/api/llm/autotune/run' && o && o.method === 'POST');
    expect(JSON.parse(post[1].body).power_cap_w).toBe(270);
  });

  it('surfaces the agent refusal text for an agent that predates Quiet', async () => {
    const win = await opened();
    win.AT.setObjective('quiet'); await flush();
    win.__runReply = { ok: false, detail: 'objective must be one of fit, speed, balanced, serve' };
    await win.AT.run(); for (let i = 0; i < 4; i++) await flush();
    expect(win.__alerts.pop()).toMatch(/objective must be one of/);
  });
});

describe('draft discovery (#889)', () => {
  it('drops the run-first advice once a tune has recorded that there is no head', async () => {
    const win = boot();
    const realFetch = win.fetch;
    win.fetch = (u, o) => (String(u).startsWith('/api/tools/runs')
      ? Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ runs: [{ tool: 'autotune', model_id: 'org/m:Q4', ok: true, ts: '2026-09-10T10:00:00Z', summary: { objective: 'fit', n_expert: 0, mtp_layers: 0 } }], latest: {} }) })
      : realFetch(u, o));
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    const note = win.document.getElementById('atDraftNote').textContent;
    expect(note).toMatch(/no draft on disk/);
    expect(note).not.toMatch(/Run Autotune once first/);
  });
  it('needs no draft for a model whose last tune recorded a NextN head', async () => {
    const win = boot();
    const realFetch = win.fetch;
    win.fetch = (u, o) => (String(u).startsWith('/api/tools/runs')
      ? Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ runs: [{ tool: 'autotune', model_id: 'org/m:Q4', ok: true, ts: '2026-09-10T10:00:00Z', summary: { objective: 'fit', n_expert: 0, mtp_layers: 1 } }], latest: {} }) })
      : realFetch(u, o));
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atDraftRow').style.display).toBe('none');
    expect(win.__fetches.some(([u]) => String(u).startsWith('/api/llm/draft-candidates'))).toBe(false);
    expect(win.document.querySelector('.at-dim[data-dim="spec"] [data-dim-sum]').textContent).toContain('NextN head, no draft needed');
  });
  it('lists only same-family drafts small enough to auto-detect, and hides the row on a manual pick', async () => {
    const win = boot();
    win.__pre = { ...PRE, drafts: [...PRE.drafts,
      { repo: 'org/m-0.6B-GGUF', file: 'm-0.6B-Q8_0.gguf', path: '/h/s.gguf', size: 7e8 },
      { repo: 'org/m-9B-GGUF', file: 'm-9B-Q4_K_M.gguf', path: '/h/big.gguf', size: 6e9 },
      { repo: 'org/m-0.6B-GGUF', file: 'm-0.6B-dflash.gguf', path: '/h/df.gguf', size: 3e8 }] };
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    const sel = win.document.getElementById('atDraftSel');
    expect([...sel.options].map(o => o.value)).toEqual(['auto', 'none', '/h/s.gguf']);
    expect(win.document.getElementById('atDraftRow').style.display).not.toBe('none');
    sel.value = '/h/s.gguf'; sel.dispatchEvent(new win.Event('change', { bubbles: true })); await flush();
    expect(win.document.getElementById('atDraftRow').style.display).toBe('none');
    sel.value = 'auto'; sel.dispatchEvent(new win.Event('change', { bubbles: true })); await flush();
    expect(win.document.getElementById('atDraftRow').style.display).not.toBe('none');
  });
  it('offers the Hugging Face candidate when the model has no draft on disk', async () => {
    const win = await opened();
    const row = win.document.getElementById('atDraftRow');
    expect(row.style.display).not.toBe('none');
    expect(win.document.getElementById('atDraftNote').textContent).toMatch(/no draft on disk.*Qwen3-0\.6B-Q4_K_M\.gguf.*0\.4 GB/);
    // The fixture's ledger row never recorded a head, so the offer carries the run-first advice.
    expect(win.document.getElementById('atDraftNote').textContent).toMatch(/Run Autotune once first/);
    expect(win.document.getElementById('atDraftDlBtn').style.display).not.toBe('none');
    const spec = [...win.document.querySelectorAll('#atPlanRows .at-plan-r')].find(r => r.textContent.includes('Speculative'));
    expect(spec.textContent).toMatch(/no draft yet/);
  });
  it('stays quiet when a draft is already cached or the model has a NextN head', async () => {
    const win = await opened();
    win.document.querySelector('#atModelList .mc-toggle[data-model="org/big:Q4"]').click(); win.document.querySelector('#atModelList .mc-toggle[data-model="org/m:Q4"]').click();
    await flush();
    expect(win.document.getElementById('atDraftRow').style.display).toBe('none');
    win.document.querySelector('#atModelList .mc-toggle[data-model="org/m:Q4"]').click(); win.document.querySelector('#atModelList .mc-toggle[data-model="org/big:Q4"]').click();
    win.AT.onEvent({ type: 'facts', model_id: 'org/m:Q4', n_expert: 0, n_layer: 32, mtp_layers: 1 }); await flush();
    expect(win.document.getElementById('atDraftRow').style.display).toBe('none');
  });
  it('asks only for drafts the agent would accept — an eighth of the target size', async () => {
    const win = await opened();
    const url = win.__fetches.map(([u]) => String(u)).find(u => u.startsWith('/api/llm/draft-candidates'));
    expect(url).toContain('max_bytes=' + Math.floor(PRE.sizes['org/m:Q4'] / 8));
  });
  it('explains when Hugging Face has nothing suitable', async () => {
    const win = boot(); win.__draft = { ok: true, candidate: null, reason: 'no smaller GGUF of the qwen3 family on Hugging Face' };
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atDraftNote').textContent).toMatch(/no smaller GGUF/);
    expect(win.document.getElementById('atDraftDlBtn').style.display).toBe('none');
  });
  it('says it is looking while the lookup is in flight, never that it failed', async () => {
    const win = boot(); const real = win.fetch; let release;
    win.fetch = (u, o) => String(u).startsWith('/api/llm/draft-candidates')
      ? new Promise(r => { release = () => r({ ok: true, json: () => Promise.resolve({ ok: true, candidate: { repo: 'unsloth/Qwen3-0.6B-GGUF', file: 'Qwen3-0.6B-Q4_K_M.gguf', size_bytes: 420e6 } }) }); })
      : real(u, o);
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    expect(win.document.getElementById('atDraftNote').textContent).toMatch(/looking for one on Hugging Face/);
    expect(win.document.getElementById('atDraftDlBtn').style.display).toBe('none');
    release(); for (let i = 0; i < 4; i++) await flush();
    expect(win.document.getElementById('atDraftNote').textContent).toMatch(/Qwen3-0\.6B-Q4_K_M\.gguf/);
    expect(win.document.getElementById('atDraftDlBtn').style.display).not.toBe('none');
  });
  it('never renders or downloads one model\'s candidate under another', async () => {
    const win = boot(); const real = win.fetch; const pending = {};
    win.__pre = { ...PRE, drafts_for: { 'org/m:Q4': null, 'org/big:Q4': null } };
    win.fetch = (u, o) => {
      const s = String(u);
      if (!s.startsWith('/api/llm/draft-candidates')) return real(u, o);
      const mid = decodeURIComponent(s.split('model_id=')[1].split('&')[0]);
      return new Promise(r => { pending[mid] = () => r({ ok: true, json: () => Promise.resolve({ ok: true, candidate: { repo: `repo-for-${mid}`, file: `${mid}.gguf`, size_bytes: 1e9 } }) }); });
    };
    win.AT.onOpen('org/m:Q4'); for (let i = 0; i < 6; i++) await flush();
    win.document.querySelector('#atModelList .mc-toggle[data-model="org/big:Q4"]').click();
    win.document.querySelector('#atModelList .mc-toggle[data-model="org/m:Q4"]').click();
    await flush();
    pending['org/m:Q4'](); for (let i = 0; i < 4; i++) await flush();
    win.AT.onEvent({ type: 'facts', model_id: 'org/other', n_expert: 0 }); await flush();
    const note = win.document.getElementById('atDraftNote');
    expect(note.textContent).not.toContain('org/m:Q4.gguf');
    expect(note.textContent).toMatch(/looking for one on Hugging Face/);
    await win.AT.downloadDraft(); await flush();
    expect(win.__fetches.find(([u]) => u === '/api/llm/download')).toBeUndefined();
    pending['org/big:Q4'](); for (let i = 0; i < 4; i++) await flush();
    expect(note.textContent).toContain('org/big:Q4.gguf');
  });
  it('downloads with one click, streams progress into the row, and refreshes the draft list on completion', async () => {
    const win = await opened();
    await win.AT.downloadDraft(); await flush();
    const post = win.__fetches.find(([u, o]) => u === '/api/llm/download' && o && o.method === 'POST');
    expect(JSON.parse(post[1].body)).toEqual({ repo: 'unsloth/Qwen3-0.6B-GGUF', patterns: ['Qwen3-0.6B-Q4_K_M.gguf'] });
    expect(win.document.getElementById('atDraftDlBtn').disabled).toBe(true);
    win.__dl.onmessage({ data: JSON.stringify({ type: 'line', text: 'Qwen3-0.6B-Q4_K_M.gguf: 41%', progress: true }) });
    expect(win.document.getElementById('atDraftNote').textContent).toContain('41%');
    win.__pre = { ...PRE, drafts: [...PRE.drafts, { repo: 'org/m-0.6B-GGUF', file: 'm-0.6B-Q4_K_M.gguf', path: '/h/c.gguf', size: 420e6 }],
                  drafts_for: { ...PRE.drafts_for, 'org/m:Q4': { repo: 'unsloth/Qwen3-0.6B-GGUF', file: 'Qwen3-0.6B-Q4_K_M.gguf', size: 420e6 } } };
    win.__dl.onmessage({ data: JSON.stringify({ type: 'done', ok: true }) });
    for (let i = 0; i < 4; i++) await flush();
    expect(win.__dl.closed).toBe(true);
    expect(win.document.getElementById('atDraftRow').style.display).toBe('none');
    expect([...win.document.getElementById('atDraftSel').options].some(o => o.textContent.includes('m-0.6B-Q4_K_M.gguf'))).toBe(true);
  });
});

const VLLM_PRE = {
  ok: true, provider: 'vllm', busy: false, unit_active: true, quality_active: false, autotune_active: false,
  server: { up: true, url: 'http://localhost:8000', provider: 'vllm', models: [{ id: 'org/model-8b', status: 'loaded' }], loaded_id: 'org/model-8b', slots_idle: 4, slots_total: 4, spec: null, build: '0.30.0' },
  models: [{ key: 'org/model-8b', loaded: true, type: 'llm' }],
  config: { max_model_len: 8192, max_num_seqs: 4, gpu_memory_utilization: 0.85 },
  runtime: { ok: true, python: '/p', script: '/s' }, drafts_for: {}, ram_total_mb: 8192, free_mb: null, vram_total_mb: null,
};
const VLLM_BOOT = `window.__pre = ${JSON.stringify(VLLM_PRE)};
  window.toolsTarget = () => ({ provider: 'vllm', agent: 'V1' });
  window.toolsUrl = (p) => p + (p.indexOf('?') >= 0 ? '&' : '?') + 'provider=vllm&agent=V1';`;

async function openedVllm() {
  const win = boot(VLLM_BOOT);
  win.AT.onOpen();
  for (let i = 0; i < 6; i++) await flush();
  return win;
}

describe('AT vLLM server states (#1421)', () => {
  const banner = async (vllm) => {
    const pre = { ...VLLM_PRE, server: { up: false, models: [], loaded_id: null }, models: [] };
    const win = runHarness({ sources: [LAYOUT, STUBS, fnSrc(srcFile('js/foundation.js'), '_esc'),
      blockSrc(srcFile('js/vllm.js'), '// ===== vLLM settings notices (#1421) begin', '// ===== vLLM settings notices (#1421) end'),
      srcFile('js/lib/spread.js'), srcFile('js/autotune.js')], bodyHtml: BODY,
      bootstrap: VLLM_BOOT + ` window.__pre = ${JSON.stringify(pre)}; const _f = window.fetch;
        window.fetch = (u, o) => String(u).startsWith('/api/vllm/metrics') ? Promise.resolve({ ok: true, json: () => Promise.resolve(${JSON.stringify({ agent_online: true, vllm })}) }) : _f(u, o);` });
    win.AT.onOpen();
    for (let i = 0; i < 8; i++) await flush();
    expect(win.document.getElementById('atPreflight').style.display).toBe('');
    expect(win.document.getElementById('atRunBtn').disabled).toBe(true);
    return win.document.getElementById('atPreflightMsg').textContent;
  };
  it('says what the server is doing and how to start it', async () => {
    expect(await banner({ state: 'starting', settings: { controllable: true } })).toBe('vLLM server is starting. Loading a model can take several minutes.');
    expect(await banner({ state: 'stopped', settings: { controllable: true } })).toBe('vLLM server is not running. Start it on the vLLM tab, then come back.');
    expect(await banner({ state: 'down', settings: { controllable: false, container: true } })).toBe('vLLM server is not running. Start it with Docker.');
    expect(await banner({ state: 'running', settings: { controllable: true, needs_key: true } })).toContain('needs an API key');
    expect(await banner({ state: 'down' })).toBe('vLLM server is not running. Start it on the vLLM tab, then come back.');
  });
  const following = async (state = 'starting') => {
    const down = { ...VLLM_PRE, server: { up: false, models: [], loaded_id: null }, models: [] };
    const win = runHarness({ sources: [LAYOUT, STUBS, fnSrc(srcFile('js/foundation.js'), '_esc'),
      blockSrc(srcFile('js/vllm.js'), '// ===== vLLM settings notices (#1421) begin', '// ===== vLLM settings notices (#1421) end'),
      srcFile('js/lib/spread.js'), srcFile('js/autotune.js')], bodyHtml: BODY,
      bootstrap: VLLM_BOOT + ` window.__pre = ${JSON.stringify(down)}; window.__v = { state: '${state}', settings: { controllable: true } };
        window.__due = []; const _st = window.setTimeout.bind(window); window.setTimeout = (f, ms) => (ms === 5000 ? window.__due.push(f) : _st(f, ms));
        const _f = window.fetch;
        window.fetch = (u, o) => String(u).startsWith('/api/vllm/metrics') ? Promise.resolve({ ok: true, json: () => Promise.resolve({ agent_online: true, vllm: window.__v }) }) : _f(u, o);` });
    const settle = async () => { for (let i = 0; i < 12; i++) await flush(); };
    win.document.getElementById('toolsModAt').style.display = 'block';
    win.AT.onOpen(); await settle();
    return { win, settle };
  };
  it('follows a starting server and reopens with its model once it answers', async () => {
    const { win, settle } = await following();
    expect(win.__due, 'after open').toHaveLength(1);
    win.__due.shift()(); await settle();
    expect(win.__due).toHaveLength(1);
    win.__pre = VLLM_PRE; win.__v = { state: 'running', settings: { controllable: true } };
    win.__due.shift()(); await settle();
    expect(win.document.getElementById('atPreflight').style.display).toBe('none');
    expect(win.document.querySelectorAll('#atModelList .mc-toggle').length).toBeGreaterThan(0);
    expect(win.__due).toHaveLength(0);
  });
  it('follows a stopping server until it has stopped', async () => {
    const { win, settle } = await following('stopping');
    const msg = () => win.document.getElementById('atPreflightMsg').textContent;
    expect(msg()).toBe('vLLM server is stopping. This can take up to 3 minutes.');
    expect(win.document.getElementById('atRunBtn').disabled).toBe(true);
    expect(win.__due).toHaveLength(1);
    win.__v = { state: 'stopped', settings: { controllable: true } };
    win.__due.shift()(); await settle();
    expect(msg()).toBe('vLLM server is not running. Start it on the vLLM tab, then come back.');
    expect(win.__due).toHaveLength(0);
  });
  it('follows a server that is being checked again', async () => {
    const { win, settle } = await following();
    win.__v = { state: 'running', settings: { controllable: true, needs_key: true, rechecking: true } };
    win.__due.shift()(); await settle();
    expect(win.document.getElementById('atPreflightMsg').textContent).toBe('The agent is checking the vLLM server again. Try again in a few seconds.');
    expect(win.__due).toHaveLength(1);
  });
  it('a failed read does not reopen the page from an old answer', async () => {
    const { win, settle } = await following();
    // One good answer is kept, then every preflight read fails while the server loads again.
    win.__pre = VLLM_PRE;
    win.__due.shift()(); await settle();
    expect(win.__due).toHaveLength(0);
    let opens = 0;
    const f = win.fetch;
    win.fetch = (u, o) => {
      if (String(u).startsWith('/api/tools/runs')) opens++;
      return String(u).startsWith('/api/llm/autotune/preflight') ? Promise.reject(new Error('x')) : f(u, o);
    };
    win.AT.onOpen(); await settle();
    expect(win.__due).toHaveLength(1);
    opens = 0;
    for (let i = 0; i < 3; i++) { win.__due.shift()(); await settle(); }
    expect(opens).toBe(0);
    expect(win.document.getElementById('atPreflightMsg').textContent).toContain('is starting');
  });
  it('a late reply for the last host is dropped', async () => {
    const { win, settle } = await following();
    const f = win.fetch, held = [];
    let host = 'V1';
    win.toolsTarget = () => ({ provider: 'vllm', agent: host });
    // The first host's reads wait; the second host answers at once.
    win.fetch = (u, o) => {
      if (!/autotune\/preflight|vllm\/metrics/.test(String(u)) || host !== 'V1') return f(u, o);
      return new Promise(r => held.push(() => r({ ok: true, json: () => Promise.resolve(String(u).includes('metrics')
        ? { agent_online: true, vllm: { state: 'starting', settings: { controllable: true } } }
        : { ...VLLM_PRE, server: { up: false }, models: [] }) })));
    };
    win.__due.shift()(); await settle();
    win.AT.onOpen(); await settle();
    host = 'V2';
    win.__pre = VLLM_PRE; win.__v = { state: 'running', settings: { controllable: true } };
    win.AT.onOpen(undefined, { retarget: true }); await settle();
    const shows = () => [win.document.getElementById('atPreflight').style.display, win.document.getElementById('atRunBtn').disabled,
      win.document.querySelectorAll('#atModelList .mc-toggle').length > 0];
    expect(shows()).toEqual(['none', false, true]);
    expect(held.length).toBeGreaterThan(0);
    for (let i = 0; i < 10 && held.length; i++) { held.shift()(); await settle(); }
    expect(shows()).toEqual(['none', false, true]);
    expect(win.__due).toHaveLength(0);
  });
});

describe('AT vLLM target (#894)', () => {
  it('applies the vLLM stage maps, rows and labels', async () => {
    const win = await openedVllm();
    const d = win.document;
    const row = k => d.querySelector(`.at-dim[data-dim="${k}"]`).style.display;
    expect(row('seqs')).toBe(''); expect(row('kvdtype')).toBe(''); expect(row('prefix')).toBe(''); expect(row('spec')).toBe('');
    expect(row('flash')).toBe('none'); expect(row('slots')).toBe('none'); expect(row('kv')).toBe('none'); expect(row('sampling')).toBe('none');
    expect(d.getElementById('atTargetMb').closest('[data-prov]').style.display).toBe('none');
    expect(d.getElementById('atKvBudget').closest('[data-prov]').style.display).toBe('');
    expect(d.getElementById('atKvBudget').value).toBe('85');
    expect(d.getElementById('atKvBudgetVal').textContent).toBe('85 %');
    expect(d.querySelector('#atObjSeg button[data-obj="quiet"]').style.display).toBe('none');
    expect(d.getElementById('atRestartLbl').textContent).toBe('Restart server after apply');
    expect(d.querySelector('.at-dim[data-dim="context"] .n').textContent).toBe('Context length');
    expect(d.getElementById('atBatchGrp').style.display).toBe('none');
    expect(d.getElementById('atProfileBtn').style.display).toBe('none');
    expect(d.getElementById('atCopyArgsBtn').style.display).toBe('none');
    expect(d.getElementById('atDraftSel').closest('[data-prov]').style.display).toBe('none');
    expect(d.getElementById('atVllmDraft').closest('[data-prov]').style.display).toBe('');
    expect([...d.querySelectorAll('#atModelList .mc-toggle[data-model]')].map(b => b.dataset.model)).toEqual(['org/model-8b']);
    expect(d.getElementById('atPreflight').style.display).toBe('none');
    expect(d.getElementById('atRunBtn').disabled).toBe(false);
    expect(d.querySelector('.at-dim[data-dim="seqs"] [data-dim-sum]').textContent).toBe('1 · 4 · 8');
    expect(d.querySelector('.at-dim[data-dim="context"] [data-dim-sum]').textContent).toBe('probe 4,096 · 1× concurrency · 100 % KV');
  });

  it('plans the vLLM stages and posts the request body', async () => {
    const win = await openedVllm();
    const rows = win.AT.planRows('serve', win.AT.dimsState(), win.__pre);
    expect(rows.map(r => r.stage)).toEqual(['context', 'seqs', 'kvdtype', 'spec', 'prefix', 'verify']);
    expect(rows.map(r => r.flag)).toEqual(['--max-model-len', '--max-num-seqs', '--kv-cache-dtype', '--speculative-config', '--enable-prefix-caching', '']);
    expect(rows.find(r => r.stage === 'seqs').desc).toContain('highest aggregate');
    expect(rows.every(r => r.on && r.est_s > 0)).toBe(true);
    win.document.querySelector('#atModelList .mc-toggle[data-model]').classList.add('on');
    win.document.getElementById('atVllmDraft').value = 'org/draft-1b';
    await win.AT.run();
    await flush();
    const [url, opts] = win.__fetches.find(([u]) => u.startsWith('/api/llm/autotune/run'));
    expect(url).toBe('/api/llm/autotune/run?provider=vllm&agent=V1');
    const body = JSON.parse(opts.body);
    expect(body.model_ids).toEqual(['org/model-8b']);
    expect(body.gpu_memory_utilization).toBe(0.85);
    expect(body.power_cap_w).toBeUndefined();
    expect(body.dims.context).toEqual({ on: true, probe_len: 4096, concurrency: 1, kv_fraction: 1 });
    expect(body.dims.seqs).toEqual({ on: true, candidates: [1, 4, 8] });
    expect(body.dims.kvdtype).toEqual({ on: true, candidates: ['auto', 'fp8'] });
    expect(body.dims.spec).toEqual({ on: true, types: ['auto'], draft_model: 'org/draft-1b' });
    expect(body.dims.prefix).toEqual({ on: true, candidates: [true, false] });
    expect(win.__sse.url).toBe('/api/llm/autotune/stream?provider=vllm&agent=V1');
  });

  it('renders KV capacity, the recommendation and a rejected candidate from the stream', async () => {
    const win = await openedVllm();
    const d = win.document;
    const ev = m => win.AT.onEvent(m);
    ev({ type: 'model_start', model_id: 'org/model-8b', objective: 'balanced', mode: 'tune', provider: 'vllm', stages: ['context', 'kvdtype', 'verify'] });
    ev({ type: 'stage_start', model_id: 'org/model-8b', stage: 'context', candidates: [4096], est_s: 120 });
    ev({ type: 'candidate_start', model_id: 'org/model-8b', stage: 'context', value: 4096 });
    ev({ type: 'kv_capacity', model_id: 'org/model-8b', tokens: 230528 });
    ev({ type: 'recommendation', model_id: 'org/model-8b', max_model_len: 230400, kv_tokens: 230528, concurrency: 1, kv_fraction: 1 });
    ev({ type: 'candidate_result', model_id: 'org/model-8b', stage: 'context', value: 4096, ok: true, ctx: 4096, kv_tokens: 230528, decode_tps: 23.4 });
    expect(d.getElementById('atStageBody').textContent).toContain('230,528');
    expect(d.getElementById('atStageBody').textContent).toContain('230,400');
    ev({ type: 'stage_done', model_id: 'org/model-8b', stage: 'context', choice: '8192', reason: 'kept 8,192', seconds: 100, loads: 1 });
    ev({ type: 'stage_start', model_id: 'org/model-8b', stage: 'kvdtype', candidates: ['auto', 'fp8'], est_s: 180 });
    ev({ type: 'candidate_rejected', model_id: 'org/model-8b', stage: 'kvdtype', value: 'fp8', reason: 'ValueError: fp8 KV cache is not supported on CPU' });
    ev({ type: 'candidate_result', model_id: 'org/model-8b', stage: 'kvdtype', value: 'fp8', ok: false, error: 'ValueError: fp8 KV cache is not supported on CPU' });
    expect(d.getElementById('atLog').textContent).toContain('fp8 rejected · ValueError');
    expect(d.getElementById('atStageMeta').textContent).toContain('--kv-cache-dtype');
    ev({ type: 'rollback_failed', error: 'sudo refused' });
    expect(d.getElementById('atLog').textContent).toContain('rollback failed · sudo refused');
  });

  it('apply rewrites ExecStart flags for vLLM', async () => {
    const win = await openedVllm();
    const args = [{ flag: '--host', value: '127.0.0.1', bool: false }, { flag: '--max-model-len=8192', value: null, bool: true },
                  { flag: '--enable-prefix-caching', value: null, bool: true }, { flag: '-sc', value: '{"method":"ngram"}', bool: false }];
    const rows = [{ key: 'max_model_len', flag: '--max-model-len', value: 230400, recommended: '230400' },
                  { key: 'enable_prefix_caching', flag: '--enable-prefix-caching', value: false, recommended: 'false' },
                  { key: 'speculative_config', flag: '--speculative-config', value: null, recommended: '' }];
    expect(win.AT.vllmArgsWith(args, rows)).toEqual([
      { flag: '--host', value: '127.0.0.1', bool: false },
      { flag: '--max-model-len', value: '230400', bool: false },
      { flag: '--no-enable-prefix-caching', value: null, bool: true }]);
    // Underscore spellings are the same flag; a null prefix value drops the flag rather than disabling caching.
    expect(win.AT.vllmArgsWith([{ flag: '--max_model_len', value: '8192', bool: false }, { flag: '--enable-prefix-caching', value: null, bool: true }],
      [{ key: 'max_model_len', flag: '--max-model-len', value: 4096, recommended: '4096' }, { key: 'enable_prefix_caching', flag: '--enable-prefix-caching', value: null, recommended: '' }]))
      .toEqual([{ flag: '--max-model-len', value: '4096', bool: false }]);
    win.AT.onEvent({ type: 'model_start', model_id: 'org/model-8b', objective: 'balanced', mode: 'tune', provider: 'vllm', stages: ['context', 'verify'] });
    win.AT.onEvent({ type: 'model_done', model_id: 'org/model-8b', ok: true, provider: 'vllm', objective: 'balanced', mode: 'tune', stages: [], verify: { ok: true, seconds: 60 },
      before: { decode_tps: 20, ctx: 4096 }, after: { decode_tps: 24, ctx: 230400 }, base_config: { max_model_len: 8192 },
      changes: [{ key: 'max_model_len', flag: '--max-model-len', current: '8192', recommended: '230400', value: 230400, source: 'measured', evidence: 'x', selected: true },
                { key: 'speculative_config', flag: '--speculative-config', current: '', recommended: '{"method":"ngram","num_speculative_tokens":5,"prompt_lookup_max":4}', value: { method: 'ngram', num_speculative_tokens: 5, prompt_lookup_max: 4 }, source: 'measured', evidence: 'y', selected: true }] });
    win.AT.onEvent({ type: 'done', ok: true, cancelled: false, count: 1 });
    await flush();
    expect(win.document.getElementById('atRecMsg').textContent).toContain('service file');
    const res = await win.AT.apply();
    expect(res).toEqual({ ok: true });
    const [url, opts] = win.__fetches.find(([u, o]) => u.startsWith('/api/vllm/server/svcconfig') && o && o.method === 'POST');
    expect(url).toBe('/api/vllm/server/svcconfig?provider=vllm&agent=V1');
    const body = JSON.parse(opts.body);
    expect(body.restart).toBe(true);
    expect(body.binary).toBe('/opt/vllm/venv/bin/vllm serve org/model-8b');
    expect(body.args).toEqual([{ flag: '--speculative-config', value: '{"method":"ngram","num_speculative_tokens":5,"prompt_lookup_max":4}', bool: false },
      { flag: '--host', value: '127.0.0.1', bool: false }, { flag: '--max-model-len', value: '230400', bool: false },
      { flag: '--enable-prefix-caching', value: null, bool: true }]);
    expect(win.document.getElementById('atRecMsg').textContent).toContain('restarted the vLLM server');
  });

  it('apply keeps every other start-command row in place (#1421)', async () => {
    const win = await openedVllm();
    const row = text => { const [flag, value] = text.split(' '); return { flag, value: value || null, bool: !value }; };
    const seqs = value => [{ key: 'max_num_seqs', flag: '--max-num-seqs', value, recommended: String(value) }];
    const run = (before, value) => win.AT.vllmArgsWith(before.map(row), seqs(value));
    expect(run(['--max-num-seqs 4', 'org/m', '--port 1'], 8)).toEqual(['--max-num-seqs 8', 'org/m', '--port 1'].map(row));
    expect(run(['--lora-modules a=/x', 'b=/y'], 8)).toEqual(['--max-num-seqs 8', '--lora-modules a=/x', 'b=/y'].map(row));
    expect(run(['--port 1', '--max-num-seqs 4', 'org/m'], null)).toEqual(['--port 1', 'org/m'].map(row));
    expect(() => run(['--lora-modules a=/x', '--max-num-seqs 4', 'org/m'], null)).toThrow(/org\/m/);
    expect(() => run(['--new-list a', 'b', '--max-num-seqs 4', 'org/m'], null)).toThrow(/org\/m/);
    expect(() => run(['--device-ids 0', '--max-num-seqs 4', 'org/m'], null)).toThrow(/org\/m/);
    expect(run(['--middleware a', '--max-num-seqs 4', 'org/m'], null)).toEqual(['--middleware a', 'org/m'].map(row));
    expect(run(['--lora-modules=a=/x', 'org/m', '--max-num-seqs 4', 'b'], null)).toEqual(['--lora-modules=a=/x', 'org/m', 'b'].map(row));
    expect(run(['--max-num-seqs=4', 'org/m', '--port 1'], 8)).toEqual(['--max-num-seqs 8', 'org/m', '--port 1'].map(row));
    expect(run(['--max-num-seqs=4', 'org/m', '--port 1'], null)).toEqual(['org/m', '--port 1'].map(row));
    // An older agent sends the model as the value of the flag before it.
    expect(run(['--max-num-seqs=4 org/m', '--port 1'], 8)).toEqual(['--max-num-seqs 8', 'org/m', '--port 1'].map(row));
  });

  it('apply refuses a flag spelling that would beat the tuned one (#1421)', async () => {
    const win = await openedVllm();
    const row = text => { const [flag, value] = text.split(' '); return { flag, value: value || null, bool: !value }; };
    const run = (text, flag, value) => win.AT.vllmArgsWith([row(text)], [{ flag, value, recommended: '' }]);
    [['--max-model-l 8192', '--max-model-len'], ['--max-model-l=8192', '--max-model-len'], ['--max_model_l 8192', '--max-model-len'],
     ['--no-enable-prefix', '--enable-prefix-caching'], ['--speculative-config.method x', '--speculative-config'],
     ['--speculative_config.method=a.b', '--speculative-config'], ['-sc.method x', '--speculative-config'],
     ['--speculative-conf.method x', '--speculative-config']].forEach(([text, flag]) => {
      expect(() => run(text, flag, 'v')).toThrow(text.split(/[ =]/)[0]);
      expect(() => run(text, flag, null)).toThrow(flag);
      expect(run(text, '--max-num-seqs', 8)).toEqual([row('--max-num-seqs 8'), row(text)]);
    });
    expect(run('--kv-cache-dtype-skip-layers 1', '--kv-cache-dtype', 'fp8')).toHaveLength(2);
  });

  it('a refused apply tells the operator why and sends nothing (#1421)', async () => {
    const win = await openedVllm();
    win.__svc = { ok: true, binary: '/v/bin/vllm serve org/model-8b', args: [{ flag: '--max-model-l', value: '8192', bool: false }] };
    win.AT.onEvent({ type: 'model_done', model_id: 'org/model-8b', ok: true, provider: 'vllm', objective: 'balanced', mode: 'tune', stages: [], verify: { ok: true, seconds: 60 },
      before: { decode_tps: 20, ctx: 4096 }, after: { decode_tps: 24, ctx: 230400 }, base_config: { max_model_len: 8192 },
      changes: [{ key: 'max_model_len', flag: '--max-model-len', current: '8192', recommended: '230400', value: 230400, source: 'measured', evidence: 'x', selected: true }] });
    win.AT.onEvent({ type: 'done', ok: true, cancelled: false, count: 1 });
    await flush();
    const res = await win.AT.apply();
    expect(res).toEqual({ ok: false, step: 'write server config' });
    const msg = win.document.getElementById('atRecMsg').textContent;
    expect(msg).toContain('--max-model-l');
    expect(msg).toContain('service file by hand');
    expect(win.document.getElementById('atApplyBtn').disabled).toBe(false);
    expect(win.__fetches.some(([u, o]) => u.startsWith('/api/vllm/server/svcconfig') && o && o.method === 'POST')).toBe(false);
  });

  it('an operator sees that applying needs an admin and apply() refuses (#1208)', async () => {
    const win = await openedVllm();
    win._me = { admin_access: false };
    win.AT.onEvent({ type: 'model_done', model_id: 'org/model-8b', ok: true, provider: 'vllm', objective: 'balanced', mode: 'tune', stages: [], verify: { ok: true, seconds: 60 },
      before: { decode_tps: 20, ctx: 4096 }, after: { decode_tps: 24, ctx: 230400 }, base_config: { max_model_len: 8192 },
      changes: [{ key: 'max_model_len', flag: '--max-model-len', current: '8192', recommended: '230400', value: 230400, source: 'measured', evidence: 'x', selected: true }] });
    win.AT.onEvent({ type: 'done', ok: true, cancelled: false, count: 1 });
    await flush();
    expect(win.document.getElementById('atRecMsg').textContent).toContain('needs an admin');
    expect(win.document.getElementById('atApplyBtn').disabled).toBe(true);
    const posts = win.__fetches.filter(([u, o]) => u.startsWith('/api/vllm/server/svcconfig') && o && o.method === 'POST').length;
    const res = await win.AT.apply();
    expect(res).toEqual({ ok: false, step: 'admin role required' });
    expect(win.__fetches.filter(([u, o]) => u.startsWith('/api/vllm/server/svcconfig') && o && o.method === 'POST').length).toBe(posts);
  });
});

describe('AT conditions card + comparison (#1302)', () => {
  const COND_A = { hardware: { gpu: '7900 XTX', driver: 'amdgpu 6.12.0' }, backend: { name: 'llama.cpp', build: 'b1' } };
  const COND_B = { ...COND_A, backend: { name: 'llama.cpp', build: 'b2' } };
  const ROWS = [
    { tool: 'autotune', model_id: 'org/m:Q4', agent_id: 'a1', run_id: 'cur', ts: '2026-10-18T10:00:00Z', ok: true, summary: { decode_tps: 33 }, conditions: COND_B },
    { tool: 'autotune', model_id: 'org/m:Q4', agent_id: 'a1', run_id: 'old', ts: '2026-10-17T10:00:00Z', ok: true, summary: { decode_tps: 30 }, conditions: COND_A },
  ];
  // Real conditions + toolcards libs over the TC stub; ledger reply per test.
  function bootCond(rows) {
    const extra = `
      window.toolsTarget = () => ({ provider: 'llama', agent: 'a1' });
      window.__runsReply = ${JSON.stringify(rows)};
      const _f = window.fetch;
      window.fetch = function (url, opts) {
        if (String(url).startsWith('/api/tools/runs?tool=')) {
          window.__fetches.push([String(url), opts]);
          if (window.__runsReply === null) return Promise.reject(new Error('down'));
          const body = { runs: window.__runsReply };
          return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
        }
        return _f(url, opts);
      };`;
    return runHarness({ sources: [LAYOUT, STUBS, extra, srcFile('js/lib/spread.js'), srcFile('js/lib/modelcards.js'), srcFile('js/lib/conditions.js'),
      srcFile('js/lib/toolcards.js'), srcFile('js/autotune.js')], bodyHtml: BODY });
  }
  const done = (o) => ({ model_id: 'org/m:Q4', run_id: 'cur', ok: true, objective: 'balanced', before: { decode_tps: 30 }, after: { decode_tps: 33, ctx: 32768 }, changes: [], stages: [], conditions: COND_B, ...o });

  it('shows the conditions card with a picker of earlier ledger rows and renders the comparison', async () => {
    const win = bootCond(ROWS);
    const d = win.document;
    win.AT._debugDone(done());
    for (let i = 0; i < 3; i++) await flush();
    expect(d.getElementById('atCondCard').style.display).toBe('');
    expect(d.querySelector('#atCond details.cond-block')).not.toBeNull();
    const q = win.__fetches.filter(([u]) => u.startsWith('/api/tools/runs?tool='));
    expect(q.length).toBe(1);
    const p = new URL(q[0][0], 'http://x').searchParams;
    expect([p.get('tool'), p.get('model_id'), p.get('agent_id')]).toEqual(['autotune', 'org/m:Q4', 'a1']);
    const sel = d.getElementById('atCompare');
    expect(sel.options.length).toBe(2);                 // "none" + the earlier run; the current run_id is left out
    expect(sel.options[1].value).toBe('old');
    expect(sel.options[1].textContent).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2} · 30\.0 t\/s$/);
    sel.value = sel.options[1].value; sel.dispatchEvent(new win.Event('change'));
    await flush();
    const host = d.getElementById('atCompareHost');
    expect(host.textContent).toContain('Compare · Autotune · org/m:Q4');
    expect(host.textContent).toContain('Conditions');
    win.AT.compareChange('');
    expect(host.innerHTML).toBe('');
    win.AT._debugDone(done({ before: {}, after: {}, conditions: undefined, run_id: 'x2' }));
    expect(d.getElementById('atCondCard').style.display).toBe('none');
  });

  it('keeps the picker without conditions and disables it when there are no earlier runs', async () => {
    const win = bootCond([ROWS[0]]);
    const d = win.document;
    win.AT._debugDone(done({ conditions: undefined }));
    for (let i = 0; i < 3; i++) await flush();
    expect(d.getElementById('atCondCard').style.display).toBe('');
    expect(d.getElementById('atCond').innerHTML).toBe('');
    const sel = d.getElementById('atCompare');
    expect(sel.disabled).toBe(true);
    expect([...sel.options].map(o => o.textContent)).toEqual(['no earlier runs']);
  });

  it('a failed ledger read leaves the picker disabled', async () => {
    const win = bootCond(null);
    win.AT._debugDone(done());
    for (let i = 0; i < 3; i++) await flush();
    const sel = win.document.getElementById('atCompare');
    expect(sel.disabled).toBe(true);
  });

  it('records conditions with the ledger run on model_done', async () => {
    const win = await opened();
    win.AT.onEvent({ type: 'model_done', model_id: 'org/m:Q4', ok: true, run_id: 'r9', after: { decode_tps: 33 }, conditions: COND_B });
    await flush();
    const post = win.__fetches.find(([u, o]) => u === '/api/tools/runs' && o && o.method === 'POST');
    expect(JSON.parse(post[1].body).conditions).toEqual(COND_B);
  });

  it('clears the conditions card when a new run starts', async () => {
    const win = bootCond(ROWS);
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    win.AT._debugDone(done());
    for (let i = 0; i < 3; i++) await flush();
    await win.AT.run();
    await flush();
    const d = win.document;
    expect(d.getElementById('atCondCard').style.display).toBe('none');
    expect(d.getElementById('atCond').innerHTML).toBe('');
    expect(d.getElementById('atCompareHost').innerHTML).toBe('');
  });

  it('hides the diff Clear button in the comparison host', () => {
    expect(srcFile('css/autotune.css')).toMatch(/\.at-compare \[data-diff="clear"\]\s*\{\s*display:\s*none/);
    expect(srcFile('index.html')).toMatch(/id="atCondCard"[\s\S]{0,600}class="[^"]*at-compare[^"]*" id="atCompareHost"/);
  });
});

describe('Builds row (#1395)', () => {
  const VK = { path: '/opt/vk/build/bin/llama-server', dir: '/opt/vk/build/bin', name: 'vk', active: true, backend: 'Vulkan', ok: true };
  const ROCM = { path: '/opt/rocm/build/bin/llama-server', dir: '/opt/rocm/build/bin', name: 'rocm', active: false, backend: 'ROCm', ok: true };
  async function openedBuilds(admin) {
    const win = runHarness({ sources: [LAYOUT, STUBS, srcFile('js/lib/spread.js'), srcFile('js/lib/buildpick.js'), srcFile('js/autotune.js')], bodyHtml: BODY,
      bootstrap: `window._me = { admin_access: ${admin} }; window.__builds = ${JSON.stringify([VK, ROCM])};` });
    win.AT.onOpen('org/m:Q4');
    for (let i = 0; i < 6; i++) await flush();
    return win;
  }
  const pickRocm = (win) => { const inp = [...win.document.querySelectorAll('#atBuilds input')].find(i => i.value === ROCM.path);
    inp.checked = true; inp.dispatchEvent(new win.Event('change')); };

  it('shows the row to a non-admin, with no switch note, and the run body carries builds', async () => {
    const win = await openedBuilds(false);
    expect(win.document.getElementById('atBuilds').style.display).toBe('');
    pickRocm(win);
    expect(win.document.querySelector('#atBuilds .bp-note').textContent).toBe('');
    await win.AT.run();
    await flush();
    const body = JSON.parse(win.__fetches.find(f => f[0] === '/api/llm/autotune/run')[1].body);
    expect(body.builds).toEqual([VK.path, ROCM.path]);
  });

  it('no builds field with the active build only', async () => {
    const win = await openedBuilds(true);
    await win.AT.run();
    await flush();
    const body = JSON.parse(win.__fetches.find(f => f[0] === '/api/llm/autotune/run')[1].body);
    expect('builds' in body).toBe(false);
  });

  it('logs each build and keeps one result per model and build', async () => {
    const win = await openedBuilds(true);
    pickRocm(win);
    await win.AT.run();
    await flush();
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'build_start', build: 'vk', path: VK.path, index: 0, total: 2 });
    ev({ type: 'model_done', ok: true, build: 'vk', build_path: VK.path, objective: 'balanced', changes: [], stages: [] });
    ev({ type: 'build_start', build: 'rocm', path: ROCM.path, index: 1, total: 2 });
    ev({ type: 'model_done', ok: true, run_id: 'r1', stored_run_id: 'r1-2', build: 'rocm', build_path: ROCM.path, objective: 'balanced', changes: [], stages: [] });
    ev({ type: 'done', ok: true });
    await flush();
    expect(win.document.getElementById('atLog').textContent).toContain('Build 2 of 2: rocm');
    const chips = [...win.document.querySelectorAll('#atDoneModels .bl-chip')].map(c => c.textContent);
    expect(chips).toEqual(['org/m:Q4 · vk', 'org/m:Q4 · rocm']);
    const posts = win.__fetches.filter(([u, o]) => u === '/api/tools/runs' && o && o.method === 'POST').map(([, o]) => JSON.parse(o.body));
    expect(posts.map(p => [p.run_id, p.build_name])).toEqual([['', 'vk'], ['r1-2', 'rocm']]);
  });

  it('escapes a build name in the result chips and the log', async () => {
    const win = await openedBuilds(true);
    pickRocm(win);
    await win.AT.run();
    await flush();
    const bad = '<img src=x onerror=1>';
    const ev = (m) => win.__sse.onEvent({ model_id: 'org/m:Q4', ...m }, {});
    ev({ type: 'build_start', build: bad, path: ROCM.path, index: 0, total: 2 });
    ev({ type: 'model_done', ok: true, build: bad, objective: 'balanced', changes: [], stages: [] });
    ev({ type: 'model_done', ok: true, build: 'vk', objective: 'balanced', changes: [], stages: [] });
    ev({ type: 'done', ok: true });
    await flush();
    const d = win.document;
    expect(d.querySelectorAll('#atDoneModels img, #atLog img').length).toBe(0);
    expect(d.getElementById('atDoneModels').textContent).toContain(bad);
  });
});
