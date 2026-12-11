"""Access control for the dashboard API.

Every API route except the health check is protected twice:

* The workflows and runs routers use ``ProtectedAPIRoute``, which checks access before
  FastAPI reads the request body, so an anonymous caller never reaches body parsing.
* The protected router in ``app/rest/v1/__init__.py`` adds ``PROTECTED_API_DEPENDENCIES``,
  which repeats the checks for any route on it and declares the bearer scheme in OpenAPI.
"""

import hmac
from collections.abc import Callable, Coroutine
from email.message import Message
from typing import Any

from fastapi import Depends, HTTPException, Request, Response, Security, params, status
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param

from app.config import AuthMode, DashboardConfigError, Settings, is_loopback_host

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# A reverse proxy in front of the server makes remote clients look local.
_FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip")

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


def check_api_auth(request: Request) -> None:
    """Reject the request unless it carries the configured bearer token.

    Fails closed: if the configuration would be refused at startup, nothing is served.
    """
    settings = get_settings(request)
    try:
        mode = settings.validate_access_control()
    except DashboardConfigError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard authentication is not configured",
        ) from None

    if mode is AuthMode.TOKEN and settings.api_token is not None:
        scheme, credentials = get_authorization_scheme_param(request.headers.get("authorization"))
        if scheme.lower() != "bearer" or not credentials:
            raise _unauthorized()
        expected = settings.api_token.get_secret_value().encode()
        if not hmac.compare_digest(credentials.encode(), expected):
            raise _unauthorized()
        return

    if mode is AuthMode.INSECURE_LOCAL:
        client_host = request.client.host if request.client else None
        proxied = any(name in request.headers for name in _FORWARDING_HEADERS)
        if is_loopback_host(client_host) and not proxied:
            return
        raise _unauthorized()

    raise _unauthorized()


def check_json_content_type(request: Request) -> None:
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


async def require_api_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> None:
    """Dependency form of ``check_api_auth``."""
    # ``credentials`` declares the bearer scheme in OpenAPI; the check reads the header.
    del credentials
    check_api_auth(request)


async def require_json_content_type(request: Request) -> None:
    """Dependency form of ``check_json_content_type``."""
    check_json_content_type(request)


class ProtectedAPIRoute(APIRoute):
    """An API route that checks access before the request body is read."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def protected_handler(request: Request) -> Response:
            check_api_auth(request)
            check_json_content_type(request)
            return await handler(request)

        return protected_handler


# Order matters: authenticate before anything else is checked.
PROTECTED_API_DEPENDENCIES: list[params.Depends] = [
    Depends(require_api_auth),
    Depends(require_json_content_type),
]
