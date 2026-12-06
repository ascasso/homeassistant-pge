/**
 * Last cycle is the statement before the current one (fork issue 189). It used to
 * be the current statement's length in milliseconds counted back from its start:
 * days of the wrong statement when the two differ in length, and an hour off
 * midnight when the current statement holds a daylight-saving change.
 */
import assert from "node:assert/strict";
import { before, beforeEach, describe, it } from "node:test";
import {
  LAST_CYCLE_MAX_GAP_DAYS,
  invalidateStatsCache,
  isPacificMidnight,
  lastCycleWindow,
  pacificYmd,
  projectUsageSeries,
  snapRangeToPacificDays,
  sumStatisticChange,
} from "../../custom_components/pge_energy/frontend/data.js";
import { everyHour, haAlignedRecorder, hoursIn, laDay } from "./ha_recorder_standin.mjs";

const HOUR_MS = 3600_000;
const IDS = {
  consumption: "pge_energy:acct_consumption",
  cost: "pge_energy:acct_cost",
  temperature: "pge_energy:acct_temperature",
};
const BILL_START = "sensor.acct_current_bill_start";
const BILL_END = "sensor.acct_current_bill_end";
// Noon Pacific on 2026-12-06; published data ends at its midnight.
const NOW = new Date("2026-12-06T20:00:00Z");
const KWH = everyHour(laDay("2025-06-01"), laDay("2026-12-06"), 1);
const COST = everyHour(laDay("2025-06-01"), laDay("2026-12-06"), 0.25);
const TEMP = everyHour(laDay("2025-06-01"), laDay("2026-12-06"), undefined).map((row) => ({
  start: row.start,
  mean: 50,
}));

const iso = (ymd) => new Date(laDay(ymd)).toISOString();
const statement = (start, end) => ({ start: iso(start), end: iso(end) });
const current = (start, end) => ({ start: new Date(laDay(start)), end: new Date(laDay(end)) });
const days = (w) => Math.round((Date.UTC(...ymdParts(pacificYmd(w.end))) - Date.UTC(...ymdParts(pacificYmd(w.start)))) / 86400000);
function ymdParts(ymd) {
  const [y, m, d] = ymd.split("-").map(Number);
  return [y, m - 1, d];
}
const close = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} != ${b}`);

function assertWindow(w, start, end, approximate) {
  assert.ok(w, "a window");
  assert.equal(pacificYmd(w.start), start);
  assert.equal(pacificYmd(w.end), end);
  assert.ok(isPacificMidnight(w.start), `start ${w.start.toISOString()} on midnight`);
  assert.ok(isPacificMidnight(w.end), `end ${w.end.toISOString()} on midnight`);
  assert.equal(w.approximate, approximate);
}

describe("lastCycleWindow: the previous statement with its own dates", () => {
  it("previous statement shorter than the current one (billing fixtures)", () => {
    // Current 32 days, previous 30: the old code started 2 days early.
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [
      statement("2026-06-04", "2026-07-06"),
      statement("2026-05-05", "2026-06-04"),
      statement("2026-04-15", "2026-05-05"),
    ]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
    assert.equal((w.end - w.start) / HOUR_MS, 720);
  });

  it("previous statement longer than the current one", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-01"), [
      statement("2026-04-28", "2026-06-04"),
      statement("2026-06-04", "2026-07-01"),
    ]);
    assertWindow(w, "2026-04-28", "2026-06-04", false);
    assert.equal(days(w), 37);
  });

  it("a current statement that contains the spring change", () => {
    const w = lastCycleWindow(current("2026-03-01", "2026-04-01"), [statement("2026-01-30", "2026-03-01")]);
    assertWindow(w, "2026-01-30", "2026-03-01", false);
  });

  it("a current statement that contains the fall change", () => {
    const w = lastCycleWindow(current("2026-10-03", "2026-11-04"), [statement("2026-09-02", "2026-10-03")]);
    assertWindow(w, "2026-09-02", "2026-10-03", false);
  });

  it("the previous statement itself containing a change keeps its own hours", () => {
    const w = lastCycleWindow(current("2026-11-15", "2026-12-15"), [statement("2026-10-15", "2026-11-15")]);
    assertWindow(w, "2026-10-15", "2026-11-15", false);
    assert.equal((w.end - w.start) / HOUR_MS, 31 * 24 + 1);
  });

  it("takes the latest statement that starts before the current one, in any order", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [
      statement("2026-03-06", "2026-04-06"),
      statement("2026-07-06", "2026-08-05"), // later than the current one
      statement("2026-05-05", "2026-06-04"),
      statement("2026-06-04", "2026-07-06"), // the current one
      statement("2026-04-15", "2026-05-05"),
    ]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });

  it("ignores rows without two ordered dates", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [
      null,
      { start: iso("2026-05-20") },
      { start: "not a date", end: iso("2026-06-04") },
      { start: iso("2026-06-01"), end: iso("2026-05-25") }, // reversed
      { start: iso("2026-05-30"), end: iso("2026-05-30") }, // empty
      statement("2026-05-05", "2026-06-04"),
    ]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });
});

describe("lastCycleWindow: gaps and overlaps (R4)", () => {
  it("an overlap is cut at the current start, so no hour is in both cycles", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [statement("2026-05-05", "2026-06-06")]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });

  it("a short gap leaves the days between out, as PGE gives them", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [statement("2026-05-04", "2026-06-03")]);
    assertWindow(w, "2026-05-04", "2026-06-03", false);
  });

  it(`a gap of ${LAST_CYCLE_MAX_GAP_DAYS} days is still the previous statement`, () => {
    const w = lastCycleWindow(current("2026-04-15", "2026-05-05"), [statement("2026-03-06", "2026-04-08")]);
    assertWindow(w, "2026-03-06", "2026-04-08", false);
  });

  it("a wider gap means the statement in between is not known: approximate", () => {
    // The billing fixtures: 03-06 -> 04-06, then 04-15 -> 05-05 (a 9-day gap).
    const w = lastCycleWindow(current("2026-04-15", "2026-05-05"), [statement("2026-03-06", "2026-04-06")]);
    assertWindow(w, "2026-03-26", "2026-04-15", true);
  });
});

describe("lastCycleWindow: previous statement not known (R3)", () => {
  for (const [name, statements] of [
    ["no payload field (billing off, older panel payload)", undefined],
    ["an empty list (a Store from before the field)", []],
    ["only the current statement (a new account)", [statement("2026-06-04", "2026-07-06")]],
  ]) {
    it(name, () => {
      const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), statements);
      // Same number of Pacific days as the current statement (32), ending at its start.
      assertWindow(w, "2026-05-03", "2026-06-04", true);
      assert.equal(days(w), 32);
    });
  }

  it("a current statement holding the spring change: whole days, on midnights", () => {
    const w = lastCycleWindow(current("2026-03-01", "2026-04-01"), []);
    // The old code started at 01:00 on 01-29.
    assertWindow(w, "2026-01-29", "2026-03-01", true);
    assert.equal(days(w), 31);
  });

  it("a current statement holding the fall change: whole days, on midnights", () => {
    const w = lastCycleWindow(current("2026-10-03", "2026-11-04"), []);
    // The old code started at 23:00 on 08-31.
    assertWindow(w, "2026-09-01", "2026-10-03", true);
    assert.equal(days(w), 32);
  });

  it("current dates off midnight are taken to the nearer midnight, ending no later than This cycle starts", () => {
    // A date-only statement read as UTC midnight is 17:00 Pacific the day before.
    const cur = { start: new Date("2026-06-04T00:00:00Z"), end: new Date("2026-07-06T00:00:00Z") };
    const w = lastCycleWindow(cur, []);
    // 32 days counted between the nearer midnights, ending where This cycle starts.
    assert.equal(pacificYmd(w.start), "2026-05-03");
    assert.ok(isPacificMidnight(w.start));
    assert.equal(w.end.getTime(), cur.start.getTime());
    assert.equal(w.approximate, true);
    // Whole days (Usage Day and Month): the nearer midnight, like This cycle's start.
    assertWindow({ ...snapRangeToPacificDays(w, NOW, { nearest: true }), approximate: true }, "2026-05-03", "2026-06-04", true);
  });

  it("no current statement: no window", () => {
    assert.equal(lastCycleWindow(null, [statement("2026-05-05", "2026-06-04")]), null);
    assert.equal(lastCycleWindow({ start: new Date(NaN), end: new Date() }, []), null);
  });
});

// -- The panel ---------------------------------------------------------------

let Panel;
before(async () => {
  globalThis.HTMLElement ??= class {};
  globalThis.requestAnimationFrame ??= (callback) => {
    queueMicrotask(callback);
    return 0;
  };
  globalThis.customElements = {
    get: () => undefined,
    define: (_name, cls) => {
      Panel = cls;
    },
  };
  await import("../../custom_components/pge_energy/frontend/pge-panel.js");
});

beforeEach(() => invalidateStatsCache());

function panel({ bill = ["2026-06-04", "2026-07-06"], statements, period = "day", shift = 0 } = {}) {
  const hass = haAlignedRecorder({ [IDS.consumption]: KWH, [IDS.cost]: COST, [IDS.temperature]: TEMP });
  hass.states = bill
    ? { [BILL_START]: { state: iso(bill[0]) }, [BILL_END]: { state: iso(bill[1]) } }
    : {};
  const account = {
    entry_id: "e1",
    statistic_ids: IDS,
    entity_ids: { current_bill_start: BILL_START, current_bill_end: BILL_END },
  };
  if (statements !== undefined) account.billing_statements = statements;
  return Object.assign(Object.create(Panel.prototype), {
    _hass: hass,
    _fetchCache: new Map(),
    _accounts: [account],
    _activeEntryId: "e1",
    _period: period,
    _customRange: null,
    _rangeKey: "last_cycle",
    _rangeShift: shift,
    _availablePresets: ["24h", "3d", "7d", "30d", "cycle", "last_cycle"],
    _todRangeKey: null,
    _todRangeTouched: false,
    _todCustomRange: null,
  });
}

const FIXTURE_STATEMENTS = [
  statement("2026-06-04", "2026-07-06"),
  statement("2026-05-05", "2026-06-04"),
  statement("2026-04-15", "2026-05-05"),
];

async function usageTotals(p) {
  const range = p._resolveChartRange(NOW);
  const { raw, dayRaw } = await p._loadUsageChartSeries(IDS, range, p._period);
  const chart = projectUsageSeries(raw);
  const acct = await p._loadUsageAccounting(IDS, {
    range,
    period: p._period,
    chart,
    dayProjection: dayRaw ? projectUsageSeries(dayRaw) : null,
  });
  return { range, chart, acct };
}

describe("Usage tab: Last cycle", () => {
  for (const period of ["hour", "day", "month"]) {
    it(`covers the previous statement exactly (${period})`, async () => {
      const p = panel({ statements: FIXTURE_STATEMENTS, period });
      const { range, acct } = await usageTotals(p);
      assert.equal(range.start.getTime(), laDay("2026-05-05"));
      assert.equal(range.end.getTime(), laDay("2026-06-04"));
      assert.equal(range.approximate, false);
      // 720 hours of 1 kWh: the old window held 768.
      close(acct.totalKwh, 720);
      close(acct.totalKwh, hoursIn(KWH, range.start.getTime(), range.end.getTime()));
    });
  }

  it("Day bars are the statement's 30 days, no day of the statement before", async () => {
    const { chart } = await usageTotals(panel({ statements: FIXTURE_STATEMENTS, period: "day" }));
    assert.equal(chart.kwh.xs.length, 30);
    assert.equal(chart.kwh.xs[0], laDay("2026-05-05") / 1000);
  });

  it("the older stepper moves by the window's own 30 days", () => {
    const range = panel({ statements: FIXTURE_STATEMENTS, shift: 1 })._resolveChartRange(NOW);
    assert.equal(range.start.getTime(), laDay("2026-04-05"));
    assert.equal(range.end.getTime(), laDay("2026-05-05"));
  });

  it("previous statement unknown: an approximate window of whole Pacific days", async () => {
    const p = panel({ bill: ["2026-10-03", "2026-11-04"], statements: [statement("2026-10-03", "2026-11-04")] });
    const { range, acct, chart } = await usageTotals(p);
    assert.equal(range.start.getTime(), laDay("2026-09-01"));
    assert.equal(range.end.getTime(), laDay("2026-10-03"));
    assert.equal(range.approximate, true);
    assert.equal(chart.kwh.xs.length, 32);
    close(acct.totalKwh, 32 * 24);
    assert.match(p._presetTitle("last_cycle"), /approximate/);
  });

  it("the chip title is plain when the statement is known", () => {
    assert.equal(panel({ statements: FIXTURE_STATEMENTS })._presetTitle("last_cycle"), "Last cycle");
  });

  it("no current statement: Last cycle and This cycle stay disabled", () => {
    const p = panel({ bill: null, statements: FIXTURE_STATEMENTS });
    const available = p._todAvailablePresets();
    assert.equal(available.has("last_cycle"), false);
    assert.equal(available.has("cycle"), false);
  });
});

describe("Time of Day tab: the default Last cycle range", () => {
  it("defaults to Last cycle and picks the same window as Usage", async () => {
    const p = panel({ statements: FIXTURE_STATEMENTS });
    const tod = p._resolveTodRange();
    assert.equal(p._todRangeKey, "last_cycle");
    const usage = p._resolveChartRange(NOW);
    assert.equal(tod.start.getTime(), usage.start.getTime());
    assert.equal(tod.end.getTime(), usage.end.getTime());
    assert.equal(tod.start.getTime(), laDay("2026-05-05"));
    assert.equal(tod.end.getTime(), laDay("2026-06-04"));
    // Time of Day reads hours: 720 of them, not 768.
    const hours = await sumStatisticChange(p._hass, IDS.consumption, { start: tod.start, end: tod.end, period: "hour" });
    assert.deepEqual(hours, { total: 720, count: 720 });
  });

  it("a current statement holding the fall change: the previous statement's own hours", async () => {
    const p = panel({
      bill: ["2026-10-03", "2026-11-04"],
      statements: [statement("2026-10-03", "2026-11-04"), statement("2026-09-02", "2026-10-03")],
    });
    const tod = p._resolveTodRange();
    assert.equal(tod.start.getTime(), laDay("2026-09-02"));
    assert.equal(tod.end.getTime(), laDay("2026-10-03"));
    const hours = await sumStatisticChange(p._hass, IDS.consumption, { start: tod.start, end: tod.end, period: "hour" });
    // The old window started at 23:00 on 08-31: 769 hours.
    assert.deepEqual(hours, { total: 744, count: 744 });
  });

  it("approximate when the previous statement is unknown, and says so", () => {
    const p = panel({ bill: ["2026-03-01", "2026-04-01"], statements: [] });
    const tod = p._resolveTodRange();
    assert.equal(p._todRangeKey, "last_cycle");
    assert.equal(tod.approximate, true);
    assert.equal(tod.start.getTime(), laDay("2026-01-29"));
    assert.equal(tod.end.getTime(), laDay("2026-03-01"));
  });

  it("Last cycle stays available when it fits the hourly cap", () => {
    const p = panel({ statements: FIXTURE_STATEMENTS });
    assert.equal(p._todAvailablePresets().has("last_cycle"), true);
  });
});

// -- Review items (fork issue 189, second round) -----------------------------

describe("lastCycleWindow: when the list is known to hold the previous statement", () => {
  it("a real gap over the limit is still the previous statement", () => {
    // The billing fixtures: 03-06 -> 04-06, then 04-15 -> 05-05 (a 9-day gap).
    const w = lastCycleWindow(current("2026-04-15", "2026-05-05"), [statement("2026-03-06", "2026-04-06")], {
      previousKnown: true,
    });
    assertWindow(w, "2026-03-06", "2026-04-06", false);
    assert.equal(w.reason, null);
  });

  it("no earlier statement: approximate, because PGE lists none", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [statement("2026-06-04", "2026-07-06")], {
      previousKnown: true,
    });
    assertWindow(w, "2026-05-03", "2026-06-04", true);
    assert.equal(w.reason, "none");
  });

  it("not known yet: approximate, because the dates are not known", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [statement("2026-06-04", "2026-07-06")]);
    assert.equal(w.reason, "unknown");
    const gap = lastCycleWindow(current("2026-04-15", "2026-05-05"), [statement("2026-03-06", "2026-04-06")]);
    assert.equal(gap.reason, "unknown");
  });

  it("a short previous statement is used as it is", () => {
    const w = lastCycleWindow(
      current("2026-06-04", "2026-07-06"),
      [statement("2026-05-30", "2026-06-04"), statement("2026-04-29", "2026-05-30")],
      { previousKnown: true }
    );
    assertWindow(w, "2026-05-30", "2026-06-04", false);
    assert.equal(days(w), 5);
  });
});

describe("lastCycleWindow: a stored version of the current statement is not the previous one", () => {
  it("(a) a re-issued current statement that starts a day later", () => {
    const w = lastCycleWindow(current("2026-06-05", "2026-07-06"), [
      statement("2026-06-04", "2026-07-06"), // the old version, still stored
      statement("2026-05-05", "2026-06-04"),
    ]);
    // Not 06-04 -> 06-05 (one day of the current statement).
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });

  it("an earlier-starting version lying mostly inside the current statement is skipped", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [
      statement("2026-06-02", "2026-07-06"),
      statement("2026-05-05", "2026-06-04"),
    ]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });

  it("(b) the same statements stored at UTC midnight", () => {
    const utc = (start, end) => ({ start: `${start}T00:00:00.000Z`, end: `${end}T00:00:00.000Z` });
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [
      utc("2026-06-04", "2026-07-06"),
      utc("2026-05-05", "2026-06-04"),
    ]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });

  it("(b) a current statement at UTC midnight against stored Pacific midnights", () => {
    const w = lastCycleWindow({ start: "2026-06-04T00:00:00Z", end: "2026-07-06T00:00:00Z" }, [
      statement("2026-06-04", "2026-07-06"),
      statement("2026-05-05", "2026-06-04"),
    ]);
    // The previous statement, not the current one's other copy; it ends where
    // This cycle starts (17:00 Pacific on 06-03 while the sensor reads UTC midnight).
    assert.equal(pacificYmd(w.start), "2026-05-05");
    assert.ok(isPacificMidnight(w.start));
    assert.equal(w.end.toISOString(), "2026-06-04T00:00:00.000Z");
    assert.equal(w.approximate, false);
    assertWindow({ ...snapRangeToPacificDays(w, NOW, { nearest: true }), approximate: false }, "2026-05-05", "2026-06-04", false);
  });

  it("(b) once the current start is on its midnight, the window is the stored statement exactly", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [
      statement("2026-06-04", "2026-07-06"),
      { start: "2026-05-05T00:00:00.000Z", end: "2026-06-04T00:00:00.000Z" },
    ]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });

  it("a current start off midnight never overlaps This cycle", () => {
    const start = new Date(laDay("2026-06-04") + 13 * HOUR_MS); // nearer to 06-05
    for (const statements of [[], [statement("2026-05-05", "2026-06-04")], [statement("2026-05-05", "2026-06-06")]]) {
      const w = lastCycleWindow({ start, end: new Date(laDay("2026-07-06")) }, statements, { previousKnown: true });
      assert.ok(w.end.getTime() <= start.getTime(), `${w.end.toISOString()} after ${start.toISOString()}`);
    }
  });

  it("a one-day overlap is cut at the current start", () => {
    const w = lastCycleWindow(current("2026-06-04", "2026-07-06"), [statement("2026-05-05", "2026-06-05")]);
    assertWindow(w, "2026-05-05", "2026-06-04", false);
  });
});

/** A `#filters` host for `_renderFilters`: keeps the HTML, ignores bindings. */
function filtersHost(p) {
  const stub = { addEventListener() {}, value: "", dataset: {} };
  const el = {
    innerHTML: "",
    dataset: {},
    addEventListener() {},
    contains: () => false,
    querySelector: () => stub,
    querySelectorAll: () => [],
  };
  p.shadowRoot = { activeElement: null, getElementById: (id) => (id === "filters" ? el : null) };
  return el;
}

function rendered(p) {
  const el = filtersHost(p);
  p._renderFilters();
  return el.innerHTML;
}

const APPROX_SPAN = /<span class="range-approx" title="[^"]*">\(approximate\)<\/span>/;

describe("Rendered text of an approximate Last cycle", () => {
  it("Usage: the range label is followed by (approximate), with the reason as title", () => {
    const html = rendered(panel({ statements: [statement("2026-06-04", "2026-07-06")] }));
    assert.match(html, APPROX_SPAN);
    assert.match(html, /title="Last cycle is approximate: the previous statement's dates are not known yet, so this is the same number of days as This cycle, ending where it starts"/);
    // Right after the stepper that holds the dates.
    assert.match(html, /<span class="range-label">May 3, 12:00 AM → Jun 3, 11:59 PM PT<\/span>/);
    assert.ok(html.indexOf("range-label") < html.indexOf("range-approx"));
  });

  it("Usage: PGE lists no earlier statement", () => {
    const p = panel({ statements: [statement("2026-06-04", "2026-07-06")] });
    p._account.previous_statement_known = true;
    const html = rendered(p);
    assert.match(html, /Last cycle is approximate: PGE lists no statement before This cycle/);
  });

  it("Usage: no marker when exact, for a custom range, or after stepping away", () => {
    assert.doesNotMatch(rendered(panel({ statements: FIXTURE_STATEMENTS })), /range-approx/);
    const stepped = panel({ statements: [statement("2026-06-04", "2026-07-06")], shift: 1 });
    assert.doesNotMatch(rendered(stepped), /range-approx/);
    const custom = panel({ statements: [statement("2026-06-04", "2026-07-06")] });
    custom._customRange = { start: new Date(laDay("2026-05-03")), end: new Date(laDay("2026-06-04")) };
    assert.doesNotMatch(rendered(custom), /range-approx/);
    const other = panel({ statements: [statement("2026-06-04", "2026-07-06")] });
    other._rangeKey = "cycle";
    assert.doesNotMatch(rendered(other), /range-approx/);
  });

  it("Usage and Time of Day chip titles, exact and approximate", () => {
    const exact = panel({ statements: FIXTURE_STATEMENTS });
    assert.match(rendered(exact), /data-range="last_cycle" class="active"  title="Last cycle">/);
    assert.match(exact._todRangeControlsHtml(), /data-tod-range="last_cycle"[^>]*title="Last cycle">/);
    const approx = panel({ statements: [] });
    const title =
      "Last cycle (approximate: the previous statement's dates are not known yet, so this is the same number of days as This cycle, ending where it starts)";
    assert.ok(rendered(approx).includes(`title="${title}"`));
    assert.ok(approx._todRangeControlsHtml().includes(`title="${title}"`));
  });

  it("Time of Day: the visible window note says approximate, and why", () => {
    const approx = panel({ statements: [] });
    const window = approx._todAnalysisWindow(approx._resolveTodRange());
    assert.equal(
      approx._todWindowNote(window),
      "Imported hourly intervals, May 3, 12:00 AM → Jun 3, 11:59 PM PT. Last cycle is approximate: the previous statement's dates are not known yet, so this is the same number of days as This cycle, ending where it starts."
    );
    // The hidden picker label keeps its marker too.
    assert.match(approx._todRangeControlsHtml(), /<span class="range-label">Last cycle \(approximate\) · /);
    const exact = panel({ statements: FIXTURE_STATEMENTS });
    const exactWindow = exact._todAnalysisWindow(exact._resolveTodRange());
    assert.equal(exact._todWindowNote(exactWindow), "Imported hourly intervals, May 5, 12:00 AM → Jun 3, 11:59 PM PT.");
  });
});

describe("An open panel follows new statement data (statements_revision)", () => {
  const A = ["2026-06-04", "2026-07-06"];
  const B = ["2026-05-05", "2026-06-04"];
  const C = ["2026-07-06", "2026-08-05"];
  const D = ["2026-08-05", "2026-09-04"];
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const FIVE_MIN = 5 * 60 * 1000;

  /** A booted panel: list, flag and revision as `pge_energy/accounts` gave them. */
  function openPanel({ bill = A, statements = [statement(...A), statement(...B)], known = true, rev = "r1", answers = [] } = {}) {
    const p = panel({ bill, statements });
    Object.assign(p._account, { previous_statement_known: known, statements_revision: rev });
    if (rev === null) delete p._account.statements_revision; // a payload from before the field
    filtersHost(p);
    const calls = [];
    p._hass.callWS = async (msg) => {
      calls.push(msg);
      const next = answers.shift();
      if (next instanceof Error) throw next;
      return typeof next === "function" ? next(p) : next;
    };
    const redraws = { scope: 0, tod: 0 };
    p._renderRangeScope = async () => {
      redraws.scope += 1;
    };
    p._renderTod = async () => {
      redraws.tod += 1;
    };
    p._renderSync = () => {};
    p._renderDiagnostics = () => {};
    p._syncByEntry = {};
    p._syncObserved = {};
    p._primaryReady = false;
    p._todRangeKey = "last_cycle";
    p._statementsFetchedAt = Date.now() - FIVE_MIN - 1; // boot's read is old enough
    return { p, calls, redraws };
  }
  const message = (rev, extra = {}) => ({ entries: [{ entry_id: "e1", status: "idle", ...extra, statements_revision: rev }] });
  const moveBill = (p, [start, end]) => {
    p._hass.states = { [BILL_START]: { state: iso(start) }, [BILL_END]: { state: iso(end) } };
  };
  const answer = (statements, known, rev) => (p) => ({
    accounts: [{ ...p._account, billing_statements: statements, previous_statement_known: known, statements_revision: rev }],
  });

  it("a wall tablet left open across two new bills shows the statement before the newest one", async () => {
    const list = [statement(...D), statement(...C), statement(...A), statement(...B)];
    const { p, calls, redraws } = openPanel({ answers: [answer(list, true, "r2")] });
    // First new bill C: the list from boot still holds A, the right previous statement.
    moveBill(p, C);
    assertWindow(p._lastCycleBounds(), ...A, false);
    // Second new bill D: the cached list would show A as an exact Last cycle.
    moveBill(p, D);
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.deepEqual(calls, [{ type: "pge_energy/accounts" }]);
    assert.equal(p._account.statements_revision, "r2");
    const usage = p._resolveChartRange(NOW);
    const tod = p._resolveTodRange();
    for (const range of [usage, tod]) {
      assert.equal(range.start.getTime(), laDay(C[0]));
      assert.equal(range.end.getTime(), laDay(C[1]));
      assert.equal(range.approximate, false);
    }
    assert.deepEqual(redraws, { scope: 1, tod: 1 });
  });

  it("a correction to the previous statement reaches a panel showing it as exact", async () => {
    const corrected = [statement(...A), statement("2026-05-05", "2026-06-03")];
    const { p, redraws } = openPanel({ answers: [answer(corrected, true, "r2")] });
    assertWindow(p._lastCycleBounds(), ...B, false);
    p._handleSyncMessage(message("r2"));
    await settle();
    assertWindow(p._lastCycleBounds(), "2026-05-05", "2026-06-03", false);
    assert.deepEqual(redraws, { scope: 1, tod: 1 });
  });

  it("equal revisions read nothing, the first snapshot included, however old the last read", async () => {
    const { p, calls } = openPanel({ statements: [] , known: false });
    p._statementsFetchedAt = 0;
    p._handleSyncMessage(message("r1")); // the first snapshot after boot
    p._handleSyncMessage(message("r1", { status: "complete", last_successful_update: "2026-12-06T12:00:00Z" }));
    p._handleSyncMessage(message("r1", { last_api_error: "failed_days=2026-12-05" }));
    await settle();
    assert.deepEqual(calls, []);
    assert.equal(p._statementsRefreshTimer ?? null, null);
  });

  it("at most one read per 5 minutes: an early message is checked again at the end", async () => {
    const { p, calls } = openPanel({ answers: [answer([statement(...A), statement(...B)], true, "r2")] });
    p._statementsFetchedAt = Date.now() - FIVE_MIN + 40; // boot's read was just now
    p._handleSyncMessage(message("r2"));
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.deepEqual(calls, []);
    assert.ok(p._statementsRefreshTimer, "one check is scheduled");
    await wait(80);
    assert.equal(calls.length, 1);
    assert.equal(p._statementsRefreshTimer, null);
  });

  it("a failed read keeps the held revision, and a later message tries again", async () => {
    const { p, calls } = openPanel({ answers: [new Error("socket closed"), answer([statement(...A), statement(...B)], true, "r2")] });
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.equal(calls.length, 1);
    assert.equal(p._account.statements_revision, "r1");
    // Within the limit: nothing yet.
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.equal(calls.length, 1);
    clearTimeout(p._statementsRefreshTimer);
    p._statementsRefreshTimer = null;
    p._statementsFetchedAt = Date.now() - FIVE_MIN - 1;
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.equal(calls.length, 2);
    assert.equal(p._account.statements_revision, "r2");
  });

  it("an answer whose revision moved again does not loop", async () => {
    const { p, calls } = openPanel({ answers: [answer([statement(...A), statement(...B)], true, "r3")] });
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.equal(calls.length, 1);
    assert.equal(p._account.statements_revision, "r3");
    assert.equal(p._statementsRefreshTimer ?? null, null);
  });

  it("ignores the answer when the account changed meanwhile", async () => {
    const { p, redraws } = openPanel({
      answers: [
        (pp) => {
          const fresh = answer([statement(...C), statement(...A)], true, "r2")(pp);
          pp._accounts.push({ ...pp._account, entry_id: "e2" });
          pp._activeEntryId = "e2";
          return fresh;
        },
      ],
    });
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.equal(p._accounts[0].statements_revision, "r1");
    assert.equal(p._accounts[0].billing_statements.length, 2);
    assert.deepEqual(redraws, { scope: 0, tod: 0 });
  });

  it("a payload without the field on either side reads nothing", async () => {
    const noHeld = openPanel({ rev: null });
    noHeld.p._handleSyncMessage(message("r2"));
    const noMessage = openPanel();
    noMessage.p._handleSyncMessage({ entries: [{ entry_id: "e1", status: "idle" }] });
    await settle();
    assert.deepEqual(noHeld.calls, []);
    assert.deepEqual(noMessage.calls, []);
  });

  it("another active range: only the presets follow; Time of Day keeps its view and gets the new chip title", async () => {
    const { p, redraws } = openPanel({ statements: [statement(...A)], known: false, answers: [answer([statement(...A), statement(...B)], true, "r2")] });
    p._rangeKey = "cycle";
    p._todRangeKey = "7d";
    const chip = { title: "", setAttribute(name, value) { this[name] = value; } };
    const tod = { querySelector: (sel) => (sel === '[data-tod-range="last_cycle"]' ? chip : null) };
    const filters = p.shadowRoot.getElementById("filters");
    p.shadowRoot.getElementById = (id) => (id === "filters" ? filters : id === "tod" ? tod : null);
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.deepEqual(redraws, { scope: 0, tod: 0 });
    assert.equal(chip.title, "Last cycle");
    assert.match(filters.innerHTML, /data-range="last_cycle" class=""  title="Last cycle"/);
  });

  it("while the range controls have focus, the Usage view waits for focus to leave", async () => {
    const { p, redraws } = openPanel({ answers: [answer([statement(...A), statement("2026-05-05", "2026-06-03")], true, "r2")] });
    const filters = p.shadowRoot.getElementById("filters");
    filters.innerHTML = "untouched";
    p._filterControlFocused = () => true;
    p._hostFocused = () => true;
    p._handleSyncMessage(message("r2"));
    await settle();
    assert.equal(filters.innerHTML, "untouched");
    assert.deepEqual(redraws, { scope: 0, tod: 0 });
    assert.equal(p._filtersDirty, true);
    assert.equal(p._rangeScopeDirty, true);
    assert.equal(p._todDirty, true);
    // Focus leaves the range controls: the presets and the Usage view follow once.
    const handlers = {};
    filters.dataset = {};
    filters.addEventListener = (type, fn) => {
      handlers[type] = fn;
    };
    p._bindFilterInteractionGuard();
    p._filterControlFocused = () => false;
    handlers.focusout();
    await wait(5);
    assert.notEqual(filters.innerHTML, "untouched");
    assert.equal(redraws.scope, 1);
    assert.equal(p._rangeScopeDirty, false);
  });
});
