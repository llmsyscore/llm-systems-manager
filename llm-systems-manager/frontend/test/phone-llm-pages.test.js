// #1565: at phone width the download fields stay inside their panel and list rows stack their columns.
import { describe, it, expect } from "vitest";
import { createRequire } from "node:module";
import { srcFile } from "./helpers/harness.js";

const MC = createRequire(import.meta.url)("../js/lib/modelcards.js");

describe("LLM pages at phone width (#1565)", () => {
  it("every fixed-width field in a download row is capped at the panel's width", () => {
    const fields = srcFile("index.html").match(/<div class="form-field" style="[^"]*width:\d+px[^"]*"/g) || [];
    expect(fields.length).toBe(3);
    for (const f of fields) expect(f).toContain("max-width:100%");
  });
  it("the models list stacks each row's cells under the name, with the actions beside it", () => {
    const css = srcFile("css/modelcards.css");
    const start = css.indexOf("@media (max-width: 640px) {\n  .mc-list");
    expect(start).toBeGreaterThan(css.indexOf(".mc-list { min-width: 1060px"));
    const rules = Object.fromEntries([...css.slice(start, css.indexOf("\n}", start)).matchAll(/^ {2}(\S[^{]*?) \{ ([^}]*) \}$/gm)].map(m => [m[1], m[2]]));
    expect(rules[".mc-list"]).toContain("min-width: 0");
    expect(rules[".mc-list"]).toContain("display: block");
    expect(rules[".mc-row"]).toContain("minmax(0, 1fr)");
    expect(rules[".mc-row-hdr"]).toContain("display: none");
    expect(rules[".mc-row > .mc-rowact"]).toContain("grid-row: 1");
    expect(rules[".mc-row > :is(.mc-rowcfg, .mc-rowmet, .mc-rowlive, .mc-rowprof)"]).toContain("grid-column: 2 / -1");
    expect(rules[".mc-rowmet::before"]).toContain(`content: "${MC.BENCH_LABELS.offline}"`);
    expect(rules[".mc-rowlive::before"]).toContain(`content: "${MC.BENCH_LABELS.live}"`);
    expect(Object.entries(rules).find(([sel]) => sel.includes(":has(> .mc-bnone)"))[1]).toContain("display: none");
  });
});
