/**
 * Usage tab range totals against a recorder that widens reads like Home Assistant
 * (fork issue 186). The older fakes returned whatever they were given, so a day or
 * month read that came back with a bucket outside the range went unnoticed.
 */
import assert from "node:assert/strict";
import { before, beforeEach, describe, it } from "node:test";
import {
  fetchStatisticSeries,
  invalidateStatsCache,
  projectUsageSeries,
  sumStatisticChange,
} from "../../custom_components/pge_energy/frontend/data.js";
import { everyHour, haAlignedRecorder, hoursIn, laDay, laMidnight } from "./ha_recorder_standin.mjs";

const HOUR_MS = 3600_000;
const IDS = {
  consumption: "pge_energy:acct_consumption",
  cost: "pge_energy:acct_cost",
  temperature: "pge_energy:acct_temperature",
};
// Clock for presets: noon Pacific on 2026-12-06; published data ends at its midnight.
const NOW = new Date("2026-12-06T20:00:00Z");
const DATA_FROM = laDay("2023-01-01");
const DATA_TO = laDay("2026-12-06");
const KWH = everyHour(DATA_FROM, DATA_TO, 1);
const COST = everyHour(DATA_FROM, DATA_TO, 0.25);
const TEMP = everyHour(DATA_FROM, DATA_TO, undefined).map((row) => ({ start: row.start, mean: 50 }));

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

let hass;
beforeEach(() => {
  invalidateStatsCache();
  hass = haAlignedRecorder({ [IDS.consumption]: KWH, [IDS.cost]: COST, [IDS.temperature]: TEMP });
});

function panel({ period = "hour", custom = null, key = "24h", shift = 0 } = {}) {
  return Object.assign(Object.create(Panel.prototype), {
    _hass: hass,
    _fetchCache: new Map(),
    // No account: no statement dates, so cycle presets use their fallbacks.
    _accounts: [],
    _period: period,
    _customRange: custom ? { start: new Date(at(custom[0])), end: new Date(at(custom[1])) } : null,
    _rangeKey: key,
    _rangeShift: shift,
  });
}

/** "YYYY-MM-DD" or "YYYY-MM-DDTHH" (Pacific) -> UTC ms. */
function at(text) {
  const [ymd, hour] = text.split("T");
  return laDay(ymd) + (hour ? Number(hour) * HOUR_MS : 0);
}

/** What the Usage tab shows for a panel state: the window, chart bars and Range accounting. */
async function usage(p) {
  const range = p._resolveChartRange(NOW);
  const period = p._period;
  const { raw, dayRaw } = await p._loadUsageChartSeries(IDS, range, period);
  const chart = projectUsageSeries(raw);
  const acct = await p._loadUsageAccounting(IDS, {
    range,
    period,
    chart,
    dayProjection: dayRaw ? projectUsageSeries(dayRaw) : null,
  });
  const exactHours = hoursIn(KWH, range.start.getTime(), range.end.getTime());
  return { range, raw, chart, acct, exactHours };
}

const ymdOf = (ms) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/Los_Angeles" }).format(new Date(ms));
const close = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} != ${b}`);

describe("statistics reads drop buckets at or after the requested end (R1)", () => {
  it("a day read ending at exactly midnight returns only the requested day", async () => {
    const series = await fetchStatisticSeries(hass, IDS.consumption, {
      start: new Date(at("2026-11-10")),
      end: new Date(at("2026-11-11")),
      period: "day",
    });
    assert.deepEqual(series.xs, [at("2026-11-10") / 1000]);
    assert.deepEqual(series.values, [24]);
    const sum = await sumStatisticChange(hass, IDS.consumption, {
      start: new Date(at("2026-11-10")),
      end: new Date(at("2026-11-11")),
      period: "day",
    });
    assert.deepEqual(sum, { total: 24, count: 1 });
  });

  it("a month read keeps its whole leading month and drops the month at the end", async () => {
    const series = await fetchStatisticSeries(hass, IDS.consumption, {
      start: new Date(at("2026-08-15")),
      end: new Date(at("2026-10-01")),
      period: "month",
    });
    // A bucket that starts before the start can still overlap the range, so it is
    // kept; aligning the start is the caller's job (no start-side filter).
    assert.deepEqual(series.xs, [at("2026-08-01") / 1000, at("2026-09-01") / 1000]);
    assert.deepEqual(series.values, [31 * 24, 30 * 24]);
  });
});

describe("one-day range gives the same total in Hour, Day and Month (R2)", () => {
  for (const day of ["2026-11-10", "2026-03-08", "2026-11-01"]) {
    it(`custom ${day}`, async () => {
      const next = ymdOf(laDay(day) + 36 * HOUR_MS);
      const results = {};
      for (const period of ["hour", "day", "month"]) {
        results[period] = await usage(panel({ period, custom: [day, next] }));
      }
      const hours = (laDay(next) - laDay(day)) / HOUR_MS;
      for (const period of ["hour", "day", "month"]) {
        const { acct, range } = results[period];
        assert.equal(range.start.getTime(), laDay(day), period);
        assert.equal(range.end.getTime(), laDay(next), period);
        close(acct.totalKwh, hours);
        close(acct.totalCost, hours * 0.25);
        close(acct.avgKwhPerHour, 1);
        assert.equal(acct.daysCovered, 1, period);
        assert.equal(acct.monthsCovered, 1, period);
      }
      // R3: the Day chart has exactly the selected day.
      assert.deepEqual(results.day.chart.kwh.xs, [laDay(day) / 1000]);
      // R4: the Month bar holds only the selected day.
      assert.deepEqual(results.month.chart.kwh.values, [hours]);
    });
  }
});

describe("ranges in the past", () => {
  it("a week ending at exactly midnight has no extra day in Day", async () => {
    const { chart, acct, exactHours } = await usage(panel({ period: "day", custom: ["2026-10-05", "2026-10-12"] }));
    assert.equal(chart.kwh.xs.length, 7);
    assert.equal(ymdOf(chart.kwh.xs.at(-1) * 1000), "2026-10-11");
    assert.equal(exactHours, 7 * 24);
    close(acct.totalKwh, exactHours);
  });

  for (const period of ["hour", "day", "month"]) {
    it(`a range longer than 45 days from mid-month to mid-month (${period})`, async () => {
      const { acct, exactHours, chart } = await usage(panel({ period, custom: ["2026-07-17", "2026-10-12"] }));
      close(acct.totalKwh, exactHours);
      close(acct.totalCost, exactHours * 0.25);
      assert.deepEqual(
        acct.months.map((m) => [m.key, m.kwh]),
        [
          ["2026-07", 15 * 24],
          ["2026-08", 31 * 24],
          ["2026-09", 30 * 24],
          ["2026-10", 11 * 24],
        ]
      );
      assert.deepEqual(acct.years.map((y) => [y.key, y.kwh]), [["2026", exactHours]]);
      if (period === "month") {
        // R4: the edge months show only their in-range days.
        assert.deepEqual(chart.kwh.values, [15 * 24, 31 * 24, 30 * 24, 11 * 24]);
        assert.deepEqual(chart.temp.means, [50, 50, 50, 50]);
      }
      if (period === "day") {
        assert.equal(chart.kwh.xs[0], laDay("2026-07-17") / 1000);
        assert.equal(ymdOf(chart.kwh.xs.at(-1) * 1000), "2026-10-11");
      }
    });
  }
});

describe("daylight-saving days at the edge of a range", () => {
  const cases = [
    ["23-hour day inside", ["2026-03-07", "2026-03-10"], 24 + 23 + 24],
    ["23-hour day first", ["2026-03-08", "2026-03-10"], 23 + 24],
    ["23-hour day last", ["2026-03-06", "2026-03-09"], 24 + 24 + 23],
    ["25-hour day inside", ["2026-10-31", "2026-11-03"], 24 + 25 + 24],
    ["25-hour day first", ["2026-11-01", "2026-11-03"], 25 + 24],
    ["range ending at the 25-hour day", ["2026-10-30", "2026-11-01"], 48],
  ];
  for (const [name, custom, hours] of cases) {
    it(name, async () => {
      for (const period of ["hour", "day", "month"]) {
        const { acct, exactHours } = await usage(panel({ period, custom }));
        assert.equal(exactHours, hours);
        close(acct.totalKwh, hours);
      }
    });
  }
});

describe("presets as of 2026-12-06 (R5)", () => {
  const starts = { "3mo": "2026-09-07", "6mo": "2026-06-09", "12mo": "2025-12-06", ytd: "2026-01-01", "30d": "2026-11-06" };
  for (const [key, startYmd] of Object.entries(starts)) {
    for (const period of ["day", "month"]) {
      it(`${key} in ${period}: total equals the hours in range`, async () => {
        const { range, acct, exactHours } = await usage(panel({ period, key }));
        assert.equal(range.start.getTime(), laDay(startYmd));
        assert.equal(range.end.getTime(), laDay("2026-12-06"));
        close(acct.totalKwh, exactHours);
        close(acct.totalCost, exactHours * 0.25);
      });
    }
  }

  it("hour presets keep the last N hours of published data", async () => {
    const { range } = await usage(panel({ period: "hour", key: "3d" }));
    assert.equal(range.end.getTime(), laDay("2026-12-06"));
    assert.equal(range.end.getTime() - range.start.getTime(), 72 * HOUR_MS);
  });

  it("a 3-day preset in Day is three whole days across the spring change", async () => {
    const p = panel({ period: "day", key: "3d" });
    const range = p._resolveChartRange(new Date("2026-03-10T20:00:00Z"));
    assert.equal(range.start.getTime(), laDay("2026-03-07"));
    assert.equal(range.end.getTime(), laDay("2026-03-10"));
  });
});

describe("stepping older and newer across the November change (R5)", () => {
  it("30-day windows abut on Pacific midnights and total their hours", async () => {
    const windows = [];
    for (const shift of [0, 1, 2]) {
      const result = await usage(panel({ period: "day", key: "30d", shift }));
      close(result.acct.totalKwh, result.exactHours);
      assert.equal(result.chart.kwh.xs.length, 30);
      windows.push(result.range);
    }
    assert.equal(windows[1].start.getTime(), laDay("2026-10-07"));
    assert.equal(windows[1].end.getTime(), windows[0].start.getTime());
    assert.equal(windows[2].end.getTime(), windows[1].start.getTime());
  });

  it("a custom window steps by whole days and back again", async () => {
    const p = panel({ period: "day", custom: ["2026-10-25", "2026-11-04"] });
    p._stepCustomRange(-1, NOW);
    let range = p._resolveChartRange(NOW);
    assert.equal(range.start.getTime(), laDay("2026-10-15"));
    assert.equal(range.end.getTime(), laDay("2026-10-25"));
    p._stepCustomRange(1, NOW);
    p._stepCustomRange(1, NOW);
    range = p._resolveChartRange(NOW);
    assert.equal(range.start.getTime(), laDay("2026-11-04"));
    assert.equal(range.end.getTime(), laDay("2026-11-14"));
    const { acct, exactHours } = await usage(p);
    close(acct.totalKwh, exactHours);
  });
});

describe("Day and Month resolve a selection to whole Pacific days", () => {
  it("a mid-day custom range covers its whole days in Day and stays as typed in Hour", async () => {
    const custom = ["2026-11-10T15", "2026-11-12T09"];
    const day = await usage(panel({ period: "day", custom }));
    assert.equal(day.range.start.getTime(), laDay("2026-11-10"));
    assert.equal(day.range.end.getTime(), laDay("2026-11-13"));
    close(day.acct.totalKwh, 72);
    const hour = await usage(panel({ period: "hour", custom }));
    assert.equal(hour.range.start.getTime(), at("2026-11-10T15"));
    close(hour.acct.totalKwh, hour.exactHours);
    assert.equal(hour.exactHours, 9 + 24 + 9);
  });

  it("a long Hour range with partial edge days reads the edges by the hour", async () => {
    const custom = ["2023-02-10T15", "2026-11-20T09"];
    const { acct, exactHours } = await usage(panel({ period: "hour", custom }));
    close(acct.totalKwh, exactHours);
    close(acct.totalCost, exactHours * 0.25);
    const hourReads = hass.requests.filter((m) => m.period === "hour");
    // The chart read is downsampled; the edge reads are each under a day.
    const short = hourReads.filter((m) => Date.parse(m.end_time) - Date.parse(m.start_time) < 24 * HOUR_MS);
    assert.ok(short.length >= 2, "edge hours read");
  });
});

describe("long ranges read day rows, not hourly rows (R7)", () => {
  it("ten years in Day and Month", async () => {
    // One sample a day keeps the stand-in cheap; the read shape is what matters.
    const rows = [];
    for (let d = 0; d < 3700; d++) rows.push({ start: laMidnight(2016, 1, 1 + d) + 12 * HOUR_MS, change: 2 });
    invalidateStatsCache();
    hass = haAlignedRecorder({ [IDS.consumption]: rows, [IDS.cost]: rows, [IDS.temperature]: [] });
    for (const period of ["day", "month"]) {
      hass.requests.length = 0;
      const p = panel({ period, custom: ["2016-03-15", "2026-03-15"] });
      const { acct, range } = await usage(p);
      const expected = 2 * rows.filter((r) => r.start >= range.start.getTime() && r.start < range.end.getTime()).length;
      close(acct.totalKwh, expected);
      for (const m of hass.requests) {
        assert.notEqual(m.period, "month", "no Home Assistant month rows");
        if (m.period === "hour") {
          assert.ok(Date.parse(m.end_time) - Date.parse(m.start_time) <= 2 * 24 * HOUR_MS, "no long hourly read");
        }
      }
    }
  });
});
