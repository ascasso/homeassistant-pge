/**
 * Stand-in for Home Assistant's `recorder/statistics_during_period` that widens
 * a read the way Home Assistant does (fork issue 186).
 *
 * `_statistics_during_period_with_session` in `homeassistant/components/recorder/statistics.py`
 * moves the start back to the start of its period and the end to the end of the
 * period that holds it, in Home Assistant's local time zone (America/Los_Angeles here):
 * - day: start -> midnight of its day; end -> the midnight after the day that holds it,
 *   so an exclusive end at exactly midnight adds the whole next day.
 * - week: the same with Monday weeks.
 * - month: start -> the 1st of its month; end -> the 1st of the month after the one that
 *   holds it.
 * - year: start -> January 1st; end -> January 1st of the next year.
 * - hour: not widened; rows that start inside [start, end).
 * Day, week, month and year rows are reduced from the hourly rows: change is the
 * sum of the changes, sum the last sum, mean the plain mean of the hourly means.
 *
 * `tests/recorder/test_statistics_period_alignment.py` pins this behaviour on the
 * pinned Home Assistant with a real recorder. Change both together.
 *
 * Kept independent of `frontend/data.js` on purpose: the code under test must not
 * also be the oracle.
 */

const HOUR_MS = 3600_000;
const PARTS = new Intl.DateTimeFormat("en-CA", {
  timeZone: "America/Los_Angeles",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  hourCycle: "h23",
  weekday: "short",
});
const WEEKDAYS = { Mon: 0, Tue: 1, Wed: 2, Thu: 3, Fri: 4, Sat: 5, Sun: 6 };

/** Pacific wall-clock parts of an instant (ms). */
export function laParts(ms) {
  const out = {};
  for (const part of PARTS.formatToParts(new Date(ms))) out[part.type] = part.value;
  return {
    year: Number(out.year),
    month: Number(out.month),
    day: Number(out.day),
    hour: Number(out.hour) % 24,
    weekday: WEEKDAYS[out.weekday],
  };
}

/** UTC ms of Pacific midnight for a calendar date (month 1-12; day may overflow). */
export function laMidnight(year, month, day) {
  const civil = new Date(Date.UTC(year, month - 1, day));
  const y = civil.getUTCFullYear();
  const m = civil.getUTCMonth() + 1;
  const d = civil.getUTCDate();
  for (const offsetHours of [7, 8]) {
    const candidate = Date.UTC(y, m - 1, d, offsetHours);
    const p = laParts(candidate);
    if (p.year === y && p.month === m && p.day === d && p.hour === 0) return candidate;
  }
  throw new Error(`no Pacific midnight for ${y}-${m}-${d}`);
}

/** UTC ms of Pacific midnight for "YYYY-MM-DD". */
export function laDay(ymd) {
  const [y, m, d] = ymd.split("-").map(Number);
  return laMidnight(y, m, d);
}

function periodStart(period, ms) {
  const p = laParts(ms);
  switch (period) {
    case "day":
      return laMidnight(p.year, p.month, p.day);
    case "week":
      return laMidnight(p.year, p.month, p.day - p.weekday);
    case "month":
      return laMidnight(p.year, p.month, 1);
    case "year":
      return laMidnight(p.year, 1, 1);
    default:
      return ms;
  }
}

function periodEnd(period, ms) {
  const p = laParts(ms);
  switch (period) {
    case "day":
      return laMidnight(p.year, p.month, p.day + 1);
    case "week":
      return laMidnight(p.year, p.month, p.day - p.weekday + 7);
    case "month":
      return laMidnight(p.year, p.month + 1, 1);
    case "year":
      return laMidnight(p.year + 1, 1, 1);
    default:
      return ms;
  }
}

/** The [start, end) Home Assistant actually reads for a request. */
export function alignedWindow(period, startMs, endMs) {
  if (period === "hour" || period === "5minute") return { start: startMs, end: endMs };
  return { start: periodStart(period, startMs), end: periodEnd(period, endMs) };
}

/**
 * Build a fake `hass` whose `callWS` answers `recorder/statistics_during_period`
 * like Home Assistant, from hourly rows.
 *
 * @param {Record<string, Array<{start: number, change?: number, mean?: number}>>} hourly
 *   hourly rows per statistic id; `start` in UTC ms.
 */
export function haAlignedRecorder(hourly) {
  const store = new Map();
  for (const [id, rows] of Object.entries(hourly)) {
    const sorted = [...rows].sort((a, b) => a.start - b.start);
    // A mean-only statistic (temperature) has no sum and no change.
    const hasSum = sorted.some((row) => row.change != null);
    let sum = 0;
    store.set(
      id,
      sorted.map((row) => {
        if (row.change != null) sum += row.change;
        return { start: row.start, change: hasSum ? row.change ?? 0 : null, sum: hasSum ? sum : null, mean: row.mean ?? null };
      })
    );
  }
  const requests = [];
  const read = (id, period, startMs, endMs) => {
    const window = alignedWindow(period, startMs, endMs);
    const inside = (store.get(id) || []).filter((r) => r.start >= window.start && r.start < window.end);
    if (period === "hour" || period === "5minute") {
      return inside.map((r) => ({ start: r.start, end: r.start + HOUR_MS, change: r.change, sum: r.sum, mean: r.mean, state: r.sum }));
    }
    const buckets = new Map();
    for (const r of inside) {
      const key = periodStart(period, r.start);
      const b = buckets.get(key) || { start: key, end: periodEnd(period, r.start), change: null, sum: null, means: [] };
      if (r.change != null) b.change = (b.change ?? 0) + r.change;
      b.sum = r.sum;
      if (r.mean != null) b.means.push(r.mean);
      buckets.set(key, b);
    }
    return [...buckets.values()]
      .sort((a, b) => a.start - b.start)
      .map((b) => ({
        start: b.start,
        end: b.end,
        change: b.change,
        sum: b.sum,
        state: b.sum,
        mean: b.means.length ? b.means.reduce((a, v) => a + v, 0) / b.means.length : null,
      }));
  };
  return {
    requests,
    async callWS(msg) {
      if (msg.type !== "recorder/statistics_during_period") throw new Error(`unexpected ${msg.type}`);
      requests.push(msg);
      const startMs = Date.parse(msg.start_time);
      const endMs = Date.parse(msg.end_time);
      const out = {};
      for (const id of msg.statistic_ids) {
        const rows = read(id, msg.period, startMs, endMs);
        if (rows.length) out[id] = rows;
      }
      return out;
    },
  };
}

/** Hourly rows of `value` for every Pacific hour in [fromMs, toMs). */
export function everyHour(fromMs, toMs, value = 1, extra = {}) {
  const rows = [];
  for (let t = fromMs; t < toMs; t += HOUR_MS) rows.push({ start: t, change: value, ...extra });
  return rows;
}

/** Number of whole hours in [startMs, endMs) that hold a row in `rows`. */
export function hoursIn(rows, startMs, endMs) {
  let n = 0;
  for (const r of rows) if (r.start >= startMs && r.start < endMs) n += 1;
  return n;
}
