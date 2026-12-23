# v0.16.0 — Sign in with a PGE text code; older failed days are retried

**Release type:** MINOR (SMS sign-in, a new Python requirement, clearer sync status, and `auth_recovered` is sent later than before)

## Why this update

**SMS verification.** Up to 0.15, an account where PGE texts a sign-in code could not be set up at all. You can now enter the code in Home Assistant.

**Sync status.** A day that failed to download and then fell out of the correction window stayed failed until someone retried it by hand. And a day PGE had not finished publishing looked like a failure. Older failed days are now retried, and the panel says which case it is.

## Changes

**SMS verification** (#227, #230)
- Setup, reauthentication and **Configure → Update credentials** ask for the six-digit code when PGE texts one.
- Such an entry never stores the password. Home Assistant is registered as a device and renews the session with a device-bound refresh token. When PGE refuses that token, Home Assistant asks you to sign in again.
- Accounts without MFA work as before: the password is stored and the integration logs in with it unattended.
- If PGE turns on SMS verification for an existing account, the next background login stops at the challenge and does not retry. Home Assistant asks you to sign in again, and polls go on with the refresh token meanwhile.
- CAPTCHA and verification methods other than SMS are still not supported.
- New requirement: `pycognito`. Home Assistant installs it.

**Sync status and retries** (#231)
- A poll can retry one failed day that is older than the correction window but still inside the hourly history range.
- The panel shows **Waiting for PGE** while yesterday's hours have not all arrived, **Historical gaps** for older unresolved days, and **Sync issue** for a current failure.
- The panel shows **Last checked** and **Last full success**.
- The **Failed days** sensor no longer counts yesterday while PGE is still publishing it.
- `pge_energy.retry_failed_ranges` retries every outstanding day, older ones included.

**Alerts**
- `auth_recovered` is now sent only after PGE accepted a usage request, not when a login returned a token.
- `auth_failed` with reason `mfa_unsupported` is also sent when PGE asks a background login for a code.

## After upgrading

- Restart Home Assistant when the repair asks.
- An existing entry needs no action. It keeps its stored password.
- The panel loads its new version without a hard refresh.

## Not yet live-checked

SMS sign-in and the retry changes are covered by tests with constructed PGE answers. This release has not been checked against a live PGE account. If renewal of an SMS entry fails, `docs/HA_TROUBLESHOOTING.md` says how to collect the sign-in trace.

## For contributors

- SMS sign-in and the sync status work were contributed by freeformz.
- `portal_auth` signs in with SRP (`USER_SRP_AUTH`) from the forms. Background password logins still use `USER_PASSWORD_AUTH`. The rules are in `docs/AUTH_DISCOVERY.md`.
- The Store field `pending_publication_date` marks yesterday while PGE is still publishing it. `docs/ARCHITECTURE.md` describes the retry.
- `requirements_test.txt` pins `habluetooth==9.0.0`, because 10.0 broke the Home Assistant test plugin (#229).

Pull requests #227, #229, #230 and #231.
