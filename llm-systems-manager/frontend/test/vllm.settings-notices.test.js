// #1421: vLLM notices, Save, hidden controls and server states on LLM Control · vLLM.
import { describe, test, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import { srcFile, runHarness, fnSrc, blockSrc, flush } from './helpers/harness.js';

const DOC = new JSDOM(srcFile('index.html')).window.document;
const PANEL = DOC.getElementById('llm-vllm').outerHTML;
const FOUND = srcFile('js/foundation.js');
const SAVE_MARK = '// ===== Settings Save button (#1421) ';
const SAVE_BTN = blockSrc(FOUND, SAVE_MARK + 'begin', SAVE_MARK + 'end');

const base = { settings_source: 'saved', api_url: 'http://127.0.0.1:8001', unit: 'my-vllm.service', unit_state: 'active',
               model: 'org/name', container: false, controllable: true, control_reason: '', needs_key: false, key_set: false,
               config_file: '', unit_user: 'llmsys', agent_user: 'llmsys', helper_update: false, root_update_cmd: '', install_type: 'script' };
const FOUND_TEXT = 'Found vLLM on this computer (port 8001, model org/name, service my-vllm.service). Save these settings so they are kept after a restart.';
const NO_CONTROL = { controllable: false, control_reason: 'x' };

const payload = (settings, state = 'running', extra = {}) => ({ agent_online: true, agent_id: 'a1',
  vllm: { state, model: state === 'running' ? 'org/name' : null, models: state === 'running' ? ['org/name'] : [], port: 8001,
          ...(settings ? { settings } : {}), ...extra } });

function page(d, bootstrap = '') {
  return runHarness({
    sources: [`
      Object.defineProperty(document, 'hidden', { value: false, configurable: true });
      window._activeTab = 'llm'; window._subTabState = { llm: 'vllm' };
      window._claim = () => true; window._release = () => {}; window._agentClaimKey = (n) => n; window._pillHidden = () => false;
      window.LivePause = { every: () => 0 };
      window.shortName = s => String(s).split('/').pop();
      window.__d = ${JSON.stringify(d)};
      window._fetchT = () => Promise.resolve({ json: () => Promise.resolve(window.__d) });
      window.__toasts = []; window.__posts = []; window.__asked = []; window.__confirm = true;
      window._toastErr = m => window.__toasts.push(m);
      window.__oks = []; window._themedToast = m => window.__oks.push(m);
      window._themedConfirm = o => { window.__asked.push(o); return Promise.resolve(window.__confirm); };
      window.__resp = { ok: true, body: { ok: true } };
      window.fetch = (u, o) => { window.__posts.push([String(u), o && o.method]);
        return Promise.resolve({ ok: window.__resp.ok, json: () => Promise.resolve(window.__resp.body) }); };`,
      fnSrc(FOUND, '_esc'), SAVE_BTN, srcFile('js/lib/modelcards.js'), srcFile('js/vllm.js')],
    bodyHtml: PANEL + '<div id="vllmStateBanner"></div><span id="vllmStateText"></span>', bootstrap,
  });
}
async function shown(d, bootstrap) {
  const w = page(d, bootstrap);
  await w.fetchVllmMetrics();
  w.__posts.length = 0;
  return w;
}
const $ = (w, id) => w.document.getElementById(id);
const notes = (w) => [...w.document.querySelectorAll('#vllmSettingsBanner .mc-mode-text')].map(e => e.textContent);
const texts = (s, state) => {
  const w = page({});
  return w.eval("vllmSettingsNotices")(s, state).map(n => {
    const el = w.document.createElement('div');
    el.innerHTML = n.text;
    return el.textContent;
  });
};
const hidden = (w) => ['vllmBtnStart', 'vllmBtnStop', 'vllmBtnRestart', 'vllmBtnConfig'].map(id => $(w, id).style.display === 'none');

describe('vllmSettingsNotices', () => {
  test('saved and running shows nothing', () => { expect(texts(base, 'running')).toEqual([]); });
  test('an agent without the settings block shows nothing', () => {
    for (const s of [undefined, null, {}, 'x']) for (const st of ['running', 'down', undefined]) expect(texts(s, st)).toEqual([]);
  });
  test('found', () => { expect(texts({ ...base, settings_source: 'detected' }, 'running')).toEqual([FOUND_TEXT]); });
  test('stopped', () => {
    expect(texts(base, 'stopped')).toEqual(['vLLM is installed but stopped (my-vllm.service, port 8001, model org/name). Press Start to run it.']);
  });
  test('starting', () => {
    expect(texts(base, 'starting')).toEqual(['vLLM is starting. Loading a model can take several minutes.']);
  });
  test('container', () => {
    expect(texts({ ...base, container: true, unit: '', ...NO_CONTROL }, 'running'))
      .toEqual(['vLLM runs in a container. Models and chat work here; start and stop it with Docker.']);
  });
  test('a container the agent can control has no Docker notice', () => {
    expect(texts({ ...base, container: true }, 'running')).toEqual([]);
  });
  test('a container that wants a key does not claim that models work', () => {
    const t = texts({ ...base, container: true, unit: '', ...NO_CONTROL, needs_key: true }, 'running').join('\n');
    expect(t).toContain('vLLM runs in a container. Start and stop it with Docker.');
    expect(t).not.toContain('Models and chat work');
    expect(t).toContain('needs an API key');
  });
  test('a container address that can change is shown without Save', () => {
    const w = page({});
    const list = w.eval("vllmSettingsNotices")({ ...base, settings_source: 'default', container: true, unit: '', ...NO_CONTROL,
                                         api_url: 'http://172.17.0.2:8000' }, 'running');
    expect(list[0].text).toContain('Found vLLM on this computer (port 8000, model org/name).');
    expect(list[0].text).not.toContain('Save');
    expect(list[0].text).toContain('The address of its container can change, so it is not saved. The agent looks for it again each time it restarts.');
    expect(list.every(n => !n.buttons)).toBe(true);
  });
  test('a wrapped service shows the agent reason', () => {
    const why = "my-vllm.service does not run vLLM directly, so the agent can't start or stop it. Use systemctl on this computer.";
    expect(texts({ ...base, controllable: false, control_reason: why }, 'running')).toEqual([why]);
    expect(texts({ ...base, controllable: false, control_reason: why }, 'stopped'))
      .toEqual(['vLLM is installed but stopped (my-vllm.service, port 8001, model org/name).', why]);
  });
  test('a server that is no service says what still works', () => {
    expect(texts({ ...base, unit: '', controllable: false, control_reason: 'No vLLM service was found on this computer.' }, 'running'))
      .toEqual(['vLLM does not run as a service on this computer, so the dashboard cannot start, stop or change it. Models and chat still work.']);
    expect(texts({ ...base, unit: '', controllable: false, control_reason: 'No vLLM service was found on this computer.' }, 'down'))
      .toEqual(['No vLLM service was found on this computer.']);
  });
  test('needs a key: missing and refused read differently', () => {
    const missing = texts({ ...base, needs_key: true }, 'running');
    expect(missing).toHaveLength(1);
    expect(missing[0]).toMatch(/^vLLM is running but needs an API key\. Set it as VLLM_API_KEY in agent_config\.yaml/);
    const held = texts({ ...base, needs_key: true, key_note: 'Press Save <b>now</b>.' }, 'running');
    expect(held).toEqual(['Press Save <b>now</b>.']);
    expect(held.join()).not.toContain('Set it as');
    const refused = texts({ ...base, needs_key: true, key_set: true }, 'running');
    expect(refused).toHaveLength(1);
    expect(refused[0]).toMatch(/^vLLM refused the API key the agent uses\. Check VLLM_API_KEY in agent_config\.yaml/);
    expect(texts({ ...base, needs_key: true, key_set: true }, 'stopped').join()).not.toContain('API key');
  });
  test('found and needs a key show together', () => {
    const t = texts({ ...base, settings_source: 'detected', needs_key: true, model: '' }, 'running');
    expect(t[0]).toBe('Found vLLM on this computer (port 8001, service my-vllm.service). Save these settings so they are kept after a restart.');
    expect(t[1]).toContain('needs an API key');
  });
  test('root update: a command for script and package, a sentence for binary', () => {
    const w = page({});
    const go = (install_type, root_update_cmd) => {
      const list = w.eval("vllmSettingsNotices")({ ...base, controllable: false, control_reason: 'long reason', helper_update: true, install_type, root_update_cmd }, 'running');
      expect(list).toHaveLength(1);
      const el = w.document.createElement('div');
      el.innerHTML = list[0].text;
      return el;
    };
    const script = go('script', 'sudo bash <(curl x) --update');
    expect(script.querySelector('pre.mc-cmd').textContent).toBe('sudo bash <(curl x) --update');
    expect(script.textContent).toContain('install script');
    const pkg = go('package', 'sudo dpkg-reconfigure llm-systems-agent');
    expect(pkg.querySelector('pre.mc-cmd').textContent).toBe('sudo dpkg-reconfigure llm-systems-agent');
    expect(pkg.textContent).toContain('from a package');
    const bin = go('binary', 'this agent was installed from the binary tarball; see the guide to add it');
    expect(bin.querySelector('pre')).toBeNull();
    expect(bin.textContent).toContain('this agent was installed from the binary tarball; see the guide to add it');
    for (const el of [script, pkg, bin]) expect(el.textContent).toContain('my-vllm.service');
  });
  test('blank values leave no gaps', () => {
    const bare = { ...base, unit: '', model: '', api_url: '', control_reason: undefined, root_update_cmd: undefined };
    const cases = [[{ settings_source: 'detected' }, 'running'], [{}, 'stopped'], [{}, 'starting'], [{ container: true, controllable: false }, 'running'],
      [{ controllable: false }, 'running'], [{ controllable: false }, 'down'], [{ controllable: false, helper_update: true }, 'running'],
      [{ needs_key: true }, 'running'], [{ settings_source: 'default', container: true, controllable: false, api_url: 'http://172.17.0.2' }, 'running']];
    for (const [over, st] of cases) for (const t of texts({ ...bare, ...over }, st)) {
      expect(t).not.toMatch(/undefined|null|NaN|\(\)|\( |, ,|,\s*\)|\s{2,}| \.|\(,/);
      expect(t.trim()).not.toBe('');
    }
    expect(texts({ ...bare, settings_source: 'detected' }, 'running')[0])
      .toBe('Found vLLM on this computer. Save these settings so they are kept after a restart.');
    expect(texts(bare, 'stopped')[0]).toBe('vLLM is installed but stopped. Press Start to run it.');
  });
  test('settings from a config file are named while the server does not answer', () => {
    const s = { ...base, config_file: '/etc/vllm.yaml' };
    expect(texts(s, 'starting').join()).toContain('/etc/vllm.yaml');
    expect(texts(s, 'running')).toEqual([]);
  });
  test('values are HTML-escaped', async () => {
    const w = await shown(payload({ ...base, settings_source: 'detected', model: '<b>m</b>', unit: '<i>u.service', controllable: false,
                                    control_reason: '<u>why</u>', config_file: '<s>f' }, 'starting'));
    expect(w.document.querySelector('#vllmSettingsBanner :is(b, i, u, s)')).toBeNull();
    expect(notes(w).join('\n')).toContain('model <b>m</b>, service <i>u.service');
  });
});

describe('the page', () => {
  test('found: Save asks, posts to the agent and refreshes', async () => {
    const w = await shown(payload({ ...base, settings_source: 'detected' }));
    expect(notes(w)).toEqual([FOUND_TEXT]);
    const btn = w.document.querySelector('#vllmSettingsBanner button');
    expect(btn.textContent).toBe('Save');
    btn.click();
    await flush(); await flush();
    expect(w.__asked).toHaveLength(1);
    expect(w.__posts).toEqual([['/api/vllm/settings/save', 'POST']]);
    expect(w.__toasts).toEqual([]);
    expect(hidden(w)).toEqual([false, false, false, false]);
  });
  test('Save does nothing after Cancel, and shows the agent detail when refused', async () => {
    const w = await shown(payload({ ...base, settings_source: 'detected' }), '__confirm = false;');
    const btn = w.document.querySelector('#vllmSettingsBanner button');
    btn.click();
    await flush(); await flush();
    expect(w.__posts).toEqual([]);
    w.__confirm = true;
    w.__resp = { ok: false, body: { reason: 'not-detected', detail: 'There are no detected settings to save.' } };
    btn.click();
    await flush(); await flush(); await flush();
    expect(w.__toasts).toEqual(['There are no detected settings to save.']);
  });
  test('an operator sees who can save instead of the button', async () => {
    const w = await shown(payload({ ...base, settings_source: 'detected' }), 'window._me = { admin_access: false };');
    expect(w.document.querySelector('#vllmSettingsBanner button')).toBeNull();
    expect(notes(w)[0]).toBe(FOUND_TEXT + ' Saving needs an admin.');
  });
  test('Save goes to the agent picked in the vLLM view', async () => {
    const w = await shown(payload({ ...base, settings_source: 'detected' }));
    const s = w.document.createElement('script');
    s.textContent = blockSrc(FOUND, '// ── Multi-agent picker state', '// Shared helpers: HTML escaping', { includeEnd: false })
      + ' window._selectedAgents.vllm = "agent-2";';
    w.document.head.appendChild(s);
    w.document.querySelector('#vllmSettingsBanner button').click();
    await flush(); await flush();
    expect(w.__posts[0][0]).toBe('/api/vllm/settings/save?agent=agent-2');
  });
  test('stopped: badge, pills, Start and Status', async () => {
    const w = await shown(payload(base, 'stopped'));
    expect($(w, 'vllmCtrlBadge').textContent).toBe('stopped');
    expect($(w, 'vllmSrvPill').textContent).toBe('Server OFF');
    expect($(w, 'vllmStateText').textContent).toBe('VLLM · stopped');
    expect(['vllmBtnStart', 'vllmBtnStop', 'vllmBtnRestart', 'vllmBtnStatus'].map(id => $(w, id).disabled)).toEqual([false, true, true, false]);
  });
  test('a server that keeps restarting points to the log', async () => {
    const bad = { ...base, start_failing: true };
    expect(texts(bad, 'starting')).toEqual(['vLLM has restarted by itself more than once without answering. Press Server Log to see why.']);
    expect(texts({ ...bad, container: true }, 'starting')[0]).toBe('vLLM has restarted by itself more than once without answering. Its log in Docker shows why.');
    expect(texts(bad, 'running')).toEqual([]);
    const w = await shown(payload(bad, 'starting'));
    expect($(w, 'vllmCtrlBadge').textContent).toBe('keeps restarting');
    expect($(w, 'vllmSrvPill').textContent).toBe('Keeps restarting');
    expect($(w, 'vllmStateText').textContent).toBe('VLLM · keeps restarting');
    expect($(w, 'vllmModelCards').textContent).toContain('vLLM keeps restarting');
    expect($(w, 'vllmBtnStop').disabled).toBe(false);
  });
  test('starting: badge, pills, and Stop works while it loads', async () => {
    const w = await shown(payload(base, 'starting'));
    expect($(w, 'vllmCtrlBadge').textContent).toBe('starting');
    expect($(w, 'vllmSrvPill').textContent).toBe('Server starting');
    expect($(w, 'vllmStateText').textContent).toBe('VLLM · starting');
    expect(['vllmBtnStart', 'vllmBtnStop', 'vllmBtnRestart', 'vllmBtnStatus'].map(id => $(w, id).disabled)).toEqual([true, false, false, false]);
    expect($(w, 'vllmModelCards').textContent).not.toContain('start the vLLM unit');
  });
  test('checked again after a lost connection: no Save and nothing about a key', async () => {
    const s = { ...base, settings_source: 'detected', needs_key: true, key_note: 'The agent is checking the vLLM server again. Try again in a few seconds.' };
    const w = await shown(payload({ ...s, rechecking: true }, 'running', { model: null, models: [] }));
    expect(notes(w)).toEqual([s.key_note]);
    expect(w.document.querySelector('#vllmSettingsBanner button')).toBeNull();
    expect($(w, 'vllmCtrlBadge').textContent).toBe('running — checking again');
    expect($(w, 'vllmStateText').textContent).toBe('VLLM · Active · checking again');
    expect($(w, 'vllmModelCards').textContent).toBe('The agent is checking the vLLM server again.');
    expect(w.eval('vllmServerStatus')(w.__d)).toMatchObject({ checking: true, noRun: true, canStart: false,
      text: '<b>The agent is checking the vLLM server again.</b> Try again in a few seconds.' });
    expect(w.document.body.textContent).not.toMatch(/VLLM_API_KEY|needs an API key/);
    // Not confirmed: today's texts, with Save.
    w.__d = payload({ ...s, key_note: 'Press Save to use the key with this server.' }, 'running', { model: null, models: [] });
    await w.fetchVllmMetrics();
    expect(notes(w)).toEqual([expect.stringContaining('Found vLLM on this computer'), 'Press Save to use the key with this server.']);
    expect($(w, 'vllmCtrlBadge').textContent).toBe('running — needs an API key');
    expect(w.eval('vllmServerStatus')(w.__d).checking).toBe(false);
  });
  test('a server that does not run keeps its Save notice while a check is waiting', () => {
    expect(texts({ ...base, settings_source: 'detected', rechecking: true }, 'stopped')[0]).toBe(FOUND_TEXT);
  });
  test('stopping: badge, pills, notice, and no Start, Stop or Restart', async () => {
    const w = await shown(payload(base, 'stopping'));
    expect(notes(w)).toEqual(['vLLM is stopping. This can take up to 3 minutes.']);
    expect($(w, 'vllmCtrlBadge').textContent).toBe('stopping');
    expect($(w, 'vllmSrvPill').textContent).toBe('Server stopping');
    expect($(w, 'vllmSrvPill').className).toContain('p-busy');
    expect($(w, 'vllmStateText').textContent).toBe('VLLM · stopping');
    expect(['vllmBtnStart', 'vllmBtnStop', 'vllmBtnRestart', 'vllmBtnStatus'].map(id => $(w, id).disabled)).toEqual([true, true, true, false]);
    expect($(w, 'vllmModelCards').textContent).toBe('No models served — vLLM is stopping.');
    expect(w.eval('vllmServerStatus')(payload(base, 'stopping')))
      .toMatchObject({ stopping: true, off: true, noRun: true, canStart: false, text: '<b>vLLM server is stopping.</b> This can take up to 3 minutes.' });
    w.__d = payload(base, 'stopped');
    await w.fetchVllmMetrics();
    expect($(w, 'vllmBtnStart').disabled).toBe(false);
  });
  test('container: the buttons that cannot work are hidden, Status stays', async () => {
    const w = await shown(payload({ ...base, container: true, unit: '', ...NO_CONTROL }));
    expect(hidden(w)).toEqual([true, true, true, true]);
    expect($(w, 'vllmBtnStatus').style.display).toBe('');
    expect($(w, 'vllmModelHint').style.display).toBe('none');
    // The next host's settings bring them back.
    w.__d = payload(base);
    await w.fetchVllmMetrics();
    expect(hidden(w)).toEqual([false, false, false, false]);
    expect($(w, 'vllmModelHint').style.display).toBe('');
  });
  test('an old agent without settings renders as before', async () => {
    const w = await shown(payload(null, 'down'));
    expect($(w, 'vllmSettingsBanner').innerHTML).toBe('');
    expect($(w, 'vllmSettingsBanner').style.display).toBe('none');
    expect($(w, 'vllmCtrlBadge').textContent).toBe('server down');
    expect($(w, 'vllmSrvPill').textContent).toBe('Server OFF');
    expect(hidden(w)).toEqual([false, false, false, false]);
    expect(['vllmBtnStart', 'vllmBtnStop', 'vllmBtnRestart', 'vllmBtnStatus'].map(id => $(w, id).disabled)).toEqual([false, true, true, true]);
    expect($(w, 'vllmModelCards').textContent).toBe('No models served — start the vLLM unit or check Server Config.');
    w.__d = payload(null);
    await w.fetchVllmMetrics();
    expect($(w, 'vllmCtrlBadge').textContent).toBe('running — org/name');
  });
  test('an offline agent clears the notices', async () => {
    const w = await shown(payload({ ...base, settings_source: 'detected' }));
    w.__d = { ...payload({ ...base, settings_source: 'detected' }), agent_online: false };
    await w.fetchVllmMetrics();
    expect($(w, 'vllmSettingsBanner').innerHTML).toBe('');
    expect($(w, 'vllmCtrlBadge').textContent).toBe('agent offline');
  });
  test('a failed start shows the full reason as a toast', async () => {
    const w = await shown(payload(base, 'stopped'), "__resp = { ok: true, body: { ok: false, error: 'Unit my-vllm.service failed.\\nLine two' } };");
    await w.vllmServerAction('start');
    expect(w.__toasts).toEqual(['Unit my-vllm.service failed.\nLine two']);
    w.__resp = { ok: false, body: { detail: 'vLLM is not enabled' } };
    await w.vllmServerAction('start');
    expect(w.__toasts[1]).toBe('vLLM is not enabled');
    w.__resp = { ok: true, body: { ok: true } };
    await w.vllmServerAction('start');
    expect(w.__toasts).toHaveLength(2);
  });
  test('the notices sit above Models, outside the collapsible sections', () => {
    const ban = DOC.getElementById('vllmSettingsBanner');
    expect(ban.parentElement.id).toBe('llm-vllm');
    expect(ban.compareDocumentPosition(DOC.getElementById('vllmSecModels')) & 4).toBe(4);
  });
});

test('the text of a running action is spelled right for every provider', async () => {
  for (const [file, fn, id] of [['llmcontrol', 'serverAction', 'serverCtrlStatus'], ['lmstudio', 'lmsServerAction', 'lmsCtrlStatus'], ['vllm', 'vllmServerAction', 'vllmCtrlStatus']]) {
    const w = runHarness({ sources: ["window._themedConfirm = () => Promise.resolve(true); window.fetch = () => new Promise(() => {});", fnSrc(srcFile(`js/${file}.js`), fn)],
                           bodyHtml: `<span id="${id}"></span>` });
    for (const [action, text] of [['start', 'Starting...'], ['stop', 'Stopping...'], ['restart', 'Restarting...']]) {
      w[fn](action);
      await flush();
      expect(w.document.getElementById(id).textContent).toBe(text);
    }
  }
});

describe('badge and pill', () => {
  const both = async (settings, extra) => {
    const w = await shown(payload(settings, 'running', extra));
    return [$(w, 'vllmCtrlBadge').textContent, $(w, 'vllmStateText').textContent];
  };
  test('name the missing key, leave out a blank model, and keep a known one', async () => {
    expect(await both({ ...base, needs_key: true }, { model: null, models: [] })).toEqual(['running — needs an API key', 'VLLM · Active · needs an API key']);
    expect(await both(base, { model: '', models: [] })).toEqual(['running', 'VLLM · Active']);
    expect(await both(null, { model: undefined, models: [] })).toEqual(['running', 'VLLM · Active']);
    expect(await both(base)).toEqual(['running — org/name', 'VLLM · Active · name']);
  });
  test('a running server without a readable model is not told to start', async () => {
    for (const s of [base, null, { ...base, controllable: false }]) {
      const w = await shown(payload(s, 'running', { model: null, models: [] }));
      expect($(w, 'vllmModelCards').textContent).toBe("vLLM is running, but the agent cannot read its model.");
    }
    const key = await shown(payload({ ...base, needs_key: true }, 'running', { model: null, models: [] }));
    expect($(key, 'vllmModelCards').textContent).toBe('The model shows here once the agent has the right API key.');
  });
  test('a long model name is shown in full under the buttons, a short one is not repeated', async () => {
    const long = 'org/' + 'x'.repeat(60);
    const w = await shown(payload(base, 'running', { model: long, models: [long] }));
    expect(w.document.querySelector('#vllmCtrlBadge .status__txt').textContent).toBe('running — ' + long);
    expect($(w, 'vllmModelFull').textContent).toBe('Model: ' + long);
    expect($(w, 'vllmModelFull').style.display).toBe('');
    w.__d = payload(base);
    await w.fetchVllmMetrics();
    expect($(w, 'vllmModelFull').style.display).toBe('none');
  });
});

describe('Save feedback', () => {
  const found = (over) => payload({ ...base, settings_source: 'detected', ...over });
  const btn = (w) => w.document.querySelector('#vllmSettingsBanner [data-act="vllm-settings-save"]');
  const shownBtn = (w) => !!btn(w) && btn(w).style.display !== 'none';
  const slow = `window.fetch = (u, o) => { window.__posts.push([String(u), o && o.method]); return new Promise(r => { window.__answer = body => r({ ok: body.ok, json: () => Promise.resolve(body) }); }); };`;
  test('one request at a time, also when the notices are drawn again', async () => {
    const w = await shown(found(), slow);
    btn(w).click(); btn(w).click();
    await flush(); await flush();
    expect(w.__asked).toHaveLength(1);
    expect(btn(w).disabled).toBe(true);
    w.__d = found({ model: 'org/other' });
    await w.fetchVllmMetrics();
    expect(btn(w).disabled).toBe(true);
    btn(w).click();
    await flush(); await flush();
    expect(w.__posts).toHaveLength(1);
  });
  test('success says so and keeps the button away until the sample changes', async () => {
    const w = await shown(found());
    btn(w).click();
    await flush(); await flush(); await flush();
    expect(w.__oks).toEqual(['Settings saved.']);
    expect(shownBtn(w)).toBe(false);
    await w.fetchVllmMetrics();
    expect(shownBtn(w)).toBe(false);
    w.__d = found({ api_url: 'http://127.0.0.1:9000' });
    await w.fetchVllmMetrics();
    expect(shownBtn(w)).toBe(true);
    expect(btn(w).disabled).toBe(false);
  });
  test('another host keeps its own button', async () => {
    const w = await shown(found());
    btn(w).click();
    await flush(); await flush(); await flush();
    w.__d = { ...found(), agent_id: 'a2' };
    await w.fetchVllmMetrics();
    expect(shownBtn(w)).toBe(true);
  });
  test('a refused save and Cancel enable the button again', async () => {
    const w = await shown(found(), "__resp = { ok: false, body: { detail: 'no' } };");
    btn(w).click();
    await flush(); await flush(); await flush();
    expect(w.__toasts).toEqual(['no']);
    expect(w.__oks).toEqual([]);
    expect([shownBtn(w), btn(w).disabled]).toEqual([true, false]);
    w.__confirm = false;
    btn(w).click();
    await flush(); await flush();
    expect(btn(w).disabled).toBe(false);
  });
});

describe('reasons and help links', () => {
  const ctl = { ...base, unit: '', controllable: false };
  test('only the no-service reason reads as "does not run as a service"', () => {
    expect(texts({ ...ctl, control_reason: "The agent can't ask systemd about the vLLM service." }, 'running'))
      .toEqual(["The agent can't ask systemd about the vLLM service."]);
    expect(texts({ ...ctl, control_reason: 'No vLLM service was found on this computer.' }, 'running')[0]).toContain('does not run as a service');
  });
  test('the no-service reason is still the agent text', () => {
    expect(srcFile('../../agent/providers/vllm.py')).toContain('_NO_UNIT = "No vLLM service was found on this computer."');
  });
  test('a binary install links to the section about your own server', () => {
    const link = (install_type) => page({}).eval("vllmSettingsNotices")({ ...base, controllable: false, helper_update: true, install_type, root_update_cmd: 'x' }, 'running')[0].buttons;
    expect(link('binary')).toContain('DEPLOYMENT.md#using-a-vllm-server-you-run-yourself"');
    expect(link('script')).toContain('#updating-the-agents-helper"');
    expect(link('package')).toContain('#updating-the-agents-helper"');
  });
});

describe('narrow screens', () => {
  const css = srcFile('css/base.css') + srcFile('css/modelcards.css');
  test('model cards never need more than the page width', () => {
    expect(css).toMatch(/\.model-cards \{[^}]*minmax\(min\(100%, 374px\), 1fr\)/);
    expect(css).toMatch(/\.mc-grid \{[^}]*minmax\(min\(100%, 340px\), 1fr\)/);
  });
  test('notices break long names and commands wrap at spaces first', () => {
    expect(css).toMatch(/\.mc-mode-text, #svcConfigNotice \{ min-width: 0; overflow-wrap: anywhere; \}/);
    const cmd = css.match(/\.mc-cmd \{[^}]*\}/)[0];
    expect(cmd).toContain('white-space: pre-wrap; word-break: normal; overflow-wrap: anywhere;');
    expect(cmd).not.toContain('break-all');
    expect(cmd).not.toContain('overflow-x');
  });
  test('the full model name shows only where the badge can be cut', () => {
    expect(css).toMatch(/#vllmModelFull \{ display: none;/);
    expect(css).toMatch(/@media \(max-width: 900px\) \{ #vllmModelFull \{ display: block; \} \}/);
  });
  test('section headers keep the arrow and the drag handle on their first row', () => {
    const phone = css.slice(css.indexOf('/* Phone width'));
    expect(phone).toMatch(/\.llm-section-title \{ position: relative; flex-wrap: wrap;[^}]*padding-right/);
    expect(phone).toMatch(/\.llm-section-title > \.llm-drag \{ position: absolute;/);
  });
  test('the badge shrinks with an ellipsis', () => {
    expect(css).toMatch(/\.status__txt \{[^}]*text-overflow: ellipsis/);
  });
});
