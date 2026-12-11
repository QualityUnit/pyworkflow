"""Stream-run isolation against a real PostgreSQL database.

Enabled with ``TEST_POSTGRES_ENABLED=true`` (DSN from ``TEST_POSTGRES_DSN``),
like the other PostgreSQL integration tests. Set
``TEST_STREAM_SCOPING_CITUS=true`` to run them through the Citus backend.
"""

import os
import uuid
from unittest.mock import patch

import pytest

from pyworkflow import configure, reset_config, start, workflow
from pyworkflow.context import get_context
from pyworkflow.streams import (
    emit,
    get_current_signal,
    run_stream_workflow,
    stream_step,
    stream_workflow,
)
from pyworkflow.streams.checkpoint import reset_checkpoint_backend
from pyworkflow.streams.dispatcher import _drain_pending_signals_for_step
from pyworkflow.streams.registry import clear_stream_registry

asyncpg = pytest.importorskip("asyncpg")

from pyworkflow.storage.postgres import PostgresStorageBackend  # noqa: E402

POSTGRES_DSN = os.environ.get(
    "TEST_POSTGRES_DSN", "postgresql://pyworkflow:pyworkflow@localhost:5432/pyworkflow_test"
)

pytestmark = pytest.mark.skipif(
    os.environ.get("TEST_POSTGRES_ENABLED", "").lower() != "true",
    reason="set TEST_POSTGRES_ENABLED=true to run PostgreSQL integration tests",
)


@pytest.fixture
async def storage():
    if os.environ.get("TEST_STREAM_SCOPING_CITUS", "").lower() == "true":
        from pyworkflow.storage.citus import CitusStorageBackend

        backend: PostgresStorageBackend = CitusStorageBackend(dsn=POSTGRES_DSN)
    else:
        backend = PostgresStorageBackend(dsn=POSTGRES_DSN)
    await backend.connect()
    try:
        yield backend
    finally:
        await backend.disconnect()


@pytest.fixture(autouse=True)
def clean_state():
    clear_stream_registry()
    reset_checkpoint_backend()
    reset_config()
    # Dispatch inline: these tests exercise the SQL, not the Celery hop.
    with patch.dict("sys.modules", {"pyworkflow.celery.tasks": None}):
        yield
    clear_stream_registry()
    reset_checkpoint_backend()
    reset_config()


@pytest.mark.asyncio
async def test_two_tenants_stay_isolated(storage):
    stream = f"agent_comms_{uuid.uuid4().hex[:8]}"
    seen: list[tuple[str, dict, str]] = []
    tenant: dict[str, str] = {}

    @stream_workflow(name=stream)
    async def agent_comms():
        await emit(stream, "task.assigned", {"tenant": tenant["id"]})

    @stream_step(stream=stream, signals=["task.assigned"])
    async def worker():
        from pyworkflow.streams.context import _current_step_run_id

        sig = await get_current_signal()
        if sig is None:
            return
        seen.append((_current_step_run_id.get(), sig.payload, get_context().run_id))

    @workflow(name=f"run_agent_{stream}")
    async def run_agent(run_id: str):
        tenant["id"] = run_id
        await run_stream_workflow(agent_comms, stream_run_id=run_id)

    configure(storage=storage, default_durable=True)
    run_a = await start(run_agent, f"{stream}-A", durable=True, storage=storage)
    run_b = await start(run_agent, f"{stream}-B", durable=True, storage=storage)

    assert seen == [
        (f"stream_step_worker_{stream}-A", {"tenant": f"{stream}-A"}, run_a),
        (f"stream_step_worker_{stream}-B", {"tenant": f"{stream}-B"}, run_b),
    ]
    assert await storage.get_stream_parent_run_id(stream, f"{stream}-A") == run_a

    # Drain for tenant A's step: tenant B's signal and an unscoped signal are
    # pending for it (never acknowledged by A) but must not be redelivered.
    seen.clear()
    await storage.publish_signal("sig_unscoped_" + stream, stream, "task.assigned", {"u": 1})
    await _drain_pending_signals_for_step(
        stream, f"stream_step_worker_{stream}-A", f"{stream}-A", storage
    )
    assert seen == []


@pytest.mark.asyncio
async def test_unscoped_and_broadcast(storage):
    stream = f"bc_{uuid.uuid4().hex[:8]}"
    seen: list[tuple[str, str | None]] = []

    async def on_signal(signal, ctx):
        seen.append((ctx.run_id, signal.stream_run_id))

    @stream_step(stream=stream, signals=["t"], on_signal=on_signal)
    async def listener():
        pass

    await storage.register_stream_subscription(stream, "sub_a", ["t"], stream_run_id="A")
    await storage.register_stream_subscription(stream, "sub_b", ["t"], stream_run_id="B")

    # Unscoped: no unscoped subscription exists, and none is auto-created.
    await emit(stream, "t", {}, storage=storage)
    assert seen == []
    assert sorted(
        s["step_run_id"] for s in await storage.get_subscription_states(stream, None)
    ) == ["sub_a", "sub_b"]

    # Explicit broadcast: one scoped copy per stream run.
    signals = await emit(stream, "t", {}, storage=storage, broadcast=True)
    assert sorted(s.stream_run_id for s in signals) == ["A", "B"]
    assert sorted(seen) == [("sub_a", "A"), ("sub_b", "B")]


@pytest.mark.asyncio
async def test_stream_run_owner_is_claimed_once(storage):
    import asyncio

    stream = f"owned_{uuid.uuid4().hex[:8]}"
    for step in ("one", "two"):
        await storage.register_stream_subscription(
            stream, f"stream_step_{step}_R", ["t"], stream_run_id="R"
        )

    # Concurrent claimers: exactly one wins, and every claimer sees it.
    owners = await asyncio.gather(
        *(storage.set_stream_parent_run_id(stream, "R", f"run_{i}") for i in range(8))
    )
    assert len(set(owners)) == 1
    winner = owners[0]
    assert await storage.get_stream_parent_run_id(stream, "R") == winner

    # A later claim or hook link by another run does not reassign the owner.
    assert await storage.set_stream_parent_run_id(stream, "R", "run_late") == winner
    await storage.set_stream_parent_link(stream, "R", "run_late", "tok_late")
    assert await storage.get_stream_parent_link(stream, "R") in (None, (winner, None))
    await storage.set_stream_parent_link(stream, "R", winner, "tok_owner")
    assert await storage.get_stream_parent_link(stream, "R") == (winner, "tok_owner")

    # Re-registering a subscription never moves it to another stream run.
    await storage.register_stream_subscription(
        stream, "stream_step_one_R", ["t"], stream_run_id="OTHER"
    )
    states = await storage.get_subscription_states(stream, "R")
    assert sorted(s["step_run_id"] for s in states) == [
        "stream_step_one_R",
        "stream_step_two_R",
    ]


@pytest.mark.asyncio
async def test_late_subscription_inherits_the_owner(storage):
    """A subscription added to an owned stream run (registry fallback for a
    newly deployed step) belongs to the same owner, so a later claim by
    another run cannot split ownership."""
    stream = f"late_owner_{uuid.uuid4().hex[:8]}"
    await storage.register_stream_subscription(stream, "step_original", ["start"], "R")
    assert await storage.set_stream_parent_run_id(stream, "R", "run_owner") == "run_owner"
    await storage.set_stream_parent_link(stream, "R", "run_owner", "token_owner")

    await storage.register_stream_subscription(stream, "step_added_later", ["new"], "R")
    assert await storage.set_stream_parent_run_id(stream, "R", "run_contender") == "run_owner"
    await storage.set_stream_parent_link(stream, "R", "run_contender", "token_contender")

    async with (await storage._get_pool()).acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT parent_run_id, parent_hook_token FROM stream_subscriptions "
            "WHERE stream_id = $1 AND stream_run_id = 'R'",
            stream,
        )
    assert {(r["parent_run_id"], r["parent_hook_token"]) for r in rows} == {
        ("run_owner", "token_owner")
    }


@pytest.mark.asyncio
async def test_concurrent_creators_create_one_owned_stream_run(storage):
    import asyncio

    stream = f"create_{uuid.uuid4().hex[:8]}"
    subs = [("stream_step_a_R", ["t"]), ("stream_step_b_R", ["u"])]

    results = await asyncio.gather(
        *(storage.create_stream_run(stream, "R", f"run_{i}", subs) for i in range(8))
    )

    creators = [owner for owner, created in results if created]
    assert len(creators) == 1
    assert {owner for owner, _ in results} == set(creators)
    states = await storage.get_subscription_states(stream, "R")
    assert sorted(s["step_run_id"] for s in states) == ["stream_step_a_R", "stream_step_b_R"]
    assert await storage.get_stream_parent_run_id(stream, "R") == creators[0]


@pytest.mark.asyncio
async def test_reregistering_never_touches_another_runs_subscription(storage):
    stream = f"collide_{uuid.uuid4().hex[:8]}"
    await storage.register_stream_subscription(stream, "shared_id", ["t"], "prod")
    await storage.update_subscription_status(stream, "shared_id", "running")

    await storage.register_stream_subscription(stream, "shared_id", ["x"], "blue_prod")

    [row] = await storage.get_subscription_states(stream, "prod")
    assert (row["status"], row["stream_run_id"]) == ("running", "prod")
    assert await storage.get_subscription_states(stream, "blue_prod") == []
