import assert from "node:assert/strict";
import { before, it } from "node:test";
import { syncHasReportableError, syncPillState } from "../../custom_components/pge_energy/frontend/data.js";

let Panel;
before(async () => {
  globalThis.HTMLElement ??= class {};
  globalThis.customElements = {
    get: () => undefined,
    define: (_name, cls) => { Panel = cls; },
  };
  await import("../../custom_components/pge_energy/frontend/pge-panel.js");
});

const waiting = {
  status: "complete", pending_publication: "2026-12-13", failed_days: 0,
  last_successful_update: "2026-12-14T03:11:00Z", last_poll_at: "2026-12-14T10:02:00Z",
  newest_interval: "2026-12-13T09:00:00Z", last_api_error: null,
};

it("shows the last check and pending date without sending a user to GitHub for normal lag", () => {
  const pop = {};
  const panel = Object.assign(Object.create(Panel.prototype), {
    shadowRoot: { getElementById: id => id === "sync-pop" ? pop : null },
    _accounts: [{ entry_id: "a" }], _activeEntryId: "a",
    _syncByEntry: { a: waiting }, _integrationVersion: () => "test",
    _noteHeatmapHistorySync() {}, _fmtPacificDateTime: value => value,
  });
  panel._renderSync();
  assert.deepEqual(syncPillState(waiting), { tone: "warn", text: "Waiting for PGE" });
  assert.match(pop.innerHTML, /Waiting for PGE/);
  assert.match(pop.innerHTML, /2026-12-13.*automatically/);
  assert.match(pop.innerHTML, /Last checked.*10:02/);
  assert.match(pop.innerHTML, /Last full success.*03:11/);
  assert.doesNotMatch(pop.innerHTML, /Report this sync issue|Sync issue|Synced/);

  pop.firstChild = {};
  panel._syncByEntry.a = { ...waiting, last_poll_at: "2026-12-14T12:03:00Z" };
  panel._renderSync();
  assert.match(pop.innerHTML, /Last checked.*12:03/);
  panel._syncByEntry.a = { ...waiting, failed_days: 1 };
  panel._renderSync();
  assert.match(pop.innerHTML, /Sync issue/);
  assert.match(pop.innerHTML, /Unresolved failures.*1/);
  assert.match(pop.innerHTML, /Report this sync issue/);
  panel._syncByEntry.a = { ...waiting, historical_gaps: 2 };
  panel._renderSync();
  assert.match(pop.innerHTML, /Waiting for PGE/);
  assert.match(pop.innerHTML, /Historical gaps.*2/);
  assert.doesNotMatch(pop.innerHTML, /Report this sync issue|Sync issue/);
  panel._syncByEntry.a = { ...waiting, pending_publication: null, historical_gaps: 2 };
  panel._renderSync();
  assert.match(pop.innerHTML, /Synced/);
  assert.match(pop.innerHTML, /Historical gaps.*2/);
  assert.doesNotMatch(pop.innerHTML, /Waiting for|Unresolved failures|Report this sync issue/);
});

it("keeps a failed history job informational without hiding a new login failure", () => {
  const history = { status: "failed", error: "Incomplete days=2 failed=2", historical_gaps: 2, history_only: true };
  assert.equal(syncHasReportableError(history), false);
  assert.equal(syncPillState(history).text, "History gaps");
  assert.equal(syncPillState({ ...history, pending_publication: "2026-12-13" }).text, "Waiting for PGE");
  assert.equal(syncPillState({ ...history, last_api_error: "Login rejected" }).tone, "critical");
  assert.equal(syncPillState({ ...history, failed_days: 1 }).tone, "critical");
});

it("never hides a real failure behind publication lag", () => {
  for (const failure of [{ last_api_error: "401" }, { status: "failed" }, { error: "Timeout" }, { failed_days: 1 }]) {
    const status = { ...waiting, ...failure };
    assert.deepEqual(syncPillState(status), { tone: "critical", text: "Sync issue" });
    assert.equal(syncHasReportableError(status), true);
  }
});

it("keeps progress visible while the failed-day count is still changing", () => {
  for (const status of ["backfilling", "refreshing"]) {
    const running = { ...waiting, status, failed_days: 3, percent: 40 };
    assert.equal(syncHasReportableError(running), false);
    assert.equal(syncPillState(running).text, status === "backfilling" ? "Backfilling 40%" : "Refreshing");
    assert.equal(syncPillState({ ...running, last_api_error: "503" }).tone, "critical");
  }
});

it("redraws open charts after each poll while a day waits for publication", () => {
  let refreshes = 0;
  const panel = Object.assign(Object.create(Panel.prototype), {
    _activeEntryId: "a", _syncByEntry: {}, _syncObserved: {},
    _primaryReady: true, _bootRendering: false,
    _maybeRefreshStatements() {}, _clearFetchCache() {}, _renderSync() {},
    _renderDiagnostics() {}, _renderDataGaps: async () => {},
    _refreshGalleriesAfterSync: async () => { refreshes += 1; },
  });
  const message = (extra = {}) => ({ entries: [{ entry_id: "a", ...waiting, ...extra }] });
  panel._handleSyncMessage(message()); // the first snapshot after boot draws nothing new
  assert.equal(refreshes, 0);
  // last_successful_update stays put while yesterday waits; the poll time moves.
  const nextPoll = message({ last_poll_at: "2026-12-14T14:02:00Z" });
  panel._handleSyncMessage(nextPoll);
  assert.equal(refreshes, 1);
  panel._handleSyncMessage(nextPoll); // the same message again changes nothing
  assert.equal(refreshes, 1);
});
