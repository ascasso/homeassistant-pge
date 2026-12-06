/**
 * Fork issue 186, review follow-up: custom range inputs are Pacific wall time in
 * any browser zone, statement bounds sit on Pacific midnights, day presets count
 * Pacific calendar days in the Hour period, and Range accounting shows no total
 * when an exact read failed. Reads go to the Home Assistant-aligned stand-in.
 */
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it } from "node:test";
import {
  computeUsageAccounting,
  invalidateStatsCache,
  parsePacificInputValue,
  pacificInputValue,
  projectUsageSeries,
} from "../../custom_components/pge_energy/frontend/data.js";
import { everyHour, haAlignedRecorder, hoursIn, laDay } from "./ha_recorder_standin.mjs";

const HOUR_MS = 3600_000;
const IDS = { consumption: "c", cost: "k", temperature: "t" };
const NOW = new Date("2026-12-06T20:00:00Z");
const KWH = everyHour(laDay("2023-01-01"), laDay("2026-12-06"), 1);
const COST = everyHour(laDay("2023-01-01"), laDay("2026-12-06"), 0.25);
// Three years in Hour, off midnight: the hourly chart (20000 points) is downsampled,
// so totals come from day rows plus the hours of the partial first and last day.
const LONG_UNALIGNED = {
  start: new Date(laDay("2023-06-01") + 5 * HOUR_MS),
  end: new Date(laDay("2026-06-01") + 5 * HOUR_MS),
};
const ENTITIES = { current_bill_start: "sensor.bill_start", current_bill_end: "sensor.bill_end" };

let Panel;
const originalTz = process.env.TZ;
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
after(() => {
  if (originalTz === undefined) delete process.env.TZ;
  else process.env.TZ = originalTz;
});

let hass;
beforeEach(() => {
  invalidateStatsCache();
  hass = haAlignedRecorder({ c: KWH, k: COST, t: [] });
});

/**
 * Run as a browser in ``zone``. Node re-reads ``process.env.TZ`` when it is set;
 * the offset check proves the switch took effect.
 */
function inBrowserZone(zone, expectedOffsetMinutes) {
  process.env.TZ = zone;
  assert.equal(new Date(2026, 10, 10).getTimezoneOffset(), expectedOffsetMinutes, `TZ ${zone} in effect`);
}
const ZONES = [
  ["America/Los_Angeles", 480],
  ["America/New_York", 300],
  ["UTC", 0],
];

function panel({ period = "hour", key = "24h", bill = null } = {}) {
  const states = {};
  if (bill) {
    states[ENTITIES.current_bill_start] = { state: bill[0] };
    states[ENTITIES.current_bill_end] = { state: bill[1] };
  }
  return Object.assign(Object.create(Panel.prototype), {
    _hass: Object.assign(hass, { states }),
    _fetchCache: new Map(),
    _accounts: bill ? [{ entry_id: "a", entity_ids: ENTITIES, statistic_ids: IDS }] : [],
    _activeEntryId: "a",
    _period: period,
    _customRange: null,
    _rangeKey: key,
    _rangeShift: 0,
  });
}

async function usage(p, now = NOW) {
  const range = p._resolveChartRange(now);
  const { raw, dayRaw } = await p._loadUsageChartSeries(IDS, range, p._period);
  const chart = projectUsageSeries(raw);
  const acct = await p._loadUsageAccounting(IDS, {
    range,
    period: p._period,
    chart,
    dayProjection: dayRaw ? projectUsageSeries(dayRaw) : null,
  });
  return { range, acct, exact: hoursIn(KWH, range.start.getTime(), range.end.getTime()) };
}

/** Minimal stand-in for the filter bar: remembers listeners and input values. */
function fakeHost() {
  const nodes = new Map();
  const node = (selector) => {
    if (!nodes.has(selector)) {
      const listeners = {};
      nodes.set(selector, {
        value: "",
        textContent: "",
        disabled: false,
        dataset: {},
        listeners,
        classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
        setAttribute() {},
        removeAttribute() {},
        closest: () => null,
        addEventListener: (type, fn) => {
          listeners[type] = fn;
        },
      });
    }
    return nodes.get(selector);
  };
  return {
    innerHTML: "",
    querySelector: node,
    querySelectorAll: () => [],
    addEventListener() {},
  };
}

describe("custom range inputs are Pacific wall time in any browser zone (item 1)", () => {
  for (const [zone, offset] of ZONES) {
    for (const period of ["hour", "day", "month"]) {
      it(`Nov 10 00:00 to 23:59 typed in ${zone}, ${period}: one Pacific day, 24 kWh, inputs unchanged`, async () => {
        inBrowserZone(zone, offset);
        const p = panel({ period });
        p._renderRangeScope = async () => {};
        p._bindFilterInteractionGuard = () => {};
        const el = fakeHost();
        p.shadowRoot = { getElementById: (id) => (id === "filters" ? el : null) };
        p._renderFilters();
        el.querySelector("#range-start").value = "2026-11-10T00:00";
        el.querySelector("#range-end").value = "2026-11-10T23:59";
        await el.querySelector("#range-apply").listeners.click();

        const { range, acct, exact } = await usage(p);
        assert.equal(range.start.getTime(), laDay("2026-11-10"));
        assert.equal(range.end.getTime(), laDay("2026-11-11"));
        assert.equal(exact, 24);
        assert.equal(acct.totalKwh, 24);
        // What the inputs show after apply is what was typed.
        p._syncRangeWindowText(el);
        assert.equal(el.querySelector("#range-start").value, "2026-11-10T00:00");
        assert.equal(el.querySelector("#range-end").value, "2026-11-10T23:59");
      });
    }

    it(`Time of Day custom inputs typed in ${zone} give the same Pacific window`, async () => {
      inBrowserZone(zone, offset);
      const p = panel();
      p._clampTodExactWindow = (start, end) => ({ start, end, capped: false });
      p._renderTod = async () => {};
      const host = fakeHost();
      p._bindTodRange(host);
      host.querySelector("#tod-range-start").value = "2026-11-10T00:00";
      host.querySelector("#tod-range-end").value = "2026-11-10T23:59";
      await host.querySelector("#tod-range-apply").listeners.click();
      assert.equal(p._todCustomRange.start.getTime(), laDay("2026-11-10"));
      assert.equal(p._todCustomRange.end.getTime(), laDay("2026-11-11"));
      assert.equal(p._toLocalInputValue(p._todCustomRange.start), "2026-11-10T00:00");
    });

    it(`daylight-saving wall times resolve the same way in ${zone}`, () => {
      inBrowserZone(zone, offset);
      // 01:30 happens twice on 2026-11-01: the first (PDT) one.
      assert.equal(parsePacificInputValue("2026-11-01T01:30").toISOString(), "2026-11-01T08:30:00.000Z");
      assert.equal(pacificInputValue(parsePacificInputValue("2026-11-01T01:30")), "2026-11-01T01:30");
      // 02:30 does not exist on 2026-03-08: read with the PST offset, so 03:30 PDT.
      assert.equal(parsePacificInputValue("2026-03-08T02:30").toISOString(), "2026-03-08T10:30:00.000Z");
      assert.equal(pacificInputValue(new Date("2026-03-08T10:30:00Z")), "2026-03-08T03:30");
      // Midnight on both change days.
      assert.equal(parsePacificInputValue("2026-03-08T00:00").getTime(), laDay("2026-03-08"));
      assert.equal(parsePacificInputValue("2026-11-01T00:00").getTime(), laDay("2026-11-01"));
      assert.equal(parsePacificInputValue("2026-02-30T00:00"), null);
      assert.equal(parsePacificInputValue("not a date"), null);
    });
  }
});

describe("statement bounds sit on Pacific midnights (item 2)", () => {
  const FORMS = [
    ["UTC midnight (date-only portal value)", ["2026-11-04T00:00:00+00:00", "2026-12-04T00:00:00+00:00"]],
    ["Pacific midnight", ["2026-11-04T08:00:00+00:00", "2026-12-04T08:00:00+00:00"]],
  ];
  for (const [label, bill] of FORMS) {
    it(`_billBounds returns the statement dates for a ${label}`, () => {
      const bounds = panel({ bill })._billBounds();
      assert.equal(bounds.start.getTime(), laDay("2026-11-04"));
      assert.equal(bounds.end.getTime(), laDay("2026-12-04"));
    });

    // Last cycle is fork issue 189's (its start is a duration back from this one).
    for (const key of ["cycle"]) {
      it(`${key} is the same window and total in Hour, Day and Month (${label})`, async () => {
        const seen = [];
        for (const period of ["hour", "day", "month"]) {
          invalidateStatsCache();
          const { range, acct, exact } = await usage(panel({ period, key, bill }));
          assert.equal(acct.totalKwh, exact, period);
          seen.push([range.start.getTime(), range.end.getTime(), acct.totalKwh]);
        }
        assert.deepEqual(seen[1], seen[0]);
        assert.deepEqual(seen[2], seen[0]);
        if (key === "cycle") assert.deepEqual(seen[0], [laDay("2026-11-04"), laDay("2026-12-04"), 30 * 24]);
      });
    }

    it(`At a glance usage cycle and since statement start at the statement date (${label})`, async () => {
      const p = panel({ bill });
      p._fmtDate = (value) => String(value).slice(0, 10);
      const { values } = await p._readKpiRecorder(
        { entry_id: "a", statistic_ids: IDS },
        bill[0],
        bill[1],
        new Date(laDay("2026-12-06"))
      );
      assert.equal(values.usageCycleKwh, 30 * 24);
      assert.equal(values.sinceStatementKwh, 2 * 24);
      const hourReads = hass.requests.filter((m) => m.period === "hour").map((m) => Date.parse(m.start_time));
      assert.ok(hourReads.includes(laDay("2026-11-04")));
      assert.ok(hourReads.includes(laDay("2026-12-04")));
    });
  }

  it("a missing or invalid statement value gives no bounds", () => {
    assert.equal(panel({ bill: ["unknown", "2026-12-04"] })._billBounds(), null);
    assert.equal(panel({ bill: ["garbage", "2026-12-04"] })._billBounds(), null);
  });
});

describe("day presets in the Hour period start at a Pacific midnight (item 3)", () => {
  for (const [label, now, start, hours] of [
    ["after the fall-back change", "2026-11-20T20:00:00Z", "2026-10-21", 30 * 24 + 1],
    ["after the spring-forward change", "2026-03-20T19:00:00Z", "2026-02-18", 30 * 24 - 1],
  ]) {
    it(`30 days ${label}`, async () => {
      const p = panel({ period: "hour", key: "30d" });
      const { range, acct } = await usage(p, new Date(now));
      assert.equal(range.start.getTime(), laDay(start));
      assert.equal(range.end.getTime(), laDay(now.slice(0, 10)));
      assert.equal(acct.totalKwh, hours);
    });
  }
});

describe("Range accounting shows no total without an exact source (item 5)", () => {
  /** Load the chart, then make later reads fail when ``fails(message)`` says so. */
  async function withFailingReads(p, fails) {
    const range = p._resolveChartRange(NOW);
    const { raw } = await p._loadUsageChartSeries(IDS, range, p._period);
    const chart = projectUsageSeries(raw);
    const callWS = hass.callWS.bind(hass);
    hass.callWS = async (message) => {
      if (fails(message)) throw new Error("recorder read failed");
      return callWS(message);
    };
    return { chart, acct: await p._loadUsageAccounting(IDS, { range, period: p._period, chart }) };
  }

  it("the day read fails in Hour on a long range: no total from the downsampled chart", async () => {
    const p = panel({ period: "hour" });
    p._customRange = { ...LONG_UNALIGNED };
    const { chart, acct } = await withFailingReads(p, (m) => m.period === "day");
    assert.equal(chart.downsampled, true, "the hourly chart is downsampled");
    assert.equal(acct.totalsUnavailable, true);
    assert.equal(acct.totalKwh, null);
    assert.equal(acct.totalCost, null);
    assert.equal(acct.avgKwhPerDay, null);
    assert.equal(acct.avgRate, null);
    // Nothing else is summed, rolled up or ranked from the downsampled chart either.
    assert.deepEqual([acct.hours, acct.days, acct.months, acct.years], [[], [], [], []]);
    assert.deepEqual([acct.bestDay, acct.worstDay, acct.bestMonth, acct.bestYear], [null, null, null, null]);
    assert.deepEqual([acct.daysCovered, acct.monthsCovered, acct.yearsCovered], [0, 0, 0]);
    assert.equal(acct.kwh.count, 0);
    assert.equal(acct.cost.count, 0);
    assert.equal(acct.temp.count, 0);
    assert.equal(acct.hour, null);
    assert.equal(acct.chartHasSamples, true, "the view still shows the block, not 'No samples'");
    assert.equal(p._accountingGapNote(acct), " · totals unavailable: a recorder read failed");
  });

  it("only a partial-day edge read fails: no total that leaves those hours out", async () => {
    const p = panel({ period: "hour" });
    p._customRange = { ...LONG_UNALIGNED };
    const short = (m) => m.period === "hour" && Date.parse(m.end_time) - Date.parse(m.start_time) < 24 * HOUR_MS;
    const { acct } = await withFailingReads(p, short);
    assert.equal(acct.totalsUnavailable, true);
    assert.equal(acct.totalKwh, null);
    assert.deepEqual([acct.days, acct.months, acct.years], [[], [], []]);
  });

  it("Day, 10 days, only the hourly read fails: exact totals, no hours table", async () => {
    const p = panel({ period: "day" });
    p._customRange = { start: new Date(laDay("2026-11-10")), end: new Date(laDay("2026-11-20")) };
    const { acct } = await withFailingReads(p, (m) => m.period === "hour");
    assert.equal(acct.totalsUnavailable, false);
    assert.equal(acct.totalKwh, 240);
    assert.equal(acct.days.reduce((sum, row) => sum + row.kwh, 0), 240);
    assert.deepEqual(acct.hours, []);
    assert.equal(acct.hour, null);
    assert.equal(p._accountingGapNote(acct), " · some tables unavailable: a recorder read failed");
  });

  it("Hour, 7 days, only the day read fails: exact totals and days from the hourly rows", async () => {
    const p = panel({ period: "hour" });
    p._customRange = { start: new Date(laDay("2026-11-10")), end: new Date(laDay("2026-11-17")) };
    const { acct } = await withFailingReads(p, (m) => m.period === "day");
    assert.equal(acct.totalsUnavailable, false);
    assert.equal(acct.totalKwh, 168);
    assert.equal(acct.days.length, 7);
    assert.equal(acct.days.reduce((sum, row) => sum + row.kwh, 0), 168);
    assert.equal(p._accountingGapNote(acct), "");
  });

  it("the same range with every read working has an exact total", async () => {
    const p = panel({ period: "hour" });
    p._customRange = { ...LONG_UNALIGNED };
    const { acct, exact } = await usage(p);
    assert.equal(acct.totalsUnavailable, false);
    assert.equal(acct.totalKwh, exact);
    assert.equal(acct.days.reduce((sum, row) => sum + row.kwh, 0), exact);
    assert.equal(p._accountingGapNote(acct), "");
  });

  it("computeUsageAccounting keeps a missing total null and a real zero zero", () => {
    const chart = { kwh: { xs: [1, 2], values: [0, 0] }, cost: { xs: [1, 2], values: [0, 0] } };
    const start = new Date(0);
    const end = new Date(3000);
    // No hourly or day rows (their reads failed): no total, not the chart's.
    assert.equal(computeUsageAccounting(chart, { start, end, period: "month" }).totalKwh, null);
    assert.equal(computeUsageAccounting(chart, { start, end, period: "hour" }).totalKwh, 0);
    // A downsampled chart with no exact rows beside it gives no total either.
    const thinned = { ...chart, downsampled: true };
    assert.equal(computeUsageAccounting(thinned, { start, end, period: "hour" }).totalKwh, null);
    // An exact source that is present but empty is a real 0, not the chart's total.
    const empty = { kwh: { xs: [], values: [] }, cost: { xs: [], values: [] } };
    const full = { kwh: { xs: [1], values: [9] }, cost: { xs: [1], values: [2] }, downsampled: true };
    assert.equal(computeUsageAccounting(full, { start, end, period: "hour", hourly: empty }).totalKwh, 0);
  });
});

describe("Apply with the inputs as shown keeps the window (fall-back day)", () => {
  // A datetime-local value cannot name the second 01:00 hour of 2026-11-01.
  const SHOWN_STEPPED = ["2026-10-31T03:00", "2026-11-01T01:59"];

  it("Usage: Newer, then Apply without editing, keeps all 24 hours", async () => {
    const p = panel({ period: "hour" });
    p._renderRangeScope = async () => {};
    p._bindFilterInteractionGuard = () => {};
    const el = fakeHost();
    p.shadowRoot = { getElementById: (id) => (id === "filters" ? el : null) };
    p._customRange = p._rangeFromInputs("2026-10-30T03:00", "2026-10-31T02:59", NOW);
    p._stepCustomRange(1, NOW);
    const before = p._resolveChartRange(NOW);
    assert.equal(before.end.toISOString(), "2026-11-01T10:00:00.000Z");
    p._renderFilters();
    p._syncRangeWindowText(el);
    assert.deepEqual([el.querySelector("#range-start").value, el.querySelector("#range-end").value], SHOWN_STEPPED);
    await el.querySelector("#range-apply").listeners.click();
    const after = p._resolveChartRange(NOW);
    assert.equal(after.start.getTime(), before.start.getTime());
    assert.equal(after.end.getTime(), before.end.getTime());
  });

  it("Usage: an edited input is still read as typed", async () => {
    const p = panel({ period: "hour" });
    p._renderRangeScope = async () => {};
    p._bindFilterInteractionGuard = () => {};
    const el = fakeHost();
    p.shadowRoot = { getElementById: (id) => (id === "filters" ? el : null) };
    p._customRange = { start: new Date("2026-10-31T10:00:00Z"), end: new Date("2026-11-01T10:00:00Z") };
    p._renderFilters();
    el.querySelector("#range-start").value = SHOWN_STEPPED[0];
    el.querySelector("#range-end").value = "2026-11-01T00:59";
    await el.querySelector("#range-apply").listeners.click();
    assert.equal(p._customRange.end.toISOString(), "2026-11-01T08:00:00.000Z");
  });

  it("Time of Day: Apply without editing keeps the window", async () => {
    const p = panel();
    p._clampTodExactWindow = (start, end) => ({ start, end, capped: false });
    p._renderTod = async () => {};
    p._todCustomRange = { start: new Date("2026-10-31T10:00:00Z"), end: new Date("2026-11-01T10:00:00Z") };
    const host = fakeHost();
    p._bindTodRange(host);
    host.querySelector("#tod-range-start").value = SHOWN_STEPPED[0];
    host.querySelector("#tod-range-end").value = SHOWN_STEPPED[1];
    await host.querySelector("#tod-range-apply").listeners.click();
    assert.equal(p._todCustomRange.end.toISOString(), "2026-11-01T10:00:00.000Z");
    assert.equal(p._todCustomRange.start.toISOString(), "2026-10-31T10:00:00.000Z");
  });

  it("an end typed with seconds is floored to the minute", () => {
    const p = panel();
    const typed = p._rangeFromInputs("2026-11-10T00:00", "2026-11-10T23:59:30", NOW);
    assert.equal(typed.end.getTime(), laDay("2026-11-11"));
  });
});
