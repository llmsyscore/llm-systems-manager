// #1564, #1572: text colours reach WCAG 4.5:1 in the Light and Dark themes, on the page, on cards and on tinted badges.
import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { srcFile } from "./helpers/harness.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const FRONT = path.resolve(here, "..");
const AE = path.resolve(here, "../../../llm-systems-alarm-engine/frontend");
const list = (dir, ext) => readdirSync(dir, { recursive: true }).map(String)
  .filter(f => f.endsWith(ext) && !f.includes("node_modules") && !f.includes("vendor"));
const strip = css => css.replace(/\/\*[\s\S]*?\*\//g, "");

// Token map of one theme: bare :root blocks, then that theme's override block.
function themeTokens(theme, ...sheets) {
  const root = {}, over = {};
  for (const sheet of sheets) {
    for (const m of strip(sheet).matchAll(/:root(?:,\s*:root\[data-theme="dark"\])?(\[data-theme="(\w+)"\])?\s*\{([^}]*)\}/g)) {
      if (m[2] && m[2] !== theme) continue;
      for (const d of m[3].split(";")) {
        const t = d.match(/^\s*(--[\w-]+)\s*:\s*(.+?)\s*$/s);
        if (t) (m[2] ? over : root)[t[1]] = t[2];
      }
    }
  }
  return { ...root, ...over };
}

function splitTop(s) {
  const out = []; let d = 0, cur = "";
  for (const ch of s) {
    if (ch === "(") d++; if (ch === ")") d--;
    if (ch === "," && d === 0) { out.push(cur); cur = ""; } else cur += ch;
  }
  return [...out, cur].map(x => x.trim());
}
// Colour of a CSS value painted over `under`; null for a value this test does not read.
function paint(value, t, under, depth = 0) {
  const v = value.trim();
  if (depth > 10) return null;
  if (v === "transparent" || v === "none") return under;
  let m = v.match(/^var\((--[\w-]+)(?:,.*)?\)$/);
  if (m) return t[m[1]] ? paint(t[m[1]], t, under, depth + 1) : null;
  m = v.match(/^color-mix\(in srgb,\s*(.+)\)$/s);
  if (m) {
    const [a, b] = splitTop(m[1]), pm = a.match(/^(.+?)\s+([\d.]+)%$/);
    if (!pm) return null;
    const p = Number(pm[2]) / 100, ca = paint(pm[1], t, under, depth + 1), cb = paint(b, t, under, depth + 1);
    return ca && cb && ca.map((x, i) => x * p + cb[i] * (1 - p));
  }
  m = v.match(/^rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)$/);
  if (m) return [1, 2, 3].map((k, i) => Number(m[k]) * Number(m[4]) + under[i] * (1 - Number(m[4])));
  m = v.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
  if (!m) return null;
  const h = m[1].length === 3 ? [...m[1]].map(c => c + c).join("") : m[1];
  return [0, 2, 4].map(i => parseInt(h.slice(i, i + 2), 16));
}
const lum = c => { const f = x => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
const ratio = (a, b) => { const la = lum(a), lb = lum(b); return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05); };

// Every colour a background shows: the stops of a gradient, or the one colour.
function stops(value) {
  const g = value.trim().match(/^linear-gradient\((.+)\)$/s);
  return g ? splitTop(g[1]).filter(x => !/^(to |-?[\d.]+deg)/.test(x)).map(x => x.replace(/\s+[\d.]+%$/, "")) : [value];
}

// Rules that set both a text colour and a background, with the lowest contrast over the page and a card.
function lowRules(css, t) {
  const low = [];
  for (const m of strip(css).matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const sel = m[1].trim().replace(/\s+/g, " ");
    if (sel.includes(":disabled")) continue;
    const fg = m[2].match(/(?:^|[;\s])color:\s*([^;]+)/), bg = m[2].match(/(?:^|[;\s])background(?:-color)?:\s*([^;]+)/);
    if (!fg || !bg) continue;
    for (const under of ["--bg", "--bg-card"]) {
      const base = paint(`var(${under})`, t, null);
      for (const stop of stops(bg[1].replace("!important", ""))) {
        const back = paint(stop, t, base), text = back && paint(fg[1].replace("!important", ""), t, back);
        if (text && ratio(text, back) < 4.5) low.push(`${sel} on ${under}: ${ratio(text, back).toFixed(2)}`);
      }
    }
  }
  return low;
}

describe.each(["light", "dark"])("%s theme text contrast (#1564, #1572)", theme => {
  const MANAGER = themeTokens(theme, srcFile("kit/kit.css"), srcFile("css/base.css"));
  const ALARM = themeTokens(theme, readFileSync(path.join(AE, "css/main.css"), "utf8"));
  const TEXT = {
    manager: [MANAGER, ["--fg", "--fg-muted", "--fg-dim", "--fg-faint", "--muted", "--accent", "--accent-2", "--good-text", "--warn-text", "--bad-text"]],
    "alarm engine": [ALARM, ["--fg", "--fg-muted", "--fg-dim", "--fg-faint", "--accent", "--accent-2", "--ok-text", "--warn-text", "--crit-text", "--note-text"]],
  };
  for (const [name, [t, tokens]] of Object.entries(TEXT)) {
    it(`${name} ${theme} text tokens reach 4.5:1 on the page and on cards`, () => {
      const unders = theme === "dark" ? ["--bg", "--bg-card", "--bg-elev"] : ["--bg", "--bg-card"];
      for (const tok of tokens) for (const under of unders) {
        const back = paint(`var(${under})`, t, null);
        expect(ratio(paint(`var(${tok})`, t, back), back), `${tok} on ${under}`).toBeGreaterThanOrEqual(4.5);
      }
    });
  }
  for (const f of list(path.join(FRONT, "css"), ".css")) {
    it(`css/${f} ${theme} rules with a background reach 4.5:1`, () => {
      expect(lowRules(readFileSync(path.join(FRONT, "css", f), "utf8"), MANAGER)).toEqual([]);
    });
  }
  for (const f of list(path.join(AE, "css"), ".css")) {
    it(`alarm engine css/${f} ${theme} rules with a background reach 4.5:1`, () => {
      expect(lowRules(readFileSync(path.join(AE, "css", f), "utf8"), ALARM)).toEqual([]);
    });
  }
  it(`${theme} status text reaches 4.5:1 on a 16% tint of its own colour`, () => {
    for (const [text, tint] of [["--good-text", "--ok"], ["--warn-text", "--warn"], ["--bad-text", "--crit"], ["--accent", "--accent"], ["--muted", "--muted"]]) {
      for (const under of ["--bg", "--bg-card"]) {
        const back = paint(`color-mix(in srgb, var(${tint}) 16%, transparent)`, MANAGER, paint(`var(${under})`, MANAGER, null));
        expect(ratio(paint(`var(${text})`, MANAGER, back), back), `${text} on ${tint} over ${under}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });
});

describe("text colour usage (#1564)", () => {
  it("dialog buttons on the accent colour use its text colour, not white", () => {
    const hits = list(path.join(FRONT, "js"), ".js").flatMap(f => readFileSync(path.join(FRONT, "js", f), "utf8").split("\n")
      .flatMap((line, i) => /background: ?(?:var\(--accent\)|\$\{\w+Bg\}); ?color: ?#fff/.test(line) ? [`${f}:${i + 1}`] : []));
    expect(hits).toEqual([]);
  });

  it("placeholder text uses the helper-text colour at full opacity", () => {
    for (const css of [srcFile("css/base.css"), readFileSync(path.join(AE, "css/main.css"), "utf8")]) {
      expect(strip(css)).toMatch(/^[ \t]*::placeholder \{ color: var\(--fg-dim\); opacity: 1; \}/m);
    }
  });

  const STATUS = /var\(--(ok|warn|crit|note|good|bad)\)/;
  for (const [name, dir] of [["dashboard", FRONT], ["alarm engine", AE]]) {
    it(`${name} CSS text uses the *-text tokens, not the dot and chart colours`, () => {
      const hits = [];
      for (const f of list(path.join(dir, "css"), ".css")) {
        const css = strip(readFileSync(path.join(dir, "css", f), "utf8"));
        const aliases = [...css.matchAll(/(--[\w-]+):\s*var\(--(?:ok|warn|crit|note)\)/g)].map(m => m[1]).filter(a => !a.endsWith("-text") && !a.startsWith("--crit-"));
        for (const m of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
          for (const d of m[2].split(";")) {
            const [prop, ...rest] = d.split(":"), value = rest.join(":");
            const text = prop.trim() === "color" || (prop.trim() === "fill" && /(\.sb|\.nm| text)\b[^,]*$/.test(m[1].trim()));
            if (text && (STATUS.test(value) || aliases.some(a => value.includes(`var(${a}`)))) hits.push(`${f}: ${m[1].trim()} {${d.trim()}}`);
          }
        }
      }
      expect(hits).toEqual([]);
    });
    it(`${name} scripts and pages use the dot and chart colours for fills and borders only`, () => {
      const files = [...list(path.join(dir, "js"), ".js").map(f => `js/${f}`), ...readdirSync(dir).filter(f => f.endsWith(".html"))];
      // Variables that hold a bar fill and a toast's border colour.
      const FILL_VARS = { "js/openclaw.js": /const barColor = /, "js/admin.js": /const accent = kind === / };
      const hits = files.flatMap(f => readFileSync(path.join(dir, f), "utf8").split("\n").flatMap((line, i) => {
        if (FILL_VARS[f]?.test(line)) return [];
        const uses = [...line.matchAll(new RegExp(STATUS, "g"))];
        return uses.some(m => !/(?:background|border)[-\w]*:[^;]*$/.test(line.slice(0, m.index))) ? [`${f}:${i + 1}`] : [];
      }));
      expect(hits).toEqual([]);
    });
  }
});
