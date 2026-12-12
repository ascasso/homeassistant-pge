/**
 * PGE's own Time of Day vs Basic comparison in the panel (fork issue 214).
 *
 * The websocket `tod` payload carries `tod_summary` (PGE's
 * `timeOfDaySummaryInfo`). Its `delta_basic_to_tod_amount` is positive when
 * Time of Day cost less than Basic over the bills PGE compared, negative when
 * Basic would have cost less. No live non-null sample exists yet, so these
 * payloads are constructed.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  officialTodSavingsCopy,
  officialTodSummary,
  reconcilePlanComparison,
} from "../../custom_components/pge_energy/frontend/data.js";

function summary(delta, extra = {}) {
  return {
    tod_summary: {
      basic_bill_amount: 410.5,
      tod_bill_amount: 398.25,
      delta_basic_to_tod_amount: delta,
      number_of_calculated_bills: 3,
      total_number_of_bills: 4,
      bills: [{ bill_date: "2026-11-04", basic_bill_amount: 130.5, tod_bill_amount: 128.75 }],
      ...extra,
    },
  };
}

const LOCAL = {
  todTotal: 90,
  basicTotal: 100,
  savings: 10,
  start: new Date("2026-11-01T07:00:00Z"),
  end: new Date("2026-12-01T08:00:00Z"),
  complete: true,
};

describe("officialTodSummary", () => {
  it("is null while PGE has no comparison", () => {
    assert.equal(officialTodSummary(null), null);
    assert.equal(officialTodSummary({}), null);
    assert.equal(officialTodSummary({ tod_summary: null }), null);
    assert.equal(officialTodSummary(summary(null)), null);
    assert.equal(officialTodSummary(summary("not a number")), null);
  });

  it("keeps the sign and the counts", () => {
    const official = officialTodSummary(summary(-7.5));
    assert.equal(official.savings, -7.5);
    assert.equal(official.basicTotal, 410.5);
    assert.equal(official.todTotal, 398.25);
    assert.equal(official.calculatedBills, 3);
    assert.equal(official.totalBills, 4);
    assert.equal(official.bills.length, 1);
    // PGE names bills by date only: no window to reconcile against.
    assert.equal(official.start, null);
    assert.equal(official.end, null);
  });

  it("drops counts that are not whole", () => {
    const official = officialTodSummary(summary(1, { number_of_calculated_bills: 2.5, total_number_of_bills: -1 }));
    assert.equal(official.calculatedBills, null);
    assert.equal(official.totalBills, null);
  });
});

describe("officialTodSavingsCopy", () => {
  const money = (n) => `$${n.toFixed(2)}`;

  it("words a positive delta as Time of Day savings", () => {
    const copy = officialTodSavingsCopy(officialTodSummary(summary(12.25)), { enrolled: true, money });
    assert.equal(copy.tone, "tod_cheaper");
    assert.equal(copy.headline, "Time of Day saved $12.25 vs Basic over 3 bills");
    assert.equal(
      copy.detail,
      "PGE's own figure, not a local estimate. The Basic cost is PGE's estimate. PGE compared 3 of 4 bills."
    );
  });

  it("words a negative delta as Basic being cheaper, never as negative savings", () => {
    const copy = officialTodSavingsCopy(officialTodSummary(summary(-7.5)), { enrolled: true, money });
    assert.equal(copy.tone, "basic_cheaper");
    assert.equal(copy.headline, "Basic would have cost $7.50 less over 3 bills");
    assert.ok(!copy.headline.includes("-"));
  });

  it("words an account not enrolled as what Time of Day would have done", () => {
    const saved = officialTodSavingsCopy(officialTodSummary(summary(5)), { enrolled: false, money });
    assert.equal(saved.headline, "Time of Day would have saved $5.00 vs Basic over 3 bills");
    assert.ok(saved.detail.includes("The Time of Day cost is PGE's estimate."));
    const cost = officialTodSavingsCopy(officialTodSummary(summary(-5)), { enrolled: false, money });
    assert.equal(cost.headline, "Time of Day would have cost $5.00 more than Basic over 3 bills");
  });

  it("handles zero, one bill, and an unknown count", () => {
    assert.equal(
      officialTodSavingsCopy(officialTodSummary(summary(0)), { money }).headline,
      "Time of Day and Basic cost the same over 3 bills"
    );
    assert.equal(
      officialTodSavingsCopy(officialTodSummary(summary(2, { number_of_calculated_bills: 1 })), { money }).headline,
      "Time of Day saved $2.00 vs Basic over 1 bill"
    );
    assert.equal(
      officialTodSavingsCopy(officialTodSummary(summary(2, { number_of_calculated_bills: null })), { money }).headline,
      "Time of Day saved $2.00 vs Basic over the bills PGE compared"
    );
  });

  it("is null without a summary", () => {
    assert.equal(officialTodSavingsCopy(null), null);
    assert.equal(officialTodSavingsCopy(officialTodSummary({ tod_summary: null })), null);
  });
});

describe("reconcilePlanComparison with PGE's summary", () => {
  it("has no official data while PGE has no comparison", () => {
    const result = reconcilePlanComparison({ local: LOCAL, official: officialTodSummary({ tod_summary: null }) });
    assert.equal(result.status, "not_comparable");
    assert.equal(result.diagnostics.reason, "no_official_data");
    assert.equal(result.localSavings, 10);
  });

  it("never matches PGE's bills against a local window", () => {
    for (const delta of [10, -10]) {
      const result = reconcilePlanComparison({ local: LOCAL, official: officialTodSummary(summary(delta)) });
      assert.equal(result.status, "not_comparable");
      assert.equal(result.diagnostics.reason, "period_mismatch");
      assert.equal(result.diagnostics.official_bills, 3);
      assert.equal(result.officialSavings, delta);
    }
  });

  it("matches and flags a sign disagreement when the windows are the same Pacific days", () => {
    const window = { start: LOCAL.start, end: LOCAL.end };
    const matched = reconcilePlanComparison({ local: LOCAL, official: { savings: 10.4, ...window } });
    assert.equal(matched.status, "matched");
    const mismatch = reconcilePlanComparison({ local: LOCAL, official: { savings: -10, ...window } });
    assert.equal(mismatch.status, "mismatch");
    assert.equal(mismatch.diagnostics.signDisagree, true);
  });

  it("is not comparable without a complete local estimate", () => {
    const result = reconcilePlanComparison({
      local: { ...LOCAL, complete: false },
      official: officialTodSummary(summary(1)),
    });
    assert.equal(result.diagnostics.reason, "local_incomplete");
  });
});
