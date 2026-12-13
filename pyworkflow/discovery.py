"""
Workflow discovery utilities.

This module provides functions to discover and register workflows by importing
Python modules containing @workflow decorated functions.
"""

import importlib
import os
import stat
import sys
from pathlib import Path
from typing import Any

from loguru import logger


class DiscoveryError(Exception):
    """Raised when workflow discovery fails."""

    pass


#: Files or directories that mark the root of a project.
PROJECT_MARKERS = ("pyproject.toml", "setup.py", ".git")


def _has_project_marker(path: Path) -> bool:
    return any((path / marker).exists() for marker in PROJECT_MARKERS)


def is_trusted_path(path: Path) -> bool:
    """
    Return True if ``path`` may be trusted to hold the user's project files.

    A path is trusted when it is owned by the current user or by root and no
    other user can write to it, so another local user cannot have planted it.
    Group write access is accepted only on the user's own path whose group is
    the user's primary group: many systems give each user a private group and
    a umask of 002. Always True where ownership is not available (Windows).
    """
    if not hasattr(os, "getuid"):
        return True
    try:
        st = path.stat()
    except OSError:
        return False
    uid = os.getuid()
    if st.st_uid not in (uid, 0):
        return False
    if st.st_mode & stat.S_IWOTH:
        return False
    if st.st_mode & stat.S_IWGRP:
        return st.st_uid == uid and st.st_gid == os.getgid()
    return True


def _home_dir() -> Path | None:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return None


def project_search_dirs(start: Path | None = None) -> list[Path]:
    """
    Return the directories to search for project configuration, nearest first.

    The search starts in ``start`` (default: the current directory) and goes up
    to the nearest project root, a directory that holds ``pyproject.toml``,
    ``setup.py`` or ``.git``. It never leaves the user's home directory when it
    starts inside it, and stops at a directory that another user owns or can
    write to (see :func:`is_trusted_path`). If no project root is found within
    those limits, only ``start`` is searched.

    Searching every ancestor up to ``/`` would pick up files that another user
    planted in a shared parent directory such as ``/tmp``.

    Returns:
        ``[start]``, or ``start`` followed by its ancestors up to and including
        the project root.
    """
    start = Path.cwd() if start is None else Path(start).resolve()
    dirs = [start]
    if _has_project_marker(start):
        return dirs

    home = _home_dir()
    inside_home = home is not None and start.is_relative_to(home)
    for parent in start.parents:
        if inside_home and home is not None and not parent.is_relative_to(home):
            break
        if not is_trusted_path(parent):
            break
        dirs.append(parent)
        if _has_project_marker(parent):
            return dirs
    return [start]


def _find_project_root() -> Path | None:
    """
    Find the project root by looking for common project markers.

    Searches the current directory and, within the limits described in
    :func:`project_search_dirs`, its ancestors for:
    - pyproject.toml
    - setup.py
    - .git

    Returns:
        Path to project root if found, None otherwise
    """
    for path in project_search_dirs():
        if _has_project_marker(path):
            return path
    return None


def _append_to_path(directory: str, description: str) -> None:
    """Add ``directory`` to the end of sys.path if it is not already there."""
    if directory not in sys.path:
        # Appended, not inserted at the front: a directory above the current
        # one must not shadow the standard library or installed packages.
        sys.path.append(directory)
        logger.debug(f"Added {description} to path: {directory}")


def _ensure_project_in_path() -> None:
    """Add the current directory and the project root to sys.path if not already present."""
    # The current directory goes first, as with `python -m`, so that the
    # project's own modules are found.
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
        logger.debug(f"Added current directory to path: {cwd}")

    # A project root above the current directory is only appended.
    project_root = _find_project_root()
    if project_root:
        _append_to_path(str(project_root), "project root")


def _import_module(module_path: str) -> bool:
    """
    Import a single module to trigger workflow registration.

    Args:
        module_path: Python module path (e.g., "myapp.workflows")

    Returns:
        True if import succeeded, False otherwise
    """
    try:
        importlib.import_module(module_path)
        logger.info(f"Discovered workflows from module: {module_path}")
        return True
    except ModuleNotFoundError as e:
        logger.error(f"Failed to import module '{module_path}': {e}")
        return False
    except Exception as e:
        logger.error(f"Error importing module '{module_path}': {e}")
        return False


def _load_yaml_config() -> dict[str, Any] | None:
    """
    Load pyworkflow.config.yaml from current directory.

    Returns:
        Configuration dictionary if found, None otherwise
    """
    config_path = Path.cwd() / "pyworkflow.config.yaml"
    if not config_path.exists():
        return None

    try:
        import yaml

        with open(config_path) as f:
            config = yaml.safe_load(f)
            logger.debug(f"Loaded config from: {config_path}")
            return config
    except ImportError:
        logger.warning("PyYAML not installed, skipping YAML config")
        return None
    except Exception as e:
        logger.error(f"Failed to load YAML config: {e}")
        return None


def discover_workflows(
    module_path: str | None = None,
    config: dict[str, Any] | None = None,
    config_path: str | Path | None = None,
) -> None:
    """
    Import Python modules to trigger workflow registration.

    Workflows are registered when their module is imported, as the @workflow
    decorator registers them in the global registry. This function handles
    importing the appropriate module based on configuration priority.

    Priority:
    1. Explicit module_path argument
    2. PYWORKFLOW_DISCOVER environment variable
    3. Config dict (from YAML) with 'module' or 'modules' key
    4. pyworkflow.config.yaml in current directory

    Args:
        module_path: Explicit module path to import
        config: Configuration dict containing 'module' or 'modules' key
        config_path: Path to the config file. If provided, the directory
            containing the config file will be added to sys.path for imports.

    Raises:
        DiscoveryError: If specified modules cannot be imported

    Examples:
        # Explicit module
        discover_workflows("myapp.workflows")

        # From config dict with path context
        discover_workflows(config={"module": "myapp.workflows"}, config_path="/app/pyworkflow.config.yaml")

        # From environment variable
        os.environ["PYWORKFLOW_DISCOVER"] = "myapp.workflows"
        discover_workflows()

        # From pyworkflow.config.yaml in cwd
        discover_workflows()
    """
    # Ensure project root is in Python path for module imports
    _ensure_project_in_path()

    # If config_path provided, add its directory to sys.path
    # This allows importing modules relative to the config file location
    if config_path:
        _append_to_path(str(Path(config_path).parent.resolve()), "config directory")

    # Priority 1: Explicit module path
    if module_path:
        logger.debug(f"Discovering from explicit module: {module_path}")
        if not _import_module(module_path):
            raise DiscoveryError(
                f"Cannot import module '{module_path}'. "
                f"Make sure the module exists and is in your Python path."
            )
        return

    # Priority 2: Environment variable
    env_modules = os.getenv("PYWORKFLOW_DISCOVER", "")
    if env_modules:
        logger.debug(f"Discovering from PYWORKFLOW_DISCOVER: {env_modules}")
        env_module_list = [m.strip() for m in env_modules.split(",") if m.strip()]
        failed = []
        for module in env_module_list:
            if not _import_module(module):
                failed.append(module)

        if failed:
            raise DiscoveryError(
                f"Cannot import modules from PYWORKFLOW_DISCOVER: {', '.join(failed)}. "
                f"Make sure the modules exist and are in your Python path."
            )
        return

    # Priority 3: Config dict (passed from configure_from_yaml)
    if config:
        modules: list[str] = []

        if "module" in config:
            modules.append(config["module"])
        if "modules" in config:
            modules.extend(config["modules"])

        if modules:
            logger.debug(f"Discovering from config: {modules}")
            failed = []
            for module in modules:
                if not _import_module(module):
                    failed.append(module)

            if failed:
                project_root = _find_project_root()
                raise DiscoveryError(
                    f"Cannot import modules from config: {', '.join(failed)}. "
                    f"Make sure the modules exist and are in your Python path.\n"
                    f"  Current directory: {Path.cwd()}\n"
                    f"  Project root: {project_root or 'not found'}"
                )
            return

    # Priority 4: pyworkflow.config.yaml in cwd
    yaml_config = _load_yaml_config()
    if yaml_config:
        # Support both 'module' (single) and 'modules' (list)
        modules = []

        if "module" in yaml_config:
            modules.append(yaml_config["module"])
        if "modules" in yaml_config:
            modules.extend(yaml_config["modules"])

        if modules:
            logger.debug(f"Discovering from pyworkflow.config.yaml: {modules}")
            failed = []
            for module in modules:
                if not _import_module(module):
                    failed.append(module)

            if failed:
                project_root = _find_project_root()
                raise DiscoveryError(
                    f"Cannot import modules from pyworkflow.config.yaml: {', '.join(failed)}. "
                    f"Make sure the modules exist and are in your Python path.\n"
                    f"  Current directory: {Path.cwd()}\n"
                    f"  Project root: {project_root or 'not found'}"
                )
            return

    # No discovery source found
    logger.debug("No workflow module specified for discovery")
