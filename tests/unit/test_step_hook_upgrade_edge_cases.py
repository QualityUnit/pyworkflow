"""
Edge cases of step-scoped step_hook() ids (#818) and of the legacy-id fallback
used for runs paused by older workers.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
from typing import Any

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
from pyworkflow.primitives.step_hook import (
    _find_hook_events,
    _legacy_hook_belongs_to_step,
    _legacy_step_hook_id,
    step_hook,
    step_hook_id,
)
from pyworkflow.serialization.encoder import serialize
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import RunStatus, WorkflowRun

RUN = "run_0123456789abcdef"

# =============================================================================
# Helpers
# =============================================================================


async def _new_storage(run_id: str = RUN) -> InMemoryStorageBackend:
    storage = InMemoryStorageBackend()
    await storage.create_run(
        WorkflowRun(run_id=run_id, workflow_name="wf", status=RunStatus.RUNNING)
    )
    return storage


@contextlib.asynccontextmanager
async def _in_step(storage, step_id: str, run_id: str = RUN, ctx: LocalContext | None = None):
    if ctx is None:
        ctx = LocalContext(
            run_id=run_id,
            workflow_name="wf",
            storage=storage,
            durable=True,
            event_log=await storage.get_events(run_id),
        )
    ctx_token = set_context(ctx)
    step_tokens = set_step_execution_context(
        f"{run_id}:{step_id}", storage, step_id=step_id, step_name=step_id
    )
    try:
        yield ctx
    finally:
        reset_step_execution_context(step_tokens)
        reset_context(ctx_token)


async def _suspend(storage, step_id: str, name: str = "approve", run_id: str = RUN) -> str:
    """Execute one step_hook() call in ``step_id``; return the hook id it suspended on."""
    async with _in_step(storage, step_id, run_id):
        with pytest.raises(SuspensionSignal) as exc:
            await step_hook(name)
    return exc.value.data["hook_id"]


async def _created(
    storage,
    hook_id: str,
    name: str = "approve",
    run_id: str = RUN,
    step_id: str | None = None,
) -> None:
    """Record HOOK_CREATED. New workers record the owning step; old ones did not."""
    event = create_hook_created_event(
        run_id=run_id, hook_id=hook_id, token=create_hook_token(run_id, hook_id), name=name
    )
    if step_id is not None:
        event.data["step_id"] = step_id
    await storage.record_event(event)


async def _received(storage, hook_id: str, payload: Any, run_id: str = RUN) -> None:
    await storage.record_event(
        create_hook_received_event(run_id=run_id, hook_id=hook_id, payload=serialize(payload))
    )


async def _step_suspended(storage, step_id: str, hook_id: str, run_id: str = RUN) -> None:
    await storage.record_event(
        create_step_suspended_event(
            run_id=run_id, step_id=step_id, step_name=step_id, hook_id=hook_id
        )
    )


async def _wf_suspended(storage, hook_id: str | None, step_id: str | None, reason: str) -> None:
    await storage.record_event(
        create_workflow_suspended_event(
            run_id=RUN, reason=reason, step_id=step_id, step_name=step_id, hook_id=hook_id
        )
    )


async def _old_inline_suspension(storage, step_id: str, hook_id: str, name: str = "approve"):
    """Events an old (187980a) worker writes when a step suspends inline
    (ONE_THREAD / force_local / local runtime) on a legacy hook."""
    await _created(storage, hook_id, name)
    await _wf_suspended(storage, hook_id, step_id, f"step_hook:{hook_id}")
    await _step_suspended(storage, step_id, hook_id)


async def _old_dispatched_suspension(storage, step_id: str, hook_id: str, name: str = "approve"):
    """Events an old worker writes when a dispatched step suspends (DISTRIBUTED):
    the workflow task's step_dispatch suspension names no hook; the step worker
    records STEP_SUSPENDED with the hook."""
    await _wf_suspended(storage, None, step_id, f"step_dispatch:{step_id}")
    await storage.record_event(
        create_step_started_event(
            run_id=RUN, step_id=step_id, step_name=step_id, args="[]", kwargs="{}"
        )
    )
    await _created(storage, hook_id, name)
    await _step_suspended(storage, step_id, hook_id)


# =============================================================================
# Id format
# =============================================================================

NAMES = ["a", "a_b", "a_1", "1", "a_0", "approve", "x_0123456789abcdef", "ab_cd_0", "_", "a__b"]
STEP_IDS = [
    "step_a_0123456789abcdef",
    "step_a_b_0123456789abcdef",
    "step_x_1",
    "step_x_1_2",
    "deadbeefdeadbeef",
    f"{RUN}:step_x_1",
    "",
]


class TestIdFormat:
    def test_new_ids_are_injective_over_names_steps_and_indexes(self):
        seen: dict[str, tuple] = {}
        for name, sid, idx in itertools.product(NAMES, STEP_IDS, range(12)):
            hid = step_hook_id(sid, name, idx)
            assert hid not in seen, (hid, seen.get(hid), (name, sid, idx))
            seen[hid] = (name, sid, idx)

    def test_legacy_ids_are_injective_over_names_and_indexes(self):
        seen: dict[str, tuple] = {}
        for name, idx in itertools.product(NAMES, range(12)):
            hid = _legacy_step_hook_id(name, idx)
            assert hid not in seen, (hid, seen.get(hid), (name, idx))
            seen[hid] = (name, idx)

    def test_new_id_keeps_name_prefix_and_index_suffix(self):
        for name in NAMES:
            hid = step_hook_id("step_s_1", name, 7)
            assert hid.startswith(f"step_hook_{name}_")
            assert hid.endswith("_7")

    def test_new_and_legacy_ids_only_collide_for_names_embedding_a_step_digest(self):
        """A legacy id equals a new-format id only if the hook NAME itself ends
        with ``_<16 hex>`` equal to the digest of a step id. Theoretical only:
        documented so that nobody shortens the digest."""
        digest = hashlib.sha256(b"step_s_1").hexdigest()[:16]
        assert _legacy_step_hook_id(f"approve_{digest}", 0) == step_hook_id(
            "step_s_1", "approve", 0
        )
        for name, idx in itertools.product(NAMES, range(5)):
            for sid in STEP_IDS:
                assert _legacy_step_hook_id(name, idx) != step_hook_id(sid, name, idx)

    def test_step_id_override_collisions_are_inherited(self):
        """Pre-existing: @step id overrides are ``step_{name}_{override}``, so two
        different steps can share a step id (name 'a' + override 'b_c' vs name
        'a_b' + override 'c'). Hook ids are derived from the step id, so such
        steps share hook ids too - same as they share STEP_COMPLETED."""
        from pyworkflow.core.step import _get_or_generate_step_id

        s1 = _get_or_generate_step_id("a", (), {}, "b_c")
        s2 = _get_or_generate_step_id("a_b", (), {}, "c")
        assert s1 == s2
        assert step_hook_id(s1, "approve", 0) == step_hook_id(s2, "approve", 0)


# =============================================================================
# Names / step ids with underscores, digits, hex
# =============================================================================


class TestAwkwardNamesAndStepIds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["a_1", "approve_0", "x_0123456789abcdef", "1", "ab_cd_0"])
    async def test_two_steps_same_awkward_name_get_their_own_answers(self, name):
        storage = await _new_storage()
        h1 = await _suspend(storage, "step_a_1", name)
        h2 = await _suspend(storage, "step_a_1_2", name)
        assert h1 != h2
        await _received(storage, h1, "for-a")
        async with _in_step(storage, "step_a_1"):
            assert await step_hook(name) == "for-a"
        async with _in_step(storage, "step_a_1_2"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook(name)
        assert exc.value.data["hook_id"] == h2

    @pytest.mark.asyncio
    async def test_name_with_index_like_suffix_does_not_reach_other_names_legacy_hook(self):
        """Legacy ``step_hook_a_1_0`` (name 'a_1', call 0) must not be picked up
        by name 'a' (legacy ``step_hook_a_<n>``) nor by name 'a_1_0'."""
        storage = await _new_storage()
        await _old_inline_suspension(storage, "step_s_1", "step_hook_a_1_0", "a_1")
        await _received(storage, "step_hook_a_1_0", "legacy-a_1")
        for name in ("a", "a_1_0"):
            assert await _suspend(storage, "step_s_1", name) != "step_hook_a_1_0"
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("a_1") == "legacy-a_1"

    @pytest.mark.asyncio
    async def test_legacy_owner_with_hex_and_digit_step_ids(self):
        storage = await _new_storage()
        sid = "step_deadbeef_0123456789abcdef"
        await _old_dispatched_suspension(storage, sid, "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "ok")
        async with _in_step(storage, sid):
            assert await step_hook("approve") == "ok"
        # A step id that is a prefix / extension of it is a different step.
        for other in ("step_deadbeef_0123456789abcde", sid + "0", sid + "_0"):
            assert await _suspend(storage, other) != "step_hook_approve_0"


# =============================================================================
# run_id prefix handling in _legacy_hook_belongs_to_step
# =============================================================================


def _ev(etype: EventType, **data) -> Any:
    from pyworkflow.engine.events import Event

    return Event(run_id=RUN, type=etype, data=data)


class TestRunIdPrefix:
    HID = "step_hook_approve_0"

    def test_composite_owner_from_pre_550_workers_is_stripped(self):
        events = [_ev(EventType.STEP_SUSPENDED, step_id=f"{RUN}:step_s_1", hook_id=self.HID)]
        assert _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_composite_and_plain_records_of_one_step_agree(self):
        events = [
            _ev(EventType.WORKFLOW_SUSPENDED, step_id="step_s_1", hook_id=self.HID),
            _ev(EventType.STEP_SUSPENDED, step_id=f"{RUN}:step_s_1", hook_id=self.HID),
        ]
        assert _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_prefix_of_another_run_is_not_stripped(self):
        events = [_ev(EventType.STEP_SUSPENDED, step_id="run_other:step_s_1", hook_id=self.HID)]
        assert not _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_run_id_that_is_a_prefix_of_the_real_run_id(self):
        """``run_01:`` must not be stripped for run ``run_0123...`` (needs the colon)."""
        events = [_ev(EventType.STEP_SUSPENDED, step_id="run_01:step_s_1", hook_id=self.HID)]
        assert not _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")
        assert _legacy_hook_belongs_to_step(events, "run_01", self.HID, "step_s_1")

    def test_bare_prefix_owner_is_not_this_step(self):
        events = [_ev(EventType.STEP_SUSPENDED, step_id=f"{RUN}:", hook_id=self.HID)]
        assert not _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_only_one_prefix_is_stripped(self):
        events = [_ev(EventType.STEP_SUSPENDED, step_id=f"{RUN}:{RUN}:step_s_1", hook_id=self.HID)]
        assert not _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")
        assert _legacy_hook_belongs_to_step(events, RUN, self.HID, f"{RUN}:step_s_1")

    @pytest.mark.asyncio
    async def test_step_hook_strips_prefix_when_step_id_not_plumbed(self):
        """Callers that set only the composite step_run_id (no step_id) get the
        same hook id as callers that plumb the step id."""
        storage = await _new_storage()
        ctx = LocalContext(run_id=RUN, workflow_name="wf", storage=storage, durable=True)
        token = set_context(ctx)
        st = set_step_execution_context(f"{RUN}:step_s_1", storage)
        try:
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        finally:
            reset_step_execution_context(st)
            reset_context(token)
        assert exc.value.data["hook_id"] == step_hook_id("step_s_1", "approve", 0)
        assert exc.value.data["step_id"] == "step_s_1"


# =============================================================================
# Events written by other code paths
# =============================================================================


class TestForeignEvents:
    HID = "step_hook_approve_0"

    def test_workflow_level_hook_suspension_is_not_an_owner(self):
        events = [
            _ev(EventType.WORKFLOW_SUSPENDED, reason="hook", hook_id=self.HID),
            _ev(EventType.STEP_SUSPENDED, step_id="step_s_1", hook_id=self.HID),
        ]
        assert _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_step_dispatch_suspension_without_hook_is_ignored(self):
        events = [
            _ev(EventType.WORKFLOW_SUSPENDED, reason="step_dispatch:step_t_1", step_id="step_t_1"),
            _ev(EventType.STEP_SUSPENDED, step_id="step_s_1", hook_id=self.HID),
        ]
        assert _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_other_event_types_naming_the_hook_and_another_step_are_ignored(self):
        events = [
            _ev(EventType.STEP_SUSPENDED, step_id="step_s_1", hook_id=self.HID),
            _ev(EventType.HOOK_CREATED, step_id="step_t_1", hook_id=self.HID),
            _ev(EventType.STEP_COMPLETED, step_id="step_t_1", hook_id=self.HID),
            _ev(EventType.HOOK_EXPIRED, step_id="step_t_1", hook_id=self.HID),
        ]
        assert _legacy_hook_belongs_to_step(events, RUN, self.HID, "step_s_1")

    def test_workflow_level_hook_ids_never_match_step_hook_ids(self):
        """Workflow-level hook() ids are ``hook_{name}_{n}``: no workflow hook can
        produce a legacy or new step hook id, whatever its name."""
        for name, n in itertools.product(["step_hook_approve", "approve", "step"], range(3)):
            wf_hid = f"hook_{name}_{n}"
            assert not wf_hid.startswith("step_hook_")

    def test_find_hook_events_ignores_non_hook_events_with_the_id(self):
        events = [
            _ev(EventType.WORKFLOW_SUSPENDED, hook_id=self.HID),
            _ev(EventType.HOOK_CREATED, hook_id=self.HID),
            _ev(EventType.STEP_SUSPENDED, hook_id=self.HID),
            _ev(EventType.HOOK_EXPIRED, hook_id=self.HID),
        ]
        received, created = _find_hook_events(events, self.HID, None)
        assert received is None and created is events[1]

    @pytest.mark.asyncio
    async def test_child_run_events_do_not_leak_into_parent(self):
        """Same step id in parent and child runs: each only sees its own log."""
        storage = await _new_storage()
        child = "run_child_1"
        await storage.create_run(
            WorkflowRun(run_id=child, workflow_name="wf", status=RunStatus.RUNNING)
        )
        hc = await _suspend(storage, "step_s_1", run_id=child)
        await _received(storage, hc, "child-answer", run_id=child)
        hp = await _suspend(storage, "step_s_1")
        assert hp == hc  # same id string, different run: tokens differ by run id
        async with _in_step(storage, "step_s_1", run_id=child):
            assert await step_hook("approve") == "child-answer"
        assert await _suspend(storage, "step_s_1") == hp  # parent still waiting


# =============================================================================
# HOOK_CREATED / HOOK_RECEIVED ordering
# =============================================================================


class TestCreatedReceivedOrdering:
    @pytest.mark.asyncio
    async def test_duplicate_hook_created_answer_between_them_counts(self):
        storage = await _new_storage()
        hid = step_hook_id("step_s_1", "approve", 0)
        await _created(storage, hid, step_id="step_s_1")
        await _received(storage, hid, "first")
        await _created(storage, hid, step_id="step_s_1")  # e.g. a racing re-execution
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("approve") == "first"

    @pytest.mark.asyncio
    async def test_duplicate_hook_created_then_answer(self):
        storage = await _new_storage()
        hid = step_hook_id("step_s_1", "approve", 0)
        await _created(storage, hid, step_id="step_s_1")
        await _created(storage, hid, step_id="step_s_1")
        await _received(storage, hid, "x")
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("approve") == "x"

    @pytest.mark.asyncio
    async def test_two_answers_last_one_wins(self):
        """Documented: resume_hook refuses a second answer, but if two were
        recorded (race), the later one is returned (same as before the fix)."""
        storage = await _new_storage()
        hid = step_hook_id("step_s_1", "approve", 0)
        await _created(storage, hid, step_id="step_s_1")
        await _received(storage, hid, "a1")
        await _received(storage, hid, "a2")
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("approve") == "a2"

    @pytest.mark.asyncio
    async def test_received_without_created_is_ignored_and_hook_is_created(self):
        storage = await _new_storage()
        hid = step_hook_id("step_s_1", "approve", 0)
        await _received(storage, hid, "orphan")
        assert await _suspend(storage, "step_s_1") == hid
        created = [e for e in await storage.get_events(RUN) if e.type == EventType.HOOK_CREATED]
        assert len(created) == 1

    @pytest.mark.asyncio
    async def test_received_before_created_is_ignored_even_after_creation(self):
        storage = await _new_storage()
        hid = step_hook_id("step_s_1", "approve", 0)
        await _received(storage, hid, "early")
        await _created(storage, hid, step_id="step_s_1")
        assert await _suspend(storage, "step_s_1") == hid
        await _received(storage, hid, "late")
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("approve") == "late"

    @pytest.mark.asyncio
    async def test_legacy_received_before_legacy_created_is_ignored(self):
        storage = await _new_storage()
        await _received(storage, "step_hook_approve_0", "early")
        await _old_inline_suspension(storage, "step_s_1", "step_hook_approve_0")
        # Pending legacy hook owned by this step: re-suspend on it.
        assert await _suspend(storage, "step_s_1") == "step_hook_approve_0"

    @pytest.mark.asyncio
    async def test_legacy_received_without_legacy_created(self):
        """Legacy answer with no HOOK_CREATED: fallback not taken, new hook made."""
        storage = await _new_storage()
        await _wf_suspended(storage, "step_hook_approve_0", "step_s_1", "step_hook:x")
        await _received(storage, "step_hook_approve_0", "x")
        assert await _suspend(storage, "step_s_1") == step_hook_id("step_s_1", "approve", 0)


# =============================================================================
# Legacy ownership: what the old workers actually wrote
# =============================================================================


class TestLegacyOwnership:
    @pytest.mark.asyncio
    async def test_dispatched_suspension_binds_hook_via_step_suspended_only(self):
        storage = await _new_storage()
        await _old_dispatched_suspension(storage, "step_s_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "ok")
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("approve") == "ok"

    @pytest.mark.asyncio
    async def test_one_thread_second_round_bound_by_workflow_suspended_only(self):
        """ONE_THREAD records no STEP_STARTED, so the per-start STEP_SUSPENDED
        dedup drops the 2nd round's STEP_SUSPENDED; WORKFLOW_SUSPENDED (inline
        path) still carries step and hook ids, which is enough."""
        storage = await _new_storage()
        await _old_inline_suspension(storage, "step_s_1", "step_hook_q_0", "q")
        await _received(storage, "step_hook_q_0", "r0")
        await _created(storage, "step_hook_q_1", "q")
        await _wf_suspended(storage, "step_hook_q_1", "step_s_1", "step_hook:step_hook_q_1")
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("q") == "r0"
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("q")
        assert exc.value.data["hook_id"] == "step_hook_q_1"

    @pytest.mark.asyncio
    async def test_hook_created_but_suspension_never_recorded(self):
        """Old worker died between HOOK_CREATED (prompt sent) and recording the
        suspension: the legacy hook is not attributed; the step makes a new hook
        (duplicate prompt; the first prompt's answer is ignored). Safe."""
        storage = await _new_storage()
        await _created(storage, "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "lost")
        assert await _suspend(storage, "step_s_1") == step_hook_id("step_s_1", "approve", 0)

    @pytest.mark.asyncio
    async def test_two_steps_paused_on_one_legacy_hook(self):
        """Old DISTRIBUTED gather: both dispatched steps computed
        step_hook_approve_0; one prompt, both suspended on it. After the upgrade
        neither gets the shared answer; each creates its own hook."""
        storage = await _new_storage()
        await _old_dispatched_suspension(storage, "step_a_1", "step_hook_approve_0")
        await _wf_suspended(storage, None, "step_b_1", "step_dispatch:step_b_1")
        await _step_suspended(storage, "step_b_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "shared")
        ha = await _suspend(storage, "step_a_1")
        hb = await _suspend(storage, "step_b_1")
        assert {ha, hb} == {
            step_hook_id("step_a_1", "approve", 0),
            step_hook_id("step_b_1", "approve", 0),
        }

    @pytest.mark.asyncio
    async def test_legacy_hook_expired_on_timeout_return(self):
        from datetime import UTC, datetime, timedelta

        from pyworkflow.primitives.step_hook import STEP_HOOK_TIMEOUT

        storage = await _new_storage()
        ev = create_hook_created_event(
            run_id=RUN,
            hook_id="step_hook_t_0",
            token=create_hook_token(RUN, "step_hook_t_0"),
            name="t",
            timeout_seconds=1,
        )
        ev.data["expires_at"] = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        await storage.record_event(ev)
        await _wf_suspended(storage, "step_hook_t_0", "step_s_1", "step_hook:step_hook_t_0")
        async with _in_step(storage, "step_s_1"):
            assert await step_hook("t", on_timeout="return") is STEP_HOOK_TIMEOUT
        types = [(e.type, e.data.get("hook_id")) for e in await storage.get_events(RUN)]
        assert (EventType.HOOK_EXPIRED, "step_hook_t_0") in types


# =============================================================================
# Old counter offsets (ONE_THREAD / force_local / local runtime)
#
# Before the fix, inline steps shared one counter per workflow pass, so a step
# that ran after another step_hook() caller in the same pass got legacy index
# offset by the earlier calls (e.g. step_hook_approve_1 for its first call).
# The fallback maps new index i -> legacy name_i, which is wrong for such runs.
# =============================================================================


class TestOldCounterOffset:
    @pytest.mark.asyncio
    async def test_pending_offset_legacy_hook_is_resumed(self):
        storage = await _new_storage()
        # Pass 1: small suspends on approve_0; answered. Pass 2: small re-runs
        # (counter -> 1), large's first call gets approve_1 and suspends.
        await _old_inline_suspension(storage, "step_small_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "for-small")
        await _old_inline_suspension(storage, "step_large_1", "step_hook_approve_1")
        assert await _suspend(storage, "step_large_1") == "step_hook_approve_1"

    @pytest.mark.asyncio
    async def test_offset_legacy_answer_is_not_returned_to_a_later_call(self):
        storage = await _new_storage()
        await _old_inline_suspension(storage, "step_small_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "for-small")
        # pair's FIRST call was legacy approve_1 (offset 1); the user answered it.
        await _old_inline_suspension(storage, "step_pair_1", "step_hook_approve_1")
        await _received(storage, "step_hook_approve_1", "answer-to-first")
        # New code re-executes pair. Its first call either resumes on approve_1
        # (fixed behaviour) or makes a new hook that the user answers again
        # (current behaviour). Either way the SECOND call must then wait for
        # its own answer.
        async with _in_step(storage, "step_pair_1"):
            try:
                await step_hook("approve")
            except SuspensionSignal as e:
                await _received(storage, e.data["hook_id"], "answer-to-first-again")
        async with _in_step(storage, "step_pair_1"):
            assert await step_hook("approve") in ("answer-to-first", "answer-to-first-again")
            # Current code: second call (index 1) -> legacy approve_1 "belongs"
            # to pair -> returns the answer that was given to the FIRST call.
            try:
                second = await step_hook("approve")
            except SuspensionSignal:
                second = None  # correct: waits for its own answer
        assert second is None, f"second call got {second!r}"

    @pytest.mark.asyncio
    async def test_offset_step_with_two_calls_resumes_each_on_its_own_hook(self):
        storage = await _new_storage()
        await _old_inline_suspension(storage, "step_small_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "for-small")
        # pair's two calls got legacy approve_1 (answered) and approve_2 (pending).
        await _old_inline_suspension(storage, "step_pair_1", "step_hook_approve_1")
        await _received(storage, "step_hook_approve_1", "first")
        await _old_inline_suspension(storage, "step_pair_1", "step_hook_approve_2")
        async with _in_step(storage, "step_pair_1"):
            assert await step_hook("approve") == "first"
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] == "step_hook_approve_2"
        await _received(storage, "step_hook_approve_2", "second")
        async with _in_step(storage, "step_pair_1"):
            assert await step_hook("approve") == "first"
            assert await step_hook("approve") == "second"

    @pytest.mark.asyncio
    async def test_shared_legacy_hook_keeps_its_position(self):
        """A legacy hook two steps suspended on is not used, and does not shift
        the step's later calls onto the wrong hooks."""
        storage = await _new_storage()
        await _old_dispatched_suspension(storage, "step_a_1", "step_hook_approve_0")
        await _old_dispatched_suspension(storage, "step_b_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "ambiguous")
        await _old_dispatched_suspension(storage, "step_b_1", "step_hook_approve_1")
        await _received(storage, "step_hook_approve_1", "b-second")
        async with _in_step(storage, "step_b_1"):
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] == step_hook_id("step_b_1", "approve", 0)
        await _received(storage, exc.value.data["hook_id"], "b-first")
        async with _in_step(storage, "step_b_1"):
            assert await step_hook("approve") == "b-first"
            assert await step_hook("approve") == "b-second"

    @pytest.mark.asyncio
    async def test_legacy_hook_with_another_name_is_not_used(self):
        storage = await _new_storage()
        await _old_inline_suspension(storage, "step_s_1", "step_hook_other_0", "other")
        await _received(storage, "step_hook_other_0", "for-other")
        assert await _suspend(storage, "step_s_1") == step_hook_id("step_s_1", "approve", 0)

    @pytest.mark.asyncio
    async def test_checkpointed_counter_maps_offset_legacy_hook(self):
        """Apps that save the counter before the call and restore it (FlowHunt
        hitl/hook_suspend) carry the old offset forward and reach the right
        legacy hook."""
        storage = await _new_storage()
        await _old_inline_suspension(storage, "step_small_1", "step_hook_approve_0")
        await _received(storage, "step_hook_approve_0", "for-small")
        await _old_inline_suspension(storage, "step_ck_1", "step_hook_ck_1", "ck")
        await _received(storage, "step_hook_ck_1", "for-ck")
        async with _in_step(storage, "step_ck_1") as ctx:
            ctx.set_step_hook_counter(1)  # value checkpointed by the old worker
            assert await step_hook("ck") == "for-ck"


# =============================================================================
# Counter API
# =============================================================================


class TestCounterApi:
    @pytest.mark.asyncio
    async def test_counter_set_outside_a_step_is_not_seen_by_step_hook(self):
        storage = await _new_storage()
        ctx = LocalContext(run_id=RUN, workflow_name="wf", storage=storage, durable=True)
        ctx.set_step_hook_counter(5)  # outside any step execution
        assert ctx.get_step_hook_counter() == 5
        async with _in_step(storage, "step_s_1", ctx=ctx):
            assert ctx.get_step_hook_counter() == 0
            with pytest.raises(SuspensionSignal) as exc:
                await step_hook("approve")
        assert exc.value.data["hook_id"] == step_hook_id("step_s_1", "approve", 0)
        assert ctx.get_step_hook_counter() == 5

    @pytest.mark.asyncio
    async def test_nested_step_execution_restores_outer_counter(self):
        storage = await _new_storage()
        async with _in_step(storage, "step_outer_1") as ctx:
            ctx.set_step_hook_counter(2)
            async with _in_step(storage, "step_inner_1", ctx=ctx):
                assert ctx.get_step_hook_counter() == 0
            assert ctx.get_step_hook_counter() == 2

    @pytest.mark.asyncio
    async def test_gathered_inline_steps_have_independent_counters(self):
        import asyncio

        storage = await _new_storage()
        ctx = LocalContext(run_id=RUN, workflow_name="wf", storage=storage, durable=True)

        async def one(step_id: str) -> str:
            async with _in_step(storage, step_id, ctx=ctx):
                await asyncio.sleep(0)
                try:
                    await step_hook("approve")
                except SuspensionSignal as e:
                    return e.data["hook_id"]
            raise AssertionError

        ids = await asyncio.gather(one("step_a_1"), one("step_b_1"))
        assert ids == [
            step_hook_id("step_a_1", "approve", 0),
            step_hook_id("step_b_1", "approve", 0),
        ]
