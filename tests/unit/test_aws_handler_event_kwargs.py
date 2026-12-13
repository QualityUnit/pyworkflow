"""
The AWS Lambda handler checks the event against the workflow signature (#851).

The event is caller-controlled JSON. Keys starting with "_" are rejected, keys
the workflow doesn't accept are dropped, required arguments must be present,
and values must match the parameters' annotations.
"""

import sys
import types
from datetime import datetime
from typing import Any

import pytest
from pydantic import BaseModel

from pyworkflow.aws.event_kwargs import EventSignature, InvalidWorkflowEventError
from pyworkflow.aws.testing import MockDurableContext


@pytest.fixture
def make_handler(monkeypatch: pytest.MonkeyPatch):
    """Build handlers as if the AWS SDK were installed (its decorator a no-op)."""
    sdk = types.ModuleType("aws_durable_execution_sdk_python")
    sdk.durable_execution = lambda f: f  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aws_durable_execution_sdk_python", sdk)

    from pyworkflow.aws.handler import aws_workflow_handler

    def build(fn: Any) -> Any:
        handler = aws_workflow_handler(fn)
        return lambda event: handler(event, MockDurableContext())

    return build


class Order(BaseModel):
    order_id: str
    quantity: int


def test_known_keys_are_passed_and_unknown_keys_dropped(make_handler) -> None:
    received: dict[str, Any] = {}

    async def wf(order_id: str, quantity: int = 1) -> str:
        received.update(order_id=order_id, quantity=quantity)
        return "ok"

    handler = make_handler(wf)

    assert handler({"order_id": "o-1", "quantity": 3, "extra": "ignored"}) == "ok"
    assert received == {"order_id": "o-1", "quantity": 3}


def test_sync_workflow_gets_checked_kwargs(make_handler) -> None:
    def wf(name: str) -> str:
        return f"hi {name}"

    assert make_handler(wf)({"name": "a", "other": 1}) == "hi a"


@pytest.mark.parametrize(
    "key", ["_tracing_config", "_workflow_run_strategy", "_pyworkflow_step_id", "_anything"]
)
def test_underscore_keys_are_rejected_even_with_var_kwargs(make_handler, key: str) -> None:
    called = []

    async def wf(**kwargs: Any) -> None:
        called.append(kwargs)

    with pytest.raises(InvalidWorkflowEventError, match="reserved"):
        make_handler(wf)({key: "x", "data": 1})
    assert called == []


def test_var_kwargs_workflow_receives_all_public_keys(make_handler) -> None:
    async def wf(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    assert make_handler(wf)({"a": 1, "b": [2]}) == {"a": 1, "b": [2]}


def test_missing_required_argument_is_reported(make_handler) -> None:
    async def wf(order_id: str) -> None:
        return None

    with pytest.raises(InvalidWorkflowEventError, match="missing required argument.*order_id"):
        make_handler(wf)({"unrelated": 1})


@pytest.mark.parametrize(
    "event",
    [
        {"order_id": 5, "quantity": 1},
        {"order_id": "o", "quantity": "5"},
        {"order_id": "o", "quantity": None},
        {"order_id": "o", "quantity": True},
    ],
)
def test_values_must_match_annotations(make_handler, event: dict[str, Any]) -> None:
    async def wf(order_id: str, quantity: int) -> None:
        return None

    with pytest.raises(InvalidWorkflowEventError, match="wrong type"):
        make_handler(wf)(event)


def test_json_shaped_values_for_rich_annotations_are_accepted(make_handler) -> None:
    received: dict[str, Any] = {}

    async def wf(order: Order, when: datetime, tags: list[str] | None = None) -> None:
        received.update(order=order, when=when, tags=tags)

    event = {"order": {"order_id": "o", "quantity": 2}, "when": "2026-01-01T00:00:00Z"}
    make_handler(wf)(event)

    # Values are checked, not converted: the workflow sees the event's JSON values.
    assert received == {"order": event["order"], "when": event["when"], "tags": None}

    with pytest.raises(InvalidWorkflowEventError, match="wrong type.*order"):
        make_handler(wf)({"order": {"order_id": "o"}, "when": "2026-01-01T00:00:00Z"})


def test_unvalidatable_annotation_is_not_type_checked(make_handler) -> None:
    class Custom:
        pass

    async def wf(thing: Custom) -> Any:
        return thing

    assert make_handler(wf)({"thing": {"a": 1}}) == {"a": 1}


def test_string_annotations_are_resolved() -> None:
    namespace: dict[str, Any] = {}
    exec("async def wf(count: 'int') -> None:\n    return None\n", namespace)

    signature = EventSignature.from_workflow(namespace["wf"])
    with pytest.raises(InvalidWorkflowEventError, match="wrong type"):
        signature.kwargs_from_event({"count": "1"})


@pytest.mark.parametrize("event", [["a"], "text", 5])
def test_non_object_event_is_rejected(make_handler, event: Any) -> None:
    async def wf() -> None:
        return None

    with pytest.raises(InvalidWorkflowEventError, match="must be a JSON object"):
        make_handler(wf)(event)


def test_empty_or_null_event_calls_workflow_without_arguments(make_handler) -> None:
    async def wf(flag: bool = False) -> bool:
        return flag

    handler = make_handler(wf)
    assert handler({}) is False
    assert handler(None) is False


def test_decorated_workflow_is_checked_against_the_original_signature(make_handler) -> None:
    from pyworkflow import workflow

    @workflow(name="aws_event_kwargs_decorated")
    async def wf(order_id: str) -> str:
        return order_id

    handler = make_handler(wf)
    assert handler({"order_id": "o-9", "ignored": True}) == "o-9"
    with pytest.raises(InvalidWorkflowEventError, match="wrong type"):
        handler({"order_id": 9})


def test_rejected_names_are_echoed_bounded() -> None:
    async def wf(**kwargs: Any) -> None:
        return None

    event = {f"_{'x' * 500}{i}": i for i in range(20)}
    with pytest.raises(InvalidWorkflowEventError) as excinfo:
        EventSignature.from_workflow(wf).kwargs_from_event(event)
    message = str(excinfo.value)
    assert "and 15 more" in message
    assert len(message) < 600


def test_unresolvable_string_annotations_skip_type_checks_only() -> None:
    namespace: dict[str, Any] = {}
    exec("async def wf(count: 'NotDefined', n: int = 0) -> None:\n    return None\n", namespace)

    signature = EventSignature.from_workflow(namespace["wf"])
    assert signature.kwargs_from_event({"count": "anything", "extra": 1}) == {"count": "anything"}
    with pytest.raises(InvalidWorkflowEventError, match="missing required"):
        signature.kwargs_from_event({})
