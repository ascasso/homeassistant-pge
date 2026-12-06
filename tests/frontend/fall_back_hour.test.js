/**
 * The fall-back day's second 01:00 hour (fork issue 187). PGE sends the
 * repeated 01:00 once and the integration stores it at the first (daylight)
 * 01:00, so the recorder has no row at 2026-11-01T09:00Z. Every hourly
 * completeness check treats that hour, and only that hour, as optional.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import * as data from "../../custom_components/pge_energy/frontend/data.js";
import { overnightFloorDays } from "../../custom_components/pge_energy/frontend/chart-series.js";

const { aggregateEstimatedCostSeries, estimatePlanCostSeries, pacificMidnightUtc } = data;

const HOUR = 3600;
const sec = (iso) => Date.parse(iso) / 1000;

// 2026-11-01 Pacific: 00:00 PDT = 07Z, 01:00 PDT = 08Z, 01:00 PST = 09Z, ... 06:00 PST = 14Z.
const FIRST_0100 = sec("2026-11-01T08:00:00Z");
const SECOND_0100 = sec("2026-11-01T09:00:00Z");
const FIVE_AM = sec("2026-11-01T13:00:00Z");

const TOD = [{ effective_from: "2024-01-01", off_peak: 0.1, mid_peak: 0.2, on_peak: 0.4 }];
const BASIC = [{ effective_from: "2024-01-01", rate: 0.17 }];

function hourlySeries(start, end, drop = []) {
  const skip = new Set(drop);
  const xs = [];
  for (let t = start.getTime() / 1000; t < end.getTime() / 1000; t += HOUR) {
    if (!skip.has(t)) xs.push(t);
  }
  return { xs, values: xs.map(() => 1) };
}

function estimate(start, end, drop = []) {
  return estimatePlanCostSeries({
    hourlyKwh: hourlySeries(start, end, drop),
    todCatalog: TOD,
    basicCatalog: BASIC,
    start,
    end,
  });
}

function hoursBetween(start, end) {
  return Math.round((end.getTime() - start.getTime()) / 3600000);
}

describe("isSecondRepeatedPacificHour", () => {
  it("is true only for the second 01:00 of a fall-back day", () => {
    const fn = data.isSecondRepeatedPacificHour;
    assert.equal(fn(SECOND_0100), true);
    assert.equal(fn(SECOND_0100 * 1000), true);
    assert.equal(fn(new Date(SECOND_0100 * 1000)), true);
    assert.equal(fn(sec("2025-11-02T09:00:00Z")), true);
    assert.equal(fn(FIRST_0100), false);
    assert.equal(fn(sec("2026-11-01T07:00:00Z")), false);
    assert.equal(fn(sec("2026-11-01T10:00:00Z")), false);
    assert.equal(fn(sec("2026-03-08T10:00:00Z")), false);
    assert.equal(fn(sec("2026-06-15T09:00:00Z")), false);
  });
});

describe("estimatePlanCostSeries on the fall-back day", () => {
  const start = pacificMidnightUtc("2026-10-25");
  const end = pacificMidnightUtc("2026-11-08");
  const total = hoursBetween(start, end); // 14 days, one of them 25 hours

  it("is complete without the second 01:00 and reports consistent coverage", () => {
    assert.equal(total, 14 * 24 + 1);
    const result = estimate(start, end, [SECOND_0100]);
    const c = result.coverage;
    assert.equal(c.complete, true);
    assert.equal(c.expectedSlots, total - 1);
    assert.equal(c.observedSlots, total - 1);
    assert.equal(c.todPriced, total - 1);
    assert.equal(c.basicPriced, total - 1);
    assert.equal(c.missingSamples, 0);
    assert.equal(c.missingRates, 0);
    assert.equal(c.optionalSlotsSkipped, 1);
    assert.equal(c.firstPriced, start.getTime() / 1000);
    assert.equal(c.lastPriced, end.getTime() / 1000 - HOUR);
    assert.equal(result.xs.length, c.observedSlots);
    assert.equal(result.xs.includes(SECOND_0100), false);
    const daily = aggregateEstimatedCostSeries(result, "day");
    assert.notEqual(daily, null);
    assert.equal(daily.xs.length, 14);
  });

  it("is incomplete when another hour is missing", () => {
    const result = estimate(start, end, [SECOND_0100, FIVE_AM]);
    const c = result.coverage;
    assert.equal(c.complete, false);
    assert.equal(c.expectedSlots, total - 1);
    assert.equal(c.observedSlots, total - 2);
    assert.equal(c.missingSamples, 1);
    assert.equal(c.optionalSlotsSkipped, 1);
    assert.equal(aggregateEstimatedCostSeries(result, "day"), null);
  });

  it("is incomplete when a missing hour is on another day", () => {
    const result = estimate(start, end, [SECOND_0100, sec("2026-11-05T20:00:00Z")]);
    assert.equal(result.coverage.complete, false);
    assert.equal(result.coverage.missingSamples, 1);
  });

  it("is incomplete when the first 01:00 is missing", () => {
    const onlySecond = estimate(start, end, [FIRST_0100]);
    assert.equal(onlySecond.coverage.complete, false);
    assert.equal(onlySecond.coverage.expectedSlots, total);
    assert.equal(onlySecond.coverage.missingSamples, 1);
    assert.equal(onlySecond.coverage.optionalSlotsSkipped, 0);
    const neither = estimate(start, end, [FIRST_0100, SECOND_0100]);
    assert.equal(neither.coverage.complete, false);
    assert.equal(neither.coverage.expectedSlots, total - 1);
    assert.equal(neither.coverage.observedSlots, total - 2);
    assert.equal(neither.coverage.missingSamples, 1);
  });

  it("prices and counts a sample at the second 01:00 when there is one", () => {
    const result = estimate(start, end);
    const c = result.coverage;
    assert.equal(c.complete, true);
    assert.equal(c.expectedSlots, total);
    assert.equal(c.observedSlots, total);
    assert.equal(c.optionalSlotsSkipped, 0);
    const i = result.xs.indexOf(SECOND_0100);
    assert.notEqual(i, -1);
    assert.equal(result.todValues[i], 0.1);
    assert.equal(result.basicValues[i], 0.17);
  });

  it("does not treat an empty window as complete", () => {
    const result = estimatePlanCostSeries({
      hourlyKwh: { xs: [], values: [] },
      todCatalog: TOD,
      basicCatalog: BASIC,
      start,
      end,
    });
    assert.equal(result.coverage.complete, false);
    assert.equal(result.coverage.observedSlots, 0);
    assert.equal(result.coverage.expectedSlots, total - 1);
    assert.equal(result.coverage.missingSamples, total - 1);
  });

  it("leaves the 23-hour spring-forward day unaffected", () => {
    const springStart = pacificMidnightUtc("2026-03-01");
    const springEnd = pacificMidnightUtc("2026-03-15");
    const springTotal = hoursBetween(springStart, springEnd);
    assert.equal(springTotal, 14 * 24 - 1);
    const full = estimate(springStart, springEnd);
    assert.equal(full.coverage.complete, true);
    assert.equal(full.coverage.expectedSlots, springTotal);
    assert.equal(full.coverage.optionalSlotsSkipped, 0);
    // 03:00 PDT on 2026-03-08, the hour after the skipped 02:00.
    const short = estimate(springStart, springEnd, [sec("2026-03-08T10:00:00Z")]);
    assert.equal(short.coverage.complete, false);
    assert.equal(short.coverage.expectedSlots, springTotal);
    assert.equal(short.coverage.missingSamples, 1);
  });
});

describe("overnightFloorDays on daylight-saving nights", () => {
  const night = (iso, count, drop = []) => {
    const skip = new Set(drop.map(sec));
    return Array.from({ length: count }, (_, i) => sec(iso) + i * HOUR)
      .filter((ts) => !skip.has(ts))
      .map((ts, i) => ({ ts, kwh: i === 0 ? 0.5 : 0.7 }));
  };

  it("keeps the fall-back night with its 6 stored slots", () => {
    assert.deepEqual(overnightFloorDays(night("2026-11-01T07:00:00Z", 7, ["2026-11-01T09:00:00Z"])), [
      { ymd: "2026-11-01", kwh: 0.5 },
    ]);
  });

  it("keeps the fall-back night with all 7 slots", () => {
    assert.deepEqual(overnightFloorDays(night("2026-11-01T07:00:00Z", 7)), [{ ymd: "2026-11-01", kwh: 0.5 }]);
  });

  it("leaves out a fall-back night missing another slot", () => {
    assert.deepEqual(overnightFloorDays(night("2026-11-01T07:00:00Z", 7, ["2026-11-01T08:00:00Z"])), []);
    assert.deepEqual(
      overnightFloorDays(night("2026-11-01T07:00:00Z", 7, ["2026-11-01T09:00:00Z", "2026-11-01T13:00:00Z"])),
      [],
    );
  });

  it("keeps spring-forward and ordinary nights and drops short ones", () => {
    assert.deepEqual(overnightFloorDays(night("2026-03-08T08:00:00Z", 5)), [{ ymd: "2026-03-08", kwh: 0.5 }]);
    assert.deepEqual(overnightFloorDays(night("2026-03-08T08:00:00Z", 5, ["2026-03-08T10:00:00Z"])), []);
    assert.deepEqual(overnightFloorDays(night("2026-06-15T07:00:00Z", 6)), [{ ymd: "2026-06-15", kwh: 0.5 }]);
    assert.deepEqual(overnightFloorDays(night("2026-06-15T07:00:00Z", 6, ["2026-06-15T09:00:00Z"])), []);
  });
});
