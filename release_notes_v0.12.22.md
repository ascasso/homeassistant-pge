# v0.12.22 — Bill PDFs need an admin login

**Release type:** PATCH

## Why this update

With **Download bill PDFs** on, statements were saved under `www/pge_energy/`. Home Assistant serves that folder at `/local/` without login, and the file address could be guessed from the bill date and the account number. Anyone who could reach the instance could read a bill: customer name, service address, and account number. The option is off by default, so an install that never turned it on was not affected.

The integration also pinned `pypdf` 6.14.2, a version with published security advisories.

## Changes

- Bill PDFs are stored in `pge_energy/` inside the Home Assistant config directory, which Home Assistant does not serve. Nothing is published under `/local/` any more.
- A bill opens only with an **admin** Home Assistant login. A request with no login, or from a non-admin user, gets HTTP 401.
- **View bill PDF** in the panel is a button. It opens the file through a signed link that works for 60 seconds. If the browser blocks the new tab, the link is shown next to the button until it expires.
- The `pdf_url` sensor attribute is now `/api/pge_energy/bill_pdf/<entry_id>/<file>`, which needs the same login. `pdf_path` is relative to the config directory.
- At the first start after the upgrade, files under `www/pge_energy/` are moved to the new folder and the old copies are deleted. This covers every account folder found there, including one left by a removed or disabled entry. An old file is deleted only after a verified copy exists. If a move fails, a warning is logged and the next start tries again.
- `pypdf` must be 6.21.4 or newer and below 8, in place of the exact pin on 6.14.2. No security advisory is published for that range, and a range does not conflict with another integration that needs `pypdf`.
- The README install steps describe the Marketplace, which replaces HACS from Home Assistant 2026.11. Home Assistant 2026.11 and later is the supported range. Older versions down to 2026.7.0 may still work, but they are not tested.
- The test suite runs on Home Assistant 2026.10.4, the newest version its test plugin supports.

This does not change usage, billing, or Time of Day calculations.

## After upgrading

- If the instance was reachable from the internet while **Download bill PDFs** was on, treat the stored bills as possibly disclosed. See `SECURITY.md`.
- A saved `/local/pge_energy/…` link stops working. A dashboard link built from `pdf_url` no longer opens on its own.
- Files in `www/pge_energy/` that the integration did not write are left where they are. Check that folder by hand if it is still there.

Tracked as #2 and #3.
