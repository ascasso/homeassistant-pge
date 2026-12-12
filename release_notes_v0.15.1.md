# v0.15.1 — Program enrollment from the active service agreement; PGE's Time of Day vs Basic comparison

**Release type:** PATCH

## Why this update

**Program enrollment.** A PGE account can list more than one service agreement, for example after a rate change such as enrolling in Time of Day starts a new one. The integration always used the first agreement in the list, even when it was stopped. Every program request then asked PGE about the stopped agreement, and an account enrolled in Time of Day showed as not enrolled.

**Time of Day savings.** The TOD vs Basic savings sensor and the panel's official savings card had no data since 0.15.0 removed the rate comparison request. PGE's website has its own comparison of Time of Day with Basic, built from real bills, and the integration now reads it.

## Changes

**Programs** (#221)
- The program requests use the service agreement PGE's website uses: the first active agreement of the first premise that has one. This covers the program list, Time of Day, renewables and Smart Battery. If PGE sends no agreement status, the integration keeps the first agreement, as before.

**Time of Day** (#214)
- The **TOD vs Basic savings** sensor shows PGE's comparison in USD. A positive value means Time of Day cost less than Basic over the bills PGE compared; a negative value means Basic would have cost less.
- Its attributes are the Basic and Time of Day totals, the number of bills compared, and up to 12 bills with both amounts.
- The sensor is `unknown` while PGE has no comparison for the account. PGE shows one after the first full Time of Day bill.
- The panel's official savings card on the Time of Day tab shows the same figure in words, for example "Time of Day saved $X vs Basic over N bills". For an account not on Time of Day it says what Time of Day would have saved or cost. The local estimate is unchanged.

## After upgrading

- Restart Home Assistant when the repair asks.
- An account whose first service agreement is stopped gets its program enrollment corrected at the first billing sync. Its Time of Day binary sensor can turn on then. `program_enrollment_changed` is sent only if the next billing sync shows the same change.
- The panel loads its new version without a hard refresh.

## For contributors

- `billing_api.select_premise_and_agreement` picks the premise and service agreement; the account query requests `saStatus`. Never take `saDetails[0]` blindly.
- `getAccountDetails` with `timeOfDayInfo.timeOfDaySummaryInfo` is the portal's document, copied from its JavaScript. `get_tod_summary` soft-fails, except a failed login, which ends the billing sync. The import Store keeps the last good answer in `tod_summary_snapshot`. A null summary means PGE has no comparison yet.
- The sign rule comes from the portal code: the portal shows `$|deltaBasicToTodAmount|` as savings when it is zero or more, and as "savings on Basic service" when it is negative.
- The websocket `tod` payload carries `savings_total`, `savings_source: pge_tod_summary`, and `tod_summary`. `reconcilePlanComparison` in `data.js` no longer reads `rate_compare`.
- Not yet live-checked: no account has shown a non-null comparison yet, so the tests use constructed answers.

Issues #214 and #221. Pull requests #222 and #223.
