from __future__ import annotations

import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.pge_energy.api_host import ApiHostResolver
from custom_components.pge_energy.const import PGE_API_HOSTS
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEMfaUnsupportedError,
    PGEPasswordRejectedError,
    PGERateLimitError,
)
from custom_components.pge_energy.portal_auth import (
    _classify_cognito_error,
    _cognito_initiate_auth,
    _extract_accounts,
    _extract_detail_list_accounts,
    _merge_account_ids,
    _total_accounts_from_meta,
    async_login_or_refresh,
    classify_challenge,
)


class TestClassifyCognitoError:
    def test_too_many_requests(self):
        with pytest.raises(PGERateLimitError) as excinfo:
            _classify_cognito_error(
                {"__type": "TooManyRequestsException", "message": "Too many requests"},
                auth_flow="USER_PASSWORD_AUTH",
            )
        assert excinfo.value.retry_after == 60.0

    def test_password_attempts_exceeded_before_not_authorized(self):
        with pytest.raises(PGERateLimitError) as excinfo:
            _classify_cognito_error(
                {
                    "__type": "NotAuthorizedException",
                    "message": "Password attempts exceeded",
                },
                auth_flow="USER_PASSWORD_AUTH",
            )
        assert excinfo.value.retry_after == 900.0

    def test_incorrect_password_still_auth_error(self):
        with pytest.raises(PGEAuthenticationError):
            _classify_cognito_error(
                {
                    "__type": "NotAuthorizedException",
                    "message": "Incorrect username or password.",
                },
                auth_flow="USER_PASSWORD_AUTH",
            )


@pytest.mark.asyncio
async def test_cognito_json_401_still_maps_rate_limit() -> None:
    session = _mock_session_post([(401, {"__type": "TooManyRequestsException", "message": "Too many requests"})])
    with pytest.raises(PGERateLimitError):
        await _cognito_initiate_auth(
            session,
            auth_flow="USER_PASSWORD_AUTH",
            auth_parameters={"USERNAME": "user", "PASSWORD": "secret"},
        )


class TestClassifyChallenge:
    def test_mfa_generic_key(self):
        with pytest.raises(PGEMfaUnsupportedError):
            classify_challenge({"mfaRequired": True})

    def test_mfa_challenge_name(self):
        with pytest.raises(PGEMfaUnsupportedError):
            classify_challenge({"ChallengeName": "SMS_MFA"})

    def test_mfa_status(self):
        with pytest.raises(PGEMfaUnsupportedError):
            classify_challenge({"status": "MFA_REQUIRED"})

    def test_captcha(self):
        with pytest.raises(PGECaptchaUnsupportedError):
            classify_challenge({"captchaRequired": True})

    def test_clean(self):
        classify_challenge({"ok": True})


def _mock_session_post(responses: list[tuple[int, dict]]):
    """Build an aiohttp ClientSession mock that returns queued JSON responses."""
    queue = list(responses)

    class _Resp:
        def __init__(self, status: int, payload: dict):
            self.status = status
            self._payload = payload

        async def json(self, content_type=None):  # noqa: ANN001
            return self._payload

        async def text(self) -> str:
            return ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):  # noqa: ANN002
            return False

    session = MagicMock()

    def _post(url, **kwargs):  # noqa: ANN003
        assert queue, f"unexpected request to {url}"
        status, payload = queue.pop(0)
        return _Resp(status, payload)

    session.post = MagicMock(side_effect=_post)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


def _mock_session_post_with_connection_errors(num_initial_errors: int, responses: list[tuple[int, dict]]):
    """Build a session mock that raises aiohttp.ClientError on the first
    ``num_initial_errors`` post() calls, then returns queued responses.
    Used to test exponential-backoff retry behavior for connection errors.
    """
    queue = list(responses)
    call_count = [0]

    class _Resp:
        def __init__(self, status: int, payload: dict):
            self.status = status
            self._payload = payload

        async def json(self, content_type=None):  # noqa: ANN001
            return self._payload

        async def text(self) -> str:
            return ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):  # noqa: ANN002
            return False

    session = MagicMock()

    def _post(url, **kwargs):  # noqa: ANN003
        call_count[0] += 1
        if call_count[0] <= num_initial_errors:
            raise aiohttp.ClientConnectorError("connection refused", OSError("connection refused"))
        if not queue:
            raise AssertionError(f"unexpected request to {url}")
        status, payload = queue.pop(0)
        return _Resp(status, payload)

    session.post = MagicMock(side_effect=_post)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


class TestLoginOrRefresh:
    @pytest.mark.asyncio
    async def test_password_login_success(self):
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "0000000000",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.access_token == "apigee-bearer"
        assert result.encrypted_person_id == "enc-person"
        assert result.account_ids == ["0000000000"]
        assert result.refresh_credential == "refresh-token-value"
        assert result.expires_at == datetime.fromtimestamp(1893456000, tz=UTC)

    @pytest.mark.asyncio
    async def test_mfa_challenge_fails_closed(self):
        session = _mock_session_post([(200, {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "sess"})])
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            pytest.raises(PGEMfaUnsupportedError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )

    @pytest.mark.asyncio
    async def test_not_authorized(self):
        session = _mock_session_post(
            [
                (
                    400,
                    {
                        "__type": "NotAuthorizedException",
                        "message": "Incorrect username or password.",
                    },
                )
            ]
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            pytest.raises(PGEAuthenticationError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )

    @pytest.mark.asyncio
    async def test_rate_limit_does_not_fall_back_to_refresh(self):
        session = _mock_session_post(
            [
                (
                    400,
                    {
                        "__type": "TooManyRequestsException",
                        "message": "Too many requests",
                    },
                )
            ]
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            pytest.raises(PGERateLimitError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="must-not-be-used",
            )
        # Only the password InitiateAuth — no refresh InitiateAuth / Apigee / GraphQL.
        assert session.post.call_count == 1

    @pytest.mark.asyncio
    async def test_refresh_credential_path(self):
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer-2", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "groups": [],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password=None,
                refresh_credential="prior-refresh",
            )
        assert result.access_token == "apigee-bearer-2"
        assert result.refresh_credential == "prior-refresh"

    @pytest.mark.asyncio
    async def test_password_preferred_over_refresh(self):
        """When password is present, login with password (not Cognito refresh)."""
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-from-password",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-from-password", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "111",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="stale-refresh-should-not-be-used",
            )
        assert result.access_token == "apigee-from-password"
        assert result.refresh_credential == "refresh-from-password"

    @pytest.mark.asyncio
    async def test_connection_error_retries_then_succeeds(self, caplog):
        """ClientConnectorError is retried; succeeds on the second attempt."""
        import logging

        caplog.set_level(logging.DEBUG)
        session = _mock_session_post_with_connection_errors(
            num_initial_errors=1,
            responses=[
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "0000000000",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
            ],
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            patch(
                "custom_components.pge_energy.portal_auth.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.access_token == "apigee-bearer"
        assert result.account_ids == ["0000000000"]
        # One connection error → one retry → one sleep with exponential backoff
        assert mock_sleep.call_count == 1
        delay = mock_sleep.call_args[0][0]
        assert delay == 1  # first retry: 2^0 = 1s

        # Logging assertions: exactly one INFO record, zero WARNING records
        pge_logs = [r for r in caplog.records if r.name == "custom_components.pge_energy.portal_auth"]
        info_logs = [r for r in pge_logs if r.levelno == logging.INFO]
        warning_logs = [r for r in pge_logs if r.levelno == logging.WARNING]
        assert len(info_logs) == 1
        assert len(warning_logs) == 0
        assert "PGE Cognito connection error on attempt 1 of 5" in info_logs[0].message
        assert "retrying in 1s" in info_logs[0].message
        assert "ClientConnectorError" in info_logs[0].message
        # No credentials, email, or query string in log
        assert "secret" not in info_logs[0].message
        assert "user@example.com" not in info_logs[0].message

    @pytest.mark.asyncio
    async def test_connection_error_exhausts_retries(self, caplog):
        """After the max connection-error retries, raises PGEConnectionError."""
        import logging

        caplog.set_level(logging.DEBUG)
        session = _mock_session_post_with_connection_errors(
            num_initial_errors=5,
            responses=[],
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            patch(
                "custom_components.pge_energy.portal_auth.asyncio.sleep",
                new_callable=AsyncMock,
            ),
            pytest.raises(PGEConnectionError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        # 5 connection errors → 5 Cognito post calls, 4 sleeps between them
        assert session.post.call_count == 5

        # Logging assertions: exactly one WARNING record with the underlying message
        pge_logs = [r for r in caplog.records if r.name == "custom_components.pge_energy.portal_auth"]
        warning_logs = [r for r in pge_logs if r.levelno == logging.WARNING]
        info_logs = [r for r in pge_logs if r.levelno == logging.INFO]
        assert len(warning_logs) == 1
        assert len(info_logs) == 4  # 4 retry attempts logged at INFO
        assert "PGE Cognito connection failed after 5 attempts" in warning_logs[0].message
        assert "ClientConnectorError" in warning_logs[0].message
        # No credentials, email, or query string in log
        assert "secret" not in warning_logs[0].message
        assert "user@example.com" not in warning_logs[0].message

    @pytest.mark.asyncio
    async def test_connection_error_uses_exponential_backoff(self):
        """Backoff delays follow 1s, 2s, 4s, 8s across 5 failed attempts."""
        session = _mock_session_post_with_connection_errors(
            num_initial_errors=5,
            responses=[],
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            patch(
                "custom_components.pge_energy.portal_auth.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
            pytest.raises(PGEConnectionError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        delays = [call[0][0] for call in mock_sleep.call_args_list]
        assert delays == [1, 2, 4, 8]

    @pytest.mark.asyncio
    async def test_auth_error_does_not_retry(self):
        """PGEAuthenticationError (password rejection) does not retry — 1 post, 0 sleeps."""
        session = _mock_session_post(
            [
                (
                    400,
                    {
                        "__type": "NotAuthorizedException",
                        "message": "Incorrect username or password.",
                    },
                )
            ]
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            patch(
                "custom_components.pge_energy.portal_auth.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
            pytest.raises(PGEAuthenticationError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert session.post.call_count == 1
        assert mock_sleep.call_count == 0


_CLIENT_SESSION = "custom_components.pge_energy.portal_auth.aiohttp.ClientSession"
_COGNITO_OK = (
    200,
    {
        "AuthenticationResult": {
            "IdToken": "id.jwt.token",
            "AccessToken": "access.jwt.token",
            "ExpiresIn": 3600,
            "TokenType": "Bearer",
        }
    },
)
_APIGEE_OK = (200, {"access_token": "apigee-from-refresh", "expires_at": 1893456000})
_DISCOVERY_OK = (
    200,
    {
        "data": {
            "getAccountInfo": {
                "encryptedPersonId": "enc-person",
                "groups": [{"defaultAccount": {"accountNumber": "111", "encryptedPersonId": "enc-person"}}],
            }
        }
    },
)
_INCORRECT_PASSWORD = (400, {"__type": "NotAuthorizedException", "message": "Incorrect username or password."})

# Cognito answers that mean the stored password itself will not work again.
_DEFINITE_REJECTS = {
    "incorrect-password": _INCORRECT_PASSWORD,
    "user-not-found": (400, {"__type": "UserNotFoundException", "message": "User does not exist."}),
    "reset-required": (
        400,
        {"__type": "PasswordResetRequiredException", "message": "Password reset required for the user"},
    ),
    "new-password-required": (200, {"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": "sess"}),
}

# Cognito answers that are not proof the password is wrong, with the error each must raise.
_NOT_A_REJECT = {
    "mfa": ((200, {"ChallengeName": "SMS_MFA", "Session": "sess"}), PGEMfaUnsupportedError),
    "captcha": (
        (400, {"__type": "CaptchaRequiredException", "message": "Captcha required"}),
        PGECaptchaUnsupportedError,
    ),
    "throttle": ((400, {"__type": "TooManyRequestsException", "message": "Rate exceeded"}), PGERateLimitError),
    "attempts-exceeded": (
        (400, {"__type": "NotAuthorizedException", "message": "Password attempts exceeded"}),
        PGERateLimitError,
    ),
    "locked": (
        (
            400,
            {
                "__type": "UserLambdaValidationException",
                "message": "PreAuthentication failed with error Account locked.",
            },
        ),
        PGEAuthenticationError,
    ),
    "disabled": ((400, {"__type": "NotAuthorizedException", "message": "User is disabled."}), PGEAuthenticationError),
    "risk-block": (
        (400, {"__type": "NotAuthorizedException", "message": "Unable to login because of security reasons."}),
        PGEAuthenticationError,
    ),
    # A Cognito outage is a connection failure, not a refusal (fork issue 102).
    "server-error": ((500, {"__type": "InternalErrorException", "message": "boom"}), PGEConnectionError),
    "internal-error-400": ((400, {"__type": "InternalErrorException", "message": "boom"}), PGEConnectionError),
    "json-503": ((503, {"message": "Service Unavailable"}), PGEConnectionError),
}


# The subset that must propagate without a second Cognito call.
_NO_FALLBACK = {
    k: _NOT_A_REJECT[k]
    for k in ("mfa", "captcha", "throttle", "attempts-exceeded", "server-error", "internal-error-400", "json-503")
}

# Cognito refusals of the password step that are not a definite reject, with the
# integration-written cause each must carry. The refresh credential may still work.
_REFUSALS = {
    "locked": (_NOT_A_REJECT["locked"][0], "PGE account appears locked"),
    "disabled": (_NOT_A_REJECT["disabled"][0], "PGE account appears disabled"),
    "risk-block": (_NOT_A_REJECT["risk-block"][0], "PGE login not authorized"),
    "unclassified": ((400, {"oddField": "srv-text-sentinel"}), "PGE Cognito login failed (HTTP 400)"),
}
_INVALID_REFRESH = (400, {"__type": "NotAuthorizedException", "message": "Invalid Refresh Token"})


def _auth_flows(session) -> list[str]:
    return [
        call.kwargs["json"]["AuthFlow"]
        for call in session.post.call_args_list
        if "AuthFlow" in (call.kwargs.get("json") or {})
    ]


class TestDefinitePasswordReject:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", list(_DEFINITE_REJECTS.values()), ids=list(_DEFINITE_REJECTS))
    async def test_password_flow_definite_reject_is_typed(self, response):
        session = _mock_session_post([response])
        with pytest.raises(PGEPasswordRejectedError):
            await _cognito_initiate_auth(
                session,
                auth_flow="USER_PASSWORD_AUTH",
                auth_parameters={"USERNAME": "user@example.com", "PASSWORD": "secret"},
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("response", "expected"), list(_NOT_A_REJECT.values()), ids=list(_NOT_A_REJECT))
    async def test_password_flow_other_failures_are_not_a_reject(self, response, expected):
        session = _mock_session_post([response])
        with pytest.raises(expected) as caught:
            await _cognito_initiate_auth(
                session,
                auth_flow="USER_PASSWORD_AUTH",
                auth_parameters={"USERNAME": "user@example.com", "PASSWORD": "secret"},
            )
        assert not isinstance(caught.value, PGEPasswordRejectedError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            (400, {"__type": "NotAuthorizedException", "message": "Invalid Refresh Token"}),
            (400, {"__type": "NotAuthorizedException", "message": "Incorrect username or password."}),
            _DEFINITE_REJECTS["reset-required"],
        ],
        ids=["invalid-refresh-token", "not-authorized", "reset-required"],
    )
    async def test_refresh_flow_never_reports_a_password_reject(self, response):
        session = _mock_session_post([response])
        with pytest.raises(PGEAuthenticationError) as caught:
            await _cognito_initiate_auth(
                session,
                auth_flow="REFRESH_TOKEN_AUTH",
                auth_parameters={"REFRESH_TOKEN": "prior-refresh"},
            )
        assert not isinstance(caught.value, PGEPasswordRejectedError)

    @pytest.mark.asyncio
    async def test_reject_falls_back_once_and_says_so(self):
        session = _mock_session_post([_INCORRECT_PASSWORD, _COGNITO_OK, _APIGEE_OK, _DISCOVERY_OK])
        with patch(_CLIENT_SESSION, return_value=session):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="prior-refresh",
            )
        assert result.password_rejected is True
        assert result.access_token == "apigee-from-refresh"
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH", "REFRESH_TOKEN_AUTH"]
        refresh_body = session.post.call_args_list[1].kwargs["json"]
        assert refresh_body["AuthParameters"] == {"REFRESH_TOKEN": "prior-refresh"}

    @pytest.mark.asyncio
    async def test_reject_without_refresh_credential_raises(self):
        session = _mock_session_post([_INCORRECT_PASSWORD])
        with patch(_CLIENT_SESSION, return_value=session), pytest.raises(PGEPasswordRejectedError):
            await async_login_or_refresh(email="user@example.com", password="secret", refresh_credential=None)
        assert session.post.call_count == 1

    @pytest.mark.asyncio
    async def test_reject_then_failed_refresh_stays_a_reject(self):
        """Both failed: the caller must still learn the password was refused."""
        session = _mock_session_post(
            [_INCORRECT_PASSWORD, (400, {"__type": "NotAuthorizedException", "message": "Invalid Refresh Token"})]
        )
        with patch(_CLIENT_SESSION, return_value=session), pytest.raises(PGEPasswordRejectedError) as caught:
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="prior-refresh",
            )
        assert "refresh credential" in str(caught.value)
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH", "REFRESH_TOKEN_AUTH"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("response", "expected"), list(_NO_FALLBACK.values()), ids=list(_NO_FALLBACK))
    async def test_challenge_and_rate_limit_do_not_fall_back(self, response, expected):
        session = _mock_session_post([response])
        with (
            patch(_CLIENT_SESSION, return_value=session),
            patch("custom_components.pge_energy.portal_auth.asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(expected),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="must-not-be-used",
            )
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("response", "cause"), list(_REFUSALS.values()), ids=list(_REFUSALS))
    async def test_refusal_falls_back_to_refresh_without_flag(self, response, cause, caplog):
        caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.portal_auth")
        session = _mock_session_post([response, _COGNITO_OK, _APIGEE_OK, _DISCOVERY_OK])
        with patch(_CLIENT_SESSION, return_value=session):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="prior-refresh",
            )
        assert result.access_token == "apigee-from-refresh"
        assert result.password_rejected is False
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH", "REFRESH_TOKEN_AUTH"]
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings == [f"PGE refused the password login ({cause}); using the refresh credential"]
        # Cognito's own text never reaches the log.
        server_text = str(response[1].get("message") or response[1].get("oddField"))
        assert server_text not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("response", "cause"), list(_REFUSALS.values()), ids=list(_REFUSALS))
    async def test_refusal_without_refresh_credential_propagates_unchanged(self, response, cause):
        session = _mock_session_post([response])
        with patch(_CLIENT_SESSION, return_value=session), pytest.raises(PGEAuthenticationError) as caught:
            await async_login_or_refresh(email="user@example.com", password="secret", refresh_credential=None)
        assert type(caught.value) is PGEAuthenticationError
        assert str(caught.value) == cause
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("response", "cause"), list(_REFUSALS.values()), ids=list(_REFUSALS))
    async def test_refusal_then_failed_refresh_keeps_both_causes(self, response, cause):
        session = _mock_session_post([response, _INVALID_REFRESH])
        with patch(_CLIENT_SESSION, return_value=session), pytest.raises(PGEAuthenticationError) as caught:
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="prior-refresh",
            )
        assert type(caught.value) is PGEAuthenticationError
        assert str(caught.value) == f"{cause}; the refresh credential failed too: PGE refresh credential rejected"
        assert str(caught.value.__cause__) == "PGE refresh credential rejected"
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH", "REFRESH_TOKEN_AUTH"]

    @pytest.mark.asyncio
    async def test_refusal_then_rate_limited_refresh_stays_a_rate_limit(self):
        session = _mock_session_post(
            [_REFUSALS["locked"][0], (400, {"__type": "TooManyRequestsException", "message": "Rate exceeded"})]
        )
        with patch(_CLIENT_SESSION, return_value=session), pytest.raises(PGERateLimitError):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="prior-refresh",
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("after_cognito", "error"),
        [
            ([(401, {})], PGEAuthenticationError),
            ([_APIGEE_OK, (401, {})], PGEAuthenticationError),
            # A server error is PGE failing, not the credential (fork issue 102).
            ([_APIGEE_OK, (500, {"errors": [{"message": "boom"}]})], PGEConnectionError),
            (None, PGEAuthenticationError),
        ],
        ids=["token-exchange", "account-discovery", "account-discovery-server-error", "missing-id-token"],
    )
    async def test_failure_after_accepted_password_does_not_fall_back(self, after_cognito, error):
        cognito_ok = (200, {"AuthenticationResult": {**_COGNITO_OK[1]["AuthenticationResult"], "RefreshToken": "new"}})
        if after_cognito is None:
            cognito_ok = (200, {"AuthenticationResult": {"RefreshToken": "new"}})
            after_cognito = []
        session = _mock_session_post([cognito_ok, *after_cognito])
        # One verified host: a discovery 5xx moves the login to the next host
        # (fork issue 113), and with no other host it ends there.
        resolver = ApiHostResolver(origins=(PGE_API_HOSTS[0],))
        resolver.mark_verified_for_tests(PGE_API_HOSTS[0])
        with patch(_CLIENT_SESSION, return_value=session), pytest.raises(error) as caught:
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="must-not-be-used",
                host_resolver=resolver,
            )
        assert not isinstance(caught.value, PGEPasswordRejectedError)
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH"]

    @pytest.mark.asyncio
    async def test_accepted_password_is_not_flagged(self):
        cognito_ok = (200, {"AuthenticationResult": {**_COGNITO_OK[1]["AuthenticationResult"], "RefreshToken": "new"}})
        session = _mock_session_post([cognito_ok, _APIGEE_OK, _DISCOVERY_OK])
        with patch(_CLIENT_SESSION, return_value=session):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential="prior-refresh",
            )
        assert result.password_rejected is False
        assert _auth_flows(session) == ["USER_PASSWORD_AUTH"]


class TestAccountDiscoveryMerge:
    def test_merge_preserves_order_and_dedupes(self):
        assert _merge_account_ids(["111"], ["111", "222"], ["333", "222"]) == ["111", "222", "333"]

    def test_extract_defaults_ignores_non_default_shape(self):
        person, ids = _extract_accounts(
            {
                "encryptedPersonId": "enc-person",
                "accountMeta": {"totalAccounts": 2, "hasInactiveAccounts": False},
                "groups": [
                    {
                        "numberOfAccounts": 2,
                        "defaultAccount": {"accountNumber": "1122334455"},
                    }
                ],
            }
        )
        assert person == "enc-person"
        assert ids == ["1122334455"]

    def test_extract_detail_list_collects_all_rows(self):
        person, ids = _extract_detail_list_accounts(
            {
                "totalCount": 2,
                "accounts": [
                    {"accountNumber": "1122334455", "encryptedPersonId": "enc-a"},
                    {"accountNumber": "9988776655", "encryptedPersonId": "enc-b"},
                ],
            }
        )
        assert person == "enc-a"
        assert ids == ["1122334455", "9988776655"]

    @pytest.mark.asyncio
    async def test_login_merges_non_default_detail_list_account(self):
        """Issue #20: second ACTIVE account is only on getAccountDetailList."""
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "accountMeta": {"totalAccounts": 2, "hasInactiveAccounts": False},
                                "groups": [
                                    {
                                        "groupId": "g1",
                                        "numberOfAccounts": 2,
                                        "isDefault": True,
                                        "defaultAccount": {
                                            "accountNumber": "1122334455",
                                            "encryptedPersonId": "enc-person",
                                        },
                                    }
                                ],
                            }
                        }
                    },
                ),
                (
                    200,
                    {
                        "data": {
                            "getAccountDetailList": {
                                "totalCount": 2,
                                "accounts": [
                                    {"accountNumber": "1122334455", "encryptedPersonId": "enc-person"},
                                    {"accountNumber": "9988776655", "encryptedPersonId": "enc-person"},
                                ],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.account_ids == ["1122334455", "9988776655"]
        assert session.post.call_count == 4

    @pytest.mark.asyncio
    async def test_login_soft_fails_detail_list_keeps_defaults(self):
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "1122334455",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
                (500, {"errors": [{"message": "boom"}]}),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.account_ids == ["1122334455"]

    @pytest.mark.asyncio
    async def test_login_multi_group_defaults_plus_detail_list(self):
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "accountMeta": {"totalAccounts": 3, "hasInactiveAccounts": False},
                                "groups": [
                                    {
                                        "numberOfAccounts": 1,
                                        "defaultAccount": {"accountNumber": "1111111111"},
                                    },
                                    {
                                        "numberOfAccounts": 2,
                                        "defaultAccount": {"accountNumber": "2222222222"},
                                    },
                                ],
                            }
                        }
                    },
                ),
                (
                    200,
                    {
                        "data": {
                            "getAccountDetailList": {
                                "totalCount": 3,
                                "accounts": [
                                    {"accountNumber": "1111111111"},
                                    {"accountNumber": "2222222222"},
                                    {"accountNumber": "3333333333"},
                                ],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.account_ids == ["1111111111", "2222222222", "3333333333"]

    @pytest.mark.asyncio
    async def test_login_skips_detail_list_when_total_accounts_covered(self):
        """Single-account login (totalAccounts=1) must not make the extra detail-list call."""
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "accountMeta": {"totalAccounts": 1, "hasInactiveAccounts": False},
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "1122334455",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.account_ids == ["1122334455"]
        # Cognito + Apigee token + getAccountInfo only — no detail-list round-trip.
        assert session.post.call_count == 3

    @pytest.mark.asyncio
    async def test_login_detail_list_mfa_challenge_fails_closed(self):
        """MFA challenge on the detail-list call must fail closed, not soft-fail."""
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "accountMeta": {"totalAccounts": 2, "hasInactiveAccounts": False},
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "1122334455",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
                (200, {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "sess"}),
            ]
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            pytest.raises(PGEMfaUnsupportedError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )

    @pytest.mark.asyncio
    async def test_login_detail_list_captcha_challenge_fails_closed(self):
        """CAPTCHA challenge on the detail-list call must fail closed, not soft-fail."""
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "accountMeta": {"totalAccounts": 2, "hasInactiveAccounts": False},
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "1122334455",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
                (200, {"captchaRequired": True}),
            ]
        )
        with (
            patch(
                "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
                return_value=session,
            ),
            pytest.raises(PGECaptchaUnsupportedError),
        ):
            await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )

    @pytest.mark.asyncio
    async def test_detail_list_request_uses_minimal_document_and_bearer(self):
        """Discovery must send the minimal document with a fresh bearer, not the billing overfetch."""
        session = _mock_session_post(
            [
                (
                    200,
                    {
                        "AuthenticationResult": {
                            "IdToken": "id.jwt.token",
                            "AccessToken": "access.jwt.token",
                            "RefreshToken": "refresh-token-value",
                            "ExpiresIn": 3600,
                            "TokenType": "Bearer",
                        }
                    },
                ),
                (200, {"access_token": "apigee-bearer", "expires_at": 1893456000}),
                (
                    200,
                    {
                        "data": {
                            "getAccountInfo": {
                                "encryptedPersonId": "enc-person",
                                "accountMeta": {"totalAccounts": 2, "hasInactiveAccounts": False},
                                "groups": [
                                    {
                                        "defaultAccount": {
                                            "accountNumber": "1122334455",
                                            "encryptedPersonId": "enc-person",
                                        }
                                    }
                                ],
                            }
                        }
                    },
                ),
                (
                    200,
                    {
                        "data": {
                            "getAccountDetailList": {
                                "totalCount": 2,
                                "accounts": [
                                    {"accountNumber": "1122334455", "encryptedPersonId": "enc-person"},
                                    {"accountNumber": "9988776655", "encryptedPersonId": "enc-person"},
                                ],
                            }
                        }
                    },
                ),
            ]
        )
        with patch(
            "custom_components.pge_energy.portal_auth.aiohttp.ClientSession",
            return_value=session,
        ):
            result = await async_login_or_refresh(
                email="user@example.com",
                password="secret",
                refresh_credential=None,
            )
        assert result.account_ids == ["1122334455", "9988776655"]
        detail_call = session.post.call_args_list[3]
        assert detail_call.kwargs["headers"]["Authorization"] == "Bearer apigee-bearer"
        query = detail_call.kwargs["json"]["query"]
        assert "totalCount" in query and "accountNumber" in query
        assert "billInfo" not in query and "autoPay" not in query


class TestTotalAccountsFromMeta:
    def test_none_when_absent(self):
        assert _total_accounts_from_meta(None) is None
        assert _total_accounts_from_meta({}) is None

    def test_int_and_string(self):
        assert _total_accounts_from_meta({"totalAccounts": 2}) == 2
        assert _total_accounts_from_meta({"totalAccounts": "3"}) == 3

    def test_none_when_garbage(self):
        assert _total_accounts_from_meta({"totalAccounts": "two"}) is None
