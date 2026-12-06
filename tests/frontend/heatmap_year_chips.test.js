/**
 * Analytics calendar heatmaps and their year chips (fork issue 188), against a
 * recorder that widens reads like Home Assistant:
 * - a year chip shows every day of that year, kWh and temperature, each
 *   temperature on its own day;
 * - the 12-month window starts at a Pacific midnight on the 1st;
 * - the chips list every year with stored consumption history, whatever window
 *   is shown and wherever the history has gaps, from the weather gallery's day
 *   rows and one kept read of the years before them; the list never shrinks;
 * - the chips are not redrawn under the user's focus, and focus stays on the
 *   same control when a chip click redraws them;
 * - a stored window the account cannot show falls back to 12 months, and a
 *   failed calendar read still draws the chips;
 * - a downsampled statistics read keeps every field at the same timestamps.
 */
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it } from "node:test";
import {
  fetchStatisticSeries,
  invalidateStatsCache,
  publishedDataEnd,
} from "../../custom_components/pge_energy/frontend/data.js";
import { galleryDayWindow } from "../../custom_components/pge_energy/frontend/chart-gallery.js";
import { haAlignedRecorder, laDay } from "./ha_recorder_standin.mjs";

const HOUR_MS = 3600_000;
const ymdOf = (ms) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/Los_Angeles" }).format(new Date(ms));
/** A distinct temperature per Pacific day: 2025-03-14 -> 2025.0314. */
const tempOfDay = (ms) => Number(ymdOf(ms).replaceAll("-", "")) / 1e4;
/** A distinct kWh per Pacific day, so a day shifted onto another shows. */
const kwhOfDay = (ms) => Number(ymdOf(ms).slice(5, 10).replace("-", "")) / 100;

/** Run ``fn`` with ``new Date()`` and ``Date.now()`` fixed at ``iso``. */
async function atClock(iso, fn) {
  const RealDate = globalThis.Date;
  const fixed = RealDate.parse(iso);
  class FixedDate extends RealDate {
    constructor(...args) {
      if (args.length === 0) super(fixed);
      else super(...args);
    }
    static now() {
      return fixed;
    }
  }
  globalThis.Date = FixedDate;
  try {
    return await fn();
  } finally {
    globalThis.Date = RealDate;
  }
}

/** Let fire-and-forget work (a chip refresh, a focusout timer) finish. */
async function settle() {
  for (let i = 0; i < 10; i++) await new Promise((resolve) => setTimeout(resolve, 0));
}

let Panel;
before(async () => {
  globalThis.HTMLElement ??= class {};
  globalThis.requestAnimationFrame ??= (callback) => {
    queueMicrotask(callback);
    return 0;
  };
  globalThis.customElements = {
    get: () => undefined,
    define: (_name, cls) => {
      Panel = cls;
    },
  };
  await import("../../custom_components/pge_energy/frontend/pge-panel.js");
});
beforeEach(() => invalidateStatsCache());
after(() => invalidateStatsCache());

const IDS = { consumption: "c", temperature: "t" };

/**
 * Daily rows from ``fromYmd`` to ``tipMs`` (exclusive): one hourly row at each
 * Pacific midnight (years of every hour would make the stand-in slow), so a tip
 * one hour after today's midnight stores today's first hour like PGE does.
 * Temperature starts at ``tempFrom`` (default: with consumption).
 */
function history(fromYmd, tipMs, { tempFrom = fromYmd } = {}) {
  const startsFrom = (ymd) => {
    const out = [];
    for (let d = ymd; laDay(d) < tipMs; d = ymdOf(laDay(d) + 30 * HOUR_MS)) out.push(laDay(d));
    return out;
  };
  return haAlignedRecorder({
    c: startsFrom(fromYmd).map((start) => ({ start, change: kwhOfDay(start) })),
    t: startsFrom(tempFrom).map((start) => ({ start, mean: tempOfDay(start) })),
  });
}

/** The weather gallery's consumption day rows, read the way `renderWeatherMoney` reads them. */
function loadGallery(hass) {
  return fetchStatisticSeries(hass, IDS.consumption, { ...galleryDayWindow(), period: "day", maxPoints: Infinity });
}

/** Rows at the given Pacific midnights, consumption and temperature. */
function recorderAt(starts) {
  return haAlignedRecorder({
    c: starts.map((start) => ({ start, change: kwhOfDay(start) })),
    t: starts.map((start) => ({ start, mean: tempOfDay(start) })),
  });
}

/** Pacific midnights from ``fromYmd`` to ``toMs`` (exclusive). */
function daysFrom(fromYmd, toMs) {
  const out = [];
  for (let d = fromYmd; laDay(d) < toMs; d = ymdOf(laDay(d) + 30 * HOUR_MS)) out.push(laDay(d));
  return out;
}

/** The 1st of each month from ``[y, m]`` to before ``[untilY, untilM]``: MONTHLY-tier rows. */
function firstsOfMonths([y, m], [untilY, untilM]) {
  const out = [];
  for (; y < untilY || (y === untilY && m < untilM); m === 12 ? ((m = 1), (y += 1)) : (m += 1)) {
    out.push(laDay(`${y}-${String(m).padStart(2, "0")}-01`));
  }
  return out;
}

/**
 * A panel with a fake chip host. ``chips()`` lists the years the chips offer,
 * ``pressed()`` the window whose chip (or menu entry) is pressed, ``focus()`` and
 * ``blur()`` move focus into and out of the chips, ``refocused`` lists the
 * controls the panel moved focus to.
 */
function heatPanel(hass, { tab = "analytics" } = {}) {
  let focused = null;
  const listeners = {};
  const refocused = [];
  const host = {
    dataset: {},
    innerHTML: "",
    querySelectorAll: () => [],
    // A control drawn in the chips, found by `[data-heat="KEY"]` or `[data-heat-more]`.
    querySelector: (selector) => {
      const attr = selector.slice(1, -1);
      if (!host.innerHTML.includes(attr)) return null;
      const el = {
        inChips: true,
        dataset: {},
        matches: (s) => s === selector,
        addEventListener: () => {},
        focus: () => {
          refocused.push(selector);
          focused = el;
        },
      };
      return el;
    },
    contains: (el) => el != null && el === focused && !!el.inChips,
    addEventListener: (type, fn) => {
      (listeners[type] ||= []).push(fn);
    },
  };
  const panel = Object.assign(Object.create(Panel.prototype), {
    _hass: hass,
    _fetchCache: new Map(),
    _heatmapYears: null,
    _heatmapOlderYears: new Map(),
    _heatmapChipContext: null,
    _heatmapChipsPending: null,
    _heatmapSyncStatus: {},
    _activeEntryId: "a",
    _activeTab: tab,
    _insightsRenderGeneration: 0,
    _syncByEntry: {},
    shadowRoot: {
      getElementById: (id) => (id === "heatmap-chips" ? host : null),
      get activeElement() {
        return focused;
      },
    },
  });
  const chips = () =>
    [...host.innerHTML.matchAll(/(?:data-heat="|<option value=")(\d{4})"/g)].map((m) => m[1]).sort();
  const pressed = () => {
    const keys = [...host.innerHTML.matchAll(/data-heat="([^"]+)" aria-pressed="true"/g)].map((m) => m[1]);
    const options = [...host.innerHTML.matchAll(/<option value="(\d{4})" selected>/g)].map((m) => m[1]);
    return [...keys, ...options];
  };
  return {
    panel,
    host,
    chips,
    pressed,
    refocused,
    focus: (key = "12mo") => {
      focused =
        key === "more"
          ? { inChips: true, dataset: {}, matches: (s) => s === "[data-heat-more]" }
          : { inChips: true, dataset: { heat: key }, matches: () => false };
    },
    blur: () => {
      focused = null;
      for (const fn of listeners.focusout || []) fn();
    },
  };
}

/** What `_renderInsights` does for the calendars and their chips, without the charts. */
async function showWindow(view, windowKey, { entryId = "a", refresh = true } = {}) {
  const { panel } = view;
  const historyEnd = publishedDataEnd();
  const heatDays = await panel._readHeatmapDays(IDS, windowKey, historyEnd);
  panel._insightsRenderGeneration += 1;
  panel._beginHeatmapChips({
    entryId,
    statisticId: IDS.consumption,
    generation: panel._insightsRenderGeneration,
    historyEnd,
    heatDays,
  });
  const firstPaint = view.chips();
  const refreshed = panel._refreshHeatmapYearChips();
  if (refresh) await refreshed;
  return { heatDays, firstPaint, refreshed };
}

const yearReads = (hass) => hass.requests.filter((m) => m.period === "year");
const ALL_YEARS = ["2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026"];

describe("a year chip shows the whole year (fork issue 188)", () => {
  // Pacific 2026-12-06 12:00; today's 00:00 hour is already imported.
  const NOW = "2026-12-06T20:00:00Z";
  const tip = laDay("2026-12-06") + HOUR_MS;

  for (const [year, days] of [
    ["2025", 365],
    ["2024", 366],
  ]) {
    it(`${year}: every day, kWh and temperature each on its own day`, async () => {
      await atClock(NOW, async () => {
        const hass = history("2023-03-15", tip);
        const { panel } = heatPanel(hass);
        const { kwh, temp } = await panel._readHeatmapDays(IDS, year);
        for (const [label, series] of [
          ["kWh", kwh],
          ["temperature", temp],
        ]) {
          assert.equal(series.xs.length, days, `${label} days`);
          assert.equal(ymdOf(series.xs[0] * 1000), `${year}-01-01`, label);
          assert.equal(ymdOf(series.xs.at(-1) * 1000), `${year}-12-31`, label);
          assert.equal(new Set(series.xs.map((x) => ymdOf(x * 1000))).size, days, `${label} days are distinct`);
        }
        kwh.xs.forEach((x, i) => {
          assert.ok(Math.abs(kwh.ys[i] - kwhOfDay(x * 1000)) < 1e-9, `kWh of ${ymdOf(x * 1000)}`);
        });
        temp.xs.forEach((x, i) => {
          assert.ok(Math.abs(temp.ys[i] - tempOfDay(x * 1000)) < 1e-9, `temperature of ${ymdOf(x * 1000)} is ${temp.ys[i]}`);
        });
        // The read is the year itself, Pacific midnight to Pacific midnight.
        const reads = hass.requests.filter((m) => m.period === "day");
        assert.equal(reads.length, 2);
        for (const read of reads) {
          assert.equal(Date.parse(read.start_time), laDay(`${year}-01-01`));
          assert.equal(Date.parse(read.end_time), laDay(`${Number(year) + 1}-01-01`));
        }
      });
    });
  }

  it("the current year ends at yesterday", async () => {
    await atClock(NOW, async () => {
      const { panel } = heatPanel(history("2023-03-15", tip));
      const { kwh, temp } = await panel._readHeatmapDays(IDS, "2026");
      for (const series of [kwh, temp]) {
        assert.equal(ymdOf(series.xs[0] * 1000), "2026-01-01");
        assert.equal(ymdOf(series.xs.at(-1) * 1000), "2026-12-05");
        assert.equal(series.xs.length, 339);
      }
      temp.xs.forEach((x, i) => assert.ok(Math.abs(temp.ys[i] - tempOfDay(x * 1000)) < 1e-9));
    });
  });
});

describe("the 12-month window starts at a Pacific midnight (fork issue 188)", () => {
  for (const [label, now, tipYmd, first, years] of [
    ["December", "2026-12-06T20:00:00Z", "2026-12-06", "2026-01-01", ["2026"]],
    ["January", "2027-01-10T20:00:00Z", "2027-01-10", "2026-02-01", ["2026", "2027"]],
  ]) {
    it(`${label}: no row before the first day of the window`, async () => {
      await atClock(now, async () => {
        const hass = history("2023-03-15", laDay(tipYmd) + HOUR_MS);
        const { panel } = heatPanel(hass);
        const read = panel._heatmapReadWindow("12mo");
        assert.equal(read.start.getTime(), laDay(first));
        // The raw read, before the panel cuts it to the window.
        const raw = await fetchStatisticSeries(hass, IDS.consumption, read);
        assert.equal(ymdOf(raw.xs[0] * 1000), first);
        assert.ok(raw.xs.every((x) => x * 1000 >= laDay(first)));
        // No stray row for the day before, so no chip for the year before.
        const shown = await panel._readHeatmapDays(IDS, "12mo");
        assert.deepEqual(shown.years, years);
        assert.equal(ymdOf(shown.kwh.xs[0] * 1000), first);
      });
    });
  }
});

describe("year chips come from the stored history (fork issue 188)", () => {
  for (const [label, now, tipYmd, expected] of [
    ["December", "2026-12-06T20:00:00Z", "2026-12-06", ["2023", "2024", "2025", "2026"]],
    ["January", "2027-01-10T20:00:00Z", "2027-01-10", ["2023", "2024", "2025", "2026", "2027"]],
    // On January 1 only today's first hour of the new year is stored: no chip for it yet.
    ["January 1", "2027-01-01T20:00:00Z", "2027-01-01", ["2023", "2024", "2025", "2026"]],
  ]) {
    it(`${label}: history shorter than the gallery's five years: one year read, of a range before it`, async () => {
      await atClock(now, async () => {
        const hass = history("2023-03-15", laDay(tipYmd) + HOUR_MS);
        await loadGallery(hass);
        const view = heatPanel(hass);
        const windows = ["12mo", "2024", "2023", expected.at(-1), "12mo"];
        for (const [step, windowKey] of windows.entries()) {
          const { firstPaint } = await showWindow(view, windowKey);
          assert.deepEqual(view.chips(), expected, `chips after selecting ${windowKey}`);
          assert.deepEqual(view.pressed(), [windowKey], `pressed after selecting ${windowKey}`);
          if (step > 0) {
            // Once the history's years are known, a chip click paints them all at once.
            assert.deepEqual(firstPaint, expected, `first paint after selecting ${windowKey}`);
          }
        }
        // The years before the gallery's first day are read once even here: no
        // row of the gallery says anything about older history. The range holds
        // no row, which Home Assistant answers from its index with nothing.
        assert.equal(yearReads(hass).length, 1);
        const [read] = yearReads(hass);
        assert.equal(Date.parse(read.end_time), galleryDayWindow().start.getTime());
      });
    });
  }

  it("history longer than five years: one read of the years before the gallery's first year, kept", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      const expected = ["2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026"];
      await loadGallery(hass);
      const view = heatPanel(hass);
      for (const windowKey of ["12mo", "2020", "2019", "12mo"]) {
        await showWindow(view, windowKey);
        assert.deepEqual(view.chips(), expected, `chips after selecting ${windowKey}`);
      }
      assert.equal(yearReads(hass).length, 1);
      const [read] = yearReads(hass);
      // The gallery's rows start 2021-12-06; the read ends there.
      assert.equal(ymdOf(Date.parse(read.start_time)), "2000-01-01");
      assert.equal(Date.parse(read.end_time), laDay("2021-12-06"));
      // A sync message drops the statistics cache; the older years are kept.
      for (let i = 0; i < 3; i++) {
        invalidateStatsCache();
        await loadGallery(hass);
        await showWindow(view, "12mo");
        assert.deepEqual(view.chips(), expected);
      }
      assert.equal(yearReads(hass).length, 1, "no new year read for a poll");
      // A backfill can add older years: they are read once more afterwards.
      view.panel._syncByEntry = { a: { status: "backfilling" } };
      view.panel._noteHeatmapHistorySync();
      view.panel._syncByEntry = { a: { status: "complete" } };
      view.panel._noteHeatmapHistorySync();
      invalidateStatsCache();
      await loadGallery(hass);
      await showWindow(view, "12mo");
      await showWindow(view, "2020");
      assert.equal(yearReads(hass).length, 2);
      assert.deepEqual(view.chips(), expected);
    });
  });

  it("an older read made during a backfill is read again on the first status after it", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass);
      view.panel._syncByEntry = { a: { status: "backfilling" } };
      view.panel._noteHeatmapHistorySync();
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 1, "read while backfilling");
      // Each sync message drops the statistics cache, then notes the status.
      const syncMessage = async (status) => {
        invalidateStatsCache();
        view.panel._syncByEntry = { a: { status } };
        view.panel._noteHeatmapHistorySync();
        await loadGallery(hass);
      };
      await syncMessage("complete");
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 2, "the backfill may have added older years");
      await syncMessage("complete");
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 2, "a second complete status keeps the read");
    });
  });

  it("MONTHLY-tier rows on the 1st at the gallery's first day: every year, one year read", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const tip = laDay("2026-12-06") + HOUR_MS;
      // The gallery's first day (2021-12-06) has no row; its first row is 2022-01-01.
      const hass = recorderAt([...firstsOfMonths([2019, 1], [2022, 6]), ...daysFrom("2022-06-01", tip)]);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ALL_YEARS);
      assert.equal(yearReads(hass).length, 1);
    });
  });

  it("a gap across the gallery's first day: every year, one year read", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const tip = laDay("2026-12-06") + HOUR_MS;
      const hass = recorderAt([...daysFrom("2019-06-01", laDay("2021-07-01")), ...daysFrom("2022-03-01", tip)]);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ALL_YEARS);
      assert.equal(yearReads(hass).length, 1);
    });
  });

  it("history that ended before the gallery's five years still has its chips", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      // An account with no consumption since mid-2020: the gallery's rows are empty.
      const hass = recorderAt(daysFrom("2018-06-01", laDay("2020-07-01")));
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ["2018", "2019", "2020"]);
      assert.equal(yearReads(hass).length, 1);
    });
  });

  it("a row between January 1 and the gallery's first day has its chip", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const tip = laDay("2026-12-06") + HOUR_MS;
      // The gallery starts 2021-12-06; 2021 holds only 2021-12-01 to 12-05.
      const hass = recorderAt([...daysFrom("2021-12-01", laDay("2021-12-06")), ...daysFrom("2023-02-01", tip)]);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ["2021", "2023", "2024", "2025", "2026"]);
    });
  });

  it("All years, then 12 months: every chip at once, and the list never shrinks", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const tip = laDay("2026-12-06") + HOUR_MS;
      const hass = recorderAt([...firstsOfMonths([2019, 1], [2022, 6]), ...daysFrom("2022-06-01", tip)]);
      await loadGallery(hass);
      // Off Analytics (a theme rebuild) the older years are not read: the
      // gallery's years alone must not replace the list All years stored.
      const view = heatPanel(hass, { tab: "billing" });
      await showWindow(view, "all");
      assert.deepEqual(view.chips(), ALL_YEARS);
      const { firstPaint } = await showWindow(view, "12mo");
      assert.deepEqual(firstPaint, ALL_YEARS, "the chip click paints every year at once");
      assert.deepEqual(view.chips(), ALL_YEARS);
      assert.deepEqual(view.pressed(), ["12mo"]);
      assert.equal(yearReads(hass).length, 0);
      view.panel._activeTab = "analytics";
      await showWindow(view, "all");
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ALL_YEARS);
    });
  });

  it("a failed older read is not kept: the next render reads it again", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const inner = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      let failNext = true;
      const hass = {
        requests: inner.requests,
        async callWS(msg) {
          if (msg.period === "year" && failNext) {
            failNext = false;
            inner.requests.push(msg);
            throw new Error("recorder busy");
          }
          return inner.callWS(msg);
        },
      };
      await loadGallery(hass);
      const view = heatPanel(hass);
      const warn = console.warn;
      console.warn = () => {};
      try {
        await showWindow(view, "12mo");
      } finally {
        console.warn = warn;
      }
      assert.deepEqual(view.chips(), ["2026"], "the years on screen");
      assert.equal(view.panel._heatmapOlderYears.size, 0);
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 2);
      assert.deepEqual(view.chips(), ALL_YEARS);
    });
  });

  it("a slow older read for one account never reaches another account's chips", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const inner = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      let release;
      const gate = new Promise((resolve) => {
        release = resolve;
      });
      const hass = {
        requests: inner.requests,
        async callWS(msg) {
          if (msg.period === "year") await gate;
          return inner.callWS(msg);
        },
      };
      await loadGallery(hass);
      const view = heatPanel(hass);
      const { refreshed } = await showWindow(view, "12mo", { refresh: false });
      await settle();
      // Account b's calendars are drawn while account a's older read is still out.
      const { panel } = view;
      panel._activeEntryId = "b";
      panel._insightsRenderGeneration += 1;
      panel._beginHeatmapChips({
        entryId: "b",
        statisticId: IDS.consumption,
        generation: panel._insightsRenderGeneration,
        historyEnd: publishedDataEnd(),
        heatDays: await panel._readHeatmapDays(IDS, "12mo"),
      });
      const drawn = view.host.innerHTML;
      assert.deepEqual(view.chips(), ["2026"]);
      release();
      await refreshed;
      await settle();
      assert.equal(view.host.innerHTML, drawn);
      assert.notEqual(view.panel._heatmapYears?.key, "a|c");
    });
  });

  it("another entry's backfill keeps this entry's older years", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      view.panel._syncByEntry = { b: { status: "backfilling" } };
      view.panel._noteHeatmapHistorySync();
      invalidateStatsCache();
      await loadGallery(hass);
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 1);
    });
  });

  it("off the Analytics tab nothing reads older years; Analytics then reads them once", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass, { tab: "billing" });
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 0);
      assert.deepEqual(view.chips(), ["2021", "2022", "2023", "2024", "2025", "2026"]);
      view.panel._activeTab = "analytics";
      await showWindow(view, "12mo");
      assert.equal(yearReads(hass).length, 1);
      assert.deepEqual(view.chips(), ["2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026"]);
    });
  });

  it("without the gallery's rows nothing extra is read and the last list stays", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2019-06-01", laDay("2026-12-06") + HOUR_MS);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ["2026"], "only the years on screen");
      assert.equal(yearReads(hass).length, 0);
      // Only the two calendar reads were made.
      assert.deepEqual(
        hass.requests.map((m) => [m.statistic_ids[0], m.period, ymdOf(Date.parse(m.start_time))]),
        [
          ["c", "day", "2026-01-01"],
          ["t", "day", "2026-01-01"],
        ]
      );
      // Once known, a later render without the gallery rows keeps every year.
      await loadGallery(hass);
      await showWindow(view, "12mo");
      const full = view.chips();
      assert.equal(full.length, 8);
      invalidateStatsCache();
      await showWindow(view, "2024");
      assert.deepEqual(view.chips(), full);
    });
  });

  it("the weather gallery finishing after the calendars brings the chips up to date", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const view = heatPanel(hass);
      const { panel } = view;
      Object.assign(panel, {
        _accounts: [{ entry_id: "a", statistic_ids: { ...IDS } }],
        _galleryRenderGen: 1,
        _chartFactories: new Map(),
        _pendingMounts: new Map(),
        _charts: [],
        _lazyObserver: null,
        _mountDeferred: async () => {},
      });
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ["2026"]);
      const before = hass.requests.length;
      await panel._renderWeatherMoney();
      await settle();
      assert.deepEqual(view.chips(), ["2023", "2024", "2025", "2026"]);
      // The chips used the gallery's own day read, plus the older year read.
      const extra = hass.requests.slice(before).filter((m) => m.statistic_ids[0] === "c");
      assert.deepEqual(extra.map((m) => m.period), ["day", "year"]);
    });
  });

  it("All years needs no year read", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const view = heatPanel(hass);
      const { heatDays } = await showWindow(view, "all");
      assert.deepEqual(heatDays.years, ["2023", "2024", "2025", "2026"]);
      assert.equal(ymdOf(heatDays.kwh.xs[0] * 1000), "2023-03-15");
      assert.deepEqual(view.chips(), ["2023", "2024", "2025", "2026"]);
      assert.deepEqual(view.pressed(), ["all"]);
      assert.equal(yearReads(hass).length, 0);
    });
  });
});

describe("the chips are not redrawn under the user's focus (fork issue 188)", () => {
  it("a new year list waits until focus leaves the chips", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      assert.deepEqual(view.chips(), ["2026"]);
      const drawn = view.host.innerHTML;
      view.focus();
      await loadGallery(hass);
      await view.panel._refreshHeatmapYearChips();
      assert.equal(view.host.innerHTML, drawn, "not redrawn while a chip has focus");
      view.blur();
      await settle();
      assert.deepEqual(view.chips(), ["2023", "2024", "2025", "2026"]);
      assert.deepEqual(view.pressed(), ["12mo"]);
    });
  });

  it("a held redraw is dropped once a newer render has started", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      const drawn = view.host.innerHTML;
      view.focus();
      await loadGallery(hass);
      await view.panel._refreshHeatmapYearChips();
      // `_renderInsights` for another window has started and is still reading.
      view.panel._insightsRenderGeneration += 1;
      view.blur();
      await settle();
      assert.equal(view.host.innerHTML, drawn);
    });
  });

  it("a held redraw is dropped when a newer render drew the chips", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      view.focus();
      await loadGallery(hass);
      await view.panel._refreshHeatmapYearChips();
      // A chip click draws the chips for 2024 before focus leaves.
      await showWindow(view, "2024");
      const drawn = view.host.innerHTML;
      view.blur();
      await settle();
      assert.equal(view.host.innerHTML, drawn);
      assert.deepEqual(view.pressed(), ["2024"]);
    });
  });
});

describe("a chip click keeps focus on its control (fork issue 188)", () => {
  it("the 12 months chip", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "2024");
      view.focus("12mo");
      await showWindow(view, "12mo");
      assert.deepEqual(view.pressed(), ["12mo"]);
      assert.deepEqual(view.refocused, ['[data-heat="12mo"]']);
    });
  });

  it("the More years menu", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2021-03-15", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "12mo");
      view.focus("more");
      await showWindow(view, "2022");
      assert.deepEqual(view.pressed(), ["2022"]);
      assert.deepEqual(view.refocused, ["[data-heat-more]"]);
    });
  });
});

describe("the stored window is checked against the account (fork issue 188)", () => {
  it("anything but 12mo, all or a year from 2000 to the last published day reads as 12mo", () => {
    const stored = { value: null };
    const saved = globalThis.localStorage;
    globalThis.localStorage = { getItem: () => stored.value, setItem: () => {} };
    try {
      const { panel } = heatPanel(haAlignedRecorder({}));
      for (const [value, key] of [
        [null, "12mo"],
        ["", "12mo"],
        ["junk", "12mo"],
        ["20234", "12mo"],
        // Before the history floor: "0000" is a date Home Assistant rejects.
        ["0000", "12mo"],
        ["0999", "12mo"],
        ["1999", "12mo"],
        ["2000", "2000"],
        ["12mo", "12mo"],
        ["all", "all"],
        ["2023", "2023"],
      ]) {
        stored.value = value;
        assert.equal(panel._heatmapWindowKey(), key, `stored ${JSON.stringify(value)}`);
      }
      // After the year of the last published day.
      for (const [end, value, key] of [
        ["2026-12-06", "2026", "2026"],
        ["2026-12-06", "2027", "12mo"],
        // Published end January 1, 2027: the last published day is 2026-12-31.
        ["2027-01-01", "2027", "12mo"],
        ["2027-01-02", "2027", "2027"],
      ]) {
        stored.value = value;
        assert.equal(panel._heatmapWindowKey(new Date(laDay(end))), key, `stored ${value}, published end ${end}`);
      }
      globalThis.localStorage = {
        getItem: () => {
          throw new Error("blocked");
        },
      };
      assert.equal(panel._heatmapWindowKey(), "12mo");
    } finally {
      globalThis.localStorage = saved;
    }
  });

  it("a year this account has no consumption for shows 12 months, with its chip pressed", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2025-02-01", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass);
      const { heatDays } = await showWindow(view, "2023");
      assert.equal(heatDays.window, "12mo");
      assert.equal(ymdOf(heatDays.kwh.xs[0] * 1000), "2026-01-01");
      assert.equal(ymdOf(heatDays.temp.xs[0] * 1000), "2026-01-01");
      assert.deepEqual(view.pressed(), ["12mo"]);
      assert.deepEqual(view.chips(), ["2025", "2026"]);
    });
  });

  it("a year before 2000 reads nothing for itself and shows 12 months", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2025-02-01", laDay("2026-12-06") + HOUR_MS);
      const { panel } = heatPanel(hass);
      for (const key of ["0000", "0999", "1999"]) {
        const days = await panel._readHeatmapDays(IDS, key);
        assert.equal(days.window, "12mo", key);
      }
      assert.ok(
        hass.requests.every((m) => Date.parse(new Date(m.start_time).toISOString()) >= laDay("2000-01-01")),
        "no read before the history floor"
      );
    });
  });

  it("a year with temperature and no consumption shows 12 months", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2024-01-01", laDay("2026-12-06") + HOUR_MS, { tempFrom: "2022-06-01" });
      await loadGallery(hass);
      const view = heatPanel(hass);
      const { heatDays } = await showWindow(view, "2022");
      assert.equal(heatDays.window, "12mo");
      assert.equal(ymdOf(heatDays.temp.xs[0] * 1000), "2026-01-01");
      assert.deepEqual(view.pressed(), ["12mo"]);
      assert.ok(!view.chips().includes("2022"));
    });
  });

  it("an older year in the More years menu is the pressed window", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const hass = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      await loadGallery(hass);
      const view = heatPanel(hass);
      await showWindow(view, "2023");
      assert.deepEqual(view.pressed(), ["2023"]);
      assert.match(view.host.innerHTML, /<option value="2023" selected>/);
    });
  });
});

describe("a failed calendar read still draws the chips (fork issue 188)", () => {
  it("the Cost intelligence chart and the chips are drawn, the calendars are empty", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const inner = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      const hass = {
        requests: inner.requests,
        // The All years calendar read (from 2000) fails; every other read works.
        async callWS(msg) {
          if (msg.period === "day" && Date.parse(msg.start_time) === laDay("2000-01-01")) throw new Error("recorder down");
          return inner.callWS(msg);
        },
      };
      const view = heatPanel(hass);
      const { panel } = view;
      const fakeHost = () => ({
        child: null,
        style: {},
        replaceChildren() {
          this.child = null;
        },
        appendChild(el) {
          this.child = el;
        },
      });
      const hosts = { "cost-per-kwh": fakeHost(), "heatmap-kwh": fakeHost(), "heatmap-temp": fakeHost(), "heatmap-chips": view.host };
      panel.shadowRoot.getElementById = (id) => hosts[id] || null;
      Object.assign(panel, {
        // No cost rows: the rate chart draws its empty message, which needs no ECharts.
        _accounts: [{ entry_id: "a", statistic_ids: { ...IDS, cost: "no-cost-rows" } }],
        _charts: [],
        _galleryRenderGen: 1,
      });
      const saved = { document: globalThis.document, localStorage: globalThis.localStorage, warn: console.warn };
      globalThis.document = { createElement: () => ({}) };
      globalThis.localStorage = { getItem: () => "all", setItem: () => {} };
      console.warn = () => {};
      try {
        await panel._renderInsights();
      } finally {
        globalThis.document = saved.document;
        globalThis.localStorage = saved.localStorage;
        console.warn = saved.warn;
      }
      assert.ok(hosts["cost-per-kwh"].child, "the Cost intelligence chart ran");
      assert.match(hosts["heatmap-kwh"].child?.textContent || "", /No daily history/);
      assert.deepEqual(view.pressed(), ["all"]);
      assert.match(view.host.innerHTML, /data-heat="12mo"/, "another window can be picked");
    });
  });
});

describe("year labels in another Home Assistant time zone (fork issue 188)", () => {
  // Home Assistant on UTC: each year row starts at January 1 00:00 UTC, which is
  // 16:00 Pacific on December 31 of the year before.
  const utcYearRows = (years) => years.map((y) => Date.UTC(y, 0, 1) / 1000);
  const pacificYearRows = (years) => years.map((y) => laDay(`${y}-01-01`) / 1000);

  it("a year row is named by its own year, in UTC and in Pacific", () => {
    const { panel } = heatPanel(haAlignedRecorder({}));
    const through2021 = ["2017", "2018", "2019", "2020", "2021"];
    assert.deepEqual(panel._yearsOfYearRows(utcYearRows([2017, 2018, 2019, 2020, 2021, 2022]), 2021), through2021);
    assert.deepEqual(panel._yearsOfYearRows(pacificYearRows([2017, 2018, 2019, 2020, 2021, 2022]), 2021), through2021);
  });

  it("no chip for a year after the last published day", () => {
    const { panel } = heatPanel(haAlignedRecorder({}));
    // Published end is January 1, 2027: the last published day is in 2026.
    const end = new Date(laDay("2027-01-01"));
    assert.deepEqual(panel._capHeatmapYears(["2025", "2027", "2026", "2026"], end), ["2025", "2026"]);
    assert.deepEqual(panel._knownHeatmapYears("a|c", ["2026", "2027"], end), ["2026"]);
  });
});

describe("a downsampled statistics read keeps its fields paired (fork issue 188)", () => {
  const start = laDay("2026-06-01");
  const n = 2000;
  // Two unrelated shapes, so a separate downsample of each would keep other points.
  const changeAt = (i) => ((i * 7919) % 101) / 10;
  const meanAt = (i) => 40 + ((i * 104729) % 53) + (i === 777 ? 400 : 0);

  it("a series with values and means", async () => {
    const rows = [];
    for (let i = 0; i < n; i++) rows.push({ start: start + i * HOUR_MS, change: changeAt(i), mean: meanAt(i) });
    const hass = haAlignedRecorder({ s: rows });
    const out = await fetchStatisticSeries(hass, "s", {
      start: new Date(start),
      end: new Date(start + n * HOUR_MS),
      period: "hour",
      maxPoints: 120,
    });
    assert.equal(out.downsampled, true);
    assert.equal(out.xs.length, 120);
    let running = 0;
    const sumAt = [];
    for (let i = 0; i < n; i++) sumAt.push((running += changeAt(i)));
    out.xs.forEach((x, k) => {
      const i = Math.round((x * 1000 - start) / HOUR_MS);
      assert.equal(x * 1000, start + i * HOUR_MS);
      assert.equal(out.means[k], meanAt(i), `mean at ${i}`);
      assert.equal(out.values[k], changeAt(i), `value at ${i}`);
      assert.equal(out.changes[k], changeAt(i), `change at ${i}`);
      assert.ok(Math.abs(out.sums[k] - sumAt[i]) < 1e-6, `sum at ${i}`);
      assert.ok(Math.abs(out.states[k] - sumAt[i]) < 1e-6, `state at ${i}`);
    });
    for (let k = 1; k < out.xs.length; k++) assert.ok(out.xs[k] > out.xs[k - 1], "timestamps ascend");
  });

  it("a means-only series (temperature) is downsampled by its means", async () => {
    const rows = [];
    for (let i = 0; i < n; i++) rows.push({ start: start + i * HOUR_MS, mean: meanAt(i) });
    const hass = haAlignedRecorder({ t: rows });
    const out = await fetchStatisticSeries(hass, "t", {
      start: new Date(start),
      end: new Date(start + n * HOUR_MS),
      period: "hour",
      maxPoints: 120,
    });
    assert.equal(out.downsampled, true);
    assert.equal(out.xs.length, 120);
    out.xs.forEach((x, k) => {
      const i = Math.round((x * 1000 - start) / HOUR_MS);
      assert.equal(out.means[k], meanAt(i), `mean at ${i}`);
      assert.equal(out.values[k], null);
    });
    // The downsample follows the means: their one spike is kept.
    assert.ok(out.xs.includes((start + 777 * HOUR_MS) / 1000), "the spike is kept");
  });
});

describe("the year list and the read cache (fork issue 188)", () => {
  it("another account's years never appear on this account's chips", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const view = heatPanel(history("2023-03-15", laDay("2026-12-06") + HOUR_MS));
      view.panel._rememberHeatmapYears("a|c", ["2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026"]);
      view.panel._rememberHeatmapYears("b|d", ["2025", "2026"]);
      assert.deepEqual(view.panel._knownHeatmapYears("b|d", ["2026"]), ["2025", "2026"]);
    });
  });

  it("a failed calendar read is tried again for the same window", async () => {
    await atClock("2026-12-06T20:00:00Z", async () => {
      const real = history("2023-03-15", laDay("2026-12-06") + HOUR_MS);
      let failNext = true;
      const hass = {
        ...real,
        callWS: async (msg) => {
          if (failNext && msg.period === "day") {
            failNext = false;
            throw new Error("transient");
          }
          return real.callWS(msg);
        },
      };
      const view = heatPanel(hass);
      const end = publishedDataEnd();
      await assert.rejects(view.panel._readHeatmapDays(IDS, "12mo", end), /transient/);
      const again = await view.panel._readHeatmapDays(IDS, "12mo", end);
      assert.equal(again.window, "12mo");
      assert.ok(again.kwh.xs.length > 300, `days: ${again.kwh.xs.length}`);
    });
  });
});
