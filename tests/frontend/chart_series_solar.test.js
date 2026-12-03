/**
 * Solar profiles and the duck-curve charts. No new fetch.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { pacificMidnightUtc, publishedDataEnd } from "../../custom_components/pge_energy/frontend/data.js";
import {
  duckHourProfiles,
  duckMonthBars,
  hasExport,
} from "../../custom_components/pge_energy/frontend/chart-series.js";
import { renderSolarCharts } from "../../custom_components/pge_energy/frontend/chart-gallery.js";

function atHour(ymd, hour) {
  return Math.floor(pacificMidnightUtc(ymd).getTime() / 1000) + hour * 3600;
}

describe("solar series", () => {
  it("duckHourProfiles keeps return in its own array", () => {
    const profiles = duckHourProfiles([
      { ts: atHour("2026-01-05", 14), kwh: 2, returned: 1 },
    ]);
    assert.equal(profiles.consumption[14], 2);
    assert.equal(profiles.returned[14], 1);
    assert.notEqual(profiles.consumption, profiles.returned);
  });

  it("hasExport is false when every return value is 0 or null", () => {
    assert.equal(hasExport([{ returned: 0 }, { returned: null }]), false);
    assert.equal(hasExport([{ returned: 0.2 }]), true);
  });
});

/** Panel stub for the duck curves: figure hosts, a recorder answer per role, and mount capture. */
function solarPanel(prefix, { returned, hidden }) {
  const figures = {};
  const hosts = {};
  for (const id of ["chart-duck", "chart-duck-months"]) {
    const figure = {
      hidden,
      removeAttribute(name) { if (name === "hidden") this.hidden = false; },
      setAttribute(name) { if (name === "hidden") this.hidden = true; },
    };
    figures[id] = figure;
    hosts[id] = {
      classList: { add() {}, remove() {} },
      setAttribute() {},
      removeAttribute() {},
      closest: (selector) => (selector === "figure" ? figure : null),
    };
  }
  // Two published hours a day before the published end: inside both the 28-day and 12-month windows.
  const at = publishedDataEnd().getTime() - 26 * 3600 * 1000;
  const rows = (value) => [
    { start: at, change: value, sum: value, mean: value, state: value },
    { start: at + 3600 * 1000, change: value, sum: value * 2, mean: value, state: value },
  ];
  const answers = {
    [`${prefix}:consumption`]: rows(2),
    [`${prefix}:return`]: rows(returned),
    [`${prefix}:cost`]: rows(0.3),
    [`${prefix}:compensation`]: rows(0.1),
  };
  const read = [];
  const mounted = [];
  const panel = {
    _activeEntryId: "a",
    _galleryRenderGen: 1,
    _chartFactories: new Map(),
    _pendingMounts: new Map(),
    _charts: [],
    _lazyObserver: null,
    _mountDeferred: async (record) => mounted.push(record.id),
    _account: {
      statistic_ids: {
        consumption: `${prefix}:consumption`,
        return: `${prefix}:return`,
        cost: `${prefix}:cost`,
        compensation: `${prefix}:compensation`,
      },
    },
    _hass: {
      callWS: async (msg) => {
        const id = msg.statistic_ids[0];
        read.push(id);
        return { [id]: answers[id] || [] };
      },
    },
    shadowRoot: { getElementById: (id) => hosts[id] ?? null, querySelectorAll: () => [] },
  };
  return { panel, figures, mounted, read };
}

/** The real series helpers, recording what the chart code passes them. */
function spyFns() {
  const seen = { profiles: [], months: [] };
  return {
    seen,
    fns: {
      hasExport,
      duckHourProfiles: (samples) => { seen.profiles.push(samples); return duckHourProfiles(samples); },
      duckMonthBars: (samples) => { seen.months.push(samples); return duckMonthBars(samples); },
    },
  };
}

describe("renderSolarCharts", () => {
  it("mounts both duck curves from import, export, cost, and compensation when the account exports", async () => {
    const { panel, figures, mounted, read } = solarPanel("solar-export", { returned: 1, hidden: true });
    const { fns, seen } = spyFns();
    await renderSolarCharts(panel, fns);
    assert.deepEqual(mounted, ["chart-duck", "chart-duck-months"]);
    assert.equal(figures["chart-duck"].hidden, false);
    assert.equal(figures["chart-duck-months"].hidden, false);
    assert.deepEqual(
      [...new Set(read)].sort(),
      ["solar-export:compensation", "solar-export:consumption", "solar-export:cost", "solar-export:return"],
    );
    assert.equal(seen.profiles.length, 1);
    assert.deepEqual(seen.profiles[0].map((row) => [row.kwh, row.returned]), [[2, 1], [2, 1]]);
    assert.equal(seen.months.length, 1);
    assert.deepEqual(
      seen.months[0].map((row) => [row.kwh, row.returned, row.cost, row.compensation]),
      [[2, 1, 0.3, 0.1], [2, 1, 0.3, 0.1]],
    );
  });

  it("hides both duck curves and mounts nothing when the account never exported", async () => {
    const { panel, figures, mounted } = solarPanel("solar-none", { returned: 0, hidden: false });
    const { fns, seen } = spyFns();
    await renderSolarCharts(panel, fns);
    assert.deepEqual(mounted, []);
    assert.equal(figures["chart-duck"].hidden, true);
    assert.equal(figures["chart-duck-months"].hidden, true);
    assert.equal(seen.profiles.length, 0);
    assert.equal(seen.months.length, 0);
  });
});
