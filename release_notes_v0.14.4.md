# v0.14.4 — The fall-back day is downloaded hourly

**Release type:** PATCH

## Why this update

On the Pacific fall-back day (most recently 2026-11-01), 1:00 AM happens twice and the day has 25 hours. The integration could never download that day hourly. It read both 1:00 AM hours as the same hour, so the day failed its hourly check. The log showed `Hourly backfill day 2026-11-01 invalid (gap)`, and the day was stored as one daily total. The panel and the Energy dashboard had no hourly detail for that day. Live, PGE sends the 1:00 AM hour only once for that day.

## Changes

**History**
- The fall-back day is downloaded hourly now. PGE sends 1:00 AM once for that day. The second 1:00 AM is kept as an empty hour, with no usage or cost, the same way the integration keeps an hour PGE has no reading for. Nothing is made up and nothing is set to zero. If PGE ever sends both 1:00 AM hours, each one goes on its own hour.
- A fall-back day already stored as a daily total is downloaded again, hourly, by the automatic history sync after a start. Its hourly values replace the daily total; they are not added to it. If that download fails, the next start tries again.
- A daily total can no longer overwrite a fall-back day that was downloaded hourly.

**Documentation**
- The README now says how updates arrive. A new release shows at the top of the Settings page and under Settings → System → Updates. For a repository added from a link, the Marketplace looks for new releases only while a GitHub account is connected to it. Restart when the repair asks. Do not remove and add the integration to update, because removal deletes its history.

## After upgrading

- Restart Home Assistant when the repair asks. With automatic history sync on (Configure → Sync settings, "Auto backfill on setup", on by default), November 1 is downloaded hourly after the restart. With it off, open Manual sync and run **Backfill missing history**.
- One warning in the log for that day is expected: `Hourly backfill day 2026-11-01 complete_with_gap — 1 explicit null interval(s); ...`. It is the empty second 1:00 AM.
- The day's total can change a little: it becomes the sum of PGE's hourly values. If PGE's single 1:00 AM value covers only one of the two hours, the day ends up about one hour of usage below PGE's daily figure (#171).

## For contributors

- `api.py::_resolve_repeated_hours` runs on HOURLY rows in response order. A second row with the same repeated start moves to the standard-time instant. A single one gets an explicit null hour at that instant when the hour after it is in the response.
- New `time_util` helpers: `is_fall_back_day`, `is_repeated_pacific_time`, `is_second_repeated_hour` and `second_pacific_occurrence`.
- `statistics._is_complete_hourly_day` treats the second 01:00 as optional.
- `backfill.async_reopen_fall_back_days` runs at every start with no flag. It stops matching once the hourly import retires the `daily` record.
- Docs: `docs/DATA_CONTRACT.md` (HOURLY, fall-back) and `docs/ARCHITECTURE.md` (Tiered history item 8; later items renumbered).
- An independent review proved two defects before merge. Both are fixed with regression tests.
- Follow-ups: #170, #171, #172 and #173.

Issues #19 and #168. Pull requests #167, #169 and #174.
