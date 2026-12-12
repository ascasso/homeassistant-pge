/**
 * Time of Day hub render against the `tod` websocket payload (issue 50).
 *
 * The tariff auto-update is gone: `tariff_status` is no longer sent, the
 * bundled catalog rows arrive in `catalogs` with `{url, title, verified_on}`
 * sources, and rate sources read "catalog". The panel must also keep working
 * with the payload an older backend sends.
 */
import assert from "node:assert/strict";
import { before, describe, it } from "node:test";

let Panel;
before(async () => {
  globalThis.HTMLElement ??= class {};
  globalThis.requestAnimationFrame = (callback) => {
    queueMicrotask(callback);
    return 0;
  };
  globalThis.customElements = {
    get: () => undefined,
    define: (_name, cls) => { Panel = cls; },
  };
  await import("../../custom_components/pge_energy/frontend/pge-panel.js");
});

const HOUR_S = 3600;
// 2026-07-07 00:00 PDT through 2026-07-09 00:00 PDT (crosses the 2026-07-08 row).
const START = new Date("2026-07-07T07:00:00Z");
const END = new Date("2026-07-09T07:00:00Z");

function hourlySeries(value) {
  const xs = [];
  const values = [];
  for (let t = START.getTime() / 1000; t < END.getTime() / 1000; t += HOUR_S) {
    xs.push(t);
    values.push(value);
  }
  return { xs, values };
}

function usageStub() {
  const kwhSeries = hourlySeries(1);
  const costSeries = hourlySeries(0.15);
  return async () => ({
    kwh: { off_peak: 26, mid_peak: 16, on_peak: 6 },
    cost: { off_peak: 3.9, mid_peak: 2.4, on_peak: 0.9 },
    kwhSeries,
    costSeries,
    hasCost: true,
    window: { start: START, end: END, capped: false },
  });
}

function newCatalogs() {
  return {
    tod: [
      {
        effective_from: "2026-04-01",
        off_peak: 0.0901,
        mid_peak: 0.1689,
        on_peak: 0.4365,
        source: {
          url: "https://assets.ctfassets.net/example/Update_04_01_26.pdf",
          title: "PGE April 1 <b>tariff</b> & \"update\"",
          verified_on: "2026-08-16",
        },
      },
      {
        effective_from: "2026-07-08",
        off_peak: 0.0893,
        mid_peak: 0.167,
        on_peak: 0.4313,
        source: { url: "javascript:alert(1)", title: "", verified_on: "2026-12-01" },
      },
    ],
    basic: [
      {
        effective_from: "2026-04-01",
        base_rate: 0.11945,
        schedule_125: 0.05685,
        rate: 0.1763,
        source: {
          url: "https://assets.ctfassets.net/example/2026-4-1-standard-service-schedules.pdf",
          title: "April standard-service price summary",
          verified_on: "2026-08-16",
        },
      },
      {
        effective_from: "2026-07-08",
        base_rate: 0.11289,
        schedule_125: 0.05619,
        rate: 0.16908,
        source: {
          url: "https://www.portlandgeneral.com/time-of-day",
          title: null,
          verified_on: "2026-12-01",
        },
      },
    ],
  };
}

/** The `tod` payload after issue 50. */
function newPayload() {
  return {
    period: "off_peak",
    is_holiday: false,
    is_weekend: false,
    next_transition_at: null,
    rate_source: "catalog",
    rates: { off_peak: 0.0893, mid_peak: 0.167, on_peak: 0.4313 },
    sources: { off_peak: "catalog", mid_peak: "catalog", on_peak: "catalog" },
    basic_rate: 0.16908,
    basic_rate_source: "catalog",
    savings_total: null,
    savings_source: null,
    tod_summary: null,
    enrolled: false,
    catalogs: newCatalogs(),
    basic_comparison_rate: 0.16908,
    basic_comparison_source: "catalog",
    basic_comparison_effective_from: "2026-07-08",
    basic_comparison_component_basis: null,
    basic_comparison_exclusions: null,
    override_rates: {},
    override_scope: null,
  };
}

/** The `tod` payload an older backend (tariff updater) sends. */
function oldPayload() {
  const catalogs = newCatalogs();
  for (const row of [...catalogs.tod, ...catalogs.basic]) {
    row.source = {
      url: "https://www.portlandgeneral.com/time-of-day",
      title: "PGE Time of Day pricing page",
      effective_date: row.effective_from,
      observed_at: "2026-08-16T00:00:00Z",
      sha256: "0123456789abcdef...",
      parser_version: 1,
    };
  }
  return {
    ...newPayload(),
    rate_source: "default",
    sources: { off_peak: "default", mid_peak: "default", on_peak: "default" },
    basic_rate: null,
    basic_rate_source: null,
    catalogs,
    tariff_status: {
      last_attempt: "2026-12-01T08:00:00+00:00",
      last_success: "2026-12-01T08:00:00+00:00",
      next_check: null,
      is_stale: false,
      last_error: null,
    },
  };
}

function panelWith(tod) {
  return Object.assign(Object.create(Panel.prototype), {
    _todRenderGen: 0,
    _charts: [],
    _activeEntryId: "a",
    _accounts: [{
      entry_id: "a",
      tod,
      entity_ids: {},
      statistic_ids: { consumption: "pge_energy:x_consumption", cost: "pge_energy:x_cost" },
    }],
    _todUsageByPeriod: usageStub(),
    _ensureTodRangeKey() {},
    _todRangeControlsHtml: () => "",
    _todWeekGrid: () => "",
    _todHolidayNote: () => "",
    _todGalleryHtml: () => "",
    _bindTodRange() {},
    _softGallery: async () => {},
  });
}

async function render(tod, method) {
  const panel = panelWith(tod);
  const el = { innerHTML: "", querySelectorAll: () => [] };
  await panel[method](el, 0);
  return el.innerHTML;
}

/** The markup of the Rates used block, or "" when absent. */
function ratesBlock(html) {
  const start = html.indexOf('<details class="tod-rates-used"');
  if (start < 0) return "";
  return html.slice(start, html.indexOf("</details>", start));
}

for (const method of ["_renderTodBodyMain"]) {
  describe(`${method} with the tod payload`, () => {
    it("renders the issue 50 payload with the bundled-rates label and Rates used rows", async () => {
      const html = await render(newPayload(), method);
      assert.match(html, /<h2>Time of Day<\/h2>/);
      assert.ok(!html.includes("Catalog:"), "no tariff status title");
      assert.ok(!html.includes("tariff-status-block"));
      assert.ok(html.includes("Live rate: PGE rates (bundled)"));
      // The Basic comparison source goes through the labels, not shown raw.
      assert.ok(html.includes("Basic: PGE rates (bundled)"));
      assert.ok(!html.includes("Basic (PGE rates"));
      assert.ok(!html.includes("Basic (catalog)"));
      // The dual-source estimate ran (catalogs present, coverage complete).
      assert.ok(html.includes("How this was calculated"));

      const block = ratesBlock(html);
      assert.ok(block, "Rates used block present");
      assert.ok(block.includes('data-persist="tod_rates_used"'));
      assert.ok(block.includes('<span class="rollup-title">Rates used</span>'));
      assert.ok(block.includes("Newest effective 2026-07-08"));
      // Newest row first: 2026-07-08 with its TOD and Basic cents.
      assert.ok(block.indexOf("<td>2026-07-08</td>") < block.indexOf("<td>2026-04-01</td>"));
      for (const cents of ["8.93", "16.7", "43.13", "16.91", "9.01", "16.89", "43.65", "17.63"]) {
        assert.ok(block.includes(`<td class="num">${cents}</td>`), `cell ${cents}`);
      }
      // Source titles are escaped; a non-http URL is never a link.
      assert.ok(block.includes("PGE April 1 &lt;b&gt;tariff&lt;/b&gt; &amp; &quot;update&quot;"));
      assert.ok(!block.includes("<b>tariff</b>"));
      assert.ok(!block.includes("javascript:"));
      assert.ok(block.includes(", checked 2026-08-16"));
      // A source with no title falls back to the host.
      assert.ok(
        block.includes(
          '<a href="https://www.portlandgeneral.com/time-of-day" target="_blank" rel="noopener noreferrer">www.portlandgeneral.com</a>, checked 2026-12-01'
        )
      );
      assert.ok(block.includes("Rates ship with integration releases."));
      assert.ok(block.includes("set them in Configure, Sync settings."));
    });

    it("still renders the payload of an older backend", async () => {
      const html = await render(oldPayload(), method);
      assert.match(html, /<h2>Time of Day<\/h2>/);
      assert.ok(!html.includes("Catalog:"));
      assert.ok(html.includes("Live rate: offline defaults"));
      assert.ok(html.includes("How this was calculated"));
      const block = ratesBlock(html);
      assert.ok(block, "Rates used block present");
      assert.ok(block.includes("<td>2026-07-08</td>"));
      assert.ok(block.includes(">PGE Time of Day pricing page</a>"));
      assert.ok(!block.includes("checked"), "no verified_on in the old source shape");
      assert.ok(!block.includes("sha256") && !block.includes("0123456789abcdef"));
    });

    it("hides Rates used and falls back when catalogs are missing", async () => {
      const tod = newPayload();
      delete tod.catalogs;
      const html = await render(tod, method);
      assert.match(html, /<h2>Time of Day<\/h2>/);
      assert.ok(html.includes("Live rate: PGE rates (bundled)"));
      assert.ok(!html.includes("tod-rates-used"));
      assert.ok(!html.includes("Rates used"));
      // The legacy rate-card comparison still renders.
      assert.ok(html.includes("If enrolled in Time of Day (local estimate)"));
    });

    it("hides Rates used when catalogs are empty", async () => {
      const tod = newPayload();
      tod.catalogs = { tod: [], basic: [] };
      const html = await render(tod, method);
      assert.match(html, /<h2>Time of Day<\/h2>/);
      assert.ok(!html.includes("tod-rates-used"));
    });

    /** The PGE official comparison card, or "" when absent (fork issue 214). */
    function officialCard(html) {
      const start = html.indexOf('<div class="tod-counterfactual official"');
      if (start < 0) return "";
      return html.slice(start, html.indexOf("</div>\n        </div>", start));
    }

    function withSummary(delta, enrolled) {
      return {
        ...newPayload(),
        enrolled,
        savings_total: delta,
        savings_source: "pge_tod_summary",
        tod_summary: {
          basic_bill_amount: 410.5,
          tod_bill_amount: 398.25,
          delta_basic_to_tod_amount: delta,
          number_of_calculated_bills: 3,
          total_number_of_bills: 3,
          bills: [],
        },
      };
    }

    it("shows no official card while PGE has no comparison", async () => {
      const html = await render(newPayload(), method);
      assert.equal(officialCard(html), "");
      assert.ok(!html.includes("PGE TOD vs Basic savings"));
      // The local estimate hero stays, and says PGE has nothing to compare yet.
      assert.ok(html.includes("How this was calculated"));
      assert.ok(html.includes("PGE has no official comparison for this account yet"));
    });

    it("states a positive delta as Time of Day savings", async () => {
      const html = await render(withSummary(12.25, true), method);
      const card = officialCard(html);
      assert.ok(card.includes("PGE TOD vs Basic savings"));
      assert.ok(card.includes("Time of Day saved $12.25 vs Basic over 3 bills."), card);
      assert.ok(card.includes("PGE's own figure, not a local estimate. The Basic cost is PGE's estimate."), card);
      assert.ok(card.includes('data-tone="tod_cheaper"'));
      // The local hero is still there below it, and does not pretend to match.
      assert.ok(html.indexOf("PGE TOD vs Basic savings") < html.indexOf("How this was calculated"));
      assert.ok(html.includes("covers 3 bills, not this window"));
    });

    it("states a negative delta as Basic being cheaper", async () => {
      const html = await render(withSummary(-7.5, true), method);
      const card = officialCard(html);
      assert.ok(card.includes("Basic would have cost $7.50 less over 3 bills."), card);
      assert.ok(card.includes('data-tone="basic_cheaper"'));
      assert.ok(!card.includes("saved"));
    });

    it("words an account not enrolled as what Time of Day would have done", async () => {
      const saved = officialCard(await render(withSummary(5, false), method));
      assert.ok(saved.includes("Time of Day would have saved $5.00 vs Basic over 3 bills."), saved);
      const cost = officialCard(await render(withSummary(-5, false), method));
      assert.ok(cost.includes("Time of Day would have cost $5.00 more than Basic over 3 bills."), cost);
    });
  });
}
