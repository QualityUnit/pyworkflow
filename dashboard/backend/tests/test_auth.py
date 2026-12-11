"""Access-control hardening for the dashboard REST API.

These tests build the app through ``create_app()`` with configuration supplied the same
way operators supply it: ``DASHBOARD_*`` environment variables.
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest

import pyworkflow
from pyworkflow.core.registry import _registry
from pyworkflow.storage.memory import InMemoryStorageBackend

TOKEN = "test-token-0123456789abcdefghijklmnopqrstuvwxyz"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WORKFLOW_NAME = "dashboard_auth_test_workflow"

# Routes that must stay reachable without credentials.
PUBLIC_PATHS = {"/api/v1/health"}
DOCS_PATHS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch) -> Iterator[None]:
    """Run each test from an empty directory with no dashboard configuration."""
    import os

    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("DASHBOARD_"):
            monkeypatch.delenv(name)

    from app.dependencies.storage import reset_storage_cache

    reset_storage_cache()
    pyworkflow.reset_config()
    pyworkflow.configure(storage=InMemoryStorageBackend())
    yield
    _registry._workflows.pop(WORKFLOW_NAME, None)
    reset_storage_cache()
    pyworkflow.reset_config()


@pytest.fixture
def configured(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_API_TOKEN", TOKEN)


@pytest.fixture
def started_runs(monkeypatch) -> list[dict[str, Any]]:
    """Register a workflow and record calls to ``pyworkflow.start`` instead of running it."""

    _register_test_workflow()
    calls: list[dict[str, Any]] = []

    async def fake_start(func, *args, **kwargs):  # noqa: ARG001
        calls.append(kwargs)
        return "run_fake"

    monkeypatch.setattr(pyworkflow, "start", fake_start)
    return calls


def _register_test_workflow() -> None:
    @pyworkflow.workflow(name=WORKFLOW_NAME)
    async def _wf(name: str = "world") -> str:
        return name


def _make_app():
    from app.server import create_app

    return create_app()


async def _client(app, client_host: str = "127.0.0.1") -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, client=(client_host, 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://dashboard") as client:
        yield client


@pytest.fixture
async def client(configured) -> AsyncIterator[httpx.AsyncClient]:  # noqa: ARG001
    async for c in _client(_make_app()):
        yield c


def _concrete(path: str) -> str:
    return path.replace("{run_id}", "run_x").replace("{name}", "wf_x")


def _api_routes(app) -> list[tuple[str, str]]:
    """Every (method, path) the app serves, from the schema FastAPI generates.

    ``app.openapi()`` works even with the docs endpoints disabled, and unlike
    ``app.routes`` it sees through routers that newer FastAPI versions include lazily.
    """
    routes = []
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            routes.append((method.upper(), path))
    return routes


# --- authentication -------------------------------------------------------------------


async def test_every_api_route_requires_credentials(client):
    app = client._transport.app  # type: ignore[attr-defined]
    routes = [(m, p) for m, p in _api_routes(app) if p not in PUBLIC_PATHS | DOCS_PATHS]
    assert routes, "expected the API routes to be registered"
    assert ("POST", "/api/v1/runs") in routes

    for method, path in routes:
        kwargs: dict[str, Any] = {}
        if method != "GET":
            kwargs["json"] = {"workflow_name": WORKFLOW_NAME, "kwargs": {}}
        response = await client.request(method, _concrete(path), **kwargs)
        assert response.status_code == 401, (method, path, response.text)
        assert response.headers.get("www-authenticate") == "Bearer"


@pytest.mark.parametrize(
    "header",
    [
        "Bearer wrong-token-0123456789abcdefghijklmnopqrstuvwxyz",
        f"Basic {TOKEN}",
        "Bearer",
        TOKEN,
    ],
)
async def test_wrong_credentials_are_rejected(client, header):
    response = await client.get("/api/v1/runs", headers={"Authorization": header})
    assert response.status_code == 401


async def test_body_is_not_parsed_before_authentication(client, started_runs):
    """An anonymous caller gets 401 even if the body is not valid JSON."""
    app = client._transport.app  # type: ignore[attr-defined]
    unsafe = [(m, p) for m, p in _api_routes(app) if m != "GET" and p not in PUBLIC_PATHS]
    assert unsafe, "expected state-changing routes to be registered"

    for method, path in unsafe:
        response = await client.request(
            method,
            _concrete(path),
            content=b'{"workflow_name": ',
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 401, (method, path, response.text)
    assert started_runs == []


async def test_valid_token_grants_access(client):
    runs = await client.get("/api/v1/runs", headers=AUTH)
    assert runs.status_code == 200
    workflows = await client.get("/api/v1/workflows", headers=AUTH)
    assert workflows.status_code == 200


async def test_unauthenticated_start_run_does_not_start_workflow(client, started_runs):
    response = await client.post(
        "/api/v1/runs", json={"workflow_name": WORKFLOW_NAME, "kwargs": {"name": "anon"}}
    )
    assert response.status_code == 401
    assert started_runs == []


async def test_authenticated_start_run(client, started_runs):
    response = await client.post(
        "/api/v1/runs",
        json={"workflow_name": WORKFLOW_NAME, "kwargs": {"name": "ok"}},
        headers=AUTH,
    )
    assert response.status_code == 201, response.text
    assert response.json() == {"run_id": "run_fake", "workflow_name": WORKFLOW_NAME}
    assert started_runs == [{"name": "ok"}]


async def test_health_is_public_and_exposes_no_data(client):
    response = await client.get("/api/v1/health")
    assert response.status_code == 200
    assert set(response.json()) == {"status", "storage_healthy"}


# --- cross-site request protection -----------------------------------------------------


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
async def test_start_run_rejects_simple_request_content_types(
    configured,  # noqa: ARG001
    started_runs,
    content_type,
):
    """A browser can send these cross-site without a CORS preflight."""
    body = b'{"workflow_name": "' + WORKFLOW_NAME.encode() + b'", "kwargs": {}}'
    headers = dict(AUTH)
    if content_type is not None:
        headers["Content-Type"] = content_type
    async for client in _client(_make_app()):
        response = await client.post("/api/v1/runs", content=body, headers=headers)
    assert response.status_code == 415, response.text
    assert started_runs == []


async def test_start_run_without_credentials_or_json_type_is_rejected(
    configured,  # noqa: ARG001
    started_runs,
):
    """The cross-site 'simple request' shape: no credentials and no JSON content type."""
    body = b'{"workflow_name": "' + WORKFLOW_NAME.encode() + b'", "kwargs": {}}'
    async for client in _client(_make_app()):
        response = await client.post("/api/v1/runs", content=body)
    assert response.status_code in (401, 415)
    assert started_runs == []


async def test_cors_does_not_allow_credentials(client):
    response = await client.options(
        "/api/v1/runs",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 200
    assert "access-control-allow-credentials" not in response.headers
    allowed = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed

    evil = await client.options(
        "/api/v1/runs",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in evil.headers


# --- error responses -------------------------------------------------------------------


async def test_start_run_failure_returns_generic_error(client, monkeypatch):
    _register_test_workflow()

    async def failing_start(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("could not connect to postgresql://admin:hunter2@db-internal:5432")

    monkeypatch.setattr(pyworkflow, "start", failing_start)
    response = await client.post(
        "/api/v1/runs", json={"workflow_name": WORKFLOW_NAME, "kwargs": {}}, headers=AUTH
    )
    assert response.status_code == 400
    assert "hunter2" not in response.text
    assert "db-internal" not in response.text


async def test_start_run_failure_is_logged_without_variable_values(client, monkeypatch):
    """The failure is logged with a plain traceback and never with frame variables.

    loguru renders the local variables of every frame for records that carry an
    exception (its default handler has diagnose=True), and those include the request's
    Authorization header.
    """
    from loguru import logger

    _register_test_workflow()

    async def failing_start(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(pyworkflow, "start", failing_start)
    records: list[Any] = []
    sink_id = logger.add(records.append, level="DEBUG", backtrace=True, diagnose=True)
    try:
        response = await client.post(
            "/api/v1/runs", json={"workflow_name": WORKFLOW_NAME, "kwargs": {}}, headers=AUTH
        )
    finally:
        logger.remove(sink_id)

    assert response.status_code == 400
    failures = [m for m in records if "Failed to start a run" in m.record["message"]]
    assert len(failures) == 1
    message = failures[0]
    assert message.record["exception"] is None
    assert "RuntimeError: storage unavailable" in message.record["message"]
    assert TOKEN not in str(message)


async def test_start_run_unknown_workflow_is_404(client, started_runs):
    response = await client.post(
        "/api/v1/runs", json={"workflow_name": "no_such_workflow", "kwargs": {}}, headers=AUTH
    )
    assert response.status_code == 404
    assert started_runs == []


# --- API docs --------------------------------------------------------------------------


async def test_api_docs_are_disabled_by_default(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        response = await client.get(path)
        assert response.status_code == 404, path


async def test_api_docs_can_be_enabled(configured, monkeypatch):  # noqa: ARG001
    monkeypatch.setenv("DASHBOARD_ENABLE_DOCS", "true")
    async for client in _client(_make_app()):
        assert (await client.get("/openapi.json")).status_code == 200
        assert (await client.get("/docs")).status_code == 200
        # Enabling the docs does not open the API itself.
        assert (await client.get("/api/v1/runs")).status_code == 401


# --- fail-closed configuration -----------------------------------------------------------


def test_default_host_is_loopback():
    from app.config import Settings

    assert Settings().host == "127.0.0.1"


async def test_startup_refuses_without_credentials():
    from app.config import DashboardConfigError

    app = _make_app()
    with pytest.raises(DashboardConfigError, match="DASHBOARD_API_TOKEN"):
        async with app.router.lifespan_context(app):
            pass


async def test_requests_fail_closed_without_credentials_configured():
    """Even if startup validation is bypassed, an unconfigured app serves no data."""
    async for client in _client(_make_app()):
        assert (await client.get("/api/v1/runs")).status_code == 503
        assert (await client.get("/api/v1/runs", headers=AUTH)).status_code == 503
        assert (await client.get("/api/v1/health")).status_code == 200


async def test_startup_refuses_short_token(monkeypatch):
    from app.config import DashboardConfigError

    monkeypatch.setenv("DASHBOARD_API_TOKEN", "short")
    app = _make_app()
    with pytest.raises(DashboardConfigError, match="at least"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.parametrize(
    "token",
    [" " * 40, "\t" * 40, f" {TOKEN}", f"{TOKEN} ", "token with spaces 0123456789abcdef"],
)
async def test_startup_refuses_token_with_whitespace(monkeypatch, token):
    from app.config import DashboardConfigError

    monkeypatch.setenv("DASHBOARD_API_TOKEN", token)
    app = _make_app()
    with pytest.raises(DashboardConfigError, match="visible ASCII"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.parametrize("token", ["short", " " * 40])
async def test_requests_fail_closed_with_invalid_token_configured(monkeypatch, token):
    """Without startup validation, a token that startup would refuse still serves nothing."""
    monkeypatch.setenv("DASHBOARD_API_TOKEN", token)
    async for client in _client(_make_app()):
        response = await client.get("/api/v1/runs", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 503


async def test_startup_with_token_succeeds(configured):  # noqa: ARG001
    app = _make_app()
    async with app.router.lifespan_context(app):
        pass


async def test_insecure_mode_refused_on_non_loopback_host(monkeypatch):
    from app.config import DashboardConfigError

    monkeypatch.setenv("DASHBOARD_INSECURE_NO_AUTH", "true")
    monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
    app = _make_app()
    with pytest.raises(DashboardConfigError, match="127.0.0.1"):
        async with app.router.lifespan_context(app):
            pass


async def test_insecure_mode_on_loopback_allows_local_clients_only(monkeypatch):
    monkeypatch.setenv("DASHBOARD_INSECURE_NO_AUTH", "true")
    monkeypatch.setenv("DASHBOARD_HOST", "127.0.0.1")
    app = _make_app()
    async with app.router.lifespan_context(app):
        pass

    async for client in _client(app, client_host="127.0.0.1"):
        assert (await client.get("/api/v1/runs")).status_code == 200
    async for client in _client(app, client_host="203.0.113.7"):
        assert (await client.get("/api/v1/runs")).status_code == 401


@pytest.mark.parametrize(
    "header",
    [
        {"X-Forwarded-For": "127.0.0.1"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Real-IP": "127.0.0.1"},
    ],
)
async def test_insecure_mode_rejects_proxied_requests(monkeypatch, header):
    """Behind a reverse proxy every client looks local, so insecure mode refuses it."""
    monkeypatch.setenv("DASHBOARD_INSECURE_NO_AUTH", "true")
    async for client in _client(_make_app(), client_host="127.0.0.1"):
        assert (await client.get("/api/v1/runs", headers=header)).status_code == 401


@pytest.mark.parametrize("host", ["[::1]", "::1"])
def test_bracketed_ipv6_host_is_normalised(monkeypatch, host):
    from app.config import AuthMode, Settings

    monkeypatch.setenv("DASHBOARD_HOST", host)
    monkeypatch.setenv("DASHBOARD_INSECURE_NO_AUTH", "true")
    settings = Settings()
    assert settings.host == "::1"
    assert settings.validate_access_control() is AuthMode.INSECURE_LOCAL


async def test_token_takes_precedence_over_insecure_mode(configured, monkeypatch):  # noqa: ARG001
    monkeypatch.setenv("DASHBOARD_INSECURE_NO_AUTH", "true")
    async for client in _client(_make_app()):
        assert (await client.get("/api/v1/runs")).status_code == 401
        assert (await client.get("/api/v1/runs", headers=AUTH)).status_code == 200


@pytest.mark.parametrize(
    "unrelated",
    [
        "POSTGRES_PASSWORD=x",
        "PORT=not-a-number",
        "DEBUG=dummy",
        "HOST=x",
        "FOO=",
        "export FOO=1",
        "lower_case=1",
        'JSON={"a": 1}',
    ],
)
def test_token_from_shared_env_file(tmp_path, unrelated):
    """The .env next to docker-compose.yml may hold keys unrelated to the dashboard."""
    from app.config import AuthMode, Settings

    (tmp_path / ".env").write_text(f"{unrelated}\nDASHBOARD_API_TOKEN={TOKEN}\nOTHER_KEY=1\n")
    settings = Settings()
    assert settings.validate_access_control() is AuthMode.TOKEN
    assert settings.port == 8585
    assert settings.debug is False
    assert settings.host == "127.0.0.1"


def test_dashboard_keys_from_env_file_are_used(tmp_path):
    from app.config import Settings

    (tmp_path / ".env").write_text("DASHBOARD_PORT=9999\nDASHBOARD_ENABLE_DOCS=true\n")
    settings = Settings()
    assert settings.port == 9999
    assert settings.enable_docs is True
