# v0.14.0 — Rates ship with releases; no more tariff auto-update

**Release type:** MINOR (an action and an event are removed)

## Why this update

The integration used to download PGE's tariff page and price-summary PDFs, read rates out of them, and use what it found to price the Time of Day estimates. Nothing checked that a number read from a PDF was right, and one fallback took the first number in the PDF that looked like a price. PGE changes its prices once or twice a year, so from this version the rates are built into the integration and updated with each release.

## Changes

**Rates**
- Time of Day and Basic rates now come from a dated rate list built into the integration. The integration no longer requests anything from portlandgeneral.com page-data addresses or assets.ctfassets.net for rates, and it no longer needs the `pypdf` package.
- The `pge_energy.refresh_tariffs` action and the `pge_energy_tariff_update` event are removed.
- The rates in this version are PGE's prices from 2026-07-08: Time of Day off-peak 8.93¢, mid-peak 16.70¢, on-peak 43.13¢ per kWh, and Basic 16.908¢ per kWh (Schedule 7 base plus Schedule 125). PGE's Time of Day page showed the same Time of Day prices on 2026-12-03.

**Time of Day sensors**
- `rate_source` and the per-period sources now read `catalog` instead of `default`.
- The Basic comparison rate is filled in (0.16908 USD/kWh from 2026-07-08) instead of empty, with `basic_rate_source: catalog`.
- New attributes `rate_effective_from` and `basic_rate_effective_from` show which entry of the rate list is in use.
- The sensors also update at Pacific midnight. A new rate, a weekend or a holiday now applies from the start of the day. Before, the weekend and holiday flags were stale from Friday 21:00 to Monday 07:00, so the panel said "Weekday schedule" on weekends.
- The update after a daylight-saving change no longer happens an hour off.
- The `tod_price` value does not change in this version.

**Panel**
- The "Tariff sources" block in Time of Day is replaced by **Rates used**: each rate entry with its effective date, off-peak, mid-peak, on-peak and Basic prices in ¢/kWh, and the PGE page it came from.
- "How this was calculated" names the rate source in words ("PGE rates (bundled)", "manual override").

**Configure**
- The Time of Day rate fields under Sync settings explain how an override works: a value replaces only that period on the sensors, and the panel estimate uses your rates only when all four are filled in. Leave them blank to use the rates of this version.

This does not change billing, usage history or the bill PDF download.

## After upgrading

- An automation that calls `pge_energy.refresh_tariffs` stops at that step with an error; remove the step. An automation triggered by the `pge_energy_tariff_update` event will not fire again.
- On the first start, the old file `.storage/pge_energy.tariffs` is deleted once. If it held a rate dated later than the rates in this version, the log shows one warning with that date and the rates. That rate was read from PGE's pages and may be wrong: check it against PGE's published prices, and if it is right, enter it under Configure, Sync settings until a release includes it.
- If PGE changes its prices before a release includes them, enter them under Configure, Sync settings, Time of Day rates.
- Hard-refresh the browser once on `/pge` so the panel loads the new version.

Tracked as #4, #20 and #50.
