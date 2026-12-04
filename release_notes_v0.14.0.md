# v0.14.0 — Tokens stay on PGE's hosts; no more sensor statistics mirror; rates ship with releases

**Release type:** MINOR (an action, an event and an environment variable are removed, guessed API hosts are no longer tried, and the integration no longer writes the `sensor.pge_*` long-term statistics)

## Why this update

**Security.** Your PGE password, tokens and account data now go only to PGE's two API hosts, or to the address you set yourself. No request follows a redirect any more. The integration no longer guesses other host names when PGE's API is down.

**Home Assistant statistics.** Up to 0.13, the integration also wrote PGE's hourly rows into the long-term statistics of its own sensors (`sensor.pge_*`). Home Assistant compiles those statistics too. When a row the integration wrote met one Home Assistant was compiling, Home Assistant threw away that hour's statistics for every sensor in the install, not just PGE's. It then stopped catching up after a restart. The likely trigger was a Home Assistant that had been down overnight. From this version, the integration writes only its own `pge_energy:*` statistics. The Energy dashboard set up as the README says uses those and is not affected.

**Outages.** A server error at PGE or at Amazon's login service used to be reported as a failed login. It could also open a reauth prompt asking for a password that was fine. It is now a connection failure: the last data stays, and the next sync tries again.

**Rates.** The integration used to download PGE's tariff page and price-summary PDFs, read rates out of them, and use what it found to price the Time of Day estimates. Nothing checked that a number read from a PDF was right, and one fallback took the first number in the PDF that looked like a price. PGE changes its prices once or twice a year, so from this version the rates are built into the integration and updated with each release.

## Changes

**Security**
- **No redirects.** No request to PGE or to the login service follows a redirect. This covers the password login, the token exchange, usage, billing and bill PDF requests, and the host check. A redirect is treated like a host that is down, and the log names only the status and the target host.
- **Where tokens go.** Tokens go only to `api.portlandgeneral.com`, then `apix.portlandgeneral.com`, or to the API host you set under Configure, Sync settings (or `PGE_API_HOST`). The guessed names `api-gw`, `gw`, `portal`, `mobile` and `edge` are no longer tried. If PGE moves its API, set the new address there.
- **No foreign API host.** The environment variable `PGE_API_HOST_ALLOW_FOREIGN` is removed. An API host must be an `https` address on `portlandgeneral.com`.
- **`SECURITY.md` now says plainly** that the PGE email, password and tokens are stored unencrypted in Home Assistant's `.storage/core.config_entries`, which is part of every backup. It also says that the PGE account must have MFA off, so the password alone opens it. Keep backups encrypted and use a PGE password you use nowhere else.

**Outages and login errors**
- A server error at PGE or at the login service during login is a connection failure. It no longer counts as an authentication failure, and it does not open a reauth prompt. Only a refused login (HTTP 401) is an authentication failure.
- Token exchange and bill PDF requests move to the next API host on a server error. When every host has failed, the error names the real failure, for example "HTTP 503", instead of "probes: none".
- Setup, reauth and Update credentials now show "Failed to connect to PGE API" during an outage. Before, they showed an unknown error and logged a traceback.
- A 403 from PGE's token exchange or account discovery is a connection failure, and a 429 pauses logins for the time PGE asks (60 seconds if it does not say, at most 5 minutes). Neither opens a reauth prompt or moves to another API host. Before, it depended on whether the answer was JSON.
- A host that fails account discovery is marked failed, and the login moves to the next API host.
- The login service (Cognito) answering 403 or 429 now gets the password once. Before, a plain-text answer was retried up to five times, with the password each time. A 429 pauses logins; a 403 stops the login without a reauth prompt.
- After a failover away from `api.portlandgeneral.com`, the integration waits 24 hours before trying it again, instead of trying it on the next login.
- A 403 or 429 on a bill PDF stops the PDF downloads until the next sync. Before, every remaining bill tried every host and started its own retry wait.
- Setup, reauth and Update credentials say "Too many sign-in attempts. Wait a few minutes and try again." for a rate limit, instead of an unknown error.
- Rate-limit log lines name the service that answered (Cognito or PGE API).
- During an outage the login service gets the password once: a server error is not retried, and the password is sent again only when the connection never opened. A login that fails this way stops a history download, the retry of failed days and a sync's correction pass, leaving the days to fetch later instead of logging in again for every day. The bill PDF sync stops too and records `unavailable`, instead of starting a retry wait for every bill.
- A reauth prompt now opens through Home Assistant's own reauth path: one prompt at a time, plus the standard entry under Settings, Repairs, which the integration did not create before.

**Statistics**
- The integration no longer writes rows into the `sensor.pge_*` long-term statistics (Lifetime import, export, cost, compensation, outdoor temperature, and lifetime billed and payments). Home Assistant compiles them on its own from the sensors' states. They now move when a sync lands, not per PGE hour. State classes, statistic ids and entity ids do not change.
- After an interrupted import, the repair at start now also fixes the return and compensation sums. Before, it fixed only consumption and cost.
- Each import checks the sums it wrote, not only the values.
- The Current day and Yesterday sensors (energy, cost, return and compensation) now report `last_reset`, the start of the Pacific day their value describes. Without it, Home Assistant added the drop at each day change (30 kWh, then 25 kWh) to their long-term sum as a decrease of 5 instead of starting a new day at 25 (#99).
- Imports do less work. Outdoor temperature writes only the new hours instead of every stored hour after them. A sync no longer reads all stored history to find where to continue.
- `pge_energy.reset_import_checkpoint` now forgets only usage import progress: imported and failed days, the backfill range and the sync status. It keeps the bill PDF index, the manual Peak Time Rebate schedule and detection state, the snapshots used at start, the login cooldown, the API host, the one-time clean-ups and the billing history progress. Before, it dropped them too: indexed bill PDFs answered 404 and were downloaded again, and a manual Peak Time Rebate schedule was lost (#87).
- Each import is written once. The check after a write now waits until the recorder has saved it; before, it often read too early and wrote the rows a second time. A stuck recorder holds an import for at most a minute.
- Hourly imports (the regular sync, the hourly history download and the retry of failed days) no longer save the integration's import state to disk before each write. Only daily and monthly imports still do. A recovery marker left by an earlier version is still repaired once at start.
- If the disk stalls while Home Assistant reloads the integration, the integration's last saved state is now written once the disk recovers, instead of being dropped.
- The Account balance sensor reports the amount due, because the integration reads no separate balance field yet. The README and the data contract now say so.

**Rates**
- Time of Day and Basic rates now come from a dated rate list built into the integration. The integration no longer requests anything from portlandgeneral.com page-data addresses or assets.ctfassets.net for rates, and it no longer needs the `pypdf` package.
- The `pge_energy.refresh_tariffs` action and the `pge_energy_tariff_update` event are removed.
- The rates in this version are PGE's prices from 2026-07-08:
  - Time of Day: off-peak 8.93¢, mid-peak 16.70¢ and on-peak 43.13¢ per kWh;
  - Basic: 16.908¢ per kWh (Schedule 7 base plus Schedule 125).

  PGE's Time of Day page showed the same Time of Day prices on 2026-12-03.

**Time of Day sensors**
- `rate_source` and the per-period sources now read `catalog` instead of `default`.
- The Basic comparison rate is filled in (0.16908 USD/kWh from 2026-07-08) instead of empty, with `basic_rate_source: catalog`.
- New attributes `rate_effective_from` and `basic_rate_effective_from` show which entry of the rate list is in use.
- The sensors also update at Pacific midnight. A new rate, a weekend or a holiday now applies from the start of the day. Before, the weekend and holiday flags were stale from Friday 21:00 to Monday 07:00, so the panel said "Weekday schedule" on weekends.
- The update after a daylight-saving change no longer happens an hour off.
- The `tod_price` value does not change in this version.
- The `portal_fetched_at` attribute is removed. It showed when a portal rate snapshot was fetched, and nothing fetches one any more. The Time of Day vs Basic savings sensor reads PGE's rate comparison only.

**Panel**
- The "Tariff sources" block in Time of Day is replaced by **Rates used**: each rate entry with its effective date, its off-peak, mid-peak, on-peak and Basic prices in ¢/kWh, and the PGE page it came from.
- "How this was calculated" names the rate source in words ("PGE rates (bundled)", "manual override").
- At a glance no longer queries the recorder each time any entity in Home Assistant changes. It reads again when a sync completes, a new day starts, the statement changes, or you switch accounts.
- Chart expand buttons and chart view switches no longer act more than once after you switch accounts.
- An expanded chart is redrawn with the new data when a sync completes.
- An open panel keeps showing sync status and progress for an account after its integration entry reloads, for example after you save its settings.
- After a sync completes, the Billing, bill explainer, solar and load-shift charts keep working expand buttons, and charts read after the sync show the new data.

**Configure**
- The Time of Day rate fields under Sync settings explain how an override works:
  - a value replaces only that period on the sensors;
  - the panel estimate uses your rates only when all four are filled in.

  Leave them blank to use the rates of this version.

**Logs**
- One reload of the integration, for example after saving its settings, no longer logs "PGE reload loop detected" as an error. The error now appears from the third reload in a row.

## After upgrading

- **Actions and events.** An automation that calls `pge_energy.refresh_tariffs` stops at that step with an error; remove the step. An automation triggered by the `pge_energy_tariff_update` event will not fire again.
- **Old tariff file.** On the first start, the old file `.storage/pge_energy.tariffs` is deleted once. If it held a rate dated later than the rates in this version, the log shows one warning with that date and the rates. That rate was read from PGE's pages and may be wrong. Check it against PGE's published prices, and if it is right, enter it under Configure, Sync settings until a release includes it.
- **Price changes.** If PGE changes its prices before a release includes them, enter them under Configure, Sync settings, Time of Day rates.
- **API host.** If you set `PGE_API_HOST_ALLOW_FOREIGN`, or an API host outside `portlandgeneral.com`, it is now ignored with one warning in the log, and the integration uses PGE's hosts. Configure, Sync settings shows the field empty: save once to clear the old value. A host saved by an older version that is no longer tried is dropped at the first start, with one info line in the log.
- **Charts of `sensor.pge_*` statistics.** This applies only if you chart one of these, for example a Statistics graph card on Lifetime import. The rows older versions wrote there stay, and leave one jump in the sum around the last hour PGE had published before the upgrade. To remove it:
  1. open Developer Tools, Statistics, and find the sensor;
  2. choose **Adjust sum** at that hour;
  3. enter the jump with the opposite sign.

  For PGE's hourly history, chart the `pge_energy:*` statistic instead. Hours Home Assistant already lost for other sensors before this version are not recovered.
- **Browser.** Hard-refresh the browser once on `/pge` so the panel loads the new version.

## For contributors

- Coordinators live in `entry.runtime_data`. Code that has only an entry id finds them through `loaded_coordinator(s)`, which sees loaded entries only. `hass.data["pge_energy"]` is gone.
- New recorder tests:
  - `tests/recorder/row_counter.py` counts the rows each import writes and reads;
  - `test_entity_statistics_collision.py` guards #35;
  - `test_redirects.py` and `test_host_server_errors.py` run against local servers that stand in for PGE and Cognito.
- The import Store is saved only through `PGECoordinator.async_save_store`, which refuses once its coordinator is retired. A test fails on a new direct call to `async_save_import_state`.
- The import Store's slow-disk handling is one write task per entry, behind a per-entry lock. A caller waits at most one save timeout; saves made during a stall share one queued write, which lands the newest state once the stalled write ends.
- A test still running after 120 s dumps every thread's stack (`faulthandler_timeout`), and the CI suite step stops after 15 minutes.
- The mypy baseline is down to 40 known errors, and the frontend type baseline is empty.

Tracked as #4, #6, #7, #8, #9, #20, #35, #38, #39, #50, #53, #57, #84, #87, #96, #99, #100, #102, #106, #107, #110, #113, #125 and #130, and steps of #52.
