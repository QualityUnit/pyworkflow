"""
Validation of identifiers that reach storage from outside.

Run IDs, schedule IDs, stream IDs and similar values can come from requests
(for example the run_id part of a hook token) or from operators (CLI
arguments). Backends that turn identifiers into file names must not let such
a value name a file outside their storage directory, so they check it with
:func:`validate_storage_id` first.

The allowed character set covers every identifier pyworkflow generates
(``run_<hex>``, ``sched_<hex>``, ``stream_step_<name>_<hex>``, ``step_<name>_<hex>``,
...) and the names users typically choose. It excludes path separators,
NUL and other control characters, and a leading ``.`` (so ``.`` and ``..`` can
never be a whole name).
"""

import re

# Longest identifier accepted. File names are limited to 255 bytes on most
# filesystems, and backends add prefixes and suffixes.
MAX_STORAGE_ID_LENGTH = 200

# First character: a letter, digit or underscore (any script). Then also
# space and . : @ + = , ~ -
_STORAGE_ID_RE = re.compile(r"\w[\w .:@+=,~-]*")


class InvalidStorageIdError(ValueError):
    """An identifier contains characters storage does not accept."""


def is_valid_storage_id(value: object) -> bool:
    """Return True if ``value`` is an identifier storage accepts."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_STORAGE_ID_LENGTH
        and _STORAGE_ID_RE.fullmatch(value) is not None
    )


def validate_storage_id(value: object, kind: str = "id") -> str:
    """
    Check that ``value`` is an identifier storage accepts and return it.

    Args:
        value: The identifier to check
        kind: What the identifier is (for the error message), e.g. ``"run_id"``

    Returns:
        ``value`` unchanged

    Raises:
        InvalidStorageIdError: If ``value`` is not a non-empty string of at most
            ``MAX_STORAGE_ID_LENGTH`` allowed characters. The message does not
            repeat the value.
    """
    if not isinstance(value, str) or not is_valid_storage_id(value):
        raise InvalidStorageIdError(
            f"Invalid {kind}: expected 1-{MAX_STORAGE_ID_LENGTH} characters from letters, "
            "digits, '_', ' ', '.', ':', '@', '+', '=', ',', '~' and '-', "
            "starting with a letter, digit or '_'"
        )
    return value
