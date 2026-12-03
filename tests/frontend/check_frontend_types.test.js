// Logic of scripts/check_frontend_types.mjs. The compiler itself (npx, network) is not run here.
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";

import {
  BASELINE_PATH,
  FRONTEND_DIR,
  KEPT,
  TSC_VERSION,
  compareBaseline,
  emitBaseline,
  findings,
  isKept,
  nameAt,
  parseDiagnostics,
  stripVersionQueries,
} from "../../scripts/check_frontend_types.mjs";

const diag = (file, line, col, code, message = "msg") => ({ file, line, col, code, message });

test("stripVersionQueries removes the query from import specifiers only and keeps every line", () => {
  const source = [
    "// Query suffix must match `pge-panel.js?v=` in const.py",
    "import {",
    "  a,",
    '} from "./data.js?v=0.12.22";',
    'import { b } from "./charts.js?v=1.2.3-rc.1";',
    'export { c } from "./theme.js?v=0.12.22";',
    'const url = "./x.js?v=9";',
    "",
  ].join("\n");
  const stripped = stripVersionQueries(source);
  assert.equal(stripped.split("\n").length, source.split("\n").length);
  assert.match(stripped, /\} from "\.\/data\.js";/);
  assert.match(stripped, /import \{ b \} from "\.\/charts\.js";/);
  assert.match(stripped, /export \{ c \} from "\.\/theme\.js";/);
  assert.match(stripped, /pge-panel\.js\?v=/);
  assert.match(stripped, /"\.\/x\.js\?v=9"/);
});

test("parseDiagnostics reads file, position, code and message and skips continuation lines", () => {
  const output = [
    "../../tmp/x/src/pge-panel.js(4078,61): error TS2339: Property '_resumeChartDialog' does not exist on type 'PgeEnergyPanel'.",
    "  Type 'HTMLElement' is not assignable to type 'null | undefined'.",
    "",
    "src/data.js(1,2): error TS2307: Cannot find module './nope.js' or its corresponding type declarations.",
  ].join("\n");
  assert.deepEqual(parseDiagnostics(output), [
    {
      file: "pge-panel.js",
      line: 4078,
      col: 61,
      code: "TS2339",
      message: "Property '_resumeChartDialog' does not exist on type 'PgeEnergyPanel'.",
    },
    {
      file: "data.js",
      line: 1,
      col: 2,
      code: "TS2307",
      message: "Cannot find module './nope.js' or its corresponding type declarations.",
    },
  ]);
  assert.throws(() => parseDiagnostics("error TS5083: Cannot read file tsconfig.json."), /unrecognised/);
});

const SOURCE = [
  'import { a, unusedName } from "./data.js";', // line 1
  "class Panel {", // 2
  "  run() { this._missing(); this.dialog.close(); return el.other + a; }", // 3
  "  run() {}", // 4
  "}", // 5
  "const unusedLocal = 1;", // 6
  'import {', // 7
  "  alsoUnused,", // 8
  '} from "./theme.js";', // 9
].join("\n");
const sources = { "pge-panel.js": SOURCE };
// 1-based column of `needle` on a 1-based line of SOURCE.
const col = (line, needle) => SOURCE.split("\n")[line - 1].indexOf(needle) + 1;

test("TS2339 is kept only for this.x, TS6133 only for an import", () => {
  const thisMember = diag("pge-panel.js", 3, col(3, "_missing"), "TS2339", "Property '_missing' does not exist on type 'Panel'.");
  const nestedMember = diag("pge-panel.js", 3, col(3, "close"), "TS2339", "Property 'close' does not exist on type 'HTMLElement'.");
  const otherReceiver = diag("pge-panel.js", 3, col(3, "other"), "TS2339", "Property 'other' does not exist on type 'object'.");
  const unusedImport = diag("pge-panel.js", 1, col(1, "unusedName"), "TS6133", "'unusedName' is declared but its value is never read.");
  const unusedInBlock = diag("pge-panel.js", 8, 3, "TS6133", "'alsoUnused' is declared but its value is never read.");
  const unusedLocal = diag("pge-panel.js", 6, 7, "TS6133", "'unusedLocal' is declared but its value is never read.");
  assert.equal(isKept(thisMember, sources), true);
  assert.equal(isKept(nestedMember, sources), false);
  assert.equal(isKept(otherReceiver, sources), false);
  assert.equal(isKept(unusedImport, sources), true);
  assert.equal(isKept(unusedInBlock, sources), true);
  assert.equal(isKept(unusedLocal, sources), false);
});

test("codes outside KEPT are dropped and the kept classes are the ones the issue names", () => {
  assert.equal(isKept(diag("pge-panel.js", 1, 1, "TS2353"), sources), false);
  assert.equal(isKept(diag("pge-panel.js", 1, 1, "TS7006"), sources), false);
  for (const code of ["TS2304", "TS2305", "TS2393", "TS2300", "TS2554", "TS2307"]) assert.ok(code in KEPT, code);
  assert.match(TSC_VERSION, /^\d+\.\d+\.\d+$/);
});

test("nameAt reads the identifier at the position, then a string, then the message", () => {
  assert.equal(nameAt(SOURCE, diag("pge-panel.js", 3, col(3, "_missing"), "TS2339")), "_missing");
  assert.equal(nameAt(SOURCE, diag("pge-panel.js", 1, col(1, '"./data.js"'), "TS2307")), "./data.js");
  assert.equal(nameAt(SOURCE, diag("pge-panel.js", 3, col(3, "+ a"), "TS2554", "Expected 0-1 arguments, but got 2.")), "Expected 0-1 arguments, but got 2.");
});

test("findings keys a finding by file, code and name, so a moved line gives the same key", () => {
  const before = findings([diag("pge-panel.js", 3, col(3, "_missing"), "TS2339")], sources);
  const shifted = { "pge-panel.js": "\n\n" + SOURCE };
  const after = findings([diag("pge-panel.js", 5, col(3, "_missing"), "TS2339")], shifted);
  assert.equal(before[0].name, "_missing");
  assert.deepEqual(
    [before[0].file, before[0].code, before[0].name],
    [after[0].file, after[0].code, after[0].name],
  );
});

const entry = (name, count) => ({ file: "pge-panel.js", code: "TS2339", name, ...(count ? { count } : {}), note: "n" });
const found = (name, line = 1) => ({ file: "pge-panel.js", code: "TS2339", name, line, col: 1, message: "m" });

test("compareBaseline passes on an exact match whatever the line numbers", () => {
  assert.deepEqual(compareBaseline([found("_a", 10), found("_a", 99), found("_b")], [entry("_a", 2), entry("_b")]), []);
});

test("compareBaseline reports a new finding, a grown count, a vanished entry and a shrunk count", () => {
  const problems = compareBaseline(
    [found("_new"), found("_grown"), found("_grown"), found("_shrunk")],
    [entry("_grown"), entry("_gone"), entry("_shrunk", 2)],
  );
  assert.equal(problems.length, 4);
  assert.ok(problems.some((p) => p.startsWith("new finding") && p.includes("pge-panel.js:1:1 TS2339")));
  assert.ok(problems.some((p) => p.includes("2 findings, the baseline allows 1")));
  assert.ok(problems.some((p) => p.includes("no longer occurs, delete it: pge-panel.js TS2339 _gone")));
  assert.ok(problems.some((p) => p.includes("shrank to 1, lower its count: pge-panel.js TS2339 _shrunk")));
});

test("compareBaseline rejects a duplicated baseline entry", () => {
  assert.ok(compareBaseline([found("_a")], [entry("_a"), entry("_a")]).some((p) => p.includes("twice")));
});

test("emitBaseline counts findings and keeps the notes of known entries", () => {
  const emitted = emitBaseline([found("_a", 1), found("_a", 2), found("_b")], [{ ...entry("_a"), note: "keep me" }]);
  assert.deepEqual(emitted.map(({ name, count, note }) => [name, count, note]), [
    ["_a", 2, "keep me"],
    ["_b", 1, "TODO: say what this is and link the issue"],
  ]);
});

test("the baseline file lists real files and kept codes, with a note and no placeholder", () => {
  const { findings: entries } = JSON.parse(readFileSync(BASELINE_PATH, "utf8"));
  for (const item of entries) {
    assert.ok(existsSync(join(FRONTEND_DIR, item.file)), item.file);
    assert.ok(item.code in KEPT, `${item.code} is not a kept code`);
    assert.ok(item.name, "name");
    assert.ok(item.note && !item.note.startsWith("TODO"), `${item.name} needs a note`);
    assert.ok((item.count ?? 1) >= 1);
  }
});
