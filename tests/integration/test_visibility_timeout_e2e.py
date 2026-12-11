"""
End-to-end test: broker visibility-timeout redelivery must not run work twice (#821).

With the Redis transport, a message that stays unacknowledged longer than the
``visibility_timeout`` is restored to its queue and delivered again, flagged as
redelivered. That happens to ETA (countdown) messages, which a worker holds
unacked until they are due, and to long-running ``acks_late`` tasks. The
restored copy must not execute a step that the original delivery is still
running, or has already run.

The test scales ``visibility_timeout`` down to 8 s and, from the test process,
runs the same restore that every live worker runs periodically
(``QoS.restore_visible``), so each scenario takes seconds instead of hours.

Scenarios (each side-effecting step must start exactly once, never overlap
another execution, and the run must finish without a recovery):
- a durable sleep longer than the timeout, followed by an inline step
- an inline step longer than the timeout, in the start task and in a resume task
- a dispatched step longer than the timeout
- a step retry whose ``retry_after`` is longer than the timeout
- a child workflow whose inline step is longer than the timeout

Requires Redis (PYWORKFLOW_E2E_REDIS, default redis://localhost:6379); uses
broker db 12 and a temp FileStorageBackend shared across processes. Marked
slow (boots real workers).
"""

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REDIS = os.environ.get("PYWORKFLOW_E2E_REDIS", "redis://localhost:6379").rstrip("/")

try:
    import redis as _redis

    _redis.from_url(f"{REDIS}/0").ping()
    REDIS_AVAILABLE = True
except Exception:
    REDIS_AVAILABLE = False

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.skipif(not REDIS_AVAILABLE, reason="Redis not available"),
]

BROKER = f"{REDIS}/12"
VT = 8
APP_MODULE = "_visibility_timeout_e2e_app"
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
_RUN_ID_RE = re.compile(r"run_[0-9a-f]{16}")


def _wait_for(predicate, timeout: float, interval: float = 0.25) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class _Restorer:
    """Run kombu's visibility restore every couple of seconds, like a busy worker fleet."""

    def __init__(self) -> None:
        from kombu import Connection

        self._conn = Connection(BROKER, transport_options={"visibility_timeout": VT})
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self.restored_rounds = 0

    def _loop(self) -> None:
        qos = self._conn.default_channel.qos
        while not self._stop.wait(2):
            with contextlib.suppress(Exception):
                qos.restore_visible(num=1000, interval=1)
                self.restored_rounds += 1

    def __enter__(self) -> "_Restorer":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=10)
        self._conn.release()


class _Cluster:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.storage_path = str(tmp_path / "storage")
        self.markers = tmp_path / "markers"
        self.markers.mkdir()
        self.env = os.environ.copy()
        self.env.update(
            {
                "PYWORKFLOW_CELERY_BROKER": BROKER,
                "E2E_VT": str(VT),
                "E2E_SLEEP_S": "30",
                "E2E_LONG_S": "25",
                "E2E_RETRY_S": "30",
                "E2E_STORAGE_PATH": self.storage_path,
                "E2E_MARKER_DIR": str(self.markers),
                "PYTHONPATH": _APP_DIR + os.pathsep + os.environ.get("PYTHONPATH", ""),
            }
        )
        self.env.pop("PYWORKFLOW_CELERY_RESULT_BACKEND", None)
        self.workers: dict[str, subprocess.Popen] = {}
        self._logs: list = []

    def spawn(self, name: str) -> None:
        log = open(self.tmp_path / f"worker_{name}.log", "w")  # noqa: SIM115
        self._logs.append(log)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "celery",
                "-A",
                APP_MODULE,
                "worker",
                "-n",
                f"{name}@e2e",
                "-c",
                "3",
                "-Q",
                "pyworkflow.default,pyworkflow.steps,pyworkflow.workflows,pyworkflow.schedules",
                "--loglevel=INFO",
            ],
            env={**self.env, "HOSTNAME": name},
            cwd=_APP_DIR,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.workers[name] = proc
        assert _wait_for(lambda: (self.markers / f"ready-{name}").exists(), 60), (
            f"worker {name} never became ready\n{self.logs()}"
        )

    def start(self, workflow_name: str, tag: str) -> str:
        started = subprocess.run(
            [sys.executable, "_visibility_timeout_e2e_driver.py", workflow_name, tag],
            env=self.env,
            cwd=_APP_DIR,
            capture_output=True,
            text=True,
            timeout=60,
        )
        m = _RUN_ID_RE.search(started.stdout + started.stderr)
        assert m, f"no run id:\n{started.stdout}\n{started.stderr}"
        return m.group(0)

    def _run_and_events(self, run_id: str):
        from pyworkflow.storage.file import FileStorageBackend

        async def _get():
            storage = FileStorageBackend(base_path=self.storage_path)
            return await storage.get_run(run_id), await storage.get_events(run_id)

        return asyncio.run(_get())

    def run_status(self, run_id: str) -> str:
        run, _ = self._run_and_events(run_id)
        return run.status.value if run else "NONE"

    def executions(self, tag: str) -> list[dict]:
        path = self.markers / "executions.jsonl"
        if not path.exists():
            return []
        records = [json.loads(line) for line in path.read_text().splitlines()]
        return [r for r in records if r["tag"] == tag]

    def logs(self) -> str:
        return "\n".join(
            f"--- {p.name} ---\n{p.read_text()[-20000:]}"
            for p in sorted(self.tmp_path.glob("worker_*.log"))
        )

    def close(self) -> None:
        for proc in self.workers.values():
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=10)
        for log in self._logs:
            log.close()


@pytest.fixture
def cluster(tmp_path):
    _redis.from_url(BROKER).flushdb()
    c = _Cluster(tmp_path)
    try:
        c.spawn("w1")
        c.spawn("w2")
        yield c
    finally:
        c.close()


def _assert_ran_once_each_attempt(cluster: _Cluster, run_id: str, tag: str, attempts: int) -> None:
    run, events = cluster._run_and_events(run_id)
    records = cluster.executions(tag)
    starts = [r for r in records if r["event"] == "start"]
    ends = [r for r in records if r["event"] == "end"]
    detail = (
        f"executions={records}\n"
        f"events={[(e.sequence, e.type.value, e.data.get('reason')) for e in events]}\n"
        f"{cluster.logs()}"
    )
    assert len(starts) == attempts, f"expected {attempts} execution(s), got {len(starts)}\n{detail}"
    # No two executions may overlap in time.
    spans = sorted(
        (s["t"], next((e["t"] for e in ends if e["pid"] == s["pid"] and e["t"] >= s["t"]), 1e18))
        for s in starts
    )
    for (_, end_a), (start_b, _) in zip(spans, spans[1:], strict=False):
        assert start_b >= end_a, f"executions overlapped\n{detail}"
    assert run is not None and run.status.value == "completed", detail
    assert run.recovery_attempts == 0, detail
    interrupted = [e for e in events if e.type.value == "workflow.interrupted"]
    assert not interrupted, f"spurious recovery\n{detail}"
    completed = [e for e in events if e.type.value == "workflow.completed"]
    assert len(completed) == 1, detail


@pytest.mark.parametrize(
    ("workflow_name", "attempts", "timeout"),
    [
        ("vt_sleep_then_charge", 1, 90),
        ("vt_two_sleeps", 1, 90),
        ("vt_long_inline", 1, 90),
        ("vt_resume_long_inline", 1, 90),
        ("vt_long_dispatched", 1, 90),
        ("vt_retry", 2, 120),
        ("vt_parent", 1, 120),
    ],
)
def test_work_longer_than_visibility_timeout_runs_once(
    cluster: _Cluster, workflow_name: str, attempts: int, timeout: float
) -> None:
    tag = workflow_name
    with _Restorer():
        run_id = cluster.start(workflow_name, tag)
        finished = _wait_for(
            lambda: cluster.run_status(run_id) in ("completed", "failed", "cancelled"),
            timeout,
            interval=1,
        )
        # Let any straggling duplicate copies fire before counting.
        time.sleep(VT + 4)
    assert finished, f"run did not finish: {cluster.run_status(run_id)}\n{cluster.logs()}"
    _assert_ran_once_each_attempt(cluster, run_id, tag, attempts)

    # Splitting long countdowns into hops must not shorten them.
    starts = [r for r in cluster.executions(tag) if r["event"] == "start"]
    ends = [r for r in cluster.executions(tag) if r["event"] == "end"]
    if workflow_name == "vt_sleep_then_charge":
        _, events = cluster._run_and_events(run_id)
        slept_at = next(e for e in events if e.type.value == "sleep.started").timestamp
        assert starts[0]["t"] - slept_at.timestamp() >= 30 - 0.5
    if workflow_name == "vt_two_sleeps":
        _, events = cluster._run_and_events(run_id)
        sleeps = [e for e in events if e.type.value == "sleep.started"]
        assert len(sleeps) == 2
        assert starts[0]["t"] - sleeps[0].timestamp.timestamp() >= 2 * 12 - 0.5
    if workflow_name == "vt_retry":
        assert starts[1]["t"] - ends[0]["t"] >= 30 - 0.5
