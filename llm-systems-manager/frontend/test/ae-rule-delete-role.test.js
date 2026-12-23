// Alarm Rules page: "Delete rule" shows for admins and on a standalone engine, not for operators (#1529).
import { describe, it, expect, vi } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const RULES = path.resolve(here, '../../../llm-systems-alarm-engine/frontend/js/rules.js');

function load(fetch) {
  const ctx = { fetch, AppState: { rules: [] } };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(RULES, 'utf8') + '\n;globalThis.__R = RuleManager;', ctx);
  ctx.__R.render = vi.fn();
  return ctx.__R;
}
const me = (body, ok = true) => vi.fn(async () => ({ ok, json: async () => body }));

describe('RuleManager.loadRole', () => {
  it('hides delete for an operator and redraws the list', async () => {
    const R = load(me({ role: 'operator' }));
    await R.loadRole();
    expect(R._canDelete).toBe(false);
    expect(R.render).toHaveBeenCalledTimes(1);
  });

  it('keeps delete for an admin', async () => {
    const R = load(me({ role: 'admin' }));
    await R.loadRole();
    expect(R._canDelete).toBe(true);
  });

  it('keeps delete when there is no manager to ask', async () => {
    for (const f of [me({}, false), vi.fn(async () => { throw new Error('down'); })]) {
      const R = load(f);
      await R.loadRole();
      expect(R._canDelete).toBe(true);
    }
  });
});
