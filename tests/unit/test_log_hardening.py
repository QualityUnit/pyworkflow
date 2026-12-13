"""Logging must neither re-format caller data nor leak secrets.

Loguru runs ``message.format(*args, **kwargs)`` whenever a log call has
arguments. A message built from caller data (an f-string) that is also given
keyword arguments is therefore formatted a second time: braces in the data
raise from the log call itself, and format specs can allocate huge strings.
Context goes through ``logger.bind(...)`` instead.

Sinks are added with ``diagnose=False`` so tracebacks never print the values
of local variables (connection parameters, tokens, tenant data).
"""

import ast
import logging
import sys
from pathlib import Path

import pytest
from loguru import logger
from pydantic import BaseModel

import pyworkflow
from pyworkflow import configure, reset_config, start, workflow
from pyworkflow.context.local import LocalContext
from pyworkflow.observability import logging as pw_logging
from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.streams import stream_step
from pyworkflow.streams.checkpoint import reset_checkpoint_backend
from pyworkflow.streams.dispatcher import dispatch_signal
from pyworkflow.streams.registry import clear_stream_registry
from pyworkflow.streams.signal import Signal

# Data that would break (or blow up) a second str.format() pass.
HOSTILE_VALUES = ["order-{x}", "id-{:>99999999}", "{0}{1}", "}{"]

PACKAGE_ROOT = Path(pyworkflow.__file__).parent
LOG_METHODS = {"trace", "debug", "info", "success", "warning", "error", "critical", "exception"}


@pytest.fixture
def captured():
    """Capture formatted log messages from the pyworkflow package."""
    messages: list[str] = []
    logger.enable("pyworkflow")
    handler_id = logger.add(
        lambda message: messages.append(message.record["message"]), level="DEBUG"
    )
    yield messages
    logger.remove(handler_id)


@pytest.fixture(autouse=True)
def clean_state():
    reset_config()
    clear_stream_registry()
    reset_checkpoint_backend()
    yield
    reset_config()
    clear_stream_registry()
    reset_checkpoint_backend()


# ---------------------------------------------------------------------------
# Static guard: no log call formats a message built from data
# ---------------------------------------------------------------------------


def _is_logger(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return "log" in node.id.lower()
    if isinstance(node, ast.Attribute):
        return "log" in node.attr.lower() or _is_logger(node.value)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"opt", "bind", "patch"}
    ):
        return _is_logger(node.func.value)
    return False


def _unsafe_log_calls(source: str) -> list[int]:
    """Line numbers of log calls whose message is not a literal but that pass
    format arguments, so loguru would str.format() data into the message."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and _is_logger(node.func.value)
        ):
            continue
        method = node.func.attr
        if method == "log":
            message_index = 1
        elif method in LOG_METHODS:
            message_index = 0
        else:
            continue
        if len(node.args) <= message_index:
            continue
        message = node.args[message_index]
        has_format_args = len(node.args) > message_index + 1 or bool(node.keywords)
        is_literal = isinstance(message, ast.Constant) and isinstance(message.value, str)
        if has_format_args and not is_literal:
            lines.append(node.lineno)
    return lines


def test_guard_detects_unsafe_pattern():
    assert _unsafe_log_calls('logger.info(f"x {y}", run_id=r)') == [1]
    assert _unsafe_log_calls("logger.opt(exception=True).error(msg, k=1)") == [1]
    assert _unsafe_log_calls('log.warning("a" + b, x)') == [1]
    assert _unsafe_log_calls('logger.log("INFO", f"x {y}", k=1)') == [1]
    assert _unsafe_log_calls('logger.bind(run_id=r).info(f"x {y}")') == []
    assert _unsafe_log_calls('logger.info("x {}", y, run_id=r)') == []


def test_no_log_call_formats_data_into_its_message():
    offenders = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        for line in _unsafe_log_calls(path.read_text()):
            offenders.append(f"{path.relative_to(PACKAGE_ROOT.parent)}:{line}")
    assert not offenders, (
        "Log calls with a non-literal message must not pass format args/kwargs; "
        "use logger.bind(...) for context or a literal '{}' message:\n" + "\n".join(offenders)
    )


# ---------------------------------------------------------------------------
# Runtime paths with hostile data
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("key", HOSTILE_VALUES)
async def test_duplicate_idempotency_key_with_braces_is_logged_verbatim(tmp_path, captured, key):
    @workflow(name="log_hardening_idempotent")
    async def my_workflow():
        return 1

    storage = FileStorageBackend(base_path=str(tmp_path))
    configure(storage=storage, default_durable=True)

    first = await start(my_workflow, durable=True, storage=storage, idempotency_key=key)
    second = await start(my_workflow, durable=True, storage=storage, idempotency_key=key)

    assert first == second
    assert any(key in message for message in captured)


@pytest.mark.parametrize("value", HOSTILE_VALUES)
def test_context_log_does_not_format_message(captured, value):
    ctx = LocalContext(run_id="run_x", workflow_name="wf", storage=None, durable=False)

    ctx.log(f"Processing {value}", level="warning", extra_field="ok")
    ctx.log(f"Processing {value}", level="not-a-level")

    assert captured.count(f"Processing {value}") == 2


class _Payload(BaseModel):
    amount: int


async def _register_schema_step(storage, on_signal):
    @stream_step(stream="hardening", signals={"order": _Payload}, on_signal=on_signal)
    async def listener():
        pass

    await storage.register_stream_subscription("hardening", "stream_step_listener_1", ["order"])
    await storage.update_subscription_status("hardening", "stream_step_listener_1", "waiting")


async def _publish(storage, payload) -> Signal:
    signal = Signal(stream_id="hardening", signal_type="order", payload=payload)
    await storage.publish_signal(
        signal_id=signal.signal_id,
        stream_id=signal.stream_id,
        signal_type=signal.signal_type,
        payload=payload,
    )
    return signal


@pytest.mark.asyncio
@pytest.mark.parametrize("value", HOSTILE_VALUES)
async def test_invalid_signal_payload_is_acknowledged_and_not_echoed(captured, value):
    storage = InMemoryStorageBackend()
    received = []

    async def on_signal(signal, ctx):
        received.append(signal)

    await _register_schema_step(storage, on_signal)
    secret = f"secret-{value}"
    signal = await _publish(storage, {"amount": secret})

    await dispatch_signal(signal, storage)

    assert received == []
    pending = await storage.get_pending_signals("hardening", "stream_step_listener_1")
    assert all(s["signal_id"] != signal.signal_id for s in pending)
    failures = [m for m in captured if "Signal payload validation failed" in m]
    assert failures, captured
    assert "amount" in failures[0]
    assert all(secret not in message for message in captured)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", HOSTILE_VALUES)
async def test_on_signal_error_with_braces_is_acknowledged_and_logged(captured, value):
    storage = InMemoryStorageBackend()

    async def on_signal(signal, ctx):
        raise RuntimeError(f"boom {value}")

    await _register_schema_step(storage, on_signal)
    signal = await _publish(storage, {"amount": 1})

    await dispatch_signal(signal, storage)

    pending = await storage.get_pending_signals("hardening", "stream_step_listener_1")
    assert all(s["signal_id"] != signal.signal_id for s in pending)
    assert any(f"boom {value}" in message for message in captured)


def test_cli_config_debug_log_omits_values(tmp_path, monkeypatch, captured):
    from pyworkflow.cli.utils.config import load_config

    (tmp_path / "pyworkflow.toml").write_text(
        '[pyworkflow]\nmodule = "app"\n\n[pyworkflow.storage]\ntype = "postgres"\n'
        'password = "hunter2-secret"\n'
    )
    monkeypatch.chdir(tmp_path)

    config = load_config()

    assert config["storage"]["password"] == "hunter2-secret"
    assert any("storage" in message for message in captured)
    assert all("hunter2-secret" not in message for message in captured)


# ---------------------------------------------------------------------------
# Sinks never print local variable values
# ---------------------------------------------------------------------------


class _RecordingLogger:
    def __init__(self):
        self.added: list[dict] = []

    def add(self, sink, **kwargs):
        self.added.append(kwargs)
        return len(self.added)

    def remove(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass


@pytest.fixture
def recording_logger(monkeypatch):
    recorder = _RecordingLogger()
    monkeypatch.setattr(pw_logging, "logger", recorder)
    monkeypatch.setattr(logging, "basicConfig", lambda **_kwargs: None)
    saved = {}
    for name in ("celery", "celery.task", "celery.worker", "kombu", "amqp"):
        std_logger = logging.getLogger(name)
        saved[name] = (list(std_logger.handlers), std_logger.propagate, std_logger.level)
    yield recorder
    for name, (handlers, propagate, level) in saved.items():
        std_logger = logging.getLogger(name)
        std_logger.handlers = handlers
        std_logger.propagate = propagate
        std_logger.setLevel(level)


@pytest.mark.parametrize("json_logs", [False, True])
def test_every_sink_disables_diagnose_by_default(
    recording_logger, monkeypatch, tmp_path, json_logs
):
    monkeypatch.delenv("PYWORKFLOW_LOG_DIAGNOSE", raising=False)

    pw_logging.configure_logging(log_file=str(tmp_path / "w.log"), json_logs=json_logs)

    assert len(recording_logger.added) == 2
    assert all(kwargs.get("diagnose") is False for kwargs in recording_logger.added)


def test_diagnose_is_an_explicit_opt_in(recording_logger, monkeypatch, tmp_path):
    monkeypatch.setenv("PYWORKFLOW_LOG_DIAGNOSE", "1")
    pw_logging.configure_logging(log_file=str(tmp_path / "w.log"))
    assert all(kwargs.get("diagnose") is True for kwargs in recording_logger.added)

    recording_logger.added.clear()
    pw_logging.configure_logging(diagnose=False)
    assert [kwargs.get("diagnose") for kwargs in recording_logger.added] == [False]


def test_traceback_omits_local_values_with_configured_sink(recording_logger, tmp_path, monkeypatch):
    """End to end against real loguru: the file sink's traceback must not
    contain the value of a local variable from the failing frame."""
    monkeypatch.delenv("PYWORKFLOW_LOG_DIAGNOSE", raising=False)
    # Real loguru here; recording_logger only saves and restores std logging.
    monkeypatch.setattr(pw_logging, "logger", logger)
    monkeypatch.setattr(sys, "stdout", open(tmp_path / "stdout.txt", "w"))  # noqa: SIM115
    log_file = tmp_path / "w.log"

    def connect():
        password = "hunter2-local-secret"  # noqa: F841 -- shown by diagnose=True
        raise ConnectionError("cannot connect")

    try:
        pw_logging.configure_logging(log_file=str(log_file))
        try:
            connect()
        except ConnectionError:
            logger.opt(exception=True).error("startup failed")
        logger.complete()
    finally:
        logger.remove()
        logger.add(sys.__stderr__)
        sys.stdout.close()

    for path in (log_file, tmp_path / "stdout.txt"):
        text = path.read_text()
        assert "cannot connect" in text
        assert "hunter2-local-secret" not in text
