# v0.15.0 — Alerts for automations; net metering uses PGE's own query

**Release type:** MINOR (new alert types, four new entities per account, two repairs, and the rate comparison is removed)

## Why this update

**Alerts.** Up to 0.14, the only alerts were the four Peak Time Rebate ones. An automation could not tell when syncing had been failing for hours, when PGE wanted the password again, or when a new bill arrived. This release adds alerts for those, plus four entities and two repairs that show the same state on a dashboard or in Settings.

**Net metering and the rate comparison.** PGE rejected two of the integration's billing requests: the net metering details and the rate comparison between Time of Day and Basic. Both were written from guesses about PGE's API. The net metering request is now the one PGE's own website sends, copied from the website's public JavaScript. The rate comparison is removed, because PGE's website has no such request any more.

## Changes

**Alerts** (#202)
- New `pge_energy_alert` types, on the event bus like the Peak Time Rebate alerts:
  - `auth_failed` and `auth_recovered`;
  - `sync_failed` (the third failed usage poll in a row) and `sync_recovered`;
  - `billing_sync_failed` (the third failed billing sync in a row) and `billing_sync_recovered`;
  - `new_bill`;
  - `amount_due_changed`, with a `cause` of `new_bill`, `payment` or `other`;
  - `autopay_changed`;
  - `program_enrollment_changed`, sent only when two billing syncs in a row show the change.
- Nothing already there is announced. The first billing sync after the upgrade records the current bill, amount due, Auto Pay and programs as the starting point and sends nothing.
- Each alert is sent once. A restart or reload does not repeat it.
- No alert carries the account number, the login email, a token, an encrypted PGE id or text from PGE's servers. A failure is described by a fixed `reason`, such as `connection` or `rate_limited`.
- Four new entities per account, enabled by default:
  - **Alerts** (an event entity), which shows every alert in the logbook and history, Peak Time Rebate alerts included;
  - **Sync problem**, on while a usage, billing or login failure alert is open;
  - **Reauthentication required**, on while the login failure alert is open;
  - **Failed days**, the number of days that failed to download.
- Two warning repairs under Settings, System, Repairs:
  - **PGE has not synced for three days**, when the failures are not about the login (Home Assistant's own reauthentication repair covers those);
  - **PGE is asking for a CAPTCHA**, which the integration cannot answer.
- The README section "Alerts for automations" lists every payload and has two example automations.

**Billing** (#34)
- The Net metering sensor reads PGE's net metering details again. Its states:
  - `enrolled` once PGE has made the first net metering bill;
  - before that, the application's step: `application_received`, `review_in_progress`, `approval`, `meter_updates_and_inspection` or `solar_on`;
  - `not_enrolled` when PGE has no application;
  - `unknown` otherwise.
- Its attributes are the fields PGE's website shows: the application status and submit date, whether the first bill was made, and the month's billed energy, consumption, energy saving balances and excess generation. PGE's website labels them all kWh.
- If PGE rejects the net metering request again, the last known values stay. The log shows one warning, with no text from PGE's server, until PGE accepts the request again.
- The rate comparison request is removed. The **TOD vs Basic savings** sensor stays `unknown`, as it always was, and has no `rate_compare_*` attributes. The panel's Time of Day estimates come from the integration's own rates and do not change. #214 tracks whether PGE has another source for this figure.

**Panel**
- The Time of Day estimate compares with the Basic rate card. For an account not enrolled in Time of Day, its text said "billed energy", which it never compared with (#199).

**Logs**
- The log lines that follow a login cooldown say "login cooldown" instead of "Cognito". The cooldown can come from PGE's API as well. The warning that starts the cooldown still names the service that refused (#204).

**Documentation**
- The README describes the tabbed panel, every sensor and option, and the alerts (#200).

## After upgrading

- Restart Home Assistant when the repair asks.
- The first billing sync sends no alert. It records the current bill, amount due, Auto Pay and programs as the starting point for later alerts.
- The four new entities appear on each PGE device.
- The panel loads its new version without a hard refresh, because its module addresses changed with the version.
- On an account with no export to the grid and no net metering program, the integration does not send the net metering request, so the Net metering sensor does not change.

## For contributors

- Alerts: `alert_state.py` (the import Store field `alert_state`, kept by a checkpoint reset), `alert_lifecycle.py` (the bill, amount due, Auto Pay and program comparisons), `alert_manager.py` (its module docstring is the contract for every call site; it saves before it sends) and `issues.py` (the repairs). The rules and the test pitfalls are in the Alerts bullet of `AGENTS.md`. Docs: `docs/DATA_CONTRACT.md` and `docs/ARCHITECTURE.md`, Alerts.
- The end-to-end test has two new alert tests, and the fake PGE backend has switches for a new bill, Auto Pay, Time of Day enrollment and a failing usage answer.
- GraphQL documents now come from PGE's website. Its public JavaScript holds every document the website sends. `AGENTS.md` says how to read them. On 2026-12-11 the other billing documents matched it.
- A GraphQL HTTP 400 with a JSON body raises `PGEDocumentRejectedError`, a subclass of `PGEConnectionError`, so every existing handler treats it as before.
- `RateCompareSnapshot`, `get_rate_compare` and the websocket `tod.rate_compare` key are removed. An old Store's `rate_compare_snapshot` is dropped on the next save.
- `tests/components/pge_energy/test_store_save_coalescing.py` no longer depends on timing. It failed under heavy load because it waited fixed times instead of for the event (#110).
- `pyproject.toml` requires Python 3.14.2, the version the pinned Home Assistant needs (#198).

Issues #34, #110, #197, #198, #199, #202 and #204. Pull requests #200, #201, #203, #205, #206, #208, #209, #210, #211, #212, #213, #215, #216 and #217.
