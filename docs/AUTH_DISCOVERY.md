# Auth discovery (PGE Cognito → Apigee)

Protocol notes for the unofficial Portland General Electric portal login chain used by `portal_auth.py`. Do not invent request fields beyond live capture / public portal assets.

## Happy path

1. Cognito `InitiateAuth` (public client id from portal bundle). Two flows, and the interactive sign-in decides which one an entry uses (fork pull request 227):
   - **Interactive sign-in** (setup, reauth, Configure → Update credentials): `USER_SRP_AUTH`, answering `PASSWORD_VERIFIER` with the canonical pool identity (`pycognito`'s SRP math, run off the event loop). It is the only caller that passes `allow_sms_mfa=True`. When Cognito answers with no challenge, the entry is in **password mode**: the password is stored, `password_rejected` and `password_mfa_required` are written `false`, and no device is confirmed. When Cognito asks for `SMS_MFA`, the form collects the code for the pending session (`RespondToAuthChallenge`); when the result includes `NewDeviceMetadata`, HA calls [ConfirmDevice](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_ConfirmDevice.html) with the Cognito access token, device key and a fresh verifier (it does not request trusted-device sign-in). The entry is then **device-bound**: it stores the refresh token and device key, and the password is removed. Only a failure of the `RespondToAuthChallenge` request itself that never left keeps the pending challenge for another try; after Cognito accepted the code, a token exchange or discovery request that never left is a plain `PGEConnectionError`, because the code and session are spent.
   - **Background login** (`PGEAuthManager`, password mode only): `USER_PASSWORD_AUTH` with the stored password, as before.
2. Exchange Cognito `IdToken` at Apigee `pg-token-implicit-aws/token` → short-lived bearer + `expires_at`. Only on a listed host or the operator pin ([DATA_CONTRACT.md](DATA_CONTRACT.md#endpoint)).
3. GraphQL account discovery with the Apigee bearer:
   - `getAccountInfo` → encrypted person id + each group's `defaultAccount` number.
   - `getAccountDetailList` (`groupId: ALL_ACCTS`, `accountStatus: ACTIVE`) → full ACTIVE account list for the login, via a minimal document (`totalCount`, `accounts { accountNumber encryptedPersonId }`). Gated on `accountMeta.totalAccounts`: skipped when the group defaults already cover every account (single-account logins avoid the extra round-trip); unknown `totalAccounts` still enumerates.
   - Merge (union, defaults first) so non-default accounts on a shared login are selectable in config flow. Soft-fail transient detail-list errors and keep `getAccountInfo` defaults; MFA/CAPTCHA challenges on the detail-list call fail closed.
   - Token exchange and discovery read a status the same way, whatever the body (fork issue 113). Only HTTP 401 is an auth failure. A 429 is a `PGERateLimitError` with the `Retry-After` delay (default 60 s, cap 300 s), which sets the per-email login cooldown; it is raised after Cognito accepted the password, so it is never a password reject. A 403 or a JSON 4xx is a connection error. None of these opens reauth or fails over. A host failure (no answer, a redirect, a 5xx, a non-JSON body) fails over: in discovery it marks the host failed and repeats the token exchange on the next host, so a bearer only goes to the host that issued it.
4. Runtime renewal of a password-mode entry prefers password re-login (a forced login at the start of each poll, backfill job, and MONTHLY tier). When the Cognito password step fails, what happens next depends on the failure. Throttle and lockout, MFA, and CAPTCHA propagate without a second Cognito call. A Cognito HTTP 429 or 403 is read by status, whatever the body (fork issue 125): a 429 is a throttle with the `Retry-After` delay (default 60 s, cap 300 s), and a 403 (an AWS WAF block, as text or `ForbiddenException`) is a `PGEConnectionError`. Neither is retried, tried with the refresh credential, a password reject, or a reauth prompt; the `REFRESH_TOKEN_AUTH` flow reads them the same way. A Cognito outage (HTTP 5xx, read by status whatever the body since fork issue 130; `InternalErrorException`; a non-JSON answer) is a `PGEConnectionError` and propagates without a refresh: the poll keeps its data and opens no reauth, and the forms show `cannot_connect`. The password step is sent again only when the connection could not be opened (DNS, refused, TLS, connect timeout: up to 5 attempts with backoff), because then the password never left; an answer of any status, a timeout, or a dropped connection after the request went out is not retried, because Cognito may have counted the attempt. In the auth manager a login connection error becomes `PGELoginConnectionError`, which stops a backfill, a failed-day retry, a poll's correction loop, and the bill PDF sync instead of a new login per day or bill. A definite password reject falls back to `REFRESH_TOKEN_AUTH` and is remembered (see Rejected password below). Any other refusal by the Cognito password step (a locked or disabled account, a risk block, an unclassified Cognito error) logs one warning with the integration-written cause and falls back to `REFRESH_TOKEN_AUTH` without being remembered, so the password is tried again at the next renewal. A failure after Cognito accepted the password (missing IdToken, Apigee token exchange, account discovery) propagates without a refresh, because a refresh would fail the same way.

5. A device-bound entry never sends a password. For [device-bound refresh](https://docs.aws.amazon.com/cognito/latest/developerguide/troubleshooting.html#troubleshoot_invalid_refresh_token) it sends the confirmed `DEVICE_KEY` with `REFRESH_TOKEN` in `REFRESH_TOKEN_AUTH`, and only when the bearer is due (no forced login per sync). A definite Cognito rejection of the refresh credential (`PGERefreshRejectedError`) opens reauth; there is no password fallback. From then on the manager hands out no token at all, not even a kept bearer that still looks valid locally, until new credentials are saved, and `auth_recovered` is sent only after PGE accepted a usage request (never at poll start, also for a token a refresh just returned). Transient errors do not invalidate the stored session.

## SMS challenge on a background login

A background login never answers an SMS challenge: `async_login_or_refresh` raises `PGEPasswordMfaRequiredError` (a subclass of `PGEMfaUnsupportedError`) right after the one `USER_PASSWORD_AUTH` call that met it, with no retry and no refresh credential in that call, so PGE sends at most one text. `PGEAuthManager` remembers it (`password_mfa_required`) and stops sending the password; the flag is persisted the moment it is known as entry data `password_mfa_required` (an explicit `true`/`false`, like `password_rejected`), through `PGEAuthManager.on_password_mfa_required`, which the coordinator sets to its entry write. The poll soft-fails with its retained data, the coordinator opens one reauth flow and logs one WARNING (entry id prefix only), and the alert reason is `mfa_unsupported`. Later polls renew with the refresh credential only; without one they raise the same error with no network call. Reauth or Update credentials with the password and the code moves the entry to the device-bound session, removes the password and writes the flag `false`.

The challenge belongs to the login, not to one entry: one login can own several entries, and each background password login texts the phone. The first entry that meets it also sets `LoginBudget.password_mfa_required` for that email (in `hass.data`: it survives a reload of an entry and is lost at a Home Assistant restart, so a restart before another entry's next renewal costs that entry one more text; it is not persisted, because seeding it from an entry's flag would flag an entry already signed in again). Every other password entry of the login then sends no password: it takes the flag over, saves its own entry flag and opens its own reauth (it has no device key), with no Cognito password call, so PGE texts once. Every background password login of an email also holds a lock per email (`LoginBudget.password_login_lock`) and decides again once it has it, so entries that poll at the same time (the same sync clock, or the first polls after a start) send one password between them, not one each before the first answer arrives. Refresh-only renewals and other logins never wait for it. Only an interactive sign-in of that email that meets no challenge clears the shared flag (`clear_shared_password_mfa_required`); an entry that already saved its own flag still needs its own sign-in.

## Other challenges

MFA / CAPTCHA challenges other than an interactive SMS fail closed at setup and in the options flow (`PGEMfaUnsupportedError` / `PGECaptchaUnsupportedError`). A runtime poll that raises `PGECaptchaUnsupportedError` keeps already downloaded data and does not ask for the password again. That is containment, not CAPTCHA support. A usage 401 whose renewal returns MFA raises `ConfigEntryAuthFailed` and does not use the password soft-fail reauth; the SMS challenge of a background password login (`PGEPasswordMfaRequiredError`, above) soft-fails instead, because the stored data and the refresh credential are still good.

## Rejected password

`PGEPasswordRejectedError` (a subclass of `PGEAuthenticationError`) marks a definite reject: sending the same password again cannot succeed and counts toward Cognito's password lockout. Only the `USER_PASSWORD_AUTH` call raises it, and only for these Cognito answers:

| Cognito answer | Meaning |
| --- | --- |
| `NotAuthorizedException` / `"Incorrect username or password."` | Wrong password (or unknown user when the pool hides user existence) |
| `UserNotFoundException` | No such user |
| `PasswordResetRequiredException` | The password must be reset on the PGE site |
| Challenge `NEW_PASSWORD_REQUIRED` | A new password must be set on the PGE site |

Not a definite reject: `"Password attempts exceeded"` (stays a rate limit), throttle, MFA, CAPTCHA, a pre-authentication hook that reports a locked account (`UserLambdaValidationException` with "lock"), `NotAuthorizedException` for a disabled user or a sign-in blocked by Cognito's risk checks, any other Cognito error, and every failure after Cognito accepted the password. Rate limits, MFA, and CAPTCHA propagate as their own classes. A locked or disabled account, a risk block, and an unclassified Cognito error are plain `PGEAuthenticationError`: with a refresh credential the login continues on it (`password_rejected` stays false, no reauth prompt, data keeps flowing; a pre-authentication hook does not block the refresh flow), and without one the error propagates unchanged and the poll takes the ordinary authentication-failure path. If the refresh credential fails too, the error is a plain `PGEAuthenticationError` that keeps both causes, for example `PGE account appears locked; the refresh credential failed too: PGE refresh credential rejected`. A failure after Cognito accepted the password propagates without a refresh. In the `REFRESH_TOKEN_AUTH` flow `NotAuthorizedException` means the refresh token is invalid and is reported as `PGE refresh credential rejected`, never as a password reject.

What the integration does after a definite reject:

- `async_login_or_refresh` calls `on_password_rejected` as soon as Cognito rejects the password, then tries the refresh credential once and returns `password_rejected=True` on the result. The early call matters when the refresh ends in a connection error, a throttle, or a challenge: that error keeps its own type, and the reject is still remembered. Without a refresh credential the reject propagates. If the refresh credential fails too, it raises `PGEPasswordRejectedError` naming both failures, so the reject is never lost.
- `PGEAuthManager` remembers the reject (`password_rejected` property) and stops sending the stored password: renewals use only the refresh credential, and with none left they raise `PGEPasswordRejectedError` without any network call.
- The flag is persisted in the config entry data as `password_rejected` (an explicit `true`/`false`, because the entry merge cannot delete a key), so a restart does not send the rejected password again. The coordinator sets `PGEAuthManager.on_password_rejected` to its entry write, so the flag is saved the moment the reject is known, from a poll, a backfill, or a billing request alike. Setup passes it to the manager. The reauth flow and Configure → Update credentials write `false` after PGE accepts the new password, and their reload builds a manager that sends the new password.
- The coordinator starts the reauth flow once and logs one WARNING naming the cause (entry id prefix only, no email, account number, or secret) while polls continue on the refresh credential. The reauth debounce is not reset by a refresh-credential token while the reject is remembered. When the refresh credential fails too, the poll takes the ordinary authentication-failure path: retained data stays, and the cause is in the log and sync status.
- The setup, reauth, and Update credentials forms always validate the typed password without a refresh credential, so a wrong password there is still `invalid_auth`, whatever the edited entry remembers. Those forms send the password with `USER_SRP_AUTH`, where Cognito answers a wrong password with the same `NotAuthorizedException`.
- A device-bound entry has no stored password, so none of this applies to it at runtime: a rejected refresh credential opens reauth (see Happy path, step 5).

Sanitized DEBUG diagnostics log discovery counts and account-number last-4 digits only (never full numbers, encrypted ids, or tokens).

## Cognito rate limits (live probe 2026-07-29)

Probe script: `scripts/probe_cognito_rate_limit.py` (opt-in `--env-file`, hard stop, ≤25 InitiateAuth calls). Stop live HA before probing.

### Observed

| Condition | Result |
| --- | --- |
| 25 sequential valid `USER_PASSWORD_AUTH` (~2.5 RPS) | No throttle |
| ~20-way parallel valid `USER_PASSWORD_AUTH` | `TooManyRequestsException` / `"Too many requests"` (HTTP 400); **no** `Retry-After` |
| Same parallel wave | Some requests still succeed while peers are throttled (shed, not hard account ban) |
| 5 wrong passwords | `NotAuthorizedException` / `"Incorrect username or password."` |
| 6th wrong password | `NotAuthorizedException` / `"Password attempts exceeded"` (temporary lockout; short initial recovery) |

AWS published baselines (pool/WAF may differ): ~10 InitiateAuth per user per second; failed-password exponential lockout after 5 fails (max ~15 minutes; 15 minutes quiet resets).

Fixtures:

- `tests/fixtures/auth/cognito_initiate_auth_too_many_requests.json`
- `tests/fixtures/auth/cognito_password_attempts_exceeded.json`

### Integration behavior

- Cognito throttle / password-attempt lockout or HTTP 429 → `PGERateLimitError` (not `PGEAuthenticationError`).
- No password→refresh InitiateAuth fallback on rate-limit (would amplify load).
- Shared per-email cooldown in the login budget under `hass.data["pge_energy_login_budget"]`, kept across an entry reload and saved in the import Store so a restart keeps it too (default **60s** for `TooManyRequests`, **900s** for password-attempt lockout; cap 900s).
- An Apigee 429 during token exchange or discovery uses the same cooldown, for its `Retry-After` delay. Log lines name the service from `PGERateLimitError.service` (`Cognito` or `PGE API`), never the login email.
- Coordinator soft-fails with retained sensors; **does not** open reauth UI for Cognito rate-limit.
- Setup, reauth, and Update credentials show `rate_limited` for a `PGERateLimitError`.
- Ordinary poll authentication failures log `Authentication failed: <safe cause> [<exception class>]` and request one reauth flow, through `entry.async_start_reauth` (reauth lock, no second flow, repair issue; fork issue 84), until a later token acquisition clears the debounce. A token from the refresh credential does not clear it while a password reject is remembered (see Rejected password).
- A poll CAPTCHA logs that re-entering the password will not clear the device challenge, keeps retained sensors, and raises `UpdateFailed` only when nothing has been downloaded. It does not reset an existing reauth debounce by itself.
- Usage GraphQL authentication is classified to a fixed category (`unauthenticated`, rejected access token, or generic authentication). The server message is not copied into the exception, because it can contain emails, ids, tokens, or passwords.
- Poll `update_interval` stretches to remaining cooldown when longer than the normal/catch-up schedule.
- Concurrent `force_renew` waiters coalesce onto one Cognito login when a peer already replaced the token.
- Renewals after a rejected token are limited by the login budget; see `ARCHITECTURE.md`, Login budget. A poll that the budget stops (`PGETokenRejectedError`) keeps retained data and does not request reauth, because the login itself worked.

## Documentation status (checked 2026-12-02)

A web search on that date found no PGE developer portal, API reference, or published schema for this API.

- The API Evangelist listing ([apis.io](https://apis.io/apis/portland-general-electric/portland-general-electric-api/), [GitHub](https://github.com/api-evangelist/portland-general-electric)) is a third-party catalog entry, not PGE's. Its README says "This is not our API". It lists the base URL `https://api.portlandgeneral.com` but no endpoints, schema, or auth description, and the documentation host it names, `developer.portlandgeneral.com`, does not resolve (NXDOMAIN on public resolvers). Do not use it as a source.
- `pge.com` and its Share My Data API belong to Pacific Gas and Electric in California, a different utility. Search results mix the two.

Request shapes therefore come only from live capture and the portal's public assets.

## Related docs

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — runtime auth / soft-fail flows
- [`../SECURITY.md`](../SECURITY.md) — credential storage
- [`../README.md`](../README.md) — user-facing auth diagram
- [`LIVE_TESTING.md`](LIVE_TESTING.md) — CLI / fixture sanitization
