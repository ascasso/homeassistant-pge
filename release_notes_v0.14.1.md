# v0.14.1 — Removing an entry cleans up after itself

**Release type:** PATCH

## Why this update

Deleting a PGE entry left two files in Home Assistant's `.storage` folder: the entry's saved import state, which holds account and billing snapshots, and the panel settings. The second meant that a sidebar link hidden under Configure, Panel stayed hidden after a reinstall, which looks like a missing panel. The README also did not say that deleting an entry erases the PGE history it imported.

## Changes

**Removal**
- Deleting an entry also deletes its saved import state (`.storage/pge_energy.import_state.<entry_id>`). That file holds no password or tokens. A save still in progress finishes first, so it cannot bring the file back.
- Deleting the last entry also deletes the panel settings (`.storage/pge_energy.panel`), so a new install starts with the sidebar link shown and the default title, icon and landing section.
- If either delete fails, the log shows one warning and the entry is still removed. Bill PDFs stay on disk, as before.

**Documentation**
- README, Removal, is rewritten:
  - Deleting an entry erases its imported history. Adding the account again downloads history only as far back as the sync settings ask (by default hourly for 365 days, daily or monthly before that).
  - To fix a problem, try Reload, Update credentials or the `pge_energy.reset_import_checkpoint` action first.
  - What stays after deleting: bill PDFs, Energy dashboard sources, the `sensor.pge_*` long-term statistics and your automations.
  - How to remove the integration's files and cut off its access to PGE.
- README, Setup, says that the first sync downloads history in the background and that Sync status in the panel shows its progress.

## After upgrading

Nothing to do. Files left by entries deleted under an older version stay; delete `.storage/pge_energy.import_state.<entry_id>` files of entries that no longer exist by hand if you want them gone.

## For contributors

- `store.async_remove_import_state` deletes an entry's import Store under the per-entry write lock. `panel_settings.async_remove_panel_settings` deletes the panel Store.
- `test_end_to_end.py` checks on a real Home Assistant that both files are gone after removal.

Pull request #147.
