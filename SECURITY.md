# PGE Energy Integration Security

## Supported authentication

- **Production:** PGE portal **email + password** plus **account number** per config entry. The sign-in decides the mode:
  - **No MFA:** the password is stored and the integration logs in with it unattended.
  - **SMS verification:** the user enters the texted code in Home Assistant (setup, reauth, Update credentials); the entry keeps a device-bound refresh token and no password, and no background login may trigger an SMS.
- **Unsupported:** Non-SMS MFA, CAPTCHA and device attestation challenges fail closed.
- **Removed:** Manual bearer-token paste (alpha path). Legacy `auth_mode=manual_token` entries may still load until reauth upgrades them to credentials.

## Sensitive fields (never log / never commit)

- Bearer / access tokens
- Refresh / session secrets
- Cognito device keys, SRP proofs, salts, verifiers and generated device passwords
- Encrypted person IDs
- Full account numbers
- Email addresses
- Passwords
- MFA codes and pending verification sessions

## Where tokens go

The Cognito ID token, the Apigee bearer, and account data go only to `api.portlandgeneral.com`, `apix.portlandgeneral.com`, or the operator's pin (`PGE_API_HOST` or Configure, Sync settings, API host), which must be an `https` origin under `portlandgeneral.com`. No other host is tried or accepted (fork issues 7 and 8).

## Outbound requests

Requests to PGE and Cognito never follow redirects (`allow_redirects=False`), so a password, refresh token, ID token, or bearer token never goes to a host named in a `Location` header. A 3xx answer is a host failure. The log names only the status and the target hostname.

## Storage

| Data                                 | Location         | Notes                                                                      |
| ------------------------------------ | ---------------- | -------------------------------------------------------------------------- |
| Email, refresh token                 | HA config entry  | Not encrypted; see [Credentials at rest](#credentials-at-rest)             |
| Password (accounts without MFA only) | HA config entry  | Not encrypted; never stored for an SMS account                             |
| Device key (SMS accounts only)       | HA config entry  | Not encrypted; sent only with Cognito refresh requests                     |
| Short-lived access token             | HA config entry  | Written back after each renewal; not encrypted                             |
| Immutable `account_key`              | HA config entry  | Not derived from renewable person IDs                                      |
| Encrypted account / premise / SA ids | HA config entry  | Opaque portal identifiers for billing/programs; redact in diagnostics/logs |
| Import/backfill state                | HA `Store`       | No secrets; includes billing ledger offset checkpoint                      |
| Statistics                           | HA recorder      | Cumulative energy/cost + billing mean/sum series                           |

## Credentials at rest

The PGE email, the refresh token and, for an account without MFA, the password are stored in the Home Assistant config entry, in the file `.storage/core.config_entries`. For an account with SMS verification the entry holds the confirmed device key instead, and no password: a sign-in that needed an SMS code removes a password stored earlier. The file is not encrypted. Every Home Assistant integration keeps its config entry data this way. The short-lived access token is stored there too.

The file is in the config folder, and every Home Assistant backup includes the config folder. Anyone who can read the config folder, or a backup of it, can log in to the PGE account.

What to do:

- Keep backups encrypted. Home Assistant encrypts backups by default, and a backup location can turn that off. Check the setting for each location, and keep the encryption key (the emergency kit) somewhere safe and apart from the backups. A backup downloaded from the Home Assistant backup page is decrypted on the fly, so keep that file private or download it encrypted. See [Backups](https://www.home-assistant.io/common-tasks/general/backups/).
- Restrict who can read the config folder and the backup storage.
- Use a PGE password that you use nowhere else.

Diagnostics redact these fields (see below), so a diagnostics download does not carry them.

## Accounts without MFA

The integration logs in with the stored password at the start of each sync, so for such an account the password alone opens the PGE account. Use a long, unique password for it, and see [Credentials at rest](#credentials-at-rest) for how the password is kept. If PGE turns on SMS verification for the account, the next background login stops at the challenge: it sends nothing more, the entry, and every other entry of the same PGE login, stops using the password (entry data `password_mfa_required`), and Home Assistant asks you to sign in again for each; polls go on with the refresh token meanwhile.

## SMS verification

Keep two-step authentication enabled. For such an account the password and verification codes are used only during interactive
sign-in, and the password is not stored. The pending challenge stays in memory. If the refresh token is refused, sign in again through HA.
There is no SMS forwarding, code storage or automatic password fallback.

Home Assistant proves the password using Cognito SRP. When Cognito supplies new device metadata at sign-in,
HA confirms the device with the Cognito access token and a fresh verifier. HA does not opt in to remembering
the device for sign-in. The generated device password and verifier are discarded. Only the confirmed device
key accompanies refresh requests; it is never sent to the PGE usage or billing endpoints.

## Diagnostics redaction

`diagnostics.py` redacts tokens, person IDs, account IDs, email, password, refresh credentials, encrypted billing identifiers, and full `encrypted_bill_id` values via `async_redact_data`. Bill PDF diagnostics expose only whether downloads are on, the number of indexed bills, and the last success time and error code; never file contents.

Alerts carry no identifiers (fork issue 202): the `pge_energy_alert` payloads, the attributes of the Alerts, Sync problem, Reauthentication required and Failed days entities, and the `alerts` diagnostics block hold no account number, login email, token, encrypted PGE id, or message text from PGE's servers. A failure is described by a fixed reason category, and the error text stays in `billing_last_error` and the disabled Last API error and Sync last error sensors.

## Bill PDF files

A bill PDF holds the customer name, service address, account number, usage, and amounts. When **Download bill PDFs** is enabled, statement PDFs are written under `<config>/pge_energy/<account_key>/bills/`, inside the Home Assistant config directory. Home Assistant does not serve that folder over HTTP. Like the rest of the config directory, it is part of Home Assistant backups.

- **Access.** The only way to fetch a PDF is `GET /api/pge_energy/bill_pdf/<entry_id>/<YYYY-MM-DD>_<form>.pdf`. It needs an **admin** Home Assistant login. A request with no login, or from a non-admin user, gets HTTP 401. The URL names a config entry, and the server takes the folder from that entry, so one entry cannot read another entry's files. Only a file listed in that entry's own index is served. A symlink, or a path that leaves the bills folder, is refused.
- **Panel link.** A browser tab cannot send the login token with a plain link. **View bill PDF** asks the admin-only websocket command `pge_energy/bill_pdf/sign` for a signed URL (Home Assistant `async_sign_path`) when the user points at, focuses, or clicks the button, and uses each signed URL for one open. The signature is bound to that admin's own session and to that one file, and it works for 60 seconds. Anyone who has the signed URL can open the PDF during those 60 seconds, so do not pass it on.
- **`pdf_url` and `pdf_path`.** The `pdf_url` sensor attribute and `bill_pdf.url` in the websocket payload hold the API path above. It is not a public link: it opens only with an admin login. `pdf_path` is relative to the config directory. Nothing in the integration publishes a `/local/…` link to a bill.
- **Upgrade from 0.12.21 or earlier.** Those versions wrote the PDFs under `www/pge_energy/<account_key>/bills/`, which Home Assistant serves at `/local/…` **without login**. The file names are a bill date plus the form name, and `<account_key>` is derived from the account number, so the URL could be guessed. At every start each loaded entry moves its own files to the new folder, and also the files of every other account folder still under `www/pge_energy/` (an entry that was removed, disabled, or re-added under another key). It then deletes the old copies and the folders left empty. An old file is deleted only after a complete copy exists at the new location. If a move fails, a warning is logged, the file stays reachable at `/local/…`, and the next start tries again. Files the integration did not write are left where they are, so check `www/pge_energy/` by hand if the folder is still there after the upgrade. If no PGE entry is loaded at all, nothing runs and nothing is moved. A saved `/local/pge_energy/…` link stops working. If the instance was reachable from the internet while the option was on, treat the bills stored at that time as possibly disclosed.
- Removing the integration does **not** auto-delete retained PDFs: delete `<config>/pge_energy/<account_key>/bills/` by hand if you do not want to keep them. Removal does delete the entry's import Store (`.storage/pge_energy.import_state.<entry_id>`, which holds account and billing snapshots but no credentials) and, with the last entry, the panel settings. The PDFs are stored and served, never read: nothing from a PDF's text goes into the Store, the recorder, an entity, or a log.

## Custom panel static paths and websocket

- Static HTTP paths `/pge_energy_frontend/` and `/pge_energy_brand/` are unauthenticated (HA static-path default). They serve **only** the panel ES modules, vendored Apache ECharts, and bundled brand images — never Python sources, Store data, or credentials. Two prefixes are used so the integration package root is never exposed.
- Sidebar panel `/pge` and websocket commands `pge_energy/accounts` / `pge_energy/sync/subscribe` / `pge_energy/bill_pdf/sign` require an **admin** Home Assistant user.
- Every `pge_energy` service is registered with `async_register_admin_service`, so a signed-in non-admin user, or a stolen non-admin token, cannot call it (Home Assistant answers `Unauthorized`). That covers `refresh` (each refresh logs in to PGE with the stored password or session), `backfill`, `reset_import_checkpoint`, the bill PDF services, and the Peak Time Rebate services. A call with no user in its context, as an automation or script run by Home Assistant makes it, is allowed.
- Websocket payloads are credential-free (account_key, entity/statistic ids, sync progress, options). No password, bearer token, refresh secret, or encrypted person/account/premise/SA ids.

## Credential revocation

1. Change the PGE portal password (and revoke sessions if the portal offers that).
2. Remove the integration from Home Assistant.
3. Older Home Assistant backups still hold the old password and refresh token. Keep them private after the change: a password change alone may not end the session that refresh token belongs to.

## Options / reauth

- **Sync settings** live in `entry.options` (polling, history, backfill flags, `include_billing` — no passwords).
- **Update credentials** writes email/password (account without MFA) or the device-bound session (SMS account) into `entry.data` only (plus best-effort encrypted billing ids), after checking access to the configured account; never changes account number, immutable `account_key`, or statistic IDs (account number shown read-only).
- Reauth uses email/password plus the SMS code when PGE texts one (no token paste). Config-entry unique id is account-scoped so the same PGE account cannot be added twice.
- A failed renew/poll must not wipe already-downloaded usage or billing: sensors keep last-known values, recorder statistics stay, and credential reauth is requested without destroying history.
- Cognito InitiateAuth throttle / password-attempt lockout is treated as a rate limit (shared per-email cooldown): soft-fail without treating it as bad credentials or opening reauth. See [`docs/AUTH_DISCOVERY.md`](docs/AUTH_DISCOVERY.md).

## Local CLI vs PGE secrets

- Home Assistant owner login is **not** PGE portal credentials.
- Repo-root `.env` (when used for CLI) holds PGE test credentials: gitignored, mode **0600**, never committed; load only via explicit CLI `--env-file`.
- Do not confuse HA UI login with PGE Configure → Update credentials.
- Promote captured API shapes into `tests/fixtures/` only after sanitization and a clean `scripts/scan_secrets.py` pass. See `docs/LIVE_TESTING.md`.

## Unsupported API warning

This integration uses Portland General Electric’s customer portal API, which is not an official public API. PGE may change or restrict access at any time. Not endorsed by or affiliated with Portland General Electric.

## Reporting

Use GitHub private vulnerability reporting.
