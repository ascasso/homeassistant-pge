# v0.14.3 — Peak Time Rebate alerts are sent again

**Release type:** PATCH

## Why this update

When you enter a Peak Time Rebate window with `pge_energy.set_ptr_event`, the integration is meant to send three `pge_energy_alert` events: `ptr_event_starting` 15 minutes before the window, `ptr_event_active` at the start, and `ptr_event_ended` at the end. None of them was ever sent. Home Assistant ran the window timers in a background thread, where sending an event is refused, so each timer failed with an error in the log and nothing reached your automations. The Peak Time Rebate active sensor was right whenever it updated, but it updated only when something else did: an account sync (every 4 hours by default) or a Time of Day period change.

## Changes

**Peak Time Rebate**
- The three window alerts are sent again, each once per window. The Peak Time Rebate active sensor turns on at the start and off at the end.
- Like the Time of Day sensors in 0.14.2, the window is rechecked every 5 minutes against the clock. A timer made late by a clock correction or a suspended machine is caught within 5 minutes.
- A late alert that no longer fits is skipped: a "starting soon" warning after the window has started, or a "started" alert after it has ended. The end alert is always sent. When an alert is sent or skipped more than 10 seconds late, the log shows one warning saying which alert, when it was due, and how late it was.
- As before, an alert whose time has already passed is not sent when you set the window or when Home Assistant starts. Setting the same window again does not repeat an alert.

**Brand images**
- The PGE logo images are now the sizes Home Assistant asks for (256 and 512 pixels), so its integration check no longer warns about them. They look the same.

## After upgrading

Nothing to do. If you have an automation on `pge_energy_alert` for a Peak Time Rebate window, it starts receiving those events now. Check that it does what you expect before the next window.

## For contributors

- `PtrEventCoordinator` has one `@callback` wake for its timers and a 5-minute `async_track_time_interval` recheck, armed in `async_start` and cancelled in `async_stop`. Both only schedule a refresh, which sends each armed alert once its instant has passed and arms the timers again.
- Any function given to a Home Assistant timer must be `@callback` or a coroutine function; a plain function runs in a worker thread. The PTR timer callbacks were the only ones without it.
- `ptr_wake_instants` is now `ptr_alert_instants` and returns all three instants as UTC.
- New tests: `tests/recorder/test_ptr_timers.py` runs the PTR timers through Home Assistant's own timers on a real instance, and `test_brand_images.py` checks the brand image sizes.

Issues #157 and #158. Pull requests #162 and #163.
