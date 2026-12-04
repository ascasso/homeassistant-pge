# Troubleshooting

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

Pre-0.7.4 installs could log this ("Blocked attempt to insert duplicated statistic rows") after each billing sync: the bill-period average temperature statistic was mirrored onto its recorder-tracked entity, pre-seeding the current-hour slot that HA Core's `compile_statistics` then tries to plain-INSERT. Fixed in 0.7.4 by making that series external-only (HA compiles the sensor's own hourly rows natively; the `/pge` panel already reads the external `pge_energy:*` ids). Existing stale rows are cleared once automatically on the first setup after upgrade. Since 0.7.5 the remaining entity mirrors (usage energy/cost/outdoor temperature, lifetime billed/payments) also cap rows to hours HA has already compiled (`utcnow` floored − 2h), closing the same latent race. If the traceback still appears after 0.7.5, report it — it would mean an entity statistic is colliding outside the mirror path.
