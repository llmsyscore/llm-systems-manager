// #879: Live benchmark module — presets, sweep parsing, estimate, deltas, knee, mode switch.
import { describe, it, expect, vi } from 'vitest';
import { srcFile, runHarness, fnSrc, blockSrc, flush, QUEUE_SLOT_STUB } from './helpers/harness.js';

const BODY = `
  <div class="mc-seg" id="benchModeSeg"><button data-mode="live" class="on">Live</button><button data-mode="offline">Offline</button></div>
  <span id="benchModeNote"></span>
  <div id="benchOffline"><div id="benchOfflineLlama"></div><div id="blVllmOffline" style="display:none"><div id="blVllmPreflight"></div><button id="blVllmStartBtn" style="display:none"></button><div id="blVllmSwitches"></div><input id="blVllmAddFlag"><input id="blVllmAddVal"><button id="blVllmRunBtn"></button><button id="blVllmCancelBtn" style="display:none"></button><span id="blVllmStatus"></span><div id="blVllmTiles"></div><div id="blVllmActions" style="display:none"><button id="blVllmClearBtn"></button></div><div id="blVllmLog"></div></div></div>
  <div id="benchLive" style="display:none">
    <div id="blPreflight"></div><button id="blStartBtn"></button>
    <div id="blPresets"><span class="bl-chip on" data-preset="chat">Chat</span><span class="bl-chip" data-preset="coding">Coding</span><span class="bl-chip" data-preset="rag">RAG</span><span class="bl-chip" data-preset="agentic">Agentic</span><span class="bl-chip" data-preset="longctx">Long context</span><span class="bl-chip" data-preset="custom">Custom</span></div>
    <div id="blBenchRow"><select id="blBench"><option>qualitative</option><option>throughput_1k</option><option>throughput_2k</option><option>throughput_8k</option><option>throughput_16k</option><option>throughput_32k</option></select></div>
    <div id="blCatsRow"><span class="bl-hint" id="blCatsHint">all</span><div id="blCats"></div></div>
    <div id="blOslRow"><input id="blOsl" value="1024"></div><input id="blLimit" value="8">
    <div class="bl-chips" id="blMatrixTgl"><span class="bl-chip" data-matrix="1">Prompt × output matrix</span></div>
    <div id="blMatrixRows" style="display:none;">
      <div class="bl-chips" id="blMatrixBench"><span class="bl-chip on" data-bench="throughput_1k">1k</span><span class="bl-chip" data-bench="throughput_2k">2k</span><span class="bl-chip on" data-bench="throughput_8k">8k</span><span class="bl-chip" data-bench="throughput_16k">16k</span><span class="bl-chip on" data-bench="throughput_32k">32k</span></div>
      <input id="blMatrixOsl" value="256, 1024">
    </div>
    <div class="bl-chips" id="blSweepChips"><span class="bl-chip on" data-conc="1">1</span><span class="bl-chip on" data-conc="2">2</span><span class="bl-chip on" data-conc="4">4</span><span class="bl-chip on" data-conc="8">8</span><span class="bl-chip" data-conc="16">16</span><span class="bl-chip" data-conc="32">32</span><span class="bl-chip" data-conc="custom">Custom</span></div>
    <div id="blSweepRow"><input id="blSweep" value="1, 2, 4, 8"></div>
    <input id="blTimeout" value="600"><textarea id="blExtra">{"temperature": 0}</textarea>
    <select id="blBaseline"><option value="">none</option></select>
    <button id="blRunBtn"></button><button id="blCancelBtn" style="display:none"></button><span id="blEstimate"></span>
    <button id="blAttachBtn" style="display:none" onclick="BL.addToReportCard()">Add to Report Card</button>
    <button id="blPinBtn" onclick="BL.pinBaseline()">Set as baseline</button>
    <div class="bl-notice" id="blNotice" style="display:none"></div>
    <span id="blStatus"></span><div id="blStrip"></div><span id="blElapsed"></span><div id="blProgress"><i></i></div><div id="blTiles"></div><div id="blCond"></div><div class="bl-card" id="blCompareCard" style="display:none"><div class="bl-compare" id="blCompare"></div></div>
    <h3 id="blChartTitle"></h3><span id="blChartMeta"></span><div class="mc-seg" id="blMetricSeg"></div><div class="bl-legend" id="blLegend"></div>
    <canvas id="blChart"></canvas><div class="bl-chart-empty" id="blChartEmpty"></div><div id="blChartCaption"></div>
    <div class="mc-seg" id="blCellSeg" style="display:none"></div><div id="blLevelSeg"></div><div id="blTable"></div><div id="blLog"></div>
    <div class="bl-card" id="blHeatCard" style="display:none"><span id="blHeatMeta"></span><div id="blHeat"></div><div id="blHeatCaption"></div></div>
    <button id="blSetupBtn" style="display:none"></button>
    <div class="bl-grp"><div class="bl-grp-h">Fleet <span class="bl-hint" id="blFleetHint"></span></div>
      <div class="bl-chips" id="blFleetTgl"><span class="bl-chip" data-fleet="1">Run on every host with this model loaded</span></div>
      <div id="blFleetHosts" class="bl-chips" style="display:none"></div>
      <div class="bl-hint" id="blFleetNote" style="display:none"></div>
    </div>
    <div class="bl-card" id="blFleetCard" style="display:none"><span id="blFleetMeta"></span><span id="blFleetProgress"></span><div id="blFleetTable"></div></div>
    <div class="bl-card" id="blBaseCard" style="display:none"><label><input type="checkbox" id="blBaseEnabled"></label><label><input type="checkbox" id="blBasePromote"></label><span id="blBaseMeta"></span><a href="#" id="blBaseSettings">Schedule settings</a><button id="blBaseAllBtn" onclick="BL.recheckBaseline(null)">Re-check all</button><div id="blBaseTable"></div></div>
  </div>
`;

// foundation.js declares `let layout` at top level, so window.layout is undefined;
// its own source string reproduces that classic-script scope.
const LAYOUT = `
  let layout = {}; window.__layout = () => layout; window.saveLayout = function () {};
`;

const STUBS = `
  window.TC = { esc: (s) => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])) };
  window.SG = { open: (opts) => { window.__sse = opts; return { close() {} }; } };
  window.toolsSyncRunDot = function () {};
  HTMLCanvasElement.prototype.getContext = function () { return {}; };
  window.Chart = function (ctx, cfg) { this.data = cfg.data; this.options = cfg.options; window.__chart = this; };
  Chart.prototype.update = function () {}; Chart.prototype.resize = function () {}; Chart.prototype.destroy = function () {};
  window.__runs = []; window._recordToolRun = function (tool, data) { window.__runs.push([tool, data]); };
  window.__fetches = [];
  window.fetch = function (url, opts) {
    window.__fetches.push([url, opts]);
    const body = url.indexOf('/api/benchmark/live/preflight') === 0
      ? (window.__pre || { ok: true, server: { up: true, url: 'http://h:9931', models: [{ id: 'org/m:Q4', status: 'loaded' }], loaded_id: 'org/m:Q4', slots_idle: 2, slots_total: 2 },
          runtime: window.__noRt ? { python: '', source: '', script: '', script_status: 'ok' } : { python: '/p', source: 'venv', script: '/s', script_status: 'ok' },
          datasets: { qualitative: { categories: ['coding', 'math', 'qa'] } }, benches: ['qualitative','throughput_1k','throughput_2k','throughput_8k','throughput_16k','throughput_32k'], busy: !!window.__busy })
      : url.indexOf('/api/benchmark/live/runs/') === 0
      ? ((window.__stored || {})[url.split('/').pop()] || { ok: true, run: window.__baseDoc || null })
      : url.indexOf('/api/benchmark/live/runs') === 0
      ? { ok: true, runs: window.__runsList || [{ run_id: 'b1', ts: '2026-09-05T22:14:00Z', baseline: true, gen_tps: 103.2, config: { bench: 'qualitative' } }] }
      : (url.indexOf('/api/llm/builds') === 0 && window.__builds) ? { ok: true, builds: window.__builds }
      : (url === '/api/benchmark/live/run' && window.__runReply) ? window.__runReply
      : (url.indexOf('/api/benchmark/run?') === 0 && window.__vllmRunReply) ? window.__vllmRunReply
      : { ok: true, run_id: window.__runId || 'r1' };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  };
`;

const QUEUED = { ok: true, queued: true, job_id: 'j1', position: 1, wait_for: 'Autotune on gpu-01' };

function boot(bootstrap = '', extra = []) {
  return runHarness({ sources: [LAYOUT, STUBS, ...extra, srcFile('js/bench-live.js')], bodyHtml: BODY, bootstrap });
}

// The vLLM notice block of vllm.js, which words the server states (#1421).
const VLLM_NOTICES = [fnSrc(srcFile('js/foundation.js'), '_esc'),
  blockSrc(srcFile('js/vllm.js'), '// ===== vLLM settings notices (#1421) begin', '// ===== vLLM settings notices (#1421) end')];

// Same module with the run-to-run spread formatter loaded (#1301).
function bootSpread(bootstrap = '') {
  return runHarness({ sources: [LAYOUT, STUBS, srcFile('js/lib/spread.js'), srcFile('js/bench-live.js')], bodyHtml: BODY, bootstrap });
}

// Same module with the real conditions + compare libs over the TC stub (#1302).
function bootCompare(bootstrap = '') {
  return runHarness({ sources: [LAYOUT, STUBS, srcFile('js/lib/modelcards.js'), srcFile('js/lib/conditions.js'),
    srcFile('js/lib/toolcards.js'), srcFile('js/bench-live.js')], bodyHtml: BODY, bootstrap });
}

// Same module, with the shared run gate wired in (#888).
function bootGated(bootstrap = '') {
  return runHarness({ sources: [LAYOUT, STUBS, QUEUE_SLOT_STUB, srcFile('js/bench-live.js')],
                      bodyHtml: BODY, bootstrap });
}

describe('BL pure helpers', () => {
  const win = boot();
  it('parses a concurrency sweep', () => {
    expect(win.BL.parseSweep('1, 2, 4, 8')).toEqual([1, 2, 4, 8]);
    expect(win.BL.parseSweep('4,x,2,2,0,70')).toEqual([2, 4]);
    expect(win.BL.parseSweep('')).toEqual([1]);
    expect(win.BL.parseSweep('1,2,3,4,5,6,7,8,9,10').length).toBe(8);
  });
  it('estimates seconds from the workload and last decode t/s', () => {
    const s = win.BL.estimateSeconds({ levels: [1, 2], samples: 8, categories: 3, osl: 1024 }, 100);
    expect(s).toBe(Math.round(2 * 8 * 3 * 1024 / 100));
    expect(win.BL.estimateSeconds({ levels: [1], samples: 8, categories: 3, osl: 1024 }, null)).toBeNull();
  });
  it('formats deltas (higher-is-better and lower-is-better)', () => {
    expect(win.BL.deltaText(138, 100)).toEqual({ text: '+38 % vs baseline', cls: 'up' });
    expect(win.BL.deltaText(90, 100)).toEqual({ text: '−10 % vs baseline', cls: 'down' });
    expect(win.BL.deltaText(3.9, 5.3, true)).toEqual({ text: '−26 % vs baseline', cls: 'up' });
    expect(win.BL.deltaText(100, 101)).toEqual({ text: '−1 % vs baseline', cls: 'flat' });
    expect(win.BL.deltaText(100, null)).toEqual({ text: 'no baseline', cls: 'flat' });
  });
  it('finds the knee (largest level with per-request decode ≥ 70 % of level 1)', () => {
    const lv = (c, p) => ({ concurrency: c, all: { pred_tps: p } });
    expect(win.BL.knee([lv(1, 142), lv(2, 126), lv(4, 101), lv(8, 64)])).toBe(4);
    expect(win.BL.knee([lv(1, 100)])).toBe(1);
    expect(win.BL.knee([])).toBeNull();
  });
});

const VLLM_UP = `window.__pre = { ok: true, provider: 'vllm', server: { up: true, url: 'http://localhost:8000', provider: 'vllm', models: [{ id: 'org/model-8b', status: 'loaded' }], loaded_id: 'org/model-8b', slots_idle: 4, slots_total: 4, spec: null, build: '0.30.0' }, runtime: { python: '/p', script: '/s', script_status: 'ok' }, datasets: {}, benches: [], busy: false };
  window.toolsTarget = () => ({ provider: 'vllm', agent: 'V1' });
  window.toolsUrl = (p) => p + (p.indexOf('?') >= 0 ? '&' : '?') + 'provider=vllm&agent=V1';`;

describe('BL vLLM target (#894)', () => {
  it('renders vLLM preflight and offers Offline (vllm bench serve) for a vLLM target', async () => {
    const win = boot(`window.__pre = { ok: true, provider: 'vllm', server: { up: false, url: 'http://localhost:8000', provider: 'vllm', models: [], loaded_id: null, slots_idle: 0, slots_total: 0 }, runtime: { python: '/p', script: '/s', script_status: 'ok' }, datasets: {}, benches: [] };
      window.toolsTarget = () => ({ provider: 'vllm', agent: 'V1' });
      window.toolsUrl = (p) => p + (p.indexOf('?') >= 0 ? '&' : '?') + 'provider=vllm&agent=V1';`);
    await win.BL.onOpen();
    await flush();
    expect(win.document.querySelector('#benchModeSeg button[data-mode="offline"]').style.display).toBe('');
    expect(win.document.getElementById('blPreflight').textContent).toContain('vLLM server is down.');
    expect(win.document.getElementById('blStartBtn').style.display).toBe('');
  });

  it('offline vLLM mode shows the switch list, not the llama-bench rail', async () => {
    const win = boot(VLLM_UP);
    await win.BL.onOpen();
    await flush();
    win.BL.setMode('offline');
    const d = win.document;
    expect(d.getElementById('benchOfflineLlama').style.display).toBe('none');
    expect(d.getElementById('blVllmOffline').style.display).toBe('');
    expect(d.getElementById('benchModeNote').textContent).toContain('vllm bench serve');
    const rows = [...d.querySelectorAll('#blVllmSwitches .bl-switch')];
    expect(rows.map(r => r.querySelector('input').value)).toEqual(['--dataset-name', '--random-input-len', '--random-output-len', '--num-prompts']);
    d.getElementById('blVllmAddFlag').value = '--request-rate'; d.getElementById('blVllmAddVal').value = '4';
    win.BL.addVllmSwitch();
    expect(win.BL._vllmSwitches().map(s => s.flag)).toEqual(['--dataset-name', '--random-input-len', '--random-output-len', '--num-prompts', '--request-rate']);
    rows[0] && d.querySelectorAll('#blVllmSwitches .bl-switch button')[3].click();
    expect(win.BL._vllmSwitches().map(s => s.flag)).toEqual(['--dataset-name', '--random-input-len', '--random-output-len', '--request-rate']);
  });

  it('offline vLLM mode posts vllm bench serve switches and renders the result', async () => {
    const win = boot(VLLM_UP);
    await win.BL.onOpen();
    await flush();
    win.BL.setMode('offline');
    await win.BL.runVllm();
    await flush();
    const [url, opts] = win.__fetches.find(([u]) => String(u).startsWith('/api/benchmark/run'));
    expect(url).toBe('/api/benchmark/run?provider=vllm&agent=V1');
    expect(JSON.parse(opts.body)).toEqual({ model: 'org/model-8b', switches: [{ flag: '--dataset-name', value: 'random' }, { flag: '--random-input-len', value: '1024' }, { flag: '--random-output-len', value: '128' }, { flag: '--num-prompts', value: '200' }] });
    expect(win.__sse.url).toBe('/api/benchmark/stream?provider=vllm&agent=V1');
    const d = win.document;
    expect(d.getElementById('blVllmRunBtn').disabled).toBe(true);
    expect(d.getElementById('blVllmCancelBtn').style.display).toBe('');
    win.__sse.onEvent({ type: 'model_start', model: 'org/model-8b', cmd: 'vllm bench serve --model org/model-8b' });
    win.__sse.onEvent({ type: 'line', text: 'Traffic request rate: inf' });
    win.__sse.onEvent({ type: 'result', model_id: 'org/model-8b', run_id: 'r1', switches: [{ flag: '--num-prompts', value: '200' }], extra: { request_throughput: 3.12, output_throughput: 1063.9, total_token_throughput: 4900.5, median_ttft_ms: 120, p99_ttft_ms: 300, median_tpot_ms: 9.1, p99_tpot_ms: 14.2, median_itl_ms: 8.8, p99_itl_ms: 13.9 } });
    expect(d.getElementById('blVllmLog').textContent).toContain('$ vllm bench serve');
    expect(d.getElementById('blVllmTiles').textContent).toContain('1063.9');
    expect(d.getElementById('blVllmActions').style.display).toBe('');
    expect(win.__runs).toEqual([['benchmark', { model_id: 'org/model-8b', provider: 'vllm', agent_id: 'V1', gen_tps: 1063.9, pg_tps: 4900.5, bench_tool: 'vllm-bench-serve', ok: true, run_id: 'r1' }]]);
    win.__sse.onEvent({ type: 'done', ok: true, cancelled: false });
    expect(d.getElementById('blVllmStatus').textContent).toBe('complete');
    expect(d.getElementById('blVllmRunBtn').disabled).toBe(false);
    expect(win.BL.running()).toBe(false);
    await win.BL.saveVllm();
    const [surl, sopts] = win.__fetches.find(([u, o]) => String(u).startsWith('/api/benchmark/store') && o && o.method === 'POST');
    expect(surl).toBe('/api/benchmark/store?provider=vllm&agent=V1');
    expect(JSON.parse(sopts.body)).toMatchObject({ model_id: 'org/model-8b', provider: 'vllm', avg_gen_tps: 1063.9, avg_pg_tps: 4900.5, bench_tool: 'vllm-bench-serve' });
  });

  it('offline vLLM Clear saved shows after save and hides after clear', async () => {
    const win = boot(VLLM_UP);
    await win.BL.onOpen();
    await flush();
    win.BL.setMode('offline');
    await win.BL.runVllm();
    await flush();
    win.__sse.onEvent({ type: 'result', model_id: 'org/model-8b', run_id: 'r1', extra: { output_throughput: 10 } });
    win.__sse.onEvent({ type: 'done', ok: true, cancelled: false });
    const cb = win.document.getElementById('blVllmClearBtn');
    expect(cb.style.display).toBe('none');
    await win.BL.saveVllm();
    expect(cb.style.display).toBe('');
    await win.BL.clearVllm();
    expect(cb.style.display).toBe('none');
  });

  it('a llama target keeps the llama-bench Offline rail', async () => {
    const win = boot('BL.onOpen();');
    await flush();
    win.BL.setMode('offline');
    expect(win.document.getElementById('benchOfflineLlama').style.display).toBe('');
    expect(win.document.getElementById('blVllmOffline').style.display).toBe('none');
    expect(win.document.getElementById('benchModeNote').textContent).toContain('llama-bench');
  });

  it('offline vLLM run queues on its own slot, attaches to the vLLM stream, and drops cleanly', async () => {
    const win = bootGated(VLLM_UP + ' window.__vllmRunReply = ' + JSON.stringify(QUEUED) + ';');
    await win.BL.onOpen();
    await flush();
    win.BL.setMode('offline');
    const d = win.document;
    const liveStatus = d.getElementById('blStatus').textContent, liveRunDisabled = d.getElementById('blRunBtn').disabled;
    await win.BL.runVllm();
    await flush();
    const vs = win.__slots.find(s => s.id === 'benchmark:vllm');
    expect(vs.jobId()).toBe('j1');
    expect(d.getElementById('blVllmStatus').textContent).toContain('queued');
    expect(d.getElementById('blVllmRunBtn').disabled).toBe(true);
    expect(d.getElementById('blStatus').textContent).toBe(liveStatus);
    expect(d.getElementById('blRunBtn').disabled).toBe(liveRunDisabled);
    expect(win.__slots.filter(s => s.id !== 'benchmark:vllm').every(s => !s.queued())).toBe(true);
    vs.startHeld();
    expect(win.__sse.url).toBe('/api/benchmark/stream?provider=vllm&agent=V1');
    expect(d.getElementById('blVllmCancelBtn').style.display).toBe('');
    win.__sse.onEvent({ type: 'done', ok: true, cancelled: false });
    await win.BL.runVllm();
    await flush();
    expect(vs.queued()).toBe(true);
    win.BL.cancelVllm();
    expect(d.getElementById('blVllmStatus').textContent).toBe('queued run dropped');
    expect(d.getElementById('blVllmRunBtn').disabled).toBe(false);
    expect(vs.queued()).toBe(false);
  });

  it('offline pane shows the server-down line and a Start server button (#1143)', async () => {
    const win = boot(`window.__pre = { ok: true, provider: 'vllm', server: { up: false, url: 'http://localhost:8000', provider: 'vllm', models: [], loaded_id: null, slots_idle: 0, slots_total: 0 }, runtime: { python: '/p', script: '/s', script_status: 'ok' }, datasets: {}, benches: [] };
      window.toolsTarget = () => ({ provider: 'vllm', agent: 'V1' });
      window.toolsUrl = (p) => p + (p.indexOf('?') >= 0 ? '&' : '?') + 'provider=vllm&agent=V1';`);
    await win.BL.onOpen();
    await flush();
    const d = win.document;
    expect(d.getElementById('blVllmPreflight').textContent).toContain('vLLM server is down.');
    expect(d.getElementById('blVllmStartBtn').style.display).toBe('');
    win.__pre.server.up = true; win.__pre.server.loaded_id = 'org/model-8b';
    await win.BL.startServer();
    expect(win.__fetches.some(f => f[0] === '/api/vllm/server/start?provider=vllm&agent=V1')).toBe(true);
    expect(d.getElementById('blVllmStartBtn').style.display).toBe('none');
    expect(d.getElementById('blVllmPreflight').textContent).toContain('org/model-8b');
  }, 10000);

  const vllmDown = (vllm) => `window.__pre = { ok: true, provider: 'vllm', server: { up: false, models: [], loaded_id: null }, runtime: { python: '/p', script: '/s', script_status: 'ok' }, datasets: {}, benches: [] };
      window.toolsTarget = () => ({ provider: 'vllm', agent: 'V1' });
      window.toolsUrl = (p) => p + (p.indexOf('?') >= 0 ? '&' : '?') + 'provider=vllm&agent=V1';
      window.__toasts = []; window._toastErr = m => window.__toasts.push(m);
      const _f = window.fetch;
      window.fetch = (u, o) => String(u).indexOf('/api/vllm/metrics') === 0
        ? (window.__fetches.push([u, o]), Promise.resolve({ ok: true, json: () => Promise.resolve({ agent_online: true, vllm: ${JSON.stringify(vllm)} }) }))
        : String(u).indexOf('/api/vllm/server/start') === 0 && window.__startReply
        ? Promise.resolve({ ok: true, json: () => Promise.resolve(window.__startReply) }) : _f(u, o);`;
  const vllmPage = async (vllm) => {
    const win = boot(vllmDown(vllm), VLLM_NOTICES);
    await win.BL.onOpen();
    await flush();
    const el = (id) => win.document.getElementById(id);
    return { win, live: el('blPreflight').textContent, off: el('blVllmPreflight').textContent,
             start: [el('blStartBtn').style.display, el('blVllmStartBtn').style.display] };
  };

  it('a vLLM server the dashboard cannot start has no Start button and says how to start it (#1421)', async () => {
    const p = await vllmPage({ state: 'down', settings: { controllable: false, container: true } });
    expect(p.win.__fetches.some(f => f[0] === '/api/vllm/metrics?light=1&provider=vllm&agent=V1')).toBe(true);
    expect(p.start).toEqual(['none', 'none']);
    expect(p.live).toContain('Start it with Docker.');
    expect(p.off).toContain('Start it with Docker.');
    const wrapped = await vllmPage({ state: 'stopped', settings: { controllable: false, control_reason: 'Use <b>systemctl</b>.' } });
    expect(wrapped.start).toEqual(['none', 'none']);
    expect(wrapped.off).toContain('vLLM server is stopped.');
    expect(wrapped.off).toContain('Use <b>systemctl</b>.');
  });

  it('a vLLM server that is loading or wants a key is not called down (#1421)', async () => {
    const p = await vllmPage({ state: 'starting', settings: { controllable: true } });
    expect(p.live).toContain('vLLM server is starting. Loading a model can take several minutes.');
    expect(p.off).not.toContain('is down');
    expect(p.start).toEqual(['none', 'none']);
    const key = await vllmPage({ state: 'running', settings: { controllable: true, needs_key: true } });
    expect(key.off).toContain('vLLM server needs an API key.');
    expect(key.start).toEqual(['none', 'none']);
    const old = await vllmPage({ state: 'down' });
    expect(old.off).toBe('vLLM server is down. Offline runs need the running server.');
    expect(old.start).toEqual(['', '']);
  });

  // vllmPage with the 5 s timers held in __due, so the test decides when they fire.
  const HOLD = `window.__due = []; const _st = window.setTimeout.bind(window), _ct = window.clearTimeout.bind(window);
    window.setTimeout = (f, ms, ...a) => { if (ms !== 5000) return _st(f, ms === 3000 ? 0 : ms, ...a); const t = { f }; window.__due.push(t); return t; };
    window.clearTimeout = t => { const i = window.__due.indexOf(t); if (i >= 0) window.__due.splice(i, 1); else _ct(t); };
    window._activeTab = 'llm'; window._subTabState = { llm: 'tools' };`;
  const followed = async (state) => {
    const win = boot(vllmDown({ state, settings: { controllable: true } }).replace("vllm: {", "vllm: window.__v || {") + HOLD, [...VLLM_NOTICES, QUEUE_SLOT_STUB]);
    await win.BL.onOpen(); await flush();
    const settle = async () => { for (let i = 0; i < 6; i++) await flush(); };
    return { win, settle, reads: () => win.__fetches.filter(f => f[0].indexOf('/api/benchmark/live/preflight') === 0).length,
             fire: async () => { const t = win.__due.shift(); if (t) t.f(); await settle(); return !!t; },
             text: () => win.document.getElementById('blPreflight').textContent };
  };

  it('follows a starting vLLM server until it answers (#1421)', async () => {
    const p = await followed('starting');
    expect(p.win.__due).toHaveLength(1);
    await p.fire();
    expect(p.reads()).toBe(2);
    expect(p.win.__due).toHaveLength(1);
    p.win.__pre = { ...p.win.__pre, server: { up: true, loaded_id: 'org/m', models: [], slots_idle: 1, slots_total: 1 } };
    p.win.__v = { state: 'running', settings: {} };
    await p.fire();
    expect(p.text()).toContain('org/m');
    expect(p.win.__due).toHaveLength(0);
  });

  it('a server being checked again blocks both runs and is followed (#1566)', async () => {
    const p = await followed('running');
    p.win.__v = { state: 'running', settings: { controllable: true, needs_key: true, rechecking: true } };
    await p.win.BL.onOpen(); await p.settle();
    expect(p.text()).toBe('The agent is checking the vLLM server again. Try again in a few seconds.');
    expect(p.win.document.getElementById('blVllmRunBtn').disabled).toBe(true);
    expect(p.win.__due).toHaveLength(1);
    p.win.__v = { state: 'running', settings: { controllable: true, needs_key: true } };
    await p.fire();
    expect(p.text()).toContain('needs an API key');
    expect(p.win.__due).toHaveLength(0);
  });

  it('a stopping server blocks both runs and is followed until it has stopped (#1566)', async () => {
    const p = await followed('stopping');
    const $ = (id) => p.win.document.getElementById(id);
    expect(p.text()).toContain('vLLM server is stopping. This can take up to 3 minutes.');
    expect([$('blRunBtn').disabled, $('blVllmRunBtn').disabled]).toEqual([true, true]);
    expect([$('blStartBtn').style.display, $('blVllmStartBtn').style.display]).toEqual(['none', 'none']);
    expect(p.win.__due).toHaveLength(1);
    p.win.__v = { state: 'stopped', settings: { controllable: true } };
    await p.fire();
    expect(p.text()).toContain('vLLM server is stopped.');
    expect([$('blStartBtn').style.display, $('blStartBtn').disabled]).toEqual(['', false]);
    expect(p.win.__due).toHaveLength(0);
  });

  it('does not follow a stopped server, except right after Start (#1421)', async () => {
    const p = await followed('stopped');
    expect(p.win.__due).toHaveLength(0);
    p.win.__startReply = { ok: true };
    await p.win.BL.startServer(); await p.settle();
    expect(p.win.__due).toHaveLength(1);
    const now = p.win.Date.now();
    p.win.Date.now = () => now + 61000;
    await p.fire();
    expect(p.win.__due).toHaveLength(0);
  });

  it('stops following when the page is left, and goes on when it is shown again (#1421)', async () => {
    const p = await followed('starting');
    p.win._activeTab = 'overall';
    await p.fire();
    expect(p.reads()).toBe(1);
    expect(p.win.__due).toHaveLength(0);
    p.win._activeTab = 'llm';
    p.win.document.dispatchEvent(new p.win.CustomEvent('lsm:tab', { detail: { tab: 'llm' } }));
    await p.settle();
    expect(p.reads()).toBe(2);
    expect(p.win.__due).toHaveLength(1);
  });

  it('never reads twice at once, stops for a run, and gives up in the end (#1421)', async () => {
    const p = await followed('starting');
    const f = p.win.fetch; let open = 0, most = 0;
    p.win.fetch = async (u, o) => { const pre = String(u).includes('/live/preflight'); if (pre) most = Math.max(most, ++open); const r = await f(u, o); await flush(); if (pre) open--; return r; };
    p.win.__due.shift().f();
    p.win.document.dispatchEvent(new p.win.CustomEvent('lsm:tab', { detail: {} }));
    await p.settle();
    expect(most).toBe(1);
    let n = 0;
    while (n < 400 && await p.fire()) n++;
    expect(n).toBeGreaterThan(100);
    expect(n).toBeLessThan(400);
    const q = await followed('starting');
    q.win.BL.setup();
    await q.settle();
    const before = q.reads();
    await q.fire();
    expect(q.reads()).toBe(before);
  }, 30000);

  it('Start stays off after an accepted Start until the state changes, or for a minute at most (#1421)', async () => {
    const buttons = (p) => ['blStartBtn', 'blVllmStartBtn'].map(id => p.win.document.getElementById(id)).map(b => b.style.display === 'none' || b.disabled);
    for (const state of ['stopped', 'down']) {
      const p = await followed(state);
      expect(buttons(p)).toEqual([false, false]);
      p.win.__startReply = { ok: true };
      await p.win.BL.startServer(); await p.settle();
      expect(buttons(p)).toEqual([true, true]);
      await p.fire();
      expect(buttons(p)).toEqual([true, true]);
      // Loading, then stopped again: the server gave up, so Start is back at once.
      p.win.__v = { state: 'starting', settings: { controllable: true } };
      await p.fire();
      expect(buttons(p)).toEqual([true, true]);
      p.win.__v = { state: 'stopped', settings: { controllable: true } };
      await p.fire();
      expect(buttons(p)).toEqual([false, false]);
      // A state that never changes frees Start after a minute.
      await p.win.BL.startServer(); await p.settle();
      expect(buttons(p)).toEqual([true, true]);
      const now = p.win.Date.now();
      p.win.Date.now = () => now + 61000;
      await p.fire();
      expect(buttons(p)).toEqual([false, false]);
    }
  });

  it('a refused Start can be tried again, and an install in between does not leave Start off (#1421)', async () => {
    const p = await followed('stopped'), btn = p.win.document.getElementById('blStartBtn');
    p.win.__startReply = { ok: false, error: 'x' };
    await p.win.BL.startServer(); await p.settle();
    expect(btn.disabled).toBe(false);
    p.win.__startReply = { ok: true };
    await p.win.BL.startServer(); await p.settle();
    p.win.BL.setup(); await p.settle();
    await p.fire();
    expect(p.win.__due).toHaveLength(0);
    p.win.__sse.onEvent({ type: 'setup_done', ok: true }); await p.settle();
    expect(p.win.__due).toHaveLength(1);
  });

  it('a cancelled or lost install more than a minute after Start gives Start back (#1421)', async () => {
    for (const end of [(p) => p.win.BL.cancel(), (p) => p.win.__sse.onLost()]) {
      const p = await followed('stopped');
      const start = () => ['blStartBtn', 'blVllmStartBtn'].map(id => p.win.document.getElementById(id).disabled);
      p.win.__startReply = { ok: true };
      await p.win.BL.startServer(); await p.settle();
      p.win.BL.setup(); await p.settle();
      await p.fire();
      expect(p.win.__due).toHaveLength(0);
      expect(start()).toEqual([true, true]);
      const now = p.win.Date.now();
      p.win.Date.now = () => now + 61000;
      end(p); await p.settle();
      expect(start()).toEqual([false, false]);
      expect(p.text()).toContain('vLLM server is stopped.');
    }
  });

  it('Run benchmark is off while vLLM wants an API key (#1421)', async () => {
    for (const key_set of [false, true]) {
      const { win, live, off } = await vllmPage({ state: 'running', settings: { controllable: true, needs_key: true, key_set } });
      expect(['blRunBtn', 'blVllmRunBtn'].map(id => win.document.getElementById(id).disabled)).toEqual([true, true]);
      expect(live).toContain('vLLM server needs an API key.');
      expect(off).toContain('vLLM server needs an API key.');
    }
    // Running by the last sample, with nothing about a key: left as it was.
    const { win } = await vllmPage({ state: 'running', settings: { controllable: true, needs_key: false } });
    expect(win.document.getElementById('blRunBtn').disabled).toBe(false);
  });

  it('Run benchmark is off while vLLM is not running, and on again once it answers (#1421)', async () => {
    const runs = (win) => ['blRunBtn', 'blVllmRunBtn'].map(id => win.document.getElementById(id).disabled);
    for (const v of [{ state: 'stopped', settings: { controllable: true } }, { state: 'starting', settings: { controllable: true } },
      { state: 'down', settings: { controllable: false, container: true } }]) {
      const { win, live, off } = await vllmPage(v);
      expect(runs(win), v.state).toEqual([true, true]);
      expect(live).toMatch(/vLLM server is (stopped|starting|down)\./);
      expect(off).toMatch(/vLLM server is (stopped|starting|down)\./);
    }
    const p = await followed('starting');
    expect(runs(p.win)).toEqual([true, true]);
    p.win.__slots.forEach(s => s.sync());
    expect(runs(p.win)).toEqual([true, true]);
    // A run on other hosts does not need this server.
    const chip = p.win.document.querySelector('#blFleetTgl .bl-chip');
    chip.click();
    expect(runs(p.win)).toEqual([false, true]);
    chip.click();
    expect(runs(p.win)).toEqual([true, true]);
    p.win.__pre = { ...p.win.__pre, server: { up: true, loaded_id: 'org/m', models: [], slots_idle: 1, slots_total: 1 } };
    p.win.__v = { state: 'running', settings: { controllable: true } };
    await p.fire();
    expect(runs(p.win)).toEqual([false, false]);
  });

  it('Run benchmark stays as it was for older agents and the other servers (#1421)', async () => {
    const runs = (win) => ['blRunBtn', 'blVllmRunBtn'].map(id => win.document.getElementById(id).disabled);
    expect(runs((await vllmPage({})).win)).toEqual([false, false]);
    expect(runs((await vllmPage({ state: 'down' })).win)).toEqual([false, false]);
    for (const provider of ['lms', 'llama']) {
      const win = boot(vllmDown({ state: 'stopped', settings: { controllable: true } }).replace("provider: 'vllm', agent", `provider: '${provider}', agent`), VLLM_NOTICES);
      await win.BL.onOpen(); await flush();
      expect(runs(win), provider).toEqual([false, false]);
    }
    // Leaving a stopped vLLM host frees the button for the next host.
    const { win } = await vllmPage({ state: 'stopped', settings: { controllable: true } });
    win.toolsTarget = () => ({ provider: 'llama', agent: null });
    await win.BL.onOpen(undefined, { retarget: true }); await flush();
    expect(runs(win)).toEqual([false, false]);
  });

  it('a slow or failed read never shows the last host state (#1421)', async () => {
    const p = await followed('starting');
    const f = p.win.fetch;
    p.win.fetch = (u, o) => (String(u).includes('/live/preflight') ? Promise.reject(new Error('x')) : f(u, o));
    await p.win.BL.onOpen(undefined, { retarget: true }); await p.settle();
    expect(p.text()).toContain('is down');
    expect(p.text()).not.toContain('is starting');
  });

  it('a refused start shows the reason (#1421)', async () => {
    const { win } = await vllmPage({ state: 'stopped', settings: { controllable: true } });
    win.__startReply = { ok: false, error: 'Unit my-vllm.service failed.' };
    await win.BL.startServer();
    expect(win.__toasts).toEqual(['Unit my-vllm.service failed.']);
    expect(win.document.getElementById('blVllmStartBtn').disabled).toBe(false);
  }, 10000);

  it('re-attaches to an offline vLLM run that is already streaming (#1143)', async () => {
    const win = boot(VLLM_UP.replace('busy: false', "busy: true, busy_kind: 'offline'"));
    await win.BL.onOpen();
    await flush();
    const d = win.document;
    expect(d.getElementById('benchOffline').style.display).toBe('');
    expect(win.__sse.url).toBe('/api/benchmark/stream?provider=vllm&agent=V1');
    expect(d.getElementById('blVllmStatus').textContent).toContain('running');
    expect(d.getElementById('blVllmCancelBtn').style.display).toBe('');
    expect(d.getElementById('blNotice').style.display).toBe('none');
    win.__sse.onEvent({ type: 'model_start', model: 'org/model-8b', cmd: 'vllm bench serve' });
    win.__sse.onEvent({ type: 'line', text: 'replayed-line' });
    expect(d.getElementById('blVllmLog').textContent).toContain('replayed-line');
    win.__sse.onEvent({ type: 'done', ok: true, cancelled: false });
    expect(d.getElementById('blVllmStatus').textContent).toBe('complete');
    expect(d.getElementById('blVllmRunBtn').disabled).toBe(false);
  });

  it('a busy Live run still attaches the Live pane', async () => {
    const win = boot(VLLM_UP.replace('busy: false', "busy: true, busy_kind: 'live'"));
    await win.BL.onOpen();
    await flush();
    expect(win.document.getElementById('blNotice').style.display).toBe('');
    expect(win.document.getElementById('benchOffline').style.display).toBe('none');
  });

  it('a Live run is refused while an offline vLLM run streams', async () => {
    const win = boot(VLLM_UP);
    await win.BL.onOpen();
    await flush();
    win.BL.setMode('offline');
    await win.BL.runVllm();
    await flush();
    const n = win.__fetches.length;
    await win.BL.run({ model_id: 'org/model-8b' });
    expect(win.document.getElementById('blStatus').textContent).toBe('an offline benchmark is running on this host');
    expect(win.__fetches.length).toBe(n);
  });

  it('retargeting clears a finished offline vLLM result', async () => {
    const win = boot(VLLM_UP);
    await win.BL.onOpen();
    await flush();
    win.BL.setMode('offline');
    await win.BL.runVllm();
    await flush();
    win.__sse.onEvent({ type: 'result', model_id: 'org/model-8b', run_id: 'r1', extra: { output_throughput: 10 } });
    win.__sse.onEvent({ type: 'done', ok: true, cancelled: false });
    await win.BL.onOpen(null, { retarget: true });
    await flush();
    const d = win.document;
    expect(d.getElementById('blVllmTiles').innerHTML).toBe('');
    expect(d.getElementById('blVllmActions').style.display).toBe('none');
    expect(d.getElementById('blVllmStatus').textContent).toBe('');
    const before = win.__fetches.length;
    await win.BL.saveVllm();
    expect(win.__fetches.length).toBe(before);
  });
});

describe('BL presets and mode', () => {
  it('applies presets and flips to custom on edit', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.applyPreset('rag');
    expect(d.getElementById('blBench').value).toBe('throughput_8k');
    expect(d.getElementById('blOsl').value).toBe('256');
    expect(d.getElementById('blLimit').value).toBe('6');
    expect(d.getElementById('blCatsRow').style.display).toBe('none');
    win.BL.applyPreset('coding');
    expect(d.getElementById('blBench').value).toBe('qualitative');
    expect([...d.querySelectorAll('#blCats .bl-chip.on')].map(c => c.dataset.cat)).toEqual(['coding']);
    expect(d.getElementById('blCatsRow').style.display).toBe('');
    d.getElementById('blOsl').value = '2048';
    d.getElementById('blOsl').dispatchEvent(new win.Event('input', { bubbles: true }));
    expect(d.querySelector('#blPresets .bl-chip.on').dataset.preset).toBe('custom');
  });
  it('persists the mode and toggles the bodies', async () => {
    const win = boot('BL.onOpen();');
    await flush();
    win.BL.setMode('offline');
    expect(win.layout).toBeUndefined();                // real scope: `let layout`, not a window prop
    expect(win.__layout().benchMode).toBe('offline');
    expect(win.document.getElementById('benchLive').style.display).toBe('none');
    expect(win.document.getElementById('benchOffline').style.display).toBe('');
    win.BL.setMode('live');
    expect(win.document.getElementById('benchLive').style.display).toBe('');
  });
  it('setup_done ends the stream and re-enables the run button', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.setup();
    await flush();
    expect(d.getElementById('blRunBtn').disabled).toBe(true);
    win.__sse.onEvent({ type: 'setup_done', ok: true, runtime: { python: '/p', script: '/s', script_status: 'ok' } });
    expect(d.getElementById('blRunBtn').disabled).toBe(false);
    expect(d.getElementById('blCancelBtn').style.display).toBe('none');
    expect(d.getElementById('blStatus').textContent).toBe('runtime ready');
  });
  it('ignores stream events carrying another run id', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.run();
    await flush();
    const lvl = runId => ({ type: 'level_result', run_id: runId, concurrency: 1, rows: [], all: { pred_tps: 1, agg_pred_tps: 1 } });
    win.__sse.onEvent(lvl('other'));
    expect(d.getElementById('blLevelSeg').innerHTML).toBe('');
    win.__sse.onEvent(lvl('r1'));
    expect(d.querySelectorAll('#blLevelSeg button').length).toBe(1);
  });
  it('renders level-result concurrency and sample counts as text, not markup', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.run();
    await flush();
    const bad = '"><img src=x>';
    win.__sse.onEvent({ type: 'level_result', run_id: 'r1', concurrency: bad, rows: [{ category: 'qa', requests: bad }],
      all: { pred_tps: 1, agg_pred_tps: 1, requests: bad } });
    expect(d.querySelectorAll('#blLevelSeg img, #blTable img').length).toBe(0);
    const btn = d.querySelector('#blLevelSeg button');
    expect(btn.textContent).toBe(bad);
    expect(btn.dataset.level).toBe(bad);
    expect([...d.querySelectorAll('#blTable tbody tr')].map(tr => tr.children[1].textContent)).toEqual([bad, bad]);
  });
  it('the runs dropdown names each run\'s build (#1397)', async () => {
    const win = boot('window.__runsList = ' + JSON.stringify([
      { run_id: 'm1', ts: '2026-09-05T22:14:00Z', gen_tps: 103.2, config: { bench: 'qualitative' }, build_name: 'rocm', llama_build: 'b7000' },
      { run_id: 'm2', ts: '2026-09-05T22:10:00Z', gen_tps: 99, config: { bench: 'qualitative' }, build_name: '', llama_build: 'b6990' },
      { run_id: 'm3', ts: '2026-09-05T22:00:00Z', gen_tps: 98, config: { bench: 'qualitative' }, build_name: '', llama_build: '' }]) + '; BL.onOpen("org/m:Q4");');
    await flush();
    const t = [...win.document.getElementById('blBaseline').options].slice(1).map(o => o.textContent);
    expect(t[0]).toContain('qualitative · rocm · 103.2 t/s');
    expect(t[1]).toContain('qualitative · b6990 · 99 t/s');
    expect(t[2]).toContain('qualitative · 98 t/s');
  });
  it('run posts the validated body and lists the baseline', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    expect([...d.getElementById('blBaseline').options].map(o => o.value)).toContain('b1');
    win.BL.run();
    await flush();
    const call = win.__fetches.find(([u]) => u === '/api/benchmark/live/run');
    const body = JSON.parse(call[1].body);
    expect(body).toEqual({ model_id: 'org/m:Q4', bench: 'qualitative', categories: 'all', osl: 1024, limit: 8,
                           concurrency: [1, 2, 4, 8], timeout_s: 600, extra_inputs: { temperature: 0 }, baseline_run_id: 'b1' });
  });
  it('sweep chips select levels and Custom uses the input', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    const chip = c => d.querySelector(`#blSweepChips .bl-chip[data-conc="${c}"]`);
    const lastRun = () => JSON.parse(win.__fetches.filter(([u]) => u === '/api/benchmark/live/run').pop()[1].body);
    chip('16').dispatchEvent(new win.Event('click', { bubbles: true }));
    win.BL.run();
    await flush();
    expect(lastRun().concurrency).toEqual([1, 2, 4, 8, 16]);
    win.BL.cancel();
    chip('custom').dispatchEvent(new win.Event('click', { bubbles: true }));
    d.getElementById('blSweep').value = '2, 6';
    win.BL.run();
    await flush();
    expect(lastRun().concurrency).toEqual([2, 6]);
    win.BL.cancel();
  });
  it('runtime missing swaps the run button for the setup button', async () => {
    const win = boot('window.__noRt = true; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    expect(d.querySelector('#blPreflight .d').textContent).toBe('Bench runtime missing. Install it with the button below.');
    expect(d.getElementById('blRunBtn').style.display).toBe('none');
    const setup = d.getElementById('blSetupBtn');
    expect(setup.style.display).toBe('');
    expect(setup.className).toBe('mcbtn mcbtn-pri');
    expect(setup.textContent).toBe('Install bench runtime');
  });
  it('onOpen with install starts the runtime setup only while the runtime is missing', async () => {
    const win = boot('window.__noRt = true; BL.onOpen("org/m:Q4", { install: true });');
    for (let i = 0; i < 4; i++) await flush();
    expect(win.__fetches.some(f => f[0] === '/api/benchmark/live/setup')).toBe(true);
    expect(win.document.getElementById('blStatus').textContent).toBe('installing runtime…');
    const win2 = boot('BL.onOpen("org/m:Q4", { install: true });');
    for (let i = 0; i < 4; i++) await flush();
    expect(win2.__fetches.some(f => f[0] === '/api/benchmark/live/setup')).toBe(false);
  });
  it('attaches when preflight says busy', async () => {
    const win = boot('window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    expect(win.BL.running()).toBe(true);
    expect(d.getElementById('blNotice').style.display).toBe('');
    expect(d.getElementById('blRunBtn').textContent).toBe('Queue run');
    win.BL.cancel();
  });
  it('does not attach when the tools gate says another tool holds the host', async () => {
    const win = boot('window.toolsGateBusy = () => ({ tool: "autotune", label: "Autotune", agent_id: "a1", host: "alpha" }); window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    expect(win.BL.running()).toBe(false);
  });
  it('a run started while attached is queued by the server and keeps the attached panes', async () => {
    const win = boot('window.__busy = true; window.__runReply = ' + JSON.stringify(QUEUED) + '; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.__sse.onEvent({ type: 'line', text: 'attached-line' });
    await win.BL.run();
    await flush();
    expect(win.__fetches.filter(([u]) => u === '/api/benchmark/live/run')).toHaveLength(1);
    expect(d.getElementById('blStatus').textContent).toContain('queued');
    expect(d.getElementById('blLog').textContent).toContain('attached-line');
    expect(win.BL.running()).toBe(true);
    win.__sse.onEvent({ type: 'done', ok: true });
    await flush();
    expect(win.__fetches.filter(([u]) => u === '/api/benchmark/live/run')).toHaveLength(1);
  });
  it('follows the held job when it starts before the attached stream says done', async () => {
    const win = bootGated('window.__busy = true; window.__runReply = ' + JSON.stringify(QUEUED) + '; BL.onOpen("org/m:Q4");');
    await flush();
    await win.BL.run();
    await flush();
    const before = win.__sse;
    win.__slots[0].startHeld();
    expect(win.__sse).not.toBe(before);
    expect(win.BL.running()).toBe(true);
    expect(win.__slots[0].queued()).toBe(false);
  });
  it('repaints the queued notice once the attached run finishes', async () => {
    const win = bootGated('window.__busy = true; window.__runReply = ' + JSON.stringify(QUEUED) + '; BL.onOpen("org/m:Q4");');
    await flush();
    await win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'done', ok: true });
    await flush();
    const d = win.document;
    expect(d.getElementById('blNotice').textContent).toContain('Queued behind Autotune on gpu-01');
    expect(d.getElementById('blRunBtn').textContent).toBe('Queue run');
    expect(d.getElementById('blRunBtn').disabled).toBe(true);
  });
  it('setup is refused while attached and the attached state clears on done', async () => {
    const win = boot('window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.setup();
    await flush();
    expect(win.__fetches.some(([u]) => u === '/api/benchmark/live/setup')).toBe(false);
    expect(d.getElementById('blStatus').textContent).toContain('in progress');
    win.__sse.onEvent({ type: 'done', ok: true });
    await flush();
    expect(win.BL.running()).toBe(false);
    expect(d.getElementById('blNotice').style.display).toBe('none');
    expect(d.getElementById('blRunBtn').textContent).not.toBe('Queue run');
  });
  it('cancel while attached drops only the queued run', async () => {
    const win = bootGated('window.__busy = true; window.__runReply = ' + JSON.stringify(QUEUED) + '; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    await win.BL.run();
    await flush();
    expect(win.__slots[0].jobId()).toBe('j1');
    expect(d.getElementById('blRunBtn').disabled).toBe(true);
    expect(d.getElementById('blCancelBtn').textContent).toBe('Drop queued run');
    win.BL.cancel();
    expect(d.getElementById('blRunBtn').disabled).toBe(false);
    expect(win.__fetches.some(([u]) => u === '/api/benchmark/cancel')).toBe(false);
    expect(d.getElementById('blStatus').textContent).toContain('dropped');
    expect(win.BL.running()).toBe(true);
    expect(d.getElementById('blRunBtn').textContent).toBe('Queue run');
    win.__sse.onEvent({ type: 'done', ok: true });
    await flush();
    expect(win.__fetches.filter(([u]) => u === '/api/benchmark/live/run')).toHaveLength(1);
  });
});

describe('BL queued start (#897)', () => {
  it('holds the job the server queued instead of attaching to a stale stream', async () => {
    const win = bootGated('BL.onOpen("org/m:Q4");');
    await flush();
    win.__runReply = QUEUED;
    win.BL.run();
    for (let i = 0; i < 4; i++) await flush();
    expect(win.__fetches.filter(([u]) => u === '/api/benchmark/live/run')).toHaveLength(1);
    expect(win.__slots[0].queued()).toBe(true);
    expect(win.__slots[0].jobId()).toBe('j1');
    expect(win.BL.running()).toBe(false);
    expect(win.document.getElementById('blStatus').textContent).toContain('queued');
  });
});

describe('BL matrix + heatmap (#883)', () => {
  it('Long context preset turns the matrix on with 1k/8k/32k × 256,1024 at concurrency 1', async () => {
    const win = boot();
    await flush();
    win.BL.applyPreset('longctx');
    const c = win.BL._config();
    expect(c.matrix).toEqual({ benches: ['throughput_1k', 'throughput_8k', 'throughput_32k'], osls: [256, 1024] });
    expect(c.bench).toBe('throughput_1k'); expect(c.osl).toBe(256);
    expect(c.concurrency).toEqual([1]); expect(c.limit).toBe(4);
    expect(win.document.getElementById('blBenchRow').style.display).toBe('none');
  });
  it('other presets turn the matrix off', async () => {
    const win = boot();
    await flush();
    const before = win.BL._config().concurrency;
    win.BL.applyPreset('longctx');
    expect(win.BL._config().concurrency).toEqual([1]);
    win.BL.applyPreset('chat');
    expect(win.BL._config().matrix).toBeUndefined();
    expect(win.document.getElementById('blBenchRow').style.display).toBe('');
    expect(win.BL._config().concurrency).toEqual(before);
  });
  it('heatCells builds bench × osl grid from tagged levels at the lowest concurrency', () => {
    const win = boot();
    const levels = [
      { concurrency: 1, bench: 'throughput_1k', osl: 256, all: { pred_tps: 50 } },
      { concurrency: 1, bench: 'throughput_8k', osl: 256, all: { pred_tps: 40 } },
      { concurrency: 1, bench: 'throughput_1k', osl: 1024, all: { pred_tps: 48 } },
      { concurrency: 2, bench: 'throughput_1k', osl: 256, all: { pred_tps: 30 } },
    ];
    const h = win.BL.heatCells(levels);
    expect(h.benches).toEqual(['throughput_1k', 'throughput_8k']);
    expect(h.osls).toEqual([256, 1024]);
    expect(h.get('throughput_1k', 256)).toBe(50);
    expect(h.get('throughput_8k', 1024)).toBeNull();
    expect(h.max).toBe(50);
  });
  it('heatmap card renders cells and caption after matrix level results', async () => {
    const win = boot();
    await flush();
    win.BL._debugLevels([
      { concurrency: 1, bench: 'throughput_1k', osl: 256, all: { pred_tps: 50, agg_pred_tps: 50 }, rows: [] },
      { concurrency: 1, bench: 'throughput_32k', osl: 256, all: { pred_tps: 30, agg_pred_tps: 30 }, rows: [] },
    ]);
    expect(win.document.getElementById('blHeatCard').style.display).toBe('');
    expect(win.document.querySelectorAll('#blHeat .bl-heat-cell').length).toBe(2);
    expect(win.document.getElementById('blHeatCaption').textContent).toMatch(/32k.*40 %/);
    expect(win.document.getElementById('blCellSeg').querySelectorAll('button').length).toBe(2);
  });
  it('heatmap guards zero/null cells against NaN (final review)', async () => {
    const win = boot();
    await flush();
    win.BL._debugLevels([
      { concurrency: 1, bench: 'throughput_1k', osl: 256, all: { pred_tps: 0, agg_pred_tps: 0 }, rows: [] },
      { concurrency: 1, bench: 'throughput_32k', osl: 256, all: { pred_tps: null, agg_pred_tps: null }, rows: [] },
    ]);
    expect(win.document.getElementById('blHeat').innerHTML).not.toContain('NaN');
    expect(win.document.getElementById('blHeatCaption').textContent).not.toContain('NaN');
    expect(win.document.getElementById('blHeatCaption').textContent).toBe('');
  });
});

describe('BL final-review fixes', () => {
  it('warns when the agent ignored a submitted matrix', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.applyPreset('longctx');
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_done', run_id: 'r1', config: { bench: 'throughput_1k' }, levels: [], elapsed_s: 5 });
    expect(win.document.getElementById('blLog').textContent).toContain('agent ignored the matrix');
  });
  it('does not warn when the agent honored the matrix or none was requested', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.applyPreset('longctx');
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_done', run_id: 'r1', config: { matrix: { benches: ['throughput_1k'], osls: [256] } }, levels: [], elapsed_s: 5 });
    win.__sse.onEvent({ type: 'done', ok: true });
    expect(win.document.getElementById('blLog').textContent).not.toContain('agent ignored the matrix');
    win.BL.applyPreset('chat');
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_done', run_id: 'r1', config: { bench: 'qualitative' }, levels: [], elapsed_s: 5 });
    expect(win.document.getElementById('blLog').textContent).not.toContain('agent ignored the matrix');
  });
  it('parseOsls dedups, sorts, bounds to 16-8192, caps at 4, and falls back to [256]', () => {
    const win = boot();
    expect(win.BL.parseOsls('1024, 256, 256, 8192, 16')).toEqual([16, 256, 1024, 8192]);
    expect(win.BL.parseOsls('8, 100000, abc')).toEqual([256]);
    expect(win.BL.parseOsls('16,32,64,128,256')).toEqual([16, 32, 64, 128]);
    expect(win.BL.parseOsls('')).toEqual([256]);
  });
  it('the pending marker only lights up the active cell (#883 follow-up)', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.run();
    await flush();
    win.BL._debugLevels([
      { concurrency: 1, bench: 'throughput_1k', osl: 256, all: { pred_tps: 50, agg_pred_tps: 50 }, rows: [] },
      { concurrency: 1, bench: 'throughput_32k', osl: 256, all: { pred_tps: 30, agg_pred_tps: 30 }, rows: [] },
    ]);
    const pend = () => win.__chart.data.datasets.find(d => d.label === 'pending');
    win.__sse.onEvent({ type: 'level_start', concurrency: 2, bench: 'throughput_32k', osl: 256 });
    expect(pend()).toBeUndefined();
    win.__sse.onEvent({ type: 'level_start', concurrency: 2, bench: 'throughput_1k', osl: 256 });
    expect(pend().data.some(v => v !== null)).toBe(true);
  });
});

describe('BL chart by run shape (#906)', () => {
  const lvl = (c, bench, osl, d, agg, p, l, a) => ({ concurrency: c, bench, osl,
    all: { pred_tps: d, agg_pred_tps: agg, prompt_tps: p, latency_s: l, accept_rate: a },
    rows: [{ category: 'coding', avg_pred_t_s: d + 1, avg_prompt_t_s: p, avg_latency: l, accept_rate: a }] });
  const labels = win => win.__chart.data.datasets.map(d => d.label);
  it('a concurrency sweep draws per-request + aggregate lines and the baseline only at measured levels', async () => {
    const win = boot(); await flush();
    win.BL._debugLevels([lvl(1, 'qualitative', 1024, 64, 60, 900, 4, .7), lvl(4, 'qualitative', 1024, 48, 170, 850, 6, .7)],
      { baseline: { bench: 'qualitative', levels: [lvl(1, 'qualitative', 1024, 60, 57, 850, 4.4, .7), lvl(16, 'qualitative', 1024, 20, 250, 700, 14, .6)] } });
    expect(win.document.getElementById('blChartTitle').textContent).toBe('Throughput under load');
    expect(win.__chart.data.labels).toEqual(['1', '4']);
    expect(labels(win)).toEqual(['per-request', 'aggregate', 'baseline']);
    expect(win.__chart.data.datasets[0].data).toEqual([64, 48]);
    expect(win.__chart.data.datasets[1].data).toEqual([60, 170]);
    expect(win.__chart.data.datasets[2].data).toEqual([60, null]);
    expect(win.__chart.options.scales.y.title.text).toBe('decode t/s');
    expect(win.document.getElementById('blLegend').textContent).toContain('aggregate');
    expect(win.document.getElementById('blChartEmpty').style.display).toBe('none');
  });
  it('a matrix run draws one line per output length with the baseline on matching cells only', async () => {
    const win = boot(); await flush();
    win.BL._debugLevels([lvl(1, 'throughput_1k', 256, 64, 21, 1200, 3, null), lvl(1, 'throughput_8k', 256, 55, 12, 1100, 8, null),
                         lvl(1, 'throughput_1k', 1024, 62, 40, 1200, 9, null)],
      { baseline: { bench: 'throughput_1k', levels: [lvl(1, 'throughput_1k', 256, 60, 20, 1150, 3.4, null)] }, metric: 'prompt' });
    expect(win.document.getElementById('blChartTitle').textContent).toBe('Across prompt lengths');
    expect(win.document.getElementById('blChartMeta').textContent).toBe('prompt t/s · 1 request');
    expect(win.__chart.data.labels).toEqual(['1k', '8k']);
    expect(labels(win)).toEqual(['osl 256', 'osl 256 baseline', 'osl 1024']);
    expect(win.__chart.data.datasets[0].data).toEqual([1200, 1100]);
    expect(win.__chart.data.datasets[1].data).toEqual([1150, null]);
    expect(win.document.getElementById('blCellSeg').querySelectorAll('button').length).toBe(3);
  });
  it('a single level draws grouped bars per category; a missing baseline is named, not drawn', async () => {
    const win = boot(); await flush();
    win.BL._debugLevels([lvl(1, 'qualitative', 1024, 64, 60, 900, 4, .72)],
      { baseline: { bench: 'qualitative', levels: [lvl(1, 'qualitative', 1024, 60, 57, 850, 4.4, .7)] }, metric: 'accept' });
    expect(win.document.getElementById('blChartTitle').textContent).toBe('Per category');
    expect(win.__chart.data.labels).toEqual(['coding', 'all']);
    expect(labels(win)).toEqual(['this run', 'baseline']);
    expect(win.__chart.data.datasets[0].data).toEqual([72, 72]);
    expect(win.__chart.data.datasets[1].data).toEqual([70, 70]);
    expect(win.__chart.options.scales.y.max).toBe(100);
    win.BL._debugLevels([lvl(1, 'qualitative', 1024, 64, 60, 900, 4, .72)],
      { baseline: { bench: 'qualitative', levels: [lvl(4, 'qualitative', 1024, 45, 160, 800, 6, .7)] }, metric: 'decode' });
    expect(labels(win)).toEqual(['this run']);
    expect(win.document.getElementById('blLegend').textContent).not.toContain('baseline');
    expect(win.document.getElementById('blChartCaption').textContent).toMatch(/baseline did not measure/);
  });
  it('the empty state names why nothing is drawn', async () => {
    const win = boot(); await flush();
    win.BL._debugLevels([lvl(1, 'throughput_1k', 256, 64, 21, 1200, 3, null), lvl(1, 'throughput_8k', 256, 55, 12, 1100, 8, null)], { metric: 'accept' });
    const empty = win.document.getElementById('blChartEmpty');
    expect(empty.style.display).toBe('');
    expect(empty.textContent).toMatch(/no draft model/i);
    expect(win.document.getElementById('blChartCaption').textContent).toBe('');
    win.BL._debugLevels([], {});
    expect(empty.textContent).toMatch(/No results yet/);
    expect(win.__chart.data.datasets).toEqual([]);
  });
  it('the metric selector switches the drawn metric', async () => {
    const win = boot(); await flush();
    win.BL._debugLevels([lvl(1, 'qualitative', 1024, 64, 60, 900, 4, .7), lvl(4, 'qualitative', 1024, 48, 170, 850, 6, .7)], {});
    const btn = win.document.querySelector('#blMetricSeg button[data-metric="latency"]');
    btn.click();
    expect(btn.classList.contains('on')).toBe(true);
    expect(labels(win)).toEqual(['per-request']);
    expect(win.__chart.data.datasets[0].data).toEqual([4, 6]);
    expect(win.__chart.options.scales.y.title.text).toBe('latency s');
    expect(win.document.getElementById('blChartCaption').textContent).toBe('');
  });
});

describe('add to Report Card (#885)', () => {
  it('button hidden until a successful model_done, posts the run id, then offers to open the card', async () => {
    const win = boot('window.__runId = "r9"; BL.onOpen("org/m:Q4");');
    await flush();
    const btn = win.document.getElementById('blAttachBtn');
    expect(btn.style.display).toBe('none');
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_done', run_id: 'r9', ok: true, levels: [], elapsed_s: 5 });
    win.__sse.onEvent({ type: 'done', ok: true });
    await flush();
    expect(btn.style.display).toBe('');
    win.fetch = vi.fn(async () => ({ json: async () => ({ ok: true, attached: 'merged', card: {} }) }));
    win.toolsDeepLink = vi.fn();
    await win.BL.addToReportCard();
    await flush();
    expect(win.fetch.mock.calls[0][0]).toBe('/api/reportcard/attach-live');
    expect(JSON.parse(win.fetch.mock.calls[0][1].body)).toEqual({ run_id: 'r9' });
    expect(btn.textContent).toMatch(/Added.*open/);
    btn.click();
    expect(win.toolsDeepLink).toHaveBeenCalledWith('reportcard', expect.any(String));
  });

  it('stays hidden on a failed run and does not post', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'done', ok: false });
    await flush();
    expect(win.document.getElementById('blAttachBtn').style.display).toBe('none');
  });
});

describe('fleet selection no longer leaks into attach/baseline/busy state (final-review fix)', () => {
  it('selecting another fleet host resets the "Added" state', async () => {
    const win = boot('window.__runId = "r9"; BL.onOpen("org/m:Q4");');
    await flush();
    const btn = win.document.getElementById('blAttachBtn');
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_done', run_id: 'r9', ok: true, levels: [], elapsed_s: 5 });
    win.__sse.onEvent({ type: 'done', ok: true });
    await flush();
    win.fetch = vi.fn(async () => ({ json: async () => ({ ok: true, attached: 'merged', card: {} }) }));
    await win.BL.addToReportCard();
    await flush();
    expect(btn.textContent).toMatch(/Added.*open/);
    const job = { job_id: 'j1', model_id: 'org/m:Q4', done: true, cancelled: false, config: {},
      hosts: [{ agent_id: 'b', hostname: 'bravo', status: 'done', run_id: 'rb', gen_tps: 70 }], ranking: ['b'] };
    win.fetch = vi.fn(async (url) => ({ json: async () => (String(url).includes('/runs/rb') ? { ok: true, run: { levels: [] } } : { ok: true }) }));
    win.BL._debugFleet(job);
    await win.BL.selectFleetHost('b');
    await flush();
    expect(btn.textContent).toBe('Add to Report Card');
  });

  it('the baseline button hides for a fleet host selection and pinBaseline() no-ops', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const pinBtn = win.document.getElementById('blPinBtn');
    expect(pinBtn.style.display).toBe('');
    const job = { job_id: 'j1', model_id: 'org/m:Q4', done: true, cancelled: false, config: {},
      hosts: [{ agent_id: 'b', hostname: 'bravo', status: 'done', run_id: 'rb', gen_tps: 70 }], ranking: ['b'] };
    win.fetch = vi.fn(async (url) => ({ json: async () => (String(url).includes('/runs/rb') ? { ok: true, run: { levels: [] } } : { ok: true }) }));
    win.BL._debugFleet(job);
    await win.BL.selectFleetHost('b');
    await flush();
    expect(pinBtn.style.display).toBe('none');
    expect(pinBtn.disabled).toBe(true);
    win.fetch = vi.fn();
    await win.BL.pinBaseline();
    expect(win.fetch).not.toHaveBeenCalled();
  });

  it('a fleet run is refused while attached to another tab\'s run', async () => {
    const win = boot('window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    expect(win.BL.running()).toBe(true);
    win.fetch = vi.fn(async () => ({ json: async () => ({ ok: true, hosts: [] }) }));
    win.BL.toggleFleet();
    await flush();
    win.fetch = vi.fn();
    await win.BL.run();
    await flush();
    expect(win.fetch).not.toHaveBeenCalled();
    expect(d.getElementById('blStatus').textContent).toBe('finish or cancel the attached run first');
    win.BL.cancel();
  });
});

describe('fleet ranking (#884)', () => {
  const job = { job_id: 'j1', model_id: 'org/m:Q4', done: true, cancelled: false, config: { bench: 'throughput_1k' },
    hosts: [
      { agent_id: 'a', hostname: 'alpha', status: 'done', run_id: 'ra', gen_tps: 60, agg_max_tps: 100, latency_s: 12, accept_rate: null, wh_per_ktok: 0.5 },
      { agent_id: 'b', hostname: 'bravo', status: 'done', run_id: 'rb', gen_tps: 70, agg_max_tps: 120, latency_s: 10, accept_rate: 0.5, wh_per_ktok: null },
      { agent_id: 'c', hostname: 'charlie', status: 'failed', run_id: null, error: 'Another benchmark or autotune is in progress' },
    ], ranking: ['b', 'a'] };
  it('rankHosts orders done hosts by decode t/s and computes pct of best', () => {
    const win = boot();
    const r = win.BL.rankHosts(job.hosts);
    expect(r.map(h => h.hostname)).toEqual(['bravo', 'alpha', 'charlie']);
    expect(r[0].rank).toBe(1); expect(r[1].pctOfBest).toBeCloseTo(60 / 70); expect(r[2].rank).toBeNull();
  });
  it('a finished fleet job is cleared when another model opens or a normal run starts', async () => {
    const win = boot(); await flush();
    win.fetch = vi.fn(async () => ({ json: async () => ({ ok: true, server: { up: true }, runtime: {}, runs: [], hosts: [] }) }));
    win.BL._debugFleet(job);
    const card = win.document.getElementById('blFleetCard');
    expect(card.style.display).toBe('');
    await win.BL.onOpen('org/other:Q8'); await flush();
    expect(card.style.display).toBe('none');
    win.BL._debugFleet(job);
    expect(card.style.display).toBe('');
    await win.BL.run({ model_id: 'org/other:Q8', concurrency: [1], extra_inputs: {} }); await flush();
    expect(card.style.display).toBe('none');
  });
  it('flags a matrix-ignored host with a warning icon and title (#884 follow-up)', () => {
    const win = boot();
    const flagged = { ...job, hosts: [{ ...job.hosts[0], matrix_ignored: true }] };
    win.BL._debugFleet(flagged);
    const row = win.document.querySelector('#blFleetTable tbody tr');
    expect(row.textContent).toContain('⚠');
    expect(row.querySelectorAll('td')[2].querySelector('span').title).toContain('matrix ignored (old agent)');
  });
  it('renders the ranking table with rank badges, bars, status and Δ vs best; clicking a done row loads its run', async () => {
    const win = boot(); await flush();
    win.fetch = vi.fn(async (url) => ({ json: async () => url.includes('/runs/ra') ? { ok: true, meta: {}, run: { levels: [{ concurrency: 1, all: { pred_tps: 60, agg_pred_tps: 60 }, rows: [] }] } } : { ok: true } }));
    win.BL._debugFleet(job);
    const card = win.document.getElementById('blFleetCard');
    expect(card.style.display).toBe('');
    const rows = card.querySelectorAll('tbody tr');
    expect(rows.length).toBe(3);
    expect(rows[0].textContent).toContain('bravo'); expect(rows[0].querySelector('.bl-rank').textContent).toBe('1');
    expect(rows[1].textContent).toMatch(/−14 %/);
    expect(rows[2].textContent).toContain('failed'); expect(rows[2].title || rows[2].querySelector('[title]').title).toContain('in progress');
    rows[1].click(); await flush();
    expect(win.fetch.mock.calls.some(c => String(c[0]).includes('/api/benchmark/live/runs/ra'))).toBe(true);
    expect(rows[1].classList.contains('on')).toBe(true);
  });
  it('an autopilot run resets the progress bar and logs the job and host transitions', async () => {
    const win = boot('BL.onOpen("org/m:Q4");'); await flush();
    const bar = win.document.querySelector('#blProgress i'); bar.style.width = '60%';
    let polls = 0;
    win.fetch = vi.fn(async (url, opts) => ({ json: async () => url.includes('/hosts') ? { ok: true, hosts: [{ agent_id: 'a', hostname: 'alpha', online: true, loaded: true }] }
      : (String(url) === '/api/benchmark/live/fleet' && opts) ? { ok: true, job_id: 'j3', hosts: [] }
      : url.includes('/fleet/j') ? { ok: true, job: { ...job, job_id: 'j3', ranking: ['a'], done: ++polls > 1, hosts: [polls > 1 ? job.hosts[0] : { ...job.hosts[0], status: 'running', gen_tps: null }, job.hosts[2]] } }
      : url.includes('/runs/ra') ? { ok: true, meta: {}, run: { levels: [], rows: [] } } : { ok: true, runs: [] } }));
    win.BL.toggleFleet(); await flush();
    await win.BL.run(); await flush();
    // the first poll already ran: charlie failed, alpha running → 1 of 2 finished
    expect(bar.style.width).toBe('50%');
    const logText = () => win.document.getElementById('blLog').textContent;
    expect(logText()).toContain('autopilot job j3 · 1 host');
    expect(logText()).toContain('alpha: started');
    expect(logText()).toContain('charlie: failed · Another benchmark');
    await win.BL._debugPollOnce(); await flush();
    expect(logText()).toContain('alpha: done · decode 60');
    expect(logText()).toContain('autopilot ranking complete');
    expect(bar.style.width).toBe('100%');
  });
  it('fleet toggle loads hosts and the run posts a fleet job', async () => {
    const win = boot('BL.onOpen("org/m:Q4");'); await flush();
    win.fetch = vi.fn(async (url, opts) => ({ json: async () => url.includes('/hosts') ? { ok: true, hosts: [
      { agent_id: 'a', hostname: 'alpha', online: true, loaded: true }, { agent_id: 'c', hostname: 'charlie', online: true, loaded: false }] }
      : url.includes('/fleet') && opts ? { ok: true, job_id: 'j2', hosts: [] } : { ok: true, job: { ...job, done: false, hosts: [] } } }));
    win.BL.toggleFleet(); await flush();
    const chips = win.document.querySelectorAll('#blFleetHosts .bl-chip');
    expect(chips.length).toBe(2);
    expect(chips[0].classList.contains('on')).toBe(true); expect(chips[1].classList.contains('off')).toBe(true);
    await win.BL.run(); await flush();
    const post = win.fetch.mock.calls.find(c => String(c[0]) === '/api/benchmark/live/fleet' && c[1]);
    expect(JSON.parse(post[1].body)).toMatchObject({ model_id: expect.any(String), agents: ['a'] });
    expect(JSON.parse(post[1].body).config.model_id).toBeUndefined();
  });
});

describe('BL export', () => {
  it('downloads the report as a JSON file instead of opening a blocked tab', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_done', run_id: 'r1', levels: [], elapsed_s: 10 });
    win.URL.createObjectURL = () => 'blob:mock';
    win.URL.revokeObjectURL = () => {};
    const clickSpy = vi.spyOn(win.HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    win.BL.exportJson();
    expect(clickSpy).toHaveBeenCalledTimes(1);
    const a = win.document.body.querySelector('a[download]');
    expect(a).toBeTruthy();
    expect(a.download).toMatch(/^bench-live-.*\.json$/);
    clickSpy.mockRestore();
  });
});

describe('BL baselines (#882)', () => {
  const data = {
    schedule: { enabled: true, nightly_at: '03:00', on_build_change: true, regression_pct: 15, nightly_valid: true, next_nightly_ts: 0 },
    baselines: [
      { run_id: 'p1', model_id: 'org/big-model:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-02T10:00:00+00:00', gen_tps: 52.8,
        config: { bench: 'throughput_1k' }, online: true, loaded: true, llama_build: 'b10950-abc', build_changed: true, running: false, pending: null,
        last_check: { ts: '2026-09-09T03:00:10+00:00', trigger: 'nightly', status: 'regressed', gen_tps: 41.2, base_tps: 52.8, delta_pct: -22.0, severity: 'warning', error: null, llama_build: 'b10809-def' } },
      { run_id: 'p2', model_id: 'org/small:Q8', agent_id: 'b', hostname: 'bravo', ts: '2026-09-05T10:00:00+00:00', gen_tps: 120,
        config: { bench: 'qualitative' }, online: true, loaded: true, llama_build: '', build_changed: false, running: true, pending: 'manual', last_check: null },
      { run_id: 'p3', model_id: 'org/other:Q4', agent_id: 'c', hostname: 'charlie', ts: '2026-09-05T10:00:00+00:00', gen_tps: 30,
        config: { bench: 'throughput_8k' }, online: false, loaded: false, llama_build: 'b1-x', build_changed: false, running: false, pending: null,
        last_check: { ts: '2026-09-08T03:00:10+00:00', trigger: 'build', status: 'skipped', gen_tps: null, base_tps: 30, delta_pct: null, severity: null, error: 'host offline', llama_build: 'b1-x' } },
      { run_id: 'p4', model_id: 'org/faster:Q4', agent_id: 'd', hostname: 'delta', ts: '2026-09-05T10:00:00+00:00', gen_tps: 30,
        config: { bench: 'throughput_1k' }, online: true, loaded: true, llama_build: 'b1-x', build_changed: false, running: false, pending: null,
        last_check: { ts: '2026-09-08T03:00:10+00:00', trigger: 'nightly', status: 'ok', gen_tps: 31.5, base_tps: 30, delta_pct: 5.0, severity: null, error: null, llama_build: 'b1-x' } },
    ],
  };
  it('renders one row per pinned baseline with status chips and build note', () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const doc = win.document;
    expect(doc.getElementById('blBaseCard').style.display).toBe('');
    const rows = [...doc.querySelectorAll('#blBaseTable tbody tr')];
    expect(rows.length).toBe(4);
    expect(rows[0].textContent).toContain('big-model:Q4');
    expect(rows[0].querySelector('.bl-bstat').className).toContain('regressed');
    expect(rows[0].textContent).toContain('−22 %');
    expect(rows[0].textContent).toContain('changed');
    expect(rows[0].textContent).toContain('nightly');
    expect(rows[0].querySelector('.dlt').className).toContain('down');
    expect(rows[1].querySelector('.bl-bstat').className).toContain('running');
    expect(rows[1].querySelector('button').disabled).toBe(true);
    expect(rows[1].querySelector('.dlt').className).not.toMatch(/up|down|flat/);
    expect(rows[2].querySelector('.bl-bstat').className).toContain('skipped');
    expect(rows[2].textContent).toContain('host offline');
    expect(rows[3].querySelector('.dlt').className).toContain('up');
    expect(doc.getElementById('blBaseMeta').textContent).toBe('nightly at 03:00 · after llama.cpp upgrades · alert past −15 %');
  });
  it('hides the card with no pins and words the meta for each schedule state', () => {
    const win = boot();
    win.BL._debugBaselines({ schedule: data.schedule, baselines: [] });
    expect(win.document.getElementById('blBaseCard').style.display).toBe('none');
    expect(win.BL.baselineMeta({ enabled: false, regression_pct: 15 })).toBe('alert past −15 %');
    expect(win.BL.baselineMeta({ enabled: true, nightly_at: '', on_build_change: true, regression_pct: 20, nightly_valid: false })).toBe('after llama.cpp upgrades · alert past −20 %');
    expect(win.BL.baselineMeta({ enabled: true, nightly_at: 'zz', on_build_change: false, regression_pct: 20, nightly_valid: false })).toBe('nightly time invalid · alert past −20 %');
  });
  it('re-check posts the run id and reloads', async () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const calls = [];
    win.fetch = vi.fn(async (url, opts) => { calls.push([url, opts]); return { json: async () => (url.endsWith('/baselines') ? { ok: true, ...data } : { ok: true, queued: ['p1'], skipped: [] }) }; });
    win.document.querySelector('#blBaseTable tr[data-run="p1"] button').click();
    await flush();
    expect(calls[0][0]).toBe('/api/benchmark/live/baselines/recheck');
    expect(JSON.parse(calls[0][1].body)).toEqual({ run_id: 'p1' });
    expect(calls.some(c => c[0] === '/api/benchmark/live/baselines')).toBe(true);
  });
  it('setMode(offline) tears down the baselines poll timer', () => {
    const win = boot();
    win.BL._debugBaselines({ schedule: data.schedule,
      baselines: [{ ...data.baselines[1] }] }); // running=true keeps the poll alive
    expect(win.BL._debug().baseTimer).not.toBeNull();
    win.BL.setMode('offline');
    expect(win.BL._debug().baseTimer).toBeNull();
    win.BL.setMode('live');
  });
});

describe('BL baselines operator feedback (#882 followups)', () => {
  const data = {
    schedule: { enabled: true, nightly_at: '03:00', on_build_change: true, regression_pct: 15, nightly_valid: true, next_nightly_ts: 0 },
    baselines: [
      { run_id: 'p1', model_id: 'org/big-model:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-02T10:00:00+00:00', gen_tps: 52.8,
        config: { bench: 'throughput_1k', osl: 1024, concurrency: [1, 2, 4], timeout_s: 600, baseline_run_id: null },
        online: true, loaded: true, llama_build: 'b1-e71b805', build_changed: false, running: false, pending: null, active_run_id: null,
        last_check: { ts: '2026-09-09T03:00:10+00:00', trigger: 'nightly', status: 'ok', gen_tps: 51.0, base_tps: 52.8, delta_pct: -3.4, severity: null, error: null, llama_build: 'b1-e71b805' } },
    ],
  };

  it('fmtTs renders an ISO server timestamp in local time', () => {
    const win = boot();
    const iso = '2026-09-09T03:00:10+00:00';
    const d = new Date(iso);
    const p = n => String(n).padStart(2, '0');
    const expected = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    expect(win.BL.fmtTs(iso)).toBe(expected);
    expect(win.BL.fmtTs('')).toBe('');
    expect(win.BL.fmtTs(null)).toBe('');
    expect(win.BL.fmtTs('not-a-date')).toBe('');
  });

  it('shows the full llama.cpp build string, not just its first segment', () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const row = win.document.querySelector('#blBaseTable tr[data-run="p1"]');
    expect(row.textContent).toContain('b1-e71b805');
  });

  it('shows a workload summary after the model and toggles a config-detail row on click', () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const doc = win.document;
    const tr = doc.querySelector('#blBaseTable tr[data-run="p1"]');
    expect(tr.textContent).toContain('osl 1024');
    expect(doc.querySelector('tr.bl-bdet')).toBeNull();
    tr.click();
    const det = doc.querySelector('tr.bl-bdet');
    expect(det).not.toBeNull();
    expect(det.textContent).toContain('osl');
    expect(det.textContent).not.toContain('baseline_run_id');
    tr.click();
    expect(doc.querySelector('tr.bl-bdet')).toBeNull();
  });

  it('clicking the Re-check button does not toggle the details row', () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const doc = win.document;
    win.fetch = vi.fn(async () => ({ json: async () => ({ ok: true, ...data }) }));
    doc.querySelector('#blBaseTable tr[data-run="p1"] button').click();
    expect(doc.querySelector('tr.bl-bdet')).toBeNull();
  });

  it('an active run on the primary agent attaches like a live run', () => {
    const win = boot();
    win.BL._debugBaselines({ schedule: data.schedule, primary_agent_id: 'a',
      baselines: [{ ...data.baselines[0], running: true, active_run_id: 'run-99', last_check: null }] });
    expect(win.document.getElementById('blStatus').textContent).toBe('running · re-check');
    expect(win.document.getElementById('blProgress').style.display).not.toBe('none');
    expect(win.BL._debug().attached).toBe(true);
  });

  it('does not attach when the active run belongs to a different agent', () => {
    const win = boot();
    win.BL._debugBaselines({ schedule: data.schedule, primary_agent_id: 'other-agent',
      baselines: [{ ...data.baselines[0], running: true, active_run_id: 'run-99', last_check: null }] });
    expect(win.BL._debug().attached).toBe(false);
  });

  it('does not re-attach on a second snapshot carrying the same active_run_id', () => {
    const win = boot();
    const snap = { schedule: data.schedule, primary_agent_id: 'a',
      baselines: [{ ...data.baselines[0], running: true, active_run_id: 'run-99', last_check: null }] };
    win.BL._debugBaselines(snap);
    expect(win.BL._debug().baseAutoAttached).toBe('run-99');
    const logCount = win.document.getElementById('blLog').children.length;
    win.BL._debugBaselines(snap);
    expect(win.document.getElementById('blLog').children.length).toBe(logCount);
    expect(win.BL._debug().baseAutoAttached).toBe('run-99');
  });

  it('baselineMeta drops the settings hint; the schedule switch PUTs settings and reverts on failure', async () => {
    const win = boot();
    expect(win.BL.baselineMeta({ enabled: false, regression_pct: 15 })).toBe('alert past −15 %');
    win.BL._debugBaselines(data);
    const cb = win.document.getElementById('blBaseEnabled');
    expect(cb.checked).toBe(true);
    cb.checked = false;
    const calls = [];
    win.fetch = vi.fn(async (url, opts) => { calls.push([url, opts]); return { ok: false, json: async () => ({ ok: false, error: 'nope' }) }; });
    await win.BL.toggleBaseSchedule();
    expect(calls[0][0]).toBe('/api/admin/settings');
    expect(JSON.parse(calls[0][1].body)).toEqual({ changes: { 'manager.bench_baselines.enabled': false } });
    expect(cb.checked).toBe(true);
    expect(win.document.getElementById('blBaseMeta').textContent).toBe('nope');
  });

  it('the schedule switch falls back to the errors map when no top-level error is present', async () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const cb = win.document.getElementById('blBaseEnabled');
    cb.checked = false;
    win.fetch = vi.fn(async () => ({ ok: false, json: async () => ({ ok: false, errors: { 'manager.bench_baselines.enabled': 'bad value' } }) }));
    await win.BL.toggleBaseSchedule();
    expect(win.document.getElementById('blBaseMeta').textContent).toBe('bad value');
  });

  it('the schedule switch reloads baselines on success', async () => {
    const win = boot();
    win.BL._debugBaselines(data);
    const cb = win.document.getElementById('blBaseEnabled');
    cb.checked = false;
    win.fetch = vi.fn(async (url) => (url === '/api/admin/settings'
      ? { ok: true, json: async () => ({ ok: true }) }
      : { ok: true, json: async () => ({ ok: true, ...data }) }));
    await win.BL.toggleBaseSchedule();
    expect(cb.checked).toBe(true);
  });

  it('openBaseSettings switches to the Admin tab, its Settings sub-tab, then opens the benchmark group', () => {
    const win = boot();
    win.switchTab = vi.fn();
    win.switchSubTab = vi.fn();
    win.adminSettingsOpenGroup = vi.fn();
    win.BL.openBaseSettings();
    expect(win.switchTab).toHaveBeenCalledWith('admin');
    expect(win.switchSubTab).toHaveBeenCalledWith('admin', 'settings');
    expect(win.adminSettingsOpenGroup).toHaveBeenCalledWith('benchmark');
  });
});


// #888/#897: another tool on the host turns Run into Queue; the server holds the queued job.
describe('queueing behind another tool (#888)', () => {
  const BUSY = "window.__gateBusy = { tool: 'autotune', label: 'Autotune', host: 'gpu-01', agent_id: 'a1' }; window.__runReply = " + JSON.stringify(QUEUED) + ';';

  it('posts the start and holds the queued job while Autotune holds the host', async () => {
    const win = bootGated(BUSY);
    await win.BL.onOpen('org/m:Q4');
    await flush();
    win.__fetches.length = 0;
    await win.BL.run();
    await flush();
    expect(win.__fetches.filter(f => String(f[0]) === '/api/benchmark/live/run')).toHaveLength(1);
    expect(win.__slots[0].queued()).toBe(true);
    expect(win.__slots[0].waitFor()).toBe('Autotune on gpu-01');
    expect(win.document.getElementById('blRunBtn').textContent).toBe('Queue run');
    expect(win.document.getElementById('blNotice').textContent).toContain('Queued behind Autotune on gpu-01');
    expect(win.document.getElementById('blStatus').textContent).toContain('queued');
  });

  it('attaches to the held job once it starts running', async () => {
    const win = bootGated(BUSY);
    await win.BL.onOpen('org/m:Q4');
    await flush();
    await win.BL.run();
    await flush();
    win.__fetches.length = 0;
    win.__gateBusy = null;
    win.__slots[0].startHeld();
    await flush();
    expect(win.BL.running()).toBe(true);
    expect(win.__fetches.map(f => String(f[0]))).not.toContain('/api/benchmark/live/run');
    expect(win.document.getElementById('blStatus').textContent).toContain('running');
  });

  it('drops a queued run on Cancel', async () => {
    const win = bootGated(BUSY);
    await win.BL.onOpen('org/m:Q4');
    await flush();
    await win.BL.run();
    await flush();
    win.BL.cancel();
    expect(win.__slots[0].queued()).toBe(false);
    expect(win.document.getElementById('blStatus').textContent).toBe('queued run dropped');
  });

  it('shows the host is busy before anything is queued', async () => {
    const win = bootGated(BUSY);
    await win.BL.onOpen('org/m:Q4');
    await flush();
    expect(win.document.getElementById('blNotice').textContent)
      .toContain('Autotune is running on gpu-01');
    expect(win.document.getElementById('blRunBtn').textContent).toBe('Queue run');
  });

  it('says so when the held job vanishes before it runs', async () => {
    const win = bootGated(BUSY);
    await win.BL.onOpen('org/m:Q4');
    await flush();
    await win.BL.run();
    await flush();
    win.__slots[0].vanishHeld();
    expect(win.__slots[0].queued()).toBe(false);
    expect(win.document.getElementById('blStatus').textContent).toBe('queued run dropped');
  });
});

describe('run state survives leaving and re-attaching (#912)', () => {
  const LV = (c, p) => ({ type: 'level_result', concurrency: c, level: c, rows: [], all: { pred_tps: p, agg_pred_tps: p * c, prompt_tps: 400, latency_s: 2, accept_rate: null } });
  it('the run stream ignores the Live-updates pause', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.run(); await flush(); await flush();
    expect(win.__sse.bypassPause).toBe(true);
  });
  it('attaching rebuilds the panes from the replay instead of stacking on stale state', async () => {
    const win = boot('BL._debugLevels([{ concurrency: 4, rows: [], all: { pred_tps: 9, agg_pred_tps: 30, prompt_tps: 1, latency_s: 1 } }]); window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    expect(win.BL._debug().attached).toBe(true);
    expect(d.querySelectorAll('#blLevelSeg button').length).toBe(0);
    expect(d.getElementById('blLog').children.length).toBe(0);
    win.__sse.onEvent({ type: 'model_start', run_id: 'r9', bench: 'qualitative', levels: [1, 2] });
    win.__sse.onEvent(LV(1, 50)); win.__sse.onEvent(LV(2, 40));
    expect([...d.querySelectorAll('#blLevelSeg button')].map(b => b.textContent)).toEqual(['1', '2']);
    expect(d.getElementById('blLog').children.length).toBe(3);
    win.BL.cancel();
  });
  it('a second attach to the same run does not duplicate levels', async () => {
    const win = boot('window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    win.__sse.onEvent({ type: 'model_start', run_id: 'r9', bench: 'qualitative', levels: [1, 2] });
    win.__sse.onEvent(LV(1, 50));
    win.__sse.onLost(2);                                   // stream gave up
    expect(win.BL.running()).toBe(false);
    win.BL.onOpen('org/m:Q4'); await flush();               // module re-opened mid-run
    win.__sse.onEvent({ type: 'model_start', run_id: 'r9', bench: 'qualitative', levels: [1, 2] });
    win.__sse.onEvent(LV(1, 50)); win.__sse.onEvent(LV(2, 40));
    expect([...win.document.querySelectorAll('#blLevelSeg button')].map(b => b.textContent)).toEqual(['1', '2']);
    win.BL.cancel();
  });
});

describe('attached runs compare against their baseline (#914)', () => {
  const BASE = { levels: [{ concurrency: 1, rows: [], all: { pred_tps: 100, agg_pred_tps: 100, prompt_tps: 500, latency_s: 4, accept_rate: 0.5 } }] };
  const LV = { type: 'level_result', concurrency: 1, level: 1, rows: [], all: { pred_tps: 110, agg_pred_tps: 110, prompt_tps: 500, latency_s: 4, accept_rate: 0.6 } };
  it('model_start names the baseline and the tiles show deltas', async () => {
    const win = boot('window.__baseDoc = ' + JSON.stringify(BASE) + '; window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    win.__sse.onEvent({ type: 'model_start', run_id: 'r9', bench: 'qualitative', levels: [1], baseline_run_id: 'pin-1' });
    await flush(); await flush();
    expect(win.__fetches.some(([u]) => u === '/api/benchmark/live/runs/pin-1')).toBe(true);
    win.__sse.onEvent(LV);
    const tiles = win.document.getElementById('blTiles').textContent;
    expect(tiles).toContain('+10 % vs baseline');
    expect(tiles).not.toContain('no baseline');
    expect(tiles).not.toContain('baseline had no draft');
    win.BL.cancel();
  });
  it('an older agent names the baseline only at model_done; the tiles still update', async () => {
    const win = boot('window.__baseDoc = ' + JSON.stringify(BASE) + '; window.__busy = true; BL.onOpen("org/m:Q4");');
    await flush();
    win.__sse.onEvent({ type: 'model_start', run_id: 'r9', bench: 'qualitative', levels: [1] });
    win.__sse.onEvent(LV);
    expect(win.document.getElementById('blTiles').textContent).toContain('no baseline');
    win.__sse.onEvent({ type: 'model_done', run_id: 'r9', ok: true, levels: [LV], baseline_run_id: 'pin-1' });
    await flush(); await flush();
    expect(win.document.getElementById('blTiles').textContent).toContain('+10 % vs baseline');
    win.BL.cancel();
  });
  it('a scheduled re-check attaches with the pin it is checking', async () => {
    const win = boot('window.__baseDoc = ' + JSON.stringify(BASE) + ';');
    await flush();
    win.BL._debugBaselines({ schedule: { enabled: true }, primary_agent_id: 'a',
      baselines: [{ run_id: 'pin-7', model_id: 'org/m:Q4', agent_id: 'a', hostname: 'alpha', gen_tps: 100, config: {}, running: true, active_run_id: 'run-99', last_check: null }] });
    await flush(); await flush();
    expect(win.__fetches.some(([u]) => u === '/api/benchmark/live/runs/pin-7')).toBe(true);
    win.__sse.onEvent({ type: 'model_start', run_id: 'run-99', bench: 'qualitative', levels: [1] });
    win.__sse.onEvent(LV);
    expect(win.document.getElementById('blTiles').textContent).toContain('+10 % vs baseline');
    win.BL.cancel();
  });
});

describe('build-change re-check can become the baseline (#913)', () => {
  const sched = { enabled: true, nightly_at: '03:00', on_build_change: true, promote_on_build_change: true, regression_pct: 15, nightly_valid: true };
  const pin = { run_id: 'p9', model_id: 'org/m:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-20T10:00:00+00:00', gen_tps: 55,
    config: { bench: 'qualitative' }, online: true, loaded: true, llama_build: 'b200-new', build_changed: false, running: false, pending: null,
    promoted_from: { baseline_run_id: 'p1', build_from: 'b100-old', llama_build: 'b200-new', ts: '2026-09-22T00:06:00+00:00' },
    last_check: { ts: '2026-09-22T00:06:00+00:00', trigger: 'build', status: 'ok', gen_tps: 55, base_tps: 52, delta_pct: 5.8, severity: null, error: null, llama_build: 'b200-new', promoted: true } };
  it('the card switch follows the setting and the meta says so', () => {
    const win = boot();
    win.BL._debugBaselines({ schedule: sched, baselines: [pin] });
    expect(win.document.getElementById('blBasePromote').checked).toBe(true);
    expect(win.document.getElementById('blBaseMeta').textContent).toBe('nightly at 03:00 · after llama.cpp upgrades (new build becomes baseline) · alert past −15 %');
    expect(win.BL.baselineMeta({ ...sched, promote_on_build_change: false })).toBe('nightly at 03:00 · after llama.cpp upgrades · alert past −15 %');
  });
  it('a promoted pin shows the build it replaced and the check that promoted it', () => {
    const win = boot();
    win.BL._debugBaselines({ schedule: sched, baselines: [pin] });
    const row = win.document.querySelector('#blBaseTable tbody tr');
    expect(row.textContent).toContain('b200-new');
    expect(row.textContent).toContain('was b100-old');
    expect(row.textContent).toContain('build · now the baseline');
  });
  it('flipping the switch saves the setting and reverts when the save fails', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const puts = [];
    win.fetch = async (url, opts) => {
      if (url === '/api/admin/settings') { puts.push(JSON.parse(opts.body)); return { ok: !win.__fail, json: async () => ({ ok: !win.__fail, error: win.__fail ? 'nope' : undefined }) }; }
      return { ok: true, json: async () => ({ ok: true, baselines: [], schedule: sched }) };
    };
    const cb = win.document.getElementById('blBasePromote');
    cb.checked = true; cb.dispatchEvent(new win.Event('change')); await flush(); await flush();
    expect(puts[0]).toEqual({ changes: { 'manager.bench_baselines.promote_on_build_change': true } });
    win.__fail = true;
    cb.checked = false; cb.dispatchEvent(new win.Event('change')); await flush(); await flush();
    expect(cb.checked).toBe(true);
    expect(win.document.getElementById('blBaseMeta').textContent).toBe('nope');
  });
});

describe('BL reopen and failed samples (#1126, #1127)', () => {
  it('reopening the tool without a model adopts the model the host has loaded now', async () => {
    const win = boot('BL.onOpen("org/old:Q4");');
    await flush();
    win.BL.onOpen();
    for (let i = 0; i < 3; i++) await flush();
    win.BL.run();
    await flush();
    const call = win.__fetches.find(([u]) => u === '/api/benchmark/live/run');
    expect(JSON.parse(call[1].body).model_id).toBe('org/m:Q4');
  });
  it('an explicit model still wins over the loaded one', async () => {
    const win = boot('BL.onOpen("org/other:Q8");');
    for (let i = 0; i < 3; i++) await flush();
    win.BL.run();
    await flush();
    const call = win.__fetches.find(([u]) => u === '/api/benchmark/live/run');
    expect(JSON.parse(call[1].body).model_id).toBe('org/other:Q8');
  });
  it('a complete run with failed samples shows a warning pill, log line and strip count', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'level_result', run_id: 'r1', concurrency: 1, rows: [],
      all: { pred_tps: 50, agg_pred_tps: 50, requests: 2, failed: 2, first_error: 'Read timed out. (read timeout=60.0)' } });
    expect(d.getElementById('blLog').textContent).toContain('2 samples failed');
    expect(d.getElementById('blLog').textContent).toContain('Read timed out');
    win.__sse.onEvent({ type: 'model_done', run_id: 'r1', ok: true, levels: [{}], elapsed_s: 12, failed_samples: 2, first_error: 'Read timed out. (read timeout=60.0)' });
    expect(d.getElementById('blStrip').textContent).toContain('2 samples failed');
    win.__sse.onEvent({ type: 'done', ok: true, failed_samples: 2 });
    await flush();
    const pill = d.getElementById('blStatus');
    expect(pill.textContent).toBe('complete · 2 samples failed');
    expect(pill.classList.contains('warn')).toBe(true);
    expect(pill.classList.contains('ok')).toBe(false);
  });
  it('a clean run keeps the green complete pill', async () => {
    const win = boot('BL.onOpen("org/m:Q4");');
    await flush();
    const d = win.document;
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'level_result', run_id: 'r1', concurrency: 1, rows: [], all: { pred_tps: 50, agg_pred_tps: 50, requests: 2, failed: 0 } });
    win.__sse.onEvent({ type: 'done', ok: true, failed_samples: 0 });
    await flush();
    const pill = d.getElementById('blStatus');
    expect(pill.textContent).toBe('complete');
    expect(pill.classList.contains('ok')).toBe(true);
    expect(pill.classList.contains('warn')).toBe(false);
  });
});

describe('a past run opens from the ledger (#1162)', () => {
  const LVL = (c, tps) => ({ concurrency: c, rows: [{ category: 'coding', requests: 4, avg_prompt_t_s: 500, avg_pred_t_s: tps, avg_latency: 4, accept_rate: null }],
    all: { requests: 4, pred_tps: tps, agg_pred_tps: tps * c, prompt_tps: 500, latency_s: 4, accept_rate: null } });
  const STORED = { p1: { ok: true, meta: { run_id: 'p1', agent_id: 'a1', ts: '2026-09-30T04:43:00Z', ok: true },
    run: { type: 'model_done', run_id: 'p1', ok: true, bench: 'qualitative', config: {}, levels: [LVL(1, 69), LVL(2, 60)], failed_samples: 0, elapsed_s: 136 } },
    gone: { ok: false, error: 'not found' } };
  const SETUP = 'window.__stored = ' + JSON.stringify(STORED) + '; window.toolsHostName = (id) => id === "a1" ? "loki" : id;';
  const $ = (win, id) => win.document.getElementById(id);

  it('fills the tiles, level buttons and table from the stored run and names its date and host', async () => {
    const win = boot(SETUP + 'BL.onOpen("org/m:Q4", { provider: "llama", agent: null, run: "p1", mode: "live" });');
    await flush(); await flush();
    expect(win.__fetches.some(([u]) => u === '/api/benchmark/live/runs/p1')).toBe(true);
    expect($(win, 'blTiles').textContent).toContain('69');
    expect($(win, 'blLevelSeg').querySelectorAll('button')).toHaveLength(2);
    expect($(win, 'blTable').textContent).toContain('coding');
    expect($(win, 'blStatus').textContent).toBe('past run');
    const strip = $(win, 'blStrip').textContent;
    expect(strip).toContain(win.BL.fmtTs('2026-09-30T04:43:00Z'));
    expect(strip).toContain('loki');
    expect(strip).toContain('2 levels · 136 s');
    expect($(win, 'benchLive').style.display).toBe('');
    expect($(win, 'blAttachBtn').style.display).toBe('');
    expect(win.BL.running()).toBe(false);
  });

  it('says so when the stored results are gone and leaves the panes empty', async () => {
    const win = boot(SETUP + 'BL.onOpen("org/m:Q4", { run: "gone" });');
    await flush(); await flush();
    expect($(win, 'blStatus').textContent).toContain('no longer stored');
    expect($(win, 'blTiles').textContent).toBe('');
    expect($(win, 'blTable').textContent).toContain('No results yet');
  });

  it('a new run replaces the shown past run', async () => {
    const win = boot(SETUP + 'BL.onOpen("org/m:Q4", { run: "p1" });');
    await flush(); await flush();
    win.BL.run();
    await flush();
    expect($(win, 'blStrip').textContent).toBe('');
    expect($(win, 'blTiles').textContent).toBe('');
    expect(win.BL.running()).toBe(true);
    win.BL.cancel();
  });

  it('a run in progress is not replaced by opening a past run', async () => {
    const win = boot(SETUP + 'BL.onOpen("org/m:Q4");');
    await flush();
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'model_start', run_id: 'r1', bench: 'qualitative', levels: [1] });
    win.__sse.onEvent({ type: 'level_result', ...LVL(1, 42) });
    const before = win.__fetches.length;
    await win.BL.onOpen('org/m:Q4', { run: 'p1' });
    await flush();
    expect(win.__fetches.slice(before).some(([u]) => u === '/api/benchmark/live/runs/p1')).toBe(false);
    expect($(win, 'blTiles').textContent).toContain('42');
    expect($(win, 'blStatus').textContent).not.toBe('past run');
    win.BL.cancel();
  });

  it('a past run\'s baseline that loads late is not applied to a new run', async () => {
    const base = (tps) => ({ levels: [{ concurrency: 1, rows: [], all: { pred_tps: tps, agg_pred_tps: tps, prompt_tps: 500, latency_s: 4, accept_rate: null } }] });
    const stored = { p4: { ...STORED.p1, run: { ...STORED.p1.run, run_id: 'p4', baseline_run_id: 'old-base' } } };
    const win = boot('window.__stored = ' + JSON.stringify(stored) + '; window.__baseDoc = ' + JSON.stringify(base(100)) + ';');
    const real = win.fetch; let release = null;
    win.fetch = (url, o) => url === '/api/benchmark/live/runs/old-base'
      ? new Promise(res => { release = () => res({ ok: true, json: () => Promise.resolve({ ok: true, run: base(50) }) }); })
      : real(url, o);
    await win.BL.onOpen('org/m:Q4', { run: 'p4' });
    await flush();
    expect(release).not.toBeNull();
    win.BL.run();
    await flush(); await flush();
    release();
    await flush(); await flush();
    win.__sse.onEvent({ type: 'model_start', run_id: 'r1', bench: 'qualitative', levels: [1] });
    win.__sse.onEvent({ type: 'level_result', ...LVL(1, 110) });
    expect($(win, 'blTiles').textContent).toContain('+10 % vs baseline');
    win.BL.cancel();
  });

  it('switching host while a past run loads drops it', async () => {
    const win = boot(SETUP);
    const real = win.fetch; let release = null;
    win.fetch = (url, o) => url === '/api/benchmark/live/runs/p1'
      ? new Promise(res => { release = () => res({ ok: true, json: () => Promise.resolve(STORED.p1) }); })
      : real(url, o);
    const first = win.BL.onOpen('org/m:Q4', { run: 'p1' });
    const second = win.BL.onOpen(undefined, { retarget: true });
    release();
    await first; await second; await flush();
    expect($(win, 'blStatus').textContent).not.toBe('past run');
    expect($(win, 'blTiles').textContent).toBe('');
  });

  it('switching host clears the previous host\'s results', async () => {
    const win = boot(SETUP + 'BL.onOpen("org/m:Q4", { run: "p1" });');
    await flush(); await flush();
    expect($(win, 'blTiles').textContent).toContain('69');
    await win.BL.onOpen(undefined, { retarget: true });
    await flush();
    expect($(win, 'blTiles').textContent).toBe('');
    expect($(win, 'blLevelSeg').querySelectorAll('button')).toHaveLength(0);
    expect($(win, 'blTable').textContent).toContain('No results yet');
    expect($(win, 'blStrip').textContent).toBe('');
    expect($(win, 'blStatus').textContent).toBe('idle');
    expect($(win, 'blAttachBtn').style.display).toBe('none');
    const before = win.__fetches.length;
    await win.BL.pinBaseline();
    expect(win.__fetches.slice(before).some(([u]) => /\/baseline$/.test(u))).toBe(false);
  });

  it('a run started elsewhere takes the view over a past run', async () => {
    const win = boot(SETUP + 'window.__busy = true; BL.onOpen("org/m:Q4", { run: "p1" });');
    await flush(); await flush();
    expect(win.BL.running()).toBe(true);
    expect($(win, 'blStatus').textContent).toContain('started elsewhere');
    expect($(win, 'blTiles').textContent).toBe('');
    win.BL.cancel();
  });
});

describe('BL run-to-run spread (#1301)', () => {
  const SP = { n: 8, min: 110, p25: 118, p50: 122, p75: 127, max: 131 };
  const LVL = { concurrency: 1, rows: [{ category: 'coding', requests: 4, avg_prompt_t_s: 500, avg_pred_t_s: 122, avg_latency: 4, accept_rate: null, spread: { pred_tps: SP } }],
    all: { requests: 8, samples: 8, pred_tps: 122, agg_pred_tps: 122, prompt_tps: 500, latency_s: 4, accept_rate: null,
      spread: { pred_tps: SP, prompt_tps: { n: 8, min: 480, p25: 490, p50: 500, p75: 510, max: 520 }, latency_s: null } } };
  const STORED = { p1: { ok: true, meta: { run_id: 'p1', agent_id: 'a1', ts: '2026-09-30T04:43:00Z', ok: true },
    run: { type: 'model_done', run_id: 'p1', ok: true, bench: 'qualitative', config: {}, levels: [LVL], failed_samples: 0, elapsed_s: 30 } } };
  const RUNS = [{ run_id: 'b1', ts: '2026-09-05T22:14:00Z', baseline: true, gen_tps: 122, gen_spread: SP, config: { bench: 'qualitative' } }];
  const SETUP = 'window.__stored = ' + JSON.stringify(STORED) + '; window.__runsList = ' + JSON.stringify(RUNS) + ';';
  const $ = (win, id) => win.document.getElementById(id);

  it('deltaText flags a drop inside the baseline spread', async () => {
    const win = await boot();
    expect(win.BL.deltaText(90, 100, false, { min: 88, max: 112 })).toEqual({ text: '−10 % · within baseline spread', cls: 'flat' });
    expect(win.BL.deltaText(80, 100, false, { min: 88, max: 112 })).toEqual({ text: '−20 % vs baseline', cls: 'down' });
    expect(win.BL.deltaText(90, 100, false, null)).toEqual({ text: '−10 % vs baseline', cls: 'down' });
  });
  it('renders range lines on the decode tile, the table and the runs dropdown (spread)', async () => {
    const win = bootSpread(SETUP + 'BL.onOpen("org/m:Q4", { provider: "llama", agent: null, run: "p1", mode: "live" });');
    await flush(); await flush();
    expect($(win, 'blTiles').querySelector('.bl-tile.hi .r').textContent).toBe('118–127 t/s · 8 requests');
    expect($(win, 'blTiles').querySelectorAll('.bl-tile')[1].querySelector('.r').textContent).toBe('490–510 t/s');
    expect($(win, 'blTiles').querySelectorAll('.bl-tile')[2].querySelector('.r')).toBeNull();
    expect($(win, 'blTable').querySelector('tr.tot small.rng').textContent).toBe('118–127');
    expect($(win, 'blTable').querySelector('tbody tr:not(.tot) small.rng').textContent).toBe('118–127');
    expect($(win, 'blBaseline').options[1].textContent.endsWith('t/s (118–127) · baseline')).toBe(true);
  });
  it('omits every range when the documents carry no spread (spread)', async () => {
    const old = JSON.parse(JSON.stringify(STORED));
    delete old.p1.run.levels[0].all.spread; delete old.p1.run.levels[0].rows[0].spread;
    const win = bootSpread('window.__stored = ' + JSON.stringify(old) + '; BL.onOpen("org/m:Q4", { run: "p1", mode: "live" });');
    await flush(); await flush();
    expect($(win, 'blTiles').querySelector('.r')).toBeNull();
    expect($(win, 'blTable').querySelector('small.rng')).toBeNull();
    expect($(win, 'blBaseline').options[1].textContent).not.toContain('(');
  });
  it('the fleet and baseline tables show the decode range (spread)', () => {
    const win = bootSpread();
    win.BL._debugFleet({ job_id: 'j1', model_id: 'org/m:Q4', done: true, config: {}, ranking: ['a'],
      hosts: [{ agent_id: 'a', hostname: 'alpha', status: 'done', run_id: 'ra', gen_tps: 122, gen_spread: SP }, { agent_id: 'b', hostname: 'bravo', status: 'done', run_id: 'rb', gen_tps: 100 },
        { agent_id: 'c', hostname: 'charlie', status: 'done', run_id: 'rc', gen_tps: 50, gen_spread: { n: 4, min: 49, p25: 49.5, p50: 50, p75: 50.5, max: 51 } }] });
    const frows = win.document.querySelectorAll('#blFleetTable tbody tr');
    expect(frows[0].querySelectorAll('td')[3].querySelector('small.rng').textContent).toBe('118–127');
    expect(frows[1].querySelector('small.rng')).toBeNull();
    expect(frows[2].querySelector('small.rng').textContent).toBe('49.0–51.0');
    win.BL._debugBaselines({ schedule: {}, baselines: [{ run_id: 'p1', model_id: 'org/m:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-02T10:00:00+00:00', gen_tps: 122, gen_spread: SP, config: {}, online: true, loaded: true, last_check: null },
      { run_id: 'p2', model_id: 'org/n:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-02T10:00:00+00:00', gen_tps: 50, config: {}, online: true, loaded: true, last_check: null }] });
    const brows = win.document.querySelectorAll('#blBaseTable tbody tr');
    expect(brows[0].querySelectorAll('td')[2].querySelector('small.rng').textContent).toBe('118–127');
    expect(brows[1].querySelector('small.rng')).toBeNull();
    const lc = (floor) => ({ ts: '2026-09-09T03:00:10+00:00', trigger: 'nightly', status: 'ok', delta_pct: -20, spread_floor: floor });
    win.BL._debugBaselines({ schedule: {}, baselines: [{ run_id: 'p3', model_id: 'org/m:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-02T10:00:00+00:00', gen_tps: 50, config: {}, online: true, loaded: true, last_check: lc(39) },
      { run_id: 'p4', model_id: 'org/n:Q4', agent_id: 'a', hostname: 'alpha', ts: '2026-09-02T10:00:00+00:00', gen_tps: 50, config: {}, online: true, loaded: true, last_check: lc(null) }] });
    const drows = win.document.querySelectorAll('#blBaseTable tbody tr');
    expect(drows[0].querySelector('.dlt').textContent).toBe('−20 % · within baseline range');
    expect(drows[1].querySelector('.dlt').textContent).toBe('−20 %');
  });
});

describe('BL conditions + baseline comparison (#1302)', () => {
  const COND_A = { hardware: { gpu: '7900 XTX', driver: 'amdgpu 6.12.0' }, backend: { name: 'llama.cpp', build: 'b1' } };
  const COND_B = { ...COND_A, backend: { name: 'llama.cpp', build: 'b2' } };
  const doc = { run_id: 'r2', model_id: 'org/m', ts: '2026-10-18T20:00:00Z', bench: 'qualitative', llama_build: 'b2', wh_per_ktok: 1.5,
    levels: [{ concurrency: 1, rows: [], all: { pred_tps: 50, prompt_tps: 900, latency_s: 2, accept_rate: 0.7 } }], conditions: COND_B };
  const base = { ...doc, run_id: 'r1', ts: '2026-10-17T20:00:00Z', levels: [{ concurrency: 1, rows: [], all: { pred_tps: 48, prompt_tps: 900 } }], conditions: COND_A };

  it('shows the conditions block and the baseline comparison card', async () => {
    const win = bootCompare();
    win.BL._debugLevels(doc.levels, { baseline: base });
    win.BL._debugDoc(doc, base);
    const d = win.document;
    expect(d.querySelector('#blCond details.cond-block')).not.toBeNull();
    expect(d.getElementById('blCompareCard').style.display).toBe('');
    expect(d.getElementById('blCompare').textContent).toContain('Compare · Live bench · org/m');
    expect(d.getElementById('blCompare').textContent).toContain('Conditions');
    win.BL._debugDoc({ ...doc, conditions: undefined }, base);
    expect(d.getElementById('blCond').innerHTML).toBe('');
    expect(d.getElementById('blCompareCard').style.display).toBe('');
    expect(d.getElementById('blCompare').textContent).toContain('Compare · Live bench · org/m');
    win.BL._debugDoc({ ...doc, conditions: undefined }, null);
    expect(d.getElementById('blCond').innerHTML).toBe('');
    expect(d.getElementById('blCompareCard').style.display).toBe('none');
    expect(d.getElementById('blCompare').innerHTML).toBe('');
    win.BL._debugDoc(null, base);
    expect(d.getElementById('blCond').innerHTML).toBe('');
    expect(d.getElementById('blCompareCard').style.display).toBe('none');
  });

  it('pseudoRun maps a Live bench doc into the comparison shape', () => {
    const p = bootCompare().BL.pseudoRun(doc);
    expect(p).toMatchObject({ tool: 'livebench', model_id: 'org/m', ts: doc.ts, ok: true,
      summary: { gen_tps: 50, ppt_tps: 900, latency_s: 2, accept_rate: 0.7, wh_per_ktok: 1.5, bench: 'qualitative', llama_build: 'b2' } });
    expect(p.conditions).toEqual(COND_B);
    expect(bootCompare().BL.pseudoRun({ model_id: 'x', ok: false, levels: [] })).toMatchObject({ ok: false, summary: { gen_tps: undefined } });
  });

  it('a stored run and its baseline take their dates from the run meta in the compare header', async () => {
    const strip = d => { const { ts, ...rest } = d; return rest; };
    const stored = {
      r2: { ok: true, meta: { run_id: 'r2', agent_id: 'a1', ts: doc.ts }, run: { ...strip(doc), type: 'model_done', config: {}, baseline_run_id: 'r1' } },
      r1: { ok: true, meta: { run_id: 'r1', agent_id: 'a1', ts: base.ts }, run: strip(base) } };
    const win = bootCompare('window.__stored = ' + JSON.stringify(stored) + '; BL.onOpen("org/m", { provider: "llama", agent: null, run: "r2", mode: "live" });');
    await flush(); await flush(); await flush();
    const head = win.document.querySelector('#blCompare thead').textContent;
    expect(head).toMatch(/Run A · [^—]+Run B · [^—]+$/);
    expect(head).not.toContain('—');
  });

  it('hides the diff Clear button inside the compare card', () => {
    expect(srcFile('css/base.css')).toMatch(/\.bl-compare \[data-diff="clear"\]\s*\{\s*display:\s*none/);
    expect(srcFile('index.html')).toMatch(/id="blCond"[\s\S]{0,200}id="blCompareCard"[\s\S]{0,300}class="[^"]*bl-compare[^"]*" id="blCompare"/);
  });

  it('collapses the compare card by default with a toggle header', () => {
    const html = srcFile('index.html');
    expect(html).toMatch(/class="bl-card bl-collapsed" id="blCompareCard"/);
    expect(html).toMatch(/id="blCompareCard"[^>]*>\s*<div class="bl-card-h tog" onclick="this\.parentElement\.classList\.toggle\('bl-collapsed'\)"><h3>Compare with baseline<\/h3>/);
  });
});

describe('Builds row (#1395)', () => {
  const VK = { path: '/opt/vk/build/bin/llama-server', dir: '/opt/vk/build/bin', name: 'vk', active: true, backend: 'Vulkan', ok: true };
  const ROCM = { path: '/opt/rocm/build/bin/llama-server', dir: '/opt/rocm/build/bin', name: 'rocm', active: false, backend: 'ROCm', ok: true };
  const bootBuilds = (bootstrap) => runHarness({ sources: [LAYOUT, STUBS, srcFile('js/lib/buildpick.js'), srcFile('js/bench-live.js')],
    bodyHtml: BODY + '<div class="bp-row" id="blBuilds"></div>', bootstrap });
  const pickRocm = (win) => { const inp = [...win.document.querySelectorAll('#blBuilds input')].find(i => i.value === ROCM.path);
    inp.checked = true; inp.dispatchEvent(new win.Event('change')); };

  it('an admin run body includes the picked builds and the switch note shows', async () => {
    const win = bootBuilds(`window._me = { admin_access: true }; window.__builds = ${JSON.stringify([VK, ROCM])}; BL.onOpen("org/m:Q4");`);
    await flush(); await flush();
    expect(win.document.getElementById('blBuilds').style.display).toBe('');
    pickRocm(win);
    expect(win.document.querySelector('#blBuilds .bp-note').textContent).toBe('The server switches to each picked build and back to vk when the run ends.');
    win.BL.run();
    await flush();
    const call = win.__fetches.find(([u]) => u === '/api/benchmark/live/run');
    expect(JSON.parse(call[1].body).builds).toEqual([VK.path, ROCM.path]);
  });

  it('a non-admin sees no Builds row and sends no builds', async () => {
    const win = bootBuilds(`window._me = { admin_access: false }; window.__builds = ${JSON.stringify([VK, ROCM])}; BL.onOpen("org/m:Q4");`);
    await flush(); await flush();
    expect(win.document.getElementById('blBuilds').style.display).toBe('none');
    win.BL.run();
    await flush();
    const call = win.__fetches.find(([u]) => u === '/api/benchmark/live/run');
    expect('builds' in JSON.parse(call[1].body)).toBe(false);
  });

  it('fleet mode hides the row and leaves builds out of the job config', async () => {
    const win = bootBuilds(`window._me = { admin_access: true }; window.__builds = ${JSON.stringify([VK, ROCM])}; BL.onOpen("org/m:Q4");`);
    await flush(); await flush();
    pickRocm(win);
    win.BL.toggleFleet();
    await flush();
    expect(win.document.getElementById('blBuilds').style.display).toBe('none');
    expect('builds' in win.BL._config()).toBe(false);
  });

  it('build events become progress lines and the stored run id is what attaches', async () => {
    const win = bootBuilds(`window._me = { admin_access: true }; window.__runId = "s1"; window.__builds = ${JSON.stringify([VK, ROCM])}; BL.onOpen("org/m:Q4");`);
    await flush(); await flush();
    pickRocm(win);
    win.BL.run();
    await flush();
    win.__sse.onEvent({ type: 'build_start', run_id: 's1', build: 'rocm', path: ROCM.path, index: 1, total: 2 });
    win.__sse.onEvent({ type: 'build_failed', run_id: 's1', build: 'rocm', stage: 'load', error: 'out of memory' });
    win.__sse.onEvent({ type: 'model_done', run_id: 's1', stored_run_id: 's1-b0', build: 'vk', ok: true, levels: [], elapsed_s: 5 });
    win.__sse.onEvent({ type: 'switch_back', run_id: 's1', ok: true });
    win.__sse.onEvent({ type: 'done', run_id: 's1', ok: true });
    await flush();
    const text = win.document.getElementById('blLog').textContent;
    expect(text).toContain('Build 2 of 2: rocm');
    expect(text).toContain('rocm could not be used: out of memory');
    expect(text).toContain('Switched back to vk');
    win.fetch = vi.fn(async () => ({ json: async () => ({ ok: true, attached: 'created', card: {} }) }));
    await win.BL.addToReportCard();
    expect(JSON.parse(win.fetch.mock.calls[0][1].body)).toEqual({ run_id: 's1-b0' });
  });
});
