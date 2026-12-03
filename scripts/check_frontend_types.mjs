// Static check of the panel's served JavaScript modules with a pinned TypeScript compiler (fork issue 49).
//
// The modules are plain JavaScript without type annotations, so most of what `tsc --checkJs` says is noise.
// This script runs the compiler over a copy of the modules and keeps only the finding classes that are bugs
// in plain JavaScript (see KEPT below). It compares them with scripts/frontend_types_baseline.json: a finding
// that is not in the baseline fails the check, and so does a baseline entry that no longer occurs.
//
// Usage:
//   node scripts/check_frontend_types.mjs           check (needs network the first time, for npx)
//   node scripts/check_frontend_types.mjs --emit    print the baseline for the current findings
//   node scripts/check_frontend_types.mjs --all     print every compiler diagnostic, unfiltered
//   --dir <path> and --baseline <path> check another copy of the modules or another baseline (for trying a change)
//
// No dependencies of its own: the compiler comes from `npx --yes -p typescript@<TSC_VERSION>` and nothing is
// added to the repository (no package.json dependency, no lockfile, no node_modules).

import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const TSC_VERSION = "7.0.2";
const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
export const FRONTEND_DIR = join(ROOT, "custom_components", "pge_energy", "frontend");
export const BASELINE_PATH = join(ROOT, "scripts", "frontend_types_baseline.json");

// Compiler options: plain JavaScript, no @types packages, DOM types from the compiler's own lib.dom. `strict`
// is off so values read from Home Assistant (`hass`, entity states, websocket replies) are not reported.
export const TSCONFIG = {
  compilerOptions: {
    allowJs: true,
    checkJs: true,
    noEmit: true,
    target: "ES2022",
    module: "ESNext",
    moduleResolution: "bundler",
    lib: ["ES2023", "DOM", "DOM.Iterable"],
    types: [],
    strict: false,
    noUnusedLocals: true,
    skipLibCheck: true,
  },
  include: ["src/*.js"],
};

// Diagnostic codes that are kept, and why. Everything else is dropped as noise from untyped code (TS2353,
// TS2739, TS2741, TS2538, TS2345 are shape mismatches between object literals the compiler inferred itself;
// TS2810 is `new Promise()` without a resolve type; TS6133 outside an import is an unused local variable).
export const KEPT = {
  TS2339: "member that does not exist, kept only for `this.x` (any other receiver is an inferred object shape)",
  TS2551: "same as TS2339, with a suggestion",
  TS2304: "unknown name",
  TS2552: "unknown name, with a suggestion",
  TS2305: "import of a name the module does not export",
  TS2724: "import of a name the module does not export, with a suggestion",
  TS2614: "import of a name the module does not export (default vs named)",
  TS2307: "import of a module that does not resolve",
  TS2393: "duplicate function or method implementation",
  TS2300: "duplicate identifier",
  TS2451: "redeclared block-scoped variable",
  TS1117: "duplicate property in an object literal",
  TS2554: "wrong number of arguments",
  TS2555: "wrong number of arguments (at least)",
  TS6133: "unused name, kept only for an import (dead import)",
  TS6192: "every name of an import is unused",
};

const DIAGNOSTIC = /^(?<file>[^\s(][^(]*)\((?<line>\d+),(?<col>\d+)\): error (?<code>TS\d+): (?<message>.*)$/;

/** `./data.js?v=0.12.22` -> `./data.js`. Only the specifier changes, so every line number stays the same. */
export function stripVersionQueries(source) {
  return source.replace(/(\bfrom\s+["']\.\/[\w.-]+\.js)\?v=[\w.-]+(["'])/g, "$1$2");
}

/** Parse `tsc --pretty false` output. Throws on a line that is neither a diagnostic nor a continuation. */
export function parseDiagnostics(output) {
  const diagnostics = [];
  for (const line of output.split(/\r?\n/)) {
    if (line.trim() === "" || /^\s/.test(line)) continue;
    const match = DIAGNOSTIC.exec(line);
    if (!match) throw new Error(`unrecognised compiler output: ${line}`);
    const { file, line: row, col, code, message } = match.groups;
    diagnostics.push({ file: basename(file), line: Number(row), col: Number(col), code, message });
  }
  return diagnostics;
}

function importRanges(source) {
  const ranges = [];
  const pattern = /^import\b[\s\S]*?\bfrom\s+["'][^"']+["'];?/gm;
  for (const match of source.matchAll(pattern)) ranges.push([match.index, match.index + match[0].length]);
  return ranges;
}

function offsetOf(source, line, col) {
  let offset = 0;
  for (let n = 1; n < line; n += 1) {
    const next = source.indexOf("\n", offset);
    if (next === -1) return -1;
    offset = next + 1;
  }
  return offset + col - 1;
}

/** The name a diagnostic is about: the identifier or string at its position, else the message text. */
export function nameAt(source, diagnostic) {
  const offset = offsetOf(source, diagnostic.line, diagnostic.col);
  const rest = offset >= 0 ? source.slice(offset) : "";
  const identifier = /^[A-Za-z_$][\w$]*/.exec(rest);
  if (identifier) return identifier[0];
  const string = /^["']([^"']*)["']/.exec(rest);
  if (string) return string[1];
  return diagnostic.message;
}

/** True for a diagnostic of a kept class. `sources` maps a file name to its text (version query stripped). */
export function isKept(diagnostic, sources) {
  if (!(diagnostic.code in KEPT)) return false;
  const source = sources[diagnostic.file];
  if (source === undefined) return true;
  const offset = offsetOf(source, diagnostic.line, diagnostic.col);
  if (diagnostic.code === "TS2339" || diagnostic.code === "TS2551") {
    return offset >= 0 && /\bthis\??\.$/.test(source.slice(Math.max(0, offset - 6), offset));
  }
  if (diagnostic.code === "TS6133" || diagnostic.code === "TS6192") {
    return importRanges(source).some(([start, end]) => offset >= start && offset < end);
  }
  return true;
}

/** Keep the findings that matter and key each one by file, code and name, never by line. */
export function findings(diagnostics, sources) {
  return diagnostics
    .filter((diagnostic) => isKept(diagnostic, sources))
    .map((diagnostic) => ({
      ...diagnostic,
      name: sources[diagnostic.file] === undefined ? diagnostic.message : nameAt(sources[diagnostic.file], diagnostic),
    }));
}

const keyOf = ({ file, code, name }) => JSON.stringify([file, code, name]);

/** Compare findings with baseline entries `{ file, code, name, count?, note }`. Returns one message per problem. */
export function compareBaseline(found, baseline) {
  const counts = new Map();
  const first = new Map();
  for (const finding of found) {
    const key = keyOf(finding);
    counts.set(key, (counts.get(key) ?? 0) + 1);
    if (!first.has(key)) first.set(key, []);
    first.get(key).push(`${finding.file}:${finding.line}:${finding.col} ${finding.code} ${finding.message}`);
  }
  const problems = [];
  const expected = new Map();
  for (const entry of baseline) {
    const key = keyOf(entry);
    if (expected.has(key)) problems.push(`baseline lists ${entry.file} ${entry.code} ${entry.name} twice`);
    expected.set(key, entry.count ?? 1);
  }
  for (const [key, count] of counts) {
    const allowed = expected.get(key) ?? 0;
    if (count > allowed) {
      const label = allowed === 0 ? "new finding" : `${count} findings, the baseline allows ${allowed}`;
      problems.push(`${label}:\n    ${first.get(key).join("\n    ")}`);
    }
  }
  for (const [key, allowed] of expected) {
    const [file, code, name] = JSON.parse(key);
    const count = counts.get(key) ?? 0;
    if (count === 0) problems.push(`baseline entry no longer occurs, delete it: ${file} ${code} ${name}`);
    else if (count < allowed) problems.push(`baseline entry shrank to ${count}, lower its count: ${file} ${code} ${name}`);
  }
  return problems;
}

/** Baseline entries for the findings, keeping the notes of entries that already exist. */
export function emitBaseline(found, previous) {
  const notes = new Map(previous.map((entry) => [keyOf(entry), entry.note]));
  const counts = new Map();
  for (const finding of found) {
    const key = keyOf(finding);
    counts.set(key, { file: finding.file, code: finding.code, name: finding.name, count: (counts.get(key)?.count ?? 0) + 1 });
  }
  return [...counts.entries()]
    .sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([key, entry]) => ({ ...entry, note: notes.get(key) ?? "TODO: say what this is and link the issue" }));
}

function option(argv, name, fallback) {
  const index = argv.indexOf(name);
  return index === -1 ? fallback : argv[index + 1];
}

function prepareWorkspace(frontendDir) {
  const dir = mkdtempSync(join(tmpdir(), "pge-frontend-types-"));
  const src = join(dir, "src");
  mkdirSync(src);
  const sources = {};
  // Top-level modules only: vendor/echarts.min.js is third-party and never checked.
  for (const name of readdirSync(frontendDir).filter((file) => file.endsWith(".js"))) {
    sources[name] = stripVersionQueries(readFileSync(join(frontendDir, name), "utf8"));
    writeFileSync(join(src, name), sources[name]);
  }
  writeFileSync(join(dir, "tsconfig.json"), JSON.stringify(TSCONFIG, null, 2));
  return { dir, sources };
}

function runTsc(dir) {
  const result = spawnSync("npx", ["--yes", "-p", `typescript@${TSC_VERSION}`, "tsc", "-p", join(dir, "tsconfig.json"), "--pretty", "false"], {
    cwd: dir,
    encoding: "utf8",
    maxBuffer: 64 * 1024 * 1024,
  });
  if (result.error) throw result.error;
  // tsc exits 1 or 2 (by version) when it reports errors, with the diagnostics on stdout. A non-zero exit
  // with no diagnostics, or a signal, means the compiler did not run.
  if (result.status === null || (result.status !== 0 && result.stdout.trim() === "")) {
    throw new Error(`tsc failed (${result.status ?? result.signal}):\n${result.stdout}${result.stderr}`);
  }
  return result.stdout;
}

function main(argv) {
  const { dir, sources } = prepareWorkspace(option(argv, "--dir", FRONTEND_DIR));
  try {
    const diagnostics = parseDiagnostics(runTsc(dir));
    if (argv.includes("--all")) {
      for (const d of diagnostics) console.log(`${d.file}(${d.line},${d.col}): ${d.code}: ${d.message}`);
      return 0;
    }
    const found = findings(diagnostics, sources);
    const baselineDocument = JSON.parse(readFileSync(option(argv, "--baseline", BASELINE_PATH), "utf8"));
    const baseline = baselineDocument.findings;
    if (argv.includes("--emit")) {
      console.log(JSON.stringify({ ...baselineDocument, findings: emitBaseline(found, baseline) }, null, 2));
      return 0;
    }
    const problems = compareBaseline(found, baseline);
    if (problems.length) {
      for (const problem of problems) console.error(problem);
      console.error("\nFrontend type check failed. `node scripts/check_frontend_types.mjs --emit` prints the current baseline.");
      return 1;
    }
    console.log(`frontend type check passed: ${found.length} known findings in the baseline, ${diagnostics.length - found.length} of ${diagnostics.length} compiler diagnostics dropped as noise`);
    return 0;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    process.exitCode = main(process.argv.slice(2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 2;
  }
}
