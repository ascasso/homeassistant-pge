# v0.13.0 — Bill PDFs are kept but no longer parsed; hourly history no longer zeroed

**Release type:** MINOR (entities, statistics and an action are removed)

This release also contains everything prepared as 0.12.23, which was not published on its own.

## Why this update

**Bill PDFs.** Reading the bill PDFs duplicated what the PGE billing sensors already provide, broke whenever PGE changed its layout, and was the largest fragile part of the integration. From this version the PDFs are downloaded, kept and opened, and never parsed. A one-time clean-up removes what the parser created. **It cannot be undone**; see "After upgrading".

**Hourly history.** On a day whose midnight hour used 12 kWh or more, the integration took that hour for a whole-day total from PGE and set the other 23 hours of the day to zero, on every import and at every start. Homes that charge an electric car or run heat overnight were the most likely to hit it.

This release also limits repeated logins when PGE keeps rejecting a token, reports a changed PGE password, makes every action admin-only, and fixes several smaller bugs in billing history, diagnostics and the actions.

## Changes

**Bill PDFs**
- With "Download bill PDFs" on, the integration still downloads your statement PDFs, keeps them in the Home Assistant config folder, and opens them from the panel ("View bill PDF") or through the `pdf_url` attribute of the current bill sensors. Bill amounts and kWh come from the PGE billing sensors, as before.
- Removed: the "Bill PDF parse status" sensor, the 16 bill PDF line-item sensors, the 18 bill PDF statistics, and the `pge_energy.reparse_bill_pdfs` action.
- `pge_energy.download_bill_pdf` no longer takes a `form` field. It never did anything: the form from Configure is used. A call that still passes `form` is now refused.
- A statement PDF that PGE does not have yet, or that fails to download, is no longer requested on every sync. It is tried again after 12 hours, then after a wait that doubles each time, up to once a week. `download_bill_pdf` with `force: true` tries at once.
- With file retention "Latest", the previous statement's PDF now stays until the new one is downloaded. Before, it could be deleted while the new PDF was not ready yet, leaving nothing to open.
- The "View bill PDF" button and `pdf_url` now work right after a restart, without waiting for the next billing sync. The button shows the statement date.
- Panel: Billing no longer shows the PDF parse status, the "Statement details (PDF)" card, or the "What's in each bill" charts (Stacked bill anatomy, Statement waterfall). Analytics no longer shows "Latest statement treemap". "Why this bill changed" stays.

**Usage history**
- Whole-day and whole-month totals from PGE are now told apart from real hourly values by where they came from, not by their size. A large midnight hour is never zeroed again.
- At the first start after the upgrade, the integration reads the recorder once and builds a record of the totals it already stored. Days that look damaged by the old rule are marked incomplete, so the next history sync downloads them again. If that first read fails, nothing is imported until a later read works; the sensors keep updating in the meantime.

**Login**
- After two logins in a row caused by PGE rejecting a fresh token, with no request accepted in between, logins pause for 15 minutes. A token less than a minute old is not replaced. This keeps the integration from being throttled or locked out by PGE.
- When PGE rejects the stored password (for example after it was changed on portlandgeneral.com), Home Assistant shows one reauthentication prompt and the password is not sent again until it is updated. Data keeps flowing on the saved refresh token in the meantime.
- Saving a renewed token no longer writes the stored password back into the config entry.

**Actions**
- All PGE actions are admin-only. A call from a non-admin user is refused. Automations and scripts are not affected.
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
- CI runs a Python type check (mypy, with a baseline that can only shrink), a JavaScript check of the panel modules, and an end-to-end test on a real Home Assistant with a fake PGE: setup, the first sync, entity states, statistics, every action, diagnostics, the upgrade clean-up, unload and removal. CI installs with uv and keeps its caches, which halves the time of the test job.

This does not change Time of Day or billing calculations.

## After upgrading

- **On the first start, the integration removes, once per PGE entry, everything the bill PDF parser created. This cannot be undone, and the history of these statistics is deleted.** It happens whether or not "Download bill PDFs" is on:
  - entities `sensor.pge_<account>_bill_pdf_parse_status` and `sensor.pge_<account>_bill_pdf_<item>`, for item = payment_received, balance_forward, previous_amount_due, energy_delivery_charges, basic_charge, energy_use_charge, transmission_charge, distribution_charge, power_cost_adjustment, regulatory_adjustments, state_pass_throughs, program_charges, green_future_charge, taxes_and_investments, local_tax, public_purpose_charge (the ids differ if you renamed them);
  - statistics `pge_energy:<account_key>_bill_pdf_amount_due`, `_bill_pdf_total_kwh`, `_bill_pdf_payment_received`, `_bill_pdf_balance_forward`, `_bill_pdf_previous_amount_due`, `_bill_pdf_energy_delivery_charges`, `_bill_pdf_basic_charge`, `_bill_pdf_energy_use_charge`, `_bill_pdf_transmission_charge`, `_bill_pdf_distribution_charge`, `_bill_pdf_power_cost_adjustment`, `_bill_pdf_regulatory_adjustments`, `_bill_pdf_state_pass_throughs`, `_bill_pdf_program_charges`, `_bill_pdf_green_future_charge`, `_bill_pdf_taxes_and_investments`, `_bill_pdf_local_tax`, `_bill_pdf_public_purpose_charge`.
- Dashboard cards, automations and templates that use those entities or statistics stop working. An automation that calls `pge_energy.reparse_bill_pdfs`, or passes `form` to `pge_energy.download_bill_pdf`, fails when it runs; remove that step or field.
- Your downloaded PDF files are kept.
- Going back to an older version is not supported. It would parse again and recreate the entities and statistics, and a later upgrade would not remove them again.
- Expect one history sync after the first start: it downloads again the days the old midnight rule damaged. Sync status shows its progress.
- A dashboard button that calls a PGE action as a non-admin user stops working. Run the action from an automation or script, or as an admin.
- A `pge_energy.backfill` call with a date that has no time zone now means Pacific time. Before, it used the server's time zone.
- A `logger` filter for `pypdf._text_extraction._layout_mode._fixed_width_page` or `custom_components.pge_energy.bill_pdf_sync` no longer matches anything and can be removed.
- Hard-refresh the browser once on `/pge` so the panel loads the new version.

Tracked as #5, #13, #14, #15, #16, #45, #46, #47, #51, #55, #61, #63, #64, #65, #70, #73 and #74.
