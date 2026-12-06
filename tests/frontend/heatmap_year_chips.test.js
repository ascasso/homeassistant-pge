/**
 * Analytics calendar heatmaps and their year chips (fork issue 188), against a
 * recorder that widens reads like Home Assistant:
 * - a year chip shows every day of that year, kWh and temperature, each
 *   temperature on its own day;
 * - the 12-month window starts at a Pacific midnight on the 1st;
 * - the chips list every year with stored history, whatever window is shown;
 * - a downsampled statistics read keeps every field at the same timestamps.
 */
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it } from "node:test";
import { fetchStatisticSeries, invalidateStatsCache } from "../../custom_components/pge_energy/frontend/data.js";
import { haAlignedRecorder, laDay } from "./ha_recorder_standin.mjs";

const HOUR_MS = 3600_000;
const ymdOf = (ms) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/Los_Angeles" }).format(new Date(ms));
/** A distinct temperature per Pacific day: 2025-03-14 -> 2025.0314. */
const tempOfDay = (ms) => Number(ymdOf(ms).replaceAll("-", "")) / 1e4;
/** A distinct kWh per Pacific day, so a day shifted onto another shows. */
const kwhOfDay = (ms) => Number(ymdOf(ms).slice(5, 10).replace("-", "")) / 100;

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

const IDS = { consumption: "c", temperature: "t" };

/**
 * kWh and temperature from ``fromYmd`` to ``tipMs`` (exclusive): one hourly row at
 * each Pacific midnight (years of every hour would make the stand-in slow), so a
 * tip one hour after today's midnight stores today's first hour like PGE does.
 */
function history(fromYmd, tipMs) {
  const starts = [];
  for (let ymd = fromYmd; laDay(ymd) < tipMs; ymd = ymdOf(laDay(ymd) + 30 * HOUR_MS)) starts.push(laDay(ymd));
  return haAlignedRecorder({
    c: starts.map((start) => ({ start, change: kwhOfDay(start) })),
    t: starts.map((start) => ({ start, mean: tempOfDay(start) })),
  });
}

/** A panel with a fake chip host; ``chips()`` lists the years the chips offer. */
function heatPanel(hass, windowKey = "12mo") {
  const host = {
    dataset: {},
    innerHTML: "",
    querySelectorAll: () => [],
    querySelector: () => null,
  };
  const panel = Object.assign(Object.create(Panel.prototype), {
    _hass: hass,
    _fetchCache: new Map(),
    _heatmapYears: null,
    shadowRoot: { getElementById: (id) => (id === "heatmap-chips" ? host : null) },
  });
  panel._heatmapWindowKey = () => windowKey;
  const chips = () =>
    [...host.innerHTML.matchAll(/(?:data-heat="|<option value=")(\d{4})"/g)].map((m) => m[1]).sort();
  return { panel, host, chips };
}

/** What ``_renderInsights`` does for the calendars and their chips, without the charts. */
async function showWindow(panel, windowKey) {
  panel._heatmapWindowKey = () => windowKey;
  const days = await panel._readHeatmapDays(IDS, windowKey);
  const yearsKey = `a|${IDS.consumption}`;
  panel._renderHeatmapChips(panel._knownHeatmapYears(yearsKey, days.years));
  const firstPaint = panel.shadowRoot.getElementById("heatmap-chips").dataset.years;
  await panel._updateHeatmapYearChips({
    statisticId: IDS.consumption,
    historyEnd: undefined,
    yearsKey,
    shownYears: days.years,
    stale: () => false,
  });
  return { days, firstPaint };
}

describe("a year chip shows the whole year (fork issue 188)", () => {
  // Pacific 2026-12-06 12:00; today's 00:00 hour is already imported.
  const NOW = "2026-12-06T20:00:00Z";
  const tip = laDay("2026-12-06") + HOUR_MS;

  for (const [year, days] of [
    ["2025", 365],
    ["2024", 366],
  ]) {
    it(`${year}: every day, kWh and temperature each on its own day`, async () => {
      await atClock(NOW, async () => {
        const hass = history("2023-03-15", tip);
        const { panel } = heatPanel(hass);
        const { kwh, temp } = await panel._readHeatmapDays(IDS, year);
        for (const [label, series] of [
          ["kWh", kwh],
          ["temperature", temp],
        ]) {
          assert.equal(series.xs.length, days, `${label} days`);
          assert.equal(ymdOf(series.xs[0] * 1000), `${year}-01-01`, label);
          assert.equal(ymdOf(series.xs.at(-1) * 1000), `${year}-12-31`, label);
          assert.equal(new Set(series.xs.map((x) => ymdOf(x * 1000))).size, days, `${label} days are distinct`);
        }
        kwh.xs.forEach((x, i) => {
          assert.ok(Math.abs(kwh.ys[i] - kwhOfDay(x * 1000)) < 1e-9, `kWh of ${ymdOf(x * 1000)}`);
        });
        temp.xs.forEach((x, i) => {
          assert.ok(Math.abs(temp.ys[i] - tempOfDay(x * 1000)) < 1e-9, `temperature of ${ymdOf(x * 1000)} is ${temp.ys[i]}`);
        });
        // The read is the year itself, Pacific midnight to Pacific midnight.
        const reads = hass.requests.filter((m) => m.period === "day");
        assert.equal(reads.length, 2);
        for (const read of reads) {
          assert.equal(Date.parse(read.start_time), laDay(`${year}-01-01`));
          assert.equal(Date.parse(read.end_time), laDay(`${Number(year) + 1}-01-01`));
        }
      });
    });
  }

  it("the current year ends at yesterday", async () => {
    await atClock(NOW, async () => {
      const { panel } = heatPanel(history("2023-03-15", tip));
      const { kwh, temp } = await panel._readHeatmapDays(IDS, "2026");
      for (const series of [kwh, temp]) {
        assert.equal(ymdOf(series.xs[0] * 1000), "2026-01-01");
        assert.equal(ymdOf(series.xs.at(-1) * 1000), "2026-12-05");
        assert.equal(series.xs.length, 339);
      }
      temp.xs.forEach((x, i) => assert.ok(Math.abs(temp.ys[i] - tempOfDay(x * 1000)) < 1e-9));
    });
  });
});

describe("the 12-month window starts at a Pacific midnight (fork issue 188)", () => {
  for (const [label, now, tipYmd, first, years] of [
    ["December", "2026-12-06T20:00:00Z", "2026-12-06", "2026-01-01", ["2026"]],
    ["January", "2027-01-10T20:00:00Z", "2027-01-10", "2026-02-01", ["2026", "2027"]],
  ]) {
    it(`${label}: no row before the first day of the window`, async () => {
      await atClock(now, async () => {
        const hass = history("2023-03-15", laDay(tipYmd) + HOUR_MS);
        const { panel } = heatPanel(hass);
        const read = panel._heatmapReadWindow("12mo");
        assert.equal(read.start.getTime(), laDay(first));
        // The raw read, before the panel cuts it to the window.
        const raw = await fetchStatisticSeries(hass, IDS.consumption, read);
        assert.equal(ymdOf(raw.xs[0] * 1000), first);
        assert.ok(raw.xs.every((x) => x * 1000 >= laDay(first)));
        // No stray row for the day before, so no chip for the year before.
        const shown = await panel._readHeatmapDays(IDS, "12mo");
        assert.deepEqual(shown.years, years);
        assert.equal(ymdOf(shown.kwh.xs[0] * 1000), first);
      });
    });
  }
});

describe("year chips come from the stored history (fork issue 188)", () => {
  for (const [label, now, tipYmd, expected] of [
    ["December", "2026-12-06T20:00:00Z", "2026-12-06", ["2023", "2024", "2025", "2026"]],
    ["January", "2027-01-10T20:00:00Z", "2027-01-10", ["2023", "2024", "2025", "2026", "2027"]],
    // On January 1 only today's first hour of the new year is stored: no chip for it yet.
    ["January 1", "2027-01-01T20:00:00Z", "2027-01-01", ["2023", "2024", "2025", "2026"]],
  ]) {
    it(`${label}: every year with history is offered, whatever window is selected`, async () => {
      await atClock(now, async () => {
        const hass = history("2023-03-15", laDay(tipYmd) + HOUR_MS);
        const { panel, chips } = heatPanel(hass);
        const windows = ["12mo", "2024", "2023", expected.at(-1), "12mo"];
        for (const [step, windowKey] of windows.entries()) {
          const { firstPaint } = await showWindow(panel, windowKey);
          assert.deepEqual(chips(), expected, `chips after selecting ${windowKey}`);
          if (step > 0) {
            // Once the history's years are known, a chip click paints them all at once.
            assert.equal(firstPaint, expected.join(","), `first paint after selecting ${windowKey}`);
          }
        }
        // The year list is read once and then served from the statistics cache.
        assert.equal(hass.requests.filter((m) => m.period === "year").length, 1);
      });
    });
  }

  it("All years needs no year read", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const { panel, chips } = heatPanel(hass, "all");
      const days = await panel._readHeatmapDays(IDS, "all");
      assert.deepEqual(days.years, ["2023", "2024", "2025", "2026"]);
      assert.equal(ymdOf(days.kwh.xs[0] * 1000), "2023-03-15");
      panel._renderHeatmapChips(days.years);
      assert.deepEqual(chips(), ["2023", "2024", "2025", "2026"]);
      assert.equal(hass.requests.filter((m) => m.period === "year").length, 0);
    });
  });
});

describe("a downsampled statistics read keeps its fields paired (fork issue 188)", () => {
  const start = laDay("2026-06-01");
  const n = 2000;
  // Two unrelated shapes, so a separate downsample of each would keep other points.
  const changeAt = (i) => ((i * 7919) % 101) / 10;
  const meanAt = (i) => 40 + ((i * 104729) % 53) + (i === 777 ? 400 : 0);

  it("a series with values and means", async () => {
    const rows = [];
    for (let i = 0; i < n; i++) rows.push({ start: start + i * HOUR_MS, change: changeAt(i), mean: meanAt(i) });
    const hass = haAlignedRecorder({ s: rows });
    const out = await fetchStatisticSeries(hass, "s", {
      start: new Date(start),
      end: new Date(start + n * HOUR_MS),
      period: "hour",
      maxPoints: 120,
    });
    assert.equal(out.downsampled, true);
    assert.equal(out.xs.length, 120);
    let running = 0;
    const sumAt = [];
    for (let i = 0; i < n; i++) sumAt.push((running += changeAt(i)));
    out.xs.forEach((x, k) => {
      const i = Math.round((x * 1000 - start) / HOUR_MS);
      assert.equal(x * 1000, start + i * HOUR_MS);
      assert.equal(out.means[k], meanAt(i), `mean at ${i}`);
      assert.equal(out.values[k], changeAt(i), `value at ${i}`);
      assert.equal(out.changes[k], changeAt(i), `change at ${i}`);
      assert.ok(Math.abs(out.sums[k] - sumAt[i]) < 1e-6, `sum at ${i}`);
      assert.ok(Math.abs(out.states[k] - sumAt[i]) < 1e-6, `state at ${i}`);
    });
    for (let k = 1; k < out.xs.length; k++) assert.ok(out.xs[k] > out.xs[k - 1], "timestamps ascend");
  });

  it("a means-only series (temperature) is downsampled by its means", async () => {
    const rows = [];
    for (let i = 0; i < n; i++) rows.push({ start: start + i * HOUR_MS, mean: meanAt(i) });
    const hass = haAlignedRecorder({ t: rows });
    const out = await fetchStatisticSeries(hass, "t", {
      start: new Date(start),
      end: new Date(start + n * HOUR_MS),
      period: "hour",
      maxPoints: 120,
    });
    assert.equal(out.downsampled, true);
    assert.equal(out.xs.length, 120);
    out.xs.forEach((x, k) => {
      const i = Math.round((x * 1000 - start) / HOUR_MS);
      assert.equal(out.means[k], meanAt(i), `mean at ${i}`);
      assert.equal(out.values[k], null);
    });
    // The downsample follows the means: their one spike is kept.
    assert.ok(out.xs.includes((start + 777 * HOUR_MS) / 1000), "the spike is kept");
  });
});
