"""Access control for the dashboard API.

Every API router except the health check is mounted with ``PROTECTED_API_DEPENDENCIES``
(see ``app/rest/v1/__init__.py``), so a route added to those routers is protected without
further work.
"""

import hmac
from email.message import Message

from fastapi import Depends, HTTPException, Request, Security, params, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import AuthMode, Settings, is_loopback_host

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_bearer = HTTPBearer(
    auto_error=False,
    description="The dashboard API token (DASHBOARD_API_TOKEN).",
)


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_settings(request: Request) -> Settings:
    """Return the settings the application was created with."""
    settings: Settings = request.app.state.settings
    return settings


async def require_api_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> None:
    """Reject the request unless it carries the configured bearer token.

    Fails closed: when no credential is configured, nothing is served.
    """
    settings = get_settings(request)
    mode = settings.auth_mode()

    if mode is AuthMode.TOKEN and settings.api_token is not None:
        expected = settings.api_token.get_secret_value().encode()
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise _unauthorized()
        if not hmac.compare_digest(credentials.credentials.encode(), expected):
            raise _unauthorized()
        return

    if mode is AuthMode.INSECURE_LOCAL:
        client_host = request.client.host if request.client else None
        if is_loopback_host(client_host):
            return
        raise _unauthorized()

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Dashboard authentication is not configured",
    )


async def require_json_content_type(request: Request) -> None:
    """Require ``Content-Type: application/json`` on state-changing requests.

    Browsers send cross-site requests with other content types (or none) without a CORS
    preflight, so requiring JSON keeps those requests from reaching a handler.
    """
    if request.method not in _UNSAFE_METHODS:
        return
    message = Message()
    message["content-type"] = request.headers.get("content-type", "")
    # An absent or empty header parses as text/plain.
    if message.get_content_type() != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be application/json",
        )


# Order matters: authenticate before anything else is checked.
PROTECTED_API_DEPENDENCIES: list[params.Depends] = [
    Depends(require_api_auth),
    Depends(require_json_content_type),
]
