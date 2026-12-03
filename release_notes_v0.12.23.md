# v0.12.23 — Hourly history no longer zeroed, safer logins and services

**Release type:** PATCH

## Why this update

On a day whose midnight hour used 12 kWh or more, the integration took that hour for a whole-day total from PGE and set the other 23 hours of the day to zero, on every import and at every start. Homes that charge an electric car or run heat overnight were the most likely to hit it.

This release also limits repeated logins when PGE keeps rejecting a token, reports a changed PGE password, makes every service admin-only, and fixes several smaller bugs in billing history, diagnostics and the services.

## Changes

**Usage history**
- Whole-day and whole-month totals from PGE are now told apart from real hourly values by where they came from, not by their size. A large midnight hour is never zeroed again.
- At the first start after the upgrade, the integration reads the recorder once and builds a record of the totals it already stored. Days that look damaged by the old rule are marked incomplete, so the next history sync downloads them again. If that first read fails, nothing is imported until a later read works; the sensors keep updating in the meantime.

**Login**
- After two logins in a row caused by PGE rejecting a fresh token, with no request accepted in between, logins pause for 15 minutes. A token less than a minute old is not replaced. This keeps the integration from being throttled or locked out by PGE.
- When PGE rejects the stored password (for example after it was changed on portlandgeneral.com), Home Assistant shows one reauthentication prompt and the password is not sent again until it is updated. Data keeps flowing on the saved refresh token in the meantime.
- Saving a renewed token no longer writes the stored password back into the config entry.

**Services**
- All PGE services are admin-only. A call from a non-admin user is refused. Automations and scripts are not affected.
- `pge_energy.refresh` without `entry_id` refreshes every account instead of failing, and its input is checked.
- `pge_energy.backfill` rejects an invalid date or a start after the end before anything starts. Before, a bad date blocked manual sync until the integration was reloaded.
- A backfill date without a time zone is read as Pacific time, and a date-only end covers that whole Pacific day.

**Billing history**
- Payment history events are imported before the checkpoint that skips them is saved, and all events of one hour are imported together.
- The page offset moves by the number of rows PGE actually sent, so a smaller page size on PGE's side skips nothing.
- An empty page in the middle of the history no longer marks it complete; the next sync retries it.
- Error messages from PGE's billing API are no longer copied into the log or the stored state. The log names the error code and field.

**Other**
- **Download diagnostics** works again. It failed with `AttributeError: 'HomeAssistant' object has no attribute 'version'`.
- The first start after an upgrade and the removal of an account no longer wait up to a minute for a statistics clean-up that had already finished.

**For contributors**
- CI runs a Python type check (mypy, with a baseline that can only shrink), a JavaScript check of the panel modules, and an end-to-end test on a real Home Assistant with a fake PGE: setup, the first sync, entity states, statistics, every service, diagnostics, unload and removal. CI installs with uv and keeps its caches, which halves the time of the test job.

This does not change Time of Day or billing calculations.

## After upgrading

- Expect one history sync after the first start: it downloads again the days the old rule damaged. Sync status shows its progress.
- A dashboard button that calls a PGE service as a non-admin user stops working. Run the action from an automation or script, or as an admin.
- A `pge_energy.backfill` call with a date that has no time zone now means Pacific time. Before, it used the server's time zone.

Tracked as #5, #13, #14, #15, #16, #45, #46, #47, #55, #61, #63, #64, #65, #70, #73 and #74.
