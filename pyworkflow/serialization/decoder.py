"""
Custom decoding for complex Python types.

Reverses the encoding performed by encoder.py to reconstruct Python objects.
"""

import base64
import importlib
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

import cloudpickle

from pyworkflow.serialization.encoder import ESCAPED_DICT_TYPE, TYPE_KEY


def _unescape_dict(dct: dict) -> Any:
    """
    Turn an escaped_dict marker back into the dict it stands for.

    Anything that does not have the exact shape the encoder writes is
    returned unchanged, as a plain dict.
    """
    items = dct.get("items")
    if len(dct) != 2 or not isinstance(items, list):
        return dct
    result = {}
    for pair in items:
        if not (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)):
            return dct
        result[pair[0]] = pair[1]
    return result


def _is_module_path(name: str) -> bool:
    """True for a dotted module path with no dunder parts (such as ``__main__``)."""
    parts = name.split(".")
    return all(part.isidentifier() and not part.startswith("__") for part in parts)


def _resolve_enum_class(class_path: Any) -> type[Enum] | None:
    """
    Find the Enum class an enum marker names.

    Returns None unless ``class_path`` names an ``enum.Enum`` subclass. A
    module that is already loaded is used as is. Otherwise it is imported,
    which an enum marker written by the encoder may need on a fresh worker,
    but only when its path is a plain dotted module name.
    """
    if not isinstance(class_path, str):
        return None
    module_name, _, class_name = class_path.rpartition(".")
    if not module_name or not class_name:
        return None
    module = sys.modules.get(module_name)
    if module is None:
        if not _is_module_path(module_name):
            return None
        try:
            module = importlib.import_module(module_name)
        except Exception:
            return None
    enum_class = getattr(module, class_name, None)
    if isinstance(enum_class, type) and issubclass(enum_class, Enum):
        return enum_class
    return None


def enhanced_json_decoder(dct: dict) -> Any:
    """
    Decode custom JSON types back to Python objects.

    Args:
        dct: Dictionary from JSON parsing

    Returns:
        Decoded Python object
    """
    if TYPE_KEY not in dct:
        return dct

    type_name = dct[TYPE_KEY]

    # A plain dict that had a "__type__" key of its own
    if type_name == ESCAPED_DICT_TYPE:
        return _unescape_dict(dct)

    # Datetime types
    if type_name == "datetime":
        return datetime.fromisoformat(dct["value"])

    if type_name == "date":
        return date.fromisoformat(dct["value"])

    if type_name == "timedelta":
        return timedelta(seconds=dct["value"])

    # Numeric types
    if type_name == "decimal":
        return Decimal(dct["value"])

    # Enum types
    if type_name == "enum":
        # Only an Enum subclass is ever called; anything else stays a dict
        enum_class = _resolve_enum_class(dct.get("class"))
        if enum_class is None or "value" not in dct:
            return dct
        try:
            return enum_class(dct["value"])
        except (ValueError, TypeError):
            # If enum can't be reconstructed, return the dict
            return dct

    # Exception types
    if type_name == "exception":
        # Reconstruct exception
        exc_class_name = dct["class"]
        try:
            # Try to get exception class from builtins
            exc_class = getattr(__builtins__, exc_class_name, Exception)
        except (AttributeError, TypeError):
            exc_class = Exception
        # Never call a builtin that is not an exception class
        if not (isinstance(exc_class, type) and issubclass(exc_class, BaseException)):
            exc_class = Exception

        try:
            return exc_class(*dct.get("args", []))
        except Exception:
            # If reconstruction fails, return generic exception
            return Exception(dct.get("message", "Unknown error"))

    # Binary data
    if type_name == "bytes":
        return base64.b64decode(dct["value"])

    # Sets
    if type_name == "set":
        return set(dct["value"])

    # Cloudpickle objects
    if type_name == "cloudpickle":
        try:
            return cloudpickle.loads(base64.b64decode(dct["value"]))
        except Exception:
            # If unpickling fails, return the dict
            return dct

    # Unknown type - return as-is
    return dct


def deserialize(json_str: str) -> Any:
    """
    Deserialize JSON string to Python object.

    Args:
        json_str: JSON string

    Returns:
        Deserialized Python object

    Examples:
        >>> deserialize('{"name": "Alice", "age": 30}')
        {'name': 'Alice', 'age': 30}

        >>> deserialize('{"__type__": "datetime", "value": "2025-01-15T10:30:00"}')
        datetime.datetime(2025, 1, 15, 10, 30)
    """
    return json.loads(json_str, object_hook=enhanced_json_decoder)


def deserialize_args(json_str: str) -> tuple[Any, ...]:
    """
    Deserialize JSON string to tuple of arguments.

    Args:
        json_str: JSON string of list

    Returns:
        Tuple of arguments

    Examples:
        >>> deserialize_args('["hello", 42, true]')
        ('hello', 42, True)
    """
    args_list = json.loads(json_str, object_hook=enhanced_json_decoder)
    return tuple(args_list) if isinstance(args_list, list) else ()


def deserialize_kwargs(json_str: str) -> dict:
    """
    Deserialize JSON string to dictionary of keyword arguments.

    Args:
        json_str: JSON string of dict

    Returns:
        Dictionary of keyword arguments

    Examples:
        >>> deserialize_kwargs('{"name": "Alice", "age": 30}')
        {'name': 'Alice', 'age': 30}
    """
    kwargs_dict = json.loads(json_str, object_hook=enhanced_json_decoder)
    return kwargs_dict if isinstance(kwargs_dict, dict) else {}
