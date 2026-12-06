/**
 * Reads outside the Usage tab against a recorder that widens reads like Home
 * Assistant (fork issue 186): billing-type series keep today's row, the Billing
 * ledger shows 12 whole months, At a glance sparklines cover the same closed
 * days, and gallery day rows end at yesterday.
 */
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it } from "node:test";
import { fetchStatisticSeries, invalidateStatsCache } from "../../custom_components/pge_energy/frontend/data.js";
import { renderBillingCharts, renderWeatherMoney } from "../../custom_components/pge_energy/frontend/chart-gallery.js";
import { monthlyByYear } from "../../custom_components/pge_energy/frontend/chart-series.js";
import { everyHour, haAlignedRecorder, laDay } from "./ha_recorder_standin.mjs";

const HOUR_MS = 3600_000;
const ymdOf = (ms) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/Los_Angeles" }).format(new Date(ms));

/** Run ``fn`` with ``new Date()`` and ``Date.now()`` fixed at ``iso``. */
async function atClock(iso, fn) {
  const RealDate = globalThis.Date;
  const fixed = RealDate.parse(iso);
  class FixedDate extends RealDate {
    constructor(...args) {
      if (args.length === 0) super(fixed);
      else super(...args);
    }
    static now() {
      return fixed;
    }
  }
  globalThis.Date = FixedDate;
  try {
    return await fn();
  } finally {
    globalThis.Date = RealDate;
  }
}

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
after(() => invalidateStatsCache());

function galleryPanel(hass, ids) {
  return {
    _activeEntryId: "a",
    _galleryRenderGen: 1,
    _fetchCache: new Map(),
    _chartFactories: new Map(),
    _pendingMounts: new Map(),
    _charts: [],
    _lazyObserver: null,
    _mountDeferred: async () => {},
    _account: { statistic_ids: ids },
    _hass: hass,
    shadowRoot: { getElementById: () => null, querySelectorAll: () => [] },
  };
}

describe("gallery day reads end at yesterday (D)", () => {
  it("on the last day of a month the month is not complete and the last day row is yesterday", async () => {
    // Pacific 2026-10-31 13:00; today's 00:00 hour is already imported.
    await atClock("2026-10-31T20:00:00Z", async () => {
      const tip = laDay("2026-10-31") + HOUR_MS;
      const hass = haAlignedRecorder({
        c: everyHour(laDay("2026-08-01"), tip, 1),
        k: everyHour(laDay("2026-08-01"), tip, 0.25),
        t: everyHour(laDay("2026-08-01"), tip, undefined).map((row) => ({ start: row.start, mean: 50 })),
      });
      const panel = galleryPanel(hass, { consumption: "c", cost: "k", temperature: "t" });
      await renderWeatherMoney(panel, { degreeDayPoint: () => null, tempBins: () => [] });
      const days = panel._galleryDays;
      assert.equal(ymdOf(days.at(-1).ts * 1000), "2026-10-30");
      assert.equal(days.at(-1).kwh, 24);
      const byYear = monthlyByYear(days);
      const months = byYear.series[byYear.years.indexOf("2026")];
      assert.equal(months[9], null, "October has 30 of 31 closed days");
      assert.equal(months[8], 30 * 24);
    });
  });
});

describe("billing-type reads keep today's row (A)", () => {
  it("program savings, balance and amount due are read through the end of today", async () => {
    await atClock("2026-10-31T20:00:00Z", async () => {
      // One value a day at 09:00 Pacific, today included.
      const daily = [];
      for (let t = laDay("2026-08-01"); t <= laDay("2026-10-31"); t += 24 * HOUR_MS) {
        daily.push({ start: laDay(ymdOf(t)) + 9 * HOUR_MS, mean: 100 });
      }
      const hass = haAlignedRecorder({ s: daily, ab: daily, ad: daily, c: [], k: [], t: [] });
      const ids = {
        consumption: "c", cost: "k", temperature: "t", ytd_program_savings: "s",
        account_balance: "ab", amount_due: "ad", bill_amount: "b", bill_kwh: "bk",
      };
      const panel = galleryPanel(hass, ids);
      await renderWeatherMoney(panel, { degreeDayPoint: () => null, tempBins: () => [] });
      panel._galleryDays = [];
      await renderBillingCharts(panel, { billVsImported: () => [], statementGap: () => [], statementWindows: () => [] });
      const tomorrow = laDay("2026-11-01");
      for (const id of ["s", "ab", "ad"]) {
        const read = hass.requests.find((m) => m.statistic_ids[0] === id);
        assert.ok(read, `${id} read`);
        assert.equal(Date.parse(read.end_time), tomorrow, `${id} ends at the midnight after today`);
        // The gallery's own (cached) result holds today's value.
        const series = await fetchStatisticSeries(hass, id, {
          start: read.start_time,
          end: read.end_time,
          period: "day",
          maxPoints: Infinity,
        });
        assert.equal(ymdOf(series.xs.at(-1) * 1000), "2026-10-31", id);
      }
    });
  });
});

describe("Billing ledger months (B)", () => {
  const bills = [];
  for (let y = 2024; y <= 2026; y++) {
    for (let m = 1; m <= 12; m++) {
      for (const d of ["01", "03"]) {
        const ymd = `${y}-${String(m).padStart(2, "0")}-${d}`;
        if (ymd <= "2026-12-01") bills.push({ start: laDay(ymd) + 10 * HOUR_MS, change: d === "01" ? 1 : 100 });
      }
    }
  }
  const ids = { bill_amount: "b", payment_amount: "p", bill_kwh: "bk" };
  for (const [label, now, last] of [
    // The newest bill row is 2026-12-01 (a $1 row): present mid-month and on the 1st.
    ["mid-month", "2026-12-06T20:00:00Z", 1],
    ["on the 1st", "2026-12-01T20:00:00Z", 1],
  ]) {
    it(`12 whole months ending with the current month (${label})`, async () => {
      invalidateStatsCache();
      const hass = haAlignedRecorder({ b: bills, p: bills, bk: bills });
      const panel = Object.assign(Object.create(Panel.prototype), { _hass: hass, _fetchCache: new Map() });
      // Freeze the clock too, so code that reads it (not only the argument) sees the same day.
      const { bill, pay, kwh } = await atClock(now, () => panel._fetchLedgerMonths({ statistic_ids: ids }, new Date()));
      for (const series of [bill, pay, kwh]) {
        assert.deepEqual(
          series.xs.map((x) => ymdOf(x * 1000).slice(0, 7)),
          ["01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12"].map((m) => `2026-${m}`)
        );
        assert.equal(series.values[0], 101, "January holds only January");
        assert.equal(series.values.at(-1), last, "the current month is present");
      }
    });
  }
});

describe("At a glance sparklines (C)", () => {
  // 30 day rows never reach a downsample limit of 30 or more, so a read with
  // maxPoints 40 gives the same result here: the test cannot tell them apart.
  it("cover the same 30 closed Pacific days and end at yesterday", async () => {
    // Published end 2026-11-20 (after the fall-back change); today's 00:00 hour imported.
    const publishedEnd = new Date(laDay("2026-11-20"));
    const tip = laDay("2026-11-20") + HOUR_MS;
    const hass = haAlignedRecorder({
      c: everyHour(laDay("2026-09-01"), tip, 1),
      k: everyHour(laDay("2026-09-01"), tip, 0.25),
      comp: everyHour(laDay("2026-09-01"), tip, 0.01),
    });
    const panel = Object.assign(Object.create(Panel.prototype), { _hass: hass, _fetchCache: new Map() });
    panel._fmtDate = (value) => String(value).slice(0, 10);
    const account = { entry_id: "a", statistic_ids: { consumption: "c", cost: "k", compensation: "comp" } };
    const { failed, values } = await panel._readKpiRecorder(
      account,
      new Date(laDay("2026-10-05")).toISOString(),
      new Date(laDay("2026-11-04")).toISOString(),
      publishedEnd
    );
    assert.equal(failed, false);
    assert.equal(values.sparkKwh.length, 30);
    assert.equal(values.sparkCost.length, 30);
    assert.equal(values.sparkNetCost.length, 30);
    assert.equal(values.sparkKwh.at(-1), 24, "the last point is yesterday, a whole day");
    assert.equal(values.sparkKwh[0], 24, "the first point is a whole day");
    // Same days in every sparkline (2026-11-01 is the 25-hour day).
    values.sparkKwh.forEach((kwh, i) => {
      assert.ok(Math.abs(values.sparkCost[i] - kwh * 0.25) < 1e-9, `cost day ${i}`);
      assert.ok(Math.abs(values.sparkNetCost[i] - kwh * 0.24) < 1e-9, `net cost day ${i}`);
    });
    assert.equal(values.sparkKwh.filter((kwh) => kwh === 25).length, 1);
    // The week runs Sunday 2026-11-15 through yesterday 2026-11-19: one value per closed day.
    assert.deepEqual(values.sparkWeekKwh, [24, 24, 24, 24, 24]);
    assert.equal(values.sparkWeekCost.length, 5);
    // Tile values are hour reads and stay as they were.
    assert.equal(values.weekKwh, 5 * 24);
    const dayReads = hass.requests.filter((m) => m.period === "day");
    assert.ok(dayReads.length >= 3);
    for (const read of dayReads) assert.equal(Date.parse(read.start_time), laDay("2026-10-21"));
  });
});
