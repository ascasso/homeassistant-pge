class PGEError(Exception):
    pass


class PGEAuthenticationError(PGEError):
    pass


class PGETokenRejectedError(PGEAuthenticationError):
    """PGE rejected a token this process just obtained, or forced renewals are paused.

    Raised instead of logging in again, so a persistent rejection cannot turn
    into one login per request.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PGEAuthorizationError(PGEError):
    pass


class PGERateLimitError(PGEError):
    """GraphQL HTTP 429 or Cognito InitiateAuth throttle / password-attempt lockout."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PGEConnectionError(PGEError):
    pass


class PGERedirectError(PGEConnectionError):
    """A PGE or Cognito host answered with a 3xx redirect.

    Redirects are never followed, because a credential would go with them. It
    is a host failure, and a retry on the same host gets the same answer.
    """


class PGEGraphQLError(PGEError):
    def __init__(self, message: str, errors: list[dict] | None = None) -> None:
        super().__init__(message)
        self.graphql_errors = errors or []


class PGESchemaError(PGEError):
    pass


class PGENoDataError(PGEError):
    pass


class PGEAccountNotFoundError(PGEError):
    pass


class PGEMfaUnsupportedError(PGEAuthenticationError):
    """Account requires MFA — unsupported by this integration."""


class PGECaptchaUnsupportedError(PGEAuthenticationError):
    """Login requires CAPTCHA/device challenge — unsupported."""


class PGEPasswordRejectedError(PGEAuthenticationError):
    """PGE definitely refused the stored password.

    Raised only by the password login, and only when Cognito says the username
    or password is wrong, the user does not exist, or a password reset or a new
    password is required. Sending the same password again cannot succeed and
    counts toward Cognito's lockout, so it must not be retried until the user
    enters new credentials.
    """


class PGEDiscoveryIncompleteError(PGEError):
    """Credential HTTP chain not yet discovered / fixture-backed."""
