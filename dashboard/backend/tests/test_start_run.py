"""Tests for ``POST /api/v1/runs``: how request ``kwargs`` reach ``pyworkflow.start()``.

Only the target workflow's own arguments may come from the request. Names that
``start()`` reserves for itself (``tracing``, ``runtime``, ``durable``,
``idempotency_key``, ...) must be rejected, so a caller can never configure the
engine through the run-start API.
"""

from typing import Any

import httpx
import pytest

import pyworkflow
from pyworkflow import workflow

RESERVED_NAMES = [
    "tracing",
    "runtime",
    "durable",
    "idempotency_key",
    "storage",
    "workflow_run_strategy",
    "workflow_func",
    "_tracing_config",
    "_workflow_run_strategy",
]

RESERVED_VALUES: dict[str, Any] = {
    "tracing": {"provider": "langfuse", "host": "http://127.0.0.1:9"},
    "runtime": "local",
    "durable": False,
    "idempotency_key": "some-key",
    "storage": "memory",
    "workflow_run_strategy": "one_thread",
    "workflow_func": "x",
    "_tracing_config": {"provider": "langfuse", "host": "http://127.0.0.1:9"},
    "_workflow_run_strategy": "one_thread",
}


@workflow(name="dash820_greet")
async def dash820_greet(name: str, greeting: str = "Hello") -> str:
    return f"{greeting}, {name}!"


@workflow(name="dash820_open")
async def dash820_open(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, **extra}


@workflow(name="dash820_noargs")
async def dash820_noargs() -> str:
    return "ok"


@workflow(name="dash820_posonly")
async def dash820_posonly(value: int, /) -> int:
    return value


class StartSpy:
    """Stands in for ``pyworkflow.start`` and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(self, workflow_func: Any, *args: Any, **kwargs: Any) -> str:
        self.calls.append((workflow_func, args, kwargs))
        return "run_spy"


@pytest.fixture
def storage():
    from app.dependencies.storage import reset_storage_cache

    from pyworkflow.storage.memory import InMemoryStorageBackend

    backend = InMemoryStorageBackend()
    reset_storage_cache()
    pyworkflow.configure(storage=backend, default_runtime="local", default_durable=True)
    try:
        yield backend
    finally:
        reset_storage_cache()
        pyworkflow.reset_config()


API_TOKEN = "start-run-test-token-0123456789abcdef"


@pytest.fixture
async def client(storage, monkeypatch):
    from app.server import create_app

    monkeypatch.setenv("DASHBOARD_API_TOKEN", API_TOKEN)
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    ) as c:
        yield c


@pytest.fixture
def start_spy(monkeypatch):
    spy = StartSpy()
    monkeypatch.setattr(pyworkflow, "start", spy)
    return spy


async def _post(client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
    return await client.post("/api/v1/runs", json=body)


# --- reserved engine parameters ---------------------------------------------------


@pytest.mark.parametrize("reserved", RESERVED_NAMES)
async def test_reserved_kwarg_is_rejected(client, start_spy, reserved):
    resp = await _post(
        client,
        {
            "workflow_name": "dash820_greet",
            "kwargs": {"name": "Ada", reserved: RESERVED_VALUES[reserved]},
        },
    )

    assert resp.status_code == 422, resp.text
    assert reserved in resp.json()["detail"]
    assert start_spy.calls == []


@pytest.mark.parametrize("reserved", RESERVED_NAMES)
async def test_reserved_kwarg_is_rejected_even_when_workflow_takes_var_kwargs(
    client, start_spy, reserved
):
    resp = await _post(
        client,
        {
            "workflow_name": "dash820_open",
            "kwargs": {"name": "Ada", reserved: RESERVED_VALUES[reserved]},
        },
    )

    assert resp.status_code == 422, resp.text
    assert start_spy.calls == []


async def test_all_reserved_names_are_reported(client, start_spy):
    resp = await _post(
        client,
        {
            "workflow_name": "dash820_greet",
            "kwargs": {"name": "Ada", "tracing": {}, "durable": False},
        },
    )

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "tracing" in detail
    assert "durable" in detail
    assert start_spy.calls == []


async def test_reserved_names_track_start_signature():
    """Every named parameter of ``start()`` is reserved, including ones added later."""
    import inspect

    from app.services.run_service import RESERVED_START_PARAMETERS

    from pyworkflow.engine.executor import start

    named = {
        name
        for name, param in inspect.signature(start).parameters.items()
        if param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    assert named == RESERVED_START_PARAMETERS


async def test_reserved_names_cover_stored_engine_kwargs():
    """Every service key a runtime takes back out of stored kwargs is reserved."""
    import re
    from pathlib import Path

    from app.services.run_service import RESERVED_ENGINE_KWARGS, RESERVED_KWARG_NAMES

    package_root = Path(pyworkflow.__file__).parent
    popped = set()
    for path in package_root.rglob("*.py"):
        popped.update(re.findall(r"kwargs\.pop\(\s*[\"'](_\w+)[\"']", path.read_text()))

    assert popped, "expected the runtimes to pop service kwargs on resume"
    assert popped <= RESERVED_ENGINE_KWARGS
    assert set(RESERVED_NAMES) == RESERVED_KWARG_NAMES


async def test_top_level_tracing_field_never_reaches_start(client, start_spy):
    resp = await _post(
        client,
        {
            "workflow_name": "dash820_greet",
            "kwargs": {"name": "Ada"},
            "tracing": RESERVED_VALUES["tracing"],
            "runtime": "celery",
        },
    )

    assert resp.status_code == 201, resp.text
    assert len(start_spy.calls) == 1
    _, args, kwargs = start_spy.calls[0]
    assert args == ()
    assert kwargs == {"name": "Ada"}


# --- signature validation -----------------------------------------------------------


async def test_unknown_kwarg_is_rejected(client, start_spy):
    resp = await _post(
        client,
        {"workflow_name": "dash820_greet", "kwargs": {"name": "Ada", "nmae": "typo"}},
    )

    assert resp.status_code == 422, resp.text
    assert "nmae" in resp.json()["detail"]
    assert start_spy.calls == []


async def test_unknown_kwarg_names_are_echoed_bounded(client, start_spy):
    long_name = "x" * 2048 + "\nsecond line"
    many = {f"extra_{i}": i for i in range(20)}
    resp = await _post(
        client,
        {"workflow_name": "dash820_noargs", "kwargs": {long_name: 1, **many}},
    )

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "\n" not in detail
    assert len(detail) < 600
    assert "more" in detail
    assert start_spy.calls == []


async def test_uninspectable_workflow_signature_is_server_error(client, start_spy, monkeypatch):
    original = pyworkflow.get_workflow("dash820_noargs").original_func
    # A __wrapped__ cycle makes inspect.signature() raise ValueError.
    monkeypatch.setattr(original, "__wrapped__", original, raising=False)

    resp = await _post(client, {"workflow_name": "dash820_noargs"})

    assert resp.status_code == 500, resp.text
    assert "dash820_noargs" in resp.json()["detail"]
    assert start_spy.calls == []


async def test_missing_required_kwarg_is_rejected(client, start_spy):
    resp = await _post(client, {"workflow_name": "dash820_greet", "kwargs": {"greeting": "Hi"}})

    assert resp.status_code == 422, resp.text
    assert "name" in resp.json()["detail"]
    assert start_spy.calls == []


async def test_positional_only_parameter_cannot_be_passed_by_name(client, start_spy):
    resp = await _post(client, {"workflow_name": "dash820_posonly", "kwargs": {"value": 1}})

    assert resp.status_code == 422, resp.text
    assert start_spy.calls == []


async def test_unknown_workflow_is_still_404(client, start_spy):
    resp = await _post(client, {"workflow_name": "dash820_missing", "kwargs": {"tracing": {}}})

    assert resp.status_code == 404
    assert start_spy.calls == []


# --- legitimate arguments keep working ------------------------------------------------


async def test_declared_kwargs_reach_start_unchanged(client, start_spy):
    resp = await _post(
        client,
        {"workflow_name": "dash820_greet", "kwargs": {"name": "Ada", "greeting": "Hi"}},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json() == {"run_id": "run_spy", "workflow_name": "dash820_greet"}
    func, args, kwargs = start_spy.calls[0]
    assert func is pyworkflow.get_workflow("dash820_greet").func
    assert args == ()
    assert kwargs == {"name": "Ada", "greeting": "Hi"}


async def test_var_kwargs_workflow_accepts_extra_names(client, start_spy):
    resp = await _post(
        client,
        {"workflow_name": "dash820_open", "kwargs": {"name": "Ada", "colour": "blue"}},
    )

    assert resp.status_code == 201, resp.text
    _, _, kwargs = start_spy.calls[0]
    assert kwargs == {"name": "Ada", "colour": "blue"}


async def test_kwargs_field_is_optional_for_workflows_without_arguments(client, start_spy):
    resp = await _post(client, {"workflow_name": "dash820_noargs"})

    assert resp.status_code == 201, resp.text
    _, args, kwargs = start_spy.calls[0]
    assert args == ()
    assert kwargs == {}


async def test_workflow_runs_with_request_kwargs_end_to_end(client, storage):
    """No spy: the real engine runs the workflow with exactly the request's kwargs."""
    resp = await _post(
        client,
        {"workflow_name": "dash820_greet", "kwargs": {"name": "Ada", "greeting": "Hi"}},
    )
    assert resp.status_code == 201, resp.text
    run_id = resp.json()["run_id"]

    from pyworkflow.serialization.decoder import deserialize_kwargs

    run = await storage.get_run(run_id)
    assert run is not None
    assert run.status.value == "completed"
    assert deserialize_kwargs(run.input_kwargs) == {"name": "Ada", "greeting": "Hi"}
    assert "Hi, Ada!" in run.result
