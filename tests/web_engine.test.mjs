// Web app engine against the shared test orders in tests/golden/cases.json.
// Run: node tests/web_engine.test.mjs
// The engine is read straight from web/index.html (between ENGINE:BEGIN and ENGINE:END),
// so the published page and the Python engine are checked against the same answers.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const html = readFileSync(join(root, "web/index.html"), "utf8");
const begin = html.indexOf("/* ENGINE:BEGIN"), end = html.indexOf("/* ENGINE:END */");
if (begin < 0 || end < 0) throw new Error("engine markers not found in web/index.html");
const engine = new Function(`${html.slice(begin, end)}; return {optimize, DEF, DEF_BOXES};`)();
const cases = JSON.parse(readFileSync(join(root, "tests/golden/cases.json"), "utf8"));

const close = (a, b, tol) => Math.abs(a - b) <= tol;
const toWeb = it => ({ name: it.name, l: it.l, w: it.w, h: it.h, weight: it.weight,
  qty: it.qty ?? 1, up: !!it.this_side_up, wrap: it.wrap ?? "none",
  shape: it.shape ?? "rigid", compress: it.compress ?? null });

let failed = 0;
const fail = (c, msg) => { failed++; console.error(`✗ ${c.name}: ${msg}`); };

for (const c of cases) {
  const s = { ...engine.DEF, ...c.settings };
  const R = engine.optimize(c.items.map(toWeb), engine.DEF_BOXES, s, c.current ?? "");
  const e = c.expected, rec = R.cands[0];
  const before = failed;
  if (!!rec !== !!e.rec) { fail(c, `recommendation ${rec ? rec.box.name : "none"} vs ${e.rec ? e.rec.box : "none"}`); continue; }
  if (rec) {
    if (rec.box.name !== e.rec.box) fail(c, `box ${rec.box.name} vs ${e.rec.box}`);
    if (!close(rec.m.cost.total, e.rec.cost, 0.006)) fail(c, `cost ${rec.m.cost.total} vs ${e.rec.cost}`);
    if (!close(rec.m.cost.wrap, e.rec.wrap, 0.006)) fail(c, `wrap ${rec.m.cost.wrap} vs ${e.rec.wrap}`);
    if (!close(rec.m.co2.total, e.rec.co2, 0.0006)) fail(c, `co2 ${rec.m.co2.total} vs ${e.rec.co2}`);
    if (!close(rec.m.fill_ratio, e.rec.fill, 0.0006)) fail(c, `fill ${rec.m.fill_ratio} vs ${e.rec.fill}`);
    if (!!rec.bundle !== e.rec.bundled) fail(c, "bundle mismatch");
    const got = rec.pl.map(p => [p.item, p.x, p.y, p.z, p.l, p.w, p.h]);
    if (got.length !== e.rec.placements.length) fail(c, `${got.length} placements vs ${e.rec.placements.length}`);
    else got.forEach((g, i) => {
      const x = e.rec.placements[i];
      if (g[0] !== x[0] || g.slice(1).some((v, j) => !close(v, x[j + 1], 0.011)))
        fail(c, `placement ${i}: ${JSON.stringify(g)} vs ${JSON.stringify(x)}`);
    });
  }
  const outer = rec && rec.outer ? rec.outer.name : null;
  if (outer !== e.outer) fail(c, `outer box ${outer} vs ${e.outer}`);
  if (!!R.doubleNote !== e.double_note) fail(c, `double-box note ${!!R.doubleNote} vs ${e.double_note}`);
  const alts = R.cands.slice(1, 5).map(x => x.box.name);
  if (JSON.stringify(alts) !== JSON.stringify(e.alts)) fail(c, `alternatives ${alts} vs ${e.alts}`);
  const cust = R.custom ? [R.custom.box.l, R.custom.box.w, R.custom.box.h] : null;
  if (!!cust !== !!e.custom || (cust && cust.some((v, i) => !close(v, e.custom[i], 0.051))))
    fail(c, `custom ${cust} vs ${e.custom}`);
  const multi = Array.isArray(R.multi) ? R.multi.map(m => m.box.name) : null;
  if (JSON.stringify(multi) !== JSON.stringify(e.multi)) fail(c, `multi ${multi} vs ${e.multi}`);
  if (e.current) {
    if (!R.current) fail(c, "current box missing");
    else {
      if (R.current.fits !== e.current.fits) fail(c, `current fits ${R.current.fits} vs ${e.current.fits}`);
      if (!close(R.current.m.cost.total, e.current.cost, 0.006)) fail(c, `current cost ${R.current.m.cost.total} vs ${e.current.cost}`);
    }
  }
  if (failed === before) process.stdout.write(".");
}
console.log(failed ? `\n${failed} mismatches with the Python engine` : `\nall ${cases.length} cases match the Python engine`);
process.exit(failed ? 1 : 0);
