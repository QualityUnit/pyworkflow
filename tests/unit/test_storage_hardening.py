"""
Regression tests for storage hardening:

- #829: hook status writes are scoped to their run
- #839: identifiers used in file names are validated (file backend, hook tokens)
- #840: file/SQLite backends create private files and do not follow symlinks
- #841: LIKE wildcards in list_runs search are literal; list paging is bounded
- #842: Postgres connection parts are not interpolated into a URL; TLS options
"""

import os
import ssl
import stat
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote, urlsplit

import pytest

from pyworkflow.context.base import reset_context, set_context
from pyworkflow.context.local import LocalContext
from pyworkflow.core.exceptions import InvalidTokenError
from pyworkflow.engine.events import create_hook_created_event, create_workflow_started_event
from pyworkflow.primitives.resume_hook import parse_hook_token, resume_hook, split_hook_token
from pyworkflow.primitives.step_checkpoint import (
    reset_step_execution_context,
    set_step_execution_context,
)
from pyworkflow.primitives.step_hook import STEP_HOOK_TIMEOUT, step_hook, step_hook_id
from pyworkflow.storage import _fs
from pyworkflow.storage.base import (
    MAX_LIST_LIMIT,
    MAX_LIST_OFFSET,
    clamp_list_page,
    escape_like,
)
from pyworkflow.storage.config import config_to_storage, storage_to_config
from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.ids import (
    InvalidStorageIdError,
    is_valid_storage_id,
    validate_storage_id,
)
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.postgres import PostgresStorageBackend
from pyworkflow.storage.schemas import (
    Hook,
    HookStatus,
    RunStatus,
    Schedule,
    ScheduleSpec,
    WorkflowRun,
)
from pyworkflow.storage.sqlite import SQLiteStorageBackend

_OPEN_STORAGES: list = []

BACKENDS = ["memory", "file", "sqlite"]


async def _make_storage(kind: str, tmp_path: Path):
    if kind == "memory":
        return InMemoryStorageBackend()
    if kind == "file":
        return FileStorageBackend(base_path=str(tmp_path / "file"))
    if kind == "sqlite":
        storage = SQLiteStorageBackend(db_path=str(tmp_path / "db" / "wf.db"))
        await storage.connect()
        _OPEN_STORAGES.append(storage)
        return storage
    raise AssertionError(kind)


@pytest.fixture(autouse=True)
async def _close_storages():
    yield
    while _OPEN_STORAGES:
        await _OPEN_STORAGES.pop().disconnect()


async def _seed_run_with_hook(storage, run_id: str, hook_id: str, status=HookStatus.PENDING):
    await storage.create_run(
        WorkflowRun(run_id=run_id, workflow_name="wf", status=RunStatus.SUSPENDED)
    )
    await storage.create_hook(
        Hook(hook_id=hook_id, run_id=run_id, token=f"sha256:{run_id}", status=status)
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


# ---------------------------------------------------------------------------
# #829: hook writes are scoped to their run
# ---------------------------------------------------------------------------


class TestHookWritesAreRunScoped:
    @pytest.mark.parametrize("kind", BACKENDS)
    async def test_update_changes_only_the_named_run(self, kind, tmp_path):
        storage = await _make_storage(kind, tmp_path)
        for run_id in ("run_a", "run_b", "run_c"):
            await _seed_run_with_hook(storage, run_id, "step_hook_approve_0")

        await storage.update_hook_status("step_hook_approve_0", HookStatus.EXPIRED, run_id="run_b")

        statuses = {
            run_id: (await storage.get_hook("step_hook_approve_0", run_id=run_id)).status
            for run_id in ("run_a", "run_b", "run_c")
        }
        assert statuses == {
            "run_a": HookStatus.PENDING,
            "run_b": HookStatus.EXPIRED,
            "run_c": HookStatus.PENDING,
        }

    @pytest.mark.parametrize("kind", BACKENDS)
    async def test_update_without_run_id_is_refused(self, kind, tmp_path):
        storage = await _make_storage(kind, tmp_path)
        await _seed_run_with_hook(storage, "run_a", "hook_x")

        with pytest.raises(ValueError, match="requires run_id"):
            await storage.update_hook_status("hook_x", HookStatus.EXPIRED)

        hook = await storage.get_hook("hook_x", run_id="run_a")
        assert hook.status == HookStatus.PENDING

    @pytest.mark.parametrize("kind", BACKENDS)
    async def test_get_without_run_id_is_deprecated(self, kind, tmp_path):
        storage = await _make_storage(kind, tmp_path)
        await _seed_run_with_hook(storage, "run_a", "hook_x")

        with pytest.warns(DeprecationWarning, match="without run_id"):
            hook = await storage.get_hook("hook_x")
        assert hook is not None and hook.run_id == "run_a"

    async def test_step_hook_expiry_leaves_other_runs_alone(self, tmp_path):
        """One run's step hook timing out must not expire same-named hooks elsewhere."""
        storage = await _make_storage("sqlite", tmp_path)
        step_id = "step_test_abc123"
        hook_id = step_hook_id(step_id, "approve", 0)
        await _seed_run_with_hook(storage, "run_a", hook_id)
        await _seed_run_with_hook(storage, "run_b", hook_id, status=HookStatus.RECEIVED)
        await _seed_run_with_hook(storage, "run_c", hook_id)

        created = create_hook_created_event(
            run_id="run_a",
            hook_id=hook_id,
            token="tok",
            expires_at=datetime.now(UTC) - timedelta(seconds=5),
            name="approve",
        )
        created.data["step_id"] = step_id
        await storage.record_event(created)

        ctx = LocalContext(run_id="run_a", workflow_name="wf", storage=storage, durable=True)
        ctx._is_step_worker = True
        ctx_token = set_context(ctx)
        step_tokens = set_step_execution_context(f"run_a:{step_id}", storage)
        try:
            result = await step_hook("approve", timeout=60, on_timeout="return")
        finally:
            reset_step_execution_context(step_tokens)
            reset_context(ctx_token)

        assert result is STEP_HOOK_TIMEOUT
        assert (await storage.get_hook(hook_id, run_id="run_a")).status == HookStatus.EXPIRED
        assert (await storage.get_hook(hook_id, run_id="run_b")).status == HookStatus.RECEIVED
        assert (await storage.get_hook(hook_id, run_id="run_c")).status == HookStatus.PENDING


# ---------------------------------------------------------------------------
# #839: identifier validation
# ---------------------------------------------------------------------------

_GOOD_IDS = [
    "run_0123456789abcdef",
    "sched_abcd1234_0011aabb",
    "stream_step_process_order_0123456789ab",
    "step_send email_9f86d081884c7d65",
    "orders.v2:eu@tenant+1=x,y~z-1",
    "Überprüfung_1",
]

_BAD_IDS = [
    "",
    ".",
    "..",
    ".hidden",
    "../outside",
    "a/../../b",
    "/etc/passwd",
    "a/b",
    "a\\b",
    "a\x00b",
    "a\nb",
    " leading-space",
    "-leading-dash",
    "x" * 201,
]


class TestStorageIdValidation:
    @pytest.mark.parametrize("value", _GOOD_IDS)
    def test_accepts_generated_and_typical_ids(self, value):
        assert is_valid_storage_id(value)
        assert validate_storage_id(value) == value

    @pytest.mark.parametrize("value", _BAD_IDS)
    def test_rejects_path_like_ids(self, value):
        assert not is_valid_storage_id(value)
        with pytest.raises(InvalidStorageIdError):
            validate_storage_id(value, "run_id")

    @pytest.mark.parametrize("value", [None, 123, b"run_1"])
    def test_rejects_non_strings(self, value):
        with pytest.raises(InvalidStorageIdError):
            validate_storage_id(value)

    def test_error_does_not_echo_the_value(self):
        with pytest.raises(InvalidStorageIdError) as exc_info:
            validate_storage_id("../secret-name", "run_id")
        assert "secret-name" not in str(exc_info.value)


class TestFileBackendPaths:
    @pytest.fixture
    def layout(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        storage = FileStorageBackend(base_path=str(tmp_path / "data"))
        return storage, outside

    async def test_run_and_event_operations_reject_traversal(self, layout):
        storage, outside = layout
        victim = outside / "victim.jsonl"
        victim.write_text("")
        bad = "../../outside/victim"

        with pytest.raises(InvalidStorageIdError):
            await storage.get_events(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.has_event(bad, "hook.created")
        with pytest.raises(InvalidStorageIdError):
            await storage.record_event(create_workflow_started_event(bad, "wf", [], {}))
        with pytest.raises(InvalidStorageIdError):
            await storage.get_run(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.set_cancellation_flag(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.update_run_status(bad, RunStatus.FAILED)
        with pytest.raises(InvalidStorageIdError):
            await storage.update_hook_status("h", HookStatus.RECEIVED, run_id=bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.get_hook("h", run_id=bad)

        assert victim.read_text() == ""
        assert sorted(p.name for p in outside.iterdir()) == ["victim.jsonl"]

    async def test_absolute_ids_are_rejected(self, layout):
        storage, outside = layout
        with pytest.raises(InvalidStorageIdError):
            await storage.get_run(str(outside / "x"))

    async def test_other_id_kinds_reject_traversal(self, layout):
        storage, outside = layout
        bad = "../outside/x"
        now = datetime.now(UTC)
        schedule = Schedule(
            schedule_id=bad,
            workflow_name="wf",
            spec=ScheduleSpec(interval="1h"),
            created_at=now,
        )
        with pytest.raises(InvalidStorageIdError):
            await storage.create_schedule(schedule)
        with pytest.raises(InvalidStorageIdError):
            await storage.get_schedule(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.save_checkpoint(bad, {"a": 1})
        with pytest.raises(InvalidStorageIdError):
            await storage.load_checkpoint(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.create_stream(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.get_signals(bad)
        with pytest.raises(InvalidStorageIdError):
            await storage.get_step(bad)
        assert list(outside.iterdir()) == []

    async def test_symlink_out_of_the_storage_dir_is_rejected(self, layout):
        storage, outside = layout
        target = outside / "foreign.json"
        target.write_text('{"run_id": "run_1"}')
        (storage.runs_dir / "run_1.json").symlink_to(target)

        with pytest.raises(InvalidStorageIdError):
            await storage.get_run("run_1")

    async def test_hook_ids_with_separators_stay_inside_hooks_dir(self, layout):
        storage, _ = layout
        await storage.create_run(
            WorkflowRun(run_id="run_1", workflow_name="wf", status=RunStatus.SUSPENDED)
        )
        hook_id = "hook/../../../escape"
        await storage.create_hook(Hook(hook_id=hook_id, run_id="run_1", token="sha256:t"))
        await storage.update_hook_status(hook_id, HookStatus.RECEIVED, run_id="run_1")

        hook = await storage.get_hook(hook_id, run_id="run_1")
        assert hook.hook_id == hook_id and hook.status == HookStatus.RECEIVED
        files = [p for p in storage.hooks_dir.iterdir() if not p.name.startswith(".")]
        assert len(files) == 1 and files[0].name.startswith("run_1__sha256-")

    async def test_ordinary_ids_still_work(self, layout):
        storage, _ = layout
        run_id = "run_0123456789abcdef"
        await storage.create_run(
            WorkflowRun(run_id=run_id, workflow_name="wf", status=RunStatus.RUNNING)
        )
        await storage.record_event(create_workflow_started_event(run_id, "wf", [], {}))
        assert (await storage.get_run(run_id)).run_id == run_id
        assert len(await storage.get_events(run_id)) == 1


class TestHookTokenRunIdValidation:
    @pytest.mark.parametrize(
        "token",
        [
            "../outside/victim:hook_x_1",
            "/abs/path:hook_x_1",
            "a\\b:hook_x_1",
            ".:hook_x_1",
            "..:hook_x_1:pwhk_" + "a" * 43,
        ],
    )
    def test_path_like_run_ids_are_invalid_tokens(self, token):
        with pytest.raises(InvalidTokenError):
            split_hook_token(token)
        with pytest.raises(InvalidTokenError):
            parse_hook_token(token)

    def test_generated_run_ids_still_parse(self):
        assert parse_hook_token("run_0123456789abcdef:hook_x_1") == (
            "run_0123456789abcdef",
            "hook_x_1",
        )

    async def test_resume_hook_rejects_before_any_storage_lookup(self):
        storage = MagicMock()
        storage.get_events = AsyncMock(return_value=[])
        storage.get_hook = AsyncMock(return_value=None)
        storage.get_hook_by_token = AsyncMock(return_value=None)

        with pytest.raises(InvalidTokenError):
            await resume_hook("../outside/victim:hook_x_1", {"a": 1}, storage=storage)

        storage.get_events.assert_not_called()
        storage.get_hook.assert_not_called()
        storage.get_hook_by_token.assert_not_called()


# ---------------------------------------------------------------------------
# #840: private files, no symlink following
# ---------------------------------------------------------------------------


class TestFileBackendPermissions:
    async def test_dirs_are_0700_and_files_0600(self, tmp_path):
        base = tmp_path / "new" / "data"
        storage = FileStorageBackend(base_path=str(base))
        run_id = "run_1"
        await storage.create_run(
            WorkflowRun(run_id=run_id, workflow_name="wf", status=RunStatus.RUNNING)
        )
        await storage.record_event(create_workflow_started_event(run_id, "wf", [], {}))
        await storage.create_hook(Hook(hook_id="h1", run_id=run_id, token="sha256:abc"))
        await storage.save_checkpoint("step_1", {"x": 1})

        for directory in (base.parent, base, storage.runs_dir, storage.hooks_dir):
            assert _mode(directory) == 0o700, directory
        for path in (
            storage.runs_dir / "run_1.json",
            storage.events_dir / "run_1.jsonl",
            storage.hooks_dir / "run_1__h1.json",
            storage.base_path / "_token_index.json",
            storage.checkpoints_dir / "step_1.json",
        ):
            assert _mode(path) == 0o600, path

    async def test_planted_token_index_symlink_is_replaced_not_followed(self, tmp_path):
        base = tmp_path / "data"
        storage = FileStorageBackend(base_path=str(base))
        target = tmp_path / "precious.txt"
        target.write_text("keep me")
        (base / "_token_index.json").symlink_to(target)

        await storage.create_run(
            WorkflowRun(run_id="run_1", workflow_name="wf", status=RunStatus.SUSPENDED)
        )
        await storage.create_hook(Hook(hook_id="h1", run_id="run_1", token="sha256:abc"))

        assert target.read_text() == "keep me"
        assert not (base / "_token_index.json").is_symlink()
        assert (await storage.get_hook_by_token("sha256:abc")).hook_id == "h1"

    async def test_event_append_refuses_a_symlink(self, tmp_path):
        storage = FileStorageBackend(base_path=str(tmp_path / "data"))
        other = storage.events_dir / "other.jsonl"
        other.write_text("")
        (storage.events_dir / "run_1.jsonl").symlink_to(other)

        with pytest.raises(OSError):
            await storage.record_event(create_workflow_started_event("run_1", "wf", [], {}))
        assert other.read_text() == ""

    @pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() == 0, reason="needs non-root")
    def test_directory_of_another_user_is_refused(self, tmp_path, monkeypatch):
        base = tmp_path / "shared"
        base.mkdir()
        real_uid = os.getuid()
        monkeypatch.setattr(_fs.os, "getuid", lambda: real_uid + 4242)

        with pytest.raises(PermissionError, match="owned by another user"):
            FileStorageBackend(base_path=str(base))

    async def test_sqlite_database_is_private(self, tmp_path):
        db_dir = tmp_path / "sqlite_new"
        storage = SQLiteStorageBackend(db_path=str(db_dir / "wf.db"))
        await storage.connect()
        _OPEN_STORAGES.append(storage)

        assert _mode(db_dir) == 0o700
        assert _mode(db_dir / "wf.db") == 0o600

    def test_atomic_write_leaves_no_temp_files(self, tmp_path):
        path = tmp_path / "f.json"
        _fs.atomic_write_text(path, "one")
        _fs.atomic_write_text(path, "two")
        assert path.read_text() == "two"
        assert [p.name for p in tmp_path.iterdir()] == ["f.json"]


# ---------------------------------------------------------------------------
# #841: LIKE escaping and paging bounds
# ---------------------------------------------------------------------------


class TestListRunsSearch:
    def test_escape_like(self):
        assert escape_like("50%_off!") == "50!%!_off!!"
        assert escape_like("plain") == "plain"

    @pytest.mark.parametrize("kind", BACKENDS)
    async def test_wildcards_in_query_match_literally(self, kind, tmp_path):
        storage = await _make_storage(kind, tmp_path)
        for run_id, name in (("run_1", "report_100%"), ("run_2", "reportX100Y"), ("run_3", "a")):
            await storage.create_run(
                WorkflowRun(run_id=run_id, workflow_name=name, status=RunStatus.COMPLETED)
            )

        runs, _ = await storage.list_runs(query="t_100%")
        assert [r.run_id for r in runs] == ["run_1"]
        runs, _ = await storage.list_runs(query="%")
        assert [r.run_id for r in runs] == ["run_1"]

    async def test_postgres_search_is_escaped_and_case_insensitive(self):
        backend = PostgresStorageBackend()
        conn = AsyncMock()
        conn.fetch = AsyncMock(return_value=[])
        pool = MagicMock()

        @asynccontextmanager
        async def acquire():
            yield conn

        pool.acquire = acquire
        backend._pool = pool

        await backend.list_runs(query="50%_off")

        sql, *params = conn.fetch.call_args.args
        assert "ILIKE" in sql and "ESCAPE '!'" in sql
        assert params[0] == params[1] == "%50!%!_off%"


class TestListPaging:
    def test_clamp(self):
        assert clamp_list_page(10, 5) == (10, 5)
        assert clamp_list_page(MAX_LIST_LIMIT * 10) == (MAX_LIST_LIMIT, 0)
        for limit, offset in ((-1, 0), (10, -1), (10, MAX_LIST_OFFSET + 1), (True, 0)):
            with pytest.raises(ValueError):
                clamp_list_page(limit, offset)

    @pytest.mark.parametrize("kind", BACKENDS)
    async def test_backends_reject_negative_paging(self, kind, tmp_path):
        storage = await _make_storage(kind, tmp_path)
        with pytest.raises(ValueError):
            await storage.list_runs(limit=-1)
        with pytest.raises(ValueError):
            await storage.list_hooks(limit=-1)
        with pytest.raises(ValueError):
            await storage.list_hooks(offset=-1)
        with pytest.raises(ValueError):
            await storage.list_schedules(limit=-1)

    async def test_sqlite_large_limit_is_capped(self, tmp_path):
        storage = await _make_storage("sqlite", tmp_path)
        for i in range(3):
            await _seed_run_with_hook(storage, f"run_{i}", "h")
        assert len(await storage.list_hooks(limit=10**9)) == 3


# ---------------------------------------------------------------------------
# #842: Postgres connection parts and TLS
# ---------------------------------------------------------------------------

_AWKWARD = {
    "user": "app@corp",
    "password": "S3cr3t@prod-db/a#b?c=d%",
    "host": "db.internal",
    "database": "x?sslmode=disable",
}


class TestPostgresConnection:
    def test_parts_are_passed_separately(self):
        backend = PostgresStorageBackend(port=6432, **_AWKWARD)
        kwargs = backend._connect_kwargs()
        assert "dsn" not in kwargs
        assert kwargs == {**_AWKWARD, "port": 6432}

    def test_empty_password_is_left_to_the_driver(self):
        kwargs = PostgresStorageBackend(password="")._connect_kwargs()
        assert kwargs["password"] is None

    def test_build_dsn_encodes_every_part(self):
        dsn = PostgresStorageBackend(port=5432, **_AWKWARD)._build_dsn()
        parts = urlsplit(dsn)
        assert unquote(parts.username) == _AWKWARD["user"]
        assert unquote(parts.password) == _AWKWARD["password"]
        assert parts.hostname == _AWKWARD["host"]
        assert unquote(parts.path[1:]) == _AWKWARD["database"]
        assert parts.query == ""

    async def test_connect_hands_the_parts_to_asyncpg(self):
        backend = PostgresStorageBackend(sslmode="verify-full", **_AWKWARD)
        with (
            patch("asyncpg.create_pool", new=AsyncMock(return_value=MagicMock())) as create,
            patch.object(backend, "_initialize_schema", new=AsyncMock()),
        ):
            await backend.connect()
        call = create.call_args.kwargs
        assert call["password"] == _AWKWARD["password"]
        assert call["database"] == _AWKWARD["database"]
        assert call["ssl"] == "verify-full"
        assert "dsn" not in call

    def test_default_leaves_tls_to_the_driver(self, monkeypatch):
        monkeypatch.delenv("PYWORKFLOW_POSTGRES_SSLMODE", raising=False)
        monkeypatch.delenv("PYWORKFLOW_POSTGRES_SSLROOTCERT", raising=False)
        assert "ssl" not in PostgresStorageBackend()._connect_kwargs()

    def test_sslmode_with_dsn(self):
        backend = PostgresStorageBackend(dsn="postgresql://u@h/db", sslmode="require")
        assert backend._connect_kwargs() == {"dsn": "postgresql://u@h/db", "ssl": "require"}

    def test_sslmode_from_env(self, monkeypatch):
        monkeypatch.setenv("PYWORKFLOW_POSTGRES_SSLMODE", "verify-full")
        assert PostgresStorageBackend()._connect_kwargs()["ssl"] == "verify-full"

    def test_invalid_sslmode_is_rejected(self):
        with pytest.raises(ValueError, match="sslmode"):
            PostgresStorageBackend(sslmode="verify")
        with pytest.raises(ValueError, match="sslrootcert"):
            PostgresStorageBackend(sslmode="prefer", sslrootcert="/ca.pem")

    @pytest.mark.parametrize(
        ("sslmode", "check_hostname"), [(None, True), ("verify-full", True), ("verify-ca", False)]
    )
    def test_sslrootcert_builds_a_verifying_context(self, sslmode, check_hostname):
        certifi = pytest.importorskip("certifi")
        backend = PostgresStorageBackend(sslmode=sslmode, sslrootcert=certifi.where())
        context = backend._connect_kwargs()["ssl"]
        assert isinstance(context, ssl.SSLContext)
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is check_hostname

    def test_tls_options_survive_config_round_trip(self):
        backend = PostgresStorageBackend(sslmode="verify-full", sslrootcert="/etc/ca.pem")
        config = storage_to_config(backend)
        assert config["sslmode"] == "verify-full"
        assert config["sslrootcert"] == "/etc/ca.pem"
        rebuilt = config_to_storage(config)
        assert rebuilt.sslmode == "verify-full" and rebuilt.sslrootcert == "/etc/ca.pem"

    def test_config_without_tls_options_is_unchanged(self, monkeypatch):
        monkeypatch.delenv("PYWORKFLOW_POSTGRES_SSLMODE", raising=False)
        monkeypatch.delenv("PYWORKFLOW_POSTGRES_SSLROOTCERT", raising=False)
        config = storage_to_config(PostgresStorageBackend())
        assert "sslmode" not in config and "sslrootcert" not in config
