"""
Custom encoding for complex Python types.

Supports serialization of:
- Primitives (int, str, bool, float, None)
- Collections (list, dict, tuple, set)
- Dates (datetime, date, timedelta)
- Special types (Decimal, Enum, Exception, bytes)
- Complex objects (via cloudpickle)

Encoded types are written as marker objects of the form
``{"__type__": <name>, ...}``. A plain dict that happens to have a
``"__type__"`` key would look exactly like such a marker, so before encoding,
every dict with that key is rewritten as
``{"__type__": "escaped_dict", "items": [[key, value], ...]}``. The decoder
turns it back into the same dict and never treats it as a marker.
"""

import base64
import copy
import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

import cloudpickle

TYPE_KEY = "__type__"
"""Key that identifies a marker object written by the encoder."""

ESCAPED_DICT_TYPE = "escaped_dict"
"""Marker type for a plain dict that has a ``"__type__"`` key of its own."""

_CONTAINERS = (dict, list, tuple)
_CIRCULAR_REFERENCE = "Circular reference detected"


def _coerce_key(encoder: json.JSONEncoder, key: Any) -> str | None:
    """
    Turn a dict key into the string ``json`` would write for it.

    Returns None when the key should be skipped (``skipkeys=True``).
    Raises TypeError for unsupported key types, like ``json`` does.
    """
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, (bool, int, float)):
        # json writes these keys exactly as it writes the same values.
        return json.dumps(key, allow_nan=encoder.allow_nan)
    if encoder.skipkeys:
        return None
    raise TypeError(f"keys must be str, int, float, bool or None, not {key.__class__.__name__}")


def _escape(encoder: json.JSONEncoder, value: Any, active: set[int]) -> Any:
    """
    Escape every dict with a ``"__type__"`` key in ``value``.

    Walks dicts, lists and tuples (and their subclasses), the same containers
    ``json`` writes as objects and arrays. Returns ``value`` itself when
    nothing under it needed escaping, so clean payloads are encoded exactly
    as before. A container is copied only when one of its children changed.

    ``active`` holds the ids of the containers on the current path, to report
    a circular reference the same way ``json`` does.
    """
    value_id = id(value)
    if value_id in active:
        raise ValueError(_CIRCULAR_REFERENCE)
    active.add(value_id)

    if isinstance(value, dict):
        result: Any = value
        for key, item in value.items():
            if isinstance(item, _CONTAINERS):
                new_item = _escape(encoder, item, active)
                if new_item is not item:
                    if result is value:
                        result = dict(value)
                    result[key] = new_item
        if TYPE_KEY in value:
            result = _escaped_dict(encoder, result)
    else:
        result = value
        for index, item in enumerate(value):
            if isinstance(item, _CONTAINERS):
                new_item = _escape(encoder, item, active)
                if new_item is not item:
                    if result is value:
                        result = list(value)
                    result[index] = new_item

    active.discard(value_id)
    return result


def _escaped_dict(encoder: json.JSONEncoder, value: dict) -> dict[str, Any]:
    """Wrap a dict (whose values are already escaped) as an escaped_dict marker."""
    items = []
    for key, item in value.items():
        coerced = _coerce_key(encoder, key)
        if coerced is not None:
            items.append([coerced, item])
    if encoder.sort_keys:
        items.sort(key=lambda pair: pair[0])
    return {TYPE_KEY: ESCAPED_DICT_TYPE, "items": items}


def escape_type_markers(encoder: json.JSONEncoder, value: Any) -> Any:
    """
    Return ``value`` with every dict that has a ``"__type__"`` key escaped.

    Args:
        encoder: Encoder whose key settings (skipkeys, sort_keys, allow_nan)
            apply to the escaped dicts
        value: Value about to be encoded

    Returns:
        ``value`` itself if nothing needed escaping, otherwise a copy of the
        containers that changed
    """
    if isinstance(value, _CONTAINERS):
        return _escape(encoder, value, set())
    return value


class EnhancedJSONEncoder(json.JSONEncoder):
    """
    JSON encoder with support for additional Python types.

    Handles datetime, Decimal, Enum, Exception, bytes, and complex objects.
    Plain dicts with a ``"__type__"`` key are escaped so the decoder can
    tell them apart from the markers this encoder writes.
    """

    # Markers written by default() during the current encode() call.
    _markers_written = 0

    def encode(self, o: Any) -> str:
        """
        Encode ``o`` to a JSON string, escaping dicts with a ``"__type__"`` key.

        Walking the whole value to look for such dicts costs more than
        encoding it, and almost no payload has one. So the value is encoded
        first, and walked and encoded again only if the output could hold a
        ``"__type__"`` key that the encoder did not write itself.

        Why the check is exact: every ``"__type__"`` key in the output is
        written as the 10 characters ``"__type__"``. Each marker from
        default() writes exactly one such key, and each dict with that key
        writes one more. Two such keys cannot overlap, since the character
        before a key is never ``_`` and the one after it is never ``_``
        (_layout_is_plain() checks this for custom separators and indent). Text inside JSON
        strings can only add matches, because a quote in a string is written
        as ``\\"``. So if the count equals the number of markers written,
        no dict in the value had a ``"__type__"`` key.
        """
        if isinstance(o, str):
            return super().encode(o)
        # Count on a private copy, so an encoder shared between threads
        # cannot mix up the counts of two calls.
        encoder = copy.copy(self)
        encoder._markers_written = 0
        text = "".join(json.JSONEncoder.iterencode(encoder, o, _one_shot=True))
        if encoder._layout_is_plain() and text.count('"__type__"') == encoder._markers_written:
            return text
        escaped = escape_type_markers(encoder, o)
        return "".join(json.JSONEncoder.iterencode(encoder, escaped, _one_shot=True))

    def iterencode(self, o: Any, _one_shot: bool = False) -> Iterator[str]:
        """Encode ``o`` in chunks (used by ``json.dump``), escaping it first."""
        return super().iterencode(escape_type_markers(self, o), _one_shot)

    def _layout_is_plain(self) -> bool:
        """True if separators and indent cannot put ``"`` or ``_`` next to a key."""
        layout = self.item_separator + self.key_separator
        if isinstance(self.indent, str):
            layout += self.indent
        return '"' not in layout and "_" not in layout

    def default(self, obj: Any) -> Any:
        """
        Encode object to JSON-serializable form.

        Args:
            obj: Object to encode

        Returns:
            JSON-serializable representation
        """
        marker = self._marker(obj)
        self._markers_written += 1
        # Values carried inside a marker (exception args, an enum's value)
        # are user data too.
        for key, item in marker.items():
            if isinstance(item, _CONTAINERS):
                marker[key] = _escape(self, item, set())
        return marker

    def _marker(self, obj: Any) -> dict[str, Any]:
        """Build the marker object for a type json cannot encode natively."""
        # Datetime types
        if isinstance(obj, datetime):
            return {
                "__type__": "datetime",
                "value": obj.isoformat(),
            }

        if isinstance(obj, date):
            return {
                "__type__": "date",
                "value": obj.isoformat(),
            }

        if isinstance(obj, timedelta):
            return {
                "__type__": "timedelta",
                "value": obj.total_seconds(),
            }

        # Numeric types
        if isinstance(obj, Decimal):
            return {
                "__type__": "decimal",
                "value": str(obj),
            }

        # Enum types
        if isinstance(obj, Enum):
            return {
                "__type__": "enum",
                "class": f"{obj.__class__.__module__}.{obj.__class__.__name__}",
                "value": obj.value,
            }

        # Exception types
        if isinstance(obj, Exception):
            return {
                "__type__": "exception",
                "class": obj.__class__.__name__,
                "message": str(obj),
                "args": obj.args,
            }

        # Binary data
        if isinstance(obj, bytes):
            return {
                "__type__": "bytes",
                "value": base64.b64encode(obj).decode("ascii"),
            }

        # Sets (convert to list)
        if isinstance(obj, set):
            return {
                "__type__": "set",
                "value": list(obj),
            }

        # Complex objects - fall back to cloudpickle
        try:
            return {
                "__type__": "cloudpickle",
                "value": base64.b64encode(cloudpickle.dumps(obj)).decode("ascii"),
            }
        except Exception as e:
            # If cloudpickle fails, raise serialization error
            raise TypeError(
                f"Object of type {type(obj).__name__} is not JSON serializable "
                f"and could not be pickled: {e}"
            ) from e


def serialize(obj: Any) -> str:
    """
    Serialize Python object to JSON string.

    Args:
        obj: Object to serialize

    Returns:
        JSON string

    Examples:
        >>> serialize({"name": "Alice", "age": 30})
        '{"name": "Alice", "age": 30}'

        >>> from datetime import datetime
        >>> serialize(datetime(2025, 1, 15, 10, 30))
        '{"__type__": "datetime", "value": "2025-01-15T10:30:00"}'
    """
    return json.dumps(obj, cls=EnhancedJSONEncoder)


def serialize_args(*args: Any) -> str:
    """
    Serialize positional arguments to JSON string.

    Args:
        *args: Positional arguments

    Returns:
        JSON string of list

    Examples:
        >>> serialize_args("hello", 42, True)
        '["hello", 42, true]'
    """
    return json.dumps(list(args), cls=EnhancedJSONEncoder)


def serialize_kwargs(**kwargs: Any) -> str:
    """
    Serialize keyword arguments to JSON string.

    Args:
        **kwargs: Keyword arguments

    Returns:
        JSON string of dict

    Examples:
        >>> serialize_kwargs(name="Alice", age=30)
        '{"name": "Alice", "age": 30}'
    """
    return json.dumps(kwargs, cls=EnhancedJSONEncoder)
