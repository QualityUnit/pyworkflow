"""
step_hook() ids are scoped to the step that created them.

A hook answered for one step must never be returned to a different step that
happens to use the same hook name, on either runtime, across resumes and step
retries. Hooks created with the legacy (unscoped) id format by an older worker
must still resume the step that created them, and only that step.
"""

from __future__ import annotations

import contextlib
from typing import Any
from unittest.mock import patch

import pytest

from pyworkflow.context.base import reset_context, set_context
from pyworkflow.context.local import LocalContext
from pyworkflow.core.exceptions import SuspensionSignal
from pyworkflow.engine.events import (
    EventType,
    create_hook_created_event,
    create_hook_received_event,
    create_step_started_event,
    create_step_suspended_event,
    create_workflow_suspended_event,
)
from pyworkflow.primitives.resume_hook import create_hook_token
from pyworkflow.primitives.step_checkpoint import (
    reset_step_execution_context,
    set_step_execution_context,
)
from pyworkflow.primitives.step_hook import step_hook
from pyworkflow.serialization.encoder import serialize
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import RunStatus, WorkflowRun

# =============================================================================
# Helpers
# =============================================================================


async def _hook_created_ids(storage, run_id: str) -> list[str]:
    events = await storage.get_events(run_id)
    return [e.data["hook_id"] for e in events if e.type == EventType.HOOK_CREATED]


async def _record_legacy_suspension(
    storage,
    run_id: str,
    step_id: str,
    hook_id: str,
    name: str,
    *,
    received_payload: Any = None,
    received: bool = False,
) -> str:
    """Write the events an older worker left behind for a step suspended on a
    legacy-format step hook. Returns the hook token."""
    token = create_hook_token(run_id, hook_id)
    await storage.record_event(
        create_step_started_event(
            run_id=run_id, step_id=step_id, step_name=step_id, args="[]", kwargs="{}"
        )
    )
    await storage.record_event(
        create_hook_created_event(run_id=run_id, hook_id=hook_id, token=token, name=name)
    )
    await storage.record_event(
        create_workflow_suspended_event(
            run_id=run_id,
            reason=f"step_hook:{hook_id}",
            step_id=step_id,
            step_name=step_id,
            hook_id=hook_id,
        )
    )
    await storage.record_event(
        create_step_suspended_event(
            run_id=run_id, step_id=step_id, step_name=step_id, hook_id=hook_id
        )
    )
    if received:
        await storage.record_event(
            create_hook_received_event(
                run_id=run_id, hook_id=hook_id, payload=serialize(received_payload)
            )
        )
    return token


@contextlib.asynccontextmanager
async def _in_step(storage, run_id: str, step_id: str, *, step_worker: bool = True):
    """Run code as the body of step ``step_id``, the way both runtimes do: a
    context for the run plus a fresh step execution context."""
    events = await storage.get_events(run_id)
    ctx = LocalContext(
        run_id=run_id,
        workflow_name="wf",
        storage=storage,
        durable=True,
        event_log=events,
    )
    ctx._is_step_worker = step_worker
    ctx_token = set_context(ctx)
    step_tokens = set_step_execution_context(
        f"{run_id}:{step_id}", storage, step_id=step_id, step_name=step_id
    )
    try:
        yield ctx
    finally:
        reset_step_execution_context(step_tokens)
        reset_context(ctx_token)


async def _new_run(storage, run_id: str) -> None:
    await storage.create_run(
        WorkflowRun(run_id=run_id, workflow_name="wf", status=RunStatus.RUNNING)
    )


# =============================================================================
# Local runtime, end to end
# =============================================================================


class TestLocalRuntimeScoping:
    @pytest.fixture(autouse=True)
    def _reset(self):
        from pyworkflow import reset_config

        reset_config()
        yield
        reset_config()

    @pytest.mark.asyncio
    async def test_approval_for_one_step_is_not_returned_to_another(self):
        """Two steps call step_hook("approve"). Approving the first must leave the
        second suspended on its own hook, and the second step's own answer (a
        denial) must be what it receives."""
        from pyworkflow import configure, resume_hook, start
        from pyworkflow.core.step import step
        from pyworkflow.core.workflow import workflow
        from pyworkflow.serialization.decoder import deserialize_args

        tokens: dict[str, str] = {}
        executed: list[str] = []

        @step(name="scoping_small_refund")
        async def small_refund():
            async def remember(token: str) -> None:
                tokens["small"] = token

            decision = await step_hook("approve", on_created=remember)
            executed.append("small")
            return decision

        @step(name="scoping_large_transfer")
        async def large_transfer():
            async def remember(token: str) -> None:
                tokens["large"] = token

            decision = await step_hook("approve", on_created=remember)
            executed.append("large")
            return decision

        @workflow(name="scoping_two_approvals")
        async def two_approvals():
            return {"small": await small_refund(), "large": await large_transfer()}

        storage = InMemoryStorageBackend()
        configure(storage=storage)
        run_id = await start(two_approvals, durable=True, storage=storage)
        assert (await storage.get_run(run_id)).status == RunStatus.SUSPENDED

        await resume_hook(tokens["small"], {"approved": True, "for": "small"}, storage=storage)

        # The second step must be waiting on its own, distinct hook.
        run = await storage.get_run(run_id)
        assert run.status == RunStatus.SUSPENDED
        assert executed == ["small"]
        assert "large" in tokens and tokens["large"] != tokens["small"]
        ids = await _hook_created_ids(storage, run_id)
        assert len(ids) == len(set(ids)) == 2

        await resume_hook(tokens["large"], {"approved": False, "for": "large"}, storage=storage)

        run = await storage.get_run(run_id)
        assert run.status == RunStatus.COMPLETED
        result = deserialize_args(run.result)[0]
        assert result == {
            "small": {"approved": True, "for": "small"},
            "large": {"approved": False, "for": "large"},
        }


# =============================================================================
# Celery step worker (real execute_step_task, run in-process)
# =============================================================================


class TestCeleryStepWorkerScoping:
    """Drive the real ``execute_step_task`` body the way a step worker does:
    every call gets a fresh context, as every dispatched step task does."""

    STORAGE_CONFIG = {"type": "memory"}

    @pytest.fixture
    def worker(self):
        from pyworkflow.celery import tasks
        from pyworkflow.celery.loop import run_async
        from pyworkflow.storage.config import clear_storage_cache, config_to_storage

        clear_storage_cache()
        storage = config_to_storage(self.STORAGE_CONFIG)
        with (
            patch.object(tasks, "schedule_workflow_resumption"),
            patch.object(tasks.resume_workflow_task, "release_lock"),
        ):
            yield storage, run_async
        clear_storage_cache()

    def _run_step(self, run_async, storage, run_id: str, step_name: str, step_id: str) -> Any:
        from pyworkflow.celery.tasks import execute_step_task
        from pyworkflow.serialization.encoder import serialize_args, serialize_kwargs

        # The orchestrator records these before dispatching a step.
        run_async(
            storage.record_event(
                create_step_started_event(
                    run_id=run_id,
                    step_id=step_id,
                    step_name=step_name,
                    args=serialize_args(),
                    kwargs=serialize_kwargs(),
                )
            )
        )
        run_async(
            storage.record_event(
                create_workflow_suspended_event(
                    run_id=run_id,
                    reason=f"step_dispatch:{step_id}",
                    step_id=step_id,
                    step_name=step_name,
                )
            )
        )
        return execute_step_task.run(
            step_name=step_name,
            args_json=serialize_args(),
            kwargs_json=serialize_kwargs(),
            run_id=run_id,
            step_id=step_id,
            max_retries=3,
            storage_config=self.STORAGE_CONFIG,
            workflow_name="wf",
        )

    def _suspended_hook_id(self, run_async, storage, run_id: str, step_id: str) -> str | None:
        events = run_async(storage.get_events(run_id))
        hook_ids = [
            e.data["hook_id"]
            for e in events
            if e.type == EventType.STEP_SUSPENDED and e.data.get("step_id") == step_id
        ]
        return hook_ids[-1] if hook_ids else None

    def _answer(self, run_async, storage, run_id: str, hook_id: str, payload: Any) -> None:
        run_async(
            storage.record_event(
                create_hook_received_event(
                    run_id=run_id, hook_id=hook_id, payload=serialize(payload)
                )
            )
        )

    def _completed(self, run_async, storage, run_id: str, step_id: str) -> bool:
        return run_async(storage.has_event(run_id, EventType.STEP_COMPLETED.value, step_id=step_id))

    def test_approval_for_one_step_task_is_not_returned_to_another(self, worker):
        from pyworkflow.core.step import step

        storage, run_async = worker
        run_id = "run_celery_scoping_1"
        run_async(_new_run(storage, run_id))

        @step(name="celery_scoping_small")
        async def small():
            return await step_hook("approve")

        @step(name="celery_scoping_large")
        async def large():
            return await step_hook("approve")

        a, b = "step_celery_scoping_small_1", "step_celery_scoping_large_1"

        assert self._run_step(run_async, storage, run_id, "celery_scoping_small", a) is None
        hook_a = self._suspended_hook_id(run_async, storage, run_id, a)
        assert hook_a
        self._answer(run_async, storage, run_id, hook_a, {"approved": True, "for": "small"})

        result_a = self._run_step(run_async, storage, run_id, "celery_scoping_small", a)
        assert result_a == {"approved": True, "for": "small"}

        # The second step task must suspend on its own hook, not return A's answer.
        assert self._run_step(run_async, storage, run_id, "celery_scoping_large", b) is None
        assert not self._completed(run_async, storage, run_id, b)
        hook_b = self._suspended_hook_id(run_async, storage, run_id, b)
        assert hook_b and hook_b != hook_a

        self._answer(run_async, storage, run_id, hook_b, {"approved": False, "for": "large"})
        result_b = self._run_step(run_async, storage, run_id, "celery_scoping_large", b)
        assert result_b == {"approved": False, "for": "large"}

    def test_retried_step_task_gets_its_own_answer_back(self, worker):
        from pyworkflow.core.step import step

        storage, run_async = worker
        run_id = "run_celery_scoping_2"
        run_async(_new_run(storage, run_id))
        attempts = {"n": 0}

        @step(name="celery_scoping_retry_first")
        async def first():
            return await step_hook("approve")

        @step(name="celery_scoping_retry_second")
        async def second():
            decision = await step_hook("approve")
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise ConnectionError("transient failure after the answer arrived")
            return decision

        a, b = "step_celery_scoping_retry_first_1", "step_celery_scoping_retry_second_1"

        self._run_step(run_async, storage, run_id, "celery_scoping_retry_first", a)
        hook_a = self._suspended_hook_id(run_async, storage, run_id, a)
        self._answer(run_async, storage, run_id, hook_a, {"who": "first"})
        assert self._run_step(run_async, storage, run_id, "celery_scoping_retry_first", a) == {
            "who": "first"
        }

        assert self._run_step(run_async, storage, run_id, "celery_scoping_retry_second", b) is None
        hook_b = self._suspended_hook_id(run_async, storage, run_id, b)
        assert hook_b and hook_b != hook_a
        self._answer(run_async, storage, run_id, hook_b, {"who": "second"})

        # First attempt after the answer fails; Celery would re-run the task.
        with pytest.raises(Exception):  # noqa: B017 - Retry, or the error when called directly
            self._run_step(run_async, storage, run_id, "celery_scoping_retry_second", b)
        # The retry is a fresh task: it must find step B's own answer.
        assert self._run_step(run_async, storage, run_id, "celery_scoping_retry_second", b) == {
            "who": "second"
        }
        assert attempts["n"] == 2
        assert len(run_async(_hook_created_ids(storage, run_id))) == 2

    def test_legacy_hook_in_flight_resumes_its_own_step_task(self, worker):
        """A step task suspended by an older worker on a legacy-format hook id
        resumes with that hook's answer after the upgrade."""
        from pyworkflow.core.step import step

        storage, run_async = worker
        run_id = "run_celery_scoping_legacy"
        run_async(_new_run(storage, run_id))

        @step(name="celery_scoping_legacy")
        async def legacy_step():
            return await step_hook("approve")

        s = "step_celery_scoping_legacy_1"
        run_async(
            _record_legacy_suspension(
                storage,
                run_id,
                s,
                "step_hook_approve_0",
                "approve",
                received=True,
                received_payload={"approved": True},
            )
        )
        assert self._run_step(run_async, storage, run_id, "celery_scoping_legacy", s) == {
            "approved": True
        }
        assert run_async(_hook_created_ids(storage, run_id)) == ["step_hook_approve_0"]


# =============================================================================
# step_hook() id scoping, unit level
# =============================================================================


class TestStepHookIdScoping:
    def test_id_format(self):
        from pyworkflow.primitives.step_hook import step_hook_id

        hook_id = step_hook_id("step_x_1", "approve", 2)
        # Keeps the name prefix and the call index; deterministic.
        assert hook_id.startswith("step_hook_approve_")
        assert hook_id.endswith("_2")
        assert hook_id == step_hook_id("step_x_1", "approve", 2)
        # Step ids and names that would collide under plain concatenation.
        assert step_hook_id("step_a", "b_c", 0) != step_hook_id("step_a_b", "c", 0)
        assert step_hook_id("step_a", "x", 0) != step_hook_id("step_b", "x", 0)

    @pytest.mark.asyncio
    async def test_same_name_in_different_steps_gets_different_ids(self):
        storage = InMemoryStorageBackend()
        run_id = "scope_ids"
        await _new_run(storage, run_id)

        ids = []
        for step_id in ("step_a_1", "step_b_1"):
            async with _in_step(storage, run_id, step_id):
                with pytest.raises(SuspensionSignal) as exc:
                    await step_hook("approve")
                ids.append(exc.value.data["hook_id"])
        assert ids[0] != ids[1]

    @pytest.mark.asyncio
    async def test_counter_is_per_step_execution(self):
        """Every step execution (first run, re-execution after a resume, retry)
        starts its own counter at zero, even when executions share one context
        (the local runtime), so it reproduces the step's own ids."""
        storage = InMemoryStorageBackend()
        run_id = "scope_counter"
        await _new_run(storage, run_id)

        ctx = LocalContext(run_id=run_id, workflow_name="wf", storage=storage, durable=True)
        ctx_token = set_context(ctx)
        try:
            first_ids = []
            for _ in range(2):
                tokens = set_step_execution_context(
                    f"{run_id}:step_x_1", storage, step_id="step_x_1", step_name="x"
                )
                try:
                    assert ctx.get_step_hook_counter() == 0
                    with pytest.raises(SuspensionSignal) as exc:
                        await step_hook("approve")
                    first_ids.append(exc.value.data["hook_id"])
                    assert ctx.get_step_hook_counter() == 1
                finally:
                    reset_step_execution_context(tokens)
            # Re-executing the same step reproduces the same id.
            assert first_ids[0] == first_ids[1]
        finally:
            reset_context(ctx_token)

    @pytest.mark.asyncio
    async def test_repeated_calls_in_one_step_stay_distinct(self):
        storage = InMemoryStorageBackend()
        run_id = "scope_rounds"
        await _new_run(storage, run_id)

        async with _in_step(storage, run_id, "step_rounds_1"):
            with pytest.raises(SuspensionSignal) as first:
                await step_hook("approve")
        first_id = first.value.data["hook_id"]
        await storage.record_event(
            create_hook_received_event(run_id=run_id, hook_id=first_id, payload=serialize(1))
        )
        async with _in_step(storage, run_id, "step_rounds_1"):
            assert await step_hook("approve") == 1
            with pytest.raises(SuspensionSignal) as second:
                await step_hook("approve")
        assert second.value.data["hook_id"] != first_id

    @pytest.mark.asyncio
    async def test_answer_not_preceded_by_its_hook_is_ignored(self):
        """Only an answer recorded after the hook was created is returned."""
        from pyworkflow.primitives.step_hook import step_hook_id

        storage = InMemoryStorageBackend()
        run_id = "scope_orphan_answer"
        await _new_run(storage, run_id)
        hook_id = step_hook_id("step_orphan_1", "approve", 0)
        await storage.record_event(
            create_hook_received_event(run_id=run_id, hook_id=hook_id, payload=serialize("early"))
        )
        async with _in_step(storage, run_id, "step_orphan_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] == hook_id
        # Re-execution after the hook exists still ignores the earlier answer.
        async with _in_step(storage, run_id, "step_orphan_1"):
            with pytest.raises(SuspensionSignal):
                await step_hook("approve")
        await storage.record_event(
            create_hook_received_event(run_id=run_id, hook_id=hook_id, payload=serialize("real"))
        )
        async with _in_step(storage, run_id, "step_orphan_1"):
            assert await step_hook("approve") == "real"

    @pytest.mark.asyncio
    async def test_hook_created_by_another_step_is_ignored(self):
        """A HOOK_CREATED (and its answer) under this step's id but recorded for
        another step is never used: the step creates and waits on its own hook."""
        from pyworkflow.primitives.step_hook import step_hook_id

        storage = InMemoryStorageBackend()
        run_id = "scope_foreign_owner"
        await _new_run(storage, run_id)
        hook_id = step_hook_id("step_mine_1", "approve", 0)
        foreign = create_hook_created_event(
            run_id=run_id, hook_id=hook_id, token=create_hook_token(run_id, hook_id), name="x"
        )
        foreign.data["step_id"] = "step_other_1"
        await storage.record_event(foreign)
        await storage.record_event(
            create_hook_received_event(run_id=run_id, hook_id=hook_id, payload=serialize("no"))
        )
        async with _in_step(storage, run_id, "step_mine_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] == hook_id
        created = [e for e in await storage.get_events(run_id) if e.type == EventType.HOOK_CREATED]
        assert [e.data["step_id"] for e in created] == ["step_other_1", "step_mine_1"]

    @pytest.mark.asyncio
    async def test_hook_created_event_records_the_step(self):
        storage = InMemoryStorageBackend()
        run_id = "scope_event"
        await _new_run(storage, run_id)
        async with _in_step(storage, run_id, "step_evt_1"):
            with pytest.raises(SuspensionSignal):
                await step_hook("approve")
        created = [e for e in await storage.get_events(run_id) if e.type == EventType.HOOK_CREATED]
        assert created[0].data["step_id"] == "step_evt_1"


# =============================================================================
# Legacy (pre-upgrade) hook ids
# =============================================================================


class TestLegacyStepHookIds:
    @pytest.mark.asyncio
    async def test_legacy_answered_hook_resumes_its_own_step(self):
        storage = InMemoryStorageBackend()
        run_id = "legacy_own_answered"
        await _new_run(storage, run_id)
        await _record_legacy_suspension(
            storage,
            run_id,
            "step_b_1",
            "step_hook_approve_0",
            "approve",
            received=True,
            received_payload={"ok": True},
        )
        async with _in_step(storage, run_id, "step_b_1"):
            assert await step_hook("approve") == {"ok": True}
        assert await _hook_created_ids(storage, run_id) == ["step_hook_approve_0"]

    @pytest.mark.asyncio
    async def test_legacy_pending_hook_resuspends_on_the_legacy_id(self):
        storage = InMemoryStorageBackend()
        run_id = "legacy_own_pending"
        await _new_run(storage, run_id)
        await _record_legacy_suspension(
            storage, run_id, "step_b_1", "step_hook_approve_0", "approve"
        )
        async with _in_step(storage, run_id, "step_b_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        # Still waiting on the hook the user was already given a token for.
        assert exc.value.data["hook_id"] == "step_hook_approve_0"
        assert await _hook_created_ids(storage, run_id) == ["step_hook_approve_0"]

    @pytest.mark.asyncio
    async def test_legacy_hook_of_another_step_is_not_returned(self):
        """A legacy hook that step A suspended on and that was answered must not
        be picked up by step B, which then waits for its own answer."""
        storage = InMemoryStorageBackend()
        run_id = "legacy_other_step"
        await _new_run(storage, run_id)
        await _record_legacy_suspension(
            storage,
            run_id,
            "step_a_1",
            "step_hook_approve_0",
            "approve",
            received=True,
            received_payload={"approved": True, "for": "a"},
        )
        async with _in_step(storage, run_id, "step_b_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] != "step_hook_approve_0"
        assert len(await _hook_created_ids(storage, run_id)) == 2

    @pytest.mark.asyncio
    async def test_legacy_hook_without_step_binding_is_not_returned(self):
        """A legacy hook with no record of which step suspended on it (and so no
        proof it belongs to this step) is not trusted."""
        storage = InMemoryStorageBackend()
        run_id = "legacy_unbound"
        await _new_run(storage, run_id)
        await storage.record_event(
            create_hook_created_event(
                run_id=run_id,
                hook_id="step_hook_approve_0",
                token=create_hook_token(run_id, "step_hook_approve_0"),
                name="approve",
            )
        )
        await storage.record_event(
            create_hook_received_event(
                run_id=run_id, hook_id="step_hook_approve_0", payload=serialize("x")
            )
        )
        async with _in_step(storage, run_id, "step_b_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] != "step_hook_approve_0"

    @pytest.mark.asyncio
    async def test_legacy_hook_shared_by_two_steps_is_not_returned(self):
        """If two steps both suspended on the same legacy id, its answer cannot
        be attributed to either: both wait for a fresh, step-scoped hook."""
        storage = InMemoryStorageBackend()
        run_id = "legacy_shared"
        await _new_run(storage, run_id)
        await _record_legacy_suspension(
            storage, run_id, "step_a_1", "step_hook_approve_0", "approve"
        )
        await _record_legacy_suspension(
            storage,
            run_id,
            "step_b_1",
            "step_hook_approve_0",
            "approve",
            received=True,
            received_payload={"approved": True},
        )
        for step_id in ("step_a_1", "step_b_1"):
            async with _in_step(storage, run_id, step_id):
                with pytest.raises(SuspensionSignal) as exc:
                    await step_hook("approve")
            assert exc.value.data["hook_id"] != "step_hook_approve_0"

    @pytest.mark.asyncio
    async def test_legacy_hook_found_with_restored_counter(self):
        """Apps that checkpoint the counter and restore it inside the step (to
        skip earlier rounds) still reach their in-flight legacy hook."""
        storage = InMemoryStorageBackend()
        run_id = "legacy_restored_counter"
        await _new_run(storage, run_id)
        await _record_legacy_suspension(
            storage,
            run_id,
            "step_agent_1",
            "step_hook_tool_call_3",
            "tool_call",
            received=True,
            received_payload={"answer": 42},
        )
        async with _in_step(storage, run_id, "step_agent_1") as ctx:
            ctx.set_step_hook_counter(3)
            assert await step_hook("tool_call") == {"answer": 42}
            assert ctx.get_step_hook_counter() == 4

    @pytest.mark.asyncio
    async def test_new_hook_takes_precedence_over_legacy(self):
        """Once a step-scoped hook exists for a call, the legacy id is not consulted."""
        storage = InMemoryStorageBackend()
        run_id = "legacy_precedence"
        await _new_run(storage, run_id)
        async with _in_step(storage, run_id, "step_b_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        new_id = exc.value.data["hook_id"]
        await storage.record_event(
            create_hook_received_event(run_id=run_id, hook_id=new_id, payload=serialize("new"))
        )
        await _record_legacy_suspension(
            storage,
            run_id,
            "step_b_1",
            "step_hook_approve_0",
            "approve",
            received=True,
            received_payload="legacy",
        )
        async with _in_step(storage, run_id, "step_b_1"):
            assert await step_hook("approve") == "new"


# =============================================================================
# Long hook names on file storage
# =============================================================================


class TestFileStorageLongHookIds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name_length", [200, 400])
    async def test_long_step_hook_name_round_trip(self, tmp_path, name_length):
        """Step-scoped ids are longer than before; hook records whose file name
        would exceed the filesystem limit are stored under a digest-based name."""
        from pyworkflow import configure, reset_config, resume_hook, start
        from pyworkflow.core.step import step
        from pyworkflow.core.workflow import workflow
        from pyworkflow.primitives.resume_hook import hash_hook_token, parse_hook_token
        from pyworkflow.serialization.decoder import deserialize_args
        from pyworkflow.storage.file import FileStorageBackend
        from pyworkflow.storage.schemas import HookStatus

        name = "n" * name_length
        tokens: list[str] = []

        @step(name=f"long_hook_step_{name_length}")
        async def ask():
            async def remember(token: str) -> None:
                tokens.append(token)

            return await step_hook(name, on_created=remember)

        @workflow(name=f"long_hook_wf_{name_length}")
        async def wf():
            return await ask()

        reset_config()
        try:
            storage = FileStorageBackend(base_path=str(tmp_path))
            configure(storage=storage)
            run_id = await start(wf, durable=True, storage=storage)
            assert (await storage.get_run(run_id)).status == RunStatus.SUSPENDED
            _, hook_id = parse_hook_token(tokens[0])

            hook = await storage.get_hook(hook_id, run_id)
            assert hook is not None and hook.hook_id == hook_id
            with pytest.warns(DeprecationWarning, match="without run_id"):
                assert (await storage.get_hook(hook_id)).hook_id == hook_id
            digest = hash_hook_token(tokens[0])
            assert (await storage.get_hook_by_token(digest)).hook_id == hook_id
            assert [h.hook_id for h in await storage.list_hooks(run_id=run_id)] == [hook_id]

            await resume_hook(tokens[0], {"ok": True}, storage=storage)
            run = await storage.get_run(run_id)
            assert run.status == RunStatus.COMPLETED
            assert deserialize_args(run.result)[0] == {"ok": True}
            assert (await storage.get_hook(hook_id, run_id)).status == HookStatus.RECEIVED
        finally:
            reset_config()

    @pytest.mark.asyncio
    async def test_short_hook_ids_keep_readable_file_names(self, tmp_path):
        from pyworkflow.storage.file import FileStorageBackend
        from pyworkflow.storage.schemas import Hook

        storage = FileStorageBackend(base_path=str(tmp_path))
        await storage.create_hook(
            Hook(hook_id="step_hook_a_0", run_id="run_1", name="a", token="run_1:step_hook_a_0")
        )
        assert (tmp_path / "hooks" / "run_1__step_hook_a_0.json").exists()
