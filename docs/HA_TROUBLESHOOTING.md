# Troubleshooting

## A refresh fails right after sign-in

This applies to an account with SMS verification (a device-bound entry). An entry without MFA logs in with its stored password at the start of each sync and has no device key. If renewal of a device-bound entry fails, choose **Configure → Update credentials** once. An old session cannot acquire a device key by reloading.
The first sync can use the sign-in bearer; check the next scheduled sync after the bearer expires as well.

On the PGE integration page select **Menu → Enable debug logging** before signing in. Use
**Configure → Update credentials** once. After the first poll, disable debug logging. Filter the
log to `PGE auth trace:` lines only. Do not share the complete log. The separate GraphQL
diagnostic capture option is not needed.

- `device_metadata` and `device_key_present` describe the sign-in response, not whether a device
  has been confirmed. No device keys are recorded by this trace.
- `device confirmed` means Cognito accepted registration. On the next renewal `refresh device_bound=True`
  means HA supplied the associated key. A device-bound entry should not show a forced renewal just because a poll started.
- `category` is a fixed label for a rejected refresh. `invalid_refresh` alone does not establish
  whether a device key is required. An accepted renewal may omit a replacement refresh token.

## Quiet expected log warnings

The integration logs some caught-and-retried soft-failures at warning level that resolve on the next poll. Bill PDFs are no longer parsed (0.13) and tariff pages are no longer fetched (0.14), so the integration no longer uses `pypdf` and its layout warnings no longer appear.

To keep Settings → System → Logs focused on actionable entries, filter remaining noise with HA's native `logger` integration in `configuration.yaml` (config-only — survives HACS updates and is easily reversible):

```yaml
logger:
  filters:
    custom_components.pge_energy.billing_sync:
      - "soft-failed.*"
    custom_components.pge_energy.coordinator:
      - "finished outside the normal path.*"
    custom_components.pge_energy.__init__:
      - "already in progress"
```

Restart Home Assistant for the filters to apply. Auth failures, reauth prompts, backfill/statistics errors, and other actionable messages are intentionally **not** filtered. A filter left from an older version for `pypdf._text_extraction._layout_mode._fixed_width_page` or `custom_components.pge_energy.bill_pdf_sync` matches nothing any more and can be removed.

## `sqlite3.IntegrityError: UNIQUE constraint failed: statistics.metadata_id, statistics.start_ts`

Pre-0.7.4 installs could log this ("Blocked attempt to insert duplicated statistic rows") after each billing sync: the bill-period average temperature statistic was mirrored onto its recorder-tracked entity, pre-seeding the current-hour slot that HA Core's `compile_statistics` then tries to plain-INSERT. Fixed in 0.7.4 by making that series external-only (HA compiles the sensor's own hourly rows natively; the `/pge` panel already reads the external `pge_energy:*` ids). Existing stale rows are cleared once automatically on the first setup after upgrade. Up to 0.13 the remaining entity mirrors (usage energy/cost/outdoor temperature, lifetime billed/payments) still wrote rows on `sensor.pge_*` ids, capped since 0.7.5 to hours HA had already compiled. After a Home Assistant downtime they could still collide ([#35](https://github.com/ascasso/homeassistant-pge/issues/35)), and then HA dropped that hour's statistics for every sensor, not only PGE's, and its catch-up compile stopped at that hour. Fixed in 0.14.0: the integration writes only the external `pge_energy:*` ids. Hours already lost are not recovered. If the traceback appears on 0.14.0 or newer, report it.
