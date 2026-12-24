import { describe, it, expect, vi, afterEach } from 'vitest';
import { readFileSync } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'js', 'foundation.js'), 'utf8');
const start = src.indexOf('(function () {\n  const _origFetch = window.fetch;');
const wrapper = src.slice(start, src.indexOf('  // EventSource carries no custom headers', start)) + '})();';

async function after401s(meStatus, count = 1) {
  vi.useFakeTimers();
  const calls = [];
  const refused = { status: 401, clone: () => ({ json: async () => ({ auth_required: true }) }) };
  const window = { fetch: async (u) => { calls.push(u); return u === '/api/me' ? { status: meStatus } : refused; } };
  const location = { pathname: '/', href: '/' };
  new Function('window', 'location', wrapper)(window, location);
  for (let i = 0; i < count; i++) await window.fetch('/api/agents');
  await vi.advanceTimersByTimeAsync(600);
  return { href: location.href, checks: calls.filter((u) => u === '/api/me').length };
}

const phone = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'js', 'companion.js'), 'utf8');
const phoneFetch = phone.slice(phone.indexOf('  let _recheck = null;'), phone.indexOf('  const jpost ='));

async function phoneAfter401(meStatus) {
  vi.useFakeTimers();
  const fetch = async (u) => ({ status: u === '/api/me' ? meStatus : 401, ok: false, json: async () => ({ auth_required: true }) });
  const location = { pathname: '/companion', href: '/companion' };
  const jfetch = new Function('fetch', 'location', phoneFetch + 'return jfetch;')(fetch, location);
  await expect(jfetch('/api/agents')).rejects.toThrow('auth');
  await vi.advanceTimersByTimeAsync(600);
  return location.href;
}

describe('a refused request on the phone page', () => {
  afterEach(() => vi.useRealTimers());

  it('goes to the sign-in page and back only when the session has really ended', async () => {
    expect(await phoneAfter401(401)).toBe('/login?next=%2Fcompanion');
    expect(await phoneAfter401(200)).toBe('/companion');
  });
});

describe('a refused request', () => {
  afterEach(() => vi.useRealTimers());

  it('goes to the sign-in page when the session has really ended', async () => {
    expect(start).toBeGreaterThan(0);
    expect((await after401s(401)).href).toBe('/login');
  });
  it('stays on the page when the cookie was renewed meanwhile', async () => {
    expect((await after401s(200)).href).toBe('/');
  });
  it('checks once for a burst of refusals', async () => {
    expect((await after401s(401, 5)).checks).toBe(1);
  });
});
