"""
Secure defaults of the Docker Compose stacks that pyworkflow ships or generates.

Covers the compose generators used by ``pyworkflow setup`` / ``quickstart``,
the end-to-end CLI flows (with Docker itself mocked out), and the repository's
own ``docker-compose.yaml``.
"""

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

import pyworkflow
from pyworkflow.cli import main
from pyworkflow.cli.commands import quickstart as quickstart_cmd
from pyworkflow.cli.commands import setup as setup_cmd
from pyworkflow.cli.utils import docker_manager
from pyworkflow.cli.utils.config_generator import mask_url_password

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Factories for every kind of generated compose file, keyed by a short name.
GENERATORS = {
    "sqlite": lambda: docker_manager.generate_docker_compose_content(
        "sqlite", "./pyworkflow_data/pyworkflow.db"
    ),
    "file": lambda: docker_manager.generate_docker_compose_content("file", "./pyworkflow_data"),
    "memory": lambda: docker_manager.generate_docker_compose_content("memory"),
    "dynamodb": lambda: docker_manager.generate_docker_compose_content("dynamodb"),
    "postgres": lambda: docker_manager.generate_postgres_docker_compose_content(),
    "mysql": lambda: docker_manager.generate_mysql_docker_compose_content(),
    "cassandra": lambda: docker_manager.generate_cassandra_docker_compose_content(),
    "cassandra-auth": lambda: docker_manager.generate_cassandra_docker_compose_content(
        cassandra_user="app"
    ),
}

SECRET_VARS = [
    "PYWORKFLOW_REDIS_PASSWORD",
    "PYWORKFLOW_POSTGRES_PASSWORD",
    "PYWORKFLOW_MYSQL_PASSWORD",
    "PYWORKFLOW_MYSQL_ROOT_PASSWORD",
    "PYWORKFLOW_CASSANDRA_PASSWORD",
    "DASHBOARD_API_TOKEN",
]

_VAR_REF = re.compile(r"^\$\{(?P<name>[A-Z0-9_]+)(:?\?[^}]*)?\}$")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _load(content: str) -> dict[str, Any]:
    return yaml.safe_load(content)


def _env(service: dict[str, Any]) -> dict[str, str]:
    """Return a service's environment as a dict, whichever syntax it uses."""
    environment = service.get("environment") or {}
    if isinstance(environment, dict):
        return {k: str(v) for k, v in environment.items()}
    result = {}
    for item in environment:
        key, _, value = item.partition("=")
        result[key] = value
    return result


def _parse_port(spec: Any) -> tuple[str, str, str]:
    """Split a short-syntax port into (host_ip, host_port, container_port)."""
    parts = str(spec).split(":")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return "", parts[0], parts[1]
    return "", "", parts[0]


def _assert_ports_on_loopback(doc: dict[str, Any]) -> None:
    for name, service in doc["services"].items():
        for spec in service.get("ports", []):
            host_ip, _, _ = _parse_port(spec)
            assert host_ip == "127.0.0.1", f"{name} publishes {spec!r} on all interfaces"


def _assert_redis_requires_password(doc: dict[str, Any]) -> None:
    redis = doc["services"]["redis"]
    command = redis.get("command")
    words = command if isinstance(command, list) else str(command or "").split()
    assert "--requirepass" in words, f"redis command has no --requirepass: {command!r}"
    password = words[words.index("--requirepass") + 1]
    match = _VAR_REF.match(password)
    assert match and match.group("name") == "PYWORKFLOW_REDIS_PASSWORD", password


def _assert_no_literal_secrets(doc: dict[str, Any]) -> None:
    """Every *PASSWORD*/*TOKEN* value is a required ${VAR} reference, never a literal."""
    for name, service in doc["services"].items():
        for key, value in _env(service).items():
            if "PASSWORD" in key or "TOKEN" in key or key == "REDISCLI_AUTH":
                match = _VAR_REF.match(value)
                assert match, f"{name}.{key} holds a literal secret: {value!r}"
                assert match.group("name") in SECRET_VARS, (name, key, value)
                assert ":?" in value, f"{name}.{key} must be a required variable: {value!r}"
            if key.endswith(("CELERY_BROKER", "CELERY_RESULT_BACKEND")):
                assert "${PYWORKFLOW_REDIS_PASSWORD" in value, f"{name}.{key}: {value!r}"


def _assert_healthchecks_have_no_secrets(doc: dict[str, Any]) -> None:
    for name, service in doc["services"].items():
        test = service.get("healthcheck", {}).get("test", [])
        text = " ".join(test) if isinstance(test, list) else str(test)
        assert "${" not in text, f"{name} healthcheck interpolates a secret: {text!r}"
        assert not re.search(r"(^|\s)-p\S", text), f"{name} healthcheck passes -p: {text!r}"


def _assert_images_pinned(doc: dict[str, Any], expected_tag: str) -> None:
    for name, service in doc["services"].items():
        image = service.get("image", "")
        if "pyworkflow-dashboard" in image:
            repo, _, tag = image.rpartition(":")
            assert tag == expected_tag, f"{name} uses {image!r}"


def _assert_valid_dashboard_token(token: str) -> None:
    """The dashboard refuses tokens shorter than 32 characters or with whitespace."""
    assert re.fullmatch(r"[\x21-\x7e]{32,}", token), "invalid dashboard token"


def _docker_compose_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        result = subprocess.run(
            ["docker", "compose", "version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


requires_docker_compose = pytest.mark.skipif(
    not _docker_compose_available(), reason="docker compose is not available"
)


def _compose_config(directory: Path, compose_file: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in SECRET_VARS}
    return subprocess.run(
        ["docker", "compose", "-f", compose_file, "config", "--format", "json"],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


# ---------------------------------------------------------------------------
# generators
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generated_ports_bind_to_loopback(name):
    _assert_ports_on_loopback(_load(GENERATORS[name]()))


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generated_redis_requires_password(name):
    _assert_redis_requires_password(_load(GENERATORS[name]()))


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generated_compose_has_no_literal_secrets(name):
    content = GENERATORS[name]()
    _assert_no_literal_secrets(_load(content))
    _assert_healthchecks_have_no_secrets(_load(content))
    assert "PASSWORD=pyworkflow" not in content
    assert ": pyworkflow\n" not in "\n".join(
        line for line in content.splitlines() if "PASSWORD" in line
    )


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generated_dashboard_images_pinned_to_package_version(name):
    content = GENERATORS[name]()
    assert ":latest" not in content.replace("amazon/dynamodb-local:latest", "")
    _assert_images_pinned(_load(content), pyworkflow.__version__)


def test_mysql_root_and_app_passwords_are_separate():
    env = _env(_load(GENERATORS["mysql"]())["services"]["mysql"])
    assert "PYWORKFLOW_MYSQL_ROOT_PASSWORD" in env["MYSQL_ROOT_PASSWORD"]
    assert "PYWORKFLOW_MYSQL_PASSWORD" in env["MYSQL_PASSWORD"]
    assert env["MYSQL_ROOT_PASSWORD"] != env["MYSQL_PASSWORD"]


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generated_dashboard_requires_api_token(name):
    env = _env(_load(GENERATORS[name]())["services"]["dashboard-backend"])
    match = _VAR_REF.match(env["DASHBOARD_API_TOKEN"])
    assert match and match.group("name") == "DASHBOARD_API_TOKEN"
    assert ":?" in env["DASHBOARD_API_TOKEN"]
    assert "DASHBOARD_INSECURE_NO_AUTH" not in env


@pytest.mark.parametrize("storage", ["sqlite", "file", "postgres", "mysql", "cassandra"])
def test_stack_secrets_include_dashboard_api_token(storage):
    assert "DASHBOARD_API_TOKEN" in docker_manager.stack_secret_vars(storage)


def test_generated_values_cannot_inject_compose_keys():
    """A crafted storage path is refused, a merely unusual one stays one volume string (#836)."""
    hostile = "./data\n      - /:/host\n    privileged: true"
    with pytest.raises(ValueError, match="control characters"):
        docker_manager.generate_docker_compose_content("file", hostile)

    doc = _load(docker_manager.generate_docker_compose_content("file", "./my data: #1 - x"))
    backend = doc["services"]["dashboard-backend"]
    assert "privileged" not in backend
    assert len(backend["volumes"]) == 2
    assert "./my data: #1 - x:/app/project/pyworkflow_data" in backend["volumes"]


@requires_docker_compose
@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generated_compose_passes_docker_compose_config(name, tmp_path):
    (tmp_path / "docker-compose.yml").write_text(GENERATORS[name]())
    (tmp_path / ".env").write_text(
        "".join(f"{var}=s3cret{index}\n" for index, var in enumerate(SECRET_VARS))
    )

    result = _compose_config(tmp_path, "docker-compose.yml")
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)

    for service_name, service in config["services"].items():
        for port in service.get("ports", []):
            assert port.get("host_ip") == "127.0.0.1", (service_name, port)
    assert config["services"]["redis"]["command"][:3] == [
        "redis-server",
        "--requirepass",
        "s3cret0",
    ]


@requires_docker_compose
def test_generated_compose_refuses_to_start_without_env(tmp_path):
    (tmp_path / "docker-compose.yml").write_text(GENERATORS["postgres"]())
    result = _compose_config(tmp_path, "docker-compose.yml")
    assert result.returncode != 0
    # Compose versions differ in which missing variable they report first.
    missing = docker_manager.stack_secret_vars("postgres")
    assert any(var in result.stderr for var in missing), result.stderr
    assert "pyworkflow setup" in result.stderr


@requires_docker_compose
def test_generated_compose_refuses_to_start_without_dashboard_token(tmp_path):
    (tmp_path / "docker-compose.yml").write_text(GENERATORS["sqlite"]())
    (tmp_path / ".env").write_text("PYWORKFLOW_REDIS_PASSWORD=s3cret\nDASHBOARD_API_TOKEN=\n")
    result = _compose_config(tmp_path, "docker-compose.yml")
    assert result.returncode != 0
    assert "DASHBOARD_API_TOKEN" in result.stderr


# ---------------------------------------------------------------------------
# `pyworkflow setup` / `pyworkflow quickstart` end to end (Docker mocked)
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_docker(monkeypatch):
    """Pretend Docker works; record the compose commands instead of running them."""
    calls: list[list[str]] = []

    def run_docker_command(args, compose_file=None, **_kwargs):
        calls.append(list(args))
        return True, ""

    for module in (setup_cmd, quickstart_cmd):
        monkeypatch.setattr(module, "check_docker_available", lambda: (True, None))
        monkeypatch.setattr(module, "run_docker_command", run_docker_command)
        monkeypatch.setattr(module, "check_service_health", lambda _checks: {})
    return calls


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    """Run in an empty project dir, and undo env vars the CLI exports."""
    monkeypatch.chdir(tmp_path)
    for var in ("PYWORKFLOW_CELERY_BROKER", "PYWORKFLOW_CELERY_RESULT_BACKEND"):
        monkeypatch.setenv(var, "unset")
        monkeypatch.delenv(var)
    return tmp_path


def _run_cli(args: list[str]):
    result = CliRunner().invoke(main, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result


def _env_values(path: Path) -> dict[str, str]:
    from pyworkflow.cli.utils.env_file import read_env_file

    return read_env_file(path)


@pytest.mark.parametrize("storage", ["sqlite", "postgres", "mysql"])
def test_setup_non_interactive_generates_private_credentials(storage, fake_docker, isolated_env):
    if storage == "postgres":
        pytest.importorskip("asyncpg")
    if storage == "mysql":
        pytest.importorskip("aiomysql")

    _run_cli(["setup", "--non-interactive", "--storage", storage])

    env_path = isolated_env / ".env"
    assert env_path.exists()
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    secrets = _env_values(env_path)
    redis_password = secrets["PYWORKFLOW_REDIS_PASSWORD"]
    assert len(redis_password) >= 32
    _assert_valid_dashboard_token(secrets["DASHBOARD_API_TOKEN"])

    compose = (isolated_env / "docker-compose.yml").read_text()
    doc = _load(compose)
    _assert_ports_on_loopback(doc)
    _assert_redis_requires_password(doc)
    _assert_no_literal_secrets(doc)
    for value in secrets.values():
        assert value not in compose

    # Host-run workers and the CLI read these and must authenticate.
    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["celery"]["broker"] == f"redis://:{redis_password}@localhost:6379/0"
    assert config["celery"]["result_backend"] == f"redis://:{redis_password}@localhost:6379/1"

    if storage == "postgres":
        assert config["storage"]["password"] == secrets["PYWORKFLOW_POSTGRES_PASSWORD"]
    if storage == "mysql":
        assert config["storage"]["password"] == secrets["PYWORKFLOW_MYSQL_PASSWORD"]
        assert secrets["PYWORKFLOW_MYSQL_ROOT_PASSWORD"] != secrets["PYWORKFLOW_MYSQL_PASSWORD"]
    if storage in ("postgres", "mysql"):
        assert config["storage"]["password"] != "pyworkflow"


def test_setup_rerun_reuses_existing_credentials(fake_docker, isolated_env):
    pytest.importorskip("asyncpg")
    _run_cli(["setup", "--non-interactive", "--storage", "postgres"])
    first = _env_values(isolated_env / ".env")

    _run_cli(["setup", "--non-interactive", "--storage", "postgres"])

    assert _env_values(isolated_env / ".env") == first
    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["storage"]["password"] == first["PYWORKFLOW_POSTGRES_PASSWORD"]


def test_setup_keeps_existing_env_entries(fake_docker, isolated_env):
    env_path = isolated_env / ".env"
    env_path.write_text("MY_APP_SETTING=1\nPYWORKFLOW_REDIS_PASSWORD=already-there\n")
    env_path.chmod(0o644)

    _run_cli(["setup", "--non-interactive", "--storage", "sqlite"])

    text = env_path.read_text()
    assert text.startswith("MY_APP_SETTING=1\nPYWORKFLOW_REDIS_PASSWORD=already-there\n")
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["celery"]["broker"] == "redis://:already-there@localhost:6379/0"


def test_setup_summary_masks_broker_password(fake_docker, isolated_env):
    _run_cli(["setup", "--non-interactive", "--storage", "sqlite"])
    redis_password = _env_values(isolated_env / ".env")["PYWORKFLOW_REDIS_PASSWORD"]

    # The second run shows the (now authenticated) broker from the config.
    result = _run_cli(["setup", "--non-interactive", "--storage", "sqlite"])
    assert redis_password not in result.output


def test_setup_skip_docker_writes_no_default_password(isolated_env):
    pytest.importorskip("asyncpg")
    _run_cli(["setup", "--non-interactive", "--skip-docker", "--storage", "postgres"])

    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["storage"].get("password") != "pyworkflow"
    assert not (isolated_env / ".env").exists()


def test_quickstart_non_interactive_generates_private_credentials(fake_docker, isolated_env):
    _run_cli(["quickstart", "--non-interactive"])

    env_path = isolated_env / ".env"
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    secrets = _env_values(env_path)
    redis_password = secrets["PYWORKFLOW_REDIS_PASSWORD"]
    _assert_valid_dashboard_token(secrets["DASHBOARD_API_TOKEN"])

    compose = (isolated_env / "docker-compose.yml").read_text()
    doc = _load(compose)
    _assert_ports_on_loopback(doc)
    _assert_redis_requires_password(doc)
    _assert_no_literal_secrets(doc)
    assert redis_password not in compose
    assert secrets["DASHBOARD_API_TOKEN"] not in compose

    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["celery"]["broker"] == f"redis://:{redis_password}@localhost:6379/0"


def test_cli_exports_yaml_broker_for_dispatch(isolated_env):
    """`workflows run` dispatches via env-configured Celery; it must get the YAML broker."""
    (isolated_env / "pyworkflow.config.yaml").write_text(
        "celery:\n"
        "  broker: redis://:pw@localhost:6379/0\n"
        "  result_backend: redis://:pw@localhost:6379/1\n"
    )
    _run_cli(["setup", "--help"])
    assert os.environ["PYWORKFLOW_CELERY_BROKER"] == "redis://:pw@localhost:6379/0"
    assert os.environ["PYWORKFLOW_CELERY_RESULT_BACKEND"] == "redis://:pw@localhost:6379/1"


def test_cli_env_broker_takes_precedence_over_yaml(isolated_env, monkeypatch):
    (isolated_env / "pyworkflow.config.yaml").write_text(
        "celery:\n  broker: redis://:pw@localhost:6379/0\n"
    )
    monkeypatch.setenv("PYWORKFLOW_CELERY_BROKER", "redis://explicit:6379/0")
    _run_cli(["setup", "--help"])
    assert os.environ["PYWORKFLOW_CELERY_BROKER"] == "redis://explicit:6379/0"


# ---------------------------------------------------------------------------
# interactive prompts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("storage", ["postgres", "mysql"])
def test_interactive_db_password_prompt_is_masked_without_default(storage, monkeypatch):
    text_prompts: list[tuple[str, str]] = []
    masked_prompts: list[str] = []

    def fake_input_text(message, default="", validate=None):
        text_prompts.append((message, default))
        return default

    def fake_password(message, validate=None):
        masked_prompts.append(message)
        return ""

    monkeypatch.setattr(setup_cmd, "input_text", fake_input_text)
    monkeypatch.setattr(setup_cmd, "password", fake_password)
    monkeypatch.setattr(setup_cmd, "confirm", lambda *_a, **_k: False)
    monkeypatch.setattr(setup_cmd, f"_check_{storage}_available", lambda: True)

    config = setup_cmd._run_interactive_configuration(
        non_interactive=False,
        module_override=None,
        storage_override=storage,
        storage_path_override=None,
    )

    assert len(masked_prompts) == 1 and "password" in masked_prompts[0].lower()
    assert not [m for m, _ in text_prompts if "password" in m.lower()]
    # Empty answer -> no password yet; setup generates one into .env.
    assert f"{storage}_password" not in config


def test_mask_url_password():
    assert mask_url_password("redis://:abc@localhost:6379/0") == "redis://:***@localhost:6379/0"
    assert mask_url_password("redis://localhost:6379/0") == "redis://localhost:6379/0"


# ---------------------------------------------------------------------------
# repository docker-compose.yaml
# ---------------------------------------------------------------------------


def _repo_compose() -> dict[str, Any]:
    return _load((REPO_ROOT / "docker-compose.yaml").read_text())


def test_repo_compose_ports_bind_to_loopback():
    _assert_ports_on_loopback(_repo_compose())


def test_repo_compose_redis_requires_password():
    doc = _repo_compose()
    _assert_redis_requires_password(doc)
    healthcheck = " ".join(doc["services"]["redis"]["healthcheck"]["test"])
    assert "PONG" in healthcheck


def test_repo_compose_has_no_literal_secrets():
    doc = _repo_compose()
    _assert_no_literal_secrets(doc)
    _assert_healthchecks_have_no_secrets(doc)


def test_repo_compose_images_pinned_to_package_version():
    """Bump these tags together with the package version (see RELEASING.md)."""
    _assert_images_pinned(_repo_compose(), pyworkflow.__version__)


def test_example_compose_ports_bind_to_loopback():
    path = REPO_ROOT / "examples" / "celery" / "durable" / "docker-compose.yml"
    doc = _load(path.read_text())
    _assert_ports_on_loopback(doc)
    _assert_images_pinned(doc, pyworkflow.__version__)


def test_env_example_documents_every_required_variable():
    content = (REPO_ROOT / "docker-compose.yaml").read_text()
    required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", content))
    documented = set(re.findall(r"^([A-Z0-9_]+)=", (REPO_ROOT / ".env.example").read_text(), re.M))
    assert required and required <= documented


@requires_docker_compose
def test_repo_compose_passes_docker_compose_config(tmp_path):
    shutil.copy(REPO_ROOT / "docker-compose.yaml", tmp_path / "docker-compose.yaml")
    (tmp_path / ".env").write_text(
        "PYWORKFLOW_REDIS_PASSWORD=r3dis\nPYWORKFLOW_POSTGRES_PASSWORD=pg\n"
        "DASHBOARD_API_TOKEN=0123456789abcdef0123456789abcdef\n"
    )
    result = _compose_config(tmp_path, "docker-compose.yaml")
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    for service_name, service in config["services"].items():
        for port in service.get("ports", []):
            assert port.get("host_ip") == "127.0.0.1", (service_name, port)
    assert "r3dis" in config["services"]["redis"]["command"]


@requires_docker_compose
def test_repo_compose_refuses_empty_env_example(tmp_path):
    """Copying .env.example without filling it in must not start a passwordless stack."""
    shutil.copy(REPO_ROOT / "docker-compose.yaml", tmp_path / "docker-compose.yaml")
    shutil.copy(REPO_ROOT / ".env.example", tmp_path / ".env")
    result = _compose_config(tmp_path, "docker-compose.yaml")
    assert result.returncode != 0


# ---------------------------------------------------------------------------
# credentials in CLI output and shell overrides
# ---------------------------------------------------------------------------


def test_worker_run_banner_masks_broker_password(isolated_env):
    from unittest.mock import MagicMock, patch

    from pyworkflow.cli.commands.worker import worker

    config = {"celery": {"broker": "redis://:topsecret@localhost:6379/0"}}
    with (
        patch("pyworkflow.celery.app.create_celery_app", return_value=MagicMock()),
        patch("pyworkflow.cli.utils.discovery.discover_workflows"),
        patch("pyworkflow.list_workflows", return_value={}),
        patch("pyworkflow.list_steps", return_value={}),
    ):
        result = CliRunner().invoke(worker, ["run"], obj={"config": config, "module": None})

    assert "topsecret" not in result.output
    assert "redis://:***@localhost:6379/0" in result.output


def test_config_summary_masks_broker_password():
    from pyworkflow.cli.utils.config_generator import display_config_summary

    lines = display_config_summary(
        {
            "runtime": "celery",
            "storage": {"type": "sqlite"},
            "celery": {
                "broker": "redis://:topsecret@localhost:6379/0",
                "result_backend": "redis://:topsecret@localhost:6379/1",
            },
        }
    )
    assert not [line for line in lines if "topsecret" in line]


def test_setup_uses_shell_exported_password_like_compose(fake_docker, isolated_env, monkeypatch):
    """docker compose prefers shell variables over .env; the config must match."""
    monkeypatch.setenv("PYWORKFLOW_REDIS_PASSWORD", "fromshell")

    result = _run_cli(["setup", "--non-interactive", "--storage", "sqlite"])

    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["celery"]["broker"] == "redis://:fromshell@localhost:6379/0"
    assert "PYWORKFLOW_REDIS_PASSWORD" in result.output
    assert "fromshell" not in result.output


def test_quickstart_uses_shell_exported_password_like_compose(
    fake_docker, isolated_env, monkeypatch
):
    monkeypatch.setenv("PYWORKFLOW_REDIS_PASSWORD", "fromshell")

    _run_cli(["quickstart", "--non-interactive"])

    config = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())
    assert config["celery"]["broker"] == "redis://:fromshell@localhost:6379/0"


# ---------------------------------------------------------------------------
# Follow-up hardening: config files, existing configs, URL handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["postgres", "mysql"])
def test_database_healthchecks_allow_for_first_start(name):
    """Initialising a fresh data dir takes longer than interval * retries."""
    doc = _load(GENERATORS[name]())
    database = doc["services"][name]
    assert database["healthcheck"].get("start_period")


def test_setup_writes_config_and_backup_private(fake_docker, isolated_env):
    _run_cli(["setup", "--non-interactive", "--storage", "sqlite"])
    _run_cli(["setup", "--non-interactive", "--storage", "sqlite"])

    for name in ("pyworkflow.config.yaml", "pyworkflow.config.yaml.backup"):
        path = isolated_env / name
        assert path.exists(), name
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, name


def _existing_postgres_config(directory: Path, password: str = "keepme") -> None:
    (directory / "pyworkflow.config.yaml").write_text(
        yaml.safe_dump(
            {
                "module": "workflows",
                "runtime": "celery",
                "storage": {
                    "type": "postgres",
                    "host": "db.internal",
                    "port": 6543,
                    "user": "app",
                    "password": password,
                    "database": "flows",
                },
                "celery": {
                    "broker": "redis://:brokersecret@localhost:6379/0",
                    "result_backend": "redis://:brokersecret@localhost:6379/1",
                },
            }
        )
    )


@pytest.mark.parametrize("choice", ["use", "view"])
def test_setup_existing_config_hides_secrets_and_keeps_fields(
    choice, fake_docker, isolated_env, monkeypatch
):
    pytest.importorskip("asyncpg")
    _existing_postgres_config(isolated_env)
    monkeypatch.setattr(setup_cmd, "select", lambda *_a, **_k: choice)
    monkeypatch.setattr(setup_cmd, "confirm", lambda *_a, **_k: True)

    result = _run_cli(["setup", "--skip-docker"])

    assert "brokersecret" not in result.output
    assert "keepme" not in result.output
    storage = yaml.safe_load((isolated_env / "pyworkflow.config.yaml").read_text())["storage"]
    assert storage["host"] == "db.internal"
    assert int(storage["port"]) == 6543
    assert storage["user"] == "app"
    assert storage["database"] == "flows"
    assert storage["password"] == "keepme"


def test_flatten_drops_former_default_password():
    flat = setup_cmd._flatten_yaml_config(
        {"storage": {"type": "postgres", "host": "h", "password": "pyworkflow"}}
    )
    assert "postgres_password" not in flat
    assert flat["postgres_host"] == "h"


def test_flatten_joins_list_fields():
    flat = setup_cmd._flatten_yaml_config(
        {"storage": {"type": "cassandra", "contact_points": ["a", "b"]}}
    )
    assert flat["cassandra_contact_points"] == "a,b"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("redis://localhost:6379/0", "redis://:pw@localhost:6379/0"),
        ("redis://localhost", "redis://:pw@localhost/0"),
        (
            "redis://127.0.0.1:6379/2?ssl_cert_reqs=none",
            "redis://:pw@127.0.0.1:6379/2?ssl_cert_reqs=none",
        ),
        ("redis://:old@localhost:6379/0", "redis://:pw@localhost:6379/0"),
    ],
)
def test_with_local_redis_password_replaces_only_credentials(url, expected):
    assert setup_cmd._with_local_redis_password(url, "pw", 0) == expected


def test_with_local_redis_password_encodes_password():
    url = setup_cmd._with_local_redis_password("redis://localhost:6379/0", "a@b/c", 0)
    assert url == "redis://:a%40b%2Fc@localhost:6379/0"


@pytest.mark.parametrize(
    "url",
    [
        "redis://redis.example.com:6379/0",
        "redis://localhost:6380/0",
        "redis://localhost:0/0",
        "redis://localhost:notaport/0",
        "sentinel://localhost:26379",
    ],
)
def test_with_local_redis_password_leaves_other_brokers_alone(url):
    assert setup_cmd._with_local_redis_password(url, "pw", 0) == url


@pytest.mark.parametrize(
    "url, expected",
    [
        (
            "redis://:s3cret@a:6379/0;redis://:s3cret@b:6379/0",
            "redis://:***@a:6379/0;redis://:***@b:6379/0",
        ),
        ("redis://u:s3cret@host:bad/0", "redis://u:***@host:bad/0"),
        ("redis://u:s3cret@[bad/0", "***"),
        ("redis://host:6379/0", "redis://host:6379/0"),
    ],
)
def test_mask_url_password_lists_and_unparseable_urls(url, expected):
    assert mask_url_password(url) == expected


def test_redact_config_masks_nested_passwords_and_urls():
    from pyworkflow.cli.utils.config_generator import redact_config

    redacted = redact_config(
        {
            "storage": {"password": "p1", "dsn": "postgresql://u:p2@h/db"},
            "celery": {"broker": "redis://:p3@h:6379/0"},
            "list": ["redis://:p4@h:6379/0"],
        }
    )
    assert not re.search(r"p[1-4]\b", yaml.safe_dump(redacted))


def test_cli_ignores_broken_yaml_config(isolated_env, monkeypatch):
    (isolated_env / "pyworkflow.config.yaml").write_text("celery: [unclosed\n")
    _run_cli(["--help"])
    assert "PYWORKFLOW_CELERY_BROKER" not in os.environ

    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr("pyworkflow.discovery._load_yaml_config", broken)
    _run_cli(["--help"])
    assert "PYWORKFLOW_CELERY_BROKER" not in os.environ


def test_cli_does_not_export_nul_bytes(isolated_env):
    (isolated_env / "pyworkflow.config.yaml").write_text(
        'celery:\n  broker: "redis://:p\\0w@localhost:6379/0"\n'
    )
    _run_cli(["--help"])
    assert "PYWORKFLOW_CELERY_BROKER" not in os.environ


def test_quickstart_declined_env_change_leaves_project_untouched(
    fake_docker, isolated_env, monkeypatch
):
    env_path = isolated_env / ".env"
    env_path.write_text("OTHER=1\n")
    monkeypatch.setattr(quickstart_cmd, "confirm", lambda *_a, **_k: True)
    # Answer the interactive questions, but decline adding to the existing .env.
    monkeypatch.setattr(quickstart_cmd, "select", lambda _q, choices, **_k: choices[0]["value"])
    monkeypatch.setattr(quickstart_cmd, "ensure_env_secrets", _declining_ensure_env_secrets)

    result = CliRunner().invoke(main, ["quickstart"], catch_exceptions=False)

    assert result.exit_code != 0
    assert env_path.read_text() == "OTHER=1\n"
    assert not (isolated_env / "workflows").exists()
    assert not (isolated_env / "pyworkflow.config.yaml").exists()


def _declining_ensure_env_secrets(path, keys, provided=None, confirm=None):
    from pyworkflow.cli.utils.env_file import ensure_env_secrets

    return ensure_env_secrets(path, keys, provided=provided, confirm=lambda _q: False)


@pytest.mark.skipif(not _docker_compose_available(), reason="docker compose not available")
@pytest.mark.parametrize(
    "text",
    [
        "\ufeffPYWORKFLOW_REDIS_PASSWORD=abc\n",
        "PYWORKFLOW_REDIS_PASSWORD=abc # note\n",
        "PYWORKFLOW_REDIS_PASSWORD='abc'\n",
        "export PYWORKFLOW_REDIS_PASSWORD=abc\n",
    ],
)
def test_env_file_parsing_matches_docker_compose(tmp_path, text):
    """The password the config gets must be the one compose gives Redis."""
    from pyworkflow.cli.utils.env_file import read_env_file

    (tmp_path / ".env").write_text(text, encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  x:\n    image: redis:7-alpine\n"
        "    environment:\n      P: ${PYWORKFLOW_REDIS_PASSWORD:?missing}\n"
    )
    result = _compose_config(tmp_path, "docker-compose.yml")
    assert result.returncode == 0, result.stderr
    compose_value = json.loads(result.stdout)["services"]["x"]["environment"]["P"]
    assert read_env_file(tmp_path / ".env")["PYWORKFLOW_REDIS_PASSWORD"] == compose_value


def test_quickstart_next_steps_use_existing_cli_options(fake_docker, isolated_env):
    result = _run_cli(["quickstart", "--non-interactive"])
    assert "pyworkflow worker run" in result.output
    assert "worker start" not in result.output
    assert "--input" not in result.output
