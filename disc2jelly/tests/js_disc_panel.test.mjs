// DOM-less logic tests for the disc panel helpers in app.js.
import { readFileSync } from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const code = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const nodes = { "season-input": { value: "" } };
const sandbox = {
  document: { addEventListener() {}, getElementById: (id) => nodes[id] || null },
  console,
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

// Rounding minutes after splitting off the hours produced "1 h 60 min".
assert.equal(sandbox.fmtDuration(2 * 3600 - 10), "2 h 0 min");
assert.equal(sandbox.fmtDuration(3600 - 10), "1 h 0 min");
assert.equal(sandbox.fmtDuration(5400), "1 h 30 min");
assert.equal(sandbox.fmtDuration(undefined), "0 min");

// Season 0 (specials) must not turn into season 1 and overwrite S01E01.
for (const [typed, season] of [["0", 0], ["3", 3], ["", 1]]) {
  nodes["season-input"].value = typed;
  assert.equal(sandbox.currentSeason(), season);
}
console.log("ok - disc panel");
