"""Per-backend stream-run scoping of stream subscriptions.

Contract (``StorageBackend.get_waiting_steps``/``get_subscriptions_for_stream``):
scopes match exactly, ``None`` selects unscoped subscriptions only, and rows
carry their ``stream_run_id``. Backends that cannot persist a subscription's
scope refuse scoped subscriptions instead of mixing stream runs.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.streams.checkpoint import reset_checkpoint_backend
from pyworkflow.streams.decorator import stream_step
from pyworkflow.streams.emit import emit
from pyworkflow.streams.registry import clear_stream_registry

# Placeholder stored for unscoped signals where stream_run_id is NOT NULL
# (pyworkflow.storage.base.UNSCOPED_STREAM_RUN_ID).
UNSCOPED_STREAM_RUN_ID = "__none__"


@pytest.fixture(autouse=True)
def clean_registry():
    clear_stream_registry()
    reset_checkpoint_backend()
    yield
    clear_stream_registry()
    reset_checkpoint_backend()


async def _register_three(storage) -> None:
    await storage.register_stream_subscription("s", "sub_a", ["t"], stream_run_id="A")
    await storage.register_stream_subscription("s", "sub_b", ["t"], stream_run_id="B")
    await storage.register_stream_subscription("s", "sub_global", ["t"])


def _ids(rows) -> list[str]:
    return sorted(r["step_run_id"] for r in rows)


def test_unscoped_placeholder_constant():
    from pyworkflow.storage import base

    assert base.UNSCOPED_STREAM_RUN_ID == UNSCOPED_STREAM_RUN_ID


# ---------------------------------------------------------------------------
# Backends that persist the subscription scope
# ---------------------------------------------------------------------------


@pytest.fixture(params=["memory", "file"])
def scoped_storage(request, tmp_path):
    if request.param == "memory":
        return InMemoryStorageBackend()
    return FileStorageBackend(base_path=str(tmp_path / "data"))


class TestScopePersistingBackends:
    @pytest.mark.asyncio
    async def test_waiting_steps_match_scope_exactly(self, scoped_storage):
        await _register_three(scoped_storage)

        assert _ids(await scoped_storage.get_waiting_steps("s", "t", stream_run_id="A")) == [
            "sub_a"
        ]
        assert _ids(await scoped_storage.get_waiting_steps("s", "t", stream_run_id="B")) == [
            "sub_b"
        ]
        assert _ids(await scoped_storage.get_waiting_steps("s", "t", stream_run_id=None)) == [
            "sub_global"
        ]
        assert await scoped_storage.get_waiting_steps("s", "t", stream_run_id="C") == []

    @pytest.mark.asyncio
    async def test_rows_carry_their_scope(self, scoped_storage):
        await _register_three(scoped_storage)

        rows = await scoped_storage.get_waiting_steps("s", "t", stream_run_id="A")
        assert [r["stream_run_id"] for r in rows] == ["A"]
        rows = await scoped_storage.get_waiting_steps("s", "t")
        assert [r["stream_run_id"] for r in rows] == [None]

    @pytest.mark.asyncio
    async def test_reregistering_never_moves_or_resets_another_runs_subscription(
        self, scoped_storage
    ):
        await scoped_storage.register_stream_subscription("s", "step", ["t"], "A")
        await scoped_storage.update_subscription_status("s", "step", "running")
        await scoped_storage.register_stream_subscription("s", "step", ["t"], "B")
        assert await scoped_storage.get_waiting_steps("s", "t", "B") == []
        assert await scoped_storage.get_waiting_steps("s", "t", "A") == []  # still running

    @pytest.mark.asyncio
    async def test_legacy_unscoped_placeholder_reads_back_as_none(self, scoped_storage):
        await scoped_storage.register_stream_subscription("s", "global", ["t"])
        await scoped_storage.publish_signal(
            "legacy", "s", "t", {}, stream_run_id=UNSCOPED_STREAM_RUN_ID
        )
        [history] = await scoped_storage.get_signals("s")
        [pending] = await scoped_storage.get_pending_signals("s", "global")
        assert (history["stream_run_id"], pending["stream_run_id"]) == (None, None)


@pytest.mark.asyncio
async def test_file_registry_fallback_does_not_create_an_unknown_stream_run(tmp_path):
    from pyworkflow.streams.dispatcher import dispatch_signal
    from pyworkflow.streams.signal import Signal

    backend = FileStorageBackend(base_path=str(tmp_path / "data"))
    deliveries = []

    async def on_signal(signal, ctx):
        deliveries.append(signal.signal_id)

    @stream_step(stream="file_unknown", signals=["t"], on_signal=on_signal)
    async def receiver():
        pass

    await dispatch_signal(
        Signal(
            signal_id="sig_unknown", stream_id="file_unknown", signal_type="t", stream_run_id="X"
        ),
        backend,
    )
    assert deliveries == []
    assert await backend.get_waiting_steps("file_unknown", "t", stream_run_id="X") == []


class TestMemoryBackend:
    @pytest.mark.asyncio
    async def test_subscriptions_for_stream_match_scope_exactly(self):
        storage = InMemoryStorageBackend()
        await _register_three(storage)

        assert _ids(await storage.get_subscriptions_for_stream("s", "t", "A")) == ["sub_a"]
        assert _ids(await storage.get_subscriptions_for_stream("s", "t", None)) == ["sub_global"]

    @pytest.mark.asyncio
    async def test_subscription_states_scope(self):
        storage = InMemoryStorageBackend()
        await _register_three(storage)

        # A stream run's aggregate never includes unscoped subscriptions...
        assert _ids(await storage.get_subscription_states("s", "A")) == ["sub_a"]
        # ...while None enumerates every stream run (used by broadcast).
        assert _ids(await storage.get_subscription_states("s", None)) == [
            "sub_a",
            "sub_b",
            "sub_global",
        ]

    @pytest.mark.asyncio
    async def test_stream_parent_run_id_roundtrip(self):
        storage = InMemoryStorageBackend()
        assert await storage.get_stream_parent_run_id("s", "A") is None
        await storage.set_stream_parent_run_id("s", "A", "run_parent_a")
        assert await storage.get_stream_parent_run_id("s", "A") == "run_parent_a"
        assert await storage.get_stream_parent_run_id("s", "B") is None
        storage.clear()
        assert await storage.get_stream_parent_run_id("s", "A") is None

    @pytest.mark.asyncio
    async def test_stream_parent_run_id_is_first_writer_wins(self):
        storage = InMemoryStorageBackend()
        assert await storage.set_stream_parent_run_id("s", "A", "run_1") == "run_1"
        assert await storage.set_stream_parent_run_id("s", "A", "run_2") == "run_1"
        assert await storage.get_stream_parent_run_id("s", "A") == "run_1"

    @pytest.mark.asyncio
    async def test_reregistering_keeps_subscription_scope(self):
        storage = InMemoryStorageBackend()
        await storage.register_stream_subscription("s", "sub", ["t"], stream_run_id="A")
        await storage.register_stream_subscription("s", "sub", ["t"], stream_run_id="B")
        states = await storage.get_subscription_states("s")
        assert [st["stream_run_id"] for st in states] == ["A"]


class TestFileBackend:
    @pytest.mark.asyncio
    async def test_subscription_files_without_scope_are_unscoped(self, tmp_path):
        """Subscription files written before scopes were persisted have no
        ``stream_run_id`` key; they must not match any stream run."""
        import json

        storage = FileStorageBackend(base_path=str(tmp_path / "data"))
        legacy = {
            "stream_id": "s",
            "step_run_id": "sub_legacy",
            "signal_types": ["t"],
            "status": "waiting",
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        (storage.subscriptions_dir / "s__sub_legacy.json").write_text(json.dumps(legacy))

        assert await storage.get_waiting_steps("s", "t", stream_run_id="A") == []
        rows = await storage.get_waiting_steps("s", "t")
        assert [(r["step_run_id"], r["stream_run_id"]) for r in rows] == [("sub_legacy", None)]

    @pytest.mark.asyncio
    async def test_scoped_emit_only_reaches_its_stream_run(self, tmp_path):
        storage = FileStorageBackend(base_path=str(tmp_path / "data"))
        seen: list[tuple[str, str | None]] = []

        async def on_signal(signal, ctx):
            seen.append((ctx.run_id, signal.stream_run_id))

        @stream_step(stream="s", signals=["t"], on_signal=on_signal)
        async def listener():
            pass

        await _register_three(storage)
        await _emit_inline(storage, "A")
        await _emit_inline(storage, None)

        assert seen == [("sub_a", "A"), ("sub_global", None)]


async def _emit_inline(storage, scope):
    """emit() with inline dispatch: hide the Celery task module so emit()
    does not try to reach a broker from a unit test."""
    from unittest.mock import patch

    with patch.dict("sys.modules", {"pyworkflow.celery.tasks": None}):
        return await emit("s", "t", {"scope": scope}, storage=storage, stream_run_id=scope)


# ---------------------------------------------------------------------------
# Backends that cannot persist the subscription scope
# ---------------------------------------------------------------------------


def _sqlite_backend(tmp_path):
    pytest.importorskip("aiosqlite")
    from pyworkflow.storage.sqlite import SQLiteStorageBackend

    return SQLiteStorageBackend(db_path=str(tmp_path / "streams.db"))


def _mysql_backend(_tmp_path):
    pytest.importorskip("aiomysql")
    from pyworkflow.storage.mysql import MySQLStorageBackend

    return MySQLStorageBackend()


def _cassandra_backend(_tmp_path):
    pytest.importorskip("cassandra")
    from pyworkflow.storage.cassandra import CassandraStorageBackend

    return CassandraStorageBackend()


@pytest.fixture(params=["sqlite", "mysql", "cassandra"])
def unscoped_only_backend(request, tmp_path):
    factory = {
        "sqlite": _sqlite_backend,
        "mysql": _mysql_backend,
        "cassandra": _cassandra_backend,
    }[request.param]
    return factory(tmp_path)


class TestUnscopedOnlyBackends:
    @pytest.mark.asyncio
    async def test_scoped_subscription_is_refused(self, unscoped_only_backend):
        # Raised before any connection is touched.
        with pytest.raises(NotImplementedError, match="stream_run_id"):
            await unscoped_only_backend.register_stream_subscription(
                "s", "sub_a", ["t"], stream_run_id="A"
            )

    @pytest.mark.asyncio
    async def test_no_subscription_belongs_to_a_stream_run(self, unscoped_only_backend):
        assert await unscoped_only_backend.get_waiting_steps("s", "t", stream_run_id="A") == []


class TestSQLiteBackend:
    @pytest.mark.asyncio
    async def test_unscoped_stream_works_and_scoped_signals_do_not_leak(self, tmp_path):
        storage = _sqlite_backend(tmp_path)
        await storage.connect()
        try:
            seen: list[tuple[str, str | None]] = []

            async def on_signal(signal, ctx):
                seen.append((ctx.run_id, signal.stream_run_id))

            @stream_step(stream="s", signals=["t"], on_signal=on_signal)
            async def listener():
                pass

            await storage.register_stream_subscription("s", "sub_global", ["t"])

            # Scoped signal: the backend has no subscription in that stream
            # run (and refuses to create one), so nothing is delivered.
            await _emit_inline(storage, "A")
            assert seen == []

            # Unscoped signal: stored under the placeholder, delivered unscoped.
            sig = await _emit_inline(storage, None)
            assert sig.stream_run_id is None
            assert seen == [("sub_global", None)]
            # Stored under the placeholder, but read back as unscoped (None).
            rows = await storage.get_signals("s")
            assert sorted(r["stream_run_id"] or "" for r in rows) == ["", "A"]
            pending = await storage.get_pending_signals("s", "sub_global")
            assert all(r["stream_run_id"] != UNSCOPED_STREAM_RUN_ID for r in pending)
        finally:
            await storage.disconnect()


# ---------------------------------------------------------------------------
# PostgreSQL / Citus (SQL shape; Citus inherits these methods)
# ---------------------------------------------------------------------------


@pytest.fixture
def pg_backend():
    pytest.importorskip("asyncpg")
    from pyworkflow.storage.postgres import PostgresStorageBackend

    backend = PostgresStorageBackend()
    conn = AsyncMock()

    @asynccontextmanager
    async def acquire():
        yield conn

    pool = MagicMock()
    pool.acquire = acquire
    backend._pool = pool
    return backend, conn


def _sub_row(step_run_id, stream_run_id):
    return {
        "stream_id": "s",
        "step_run_id": step_run_id,
        "signal_types": '["t"]',
        "status": "waiting",
        "created_at": None,
        "stream_run_id": stream_run_id,
    }


class TestPostgresBackend:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_waiting_steps", "get_subscriptions_for_stream"])
    async def test_unscoped_query_selects_only_unscoped_rows(self, pg_backend, method):
        backend, conn = pg_backend
        conn.fetch = AsyncMock(return_value=[_sub_row("sub_global", None)])

        rows = await getattr(backend, method)("s", "t", stream_run_id=None)

        sql, *params = conn.fetch.call_args.args
        assert "stream_run_id IS NULL" in sql
        assert params == ["s", UNSCOPED_STREAM_RUN_ID]
        assert rows[0]["stream_run_id"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_waiting_steps", "get_subscriptions_for_stream"])
    async def test_scoped_query_filters_and_returns_scope(self, pg_backend, method):
        backend, conn = pg_backend
        conn.fetch = AsyncMock(return_value=[_sub_row("sub_a", "A")])

        rows = await getattr(backend, method)("s", "t", stream_run_id="A")

        sql, *params = conn.fetch.call_args.args
        assert "stream_run_id = $2" in sql
        assert params == ["s", "A"]
        assert rows[0]["stream_run_id"] == "A"

    # Ownership writes (claim, hook link, registration, create_stream_run)
    # run in a transaction under a per-stream-run advisory lock; they are
    # covered against a real database in
    # tests/integration/test_stream_scoping_postgres.py.

    @pytest.mark.asyncio
    async def test_returned_signal_scope_hides_placeholder(self, pg_backend):
        backend, conn = pg_backend
        row = {
            "signal_id": "sig",
            "stream_id": "s",
            "signal_type": "t",
            "payload": "{}",
            "published_at": None,
            "sequence": 0,
            "source_run_id": None,
            "stream_run_id": UNSCOPED_STREAM_RUN_ID,
            "metadata": "{}",
        }
        conn.fetch = AsyncMock(return_value=[row])
        rows = await backend.get_signals("s")
        assert rows[0]["stream_run_id"] is None

    @pytest.mark.asyncio
    async def test_get_stream_parent_run_id(self, pg_backend):
        backend, conn = pg_backend
        conn.fetchrow = AsyncMock(return_value={"parent_run_id": "run_parent"})
        assert await backend.get_stream_parent_run_id("s", "A") == "run_parent"
        sql, *params = conn.fetchrow.call_args.args
        assert "parent_run_id IS NOT NULL" in sql
        assert params == ["s", "A"]

        conn.fetchrow = AsyncMock(return_value=None)
        assert await backend.get_stream_parent_run_id("s", "B") is None


# ---------------------------------------------------------------------------
# DynamoDB
# ---------------------------------------------------------------------------


@pytest.fixture
def dynamo_backend():
    pytest.importorskip("aiobotocore")
    from pyworkflow.storage.dynamodb import DynamoDBStorageBackend

    backend = DynamoDBStorageBackend()
    client = AsyncMock()

    @asynccontextmanager
    async def get_client():
        yield client

    backend._get_client = get_client
    return backend, client


class TestDynamoDBBackend:
    @pytest.mark.asyncio
    async def test_register_persists_scope(self, dynamo_backend):
        backend, client = dynamo_backend
        await backend.register_stream_subscription("s", "sub_a", ["t"], stream_run_id="A")
        assert client.put_item.call_args.kwargs["Item"]["stream_run_id"] == {"S": "A"}

        await backend.register_stream_subscription("s", "sub_global", ["t"])
        assert "stream_run_id" not in client.put_item.call_args.kwargs["Item"]

    @pytest.mark.asyncio
    async def test_waiting_steps_match_scope_exactly(self, dynamo_backend):
        backend, client = dynamo_backend

        def item(step_run_id, scope):
            raw = {
                "stream_id": {"S": "s"},
                "step_run_id": {"S": step_run_id},
                "signal_types": {"S": '["t"]'},
                "status": {"S": "waiting"},
                "created_at": {"S": "2026-01-01T00:00:00+00:00"},
            }
            if scope is not None:
                raw["stream_run_id"] = {"S": scope}
            return raw

        client.query = AsyncMock(
            return_value={
                "Items": [item("sub_a", "A"), item("sub_b", "B"), item("sub_global", None)]
            }
        )

        rows = await backend.get_waiting_steps("s", "t", stream_run_id="A")
        assert [(r["step_run_id"], r["stream_run_id"]) for r in rows] == [("sub_a", "A")]
        rows = await backend.get_waiting_steps("s", "t")
        assert [(r["step_run_id"], r["stream_run_id"]) for r in rows] == [("sub_global", None)]

    @pytest.mark.asyncio
    async def test_pending_signals_carry_scope(self, dynamo_backend):
        backend, client = dynamo_backend
        client.get_item = AsyncMock(
            side_effect=[
                {"Item": {"signal_types": {"S": '["t"]'}}},  # subscription
                {},  # signal not acknowledged
            ]
        )
        client.query = AsyncMock(
            return_value={
                "Items": [
                    {
                        "entity_type": {"S": "signal"},
                        "signal_id": {"S": "sig"},
                        "stream_id": {"S": "s"},
                        "signal_type": {"S": "t"},
                        "payload": {"S": "{}"},
                        "published_at": {"S": "2026-01-01T00:00:00+00:00"},
                        "sequence": {"S": "0"},
                        "stream_run_id": {"S": "A"},
                    }
                ]
            }
        )

        rows = await backend.get_pending_signals("s", "sub_a")

        assert [r["stream_run_id"] for r in rows] == ["A"]


# ---------------------------------------------------------------------------
# Cassandra (query shape against a fake session)
# ---------------------------------------------------------------------------


class _FakeCassandraSession:
    def __init__(self, results):
        self.calls: list[tuple[str, tuple]] = []
        self._results = list(results)

    def execute(self, statement, params=()):
        self.calls.append((statement.query_string, params))
        result = self._results.pop(0) if self._results else []
        rows = MagicMock()
        rows.one.return_value = result[0] if result else None
        rows.__iter__ = lambda _self: iter(result)
        return rows


class TestCassandraBackend:
    @pytest.mark.asyncio
    async def test_publish_restricts_the_full_partition_key(self):
        backend = _cassandra_backend(None)
        session = _FakeCassandraSession([[MagicMock(max_seq=4)], []])
        backend._ensure_connected = lambda: session

        seq = await backend.publish_signal("sig", "s", "t", {}, stream_run_id=None)

        query, params = session.calls[0]
        assert "stream_id = %s AND stream_run_id = %s" in query
        assert params == ("s", UNSCOPED_STREAM_RUN_ID)
        assert seq == 5

    @pytest.mark.asyncio
    async def test_pending_signals_are_valid_cql_and_carry_scope(self):
        from types import SimpleNamespace

        backend = _cassandra_backend(None)

        def sig(signal_id, seq, scope):
            return SimpleNamespace(
                signal_id=signal_id,
                stream_id="s",
                signal_type="t",
                payload="{}",
                published_at=None,
                sequence=seq,
                source_run_id=None,
                stream_run_id=scope,
                metadata="{}",
            )

        session = _FakeCassandraSession(
            [
                [SimpleNamespace(signal_types='["t"]')],
                [sig("sig_2", 2, "A"), sig("sig_1", 1, UNSCOPED_STREAM_RUN_ID)],
                [],  # sig_1 not acknowledged
                [],  # sig_2 not acknowledged
            ]
        )
        backend._ensure_connected = lambda: session

        rows = await backend.get_pending_signals("s", "sub_global")

        query = session.calls[1][0]
        assert "ALLOW FILTERING" in query
        assert "ORDER BY" not in query
        assert [(r["signal_id"], r["stream_run_id"]) for r in rows] == [
            ("sig_1", None),
            ("sig_2", "A"),
        ]


# ---------------------------------------------------------------------------
# Broadcast on backends that cannot enumerate stream runs
# ---------------------------------------------------------------------------


class TestBroadcastSupport:
    @pytest.mark.asyncio
    async def test_scope_capable_backend_without_enumeration_refuses_broadcast(self, tmp_path):
        storage = FileStorageBackend(base_path=str(tmp_path / "data"))
        await storage.register_stream_subscription("s", "sub_a", ["t"], stream_run_id="A")

        with pytest.raises(NotImplementedError, match="broadcast"):
            await emit("s", "t", {}, storage=storage, broadcast=True)

    @pytest.mark.asyncio
    async def test_unscoped_only_backend_broadcasts_one_unscoped_copy(self, tmp_path):
        from unittest.mock import patch

        storage = _sqlite_backend(tmp_path)
        await storage.connect()
        try:
            with patch.dict("sys.modules", {"pyworkflow.celery.tasks": None}):
                signals = await emit("s", "t", {}, storage=storage, broadcast=True)
            assert [sig.stream_run_id for sig in signals] == [None]
        finally:
            await storage.disconnect()


class TestDynamoDBRegistration:
    @pytest.mark.asyncio
    async def test_registration_is_conditional_on_scope(self, dynamo_backend):
        backend, client = dynamo_backend
        await backend.register_stream_subscription("s", "sub_a", ["t"], stream_run_id="A")
        kwargs = client.put_item.call_args.kwargs
        assert kwargs["ConditionExpression"] == (
            "attribute_not_exists(PK) OR stream_run_id = :scope"
        )
        assert kwargs["ExpressionAttributeValues"] == {":scope": {"S": "A"}}

    @pytest.mark.asyncio
    async def test_other_runs_subscription_is_left_alone(self, dynamo_backend):
        from botocore.exceptions import ClientError

        backend, client = dynamo_backend
        client.put_item = AsyncMock(
            side_effect=ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}}, "PutItem"
            )
        )
        await backend.register_stream_subscription("s", "sub_a", ["t"], stream_run_id="B")
