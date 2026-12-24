class PGEError(Exception):
    pass


class PGEAuthenticationError(PGEError):
    pass


class PGERefreshRejectedError(PGEAuthenticationError):
    """The refresh credential is no longer usable. Interactive sign-in is required."""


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


# ``PGERateLimitError.service`` for a login rate limit: the service that sent it.
RATE_LIMIT_COGNITO = "Cognito"
RATE_LIMIT_PGE_API = "PGE API"


class PGERateLimitError(PGEError):
    """PGE API HTTP 429 (GraphQL, token exchange, bill PDF) or Cognito throttle / password-attempt lockout.

    ``service`` names the service of a login rate limit (``RATE_LIMIT_COGNITO``
    or ``RATE_LIMIT_PGE_API``), so a log line does not guess it; ``None`` when
    unknown, for example while a login cooldown is running.
    """

    def __init__(self, message: str, *, retry_after: float | None = None, service: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.service = service


class PGEConnectionError(PGEError):
    pass


class PGELoginConnectionError(PGEConnectionError):
    """A login failed with a connection error (fork issue 130).

    Raised by ``PGEAuthManager`` for a Cognito 403 or 5xx, an Apigee 403, no
    PGE host left, or a transport failure during a login. Not about the
    request that needed the token: a caller that walks many requests (a
    backfill, the bill PDF sync) stops instead of logging in again for the
    next one.
    """


class PGERedirectError(PGEConnectionError):
    """A PGE or Cognito host answered with a 3xx redirect.

    Redirects are never followed, because a credential would go with them. It
    is a host failure, and a retry on the same host gets the same answer.
    """


class PGEDocumentRejectedError(PGEConnectionError):
    """The GraphQL route answered HTTP 400 with a JSON body.

    The server refused the document itself, for example a field or a variable
    type its schema does not have, so the same request fails every time
    (fork issue 34). It stays a ``PGEConnectionError`` so every existing
    handler treats it as before; a caller that wants to report a rejected
    document louder than an outage catches this class first.
    """


class PGEGraphQLError(PGEError):
    def __init__(self, message: str, errors: list[dict] | None = None) -> None:
        super().__init__(message)
        self.graphql_errors = errors or []


class PGESchemaError(PGEError):
    pass


class PGEMfaUnsupportedError(PGEAuthenticationError):
    """A challenge requires interactive sign-in or an unsupported verification method."""


class PGEPasswordMfaRequiredError(PGEMfaUnsupportedError):
    """A background password login met an MFA challenge, or one was met before.

    Cognito texts the phone when it sends an SMS challenge, so the stored
    password is not sent by a background login again: the user signs in
    through reauth, with the code, and the entry moves to the device-bound
    session.
    """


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
