"""Dashboard configuration using pydantic-settings."""

import ipaddress
import re
from enum import Enum

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, DotEnvSettingsSource, PydanticBaseSettingsSource

MIN_API_TOKEN_LENGTH = 32
# Visible ASCII only: the token travels in an HTTP header and is typed into the sign-in form.
_API_TOKEN_PATTERN = re.compile(r"[\x21-\x7e]+")


class DashboardConfigError(RuntimeError):
    """The dashboard is configured in a way that would expose it without access control."""


class AuthMode(Enum):
    """How the dashboard API authenticates requests."""

    TOKEN = "token"  # Bearer token from DASHBOARD_API_TOKEN
    INSECURE_LOCAL = "insecure_local"  # DASHBOARD_INSECURE_NO_AUTH on a loopback host
    UNCONFIGURED = "unconfigured"  # no credential: serve nothing but /health


def is_loopback_host(host: str | None) -> bool:
    """Return True if ``host`` is a loopback address or ``localhost``."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class _DashboardDotEnvSource(DotEnvSettingsSource):
    """Read only DASHBOARD_* keys from the .env file.

    In Docker setups the working directory's .env is shared with docker compose and the
    user's project, so it holds unrelated keys. Some pydantic-settings releases (including
    the one pinned in the Docker image) fail on such keys, so drop them before parsing.
    """

    def _load_env_vars(self):  # type: ignore[no-untyped-def]
        env_vars = super()._load_env_vars()
        prefix = (self.env_prefix or "").lower()
        if not prefix:
            return env_vars
        return {
            key: value
            for key, value in env_vars.items()
            if key.lower().startswith(prefix) and len(key) > len(prefix)
        }


class Settings(BaseSettings):
    """Dashboard settings loaded from environment variables."""

    # PyWorkflow configuration
    pyworkflow_config_path: str | None = None  # Path to pyworkflow.config.yaml

    # Fallback when no storage is configured by PyWorkflow.
    storage_type: str = "file"
    storage_path: str = "./pyworkflow_data"

    # Server configuration. Bind to loopback unless told otherwise; containers set
    # DASHBOARD_HOST=0.0.0.0 explicitly and must then configure DASHBOARD_API_TOKEN.
    host: str = "127.0.0.1"
    port: int = 8585

    # Access control. Every API route except /api/v1/health requires
    # "Authorization: Bearer <api_token>".
    api_token: SecretStr | None = None
    # Local development only: serve the API without a token. Honoured only when the
    # server binds to a loopback address, and then only for loopback clients.
    insecure_no_auth: bool = False

    # Interactive API docs (/docs, /redoc, /openapi.json) are off unless enabled.
    enable_docs: bool = False

    @field_validator("host")
    @classmethod
    def _strip_ipv6_brackets(cls, value: str) -> str:
        # "[::1]" is URL syntax; uvicorn binds the bare address.
        if value.startswith("[") and value.endswith("]"):
            return value[1:-1]
        return value

    # CORS configuration
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    # Debug mode
    debug: bool = False

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        if isinstance(dotenv_settings, DotEnvSettingsSource):
            dotenv_settings = _DashboardDotEnvSource(
                settings_cls,
                env_file=dotenv_settings.env_file,
                env_file_encoding=dotenv_settings.env_file_encoding,
                case_sensitive=dotenv_settings.case_sensitive,
                env_prefix=dotenv_settings.env_prefix,
                env_nested_delimiter=dotenv_settings.env_nested_delimiter,
            )
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    def validate_access_control(self) -> AuthMode:
        """Check that the API will not be served without access control.

        Raises:
            DashboardConfigError: With a message telling the operator what to set.
        """
        token = self.api_token.get_secret_value() if self.api_token is not None else ""
        if token:
            if len(token) < MIN_API_TOKEN_LENGTH:
                raise DashboardConfigError(
                    f"DASHBOARD_API_TOKEN must be at least {MIN_API_TOKEN_LENGTH} characters "
                    "long. Generate one with: openssl rand -hex 32"
                )
            if not _API_TOKEN_PATTERN.fullmatch(token):
                raise DashboardConfigError(
                    "DASHBOARD_API_TOKEN may only contain visible ASCII characters, without "
                    "spaces. Generate one with: openssl rand -hex 32"
                )
            return AuthMode.TOKEN

        if self.insecure_no_auth:
            if not is_loopback_host(self.host):
                raise DashboardConfigError(
                    "DASHBOARD_INSECURE_NO_AUTH is only allowed when the dashboard binds to a "
                    f"loopback address (DASHBOARD_HOST=127.0.0.1), not {self.host!r}. "
                    "Set DASHBOARD_API_TOKEN instead to serve the dashboard on the network."
                )
            return AuthMode.INSECURE_LOCAL

        raise DashboardConfigError(
            "The dashboard API requires authentication, but DASHBOARD_API_TOKEN is not set. "
            "Set DASHBOARD_API_TOKEN to a random secret of at least "
            f"{MIN_API_TOKEN_LENGTH} characters (for example: openssl rand -hex 32) and "
            "enter the same token in the dashboard sign-in page. For local development "
            "only, DASHBOARD_INSECURE_NO_AUTH=true disables authentication when "
            "DASHBOARD_HOST is 127.0.0.1."
        )

    class Config:
        env_prefix = "DASHBOARD_"
        env_file = ".env"
        env_file_encoding = "utf-8"
        # The .env file is shared with docker compose and may hold unrelated keys.
        extra = "ignore"


settings = Settings()
