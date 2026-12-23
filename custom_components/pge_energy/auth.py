from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .const import (
    AUTH_MODE_CREDENTIAL,
    COGNITO_RATE_LIMIT_DEFAULT_SECONDS,
    COGNITO_RATE_LIMIT_MAX_SECONDS,
    CONF_ACCOUNT_ID,
    CONF_BEARER_TOKEN,
    CONF_DEVICE_KEY,
    CONF_ENCRYPTED_ACCOUNT_NUMBER,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_ENCRYPTED_PREMISE_ID,
    CONF_ENCRYPTED_SA_ID,
    CONF_PASSWORD_MFA_REQUIRED,
    CONF_PASSWORD_REJECTED,
    CONF_REFRESH_CREDENTIAL,
    CONF_TOKEN_EXPIRES_AT,
    DOMAIN,
    LOGIN_BUDGET_DATA_KEY,
    TOKEN_EXPIRY_SKEW_SECONDS,
    TOKEN_FRESH_WINDOW_SECONDS,
    TOKEN_RENEWAL_COOLDOWN_SECONDS,
    TOKEN_RENEWAL_MAX_UNACCEPTED,
    TOKEN_UNKNOWN_EXPIRY_LIFETIME_SECONDS,
)
from .exceptions import (
    PGEAuthenticationError,
    PGEConnectionError,
    PGELoginConnectionError,
    PGEPasswordMfaRequiredError,
    PGEPasswordRejectedError,
    PGERateLimitError,
    PGERefreshRejectedError,
    PGETokenRejectedError,
)
from .models import PGEAccount, PGEIdentity, PGEToken

_LOGGER = logging.getLogger(__name__)


def generate_legacy_account_key(portal_identity: str, account_id: str, encrypted_person_id: str) -> str:
    """Legacy derived key — preserved for existing entries that lack account_key."""
    raw = f"{portal_identity}:{account_id}:{encrypted_person_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# Backward-compatible alias used by older tests/callers.
generate_account_key = generate_legacy_account_key


def generate_stable_account_key(account_id: str) -> str:
    """Opaque key stable for the same PGE account number across delete/re-add.

    Statistic ids are ``pge_energy:<account_key>_*``. Deriving the key from the
    account number (not person id / tokens) keeps the Energy dashboard sources
    pointing at the right ids when an entry is removed and set up again.
    Removal clears those statistics, so the history itself is downloaded
    again by the new entry, as far back as its sync settings ask.
    Credential renewal still leaves the persisted key untouched.
    """
    normalized = str(account_id or "").strip()
    if not normalized:
        raise ValueError("account_id is required for a stable account_key")
    return hashlib.sha256(f"{DOMAIN}:account:{normalized}".encode()).hexdigest()[:16]


def generate_immutable_account_key() -> str:
    """Random opaque key for ephemeral/CLI use (not used by config setup)."""
    return secrets.token_hex(8)


def normalize_auth_email(email: str | None) -> str | None:
    if not email or not str(email).strip():
        return None
    return str(email).strip().lower()


def _cap_retry_after(seconds: float | None) -> float:
    delay = COGNITO_RATE_LIMIT_DEFAULT_SECONDS if seconds is None else float(seconds)
    if delay < 1.0:
        delay = 1.0
    return min(delay, COGNITO_RATE_LIMIT_MAX_SECONDS)


def _monotonic() -> float:
    return time.monotonic()


def _token_fingerprint(token: str) -> str:
    # Keyed by a hash so the shared budget never holds a usable bearer.
    return hashlib.sha256(token.encode()).hexdigest()[:16]


@dataclass(slots=True)
class _IssuedToken:
    obtained_monotonic: float
    obtained_at: datetime


# Tokens remembered per email. Each entry only needs its current token, and a
# login can serve several entries, so a small bound is plenty.
_MAX_ISSUED_TOKENS = 16


class LoginBudget:
    """Login state for one PGE login email that outlives a config-entry reload.

    A reload builds a new ``PGEAuthManager``; keeping this state outside it
    stops a reload from resetting the renewal count, the pause, or the
    Cognito cooldown.
    """

    def __init__(self) -> None:
        self.cognito_rate_limit_until: datetime | None = None
        # Logins forced by a rejected token since the last accepted request.
        self.unaccepted_renewals = 0
        # Monotonic deadline; forced renewals raise until then.
        self.renewal_cooldown_until: float | None = None
        # A background password login of this email met an SMS challenge.
        # Every entry of the login then stops sending its password, so PGE
        # texts at most once. Only an interactive sign-in that met no
        # challenge clears it (``clear_shared_password_mfa_required``); each
        # entry's own persisted flag still needs that entry's own sign-in.
        # Kept in memory only: it survives a reload (``hass.data``) and is
        # lost at a Home Assistant restart. It is not seeded from an entry's
        # flag, which would flag another entry already signed in again.
        self.password_mfa_required = False
        # Held around every background password login of this email, so the
        # entries of one login polling at the same time send one password,
        # not one each before the first answer arrives (each can text the
        # phone). Refresh-only renewals do not take it.
        self.password_login_lock = asyncio.Lock()
        self._issued: dict[str, _IssuedToken] = {}

    def note_issued(self, token: str) -> None:
        if not token:
            return
        key = _token_fingerprint(token)
        self._issued.pop(key, None)
        self._issued[key] = _IssuedToken(obtained_monotonic=_monotonic(), obtained_at=datetime.now(UTC))
        while len(self._issued) > _MAX_ISSUED_TOKENS:
            self._issued.pop(next(iter(self._issued)))

    def issued(self, token: str | None) -> _IssuedToken | None:
        """When this process obtained ``token`` by a login, or None."""
        if not token:
            return None
        return self._issued.get(_token_fingerprint(token))

    def token_age(self, token: str | None) -> float | None:
        issued = self.issued(token)
        if issued is None:
            return None
        return _monotonic() - issued.obtained_monotonic

    def note_accepted(self) -> None:
        self.unaccepted_renewals = 0
        self.renewal_cooldown_until = None

    def renewal_cooldown_remaining(self) -> float:
        if self.renewal_cooldown_until is None:
            return 0.0
        return max(0.0, self.renewal_cooldown_until - _monotonic())


def _login_budget_bucket(hass: Any, *, create: bool) -> dict[str, LoginBudget] | None:
    if hass is None:
        return None
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return None
    bucket = data.get(LOGIN_BUDGET_DATA_KEY)
    if isinstance(bucket, dict):
        return bucket
    if not create:
        return None
    bucket = {}
    data[LOGIN_BUDGET_DATA_KEY] = bucket
    return bucket


def get_login_budget(hass: Any, email: str | None, *, create: bool = True) -> LoginBudget | None:
    """Shared login budget for an email; None without hass or email."""
    key = normalize_auth_email(email)
    if key is None:
        return None
    bucket = _login_budget_bucket(hass, create=create)
    if bucket is None:
        return None
    budget = bucket.get(key)
    if isinstance(budget, LoginBudget):
        return budget
    if not create:
        return None
    budget = LoginBudget()
    bucket[key] = budget
    return budget


def clear_shared_password_mfa_required(hass: Any, email: str | None) -> None:
    """An interactive sign-in of ``email`` met no SMS challenge: its password works without a code again."""
    budget = get_login_budget(hass, email, create=False)
    if budget is not None:
        budget.password_mfa_required = False


def get_shared_cognito_rate_limit_until(hass: Any, email: str | None) -> datetime | None:
    """Return the domain-wide Cognito cooldown for a login email, if any."""
    budget = get_login_budget(hass, email, create=False)
    if budget is None:
        return None
    return budget.cognito_rate_limit_until


def set_shared_cognito_rate_limit_until(hass: Any, email: str | None, until: datetime) -> None:
    """Publish Cognito cooldown so every entry with the same email backs off."""
    budget = get_login_budget(hass, email)
    if budget is None:
        return
    prev = budget.cognito_rate_limit_until
    if prev is not None and prev > until:
        return
    budget.cognito_rate_limit_until = until


@dataclass(frozen=True, slots=True)
class AuthSnapshot:
    access_token: str
    encrypted_person_id: str
    account_id: str
    expires_at: datetime | None = None
    encrypted_account_number: str | None = None
    encrypted_premise_id: str | None = None
    encrypted_sa_id: str | None = None


class PGEAuthManager:
    """Manage short-lived PGE bearer tokens for credential-mode entries.

    Design assumption: Apigee bearer tokens expire frequently — often within a
    single sync/backfill job. Credential mode therefore:

    1. Prefers email/password login when a password is stored (an account
       without MFA). An entry that signed in with an SMS code stores no
       password and renews only with its device-bound refresh credential, so
       no background login can send a text
    2. Proactively renews when expiry is near; a token with no known expiry
       is assumed to live ``TOKEN_UNKNOWN_EXPIRY_LIFETIME_SECONDS`` from when
       this process obtained it
    3. Supports forced renewal (401 mid-request) under a lock so concurrent
       day fetches share one login and continue the running sync
    4. Respects Cognito InitiateAuth throttle / password-attempt lockout with a
       shared per-email cooldown (no Cognito calls while cooling down)
    5. Keeps a renewal budget per email (``LoginBudget``): a token obtained
       less than ``TOKEN_FRESH_WINDOW_SECONDS`` ago is never replaced, and
       renewals forced by rejected tokens pause after
       ``TOKEN_RENEWAL_MAX_UNACCEPTED`` in a row with no accepted request
    """

    def __init__(
        self,
        token: str,
        encrypted_person_id: str,
        account_id: str,
        token_expires_at: datetime | None = None,
        account_key: str | None = None,
        email: str | None = None,
        password: str | None = None,
        refresh_credential: str | None = None,
        auth_mode: str = AUTH_MODE_CREDENTIAL,
        encrypted_account_number: str | None = None,
        encrypted_premise_id: str | None = None,
        encrypted_sa_id: str | None = None,
        hass: Any | None = None,
        password_rejected: bool = False,
        *,
        device_key: str | None = None,
        password_mfa_required: bool = False,
    ) -> None:
        self._token = PGEToken(access_token=token, expires_at=token_expires_at)
        # Used only without hass or email (CLI, tests); otherwise the budget is
        # shared per email under hass.data so a reload keeps it.
        self._private_login_budget = LoginBudget()
        # Set by the coordinator to persist a Cognito cooldown in its Store.
        self.on_cognito_rate_limited: Callable[[datetime], None] | None = None
        # Set by the coordinator to write a password reject to the entry at once.
        self.on_password_rejected: Callable[[], None] | None = None
        # Set by the coordinator to write an MFA challenge to the entry at once.
        self.on_password_mfa_required: Callable[[], None] | None = None
        self._encrypted_person_id = encrypted_person_id
        self._account_id = account_id
        self._email = email
        self._password = password
        self._refresh_credential = refresh_credential
        self._device_key = device_key if refresh_credential else None
        # Set once Cognito refused the refresh credential. With no password to
        # send, nothing can renew until new credentials are saved (a new
        # manager), so the old bearer is not handed out again either.
        self._refresh_rejected = False
        # Set once PGE definitely rejected the stored password. Renewals then
        # use only the refresh credential until new credentials are saved,
        # which builds a new manager with this False.
        self._password_rejected = bool(password_rejected)
        # Set once a background password login met an MFA challenge (each one
        # texts the phone). Like the reject, only new credentials clear it.
        self._password_mfa_required = bool(password_mfa_required)
        # True when the flag came from another entry of the same login (this
        # entry never sent its password into the challenge).
        self._password_mfa_taken_over = False
        self._auth_mode = auth_mode
        self._encrypted_account_number = encrypted_account_number
        self._encrypted_premise_id = encrypted_premise_id
        self._encrypted_sa_id = encrypted_sa_id
        self._hass = hass
        self.host_resolver = None
        self._lock = asyncio.Lock()
        self._cognito_rate_limit_until: datetime | None = None
        # Preserve stored key when provided; otherwise fall back to the legacy
        # derivation used by older installs that never persisted account_key.
        self._account_key = account_key or generate_legacy_account_key(
            email or "manual",
            account_id,
            encrypted_person_id,
        )

    @property
    def access_token(self) -> str:
        return self._token.access_token

    @property
    def token_expires_at(self) -> datetime | None:
        return self._token.expires_at

    @property
    def encrypted_person_id(self) -> str:
        return self._encrypted_person_id

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_key(self) -> str:
        return self._account_key

    @property
    def email(self) -> str | None:
        return self._email

    @property
    def password(self) -> str | None:
        return self._password

    @property
    def auth_mode(self) -> str:
        return self._auth_mode

    @property
    def encrypted_account_number(self) -> str | None:
        return self._encrypted_account_number

    @property
    def encrypted_premise_id(self) -> str | None:
        return self._encrypted_premise_id

    @property
    def encrypted_sa_id(self) -> str | None:
        return self._encrypted_sa_id

    @property
    def identity(self) -> PGEIdentity:
        return PGEIdentity(
            portal_identity=self._email or "manual",
            account_id=self._account_id,
            encrypted_person_id=self._encrypted_person_id,
        )

    @property
    def account(self) -> PGEAccount:
        return PGEAccount(
            account_id=self._account_id,
            encrypted_person_id=self._encrypted_person_id,
            account_type=None,
            is_tod=None,
        )

    def snapshot(self) -> AuthSnapshot:
        return AuthSnapshot(
            access_token=self._token.access_token,
            encrypted_person_id=self._encrypted_person_id,
            account_id=self._account_id,
            expires_at=self._token.expires_at,
            encrypted_account_number=self._encrypted_account_number,
            encrypted_premise_id=self._encrypted_premise_id,
            encrypted_sa_id=self._encrypted_sa_id,
        )

    def is_token_expired(self, *, skew_seconds: float | None = None) -> bool:
        """Return True when the bearer should be treated as unusable."""
        if skew_seconds is None:
            skew_seconds = TOKEN_EXPIRY_SKEW_SECONDS
        expires_at = self._token.expires_at
        if expires_at is not None and expires_at.utcoffset() is None:
            expires_at = None
        issued = self._login_budget().issued(self._token.access_token)
        if expires_at is not None and issued is not None and expires_at <= issued.obtained_at:
            # An expiry already past when the token arrived (clock difference,
            # changed format) cannot be right. Trusting it would log in again
            # before every request, so treat it as unknown.
            expires_at = None
        if expires_at is None:
            if self._auth_mode != AUTH_MODE_CREDENTIAL:
                # Legacy manual-token entries (no longer creatable) treat the
                # pasted bearer as sticky.
                return False
            if issued is None:
                # Loaded from the entry or set from outside: nothing says how
                # old it is, so renew before use.
                return True
            # No skew here: the assumed lifetime is already a short guess.
            return _monotonic() - issued.obtained_monotonic >= TOKEN_UNKNOWN_EXPIRY_LIFETIME_SECONDS
        if issued is not None:
            # A token that lives shorter than twice the skew would count as
            # expired the moment it arrives and every request would log in.
            lifetime = (expires_at - issued.obtained_at).total_seconds()
            skew_seconds = min(skew_seconds, lifetime / 2)
        return datetime.now(UTC) >= (expires_at - timedelta(seconds=skew_seconds))

    def update_token(self, token: str, expires_at: datetime | None = None) -> None:
        self._token = PGEToken(access_token=token, expires_at=expires_at)

    def _usable_password(self) -> str | None:
        """The password a renewal may send, or None (rejected, MFA challenge, SMS entry)."""
        self._sync_shared_password_mfa_required()
        if self._password_rejected or self._password_mfa_required or self._device_key:
            return None
        return self._password

    def _sync_shared_password_mfa_required(self) -> None:
        """Take over an MFA challenge another entry of the same login met.

        Every background password login of that login would text the phone
        again, so this entry stops sending its password too, saves its own
        flag and asks for its own sign-in (it has no device key of its own).
        """
        if self._password_mfa_required or not self._password or self._device_key:
            return
        budget = get_login_budget(self._hass, self._email, create=False)
        if budget is not None and budget.password_mfa_required:
            self._password_mfa_taken_over = True
            self._remember_password_mfa_required()

    def _raise_if_refresh_rejected(self) -> None:
        """No renewal is possible: refuse to hand out the old bearer (it may look valid locally)."""
        if self._refresh_rejected and not self._usable_password():
            raise PGERefreshRejectedError("PGE refresh credential rejected")

    def update_identity(
        self,
        *,
        encrypted_person_id: str | None = None,
        account_id: str | None = None,
        encrypted_account_number: str | None = None,
        encrypted_premise_id: str | None = None,
        encrypted_sa_id: str | None = None,
    ) -> None:
        if encrypted_person_id is not None:
            self._encrypted_person_id = encrypted_person_id
        if account_id is not None:
            self._account_id = account_id
        if encrypted_account_number is not None:
            self._encrypted_account_number = encrypted_account_number
        if encrypted_premise_id is not None:
            self._encrypted_premise_id = encrypted_premise_id
        if encrypted_sa_id is not None:
            self._encrypted_sa_id = encrypted_sa_id

    @property
    def refresh_credential(self) -> str | None:
        return self._refresh_credential

    @property
    def password_mode(self) -> bool:
        """True for an entry that stores a password (an account without MFA).

        Such an entry logs in again at the start of every sync job, as it
        always has. An entry that signed in with an SMS code has no stored
        password: it keeps its bearer until the bearer is due and then renews
        with the device-bound refresh credential, which never sends a text.
        """
        return self._auth_mode == AUTH_MODE_CREDENTIAL and bool(self._password) and not self._device_key

    @property
    def password_rejected(self) -> bool:
        """True while PGE's reject of the stored password is remembered."""
        return self._password_rejected

    @property
    def password_mfa_required(self) -> bool:
        """True while a background password login is known to meet an MFA challenge."""
        self._sync_shared_password_mfa_required()
        return self._password_mfa_required

    @property
    def password_mfa_taken_over(self) -> bool:
        """True when another entry of the same login met the challenge, not this one."""
        return self._password_mfa_taken_over

    def persistable_auth_data(self) -> dict[str, Any]:
        """Return renewal fields. The current entry owns the password and may have a newer one."""
        data: dict[str, Any] = {
            CONF_BEARER_TOKEN: self._token.access_token,
            CONF_ENCRYPTED_PERSON_ID: self._encrypted_person_id,
            CONF_ACCOUNT_ID: self._account_id,
            # Always explicit: the entry merge cannot delete a key, and a restart
            # must not send a password PGE already rejected.
            CONF_PASSWORD_REJECTED: self._password_rejected,
            CONF_PASSWORD_MFA_REQUIRED: self._password_mfa_required,
        }
        if self._token.expires_at is not None:
            data[CONF_TOKEN_EXPIRES_AT] = self._token.expires_at.isoformat()
        if self._refresh_credential:
            data[CONF_REFRESH_CREDENTIAL] = self._refresh_credential
            if self._device_key:
                data[CONF_DEVICE_KEY] = self._device_key
        if self._encrypted_account_number:
            data[CONF_ENCRYPTED_ACCOUNT_NUMBER] = self._encrypted_account_number
        if self._encrypted_premise_id:
            data[CONF_ENCRYPTED_PREMISE_ID] = self._encrypted_premise_id
        if self._encrypted_sa_id:
            data[CONF_ENCRYPTED_SA_ID] = self._encrypted_sa_id
        return data

    def cognito_rate_limit_until(self) -> datetime | None:
        """Effective Cognito cooldown (local manager + shared email gate)."""
        local = self._cognito_rate_limit_until
        shared = get_shared_cognito_rate_limit_until(self._hass, self._email)
        if local is None:
            return shared
        if shared is None:
            return local
        return max(local, shared)

    def cognito_rate_limit_remaining_seconds(self) -> float:
        until = self.cognito_rate_limit_until()
        if until is None:
            return 0.0
        remaining = (until - datetime.now(UTC)).total_seconds()
        return max(0.0, remaining)

    def mark_cognito_rate_limited(self, retry_after: float | None = None, *, service: str | None = None) -> datetime:
        """Record a login cooldown (manager + shared email) after a login rate limit.

        ``service`` is the service that sent it (``PGERateLimitError.service``):
        Cognito, or the PGE API since fork issue 113. Only the log line uses it.
        """
        delay = _cap_retry_after(retry_after)
        until = datetime.now(UTC) + timedelta(seconds=delay)
        current = self.cognito_rate_limit_until()
        if current is not None and current > until:
            until = current
        self._cognito_rate_limit_until = until
        set_shared_cognito_rate_limit_until(self._hass, self._email, until)
        _LOGGER.warning(
            "PGE login cooldown until %s (%.0fs) after a %s",
            until.isoformat(),
            delay,
            f"{service} rate limit" if service else "rate limit",
        )
        callback = self.on_cognito_rate_limited
        if callback is not None:
            try:
                callback(until)
            except Exception as exc:  # noqa: BLE001 - persisting must never break the login path
                _LOGGER.debug("Could not persist PGE Cognito cooldown: %s", exc)
        return until

    def restore_cognito_rate_limit_until(self, until: datetime) -> bool:
        """Re-apply a cooldown saved before a restart; False when already over."""
        if until <= datetime.now(UTC):
            return False
        current = self._cognito_rate_limit_until
        if current is None or until > current:
            self._cognito_rate_limit_until = until
        set_shared_cognito_rate_limit_until(self._hass, self._email, until)
        return True

    def _login_budget(self) -> LoginBudget:
        return get_login_budget(self._hass, self._email) or self._private_login_budget

    def token_renewal_cooldown_remaining_seconds(self) -> float:
        """Seconds until renewals forced by rejected tokens may run again."""
        return self._login_budget().renewal_cooldown_remaining()

    def note_token_accepted(self, token: str | None) -> None:
        """A request sent with ``token`` was accepted; the renewal count starts over.

        Any accepted token counts: it shows that PGE accepts this login's
        tokens, so the rejections before it were ordinary expiries.
        """
        if not token:
            return
        self._login_budget().note_accepted()

    def _is_fresh(self, token: str | None) -> bool:
        age = self._login_budget().token_age(token)
        return age is not None and age < TOKEN_FRESH_WINDOW_SECONDS

    def _raise_if_renewals_paused(self) -> None:
        remaining = self._login_budget().renewal_cooldown_remaining()
        if remaining <= 0:
            return
        raise PGETokenRejectedError(
            f"PGE keeps rejecting new tokens; logins paused for {remaining:.0f}s",
            retry_after=remaining,
        )

    def _check_renewal_budget(self, rejected_token: str) -> None:
        """Raise instead of logging in when a renewal cannot help or is over budget."""
        budget = self._login_budget()
        self._raise_if_renewals_paused()
        if budget.renewal_cooldown_until is not None:
            # The pause is over. Allow one more login; if its token is rejected
            # as well, the next forced renewal pauses again.
            budget.renewal_cooldown_until = None
            budget.unaccepted_renewals = min(budget.unaccepted_renewals, TOKEN_RENEWAL_MAX_UNACCEPTED - 1)
        age = budget.token_age(rejected_token)
        if age is not None and age < TOKEN_FRESH_WINDOW_SECONDS:
            _LOGGER.warning("PGE rejected a token obtained %.0fs ago; not logging in again", age)
            raise PGETokenRejectedError(
                f"PGE rejected a token obtained {age:.0f}s ago",
                retry_after=TOKEN_FRESH_WINDOW_SECONDS - age,
            )
        if budget.unaccepted_renewals >= TOKEN_RENEWAL_MAX_UNACCEPTED:
            budget.renewal_cooldown_until = _monotonic() + TOKEN_RENEWAL_COOLDOWN_SECONDS
            _LOGGER.warning(
                "PGE rejected %s renewed token(s) in a row with no accepted request; pausing logins for %.0fs",
                budget.unaccepted_renewals,
                TOKEN_RENEWAL_COOLDOWN_SECONDS,
            )
            raise PGETokenRejectedError(
                f"PGE keeps rejecting new tokens; logins paused for {TOKEN_RENEWAL_COOLDOWN_SECONDS:.0f}s",
                retry_after=TOKEN_RENEWAL_COOLDOWN_SECONDS,
            )

    def _note_login(self, *, forced_by_rejection: bool) -> None:
        budget = self._login_budget()
        budget.note_issued(self._token.access_token)
        if forced_by_rejection:
            budget.unaccepted_renewals += 1

    def _raise_if_cognito_rate_limited(self) -> None:
        remaining = self.cognito_rate_limit_remaining_seconds()
        if remaining <= 0:
            return
        until = self.cognito_rate_limit_until()
        raise PGERateLimitError(
            f"PGE login cooldown until {until.isoformat() if until else 'unknown'}",
            retry_after=remaining,
        )

    async def ensure_valid_token(self, *, force: bool = False) -> str:
        """Return a usable access token, renewing when needed.

        ``force=True`` re-authenticates (use at the start of a sync job for an
        entry in password mode, ``password_mode``) unless this process
        obtained the current token less than ``TOKEN_FRESH_WINDOW_SECONDS``
        ago; a job that starts right after another reuses that token.
        Otherwise renews when expired or near expiry in credential mode.
        Concurrent callers share one renewal via the lock. While forced
        renewals are paused, a needed login raises ``PGETokenRejectedError``
        without any network call. Once Cognito refused the refresh credential
        and no password may be sent, it raises ``PGERefreshRejectedError``
        until new credentials are saved, even while the old bearer still looks
        valid locally.
        """
        async with self._lock:
            self._raise_if_refresh_rejected()
            self._raise_if_cognito_rate_limited()
            if not force and not self.is_token_expired():
                return self._token.access_token

            if self._auth_mode == AUTH_MODE_CREDENTIAL:
                if self._is_fresh(self._token.access_token):
                    return self._token.access_token
                self._raise_if_renewals_paused()
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    expiry = self._token.expires_at
                    # Forced renewal also accepts legacy entries without a comparable expiry.
                    due = self.is_token_expired() if expiry and expiry.utcoffset() is not None else "unknown"
                    _LOGGER.debug("PGE auth trace: renewal forced=%s bearer_due=%s", force, due)
                await self._async_renew_credential()
                self._note_login(forced_by_rejection=False)
                return self._token.access_token

            # Legacy AUTH_MODE_MANUAL_TOKEN entries cannot renew.
            if force or self.is_token_expired():
                raise PGEAuthenticationError("Token expired - reauthentication required")
            return self._token.access_token

    async def force_renew(self, rejected_token: str | None = None) -> str:
        """Force one renewal attempt (e.g. after GraphQL 401 mid-sync).

        ``rejected_token`` is the token the failed request was sent with.
        When a different, usable token is current (another caller renewed in
        the meantime), it is returned without a login. Callers that pass
        nothing compare against the token current at call time, as before.

        A rejected token that this process obtained moments ago is not
        renewed, and renewals pause after too many in a row with no accepted
        request; both raise ``PGETokenRejectedError``.
        """
        prior = self._token.access_token if rejected_token is None else rejected_token
        async with self._lock:
            self._raise_if_refresh_rejected()
            self._raise_if_cognito_rate_limited()
            current = self._token.access_token
            if current != prior and (not self.is_token_expired() or self._is_fresh(current)):
                return current
            if self._auth_mode != AUTH_MODE_CREDENTIAL:
                raise PGEAuthenticationError("Token expired - reauthentication required")
            self._check_renewal_budget(prior)
            await self._async_renew_credential()
            self._note_login(forced_by_rejection=True)
            return self._token.access_token

    def _remember_password_rejected(self) -> None:
        """Stop sending the stored password and let the owner of the entry save that."""
        if self._password_rejected:
            return
        self._password_rejected = True
        callback = self.on_password_rejected
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 - saving must never break the login path
            _LOGGER.debug("Could not persist the PGE password reject: %s", type(exc).__name__)

    def _remember_password_mfa_required(self) -> None:
        """Never send the stored password from a background login again; let the entry's owner save that."""
        if self._password_mfa_required:
            return
        self._password_mfa_required = True
        callback = self.on_password_mfa_required
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 - saving must never break the login path
            _LOGGER.debug("Could not persist the PGE MFA challenge: %s", type(exc).__name__)

    async def _async_renew_credential(self) -> None:
        """Renew access token using stored email/password (preferred) or refresh.

        After a definite password reject the password is not sent again: it
        cannot succeed, and every wrong attempt counts toward Cognito's
        password lockout for the owner's account. An entry with a device key
        signed in with an SMS code and never sends a password.
        """
        self._raise_if_cognito_rate_limited()
        self._raise_if_refresh_rejected()

        # A bound credential must be refreshed with its confirmed device. A
        # fresh password login could replace it with an unbound credential.
        if not self._usable_password():
            await self._async_login(None)
            return
        # Another entry of this login may be sending the password right now.
        # Wait for it, then decide again: its answer may have been an SMS
        # challenge (or a throttle), and a second password would text again.
        # The manager's own lock is already held and is never taken while
        # this one is held, so the two cannot deadlock.
        async with self._login_budget().password_login_lock:
            self._raise_if_cognito_rate_limited()
            await self._async_login(self._usable_password())

    async def _async_login(self, password: str | None) -> None:
        """One login or refresh with ``password`` (None: refresh credential only)."""
        from . import portal_auth

        if not password and not self._refresh_credential:
            if self._password_mfa_required:
                raise PGEPasswordMfaRequiredError("PGE asks for a verification code at sign-in; sign in again")
            if self._password_rejected:
                raise PGEPasswordRejectedError("PGE rejected the stored password; update PGE credentials")
            raise PGEAuthenticationError("No stored password or refresh credential — update PGE credentials")

        _LOGGER.info(
            "Renewing PGE bearer token (password=%s refresh=%s)",
            bool(password),
            bool(self._refresh_credential),
        )
        try:
            result = await portal_auth.async_login_or_refresh(
                email=self._email or "",
                password=password,
                refresh_credential=self._refresh_credential,
                device_key=self._device_key,
                host_resolver=self.host_resolver,
                # Called before the refresh credential is tried, so the reject
                # is kept whatever the refresh ends in (connection error,
                # throttle, challenge).
                on_password_rejected=self._remember_password_rejected,
            )
        except PGERateLimitError as exc:
            self.mark_cognito_rate_limited(exc.retry_after, service=exc.service)
            raise
        except PGEPasswordMfaRequiredError:
            self._remember_password_mfa_required()
            # Every entry of this login stops sending the password (one text).
            budget = get_login_budget(self._hass, self._email)
            if budget is not None:
                budget.password_mfa_required = True
            raise
        except PGERefreshRejectedError:
            # Concurrent usage and billing requests must not retry the same revoked session.
            self._refresh_rejected = True
            raise
        except PGEPasswordRejectedError:
            self._remember_password_rejected()
            raise
        except PGEConnectionError as exc:
            # Marked as a login failure, so a caller walking many requests can
            # tell it from a failure of its own request and stop (fork issue 130).
            raise PGELoginConnectionError(str(exc)) from exc

        if result.password_rejected:
            self._remember_password_rejected()
        self._token = PGEToken(
            access_token=result.access_token,
            expires_at=result.expires_at,
        )
        if result.encrypted_person_id:
            self._encrypted_person_id = result.encrypted_person_id
        if result.refresh_credential:
            self._refresh_credential = result.refresh_credential
        if result.device_key and self._refresh_credential:
            self._device_key = result.device_key
