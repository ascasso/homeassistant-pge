/**
 * Effective-dated catalog pricing in data.js (issue 50): rates ship only as
 * bundled catalog rows, so each hour must be priced with the row in effect on
 * its Pacific date.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  basicRateAt,
  estimatePlanCostSeries,
  pacificParts,
  todPeriodForPacific,
  todRateAt,
} from "../../custom_components/pge_energy/frontend/data.js";

const TOD_A = { effective_from: "2026-04-01", off_peak: 0.1, mid_peak: 0.2, on_peak: 0.4 };
const TOD_B = { effective_from: "2026-07-08", off_peak: 0.09, mid_peak: 0.16, on_peak: 0.43 };
const BASIC_A = { effective_from: "2026-04-01", rate: 0.17 };
const BASIC_B = { effective_from: "2026-07-08", rate: 0.15 };
// Out of order on purpose: the lookup picks the newest row on or before a date.
const TOD_ROWS = [TOD_B, TOD_A];
const BASIC_ROWS = [BASIC_B, BASIC_A];

describe("todRateAt / basicRateAt", () => {
  it("returns null before the first row and for an empty catalog", () => {
    assert.equal(todRateAt("2026-03-31", TOD_ROWS), null);
    assert.equal(basicRateAt("2026-03-31", BASIC_ROWS), null);
    assert.equal(todRateAt("2026-07-08", []), null);
    assert.equal(basicRateAt("2026-07-08", undefined), null);
  });

  it("switches rows on the effective date, not the day before", () => {
    assert.equal(todRateAt("2026-04-01", TOD_ROWS), TOD_A);
    assert.equal(todRateAt("2026-07-07", TOD_ROWS), TOD_A);
    assert.equal(todRateAt("2026-07-08", TOD_ROWS), TOD_B);
    assert.equal(todRateAt("2027-01-01", TOD_ROWS), TOD_B);
    assert.equal(basicRateAt("2026-04-01", BASIC_ROWS), BASIC_A);
    assert.equal(basicRateAt("2026-07-07", BASIC_ROWS), BASIC_A);
    assert.equal(basicRateAt("2026-07-08", BASIC_ROWS), BASIC_B);
    assert.equal(basicRateAt("2027-01-01", BASIC_ROWS), BASIC_B);
  });
});

describe("estimatePlanCostSeries across a catalog row change", () => {
  // 2026-07-07 00:00 PDT through 2026-07-09 00:00 PDT, 2 kWh every hour.
  const start = new Date("2026-07-07T07:00:00Z");
  const end = new Date("2026-07-09T07:00:00Z");
  const xs = [];
  for (let t = start.getTime() / 1000; t < end.getTime() / 1000; t += 3600) xs.push(t);
  const hourlyKwh = { xs, values: xs.map(() => 2) };
  const result = estimatePlanCostSeries({
    hourlyKwh,
    todCatalog: TOD_ROWS,
    basicCatalog: BASIC_ROWS,
    start,
    end,
  });

  it("prices every hour and reports complete coverage", () => {
    assert.equal(result.coverage.expectedSlots, 48);
    assert.equal(result.coverage.complete, true);
    assert.deepEqual(result.xs, xs);
    assert.equal(result.basis.tod, TOD_B);
    assert.equal(result.basis.basic, BASIC_B);
  });

  it("uses the row in effect on each hour's Pacific date", () => {
    for (let i = 0; i < xs.length; i++) {
      const { ymd, hour } = pacificParts(xs[i]);
      const period = todPeriodForPacific(ymd, hour);
      const tod = ymd < "2026-07-08" ? TOD_A : TOD_B;
      const basic = ymd < "2026-07-08" ? BASIC_A : BASIC_B;
      assert.ok(Math.abs(result.todValues[i] - 2 * tod[period]) < 1e-12, `tod ${ymd} ${hour}`);
      assert.ok(Math.abs(result.basicValues[i] - 2 * basic.rate) < 1e-12, `basic ${ymd} ${hour}`);
    }
  });

  it("switches at Pacific midnight, not UTC midnight", () => {
    const at = (iso) => xs.indexOf(new Date(iso).getTime() / 1000);
    // 2026-07-07 17:00 PDT (on-peak, old row) is 2026-07-08 00:00 UTC.
    assert.equal(result.todValues[at("2026-07-08T00:00:00Z")], 2 * 0.4);
    assert.equal(result.basicValues[at("2026-07-08T00:00:00Z")], 2 * 0.17);
    // 2026-07-07 23:00 PDT: last off-peak hour on the old row.
    assert.equal(result.todValues[at("2026-07-08T06:00:00Z")], 2 * 0.1);
    // 2026-07-08 00:00 PDT: first hour on the new row.
    assert.equal(result.todValues[at("2026-07-08T07:00:00Z")], 2 * 0.09);
    assert.equal(result.basicValues[at("2026-07-08T07:00:00Z")], 2 * 0.15);
    // 2026-07-08 17:00 PDT (on-peak, new row).
    assert.equal(result.todValues[at("2026-07-09T00:00:00Z")], 2 * 0.43);
  });

  it("leaves hours before the first row unpriced", () => {
    const early = estimatePlanCostSeries({
      hourlyKwh,
      todCatalog: [TOD_B],
      basicCatalog: [BASIC_B],
      start,
      end,
    });
    assert.equal(early.coverage.complete, false);
    assert.equal(early.coverage.missingRates, 24);
    assert.equal(early.todValues[0], null);
    assert.equal(early.todValues[24], 2 * 0.09);
  });
});
