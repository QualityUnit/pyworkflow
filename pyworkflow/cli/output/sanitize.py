"""Make untrusted text safe to print to a terminal.

Workflow results, errors, hook and schedule fields and config values come from
storage or from files the CLI did not write. Printed raw, control characters in
them would be interpreted by the terminal: an escape sequence can move the
cursor, clear the screen, set the window title or write to the clipboard.

:func:`sanitize` removes terminal escape sequences and replaces every other
control character with a visible ``\\xNN`` / ``\\uNNNN`` escape. Use it on every
value that did not come from the CLI's own code before it is printed. The CLI's
own colors are added after sanitizing, so they are not affected.
"""

import re
from typing import Any

# Escape sequences, 7-bit (ESC-introduced) and 8-bit (C1-introduced) forms:
# - CSI: ESC [ or 0x9B, parameter/intermediate bytes, one final byte
# - OSC, DCS, SOS, PM, APC: ESC ] P X ^ _ (or 0x9D 0x90 0x98 0x9E 0x9F), a body,
#   then BEL or ST (ESC \ or 0x9C); an unterminated one runs to the end
# - any other two-byte ESC sequence
_ESCAPE_SEQUENCE = re.compile(
    r"""
    (?:\x1b\[|\x9b)[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]?
    | (?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f]) .*? (?:\x07|\x1b\\|\x9c|$)
    | \x1b[\x20-\x7e]?
    """,
    re.VERBOSE | re.DOTALL,
)

# C0 controls, DEL, C1 controls, and the Unicode formatting characters that
# reorder or hide text (bidi overrides and isolates, zero-width marks).
_CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_CONTROL_CHAR_EXCEPT_LAYOUT = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)


_NAMED_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _escape_char(match: re.Match[str]) -> str:
    char = match.group()
    if char in _NAMED_ESCAPES:
        return _NAMED_ESCAPES[char]
    code = ord(char)
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def sanitize(value: Any, *, multiline: bool = True) -> str:
    """
    Return ``str(value)`` with terminal escape sequences and control characters
    neutralized.

    Escape sequences are removed. Other control characters are shown as
    ``\\xNN`` (or ``\\uNNNN``) escapes, so nothing is hidden from the reader.

    Args:
        value: Any value; it is converted with ``str()``.
        multiline: Keep newlines and tabs (``\\r\\n`` becomes ``\\n``). With
            False they are escaped too, for values that must stay on one line,
            such as names, ids and table cells.

    Returns:
        Text that is safe to write to a terminal.
    """
    text = value if isinstance(value, str) else str(value)
    if multiline:
        text = text.replace("\r\n", "\n")
    text = _ESCAPE_SEQUENCE.sub("", text)
    pattern = _CONTROL_CHAR_EXCEPT_LAYOUT if multiline else _CONTROL_CHAR
    return pattern.sub(_escape_char, text)


def sanitize_line(value: Any) -> str:
    """:func:`sanitize` for a value that must stay on one line."""
    return sanitize(value, multiline=False)
