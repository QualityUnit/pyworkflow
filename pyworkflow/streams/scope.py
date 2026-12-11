"""
Stream-run scope helpers.

A ``stream_run_id`` is the isolation boundary between runs of the same
stream workflow (typically one per tenant/job). Signal delivery always
matches scopes exactly:

- a signal scoped to ``X`` reaches only subscriptions scoped to ``X``;
- an unscoped signal (``None``) reaches only unscoped subscriptions;
- fan-out across stream runs requires ``emit(..., broadcast=True)``, which
  publishes one scoped copy per live stream run.
"""

from typing import Any

from pyworkflow.storage.base import UNSCOPED_STREAM_RUN_ID


def normalize_stream_run_id(value: Any) -> str | None:
    """Map every representation of "unscoped" to ``None``."""
    if value is None or value == "" or value == UNSCOPED_STREAM_RUN_ID:
        return None
    return str(value)


def same_scope(a: Any, b: Any) -> bool:
    """Whether two stream-run scopes are the same (``None`` only matches ``None``)."""
    return normalize_stream_run_id(a) == normalize_stream_run_id(b)
