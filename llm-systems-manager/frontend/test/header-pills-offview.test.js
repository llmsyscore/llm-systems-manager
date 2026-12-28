// #806: off-view (Admin, Events) the LMS and vLLM header pills still refresh
// on every 5th tick, updating only the pill.
import { describe, test, expect, beforeEach, afterEach, vi } from 'vitest';
import EN from '../js/lib/energy.js';
import { srcFile, fnSrc, evalGlobal } from './helpers/harness.js';

const lmsSrc = srcFile('js/lmstudio.js');
window.EN = EN;
const vllmSrc = srcFile('js/vllm.js');

function load(src, names) {
  for (const name of names) {
    const fn = fnSrc(src, name);
    expect(fn, `${name} not found`).toBeTruthy();
    evalGlobal(fn + `\nwindow.${name} = ${name};`);
  }
}

beforeEach(() => {
  document.body.innerHTML = `
    <div id="lmsStateBanner" class="state-banner state-unknown"><span id="lmsStateText">LMS · —</span></div>
    <div id="vllmStateBanner" class="state-banner state-unknown"><span id="vllmStateText">VLLM · —</span></div>`;
  window._agentClaimKey = (k) => k;
  window._claims = [];
  window._claim = (k) => { window._claims.push(k); return true; };
  window._release = () => {};
  window._selectedAgent = undefined;
  window._pillHidden = (id) => document.getElementById(id).style.display === 'none';
});
afterEach(() => vi.restoreAllMocks());

describe('LMS header pill off-view', () => {
  beforeEach(() => {
    window._lmsPillTick = 0;
    window._lmsMetricsViewActive = () => false;
    window._fetchT = vi.fn(() => Promise.resolve({ json: async () => ({
      agent_online: true, ps: [{ model: 'nvidia/nemotron-3-nano-4b', status: 'IDLE' }], models: ['x'] }) }));
    load(lmsSrc, ['_updateLmsHeaderPill', 'fetchLMStudioMetrics']);
  });

  test('four off-view ticks fetch nothing; the fifth refreshes only the pill', async () => {
    for (let i = 0; i < 4; i++) await window.fetchLMStudioMetrics();
    expect(window._fetchT).not.toHaveBeenCalled();
    await window.fetchLMStudioMetrics();
    expect(window._fetchT).toHaveBeenCalledTimes(1);
    expect(window._fetchT.mock.calls[0][0]).toBe('/api/lmstudio/metrics?light=1');
    expect(window._claims).toEqual(['fetchLMStudioMetrics:pill']);
    expect(document.getElementById('lmsStateText').textContent).toBe('LMS · Idle · nvidia/nemotron-3-nano-4b');
    expect(document.getElementById('lmsStateBanner').className).toBe('state-banner state-sleeping');
    expect(window._lmsMetrics).toBeUndefined();
  });

  test.each([['LOADING', 'Idle'], ['UNLOADING', 'Idle'], ['DOWNLOADING', 'Idle'], ['PROCESSINGPROMPT', 'Active'],
    ['generating', 'Active']])('status %s reads %s (#1540)', (status, word) => {
    window._updateLmsHeaderPill({ agent_online: true, ps: [{ model: 'phi4', status }] });
    expect(document.getElementById('lmsStateText').textContent).toBe(`LMS · ${word} · phi4`);
  });

  test('the pill shows the busy model when another is loading', () => {
    window._updateLmsHeaderPill({ agent_online: true, ps: [{ model: 'gemma', status: 'LOADING' }, { model: 'phi4', status: 'GENERATING' }] });
    expect(document.getElementById('lmsStateText').textContent).toBe('LMS · Active · phi4');
  });

  test('a model card is active only while handling requests', () => {
    load(lmsSrc, ['_lmsPill']);
    const pill = (s, loaded = true) => { const p = window._lmsPill(s, loaded); return [p.state, p.label]; };
    expect(pill('LOADING')).toEqual(['idle', 'Loading']);
    expect(pill('PROCESSINGPROMPT')).toEqual(['active', 'Processing']);
    expect(pill('GENERATING')).toEqual(['active', 'Generating']);
    expect(pill('IDLE')).toEqual(['idle', 'Loaded']);
    expect(pill('', false)).toEqual(['unloaded', 'Unloaded']);
  });

  test('a hidden pill (no LMS agent) never fetches off-view', async () => {
    document.getElementById('lmsStateBanner').style.display = 'none';
    for (let i = 0; i < 10; i++) await window.fetchLMStudioMetrics();
    expect(window._fetchT).not.toHaveBeenCalled();
  });
});

describe('vLLM header pill off-view', () => {
  beforeEach(() => {
    window._vllmPillTick = 0;
    window._vllmMetricsViewActive = () => false;
    window._fetchT = vi.fn(() => Promise.resolve({ json: async () => ({
      agent_online: true, vllm: { state: 'running', model: 'org/mistral-small-24b' } }) }));
    load(vllmSrc, ['_vllmKeyWord', '_updateVllmHeaderPill', 'fetchVllmMetrics']);
  });

  test('four off-view ticks fetch nothing; the fifth refreshes only the pill', async () => {
    for (let i = 0; i < 4; i++) await window.fetchVllmMetrics();
    expect(window._fetchT).not.toHaveBeenCalled();
    await window.fetchVllmMetrics();
    expect(window._fetchT).toHaveBeenCalledTimes(1);
    expect(window._fetchT.mock.calls[0][0]).toBe('/api/vllm/metrics?light=1');
    expect(window._claims).toEqual(['fetchVllmMetrics:pill']);
    expect(document.getElementById('vllmStateText').textContent).toBe('VLLM · Active · mistral-small-24b');
    expect(document.getElementById('vllmStateBanner').className).toBe('state-banner state-awake');
    expect(window._vllmMetrics).toBeUndefined();
  });
});

// #1432: Dashboards · LM Studio and vLLM are host pages that poll their own data, so there
// these polls only keep the header pill current; LLM Control still gets the full payload.
describe('host pages fetch only the light pill payload', () => {
  const view = (src, name) => load(src, [name]);

  test('LM Studio: light on its dashboard page, full on LLM Control', async () => {
    view(lmsSrc, '_lmsMetricsViewActive');
    window._lmsPillTick = 0;
    window._fetchT = vi.fn(() => Promise.resolve({ json: async () => ({ agent_online: true, ps: [], models: [] }) }));
    load(lmsSrc, ['_updateLmsHeaderPill', 'fetchLMStudioMetrics']);
    window._activeTab = 'dashboard';
    window._subTabState = { dashboard: 'lmstudio', llm: 'lmstudio' };
    expect(window._lmsMetricsViewActive()).toBe(false);
    for (let i = 0; i < 5; i++) await window.fetchLMStudioMetrics();
    expect(window._fetchT.mock.calls.map(c => c[0])).toEqual(['/api/lmstudio/metrics?light=1']);
    window._activeTab = 'llm';
    expect(window._lmsMetricsViewActive()).toBe(true);
    window._activeTab = 'overall';
    expect(window._lmsMetricsViewActive()).toBe(true);
  });

  test('vLLM: light on its dashboard page, full on LLM Control', async () => {
    view(vllmSrc, '_vllmMetricsViewActive');
    window._vllmPillTick = 0;
    window._fetchT = vi.fn(() => Promise.resolve({ json: async () => ({ agent_online: true, vllm: {} }) }));
    load(vllmSrc, ['_vllmKeyWord', '_updateVllmHeaderPill', 'fetchVllmMetrics']);
    window._activeTab = 'dashboard';
    window._subTabState = { dashboard: 'vllm', llm: 'vllm' };
    for (let i = 0; i < 5; i++) await window.fetchVllmMetrics();
    expect(window._fetchT.mock.calls.map(c => c[0])).toEqual(['/api/vllm/metrics?light=1']);
    window._activeTab = 'llm';
    expect(window._vllmMetricsViewActive()).toBe(true);
    window._subTabState = { dashboard: 'vllm', llm: 'llamacpp' };
    expect(window._vllmMetricsViewActive()).toBe(false);
  });
});
