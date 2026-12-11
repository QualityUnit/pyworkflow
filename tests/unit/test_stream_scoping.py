"""Stream-run scoping of signal delivery.

Each ``stream_run_id`` is an isolation boundary: a signal scoped to one stream
run must only ever reach subscriptions of that same stream run. Signals with
no scope reach only unscoped subscriptions, and fan-out across stream runs
requires an explicit ``emit(..., broadcast=True)``.
"""

import pytest

from pyworkflow import configure, reset_config, start, workflow
from pyworkflow.context import get_context
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.streams import (
    StreamConsumer,
    emit,
    get_current_signal,
    poll_inbox,
    run_stream_workflow,
    stream_step,
    stream_workflow,
)
from pyworkflow.streams.checkpoint import reset_checkpoint_backend
from pyworkflow.streams.context import get_stream_run_id
from pyworkflow.streams.dispatcher import _drain_pending_signals_for_step, dispatch_signal
from pyworkflow.streams.registry import clear_stream_registry
from pyworkflow.streams.signal import Signal


@pytest.fixture
def storage():
    return InMemoryStorageBackend()


@pytest.fixture(autouse=True)
def clean_state():
    clear_stream_registry()
    reset_checkpoint_backend()
    reset_config()
    yield
    clear_stream_registry()
    reset_checkpoint_backend()
    reset_config()


def _received_by(seen: list[tuple[str, dict]]) -> dict[str, list]:
    out: dict[str, list] = {}
    for step_run_id, payload in seen:
        out.setdefault(step_run_id, []).append(payload)
    return out


# ---------------------------------------------------------------------------
# Documented pattern: emit() from the @stream_workflow body
# ---------------------------------------------------------------------------


class TestStreamBodyScoping:
    @pytest.mark.asyncio
    async def test_two_tenants_only_receive_their_own_body_signal(self, storage):
        """Two stream runs of the same stream workflow, each emitting from the
        body without an explicit stream_run_id, must stay isolated."""
        seen: list[tuple[str, dict]] = []
        tenant: dict[str, str] = {}

        @stream_workflow(name="agent_comms")
        async def agent_comms():
            await emit("agent_comms", "task.assigned", {"tenant": tenant["id"]})

        @stream_step(stream="agent_comms", signals=["task.assigned"])
        async def worker():
            from pyworkflow.streams.context import _current_step_run_id

            sig = await get_current_signal()
            if sig is None:
                return
            seen.append((_current_step_run_id.get(), sig.payload))

        @workflow(name="run_agent_scoping")
        async def run_agent(run_id: str):
            tenant["id"] = run_id
            result = await run_stream_workflow(agent_comms, stream_run_id=run_id)
            return result.step_states

        configure(storage=storage, default_durable=True)
        await start(run_agent, "tenantA", durable=True, storage=storage)
        await start(run_agent, "tenantB", durable=True, storage=storage)

        received = _received_by(seen)
        assert received == {
            "stream_step_worker_tenantA": [{"tenant": "tenantA"}],
            "stream_step_worker_tenantB": [{"tenant": "tenantB"}],
        }

        # The persisted signals carry the scope of the run that emitted them.
        rows = await storage.get_signals("agent_comms")
        assert sorted(r["stream_run_id"] for r in rows) == ["tenantA", "tenantB"]

    @pytest.mark.asyncio
    async def test_init_and_body_run_with_stream_run_context(self, storage):
        observed: dict[str, str | None] = {}

        @stream_workflow(name="ctx_stream")
        async def ctx_stream():
            observed["body"] = get_stream_run_id()

        @stream_step(stream="ctx_stream", signals=["noop"])
        async def idle():
            pass

        async def init():
            observed["init"] = get_stream_run_id()

        @workflow(name="ctx_parent")
        async def parent():
            # Parent context itself must not leak a stream scope afterwards.
            await run_stream_workflow(ctx_stream, stream_run_id="run-ctx", init=init)

        configure(storage=storage, default_durable=True)
        await start(parent, durable=True, storage=storage)

        assert observed == {"init": "run-ctx", "body": "run-ctx"}
        assert get_stream_run_id() is None


# ---------------------------------------------------------------------------
# on_signal callbacks
# ---------------------------------------------------------------------------


class TestOnSignalScoping:
    @pytest.mark.asyncio
    async def test_emit_from_on_signal_stays_in_its_stream_run(self, storage):
        relayed: list[tuple[str, str | None]] = []

        async def relay(signal, ctx):
            # No explicit stream_run_id: must inherit the subscription's scope.
            await emit("relay", "pong", {"from": ctx.run_id}, storage=storage)

        @stream_step(stream="relay", signals=["ping"], on_signal=relay)
        async def pinger():
            pass

        async def record(signal, ctx):
            relayed.append((ctx.run_id, signal.stream_run_id))

        @stream_step(stream="relay", signals=["pong"], on_signal=record)
        async def ponger():
            pass

        for run in ("A", "B"):
            await storage.register_stream_subscription(
                "relay", f"stream_step_pinger_{run}", ["ping"], stream_run_id=run
            )
            await storage.register_stream_subscription(
                "relay", f"stream_step_ponger_{run}", ["pong"], stream_run_id=run
            )

        await emit("relay", "ping", {}, storage=storage, stream_run_id="A")

        assert relayed == [("stream_step_ponger_A", "A")]


# ---------------------------------------------------------------------------
# Unscoped emits and explicit broadcast
# ---------------------------------------------------------------------------


class TestUnscopedAndBroadcast:
    async def _register_three(self, storage):
        seen: list[tuple[str, str | None]] = []

        async def on_signal(signal, ctx):
            seen.append((ctx.run_id, signal.stream_run_id))

        @stream_step(stream="s", signals=["t"], on_signal=on_signal)
        async def listener():
            pass

        await storage.register_stream_subscription(
            "s", "stream_step_listener_A", ["t"], stream_run_id="A"
        )
        await storage.register_stream_subscription(
            "s", "stream_step_listener_B", ["t"], stream_run_id="B"
        )
        await storage.register_stream_subscription("s", "stream_step_listener_global", ["t"])
        return seen

    @pytest.mark.asyncio
    async def test_unscoped_emit_only_reaches_unscoped_subscriptions(self, storage):
        seen = await self._register_three(storage)

        sig = await emit("s", "t", {"x": 1}, storage=storage)

        assert sig.stream_run_id is None
        assert seen == [("stream_step_listener_global", None)]

    @pytest.mark.asyncio
    async def test_scoped_emit_does_not_reach_unscoped_or_other_runs(self, storage):
        seen = await self._register_three(storage)

        await emit("s", "t", {"x": 1}, storage=storage, stream_run_id="B")

        assert seen == [("stream_step_listener_B", "B")]

    @pytest.mark.asyncio
    async def test_explicit_broadcast_reaches_every_stream_run(self, storage):
        seen = await self._register_three(storage)

        signals = await emit("s", "t", {"x": 1}, storage=storage, broadcast=True)

        assert isinstance(signals, list)
        assert sorted(s.stream_run_id or "" for s in signals) == ["", "A", "B"]
        # Each copy is delivered only within its own scope.
        assert sorted(seen, key=lambda r: r[0]) == [
            ("stream_step_listener_A", "A"),
            ("stream_step_listener_B", "B"),
            ("stream_step_listener_global", None),
        ]

    @pytest.mark.asyncio
    async def test_broadcast_skips_finished_stream_runs(self, storage):
        seen = await self._register_three(storage)
        await storage.update_subscription_status("s", "stream_step_listener_A", "terminated")

        signals = await emit("s", "t", {}, storage=storage, broadcast=True)

        assert sorted(s.stream_run_id or "" for s in signals) == ["", "B"]
        assert ("stream_step_listener_A", "A") not in seen

    @pytest.mark.asyncio
    async def test_broadcast_with_explicit_stream_run_id_is_rejected(self, storage):
        with pytest.raises(ValueError, match="broadcast"):
            await emit("s", "t", {}, storage=storage, stream_run_id="A", broadcast=True)

    @pytest.mark.asyncio
    async def test_legacy_none_sentinel_is_treated_as_unscoped(self, storage):
        """Postgres stores unscoped signals with a ``__none__`` placeholder;
        re-dispatching such a row must not reach scoped subscriptions."""
        seen = await self._register_three(storage)

        await dispatch_signal(
            Signal(
                signal_id="sig_legacy", stream_id="s", signal_type="t", stream_run_id="__none__"
            ),
            storage,
        )

        assert seen == [("stream_step_listener_global", None)]

    @pytest.mark.asyncio
    async def test_unscoped_signal_does_not_auto_register_into_scoped_runs(self, storage):
        """With only scoped subscriptions present, an unscoped signal is not
        delivered to any of them."""
        seen: list[str] = []

        async def on_signal(signal, ctx):
            seen.append(ctx.run_id)

        @stream_step(stream="s2", signals=["t"], on_signal=on_signal)
        async def only_scoped():
            pass

        await storage.register_stream_subscription(
            "s2", "stream_step_only_scoped_A", ["t"], stream_run_id="A"
        )

        await emit("s2", "t", {}, storage=storage)

        assert "stream_step_only_scoped_A" not in seen


# ---------------------------------------------------------------------------
# Redelivery paths keep their scope
# ---------------------------------------------------------------------------


class TestRedeliveryScoping:
    @pytest.mark.asyncio
    async def test_drain_only_redelivers_signals_of_the_same_stream_run(self, storage):
        seen: list[tuple[str, str | None]] = []

        async def on_signal(signal, ctx):
            seen.append((ctx.run_id, signal.stream_run_id))

        @stream_step(stream="d", signals=["t"], on_signal=on_signal)
        async def drainer():
            pass

        await storage.register_stream_subscription(
            "d", "stream_step_drainer_A", ["t"], stream_run_id="A"
        )
        await storage.register_stream_subscription(
            "d", "stream_step_drainer_B", ["t"], stream_run_id="B"
        )
        # Signals persisted while A was busy (never dispatched/acknowledged).
        for sid, scope in (("sig_a", "A"), ("sig_b", "B"), ("sig_none", None)):
            await storage.publish_signal(sid, "d", "t", {"id": sid}, stream_run_id=scope)

        # Drain is driven with the *subscription's* scope; even the legacy
        # call shape with no scope must not fan the backlog out.
        await _drain_pending_signals_for_step("d", "stream_step_drainer_A", "A", storage)
        assert seen == [("stream_step_drainer_A", "A")]

        seen.clear()
        await _drain_pending_signals_for_step("d", "stream_step_drainer_A", None, storage)
        assert seen == []

    @pytest.mark.asyncio
    async def test_consumer_redelivery_preserves_stream_run_id(self, storage):
        seen: list[tuple[str, str | None]] = []

        async def on_signal(signal, ctx):
            seen.append((ctx.run_id, signal.stream_run_id))

        @stream_step(stream="c", signals=["t"], on_signal=on_signal)
        async def consumer_step():
            pass

        await storage.create_stream("c")
        await storage.register_stream_subscription(
            "c", "stream_step_consumer_step_A", ["t"], stream_run_id="A"
        )
        await storage.register_stream_subscription(
            "c", "stream_step_consumer_step_B", ["t"], stream_run_id="B"
        )
        await storage.publish_signal("sig_b", "c", "t", {"secret": "B"}, stream_run_id="B")

        await StreamConsumer(storage)._process_pending_signals()

        assert seen == [("stream_step_consumer_step_B", "B")]

    @pytest.mark.asyncio
    async def test_poll_inbox_without_scope_ignores_scoped_signals(self, storage):
        from pyworkflow.streams.context import (
            reset_stream_step_context,
            set_stream_step_context,
        )

        await storage.register_stream_subscription("p", "stream_step_p_global", ["t"])
        await storage.publish_signal("sig_a", "p", "t", {"secret": "A"}, stream_run_id="A")
        await storage.publish_signal("sig_n", "p", "t", {"ok": True}, stream_run_id=None)

        tokens = set_stream_step_context(
            step_run_id="stream_step_p_global", stream_id="p", storage=storage
        )
        try:
            inbox = await poll_inbox()
        finally:
            reset_stream_step_context(tokens)

        assert [s.signal_id for s in inbox] == ["sig_n"]


# ---------------------------------------------------------------------------
# Receiving step identity
# ---------------------------------------------------------------------------


class TestReceivingStepIdentity:
    @pytest.mark.asyncio
    async def test_step_does_not_adopt_emitters_run_id(self, storage):
        observed: dict[str, str] = {}

        @stream_step(stream="ident", signals=["t"])
        async def target():
            observed["run_id"] = get_context().run_id
            observed["stream_run_id"] = get_stream_run_id()

        await storage.register_stream_subscription(
            "ident", "stream_step_target_B", ["t"], stream_run_id="B"
        )

        # A signal explicitly targeted at run B by some other workflow run.
        await dispatch_signal(
            Signal(
                signal_id="sig_x",
                stream_id="ident",
                signal_type="t",
                stream_run_id="B",
                source_run_id="run_of_tenant_A",
            ),
            storage,
        )

        assert observed["run_id"] != "run_of_tenant_A"
        assert observed["run_id"] == "stream_step_target_B"
        assert observed["stream_run_id"] == "B"

    @pytest.mark.asyncio
    async def test_step_runs_as_owner_of_its_stream_run(self, storage):
        observed: list[tuple[str, str]] = []

        @stream_workflow(name="owned")
        async def owned():
            await emit("owned", "go", {})

        @stream_step(stream="owned", signals=["go"])
        async def owned_worker():
            sig = await get_current_signal()
            if sig is None:
                return
            observed.append((get_context().run_id, sig.stream_run_id))

        @workflow(name="owner_parent")
        async def owner_parent(stream_run_id: str):
            await run_stream_workflow(owned, stream_run_id=stream_run_id)

        configure(storage=storage, default_durable=True)
        run_a = await start(owner_parent, "SA", durable=True, storage=storage)
        run_b = await start(owner_parent, "SB", durable=True, storage=storage)

        assert observed == [(run_a, "SA"), (run_b, "SB")]

        # An explicitly targeted signal from an unrelated emitter still runs
        # the step as the owner of SB, not as the emitter.
        observed.clear()
        await dispatch_signal(
            Signal(
                signal_id="sig_y",
                stream_id="owned",
                signal_type="go",
                stream_run_id="SB",
                source_run_id=run_a,
            ),
            storage,
        )
        assert observed == [(run_b, "SB")]


# ---------------------------------------------------------------------------
# Scope fixed at schedule time, full receiving context, ownership
# ---------------------------------------------------------------------------


class TestScheduledSignalScope:
    @pytest.mark.asyncio
    async def test_scheduled_delivery_does_not_pick_up_ambient_scope(self, storage):
        from datetime import UTC, datetime

        from pyworkflow.streams.context import reset_stream_run_id, set_stream_run_id

        seen = await TestUnscopedAndBroadcast()._register_three(storage)
        await storage.schedule_signal(
            stream_id="s",
            signal_type="t",
            payload={},
            due_at=datetime.now(UTC),
            stream_run_id=None,
        )

        # The consumer happens to run inside stream run B; the stored
        # (unscoped) scope must still win.
        token = set_stream_run_id("B")
        try:
            await StreamConsumer(storage)._process_scheduled_signals()
        finally:
            reset_stream_run_id(token)

        assert seen == [("stream_step_listener_global", None)]


class TestOnSignalContext:
    @pytest.mark.asyncio
    async def test_on_signal_runs_in_receiving_step_context_only(self, storage):
        from pyworkflow.streams.context import (
            _current_step_run_id,
            _current_stream_id,
            _post_return_state,
            reset_stream_step_context,
            set_stream_step_context,
            terminate,
        )

        observed: dict = {}

        async def on_signal(signal, ctx):
            current = await get_current_signal()
            observed["signal_id"] = current.signal_id if current else None
            observed["step_run_id"] = _current_step_run_id.get()
            observed["stream_id"] = _current_stream_id.get()
            observed["stream_run_id"] = get_stream_run_id()
            # Lifecycle-only state written here must not reach the caller.
            await terminate()

        @stream_step(stream="recv", signals=["t"], on_signal=on_signal)
        async def receiver():
            pass

        await storage.register_stream_subscription(
            "recv", "stream_step_receiver_B", ["t"], stream_run_id="B"
        )

        # Dispatch from inside another step's lifecycle (stream run A).
        outer_signal = Signal(signal_id="outer", stream_id="other", signal_type="x")
        tokens = set_stream_step_context(
            step_run_id="stream_step_caller_A",
            stream_id="other",
            signal=outer_signal,
            storage=storage,
            stream_run_id="A",
        )
        state_token = _post_return_state.set(None)
        try:
            await dispatch_signal(
                Signal(signal_id="sig_in", stream_id="recv", signal_type="t", stream_run_id="B"),
                storage,
            )
            assert _post_return_state.get() is None
            assert _current_step_run_id.get() == "stream_step_caller_A"
            assert get_stream_run_id() == "A"
            assert (await get_current_signal()) is outer_signal
        finally:
            _post_return_state.reset(state_token)
            reset_stream_step_context(tokens)

        assert observed == {
            "signal_id": "sig_in",
            "step_run_id": "stream_step_receiver_B",
            "stream_id": "recv",
            "stream_run_id": "B",
        }

    @pytest.mark.asyncio
    async def test_owner_is_looked_up_once_per_dispatch(self, storage):
        calls: list[str] = []
        original = storage.get_stream_parent_run_id

        async def counting(stream_id, stream_run_id):
            calls.append(stream_run_id)
            return await original(stream_id, stream_run_id)

        storage.get_stream_parent_run_id = counting

        async def on_signal(signal, ctx):
            pass

        @stream_step(stream="many", signals=["t"], on_signal=on_signal)
        async def one():
            pass

        @stream_step(stream="many", signals=["t"], on_signal=on_signal)
        async def two():
            pass

        await storage.register_stream_subscription("many", "stream_step_one_A", ["t"], "A")
        await storage.register_stream_subscription("many", "stream_step_two_A", ["t"], "A")

        await dispatch_signal(
            Signal(signal_id="sig", stream_id="many", signal_type="t", stream_run_id="A"),
            storage,
        )

        assert calls == ["A"]


class TestAutoRegistration:
    @pytest.mark.asyncio
    async def test_scoped_signal_does_not_create_an_unknown_stream_run(self, storage):
        seen: list[str] = []

        async def on_signal(signal, ctx):
            seen.append(ctx.run_id)

        @stream_step(stream="reg", signals=["t"], on_signal=on_signal)
        async def listener():
            pass

        await emit("reg", "t", {}, storage=storage, stream_run_id="ghost")

        assert seen == []
        assert await storage.get_subscription_states("reg", "ghost") == []

    @pytest.mark.asyncio
    async def test_scoped_signal_fills_in_a_missing_step_of_a_live_run(self, storage):
        seen: list[str] = []

        async def on_signal(signal, ctx):
            seen.append(ctx.run_id)

        @stream_step(stream="reg2", signals=["a"])
        async def existing():
            pass

        @stream_step(stream="reg2", signals=["b"], on_signal=on_signal)
        async def added_later():
            pass

        await storage.register_stream_subscription(
            "reg2", "stream_step_existing_L", ["a"], stream_run_id="L"
        )

        await emit("reg2", "b", {}, storage=storage, stream_run_id="L")

        assert seen == ["stream_step_added_later_L"]

    @pytest.mark.asyncio
    async def test_registry_fallback_does_not_reopen_a_completed_stream_run(self, storage):
        seen = []

        async def on_signal(signal, ctx):
            seen.append(ctx.run_id)

        @stream_step(stream="closed_scope", signals=["new"], on_signal=on_signal)
        async def added_later():
            pass

        await storage.register_stream_subscription("closed_scope", "step_done", ["old"], "R")
        await storage.update_subscription_status("closed_scope", "step_done", "terminated")

        await dispatch_signal(
            Signal(
                signal_id="sig_new", stream_id="closed_scope", signal_type="new", stream_run_id="R"
            ),
            storage,
        )

        assert seen == []
        states = await storage.get_subscription_states("closed_scope", "R")
        assert [s["status"] for s in states] == ["terminated"]

    @pytest.mark.asyncio
    async def test_registry_fallback_never_dispatches_to_another_runs_subscription(self, storage):
        """(step "relay_blue", run "prod") and (step "relay", run "blue_prod")
        produce the same subscription ID; the fallback for "blue_prod" must
        neither touch nor dispatch to the "prod" subscription."""
        seen = []

        async def on_signal(signal, ctx):
            seen.append((ctx.run_id, signal.stream_run_id))
            await ctx.terminate()

        @stream_step(stream="collision", signals=["second"], on_signal=on_signal)
        async def relay():
            pass

        await storage.register_stream_subscription(
            "collision", "stream_step_relay_blue_prod", ["first"], "prod"
        )
        await storage.register_stream_subscription(
            "collision", "stream_step_existing_blue_prod", ["other"], "blue_prod"
        )

        await dispatch_signal(
            Signal(
                signal_id="sig_second",
                stream_id="collision",
                signal_type="second",
                stream_run_id="blue_prod",
            ),
            storage,
        )

        [original] = await storage.get_subscription_states("collision", "prod")
        assert (original["status"], original["stream_run_id"], seen) == ("waiting", "prod", [])


class TestStreamRunOwnership:
    @pytest.mark.asyncio
    async def test_another_workflow_run_cannot_take_over_a_stream_run(self, storage):
        from pyworkflow.core.exceptions import FatalError
        from pyworkflow.storage.schemas import RunStatus

        @stream_workflow(name="owned_once")
        async def owned_once():
            pass

        @stream_step(stream="owned_once", signals=["go"])
        async def idle():
            pass

        @workflow(name="owned_once_parent")
        async def parent(stream_run_id: str):
            await run_stream_workflow(owned_once, stream_run_id=stream_run_id)

        configure(storage=storage, default_durable=True)
        owner = await start(parent, "shared", durable=True, storage=storage)
        assert await storage.get_stream_parent_run_id("owned_once", "shared") == owner

        with pytest.raises(FatalError, match="belongs to another workflow run"):
            await start(parent, "shared", durable=True, storage=storage)

        assert await storage.get_stream_parent_run_id("owned_once", "shared") == owner
        failed = [r for r in storage._runs.values() if r.status == RunStatus.FAILED]
        assert [r.run_id for r in failed] != [owner] and len(failed) == 1

    @pytest.mark.asyncio
    async def test_signal_during_startup_runs_under_the_owner(self, storage):
        """A signal that reaches the stream run as soon as it exists (here:
        from init, targeted explicitly like an external producer would) runs
        under the owning workflow run."""
        from pyworkflow.streams import terminate

        received_by = []

        @stream_workflow(name="startup_signal")
        async def channel():
            pass

        @stream_step(stream="startup_signal", signals=["go"])
        async def receiver():
            received_by.append(get_context().run_id)
            await terminate()

        @workflow(name="startup_signal_parent")
        async def parent():
            async def init():
                await emit("startup_signal", "go", {}, storage=storage, stream_run_id="R")

            await run_stream_workflow(channel, stream_run_id="R", init=init, storage=storage)

        configure(storage=storage, default_durable=True)
        run_id = await start(parent, durable=True, storage=storage)

        assert received_by == [run_id]

    @pytest.mark.asyncio
    async def test_only_the_creator_initializes_when_two_parents_start_together(
        self, storage, monkeypatch
    ):
        import asyncio

        from pyworkflow.core.exceptions import FatalError

        created = asyncio.Event()
        resume_creator = asyncio.Event()
        real_create = storage.create_stream_run
        initialized_by = []

        async def hold_after_create(*args, **kwargs):
            result = await real_create(*args, **kwargs)
            if result[1] and not created.is_set():
                created.set()
                await resume_creator.wait()
            return result

        monkeypatch.setattr(storage, "create_stream_run", hold_after_create)

        @stream_workflow(name="contended")
        async def channel():
            initialized_by.append(get_context().run_id)

        @stream_step(stream="contended", signals=["go"])
        async def receiver():
            pass

        @workflow(name="contended_parent")
        async def parent(role):
            await run_stream_workflow(channel, stream_run_id="R", storage=storage)

        async def run_parent(role):
            try:
                return await start(parent, role, durable=True, storage=storage)
            except FatalError:
                return None

        configure(storage=storage, default_durable=True)
        starter = asyncio.create_task(run_parent("starter"))
        await asyncio.wait_for(created.wait(), timeout=3)
        contender = await run_parent("contender")
        resume_creator.set()
        owner_run = await starter

        assert contender is None
        assert await storage.get_stream_parent_run_id("contended", "R") == owner_run
        assert initialized_by == [owner_run]

    @pytest.mark.asyncio
    async def test_ownership_check_fails_closed(self, storage, monkeypatch):
        """If ownership cannot be verified, a caller gets an error, never the
        stream run's results."""
        from pyworkflow.context import reset_context, set_context
        from pyworkflow.context.local import LocalContext

        @stream_workflow(name="closed_on_error")
        async def channel():
            pass

        await storage.register_stream_subscription("closed_on_error", "step_owner", ["t"], "R")
        await storage.set_stream_parent_run_id("closed_on_error", "R", "run_owner")
        await storage.update_subscription_status("closed_on_error", "step_owner", "terminated")

        async def unavailable(*_args):
            raise ConnectionError("owner lookup unavailable")

        monkeypatch.setattr(storage, "set_stream_parent_run_id", unavailable)
        token = set_context(LocalContext(run_id="run_other", workflow_name="p", storage=storage))
        try:
            with pytest.raises(ConnectionError):
                await run_stream_workflow(channel, stream_run_id="R", storage=storage)
        finally:
            reset_context(token)


class TestEmitTyping:
    @pytest.mark.asyncio
    async def test_broadcast_accepts_a_runtime_bool(self, storage):
        await TestUnscopedAndBroadcast()._register_three(storage)
        flag: bool = True
        result = await emit("s", "t", {}, storage=storage, broadcast=flag)
        assert isinstance(result, list)
