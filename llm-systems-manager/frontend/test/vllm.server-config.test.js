// #1421: the Server config dialog: read-only reason, values without a flag, hidden keys, refused saves.
import { describe, test, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import { srcFile, runHarness, fnSrc, blockSrc, flush } from './helpers/harness.js';

const DIALOG = new JSDOM(srcFile('index.html')).window.document.getElementById('svcConfigOverlay').outerHTML;
const SRC = blockSrc(srcFile('js/llmcontrol.js'), '// ─── region 1', '// ─── region 2', { includeEnd: false });
const MASK = '********';
const ARGS = [{ flag: '--port', value: '8001', bool: false }, { flag: '--served-model-name', value: 'a', bool: false },
  { flag: 'b', value: null, bool: true, positional: true }, { flag: 'c', value: null, bool: true, positional: true },
  { flag: '--api-key', value: MASK, bool: false }, { flag: '--trust-remote-code', value: null, bool: true }];
const OK = { ok: true, binary: '/v/bin/vllm serve org/m', args: ARGS, editable: true, reason: '' };

async function open(got, provider = 'vllm') {
  const w = runHarness({
    sources: [`
      window.__get = ${JSON.stringify(got)}; window.__save = { status: 200, body: { ok: true } }; window.__posts = []; window.__toasts = [];
      window._toastErr = m => window.__toasts.push(m);
      window.fetch = (u, o) => {
        const a = o ? window.__save : { status: 200, body: window.__get };
        if (o) window.__posts.push(JSON.parse(o.body));
        const text = JSON.stringify(a.body);
        return Promise.resolve({ ok: a.status < 400, status: a.status, headers: { get: () => 'application/json' }, text: () => Promise.resolve(text) });
      };`, fnSrc(srcFile('js/foundation.js'), '_esc'), SRC],
    bodyHtml: DIALOG, bootstrap: `openServerConfig(${JSON.stringify(provider)});`,
  });
  await flush(); await flush();
  return w;
}
const $ = (w, id) => w.document.getElementById(id);
const rows = (w) => [...w.document.querySelectorAll('#svcArgList .svcarg-row')];
const row = (w, text) => rows(w).find(r => r.querySelector('.svcarg-flag').textContent === text);
const del = (r) => r.querySelector('.svcarg-del').click();
const type = (w, input, v) => { input.value = v; input.dispatchEvent(new w.Event('input')); };
const notice = (w) => ($(w, 'svcConfigNotice').style.display === 'none' ? '' : $(w, 'svcConfigNotice').textContent);
const locked = (w) => w.document.querySelector('.svcconfig-panel').classList.contains('svc-readonly');

describe('read-only', () => {
  test('shows the reason and offers no way to change or save', async () => {
    const w = await open({ ...OK, editable: false, reason: 'The service runs as root. Edit the service file by hand.' });
    expect(notice(w)).toBe('The service runs as root. Edit the service file by hand.');
    expect(locked(w)).toBe(true);
    expect(rows(w)).toHaveLength(6);
    expect(w.document.querySelectorAll('.svcarg-del')).toHaveLength(0);
    expect([...w.document.querySelectorAll('#svcArgList input')].every(i => i.readOnly)).toBe(true);
    await w.saveSvcConfig(false);
    expect(w.__posts).toEqual([]);
  });
  test('the parts that change something carry the class the read-only style hides', () => {
    const d = new JSDOM(DIALOG).window.document;
    for (const el of [...d.querySelectorAll('[onclick^="saveSvcConfig"]'), d.querySelector('.svcarg-add-row'), d.querySelector('[data-operator-note]')])
      expect(el.classList.contains('svc-edit')).toBe(true);
    expect(srcFile('css/base.css')).toMatch(/\.svc-readonly \.svc-edit \{ display: none !important; \}/);
  });
  test('a blank reason still says something', async () => {
    const w = await open({ ...OK, editable: false, reason: '' });
    expect(notice(w)).toBe('This start command cannot be changed from the dashboard.');
  });
  test('stays locked when the command cannot be read, and opens again for the next server', async () => {
    const w = await open({ ok: false, error: "The agent can't read the service file." });
    expect($(w, 'svcConfigStatus').textContent).toContain("The agent can't read the service file.");
    expect($(w, 'svcConfigStatus').style.color).toBe('var(--bad-text)');
    expect($(w, 'svcConfigBinary').textContent).toBe('');
    expect(locked(w)).toBe(true);
    w.__get = OK;
    await w.openServerConfig('vllm');
    expect(locked(w)).toBe(false);
    expect($(w, 'svcConfigStatus').style.color).toBe('');
    expect(notice(w)).toBe('');
    w.__get = { ok: true, binary: '/b', args: [] };
    await w.openServerConfig('llama');
    expect(locked(w)).toBe(false);
  });
});

describe('values without a flag', () => {
  test('are labelled, editable and sent back in place', async () => {
    const w = await open(OK);
    const plain = rows(w).filter(r => r.querySelector('.svcarg-flag').textContent === 'Value, no flag');
    expect(plain.map(r => r.querySelector('input').value)).toEqual(['b', 'c']);
    expect(plain[0].textContent).toContain('--served-model-name');
    type(w, plain[0].querySelector('input'), 'b2');
    await w.saveSvcConfig(false);
    expect(w.__posts[0].args.map(a => a.flag)).toEqual(['--port', '--served-model-name', 'b2', 'c', '--api-key', '--trust-remote-code']);
  });
  test.each(['', ' ', '--port'])('cannot become blank or a flag (%j)', async (v) => {
    const w = await open(OK);
    type(w, rows(w)[2].querySelector('input'), v);
    await w.saveSvcConfig(false);
    expect(w.__posts).toEqual([]);
    expect($(w, 'svcConfigStatus').textContent).toContain('A value without a flag');
  });
  test('a new row must be a flag', async () => {
    const w = await open(OK);
    $(w, 'svcAddFlag').value = 'org/other';
    w.svcAddArg();
    expect(rows(w)).toHaveLength(6);
    $(w, 'svcAddFlag').value = '--seed';
    $(w, 'svcAddVal').value = '1';
    w.svcAddArg();
    expect(row(w, '--seed').querySelector('input').value).toBe('1');
  });
  test('removing the flag above them warns until they are gone', async () => {
    const w = await open(OK);
    expect(notice(w)).toBe('');
    del(row(w, '--served-model-name'));
    expect(notice(w)).toContain('You removed --served-model-name');
    expect(notice(w)).toContain('(b, c)');
    expect(notice(w)).toContain('--port');
    del(rows(w)[1]);
    expect(notice(w)).toContain('(c)');
    del(rows(w)[1]);
    expect(notice(w)).toBe('');
  });
  test('removing another flag does not warn', async () => {
    const w = await open(OK);
    del(row(w, '--trust-remote-code'));
    del(row(w, '--port'));
    expect(notice(w)).toBe('');
  });
  test('the warning never shows a hidden value or sends its own marks', async () => {
    const w = await open({ ...OK, args: [ARGS[0], ARGS[4], { flag: MASK, value: null, bool: true, positional: true }] });
    del(row(w, '--api-key'));
    expect(notice(w)).toContain('hidden value');
    expect(notice(w)).not.toContain(MASK);
    await w.saveSvcConfig(false);
    expect(w.__posts[0].args).toEqual([ARGS[0], { flag: MASK, value: null, bool: true, positional: true }]);
  });
});

describe('hidden API key', () => {
  const FORMS = [['separate', { flag: '--api-key', value: MASK, bool: false }, a => a.value, 'new'],
    ['joined', { flag: '--api-key=' + MASK, value: null, bool: true }, a => a.flag, '--api-key=new'],
    ['second value', { flag: MASK, value: null, bool: true, positional: true }, a => a.flag, 'new']];
  test.each(FORMS)('%s: shown as hidden, unchanged unless typed', async (_n, arg, get, typed) => {
    const w = await open({ ...OK, args: [ARGS[0], arg] });
    const r = rows(w)[1], input = r.querySelector('input');
    expect(input.type).toBe('password');
    expect(input.value).toBe('');
    expect(r.textContent).not.toContain(MASK);
    expect(r.textContent).toContain('Hidden');
    await w.saveSvcConfig(false);
    expect(w.__posts[0].args[1]).toEqual(arg);
    type(w, rows(w)[1].querySelector('input'), 'new');
    await w.saveSvcConfig(false);
    expect(get(w.__posts[1].args[1])).toBe(typed);
    // Saved keys go back to hidden, and clearing the box keeps the stored one.
    await w.saveSvcConfig(false);
    expect(w.__posts[2].args[1]).toEqual(arg);
    type(w, rows(w)[1].querySelector('input'), 'x');
    type(w, rows(w)[1].querySelector('input'), '');
    await w.saveSvcConfig(false);
    expect(w.__posts[3].args[1]).toEqual(arg);
  });
});

describe('a refused save', () => {
  test('shows the agent text', async () => {
    const w = await open(OK);
    w.__save = { status: 200, body: { ok: false, error: 'The new start command would no longer run vLLM.' } };
    await w.saveSvcConfig(true);
    expect($(w, 'svcConfigStatus').textContent).toBe('Error: The new start command would no longer run vLLM.');
    expect(w.__toasts).toEqual(['The new start command would no longer run vLLM.']);
    w.__save = { status: 403, body: { ok: false, error: 'admin role required' } };
    await w.saveSvcConfig(false);
    expect($(w, 'svcConfigStatus').textContent).toBe('Error: admin role required');
  });
});

describe('llama-server', () => {
  test('opens and saves as before', async () => {
    const args = [{ flag: '--port', value: '8080', bool: false }, { flag: '--metrics', value: null, bool: true }];
    const w = await open({ ok: true, binary: '/b', args }, 'llama');
    expect(locked(w)).toBe(false);
    expect(notice(w)).toBe('');
    await w.saveSvcConfig(false);
    expect(w.__posts).toEqual([{ binary: '/b', args, restart: false }]);
  });
});

describe('hidden values', () => {
  test.each([['--hf-token', 'Hidden value'], ['--ssl-key-file', 'Hidden value'], ['--api-key', 'Hidden API key']])('%s reads as "%s"', async (flag, text) => {
    for (const arg of [{ flag, value: MASK, bool: false }, { flag: `${flag}=${MASK}`, value: null, bool: true }]) {
      const w = await open({ ...OK, args: [arg] });
      expect(rows(w)[0].querySelector('.svcarg-desc').textContent).toBe(text + '. Leave blank to keep it.');
    }
    const w = await open({ ...OK, args: [{ flag, value: 'a', bool: false }, { flag: MASK, value: null, bool: true, positional: true }] });
    expect(rows(w)[1].querySelector('.svcarg-desc').textContent).toContain(text + '.');
  });
});

describe('a slow reply', () => {
  const LLAMA = { ok: true, binary: '/llama', args: [{ flag: '--metrics', value: null, bool: true }] };
  // Replies in the order the test picks: w.__reply(index, body).
  async function openSlow() {
    const w = await open(OK);
    w.eval(`window.__waiting = []; window.fetch = (u, o) => new Promise(r => window.__waiting.push(body => r({ ok: true, status: 200,
      headers: { get: () => 'application/json' }, text: () => Promise.resolve(JSON.stringify(body)) })));`);
    return w;
  }
  test('cannot fill or unlock the dialog of another server', async () => {
    const w = await openSlow();
    w.openServerConfig('vllm'); w.openServerConfig('llama');
    w.__waiting[0](OK);
    await flush(); await flush();
    expect(locked(w)).toBe(true);
    expect(rows(w)).toHaveLength(0);
    w.__waiting[1](LLAMA);
    await flush(); await flush();
    expect($(w, 'svcConfigBinary').textContent).toBe('/llama');
    expect(locked(w)).toBe(false);
  });
  test('and neither can a late error or a late save', async () => {
    const w = await openSlow();
    w.openServerConfig('vllm'); w.openServerConfig('llama');
    w.__waiting[1](LLAMA); await flush(); await flush();
    w.__waiting[0]({ ok: false, error: 'late' }); await flush(); await flush();
    expect($(w, 'svcConfigStatus').textContent).toBe('');
    w.saveSvcConfig(false);
    w.openServerConfig('vllm');
    w.__waiting[2]({ ok: true }); await flush(); await flush();
    expect($(w, 'svcConfigStatus').textContent).toBe('Loading…');
  });
});

describe('dialog layout', () => {
  const css = srcFile('css/modelcards.css');
  test('narrow screens put the value under its flag and keep the buttons together', () => {
    const narrow = css.slice(css.indexOf('/* server config dialog on narrow screens */'));
    expect(narrow).toMatch(/@media \(max-width: 640px\)/);
    expect(narrow).toMatch(/\.svcarg-row \{ grid-template-columns: minmax\(0, 1fr\) 30px/);
    expect(narrow).toMatch(/\.svcarg-row > :nth-child\(2\) \{ grid-row: 2; grid-column: 1 \/ -1/);
    expect(narrow).toMatch(/\.svcconfig-actions \.ef-vsep, \.svcconfig-actions \.mc-gap \{ display: none/);
  });
  test('read-only values look read-only', () => {
    expect(css).toMatch(/\.svcarg-val:read-only[^{]*\{[^}]*background: transparent/);
  });
});
