/**
 * The bill PDF sits behind Home Assistant login (fork issue 2). The panel opens
 * it through a short-lived signed URL, never through a plain link.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import { createBillPdfOpener } from "../../custom_components/pge_energy/frontend/data.js";

const PATH = "/api/pge_energy/bill_pdf/entry1/2026-07-13_detailed.pdf";
const PANEL = readFileSync(
  new URL("../../custom_components/pge_energy/frontend/pge-panel.js", import.meta.url),
  "utf8",
);

/** Opener with a fake websocket, a fake window.open, and a clock the test moves. */
function harness({ answer, tab = { opener: {} } } = {}) {
  const state = { calls: [], opened: [], clock: 1_000_000, signed: 0, tab };
  const opener = createBillPdfOpener({
    callWS: async (msg) => {
      state.calls.push(msg);
      state.signed += 1;
      if (answer) return answer(msg, state);
      return { url: `${PATH}?authSig=sig${state.signed}`, expires_in: 60 };
    },
    open: (url) => {
      state.opened.push(url);
      return typeof state.tab === "function" ? state.tab() : state.tab;
    },
    resolveUrl: (path) => `https://ha.example${path}`,
    now: () => state.clock,
  });
  return { opener, state };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

describe("createBillPdfOpener", () => {
  it("signs this entry's PDF on demand and opens the result", async () => {
    const { opener, state } = harness();
    const result = await opener.open("entry1");
    assert.deepEqual(state.calls, [{ type: "pge_energy/bill_pdf/sign", entry_id: "entry1" }]);
    assert.deepEqual(state.opened, [`https://ha.example${PATH}?authSig=sig1`]);
    assert.deepEqual(result, { url: `https://ha.example${PATH}?authSig=sig1`, expiresIn: 60, opened: true });
    assert.equal(state.tab.opener, null);
  });

  it("opens a prepared URL inside the click, before anything is awaited", async () => {
    const { opener, state } = harness();
    opener.prepare("entry1");
    opener.prepare("entry1"); // a second hint while signing adds no request
    await settle();
    assert.equal(state.calls.length, 1);
    assert.deepEqual(state.opened, []);

    state.clock += 20_000;
    const pending = opener.open("entry1");
    // window.open already ran synchronously, with no new websocket request.
    assert.deepEqual(state.opened, [`https://ha.example${PATH}?authSig=sig1`]);
    assert.equal(state.calls.length, 1);
    assert.deepEqual(await pending, {
      url: `https://ha.example${PATH}?authSig=sig1`,
      expiresIn: 40,
      opened: true,
    });
  });

  it("uses a signed URL for one open only", async () => {
    const { opener, state } = harness();
    opener.prepare("entry1");
    await settle();
    await opener.open("entry1");
    await opener.open("entry1");
    assert.deepEqual(state.opened, [
      `https://ha.example${PATH}?authSig=sig1`,
      `https://ha.example${PATH}?authSig=sig2`,
    ]);
  });

  it("signs again when the prepared URL is about to expire or is for another entry", async () => {
    const { opener, state } = harness();
    opener.prepare("entry1");
    await settle();
    state.clock += 50_000; // 10 seconds left: too close to hand to a new tab
    await opener.open("entry1");
    assert.deepEqual(state.opened, [`https://ha.example${PATH}?authSig=sig2`]);

    opener.prepare("entry1");
    await settle();
    await opener.open("entry2");
    assert.deepEqual(state.calls.at(-1), { type: "pge_energy/bill_pdf/sign", entry_id: "entry2" });
    assert.equal(state.opened.length, 2);
  });

  it("reports a blocked tab so the caller can show the link", async () => {
    const { opener } = harness({ tab: null });
    const result = await opener.open("entry1");
    assert.equal(result.opened, false);
    assert.equal(result.url, `https://ha.example${PATH}?authSig=sig1`);
    assert.equal(result.expiresIn, 60);
  });

  it("treats a throwing window.open as a blocked tab", async () => {
    const { opener } = harness({
      answer: () => ({ url: `${PATH}?authSig=x` }),
      tab: () => {
        throw new Error("blocked");
      },
    });
    const result = await opener.open("entry1");
    assert.equal(result.opened, false);
    assert.equal(result.expiresIn, 30);
  });

  it("opens nothing when the answer is not a bill PDF path", async () => {
    for (const url of [undefined, "", "https://evil.example/x.pdf", "/local/pge_energy/k/bills/x.pdf", 42]) {
      const { opener, state } = harness({ answer: () => ({ url, expires_in: 60 }) });
      await assert.rejects(opener.open("entry1"), /No signed bill PDF URL/);
      assert.deepEqual(state.opened, []);
    }
  });

  it("passes a websocket error on, opens nothing, and can be retried", async () => {
    let fail = true;
    const { opener, state } = harness({
      answer: (_msg, s) => {
        if (fail) throw new Error("unauthorized");
        return { url: `${PATH}?authSig=sig${s.signed}`, expires_in: 60 };
      },
    });
    opener.prepare("entry1"); // a failed warm-up is silent
    await settle();
    await assert.rejects(opener.open("entry1"), /unauthorized/);
    assert.deepEqual(state.opened, []);
    fail = false;
    assert.equal((await opener.open("entry1")).opened, true);
  });
});

describe("panel bill PDF button", () => {
  const header = PANEL.slice(PANEL.indexOf("_renderBillPdfHeader() {"), PANEL.indexOf("_billPdfOpenerInstance() {"));
  const openStart = PANEL.indexOf("async _openBillPdf(button) {");
  const openBody = PANEL.slice(openStart, PANEL.indexOf("\n  }\n", openStart));

  it("renders a button, not a link to the stored path", () => {
    assert.match(header, /<button type="button" class="button" data-bill-pdf-open>View bill PDF<\/button>/);
    assert.doesNotMatch(header, /href=/);
    assert.doesNotMatch(header, /_escape\(pdf\.url\)/);
  });

  it("starts the open before the first await of the click handler", () => {
    const open = openBody.indexOf("this._billPdfOpenerInstance().open(entryId)");
    assert.ok(open > 0);
    assert.ok(open < openBody.indexOf("await "));
    assert.match(PANEL, /this\._bindBillPdfOpen\(\);/);
    assert.match(PANEL, /callWS: \(msg\) => this\._hass\.callWS\(msg\)/);
  });

  it("holds no /local/ link", () => {
    assert.doesNotMatch(PANEL, /\/local\//);
  });
});
