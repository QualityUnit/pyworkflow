"""
The reserved step id override kwarg (#851).

``step_id`` used to be popped from every step call, so a step's own parameter
of that name never received its value. A step that declares ``step_id`` now
receives it like any other argument; ``_pyworkflow_step_id`` overrides the step
id for any step, and ``step_id`` still does for steps without such a parameter.
"""

from typing import Any

import pytest

from pyworkflow import start, step, workflow
from pyworkflow.config import reset_config
from pyworkflow.engine.events import EventType
from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.schemas import RunStatus


@pytest.fixture(autouse=True)
def reset_config_fixture():
    reset_config()
    yield
    reset_config()


async def _completed_step_ids(storage: FileStorageBackend, run_id: str) -> list[str]:
    events = await storage.get_events(run_id)
    return [e.data["step_id"] for e in events if e.type == EventType.STEP_COMPLETED]


@pytest.mark.asyncio
async def test_declared_step_id_parameter_receives_its_value_outside_workflow() -> None:
    @step(name="declares_step_id_direct")
    async def echo(step_id: str) -> str:
        return step_id

    assert await echo(step_id="mine") == "mine"


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_declared_step_id_parameter_receives_its_value_in_workflow(
    durable: bool, tmp_path
) -> None:
    @step(name=f"declares_step_id_{durable}")
    async def echo(step_id: str) -> str:
        return step_id

    results: list[str] = []

    @workflow(name=f"declares_step_id_wf_{durable}")
    async def wf() -> None:
        results.extend([await echo(step_id="a"), await echo(step_id="b")])

    storage = FileStorageBackend(base_path=str(tmp_path))
    run_id = await start(wf, durable=durable, storage=storage)
    assert results == ["a", "b"]
    if durable:
        # Each value is part of the generated step id: two distinct cached results.
        step_ids = await _completed_step_ids(storage, run_id)
        assert len(set(step_ids)) == 2
        assert all(sid.startswith(f"step_declares_step_id_{durable}_") for sid in step_ids)


@pytest.mark.asyncio
async def test_step_id_still_overrides_for_steps_without_that_parameter(tmp_path) -> None:
    seen: list[Any] = []

    @step(name="legacy_override")
    async def work(x: int) -> int:
        seen.append(x)
        return x

    @workflow(name="legacy_override_wf")
    async def wf() -> int:
        return await work(1, step_id="stable")

    storage = FileStorageBackend(base_path=str(tmp_path))
    run_id = await start(wf, durable=True, storage=storage)

    assert seen == [1]
    assert await _completed_step_ids(storage, run_id) == ["step_legacy_override_stable"]


@pytest.mark.asyncio
async def test_reserved_kwarg_overrides_even_when_step_declares_step_id(tmp_path) -> None:
    @step(name="reserved_override")
    async def echo(step_id: str) -> str:
        return step_id

    @workflow(name="reserved_override_wf")
    async def wf() -> str:
        return await echo(step_id="user-value", _pyworkflow_step_id="stable")

    storage = FileStorageBackend(base_path=str(tmp_path))
    run_id = await start(wf, durable=True, storage=storage)
    run = await storage.get_run(run_id)

    assert run is not None
    assert run.status == RunStatus.COMPLETED
    assert await _completed_step_ids(storage, run_id) == ["step_reserved_override_stable"]


@pytest.mark.asyncio
async def test_reserved_kwarg_takes_precedence_over_legacy_step_id(tmp_path) -> None:
    @step(name="both_overrides")
    async def work() -> str:
        return "done"

    @workflow(name="both_overrides_wf")
    async def wf() -> str:
        return await work(step_id="legacy", _pyworkflow_step_id="explicit")

    storage = FileStorageBackend(base_path=str(tmp_path))
    run_id = await start(wf, durable=True, storage=storage)

    assert await _completed_step_ids(storage, run_id) == ["step_both_overrides_explicit"]


@pytest.mark.asyncio
async def test_reserved_kwarg_is_not_passed_to_the_step_outside_workflow() -> None:
    @step(name="reserved_direct")
    async def work(x: int) -> int:
        return x

    assert await work(2, _pyworkflow_step_id="ignored") == 2
