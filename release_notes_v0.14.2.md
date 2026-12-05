# v0.14.2 — Time of Day sensors recover from a late timer

**Release type:** PATCH

## Why this update

The Time of Day period and price sensors change at 7 a.m., 5 p.m. and 9 p.m. Pacific on weekdays. The integration set one timer for the next change and did nothing else until it fired. Home Assistant's timers count elapsed time, not the clock. If the clock was corrected forward after the timer was set, or the machine was suspended, the timer fired late by that amount. The first case happens when Home Assistant starts before the system has synced its time, for example after a power cut. Until the late timer fired, the sensors showed the old period and price, with nothing in the log. An automation that keeps loads out of on-peak would have acted on the wrong period.

## Changes

**Time of Day sensors**
- The integration now also rechecks the period every 5 minutes against the clock, so a late timer is corrected within 5 minutes.
- When a change ran more than 10 seconds late, the log shows one warning with the time it was due, how late it ran, and the period before and after.
- Nothing changes when the timer runs on time. The sensors still change at the transition, and the Current day and Yesterday totals still roll over at Pacific midnight.

**Marketplace**
- `manifest.json` now has `categories` (energy meters and monitoring, then energy prices) and `connectivity` (cloud). The Marketplace uses the categories for its category column and filter.
- The Installation section of the README is left out of the page the Marketplace shows, where an Install button already sits above the README. This takes effect from Home Assistant 2026.12. On GitHub the README reads as before.

## After upgrading

Nothing to do.

## For contributors

- `TodPricingCoordinator` arms a 5 minute `async_track_time_interval` in `async_start` and cancels it in `async_stop`. `update_interval` cannot do this, because the coordinator has no listeners of its own.
- `_async_update_data` tells the account coordinator's listeners only on the first compute or when the period, a flag, the rate card, the next transition or the Pacific date changed.
- The end-to-end unload check reads the full repr of each timer's callback and arguments. Before, it could not see a timer whose job name starts with `pge_energy`.
- New tests: `TestRecheck` in `test_tod_pricing.py`, `test_manifest_keys_follow_hassfest_order_and_shape` in `test_manifest_version.py`, and `test_readme_marketplace.py`.

Issues #151, #152 and #153. Pull requests #154, #155 and #156.
