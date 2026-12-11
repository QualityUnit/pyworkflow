"""PyWorkflow CLI - Manage and run durable workflows."""

import os
from typing import Optional

import click
from loguru import logger

from pyworkflow import __version__
from pyworkflow.cli.utils.config import load_config
from pyworkflow.cli.utils.discovery import discover_workflows
from pyworkflow.cli.utils.storage import create_storage


@click.group()
@click.version_option(version=__version__, prog_name="pyworkflow")
@click.option(
    "--module",
    envvar="PYWORKFLOW_MODULE",
    help="Python module to import for workflow discovery",
)
@click.option(
    "--runtime",
    type=click.Choice(["local", "celery"], case_sensitive=False),
    envvar="PYWORKFLOW_RUNTIME",
    default="celery",
    help="Execution runtime: local (in-process) or celery (distributed workers). Default: celery",
)
@click.option(
    "--storage",
    type=click.Choice(
        ["file", "memory", "sqlite", "postgres", "mysql", "dynamodb", "cassandra"],
        case_sensitive=False,
    ),
    envvar="PYWORKFLOW_STORAGE_BACKEND",
    help="Storage backend type (default: file)",
)
@click.option(
    "--storage-path",
    envvar="PYWORKFLOW_STORAGE_PATH",
    help="Storage path for file backend (default: ./workflow_data)",
)
@click.option(
    "--output",
    type=click.Choice(["table", "json", "plain"], case_sensitive=False),
    default="table",
    help="Output format (default: table)",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Enable verbose logging",
)
@click.pass_context
def main(
    ctx: click.Context,
    module: str | None,
    runtime: str,
    storage: str | None,
    storage_path: str | None,
    output: str,
    verbose: bool,
) -> None:
    """
    PyWorkflow CLI - Manage and run durable workflows.

    PyWorkflow enables fault-tolerant, long-running workflows with automatic
    retry, sleep/delay capabilities, and webhook integration.

    Examples:

        # List all registered workflows
        pyworkflow --module myapp.workflows workflows list

        # Run a workflow
        pyworkflow --module myapp.workflows workflows run my_workflow

        # Check workflow run status
        pyworkflow runs status run_abc123

        # View workflow execution logs
        pyworkflow runs logs run_abc123

    Configuration:

        You can configure PyWorkflow via:
        - CLI flags (highest priority)
        - Environment variables (PYWORKFLOW_MODULE, PYWORKFLOW_STORAGE_BACKEND, etc.)
        - Config file (pyworkflow.toml or pyproject.toml)

    For more information, visit: https://github.com/yourusername/pyworkflow
    """
    # Configure logging
    if verbose:
        logger.enable("pyworkflow")
        logger.info("Verbose logging enabled")
    else:
        logger.disable("pyworkflow")

    # Load configuration from file
    config = load_config()
    _export_yaml_celery_urls()

    # Store configuration in context for subcommands
    ctx.ensure_object(dict)
    ctx.obj["module"] = module
    ctx.obj["runtime"] = runtime
    ctx.obj["storage_type"] = storage
    ctx.obj["storage_path"] = storage_path
    ctx.obj["output"] = output
    ctx.obj["config"] = config
    ctx.obj["verbose"] = verbose


def _export_yaml_celery_urls() -> None:
    """
    Make CLI-dispatched tasks use the broker from ``pyworkflow.config.yaml``.

    ``pyworkflow worker run`` reads ``celery.broker`` from that file, but runs
    started by the CLI are sent through the global Celery app, which only reads
    ``PYWORKFLOW_CELERY_BROKER``. Export the file's values (environment
    variables still take precedence) so that both sides use the same broker,
    including the password that ``pyworkflow setup`` adds for its Redis.
    """
    from pyworkflow.discovery import _load_yaml_config

    try:
        yaml_config = _load_yaml_config()
    except Exception as e:
        # A broken config file must not break the CLI itself (e.g. --help);
        # commands that need the config report the problem when they load it.
        from loguru import logger

        logger.debug(f"Not exporting Celery URLs from the YAML config: {e}")
        return
    celery_config = yaml_config.get("celery") if isinstance(yaml_config, dict) else None
    if not isinstance(celery_config, dict):
        return
    for key, env_var in (
        ("broker", "PYWORKFLOW_CELERY_BROKER"),
        ("result_backend", "PYWORKFLOW_CELERY_RESULT_BACKEND"),
    ):
        value = celery_config.get(key)
        if isinstance(value, str) and value and "\0" not in value and not os.environ.get(env_var):
            os.environ[env_var] = value


# Import and register commands
from pyworkflow.cli.commands.hooks import hooks
from pyworkflow.cli.commands.quickstart import quickstart
from pyworkflow.cli.commands.runs import runs
from pyworkflow.cli.commands.scheduler import scheduler
from pyworkflow.cli.commands.schedules import schedules
from pyworkflow.cli.commands.setup import setup
from pyworkflow.cli.commands.worker import worker
from pyworkflow.cli.commands.workflows import workflows

main.add_command(workflows)
main.add_command(runs)
main.add_command(schedules)
main.add_command(scheduler)
main.add_command(worker)
main.add_command(setup)
main.add_command(quickstart)
main.add_command(hooks)


# Export main for entry point
__all__ = ["main"]
