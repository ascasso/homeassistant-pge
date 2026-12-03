# Auth discovery (PGE Cognito → Apigee)

Protocol notes for the unofficial Portland General Electric portal login chain used by `portal_auth.py`. Do not invent request fields beyond live capture / public portal assets.

## Happy path

1. Cognito `InitiateAuth` with `USER_PASSWORD_AUTH` (public client id from portal bundle).
2. Exchange Cognito `IdToken` at Apigee `pg-token-implicit-aws/token` → short-lived bearer + `expires_at`.
3. GraphQL account discovery with the Apigee bearer:
   - `getAccountInfo` → encrypted person id + each group's `defaultAccount` number.
   - `getAccountDetailList` (`groupId: ALL_ACCTS`, `accountStatus: ACTIVE`) → full ACTIVE account list for the login, via a minimal document (`totalCount`, `accounts { accountNumber encryptedPersonId }`). Gated on `accountMeta.totalAccounts`: skipped when the group defaults already cover every account (single-account logins avoid the extra round-trip); unknown `totalAccounts` still enumerates.
   - Merge (union, defaults first) so non-default accounts on a shared login are selectable in config flow. Soft-fail transient detail-list errors and keep `getAccountInfo` defaults; MFA/CAPTCHA challenges on the detail-list call fail closed.
4. Runtime renewal prefers password re-login when stored; falls back to `REFRESH_TOKEN_AUTH` only on recoverable credential auth errors (not throttle).

MFA / CAPTCHA challenges fail closed (`PGEMfaUnsupportedError` / `PGECaptchaUnsupportedError`).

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

- Cognito throttle / password-attempt lockout → `PGERateLimitError` (not `PGEAuthenticationError`).
- No password→refresh InitiateAuth fallback on rate-limit (would amplify load).
- Shared per-email cooldown in the login budget under `hass.data["pge_energy_login_budget"]`, kept across an entry reload and saved in the import Store so a restart keeps it too (default **60s** for `TooManyRequests`, **900s** for password-attempt lockout; cap 900s).
- Coordinator soft-fails with retained sensors; **does not** open reauth UI for Cognito rate-limit.
- Poll `update_interval` stretches to remaining cooldown when longer than the normal/catch-up schedule.
- Concurrent `force_renew` waiters coalesce onto one Cognito login when a peer already replaced the token.
- Renewals after a rejected token are limited by the login budget; see `ARCHITECTURE.md`, Login budget.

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
