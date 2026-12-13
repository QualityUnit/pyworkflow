"""
Turn an AWS Lambda event into keyword arguments for a workflow.

The Lambda event is caller-controlled JSON. Passing it straight through as
``workflow_fn(**event)`` lets any key reach the workflow, including engine
kwargs (names starting with ``_``) that the workflow never declared. This
module checks the event against the workflow's signature first:

- keys starting with ``_`` are rejected;
- keys the workflow does not accept are dropped (and logged by name), unless
  the workflow takes ``**kwargs``;
- required arguments must be present;
- each value is checked against the parameter's type annotation, where
  Pydantic can build a validator for it, as JSON input in strict mode. The
  value itself is passed on unchanged.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from pydantic import TypeAdapter, ValidationError

_VARIADIC_KINDS = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
_BY_KEYWORD = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)

_MAX_ECHOED_NAMES = 5
_MAX_ECHOED_NAME_LENGTH = 64


class InvalidWorkflowEventError(ValueError):
    """The Lambda event does not fit the workflow's signature."""


def _format_names(names: list[str]) -> str:
    """Render caller-supplied names for a message, bounded in size."""
    shown = ", ".join(repr(name[:_MAX_ECHOED_NAME_LENGTH]) for name in names[:_MAX_ECHOED_NAMES])
    hidden = len(names) - _MAX_ECHOED_NAMES
    return f"{shown} and {hidden} more" if hidden > 0 else shown


@dataclass
class EventSignature:
    """What a workflow accepts by keyword, read once from its signature."""

    workflow_name: str
    accepts_any_keyword: bool
    by_keyword: frozenset[str]
    required: tuple[str, ...]
    validators: dict[str, TypeAdapter[Any]] = field(default_factory=dict)

    @classmethod
    def from_workflow(cls, workflow_fn: Callable[..., Any]) -> EventSignature:
        """
        Read a workflow's signature.

        Raises:
            InvalidWorkflowEventError: If the signature cannot be inspected.
        """
        name = getattr(workflow_fn, "__name__", "unknown_workflow")
        target = inspect.unwrap(workflow_fn)
        try:
            signature = inspect.signature(target, eval_str=True)
        except Exception:
            # String annotations that can't be evaluated stay strings and are
            # not type-checked.
            try:
                signature = inspect.signature(target)
            except (TypeError, ValueError) as e:
                raise InvalidWorkflowEventError(
                    f"Cannot inspect the arguments of workflow '{name}'"
                ) from e

        params = list(signature.parameters.values())
        by_keyword = frozenset(p.name for p in params if p.kind in _BY_KEYWORD)
        # A required positional-only parameter can never come from the event,
        # so it always counts as missing.
        required = tuple(
            p.name
            for p in params
            if p.kind not in _VARIADIC_KINDS and p.default is inspect.Parameter.empty
        )
        validators: dict[str, TypeAdapter[Any]] = {}
        for p in params:
            if p.kind not in _BY_KEYWORD or p.annotation is inspect.Parameter.empty:
                continue
            if isinstance(p.annotation, str):
                continue
            try:
                validators[p.name] = TypeAdapter(p.annotation)
            except Exception:
                # No validator for this annotation (e.g. an arbitrary class).
                continue

        return cls(
            workflow_name=name,
            accepts_any_keyword=any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params),
            by_keyword=by_keyword,
            required=required,
            validators=validators,
        )

    def kwargs_from_event(self, event: Any) -> dict[str, Any]:
        """
        Check a Lambda event and return the kwargs to call the workflow with.

        Raises:
            InvalidWorkflowEventError: If the event is not an object, sets a
                reserved name, misses a required argument or has a value of
                the wrong type.
        """
        if event is None:
            event = {}
        if not isinstance(event, Mapping):
            raise InvalidWorkflowEventError(
                f"Lambda event for workflow '{self.workflow_name}' must be a JSON object, "
                f"got {type(event).__name__}"
            )
        non_string = [k for k in event if not isinstance(k, str)]
        if non_string:
            raise InvalidWorkflowEventError("Lambda event keys must be strings")

        reserved = sorted(k for k in event if k.startswith("_"))
        if reserved:
            raise InvalidWorkflowEventError(
                f"Lambda event for workflow '{self.workflow_name}' sets reserved "
                f"argument name(s) (names starting with '_'): {_format_names(reserved)}"
            )

        if self.accepts_any_keyword:
            kwargs = dict(event)
        else:
            kwargs = {k: v for k, v in event.items() if k in self.by_keyword}
            dropped = sorted(set(event) - self.by_keyword)
            if dropped:
                logger.warning(
                    "Ignoring Lambda event keys the workflow does not accept",
                    workflow_name=self.workflow_name,
                    keys=_format_names(dropped),
                )

        missing = [n for n in self.required if n not in kwargs or n not in self.by_keyword]
        if missing:
            raise InvalidWorkflowEventError(
                f"Lambda event for workflow '{self.workflow_name}' is missing required "
                f"argument(s): {', '.join(missing)}"
            )

        wrong_type = []
        for name, value in kwargs.items():
            validator = self.validators.get(name)
            if validator is None:
                continue
            try:
                validator.validate_json(json.dumps(value), strict=True)
            except (ValidationError, TypeError, ValueError):
                wrong_type.append(name)
        if wrong_type:
            raise InvalidWorkflowEventError(
                f"Lambda event for workflow '{self.workflow_name}' has value(s) of the wrong "
                f"type for argument(s): {', '.join(sorted(wrong_type))}"
            )

        return kwargs
