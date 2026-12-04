import assert from "node:assert/strict";
import { before, it } from "node:test";
import { invalidateStatsCache } from "../../custom_components/pge_energy/frontend/data.js";

let Panel;
before(async () => {
  globalThis.HTMLElement ??= class {};
  globalThis.customElements = {
    get: () => undefined,
    define: (_name, cls) => { Panel = cls; },
  };
  await import("../../custom_components/pge_energy/frontend/pge-panel.js");
});

function kpiPanel(callWS) {
  const el = {
    innerHTML: "", childElementCount: 0, attrs: new Map(),
    querySelectorAll: () => [],
    setAttribute(name, value) { this.attrs.set(name, value); },
    removeAttribute(name) { this.attrs.delete(name); },
  };
  const panel = Object.assign(Object.create(Panel.prototype), {
    _fetchCache: new Map(), _galleryRenderGen: 1, _activeEntryId: "a", _kpiSig: "",
    shadowRoot: { getElementById: (id) => id === "kpis" ? el : null },
    _accounts: [{
      entry_id: "a",
      entity_ids: { amount_due: "sensor.due", yesterday_energy: "sensor.yesterday" },
      statistic_ids: { consumption: "c", cost: "k", compensation: "comp" },
    }],
    _hass: {
      states: {
        "sensor.due": { state: "42.5" },
        "sensor.yesterday": { state: "18.25" },
      },
      callWS,
    },
  });
  return { panel, el };
}
function weekImport(html) {
  const match = html.match(/<span class="group">This week<\/span>Import<\/div><div class="value">([^<]*)<\/div>/);
  assert.ok(match, "completed week import tile exists");
  return match[1];
}

it("entity-only paint makes no recorder requests and announces busy correctly", async () => {
  let calls = 0;
  const { panel, el } = kpiPanel(async () => { calls += 1; return {}; });
  await panel._renderKpis({ recorder: false });
  assert.equal(calls, 0);
  assert.match(el.innerHTML, /42[.,]50/);
  assert.match(el.innerHTML, /18[.,]25 kWh/);
  assert.equal((el.innerHTML.match(/class="kpi-pending"/g) || []).length, 6);
  assert.equal(el.attrs.get("aria-busy"), "true");
});

it("recorder completion replaces pending with missing values, not zero", async () => {
  let calls = 0;
  const { panel, el } = kpiPanel(async () => { calls += 1; return {}; });
  await panel._renderKpis({ recorder: false });
  el.childElementCount = 1;
  await panel._renderKpis();
  assert.ok(calls > 0);
  assert.doesNotMatch(el.innerHTML, /kpi-pending/);
  assert.equal(el.attrs.has("aria-busy"), false);
  assert.equal(weekImport(el.innerHTML), "—");
});

it("a recorded zero stays zero", async () => {
  const { panel, el } = kpiPanel(async (msg) => ({
    [msg.statistic_ids[0]]: [{ start: Date.parse(msg.start_time), change: 0, sum: 0 }],
  }));
  await panel._renderKpis();
  assert.match(weekImport(el.innerHTML), /^0(?:[.,]0{1,2})? kWh$/);
});

it("phase 1 paints before a pending hero and phase 2 waits", async () => {
  let finish;
  const gate = new Promise((resolve) => { finish = resolve; });
  const calls = [];
  const panel = Object.assign(Object.create(Panel.prototype), {
    _fetchCache: new Map(), _galleryRenderGen: 1, _activeEntryId: "a",
    _activeTab: "glance", _renderedTabs: new Set(), _charts: [],
    _pendingTabRenders: new Map(), _pendingMounts: new Map(), _chartFactories: new Map(),
    _rangeKey: "24h", _availablePresets: ["24h"],
    _renderSync() {}, _billBounds: () => null, _renderFilters() {},
    _renderDiagnostics() {}, _renderDataGaps: async () => {},
    _probeAvailablePresets: async () => false, _renderTabGalleries: async () => {},
    _renderKpis: async ({ recorder = true } = {}) => { calls.push(recorder ? "full" : "entity"); },
    _renderHero: () => { calls.push("hero"); return gate; },
  });
  globalThis.requestAnimationFrame = (callback) => { queueMicrotask(callback); return 0; };
  const done = panel._renderAll();
  try {
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(calls, ["entity", "hero"]);
  } finally {
    finish();
    await done;
  }
  assert.deepEqual(calls, ["entity", "hero", "full"]);
});

// Issue 53: Home Assistant calls the hass setter for every state change of any
// entity. The recorder part of At a glance must run only when what it reads changed.
function setterPanel() {
  const reads = { recorder: 0, ws: 0 };
  const states = {
    "sensor.due": { state: "42.5" },
    "sensor.yesterday": { state: "18.25" },
    "sensor.bill_start": { state: "2026-10-01T07:00:00+00:00" },
    "sensor.bill_end": { state: "2026-11-01T07:00:00+00:00" },
    "sensor.latest": { state: "2026-12-02T07:00:00+00:00" },
    "light.kitchen": { state: "off" },
  };
  const callWS = async () => { reads.ws += 1; return {}; };
  const { panel, el } = kpiPanel(callWS);
  panel._accounts[0].entity_ids = {
    amount_due: "sensor.due",
    yesterday_energy: "sensor.yesterday",
    current_bill_start: "sensor.bill_start",
    current_bill_end: "sensor.bill_end",
    latest_interval: "sensor.latest",
  };
  panel._accounts.push({
    entry_id: "b",
    entity_ids: { amount_due: "sensor.due" },
    statistic_ids: { consumption: "c2", cost: "k2", compensation: "comp2" },
  });
  Object.assign(panel, {
    _loading: false, _primaryReady: true, _todBillReady: false, _kpiRecorder: null,
    style: {}, getAttribute: () => "|light", toggleAttribute() {}, setAttribute() {},
    _renderBillingPrograms: () => false, _renderSync() {}, _renderDiagnostics() {},
    _billBounds: () => null, _schedulePresetProbe() {},
  });
  const read = Panel.prototype._readKpiRecorder;
  panel._readKpiRecorder = function (...args) {
    reads.recorder += 1;
    return read.apply(this, args);
  };
  const push = (changes = {}) => {
    const next = { ...panel._hass.states };
    for (const [id, state] of Object.entries(changes)) next[id] = { state };
    panel.hass = { states: next, callWS, themes: { darkMode: false } };
  };
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  return { panel, el, reads, push, settle };
}

it("an unrelated state push makes no recorder call", async () => {
  invalidateStatsCache();
  const { panel, el, reads, push, settle } = setterPanel();
  await panel._renderKpis();
  assert.equal(reads.recorder, 1);
  el.childElementCount = 1;
  const ws = reads.ws;
  push({ "light.kitchen": "on" });
  push({ "light.kitchen": "off", "sensor.due": "40" });
  await settle();
  assert.equal(reads.recorder, 1);
  assert.equal(reads.ws, ws);
  // Entity tiles still follow the push.
  assert.match(el.innerHTML, /40[.,]00/);
});

it("a change the recorder tiles depend on makes exactly one read", async () => {
  invalidateStatsCache();
  const { panel, reads, push, settle } = setterPanel();
  await panel._renderKpis();
  push({ "sensor.bill_end": "2026-11-02T07:00:00+00:00" });
  push({ "light.kitchen": "on" });
  await settle();
  assert.equal(reads.recorder, 2);
  push({ "sensor.latest": "2026-12-03T07:00:00+00:00" });
  push({ "sensor.latest": "2026-12-03T07:00:00+00:00", "light.kitchen": "off" });
  await settle();
  assert.equal(reads.recorder, 3);
  panel._activeEntryId = "b";
  push();
  push({ "light.kitchen": "on" });
  await settle();
  assert.equal(reads.recorder, 4);
});

it("a completed sync reads the recorder tiles again", async () => {
  invalidateStatsCache();
  const { panel, reads, push, settle } = setterPanel();
  for (const name of ["_renderHero", "_renderLoadShapeGallery", "_renderInsights", "_renderLedgerCharts", "_renderTodGallery", "_renderWeatherMoney"]) {
    panel[name] = async () => {};
  }
  panel._softGallery = (fn) => fn();
  panel._chartFactories = new Map();
  panel._pendingMounts = new Map();
  panel.shadowRoot.querySelectorAll = () => [];
  await panel._renderKpis();
  await panel._refreshGalleriesAfterSync();
  await settle();
  assert.equal(reads.recorder, 2);
  push({ "light.kitchen": "on" });
  await settle();
  assert.equal(reads.recorder, 2);
});

it("a failed recorder read is retried only after a minute", async () => {
  invalidateStatsCache();
  const { panel, reads, push, settle } = setterPanel();
  let fail = true;
  panel._hass.callWS = async () => {
    reads.ws += 1;
    if (fail) throw new Error("recorder busy");
    return {};
  };
  await panel._renderKpis();
  assert.equal(reads.recorder, 1);
  const callWS = panel._hass.callWS;
  const pushWith = (changes) => {
    push(changes);
    panel._hass.callWS = callWS;
  };
  pushWith({ "light.kitchen": "on" });
  await settle();
  assert.equal(reads.recorder, 1);
  const realNow = Date.now;
  Date.now = () => realNow() + 61_000;
  try {
    fail = false;
    pushWith({ "light.kitchen": "off" });
    await settle();
    assert.equal(reads.recorder, 2);
    pushWith({ "light.kitchen": "on" });
    await settle();
    assert.equal(reads.recorder, 2);
  } finally {
    Date.now = realNow;
  }
});

it("the entity paint does not wait for a recorder read", async () => {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const { panel, el } = kpiPanel(() => gate.then(() => ({})));
  const full = panel._renderKpis();
  await panel._renderKpis({ recorder: false });
  assert.match(el.innerHTML, /18[.,]25 kWh/);
  assert.equal(el.attrs.get("aria-busy"), "true");
  release();
  el.childElementCount = 1;
  await full;
  assert.doesNotMatch(el.innerHTML, /kpi-pending/);
});
