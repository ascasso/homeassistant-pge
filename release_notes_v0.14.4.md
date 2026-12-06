# v0.14.4 — The fall-back day is downloaded hourly

**Release type:** PATCH

## Why this update

On the Pacific fall-back day (most recently 2026-11-01), 1:00 AM happens twice and the day has 25 hours. The integration could never download that day hourly. It read both 1:00 AM hours as the same hour, so the day failed its hourly check. The log showed `Hourly backfill day 2026-11-01 invalid (gap)`, and the day was stored as one daily total. The panel and the Energy dashboard had no hourly detail for that day. Live, PGE sends the 1:00 AM hour only once for that day.

This release also fixes problems that were open as issues. A day where PGE leaves an hour empty could lose its hourly detail. A history sync could stop later updates from saving recent hours. A failed login during a billing update led to more logins. A history sync that could not start always reported an authentication failure. The Published week chart stayed hidden after the fall-back day.

The panel's Usage totals could include usage from outside the selected range, because Home Assistant returns whole days and months for those reads. This release keeps every total, chart and table inside the range, makes Last cycle the previous statement with its own dates, and fixes the Analytics year calendars and the Time of Day estimate around the fall-back day. A live check on the owner's install found the first of these.

## Changes

**History**
- The fall-back day is downloaded hourly now. PGE sends 1:00 AM once for that day. The second 1:00 AM is kept as an empty hour, with no usage or cost, the same way the integration keeps an hour PGE has no reading for. Nothing is made up and nothing is set to zero. If PGE ever sends both 1:00 AM hours, each one goes on its own hour.
- A fall-back day already stored as a daily total is downloaded again, hourly, by the automatic history sync after a start. Its hourly values replace the daily total; they are not added to it. If that download fails, the next start tries again.
- A daily total can no longer overwrite a fall-back day that was downloaded hourly.
- A day where PGE sends an hour with no reading keeps its hourly values when a daily total for it arrives later. Before, such a day never counted as fully downloaded. A daily total that arrived later (after part of an hourly save failed, or after `reset_import_checkpoint`) set the real hours to zero and put the whole day on midnight. On accounts with solar, that day's export was counted twice. The integration now remembers which hours PGE sent empty. Days stored by older versions are checked once, at the first start after the upgrade. The day's total is the sum of its hours, which can be a little below PGE's daily figure (#170).
- A history sync no longer stops later scheduled updates from saving recent hours. Before, the updates that followed a history sync stayed tied to it. Once another history sync started, each scheduled update fetched the latest hours but did not save them, and the log showed `correction import deferred`, until that sync ended (#178). That message now names its only remaining cause: `correction import deferred: the entry is unloading` (#140).
- A history sync no longer marks days done with nothing saved when one of its daily downloads has to wait. Those days stay open for the next sync, and the sync status ends with `daily import deferred` (#170).
- `reset_import_checkpoint` no longer runs while the integration cannot read its stored history. The reset then changes nothing, and the log says `reset_import_checkpoint failed: Import checkpoint not reset: ... Try again later.` A reset at that moment would have lost track of which stored days need protecting (#170).

**Billing and login**
- A billing update stops at the first failed login. Before, each later step of the same update (program details, the bill estimate, net metering, the rate comparison) tried its own login, so one login outage could send several logins to PGE. The last known billing values stay, as before (#142).
- When a history sync cannot start because the login fails, its status now says why: `rate limited`, `login failed` (the login service could not be reached), `authentication failed`, or `unexpected error`. Before, every case showed "Authentication failed" (#141).

**Panel**
- The Published week chart shows again for the week with the fall-back day. It stayed hidden because PGE sends that day's 1:00 AM hour once (#172).
- Usage totals match the selected range. Before, the Day bars and the Range accounting totals could include usage from outside it: one day in Day mode showed two days, and a range longer than 45 days counted the whole first and last month. The same range now gives the same total in Hour, Day and Month, and the older and newer arrows move a range by whole days (#186).
- The custom range fields on the Usage and Time of Day tabs are Pacific time, whatever time zone the browser is in. Before, one day typed in a browser set to another zone covered two days in Day and Month (#186).
- This cycle starts on the statement date in every view. A statement date PGE sends without a time started the Hour view, and the At a glance cycle figures, at 4 or 5 PM the day before (#186).
- Range accounting shows no total when it could not read the exact values, and its caption says so. Before, it could show a sum of a thinned-out series (#186).
- A Time of Day range that contains the fall-back day shows its estimate again. PGE sends that day's 1:00 AM hour once, so the range counted as incomplete: the Time of Day tab showed the coverage message, and the TOD delta and Sankey charts would have stayed hidden until November 2027 (#187).
- A year chip on the Analytics calendars shows the whole year. Before, it showed only part of it, and a temperature could sit on the wrong day. Every year with stored history has a chip now, whichever window is selected (#188).
- Last cycle is the previous statement, with its own dates, on the Usage and Time of Day tabs. Before, it was the length of the current statement counted back from its start, so it covered the wrong days whenever two statements differed in length. Until the previous statement's dates are known, the range is marked "(approximate)". An open panel picks up new statement dates without a reload (#189).

**Documentation**
- The README now says how updates arrive. A new release shows at the top of the Settings page and under Settings → System → Updates. For a repository added from a link, the Marketplace looks for new releases only while a GitHub account is connected to it. Restart when the repair asks. Do not remove and add the integration to update, because removal deletes its history.

## After upgrading

- Restart Home Assistant when the repair asks. With automatic history sync on (Configure → Sync settings, "Auto backfill on setup", on by default), November 1 is downloaded hourly after the restart. With it off, open Manual sync and run **Backfill missing history**.
- One warning in the log for that day is expected: `Hourly backfill day 2026-11-01 complete_with_gap — 1 explicit null interval(s); ...`. It is the empty second 1:00 AM.
- The day's total can change a little: it becomes the sum of PGE's hourly values. If PGE's single 1:00 AM value covers only one of the two hours, the day ends up about one hour of usage below PGE's daily figure (#171).
- At the first start, the integration checks the days it already stored for hours PGE sent empty. It only reads the stored statistics and changes none of them. With info logging on, the log shows one line: `Null-hour record built from stored rows: N of M completed day(s) have hours PGE sent as null`. If the database cannot be read at that moment, the check runs again at the next start.

- Last cycle is marked "(approximate)" until the first billing update after the upgrade has read the previous statement's dates. On most installs that is the next scheduled update.
- Usage totals for a range can be lower than before the upgrade. The old totals included days outside the range.

## For contributors

- `api.py::_resolve_repeated_hours` runs on HOURLY rows in response order. A second row with the same repeated start moves to the standard-time instant. A single one gets an explicit null hour at that instant when the hour after it is in the response.
- New `time_util` helpers: `is_fall_back_day`, `is_repeated_pacific_time`, `is_second_repeated_hour` and `second_pacific_occurrence`.
- `statistics._is_complete_hourly_day` treats the second 01:00 as optional.
- `backfill.async_reopen_fall_back_days` runs at every start with no flag. It stops matching once the hourly import retires the `daily` record.
- Docs: `docs/DATA_CONTRACT.md` (HOURLY, fall-back) and `docs/ARCHITECTURE.md` (Tiered history item 8; later items renumbered).
- An independent review of the fall-back fix proved two defects before merge. Both are fixed with regression tests.
- Null hours (#170): the import Store field `hourly_null_hours` is written by `statistics.record_hourly_null_hours` in the import transaction and counted by `_is_complete_hourly_day`. For older days, the one-time `statistics.async_migrate_null_hours` (flag `null_hours_migration_done`, True on a new Store) infers it from missing `_consumption` rows. Until it succeeds, an import with DAILY or MONTHLY rows returns `RECORD_PENDING` (`coordinator.async_null_hours_ready_locked`). A checkpoint reset builds both one-time records first and raises `UpdateFailed` while either read fails. A deferred DAILY batch skips the MONTHLY tier (`backfill._DailyTierReport`). Three independent review rounds; every finding has a regression test.
- The backfill run generation is a context variable, which tasks and timers copy. `_async_run_backfill` unbinds it before its final refresh request, and `_async_update_data` runs every poll with none bound (#178).
- `billing_api.ends_billing_sync` and `PGEBillingApiClient.login_error` let only a failed login end the billing sync. An authentication error read from an answer still soft-fails its own operation, because PGE rejects the rate comparison live (#34). `backfill._backfill_error_reason` names a job-start stop like a mid-run one (#141, #142).
- `pacificDayHasAllHours` in `chart-gallery.js` checks each Pacific day by distinct hour starts, with the second fall-back 01:00 optional (#172).
- Home Assistant widens a `day`, `week`, `month` or `year` statistics read to whole periods in its own time zone. `fetchStatisticSeries` and `sumStatisticChange` drop rows that start at or after the requested end, `tests/recorder/test_statistics_period_alignment.py` pins the widening on a real recorder, and Range accounting sums exact rows only (`computeUsageAccounting`). `tests/frontend/ha_recorder_standin.mjs` is the stand-in the panel tests read from (#186).
- `isSecondRepeatedPacificHour` in `data.js` is the one check for the fall-back day's optional hour, used by `estimatePlanCostSeries`, `pacificDayHasAllHours` and `overnightFloorDays` (#187).
- A thinned-out `fetchStatisticSeries` result picks its points once (`lttbIndices`) and returns every field at them. The heatmap year chips reuse the weather gallery's day read (`peekStatisticSeries`) and read only the years before it (#188).
- The import Store keeps statement dates in `billing_statements` and `billing_statements_known_for`. The account payload carries `billing_statements`, `previous_statement_known` and `statements_revision`, and the sync message carries `statements_revision`. `lastCycleWindow` in `data.js` picks the window (#189).
- Each of #186, #188 and #189 had an independent review of two or three rounds before its pull request; each round proved defects that were then fixed with tests.
- Follow-ups: #171 and #173 from the fall-back fix; #179 and #183, older bugs found during this batch. #186 came from a live check of the panel, and #187 to #189 from an audit of the same cause.

Issues #19, #140, #141, #142, #168, #170, #172, #178, #186, #187, #188 and #189. Pull requests #167, #169, #174, #180, #181, #182, #184, #190, #191, #192 and #193.
