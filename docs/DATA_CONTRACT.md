# PGE GraphQL API Data Contract

## Endpoint

Usage, billing GraphQL, the Apigee token exchange, and bill PDF download share one resolved origin. The preferred origin is `https://api.portlandgeneral.com`. `https://apix.portlandgeneral.com` is the second preference. No other host is tried, and tokens go only to these two or to the operator pin (fork issue 7). When both fail, the poll soft-fails as a host failure.

Before credentials are sent, the resolver probes `POST {origin}/pg-token-implicit-aws/token` with header `idp_access_token: probe`. HTTP 401, 403, 429, or any 2xx means the host is alive. HTTP 502, 503, and 504 are host failures. No request (probe, Cognito, token exchange, account discovery, GraphQL, bill PDF) follows a redirect: a 3xx is a host failure, the same as a 503, and one WARNING names only the status and the `Location` hostname, so an operator can pin a new PGE host under Configure, API host. A redirect from Cognito fails the login as a connection error without a retry. Any other status is a host failure only when the body is not JSON. A 401 during token exchange, including a text/plain 401, is an auth failure and does not fail over. A 5xx during token exchange is a host failure whether the body is JSON or not. Token exchange and account discovery read a 403 or 429 by its status, whatever the body (fork issue 113): a 403 is a connection error and a 429 a rate limit, and neither fails over. A host failure during account discovery (no answer, a redirect, a 5xx, a body that is not JSON) marks the host failed and repeats the token exchange on the next host, so the bearer only goes to the host that issued it; a 401 there is an auth failure. When no host is left, the error names the last host's failure (for example its 503 or redirect), not the empty probe sweep. A JSON 401 still reaches Cognito challenge and rate-limit classification. The shared poster does not turn every HTTP 401 into an auth error before that classification. GraphQL introspection and the billing and bill-PDF fallback URLs use the calling entry's resolver, not another entry's sticky host. Two host failures open a cooldown (30 minutes, doubling, capped at 4 hours). The preferred host is still probed once in a cycle when that cooldown would otherwise leave no configured host, or when it is the only configured host cooling down. Each config entry keeps its own resolver. The sticky host is rechecked against the preferred origin every 24 hours, counted from the preferred host's last failure.

An operator can pin an `https` origin with `PGE_API_HOST` or Configure, Sync settings, API host. The environment variable wins. A pin is still probed. A dead pin is skipped. The pin must be under `.portlandgeneral.com`. Any other value is ignored with one WARNING and the listed hosts are used (fork issue 8). At load, a saved sticky host, last-known-good host, or cooldown for a host that is neither listed nor the current pin (for example a label guessed by 0.13) is dropped with one INFO line.

```none
POST {resolved-origin}/pge-graphql
```

## Required Headers

| Header               | Value                                 |
| -------------------- | ------------------------------------- |
| `Authorization`      | `Bearer <token>`                      |
| `aws_graphql_server` | `graphql_server`                      |
| `Content-Type`       | `application/json`                    |
| `Origin`             | `https://widget.portlandgeneral.com`  |
| `Referer`            | `https://widget.portlandgeneral.com/` |

## Operation

**Name:** `GetUsageCompare`

## Query

```graphql
query GetUsageCompare($params: GetUsageCompareParams!) {
  getUsageCompare(params: $params) {
    isCustomerEnrolledInTOD
    acctType
    totalKwhUsage
    totalKwhCost
    hourlyUsageList | dailyUsageList | monthlyUsageList {
      efficientSimilarHomesKwh
      intervalTime
      kwh
      intervalSize
      usageStatus
      rank
      similarHomesKwh
      amount
      startDate
      endDate
      temperature
    }
  }
}
```

The returned usage list field depends on the `displayMode` parameter:

| `displayMode` | Field returned     |
| ------------- | ------------------ |
| `HOURLY`      | `hourlyUsageList`  |
| `DAILY`       | `dailyUsageList`   |
| `MONTHLY`     | `monthlyUsageList` |

## Variables

```json
{
  "params": {
    "startDate": "2026-06-07T00:00:00.000Z",
    "endDate": "2026-07-06T23:59:59.999Z",
    "displayMode": "HOURLY | DAILY | MONTHLY",
    "accountId": "<account_id>",
    "encryptedPersonId": "<encrypted_person_id>"
  }
}
```

## Response Structure

### Top-level fields

| Field                     | Type           | Example     |
| ------------------------- | -------------- | ----------- |
| `isCustomerEnrolledInTOD` | boolean        | `true`      |
| `acctType`                | string         | `"RES"`     |
| `totalKwhUsage`           | string or null | `"1234.56"` |
| `totalKwhCost`            | string or null | `"234.56"`  |

### Usage list item fields (common)

| Field                      | Type             |
| -------------------------- | ---------------- |
| `intervalTime`             | string           |
| `kwh`                      | string (decimal) |
| `amount`                   | float or integer |
| `intervalSize`             | integer or null  |
| `usageStatus`              | string or null   |
| `temperature`              | string or null   |
| `startDate`                | string or null   |
| `endDate`                  | string or null   |
| `similarHomesKwh`          | string or null   |
| `efficientSimilarHomesKwh` | string or null   |
| `rank`                     | null             |

### Grid import / export (signed HOURLY usage, v0.8.0)

Generating-account capture ([#5](https://github.com/spencerthayer/homeassistant-pge/issues/5)) established that HOURLY `getUsageCompare` is a **signed net-flow** series:

- Positive `kwh` / `amount` → grid import / import cost
- Negative `kwh` / `amount` → grid export / export compensation
- `usageStatus` remains `"kWh-Delivered"` for both signs (not a direction discriminator)
- One row per interval start (`max_rows_per_start = 1`); no separate delivered/received rows
- Explicit `kwh: null` (with timestamp) is an unavailable sample — keep the start for day contiguity, skip energy/cost writes, preserve temperature when present, and mark the closed day `complete_with_gap` so backfill does not loop through failing DAILY/MONTHLY tiers
- DAILY/MONTHLY net totals must **not** fabricate gross `_return` / `_compensation` (offsetting import+export inside the period is lost). MONTHLY rows with `kwh=0` and positive `amount` are fixed/base charges into `_cost` only

Published statistics:

| Direction | External statistic | Notes |
| --- | --- | --- |
| Grid import | `pge_energy:<account_key>_consumption` | non-negative; HA Energy grid consumption; display name `PGE <account> grid consumption`. Sensor label `Lifetime import` (`sensor.pge_<account>_energy`) is the lifetime total. |
| Grid export | `pge_energy:<account_key>_return` | non-negative; HOURLY signed rows only; display name `PGE <account> return to grid`. Sensor label `Lifetime export`. |
| Import cost | `pge_energy:<account_key>_cost` | `max(0, amount)`; display name `PGE <account> energy cost`. Sensor label `Lifetime cost`. |
| Export compensation | `pge_energy:<account_key>_compensation` | only when hourly `kwh < 0` and `amount < 0`; display name `PGE <account> export compensation`. Sensor label `Lifetime compensation`. |

A one-time Store-gated migration (`signed_usage_split_migration_done`) rewrites proven fine-grained negative `_consumption` / `_cost` states into `_return` / `_compensation`. Coarse monthly lumps are left alone when source grain cannot be proven.

**Panel projection (v0.9.1):** `/pge` never mutates recorder series. `projectDirectionalUsage` builds a view model at each grain: grid flow = `consumption − return` (positive import / negative export); net interval amount = `cost − compensation` only when the selected range contains at least one **positive** compensation credit (`> 0`), otherwise import cost. A zero-only compensation series stays in import-cost mode. Missing compensation for a whole range is not treated as zero credit. This is an interval estimate — not PGE’s statement credit bank (`getNetMeteringDetails` monthly buckets are published separately as diagnostic fields).

`getNetMeteringDetails` monthly bucket fields (see its section below) are fetched best-effort when solar return history or a net-metering program row is present; units/signs stay diagnostic until generating-account UAT confirms them. They must not rewrite `_cost` / `_compensation`.

The default-off `capture_graphql_diagnostics` switch remains available for follow-up captures; it does not change production import.

---

## Display Mode Details

### HOURLY

| Field                      | Value                                                                                                      |
| -------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `intervalTime`             | `"DD-MON-YYYY HH:MM:SS"` format — **local time** in `America/Los_Angeles` (e.g., `"01-JUL-2025 00:00:00"`) |
| `intervalSize`             | `900` (integer, minutes)                                                                                   |
| `kwh`                      | string (decimal, e.g., `"1.57"`)                                                                           |
| `amount`                   | float (e.g., `0.29`)                                                                                       |
| `usageStatus`              | `"kWh-Delivered"`                                                                                          |
| `temperature`              | string (integer, Fahrenheit) or `null`                                                                     |
| `startDate`                | `null`                                                                                                     |
| `endDate`                  | `null`                                                                                                     |
| `similarHomesKwh`          | `null`                                                                                                     |
| `efficientSimilarHomesKwh` | `null`                                                                                                     |
| `rank`                     | `null`                                                                                                     |

- **Rows returned:** ~25 per closed day — 24 local-day hours **plus** a +1 boundary hour whose start equals `day_end` exactly. Consumers must filter interval starts to `[day_start, day_end)` and dedupe the shared boundary hour across adjacent day fetches.
- **Retention:** ~1 year back from current date
- **DST fall-back (first Sunday of November, 25 hours):** `intervalTime` has no offset, so both 01:00 hours read `"DD-NOV-YYYY 01:00:00"`. Live on 2026-11-01 PGE sent that hour **once**: 24 rows for the day plus the boundary row. (Inferred from the log of 2026-12-05: the day failed hourly validation with `gap`, not `duplicate_starts`, and nothing drops rows before the validator.) A response with two 01:00 rows has not been seen. The parser (`api.py::_resolve_repeated_hours`, HOURLY only, in response order) places them:
  - A wall time that occurs twice parses to its first (daylight-time) instant, 08:00 UTC on 2026-11-01. A second row with that same start moves to the second (standard-time) instant, 09:00 UTC. A third or later duplicate, and any duplicate of a time that is not repeated, stays where it is, so validation still reports `duplicate_starts`.
  - A repeated start seen once, with nothing at the second instant and a row starting one hour after it (10:00 UTC) anywhere in the response, gets an explicit null row at the second instant (`kwh`, `amount`, `temperature`, `usageStatus` null, `intervalSize` copied). The day then validates `complete_with_gap`, like any hour PGE returns with a null `kwh`: no energy or cost is written for it and nothing becomes zero. Without the following hour (a tip inside the repeated hour) nothing is added. One INFO line names the local date.
  - The rule relies on PGE's ascending row order (the +1 boundary row comes last): "second" is second in the response.
  - The second 01:00 hour then has no recorder row. A stored fall-back day still counts as complete hourly detail without it, so a later DAILY total for the day is rejected.
  - The `/pge` panel applies the same rule (`isSecondRepeatedPacificHour` in `frontend/data.js`, fork issue 187): the published-week chart, the local Time of Day estimate (`estimatePlanCostSeries`), and the overnight baseload history treat that hour as optional when it has no row, and only that hour.
  - Before this rule the day failed hourly validation and the DAILY tier parked one total on its midnight row. At each start such days inside the hourly window are reopened until an hourly download replaces the total (`docs/ARCHITECTURE.md`, Tiered history item 8). A net-exporting fall-back day parked with a zero DAILY total has no record and is not reopened (fork issue 173). The published-week chart treats the second 01:00 hour as optional, so it shows for the week after fall-back too (fork issue 172).
- **Null hours on an ordinary day:** PGE sometimes returns a closed hour with `kwh: null` (seen live: 6 such hours on 2025-12-17). The day validates `complete_with_gap` and those hours get no recorder row. When the day is imported as complete, the import Store records their UTC starts by Pacific date (`hourly_null_hours`, fork issue 170), and a stored day missing only recorded null hours counts as complete hourly detail, so a later DAILY total for it is rejected instead of zeroing the real hours. A later complete hourly import of the day replaces its entry. A day still being published comes back with missing rows (validation reason `gap`), not null rows, so it is not complete and is never recorded; the poll and the backfill already rely on this when they complete a `complete_with_gap` day. The day's total is then the sum of its hours, which can be lower than PGE's DAILY figure when that figure includes the null hours (the trade-off accepted for the fall-back day, fork issue 171). Days completed hourly before the record existed get their entries from a one-time migration that reads the stored rows and takes the hours with no row for null hours, with the rules and limits in `docs/ARCHITECTURE.md`, Tiered history item 5.
- **DST spring-forward (Mar 8):** expect 24 rows including the boundary hour (23 in-range after filter)
- **`totalKwhUsage` / `totalKwhCost`:** often `null` for HOURLY — do not rely on response totals; sum interval `kwh` / `amount` instead

### DAILY

| Field                      | Value                                                                                       |
| -------------------------- | ------------------------------------------------------------------------------------------- |
| `intervalTime`             | `"YYYY-MM-DD-00.00.00"` format (e.g., `"2026-06-07-00.00.00"`)                              |
| `startDate`                | ISO 8601 UTC (e.g., `"2026-06-07T07:00:00.000Z"`) — note: 7-hour offset from local midnight |
| `endDate`                  | ISO 8601 UTC (e.g., `"2026-06-08T07:00:00.000Z"`)                                           |
| `intervalSize`             | `null`                                                                                      |
| `kwh`                      | string (e.g., `"47.0"`)                                                                     |
| `amount`                   | integer (e.g., `10`)                                                                        |
| `usageStatus`              | `null`                                                                                      |
| `temperature`              | string (float, e.g., `"56.96"`) or `null`                                                   |
| `similarHomesKwh`          | string or `null`                                                                            |
| `efficientSimilarHomesKwh` | string or `null`                                                                            |
| `rank`                     | `null`                                                                                      |

- **Rows returned:** ~31 per successful chunk
- **Retention:** ~5 years back
- **Short windows:** DAILY ranges under ~31 days may hard-error with GraphQL `"Something unexpected happened"`. For live validation prefer HOURLY (yesterday) or a DAILY window ≥ ~31 days.
- **`totalKwhUsage` / `totalKwhCost`:** typically populated for DAILY (unlike HOURLY/MONTHLY)

### MONTHLY

| Field                      | Value                          |
| -------------------------- | ------------------------------ |
| `intervalTime`             | `"YYYY-MM-DD-00.00.00"` format |
| `startDate`                | ISO 8601 UTC                   |
| `endDate`                  | ISO 8601 UTC                   |
| `intervalSize`             | `null`                         |
| `kwh`                      | string                         |
| `amount`                   | integer (sometimes `0`)        |
| `usageStatus`              | `null`                         |
| `temperature`              | `null`                         |
| `similarHomesKwh`          | string or `null`               |
| `efficientSimilarHomesKwh` | string or `null`               |
| `rank`                     | `null`                         |

- **Rows returned:** latest ~12 **billing periods** relative to the requested **end** (not absolute “always newest”). Page the window backwards for older history via `get_monthly_usage_paged`.
- **Gotcha:** requesting `end = last incomplete day` can omit the open billing cycle that still covers that day (live: `end=2021-07-31` returned periods through `2021-06-08` only, dropping `2021-07-08→2021-08-06`). Backfill must page from **yesterday** back to the gap start.
- **Bounds:** periods are billing cycles, not calendar months — day coverage uses raw `startDate`/`endDate`; statistic placement uses calendar-month starts.
- **Retention:** oldest observed ~2019-11 for this account; days before the oldest period have no PGE history.
- **`totalKwhUsage` / `totalKwhCost`:** often `null` for MONTHLY — sum period rows instead

---

## Home Assistant consumption of this contract

- **Setup validation:** HOURLY yesterday (not short DAILY).
- **Poll / correction:** HOURLY one local day per request; clip starts to `[day_start, day_end)`.
  - Scheduled poll (default every **4 hours** from **00:00** America/Los_Angeles) always re-fetches the correction window, including while history backfill is importing older days (`import_lock` serializes writes; do not skip the fetch).
  - A successful response containing no hours or only a contiguous prefix from Pacific midnight for yesterday means **waiting for publication**. Import available hours and keep the date incomplete for two-hour catch-up. Once it is older than yesterday it counts as a failure if still incomplete. Missing interior hours, duplicate starts, request errors and recorder failures are not publication lag.
  - Outside backfill, a poll with usage and no current correction or billing errors can also retry one failed date before the window, rotating within the configured hourly history. Only a validated full day gets a separate recorder import. These historical hours do not change the retained tip, correction bounds or response totals. A failed import keeps the date eligible for retry.
  - The newest closed day inside `hourly_backfill_days` stays on the hourly tier: DAILY/MONTHLY must neither import nor complete it while hourly has not validated. Older gaps still fall through to DAILY/MONTHLY.
- **History backfill (tiered):**
  1. HOURLY for newest `hourly_backfill_days` (newest incomplete local day first — do not walk 2019→yesterday while the tip stalls)
  2. DAILY for older gaps (request windows padded to ≥31 days)
  3. MONTHLY via `get_monthly_usage_paged` from **yesterday** back through the gap; mark days before the oldest period complete (no PGE history); mark billing-period-covered days complete even if month-start statistic import conflicts with finer hourly rows
  - **Do not import MONTHLY into `_consumption`/`_cost` when that calendar month already has any completed finer day** — still close the gap days. Parking a full billing-period total on month-start atop hourly rows double-counts (live: 2025-09-01 showed 677 kWh = 648 monthly lump + ~29 hourly).
  - **Coarse/fine rows never count the same energy twice.** A DAILY total sits on the Pacific-midnight row and a MONTHLY total on midnight of the 1st, in the hourly series. A total is never recognized by its size: a real hourly value can be any size. Incoming rows carry their `resolution`; a stored midnight row is a total only when the import Store record (`coarse_kwh_dates` / `coarse_cost_dates`) lists its date and it is the only non-zero row of that day. Complete incoming hourly days (23/24/25 hours, where an hour PGE returned with a null kWh counts) replace a total; an incoming midnight value equal to the stored midnight row, with another incoming hour carrying energy, shows the stored row is an hour and not a total; otherwise partial hours defer to a DAILY total (written as zero) and retire a MONTHLY total; an incoming DAILY total never replaces a complete stored hourly day; an incoming MONTHLY total is not written over a day whose finer rows carry energy, nor into a calendar month where another day already carries energy. Cumulative `sum` is rebuilt from the predecessor anchor.
  - Backfill writes the record ahead of the import in the durable `dirty_from` save. When the stored rows do not show a total, a record entry changes nothing and is dropped. An entry whose import failed, on a day that has a total's shape by chance (one non-zero midnight row), defers incoming partial hours of that day until an import carries the same midnight value plus another hour with energy, or a complete day. A checkpoint reset keeps the record, and builds it first: it is refused while the one-time migration below cannot read the recorder, because that migration takes a lone midnight value for a DAILY total only on a completed day.
  - One-time migration (`coarse_provenance_migration_done`) builds the record from stored shapes before the first poll after upgrade, reads the recorder only, and removes from `completed_local_dates` the days the old size rule damaged (one midnight value, other hours zero) so a history sync downloads them again.
- Daily import rows use local-midnight starts; monthly use calendar month starts for external sum statistics **only when the month has no finer history**.
- Interval `temperature` (when present) is imported as external statistic `pge_energy:<account_key>_temperature` (mean °F, no cumulative sum) alongside `_consumption` / `_cost`.
- Nothing is written on the `sensor.pge_*` statistic ids (since 0.14.0, fork issues 35 and 52): Home Assistant alone compiles them from the sensors' states. Rows that 0.13 and older wrote there stay; they leave one sum jump at the last hour they covered (README, Energy Dashboard).
- User controls: Configure → Sync settings (`docs/HA_SETTINGS_HISTORY.md`).

## Account / billing / programs (structured)

Same resolved Apigee GraphQL path (`/pge-graphql`) and bearer as usage. Prefer portal Origin/Referer (`https://portlandgeneral.com`). Implemented in `billing_api.py`.

**A failed login ends the billing sync (fork issue 142).** Every operation asks `PGEAuthManager` for its token, so after a failed login each later operation would try its own login. The best-effort operations below (program detail ops, open-cycle estimates, net metering) therefore let a failed login through (`billing_api.ends_billing_sync`): any error the auth manager raised for the client (`PGEBillingApiClient.login_error`; this covers a rejected password, MFA, CAPTCHA, a token rejected again, and a running login cooldown), a login connection error (`PGELoginConnectionError`), or a login rate limit (a `PGERateLimitError` with a `service`; only a login sets one). The whole sync then soft-fails: `billing_last_error` is set, the last-good snapshots stay, and later steps (lifetime totals, bill PDFs) wait for the next sync. An authentication error raised from an answer is not a failed login: net metering still soft-fails on a 401 that the renewal did not fix, and on a GraphQL error whose message reads as auth (the classifier matches substrings such as "token"). The program detail ops and the estimates never caught authentication errors, so any of them still ends the sync there. Any other failure of one operation (GraphQL or schema error, HTTP 403, a GraphQL HTTP 429, an API host that cannot be reached) still soft-fails that operation only.

### Account discovery (credential setup / renew)

Credential login discovers which account numbers belong to the login **before** usage validation:

1. `getAccountInfo` — returns `accountMeta` plus each group's `defaultAccount.accountNumber` only (non-default accounts are not selected by the document).
2. `getAccountDetailList` with `groupId: "ALL_ACCTS"` and `accountStatus: "ACTIVE"` — portal account-switcher source; returns every ACTIVE `accounts[].accountNumber` (paging limit 50). **Gated:** skipped when `accountMeta.totalAccounts` is known and ≤ the number of discovered group defaults (common single-account case — avoids an extra round-trip on every login/renewal); unknown `totalAccounts` still enumerates. Discovery uses a **minimal** document (`totalCount`, `accounts { accountNumber encryptedPersonId }`) — the full billing document stays with billing sync.
3. Merge: union of defaults + detail-list rows (exact-string dedupe, defaults first). Soft-fail transient detail-list errors and keep defaults so single-account flows never regress; MFA/CAPTCHA challenges on the detail-list call fail closed (`PGEMfaUnsupportedError` / `PGECaptchaUnsupportedError`).
4. Config flow still requires the user-entered number to match a discovered id (exact or digits-only). Empty discovery still accepts the typed value for usage validation.

**Caveat:** discovery keeps `accountStatus: "ACTIVE"`. Inactive/closed accounts that remain browsable on the portal may still fail with `account_not_found` until a separate status strategy is justified.

### `getAccountDetailList` (`AccountDetailListParams!`)

- **Purpose:** account summary, latest bill details, Auto Pay / paperless flags, encrypted account / person / premise / SA ids; also used to **enumerate ACTIVE accounts** during credential discovery (`portal_auth`).
- **Typical variables:** `{ accountStatus: "ACTIVE", groupId: "ALL_ACCTS", paging, sort, filter }`.
- **Key fields:** `billInfo.{amountDue,dueDate,lastPaymentAmount,lastPaymentDate,billDetails…}`, `autoPay.isEnrolled`, `isPaperlessBillEnrolled.result`, `premiseInfo[].encryptedPremiseId`, `saDetails[].{encryptedSAId,saStatus}`, `viewBillAverageTemperature.currentBillingPeriod.averageTemperature`.
- **Premise and service agreement (fork issue 221):** the program requests take the first premise holding an `ACTIVE` or `PENDINGSTART` agreement and its first `ACTIVE` agreement, as PGE's website does (`select_premise_and_agreement`). A premise can list a `STOPPED` agreement first, for example after a Time of Day enrollment started a new one; with it, PGE answered every program request for the stopped agreement (Time of Day read as not enrolled). With no status, the first premise and agreement are kept.
- **Identity note:** AccountDetail `encryptedAccountNumber` can differ from `getAccountInfo` group defaults — prefer AccountDetail for programs/history.
- **Multi-account:** logins with multiple ACTIVE accounts return multiple `accounts[]` rows (issue #20).

### Nested `AccountDetail.paymentHistory` (`PaymentHistoryParams`)

- **Purpose:** BILL + PAYMENT ledger (amount due / paid, kWh, period bounds, encrypted bill id).
- **Paging:** `php.pagingParams.{limit,offset}` + `sortDirection: "DESC"`; `totalDetailsRecords` is the full count (~tens of rows for typical residential).
- **Page size:** the largest `limit` PGE honors is unknown. The integration asks for 15 rows and moves the offset by the number of rows the server sent, never by the requested count, so a smaller cap skips nothing (fork issue 70). The events of one UTC hour are imported together, because the recorder replaces each hour's total; the last hour on a page is read again with the next page. An empty response before the offset reaches `totalDetailsRecords` is not the end of the feed: the run stops there, keeps the saved offset, and the next sync retries. After three runs in a row that end this way (`billing_history_empty_runs` in the import Store) the page is accepted as the end and one WARNING is logged, so an overstated total cannot keep the history open.
- **Account match:** multi-account logins return multiple `accounts[]` rows — select by plaintext `accountNumber` and/or `encryptedAccountNumber` for the bound entry; never assume `accounts[0]`. Unmatched targets raise (no silent first-account fallback). List paging limit is 50.
- **Do not use** `getViewPaymentHistoryChargeSummary` — live portal returns opaque GraphQL errors; nested history is the working path.
- **WAF note:** keep the paymentHistory field selection compact (one-line selection); some multiline documents have returned HTTP 403 from Apigee.
- **Refresh after complete:** once the ledger checkpoint is complete, only the newest page is re-read (without its last hour when that hour may continue on the next page); older bill/payment corrections are not re-fetched (`reset_import_checkpoint` keeps the ledger checkpoint; only a new import Store re-pages). An empty response to that refresh changes nothing.
- **Statement dates:** the start and end of each BILL row, and of the account snapshot's current bill, are kept in the import Store field `billing_statements` (the newest 13 by start, UTC ISO, dates only; a zero-dollar statement counts). One rule decides the end kept for one start: the snapshot's current bill wins over any ledger row (it is recorded before the walk, so also when the walk fails or stops early), and among the ledger rows of one walk the row nearest the top of the payment history wins (a walk records each page top row first and skips a start it already settled). A same-start pair split across two pages of one walk keeps the upper row; split across two syncs of a resumed first walk, the older row read later replaces it, which only reaches statements below the newest page, because once the walk is complete each sync re-reads the newest page. The import Store field `billing_statements_known_for` is the current statement's start for which a walk that began at offset 0 was decided true by `PreviousStatementScan` (`billing_statements.py`). Going down from the top across every response of that walk, BILL rows that are the current statement are passed over (a start within 12 hours of the current start, a period lying mostly after it, or a later period); the first other BILL-typed row decides. With valid dates it is the statement directly before the current one, so the list holds it: true. Without valid dates (PGE types every non-payment row as a bill, so an adjustment counts) it decides false, and no row below it can change that. A response with a row that did not parse decides false while nothing is decided yet, because that row's place is lost. With nothing decided, the walk reaching the end of the history means PGE lists no earlier statement, but only when that response carried a positive `totalDetailsRecords` (`PaymentHistoryPage.total_reported`); without it `total` is just the row count, and the end reached by the empty-page rule never counts. The decision is the same whichever page of the walk holds the deciding row. The mark is only ever set: a later walk decided false for the same current statement does not clear it, because the list still holds the statement the earlier walk found. An older Store, a walk resuming deep in the history, a current statement for which no walk was decided true yet, and a new current statement before such a walk leave it unset or naming another start. They feed `billing_statements` and `previous_statement_known` in `pge_energy/accounts` for the panel's Last cycle preset (fork issue 189). `reset_import_checkpoint` keeps both fields; a Store from before them has none until the next billing sync.

### `getEnergyTrackerData` (`EnergyTrackerDataParams`) — open-cycle estimates

Backs the portal “Current Use” card (est. current charges, billing-cycle day, est. next bill range). Verified live 2026-07-24 against the card values.

- **Variables:** `{ params: { encryptedAccountNumber, encryptedPersonId } }` — both `String`, both from `getAccountDetailList.accounts[]` for the bound account.
- **Fields:** `detailsAvailable`, `hasMoreThan15DaysOfData`, `details.{billingCycleDay, numberOfBillingDays, billToDateAmount, minProjectedAmount, maxProjectedAmount}`, `currentBillingPeriod.totalKwh`, `previousBillingPeriod.totalKwh`.
- **Portal rendering:** amounts are floored to whole dollars in the UI (`$186.3` → `$186`); the API returns cents.
- **Companion op:** `getEnergyTrackerUserInfo(encryptedAccountNumber: String)` → `{ mainAccountPersonId, premiseIds }` returned `null` for a residential account and is not required.
- **Gate:** `getAccountDetails.pgeEnergyTracker.energyTrackerInfo.showEnergyTracker` plus `detailsAvailable` control whether the portal shows the card.
- **Discrepancy note:** `currentBillingPeriod.totalKwh` does not match a raw sum of imported hourly intervals over the same open period (live sample: 358 vs ~554 kWh) — treat these estimates as a separate PGE-provided series, not a cross-check of interval imports.
- **Probe:** packaged CLI `billing-snapshot` / live portal Current Use card (maintainer notes in `docs/LIVE_TESTING.md`).
- **HA import:** fetched in `billing_sync` after the ledger, soft-failing to the previous value; surfaced as sensors (`est_current_charges`, `est_next_bill_min`/`_max`, `billing_cycle_day`, `billing_cycle_total_days`) and panel “PGE est.” cards. No statistics are published — these are estimates that get revised daily.

### `getTimeOfDayPricingDetails` — REMOVED (v0.9.1)

This speculative GraphQL operation was never verified against a live portal and has been removed. The `get_tod_pricing` API method and its billing-sync caller `_async_fetch_tod_snapshot` no longer exist.

- **Resolution (0.14, fork issues 20 and 50):** `tod_pricing.resolve_rate_card(overrides, now)` is the only resolver. Per TOD period: a positive account override (`tod_rate_off_peak`/`_mid_peak`/`_on_peak`), then the bundled catalog row effective on the Pacific date of `now` (source `catalog`); before the first row (a wrong clock) the earliest row with source `default`. Basic (`_basic_service`): override, then the catalog row, then none. The portal `TodSnapshot` and its Store field `tod_snapshot` are gone (fork issue 57; an old Store's key is ignored and dropped on the next save), and so is `DEFAULT_TOD_RATES`. Period definitions, holiday rules, and the offline engine live in `tod_schedule.py`; the catalog is in `tod_tariff.py` (see Bundled rate catalog below).
- **Replacement ops:** `getTimeOfDayEnrollmentDetails` now carries `annualLookBackEarnedCredit`, `offPeakCharges`, `midPeakCharges`, `onPeakCharges`, `planSavings` as diagnostic attributes on the TOD binary sensor. It is not used to derive per-period ¢/kWh rates. `getRateCompare` was removed in fork issue 34 (next section).

### `getRateCompare` — REMOVED (fork issue 34)

PGE's schema rejected the document with HTTP 400 (fields `touTotal`, `basicTotal`, `savings`, `comparisonPeriod`, and the variable type), and the portal's own JavaScript bundle has no rate compare query at all (checked 2026-12-11), so there is no document to copy. The call, `RateCompareSnapshot`, and the Store field `rate_compare_snapshot` are gone; an old Store's key is ignored and dropped on the next save. The websocket `tod` payload no longer has a `rate_compare` block. It never had data: the request failed on every sync since v0.9.1. The portal's real comparison is `getAccountDetails` `timeOfDayInfo` (fork issue 214, next section), which now feeds `sensor.pge_*_tod_vs_basic_savings` and the panel's official card.

- **Panel local estimate (v0.10.0):** `/pge#tod` uses `estimatePlanCostSeries` with effective-dated catalog rates for a dual-source local estimate (TOD vs Basic). `reconcilePlanComparison` compares it with PGE's figure only when both name the same Pacific days; PGE's summary covers its compared bills (dated by bill date only), so the hero says "Not comparable: PGE's comparison covers N bills, not this window", or "PGE has no official comparison for this account yet" while there is none. `detectFlatPortalRates` provides diagnostic flat-rate warnings. `todEnrollmentVerdict` drives the hero. A **Rates used** disclosure lists each bundled catalog row (effective date, off/mid/on and Basic ¢, source link with `verified_on`). Energy charges only — fees/taxes/adjustments omitted.

### `getAccountDetails` `timeOfDayInfo` (`AccountDetailParams!`) — fork issue 214

- **Purpose:** PGE's own Time of Day vs Basic comparison, the one the portal shows under "Your estimated savings". Not `getRateCompare` and not `planSavings`.
- **Document:** copied verbatim from the portal's JavaScript bundle on 2026-12-12 (`GET_ACCOUNT_DETAILS_TOD_SUMMARY` in `billing_api.py`); copy any change from there, never guess fields. Operation name `getAccountDetails`.
- **Variables:** `{ params: { accountNumberList: [ { accountNumber, encryptedPersonId } ] } }`: the plain account number of the entry and the encrypted person id from `getAccountDetailList`. The answer is a list of accounts; the entry whose `accountNumber` matches (digits compared) is read.
- **Fields:** `timeOfDayInfo.enrollmentStatus` (`Enrolled` on an enrolled account), `eligibility { isEligible ineligibilityType }`, and `timeOfDaySummaryInfo { basicBillAmount todBillAmount deltaBasicToTodAmount numberOfCalculatedBills totalNumberOfBills timeofDaySummaryDetails { billDate basicBillAmount todBillAmount } }`, all USD. `accountId`, `accountNumber`, and the premise and service agreement ids are requested (the portal's document) but never kept.
- **Sign:** the portal shows `$` + `abs(deltaBasicToTodAmount)`, headed "Your estimated savings on Basic service" when the delta is below zero and "Your estimated savings" otherwise. So a positive delta means Time of Day cost less than Basic over the compared bills (savings with Time of Day); a negative one means Basic would have cost less. For an enrolled account the Basic figures are PGE's estimate; the portal shows the same component to customers not enrolled, where the Time of Day figures are PGE's estimate. The chart plots `timeofDaySummaryDetails` sorted by bill date, the last 12 kept.
- **Null summary:** a null `timeOfDaySummaryInfo` is a valid answer: PGE has no comparison yet (the portal asks to check back after a full month and the first Time of Day bill). It is stored as such and the sensor goes `unknown`.
- **Live status:** an enrolled account answered with a null summary on 2026-12-12. No non-null answer has been seen live: the parsing of a summary is tested only with constructed data, and its first live sample should be checked against the portal's card.
- **HA import:** `billing_sync` step 5, after the programs and before net metering, best-effort (`PGEBillingApiClient.get_tod_summary`). A failed request (GraphQL error, HTTP 400 `PGEDocumentRejectedError`, 403, GraphQL 429, host failure, an auth error read from an answer) or an answer without the account keeps the last-good snapshot and logs at DEBUG only; a failed login ends the billing sync (`ends_billing_sync`). Amounts must be finite and counts whole; a bill row needs a valid date (kept as the calendar date PGE wrote, `YYYY-MM-DD`). Stored in the import Store field `tod_summary_snapshot` (`TodSummarySnapshot.to_dict()`, kept by a checkpoint reset) and rehydrated at load.
- **Surfaces:** `sensor.pge_*_tod_vs_basic_savings` (state `deltaBasicToTodAmount`, monetary, no state class; attributes `basic_bill_amount`, `tod_bill_amount`, `number_of_calculated_bills`, `total_number_of_bills`, `bills` oldest first, plus the rate card attributes). The websocket `tod` payload sets `savings_total` to the delta, `savings_source` to `pge_tod_summary`, and `tod_summary` to the summary fields (`null` while none); the panel's **PGE TOD vs Basic savings** card states the sign in words.

### `getSmartChargingEnrollmentDetails` (`SmartChargingEnrollmentDetailsParams!`) — v0.9.1+

- **Purpose:** EV Smart Charging program detail.
- **Variables:** `{ params: { encryptedAccountNumber } }`.
- **Fields:** `enrollmentStatus`, `cardType`, `lastSeasonEarnedCredit`, `activeSeason { name start end }`.
- **Failure policy:** best-effort program detail; soft-fails to `None`.

### `getSmartBatteryDetails` (`SmartBatteryDetailsParams!`) — v0.9.1+

- **Purpose:** Smart Battery Pilot program detail.
- **Variables:** `{ params: { encryptedServiceAgreementId } }`.
- **Fields:** `isEnrolled`, `cardType`, `currentBillCreditAmount`, `currentBillKwh`, `ytdCreditAmount`, `ytdKwh`, `peakTimeSeason { seasonCategory season startDate endDate }`.
- **Failure policy:** best-effort; no monetary/kWh sensors are derived — fields are diagnostic attributes only.

### `getNetMeteringDetails` (`NetMeteringDetailsParams!`) — v0.9.1+

- **Purpose:** net-metering account detail (diagnostic, gated on solar return history).
- **Variables:** `{ params: { encryptedAccountId, encryptedPremiseId } }`.
- **Document (fork issue 34):** the portal's own, copied from its JavaScript bundle on 2026-12-11 (operation `GetNetMeteringDetails`): `application { status submitDate }`, `isFirstBillGenerated`, `monthlyBill { billedEnergyThisMonth consumption energySavingAccountBalance energySavingBalance excessGeneration }`. The fields sent before (`isEnrolled`, `cardType`, `currentBalance`, `lastStatementCredit`, `annualTrueUpDate`, `yearToDateGeneration`, `yearToDateExport`) were rejected with HTTP 400 on every call, so no account ever got data. The portal passes the encrypted account number as `encryptedAccountId`, as this integration does.
- **Attributes:** flattened to `application_status`, `application_submit_date`, `is_first_bill_generated`, `billed_energy_this_month`, `consumption`, `energy_saving_account_balance`, `energy_saving_balance`, `excess_generation` on the diagnostic `sensor.pge_*_net_metering` (`billing_models.NET_METERING_FIELDS`); nothing else in the answer is kept, and an old Store's keys from the rejected document are dropped at load. Values stay raw. The portal labels every `monthlyBill` value in kWh and shows a negative `energySavingBalance` as a deposit, any other value as a withdrawal; no unit or sign is applied until an account with solar export confirms them.
- **Sensor state:** `enrolled` once `isFirstBillGenerated` is true (the portal then shows the monthly balance card); otherwise the application status in lower case (`application_received`, `review_in_progress`, `approval`, `meter_updates_and_inspection`, `solar_on`, the portal's values), or `unknown` for an application with no status; `not_enrolled` when PGE says no bill and sends no application; `unknown` when it sends neither.
- **Failure policy:** best-effort; soft-fails to last-good. Only called when lifetime return > 0 or a net-metering program row exists. A null/missing payload, or a payload whose fields are all null, parses as an empty/blank snapshot and **does not** overwrite a previously valid snapshot. An HTTP 400 with a JSON body (`PGEDocumentRejectedError`, a `PGEConnectionError`) means PGE refused the document: the first one logs a WARNING with no server text (a variable error can echo the encrypted ids), and the detail and later rejections log at DEBUG. An accepted answer re-arms the WARNING; so does a reload. A rejected document cannot be a silent steady state again.

### Programs

- **Status:** `getProgramsEnrollmentStatusDetails` with `{ encryptedAccountNumber, encryptedPremiseId, encryptedSaId }`.
- **Detail ops (best-effort):** Peak Time (`encryptedAccountNumber` + `ptrMockServerDate: ""`; extended v0.9.1 with `peakTimeEvents`, `seasonalDates`, `lastPTRSeason`, `nextPTRSeason`), Renewables (`encryptedServiceAgreementId`), TOD (`encryptedAccountNumber` + `encryptedServiceAgreementId`; extended v0.9.1 with `annualLookBackEarnedCredit`, `offPeakCharges`, `midPeakCharges`, `onPeakCharges`, `planSavings`), Smart Thermostat (`encryptedAccountNumber`), EV Smart Charging (`encryptedAccountNumber`, v0.9.1+), Smart Battery Pilot (`encryptedServiceAgreementId`, v0.9.1+).
- **Program matching:** status list keyword matching plus `_program_list_lookup` for Smart Charging (`EV_SMART_CHARGING` aliases) and Smart Battery (`SMART_BATTERY_PILOT` aliases). Every program row preserves `is_eligible` from the enrollment status list; per-program eligibility (`*_eligible`) is surfaced as an `is_eligible` attribute on each program binary sensor (PTR, Green Future, TOD, Smart Thermostat, Habitat Support, Smart Charging, Smart Battery) so the panel can distinguish "Eligible" from "Not enrolled".
- **HA import:** enrollment flags + YTD / on-bill flex earnings; dual-publish mean series for YTD savings. `next_ptr_event_date` sensor exposes the nearest future PTR event from sorted/deduped `peakTimeEvents`. Bill PDF download is opt-in (`download_bill_pdfs`, v0.7+).
- **Manual window alerts:** PGE has no upcoming-event API, so a window entered with `pge_energy.set_ptr_event` drives `binary_sensor.*_ptr_event_active` and three `pge_energy_alert` events: `ptr_event_starting` 15 minutes before the start, `ptr_event_active` at the start, `ptr_event_ended` at the end. Each carries `entry_id`, `account_key`, `source: manual`, `label`, `start` and `end`, and is sent at most once per window. A timer that is late (a wall-clock step forward, a host suspend) is covered by a 5-minute recheck (fork issue 157), so an alert is at most about 5 minutes late. A warning that would come after the start, or a start that would come after the end, is skipped and logged instead. An instant already past when the window is set, or when Home Assistant starts, gets no alert. Before 0.14.3 the timer callbacks ran in a worker thread and no window alert was sent at all. The operations and account alerts share the same event: see [Alerts](#alerts-pge_energy_alert).

### Bill PDF REST download (shipped v0.7.0; parsing removed in v0.13.0)

- **Download:** `POST {resolved-origin}/pge-bill-api/pdf/bills` with the Apigee bearer, portal Origin/Referer, and `{ encryptedBillId, isSummary: false, isNonDetailed: false }` for the detailed form.
- **No parsing (v0.13.0, fork issue 51):** the files are stored and served, never read. A response is accepted only when it starts with `%PDF-` and is at most 10 MiB (`BILL_PDF_MAX_BYTES`); its SHA-256 and size go into the Store record. Bill amounts and kWh come from GraphQL (`_bill_amount`, `_bill_kwh`, `current_bill_amount`, `bill_current_charges`).
- **Store index (`bill_pdf_index`, Store v2, no version bump in 0.13):** per bill date `{bill_date, encrypted_bill_id, files{form: {form, relpath, source_sha256, byte_size, fetched_at}}, attempts_by_form{form: {status, attempted_at, count}}}`. Fields written by the parser (`expected_*`, `normalized_by_form`, `parse_attempts_by_form`, `canonical_form`, `statistics_imported_at`, `page_count`) are not read and disappear at the next save; `files` and `relpath` load unchanged. Top level: `bill_pdf_last_success`, `bill_pdf_last_error` (`not_found`, `download_failed`, `write_failed`, `auth_failed`, `forbidden`, `rate_limited`, `unavailable`; cleared by a sync with no failure and no bill still waiting), `bill_pdf_parse_cleanup_done`.
- **Download set and retry wait:** the newest N statements in the index (N from `bill_pdf_retention`: 1, `bill_pdf_rolling_count`, or all), plus a `download_bill_pdf` date. A file on disk is kept by an existence check, without a download or a read. After `not_found`, `download_failed`, or `write_failed` the next try waits `min(12 h x 2^(count-1), 7 days)` per bill and form; a success or a new `encrypted_bill_id` clears it and `force` skips it. An auth error, an HTTP 403 (`forbidden`), a rate-limit error, or an outage (`unavailable`: a login that failed with a connection error, or no PGE API host left after a transport failure, a timeout, a server answer, or a redirect; fork issue 130) stops that sync's downloads without starting a wait. An answer about one bill (a JSON 4xx or 5xx from a live host, a body that is not a PDF) is still `download_failed` for that bill.
- **Retention:** after the downloads, the files of the newest N statements that have a file in the configured form are kept, plus a `download_bill_pdf` date until the next sync. Any other file in the account's folder is deleted, and its record leaves the index. So with `latest`, the previous statement's file stays until the new one is on disk.
- **Summary:** `{bill_date, form, path, url}` of the newest statement with a file in the configured form. It is rebuilt from the Store at load (with `include_billing` and `download_bill_pdfs` on) and after each PDF sync, and feeds `pdf_url` / `pdf_path` / `bill_pdf_form` on the current bill sensors and `bill_pdf` in `pge_energy/accounts`.
- **Files and access:** files live under `<config>/pge_energy/<account_key>/bills/<YYYY-MM-DD>_<form>.pdf`, outside `www/`. `BillPdfFileRecord.relpath` in Store (`pge_energy/<account_key>/bills/<file>`) is relative to the config directory. The same string was relative to `www/` up to 0.12.21, so the stored index needs no migration. At every entry setup, files still under `www/pge_energy/<account_key>/bills/` are moved to the new folder and the old copies deleted (`async_migrate_legacy_bill_pdfs`, soft-fail). That covers the entry's own account and every other account folder left under `www/pge_energy/`. The only HTTP access is `GET /api/pge_energy/bill_pdf/<entry_id>/<file>` (`bill_pdf_view.py`): admin login required, HTTP 401 otherwise, HTTP 404 for an entry that is not loaded or a file that is not in that entry's index. The current-bill sensor attribute `pdf_url` and `bill_pdf.url` in `pge_energy/accounts` hold that path, never a `/local/…` link. `pdf_path` and `bill_pdf.path` hold the relpath.

### Removed bill PDF statistics and entities (v0.13.0)

0.7 to 0.12 imported 18 external sum series per account when parsing reconciled: `_bill_pdf_amount_due`, `_bill_pdf_total_kwh`, plus 16 USD line items (`_bill_pdf_payment_received`, `_balance_forward`, `_previous_amount_due`, `_energy_delivery_charges`, `_basic_charge`, `_energy_use_charge`, `_transmission_charge`, `_distribution_charge`, `_power_cost_adjustment`, `_regulatory_adjustments`, `_state_pass_throughs`, `_program_charges`, `_green_future_charge`, `_taxes_and_investments`, `_local_tax`, `_public_purpose_charge`), and registered 17 sensors (unique ids `<account_key>_bill_pdf_parse_status` and `<account_key>_bill_pdf_<line item>`). `bill_pdf_cleanup.async_remove_bill_pdf_parse_artifacts` removes the 17 registry entries and clears the 18 statistics once per entry (`bill_pdf_parse_cleanup_done`) after the first poll of a start, whatever the options; a start whose first poll hit refused credentials or the reload breaker runs it at a later start. An exception leaves the flag unset and retries at the next start; a recorder that does not answer in 60 s logs a warning and the flag is set. Entry removal also clears the 18 ids (`LEGACY_BILL_PDF_STATISTIC_SUFFIXES` in `entry_statistic_ids`).

### Billing statistics suffixes

External `pge_energy:<account_key>_*` series: `_account_balance`, `_amount_due`, `_last_payment_amount`, `_bill_avg_temperature`, `_ytd_program_savings` (mean); `_bill_amount`, `_bill_kwh`, `_payment_amount` (sum from ledger). `_account_balance` and the Account balance sensor hold `billInfo.amountDue`, the same value as `_amount_due`, until a separate balance field is confirmed live (fork issue 100). Mean series are **external-only** — snapshot-stamped rows are never mirrored onto recorder entity statistics because HA Core's `compile_statistics` does a plain INSERT for the same hour and logs `UNIQUE constraint failed: statistics.metadata_id, statistics.start_ts` ("Blocked attempt to insert duplicated statistic rows") against a pre-seeded slot. Since 0.14.0 the `_bill_amount` / `_payment_amount` sum series are external-only too: the old mirror onto `sensor.pge_*_lifetime_billed` / `_lifetime_payments` collided the same way after a downtime (fork issue 35).

### Bundled rate catalog (0.14+, fork issue 50)

- **Purpose:** effective-dated TOD and Basic comparison rates for the TOD sensors and the panel's local estimate. They ship only with integration releases. Nothing fetches or stores rates at runtime: the tariff updater (`tariff_updater.py`, `tariff_sources.py`, `tariff_store.py`), the `pge_energy.refresh_tariffs` action, and the `pge_energy_tariff_update` event were removed, and with them every request to the portlandgeneral.com page-data URLs and to `assets.ctfassets.net`. Do not reintroduce fetching.
- **Rows:** `_TOD_ROWS` (consumer USD/kWh including Schedule 125, as on PGE's Time of Day page) and `_BASIC_ROWS` (one flat rate per row: Schedule 7 base energy plus Schedule 125, not tiered) in `tod_tariff.py`. Each row carries `SourceInfo(url, title, verified_on)`. Lookup: `tod_rate_card_at` / `basic_comparison_rate_at` pick the newest row effective on the Pacific date.
- **Upgrade clean-up:** `tariff_cleanup.async_remove_legacy_tariff_store` deletes `.storage/pge_energy.tariffs` once per start (top-level `hass.data` guard, soft-fail at debug). If that file held a TOD or Basic row dated after the newest bundled row, one WARNING names the date and its rates (no account data), so the owner can enter them under Configure until a release carries them.
- **Sensor wake:** `TodPricingCoordinator` recomputes at the earlier of the next period transition and the next Pacific midnight, scheduled with `async_track_point_in_utc_time` on the UTC instant, so a row effective at midnight and the weekend/holiday flags apply at the start of the day, and a daylight-saving night does not shift the wake. Home Assistant arms that timer on the event loop's monotonic clock and corrects only a call that comes too early. A wall-clock step forward after arming (a start before time sync) or a host suspend makes the wake late by that amount. So the coordinator also rechecks every 5 minutes (fork issue 151). Each recheck recomputes the period, the holiday and weekend flags, the rate card and the next transition from the wall clock, and arms the wake again. The sensors are updated only when one of those values or the Pacific date changed; the date counts because the Current day and Yesterday totals roll over on that update. When a recompute runs more than 10 seconds after the armed wake, one WARNING names the instant it was due and the period before and after. The recheck does not use `update_interval`: the coordinator has no listeners of its own, so Home Assistant would never arm it, and the per-entry "disable polling" preference would switch it off.
- **Overrides:** Configure → Sync settings → Time of Day rates. On the sensors each period override replaces only that period; the panel estimate uses overrides only when all four (three periods and Basic) are set (`override_scope: "entire_range"`).

**Maintainer procedure for a PGE price change**

1. Rates live only in `custom_components/pge_energy/tod_tariff.py`: `_TOD_ROWS` and `_BASIC_ROWS`. Nothing fetches them. When PGE announces new prices, add rows in a release.
2. **Time of Day:** append a `TodTariffRow` with `effective_from` (the PGE effective date, `YYYY-MM-DD`, Pacific); `off_peak`, `mid_peak`, `on_peak` in USD/kWh as published on PGE's Time of Day page (consumer price including Schedule 125, not the Schedule 7 base); `source=SourceInfo(url=<https PGE page or PDF>, title=..., verified_on=<today>)`.
3. **Basic:** if it changed, append a `BasicComparisonRow` with `base_rate` (Schedule 7 base energy), `schedule_125`, and `rate` = their sum, from that date's Standard Service price-summary PDF.
4. Rows stay in ascending date order. Never edit or delete an older row, because past hours are priced with it. A correction for the same date replaces that row in the same pull request, with a note.
5. Add the same tuple to the pinned list in `tests/components/pge_energy/test_tod_tariff.py`. That deliberate double entry catches typos. Then run `pytest tests/components/pge_energy/test_tod_tariff.py tests/components/pge_energy/test_tod_pricing.py`.
6. Add a release-notes line. The usual version bump on `develop` covers it; the panel needs no change, because rates arrive over the websocket.
7. Until the release ships, users can enter the new rates under Configure, Sync settings.

### Websocket `tod` payload (v0.10.0+)

The `tod` block in `pge_energy/accounts` is enriched with:

- `enrolled` — boolean | null from `ProgramsSnapshot.time_of_day_enrolled` (dataclass field; not a dict `.get`)
- `catalogs` — `{ tod: [...], basic: [...] }`, always the bundled catalog rows; each row's `source` is `{ url, title, verified_on }` (0.14 dropped `effective_date`, `observed_at`, `sha256`, `parser_version`)
- `basic_comparison_rate`, `basic_comparison_source`, `basic_comparison_effective_from`, `basic_comparison_component_basis`, `basic_comparison_exclusions` — from the same rate card as the sensors (`basic_comparison_rate` equals `basic_rate`)
- `rate_source`, `sources` — `override` | `catalog` | `default` (no `portal` since 0.14)
- `override_rates` — only valid configured period overrides (positive values)
- `override_scope` — `"entire_range"` when all four overrides (three periods and Basic) are set, else null
- `tariff_status` was removed in 0.14 (fork issue 50)

## Alerts (`pge_energy_alert`)

Fork issue 202. `alerts.async_fire_pge_alert` fires the bus event `pge_energy_alert` with `alert_type` plus the payload. When the payload has an `entry_id`, the same alert goes to that entry's **Alerts** event entity through the dispatcher signal `pge_energy_alert_<entry_id>`; the entity shows `event_type` and the payload without `entry_id` and `alert_type`. Its `event_types` are the 14 types in `const.ALERT_TYPES`. A type outside that list still reaches the bus but not the entity (`EventEntity._trigger_event` raises, and the entity drops it at DEBUG).

**No identifiers or server text.** Every payload carries `alert_type`, `entry_id`, `account_key` (the opaque key, not the account number) and `source`, then type-specific fields: fixed categories, dates, amounts, kWh and flags. Never the login email, the account number, a token, an encrypted PGE id, or message text from PGE (`billing_last_error`, `Last API error` and `Sync last error` keep that text; no alert copies it). Alert log lines name only the alert type, a bill date and the first 8 characters of the entry id.

Formats: `since`, `last_success` and the stored `last_alert_at` are UTC ISO timestamps (`2026-07-22T19:04:00.123456+00:00`). Dates are `YYYY-MM-DD`: a `billDetails` date (Pacific midnight on the wire) is its Pacific date, and a date-only portal value (`billInfo.dueDate` `07/30/2026`, which `billing_api._parse_date` reads as midnight UTC) keeps its calendar date (`alert_lifecycle.portal_date`). Amounts are USD, compared and sent as whole cents (`to_cents`, half away from zero), so `150.25`, never `150.2500001`.

| `alert_type` | `source` | Fields | Sent by |
| --- | --- | --- | --- |
| `auth_failed` | `login` | `reason` (`password_rejected`, `auth`, `mfa_unsupported`), `since` | `PGECoordinator._request_reauth` (every reauth request, including each poll while the password stays rejected or PGE asks a background login for an SMS code, `mfa_unsupported`) and the two MFA branches; once per streak |
| `auth_recovered` | `login` | `since` | The poll got a token at its start (a login, or a kept bearer that is not yet due), PGE then accepted a usage request of that poll (`_auth_recovery_pending`), and `auth_manager.password_rejected` and `password_mfa_required` are still False at that moment, after `auth_failed` |
| `sync_failed` | `poll` | `reason`, `failed_polls`, `since`, `last_success` (`freshness.last_successful_update`, or null) | `note_poll_failed` at the `SYNC_FAILURE_ALERT_POLLS` (3) failed poll in a row; once per streak |
| `sync_recovered` | `poll` | `since`, `failed_polls` (the streak's final count) | `note_poll_succeeded` at the final `return` of a poll that ran (partial polls included), after `sync_failed` |
| `billing_sync_failed` | `billing` | `reason`, `failed_syncs`, `since`, `last_success` (`billing_freshness.last_success`, or null) | The billing sync's `except`, at the `BILLING_FAILURE_ALERT_SYNCS` (3) failed sync in a row |
| `billing_sync_recovered` | `billing` | `since`, `failed_syncs` | After the success block's Store save, after `billing_sync_failed` |
| `new_bill` | `billing` | `bill_date` (the bill's key: `bill_date`, else `period_end`), `period_start`, `period_end`, `amount` (`bill.amount_due`), `kwh`, `due_date` (`bill.due_date`, else `billInfo.dueDate`) | `note_account_snapshot` |
| `amount_due_changed` | `billing` | `amount_due`, `previous_amount_due`, `due_date`, `previous_due_date`, `cause` | `note_account_snapshot` |
| `autopay_changed` | `billing` | `enrolled`, `previous` | `note_account_snapshot` |
| `program_enrollment_changed` | `billing` | `program` (a name in `const.ALERT_PROGRAMS`), `enrolled`, `previous` | `note_programs`, one alert per program |
| `ptr_event_detected` | `graphql` | `event_date`, `event_earned_credit` | PTR detection ([Programs](#programs)) |
| `ptr_event_starting`, `ptr_event_active`, `ptr_event_ended` | `manual` | `label`, `start`, `end` | The manual window timers ([Programs](#programs)) |

**Reason categories** (`const.ALERT_REASONS`), from the exception class (`alert_manager.alert_reason`), never its text: `password_rejected` (`PGEPasswordRejectedError`), `mfa_unsupported`, `login_challenge` (CAPTCHA), `token_rejected` (the login budget refused a new token), `rate_limited`, `auth` (any other authentication error, or a poll that asked for reauthentication), `connection` (`PGEConnectionError`, aiohttp errors, timeouts), `api` (any other `PGEError`, a 403 included; also a poll whose every correction day failed), `import` (a statistics import that failed or did not run) and `other`. `auth_failed` uses only the first three of its own list (`ALERT_AUTH_REASONS`); anything else counts as `auth`.

**`cause`** of `amount_due_changed`: `new_bill` when the bill moved forward in the same snapshot, also when `new_bill` itself was not sent because the bill is older than 7 days; else `payment` when the last payment date moved forward; else `other`.

Rules (`alert_lifecycle.py`, `alert_manager.py`):

- **Baseline.** With no stored baseline, the first live account snapshot and the first live programs snapshot become the baselines and nothing is sent. A snapshot rehydrated from the Store is never compared. So installing, or upgrading from a version without `alert_state`, announces nothing already on the account.
- **`None` never fires** and never replaces a known value (PGE drops fields at times). A value that appears where the baseline had `None` is stored with no alert.
- **Bills.** The baseline keeps the bill's `bill_date` and its `period_end` as two members. A bill is compared on `bill_date` when both sides have one, else on `period_end` when both have one, else not at all. When the compared member is newer, both members are replaced by the snapshot's; otherwise each only moves forward. `new_bill` is sent when the bill moved forward and its key is at most `NEW_BILL_MAX_AGE_DAYS` (7) days old; an older one moves the baseline with one INFO line. A key more than `NEW_BILL_MAX_FUTURE_DAYS` (2) days after today (Pacific) is ignored, with no alert and no baseline move, so one bad date cannot block later bills.
- **Amount due and due date** compare in whole cents and as dates; either changing sends one `amount_due_changed`. An older last payment date never moves the baseline back.
- **Auto Pay** has one source (`getAccountDetailList`), so a flip is sent at once.
- **Programs.** `*_enrolled` comes from the program list and is corrected only when a best-effort detail request succeeds, so one sync can show a flip that is not real. The first sync that shows a flip stores it in `program_candidates`; the next sync sends it when it shows the same value, drops it when it shows the baseline value, and leaves it when the value is `None`. Eligibility and paperless are not compared.
- **Streaks.** Each failed poll or billing sync adds one; a poll that returns normally, or a billing sync that succeeds, ends its streak. The auth count grows at most once per asyncio task, so the two reauth requests one poll can make count once (every Home Assistant poll runs in its own task). A CAPTCHA counts as a failed poll with `reason: login_challenge`. MFA counts both an auth failure and a failed poll. A poll that did no network work (retired coordinator, refresh deferred by the reload breaker, dead backfill released) counts as neither.
- **Billing import off** drops both baselines, the program candidates and the billing streak with no alert, at setup and at the billing sync's early return, so turning it back on starts from a new baseline.
- **Persist before fire.** `AlertManager.async_flush` saves the Store first and then fires: an alert is sent at most once. See `docs/ARCHITECTURE.md`, Alerts.

Known limits:

- One poll can send `auth_recovered` and then `auth_failed`: PGE accepts a usage request of the poll and a later renewal in the same poll fails.
- An exception that escapes the poll outside its soft-fail paths counts no usage failure.
- The Failed days sensor updates at the next listener update, not at the moment a backfill completes a day.
- A baseline holding only a bill's `period_end`, followed by a new bill with only a `bill_date`, has nothing to compare: the new values are stored without an alert.
- A crash between the Store save and the fire loses that one alert (the same at-most-once trade-off as PTR detection). When the save times out on a stalled write, the alert is sent while the write is still queued, so a restart before it lands sends the alert again.

### Import Store field `alert_state`

`ImportStoreData.alert_state` (`alert_state.AlertState`); only `alert_manager.AlertManager` changes it, and entities, repairs and diagnostics read it.

- `usage`, `billing`, `auth`: a failure streak each, `{count, since, reason, alerted}`. `alerted` means the `*_failed` alert was sent for this streak; `auth.count` is the Reauthentication required attribute `consecutive_auth_failures`.
- `account_baseline`: `{bill_date, bill_period_end, amount_due_cents, due_date, last_payment_date, autopay}`, or null before the first live snapshot.
- `programs_baseline`: program name to enrollment bool, or null before the first live snapshot.
- `program_candidates`: program name to an unconfirmed enrollment value.
- `last_alert_type`, `last_alert_at`: the newest alert queued.

Load rules (`AlertState.from_dict`): a Store without the key, or a value that is not an object, loads the default (no baseline, no streak). A wrongly typed or malformed member loads its default: a count that is not a non-negative integer is 0, a `since` that is not an aware ISO timestamp and a `reason` outside the categories are null, `alerted` that is not a bool is false, a date is stored as `YYYY-MM-DD` or null, cents must be an integer, and program maps keep only known names with a bool. Unknown keys are dropped. The change is additive, with no schema bump.

A checkpoint reset (`reset_import_checkpoint`) keeps the field: it is not in `IMPORT_PROGRESS_FIELDS`, because a reset must not send `new_bill` again or reopen a streak. Entry removal deletes it with the rest of the import Store. Download diagnostics show an `alerts` block with the streaks, the open problems, the stored dates and flags and the last alert, but no amounts.

### Repairs

Two warnings in Home Assistant's issue registry, `is_fixable=False`, `is_persistent=False`, one per entry and cause (`issues.py`, texts in `translations/en.json` under `issues`; the only placeholder is the entry title):

- `sync_stalled_<entry_id>`: `sync_failed` was sent, the streak began at least `SYNC_STALLED_REPAIR_HOURS` (72) ago, and its latest reason is neither an auth reason (Home Assistant's reauth repair covers those) nor `login_challenge`.
- `login_challenge_<entry_id>`: the latest failed poll met a CAPTCHA (`usage.count > 0` and `usage.reason == "login_challenge"`). Home Assistant opens no reauth for a CAPTCHA, and a new password would not help.

Both are re-evaluated after every flush that changed the alert state, created again by `async_load_store` (Home Assistant forgets a non-persistent issue at restart), and deleted by a successful unload and by entry removal.

## Panel websocket API (`/pge`)

Admin-only commands used by `frontend/pge-panel.js`. Payloads never include passwords, tokens, or encrypted identity fields.

### `pge_energy/accounts`

- **Request:** `{ "type": "pge_energy/accounts" }`
- **Result:** `{ "accounts": [ … ] }` — one object per loaded config entry:
  - `entry_id`, `title`, `account_id`, `account_key`, `device_id`
  - `options` — `include_billing`, `include_cost`, `include_diagnostics`, polling/history settings
  - `statistic_ids` — map of role → `pge_energy:<account_key>_<suffix>` for all 11 external series
  - `entity_ids` — map of role → resolved `sensor.*` / `binary_sensor.*` (or `null`)
  - `billing_statements` — `[{ "start", "end" }]` (ISO 8601), the statement periods the billing sync recorded, newest start first; `[]` with `include_billing` off or before the first billing sync. Read from the import Store, so it is there after a restart with PGE unreachable.
  - `previous_statement_known` — `true` when that list holds the statement directly before the current one (the snapshot bill), or PGE lists no earlier statement, once a walk from the top of the payment history decided so for this current statement (see Statement dates under payment history; a later walk that cannot decide does not take it back); `false` with `include_billing` off, with no current statement, and otherwise.
  - `statements_revision` — a short digest of `billing_statements` and `previous_statement_known` as this answer sends them; the sync messages carry the same digest (see below), so the panel knows which statement data it holds.
  - The panel's **Last cycle** (`lastCycleWindow` in `frontend/data.js`) takes every stored and current date to its nearer Pacific midnight, then uses the latest stored statement starting before the current start, skipping one with more than half of its own Pacific days at or after the current start (a re-issued or shifted version of the current statement); its end is cut to the current start on an overlap. While `previous_statement_known` is `false`, a gap of more than 7 Pacific days counts as not known. With no such statement the window is approximate: as many whole Pacific days as the current statement, ending at its start; the chip title, a "(approximate)" note after the Usage range dates, and the Time of Day window note say so and why. The open panel reads `pge_energy/accounts` again when a sync message for the active entry carries a `statements_revision` other than the one it holds, exact or approximate alike, so new bills (which move the current statement through the bill sensors) and a corrected statement reach a panel left open; at most once every 5 minutes, counted from boot's own read, with one check at the end of the interval for an early message; equal revisions, or a side without the field, read nothing (fork issue 189).

### `pge_energy/sync/subscribe`

- **Request:** `{ "type": "pge_energy/sync/subscribe" }`
- `pending_publication` is yesterday's Pacific date (`YYYY-MM-DD`) or null. Excluding that date, `failed_days` counts unresolved dates in the correction window and `historical_gaps` counts older dates. The Failed days sensor includes both counts. `history_only` identifies a tracked job that failed solely on dates now outside the window. Its details stay available without turning historical gaps into a live incident. A new API error still takes priority.
- `last_poll_at` is the latest completed usage check since entry setup (ISO timestamp or null), including partial results but not suppressed requests or soft failures that returned retained data. `last_successful_update` advances only on a full usage poll. `status` describes the tracked job.
- **Result:** empty ack, then **events** `{ "entries": [ … ] }` on subscribe and whenever any coordinator listener fires.
- Each entry: `status`, `phase`, `done`, `total`, `percent`, `eta_seconds`, `message`, `error`, freshness timestamps, `auth_expiration`, `last_api_error`, `last_poll_at`, `pending_publication`, `failed_days`, `historical_gaps`, `history_only`, `statements_revision`. `statements_revision` is a short digest of the entry's `billing_statements` and `previous_statement_known` as `pge_energy/accounts` would send them; it changes exactly when they change, whatever step changed them, so a poll that keeps failing on one day (same status, same `last_successful_update`, same `last_api_error`) still tells an open panel that its billing sync recorded new statement dates. `pge_energy/accounts` carries the same digest from the same helper (`websocket._statement_fields_with_revision`); the panel compares the message's with the one it holds. The coordinator sends a message after every poll that returns data, failed days included (`always_update` on the coordinator, listener `_push_all`) (fork issue 189).
- The subscription follows entry reloads: when an entry is set up again, it moves its listener to the new coordinator and sends a snapshot for that entry (the `entries` list may then hold only that entry; merge by `entry_id`). An unloaded entry is detached and sends nothing.
- Unsubscribe removes every coordinator listener and the setup/unload signal listeners on connection close.

### `pge_energy/bill_pdf/sign`

- **Request:** `{ "type": "pge_energy/bill_pdf/sign", "entry_id": "<entry id>", "filename": "<YYYY-MM-DD>_<form>.pdf" }`. `filename` is optional; without it the newest retained PDF of that entry is used.
- **Result:** `{ "url": "/api/pge_energy/bill_pdf/<entry_id>/<file>?authSig=…", "expires_in": 60 }`. The signature comes from Home Assistant `async_sign_path`, is bound to the calling admin's refresh token and to that exact path, and works for 60 seconds.
- **Errors:** `not_found` when the entry is not loaded or the file is not in that entry's index; `unauthorized` for a non-admin user or a connection with no user session.
- The panel calls it for **View bill PDF**, because a browser tab cannot send the login token with a plain link. It signs when the pointer reaches the button, on press, or on keyboard focus, so that the click can open the tab at once (some browsers allow a new tab only while the click is handled). A signed URL is used for one open. If the browser still blocks the tab, the panel shows the signed link next to the button until it expires.

Chart series are **not** served by a custom command — the panel calls Home Assistant’s built-in `recorder/statistics_during_period` with the statistic ids from `accounts`. Home Assistant widens a `day`, `week`, `month` or `year` read to whole periods in its local time zone (the start back to its period's start, the end to the end of the period that holds it), so `fetchStatisticSeries` and `sumStatisticChange` in `frontend/data.js` drop every row that starts at or after the requested end (fork issue 186). A row that starts before the requested start is kept, because it can still overlap the range (an unaligned start, or a Home Assistant time zone other than Pacific, where every first bucket starts before a Pacific midnight); each caller aligns its own start or clips by range. The Usage tab clips by range: Day and Month cover whole Pacific days, Month bars are rolled up from the in-range day rows, and Range accounting totals come only from hourly rows or whole in-range day rows plus the hours of a partial first or last day, never from Home Assistant month rows. Outside the Usage tab each read names the window it means: usage reads end at the published end (yesterday's closing midnight), billing-type daily means that are valid today (program savings, balance, amount due) end at the Pacific midnight after today (`billingDataEnd`), the Billing ledger reads 12 whole Pacific months ending with the current month (`pacificMonthWindow`), and At a glance sparklines read the last 30 closed Pacific days without downsampling. Custom range inputs are Pacific wall time in any browser zone, statement dates are taken at their nearer Pacific midnight (a date-only portal value arrives as UTC midnight), and Range accounting shows no total, table or ranking built from a downsampled or incomplete series: a failed read empties only what depended on it.

## Known API Behaviors

- **Publication is overnight / daily, not real-time.** PGE does not continuously publish new hourly intervals through the day. During daytime polls the newest available tip often sits near the early-morning Pacific hour (commonly ~`01:00` local / `08:00Z` in PDT) until the next overnight drop. Treat “Latest available interval” as newest _published_, not wall-clock freshness. The integration defaults to polling **every 4 hours** on a Pacific clock grid (`sync_local_time` default **00:00**) so overnight publication is picked up without waiting a full day.
- **HTTP 502 transient errors** occur intermittently — retry with backoff.
- **MONTHLY** returns the latest ~12 billing periods regardless of range width.
- **DAILY** short windows (<~31d) may hard-error; use ≥31d or HOURLY for validation.
- **HOURLY** day requests return ~25 rows (+1 boundary hour at `day_end`); filter to `[day_start, day_end)`.
- **Response totals** (`totalKwhUsage` / `totalKwhCost`) are reliable mainly for DAILY; HOURLY/MONTHLY often leave them null.
- **Hidden CSV endpoint** exists at `/pge-bill-api/usageCompare/download` but returned HTTP 500 at time of analysis.
