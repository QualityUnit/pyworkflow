"""
Test configuration and fixtures for unit tests.
"""

import threading
import time

import pytest


@pytest.fixture(autouse=True)
def reset_global_registry():
    """Reset the global registry before each test to ensure test isolation."""
    from pyworkflow.core.registry import _registry

    # Store original state
    original_workflows = _registry._workflows.copy()
    original_steps = _registry._steps.copy()

    # Clear registry for test
    _registry._workflows.clear()
    _registry._steps.clear()

    yield

    # Restore original state (or clear again)
    _registry._workflows.clear()
    _registry._steps.clear()
    _registry._workflows.update(original_workflows)
    _registry._steps.update(original_steps)


@pytest.fixture(autouse=True)
def reset_workflow_context():
    """Ensure no workflow context leaks between tests."""
    from pyworkflow.context import set_context

    # Clear any existing context before test
    set_context(None)

    yield

    # Clear context after test
    set_context(None)


class FakeRedis:
    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float | None]] = {}
        self._lock = threading.Lock()

    def _live(self, key: str) -> str | None:
        item = self._data.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and time.monotonic() >= expires:
            del self._data[key]
            return None
        return value

    def set(self, key, value, nx=False, px=None, ex=None):
        with self._lock:
            if nx and self._live(key) is not None:
                return None
            ttl = px / 1000 if px is not None else ex
            self._data[key] = (str(value), time.monotonic() + ttl if ttl is not None else None)
            return True

    def get(self, key):
        with self._lock:
            return self._live(key)

    def exists(self, key):
        with self._lock:
            return int(self._live(key) is not None)

    def eval(self, script, numkeys, *keys_and_args):
        keys, args = keys_and_args[:numkeys], keys_and_args[numkeys:]
        key, token = keys[0], args[0]
        with self._lock:
            if self._live(key) != token:
                return 0
            if "pexpire" in script:
                self._data[key] = (token, time.monotonic() + int(args[1]) / 1000)
            elif "'set'" in script:
                self._data[keys[1]] = ("1", time.monotonic() + int(args[1]))
            else:
                del self._data[key]
            return 1


class FakeBackend:
    def __init__(self) -> None:
        self.redis = FakeRedis()

    def _execute_with_refresh(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    # The singleton-lock surface of RedisLockBackend.
    def lock(self, lock_key, task_id, expiry=None):
        return bool(self.redis.set(lock_key, task_id, nx=True, ex=expiry))

    def unlock(self, lock_key):
        with self.redis._lock:
            self.redis._data.pop(lock_key, None)

    def get(self, lock_key):
        return self.redis.get(lock_key)


@pytest.fixture
def fake_lock_backend():
    """Factory for an in-memory stand-in of the singleton-lock Redis backend."""
    return FakeBackend
