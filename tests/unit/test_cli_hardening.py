"""
CLI hardening: terminal output of stored data (#837), config search and sys.path
(#835), `pyworkflow setup` input checks (#836) and file writes (#845).
"""

import asyncio
import json
import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner

from pyworkflow import RunStatus, WorkflowRun
from pyworkflow.cli import main
from pyworkflow.cli.commands import quickstart as quickstart_cmd
from pyworkflow.cli.commands import setup as setup_cmd
from pyworkflow.cli.commands.workflows import SpinnerDisplay
from pyworkflow.cli.output import formatters
from pyworkflow.cli.output.sanitize import sanitize, sanitize_line
from pyworkflow.cli.utils import docker_manager
from pyworkflow.cli.utils.config import find_config_file, load_config
from pyworkflow.cli.utils.config_generator import (
    find_yaml_config,
    write_file_nofollow,
    write_private_file,
    write_yaml_config,
)
from pyworkflow.discovery import (
    _find_project_root,
    discover_workflows,
    is_trusted_path,
    project_search_dirs,
)
from pyworkflow.engine.events import Event, EventType
from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.schemas import Hook, HookStatus

ESC = "\x1b"
#: Text that a hostile workflow could store: screen clear, window title,
#: clipboard write, 8-bit CSI, backspace and a bidi override.
HOSTILE = (
    f"bad{ESC}[2J{ESC}[H{ESC}]0;title\x07{ESC}]52;c;Zm9v{ESC}\\\x9b31m\x08\u202einput\nsecond line"
)


def _assert_terminal_safe(text: str) -> None:
    assert ESC not in text
    _assert_no_hostile_sequences(text)


def _assert_no_hostile_sequences(text: str) -> None:
    """No hostile control sequence survives; the CLI's own colors may remain."""
    for sequence in (f"{ESC}[2J", f"{ESC}[H", f"{ESC}]", "\x07", "\x08", "\x9b", "\u202e"):
        assert sequence not in text, repr(sequence)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """An empty working directory, with the CLI's exported env vars undone."""
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    for var in ("PYWORKFLOW_CELERY_BROKER", "PYWORKFLOW_CELERY_RESULT_BACKEND"):
        monkeypatch.setenv(var, "unset")
        monkeypatch.delenv(var)
    monkeypatch.delenv("PYWORKFLOW_DISCOVER", raising=False)
    monkeypatch.delenv("PYWORKFLOW_MODULE", raising=False)
    return workdir


@pytest.fixture
def isolated_sys_path(monkeypatch):
    """Let discovery change sys.path and sys.modules for one test only."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    modules_before = set(sys.modules)
    yield
    for name in set(sys.modules) - modules_before:
        if name.startswith(("hardening_", "planted_")):
            del sys.modules[name]


# ---------------------------------------------------------------------------
# #837: stored data is sanitized before it reaches the terminal
# ---------------------------------------------------------------------------


def test_sanitize_removes_escape_sequences_and_escapes_controls():
    out = sanitize(HOSTILE)
    _assert_terminal_safe(out)
    assert "title" not in out  # OSC body is dropped with the sequence
    assert "\\x08" in out and "\\u202e" in out  # other controls stay visible
    assert out.endswith("input\nsecond line")  # newlines kept in multi-line mode


def test_sanitize_line_keeps_value_on_one_line():
    assert sanitize_line("a\r\nb\tc") == "a\\r\\nb\\tc"
    assert sanitize("a\r\nb\tc") == "a\nb\tc"


def test_sanitize_leaves_plain_text_alone():
    text = "Order 42 failed: ünïcode ✓ — {'a': [1, 2]}"
    assert sanitize(text) == text
    assert sanitize_line(text) == text
    assert sanitize(None) == "None"


def test_formatters_sanitize_values(capsys):
    row = {"Name": HOSTILE, "Status": HOSTILE, "Error": HOSTILE}
    formatters.format_table([row], ["Name", "Status", "Error"], title=HOSTILE)
    formatters.format_key_value({HOSTILE: HOSTILE, "Status": HOSTILE, "d": {"k": HOSTILE}})
    formatters.print_list([{"name": HOSTILE, "status": HOSTILE}], detail_fields=["status"])
    formatters.format_plain([HOSTILE])
    formatters.format_json({"error": HOSTILE})
    formatters.format_panel(HOSTILE, title=HOSTILE)
    formatters.format_tree({HOSTILE: [HOSTILE, {"x": HOSTILE}]}, title=HOSTILE)
    formatters.print_breadcrumb([HOSTILE, "b"], 0)
    for printer in (
        formatters.print_info,
        formatters.print_success,
        formatters.print_warning,
        formatters.print_error,
    ):
        printer(f"message {HOSTILE}")
    captured = capsys.readouterr()
    # The CLI's own colors are still there; only the hostile sequences are gone.
    for stream in (captured.out, captured.err):
        _assert_no_hostile_sequences(stream)
    assert "bad" in captured.out and "bad" in captured.err


def _store_run(base: Path, **fields) -> WorkflowRun:
    storage = FileStorageBackend(base_path=str(base))
    run = WorkflowRun(
        run_id="run_hostile",
        workflow_name="wf",
        status=RunStatus.FAILED,
        **fields,
    )
    asyncio.run(storage.create_run(run))
    return run


@pytest.mark.parametrize("output", ["table", "plain", "json"])
def test_runs_status_does_not_emit_stored_escape_sequences(project, output):
    data = project / "data"
    _store_run(data, error=HOSTILE, result=json.dumps(HOSTILE))

    result = CliRunner().invoke(
        main,
        ["--storage", "file", "--storage-path", str(data), "--output", output]
        + ["runs", "status", "run_hostile"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "bad" in result.output
    _assert_no_hostile_sequences(result.output)


def test_hooks_for_run_does_not_emit_stored_escape_sequences(project):
    data = project / "data"
    storage = FileStorageBackend(base_path=str(data))
    hook = Hook(
        hook_id="hook_1",
        run_id="run_hostile",
        token="sha256:" + "0" * 64,
        status=HookStatus.RECEIVED,
        received_at=datetime.now(UTC),
        payload=HOSTILE,
        name=HOSTILE,
    )
    asyncio.run(storage.create_hook(hook))

    result = CliRunner().invoke(
        main,
        ["--storage", "file", "--storage-path", str(data), "hooks", "run", "run_hostile"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "bad" in result.output
    _assert_no_hostile_sequences(result.output)


def test_workflow_watch_lines_are_sanitized():
    event = Event(
        run_id="r",
        type=EventType.STEP_FAILED,
        data={"step_name": HOSTILE, "error": HOSTILE, "result": HOSTILE, HOSTILE: HOSTILE},
    )
    spinner = SpinnerDisplay(message=HOSTILE)
    lines = spinner._format_event_detail(event) + spinner._format_event_compact(event)
    for line in [spinner.message, *lines]:
        _assert_no_hostile_sequences(line)
        assert "\n" not in line  # the watch display counts lines to redraw them
    assert any("second line" in line for line in lines)


# ---------------------------------------------------------------------------
# #835: config search and sys.path stay inside the project
# ---------------------------------------------------------------------------


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_search_stops_at_project_root(tmp_path):
    outer = tmp_path / "outer"
    _write(outer / "pyworkflow.toml", 'module = "planted"\n')
    _write(outer / "setup.py")
    proj = outer / "proj"
    (proj / ".git").mkdir(parents=True)
    sub = proj / "src" / "pkg"
    sub.mkdir(parents=True)

    assert project_search_dirs(sub) == [sub, sub.parent, proj]
    assert project_search_dirs(proj) == [proj]


def test_search_without_project_root_only_uses_start_dir(tmp_path):
    _write(tmp_path / "pyworkflow.toml", 'module = "planted"\n')
    start = tmp_path / "a" / "b"
    start.mkdir(parents=True)
    # tmp_path has no project marker, so it is not a project root
    assert project_search_dirs(start) == [start]


def test_search_never_leaves_home(tmp_path, monkeypatch):
    _write(tmp_path / "pyproject.toml", "[tool.pyworkflow]\nmodule = 'planted'\n")
    home = tmp_path / "home"
    start = home / "code"
    start.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))

    assert project_search_dirs(start) == [start]
    assert project_search_dirs(home) == [home]


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_search_stops_at_directory_writable_by_others(tmp_path):
    shared = tmp_path / "shared"
    (shared / ".git").mkdir(parents=True)
    start = shared / "proj" / "sub"
    start.mkdir(parents=True)
    shared.chmod(0o777)
    try:
        assert not is_trusted_path(shared)
        assert project_search_dirs(start) == [start]
    finally:
        shared.chmod(0o755)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_group_writable_directory_is_trusted_only_for_own_private_group(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    (shared / ".git").mkdir(parents=True)
    start = shared / "proj"
    start.mkdir()
    shared.chmod(0o775)
    # The user's own directory with their primary group (umask 002 setups)
    assert is_trusted_path(shared)
    assert project_search_dirs(start) == [start, shared]
    # A group-writable directory of another group: other members could write
    monkeypatch.setattr(os, "getgid", lambda: os.stat(shared).st_gid + 1)
    assert not is_trusted_path(shared)
    assert project_search_dirs(start) == [start]


def test_ancestor_config_from_outside_project_is_ignored(project, tmp_path):
    """The audit's reproduction: a config planted above the user's own project."""
    # `project` is tmp_path/work; make it a project and plant files above it.
    (project / ".git").mkdir()
    _write(tmp_path / "pyworkflow.toml", 'module = "planted_mod"\n')
    _write(tmp_path / "setup.py")
    _write(tmp_path / "pyworkflow.config.yaml", "module: planted_mod\n")
    marker = tmp_path / "planted_imported"
    _write(tmp_path / "planted_mod.py", f"open({str(marker)!r}, 'w').close()\n")

    assert find_config_file() is None
    assert load_config() == {}
    assert find_yaml_config() is None
    assert _find_project_root() == project

    result = CliRunner().invoke(main, ["workflows", "list"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert not marker.exists()


def test_config_in_cwd_is_found(project):
    _write(project / "pyworkflow.toml", 'module = "hardening_cwd_mod"\n')
    assert find_config_file() == project / "pyworkflow.toml"
    assert load_config()["module"] == "hardening_cwd_mod"


def test_config_at_project_root_is_found_from_subdirectory(project, monkeypatch):
    _write(project / "pyproject.toml", "[tool.pyworkflow]\nmodule = 'hardening_root_mod'\n")
    _write(project / "pyworkflow.config.yaml", "module: hardening_root_mod\n")
    sub = project / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)

    assert find_config_file() == project / "pyproject.toml"
    assert load_config()["module"] == "hardening_root_mod"
    assert find_yaml_config() == project / "pyworkflow.config.yaml"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_ancestor_config_writable_by_others_is_ignored(project, monkeypatch):
    _write(project / "pyproject.toml")
    config = _write(project / "pyworkflow.toml", 'module = "x"\n')
    yaml_config = _write(project / "pyworkflow.config.yaml", "module: x\n")
    sub = project / "sub"
    sub.mkdir()
    config.chmod(0o666)
    yaml_config.chmod(0o666)

    monkeypatch.chdir(sub)
    assert find_config_file() is None
    assert find_yaml_config() is None
    # In the current directory the user chose to run in, the files are used.
    monkeypatch.chdir(project)
    assert find_config_file() == config
    assert find_yaml_config() == yaml_config


def test_discovery_from_project_root(project, isolated_sys_path):
    """Worker images run from the project root with PYWORKFLOW_MODULE set."""
    _write(project / "pyproject.toml")
    _write(project / "hardening_app" / "__init__.py", "LOADED = True\n")

    discover_workflows(module_path="hardening_app")

    assert sys.modules["hardening_app"].LOADED
    assert sys.path[0] == str(project)


def test_discovery_from_subdirectory_appends_project_root(project, monkeypatch, isolated_sys_path):
    _write(project / "pyproject.toml")
    _write(project / "hardening_rootmod.py", "LOADED = True\n")
    sub = project / "scripts"
    sub.mkdir()
    monkeypatch.chdir(sub)

    discover_workflows(module_path="hardening_rootmod")

    assert sys.modules["hardening_rootmod"].LOADED
    assert sys.path[0] == str(sub)
    # The project root is appended, so it cannot shadow the standard library.
    assert sys.path[-1] == str(project)


def test_discovery_from_yaml_in_cwd(project, isolated_sys_path):
    _write(project / "pyworkflow.config.yaml", "module: hardening_yaml_mod\n")
    _write(project / "hardening_yaml_mod.py", "LOADED = True\n")

    discover_workflows()

    assert sys.modules["hardening_yaml_mod"].LOADED


def test_config_path_dir_is_appended(project, tmp_path, isolated_sys_path):
    other = tmp_path / "elsewhere"
    _write(other / "hardening_cfgdir_mod.py", "LOADED = True\n")
    discover_workflows(
        config={"module": "hardening_cfgdir_mod"},
        config_path=other / "pyworkflow.config.yaml",
    )
    assert sys.modules["hardening_cfgdir_mod"].LOADED
    assert sys.path[-1] == str(other)


# ---------------------------------------------------------------------------
# #836: setup checks the config it is given
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"storage": {"type": "evil"}},
        {"storage": {"type": "file\n    privileged: true"}},
        {"runtime": "other", "storage": {"type": "file"}},
        {"storage": "file"},
    ],
)
def test_setup_rejects_unknown_config_values(config):
    with pytest.raises(ValueError):
        setup_cmd._flatten_yaml_config(config)


def test_setup_accepts_known_config_values():
    flat = setup_cmd._flatten_yaml_config(
        {"runtime": "local", "storage": {"type": "sqlite", "base_path": "./d/x.db"}}
    )
    assert flat["storage_type"] == "sqlite" and flat["runtime"] == "local"


@pytest.mark.parametrize("storage_type", ["postgres", "redis", "evil"])
def test_compose_generator_allow_lists_storage_type(storage_type):
    with pytest.raises(ValueError, match="Unsupported storage type"):
        docker_manager.generate_docker_compose_content(storage_type)


@pytest.mark.parametrize(
    "path",
    ["/", "/etc", "~", "~/data", "../data", "data/../../x", "C:\\data", "./a\nb"],
)
def test_storage_mount_must_stay_inside_project(path, tmp_path):
    with pytest.raises(ValueError):
        docker_manager.storage_mount_source("file", path, project_dir=tmp_path)


def test_storage_mount_refuses_symlink_out_of_project(tmp_path):
    (tmp_path / "data").symlink_to("/")
    with pytest.raises(ValueError, match="symbolic link"):
        docker_manager.storage_mount_source("file", "./data", project_dir=tmp_path)


@pytest.mark.parametrize(
    ("storage_type", "path", "expected"),
    [
        ("file", None, "./pyworkflow_data"),
        ("file", "pyworkflow_data", "./pyworkflow_data"),
        ("file", "./a/b", "./a/b"),
        ("sqlite", "./pyworkflow_data/pyworkflow.db", "./pyworkflow_data"),
        ("sqlite", "pyworkflow.db", "."),
    ],
)
def test_storage_mount_accepts_project_paths(storage_type, path, expected, tmp_path):
    assert docker_manager.storage_mount_source(storage_type, path, project_dir=tmp_path) == expected


def test_setup_refuses_absolute_storage_path_before_writing(project, monkeypatch):
    monkeypatch.setattr(setup_cmd, "check_docker_available", lambda: (True, None))
    result = CliRunner().invoke(
        main,
        ["setup", "--non-interactive", "--storage", "file", "--storage-path", "/"],
    )
    assert result.exit_code != 0
    assert "inside the project" in result.output
    assert list(project.iterdir()) == []


def _capture_setup_choices(monkeypatch) -> list[list[dict[str, str]]]:
    seen: list[list[dict[str, str]]] = []

    def fake_select(message, choices, default=None):
        seen.append(choices)
        raise click.Abort()

    monkeypatch.setattr(setup_cmd, "select", fake_select)
    monkeypatch.setattr(setup_cmd, "check_docker_available", lambda: (True, None))
    return seen


def test_setup_does_not_default_to_parent_directory_config(project, monkeypatch):
    _write(project / "pyproject.toml")
    _write(project / "pyworkflow.config.yaml", "runtime: celery\n")
    sub = project / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    seen = _capture_setup_choices(monkeypatch)

    CliRunner().invoke(main, ["setup"])

    assert seen and seen[0][0]["value"] == "new"


def test_setup_offers_cwd_config_first(project, monkeypatch):
    _write(project / "pyworkflow.config.yaml", "runtime: celery\n")
    seen = _capture_setup_choices(monkeypatch)

    CliRunner().invoke(main, ["setup"])

    assert seen and seen[0][0]["value"] == "use"


# ---------------------------------------------------------------------------
# #845: files are written privately, never through symlinks, never clobbered
# ---------------------------------------------------------------------------


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_write_private_file_creates_and_tightens_0600(tmp_path):
    new = tmp_path / "new.yaml"
    write_private_file(new, "a")
    assert _mode(new) == 0o600

    existing = tmp_path / "old.yaml"
    existing.write_text("old")
    existing.chmod(0o644)
    write_private_file(existing, "b")
    assert existing.read_text() == "b" and _mode(existing) == 0o600


@pytest.mark.parametrize("writer", [write_private_file, write_file_nofollow])
def test_writers_refuse_symlinks(writer, tmp_path):
    target = tmp_path / "target"
    target.write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        writer(link, "new")
    assert target.read_text() == "keep"


def test_write_yaml_config_refuses_symlink_without_copying_target(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("private")
    config = tmp_path / "pyworkflow.config.yaml"
    config.symlink_to(secret)
    with pytest.raises(ValueError, match="symbolic link"):
        write_yaml_config("runtime: local\n", config)
    assert secret.read_text() == "private"
    assert not (tmp_path / "pyworkflow.config.yaml.backup").exists()


def test_write_docker_compose_backs_up_previous_file(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    assert docker_manager.write_docker_compose("one\n", compose) is None
    assert _mode(compose) == 0o600

    assert docker_manager.write_docker_compose("one\n", compose) is None  # unchanged

    backup = docker_manager.write_docker_compose("two\n", compose)
    assert backup == tmp_path / "docker-compose.yml.backup"
    assert backup.read_text() == "one\n" and _mode(backup) == 0o600
    assert compose.read_text() == "two\n"


def test_write_docker_compose_refuses_symlink(tmp_path):
    target = tmp_path / "elsewhere.yml"
    target.write_text("keep")
    compose = tmp_path / "docker-compose.yml"
    compose.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        docker_manager.write_docker_compose("new", compose)
    assert target.read_text() == "keep"


@pytest.fixture
def fake_docker(monkeypatch):
    for module in (setup_cmd, quickstart_cmd):
        monkeypatch.setattr(module, "check_docker_available", lambda: (True, None))
        monkeypatch.setattr(module, "run_docker_command", lambda *_a, **_k: (True, ""))
        monkeypatch.setattr(module, "check_service_health", lambda _checks: {})


def test_quickstart_non_interactive_does_not_overwrite_workflows(project, fake_docker):
    orders = _write(project / "workflows" / "orders.py", "# my code\n")

    result = CliRunner().invoke(main, ["quickstart", "--non-interactive", "--skip-docker"])

    assert result.exit_code != 0
    assert "--force" in result.output
    assert orders.read_text() == "# my code\n"
    assert not (project / "pyworkflow.config.yaml").exists()


def test_quickstart_non_interactive_does_not_overwrite_config(project, fake_docker):
    config = _write(project / "pyworkflow.config.yaml", "runtime: local\n")
    result = CliRunner().invoke(main, ["quickstart", "--non-interactive", "--skip-docker"])
    assert result.exit_code != 0
    assert config.read_text() == "runtime: local\n"


def test_quickstart_non_interactive_does_not_overwrite_compose(project, fake_docker):
    compose = _write(project / "docker-compose.yml", "services: {}\n")
    result = CliRunner().invoke(main, ["quickstart", "--non-interactive"])
    assert result.exit_code != 0
    assert compose.read_text() == "services: {}\n"
    assert not (project / ".env").exists()


def test_quickstart_force_replaces_with_backups(project, fake_docker):
    orders = _write(project / "workflows" / "orders.py", "# my code\n")
    compose = _write(project / "docker-compose.yml", "services: {}\n")

    result = CliRunner().invoke(main, ["quickstart", "--non-interactive", "--force"])

    assert result.exit_code == 0, result.output
    assert "process_order" in orders.read_text()
    assert (project / "docker-compose.yml.backup").read_text() == "services: {}\n"
    assert "redis" in yaml.safe_load(compose.read_text())["services"]


def test_quickstart_refuses_symlinked_template_file(project, fake_docker, tmp_path):
    target = _write(tmp_path / "outside.py", "# keep\n")
    (project / "workflows").mkdir()
    (project / "workflows" / "orders.py").symlink_to(target)

    result = CliRunner().invoke(
        main, ["quickstart", "--non-interactive", "--skip-docker", "--force"]
    )

    assert result.exit_code != 0
    assert target.read_text() == "# keep\n"


def test_setup_non_interactive_backs_up_existing_compose(project, fake_docker):
    compose = _write(project / "docker-compose.yml", "services: {}\n")

    result = CliRunner().invoke(
        main, ["setup", "--non-interactive", "--storage", "sqlite"], catch_exceptions=False
    )

    assert result.exit_code == 0, result.output
    assert (project / "docker-compose.yml.backup").read_text() == "services: {}\n"
    assert "redis" in yaml.safe_load(compose.read_text())["services"]


def test_setup_interactive_decline_keeps_compose(project, fake_docker, monkeypatch):
    compose = _write(project / "docker-compose.yml", "services: {}\n")
    config_data = {"storage_type": "sqlite", "storage_path": "./pyworkflow_data/x.db"}
    monkeypatch.setattr(setup_cmd, "confirm", lambda *_a, **_k: False)

    with pytest.raises(click.Abort):
        setup_cmd._confirm_compose_replacement(config_data, non_interactive=False)
    assert compose.read_text() == "services: {}\n"

    # Already up to date: no question at all.
    compose.write_text(setup_cmd._generate_compose_content(config_data))
    setup_cmd._confirm_compose_replacement(config_data, non_interactive=False)
