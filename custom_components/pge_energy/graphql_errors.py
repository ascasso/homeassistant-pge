"""GraphQL error classification and HTTP error text redaction for both API clients."""

from __future__ import annotations

import re
from typing import Any

from .exceptions import PGEAuthenticationError, PGEAuthorizationError, PGEGraphQLError

_EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_LONG_ID_RE = re.compile(r"\b\d{8,12}\b")
_GRAPHQL_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_]{1,40}")


def _sanitize_error_text(text: str, *, limit: int = 200) -> str:
    """Strip likely account/person identifiers before logging."""
    cleaned = _JWT_RE.sub("[jwt]", text)
    cleaned = _EMAIL_RE.sub("[email]", cleaned)
    cleaned = _LONG_ID_RE.sub("[id]", cleaned)
    return cleaned[:limit]


def _graphql_authentication_reason(joined: str) -> str:
    """Fixed auth category. Server text is only a classifier, never the message."""
    if "unauthenticated" in joined or "unauthoriz" in joined:
        return "GraphQL rejected the session as unauthenticated"
    if "token" in joined:
        return "GraphQL rejected the access token"
    return "GraphQL authentication failed"


def _graphql_authorization_reason(joined: str) -> str:
    """Fixed authorization category. Server text is only a classifier."""
    if "forbidden" in joined:
        return "GraphQL rejected the request as forbidden"
    if "access denied" in joined:
        return "GraphQL rejected the request as access denied"
    return "GraphQL rejected the request as not allowed"


def _classify_graphql_errors(errors: list[dict[str, Any]]) -> None:
    messages = " | ".join(str(e.get("message", e)) for e in errors if isinstance(e, dict))
    joined = messages.lower()
    if any(x in joined for x in ("unauthoriz", "unauthenticated", "token", "auth")):
        raise PGEAuthenticationError(_graphql_authentication_reason(joined))
    if any(x in joined for x in ("forbidden", "not allowed", "access denied")):
        raise PGEAuthorizationError(_graphql_authorization_reason(joined))

    for error in errors:
        if not isinstance(error, dict):
            continue
        details = []
        extensions = error.get("extensions")
        code = extensions.get("code") if isinstance(extensions, dict) else None
        if isinstance(code, str) and _GRAPHQL_IDENTIFIER_RE.fullmatch(code):
            details.append(f"code {code}")
        path = error.get("path")
        field = path[0] if isinstance(path, list) and path else None
        if isinstance(field, str) and _GRAPHQL_IDENTIFIER_RE.fullmatch(field):
            details.append(f"field {field}")
        if details:
            raise PGEGraphQLError(f"GraphQL request failed ({', '.join(details)})", errors)
    raise PGEGraphQLError("GraphQL request failed", errors)
