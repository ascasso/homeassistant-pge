import assert from "node:assert/strict";
import { before, it } from "node:test";
import { invalidateStatsCache } from "../../custom_components/pge_energy/frontend/data.js";
import { galleryRecordCurrent, openChartDialog } from "../../custom_components/pge_energy/frontend/chart-gallery.js";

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

/** Element stub that records its listeners. */
function element(extra = {}) {
  const listeners = {};
  return {
    innerHTML: "", listeners,
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    querySelector: () => null,
    querySelectorAll: () => [],
    ...extra,
  };
}

/** Shadow root stub: the first innerHTML write creates toolbar, menu and content. */
function shellRoot(accountSelect) {
  const parts = {};
  const content = element({
    querySelector: (selector) => (selector === "#account-select" ? accountSelect : null),
  });
  return {
    parts,
    content,
    set innerHTML(_html) {
      Object.assign(parts, { ".toolbar": element(), ".menu": element(), ".content": content });
    },
    querySelector: (selector) => parts[selector] ?? null,
    querySelectorAll: () => [],
    getElementById: () => null,
  };
}

// Issue 38: the delegated content click handler is bound once, not per shell render.
it("shell renders and an account switch leave one content click handler", async () => {
  globalThis.location ??= { hash: "" };
  const accountSelect = element();
  const root = shellRoot(accountSelect);
  const chapterViews = [];
  const panel = Object.assign(Object.create(Panel.prototype), {
    shadowRoot: root, _hass: { themes: { darkMode: false } },
    style: {}, getAttribute: () => "|light", toggleAttribute() {}, setAttribute() {},
    _presetProbeGen: 0, _loading: false, _error: null, _activeTab: "glance",
    _defaultSection: "glance", _activeEntryId: "a",
    _accounts: [{ entry_id: "a", title: "A" }, { entry_id: "b", title: "B" }],
    _bindPanelNavigation() {}, _bindHints() {}, _bindBillPdfOpen() {}, _bindSyncPill() {},
    _observeHeaderHeight() {}, _bindFilterInteractionGuard() {}, _bindTodInteractionGuard() {},
    _selectPanelTab() {}, _prepareTabLoading() {}, _bindPersistentDetails() {},
    _renderAll: async () => {},
    _selectChapterView: (chapter, id) => chapterViews.push([chapter, id]),
  });
  panel._renderShell();
  panel._renderShell();
  const change = accountSelect.listeners.change;
  assert.ok(change?.length, "account select is wired");
  await change.at(-1)({ target: { value: "b" } });
  assert.equal(panel._activeEntryId, "b");
  const clicks = root.content.listeners.click || [];
  assert.equal(clicks.length, 1);
  const chapter = {};
  const view = { dataset: { view: "v2" }, closest: (selector) => (selector === ".chapter" ? chapter : null) };
  const target = { closest: (selector) => (selector === "[data-view]" ? view : null) };
  for (const fn of clicks) fn({ target });
  assert.deepEqual(chapterViews, [[chapter, "v2"]]);
});

/** Dialog parts the chart-gallery dialog helpers read. */
function dialogRoot(chartHost, extraIds = {}) {
  const classes = new Set();
  const dialog = { open: true, showModal() { this.open = true; }, close() { this.open = false; } };
  const host = {
    isConnected: true, textContent: "",
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
    replaceChildren() {},
  };
  const ids = {
    "chart-dialog": dialog,
    "chart-dialog-host": host,
    "chart-dialog-title": {},
    "chart-dialog-figure-title": {},
    "chart-dialog-explainer": { contains: () => false, replaceChildren() {}, append() {} },
    "chart-dialog-close": { focus() {} },
    "chart-x": chartHost,
    ...extraIds,
  };
  return {
    dialog, host,
    root: {
      activeElement: null,
      getElementById: (id) => ids[id] ?? null,
      querySelector: () => null,
      querySelectorAll: () => [],
    },
  };
}

function refreshPanel(root, registerChart) {
  const panel = Object.assign(Object.create(Panel.prototype), {
    shadowRoot: root, _galleryRenderGen: 1, _activeEntryId: "a",
    _chartFactories: new Map(), _pendingMounts: new Map(), _fetchCache: new Map(),
    _renderKpis: async () => {},
    _softGallery: (fn) => fn(),
  });
  for (const name of ["_renderLoadShapeGallery", "_renderInsights", "_renderLedgerCharts", "_renderTodGallery", "_renderWeatherMoney"]) {
    panel[name] = async () => {};
  }
  panel._renderHero = async () => registerChart?.(panel);
  return panel;
}

// Issue 53: the dead `this._resumeChartDialog?.()` call meant an open expanded
// chart kept the drawing from before the sync.
it("a sync refresh redraws an open expanded chart from its new factory", async () => {
  const chartHost = { isConnected: true, closest: () => null };
  const { dialog, host, root } = dialogRoot(chartHost);
  const drawn = [];
  const fresh = { destroy() {} };
  const panel = refreshPanel(root, (p) => {
    p._chartFactories.set("chart-x", {
      id: "chart-x", sourceHost: chartHost,
      stamp: { entryId: "a", gen: p._galleryRenderGen },
      factory: async (target) => { drawn.push(target); return fresh; },
    });
  });
  let oldDestroyed = false;
  panel._dialogChartId = "chart-x";
  panel._dialogChart = { destroy() { oldDestroyed = true; } };
  await panel._refreshGalleriesAfterSync();
  assert.deepEqual(drawn, [host]);
  assert.equal(oldDestroyed, true);
  assert.equal(panel._dialogChart, fresh);
  assert.equal(panel._dialogChartId, "chart-x");
  assert.equal(dialog.open, true);
});

it("a sync refresh keeps an expanded chart it does not rebuild", async () => {
  const { dialog, root } = dialogRoot({ isConnected: true });
  const panel = refreshPanel(root, null);
  let oldDestroyed = false;
  const old = { destroy() { oldDestroyed = true; } };
  panel._dialogChartId = "chart-x";
  panel._dialogChart = old;
  await panel._refreshGalleriesAfterSync();
  assert.equal(oldDestroyed, false);
  assert.equal(panel._dialogChart, old);
  assert.equal(dialog.open, true);
});

// Issue 96: the refresh replaced the factory map and rebuilt only the
// FACTORY_RENDERERS charts, so a Billing chart lost its record.
function sourceHost(extra = {}) {
  return { isConnected: true, closest: () => null, ...extra };
}
function record(panel, id, host, factory) {
  return { id, factory, sourceHost: host, promise: null, stamp: { entryId: "a", gen: panel._galleryRenderGen } };
}

it("a sync refresh keeps the expand button of a chart it does not rebuild", async () => {
  const billingHost = sourceHost();
  const { root } = dialogRoot(sourceHost(), { "chart-billing": billingHost });
  const panel = refreshPanel(root, null);
  const drawn = [];
  panel._chartFactories.set(
    "chart-billing",
    record(panel, "chart-billing", billingHost, async (target) => { drawn.push(target); return { destroy() {} }; }),
  );
  await panel._refreshGalleriesAfterSync();
  await openChartDialog(panel, "chart-billing", null);
  assert.equal(drawn.length, 1);
});

it("a sync refresh does not redraw an open expanded carried chart", async () => {
  const billingHost = sourceHost();
  const { root } = dialogRoot(sourceHost(), { "chart-billing": billingHost });
  const panel = refreshPanel(root, null);
  let drawn = 0;
  panel._chartFactories.set(
    "chart-billing",
    record(panel, "chart-billing", billingHost, async () => { drawn += 1; return { destroy() {} }; }),
  );
  let destroyed = false;
  const open = { destroy() { destroyed = true; } };
  panel._dialogChartId = "chart-billing";
  panel._dialogChart = open;
  await panel._refreshGalleriesAfterSync();
  assert.equal(drawn, 0);
  assert.equal(destroyed, false);
  assert.equal(panel._dialogChart, open);
});

it("a sync refresh opens a rebuilt chart from its new factory only", async () => {
  const heroHost = sourceHost();
  const { root } = dialogRoot(sourceHost(), { "chart-x": heroHost });
  const calls = [];
  const panel = refreshPanel(root, (p) => {
    p._chartFactories.set("chart-x", record(p, "chart-x", heroHost, async () => { calls.push("new"); return { destroy() {} }; }));
  });
  panel._chartFactories.set("chart-x", record(panel, "chart-x", heroHost, async () => { calls.push("old"); return { destroy() {} }; }));
  await panel._refreshGalleriesAfterSync();
  await openChartDialog(panel, "chart-x", null);
  assert.deepEqual(calls, ["new"]);
});

it("a sync refresh keeps a lazy mount of a chart it does not rebuild", async () => {
  const lateHost = sourceHost();
  const { root } = dialogRoot(sourceHost(), { "chart-late": lateHost });
  const panel = refreshPanel(root, null);
  const late = record(panel, "chart-late", lateHost, async () => ({ destroy() {} }));
  panel._chartFactories.set("chart-late", late);
  panel._pendingMounts.set(lateHost, late);
  await panel._refreshGalleriesAfterSync();
  assert.equal(panel._pendingMounts.get(lateHost), late);
  assert.equal(galleryRecordCurrent(panel, late), true);
});

it("a sync refresh drops records of a gone host, a stale record and a hidden figure", async () => {
  const goneHost = sourceHost();
  const hiddenHost = sourceHost({ closest: () => ({ hidden: true }) });
  const staleHost = sourceHost();
  const { root } = dialogRoot(sourceHost(), { "chart-hidden": hiddenHost, "chart-stale": staleHost });
  const panel = refreshPanel(root, null);
  panel._chartFactories.set("chart-gone", record(panel, "chart-gone", goneHost, async () => null));
  panel._chartFactories.set("chart-hidden", record(panel, "chart-hidden", hiddenHost, async () => null));
  const stale = record(panel, "chart-stale", staleHost, async () => null);
  stale.stamp.gen = 0;
  panel._chartFactories.set("chart-stale", stale);
  await panel._refreshGalleriesAfterSync();
  assert.deepEqual([...panel._chartFactories.keys()], []);
});

function readPanel(root, source) {
  const panel = refreshPanel(root, null);
  panel._fetchCache = new Map();
  panel._hass = { callWS: (msg) => source(msg) };
  return panel;
}
const READ = { start: "2026-12-01T00:00:00Z", end: "2026-12-02T00:00:00Z", period: "hour" };
const rows = (change) => ({ s: [{ start: Date.parse("2026-12-01T00:00:00Z"), change }] });

it("a panel read after a sync refresh returns the new data", async () => {
  invalidateStatsCache();
  const { root } = dialogRoot(sourceHost());
  let value = 1;
  const panel = readPanel(root, async () => rows(value));
  assert.deepEqual((await panel._fetchCached("s", READ)).values, [1]);
  value = 2;
  invalidateStatsCache();
  await panel._refreshGalleriesAfterSync();
  assert.deepEqual((await panel._fetchCached("s", READ)).values, [2]);
});

it("a read started before the sync refresh does not put old data back", async () => {
  invalidateStatsCache();
  const { root } = dialogRoot(sourceHost());
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  let value = 1;
  const panel = readPanel(root, async () => {
    const sent = value;
    if (sent === 1) await gate;
    return rows(sent);
  });
  const early = panel._fetchCached("s", READ);
  value = 2;
  invalidateStatsCache();
  await panel._refreshGalleriesAfterSync();
  // Released late, so a read that waited on the old request would see 1.
  setTimeout(release, 20);
  assert.deepEqual((await panel._fetchCached("s", READ)).values, [2]);
  release();
  assert.deepEqual((await early).values, [1]);
  assert.deepEqual((await panel._fetchCached("s", READ)).values, [2]);
});
