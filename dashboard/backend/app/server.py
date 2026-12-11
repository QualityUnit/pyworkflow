"""FastAPI application factory."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from app.config import AuthMode, Settings, settings
from app.rest import router as api_router

_INSECURE_BANNER = """
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
!! DASHBOARD_INSECURE_NO_AUTH=true: the dashboard API runs WITHOUT authentication.
!! Any local process or user that can reach {host}:{port} can read all workflow
!! data and start workflows. Use this for local development only and set
!! DASHBOARD_API_TOKEN everywhere else.
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"""


def check_access_control(app_settings: Settings) -> AuthMode:
    """Validate access-control settings and log how the API is protected.

    Raises:
        DashboardConfigError: If the API would be served without authentication.
    """
    mode = app_settings.validate_access_control()
    if mode is AuthMode.INSECURE_LOCAL:
        logger.warning(_INSECURE_BANNER.format(host=app_settings.host, port=app_settings.port))
    else:
        if app_settings.insecure_no_auth:
            logger.warning(
                "DASHBOARD_INSECURE_NO_AUTH is ignored because DASHBOARD_API_TOKEN is set"
            )
        logger.info("Dashboard API requires a bearer token (DASHBOARD_API_TOKEN)")
    return mode


def _initialize_pyworkflow() -> None:
    """Initialize pyworkflow configuration and discover workflows.

    Priority:
    1. If pyworkflow_config_path is set, load from that path (includes discovery)
    2. Otherwise, load from pyworkflow.config.yaml in cwd and discover workflows
    """
    import pyworkflow

    if settings.pyworkflow_config_path:
        # configure_from_yaml automatically discovers workflows
        pyworkflow.configure_from_yaml(settings.pyworkflow_config_path)
    else:
        # Load config without discovery, then discover from cwd config
        pyworkflow.get_config()
        # Discover workflows from pyworkflow.config.yaml in cwd
        pyworkflow.discover_workflows()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler.

    Startup: Refuse to start without access control, then initialize pyworkflow
    Shutdown: Disconnect storage
    """
    # Startup
    check_access_control(app.state.settings)
    _initialize_pyworkflow()

    # Reset cached storage instance to ensure fresh initialization
    from app.dependencies.storage import get_storage, reset_storage_cache

    reset_storage_cache()

    # Initialize and connect storage backend
    storage = await get_storage()
    if hasattr(storage, "connect"):
        await storage.connect()
    if hasattr(storage, "initialize"):
        await storage.initialize()

    yield

    # Shutdown - disconnect storage
    if hasattr(storage, "disconnect"):
        await storage.disconnect()


def create_app(app_settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        app_settings: Settings to use. Defaults to settings read from the environment
            when the app is created.
    """
    if app_settings is None:
        app_settings = Settings()

    docs_enabled = app_settings.enable_docs
    app = FastAPI(
        title="PyWorkflow Dashboard API",
        description="REST API for monitoring PyWorkflow workflows",
        version="0.1.0",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )
    app.state.settings = app_settings

    # Configure CORS. Credentials travel in the Authorization header, never in
    # cookies, so cross-origin requests do not need (and are not allowed) cookies.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )

    # Include API routes
    app.include_router(api_router)

    return app


app = create_app(settings)
