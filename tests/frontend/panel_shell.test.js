import assert from "node:assert/strict";
import { before, it } from "node:test";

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
    _chartFactories: new Map(), _pendingMounts: new Map(),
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
