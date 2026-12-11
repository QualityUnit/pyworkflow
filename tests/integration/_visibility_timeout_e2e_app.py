"""
Standalone Celery app + workflows for the visibility-timeout E2E test (#821).

Workers run ``celery -A _visibility_timeout_e2e_app worker``; the driver
(``_visibility_timeout_e2e_driver.py``) starts runs. The broker
``visibility_timeout`` is scaled down to $E2E_VT seconds so the test can make
the Redis transport restore unacked messages (ETA countdowns and long-running
acks_late tasks) without waiting an hour.

Every side-effecting step appends a line to $E2E_MARKER_DIR/executions.jsonl,
tagged with the worker and pid, so the test can count executions and check
whether two of them overlapped in time.
"""

import asyncio
import json
import os
import time
from pathlib import Path

from celery.signals import worker_ready

import pyworkflow
from pyworkflow import RetryableError, sleep, step, workflow
from pyworkflow.celery.app import celery_app
from pyworkflow.primitives.child_workflow import start_child_workflow
from pyworkflow.storage.file import FileStorageBackend

VT = int(os.environ.get("E2E_VT", "8"))
SLEEP_S = int(os.environ.get("E2E_SLEEP_S", "30"))
LONG_S = float(os.environ.get("E2E_LONG_S", "25"))
RETRY_S = int(os.environ.get("E2E_RETRY_S", "30"))
TWO_SLEEPS_S = int(os.environ.get("E2E_TWO_SLEEPS_S", "12"))

# Scaled-down visibility timeout; everything else is the library default.
celery_app.conf.broker_transport_options = {"visibility_timeout": VT}
pyworkflow.configure(
    storage=FileStorageBackend(base_path=os.environ["E2E_STORAGE_PATH"]),
    default_runtime="celery",
    default_durable=True,
)
app = celery_app


def _marker_dir() -> Path:
    d = Path(os.environ["E2E_MARKER_DIR"])
    d.mkdir(parents=True, exist_ok=True)
    return d


def _record(event: str, tag: str, **extra: object) -> None:
    line = json.dumps(
        {
            "t": time.time(),
            "event": event,
            "tag": tag,
            "worker": os.environ.get("HOSTNAME", "?"),
            "pid": os.getpid(),
            **extra,
        }
    )
    with open(_marker_dir() / "executions.jsonl", "a") as f:
        f.write(line + "\n")


@worker_ready.connect
def _mark_ready(**_):
    (_marker_dir() / f"ready-{os.environ.get('HOSTNAME', '?')}").write_text("1")


async def _work(tag: str, seconds: float) -> None:
    """Run for `seconds`, announcing the start so the test can time the restore."""
    _record("start", tag)
    (_marker_dir() / f"started-{tag}").write_text(str(time.time()))
    deadline = time.time() + seconds
    while time.time() < deadline:
        await asyncio.sleep(0.25)
    _record("end", tag)


@step(force_local=True, max_retries=0)
async def charge(tag: str) -> str:
    await _work(tag, 3)
    return f"charged-{tag}"


@step(force_local=True, max_retries=0)
async def long_inline(tag: str) -> str:
    await _work(tag, LONG_S)
    return f"long-{tag}"


@step(max_retries=0)
async def long_dispatched(tag: str) -> str:
    await _work(tag, LONG_S)
    return f"dispatched-{tag}"


@step(max_retries=2)
async def flaky(tag: str) -> str:
    """Fails its first attempt with a retry_after longer than the visibility timeout."""
    log = _marker_dir() / "executions.jsonl"
    earlier = [
        r
        for r in (
            json.loads(line) for line in (log.read_text().splitlines() if log.exists() else [])
        )
        if r["tag"] == tag and r["event"] == "start"
    ]
    await _work(tag, 2)
    if not earlier:
        raise RetryableError("first attempt fails", retry_after=RETRY_S)
    return f"flaky-{tag}"


@workflow(durable=True)
async def vt_sleep_then_charge(tag: str) -> str:
    await sleep(SLEEP_S)
    return await charge(tag)


@workflow(durable=True)
async def vt_two_sleeps(tag: str) -> str:
    # The second deadline is scheduled by the resume of the first one.
    await sleep(TWO_SLEEPS_S)
    await sleep(TWO_SLEEPS_S)
    return await charge(tag)


@workflow(durable=True)
async def vt_long_inline(tag: str) -> str:
    return await long_inline(tag)


@workflow(durable=True)
async def vt_resume_long_inline(tag: str) -> str:
    await sleep(1)
    return await long_inline(tag)


@workflow(durable=True)
async def vt_long_dispatched(tag: str) -> str:
    return await long_dispatched(tag)


@workflow(durable=True)
async def vt_retry(tag: str) -> str:
    return await flaky(tag)


@workflow(durable=True)
async def vt_child(tag: str) -> str:
    return await long_inline(tag)


@workflow(durable=True)
async def vt_parent(tag: str) -> str:
    return await start_child_workflow(vt_child, tag, wait_for_completion=True)
