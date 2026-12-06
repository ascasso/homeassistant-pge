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

  it("current dates off midnight are taken to the nearer midnight", () => {
    // A date-only statement read as UTC midnight is 17:00 Pacific the day before.
    const w = lastCycleWindow({ start: new Date("2026-06-04T00:00:00Z"), end: new Date("2026-07-06T00:00:00Z") }, []);
    assertWindow(w, "2026-05-03", "2026-06-04", true);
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
