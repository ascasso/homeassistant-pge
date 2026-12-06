import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { pacificMidnightUtc } from "../../custom_components/pge_energy/frontend/data.js";
import { publishedWeekComplete } from "../../custom_components/pge_energy/frontend/chart-gallery.js";

const HOUR = 3600;

function addDays(ymd, days) {
  const [y, m, d] = ymd.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}

function weekKeys(first) {
  return Array.from({ length: 7 }, (_, i) => addDays(first, i));
}

function dayLength(ymd) {
  return Math.round((pacificMidnightUtc(addDays(ymd, 1)) - pacificMidnightUtc(ymd)) / 3600000);
}

function daySamples(ymd, slots) {
  const start = pacificMidnightUtc(ymd).getTime() / 1000;
  return slots.map((slot) => ({ ts: start + slot * HOUR, kwh: 1 }));
}

function range(count) {
  return Array.from({ length: count }, (_, i) => i);
}

function week(first, perDay = {}) {
  const keys = weekKeys(first);
  const samples = keys.flatMap((ymd) => {
    const slots = perDay[ymd] ?? range(dayLength(ymd));
    return daySamples(ymd, slots);
  });
  return { keys, samples };
}

describe("publishedWeekComplete", () => {
  it("accepts an ordinary week and rejects one missing an hour", () => {
    const { keys, samples } = week("2026-10-11");
    assert.equal(publishedWeekComplete(samples, keys), true);
    assert.equal(publishedWeekComplete(samples.filter((_, i) => i !== 40), keys), false);
  });

  it("needs seven day keys", () => {
    const { keys, samples } = week("2026-10-11");
    assert.equal(publishedWeekComplete(samples, keys.slice(1)), false);
  });

  it("accepts the fall-back week with 24 samples when the second 01:00 is absent", () => {
    // Slots 0..24 are the 25 hours; slot 2 is the second 01:00 (PST).
    const { keys, samples } = week("2026-11-01", { "2026-11-01": range(25).filter((s) => s !== 2) });
    assert.equal(samples.filter((s) => s.ts < pacificMidnightUtc("2026-11-02").getTime() / 1000).length, 24);
    assert.equal(publishedWeekComplete(samples, keys), true);
  });

  it("accepts the fall-back week with all 25 samples", () => {
    const { keys, samples } = week("2026-11-01", { "2026-11-01": range(25) });
    assert.equal(publishedWeekComplete(samples, keys), true);
  });

  it("rejects the fall-back day when another hour is missing", () => {
    // Second 01:00 present, 05:00 (slot 6) missing: still 24 samples.
    const slots = range(25).filter((s) => s !== 6);
    const { keys, samples } = week("2026-11-01", { "2026-11-01": slots });
    assert.equal(publishedWeekComplete(samples, keys), false);
  });

  it("rejects the fall-back day when the first 01:00 is missing", () => {
    const slots = range(25).filter((s) => s !== 1);
    const { keys, samples } = week("2026-11-01", { "2026-11-01": slots });
    assert.equal(publishedWeekComplete(samples, keys), false);
  });

  it("does not let a duplicated sample fill a missing hour", () => {
    const slots = range(25).filter((s) => s !== 2 && s !== 6);
    const base = week("2026-11-01", { "2026-11-01": slots });
    const start = pacificMidnightUtc("2026-11-01").getTime() / 1000;
    const duplicated = [...base.samples, { ts: start + 5 * HOUR, kwh: 2 }, { ts: start + 5 * HOUR, kwh: 2 }];
    assert.equal(publishedWeekComplete(duplicated, base.keys), false);
  });

  it("ignores null kWh samples", () => {
    const { keys, samples } = week("2026-11-01", { "2026-11-01": range(25).filter((s) => s !== 2) });
    samples[10] = { ...samples[10], kwh: null };
    assert.equal(publishedWeekComplete(samples, keys), false);
  });

  it("keeps the 23-hour spring-forward week as before", () => {
    const { keys, samples } = week("2026-03-08");
    assert.equal(samples.filter((s) => s.ts < pacificMidnightUtc("2026-03-09").getTime() / 1000).length, 23);
    assert.equal(publishedWeekComplete(samples, keys), true);
    const short = samples.filter((s) => s !== samples[5]);
    assert.equal(publishedWeekComplete(short, keys), false);
  });
});
