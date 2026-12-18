"""
Hook token hardening tests.

A hook token is a bearer capability: whoever holds it can deliver a payload
to the waiting workflow. These tests pin down that:

- a token cannot be derived from public identifiers (run_id, hook name);
- the token a workflow receives keeps working across suspend/replay/resume;
- the raw token never lands in event data, hook records or logs;
- legacy (pre-hardening) tokens follow the documented opt-in policy.
"""

import importlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger

from pyworkflow import (
    HookNotFoundError,
    configure,
    get_workflow_run,
    hook,
    reset_config,
    resume_hook,
    start,
)
from pyworkflow.core.step import step
from pyworkflow.core.workflow import workflow
from pyworkflow.engine.events import EventType, create_hook_created_event
from pyworkflow.primitives.resume_hook import create_hook_token
from pyworkflow.primitives.step_hook import step_hook
from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import Hook, HookStatus, RunStatus, WorkflowRun
from pyworkflow.storage.sqlite import SQLiteStorageBackend

# Imported lazily so this module also runs (and fails) against code without
# the token helpers. ``pyworkflow.primitives`` re-exports the resume_hook
# function under the module's name, hence importlib.
resume_hook_module = importlib.import_module("pyworkflow.primitives.resume_hook")


def hash_hook_token(token: str) -> str:
    return resume_hook_module.hash_hook_token(token)


def issue_hook_token(run_id: str, hook_id: str) -> tuple[str, str]:
    return resume_hook_module.issue_hook_token(run_id, hook_id)


def split_hook_token(token: str) -> tuple[str, str, str | None]:
    return resume_hook_module.split_hook_token(token)


_OPEN_STORAGES: list = []


async def _make_storage(kind: str, tmp_path: Path):
    if kind == "memory":
        return InMemoryStorageBackend()
    if kind == "file":
        return FileStorageBackend(base_path=str(tmp_path / "file"))
    if kind == "sqlite":
        storage = SQLiteStorageBackend(db_path=str(tmp_path / "wf.db"))
        await storage.connect()
        _OPEN_STORAGES.append(storage)
        return storage
    raise AssertionError(kind)


@pytest.fixture(autouse=True)
async def _close_storages():
    yield
    while _OPEN_STORAGES:
        await _OPEN_STORAGES.pop().disconnect()


BACKENDS = ["memory", "file", "sqlite"]


@pytest.fixture
def captured_logs():
    """Capture every loguru record (all levels) as text."""
    buf = io.StringIO()
    # The CLI entry point disables the "pyworkflow" logger; make sure it is on,
    # otherwise the "no secret in logs" check would pass vacuously.
    logger.enable("pyworkflow")
    handler_id = logger.add(buf, level="DEBUG", format="{message} | {extra}")
    yield buf
    logger.remove(handler_id)


@pytest.fixture(autouse=True)
def _reset_config():
    reset_config()
    yield
    reset_config()


SENT: dict[str, list[str]] = {"vendor": [], "manager": []}
DECISIONS: list = []


@pytest.fixture
def wfs():
    """Register the test workflows (the unit conftest clears the registry per test)."""
    for v in SENT.values():
        v.clear()
    DECISIONS.clear()

    @workflow(name="token_sec_purchase_order", durable=True)
    async def purchase_order() -> dict:
        async def to_vendor(token: str) -> None:
            SENT["vendor"].append(token)

        async def to_manager(token: str) -> None:
            SENT["manager"].append(token)

        quote = await hook("vendor_quote", on_created=to_vendor)
        decision = await hook("manager_approval", on_created=to_manager)
        DECISIONS.append(decision)
        return {"quote": quote, "decision": decision}

    @step(name="token_sec_review_step")
    async def review_step() -> dict:
        async def notify(token: str) -> None:
            SENT["vendor"].append(token)

        feedback = await step_hook("review", on_created=notify)
        return {"feedback": feedback}

    @workflow(name="token_sec_review_wf", durable=True)
    async def review_wf() -> dict:
        return await review_step()

    return SimpleNamespace(purchase_order=purchase_order, review_wf=review_wf)


def _hook_ids(events, hook_type=EventType.HOOK_CREATED) -> list[str]:
    return [e.data["hook_id"] for e in events if e.type == hook_type]


@pytest.mark.parametrize("backend", BACKENDS)
class TestForgedTokensRejected:
    async def test_token_derived_from_run_id_is_rejected(self, backend, tmp_path, wfs):
        """The run_id plus a guessable hook name must not resume a hook."""
        storage = await _make_storage(backend, tmp_path)
        configure(storage=storage, default_runtime="local", default_durable=True)

        run_id = await start(wfs.purchase_order)
        assert (await get_workflow_run(run_id)).status == RunStatus.SUSPENDED

        vendor_token = SENT["vendor"][0]
        # The vendor answers its own hook legitimately...
        await resume_hook(vendor_token, {"amount": 10}, storage=storage)
        assert len(SENT["manager"]) == 1

        manager_hook_id = _hook_ids(await storage.get_events(run_id))[-1]
        assert manager_hook_id.startswith("hook_manager_approval_")

        # ...and then tries every way of building the manager's token from
        # what it knows: the run_id, the hook id, and its own token's secret.
        vendor_secret = vendor_token.rsplit(":", 1)[-1]
        forged_candidates = [
            f"{run_id}:{manager_hook_id}",
            f"{run_id}:{manager_hook_id}:{vendor_secret}",
            create_hook_token(run_id, manager_hook_id),
        ]
        for forged in forged_candidates:
            with pytest.raises(HookNotFoundError):
                await resume_hook(forged, {"approved": True}, storage=storage)

        events = await storage.get_events(run_id)
        assert manager_hook_id not in _hook_ids(events, EventType.HOOK_RECEIVED)
        assert (await get_workflow_run(run_id)).status == RunStatus.SUSPENDED
        assert DECISIONS == []

    async def test_tampered_secret_is_rejected(self, backend, tmp_path, wfs):
        storage = await _make_storage(backend, tmp_path)
        configure(storage=storage, default_runtime="local", default_durable=True)

        await start(wfs.purchase_order)
        token = SENT["vendor"][0]
        # Flip one character of the secret.
        last = token[-1]
        tampered = token[:-1] + ("A" if last != "A" else "B")
        with pytest.raises(HookNotFoundError) as exc_info:
            await resume_hook(tampered, {"amount": 1}, storage=storage)
        # The error message must not echo the presented secret back.
        assert tampered.rsplit(":", 1)[-1] not in str(exc_info.value)


@pytest.mark.parametrize("backend", BACKENDS)
class TestLegitimateTokenLifecycle:
    async def test_token_survives_suspend_replay_resume(self, backend, tmp_path, wfs):
        """The token handed to on_created resumes the hook after replays."""
        storage = await _make_storage(backend, tmp_path)
        configure(storage=storage, default_runtime="local", default_durable=True)

        run_id = await start(wfs.purchase_order)
        vendor_token = SENT["vendor"][0]
        assert vendor_token.startswith(f"{run_id}:hook_vendor_quote_")

        await resume_hook(vendor_token, {"amount": 10}, storage=storage)
        # Replay passed the first hook and created the second one. The first
        # hook's on_created was not called again (one token per hook).
        assert len(SENT["vendor"]) == 1
        assert len(SENT["manager"]) == 1
        manager_token = SENT["manager"][0]
        assert manager_token != vendor_token

        await resume_hook(manager_token, {"approved": True}, storage=storage)
        run = await get_workflow_run(run_id)
        assert run.status == RunStatus.COMPLETED, run.error
        assert DECISIONS == [{"approved": True}]

        # A used token cannot be replayed.
        from pyworkflow import HookAlreadyReceivedError

        with pytest.raises(HookAlreadyReceivedError):
            await resume_hook(manager_token, {"approved": False}, storage=storage)

    async def test_step_hook_token_survives_step_reexecution(self, backend, tmp_path, wfs):
        storage = await _make_storage(backend, tmp_path)
        configure(storage=storage, default_runtime="local", default_durable=True)

        run_id = await start(wfs.review_wf)
        assert (await get_workflow_run(run_id)).status == RunStatus.SUSPENDED
        assert len(SENT["vendor"]) == 1
        token = SENT["vendor"][0]

        # A token built from the run_id and step hook id is rejected.
        hook_id = _hook_ids(await storage.get_events(run_id))[0]
        with pytest.raises(HookNotFoundError):
            await resume_hook(f"{run_id}:{hook_id}", {"approved": False}, storage=storage)

        await resume_hook(token, {"approved": True}, storage=storage)
        run = await get_workflow_run(run_id)
        assert run.status == RunStatus.COMPLETED, run.error
        # Re-executing the step on resume did not mint a second token.
        assert len(SENT["vendor"]) == 1


@pytest.mark.parametrize("backend", BACKENDS)
class TestSecretNotPersistedOrLogged:
    async def test_raw_token_absent_from_events_hooks_and_logs(
        self, backend, tmp_path, captured_logs, wfs
    ):
        storage = await _make_storage(backend, tmp_path)
        configure(storage=storage, default_runtime="local", default_durable=True)

        run_id = await start(wfs.purchase_order)
        token = SENT["vendor"][0]
        _, _, secret = split_hook_token(token)
        assert secret

        events = await storage.get_events(run_id)
        created = [e for e in events if e.type == EventType.HOOK_CREATED]
        assert len(created) == 1
        assert secret not in json.dumps(created[0].data, default=str)
        assert created[0].data.get("token_hash") == hash_hook_token(token)

        hooks = await storage.list_hooks(run_id=run_id)
        assert len(hooks) == 1
        assert secret not in json.dumps(hooks[0].to_dict(), default=str)
        assert hooks[0].token == hash_hook_token(token)
        # The digest still works as an index for operator lookups.
        by_digest = await storage.get_hook_by_token(hash_hook_token(token))
        assert by_digest is not None and by_digest.hook_id == hooks[0].hook_id

        await resume_hook(token, {"amount": 10}, storage=storage)
        logs = captured_logs.getvalue()
        assert "Waiting for hook" in logs and "Resuming hook" in logs  # logs were captured
        assert secret not in logs

        # Nothing on disk (file backend files, SQLite db and WAL) holds the secret.
        for path in tmp_path.rglob("*"):
            if path.is_file():
                assert secret.encode() not in path.read_bytes(), path


class TestIssuedTokens:
    def test_tokens_are_unique_and_unpredictable(self):
        tokens = {issue_hook_token("run_1", "hook_a_1")[0] for _ in range(200)}
        assert len(tokens) == 200
        token, digest = issue_hook_token("run_1", "hook_a_1")
        run_id, hook_id, secret = split_hook_token(token)
        assert (run_id, hook_id) == ("run_1", "hook_a_1")
        assert secret is not None and len(secret) >= 43
        assert digest == hash_hook_token(token)
        assert secret not in digest

    def test_split_handles_colons_in_hook_id(self):
        token, _ = issue_hook_token("run_1", "hook_stream:abc_3")
        assert split_hook_token(token)[:2] == ("run_1", "hook_stream:abc_3")
        assert split_hook_token("run_1:hook_stream:abc_3") == (
            "run_1",
            "hook_stream:abc_3",
            None,
        )


async def _legacy_hook(storage, run_id: str = "run_legacy", hook_id: str = "hook_approval_1"):
    """Persist a hook exactly as a pre-hardening worker would have."""
    await storage.create_run(
        WorkflowRun(run_id=run_id, workflow_name="legacy_wf", status=RunStatus.SUSPENDED)
    )
    legacy_token = f"{run_id}:{hook_id}"
    await storage.record_event(
        create_hook_created_event(run_id=run_id, hook_id=hook_id, token=legacy_token)
    )
    await storage.create_hook(Hook(hook_id=hook_id, run_id=run_id, token=legacy_token))
    return legacy_token


class TestLegacyTokenPolicy:
    async def test_legacy_token_rejected_by_default(self):
        storage = InMemoryStorageBackend()
        configure(storage=storage)
        legacy_token = await _legacy_hook(storage)

        with pytest.raises(HookNotFoundError):
            await resume_hook(legacy_token, {"approved": True}, storage=storage)
        events = await storage.get_events("run_legacy")
        assert not [e for e in events if e.type == EventType.HOOK_RECEIVED]

    async def test_legacy_token_accepted_when_opted_in(self):
        storage = InMemoryStorageBackend()
        configure(storage=storage, allow_legacy_hook_tokens=True)
        legacy_token = await _legacy_hook(storage)

        result = await resume_hook(legacy_token, {"approved": True}, storage=storage)
        assert result.status == "resumed"
        assert (result.run_id, result.hook_id) == ("run_legacy", "hook_approval_1")
        hook_record = await storage.get_hook("hook_approval_1", run_id="run_legacy")
        assert hook_record is not None and hook_record.status == HookStatus.RECEIVED

    async def test_opt_in_never_applies_to_hooks_with_a_secret(self, wfs):
        """The legacy flag must not re-open forgery for hardened hooks."""
        storage = InMemoryStorageBackend()
        configure(
            storage=storage,
            default_runtime="local",
            default_durable=True,
            allow_legacy_hook_tokens=True,
        )
        run_id = await start(wfs.purchase_order)
        hook_id = _hook_ids(await storage.get_events(run_id))[0]
        with pytest.raises(HookNotFoundError):
            await resume_hook(f"{run_id}:{hook_id}", {"amount": 1}, storage=storage)

    def test_env_var_enables_legacy_tokens(self, monkeypatch):
        from pyworkflow.config import get_config

        monkeypatch.setenv("PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS", "true")
        reset_config()
        assert get_config().allow_legacy_hook_tokens is True

        monkeypatch.setenv("PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS", "0")
        reset_config()
        assert get_config().allow_legacy_hook_tokens is False

    def test_yaml_enables_legacy_tokens(self, tmp_path, monkeypatch):
        from pyworkflow.config import configure_from_yaml, get_config

        monkeypatch.delenv("PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS", raising=False)
        cfg = tmp_path / "pyworkflow.config.yaml"
        cfg.write_text("allow_legacy_hook_tokens: true\n")
        configure_from_yaml(cfg, discover=False)
        assert get_config().allow_legacy_hook_tokens is True

    def test_invalid_env_value_is_an_error(self, monkeypatch):
        from pyworkflow.config import get_config

        monkeypatch.setenv("PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS", "maybe")
        reset_config()
        with pytest.raises(ValueError, match="PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS"):
            get_config()

    def test_default_is_off(self, monkeypatch):
        from pyworkflow.config import get_config

        monkeypatch.delenv("PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS", raising=False)
        reset_config()
        assert get_config().allow_legacy_hook_tokens is False


class TestMixedVersionCompatibility:
    async def test_legacy_pending_hook_replays_on_new_worker(self):
        """A run suspended by an old worker re-suspends cleanly on a new one."""
        storage = InMemoryStorageBackend()
        configure(storage=storage, allow_legacy_hook_tokens=True)
        await _legacy_hook(storage)
        from pyworkflow.context.local import LocalContext

        ctx = LocalContext(
            run_id="run_legacy",
            workflow_name="legacy_wf",
            storage=storage,
            durable=True,
            event_log=await storage.get_events("run_legacy"),
        )
        assert "hook_approval_1" in ctx.pending_hooks

    async def test_duplicate_creation_accepts_either_token(self):
        """Two racing executions may each record HOOK_CREATED: both tokens work."""
        storage = InMemoryStorageBackend()
        configure(storage=storage)
        await storage.create_run(
            WorkflowRun(run_id="run_dup", workflow_name="wf", status=RunStatus.SUSPENDED)
        )
        tokens = []
        for _ in range(2):
            token, digest = issue_hook_token("run_dup", "hook_x_1")
            tokens.append(token)
            await storage.record_event(
                create_hook_created_event(run_id="run_dup", hook_id="hook_x_1", token_hash=digest)
            )
        result = await resume_hook(tokens[0], {"v": 1}, storage=storage)
        assert result.status == "resumed"


class _StreamLinkStorage(InMemoryStorageBackend):
    """In-memory storage with just enough stream support for the dispatcher."""

    def __init__(self, link: tuple[str, str]) -> None:
        super().__init__()
        self._link = link

    async def get_subscription_states(self, stream_id, stream_run_id):  # type: ignore[override]
        return [{"step_run_id": "s1", "status": "completed"}]

    async def get_stream_parent_link(self, stream_id, stream_run_id):  # type: ignore[override]
        return self._link


class TestStreamParentLink:
    """The stream dispatcher resumes the parent hook from the stored link.

    The link holds the hook reference ``run_id:hook_id``, written by pyworkflow
    itself (by this release or an earlier one), never a token secret.
    """

    async def _create_hook(self, storage, run_id: str, hook_id: str, *, legacy: bool):
        await storage.create_run(
            WorkflowRun(run_id=run_id, workflow_name="parent_wf", status=RunStatus.SUSPENDED)
        )
        if legacy:
            event = create_hook_created_event(
                run_id=run_id, hook_id=hook_id, token=f"{run_id}:{hook_id}"
            )
        else:
            _token, digest = issue_hook_token(run_id, hook_id)
            event = create_hook_created_event(run_id=run_id, hook_id=hook_id, token_hash=digest)
        await storage.record_event(event)

    @pytest.mark.parametrize("legacy", [False, True])
    async def test_dispatcher_resumes_parent_by_reference(self, legacy):
        from pyworkflow.streams.dispatcher import _maybe_resume_stream_parent

        run_id, hook_id = "run_parent", "hook_stream:srun_1_1"
        storage = _StreamLinkStorage((run_id, f"{run_id}:{hook_id}"))
        configure(storage=storage)  # legacy tokens NOT allowed
        await self._create_hook(storage, run_id, hook_id, legacy=legacy)

        await _maybe_resume_stream_parent("my_stream", "srun_1", storage)

        received = [
            e for e in await storage.get_events(run_id) if e.type == EventType.HOOK_RECEIVED
        ]
        assert [e.data["hook_id"] for e in received] == [hook_id]

    def test_link_value_is_a_reference_not_the_token(self):
        """What run_stream_workflow's on_created stores for a freshly minted token."""
        from pyworkflow.primitives.resume_hook import parse_hook_token

        token, _ = issue_hook_token("run_parent", "hook_stream:srun_1_1")
        ref = create_hook_token(*parse_hook_token(token))
        assert ref == "run_parent:hook_stream:srun_1_1"
        assert split_hook_token(token)[2] not in ref


class TestCli:
    """The operator CLI shows hook references, never tokens or digests' preimages."""

    def test_list_and_resume_by_reference(self, tmp_path, wfs):
        import asyncio

        from click.testing import CliRunner

        from pyworkflow.cli.commands.hooks import hooks

        storage_path = tmp_path / "cli"
        storage = FileStorageBackend(base_path=str(storage_path))
        configure(storage=storage, default_runtime="local", default_durable=True)
        run_id = asyncio.run(start(wfs.purchase_order))
        secret = split_hook_token(SENT["vendor"][0])[2]
        assert secret

        obj = {
            "config": {},
            "output": "json",
            "storage_type": "file",
            "storage_path": str(storage_path),
            "verbose": True,
        }
        runner = CliRunner()
        listed = runner.invoke(hooks, ["list"], obj=obj)
        assert listed.exit_code == 0, listed.output
        assert secret not in listed.output
        rows = json.loads(listed.output)
        assert len(rows) == 1
        ref = rows[0]["token"]
        assert ref == f"{run_id}:{rows[0]['hook_id']}"

        info = runner.invoke(hooks, ["info", ref], obj=obj)
        assert info.exit_code == 0, info.output
        assert secret not in info.output

        resumed = runner.invoke(hooks, ["resume", ref, "--payload", '{"amount": 5}'], obj=obj)
        assert resumed.exit_code == 0, resumed.output
        events = asyncio.run(storage.get_events(run_id))
        assert [e.data["hook_id"] for e in events if e.type == EventType.HOOK_RECEIVED] == [
            rows[0]["hook_id"]
        ]


class TestResumeHookById:
    """Server-side callers that authorize the request themselves resume by id."""

    async def test_resumes_hardened_hook_without_token(self, wfs):
        from pyworkflow import resume_hook_by_id

        storage = InMemoryStorageBackend()
        configure(storage=storage, default_runtime="local", default_durable=True)
        run_id = await start(wfs.purchase_order)
        hook_id = _hook_ids(await storage.get_events(run_id))[0]

        result = await resume_hook_by_id(run_id, hook_id, {"amount": 3}, storage=storage)
        assert (result.run_id, result.hook_id, result.status) == (run_id, hook_id, "resumed")
        # The workflow moved on to the next hook.
        assert len(SENT["manager"]) == 1

    async def test_parse_hook_token_gives_ids_for_resume_by_id(self, wfs):
        from pyworkflow import parse_hook_token, resume_hook_by_id

        storage = InMemoryStorageBackend()
        configure(storage=storage, default_runtime="local", default_durable=True)
        run_id = await start(wfs.purchase_order)
        token = SENT["vendor"][0]

        parsed_run_id, hook_id = parse_hook_token(token)
        assert parsed_run_id == run_id
        assert hook_id == _hook_ids(await storage.get_events(run_id))[0]
        assert "pwhk_" not in hook_id

        result = await resume_hook_by_id(parsed_run_id, hook_id, {"amount": 3}, storage=storage)
        assert result.status == "resumed"

    def test_parse_hook_token_keeps_colons_in_hook_ids(self):
        from pyworkflow import parse_hook_token

        token = "run_1:hook_stream:srun_1_1:pwhk_" + "a" * 43
        assert parse_hook_token(token) == ("run_1", "hook_stream:srun_1_1")

    async def test_works_for_legacy_hooks_without_the_flag(self):
        from pyworkflow import resume_hook_by_id

        storage = InMemoryStorageBackend()
        configure(storage=storage)  # allow_legacy_hook_tokens off
        await _legacy_hook(storage)
        result = await resume_hook_by_id("run_legacy", "hook_approval_1", {}, storage=storage)
        assert result.status == "resumed"

    async def test_unknown_hook_and_double_resume(self, wfs):
        from pyworkflow import HookAlreadyReceivedError, resume_hook_by_id

        storage = InMemoryStorageBackend()
        configure(storage=storage, default_runtime="local", default_durable=True)
        run_id = await start(wfs.purchase_order)
        with pytest.raises(HookNotFoundError):
            await resume_hook_by_id(run_id, "hook_nope_9", {}, storage=storage)
        hook_id = _hook_ids(await storage.get_events(run_id))[0]
        await resume_hook_by_id(run_id, hook_id, {"amount": 1}, storage=storage)
        with pytest.raises(HookAlreadyReceivedError):
            await resume_hook_by_id(run_id, hook_id, {"amount": 2}, storage=storage)


@pytest.fixture(params=BACKENDS)
async def any_storage(request, tmp_path):
    storage = await _make_storage(request.param, tmp_path)
    configure(storage=storage, default_runtime="local", default_durable=True)
    return storage


async def _seed_hook(storage, run_id: str, hook_id: str, *, legacy: bool = False):
    """Record a hook the way the old (legacy=True) or new code would."""
    if await storage.get_run(run_id) is None:
        await storage.create_run(
            WorkflowRun(run_id=run_id, workflow_name="seed_wf", status=RunStatus.SUSPENDED)
        )
    token, digest = issue_hook_token(run_id, hook_id)
    legacy_fields = {"token": create_hook_token(run_id, hook_id)}
    fields = legacy_fields if legacy else {"token_hash": digest}
    await storage.record_event(create_hook_created_event(run_id=run_id, hook_id=hook_id, **fields))
    if await storage.get_hook(hook_id, run_id=run_id) is None:
        await storage.create_hook(
            Hook(hook_id=hook_id, run_id=run_id, token=fields.get("token", digest))
        )
    return token, digest


class TestRejectionsNeverEchoTheSecret:
    @pytest.mark.parametrize(
        "variant", ["leading_space", "trailing_space", "url_encoded", "digest", "other_hook"]
    )
    async def test_near_miss_inputs(self, any_storage, captured_logs, variant):
        from urllib.parse import quote

        storage = any_storage
        token, digest = await _seed_hook(storage, "run_one", "hook_stream:job_0")
        await _seed_hook(storage, "run_one", "hook_other_1")
        secret = split_hook_token(token)[2]
        value = {
            "leading_space": " " + token,
            "trailing_space": token + " ",
            "url_encoded": quote(token, safe=""),
            "digest": digest,
            "other_hook": f"run_one:hook_other_1:{secret}",
        }[variant]

        from pyworkflow import InvalidTokenError

        with pytest.raises((HookNotFoundError, InvalidTokenError)) as exc_info:
            await resume_hook(value, {}, storage=storage)
        assert secret not in str(exc_info.value)
        assert secret not in (getattr(exc_info.value, "token", "") or "")
        assert secret not in captured_logs.getvalue()
        events = await storage.get_events("run_one")
        assert not [e for e in events if e.type == EventType.HOOK_RECEIVED]


class TestMixedCreationHistory:
    @pytest.mark.parametrize("legacy_first", [True, False])
    @pytest.mark.parametrize("allow_legacy", [True, False])
    async def test_hook_with_any_digest_requires_its_secret(
        self, any_storage, legacy_first, allow_legacy
    ):
        """Duplicate creation by an old and a new worker: the secret is required."""
        storage = any_storage
        configure(allow_legacy_hook_tokens=allow_legacy)
        if legacy_first:
            await _seed_hook(storage, "run_mixed", "hook_a_1", legacy=True)
        token, _ = await _seed_hook(storage, "run_mixed", "hook_a_1")
        if not legacy_first:
            await _seed_hook(storage, "run_mixed", "hook_a_1", legacy=True)

        with pytest.raises(HookNotFoundError):
            await resume_hook("run_mixed:hook_a_1", {}, storage=storage)
        assert (await resume_hook(token, {}, storage=storage)).status == "resumed"

    async def test_legacy_hook_name_ending_in_secret_shape(self, any_storage):
        storage = any_storage
        configure(allow_legacy_hook_tokens=True)
        hook_id = "hook_name:pwhk_" + "Z" * 43
        await _seed_hook(storage, "run_old", hook_id, legacy=True)
        result = await resume_hook(f"run_old:{hook_id}", {}, storage=storage)
        assert result.hook_id == hook_id


class TestConfigureNormalizesFlag:
    @pytest.mark.parametrize("value,expected", [("false", False), ("true", True), (False, False)])
    def test_string_values(self, value, expected):
        from pyworkflow.config import get_config

        configure(allow_legacy_hook_tokens=value)
        assert get_config().allow_legacy_hook_tokens is expected

    def test_invalid_value(self):
        with pytest.raises(ValueError):
            configure(allow_legacy_hook_tokens="maybe")


class TestOnCreatedFailure:
    async def test_error_quoting_the_token_is_withheld(self, any_storage, captured_logs):
        storage = any_storage
        issued: list[str] = []

        async def handoff(token: str) -> None:
            issued.append(token)
            raise RuntimeError(f"POST https://example.test/webhook/{token} failed: 502")

        @workflow(name="token_sec_failing_handoff", durable=True)
        async def failing() -> None:
            await hook("notify", on_created=handoff)

        with pytest.raises(Exception) as exc_info:
            await start(failing)
        (token,) = issued
        secret = split_hook_token(token)[2]
        run = await storage.get_run(split_hook_token(token)[0])
        assert secret not in str(exc_info.value)
        assert secret not in repr(run)
        assert secret not in captured_logs.getvalue()
        assert "withheld" in str(exc_info.value)

    async def test_other_errors_propagate_unchanged(self):
        from pyworkflow.primitives.resume_hook import invoke_on_created

        class Boom(Exception):
            pass

        async def handoff(_token: str) -> None:
            raise Boom("smtp down")

        token, _ = issue_hook_token("run_1", "hook_x_1")
        with pytest.raises(Boom, match="smtp down"):
            await invoke_on_created(handoff, token, "hook_x_1")

    async def test_retryable_error_keeps_retry_semantics(self):
        from pyworkflow import RetryableError
        from pyworkflow.primitives.resume_hook import invoke_on_created

        token, _ = issue_hook_token("run_1", "hook_x_1")

        async def handoff(t: str) -> None:
            raise RetryableError(f"rate limited for {t}", retry_after=30)

        with pytest.raises(RetryableError) as exc_info:
            await invoke_on_created(handoff, token, "hook_x_1")
        assert exc_info.value.retry_after == 30
        assert split_hook_token(token)[2] not in str(exc_info.value)
        assert exc_info.value.__cause__ is None and exc_info.value.__suppress_context__


class TestWaitForEvent:
    async def test_replay_does_not_duplicate_and_needs_by_id(self, any_storage):
        from pyworkflow import resume, resume_hook_by_id
        from pyworkflow.context import get_context

        storage = any_storage
        configure(allow_legacy_hook_tokens=True)

        @workflow(name="token_sec_wait_for_event", durable=True)
        async def waiter():
            return await get_context().wait_for_event("example", timeout=600)

        run_id = await start(waiter)
        await resume(run_id)
        await resume(run_id)
        created = [e for e in await storage.get_events(run_id) if e.type == EventType.HOOK_CREATED]
        assert len(created) == 1
        hook_id = created[0].data["hook_id"]
        assert created[0].data.get("token_hash")

        # Not a legacy hook: a secret-less token is refused even with the flag on.
        with pytest.raises(HookNotFoundError):
            await resume_hook(f"{run_id}:{hook_id}", {}, storage=storage)

        await resume_hook_by_id(run_id, hook_id, {"v": 1}, storage=storage)
        assert (await get_workflow_run(run_id)).status == RunStatus.COMPLETED


class TestSqliteHookRecord:
    async def test_ids_are_not_swapped(self, tmp_path):
        storage = await _make_storage("sqlite", tmp_path)
        await _seed_hook(storage, "run_a", "hook_b_1")
        with pytest.warns(DeprecationWarning, match="without run_id"):
            unscoped = await storage.get_hook("hook_b_1")
        for record in [
            await storage.get_hook("hook_b_1", run_id="run_a"),
            unscoped,
            *(await storage.list_hooks(run_id="run_a")),
        ]:
            assert (record.run_id, record.hook_id) == ("run_a", "hook_b_1")


class TestDispatcherRunIdCheck:
    async def test_link_for_another_run_is_ignored(self):
        from pyworkflow.streams.dispatcher import _maybe_resume_stream_parent

        storage = _StreamLinkStorage(("run_parent", "run_other:hook_stream:s_1"))
        configure(storage=storage)
        await self._seed(storage)
        await _maybe_resume_stream_parent("my_stream", "srun_1", storage)
        events = await storage.get_events("run_other")
        assert not [e for e in events if e.type == EventType.HOOK_RECEIVED]

    async def _seed(self, storage):
        await _seed_hook(storage, "run_other", "hook_stream:s_1")
