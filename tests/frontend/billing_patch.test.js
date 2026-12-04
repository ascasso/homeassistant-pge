/**
 * Billing header and in-place patching (fork issue 51). The bill PDF header is
 * the button plus the statement date. A Home Assistant state push with no change
 * must not rewrite any Billing region, or open <details> collapse (0.12.4).
 */
import assert from "node:assert/strict";
import { before, describe, it } from "node:test";

let Panel;
before(async () => {
  globalThis.HTMLElement ??= class {};
  globalThis.customElements = {
    get: () => undefined,
    define: (_name, cls) => { Panel = cls; },
  };
  await import("../../custom_components/pge_energy/frontend/pge-panel.js");
});

const PDF = {
  bill_date: "2026-11-14",
  form: "detailed",
  path: "pge_energy/acct/bills/2026-11-14_detailed.pdf",
  url: "/api/pge_energy/bill_pdf/entry1/2026-11-14_detailed.pdf",
};

/** A DOM region that counts innerHTML writes. */
function region(html = "") {
  const el = { writes: 0 };
  Object.defineProperty(el, "innerHTML", {
    get: () => html,
    set: (value) => { html = value; el.writes += 1; },
  });
  return el;
}

/** Panel instance without a constructor; `account` becomes the active account. */
function panelWith({ account = null, ...fields } = {}) {
  return Object.assign(Object.create(Panel.prototype), {
    _accounts: account ? [{ entry_id: "entry1", ...account }] : [],
    _activeEntryId: "entry1",
    _billingSummarySig: "",
    _billingPdfHeaderSig: "",
    ...fields,
  });
}

/**
 * Billing tab stub: `billing` and `programs` always exist; the inner regions
 * exist only once the full render wrote markup that holds their id, the way
 * the browser parses innerHTML.
 */
function billingRoot() {
  const billing = region();
  const programs = region();
  const inner = { "billing-summary": region(), "billing-pdf-header": region() };
  const shadowRoot = {
    getElementById: (id) => {
      if (id === "billing") return billing;
      if (id === "programs") return programs;
      if (inner[id] && billing.innerHTML.includes(`id="${id}"`)) return inner[id];
      return null;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  return { shadowRoot, billing, inner };
}

function billingPanel(pdf) {
  const { shadowRoot, billing, inner } = billingRoot();
  const panel = panelWith({
    shadowRoot,
    _hass: { states: { "sensor.amount_due": { state: "42.5", attributes: {} } } },
    account: { entity_ids: { amount_due: "sensor.amount_due" }, options: {}, bill_pdf: pdf },
    _renderProgramsCard() {},
    _bindPersistentDetails() {},
    _disposeHostCharts() {},
  });
  return { panel, billing, inner };
}

describe("bill PDF header", () => {
  it("shows the button and the statement date when a PDF file is stored", () => {
    const html = panelWith({ account: { bill_pdf: PDF } })._renderBillPdfHeader();
    assert.match(html, /<button type="button" class="button" data-bill-pdf-open>View bill PDF<\/button>/);
    assert.match(html, /Statement of 2026-11-14/);
    assert.doesNotMatch(html, /href=/);
  });

  it("shows nothing without a stored file", () => {
    for (const bill_pdf of [undefined, {}, { bill_date: "2026-11-14", form: "detailed" }]) {
      assert.equal(panelWith({ account: { bill_pdf } })._renderBillPdfHeader(), "");
    }
    assert.equal(panelWith()._renderBillPdfHeader(), "");
  });

  it("keeps the button when the payload has no usable date", () => {
    const html = panelWith({ account: { bill_pdf: { ...PDF, bill_date: "" } } })._renderBillPdfHeader();
    assert.match(html, /data-bill-pdf-open/);
    assert.doesNotMatch(html, /Statement of/);
  });
});

describe("_patchBillingText", () => {
  it("full render first, then an unchanged push rewrites no region", () => {
    const { panel, billing, inner } = billingPanel(PDF);
    assert.equal(panel._renderBillingPrograms(false), true);
    assert.equal(billing.writes, 1);
    assert.doesNotMatch(billing.innerHTML, /billing-pdf-details/);
    assert.match(billing.innerHTML, /Statement of 2026-11-14/);

    assert.equal(panel._renderBillingPrograms(false), false);
    assert.equal(billing.writes, 1);
    assert.equal(inner["billing-summary"].writes, 0);
    assert.equal(inner["billing-pdf-header"].writes, 0);
  });

  it("returns true and leaves each region alone when nothing changed", () => {
    const { panel, inner } = billingPanel(PDF);
    panel._renderBillingPrograms(false);
    const summary = panel._billingSummarySig;
    assert.equal(panel._patchBillingText(summary), true);
    assert.equal(inner["billing-summary"].writes, 0);
    assert.equal(inner["billing-pdf-header"].writes, 0);
  });

  it("rewrites only the region whose value changed", () => {
    const { panel, inner } = billingPanel(PDF);
    panel._renderBillingPrograms(false);

    panel._account.bill_pdf = { ...PDF, bill_date: "2026-12-14" };
    assert.equal(panel._patchBillingText(panel._billingSummarySig), true);
    assert.equal(inner["billing-pdf-header"].writes, 1);
    assert.match(inner["billing-pdf-header"].innerHTML, /Statement of 2026-12-14/);
    assert.equal(inner["billing-summary"].writes, 0);

    panel._hass = { states: { "sensor.amount_due": { state: "50", attributes: {} } } };
    assert.equal(panel._renderBillingPrograms(false), false);
    assert.equal(inner["billing-summary"].writes, 1);
    assert.equal(inner["billing-pdf-header"].writes, 1);

    panel._account.bill_pdf = {};
    assert.equal(panel._patchBillingText(panel._billingSummarySig), true);
    assert.equal(inner["billing-pdf-header"].writes, 2);
    assert.equal(inner["billing-pdf-header"].innerHTML, "");
    assert.equal(inner["billing-summary"].writes, 1);
  });

  it("asks for a full render while the regions are not on the page", () => {
    const { panel, inner } = billingPanel(PDF);
    assert.equal(panel._patchBillingText("<p>x</p>"), false);
    assert.equal(inner["billing-summary"].writes, 0);
    assert.equal(inner["billing-pdf-header"].writes, 0);
  });
});
