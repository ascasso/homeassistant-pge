/**
 * The dual Time of Day hero (`_todCompareHtmlDual`, fork issue 199) compares
 * the local TOD estimate with the local Basic estimate, enrolled or not. Its
 * copy must say Basic, never "billed energy" (that wording belongs to the
 * no-catalog fallback `_todCompareHtml`, which really compares billed energy).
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

function heroHtml({ enrolled, localTodTotal, localBasicTotal }) {
  const panel = Object.assign(Object.create(Panel.prototype), {
    _detailsOpenAttr: () => "",
  });
  return panel._todCompareHtmlDual({
    enrolled,
    localTodTotal,
    localBasicTotal,
    // The panel computes savings as Basic minus TOD.
    localSavings: localBasicTotal - localTodTotal,
    reconciled: null,
    flatRateDiag: null,
    tod: { rates: { off_peak: 0.09, mid_peak: 0.17, on_peak: 0.44 } },
    sourceLabel: "PGE rates (bundled)",
    windowLabel: "2026-07-07 - 2026-07-08",
    basicComparisonRate: 0.169,
    basicComparisonSource: "catalog",
  });
}

function visibleText(html) {
  return html.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ");
}

describe("dual Time of Day hero copy, not enrolled", () => {
  const cases = [
    { name: "about the same", tod: 10, basic: 10.004, verdict: "About the same as the Basic rate card" },
    { name: "would save", tod: 8, basic: 10, verdict: "Would save about $2.00" },
    { name: "would cost more", tod: 12, basic: 10, verdict: "Would cost about $2.00 more" },
  ];
  for (const c of cases) {
    it(`names Basic and not billed energy when ${c.name}`, () => {
      const html = heroHtml({ enrolled: false, localTodTotal: c.tod, localBasicTotal: c.basic });
      const text = visibleText(html);
      assert.ok(text.includes(c.verdict), `verdict "${c.verdict}" in: ${text}`);
      assert.ok(!/billed energy/i.test(html), "no 'billed energy' anywhere in the hero");
      assert.ok(text.includes("Versus the Basic rate card (2026-07-07 - 2026-07-08), not a full bill."));
      assert.ok(text.includes("Basic estimate"));
    });
  }

  it("keeps the enrolled copy on the same Basic wording", () => {
    const html = heroHtml({ enrolled: true, localTodTotal: 10, localBasicTotal: 10 });
    const text = visibleText(html);
    assert.ok(text.includes("About the same as the Basic rate card"));
    assert.ok(text.includes("Versus the Basic rate card (2026-07-07 - 2026-07-08), not a full bill."));
    assert.ok(!/billed energy/i.test(html));
  });
});
